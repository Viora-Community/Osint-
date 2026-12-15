"""Runs the unmodified Sherlock engine as background jobs with live progress.

Each site is checked by calling ``sherlock_project.sherlock.sherlock()`` with a
one-site manifest inside a bounded, shared thread pool. That keeps Sherlock's
detection logic as the single source of truth while giving completion-order
progress, a hard overall deadline, cancellation, and low memory use (response
bodies are discarded as soon as each site is classified).
"""
from __future__ import annotations

import copy
import logging
import os
import secrets
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Optional

import sherlock_project
from sherlock_project.notify import QueryNotify
from sherlock_project.result import QueryStatus
from sherlock_project.sherlock import sherlock
from sherlock_project.sites import SitesInformation

from web.config import Settings

log = logging.getLogger("sherlock.web")

LOCAL_DATA = os.path.join(os.path.dirname(sherlock_project.__file__), "resources", "data.json")
SITE_LIST_REFRESH = 6 * 3600


class SiteCatalog:
    """The list of sites to check, cached and refreshed periodically."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._sites: dict[str, dict] = {}
        self._loaded_at = 0.0
        self.source = "none"

    def get(self) -> dict[str, dict]:
        with self._lock:
            if not self._sites or time.monotonic() - self._loaded_at > SITE_LIST_REFRESH:
                self._load()
            return self._sites

    def _load(self) -> None:
        sites = None
        if self.settings.site_data_source != "local":
            try:
                sites = SitesInformation(None, do_not_exclude=self.settings.sites)
                self.source = "live"
            except Exception as error:  # network down or bad manifest
                log.warning("Live site list unavailable, using bundled copy: %s", error)
        if sites is None:
            sites = SitesInformation(LOCAL_DATA, honor_exclusions=False)
            self.source = "bundled"
        if not self.settings.include_nsfw:
            sites.remove_nsfw_sites()
        data = {site.name: site.information for site in sites}
        if self.settings.sites:
            wanted = {s.casefold() for s in self.settings.sites}
            data = {k: v for k, v in data.items() if k.casefold() in wanted}
        self._sites = dict(sorted(data.items(), key=lambda kv: kv[0].casefold()))
        self._loaded_at = time.monotonic()


class _Silent(QueryNotify):
    """Sherlock reports through this object; we read the returned dict instead."""


def _error_codes(info: dict) -> set[int]:
    codes = info.get("errorCode")
    if codes is None:
        return set()
    return {codes} if isinstance(codes, int) else set(codes)


def classify(raw: dict, info: dict) -> tuple[str, Optional[str]]:
    """Map Sherlock's verdict to the four states the dashboard shows.

    Sherlock treats any non-2xx reply as "Available" for status-code sites. A
    refusal, rate limit or server error says nothing about the username, so
    those are reported as unverified rather than "not found".
    """
    status = raw["status"].status
    code = raw.get("http_status")
    refused = (
        isinstance(code, int)
        and code not in _error_codes(info)
        and (code in (401, 403, 407, 429, 451, 999) or code >= 500)
    )
    if status is QueryStatus.ILLEGAL:
        return "invalid", "This site doesn't allow usernames in this format."
    if status is QueryStatus.WAF:
        return "unverified", "Blocked by the site's bot protection."
    if status is QueryStatus.UNKNOWN:
        return "unverified", raw["status"].context or "The check failed."
    if refused:
        reason = "The site is rate limiting requests." if code == 429 else f"The site replied with HTTP {code}."
        return "unverified", reason
    if status is QueryStatus.CLAIMED:
        return "found", None
    return "not_found", None


def check_site(username: str, name: str, info: dict, timeout: int) -> dict:
    result = {
        "site": name,
        "url_main": info.get("urlMain", ""),
        "url": "",
        "status": "unverified",
        "reason": "The check failed.",
        "http_status": None,
        "response_time_ms": None,
    }
    try:
        # sherlock() writes into the manifest it is given, so hand it a copy.
        raw = sherlock(username, {name: copy.deepcopy(info)}, _Silent(), timeout=timeout)[name]
        result["status"], result["reason"] = classify(raw, info)
        result["url"] = raw.get("url_user") or ""
        code = raw.get("http_status")
        result["http_status"] = code if isinstance(code, int) else None
        elapsed = raw["status"].query_time
        result["response_time_ms"] = round(elapsed * 1000) if elapsed is not None else None
    except Exception:
        log.exception("Check failed for site %s", name)
    return result


class Job:
    def __init__(self, username: str, sites: dict[str, dict]) -> None:
        self.id = secrets.token_urlsafe(16)
        self.username = username
        self.sites = sites
        self.state = "running"  # running | completed | timed_out | cancelled | failed
        self.results: list[dict] = []
        self.started = time.monotonic()
        self.finished: Optional[float] = None
        self.cancel = threading.Event()

    def snapshot(self, since: int = 0) -> dict:
        state = self.state  # read first: results are complete once state is final
        results = self.results[since:]
        counts = {"found": 0, "not_found": 0, "unverified": 0, "invalid": 0}
        for item in self.results[: since + len(results)]:
            counts[item["status"]] += 1
        return {
            "id": self.id,
            "username": self.username,
            "state": state,
            "total": len(self.sites),
            "completed": since + len(results),
            "counts": counts,
            "duration": round((self.finished or time.monotonic()) - self.started, 2),
            "results": results,
            "next": since + len(results),
        }


class Busy(Exception):
    pass


class JobManager:
    def __init__(self, settings: Settings, catalog: SiteCatalog) -> None:
        self.settings = settings
        self.catalog = catalog
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=settings.workers, thread_name_prefix="probe")

    def _prune(self) -> None:
        now = time.monotonic()
        for job_id, job in list(self.jobs.items()):
            if job.finished and now - job.finished > self.settings.result_ttl:
                del self.jobs[job_id]

    def running(self) -> int:
        return sum(job.state == "running" for job in list(self.jobs.values()))

    def start(self, username: str) -> Job:
        sites = self.catalog.get()
        with self._lock:
            self._prune()
            if self.running() >= self.settings.max_concurrent_searches:
                raise Busy
            job = Job(username, sites)
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            self._prune()
            return self.jobs.get(job_id)

    def _run(self, job: Job) -> None:
        deadline = job.started + self.settings.search_timeout
        queue = iter(job.sites.items())
        pending: dict = {}

        def submit_next() -> None:
            item = next(queue, None)
            if item:
                future = self.pool.submit(
                    check_site, job.username, item[0], item[1], self.settings.site_timeout
                )
                pending[future] = item

        try:
            # Keep only a window in flight so concurrent searches share the pool fairly.
            window = max(1, self.settings.workers // self.settings.max_concurrent_searches)
            for _ in range(window):
                submit_next()
            while pending and not job.cancel.is_set() and time.monotonic() < deadline:
                done, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.pop(future)
                    job.results.append(future.result())
                    submit_next()

            for future in pending:
                future.cancel()
            if job.cancel.is_set():
                final = "cancelled"
            elif len(job.results) < len(job.sites):
                final = "timed_out"
                seen = {r["site"] for r in job.results}
                for name, info in job.sites.items():
                    if name not in seen:
                        job.results.append({
                            "site": name, "url_main": info.get("urlMain", ""),
                            "url": info["url"].replace("{}", job.username),
                            "status": "unverified",
                            "reason": "Not checked before the search time limit.",
                            "http_status": None, "response_time_ms": None,
                        })
            else:
                final = "completed"
        except Exception:
            log.exception("Search failed")
            final = "failed"
        job.finished = time.monotonic()
        job.state = final

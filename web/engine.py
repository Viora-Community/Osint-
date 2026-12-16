"""Runs the unmodified Sherlock engine as background jobs with live progress.

Each site is checked by calling ``sherlock_project.sherlock.sherlock()`` with a
one-site manifest inside a bounded, shared thread pool. That keeps Sherlock's
detection logic as the single source of truth while giving completion-order
progress, a hard overall deadline, cancellation, and low memory use (response
bodies are discarded as soon as each site is classified).
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import string
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Optional

import requests

import sherlock_project
from sherlock_project.notify import QueryNotify
from sherlock_project.result import QueryStatus
from sherlock_project.sherlock import sherlock
from sherlock_project.sites import SitesInformation

from web.config import Settings

log = logging.getLogger("sherlock.web")

LOCAL_DATA = os.path.join(os.path.dirname(sherlock_project.__file__), "resources", "data.json")
SITE_LIST_REFRESH = 6 * 3600
EXTRA_DATA = os.path.join(os.path.dirname(__file__), "extra_sites.json")  # from WhatsMyName, CC BY-SA 4.0
# Checked first, so the well-known sites show up within seconds. The rest follow alphabetically.
POPULAR = ("GitHub", "GitLab", "Reddit", "YouTube", "Instagram", "Twitter", "TikTok", "Twitch", "Facebook",
           "Snapchat", "Pinterest", "Steam Community (User)", "Roblox", "Telegram", "Spotify", "SoundCloud",
           "Medium", "Linktree", "Docker Hub", "npm", "PyPi", "BitBucket", "Kaggle", "Replit.com", "HackerNews",
           "DEVCommunity", "Patreon", "Chess", "Xbox Gamertag", "Minecraft")
MAX_BODY = 2_000_000
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:129.0) Gecko/20100101 Firefox/129.0"


def load_extra_sites() -> dict[str, dict]:
    try:
        with open(EXTRA_DATA, encoding="utf-8") as handle:
            return json.load(handle)["sites"]
    except (OSError, ValueError, KeyError) as error:
        log.warning("Extra site list unavailable: %s", error)
        return {}


def in_order(sites: dict[str, dict]) -> dict[str, dict]:
    rank = {name.casefold(): n for n, name in enumerate(POPULAR)}
    return dict(sorted(sites.items(), key=lambda kv: (rank.get(kv[0].casefold(), len(rank)), kv[0].casefold())))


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
        if self.settings.extra_sites:
            known = {name.casefold() for name in data}
            data.update({k: v for k, v in load_extra_sites().items() if k.casefold() not in known})
        if self.settings.sites:
            wanted = {s.casefold() for s in self.settings.sites}
            data = {k: v for k, v in data.items() if k.casefold() in wanted}
        self._sites = in_order(data)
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


def check_extra(username: str, info: dict, timeout: int) -> dict:
    """Strict check for the extra sites: the status code and a marker in the page must both match.
    Anything that matches neither "found" nor "missing" is unverified, never a guess."""
    name = username
    for char in info.get("stripChars", ""):
        name = name.replace(char, "")
    started = time.monotonic()
    out = {"url": info["url"].replace("{}", name), "status": "unverified", "reason": None,
           "http_status": None, "response_time_ms": None}
    try:
        with requests.get(info["urlProbe"].replace("{}", name), timeout=timeout, allow_redirects=False, stream=True,
                          headers={"User-Agent": USER_AGENT, **info.get("headers", {})}) as response:
            code, body = response.status_code, bytearray()
            for chunk in response.iter_content(65536):
                body += chunk
                if len(body) >= MAX_BODY or time.monotonic() - started > timeout:
                    break
    except requests.RequestException:
        out["reason"] = "The check failed."
        return out
    text = body.decode("utf-8", "replace")
    found, missing = (code == info[k]["code"] and info[k]["text"] in text for k in ("found", "missing"))
    out["http_status"] = code
    out["response_time_ms"] = round((time.monotonic() - started) * 1000)
    if found != missing:
        out["status"] = "found" if found else "not_found"
    else:
        out["reason"] = f"The site's reply (HTTP {code}) didn't settle it."
    return out


CONTROL_TTL = 3600
_controls: dict[tuple, tuple[float, bool]] = {}  # site -> (when, it "finds" names that don't exist)


def control_name(info: dict) -> Optional[str]:
    """A random username that nobody has, in a shape the site allows."""
    pattern = info.get("regexCheck")
    for alphabet, length in ((string.ascii_lowercase, 14), (string.ascii_lowercase, 10),
                             (string.ascii_lowercase, 7), (string.digits, 12)):
        name = "".join(secrets.choice(alphabet) for _ in range(length))
        if not pattern or re.search(pattern, name):
            return name
    return None


def finds_anyone(name: str, info: dict, timeout: int) -> bool:
    """Whether this site also reports a profile for a made-up username. Only clear answers are remembered."""
    key = (name, info.get("url"), info.get("urlProbe"))
    known = _controls.get(key)
    if known and time.monotonic() - known[0] < CONTROL_TTL:
        return known[1]
    made_up = control_name(info)
    if not made_up:
        return False
    status = probe_site(made_up, name, info, timeout)["status"]
    if status in ("found", "not_found"):
        _controls[key] = (time.monotonic(), status == "found")
    return status == "found"


RETRY_PAUSE = 1.0


def passing_failure(result: dict) -> bool:
    """A check that may well work a moment later: no answer at all, a rate limit or a server error."""
    if result["status"] != "unverified" or "bot protection" in (result["reason"] or ""):
        return False
    return result["http_status"] in (None, 408, 429, 500, 502, 503, 504)


def check_site(username: str, name: str, info: dict, timeout: int) -> dict:
    """One site's verdict. A match is double-checked, because some sites show a "profile" for any name."""
    result = probe_site(username, name, info, timeout)
    if passing_failure(result):
        time.sleep(RETRY_PAUSE)
        result = probe_site(username, name, info, timeout)
    if result["status"] == "found" and finds_anyone(name, info, timeout):
        result["status"] = "unverified"
        result["reason"] = "This site reports a profile for any username, so the match can't be trusted."
    return result


def probe_site(username: str, name: str, info: dict, timeout: int) -> dict:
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
        if "found" in info:
            result.update(check_extra(username, info, timeout))
            return result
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
    def __init__(self, username: str, sites: dict[str, dict], owner: str = "") -> None:
        self.owner = owner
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

    def existing(self, username: str, owner: str) -> Optional[Job]:
        """This caller's search for the same name, if it is still running.
        A retry then picks up that search instead of starting another and filling every slot."""
        with self._lock:
            self._prune()
            for job in reversed(list(self.jobs.values())):
                if (job.state == "running" and job.owner == owner and not job.cancel.is_set()
                        and job.username.casefold() == username.casefold()):
                    return job
        return None

    def start(self, username: str, owner: str = "") -> Job:
        sites = self.catalog.get()
        with self._lock:
            self._prune()
            if self.running() >= self.settings.max_concurrent_searches:
                raise Busy
            job = Job(username, sites, owner)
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
            # Each search keeps its share of the pool in flight: all of it when it is the only one.
            def fill() -> None:
                share = max(1, self.settings.workers // max(1, self.running()))
                for _ in range(share - len(pending)):
                    submit_next()

            fill()
            while pending and not job.cancel.is_set() and time.monotonic() < deadline:
                done, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.pop(future)
                    job.results.append(future.result())
                fill()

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

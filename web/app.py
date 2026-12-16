"""FastAPI application: JSON API plus the static frontend."""
from __future__ import annotations

import hmac
import logging
import re
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from web.captions import Busy as CaptionsBusy
from web.captions import CaptionJobs, new_workspace, sniff
from web.config import Settings
from web.engine import Busy, JobManager, SiteCatalog
from web.ratelimit import RateLimiter
from web.tools import ToolError, archive_report, domain_report, network_report, trace_link, website_report

STATIC = Path(__file__).parent / "static"
# No slashes, spaces or URL metacharacters: the value is placed into site URLs,
# sometimes as a subdomain. Must start and end with a letter, digit or underscore.
USERNAME_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,37}[A-Za-z0-9_])?")
VIORA_USER_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")  # pseudonymous id sent by the Viora auth server
CSP = (
    "default-src 'self'; img-src 'self' data: https://icons.duckduckgo.com https://*.ip3.icons.duckduckgo.com; "
    "style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'self' https://api.pwnedpasswords.com; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


class SearchRequest(BaseModel):
    username: str = Field(max_length=200)


class DomainRequest(BaseModel):
    domain: str = Field(max_length=300)


class LinkRequest(BaseModel):
    domain: str = Field(max_length=2000)  # a full link; same field name as the other tools


def error(status: int, code: str, message: str, retry_after: Optional[int] = None) -> JSONResponse:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers=headers)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or Settings()
    catalog = SiteCatalog(settings)
    jobs = JobManager(settings, catalog)
    per_client = RateLimiter(settings.rate_limit_searches, settings.rate_limit_window)
    tool_limit = RateLimiter(20, settings.rate_limit_window)
    caption_limit = RateLimiter(settings.caption_rate_limit, settings.rate_limit_window)
    captions = CaptionJobs(settings)
    overall = RateLimiter(settings.global_rate_limit, settings.rate_limit_window)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Warm the site list without delaying the port from opening.
        threading.Thread(target=catalog.get, daemon=True).start()
        yield
        for job in list(jobs.jobs.values()):
            job.cancel.set()
        jobs.pool.shutdown(wait=False, cancel_futures=True)
        captions.pool.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="Sherlock Web", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.jobs = jobs

    def client_ip(request: Request) -> str:
        # Viora's server calls from one address for everyone, so it names the user itself (secret-protected).
        if settings.viora_api_key:
            user = request.headers.get("x-viora-user", "").strip()
            supplied = request.headers.get("x-viora-key", "")
            if VIORA_USER_RE.fullmatch(user) and hmac.compare_digest(
                supplied.encode(), settings.viora_api_key.encode()
            ):
                return f"viora:{user}"
        if settings.trust_proxy:
            forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            if forwarded:
                return forwarded[:64]
        return request.client.host if request.client else "unknown"

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif not request.url.path.startswith("/static/fonts/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _exc: RequestValidationError):
        return error(422, "invalid_request", "Send a JSON body with a \"username\" string.")

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/config")
    def config():
        sites = catalog.get()
        return {
            "site_count": len(sites),
            "site_data": catalog.source,
            "search_timeout": settings.search_timeout,
            "github_url": settings.github_url,
            "captions": {"enabled": bool(settings.nvidia_api_key), "max_mb": settings.caption_max_mb,
                         "max_minutes": settings.caption_max_minutes},
        }

    @app.post("/api/search", status_code=202)
    def start_search(body: SearchRequest, request: Request):
        username = body.username.strip().lstrip("@")
        if not USERNAME_RE.fullmatch(username) or ".." in username:
            return error(422, "invalid_username",
                         "Use 1–39 letters, numbers, dots, hyphens or underscores. "
                         "It can't start or end with a dot or hyphen.")
        key = client_ip(request)
        same = jobs.existing(username, key)
        if same:
            return same.snapshot()
        wait = per_client.hit(key)
        if wait:
            return error(429, "rate_limited",
                         f"You've reached the search limit. Try again in {max(1, round(wait / 60))} min.", wait)
        wait = overall.hit("all")
        if wait:
            per_client.refund(key)
            return error(429, "rate_limited", "The service is at its search limit. Try again shortly.", wait)
        try:
            job = jobs.start(username, key)
        except Busy:
            per_client.refund(key)
            overall.refund("all")
            return error(503, "busy", "Other searches are running right now. Try again in a minute.", 30)
        except Exception:
            logging.getLogger("sherlock.web").exception("Could not start search")
            return error(500, "server_error", "The search couldn't start. Try again.")
        return job.snapshot()

    @app.get("/api/search/{job_id}")
    def get_search(job_id: str, since: int = Query(0, ge=0, le=5000)):
        job = jobs.get(job_id)
        if not job:
            return error(404, "not_found", "That search has expired. Run it again.")
        return job.snapshot(since)

    @app.delete("/api/search/{job_id}")
    def cancel_search(job_id: str):
        job = jobs.get(job_id)
        if not job:
            return error(404, "not_found", "That search has expired.")
        job.cancel.set()
        return {"ok": True}

    def run_tool(tool, value: str, request: Request):
        wait = tool_limit.hit(client_ip(request))
        if wait:
            return error(429, "rate_limited", f"Too many checks. Try again in {max(1, round(wait / 60))} min.", wait)
        try:
            return tool(value)
        except ToolError as problem:
            return error(422, "invalid_domain", str(problem))
        except Exception:
            logging.getLogger("sherlock.web").exception("Tool failed")
            return error(500, "server_error", "That check couldn't run. Try again.")

    @app.post("/api/tools/domain")
    def tool_domain(body: DomainRequest, request: Request):
        return run_tool(domain_report, body.domain, request)

    @app.post("/api/tools/website")
    def tool_website(body: DomainRequest, request: Request):
        return run_tool(website_report, body.domain, request)

    @app.post("/api/tools/link")
    def tool_link(body: LinkRequest, request: Request):
        return run_tool(trace_link, body.domain, request)

    @app.post("/api/tools/network")
    def tool_network(body: DomainRequest, request: Request):
        return run_tool(network_report, body.domain, request)

    @app.post("/api/tools/archive")
    def tool_archive(body: DomainRequest, request: Request):
        return run_tool(archive_report, body.domain, request)

    @app.post("/api/tools/captions", status_code=202)
    async def tool_captions(request: Request):
        """The raw bytes of a video or audio file are the request body, so no upload library is needed and the size
        limit is enforced while the file arrives."""
        if not settings.nvidia_api_key:
            return error(503, "not_configured", "Video captions aren't switched on for this server.")
        limit = settings.caption_max_mb * 1024 * 1024
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared = 0
        if declared > limit:
            return error(413, "too_large", f"That file is over {settings.caption_max_mb} MB.")
        key = client_ip(request)
        wait = caption_limit.hit(key)
        if wait:
            return error(429, "rate_limited", f"Too many caption requests. Try again in {max(1, round(wait / 60))} min.", wait)
        folder, handed_over = new_workspace(), False
        try:
            source, size, head = folder / "upload", 0, b""
            with source.open("wb") as out:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        return error(413, "too_large", f"That file is over {settings.caption_max_mb} MB.")
                    head += chunk[: max(0, 512 - len(head))]
                    out.write(chunk)
            demuxer = sniff(head)
            if not size or not demuxer:
                return error(422, "invalid_file", "Choose a video or audio file such as MP4, MOV, WebM, MKV, MP3 or WAV.")
            try:
                job = captions.start(folder, source, demuxer)
            except CaptionsBusy:
                return error(503, "busy", "Other captions are being made right now. Try again in a minute.", 30)
            handed_over = True
            return job.snapshot()
        finally:
            if not handed_over:
                shutil.rmtree(folder, ignore_errors=True)
                caption_limit.refund(key)

    @app.get("/api/tools/captions/{job_id}")
    def tool_captions_status(job_id: str):
        job = captions.get(job_id)
        if not job:
            return error(404, "not_found", "Those captions have expired. Make them again.")
        return job.snapshot()

    @app.get("/tools")
    def tools_page():
        return FileResponse(STATIC / "tools.html")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()

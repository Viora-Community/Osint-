"""End-to-end API tests: real Sherlock engine, fake sites on localhost."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from web.app import create_app
from web.config import Settings


class FakeSites(BaseHTTPRequestHandler):
    flaky_hits = 0

    def _reply(self):
        kind, _, user = self.path.strip("/").partition("/")
        exists = user == "alice"
        status, body = 200 if exists else 404, b"profile"
        if kind == "message":
            status, body = 200, (b"profile" if exists else b"no such user")
        elif kind == "flaky":
            FakeSites.flaky_hits += 1
            status = 503 if FakeSites.flaky_hits == 1 else 200
        elif kind == "everyone":
            status = 200
        elif kind == "redirect" and not exists:
            status = 302
        elif kind in ("403", "429", "500"):
            status = int(kind)
        elif kind == "slow":
            time.sleep(3)
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = _reply

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def base():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSites)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def fake_catalog(base):
    def site(kind, error_type="status_code", **extra):
        return {"urlMain": base, "url": f"{base}/{kind}/{{}}", "errorType": error_type, **extra}

    return {
        "Status": site("status"),
        "Message": site("message", "message", errorMsg="no such user"),
        "Redirect": site("redirect", "response_url"),
        "Refused": site("403"),
        "Limited": site("429"),
        "Broken": site("500"),
        "Slow": site("slow"),
        "Strict": site("status", regexCheck="^[0-9]+$"),
    }


def make_client(base, **overrides):
    settings = Settings()
    settings.site_data_source = "local"
    settings.site_timeout = 2
    for key, value in overrides.items():
        setattr(settings, key, value)
    app = create_app(settings)
    app.state.jobs.catalog.get = lambda: fake_catalog(base)
    return TestClient(app)


def finish(client, job_id):
    for _ in range(100):
        data = client.get(f"/api/search/{job_id}").json()
        if data["state"] != "running":
            return data
        time.sleep(0.1)
    raise AssertionError("search never finished")


def search(client, name):
    response = client.post("/api/search", json={"username": name})
    assert response.status_code == 202, response.text
    return finish(client, response.json()["id"])


def test_statuses_for_existing_user(base):
    data = search(make_client(base), "alice")
    status = {r["site"]: r["status"] for r in data["results"]}
    assert data["state"] == "completed"
    assert status == {
        "Status": "found", "Message": "found", "Redirect": "found",
        "Refused": "unverified", "Limited": "unverified", "Broken": "unverified",
        "Slow": "unverified", "Strict": "invalid",
    }
    assert data["counts"] == {"found": 3, "not_found": 0, "unverified": 4, "invalid": 1}


def test_missing_user_and_incremental_results(base):
    client = make_client(base)
    data = search(client, "bob")
    assert data["counts"]["found"] == 0 and data["counts"]["not_found"] == 3
    page = client.get(f"/api/search/{data['id']}?since=6").json()
    assert len(page["results"]) == 2 and page["next"] == 8


def test_overall_timeout(base):
    client = make_client(base, search_timeout=1, site_timeout=5)
    data = search(client, "alice")
    assert data["state"] == "timed_out"
    assert data["completed"] == data["total"] == 8
    slow = next(r for r in data["results"] if r["site"] == "Slow")
    assert slow["status"] == "unverified" and "time limit" in slow["reason"]


def test_cancel_and_busy(base):
    client = make_client(base, max_concurrent_searches=1, site_timeout=5)
    job = client.post("/api/search", json={"username": "alice"}).json()
    busy = client.post("/api/search", json={"username": "bob"})
    assert busy.status_code == 503 and busy.json()["error"]["code"] == "busy"
    assert client.delete(f"/api/search/{job['id']}").status_code == 200
    assert finish(client, job["id"])["state"] == "cancelled"


@pytest.mark.parametrize("name", [
    "", " ", "a b", "a/b", "../etc", "a..b", ".abc", "abc-", "a?x=1", "a#b", "a%20b",
    "evil.com/", "user@host", "x" * 40, "$(id)", "<script>",
])
def test_rejects_unsafe_usernames(base, name):
    response = make_client(base).post("/api/search", json={"username": name})
    assert response.status_code == 422


def test_bad_bodies_and_unknown_job(base):
    client = make_client(base)
    assert client.post("/api/search", content=b"nonsense").status_code == 422
    assert client.post("/api/search", json={"username": 5}).status_code == 422
    assert client.get("/api/search/nope").status_code == 404


def test_rate_limit_ignores_spoofed_header_without_proxy(base):
    client = make_client(base, rate_limit_searches=1, trust_proxy=False, site_timeout=1)
    search(client, "alice")
    again = client.post("/api/search", json={"username": "alice"},
                        headers={"X-Forwarded-For": "9.9.9.9"})
    assert again.status_code == 429 and int(again.headers["Retry-After"]) > 0


def test_viora_key_gives_each_user_their_own_rate_limit(base):
    client = make_client(base, rate_limit_searches=1, trust_proxy=False, site_timeout=1, viora_api_key="s3cret")

    def go(user, key="s3cret"):
        return client.post("/api/search", json={"username": "alice"},
                           headers={"X-Viora-Key": key, "X-Viora-User": user})

    first = go("user-aaaaaaaa")
    assert first.status_code == 202
    finish(client, first.json()["id"])
    assert go("user-aaaaaaaa").status_code == 429  # same Viora user: limited
    other = go("user-bbbbbbbb")                    # another Viora user: own allowance
    assert other.status_code == 202
    finish(client, other.json()["id"])


def test_viora_headers_are_ignored_without_the_right_key(base):
    client = make_client(base, rate_limit_searches=1, trust_proxy=False, site_timeout=1, viora_api_key="s3cret")
    first = client.post("/api/search", json={"username": "alice"},
                        headers={"X-Viora-Key": "wrong", "X-Viora-User": "user-aaaaaaaa"})
    finish(client, first.json()["id"])
    # A wrong key falls back to the caller's address, so changing the claimed user does not help.
    again = client.post("/api/search", json={"username": "alice"},
                        headers={"X-Viora-Key": "wrong", "X-Viora-User": "user-bbbbbbbb"})
    assert again.status_code == 429
    # With no key configured on the server the headers mean nothing either.
    open_client = make_client(base, rate_limit_searches=1, trust_proxy=False, site_timeout=1)
    one = open_client.post("/api/search", json={"username": "alice"}, headers={"X-Viora-User": "user-aaaaaaaa"})
    finish(open_client, one.json()["id"])
    two = open_client.post("/api/search", json={"username": "alice"}, headers={"X-Viora-User": "user-bbbbbbbb"})
    assert two.status_code == 429


def test_pages_and_security_headers(base):
    client = make_client(base)
    page = client.get("/")
    assert "Discover Your Digital Footprint." in page.text
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/healthz").json() == {"ok": True}


def test_extra_sites_need_both_the_status_and_the_marker(base):
    from web.engine import check_site

    def extra(kind):
        url = f"{base}/{kind}/{{}}"
        return {"urlMain": base, "url": url, "urlProbe": url, "found": {"code": 200, "text": "profile"},
                "missing": {"code": 404, "text": "profile"}}

    assert check_site("alice", "Extra", extra("status"), 2)["status"] == "found"
    assert check_site("bob", "Extra", extra("status"), 2)["status"] == "not_found"
    assert check_site("bob", "Extra", extra("message"), 2)["status"] == "unverified"  # 200 without the marker
    assert check_site("alice", "Extra", extra("500"), 2)["status"] == "unverified"


def test_catalog_adds_over_a_hundred_sites_and_checks_popular_ones_first():
    from web.engine import SiteCatalog, load_extra_sites

    settings = Settings()
    settings.site_data_source = "local"
    sites = SiteCatalog(settings).get()
    assert len(load_extra_sites()) >= 100
    assert len(sites) >= 580
    assert list(sites)[:3] == ["GitHub", "GitLab", "Reddit"]


def test_asking_again_joins_the_same_search_instead_of_being_busy(base):
    with make_client(base, max_concurrent_searches=1, search_timeout=10) as client:
        first = client.post("/api/search", json={"username": "alice"})
        again = client.post("/api/search", json={"username": "Alice"})
        assert first.status_code == again.status_code == 202
        assert first.json()["id"] == again.json()["id"]
        assert client.post("/api/search", json={"username": "bob"}).status_code == 503
        finish(client, first.json()["id"])


def test_a_site_that_finds_any_username_is_not_reported_as_found(base):
    from web.engine import check_site

    soft = {"urlMain": base, "url": f"{base}/everyone/{{}}", "errorType": "status_code", "regexCheck": "^[a-z]+$"}
    real = {"urlMain": base, "url": f"{base}/status/{{}}", "errorType": "status_code"}
    result = check_site("alice", "Soft", soft, 2)
    assert result["status"] == "unverified" and "any username" in result["reason"]
    assert check_site("alice", "Real", real, 2)["status"] == "found"


def test_a_passing_failure_is_tried_again(base):
    from web.engine import check_site

    flaky = {"urlMain": base, "url": f"{base}/flaky/{{}}", "errorType": "status_code", "regexCheck": "^alice$"}
    FakeSites.flaky_hits = 0
    assert check_site("alice", "Flaky", flaky, 2)["status"] == "found"
    assert FakeSites.flaky_hits == 2

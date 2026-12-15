# Sherlock Web

A light-mode web interface for [Sherlock](https://github.com/sherlock-project/sherlock),
the open-source username search tool. Enter a username, watch each site get
checked, then filter, copy or export the matches.

The search engine is upstream Sherlock, unmodified. Everything added lives in
`web/`, plus `requirements*.txt`, `render.yaml`, `.env.example` and this file.
The Sherlock CLI still works as before; its own documentation is in
[`docs/README.md`](docs/README.md).

## Run it locally

Requires Python 3.10 or newer.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn web.app:app --reload --port 8000
```

Open http://localhost:8000.

## Deploy to Render

1. Fork `sherlock-project/sherlock` on GitHub.
2. Push this code to your fork (from the delivered folder):

   ```bash
   git remote add fork https://github.com/YOUR-NAME/sherlock.git
   git push fork web-app:master
   ```

3. In Render, choose **New > Blueprint** and select the fork. Render reads
   `render.yaml`.
4. Optionally set `GITHUB_URL` to your fork so the GitHub button points there.

To set it up by hand instead, create a **Web Service** with:

| Setting | Value |
| --- | --- |
| Build command | `pip install -r requirements.txt` |
| Start command | `uvicorn web.app:app --host 0.0.0.0 --port $PORT --workers 1 --no-access-log` |
| Health check path | `/healthz` |
| Environment | `PYTHON_VERSION=3.13.5` |

Render supplies `PORT`. **Keep one worker process and one instance**: search
jobs and rate limits are held in memory.

### What to expect on the free plan

- The CPU and memory allowance is small, so a full search can take a few
  minutes. A larger plan is faster; you can then raise `WORKERS`.
- The service sleeps when idle, so the first visit afterwards is slow.
- A restart or deploy discards searches in progress.
- Searches run as background jobs that the page polls, so no single HTTP request
  stays open long enough to hit a proxy timeout.
- Many sites treat requests from cloud servers as bots. Expect more
  "couldn't verify" results on Render than from a home connection.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `SITE_TIMEOUT` | `10` | Seconds to wait for each site. |
| `SEARCH_TIMEOUT` | `150` (`240` in `render.yaml`) | Limit for a whole search. Sites not reached are reported as unverified. |
| `WORKERS` | `20` (`16` in `render.yaml`) | Site checks in flight across all searches. |
| `MAX_CONCURRENT_SEARCHES` | `2` | Further searches get a "busy" message. |
| `RATE_LIMIT_SEARCHES` | `5` | Searches per visitor per window. |
| `RATE_LIMIT_WINDOW` | `600` | Window length in seconds. |
| `GLOBAL_RATE_LIMIT` | `60` | Searches per window across all visitors. |
| `RESULT_TTL` | `900` | Seconds a finished search stays in memory. |
| `SITE_DATA_SOURCE` | `live` | `live` uses upstream's current site list and false-positive exclusions, falling back to the bundled list. `local` uses the bundled list only. |
| `SITES` | empty | Comma-separated site names to restrict searches to. |
| `INCLUDE_NSFW` | `false` | Include sites Sherlock marks as adult. |
| `TRUST_PROXY` | on when on Render | Take the visitor IP from `X-Forwarded-For`. Leave off unless a proxy you control sets it. |
| `GITHUB_URL` | upstream repository | Target of the GitHub button. |

The app needs no API keys or secrets.

## API

| Request | Purpose |
| --- | --- |
| `POST /api/search` with `{"username": "name"}` | Start a search. Returns `202` and a job with an `id`. |
| `GET /api/search/{id}?since=0` | Progress, plus results from position `since`. Pass back `next`. |
| `DELETE /api/search/{id}` | Cancel. |
| `GET /api/config` | Site count and public settings. |
| `GET /healthz` | Health check. |

`state` is `running`, `completed`, `timed_out`, `cancelled` or `failed`. Each
result's `status` is one of:

- `found`: Sherlock detected a public profile.
- `not_found`: the site answered and Sherlock detected no profile.
- `unverified`: timeout, network error, bot protection, HTTP 401/403/429/5xx.
- `invalid`: the site doesn't allow usernames in that format.

The `unverified` rule is stricter than the CLI, which counts many refusals as
"not found". Detection is still heuristic, so check any match that matters.

## Tests

```bash
pip install -r requirements-dev.txt
pytest web/tests
```

The tests run the real Sherlock engine against a small web server on your own
machine, so they need no internet access.

## Responsible use

Only public profile pages are requested. The app does not log in, use proxies or
try to get around bot protection. Use it for lawful purposes, respect each
site's terms, and don't use it to harass or profile people. A matching username
doesn't prove two accounts belong to the same person.

## License and attribution

[MIT](LICENSE), © Sherlock Project and contributors. This interface is not an
official Sherlock Project product. The bundled Schibsted Grotesk font is under
the [SIL Open Font License](web/static/fonts/OFL-LICENSE.txt).

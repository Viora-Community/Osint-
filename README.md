# Sherlock Web

A light-mode web interface for [Sherlock](https://github.com/sherlock-project/sherlock),
the open-source username search tool. Enter a username, watch each site get
checked, then filter, copy or export the matches.

The search engine is upstream Sherlock, unmodified. Each match is double-checked
against a random username; a site that "finds" that one too is shown as
unverified. Everything added lives in
`web/`, plus `requirements*.txt`, `render.yaml`, `.env.example` and this file.
`web/extra_sites.json` adds sites from
[WhatsMyName](https://github.com/WebBreacher/WhatsMyName) by Micah Hoffman,
licensed [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/); that
file stays under the same licence. Upstream's GitHub Actions workflows are removed so they don't run from this
repository. The Sherlock CLI still works as before; its own documentation is in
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

1. In Render, choose **New > Blueprint** and select this repository. Render
   reads `render.yaml`.
2. Optionally set `GITHUB_URL` to this repository so the GitHub button points
   here.

The Blueprint names the service `sherlock-website`, so Render serves it at
`https://sherlock-website.onrender.com`. The domain comes from the service name
in `render.yaml` (`name:`); change it there to change the domain. Renaming a
service on Render creates a new service, so deploy the new one, point
`SHERLOCK_URL` on `viora-auth` at it, then delete the old `sherlock-web`.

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

## Video captions

The Tools page has a **Video captions** card. Choose a video or audio file and it
returns a transcript plus SRT and WebVTT caption files.

How it works: the upload is saved to a temporary folder, ffmpeg pulls out the
sound as 16 kHz mono in one-minute pieces, and each piece is sent to NVIDIA's
hosted [Parakeet](https://build.nvidia.com/nvidia/parakeet-tdt-0_6b-v2) speech
model over gRPC. Word times are joined into captions of at most two lines.

- **Set it up:** create a key at build.nvidia.com and set `NVIDIA_API_KEY`
  (on Render, in the dashboard; `render.yaml` declares it without a value).
  Without a key the card says the tool is off.
- **Privacy:** the sound is sent to NVIDIA. The temporary files are deleted when
  the job ends and the captions are kept in memory for `RESULT_TTL` seconds.
  Transcripts are never logged.
- **Safety:** files are recognised by their contents, not their name, and ffmpeg
  is told which format to read, so playlist or script files that could make it
  read other files or the network are refused. Limits are 50 MB and 10 minutes.
- **ffmpeg:** a system `ffmpeg` is used if present, otherwise the one bundled by
  `imageio-ffmpeg`, so nothing needs installing on Render.
- **Language:** the default model is English only. For other languages, pick a
  multilingual model on build.nvidia.com and set `NVIDIA_ASR_FUNCTION_ID` and
  `NVIDIA_ASR_LANGUAGE` from its API tab.
- Jobs run one at a time, so on the free plan expect a short wait when busy.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `SITE_TIMEOUT` | `8` | Seconds to wait for each site. |
| `SEARCH_TIMEOUT` | `150` (`240` in `render.yaml`) | Limit for a whole search. Sites not reached are reported as unverified. |
| `WORKERS` | `48` | Site checks in flight across all searches. |
| `MAX_CONCURRENT_SEARCHES` | `4` | Further searches get a "busy" message. |
| `RATE_LIMIT_SEARCHES` | `5` | Searches per visitor per window. |
| `RATE_LIMIT_WINDOW` | `600` | Window length in seconds. |
| `GLOBAL_RATE_LIMIT` | `60` | Searches per window across all visitors. |
| `RESULT_TTL` | `900` | Seconds a finished search stays in memory. |
| `SITE_DATA_SOURCE` | `live` | `live` uses upstream's current site list and false-positive exclusions, falling back to the bundled list. `local` uses the bundled list only. |
| `SITES` | empty | Comma-separated site names to restrict searches to. |
| `EXTRA_SITES` | `true` | Also check the sites in `web/extra_sites.json`. |
| `INCLUDE_NSFW` | `false` | Include sites Sherlock marks as adult. |
| `TRUST_PROXY` | on when on Render | Take the visitor IP from `X-Forwarded-For`. Leave off unless a proxy you control sets it. |
| `GITHUB_URL` | upstream repository | Target of the GitHub button. |
| `NVIDIA_API_KEY` | empty (off) | Key from [build.nvidia.com](https://build.nvidia.com). Switches on the video captions tool. |
| `NVIDIA_ASR_FUNCTION_ID` | `d3fe9151-…` (parakeet-tdt-0.6b-v2) | Which NVIDIA speech model to use. Copy another model's function id from its API tab. |
| `NVIDIA_ASR_LANGUAGE` | `en-US` | Language code that model expects. |
| `CAPTION_MAX_MB` | `50` | Largest upload accepted. |
| `CAPTION_MAX_MINUTES` | `10` | Longest clip accepted. |
| `CAPTION_RATE_LIMIT` | `3` | Caption jobs per visitor per window. |
| `VIORA_API_KEY` | empty (off) | Shared secret for the Viora auth server. A request that sends it as `X-Viora-Key` and a user id as `X-Viora-User` is rate limited per Viora user instead of per IP address. Without it those headers are ignored. Set the same value as `SHERLOCK_API_KEY` on `viora-auth`. |

Username search needs no API keys or secrets. `VIORA_API_KEY` is only for the
optional Viora connection, and `NVIDIA_API_KEY` only for video captions.

## API

| Request | Purpose |
| --- | --- |
| `POST /api/search` with `{"username": "name"}` | Start a search. Returns `202` and a job with an `id`. |
| `GET /api/search/{id}?since=0` | Progress, plus results from position `since`. Pass back `next`. |
| `DELETE /api/search/{id}` | Cancel. |
| `POST /api/tools/captions` with the file as the raw request body | Start captions for a video or audio file. Returns `202` and a job with an `id`. |
| `GET /api/tools/captions/{id}` | Progress, then `result` with `text`, `srt`, `vtt` and `cues`. |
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

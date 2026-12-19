# claude-runner

A small HTTP service that runs `claude -p` (Claude Code in headless mode) for other containers on your server. It uses your Pro/Max subscription through a long-lived token, so it stays logged in. Every request is recorded with its token usage.

```
youtube-app ──POST /v1/run──▶ claude-runner ──stdin──▶ claude -p   (no tools, temp dir, no MCP)
            ◀── JSON result ──               ◀─ JSON ──
```

Phase 1 covers: sync `/v1/run`, profiles, a key per calling app, a SQLite job log, structured JSON logs and `/healthz`.
Planned later: async jobs and webhooks, `/v1/usage`, `/metrics`, pausing when a usage limit is hit, and session resume.

## Server setup

```sh
# 1. Shared network that all your app stacks join (once per server)
docker network create services
docker network create claude-kb   # for kb alone, so it can't reach the other apps

# 2. Long-lived subscription token (about 1 year). Run this on any machine with a browser.
claude setup-token
#    Paste the token into the secret file on the server. The container user is uid 10001.
printf '%s' 'sk-ant-oat01-...' > secrets/claude_oauth_token
sudo chown 10001 secrets/claude_oauth_token && chmod 400 secrets/claude_oauth_token

# 3. Create a key for each calling app. Prints the raw key once and stores only its hash.
python3 scripts/add_client.py youtube-app --profiles summarize,classify

# 4. Start
docker compose up -d --build
docker compose logs -f claude-runner
```

Do **not** set `ANTHROPIC_API_KEY` anywhere in this stack. If it were set, the CLI would bill the API instead of using your subscription, so the container refuses to start when it's present. Note that jobs count against the same plan limits as your own Claude and Claude Code use.

`clients.yaml` is reloaded automatically when it changes. After editing `profiles.yaml`, run `docker compose restart`.

## Calling it from another app

Put the app on the `services` network and give it the key:

```yaml
# youtube-app/compose.yml
services:
  youtube-app:
    environment:
      CLAUDE_RUNNER_URL: http://claude-runner:8000
      CLAUDE_RUNNER_KEY: ${CLAUDE_RUNNER_KEY}   # from the app's .env / secret
    networks: [services]
networks:
  services:
    external: true
```

Python apps can copy [clients/python/claude_runner_client.py](clients/python/claude_runner_client.py), which has no dependencies:

```python
from claude_runner_client import ClaudeRunner, ClaudeRunnerError

runner = ClaudeRunner()
try:
    r = runner.run("summarize", "Summarize this transcript in 5 bullets",
                   input=transcript, metadata={"video_id": video_id})
    summary = r.text
except ClaudeRunnerError as e:
    if e.status_code == 429:   # plan usage limit hit, try again later (see e.retry_after)
        ...
```

For structured output, pass `json_schema=` and read `r.structured`.

Raw HTTP:

```sh
curl -X POST http://claude-runner:8000/v1/run -H "X-Runner-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"profile":"summarize","prompt":"Summarize in 3 bullets","input":"<transcript>"}'
```

## API

| Method | Path | Notes |
|---|---|---|
| POST | `/v1/run` | `{profile, prompt, input?, files?, model?, json_schema?, metadata?}` → `{job_id, status, result, structured, usage, cost_usd, duration_ms, num_turns, session_id, model, rate_limits}` |
| GET | `/v1/jobs/{id}` | A stored job. Callers only see their own jobs |
| GET | `/v1/profiles` | The profiles this caller is allowed to use |
| GET | `/healthz` | No key needed. 200 for `ok`/`warn`, 503 for `error` (not logged in, auth failures, expired token, DB down) |
| GET | `/docs` | OpenAPI UI |

Status codes: `200` success · `400/404/413` bad request · `401/403` key or profile not allowed · `429` plan usage or rate limit (`Retry-After`) · `502` the claude run failed · `503` all workers busy · `504` timed out.

`cost_usd` is the API-price equivalent the CLI reports. It's useful for comparing how heavy jobs are, but it isn't money you're charged on a subscription.

## Profiles ([config/profiles.yaml](config/profiles.yaml))

Callers choose a profile by name and can never pass CLI flags. Every run uses `--tools <profile tools>` (`""` means no tools), `--permission-mode dontAsk`, `--strict-mcp-config`, `--setting-sources user`, `--no-session-persistence`, and a fresh empty temp directory. The child process gets an allowlisted environment that never includes `ANTHROPIC_API_KEY`. The container itself runs as non-root, with a read-only root filesystem and every Linux capability dropped.

### Sending files

A profile with file tools (`Read`, `Glob`, `Grep`) can work on files sent with the request:
`"files": {"notes/dns.md": "<base64>"}`. They are written to the job's temp directory, which is deleted
afterwards. `--restricted` confines the tools to that directory, so a run can't read the token, the config or
another job. Paths must be relative, without `..` or names starting with a dot. The total is limited by
`MAX_FILES_BYTES` (50 MB). Profiles without tools, or with a fixed `workdir`, refuse files.

`store_results: false` on a profile keeps its results out of the job log.

If the caller closes the connection, the run is stopped and the job is marked `cancelled by caller`.

## Token expiry

`/healthz` reports `auth.token_days_remaining`, taken from the expiry the CLI includes in each job result. It turns to `warn` 30 days before expiry (`TOKEN_WARN_DAYS`). Until the first job has run, you can set `TOKEN_EXPIRES_AT` as a fallback. To rotate the token, run `claude setup-token` again, overwrite `secrets/claude_oauth_token`, then `docker compose up -d --force-recreate`. Alerts are left to a separate notifications service. Point an uptime monitor at `/healthz`.

## Upgrading the Claude CLI

The CLI version is pinned in `compose.yml` and the `Dockerfile` (`CLAUDE_CODE_VERSION`), and auto-update is turned off. To upgrade, bump the version, then run `docker compose build && docker compose up -d`. Check the health endpoint and run one test job afterwards.

## Data

- Job log: SQLite at `/data/runner.db` in the `runner-data` volume. Include it in backups. Set `STORE_RESULTS=false` to store only metadata and usage.
- Logs: one JSON object per line on stdout (`job queued` / `job finished` with tokens, cost and duration).

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                      # uses tests/fakebin/claude, so no usage is spent

# Run against your local real claude login:
python3 scripts/add_client.py dev --file /tmp/cr/config/clients.yaml && cp config/profiles.yaml /tmp/cr/config/
CONFIG_DIR=/tmp/cr/config DATA_DIR=/tmp/cr/data WORK_ROOT=/tmp/cr/work .venv/bin/uvicorn app.main:app --port 8765
```

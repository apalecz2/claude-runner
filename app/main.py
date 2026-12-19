"""claude-runner HTTP API (phase 1): synchronous runs, job lookup, profiles, health."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from .auth import Client, authenticate, load_clients
from .config import settings
from .db import JobStore, now_iso
from .health import HealthTracker
from .logging_setup import setup_logging
from .models import JobRecord, RunRequest, RunResponse, Usage
from .profiles import Profile, load_profiles
from .runner import RunOutcome, run_claude

log = logging.getLogger("claude_runner")

HTTP_STATUS = {"succeeded": 200, "failed": 502, "timeout": 504, "rate_limited": 429}


class ClientRegistry:
    """Loads clients.yaml and reloads it when the file changes, so adding an app needs no restart."""

    def __init__(self, path: Path):
        self.path = path
        self._mtime: float | None = None
        self._clients: list[Client] = []

    def get(self) -> list[Client]:
        mtime = self.path.stat().st_mtime if self.path.exists() else None
        if mtime != self._mtime:
            self._clients = load_clients(self.path)
            self._mtime = mtime
            log.info("clients loaded", extra={"fields": {"count": len(self._clients)}})
        return self._clients


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    if os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY must not be set; it would switch claude to API billing")
    app.state.profiles = load_profiles(settings.config_dir / "profiles.yaml")
    app.state.clients = ClientRegistry(settings.config_dir / "clients.yaml")
    if not app.state.clients.get():
        log.warning("no clients configured; every /v1 request will be rejected (run scripts/add_client.py)")
    app.state.store = JobStore(settings.db_path)
    interrupted = app.state.store.mark_interrupted_sync()
    if interrupted:
        log.warning("marked interrupted jobs as failed", extra={"fields": {"count": interrupted}})
    app.state.slots = asyncio.Semaphore(settings.max_concurrency)
    app.state.health = HealthTracker(settings.claude_bin, settings.auth_check_interval_s, settings.token_warn_days)
    log.info("claude-runner started", extra={"fields": {
        "profiles": sorted(app.state.profiles), "max_concurrency": settings.max_concurrency}})
    yield
    app.state.store.close()


app = FastAPI(title="claude-runner", version="0.1.0", lifespan=lifespan)


class AccessLog:
    """One line per request (uvicorn's access log is off). Successful health checks are skipped as noise.

    Plain ASGI rather than @app.middleware("http"), which hides client disconnects from the endpoint.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = time.monotonic()
        status = None

        async def send_and_note(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        await self.app(scope, receive, send_and_note)
        request = Request(scope)
        if status is None or (request.url.path == "/healthz" and status == 200):
            return
        log.log(logging.INFO if status < 400 else logging.WARNING, "request", extra={"fields": {
            "method": request.method, "path": request.url.path, "status": status,
            "duration_ms": round((time.monotonic() - start) * 1000),
            "remote": request.client.host if request.client else None,
            "client": getattr(request.state, "client_name", None),
            "user_agent": request.headers.get("user-agent")}})


app.add_middleware(AccessLog)


@app.exception_handler(StarletteHTTPException)
async def log_http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 400 and request.url.path != "/healthz":
        log.warning("request rejected", extra={"fields": {
            "path": request.url.path, "status": exc.status_code, "detail": exc.detail,
            "client": getattr(request.state, "client_name", None)}})
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def log_validation_error(request: Request, exc: RequestValidationError):
    # Field names/locations only; never log request bodies (they may hold whole transcripts).
    errors = [{"loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]
    log.warning("request rejected: invalid body", extra={"fields": {
        "path": request.url.path, "status": 422, "errors": errors,
        "content_type": request.headers.get("content-type")}})
    return await request_validation_exception_handler(request, exc)


def require_client(request: Request, x_runner_key: str | None = Header(default=None)) -> Client:
    client = authenticate(request.app.state.clients.get(), x_runner_key)
    if client is None:
        reason = "missing X-Runner-Key header" if not x_runner_key else "X-Runner-Key not recognised"
        log.warning("auth failed", extra={"fields": {
            "reason": reason, "path": request.url.path,
            "key_prefix": x_runner_key[:6] if x_runner_key else None,  # never log the whole key
            "remote": request.client.host if request.client else None}})
        raise HTTPException(status_code=401, detail=f"missing or invalid X-Runner-Key ({reason})")
    request.state.client_name = client.name
    return client


async def _unless_disconnected(task: asyncio.Task[RunOutcome], request: Request) -> RunOutcome | None:
    """The task's outcome, or None (task stopped) if the caller hangs up: nobody could read the result."""
    while True:
        done, _ = await asyncio.wait({task}, timeout=1)
        if done:
            return task.result()
        if await request.is_disconnected():
            task.cancel()
            await asyncio.wait({task})
            return None


@app.post("/v1/run", response_model=RunResponse, responses={
    429: {"description": "Subscription rate/usage limit hit"}, 502: {"description": "claude run failed"},
    503: {"description": "All workers busy"}, 504: {"description": "Run timed out"}})
async def run(req: RunRequest, request: Request, client: Client = Depends(require_client)):
    profiles: dict[str, Profile] = request.app.state.profiles
    profile = profiles.get(req.profile)
    if profile is None:
        raise HTTPException(404, f"unknown profile {req.profile!r}; see GET /v1/profiles")
    if not client.may_use(profile.name):
        raise HTTPException(403, f"client {client.name!r} may not use profile {profile.name!r}")
    if req.model and not profile.allows_model(req.model):
        allowed = profile.allowed_models if profile.allow_model_override and profile.allowed_models else [profile.model]
        raise HTTPException(400, f"profile {profile.name!r} does not allow model {req.model!r}; "
                                 f"allowed: {', '.join(allowed)} (aliases also match full IDs, e.g. claude-haiku-...)")
    input_bytes = len(req.input.encode())
    if input_bytes > settings.max_input_bytes:
        raise HTTPException(413, f"input exceeds {settings.max_input_bytes} bytes")
    if len(req.prompt.encode()) > settings.max_prompt_bytes:
        raise HTTPException(413, f"prompt exceeds {settings.max_prompt_bytes} bytes")

    if req.files and (not profile.tools or profile.workdir):
        raise HTTPException(400, f"profile {profile.name!r} does not accept files")
    files_bytes = sum(map(len, req.files.values()))
    if files_bytes > settings.max_files_bytes:
        raise HTTPException(413, f"files exceed {settings.max_files_bytes} bytes")

    model = req.model or profile.model
    store: JobStore = request.app.state.store
    job_id = uuid.uuid4().hex
    await store.create(
        job_id=job_id, client=client.name, profile=profile.name, model=model,
        prompt_sha256=hashlib.sha256(req.prompt.encode()).hexdigest(),
        input_bytes=input_bytes, metadata=req.metadata,
    )
    fields = {"job_id": job_id, "client": client.name, "profile": profile.name, "model": model,
              "input_bytes": input_bytes, "files": len(req.files), "files_bytes": files_bytes}
    log.info("job queued", extra={"fields": fields})

    slots: asyncio.Semaphore = request.app.state.slots
    try:
        await asyncio.wait_for(slots.acquire(), timeout=settings.queue_timeout_s)
    except asyncio.TimeoutError:
        await store.update(job_id, status="failed", error="no free worker slot", finished_at=now_iso())
        log.warning("job rejected: busy", extra={"fields": fields})
        return JSONResponse(status_code=503, headers={"Retry-After": "30"},
                            content={"job_id": job_id, "status": "failed", "error": "all workers busy"})
    try:
        await store.update(job_id, status="running", started_at=now_iso())
        task = asyncio.create_task(run_claude(
            claude_bin=settings.claude_bin, profile=profile, prompt=req.prompt, input_text=req.input,
            model=model, json_schema=req.json_schema, work_root=settings.work_root, files=req.files,
        ))
        try:
            outcome = await _unless_disconnected(task, request)
        finally:
            task.cancel()  # no effect once it has finished
        if outcome is None:
            await store.update(job_id, status="failed", error="cancelled by caller", finished_at=now_iso())
            log.info("job cancelled by caller", extra={"fields": fields})
            return Response(status_code=499)  # nobody is listening any more
    except asyncio.CancelledError:
        await store.update(job_id, status="failed", error="cancelled", finished_at=now_iso())
        raise
    finally:
        slots.release()

    request.app.state.health.record_job(
        succeeded=outcome.status == "succeeded", auth_failure=outcome.auth_failure,
        error=outcome.error, credential_expires_at=outcome.credential_expires_at,
    )
    keep = settings.store_results and profile.store_results
    await store.update(
        job_id, status=outcome.status, model=outcome.model or model,
        result=outcome.result if keep else None,
        structured=outcome.structured if keep else None,
        error=outcome.error, cost_usd=outcome.cost_usd, duration_ms=outcome.duration_ms,
        num_turns=outcome.num_turns, session_id=outcome.session_id, finished_at=now_iso(),
        **outcome.usage,
    )
    log.info("job finished", extra={"fields": {
        **fields, "status": outcome.status, "model": outcome.model, "duration_ms": outcome.duration_ms,
        "cost_usd": outcome.cost_usd, **outcome.usage, "error": outcome.error}})

    body = RunResponse(
        job_id=job_id, status=outcome.status, result=outcome.result, structured=outcome.structured,
        usage=Usage(**outcome.usage), cost_usd=outcome.cost_usd, duration_ms=outcome.duration_ms,
        num_turns=outcome.num_turns, session_id=outcome.session_id, model=outcome.model,
        rate_limits=outcome.rate_limits,
    )
    if outcome.status == "succeeded":
        return body
    headers = None
    if outcome.status == "rate_limited":
        wait = max(1, math.ceil(outcome.resets_at - time.time())) if outcome.resets_at else 300
        headers = {"Retry-After": str(wait)}
    return JSONResponse(status_code=HTTP_STATUS[outcome.status], headers=headers,
                        content={**body.model_dump(), "error": outcome.error})


@app.get("/v1/jobs/{job_id}", response_model=JobRecord)
async def get_job(job_id: str, request: Request, client: Client = Depends(require_client)):
    row = await request.app.state.store.get(job_id)
    if row is None or row["client"] != client.name:  # apps only see their own jobs
        raise HTTPException(404, "job not found")
    usage = Usage(**{k: row[k] for k in Usage.model_fields})
    return JobRecord(job_id=row["id"], usage=usage, **{
        k: row[k] for k in ("status", "result", "structured", "cost_usd", "duration_ms", "num_turns",
                            "session_id", "model", "client", "profile", "error", "input_bytes",
                            "metadata", "created_at", "started_at", "finished_at")})


@app.get("/v1/profiles")
async def list_profiles(request: Request, client: Client = Depends(require_client)):
    return {
        name: {"description": p.description, "model": p.model, "tools": p.tools,
               "timeout_s": p.timeout_s, "allow_model_override": p.allow_model_override}
        for name, p in request.app.state.profiles.items() if client.may_use(name)
    }


@app.get("/healthz")
async def healthz(request: Request):
    report = await request.app.state.health.report()
    try:
        await request.app.state.store.ping()
        report["db"] = "ok"
    except Exception as exc:  # noqa: BLE001
        report["db"] = f"error: {exc}"
        report["status"] = "error"
    return JSONResponse(status_code=503 if report["status"] == "error" else 200, content=report)

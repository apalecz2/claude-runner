"""Builds the `claude -p` command line from a profile, runs it, and interprets the outcome."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profiles import Profile

# Only these environment variables reach the CLI. ANTHROPIC_API_KEY is deliberately absent:
# if it were set, the CLI would bill the API instead of using the subscription token.
_ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_AUTOUPDATER",
    "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "CLAUDE_CONFIG_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
)

_RATE_LIMIT_RE = re.compile(
    r"usage limit|out of (?:extra )?usage|rate[ _-]?limit|limit reached|too many requests|overloaded|\b429\b", re.I
)
_AUTH_RE = re.compile(
    r"invalid api key|oauth|not logged in|please run /login|authenticat|unauthori[sz]ed|\b401\b|token (has )?expired",
    re.I,
)


@dataclass
class RunOutcome:
    status: str  # succeeded | failed | timeout | rate_limited
    result: str | None = None
    structured: Any | None = None
    error: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None
    session_id: str | None = None
    model: str | None = None
    credential_expires_at: str | None = None
    auth_failure: bool = False
    rate_limits: list[dict[str, Any]] = field(default_factory=list)

    @property
    def resets_at(self) -> int | None:
        """When the limit that refused this run resets (Unix seconds), if the CLI said."""
        return next((r["resetsAt"] for r in reversed(self.rate_limits)
                     if r.get("status") == "rejected" and r.get("resetsAt")), None)


# Tools that take a path: allowed inside the job's working directory only.
_FILE_TOOLS = {"Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit"}


def build_args(claude_bin: str, profile: Profile, prompt: str, model: str,
               json_schema: dict[str, Any] | None) -> list[str]:
    tools = ",".join(profile.tools)
    args = [
        claude_bin, "-p", prompt,
        "--output-format", "stream-json", "--verbose",  # unlike "json", also reports plan limits
        "--model", model,
        "--tools", tools,                 # "" = no built-in tools at all
        "--permission-mode", "dontAsk",   # anything not explicitly allowed is denied, never prompted
        "--strict-mcp-config",            # no MCP servers
        "--setting-sources", "user",      # only the container's own (empty) user settings
        "--no-session-persistence",       # phase 1: no resume, nothing kept on disk
    ]
    if profile.tools:
        allowed = ",".join(f"{t}(./**)" if t in _FILE_TOOLS else t for t in profile.tools)
        # --restricted confines file tools to the working directory, so a prompt injection
        # can't read the token secret or /proc.
        args += ["--allowedTools", allowed, "--restricted"]
    if profile.system_prompt_append:
        args += ["--append-system-prompt", profile.system_prompt_append]
    if profile.max_turns:
        args += ["--max-turns", str(profile.max_turns)]
    if json_schema is not None:
        args += ["--json-schema", json.dumps(json_schema)]
    return args


def child_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}


def _parse_usage(u: dict[str, Any] | None) -> dict[str, int]:
    u = u or {}
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return {k: int(u.get(k) or 0) for k in keys}


def _primary_model(model_usage: dict[str, Any] | None, fallback: str) -> str:
    if not model_usage:
        return fallback
    # The model with the most output tokens did the actual work.
    return max(model_usage.items(), key=lambda kv: kv[1].get("outputTokens", 0))[0]


def interpret(returncode: int, stdout: bytes, stderr: bytes, requested_model: str) -> RunOutcome:
    text = stdout.decode(errors="replace").strip()
    err_text = stderr.decode(errors="replace").strip()
    data, limits = None, []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            data = event
        elif event.get("type") == "rate_limit_event" and isinstance(event.get("rate_limit_info"), dict):
            limits.append(event["rate_limit_info"])

    if data is None:
        msg = (err_text or text[-4000:] or f"claude exited with code {returncode}")[:4000]
        return _failure(msg, requested_model, limits=limits)

    out = RunOutcome(
        status="succeeded",
        result=data.get("result"),
        structured=data.get("structured_output"),
        usage=_parse_usage(data.get("usage")),
        cost_usd=data.get("total_cost_usd"),
        duration_ms=data.get("duration_ms"),
        num_turns=data.get("num_turns"),
        session_id=data.get("session_id"),
        model=_primary_model(data.get("modelUsage"), requested_model),
        credential_expires_at=data.get("credential_expires_at"),
        rate_limits=limits,
    )
    if returncode != 0 or data.get("is_error") or data.get("subtype") not in (None, "success"):
        detail = str(data.get("result") or err_text or data.get("subtype") or f"exit code {returncode}")[:4000]
        failed = _failure(detail, requested_model, api_status=data.get("api_error_status"), limits=limits)
        failed.usage, failed.cost_usd, failed.duration_ms = out.usage, out.cost_usd, out.duration_ms
        failed.num_turns, failed.session_id, failed.model = out.num_turns, out.session_id, out.model
        return failed
    return out


def _failure(message: str, model: str, api_status: Any = None,
             limits: list[dict[str, Any]] | None = None) -> RunOutcome:
    limits = limits or []
    status = "failed"
    if api_status == 429 or any(r.get("status") == "rejected" for r in limits) or _RATE_LIMIT_RE.search(message):
        status = "rate_limited"
    auth = api_status in (401, 403) or bool(_AUTH_RE.search(message))
    return RunOutcome(status=status, error=message, model=model, auth_failure=auth, rate_limits=limits)


def write_files(root: Path, files: dict[str, bytes]) -> None:
    for rel, content in files.items():  # paths are validated in RunRequest
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


async def run_claude(*, claude_bin: str, profile: Profile, prompt: str, input_text: str,
                     model: str, json_schema: dict[str, Any] | None, work_root: Path,
                     files: dict[str, bytes] | None = None) -> RunOutcome:
    args = build_args(claude_bin, profile, prompt, model, json_schema)

    tmpdir = None
    if profile.workdir:
        cwd = profile.workdir
    else:
        work_root.mkdir(parents=True, exist_ok=True)
        tmpdir = tempfile.mkdtemp(prefix="job-", dir=work_root)
        cwd = tmpdir

    try:
        if files and tmpdir:
            try:
                await asyncio.to_thread(write_files, Path(tmpdir), files)
            except OSError as exc:  # e.g. "a" and "a/b" both sent, or the disk is full
                return RunOutcome(status="failed", error=f"could not write files: {exc}", model=model)
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=child_env(),
            start_new_session=True,  # so we can kill the whole process group on timeout
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input_text.encode()), timeout=profile.timeout_s
            )
        except asyncio.TimeoutError:
            _kill_group(proc)
            await proc.wait()
            return RunOutcome(status="timeout", error=f"timed out after {profile.timeout_s}s", model=model)
        except asyncio.CancelledError:
            _kill_group(proc)
            raise
        return interpret(proc.returncode or 0, stdout, stderr, model)
    except FileNotFoundError:
        return RunOutcome(status="failed", error=f"claude binary not found: {claude_bin}", model=model)
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    import signal

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass

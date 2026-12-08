"""Auth/health tracking. Cheap: never spends usage. Combines `claude auth status` with what real jobs report."""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

from .runner import child_env


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class HealthTracker:
    def __init__(self, claude_bin: str, check_interval_s: int, warn_days: int):
        self.claude_bin = claude_bin
        self.check_interval_s = check_interval_s
        self.warn_days = warn_days
        self._status_cache: dict[str, Any] | None = None
        self._status_checked_at = 0.0
        self._lock = asyncio.Lock()
        # Updated by real jobs:
        self.last_auth_failure: str | None = None
        self.last_success_at: str | None = None
        self.credential_expires_at: str | None = None
        # Manual fallback (e.g. setup-token date + 1 year) if the CLI never reports an expiry.
        self.configured_expiry: str | None = os.environ.get("TOKEN_EXPIRES_AT")

    def record_job(self, *, succeeded: bool, auth_failure: bool, error: str | None,
                   credential_expires_at: str | None) -> None:
        if credential_expires_at:
            self.credential_expires_at = credential_expires_at
        if succeeded:
            self.last_auth_failure = None
            self.last_success_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        elif auth_failure:
            self.last_auth_failure = (error or "authentication failure")[:500]

    async def _auth_status(self) -> dict[str, Any]:
        async with self._lock:
            if self._status_cache and time.monotonic() - self._status_checked_at < self.check_interval_s:
                return self._status_cache
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.claude_bin, "auth", "status", "--json",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=child_env(),
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
                data = json.loads(out.decode() or "{}")
                status = {
                    "logged_in": bool(data.get("loggedIn")),
                    "auth_method": data.get("authMethod"),
                    "subscription": data.get("subscriptionType"),
                    "login_expires_at": data.get("loginExpiresAt"),
                }
            except Exception as exc:  # noqa: BLE001 - report, don't crash health
                status = {"logged_in": None, "error": f"auth status check failed: {exc}"}
            self._status_cache, self._status_checked_at = status, time.monotonic()
            return status

    async def report(self) -> dict[str, Any]:
        auth = await self._auth_status()
        expiry_raw = self.credential_expires_at or auth.get("login_expires_at") or self.configured_expiry
        expiry = _parse_ts(expiry_raw)
        days_left = None
        if expiry:
            days_left = round((expiry - datetime.now(timezone.utc)).total_seconds() / 86400, 1)

        api_key_present = bool(os.environ.get("ANTHROPIC_API_KEY"))
        problems: list[str] = []
        warnings: list[str] = []
        if api_key_present:
            problems.append("ANTHROPIC_API_KEY is set; calls would be billed to the API")
        if auth.get("logged_in") is False:
            problems.append("claude reports not logged in")
        if self.last_auth_failure:
            problems.append(f"last job failed authentication: {self.last_auth_failure}")
        if days_left is not None and days_left <= 0:
            problems.append("credential expired")
        elif days_left is not None and days_left <= self.warn_days:
            warnings.append(f"credential expires in {days_left} days")
        if days_left is None:
            warnings.append("credential expiry unknown (set TOKEN_EXPIRES_AT or run one job)")

        return {
            "status": "error" if problems else ("warn" if warnings else "ok"),
            "problems": problems,
            "warnings": warnings,
            "auth": {
                **auth,
                "auth_ok": not problems,
                "credential_expires_at": expiry.isoformat() if expiry else None,
                "token_days_remaining": days_left,
                "last_success_at": self.last_success_at,
            },
        }

"""Minimal client for claude-runner. Stdlib only: copy this file into any Python app.

    from claude_runner_client import ClaudeRunner
    runner = ClaudeRunner()  # reads CLAUDE_RUNNER_URL and CLAUDE_RUNNER_KEY from the environment
    summary = runner.run("summarize", "Summarize this transcript in 5 bullets", input=transcript).text
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class ClaudeRunnerError(Exception):
    def __init__(self, message: str, status_code: int | None = None, body: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body or {}
        self.job_id = self.body.get("job_id")
        self.retry_after = None


@dataclass
class RunResult:
    text: str | None
    structured: Any
    job_id: str
    raw: dict[str, Any]


class ClaudeRunner:
    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 timeout_s: float = 660, retries: int = 2, retry_on_rate_limit: bool = False):
        self.base_url = (base_url or os.environ.get("CLAUDE_RUNNER_URL", "http://claude-runner:8000")).rstrip("/")
        self.api_key = api_key or os.environ["CLAUDE_RUNNER_KEY"]
        self.timeout_s = timeout_s
        self.retries = retries
        # Usage-limit 429s usually last minutes to hours; retrying immediately just wastes time.
        self.retry_on_rate_limit = retry_on_rate_limit

    def run(self, profile: str, prompt: str, input: str = "", *, model: str | None = None,
            json_schema: dict[str, Any] | None = None, metadata: dict[str, Any] | None = None) -> RunResult:
        payload: dict[str, Any] = {"profile": profile, "prompt": prompt, "input": input,
                                   "metadata": metadata or {}}
        if model:
            payload["model"] = model
        if json_schema is not None:
            payload["json_schema"] = json_schema
        body = self._request("POST", "/v1/run", payload)
        return RunResult(text=body.get("result"), structured=body.get("structured"),
                         job_id=body["job_id"], raw=body)

    def job(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/jobs/{job_id}")

    def profiles(self) -> dict[str, Any]:
        return self._request("GET", "/v1/profiles")

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(payload).encode() if payload is not None else None
        attempt = 0
        while True:
            req = urllib.request.Request(
                self.base_url + path, data=data, method=method,
                headers={"X-Runner-Key": self.api_key, "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                try:
                    body = json.loads(e.read() or b"{}")
                except ValueError:
                    body = {}
                retryable = e.code == 503 or (e.code == 429 and self.retry_on_rate_limit)
                if retryable and attempt < self.retries:
                    attempt += 1
                    time.sleep(min(float(e.headers.get("Retry-After") or 5), 60) * attempt)
                    continue
                msg = body.get("error") or body.get("detail") or f"HTTP {e.code}"
                err = ClaudeRunnerError(f"claude-runner {e.code}: {msg}", e.code, body)
                err.retry_after = e.headers.get("Retry-After")
                raise err from None
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                # Only retry failures to connect. A timeout or reset mid-request may mean the
                # job already ran, and retrying would spend usage twice.
                if isinstance(e, urllib.error.URLError) and attempt < self.retries:
                    attempt += 1
                    time.sleep(2 * attempt)
                    continue
                raise ClaudeRunnerError(f"claude-runner unreachable: {e}") from e

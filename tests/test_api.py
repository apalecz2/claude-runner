import base64
import os
import sqlite3

from conftest import KEY_A, KEY_B

A = {"X-Runner-Key": KEY_A}
B = {"X-Runner-Key": KEY_B}


def run(client, headers=A, **body):
    payload = {"profile": "summarize", "prompt": "Summarize", "input": "hello transcript", **body}
    return client.post("/v1/run", json=payload, headers=headers)


def test_success_returns_result_usage_and_logs_job(client):
    r = run(client, metadata={"video_id": "abc"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "succeeded"
    assert body["result"] == "echo:hello transcript"
    assert body["usage"] == {"input_tokens": 10, "output_tokens": 5,
                             "cache_creation_input_tokens": 100, "cache_read_input_tokens": 50}
    assert body["cost_usd"] == 0.0012
    job = client.get(f"/v1/jobs/{body['job_id']}", headers=A).json()
    assert job["client"] == "app-a" and job["profile"] == "summarize"
    assert job["metadata"] == {"video_id": "abc"} and job["input_bytes"] == len("hello transcript")
    assert job["finished_at"] and job["result"] == "echo:hello transcript"


def test_cli_flags_lock_down_tools_and_env(client):
    run(client)
    call = client.calls()[-1]
    a = call["args"]
    assert a[a.index("--tools") + 1] == ""
    assert a[a.index("--permission-mode") + 1] == "dontAsk"
    assert "--strict-mcp-config" in a and "--bare" not in a and "--allowedTools" not in a
    assert a[a.index("--model") + 1] == "sonnet"
    assert call["stdin"] == "hello transcript"
    assert os.path.basename(call["cwd"]).startswith("job-")
    assert "ANTHROPIC_API_KEY" not in call["env"] and "CLAUDE_CODE_OAUTH_TOKEN" in call["env"]
    # temp workdir is cleaned up
    assert not os.path.exists(call["cwd"])


def test_tool_profile_passes_allowed_tools_and_max_turns(client):
    r = client.post("/v1/run", json={"profile": "tooly", "prompt": "x"}, headers=A)
    assert r.status_code == 200
    a = client.calls()[-1]["args"]
    assert a[a.index("--tools") + 1] == "Read,Grep"
    assert a[a.index("--allowedTools") + 1] == "Read(./**),Grep(./**)"
    assert "--restricted" in a  # file tools can't leave the job's directory
    assert a[a.index("--max-turns") + 1] == "5"


def test_auth_required_and_scoped(client):
    assert run(client, headers={}).status_code == 401
    assert run(client, headers={"X-Runner-Key": "nope"}).status_code == 401
    assert run(client, headers=B).status_code == 403  # app-b may only use classify
    assert set(client.get("/v1/profiles", headers=B).json()) == {"classify"}


def test_jobs_are_private_to_their_client(client):
    job_id = run(client).json()["job_id"]
    assert client.get(f"/v1/jobs/{job_id}", headers=B).status_code == 404


def test_validation(client):
    assert run(client, profile="nope").status_code == 404
    assert run(client, model="claude-made-up").status_code == 400
    assert run(client, model="haiku").status_code == 200
    r = client.post("/v1/run", json={"profile": "classify", "prompt": "x", "model": "opus"}, headers=A)
    assert r.status_code == 400  # classify doesn't allow overrides


def test_structured_output(client):
    r = client.post("/v1/run", headers=A, json={
        "profile": "classify", "prompt": "label it", "input": "song",
        "json_schema": {"type": "object", "properties": {"label": {"type": "string"}}}})
    assert r.status_code == 200 and r.json()["structured"] == {"label": "music"}
    a = client.calls()[-1]["args"]
    assert "--json-schema" in a


def test_rate_limit_maps_to_429(client):
    r = run(client, prompt="RATELIMIT")
    assert r.status_code == 429 and 3500 < int(r.headers["Retry-After"]) <= 3600  # the real reset time
    assert r.json()["rate_limits"][0]["status"] == "rejected"
    assert r.json()["status"] == "rate_limited"
    assert client.get(f"/v1/jobs/{r.json()['job_id']}", headers=A).json()["status"] == "rate_limited"


def test_cli_failure_maps_to_502(client):
    r = run(client, prompt="GARBAGE")
    assert r.status_code == 502 and "nonsense" in r.json()["error"]


def test_timeout_maps_to_504(client):
    r = client.post("/v1/run", json={"profile": "slow", "prompt": "SLEEP"}, headers=A)
    assert r.status_code == 504 and r.json()["status"] == "timeout"


def test_health_ok_then_error_after_auth_failure_then_recovers(client):
    h = client.get("/healthz")
    assert h.status_code == 200
    run(client)  # learns credential expiry from the job output
    h = client.get("/healthz").json()
    assert h["status"] == "ok" and h["auth"]["token_days_remaining"] > 0

    assert run(client, prompt="AUTHFAIL").status_code == 502
    h = client.get("/healthz")
    assert h.status_code == 503 and "authentication" in h.json()["problems"][0]

    run(client)
    assert client.get("/healthz").status_code == 200


def test_restart_marks_running_jobs_interrupted(env):
    import importlib
    import app.config, app.main
    from fastapi.testclient import TestClient
    importlib.reload(app.config); importlib.reload(app.main)
    with TestClient(app.main.app):
        pass
    db = env["tmp"] / "data" / "runner.db"
    con = sqlite3.connect(db)
    con.execute("INSERT INTO jobs (id, client, profile, status, created_at) VALUES ('x','a','p','running','t')")
    con.commit(); con.close()
    importlib.reload(app.main)
    with TestClient(app.main.app):
        pass
    con = sqlite3.connect(db)
    assert con.execute("SELECT status, error FROM jobs WHERE id='x'").fetchone() == \
        ("failed", "interrupted by service restart")


def test_refuses_to_start_with_api_key(env, monkeypatch):
    import importlib
    import pytest
    import app.config, app.main
    from fastapi.testclient import TestClient
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-xxx")
    importlib.reload(app.config); importlib.reload(app.main)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        with TestClient(app.main.app):
            pass


def test_rejected_requests_are_logged(client, caplog):
    import logging
    caplog.set_level(logging.INFO)
    run(client, headers={"X-Runner-Key": "crk_wrongkey"})
    client.post("/v1/run", json={"profile": "summarize", "text": "wrong field"}, headers=A)
    run(client, headers=B)
    recs = [(r.getMessage(), getattr(r, "fields", {})) for r in caplog.records]
    auth = [f for m, f in recs if m == "auth failed"]
    assert auth and auth[0]["reason"] == "X-Runner-Key not recognised" and auth[0]["key_prefix"] == "crk_wr"
    bad = [f for m, f in recs if m == "request rejected: invalid body"]
    assert bad and any(e["loc"] == ("body", "prompt") for e in bad[0]["errors"])
    assert any(m == "request rejected" and f["status"] == 403 for m, f in recs)
    statuses = [f["status"] for m, f in recs if m == "request"]
    assert statuses == [401, 422, 403]
    assert "crk_wrongkey" not in caplog.text


def test_full_model_ids_match_aliases(client):
    # summarize allows [haiku, sonnet, opus]: full IDs of those families are accepted and passed through
    r = run(client, model="claude-haiku-5-5")
    assert r.status_code == 200, r.text
    a = client.calls()[-1]["args"]
    assert a[a.index("--model") + 1] == "claude-haiku-5-5"
    assert run(client, model="claude-sonnet-5-5-20261001").status_code == 200
    assert run(client, model="claude-fable-5-2").status_code == 400  # family not in allowed list
    assert run(client, model="claude-haikufoo").status_code == 400
    # classify has no override, but its own model's full ID is still fine; another family is not
    body = {"profile": "classify", "prompt": "x"}
    assert client.post("/v1/run", json={**body, "model": "claude-haiku-5-5"}, headers=A).status_code == 200
    r = client.post("/v1/run", json={**body, "model": "claude-opus-5-5"}, headers=A)
    assert r.status_code == 400 and "allowed: haiku" in r.json()["detail"]


def send_files(client, files, profile="tooly", **body):
    encoded = {k: base64.b64encode(v).decode() for k, v in files.items()}
    return client.post("/v1/run", headers=A, json={"profile": profile, "prompt": "x", "files": encoded, **body})


def test_files_are_placed_in_the_job_dir_and_removed(client):
    r = send_files(client, {"notes/dns.md": b"# DNS", "a.txt": b"hi"})
    assert r.status_code == 200, r.text
    call = client.calls()[-1]
    assert call["files"] == {"notes/dns.md": "# DNS", "a.txt": "hi"}
    assert not os.path.exists(call["cwd"])
    assert r.json()["rate_limits"][0]["status"] == "allowed"


def test_unsafe_file_paths_are_rejected(client):
    for path in ["/etc/x", "../x", "a/../x", "a//b", "", ".claude/settings.json", "a/.mcp.json", "a\\b", "a\0b", "./a"]:
        assert send_files(client, {path: b"x"}).status_code == 422, path
    assert client.calls() == []


def test_files_need_a_tool_profile_without_a_fixed_workdir(client, monkeypatch, tmp_path):
    import dataclasses
    assert send_files(client, {"a": b"x"}, profile="summarize").status_code == 400
    profiles = client.app.state.profiles
    monkeypatch.setitem(profiles, "tooly", dataclasses.replace(profiles["tooly"], workdir=str(tmp_path)))
    assert send_files(client, {"a": b"x"}).status_code == 400
    assert not (tmp_path / "a").exists()


def test_files_size_limit_and_name_clash(client, monkeypatch):
    import dataclasses
    import app.main
    r = send_files(client, {"a": b"x", "a/b": b"y"})
    assert r.status_code == 502 and "could not write files" in r.json()["error"]
    monkeypatch.setattr(app.main, "settings", dataclasses.replace(app.main.settings, max_files_bytes=3))
    assert send_files(client, {"a": b"xx", "b": b"yy"}).status_code == 413


def test_kb_profiles_do_not_store_results(client):
    r = send_files(client, {"a": b"x"}, profile="kb-read", input="task")
    assert r.status_code == 200 and r.json()["result"] == "echo:task"
    job = client.get(f"/v1/jobs/{r.json()['job_id']}", headers=A).json()
    assert job["result"] is None and job["usage"]["input_tokens"] == 10


def test_hanging_up_stops_the_run(env):
    """Over a real socket: the test client can't disconnect part-way."""
    import http.client
    import json
    import socket
    import subprocess
    import sys
    import time
    from conftest import ROOT

    def wait_for(check, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            try:
                if value := check():
                    return value
            except (OSError, ValueError, TypeError, sqlite3.Error):
                pass
            time.sleep(0.1)
        raise AssertionError("timed out")

    def alive(pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], cwd=ROOT,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_for(lambda: socket.create_connection(("127.0.0.1", port), 1).close() is None)
        conn = http.client.HTTPConnection("127.0.0.1", port)
        conn.request("POST", "/v1/run", json.dumps({"profile": "summarize", "prompt": "SLEEP"}),
                     {**A, "Content-Type": "application/json"})
        call = wait_for(lambda: json.loads(env["args_log"].read_text()))
        assert alive(call["pid"])
        conn.close()
        wait_for(lambda: not alive(call["pid"]))
        db = env["tmp"] / "data" / "runner.db"
        wait_for(lambda: sqlite3.connect(db).execute("SELECT error FROM jobs").fetchone()[0] == "cancelled by caller")
        wait_for(lambda: not os.path.exists(call["cwd"]))
    finally:
        server.kill()
        server.wait(10)

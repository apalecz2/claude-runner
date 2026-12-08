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
    assert a[a.index("--allowedTools") + 1] == "Read,Grep"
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
    assert r.status_code == 429 and r.headers["Retry-After"]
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

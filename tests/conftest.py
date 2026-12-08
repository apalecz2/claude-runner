import hashlib
import importlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
FAKE = ROOT / "tests" / "fakebin" / "claude"
KEY_A, KEY_B = "crk_test_a", "crk_test_b"


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "profiles.yaml").write_text((ROOT / "config" / "profiles.yaml").read_text() + """
slow:
  model: haiku
  tools: []
  timeout_s: 1
tooly:
  model: sonnet
  tools: [Read, Grep]
  max_turns: 5
""")
    (cfg / "clients.yaml").write_text(
        f'app-a:\n  key_sha256: "{hashlib.sha256(KEY_A.encode()).hexdigest()}"\n  profiles: ["*"]\n'
        f'app-b:\n  key_sha256: "{hashlib.sha256(KEY_B.encode()).hexdigest()}"\n  profiles: [classify]\n'
    )
    args_log = tmp_path / "args.jsonl"
    monkeypatch.setenv("CLAUDE_BIN", str(FAKE))
    monkeypatch.setenv("CONFIG_DIR", str(cfg))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("TOKEN_EXPIRES_AT", raising=False)
    return {"tmp": tmp_path, "args_log": args_log}


@pytest.fixture
def client(env):
    import app.config, app.main
    importlib.reload(app.config)
    importlib.reload(app.main)
    with TestClient(app.main.app) as c:
        c.calls = lambda: [json.loads(l) for l in env["args_log"].read_text().splitlines()] \
            if env["args_log"].exists() else []
        c.env = env
        yield c

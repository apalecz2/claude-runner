"""Runtime settings, read from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    claude_bin: str = field(default_factory=lambda: os.environ.get("CLAUDE_BIN", "claude"))
    config_dir: Path = field(default_factory=lambda: Path(os.environ.get("CONFIG_DIR", "/config")))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "/data")))
    work_root: Path = field(default_factory=lambda: Path(os.environ.get("WORK_ROOT", "/tmp/claude-runner")))
    max_concurrency: int = field(default_factory=lambda: _env_int("MAX_CONCURRENCY", 2))
    # Maximum time a sync request may wait for a free worker slot.
    queue_timeout_s: int = field(default_factory=lambda: _env_int("QUEUE_TIMEOUT_S", 120))
    store_results: bool = field(default_factory=lambda: _env_bool("STORE_RESULTS", True))
    max_input_bytes: int = field(default_factory=lambda: _env_int("MAX_INPUT_BYTES", 10 * 1024 * 1024))
    max_prompt_bytes: int = field(default_factory=lambda: _env_int("MAX_PROMPT_BYTES", 100 * 1024))
    max_files_bytes: int = field(default_factory=lambda: _env_int("MAX_FILES_BYTES", 50 * 1024 * 1024))
    # How often /healthz may re-run `claude auth status` (seconds).
    auth_check_interval_s: int = field(default_factory=lambda: _env_int("AUTH_CHECK_INTERVAL_S", 300))
    # Days-remaining threshold below which /healthz reports "warn".
    token_warn_days: int = field(default_factory=lambda: _env_int("TOKEN_WARN_DAYS", 30))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "runner.db"


settings = Settings()

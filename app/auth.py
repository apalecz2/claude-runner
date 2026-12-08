"""Per-app API keys (X-Runner-Key). Keys are stored as SHA-256 hashes in clients.yaml."""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Client:
    name: str
    key_sha256: str
    profiles: list[str] = field(default_factory=lambda: ["*"])  # "*" = any profile

    def may_use(self, profile: str) -> bool:
        return "*" in self.profiles or profile in self.profiles


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def load_clients(path: Path) -> list[Client]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text()) or {}
    return [Client(name=name, **(cfg or {})) for name, cfg in raw.items()]


def authenticate(clients: list[Client], presented_key: str | None) -> Client | None:
    if not presented_key:
        return None
    digest = hash_key(presented_key)
    match = None
    for c in clients:  # compare against all, constant-time per entry
        if hmac.compare_digest(c.key_sha256, digest):
            match = c
    return match

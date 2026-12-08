"""Profiles: named, pre-approved CLI configurations that callers select by name."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Profile:
    name: str
    model: str
    tools: list[str] = field(default_factory=list)  # [] -> no built-in tools at all
    allow_model_override: bool = False
    allowed_models: list[str] = field(default_factory=list)
    system_prompt_append: str | None = None
    timeout_s: int = 300
    max_turns: int | None = None  # only passed if set; leave unset for no-tool profiles
    workdir: str | None = None  # None -> fresh empty temp dir per job
    description: str = ""


def load_profiles(path: Path) -> dict[str, Profile]:
    raw = yaml.safe_load(path.read_text()) or {}
    profiles: dict[str, Profile] = {}
    for name, cfg in raw.items():
        cfg = dict(cfg or {})
        if "model" not in cfg:
            raise ValueError(f"profile {name!r} must set a model")
        profiles[name] = Profile(name=name, **cfg)
    if not profiles:
        raise ValueError(f"no profiles defined in {path}")
    return profiles

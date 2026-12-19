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
    store_results: bool = True  # False -> results never reach the job log, whatever STORE_RESULTS says
    description: str = ""

    def allows_model(self, requested: str) -> bool:
        """True if `requested` may be used with this profile.

        An alias in the profile ("haiku", "sonnet", "opus") also matches full model IDs of
        that family, e.g. "claude-haiku-5-5" or "claude-sonnet-5-5-20261001".
        """
        if requested == self.model:
            return True
        if not self.allow_model_override:
            return _matches(requested, [self.model])
        return not self.allowed_models or _matches(requested, self.allowed_models)


def _matches(requested: str, allowed: list[str]) -> bool:
    req = requested.strip().lower()
    for entry in allowed:
        entry = entry.strip().lower()
        if req == entry:
            return True
        if not entry.startswith("claude-") and req.startswith(f"claude-{entry}-"):
            return True
    return False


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

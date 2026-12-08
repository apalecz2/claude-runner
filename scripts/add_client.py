#!/usr/bin/env python3
"""Create an API key for a calling app and add its hash to config/clients.yaml.

Usage: python scripts/add_client.py youtube-app [--profiles summarize,classify] [--file config/clients.yaml]
The raw key is printed once; put it in the calling app's secrets as CLAUDE_RUNNER_KEY.
"""
import argparse
import hashlib
import re
import secrets
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("name")
parser.add_argument("--profiles", default="*", help='comma-separated profile names, or "*" (default)')
parser.add_argument("--file", default=str(Path(__file__).resolve().parent.parent / "config" / "clients.yaml"))
args = parser.parse_args()

if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.name):
    sys.exit("name must be lowercase letters, digits, - or _")

path = Path(args.file)
existing = path.read_text() if path.exists() else ""
if re.search(rf"^{re.escape(args.name)}:", existing, re.M):
    sys.exit(f"{args.name} already exists in {path}; remove it first to rotate its key")

key = "crk_" + secrets.token_urlsafe(32)
digest = hashlib.sha256(key.encode()).hexdigest()
profiles = [p.strip() for p in args.profiles.split(",") if p.strip()]
entry = f'{args.name}:\n  key_sha256: "{digest}"\n  profiles: [{", ".join(repr(p) if p == "*" else p for p in profiles)}]\n'

if existing and not existing.endswith("\n"):
    existing += "\n"
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(existing + entry)
print(f"Added {args.name} to {path}")
print(f"\nAPI key (shown once, store it in the {args.name} app as CLAUDE_RUNNER_KEY):\n\n  {key}\n")

#!/bin/sh
set -eu

# Subscription auth only. If ANTHROPIC_API_KEY were present the CLI would silently bill the API.
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  echo "FATAL: ANTHROPIC_API_KEY is set. Remove it; claude-runner uses CLAUDE_CODE_OAUTH_TOKEN only." >&2
  exit 1
fi

# Load the long-lived token from `claude setup-token` out of the Docker secret.
SECRET_FILE="${CLAUDE_OAUTH_TOKEN_FILE:-/run/secrets/claude_oauth_token}"
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && [ -r "$SECRET_FILE" ]; then
  CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$SECRET_FILE")"
  export CLAUDE_CODE_OAUTH_TOKEN
fi
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
  echo "FATAL: no token. Put the output of 'claude setup-token' in secrets/claude_oauth_token" >&2
  exit 1
fi

mkdir -p "${WORK_ROOT:-/tmp/claude-runner}"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log

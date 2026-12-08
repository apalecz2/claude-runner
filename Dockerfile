# syntax=docker/dockerfile:1

# Pinned on purpose: rebuild with a new version deliberately, never auto-update.
ARG CLAUDE_CODE_VERSION=2.1.337
ARG NODE_IMAGE=node:22-bookworm-slim

# --- Stage 1: install the Claude Code CLI into /opt/claude ---
FROM ${NODE_IMAGE} AS claude
ARG CLAUDE_CODE_VERSION
RUN npm install -g --prefix /opt/claude "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && /opt/claude/bin/claude --version

# --- Stage 2: Python app + node runtime + CLI ---
FROM python:3.12-slim-bookworm
ARG CLAUDE_CODE_VERSION

COPY --from=claude /usr/local/bin/node /usr/local/bin/node
COPY --from=claude /opt/claude /opt/claude

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --home-dir /home/runner --shell /usr/sbin/nologin runner \
 && mkdir -p /data /config \
 && chown runner:runner /data /home/runner

WORKDIR /srv
# Install only the dependencies first (cached layer); the app runs from /srv and isn't pip-installed.
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
 && pip install --no-cache-dir -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt
COPY app ./app
COPY config/profiles.yaml /config/profiles.yaml
COPY entrypoint.sh /usr/local/bin/entrypoint.sh

ENV PATH="/opt/claude/bin:${PATH}" \
    HOME=/home/runner \
    PYTHONUNBUFFERED=1 \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    CONFIG_DIR=/config \
    DATA_DIR=/data \
    WORK_ROOT=/tmp/claude-runner \
    CLAUDE_CODE_VERSION=${CLAUDE_CODE_VERSION}

USER runner
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=25s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=20).status==200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]

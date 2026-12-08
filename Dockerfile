# One image for every service; each service runs one script (see compose.yaml).
FROM python:3.12-slim

# git and curl for the agent's own work; ripgrep for its searches; tzdata so
# TZ (your timezone) works. Node.js runs pi, the agent itself.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git ripgrep tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.7.0 \
    && npm cache clean --force
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Everything runs as an ordinary user, never root.
RUN useradd --create-home --uid 1000 agent \
    && mkdir -p /run/agent-secrets && chown agent /run/agent-secrets
# Owned by root, so the agent can't change how secrets get used (see the file).
COPY --chmod=755 bin/with-secrets /usr/local/bin/with-secrets
# For a side session to see what a background task is doing (worker.py).
COPY --chmod=755 bin/progress /usr/local/bin/progress
USER agent
WORKDIR /app
# Mount points for the volumes, created as `agent` so the volumes are writable by it.
RUN mkdir -p data/agent-home data/workspace.git agent/sites agent/sites-data agent/history

ENV PATH=/app/.venv/bin:/home/agent/.local/bin:$PATH \
    PYTHONUNBUFFERED=1

COPY --chown=agent pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --python-preference only-system
COPY --chown=agent . .

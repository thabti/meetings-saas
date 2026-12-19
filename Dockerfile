# Meetings Cloud — Multi-tenant SaaS image for Google Cloud Run
FROM python:3.12-slim

# Node.js + Claude Code CLI enables per-user & platform CLAUDE_CODE_OAUTH_TOKEN (Pro / Max / Team tokens)
RUN apt-get update && apt-get install -y --no-install-recommends \
      nodejs npm ca-certificates tzdata curl \
    && npm install -g @anthropic-ai/claude-code \
    && npm cache clean --force \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app
WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --chown=app:app src /app/src
COPY --chown=app:app docs /app/docs
COPY --chown=app:app desktop/meetings-tray /app/desktop/meetings-tray

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    CLAUDE_BIN=/usr/local/bin/claude \
    PORT=8080

USER app
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT:-8080}/healthz" || exit 1

CMD ["sh", "-c", "exec uvicorn saas.app:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*'"]

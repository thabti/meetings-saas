# Meetings for Google Cloud Run (or any container host). For a computer, use install.sh / install.ps1 instead.
# This image only serves the dashboard and runs the text-only AI jobs (summaries, Reload actions) on notes stored in a mounted folder / GCS bucket.
FROM python:3.12-slim

# Node is only needed for the Claude Code and Codex CLIs (the AI fallbacks); the app itself is stdlib Python.
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm tzdata ca-certificates \
 && npm install -g @anthropic-ai/claude-code @openai/codex \
 && npm cache clean --force && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app \
 && mkdir -p /home/app/meetings/logs /home/app/meetings/cache /data \
 && chown -R app:app /home/app /data

WORKDIR /app
COPY --chown=app:app . /app

ENV PYTHONUNBUFFERED=1 \
    MEETING_NOTES_DIR=/data/Meetings \
    MEETING_DASH_BIND=0.0.0.0 \
    MEETING_LOG_DIR=/home/app/meetings/logs \
    MEETINGS_CACHE=/home/app/meetings/cache \
    MEETINGS_HOME=/home/app/meetings \
    MEETINGS_INSTANCE=cloud \
    MEETINGS_LLM_ORDER=codex,claude \
    MEETINGS_REFRESH_STEPS=rollup.py,projects.py \
    MEETING_ALLOWED_HOSTS=.run.app \
    CLAUDE_BIN=/usr/local/bin/claude \
    CODEX_BIN=/usr/local/bin/codex \
    ANARLOG_DB=/nonexistent/app.db

USER app
EXPOSE 8080
# Cloud Run sets $PORT (8080 by default)
CMD ["sh", "-c", "MEETING_DASH_PORT=${PORT:-8080} exec python3 -X utf8 -I src/meetings server.py"]

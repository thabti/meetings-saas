"""Neon PostgreSQL connection pool, schema migrations, and multi-tenant data access layer."""
from __future__ import annotations

import datetime as dt
import json
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    google_sub TEXT UNIQUE NOT NULL,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sessions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT UNIQUE NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    ip_address TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    redirect_to TEXT NOT NULL DEFAULT '/',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    access_token_enc TEXT NOT NULL,
    refresh_token_enc TEXT,
    token_expiry TIMESTAMPTZ,
    scopes TEXT[] NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, provider)
);

CREATE TABLE IF NOT EXISTS ai_credentials (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    secret_enc TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, provider)
);
CREATE INDEX IF NOT EXISTS idx_ai_credentials_user ON ai_credentials(user_id);

CREATE TABLE IF NOT EXISTS projects (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#4f46e5',
    status TEXT NOT NULL DEFAULT 'active',
    summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_projects_user ON projects(user_id);

CREATE TABLE IF NOT EXISTS meetings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'upload',
    title TEXT NOT NULL,
    meeting_date DATE NOT NULL,
    start_time TIMESTAMPTZ,
    end_time TIMESTAMPTZ,
    attendees JSONB NOT NULL DEFAULT '[]'::jsonb,
    calendar_event_id TEXT NOT NULL DEFAULT '',
    drive_file_id TEXT NOT NULL DEFAULT '',
    drive_url TEXT NOT NULL DEFAULT '',
    summary_md TEXT NOT NULL DEFAULT '',
    decisions JSONB NOT NULL DEFAULT '[]'::jsonb,
    transcript_text TEXT NOT NULL DEFAULT '',
    raw_md TEXT NOT NULL DEFAULT '',
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    reviewed BOOLEAN NOT NULL DEFAULT FALSE,
    search_tsv TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(summary_md, '')), 'B') ||
        setweight(to_tsvector('english', coalesce(transcript_text, '')), 'C')
    ) STORED,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_meetings_user_date ON meetings(user_id, meeting_date DESC);
CREATE INDEX IF NOT EXISTS idx_meetings_search_tsv ON meetings USING GIN(search_tsv);

CREATE TABLE IF NOT EXISTS meeting_digests (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    meeting_id UUID NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    data JSONB NOT NULL DEFAULT '{}'::jsonb,
    provider_used TEXT NOT NULL DEFAULT '',
    model_used TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_meeting_digests_lookup ON meeting_digests(user_id, meeting_id, kind, created_at DESC);

CREATE TABLE IF NOT EXISTS actions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    meeting_id UUID REFERENCES meetings(id) ON DELETE SET NULL,
    project_id UUID REFERENCES projects(id) ON DELETE SET NULL,
    action_key TEXT NOT NULL,
    text TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    due_date TEXT NOT NULL DEFAULT '',
    done BOOLEAN NOT NULL DEFAULT FALSE,
    done_at TIMESTAMPTZ,
    pinned BOOLEAN NOT NULL DEFAULT FALSE,
    priority TEXT NOT NULL DEFAULT 'normal',
    source TEXT NOT NULL DEFAULT 'ai',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, action_key)
);
CREATE INDEX IF NOT EXISTS idx_actions_user_done ON actions(user_id, done, pinned DESC, created_at DESC);

CREATE TABLE IF NOT EXISTS meeting_projects (
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    meeting_id UUID NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, meeting_id, project_id)
);

CREATE TABLE IF NOT EXISTS meeting_links (
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_meeting_id UUID NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    target_meeting_id UUID NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, source_meeting_id, target_meeting_id)
);

CREATE TABLE IF NOT EXISTS calendar_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    google_event_id TEXT NOT NULL,
    title TEXT NOT NULL,
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ,
    attendees JSONB NOT NULL DEFAULT '[]'::jsonb,
    hangout_link TEXT NOT NULL DEFAULT '',
    html_link TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    prep_brief JSONB NOT NULL DEFAULT '{}'::jsonb,
    prep_updated_at TIMESTAMPTZ,
    raw JSONB NOT NULL DEFAULT '{}'::jsonb,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, google_event_id)
);
CREATE INDEX IF NOT EXISTS idx_calendar_events_user_start ON calendar_events(user_id, start_time);

CREATE TABLE IF NOT EXISTS sync_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    message TEXT NOT NULL DEFAULT '',
    result JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_sync_jobs_user_created ON sync_jobs(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS ai_usage (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    job_type TEXT NOT NULL,
    input_chars INTEGER NOT NULL DEFAULT 0,
    output_chars INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_user_created ON ai_usage(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS annotations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    meeting_id TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL DEFAULT '',
    where_loc TEXT NOT NULL DEFAULT '',
    hidden BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_annotations_user ON annotations(user_id, meeting_id, created_at DESC);

CREATE TABLE IF NOT EXISTS chats (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    meeting_id TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    page TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    sources JSONB NOT NULL DEFAULT '[]'::jsonb,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chats_user_created ON chats(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS meeting_embeddings (
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    meeting_id UUID NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    provider TEXT NOT NULL DEFAULT 'local-tfidf',
    model TEXT NOT NULL DEFAULT 'tfidf-v1',
    content_hash TEXT NOT NULL DEFAULT '',
    vector JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, meeting_id)
);
CREATE INDEX IF NOT EXISTS idx_meeting_embeddings_user ON meeting_embeddings(user_id);

CREATE TABLE IF NOT EXISTS api_tokens (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT 'Mac Sync Agent',
    token_prefix TEXT NOT NULL DEFAULT '',
    token_hash TEXT UNIQUE NOT NULL,
    last_used_at TIMESTAMPTZ,
    last_source TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON api_tokens(user_id);
"""


def _serialize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, uuid.UUID):
            out[k] = str(v)
        elif isinstance(v, (dt.datetime, dt.date)):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


class Database:
    """Thread-safe Neon PostgreSQL connection pool and multi-tenant repository."""

    def __init__(self, database_url: str, min_size: int = 1, max_size: int = 10):
        if not database_url:
            raise ValueError("DATABASE_URL must be configured")
        self.database_url = database_url
        self.pool = ConnectionPool(
            conninfo=database_url,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row, "autocommit": True},
            open=True,
        )

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def connection(self) -> Iterator[Any]:
        with self.pool.connection() as conn:
            yield conn

    def ping(self) -> bool:
        with self.connection() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row.get("ok") == 1)

    def init_schema(self) -> None:
        with self.connection() as conn:
            conn.execute(SCHEMA_SQL)

    # ---------- Users & Sessions ----------

    def upsert_user(
        self,
        google_sub: str,
        email: str,
        name: str = "",
        avatar_url: str = "",
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO users (google_sub, email, name, avatar_url, last_login_at, updated_at)
                VALUES (%s, %s, %s, %s, now(), now())
                ON CONFLICT (google_sub) DO UPDATE SET
                    email = EXCLUDED.email,
                    name = CASE WHEN EXCLUDED.name <> '' THEN EXCLUDED.name ELSE users.name END,
                    avatar_url = CASE WHEN EXCLUDED.avatar_url <> '' THEN EXCLUDED.avatar_url ELSE users.avatar_url END,
                    last_login_at = now(),
                    updated_at = now()
                RETURNING *
                """,
                (google_sub, email.lower().strip(), name.strip(), avatar_url.strip()),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
            return _serialize_row(row)

    def update_user_settings(self, user_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                UPDATE users
                SET settings = settings || %s::jsonb, updated_at = now()
                WHERE id = %s
                RETURNING *
                """,
                (json.dumps(patch), user_id),
            ).fetchone()
            return _serialize_row(row)

    def create_session(
        self,
        user_id: str,
        token_hash: str,
        ttl_days: int = 30,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict[str, Any]:
        expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=ttl_days)
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO sessions (user_id, token_hash, expires_at, user_agent, ip_address)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (user_id, token_hash, expires_at, user_agent[:300], ip_address[:100]),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def get_user_by_session_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT u.*
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = %s AND s.expires_at > now()
                """,
                (token_hash,),
            ).fetchone()
            return _serialize_row(row)

    def delete_session(self, token_hash: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = %s", (token_hash,))

    # ---------- OAuth States & Tokens ----------

    def save_oauth_state(self, state: str, redirect_to: str = "/", ttl_minutes: int = 15) -> None:
        expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=ttl_minutes)
        with self.connection() as conn:
            conn.execute("DELETE FROM oauth_states WHERE expires_at < now()")
            conn.execute(
                "INSERT INTO oauth_states (state, redirect_to, expires_at) VALUES (%s, %s, %s)",
                (state, redirect_to, expires_at),
            )

    def consume_oauth_state(self, state: str) -> str | None:
        with self.connection() as conn:
            row = conn.execute(
                "DELETE FROM oauth_states WHERE state = %s AND expires_at > now() RETURNING redirect_to",
                (state,),
            ).fetchone()
            return str(row["redirect_to"]) if row else None

    def upsert_oauth_token(
        self,
        user_id: str,
        provider: str,
        access_token_enc: str,
        refresh_token_enc: str | None,
        token_expiry: dt.datetime | None,
        scopes: list[str],
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO oauth_tokens (user_id, provider, access_token_enc, refresh_token_enc, token_expiry, scopes, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, provider) DO UPDATE SET
                    access_token_enc = EXCLUDED.access_token_enc,
                    refresh_token_enc = COALESCE(EXCLUDED.refresh_token_enc, oauth_tokens.refresh_token_enc),
                    token_expiry = EXCLUDED.token_expiry,
                    scopes = CASE WHEN array_length(EXCLUDED.scopes, 1) > 0 THEN EXCLUDED.scopes ELSE oauth_tokens.scopes END,
                    updated_at = now()
                """,
                (user_id, provider, access_token_enc, refresh_token_enc, token_expiry, scopes),
            )

    def get_oauth_token(self, user_id: str, provider: str = "google") -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_tokens WHERE user_id = %s AND provider = %s",
                (user_id, provider),
            ).fetchone()
            return dict(row) if row else None

    # ---------- AI Credentials (BYOK + Claude Token) ----------

    def upsert_ai_credential(
        self,
        user_id: str,
        provider: str,
        secret_enc: str,
        model: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO ai_credentials (user_id, provider, secret_enc, model, label, is_active, updated_at)
                VALUES (%s, %s, %s, %s, %s, TRUE, now())
                ON CONFLICT (user_id, provider) DO UPDATE SET
                    secret_enc = EXCLUDED.secret_enc,
                    model = EXCLUDED.model,
                    label = EXCLUDED.label,
                    is_active = TRUE,
                    updated_at = now()
                RETURNING *
                """,
                (user_id, provider, secret_enc, model.strip(), label.strip()),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def list_ai_credentials(self, user_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_credentials WHERE user_id = %s AND is_active = TRUE ORDER BY provider",
                (user_id,),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def get_ai_credential(self, user_id: str, provider: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM ai_credentials WHERE user_id = %s AND provider = %s AND is_active = TRUE",
                (user_id, provider),
            ).fetchone()
            return _serialize_row(row)

    def delete_ai_credential(self, user_id: str, provider: str) -> bool:
        with self.connection() as conn:
            res = conn.execute(
                "DELETE FROM ai_credentials WHERE user_id = %s AND provider = %s",
                (user_id, provider),
            )
            return res.rowcount > 0

    # ---------- Meetings ----------

    def upsert_meeting(
        self,
        user_id: str,
        external_id: str,
        title: str,
        meeting_date: str,
        source: str = "upload",
        start_time: dt.datetime | None = None,
        end_time: dt.datetime | None = None,
        attendees: list[Any] | None = None,
        calendar_event_id: str = "",
        drive_file_id: str = "",
        drive_url: str = "",
        summary_md: str = "",
        decisions: list[Any] | None = None,
        transcript_text: str = "",
        raw_md: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO meetings (
                    user_id, external_id, source, title, meeting_date, start_time, end_time,
                    attendees, calendar_event_id, drive_file_id, drive_url,
                    summary_md, decisions, transcript_text, raw_md, meta, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, external_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    meeting_date = EXCLUDED.meeting_date,
                    start_time = COALESCE(EXCLUDED.start_time, meetings.start_time),
                    end_time = COALESCE(EXCLUDED.end_time, meetings.end_time),
                    attendees = CASE WHEN jsonb_array_length(EXCLUDED.attendees) > 0 THEN EXCLUDED.attendees ELSE meetings.attendees END,
                    calendar_event_id = CASE WHEN EXCLUDED.calendar_event_id <> '' THEN EXCLUDED.calendar_event_id ELSE meetings.calendar_event_id END,
                    drive_file_id = CASE WHEN EXCLUDED.drive_file_id <> '' THEN EXCLUDED.drive_file_id ELSE meetings.drive_file_id END,
                    drive_url = CASE WHEN EXCLUDED.drive_url <> '' THEN EXCLUDED.drive_url ELSE meetings.drive_url END,
                    summary_md = CASE WHEN EXCLUDED.summary_md <> '' THEN EXCLUDED.summary_md ELSE meetings.summary_md END,
                    decisions = CASE WHEN jsonb_array_length(EXCLUDED.decisions) > 0 THEN EXCLUDED.decisions ELSE meetings.decisions END,
                    transcript_text = CASE WHEN EXCLUDED.transcript_text <> '' THEN EXCLUDED.transcript_text ELSE meetings.transcript_text END,
                    raw_md = CASE WHEN EXCLUDED.raw_md <> '' THEN EXCLUDED.raw_md ELSE meetings.raw_md END,
                    meta = meetings.meta || EXCLUDED.meta,
                    updated_at = now()
                RETURNING *
                """,
                (
                    user_id,
                    external_id,
                    source,
                    title.strip() or "Untitled meeting",
                    meeting_date,
                    start_time,
                    end_time,
                    Jsonb(attendees or []),
                    calendar_event_id,
                    drive_file_id,
                    drive_url,
                    summary_md,
                    Jsonb(decisions or []),
                    transcript_text,
                    raw_md,
                    Jsonb(meta or {}),
                ),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def list_meetings(self, user_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, external_id, source, title, meeting_date, start_time, end_time,
                       attendees, calendar_event_id, drive_file_id, drive_url,
                       summary_md, decisions, meta, reviewed, created_at, updated_at,
                       (length(transcript_text) > 0) AS has_transcript
                FROM meetings
                WHERE user_id = %s
                ORDER BY meeting_date DESC, created_at DESC
                LIMIT %s
                """,
                (user_id, limit),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def get_meeting(self, user_id: str, meeting_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM meetings WHERE user_id = %s AND id = %s",
                (user_id, meeting_id),
            ).fetchone()
            return _serialize_row(row)

    def update_meeting_summary(
        self,
        user_id: str,
        meeting_id: str,
        summary_md: str,
        decisions: list[Any],
    ) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                UPDATE meetings
                SET summary_md = %s, decisions = %s, updated_at = now()
                WHERE user_id = %s AND id = %s
                RETURNING *
                """,
                (summary_md, Jsonb(decisions), user_id, meeting_id),
            ).fetchone()
            return _serialize_row(row)

    def search_meetings(self, user_id: str, query: str, limit: int = 20) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return []
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, title, meeting_date, source, summary_md, attendees,
                       ts_rank(search_tsv, websearch_to_tsquery('english', %s)) AS rank,
                       ts_headline('english', coalesce(summary_md, '') || ' ' || coalesce(transcript_text, ''),
                                   websearch_to_tsquery('english', %s),
                                   'MaxWords=35, MinWords=15') AS snippet
                FROM meetings
                WHERE user_id = %s
                  AND (search_tsv @@ websearch_to_tsquery('english', %s)
                       OR title ILIKE %s
                       OR summary_md ILIKE %s)
                ORDER BY rank DESC, meeting_date DESC
                LIMIT %s
                """,
                (q, q, user_id, q, f"%{q}%", f"%{q}%", limit),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    # ---------- Digests ----------

    def add_digest(
        self,
        user_id: str,
        meeting_id: str,
        kind: str,
        data: dict[str, Any],
        provider_used: str = "",
        model_used: str = "",
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO meeting_digests (user_id, meeting_id, kind, data, provider_used, model_used)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (user_id, meeting_id, kind, Jsonb(data), provider_used, model_used),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def latest_digests(self, user_id: str, meeting_id: str) -> dict[str, Any]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT ON (kind) kind, data, provider_used, model_used, created_at
                FROM meeting_digests
                WHERE user_id = %s AND meeting_id = %s
                ORDER BY kind, created_at DESC
                """,
                (user_id, meeting_id),
            ).fetchall()
            return {
                r["kind"]: {
                    "data": r["data"],
                    "provider_used": r["provider_used"],
                    "model_used": r["model_used"],
                    "created_at": r["created_at"].isoformat() if r.get("created_at") else "",
                }
                for r in rows
            }

    # ---------- Actions ----------

    def upsert_action(
        self,
        user_id: str,
        action_key: str,
        text: str,
        owner: str = "",
        due_date: str = "",
        meeting_id: str | None = None,
        project_id: str | None = None,
        priority: str = "normal",
        source: str = "ai",
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO actions (user_id, meeting_id, project_id, action_key, text, owner, due_date, priority, source, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, action_key) DO UPDATE SET
                    text = EXCLUDED.text,
                    owner = CASE WHEN actions.owner = '' THEN EXCLUDED.owner ELSE actions.owner END,
                    due_date = CASE WHEN actions.due_date = '' THEN EXCLUDED.due_date ELSE actions.due_date END,
                    meeting_id = COALESCE(actions.meeting_id, EXCLUDED.meeting_id),
                    project_id = COALESCE(actions.project_id, EXCLUDED.project_id),
                    updated_at = now()
                RETURNING *
                """,
                (user_id, meeting_id, project_id, action_key, text.strip(), owner.strip(), due_date.strip(), priority, source),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def list_actions(self, user_id: str, include_done: bool = True) -> list[dict[str, Any]]:
        with self.connection() as conn:
            sql = """
                SELECT a.*, m.title AS meeting_title, m.meeting_date AS meeting_date, p.name AS project_name, p.color AS project_color
                FROM actions a
                LEFT JOIN meetings m ON m.id = a.meeting_id
                LEFT JOIN projects p ON p.id = a.project_id
                WHERE a.user_id = %s
            """
            if not include_done:
                sql += " AND a.done = FALSE"
            sql += " ORDER BY a.done ASC, a.pinned DESC, a.created_at DESC"
            rows = conn.execute(sql, (user_id,)).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def update_action(
        self,
        user_id: str,
        action_id: str,
        done: bool | None = None,
        owner: str | None = None,
        pinned: bool | None = None,
        text: str | None = None,
        due_date: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = now()"]
        params: list[Any] = []
        if done is not None:
            sets.append("done = %s")
            params.append(bool(done))
            sets.append("done_at = CASE WHEN %s THEN now() ELSE NULL END")
            params.append(bool(done))
        if owner is not None:
            sets.append("owner = %s")
            params.append(owner.strip()[:200])
        if pinned is not None:
            sets.append("pinned = %s")
            params.append(bool(pinned))
        if text is not None:
            sets.append("text = %s")
            params.append(text.strip()[:500])
        if due_date is not None:
            sets.append("due_date = %s")
            params.append(due_date.strip()[:40])
        if project_id is not None:
            sets.append("project_id = %s")
            params.append(project_id or None)
        params.extend([user_id, action_id])
        with self.connection() as conn:
            row = conn.execute(
                f"UPDATE actions SET {', '.join(sets)} WHERE user_id = %s AND id = %s RETURNING *",
                params,
            ).fetchone()
            return _serialize_row(row)

    # ---------- Projects ----------

    def upsert_project(
        self,
        user_id: str,
        slug: str,
        name: str,
        description: str = "",
        color: str = "#4f46e5",
        status: str = "active",
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO projects (user_id, slug, name, description, color, status, summary, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, slug) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = CASE WHEN EXCLUDED.description <> '' THEN EXCLUDED.description ELSE projects.description END,
                    color = EXCLUDED.color,
                    status = EXCLUDED.status,
                    summary = CASE WHEN EXCLUDED.summary <> '{}'::jsonb THEN EXCLUDED.summary ELSE projects.summary END,
                    updated_at = now()
                RETURNING *
                """,
                (user_id, slug, name.strip(), description.strip(), color, status, Jsonb(summary or {})),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def list_projects(self, user_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT p.*,
                       (SELECT count(*) FROM meeting_projects mp WHERE mp.project_id = p.id) AS meeting_count,
                       (SELECT count(*) FROM actions a WHERE a.project_id = p.id AND a.done = FALSE) AS open_actions
                FROM projects p
                WHERE p.user_id = %s
                ORDER BY p.updated_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def link_meeting_project(self, user_id: str, meeting_id: str, project_id: str) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO meeting_projects (user_id, meeting_id, project_id)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (user_id, meeting_id, project_id),
            )

    # ---------- Calendar Events ----------

    def upsert_calendar_event(
        self,
        user_id: str,
        google_event_id: str,
        title: str,
        start_time: dt.datetime,
        end_time: dt.datetime | None = None,
        attendees: list[Any] | None = None,
        hangout_link: str = "",
        html_link: str = "",
        description: str = "",
        raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO calendar_events (
                    user_id, google_event_id, title, start_time, end_time,
                    attendees, hangout_link, html_link, description, raw, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, google_event_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    start_time = EXCLUDED.start_time,
                    end_time = EXCLUDED.end_time,
                    attendees = EXCLUDED.attendees,
                    hangout_link = EXCLUDED.hangout_link,
                    html_link = EXCLUDED.html_link,
                    description = EXCLUDED.description,
                    raw = EXCLUDED.raw,
                    synced_at = now()
                RETURNING *
                """,
                (
                    user_id,
                    google_event_id,
                    title.strip() or "Untitled event",
                    start_time,
                    end_time,
                    Jsonb(attendees or []),
                    hangout_link,
                    html_link,
                    description[:4000],
                    Jsonb(raw or {}),
                ),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def list_upcoming_events(self, user_id: str, days: int = 14) -> list[dict[str, Any]]:
        now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM calendar_events
                WHERE user_id = %s AND start_time >= %s AND start_time <= %s
                ORDER BY start_time ASC
                LIMIT 50
                """,
                (user_id, now, until),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def get_calendar_event(self, user_id: str, event_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM calendar_events WHERE user_id = %s AND id = %s",
                (user_id, event_id),
            ).fetchone()
            return _serialize_row(row)

    def save_event_prep(self, user_id: str, event_id: str, prep_brief: dict[str, Any]) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                UPDATE calendar_events
                SET prep_brief = %s, prep_updated_at = now()
                WHERE user_id = %s AND id = %s
                RETURNING *
                """,
                (Jsonb(prep_brief), user_id, event_id),
            ).fetchone()
            return _serialize_row(row)

    # ---------- Sync Jobs & AI Usage ----------

    def create_job(self, user_id: str, job_type: str, message: str = "") -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO sync_jobs (user_id, job_type, status, message, started_at)
                VALUES (%s, %s, 'running', %s, now())
                RETURNING *
                """,
                (user_id, job_type, message),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def finish_job(
        self,
        job_id: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str = "",
        message: str = "",
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE sync_jobs
                SET status = %s, result = %s, error = %s, message = %s, finished_at = now()
                WHERE id = %s
                """,
                (status, Jsonb(result or {}), error[:1000], message[:300], job_id),
            )

    def list_jobs(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_jobs WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
                (user_id, limit),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def record_ai_usage(
        self,
        user_id: str,
        provider: str,
        model: str,
        job_type: str,
        input_chars: int = 0,
        output_chars: int = 0,
        status: str = "ok",
        error: str = "",
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO ai_usage (user_id, provider, model, job_type, input_chars, output_chars, status, error)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (user_id, provider, model, job_type, input_chars, output_chars, status, error[:500]),
            )

    def list_ai_usage(self, user_id: str, days: int = 30) -> list[dict[str, Any]]:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_usage WHERE user_id = %s AND created_at >= %s ORDER BY created_at DESC LIMIT 2000",
                (user_id, since),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    # ---------- Full Dashboard Helpers ----------

    def list_all_calendar_events(self, user_id: str, days_back: int = 60, days_ahead: int = 30) -> list[dict[str, Any]]:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_back)
        until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days_ahead)
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM calendar_events
                WHERE user_id = %s AND start_time >= %s AND start_time <= %s
                ORDER BY start_time ASC
                LIMIT 500
                """,
                (user_id, since, until),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def list_all_latest_digests(self, user_id: str) -> dict[str, dict[str, dict[str, Any]]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT ON (meeting_id, kind) *
                FROM meeting_digests
                WHERE user_id = %s
                ORDER BY meeting_id, kind, created_at DESC
                """,
                (user_id,),
            ).fetchall()
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for r in rows:
            s = _serialize_row(r)
            if s:
                out.setdefault(s["meeting_id"], {})[s["kind"]] = s
        return out

    def update_action_by_key(
        self,
        user_id: str,
        action_key: str,
        *,
        done: bool | None = None,
        owner: str | None = None,
        pinned: bool | None = None,
        text: str | None = None,
        due_date: str | None = None,
    ) -> dict[str, Any] | None:
        sets = ["updated_at = now()"]
        params: list[Any] = []
        if done is not None:
            sets.append("done = %s")
            params.append(done)
            sets.append("done_at = now()" if done else "done_at = NULL")
        if owner is not None:
            sets.append("owner = %s")
            params.append(owner.strip()[:120])
        if pinned is not None:
            sets.append("pinned = %s")
            params.append(pinned)
        if text is not None:
            sets.append("text = %s")
            params.append(text.strip()[:500])
        if due_date is not None:
            sets.append("due_date = %s")
            params.append(due_date.strip()[:40])
        params.extend([user_id, action_key])
        with self.connection() as conn:
            row = conn.execute(
                f"UPDATE actions SET {', '.join(sets)} WHERE user_id = %s AND action_key = %s RETURNING *",
                params,
            ).fetchone()
            return _serialize_row(row)

    def delete_action_by_key(self, user_id: str, action_key: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM actions WHERE user_id = %s AND action_key = %s", (user_id, action_key))

    def list_meeting_projects(self, user_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT meeting_id, project_id FROM meeting_projects WHERE user_id = %s",
                (user_id,),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def set_meeting_projects(self, user_id: str, meeting_id: str, project_ids: list[str]) -> None:
        with self.connection() as conn:
            conn.execute(
                "DELETE FROM meeting_projects WHERE user_id = %s AND meeting_id = %s",
                (user_id, meeting_id),
            )
            for pid in project_ids:
                conn.execute(
                    "INSERT INTO meeting_projects (user_id, meeting_id, project_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                    (user_id, meeting_id, pid),
                )

    def list_meeting_links(self, user_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT source_meeting_id, target_meeting_id, reason, created_at FROM meeting_links WHERE user_id = %s",
                (user_id,),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def set_meeting_link(self, user_id: str, src_id: str, dst_id: str, on: bool = True, reason: str = "") -> None:
        with self.connection() as conn:
            if on:
                conn.execute(
                    """
                    INSERT INTO meeting_links (user_id, source_meeting_id, target_meeting_id, reason)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (user_id, source_meeting_id, target_meeting_id) DO UPDATE SET reason = EXCLUDED.reason
                    """,
                    (user_id, src_id, dst_id, reason[:200]),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM meeting_links
                    WHERE user_id = %s AND (
                        (source_meeting_id = %s AND target_meeting_id = %s)
                        OR (source_meeting_id = %s AND target_meeting_id = %s)
                    )
                    """,
                    (user_id, src_id, dst_id, dst_id, src_id),
                )

    def update_project_fields(
        self,
        user_id: str,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        color: str | None = None,
        status: str | None = None,
        summary_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        sets = ["updated_at = now()"]
        params: list[Any] = []
        if name is not None:
            sets.append("name = %s")
            params.append(name.strip()[:120])
        if description is not None:
            sets.append("description = %s")
            params.append(description.strip()[:2000])
        if color is not None:
            sets.append("color = %s")
            params.append(color.strip()[:30])
        if status is not None:
            sets.append("status = %s")
            params.append(status.strip()[:40])
        if summary_patch is not None:
            sets.append("summary = summary || %s::jsonb")
            params.append(json.dumps(summary_patch))
        params.extend([user_id, project_id])
        with self.connection() as conn:
            row = conn.execute(
                f"UPDATE projects SET {', '.join(sets)} WHERE user_id = %s AND id = %s RETURNING *",
                params,
            ).fetchone()
            return _serialize_row(row)

    # ---------- Annotations ----------

    def list_annotations(self, user_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM annotations WHERE user_id = %s AND hidden = FALSE ORDER BY created_at DESC LIMIT 1000",
                (user_id,),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def add_annotation(
        self, user_id: str, meeting_id: str, quote: str, note: str, tag: str = "", where_loc: str = ""
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO annotations (user_id, meeting_id, quote, note, tag, where_loc)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (user_id, meeting_id[:200], quote[:2000], note[:2000], tag[:60], where_loc[:120]),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def edit_annotation(self, user_id: str, ann_id: str, note: str, tag: str = "") -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                UPDATE annotations SET note = %s, tag = %s, updated_at = now()
                WHERE user_id = %s AND id = %s RETURNING *
                """,
                (note[:2000], tag[:60], user_id, ann_id),
            ).fetchone()
            return _serialize_row(row)

    def hide_annotation(self, user_id: str, ann_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "UPDATE annotations SET hidden = TRUE, updated_at = now() WHERE user_id = %s AND id = %s RETURNING *",
                (user_id, ann_id),
            ).fetchone()
            return _serialize_row(row)

    # ---------- Chat History ----------

    def list_chats(
        self,
        user_id: str,
        limit: int = 100,
        meeting_id: str | None = None,
        project: str | None = None,
        page: str | None = None,
    ) -> list[dict[str, Any]]:
        where = ["user_id = %s"]
        params: list[Any] = [user_id]
        if meeting_id:
            where.append("meeting_id = %s")
            params.append(meeting_id)
        if project:
            where.append("project = %s")
            params.append(project)
        if page:
            where.append("page = %s")
            params.append(page)
        params.append(limit)
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM chats WHERE {' AND '.join(where)} ORDER BY created_at ASC LIMIT %s",
                params,
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def add_chat(
        self,
        user_id: str,
        question: str,
        answer: str,
        sources: list[Any] | None = None,
        meeting_id: str = "",
        project: str = "",
        page: str = "",
        provider: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO chats (user_id, meeting_id, project, page, question, answer, sources, provider, model)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    user_id,
                    meeting_id[:200],
                    project[:200],
                    page[:80],
                    question[:2000],
                    answer[:20000],
                    Jsonb(sources or []),
                    provider[:60],
                    model[:120],
                ),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    # ---------- Inventory & Reset ----------

    def inventory_user_data(self, user_id: str) -> dict[str, Any]:
        with self.connection() as conn:
            m = int((conn.execute("SELECT count(*) AS c FROM meetings WHERE user_id = %s", (user_id,)).fetchone() or {}).get("c") or 0)
            a = int((conn.execute("SELECT count(*) AS c FROM actions WHERE user_id = %s", (user_id,)).fetchone() or {}).get("c") or 0)
            p = int((conn.execute("SELECT count(*) AS c FROM projects WHERE user_id = %s", (user_id,)).fetchone() or {}).get("c") or 0)
            e = int((conn.execute("SELECT count(*) AS c FROM calendar_events WHERE user_id = %s", (user_id,)).fetchone() or {}).get("c") or 0)
        parts = [
            {"label": "Meetings & transcripts", "files": m, "bytes": m * 4096},
            {"label": "Action items", "files": a, "bytes": a * 256},
            {"label": "Projects", "files": p, "bytes": p * 512},
            {"label": "Calendar events", "files": e, "bytes": e * 512},
        ]
        total_files = m + a + p + e
        total_bytes = sum(x["bytes"] for x in parts)
        return {
            "word": "DELETE",
            "notes": m,
            "files": total_files,
            "bytes": total_bytes,
            "parts": parts,
            "items": [{"label": x["label"], "count": x["files"]} for x in parts],
        }

    def reset_user_data(self, user_id: str) -> dict[str, Any]:
        with self.connection() as conn:
            conn.execute("DELETE FROM meeting_embeddings WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM annotations WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM chats WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM meeting_links WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM meeting_projects WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM meeting_digests WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM actions WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM meetings WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM projects WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM calendar_events WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM sync_jobs WHERE user_id = %s", (user_id,))
        return {"ok": True, "removed": True}

    # ---------- Semantic Embeddings ----------

    def upsert_meeting_embedding(
        self,
        user_id: str,
        meeting_id: str,
        vector: list[float],
        *,
        provider: str = "local-hash",
        model: str = "semantic-v1",
        content_hash: str = "",
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO meeting_embeddings (user_id, meeting_id, provider, model, content_hash, vector, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, meeting_id) DO UPDATE SET
                    provider = EXCLUDED.provider,
                    model = EXCLUDED.model,
                    content_hash = EXCLUDED.content_hash,
                    vector = EXCLUDED.vector,
                    updated_at = now()
                """,
                (user_id, meeting_id, provider[:60], model[:80], content_hash[:64], Jsonb(vector)),
            )

    def list_meeting_embeddings(self, user_id: str) -> dict[str, dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT meeting_id, provider, model, content_hash, vector, updated_at FROM meeting_embeddings WHERE user_id = %s",
                (user_id,),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            s = _serialize_row(r)
            if s:
                out[s["meeting_id"]] = s
        return out

    # ---------- Personal API Sync Tokens (for local CLI / macOS daemon) ----------

    def create_api_token(self, user_id: str, name: str, token_prefix: str, token_hash: str) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO api_tokens (user_id, name, token_prefix, token_hash)
                VALUES (%s, %s, %s, %s)
                RETURNING id, user_id, name, token_prefix, last_used_at, last_source, created_at
                """,
                (user_id, name.strip()[:80] or "Mac Sync Agent", token_prefix[:16], token_hash),
            ).fetchone()
            return _serialize_row(row)  # type: ignore[return-value]

    def list_api_tokens(self, user_id: str) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, name, token_prefix, last_used_at, last_source, created_at
                FROM api_tokens WHERE user_id = %s ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [_serialize_row(r) for r in rows if r]  # type: ignore[misc]

    def delete_api_token(self, user_id: str, token_id: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM api_tokens WHERE user_id = %s AND id = %s", (user_id, token_id))

    def get_user_by_api_token_hash(self, token_hash: str, source: str = "") -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT u.*, t.id AS _token_id
                FROM api_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = %s
                """,
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            tid = row.pop("_token_id", None)
            if tid:
                conn.execute(
                    "UPDATE api_tokens SET last_used_at = now(), last_source = CASE WHEN %s <> '' THEN %s ELSE last_source END WHERE id = %s",
                    (source[:80], source[:80], tid),
                )
            return _serialize_row(row)

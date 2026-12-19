"""FastAPI multi-tenant SaaS application for Meetings (Cloud Run + Neon DB + Google OAuth + BYOK AI)."""
from __future__ import annotations

import datetime as dt
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from saas import __version__
from saas.ai_engine import AIEngine, AIError, PROVIDERS, validate_credential
from saas.config import Settings, load_settings
from saas.crypto import SecretBox, generate_token, hash_token
from saas.db import Database
from saas.google_oauth import (
    GoogleAuthError,
    build_auth_url,
    exchange_code,
    fetch_userinfo,
    scope_status,
    store_oauth_tokens,
)
from saas.sync_service import (
    _clean_vtt_or_srt,
    _slug,
    enrich_meeting_google_context,
    generate_event_prep,
    generate_meeting_analysis,
    seed_demo_data,
    sync_google_workspace,
)

UI_DIR = Path(__file__).resolve().parent / "ui"


# ---------- Request Models ----------

class DevLoginBody(BaseModel):
    email: str = "demo@meetings.local"
    name: str = "Demo User"


class SaveAICredentialBody(BaseModel):
    provider: str
    secret: str
    model: str = ""
    label: str = ""


class TestAICredentialBody(BaseModel):
    provider: str
    secret: str
    model: str = ""


class UpdateSettingsBody(BaseModel):
    name: str | None = None
    llm_order: list[str] | None = None
    use_platform_ai: bool | None = None
    timezone: str | None = None


class CreateActionBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)
    owner: str = ""
    due_date: str = ""
    meeting_id: str | None = None
    project_id: str | None = None
    priority: str = "normal"


class PatchActionBody(BaseModel):
    done: bool | None = None
    owner: str | None = None
    pinned: bool | None = None
    text: str | None = None
    due_date: str | None = None
    project_id: str | None = None


class CreateProjectBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = ""
    color: str = "#4f46e5"


class AskBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)


class CreateNoteBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    meeting_date: str = ""
    content: str = Field(..., min_length=1)
    auto_analyze: bool = True


# ---------- App Factory ----------

def create_app(settings: Settings | None = None, db: Database | None = None) -> FastAPI:
    cfg = settings or load_settings()
    box = SecretBox(cfg.encryption_key or cfg.session_secret)
    state_holder: dict[str, Any] = {"db": db, "owns_db": db is None}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if state_holder["db"] is None:
            if not cfg.database_url:
                raise RuntimeError("DATABASE_URL environment variable is required")
            state_holder["db"] = Database(cfg.database_url)
        state_holder["db"].init_schema()
        try:
            yield
        finally:
            if state_holder["owns_db"] and state_holder["db"] is not None:
                state_holder["db"].close()

    app = FastAPI(title="Meetings SaaS", version=__version__, lifespan=lifespan)

    def get_db() -> Database:
        database = state_holder.get("db")
        if database is None:
            raise HTTPException(status_code=503, detail="Database not initialized")
        return database

    def get_ai(database: Database = Depends(get_db)) -> AIEngine:
        return AIEngine(database, box, cfg)

    def get_optional_user(request: Request, database: Database = Depends(get_db)) -> dict[str, Any] | None:
        raw_token = request.cookies.get(cfg.session_cookie_name)
        if not raw_token:
            return None
        th = hash_token(raw_token, cfg.session_secret)
        return database.get_user_by_session_hash(th)

    def require_user(user: dict[str, Any] | None = Depends(get_optional_user)) -> dict[str, Any]:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        return user

    def _set_session_cookie(response: Response, raw_token: str) -> None:
        response.set_cookie(
            key=cfg.session_cookie_name,
            value=raw_token,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="lax",
            max_age=cfg.session_ttl_days * 86400,
            path="/",
        )

    def _issue_session(database: Database, user: dict[str, Any], request: Request, response: Response) -> None:
        raw = generate_token(32)
        th = hash_token(raw, cfg.session_secret)
        database.create_session(
            user_id=user["id"],
            token_hash=th,
            ttl_days=cfg.session_ttl_days,
            user_agent=request.headers.get("user-agent", ""),
            ip_address=request.client.host if request.client else "",
        )
        _set_session_cookie(response, raw)

    # ---------- Health ----------

    @app.get("/healthz")
    @app.get("/api/health")
    def healthz(database: Database = Depends(get_db)):
        ok = database.ping()
        return {"ok": ok, "version": __version__, "google_oauth_configured": cfg.google_configured}

    # ---------- UI Pages ----------

    @app.get("/", response_class=HTMLResponse)
    def page_home(user: dict[str, Any] | None = Depends(get_optional_user)):
        if not user:
            return RedirectResponse(url="/login", status_code=302)
        html_path = UI_DIR / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/login", response_class=HTMLResponse)
    def page_login(user: dict[str, Any] | None = Depends(get_optional_user)):
        if user:
            return RedirectResponse(url="/", status_code=302)
        html_path = UI_DIR / "login.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    # ---------- Auth Routes ----------

    @app.get("/api/auth/config")
    def auth_config():
        return {
            "google_configured": cfg.google_configured,
            "allow_dev_login": cfg.allow_dev_login,
            "scopes": cfg.google_scopes,
        }

    @app.get("/auth/google/login")
    def google_login(next: str = "/", database: Database = Depends(get_db)):
        if not cfg.google_configured:
            raise HTTPException(
                status_code=400,
                detail="Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET (see docs/SAAS_SETUP.md).",
            )
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        state = generate_token(24)
        database.save_oauth_state(state, redirect_to=safe_next)
        return RedirectResponse(url=build_auth_url(cfg, state=state), status_code=302)

    @app.get("/auth/google/callback")
    def google_callback(
        request: Request,
        code: str = "",
        state: str = "",
        error: str = "",
        database: Database = Depends(get_db),
    ):
        if error:
            return RedirectResponse(url=f"/login?error={error}", status_code=302)
        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing code or state")
        redirect_to = database.consume_oauth_state(state)
        if redirect_to is None:
            raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
        try:
            tokens = exchange_code(cfg, code)
            info = fetch_userinfo(str(tokens["access_token"]))
        except GoogleAuthError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        sub = str(info.get("sub") or "")
        email = str(info.get("email") or "")
        if not sub or not email:
            raise HTTPException(status_code=502, detail="Google userinfo missing sub or email")

        user = database.upsert_user(
            google_sub=sub,
            email=email,
            name=str(info.get("name") or email.split("@")[0]),
            avatar_url=str(info.get("picture") or ""),
        )
        store_oauth_tokens(database, box, user["id"], tokens)

        resp = RedirectResponse(url=redirect_to or "/", status_code=302)
        _issue_session(database, user, request, resp)
        return resp

    @app.post("/auth/dev-login")
    def dev_login(body: DevLoginBody, request: Request, database: Database = Depends(get_db)):
        if not cfg.allow_dev_login:
            raise HTTPException(status_code=403, detail="Dev login is disabled in production")
        email = body.email.strip().lower()
        if "@" not in email:
            raise HTTPException(status_code=400, detail="Invalid email")
        user = database.upsert_user(
            google_sub=f"dev:{email}",
            email=email,
            name=body.name.strip() or email.split("@")[0],
        )
        resp = JSONResponse({"ok": True, "user": user})
        _issue_session(database, user, request, resp)
        return resp

    @app.post("/auth/logout")
    def logout(request: Request, database: Database = Depends(get_db)):
        raw = request.cookies.get(cfg.session_cookie_name)
        if raw:
            database.delete_session(hash_token(raw, cfg.session_secret))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(cfg.session_cookie_name, path="/")
        return resp

    @app.get("/api/me")
    def get_me(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        tok = database.get_oauth_token(user["id"], "google")
        scopes = list(tok.get("scopes") or []) if tok else []
        return {
            "user": user,
            "google": {
                "connected": bool(tok),
                "has_refresh_token": bool(tok and tok.get("refresh_token_enc")),
                "scopes": scopes,
                "services": scope_status(scopes),
            },
            "ai_providers": ai.provider_status(user),
        }

    # ---------- AI Credentials & Settings ----------

    @app.get("/api/ai/providers")
    def list_ai_providers(user: dict[str, Any] = Depends(require_user), ai: AIEngine = Depends(get_ai)):
        return {"providers": ai.provider_status(user)}

    @app.post("/api/ai/credentials")
    def save_ai_credential(
        body: SaveAICredentialBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        err = validate_credential(body.provider, body.secret, body.model)
        if err:
            raise HTTPException(status_code=400, detail=err)
        enc = box.encrypt(body.secret.strip())
        database.upsert_ai_credential(
            user_id=user["id"],
            provider=body.provider,
            secret_enc=enc or "",
            model=body.model.strip() or PROVIDERS[body.provider]["default_model"],
            label=body.label.strip(),
        )
        return {"ok": True, "providers": ai.provider_status(user)}

    @app.delete("/api/ai/credentials/{provider}")
    def delete_ai_credential(
        provider: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        database.delete_ai_credential(user["id"], provider)
        return {"ok": True, "providers": ai.provider_status(user)}

    @app.post("/api/ai/credentials/test")
    def test_ai_credential(
        body: TestAICredentialBody,
        _user: dict[str, Any] = Depends(require_user),
        ai: AIEngine = Depends(get_ai),
    ):
        try:
            return ai.test_credential(body.provider, body.secret, body.model)
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/settings")
    def update_settings(
        body: UpdateSettingsBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        patch: dict[str, Any] = {}
        if body.llm_order is not None:
            patch["llm_order"] = [p for p in body.llm_order if p in PROVIDERS]
        if body.use_platform_ai is not None:
            patch["use_platform_ai"] = bool(body.use_platform_ai)
        if body.timezone is not None:
            patch["timezone"] = body.timezone.strip()[:60]
        updated = database.update_user_settings(user["id"], patch) if patch else user
        if body.name is not None and body.name.strip():
            with database.connection() as conn:
                conn.execute("UPDATE users SET name = %s, updated_at = now() WHERE id = %s", (body.name.strip()[:120], user["id"]))
            updated = database.get_user(user["id"])
        return {"ok": True, "user": updated}

    # ---------- Dashboard & Core Entities ----------

    @app.get("/api/dashboard")
    def dashboard_data(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        meetings = database.list_meetings(user["id"])
        actions = database.list_actions(user["id"])
        projects = database.list_projects(user["id"])
        upcoming = database.list_upcoming_events(user["id"])
        jobs = database.list_jobs(user["id"], limit=10)
        tok = database.get_oauth_token(user["id"], "google")
        scopes = list(tok.get("scopes") or []) if tok else []
        providers = ai.provider_status(user)
        return {
            "user": user,
            "google": {
                "connected": bool(tok),
                "services": scope_status(scopes),
                "scopes": scopes,
            },
            "ai_ready": any(p["configured"] for p in providers),
            "ai_providers": providers,
            "stats": {
                "meetings": len(meetings),
                "open_actions": sum(1 for a in actions if not a.get("done")),
                "projects": len(projects),
                "upcoming": len(upcoming),
            },
            "meetings": meetings,
            "actions": actions,
            "projects": projects,
            "upcoming": upcoming,
            "jobs": jobs,
        }

    @app.get("/api/meetings/{meeting_id}")
    def get_meeting_detail(
        meeting_id: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        m = database.get_meeting(user["id"], meeting_id)
        if not m:
            raise HTTPException(status_code=404, detail="Meeting not found")
        digests = database.latest_digests(user["id"], meeting_id)
        actions = [a for a in database.list_actions(user["id"]) if a.get("meeting_id") == meeting_id]
        return {"meeting": m, "digests": digests, "actions": actions}

    @app.post("/api/meetings/note")
    def create_note(
        body: CreateNoteBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        mdate = body.meeting_date.strip() or dt.date.today().isoformat()
        clean = _clean_vtt_or_srt(body.content) if ("-->" in body.content or body.content.lstrip().startswith("WEBVTT")) else body.content
        meeting = database.upsert_meeting(
            user_id=user["id"],
            external_id=f"manual-{uuid.uuid4().hex[:12]}",
            title=body.title,
            meeting_date=mdate,
            source="manual",
            transcript_text=clean[:150000],
            raw_md=body.content[:150000],
        )
        analysis = None
        analysis_error = ""
        if body.auto_analyze:
            try:
                analysis = generate_meeting_analysis(database, ai, user, meeting)
                meeting = database.get_meeting(user["id"], meeting["id"]) or meeting
            except Exception as exc:
                analysis_error = str(exc)
        return {"ok": True, "meeting": meeting, "analysis": analysis, "analysis_error": analysis_error}

    @app.post("/api/meetings/upload")
    async def upload_transcript(
        file: UploadFile = File(...),
        title: str = Form(""),
        meeting_date: str = Form(""),
        auto_analyze: bool = Form(True),
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        raw_bytes = await file.read()
        if len(raw_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File too large (max 5 MB)")
        text = raw_bytes.decode("utf-8", errors="replace")
        fname = file.filename or "Uploaded Meeting"
        clean_title = title.strip() or re.sub(r"\.[^.]+$", "", fname)
        mdate = meeting_date.strip() or dt.date.today().isoformat()
        clean = _clean_vtt_or_srt(text) if fname.lower().endswith((".vtt", ".srt")) else text
        meeting = database.upsert_meeting(
            user_id=user["id"],
            external_id=f"upload-{uuid.uuid4().hex[:12]}",
            title=clean_title,
            meeting_date=mdate,
            source="upload",
            transcript_text=clean[:150000],
            raw_md=text[:150000],
            meta={"filename": fname},
        )
        analysis = None
        analysis_error = ""
        if auto_analyze:
            try:
                analysis = generate_meeting_analysis(database, ai, user, meeting)
                meeting = database.get_meeting(user["id"], meeting["id"]) or meeting
            except Exception as exc:
                analysis_error = str(exc)
        return {"ok": True, "meeting": meeting, "analysis": analysis, "analysis_error": analysis_error}

    @app.post("/api/meetings/{meeting_id}/analyze")
    def analyze_meeting_endpoint(
        meeting_id: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        m = database.get_meeting(user["id"], meeting_id)
        if not m:
            raise HTTPException(status_code=404, detail="Meeting not found")
        try:
            res = generate_meeting_analysis(database, ai, user, m)
            return {"ok": True, "analysis": res}
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/meetings/{meeting_id}/context")
    def enrich_meeting_context_endpoint(
        meeting_id: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        m = database.get_meeting(user["id"], meeting_id)
        if not m:
            raise HTTPException(status_code=404, detail="Meeting not found")
        try:
            ctx = enrich_meeting_google_context(database, box, cfg, user, m)
            return {"ok": True, "context": ctx}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------- Actions ----------

    @app.post("/api/actions")
    def create_action(
        body: CreateActionBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        act = database.upsert_action(
            user_id=user["id"],
            action_key=f"custom-{uuid.uuid4().hex[:12]}",
            text=body.text,
            owner=body.owner or user.get("name") or "",
            due_date=body.due_date,
            meeting_id=body.meeting_id,
            project_id=body.project_id,
            priority=body.priority,
            source="manual",
        )
        return {"ok": True, "action": act}

    @app.patch("/api/actions/{action_id}")
    def patch_action(
        action_id: str,
        body: PatchActionBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        act = database.update_action(
            user_id=user["id"],
            action_id=action_id,
            done=body.done,
            owner=body.owner,
            pinned=body.pinned,
            text=body.text,
            due_date=body.due_date,
            project_id=body.project_id,
        )
        if not act:
            raise HTTPException(status_code=404, detail="Action not found")
        return {"ok": True, "action": act}

    # ---------- Projects ----------

    @app.post("/api/projects")
    def create_project(
        body: CreateProjectBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        proj = database.upsert_project(
            user_id=user["id"],
            slug=_slug(body.name),
            name=body.name,
            description=body.description,
            color=body.color,
        )
        return {"ok": True, "project": proj}

    # ---------- Sync, Prep, Demo, Search & Ask ----------

    @app.post("/api/sync/google")
    def trigger_google_sync(
        background: BackgroundTasks,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        tok = database.get_oauth_token(user["id"], "google")
        if not tok:
            raise HTTPException(status_code=400, detail="Google account not connected. Click 'Connect Google' first.")
        background.add_task(sync_google_workspace, database, box, cfg, ai, user, True)
        return {"ok": True, "message": "Google Calendar & Drive sync started in background."}

    @app.post("/api/calendar/{event_id}/prep")
    def prep_calendar_event(
        event_id: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        ev = database.get_calendar_event(user["id"], event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Calendar event not found")
        try:
            brief = generate_event_prep(database, box, cfg, ai, user, ev)
            return {"ok": True, "prep_brief": brief}
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/demo/seed")
    def load_demo(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        res = seed_demo_data(database, user)
        return {"ok": True, **res}

    @app.get("/api/search")
    def search(
        q: str = "",
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return {"query": q, "results": database.search_meetings(user["id"], q)}

    @app.post("/api/ask")
    def ask(
        body: AskBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        hits = database.search_meetings(user["id"], body.question, limit=8)
        if not hits:
            hits = database.list_meetings(user["id"], limit=6)
        open_actions = database.list_actions(user["id"], include_done=False)[:20]
        try:
            ans, provider, model = ai.ask_meetings(user, body.question, hits, open_actions)
            return {"ok": True, "provider": provider, "model": model, **ans}
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


app = create_app()

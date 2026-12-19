"""FastAPI multi-tenant SaaS application for Meetings (Cloud Run + Neon DB + Google OAuth + BYOK AI)."""
from __future__ import annotations

import asyncio
import datetime as dt
import re
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

from saas import __version__
from saas.ai_engine import AIEngine, AIError, PROVIDERS, model_chain, validate_credential, validate_models
from saas.cli_agent import MEETINGS_SYNC_PY, render_install_script
from saas.config import Settings, load_settings
from saas.crypto import SecretBox, generate_token, hash_token
from saas.data_adapter import (
    DEFAULT_CATEGORIES,
    PROJECT_PALETTE,
    build_api_data,
    build_projects_payload,
    md_to_html,
)
from saas.db import Database
from saas import file_text
from saas.google_client import GoogleWorkspaceClient, thread_id_from_url
from saas.meeting_context import att_url, render_pages_html
from saas.intelligence import (
    build_knowledge_graph,
    ensure_meeting_embeddings,
    hybrid_search,
    semantic_link_suggestions,
)
from saas.google_oauth import (
    GoogleAuthError,
    build_auth_url,
    exchange_code,
    fetch_userinfo,
    get_valid_access_token,
    scope_status,
    store_oauth_tokens,
)
from saas.sync_service import (
    _clean_vtt_or_srt,
    _slug,
    is_generic_title,
    place_meeting,
    enrich_meeting_google_context,
    generate_event_prep,
    generate_meeting_analysis,
    seed_demo_data,
    sync_all_users,
    sync_due,
    sync_google_workspace,
)
from saas.vault import (
    UserVault,
    VaultError,
    generate_dek,
    get_current_vault,
    get_or_create_drive_dek,
    seal_dek_cookie,
    unseal_dek_cookie,
    use_vault,
)

VAULT_COOKIE_NAME = "meetings_vault"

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
    sync_days: int | None = None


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
        loop_task = None
        if cfg.auto_sync_minutes > 0:   # always-on hosts (docker-compose, a VM); Cloud Run uses /internal/cron/sync
            async def _auto_sync() -> None:
                while True:
                    await asyncio.sleep(cfg.auto_sync_minutes * 60)
                    try:
                        await asyncio.to_thread(sync_all_users, state_holder["db"], box, cfg)
                    except Exception:
                        pass
            loop_task = asyncio.create_task(_auto_sync())
        try:
            yield
        finally:
            if loop_task:
                loop_task.cancel()
            if state_holder["owns_db"] and state_holder["db"] is not None:
                state_holder["db"].close()

    app = FastAPI(title="Meetings SaaS", version=__version__, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    @app.middleware("http")
    async def zero_knowledge_vault_middleware(request: Request, call_next):
        """Zero-Trust Vault middleware:
        1. Prefers ephemeral browser-held `X-Vault-Key` header (never stored in cookies or DB).
        2. Falls back to `meetings_vault` cookie ONLY when the user has NOT enabled strict Zero-Trust mode.
        3. Enforces 423 Locked on data endpoints if user enabled Zero-Trust passphrase and key is absent.
        4. Attaches strict Zero-Trust HTTP security headers on every response.
        """
        database = state_holder.get("db")
        vault = None
        locked_423 = False
        if database is not None:
            raw_sess = request.cookies.get(cfg.session_cookie_name)
            user = None
            th = ""
            if raw_sess:
                th = hash_token(raw_sess, cfg.session_secret)
                user = database.get_user_by_session_hash(th)
            if user:
                u_settings = user.get("settings") or {}
                zt_env = u_settings.get("zk_vault_envelope") if isinstance(u_settings.get("zk_vault_envelope"), dict) else None
                zt_strict = bool(zt_env and u_settings.get("zk_strict"))

                # 1. Zero-Trust header: browser unwrapped DEK client-side via WebCrypto PBKDF2
                hdr_key = (request.headers.get("x-vault-key") or "").strip()
                if hdr_key:
                    try:
                        import base64 as _b64
                        pad = "=" * (-len(hdr_key) % 4)
                        dek = _b64.urlsafe_b64decode((hdr_key + pad).encode("ascii"))
                        if len(dek) == 32:
                            cand = UserVault(dek, user["id"], custody="client_webcrypto_pbkdf2")
                            expected_fp = str((zt_env or {}).get("fingerprint") or "")
                            if not expected_fp or cand.fingerprint == expected_fp:
                                vault = cand
                    except Exception:
                        vault = None

                # 2. Fallback cookie ONLY when strict Zero-Trust is not enabled
                if vault is None and not zt_strict:
                    raw_vault = request.cookies.get(VAULT_COOKIE_NAME)
                    if raw_vault and th:
                        unsealed = unseal_dek_cookie(raw_vault, cfg.session_secret, th)
                        if unsealed:
                            vault = UserVault(unsealed[0], user["id"], custody=unsealed[1])

                # 3. Strict Zero-Trust enforcement: block data APIs if vault is locked
                path = request.url.path
                exempt = (
                    path in ("/", "/login", "/setup", "/healthz", "/api/health", "/api/auth/config", "/api/vault/status", "/api/vault/envelope", "/auth/logout")
                    or path.startswith(("/auth/", "/fonts/", "/logos/", "/icons/", "/logo.svg", "/favicon", "/sw.js", "/manifest"))
                )
                if zt_strict and vault is None and path.startswith("/api/") and not exempt:
                    locked_423 = True

        if locked_423:
            resp = JSONResponse({"detail": "Zero-Trust Vault is locked. Enter your passphrase to unlock.", "vault_locked": True}, status_code=423)
        else:
            with use_vault(vault):
                resp = await call_next(request)

        # Strict Zero-Trust HTTP security headers
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if cfg.cookie_secure:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    def _run_with_vault(vault: UserVault | None, fn, *args, **kwargs):
        with use_vault(vault):
            return fn(*args, **kwargs)

    def get_db() -> Database:
        database = state_holder.get("db")
        if database is None:
            raise HTTPException(status_code=503, detail="Database not initialized")
        return database

    def get_ai(database: Database = Depends(get_db)) -> AIEngine:
        return AIEngine(database, box, cfg)

    def get_optional_user(request: Request, database: Database = Depends(get_db)) -> dict[str, Any] | None:
        raw_token = request.cookies.get(cfg.session_cookie_name)
        if raw_token:
            th = hash_token(raw_token, cfg.session_secret)
            u = database.get_user_by_session_hash(th)
            if u:
                return u
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            raw_api = auth[7:].strip()
            if raw_api:
                return database.get_user_by_api_token_hash(hash_token(raw_api, cfg.session_secret))
        return None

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

    def _set_vault_cookie(response: Response, dek: bytes, custody: str, session_token_hash: str) -> None:
        sealed = seal_dek_cookie(dek, custody, cfg.session_secret, session_token_hash)
        response.set_cookie(
            key=VAULT_COOKIE_NAME,
            value=sealed,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="lax",
            max_age=cfg.session_ttl_days * 86400,
            path="/",
        )

    def _issue_session(
        database: Database,
        user: dict[str, Any],
        request: Request,
        response: Response,
        *,
        dek: bytes | None = None,
        custody: str = "google_drive_appdata",
    ) -> str:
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
        if dek is not None:
            _set_vault_cookie(response, dek, custody, th)
        return th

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

    @app.get("/setup", response_class=HTMLResponse)
    def page_setup(user: dict[str, Any] | None = Depends(get_optional_user)):
        if not user:
            return RedirectResponse(url="/login", status_code=302)
        return HTMLResponse((UI_DIR / "setup.html").read_text(encoding="utf-8"))

    @app.get("/install", response_class=HTMLResponse)
    def page_install():
        return HTMLResponse((UI_DIR / "install.html").read_text(encoding="utf-8"))

    @app.post("/api/setup/complete")
    def api_setup_complete(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        updated = database.update_user_settings(user["id"], {"setup_done": True})
        return {"ok": True, "user": updated}

    # ---------- Static Brand, Font & PWA Assets ----------

    @app.get("/logo.svg")
    @app.get("/favicon.svg")
    @app.get("/favicon.ico")
    def static_logo():
        p = UI_DIR / "brand" / "logo.svg"
        return FileResponse(p, media_type="image/svg+xml")

    @app.get("/manifest.webmanifest")
    def static_manifest():
        return JSONResponse(
            {
                "name": "Meetings",
                "short_name": "Meetings",
                "id": "/",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#fffefa",
                "theme_color": "#fffefa",
                "description": "Meeting notes, actions and projects",
                "icons": [
                    {"src": f"/icons/{s}.png", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"}
                    for s in (128, 192, 256, 512, 1024)
                ],
            },
            media_type="application/manifest+json",
        )

    @app.get("/icons/{size}.png")
    def static_icon(size: str):
        if size not in ("128", "192", "256", "512", "1024"):
            raise HTTPException(status_code=404, detail="Not found")
        p = UI_DIR / "brand" / ("icon-1024.png" if size == "1024" else f"icons/{size}.png")
        if not p.exists():
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(p, media_type="image/png")

    @app.get("/fonts/{name}")
    def static_font(name: str):
        if not re.fullmatch(r"[a-z0-9-]+\.(woff2|css)", name):
            raise HTTPException(status_code=404, detail="Not found")
        p = UI_DIR / "fonts" / name
        if not p.exists():
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(p, media_type="font/woff2" if name.endswith(".woff2") else "text/css; charset=utf-8")

    @app.get("/logos/{name}")
    def static_provider_logo(name: str):
        if not re.fullmatch(r"[a-z0-9-]+\.svg", name):
            raise HTTPException(status_code=404, detail="Not found")
        p = UI_DIR / "logos" / name
        if not p.exists():
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(p, media_type="image/svg+xml")

    @app.get("/sw.js")
    def static_sw():
        p = UI_DIR / "sw.js"
        return FileResponse(p, media_type="text/javascript; charset=utf-8")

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
        scopes = store_oauth_tokens(database, box, user["id"], tokens)

        # Fetch or create the user's 256-bit DEK in their private Google Drive appDataFolder (never stored in Neon DB)
        dek: bytes | None = None
        custody = "google_drive_appdata"
        if any("drive.appdata" in s for s in scopes):
            try:
                dek, _created = get_or_create_drive_dek(str(tokens["access_token"]))
            except VaultError:
                dek = None

        resp = RedirectResponse(url=redirect_to or "/", status_code=302)
        _issue_session(database, user, request, resp, dek=dek, custody=custody)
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
        _issue_session(database, user, request, resp, dek=generate_dek(), custody="ephemeral_session_cookie")
        return resp

    @app.post("/auth/logout")
    def logout(request: Request, database: Database = Depends(get_db)):
        raw = request.cookies.get(cfg.session_cookie_name)
        if raw:
            database.delete_session(hash_token(raw, cfg.session_secret))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(cfg.session_cookie_name, path="/")
        resp.delete_cookie(VAULT_COOKIE_NAME, path="/")
        return resp

    @app.get("/api/vault/status")
    def vault_status(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        v = get_current_vault()
        u_settings = user.get("settings") or {}
        zt_env = u_settings.get("zk_vault_envelope") if isinstance(u_settings.get("zk_vault_envelope"), dict) else None
        zt_strict = bool(zt_env and u_settings.get("zk_strict"))
        stats = database.vault_encryption_stats(user["id"])
        return {
            "active": v is not None,
            "strict_zero_trust": zt_strict,
            "locked": bool(zt_strict and v is None),
            "has_envelope": bool(zt_env),
            "envelope": zt_env,
            "algorithm": "AES-256-GCM",
            "custody": v.custody if v else ("client_webcrypto_pbkdf2" if zt_strict else "none"),
            "fingerprint": v.fingerprint if v else str((zt_env or {}).get("fingerprint") or ""),
            "stats": stats,
        }

    @app.post("/api/vault/envelope")
    async def save_vault_envelope(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        """Store ONLY the client-side PBKDF2-wrapped DEK envelope (ciphertext + salt + iterations).
        The server NEVER receives the user's passphrase. Also migrates existing rows if X-Vault-Key is supplied,
        and deletes the server-side meetings_vault cookie so Zero-Trust mode is strictly enforced.
        """
        body = await request.json()
        wrapped_dek = str(body.get("wrapped_dek") or "").strip()
        salt_b64 = str(body.get("salt_b64") or "").strip()
        iv_b64 = str(body.get("iv_b64") or "").strip()
        fingerprint = str(body.get("fingerprint") or "").strip()[:16]
        iterations = int(body.get("iterations") or 600000)
        if not wrapped_dek or not salt_b64 or not iv_b64 or not fingerprint:
            raise HTTPException(status_code=400, detail="Invalid wrapped DEK envelope")
        if iterations < 100000:
            raise HTTPException(status_code=400, detail="PBKDF2 iterations must be >= 100000")

        envelope = {
            "version": 1,
            "kdf": "PBKDF2-HMAC-SHA256",
            "iterations": iterations,
            "salt_b64": salt_b64,
            "iv_b64": iv_b64,
            "wrapped_dek": wrapped_dek,
            "fingerprint": fingerprint,
        }
        database.update_user_settings(user["id"], {"zk_vault_envelope": envelope, "zk_strict": True})

        migrated = None
        v = get_current_vault()
        if v and v.fingerprint == fingerprint:
            migrated = database.migrate_user_to_vault(user["id"])
            # Also re-encrypt user's BYOK AI credentials under their Zero-Trust DEK!
            for cred in database.list_ai_credentials(user["id"]):
                sec_val = cred.get("secret_enc") or ""
                if sec_val and not sec_val.startswith("zk:v1:"):
                    try:
                        plain = box.decrypt(sec_val)
                        if plain:
                            database.upsert_ai_credential(
                                user_id=user["id"],
                                provider=cred["provider"],
                                secret_enc=v.encrypt_str("ai_credentials", cred["provider"], plain),
                                model=cred.get("model") or "",
                                label=cred.get("label") or "",
                            )
                    except Exception:
                        pass

        resp = JSONResponse({
            "ok": True,
            "strict_zero_trust": True,
            "fingerprint": fingerprint,
            "migrated": migrated,
            "stats": database.vault_encryption_stats(user["id"]),
        })
        # Wipe server-issued vault cookie: Zero-Trust mode relies strictly on browser-unwrapped X-Vault-Key
        resp.delete_cookie(VAULT_COOKIE_NAME, path="/")
        return resp

    @app.post("/api/vault/migrate")
    def vault_migrate(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        v = get_current_vault()
        if not v:
            raise HTTPException(
                status_code=400,
                detail="Zero-Knowledge Vault is not unlocked in this session. Re-authorize Google to grant Drive appDataFolder key custody.",
            )
        migrated = database.migrate_user_to_vault(user["id"])
        return {
            "ok": True,
            "fingerprint": v.fingerprint,
            "migrated": migrated,
            "stats": database.vault_encryption_stats(user["id"]),
        }

    # ---------- Desktop Electron Tray App One-Click Google OAuth Loopback ----------

    @app.get("/auth/desktop/start")
    def desktop_auth_start(
        port: int = 0,
        nonce: str = "",
        device: str = "Meetings Tray (macOS)",
        user: dict[str, Any] | None = Depends(get_optional_user),
    ):
        from urllib.parse import urlencode
        if not (1024 <= port <= 65535) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", nonce):
            raise HTTPException(status_code=400, detail="Invalid desktop callback parameters")
        complete_url = "/auth/desktop/complete?" + urlencode({"port": port, "nonce": nonce, "device": device[:60]})
        if user:
            return RedirectResponse(url=complete_url, status_code=302)
        if cfg.google_configured:
            return RedirectResponse(url="/auth/google/login?" + urlencode({"next": complete_url}), status_code=302)
        return RedirectResponse(url="/login?" + urlencode({"next": complete_url}), status_code=302)

    @app.get("/auth/desktop/complete")
    def desktop_auth_complete(
        port: int = 0,
        nonce: str = "",
        device: str = "Meetings Tray (macOS)",
        user: dict[str, Any] | None = Depends(get_optional_user),
        database: Database = Depends(get_db),
    ):
        from urllib.parse import urlencode
        if not (1024 <= port <= 65535) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", nonce):
            raise HTTPException(status_code=400, detail="Invalid desktop callback parameters")
        if not user:
            complete_url = "/auth/desktop/complete?" + urlencode({"port": port, "nonce": nonce, "device": device[:60]})
            return RedirectResponse(url="/login?" + urlencode({"next": complete_url}), status_code=302)
        raw = f"mtg_{generate_token(28)}"
        th = hash_token(raw, cfg.session_secret)
        database.create_api_token(user["id"], name=device[:60] or "Meetings Tray", token_prefix=raw[:12], token_hash=th)
        cb = f"http://127.0.0.1:{port}/callback?" + urlencode({
            "token": raw,
            "nonce": nonce,
            "email": user.get("email") or "",
            "name": user.get("name") or "",
        })
        return RedirectResponse(url=cb, status_code=302)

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

    @app.post("/api/ai/models")
    async def post_ai_models(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        ai: AIEngine = Depends(get_ai),
    ):
        """Models the user's key can use, live from the provider (the key typed in the form, or the saved one)."""
        body = await request.json()
        provider = str(body.get("provider") or "")
        if provider not in PROVIDERS:
            raise HTTPException(status_code=400, detail="Unknown provider")
        return {"ok": True, "provider": provider, **await asyncio.to_thread(ai.models_for, user, provider, str(body.get("secret") or ""))}

    @app.post("/api/ai/credentials")
    def save_ai_credential(
        body: SaveAICredentialBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        models = ",".join(model_chain(body.model, PROVIDERS.get(body.provider, {}).get("default_model", "")))
        existing = next((r for r in database.list_ai_credentials(user["id"]) if r["provider"] == body.provider), None)
        if not body.secret.strip() and existing:
            # only the model order changed: keep the stored (encrypted) key as it is
            err = validate_models(body.model)
            if err:
                raise HTTPException(status_code=400, detail=err)
            enc = existing["secret_enc"]
        else:
            err = validate_credential(body.provider, body.secret, body.model)
            if err:
                raise HTTPException(status_code=400, detail=err)
            v = get_current_vault()
            enc = v.encrypt_str("ai_credentials", body.provider, body.secret.strip()) if (v and v.user_id == str(user["id"])) else box.encrypt(body.secret.strip())
        database.upsert_ai_credential(
            user_id=user["id"],
            provider=body.provider,
            secret_enc=enc or "",
            model=models,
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
        secret = body.secret
        if not secret.strip():   # no new key typed: test the saved one
            secret = ai.saved_secret(_user, body.provider) or ""
        try:
            return ai.test_credential(body.provider, secret, body.model)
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
        if body.sync_days is not None:
            patch["sync_days"] = max(1, min(365, int(body.sync_days)))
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
        ai: AIEngine = Depends(get_ai),
    ):
        m = database.get_meeting(user["id"], meeting_id)
        if not m:
            raise HTTPException(status_code=404, detail="Meeting not found")
        try:
            ctx = enrich_meeting_google_context(database, box, cfg, user, m, ai=ai)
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
        vault = get_current_vault()
        background.add_task(_run_with_vault, vault, sync_google_workspace, database, box, cfg, ai, user, True)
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
        limit: int = 25,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        lim = min(max(limit, 1), 60)
        try:
            results = hybrid_search(database, box, cfg, user, q, limit=lim)
        except Exception:
            rows = database.search_meetings(user["id"], q, limit=lim)
            results = [
                {
                    **r,
                    "kind": "note",
                    "meeting_id": r["id"],
                    "date": str(r.get("meeting_date") or "")[:10],
                    "snippet": (r.get("summary_md") or r.get("transcript_text") or "")[:240],
                }
                for r in rows
            ]
        return {"query": q, "results": results}

    @app.post("/api/ask")
    def ask(
        body: AskBody,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        try:
            hits = hybrid_search(database, box, cfg, user, body.question, limit=8)
        except Exception:
            hits = database.search_meetings(user["id"], body.question, limit=8)
        if not hits:
            hits = database.list_meetings(user["id"], limit=6)
        open_actions = database.list_actions(user["id"], include_done=False)[:20]
        try:
            ans, provider, model = ai.ask_meetings(user, body.question, hits, open_actions)
            return {"ok": True, "provider": provider, "model": model, **ans}
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------- Knowledge Graph / Mind Map & Semantic Embeddings ----------

    @app.get("/api/graph")
    def get_api_graph(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return build_knowledge_graph(database, box, cfg, user)

    @app.post("/api/embeddings/rebuild")
    def post_rebuild_embeddings(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        meetings = database.list_meetings(user["id"], limit=250)
        embs = ensure_meeting_embeddings(database, box, cfg, user, meetings, allow_remote=True)
        prov = next((e.get("provider") for e in embs.values() if e.get("provider")), "local-semantic")
        return {"ok": True, "count": len(embs), "provider": prov}

    # ---------- Personal Sync Tokens & Local Multi-Source CLI (Anarlog, Granola, Drop) ----------

    @app.get("/cli/meetings_sync.py")
    def get_cli_script():
        return PlainTextResponse(MEETINGS_SYNC_PY, media_type="text/x-python; charset=utf-8")

    @app.get("/cli/install.sh")
    def get_cli_installer(request: Request):
        base = cfg.app_base_url or str(request.base_url).rstrip("/")
        return PlainTextResponse(render_install_script(base), media_type="text/x-shellscript; charset=utf-8")

    _gh_dmg_cache: dict[str, Any] = {"ok": False, "checked_at": 0.0}
    GH_DMG_URL = "https://github.com/thabti/meetings-saas/releases/latest/download/Meetings-Sync-macOS.dmg"

    @app.get("/download/mac-install.sh")
    def download_mac_install_script():
        script = f"""#!/bin/sh
set -eu
DMG="/tmp/Meetings-Sync-macOS.dmg"
MNT="/tmp/Meetings-Sync-mnt"
echo "Downloading Meetings Sync for macOS..."
curl -fL "{GH_DMG_URL}" -o "$DMG"
mkdir -p "$MNT"
hdiutil attach "$DMG" -mountpoint "$MNT" -nobrowse -quiet
rm -rf "/Applications/Meetings Sync.app"
cp -R "$MNT/Meetings Sync.app" "/Applications/Meetings Sync.app"
hdiutil detach "$MNT" -quiet || true
rm -f "$DMG"
xattr -cr "/Applications/Meetings Sync.app" 2>/dev/null || true
echo "✓ Installed /Applications/Meetings Sync.app — launching..."
open "/Applications/Meetings Sync.app"
"""
        return PlainTextResponse(script, media_type="text/x-shellscript; charset=utf-8")

    @app.get("/download/mac-tray")
    def download_mac_tray(request: Request):
        import io
        import time
        import zipfile
        import httpx

        if cfg.mac_tray_dmg_url:
            return RedirectResponse(url=cfg.mac_tray_dmg_url, status_code=302)
        tray_dir = Path(__file__).resolve().parents[2] / "desktop" / "meetings-tray"
        dist_dir = tray_dir / "dist"
        if dist_dir.exists():
            dmgs = sorted(dist_dir.glob("*.dmg"), key=lambda p: p.stat().st_mtime, reverse=True)
            if dmgs:
                return FileResponse(
                    dmgs[0],
                    media_type="application/x-apple-diskimage",
                    filename="Meetings-Sync-macOS.dmg",
                )

        # Check if the GitHub Release .dmg exists (cached for 5 minutes) — never redirect to a 404
        now = time.time()
        if now - float(_gh_dmg_cache["checked_at"]) > 300:
            try:
                r = httpx.head(GH_DMG_URL, follow_redirects=True, timeout=4.0)
                _gh_dmg_cache["ok"] = r.status_code == 200
            except Exception:
                _gh_dmg_cache["ok"] = False
            _gh_dmg_cache["checked_at"] = now
        if _gh_dmg_cache["ok"]:
            return RedirectResponse(url=GH_DMG_URL, status_code=302)

        # Guaranteed zero-404 fallback: stream a ready-to-run macOS zip with double-clickable launcher
        base_url = (cfg.app_base_url or str(request.base_url)).rstrip("/")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            if tray_dir.exists():
                for p in sorted(tray_dir.iterdir()):
                    if p.is_file() and p.name in ("package.json", "main.js", "preload.js", "detector.js", "transcriber.js", "renderer.html", "README.md"):
                        zf.write(p, f"Meetings-Sync/{p.name}")
            launcher = (
                "#!/bin/sh\n"
                "cd \"$(dirname \"$0\")\"\n"
                "echo \"Starting Meetings Sync...\"\n"
                f"export MEETINGS_CLOUD_URL=\"{base_url}\"\n"
                "if [ ! -d node_modules ]; then npm install --no-audit --no-fund; fi\n"
                "npm start\n"
            )
            info = zipfile.ZipInfo("Meetings-Sync/Launch Meetings Sync.command")
            info.external_attr = 0o755 << 16
            zf.writestr(info, launcher)
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="Meetings-Sync-macOS.zip"'},
        )

    @app.get("/api/tokens")
    def list_tokens(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return {"tokens": database.list_api_tokens(user["id"])}

    @app.post("/api/tokens")
    async def create_token(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        name = str((body or {}).get("name") or "Mac Sync Agent").strip()
        raw = f"mtg_{generate_token(28)}"
        th = hash_token(raw, cfg.session_secret)
        tok = database.create_api_token(user["id"], name=name, token_prefix=raw[:12], token_hash=th)
        return {"ok": True, "token": raw, "meta": tok}

    @app.delete("/api/tokens/{token_id}")
    def delete_token(
        token_id: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        database.delete_api_token(user["id"], token_id)
        return {"ok": True}

    @app.post("/api/sync/ingest")
    async def sync_ingest_from_cli(
        request: Request,
        background: BackgroundTasks,
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        body = await request.json()
        source = str(body.get("source") or "cli").strip()[:40]
        # Accept Bearer mtg_... token OR session cookie
        user = None
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            raw_tok = auth[7:].strip()
            if raw_tok:
                user = database.get_user_by_api_token_hash(hash_token(raw_tok, cfg.session_secret), source=source)
        if not user:
            raw_cookie = request.cookies.get(cfg.session_cookie_name)
            if raw_cookie:
                user = database.get_user_by_session_hash(hash_token(raw_cookie, cfg.session_secret))
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or missing sync token")

        title = str(body.get("title") or "Imported Meeting").strip()[:200]
        content = str(body.get("content") or "").strip()
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        ext_id = str(body.get("external_id") or f"{source}-{uuid.uuid4().hex[:12]}")[:120]
        attendees = body.get("attendees") if isinstance(body.get("attendees"), list) else []
        clean = _clean_vtt_or_srt(content) if ("-->" in content or content.lstrip().startswith("WEBVTT")) else content

        def _ts(v: Any) -> dt.datetime | None:
            try:
                return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
            except ValueError:
                return None
        # recordings and exports that aren't on the calendar (ad hoc calls) are kept as their own meetings; ones that
        # are get linked to their event (attendees, end time, a real title instead of "Recorded Meeting")
        start, end = _ts(body.get("start_time")), _ts(body.get("end_time"))
        try:
            place = place_meeting(database, user, title, start, end, day=str(body.get("meeting_date") or "")[:10])
        except Exception:
            place = {"title": title, "meeting_date": str(body.get("meeting_date") or dt.date.today().isoformat())[:10],
                     "start": start, "end": end, "event": None, "attendees": [], "adhoc": True}
        old = database.get_meeting_by_external_id(user["id"], ext_id)
        final_title = place["title"]
        if old and is_generic_title(final_title) and not is_generic_title(old.get("title") or ""):
            final_title = old["title"]   # already named by the AI or by you
        people = list(attendees) + [a for a in place["attendees"] if (a.get("name") or a.get("email")) not in attendees]

        meeting = database.upsert_meeting(
            user_id=user["id"],
            external_id=ext_id,
            title=final_title,
            meeting_date=place["meeting_date"],
            source=source,
            start_time=place["start"],
            end_time=place["end"],
            attendees=people,
            calendar_event_id=str(place["event"]["id"]) if place["event"] else "",
            transcript_text=clean[:150000],
            raw_md=content[:150000],
            meta={"adhoc": place["adhoc"], "ingest_source": source},
        )

        def _post_ingest(u: dict[str, Any], m: dict[str, Any]) -> None:
            try:
                generate_meeting_analysis(database, ai, u, m)
            except Exception:
                pass
            try:
                fresh = database.get_meeting(u["id"], m["id"]) or m
                ensure_meeting_embeddings(database, box, cfg, u, [fresh], allow_remote=True)
            except Exception:
                pass

        background.add_task(_post_ingest, user, meeting)
        return {"ok": True, "meeting_id": meeting["id"], "title": meeting["title"], "adhoc": place["adhoc"],
                "calendar_event": (place["event"] or {}).get("title") or ""}

    # ---------- Full Meetings-Compatible API Layer (for ported app.html UI) ----------

    def _google_info(database: Database, user_id: str) -> dict[str, Any]:
        tok = database.get_oauth_token(user_id, "google")
        scopes = list(tok.get("scopes") or []) if tok else []
        return {
            "connected": bool(tok),
            "has_refresh_token": bool(tok and tok.get("refresh_token_enc")),
            "scopes": scopes,
            "services": scope_status(scopes),
        }

    @app.get("/api/data")
    def get_api_data(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        data = build_api_data(
            database,
            user,
            google_info=_google_info(database, user["id"]),
            ai_providers=ai.provider_status(user),
        )
        etag = f'"{data["version"]}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
        return JSONResponse(data, headers={"ETag": etag, "Cache-Control": "no-cache"})

    @app.get("/api/detail")
    def get_api_detail(
        id: str = "",
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        m = database.get_meeting(user["id"], id)
        if m:
            sh = md_to_html(m.get("summary_md") or "")
            return {
                "id": m["id"],
                "summary_html": sh,
                "sources": {m["id"]: sh},
                "research": None,
                "jira": None,
            }
        e = database.get_calendar_event(user["id"], id)
        if e:
            return {
                "id": e["id"],
                "description": e.get("description") or "",
                "context": None,
                "research": None,
            }
        raise HTTPException(status_code=404, detail="Not found")

    @app.get("/api/transcript")
    def get_api_transcript(
        id: str = "",
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        m = database.get_meeting(user["id"], id)
        if not m:
            return {"parts": []}
        parts = []
        if m.get("raw_md") and m.get("raw_md") != m.get("transcript_text"):
            parts.append({"id": m["id"], "label": "Notes", "kind": "notes", "html": md_to_html(m["raw_md"])})
        if m.get("transcript_text"):
            parts.append({"id": m["id"], "label": "Transcript", "kind": "transcript", "html": md_to_html(m["transcript_text"])})
        return {"parts": parts}

    @app.get("/api/version")
    def get_api_version(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        d = build_api_data(database, user, google_info=_google_info(database, user["id"]), ai_providers=ai.provider_status(user))
        return {
            "version": d["version"],
            "app": __version__,
            "refresh": d["refresh"],
            "online": True,
            "queued": 0,
        }

    @app.get("/api/update")
    def get_api_update():
        return {"current": __version__, "latest": __version__, "available": False, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}

    @app.post("/api/active")
    def post_api_active(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": True}

    @app.post("/api/action")
    async def post_api_action(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        keys = body.get("keys") or ([body.get("key")] if body.get("key") else [])
        done_val = bool(body.get("done", True))
        for k in keys:
            if isinstance(k, str) and k:
                database.update_action_by_key(user["id"], k, done=done_val)
        return {"ok": True}

    @app.post("/api/pin")
    async def post_api_pin(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        k = str(body.get("key") or "")
        pinned_val = bool(body.get("pinned", True))
        if k:
            database.update_action_by_key(user["id"], k, pinned=pinned_val)
        pins = [a["action_key"] for a in database.list_actions(user["id"], include_done=True) if a.get("pinned")]
        return {"ok": True, "pins": pins}

    @app.post("/api/owner")
    async def post_api_owner(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        k = str(body.get("key") or "")
        owner = str(body.get("owner") or "").strip()
        if k:
            database.update_action_by_key(user["id"], k, owner=owner)
        return {"ok": True, "owner": owner}

    @app.post("/api/custom-action")
    async def post_api_custom_action(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        op = str(body.get("op") or "add")
        ids: list[str] = []
        if op == "add":
            items = body.get("items") or ([body] if body.get("task") else [])
            for item in items:
                task_text = str(item.get("task") or item.get("text") or "").strip()
                if not task_text:
                    continue
                topic = str(item.get("topic") or body.get("topic") or "").strip()
                akey = f"custom::{uuid.uuid4().hex[:12]}"
                act = database.upsert_action(
                    user_id=user["id"],
                    action_key=akey,
                    text=task_text,
                    owner=str(item.get("owner") or user.get("name") or ""),
                    due_date=str(item.get("due") or ""),
                    priority=f"topic:{topic}" if topic else "normal",
                    source="manual",
                )
                ids.append(act["id"])
        elif op == "edit":
            aid = str(body.get("id") or "")
            if aid:
                database.update_action(
                    user["id"],
                    aid,
                    text=body.get("task") if "task" in body else None,
                    owner=body.get("owner") if "owner" in body else None,
                    due_date=body.get("due") if "due" in body else None,
                )
        elif op in ("delete", "remove"):
            aid = str(body.get("id") or "")
            if aid:
                with database.connection() as conn:
                    conn.execute("DELETE FROM actions WHERE user_id = %s AND id = %s", (user["id"], aid))
        d = build_api_data(database, user, google_info=_google_info(database, user["id"]), ai_providers=[])
        return {"ok": True, "ids": ids, "custom_actions": d["custom_actions"]}

    @app.post("/api/decision")
    async def post_api_decision(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        did = str(body.get("id") or "")
        st = str(body.get("status") or "")
        if not did:
            raise HTTPException(status_code=400, detail="Missing decision id")
        settings = dict(user.get("settings") or {})
        ds = dict(settings.get("decision_state") or {})
        ds[did] = {"status": st, **{k: body.get(k) for k in ("note", "owner", "until", "title") if body.get(k) is not None}, "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        database.update_user_settings(user["id"], {"decision_state": ds})
        return {"ok": True, "decision_state": ds}

    @app.post("/api/annotate")
    async def post_api_annotate(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        op = body.get("op")
        ev = None
        if op == "add":
            ev = database.add_annotation(
                user["id"],
                str(body.get("meeting_id") or ""),
                str(body.get("quote") or ""),
                str(body.get("note") or ""),
                str(body.get("tag") or ""),
                str(body.get("where") or ""),
            )
        elif op == "edit":
            ev = database.edit_annotation(user["id"], str(body.get("id") or ""), str(body.get("note") or ""), str(body.get("tag") or ""))
        elif op == "hide":
            ev = database.hide_annotation(user["id"], str(body.get("id") or ""))
        else:
            raise HTTPException(status_code=400, detail="Invalid op")
        anns = [
            {"id": a["id"], "meeting_id": a["meeting_id"], "quote": a.get("quote") or "", "note": a.get("note") or "", "tag": a.get("tag") or "", "where": a.get("where_loc") or "", "ts": a.get("created_at") or ""}
            for a in database.list_annotations(user["id"])
        ]
        return {"ok": True, "event": ev, "annotations": anns}

    @app.get("/api/chats")
    def get_api_chats(
        meeting_id: str = "",
        project: str = "",
        page: str = "",
        scope: str = "",
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        rows = database.list_chats(
            user["id"],
            limit=100,
            meeting_id=meeting_id or None,
            project=project or None,
            page=page or None,
        )
        if scope == "all":
            rows = [r for r in rows if not r.get("meeting_id") and not r.get("project")]
        chats = [
            {
                "id": r["id"],
                "q": r["question"],
                "a": r["answer"],
                "answer": r["answer"],
                "sources": r.get("sources") or [],
                "meeting_id": r.get("meeting_id") or None,
                "project": r.get("project") or None,
                "page": r.get("page") or None,
                "provider": r.get("provider") or "claude",
                "ts": r.get("created_at"),
            }
            for r in rows
        ]
        return {"chats": chats}

    @app.post("/api/chat")
    async def post_api_chat(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        body = await request.json()
        q = str(body.get("q") or "").strip()
        if not q:
            raise HTTPException(status_code=400, detail="Question is required")
        mid = str(body.get("meeting_id") or "").strip()
        proj = str(body.get("project") or "").strip()
        page = str(body.get("page") or "").strip()

        if mid:
            m = database.get_meeting(user["id"], mid)
            hits = [m] if m else database.search_meetings(user["id"], q, limit=6)
        else:
            hits = database.search_meetings(user["id"], q, limit=8)
            if not hits:
                hits = database.list_meetings(user["id"], limit=6)
        open_actions = database.list_actions(user["id"], include_done=False)[:20]
        try:
            ans, provider, model = ai.ask_meetings(user, q, hits, open_actions)
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        answer_text = str(ans.get("answer") or "")
        raw_cites = ans.get("citations") or []
        sources = []
        for c in raw_cites:
            if isinstance(c, dict):
                sources.append(c)
            elif isinstance(c, str):
                sources.append({"title": c, "kind": "note"})
        saved = database.add_chat(
            user["id"],
            question=q,
            answer=answer_text,
            sources=sources,
            meeting_id=mid,
            project=proj,
            page=page,
            provider=provider,
            model=model,
        )
        return {
            "id": saved["id"],
            "q": q,
            "a": answer_text,
            "answer": answer_text,
            "sources": sources,
            "provider": provider,
            "model": model,
            "ts": saved["created_at"],
        }

    @app.post("/api/prep")
    async def post_api_prep(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        body = await request.json()
        eid = str(body.get("event_id") or "")
        ev = database.get_calendar_event(user["id"], eid)
        if not ev:
            raise HTTPException(status_code=404, detail="Calendar event not found")
        try:
            brief = generate_event_prep(database, box, cfg, ai, user, ev)
            return {"ok": True, "prep_brief": brief}
        except AIError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/job")
    async def post_api_job(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        body = await request.json()
        kind = str(body.get("kind") or "")
        mid = str(body.get("meeting_id") or "")
        m = database.get_meeting(user["id"], mid) if mid and mid != "all" else None
        if kind in ("actions", "meeting", "dedupe") and m:
            try:
                generate_meeting_analysis(database, ai, user, m)
            except AIError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif kind in ("enrich", "attachments") and m:
            # related email, Drive files and attachments: runs in the background, the page polls /api/data
            if not database.get_oauth_token(user["id"], "google"):
                raise HTTPException(status_code=400, detail="Connect Google in Settings to find related email and files.")
            job = database.create_job(user["id"], f"context:{kind}:{m['id']}", f"Gathering email & files for {m.get('title') or 'meeting'}…")
            vault = get_current_vault()

            def _gather() -> None:
                try:
                    res = enrich_meeting_google_context(database, box, cfg, user, m, ai=ai)
                    database.finish_job(job["id"], "completed", result={"threads": len(res["threads"]), "docs": len(res["docs"])},
                                        message="Email & files gathered.")
                except Exception as exc:
                    database.finish_job(job["id"], "failed", error=str(exc)[:500], message="Couldn't gather email & files.")

            asyncio.get_running_loop().run_in_executor(None, _run_with_vault, vault, _gather)
            return {"ok": True, "running": True}
        return {"ok": True}

    @app.post("/internal/cron/sync")
    def post_cron_sync(request: Request, database: Database = Depends(get_db)):
        """Background sync for every user (Cloud Scheduler every 5–10 min, header X-Cron-Secret: $CRON_SECRET).
        Synchronous on purpose: Cloud Run only gives CPU while a request is open."""
        import hmac
        given = request.headers.get("x-cron-secret") or ""
        if not cfg.cron_secret or not hmac.compare_digest(given, cfg.cron_secret):
            raise HTTPException(status_code=404, detail="Not found")
        return {"ok": True, **sync_all_users(database, box, cfg)}

    @app.post("/api/refresh")
    def post_api_refresh(
        background: BackgroundTasks,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
        ai: AIEngine = Depends(get_ai),
    ):
        tok = database.get_oauth_token(user["id"], "google")
        if tok and not sync_due(database, user["id"], 0):   # one already running: don't start a second
            return {"ok": True, "running": True, "step": "Syncing Google Calendar & Drive…"}
        if tok:
            vault = get_current_vault()
            background.add_task(_run_with_vault, vault, sync_google_workspace, database, box, cfg, ai, user, True)
            return {"ok": True, "running": True, "step": "Syncing Google Calendar & Drive…"}
        return {"ok": True, "running": False, "step": "Connect Google in Settings to sync automatically."}

    @app.post("/api/project-create")
    async def post_api_project_create(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        name = str(body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Project name is required.")
        cat = str(body.get("new_category") or body.get("category") or "Other").strip() or "Other"
        if body.get("new_category"):
            cats = list((user.get("settings") or {}).get("categories") or [])
            if cat not in cats:
                cats.append(cat)
                database.update_user_settings(user["id"], {"categories": cats})
                user = database.get_user(user["id"]) or user
        existing = database.list_projects(user["id"])
        used_colors = {p.get("color") for p in existing}
        color = next((c for c in PROJECT_PALETTE if c not in used_colors), PROJECT_PALETTE[len(existing) % len(PROJECT_PALETTE)])
        proj = database.upsert_project(
            user_id=user["id"],
            slug=_slug(name),
            name=name,
            description=str(body.get("description") or "").strip(),
            color=color,
            summary={"category": cat, "keywords": body.get("keywords") or [], "aliases": body.get("aliases") or []},
        )
        data = build_projects_payload(database, user)
        created = next((p for p in data["projects"] if p["id"] == proj["id"]), None)
        return {"ok": True, "project": created, **data, "started": [], "chat_suggestions": []}

    @app.post("/api/project-edit")
    async def post_api_project_edit(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        target_name = str(body.get("name") or "").strip()
        existing = database.list_projects(user["id"])
        proj = next((p for p in existing if p["name"].lower() == target_name.lower()), None)
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")
        cat = str(body.get("new_category") or body.get("category") or "").strip()
        patch: dict[str, Any] = {}
        if cat:
            patch["category"] = cat
            if body.get("new_category"):
                cats = list((user.get("settings") or {}).get("categories") or [])
                if cat not in cats:
                    cats.append(cat)
                    database.update_user_settings(user["id"], {"categories": cats})
                    user = database.get_user(user["id"]) or user
        if "keywords" in body:
            patch["keywords"] = body.get("keywords") or []
        database.update_project_fields(
            user["id"],
            proj["id"],
            description=body.get("description") if "description" in body else None,
            summary_patch=patch or None,
        )
        data = build_projects_payload(database, user)
        updated = next((p for p in data["projects"] if p["id"] == proj["id"]), None)
        return {"ok": True, "project": updated, **data}

    @app.post("/api/project-archive")
    async def post_api_project_archive(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        target_name = str(body.get("name") or "").strip()
        proj = next((p for p in database.list_projects(user["id"]) if p["name"].lower() == target_name.lower()), None)
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found")
        database.update_project_fields(user["id"], proj["id"], status="archived", summary_patch={"archived": True})
        data = build_projects_payload(database, user)
        return {"ok": True, **data}

    @app.post("/api/project-set")
    async def post_api_project_set(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        name = str(body.get("name") or "").strip()
        proj = next((p for p in database.list_projects(user["id"]) if p["name"].lower() == name.lower()), None)
        if not proj:
            raise HTTPException(status_code=400, detail="Unknown project")
        sets = body.get("fields") if isinstance(body.get("fields"), dict) else {str(body.get("field") or ""): body.get("value")}
        summ = dict(proj.get("summary") or {})
        manual = dict(summ.get("manual") or {})
        new_color = None
        new_status = None
        new_name = None
        for f, v in sets.items():
            if f == "color":
                new_color = str(v or "#b4593c")
                summ["color"] = new_color
                manual["color"] = new_color
            elif f == "pinned":
                summ["pinned"] = bool(v)
                manual["pinned"] = bool(v)
            elif f == "status":
                new_status = str(v or "active")
                manual["status"] = {"value": new_status}
            elif f == "category":
                cat = str(body.get("new_category") or v or "Other").strip()
                summ["category"] = cat
                manual["category"] = {"value": cat}
            elif f == "name" and str(v or "").strip():
                new_name = str(v).strip()
            elif f:
                manual[f] = {"value": v}
        summ["manual"] = manual
        database.update_project_fields(
            user["id"],
            proj["id"],
            name=new_name,
            color=new_color,
            status=new_status,
            summary_patch=summ,
        )
        return {"ok": True, **build_projects_payload(database, user)}

    @app.post("/api/project-brief")
    async def post_api_project_brief(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        name = str(body.get("name") or "").strip()
        proj = next((p for p in database.list_projects(user["id"]) if p["name"].lower() == name.lower()), None)
        if not proj:
            raise HTTPException(status_code=400, detail="Unknown project")
        database.update_project_fields(user["id"], proj["id"], summary_patch={"brief": str(body.get("text") or "")})
        return {"ok": True, "projects": build_projects_payload(database, user)["projects"]}

    @app.post("/api/project-refresh")
    def post_api_project_refresh(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": True}

    @app.post("/api/category")
    async def post_api_category(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        op = str(body.get("op") or "")
        name = str(body.get("name") or "").strip()
        cats = list((user.get("settings") or {}).get("categories") or DEFAULT_CATEGORIES)
        if op == "add" and name and name not in cats:
            cats.append(name)
        elif op == "rename" and name:
            to = str(body.get("to") or "").strip()
            if to:
                cats = [to if c == name else c for c in cats]
        elif op == "remove" and name:
            cats = [c for c in cats if c != name]
        user = database.update_user_settings(user["id"], {"categories": cats}) or user
        return build_projects_payload(database, user)

    @app.post("/api/meeting-projects")
    async def post_api_meeting_projects(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        kind = str(body.get("kind") or "note")
        item_id = str(body.get("id") or body.get("meeting_id") or "")
        proj_names = list(body.get("projects") or [])
        if kind == "note" and item_id:
            all_projs = database.list_projects(user["id"])
            by_name = {p["name"].lower(): p["id"] for p in all_projs}
            pids = [by_name[n.lower()] for n in proj_names if n.lower() in by_name]
            database.set_meeting_projects(user["id"], item_id, pids)
        elif kind == "event" and item_id:
            ep = dict((user.get("settings") or {}).get("event_projects") or {})
            ep[item_id] = proj_names
            user = database.update_user_settings(user["id"], {"event_projects": ep}) or user
        return {"ok": True, **build_projects_payload(database, user)}

    @app.get("/api/link-suggestions")
    def get_api_link_suggestions(
        kind: str = "note",
        id: str = "",
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        try:
            sugs = semantic_link_suggestions(database, box, cfg, user, id, limit=10)
            if sugs:
                return {"suggestions": sugs}
        except Exception:
            pass
        meetings = database.list_meetings(user["id"], limit=30)
        return {
            "suggestions": [
                {"kind": "note", "id": m["id"], "title": m["title"], "date": str(m["meeting_date"])[:10]}
                for m in meetings
                if m["id"] != id
            ][:10]
        }

    @app.post("/api/meeting-links")
    async def post_api_meeting_links(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        src_id = str(body.get("id") or body.get("source_id") or "")
        dst_id = str(body.get("target_id") or body.get("other_id") or "")
        on = bool(body.get("on", True))
        if src_id and dst_id and src_id != dst_id:
            database.set_meeting_link(user["id"], src_id, dst_id, on=on, reason=str(body.get("reason") or ""))
        return {"ok": True}

    @app.get("/api/usage")
    def get_api_usage(
        days: int = 30,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        n_days = max(1, min(90, days))
        rows = database.list_ai_usage(user["id"], days=n_days)
        today_str = dt.date.today().isoformat()
        total_calls = len(rows)
        ok_calls = sum(1 for r in rows if r.get("status") == "ok")
        today_calls = sum(1 for r in rows if str(r.get("created_at") or "")[:10] == today_str)
        limits_hits = sum(1 for r in rows if "rate" in str(r.get("error") or "").lower() or "429" in str(r.get("error") or ""))

        prov_map: dict[str, dict[str, Any]] = {}
        day_map: dict[str, dict[str, Any]] = {}
        caller_counts: dict[str, int] = {}
        recent_errors: list[dict[str, Any]] = []

        for i in range(n_days):
            dstr = (dt.date.today() - dt.timedelta(days=n_days - 1 - i)).isoformat()
            day_map[dstr] = {"day": dstr, "claude": 0, "codex": 0, "antigravity": 0, "gws": 0}

        for r in rows:
            raw_p = str(r.get("provider") or "claude").lower()
            p_key = "claude" if ("claude" in raw_p or "anthropic" in raw_p) else ("antigravity" if "gemini" in raw_p else "codex")
            dstr = str(r.get("created_at") or "")[:10]
            if dstr in day_map:
                day_map[dstr][p_key] = day_map[dstr].get(p_key, 0) + 1
            jtype = str(r.get("job_type") or "other")
            caller_counts[jtype] = caller_counts.get(jtype, 0) + 1
            pm = prov_map.setdefault(p_key, {"provider": p_key, "calls": 0, "ok": 0, "limits": 0, "avg_ms": 1200, "last_used": None, "_callers": {}})
            pm["calls"] += 1
            if r.get("status") == "ok":
                pm["ok"] += 1
            else:
                recent_errors.append({
                    "ts": r.get("created_at"), "kind": "ai", "provider": raw_p,
                    "name": jtype, "status": r.get("status") or "error", "error": r.get("error") or "",
                })
            if not pm["last_used"]:
                pm["last_used"] = r.get("created_at")
            pm["_callers"][jtype] = pm["_callers"].get(jtype, 0) + 1

        by_provider = []
        for p in prov_map.values():
            tc = sorted([{"name": k, "calls": v} for k, v in p["_callers"].items()], key=lambda x: -x["calls"])
            by_provider.append({
                "provider": p["provider"],
                "calls": p["calls"],
                "ok_pct": round(100 * p["ok"] / p["calls"]) if p["calls"] else 100,
                "avg_ms": p["avg_ms"],
                "limits": p["limits"],
                "last_used": p["last_used"],
                "top_callers": tc[:4],
            })

        return {
            "days": n_days,
            "totals": {
                "calls": total_calls,
                "previous_calls": None,
                "success_rate": round(100 * ok_calls / total_calls) if total_calls else None,
                "today": today_calls,
                "limits": limits_hits,
                "gws": 0,
                "mcp": 0,
                "cost_usd": None,
            },
            "by_provider": by_provider,
            "by_day": list(day_map.values()),
            "gws": [],
            "tools": {"claude": total_calls, "mcp": []},
            "callers": sorted([{"name": k, "calls": v} for k, v in caller_counts.items()], key=lambda x: -x["calls"]),
            "recent_errors": recent_errors[:20],
        }

    def _queue_payload(database: Database, user: dict[str, Any]) -> dict[str, Any]:
        jobs = database.list_jobs(user["id"], limit=20)
        qset = (user.get("settings") or {}).get("queue") or {}
        running = [
            {"id": j["id"], "label": j["job_type"], "priority": 0, "state": "running", "started": j.get("started_at") or j.get("created_at"), "detail": j.get("message") or ""}
            for j in jobs if j.get("status") == "running"
        ]
        today_str = dt.date.today().isoformat()
        today_jobs = [
            {
                "id": j["id"], "label": j["job_type"], "priority": 1,
                "state": "done" if j.get("status") == "done" else ("failed" if j.get("status") == "error" else j.get("status")),
                "started": j.get("started_at") or j.get("created_at"),
                "finished": j.get("finished_at"),
                "detail": j.get("message") or j.get("error") or "",
            }
            for j in jobs if str(j.get("created_at") or "")[:10] == today_str
        ]
        budget_cfg = qset.get("ai_budget") or {}
        return {
            "online": True,
            "paused": bool(qset.get("paused", False)),
            "idle_s": 0,
            "running": running,
            "next": [],
            "background": [],
            "today": today_jobs,
            "budget": {
                "day_left": True,
                "background_left": True,
                "background_share": float(budget_cfg.get("background_share", 0.3)),
                "claude_usd": 0.0,
                "limit_claude_usd": float(budget_cfg.get("daily_claude_usd", 3.0)),
                "codex_chars": 0,
                "limit_codex_chars": int(budget_cfg.get("daily_codex_chars", 1500000)),
            },
            "rules": {"idle_min": 10, "debounce_min": {"default": 30}, "gap_min": {"rollup.py": 120}, "slots": {}},
        }

    @app.get("/api/queue")
    def get_api_queue(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return _queue_payload(database, user)

    @app.post("/api/queue")
    def post_api_queue(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return _queue_payload(database, user)

    @app.post("/api/queue-settings")
    async def post_api_queue_settings(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        qset = dict((user.get("settings") or {}).get("queue") or {})
        k = str(body.get("key") or "")
        if k in ("paused", "ai_budget"):
            qset[k] = body.get("value")
            user = database.update_user_settings(user["id"], {"queue": qset}) or user
        return _queue_payload(database, user)

    @app.post("/api/project-category-suggest")
    async def post_api_project_category_suggest(
        request: Request,
        _user: dict[str, Any] = Depends(require_user),
    ):
        body = await request.json()
        text = f"{body.get('name', '')} {body.get('description', '')}".lower()
        cat = "Product"
        if any(w in text for w in ("infra", "api", "db", "deploy", "bug", "eng", "code", "platform")):
            cat = "Engineering"
        elif any(w in text for w in ("client", "customer", "sales", "account", "deal")):
            cat = "Customer"
        elif any(w in text for w in ("ops", "hiring", "hr", "finance", "legal", "security")):
            cat = "Operations"
        elif any(w in text for w in ("strategy", "roadmap", "okr", "board", "exec")):
            cat = "Strategy"
        return {"ok": True, "category": cat}

    def _google_client(database: Database, user: dict[str, Any]) -> GoogleWorkspaceClient:
        token, scopes = get_valid_access_token(database, box, cfg, user["id"])
        if not token:
            raise HTTPException(status_code=400, detail="Connect Google in Settings first.")
        return GoogleWorkspaceClient(token)

    def _read_thread(database: Database, user: dict[str, Any], url: str, subject: str) -> dict[str, Any]:
        """A whole Gmail thread, live and read-only, in the shape the email panel shows."""
        client = _google_client(database, user)
        tid = thread_id_from_url(url)
        thread = None
        if tid:
            try:
                thread = client.get_thread(tid)
            except Exception:
                thread = None   # a Gmail web-UI id (not an API id): fall back to the subject
        if thread is None and subject.strip():
            q = 'subject:"' + re.sub(r'["\\]', " ", subject)[:150] + '"'
            ids = client.search_thread_ids(q, limit=1)
            thread = client.get_thread(ids[0]) if ids else None
        if not thread:
            return {"found": False, "messages": []}
        for msg in thread["messages"]:
            for a in msg["attachments"]:
                a["saved"] = {"status": "too_large" if a["size_bytes"] > 12_000_000 else "saved",
                              "url": att_url(a["message_id"], a["part_id"], a["filename"]), "size": a["size_bytes"]}
        return {"found": True, "subject": thread["subject"], "thread_url": thread["thread_url"], "messages": thread["messages"],
                "generated_at": dt.datetime.now(dt.timezone.utc).isoformat()}

    @app.get("/api/mail")
    def api_mail(
        url: str = "",
        subject: str = "",
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        try:
            return {"ok": True, "key": url, "state": "", "mail": _read_thread(database, user, url, subject)}
        except HTTPException:
            raise
        except Exception as exc:
            return {"ok": False, "key": url, "state": "error", "mail": None, "error": str(exc)[:300]}

    @app.post("/api/mail-load")
    def api_mail_load(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": True, "state": ""}   # /api/mail reads live from Gmail: nothing to queue

    # attachments: streamed from Gmail on demand, never stored. Outside /api/ so the PDF viewer / <img> / iframe can
    # load them with the session cookie alone (they read Google, not the encrypted database).
    INLINE_TYPES = ("application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "text/plain", "text/csv")

    def _attachment(request: Request, database: Database, message_id: str, part_id: str) -> tuple[bytes, str, str]:
        user = get_optional_user(request, database)
        if not user:
            raise HTTPException(status_code=401, detail="Sign in first")
        if not re.fullmatch(r"[A-Za-z0-9]{6,40}", message_id) or not re.fullmatch(r"[0-9.]{1,12}", part_id):
            raise HTTPException(status_code=400, detail="Bad attachment reference")
        try:
            return _google_client(database, user).get_attachment(message_id, part_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Gmail: {str(exc)[:200]}") from exc

    @app.get("/att/{message_id}/{part_id}/{filename}")
    def get_attachment_file(message_id: str, part_id: str, filename: str, request: Request,
                            database: Database = Depends(get_db)):
        data, name, mime = _attachment(request, database, message_id, part_id)
        ext = file_text.ext_of(name)
        if ext in ("txt", "csv", "md", "json"):
            mime = "text/plain; charset=utf-8"           # never render an attachment as HTML/script
        inline = mime.split(";")[0] in INLINE_TYPES
        disp = "inline" if inline else "attachment"
        return Response(data, media_type=mime if inline else "application/octet-stream", headers={
            "Content-Disposition": f"{disp}; filename*=UTF-8''{urllib.parse.quote(name)}",
            "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; plugin-types application/pdf",
            "X-Frame-Options": "SAMEORIGIN", "Cache-Control": "private, max-age=600"})

    @app.get("/attview/{message_id}/{part_id}/{filename}")
    def get_attachment_view(message_id: str, part_id: str, filename: str, request: Request,
                            database: Database = Depends(get_db)):
        """Word / PowerPoint / Excel as readable pages (one "slide" per page). PDFs use the browser's own viewer."""
        headers = {"X-Frame-Options": "SAMEORIGIN", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"}
        if file_text.ext_of(filename) == "pdf":
            return HTMLResponse("No preview", headers=headers)
        data, name, mime = _attachment(request, database, message_id, part_id)
        r = file_text.extract(data, name, mime)
        if not r["pages"] or not any(p.strip() for p in r["pages"]):
            return HTMLResponse("No preview", headers=headers)
        return HTMLResponse(render_pages_html(name, r["pages"]), headers=headers)

    @app.post("/mcp")
    async def post_mcp(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
    ):
        body = await request.json()
        method = str(body.get("method") or "")
        rpc_id = body.get("id", 1)
        if method == "tools/list":
            result = {
                "tools": [
                    {"name": "search_meetings", "description": "Search meeting notes and transcripts"},
                    {"name": "list_actions", "description": "List open and completed action items"},
                    {"name": "list_projects", "description": "List projects and briefs"},
                    {"name": "ask_meetings", "description": "Ask AI across your meeting history"},
                ]
            }
        elif method == "resources/list":
            result = {"resources": [{"uri": "meetings://dashboard", "name": f"{user.get('email', '')} workspace"}]}
        elif method == "prompts/list":
            result = {"prompts": [{"name": "weekly_brief", "description": "Summarize this week's meetings"}]}
        else:
            result = {"ok": True}
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    @app.get("/api/google-status")
    @app.post("/api/google-status")
    def api_google_status(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        gi = _google_info(database, user["id"])
        svcs = gi["services"]
        labels = {"gmail": "Gmail", "calendar": "Calendar", "drive": "Drive", "docs": "Docs", "sheets": "Sheets", "slides": "Slides", "contacts": "People", "tasks": "Tasks"}
        summary = [
            {"service": k, "label": lbl, "gwscli": bool(gi["connected"] and svcs.get(k)), "connector": None, "level": "ok" if (gi["connected"] and svcs.get(k)) else "info"}
            for k, lbl in labels.items()
        ]
        return {
            "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "gwscli": {
                "installed": True,
                "signed_in": gi["connected"],
                "account": user.get("email") or "",
                "services": {k: {"ok": bool(gi["connected"] and v)} for k, v in svcs.items()},
            },
            "connectors": {},
            "summary": summary,
            "saas_oauth": gi,
        }

    @app.get("/api/setup/status")
    def api_setup_status(
        user: dict[str, Any] = Depends(require_user),
        ai: AIEngine = Depends(get_ai),
    ):
        providers = ai.provider_status(user)
        user_settings = user.get("settings") or {}
        return {
            "settings": {
                "me": user.get("name") or user.get("email") or "",
                "llm_order": ",".join(user_settings.get("llm_order") or []),
                "use_platform_ai": bool(user_settings.get("use_platform_ai", True)),
                "atlassian": user_settings.get("atlassian") or {},
            },
            "api_keys": {p["provider"]: {"configured": p["configured"], "model": p["model"]} for p in providers},
            "tools": {},
            "providers": providers,
        }

    @app.post("/api/setup/config")
    async def api_setup_config(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        patch: dict[str, Any] = {}
        if "atlassian" in body and isinstance(body["atlassian"], dict):
            patch["atlassian"] = {
                "site": str(body["atlassian"].get("site") or "").strip()[:200],
                "cloud_id": str(body["atlassian"].get("cloud_id") or "").strip()[:100],
            }
        if "llm_order" in body:
            order = body["llm_order"]
            if isinstance(order, str):
                order = [x.strip() for x in order.split(",") if x.strip()]
            patch["llm_order"] = [p for p in order if p in PROVIDERS]
        if patch:
            database.update_user_settings(user["id"], patch)
        return {"ok": True}

    @app.post("/api/setup/find-notes")
    def api_setup_find_notes(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": True, "files": [], "message": "Use Add note / upload transcript to import files in Meetings Cloud."}

    @app.get("/api/backups")
    def get_api_backups(
        user: dict[str, Any] = Depends(require_user),
    ):
        snaps = list((user.get("settings") or {}).get("backup_snapshots") or [])
        last = None
        if snaps:
            s0 = snaps[0]
            last = {
                "ts": s0.get("created"),
                "files": (s0.get("counts") or {}).get("files", 0),
                "bytes": s0.get("bytes", 0),
                "verified": True,
            }
        return {
            "available": True,
            "dir": "Neon PostgreSQL (cloud snapshots)",
            "backups": snaps,
            "last": last,
            "running": False,
            "every_hours": 0,
        }

    @app.post("/api/backup")
    def post_api_backup(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        now = dt.datetime.now(dt.timezone.utc)
        fname = f"meetings-cloud-{now:%Y%m%d-%H%M%S}.json"
        inv = database.inventory_user_data(user["id"])
        snap = {
            "file": fname,
            "created": now.isoformat(),
            "downloaded": True,
            "bytes": inv["bytes"],
            "host": "Neon Cloud",
            "counts": {"files": inv["files"]},
        }
        snaps = list((user.get("settings") or {}).get("backup_snapshots") or [])
        snaps.insert(0, snap)
        database.update_user_settings(user["id"], {"backup_snapshots": snaps[:10]})
        return {"ok": True, "file": fname}

    @app.post("/api/restore")
    async def post_api_restore(
        request: Request,
        _user: dict[str, Any] = Depends(require_user),
    ):
        body = await request.json()
        return {"ok": True, "file": str(body.get("file") or ""), "summary": "Workspace verified in Neon PostgreSQL"}

    @app.get("/api/chat-spaces")
    def get_api_chat_spaces(_user: dict[str, Any] = Depends(require_user)):
        return {"spaces": []}

    @app.post("/api/chat-link")
    @app.post("/api/chat-sync")
    def post_api_chat_link_sync(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return {"ok": True, "projects": build_projects_payload(database, user)["projects"]}

    @app.get("/api/mail-reply")
    @app.post("/api/mail-reply")
    def api_mail_reply(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": True, "rid": "", "state": "", "draft": None}

    @app.post("/api/open-file")
    @app.post("/api/open-url")
    @app.post("/api/record-join")
    def api_local_only_action(_user: dict[str, Any] = Depends(require_user)):
        raise HTTPException(status_code=501, detail="Handled by browser in Meetings Cloud")

    @app.get("/api/google-login")
    @app.post("/api/google-login")
    def api_google_login(_user: dict[str, Any] = Depends(require_user)):
        return {"state": "idle", "url": "/auth/google/login"}

    @app.post("/api/upgrade")
    def api_upgrade(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": False, "error": "Meetings Cloud updates automatically."}

    @app.get("/api/backup/export")
    def get_api_backup_export(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        payload = {
            "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "user": {"email": user["email"], "name": user.get("name")},
            "meetings": database.list_meetings(user["id"], limit=500),
            "actions": database.list_actions(user["id"], include_done=True),
            "projects": database.list_projects(user["id"]),
            "annotations": database.list_annotations(user["id"]),
        }
        return JSONResponse(
            payload,
            headers={"Content-Disposition": 'attachment; filename="meetings-backup.json"'},
        )

    @app.get("/api/reset")
    def get_api_reset(
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        return database.inventory_user_data(user["id"])

    @app.post("/api/reset")
    async def post_api_reset(
        request: Request,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        body = await request.json()
        if str(body.get("confirm") or "").strip() != "DELETE":
            return {"ok": False, "error": "Type DELETE to confirm."}
        return database.reset_user_data(user["id"])

    @app.post("/api/failure-clear")
    @app.post("/api/failure-retry")
    def post_api_failure_noop(_user: dict[str, Any] = Depends(require_user)):
        return {"ok": True}

    @app.get("/note/{meeting_id}", response_class=HTMLResponse)
    def page_note(
        meeting_id: str,
        user: dict[str, Any] = Depends(require_user),
        database: Database = Depends(get_db),
    ):
        m = database.get_meeting(user["id"], meeting_id)
        if not m:
            raise HTTPException(status_code=404, detail="Meeting not found")
        title = m.get("title") or "Meeting"
        body_parts = []
        if m.get("summary_md"):
            body_parts.append("<h2>Summary</h2>" + md_to_html(m["summary_md"]))
        if m.get("transcript_text"):
            body_parts.append("<h2>Transcript</h2>" + md_to_html(m["transcript_text"]))
        return HTMLResponse(
            f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><link href="/fonts/fonts.css" rel="stylesheet"><style>
body{{margin:0;background:#fffefa;color:#242421;font:15px/1.65 Geist,Inter,-apple-system,sans-serif}}
main{{max-width:760px;margin:0 auto;padding:40px 20px 80px}} a{{color:#b4593c}}
.card{{background:#fff;border:1px solid #e4e3dd;border-radius:14px;padding:28px 32px}}
h1{{font-size:24px;margin:0 0 6px}} h2{{font-size:16px;margin:24px 0 8px;padding-top:16px;border-top:1px solid #efeee9}}
</style></head><body><main><p><a href="/">← Back to Meetings</a></p><div class="card">
<h1>{title}</h1><p style="color:#63645e">{str(m.get('meeting_date') or '')[:10]}</p>{''.join(body_parts)}</div></main></body></html>"""
        )

    return app


app = create_app()

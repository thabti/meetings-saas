"""Google OAuth 2.0 flow with elevated Workspace scopes and automatic refresh token handling."""
from __future__ import annotations

import datetime as dt
from typing import Any
from urllib.parse import urlencode

import httpx

from saas.config import Settings
from saas.crypto import SecretBox
from saas.db import Database

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

SCOPE_SERVICES: dict[str, str] = {
    "gmail": "https://www.googleapis.com/auth/gmail.readonly",
    "calendar": "https://www.googleapis.com/auth/calendar.readonly",
    "drive": "https://www.googleapis.com/auth/drive.readonly",
    "vault": "https://www.googleapis.com/auth/drive.appdata",
    "docs": "https://www.googleapis.com/auth/documents.readonly",
    "sheets": "https://www.googleapis.com/auth/spreadsheets.readonly",
    "slides": "https://www.googleapis.com/auth/presentations.readonly",
    "contacts": "https://www.googleapis.com/auth/contacts.readonly",
    "tasks": "https://www.googleapis.com/auth/tasks.readonly",
    "chat": "https://www.googleapis.com/auth/chat.messages.readonly",
    "gmail_drafts": "https://www.googleapis.com/auth/gmail.compose",
}


class GoogleAuthError(RuntimeError):
    """Raised when Google OAuth exchange or refresh fails."""


def build_auth_url(settings: Settings, state: str, login_hint: str = "") -> str:
    if not settings.google_configured:
        raise GoogleAuthError("Google OAuth is not configured (set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)")
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.effective_redirect_uri,
        "response_type": "code",
        "scope": " ".join(settings.google_scopes),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_code(settings: Settings, code: str) -> dict[str, Any]:
    if not settings.google_configured:
        raise GoogleAuthError("Google OAuth is not configured")
    resp = httpx.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uri": settings.effective_redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise GoogleAuthError(f"Google token exchange failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()


def refresh_access_token(settings: Settings, refresh_token: str) -> dict[str, Any]:
    if not settings.google_configured:
        raise GoogleAuthError("Google OAuth is not configured")
    resp = httpx.post(
        GOOGLE_TOKEN_URL,
        data={
            "refresh_token": refresh_token,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "grant_type": "refresh_token",
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise GoogleAuthError(f"Google token refresh failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()


def fetch_userinfo(access_token: str) -> dict[str, Any]:
    resp = httpx.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15.0,
    )
    if resp.status_code != 200:
        raise GoogleAuthError(f"Google userinfo failed ({resp.status_code}): {resp.text[:300]}")
    return resp.json()


def store_oauth_tokens(
    db: Database,
    box: SecretBox,
    user_id: str,
    token_payload: dict[str, Any],
) -> list[str]:
    access_token = str(token_payload.get("access_token") or "")
    if not access_token:
        raise GoogleAuthError("Google token response missing access_token")
    refresh_token = token_payload.get("refresh_token")
    expires_in = int(token_payload.get("expires_in") or 3600)
    expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=expires_in)
    raw_scope = str(token_payload.get("scope") or "")
    scopes = [s.strip() for s in raw_scope.split() if s.strip()]
    db.upsert_oauth_token(
        user_id=user_id,
        provider="google",
        access_token_enc=box.encrypt(access_token) or "",
        refresh_token_enc=box.encrypt(refresh_token) if refresh_token else None,
        token_expiry=expiry,
        scopes=scopes,
    )
    return scopes


def get_valid_access_token(
    db: Database,
    box: SecretBox,
    settings: Settings,
    user_id: str,
) -> tuple[str | None, list[str]]:
    """Return a fresh Google access token and granted scopes for user_id, auto-refreshing if expiring soon."""
    row = db.get_oauth_token(user_id, "google")
    if not row:
        return None, []
    scopes = list(row.get("scopes") or [])
    access_token = box.decrypt(row.get("access_token_enc"))
    refresh_token = box.decrypt(row.get("refresh_token_enc"))
    expiry = row.get("token_expiry")
    now = dt.datetime.now(dt.timezone.utc)

    needs_refresh = not access_token or (
        isinstance(expiry, dt.datetime) and expiry <= now + dt.timedelta(minutes=5)
    )
    if needs_refresh and refresh_token and settings.google_configured:
        refreshed = refresh_access_token(settings, refresh_token)
        new_scopes = store_oauth_tokens(db, box, user_id, refreshed)
        return str(refreshed["access_token"]), new_scopes or scopes
    return access_token, scopes


def scope_status(granted_scopes: list[str]) -> dict[str, bool]:
    granted = set(granted_scopes or [])
    return {svc: (url in granted) for svc, url in SCOPE_SERVICES.items()}

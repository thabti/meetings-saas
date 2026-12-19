"""Environment-based configuration for Meetings SaaS."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


# Core Google Workspace scopes requested at login for full Meetings functionality.
# Documented in detail in docs/SAAS_SETUP.md.
DEFAULT_GOOGLE_SCOPES: tuple[str, ...] = (
    "openid",
    "email",
    "profile",
    # Gmail: read threads & messages for meeting email context and prep briefs
    "https://www.googleapis.com/auth/gmail.readonly",
    # Calendar: list/search events, attendees, Meet/Zoom links, upcoming prep
    "https://www.googleapis.com/auth/calendar.readonly",
    # Drive: import Google Meet "Notes by Gemini", transcripts, and shared attachments
    "https://www.googleapis.com/auth/drive.readonly",
    # Drive appDataFolder: zero-knowledge per-user AES-256-GCM vault key custody (never stored in our DB)
    "https://www.googleapis.com/auth/drive.appdata",
    # Docs / Sheets / Slides: read linked meeting docs & presentations
    "https://www.googleapis.com/auth/documents.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/presentations.readonly",
    # Contacts & Tasks: canonical attendee names and personal tasks
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/tasks.readonly",
)

# Optional Workspace-only scopes (enable via GOOGLE_INCLUDE_WORKSPACE_CHAT=1 for Workspace domains)
WORKSPACE_CHAT_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/chat.spaces.readonly",
    "https://www.googleapis.com/auth/chat.messages.readonly",
)

# Optional Gmail draft scope (enable via GOOGLE_ALLOW_GMAIL_DRAFTS=1 to create reply drafts)
GMAIL_DRAFT_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/gmail.compose",
)


def _bool_env(name: str, default: bool = False) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


@dataclass
class Settings:
    database_url: str = ""
    app_base_url: str = "http://localhost:8080"
    session_secret: str = "dev-insecure-session-secret-change-me"
    encryption_key: str = ""
    session_cookie_name: str = "meetings_session"
    session_ttl_days: int = 30
    cookie_secure: bool = False

    # Google OAuth 2.0
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    google_include_workspace_chat: bool = False
    google_allow_gmail_drafts: bool = False

    # Dev/test login mode (useful locally before Google OAuth client is configured)
    allow_dev_login: bool = False

    # Platform / Team fallback AI credentials (optional: lets operator supply a shared Claude token or API key)
    platform_claude_oauth_token: str = ""
    platform_anthropic_api_key: str = ""
    platform_openai_api_key: str = ""
    platform_openrouter_api_key: str = ""
    platform_gemini_api_key: str = ""
    platform_default_model: dict[str, str] = field(default_factory=lambda: {
        "claude_token": "claude-opus-5-5",
        "anthropic": "claude-opus-5-5",
        "openai": "gpt-5",
        "openrouter": "anthropic/claude-opus-5-5",
        "gemini": "gemini-2.5-pro",
    })

    # Claude CLI binary path (used when authenticating with CLAUDE_CODE_OAUTH_TOKEN)
    claude_bin: str = "claude"
    mac_tray_dmg_url: str = ""

    # Background sync (like the desktop app's 5-minute service): POST /internal/cron/sync with X-Cron-Secret from
    # Cloud Scheduler, and/or an in-process loop for always-on hosts (AUTO_SYNC_MINUTES > 0; off on Cloud Run).
    cron_secret: str = ""
    auto_sync_minutes: int = 0
    sync_interval_minutes: int = 10   # a user is synced again at most this often

    @property
    def google_scopes(self) -> list[str]:
        custom = os.environ.get("GOOGLE_OAUTH_SCOPES", "").strip()
        if custom:
            return [s.strip() for s in custom.split() if s.strip()]
        scopes = list(DEFAULT_GOOGLE_SCOPES)
        if self.google_include_workspace_chat:
            scopes.extend(WORKSPACE_CHAT_SCOPES)
        if self.google_allow_gmail_drafts:
            scopes.extend(GMAIL_DRAFT_SCOPES)
        return scopes

    @property
    def effective_redirect_uri(self) -> str:
        if self.google_redirect_uri:
            return self.google_redirect_uri
        return f"{self.app_base_url.rstrip('/')}/auth/google/callback"

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    def platform_key(self, provider: str) -> str:
        mapping = {
            "claude_token": self.platform_claude_oauth_token or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip(),
            "anthropic": self.platform_anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            "openai": self.platform_openai_api_key or os.environ.get("OPENAI_API_KEY", "").strip(),
            "openrouter": self.platform_openrouter_api_key or os.environ.get("OPENROUTER_API_KEY", "").strip(),
            "gemini": self.platform_gemini_api_key or os.environ.get("GEMINI_API_KEY", "").strip(),
        }
        return mapping.get(provider, "")


def load_settings() -> Settings:
    base_url = os.environ.get("APP_BASE_URL", "http://localhost:8080").strip().rstrip("/")
    is_https = base_url.startswith("https://")
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "").strip(),
        app_base_url=base_url,
        session_secret=os.environ.get("SESSION_SECRET", "dev-insecure-session-secret-change-me").strip(),
        encryption_key=os.environ.get("SAAS_ENCRYPTION_KEY", "").strip(),
        session_cookie_name=os.environ.get("SESSION_COOKIE_NAME", "meetings_session").strip(),
        session_ttl_days=int(os.environ.get("SESSION_TTL_DAYS", "30")),
        cookie_secure=_bool_env("COOKIE_SECURE", default=is_https),
        google_client_id=os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
        google_client_secret=os.environ.get("GOOGLE_CLIENT_SECRET", "").strip(),
        google_redirect_uri=os.environ.get("GOOGLE_REDIRECT_URI", "").strip(),
        google_include_workspace_chat=_bool_env("GOOGLE_INCLUDE_WORKSPACE_CHAT", False),
        google_allow_gmail_drafts=_bool_env("GOOGLE_ALLOW_GMAIL_DRAFTS", False),
        allow_dev_login=_bool_env("ALLOW_DEV_LOGIN", default=not is_https),
        platform_claude_oauth_token=os.environ.get("PLATFORM_CLAUDE_OAUTH_TOKEN", "").strip(),
        platform_anthropic_api_key=os.environ.get("PLATFORM_ANTHROPIC_API_KEY", "").strip(),
        platform_openai_api_key=os.environ.get("PLATFORM_OPENAI_API_KEY", "").strip(),
        platform_openrouter_api_key=os.environ.get("PLATFORM_OPENROUTER_API_KEY", "").strip(),
        platform_gemini_api_key=os.environ.get("PLATFORM_GEMINI_API_KEY", "").strip(),
        claude_bin=os.environ.get("CLAUDE_BIN", "claude").strip(),
        cron_secret=os.environ.get("CRON_SECRET", "").strip(),
        auto_sync_minutes=int(os.environ.get("AUTO_SYNC_MINUTES", "0") or 0),
        sync_interval_minutes=max(3, int(os.environ.get("SYNC_INTERVAL_MINUTES", "10") or 10)),
        mac_tray_dmg_url=os.environ.get("MAC_TRAY_DMG_URL", "").strip(),
    )

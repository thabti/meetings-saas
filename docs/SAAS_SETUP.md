# Meetings Cloud — Multi-Tenant SaaS Setup Guide

Meetings Cloud turns the local Meetings dashboard into a **multi-tenant SaaS application** hosted on **Google Cloud Run**, backed by **Neon PostgreSQL**, authenticated via **Google OAuth 2.0 (elevated Workspace permissions)**, and powered by **BYOK AI credentials (including Claude Pro/Max/Team setup-tokens) + optional platform fallback keys**.

---

## 1. Architecture Overview

| Layer | Technology | Purpose |
|---|---|---|
| **Backend API & UI** | Python 3.12 + FastAPI + Uvicorn (`src/saas/`) | Multi-tenant REST API, Google OAuth flow, background sync jobs, and vanilla JS SPA (`src/saas/ui/`) |
| **Database** | Neon PostgreSQL (`psycopg_pool`) | All tenant data (`users`, `sessions`, `oauth_tokens`, `ai_credentials`, `meetings`, `meeting_digests`, `actions`, `projects`, `calendar_events`, `sync_jobs`, `ai_usage`) + native PostgreSQL `tsvector` GIN full-text search |
| **Secrets at Rest** | Fernet AES-128-CBC + HMAC-SHA256 (`src/saas/crypto.py`) | Encrypts every user's Google OAuth `access_token` / `refresh_token` and AI API keys / Claude tokens before writing to Neon DB |
| **Google Workspace** | Direct REST API (`src/saas/google_client.py`) | Calendar, Drive ("Notes by Gemini"), Gmail, Docs, and Tasks using per-user auto-refreshed OAuth tokens |
| **AI Engine** | `src/saas/ai_engine.py` | Per-user BYOK + Claude OAuth setup-tokens (`@anthropic-ai/claude-code` CLI in isolated per-call env) + Anthropic / OpenAI / OpenRouter / Gemini HTTP APIs + optional operator platform fallback |
| **Hosting** | Docker + Google Cloud Run (`Dockerfile`, `deploy/cloudrun/deploy-saas.sh`) | Stateless container with Secret Manager integration |

---

## 2. Google OAuth 2.0 Setup (Elevated Permissions & Test Accounts)

Because Meetings needs access to Gmail, Calendar, Drive, and Docs, Google classifies these as **Sensitive / Restricted scopes**. While in **Testing** publishing status, you can add up to **100 Test Users** in Google Cloud Console without undergoing Google's security verification!

### Step-by-step in Google Cloud Console

1. **Enable Workspace APIs** in your GCP project (*APIs & Services → Library*):
   - **Gmail API**
   - **Google Calendar API**
   - **Google Drive API**
   - **Google Docs API**
   - **Google Sheets API**
   - **Google Slides API**
   - **Google People API** (Contacts)
   - **Google Tasks API**
   - *(Optional, Workspace domains only)* **Google Chat API**

2. **Configure OAuth Consent Screen** (*Google Auth Platform → Branding / Audience / Data Access*):
   - User Type: **External** (or **Internal** if all users are in your Google Workspace org).
   - Publishing status: **Testing**.
   - **Test users**: Add every Gmail / Workspace test account you want to sign in with.

3. **Add Scopes** (requested automatically on login via `access_type=offline&prompt=consent`):

| Scope | Service | Why Meetings uses it |
|---|---|---|
| `openid`, `email`, `profile` | Identity | Create/identify user account, display name & avatar |
| `https://www.googleapis.com/auth/gmail.readonly` | Gmail | Find related email threads for meetings and upcoming prep briefs |
| `https://www.googleapis.com/auth/calendar.readonly` | Calendar | Sync upcoming & recent events, attendees, and Meet/Zoom join links |
| `https://www.googleapis.com/auth/drive.readonly` | Drive | Import Google Meet "Notes by Gemini" & transcripts; search linked Drive files |
| `https://www.googleapis.com/auth/documents.readonly` | Docs | Export and read Google Docs meeting notes and linked specs |
| `https://www.googleapis.com/auth/spreadsheets.readonly` | Sheets | Read linked project trackers & spreadsheets |
| `https://www.googleapis.com/auth/presentations.readonly` | Slides | Read linked pitch/review decks |
| `https://www.googleapis.com/auth/contacts.readonly` | Contacts | Resolve canonical attendee names |
| `https://www.googleapis.com/auth/tasks.readonly` | Tasks | Pull open Google Tasks alongside meeting action items |
| *(Optional)* `chat.spaces.readonly`, `chat.messages.readonly` | Google Chat | Set `GOOGLE_INCLUDE_WORKSPACE_CHAT=1` for Workspace orgs |
| *(Optional)* `gmail.compose` | Gmail Drafts | Set `GOOGLE_ALLOW_GMAIL_DRAFTS=1` to allow creating reply drafts |

4. **Create OAuth 2.0 Client ID** (*Credentials → Create Credentials → OAuth client ID → Web application*):
   - **Authorized JavaScript origins**:
     - `http://localhost:8080` (local dev)
     - `https://<your-cloud-run-url>` (production)
   - **Authorized redirect URIs**:
     - `http://localhost:8080/auth/google/callback`
     - `https://<your-cloud-run-url>/auth/google/callback`
   - Copy **Client ID** → `GOOGLE_CLIENT_ID` and **Client Secret** → `GOOGLE_CLIENT_SECRET`.

---

## 3. AI Credentials: BYOK, Claude Tokens & Platform Fallback

Authenticated users configure their AI provider under **Connections & AI** in the dashboard:

1. **Claude Token (Pro / Max / Team)** — provider `claude_token`:
   - Users run `claude setup-token` locally and paste the `sk-ant-oat01-...` token.
   - Stored Fernet-encrypted in Neon DB (`ai_credentials`).
   - Executed in an isolated per-request temporary directory with `CLAUDE_CODE_OAUTH_TOKEN` injected per-call (`--tools "" --no-session-persistence`), so tenants never share state.
2. **Anthropic API Key** (`sk-ant-...`) — direct Messages API.
3. **OpenAI API Key** (`sk-...`) — direct Chat Completions API with strict JSON schema.
4. **OpenRouter API Key** (`sk-or-...`) — routes to Claude, GPT, Gemini, Llama via OpenRouter.
5. **Google Gemini API Key** (`AIza...` or the newer `AQ....` from aistudio.google.com/api-keys) — direct Gemini Generative Language API.

### Platform / Team Fallback Key (Operator-supplied)
If you want users to get AI immediately without entering their own key, set any of these environment variables (or Secret Manager secrets on Cloud Run):
- `PLATFORM_CLAUDE_OAUTH_TOKEN` (a Claude Pro/Max/Team token)
- `PLATFORM_ANTHROPIC_API_KEY`
- `PLATFORM_OPENAI_API_KEY`
- `PLATFORM_OPENROUTER_API_KEY`
- `PLATFORM_GEMINI_API_KEY`

Resolution order per user:
1. User's own saved keys in their preferred `llm_order`
2. Operator's platform fallback key (if the user has **Use Platform AI fallback** enabled, on by default)

---

## 4. Running Locally

```bash
cp deploy/saas.env.example deploy/saas.env
# Edit deploy/saas.env with your Neon DATABASE_URL, SESSION_SECRET, SAAS_ENCRYPTION_KEY, and Google OAuth keys
```

### Option A: Local Python (uv)
```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
set -a && source deploy/saas.env && set +a
PYTHONPATH=src .venv/bin/uvicorn saas.app:app --reload --port 8080
```

### Option B: Docker Compose
```bash
docker compose up --build
```

Open `http://localhost:8080`. With `ALLOW_DEV_LOGIN=true` you can test immediately with a local test account even before pasting Google OAuth credentials.

---

## 5. Deploying to Google Cloud Run

```bash
chmod +x deploy/cloudrun/deploy-saas.sh
./deploy/cloudrun/deploy-saas.sh
```

After the first deploy:
1. Copy the printed Cloud Run URL (`https://meetings-saas-xxxx.a.run.app`).
2. Update `APP_BASE_URL` in `deploy/saas.env` to that URL and set `ALLOW_DEV_LOGIN=false`.
3. Add `https://meetings-saas-xxxx.a.run.app/auth/google/callback` to your Google OAuth Client's **Authorized redirect URIs**.
4. Re-run `./deploy/cloudrun/deploy-saas.sh`.

## Background sync (meetings arrive on their own)

The desktop app checks for new meetings every 5 minutes. The cloud app does the same in three ways:

1. **While the dashboard is open**, it syncs quietly every 10 minutes and when you come back to the tab.
2. **Cloud Scheduler → `/internal/cron/sync`** (Cloud Run): syncs every user with Google connected whose last sync is
   older than `SYNC_INTERVAL_MINUTES` (default 10), even when nobody has the page open.
   ```bash
   CRON_SECRET=$(openssl rand -hex 24)
   printf %s "$CRON_SECRET" | gcloud secrets create meetings-saas-cron-secret --data-file=-
   gcloud run services update meetings-saas --region "$REGION" \
     --update-secrets=CRON_SECRET=meetings-saas-cron-secret:latest
   gcloud scheduler jobs create http meetings-saas-sync --location "$REGION" \
     --schedule="*/10 * * * *" --http-method=POST --attempt-deadline=900s \
     --uri="$APP_BASE_URL/internal/cron/sync" --headers="X-Cron-Secret=$CRON_SECRET"
   ```
   Without `CRON_SECRET` the endpoint answers 404.
3. **Always-on hosts** (docker-compose, a VM): set `AUTO_SYNC_MINUTES=10` instead of a scheduler.

Each sync: Calendar (every page; 60 days back on the first run), Google Meet notes and transcripts from Drive (every
page, shortcuts and shared drives; 120 days back on the first run, then docs changed in the last 21 days; unchanged
docs are skipped), each note's start time from its Drive name and its calendar event (attendees, end time), AI
summaries for up to 4 meetings per run (newest first, so a backlog drains), then email, files and attachments for
recent meetings.

**Zero-Trust:** background sync unlocks a user's vault key from their Drive appDataFolder (fetch only, never created)
so data stays encrypted. Strict Zero-Trust accounts (passphrase key held only in the browser) are not synced in the
background: they sync while the dashboard is open.

<div align="center">

<img src="src/saas/ui/brand/icon-1024.png" width="92" alt="Meetings Cloud logo">

# Meetings Cloud

### Every meeting, remembered — with Zero-Trust, Zero-Knowledge encryption.

A self-hostable, multi-tenant **Meetings SaaS** running on **Docker / Google Cloud Run** and **Neon PostgreSQL**.  
Syncs Google Calendar, Meet *"Notes by Gemini"* from Drive, and Gmail context — powered by **your own AI key** (Claude Opus 5.5, OpenAI, OpenRouter, or Gemini), encrypted so **nothing on our servers is ever readable from our side**.

<p>
  <img src="https://img.shields.io/badge/Encryption-AES--256--GCM%20Zero--Trust-1f6b3d?style=flat-square" alt="Zero-Trust AES-256-GCM">
  <img src="https://img.shields.io/badge/Backend-Python%203.12%20%C2%B7%20FastAPI-3b6ea5?style=flat-square" alt="Python 3.12 FastAPI">
  <img src="https://img.shields.io/badge/Database-Neon%20PostgreSQL-00a86b?style=flat-square" alt="Neon PostgreSQL">
  <img src="https://img.shields.io/badge/Deploy-Docker%20%C2%B7%20Cloud%20Run-b4593c?style=flat-square" alt="Docker Cloud Run">
  <img src="https://img.shields.io/badge/AI-BYOK%20%C2%B7%20Claude%20Opus%205.5-6d597a?style=flat-square" alt="BYOK AI">
</p>

<p>
  <a href="#-a-closer-look">Screenshots</a> &nbsp;·&nbsp;
  <a href="#-zero-trust--zero-knowledge-security">Zero-Trust Security</a> &nbsp;·&nbsp;
  <a href="#-the-ideal-workflow">Ideal Workflow</a> &nbsp;·&nbsp;
  <a href="#-quick-start">Quick Start</a> &nbsp;·&nbsp;
  <a href="#-deploy-to-google-cloud-run">Cloud Run Deploy</a> &nbsp;·&nbsp;
  <a href="#-documentation">Docs</a>
</p>

<br>

<img src="docs/screenshots/home.png" alt="Meetings Cloud Home: daily brief, calendar, projects, and open actions" width="100%">

</div>

---

## ✨ Why Meetings Cloud?

Decisions, commitments, and follow-ups scatter across Google Docs, email threads, calendar invites, and chat. Most cloud note-takers force a bot into your calls, lock you into per-seat subscriptions, and store every transcript in plaintext they can read.

**Meetings Cloud takes the opposite approach:**

| | Typical Cloud Note-Takers | **Meetings Cloud** |
|---|---|---|
| **Bot joins your calls** | Usually | **Never** — reads Google Meet *"Notes by Gemini"* & uploaded transcripts |
| **Who can read your database** | Vendor + admins + DB host | **Only you** — Zero-Trust AES-256-GCM with client-side key custody |
| **AI lock-in** | Proprietary per-seat fee | **Bring Your Own Key** (Claude Token Pro/Max/Team, Anthropic, OpenAI, OpenRouter, Gemini) |
| **Google Workspace context** | Basic calendar only | **Calendar + Drive + Gmail + Docs/Sheets/Slides + Contacts + Tasks** |
| **Self-hostable & stateless** | Closed SaaS | **100% Dockerized** — runs on Cloud Run, Fly.io, or local Docker Compose |

---

## 📸 A Closer Look

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/screenshots/meeting.png" alt="Meeting page with summary, decisions, actions and side chat" width="100%">
      <br><b>📝 Meeting Pages &amp; Side Chat</b><br>
      Clean TL;DR summary, extracted decisions, action items with owners, related Gmail/Drive context, and cited Q&amp;A right beside the notes.
    </td>
    <td width="50%" valign="top">
      <img src="docs/screenshots/actions.png" alt="Unified Actions list grouped by workstream" width="100%">
      <br><b>✅ One Action List</b><br>
      Every open commitment from every meeting — yours first. Pin, reassign, filter, and check off across workstreams.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/screenshots/project.png" alt="Project portfolio view with status, risks and next steps" width="100%">
      <br><b>📁 Projects &amp; Portfolios</b><br>
      Meetings automatically cluster into living projects with status, next steps, risks, related emails/files, and project-scoped AI chat.
    </td>
    <td width="50%" valign="top">
      <img src="docs/screenshots/connect.png" alt="Connected meetings picker with instant suggestions" width="100%">
      <br><b>🔗 Connected Meetings &amp; Mind Map</b><br>
      Link related meetings with one click, explore semantic relationships in the interactive Mind Map, and carry context into Prep Briefs.
    </td>
  </tr>
</table>

---

## 🔒 Zero-Trust & Zero-Knowledge Security

> **Core Guarantee:** We never hold your encryption key and **nothing on our servers or database is ever readable from our side**.

Meetings Cloud implements **two layers of Zero-Knowledge protection**, culminating in **Strict Zero-Trust Mode**:

```mermaid
flowchart LR
  subgraph Browser["User Browser (Trusted Device)"]
    Pass["Vault Passphrase<br/>(never leaves device)"]
    KDF["WebCrypto PBKDF2-SHA256<br/>600,000 iterations"]
    DEK["256-bit DEK<br/>(tab sessionStorage only)"]
    Pass --> KDF -->|"Unwraps DEK locally"| DEK
  end

  subgraph CloudRun["Cloud Run Container (Stateless · Zero Key Storage)"]
    MW["Zero-Trust Middleware<br/>Verifies SHA-256 fingerprint<br/>423 Locked if absent"]
    AEAD["Per-Request AES-256-GCM<br/>96-bit random nonce<br/>AAD: user_id|table|field"]
    RAM["In-RAM Zero-Leak Search<br/>(<5ms, no plaintext FTS)"]
    MW --> AEAD --> RAM
  end

  subgraph Neon["Neon PostgreSQL (Zero Plaintext)"]
    DB[("meetings, actions, projects,<br/>calendar_events, digests,<br/>annotations, chats, ai_credentials<br/>Stored ONLY as zk:v1:...")]
  end

  DEK -->|"TLS 1.3 · X-Vault-Key header<br/>(discarded after request)"| MW
  AEAD <-->|"Ciphertext only"| DB
```

### Threat Model Proof

| Attack Scenario | Result in Meetings Cloud |
|---|---|
| **Full Neon PostgreSQL database dump** | Attacker gets only `zk:v1:...` AES-256-GCM ciphertexts across all tables. Zero plaintext titles, transcripts, emails, actions, or AI keys. |
| **Compromised operator / GCP Secret Manager** | Still **cannot decrypt** — the user's 256-bit DEK is never stored in Neon DB or Secret Manager. |
| **Stolen `meetings_session` cookie** | Every `/api/*` data endpoint returns **`423 Locked`** without the browser-unwrapped `X-Vault-Key`. |
| **Cross-user or cross-column ciphertext swap** | Authenticated with `AAD = "meetings-zk-v1|{user_id}|{table}|{field}"` — 1-bit tampering immediately raises `InvalidTag`. |
| **User closes tab or clicks *Lock Vault*** | Tab `sessionStorage` is wiped; server retains zero decryption capability. |

📖 Read the full cryptographic specification in **[docs/ZERO_KNOWLEDGE_VAULT.md](docs/ZERO_KNOWLEDGE_VAULT.md)** and verify the raw-SQL Neon proof in **[tests_saas/test_zero_knowledge_vault.py](tests_saas/test_zero_knowledge_vault.py)**.

---

## 🔄 The Ideal Workflow

From first sign-in to pre-meeting prep in under 2 minutes — zero bots, zero local CLI installs:

```mermaid
flowchart LR
  S1["1. Sign in with Google<br/>Read-only Workspace scopes<br/>+ Drive appDataFolder"] -->
  S2["2. Enable Zero-Trust<br/>Set browser passphrase<br/>(PBKDF2 600k + AES-256-GCM)"] -->
  S3["3. Connect Your AI<br/>Claude Opus 5.5 token,<br/>Anthropic, OpenAI, OpenRouter"] -->
  S4["4. Sync &amp; Capture<br/>Calendar, Meet Notes by Gemini,<br/>Gmail context, or upload .vtt/.md"] -->
  S5["5. Act &amp; Prepare<br/>Summaries, Decisions, Actions,<br/>Prep Briefs &amp; Cited Ask AI"]
```

1. **Sign in with Google** (`/login`): Authorizes read-only Calendar, Drive, Gmail, Docs/Sheets/Slides, Contacts, Tasks, and private `drive.appdata` key custody.
2. **Lock down with Zero-Trust** (`/setup#security`): Guided setup explains the zero-knowledge guarantee and lets you set a client-side passphrase right away.
3. **Bring Your Own AI** (`/setup#ai` or **Settings → AI Providers**): Pick from curated model dropdowns (defaulting Claude to **`claude-opus-5-5`**), test live with one click, and reorder fallback priority. Supports **Claude Pro / Max / Team setup-tokens** (`claude setup-token`) as well as direct API keys and optional operator fallback keys.
4. **Sync automatically**: Pulls upcoming & recent Calendar events, Google Meet *"Notes by Gemini"* docs from Drive, and related Gmail threads — or upload transcripts (`.vtt`, `.srt`, `.md`, `.txt`) from Zoom, Teams, Otter, or Fireflies.
5. **Work from one calm dashboard**: Day/Week/Month side calendar with true **Today** navigation, unified Actions, Projects, Timeline, Mind Map, Prep Briefs, and cited **Ask AI** Q&A.

---

## 🚀 Quick Start

### Option 1 — Docker Compose (Recommended)

```bash
git clone https://github.com/thabti/meetings-saas.git
cd meetings-saas
cp deploy/saas.env.example deploy/saas.env
# Edit deploy/saas.env with your Neon DATABASE_URL and Google OAuth credentials
docker compose up --build
```

Open **`http://localhost:8080`**.

### Option 2 — Local Python 3.12 (`uv`)

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp deploy/saas.env.example deploy/saas.env
PYTHONPATH=src .venv/bin/uvicorn saas.app:app --env-file deploy/saas.env --reload --port 8080
```

> With `ALLOW_DEV_LOGIN=true` in `deploy/saas.env`, you can test locally immediately with a dev account even before configuring Google OAuth credentials.

---

## ☁️ Deploy to Google Cloud Run

Meetings Cloud ships with a full **Cloud Build + Artifact Registry + GitHub Actions OIDC** pipeline targeting Europe (`europe-west3`, right next to Neon `eu-central-1`):

```bash
# Manual deploy via Cloud Build
gcloud builds submit --project=<YOUR_GCP_PROJECT> --region=europe-west3 --config=cloudbuild.yaml .

# Wire Google OAuth Client ID & Secret (and optional platform Claude token) into Secret Manager + Cloud Run
./deploy/cloudrun/set-google-oauth.sh "<GOOGLE_CLIENT_ID>" "<GOOGLE_CLIENT_SECRET>" "[OPTIONAL_CLAUDE_TOKEN]"
```

Every push to `main` automatically runs **ruff lint → unit tests → Cloud Build → Cloud Run deploy → live `/api/health` check** via [.github/workflows/deploy.yml](.github/workflows/deploy.yml).

---

## 🧪 Testing & Verification

```bash
# Fast unit tests (no DB or network required)
PYTHONPATH=src .venv/bin/pytest tests_saas/test_saas_unit.py -v

# Full suite including live Neon multi-tenant E2E + Zero-Trust raw-SQL ciphertext proof
set -a && . ./deploy/saas.env && set +a
PYTHONPATH=src .venv/bin/pytest tests_saas -v

# Lint
uvx ruff@0.8.4 check --select F,E9 src/saas tests_saas
```

---

## 📚 Documentation & Repository Map

| Path | Description |
|---|---|
| [docs/SAAS_SETUP.md](docs/SAAS_SETUP.md) | Complete Google Cloud Console OAuth scopes, Test Users, BYOK AI keys, and Cloud Run setup |
| [docs/ZERO_KNOWLEDGE_VAULT.md](docs/ZERO_KNOWLEDGE_VAULT.md) | Zero-Trust AES-256-GCM + WebCrypto PBKDF2-SHA256 architecture & threat model |
| [docs/ELECTRON_AND_GCP_SETUP.md](docs/ELECTRON_AND_GCP_SETUP.md) | Optional Mac menu-bar Sync Agent & local Whisper transcription setup |
| [src/saas/](src/saas/) | FastAPI multi-tenant backend, Neon DB repo, AES-256-GCM vault, Google Workspace REST client, AI engine, and vanilla JS UI |
| [tests_saas/](tests_saas/) | Unit tests, live Neon multi-tenant isolation tests, and Zero-Trust ciphertext proof tests |
| [Dockerfile](Dockerfile) · [cloudbuild.yaml](cloudbuild.yaml) | Self-contained Cloud Run image (Python 3.12 + FastAPI + Claude CLI) and CI/CD pipeline |

---

## 🤝 Contributing & License

Pull requests, security audits, and cryptographic reviews are warmly welcome! Please run `pytest tests_saas/test_saas_unit.py` and `ruff check --select F,E9 src/saas tests_saas` before opening a PR.

Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE.md) (see [COMMERCIAL.md](COMMERCIAL.md) for commercial licensing and [NOTICE](NOTICE) for third-party notices).

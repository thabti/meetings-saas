# Meetings Cloud

Multi-tenant **Meetings SaaS** running on **Google Cloud Run** (built via **Cloud Build** & **Artifact Registry**), backed by **Neon PostgreSQL**, authenticated with **Google OAuth 2.0 (elevated Workspace permissions)**, and powered by **BYOK AI credentials (Claude Pro/Max/Team setup-tokens, Anthropic, OpenAI, OpenRouter, Gemini) + optional platform fallback keys**.

## Architecture

```
Google OAuth (Gmail, Calendar, Drive, Docs, Sheets, Slides, Contacts, Tasks)
        │
        ▼
  Google Cloud Run (Docker: Python 3.12 + FastAPI + Uvicorn + Claude CLI)
        │
        ├──► Neon PostgreSQL (multi-tenant tables + tsvector FTS + Fernet-encrypted tokens/keys)
        ├──► Google Workspace REST APIs (Calendar sync, Drive "Notes by Gemini", Gmail/Drive context)
        └──► AI Engine (User BYOK / Claude OAuth Token → optional Platform fallback)
```

## Quick Start

- **Full setup & OAuth scope guide**: [docs/SAAS_SETUP.md](docs/SAAS_SETUP.md)
- **Deploy via Cloud Build**:
  ```bash
  gcloud builds submit --project=meetings-518214 --config=cloudbuild.yaml .
  ```
- **Run locally with Docker**:
  ```bash
  cp deploy/saas.env.example deploy/saas.env
  docker compose up --build
  ```
- **Run tests**:
  ```bash
  PYTHONPATH=src .venv/bin/pytest tests_saas -v
  ```

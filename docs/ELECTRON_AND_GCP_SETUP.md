# Meetings Cloud — Electron macOS Tray App & GCP OAuth Setup Guide

This guide walks through setting up **Google Cloud (GCP) OAuth credentials** for your Meetings Cloud SaaS deployment and installing/configuring the **Electron macOS Menu-Bar Tray App** with privacy-first local recording, smart meeting auto-detection, and on-device Whisper transcription.

---

## Part 1: Google Cloud (GCP) OAuth 2.0 Setup

One GCP OAuth Client powers **both** the web dashboard (`/login`) and the Electron tray app's one-click **"Sign in with Google"** flow (no separate desktop OAuth client is required).

### 1. Create or select a GCP project
1. Open [Google Cloud Console](https://console.cloud.google.com/projectcreate) and create a project (e.g., `meetings-cloud`).
2. Enable the Google Workspace APIs (one-click link):
   - **Gmail API** (`gmail.googleapis.com`)
   - **Google Calendar API** (`calendar-json.googleapis.com`)
   - **Google Drive API** (`drive.googleapis.com`)
   - **Google Docs API** (`docs.googleapis.com`)
   - **Google Sheets API** (`sheets.googleapis.com`)
   - **Google Slides API** (`slides.googleapis.com`)
   - **People API** (`people.googleapis.com`)
   - **Google Tasks API** (`tasks.googleapis.com`)

   Or enable them via `gcloud`:
   ```bash
   gcloud services enable \
     gmail.googleapis.com \
     calendar-json.googleapis.com \
     drive.googleapis.com \
     docs.googleapis.com \
     sheets.googleapis.com \
     slides.googleapis.com \
     people.googleapis.com \
     tasks.googleapis.com
   ```

### 2. Configure the OAuth Consent Screen
1. Go to **APIs & Services → OAuth consent screen**.
2. Choose **Internal** (recommended if everyone is in your Google Workspace org — requires zero Google app verification) or **External** (add yourself and your testers under **Test users**).
3. Add these read-only scopes:
   - `openid`, `email`, `profile`
   - `https://www.googleapis.com/auth/gmail.readonly`
   - `https://www.googleapis.com/auth/calendar.readonly`
   - `https://www.googleapis.com/auth/drive.readonly`
   - `https://www.googleapis.com/auth/documents.readonly`
   - `https://www.googleapis.com/auth/spreadsheets.readonly`
   - `https://www.googleapis.com/auth/presentations.readonly`
   - `https://www.googleapis.com/auth/contacts.readonly`
   - `https://www.googleapis.com/auth/tasks.readonly`

### 3. Create the OAuth 2.0 Web Client
1. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**.
2. Application type: **Web application**.
3. **Authorized redirect URIs**:
   - Production (Cloud Run): `https://<your-cloud-run-domain>/auth/google/callback`
   - Local development: `http://localhost:8080/auth/google/callback`
4. Copy the generated **Client ID** and **Client Secret**.

### 4. Set Cloud Run Environment Variables / Secrets
Configure these on your Cloud Run service (using Secret Manager for secrets):

| Variable | Description |
|---|---|
| `DATABASE_URL` | Neon PostgreSQL connection string (`postgresql://...?sslmode=require`) |
| `APP_BASE_URL` | Public HTTPS URL of your Cloud Run service (e.g., `https://meetings.yourdomain.com`) |
| `GOOGLE_CLIENT_ID` | OAuth 2.0 Client ID from step 3 |
| `GOOGLE_CLIENT_SECRET` | OAuth 2.0 Client Secret from step 3 |
| `SESSION_SECRET` | Random 32+ byte secret (`openssl rand -hex 32`) |
| `ENCRYPTION_KEY` | Random 32+ byte key for Fernet AES encryption of OAuth tokens & BYOK AI keys |
| `COOKIE_SECURE` | `true` in production HTTPS |

---

## Part 2: Electron macOS Menu-Bar Tray App Setup

The tray app lives in `desktop/meetings-tray/` and brings **Anarlog-inspired privacy-first local recording** directly into your Mac's top menu bar.

### 1. Install `whisper-cpp` for Apple Silicon Metal Transcription (one-time)
```bash
brew install whisper-cpp
```
> On M1/M2/M3/M4 Macs, `whisper.cpp` automatically uses the **Apple Silicon Metal GPU**, transcribing a 30-minute meeting in ~20–45 seconds completely offline.

### 2. Run the Tray App
```bash
cd desktop/meetings-tray
npm install
npm start
```
To build a distributable macOS `.dmg` installer:
```bash
npm run build:mac
```

### 3. Grant macOS Permissions (one-time)
When you start your first local recording, macOS will ask for two permissions:
1. **Microphone** (*System Settings → Privacy & Security → Microphone*) — captures your voice.
2. **Screen & System Audio Recording** (*System Settings → Privacy & Security → Screen & System Audio Recording*) — enables macOS ScreenCaptureKit bot-free loopback capture of other participants' voices (no virtual audio driver like BlackHole needed, and video frames are discarded immediately).

### 4. Download a Local Whisper Model
1. Click the **Meetings Sync** icon in your Mac's top menu bar.
2. Open the **Local Models** tab.
3. Click **Download** on **Whisper Base (English — 59 MB, Recommended)** (or **Large v3 Turbo — 574 MB** for 99 languages).
4. Once downloaded, it automatically activates with `✓ Active`.

### 5. One-Click Sign in with Google
1. Open the **Sources** tab in the tray popover.
2. Enter your **Meetings Cloud URL** (e.g., `https://meetings.yourdomain.com`).
3. Click **Sign in with Google**.
4. Your browser opens, authenticates with Google, mints a scoped `mtg_...` device token, and redirects back to `127.0.0.1` automatically — no manual token copy-pasting.
5. Immediately after login, Meetings Sync begins syncing:
   - **Anarlog** (`~/Library/Application Support/Anarlog/anarlog.db`)
   - **Granola** (`~/Library/Application Support/Granola/cache-v3.json`)
   - **Drop Folder** (`~/Meetings/Drop`) + any custom folders you add via **+ Add Folder**
   - **Google Calendar & Drive Meet Notes** via Meetings Cloud

---

## Part 3: Privacy Architecture

- **Bot-free**: No external bot ever joins your Zoom, Google Meet, Microsoft Teams, or FaceTime call.
- **Audio stays on your Mac**: System audio + mic are mixed locally to 16 kHz mono WAV and transcribed 100% offline by `whisper.cpp`.
- **Auto-delete raw audio**: Enabled by default — the `.wav` file is deleted immediately after local transcription finishes. Only the text transcript is sent over HTTPS to your encrypted Meetings Cloud account for AI summarization, action extraction, and Mind Map semantic linking.

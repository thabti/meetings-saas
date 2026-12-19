# Meetings Sync — macOS Menu-Bar Tray App (Electron)

Lightweight macOS menu-bar companion for **Meetings Cloud** that runs quietly in your Mac's top menu bar, watches multiple local meeting sources, and automatically pushes new transcripts/notes to your account.

## Supported Sources
- **Anarlog** (`~/Library/Application Support/Anarlog/anarlog.db`)
- **Granola** (`~/Library/Application Support/Granola/cache-v3.json`)
- **Custom Drop Folders** (add any folder via Finder — Zoom, Teams, Otter, Fireflies, Whisper `.vtt`, `.srt`, `.md`, `.txt`)

## Quick Start
```bash
cd desktop/meetings-tray
npm install
npm start
```

1. In Meetings Cloud, go to **Settings → Sync Agent** and click **Generate token**.
2. Paste your **Meetings Cloud URL** and **Personal Sync Token (`mtg_...`)** into the tray window and click **Save**.
3. Toggle **Launch at Mac login** and add any extra folders you want watched.

## Build a macOS `.dmg`
```bash
npm run build:mac
```

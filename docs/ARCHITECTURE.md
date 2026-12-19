# Architecture

How Meetings is put together, for anyone changing it. Rules for contributors (and AI agents) are in
[CLAUDE.md](../CLAUDE.md); features are described in the [guide](GUIDE.md).

## The repository

```
install.sh  install.ps1     one-line installers (their URLs are published, so they stay at the top)
src/meetings/               the app: one Python package, standard library only
  __main__.py               the single entry point: python src/meetings <command | job.py> [args]
  VERSION                   the release this code is
  core/  store/  sources/  google/  ai/  ask/  web/  system/      the code, by layer (below)
  ui/                       the pages (app.html, setup.html, install.html), the service worker, fonts, logos, icons
docs/                       the guide, this file, screenshots, config.example.json, a Claude Code skill
deploy/                     optional: Dockerfile and Cloud Run scripts for a hosted copy
tests/                      unit tests (no network, no AI)
tools/                      e2e.py (drives an installed copy), bench.py (payload and endpoint timings)
```

## The shape of it

```
 notes come in                  the AI works on them               you use them
 ─────────────                  ────────────────────               ────────────
 sources/anarlog      ─┐                                            web/server ──> ui/app.html (dashboard)
 sources/google_meet   ├─> notes folder ──> ai/ (enrich, actions,   web/mcp_server (AI apps)
 sources/drop_folder   │   (Markdown +       rollup, projects,      ask/search, ask/chat
 sources/demo         ─┘   Digests/ JSON)    prep, decisions…)
                           google/ (read-only Gmail, Drive, Calendar, Chat) gives the AI its context
                           core/taskq (the work queue) decides what runs when, within the AI budget
```

Everything is files: notes are Markdown, every AI result is a new JSON file, every change you make (ticking an
action, connecting meetings, renaming a project) is a new line in a log under `Digests/state/`. Nothing is ever
overwritten, so the newest file or the last line wins, and a backup is simply a copy of the folder.

## The package, by layer

| Layer | What it holds | Uses |
|---|---|---|
| `core/` | `paths` (where things live per OS), `config`, `compat` (locks, process trees, opening files and apps, notifications), `scripts` (job names → modules), `jobs` (Claude CLI calls with tools, result files, locks, batches), `llm` (text-only AI: Claude → Gemini → Codex), `failures` (back-off, usage limits, plain-language errors), `taskq` (the work queue), `usage`, `digest` (note parsing, Markdown → HTML), `people` | the standard library only |
| `store/` | Append-only stores in `Digests/state/`: annotations, briefs, categories, overrides, your projects, meeting–project choices, connected meetings; `backup` (verified archives, find and restore) | `core` |
| `sources/` | Where notes come from: `anarlog` (local recordings, macOS), `google_calendar` (Google Calendar events: gwscli or Claude's connector), `google_meet` ("Notes by Gemini" from Drive), `transcripts`, `drop_folder` (exports from any tool), `demo` | `core`, `google` |
| `google/` | Read-only Google access: `workspace` (gwscli calls, routing to Claude's connectors, health, sign-in), `gws_mcp` (gwscli as an MCP server for Claude jobs), `gather` (plan → fetch → judge without Claude), `mail_view`, `mail_reply` (drafts only), `chat_spaces` | `core` |
| `ai/` | One module per AI job: `enrich`, `attachments`, `extract_actions`, `dedupe_actions`, `refresh_actions`, `merge_notes`, `jira`, `research`, `stack_links`, `rollup`, `projects`, `project_context`, `portfolio`, `prep`, `decisions` | `core`, `store`, `google` |
| `ask/` | `search` (SQLite FTS5, in memory) and `chat` (answers with cited sources) | `core`, `web.server` |
| `web/` | `server` (HTTP API, payload build and cache, the queue runner), `setup_api` (the /setup page), `mcp_server` (MCP over HTTP and stdio), `cli_login` (sign in to Claude Code / Codex from the page) | everything above |
| `system/` | `service` (launchd, systemd, Task Scheduler), `cli` (the `meetings` command), `uninstaller`, and the `uninstall.sh` / `uninstall.ps1` scripts | `core`, `store` |

Our modules import each other by package path and keep their short names in code:
`from meetings.core import jobs` then `jobs.write_new_json(...)`. A few imports happen inside functions to avoid
cycles (for example `ask/` and `ai/` modules import `web.server` lazily for the dashboard's data).

## One entry point

Everything starts the same way: `python -X utf8 -I <app>/meetings <argument>` (Python runs the package's
`__main__.py`). An argument ending in `.py` runs that job; anything else is a `meetings` command.

| Who | Runs |
|---|---|
| The `meetings` command (installed in `~/.local/bin` or `%LOCALAPPDATA%\Meetings\bin`) | `meetings status`, `meetings restore`, `meetings enrich.py --missing`, … |
| The background service | `meetings server.py` (the dashboard), `meetings anarlog.py` (sync, every 5 min), `meetings taskq.py enqueue …` (prep) |
| The work queue, the dashboard, follow-up chains | `scripts.cmd("enrich.py", "--missing")` → `[python, -X, utf8, -I, <app>/meetings, enrich.py, --missing]` |
| AI apps (MCP) | `meetings mcp_server.py` (stdio), or `http://localhost:8765/mcp` |
| The installers | `meetings service.py install`, `meetings backup.py --now` (before an upgrade) |

Job names are stable file names (`enrich.py`, `prep.py`…), listed in `src/meetings/core/scripts.py`. They are what the
queue saves and what background services contain, so moving or renaming a module only changes its line there;
earlier names stay as `ALIASES` (`export.py` → `anarlog.py`).

## How work runs

- **The dashboard** builds one payload from the notes folder and caches it until a file changes; the page polls
  `/api/version` and reloads data when it changes. Long fields load on demand from `/api/detail`.
- **The work queue** (`core/taskq.py`, run inside the dashboard) holds jobs with a priority (P0 now … P3 weekly
  background), merges duplicates, debounces roll-ups and stops at the daily AI budget. Anything that wants a job run
  enqueues it; only the queue runner starts processes.
- **The background service** keeps three jobs: the dashboard (always on), `sync` (`anarlog.py` every 5 minutes:
  Anarlog, Google Meet notes, pre-meeting context) and `prep` (queues prep briefs every 30 minutes). On Windows the
  task runs `meetings service.py run <job>`, which ties the job's process tree to the task.
- **AI calls** go through `core/jobs.claude_json` (Claude Code with MCP tools, for jobs that need Gmail, Drive, Jira
  or the web) or `core/llm.run_json` (text only, the first of Gemini, Codex and Claude that works). A usage limit
  pauses that provider until the reset time it reports.
- **Upgrades** install a new version folder next to the old one, back up first with the installed version, switch the
  `app` link, and restart the dashboard (it stops through the local `/api/shutdown`, so the new code takes the port).
  `meetings upgrade` always downloads the newest installer.

## Tests and checks

- `tests/`: unit tests for the pure parts, no network and no AI: `python3 -X utf8 -I -m unittest discover -s tests`.
- `tools/e2e.py`: drives an installed, running copy over HTTP like the page does (setup, demo, connected meetings,
  finishing setup; or the running version after an upgrade). CI runs it on macOS, Linux and Windows.
- `tools/bench.py`: payload build time and size, search, MCP and endpoint timings.

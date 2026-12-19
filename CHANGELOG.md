# Changelog

## Unreleased (2026-12-19)

- **Ad hoc meetings (not on the calendar) appear properly:** recordings and exports (Mac tray recorder, Anarlog,
  Granola, folders, the CLI) now carry their real start and end time and your local date. A recording made at 01:00
  used to land on the previous (UTC) day. Each one is linked to the calendar event at that time (within 45 min; title
  match for date-only exports), taking its attendees, end time and title, or kept as its own **Ad hoc** meeting when
  there is none. Meetings with a generic title ("Meeting started", "Recorded Meeting", "Recording…") get a short
  title from the AI summary. A title the AI or you gave is never replaced by a generic one on re-sync. The tray log
  says whether a recording was linked or kept as ad hoc.

- **Model fallback order per provider:** each AI provider now has an ordered list of up to 5 models (Main, then
  Fallback 1, 2…), reordered with ↑ / ↓, removed with ✕ and added from the models your key can use. If a model fails
  or hits a limit, the next one is tried before moving to the next provider. A refused key skips that provider's other
  models. **Test connection** checks each model and shows which work, and the order can be saved without pasting the
  key again.

- **New Google AI Studio keys accepted:** Gemini now takes the newer `AQ.…` keys from aistudio.google.com/api-keys as
  well as `AIza…` keys. Keys are sent in the `x-goog-api-key` header (Google's documented way) instead of the URL, and
  Google's `ACCESS_TOKEN_TYPE_UNSUPPORTED` refusal now says what to do.

- **Model lists come from your key:** the Model dropdown (Settings → AI and the setup wizard) now asks the provider
  which models your key can use (OpenAI, Anthropic / Claude token, Gemini, OpenRouter) when you open a provider or
  paste a key, newest first, with embedding, speech, image and dated-snapshot models left out
  (`POST /api/ai/models`, cached 15 min per key). A saved model your key no longer offers is marked "not available to
  this key". The built-in list is only a fallback when there is no key or the provider can't be reached.

- **Meetings arrive on their own, like the desktop app:** before, the cloud app only synced when you clicked Refresh.
  Now it syncs every 10 min while the dashboard is open (and when you return to the tab), and server-side for every
  user through Cloud Scheduler (`POST /internal/cron/sync`, `CRON_SECRET`) or an in-process loop
  (`AUTO_SYNC_MINUTES`). Background sync unlocks the user's vault key from Drive (fetch only), so data stays
  encrypted; strict Zero-Trust accounts sync only while their dashboard is open. A Refresh during a running sync no
  longer starts a second one.
- **Finds every Meet note, not just the latest 25:** Drive is paged through like the desktop app (100 per page;
  shortcuts and shared drives included). The first sync looks back 120 days, later ones 21 days, and docs unchanged
  since the last import are skipped instead of downloaded again.
- **Right date, time and people for each note:** the start time comes from the doc name
  (`2026/12/04 16:47 GMT+04:00`), not the file's creation time. The duration comes from "Transcription ended after",
  and each note is linked to its calendar event (attendees, end time, the real title instead of "Meeting started…").
  Calendar is paged too (it stopped at 60 events before).
- **Summaries for the whole backlog:** each sync summarises up to 4 meetings without one, newest first. Before, only
  the first 3 found by a sync were ever summarised.
- **Times in your time zone:** meetings and calendar events showed UTC times (a 10:58 Dubai meeting read 06:58, late
  meetings could land on the next day). They now use your time zone (Settings, or the browser's, saved
  automatically). All-day events show as all-day instead of at 00:00.

- **Email, files & attachments for every meeting (new):** the "Email & Files" tab now fills in. Gmail is searched by
  the meeting's distinctive title words and its attendees, from 3 weeks before to 1 week after the meeting. Each thread
  is read in full, Drive files are matched (by search and by links in those emails), and email attachments are
  downloaded and read: PDF, Word, PowerPoint, Excel, CSV and text. One AI call then says why each email/file matters,
  drops unrelated mail, says what each attachment is (kind, relevance, summary, key figures), what's new, and who is
  still waiting on whom. Without an AI key, the raw results still show. This runs automatically for meetings from the
  last 3 days after each sync (up to 3 per sync), or on demand with **Find email & files now** / **Re-check**.
- **Email reader:** clicking an email opens the whole thread in the side panel, live from Gmail (read-only), with
  attachments and linked Drive files.
- **Attachment viewer:** PDFs open in the browser's own PDF reader. Word, PowerPoint and Excel files show as readable
  pages (slide by slide), and images inline. Files stream from Gmail on demand and are never stored
  (`/att/…`, `/attview/…`).
- Fixed: related email and Drive results were saved as `email_context` but read as `google_context`, so they never
  showed. New dependency: `pypdf`.

- **Calendar matches the local app again:** the side calendar (Day / Week, week strip, hour timeline, now line, day and
  week briefs) is copied back from the original `meetings` app, our gold standard. The SaaS-only Month view and the
  "Calendar Overhaul" styles are removed. This also fixes an unclosed `.lane` element in the Day timeline. A saved
  Month view falls back to Day.
- **Dates in one unambiguous format:** absolute times now read `2026/12/17 10:58`, in your own time zone. This applies to meeting
  and event headers (`Thu 2026/12/17 10:58–11:30`), email/Markdown exports, quick-open results, custom
  action "Created" tooltips, the Usage table, and any "… ago" older than a day.
- **Projects screen fixed:** cards showed an `undefined` status chip and an empty stage. Projects now send a real
  status (manual override → AI → `unknown`; the DB default `active` is no longer shown), a stage (manual → AI →
  `discovery`, as in the local app) and a lead. The On track / At risk / Blocked filters count correctly again.

## 1.2.13 (2026-12-16)

- **Google Workspace CLI setup made easier:** Setup now links to Google's 1-click Personal Mode OAuth setup (creating
  the project, Workspace & MCP APIs, and Desktop client in one step) and documents sharing an Internal org
  `client_secret_*.json` (or passing `MEETINGS_GWSCLI_CLIENT_FILE` to `install.sh` / `install.ps1`).
- **Sidebar & layout polish + version badge:** Shows the current app version (`v1.2.13`) in the sidebar footer; fixes
  collapsed left/right rail overflow, Needs attention badge placement, clickable collapsed Update card, sticky
  header/tab clipping, `<=820px` responsive sidebar, `.dinbox` mobile stacking, Quick View z-index collisions,
  consistent `Geist` typography on Home, and WCAG AA contrast.
- **Meeting, Home & Setup UX:** Keeps overdue and undated open decisions, dependencies, and actions visible on Home
  (`Today` / `This week`); surfaces Open actions on the default meeting Notes tab and promotes **Follow up** to the
  header; defaults upcoming events without Prep to Agenda; adds inline **Dismiss** for Needs attention items; gates
  Setup completion on setting your name (`me`), collapses storage/backup paths, and shows per-service Google connector
  chips.
- **Performance, queue & upgrade reliability:** Adds `(mtime_ns, size)` parse caches for notes, transcripts, and newest
  digest JSON (43× faster `all_notes()`, 35% faster `_build_data()`); fixes P0 rate-limit loops, manual Refresh P2
  debounce, `limit_reset()` relative times, locked `updates.start()`, and Service Worker cache-busting after upgrades.

## 1.2.12 (2026-12-16)

- **Jira & Confluence stays quiet when not configured:** without `"atlassian": {"cloud_id": ...}` in `config.json`,
  automatic syncs now skip Jira & Confluence instead of failing per meeting and flooding Needs attention (and clear
  any earlier `cloud_id` entries from Needs attention on the next sync).

## 1.2.11 (2026-12-16)

- **Reset (Settings → Backup → Danger zone, or `meetings reset`):** delete all meeting data and start empty: notes,
  summaries, actions, projects, AI results, chat, attachments and the work queue. It shows what will go, asks you to
  type DELETE, and always makes a fresh verified backup first (nothing is deleted if that fails), so Restore brings
  everything back. Settings, API keys, backups and logs are kept. Refused while jobs are running.
- **Google Drive / Calendar through Claude, more reliable:** claude.ai connectors connect in the background, so a
  run could start before Drive was ready ("no tool for it has been surfaced in this session"). Runs now wait for the
  connectors to start, keep Claude Code's tool search on, retry once when a tool is still missing, and say plainly
  what happened instead of showing Claude's cut-off reply. Portfolio sync and transcript reads use the same path.
- **Google Workspace CLI installed for you:** the installers fetch Google's `gwscli` from dl.google.com when it is
  missing (Drive, Calendar and Gmail straight from Google, no AI needed); sign in on the setup page. Skip it with
  `MEETINGS_NO_GWSCLI=1`; if the download fails the install carries on and Claude's connectors are used.

## 1.2.10 (2026-12-16)

- **"meetings: command not found" after installing:** on macOS and Linux the installer now adds `~/.local/bin` to
  PATH in your shell's startup file (one marked line appended to `.zshrc`, `.bashrc`/`.bash_profile`, fish
  `conf.d/meetings.fish` or `.profile`; skipped if it is already there, or with `MEETINGS_NO_MODIFY_PATH=1`). On
  Windows the installing PowerShell window gets the new PATH too, so `meetings` works right away.
- **A hint when it still isn't found:** the install summary says to open a new terminal (or how to fix this one, or
  the command's full path) and to check with `meetings version`.

## 1.2.9 (2026-12-16)

- **No empty box in the sidebar:** the update card showed as an empty box when there was no update.

## 1.2.8 (2026-12-16)

- **Update from the app:** when a new version is out, a small card in the sidebar says so, with Update and What's
  new. Update installs it (about a minute; notes and settings are kept) and the page reloads by itself. The app asks
  GitHub at most every 6 hours; × hides the card until the next version. Turn it off with `"update_check": false` in
  config.json. `meetings upgrade` now also moves a release install to the newest release.
- **Project header fixed:** the "Gathering…" and "Suggested Chat spaces" line moved under the header, with the first
  two spaces and "and N more" (the full list on hover). It used to squeeze the name and status into a narrow column.
- **Meeting header:** the Join button and ⋯ are the same height; "Started 3 min ago" matches the rest of the line.

## 1.2.7 (2026-12-15)

- **Simpler meeting header:** one quiet line under the title: date and time · status · project · people. Changing the
  project, connecting related meetings, the location and the other tools are in the ⋯ menu. The project name opens
  the project.
- **Simpler project header:** name, then status · stage · category · lead. Rename, Edit, Pin and the rest are in ⋯;
  when Email, Drive and Chat were last checked shows on the Refresh project button.
- **Meetings opens on today:** Meetings in the sidebar (and Today, or T) goes to the meeting on now, else today's
  latest, else today's next one.
- **Steady meeting strip:** the row of the day's meetings keeps its place when the page refreshes, and scrolls only
  when the meeting you pick is out of view (it used to slide back from the start on every refresh).

## 1.2.6 (2026-12-15)

- **Meetings no longer mixed up:** an upcoming meeting's "Last time", "Open from last time" and project came from
  earlier meetings that shared only common title words. "Automation on App and Web/Checkout" picked up an E-Health
  meeting because both titles say "App" and "Web". Words found in more than 5% of meeting titles now count much
  less, both on the page and in the prep brief.

## 1.2.5 (2026-12-15)

- **Today's meetings first:** the Google Calendar fetch saves today on its own before the rest of the fortnight, so
  the open dashboard shows today's meetings minutes sooner (it reloads by itself when a fetch lands).
- **Right away:** the dashboard queues a calendar fetch when it starts, instead of waiting for the 5-minute sync.

## 1.2.4 (2026-12-15)

- **Says why Google Calendar or Meet notes are missing:** without the Workspace CLI both go through Claude's Google
  connectors. When Claude Code can't use them (not connected at claude.ai, needs signing in again, or Claude Code
  signed in with another account), the jobs used to come back with an empty calendar and "found 0". They now check
  the connector first and show what to do under Needs attention and in the Syncing panel.
- **Refresh while the calendar is still fetching** says so (through Claude the first fetch takes a few minutes)
  instead of a silent tick.

## 1.2.3 (2026-12-15)

- **Google Meet imports no longer fail with "extraction incomplete":** when an AI answered with every field empty
  (it happens, for example with Gemini near its quota), the import failed and waited for a retry. An empty answer now
  counts as that AI failing, and the next one (Claude, Codex…) does the extraction. Checked on a real "Notes by
  Gemini" document in Google's new format (Quick notes, Full notes and Transcript tabs) with Claude, Codex, and the
  text fetched both through the Workspace CLI and through Claude.

## 1.2.2 (2026-12-15)

Your Google Calendar on the dashboard, and Windows checked end to end.

- **Google Calendar:** Today, Upcoming and meeting prep now show your Google Calendar, not only the calendars switched
  on inside Anarlog (and on Windows and Linux, where there was no calendar at all). Read-only, through the Workspace
  CLI when it's set up (every 30 minutes, no AI) or Claude's Google Calendar connector (one Claude call an hour).
  A meeting in both calendars shows once. Google refuses a whole request when one event in it is restricted by your
  organisation's DLP policy, so days are fetched one by one and a refused window is split down to half an hour: only
  the restricted meetings themselves are missing.
- **Installer:** two runs in the same second no longer stop with "already exists; run again in a second".
- **Google Meet notes through Claude:** without the Workspace CLI, the search asked Claude for every doc's content
  snippet too and could come back empty; it now asks for titles only, newest first.
- **One week back:** the calendar syncs a week back and a week ahead, Google Meet notes a week back.

- **Claude Code and Codex installed with npm** (`claude.cmd`, `codex.cmd`) now start directly (node + their script),
  never through cmd.exe, which mangled arguments with quotes, `&`, `|`, `<`, `>`, `%` (the JSON schema of every AI
  call) and capped the line at 8,191 characters. Applies to every outside tool the app starts.
- **Gemini:** a prompt too long for the Windows command line (Gemini takes it as an argument) now moves on to the
  next AI with a clear message instead of failing.
- **Time zone:** the setup page shows the real zone name (Asia/Riyadh, not "Arab Standard Time"), and zone names
  are no longer refused on Windows, which has no zone database without an extra package.
- **Prompts arrive exactly:** prompts go to the AI tools as UTF-8 bytes (a Windows text pipe turned every line break
  into `\r\n`; the new end-to-end check caught it).
- **Notes from other recorders on Windows:** the folder scan found only Zoom/Teams files named after the app; every file
  it had to open was dropped (Windows reports no file identity in a folder listing, so the "same file" check failed).
- **Attachments:** file names drop what Windows forbids (`< > : " | ? *`, trailing dots, CON/NUL…).
- **CI:** on macOS, Linux and Windows, a stand-in Claude installed the way npm does it receives a schema and prompt
  full of special characters, longer than cmd.exe allows, byte for byte, and runs a real job on a demo meeting.

## 1.2.1 (2026-12-15)

- **Setup puts Claude first:** the AI step comes right after your name, Claude Code is first and recommended, its
  install steps are open until it's installed, and a short note explains what it adds (related email and files, the
  easy Google connection). New installs use Claude first (`llm_order` `claude,antigravity,codex`); a saved order is kept.
- **Simpler Google step:** connecting Google through your Claude account is the main path; the Workspace CLI (your
  own Google Cloud OAuth client) moved under "Advanced", closed by default, together with the routing choice.
- **Meeting page:** "Started … ago" next to "In progress" no longer overlaps the project chips (its style clashed
  with the status dot's).

## 1.2.0 (2026-12-15)

- **Notes from other recorders:** look for recent transcript exports in folders you choose, then review and import
  selected files. An optional daily Home reminder checks only the folders you allowed.
- **Bring your own API key:** OpenRouter, Claude API or OpenAI keys, tested before they are saved and kept on this
  computer. Settings has a "Setup & AI" tab that walks through setup again.
- **Cleaner AI setup step:** one plain list, one line per tool with its status, one action; no banners or badges.
- **`src/` layout:** the package moved from `meetings/` to `src/meetings/` (imports are unchanged). The installers,
  the background jobs and `meetings uninstall` handle both layouts, so upgrading from 1.1.0 and going back both work.

## 1.1.1 (2026-12-15)

- **Windows:** AI jobs and the Google connector check failed with "NotADirectoryError: [WinError 267] The directory
  name is invalid": they started tools in `/tmp`, a folder Windows doesn't have. Tools now start in the app's own
  work folders (made on first use) or the system temp folder, and a test makes sure `/tmp` never comes back.

## 1.1.0 (2026-12-14)

A cleaner project: the code is one package, the top folder has only the installers and the docs.

- **One package, by layer:** `meetings/` holds `core` (paths, settings, AI calls, the work queue), `store` (backups
  and the append-only stores), `sources`, `google`, `ai` (the AI jobs), `ask` (search, chat), `web` (dashboard,
  setup page, MCP), `system` (service, `meetings` command, uninstaller) and `ui` (the pages, fonts, logos, icons).
- **One entry point:** `python meetings <command | job.py>` (`meetings/__main__.py`) replaces the five scripts at the
  top. The `meetings` command, the background service, the queue and the installers all use it.
- **Clearer names:** the note sources are `anarlog`, `google_meet` and `drop_folder` (were `export`, `gemini_sync`
  and `watch_folder`). Old job names still work, so queued work and older services keep running.
- **Tidier repository:** Docker and Cloud Run files are in `deploy/`; `config.example.json` and the Claude Code skill
  (updated to the current MCP tools) are in `docs/`. The unused macOS notifier app, the port-80 relay and old
  helper scripts are removed; notifications use the system directly.
- **Upgrades:** `meetings upgrade` now downloads the newest installer, so a change of layout never blocks an upgrade.
  From 1.0.x, upgrade once with the install command from the README (1.0.x's own installer expects the old layout).
- **Docs:** new docs/ARCHITECTURE.md; CLAUDE.md, the README and the guide updated throughout.

## 1.0.8 (2026-12-14)

- Changing a meeting's projects: a pencil after the project chips (instead of "Projects ▾"), and a dashed
  "No project" chip on meetings without one. The picker says who chose (you, the AI, or nobody), lists the meeting's
  current projects first, has a "No project" choice, creates a project from what you type, switches between this
  meeting and the whole series, and the Save button says what it will save ("Save · 1 project", "Save · no project").
- No project is a normal answer: the AI leaves meetings that are not clearly about a project's work unassigned
  (1:1s, interviews, admin) instead of guessing.

## 1.0.7 (2026-12-14)

- Join a meeting in one click: a Join button with the service's logo and name (Zoom, Google Meet, Teams, Webex, Slack
  huddles, Jitsi, Whereby, Chime, GoTo), green from 10 minutes before the start, with "Starts in 4 min" / "Started
  3 min ago". Links are found in the event's link, location or description, including wrapped links (e.g. Clari).
- The ▾ menu: open in the Zoom or Teams app, join in the browser, copy the link, the meeting ID or the passcode, and
  join by phone when the invite has a dial-in number. Press J on a meeting to join it.
- Record & join (macOS with Anarlog): opens Anarlog so it records the call, then joins.
- Home shows a small Join button on meetings that are starting or under way. The raw meeting URL no longer clutters
  the ⋯ menu.

## 1.0.6 (2026-12-14)

- Google sign-in (setup and Settings → Sign in again) asks only for read-only access to the services Meetings uses
  (17 scopes instead of all 33 gwscli scopes, which included sending mail and writing Docs and Chat). Accounts signed
  in before keep their earlier grant until you revoke "gwscli" at myaccount.google.com/permissions and sign in again.
- Sign in with Google opens a small Google window at once ("Preparing…" with a seconds counter while gwscli starts),
  moves it to Google when ready and closes it when access is granted; a tab link and Copy link remain as a fallback.

## 1.0.5 (2026-12-14)

- AI tool errors in plain language: "Usage limit reached: Gemini resets Wednesday at 09:42; Meetings uses your next AI
  tool until then", "Not signed in", "No connection", "No answer in time"; the raw text is under Technical details.
- A usage limit pauses that tool until the reset time it reports (e.g. "Resets in 41h"), instead of retrying every
  hour; the setup page shows "Limit reached · back Wednesday at 09:42" and which tool writes summaries meanwhile.

## 1.0.4 (2026-12-14)

- Upgrades really run the new code: the installer stops the running dashboard (a new local-only `/api/shutdown`),
  waits for its port, then starts the new version. Before, on Windows (and without a service manager) the old
  server could keep the port until the next login. On Windows the task launcher now also ends the server it started.
- `/api/version` reports the app version.
- CI checks every install end to end on macOS, Linux and Windows: setup page, name, demo meetings, connected
  meetings, finishing setup, an upgrade to a new version that is then the one running, and (Windows) the Task
  Scheduler jobs (`tools/e2e.py`).

## 1.0.3 (2026-12-14)

- Setup → Google → Workspace CLI is a checklist: numbered steps that tick off as they are done (installed, client
  saved, signed in), the next step highlighted, and buttons that open the exact Google Cloud page (new project, enable
  all four APIs in one go, consent screen, create OAuth client). Creating and downloading the client is one step.
- The client JSON can be dropped onto the page instead of chosen with a file picker.
- Once signed in, the steps fold away behind "Use a different client or account" and a short confirmation shows the
  signed-in account.

## 1.0.2 (2026-12-14)

- Chrome recognises Meetings as an installable app again: the 128, 192, 256 and 512 px icons ship with the repo
  (`brand/icons/`); they used to come from a git-ignored folder, so GitHub installs served errors and Chrome hid Install.
- Setup and the first time you open the dashboard in a browser tab offer to install it as an app (its own window, Dock
  icon and ⌘Tab entry). Chrome shows its own install dialog; Safari shows File → Add to Dock. "Not now" in the
  dashboard is remembered.

## 1.0.1 (2026-12-14)

- Installing over an existing Meetings is a clear upgrade: it shows the old and new version, backs up first, keeps
  the previous version, your settings, port, notes and backups, and opens the dashboard instead of setup. Going back
  to an older version is allowed and flagged.
- A fresh install picks the next free port when 8765 is already in use.
- Anarlog import no longer writes a second copy of a meeting that is already in the notes folder (for example one
  imported by another install or an earlier version): it is recognised by its Anarlog id and adopted. The record of
  imported meetings now lives with the notes (Digests/state/anarlog_exported.tsv).
- `service.py info` crashed when a config file existed (missing import); the installers now read the version, notes,
  backups and setup state from it.

## 1.0.0 (2026-12-14)

The first public release.

### Meetings
- 📝 Meeting pages: summary, decisions, action items with owners, transcript, related email and files, web references.
  Two recordings of one meeting (e.g. Google Meet and Anarlog) are combined into one summary.
- ✅ One action list across all meetings: pins, owners, due dates, duplicates merged.
- 📁 Projects grouped automatically, with status, risks, next steps and a project chat; create your own projects;
  assign a meeting to several projects.
- 🔗 Connected meetings: link related meetings with the chain icon; suggestions without AI; linked context flows into
  chat, prep briefs and the MCP server.
- 🗓️ Prep briefs, a day strip to move between meetings, a timeline, full-text search and cited answers ("Ask").
- 🔌 MCP server for Claude Code, Codex and other AI apps.
- 📴 Works offline; installable as a desktop app from Chrome or Edge.

### Sources and AI
- Google Meet "Notes by Gemini", a drop folder for Zoom / Teams / Otter / Fireflies / plain-text exports, Anarlog on
  macOS, and demo meetings to try it without any account.
- Claude Code, Codex or Gemini (Antigravity), in the order you choose, with a work queue, priorities and a daily
  AI budget. Background AI work never runs on demo meetings.
- Google access is read-only, through the Google Workspace CLI or Claude's Google connectors.

### Install, setup, backup
- One-line installers for macOS, Linux (`install.sh`) and Windows (`install.ps1`): no admin rights, their own Python
  (uv), a per-user background service (launchd, systemd, Task Scheduler).
- Guided setup page: name and folders, note sources, Google (upload your OAuth client, sign in), and each AI tool's
  install command and sign-in from the page.
- Verified backups every 3 hours and before every upgrade, on every system, to a folder you choose.
- Restore from any backup file: on the setup page, with `meetings restore`, or in Settings. Adds only what is missing.
- `meetings uninstall`: stops the service, offers a fresh backup, asks before removing each part; keeps everything by
  default.

### License
- Source-available under the PolyForm Noncommercial License 1.0.0: free for personal and noncommercial use; a
  commercial license for use at or for a company.

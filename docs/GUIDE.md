# Meetings: the full guide

A local, private meeting-notes system for macOS, Linux and Windows. Notes from **Anarlog** (local, bot-free recording) and
**Google Meet "Notes by Gemini"** land as Markdown in your notes folder (default `~/Documents/Meetings`). A live dashboard at
`http://localhost:8765` shows a calendar, meeting summaries, action items grouped by workstream,
related emails/Drive docs, and daily/weekly briefs. An MCP server lets Claude Code (or Antigravity) query it all.

![logo](../src/meetings/ui/brand/icon-1024.png)

## What it does

| Piece | File | Runs |
|---|---|---|
| Settings → Usage tracks AI attempts, reported costs, Google Workspace CLI calls and MCP tools locally | `src/meetings/core/usage.py` | per call, hourly roll-up |
| Export Anarlog meetings → Markdown | `src/meetings/sources/anarlog.py` | every 10 min (background job, macOS) |
| Import Google Meet "Notes by Gemini" docs from Drive | `src/meetings/sources/google_meet.py` | Refresh button / on demand |
| Related emails, Drive docs, open asks per meeting | `src/meetings/ai/enrich.py` | after each new meeting |
| Quick links per stack technology: website, docs, API reference, status, changelog, support, GitHub, console | `src/meetings/ai/stack_links.py` | Refresh (rebuilt every 14 days or when `tech_stack` changes) |
| Web research: docs, API references, integration guides for your `tech_stack` | `src/meetings/ai/research.py` | Refresh (meetings of the last 3 days), *Web → Search again* |
| Meeting prep for the next 24h: email & Drive, prep brief | `src/meetings/ai/prep.py` | every 30 min (background job), Refresh, *Prepare now* |
| Daily + weekly brief, workstreams, action grouping | `src/meetings/ai/rollup.py` | after each new meeting + 18:00 daily |
| Projects: group meetings into projects, classify category / stage / status | `src/meetings/ai/projects.py` | after each new meeting summary, Refresh, Reclassify button |
| Project refresh: Gmail, Google Calendar and Drive search for one project (read-only) | `src/meetings/ai/project_context.py` | *Refresh project* button |
| IT portfolio snapshot (Google Sheet, read-only) for mapping projects to official entries | `src/meetings/ai/portfolio.py` | Refresh (at most daily) |
| Full-text search (SQLite FTS5, in memory) over notes, AI summaries, actions, transcripts, email/Drive context, annotations | `src/meetings/ask/search.py` | on demand (index rebuilt when data changes) |
| Chat: answers questions from the best-matching passages, with cited sources | `src/meetings/ask/chat.py` | Ask box (dashboard) |
| Annotations: your highlights + notes on meetings | `src/meetings/store/annotations.py` | dashboard (select text → Annotate) |
| Email attachments: download, read (Word/PowerPoint/Excel/PDF; on Linux and Windows PDFs need pdftotext and .doc LibreOffice), explain | `src/meetings/ai/attachments.py` | after email context; Refresh (last 3 days); *Pull* button |
| Jira issues and Confluence pages related to a meeting (read-only, all projects) | `src/meetings/ai/jira.py` | Refresh (last 3 days), Web tab |
| Combined summary is the default when a meeting has notes from multiple recordings. The original notes remain available. | `src/meetings/ai/merge_notes.py` | after new meetings, on Refresh, or with **Generate combined summary** on the meeting page |
| One email thread for the side panel (Workspace CLI directly, no AI; Claude job as fallback) | `src/meetings/google/mail_view.py` | when you open an email in the dashboard |
| Reply / reply all from the email panel, saved as a Gmail **draft** in the thread (never sent from here) | `src/meetings/google/mail_reply.py` | *Save draft in Gmail* in the email panel |
| Duplicate action items (same work from the notes and the AI, reworded): merged under the clearest one (+N merged; ticking it ticks all) | `src/meetings/ai/dedupe_actions.py` (Claude → Gemini → Codex) | after new meetings, Refresh (last 14 days), *Merge duplicates* on a meeting's Actions tab |
| Refresh all actions: for every meeting of the last 14 days, find missing action items, then merge duplicates and re-group projects (ticks, owners and pins stay) | `src/meetings/ai/refresh_actions.py` | *Refresh all actions* on the Actions page |
| Google Workspace access: Workspace CLI (`gwscli`) first, claude.ai connectors as fallback; health check for Settings | `src/meetings/google/workspace.py`, `src/meetings/google/gws_mcp.py` | every Google job; Settings → Google Workspace access |
| Dashboard + API + smart refresh | `src/meetings/web/server.py`, `src/meetings/ui/app.html` | always (background job) |
| MCP server (`meetings`) | `src/meetings/web/mcp_server.py`, served at `http://meeting.localhost:8765/mcp` | the dashboard; Claude Code's stdio entry relays to it |
| The `meetings` command | `src/meetings/system/cli.py` (run as `python src/meetings` in a checkout) | `meetings status / start / stop / restart / open / logs / restore / upgrade / uninstall / version`, and `meetings <job>.py` to run any job |

### Which AI does what

| Task | Provider |
|---|---|
| Daily/weekly summaries, workstreams, action grouping, projects, chat answers (text only) | **Gemini (Antigravity CLI) → Codex CLI → Claude Code**, first that succeeds (`src/meetings/core/llm.py`); a provider that hits its usage limit is skipped for an hour (`MEETINGS_LLM_COOLDOWN_MIN`), so e.g. a Codex limit goes straight to Claude |
| Email/Drive/Chat context per meeting, project refresh (Gmail, Calendar, Drive, Chat) | **plan → gather → judge** (`src/meetings/google/gather.py`): search terms and the judgment from **Claude → Gemini → Codex** (`src/meetings/core/llm.py`, text only); the data fetched by the **Workspace CLI** with no AI. Gmail searches Google holds for approval are fetched in one small Claude (haiku) call through the connector. Without the CLI: the old Claude Code + connectors path |
| Gemini notes import | Docs found and read by the **Workspace CLI** (no AI); notes extracted by Claude → Gemini → Codex |
| Jira/Confluence, attachment downloads | **Claude Code** (claude.ai Atlassian and Gmail connectors: no CLI covers them) |
| Web research (`src/meetings/ai/research.py`) | **Claude Code** with only `WebSearch` + `WebFetch`; queries carry technology/topic terms only, never names, emails or internal figures |
| Prep brief (`src/meetings/ai/prep.py`, text only) | **Gemini (Antigravity) → Codex → Claude** (`src/meetings/core/llm.py`) |

Change the summary order in `config.json` (`llm_order`) or with `MEETINGS_LLM_ORDER`; force one with `MEETING_LLM=codex|agy|claude`.
Codex runs `--sandbox read-only`; Antigravity runs `--sandbox` in an empty work dir; both are told not to use tools.

**Bring your own API key.** Instead of (or besides) the CLI tools, text-only work can run on an API key: OpenRouter
(`openrouter`, one key for many models; default model `openrouter/auto`, any model name from openrouter.ai/models),
the Claude API (`anthropic`, default `claude-opus-5-5`) or OpenAI (`openai`, default `gpt-5`). Add a key in Setup → AI
(or Settings → Setup & AI → AI): it is tested with one tiny request before it is saved, kept in `keys.jsonl` in the
app folder (file mode 0600, append-only: a removal is a new line), shown only masked, and sent only to that provider.
The environment variables `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` win over a saved key. A saved
key joins the end of `llm_order`; move it up in the list to make it the first choice. Jobs that need tools (related
email and files, Jira, web research, attachments) still need Claude Code.
Opening one email in the side panel needs no AI at all: `src/meetings/google/mail_view.py` reads the thread straight from the Workspace CLI.

## Data & safety rules

- Everything is **append-only**: notes, rollups (`Digests/data/*.json`), email context (`Digests/email/*.json`),
  action ticks (`Digests/state/actions.jsonl`), annotations (`Digests/state/annotations.jsonl`) and chat history
  (`Digests/chat/chat.jsonl`) are new files/lines. Nothing is overwritten or deleted: removing an annotation appends a
  `hide` line; the search index lives only in memory.
- Anarlog's database is opened **read-only**.
- Google access is **read-only**: only search/read actions exist in `workspace.READ` (no send, reply, share, trash or
  label, even when asked); email, chat and document text is treated as untrusted data.
- Gmail's approval prompt for **external senders** ("This agent wants to read … Allow once / Don't allow") is never
  answered by the app: background jobs can't approve it, so that read uses the claude.ai connector instead (or is
  skipped), and Settings shows how often it happened.
- The dashboard listens on **localhost only**, checks the `Host` header (DNS-rebinding guard), and write endpoints
  require an `X-Meetings: 1` header (blocks cross-site requests).
- Personal settings live in `config.json` (git-ignored). Meeting data never lives in this repo.

## Setup

Install with the one-line installer and the setup page: see the [README](../README.md#install).
Settings you can change later: the setup page (`/setup`, also under Settings → Setup) and `config.json`
(`meetings status` shows where it is; [`docs/config.example.json`](config.example.json) lists every key).

### Notes from other recorders

Open **Settings → Setup & AI → Notes from other recorders**. In **Sources**, choose Downloads, Desktop or Documents
and click **Look for notes**. macOS may ask for permission to access each folder. Meetings checks recent local
exports from tools such as Otter, Fireflies, Teams, Zoom, Granola and tl;dv. Select the files you want to add,
then click **Import selected**. The source files stay in place. **Not this one** remembers a dismissed file.

The optional Home reminder checks your allowed folders at most once a day. Choose **Not now** to hide the banner
for today or **Never** to turn off the reminder. You can turn it back on in Sources.

Cloud-only transcripts need a downloaded export. Zoom local recordings have audio and cannot be imported as
transcripts. Voice Memos and app containers require Full Disk Access and are outside the scan.

## Daily use

- **Home** has four views over the same open work (switch at the top: Brief · Decisions · Dependencies · People):
  - *Brief*: what needs you today (decisions, dependencies that block delivery, your overdue actions), project
    changes since your last brief, today's meetings and your actions. Each item appears once: an action that is a step
    of a decision is shown on the decision, and a weekly-summary line a decision covers is not repeated.
  - *Decisions* (Decision inbox): decisions that need you, each with its question, options, sources, the actions that
    are steps of it and the dependencies it unblocks. Record, delegate, snooze or mark reviewed.
  - *Dependencies*: what blocks delivery, who it waits on, who owns it and the decision that unblocks it. Recording
    that decision shows it as unblocked everywhere; *Mark resolved* closes it.
  - *People*: per person, the decisions they wait on, the dependencies they own or block, their open actions and
    your next meetings together. Names are merged across spellings ("Priya R Nair" = "Priya Nair"); add
    `"people_aliases": {"Full Name": ["alias"]}` to `config.json` for the ones the rules miss.
  Decisions and dependencies come from one AI call (`src/meetings/ai/decisions.py`, part of Refresh, skipped when nothing changed).
  The Prep tab of an upcoming meeting lists the same items for that meeting, with their live status.
- **Sidebar**: Home, Meetings, Projects, Ask, Actions, search (⌘K), Settings and Refresh on the left. *Collapse* at the
  bottom (or ⌘\) shrinks it to icons. The calendar panel on the right collapses the same way (button at its bottom,
  or ⌘⇧\). Both are remembered.
- **Settings** (sidebar): desktop app status, what the Dock badge counts (your open actions by default, new meetings,
  or off), notification permission, sidebar layout. The Dock badge is on by default: macOS asks once for
  notification permission after your first click in the installed app.
- **Meetings**: click any meeting in the side calendar (or ⌘K). ‹ › or ←/→ move between meetings; *Today* (or T) jumps to today's latest meeting. Under the summary,
  tabs right under the title: *Summary* (AI summary, the Ask box, then the note-taker notes), *Email & Files* (two
  columns: what's new and who is waiting on the left; emails (📎 = has attachments) and **Files** on the right.
  Files combines Drive documents, the attachments of those emails and documents linked inside them (Confluence, Jira,
  Google Docs, Figma, vendor docs…). Attachments are **pulled** to `<notes folder>/Attachments/<meeting>/`
  (`src/meetings/ai/attachments.py`: Claude downloads them read-only from Gmail; text is read on this computer: Word,
  PowerPoint, Excel, PDF, RTF/HTML; Claude → Gemini → Codex says what each file is, its key points and how relevant it
  is). A pulled file opens from this computer (green clip) and shows its summary; older ones have a **Pull** button. Gmail
  refuses files over 12 MB, which stay as a link to the email. Refresh pulls the last 3 days automatically
  (`attachments.py --days 7` for a week), *Actions*, *Transcript*,
  *Annotations*, *Last time* (earlier sessions of the same meeting; open one to read it nested under this meeting, ‹ ›
  for older/newer, the breadcrumb goes back); the last tab you used is remembered. When a meeting has several
  recordings (Google Meet + Anarlog), a picker shows each one's source, time, length and what it captured.
  *Follow up* opens a Gmail draft to the attendees with the recap. Upcoming events show *Last time* context.
  *Copy meeting* copies the whole meeting for sharing (summary, decisions, next steps, open asks, related emails
  and files); every section (Summary, Notes, Actions, Transcript, Email & Files) has a copy icon and a ⋯ menu: copy
  for email, plain text, Markdown or WhatsApp (*bold*, • bullets), share on WhatsApp, Gmail draft, download .md,
  copy link.
- **Action owners**: click the person chip on any action (Home, meeting, project, Actions page) for a compact picker:
  everyone from your meetings ranked by how often they appear, type to search, ↑/↓ and ↵ to toggle, or type a new name
  and ↵ to add them. Several owners are allowed. Your change shows with a yellow outline and *Reset to AI* undoes it;
  saved in `Digests/state/owners.jsonl`. Claude can do the same with `set_action_owner`.
- **Timeline** (sidebar): everything in one feed, newest day first: meetings (time, headline, people, open actions,
  project, how many emails and files are linked), emails and Drive files found for your meetings and projects, each
  with chips for every related meeting it came up in (dashed chip = the project's nearest meeting when it was found
  only through the project) and its projects, and
  upcoming calendar events. *Day* / *Week*, ‹ › or ←/→ to move back and forward, *Today* or T to come back; filter
  chips for Meetings, Emails, Drive and Calendar with counts.
- **Actions**: Mine / Everyone, group by Workstream / Owner / Meeting, *Mark all done*. Copy icon + ⋯ at the top (the whole
  list as shown) and on each group: email, plain text, Markdown, WhatsApp, share on WhatsApp, Gmail draft, .md.
- **Search (⌘K)**: matches across notes, transcripts, AI summaries, actions, emails/docs and annotations, with
  highlighted snippets. *Ask AI* sends the query to chat; *See all matches* opens the Ask page with filters.
- **Home**: three columns on a wide window (this week | needs you, decisions, risks | your actions, this week's
  meetings), two otherwise.
- **Ask**: chat over all meetings or one project. Questions are saved: reopening a meeting or project shows its earlier
  answers, newest first; after 3, older ones fold into a faded *History* list (click to open). *Clear* hides them there
  (they stay in the Ask page history). While it works, Ask shows its steps (searching, matching meetings, writing) with
  a timer. Answers lead with a one-line answer, then cited points; sources are
  grouped by meeting (click a number to see the passage) with suggested follow-up questions. The AI also gets the
  project overview when you name a project, your real open actions for "what do I owe…" questions, and the right
  date window for "this week / last week / today". Each meeting and project page has its own Ask box; the Ask page
  shows live keyword matches, your annotations and question history side by side.
- **Your classification**: click a project's status pill (On track / At risk / Blocked / Unknown), stage or category,
  on the Projects cards or the project page, to set it yourself, with an optional note. Your choice shows with a
  yellow outline, wins over the AI's (the AI is told to keep it), and *Reset to AI* undoes it. Saved as new lines in
  `Digests/state/projects.jsonl`. Claude can do the same with the MCP tool `set_project`.
- **Change a meeting's projects**. Open a meeting note or calendar event and click *Projects ▾* or *Add project*.
  Select any number of projects and save for this meeting or the whole series. To leave a meeting unassigned,
  clear all the checkboxes and save. An individual meeting choice takes precedence over the series. *Reset to AI*
  clears the selected scope, so a meeting can inherit its series choice again. The project's *Meetings* tab marks
  assignments you made with *added by you*.
- **Connect meetings** (chain icon). On a meeting or calendar event, click *Connect* to link it with related
  meetings. The picker suggests several at once, without AI, based on a similar title, the same people, the same
  project or the same Jira issues, and shows why for each. Tick any number (or *Select all*), or search by title,
  person or date. Connected meetings are listed under the summary (× disconnects), and their summaries, decisions
  and open actions become context for that meeting's chat, its prep brief and the MCP `get_context`. Links work both
  ways and are saved as new lines in `Digests/state/meeting_links.jsonl`.
- **New project** on the Projects page lets you enter a name, description, optional comma-separated search terms
  and category. The description becomes the project brief. Creation starts searches across Gmail, Drive, Calendar,
  Chat, Jira and Confluence, queued when offline. Choose *Link* to connect suggested Chat spaces. Look in *Web*
  for Jira and Confluence results. The next classification uses the project as a seed for matching meetings.
  Cards marked *Yours* support *Edit* on the project page and *⋯ → Archive* to hide the project while retaining history.
- **Categories**: New projects default to *Auto*, which opens the project and asks AI for a category in the
  background. An existing category is applied automatically. A proposed new category waits for your approval.
  You can also pick or create a category in the project editor or category menu. In *Settings → General → Categories*,
  you can see project counts and add, rename, or remove categories, including those from `config.json`. Changes
  are appended to `Digests/state/categories.jsonl`. Removed categories display as *Other* and project history stays intact.
- **Projects board**: the two icons next to *Projects* switch between *Cards* (default) and a Kanban *Board*:
  Backlog (projects not in the portfolio sheet), Paused, Idea & discovery, Planning, Build, Testing, Live. Drag a column
  by its header to reorder columns (remembered). Drag a card to
  another column to change its stage or move it in/out of Backlog; drag within a column to reorder. Pinned projects
  stay on top. The status pill on a card is clickable. Saved as `stage` / `backlog` / `rank` lines in
  `Digests/state/projects.jsonl`.
- **Rename a project**: the pen next to a project's title, or ⋯ → *Rename…* on a card. Your name shows everywhere and is
  kept when the AI reclassifies; the AI's name stays an alias (search and Ask still find it). *Use the AI's name* undoes it.
- **Pin & order projects** (Projects page): the ⋯ at the top right of a card → *Pin to top* (up to 3 pinned, shown
  first under *Pinned*), *Move to start/end of group*. Or drag cards to reorder inside a group, onto *Pinned* to
  pin, or out of it to unpin. Saved as `pinned` / `rank` lines in `Digests/state/projects.jsonl`; the AI never
  changes them.
- **Refresh project** (project page): syncs new meetings, searches Gmail, Google Calendar and Drive for that project
  (read-only, via Claude), then updates the project summary with what it found. Shows "New from email, calendar &
  Drive", upcoming/recent events, and the emails and files on the page.
- **Annotate**: select text in a summary, the notes or the transcript (the *Transcript* tab on a meeting) → *Annotate*,
  pick Note / Decision / Risk / Follow-up / Question, add a note. Highlights show in place, are searchable, and chat
  gives them weight. All annotations are on the Ask page; a project page shows its meetings' annotations.
- **Refresh**: syncs Anarlog → Google Meet notes (last 3 days) → missing email context → summaries (only if inputs changed).
- **Claude**: "what do I owe this week?", "prep me for my 2pm", "what did we decide about consent?" (MCP `meetings`;
  `search_meetings` is full-text, `list_annotations` returns your highlights).

## Backups

Local first: the notes folder on this computer is the working copy and everything works offline. Every 3 hours
(when something changed) the dashboard writes a backup file to *Meetings Backups*: in iCloud Drive on a Mac that uses it
(macOS uploads it when online), otherwise next to the notes folder (point `MEETINGS_BACKUP_DIR` at a synced folder such
as Dropbox, OneDrive or Google Drive to keep copies off this computer).

- One file per backup (`meeting-notes-YYYYmmdd-HHMMSS.tar.gz`): every note, summary, action, transcript, project and
  owner setting, the append-only logs, and `config.json`, plus a manifest with each file's sha256. Each backup is
  verified right after it is written. Backups are never changed or deleted by the app.
- **Settings → Backup**: last backup, *Back up now*, and the recent backups with *Restore missing data*. Restore only
  adds what is missing on this computer: missing files are copied, and missing lines are appended to the logs (ticks,
  owners, overrides, annotations, chat). Nothing is overwritten or deleted; a local file that differs is kept.
- New computer / lost folder: install, then *Restore missing data* (or `meetings backup.py --restore <file>`) rebuilds it.
- CLI: `meetings backup.py --now | --force | --list | --verify FILE | --restore FILE`. `MEETINGS_BACKUP_HOURS=0` turns the
  automatic backup off; `MEETINGS_BACKUP_DIR` points it somewhere else.

## Meeting prep and web research

- Every 30 minutes `prep.py --upcoming` looks at calendar events in the next 24 hours (switched-on calendars in
  Anarlog, not all-day, with other attendees, not skipped by title) that have no prep yet, up to 6 per run. For each:
  email & Drive search, then a **prep brief**: headline, goal, talking points, questions to ask,
  decisions needed, background, open items from earlier meetings, risks and what to read first. Saved as new files
  in `Digests/prep/` (email & Drive in `Digests/email/`); you get a notification when it is ready. Open the event in the
  dashboard to read it, or click *Prepare now* / *Prepare again*.
- Each meeting page has a **Web** tab, internal first:
  1. **Jira & Confluence** (`src/meetings/ai/jira.py`): related issues and pages across *all* Jira projects and Confluence spaces
     (Acme, e-commerce, Platform team, …), each with why it matters. Read-only Atlassian connector; `atlassian` in
     `config.json` holds the site. Runs with Haiku (~$0.25 per meeting), at most 6 meetings per sync; *Search again*
     reruns it. Saved in `Digests/jira/`.
  2. **About <subject>**: the products or vendors the meeting is about (e.g. Stripe) with official website, API
     reference and developer docs, plus key facts.
  3. **Quick links** (below) and **Reading**: links specific to the meeting's subject and topics (exact API pages,
     integration guides between the subject and our stack); generic articles are excluded.
  Filled on Refresh for meetings of the last 3 days. Project pages show the same for all their meetings.
- At the top of every **Web** tab: **Quick links** for each `tech_stack` technology the meeting or project mentions
  (website, developer docs, API reference, status page, changelog, support, GitHub/SDKs, admin console). Found once
  on the web by `src/meetings/ai/stack_links.py`, dead links dropped, saved in `Digests/research/_stack_links__*.json`.
- `meetings prep 48` prepares the next 48 hours now. Log: `~/Library/Logs/meeting-prep.log`.

## Your own actions

On **Actions**, type an action and press Enter, or paste a list: each line becomes an action, with `-`, `*`, `•`,
`1.`, `a)` bullets removed, headings like "Next steps:" skipped, HTML lists from docs and email split per item,
`[x]` added as done, and `@name` setting the owner (matched to people from your meetings; otherwise you). A preview
shows what will be added. Filter with **All · From meetings · My own**; hover one of yours to edit or remove it.
**Topics:** a heading in the paste ("Launch prep", "## Launch", "**Launch**", "Launch:") or a bullet with indented
sub-items becomes the topic of the items under it (nested lists from Google Docs too), shown as its own group.
Topics that differ only by case, punctuation or a typo ("Hrinng", "HIring", "Hiring") are one group, named after
the most used, correctly spelled version; two real words you use in meetings ("Lunch", "Launch") are never merged.
Hover an action for **Topic** (move it), or **Rename** a topic from its header. Each action shows when it was
created; **Newest / Oldest** sorts by that (meeting actions by the meeting's date). **Pin** actions (from meetings or
your own; 3 by default, change it with − / + on the Pinned header or in Settings) to keep them as cards at the top
of Actions and first on Home; ticked actions stay visible, struck through,
until you leave the page. Pins are append-only in `Digests/state/pins.jsonl`.
They are stored append-only in `Digests/state/custom_actions.jsonl`, tick and owner like meeting actions, work
offline, and appear in the MCP `list_actions` (plus `add_actions`, so another AI can add them when you ask).

## MCP server (for Claude and other AI apps on this computer)

The dashboard serves MCP at **`http://meeting.localhost:8765/mcp`** (Streamable HTTP, JSON responses; works with the
2025 protocol versions and the stateless 2026-07-28 one). It shares the dashboard's cache and live job state. The
stdio entry Claude Code uses (`claude mcp add --scope user meetings -- <python> -X utf8 -I <app folder>/meetings mcp_server.py`; Settings → AI apps shows the exact line)
relays to it, and answers from the files on disk if the dashboard is not running. Other apps can add the URL
directly (e.g. `claude mcp add --transport http meetings http://meeting.localhost:8765/mcp`).

Codex uses the same stdio entry:

```toml
# ~/.codex/config.toml
[mcp_servers.meetings]
command = "<python>"            # Settings → AI apps shows it
args = ["-X", "utf8", "-I", "<app folder>/meetings", "mcp_server.py"]
```

- **Context:** `get_context(kind=meeting|event|project, id)` returns one Markdown pack (same as *Copy for AI*,
  with action keys). Resources `meeting://<id>`, `event://<id>`, `project://<name>`, `actions://open`,
  `brief://week`, `calendar://upcoming` (attach with `@meetings:` in Claude Code). Prompts: `prep_next_meeting`,
  `project_status`, `follow_up`, `weekly_review`.
- **Read:** search, meetings (incl. ad hoc), transcripts, upcoming + prep briefs, calendar, weekly brief, actions,
  annotations, projects, Jira/Confluence/web references, job status, health.
- **Write** (append-only, tagged `by: mcp`, nothing can be deleted): add/update/pin actions (paste a list with
  `text`), set project status/stage/category/brief, and start AI jobs (`refresh` scopes, `prepare_meeting`; queued
  while offline). Tools carry read-only / open-world hints so clients can ask before writing.
- **Security:** listens on this computer only; requests from other websites are refused (Origin and Host checks). No token.

## Ad-hoc meetings

Calls you join from a link or a phone call, with no calendar event, are first-class meetings: summary, actions,
Email & Files, Jira, web research, projects, series and search all include them. They are marked **Ad hoc**.

## Timeline and navigation

**Timeline** brings meeting notes, upcoming calendar events, related emails, and Drive files together by date.
Use the week strip to see which days have activity and open a day. Filter by source or search the selected week
or day by project name, alias, person, or title. Dashboard search also opens matching projects directly.

Every page change is a browser history step: the ‹ › ⌂ buttons at the top of the sidebar (and ⌘[ / ⌘], mouse
back/forward) move back, forward and home. Links like `#timeline`, `#note=<id>` and `#project=<name>` open that page.
New Google Meet notes are looked for every 45 minutes (7:00–22:00, `GEMINI_SWEEP_MIN`), not only after calendar
meetings. Without an invite, attendees come from the transcript's speakers and their emails from your calendar
history, so the email search still knows who was there.

## Every screen: Refresh

A muted **Refresh** at the top of every screen sends queued changes, reloads the data (filters, scroll and text you
are typing are kept) and, with internet, starts a sync. Without internet it keeps your saved data and says so.

## Google Workspace access

Two ways in, both read-only, checked in **Settings → Google Workspace access**:

| Source | What it is | Covers |
|---|---|---|
| **Workspace CLI** (`gwscli`) | Google's CLI, signed in with your own OAuth client (`gwscli auth login`) | Gmail, Calendar, Drive, Docs, Sheets, Slides, **Chat**, People, Tasks |
| **claude.ai connectors** | Gmail / Google Calendar / Drive / Docs / Sheets / Slides at claude.ai → Settings → Connectors | the same, minus Chat, People and Tasks; also downloads email attachments |

How jobs use them (`google_source` = `auto`):
- Jobs that need judgment (related email/docs/chat per meeting, project refresh) run **plan → gather → judge**
  (`src/meetings/google/gather.py`): Gemini/Codex choose search terms, the CLI fetches everything, Gemini/Codex pick what matters by item id
  (they never write a link: subjects, dates and URLs come from Google). Saved context records `source` (fetch, judge
  provider, how many Gmail searches needed approval).
- Every remaining Claude job that asks for a Google connector tool also gets the matching read-only Workspace CLI tool
  (`mcp__gws__<service>_<action>`, served by `src/meetings/google/gws_mcp.py` over `--mcp-config`) and is told to use it first; the
  connector stays available for the same request when the CLI fails, isn't signed in, or Gmail asks for approval.
- **No AI at all** where nothing needs judgment (saves tokens): opening an email in the side panel
  (`gwscli gmail get_thread`, ~3 s), finding Gemini notes docs (`drive search_files`), reading a doc's text for
  import/transcripts (`drive read_file_content`) and the IT portfolio sheet (`sheets get_values`). Each falls back
  to the old Claude call only when the CLI is off, not signed in, or Gmail needs approval.
- Meeting context (`src/meetings/ai/enrich.py`) also searches **Google Chat** for related messages (CLI only; skipped without it).
- Email attachments still download through the claude.ai Gmail connector (the CLI has no attachment download).

**Settings → Google** shows who is signed in (*Sign in again* runs `gwscli auth login` and opens Google's sign-in page
in your browser), and, per service, whether the CLI and the connector work, with the fix when one doesn't: a red banner
when neither works (those jobs are skipped), amber when one source is down, and a dot on **Settings** in the sidebar.
The check runs in the background (about 15 s) at most every 10 minutes; *Check again* forces it. From a terminal:
`python3 workspace.py` prints the same status as JSON. CLI problems seen by jobs (approval prompts, sign-in errors)
are appended to `Digests/state/google.jsonl`.

## Background queue and AI budget

Every job goes through one queue (`src/meetings/core/taskq.py`, run by the dashboard; the file `Digests/state/queue.jsonl` is
append-only). The scripts still run on their own from the command line; the queue only decides **when**.

| Priority | What | When |
|---|---|---|
| **Now** (P0) | what you click: open an email, Refresh project, Prepare now, Re-check, Reclassify, Run now | at once, 2 in parallel |
| **Soon** (P1) | prep for a meeting within 3 h, a meeting that just ended (actions, related email), Refresh's sync steps | next |
| **Normal** (P2) | daily brief, decisions, project grouping of new meetings, attachments, Jira for new meetings | a burst becomes one run (30 min wait); the brief at most every 2 h, the others hourly |
| **Background** (P3) | full project regroup (nightly 03:00), web research (Mon), stack links (Tue), full decisions pass (Fri) | when you've been away 10 min and the budget allows |

- **Budget:** `config.json` → `"ai_budget": {"daily_codex_chars": 1500000, "daily_claude_usd": 3, "background_share": 0.3}`
  (read from `src/meetings/core/usage.py`'s log). Over 70% → background waits; over 100% → normal work waits for tomorrow. What you
  click always runs. Slots: `"ai_schedule": {"research.py --missing": [0, 3]}` (weekday 0 = Mon, hour; null = daily).
- **Usage limits:** a job that fails on a provider's usage limit goes back in the queue until the limit lifts.
- **Smaller jobs:** project grouping is incremental (only new meetings, a small prompt; the full regroup runs
  nightly or on *Reclassify*); a project refresh first re-runs its last searches with `gwscli` since the last run
  and skips the AI when nothing is new; the Claude Gmail fallback runs only when `gwscli` found < 3 threads, at
  most `gmail_connector_daily` (6) times a day; Gemini notes are extracted by Gemini/Codex, not Claude Sonnet; the
  Google health check runs hourly.
- **See it:** the Refresh popover shows what runs, what's next, the background week, today's budget, and
  ▶ Run now / Skip on each waiting task. `python3 taskq.py` prints the same.

## Offline, caching and failures

- **Offline first.** The page keeps a saved copy of the dashboard data and of the meetings you open (IndexedDB), plus
  today's, upcoming and last week's meeting details, which it saves gradually in the background. It opens instantly from
  that copy, then checks for updates. A status pill at the bottom shows *Syncing…*, *Offline · showing data saved
  14:32*, *No internet* or *Up to date*.
- **Open it at `http://meeting.localhost:8765` in Chrome** (the installed app does) so the service worker can work:
  then the page itself also opens with the dashboard server stopped. Plain `http://localhost:8765` works the same way in
  Chrome; other browsers may still need the server, but keep the saved data.
- **Changes made offline** (ticking actions, owners, annotations, project edits, Refresh and job buttons) wait in an
  outbox and are sent in order when the dashboard is reachable again, with progress shown.
- **No internet:** notes, search and actions keep working. AI work you ask for (meeting Refresh, Prepare, project
  refresh) is queued by the server and runs when the connection is back; background jobs skip themselves while
  offline, and a catch-up sync runs as soon as the internet returns.
- **Fast reloads.** `/api/data` is built once per change, gzipped and sent with an ETag (an unchanged reload costs a
  304). It is a light list; long summaries, agendas and an upcoming meeting's email & Drive load from `/api/detail`
  when opened.
- **Failures** (web research, Email & Files, prep, Google Meet import) are logged append-only in
  `Digests/state/failures.jsonl` and retried after 1 h, 6 h and 24 h, then left for you to run by hand. The number
  next to Refresh lists them; `meetings failures.py` prints them. Usage limits and lost connections don't count.
- The Geist font is bundled in `src/meetings/ui/fonts/` (SIL Open Font License).

## Start, stop and logs

```sh
meetings status      # is the dashboard running, where are the notes, config and logs
meetings stop        # stop the background jobs (they stay registered)
meetings start
meetings logs        # the log folder
meetings uninstall   # unregister the background jobs; your notes stay
```

Logs: `~/Library/Logs/Meetings` (macOS), `~/.local/state/meetings/logs` (Linux), `%LOCALAPPDATA%\Meetings\Logs` (Windows).

## Hosting on Google Cloud Run (optional)

The Mac keeps doing the capture work: Anarlog export, Gemini import and email/Drive context.
A Cloud Run copy serves the same dashboard from anywhere, privately, using notes synced to a GCS bucket.
The Mac setup is unchanged; the cloud options only turn on through environment variables.

| | Mac | Cloud Run |
|---|---|---|
| Dashboard, actions, ticks, AI summary, Reload actions | ✓ | ✓ |
| Refresh button | full pipeline | Summaries only (`MEETINGS_REFRESH_STEPS`) |
| Anarlog recordings + side-calendar events | ✓ | – (no Anarlog DB in the cloud) |
| Gemini import, email & Drive context | ✓ (Claude connectors) | – |
| AI providers | Gemini (Antigravity) → Codex → Claude | Codex → Claude (API key / `claude setup-token`) |

```sh
cp deploy/env.example deploy/.env   # fill in project, region, bucket, your email, API keys
deploy/cloudrun/deploy.sh           # APIs, bucket, service account, secrets, deploy, IAP access
deploy/cloudrun/sync.sh             # push notes up, pull cloud-made summaries/ticks down (never deletes)
```

- **Private by default:** `--no-allow-unauthenticated` plus IAP; only `ACCESS_EMAIL` can sign in.
  Without IAP you can still use `gcloud run services proxy meetings --region <region>` and open http://localhost:8080.
- **Storage:** the bucket is mounted at `/data` and `MEETING_NOTES_DIR=/data/Meetings`.
  Ticks made in the cloud go to `Digests/state/actions-cloud.jsonl`, and the Mac's go to `actions.jsonl`.
  Both are merged by time, so the two never write the same file.
- **One instance, always-allocated CPU** (`--max-instances 1 --no-cpu-throttling`): Refresh, prep and job state live
  in memory, and background AI jobs need CPU after the response. Instances still scale to zero when idle.
- **Secrets** live in Secret Manager (`meetings-codex-api-key`, …), never in the image. `deploy/.env` is git- and docker-ignored.
- Run sync on a schedule if you like, e.g. a scheduled job running `deploy/cloudrun/sync.sh` every 15 min.

Local container test: `docker build -f deploy/Dockerfile -t meetings . && docker run --rm -p 8080:8080 --env-file deploy/.env -v <notes folder>:/data/Meetings meetings`
then open http://localhost:8080.

| Env var | Default | Purpose |
|---|---|---|
| `MEETING_NOTES_DIR` | `<notes folder>` | notes folder |
| `MEETING_DASH_BIND` | (localhost only) | listen address, `0.0.0.0` in the container |
| `MEETING_DASH_PORT` / `PORT` | 8765 / 8080 | port |
| `MEETING_ALLOWED_HOSTS` | – | extra Host names (`.run.app` = any subdomain) |
| `MEETINGS_INSTANCE` | – | tick-log suffix (`cloud`) |
| `MEETINGS_REFRESH_STEPS` | all | Refresh steps to run, e.g. `rollup.py,projects.py` |
| `MEETING_LOG_DIR` | `~/Library/Logs` | refresh/job log folder |
| `CODEX_BIN` / `AGY_BIN` / `CLAUDE_BIN` | Homebrew paths | CLI locations |

## Development

See `CLAUDE.md` for the rules (append-only data, stdlib only, untrusted content, cost limits) and the layout.
Shared job plumbing lives in `src/meetings/core/jobs.py`: one headless Claude call (`claude_json`, kills the whole process tree on a
timeout), append-only result files (`write_new_json`, `newest_json`), locks, per-meeting batches with failure
backoff and per-run caps (`run_batch`), safe links (`safe_url`) and background follow-up chains (`start_chain`).

```sh
python3 -X utf8 -I -m unittest discover -s tests -v   # unit tests: parsing, files, retries, links, timeouts (no AI calls)
python3 -I tools/bench.py --http              # payload build time and size, search, MCP and endpoint timings
```

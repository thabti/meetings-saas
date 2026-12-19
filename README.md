<div align="center">

<img src="src/meetings/ui/brand/icon-1024.png" width="96" alt="Meetings logo">

# Meetings

### Every meeting, remembered. On your own computer.

Summaries, action items, decisions and projects from all your meetings, in one private dashboard.<br>
No bot joins your calls. No new subscription. Your notes never leave your machine.

**macOS · Linux · Windows** &nbsp;·&nbsp; free for personal use &nbsp;·&nbsp; [install in one line](#-install-in-one-line)

<img src="docs/screenshots/home.png" alt="The Home page: what needs you this week, today's meetings and your actions" width="100%">

</div>

---

## 🤔 Why Meetings

You spend hours a week in meetings. The decisions, promises and "I'll send that over" moments scatter across
Google Docs, recorder apps, email threads and your memory. A week later nobody can say who agreed to what.

Meetings collects every meeting into **one place you can trust**:

- 🧠 **It remembers for you.** What was decided, who owes what, what is still open, across every meeting.
- 🔗 **It connects the dots.** Meetings link to each other, to projects, to the emails and documents around them.
- 🗓️ **It prepares you.** Before a meeting you get a brief: what happened last time, open actions, what to read.
- 🔒 **It stays yours.** Plain files on your computer. The AI that writes the summaries is the one you already use.

## ✨ What you get

| | |
|---|---|
| 📝 **Meeting pages** | A clear summary, decisions, action items with owners, the transcript, related emails and files. Two recordings of the same call (say Google Meet and a local recorder) are merged into one best-of summary. |
| ✅ **One action list** | Every open item from every meeting, yours first. Pin, reassign, tick off; ticking a duplicate ticks them all. |
| 📁 **Projects, automatically** | Meetings are grouped into projects with status, risks, next steps and a project-level chat. Create your own project and Meetings pulls in the right meetings, emails and chats. |
| 🔗 **Connected meetings** | Click the chain icon to link related meetings. Suggestions come instantly, explained ("same people · same Jira issue"), and the linked context flows into chat and prep. |
| 🎥 **Join in one click** | Zoom, Google Meet, Teams, Webex and more: one Join button with the meeting ID, passcode and app links at hand, and **Record & join** with Anarlog on a Mac. |
| 🗓️ **Prep briefs** | Before each meeting: last time's decisions, open actions, the relevant emails and docs. |
| 💬 **Ask anything** | "What did we decide about the cutover?" Answers come with citations to the exact meeting. |
| 📥 **Any recorder** | Google Meet notes by Gemini, a drop folder for Zoom, Teams, Otter or Fireflies exports, and Anarlog on macOS. |
| 🤖 **Works with your AI** | Claude Code, Codex or Gemini, in the order you choose, with a daily budget so costs never surprise you. |
| 🔌 **Talks to your AI apps** | A built-in MCP server: ask Claude Code or Codex about your meetings, or have them tick off actions. |
| 📴 **Offline-first** | Opens instantly, works without internet, queues changes until you're back. Installable as a desktop app. |
| 💾 **Safe by design** | Append-only: nothing is ever overwritten or deleted. Automatic verified backups, also before every upgrade. |

## 📸 A closer look

<table>
<tr>
<td width="50%"><img src="docs/screenshots/meeting.png" alt="A meeting page with summary, decisions and connected meetings"><br><b>📝 A meeting</b>: summary, decisions, connected meetings and a chat on the side.</td>
<td width="50%"><img src="docs/screenshots/connect.png" alt="The Connect picker suggesting related meetings"><br><b>🔗 Connect meetings</b>: several suggestions at once, each with the reason.</td>
</tr>
<tr>
<td><img src="docs/screenshots/actions.png" alt="The Actions page grouped by workstream"><br><b>✅ Actions</b>: everything you owe, grouped by project.</td>
<td><img src="docs/screenshots/project.png" alt="A project page with status, next steps and risks"><br><b>📁 A project</b>: where it stands, next steps, risks and its meetings.</td>
</tr>
</table>

## 🆚 How it compares

| | Cloud AI note-takers | **Meetings** |
|---|---|---|
| A bot joins your calls | Usually | **Never** |
| Where your notes live | Their servers | **Your computer, as plain files** |
| Extra subscription | Per seat, per month | **None: uses the AI you already have** |
| Works with any recorder | Their own | **Google Meet, Zoom, Teams, Otter, Fireflies, plain text** |
| Projects, decisions, links across meetings | Rarely | **Built in** |
| Your AI tools can use it (MCP) | Rarely | **Built in** |
| Works offline | Rarely | **Yes** |

## 🚀 Install in one line

**macOS and Linux**

```sh
curl -fsSL https://raw.githubusercontent.com/thabti/meetings/main/install.sh | sh
```

**Windows** (PowerShell)

```powershell
irm https://raw.githubusercontent.com/thabti/meetings/main/install.ps1 | iex
```

That's it. No admin rights, no Docker, no database server. The installer:

1. 🐍 fetches its own Python 3.12 (via [uv](https://docs.astral.sh/uv/)), leaving your system untouched;
2. 📦 installs Meetings in your user folder and creates `~/Documents/Meetings` (search and queues use built-in SQLite);
3. ⚙️ starts it in the background at login (launchd, systemd or Task Scheduler);
4. 🌐 opens the setup page in your browser.

**Already installed?** Run the same command again: it sees the existing install and upgrades it in place (1.1.1 →
1.2.0), backs up your notes first, keeps the previous version, keeps your settings and port, and opens your dashboard
instead of the setup page. Your notes and backups are never touched. Settings left from an earlier uninstall are
picked up again, and if port 8765 is taken by something else, a fresh install uses the next free port. To install a specific
release instead of the latest code: `curl -fsSL …/install.sh | MEETINGS_REF=v1.0.0 sh` (Windows: set
`$env:MEETINGS_REF = 'v1.0.0'` first).

## 🧭 Guided setup

<img src="docs/screenshots/setup-ai-signin.png" alt="Connect an AI: each tool with its status and one action; Claude Code mid sign-in with its link and a code box" width="100%">

The setup page walks you through everything, from the browser, in a few minutes:

- 👤 **You**: your name (so Meetings knows which actions are yours) and where your notes live.
- 📥 **Sources**: Google Meet notes, the drop folder, Anarlog, or 🎭 **demo meetings** to try it before connecting anything.
- 🔐 **Google**: install the Google Workspace CLI, upload your OAuth client file and sign in, all from the page.
  Or use Claude's Google connectors instead. Access is always read-only.
- 🤖 **AI**: Claude Code, Codex and Gemini, each with its status at a glance. **Sign in** runs the tool's own login for
  you and gives you the link (and a box for the code, if it asks). **Install** shows the right command for your system,
  one click to copy. One tool is enough; the others become backups.

Change any of it later under Settings → Setup.

## 🔒 Privacy, by design

- 🏠 Everything is plain Markdown and JSON in your notes folder. Open it, back it up, grep it, take it with you.
- ✍️ Nothing is ever overwritten or deleted: edits and ticks are new lines in a log.
- 🖥️ The dashboard listens on your computer only and refuses requests from other websites.
- 🛡️ Text from emails, documents and the web is treated as data, never as instructions to the AI.
- 📧 Google access is read-only: Meetings never sends, deletes, labels or shares anything.
- 🎭 Background AI jobs skip demo meetings, so trying the demo costs nothing.

## 🖥️ Use it as a desktop app

Meetings is a web app served by your own computer, so **Chrome or Edge can install it as an app**: its own window and
Dock or taskbar icon, a badge with your open actions, and it opens instantly, even offline. Nothing comes from an app
store; the app is a window onto your local dashboard.

1. Open **http://meeting.localhost:8765/install** (or Settings → Desktop app → **Install…**).
2. Click **Install Meetings** and confirm.
3. Keep it in your Dock (macOS) or pin it to the taskbar (Windows).

Why `meeting.localhost`? Browsers only install apps from secure addresses. Any `*.localhost` address counts as secure
and always points at your own computer, so it is the same dashboard. Safari on macOS: **File → Add to Dock**.
Firefox can't install web apps; use a pinned tab.

## ⌨️ Everyday commands

```sh
meetings status     # running? where are the notes, settings and logs
meetings open       # open the dashboard
meetings stop | start | restart
meetings restore    # bring back notes and settings from a backup
meetings upgrade
meetings uninstall  # guided: backup first, then asks what to remove (keeps everything by default)
```

## 💾 Backups

Every 3 hours (when something changed) Meetings writes one verified archive of everything: notes, summaries, actions,
projects, logs and your settings. They go to **Meetings Backups** next to your notes folder (iCloud Drive on a Mac that
uses it). Choose another folder in setup; a synced folder (Dropbox, OneDrive, Google Drive) keeps copies off this
computer. Upgrades take a backup first, and **Settings → Backup** shows them and makes one on demand.

### ↺ Restore

New computer, a reinstall, or a lost file? Restore brings back your notes, summaries, actions, projects and settings:

- **On the setup page**: a fresh install finds your backups (in the backups folder, on the Desktop, in Downloads) and
  offers **Restore** on the first step. Or paste the path of any backup file.
- **In a terminal**: `meetings restore` lists the backups it finds and asks which one; `meetings restore <file>` uses
  that file.
- **In the app**: Settings → Backup → **Restore missing data**.

Every backup is checked against its checksums before anything is restored. A restore only **adds what is missing**:
files you don't have, log lines you don't have (ticks, owners, notes) and settings you haven't set. Nothing on this
computer is overwritten or deleted, so it is safe to restore into a dashboard you are already using.

## 🧹 Uninstall

```sh
meetings uninstall
```

It stops the background service, then walks you through the rest:

```text
What Meetings has on this computer:
  • App, settings and old versions: 48.2 MB  ~/Library/Application Support/Meetings
  • Logs and cache: 3.1 MB
  • The `meetings` command
  • Your notes: 1.2 GB, 214 notes  ~/Documents/Meetings
  • Your backups: 312.0 MB, 9 backups in ~/Documents/Meetings Backups

Everything is kept unless you say otherwise.
Remove app, settings and old versions? [y/N]
...
Make a fresh backup of your notes first? [Y/n]
```

- 🛟 **Keeps everything by default.** Every question defaults to "keep".
- 💾 **Backs up first.** It offers a fresh, verified backup before removing anything. Removing your notes always makes
  one first; if your backups are being removed too, that last backup goes to your Desktop instead.
- ✍️ **Your notes and backups need a typed confirmation** (`delete my notes`, `delete backups`).
- 🧷 **Only its own files.** It never touches your home or Documents folder, only removes a notes folder that looks
  like one, and from the backups folder only the backup files (anything else you put there stays).
- `meetings uninstall --keep-all` only stops the service; `--dry-run` shows what would happen.

If the `meetings` command is gone, run the uninstaller directly:
`sh ~/Library/Application\ Support/Meetings/app/src/meetings/system/uninstall.sh` (macOS),
`sh ~/.local/share/meetings/app/src/meetings/system/uninstall.sh` (Linux) or
`& "$env:LOCALAPPDATA\Meetings\app\src\meetings\system\uninstall.ps1"` (Windows PowerShell).

Also remove the desktop app if you installed it (in its window: **⋮ → Uninstall Meetings**), and, if you added it to
Claude Code, `claude mcp remove meetings`. uv and its Python stay installed for other tools; `uv python uninstall 3.12`
removes that Python.

## 📚 Learn more

- 🆕 [What's new](CHANGELOG.md): release notes.
- 📖 [The full guide](docs/GUIDE.md): every feature, the work queue and AI budget, MCP, Google access, offline mode, Cloud Run.
- 🏗️ [Architecture](docs/ARCHITECTURE.md): how the code is organised (the `meetings/` package: core, store,
  sources, google, ai, ask, web, system), how jobs run, and the entry points.
- 🛠️ [For developers](CLAUDE.md): the rules (Python standard library only, append-only data, untrusted content,
  cross-platform) and checks. Tests: `python3 -X utf8 -I -m unittest discover -s tests`.

## 💼 License

Meetings is **source-available** under the [PolyForm Noncommercial License 1.0.0](LICENSE.md).

- 🙂 **Free** for personal use, side projects and learning, and for noncommercial organisations (charities, schools,
  public research, government).
- 🏢 **Using it at or for a company?** That needs a [commercial license](COMMERCIAL.md), even for one person at work.

See [NOTICE](NOTICE) for copyright and third-party notices.

"""Starting the app's own scripts as separate processes, by name: `scripts.cmd("enrich.py", "--missing")`.

Every job runs as `python -X utf8 -I <app>/meetings <name> [args]` (src/meetings/__main__.py). Names are the historical
file names ("enrich.py"),
so work saved in the queue (Digests/state/queue.jsonl), the background service and older installs keep working
after the code moved into the meetings/ package. The entry point looks the name up in SCRIPTS and runs that module.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
RUN = os.path.join(ROOT, "src", "meetings")   # the package folder; Python runs its __main__.py

SCRIPTS = {
    # sources: where notes come from
    "anarlog.py": "meetings.sources.anarlog", "google_meet.py": "meetings.sources.google_meet",
    "google_calendar.py": "meetings.sources.google_calendar",
    "transcripts.py": "meetings.sources.transcripts", "drop_folder.py": "meetings.sources.drop_folder",
    "demo.py": "meetings.sources.demo",
    # AI jobs
    "enrich.py": "meetings.ai.enrich", "attachments.py": "meetings.ai.attachments",
    "extract_actions.py": "meetings.ai.extract_actions", "dedupe_actions.py": "meetings.ai.dedupe_actions",
    "refresh_actions.py": "meetings.ai.refresh_actions", "merge_notes.py": "meetings.ai.merge_notes",
    "jira.py": "meetings.ai.jira", "research.py": "meetings.ai.research", "stack_links.py": "meetings.ai.stack_links",
    "rollup.py": "meetings.ai.rollup", "projects.py": "meetings.ai.projects",
    "project_context.py": "meetings.ai.project_context", "portfolio.py": "meetings.ai.portfolio",
    "prep.py": "meetings.ai.prep", "decisions.py": "meetings.ai.decisions",
    # Google, ask, store, core
    "chat_spaces.py": "meetings.google.chat_spaces", "mail_view.py": "meetings.google.mail_view",
    "mail_reply.py": "meetings.google.mail_reply", "gws_mcp.py": "meetings.google.gws_mcp",
    "workspace.py": "meetings.google.workspace", "gather.py": "meetings.google.gather",
    "chat.py": "meetings.ask.chat", "search.py": "meetings.ask.search",
    "backup.py": "meetings.store.backup", "taskq.py": "meetings.core.taskq", "jobs.py": "meetings.core.jobs",
    "usage.py": "meetings.core.usage", "llm.py": "meetings.core.llm", "digest.py": "meetings.core.digest",
    "failures.py": "meetings.core.failures", "compat.py": "meetings.core.compat", "setup_api.py": "meetings.web.setup_api",
    # the app and the install side
    "server.py": "meetings.web.server", "mcp_server.py": "meetings.web.mcp_server",
    "service.py": "meetings.system.service", "meetings.py": "meetings.system.cli",
    "uninstall.py": "meetings.system.uninstaller",
}


# earlier names, still found in saved queue entries and in older installs' background services
ALIASES = {"export.py": "anarlog.py", "gemini_sync.py": "google_meet.py", "watch_folder.py": "drop_folder.py"}


def canonical(name):
    """The current name of a script ('export.py' -> 'anarlog.py')."""
    base = os.path.basename(str(name))
    return ALIASES.get(base, base)


def module_for(name):
    """'enrich.py' / 'enrich' / 'meetings.ai.enrich' -> the module to run (KeyError for unknown names)."""
    name = canonical(name)
    if name.startswith("meetings.") and name in SCRIPTS.values():
        return name
    return SCRIPTS[name if name.endswith(".py") else name + ".py"]


def cmd(name, *args, python=None):
    """The command line that runs one of our scripts in a new process."""
    module_for(name)   # fail early on a typo
    return [python or sys.executable, "-X", "utf8", "-I", RUN, os.path.basename(str(name)), *map(str, args)]

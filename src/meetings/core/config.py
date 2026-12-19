"""Settings live in config.json (see paths.CONFIG; written by the setup page). See config.example.json."""
import json
import os

from meetings.core import paths

_DEFAULTS = {"me": "", "ignored_calendars": [], "hidden_titles": ["Welcome to Anarlog", "Untitled note"], "llm_order": "claude,antigravity,codex", "port": 8765}


def load():
    cfg = dict(_DEFAULTS)
    try:
        with open(paths.CONFIG, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


CFG = load()
ME = os.environ.get("MEETINGS_ME") or CFG["me"]


def hidden(title):
    """Notes with these titles (case-insensitive) are hidden from the dashboard, summaries and MCP."""
    return (title or "").strip().lower() in {t.strip().lower() for t in CFG.get("hidden_titles", [])}

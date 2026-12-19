"""Where Meetings keeps things on macOS, Linux and Windows. Every module asks here instead of hard-coding paths.

    APP_HOME   settings (config.json) and the app's own state        MEETINGS_HOME
    NOTES      your meeting notes and everything derived from them   MEETING_NOTES_DIR or config "data_dir"
    CACHE      throw-away work folders, previews                     MEETINGS_CACHE
    LOGS       log files                                             MEETING_LOG_DIR

macOS   ~/Library/Application Support/Meetings, ~/Library/Caches/Meetings, ~/Library/Logs/Meetings
Linux   $XDG_DATA_HOME/meetings (~/.local/share), $XDG_CACHE_HOME/meetings, $XDG_STATE_HOME/meetings/logs
Windows %LOCALAPPDATA%\\Meetings, ...\\Meetings\\Cache, ...\\Meetings\\Logs
Notes default to ~/Documents/Meetings on every system. A config.json next to the code (a git checkout) wins over
APP_HOME/config.json, so developers can run from the repo.
"""
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # the app folder (repo root)
PLATFORM = "mac" if sys.platform == "darwin" else "windows" if os.name == "nt" else "linux"
HOME = os.path.expanduser("~")


def _env(name):
    v = os.environ.get(name, "").strip()
    return os.path.abspath(os.path.expanduser(v)) if v else ""


def _defaults():
    if PLATFORM == "mac":
        lib = os.path.join(HOME, "Library")
        return (os.path.join(lib, "Application Support", "Meetings"), os.path.join(lib, "Caches", "Meetings"),
                os.path.join(lib, "Logs", "Meetings"))
    if PLATFORM == "windows":
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local"), "Meetings")
        return base, os.path.join(base, "Cache"), os.path.join(base, "Logs")
    xdg = lambda var, d: os.environ.get(var) or os.path.join(HOME, *d)  # noqa: E731
    return (os.path.join(xdg("XDG_DATA_HOME", (".local", "share")), "meetings"),
            os.path.join(xdg("XDG_CACHE_HOME", (".cache",)), "meetings"),
            os.path.join(xdg("XDG_STATE_HOME", (".local", "state")), "meetings", "logs"))


_app, _cache, _logs = _defaults()
APP_HOME = _env("MEETINGS_HOME") or _app
CACHE = _env("MEETINGS_CACHE") or _cache
LOGS = _env("MEETING_LOG_DIR") or _logs
CONFIG = _env("MEETINGS_CONFIG") or next(
    (p for p in (os.path.join(HERE, "config.json"), os.path.join(APP_HOME, "config.json")) if os.path.exists(p)),
    os.path.join(APP_HOME, "config.json"))


def _config_data_dir():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return str(json.load(f).get("data_dir") or "")
    except (OSError, ValueError, AttributeError):
        return ""


NOTES = _env("MEETING_NOTES_DIR") or (os.path.abspath(os.path.expanduser(_config_data_dir())) if _config_data_dir()
                                       else os.path.join(HOME, "Documents", "Meetings"))


def app_version():
    """The release this code is (meetings/VERSION), e.g. "1.1.0"."""
    try:
        with open(os.path.join(HERE, "src", "meetings", "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return "dev"


def cache(*parts):
    """A folder under CACHE, created on first use."""
    p = os.path.join(CACHE, *parts)
    os.makedirs(p, exist_ok=True)
    return p


def log(name):
    """A log file path under LOGS (the folder is created)."""
    os.makedirs(LOGS, exist_ok=True)
    return os.path.join(LOGS, name)


def which(name, env=None):
    """A command-line tool: $env override, then PATH, then the usual install folders. '' when not found."""
    if env and os.environ.get(env):
        p = os.environ[env]
        return p if os.path.isfile(p) or shutil.which(p) else ""   # an override that points nowhere = not installed
    exe = shutil.which(name)
    if exe:
        return exe
    extra = [os.path.join(HOME, ".local", "bin"), "/opt/homebrew/bin", "/usr/local/bin",
             os.path.join(HOME, ".npm-global", "bin"), os.path.join(HOME, ".claude", "local")]
    if PLATFORM == "windows":
        extra += [os.path.join(os.environ.get("APPDATA", ""), "npm"), os.path.join(HOME, ".local", "bin")]
    for d in extra:
        for suffix in ((".exe", ".cmd", "") if PLATFORM == "windows" else ("",)):
            p = os.path.join(d, name + suffix)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return ""


def tool(name, env):
    """Like which(), but returns the bare name when not found, so a call fails with a clear 'not found'."""
    return which(name, env) or name

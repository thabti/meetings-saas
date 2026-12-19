"""Bring-your-own API keys (OpenRouter, Anthropic, OpenAI) for text-only AI work (llm.run_json).

Stored privately in APP_HOME/keys.jsonl (file mode 0600), append-only: each save or removal is a new line and the
newest line per provider wins (a removal is {"key": null}). Environment variables win over the file. Keys never go
to the page: it only gets `masked()`.
"""
import datetime as dt
import json
import os

from meetings.core import paths

PATH = os.path.join(paths.APP_HOME, "keys.jsonl")

# provider -> what the page shows, the env variable, the default model, where to get a key, the expected key prefix
API = {
    "openrouter": {"name": "OpenRouter", "env": "OPENROUTER_API_KEY", "model": "openrouter/auto",
                   "url": "https://openrouter.ai/keys", "prefix": "sk-or-",
                   "about": "One key for hundreds of models (Claude, GPT, Gemini, Llama…), billed by OpenRouter."},
    "anthropic": {"name": "Claude API", "env": "ANTHROPIC_API_KEY", "model": "claude-opus-5-5",
                  "url": "https://platform.claude.com/settings/keys", "prefix": "sk-ant-",
                  "about": "Your own Anthropic API key, billed per use by Anthropic."},
    "openai": {"name": "OpenAI API", "env": "OPENAI_API_KEY", "model": "gpt-5",
               "url": "https://platform.openai.com/api-keys", "prefix": "sk-",
               "about": "Your own OpenAI API key, billed per use by OpenAI."},
}
MAX_KEY = 400
MAX_MODEL = 120


def _rows():
    out = {}
    try:
        with open(PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("provider") in API:
                    out[r["provider"]] = r
    except OSError:
        pass
    return out


def get(provider):
    """(key, model, source) for a provider; key is None when there is none. source: 'env', 'saved' or ''."""
    info = API[provider]
    row = _rows().get(provider) or {}
    model = row.get("model") if isinstance(row.get("model"), str) and row.get("model") else info["model"]
    env = (os.environ.get(info["env"]) or "").strip()
    if env:
        return env, model, "env"
    key = row.get("key")
    return (key, model, "saved") if isinstance(key, str) and key else (None, model, "")


def has(provider):
    return provider in API and get(provider)[0] is not None


def mask(key):
    key = str(key or "")
    return (key[:6] + "…" + key[-4:]) if len(key) > 14 else "…" + key[-2:] if key else ""


def masked(provider):
    """What the page may see: never the key itself."""
    key, model, source = get(provider)
    info = API[provider]
    return {"provider": provider, "name": info["name"], "configured": key is not None, "source": source,
            "masked": mask(key), "model": model, "default_model": info["model"], "env": info["env"],
            "keys_url": info["url"], "about": info["about"]}


def check(provider, key=None, model=None):
    """Validate input before saving: returns an error text or None."""
    if provider not in API:
        return f"unknown provider (known: {', '.join(API)})"
    if key is not None:
        if not isinstance(key, str) or not key.strip():
            return "Paste the API key."
        k = key.strip()
        if len(k) > MAX_KEY or any(c.isspace() for c in k):
            return "That doesn't look like an API key (it has spaces or is far too long)."
        if not k.startswith(API[provider]["prefix"]):
            return f"{API[provider]['name']} keys start with “{API[provider]['prefix']}”. Check you copied the right one."
    if model is not None and (not isinstance(model, str) or len(model) > MAX_MODEL or any(c.isspace() for c in model.strip())):
        return "The model name can't contain spaces."
    return None


def save(provider, key=None, model=None, clear=False):
    """Append a new line (never rewrites the file). key=None keeps the saved key (e.g. only the model changes)."""
    row = _rows().get(provider) or {}
    new = {"provider": provider, "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "key": None if clear else (key.strip() if key else row.get("key")),
           "model": (model.strip() if isinstance(model, str) and model.strip() else row.get("model"))}
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    fd = os.open(PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(new) + "\n")
    try:
        os.chmod(PATH, 0o600)
    except OSError:
        pass
    return masked(provider)

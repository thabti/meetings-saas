"""Dashboard-created projects. Replay all instance logs in timestamp order."""
import datetime as dt
import glob
import json
import os

from meetings.store import briefs
from meetings.store import categories

STATE = briefs.STATE
LOG = os.path.join(STATE, "user_projects" + (f"-{briefs.INSTANCE}" if briefs.INSTANCE else "") + ".jsonl")


def load():
    events = []
    for path in sorted(glob.glob(os.path.join(STATE, "user_projects*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if isinstance(row.get("name"), str) and row.get("ts") and row.get("op") in ("create", "edit", "archive"):
                        events.append(row)
                except (ValueError, AttributeError):
                    continue
    out = {}
    for row in sorted(events, key=lambda r: str(r.get("ts", ""))):
        key = row["name"].lower()
        if row["op"] == "create":
            out[key] = dict(name=row["name"], created=row["ts"], archived=False,
                            description="", keywords=[], category="")
        if key in out:
            if row["op"] == "archive":
                out[key]["archived"] = True
            else:
                out[key].update({k: row[k] for k in ("description", "keywords", "category") if k in row})
    return out


def write(op, body, existing=(), *, by="dashboard"):
    """Caller serializes validation and append. Edits contain only changed fields."""
    name = body.get("name")
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 80 or not name.strip().isprintable():
        raise ValueError("Use 2–80 printable characters for the name.")
    name = name.strip()
    current = load().get(name.lower())
    fields = {}
    if op == "create":
        if current or any(name.lower() in [n.lower() for n in [p["name"], *p.get("aliases", [])]] for p in existing):
            raise ValueError("This project name or alias is already in use.")
    elif op in ("archive", "edit") and current and not current["archived"]:
        name = current["name"]
    else:
        raise ValueError("Unknown or archived user project.")
    if op == "create" or (op == "edit" and "category" in body):
        category = body.get("category", "")
        if not isinstance(category, str) or len(category) > 80:
            raise ValueError("Invalid category.")
        fields["category"] = category.strip()
    if op == "create" or (op == "edit" and "description" in body):
        desc = body.get("description", "")
        if not isinstance(desc, str) or len(desc) > 4000:
            raise ValueError("Description must be at most 4000 characters.")
        fields["description"] = desc.strip()
    if op == "create" or (op == "edit" and "keywords" in body):
        terms = body.get("keywords", [])
        if not isinstance(terms, list) or len(terms) > 12 or any(
                not isinstance(t, str) or len(t) > 40 for t in terms):
            raise ValueError("Use up to 12 search terms of at most 40 characters each.")
        fields["keywords"] = [t.strip() for t in terms if t.strip()]
    if op in ("create", "edit") and "new_category" in body:
        fields["category"] = categories.write("add", body["new_category"])
    event = dict(op=op, name=name, by=by, ts=dt.datetime.now().astimezone().isoformat(), **fields)
    os.makedirs(STATE, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")
    if "description" in fields:
        briefs.set(name, fields["description"])
    return name


def merge(ai_projects, user):
    """Prefer exact names over aliases. Keep the user's stable key for edits and jobs."""
    out = [dict(p) for p in ai_projects]
    names = {p["name"].lower(): p for p in out}
    aliases = {a.lower(): p for p in out for a in p.get("aliases", [])}
    # Reserve exact matches before assigning aliases, even if two AI rows share a term.
    claimed = {id(p) for key, p in names.items() if key in user}
    hidden = set()
    for key, u in user.items():
        p = names.get(key)
        if p is None and key in aliases and id(aliases[key]) not in claimed:
            p = aliases[key]
            claimed.add(id(p))
        if u["archived"]:
            if p is not None:
                hidden.add(id(p))
            continue
        if p is None:
            p = dict(name=u["name"], category=u["category"], stage="discovery",
                     status="unknown", lead="", summary=u["description"][:300], meetings=[],
                     portfolio=[], next_steps=[], risks=[], open_questions=[])
            out.append(p)
        elif u["category"]:
            if "ai" in p:
                p["ai"]["category"] = u["category"]
            if not p.get("manual", {}).get("category"):
                p["category"] = u["category"]
        terms = {}
        for term in [*p.get("aliases", []), *u["keywords"]]:
            terms.setdefault(term.lower(), term)
        p.update(user_created=True, user_name=u["name"], description=u["description"],
                 keywords=u["keywords"], aliases=list(terms.values()))
    return [p for p in out if id(p) not in hidden]

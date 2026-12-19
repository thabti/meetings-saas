"""One name per person, whatever the source calls them (pure: tested).

Attendees, action owners, decision stakeholders and dependency owners spell people differently: "Priya R Nair",
"Priya Nair", "priya.nair@x", "Priya". The dashboard groups them under one canonical name so the People view,
the Decision inbox and the Daily Brief point at the same person. No AI: names are matched on first + last word
(middle initials ignored), and a first name alone folds into the one full name that starts with it.
config.json "people_aliases" ({"Canonical Name": ["alias", ...]}) settles what the rules can't.
"""
import re

GENERIC = re.compile(r"^(the|team|all|everyone|both|we|us|tbd|unknown|n/?a|none|others?|group|attendees|participants)\b", re.I)


def norm(s):
    s = str(s or "").strip()
    if "@" in s:   # marco.rossi@x -> marco rossi
        s = " ".join(re.split(r"[._-]+", s.split("@")[0]))
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", s)   # "Priya R Nair (Ops/EU2)" -> "Priya R Nair"
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s'-]", " ", s.lower())).strip()


def _core(k):
    """first + last word, single letters (middle initials) dropped: "priya r nair" -> "priya nair"."""
    w = [x for x in k.split() if len(x) > 1]
    return " ".join([w[0], w[-1]]) if len(w) >= 2 else (w[0] if w else "")


def _joined(k):
    """first word + the rest without spaces: "lena van dyk" and "lena vandyk" -> "lena vandyk"."""
    w = [x for x in k.split() if len(x) > 1]
    return w[0] + " " + "".join(w[1:]).replace("-", "").replace("'", "") if len(w) >= 2 else ""


def split_names(s):
    """An owner field can name several people: "Marco, Alex & Lena" / "Sam and Jo"."""
    return [p.strip() for p in re.split(r",|&|/|;|\band\b", str(s or "")) if p.strip()]


def registry(mentions, aliases=None):
    """mentions: [(name, weight)]. Returns [{"name", "aliases": [normalised spellings], "n"}], most mentioned first."""
    groups = {}   # core -> {"n", "spell": {original: weight}, "keys": set()}
    for name, w in mentions:
        name = str(name or "").strip()
        k = norm(name)
        if len(k) < 2 or GENERIC.match(k) or len(k) > 60:
            continue
        c = _core(k)
        g = groups.setdefault(c, {"n": 0, "spell": {}, "keys": set()})
        g["n"] += w
        g["keys"].add(k)
        disp = name if "@" not in name else " ".join(x.capitalize() for x in k.split())
        g["spell"][disp] = g["spell"].get(disp, 0) + w
    # the same name written with or without spaces ("Van Dyk" / "Vandyk") is one person
    by_j = {}
    for c in list(groups):
        js = {_joined(k) for k in groups[c]["keys"]} - {""}
        hit = next((by_j[j] for j in js if by_j.get(j) in groups and by_j[j] != c), None)
        if hit:
            g, f = groups.pop(c), groups[hit]
            f["n"] += g["n"]
            f["keys"] |= g["keys"]
            for sp, n in g["spell"].items():
                f["spell"][sp] = f["spell"].get(sp, 0) + n
        for j in js:
            by_j.setdefault(j, hit or c)
    # a first name alone joins the one full name that starts with it ("Marco" -> "Marco Rossi")
    for c in [c for c in groups if " " not in c]:
        full = [f for f in groups if f.startswith(c + " ")] or [   # "dwhitfield" (an email address) -> "dana whitfield"
            f for f in groups if " " in f and len(c) > 4 and f[0] + f.split()[-1] == c]
        if len(full) == 1:
            g, f = groups.pop(c), groups[full[0]]
            f["n"] += g["n"]
            f["keys"] |= g["keys"]   # its spelling ("Marco") is not a display candidate
    # config: explicit aliases win
    for canon, al in (aliases or {}).items():
        c = _core(norm(canon))
        tgt = groups.setdefault(c, {"n": 0, "spell": {canon: 1}, "keys": set()})
        tgt["spell"][canon] = tgt["spell"].get(canon, 0) + 10 ** 6
        tgt["keys"].add(norm(canon))
        for a in al if isinstance(al, list) else []:
            ac = _core(norm(a))
            if ac in groups and ac != c:
                g = groups.pop(ac)
                tgt["n"] += g["n"]
                tgt["keys"] |= g["keys"]
            tgt["keys"].add(norm(a))
    out = []
    for c, g in groups.items():
        # display: the most used spelling; ties go to the longer, properly capitalised one
        name = max(g["spell"].items(), key=lambda kv: (kv[1], kv[0] != kv[0].lower(), len(kv[0])))[0] if g["spell"] else c.title()
        w = c.split()
        extra = {w[0][0] + w[-1]} if len(w) >= 2 else set()   # "dwhitfield" (from an email address) = Dana Whitfield
        out.append({"name": name, "aliases": sorted(g["keys"] | {c} | extra), "n": g["n"]})
    return sorted(out, key=lambda p: (-p["n"], p["name"]))


def resolver(reg):
    """name -> canonical name (the input itself when unknown)."""
    idx = {}
    for p in reg:
        for a in p["aliases"]:
            idx.setdefault(a, p["name"])
        idx.setdefault(_core(norm(p["name"])), p["name"])

    first = {}   # first name -> the one person who has it (None when several do)
    for p in reg:
        f = _core(norm(p["name"])).split(" ")[0]
        first[f] = None if f in first else p["name"]

    def canon(name):
        k = norm(name)
        hit = idx.get(k) or idx.get(_core(k)) or (first.get(k) if " " not in k else None)
        # never trade a full name for a shorter one ("Dana Whitfield" stays, even if only "dwhitfield" is known)
        words = lambda x: len([w for w in norm(x).split() if len(w) > 1])  # noqa: E731 - middle initials don't count
        return hit if hit and words(hit) >= words(k) else str(name or "").strip()
    return canon

"""Semantic embeddings, hybrid vector+FTS search, auto-linking, and Knowledge Graph / Mind Map engine."""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Any

import httpx

from saas.config import Settings
from saas.crypto import SecretBox
from saas.db import Database


LOCAL_DIM = 192
STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "were", "will", "would",
    "there", "their", "about", "which", "when", "what", "your", "into", "more", "some",
    "could", "should", "been", "being", "they", "them", "then", "than", "also", "just",
    "like", "very", "meeting", "notes", "call", "sync", "team", "today", "week",
}


def _meeting_text(m: dict[str, Any]) -> str:
    decs = m.get("decisions") or []
    dec_txt = " ".join(str(d) for d in decs if d)
    parts = [
        str(m.get("title") or ""),
        str(m.get("title") or ""),  # boost title weight
        str(m.get("summary_md") or ""),
        dec_txt,
        str(m.get("transcript_text") or "")[:4000],
    ]
    return "\n".join(p for p in parts if p).strip()


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:32]


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [round(v / norm, 6) for v in vec]


def local_embed(text: str, dim: int = LOCAL_DIM) -> list[float]:
    """Fast, deterministic semantic-hashing vector (word stems + bigrams + char 4-grams).
    Works offline with zero external API keys and gives strong topic/phrase cosine similarity.
    """
    vec = [0.0] * dim
    tokens = [
        t for t in re.findall(r"[a-z0-9]{2,}", (text or "").lower())
        if t not in STOPWORDS
    ]
    if not tokens:
        return vec

    counts = Counter(tokens)
    for tok, cnt in counts.items():
        w = 1.0 + math.log(cnt)
        # Word + stem (first 5 chars)
        for feat, mult in ((f"w:{tok}", 1.4), (f"s:{tok[:5]}", 0.9)):
            h = int(hashlib.blake2b(feat.encode(), digest_size=8).hexdigest(), 16)
            idx = h % dim
            sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
            vec[idx] += sign * w * mult
        # Character 4-grams for fuzzy/morphological matching
        if len(tok) >= 5:
            for i in range(min(len(tok) - 3, 6)):
                gram = tok[i : i + 4]
                h = int(hashlib.blake2b(f"g:{gram}".encode(), digest_size=8).hexdigest(), 16)
                vec[h % dim] += (1.0 if ((h >> 8) & 1) == 0 else -1.0) * 0.35 * w

    # Word bigrams capture concepts like "pricing model", "neon migration", "enterprise tier"
    for i in range(min(len(tokens) - 1, 200)):
        bg = f"b:{tokens[i]}_{tokens[i + 1]}"
        h = int(hashlib.blake2b(bg.encode(), digest_size=8).hexdigest(), 16)
        vec[h % dim] += (1.0 if ((h >> 12) & 1) == 0 else -1.0) * 1.1

    return _normalize(vec)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def _try_neural_embed(
    db: Database, box: SecretBox, cfg: Settings, user: dict[str, Any], text: str
) -> tuple[list[float], str, str] | None:
    """Attempt OpenAI or Gemini neural embeddings if the user/platform has a key configured."""
    creds = {r["provider"]: r for r in db.list_ai_credentials(user["id"])}
    use_plat = (user.get("settings") or {}).get("use_platform_ai", True)

    # 1. OpenAI text-embedding-3-small (256-dim)
    oa_key = None
    if "openai" in creds:
        oa_key = box.decrypt(creds["openai"]["secret_enc"])
    elif use_plat and cfg.platform_openai_api_key:
        oa_key = cfg.platform_openai_api_key
    if oa_key:
        try:
            r = httpx.post(
                "https://api.openai.com/v1/embeddings",
                headers={"Authorization": f"Bearer {oa_key}", "Content-Type": "application/json"},
                json={"model": "text-embedding-3-small", "input": text[:6000], "dimensions": 256},
                timeout=10.0,
            )
            if r.status_code == 200:
                vec = r.json()["data"][0]["embedding"]
                return _normalize([float(x) for x in vec]), "openai", "text-embedding-3-small"
        except Exception:
            pass

    # 2. Google Gemini text-embedding-004
    gm_key = None
    if "gemini" in creds:
        gm_key = box.decrypt(creds["gemini"]["secret_enc"])
    elif use_plat and cfg.platform_gemini_api_key:
        gm_key = cfg.platform_gemini_api_key
    if gm_key:
        try:
            r = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/text-embedding-004:embedContent?key={gm_key}",
                json={"content": {"parts": [{"text": text[:6000]}]}, "outputDimensionality": 256},
                timeout=10.0,
            )
            if r.status_code == 200:
                vec = r.json()["embedding"]["values"]
                return _normalize([float(x) for x in vec]), "gemini", "text-embedding-004"
        except Exception:
            pass

    return None


def embed_text(
    db: Database,
    box: SecretBox,
    cfg: Settings,
    user: dict[str, Any],
    text: str,
    *,
    allow_remote: bool = True,
) -> tuple[list[float], str, str]:
    if allow_remote:
        neural = _try_neural_embed(db, box, cfg, user, text)
        if neural:
            return neural
    return local_embed(text), "local-semantic", "semantic-hash-192"


def ensure_meeting_embeddings(
    db: Database,
    box: SecretBox,
    cfg: Settings,
    user: dict[str, Any],
    meetings: list[dict[str, Any]],
    *,
    allow_remote: bool = False,
) -> dict[str, dict[str, Any]]:
    """Ensure every meeting has an up-to-date embedding in Neon PostgreSQL."""
    existing = db.list_meeting_embeddings(user["id"])
    for m in meetings:
        mid = m["id"]
        txt = _meeting_text(m)
        ch = _content_hash(txt)
        cur = existing.get(mid)
        if cur and cur.get("content_hash") == ch and cur.get("vector"):
            continue
        vec, prov, mod = embed_text(db, box, cfg, user, txt, allow_remote=allow_remote)
        db.upsert_meeting_embedding(user["id"], mid, vec, provider=prov, model=mod, content_hash=ch)
        existing[mid] = {"meeting_id": mid, "provider": prov, "model": mod, "content_hash": ch, "vector": vec}
    return existing


def hybrid_search(
    db: Database,
    box: SecretBox,
    cfg: Settings,
    user: dict[str, Any],
    query: str,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Hybrid search combining PostgreSQL FTS + semantic vector cosine similarity."""
    q = (query or "").strip()
    if not q:
        return []

    fts_rows = db.search_meetings(user["id"], q, limit=limit)
    all_meetings = db.list_meetings(user["id"], limit=200)
    if not all_meetings:
        return []

    embs = ensure_meeting_embeddings(db, box, cfg, user, all_meetings, allow_remote=False)

    # Check if embeddings are neural or local so query vector uses matching space
    sample = next(iter(embs.values()), None)
    use_remote_q = bool(sample and sample.get("provider") in ("openai", "gemini"))
    q_vec, _, _ = embed_text(db, box, cfg, user, q, allow_remote=use_remote_q)

    fts_rank: dict[str, float] = {}
    for idx, r in enumerate(fts_rows):
        fts_rank[r["id"]] = max(0.35, 1.0 - idx * 0.08)

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for m in all_meetings:
        mid = m["id"]
        emb = embs.get(mid)
        m_vec = emb.get("vector") if emb else None
        sem = cosine_similarity(q_vec, m_vec) if (m_vec and len(m_vec) == len(q_vec)) else 0.0
        kw = fts_rank.get(mid, 0.0)
        score = kw * 0.62 + max(0.0, sem) * 0.58
        if score >= 0.14 or kw > 0:
            mode = "hybrid" if (kw > 0 and sem >= 0.18) else ("keyword" if kw > 0 else "semantic")
            scored.append((score, mode, m))

    scored.sort(key=lambda x: -x[0])
    out: list[dict[str, Any]] = []
    for score, mode, m in scored[:limit]:
        snippet = (m.get("summary_md") or m.get("transcript_text") or "")[:240]
        out.append({
            **m,
            "kind": "note",
            "meeting_id": m["id"],
            "date": str(m.get("meeting_date") or "")[:10],
            "snippet": snippet,
            "score": round(score, 3),
            "match_mode": mode,
        })
    return out


def semantic_link_suggestions(
    db: Database,
    box: SecretBox,
    cfg: Settings,
    user: dict[str, Any],
    meeting_id: str,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Suggest semantically related meetings with similarity score and shared attendee signals."""
    meetings = db.list_meetings(user["id"], limit=200)
    target = next((m for m in meetings if m["id"] == meeting_id), None)
    if not target:
        return []

    embs = ensure_meeting_embeddings(db, box, cfg, user, meetings, allow_remote=False)
    t_vec = (embs.get(meeting_id) or {}).get("vector") or []
    t_people = {str(p).lower() for p in (target.get("attendees") or []) if p}

    scored: list[tuple[float, dict[str, Any]]] = []
    for m in meetings:
        if m["id"] == meeting_id:
            continue
        m_vec = (embs.get(m["id"]) or {}).get("vector") or []
        sim = cosine_similarity(t_vec, m_vec) if len(t_vec) == len(m_vec) else 0.0
        m_people = {str(p).lower() for p in (m.get("attendees") or []) if p}
        shared = len(t_people & m_people)
        total_score = max(0.0, sim) + min(0.25, shared * 0.08)
        reasons = []
        if sim >= 0.15:
            reasons.append(f"{int(round(sim * 100))}% topic match")
        if shared > 0:
            reasons.append(f"{shared} shared attendee{'s' if shared != 1 else ''}")
        scored.append((
            total_score,
            {
                "kind": "note",
                "id": m["id"],
                "title": m["title"],
                "date": str(m.get("meeting_date") or "")[:10],
                "similarity": round(max(0.0, sim), 3),
                "reason": " · ".join(reasons) or "Recent meeting",
            },
        ))

    scored.sort(key=lambda x: -x[0])
    return [item for _, item in scored[:limit]]


def build_knowledge_graph(
    db: Database,
    box: SecretBox,
    cfg: Settings,
    user: dict[str, Any],
) -> dict[str, Any]:
    """Build an interactive Knowledge Graph / Mind Map payload:
    Projects <-> Meetings <-> People <-> Decisions + Semantic Similarity Links.
    """
    uid = user["id"]
    meetings = db.list_meetings(uid, limit=80)
    projects = [p for p in db.list_projects(uid) if not (p.get("summary") or {}).get("archived")]
    mp_rows = db.list_meeting_projects(uid)
    links_rows = db.list_meeting_links(uid)
    actions = db.list_actions(uid, include_done=False)

    embs = ensure_meeting_embeddings(db, box, cfg, user, meetings, allow_remote=False)

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    node_ids: set[str] = set()

    def add_node(nid: str, kind: str, label: str, **extra: Any) -> None:
        if nid not in node_ids:
            node_ids.add(nid)
            nodes.append({"id": nid, "kind": kind, "label": label, **extra})

    # 1. Project hub nodes
    proj_by_id = {p["id"]: p for p in projects}
    for p in projects:
        add_node(
            f"proj:{p['id']}",
            "project",
            p["name"],
            ref_id=p["name"],
            color=p.get("color") or "#b4593c",
            sub=p.get("description") or (p.get("summary") or {}).get("category") or "Project",
            weight=16 + int(p.get("meeting_count") or 0) * 2,
        )

    # 2. Meeting nodes + Decision nodes + People counts
    people_meetings: dict[str, list[str]] = {}
    open_actions_by_meeting: Counter[str] = Counter(a["meeting_id"] for a in actions if a.get("meeting_id"))

    for m in meetings:
        mid = m["id"]
        mnid = f"mtg:{mid}"
        decs = [d for d in (m.get("decisions") or []) if isinstance(d, str) and d.strip()]
        add_node(
            mnid,
            "meeting",
            m["title"],
            ref_id=mid,
            date=str(m.get("meeting_date") or "")[:10],
            sub=f"{str(m.get('meeting_date') or '')[:10]} · {open_actions_by_meeting[mid]} open actions",
            decisions_count=len(decs),
            actions_count=open_actions_by_meeting[mid],
            weight=12 + min(8, len(decs) * 2 + open_actions_by_meeting[mid]),
        )
        for idx, d in enumerate(decs[:2]):
            dnid = f"dec:{mid[:8]}:{idx}"
            add_node(dnid, "decision", d[:70], ref_id=mid, sub=f"From {m['title']}", weight=8)
            edges.append({"source": mnid, "target": dnid, "kind": "decision", "label": "decided"})

        for p in (m.get("attendees") or []):
            pname = str(p.get("name") or p.get("email") if isinstance(p, dict) else p).strip()
            if pname:
                people_meetings.setdefault(pname, []).append(mnid)

    # 3. Project <-> Meeting edges
    for mp in mp_rows:
        pnid = f"proj:{mp['project_id']}"
        mnid = f"mtg:{mp['meeting_id']}"
        if pnid in node_ids and mnid in node_ids:
            edges.append({"source": pnid, "target": mnid, "kind": "project", "color": proj_by_id.get(mp["project_id"], {}).get("color") or "#b4593c"})

    # 4. Top People nodes (connected to >=1 meeting, capped at 18 for crisp readability)
    top_people = sorted(people_meetings.items(), key=lambda x: -len(x[1]))[:18]
    for pname, mlist in top_people:
        pnid = f"person:{pname.lower()}"
        add_node(pnid, "person", pname, ref_id=pname, sub=f"{len(mlist)} meeting{'s' if len(mlist) != 1 else ''}", weight=9 + min(6, len(mlist)))
        for mnid in mlist[:6]:
            edges.append({"source": pnid, "target": mnid, "kind": "person"})

    # 5. Manual meeting links
    seen_pairs: set[tuple[str, str]] = set()
    for lk in links_rows:
        a, b = f"mtg:{lk['source_meeting_id']}", f"mtg:{lk['target_meeting_id']}"
        pair = (min(a, b), max(a, b))
        if a in node_ids and b in node_ids and pair not in seen_pairs:
            seen_pairs.add(pair)
            edges.append({"source": a, "target": b, "kind": "manual", "label": lk.get("reason") or "linked"})

    # 6. Auto-discovered Semantic Similarity edges between meetings!
    sem_edges = 0
    for i in range(len(meetings)):
        m1 = meetings[i]
        v1 = (embs.get(m1["id"]) or {}).get("vector") or []
        if not v1:
            continue
        best: list[tuple[float, str]] = []
        for j in range(i + 1, len(meetings)):
            m2 = meetings[j]
            v2 = (embs.get(m2["id"]) or {}).get("vector") or []
            if len(v1) != len(v2):
                continue
            sim = cosine_similarity(v1, v2)
            if sim >= 0.24:
                best.append((sim, m2["id"]))
        best.sort(key=lambda x: -x[0])
        for sim, m2id in best[:2]:
            a, b = f"mtg:{m1['id']}", f"mtg:{m2id}"
            pair = (min(a, b), max(a, b))
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                edges.append({
                    "source": a,
                    "target": b,
                    "kind": "semantic",
                    "weight": round(sim, 3),
                    "label": f"{int(round(sim * 100))}% similar",
                })
                sem_edges += 1

    emb_provider = next((e.get("provider") for e in embs.values() if e.get("provider")), "local-semantic")
    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "meetings": len(meetings),
            "projects": len(projects),
            "people": len(top_people),
            "semantic_links": sem_edges,
            "embedding_provider": emb_provider,
        },
    }

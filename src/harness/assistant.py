"""Governed knowledge assistant ("Ask the hub").

A question in natural language (English or French) is answered ONLY from what the active role
is allowed to read:

1. Retrieval with RBAC applied first: approved Doc Hub documents, valid second-brain lessons
   (temporal filter) and PLM parts. Restricted items are counted, never sent.
2. Egress policy: R&D-only or trade-secret items are shown locally but never sent to the external
   model, whatever the role. A pre-flight IP scan checks the exact context about to leave.
3. Claude answers with a citation after each statement ([MEM-001], [SUP-BSH-2026-04]...).
4. Post-checks: citations must point to sources that were provided; part / ECO references must
   exist in the context; IP scan on the answer. Everything is written to the audit log.
5. Offline (no key, quota reached or API error): an extractive answer listing the best sources.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any

from src.config import DOCHUB_DB_PATH, PLM_DB_PATH, SECOND_BRAIN_DB_PATH
from src.harness.guardrails import (
    EXTERNAL_LLM_ROLE,
    append_audit_event,
    is_egress_restricted,
    scan_for_ip_leakage,
    validate_user_role,
)
from src.harness.llm_client import EnterpriseLLMClient, LLMUnavailable, ungrounded_references

SYSTEM_PROMPT = (
    "You are the governed knowledge assistant of a power-transformer business (tendering, engineering, "
    "procurement, R&D). Answer ONLY from the sources given by the user; never use outside knowledge and never "
    "guess. After every factual sentence or bullet, cite the source id(s) in square brackets exactly as written, "
    "e.g. [MEM-001] or [SUP-BSH-2026-04][BSH-400-RIP-R3]. If the sources do not answer the question, say so in "
    "one sentence. Answer in the language of the question. Be concise: at most 6 short sentences or bullets. "
    "Plain text, no headings, no markdown tables."
)

SUGGESTED_QUESTIONS = [
    "What should we watch out for when bidding a 400 kV, 250 MVA transformer for an urban substation?",
    "Quels risques fournisseurs sur les traversées 400 kV, et quelle pièce faut-il spécifier ?",
    "How can we reduce no-load core losses and noise on a 400 kV unit?",
    "Which rules apply to 115 kV IEEE tenders in North America?",
]

_STOPWORDS = set("""
a an and are as at be by can do does for from has have how i in is it its of on or our should that the
their there these this to us was we what when where which who why will with you your any about into than
le la les un une des du de d l et ou en au aux sur pour par avec dans que qui quoi quel quels quelle quelles
est sont faut il elle on nous vous ce cet cette ces se sa son ses leur leurs pas plus moins comment
pourquoi quand faire fait peut doit y a ne
""".split())

# French domain words -> English terms used in the (English) sources
_FR_EN = {
    "traversee": ["bushing"], "traversees": ["bushing"], "bruit": ["noise", "acoustic"], "acoustique": ["acoustic"],
    "delai": ["lead", "time"], "delais": ["lead", "time"], "fournisseur": ["supplier"], "fournisseurs": ["supplier"],
    "transformateur": ["transformer"], "noyau": ["core"], "pertes": ["loss"], "perte": ["loss"],
    "obsolete": ["obsolete", "discontinued"], "risque": ["risk"], "risques": ["risk"], "offre": ["tender", "bid"],
    "offres": ["tender", "bid"], "client": ["customer"], "refroidissement": ["cooling"], "cuve": ["tank"],
    "piece": ["part"], "pieces": ["part"], "regle": ["rule"], "regles": ["rule"], "vide": ["no-load"],
    "specifier": ["specify"], "remplacement": ["replacement"], "cout": ["cost"], "couts": ["cost"],
    "amerique": ["america"], "nord": ["north"],
}
_SHORT_KEEP = {"kv", "mva", "db", "rd", "ip", "eco", "bom", "rfq", "hv", "lv"}

# A query term matches if any of its variants appears (counted once, weighted by rarity)
_SYNONYMS = {
    "noise": ["noise", "acoustic", "db"], "acoustic": ["acoustic", "noise", "db"],
    "supplier": ["supplier", "supply", "vendor"], "vendor": ["vendor", "supplier", "supply"],
    "risk": ["risk", "delay", "discontinu", "penalt", "obsolete"], "obsolete": ["obsolete", "discontinu"],
    "part": ["part", "component"], "specify": ["specify", "spec"], "rule": ["rule", "baseline", "fast-track"],
    "tender": ["tender", "bid", "rfq"], "bid": ["bid", "tender", "rfq"], "bidding": ["bid", "tender", "rfq"],
    "loss": ["loss"], "lead": ["lead"],
}


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def query_terms(question: str) -> list[str]:
    """Normalised search terms: accents folded, stopwords dropped, French domain words expanded."""
    raw: list[str] = []
    for tok in re.findall(r"[a-z0-9][a-z0-9.\-]*", _fold(question)):
        tok = tok.strip(".-")
        # keep identifiers (BSH-400-OIP-R1) whole, split ordinary hyphenated words (faut-il, no-load)
        raw.extend([tok] if any(ch.isdigit() for ch in tok) else tok.split("-"))
    terms: list[str] = []
    for tok in raw:
        if not tok or tok in _STOPWORDS:
            continue
        if len(tok) < 3 and tok not in _SHORT_KEEP and not tok.isdigit():
            continue
        for cand in _FR_EN.get(tok, [tok]):
            if len(cand) > 4 and cand.endswith("sses"):
                cand = cand[:-2]
            elif len(cand) > 4 and cand.endswith("s") and not cand.endswith("ss"):
                cand = cand[:-1]
            if cand not in terms:
                terms.append(cand)
    return terms


def term_groups(terms: list[str]) -> list[list[str]]:
    return [_SYNONYMS.get(t, [t]) for t in terms]


def _matches(term: str, folded_text: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(term), folded_text) is not None


def best_snippet(text: str, terms: list[str], limit: int = 220, skip_title: bool = False) -> str:
    """The sentence or line that matches the most query terms."""
    pieces = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n", text) if len(p.strip()) > 12]
    if not pieces:
        return text.strip()[:limit]
    groups = term_groups(terms)
    if skip_title and len(pieces) > 1:
        pieces = pieces[1:]  # documents: the first line is the title, already shown separately
    def weight(group: list[str]) -> float:  # numbers and units are weak evidence
        return 0.3 if group[0].isdigit() or group[0] in {"kv", "mva"} else 1.0

    best = max(pieces, key=lambda p: (sum(weight(g) for g in groups if any(_matches(v, _fold(p)) for v in g)),
                                      -pieces.index(p)))
    return best if len(best) <= limit else best[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------------------
# Retrieval (RBAC first: restricted items are counted, never returned)
# --------------------------------------------------------------------------------------
def _load_items(today: str, dochub_db: Path, brain_db: Path, plm_db: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if dochub_db.is_file():
        conn = sqlite3.connect(dochub_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM documents WHERE lifecycle_status = 'APPROVED'").fetchall()
        conn.close()
        refs = [r["doc_ref"] for r in rows]
        for row in rows:
            body = row["content_text"] or ""
            ref = row["doc_ref"]
            sid = ref if ref and ref != "UNREF" and refs.count(ref) == 1 else row["doc_id"]
            title = next((ln.strip() for ln in body.splitlines() if ln.strip()), row["canonical_name"])
            items.append({"id": sid, "type": "document", "title": title[:120], "origin": row["source_system"],
                          "text": body[:1500], "search": f"{row['canonical_name']} {ref} {body}",
                          "roles": json.loads(row["allowed_roles"]), "expired": False})
    if brain_db.is_file():
        conn = sqlite3.connect(brain_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM memory_entries").fetchall()
        conn.close()
        for row in rows:
            text = f"{row['insight']} Recommended action: {row['recommended_action']}"
            items.append({
                "id": row["memory_id"], "type": "lesson", "title": row["title"],
                "origin": f"second brain · {row['author_community']} · valid from {row['valid_from']}",
                "text": text,
                "search": " ".join([row["title"], text, row["voltage_scope"], row["standard_scope"],
                                    " ".join(json.loads(row["related_entities"]))]),
                "roles": json.loads(row["allowed_roles"]),
                "expired": bool((row["valid_until"] and row["valid_until"] < today) or row["valid_from"] > today),
                "kv_scope": {float(v) for v in re.findall(r"\d+(?:\.\d+)?", row["voltage_scope"])},
            })
    if plm_db.is_file():
        conn = sqlite3.connect(plm_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM parts").fetchall()
        conn.close()
        for row in rows:
            detail = (f"{row['name']}. Category {row['category']}, revision {row['revision']}, lifecycle "
                      f"{row['lifecycle_status']}, standard {row['standard']}, lead time {row['lead_time_weeks']} "
                      f"weeks, unit cost {row['unit_cost_eur']:,.0f} EUR")
            if row["replacement_part_id"] and row["lifecycle_status"] == "OBSOLETE":
                detail += f", replaced by {row['replacement_part_id']} ({row['eco_reference']})"
            items.append({"id": row["part_id"], "type": "plm_part", "title": row["name"],
                          "origin": "PLM system of record", "text": detail + ".",
                          "search": f"{row['part_id']} {row['name']} {row['category']} {row['standard']} "
                                    f"{row['lifecycle_status']} {row['eco_reference'] or ''}",
                          "roles": None, "expired": False})  # PLM parts readable by every valid role
    return items


def retrieve_sources(question: str, user_role: str, top_k: int = 6, as_of: str | None = None,
                     dochub_db: Path = DOCHUB_DB_PATH, brain_db: Path = SECOND_BRAIN_DB_PATH,
                     plm_db: Path = PLM_DB_PATH) -> dict[str, Any]:
    """Ranks items by IDF-weighted term matches, then applies time validity and RBAC."""
    validate_user_role(user_role)
    terms = query_terms(question)
    today = as_of or date.today().isoformat()
    items = _load_items(today, dochub_db, brain_db, plm_db)
    blocked = {"documents": 0, "lessons": 0}
    expired = 0
    if not terms or not items:
        return {"terms": terms, "sources": [], "rbac_blocked": blocked, "expired_filtered": 0, "as_of": today}

    folded = {id(it): _fold(it["search"]) for it in items}
    groups = term_groups(terms)
    hit = {id(it): [any(_matches(v, folded[id(it)]) for v in g) for g in groups] for it in items}
    n = len(items)
    weight = []
    for gi in range(len(groups)):
        df = sum(hit[id(it)][gi] for it in items)
        weight.append(1.0 + math.log((n + 1) / (df + 1)) if df else 0.0)
    asked_kv = {float(v.replace(",", ".")) for v in re.findall(r"(\d+(?:[.,]\d+)?)\s*kv\b", question.lower())}
    for it in items:
        score = sum(w for w, h in zip(weight, hit[id(it)]) if h)
        if _fold(it["id"]) in terms:
            score += 3.0  # the question names this item explicitly
        if asked_kv and it.get("kv_scope") and not asked_kv & it["kv_scope"]:
            score = 0.0  # a lesson scoped to another voltage class does not answer "on a 400 kV unit"
        it["score"] = round(score * (1.15 if it["type"] == "lesson" else 1.0), 2)

    top = max(it["score"] for it in items)
    threshold = max(2.0, 0.3 * top)
    visible = []
    for it in items:
        if it["score"] < threshold:
            continue
        if it["expired"]:
            expired += 1
            continue
        if it["roles"] is not None and user_role not in it["roles"]:
            blocked["documents" if it["type"] == "document" else "lessons"] += 1
            continue
        source = {k: v for k, v in it.items() if k not in {"search", "roles", "expired", "kv_scope"}}
        source["on_premise_only"] = is_egress_restricted(it["text"], it["roles"])
        visible.append(source)

    visible.sort(key=lambda c: (-c["score"], {"lesson": 0, "document": 1, "plm_part": 2}[c["type"]], c["id"]))
    return {"terms": terms, "sources": visible[:top_k], "rbac_blocked": blocked,
            "expired_filtered": expired, "as_of": today}


# --------------------------------------------------------------------------------------
# Answer
# --------------------------------------------------------------------------------------
_CITATION = re.compile(r"\[([A-Za-z0-9][A-Za-z0-9_.\- ,]*)\]")


def extract_citations(answer: str) -> list[str]:
    found: list[str] = []
    for group in _CITATION.findall(answer or ""):
        for part in group.split(","):
            cid = part.strip()
            if cid and cid not in found:
                found.append(cid)
    return found


def build_context(question: str, sources: list[dict[str, Any]]) -> str:
    blocks = [f"[{s['id']}] ({s['type']}, {s['origin']}) {s['title']}\n{s['text']}" for s in sources]
    return f"Question: {question}\n\n<sources>\n" + "\n\n".join(blocks) + "\n</sources>"


def _offline_answer(sources: list[dict[str, Any]], user_role: str, terms: list[str] | None = None) -> str:
    terms = terms or []
    if not sources:
        return f"No source visible to {user_role} matches this question."
    lines = [f"Offline mode (no model call). Most relevant sources visible to {user_role}:"]
    for s in sources[:4]:
        snippet = best_snippet(s["text"], terms, skip_title=s["type"] == "document")
        lines.append(f"- {s['title']}: {snippet} [{s['id']}]")
    return "\n".join(lines)


def ask_hub(question: str, user_role: str, llm: EnterpriseLLMClient | None = None, top_k: int = 6,
            **retrieval_kwargs: Any) -> dict[str, Any]:
    t0 = time.perf_counter()
    question = (question or "").strip()[:1000]
    llm = llm or EnterpriseLLMClient()
    retrieval = retrieve_sources(question, user_role, top_k=top_k, **retrieval_kwargs)
    sources = retrieval["sources"]
    to_send = [src for src in sources if not src["on_premise_only"]]
    kept_local = [src for src in sources if src["on_premise_only"]]
    context = build_context(question, to_send)

    result: dict[str, Any] = {
        "question": question,
        "user_role": user_role,
        "sources": to_send,
        "kept_on_premise": kept_local,
        "rbac_blocked": retrieval["rbac_blocked"],
        "expired_filtered": retrieval["expired_filtered"],
        "context_sent": None,
        "tokens": 0,
        "warnings": [],
        "ip_check": "passed",
    }

    if scan_for_ip_leakage(context, EXTERNAL_LLM_ROLE):  # pre-flight: nothing restricted leaves
        answer, mode = _offline_answer(to_send, user_role, retrieval["terms"]), "blocked_before_send (restricted IP)"
        result["ip_check"] = "blocked before send"
    elif not to_send:
        answer = (_offline_answer([], user_role) if not kept_local else
                  "The only matching sources are R&D-restricted and stay on-premise; they are shown below "
                  "without being sent to the model.")
        mode = "no_source_sent (model not called)"
    else:
        try:
            text, in_tok, out_tok = llm.generate(SYSTEM_PROMPT, context, max_tokens=700)
            answer, mode = text.strip(), llm.mode_label
            result.update(context_sent=context, tokens=in_tok + out_tok)
        except LLMUnavailable as exc:
            answer = _offline_answer(to_send, user_role, retrieval["terms"])
            mode = "deterministic_offline" if exc.reason == "offline mode" else f"offline_fallback ({exc.reason})"
    for src in kept_local:
        src["snippet"] = best_snippet(src["text"], retrieval["terms"], skip_title=src["type"] == "document")

    if scan_for_ip_leakage(answer, user_role):  # defence in depth: should never trigger
        answer, result["ip_check"] = "Answer withheld: restricted content detected.", "blocked after generation"

    source_ids = [s["id"] for s in to_send]
    cited = extract_citations(answer)
    unknown = [c for c in cited if c not in source_ids]
    if unknown:
        result["warnings"].append("Cited ids not among the sources: " + ", ".join(unknown))
    if result["context_sent"]:
        invented = [r for r in ungrounded_references(answer, context) if r not in unknown]
        if invented:
            result["warnings"].append("References not found in the sources: " + ", ".join(invented))
        if not cited:
            result["warnings"].append("The answer cites no source.")
    for s in to_send:
        s["cited"] = s["id"] in cited

    result.update(answer=answer, mode=mode, citations=cited,
                  latency_ms=round((time.perf_counter() - t0) * 1000, 1))
    append_audit_event({
        "event": "assistant_answer",
        "user_role": user_role,
        "question": question[:300],
        "sources_sent": source_ids if result["context_sent"] else [],
        "kept_on_premise": [s["id"] for s in kept_local],
        "rbac_blocked": retrieval["rbac_blocked"],
        "mode": mode,
        "warnings": result["warnings"],
    })
    return result

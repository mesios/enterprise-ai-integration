"""Stateless Enterprise LLM Client: Claude (Anthropic API), OpenAI-compatible gateways, or offline.

Providers (LLM_PROVIDER, or chosen per call from the UI):
- `offline` (default): deterministic brief, identical on every run. Used by CI and safe live demos.
- `anthropic`: Claude through the Messages API. Needs ANTHROPIC_API_KEY; model from ANTHROPIC_MODEL
  (default claude-sonnet-5-5). Uses the official `anthropic` SDK when installed, plain HTTPS otherwise.
- `openai_compatible`: Azure OpenAI / OpenAI-compatible gateway (LLM_API_BASE, LLM_API_KEY, LLM_MODEL).

Guardrails around every live call:
1. Data minimisation: only a compact, already RBAC-filtered context leaves the process
   (no file paths, document excerpts truncated).
2. Pre-flight IP scan: if restricted R&D markers are in the prompt, nothing is sent (whatever the role:
   R&D trade secrets never leave for an external API).
3. Daily call quota (LLM_MAX_CALLS_PER_DAY, default 100) to cap cost on a public demo.
4. Grounding check: part numbers / ECO / BOM references in the answer must exist in the context;
   unknown references are flagged for the reviewer.
5. Any failure falls back to the deterministic brief, so the workflow never breaks.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable

from src.config import LLM_USAGE_PATH, load_env_file
from src.harness.guardrails import EXTERNAL_LLM_ROLE, scan_for_ip_leakage

DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_API_VERSION = "2023-06-01"

SYSTEM_PROMPT = (
    "You write executive briefs for a power-transformer tendering team. "
    "Use ONLY the facts in the JSON context supplied by the user. Never invent part numbers, prices, "
    "standards, dates or customer names; if something is missing, say it is missing. "
    "Write 4 to 7 bullet lines in English, each starting with '- ', plain text, no headings, "
    "at most 40 words per line. Cover: the request in one line; the PLM baseline with its match quality "
    "(say plainly if it is partial or indicative) and the cost and lead time after ECO when given; every obsolete part "
    "with its replacement, ECO and cost delta; deviations and their mitigation; lessons learned applied; "
    "and whether human sign-off is required and by which role."
)

# Identifiers such as BSH-400-OIP-R1, ECO-2026-041, BOM-PT-400-250-V2, MEM-001
_REF_PATTERN = re.compile(r"\b(?=[A-Z0-9-]*[A-Z]{2})[A-Z][A-Z0-9]*(?:-[A-Z0-9]+){1,}\b")

# (system, user, model, max_tokens) -> (text, input_tokens, output_tokens)
AnthropicCaller = Callable[[str, str, str, int], tuple[str, int, int]]


class LLMUnavailable(RuntimeError):
    """No live answer: offline mode, quota reached or API error. `reason` is safe to display."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EnterpriseLLMClient:
    def __init__(self, provider: str | None = None, anthropic_caller: AnthropicCaller | None = None,
                 usage_path: Path = LLM_USAGE_PATH) -> None:
        load_env_file()
        chosen = (provider or os.getenv("LLM_PROVIDER") or "offline").strip().lower()
        self.provider = "anthropic" if chosen in {"claude", "anthropic"} else chosen
        self.usage_path = usage_path
        self._anthropic_caller = anthropic_caller
        if self.provider == "anthropic":
            self.api_key = os.getenv("ANTHROPIC_API_KEY")
            self.model = os.getenv("ANTHROPIC_MODEL", DEFAULT_CLAUDE_MODEL)
        else:
            self.api_base = os.getenv("LLM_API_BASE")
            self.api_key = os.getenv("LLM_API_KEY")
            self.model = os.getenv("LLM_MODEL", "gpt-4o")
        self.max_calls_per_day = int(os.getenv("LLM_MAX_CALLS_PER_DAY") or 100)

    # ---- status helpers used by the UI --------------------------------------------------
    @staticmethod
    def available_providers() -> dict[str, bool]:
        load_env_file()
        return {
            "offline": True,
            "anthropic": bool(os.getenv("ANTHROPIC_API_KEY")),
            "openai_compatible": bool(os.getenv("LLM_API_KEY")),
        }

    @property
    def is_live_api(self) -> bool:
        return self.provider in {"anthropic", "openai_compatible"} and bool(self.api_key or self._anthropic_caller)

    @property
    def label(self) -> str:
        if not self.is_live_api:
            return "Offline deterministic"
        return f"Claude ({self.model})" if self.provider == "anthropic" else f"Enterprise API ({self.model})"

    @property
    def mode_label(self) -> str:
        return f"claude_api ({self.model})" if self.provider == "anthropic" else f"stateless_enterprise_api ({self.model})"

    def generate(self, system: str, user: str, max_tokens: int = 900) -> tuple[str, int, int]:
        """One live call with quota. Returns (text, input_tokens, output_tokens) or raises LLMUnavailable."""
        if not self.is_live_api:
            raise LLMUnavailable("offline mode")
        if not self._consume_quota():
            raise LLMUnavailable("daily LLM quota reached")
        try:
            if self.provider == "anthropic":
                caller = self._anthropic_caller or call_claude
                return caller(system, user, self.model, max_tokens)
            return self._call_openai_compatible(system, user)
        except Exception as exc:  # network, auth, credits, model name...
            raise LLMUnavailable(explain_api_error(exc)) from exc

    # ---- main entry point ---------------------------------------------------------------
    def synthesize_executive_brief(self, analysis_payload: dict[str, Any]) -> dict[str, Any]:
        """Generates the executive tendering brief via the configured LLM, or the offline engine."""
        if not self.is_live_api:
            return self._deterministic_brief(analysis_payload)

        context = build_llm_context(analysis_payload)
        context_json = json.dumps(context, ensure_ascii=False, default=str)

        if scan_for_ip_leakage(context_json, EXTERNAL_LLM_ROLE):  # never sent out, whatever the role
            return self._fallback(analysis_payload, "blocked before send: restricted IP in prompt")

        user_prompt = f"Context (verified, RBAC-filtered JSON):\n<context>\n{context_json}\n</context>"
        try:
            text, in_tok, out_tok = self.generate(SYSTEM_PROMPT, user_prompt, 900)
        except LLMUnavailable as exc:
            return self._fallback(analysis_payload, exc.reason)
        mode = self.mode_label

        highlights = parse_bullets(text)
        if not highlights:
            return self._fallback(analysis_payload, "empty model answer")
        return {
            "mode": mode,
            "summary": " ".join(highlights),
            "highlights": highlights,
            "tokens_used": in_tok + out_tok,
            "tokens": {"input": in_tok, "output": out_tok},
            "grounding_warnings": ungrounded_references(text, context_json),
        }

    # ---- providers ----------------------------------------------------------------------
    def _call_openai_compatible(self, system: str, user: str) -> tuple[str, int, int]:
        from openai import OpenAI

        client = OpenAI(api_key=self.api_key, base_url=self.api_base)
        resp = client.chat.completions.create(
            model=self.model,
            temperature=0.0,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        usage = resp.usage
        return (resp.choices[0].message.content or "", getattr(usage, "prompt_tokens", 0),
                getattr(usage, "completion_tokens", 0))

    # ---- quota --------------------------------------------------------------------------
    def _consume_quota(self) -> bool:
        today = date.today().isoformat()
        try:
            usage = json.loads(self.usage_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            usage = {}
        count = usage.get(today, 0)
        if count >= self.max_calls_per_day:
            return False
        self.usage_path.parent.mkdir(parents=True, exist_ok=True)
        self.usage_path.write_text(json.dumps({today: count + 1}), encoding="utf-8")
        return True

    def _fallback(self, payload: dict[str, Any], reason: str) -> dict[str, Any]:
        brief = self._deterministic_brief(payload)
        brief["mode"] = f"offline_fallback ({reason})"
        return brief

    # ---- deterministic engine -----------------------------------------------------------
    @staticmethod
    def _deterministic_brief(payload: dict[str, Any]) -> dict[str, Any]:
        req = payload["extracted_requirements"]
        plm = payload["plm_check"]
        hitl = payload["hitl_gate"]
        memories = payload["second_brain"]["active_memories"]

        lines = [
            f"RFQ {req['rfq_ref']} ({req['customer']}) requests a {req['voltage_kv']} / {req['power_mva']} MVA "
            f"Power Transformer under {req['standard']} (noise limit <= {req['max_noise_db']} dB(A)).",
            _baseline_line(plm),
        ]
        if plm["obsolete_alerts"]:
            for alert in plm["obsolete_alerts"]:
                lines.append(
                    f"CRITICAL PLM ALERT: {alert['obsolete_part_id']} is OBSOLETE ({alert['eco_reference']}). "
                    f"Replace with {alert['replacement_part_id']} (cost delta: +{alert['cost_delta_eur']:,.0f} EUR, "
                    f"lead time saved: {alert['lead_time_saving_weeks']} weeks)."
                )
        else:
            lines.append("PLM BOM Status: 100% RELEASED components — zero obsolescence detected.")

        if memories:
            mem_titles = "; ".join(f"{m['memory_id']} ({m['title']})" for m in memories)
            lines.append(f"Second Brain Lessons Applied: {mem_titles}.")

        if hitl["hitl_required"]:
            lines.append(f"HITL GATE TRIGGERED: Mandatory sign-off required from '{hitl['approver_role']}'.")
        else:
            lines.append("HITL GATE: Fast-track eligible — zero blocking deviations.")

        return {
            "mode": "deterministic_offline_harness",
            "summary": " ".join(lines),
            "highlights": lines,
            "tokens_used": 0,
        }


# --------------------------------------------------------------------------------------
# Helpers (module level so they can be unit-tested)
# --------------------------------------------------------------------------------------
def _baseline_line(plm: dict[str, Any]) -> str:
    quality = (plm.get("match") or {}).get("quality", "exact")
    line = f"Matched PLM baseline: {plm['bom']['bom_id']} ({quality} match"
    released, post = plm["estimated_material_cost_eur"], plm.get("post_eco_material_cost_eur", plm["estimated_material_cost_eur"])
    if plm["obsolete_alerts"] and post != released:
        ecos = ", ".join(a["eco_reference"] for a in plm["obsolete_alerts"])
        line += (f"; est. material cost {post:,.0f} EUR and lead time {plm.get('post_eco_lead_time_weeks')} weeks after {ecos}, "
                 f"vs {released:,.0f} EUR and {plm['critical_path_lead_time_weeks']} weeks as released).")
    else:
        line += f"; est. material cost: {released:,.0f} EUR)."
    if quality != "exact":
        line += " Baseline differs: " + "; ".join(plm["match"]["differences"]) + "."
    return line


def build_llm_context(payload: dict[str, Any]) -> dict[str, Any]:
    """Compact, RBAC-filtered view of the harness result: what the model needs, nothing more."""
    docs = payload.get("doc_hub_results") or {}
    plm = payload.get("plm_check") or {}
    sb = payload.get("second_brain") or {}
    return {
        "user_role": payload.get("user_role"),
        "rfq": payload.get("extracted_requirements"),
        "plm": {
            "bom": plm.get("bom"),
            "obsolete_alerts": plm.get("obsolete_alerts"),
            "match": plm.get("match"),
            "estimated_material_cost_eur": plm.get("estimated_material_cost_eur"),
            "critical_path_lead_time_weeks": plm.get("critical_path_lead_time_weeks"),
            "post_eco_material_cost_eur": plm.get("post_eco_material_cost_eur"),
            "post_eco_lead_time_weeks": plm.get("post_eco_lead_time_weeks"),
        },
        "compliance_matrix": payload.get("compliance_matrix"),
        "lessons_learned": [
            {k: m.get(k) for k in ("memory_id", "title", "insight", "recommended_action")}
            for m in sb.get("active_memories", [])
        ],
        "reference_documents": [
            {"doc_id": d.get("doc_id"), "doc_ref": d.get("doc_ref"), "source": d.get("source_system"),
             "excerpt": (d.get("excerpt") or "")[:300]}
            for d in docs.get("documents", [])
        ],
        "hitl_gate": payload.get("hitl_gate"),
    }


def call_claude(system: str, user: str, model: str, max_tokens: int) -> tuple[str, int, int]:
    """One stateless Messages API call. SDK if installed (retries built in), plain HTTPS otherwise."""
    api_key = os.environ["ANTHROPIC_API_KEY"]
    try:
        import anthropic
    except ImportError:
        anthropic = None

    if anthropic is not None:
        client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=60.0)
        resp = client.messages.create(model=model, max_tokens=max_tokens, system=system,
                                      messages=[{"role": "user", "content": user}])
        text = "".join(getattr(block, "text", "") for block in resp.content if block.type == "text")
        return text, resp.usage.input_tokens, resp.usage.output_tokens

    body = json.dumps({"model": model, "max_tokens": max_tokens, "system": system,
                       "messages": [{"role": "user", "content": user}]}).encode()
    request = urllib.request.Request(ANTHROPIC_API_URL, data=body, method="POST", headers={
        "x-api-key": api_key, "anthropic-version": ANTHROPIC_API_VERSION, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = json.loads(err.read() or b"{}").get("error", {}).get("type", "")
        raise RuntimeError(f"Anthropic API HTTP {err.code} {detail}".strip()) from err
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    usage = data.get("usage", {})
    return text, usage.get("input_tokens", 0), usage.get("output_tokens", 0)


def explain_api_error(exc: Exception) -> str:
    """Readable, secret-free reason for a failed call (SDK errors carry status_code; urllib path: 'HTTP 401 ...')."""
    status = getattr(exc, "status_code", None)
    text = f"{type(exc).__name__} {getattr(exc, 'message', '') or exc}".lower()
    if status is None:
        match = re.search(r"http (\d{3})", text)
        status = int(match.group(1)) if match else None
    if status == 401 or "authentication" in text:
        hint = "invalid API key (401): check ANTHROPIC_API_KEY in .env, then restart Streamlit"
    elif status == 400 and "credit" in text:
        hint = "no API credits left (400): add credits in the Claude Console, Billing"
    elif status == 403 or "permission" in text:
        hint = "key not allowed for this model or workspace (403)"
    elif status == 404 or "not_found" in text or "notfound" in text:
        hint = "model not found (404): check ANTHROPIC_MODEL in .env"
    elif status == 429 or "ratelimit" in text or "rate_limit" in text:
        hint = "rate or spend limit reached (429): wait a minute or raise the limit in the Console"
    elif status in {529, 503} or "overloaded" in text:
        hint = "API temporarily overloaded: try again"
    elif status and status >= 500:
        hint = f"API server error ({status}): try again"
    elif status == 400:
        hint = "request rejected by the API (400)"
    elif any(k in text for k in ("connection", "timeout", "urlerror", "name or service", "getaddrinfo")):
        hint = "network error: api.anthropic.com cannot be reached (proxy, firewall, offline?)"
    else:
        hint = type(exc).__name__
    return f"API error: {hint}"


def parse_bullets(text: str) -> list[str]:
    lines = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", line).strip()
        line = line.replace("**", "")
        if line:
            lines.append(line)
    return lines


def ungrounded_references(answer: str, context_json: str) -> list[str]:
    """Identifiers cited by the model that do not exist in the context (possible hallucinations)."""
    found = sorted(set(_REF_PATTERN.findall(answer or "")))
    return [ref for ref in found if ref not in context_json]

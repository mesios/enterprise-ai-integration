"""Enterprise AI Integration Harness Orchestrator for Industrial Tendering & Engineering.

Coordinates end-to-end execution:
1. Structured RFQ requirement extraction
2. RBAC-enforced MCP tool calls (Doc Hub + PLM + Temporal Second Brain)
3. Automated compliance matrix & obsolescence/acoustic deviation detection
4. Parametric CAD generation (OpenSCAD + SVG)
5. Post-execution IP leakage guardrail scan & Human-in-the-Loop (HITL) gating
6. Full latency & decision observability trace
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from src.harness.guardrails import (
    append_audit_event,
    evaluate_hitl_triggers,
    scan_for_ip_leakage,
    validate_user_role,
)
from src.harness.llm_client import EnterpriseLLMClient
from src.mcp_server.tools import (
    tool_check_plm_bom,
    tool_generate_parametric_cad,
    tool_query_second_brain,
    tool_search_doc_hub,
)


def parse_rfq_requirements(rfq_text: str) -> dict[str, Any]:
    """Extracts structured electrical & commercial requirements from an RFQ document."""
    return parse_rfq_requirements_traced(rfq_text)[0]


def parse_rfq_requirements_traced(rfq_text: str) -> tuple[dict[str, Any], list[str]]:
    """Same fixed-format rules, plus the list of fields that silently fell back to a default value.

    The rules only understand the structured template ("Rated Power: 250 MVA"). On free text they do
    not fail: they return defaults. The trace makes that visible (see src/harness/rfq_intake.py).
    """
    ref = re.search(r"RFQ Reference:\s*([A-Z0-9\-]+)", rfq_text, re.IGNORECASE)
    customer = re.search(r"Customer:\s*(.+)", rfq_text, re.IGNORECASE)
    voltage = re.search(r"Rated Voltage:\s*(\d+(?:/\d+(?:\.\d+)?)?\s*kV)", rfq_text, re.IGNORECASE)
    power = re.search(r"Rated Power:\s*(\d+(?:\.\d+)?)\s*MVA", rfq_text, re.IGNORECASE)
    cooling = re.search(r"Cooling Mode:\s*([A-Z/]+)", rfq_text, re.IGNORECASE)
    standard = re.search(r"Applicable Standards?:\s*(IEC\s*\d+|IEEE\s*C\d+(?:\.\d+)*)", rfq_text, re.IGNORECASE)
    noise = re.search(r"<=\s*(\d+(?:\.\d+)?)\s*dB", rfq_text, re.IGNORECASE)
    requires_rip = bool(re.search(r"oil-free\s*RIP|no porcelain OIP", rfq_text, re.IGNORECASE))

    voltage_str = re.sub(r"\s+", " ", voltage.group(1)).strip() if voltage else "UNKNOWN"
    primary_kv = float(re.search(r"(\d+(?:\.\d+)?)", voltage_str).group(1)) if voltage else 115.0

    defaulted = [name for name, match in (
        ("rfq_ref", ref), ("customer", customer), ("voltage_kv", voltage), ("power_mva", power),
        ("cooling", cooling), ("standard", standard), ("max_noise_db", noise),
    ) if not match]

    return {
        "rfq_ref": ref.group(1).strip() if ref else "RFQ-ADHOC-001",
        "customer": customer.group(1).strip() if customer else "Unknown Customer",
        "voltage_kv": voltage_str,
        "primary_voltage_kv": primary_kv,
        "power_mva": float(power.group(1)) if power else 40.0,
        "cooling": cooling.group(1).strip() if cooling else "ONAN/ONAF",
        "standard": re.sub(r"\s+", " ", standard.group(1)).strip() if standard else "IEC 60076",
        "max_noise_db": float(noise.group(1)) if noise else 75.0,
        "requires_oil_free_rip_bushing": requires_rip,
    }, defaulted


def _acoustic_lesson(lesson_ids: set[str] | None) -> str:
    if lesson_ids is None or "MEM-001" in lesson_ids:
        return " per Second Brain MEM-001."
    if "MEM-008" in lesson_ids:
        return ", or a dual ONAN/ONAF rating with load-controlled fans per Second Brain MEM-008."
    return "."


def build_compliance_matrix(
    req: dict[str, Any],
    plm_check: dict[str, Any],
    lesson_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Cross-checks customer RFQ requirements against PLM ground truth.

    `lesson_ids`: second-brain lessons recalled for this RFQ; a mitigation cites a lesson only if it
    was recalled (None keeps the historical MEM-001 citation for callers without second-brain data).
    """
    bom = plm_check["bom"]
    obsolete_alerts = plm_check["obsolete_alerts"]
    matrix = []
    needs_acoustic_shield = False

    # 1. Electrical Rating & Standard (strict match quality from the PLM)
    match = plm_check.get("match") or {"quality": "exact", "differences": []}
    rating_status, rating_notes = {
        "exact": ("COMPLIANT", "Direct match against released PLM product family."),
        "partial": ("DEVIATION_MITIGATION_REQUIRED",
                    "Closest released baseline differs: " + "; ".join(match["differences"])
                    + ". Engineering adaptation of the released design required."),
        "indicative": ("NON_COMPLIANT",
                       "No released PLM baseline for this rating: " + "; ".join(match["differences"])
                       + ". New design or engineering study required; PLM cost and lead time are indicative only."),
    }[match["quality"]]
    matrix.append(
        {
            "requirement": f"Voltage & Power ({req['voltage_kv']} / {req['power_mva']} MVA)",
            "customer_target": f"{req['voltage_kv']}, {req['power_mva']} MVA ({req['standard']})",
            "plm_baseline": f"{bom['bom_id']} ({bom['voltage_kv']}, {bom['power_mva']} MVA, {bom['standard']})",
            "status": rating_status,
            "notes": rating_notes,
        }
    )

    # 2. Acoustic / Sound Level Check
    if req["max_noise_db"] < bom["max_noise_db"]:
        needs_acoustic_shield = True
        matrix.append(
            {
                "requirement": "Acoustic Sound Power Level",
                "customer_target": f"<= {req['max_noise_db']} dB(A)",
                "plm_baseline": f"{bom['max_noise_db']} dB(A) standard",
                "status": "DEVIATION_MITIGATION_REQUIRED",
                "notes": (
                    f"Exceeds standard BOM baseline by {bom['max_noise_db'] - req['max_noise_db']:.1f} dB(A). "
                    "Add ACOUST-SHIELD-R1 (-4 dB, +34,000 EUR)" + _acoustic_lesson(lesson_ids)
                ),
            }
        )
    else:
        matrix.append(
            {
                "requirement": "Acoustic Sound Power Level",
                "customer_target": f"<= {req['max_noise_db']} dB(A)",
                "plm_baseline": f"{bom['max_noise_db']} dB(A) standard",
                "status": "COMPLIANT",
                "notes": "Standard core/cooling design meets customer acoustic limit.",
            }
        )

    # 3. Component Lifecycle / HV Bushing Check
    if obsolete_alerts:
        alert = obsolete_alerts[0]
        matrix.append(
            {
                "requirement": "HV Bushing Technology & Supply Chain",
                "customer_target": "Oil-free RIP Composite" if req["requires_oil_free_rip_bushing"] else "Current Approved",
                "plm_baseline": f"{alert['obsolete_part_id']} (OBSOLETE)",
                "status": "DEVIATION_MITIGATION_REQUIRED",
                "notes": (
                    f"Reference BOM uses discontinued {alert['obsolete_part_id']}. "
                    f"Apply {alert['eco_reference']} -> {alert['replacement_part_id']} "
                    f"(+{alert['cost_delta_eur']:,.0f} EUR, -{alert['lead_time_saving_weeks']} weeks lead time)."
                ),
            }
        )
    else:
        matrix.append(
            {
                "requirement": "BOM Component Lifecycle Status",
                "customer_target": "100% Active / Released Parts",
                "plm_baseline": f"{len(plm_check['components'])} RELEASED components",
                "status": "COMPLIANT",
                "notes": "All BOM parts verified RELEASED in PLM.",
            }
        )

    return matrix, needs_acoustic_shield


def run_tendering_harness(
    rfq_text: str,
    user_role: str = "tendering_engineer",
    generate_cad: bool = True,
    llm_provider: str | None = None,
) -> dict[str, Any]:
    """Executes the complete governed AI integration workflow for a customer RFQ.

    `llm_provider` overrides LLM_PROVIDER for this run ("offline", "anthropic", "openai_compatible").
    """
    t0 = time.perf_counter()
    validate_user_role(user_role)

    # 1. Extract structured RFQ requirements
    req = parse_rfq_requirements(rfq_text)

    # 2. Query Governed Central Systems via RBAC-enforced MCP tool layer
    doc_hub_results = tool_search_doc_hub(
        query=f"{req['voltage_kv']} {req['standard']} Power Transformer",
        user_role=user_role,
        top_k=5,
    )
    plm_check = tool_check_plm_bom(
        voltage_kv=req["voltage_kv"],
        power_mva=req["power_mva"],
        user_role=user_role,
        standard=req["standard"],
    )
    second_brain = tool_query_second_brain(
        voltage_kv=req["voltage_kv"],
        standard=req["standard"],
        user_role=user_role,
    )

    # 3. Build Compliance Matrix & Evaluate HITL Escalation Gate
    compliance_matrix, needs_acoustic_shield = build_compliance_matrix(
        req, plm_check, {m["memory_id"] for m in second_brain["active_memories"]})
    hitl_gate = evaluate_hitl_triggers(plm_check["obsolete_alerts"], compliance_matrix)

    # 4. Trigger Parametric CAD Automation (KBE)
    cad_package = None
    if generate_cad:
        cad_package = tool_generate_parametric_cad(
            rfq_ref=req["rfq_ref"],
            voltage_kv=req["primary_voltage_kv"],
            power_mva=req["power_mva"],
            include_acoustic_shield=needs_acoustic_shield,
            user_role=user_role,
        )

    # 5. Synthesize Executive Brief via Stateless Enterprise LLM Client
    payload = {
        "user_role": user_role,
        "extracted_requirements": req,
        "doc_hub_results": doc_hub_results,
        "plm_check": plm_check,
        "second_brain": second_brain,
        "compliance_matrix": compliance_matrix,
        "hitl_gate": hitl_gate,
        "cad_package": cad_package,
    }
    llm = EnterpriseLLMClient(provider=llm_provider)
    executive_brief = llm.synthesize_executive_brief(payload)
    payload["executive_brief"] = executive_brief

    # 6. Post-Execution IP Leakage Guardrail Check
    serialized = json.dumps(payload, ensure_ascii=False)
    ip_violations = scan_for_ip_leakage(serialized, user_role)
    if ip_violations:
        raise SecurityError(f"IP leakage blocked by AI Harness Guardrail: {ip_violations}")

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    payload["observability"] = {
        "latency_ms": latency_ms,
        "ip_guardrail_passed": True,
        "llm_mode": executive_brief["mode"],
        "tokens_used": executive_brief["tokens_used"],
        "grounding_warnings": executive_brief.get("grounding_warnings", []),
    }

    append_audit_event(
        {
            "event": "tendering_harness_complete",
            "rfq_ref": req["rfq_ref"],
            "user_role": user_role,
            "hitl_required": hitl_gate["hitl_required"],
            "latency_ms": latency_ms,
        }
    )
    return payload


class SecurityError(RuntimeError):
    pass


def run_tendering_harness_from_file(
    rfq_path: Path,
    user_role: str = "tendering_engineer",
    generate_cad: bool = True,
) -> dict[str, Any]:
    return run_tendering_harness(
        rfq_text=rfq_path.read_text(encoding="utf-8"),
        user_role=user_role,
        generate_cad=generate_cad,
    )

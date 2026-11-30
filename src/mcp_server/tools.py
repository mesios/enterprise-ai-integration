"""RBAC-Enforced Enterprise Tool Layer shared by the MCP Server and AI Harness."""

from __future__ import annotations

from typing import Any

from src.cad_automation.parametric_transformer import generate_parametric_cad_package
from src.harness.guardrails import append_audit_event, validate_user_role
from src.migration.etl_to_dochub import search_dochub
from src.plm.mock_plm import find_matching_bom
from src.second_brain.knowledge_graph import query_second_brain


def tool_search_doc_hub(query: str, user_role: str, top_k: int = 5) -> dict[str, Any]:
    validate_user_role(user_role)
    result = search_dochub(query=query, user_role=user_role, top_k=top_k)
    append_audit_event(
        {
            "tool": "search_doc_hub",
            "user_role": user_role,
            "query": query,
            "authorized_count": result["authorized_count"],
            "rbac_blocked_matches": result["rbac_blocked_matches"],
        }
    )
    return result


def tool_check_plm_bom(voltage_kv: str, power_mva: float, user_role: str, standard: str | None = None) -> dict[str, Any]:
    validate_user_role(user_role)
    result = find_matching_bom(voltage_kv=voltage_kv, power_mva=power_mva, standard=standard)
    append_audit_event(
        {
            "tool": "check_plm_bom",
            "user_role": user_role,
            "voltage_kv": voltage_kv,
            "power_mva": power_mva,
            "matched_bom": result["bom"]["bom_id"] if result else None,
            "match_quality": result["match"]["quality"] if result else None,
            "obsolete_count": len(result["obsolete_alerts"]) if result else 0,
        }
    )
    return result or {}


def tool_query_second_brain(voltage_kv: str, standard: str, user_role: str) -> dict[str, Any]:
    validate_user_role(user_role)
    result = query_second_brain(voltage_kv=voltage_kv, standard=standard, user_role=user_role)
    append_audit_event(
        {
            "tool": "query_second_brain",
            "user_role": user_role,
            "active_memory_count": len(result["active_memories"]),
            "expired_filtered": result["expired_memories_filtered"],
            "rbac_blocked": result["rbac_blocked_memories"],
        }
    )
    return result


def tool_generate_parametric_cad(
    rfq_ref: str,
    voltage_kv: float,
    power_mva: float,
    include_acoustic_shield: bool,
    user_role: str,
) -> dict[str, Any]:
    validate_user_role(user_role)
    result = generate_parametric_cad_package(
        rfq_ref=rfq_ref,
        voltage_kv=voltage_kv,
        power_mva=power_mva,
        include_acoustic_shield=include_acoustic_shield,
    )
    append_audit_event(
        {
            "tool": "generate_parametric_cad",
            "user_role": user_role,
            "rfq_ref": rfq_ref,
            "scad_path": result["scad_path"],
            "svg_path": result["svg_path"],
        }
    )
    return result

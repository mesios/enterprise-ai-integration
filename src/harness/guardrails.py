"""Enterprise AI Guardrails: RBAC Policy, IP Leakage Scanner, Schema Validator & HITL."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import AUDIT_LOG_PATH, VALID_ROLES

RESTRICTED_IP_PATTERNS = [
    r"SECRET-CORE-ALPHA-\d+",
    r"TRADE_SECRET_RD_ONLY",
]


def validate_user_role(user_role: str) -> None:
    if user_role not in VALID_ROLES:
        raise PermissionError(f"Invalid or unauthorized role: '{user_role}'. Allowed: {sorted(VALID_ROLES)}")


# Data classification beats user rights: R&D-only content never leaves for an external model,
# whoever asks. The scanner is run with this pseudo-role on anything sent to an LLM API.
EXTERNAL_LLM_ROLE = "external_llm_api"
RD_ONLY_ROLES = {"rd_lead", "admin"}


def is_egress_restricted(text: str, allowed_roles: list[str] | None) -> bool:
    """True if this item must stay on-premise: trade-secret markers, or readable by R&D/admin only."""
    if scan_for_ip_leakage(text, EXTERNAL_LLM_ROLE):
        return True
    return bool(allowed_roles) and set(allowed_roles) <= RD_ONLY_ROLES


def scan_for_ip_leakage(payload_text: str, user_role: str) -> list[str]:
    """Detects restricted R&D trade secrets leaking into non-R&D outputs."""
    if user_role in {"rd_lead", "admin"}:
        return []
    violations = []
    for pattern in RESTRICTED_IP_PATTERNS:
        if re.search(pattern, payload_text):
            violations.append(pattern)
    return violations


def evaluate_hitl_triggers(
    obsolete_alerts: list[dict[str, Any]],
    compliance_matrix: list[dict[str, Any]],
) -> dict[str, Any]:
    """Determines whether Human-in-the-Loop (HITL) engineering sign-off is mandatory."""
    reasons = []
    if obsolete_alerts:
        parts = ", ".join(a["obsolete_part_id"] for a in obsolete_alerts)
        reasons.append(f"PLM obsolescence detected on reference BOM ({parts}) — ECO replacement approval required.")

    deviations = [row for row in compliance_matrix if row["status"] in {"DEVIATION_MITIGATION_REQUIRED", "NON_COMPLIANT"}]
    for d in deviations:
        reasons.append(f"Technical deviation on '{d['requirement']}': {d['notes']}")

    return {
        "hitl_required": len(reasons) > 0,
        "approver_role": "engineering_lead" if reasons else None,
        "reasons": reasons,
    }


def append_audit_event(event: dict[str, Any], log_path: Path = AUDIT_LOG_PATH) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        **event,
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

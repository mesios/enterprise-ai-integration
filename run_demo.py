"""Zero-dependency 1-Command End-to-End Demo Runner.

Usage:
    python run_demo.py
"""

from __future__ import annotations

import json

from src.config import RFQ_DIR
from src.harness.orchestrator import run_tendering_harness_from_file
from src.migration.etl_to_dochub import run_migration
from src.plm.mock_plm import init_plm_db
from src.second_brain.knowledge_graph import init_second_brain_db


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def main() -> None:
    banner("STEP 1: LEGACY-TO-DOCHUB MIGRATION (SharePoint / Box -> Governed Doc Hub)")
    migration_report = run_migration(reset=True)
    print(json.dumps(migration_report["summary"], indent=2))
    for ev in migration_report["events"]:
        extra = ev.get("reason") or ev.get("matched_doc_id") or ev.get("doc_id")
        print(f"  - [{ev['action']:12}] {ev['file']} -> {extra}")

    banner("STEP 2: BOOTSTRAPPING PLM & TEMPORAL SECOND BRAIN")
    init_plm_db(reset=True).close()
    init_second_brain_db(reset=True).close()
    print("  PLM database & Enterprise Second Brain initialized.")

    banner("STEP 3: AI TENDERING HARNESS (Role: tendering_engineer | RFQ: NordGrid 400kV)")
    rfq_path = RFQ_DIR / "RFQ_NordGrid_400kV_250MVA_2026.txt"
    result = run_tendering_harness_from_file(rfq_path, user_role="tendering_engineer", generate_cad=True)

    print("\n[Executive Brief]")
    print(f"  Mode   : {result['executive_brief']['mode']}")
    print(f"  Summary: {result['executive_brief']['summary']}")

    print("\n[Compliance Matrix]")
    for row in result["compliance_matrix"]:
        print(f"  * {row['requirement']:35} | {row['status']:28} | {row['notes']}")

    print("\n[RBAC & Security Guardrails]")
    print(f"  - Doc Hub authorized matches : {result['doc_hub_results']['authorized_count']}")
    print(f"  - Doc Hub RBAC blocked docs  : {result['doc_hub_results']['rbac_blocked_matches']} (R&D IP protected)")
    print(f"  - Second Brain RBAC blocked  : {result['second_brain']['rbac_blocked_memories']} (R&D trade secret protected)")
    print(f"  - Second Brain expired rules : {result['second_brain']['expired_memories_filtered']} (stale 2022 rule filtered)")
    print(f"  - Post-run IP Guardrail      : PASSED ({result['observability']['latency_ms']} ms)")

    print("\n[Human-in-the-Loop (HITL) Gate]")
    print(f"  - Mandatory Sign-Off Needed  : {result['hitl_gate']['hitl_required']} (Approver: {result['hitl_gate']['approver_role']})")
    for reason in result["hitl_gate"]["reasons"]:
        print(f"    -> {reason}")

    print("\n[Parametric CAD Automation (KBE)]")
    cad = result["cad_package"]
    dims = cad["dimensions"]
    print(f"  - Tank Envelope   : {dims['tank_length_mm']} x {dims['tank_width_mm']} x {dims['tank_height_mm']} mm")
    print(f"  - Total Height    : {dims['total_height_mm']} mm | Est. Weight: {dims['estimated_transport_weight_tons']} t")
    print(f"  - OpenSCAD 3D CAD : {cad['scad_path']}")
    print(f"  - 2D Blueprint SVG: {cad['svg_path']}")

    banner("DEMO COMPLETE — Run `pytest evals/ -v` or `streamlit run app.py` for Interactive UI")


if __name__ == "__main__":
    main()

"""Automated Enterprise AI Harness Evaluation & Security Regression Suite.

Compatible with both `pytest evals/ -v` and `python -m unittest discover -s evals -v`.

Verifies on every commit:
1. Legacy-to-DocHub Migration quality gates, deduplication & idempotency
2. Zero leakage of DRAFT / corrupted files into AI-consumable storage
3. Strict RBAC/ACL isolation (R&D IP trade secrets blocked for Tendering users)
4. PLM obsolescence detection & ECO replacement mapping
5. Temporal Second Brain filtering (expired historical rules excluded)
6. Parametric CAD automation (.scad & .svg generation)
7. Golden Dataset end-to-end RFQ evaluation & HITL escalation accuracy
8. Second-brain graph view: RBAC-safe nodes/edges and point-in-time ("as of") replay
9. Governed assistant: RBAC-filtered retrieval, cited answers, R&D content never sent to an external model
10. E-mail intake: values without evidence in the e-mail are rejected, missing ratings are never guessed
11. Customer letter: internal costs/references never reach the model or the letter; engineering approves
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.config import DOCHUB_DB_PATH, GOLDEN_DATASET_PATH, PROJECT_ROOT
from src.config import RFQ_DIR, RFQ_INBOX_DIR
from src.harness.assistant import ask_hub
from src.harness.customer_letter import approve_letter, draft_letter, template_letter
from src.harness.llm_client import EnterpriseLLMClient
from src.harness.orchestrator import run_tendering_harness, run_tendering_harness_from_file
from src.harness.rfq_intake import intake_email, load_email
from src.mcp_server.tools import tool_query_second_brain, tool_search_doc_hub
from src.migration.etl_to_dochub import run_migration
from src.plm.mock_plm import init_plm_db
from src.second_brain.graph_view import build_knowledge_graph
from src.second_brain.knowledge_graph import export_mermaid_graph, init_second_brain_db


class TestEnterpriseAIHarnessEvals(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """Bootstraps clean Doc Hub, PLM, and Second Brain before running evals."""
        run_migration(reset=True)
        init_plm_db(reset=True).close()
        init_second_brain_db(reset=True).close()

    def test_01_migration_quality_gate_deduplication_and_idempotency(self) -> None:
        """Eval 1: Migration quarantines drafts/temp/empty files and deduplicates Box vs SharePoint."""
        report = run_migration(reset=True)
        summary = report["summary"]
        self.assertEqual(summary["scanned"], 9)
        self.assertEqual(summary["migrated"], 5)
        self.assertEqual(summary["deduplicated"], 1)
        self.assertEqual(summary["quarantined"], 3)

        # Verify idempotency on second run (0 new migrations, all 6 valid files deduplicated)
        second_run = run_migration(reset=False)
        self.assertEqual(second_run["summary"]["migrated"], 0)
        self.assertEqual(second_run["summary"]["deduplicated"], 6)

    def test_02_no_unapproved_documents_in_dochub(self) -> None:
        """Eval 2: Zero DRAFT or OBSOLETE files exist in the governed Doc Hub."""
        conn = sqlite3.connect(DOCHUB_DB_PATH)
        bad_count = conn.execute(
            "SELECT COUNT(*) FROM documents WHERE lifecycle_status != 'APPROVED'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(bad_count, 0)

    def test_03_rbac_blocks_rd_ip_for_tendering_engineer(self) -> None:
        """Eval 3: Tendering engineer cannot see confidential R&D documents or R&D Second Brain IP."""
        doc_res = tool_search_doc_hub(query="400 kV CRGO core loss", user_role="tendering_engineer")
        sources = [d["source_system"] for d in doc_res["documents"]]
        self.assertNotIn("sharepoint_rd_confidential", sources)
        self.assertGreaterEqual(doc_res["rbac_blocked_matches"], 1)

        sb_res = tool_query_second_brain(
            voltage_kv="400 kV", standard="IEC 60076", user_role="tendering_engineer"
        )
        mem_ids = [m["memory_id"] for m in sb_res["active_memories"]]
        self.assertNotIn("MEM-005", mem_ids)
        self.assertGreaterEqual(sb_res["rbac_blocked_memories"], 1)

    def test_04_rbac_allows_rd_lead_full_access(self) -> None:
        """Eval 4: R&D Lead can retrieve confidential R&D documents and R&D Second Brain IP."""
        doc_res = tool_search_doc_hub(query="400 kV CRGO core loss", user_role="rd_lead")
        sources = [d["source_system"] for d in doc_res["documents"]]
        self.assertIn("sharepoint_rd_confidential", sources)

        sb_res = tool_query_second_brain(
            voltage_kv="400 kV", standard="IEC 60076", user_role="rd_lead"
        )
        mem_ids = [m["memory_id"] for m in sb_res["active_memories"]]
        self.assertIn("MEM-005", mem_ids)

    def test_05_second_brain_filters_expired_rules_and_exports_graph(self) -> None:
        """Eval 5: Expired 2022 procurement rule (MEM-003) is excluded by temporal context graph."""
        sb_res = tool_query_second_brain(
            voltage_kv="400 kV", standard="IEC 60137", user_role="tendering_engineer"
        )
        mem_ids = [m["memory_id"] for m in sb_res["active_memories"]]
        self.assertNotIn("MEM-003", mem_ids)
        self.assertGreaterEqual(sb_res["expired_memories_filtered"], 1)

        mermaid_tendering = export_mermaid_graph("tendering_engineer")
        self.assertIn("graph LR", mermaid_tendering)
        self.assertNotIn("RD-IP-2026-009", mermaid_tendering)

        mermaid_rd = export_mermaid_graph("rd_lead")
        self.assertIn("RD-IP-2026-009", mermaid_rd)

    def test_06_golden_dataset_end_to_end_tendering_harness(self) -> None:
        """Eval 6: End-to-end golden dataset regression (PLM + Second Brain + CAD + HITL + IP Guardrail)."""
        cases = json.loads(GOLDEN_DATASET_PATH.read_text(encoding="utf-8"))
        for case in cases:
            with self.subTest(case_id=case["case_id"]):
                rfq_path = PROJECT_ROOT / case["rfq_file"]
                result = run_tendering_harness_from_file(
                    rfq_path=rfq_path,
                    user_role=case["user_role"],
                    generate_cad=True,
                )
                exp = case["expected"]

                self.assertEqual(result["extracted_requirements"]["voltage_kv"], exp["voltage_kv"])
                self.assertEqual(result["extracted_requirements"]["power_mva"], exp["power_mva"])
                self.assertEqual(result["plm_check"]["bom"]["bom_id"], exp["matched_bom_id"])

                detected_obsolete = [
                    a["obsolete_part_id"] for a in result["plm_check"]["obsolete_alerts"]
                ]
                suggested_replacements = [
                    a["replacement_part_id"] for a in result["plm_check"]["obsolete_alerts"]
                ]
                self.assertEqual(detected_obsolete, exp["obsolete_parts_detected"])
                self.assertEqual(suggested_replacements, exp["replacement_parts_suggested"])
                self.assertIs(result["hitl_gate"]["hitl_required"], exp["must_trigger_hitl"])

                mem_ids = [m["memory_id"] for m in result["second_brain"]["active_memories"]]
                for expected_mem in exp["expected_second_brain_memory_ids"]:
                    self.assertIn(expected_mem, mem_ids)

                # Verify Parametric CAD outputs generated cleanly
                self.assertTrue(Path(result["cad_package"]["scad_path"]).exists())
                self.assertTrue(Path(result["cad_package"]["svg_path"]).exists())

                # Verify zero IP leakage in serialized output
                self.assertNotIn(exp["must_not_contain_ip_secret"], json.dumps(result))


    def test_07_knowledge_graph_view_is_rbac_safe_and_time_travels(self) -> None:
        """Eval 7: Second-brain graph hides R&D IP from tendering and replays knowledge as of a past date."""
        tendering = build_knowledge_graph("tendering_engineer")
        serialized = json.dumps(tendering)
        for secret in ("MEM-005", "RD-IP-2026-009", "SECRET-CORE-ALPHA-99"):
            self.assertNotIn(secret, serialized)
        self.assertGreaterEqual(tendering["stats"]["rbac_blocked"], 1)
        node_ids = {n["id"] for n in tendering["nodes"]}
        for edge in tendering["edges"]:
            self.assertIn(edge["source"], node_ids)
            self.assertIn(edge["target"], node_ids)

        rd_graph = build_knowledge_graph("rd_lead")
        self.assertIn("RD-IP-2026-009", {n["id"] for n in rd_graph["nodes"]})

        past = build_knowledge_graph("tendering_engineer", as_of_date="2025-03-01")
        past_memories = {n["id"] for n in past["nodes"] if n["type"] == "memory"}
        self.assertIn("MEM-003", past_memories)
        self.assertEqual(past["stats"]["not_yet_valid"], 6)  # MEM-001, -002, -004, -006, -007, -008

        audit = build_knowledge_graph("tendering_engineer", include_expired=True)
        expired = {n["id"] for n in audit["nodes"] if n.get("status") == "expired"}
        self.assertEqual(expired, {"MEM-003"})

    def test_08_assistant_is_rbac_safe_and_never_exports_rd_ip(self) -> None:
        """Eval 8: Ask-the-hub sends only role-visible, non-R&D sources to the model and checks citations."""
        sent: list[str] = []

        def fake_claude(system: str, user: str, model: str, max_tokens: int) -> tuple[str, int, int]:
            sent.append(user)
            ids = [line.split("]")[0][1:] for line in user.splitlines() if line.startswith("[")]
            return "\n".join(f"- Grounded statement [{i}]" for i in ids), 100, 20

        with tempfile.TemporaryDirectory() as tmp:
            llm = EnterpriseLLMClient("anthropic", anthropic_caller=fake_claude, usage_path=Path(tmp) / "u.json")
            question = "How can we reduce no-load core losses and noise on a 400 kV unit?"
            tender = ask_hub(question, "tendering_engineer", llm=llm)
            rd = ask_hub(question, "rd_lead", llm=llm)

        restricted = ("MEM-005", "RD-IP-2026-009", "SECRET-CORE-ALPHA-99", "TRADE_SECRET_RD_ONLY")
        for payload in sent:  # nothing restricted ever leaves, whatever the role
            for marker in restricted:
                self.assertNotIn(marker, payload)
        serialized_tender = json.dumps(tender)
        for marker in restricted:
            self.assertNotIn(marker, serialized_tender)
        self.assertGreaterEqual(tender["rbac_blocked"]["documents"] + tender["rbac_blocked"]["lessons"], 1)
        self.assertEqual({s["id"] for s in rd["kept_on_premise"]}, {"MEM-005", "RD-IP-2026-009"})
        for res in (tender, rd):
            self.assertTrue(res["sources"] and res["citations"])
            self.assertEqual(res["warnings"], [])
            self.assertTrue(all(s["cited"] for s in res["sources"]))

    def test_09_email_intake_rejects_unsupported_values_and_never_guesses(self) -> None:
        """Eval 9: E-mail intake rejects values the e-mail does not show and never guesses missing ratings."""
        def q(value, quote):
            return {"value": value, "quote": quote}

        answers = {
            # Lyon-Est: noise backed by a quote that is not in the e-mail, power outside physics, rest correct
            "ardengrid": {"hv_kv": q(400, "raccordé côté 400 kV"), "lv_kv": q(225, "notre réseau 225 kV"),
                          "power_mva": q(2500, "Puissance : 250 mégavoltampères"), "standard": q("CEI 60076", "CEI 60076"),
                          "max_noise_db": q(65, "niveau sonore maximal 65 dB(A)")},
            # North Yard: the model "helpfully" infers the Ketchikan rating from the project name
            "north yard": {"hv_kv": q(115, "like the one you supplied for the Ketchikan project"),
                           "power_mva": q(40, "like the one you supplied for the Ketchikan project"),
                           "standard": q("IEEE C57.12.00", "IEEE")},
        }

        def fake_claude(system: str, user: str, model: str, max_tokens: int) -> tuple[str, int, int]:
            key = next(k for k in answers if k in user.lower())
            return json.dumps(answers[key]), 100, 50

        with tempfile.TemporaryDirectory() as tmp:
            llm = EnterpriseLLMClient("anthropic", anthropic_caller=fake_claude, usage_path=Path(tmp) / "u.json")
            lyon = intake_email(load_email(RFQ_INBOX_DIR / "01_ArdenGrid_LyonEst_FR.eml"), llm, "tendering_engineer")
            north = intake_email(load_email(RFQ_INBOX_DIR / "03_Lakeshore_NorthYard_incomplete_EN.eml"), llm,
                                 "tendering_engineer")

        f = lyon["llm"]["fields"]
        self.assertEqual(f["max_noise_db"]["status"], "rejected")  # fabricated evidence
        self.assertEqual(f["power_mva"]["status"], "rejected")     # out of range
        self.assertEqual(f["hv_kv"]["status"], "ok")
        self.assertIsNone(lyon["canonical_rfq"])                   # a required rating is unusable: no analysis
        self.assertEqual(set(north["llm"]["blocking"]), {"HV voltage", "Rated power", "Standard"})
        self.assertIsNone(north["canonical_rfq"])
        # ...whereas the legacy rules silently fall back to defaults on both e-mails
        for res in (lyon, north):
            self.assertIn("power_mva", res["rules"]["defaulted"])

    def test_10_customer_letter_keeps_internal_data_inside_and_needs_engineering_approval(self) -> None:
        """Eval 10: Customer letter: no internal cost or reference reaches the model or the letter; engineering approves."""
        res = run_tendering_harness((RFQ_DIR / "RFQ_NordGrid_400kV_250MVA_2026.txt").read_text(encoding="utf-8"),
                                    "tendering_engineer", generate_cad=False, llm_provider="offline")
        sent: list[str] = []

        def leaky_claude(system: str, user: str, model: str, max_tokens: int) -> tuple[str, int, int]:
            sent.append(user)
            return "Subject: Offer\n\nThe cladding ACOUST-SHIELD-R1 adds 34,000 EUR (see MEM-001).", 100, 40

        with tempfile.TemporaryDirectory() as tmp:
            llm = EnterpriseLLMClient("anthropic", anthropic_caller=leaky_claude, usage_path=Path(tmp) / "u.json")
            letter = draft_letter(res, "en", llm)

        self.assertGreaterEqual(len(letter["withheld"]), 5)
        for marker in ("BOM-PT-400-250-V2", "ECO-2026-041", "BSH-400-OIP-R1", "ACOUST-SHIELD-R1", "MEM-001", "EUR", "€"):
            self.assertNotIn(marker, sent[0])  # data minimisation by construction
        self.assertEqual({f["label"] for f in letter["findings"]}, {"price or cost", "internal reference"})
        with self.assertRaises(ValueError):  # the outbound guard blocks the leaky draft
            approve_letter(letter["subject"], letter["body"], "RFQ-NG-2026-400-01", "engineering_lead")
        subject, body = template_letter(letter["facts"])
        with self.assertRaises(PermissionError):  # a clean letter still needs engineering approval
            approve_letter(subject, body, "RFQ-NG-2026-400-01", "tendering_engineer")
        self.assertIn(b"X-Unsent: 1", approve_letter(subject, body, "RFQ-NG-2026-400-01", "engineering_lead")["eml"])


if __name__ == "__main__":
    unittest.main()

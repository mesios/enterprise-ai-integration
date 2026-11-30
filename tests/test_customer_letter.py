"""Unit tests for the customer clarification letter (facts, outbound guard, approval). No network."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.config import RFQ_DIR
from src.harness.customer_letter import (
    approve_letter,
    build_facts,
    draft_letter,
    scan_customer_outbound,
    template_letter,
    unsupported_numbers,
)
from src.harness.llm_client import EnterpriseLLMClient
from src.harness.orchestrator import run_tendering_harness
from src.migration.etl_to_dochub import run_migration
from src.plm.mock_plm import init_plm_db
from src.second_brain.knowledge_graph import init_second_brain_db

FR_RFQ = """RFQ Reference: AG-2026-0412
Customer: ArdenGrid
Rated Voltage: 400/225 kV
Rated Power: 250 MVA
Applicable Standards: IEC 60076
Maximum Sound Power Level: <= 60 dB(A)
"""


def fake_llm(answer: str, tmp: str, sent: list[str]) -> EnterpriseLLMClient:
    def caller(system, user, model, max_tokens):
        sent.append(system + "\n" + user)
        return answer, 600, 250
    return EnterpriseLLMClient("anthropic", anthropic_caller=caller, usage_path=Path(tmp) / "usage.json")


class TestCustomerLetter(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        run_migration(reset=True)
        init_plm_db(reset=True).close()
        init_second_brain_db(reset=True).close()
        cls.nordgrid = run_tendering_harness((RFQ_DIR / "RFQ_NordGrid_400kV_250MVA_2026.txt").read_text(encoding="utf-8"),
                                             "tendering_engineer", generate_cad=False, llm_provider="offline")
        cls.fr = run_tendering_harness(FR_RFQ, "tendering_engineer", generate_cad=False, llm_provider="offline")

    def test_facts_are_customer_safe(self) -> None:
        facts = build_facts(self.nordgrid, "en")
        self.assertEqual(scan_customer_outbound(json.dumps(facts)), [])
        self.assertEqual({p["topic"] for p in facts["points"]}, {"acoustic", "bushings"})

    def test_noise_limit_out_of_reach_asks_the_customer(self) -> None:
        facts = build_facts(self.fr, "fr")  # 65 dB(A) - 4 dB(A) = 61 > 60
        acoustic = next(p for p in facts["points"] if p["topic"] == "acoustic")
        self.assertIn("au-dessus de votre limite de 60 dB(A)", acoustic["position"])
        self.assertIn("pression acoustique", acoustic["question"])
        subject, body = template_letter(facts)
        self.assertIn("AG-2026-0412", subject)
        self.assertIn("Madame, Monsieur", body)

    def test_rating_outside_the_range_is_raised_without_internal_data(self) -> None:
        partial = run_tendering_harness(FR_RFQ.replace("400/225 kV", "220/66 kV").replace("250 MVA", "160 MVA"),
                                        "tendering_engineer", generate_cad=False, llm_provider="offline")
        facts = build_facts(partial, "fr")
        rating = next(p for p in facts["points"] if p["topic"] == "rating")
        self.assertIn("220/66 kV, 160 MVA", rating["position"])
        self.assertIn("adapterons", rating["position"])
        self.assertEqual(scan_customer_outbound(json.dumps(facts, ensure_ascii=False)), [])  # no BOM id, no 100 MVA
        self.assertNotIn("100 MVA", json.dumps(facts))
        subject, body = template_letter(facts)
        self.assertEqual(unsupported_numbers(body, facts), [])
        self.assertTrue(scan_customer_outbound("Based on LTC-230-VAC-R1."))

    def test_outbound_guard(self) -> None:
        bad = "Cladding option +34,000 EUR (ACOUST-SHIELD-R1, see MEM-001); our margin is thin. SECRET-CORE-ALPHA-99"
        labels = {f["label"] for f in scan_customer_outbound(bad)}
        self.assertEqual(labels, {"price or cost", "internal reference", "internal wording", "R&D trade secret"})
        ok = "Your reference AG-2026-0412: 62 dB(A) per IEC 60076-10, 400/225 kV, 250 MVA, IEEE C57.12.00."
        self.assertEqual(scan_customer_outbound(ok), [])

    def test_unsupported_numbers(self) -> None:
        facts = build_facts(self.nordgrid, "en")
        self.assertEqual(unsupported_numbers("We expect 61 dB(A) and can deliver in 9 months or 10 weeks.", facts), [])
        self.assertEqual(unsupported_numbers("Delivery within 44 weeks.", facts), ["44"])

    def test_offline_draft_uses_the_template(self) -> None:
        letter = draft_letter(self.nordgrid, "en", EnterpriseLLMClient("offline"))
        self.assertEqual(letter["mode"], "deterministic_template")
        self.assertEqual(letter["findings"], [])
        self.assertIn("BOM-PT-400-250-V2", letter["withheld"])
        self.assertIn("34,000 EUR", letter["withheld"])

    def test_model_never_sees_internal_data_and_bad_drafts_are_blocked(self) -> None:
        sent: list[str] = []
        leaky = "Subject: Clarifications\n\nDear customer, the cladding (ACOUST-SHIELD-R1) adds 34,000 EUR."
        with tempfile.TemporaryDirectory() as tmp:
            letter = draft_letter(self.nordgrid, "en", fake_llm(leaky, tmp, sent),
                                  reply_subject="RFQ-NG-2026-400-01 quotation")
        for item in letter["withheld"]:
            self.assertNotIn(item.replace("material cost ", ""), sent[0])
        self.assertEqual(letter["subject"], "RE: RFQ-NG-2026-400-01 quotation")
        self.assertTrue(letter["findings"])
        with self.assertRaises(ValueError):
            approve_letter(letter["subject"], letter["body"], "RFQ-NG-2026-400-01", "engineering_lead")

    def test_only_engineering_lead_approves_and_eml_is_a_draft(self) -> None:
        subject, body = template_letter(build_facts(self.nordgrid, "en"))
        with self.assertRaises(PermissionError):
            approve_letter(subject, body, "RFQ-NG-2026-400-01", "tendering_engineer")
        rec = approve_letter(subject, body, "RFQ-NG-2026-400-01", "engineering_lead", "buyer@nordgrid.example")
        self.assertEqual(len(rec["sha256"]), 64)
        eml = rec["eml"].decode("utf-8")
        self.assertIn("X-Unsent: 1", eml)
        self.assertIn("To: buyer@nordgrid.example", eml)


if __name__ == "__main__":
    unittest.main()

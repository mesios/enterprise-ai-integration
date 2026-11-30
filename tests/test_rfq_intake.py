"""Unit tests for the e-mail RFQ intake (rules vs Claude, validation in code). No network."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.config import RFQ_INBOX_DIR
from src.harness.llm_client import EnterpriseLLMClient
from src.harness.orchestrator import parse_rfq_requirements
from src.harness.rfq_intake import (
    blocking_fields,
    intake_email,
    load_email,
    number_words,
    numbers_in,
    rules_extraction,
    validate_extraction,
)
from src.plm.mock_plm import init_plm_db

FR_MAIL = RFQ_INBOX_DIR / "01_ArdenGrid_LyonEst_FR.eml"
EN_MAIL = RFQ_INBOX_DIR / "02_Lakeshore_Riverside_EN.eml"
INCOMPLETE_MAIL = RFQ_INBOX_DIR / "03_Lakeshore_NorthYard_incomplete_EN.eml"


def q(value, quote):
    return {"value": value, "quote": quote}


NULL = {"value": None, "quote": None}
FR_ANSWER = {
    "customer": q("ArdenGrid", "Le service Achats – ArdenGrid"), "rfq_ref": q("AG-2026-0412", "notre réf. AG-2026-0412"),
    "hv_kv": q(400, "raccordé côté 400 kV"), "lv_kv": q(225, "notre réseau 225 kV"),
    "power_mva": q(250, "Puissance : 250 mégavoltampères"), "standard": q("CEI 60076", "CEI 60076 (toutes parties)"),
    "cooling": q("ONAN/ONAF", "Refroidissement ONAN/ONAF"), "max_noise_db": q(62, "inférieur à soixante-deux décibels A"),
    "oil_free_bushings": q(True, "merci de prévoir des traversées sèches de type RIP"),
    "delivery_months": q(14, "Livraison souhaitée : 14 mois après la commande"),
    "language": "fr", "open_questions": ["La limite de 62 dB(A) est-elle stricte ?"],
}


def fake_llm(answer: str, tmp: str, sent: list[str] | None = None) -> EnterpriseLLMClient:
    def caller(system, user, model, max_tokens):
        if sent is not None:
            sent.append(user)
        return answer, 800, 300
    return EnterpriseLLMClient("anthropic", anthropic_caller=caller, usage_path=Path(tmp) / "usage.json")


class TestNumberEvidence(unittest.TestCase):
    def test_number_words_french_and_english(self) -> None:
        self.assertEqual(number_words("inférieur à soixante-deux décibels"), [62.0])
        self.assertEqual(number_words("deux cent vingt-cinq kV"), [225.0])
        self.assertEqual(number_words("quatre-vingt-dix-sept"), [97.0])
        self.assertEqual(number_words("forty MVA"), [40.0])
        self.assertEqual(number_words("two hundred and fifty MVA"), [250.0])

    def test_numbers_in_quote(self) -> None:
        self.assertEqual(numbers_in("115 kV down to 13,8 kV"), {115.0, 13.8})
        self.assertIn(12.0, numbers_in("within a year of PO", "delivery_months"))
        self.assertIn(18.0, numbers_in("1,5 ans", "delivery_months"))


class TestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.mail = load_email(FR_MAIL)

    def test_good_answer_is_fully_verified(self) -> None:
        checked = validate_extraction(FR_ANSWER, self.mail["text"])
        statuses = {k: v["status"] for k, v in checked["fields"].items()}
        self.assertEqual(set(statuses.values()), {"ok"}, statuses)
        self.assertEqual(checked["fields"]["standard"]["value"], "IEC 60076")  # CEI normalised
        self.assertEqual(checked["language"], "fr")

    def test_fabricated_quote_out_of_range_and_wrong_type_are_rejected(self) -> None:
        bad = dict(FR_ANSWER, max_noise_db=q(60, "maximum 60 dB(A)"),       # quote not in the e-mail
                   power_mva=q(2500, "Puissance : 250 mégavoltampères"),     # out of range
                   delivery_months=q("soon", "Livraison souhaitée"))          # wrong type
        f = validate_extraction(bad, self.mail["text"])["fields"]
        self.assertEqual(f["max_noise_db"]["status"], "rejected")
        self.assertEqual(f["power_mva"]["status"], "rejected")
        self.assertEqual(f["delivery_months"]["status"], "rejected")
        self.assertIn("Rated power", blocking_fields(f))

    def test_required_number_not_in_quote_is_a_guess(self) -> None:
        guess = dict(FR_ANSWER, power_mva=q(300, "Puissance : 250 mégavoltampères"),
                     max_noise_db=q(61, "inférieur à soixante-deux décibels A"))
        f = validate_extraction(guess, self.mail["text"])["fields"]
        self.assertEqual(f["power_mva"]["status"], "rejected")   # required: never used
        self.assertEqual(f["max_noise_db"]["status"], "check")   # optional: flagged for review

    def test_lv_above_hv_is_flagged(self) -> None:
        swapped = dict(FR_ANSWER, hv_kv=q(225, "notre réseau 225 kV"), lv_kv=q(400, "raccordé côté 400 kV"))
        self.assertEqual(validate_extraction(swapped, self.mail["text"])["fields"]["lv_kv"]["status"], "check")


class TestIntake(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.plm = Path(cls.tmp.name) / "plm.db"
        init_plm_db(cls.plm).close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_rules_silently_default_on_free_text(self) -> None:
        rules = rules_extraction(load_email(FR_MAIL)["text"], plm_db=self.plm)
        self.assertIn("power_mva", rules["defaulted"])
        self.assertEqual(rules["fields"]["power_mva"]["value"], 40.0)
        self.assertEqual(rules["bom"], "BOM-PT-132-40-V1")  # the wrong product...
        self.assertEqual(rules["bom_quality"], "indicative")  # ...now at least flagged as indicative

    def test_validated_extraction_feeds_the_existing_harness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sent: list[str] = []
            res = intake_email(load_email(FR_MAIL), fake_llm("```json\n" + json.dumps(FR_ANSWER) + "\n```", tmp, sent),
                               "tendering_engineer", plm_db=self.plm)
        self.assertEqual((res["llm"]["bom"], res["llm"]["bom_quality"]), ("BOM-PT-400-250-V2", "exact"))
        self.assertIn("<email>", sent[0])
        req = parse_rfq_requirements(res["canonical_rfq"])
        self.assertEqual((req["voltage_kv"], req["power_mva"], req["max_noise_db"]), ("400/225 kV", 250.0, 62.0))
        self.assertTrue(req["requires_oil_free_rip_bushing"])
        self.assertEqual(req["rfq_ref"], "AG-2026-0412")

    def test_missing_ratings_block_the_analysis(self) -> None:
        answer = {"customer": q("Lakeshore Municipal Power", "Lakeshore Municipal Power - Ops Engineering"),
                  "hv_kv": NULL, "power_mva": NULL, "standard": q("IEEE", "IEEE"), "language": "en",
                  "open_questions": ["What are the rated voltages and power?"]}
        with tempfile.TemporaryDirectory() as tmp:
            res = intake_email(load_email(INCOMPLETE_MAIL), fake_llm(json.dumps(answer), tmp), "tendering_engineer",
                               plm_db=self.plm)
        self.assertEqual(set(res["llm"]["blocking"]), {"HV voltage", "Rated power", "Standard"})
        self.assertIsNone(res["canonical_rfq"])
        self.assertEqual(res["rules"]["bom"], "BOM-PT-132-40-V1")  # the rules would have guessed

    def test_offline_and_invalid_answers_produce_nothing(self) -> None:
        mail = load_email(EN_MAIL)
        offline = intake_email(mail, EnterpriseLLMClient("offline"), "tendering_engineer", plm_db=self.plm)
        self.assertEqual(offline["llm"]["mode"], "offline")
        self.assertIsNone(offline["llm"]["fields"])
        self.assertIsNone(offline["canonical_rfq"])
        with tempfile.TemporaryDirectory() as tmp:
            junk = intake_email(mail, fake_llm("Sure! The unit is 40 MVA.", tmp), "tendering_engineer", plm_db=self.plm)
        self.assertIn("answer rejected", junk["llm"]["reason"])
        self.assertIsNone(junk["canonical_rfq"])

    def test_restricted_marker_in_email_is_never_sent(self) -> None:
        mail = load_email(EN_MAIL)
        mail["text"] += "\nFW: internal note SECRET-CORE-ALPHA-99\n"
        with tempfile.TemporaryDirectory() as tmp:
            sent: list[str] = []
            res = intake_email(mail, fake_llm("{}", tmp, sent), "tendering_engineer", plm_db=self.plm)
        self.assertEqual(sent, [])
        self.assertEqual(res["llm"]["mode"], "blocked_before_send")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the PLM system of record: CSV seed validation, strict BOM matching, post-ECO figures."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from src.config import PLM_SEED_DIR, RFQ_DIR
from src.harness.orchestrator import build_compliance_matrix, run_tendering_harness
from src.plm.mock_plm import (
    PLMSeedError,
    assess_match,
    find_matching_bom,
    init_plm_db,
    list_all_parts,
    load_seed,
    standard_family,
)


class TestSeed(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.seed = Path(self.tmp.name) / "plm"
        shutil.copytree(PLM_SEED_DIR, self.seed)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _append(self, name: str, line: str) -> None:
        with (self.seed / name).open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def test_shipped_seed_is_consistent(self) -> None:
        parts, boms, items = load_seed(PLM_SEED_DIR)
        self.assertGreaterEqual(len(boms), 6)
        part_ids = {p[0] for p in parts}
        self.assertTrue(all(i[1] in part_ids for i in items))
        for p in parts:
            if p[4] == "OBSOLETE":
                self.assertIn(p[8], part_ids)

    def test_unknown_part_in_bom_is_rejected_with_its_line(self) -> None:
        self._append("bom_items.csv", "BOM-PT-400-250-V2,BSH-999-XYZ-R1,3")
        with self.assertRaises(PLMSeedError) as ctx:
            load_seed(self.seed)
        self.assertIn("unknown part BSH-999-XYZ-R1", str(ctx.exception))
        self.assertIn("bom_items.csv line", str(ctx.exception))

    def test_obsolete_part_without_replacement_is_rejected(self) -> None:
        self._append("parts.csv", "BSH-36-OLD-R0,Old bushing,HV Bushing,R0,OBSOLETE,IEC 60137,10,1000,,")
        with self.assertRaises(PLMSeedError) as ctx:
            load_seed(self.seed)
        self.assertIn("obsolete part needs replacement_part_id", str(ctx.exception))

    def test_bad_voltage_format_and_duplicate_bom_are_rejected(self) -> None:
        self._append("boms.csv", "BOM-PT-X,Bad,400-225kV,10,IEC 60076,ONAN,60,RELEASED")
        self._append("boms.csv", "BOM-PT-33-26-V1,Dup,33/11 kV,26.66,IEC 60076,ONAN,60,RELEASED")
        with self.assertRaises(PLMSeedError) as ctx:
            load_seed(self.seed)
        self.assertIn("voltage_kv '400-225kV'", str(ctx.exception))
        self.assertIn("duplicate bom_id", str(ctx.exception))

    def test_new_csv_row_is_seeded_into_a_fresh_database(self) -> None:
        self._append("parts.csv", "CORE-CRGO-TEST-R1,Test core,Core,R1,RELEASED,IEC 60404,12,1000,,")
        db = Path(self.tmp.name) / "plm.db"
        init_plm_db(db, seed_dir=self.seed).close()
        self.assertIn("CORE-CRGO-TEST-R1", {p["part_id"] for p in list_all_parts(db)})

    def test_existing_database_is_reseeded_when_the_csv_changes(self) -> None:
        db = Path(self.tmp.name) / "plm.db"
        init_plm_db(db, seed_dir=self.seed).close()
        self.assertNotIn("CORE-CRGO-TEST-R2", {p["part_id"] for p in list_all_parts(db)})
        self._append("parts.csv", "CORE-CRGO-TEST-R2,Test core,Core,R2,RELEASED,IEC 60404,12,1000,,")
        self.assertIn("CORE-CRGO-TEST-R2", {p["part_id"] for p in list_all_parts(db)})  # no reset needed


class TestMatching(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "plm.db"
        init_plm_db(cls.db).close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def match(self, voltage: str, power: float, standard: str | None = None) -> tuple[str, str]:
        res = find_matching_bom(voltage, power, db_path=self.db, standard=standard)
        assert res is not None
        return res["bom"]["bom_id"], res["match"]["quality"]

    def test_exact_matches(self) -> None:
        self.assertEqual(self.match("400/225 kV", 250, "IEC 60076"), ("BOM-PT-400-250-V2", "exact"))
        self.assertEqual(self.match("115/13.8 kV", 40, "IEEE C57.12.00"), ("BOM-PT-115-40-V1", "exact"))
        self.assertEqual(self.match("230/69 kV", 100, "IEEE C57.12.00"), ("BOM-PT-230-100-V1", "exact"))

    def test_33_kv_is_not_a_substring_of_132_33_kv(self) -> None:
        self.assertEqual(self.match("33/11 kV", 26.66, "IEC 60076"), ("BOM-PT-33-26-V1", "exact"))
        self.assertEqual(self.match("132/33 kV", 40, "IEC 60076"), ("BOM-PT-132-40-V1", "exact"))
        self.assertEqual(self.match("33 kV", 26.66, "IEC 60076")[0], "BOM-PT-33-26-V1")

    def test_standard_family_counts(self) -> None:
        self.assertEqual(standard_family("CEI 60076"), "IEC")
        self.assertEqual(standard_family("ANSI/IEEE C57.12.00"), "IEEE")
        bom, quality = self.match("230/69 kV", 100, "IEC 60076")
        self.assertEqual((bom, quality), ("BOM-PT-230-100-V1", "partial"))
        res = find_matching_bom("230/69 kV", 100, db_path=self.db, standard="IEC 60076")
        self.assertTrue(any("IEC requested" in d for d in res["match"]["differences"]))

    def test_power_outside_tolerance_is_partial_with_the_delta(self) -> None:
        res = find_matching_bom("220/66 kV", 160, db_path=self.db, standard="IEC 60076")
        self.assertEqual((res["bom"]["bom_id"], res["match"]["quality"]), ("BOM-PT-220-100-V1", "partial"))
        self.assertIn("160 MVA requested vs baseline 100 MVA", "; ".join(res["match"]["differences"]))
        self.assertEqual(self.match("220/66 kV", 105, "IEC 60076")[1], "exact")  # within 10 %

    def test_unknown_voltage_is_indicative_never_exact(self) -> None:
        self.assertEqual(self.match("66/11 kV", 40, "IEC 60076")[1], "indicative")
        self.assertEqual(self.match("UNKNOWN", 40, "IEC 60076")[1], "indicative")
        bom = {"voltage_kv": "400/225 kV", "power_mva": 250.0, "standard": "IEC 60076"}
        self.assertEqual(assess_match("400 kV", 250, "IEC 60076", bom)["quality"], "exact")
        self.assertEqual(assess_match("400/132 kV", 250, "IEC 60076", bom)["quality"], "partial")

    def test_post_eco_figures(self) -> None:
        res = find_matching_bom("400/225 kV", 250, db_path=self.db, standard="IEC 60076")
        self.assertEqual((res["estimated_material_cost_eur"], res["critical_path_lead_time_weeks"]), (604_000, 42))
        self.assertEqual((res["post_eco_material_cost_eur"], res["post_eco_lead_time_weeks"]), (623_500, 20))
        delta = sum(a["cost_delta_eur"] for a in res["obsolete_alerts"])  # already × quantity
        self.assertEqual(res["post_eco_material_cost_eur"] - res["estimated_material_cost_eur"], delta)
        clean = find_matching_bom("33/11 kV", 26.66, db_path=self.db, standard="IEC 60076")
        self.assertEqual(clean["post_eco_material_cost_eur"], clean["estimated_material_cost_eur"])


class TestComplianceRow(unittest.TestCase):
    def rating_row(self, voltage: str, power: str) -> dict:
        text = (RFQ_DIR / "RFQ_NordGrid_400kV_250MVA_2026.txt").read_text(encoding="utf-8")
        text = text.replace("400/225 kV", voltage).replace("250 MVA", power)
        res = run_tendering_harness(text, generate_cad=False, llm_provider="offline")
        return res, res["compliance_matrix"][0]

    def test_rating_row_follows_match_quality(self) -> None:
        res, row = self.rating_row("400/225 kV", "250 MVA")
        self.assertEqual(row["status"], "COMPLIANT")
        res, row = self.rating_row("220/66 kV", "160 MVA")
        self.assertEqual(row["status"], "DEVIATION_MITIGATION_REQUIRED")
        self.assertIn("Engineering adaptation", row["notes"])
        self.assertTrue(any("Voltage & Power" in r for r in res["hitl_gate"]["reasons"]))
        res, row = self.rating_row("66/11 kV", "40 MVA")
        self.assertEqual(row["status"], "NON_COMPLIANT")
        self.assertIn("indicative", row["notes"])

    def test_brief_quotes_cost_after_eco(self) -> None:
        res, _ = self.rating_row("400/225 kV", "250 MVA")
        line = next(h for h in res["executive_brief"]["highlights"] if h.startswith("Matched PLM baseline"))
        self.assertIn("623,500 EUR", line)
        self.assertIn("604,000 EUR", line)
        self.assertIn("exact match", line)

    def test_matrix_defaults_to_compliant_for_legacy_callers(self) -> None:
        res, _ = self.rating_row("400/225 kV", "250 MVA")
        legacy = dict(res["plm_check"])
        legacy.pop("match")
        matrix, _ = build_compliance_matrix(res["extracted_requirements"], legacy)
        self.assertEqual(matrix[0]["status"], "COMPLIANT")


if __name__ == "__main__":
    unittest.main()

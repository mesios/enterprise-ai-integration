"""Unit tests for the second brain: lesson recall per rating, graph coverage of the PLM, seed upgrade."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from src.plm.mock_plm import init_plm_db
from src.second_brain.graph_view import build_knowledge_graph
from src.second_brain.knowledge_graph import init_second_brain_db, is_relevant, query_second_brain

NEW_BOMS = {"BOM-PT-33-26-V1", "BOM-PT-132-40-V1", "BOM-PT-220-100-V1", "BOM-PT-230-100-V1"}


class TestSecondBrain(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self.tmp.name) / "brain.db"
        self.plm = Path(self.tmp.name) / "plm.db"
        init_second_brain_db(self.brain).close()
        init_plm_db(self.plm).close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def recall(self, voltage: str, standard: str, role: str = "tendering_engineer") -> tuple[list[str], int, int]:
        r = query_second_brain(voltage, standard, role, db_path=self.brain)
        return [m["memory_id"] for m in r["active_memories"]], r["expired_memories_filtered"], r["rbac_blocked_memories"]

    def test_nordgrid_recall_is_unchanged(self) -> None:
        self.assertEqual(self.recall("400/225 kV", "IEC 60076"), (["MEM-001", "MEM-002"], 1, 1))
        self.assertEqual(self.recall("115/13.8 kV", "IEEE C57.12.00"), (["MEM-004"], 0, 0))

    def test_each_new_rating_recalls_its_own_lesson_only(self) -> None:
        self.assertEqual(self.recall("33/11 kV", "IEC 60076")[0], ["MEM-008"])  # not the 132 kV lesson
        self.assertEqual(self.recall("220/66 kV", "IEC 60076")[0], ["MEM-006"])
        self.assertEqual(self.recall("230/69 kV", "IEEE C57.12.00")[0], ["MEM-007"])

    def test_restricted_lesson_needs_engineering_lead(self) -> None:
        self.assertEqual(self.recall("132/33 kV", "IEC 60076"), ([], 0, 1))
        self.assertEqual(self.recall("132/33 kV", "IEC 60076", "engineering_lead")[0], ["MEM-009"])

    def test_no_lesson_across_standard_families_or_for_unknown_voltage(self) -> None:
        self.assertEqual(self.recall("230/69 kV", "IEC 60076")[0], [])
        self.assertEqual(self.recall("UNKNOWN", "IEC 60076")[0], [])
        self.assertFalse(is_relevant("132 kV", "IEC 60214", "33/11 kV", "IEC 60076"))
        self.assertFalse(is_relevant("400 kV", "IEC 60076", "40 kV", "IEC 60076"))
        self.assertTrue(is_relevant("400 kV", "IEC 60137", "400 kV", None))

    def test_graph_shows_the_new_boms_within_rbac(self) -> None:
        def boms(role: str) -> set[str]:
            g = build_knowledge_graph(role, db_path=self.brain, plm_db_path=self.plm)
            return {n["id"] for n in g["nodes"] if n["attrs"].get("kind") == "BOM"}, g

        tendering, g = boms("tendering_engineer")
        self.assertEqual(NEW_BOMS & tendering, NEW_BOMS - {"BOM-PT-132-40-V1"})
        self.assertNotIn("SUP-FWA-2026-07", str(g))
        contains = {(e["source"], e["target"]) for e in g["edges"] if e["kind"] == "plm"}
        self.assertIn(("BOM-PT-220-100-V1", "BSH-245-OIP-R1"), contains)
        lead, _ = boms("engineering_lead")
        self.assertTrue(NEW_BOMS <= lead)

    def test_old_database_gets_the_new_lessons(self) -> None:
        conn = sqlite3.connect(self.brain)
        conn.execute("DELETE FROM graph_edges WHERE memory_id >= 'MEM-006'")
        conn.execute("DELETE FROM memory_entries WHERE memory_id >= 'MEM-006'")
        conn.commit()
        conn.close()
        conn = init_second_brain_db(self.brain)
        ids = {r[0] for r in conn.execute("SELECT memory_id FROM memory_entries")}
        edges = conn.execute("SELECT COUNT(*) FROM graph_edges WHERE memory_id = 'MEM-006'").fetchone()[0]
        conn.close()
        self.assertTrue({"MEM-006", "MEM-007", "MEM-008", "MEM-009"} <= ids)
        self.assertEqual(edges, 3)
        init_second_brain_db(self.brain).close()  # idempotent: no duplicate edges
        conn = sqlite3.connect(self.brain)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM graph_edges WHERE memory_id = 'MEM-006'").fetchone()[0], 3)
        conn.close()


if __name__ == "__main__":
    unittest.main()

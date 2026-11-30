"""Enterprise Second Brain — Living Temporal Knowledge Graph & Tribal Knowledge Store.

Complements the PLM (System of Record: WHAT was built) and Doc Hub (governed documents)
with a System of Intelligence (WHY engineering/tendering decisions were made):
- Captures lessons learned, client traps, supplier risks, and acoustic/thermal trade-offs
- Tracks temporal validity (valid_from / valid_until) to prevent stale knowledge reuse
- Enforces RBAC access control on sensitive R&D insights
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from src.config import SECOND_BRAIN_DB_PATH
from src.plm.mock_plm import standard_family


# Synthetic seed lessons. Missing ones are added to an existing database at start-up,
# so a runtime database created by an older version gets the new lessons.
SEED_MEMORIES = [
    (
        "MEM-001",
        "400kV Urban Substation Acoustic Limit (<65 dB(A))",
        "ENGINEERING_TRADEOFF",
        "400 kV",
        "IEC 60076",
        json.dumps(["NordGrid", "IEC 60076-10", "BOM-PT-400-250-V2", "ACOUST-SHIELD-R1"]),
        "Standard BOM-PT-400-250-V2 operates at 65 dB(A). Whenever a European TSO requires <= 63 dB(A), relying solely on fan speed reduction risks thermal derating. Adding ACOUST-SHIELD-R1 (-4 dB) resolves compliance reliably.",
        "Add ACOUST-SHIELD-R1 (+34,000 EUR) to bid cost and trigger Engineering Lead review for thermal clearance.",
        "Engineering",
        "2025-06-01",
        None,
        json.dumps(["tendering_engineer", "engineering_lead", "rd_lead", "admin"]),
    ),
    (
        "MEM-002",
        "400kV Porcelain OIP Bushing Supply Chain Discontinuation",
        "SUPPLIER_RISK",
        "400 kV",
        "IEC 60137",
        json.dumps(["BSH-400-OIP-R1", "BSH-400-RIP-R3", "ECO-2026-041"]),
        "In 2025 Middle East & EU bids, porcelain OIP bushings (BSH-400-OIP-R1) caused 18-week factory delays and liquidated damages. ECO-2026-041 replaced them with oil-free RIP Composite bushings (BSH-400-RIP-R3).",
        "Mandate BSH-400-RIP-R3 in all 400 kV tenders and adjust bid cost by +19,500 EUR (3 phases) while cutting lead time by 26 weeks.",
        "Tendering & Procurement",
        "2026-01-15",
        None,
        json.dumps(["tendering_engineer", "engineering_lead", "procurement", "admin"]),
    ),
    (
        "MEM-003",
        "Legacy 2022 OIP Bushing Preferred Vendor Rule (EXPIRED)",
        "SUPPLIER_RISK",
        "400 kV",
        "IEC 60137",
        json.dumps(["BSH-400-OIP-R1"]),
        "Historical 2022 rule favoring BSH-400-OIP-R1 for lowest unit price.",
        "Superseded by MEM-002 (ECO-2026-041).",
        "Procurement",
        "2022-01-01",
        "2025-12-31",  # Expired! Temporal filter must exclude this!
        json.dumps(["tendering_engineer", "procurement", "admin"]),
    ),
    (
        "MEM-004",
        "115kV North America IEEE Baseline Fast-Track",
        "LESSONS_LEARNED",
        "115 kV",
        "IEEE C57.12.00",
        json.dumps(["BOM-PT-115-40-V1", "IEEE C57.12.00", "Ketchikan"]),
        "BOM-PT-115-40-V1 has 3 consecutive zero-deviation factory acceptance tests (FAT) for North American utilities under 72 dB(A) limits. Standard 10-week bushing lead time fits 12-month delivery safely.",
        "Reuse validated BOM-PT-115-40-V1 baseline without custom R&D rework.",
        "Tendering",
        "2025-09-01",
        None,
        json.dumps(["tendering_engineer", "engineering_lead", "admin"]),
    ),
    (
        "MEM-005",
        "Confidential R&D Core Loss Step-Lap Formula",
        "RD_TRADE_SECRET",
        "400 kV",
        "IEC 60076",
        json.dumps(["CORE-CRGO-250-R2", "RD-IP-2026-009"]),
        "Next-gen laser-scribed 0.23mm HiB CRGO geometry (SECRET-CORE-ALPHA-99) reduces no-load losses by 11.4%. Restricted to R&D Leadership until patent grant.",
        "Internal R&D validation only; never expose formula parameters in commercial proposals.",
        "R&D",
        "2026-03-01",
        None,
        json.dumps(["rd_lead", "admin"]),
    ),
    (
        "MEM-006",
        "220kV OIP Bushing Discontinuation: Same Pattern as 400kV",
        "SUPPLIER_RISK",
        "220 kV",
        "IEC 60137",
        json.dumps(["BOM-PT-220-100-V1", "BSH-245-OIP-R1", "BSH-245-RIP-R2", "ECO-2026-058"]),
        "The porcelain OIP bushing discontinuation seen at 400 kV (MEM-002) reached the 245 kV class in 2026: BSH-245-OIP-R1 now has a 30-week lead time and sets the critical path of BOM-PT-220-100-V1. ECO-2026-058 released the oil-free RIP bushing BSH-245-RIP-R2.",
        "Quote BSH-245-RIP-R2 in every 220 kV tender: +10,500 EUR (3 phases), critical path down from 30 to 18 weeks.",
        "Tendering & Procurement",
        "2026-05-04",
        None,
        json.dumps(["tendering_engineer", "engineering_lead", "procurement", "admin"]),
    ),
    (
        "MEM-007",
        "230kV North America: LTC and Test-Code Clauses Missed in Bids",
        "CLIENT_TRAP",
        "230 kV",
        "IEEE C57.12.00",
        json.dumps(["BOM-PT-230-100-V1", "LTC-230-VAC-R1", "IEEE C57.131", "IEEE C57.12.90"]),
        "North American utilities buying 230/69 kV units often add two clauses deep in their specification: load tap changer per IEEE C57.131 and the full IEEE C57.12.90 test code, including the sound level test at the top ONAF rating. Missing them in a 2025 bid meant a 6-week re-test after the factory acceptance test.",
        "Search the RFQ for IEEE C57.131 and C57.12.90 before pricing; base the offer on LTC-230-VAC-R1 and plan the extra sound test day.",
        "Tendering",
        "2025-11-17",
        None,
        json.dumps(["tendering_engineer", "engineering_lead", "admin"]),
    ),
    (
        "MEM-008",
        "33kV Residential Substations: Night-Time ONAF Fan Noise",
        "ENGINEERING_TRADEOFF",
        "33 kV",
        "IEC 60076",
        json.dumps(["BOM-PT-33-26-V1", "RAD-ONAF-26-R1", "IEC 60076-10"]),
        "BOM-PT-33-26-V1 reaches 66 dB(A) at ONAF with fans running. In residential areas the complaints come at night, when load is low. A dual ONAN/ONAF rating with fans switched on by load kept two 2025 sites quiet at night without acoustic cladding.",
        "Offer the dual ONAN/ONAF rating with load-controlled fans and ask whether the noise limit applies at night only.",
        "Engineering",
        "2025-10-06",
        None,
        json.dumps(["tendering_engineer", "engineering_lead", "admin"]),
    ),
    (
        "MEM-009",
        "132kV Vacuum OLTC: Framework Agreement Pricing",
        "COMMERCIAL_CONFIDENTIAL",
        "132 kV",
        "IEC 60214",
        json.dumps(["BOM-PT-132-40-V1", "OLTC-132-VAC-R2", "SUP-FWA-2026-07"]),
        "Framework agreement SUP-FWA-2026-07 fixes the price of OLTC-132-VAC-R2 for 24 months if at least 12 units are ordered per year. The 2026 volume commitment is 5 units short.",
        "Engineering lead may quote the framework price in 132 kV tenders after checking the remaining volume with procurement.",
        "Procurement",
        "2026-02-02",
        None,
        json.dumps(["engineering_lead", "procurement", "admin"]),
    ),
]

SEED_EDGES = [
    ("RFQ_400kV_Urban", "REQUIRES_ATTENUATION", "ACOUST-SHIELD-R1", "MEM-001"),
    ("BOM-PT-400-250-V2", "HAS_ACOUSTIC_BASELINE_65dB", "IEC 60076-10", "MEM-001"),
    ("BSH-400-OIP-R1", "SUPERSEDED_BY_ECO_2026_041", "BSH-400-RIP-R3", "MEM-002"),
    ("BSH-400-RIP-R3", "MITIGATES", "Liquidated_Damages_Delay", "MEM-002"),
    ("BOM-PT-115-40-V1", "PROVEN_ZERO_DEVIATION", "IEEE C57.12.00", "MEM-004"),
    ("CORE-CRGO-250-R2", "OPTIMIZED_BY_RD_IP", "RD-IP-2026-009", "MEM-005"),
    ("BSH-245-OIP-R1", "SUPERSEDED_BY_ECO_2026_058", "BSH-245-RIP-R2", "MEM-006"),
    ("ECO-2026-058", "REPEATS_PATTERN_OF", "ECO-2026-041", "MEM-006"),
    ("BSH-245-RIP-R2", "MITIGATES", "Liquidated_Damages_Delay", "MEM-006"),
    ("BOM-PT-230-100-V1", "CUSTOMERS_REQUIRE", "IEEE C57.131", "MEM-007"),
    ("RFQ_230kV_North_America", "REQUIRES_TEST_CODE", "IEEE C57.12.90", "MEM-007"),
    ("LTC-230-VAC-R1", "COMPLIES_WITH", "IEEE C57.131", "MEM-007"),
    ("RAD-ONAF-26-R1", "DRIVES", "Night_Noise_Complaint", "MEM-008"),
    ("ONAN_ONAF_Dual_Rating", "MITIGATES", "Night_Noise_Complaint", "MEM-008"),
    ("OLTC-132-VAC-R2", "PRICED_UNDER", "SUP-FWA-2026-07", "MEM-009"),
]


def init_second_brain_db(
    db_path: Path = SECOND_BRAIN_DB_PATH,
    reset: bool = False,
) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if reset and db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memory_entries (
            memory_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            voltage_scope TEXT NOT NULL,
            standard_scope TEXT NOT NULL,
            related_entities TEXT NOT NULL,
            insight TEXT NOT NULL,
            recommended_action TEXT NOT NULL,
            author_community TEXT NOT NULL,
            valid_from TEXT NOT NULL,
            valid_until TEXT,
            allowed_roles TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS graph_edges (
            edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_node TEXT NOT NULL,
            relation TEXT NOT NULL,
            target_node TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            FOREIGN KEY (memory_id) REFERENCES memory_entries(memory_id)
        );
        """
    )

    known = {r[0] for r in conn.execute("SELECT memory_id FROM memory_entries")}
    missing = [m for m in SEED_MEMORIES if m[0] not in known]
    if missing:
        conn.executemany("INSERT INTO memory_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", missing)
        new_ids = {m[0] for m in missing}
        conn.executemany(
            "INSERT INTO graph_edges (source_node, relation, target_node, memory_id) VALUES (?, ?, ?, ?)",
            [e for e in SEED_EDGES if e[3] in new_ids],
        )
        conn.commit()

    return conn


def _kv_values(text: str) -> set[float]:
    return {float(v) for v in re.findall(r"\d+(?:\.\d+)?", text or "")}


def is_relevant(voltage_scope: str, standard_scope: str, voltage_kv: str, standard: str | None) -> bool:
    """A lesson applies when its voltage scope contains the RFQ's primary voltage (numeric match,
    so 33 kV never matches 132 kV) and its standard family does not contradict the RFQ's
    (an IEEE lesson is not applied to an IEC tender). An unknown voltage recalls nothing."""
    primary = re.match(r"\s*(\d+(?:\.\d+)?)", voltage_kv or "")
    if not primary or float(primary.group(1)) not in _kv_values(voltage_scope):
        return False
    wanted, scope = standard_family(standard), standard_family(standard_scope)
    return not (wanted and scope and wanted != scope)


def query_second_brain(
    voltage_kv: str,
    standard: str,
    user_role: str,
    as_of_date: str | None = None,
    db_path: Path = SECOND_BRAIN_DB_PATH,
) -> dict[str, Any]:
    """Retrieves active (non-expired) & RBAC-authorized lessons learned and graph links."""
    conn = init_second_brain_db(db_path)
    today_str = as_of_date or date.today().isoformat()

    rows = conn.execute("SELECT * FROM memory_entries").fetchall()
    active_memories = []
    expired_skipped = 0
    rbac_blocked = 0

    for row in rows:
        # 1. Domain relevance: same primary voltage, compatible standard family
        if not is_relevant(row["voltage_scope"], row["standard_scope"], voltage_kv, standard):
            continue

        # 2. Temporal validity check
        if row["valid_until"] and row["valid_until"] < today_str:
            expired_skipped += 1
            continue

        # 3. Strict RBAC enforcement
        allowed_roles = json.loads(row["allowed_roles"])
        if user_role not in allowed_roles:
            rbac_blocked += 1
            continue

        edges = conn.execute(
            "SELECT source_node, relation, target_node FROM graph_edges WHERE memory_id = ?",
            (row["memory_id"],),
        ).fetchall()

        active_memories.append(
            {
                "memory_id": row["memory_id"],
                "title": row["title"],
                "category": row["category"],
                "author_community": row["author_community"],
                "valid_from": row["valid_from"],
                "insight": row["insight"],
                "recommended_action": row["recommended_action"],
                "related_entities": json.loads(row["related_entities"]),
                "graph_links": [dict(e) for e in edges],
            }
        )

    conn.close()
    return {
        "as_of_date": today_str,
        "user_role": user_role,
        "active_memories": active_memories,
        "expired_memories_filtered": expired_skipped,
        "rbac_blocked_memories": rbac_blocked,
    }


def export_mermaid_graph(user_role: str, db_path: Path = SECOND_BRAIN_DB_PATH) -> str:
    """Exports an RBAC-filtered Mermaid knowledge graph for UI / README visualization."""
    conn = init_second_brain_db(db_path)
    today_str = date.today().isoformat()
    rows = conn.execute(
        """
        SELECT e.source_node, e.relation, e.target_node, m.allowed_roles, m.valid_until
        FROM graph_edges e
        JOIN memory_entries m ON e.memory_id = m.memory_id
        """
    ).fetchall()
    conn.close()

    lines = ["graph LR"]
    for r in rows:
        if r["valid_until"] and r["valid_until"] < today_str:
            continue
        if user_role not in json.loads(r["allowed_roles"]):
            continue
        src = r["source_node"].replace("-", "_").replace(" ", "_")
        tgt = r["target_node"].replace("-", "_").replace(" ", "_")
        lines.append(f'    {src}["{r["source_node"]}"] -->|{r["relation"]}| {tgt}["{r["target_node"]}"]')
    return "\n".join(lines)

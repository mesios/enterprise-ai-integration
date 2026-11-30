"""Simulated Industrial PLM (Product Lifecycle Management) System for Power Transformers.

Provides structured ground truth for AI integration:
- Bills of Materials (BOMs) linked to rated voltage & power classes
- Part revisions and strict lifecycle states (IN_WORK, RELEASED, OBSOLETE)
- Engineering Change Orders (ECOs) linking discontinued parts to approved replacements

Seed data lives in data/plm/*.csv (synthetic, editable in any spreadsheet). After editing, use
"Reset to synthetic demo data" in the app (or init_plm_db(reset=True)) to reload it; the loader checks
referential integrity and refuses inconsistent files with a readable error.

BOM matching is strict: exact primary voltage first, then secondary voltage, standard family (IEC/IEEE)
and closest power. The match quality (exact / partial / indicative) is returned so the compliance matrix
and the HITL gate can react, instead of silently analysing the wrong product.
"""

from __future__ import annotations

import csv
import hashlib
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from src.config import PLM_DB_PATH, PLM_SEED_DIR

POWER_TOLERANCE_PCT = 10.0  # beyond this, the released design must be adapted (partial match)


class PLMSeedError(ValueError):
    """Inconsistent PLM seed files (unknown part, missing replacement...)."""


def init_plm_db(db_path: Path = PLM_DB_PATH, reset: bool = False,
                seed_dir: Path | None = None) -> sqlite3.Connection:
    """Opens the PLM database, seeding it from CSV when it is empty or when the CSV files changed.

    `seed_dir` defaults to the folder this database was last seeded from, else `PLM_SEED_DIR`.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if reset and db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS parts (
            part_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            revision TEXT NOT NULL,
            lifecycle_status TEXT NOT NULL CHECK(lifecycle_status IN ('IN_WORK', 'RELEASED', 'OBSOLETE')),
            standard TEXT,
            lead_time_weeks INTEGER NOT NULL,
            unit_cost_eur REAL NOT NULL,
            replacement_part_id TEXT,
            eco_reference TEXT
        );

        CREATE TABLE IF NOT EXISTS boms (
            bom_id TEXT PRIMARY KEY,
            product_name TEXT NOT NULL,
            voltage_kv TEXT NOT NULL,
            power_mva REAL NOT NULL,
            standard TEXT NOT NULL,
            cooling TEXT NOT NULL,
            max_noise_db REAL NOT NULL,
            lifecycle_status TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bom_items (
            bom_id TEXT NOT NULL,
            part_id TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            PRIMARY KEY (bom_id, part_id),
            FOREIGN KEY (bom_id) REFERENCES boms(bom_id),
            FOREIGN KEY (part_id) REFERENCES parts(part_id)
        );

        CREATE TABLE IF NOT EXISTS plm_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )

    # (Re)seed when the database is empty or the CSV files changed since the last seeding.
    meta = dict(conn.execute("SELECT key, value FROM plm_meta").fetchall())
    if seed_dir is None:
        recorded = Path(meta["seed_dir"]) if meta.get("seed_dir") else None
        seed_dir = recorded if recorded and recorded.is_dir() else PLM_SEED_DIR
    digest = seed_digest(seed_dir)
    empty = conn.execute("SELECT COUNT(*) FROM parts").fetchone()[0] == 0
    if empty or meta.get("seed_sha256") != digest:
        parts, boms, items = load_seed(seed_dir)
        conn.executescript("DELETE FROM bom_items; DELETE FROM boms; DELETE FROM parts;")
        conn.executemany("INSERT INTO parts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", parts)
        conn.executemany("INSERT INTO boms VALUES (?, ?, ?, ?, ?, ?, ?, ?)", boms)
        conn.executemany("INSERT INTO bom_items VALUES (?, ?, ?)", items)
        conn.executemany("INSERT OR REPLACE INTO plm_meta VALUES (?, ?)",
                         [("seed_sha256", digest), ("seed_dir", str(Path(seed_dir).resolve()))])
        conn.commit()

    return conn


SEED_FILES = ("parts.csv", "boms.csv", "bom_items.csv")


def seed_digest(seed_dir: Path = PLM_SEED_DIR) -> str:
    h = hashlib.sha256()
    for name in SEED_FILES:
        path = seed_dir / name
        if not path.is_file():
            raise PLMSeedError(f"Missing PLM seed file: {path}")
        h.update(name.encode() + b"\0" + path.read_bytes())
    return h.hexdigest()


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise PLMSeedError(f"Missing PLM seed file: {path}")
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f) if any(row.values())]


def load_seed(seed_dir: Path = PLM_SEED_DIR) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """Reads and validates parts.csv, boms.csv and bom_items.csv."""
    errors: list[str] = []
    parts, boms, items = [], [], []
    part_rows = _read_csv(seed_dir / "parts.csv")
    part_ids = {r.get("part_id") for r in part_rows}
    seen: set[str] = set()
    for i, r in enumerate(part_rows, 2):
        try:
            if r["part_id"] in seen:
                raise ValueError("duplicate part_id")
            seen.add(r["part_id"])
            if r["lifecycle_status"] not in {"IN_WORK", "RELEASED", "OBSOLETE"}:
                raise ValueError(f"lifecycle_status '{r['lifecycle_status']}'")
            if r["lifecycle_status"] == "OBSOLETE" and not (r["replacement_part_id"] and r["eco_reference"]):
                raise ValueError("obsolete part needs replacement_part_id and eco_reference")
            if r["replacement_part_id"] and r["replacement_part_id"] not in part_ids:
                raise ValueError(f"unknown replacement {r['replacement_part_id']}")
            parts.append((r["part_id"], r["name"], r["category"], r["revision"], r["lifecycle_status"],
                          r["standard"] or None, int(r["lead_time_weeks"]), float(r["unit_cost_eur"]),
                          r["replacement_part_id"] or None, r["eco_reference"] or None))
        except (KeyError, ValueError) as exc:
            errors.append(f"parts.csv line {i} ({r.get('part_id', '?')}): {exc}")
    bom_ids = set()
    for i, r in enumerate(_read_csv(seed_dir / "boms.csv"), 2):
        try:
            if r["bom_id"] in bom_ids:
                raise ValueError("duplicate bom_id")
            if not re.match(r"^\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?\s*kV$", r["voltage_kv"]):
                raise ValueError(f"voltage_kv '{r['voltage_kv']}' (expected e.g. '400/225 kV')")
            if r["lifecycle_status"] not in {"IN_WORK", "RELEASED", "OBSOLETE"}:
                raise ValueError(f"lifecycle_status '{r['lifecycle_status']}'")
            boms.append((r["bom_id"], r["product_name"], r["voltage_kv"], float(r["power_mva"]), r["standard"],
                         r["cooling"], float(r["max_noise_db"]), r["lifecycle_status"]))
            bom_ids.add(r["bom_id"])
        except (KeyError, ValueError) as exc:
            errors.append(f"boms.csv line {i} ({r.get('bom_id', '?')}): {exc}")
    for i, r in enumerate(_read_csv(seed_dir / "bom_items.csv"), 2):
        try:
            if r["bom_id"] not in bom_ids:
                raise ValueError(f"unknown BOM {r['bom_id']}")
            if r["part_id"] not in part_ids:
                raise ValueError(f"unknown part {r['part_id']}")
            items.append((r["bom_id"], r["part_id"], int(r["quantity"])))
        except (KeyError, ValueError) as exc:
            errors.append(f"bom_items.csv line {i}: {exc}")
    if errors:
        raise PLMSeedError("Invalid PLM seed data:\n- " + "\n- ".join(errors))
    return parts, boms, items


# ---------------------------------------------------------------------------------------------
# Strict BOM matching
# ---------------------------------------------------------------------------------------------
def _kv_pair(voltage: str) -> tuple[float | None, float | None]:
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", voltage or "")]
    return (nums[0] if nums else None), (nums[1] if len(nums) > 1 else None)


def standard_family(standard: str | None) -> str | None:
    text = (standard or "").upper()
    if "IEEE" in text or "ANSI" in text:
        return "IEEE"
    if "IEC" in text or "CEI" in text:
        return "IEC"
    return None


def assess_match(voltage_kv: str, power_mva: float, standard: str | None, bom: dict[str, Any]) -> dict[str, Any]:
    """How well a released BOM fits the request: quality exact / partial / indicative, with the differences."""
    req_hv, req_lv = _kv_pair(voltage_kv)
    bom_hv, bom_lv = _kv_pair(bom["voltage_kv"])
    family, bom_family = standard_family(standard), standard_family(bom["standard"])
    differences: list[str] = []
    primary = req_hv is not None and bom_hv is not None and abs(req_hv - bom_hv) < 0.01
    if req_hv is None:
        differences.append("voltage not stated in the request")
    elif not primary:
        differences.append(f"no released baseline at {req_hv:g} kV (closest: {bom['voltage_kv']})")
    secondary = None if req_lv is None or bom_lv is None else abs(req_lv - bom_lv) < 0.01
    if primary and secondary is False:
        differences.append(f"LV {req_lv:g} kV vs baseline {bom_lv:g} kV")
    std_ok = None if family is None or bom_family is None else family == bom_family
    if std_ok is False:
        differences.append(f"{family} requested vs baseline {bom['standard']}")
    delta = (bom["power_mva"] - power_mva) / power_mva * 100 if power_mva else 0.0
    if abs(delta) > POWER_TOLERANCE_PCT:
        differences.append(f"{power_mva:g} MVA requested vs baseline {bom['power_mva']:g} MVA ({delta:+.0f}%)")
    quality = "indicative" if not primary else ("partial" if differences else "exact")
    return {"quality": quality, "differences": differences, "primary_voltage_match": primary,
            "secondary_voltage_match": secondary, "standard_family_match": std_ok, "power_delta_pct": round(delta, 1)}


def _rank(voltage_kv: str, power_mva: float, standard: str | None, bom: dict[str, Any]) -> tuple:
    m = assess_match(voltage_kv, power_mva, standard, bom)
    req_hv, _ = _kv_pair(voltage_kv)
    bom_hv, _ = _kv_pair(bom["voltage_kv"])
    kv_gap = abs(math.log(bom_hv / req_hv)) if req_hv and bom_hv else 0.0
    power_gap = abs(math.log(bom["power_mva"] / power_mva)) if power_mva and bom["power_mva"] else 0.0
    return (not m["primary_voltage_match"], kv_gap, m["secondary_voltage_match"] is False,
            m["standard_family_match"] is False, power_gap)


def find_matching_bom(voltage_kv: str, power_mva: float, db_path: Path = PLM_DB_PATH,
                      standard: str | None = None) -> dict[str, Any] | None:
    """Closest RELEASED BOM under strict rules, its parts, obsolescence alerts and figures before/after ECO."""
    conn = init_plm_db(db_path)
    boms = [dict(b) for b in conn.execute("SELECT * FROM boms")]
    released = [b for b in boms if b["lifecycle_status"] == "RELEASED"] or boms
    if not released:
        conn.close()
        return None
    best = min(released, key=lambda b: _rank(voltage_kv, power_mva, standard, b))
    match = assess_match(voltage_kv, power_mva, standard, best)

    items = conn.execute(
        """
        SELECT bi.quantity, p.*
        FROM bom_items bi
        JOIN parts p ON bi.part_id = p.part_id
        WHERE bi.bom_id = ?
        ORDER BY p.part_id
        """,
        (best["bom_id"],),
    ).fetchall()

    components = []
    obsolete_alerts = []
    total_bom_cost_eur = 0.0
    post_eco_cost_eur = 0.0
    max_lead_time_weeks = 0
    post_eco_lead_time_weeks = 0

    for item in items:
        item_dict = dict(item)
        replacement = None
        if item_dict["lifecycle_status"] == "OBSOLETE" and item_dict["replacement_part_id"]:
            rep_row = conn.execute(
                "SELECT * FROM parts WHERE part_id = ?",
                (item_dict["replacement_part_id"],),
            ).fetchone()
            if rep_row:
                replacement = dict(rep_row)
            obsolete_alerts.append(
                {
                    "obsolete_part_id": item_dict["part_id"],
                    "obsolete_part_name": item_dict["name"],
                    "eco_reference": item_dict["eco_reference"],
                    "replacement_part_id": item_dict["replacement_part_id"],
                    "replacement_part_name": replacement["name"] if replacement else None,
                    "cost_delta_eur": (
                        (replacement["unit_cost_eur"] - item_dict["unit_cost_eur"]) * item_dict["quantity"]
                        if replacement
                        else 0.0
                    ),
                    "lead_time_saving_weeks": (
                        item_dict["lead_time_weeks"] - replacement["lead_time_weeks"]
                        if replacement
                        else 0
                    ),
                }
            )
        effective = replacement or item_dict
        total_bom_cost_eur += item_dict["unit_cost_eur"] * item_dict["quantity"]
        post_eco_cost_eur += effective["unit_cost_eur"] * item_dict["quantity"]
        max_lead_time_weeks = max(max_lead_time_weeks, item_dict["lead_time_weeks"])
        post_eco_lead_time_weeks = max(post_eco_lead_time_weeks, effective["lead_time_weeks"])
        components.append(item_dict)

    conn.close()
    return {
        "bom": best,
        "match": match,
        "components": components,
        "obsolete_alerts": obsolete_alerts,
        "estimated_material_cost_eur": round(total_bom_cost_eur, 2),
        "critical_path_lead_time_weeks": max_lead_time_weeks,
        "post_eco_material_cost_eur": round(post_eco_cost_eur, 2),
        "post_eco_lead_time_weeks": post_eco_lead_time_weeks,
    }


def list_all_parts(db_path: Path = PLM_DB_PATH) -> list[dict[str, Any]]:
    conn = init_plm_db(db_path)
    rows = conn.execute("SELECT * FROM parts ORDER BY part_id").fetchall()
    conn.close()
    return [dict(r) for r in rows]

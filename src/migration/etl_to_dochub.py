"""Idempotent Legacy-to-DocHub Migration Pipeline (SharePoint / Box -> Governed Doc Hub).

Addresses enterprise AI scalability prerequisites:
- SHA-256 content deduplication across decentralized silos
- Automated quality gates & quarantine (blocks drafts, temp locks, corrupted/empty files)
- Standardized metadata extraction (Voltage, Power, Cooling, IEC/IEEE Standard)
- Strict RBAC/ACL mapping inherited from source repositories
- Full-text searchable SQLite Doc Hub + machine-readable JSON audit trail
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import zipfile
from xml.etree import ElementTree
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import (
    DOCHUB_DB_PATH,
    DOCHUB_DIR,
    LEGACY_DIR,
    MIGRATION_AUDIT_PATH,
    QUARANTINE_DIR,
    VAULT_DIR,
)

# Role-based access control (RBAC) inherited from legacy repositories
ACL_MAPPING: dict[str, list[str]] = {
    "sharepoint_tendering": ["tendering_engineer", "engineering_lead", "admin"],
    "box_suppliers": ["tendering_engineer", "procurement", "engineering_lead", "admin"],
    "sharepoint_rd_confidential": ["rd_lead", "admin"],
    # Live Microsoft Graph sync (src/connectors/sharepoint_graph.py)
    "sharepoint_suppliers": ["tendering_engineer", "procurement", "engineering_lead", "admin"],
    # Deny by default: a SharePoint folder nobody mapped stays admin-only until reviewed
    "sharepoint_unmapped": ["admin"],
}

SUPPORTED_EXTENSIONS = {".pdf", ".txt", ".md", ".docx"}
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_docx_text(file_path: Path) -> str:
    """Extracts paragraph text from a Word .docx with the standard library only."""
    try:
        with zipfile.ZipFile(file_path) as zf:
            root = ElementTree.fromstring(zf.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
        return ""
    paragraphs = []
    for para in root.iter(f"{_W_NS}p"):
        text = "".join(node.text or "" for node in para.iter(f"{_W_NS}t"))
        if text.strip():
            paragraphs.append(text)
    return "\n".join(paragraphs)


def read_document_text(file_path: Path) -> str:
    """Reads plain text, Word (.docx) or PDF files (PDF text via PyMuPDF if installed)."""
    if file_path.suffix.lower() == ".docx":
        return _read_docx_text(file_path)
    if file_path.suffix.lower() == ".pdf":
        try:
            import fitz  # PyMuPDF

            with fitz.open(file_path) as doc:
                return "\n".join(page.get_text() for page in doc)
        except ImportError:
            return file_path.read_text(encoding="utf-8", errors="ignore")
    return file_path.read_text(encoding="utf-8", errors="ignore")


def extract_metadata(text: str) -> dict[str, str]:
    """Deterministic metadata extractor for Power Transformer specifications."""
    voltage = re.search(r"(\d+(?:/\d+(?:\.\d+)?)?\s*kV)", text, re.IGNORECASE)
    power = re.search(r"(\d+(?:\.\d+)?\s*MVA)", text, re.IGNORECASE)
    standard = re.search(r"(IEC\s*\d+(?:-\d+)?|IEEE\s*C\d+(?:\.\d+)*)", text, re.IGNORECASE)
    cooling = re.search(r"(ONAN(?:/ONAF(?:/OFAF)?)?)", text, re.IGNORECASE)
    doc_ref = re.search(r"Document\s*Ref:\s*([A-Z0-9\-]+)", text, re.IGNORECASE)

    return {
        "product_line": "Power Transformers (PT)",
        "doc_ref": doc_ref.group(1).strip() if doc_ref else "UNREF",
        "voltage_kv": re.sub(r"\s+", " ", voltage.group(1)).strip() if voltage else "UNKNOWN",
        "power_mva": re.sub(r"\s+", " ", power.group(1)).strip() if power else "UNKNOWN",
        "standard": re.sub(r"\s+", " ", standard.group(1)).strip() if standard else "UNSPECIFIED",
        "cooling": cooling.group(1).upper() if cooling else "UNSPECIFIED",
    }


def evaluate_quality_gate(file_path: Path, text: str) -> tuple[bool, str]:
    """Prevents drafts, temp files, and corrupted assets from polluting AI pipelines."""
    name_upper = file_path.name.upper()
    if file_path.name.startswith("~$") or file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return False, "UNSUPPORTED_OR_TEMP_FILE"
    if file_path.stat().st_size == 0 or not text.strip():
        return False, "EMPTY_OR_CORRUPTED_FILE"
    if "DRAFT" in name_upper or "OBSOLETE" in name_upper or "DO NOT USE FOR BIDDING" in text.upper():
        return False, "NON_APPROVED_LIFECYCLE_STATUS"
    return True, "APPROVED"


def init_dochub_db(db_path: Path = DOCHUB_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            doc_id TEXT PRIMARY KEY,
            sha256 TEXT UNIQUE NOT NULL,
            canonical_name TEXT NOT NULL,
            doc_ref TEXT,
            source_system TEXT NOT NULL,
            original_path TEXT NOT NULL,
            product_line TEXT NOT NULL,
            voltage_kv TEXT,
            power_mva TEXT,
            standard TEXT,
            cooling TEXT,
            lifecycle_status TEXT NOT NULL,
            allowed_roles TEXT NOT NULL,
            vault_path TEXT NOT NULL,
            content_text TEXT NOT NULL,
            migrated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def run_migration(
    legacy_dir: Path = LEGACY_DIR,
    db_path: Path = DOCHUB_DB_PATH,
    audit_path: Path = MIGRATION_AUDIT_PATH,
    reset: bool = False,
    hub_dir: Path = DOCHUB_DIR,
) -> dict[str, Any]:
    """Runs an idempotent migration from legacy decentralized storage into Doc Hub.

    `hub_dir` holds the approved vault and the quarantine; tests pass a temporary one.
    """
    vault_dir = VAULT_DIR if hub_dir == DOCHUB_DIR else hub_dir / "approved_vault"
    quarantine_dir = QUARANTINE_DIR if hub_dir == DOCHUB_DIR else hub_dir / "quarantine"
    if reset and hub_dir.exists():
        shutil.rmtree(hub_dir)
    vault_dir.mkdir(parents=True, exist_ok=True)
    quarantine_dir.mkdir(parents=True, exist_ok=True)

    conn = init_dochub_db(db_path)
    cur = conn.cursor()

    audit: dict[str, Any] = {
        "run_timestamp": datetime.now(timezone.utc).isoformat(),
        "source_root": str(legacy_dir),
        "target_db": str(db_path),
        "summary": {
            "scanned": 0,
            "migrated": 0,
            "deduplicated": 0,
            "quarantined": 0,
        },
        "events": [],
    }

    for file_path in sorted(legacy_dir.rglob("*")):
        if not file_path.is_file():
            continue

        audit["summary"]["scanned"] += 1
        rel_path = file_path.relative_to(legacy_dir)
        source_system = rel_path.parts[0] if len(rel_path.parts) > 1 else "unknown_source"
        text = read_document_text(file_path) if file_path.stat().st_size > 0 else ""

        # Step 1: Quality Gate
        is_valid, reason = evaluate_quality_gate(file_path, text)
        if not is_valid:
            q_target = quarantine_dir / file_path.name
            shutil.copy2(file_path, q_target)
            audit["summary"]["quarantined"] += 1
            audit["events"].append(
                {
                    "file": str(rel_path),
                    "source_system": source_system,
                    "action": "QUARANTINED",
                    "reason": reason,
                }
            )
            continue

        # Step 2: SHA-256 Deduplication (idempotency across runs and silos)
        file_hash = compute_sha256(file_path)
        existing = cur.execute(
            "SELECT doc_id, canonical_name, source_system FROM documents WHERE sha256 = ?",
            (file_hash,),
        ).fetchone()

        if existing:
            audit["summary"]["deduplicated"] += 1
            audit["events"].append(
                {
                    "file": str(rel_path),
                    "source_system": source_system,
                    "action": "DEDUPLICATED",
                    "matched_doc_id": existing["doc_id"],
                    "canonical_name": existing["canonical_name"],
                    "original_source": existing["source_system"],
                }
            )
            continue

        # Step 3: Metadata Extraction & RBAC Inheritance
        meta = extract_metadata(text)
        allowed_roles = ACL_MAPPING.get(source_system, ["admin"])
        doc_id = f"PT-DOC-{file_hash[:8].upper()}"
        safe_v = meta["voltage_kv"].replace("/", "-").replace(" ", "")
        canonical_name = f"{doc_id}_{safe_v}_{meta['doc_ref']}{file_path.suffix}"
        vault_path = vault_dir / canonical_name
        shutil.copy2(file_path, vault_path)

        # Step 4: Load into Governed Doc Hub Registry
        cur.execute(
            """
            INSERT INTO documents (
                doc_id, sha256, canonical_name, doc_ref, source_system, original_path,
                product_line, voltage_kv, power_mva, standard, cooling,
                lifecycle_status, allowed_roles, vault_path, content_text, migrated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_id,
                file_hash,
                canonical_name,
                meta["doc_ref"],
                source_system,
                str(rel_path),
                meta["product_line"],
                meta["voltage_kv"],
                meta["power_mva"],
                meta["standard"],
                meta["cooling"],
                "APPROVED",
                json.dumps(allowed_roles),
                str(vault_path),
                text,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()

        audit["summary"]["migrated"] += 1
        audit["events"].append(
            {
                "file": str(rel_path),
                "source_system": source_system,
                "action": "MIGRATED",
                "doc_id": doc_id,
                "canonical_name": canonical_name,
                "metadata": meta,
                "allowed_roles": allowed_roles,
            }
        )

    conn.close()
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")
    return audit


def search_dochub(
    query: str,
    user_role: str,
    db_path: Path = DOCHUB_DB_PATH,
    top_k: int = 5,
) -> dict[str, Any]:
    """RBAC-enforced keyword & metadata search over governed Doc Hub documents."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM documents WHERE lifecycle_status = 'APPROVED'"
    ).fetchall()
    conn.close()

    tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9\.]+", query) if len(t) >= 2]
    authorized_results = []
    blocked_count = 0

    for row in rows:
        allowed_roles = json.loads(row["allowed_roles"])
        haystack = " ".join(
            [
                row["canonical_name"],
                row["doc_ref"] or "",
                row["voltage_kv"] or "",
                row["power_mva"] or "",
                row["standard"] or "",
                row["content_text"] or "",
            ]
        ).lower()

        score = sum(1 for tok in tokens if tok in haystack) if tokens else 1
        if user_role not in allowed_roles:
            if score > 0:
                blocked_count += 1
            continue

        if score > 0 or not tokens:
            authorized_results.append(
                {
                    "doc_id": row["doc_id"],
                    "doc_ref": row["doc_ref"],
                    "canonical_name": row["canonical_name"],
                    "source_system": row["source_system"],
                    "voltage_kv": row["voltage_kv"],
                    "power_mva": row["power_mva"],
                    "standard": row["standard"],
                    "cooling": row["cooling"],
                    "lifecycle_status": row["lifecycle_status"],
                    "allowed_roles": allowed_roles,
                    "relevance_score": score,
                    "excerpt": row["content_text"][:450].strip(),
                }
            )

    authorized_results.sort(key=lambda x: x["relevance_score"], reverse=True)
    return {
        "query": query,
        "user_role": user_role,
        "authorized_count": len(authorized_results[:top_k]),
        "rbac_blocked_matches": blocked_count,
        "documents": authorized_results[:top_k],
    }


if __name__ == "__main__":
    report = run_migration(reset=True)
    print(json.dumps(report["summary"], indent=2))

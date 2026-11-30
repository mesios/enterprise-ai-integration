from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
LEGACY_DIR = DATA_DIR / "legacy_sources"
RFQ_DIR = DATA_DIR / "incoming_rfqs"
RFQ_INBOX_DIR = DATA_DIR / "rfq_inbox"  # unstructured customer e-mails (.eml)
GOLDEN_DATASET_PATH = DATA_DIR / "golden_dataset" / "tendering_eval_cases.json"

RUNTIME_DIR = PROJECT_ROOT / "runtime_data"
DOCHUB_DIR = RUNTIME_DIR / "doc_hub"
VAULT_DIR = DOCHUB_DIR / "approved_vault"
QUARANTINE_DIR = DOCHUB_DIR / "quarantine"
DOCHUB_DB_PATH = DOCHUB_DIR / "doc_hub.db"
MIGRATION_AUDIT_PATH = DOCHUB_DIR / "migration_audit_report.json"

PLM_DB_PATH = RUNTIME_DIR / "plm" / "plm.db"
PLM_SEED_DIR = DATA_DIR / "plm"  # parts.csv, boms.csv, bom_items.csv (synthetic, editable)
SECOND_BRAIN_DB_PATH = RUNTIME_DIR / "second_brain" / "second_brain.db"
CAD_OUTPUT_DIR = RUNTIME_DIR / "cad_outputs"
AUDIT_LOG_PATH = RUNTIME_DIR / "harness_audit_log.jsonl"

VALID_ROLES = {
    "tendering_engineer",
    "engineering_lead",
    "procurement",
    "rd_lead",
    "admin",
}

# Live Microsoft Graph sync (optional): exported files land here, then run through the same migration
SHAREPOINT_SYNC_DIR = RUNTIME_DIR / "sharepoint_sync"
SHAREPOINT_EXPORT_DIR = SHAREPOINT_SYNC_DIR / "export"
SHAREPOINT_MANIFEST_PATH = SHAREPOINT_SYNC_DIR / "manifest.json"
LLM_USAGE_PATH = RUNTIME_DIR / "llm_usage.json"


_ENV_FILE_KEYS: set[str] = set()  # keys this process took from .env (they may be refreshed)


def env_file_path() -> Path:
    return PROJECT_ROOT / ".env"


def load_env_file(path: Path | None = None) -> list[str]:
    """Loads KEY=VALUE pairs from a local .env file. Standard library only.

    - Real environment variables (set outside .env) always win.
    - Values that came from .env are re-read on every call, so editing .env is picked up
      without restarting the app (including a key that was empty at first start).
    - Tolerates a UTF-8 BOM and UTF-16 files (Windows Notepad).
    Returns the keys it set (never their values).
    """
    import os

    env_path = path or env_file_path()
    if not env_path.is_file():
        return []
    raw_bytes = env_path.read_bytes()
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw_bytes.decode("utf-16")
    else:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
    loaded = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key:
            continue
        if key not in os.environ or key in _ENV_FILE_KEYS or os.environ.get(key) == "":
            os.environ[key] = value
            _ENV_FILE_KEYS.add(key)
            loaded.append(key)
    return loaded

"""Read-only Microsoft Graph connector: SharePoint document library -> governed Doc Hub.

Flow
----
1. App-only OAuth 2.0 (client credentials) against Microsoft Entra ID.
2. Resolve the SharePoint site and its document library (drive).
3. Walk the library page by page (`@odata.nextLink`), honouring throttling (429 / Retry-After).
4. Map each top-level folder to a Doc Hub source key, which decides who may read it
   (see ACL_MAPPING in src/migration/etl_to_dochub.py). Unmapped folders are admin-only.
5. Download changed files only (eTag cache), drop local copies of files deleted upstream,
   and record each item's SharePoint permissions in a manifest for audit.
6. Run the existing migration pipeline (quality gate, SHA-256 dedup, metadata, RBAC).

Security notes
--------------
- Read-only. Recommended permission: `Sites.Selected` (application) plus a read grant on the
  single demo site, instead of tenant-wide `Sites.Read.All`.
- Secrets come from environment variables (or a local, git-ignored .env); they are never logged.
- Pre-authenticated download URLs are used once and never written to the manifest.

Standard library only (urllib), so it runs anywhere the rest of the harness runs.

CLI
---
    python -m src.connectors.sharepoint_graph check   # credentials, site, library, folder mapping
    python -m src.connectors.sharepoint_graph sync    # export + migrate into the Doc Hub
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from src.config import MIGRATION_AUDIT_PATH, SHAREPOINT_EXPORT_DIR, SHAREPOINT_MANIFEST_PATH, load_env_file

GRAPH_ROOT = "https://graph.microsoft.com/v1.0"
LOGIN_ROOT = "https://login.microsoftonline.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"

DEFAULT_FOLDER_MAP: dict[str, str] = {
    "Tendering": "sharepoint_tendering",
    "Suppliers": "sharepoint_suppliers",
    "RD-Confidential": "sharepoint_rd_confidential",
}
UNMAPPED_SOURCE = "sharepoint_unmapped"
RETRY_STATUSES = {429, 503, 504}
REQUIRED_ENV = ("M365_TENANT_ID", "M365_CLIENT_ID", "M365_CLIENT_SECRET", "SHAREPOINT_SITE")

# (method, url, headers, body) -> (status, lower-cased headers, body)
Transport = Callable[[str, str, dict[str, str], "bytes | None"], tuple[int, dict[str, str], bytes]]


class GraphError(RuntimeError):
    """Raised with a readable message; never contains secrets or tokens."""


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------
@dataclass
class SharePointConfig:
    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)
    site: str
    library: str = ""
    folder_map: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_FOLDER_MAP))
    max_file_mb: float = 25.0
    include_permissions: bool = True

    @staticmethod
    def missing_env() -> list[str]:
        load_env_file()
        return [name for name in REQUIRED_ENV if not os.getenv(name)]

    @classmethod
    def from_env(cls) -> "SharePointConfig | None":
        if cls.missing_env():
            return None
        folder_map = dict(DEFAULT_FOLDER_MAP)
        raw_map = os.getenv("SHAREPOINT_FOLDER_MAP", "").strip()
        if raw_map:
            try:
                folder_map = {str(k): str(v) for k, v in json.loads(raw_map).items()}
            except (json.JSONDecodeError, AttributeError) as exc:
                raise GraphError("SHAREPOINT_FOLDER_MAP must be a JSON object, e.g. "
                                 '{"Tendering": "sharepoint_tendering"}') from exc
        return cls(
            tenant_id=os.environ["M365_TENANT_ID"].strip(),
            client_id=os.environ["M365_CLIENT_ID"].strip(),
            client_secret=os.environ["M365_CLIENT_SECRET"].strip(),
            site=os.environ["SHAREPOINT_SITE"].strip(),
            library=os.getenv("SHAREPOINT_LIBRARY", "").strip(),
            folder_map=folder_map,
            max_file_mb=float(os.getenv("SHAREPOINT_MAX_FILE_MB") or 25),
            include_permissions=(os.getenv("SHAREPOINT_INCLUDE_PERMISSIONS") or "true").lower() != "false",
        )


# --------------------------------------------------------------------------------------
# HTTP transport (no redirects followed: download redirects must not carry the bearer token)
# --------------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=60) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in (err.headers or {}).items()}, err.read() or b""
    except urllib.error.URLError as err:
        raise GraphError(f"Network error reaching {urllib.parse.urlsplit(url).netloc}: {err.reason}") from err


# --------------------------------------------------------------------------------------
# Graph client
# --------------------------------------------------------------------------------------
class GraphClient:
    def __init__(self, config: SharePointConfig, transport: Transport = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep, max_retries: int = 5) -> None:
        self.config = config
        self.transport = transport
        self.sleep = sleep
        self.max_retries = max_retries
        self._token: str | None = None
        self._token_expiry = 0.0
        self.stats = {"requests": 0, "throttled": 0}

    # ---- auth -------------------------------------------------------------------------
    def _get_token(self, force: bool = False) -> str:
        if self._token and not force and time.time() < self._token_expiry:
            return self._token
        url = f"{LOGIN_ROOT}/{urllib.parse.quote(self.config.tenant_id)}/oauth2/v2.0/token"
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "scope": GRAPH_SCOPE,
        }).encode()
        status, _, raw = self.transport("POST", url, {"Content-Type": "application/x-www-form-urlencoded"}, body)
        data = _json(raw)
        if status != 200 or "access_token" not in data:
            code = data.get("error", f"HTTP {status}")
            hint = {
                "invalid_client": "check M365_CLIENT_ID / M365_CLIENT_SECRET (expired secret?)",
                "unauthorized_client": "the app registration is not enabled for this tenant",
                "invalid_request": "check M365_TENANT_ID",
            }.get(code, "see the error code in the Entra sign-in logs")
            raise GraphError(f"Microsoft Entra token request failed ({code}): {hint}.")
        self._token = data["access_token"]
        self._token_expiry = time.time() + int(data.get("expires_in", 3600)) - 120
        return self._token

    # ---- core request with throttling + one token refresh -----------------------------
    def request(self, url: str, authenticated: bool = True) -> tuple[int, dict[str, str], bytes]:
        if url.startswith("/"):
            url = GRAPH_ROOT + url
        refreshed = False
        for attempt in range(self.max_retries + 1):
            headers = {"Accept": "application/json"}
            if authenticated:
                headers["Authorization"] = f"Bearer {self._get_token()}"
            self.stats["requests"] += 1
            status, resp_headers, body = self.transport("GET", url, headers, None)
            if status == 401 and authenticated and not refreshed:
                self._get_token(force=True)
                refreshed = True
                continue
            if status in RETRY_STATUSES and attempt < self.max_retries:
                self.stats["throttled"] += 1
                retry_after = resp_headers.get("retry-after", "")
                delay = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else min(2 ** attempt, 30)
                self.sleep(delay)
                continue
            return status, resp_headers, body
        return status, resp_headers, body

    def get_json(self, url: str) -> dict[str, Any]:
        status, _, body = self.request(url)
        data = _json(body)
        if status != 200:
            err = data.get("error", {}) if isinstance(data.get("error"), dict) else {}
            code, message = err.get("code", f"HTTP {status}"), err.get("message", "")
            hint = ""
            if status == 403:
                hint = (" — the app has no access to this site. With Sites.Selected, grant it 'read' on the site "
                        "(see docs/SETUP_SHAREPOINT_CLAUDE_FR.md, step 4).")
            elif status == 404:
                hint = " — check SHAREPOINT_SITE (format: contoso.sharepoint.com:/sites/PT-Engineering)."
            raise GraphError(f"Graph call failed ({code}){hint} {message}".strip())
        return data

    def paged(self, url: str) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        while next_url:
            page = self.get_json(next_url)
            yield from page.get("value", [])
            next_url = page.get("@odata.nextLink")

    def download(self, item: dict[str, Any], drive_id: str) -> bytes:
        direct = item.get("@microsoft.graph.downloadUrl")
        if direct:  # pre-authenticated, short-lived: must be fetched WITHOUT the bearer token
            status, _, body = self.request(direct, authenticated=False)
        else:
            status, headers, body = self.request(f"/drives/{drive_id}/items/{item['id']}/content")
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                status, _, body = self.request(headers["location"], authenticated=False)
        if status != 200:
            raise GraphError(f"Download failed for '{item.get('name')}' (HTTP {status}).")
        return body

    # ---- SharePoint resources ----------------------------------------------------------
    def resolve_site(self) -> dict[str, Any]:
        ref = self.config.site.strip().rstrip("/")
        if ref.startswith("https://"):
            parts = urllib.parse.urlsplit(ref)
            ref = f"{parts.netloc}:{parts.path}"
        if ":/" in ref:
            host, path = ref.split(":", 1)
            return self.get_json(f"/sites/{host}:{urllib.parse.quote(path)}")
        return self.get_json(f"/sites/{urllib.parse.quote(ref, safe=',.-')}")

    def resolve_drive(self, site_id: str) -> dict[str, Any]:
        if not self.config.library:
            return self.get_json(f"/sites/{site_id}/drive")
        drives = list(self.paged(f"/sites/{site_id}/drives"))
        for drive in drives:
            if drive.get("name", "").lower() == self.config.library.lower():
                return drive
        names = ", ".join(sorted(d.get("name", "?") for d in drives)) or "none"
        raise GraphError(f"Library '{self.config.library}' not found on the site. Available: {names}.")

    def children(self, drive_id: str, item_id: str | None = None) -> Iterator[dict[str, Any]]:
        node = "root" if item_id is None else f"items/{item_id}"
        yield from self.paged(f"/drives/{drive_id}/{node}/children?$top=200")

    def permissions_summary(self, drive_id: str, item_id: str) -> dict[str, Any]:
        status, _, body = self.request(f"/drives/{drive_id}/items/{item_id}/permissions")
        if status != 200:
            return {"available": False, "reason": f"HTTP {status}"}
        principals, anonymous = [], False
        for perm in _json(body).get("value", []):
            roles = perm.get("roles", [])
            link = perm.get("link") or {}
            if link:
                scope = link.get("scope", "unknown")
                anonymous = anonymous or scope == "anonymous"
                principals.append({"type": f"link:{scope}", "roles": roles})
                continue
            identity = perm.get("grantedToV2") or perm.get("grantedTo") or {}
            if "group" in identity or "siteGroup" in identity:
                group = identity.get("group") or identity.get("siteGroup") or {}
                principals.append({"type": "group", "name": group.get("displayName", "?"), "roles": roles})
            elif identity:
                principals.append({"type": "user", "roles": roles})  # no personal names in the manifest
        return {"available": True, "principals": principals, "anonymous_link": anonymous}


# --------------------------------------------------------------------------------------
# Sync: SharePoint library -> local export laid out as <source_key>/<path>
# --------------------------------------------------------------------------------------
def sync_library(client: GraphClient, export_dir: Path = SHAREPOINT_EXPORT_DIR,
                 manifest_path: Path = SHAREPOINT_MANIFEST_PATH) -> dict[str, Any]:
    started = time.perf_counter()
    cfg = client.config
    site = client.resolve_site()
    drive = client.resolve_drive(site["id"])
    drive_id = drive["id"]

    previous = _json(manifest_path.read_bytes()) if manifest_path.is_file() else {}
    prev_items = {it["id"]: it for it in previous.get("items", [])}
    export_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict[str, Any]] = []
    report = {"downloaded": 0, "unchanged": 0, "removed": 0, "skipped": [], "anonymous_links": 0}
    max_bytes = int(cfg.max_file_mb * 1024 * 1024)

    def visit(entry: dict[str, Any], source_key: str, rel_parts: list[str]) -> None:
        if "folder" in entry:
            for child in client.children(drive_id, entry["id"]):
                visit(child, source_key, rel_parts + [child["name"]])
            return
        if "file" not in entry:
            return  # OneNote notebooks, packages, etc.
        library_path = "/".join(rel_parts)
        if entry.get("size", 0) > max_bytes:
            report["skipped"].append({"path": library_path, "reason": f"larger than {cfg.max_file_mb:g} MB"})
            return
        export_rel = Path(source_key, *(rel_parts[1:] if source_key != UNMAPPED_SOURCE else rel_parts))
        local = export_dir / export_rel
        prev = prev_items.get(entry["id"])
        if prev and prev.get("eTag") == entry.get("eTag") and local.is_file():
            report["unchanged"] += 1
        else:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(client.download(entry, drive_id))
            report["downloaded"] += 1
        record = {
            "id": entry["id"],
            "name": entry["name"],
            "library_path": library_path,
            "export_path": export_rel.as_posix(),
            "source_key": source_key,
            "size": entry.get("size", 0),
            "eTag": entry.get("eTag"),
            "last_modified": entry.get("lastModifiedDateTime"),
            "web_url": entry.get("webUrl"),
        }
        if cfg.include_permissions:
            record["permissions"] = client.permissions_summary(drive_id, entry["id"])
            if record["permissions"].get("anonymous_link"):
                report["anonymous_links"] += 1
        items.append(record)

    folder_map_ci = {k.lower(): v for k, v in cfg.folder_map.items()}
    for top in client.children(drive_id):
        key = folder_map_ci.get(top["name"].lower(), UNMAPPED_SOURCE) if "folder" in top else UNMAPPED_SOURCE
        visit(top, key, [top["name"]])

    # Files deleted (or moved out) upstream must not linger in the export
    keep = {export_dir / it["export_path"] for it in items}
    for path in sorted(export_dir.rglob("*"), reverse=True):
        if path.is_file() and path not in keep:
            path.unlink()
            report["removed"] += 1
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()

    by_source: dict[str, int] = {}
    for it in items:
        by_source[it["source_key"]] = by_source.get(it["source_key"], 0) + 1

    manifest = {
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "site": {"id": site["id"], "name": site.get("displayName") or site.get("name"), "web_url": site.get("webUrl")},
        "library": {"id": drive_id, "name": drive.get("name"), "web_url": drive.get("webUrl")},
        "folder_map": cfg.folder_map,
        "items": items,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    report.update({
        "site": manifest["site"],
        "library": manifest["library"],
        "items": len(items),
        "by_source": by_source,
        "graph_requests": client.stats["requests"],
        "throttled_retries": client.stats["throttled"],
        "duration_s": round(time.perf_counter() - started, 2),
        "manifest_path": str(manifest_path),
    })
    return report


def sync_and_migrate(config: SharePointConfig | None = None, transport: Transport = urllib_transport,
                     export_dir: Path = SHAREPOINT_EXPORT_DIR, manifest_path: Path = SHAREPOINT_MANIFEST_PATH,
                     **migration_kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Syncs the library, then runs the standard migration on the export. Returns (sync_report, audit)."""
    from src.migration.etl_to_dochub import run_migration

    config = config or SharePointConfig.from_env()
    if config is None:
        raise GraphError("SharePoint is not configured. Missing: " + ", ".join(SharePointConfig.missing_env()))
    sync_report = sync_library(GraphClient(config, transport), export_dir, manifest_path)
    migration_kwargs.setdefault("reset", True)
    audit = run_migration(legacy_dir=export_dir, **migration_kwargs)

    # Link every migration event back to its SharePoint item (for the UI and the audit trail)
    by_export = {it["export_path"]: it for it in _json(manifest_path.read_bytes()).get("items", [])}
    for event in audit["events"]:
        origin = by_export.get(Path(event["file"]).as_posix())
        if origin:
            event["origin_url"] = origin.get("web_url")
            event["library_path"] = origin.get("library_path")
            perms = origin.get("permissions") or {}
            if perms.get("anonymous_link"):
                event["warning"] = "anonymous sharing link in SharePoint"
    audit["source_root"] = f"SharePoint: {sync_report['site']['web_url']} / {sync_report['library']['name']}"
    audit["sharepoint_sync"] = {k: v for k, v in sync_report.items() if k != "manifest_path"}
    audit_path = Path(migration_kwargs.get("audit_path", MIGRATION_AUDIT_PATH))
    audit_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")
    return sync_report, audit


def check_connection(config: SharePointConfig, transport: Transport = urllib_transport) -> dict[str, Any]:
    """Dry run: token, site, library and how each top-level folder would be mapped. Downloads nothing."""
    client = GraphClient(config, transport)
    client._get_token()
    site = client.resolve_site()
    drive = client.resolve_drive(site["id"])
    folder_map_ci = {k.lower(): v for k, v in config.folder_map.items()}
    mapping = []
    for top in client.children(drive["id"]):
        kind = "folder" if "folder" in top else "file"
        key = folder_map_ci.get(top["name"].lower(), UNMAPPED_SOURCE) if kind == "folder" else UNMAPPED_SOURCE
        mapping.append({"name": top["name"], "kind": kind, "source_key": key,
                        "child_count": (top.get("folder") or {}).get("childCount")})
    return {"site": site.get("displayName") or site.get("name"), "site_url": site.get("webUrl"),
            "library": drive.get("name"), "top_level": mapping}


def _json(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "check"
    try:
        config = SharePointConfig.from_env()
        if config is None:
            print("Missing environment variables: " + ", ".join(SharePointConfig.missing_env()))
            print("Copy .env.example to .env and fill it in (see docs/SETUP_SHAREPOINT_CLAUDE_FR.md).")
            return 2
        if command == "check":
            print(json.dumps(check_connection(config), indent=2, ensure_ascii=False))
        elif command == "sync":
            sync_report, audit = sync_and_migrate(config)
            print(json.dumps({k: v for k, v in sync_report.items() if k != "skipped"}, indent=2, ensure_ascii=False))
            print("Migration summary:", json.dumps(audit["summary"]))
        else:
            print(__doc__)
            return 1
    except GraphError as err:
        print(f"ERROR: {err}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

"""Unit tests for the Microsoft Graph SharePoint connector, against an in-memory fake Graph.

No network, no tenant needed: the fake reproduces paging, throttling (429 + Retry-After),
token expiry (401), pre-authenticated download URLs and per-item permissions.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from src.connectors.sharepoint_graph import (
    UNMAPPED_SOURCE,
    GraphClient,
    GraphError,
    SharePointConfig,
    check_connection,
    sync_and_migrate,
    sync_library,
)
from src.migration.etl_to_dochub import read_document_text, search_dochub

SPEC_400 = (b"Document Ref: SP-GRID-400\nPower Transformer 400/132 kV, 250 MVA, ONAN/ONAF, IEC 60076.\n"
            b"Approved for bidding.")
SPEC_RD = b"Document Ref: SP-RD-001\nCore loss study 400 kV. TRADE_SECRET_RD_ONLY figures."


def make_docx(text: str) -> bytes:
    buf = io.BytesIO()
    body = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in text.splitlines())
    xml = ('<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w='
           '"http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
           f"{body}</w:body></w:document>")
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


SPEC_DOCX = make_docx("Document Ref: SP-BPDB-33\nPower Transformer 33 kV 26 MVA ONAN IEC 60076")


class FakeGraph:
    """Minimal Graph + Entra emulation keyed on URL path."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.tokens_issued = 0
        self.throttle_once = {"/v1.0/drives/D1/root/children"}
        self.expire_token_once = True
        self.files = {
            "F1": ("GridCo_400kV_Approved.txt", SPEC_400, "e1"),
            "F2": ("BPDB_33kV_Spec.docx", SPEC_DOCX, "e2"),
            "F3": ("Core_Loss_Study.txt", SPEC_RD, "e3"),
            "F4": ("Random_Notes.txt", b"Document Ref: MISC-1\nmeeting notes 400 kV", "e4"),
            "F5": ("Tender_DRAFT_v2.txt", b"Document Ref: DR-1\n400 kV draft", "e5"),
        }
        self.folders = {"T": ["F1", "F2", "F5"], "R": ["F3"], "X": ["F4"]}

    def file_item(self, fid: str, with_download_url: bool = True) -> dict:
        name, content, etag = self.files[fid]
        item = {"id": fid, "name": name, "file": {}, "size": len(content), "eTag": etag,
                "webUrl": f"https://contoso.sharepoint.com/sites/PT/Shared%20Documents/{name}",
                "lastModifiedDateTime": "2026-11-01T10:00:00Z"}
        if with_download_url:
            item["@microsoft.graph.downloadUrl"] = f"https://download.example/{fid}?tempauth=xyz"
        return item

    def __call__(self, method, url, headers, body):
        parts = urlsplit(url)
        path, query = parts.path, parts.query
        authed = "Authorization" in headers
        self.calls.append((method, url, authed))

        if parts.netloc == "login.microsoftonline.com":
            form = dict(p.split("=", 1) for p in body.decode().split("&"))
            if form["client_secret"] != "s3cret":
                return 401, {}, json.dumps({"error": "invalid_client"}).encode()
            self.tokens_issued += 1
            return 200, {}, json.dumps({"access_token": f"tok{self.tokens_issued}", "expires_in": 3600}).encode()

        if parts.netloc == "download.example":
            assert not authed, "bearer token must never be sent to a pre-authenticated download URL"
            return 200, {}, self.files[path.strip("/")][1]

        if parts.netloc == "redirect.example":
            assert not authed
            return 200, {}, self.files[path.strip("/")][1]

        assert authed, f"Graph call without token: {url}"
        if self.expire_token_once and headers["Authorization"] == "Bearer tok1":
            self.expire_token_once = False
            return 401, {}, json.dumps({"error": {"code": "InvalidAuthenticationToken"}}).encode()
        if path in self.throttle_once and "skiptoken" not in query:
            self.throttle_once.discard(path)
            return 429, {"retry-after": "3"}, b"{}"

        routes = {
            "/v1.0/sites/contoso.sharepoint.com:/sites/PT": {
                "id": "S1", "displayName": "PT Engineering", "webUrl": "https://contoso.sharepoint.com/sites/PT"},
            "/v1.0/sites/S1/drive": {"id": "D1", "name": "Documents", "webUrl": "https://contoso.sharepoint.com/sites/PT/Shared%20Documents"},
            "/v1.0/sites/S1/drives": {"value": [{"id": "D1", "name": "Documents"}, {"id": "D2", "name": "Archive"}]},
        }
        for folder_id, fids in self.folders.items():
            routes[f"/v1.0/drives/D1/items/{folder_id}/children"] = {
                "value": [self.file_item(f, with_download_url=(f != "F2")) for f in fids if f in self.files]}
        if path == "/v1.0/drives/D1/root/children":
            if "skiptoken" not in query:  # page 1 of 2
                return 200, {}, json.dumps({
                    "value": [{"id": "T", "name": "Tendering", "folder": {"childCount": 3}},
                              {"id": "R", "name": "RD-Confidential", "folder": {"childCount": 1}}],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/drives/D1/root/children?$top=200&$skiptoken=p2",
                }).encode()
            return 200, {}, json.dumps({"value": [{"id": "X", "name": "Misc", "folder": {"childCount": 1}}]}).encode()
        if path == "/v1.0/drives/D1/items/F2/content":
            return 302, {"location": "https://redirect.example/F2"}, b""
        if path.endswith("/permissions"):
            fid = path.split("/")[-2]
            perms = [{"roles": ["read"], "grantedToV2": {"siteGroup": {"displayName": "PT Members"}}},
                     {"roles": ["write"], "grantedToV2": {"user": {"displayName": "Jane Doe"}}}]
            if fid == "F4":
                perms.append({"roles": ["read"], "link": {"scope": "anonymous", "type": "view"}})
            return 200, {}, json.dumps({"value": perms}).encode()
        if path in routes:
            return 200, {}, json.dumps(routes[path]).encode()
        return 404, {}, json.dumps({"error": {"code": "itemNotFound", "message": path}}).encode()


def config(**overrides) -> SharePointConfig:
    base = dict(tenant_id="tenant-guid", client_id="app-guid", client_secret="s3cret",
                site="https://contoso.sharepoint.com/sites/PT")
    base.update(overrides)
    return SharePointConfig(**base)


@pytest.fixture()
def fake() -> FakeGraph:
    return FakeGraph()


def test_sync_pages_retries_and_maps_folders(tmp_path: Path, fake: FakeGraph):
    slept: list[float] = []
    client = GraphClient(config(), fake, sleep=slept.append)
    report = sync_library(client, tmp_path / "export", tmp_path / "manifest.json")

    assert slept == [3.0], "429 must wait for Retry-After"
    assert report["throttled_retries"] == 1
    assert fake.tokens_issued == 2, "expired token (401) must be refreshed once"
    assert report["items"] == 5 and report["downloaded"] == 5
    assert report["by_source"] == {"sharepoint_tendering": 3, "sharepoint_rd_confidential": 1, UNMAPPED_SOURCE: 1}
    assert (tmp_path / "export/sharepoint_tendering/GridCo_400kV_Approved.txt").read_bytes() == SPEC_400
    assert (tmp_path / f"export/{UNMAPPED_SOURCE}/Misc/Random_Notes.txt").is_file()
    assert report["anonymous_links"] == 1

    manifest = json.loads((tmp_path / "manifest.json").read_text())
    dumped = json.dumps(manifest)
    assert "tempauth" not in dumped, "pre-authenticated URLs must not be persisted"
    assert "Jane Doe" not in dumped, "no personal names in the manifest"
    assert "s3cret" not in dumped and "tok" not in dumped


def test_second_sync_is_incremental_and_removes_deleted_files(tmp_path: Path, fake: FakeGraph):
    sync_library(GraphClient(config(), fake, sleep=lambda s: None), tmp_path / "e", tmp_path / "m.json")
    del fake.files["F5"]  # deleted upstream
    fake.files["F1"] = (fake.files["F1"][0], SPEC_400 + b"\nRev B", "e1-v2")  # edited upstream
    report = sync_library(GraphClient(config(), fake, sleep=lambda s: None), tmp_path / "e", tmp_path / "m.json")
    assert report["downloaded"] == 1 and report["unchanged"] == 3 and report["removed"] == 1
    assert not (tmp_path / "e/sharepoint_tendering/Tender_DRAFT_v2.txt").exists()
    assert (tmp_path / "e/sharepoint_tendering/GridCo_400kV_Approved.txt").read_bytes().endswith(b"Rev B")


def test_sync_then_migrate_inherits_access_rights(tmp_path: Path, fake: FakeGraph):
    fake.throttle_once = set()  # throttling is covered above; keep this test instant
    sync, audit = sync_and_migrate(
        config(), fake, export_dir=tmp_path / "export", manifest_path=tmp_path / "manifest.json",
        db_path=tmp_path / "hub/doc_hub.db", audit_path=tmp_path / "hub/audit.json", hub_dir=tmp_path / "hub",
    )
    assert audit["summary"] == {"scanned": 5, "migrated": 4, "deduplicated": 0, "quarantined": 1}
    assert audit["source_root"].startswith("SharePoint: https://contoso.sharepoint.com/sites/PT")
    events = {Path(e["file"]).name: e for e in audit["events"]}
    assert events["Tender_DRAFT_v2.txt"]["reason"] == "NON_APPROVED_LIFECYCLE_STATUS"
    assert events["BPDB_33kV_Spec.docx"]["metadata"]["voltage_kv"] == "33 kV"
    assert events["Core_Loss_Study.txt"]["allowed_roles"] == ["rd_lead", "admin"]
    assert events["Random_Notes.txt"]["allowed_roles"] == ["admin"], "unmapped folders are deny-by-default"
    assert events["Random_Notes.txt"]["warning"] == "anonymous sharing link in SharePoint"
    assert events["GridCo_400kV_Approved.txt"]["origin_url"].startswith("https://contoso.sharepoint.com/")
    assert json.loads((tmp_path / "hub/audit.json").read_text())["sharepoint_sync"]["items"] == 5

    db = tmp_path / "hub/doc_hub.db"
    tender = search_dochub("400 kV", "tendering_engineer", db_path=db)
    names = {r["canonical_name"] for r in tender["documents"]}
    assert any("SP-GRID-400" in n for n in names)
    assert not any("SP-RD-001" in n or "MISC-1" in n for n in names)
    assert tender["rbac_blocked_matches"] >= 2
    assert any("SP-RD-001" in r["canonical_name"] for r in search_dochub("core loss", "rd_lead", db_path=db)["documents"])


def test_check_connection_and_library_selection(fake: FakeGraph):
    fake.throttle_once = set()
    result = check_connection(config(), fake)
    assert result["site"] == "PT Engineering" and result["library"] == "Documents"
    assert {r["name"]: r["source_key"] for r in result["top_level"]} == {
        "Tendering": "sharepoint_tendering", "RD-Confidential": "sharepoint_rd_confidential", "Misc": UNMAPPED_SOURCE}
    with pytest.raises(GraphError, match="Library 'Contracts' not found.*Archive, Documents"):
        check_connection(config(library="Contracts"), fake)


def test_readable_errors_without_secrets(fake: FakeGraph):
    fake.throttle_once = set()
    with pytest.raises(GraphError) as err:
        check_connection(config(client_secret="wrong"), fake)
    assert "invalid_client" in str(err.value) and "wrong" not in str(err.value)
    with pytest.raises(GraphError, match="check SHAREPOINT_SITE"):
        check_connection(config(site="contoso.sharepoint.com:/sites/Nope"), fake)
    assert "s3cret" not in repr(config())


def test_config_from_env(monkeypatch):
    for name in ("M365_TENANT_ID", "M365_CLIENT_ID", "M365_CLIENT_SECRET", "SHAREPOINT_SITE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("src.connectors.sharepoint_graph.load_env_file", lambda *a: [])
    assert SharePointConfig.from_env() is None
    monkeypatch.setenv("M365_TENANT_ID", "t")
    monkeypatch.setenv("M365_CLIENT_ID", "c")
    monkeypatch.setenv("M365_CLIENT_SECRET", "s")
    monkeypatch.setenv("SHAREPOINT_SITE", "contoso.sharepoint.com:/sites/PT")
    monkeypatch.setenv("SHAREPOINT_FOLDER_MAP", '{"Offres": "sharepoint_tendering"}')
    cfg = SharePointConfig.from_env()
    assert cfg.folder_map == {"Offres": "sharepoint_tendering"} and cfg.include_permissions


def test_docx_text_extraction(tmp_path: Path):
    path = tmp_path / "spec.docx"
    path.write_bytes(SPEC_DOCX)
    assert "33 kV 26 MVA" in read_document_text(path)
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"not a zip")
    assert read_document_text(broken) == ""

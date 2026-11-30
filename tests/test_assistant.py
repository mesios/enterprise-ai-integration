"""Unit tests for the governed assistant (Ask the hub), on isolated databases and a fake Claude."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.harness.assistant import ask_hub, extract_citations, query_terms, retrieve_sources
from src.harness.llm_client import EnterpriseLLMClient
from src.migration.etl_to_dochub import run_migration
from src.plm.mock_plm import init_plm_db
from src.second_brain.knowledge_graph import init_second_brain_db


@pytest.fixture(scope="module")
def dbs(tmp_path_factory) -> dict:
    root = tmp_path_factory.mktemp("hub")
    run_migration(db_path=root / "hub/doc_hub.db", audit_path=root / "hub/audit.json", hub_dir=root / "hub", reset=True)
    init_plm_db(db_path=root / "plm.db", reset=True).close()
    init_second_brain_db(db_path=root / "brain.db", reset=True).close()
    return {"dochub_db": root / "hub/doc_hub.db", "plm_db": root / "plm.db", "brain_db": root / "brain.db"}


class Fake:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.sent = answer, error, []

    def __call__(self, system, user, model, max_tokens):
        self.sent.append(user)
        if self.error:
            raise self.error
        if self.answer is not None:
            return self.answer, 50, 10
        ids = [ln.split("]")[0][1:] for ln in user.splitlines() if ln.startswith("[")]
        return "\n".join(f"- point [{i}]" for i in ids), 50, 10


def live(tmp_path, fake) -> EnterpriseLLMClient:
    return EnterpriseLLMClient("anthropic", anthropic_caller=fake, usage_path=tmp_path / "u.json")


def test_french_question_is_expanded_to_english_terms():
    terms = query_terms("Quels risques fournisseurs sur les traversées 400 kV ?")
    assert {"bushing", "supplier", "risk", "400", "kv"} <= set(terms)
    assert "quels" not in terms and "les" not in terms


def test_french_question_finds_bushing_sources(dbs):
    res = retrieve_sources("Quels risques fournisseurs sur les traversées 400 kV ?", "tendering_engineer", **dbs)
    ids = [s["id"] for s in res["sources"]]
    assert {"SUP-BSH-2026-04", "MEM-002"} <= set(ids[:3])


def test_rbac_and_time_validity(dbs):
    q = "Which supplier rule applies to 400 kV OIP bushings?"
    today = retrieve_sources(q, "tendering_engineer", **dbs)
    assert "MEM-003" not in {s["id"] for s in today["sources"]} and today["expired_filtered"] >= 1
    past = retrieve_sources(q, "tendering_engineer", as_of="2025-03-01", **dbs)
    assert "MEM-003" in {s["id"] for s in past["sources"]}, "the 2022 rule was valid in March 2025"

    core = "How can we reduce no-load core losses on a 400 kV unit?"
    tender = retrieve_sources(core, "tendering_engineer", **dbs)
    assert not {"MEM-005", "RD-IP-2026-009"} & {s["id"] for s in tender["sources"]}
    assert tender["rbac_blocked"]["documents"] + tender["rbac_blocked"]["lessons"] >= 2


def test_rd_content_stays_on_premise_even_for_rd_lead(tmp_path, dbs):
    fake = Fake()
    res = ask_hub("How can we reduce no-load core losses on a 400 kV unit?", "rd_lead", llm=live(tmp_path, fake), **dbs)
    assert {s["id"] for s in res["kept_on_premise"]} == {"MEM-005", "RD-IP-2026-009"}
    assert all("SECRET-CORE-ALPHA-99" not in u and "MEM-005" not in u for u in fake.sent)
    assert "Laser-scribed" in res["kept_on_premise"][0]["snippet"] + res["kept_on_premise"][1]["snippet"]


def test_answer_is_cited_and_checked(tmp_path, dbs):
    q = "What should we watch out for when bidding a 400 kV transformer for an urban substation?"
    ok = ask_hub(q, "tendering_engineer", llm=live(tmp_path, Fake()), **dbs)
    assert ok["mode"].startswith("claude_api") and ok["warnings"] == [] and all(s["cited"] for s in ok["sources"])
    assert ok["context_sent"].startswith("Question:")

    bad = ask_hub(q, "tendering_engineer", llm=live(tmp_path, Fake("- Use BSH-999-XX-R1 [MEM-001][DOC-404].")), **dbs)
    joined = " ".join(bad["warnings"])
    assert "DOC-404" in joined and "BSH-999-XX-R1" in joined

    uncited = ask_hub(q, "tendering_engineer", llm=live(tmp_path, Fake("Just trust me.")), **dbs)
    assert "The answer cites no source." in uncited["warnings"]


def test_offline_no_match_and_fallback(tmp_path, dbs, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("src.harness.llm_client.load_env_file", lambda *a: [])
    offline = ask_hub("Quelle pièce pour les traversées 400 kV ?", "tendering_engineer",
                      llm=EnterpriseLLMClient("offline", usage_path=tmp_path / "u.json"), **dbs)
    assert offline["mode"] == "deterministic_offline" and "[SUP-BSH-2026-04]" in offline["answer"]

    fake = Fake()
    nothing = ask_hub("What is the weather in Paris?", "tendering_engineer", llm=live(tmp_path, fake), **dbs)
    assert nothing["mode"].startswith("no_source") and fake.sent == []

    broken = ask_hub("400 kV bushing lead time", "procurement", llm=live(tmp_path, Fake(error=ConnectionError())), **dbs)
    assert broken["mode"].startswith("offline_fallback (API error: network error") and broken["sources"]


def test_extract_citations():
    assert extract_citations("a [MEM-001] b [SUP-BSH-2026-04, BSH-400-RIP-R3] c [MEM-001]") == [
        "MEM-001", "SUP-BSH-2026-04", "BSH-400-RIP-R3"]


def test_lessons_for_another_voltage_class_are_not_returned(dbs):
    """A question about a 400 kV unit must not surface the 33 kV or 230 kV noise lessons."""
    ids = {s["id"] for s in retrieve_sources("How can we reduce noise on a 400 kV unit?", "tendering_engineer", **dbs)["sources"]}
    assert "MEM-001" in ids and not {"MEM-007", "MEM-008"} & ids
    night = {s["id"] for s in retrieve_sources("How do we handle fan noise at night?", "tendering_engineer", **dbs)["sources"]}
    assert "MEM-008" in night

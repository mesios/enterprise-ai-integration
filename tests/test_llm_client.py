"""Unit tests for the Claude provider and its guardrails. No API key or network needed."""

from __future__ import annotations

import io
import json
import sys

import pytest

from src.harness import llm_client
from src.harness.llm_client import EnterpriseLLMClient, build_llm_context, parse_bullets, ungrounded_references


def payload(role: str = "tendering_engineer", excerpt: str = "400 kV spec, IEC 60076") -> dict:
    return {
        "user_role": role,
        "extracted_requirements": {"rfq_ref": "RFQ-NG-1", "customer": "NordGrid", "voltage_kv": "400/225 kV",
                                   "power_mva": 250.0, "standard": "IEC 60076", "max_noise_db": 63.0},
        "doc_hub_results": {"documents": [{"doc_id": "PT-DOC-1", "doc_ref": "GRID-400", "source_system": "sharepoint_tendering",
                                           "excerpt": excerpt, "content_text": "x" * 5000}]},
        "plm_check": {"bom": {"bom_id": "BOM-PT-400-250-V2"}, "estimated_material_cost_eur": 1_000_000,
                      "critical_path_lead_time_weeks": 16, "components": [{"part_id": "CORE-1"}] * 30,
                      "obsolete_alerts": [{"obsolete_part_id": "BSH-400-OIP-R1", "replacement_part_id": "BSH-400-RIP-R3",
                                           "eco_reference": "ECO-2026-041", "cost_delta_eur": 6500,
                                           "lead_time_saving_weeks": 26}]},
        "second_brain": {"active_memories": [{"memory_id": "MEM-001", "title": "Acoustic limit", "insight": "...",
                                              "recommended_action": "Add ACOUST-SHIELD-R1"}]},
        "compliance_matrix": [{"requirement": "Noise", "status": "DEVIATION_MITIGATION_REQUIRED"}],
        "hitl_gate": {"hitl_required": True, "approver_role": "engineering_lead", "reasons": ["obsolete part"]},
        "cad_package": {"scad_path": "/srv/app/runtime_data/cad/x.scad"},
    }


GOOD_ANSWER = """- NordGrid RFQ-NG-1 asks for a 400/225 kV, 250 MVA unit under IEC 60076.
- Baseline BOM-PT-400-250-V2; **BSH-400-OIP-R1** is obsolete (ECO-2026-041), use BSH-400-RIP-R3 (+6,500 EUR).
- Noise target 63 dB(A): add ACOUST-SHIELD-R1 per MEM-001.
- Sign-off required from engineering_lead."""


class FakeCaller:
    def __init__(self, text: str = GOOD_ANSWER, error: Exception | None = None):
        self.text, self.error, self.calls = text, error, []

    def __call__(self, system, user, model, max_tokens):
        self.calls.append({"system": system, "user": user, "model": model, "max_tokens": max_tokens})
        if self.error:
            raise self.error
        return self.text, 1200, 180


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_client, "load_env_file", lambda *a: [])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    monkeypatch.delenv("LLM_MAX_CALLS_PER_DAY", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)


def client(tmp_path, caller=None, **kw):
    return EnterpriseLLMClient(provider="claude", anthropic_caller=caller or FakeCaller(), usage_path=tmp_path / "u.json", **kw)


def test_claude_brief_parsed_with_tokens_and_model(tmp_path):
    caller = FakeCaller()
    brief = client(tmp_path, caller).synthesize_executive_brief(payload())
    assert brief["mode"] == "claude_api (claude-sonnet-5-5)"
    assert brief["tokens_used"] == 1380 and len(brief["highlights"]) == 4
    assert brief["highlights"][1].startswith("Baseline BOM-PT-400-250-V2; BSH-400-OIP-R1 is obsolete")
    assert brief["grounding_warnings"] == []
    sent = caller.calls[0]
    assert sent["model"] == "claude-sonnet-5-5" and "Use ONLY the facts" in sent["system"]
    assert "/srv/app" not in sent["user"], "file paths must not leave the process"
    assert "x" * 400 not in sent["user"], "document bodies are not sent, only short excerpts"


def test_model_is_configurable(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-5-5")
    caller = FakeCaller()
    c = client(tmp_path, caller)
    assert c.label == "Claude (claude-opus-5-5)"
    c.synthesize_executive_brief(payload())
    assert caller.calls[0]["model"] == "claude-opus-5-5"


def test_api_error_falls_back_to_deterministic(tmp_path):
    brief = client(tmp_path, FakeCaller(error=TimeoutError())).synthesize_executive_brief(payload())
    assert brief["mode"].startswith("offline_fallback (API error: network error")
    assert any("BSH-400-OIP-R1" in line for line in brief["highlights"])


def test_restricted_ip_is_never_sent(tmp_path):
    caller = FakeCaller()
    leaky = payload(excerpt="core figures SECRET-CORE-ALPHA-99")
    brief = client(tmp_path, caller).synthesize_executive_brief(leaky)
    assert caller.calls == [] and "blocked before send" in brief["mode"]
    # even the R&D lead, who may read it, does not send it to an external API
    brief = client(tmp_path, caller).synthesize_executive_brief(payload(role="rd_lead", excerpt="SECRET-CORE-ALPHA-99"))
    assert caller.calls == [] and "blocked before send" in brief["mode"]


def test_daily_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MAX_CALLS_PER_DAY", "2")
    caller = FakeCaller()
    modes = [client(tmp_path, caller).synthesize_executive_brief(payload())["mode"] for _ in range(3)]
    assert modes[:2] == ["claude_api (claude-sonnet-5-5)"] * 2
    assert modes[2] == "offline_fallback (daily LLM quota reached)" and len(caller.calls) == 2


def test_invented_part_numbers_are_flagged(tmp_path):
    answer = GOOD_ANSWER + "\n- Alternative bushing BSH-400-XYZ-R9 also qualifies."
    brief = client(tmp_path, FakeCaller(answer)).synthesize_executive_brief(payload())
    assert brief["grounding_warnings"] == ["BSH-400-XYZ-R9"]


def test_offline_without_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    c = EnterpriseLLMClient(provider="anthropic", usage_path=tmp_path / "u.json")
    assert not c.is_live_api and c.label == "Offline deterministic"
    assert c.synthesize_executive_brief(payload())["mode"] == "deterministic_offline_harness"
    assert EnterpriseLLMClient.available_providers()["anthropic"] is False


def test_helpers():
    assert parse_bullets("1. one\n* two\n\n• **three**") == ["one", "two", "three"]
    assert ungrounded_references("Use ECO-2026-041 and ECO-2099-001", '{"eco": "ECO-2026-041"}') == ["ECO-2099-001"]
    ctx = build_llm_context(payload())
    assert "cad_package" not in ctx and "components" not in ctx["plm"]


def test_call_claude_with_real_sdk(monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    try:  # recent SDKs ship on httpx2, older ones on httpx
        import httpx2 as httpx
    except ImportError:
        httpx = pytest.importorskip("httpx")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": seen["body"]["model"],
            "content": [{"type": "text", "text": "- ok"}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 3}})

    real = anthropic.Anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: real(
        **kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))))
    text, i, o = llm_client.call_claude("sys", "user msg", "claude-sonnet-5-5", 100)
    assert (text, i, o) == ("- ok", 10, 3)
    assert seen["url"].endswith("/v1/messages")
    auth = seen["headers"].get("x-api-key") or seen["headers"].get("authorization", "").removeprefix("Bearer ")
    assert auth == "sk-ant-test"
    assert seen["body"]["system"] == "sys" and seen["body"]["max_tokens"] == 100
    assert seen["body"]["messages"] == [{"role": "user", "content": "user msg"}]


def test_call_claude_without_sdk(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # import fails -> stdlib HTTPS path
    captured = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(request, timeout):
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["body"] = json.loads(request.data)
        return Resp(json.dumps({"content": [{"type": "text", "text": "- fine"}],
                                "usage": {"input_tokens": 5, "output_tokens": 2}}).encode())

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", fake_urlopen)
    assert llm_client.call_claude("s", "u", "claude-sonnet-5-5", 50) == ("- fine", 5, 2)
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["body"]["model"] == "claude-sonnet-5-5"



def test_api_errors_become_readable_reasons() -> None:
    from src.harness.llm_client import explain_api_error

    class FakeSdkError(Exception):
        def __init__(self, status_code: int, message: str) -> None:
            super().__init__(message)
            self.status_code, self.message = status_code, message

    cases = [
        (FakeSdkError(401, "invalid x-api-key"), "invalid API key"),
        (FakeSdkError(400, "Your credit balance is too low to access the Anthropic API."), "no API credits"),
        (FakeSdkError(404, "model: claude-x"), "model not found"),
        (FakeSdkError(429, "rate limited"), "rate or spend limit"),
        (RuntimeError("Anthropic API HTTP 401 authentication_error"), "invalid API key"),
        (ConnectionError("Connection refused"), "network error"),
    ]
    for exc, expected in cases:
        assert expected in explain_api_error(exc)

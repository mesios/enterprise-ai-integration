"""Interactive demo console for the Enterprise AI Integration Harness.

Run via:
    streamlit run app.py

Works 100% offline by default (deterministic harness mode), so live demos never depend on
network access or an external LLM.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import time
import unittest
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.cad_automation.parametric_transformer import generate_parametric_cad_package
from src.config import (AUDIT_LOG_PATH, MIGRATION_AUDIT_PATH, RFQ_DIR, RFQ_INBOX_DIR, SHAREPOINT_EXPORT_DIR,
                        env_file_path, load_env_file)
from src.connectors.sharepoint_graph import GraphError, SharePointConfig, sync_and_migrate
from src.harness.assistant import ask_hub
from src.harness.customer_letter import APPROVER_ROLES, approve_letter, draft_letter, scan_customer_outbound
from src.harness.guardrails import RESTRICTED_IP_PATTERNS, append_audit_event, scan_for_ip_leakage
from src.harness.llm_client import EnterpriseLLMClient
from src.harness.orchestrator import parse_rfq_requirements, run_tendering_harness
from src.harness.rfq_intake import FIELDS, detect_language, intake_email, load_email
from src.migration.etl_to_dochub import ACL_MAPPING, run_migration
from src.plm.mock_plm import init_plm_db, list_all_parts
from src.second_brain.graph_view import build_knowledge_graph, graph_edge_table, render_graph_html
from src.second_brain.knowledge_graph import init_second_brain_db

st.set_page_config(page_title="Enterprise AI Integration Harness", page_icon=":material/precision_manufacturing:", layout="wide")
load_env_file()  # optional local .env (git-ignored); real environment variables win


def password_gate() -> None:
    """Optional shared password for a public deployment (set APP_PASSWORD)."""
    expected = os.getenv("APP_PASSWORD", "")
    if not expected or st.session_state.get("authenticated"):
        return
    st.markdown("### Enterprise AI Integration Harness")
    pwd = st.text_input("Demo password", type="password")
    if pwd and hmac.compare_digest(pwd.encode(), expected.encode()):
        st.session_state["authenticated"] = True
        st.rerun()
    elif pwd:
        st.error("Wrong password.")
    st.stop()


password_gate()

# --------------------------------------------------------------------------------------
# Styling
# --------------------------------------------------------------------------------------
st.markdown(
    """
<style>
  /* Industrial / engineering look: flat surfaces, 2px corners, slate greys, one blue accent,
     monospace for identifiers and measured values. Fonts come from .streamlit/config.toml. */
  :root { --ink: #14181F; --ink2: #3A4350; --mute: #6B7480; --line: #C3C9D1; --line2: #DDE1E6;
          --panel: #F6F7F9; --steel: #1F2A37; --accent: #0B5CAD;
          --mono: 'IBM Plex Mono', ui-monospace, SFMono-Regular, Consolas, monospace; }
  #MainMenu, footer, [data-testid="stAppDeployButton"] { visibility: hidden; }
  .block-container { padding-top: 1rem; padding-bottom: 2rem; max-width: 1400px; }
  .hero { background: var(--steel); color: #fff; border-radius: 2px; border-left: 6px solid var(--accent);
          padding: 16px 20px 12px 20px; margin-bottom: 12px; }
  .hero h1 { color: #fff; font-size: 1.45rem; font-weight: 600; margin: 0 0 4px 0; padding: 0; letter-spacing: 0; }
  .hero p { color: #B9C2CE; margin: 0 0 10px 0; font-size: .92rem; max-width: 980px; }
  .badge { display: inline-block; border-radius: 2px; padding: 2px 8px; margin: 0 6px 6px 0;
           font-family: var(--mono); font-size: .72rem; font-weight: 500; text-transform: uppercase;
           letter-spacing: .3px; background: transparent; color: #D5DCE5; border: 1px solid #4A5666; }
  .badge.live { background: #1E7B34; color: #fff; border-color: #1E7B34; }
  .card { background: #fff; border: 1px solid var(--line); border-radius: 2px; padding: 12px 14px; height: 100%; }
  .card h4 { margin: 0 0 6px 0; font-size: .82rem; font-weight: 600; color: var(--ink); text-transform: uppercase;
             letter-spacing: .4px; }
  .card p { margin: 0; color: var(--ink2); font-size: .88rem; line-height: 1.45; }
  .card .where { margin-top: 8px; font-family: var(--mono); font-size: .74rem; color: var(--accent); }
  .kpi { background: #fff; border: 1px solid var(--line); border-top: 3px solid var(--steel); border-radius: 2px;
         padding: 10px 12px; }
  .kpi .v { font-family: var(--mono); font-size: 1.5rem; font-weight: 600; color: var(--ink); line-height: 1.2; }
  .kpi .v.sm { font-size: 1.05rem; padding: 5px 0 3px; word-break: break-word; }
  .brief ul { margin: 4px 0 0 0; padding-left: 18px; } .brief li { margin: 3px 0; line-height: 1.45; }
  .kpi .l { font-size: .72rem; color: var(--mute); text-transform: uppercase; letter-spacing: .6px; font-weight: 600; }
  .kpi .s { font-size: .78rem; color: var(--ink2); margin-top: 2px; }
  .pill { display: inline-block; border-radius: 2px; padding: 1px 7px; font-size: .72rem; font-weight: 600;
          text-transform: uppercase; letter-spacing: .3px; white-space: nowrap; border: 1px solid; }
  .pill.ok { background: #EAF4EC; color: #1E7B34; border-color: #A9D3B3; }
  .pill.warn { background: #FBF3E2; color: #8A5A0B; border-color: #E5C98C; }
  .pill.crit { background: #FBEAE8; color: #B42318; border-color: #EBB0A9; }
  .pill.neutral { background: #EEF0F3; color: var(--ink2); border-color: var(--line); }
  table.matrix { width: 100%; border-collapse: collapse; font-size: .86rem; border: 1px solid var(--line); }
  table.matrix th { background: #E3E7EC; color: var(--ink); text-align: left; padding: 7px 10px; font-size: .72rem;
                    text-transform: uppercase; letter-spacing: .5px; border-bottom: 2px solid var(--steel); }
  table.matrix td { padding: 8px 10px; border-bottom: 1px solid var(--line2); vertical-align: top; color: var(--ink); }
  table.matrix tr:nth-child(even) td { background: var(--panel); }
  .steps { display: grid; grid-template-columns: repeat(4, 1fr); gap: 0; border: 1px solid var(--line); }
  .step { background: #fff; border-right: 1px solid var(--line2); border-bottom: 1px solid var(--line2);
          border-top: 3px solid var(--accent); padding: 9px 12px; }
  .step.pending { border-top-color: var(--line); opacity: .45; }
  .step .n { font-family: var(--mono); font-size: .7rem; color: var(--mute); text-transform: uppercase; }
  .step .t { font-weight: 600; color: var(--ink); font-size: .9rem; margin: 1px 0 3px 0; }
  .step .o { font-size: .8rem; color: var(--ink2); line-height: 1.35; }
  .brief { background: var(--panel); border: 1px solid var(--line); border-left: 4px solid var(--accent);
           border-radius: 2px; padding: 12px 14px; color: var(--ink); font-size: .9rem; line-height: 1.5; }
  .brief .meta { font-family: var(--mono); font-size: .72rem; color: var(--accent); text-transform: uppercase;
                 letter-spacing: .4px; margin-bottom: 4px; }
  .hitl { background: #fff; border: 1px solid #D9B25F; border-left: 6px solid #B7791F; border-radius: 2px;
          padding: 12px 14px; }
  .hitl h4 { margin: 0 0 6px 0; color: #6E4708; font-size: .95rem; text-transform: uppercase; letter-spacing: .4px; }
  .hitl ul { margin: 0; padding-left: 18px; color: var(--ink); font-size: .88rem; }
  .stamp { border-radius: 2px; padding: 8px 12px; font-weight: 600; margin-top: 10px; font-family: var(--mono);
           font-size: .82rem; text-transform: uppercase; letter-spacing: .3px; }
  .stamp.ok { background: #EAF4EC; color: #1E7B34; border: 1px solid #A9D3B3; }
  .stamp.back { background: #EEF0F3; color: var(--ink2); border: 1px solid var(--line); }
  .arch { display: grid; grid-template-columns: 1fr 34px 1.15fr 34px 1fr; align-items: stretch; gap: 0; }
  .arch .col { display: flex; flex-direction: column; gap: 6px; }
  .arch .box { background: #fff; border: 1px solid var(--line); border-radius: 2px; padding: 8px 11px; font-size: .85rem; }
  .arch .box b { color: var(--ink); display: block; font-size: .88rem; font-weight: 600; }
  .arch .box span { color: var(--mute); font-size: .76rem; }
  .arch .box.core { background: var(--steel); border-color: var(--steel); border-left: 4px solid var(--accent); }
  .arch .box.core b { color: #fff; } .arch .box.core span { color: #B9C2CE; }
  .arch .arrow { display: flex; align-items: center; justify-content: center; color: var(--mute); font-size: 1.2rem; }
  .arch .head { font-family: var(--mono); font-size: .7rem; text-transform: uppercase; letter-spacing: .5px;
                color: var(--mute); }
  .muted { color: var(--mute); font-size: .86rem; }
  .cite { background: #E3E7EC; color: var(--ink); border: 1px solid var(--line); border-radius: 2px; padding: 0 4px;
          font-family: var(--mono); font-size: .72rem; white-space: nowrap; }
  .who { font-family: var(--mono); font-size: .74rem; color: var(--mute); text-transform: uppercase; margin: 0 0 6px 0; }
  .gov { margin: 8px 0 4px 0; } .gov .pill { margin: 0 4px 4px 0; }
  table.src { width: 100%; border-collapse: collapse; font-size: .82rem; margin-top: 6px; border: 1px solid var(--line); }
  table.src td { padding: 5px 8px; border-bottom: 1px solid var(--line2); vertical-align: top; color: var(--ink); }
  table.src td.id { font-family: var(--mono); white-space: nowrap; color: var(--ink); }
  table.src td.t { color: var(--mute); white-space: nowrap; }
  .local { background: var(--panel); border: 1px solid var(--line); border-left: 4px solid var(--steel);
           border-radius: 2px; padding: 9px 12px; margin-top: 8px; font-size: .84rem; color: var(--ink); }
  .local b { color: var(--ink); }
  .mail { background: var(--panel); border: 1px solid var(--line); border-radius: 2px; padding: 8px 12px;
          font-size: .84rem; color: var(--ink); max-height: 300px; overflow-y: auto; }
  .mail .h { color: var(--mute); font-size: .8rem; margin-bottom: 2px; }
  .mail .h b { color: var(--ink); font-family: var(--mono); font-size: .72rem; text-transform: uppercase; margin-right: 6px; }
  .mail .b { margin-top: 8px; line-height: 1.45; }
  table.cmp { width: 100%; border-collapse: collapse; font-size: .84rem; border: 1px solid var(--line); }
  table.cmp th { background: #E3E7EC; color: var(--ink); text-align: left; padding: 6px 9px; font-size: .7rem;
                 text-transform: uppercase; letter-spacing: .5px; border-bottom: 2px solid var(--steel); }
  table.cmp td { padding: 7px 9px; border-bottom: 1px solid var(--line2); vertical-align: top; color: var(--ink); }
  table.cmp td.f { font-weight: 600; color: var(--ink); white-space: nowrap; }
  table.cmp td .v { font-family: var(--mono); font-weight: 500; margin-right: 6px; }
  table.cmp td.q { color: var(--ink2); font-size: .8rem; } table.cmp td.q i { color: var(--ink2); }
  table.cmp td .n { display: block; color: var(--mute); font-size: .76rem; margin-top: 2px; }
  .verdict { border-radius: 2px; padding: 9px 12px; font-size: .86rem; border: 1px solid var(--line);
             border-left: 4px solid var(--line); background: #fff; height: 100%; }
  .verdict.bad { border-left-color: #B42318; } .verdict.good { border-left-color: #1E7B34; }
  .verdict .l { font-family: var(--mono); font-size: .7rem; text-transform: uppercase; letter-spacing: .4px; color: var(--mute); }
  .verdict .v { font-family: var(--mono); font-weight: 600; color: var(--ink); font-size: 1rem; margin: 2px 0; }
  .chips span { display: inline-block; background: #EEF0F3; color: var(--ink2); border: 1px solid var(--line);
                border-radius: 2px; padding: 0 5px; margin: 0 4px 4px 0; font-family: var(--mono); font-size: .72rem; }
  @media (max-width: 900px) { .steps { grid-template-columns: repeat(2, 1fr); } }
</style>
""",
    unsafe_allow_html=True,
)

ROLE_INFO = {
    "tendering_engineer": "Approved specs, PLM and tendering lessons. R&D IP is blocked.",
    "engineering_lead": "Signs off deviations raised by the HITL gate.",
    "procurement": "Supplier documents and supply-chain lessons.",
    "rd_lead": "R&D documents and confidential R&D lessons.",
    "admin": "Full access (platform administration).",
}
STATUS_PILL = {
    "COMPLIANT": ("ok", "✓ Compliant"),
    "DEVIATION_MITIGATION_REQUIRED": ("warn", "⚠ Mitigation required"),
    "NON_COMPLIANT": ("crit", "✕ Non-compliant"),
}
ACTION_LABEL = {"MIGRATED": "✅ Migrated", "DEDUPLICATED": "♻️ Deduplicated", "QUARANTINED": "⛔ Quarantined"}


def esc(value) -> str:
    return html.escape(str(value))


MATCH_LABEL = {"exact": "Exact match", "partial": "Closest design · adaptation needed",
               "indicative": "Indicative · no released design"}


def eco_subs(plm: dict) -> tuple[float, int, str, str]:
    """Cost and lead time to quote (after ECO when an obsolete part is replaced) and their captions."""
    cost, weeks = plm.get("post_eco_material_cost_eur", plm["estimated_material_cost_eur"]), \
        plm.get("post_eco_lead_time_weeks", plm["critical_path_lead_time_weeks"])
    ind = " · indicative" if plm.get("match", {}).get("quality") == "indicative" else ""
    if plm["obsolete_alerts"] and cost != plm["estimated_material_cost_eur"]:
        ecos = ", ".join(a["eco_reference"] for a in plm["obsolete_alerts"])
        return (cost, weeks, f"after {ecos} · €{plm['estimated_material_cost_eur']:,.0f} as released{ind}",
                f"after {ecos} · {plm['critical_path_lead_time_weeks']} wk as released{ind}")
    return cost, weeks, "from released BOM" + ind, "longest component" + ind


def kpi(label: str, value, sub: str = "") -> str:
    size = " sm" if len(str(value)) > 11 else ""
    return (f'<div class="kpi"><div class="l">{esc(label)}</div><div class="v{size}">{esc(value)}</div>'
            f'<div class="s">{esc(sub)}</div></div>')


def pill(kind: str, text: str) -> str:
    return f'<span class="pill {kind}">{esc(text)}</span>'


def bootstrap(force: bool = False) -> None:
    if force or "bootstrapped" not in st.session_state:
        st.session_state["last_migration"] = run_migration(reset=True)
        st.session_state["data_source"] = "synthetic"
        st.session_state.pop("sharepoint_sync", None)
        init_plm_db(reset=True).close()
        init_second_brain_db(reset=True).close()
        for key in ("last_run", "hitl_decision", "idempotency_run", "eval_results", "intake", "email_rfq",
                    "letter", "letter_approval", "last_run_ctx"):
            st.session_state.pop(key, None)
        st.session_state["bootstrapped"] = True


bootstrap()
if st.session_state.get("flash"):
    st.toast(st.session_state.pop("flash"))

LLM_CHOICES = {"offline": "Offline deterministic", "anthropic": "Claude (Anthropic API)",
               "openai_compatible": "OpenAI-compatible gateway"}
available_llms = [k for k, ok in EnterpriseLLMClient.available_providers().items() if ok]
sp_missing = SharePointConfig.missing_env()

# --------------------------------------------------------------------------------------
# Sidebar — presenter controls
# --------------------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### 🔐 Identity & access")
    user_role = st.selectbox("Active user role", list(ROLE_INFO), index=0,
                             help="Every tool call runs with this role. Switch roles live to show RBAC.")
    st.caption(ROLE_INFO[user_role])
    st.divider()
    st.markdown("### ⚙️ Runtime")
    llm_choice = st.radio("LLM (executive brief & assistant)", available_llms, format_func=LLM_CHOICES.get,
                          help="Offline gives identical results on every run: safe for live demos and CI.")
    llm = EnterpriseLLMClient(provider=llm_choice)
    if llm.is_live_api:
        st.caption(f"Model: `{llm.model}` · max {llm.max_calls_per_day} calls/day · falls back to offline on any error.")
    elif "anthropic" not in available_llms:
        env_path = env_file_path()
        state = "file found, but `ANTHROPIC_API_KEY` is empty" if env_path.is_file() else "file not found"
        st.caption(f"To enable Claude, put `ANTHROPIC_API_KEY=sk-ant-…` in `{env_path}` ({state}).")

    st.markdown("**Document source**")
    if sp_missing:
        st.caption("Synthetic sample. Live SharePoint needs: " + ", ".join(f"`{m}`" for m in sp_missing))
    else:
        live = st.session_state.get("data_source") == "sharepoint"
        st.caption("Live SharePoint (Microsoft Graph, read-only)" if live else "Synthetic sample · SharePoint configured")
        if st.button("⟳ Sync from SharePoint", width="stretch", type="primary" if not live else "secondary"):
            with st.spinner("Reading the SharePoint library through Microsoft Graph…"):
                try:
                    sync_report, sp_audit = sync_and_migrate()
                    st.session_state.update(last_migration=sp_audit, sharepoint_sync=sync_report, data_source="sharepoint")
                    for key in ("last_run", "hitl_decision", "idempotency_run"):
                        st.session_state.pop(key, None)
                    st.session_state["flash"] = (f"{sync_report['items']} files synced from SharePoint · "
                                                 f"{sync_report['downloaded']} downloaded.")
                except GraphError as err:
                    st.error(str(err))
            if st.session_state.get("flash"):
                st.rerun()  # redraw the sidebar and header with the live source
    if st.button("↺ Reset to synthetic demo data", width="stretch"):
        bootstrap(force=True)
        st.toast("Doc Hub, PLM and Second Brain re-seeded.")
    st.divider()
    with st.expander("🎤 6-minute demo path", expanded=False):
        st.markdown(
            "1. **Overview** — the problem and the architecture\n"
            "2. **Data migration** — silos → governed Doc Hub, re-run for idempotency\n"
            "3. **Tendering agent** — French customer e-mail: fixed rules vs Claude → analysis → HITL gate\n"
            "4. Draft the customer letter, switch role to **engineering_lead** → sign off and approve\n"
            "5. **Second brain** — graph, time travel, switch to **rd_lead**\n"
            "6. **PLM & CAD** — parametric model from RFQ ratings\n"
            "7. **Ask the hub** — same question, two roles, cited answers\n"
            "8. **Governance** — run the eval suite, live IP-leak test"
        )

# --------------------------------------------------------------------------------------
# Header
# --------------------------------------------------------------------------------------
mode_badge = (
    f'<span class="badge live">● {esc(llm.label)}</span>' if llm.is_live_api
    else '<span class="badge">● Offline deterministic mode</span>'
)
if st.session_state.get("data_source") == "sharepoint":
    mode_badge += '<span class="badge live">● Live SharePoint</span>'
st.markdown(
    f"""
<div class="hero">
  <h1>Enterprise AI Integration Harness</h1>
  <p>Governed AI for R&amp;D, Engineering and Tendering: migrate the data, ground the model in PLM truth,
  capture institutional knowledge, and keep humans and IP protection in the loop.</p>
  {mode_badge}<span class="badge">Role: {esc(user_role)}</span><span class="badge">MCP tool layer</span>
  <span class="badge">RBAC &amp; IP guardrails</span><span class="badge">CI regression evals</span>
</div>
""",
    unsafe_allow_html=True,
)

tabs = st.tabs(["Overview", "1 · Data migration", "2 · Tendering agent", "3 · PLM & CAD",
                "4 · Second brain", "5 · Ask the hub", "6 · Governance & evals"])

# --------------------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------------------
with tabs[0]:
    audit = st.session_state.get("last_migration") or json.loads(MIGRATION_AUDIT_PATH.read_text(encoding="utf-8"))
    parts = list_all_parts()
    graph_all = build_knowledge_graph("admin", include_expired=True)
    c1, c2, c3, c4 = st.columns(4)
    c1.markdown(kpi("Documents migrated", audit["summary"]["migrated"],
                    f"of {audit['summary']['scanned']} legacy files scanned"), unsafe_allow_html=True)
    c2.markdown(kpi("PLM parts governed", len(parts),
                    f"{sum(p['lifecycle_status'] == 'OBSOLETE' for p in parts)} obsolete, linked to ECOs"), unsafe_allow_html=True)
    c3.markdown(kpi("Second-brain lessons", graph_all["stats"]["visible_memories"] + graph_all["stats"]["expired_shown"],
                    "time-bound and access-controlled"), unsafe_allow_html=True)
    c4.markdown(kpi("Automated eval checks", 10, "run in CI on every push"), unsafe_allow_html=True)

    st.markdown("#### Architecture")
    st.markdown(
        """
<div class="arch">
  <div class="col"><div class="head">Decentralized sources</div>
    <div class="box"><b>SharePoint · Box</b><span>Drafts, duplicates, lock files, mixed ACLs</span></div>
    <div class="box"><b>PLM system of record</b><span>BOMs, part lifecycle, ECOs</span></div>
    <div class="box"><b>Tribal knowledge</b><span>Lessons learned, supplier risks, trade-offs</span></div>
    <div class="box"><b>Customer e-mails</b><span>Free-text requests in French or English</span></div>
  </div>
  <div class="arrow">➜</div>
  <div class="col"><div class="head">Governed integration layer</div>
    <div class="box"><b>Migration ETL → Doc Hub</b><span>Quality gates · SHA-256 dedup · ACL inheritance · idempotent</span></div>
    <div class="box"><b>Second brain</b><span>Temporal knowledge graph with RBAC</span></div>
    <div class="box core"><b>MCP tool layer + AI harness</b><span>Typed tools · RBAC on every call · IP scanner · HITL gate · audit log</span></div>
  </div>
  <div class="arrow">➜</div>
  <div class="col"><div class="head">Outcomes</div>
    <div class="box"><b>Compliance matrix</b><span>RFQ vs PLM ground truth, with mitigations</span></div>
    <div class="box"><b>Executive brief &amp; assistant</b><span>Claude answers with citations, within role rights</span></div>
    <div class="box"><b>Customer letter</b><span>Drafted by Claude, approved by engineering</span></div>
    <div class="box"><b>Parametric CAD</b><span>OpenSCAD 3D model + 2D elevation from RFQ ratings</span></div>
  </div>
</div>
""",
        unsafe_allow_html=True,
    )

    st.markdown("#### What the demo proves")
    cards = [
        ("Data migration that makes AI scalable", "Silos are cleaned before any model sees them: drafts and corrupted files quarantined, duplicates removed, access rights carried over.", "Tab 1"),
        ("From customer e-mail to PLM truth", "Claude reads free-text requests (FR/EN) and quotes its evidence, checked in code; requirements are matched to released BOMs, obsolete parts flagged with their ECO.", "Tab 2 · Tab 3"),
        ("Institutional memory, governed", "Lessons learned live in a temporal knowledge graph: expired rules drop out, restricted R&D insight stays invisible to other roles.", "Tab 4"),
        ("An AI assistant that respects access rights", "Claude answers only from what the active role may read and cites every statement; R&D secrets never leave for the model. The same tools are exposed over MCP.", "Tab 5 · src/mcp_server"),
        ("Humans and IP stay in control", "Deviations need engineering sign-off; customer letters never carry internal costs or references and are approved before export; every call is audited.", "Tab 2 · Tab 6"),
        ("Quality you can regress-test", "A golden dataset and security evals run on every commit, so prompt or model changes cannot silently break behaviour.", "Tab 6"),
    ]
    for row in (cards[:3], cards[3:]):
        cols = st.columns(3)
        for col, (title, body, where) in zip(cols, row):
            col.markdown(f'<div class="card"><h4>{esc(title)}</h4><p>{esc(body)}</p><div class="where">{esc(where)}</div></div>',
                         unsafe_allow_html=True)
        st.write("")

# --------------------------------------------------------------------------------------
# 1 · Data migration
# --------------------------------------------------------------------------------------
with tabs[1]:
    audit = st.session_state.get("last_migration") or json.loads(MIGRATION_AUDIT_PATH.read_text(encoding="utf-8"))
    s = audit["summary"]
    live_sync = st.session_state.get("sharepoint_sync") if st.session_state.get("data_source") == "sharepoint" else None
    n_sources = len({ev["source_system"] for ev in audit["events"]})
    if live_sync:
        st.markdown(f"#### SharePoint → governed Doc Hub · {esc(live_sync['site']['name'])} / {esc(live_sync['library']['name'])}")
        st.markdown('<p class="muted">Read live through Microsoft Graph (app-only, read-only). Each top-level folder is mapped '
                    'to a Doc Hub source that decides who may read it; unmapped folders stay admin-only. '
                    'PLM and second-brain data remain synthetic.</p>', unsafe_allow_html=True)
        g1, g2, g3, g4 = st.columns(4)
        g1.markdown(kpi("Files in library", live_sync["items"], f"{len(live_sync['skipped'])} skipped (size limit)"), unsafe_allow_html=True)
        g2.markdown(kpi("Downloaded", live_sync["downloaded"], f"{live_sync['unchanged']} unchanged since last sync"), unsafe_allow_html=True)
        g3.markdown(kpi("Graph calls", live_sync["graph_requests"], f"{live_sync['throttled_retries']} throttling retries"), unsafe_allow_html=True)
        g4.markdown(kpi("Anonymous links", live_sync["anonymous_links"], "files shared with anyone (flagged)"), unsafe_allow_html=True)
        st.write("")
    else:
        st.markdown("#### Legacy silos → governed Doc Hub")
        st.markdown('<p class="muted">Synthetic SharePoint and Box exports: every file passes a quality gate, is fingerprinted (SHA-256), '
                    'tagged with standardized metadata and inherits the access rights of its source.</p>', unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns(4)
    c1.markdown(kpi("Files scanned", s["scanned"], f"{n_sources} source folder(s)"), unsafe_allow_html=True)
    c2.markdown(kpi("Migrated", s["migrated"], "approved, searchable, ACL-tagged"), unsafe_allow_html=True)
    c3.markdown(kpi("Deduplicated", s["deduplicated"], "same content across silos"), unsafe_allow_html=True)
    c4.markdown(kpi("Quarantined", s["quarantined"], "drafts, lock files, corrupted"), unsafe_allow_html=True)

    events = pd.DataFrame([
        {
            "Source": ev["source_system"],
            "File": ev["file"].split("/", 1)[-1],
            "Outcome": ACTION_LABEL.get(ev["action"], ev["action"]),
            **({"Open": ev.get("origin_url"), "Warning": ev.get("warning", "")} if live_sync else {}),
            "Detail": ev.get("reason") or (f"duplicate of {ev.get('matched_doc_id')}" if ev["action"] == "DEDUPLICATED"
                                           else ev.get("canonical_name", "")),
            "Access (inherited)": ", ".join(ev.get("allowed_roles", [])),
        }
        for ev in audit["events"]
    ])
    f1, f2 = st.columns([1, 1])
    src_filter = f1.multiselect("Source", sorted(events["Source"].unique()), default=sorted(events["Source"].unique()))
    out_filter = f2.multiselect("Outcome", list(ACTION_LABEL.values()), default=list(ACTION_LABEL.values()))
    st.dataframe(events[events["Source"].isin(src_filter) & events["Outcome"].isin(out_filter)],
                 hide_index=True, width="stretch",
                 column_config={"Open": st.column_config.LinkColumn("SharePoint", display_text="open ↗")})

    st.markdown("#### Idempotency proof")
    cA, cB = st.columns([1, 2])
    if cA.button("▶ Re-run the migration", type="primary"):
        st.session_state["idempotency_run"] = (run_migration(legacy_dir=SHAREPOINT_EXPORT_DIR, reset=False) if live_sync
                                               else run_migration(reset=False))
    if "idempotency_run" in st.session_state:
        r = st.session_state["idempotency_run"]["summary"]
        cB.success(f"Second run: **{r['migrated']} new documents**, {r['deduplicated']} recognized as already migrated, "
                   f"{r['quarantined']} still quarantined. Re-running never creates duplicates.")
    else:
        cB.markdown('<p class="muted">Run it again: nothing new is created, every valid file is recognized by its fingerprint.</p>',
                    unsafe_allow_html=True)

# --------------------------------------------------------------------------------------
# 2 · Tendering agent
# --------------------------------------------------------------------------------------
RULES_PILL = {"found": ("ok", "read"), "default": ("crit", "default used silently"),
              "not_detected": ("neutral", "not detected"), "not_supported": ("neutral", "not read")}
LLM_PILL = {"ok": ("ok", "✓ verified"), "check": ("warn", "⚠ confirm"), "rejected": ("crit", "✕ rejected"),
            "missing": ("neutral", "not in e-mail")}


def render_email_intake() -> str | None:
    """Unstructured customer e-mail → rules vs Claude → validated RFQ. Returns the RFQ text to analyse."""
    mails = sorted(RFQ_INBOX_DIR.glob("*.eml"))
    if not mails:
        st.info(f"No .eml file in {RFQ_INBOX_DIR}.")
        return None
    c1, c2 = st.columns([3, 1])
    path = c1.selectbox("Customer e-mail", mails, format_func=lambda p: load_email(p)["subject"], key="mail_file")
    mail = load_email(path)
    c2.write("")
    c2.write("")
    extract = c2.button("🔎 Extract requirements", type="primary", width="stretch")
    st.markdown(f'<div class="mail"><div class="h"><b>From</b> {esc(mail["sender"])} · {esc(mail["date"])}</div>'
                f'<div class="h"><b>Subject</b> {esc(mail["subject"])}</div></div>',
                unsafe_allow_html=True)
    body = st.text_area("E-mail body (editable for what-if scenarios)", mail["body"], height=260,
                        key=f"mail_body_{path.name}")
    body = body.strip()
    mail = {**mail, "body": body,
            "text": f"From: {mail['sender']}\nSubject: {mail['subject']}\n\n{body}\n"[:8000]}
    if extract:
        with st.spinner(f"Reading the e-mail · {llm.label}…"):
            st.session_state["intake"] = {"file": path.name, "body": body, "llm": llm.label,
                                          "result": intake_email(mail, llm, user_role)}
    intake = st.session_state.get("intake")
    if not intake or intake["file"] != path.name:
        st.caption("The fixed rules and Claude read the same e-mail; every value Claude returns must quote the e-mail.")
        return None
    if intake.get("body") != body:
        st.caption("The e-mail was edited since the last extraction: click **Extract requirements** again.")
        return None

    res_i = intake["result"]
    rules, model = res_i["rules"], res_i["llm"]
    st.write("")
    st.markdown("##### Same e-mail, two readers")
    if not model["fields"]:
        why = {"offline": "Offline mode: Claude's column stays empty (nothing is simulated). Choose Claude in the sidebar and extract again."}
        st.info(why.get(model["mode"], f"No usable answer from the model: {model['reason']}. The rules result is shown alone."))
    rows = ""
    for spec in FIELDS:
        r = rules["fields"][spec.name]
        rp = pill(*RULES_PILL[r["status"]])
        rules_cell = f'<span class="v">{esc(r["display"])}</span>{rp}' + (f'<span class="n">{esc(r["note"])}</span>' if r["note"] else "")
        if model["fields"]:
            m = model["fields"][spec.name]
            kind, label = LLM_PILL[m["status"]]
            if m["status"] == "missing" and spec.required:
                kind, label = "crit", "missing: ask the customer"
            llm_cell = f'<span class="v">{esc(m["display"])}</span>{pill(kind, label)}'
            quote = (f'<i>“{esc(m["quote"])}”</i>' if m["quote"] else "") + (f'<span class="n">{esc(m["note"])}</span>' if m["note"] else "")
        else:
            llm_cell, quote = '<span class="muted">—</span>', ""
        rows += f'<tr><td class="f">{esc(spec.label)}</td><td>{rules_cell}</td><td>{llm_cell}</td><td class="q">{quote}</td></tr>'
    st.markdown('<table class="cmp"><tr><th>Field</th><th>Fixed rules (current parser)</th>'
                f'<th>Claude + validation in code</th><th>Evidence quoted from the e-mail</th></tr>{rows}</table>',
                unsafe_allow_html=True)

    st.write("")
    v1, v2 = st.columns(2)
    wrong = model["bom"] and rules["bom"] != model["bom"]
    n_default = len(rules["defaulted"])
    mismatches = []
    if model["fields"]:
        for spec in FIELDS:
            m, r = model["fields"][spec.name], rules["fields"][spec.name]
            if spec.name in {"customer", "rfq_ref"} or m["status"] != "ok":
                continue
            if str(m["value"]).casefold() != str(r["value"]).casefold() and m["value"] != r["value"]:
                mismatches.append(spec.label.lower())
    detail = f"{n_default} field(s) silently replaced by defaults"
    if wrong:
        detail += " · wrong product"
    elif mismatches:
        detail += " · wrong " + ", ".join(mismatches)
    if rules.get("bom_quality") and rules["bom_quality"] != "exact":
        detail += f" · {MATCH_LABEL[rules['bom_quality']].lower()}"
    v1.markdown(f'<div class="verdict{" bad" if wrong or n_default else ""}"><div class="l">The rules would analyse</div>'
                f'<div class="v">{esc(rules["bom"])}</div>{esc(rules["bom_name"])}<br>{esc(detail)}</div>',
                unsafe_allow_html=True)
    if model["fields"] and model["blocking"]:
        v2.markdown(f'<div class="verdict bad"><div class="l">Claude</div><div class="v">Analysis not started</div>'
                    f'Missing: {esc(", ".join(model["blocking"]))}. Nothing is guessed: the gap goes back to the customer.</div>',
                    unsafe_allow_html=True)
    elif model["fields"]:
        checks = sum(f["status"] == "check" for f in model["fields"].values())
        v2.markdown(f'<div class="verdict good"><div class="l">Claude, after validation</div><div class="v">{esc(model["bom"])}</div>'
                    f'{esc(model["bom_name"])}<br>{esc(MATCH_LABEL.get(model.get("bom_quality") or "exact"))} · '
                    f'{sum(f["status"] == "ok" for f in model["fields"].values())} field(s) verified'
                    f'{f" · {checks} to confirm" if checks else ""} · {model["tokens"]:,} tokens</div>', unsafe_allow_html=True)
    if model["open_questions"]:
        st.write("")
        st.markdown("**Questions for the customer** (they go into the clarification letter)")
        st.markdown("\n".join(f"- {q}" for q in model["open_questions"]))
    if model["prompt_sent"]:
        with st.expander("What was sent to the model, and its raw answer"):
            st.code(model["prompt_sent"], language="text")
            st.code(model["raw"] or "", language="json")

    canonical = res_i["canonical_rfq"]
    use = st.button("➜ Analyse with the validated extraction", disabled=not canonical, width="stretch",
                    help=None if canonical else "Needs Claude's extraction with every required field verified.")
    if use and canonical:
        st.session_state["email_rfq"] = {
            "file": path.name, "text": canonical, "rfq_ref": parse_rfq_requirements(canonical)["rfq_ref"],
            "language": model["language"], "open_questions": model["open_questions"],
            "reply_subject": mail["subject"], "reply_to": mail["sender_address"],
        }
    ctx = st.session_state.get("email_rfq")
    return ctx["text"] if ctx and ctx["file"] == path.name else None


with tabs[2]:
    st.markdown("#### Governed RFQ analysis")
    source = st.radio("Request source", ["Structured RFQ file", "Customer e-mail (unstructured)"], horizontal=True,
                      key="rfq_source", label_visibility="collapsed")
    from_email = source.startswith("Customer")
    if from_email:
        rfq_text = render_email_intake()
        st.write("")
    left, right = st.columns([1.1, 1])
    with left:
        if not from_email:
            rfq_files = sorted(RFQ_DIR.glob("*.txt"))
            default_idx = next((i for i, p in enumerate(rfq_files) if "NordGrid" in p.name), 0)
            selected_rfq = st.selectbox("Incoming customer RFQ", rfq_files, index=default_idx, format_func=lambda p: p.name)
            with st.expander("RFQ text (editable for what-if scenarios)"):
                rfq_text = st.text_area("RFQ content", selected_rfq.read_text(encoding="utf-8"), height=230,
                                        label_visibility="collapsed", key=f"rfq_{selected_rfq.name}")
        elif rfq_text:
            st.markdown('<div class="card"><h4>Analysis input</h4><p>Validated values rewritten in the RFQ template: '
                        'the existing harness runs unchanged.</p></div>', unsafe_allow_html=True)
            with st.expander("Normalised RFQ"):
                st.code(rfq_text, language="text")
        else:
            st.markdown('<div class="card"><h4>Analysis input</h4><p>Extract the e-mail, then use the validated extraction.</p></div>',
                        unsafe_allow_html=True)
    with right:
        if rfq_text:
            req = parse_rfq_requirements(rfq_text)
            st.markdown(
                f'<div class="card"><h4>Extracted requirements</h4><p>'
                f'<b>{esc(req["customer"])}</b> · {esc(req["rfq_ref"])}<br>'
                f'{esc(req["voltage_kv"])} · {req["power_mva"]:g} MVA · {esc(req["cooling"])} · {esc(req["standard"])}<br>'
                f'Noise ≤ {req["max_noise_db"]:g} dB(A) · Oil-free RIP bushings: {"required" if req["requires_oil_free_rip_bushing"] else "not specified"}'
                f'</p></div>', unsafe_allow_html=True)
        animate = st.toggle("Replay execution step by step", value=True)
        run = st.button(f"🚀 Run the AI integration harness as {user_role}", type="primary", width="stretch",
                        disabled=not rfq_text)

    if run and rfq_text:
        with st.spinner(f"Running the harness · brief by {llm.label}…"):
            st.session_state["last_run"] = run_tendering_harness(rfq_text=rfq_text, user_role=user_role,
                                                                 generate_cad=True, llm_provider=llm_choice)
        ctx = st.session_state.get("email_rfq") if from_email else None
        st.session_state["last_run_ctx"] = ctx or {"language": detect_language(rfq_text), "open_questions": [],
                                                    "reply_subject": None, "reply_to": None}
        for key in ("hitl_decision", "letter", "letter_approval"):
            st.session_state.pop(key, None)
        st.session_state["animate_once"] = animate

    res = st.session_state.get("last_run")
    if res:
        req_r, plm, sb, docs = res["extracted_requirements"], res["plm_check"], res["second_brain"], res["doc_hub_results"]
        devs = [r for r in res["compliance_matrix"] if r["status"] != "COMPLIANT"]
        dims = res["cad_package"]["dimensions"] if res.get("cad_package") else None
        steps = [
            ("Extract requirements", f"{req_r['rfq_ref']} · {req_r['voltage_kv']} · {req_r['power_mva']:g} MVA · ≤ {req_r['max_noise_db']:g} dB(A)"),
            ("Doc Hub search (RBAC)", f"{docs['authorized_count']} authorized documents · {docs['rbac_blocked_matches']} blocked by access rights"),
            ("PLM ground truth", f"{plm['bom']['bom_id']} · {plm.get('match', {}).get('quality', 'exact')} match · "
                                 f"{len(plm['obsolete_alerts'])} obsolete part(s) detected"),
            ("Second brain recall", f"{len(sb['active_memories'])} lessons applied · {sb['expired_memories_filtered']} expired filtered · {sb['rbac_blocked_memories']} restricted"),
            ("Compliance matrix", f"{len(res['compliance_matrix'])} checks · {len(devs)} deviation(s) with mitigation"),
            ("Human-in-the-loop gate", f"Sign-off required: {res['hitl_gate']['approver_role']}" if res["hitl_gate"]["hitl_required"] else "Fast-track eligible: no blocking deviation"),
            ("Parametric CAD", f"OpenSCAD + SVG · {dims['tank_length_mm']} × {dims['tank_width_mm']} × {dims['tank_height_mm']} mm" if dims else "Skipped"),
            ("IP guardrail & audit", f"Passed · no restricted pattern in output · {res['observability']['latency_ms']} ms"),
        ]

        def steps_html(done: int) -> str:
            cells = "".join(
                f'<div class="step{"" if i < done else " pending"}"><div class="n">Step {i + 1} {"✓" if i < done else ""}</div>'
                f'<div class="t">{esc(t)}</div><div class="o">{esc(o) if i < done else "…"}</div></div>'
                for i, (t, o) in enumerate(steps)
            )
            return f'<div class="steps">{cells}</div>'

        st.markdown("#### Execution trace")
        holder = st.empty()
        if st.session_state.pop("animate_once", False):
            for k in range(len(steps) + 1):
                holder.markdown(steps_html(k), unsafe_allow_html=True)
                time.sleep(0.32)
        holder.markdown(steps_html(len(steps)), unsafe_allow_html=True)

        st.write("")
        brief = res["executive_brief"]
        items = brief.get("highlights") or [brief["summary"]]
        obs = res["observability"]
        meta = f'Executive brief · {esc(obs["llm_mode"])}'
        if obs.get("tokens_used"):
            meta += f' · {obs["tokens_used"]:,} tokens'
        st.markdown(f'<div class="brief"><div class="meta">{meta}</div>'
                    '<ul>' + "".join(f"<li>{esc(i)}</li>" for i in items) + '</ul></div>', unsafe_allow_html=True)
        if obs.get("grounding_warnings"):
            st.warning("Grounding check: the model cited references that are not in the verified context — "
                       + ", ".join(obs["grounding_warnings"]) + ". Review before sending.")
        st.write("")
        k1, k2, k3, k4 = st.columns(4)
        cost, weeks, cost_sub, weeks_sub = eco_subs(plm)
        k1.markdown(kpi("Matched PLM baseline", plm["bom"]["bom_id"],
                        MATCH_LABEL[plm.get("match", {}).get("quality", "exact")]), unsafe_allow_html=True)
        k2.markdown(kpi("Est. material cost", f"€{cost:,.0f}", cost_sub), unsafe_allow_html=True)
        k3.markdown(kpi("Critical-path lead time", f"{weeks} wk", weeks_sub), unsafe_allow_html=True)
        k4.markdown(kpi("Blocked by RBAC", docs["rbac_blocked_matches"] + sb["rbac_blocked_memories"], "documents + lessons"), unsafe_allow_html=True)

        st.markdown("#### Compliance matrix")
        rows = "".join(
            f"<tr><td><b>{esc(r['requirement'])}</b></td><td>{esc(r['customer_target'])}</td><td>{esc(r['plm_baseline'])}</td>"
            f"<td>{pill(*STATUS_PILL.get(r['status'], ('neutral', r['status'])))}</td><td>{esc(r['notes'])}</td></tr>"
            for r in res["compliance_matrix"]
        )
        st.markdown(f'<table class="matrix"><tr><th>Requirement</th><th>Customer target</th><th>PLM baseline</th>'
                    f'<th>Status</th><th>Notes</th></tr>{rows}</table>', unsafe_allow_html=True)

        st.markdown("#### Human-in-the-loop")
        gate = res["hitl_gate"]
        if gate["hitl_required"]:
            reasons = "".join(f"<li>{esc(r)}</li>" for r in gate["reasons"])
            st.markdown(f'<div class="hitl"><h4>⚠ Engineering sign-off required ({esc(gate["approver_role"])})</h4>'
                        f'<ul>{reasons}</ul></div>', unsafe_allow_html=True)
            can_sign = user_role in {"engineering_lead", "admin"}
            b1, b2, b3 = st.columns([1, 1, 2])
            approve = b1.button("✅ Approve mitigations", disabled=not can_sign, width="stretch")
            reject = b2.button("↩ Return to tendering", disabled=not can_sign, width="stretch")
            if not can_sign:
                b3.caption("Only an engineering_lead can sign off. Switch the role in the sidebar to continue.")
            if approve or reject:
                decision = "APPROVED" if approve else "RETURNED"
                append_audit_event({"event": "hitl_decision", "rfq_ref": req_r["rfq_ref"], "decision": decision,
                                    "approver_role": user_role})
                st.session_state["hitl_decision"] = (decision, user_role, time.strftime("%H:%M:%S"))
            if "hitl_decision" in st.session_state:
                d, who, at = st.session_state["hitl_decision"]
                if d == "APPROVED":
                    st.markdown(f'<div class="stamp ok">✅ Mitigations approved by {esc(who)} at {at} — logged to the audit trail.</div>', unsafe_allow_html=True)
                else:
                    st.markdown(f'<div class="stamp back">↩ Returned to tendering by {esc(who)} at {at} — logged to the audit trail.</div>', unsafe_allow_html=True)
        else:
            st.markdown('<div class="stamp ok">✓ No blocking deviation: the bid can be fast-tracked on the validated baseline.</div>',
                        unsafe_allow_html=True)

        st.markdown("#### Customer clarification letter")
        run_ctx = st.session_state.get("last_run_ctx") or {"language": "en", "open_questions": [],
                                                            "reply_subject": None, "reply_to": None}
        n_points = len(devs) + len(run_ctx["open_questions"])
        lang_name = {"fr": "French", "en": "English"}[run_ctx["language"]]
        lc1, lc2 = st.columns([3, 1])
        lc1.markdown(f'<p class="muted">{n_points} point(s) to clarify · customer language: {lang_name}. The model only receives '
                     'customer-safe facts built in code: internal costs, part numbers, ECOs and lessons never reach it. '
                     'Approval: engineering_lead.</p>', unsafe_allow_html=True)
        if lc2.button("✉ Draft the letter", width="stretch", disabled=n_points == 0):
            with st.spinner(f"Drafting · {llm.label}…"):
                letter = draft_letter(res, run_ctx["language"], llm, run_ctx["open_questions"], run_ctx["reply_subject"])
            st.session_state.update(letter=letter, letter_subject=letter["subject"], letter_body=letter["body"])
            st.session_state.pop("letter_approval", None)
        letter = st.session_state.get("letter")
        if letter:
            mode_txt = letter["mode"] + (f" · fallback: {letter['reason']}" if letter["reason"] and letter["reason"] != "offline mode" else "")
            meta = [pill("neutral", mode_txt), pill("neutral", lang_name),
                    pill("ok", f"{len(letter['withheld'])} internal items withheld")]
            if letter["tokens"]:
                meta.append(pill("neutral", f"{letter['tokens']:,} tokens"))
            st.markdown('<div class="gov">' + "".join(meta) + "</div>", unsafe_allow_html=True)
            ed, side = st.columns([2, 1])
            with ed:
                subject = st.text_input("Subject", key="letter_subject")
                body = st.text_area("Letter (editable before approval)", key="letter_body", height=380)
            findings = scan_customer_outbound(subject + "\n" + body)
            digest = hashlib.sha256((subject + "\n\n" + body).encode("utf-8")).hexdigest()
            with side:
                st.markdown("**Outbound check** (re-run on every edit)")
                if findings:
                    st.error("Blocked: " + "; ".join(f"{f['label']} “{f['match']}”" for f in findings))
                else:
                    st.success("No price, internal reference or R&D content.")
                for w in letter["warnings"]:
                    st.warning(w)
                st.markdown("**Kept internal**")
                st.markdown('<div class="chips">' + "".join(f"<span>{esc(i)}</span>" for i in letter["withheld"]) + "</div>",
                            unsafe_allow_html=True)
                can_approve = user_role in APPROVER_ROLES
                if st.button("✅ Approve for sending", type="primary", width="stretch",
                             disabled=not can_approve or bool(findings)):
                    rec = approve_letter(subject, body, req_r["rfq_ref"], user_role, run_ctx["reply_to"])
                    st.session_state["letter_approval"] = {**rec, "at": time.strftime("%H:%M:%S")}
                if not can_approve:
                    st.caption("Only an engineering_lead can approve. Switch the role in the sidebar.")
                appr = st.session_state.get("letter_approval")
                if appr and appr["sha256"] == digest:
                    st.markdown(f'<div class="stamp ok">✅ Approved by {esc(appr["approver_role"])} at {appr["at"]} · '
                                f'SHA-256 {appr["sha256"][:12]}… logged</div>', unsafe_allow_html=True)
                    st.download_button("⬇ Download .eml (opens as a draft)", appr["eml"], width="stretch",
                                       file_name=f"{req_r['rfq_ref']}_clarification.eml", mime="message/rfc822")
                elif appr:
                    st.caption("The text changed after approval: approve again.")
            with st.expander("What was sent to the model"):
                st.code(letter["prompt_sent"] or "Nothing: offline template built from the same facts.\n\n"
                        + json.dumps(letter["facts"], ensure_ascii=False, indent=1), language="json")

        st.markdown("#### Authorized Doc Hub references")
        st.dataframe(pd.DataFrame(docs["documents"])[["doc_id", "doc_ref", "source_system", "voltage_kv", "power_mva",
                                                      "standard", "relevance_score"]] if docs["documents"] else pd.DataFrame(),
                     hide_index=True, width="stretch")
        with st.expander("Raw harness payload (JSON)"):
            st.json({k: v for k, v in res.items() if k != "cad_package"}, expanded=False)
    else:
        st.info("Extract the e-mail, use the validated extraction, then run the harness." if from_email else
                "Pick an RFQ and run the harness. Try **RFQ_NordGrid_400kV** as tendering_engineer, or switch to "
                "**Customer e-mail** to start from a free-text request.")

# --------------------------------------------------------------------------------------
# 3 · PLM & CAD
# --------------------------------------------------------------------------------------
with tabs[3]:
    st.markdown("#### PLM system of record")
    view = st.radio("View", ["Matched BOM", "Full catalog"], horizontal=True, label_visibility="collapsed")
    res = st.session_state.get("last_run")
    if view == "Matched BOM" and res:
        plm = res["plm_check"]
        match = plm.get("match", {"quality": "exact", "differences": []})
        st.caption(f"{plm['bom']['bom_id']} — {plm['bom']['product_name']} · {plm['bom']['voltage_kv']}, "
                   f"{plm['bom']['power_mva']:g} MVA, {plm['bom']['standard']} · {MATCH_LABEL[match['quality']]}")
        if match["quality"] == "partial":
            st.warning("Closest released design, not an exact match: " + "; ".join(match["differences"])
                       + ". Engineering adaptation required.")
        elif match["quality"] == "indicative":
            st.error("No released design for this rating: " + "; ".join(match["differences"])
                     + ". Figures are indicative only; a design study is required.")
        bom_df = pd.DataFrame([
            {"Part": c["part_id"], "Name": c["name"], "Qty": c["quantity"],
             "Lifecycle": ("🔴 OBSOLETE" if c["lifecycle_status"] == "OBSOLETE" else "🟢 " + c["lifecycle_status"]),
             "Lead time (wk)": c["lead_time_weeks"], "Unit cost (€)": f"{c['unit_cost_eur']:,.0f}"}
            for c in plm["components"]
        ])
        st.dataframe(bom_df, hide_index=True, width="stretch")
        for a in plm["obsolete_alerts"]:
            st.error(f"**{a['obsolete_part_id']}** is obsolete → **{a['eco_reference']}** replaces it with "
                     f"**{a['replacement_part_id']}** ({a['replacement_part_name']}): +€{a['cost_delta_eur']:,.0f}, "
                     f"{a['lead_time_saving_weeks']} weeks shorter lead time.")
        t1, t2 = st.columns(2)
        t1.markdown(kpi("Material cost: as released → after ECO",
                        f"€{plm['estimated_material_cost_eur']:,.0f} → €{plm['post_eco_material_cost_eur']:,.0f}",
                        "sum of quantity × unit cost"), unsafe_allow_html=True)
        t2.markdown(kpi("Critical-path lead time: as released → after ECO",
                        f"{plm['critical_path_lead_time_weeks']} → {plm['post_eco_lead_time_weeks']} wk",
                        "longest component lead time"), unsafe_allow_html=True)
    else:
        if view == "Matched BOM":
            st.caption("Run the tendering agent to see the matched BOM. Showing the full catalog.")
        cat = pd.DataFrame(list_all_parts())
        cat["lifecycle_status"] = cat["lifecycle_status"].map(lambda v: "🔴 OBSOLETE" if v == "OBSOLETE" else "🟢 " + v)
        st.dataframe(cat[["part_id", "name", "category", "revision", "lifecycle_status", "lead_time_weeks",
                          "unit_cost_eur", "replacement_part_id", "eco_reference"]], hide_index=True, width="stretch")

    st.markdown("#### Parametric CAD automation")
    cad_view, cad_side = st.columns([1.5, 1])
    with cad_side:
        src_mode = st.radio("Source", ["From last RFQ run", "Parametric playground"], horizontal=True,
                            label_visibility="collapsed")
        cad = None
        if src_mode == "From last RFQ run" and res and res.get("cad_package"):
            cad = res["cad_package"]
        else:
            if src_mode == "From last RFQ run":
                st.caption("No RFQ run yet: use the playground.")
            kv = st.select_slider("Rated voltage (kV)", [33, 66, 115, 132, 225, 400, 500], value=400)
            mva = st.slider("Rated power (MVA)", 10, 500, 250, step=10)
            shield = st.toggle("Acoustic cladding", value=True)
            cad = generate_parametric_cad_package(rfq_ref="PLAYGROUND", voltage_kv=float(kv), power_mva=float(mva),
                                                  include_acoustic_shield=shield)
        d = cad["dimensions"]
        m1, m2 = st.columns(2)
        m1.markdown(kpi("Tank envelope", f"{d['tank_length_mm'] / 1000:.1f} × {d['tank_width_mm'] / 1000:.1f} m",
                        f"height {d['tank_height_mm'] / 1000:.1f} m"), unsafe_allow_html=True)
        m2.markdown(kpi("Overall height", f"{d['total_height_mm'] / 1000:.1f} m", f"HV bushings {d['bushing_height_mm'] / 1000:.1f} m"),
                    unsafe_allow_html=True)
        st.markdown(kpi("Transport weight", f"{d['estimated_transport_weight_tons']} t", f"{d['radiator_banks']} radiator banks"),
                    unsafe_allow_html=True)
        st.write("")
        st.download_button("⬇ OpenSCAD 3D model (.scad)", Path(cad["scad_path"]).read_text(encoding="utf-8"),
                            file_name=Path(cad["scad_path"]).name, mime="text/plain", width="stretch")
        st.download_button("⬇ 2D elevation (.svg)", Path(cad["svg_path"]).read_text(encoding="utf-8"),
                            file_name=Path(cad["svg_path"]).name, mime="image/svg+xml", width="stretch")
    with cad_view:
        st.image(Path(cad["svg_path"]).read_text(encoding="utf-8"), width="stretch")
        with st.expander("Generated OpenSCAD code"):
            st.code(Path(cad["scad_path"]).read_text(encoding="utf-8"), language="c")

# --------------------------------------------------------------------------------------
# 4 · Second brain
# --------------------------------------------------------------------------------------
with tabs[4]:
    st.markdown("#### Enterprise second brain — temporal knowledge graph")
    st.markdown('<p class="muted">PLM says <i>what</i> was built; the second brain records <i>why</i>. Each lesson is linked '
                'to the parts, BOMs and standards it concerns, carries a validity window and an access list.</p>',
                unsafe_allow_html=True)
    months = [f"{y}-{m:02d}-01" for y in range(2022, 2027) for m in range(1, 13)]
    today = date.today().isoformat()
    options = sorted(set(months + [today]))
    g1, g2, g3 = st.columns([2.2, 1, 1])
    as_of = g1.select_slider("Knowledge as of", options=options, value=today,
                             help="Time travel: lessons appear when they become valid and expire when superseded.")
    show_expired = g2.toggle("Audit view: show expired", value=True)
    highlight_run = g3.toggle("Highlight last RFQ", value=True)
    res = st.session_state.get("last_run")
    applied = [m["memory_id"] for m in res["second_brain"]["active_memories"]] if (res and highlight_run) else []
    graph = build_knowledge_graph(user_role, as_of_date=as_of, include_expired=show_expired, highlight_memory_ids=applied)
    graph_html = render_graph_html(graph, height=600)
    if hasattr(st, "iframe"):  # Streamlit >= 1.52; components.v1.html is deprecated
        st.iframe(graph_html, height=612)
    else:
        components.html(graph_html, height=612)

    stt = graph["stats"]
    if stt["rbac_blocked"]:
        st.caption(f"🔒 {stt['rbac_blocked']} lesson(s) hidden for **{user_role}** — nothing about them (titles, links, entities) "
                   "reaches the graph. Switch role in the sidebar to compare: **rd_lead** sees the R&D IP, "
                   "**engineering_lead** the commercial lesson on the 132 kV BOM.")
    st.markdown("##### Lessons visible to this role")
    for n in [n for n in graph["nodes"] if n["type"] == "memory"]:
        a = n["attrs"]
        expired_tag = n["status"] == "expired" and "EXPIRED" not in n["title"].upper()
        label = f"{n['id']} · {n['title']}" + ("  (expired)" if expired_tag else "")
        with st.expander(label):
            st.markdown(f"**Insight.** {a['insight']}\n\n**Recommended action.** {a['recommended_action']}")
            st.caption(f"{a['category']} · {a['community']} · valid {a['valid_from']} → {a['valid_until']}")
    with st.expander("Table view — every relationship drawn in the graph"):
        st.dataframe(pd.DataFrame(graph_edge_table(graph)), hide_index=True, width="stretch")

# --------------------------------------------------------------------------------------
# 5 · Ask the hub — governed AI assistant
# --------------------------------------------------------------------------------------
QUESTION_CHIPS = {
    "Risks on a 400 kV urban bid": "What should we watch out for when bidding a 400 kV, 250 MVA transformer for an urban substation?",
    "Traversées 400 kV (FR)": "Quels risques fournisseurs sur les traversées 400 kV, et quelle pièce faut-il spécifier ?",
    "Core losses & noise": "How can we reduce no-load core losses and noise on a 400 kV unit?",
    "115 kV IEEE rules": "Which rules apply to 115 kV IEEE tenders in North America?",
}
TYPE_LABEL = {"document": "📄 Doc", "lesson": "🧠 Lesson", "plm_part": "⚙️ PLM part"}


def why_no_model_call(mode: str) -> str:
    """Plain reason shown when nothing was sent to the model for an answer."""
    if mode == "deterministic_offline":
        return ("Nothing was sent: the sidebar is set to Offline deterministic. Choose Claude (Anthropic API) "
                "in the sidebar and ask again for a written answer.")
    if mode.startswith("offline_fallback"):
        reason = mode[mode.find("(") + 1:-1] if "(" in mode else mode
        return f"Nothing was sent: the call to Claude failed — {reason}. The answer lists the best sources instead."
    if mode.startswith("blocked_before_send"):
        return "Nothing was sent: restricted R&D content was detected in the context (pre-flight IP scan)."
    if mode.startswith("no_source_sent"):
        return ("Nothing was sent: no source this role may send matches the question (or only R&D-restricted "
                "sources, which stay on-premise). The model is not called without sources.")
    return f"Nothing was sent ({mode})."


def render_answer(res: dict) -> None:
    blocked = res["rbac_blocked"]["documents"] + res["rbac_blocked"]["lessons"]
    st.markdown(f'<div class="who">Answer for {esc(res["user_role"])}</div>', unsafe_allow_html=True)
    lines = [ln.strip() for ln in res["answer"].splitlines() if ln.strip()]
    bullets = [re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", ln) for ln in lines]
    is_list = len(lines) > 1 and sum(ln[:1] in "-*•" or ln[:2].rstrip(".)").isdigit() for ln in lines) >= len(lines) - 1

    def fmt(text: str) -> str:
        return re.sub(r"\[([A-Za-z0-9][A-Za-z0-9_.\- ,]*)\]", lambda m: f'<span class="cite">{m.group(1)}</span>', esc(text))

    body = ("<ul>" + "".join(f"<li>{fmt(b)}</li>" for b in bullets) + "</ul>") if is_list else \
        "".join(f"<p style='margin:4px 0'>{fmt(ln)}</p>" for ln in lines)
    meta = esc(res["mode"]) + (f' · {res["tokens"]:,} tokens' if res["tokens"] else "")
    st.markdown(f'<div class="brief"><div class="meta">{meta}</div>{body}</div>', unsafe_allow_html=True)

    pills = [pill("ok", f'{len(res["sources"])} source(s) sent'),
             pill("neutral" if blocked == 0 else "warn", f"{blocked} blocked by RBAC"),
             pill("ok" if res["ip_check"] == "passed" else "crit", f'IP check: {res["ip_check"]}')]
    if res["kept_on_premise"]:
        pills.insert(1, pill("neutral", f'{len(res["kept_on_premise"])} kept on-premise'))
    if res["expired_filtered"]:
        pills.append(pill("neutral", f'{res["expired_filtered"]} expired lesson(s) ignored'))
    pills.append(pill("warn" if res["warnings"] else "ok", "citations checked" if not res["warnings"] else "check citations"))
    st.markdown('<div class="gov">' + "".join(pills) + "</div>", unsafe_allow_html=True)
    for w in res["warnings"]:
        st.warning(w)
    if res["mode"].startswith("offline_fallback"):
        st.warning(why_no_model_call(res["mode"]))

    if res["sources"]:
        rows = "".join(
            f'<tr><td class="t">{TYPE_LABEL.get(s["type"], s["type"])}</td><td class="id">{esc(s["id"])}</td>'
            f'<td>{esc(s["title"])}<br><span class="muted">{esc(s["origin"])}</span></td>'
            f'<td class="t">{"✓ cited" if s.get("cited") else ""}</td></tr>'
            for s in res["sources"])
        st.markdown(f'<table class="src">{rows}</table>', unsafe_allow_html=True)
    for s in res["kept_on_premise"]:
        st.markdown(f'<div class="local">🔒 <b>{esc(s["id"])}</b> · {esc(s["title"])} — kept on-premise, '
                    f'not sent to the model<br>{esc(s.get("snippet", ""))}</div>', unsafe_allow_html=True)
    with st.expander("What was sent to the model"):
        if res["context_sent"]:
            st.code(res["context_sent"], language=None)
        else:
            st.caption(why_no_model_call(res["mode"]))


with tabs[5]:
    st.markdown("#### Ask the hub — governed AI assistant")
    st.markdown('<p class="muted">Claude answers only from what the active role may read (Doc Hub documents, valid '
                'lessons learned, PLM parts) and cites every statement. R&amp;D-restricted content is shown here but '
                'never sent to the model. Ask the same question under two roles to see the difference.</p>',
                unsafe_allow_html=True)
    if not llm.is_live_api:
        st.info("Offline mode: answers list the most relevant sources without calling a model. "
                "Choose Claude in the sidebar for written answers.")
    chip_cols = st.columns(len(QUESTION_CHIPS))
    for col, (label, q) in zip(chip_cols, QUESTION_CHIPS.items()):
        if col.button(label, key=f"chip_{label}", width="stretch"):
            st.session_state["ask_q"] = q
    question = st.text_area("Your question (English or French)", key="ask_q", height=80,
                            placeholder="e.g. Which bushing should we specify for a 400 kV tender, and why?")
    a1, a2, a3 = st.columns([1, 1.3, 1])
    compare = a1.toggle("Compare with a second role", value=True)
    others = [r for r in ROLE_INFO if r != user_role]
    other_role = a2.selectbox("Second role", others, index=others.index("rd_lead") if "rd_lead" in others else 0,
                              disabled=not compare, label_visibility="collapsed")
    if a3.button("💬 Ask", type="primary", width="stretch", disabled=not question.strip()):
        roles = [user_role] + ([other_role] if compare else [])
        with st.spinner(f"Retrieving with RBAC · answering with {llm.label}…"):
            st.session_state["ask_results"] = [ask_hub(question, r, llm=llm) for r in roles]

    results = st.session_state.get("ask_results")
    if results:
        st.write("")
        cols = st.columns(len(results), gap="large")
        for col, res in zip(cols, results):
            with col:
                render_answer(res)

# --------------------------------------------------------------------------------------
# 6 · Governance & evals
# --------------------------------------------------------------------------------------
with tabs[6]:
    cL, cR = st.columns([1.25, 1])
    with cL:
        st.markdown("#### Regression & security evals")
        st.markdown('<p class="muted">The same suite runs in CI on every push (GitHub Actions).</p>', unsafe_allow_html=True)
        if st.button("▶ Run the evaluation suite", type="primary"):
            from evals import test_harness_evals

            class Collector(unittest.TestResult):
                def __init__(self):
                    super().__init__()
                    self.rows = []

                def startTest(self, test):
                    self._t0 = time.perf_counter()
                    super().startTest(test)

                def _add(self, test, outcome):
                    doc = (test._testMethodDoc or test._testMethodName).strip().split("\n")[0]
                    self.rows.append({"Check": doc, "Result": outcome,
                                      "ms": round((time.perf_counter() - self._t0) * 1000, 1)})

                def addSuccess(self, test):
                    self._add(test, "✅ PASS")

                def addFailure(self, test, err):
                    super().addFailure(test, err)
                    self._add(test, "❌ FAIL")

                def addError(self, test, err):
                    super().addError(test, err)
                    self._add(test, "❌ ERROR")

                def addSubTest(self, test, subtest, err):
                    super().addSubTest(test, subtest, err)
                    if err is not None:
                        self._add(test, f"❌ FAIL ({subtest._subDescription()})")

            result = Collector()
            unittest.defaultTestLoader.loadTestsFromModule(test_harness_evals).run(result)
            st.session_state["eval_results"] = result.rows
        rows = st.session_state.get("eval_results")
        if rows:
            passed = sum(r["Result"].endswith("PASS") for r in rows)
            (st.success if passed == len(rows) else st.error)(f"**{passed}/{len(rows)} checks passed**")
            body = "".join(
                f'<tr><td>{esc(r["Check"].split(": ", 1)[-1])}</td>'
                f'<td>{pill("ok" if r["Result"].endswith("PASS") else "crit", r["Result"].split(" ", 1)[-1])}</td>'
                f'<td style="text-align:right">{r["ms"]:.1f}</td></tr>' for r in rows)
            st.markdown('<table class="matrix"><thead><tr><th>Check</th><th>Result</th><th style="text-align:right">ms</th>'
                        f'</tr></thead><tbody>{body}</tbody></table>', unsafe_allow_html=True)

        st.markdown("#### Audit trail")
        if AUDIT_LOG_PATH.exists():
            lines = AUDIT_LOG_PATH.read_text(encoding="utf-8").strip().splitlines()[-40:]
            recs = []
            for line in reversed(lines):
                r = json.loads(line)
                recs.append({"Time (UTC)": r.pop("timestamp_utc", "")[11:19], "Event": r.pop("event", None) or r.pop("tool", ""),
                             "Role": r.pop("user_role", r.pop("approver_role", "")), "Details": json.dumps(r, ensure_ascii=False)})
            st.dataframe(pd.DataFrame(recs), hide_index=True, width="stretch", height=280)
        else:
            st.caption("No event yet.")

    with cR:
        st.markdown("#### Live IP-leak test")
        probe = st.text_area("Text an assistant is about to return",
                             "Proposal draft: to cut no-load losses we reuse the step-lap geometry SECRET-CORE-ALPHA-99 "
                             "from R&D.", height=110)
        hits = scan_for_ip_leakage(probe, user_role)
        if hits:
            st.error(f"⛔ Blocked for **{user_role}**: restricted pattern(s) {', '.join(hits)} detected. Nothing is returned.")
        else:
            st.success(f"✓ Allowed for **{user_role}**" + (" (R&D clearance)." if user_role in {"rd_lead", "admin"} else ": no restricted pattern."))
        st.markdown("#### Policies in force")
        st.markdown("**Access inherited from legacy repositories**")
        st.dataframe(pd.DataFrame([{"Source": k, "Allowed roles": ", ".join(v)} for k, v in ACL_MAPPING.items()]),
                     hide_index=True, width="stretch")
        st.markdown("**Restricted IP patterns** (scanned after every run)")
        st.code("\n".join(RESTRICTED_IP_PATTERNS), language="text")
        st.markdown("**Human-in-the-loop triggers**")
        st.markdown("- Obsolete PLM component on the reference BOM\n- Any compliance deviation requiring mitigation\n"
                    "- Approver: `engineering_lead`")

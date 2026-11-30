# Enterprise AI Integration Harness

[![AI Integration Harness CI](https://img.shields.io/badge/CI-AI%20Harness%20Evals-brightgreen)](#automated-evals--cicd)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)

A production-oriented reference architecture demonstrating how to **integrate AI reliably at scale into complex industrial engineering environments** (R&D, Tendering, and Engineering communities) — moving beyond fragile RAG prototypes to governed enterprise AI.

> Personal reference implementation. All documents, parts, customers and lessons learned are **synthetic**; no proprietary data is used.
> It runs fully offline by default, and can optionally read a **real SharePoint library through Microsoft Graph** and use **Claude** to read free-text customer e-mails, write the executive brief, answer questions and draft customer letters ([setup guide, FR](docs/SETUP_SHAREPOINT_CLAUDE_FR.md)).

![Tendering agent: execution trace, executive brief and HITL gate](docs/screenshots/02_tendering_agent.png)

---

## Interactive demo (Streamlit)

```bash
pip install -r requirements.txt
streamlit run app.py          # runs fully offline, deterministic
```

| Tab | What you show | Proof point |
|---|---|---|
| **Overview** | Architecture, KPIs, "what the demo proves" | The whole story in 30 seconds |
| **1 · Data migration** | SharePoint/Box → governed Doc Hub, filterable audit log, *Re-run* button | Quality gates, SHA-256 dedup, ACL inheritance, idempotency |
| **2 · Tendering agent** | Start from a structured RFQ or a free-text customer e-mail (FR/EN): fixed rules vs Claude, run the harness, draft the customer letter | Evidence-checked extraction; PLM-grounded compliance matrix; HITL approve / return; letter approved by engineering, without internal data |
| **3 · PLM & CAD** | Matched BOM with obsolescence + ECO, parametric CAD playground | Answers grounded in the system of record; OpenSCAD + SVG generated from ratings |
| **4 · Second brain** | Interactive knowledge graph with time travel | Temporal validity, RBAC-safe graph, lessons applied to the last RFQ |
| **5 · Ask the hub** | Ask a question (EN/FR), compare two roles side by side | Cited answers from role-visible sources only; R&D content kept on-premise; prompt transparency |
| **6 · Governance & evals** | Run the eval suite, audit trail, live IP-leak test | Regression and security checks on every change |

Use the sidebar to switch role (`tendering_engineer`, `engineering_lead`, `procurement`, `rd_lead`, `admin`): every tab, tool call and graph node is filtered by the active role.

## Live integrations (optional)

Both are off until configured in `.env` (see [`.env.example`](.env.example)); the sidebar then offers them.

### SharePoint through Microsoft Graph — `src/connectors/sharepoint_graph.py`

```bash
python -m src.connectors.sharepoint_graph check   # token, site, library, folder mapping (downloads nothing)
python -m src.connectors.sharepoint_graph sync    # export the library, then run the governed migration
```

- **Read-only, app-only** OAuth 2.0 (client credentials); recommended permission **`Sites.Selected`** with a read grant on one site.
- Paging (`@odata.nextLink`), throttling (429 + `Retry-After`), token refresh on 401, no bearer token sent to pre-authenticated download URLs.
- **Incremental** sync by eTag; files deleted upstream are removed from the export.
- Each top-level folder maps to a Doc Hub source that decides who may read it; **unmapped folders are admin-only**.
- Item permissions are kept in an audit manifest (groups and link scopes, no personal names); files shared with an **anonymous link** are flagged.
- The export then goes through the same pipeline as the synthetic sample (quality gate, SHA-256 dedup, metadata, RBAC). Word `.docx` is supported with the standard library.
- Standard library only (`urllib`); tested against an in-memory fake Graph (`tests/test_sharepoint_connector.py`).

### Claude for the executive brief — `src/harness/llm_client.py`

- Claude Messages API through the official `anthropic` SDK (plain HTTPS fallback); model from `ANTHROPIC_MODEL`, default `claude-sonnet-5-5`.
- **Data minimisation:** only a compact, already RBAC-filtered context is sent (no file paths, short excerpts).
- **Pre-flight IP scan:** nothing is sent if restricted R&D markers are in the prompt for a non-R&D role.
- **Daily quota** (`LLM_MAX_CALLS_PER_DAY`) to cap cost on a public demo.
- **Grounding check:** part / ECO / BOM references in the answer that are not in the context are flagged for the reviewer.
- Any error falls back to the deterministic brief; the HITL gate applies either way.

Still synthetic in live mode: PLM data (BOMs, parts, ECOs) and the second brain.

### Ask the hub — governed AI assistant — `src/harness/assistant.py`

A question in English or French is answered only from what the active role may read:

1. **Retrieval with RBAC first** over approved Doc Hub documents, time-valid second-brain lessons and PLM parts (IDF-weighted keyword match, French domain terms mapped to English). Restricted items are counted, never returned.
2. **Egress policy:** R&D-only or trade-secret items are shown locally but **never sent to the external model, whatever the role** (classification beats user rights). A pre-flight IP scan checks the exact context before it leaves.
3. **Claude answers with a citation after each statement**; the code checks that every citation points to a provided source and that part / ECO references exist. No relevant source → the model is not called.
4. **Transparency:** the UI shows the sources, what was blocked or kept on-premise, and the exact context sent. Every question is written to the audit log.
5. Offline (no key, quota, API error): an extractive answer listing the best sources.

Works on the synthetic sample or on documents synced from SharePoint.

![Ask the hub: same question for tendering_engineer and rd_lead (offline mode)](docs/screenshots/06_ask_the_hub.png)

*Screenshot taken in offline mode (no model call). With Claude selected, the bullets become a written answer with the same citations.*

### Customer e-mail intake — `src/harness/rfq_intake.py`

Real requests rarely follow the RFQ template: *"Puissance : 250 mégavoltampères"*, *"forty MVA"*, *"inférieur à soixante-deux décibels A"*. The legacy rules do not fail on such text: they silently fall back to defaults, and the harness analyses the wrong product. Tab 2 → **Customer e-mail** shows both readers side by side on three synthetic `.eml` files (`data/rfq_inbox/`):

1. **Fixed rules (current parser):** every field that fell back to a default is flagged, with the PLM baseline the pipeline would then analyse (on the French e-mail: a 132/33 kV / 40 MVA unit instead of 400 kV / 250 MVA, at least flagged *indicative* because no voltage was read).
2. **Claude** returns JSON: one value per field **and the exact quote of the e-mail that supports it**. The e-mail is treated as untrusted data (prompt-injection resistant prompt; nothing is executed).
3. **Validation in code, never on trust:** schema and types; physical ranges; LV below HV; every quote must exist in the e-mail; every number must be visible in its quote, in digits or words (French and English number parser); the standard's number must be in the quote. A required rating that fails is rejected. **A missing rating is never guessed:** the analysis does not start and the gap becomes a question for the customer (third sample e-mail).
4. The validated values are rewritten in the RFQ template, so **the existing harness runs unchanged**. Claude's open questions (e.g. sound power vs sound pressure) go to the clarification letter.
5. Pre-flight IP scan on the e-mail, audit event per extraction. Offline, Claude's column stays empty: nothing is simulated.

### Customer clarification letter — `src/harness/customer_letter.py`

After the analysis, the deviations become a letter to the customer, in the customer's language:

1. **Data minimisation by construction:** the model never sees the internal analysis, only customer-safe facts built in code (requirement, technical position, question). Costs, internal part numbers, ECOs, BOM ids and lessons learned stay inside; the UI lists what was withheld.
2. **Outbound guard** on the draft and on every human edit: prices, internal references, R&D markers and internal wording block approval. Numbers the model added that are not in the facts are flagged.
3. **Human approval:** only `engineering_lead` (or `admin`) can approve; the SHA-256 of the exact text is logged. Only then is an `.eml` produced, with `X-Unsent: 1`, so Outlook opens it as a draft: a person still presses Send.
4. A rating outside the released range becomes a customer-safe point too ("close to a design in our range, adaptation needed" or "outside our standard range, design study needed"), without revealing which baseline was used.
5. Offline, a deterministic template writes the same letter from the same facts.

![Customer clarification letter: customer-safe draft, outbound check, approval (offline template)](docs/screenshots/07_customer_letter.png)

### PLM ground truth — `src/plm/mock_plm.py`, `data/plm/`

The PLM is the system of record the AI must not contradict. It is seeded from three editable CSV files (`parts.csv`, `boms.csv`, `bom_items.csv`; 6 synthetic BOMs from 33 kV distribution to 400 kV grid units, IEC and IEEE). The loader refuses inconsistent data with the line number (unknown part, obsolete part without replacement or ECO, bad voltage format, duplicates). See [`data/plm/README.md`](data/plm/README.md) to add a BOM.

**Strict matching, never a silent wrong product.** Only `RELEASED` BOMs are candidates, ranked by: exact primary voltage, then secondary voltage, then standard family (IEC/CEI vs IEEE/ANSI), then closest power (±10 % counts as the same rating). Every match carries a quality that drives the compliance matrix and the HITL gate:

| Quality | When | Compliance row "Voltage & Power" |
|---|---|---|
| `exact` | same voltages, same standard family, power within ±10 % | Compliant |
| `partial` | same primary voltage, but LV, standard or power differs | Deviation: engineering adaptation, HITL sign-off |
| `indicative` | no released BOM at that voltage, or voltage unknown | Non-compliant: design study; figures indicative only |

**Cost and lead time after ECO.** When a part is obsolete, the KPIs quote the BOM as it will be built, with the ECO replacement: on the NordGrid RFQ, **€623,500 / 20 weeks after ECO-2026-041** instead of €604,000 / 42 weeks as released. Both figures are shown.

### Second-brain knowledge graph

![Second-brain knowledge graph](docs/screenshots/04_second_brain_graph.png)

`src/second_brain/graph_view.py` builds the graph from the second-brain and PLM databases, then renders it as a self-contained SVG widget (vanilla JS, no CDN, works offline):

- **Nodes:** lessons learned (pills), PLM objects (BOMs, parts, ECOs), standards, customers / requirements / risks. Obsolete parts, expired lessons, R&D IP and lessons applied to the last RFQ are tagged. A PLM object appears when a lesson refers to it: the 9 synthetic lessons cover the 6 BOMs (the 132 kV one through a commercial lesson visible to `engineering_lead`, `procurement` and `admin` only).
- **Edges:** typed relations from the graph store (`MITIGATES`, `SUPERSEDED BY`, `REQUIRES ATTENUATION`…), lesson → entity references, and BOM `CONTAINS ×n` links pulled from PLM.
- **Time travel:** the *Knowledge as of* slider replays what the organisation knew at any date (lessons appear when they become valid and expire when superseded). The *Audit view* keeps expired lessons visible, dashed.
- **Recall for an RFQ:** a lesson applies when its voltage scope contains the RFQ's primary voltage (numeric match: 33 kV never matches 132 kV) and its standard family (IEC / IEEE) does not contradict the RFQ's. An unknown voltage recalls nothing. The compliance matrix cites a lesson only if it was recalled.
- **Security by construction:** RBAC is applied **before** the graph is built. A lesson the role cannot read contributes no node, no edge and no label; only a counter says something was hidden.
- **Interaction:** hover to highlight neighbours, click for details, drag nodes, zoom/pan, filter by legend. A table view lists every relationship for accessibility.

<details>
<summary>More screenshots</summary>

![Overview](docs/screenshots/01_overview.png)
![PLM and CAD](docs/screenshots/03_plm_cad.png)
![Governance and evals](docs/screenshots/05_governance_evals.png)

</details>

---

## Architecture Overview

```mermaid
flowchart LR
    A[Decentralized Silos<br/>SharePoint / Box<br/>Drafts, Duplicates, Mixed ACLs] -->|Idempotent ETL<br/>SHA-256 + Quality Gates + RBAC| B[(Governed Doc Hub<br/>Approved Specs + ACLs)]
    C[(PLM System of Record<br/>BOMs, Parts, ECOs<br/>RELEASED / OBSOLETE)] --> E[MCP Server Layer<br/>Typed Tools + Strict RBAC]
    B --> E
    D[(Enterprise Second Brain<br/>Temporal Knowledge Graph<br/>Lessons Learned & Trade-offs)] --> E
    E --> F[AI Enterprise Harness<br/>Guardrails • IP Scanner • HITL Gate<br/>Observability • CI Regression Evals]
    F --> G[Stateless Enterprise LLM API<br/>or Deterministic Offline Demo Mode]
    F --> H[Parametric CAD Automation<br/>OpenSCAD .scad + 2D Blueprint .svg]
```

## Key Enterprise Capabilities Addressed

1. **Legacy-to-Centralized Data Migration (`src/migration/etl_to_dochub.py`)**
   - Migrates unstructured specifications from decentralized SharePoint/Box folders into a governed **Doc Hub**.
   - **SHA-256 deduplication** (idempotent re-runs), automated **Quality Gates** (quarantines `DRAFT`, temp locks, and corrupted files), standardized metadata extraction, and **RBAC/ACL inheritance**.
2. **PLM Ground-Truth Integration (`src/plm/mock_plm.py`)**
   - Prevents LLM hallucinations by cross-checking customer RFQ requirements against structured **Bills of Materials (BOMs)**, part lifecycle states (`RELEASED` vs `OBSOLETE`), and **Engineering Change Orders (ECOs)**.
   - Validated CSV seed, strict matching with an explicit quality (`exact` / `partial` / `indicative`), cost and lead time before and after ECO.
3. **Enterprise Second Brain — Temporal Knowledge Graph (`src/second_brain/`)**
   - Captures institutional *tribal knowledge* (acoustic mitigation trade-offs, supplier lead-time risks, client traps) with **temporal validity filtering** (automatically ignores expired rules) and **RBAC isolation**.
   - `graph_view.py` turns it into an interactive, RBAC-safe graph linked to PLM objects, with point-in-time replay.
4. **Model Context Protocol (MCP) Connector Layer (`src/mcp_server/`)**
   - Exposes Doc Hub, PLM, Second Brain, and CAD automation as standardized, RBAC-enforced MCP tools consumable by GitHub Copilot, Claude Desktop, or custom enterprise orchestrators.
5. **AI Enterprise Harness & Security Guardrails (`src/harness/`)**
   - **Zero IP Leakage:** Post-execution scanner blocks restricted R&D trade secrets from leaking to Tendering users.
   - **Human-in-the-Loop (HITL):** Automatically pauses and escalates to an `engineering_lead` when obsolete BOM components or acoustic deviations are detected.
   - **Stateless LLM Support + Offline Demo Mode:** Runs 100% offline by default for deterministic CI/CD and bulletproof live demos, or calls Claude (Anthropic API) or an OpenAI/Azure OpenAI-compatible endpoint, with the guardrails listed under *Live integrations*.
6. **Parametric CAD Automation (`src/cad_automation/parametric_transformer.py`)**
   - Translates extracted RFQ ratings (`kV`, `MVA`, acoustic cladding) directly into an executable **OpenSCAD 3D CAD model (`.scad`)** and a **2D engineering elevation blueprint (`.svg`)**.

---

## Quickstart (Zero Mandatory External Dependencies)

```bash
# 1. Run the complete end-to-end pipeline (Migration -> PLM -> Second Brain -> Harness -> CAD)
python run_demo.py

# 2. Run the AI Harness evals (security, RBAC, golden dataset) and the connector unit tests
pip install pytest
pytest -v                     # evals/ + tests/ — no network, no API key needed

# 3. Launch the interactive demo dashboard
pip install -r requirements.txt
streamlit run app.py

# 4. (Optional) Start the MCP Server for GitHub Copilot / Claude Desktop
python -m src.mcp_server.server
```

---

## Automated Evals & CI/CD

Every push executes `.github/workflows/ai-harness-ci.yml`, validating:
- Migration quality gate & SHA-256 idempotency
- Zero unapproved (`DRAFT` / `OBSOLETE`) documents in Doc Hub
- Strict RBAC isolation (`tendering_engineer` blocked from `sharepoint_rd_confidential` and R&D Second Brain IP; `rd_lead` authorized)
- Temporal Second Brain expiration filtering (stale 2022 procurement rule excluded)
- Golden dataset regression tests (`data/golden_dataset/tendering_eval_cases.json`) covering PLM obsolescence, ECO replacements, HITL escalation, and parametric CAD generation.
- Knowledge-graph view: no R&D node, edge or secret reaches a `tendering_engineer`, every edge points to a visible node, and point-in-time replay returns the right lessons.
- Governed assistant: only role-visible, non-R&D sources are ever sent to the model (for every role), and every answer is cited.
- E-mail intake: fabricated evidence, out-of-range values and ratings inferred from a project name are rejected; missing ratings stop the analysis instead of being guessed.
- Customer letter: no internal cost or reference reaches the model or the letter, a leaky draft cannot be approved, and only `engineering_lead` approves.

The same 10 checks can be run from the **Governance & evals** tab of the demo.

Unit tests in `tests/` cover the live integrations without any network access: a fake Microsoft Graph (paging, throttling, token expiry, incremental sync, deny-by-default mapping, manifest hygiene) a fake Claude (prompt minimisation, IP pre-flight block, quota, grounding warnings, fallback), the assistant (French queries, RBAC, time validity, on-premise R&D, citation checks), the e-mail intake (number words, evidence quotes, ranges, missing fields, IP pre-flight) and the customer letter (customer-safe facts, outbound guard, approval, `.eml`), plus the real `anthropic` SDK against a mock transport.

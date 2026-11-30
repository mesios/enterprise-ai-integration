"""Interactive Enterprise Second Brain knowledge graph (data model + offline HTML renderer).

Turns the temporal, RBAC-governed Second Brain into a navigable knowledge graph:
- Lesson nodes (memories) linked to the engineering entities they reference
- PLM enrichment: part lifecycle status (OBSOLETE / RELEASED), BOM composition, ECO links
- Temporal validity: an "as of" date decides which lessons are active, expired, or not yet valid
- RBAC: lessons the active role may not read are removed entirely (no names, no edges),
  only counted, so the graph never leaks restricted IP

The renderer produces a single self-contained HTML document (vanilla JS + SVG, no CDN),
so the graph works offline during live demos.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from src.config import PLM_DB_PATH, SECOND_BRAIN_DB_PATH
from src.plm.mock_plm import init_plm_db
from src.second_brain.knowledge_graph import init_second_brain_db

NODE_TYPES = {
    "memory": "Lesson learned",
    "plm": "PLM object (BOM / part / ECO)",
    "standard": "Standard",
    "context": "Customer, requirement or risk",
}


def _load_plm_index(plm_db_path: Path) -> dict[str, Any]:
    conn = init_plm_db(plm_db_path)
    conn.row_factory = sqlite3.Row
    parts = {r["part_id"]: dict(r) for r in conn.execute("SELECT * FROM parts")}
    boms = {r["bom_id"]: dict(r) for r in conn.execute("SELECT * FROM boms")}
    bom_items = [dict(r) for r in conn.execute("SELECT * FROM bom_items")]
    conn.close()
    return {"parts": parts, "boms": boms, "bom_items": bom_items}


def _classify(node_id: str, plm: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Returns (node_type, attributes) for an entity referenced by the Second Brain."""
    if node_id in plm["parts"]:
        p = plm["parts"][node_id]
        return "plm", {
            "kind": "Part",
            "name": p["name"],
            "category": p["category"],
            "revision": p["revision"],
            "lifecycle_status": p["lifecycle_status"],
            "lead_time_weeks": p["lead_time_weeks"],
            "unit_cost_eur": p["unit_cost_eur"],
            "eco_reference": p["eco_reference"],
        }
    if node_id in plm["boms"]:
        b = plm["boms"][node_id]
        return "plm", {
            "kind": "BOM",
            "name": b["product_name"],
            "rating": f"{b['voltage_kv']} / {b['power_mva']:g} MVA",
            "standard": b["standard"],
            "max_noise_db": b["max_noise_db"],
            "lifecycle_status": b["lifecycle_status"],
        }
    if node_id.startswith("ECO-"):
        return "plm", {"kind": "Engineering Change Order", "name": node_id}
    if node_id.upper().startswith(("IEC", "IEEE")):
        return "standard", {"kind": "Standard", "name": node_id}
    if node_id.startswith("RD-IP"):
        return "context", {"kind": "R&D intellectual property", "name": node_id, "restricted": True}
    return "context", {"kind": "Context", "name": node_id.replace("_", " ")}


def build_knowledge_graph(
    user_role: str,
    as_of_date: str | None = None,
    include_expired: bool = False,
    highlight_memory_ids: list[str] | None = None,
    db_path: Path = SECOND_BRAIN_DB_PATH,
    plm_db_path: Path = PLM_DB_PATH,
) -> dict[str, Any]:
    """Builds the RBAC-filtered, time-aware knowledge graph for the given role."""
    as_of = as_of_date or date.today().isoformat()
    highlight = set(highlight_memory_ids or [])

    conn = init_second_brain_db(db_path)
    memories = [dict(r) for r in conn.execute("SELECT * FROM memory_entries ORDER BY memory_id")]
    graph_edges = [dict(r) for r in conn.execute("SELECT * FROM graph_edges")]
    conn.close()
    plm = _load_plm_index(plm_db_path)

    stats = {"visible_memories": 0, "expired_filtered": 0, "expired_shown": 0,
             "not_yet_valid": 0, "rbac_blocked": 0}
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    visible_ids: set[str] = set()

    for m in memories:
        # RBAC first: a restricted lesson is never described, whatever its validity.
        if user_role not in json.loads(m["allowed_roles"]):
            stats["rbac_blocked"] += 1
            continue
        if m["valid_from"] > as_of:
            stats["not_yet_valid"] += 1
            continue
        expired = bool(m["valid_until"]) and m["valid_until"] < as_of
        if expired and not include_expired:
            stats["expired_filtered"] += 1
            continue
        if expired:
            stats["expired_shown"] += 1
        else:
            stats["visible_memories"] += 1

        visible_ids.add(m["memory_id"])
        nodes[m["memory_id"]] = {
            "id": m["memory_id"],
            "type": "memory",
            "label": m["memory_id"],
            "title": m["title"],
            "status": "expired" if expired else "active",
            "highlight": m["memory_id"] in highlight,
            "attrs": {
                "kind": "Lesson learned",
                "category": m["category"].replace("_", " ").title(),
                "community": m["author_community"],
                "valid_from": m["valid_from"],
                "valid_until": m["valid_until"] or "open-ended",
                "insight": m["insight"],
                "recommended_action": m["recommended_action"],
            },
        }
        for entity in json.loads(m["related_entities"]):
            edges.append({"source": m["memory_id"], "target": entity, "relation": "REFERENCES", "kind": "weak"})

    for e in graph_edges:
        if e["memory_id"] in visible_ids:
            edges.append({
                "source": e["source_node"],
                "target": e["target_node"],
                "relation": e["relation"].replace("_", " "),
                "kind": "strong",
                "memory_id": e["memory_id"],
            })

    # Materialize entity nodes referenced by visible lessons only.
    for e in edges:
        for nid in (e["source"], e["target"]):
            if nid not in nodes:
                ntype, attrs = _classify(nid, plm)
                nodes[nid] = {
                    "id": nid,
                    "type": ntype,
                    "label": nid.replace("_", " "),
                    "title": attrs.get("name", nid),
                    "status": "obsolete" if attrs.get("lifecycle_status") == "OBSOLETE" else (
                        "restricted" if attrs.get("restricted") else "normal"),
                    "highlight": False,
                    "attrs": attrs,
                }

    # PLM enrichment between nodes already on the graph (BOM composition).
    linked = {(e["source"], e["target"]) for e in edges} | {(e["target"], e["source"]) for e in edges}
    for item in plm["bom_items"]:
        pair = (item["bom_id"], item["part_id"])
        if item["bom_id"] in nodes and item["part_id"] in nodes and pair not in linked:
            edges.append({"source": pair[0], "target": pair[1],
                          "relation": f"CONTAINS x{item['quantity']}", "kind": "plm"})
            linked.add(pair)

    # De-duplicate edges.
    seen, unique_edges = set(), []
    for e in edges:
        key = (e["source"], e["target"], e["relation"])
        if key not in seen:
            seen.add(key)
            unique_edges.append(e)

    return {
        "as_of_date": as_of,
        "user_role": user_role,
        "nodes": list(nodes.values()),
        "edges": unique_edges,
        "stats": stats,
    }


def graph_edge_table(graph: dict[str, Any]) -> list[dict[str, str]]:
    """Accessible table view of the graph (every relation readable without the canvas)."""
    titles = {n["id"]: n["title"] for n in graph["nodes"]}
    return [
        {
            "From": e["source"],
            "Relation": e["relation"],
            "To": e["target"],
            "To (description)": titles.get(e["target"], ""),
            "Layer": {"weak": "Lesson reference", "strong": "Causal link", "plm": "PLM structure"}[e["kind"]],
        }
        for e in graph["edges"]
    ]


def render_graph_html(graph: dict[str, Any], height: int = 640) -> str:
    """Self-contained interactive SVG graph (force layout, zoom/pan, drag, hover, details panel)."""
    payload = json.dumps(graph, ensure_ascii=False).replace("</", "<\\/")
    return _TEMPLATE.replace("__DATA__", payload).replace("__HEIGHT__", str(height))


_TEMPLATE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
  .viz-root {
    color-scheme: light;
    --surface-1: #ffffff; --plane: #f6f8fb;
    --text-primary: #191919; --text-secondary: #666666;
    --grid: #e7e7e7; --axis: #c2c2c2; --border: rgba(11,11,11,0.10);
    --series-1: #257de0; --series-2: #f47230; --series-3: #00b894; --neutral: #9aa4b2;
    --critical: #dc3c3d; --navy: #0f2942;
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  html, body { margin: 0; padding: 0; background: transparent; }
  .viz-root { position: relative; height: __HEIGHT__px; background: var(--surface-1);
              border: 1px solid var(--border); border-radius: 12px; overflow: hidden; }
  #svg { width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  #svg.panning { cursor: grabbing; }
  .legend svg { flex: none; }
  .edge { stroke: var(--axis); stroke-width: 1; fill: none; }
  .edge.weak { stroke-dasharray: 3 3; }
  .edge.strong { stroke: #5b6573; stroke-width: 1.6; }
  .edge.plm { stroke: var(--series-2); stroke-width: 1.6; stroke-opacity: .75; }
  .elabel { font-size: 9.5px; fill: var(--text-secondary); paint-order: stroke; stroke: #fff;
            stroke-width: 3px; stroke-linejoin: round; pointer-events: none; }
  .nlabel { font-size: 11px; fill: var(--text-primary); paint-order: stroke; stroke: #fff;
            stroke-width: 3px; stroke-linejoin: round; pointer-events: none; font-weight: 500; }
  .nsub { font-size: 9.5px; fill: var(--text-secondary); paint-order: stroke; stroke: #fff;
          stroke-width: 3px; pointer-events: none; }
  .node { cursor: pointer; }
  .node:focus:not(:focus-visible) { outline: none; }
  .node .hit { fill: transparent; }
  .dim { opacity: .12; transition: opacity .15s; }
  .tag text { font-size: 8.5px; font-weight: 700; letter-spacing: .4px; fill: #fff; pointer-events: none; }
  .legend { position: absolute; bottom: 10px; left: 10px; right: 190px; background: rgba(255,255,255,.94);
            border: 1px solid var(--border); border-radius: 10px; padding: 6px 10px; font-size: 11.5px;
            color: var(--text-primary); display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px; }
  .legend .item { display: flex; align-items: center; gap: 7px; cursor: pointer; user-select: none; }
  .legend .item.off { opacity: .35; }
  .legend .hint { color: var(--text-secondary); font-size: 10.5px; }
  .stats { position: absolute; top: 10px; left: 10px; right: 10px; display: flex; gap: 6px; flex-wrap: wrap; }
  .chip { background: rgba(255,255,255,.94); border: 1px solid var(--border); border-radius: 999px;
          padding: 3px 9px; font-size: 11px; color: var(--text-secondary); }
  .chip b { color: var(--text-primary); }
  .controls { position: absolute; bottom: 12px; right: 10px; display: flex; gap: 6px; }
  .btn { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 4px 9px;
         font-size: 11.5px; cursor: pointer; color: var(--text-primary); }
  .btn:hover { background: var(--plane); }
  .tooltip { position: absolute; pointer-events: none; background: #fff; border: 1px solid var(--border);
             box-shadow: 0 6px 18px rgba(15,41,66,.12); border-radius: 8px; padding: 7px 9px; font-size: 11.5px;
             color: var(--text-primary); max-width: 260px; display: none; }
  .tooltip .t { font-weight: 700; margin-bottom: 2px; }
  .tooltip .s { color: var(--text-secondary); }
  .panel { position: absolute; top: 0; right: 0; width: 300px; height: 100%; background: #fff;
           border-left: 1px solid var(--border); box-shadow: -8px 0 24px rgba(15,41,66,.08);
           padding: 14px 16px; box-sizing: border-box; overflow-y: auto; display: none; font-size: 12.5px;
           color: var(--text-primary); }
  .panel h3 { margin: 0 0 2px 0; font-size: 14px; }
  .panel .kind { color: var(--text-secondary); font-size: 11px; text-transform: uppercase; letter-spacing: .6px; }
  .panel dl { margin: 10px 0 0 0; }
  .panel dt { color: var(--text-secondary); font-size: 10.5px; text-transform: uppercase; letter-spacing: .5px; margin-top: 9px; }
  .panel dd { margin: 2px 0 0 0; line-height: 1.4; }
  .panel .close { position: absolute; top: 8px; right: 10px; border: none; background: none; font-size: 18px;
                  cursor: pointer; color: var(--text-secondary); }
  .empty { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
           color: var(--text-secondary); font-size: 13px; }
</style></head>
<body>
<div class="viz-root" id="root">
  <svg id="svg" role="img" aria-label="Enterprise Second Brain knowledge graph"></svg>
  <div class="legend" id="legend"></div>
  <div class="stats" id="stats"></div>
  <div class="controls"><button class="btn" id="reset">Reset view</button><button class="btn" id="relayout">Reset layout</button></div>
  <div class="tooltip" id="tip"></div>
  <div class="panel" id="panel"><button class="close" id="pclose" aria-label="Close">×</button><div id="pbody"></div></div>
</div>
<script>
(function () {
  const DATA = __DATA__;
  const NS = "http://www.w3.org/2000/svg";
  const root = document.getElementById("root");
  const svg = document.getElementById("svg");
  const tip = document.getElementById("tip");
  const panel = document.getElementById("panel");
  const pbody = document.getElementById("pbody");
  const TYPE = {
    memory:   { label: "Lesson learned", color: "var(--series-1)", shape: "pill" },
    plm:      { label: "PLM object (BOM / part / ECO)", color: "var(--series-2)", shape: "circle" },
    standard: { label: "Standard", color: "var(--series-3)", shape: "diamond" },
    context:  { label: "Customer, requirement or risk", color: "var(--neutral)", shape: "square" }
  };
  const hidden = new Set();

  function el(name, attrs, parent) {
    const e = document.createElementNS(NS, name);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function txt(name, attrs, text, parent) { const e = el(name, attrs, parent); e.textContent = text; return e; }

  // ---------- stats chips ----------
  const st = DATA.stats, stats = document.getElementById("stats");
  [["Active lessons", st.visible_memories], ["Expired filtered", st.expired_filtered],
   ["Not yet valid", st.not_yet_valid], ["Blocked by RBAC", st.rbac_blocked],
   ["Role", DATA.user_role], ["As of", DATA.as_of_date]].forEach(([k, v]) => {
    const c = document.createElement("span"); c.className = "chip";
    c.appendChild(document.createTextNode(k + " "));
    const b = document.createElement("b"); b.textContent = String(v); c.appendChild(b);
    stats.appendChild(c);
  });

  if (!DATA.nodes.length) {
    const d = document.createElement("div"); d.className = "empty";
    d.textContent = "No lesson is visible for this role and date.";
    root.appendChild(d);
  }

  // ---------- legend (click to filter) ----------
  const legend = document.getElementById("legend");
  Object.entries(TYPE).forEach(([key, t]) => {
    if (!DATA.nodes.some(n => n.type === key)) return;
    const row = document.createElement("div"); row.className = "item";
    const sw = document.createElementNS(NS, "svg"); sw.setAttribute("width", "16"); sw.setAttribute("height", "12");
    if (t.shape === "pill") el("rect", { x: 1, y: 2, width: 14, height: 8, rx: 4, fill: t.color }, sw);
    else if (t.shape === "circle") el("circle", { cx: 8, cy: 6, r: 5, fill: t.color }, sw);
    else if (t.shape === "diamond") el("rect", { x: 4, y: 2, width: 8, height: 8, fill: t.color, transform: "rotate(45 8 6)" }, sw);
    else el("rect", { x: 3, y: 1, width: 10, height: 10, rx: 2, fill: t.color }, sw);
    row.appendChild(sw);
    const s = document.createElement("span"); s.textContent = t.label; row.appendChild(s);
    row.addEventListener("click", () => {
      if (hidden.has(key)) hidden.delete(key); else hidden.add(key);
      row.classList.toggle("off"); applyVisibility();
    });
    legend.appendChild(row);
  });
  const hint = document.createElement("div"); hint.className = "hint";
  hint.textContent = "Click a legend row to filter · click a node for details";
  legend.appendChild(hint);

  // ---------- layout (deterministic force simulation) ----------
  const nodes = DATA.nodes.map((n, i) => Object.assign({}, n, { i }));
  const byId = Object.fromEntries(nodes.map(n => [n.id, n]));
  const links = DATA.edges.filter(e => byId[e.source] && byId[e.target])
                          .map(e => Object.assign({}, e, { s: byId[e.source], t: byId[e.target] }));
  const nbrs = Object.fromEntries(nodes.map(n => [n.id, new Set([n.id])]));
  links.forEach(l => { nbrs[l.s.id].add(l.t.id); nbrs[l.t.id].add(l.s.id); });

  function radius(n) { return n.type === "memory" ? 56 : 38; }

  function layout() {
    const mem = nodes.filter(n => n.type === "memory"), oth = nodes.filter(n => n.type !== "memory");
    mem.forEach((n, k) => { const a = (2 * Math.PI * k) / Math.max(mem.length, 1); n.x = 150 * Math.cos(a); n.y = 150 * Math.sin(a); });
    oth.forEach((n, k) => { const a = (2 * Math.PI * k) / Math.max(oth.length, 1) + 0.3; n.x = 330 * Math.cos(a); n.y = 330 * Math.sin(a); });
    nodes.forEach(n => { n.vx = 0; n.vy = 0; });
    const iters = 700;
    for (let it = 0; it < iters; it++) {
      const alpha = 1 - it / iters;
      for (let a = 0; a < nodes.length; a++) for (let b = a + 1; b < nodes.length; b++) {
        const p = nodes[a], q = nodes[b];
        let dx = q.x - p.x, dy = q.y - p.y; let d2 = dx * dx + dy * dy; if (d2 < 1) { dx = 1; dy = 0; d2 = 1; }
        const d = Math.sqrt(d2), f = (15000 / d2) * alpha;
        p.vx -= f * dx / d; p.vy -= f * dy / d; q.vx += f * dx / d; q.vy += f * dy / d;
        const minD = radius(p) + radius(q) + 10;
        if (d < minD) { const push = (minD - d) / 2; p.x -= push * dx / d; p.y -= push * dy / d; q.x += push * dx / d; q.y += push * dy / d; }
      }
      links.forEach(l => {
        const L = l.kind === "weak" ? 120 : 165;
        const dx = l.t.x - l.s.x, dy = l.t.y - l.s.y, d = Math.max(Math.sqrt(dx * dx + dy * dy), 1);
        const f = (d - L) * 0.04 * alpha;
        l.s.vx += f * dx / d; l.s.vy += f * dy / d; l.t.vx -= f * dx / d; l.t.vy -= f * dy / d;
      });
      nodes.forEach(n => { n.vx -= n.x * 0.007 * alpha; n.vy -= n.y * 0.022 * alpha; n.x += n.vx; n.y += n.vy; n.vx *= 0.55; n.vy *= 0.55; });
      if (it > iters * 0.35) separate(1);
    }
    for (let k = 0; k < 200; k++) if (!separate(1)) break;
  }

  // Each node's footprint = shape + tag above + label below, so labels never sit on top of each other.
  function box(n) {
    const tagged = n.highlight || n.status === "expired" || n.status === "obsolete" || n.status === "restricted";
    if (n.type === "memory") {
      const sub = Math.min(n.title.length, 34) * 5.3;
      return { hw: Math.max(48, sub / 2) + 6, top: tagged ? 40 : 22, bot: 36 };
    }
    return { hw: Math.max(22, n.label.length * 3.4) + 6, top: tagged ? 40 : 20, bot: 38 };
  }
  function separate(strength) {
    let moved = false;
    for (let a = 0; a < nodes.length; a++) for (let b = a + 1; b < nodes.length; b++) {
      const p = nodes[a], q = nodes[b], bp = box(p), bq = box(q);
      const ox = (bp.hw + bq.hw) - Math.abs(q.x - p.x);
      const oy = q.y >= p.y ? (bp.bot + bq.top) - (q.y - p.y) : (bq.bot + bp.top) - (p.y - q.y);
      if (ox > 0 && oy > 0) {
        moved = true;
        if (ox < oy) { const sx = (q.x >= p.x ? 1 : -1) * ox / 2 * strength; p.x -= sx; q.x += sx; }
        else { const sy = (q.y >= p.y ? 1 : -1) * oy / 2 * strength; p.y -= sy; q.y += sy; }
      }
    }
    return moved;
  }
  // Edge labels: pick the spot along the edge that collides least with nodes and other labels.
  function placeEdgeLabels() {
    const placed = [];
    const overlap = (r1, r2) => Math.max(0, Math.min(r1.x2, r2.x2) - Math.max(r1.x1, r2.x1)) * Math.max(0, Math.min(r1.y2, r2.y2) - Math.max(r1.y1, r2.y1));
    const nodeRects = nodes.filter(n => !hidden.has(n.type)).map(n => { const b = box(n); return { x1: n.x - b.hw + 4, x2: n.x + b.hw - 4, y1: n.y - b.top + 4, y2: n.y + b.bot - 4 }; });
    links.forEach(l => {
      if (!l.label) return;
      const w = l.relation.length * 5.4 + 6, h = 12;
      let best = null;
      for (const t of [0.5, 0.42, 0.58, 0.34, 0.66, 0.26, 0.74]) for (const off of [-5, 11, -18]) {
        const x = l.s.x + (l.t.x - l.s.x) * t, y = l.s.y + (l.t.y - l.s.y) * t + off;
        const r = { x1: x - w / 2, x2: x + w / 2, y1: y - h + 2, y2: y + 2 };
        let cost = 0; nodeRects.forEach(nr => cost += overlap(r, nr)); placed.forEach(pr => cost += 2 * overlap(r, pr));
        cost += Math.abs(t - 0.5) * 40 + Math.abs(off + 5) * 0.5;
        if (!best || cost < best.cost) best = { cost, x, y, r };
      }
      placed.push(best.r); l.lx = best.x; l.ly = best.y;
    });
  }

  // ---------- rendering ----------
  const defs = el("defs", {}, svg);
  [["arrow", "#c2c2c2"], ["arrowStrong", "#5b6573"], ["arrowPlm", "#f47230"]].forEach(([id, c]) => {
    const m = el("marker", { id, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" }, defs);
    el("path", { d: "M0,0 L10,5 L0,10 z", fill: c }, m);
  });
  const view = el("g", {}, svg);
  const gEdges = el("g", {}, view), gElabels = el("g", {}, view), gNodes = el("g", {}, view);

  links.forEach(l => {
    l.line = el("line", { class: "edge " + l.kind,
      "marker-end": l.kind === "strong" ? "url(#arrowStrong)" : l.kind === "plm" ? "url(#arrowPlm)" : "url(#arrow)" }, gEdges);
    if (l.kind !== "weak") l.label = txt("text", { class: "elabel", "text-anchor": "middle" }, l.relation, gElabels);
  });

  function tag(g, text, fill, y) {
    const t = el("g", { class: "tag" }, g);
    const w = text.length * 5.6 + 12;
    el("rect", { x: -w / 2, y: y, width: w, height: 14, rx: 7, fill }, t);
    txt("text", { x: 0, y: y + 10, "text-anchor": "middle" }, text, t);
  }

  nodes.forEach(n => {
    const g = el("g", { class: "node", tabindex: 0 }, gNodes); n.g = g;
    const t = TYPE[n.type];
    const expired = n.status === "expired";
    el("circle", { class: "hit", r: radius(n) + 10 }, g);
    if (n.highlight) el("rect", { x: -44, y: -19, width: 88, height: 38, rx: 19, fill: "none", stroke: "var(--navy)", "stroke-width": 2.5 }, g);
    if (t.shape === "pill") {
      el("rect", { x: -36, y: -14, width: 72, height: 28, rx: 14,
        fill: expired ? "#fff" : t.color, stroke: t.color, "stroke-width": 2,
        "stroke-dasharray": expired ? "4 3" : "none" }, g);
      txt("text", { y: 4, "text-anchor": "middle", "font-size": 11.5, "font-weight": 700,
        fill: expired ? "var(--series-1)" : "#fff", "pointer-events": "none" }, n.label, g);
      const short = n.title.length > 34 ? n.title.slice(0, 33) + "…" : n.title;
      txt("text", { class: "nsub", y: 28, "text-anchor": "middle" }, short, g);
      if (expired) tag(g, "EXPIRED", "#666666", -32);
      if (n.highlight) tag(g, "APPLIED TO RFQ", "var(--navy)", -36);
      if (expired) g.setAttribute("opacity", 0.6);
    } else {
      if (t.shape === "circle") el("circle", { r: 13, fill: t.color, stroke: "#fff", "stroke-width": 2 }, g);
      else if (t.shape === "diamond") el("rect", { x: -10, y: -10, width: 20, height: 20, fill: t.color, stroke: "#fff", "stroke-width": 2, transform: "rotate(45)" }, g);
      else el("rect", { x: -11, y: -11, width: 22, height: 22, rx: 4, fill: t.color, stroke: "#fff", "stroke-width": 2 }, g);
      if (n.status === "obsolete") { el("circle", { r: 18, fill: "none", stroke: "var(--critical)", "stroke-width": 2.5 }, g); tag(g, "⚠ OBSOLETE", "var(--critical)", -36); }
      if (n.status === "restricted") tag(g, "🔒 R&D IP", "#191919", -34);
      txt("text", { class: "nlabel", y: 30, "text-anchor": "middle" }, n.label, g);
    }
    g.addEventListener("pointerenter", ev => focusNode(n, ev));
    g.addEventListener("pointermove", ev => moveTip(ev));
    g.addEventListener("pointerleave", () => unfocus());
    g.addEventListener("focus", () => focusNode(n, null));
    g.addEventListener("blur", () => unfocus());
    g.addEventListener("keydown", ev => { if (ev.key === "Enter") openPanel(n); });
    g.addEventListener("pointerdown", ev => startDrag(ev, n));
  });

  function edgePoint(from, to) {
    const dx = to.x - from.x, dy = to.y - from.y, d = Math.max(Math.sqrt(dx * dx + dy * dy), 1);
    const r = to.type === "memory" ? 38 : 20;
    return [to.x - dx / d * r, to.y - dy / d * r];
  }
  function draw() {
    placeEdgeLabels();
    links.forEach(l => {
      const [x2, y2] = edgePoint(l.s, l.t);
      l.line.setAttribute("x1", l.s.x); l.line.setAttribute("y1", l.s.y);
      l.line.setAttribute("x2", x2); l.line.setAttribute("y2", y2);
      if (l.label) { l.label.setAttribute("x", l.lx ?? (l.s.x + l.t.x) / 2); l.label.setAttribute("y", l.ly ?? (l.s.y + l.t.y) / 2 - 4); }
    });
    nodes.forEach(n => n.g.setAttribute("transform", `translate(${n.x},${n.y})`));
  }

  // ---------- view box: fit, zoom, pan ----------
  let vb = { x: -400, y: -300, w: 800, h: 600 };
  function setVB() { svg.setAttribute("viewBox", `${vb.x} ${vb.y} ${vb.w} ${vb.h}`); }
  function fit() {
    const vis = nodes.filter(n => !hidden.has(n.type)); if (!vis.length) return;
    const pad = 14;
    const minX = Math.min(...vis.map(n => n.x - box(n).hw)) - pad, maxX = Math.max(...vis.map(n => n.x + box(n).hw)) + pad;
    const minY = Math.min(...vis.map(n => n.y - box(n).top)) - pad, maxY = Math.max(...vis.map(n => n.y + box(n).bot)) + pad;
    const W = svg.clientWidth || 900, H = svg.clientHeight || __HEIGHT__;
    const leg = document.getElementById("legend").getBoundingClientRect();
    const resL = 0, resT = 48, resB = leg.height + 22;
    const aw = Math.max(W - resL, 100), ah = Math.max(H - resT - resB, 100);
    const w = maxX - minX, h = maxY - minY, s = Math.max(w / aw, h / ah);
    const cx = (minX + maxX) / 2, cy = (minY + maxY) / 2;
    vb = { x: cx - (resL + aw / 2) * s, y: cy - (resT + ah / 2) * s, w: W * s, h: H * s };
    setVB();
  }
  function toSvg(ev) { const r = svg.getBoundingClientRect(); return [vb.x + (ev.clientX - r.left) / r.width * vb.w, vb.y + (ev.clientY - r.top) / r.height * vb.h]; }
  svg.addEventListener("wheel", ev => {
    ev.preventDefault(); const [mx, my] = toSvg(ev); const k = ev.deltaY > 0 ? 1.12 : 1 / 1.12;
    vb = { x: mx - (mx - vb.x) * k, y: my - (my - vb.y) * k, w: vb.w * k, h: vb.h * k }; setVB();
  }, { passive: false });
  let pan = null, drag = null;
  svg.addEventListener("pointerdown", ev => { if (drag) return; pan = { x: ev.clientX, y: ev.clientY, vb: Object.assign({}, vb), moved: false }; svg.classList.add("panning"); });
  function startDrag(ev, n) { ev.stopPropagation(); drag = { n, x: ev.clientX, y: ev.clientY, moved: false }; }
  window.addEventListener("pointermove", ev => {
    if (drag) {
      if (!drag.moved && Math.hypot(ev.clientX - drag.x, ev.clientY - drag.y) < 4) return;
      const [x, y] = toSvg(ev); drag.n.x = x; drag.n.y = y; drag.moved = true; tip.style.display = "none"; draw(); return;
    }
    if (pan) {
      if (Math.hypot(ev.clientX - pan.x, ev.clientY - pan.y) > 3) pan.moved = true;
      const r = svg.getBoundingClientRect(); vb.x = pan.vb.x - (ev.clientX - pan.x) / r.width * vb.w; vb.y = pan.vb.y - (ev.clientY - pan.y) / r.height * vb.h; setVB();
    }
  });
  window.addEventListener("pointerup", () => {
    if (drag) { if (!drag.moved) openPanel(drag.n); drag = null; }
    else if (pan) { if (!pan.moved) closePanel(); pan = null; }
    svg.classList.remove("panning");
  });

  // ---------- hover, tooltip, details ----------
  function focusNode(n, ev) {
    const keep = nbrs[n.id];
    nodes.forEach(m => m.g.classList.toggle("dim", !keep.has(m.id)));
    links.forEach(l => { const on = l.s.id === n.id || l.t.id === n.id; l.line.classList.toggle("dim", !on); if (l.label) l.label.classList.toggle("dim", !on); });
    tip.innerHTML = "";
    const t = document.createElement("div"); t.className = "t"; t.textContent = n.title; tip.appendChild(t);
    const s = document.createElement("div"); s.className = "s";
    const a = n.attrs || {};
    let line = a.kind || "";
    if (a.lifecycle_status) line += " · " + a.lifecycle_status;
    if (a.category && n.type === "memory") line += " · " + a.category;
    if (n.status === "expired") line += " · expired " + a.valid_until;
    s.textContent = line; tip.appendChild(s);
    tip.style.display = "block"; if (ev) moveTip(ev);
  }
  function moveTip(ev) { const r = root.getBoundingClientRect(); tip.style.left = Math.min(ev.clientX - r.left + 14, r.width - 270) + "px"; tip.style.top = (ev.clientY - r.top + 14) + "px"; }
  function unfocus() { nodes.forEach(m => m.g.classList.remove("dim")); links.forEach(l => { l.line.classList.remove("dim"); if (l.label) l.label.classList.remove("dim"); }); tip.style.display = "none"; }

  const FIELD = { category: "Category", community: "Author community", valid_from: "Valid from", valid_until: "Valid until",
    insight: "Insight", recommended_action: "Recommended action", name: "Name", revision: "Revision",
    lifecycle_status: "Lifecycle status", lead_time_weeks: "Lead time (weeks)", unit_cost_eur: "Unit cost (EUR)",
    eco_reference: "ECO", rating: "Rating", standard: "Standard", max_noise_db: "Noise baseline dB(A)" };
  function openPanel(n) {
    pbody.innerHTML = "";
    const k = document.createElement("div"); k.className = "kind"; k.textContent = (n.attrs && n.attrs.kind) || n.type; pbody.appendChild(k);
    const h = document.createElement("h3"); h.textContent = n.id; pbody.appendChild(h);
    if (n.title && n.title !== n.id) { const p = document.createElement("div"); p.textContent = n.title; pbody.appendChild(p); }
    const dl = document.createElement("dl");
    Object.entries(n.attrs || {}).forEach(([key, val]) => {
      if (!(key in FIELD) || val === null || val === undefined || val === "") return;
      if (key === "name" && val === n.title) return;
      const dt = document.createElement("dt"); dt.textContent = FIELD[key];
      const dd = document.createElement("dd"); dd.textContent = typeof val === "number" ? val.toLocaleString("en-US") : String(val);
      dl.appendChild(dt); dl.appendChild(dd);
    });
    const rel = links.filter(l => l.s.id === n.id || l.t.id === n.id);
    if (rel.length) {
      const dt = document.createElement("dt"); dt.textContent = "Connections (" + rel.length + ")"; dl.appendChild(dt);
      rel.forEach(l => { const dd = document.createElement("dd"); dd.textContent = (l.s.id === n.id ? "→ " + l.relation.toLowerCase() + " " + l.t.id : "← " + l.s.id + " " + l.relation.toLowerCase()); dl.appendChild(dd); });
    }
    pbody.appendChild(dl);
    panel.style.display = "block";
  }
  function closePanel() { panel.style.display = "none"; }
  document.getElementById("pclose").addEventListener("click", ev => { ev.stopPropagation(); closePanel(); });

  function applyVisibility() {
    nodes.forEach(n => n.g.style.display = hidden.has(n.type) ? "none" : "");
    links.forEach(l => { const off = hidden.has(l.s.type) || hidden.has(l.t.type); l.line.style.display = off ? "none" : ""; if (l.label) l.label.style.display = off ? "none" : ""; });
  }
  document.getElementById("reset").addEventListener("click", ev => { ev.stopPropagation(); fit(); });
  document.getElementById("relayout").addEventListener("click", ev => { ev.stopPropagation(); layout(); draw(); fit(); });

  layout(); draw(); requestAnimationFrame(fit);
  window.addEventListener("resize", fit);
})();
</script>
</body></html>
"""

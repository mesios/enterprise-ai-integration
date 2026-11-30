"""Knowledge-Based Engineering (KBE) Parametric CAD Automation for Power Transformers.

Bridges AI Tendering outputs to Engineering CAD automation:
- Computes preliminary physical envelope dimensions (tank, bushings, conservator, radiators)
  from electrical ratings (Voltage kV, Power MVA) and acoustic requirements
- Generates an executable OpenSCAD (.scad) 3D parametric model
- Generates a crisp 2D engineering elevation blueprint (.svg) for instant visual review
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from src.config import CAD_OUTPUT_DIR


def compute_transformer_dimensions(
    voltage_kv: float,
    power_mva: float,
    include_acoustic_shield: bool = False,
) -> dict[str, Any]:
    """Rule-based preliminary KBE sizing model (millimeters & metric tons)."""
    scale = math.pow(max(power_mva, 10.0) / 40.0, 0.34)
    tank_length_mm = round(3200 * scale)
    tank_width_mm = round(1650 * scale)
    tank_height_mm = round(2600 * scale)

    # HV bushing clearance scales strongly with rated voltage (IEC creepage/clearance)
    bushing_height_mm = round(1100 + voltage_kv * 7.5)
    bushing_spacing_mm = round(max(650, voltage_kv * 3.2))
    radiator_banks = 4 if power_mva < 100 else 8
    radiator_width_mm = 650

    if include_acoustic_shield:
        tank_length_mm += 240
        tank_width_mm += 240

    total_height_mm = tank_height_mm + bushing_height_mm
    total_footprint_length_mm = tank_length_mm + 2 * radiator_width_mm
    est_transport_weight_tons = round(38 * math.pow(max(power_mva, 10.0) / 40.0, 0.72), 1)

    return {
        "voltage_kv": voltage_kv,
        "power_mva": power_mva,
        "include_acoustic_shield": include_acoustic_shield,
        "tank_length_mm": tank_length_mm,
        "tank_width_mm": tank_width_mm,
        "tank_height_mm": tank_height_mm,
        "bushing_height_mm": bushing_height_mm,
        "bushing_spacing_mm": bushing_spacing_mm,
        "radiator_banks": radiator_banks,
        "radiator_width_mm": radiator_width_mm,
        "total_height_mm": total_height_mm,
        "total_footprint_length_mm": total_footprint_length_mm,
        "estimated_transport_weight_tons": est_transport_weight_tons,
    }


def generate_openscad_script(dims: dict[str, Any], rfq_ref: str) -> str:
    """Generates a clean, parametric OpenSCAD 3D CAD file."""
    return f"""// Auto-generated Parametric Power Transformer 3D Model
// RFQ Reference: {rfq_ref}
// Electrical Rating: {dims['voltage_kv']} kV | {dims['power_mva']} MVA
// Acoustic Cladding: {dims['include_acoustic_shield']}

$fn = 48;

tank_L = {dims['tank_length_mm']};
tank_W = {dims['tank_width_mm']};
tank_H = {dims['tank_height_mm']};
bushing_H = {dims['bushing_height_mm']};
bushing_pitch = {dims['bushing_spacing_mm']};
rad_W = {dims['radiator_width_mm']};
rad_count = {dims['radiator_banks']};

module hv_bushing(h) {{
    color("LightSlateGray") {{
        cylinder(h = h, r1 = 160, r2 = 85);
        for (z = [200 : 180 : h - 200]) {{
            translate([0, 0, z]) cylinder(h = 45, r1 = 210, r2 = 130);
        }}
    }}
}}

module transformer_assembly() {{
    // Main steel tank
    color("SteelBlue")
        cube([tank_L, tank_W, tank_H], center = false);

    // 3-Phase HV Bushings
    start_x = (tank_L - 2 * bushing_pitch) / 2;
    for (i = [0 : 2]) {{
        translate([start_x + i * bushing_pitch, tank_W * 0.5, tank_H])
            hv_bushing(bushing_H);
    }}

    // Oil Conservator Cylinder
    color("DimGray")
        translate([tank_L * 0.15, tank_W * 0.85, tank_H + 550])
            rotate([0, 90, 0])
                cylinder(h = tank_L * 0.7, r = 420);

    // Detachable Cooling Radiator Banks
    color("Silver") {{
        for (side = [-1, 1]) {{
            x_pos = (side == -1) ? -rad_W : tank_L;
            translate([x_pos, tank_W * 0.15, tank_H * 0.15])
                cube([rad_W, tank_W * 0.7, tank_H * 0.7]);
        }}
    }}
}}

scale([0.001, 0.001, 0.001]) transformer_assembly();
"""


def generate_elevation_svg(dims: dict[str, Any], rfq_ref: str) -> str:
    """Generates a clean 2D engineering elevation SVG blueprint."""
    w, h = 760, 420
    scale = min(420 / dims["total_footprint_length_mm"], 240 / dims["total_height_mm"])
    tank_l = dims["tank_length_mm"] * scale
    tank_h = dims["tank_height_mm"] * scale
    bush_h = dims["bushing_height_mm"] * scale
    rad_w = dims["radiator_width_mm"] * scale

    base_y = 335
    tank_x = (w - tank_l) / 2
    tank_y = base_y - tank_h

    bushing_xs = [tank_x + tank_l * f for f in (0.25, 0.5, 0.75)]
    bushings_svg = ""
    for bx in bushing_xs:
        bushings_svg += (
            f'<polygon points="{bx-10},{tank_y} {bx+10},{tank_y} {bx+4},{tank_y-bush_h} {bx-4},{tank_y-bush_h}" '
            f'fill="#64748b" stroke="#0f172a" stroke-width="1.2"/>'
        )

    shield_note = " + ACOUSTIC CLADDING" if dims["include_acoustic_shield"] else ""
    tank_fill = "#1e3a5f" if dims["include_acoustic_shield"] else "#2563eb"

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">
  <rect width="100%" height="100%" fill="#0f172a"/>
  <rect x="16" y="16" width="{w-32}" height="{h-32}" fill="none" stroke="#334155" stroke-width="1.5"/>
  <text x="32" y="42" fill="#f8fafc" font-family="monospace" font-size="15" font-weight="bold">PARAMETRIC CAD ELEVATION — {rfq_ref}</text>
  <text x="32" y="62" fill="#94a3b8" font-family="monospace" font-size="12">{dims['voltage_kv']:g} kV / {dims['power_mva']:g} MVA{shield_note}</text>
  <!-- Ground Line -->
  <line x1="50" y1="{base_y}" x2="{w-50}" y2="{base_y}" stroke="#475569" stroke-width="2"/>
  <!-- Left & Right Radiator Banks -->
  <rect x="{tank_x - rad_w:.1f}" y="{tank_y + tank_h*0.18:.1f}" width="{rad_w:.1f}" height="{tank_h*0.68:.1f}" fill="#475569" stroke="#cbd5e1" stroke-width="1.2"/>
  <rect x="{tank_x + tank_l:.1f}" y="{tank_y + tank_h*0.18:.1f}" width="{rad_w:.1f}" height="{tank_h*0.68:.1f}" fill="#475569" stroke="#cbd5e1" stroke-width="1.2"/>
  <!-- Main Steel Tank -->
  <rect x="{tank_x:.1f}" y="{tank_y:.1f}" width="{tank_l:.1f}" height="{tank_h:.1f}" fill="{tank_fill}" stroke="#93c5fd" stroke-width="2"/>
  <!-- Conservator Tank -->
  <rect x="{tank_x + tank_l*0.12:.1f}" y="{tank_y - 36:.1f}" width="{tank_l*0.76:.1f}" height="22" rx="10" fill="#94a3b8" stroke="#f8fafc" stroke-width="1"/>
  <!-- 3-Phase HV Bushings -->
  {bushings_svg}
  <!-- Engineering Dimensions Block -->
  <text x="32" y="370" fill="#94a3b8" font-family="monospace" font-size="12">
    Tank: {dims['tank_length_mm']} x {dims['tank_width_mm']} x {dims['tank_height_mm']} mm | Total Height: {dims['total_height_mm']} mm | Est. Transport Weight: {dims['estimated_transport_weight_tons']} t
  </text>
  <text x="32" y="390" fill="#38bdf8" font-family="monospace" font-size="12">
    Total Footprint Length (incl. {dims['radiator_banks']} Radiator Banks): {dims['total_footprint_length_mm']} mm | HV Bushing Height: {dims['bushing_height_mm']} mm
  </text>
</svg>
"""


def generate_parametric_cad_package(
    rfq_ref: str,
    voltage_kv: float,
    power_mva: float,
    include_acoustic_shield: bool = False,
    output_dir: Path = CAD_OUTPUT_DIR,
) -> dict[str, Any]:
    """Creates both OpenSCAD (.scad) and 2D elevation (.svg) files from electrical specs."""
    output_dir.mkdir(parents=True, exist_ok=True)
    dims = compute_transformer_dimensions(voltage_kv, power_mva, include_acoustic_shield)

    safe_ref = "".join(c if c.isalnum() or c in "-_" else "_" for c in rfq_ref)
    scad_path = output_dir / f"{safe_ref}_transformer.scad"
    svg_path = output_dir / f"{safe_ref}_elevation.svg"

    scad_path.write_text(generate_openscad_script(dims, rfq_ref), encoding="utf-8")
    svg_path.write_text(generate_elevation_svg(dims, rfq_ref), encoding="utf-8")

    return {
        "rfq_ref": rfq_ref,
        "dimensions": dims,
        "scad_path": str(scad_path),
        "svg_path": str(svg_path),
    }

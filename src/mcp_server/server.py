"""Model Context Protocol (MCP) Server exposing Doc Hub, PLM, Second Brain & CAD Automation.

Run via:
    python -m src.mcp_server.server

Connect directly from GitHub Copilot, Claude Desktop, or any enterprise MCP host.
"""

from __future__ import annotations

from typing import Any

from src.mcp_server.tools import (
    tool_check_plm_bom,
    tool_generate_parametric_cad,
    tool_query_second_brain,
    tool_search_doc_hub,
)


def create_mcp_server():
    try:
        from fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "FastMCP is not installed. Run `pip install fastmcp` to start the MCP server transport."
        ) from exc

    mcp = FastMCP("industrial-ai-integration-hub")

    @mcp.tool()
    def search_doc_hub(query: str, user_role: str = "tendering_engineer", top_k: int = 5) -> dict[str, Any]:
        """Search approved technical specifications in the centralized Doc Hub with strict RBAC filtering."""
        return tool_search_doc_hub(query=query, user_role=user_role, top_k=top_k)

    @mcp.tool()
    def check_plm_bom(voltage_kv: str, power_mva: float, user_role: str = "tendering_engineer",
                      standard: str | None = None) -> dict[str, Any]:
        """Retrieve the closest released PLM BOM (strict match: voltage, standard family, power), its match
        quality (exact / partial / indicative), obsolete parts with ECO replacements, and cost / lead time
        before and after ECO."""
        return tool_check_plm_bom(voltage_kv=voltage_kv, power_mva=power_mva, user_role=user_role, standard=standard)

    @mcp.tool()
    def query_second_brain(voltage_kv: str, standard: str, user_role: str = "tendering_engineer") -> dict[str, Any]:
        """Query active, non-expired engineering lessons learned and supplier risks from the Enterprise Second Brain."""
        return tool_query_second_brain(voltage_kv=voltage_kv, standard=standard, user_role=user_role)

    @mcp.tool()
    def generate_parametric_cad(
        rfq_ref: str,
        voltage_kv: float,
        power_mva: float,
        include_acoustic_shield: bool = False,
        user_role: str = "engineering_lead",
    ) -> dict[str, Any]:
        """Generate parametric 3D OpenSCAD (.scad) and 2D elevation (.svg) CAD files from RFQ ratings."""
        return tool_generate_parametric_cad(
            rfq_ref=rfq_ref,
            voltage_kv=voltage_kv,
            power_mva=power_mva,
            include_acoustic_shield=include_acoustic_shield,
            user_role=user_role,
        )

    return mcp


if __name__ == "__main__":
    server = create_mcp_server()
    server.run()

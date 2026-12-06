"""Engineering conventions exposed as an MCP resource and a read-only tool."""

from __future__ import annotations

from mcp.types import ToolAnnotations

from .. import __version__
from ..app import mcp
from ..conventions import read_naming_convention, read_tool_request_guide


@mcp.resource(
    "etabs://conventions/naming",
    name="naming_convention",
    title="Structural Member Naming Convention",
    description="Standard prefixes and ETABS modeling rules for columns, beams, slabs, and foundations (C/CX/SC, GB/B/RB/IB/BST/SB, GS/S/PS/RS, F/FS).",
    mime_type="text/markdown",
)
def naming_convention_resource() -> str:
    return read_naming_convention()


def get_naming_convention() -> dict:
    """Return the team's standard structural member naming convention (beams, slabs, columns, foundations).

    Does not require a running ETABS instance. Call this before defining sections or naming
    structural elements so section marks and modeling assumptions match the team's drawings.
    """
    return {
        "resource_uri": "etabs://conventions/naming",
        "disciplines": {
            "A": "Architectural (สถาปัตย์)",
            "S": "Structural (วิศวกรรมโครงสร้าง)",
            "E": "Electrical (ไฟฟ้า)",
            "P": "Plumbing (ประปา)",
            "M": "Mechanical (วิศวกรรมเครื่องกล)",
            "ET": "ETABS",
        },
        "prefixes": {
            "columns": {"C": "RC Column", "CX": "Stair Column", "SC": "Steel Column"},
            "beams": {
                "GB": "Ground Beam",
                "B": "RC Floor Beam",
                "RB": "Roof Beam",
                "IB": "Inverted Beam",
                "BST": "Stair Beam",
                "SB": "Steel Beam",
            },
            "slabs": {
                "GS": "Ground Slab (Slab on Grade)",
                "S": "Cast-in-Place Floor Slab",
                "PS": "Precast Slab (One-Way)",
                "RS": "Roof Slab",
            },
            "foundations": {"F": "Main Footing", "FS": "Stair Footing"},
        },
        "markdown": read_naming_convention(),
    }


mcp.add_tool(
    get_naming_convention,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
)


@mcp.resource(
    "etabs://feedback/tool-request",
    name="tool_request_guide",
    title="Request a New Tool",
    description="How to interview the user and write a tool request (.md) for the etabs-mcp author.",
    mime_type="text/markdown",
)
def tool_request_resource() -> str:
    return read_tool_request_guide()


def get_tool_request_guide() -> dict:
    """Interview guide and template for asking the etabs-mcp author for a new tool.

    Call this when the user wants something no tool can do. Does not need ETABS.
    Interview the user one question at a time as the guide says, then write the
    request as a .md file (or one Markdown code block if you cannot write files)
    and tell the user to send it to the MCP author by chat or email.
    """
    return {
        "server_version": __version__,
        "organization": "Oriental Consultants (Thailand) Co., Ltd. (internal trial)",
        "send_to": "the etabs-mcp author, by chat or email",
        "resource_uri": "etabs://feedback/tool-request",
        "markdown": read_tool_request_guide(),
    }


mcp.add_tool(
    get_tool_request_guide,
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
)

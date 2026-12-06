"""Tests for bundled structural member naming conventions (resource + tool)."""

from __future__ import annotations

import asyncio

from etabs_mcp.app import mcp
from etabs_mcp.conventions import read_naming_convention
from etabs_mcp.tools.conventions import get_naming_convention, naming_convention_resource


def test_read_naming_convention_contains_all_standard_prefixes():
    text = read_naming_convention()
    for token in ("`C`", "`CX`", "`SC`", "`GB`", "`B`", "`RB`", "`IB`", "`BST`", "`SB`", "`GS`", "`S`", "`PS`", "`RS`", "`F`", "`FS`"):
        assert token in text, f"Missing prefix {token} in naming.md"
    assert "`RBE`" not in text


def test_get_naming_convention_tool_runs_without_etabs():
    result = get_naming_convention()
    assert result["resource_uri"] == "etabs://conventions/naming"
    assert set(result["disciplines"]) == {"A", "S", "E", "P", "M", "ET"}
    assert set(result["prefixes"]["columns"]) == {"C", "CX", "SC"}
    assert set(result["prefixes"]["beams"]) == {"GB", "B", "RB", "IB", "BST", "SB"}
    assert set(result["prefixes"]["slabs"]) == {"GS", "S", "PS", "RS"}
    assert set(result["prefixes"]["foundations"]) == {"F", "FS"}
    assert result["markdown"] == read_naming_convention()


def test_naming_convention_registered_as_mcp_tool_and_resource():
    tools = asyncio.run(mcp.list_tools())
    tool_map = {t.name: t for t in tools}
    assert "get_naming_convention" in tool_map
    assert tool_map["get_naming_convention"].annotations.readOnlyHint is True
    assert tool_map["get_naming_convention"].annotations.destructiveHint is False

    resources = asyncio.run(mcp.list_resources())
    uris = {str(r.uri) for r in resources}
    assert "etabs://conventions/naming" in uris
    assert naming_convention_resource() == read_naming_convention()
    assert "get_naming_convention" in (mcp.instructions or "")
    assert "etabs://conventions/naming" in (mcp.instructions or "")

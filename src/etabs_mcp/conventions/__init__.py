"""Team engineering conventions bundled with etabs-mcp."""

from __future__ import annotations

from importlib import resources


def read_naming_convention() -> str:
    """Return the bundled structural member naming convention (Markdown)."""
    return resources.files(__package__).joinpath("naming.md").read_text(encoding="utf-8")


def read_tool_request_guide() -> str:
    """Return the bundled interview guide and template for requesting a new tool (Markdown)."""
    return resources.files(__package__).joinpath("tool_request.md").read_text(encoding="utf-8")

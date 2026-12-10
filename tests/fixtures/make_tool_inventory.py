"""Collect the registered MCP tools (name, inputSchema, annotations) per env mode.

Used by tests/test_tool_inventory.py. Run by hand only when the tool surface is
changed on purpose, then note the change in HANDOFF.md:

    uv run --no-sync python tests/fixtures/make_tool_inventory.py

Each mode runs in a fresh subprocess because tool registration reads the
environment at import time.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

VERSION = "0.2.1"
FIXTURE = Path(__file__).with_name(f"tool_inventory_v{VERSION}.json")

MODES: dict[str, dict[str, str]] = {
    "default": {},
    "read_only": {"ETABS_MCP_READ_ONLY": "1"},
    "allow_script": {"ETABS_MCP_ALLOW_SCRIPT": "1"},
    "read_only_and_allow_script": {"ETABS_MCP_READ_ONLY": "1", "ETABS_MCP_ALLOW_SCRIPT": "1"},
    "no_export": {"ETABS_MCP_NO_EXPORT": "1"},
    "read_only_and_no_export": {"ETABS_MCP_READ_ONLY": "1", "ETABS_MCP_NO_EXPORT": "1"},
}

_CODE = """
import asyncio, json, sys
from etabs_mcp import server
tools = asyncio.run(server.mcp.list_tools())
rows = []
for t in sorted(tools, key=lambda t: t.name):
    ann = t.annotations.model_dump(exclude_none=True) if t.annotations else None
    rows.append({"name": t.name, "inputSchema": t.inputSchema, "annotations": ann})
sys.stdout.write(json.dumps(rows, sort_keys=True))
"""


def collect(mode: str) -> list[dict]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ETABS_MCP_")}
    env.update(MODES[mode])
    out = subprocess.run([sys.executable, "-c", _CODE], env=env, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def build() -> dict:
    modes = {mode: collect(mode) for mode in MODES}
    return {
        "version": VERSION,
        "note": "Phase 1 tool surface with 3-axis permissions (modifies_model/touches_gui/writes_disk), 4 ToolAnnotations fields, ETABS_MCP_NO_EXPORT mode, and the OAPI tools search_oapi/describe_oapi/call_oapi (v0.2.1). Regenerate only on purpose.",
        "counts": {mode: len(rows) for mode, rows in modes.items()},
        "modes": modes,
    }


if __name__ == "__main__":
    data = build()
    FIXTURE.write_text(
        json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    sys.stdout.write(f"wrote {FIXTURE.name}: {data['counts']}\n")

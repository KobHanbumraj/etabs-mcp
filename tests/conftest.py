"""Keep every test's oplog, metrics and backups out of the real %LOCALAPPDATA%/etabs-mcp.

Without this, tests that call real `@tool` wrappers (e.g. test_stuck_read.py) append
fake tool calls to the user's metrics log and skew `etabs-mcp run metrics-summary`.
Individual tests may still override ETABS_MCP_STATE_DIR with monkeypatch.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("ETABS_MCP_STATE_DIR", str(tmp_path_factory.mktemp("etabs-mcp-state")))

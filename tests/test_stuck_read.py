"""A stuck tool call must not block get_context (Gemini live test, 2026-12-06).

Drives the server through a real in-memory MCP client session, so request
concurrency in the MCP SDK is part of what is tested.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import threading
import time

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from etabs_mcp import app
from etabs_mcp.app import _EtabsFastMCP, tool
from etabs_mcp.etabs_client import diagnostics, session, worker
from etabs_mcp.tools import session as session_tools


def _wait_worker_idle(timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while worker.is_busy() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not worker.is_busy(), f"worker still busy after {timeout_s}s: {worker.busy_info()}"


@pytest.fixture
def stuck_server(monkeypatch):
    """A temp server with get_context and a read tool that blocks until released."""
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")
    monkeypatch.setenv("ETABS_MCP_CONTEXT_TIMEOUT_S", "0.3")
    monkeypatch.delenv("ETABS_MCP_READ_TIMEOUT_S", raising=False)
    monkeypatch.setattr(diagnostics, "enumerate_etabs_processes", lambda: [])
    monkeypatch.setattr(diagnostics, "find_modal_dialogs", lambda _pid: [])
    session.clear_pin()
    _wait_worker_idle()

    temp_mcp = _EtabsFastMCP("test-stuck")
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", {})
    started = threading.Event()
    release = threading.Event()

    @tool()
    def stuck_read() -> dict:
        started.set()
        release.wait(timeout=10.0)
        return {"done": True}

    temp_mcp.add_tool(session_tools.get_context)
    try:
        yield temp_mcp, started, release
    finally:
        release.set()
        _wait_worker_idle()
        session.clear_pin()


def _payload(result) -> dict:
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


async def _wait_started(started: threading.Event) -> None:
    assert await asyncio.to_thread(started.wait, 5.0), "stuck_read never started on the worker"


def test_get_context_answers_while_another_call_is_stuck(stuck_server):
    temp_mcp, started, release = stuck_server

    async def main():
        async with create_connected_server_and_client_session(temp_mcp._mcp_server) as client:
            stuck = asyncio.create_task(client.call_tool("stuck_read", {}))
            await _wait_started(started)

            t0 = time.monotonic()
            ctx = _payload(await client.call_tool("get_context", {}))
            assert time.monotonic() - t0 < 3.0
            assert ctx["worker_busy"] is True
            assert ctx["diagnostics"]["worker"]["operation"].endswith("stuck_read")

            release.set()
            assert _payload(await stuck) == {"done": True}

    asyncio.run(main())


def test_get_context_answers_after_client_gave_up_on_stuck_call(stuck_server):
    """What Antigravity did: its 3-minute limit expired on the stuck call, then it asked get_context."""
    temp_mcp, started, release = stuck_server

    async def main():
        async with create_connected_server_and_client_session(temp_mcp._mcp_server) as client:
            with pytest.raises(Exception):
                await client.call_tool("stuck_read", {}, read_timeout_seconds=timedelta(seconds=0.5))
            assert started.is_set()
            assert worker.is_busy()

            t0 = time.monotonic()
            ctx = _payload(await client.call_tool("get_context", {}))
            assert time.monotonic() - t0 < 3.0
            assert ctx["worker_busy"] is True
            release.set()

    asyncio.run(main())


def test_read_tool_watchdog_returns_timeout_error_and_write_tool_is_not_limited(stuck_server, monkeypatch):
    temp_mcp, started, release = stuck_server
    monkeypatch.setenv("ETABS_MCP_READ_TIMEOUT_S", "0.3")
    write_started = threading.Event()
    write_release = threading.Event()

    @tool(modifies_model=True)
    def slow_write() -> dict:
        write_started.set()
        write_release.wait(timeout=10.0)
        return {"written": True}

    async def main():
        async with create_connected_server_and_client_session(temp_mcp._mcp_server) as client:
            t0 = time.monotonic()
            res = await client.call_tool("stuck_read", {})
            assert time.monotonic() - t0 < 3.0
            assert res.isError
            assert "did not finish within" in res.content[0].text
            assert worker.busy_info()["timed_out"] is True
            release.set()
            await asyncio.to_thread(_wait_worker_idle)

            write = asyncio.create_task(client.call_tool("slow_write", {}))
            assert await asyncio.to_thread(write_started.wait, 5.0)
            await asyncio.sleep(0.6)  # twice the read limit: a write call must still be running
            assert not write.done()
            write_release.set()
            assert _payload(await write) == {"written": True}

    try:
        asyncio.run(main())
    finally:
        write_release.set()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", 150.0), ("30", 30.0), ("0", None), ("off", None), ("abc", 150.0), ("-5", 150.0), ("inf", 150.0)],
)
def test_read_timeout_env(monkeypatch, raw, expected):
    monkeypatch.setenv("ETABS_MCP_READ_TIMEOUT_S", raw)
    assert app.read_timeout_s() == expected

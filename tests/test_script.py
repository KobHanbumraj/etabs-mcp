"""Unit tests for run_python_script (no ETABS needed)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from etabs_mcp.tools.script import _execute_python


def _registered(**flags: str) -> dict:
    """Tool annotations as seen by a fresh server started with the given env flags."""
    code = (
        "import asyncio, json\nfrom etabs_mcp import server\n"
        "print(json.dumps({t.name: [t.annotations.readOnlyHint, t.annotations.destructiveHint]"
        " for t in asyncio.run(server.mcp.list_tools())}))"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("ETABS_MCP_READ_ONLY", "ETABS_MCP_ALLOW_SCRIPT")}
    env.update(flags)
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_script_tool_is_off_by_default():
    tools = _registered()
    assert "get_status" in tools
    assert "run_python_script" not in tools


def test_script_tool_can_be_enabled():
    assert _registered(ETABS_MCP_ALLOW_SCRIPT="1")["run_python_script"] == [False, True]


def test_read_only_hides_script_even_when_allowed():
    tools = _registered(ETABS_MCP_ALLOW_SCRIPT="1", ETABS_MCP_READ_ONLY="1")
    assert "get_status" in tools
    assert "run_python_script" not in tools


def test_execute_python_captures_stdout_result_and_restores_sys(tmp_path):
    orig_argv = list(sys.argv)
    orig_path = list(sys.path)
    out = _execute_python(
        'import sys\nprint("hello", sys.argv[1])\nresult = {"val": injected * 2}\n',
        filename="<test>",
        script_dir=str(tmp_path),
        args=["arg1"],
        globals_extra={"injected": 21},
    )
    assert out["ok"] is True
    assert out["exit_code"] == 0
    assert out["stdout"].strip() == "hello arg1"
    assert out["result"] == {"val": 42}
    assert sys.argv == orig_argv
    assert sys.path == orig_path


def test_execute_python_handles_errors_and_system_exit():
    err = _execute_python("print('before')\nraise ValueError('boom')\n", filename="<err>", script_dir=None, args=None, globals_extra={})
    assert err["ok"] is False
    assert "boom" in err["error"]
    assert "before" in err["stdout"]
    assert "ValueError" in err["traceback"]

    ok_exit = _execute_python("raise SystemExit(0)", filename="<ok>", script_dir=None, args=None, globals_extra={})
    assert ok_exit["ok"] is True
    assert ok_exit["exit_code"] == 0

    bad_exit = _execute_python("raise SystemExit(2)", filename="<bad>", script_dir=None, args=None, globals_extra={})
    assert bad_exit["ok"] is False
    assert bad_exit["exit_code"] == 2


def test_execute_python_isolates_stdin_and_truncates_large_result():
    orig_stdin = sys.stdin
    eof = _execute_python("input('prompt: ')", filename="<stdin>", script_dir=None, args=None, globals_extra={})
    assert eof["ok"] is False
    assert "EOFError" in eof["error"]
    assert sys.stdin is orig_stdin

    big = _execute_python("result = {'data': 'x' * 60000}", filename="<big>", script_dir=None, args=None, globals_extra={})
    assert big["ok"] is True
    assert isinstance(big["result"], str)
    assert "[truncated" in big["result"]

"""Tests that need neither ETABS nor a licence."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest
from mcp.types import ImageContent, TextContent

from etabs_mcp import app, com, server  # noqa: F401
from etabs_mcp.app import (
    UNITS_EXEMPT_TOOLS,
    ToolAxes,
    _EtabsFastMCP,
    check_units_metadata,
    columns,
    get_tool_axes,
    has_units_metadata,
    mcp,
    no_export,
    page,
    read_only,
    registered_axes,
    strict_units,
    tool,
)
from etabs_mcp.etabs_client import metrics as client_metrics
from etabs_mcp.etabs_client.errors import ComTimeoutError
from etabs_mcp.etabs_client.results import WaitStatus
from etabs_mcp.tools.query import split_table


def _list_tools_in_subprocess(**env_overrides: str) -> dict[str, dict]:
    """Import `etabs_mcp.server` in a clean subprocess with the given ETABS_MCP_* flags."""
    code = (
        "import asyncio, json\n"
        "from etabs_mcp import server\n"
        "out = {\n"
        "    t.name: (t.annotations.model_dump(exclude_none=True) if t.annotations else None)\n"
        "    for t in asyncio.run(server.mcp.list_tools())\n"
        "}\n"
        "print(json.dumps(out, sort_keys=True))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("ETABS_MCP_")}
    env.update(env_overrides)
    stdout = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    return json.loads(stdout)


def test_check_returns_outputs_and_raises():
    assert com.check([1, "a", 0], "x") == [1, "a"]
    assert com.check(0, "x") == []
    with pytest.raises(com.EtabsError):
        com.check([None, 1], "x")


def test_helpers():
    assert page(list(range(5)), 2, 0)["next_offset"] == 2
    assert page(list(range(5)), 2, 4)["next_offset"] is None
    assert columns(a=("x", "y"), b=(1, 2)) == [{"a": "x", "b": 1}, {"a": "y", "b": 2}]
    assert split_table(["A", "B"], 2, ["1", "2", "3", "4"]) == [{"A": "1", "B": "2"}, {"A": "3", "B": "4"}]


def test_tools_are_registered_with_schemas():
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    expected = {
        "get_context",
        "get_status",
        "list_objects",
        "table_fields",
        "get_table",
        "set_grids_stories",
        "define_properties",
        "add_frames",
        "delete_objects",
        "assign_object_properties",
        "add_load_combos",
        "audit_model",
        "preview_model_changes",
        "run_analysis",
        "get_results",
        "run_concrete_design",
        "get_design_summary",
    }
    assert expected <= set(tools)
    assert tools["get_status"].annotations.readOnlyHint is True
    assert tools["audit_model"].annotations.readOnlyHint is True
    assert tools["preview_model_changes"].annotations.readOnlyHint is True
    assert tools["table_fields"].annotations.readOnlyHint is True
    assert tools["get_design_summary"].annotations.readOnlyHint is True
    assert tools["unlock_model"].annotations.destructiveHint is True
    assert tools["delete_objects"].annotations.destructiveHint is True
    assert tools["set_grids_stories"].annotations.destructiveHint is True
    assert "frames" in tools["add_frames"].inputSchema["properties"]
    # Legacy split tools were consolidated into list_objects / get_results / define_properties
    for removed in ("list_frames", "list_areas", "list_points", "get_base_reactions", "define_rectangular_section"):
        assert removed not in tools


def test_all_tools_have_four_annotations_and_corrected_labels():
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    axes_map = registered_axes()
    assert set(axes_map) == set(tools)

    for name, t in tools.items():
        ann = t.annotations
        assert ann is not None, name
        dumped = ann.model_dump(exclude_none=True)
        assert set(dumped) == {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}, name
        assert dumped["openWorldHint"] is False, name
        assert get_tool_axes(name) == axes_map[name]

    # Pure read-only tools: R=True, D=False, I=True, OW=False
    for name in (
        "get_context",
        "get_status",
        "get_naming_convention",
        "get_stories",
        "list_objects",
        "list_properties",
        "list_loads",
        "get_selection",
        "list_tables",
        "table_fields",
        "audit_model",
        "preview_model_changes",
        "get_case_status",
        "get_results",
        "get_design_summary",
    ):
        ann = tools[name].annotations
        assert (ann.readOnlyHint, ann.destructiveHint, ann.idempotentHint, ann.openWorldHint) == (
            True,
            False,
            True,
            False,
        ), name
        axes = get_tool_axes(name)
        assert axes is not None and axes.read_only is True

    # touches_gui-only tools (corrected from readOnly=True in v0.1.0).
    # capture_etabs_view refreshes/restores the window and can save a PNG (save_path).
    for name in ("select_frames", "get_table", "set_etabs_view", "display_etabs_results", "capture_etabs_view"):
        ann = tools[name].annotations
        assert (ann.readOnlyHint, ann.destructiveHint, ann.idempotentHint, ann.openWorldHint) == (
            False,
            False,
            True,
            False,
        ), name
        axes = get_tool_axes(name)
        assert axes == ToolAxes(
            modifies_model=False,
            touches_gui=True,
            writes_disk=False,
            destructive=False,
            idempotent=True,
        ), name

    # touches_gui + writes_disk tools (overwrite=True supported -> destructiveHint=True)
    for name in ("export_model", "capture_report_pack"):
        ann = tools[name].annotations
        assert (ann.readOnlyHint, ann.destructiveHint, ann.idempotentHint, ann.openWorldHint) == (
            False,
            True,
            False,
            False,
        ), name
        axes = get_tool_axes(name)
        assert axes == ToolAxes(
            modifies_model=False,
            touches_gui=True,
            writes_disk=True,
            destructive=True,
            idempotent=False,
        ), name

    # run_analysis & run_concrete_design: modifies_model + destructive (corrected from D=False)
    for name in ("run_analysis", "run_concrete_design"):
        ann = tools[name].annotations
        assert (ann.readOnlyHint, ann.destructiveHint, ann.idempotentHint, ann.openWorldHint) == (
            False,
            True,
            False,
            False,
        ), name
        axes = get_tool_axes(name)
        assert axes == ToolAxes(
            modifies_model=True,
            touches_gui=False,
            writes_disk=False,
            destructive=True,
            idempotent=False,
        ), name

    # Idempotent vs non-idempotent model-modifying tools
    for name in (
        "start_etabs",
        "unlock_model",
        "assign_frame_section",
        "set_restraints",
        "configure_lateral_and_mass",
        "set_concrete_design_options",
    ):
        assert tools[name].annotations.idempotentHint is True, name
        assert get_tool_axes(name).modifies_model is True, name
    for name in ("add_frames", "add_areas", "delete_objects", "edit_geometry", "save_model", "define_properties"):
        assert tools[name].annotations.idempotentHint is False, name
        assert get_tool_axes(name).modifies_model is True, name


def test_read_only_mode_hides_writing_tools():
    ro_tools = _list_tools_in_subprocess(ETABS_MCP_READ_ONLY="1")
    assert len(ro_tools) == 26  # 1E-d: + get_context, + get_tool_request_guide; 1H: + search/describe/call_oapi

    # Pure read-only + touches_gui + writes_disk tools are kept in READ_ONLY mode (plan v3, 2.4.1)
    for kept in (
        "get_context",
        "get_status",
        "get_naming_convention",
        "list_objects",
        "table_fields",
        "audit_model",
        "preview_model_changes",
        "get_results",
        "get_design_summary",
        "capture_etabs_view",
        "select_frames",
        "get_table",
        "set_etabs_view",
        "display_etabs_results",
        "export_model",
        "capture_report_pack",
        "search_oapi",
        "describe_oapi",
        "call_oapi",
    ):
        assert kept in ro_tools, kept

    # All modifies_model tools are hidden
    for hidden in (
        "start_etabs",
        "open_model",
        "new_grid_model",
        "add_frames",
        "add_areas",
        "save_model",
        "run_analysis",
        "unlock_model",
        "set_grids_stories",
        "define_properties",
        "delete_objects",
        "assign_object_properties",
        "add_load_combos",
        "set_concrete_design_options",
        "run_concrete_design",
        "run_python_script",
    ):
        assert hidden not in ro_tools, hidden

    # run_python_script stays hidden in READ_ONLY even when ALLOW_SCRIPT=1
    ro_and_script = _list_tools_in_subprocess(ETABS_MCP_READ_ONLY="1", ETABS_MCP_ALLOW_SCRIPT="1")
    assert "run_python_script" not in ro_and_script
    assert set(ro_and_script) == set(ro_tools)


def test_no_export_mode_hides_writes_disk_tools():
    no_exp = _list_tools_in_subprocess(ETABS_MCP_NO_EXPORT="1")
    assert len(no_exp) == 48  # 1E-d: + get_context, + get_tool_request_guide; 1H: + search/describe/call_oapi
    for hidden in ("export_model", "capture_report_pack"):
        assert hidden not in no_exp
    for kept in (
        "get_status",
        "select_frames",
        "get_table",
        "set_etabs_view",
        "display_etabs_results",
        "capture_etabs_view",
        "save_model",
        "add_frames",
        "run_analysis",
    ):
        assert kept in no_exp

    ro_no_exp = _list_tools_in_subprocess(ETABS_MCP_READ_ONLY="1", ETABS_MCP_NO_EXPORT="1")
    assert len(ro_no_exp) == 24  # 1E-d: + get_context, + get_tool_request_guide
    for hidden in ("export_model", "capture_report_pack", "save_model", "add_frames", "run_analysis"):
        assert hidden not in ro_no_exp
    for kept in (
        "get_status",
        "get_naming_convention",
        "capture_etabs_view",
        "select_frames",
        "get_table",
        "set_etabs_view",
        "display_etabs_results",
    ):
        assert kept in ro_no_exp


def test_env_flag_helpers(monkeypatch):
    monkeypatch.delenv("ETABS_MCP_READ_ONLY", raising=False)
    monkeypatch.delenv("ETABS_MCP_NO_EXPORT", raising=False)
    monkeypatch.delenv("ETABS_MCP_STRICT_UNITS", raising=False)
    assert read_only() is False
    assert no_export() is False
    assert strict_units() is False

    monkeypatch.setenv("ETABS_MCP_READ_ONLY", "true")
    monkeypatch.setenv("ETABS_MCP_NO_EXPORT", "YES")
    monkeypatch.setenv("ETABS_MCP_STRICT_UNITS", "1")
    assert read_only() is True
    assert no_export() is True
    assert strict_units() is True

    monkeypatch.setenv("ETABS_MCP_READ_ONLY", "0")
    monkeypatch.setenv("ETABS_MCP_NO_EXPORT", "false")
    assert read_only() is False
    assert no_export() is False


def test_explicit_three_axis_kwargs_and_precedence(monkeypatch):
    temp_mcp = _EtabsFastMCP("test-axes")
    temp_axes: dict[str, ToolAxes] = {}
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", temp_axes)
    monkeypatch.delenv("ETABS_MCP_READ_ONLY", raising=False)
    monkeypatch.delenv("ETABS_MCP_NO_EXPORT", raising=False)
    monkeypatch.delenv("ETABS_MCP_CUSTOM_OPT", raising=False)

    @tool()
    def pure_read() -> dict:
        return {}

    @tool(touches_gui=True, idempotent=True)
    def gui_only() -> dict:
        return {}

    @tool(writes_disk=True)
    def disk_additive() -> dict:
        return {}

    @tool(writes_disk=True, destructive=True)
    def disk_overwrite() -> dict:
        return {}

    @tool(writes=True)
    def legacy_writes_alias() -> dict:
        return {}

    # Explicit 3-axis kwargs MUST take precedence over transitional policy map and `writes` alias
    @tool(modifies_model=False, touches_gui=False, writes_disk=True, writes=True, destructive=False, idempotent=True)
    def export_model() -> dict:
        return {}

    @tool(modifies_model=True, destructive=True, opt_in="ETABS_MCP_CUSTOM_OPT")
    def opt_in_tool() -> dict:
        return {}

    tools = {t.name: t for t in asyncio.run(temp_mcp.list_tools())}
    assert "opt_in_tool" not in tools
    assert set(tools) == {
        "pure_read",
        "gui_only",
        "disk_additive",
        "disk_overwrite",
        "legacy_writes_alias",
        "export_model",
    }

    assert tools["pure_read"].annotations.model_dump(exclude_none=True) == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools["gui_only"].annotations.model_dump(exclude_none=True) == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert tools["disk_additive"].annotations.model_dump(exclude_none=True) == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }
    assert tools["disk_overwrite"].annotations.model_dump(exclude_none=True) == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }
    assert temp_axes["legacy_writes_alias"].modifies_model is True
    assert temp_axes["export_model"] == ToolAxes(
        modifies_model=False,
        touches_gui=False,
        writes_disk=True,
        destructive=False,
        idempotent=True,
    )

    # Re-register under READ_ONLY=1 + NO_EXPORT=1 + CUSTOM_OPT=1
    temp_mcp2 = _EtabsFastMCP("test-axes-ro")
    temp_axes2: dict[str, ToolAxes] = {}
    monkeypatch.setattr(app, "mcp", temp_mcp2)
    monkeypatch.setattr(app, "_REGISTERED_AXES", temp_axes2)
    monkeypatch.setenv("ETABS_MCP_READ_ONLY", "1")
    monkeypatch.setenv("ETABS_MCP_NO_EXPORT", "1")
    monkeypatch.setenv("ETABS_MCP_CUSTOM_OPT", "1")

    tool()(pure_read)
    tool(touches_gui=True, idempotent=True)(gui_only)
    tool(writes_disk=True)(disk_additive)
    tool(writes=True)(legacy_writes_alias)
    tool(modifies_model=True, opt_in="ETABS_MCP_CUSTOM_OPT")(opt_in_tool)

    names2 = {t.name for t in asyncio.run(temp_mcp2.list_tools())}
    assert names2 == {"pure_read", "gui_only"}
    assert set(temp_axes2) == names2


def test_metrics_wrapper_records_success_timeout_error_and_non_json(monkeypatch):
    temp_mcp = _EtabsFastMCP("test-metrics")
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", {})

    async def fake_run_com(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(app, "run_com", fake_run_com)
    monkeypatch.setattr(
        app, "run_com_timed", lambda fn, args=(), kwargs=None, **_kw: fake_run_com(fn, *args, **(kwargs or {}))
    )

    recorded: list[dict] = []

    def fake_record(tool_name, **kwargs):
        recorded.append({"tool": tool_name, **kwargs})

    monkeypatch.setattr(client_metrics, "record", fake_record)

    @tool()
    def ok_thai() -> dict:
        return {"msg": "สวัสดี", "operation_id": "op-42"}

    @tool()
    def ok_non_str_op() -> dict:
        return {"operation_id": 123, "val": 1}

    @tool()
    def ok_blocks():
        return [
            ImageContent(type="image", data="AAAA", mimeType="image/png"),
            TextContent(type="text", text='{"ok":true}'),
        ]

    class BinaryImage:
        def __init__(self, data: bytes):
            self.data = data

    @tool()
    def ok_binary_wrapper():
        return BinaryImage(b"\x89PNG\r\n\x1a\n" + b"0" * 100)

    class BrokenRepr:
        def __str__(self):
            raise RuntimeError("str failed")

        def __repr__(self):
            raise RuntimeError("repr failed")

    @tool()
    def ok_unserializable():
        return BrokenRepr()

    @tool()
    def fail_timeout() -> dict:
        raise ComTimeoutError("run_analysis", 60, operation_id="op-timeout-1")

    @tool()
    def fail_secret_path() -> dict:
        raise ValueError(r"Secret path C:\Confidential\TowerA.EDB failed")

    # 1. Success with UTF-8 Thai text + operation_id
    asyncio.run(temp_mcp.call_tool("ok_thai", {}))
    rec = recorded[-1]
    assert rec["tool"] == "ok_thai"
    assert rec["duration_s"] >= 0.0
    assert rec["wait_status"] is WaitStatus.COMPLETED
    assert rec["error_type"] is None
    assert rec["response_bytes"] > rec["response_chars"] > 0
    assert rec["operation_id"] == "op-42"

    # 2. Non-str operation_id is ignored
    asyncio.run(temp_mcp.call_tool("ok_non_str_op", {}))
    assert recorded[-1]["operation_id"] is None

    # 3. MCP ImageContent + TextContent list (like capture_etabs_view)
    asyncio.run(temp_mcp.call_tool("ok_blocks", {}))
    rec = recorded[-1]
    assert rec["wait_status"] is WaitStatus.COMPLETED
    assert rec["error_type"] is None
    assert rec["response_bytes"] > 0 and rec["response_chars"] > 0

    # 4. Binary .data object (like fastmcp.Image) — call wrapped fn directly via tool manager
    res_bin = asyncio.run(temp_mcp._tool_manager.get_tool("ok_binary_wrapper").fn())
    assert isinstance(res_bin, BinaryImage)
    assert recorded[-1]["response_bytes"] == 108
    assert recorded[-1]["response_chars"] == 108

    # 5. Pathological non-JSON object whose __str__ and __repr__ both fail
    res_bad = asyncio.run(temp_mcp._tool_manager.get_tool("ok_unserializable").fn())
    assert isinstance(res_bad, BrokenRepr)
    assert recorded[-1]["wait_status"] is WaitStatus.COMPLETED
    assert recorded[-1]["response_bytes"] == 0 and recorded[-1]["response_chars"] == 0

    # 6. ComTimeoutError -> WaitStatus.TIMEOUT, error_type class name, operation_id preserved, original re-raised
    with pytest.raises(ComTimeoutError) as exc_info:
        asyncio.run(temp_mcp._tool_manager.get_tool("fail_timeout").fn())
    assert exc_info.value.operation_id == "op-timeout-1"
    rec = recorded[-1]
    assert rec["tool"] == "fail_timeout"
    assert rec["wait_status"] is WaitStatus.TIMEOUT
    assert rec["error_type"] == "ComTimeoutError"
    assert rec["response_bytes"] == 0 and rec["response_chars"] == 0
    assert rec["operation_id"] == "op-timeout-1"

    # 7. Generic error -> WaitStatus.COMPLETED, class name ONLY (no raw message or path)
    with pytest.raises(ValueError, match="TowerA.EDB"):
        asyncio.run(temp_mcp._tool_manager.get_tool("fail_secret_path").fn())
    rec = recorded[-1]
    assert rec["tool"] == "fail_secret_path"
    assert rec["wait_status"] is WaitStatus.COMPLETED
    assert rec["error_type"] == "ValueError"
    assert "TowerA" not in str(rec)
    assert rec["response_bytes"] == 0 and rec["response_chars"] == 0
    assert rec["operation_id"] is None

    # 8. Direct mcp.add_tool (like get_naming_convention) records metrics without touching run_com
    def offline_tool() -> dict:
        return {"ok": True}

    temp_mcp.add_tool(offline_tool)
    asyncio.run(temp_mcp.call_tool("offline_tool", {}))
    rec = recorded[-1]
    assert rec["tool"] == "offline_tool"
    assert rec["wait_status"] is WaitStatus.COMPLETED
    assert rec["error_type"] is None
    assert rec["response_bytes"] > 0


def test_metrics_failures_never_break_tool_calls_or_mask_errors(monkeypatch):
    temp_mcp = _EtabsFastMCP("test-metrics-resilience")
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", {})

    async def fake_run_com(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(app, "run_com", fake_run_com)
    monkeypatch.setattr(
        app, "run_com_timed", lambda fn, args=(), kwargs=None, **_kw: fake_run_com(fn, *args, **(kwargs or {}))
    )

    @tool()
    def sample_ok() -> dict:
        return {"answer": 42}

    @tool()
    def sample_boom() -> dict:
        raise RuntimeError("real tool error")

    ok_fn = temp_mcp._tool_manager.get_tool("sample_ok").fn
    boom_fn = temp_mcp._tool_manager.get_tool("sample_boom").fn

    # 1. With real stub (NotImplementedError) on branch ccbb53a
    assert asyncio.run(ok_fn()) == {"answer": 42}
    with pytest.raises(RuntimeError, match="real tool error"):
        asyncio.run(boom_fn())

    # 2. With arbitrary OSError from metrics.record
    def broken_record(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(client_metrics, "record", broken_record)
    assert asyncio.run(ok_fn()) == {"answer": 42}
    with pytest.raises(RuntimeError, match="real tool error"):
        asyncio.run(boom_fn())


def test_units_metadata_helpers_and_strict_opt_in(monkeypatch):
    valid = {
        "result_units": {"force": "kN", "length": "m", "temperature": "C"},
        "model_present_units": {"force": "tonf", "length": "m", "temperature": "C"},
        "value": 10.0,
    }
    offline_nulls = {"result_units": None, "model_present_units": None, "markdown": "..."}
    missing_one = {"result_units": None}
    missing_both = {"ok": True}

    assert has_units_metadata(valid) is True
    assert has_units_metadata(offline_nulls) is True
    assert has_units_metadata(missing_one) is False
    assert has_units_metadata(missing_both) is False
    assert has_units_metadata(["a", "b"]) is False
    assert has_units_metadata(None) is False

    # check_units_metadata: valid and offline None values pass
    assert check_units_metadata("get_status", valid, strict=True) is True
    assert check_units_metadata("get_naming_convention", offline_nulls, strict=True) is True

    # Missing keys: False in non-strict, ValueError in strict
    assert check_units_metadata("get_status", missing_one, strict=False) is False
    with pytest.raises(ValueError, match="model_present_units"):
        check_units_metadata("get_status", missing_one, strict=True)
    with pytest.raises(ValueError, match="result_units, model_present_units"):
        check_units_metadata("get_status", missing_both, strict=True)

    # Non-dict return: exempt tools pass even in strict mode; non-exempt fail
    assert UNITS_EXEMPT_TOOLS == frozenset({"get_case_status", "get_selection", "list_tables", "capture_etabs_view"})
    for exempt in UNITS_EXEMPT_TOOLS:
        assert check_units_metadata(exempt, [{"item": 1}], strict=True) is True
    assert check_units_metadata("get_status", [{"item": 1}], strict=False) is False
    with pytest.raises(ValueError, match="instead of a dict"):
        check_units_metadata("get_status", [{"item": 1}], strict=True)

    # Runtime opt-in via ETABS_MCP_STRICT_UNITS=1
    temp_mcp = _EtabsFastMCP("test-strict-units")
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", {})

    async def fake_run_com(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(app, "run_com", fake_run_com)
    monkeypatch.setattr(
        app, "run_com_timed", lambda fn, args=(), kwargs=None, **_kw: fake_run_com(fn, *args, **(kwargs or {}))
    )

    @tool()
    def legacy_dict_tool() -> dict:
        return {"ok": True}

    @tool()
    def compliant_dict_tool() -> dict:
        return {"ok": True, "result_units": None, "model_present_units": None}

    @tool()
    def list_tables() -> list:
        return [{"key": "T1"}]

    legacy_fn = temp_mcp._tool_manager.get_tool("legacy_dict_tool").fn
    compliant_fn = temp_mcp._tool_manager.get_tool("compliant_dict_tool").fn
    exempt_fn = temp_mcp._tool_manager.get_tool("list_tables").fn

    monkeypatch.delenv("ETABS_MCP_STRICT_UNITS", raising=False)
    assert asyncio.run(legacy_fn()) == {"ok": True}

    monkeypatch.setenv("ETABS_MCP_STRICT_UNITS", "1")
    with pytest.raises(ValueError, match="missing units metadata"):
        asyncio.run(legacy_fn())
    assert asyncio.run(compliant_fn()) == {"ok": True, "result_units": None, "model_present_units": None}
    assert asyncio.run(exempt_fn()) == [{"key": "T1"}]


@pytest.mark.parametrize(
    "axes_kwargs",
    [{"modifies_model": True}, {"writes": True}, {"touches_gui": True}, {"writes_disk": True}],
)
def test_strict_units_never_raises_after_side_effect_tool_ran(monkeypatch, axes_kwargs):
    """The tool already changed the model/GUI/disk: report missing units, do not fail the call."""
    temp_mcp = _EtabsFastMCP("test-strict-units-side-effects")
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", {})
    monkeypatch.delenv("ETABS_MCP_READ_ONLY", raising=False)
    monkeypatch.delenv("ETABS_MCP_NO_EXPORT", raising=False)
    calls: list[str] = []

    async def fake_run_com(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(app, "run_com", fake_run_com)
    monkeypatch.setattr(
        app, "run_com_timed", lambda fn, args=(), kwargs=None, **_kw: fake_run_com(fn, *args, **(kwargs or {}))
    )

    @tool(**axes_kwargs)
    def side_effect_dict_tool() -> dict:
        calls.append("ran")
        return {"done": 3}

    @tool(**axes_kwargs)
    def side_effect_list_tool() -> list:
        calls.append("ran")
        return [1, 2]

    dict_fn = temp_mcp._tool_manager.get_tool("side_effect_dict_tool").fn
    list_fn = temp_mcp._tool_manager.get_tool("side_effect_list_tool").fn

    monkeypatch.setenv("ETABS_MCP_STRICT_UNITS", "1")
    assert asyncio.run(dict_fn()) == {
        "done": 3,
        app.UNITS_MISSING_KEY: ["result_units", "model_present_units"],
    }
    assert asyncio.run(list_fn()) == [1, 2]
    assert calls == ["ran", "ran"]

    # Strict off: unchanged result, no extra key
    monkeypatch.delenv("ETABS_MCP_STRICT_UNITS", raising=False)
    assert asyncio.run(dict_fn()) == {"done": 3}


def test_doctor_runs_com_on_worker_and_reports_hidden_window_hint(monkeypatch, capsys):
    from etabs_mcp import server
    from etabs_mcp.etabs_client import diagnostics, session, worker
    from etabs_mcp.etabs_client.errors import EtabsError
    from etabs_mcp.etabs_client.results import InstanceInfo

    worker_calls: list[str] = []

    async def fake_run_com(fn, *args, **kwargs):
        worker_calls.append(getattr(fn, "__name__", "<lambda>"))
        return fn(*args, **kwargs)

    monkeypatch.setattr(worker, "run_com", fake_run_com)
    monkeypatch.setattr(server.com, "_helper", lambda: object())
    monkeypatch.setattr(
        diagnostics,
        "enumerate_etabs_processes",
        lambda: [InstanceInfo(pid=13964, window_title="ETABS - Demo", hwnd=1234)],
    )
    monkeypatch.setattr(session, "sap_model", lambda: object())
    monkeypatch.setattr(session, "resolve_model_path", lambda _model: r"C:\Jobs\Demo.EDB")

    assert server.doctor() == 0
    out = capsys.readouterr().out
    assert "[ok]   ETABS API library loaded" in out
    assert "PID 13964 (ETABS - Demo)" in out
    assert r"C:\Jobs\Demo.EDB" in out
    assert len(worker_calls) == 2  # both helper and attach ran via worker.run_com

    # Hidden window (hwnd=None) + attach failure -> prints actionable hint
    monkeypatch.setattr(
        diagnostics,
        "enumerate_etabs_processes",
        lambda: [InstanceInfo(pid=13964, window_title="", hwnd=None)],
    )

    def fail_attach():
        raise EtabsError("Cannot attach to ETABS PID 13964 (GetObjectProcess returned None).")

    monkeypatch.setattr(session, "sap_model", fail_attach)
    assert server.doctor() == 1
    out2 = capsys.readouterr().out
    assert "[fail] Cannot attach to ETABS PID 13964" in out2
    assert "[hint] ETABS is running, but its window handle is not visible" in out2

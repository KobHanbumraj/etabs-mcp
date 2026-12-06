"""Unit tests for P1 (view/crop), P2 (modeling/loads/lateral/geometry), and P3 (design/export)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import zipfile

import pytest

from etabs_mcp import com, server  # noqa: F401
from etabs_mcp.app import mcp
from etabs_mcp.tools.export import _sanitize_sheet_name, _write_xlsx
from etabs_mcp.tools.lateral import (
    MassSourceSpec,
    PDeltaSpec,
    ResponseSpectrumFuncSpec,
    _build_mass_source_rows,
    _build_pdelta_rows,
    _build_rs_func_rows,
)
from etabs_mcp.tools.model import _resolve_cardinal_point, _segment_split_ratios_3d
from etabs_mcp.tools.view import _bgra_to_png, _crop_active_pane_bgra


def test_p1_p2_p3_tools_registered_with_expected_annotations():
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    expected = {
        "capture_etabs_view",
        "set_etabs_view",
        "display_etabs_results",
        "capture_report_pack",
        "assign_object_properties",
        "assign_frame_loads",
        "edit_geometry",
        "configure_lateral_and_mass",
        "set_concrete_design_options",
        "run_concrete_design",
        "get_design_summary",
        "export_model",
    }
    assert expected <= set(tools)
    assert tools["set_etabs_view"].annotations.readOnlyHint is False
    assert tools["set_etabs_view"].annotations.destructiveHint is False
    assert tools["display_etabs_results"].annotations.readOnlyHint is False
    assert tools["display_etabs_results"].annotations.destructiveHint is False
    assert tools["capture_report_pack"].annotations.readOnlyHint is False
    assert tools["assign_frame_loads"].annotations.destructiveHint is True
    assert tools["edit_geometry"].annotations.destructiveHint is True
    assert tools["configure_lateral_and_mass"].annotations.destructiveHint is True
    assert tools["set_concrete_design_options"].annotations.readOnlyHint is False
    assert tools["export_model"].annotations.readOnlyHint is False

    # Verify new assign_object_properties schema exposes P2 fields
    aop_props = tools["assign_object_properties"].inputSchema["properties"]
    for key in (
        "frame_insertion_points",
        "frame_end_length_offsets",
        "area_insertion_points",
        "area_auto_mesh",
        "point_springs",
        "area_springs",
        "frame_springs",
        "pier_spandrel",
    ):
        assert key in aop_props


def test_read_only_mode_hides_new_write_tools():
    code = "import asyncio\nfrom etabs_mcp import server\nprint([t.name for t in asyncio.run(server.mcp.list_tools())])"
    env = {**os.environ, "ETABS_MCP_READ_ONLY": "1"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    for kept in (
        "capture_etabs_view",
        "set_etabs_view",
        "display_etabs_results",
        "capture_report_pack",
        "export_model",
        "get_design_summary",
    ):
        assert kept in out
    for hidden in (
        "assign_frame_loads",
        "edit_geometry",
        "configure_lateral_and_mass",
        "set_concrete_design_options",
    ):
        assert hidden not in out


def test_smart_crop_active_pane_preserves_tab_bar_and_crops_white_margins():
    # Create a 400x200 white image with a blue tab bar at y=20..44 and a dark box inside pane (100, 20, 380, 190)
    w, h = 400, 200
    buf = bytearray(b"\xff\xff\xff\xff" * (w * h))

    def set_rect(x0, y0, x1, y1, bgra):
        for y in range(y0, y1):
            for x in range(x0, x1):
                i = (y * w + x) * 4
                buf[i : i + 4] = bgra

    # Blue tab bar at top of pane
    set_rect(100, 20, 380, 44, bytes([210, 140, 60, 255]))
    # Drawing content inside canvas: relative (60..140, 30..90) -> abs (160..240, 74..134)
    set_rect(160, 74, 240, 134, bytes([20, 20, 20, 255]))

    cropped, cw, ch = _crop_active_pane_bgra(
        bytes(buf),
        w,
        h,
        pane_rect=(100, 20, 380, 190),
        tab_h=24,
        pad_x=10,
        pad_y=10,
        min_w=120,
    )
    # Width should be tighter than full pane (280) and >= min_w (120)
    assert 120 <= cw < 280
    # Height should be tab_h (24) + ~60 + 2*10 = ~104 (< 170)
    assert 95 <= ch <= 115
    # Verify tab bar pixel (interior row y=5, x=10) retained blue color
    i = (5 * cw + 10) * 4
    assert tuple(cropped[i : i + 3]) == (210, 140, 60)
    # Encodes cleanly to PNG
    png, pw, ph = _bgra_to_png(cropped, cw, ch, max_width=1600)
    assert (pw, ph) == (cw, ch)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_cardinal_point_and_3d_segment_intersection_ratios():
    assert _resolve_cardinal_point("top_center") == 8
    assert _resolve_cardinal_point(10) == 10
    with pytest.raises(com.EtabsError):
        _resolve_cardinal_point(12)
    with pytest.raises(com.EtabsError):
        _resolve_cardinal_point("invalid_cp")

    # Beam along X from (0,0,3) to (10,0,3)
    # Crossed by beam at x=4 and touched by joint at x=7.5; unrelated beam at z=6 ignored
    ratios = _segment_split_ratios_3d(
        (0.0, 0.0, 3.0),
        (10.0, 0.0, 3.0),
        candidate_points=[(0.0, 0.0, 3.0), (7.5, 0.0, 3.0), (10.0, 0.0, 3.0)],
        candidate_segments=[
            ((4.0, -2.0, 3.0), (4.0, 3.0, 3.0)),
            ((5.0, -2.0, 6.0), (5.0, 3.0, 6.0)),
        ],
        tol=0.01,
    )
    assert ratios == [0.4, 0.75]


def test_lateral_table_builders():
    ms_rows = _build_mass_source_rows(
        [{"Name": "OldMs", "IsDefault": "Yes"}],
        MassSourceSpec(name="MsSrc1", load_patterns={"Dead": 1.0, "SDL": 1.0, "Live": 0.25}),
    )
    assert ms_rows[0]["IsDefault"] == "No"
    assert len(ms_rows) == 4  # OldMs + 3 load patterns for MsSrc1
    assert ms_rows[1]["SourceLoads"] == "Yes"
    assert ms_rows[3]["LoadPattern"] == "Live" and ms_rows[3]["Multiplier"] == "0.25"

    pd_rows = _build_pdelta_rows(PDeltaSpec(method="iterative_loads", load_factors={"Dead": 1.2, "Live": 0.5}))
    assert len(pd_rows) == 2
    assert pd_rows[0]["AutoMethod"] == "Iterative Based on Loads"
    assert pd_rows[1]["LoadPattern"] == "Live" and pd_rows[1]["ScaleFactor"] == "0.5"

    rs_rows = _build_rs_func_rows(
        [{"Name": "UnifRS", "Period": "0", "Value": "1", "DampRatio": "0.05", "GUID": ""}],
        [ResponseSpectrumFuncSpec(name="DPT_BKK", periods_s=[0.0, 0.2, 1.0], values=[0.18, 0.45, 0.22])],
    )
    assert len(rs_rows) == 4
    assert rs_rows[1]["Name"] == "DPT_BKK" and rs_rows[1]["DampRatio"] == "0.05"
    assert rs_rows[2]["DampRatio"] == ""


def test_write_xlsx_creates_valid_multisheet_workbook(tmp_path):
    used: set[str] = set()
    s1 = _sanitize_sheet_name("Base Reactions: ULS/SLS [1]", used)
    s2 = _sanitize_sheet_name("Base Reactions: ULS/SLS [1]", used)
    assert s1 != s2 and len(s1) <= 31 and len(s2) <= 31

    out_xlsx = tmp_path / "report_tables.xlsx"
    _write_xlsx(
        out_xlsx,
        [
            ("Base Reactions", ["Case", "Fz"], [{"Case": "ULS_1.4D", "Fz": "-293.5"}]),
            ("Beam Design", ["Frame", "Note"], [{"Frame": "B1", "Note": "OK & < 1.0"}]),
        ],
    )
    assert out_xlsx.exists()
    with zipfile.ZipFile(out_xlsx, "r") as zf:
        names = set(zf.namelist())
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"} <= names
        s1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        s2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
        assert "<v>-293.5</v>" in s1_xml
        assert "OK &amp; &lt; 1.0" in s2_xml

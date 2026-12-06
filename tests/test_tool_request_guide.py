"""get_tool_request_guide: offline interview guide for requesting a new tool."""

from __future__ import annotations

from etabs_mcp import __version__
from etabs_mcp.tools import conventions


def test_guide_has_template_and_sender_hint():
    res = conventions.get_tool_request_guide()
    assert res["server_version"] == __version__
    assert "Oriental Consultants (Thailand)" in res["organization"]
    assert res["resource_uri"] == "etabs://feedback/tool-request"
    md = res["markdown"]
    assert "ถามทีละคำถาม" in md
    assert "# คำขอ tool:" in md  # template
    assert "ห้ามใส่ข้อมูลโครงการจริง" in md


def test_resource_matches_tool():
    assert conventions.tool_request_resource() == conventions.get_tool_request_guide()["markdown"]

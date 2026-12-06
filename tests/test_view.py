"""Unit tests for COM/GUI serialization, view capture, UIA matching, and dialog safety (no ETABS needed)."""

from __future__ import annotations

import asyncio
import inspect
import struct
import threading
import time
from types import SimpleNamespace

import pytest

from etabs_mcp import app, com, server  # noqa: F401
from etabs_mcp.app import mcp
from etabs_mcp.etabs_client import diagnostics, session
from etabs_mcp.tools import view
from etabs_mcp.tools.view import (
    _bgra_to_png,
    _dialog_title_matches,
    _is_elevation_title,
    _managed_dialog,
    _match_item_index,
    _verify_load_display_title,
    _verify_view_title,
)


def test_capture_tool_is_registered_touches_gui():
    # Plan v3 2.4.1: refreshes/restores the window and can save a PNG -> touches_gui,
    # but never modifies the model, so it stays registered in READ_ONLY / NO_EXPORT.
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert "capture_etabs_view" in tools
    ann = tools["capture_etabs_view"].annotations
    assert ann.readOnlyHint is False
    assert ann.destructiveHint is False


def test_bgra_to_png_encodes_and_downscales():
    # 4x2 BGRA buffer (blue=10, green=20, red=30, alpha=255)
    bgra = bytes([10, 20, 30, 255]) * (4 * 2)
    png, w, h = _bgra_to_png(bgra, 4, 2, max_width=1600)
    assert (w, h) == (4, 2)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    ihdr_w, ihdr_h = struct.unpack(">II", png[16:24])
    assert (ihdr_w, ihdr_h) == (4, 2)

    # Downscale test: 800x400 -> max_width=400 => 400x200
    big = bytes([0, 128, 255, 255]) * (800 * 400)
    png2, w2, h2 = _bgra_to_png(big, 800, 400, max_width=400)
    assert (w2, h2) == (400, 200)
    assert png2.startswith(b"\x89PNG\r\n\x1a\n")
    ihdr_w2, ihdr_h2 = struct.unpack(">II", png2[16:24])
    assert (ihdr_w2, ihdr_h2) == (400, 200)


@pytest.mark.parametrize("no_export", ["0", "1"])
def test_capture_etabs_view_serializes_through_fastmcp(monkeypatch, no_export):
    monkeypatch.setenv("ETABS_MCP_NO_EXPORT", no_export)

    class DummyView:
        def RefreshWindow(self):
            return 0

    class DummyModel:
        View = DummyView()

        def GetModelFilename(self, include_path=True):
            return r"D:\models\sample.EDB"

    monkeypatch.setattr(view.com, "sap_model", lambda: DummyModel())
    user32 = SimpleNamespace(IsIconic=lambda hwnd: False)
    monkeypatch.setattr(diagnostics, "_win32", lambda: (user32, None, None))
    monkeypatch.setattr(view, "_etabs_hwnd", lambda: (123, "ETABS Test", 999))
    monkeypatch.setattr(diagnostics, "_capture_hwnd_bgra", lambda hwnd, client_area_only=False: (bytes([1, 2, 3, 255]) * 16, 4, 4, "PrintWindow"))

    blocks = asyncio.run(mcp.call_tool("capture_etabs_view", {}))
    assert len(blocks) == 2
    assert blocks[0].type == "image"
    assert blocks[0].mimeType == "image/png"
    assert blocks[1].type == "text"
    assert '"window_title": "ETABS Test"' in blocks[1].text
    assert "sample.EDB" in blocks[1].text


# ---------------------------------------------------------------------------
# COM / GUI lock serialization tests
# ---------------------------------------------------------------------------


def test_etabs_lock_serializes_concurrent_threads_and_allows_reentry(monkeypatch):
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")
    active = 0
    max_active = 0
    order: list[str] = []
    guard = threading.Lock()

    def worker(label: str):
        nonlocal active, max_active
        with com.etabs_lock(timeout_s=2.0):
            # Nested lock acquisition on same thread must not deadlock
            with com.etabs_lock(timeout_s=0.5):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                    order.append(f"start:{label}")
                time.sleep(0.06)
                with guard:
                    order.append(f"end:{label}")
                    active -= 1

    t1 = threading.Thread(target=worker, args=("A",))
    t2 = threading.Thread(target=worker, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert max_active == 1
    assert len(order) == 4
    assert (order[0], order[1]) in (("start:A", "end:A"), ("start:B", "end:B"))


def test_etabs_lock_times_out_when_held_by_another_thread(monkeypatch):
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with com.etabs_lock(timeout_s=2.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(timeout=1.0)
        with pytest.raises(com.EtabsError, match="Timed out"):
            with com.etabs_lock(timeout_s=0.08):
                pass
    finally:
        release.set()
        t.join(timeout=2.0)


def test_run_com_serializes_concurrent_async_calls(monkeypatch):
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")
    active = 0
    max_active = 0

    def slow_op(val: int) -> int:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        time.sleep(0.03)
        active -= 1
        return val * 2

    async def main():
        return await asyncio.gather(com.run_com(slow_op, 1), com.run_com(slow_op, 2), com.run_com(slow_op, 3))

    assert asyncio.run(main()) == [2, 4, 6]
    assert max_active == 1


# ---------------------------------------------------------------------------
# Pure text matching & viewport tab title verification
# ---------------------------------------------------------------------------


def test_match_item_index_exact_and_prevents_numeric_substring_bug():
    assert _match_item_index(["A", "14", "4", "B"], "4") == 2
    assert _match_item_index(["14", "40", "A4", "4F"], "4") is None
    assert _match_item_index(["1F (Z=0.4 m)", "2F (Z=3.7 m)", "Base"], " 1f ") == 0
    assert _match_item_index(["Grid 14", "Grid 4"], "4") == 1
    assert _match_item_index(["Dead", "Live", "SDL"], "  sdl ") == 2
    assert _match_item_index(["A", "B"], "") is None


def test_verify_view_title_and_load_display_title():
    # Plan view
    assert _verify_view_title("Plan View - 1F - Elevation 0.4 (m)", "plan", "1F") is True
    assert _verify_view_title("Plan View - Base - Elevation -1.2 (m)", "plan", "Base") is True
    assert _verify_view_title("Plan View - 1F - Elevation 0.4 (m)", "plan", "Base") is False
    assert _verify_view_title("Elevation View - A", "plan", "1F") is False
    assert _is_elevation_title("Elevation View - A") is True
    assert _is_elevation_title("Plan View - 1F") is False

    # Elevation view
    assert _verify_view_title("Elevation View - 4", "elevation", "4") is True
    assert _verify_view_title("Elevation View - 14", "elevation", "4") is False
    assert _verify_view_title("Elevation View - A", "elevation", "4") is False
    assert _verify_view_title("Elevation View - A", "elevation", "A") is True

    # 3D view
    assert _verify_view_title("3-D View", "3d") is True
    assert _verify_view_title("Plan View - 1F", "3d") is False

    # Shell / Frame loads
    assert _verify_load_display_title("Plan View - 1F - Uniform Loads Gravity (Live)", "Live", "shell") is True
    assert _verify_load_display_title("Plan View - 1F - Uniform Loads Gravity (Live)", "SDL", "shell") is False
    assert _verify_load_display_title("Elevation View - A - Uniform Loads Gravity (Live)", "Live", "shell") is False
    assert _verify_load_display_title("Elevation View - 4 - Frame Loads (SDL)", "SDL", "frame") is True

    # Dialog title matcher
    assert _dialog_title_matches("Select Plan View", ("plan",)) is True
    assert _dialog_title_matches("Set Elevation View", ("plan",)) is False


# ---------------------------------------------------------------------------
# Dialog safety (timeout & try/finally auto-dismiss)
# ---------------------------------------------------------------------------


def test_managed_dialog_auto_dismisses_on_exception(monkeypatch):
    open_state = {"open": True}
    dismissed: list[int] = []

    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 555)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Select Plan View")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: open_state["open"])

    def fake_dismiss(dlg, timeout_s=1.2):
        dismissed.append(dlg)
        open_state["open"] = False
        return True

    monkeypatch.setattr(view, "_dismiss_dialog", fake_dismiss)

    captured_state = {}
    with pytest.raises(RuntimeError, match="selection boom"):
        with _managed_dialog(100, 999, lambda: "uia", expected_titles=("plan",), timeout_s=2.0) as st:
            captured_state = st
            assert st["hwnd"] == 555
            raise RuntimeError("selection boom")

    assert dismissed == [555]
    assert captured_state["dismissed_on_error"] is True


def test_managed_dialog_rejects_and_dismisses_wrong_dialog_title(monkeypatch):
    dismissed: list[int] = []

    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 777)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Set Elevation View")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: False)
    monkeypatch.setattr(view, "_dismiss_dialog", lambda dlg, timeout_s=1.2: dismissed.append(dlg) or True)

    with _managed_dialog(100, 999, lambda: "bad-trigger", expected_titles=("plan",), timeout_s=2.0) as st:
        assert st["hwnd"] is None
        assert st["wrong_dialog_title"] == "Set Elevation View"
        assert st["dismissed_on_error"] is True

    assert dismissed == [777]


def test_managed_dialog_dismisses_stuck_dialog_after_timeout(monkeypatch):
    open_state = {"open": True}
    dismissed: list[int] = []

    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 888)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Display Shell Loads")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: open_state["open"])
    monkeypatch.setattr(view, "_wait_for_dialog_close", lambda dlg, timeout_s=1.0: False)

    def fake_dismiss(dlg, timeout_s=1.2):
        dismissed.append(dlg)
        open_state["open"] = False
        return True

    monkeypatch.setattr(view, "_dismiss_dialog", fake_dismiss)

    with _managed_dialog(100, 999, lambda: "uia", expected_titles=("shell", "load"), timeout_s=0.5) as st:
        assert st["hwnd"] == 888
        # Simulate OK click failing to close dialog

    assert dismissed == [888]
    assert st["dismissed_on_error"] is True


def test_dismiss_dialog_cascades_cancel_to_wm_close_to_esc(monkeypatch):
    events: list[str] = []
    open_checks = {"closed": False}

    monkeypatch.setattr(view, "_is_window_open", lambda dlg: not open_checks["closed"])
    monkeypatch.setattr(view, "_click_btn", lambda dlg, name: events.append(f"btn:{name}") or False)
    monkeypatch.setattr(view, "_wait_for_dialog_close", lambda dlg, timeout_s=0.5: open_checks["closed"])
    monkeypatch.setattr(view, "_post_close_window", lambda dlg: events.append(f"wm_close:{dlg}"))
    monkeypatch.setattr(view, "_force_foreground", lambda dlg: events.append(f"fg:{dlg}"))

    def fake_send_key(vk, **kwargs):
        events.append(f"key:{vk}")
        open_checks["closed"] = True

    monkeypatch.setattr(view, "_send_key", fake_send_key)

    assert view._dismiss_dialog(321, timeout_s=0.5) is True
    assert events == ["btn:Cancel", "btn:Close", "wm_close:321", "fg:321", f"key:{view._VK_ESCAPE}"]


# ---------------------------------------------------------------------------
# View switch fallback, shell load guard & capture_report_pack tests
# ---------------------------------------------------------------------------


def test_apply_view_mode_plan_recovers_via_menu_when_toolbar_opens_wrong_dialog(monkeypatch):
    calls: list[str] = []
    dialog_seq = iter([(401, "Set Elevation View"), (402, "Select Plan View")])
    current_dlg: dict[str, object] = {"hwnd": 0, "title": "", "open": False}
    tab_title = {"val": "3-D View"}

    monkeypatch.setattr(view, "_force_foreground", lambda hwnd: None)

    def trigger_toolbar(_hwnd, _names):
        calls.append("toolbar")
        h, t = next(dialog_seq)
        current_dlg.update(hwnd=h, title=t, open=True)
        return "Plan"

    def trigger_menu(_hwnd, path):
        calls.append("menu:" + ">".join(path))
        h, t = next(dialog_seq)
        current_dlg.update(hwnd=h, title=t, open=True)
        return "View > Set Plan View..."

    monkeypatch.setattr(view, "_invoke_uia_control", trigger_toolbar)
    monkeypatch.setattr(view, "_invoke_uia_menu_path", trigger_menu)
    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: current_dlg["hwnd"] if current_dlg["open"] else None)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: str(current_dlg["title"]) if hwnd == current_dlg["hwnd"] else "")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: bool(current_dlg["open"] and hwnd == current_dlg["hwnd"]))

    def fake_dismiss(dlg, timeout_s=1.2):
        calls.append(f"dismiss:{dlg}")
        current_dlg["open"] = False
        return True

    def fake_select(dlg, target):
        calls.append(f"select:{dlg}:{target}")
        return True

    def fake_click(dlg, btn):
        calls.append(f"click:{dlg}:{btn}")
        current_dlg["open"] = False
        tab_title["val"] = "Plan View - 1F - Elevation 0.4 (m)"
        return True

    monkeypatch.setattr(view, "_dismiss_dialog", fake_dismiss)
    monkeypatch.setattr(view, "_select_listbox", fake_select)
    monkeypatch.setattr(view, "_click_btn", fake_click)
    monkeypatch.setattr(view, "_wait_for_dialog_close", lambda dlg, timeout_s=1.0: True)
    monkeypatch.setattr(view, "_get_active_viewport_title", lambda hwnd: tab_title["val"])
    monkeypatch.setattr(view.time, "sleep", lambda _s: None)

    res = view._apply_view_mode(100, 999, "plan", story_or_grid="1F")
    assert res["dialog_handled"] is True
    assert res["selected"] is True
    assert res["verified"] is True
    assert res["active_tab_title"] == "Plan View - 1F - Elevation 0.4 (m)"
    assert "dismiss:401" in calls
    assert "select:402:1F" in calls


def test_display_shell_loads_blocks_if_active_view_is_elevation(monkeypatch):
    monkeypatch.setattr(view, "_force_foreground", lambda hwnd: None)
    monkeypatch.setattr(view, "_get_active_viewport_title", lambda hwnd: "Elevation View - A")

    with pytest.raises(com.EtabsError, match="Elevation View - A"):
        view._apply_result_display(
            model=object(),
            hwnd=100,
            etabs_pid=999,
            kind="loads",
            case_or_combo="Live",
            load_object_type="shell",
        )


def test_capture_report_pack_reports_model_file_and_fails_fast_on_wrong_view(monkeypatch, tmp_path):
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")

    class DummyStory:
        def GetStories(self):
            return [1, ["1F"], [3.0], [3.0], [True], ["None"], [False], [0.0], 0]

    class DummyCombo:
        def GetNameList(self):
            return [2, ["SLS_D+L", "ULS_1.4D"], 0]

    class DummyDesign:
        def GetResultsAvailable(self):
            return False

    class DummyView:
        def RefreshWindow(self):
            return 0

    class DummyModel:
        Story = DummyStory()
        RespCombo = DummyCombo()
        DesignConcrete = DummyDesign()
        View = DummyView()

        def GetModelFilename(self, include_path=True):
            return r"D:\projects\HOUSE_1F.EDB"

    monkeypatch.setattr(view.com, "sap_model", lambda: DummyModel())
    monkeypatch.setattr(view, "_etabs_hwnd", lambda: (100, "ETABS Ultimate 22.7.0", 999))
    monkeypatch.setattr(view.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        view,
        "_capture_to_png_bytes",
        lambda **kwargs: (b"\x89PNG\r\n\x1a\nfake", 800, 600, 800, 600, "PrintWindow", True),
    )

    # Case 1: Plan view verified -> succeeds and returns model_file
    def ok_view_mode(hwnd, pid, mode, story_or_grid="", dialog_timeout_s=4.0):
        if mode == "3d":
            return {"mode": "3d", "active_tab_title": "3-D View", "verified": True}
        return {
            "mode": "plan",
            "story": story_or_grid,
            "selected": True,
            "dialog_handled": True,
            "active_tab_title": f"Plan View - {story_or_grid}",
            "verified": True,
        }

    def ok_result_display(model, hwnd, pid, kind, **kwargs):
        if kind == "loads":
            pat = kwargs.get("case_or_combo", "")
            return {
                "kind": "loads",
                "dialog_handled": True,
                "selected": True,
                "active_tab_title": f"Plan View - 1F - Uniform Loads Gravity ({pat})",
                "verified": True,
            }
        return {"kind": kind, "active_tab_title": "3-D View"}

    monkeypatch.setattr(view, "_apply_view_mode", ok_view_mode)
    monkeypatch.setattr(view, "_apply_result_display", ok_result_display)

    out_ok = tmp_path / "ok"
    res = view.capture_report_pack(str(out_ok), load_patterns=["Live"], overwrite=True)
    assert res["model_file"] == r"D:\projects\HOUSE_1F.EDB"
    assert res["captured_count"] >= 8
    plan_fig = next(f for f in res["figures"] if f["file"] == "08_plan_1f.png")
    assert plan_fig["active_tab_title"] == "Plan View - 1F"
    assert plan_fig["verified"] is True
    load_fig = next(f for f in res["figures"] if f["file"] == "09_plan_1f_load_live.png")
    assert load_fig["verified"] is True

    # Case 2: Plan view accidentally lands on Elevation View -> must fail fast!
    def bad_plan_view(hwnd, pid, mode, story_or_grid="", dialog_timeout_s=4.0):
        if mode == "3d":
            return {"mode": "3d", "active_tab_title": "3-D View", "verified": True}
        return {
            "mode": "plan",
            "story": story_or_grid,
            "selected": True,
            "dialog_handled": True,
            "active_tab_title": "Elevation View - A",
            "verified": False,
        }

    monkeypatch.setattr(view, "_apply_view_mode", bad_plan_view)
    with pytest.raises(com.EtabsError, match="Elevation View - A"):
        view.capture_report_pack(str(tmp_path / "bad"), overwrite=True)


# ---------------------------------------------------------------------------
# Track 4 live QA regressions (ETABS 22.7.0, 2026-12-03)
# ---------------------------------------------------------------------------


def test_managed_dialog_survives_trigger_that_blocks_until_dialog_closes(monkeypatch):
    """UIA Invoke of View > Set 3D View... blocks until the modal closes; the tool must not hang."""
    released = threading.Event()
    state = {"open": False}

    def blocking_trigger():
        state["open"] = True
        released.wait(timeout=5.0)  # returns only after the dialog is closed
        return "View > Set 3D View..."

    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 901 if state["open"] else None)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Set 3D View")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: state["open"])

    t0 = time.monotonic()
    with _managed_dialog(100, 999, blocking_trigger, expected_titles=("3d view",), timeout_s=2.0) as st:
        assert st["hwnd"] == 901
        state["open"] = False  # handler clicks OK
        released.set()
    assert time.monotonic() - t0 < 2.0
    assert st["dismissed_on_error"] is False


def test_apply_view_mode_3d_drives_set_3d_view_dialog_with_win32_buttons(monkeypatch):
    clicks: list[str] = []
    state = {"open": False, "tab": "Plan View - Story1 - Z = 3 (m)"}

    monkeypatch.setattr(view, "_force_foreground", lambda hwnd: None)
    monkeypatch.setattr(view, "_invoke_uia_menu_path", lambda hwnd, path: state.update(open=True) or " > ".join(path))
    monkeypatch.setattr(view, "_invoke_uia_control", lambda hwnd, names: pytest.fail("toolbar not needed"))
    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 902 if state["open"] else None)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Set 3D View")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: state["open"])
    monkeypatch.setattr(view, "_wait_for_dialog_close", lambda dlg, timeout_s=1.0: not state["open"])
    monkeypatch.setattr(view, "_click_btn", lambda dlg, name: pytest.fail("UIA fallback must not be used on Set 3D View"))

    def fake_win32(dlg, name):
        clicks.append(name)
        if name == "OK":
            state.update(open=False, tab="3-D View")
        return True

    monkeypatch.setattr(view, "_click_btn_win32", fake_win32)
    monkeypatch.setattr(view, "_get_active_viewport_title", lambda hwnd: state["tab"])
    monkeypatch.setattr(view.time, "sleep", lambda _s: None)

    res = view._apply_view_mode(100, 999, "3d")
    assert clicks == ["3d", "OK"]
    assert res["dialog_handled"] is True
    assert res["verified"] is True


def test_shell_loads_picks_uniform_load_type_before_ok(monkeypatch):
    calls: list[str] = []
    state = {"open": False, "tab": "Plan View - Story1 - Z = 3 (m)"}

    monkeypatch.setattr(view, "_force_foreground", lambda hwnd: None)
    monkeypatch.setattr(view, "_invoke_uia_control", lambda hwnd, names: None)
    monkeypatch.setattr(view, "_invoke_uia_menu_path", lambda hwnd, path: state.update(open=True) or " > ".join(path))
    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 903 if state["open"] else None)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Show Shell Loads")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: state["open"])
    monkeypatch.setattr(view, "_wait_for_dialog_close", lambda dlg, timeout_s=1.0: not state["open"])
    monkeypatch.setattr(view, "_click_radio", lambda dlg, label: calls.append(f"radio:{label}") or True)
    monkeypatch.setattr(view, "_select_combo", lambda dlg, target: calls.append(f"combo:{target}") or True)

    def fake_click(dlg, name):
        calls.append(f"btn:{name}")
        state.update(open=False, tab="Plan View - Story1 - Z = 3 (m)  Uniform Loads Gravity (DL)")
        return True

    monkeypatch.setattr(view, "_click_btn", fake_click)
    monkeypatch.setattr(view, "_get_active_viewport_title", lambda hwnd: state["tab"])
    monkeypatch.setattr(view.time, "sleep", lambda _s: None)

    res = view._apply_result_display(object(), 100, 999, "loads", case_or_combo="DL", load_object_type="shell")
    assert calls == ["combo:DL", "radio:Uniform Load Values", "btn:OK"]
    assert res["load_type_selected"] is True
    assert res["no_assigned_loads"] is False
    assert res["verified"] is True


def test_shell_loads_dismisses_cleanly_and_reports_no_assigned_loads(monkeypatch):
    calls: list[str] = []
    state = {"open": False, "tab": "Plan View - Story1 - Z = 3 (m)"}

    monkeypatch.setattr(view, "_force_foreground", lambda hwnd: None)
    monkeypatch.setattr(view, "_invoke_uia_menu_path", lambda hwnd, path: state.update(open=True) or " > ".join(path))
    monkeypatch.setattr(view, "_wait_for_dialog", lambda main, pid, timeout_s=2.0: 904 if state["open"] else None)
    monkeypatch.setattr(view, "_window_text", lambda hwnd: "Show Shell Loads")
    monkeypatch.setattr(view, "_is_window_open", lambda hwnd: state["open"])
    monkeypatch.setattr(view, "_select_combo", lambda dlg, target: calls.append(f"combo:{target}") or True)
    monkeypatch.setattr(view, "_click_radio", lambda dlg, label: calls.append(f"radio:{label}:disabled") or False)
    monkeypatch.setattr(view, "_click_btn", lambda dlg, name: pytest.fail("OK must not be clicked when no loads exist"))

    def fake_dismiss(dlg, timeout_s=1.2):
        calls.append(f"dismiss:{dlg}")
        state["open"] = False
        return True

    monkeypatch.setattr(view, "_dismiss_dialog", fake_dismiss)
    monkeypatch.setattr(view, "_get_active_viewport_title", lambda hwnd: state["tab"])
    monkeypatch.setattr(view.time, "sleep", lambda _s: None)

    res = view._apply_result_display(object(), 100, 999, "loads", case_or_combo="DL", load_object_type="shell")
    assert calls == ["combo:DL", "radio:Uniform Load Values:disabled", "dismiss:904"]
    assert res["no_assigned_loads"] is True
    assert res["load_type_selected"] is False
    with pytest.raises(com.EtabsError, match="no uniform shell loads are assigned"):
        view._raise_if_unverified("display_etabs_results(loads, shell, 'DL')", res)


def test_invoke_uia_menu_path_does_not_collapse_after_successful_invoke(monkeypatch):
    """Calling Collapse() after Invoke() succeeds can race with the opened modal dialog."""
    events: list[str] = []

    class FakePattern:
        def __init__(self, label: str):
            self.label = label

        def QueryInterface(self, _iface):
            return self

        def Expand(self):
            events.append(f"expand:{self.label}")

        def Collapse(self):
            events.append(f"collapse:{self.label}")

        def Invoke(self):
            events.append(f"invoke:{self.label}")

    class FakeEl:
        def __init__(self, name: str):
            self.CurrentName = name

        def GetCurrentPattern(self, _pid):
            return FakePattern(self.CurrentName)

    class FakeUiaMod:
        UIA_MenuBarControlTypeId = 1
        UIA_MenuItemControlTypeId = 2
        UIA_InvokePatternId = 3
        UIA_ExpandCollapsePatternId = 4
        IUIAutomationInvokePattern = object
        IUIAutomationExpandCollapsePattern = object

    class FakeUia:
        def ElementFromHandle(self, _hwnd):
            return FakeEl("root")

    sys_bar = FakeEl("System")
    app_bar = FakeEl("Application")
    disp = FakeEl("Display")
    shell = FakeEl("Shell...")

    def fake_find_all(root, _mod, _uia, ctype=None):
        if ctype == FakeUiaMod.UIA_MenuBarControlTypeId:
            return [sys_bar, app_bar]
        if root is app_bar:
            return [disp]
        if root is disp:
            return [shell]
        return []

    monkeypatch.setattr(view, "_get_uia", lambda: (FakeUiaMod, FakeUia()))
    monkeypatch.setattr(view, "_uia_find_all_elements", fake_find_all)
    monkeypatch.setattr(view.time, "sleep", lambda _s: None)

    out = view._invoke_uia_menu_path(100, ("Display", "Shell..."))
    assert out == "Display > Shell..."
    assert events == ["expand:Display", "invoke:Shell..."]

    # On failure (missing leaf), Collapse() MUST clean up the expanded parent menu.
    events.clear()
    out_fail = view._invoke_uia_menu_path(100, ("Display", "Missing..."))
    assert out_fail is None
    assert events == ["expand:Display", "collapse:Display"]


def test_set_etabs_view_raises_instead_of_returning_wrong_view(monkeypatch):
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")

    class DummyModel:
        class View:
            @staticmethod
            def RefreshWindow():
                return 0

        def GetModelFilename(self, include_path=True):
            return r"D:\m.EDB"

    monkeypatch.setattr(view.com, "sap_model", lambda: DummyModel())
    monkeypatch.setattr(view, "_etabs_hwnd", lambda: (100, "ETABS", 999))
    monkeypatch.setattr(
        view,
        "_apply_view_mode",
        lambda hwnd, pid, mode, story_or_grid="": {
            "mode": "elevation",
            "selected": True,
            "dialog_handled": True,
            "active_tab_title": "Elevation View - A",
            "verified": False,
        },
    )
    with pytest.raises(com.EtabsError, match="Elevation View - A"):
        view.set_etabs_view(mode="elevation", story_or_grid="1")


def test_view_module_does_not_use_physical_mouse_clicks():
    import ast

    tree = ast.parse(inspect.getsource(view))
    banned = {"SetCursorPos", "mouse_event", "SendInput"}
    used = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in banned
    } | {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id in banned
    }
    assert not used


@pytest.fixture
def instances(monkeypatch):
    monkeypatch.delenv("ETABS_MCP_PID", raising=False)
    monkeypatch.setattr(session, "_pinned", None)
    items = [diagnostics.InstanceInfo(101, "First", 11), diagnostics.InstanceInfo(202, "Second", 22)]
    monkeypatch.setattr(diagnostics, "enumerate_etabs_processes", lambda: items)
    return items


def test_window_pin_beats_environment(instances, monkeypatch):
    monkeypatch.setenv("ETABS_MCP_PID", "101")
    monkeypatch.setattr(session, "_pinned", session.Target(202, None, "test"))
    assert view._etabs_hwnd() == (22, "Second", 202)


def test_window_requires_selection_without_pinning(instances):
    with pytest.raises(session.InstanceSelectionRequiredError):
        view._etabs_hwnd()
    assert session.pinned() is None


def test_window_environment_and_single_instance_do_not_pin(instances, monkeypatch):
    monkeypatch.setenv("ETABS_MCP_PID", "202")
    assert view._etabs_hwnd() == (22, "Second", 202)
    monkeypatch.delenv("ETABS_MCP_PID")
    instances.pop()
    assert view._etabs_hwnd() == (11, "First", 101)
    assert session.pinned() is None


def test_window_closed_pin(instances, monkeypatch):
    monkeypatch.setattr(session, "_pinned", session.Target(202, None, "test"))
    instances.pop()
    with pytest.raises(com.EtabsError, match="get_context"):
        view._etabs_hwnd()


def test_window_missing_hwnd(instances, monkeypatch):
    monkeypatch.setattr(session, "_pinned", session.Target(202, None, "test"))
    instances[1] = diagnostics.InstanceInfo(202, "")
    with pytest.raises(com.EtabsError, match="main window"):
        view._etabs_hwnd()


def test_hung_window_skips_print_window(monkeypatch):
    user32 = SimpleNamespace(IsHungAppWindow=lambda hwnd: hwnd == 22)
    monkeypatch.setattr(diagnostics, "_win32", lambda: (user32, None, None))
    monkeypatch.setattr(diagnostics, "_window_capture_rect", lambda *a, **kw: (0, 0, 1, 1))
    monkeypatch.setattr(diagnostics, "_grab_bgra_print_window", lambda *a, **kw: pytest.fail("PrintWindow"))
    monkeypatch.setattr(diagnostics, "_grab_bgra_bitblt", lambda *a: b"bgra")
    assert diagnostics._capture_hwnd_bgra(22) == (b"bgra", 1, 1, "BitBlt (window not responding)")


def test_minimized_window_refuses_capture(monkeypatch):
    user32 = SimpleNamespace(IsIconic=lambda hwnd: True)
    monkeypatch.setattr(diagnostics, "_win32", lambda: (user32, None, None))
    monkeypatch.setattr(diagnostics, "_capture_hwnd_to_png", lambda *a, **kw: pytest.fail("capture"))
    with pytest.raises(com.EtabsError, match="minimized"):
        view._capture_to_png_bytes(22)


def test_no_export_rejects_path_before_capture(monkeypatch, tmp_path):
    monkeypatch.setenv("ETABS_MCP_NO_EXPORT", "1")
    monkeypatch.setattr(com, "sap_model", lambda: pytest.fail("COM"))
    with pytest.raises(com.EtabsError, match="No file was written.*Omit save_path"):
        view.capture_etabs_view(save_path=str(tmp_path / "view.png"))
    assert not list(tmp_path.iterdir())


def test_explicit_tool_axes():
    assert not hasattr(app, "_TRANSITIONAL_TOOL_AXES")
    assert "_TRANSITIONAL_TOOL_AXES" not in inspect.getsource(app._resolve_tool_axes)
    axes = app.registered_axes()
    groups = [
        (app.ToolAxes(touches_gui=True, idempotent=True),
         "select_frames get_table set_etabs_view display_etabs_results capture_etabs_view"),
        (app.ToolAxes(touches_gui=True, writes_disk=True, destructive=True), "export_model capture_report_pack"),
        (app.ToolAxes(modifies_model=True, destructive=True), "run_analysis run_concrete_design"),
        (app.ToolAxes(modifies_model=True, idempotent=True), "start_etabs set_concrete_design_options"),
        (app.ToolAxes(modifies_model=True, destructive=True, idempotent=True),
         "unlock_model assign_frame_section set_restraints configure_lateral_and_mass"),
    ]
    for expected, names in groups:
        for name in names.split():
            assert axes[name] == expected, name

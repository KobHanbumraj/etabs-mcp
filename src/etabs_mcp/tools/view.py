"""Capture ETABS views and drive native ETABS view/diagram displays for engineering reports."""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import json
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Literal

from mcp.types import ImageContent, TextContent

from .. import app, com
from ..app import tool
from ..etabs_client import diagnostics, session
from ..etabs_client.diagnostics import _bgra_to_png as _bgra_to_png, _crop_active_pane_bgra as _crop_active_pane_bgra

_GW_OWNER = 4
_SW_SHOW = 5
_SW_RESTORE = 9

_WM_CLOSE = 0x0010
_WM_COMMAND = 0x0111
_WM_REFLECT_COMMAND = 0x2000 + _WM_COMMAND
_BM_CLICK = 0x00F5

_CB_GETCOUNT = 0x0146
_CB_GETCURSEL = 0x0147
_CB_GETLBTEXT = 0x0148
_CB_SETCURSEL = 0x014E
_CB_FINDSTRINGEXACT = 0x0158
_CBN_SELCHANGE = 1
_CBN_SELENDOK = 9

_LB_GETCOUNT = 0x018B
_LB_GETTEXT = 0x0189
_LB_SETCURSEL = 0x0186
_LB_GETCURSEL = 0x0188
_LB_FINDSTRINGEXACT = 0x01A2
_LBN_SELCHANGE = 1

_VK_F1 = 0x70
_VK_F2 = 0x71
_VK_F3 = 0x72
_VK_F4 = 0x73
_VK_F5 = 0x74
_VK_F6 = 0x75
_VK_F7 = 0x76
_VK_F8 = 0x77
_VK_SHIFT = 0x10
_VK_CONTROL = 0x11
_VK_MENU = 0x12
_VK_ESCAPE = 0x1B
_VK_RETURN = 0x0D

_DEFAULT_DIALOG_TIMEOUT_S = 10.0
_VIEW_PREFIXES = ("plan view", "elevation view", "3-d view", "3d view")

_FRAME_FORCE_BUTTONS = {
    "M3": "Moment 3-3",
    "M2": "Moment 2-2",
    "V2": "Shear 2-2",
    "V3": "Shear 3-3",
    "P": "Axial Force",
    "T": "Torsion",
}


def _normalize_control_label(text: str) -> str:
    """Normalize a menu/button caption by stripping mnemonics (&), ellipses, and extra spaces."""
    cleaned = str(text or "").replace("&", "").strip()
    cleaned = cleaned.rstrip(".…").strip()
    return " ".join(cleaned.lower().split())


def _token_pattern(token: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(token.strip().lower())}(?![a-z0-9])")


def _match_item_index(items: list[str], target: str) -> int | None:
    """Match a target name in a list/combobox without partial-number collisions (e.g. '4' != '14')."""
    wanted = " ".join(str(target or "").strip().lower().split())
    if not wanted:
        return None
    norm_items = [" ".join(str(x or "").strip().lower().split()) for x in items]

    # 1. Exact trimmed case-insensitive match
    for idx, val in enumerate(norm_items):
        if val == wanted:
            return idx

    # 2. Prefix token match (e.g. "1F (Z=0.4 m)" or "4 - X=12.0")
    delims = (" ", "(", ":", "-", ",", "\t", "/")
    for idx, val in enumerate(norm_items):
        if val.startswith(wanted) and len(val) > len(wanted) and val[len(wanted)] in delims:
            return idx

    # 3. Whole-token match (e.g. "Grid 4" matches "4", but "14", "40", "4F" do NOT)
    pat = _token_pattern(wanted)
    for idx, val in enumerate(norm_items):
        if pat.search(val):
            return idx

    return None


def _is_elevation_title(title: str) -> bool:
    norm = " ".join(str(title or "").strip().lower().split())
    return norm.startswith("elevation view")


def _verify_view_title(title: str, mode: Literal["3d", "plan", "elevation"], target: str = "") -> bool:
    """Verify an ETABS viewport tab title matches the requested view mode and story/grid."""
    norm = " ".join(str(title or "").strip().lower().split())
    if not norm:
        return False
    if mode == "3d":
        return "3-d view" in norm or "3d view" in norm
    if mode == "plan":
        if not norm.startswith("plan view"):
            return False
        if target and target.strip():
            suffix = norm[len("plan view") :]
            return bool(_token_pattern(target).search(suffix))
        return True
    # elevation
    if not norm.startswith("elevation view"):
        return False
    if target and target.strip():
        suffix = norm[len("elevation view") :]
        return bool(_token_pattern(target).search(suffix))
    return True


def _verify_load_display_title(
    title: str,
    load_pattern: str = "",
    load_object_type: Literal["shell", "frame"] = "shell",
) -> bool:
    """Verify an ETABS viewport tab title reflects a displayed load overlay for `load_pattern`."""
    norm = " ".join(str(title or "").strip().lower().split())
    if not norm:
        return False
    if load_object_type == "shell" and _is_elevation_title(norm):
        return False
    if "load" not in norm:
        return False
    if load_pattern and load_pattern.strip():
        return bool(_token_pattern(load_pattern).search(norm))
    return True


def _dialog_title_matches(title: str, expected_keywords: tuple[str, ...]) -> bool:
    if not expected_keywords:
        return True
    norm = " ".join(str(title or "").strip().lower().split())
    if not norm:
        return True  # Some dialogs expose blank title briefly; allow control inspection
    return any(k.lower() in norm for k in expected_keywords)


def _safe_model_filename(model) -> str:
    """.EDB path of the open model ('.$et' after a save is mapped back); raw name if never saved."""
    try:
        resolved = session.resolve_model_path(model)
        if resolved:
            return resolved
        name = model.GetModelFilename(True)
        return str(name or "")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Win32 window inspection & UIA automation (zero SetCursorPos / mouse_event)
# ---------------------------------------------------------------------------


def _window_text(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _window_pid(hwnd: int) -> int:
    user32 = ctypes.windll.user32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _is_window_open(hwnd: int) -> bool:
    if not hwnd:
        return False
    user32 = ctypes.windll.user32
    return bool(user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd))


def _get_status_bar_active_view(hwnd: int) -> str:
    """Read ETABS's bottom-left status bar label showing the currently active viewport title."""
    try:
        user32 = ctypes.windll.user32
        rr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rr))
        h_tot = rr.bottom - rr.top
        if h_tot <= 0:
            return ""
        hits: list[tuple[int, str]] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def ec(ch, _lp):
            if not user32.IsWindowVisible(ch):
                return True
            r = wintypes.RECT()
            user32.GetWindowRect(ch, ctypes.byref(r))
            xr, yr = r.left - rr.left, r.top - rr.top
            ch_h = r.bottom - r.top
            if xr < 120 and yr > h_tot - 55 and 0 < ch_h < 40:
                txt = _window_text(int(ch)).strip()
                if txt and any(txt.lower().startswith(p) for p in _VIEW_PREFIXES):
                    hits.append((xr, txt))
            return True

        user32.EnumChildWindows(hwnd, enum_proc(ec), 0)
        if hits:
            hits.sort(key=lambda item: item[0])
            return hits[0][1]
    except Exception:
        pass
    return ""


def _tab_bar_blueness(bgra: bytes, width: int, height: int, rect: tuple[int, int, int, int]) -> float:
    """Measure how blue a viewport pane's 24px top tab bar is (ETABS active tab is blue, inactive is gray)."""
    x0 = max(0, min(rect[0], width))
    y0 = max(0, min(rect[1], height))
    x1 = max(x0, min(rect[2], width))
    y1 = max(y0, min(rect[3], height))
    if x1 - x0 < 40 or y1 - y0 < 24:
        return 0.0
    stride = width * 4
    diffs: list[int] = []
    scan_x1 = min(x1 - 12, x0 + 220)
    for y in range(y0 + 5, min(height, y0 + 20), 2):
        row = y * stride
        for x in range(x0 + 18, scan_x1, 6):
            idx = row + x * 4
            b = bgra[idx]
            r = bgra[idx + 2]
            diffs.append(b - r)
    if not diffs:
        return 0.0
    diffs.sort(reverse=True)
    top_n = max(1, len(diffs) // 4)
    return sum(diffs[:top_n]) / top_n


def _get_main_pane_rect(
    hwnd: int,
    bgra_info: tuple[bytes, int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Locate the active ETABS graphics viewport pane relative to the main window rect."""
    user32 = ctypes.windll.user32
    rr = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rr))
    w_tot = rr.right - rr.left
    h_tot = rr.bottom - rr.top
    if w_tot <= 0 or h_tot <= 0:
        return None

    cands_right: list[tuple[int, int, int, tuple[int, int, int, int]]] = []
    cands_any: list[tuple[int, int, int, tuple[int, int, int, int]]] = []
    view_children: list[tuple[str, tuple[int, int, int, int]]] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def ec(ch, _lp):
        if user32.IsWindowVisible(ch):
            r = wintypes.RECT()
            user32.GetWindowRect(ch, ctypes.byref(r))
            xr, yr = r.left - rr.left, r.top - rr.top
            pw, ph = r.right - r.left, r.bottom - r.top
            if pw > 300 and 200 < ph < h_tot - 30:
                rect_rel = (xr, yr, r.right - rr.left, r.bottom - rr.top)
                entry = (ph, xr, yr, rect_rel)
                if xr > 150:
                    cands_right.append(entry)
                elif xr >= 24:
                    cands_any.append(entry)
                txt = _window_text(int(ch)).strip()
                if txt and any(txt.lower().startswith(p) for p in _VIEW_PREFIXES):
                    view_children.append((txt, rect_rel))
        return True

    user32.EnumChildWindows(hwnd, enum_proc(ec), 0)
    pool = cands_right or cands_any
    if not pool:
        return None

    def _pane_matching_child(child_rect: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
        ax0, ay0, ax1, _ay1 = child_rect
        matched = [
            entry
            for entry in pool
            if abs(entry[3][0] - ax0) <= 20
            and abs(entry[3][2] - ax1) <= 20
            and entry[3][1] <= ay0 <= entry[3][1] + 40
        ]
        if matched:
            matched.sort(key=lambda z: (-z[0], z[2]))
            return matched[0][3]
        return None

    # 1. If a BGRA capture is available and multiple viewport panes exist, pick the pane
    #    whose 24px tab bar is ETABS's active blue (highest B-R) rather than inactive gray.
    if bgra_info is not None and len(view_children) > 1:
        raw, cap_w, cap_h = bgra_info
        scored_panes: list[tuple[float, int, tuple[int, int, int, int]]] = []
        seen_rects: set[tuple[int, int, int, int]] = set()
        for idx, (_txt, rc) in enumerate(view_children):
            pane_rc = _pane_matching_child(rc) or rc
            if pane_rc in seen_rects:
                continue
            seen_rects.add(pane_rc)
            scored_panes.append((_tab_bar_blueness(raw, cap_w, cap_h, pane_rc), -idx, pane_rc))
        if scored_panes:
            scored_panes.sort(reverse=True)
            if scored_panes[0][0] >= 18.0:
                return scored_panes[0][2]

    # 2. Match the pane containing the active viewport title shown in ETABS's status bar.
    #    Note: the viewport child title may append an overlay suffix (e.g. "Uniform Loads Gravity (DL)")
    #    while the status bar keeps the base view title, so match exact or prefix.
    active_title = _get_status_bar_active_view(hwnd)
    if active_title and view_children:
        norm_active = " ".join(active_title.lower().split())
        active_candidates = [
            (len(txt), idx, rc)
            for idx, (txt, rc) in enumerate(view_children)
            if (norm_txt := " ".join(txt.lower().split())) == norm_active or norm_txt.startswith(norm_active + " ")
        ]
        if active_candidates:
            active_candidates.sort(key=lambda item: (-item[0], item[1]))
            hit_pane = _pane_matching_child(active_candidates[0][2])
            if hit_pane is not None:
                return hit_pane

    # 3. When status bar shows an interactive hint (e.g. "Right Click on any Line for detailed diagram")
    #    instead of the base view title, prefer the viewport child carrying a diagram/overlay suffix.
    if view_children:
        ranked = sorted(((len(txt), idx, rc) for idx, (txt, rc) in enumerate(view_children)), key=lambda z: (-z[0], z[1]))
        hit_pane = _pane_matching_child(ranked[0][2])
        if hit_pane is not None:
            return hit_pane

    pool.sort(key=lambda z: (-z[0], -z[1], z[2]))
    return pool[0][3]


def _force_foreground(hwnd: int) -> None:
    """Bring ETABS to foreground without ever un-maximizing a maximized window."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    fg = user32.GetForegroundWindow()
    t1 = kernel32.GetCurrentThreadId()
    t2 = user32.GetWindowThreadProcessId(fg, None)
    t3 = user32.GetWindowThreadProcessId(hwnd, None)
    user32.AttachThreadInput(t1, t2, True)
    user32.AttachThreadInput(t1, t3, True)
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, _SW_SHOW)  # Never un-maximizes!
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        user32.AttachThreadInput(t1, t2, False)
        user32.AttachThreadInput(t1, t3, False)
    time.sleep(0.20)


def _send_key(vk: int, shift: bool = False, ctrl: bool = False, alt: bool = False, wait: float = 0.45) -> None:
    user32 = ctypes.windll.user32
    if ctrl:
        user32.keybd_event(_VK_CONTROL, 0, 0, 0)
    if alt:
        user32.keybd_event(_VK_MENU, 0, 0, 0)
    if shift:
        user32.keybd_event(_VK_SHIFT, 0, 0, 0)
    user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.04)
    user32.keybd_event(vk, 0, 2, 0)
    if shift:
        user32.keybd_event(_VK_SHIFT, 0, 2, 0)
    if alt:
        user32.keybd_event(_VK_MENU, 0, 2, 0)
    if ctrl:
        user32.keybd_event(_VK_CONTROL, 0, 2, 0)
    if wait > 0:
        time.sleep(wait)


def _enum_dialog_controls(dlg: int) -> list[tuple[int, str, str]]:
    user32 = ctypes.windll.user32
    ctrls: list[tuple[int, str, str]] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def ec(ch, _lp):
        if user32.IsWindowVisible(ch):
            cls = ctypes.create_unicode_buffer(128)
            txt = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(ch, cls, 128)
            user32.GetWindowTextW(ch, txt, 256)
            sc = cls.value.split(".")[1] if "." in cls.value else cls.value
            ctrls.append((int(ch), sc, txt.value))
        return True

    user32.EnumChildWindows(dlg, enum_proc(ec), 0)
    return ctrls


def _find_etabs_dialog(main_hwnd: int, etabs_pid: int) -> int | None:
    """Find a visible modal dialog belonging to the target ETABS process.

    Untitled windows are skipped: on ETABS 22.7.0 an expanded menu (ToolStripDropDown)
    is a visible, untitled top-level window owned by the main window, and treating it as
    the dialog made Set Elevation View / Show Shell Loads act on the menu (Track 4 live QA).
    Real ETABS dialogs always carry a title, so callers simply keep polling until it shows.
    """
    user32 = ctypes.windll.user32
    fg = int(user32.GetForegroundWindow())
    if (
        fg
        and fg != main_hwnd
        and _is_window_open(fg)
        and _window_pid(fg) == etabs_pid
        and _window_text(fg).strip()
    ):
        return fg

    owned: list[int] = []
    other: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lp):
        h = int(hwnd)
        if h == main_hwnd or not user32.IsWindowVisible(h):
            return True
        if _window_pid(h) != etabs_pid:
            return True
        if not _window_text(h).strip():
            return True
        owner = int(user32.GetWindow(h, _GW_OWNER) or 0)
        if owner == main_hwnd:
            owned.append(h)
        elif owner:
            other.append(h)
        return True

    user32.EnumWindows(enum_proc(cb), 0)
    if owned:
        return owned[0]
    if other:
        return other[0]
    return None


def _wait_for_dialog(main_hwnd: int, etabs_pid: int, timeout_s: float = 2.2) -> int | None:
    deadline = time.monotonic() + max(0.05, timeout_s)
    while time.monotonic() < deadline:
        dlg = _find_etabs_dialog(main_hwnd, etabs_pid)
        if dlg:
            return dlg
        time.sleep(0.06)
    return None


def _wait_for_dialog_close(dlg: int, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + max(0.05, timeout_s)
    while time.monotonic() < deadline:
        if not _is_window_open(dlg):
            return True
        time.sleep(0.06)
    return not _is_window_open(dlg)


def _post_close_window(dlg: int) -> None:
    ctypes.windll.user32.PostMessageW(dlg, _WM_CLOSE, 0, 0)


def _click_btn_win32(dlg: int, name: str) -> bool:
    """Click a dialog button by caption with Win32 BM_CLICK only (no UIA)."""
    user32 = ctypes.windll.user32
    wanted = _normalize_control_label(name)
    for ch, sc, txt in _enum_dialog_controls(dlg):
        if sc == "Button" and _normalize_control_label(txt) == wanted:
            user32.SendMessageW(ch, _BM_CLICK, 0, 0)
            time.sleep(0.14)
            return True
    return False


def _click_btn(dlg: int, name: str) -> bool:
    if _click_btn_win32(dlg, name):
        return True
    # Fallback via UIA Button InvokePattern
    return _invoke_uia_control(dlg, (name,)) is not None


def _dismiss_dialog(dlg: int, timeout_s: float = 1.2) -> bool:
    """Force-dismiss an open ETABS modal dialog via Cancel/Close -> WM_CLOSE -> Esc.

    ETABS 22.7.0 names the cancel button "Close" in Set Elevation View / Show Shell Loads.
    """
    if not _is_window_open(dlg):
        return True
    for btn in ("Cancel", "Close"):
        try:
            if _click_btn(dlg, btn) and _wait_for_dialog_close(dlg, timeout_s=min(0.45, timeout_s)):
                return True
        except Exception:
            pass
        if not _is_window_open(dlg):
            return True
    if _is_window_open(dlg):
        try:
            _post_close_window(dlg)
            if _wait_for_dialog_close(dlg, timeout_s=min(0.45, timeout_s)):
                return True
        except Exception:
            pass
    if _is_window_open(dlg):
        try:
            _force_foreground(dlg)
            _send_key(_VK_ESCAPE, wait=0.25)
        except Exception:
            pass
    return not _is_window_open(dlg)


def _start_trigger(trigger_fn: Callable[[], object]) -> tuple[threading.Thread, dict]:
    """Run a dialog trigger on a daemon thread (with its own COM apartment) and return at once."""
    box: dict = {}

    def run() -> None:
        try:
            try:
                import comtypes

                comtypes.CoInitialize()
            except Exception:
                pass
            box["result"] = trigger_fn()
        except Exception as exc:  # surfaced to the caller if no dialog opened
            box["error"] = exc

    th = threading.Thread(target=run, name="etabs-mcp-dialog-trigger", daemon=True)
    th.start()
    return th, box


@contextmanager
def _managed_dialog(
    main_hwnd: int,
    etabs_pid: int,
    trigger_fn: Callable[[], object],
    *,
    expected_titles: tuple[str, ...] = (),
    timeout_s: float = _DEFAULT_DIALOG_TIMEOUT_S,
    action_name: str = "ETABS dialog",
):
    """Open an ETABS modal dialog with strict timeout and guaranteed cleanup in `finally`.

    `trigger_fn` runs on a helper thread: on ETABS 22.7.0 a UIA Invoke of "View > Set 3D
    View..." (and the 3-d toolbar button) does not return until the modal dialog closes, which
    used to hang the whole tool until a person pressed OK. The dialog is driven from this thread
    and the trigger thread finishes once the dialog is closed.
    """
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    trigger_thread, trigger_box = _start_trigger(trigger_fn)
    open_deadline = time.monotonic() + max(0.2, min(8.5, deadline - time.monotonic()))
    dlg = None
    trigger_done_deadline: float | None = None
    while True:
        now = time.monotonic()
        remaining = open_deadline - now
        if trigger_done_deadline is not None:
            remaining = min(remaining, trigger_done_deadline - now)
        dlg = _wait_for_dialog(main_hwnd, etabs_pid, timeout_s=max(0.05, min(0.25, remaining)))
        if dlg or remaining <= 0:
            break
        if "error" in trigger_box:
            break  # trigger raised: no dialog is coming
        if not trigger_thread.is_alive() and trigger_box.get("result") is None and trigger_done_deadline is None:
            # Trigger finished with None (failed lookup or hotkey): give hotkeys a brief grace window
            trigger_done_deadline = time.monotonic() + 0.35
        time.sleep(0.03)
    if not dlg:
        trigger_thread.join(timeout=1.5)
    else:
        trigger_thread.join(timeout=0.3)
    if "error" in trigger_box and not dlg:
        raise trigger_box["error"]
    trigger_result = trigger_box.get("result")

    state: dict = {
        "hwnd": dlg,
        "title": _window_text(dlg) if dlg else "",
        "trigger": trigger_result,
        "wrong_dialog_title": "",
        "dismissed_on_error": False,
        "timed_out": False,
        "deadline": deadline,
        "action_name": action_name,
    }

    if dlg and expected_titles and not _dialog_title_matches(state["title"], expected_titles):
        state["wrong_dialog_title"] = state["title"]
        _dismiss_dialog(dlg)
        state["dismissed_on_error"] = True
        state["hwnd"] = None
        dlg = None

    failed = False
    try:
        yield state
    except Exception:
        failed = True
        raise
    finally:
        active_dlg = state.get("hwnd") or dlg
        if active_dlg and _is_window_open(active_dlg):
            if not failed:
                rem = max(0.05, min(1.0, deadline - time.monotonic()))
                closed = _wait_for_dialog_close(active_dlg, timeout_s=rem)
            else:
                closed = False
            if not closed and _is_window_open(active_dlg):
                if not failed and time.monotonic() >= deadline:
                    state["timed_out"] = True
                _dismiss_dialog(active_dlg)
                state["dismissed_on_error"] = True
        if trigger_thread.is_alive():
            trigger_thread.join(timeout=1.0)


def _get_uia():
    import comtypes.client

    uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
    uia = comtypes.client.CreateObject(
        "{ff48dba4-60ef-4201-aa87-54103eef594e}",
        interface=uia_mod.IUIAutomation,
    )
    return uia_mod, uia


def _uia_find_all_elements(root, uia_mod, uia, control_type_id: int | None = None, scope: int | None = None) -> list:
    cond = (
        uia.CreatePropertyCondition(uia_mod.UIA_ControlTypePropertyId, control_type_id)
        if control_type_id is not None
        else uia.CreateTrueCondition()
    )
    arr = root.FindAll(uia_mod.TreeScope_Descendants if scope is None else scope, cond)
    if not arr:
        return []
    return [arr.GetElement(i) for i in range(arr.Length)]


def _select_listbox_uia(dlg: int, target: str) -> bool:
    """Select an item in a WinForms ListBox/ListView/DataGrid using UIA SelectionItemPattern."""
    try:
        uia_mod, uia = _get_uia()
        root = uia.ElementFromHandle(dlg)
        candidates: list[tuple[str, object]] = []
        for ctype in (uia_mod.UIA_ListItemControlTypeId, uia_mod.UIA_DataItemControlTypeId):
            for el in _uia_find_all_elements(root, uia_mod, uia, ctype):
                name = str(el.CurrentName or "").strip()
                if not name:
                    try:
                        val_pat = el.GetCurrentPattern(uia_mod.UIA_ValuePatternId).QueryInterface(
                            uia_mod.IUIAutomationValuePattern
                        )
                        name = str(val_pat.CurrentValue or "").strip()
                    except Exception:
                        pass
                if name:
                    candidates.append((name, el))
        if not candidates:
            return False
        idx = _match_item_index([c[0] for c in candidates], target)
        if idx is None:
            return False
        el = candidates[idx][1]
        try:
            scroll = el.GetCurrentPattern(uia_mod.UIA_ScrollItemPatternId).QueryInterface(
                uia_mod.IUIAutomationScrollItemPattern
            )
            scroll.ScrollIntoView()
        except Exception:
            pass
        sel = el.GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId).QueryInterface(
            uia_mod.IUIAutomationSelectionItemPattern
        )
        sel.Select()
        time.sleep(0.14)
        # ETABS 22.7.0 WinForms lists answer Select() without moving the selection
        # (Set Elevation View stayed on "A"), so only report success after reading it back.
        return bool(sel.CurrentIsSelected)
    except Exception:
        return False


def _select_listbox(dlg: int, target: str) -> bool:
    """Select `target` in an ETABS dialog list (Win32 LISTBOX first, then UIA), verified by read-back."""
    user32 = ctypes.windll.user32
    wanted_raw = str(target or "").strip()
    if not wanted_raw:
        return False

    for ch, sc, _txt in _enum_dialog_controls(dlg):
        if "LISTBOX" not in sc.upper():
            continue
        # 1. Exact string match via Win32 LB_FINDSTRINGEXACT
        exact_idx = int(user32.SendMessageW(ch, _LB_FINDSTRINGEXACT, -1, wanted_raw))
        if exact_idx >= 0:
            chosen = exact_idx
        else:
            cnt = int(user32.SendMessageW(ch, _LB_GETCOUNT, 0, 0))
            items: list[str] = []
            for i in range(cnt):
                b = ctypes.create_unicode_buffer(256)
                user32.SendMessageW(ch, _LB_GETTEXT, i, b)
                items.append(b.value)
            chosen = _match_item_index(items, wanted_raw)
        if chosen is not None and chosen >= 0:
            user32.SendMessageW(ch, _LB_SETCURSEL, chosen, 0)
            user32.SendMessageW(
                user32.GetParent(ch),
                _WM_COMMAND,
                (_LBN_SELCHANGE << 16) | (user32.GetDlgCtrlID(ch) & 0xFFFF),
                ch,
            )
            time.sleep(0.16)
            if int(user32.SendMessageW(ch, _LB_GETCURSEL, 0, 0)) == chosen:
                return True
    return _select_listbox_uia(dlg, target)


def _select_combo_uia(dlg: int, target: str) -> bool:
    """Select an item in an ETABS ComboBox via UIA ExpandCollapse + SelectionItemPattern."""
    try:
        uia_mod, uia = _get_uia()
        root = uia.ElementFromHandle(dlg)
        combos = _uia_find_all_elements(root, uia_mod, uia, uia_mod.UIA_ComboBoxControlTypeId)
        for combo in combos:
            try:
                if not combo.CurrentIsEnabled:
                    continue
            except Exception:
                pass
            exp = None
            expanded = False
            try:
                try:
                    exp = combo.GetCurrentPattern(uia_mod.UIA_ExpandCollapsePatternId).QueryInterface(
                        uia_mod.IUIAutomationExpandCollapsePattern
                    )
                    exp.Expand()
                    expanded = True
                    time.sleep(0.12)
                except Exception:
                    exp = None
                items_el = _uia_find_all_elements(combo, uia_mod, uia, uia_mod.UIA_ListItemControlTypeId)
                names = [str(el.CurrentName or "").strip() for el in items_el]
                idx = _match_item_index(names, target)
                if idx is not None:
                    sel = items_el[idx].GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId).QueryInterface(
                        uia_mod.IUIAutomationSelectionItemPattern
                    )
                    sel.Select()
                    time.sleep(0.14)
                    return True
            finally:
                if expanded and exp is not None:
                    try:
                        exp.Collapse()
                    except Exception:
                        pass
    except Exception:
        return False
    return False


def _select_combo(dlg: int, target: str) -> bool:
    """Select `target` in an ETABS dialog combobox using exact/token match (Win32 + UIA)."""
    user32 = ctypes.windll.user32
    wanted_raw = str(target or "").strip()
    if not wanted_raw:
        return False

    for ch, sc, _txt in _enum_dialog_controls(dlg):
        if "COMBOBOX" not in sc.upper():
            continue
        if not user32.IsWindowEnabled(ch):
            continue
        exact_idx = int(user32.SendMessageW(ch, _CB_FINDSTRINGEXACT, -1, wanted_raw))
        if exact_idx >= 0:
            chosen = exact_idx
        else:
            cnt = int(user32.SendMessageW(ch, _CB_GETCOUNT, 0, 0))
            items: list[str] = []
            for i in range(cnt):
                b = ctypes.create_unicode_buffer(256)
                user32.SendMessageW(ch, _CB_GETLBTEXT, i, b)
                items.append(b.value)
            chosen = _match_item_index(items, wanted_raw)
        if chosen is not None and chosen >= 0:
            ctrl_id = user32.GetDlgCtrlID(ch) & 0xFFFF
            parent = user32.GetParent(ch)
            user32.SendMessageW(ch, _CB_SETCURSEL, chosen, 0)
            user32.SendMessageW(parent, _WM_COMMAND, (_CBN_SELENDOK << 16) | ctrl_id, ch)
            user32.SendMessageW(parent, _WM_COMMAND, (_CBN_SELCHANGE << 16) | ctrl_id, ch)
            user32.SendMessageW(ch, _WM_REFLECT_COMMAND, (_CBN_SELCHANGE << 16) | ctrl_id, ch)
            time.sleep(0.16)
            if int(user32.SendMessageW(ch, _CB_GETCURSEL, 0, 0)) == chosen:
                return True

    return _select_combo_uia(dlg, wanted_raw)


def _click_radio(dlg: int, label: str) -> bool:
    """Choose a radio/option button by caption (Win32 BM_CLICK), verified via UIA when available."""
    user32 = ctypes.windll.user32
    wanted = _normalize_control_label(label)
    hit = None
    for ch, sc, txt in _enum_dialog_controls(dlg):
        if sc == "Button" and _normalize_control_label(txt) == wanted:
            hit = ch
            break
    if hit is None:
        return False
    if not user32.IsWindowEnabled(hit):
        return False
    user32.SendMessageW(hit, _BM_CLICK, 0, 0)
    time.sleep(0.14)
    try:
        uia_mod, uia = _get_uia()
        el = uia.ElementFromHandle(hit)
        sel = el.GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId).QueryInterface(
            uia_mod.IUIAutomationSelectionItemPattern
        )
        if not sel.CurrentIsSelected:
            sel.Select()
            time.sleep(0.14)
        return bool(sel.CurrentIsSelected)
    except Exception:
        return True  # clicked; read-back not available


def _set_checkbox_uia(dlg: int, label: str, desired: bool) -> bool:
    """Safely set an ETABS WinForms checkbox using UIA TogglePattern (avoids BM_GETCHECK quirk)."""
    try:
        uia_mod, uia = _get_uia()
        root = uia.ElementFromHandle(dlg)
        cond = uia.CreatePropertyCondition(uia_mod.UIA_NamePropertyId, label)
        el = root.FindFirst(uia_mod.TreeScope_Descendants, cond)
        if not el:
            wanted = _normalize_control_label(label)
            for cb in _uia_find_all_elements(root, uia_mod, uia, uia_mod.UIA_CheckBoxControlTypeId):
                if _normalize_control_label(cb.CurrentName) == wanted:
                    el = cb
                    break
        if not el:
            return False
        tp = el.GetCurrentPattern(uia_mod.UIA_TogglePatternId).QueryInterface(uia_mod.IUIAutomationTogglePattern)
        is_on = bool(tp.CurrentToggleState == 1)
        if is_on != bool(desired):
            tp.Toggle()
            time.sleep(0.12)
        return True
    except Exception:
        return False


def _invoke_uia_control(hwnd: int, candidate_names: tuple[str, ...]) -> str | None:
    """Invoke a toolbar/menu button by Name or HelpText (tooltip) via UIA InvokePattern."""
    try:
        uia_mod, uia = _get_uia()
        root = uia.ElementFromHandle(hwnd)
        raw_names = [str(n) for n in candidate_names if str(n).strip()]
        wanted = [_normalize_control_label(n) for n in raw_names]
        if not wanted:
            return None

        # Single combined FindAll across interactive control types avoids 10+ full-tree UIA scans.
        cond_btn = uia.CreatePropertyCondition(uia_mod.UIA_ControlTypePropertyId, uia_mod.UIA_ButtonControlTypeId)
        cond_mi = uia.CreatePropertyCondition(uia_mod.UIA_ControlTypePropertyId, uia_mod.UIA_MenuItemControlTypeId)
        cond_sb = uia.CreatePropertyCondition(uia_mod.UIA_ControlTypePropertyId, uia_mod.UIA_SplitButtonControlTypeId)
        or_cond = uia.CreateOrCondition(cond_btn, uia.CreateOrCondition(cond_mi, cond_sb))
        arr = root.FindAll(uia_mod.TreeScope_Descendants, or_cond)
        if not arr or arr.Length == 0:
            return None

        elements: list[tuple[object, str, str]] = []
        for i in range(arr.Length):
            el = arr.GetElement(i)
            try:
                elements.append((el, str(el.CurrentName or ""), str(el.CurrentHelpText or "")))
            except Exception:
                continue

        # 1. Exact Name match
        raw_set = set(raw_names)
        for el, cur_name, _cur_help in elements:
            if cur_name in raw_set:
                try:
                    inv = el.GetCurrentPattern(uia_mod.UIA_InvokePatternId).QueryInterface(
                        uia_mod.IUIAutomationInvokePattern
                    )
                    inv.Invoke()
                    time.sleep(0.30)
                    return cur_name
                except Exception:
                    continue

        # 2. Normalized Name or HelpText (tooltip) match
        wanted_set = set(wanted)
        for el, cur_name, cur_help in elements:
            lbl_name = _normalize_control_label(cur_name)
            lbl_help = _normalize_control_label(cur_help)
            if lbl_name in wanted_set or (lbl_help and lbl_help in wanted_set):
                try:
                    inv = el.GetCurrentPattern(uia_mod.UIA_InvokePatternId).QueryInterface(
                        uia_mod.IUIAutomationInvokePattern
                    )
                    inv.Invoke()
                    time.sleep(0.30)
                    return cur_name or cur_help
                except Exception:
                    continue
    except Exception:
        return None
    return None


def _find_etabs_menu_popups(main_hwnd: int, etabs_pid: int) -> list[int]:
    """Find visible top-level menu popup windows (ToolStripDropDown) belonging to ETABS."""
    if not etabs_pid:
        return []
    user32 = ctypes.windll.user32
    popups: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _lp):
        h = int(h)
        if h != main_hwnd and user32.IsWindowVisible(h) and _window_pid(h) == etabs_pid:
            if not _window_text(h).strip():
                popups.append(h)
        return True

    user32.EnumWindows(enum_proc(cb), 0)
    return popups


def _invoke_uia_menu_path(hwnd: int, menu_path: tuple[str, ...]) -> str | None:
    """Navigate ETABS's top MenuBar via UIA ExpandCollapse + InvokePattern (no mouse coordinates)."""
    if not menu_path:
        return None
    expanded_items: list[object] = []
    succeeded = False
    try:
        uia_mod, uia = _get_uia()
        root = uia.ElementFromHandle(hwnd)
        children_scope = getattr(uia_mod, "TreeScope_Children", None)

        # Prefer the application MenuBar over the window's "System" MenuBar.
        # Check direct children first (0.06s vs 2.5s full-window TreeScope_Descendants).
        menu_bars = []
        if children_scope is not None:
            try:
                menu_bars = _uia_find_all_elements(
                    root, uia_mod, uia, uia_mod.UIA_MenuBarControlTypeId, scope=children_scope
                )
            except TypeError:
                menu_bars = []
        app_bars = [b for b in menu_bars if _normalize_control_label(b.CurrentName) != "system"]
        if not app_bars:
            menu_bars = _uia_find_all_elements(root, uia_mod, uia, uia_mod.UIA_MenuBarControlTypeId)
            app_bars = [b for b in menu_bars if _normalize_control_label(b.CurrentName) != "system"]
        container = app_bars[0] if app_bars else (menu_bars[0] if menu_bars else root)
        etabs_pid = _window_pid(hwnd) if hwnd else 0
        invoked_trail: list[str] = []

        for step_idx, raw_label in enumerate(menu_path):
            wanted = _normalize_control_label(raw_label)
            is_last = step_idx == len(menu_path) - 1
            match_el = None

            # Search direct children of container and any visible ETABS menu popups first
            # (fast) before falling back to full-window descendants.
            fast_roots = [container]
            if step_idx > 0 and etabs_pid:
                for ph in _find_etabs_menu_popups(hwnd, etabs_pid):
                    try:
                        fast_roots.append(uia.ElementFromHandle(ph))
                    except Exception:
                        pass

            if children_scope is not None:
                for sroot in fast_roots:
                    try:
                        items = _uia_find_all_elements(
                            sroot, uia_mod, uia, uia_mod.UIA_MenuItemControlTypeId, scope=children_scope
                        )
                    except TypeError:
                        items = []
                    for el in items:
                        if _normalize_control_label(el.CurrentName) == wanted:
                            match_el = el
                            break
                    if match_el is not None:
                        break

            if match_el is None:
                search_roots = [container] if step_idx == 0 else [*fast_roots, root]
                for sroot in search_roots:
                    for el in _uia_find_all_elements(sroot, uia_mod, uia, uia_mod.UIA_MenuItemControlTypeId):
                        if _normalize_control_label(el.CurrentName) == wanted:
                            match_el = el
                            break
                    if match_el is not None:
                        break
            if match_el is None:
                return None

            invoked_trail.append(str(match_el.CurrentName or raw_label))
            if is_last:
                inv = match_el.GetCurrentPattern(uia_mod.UIA_InvokePatternId).QueryInterface(
                    uia_mod.IUIAutomationInvokePattern
                )
                inv.Invoke()
                succeeded = True
                time.sleep(0.30)
                return " > ".join(invoked_trail)

            exp = match_el.GetCurrentPattern(uia_mod.UIA_ExpandCollapsePatternId).QueryInterface(
                uia_mod.IUIAutomationExpandCollapsePattern
            )
            exp.Expand()
            expanded_items.append(exp)
            container = match_el
            time.sleep(0.16)
    except Exception:
        return None
    finally:
        # Collapse any menus left expanded ONLY on early exit/failure.
        # Invoking a leaf menu item already closes the dropdown; calling Collapse()
        # concurrently with the opened modal dialog can corrupt ETABS's MenuBar state.
        if not succeeded:
            for exp in reversed(expanded_items):
                try:
                    exp.Collapse()
                except Exception:
                    pass
    return None


def _get_active_viewport_title(hwnd: int) -> str:
    """Read the active ETABS viewport tab title via UIA TabItem, status bar, or Win32 panes."""
    # 1. Try UIA selected TabItem matching an ETABS viewport title
    try:
        uia_mod, uia = _get_uia()
        root = uia.ElementFromHandle(hwnd)
        selected_views: list[str] = []
        for tab in _uia_find_all_elements(root, uia_mod, uia, uia_mod.UIA_TabItemControlTypeId):
            name = str(tab.CurrentName or "").strip()
            if not name:
                continue
            low = name.lower()
            if not any(low.startswith(p) for p in _VIEW_PREFIXES):
                continue
            try:
                sel = tab.GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId).QueryInterface(
                    uia_mod.IUIAutomationSelectionItemPattern
                )
                if sel.CurrentIsSelected:
                    selected_views.append(name)
            except Exception:
                continue
        if selected_views:
            return selected_views[0]
    except Exception:
        pass

    # 2. Win32 viewport child titles, disambiguated by ETABS's bottom-left status bar
    #    (status bar identifies WHICH pane is active in side-by-side layouts, while the
    #    viewport child window itself carries the full overlay suffix like
    #    "Plan View - Story1 - Z = 3 (m)  Uniform Loads Gravity  (DL)  [kN/m²]").
    status_title = _get_status_bar_active_view(hwnd)
    norm_status = " ".join(status_title.lower().split()) if status_title else ""

    try:
        user32 = ctypes.windll.user32
        pane = _get_main_pane_rect(hwnd)
        rr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rr))
        matches: list[tuple[int, int, str]] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def ec(ch, _lp):
            if not user32.IsWindowVisible(ch):
                return True
            txt = _window_text(int(ch)).strip()
            if not txt:
                return True
            low = txt.lower()
            if not any(low.startswith(p) for p in _VIEW_PREFIXES):
                return True
            r = wintypes.RECT()
            user32.GetWindowRect(ch, ctypes.byref(r))
            ch_w, ch_h = r.right - r.left, r.bottom - r.top
            if ch_w < 200 or ch_h < 150:
                return True  # skip tiny status-bar label; handled separately via status_title
            norm_txt = " ".join(low.split())
            score = 1
            if norm_status and (norm_txt == norm_status or norm_txt.startswith(norm_status + " ")):
                score = 5
            elif pane is not None:
                xr, yr = r.left - rr.left, r.top - rr.top
                if abs(xr - pane[0]) <= 30 and abs(yr - pane[1]) <= 40:
                    score = 3
                elif xr >= pane[0] - 20:
                    score = 2
            matches.append((score, len(txt), txt))
            return True

        user32.EnumChildWindows(hwnd, enum_proc(ec), 0)
        if matches:
            matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return matches[0][2]
    except Exception:
        pass

    if status_title:
        return status_title

    return ""


# ---------------------------------------------------------------------------
# Screenshot capture helpers
# ---------------------------------------------------------------------------


def _capture_to_png_bytes(
    hwnd: int,
    max_width: int = 1600,
    client_area_only: bool = False,
    crop_active_pane: bool = False,
    restore_if_minimized: bool = False,
) -> tuple[bytes, int, int, int, int, str, bool]:
    user32, _, _ = diagnostics._win32()
    if restore_if_minimized and user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
        time.sleep(0.45)
    if user32.IsIconic(hwnd):
        raise com.EtabsError("The ETABS window is minimized. Restore the window or pass restore_if_minimized=true.")
    return diagnostics._capture_hwnd_to_png(
        hwnd, max_width=max_width, client_area_only=client_area_only, crop_active_pane=crop_active_pane
    )


def _etabs_hwnd() -> tuple[int, str, int]:
    pin = session.pinned()
    pid = pin.pid if pin is not None else session._resolve_target_pid(None)
    for instance in diagnostics.enumerate_etabs_processes():
        if instance.pid == pid:
            if instance.hwnd is None:
                raise com.EtabsError(f"ETABS PID {pid} has no main window.")
            return instance.hwnd, instance.window_title, pid
    raise com.EtabsError(f"ETABS PID {pid} is no longer running. Call get_context to select a running instance.")


# ---------------------------------------------------------------------------
# Hardened view & diagram drivers (UIA + verified dialogs + tab verification)
# ---------------------------------------------------------------------------


def _trigger_with_fallbacks(
    hwnd: int,
    etabs_pid: int,
    triggers: list[tuple[str, Callable[[], object]]],
    *,
    expected_titles: tuple[str, ...],
    timeout_s: float = _DEFAULT_DIALOG_TIMEOUT_S,
    action_name: str,
    on_dialog: Callable[[int, dict], dict],
) -> dict:
    """Try ordered UIA/menu/hotkey triggers until the expected dialog opens and runs safely."""
    last_state: dict = {"dialog_handled": False, "via": None, "dismissed_on_error": False, "wrong_dialog_title": ""}
    per_try_timeout = max(2.0, min(timeout_s, _DEFAULT_DIALOG_TIMEOUT_S))

    for via_label, fn in triggers:
        with _managed_dialog(
            hwnd,
            etabs_pid,
            fn,
            expected_titles=expected_titles,
            timeout_s=per_try_timeout,
            action_name=action_name,
        ) as dlg_state:
            dlg = dlg_state["hwnd"]
            if dlg:
                res = on_dialog(dlg, dlg_state)
                res.setdefault("via", dlg_state["trigger"] or via_label)
                res.setdefault("dialog_handled", True)
                res.setdefault("dialog_title", dlg_state["title"])
                res["dismissed_on_error"] = dlg_state["dismissed_on_error"]
                return res
            last_state = {
                "dialog_handled": False,
                "via": dlg_state["trigger"] or via_label,
                "dismissed_on_error": dlg_state["dismissed_on_error"],
                "wrong_dialog_title": dlg_state["wrong_dialog_title"],
            }
    return last_state


def _apply_view_mode(
    hwnd: int,
    etabs_pid: int,
    mode: Literal["3d", "plan", "elevation"],
    story_or_grid: str = "",
    dialog_timeout_s: float = _DEFAULT_DIALOG_TIMEOUT_S,
) -> dict:
    _force_foreground(hwnd)

    if mode == "3d":
        # ETABS 22.7.0 always opens the modal "Set 3D View" dialog (menu and 3-d toolbar button),
        # and its UIA provider times out, so it is driven with Win32 buttons only:
        # Fast View "3d" (standard isometric angles) then OK.
        triggers_3d: list[tuple[str, Callable[[], object]]] = [
            ("uia:menu", lambda: _invoke_uia_menu_path(hwnd, ("View", "Set 3D View..."))),
            ("uia:toolbar", lambda: _invoke_uia_control(hwnd, ("Set 3D View", "Set 3-D View", "3-d", "3D"))),
        ]

        def handle_3d(dlg: int, _state: dict) -> dict:
            fast = _click_btn_win32(dlg, "3d")
            ok_clicked = _click_btn_win32(dlg, "OK")
            _wait_for_dialog_close(dlg, timeout_s=1.8)
            time.sleep(0.35)
            return {"selected": fast, "ok_clicked": ok_clicked}

        res = _trigger_with_fallbacks(
            hwnd,
            etabs_pid,
            triggers_3d,
            expected_titles=("3d view", "3-d view"),
            timeout_s=dialog_timeout_s,
            action_name="Set 3D View",
            on_dialog=handle_3d,
        )
        tab_title = _get_active_viewport_title(hwnd)
        return {
            "mode": "3d",
            "selected": bool(res.get("selected", False)),
            "dialog_handled": bool(res.get("dialog_handled", False)),
            "via": res.get("via"),
            "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
            "active_tab_title": tab_title,
            "verified": _verify_view_title(tab_title, "3d") if tab_title else None,
        }

    if mode == "plan":
        triggers: list[tuple[str, Callable[[], object]]] = [
            ("uia:toolbar", lambda: _invoke_uia_control(hwnd, ("Set Plan View...", "Set Plan View", "Plan"))),
            ("uia:menu", lambda: _invoke_uia_menu_path(hwnd, ("View", "Set Plan View..."))),
            ("hotkey:Ctrl+Shift+F2", lambda: _send_key(_VK_F2, shift=True, ctrl=True, wait=0.45)),
        ]

        def handle_plan(dlg: int, _state: dict) -> dict:
            selected = _select_listbox(dlg, story_or_grid) if story_or_grid else True
            ok_clicked = _click_btn(dlg, "OK")
            _wait_for_dialog_close(dlg, timeout_s=1.8)
            time.sleep(0.35)
            return {"selected": selected, "ok_clicked": ok_clicked}

        res = _trigger_with_fallbacks(
            hwnd,
            etabs_pid,
            triggers,
            expected_titles=("plan",),
            timeout_s=dialog_timeout_s,
            action_name="Set Plan View",
            on_dialog=handle_plan,
        )
        tab_title = _get_active_viewport_title(hwnd)
        return {
            "mode": "plan",
            "story": story_or_grid,
            "selected": bool(res.get("selected", False)),
            "dialog_handled": bool(res.get("dialog_handled", False)),
            "via": res.get("via"),
            "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
            "active_tab_title": tab_title,
            "verified": _verify_view_title(tab_title, "plan", story_or_grid) if tab_title else None,
        }

    # elevation
    triggers = [
        ("uia:menu", lambda: _invoke_uia_menu_path(hwnd, ("View", "Set Elevation View..."))),
        ("uia:toolbar", lambda: _invoke_uia_control(hwnd, ("Set Elevation View...", "Set Elevation View", "Elev", "Elevation"))),
        ("hotkey:Ctrl+Shift+F3", lambda: _send_key(_VK_F3, shift=True, ctrl=True, wait=0.45)),
    ]

    def handle_elev(dlg: int, _state: dict) -> dict:
        selected = _select_listbox(dlg, story_or_grid) if story_or_grid else True
        ok_clicked = _click_btn(dlg, "OK")
        _wait_for_dialog_close(dlg, timeout_s=1.8)
        time.sleep(0.35)
        return {"selected": selected, "ok_clicked": ok_clicked}

    res = _trigger_with_fallbacks(
        hwnd,
        etabs_pid,
        triggers,
        expected_titles=("elevation",),
        timeout_s=dialog_timeout_s,
        action_name="Set Elevation View",
        on_dialog=handle_elev,
    )
    tab_title = _get_active_viewport_title(hwnd)
    return {
        "mode": "elevation",
        "grid": story_or_grid,
        "selected": bool(res.get("selected", False)),
        "dialog_handled": bool(res.get("dialog_handled", False)),
        "via": res.get("via"),
        "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
        "active_tab_title": tab_title,
        "verified": _verify_view_title(tab_title, "elevation", story_or_grid) if tab_title else None,
    }


def _apply_display_options(
    hwnd: int,
    etabs_pid: int,
    extrude_frames: bool | None = None,
    extrude_shells: bool | None = None,
    dialog_timeout_s: float = _DEFAULT_DIALOG_TIMEOUT_S,
) -> dict:
    _force_foreground(hwnd)
    with _managed_dialog(
        hwnd,
        etabs_pid,
        lambda: _send_key(ord("W"), ctrl=True, wait=0.45),
        expected_titles=("view option", "set display", "display option"),
        timeout_s=dialog_timeout_s,
        action_name="Set View Options",
    ) as dlg_state:
        dlg = dlg_state["hwnd"]
        if not dlg:
            return {"dialog_opened": False, "dismissed_on_error": dlg_state["dismissed_on_error"]}
        changed: dict[str, bool] = {}
        if extrude_frames is not None:
            changed["extrude_frames"] = _set_checkbox_uia(dlg, "Extrude Frames", extrude_frames)
        if extrude_shells is not None:
            changed["extrude_shells"] = _set_checkbox_uia(dlg, "Extrude Shells", extrude_shells)
        _click_btn(dlg, "OK")
        _wait_for_dialog_close(dlg, timeout_s=1.8)
        time.sleep(0.35)
        return {
            "dialog_opened": True,
            "changed": changed,
            "dismissed_on_error": dlg_state["dismissed_on_error"],
        }


def _apply_result_display(
    model,
    hwnd: int,
    etabs_pid: int,
    kind: Literal["undeformed", "loads", "deformed", "frame_forces", "reactions", "design"],
    case_or_combo: str = "",
    is_combo: bool | None = None,
    load_object_type: Literal["shell", "frame"] = "shell",
    component: Literal["M3", "M2", "V2", "V3", "P", "T"] = "M3",
    show_values: bool | None = None,
    reaction_plot: Literal["tabulated", "arrows"] = "tabulated",
    design_type: Literal["concrete", "steel"] = "concrete",
    dialog_timeout_s: float = _DEFAULT_DIALOG_TIMEOUT_S,
) -> dict:
    if is_combo is None and case_or_combo and kind in ("deformed", "frame_forces", "reactions"):
        try:
            _, combos = com.check(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
            is_combo = case_or_combo in set(combos or ())
        except Exception:
            is_combo = False

    _force_foreground(hwnd)

    if kind == "undeformed":
        via = _invoke_uia_menu_path(hwnd, ("Display", "Undeformed Shape"))
        if not via:
            _send_key(_VK_F4, wait=0.45)
            via = "hotkey:F4"
        else:
            time.sleep(0.25)
        return {"kind": "undeformed", "via": via, "active_tab_title": _get_active_viewport_title(hwnd)}

    if kind == "design":
        design_menu = "Concrete Frame Design" if design_type == "concrete" else "Steel Frame Design"
        triggers_design: list[tuple[str, Callable[[], object]]] = [
            ("uia:menu", lambda: _invoke_uia_menu_path(hwnd, ("Design", design_menu, "Display Design Info..."))),
        ]

        def handle_design(dlg: int, _state: dict) -> dict:
            ok_clicked = _click_btn(dlg, "OK")
            _wait_for_dialog_close(dlg, timeout_s=2.0)
            time.sleep(0.60)
            return {"ok_clicked": ok_clicked}

        res = _trigger_with_fallbacks(
            hwnd,
            etabs_pid,
            triggers_design,
            expected_titles=("design", "display"),
            timeout_s=dialog_timeout_s,
            action_name=f"Display {design_type.title()} Design Info",
            on_dialog=handle_design,
        )
        via = res.get("via")
        if not res.get("dialog_handled"):
            vk = _VK_F6 if design_type == "concrete" else _VK_F5
            _send_key(vk, shift=True, wait=0.85)
            via = "hotkey:Shift+F6" if design_type == "concrete" else "hotkey:Shift+F5"
        return {
            "kind": "design",
            "design_type": design_type,
            "via": via,
            "dialog_handled": bool(res.get("dialog_handled", False)),
            "active_tab_title": _get_active_viewport_title(hwnd),
        }

    if kind == "loads":
        pre_title = _get_active_viewport_title(hwnd)
        if load_object_type == "shell" and _is_elevation_title(pre_title):
            raise com.EtabsError(
                f"Cannot display shell loads on '{pre_title}'. Switch to a Plan or 3D view first."
            )

        if load_object_type == "shell":
            triggers: list[tuple[str, Callable[[], object]]] = [
                ("uia:menu:Shell", lambda: _invoke_uia_menu_path(hwnd, ("Display", "Load Assigns", "Shell..."))),
                ("uia:menu:Area", lambda: _invoke_uia_menu_path(hwnd, ("Display", "Load Assigns", "Area..."))),
                (
                    "uia:toolbar",
                    lambda: _invoke_uia_control(
                        hwnd,
                        ("Show Shell Loads", "Show Shell Load Assigns...", "Show Shell Load Assigns", "Shell Loads"),
                    ),
                ),
            ]
            expected_dlg = ("shell", "area", "load")
        else:
            triggers = [
                ("uia:menu:Frame", lambda: _invoke_uia_menu_path(hwnd, ("Display", "Load Assigns", "Frame..."))),
                (
                    "uia:toolbar",
                    lambda: _invoke_uia_control(
                        hwnd,
                        ("Show Frame Loads", "Show Frame Load Assigns...", "Show Frame Load Assigns", "Frame Loads"),
                    ),
                ),
            ]
            expected_dlg = ("frame", "load")

        def handle_loads(dlg: int, _state: dict) -> dict:
            out: dict = {}
            # Select Load Pattern first: ETABS 22.7.0 updates Load Type radios and Direction
            # options based on the chosen pattern (default "Dead" may have no shell loads).
            selected = _select_combo(dlg, case_or_combo) if case_or_combo else True
            if load_object_type == "shell":
                time.sleep(0.18)
                load_type_ok = _click_radio(dlg, "Uniform Load Values")
                out["load_type"] = load_type_ok
                if not load_type_ok:
                    # Pattern has no uniform shell loads assigned (ETABS disables all load type
                    # radios); dismiss cleanly instead of clicking OK on an empty selection.
                    _dismiss_dialog(dlg)
                    return {**out, "selected": selected, "ok_clicked": False, "no_assigned_loads": True}
            ok_clicked = _click_btn(dlg, "OK")
            _wait_for_dialog_close(dlg, timeout_s=1.8)
            time.sleep(0.45)
            return {**out, "selected": selected, "ok_clicked": ok_clicked}

        res = _trigger_with_fallbacks(
            hwnd,
            etabs_pid,
            triggers,
            expected_titles=expected_dlg,
            timeout_s=dialog_timeout_s,
            action_name=f"Show {load_object_type.title()} Loads",
            on_dialog=handle_loads,
        )
        tab_title = _get_active_viewport_title(hwnd)
        return {
            "kind": "loads",
            "load_object_type": load_object_type,
            "load_pattern": case_or_combo,
            "via": res.get("via"),
            "load_type_selected": res.get("load_type"),
            "no_assigned_loads": bool(res.get("no_assigned_loads", False)),
            "selected": bool(res.get("selected", False)),
            "dialog_handled": bool(res.get("dialog_handled", False)),
            "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
            "active_tab_title": tab_title,
            "verified": _verify_load_display_title(tab_title, case_or_combo, load_object_type) if tab_title else None,
        }

    if kind == "deformed":
        triggers_def: list[tuple[str, Callable[[], object]]] = [
            ("uia:menu", lambda: _invoke_uia_menu_path(hwnd, ("Display", "Deformed Shape..."))),
            ("hotkey:F6", lambda: _send_key(_VK_F6, wait=0.45)),
        ]

        def handle_deformed(dlg: int, _state: dict) -> dict:
            _click_btn(dlg, "Combo" if is_combo else "Case")
            time.sleep(0.10)
            sel = _select_combo(dlg, case_or_combo) if case_or_combo else True
            _click_btn(dlg, "OK")
            _wait_for_dialog_close(dlg, timeout_s=1.8)
            time.sleep(0.45)
            return {"selected": sel}

        res = _trigger_with_fallbacks(
            hwnd,
            etabs_pid,
            triggers_def,
            expected_titles=("deformed",),
            timeout_s=dialog_timeout_s,
            action_name="Deformed Shape",
            on_dialog=handle_deformed,
        )
        return {
            "kind": "deformed",
            "case_or_combo": case_or_combo,
            "is_combo": is_combo,
            "via": res.get("via"),
            "selected": bool(res.get("selected", False)),
            "dialog_handled": bool(res.get("dialog_handled", False)),
            "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
            "active_tab_title": _get_active_viewport_title(hwnd),
        }

    if kind == "frame_forces":
        triggers_ff: list[tuple[str, Callable[[], object]]] = [
            (
                "uia:menu",
                lambda: _invoke_uia_menu_path(
                    hwnd, ("Display", "Force/Stress Diagrams", "Frame/Pier/Spandrel/Link Forces...")
                ),
            ),
            ("hotkey:F8", lambda: _send_key(_VK_F8, wait=0.45)),
        ]

        def handle_ff(dlg: int, _state: dict) -> dict:
            _click_btn(dlg, "Combo" if is_combo else "Case")
            time.sleep(0.10)
            sel = _select_combo(dlg, case_or_combo) if case_or_combo else True
            comp_ok = _click_btn(dlg, _FRAME_FORCE_BUTTONS[component])
            if show_values is not None:
                _set_checkbox_uia(dlg, "Show Values", show_values)
            _click_btn(dlg, "OK")
            _wait_for_dialog_close(dlg, timeout_s=1.8)
            time.sleep(0.45)
            return {"selected": sel, "component_clicked": comp_ok}

        res = _trigger_with_fallbacks(
            hwnd,
            etabs_pid,
            triggers_ff,
            expected_titles=("force", "stress", "frame", "diagram"),
            timeout_s=dialog_timeout_s,
            action_name="Frame Forces",
            on_dialog=handle_ff,
        )
        return {
            "kind": "frame_forces",
            "case_or_combo": case_or_combo,
            "is_combo": is_combo,
            "component": component,
            "via": res.get("via"),
            "selected": bool(res.get("selected", False)),
            "component_clicked": bool(res.get("component_clicked", False)),
            "dialog_handled": bool(res.get("dialog_handled", False)),
            "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
            "active_tab_title": _get_active_viewport_title(hwnd),
        }

    # reactions
    triggers_rx: list[tuple[str, Callable[[], object]]] = [
        (
            "uia:menu",
            lambda: _invoke_uia_menu_path(hwnd, ("Display", "Force/Stress Diagrams", "Support/Spring Reactions...")),
        ),
        ("hotkey:F7", lambda: _send_key(_VK_F7, wait=0.45)),
    ]

    def handle_rx(dlg: int, _state: dict) -> dict:
        _click_btn(dlg, "Combo" if is_combo else "Case")
        time.sleep(0.10)
        sel = _select_combo(dlg, case_or_combo) if case_or_combo else True
        plot_ok = _click_btn(dlg, "Tabulated" if reaction_plot == "tabulated" else "Arrows")
        _click_btn(dlg, "OK")
        _wait_for_dialog_close(dlg, timeout_s=1.8)
        time.sleep(0.45)
        return {"selected": sel, "plot_clicked": plot_ok}

    res = _trigger_with_fallbacks(
        hwnd,
        etabs_pid,
        triggers_rx,
        expected_titles=("reaction",),
        timeout_s=dialog_timeout_s,
        action_name="Support Reactions",
        on_dialog=handle_rx,
    )
    return {
        "kind": "reactions",
        "case_or_combo": case_or_combo,
        "is_combo": is_combo,
        "reaction_plot": reaction_plot,
        "via": res.get("via"),
        "selected": bool(res.get("selected", False)),
        "plot_clicked": bool(res.get("plot_clicked", False)),
        "dialog_handled": bool(res.get("dialog_handled", False)),
        "dismissed_on_error": bool(res.get("dismissed_on_error", False)),
        "active_tab_title": _get_active_viewport_title(hwnd),
    }


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------


@tool(modifies_model=False, touches_gui=True, destructive=False, idempotent=True)
def capture_etabs_view(
    max_width: int = 1600,
    client_area_only: bool = False,
    crop_active_pane: bool = False,
    restore_if_minimized: bool = False,
    save_path: str = "",
    overwrite: bool = False,
):
    """Capture the current ETABS viewport/window as a PNG image so the AI can visually inspect it.

    Refreshes the ETABS window first, then returns an MCP PNG image block along
    with window metadata. Set `crop_active_pane=true` to tightly crop the active
    viewport while preserving the native ETABS blue tab bar (ideal for A4 reports).
    Optionally saves a copy to `save_path` (set `overwrite=true` to replace an existing file).
    """
    if save_path and save_path.strip() and app.no_export():
        raise com.EtabsError(
            "ETABS_MCP_NO_EXPORT is enabled. No file was written. Omit save_path to receive the image."
        )
    with com.etabs_lock():
        model = com.sap_model()
        model_file = _safe_model_filename(model)
        try:
            model.View.RefreshWindow()
        except Exception:
            pass

        hwnd, title, pid = _etabs_hwnd()
        png_bytes, orig_w, orig_h, out_w, out_h, method, cropped = _capture_to_png_bytes(
            hwnd=hwnd,
            max_width=max_width,
            client_area_only=client_area_only,
            crop_active_pane=crop_active_pane,
            restore_if_minimized=restore_if_minimized,
        )

        saved_to: str | None = None
        if save_path and save_path.strip():
            out = Path(save_path).expanduser().resolve()
            if out.suffix.lower() != ".png":
                raise com.EtabsError("`save_path` must end with .png")
            if out.exists() and not overwrite:
                raise com.EtabsError(f"File exists: {out}. Ask the user, then pass overwrite=true.")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(png_bytes)
            saved_to = str(out)

        meta = {
            "model_file": model_file,
            "window_title": title,
            "pid": pid,
            "capture_method": method,
            "cropped_active_pane": cropped,
            "original_size": [orig_w, orig_h],
            "image_size": [out_w, out_h],
            "bytes": len(png_bytes),
            "saved_path": saved_to,
        }
        return [
            ImageContent(type="image", data=base64.b64encode(png_bytes).decode("ascii"), mimeType="image/png"),
            TextContent(type="text", text=json.dumps(meta, ensure_ascii=False)),
        ]


def _raise_if_unverified(action: str, res: dict) -> None:
    """Fail loudly instead of returning a wrong view with `verified: false` (Track 4 live QA)."""
    if res.get("no_assigned_loads"):
        pat = res.get("load_pattern") or ""
        raise com.EtabsError(
            f"{action} cannot display shell loads: no uniform shell loads are assigned to "
            f"load pattern '{pat}' in the model."
        )
    if res.get("verified") is False:
        raise com.EtabsError(
            f"{action} did not reach the requested view: active ETABS viewport is "
            f"'{res.get('active_tab_title')}' (selected={res.get('selected')}, "
            f"dialog_handled={res.get('dialog_handled')}, via={res.get('via')})."
        )


@tool(modifies_model=False, touches_gui=True, destructive=False, idempotent=True)
def set_etabs_view(
    mode: Literal["3d", "plan", "elevation"] | None = None,
    story_or_grid: str = "",
    undeformed: bool = False,
    extrude_frames: bool | None = None,
    extrude_shells: bool | None = None,
    restore_full_view: bool = False,
) -> dict:
    """Switch the active ETABS viewport between 3D, Plan (by story), or Elevation (by grid),
    reset to undeformed shape (`F4`), toggle extruded frames/shells (`Ctrl+W`), or restore full view (`F3`).
    """
    if not any([mode, undeformed, extrude_frames is not None, extrude_shells is not None, restore_full_view]):
        raise com.EtabsError("Provide at least one view option to change.")

    with com.etabs_lock():
        model = com.sap_model()
        model_file = _safe_model_filename(model)
        hwnd, title, pid = _etabs_hwnd()
        out: dict = {"model_file": model_file, "window_title": title, "pid": pid}

        if mode:
            vm = _apply_view_mode(hwnd, pid, mode, story_or_grid)
            out["view_mode"] = vm
            _raise_if_unverified(f"set_etabs_view(mode={mode!r}, story_or_grid={story_or_grid!r})", vm)
        if undeformed:
            _force_foreground(hwnd)
            _send_key(_VK_F4, wait=0.45)
            out["undeformed"] = True
        if extrude_frames is not None or extrude_shells is not None:
            out["display_options"] = _apply_display_options(hwnd, pid, extrude_frames, extrude_shells)
        if restore_full_view:
            _force_foreground(hwnd)
            _send_key(_VK_F3, wait=0.45)
            out["restore_full_view"] = True

        try:
            model.View.RefreshWindow()
        except Exception:
            pass
        return out


@tool(modifies_model=False, touches_gui=True, destructive=False, idempotent=True)
def display_etabs_results(
    kind: Literal["undeformed", "loads", "deformed", "frame_forces", "reactions", "design"],
    case_or_combo: str = "",
    is_combo: bool | None = None,
    load_object_type: Literal["shell", "frame"] = "shell",
    component: Literal["M3", "M2", "V2", "V3", "P", "T"] = "M3",
    show_values: bool | None = None,
    reaction_plot: Literal["tabulated", "arrows"] = "tabulated",
    design_type: Literal["concrete", "steel"] = "concrete",
) -> dict:
    """Display native ETABS result diagrams or overlays in the active viewport:
    undeformed (`F4`), shell/frame loads, deformed shape (`F6`), frame forces (`F8`: M3/M2/V2/V3/P/T),
    support reactions (`F7`: tabulated or arrows), or concrete/steel design info (`Shift+F6`/`Shift+F5`).
    """
    with com.etabs_lock():
        model = com.sap_model()
        model_file = _safe_model_filename(model)
        hwnd, title, pid = _etabs_hwnd()
        res = _apply_result_display(
            model=model,
            hwnd=hwnd,
            etabs_pid=pid,
            kind=kind,
            case_or_combo=case_or_combo,
            is_combo=is_combo,
            load_object_type=load_object_type,
            component=component,
            show_values=show_values,
            reaction_plot=reaction_plot,
            design_type=design_type,
        )
        if kind == "loads":
            _raise_if_unverified(f"display_etabs_results(loads, {load_object_type}, {case_or_combo!r})", res)
        try:
            model.View.RefreshWindow()
        except Exception:
            pass
        return {"model_file": model_file, "window_title": title, "pid": pid, **res}


@tool(modifies_model=False, touches_gui=True, writes_disk=True, destructive=True, idempotent=False)
def capture_report_pack(
    out_dir: str,
    stories: list[str] | None = None,
    sls_combo: str = "",
    uls_combo: str = "",
    load_patterns: list[str] | None = None,
    crop_active_pane: bool = True,
    max_width: int = 1800,
    overwrite: bool = False,
) -> dict:
    """One-shot capture of standard native ETABS engineering report figures into `out_dir`.

    Captures 3D model, deformed shape (SLS), BMD M3 / SFD V2 / Axial P (ULS),
    3D & Base reactions (SLS), Concrete design rebar (3D & Plan), and Plan views
    (plus optional shell load plans) with smart viewport cropping.
    """
    target_dir = Path(out_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    with com.etabs_lock():
        model = com.sap_model()
        model_file = _safe_model_filename(model)
        hwnd, title, pid = _etabs_hwnd()

        # Auto-resolve stories and combos if omitted
        if not stories:
            _, snames, *_ = com.check(model.Story.GetStories(), "Story.GetStories")
            stories = [str(s) for s in (snames or ()) if str(s).lower() != "base"]
        _, combos = com.check(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
        combo_list = list(combos or ())
        if not sls_combo:
            sls_combo = next((c for c in combo_list if "sls" in c.lower()), combo_list[0] if combo_list else "")
        if not uls_combo:
            uls_combo = next((c for c in combo_list if "uls" in c.lower()), combo_list[0] if combo_list else "")

        saved: list[dict] = []

        def snap(fname: str, *, active_tab_title: str = "", verified: bool | None = None) -> None:
            fpath = target_dir / fname
            if fpath.exists() and not overwrite:
                raise com.EtabsError(f"File exists: {fpath}. Pass overwrite=true to replace.")
            try:
                model.View.RefreshWindow()
            except Exception:
                pass
            time.sleep(0.45)
            png_bytes, _ow, _oh, w, h, method, cropped = _capture_to_png_bytes(
                hwnd=hwnd,
                max_width=max_width,
                crop_active_pane=crop_active_pane,
                restore_if_minimized=True,
            )
            fpath.write_bytes(png_bytes)
            saved.append(
                {
                    "file": fname,
                    "path": str(fpath),
                    "size": [w, h],
                    "bytes": len(png_bytes),
                    "method": method,
                    "cropped": cropped,
                    "active_tab_title": active_tab_title,
                    "verified": verified,
                }
            )

        def ensure_plan_view(story_name: str) -> dict:
            res = _apply_view_mode(hwnd, pid, "plan", story_or_grid=story_name)
            tab = str(res.get("active_tab_title") or "")
            if not res.get("dialog_handled"):
                raise com.EtabsError(
                    f"Failed to open Set Plan View dialog for story '{story_name}' (via={res.get('via')})."
                )
            if story_name and not res.get("selected"):
                raise com.EtabsError(f"Could not select story '{story_name}' in Set Plan View dialog.")
            if tab and res.get("verified") is False:
                raise com.EtabsError(
                    f"Expected Plan View for '{story_name}', but active ETABS viewport is '{tab}'."
                )
            return res

        # 1. 3D views
        v3d = _apply_view_mode(hwnd, pid, "3d")
        if v3d.get("verified") is False:
            raise com.EtabsError(
                f"Expected a 3-D View, but active ETABS viewport is '{v3d.get('active_tab_title')}'."
            )
        r_undef = _apply_result_display(model, hwnd, pid, "undeformed")
        snap(
            "01_3d_model.png",
            active_tab_title=str(r_undef.get("active_tab_title") or v3d.get("active_tab_title") or ""),
            verified=v3d.get("verified"),
        )

        if sls_combo:
            r = _apply_result_display(model, hwnd, pid, "deformed", case_or_combo=sls_combo, is_combo=True)
            if r.get("dialog_handled") is False:
                raise com.EtabsError(f"Failed to open Deformed Shape dialog for '{sls_combo}'.")
            snap("02_3d_deformed_sls.png", active_tab_title=str(r.get("active_tab_title") or ""))
        if uls_combo:
            for idx, (comp, tag) in enumerate([("M3", "bmd_m3"), ("V2", "sfd_v2"), ("P", "axial_p")], start=3):
                r = _apply_result_display(model, hwnd, pid, "frame_forces", case_or_combo=uls_combo, is_combo=True, component=comp)
                if r.get("dialog_handled") is False:
                    raise com.EtabsError(f"Failed to open Frame Forces dialog for '{uls_combo}' ({comp}).")
                snap(f"0{idx}_3d_{tag}.png", active_tab_title=str(r.get("active_tab_title") or ""))
        if sls_combo:
            r = _apply_result_display(model, hwnd, pid, "reactions", case_or_combo=sls_combo, is_combo=True, reaction_plot="arrows")
            if r.get("dialog_handled") is False:
                raise com.EtabsError(f"Failed to open Support Reactions dialog for '{sls_combo}'.")
            snap("06_3d_reactions_sls.png", active_tab_title=str(r.get("active_tab_title") or ""))

        if model.DesignConcrete.GetResultsAvailable():
            r = _apply_result_display(model, hwnd, pid, "design", design_type="concrete")
            snap("07_3d_design_rebar.png", active_tab_title=str(r.get("active_tab_title") or ""))

        # 2. Plan views per story
        seq = 8
        for st in stories:
            safe_st = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in st).lower()
            vplan = ensure_plan_view(st)
            r_undef_p = _apply_result_display(model, hwnd, pid, "undeformed")
            undef_tab = str(r_undef_p.get("active_tab_title") or "")
            plan_tab = undef_tab if _verify_view_title(undef_tab, "plan", st) else str(vplan.get("active_tab_title") or "")
            snap(
                f"{seq:02d}_plan_{safe_st}.png",
                active_tab_title=plan_tab,
                verified=vplan.get("verified"),
            )
            seq += 1
            for pat in (load_patterns or []):
                safe_p = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in pat).lower()
                rload = _apply_result_display(model, hwnd, pid, "loads", case_or_combo=pat, load_object_type="shell")
                if rload.get("no_assigned_loads"):
                    raise com.EtabsError(
                        f"Cannot capture shell load overlay for '{pat}' on story '{st}': "
                        f"no uniform shell loads are assigned to load pattern '{pat}' in the model."
                    )
                if not rload.get("dialog_handled") or not rload.get("selected"):
                    raise com.EtabsError(
                        f"Failed to display shell load pattern '{pat}' on story '{st}' "
                        f"(dialog_handled={rload.get('dialog_handled')}, selected={rload.get('selected')})."
                    )
                if rload.get("active_tab_title") and rload.get("verified") is False:
                    raise com.EtabsError(
                        f"Shell load overlay for '{pat}' did not apply; active viewport is '{rload.get('active_tab_title')}'."
                    )
                snap(
                    f"{seq:02d}_plan_{safe_st}_load_{safe_p}.png",
                    active_tab_title=str(rload.get("active_tab_title") or ""),
                    verified=rload.get("verified"),
                )
                seq += 1
            if model.DesignConcrete.GetResultsAvailable():
                r = _apply_result_display(model, hwnd, pid, "design", design_type="concrete")
                snap(f"{seq:02d}_plan_{safe_st}_design_rebar.png", active_tab_title=str(r.get("active_tab_title") or ""))
                seq += 1

        # 3. Base reactions plan
        if sls_combo:
            vbase = ensure_plan_view("Base")
            r = _apply_result_display(model, hwnd, pid, "reactions", case_or_combo=sls_combo, is_combo=True, reaction_plot="tabulated")
            if r.get("dialog_handled") is False:
                raise com.EtabsError(f"Failed to open Base Support Reactions dialog for '{sls_combo}'.")
            snap(
                f"{seq:02d}_plan_base_reactions_sls.png",
                active_tab_title=str(r.get("active_tab_title") or vbase.get("active_tab_title") or ""),
                verified=vbase.get("verified"),
            )

        # Restore clean 3D undeformed view
        _apply_view_mode(hwnd, pid, "3d")
        _apply_result_display(model, hwnd, pid, "undeformed")

        return {
            "model_file": model_file,
            "window_title": title,
            "pid": pid,
            "out_dir": str(target_dir),
            "sls_combo": sls_combo,
            "uls_combo": uls_combo,
            "stories": stories,
            "captured_count": len(saved),
            "figures": saved,
        }

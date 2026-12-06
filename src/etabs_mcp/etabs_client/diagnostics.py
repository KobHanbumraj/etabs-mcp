"""Non-COM diagnostics (plan v3, section 2.8). Work item 1B, owner: Gemini (Antigravity).

Win32 read-only: works while the COM worker is busy or hung. Never calls COM,
never waits for etabs_lock, never clicks, sends keys, or mutates window focus.
Uses the proven Win32 helpers from tools/view.py (window enumeration, active
blue-tab pane cropping, PrintWindow with BitBlt fallback, stdlib PNG encoding).
"""

from __future__ import annotations

import ctypes
import struct
import sys
import zlib
from contextlib import contextmanager
from typing import Any, Iterator

from . import worker
from .errors import EtabsError
from .results import InstanceInfo

_ETABS_EXE_NAME = "etabs.exe"

_TH32CS_SNAPPROCESS = 0x00000002
_MAX_PATH = 260

_GW_OWNER = 4
_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_WS_POPUP = 0x80000000
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000
_WS_EX_DLGMODALFRAME = 0x00000001
_WS_EX_TOOLWINDOW = 0x00000080

_PW_CLIENTONLY = 0x00000001
_PW_RENDERFULLCONTENT = 0x00000002
_SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0

_VIEW_PREFIXES = ("plan view", "elevation view", "3-d view", "3d view")
_IGNORED_DIALOG_CLASSES = frozenset({"tooltips_class32", "sysshadow"})

_WIN32_DLLS: tuple[Any, Any, Any] | None = None

if sys.platform == "win32":
    import ctypes.wintypes as wintypes

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * _MAX_PATH),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _is_windows() -> bool:
    return sys.platform == "win32"


def _bind_sigs(dll: Any, specs: dict[str, tuple[list[Any], Any]]) -> None:
    for name, (argtypes, restype) in specs.items():
        fn = getattr(dll, name)
        fn.argtypes = argtypes
        fn.restype = restype


def _win32() -> tuple[Any, Any, Any]:
    """Return configured private `(user32, gdi32, kernel32)` WinDLL handles (64-bit safe)."""
    global _WIN32_DLLS
    if _WIN32_DLLS is not None:
        return _WIN32_DLLS

    c_int, c_vp = ctypes.c_int, ctypes.c_void_p
    p_rect, p_pt, p_dw = ctypes.POINTER(wintypes.RECT), ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.DWORD)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _bind_sigs(
        kernel32,
        {
            "CreateToolhelp32Snapshot": ([wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            "Process32FirstW": ([wintypes.HANDLE, c_vp], wintypes.BOOL),
            "Process32NextW": ([wintypes.HANDLE, c_vp], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        },
    )

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    _bind_sigs(
        user32,
        {
            "EnumWindows": ([_WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
            "EnumChildWindows": ([wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
            "IsWindowVisible": ([wintypes.HWND], wintypes.BOOL),
            "IsIconic": ([wintypes.HWND], wintypes.BOOL),
            "GetWindow": ([wintypes.HWND, wintypes.UINT], wintypes.HWND),
            "GetWindowTextLengthW": ([wintypes.HWND], c_int),
            "GetWindowTextW": ([wintypes.HWND, wintypes.LPWSTR, c_int], c_int),
            "GetClassNameW": ([wintypes.HWND, wintypes.LPWSTR, c_int], c_int),
            "GetWindowThreadProcessId": ([wintypes.HWND, p_dw], wintypes.DWORD),
            "GetWindowRect": ([wintypes.HWND, p_rect], wintypes.BOOL),
            "GetClientRect": ([wintypes.HWND, p_rect], wintypes.BOOL),
            "ClientToScreen": ([wintypes.HWND, p_pt], wintypes.BOOL),
            "GetWindowLongW": ([wintypes.HWND, c_int], wintypes.LONG),
            "GetDC": ([wintypes.HWND], wintypes.HDC),
            "ReleaseDC": ([wintypes.HWND, wintypes.HDC], c_int),
            "IsHungAppWindow": ([wintypes.HWND], wintypes.BOOL),
            "PrintWindow": ([wintypes.HWND, wintypes.HDC, wintypes.UINT], wintypes.BOOL),
        },
    )

    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _bind_sigs(
        gdi32,
        {
            "CreateCompatibleDC": ([wintypes.HDC], wintypes.HDC),
            "CreateCompatibleBitmap": ([wintypes.HDC, c_int, c_int], wintypes.HBITMAP),
            "SelectObject": ([wintypes.HDC, wintypes.HGDIOBJ], wintypes.HGDIOBJ),
            "DeleteObject": ([wintypes.HGDIOBJ], wintypes.BOOL),
            "DeleteDC": ([wintypes.HDC], wintypes.BOOL),
            "GetDIBits": ([wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, c_vp, c_vp, wintypes.UINT], c_int),
            "BitBlt": ([wintypes.HDC, c_int, c_int, c_int, c_int, wintypes.HDC, c_int, c_int, wintypes.DWORD], wintypes.BOOL),
        },
    )

    _WIN32_DLLS = (user32, gdi32, kernel32)
    return _WIN32_DLLS


# ---------------------------------------------------------------------------
# Pure helpers: PNG encoding and active-pane BGRA cropping (moved from view.py)
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    body = chunk_type + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def _bgra_to_png(bgra: bytes, width: int, height: int, max_width: int = 1600) -> tuple[bytes, int, int]:
    """Encode top-down 32-bit BGRA buffer to PNG bytes, downscaling if wider than max_width."""
    if width <= 0 or height <= 0:
        raise EtabsError("Captured image has zero dimensions.")
    if len(bgra) < width * height * 4:
        raise EtabsError("Captured pixel buffer is incomplete.")

    max_width = max(320, min(int(max_width), 3840))
    if width > max_width:
        out_w = max_width
        out_h = max(1, round(height * (max_width / width)))
        x_map = [min(width - 1, int(x * width / out_w)) for x in range(out_w)]
        y_map = [min(height - 1, int(y * height / out_h)) for y in range(out_h)]
    else:
        out_w, out_h = width, height
        x_map = None
        y_map = None

    row_stride = width * 4
    rows = bytearray()
    if x_map is None:
        mv = memoryview(bgra)
        for y in range(height):
            row = mv[y * row_stride : (y + 1) * row_stride]
            rows.append(0)  # PNG filter type 0 (None)
            rgb = bytearray(width * 3)
            rgb[0::3] = row[2::4]  # R
            rgb[1::3] = row[1::4]  # G
            rgb[2::3] = row[0::4]  # B
            rows.extend(rgb)
    else:
        for sy in y_map:
            base = sy * row_stride
            rows.append(0)
            for sx in x_map:
                idx = base + sx * 4
                rows.append(bgra[idx + 2])
                rows.append(bgra[idx + 1])
                rows.append(bgra[idx])

    ihdr = struct.pack(">IIBBBBB", out_w, out_h, 8, 2, 0, 0, 0)  # 8-bit RGB
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), level=6))
        + _png_chunk(b"IEND", b"")
    )
    return png, out_w, out_h


def _is_all_black_bgra(raw: bytes) -> bool:
    """True when a BGRA buffer is empty or has all-zero RGB channels."""
    if not raw:
        return True
    step = 16 if len(raw) >= 64 else 4
    return not (any(raw[0::step]) or any(raw[1::step]) or any(raw[2::step]))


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


def _crop_active_pane_bgra(
    bgra: bytes,
    width: int,
    height: int,
    pane_rect: tuple[int, int, int, int],
    tab_h: int = 24,
    pad_x: int = 45,
    pad_y: int = 20,
    min_w: int = 960,
    white_thresh: int = 246,
) -> tuple[bytes, int, int]:
    """Smart-crop the active ETABS viewport pane in pure BGRA, keeping the 24px blue tab bar."""
    x0 = max(0, min(pane_rect[0], width))
    y0 = max(0, min(pane_rect[1], height))
    x1 = max(x0, min(pane_rect[2], width))
    y1 = max(y0, min(pane_rect[3], height))
    pw = x1 - x0
    ph = y1 - y0
    if pw <= 32 or ph <= tab_h + 16:
        return bgra, width, height

    tab_h = min(tab_h, ph - 1)
    ch = ph - tab_h
    cw = pw
    stride = width * 4

    # Scan canvas below tab_h (step 2) to find non-white drawing bounding box
    min_x, max_x = cw, 0
    min_y, max_y = ch, 0
    margin = min(6, ch // 4, cw // 4)
    for cy in range(margin, ch - margin, 2):
        row_base = (y0 + tab_h + cy) * stride + x0 * 4
        for cx in range(margin, cw - margin, 2):
            idx = row_base + cx * 4
            b = bgra[idx]
            g = bgra[idx + 1]
            r = bgra[idx + 2]
            if r < white_thresh or g < white_thresh or b < white_thresh:
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy

    if max_x <= min_x or max_y <= min_y:
        cx0, cx1, cy0, cy1 = 0, cw, 0, ch
    else:
        cx0 = max(0, min_x - pad_x)
        cx1 = min(cw, max_x + pad_x)
        cy0 = max(0, min_y - pad_y)
        cy1 = min(ch, max_y + pad_y)
        eff_min_w = min(min_w, cw)
        if (cx1 - cx0) < eff_min_w:
            extra = (eff_min_w - (cx1 - cx0)) // 2
            cx0 = max(0, cx0 - extra)
            cx1 = min(cw, cx0 + eff_min_w)
            cx0 = max(0, cx1 - eff_min_w)

    out_w = max(1, cx1 - cx0)
    out_h = tab_h + max(1, cy1 - cy0)
    out = bytearray(out_w * out_h * 4)
    mv_src = memoryview(bgra)
    mv_dst = memoryview(out)
    out_stride = out_w * 4

    # Composite tab bar: preserve left title + right 38px controls
    right_cap = min(38, out_w // 3, cw)
    left_cap = max(0, out_w - right_cap)
    for y in range(tab_h):
        src_row = (y0 + y) * stride + x0 * 4
        dst_row = y * out_stride
        if left_cap > 0:
            take = min(left_cap, cw)
            mv_dst[dst_row : dst_row + take * 4] = mv_src[src_row : src_row + take * 4]
        if right_cap > 0:
            src_r = src_row + (cw - right_cap) * 4
            dst_r = dst_row + (out_w - right_cap) * 4
            mv_dst[dst_r : dst_r + right_cap * 4] = mv_src[src_r : src_r + right_cap * 4]

    # Copy cropped canvas rows
    canvas_h = cy1 - cy0
    for y in range(canvas_h):
        src_row = (y0 + tab_h + cy0 + y) * stride + (x0 + cx0) * 4
        dst_row = (tab_h + y) * out_stride
        mv_dst[dst_row : dst_row + out_stride] = mv_src[src_row : src_row + out_stride]

    # Draw 1px clean border RGB(150, 168, 190) -> BGRA(190, 168, 150, 255)
    border_px = bytes([190, 168, 150, 255])
    top_line = border_px * out_w
    out[0:out_stride] = top_line
    out[(out_h - 1) * out_stride : out_h * out_stride] = top_line
    for y in range(out_h):
        rb = y * out_stride
        out[rb : rb + 4] = border_px
        out[rb + out_stride - 4 : rb + out_stride] = border_px

    return bytes(out), out_w, out_h


# ---------------------------------------------------------------------------
# Win32 read-only process & window inspection seams
# ---------------------------------------------------------------------------


def _window_text(hwnd: int) -> str:
    if not _is_windows():
        return ""
    user32, _, _ = _win32()
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _window_class_name(hwnd: int) -> str:
    if not _is_windows():
        return ""
    user32, _, _ = _win32()
    buf = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value if length > 0 else ""


def _window_pid(hwnd: int) -> int:
    if not _is_windows():
        return 0
    user32, _, _ = _win32()
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _list_processes() -> list[tuple[int, str]]:
    """Return `(pid, exe_name)` for every running OS process via CreateToolhelp32Snapshot."""
    if not _is_windows():
        return []
    _, _, kernel32 = _win32()
    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        out: list[tuple[int, str]] = []
        ok = bool(kernel32.Process32FirstW(snap, ctypes.byref(entry)))
        while ok:
            out.append((int(entry.th32ProcessID), str(entry.szExeFile)))
            ok = bool(kernel32.Process32NextW(snap, ctypes.byref(entry)))
        return out
    finally:
        kernel32.CloseHandle(snap)


def _list_etabs_pids() -> list[int]:
    """Return sorted unique PIDs for every running etabs.exe process."""
    return sorted({int(pid) for pid, exe in _list_processes() if str(exe).lower() == _ETABS_EXE_NAME})


def _list_top_level_windows(pid_filter: int | None = None) -> list[dict]:
    """Enumerate visible top-level Win32 windows with read-only metadata."""
    if not _is_windows():
        return []
    user32, _, _ = _win32()
    windows: list[dict] = []

    def callback(hwnd, _lparam):
        h = int(hwnd or 0)
        if not h or not user32.IsWindowVisible(h):
            return True
        pid = _window_pid(h)
        if pid_filter is not None and pid != pid_filter:
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(rect))
        area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
        style = int(user32.GetWindowLongW(h, _GWL_STYLE)) & 0xFFFFFFFF
        ex_style = int(user32.GetWindowLongW(h, _GWL_EXSTYLE)) & 0xFFFFFFFF
        owner = int(user32.GetWindow(h, _GW_OWNER) or 0)
        windows.append(
            {
                "hwnd": h,
                "pid": pid,
                "title": _window_text(h),
                "class_name": _window_class_name(h),
                "owner": owner,
                "area": area,
                "visible": True,
                "is_popup": bool((style & _WS_POPUP) and not (style & (_WS_MINIMIZEBOX | _WS_MAXIMIZEBOX))),
                "is_dialog_frame": bool(ex_style & _WS_EX_DLGMODALFRAME),
                "is_tool_window": bool(ex_style & _WS_EX_TOOLWINDOW),
            }
        )
        return True

    user32.EnumWindows(_WNDENUMPROC(callback), 0)
    return windows


def _select_main_window(windows: list[dict]) -> dict | None:
    """Pick the primary visible, non-dialog top-level window from a PID's window list."""
    candidates: list[tuple[int, int, int, dict]] = []
    for win in windows:
        if not win.get("visible", True):
            continue
        hwnd = int(win.get("hwnd") or 0)
        if not hwnd:
            continue
        if int(win.get("owner") or 0):
            continue
        cls = str(win.get("class_name") or "")
        if cls == "#32770" or cls.lower() in _IGNORED_DIALOG_CLASSES:
            continue
        if win.get("is_popup", False) or win.get("is_dialog_frame", False):
            continue
        title = str(win.get("title") or "").strip()
        if not title:
            continue
        not_tool = 0 if win.get("is_tool_window", False) else 1
        area = int(win.get("area") or 0)
        has_etabs = 1 if "etabs" in title.lower() else 0
        candidates.append((not_tool, area, has_etabs, win))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return candidates[0][3]


def _is_modal_dialog_window(win: dict, main_hwnd: int | None) -> bool:
    """True when `win` is a visible top-level modal/dialog window (excluding main window & untitled menus)."""
    hwnd = int(win.get("hwnd") or 0)
    if not hwnd or hwnd == main_hwnd or not win.get("visible", True):
        return False
    cls = str(win.get("class_name") or "")
    if cls.lower() in _IGNORED_DIALOG_CLASSES:
        return False
    if cls == "#32770":
        return True
    # Untitled windows (e.g. ToolStripDropDown menus in ETABS 22.7.0) are not dialogs.
    if not str(win.get("title") or "").strip():
        return False
    if int(win.get("owner") or 0):
        return True
    return bool(win.get("is_popup", False) or win.get("is_dialog_frame", False))


def _find_main_hwnd_for_pid(pid: int) -> int | None:
    """Locate the main visible top-level HWND for `pid`, or None."""
    if pid <= 0:
        return None
    windows = [w for w in _list_top_level_windows(pid_filter=pid) if int(w.get("pid") or 0) == pid]
    main = _select_main_window(windows)
    return int(main["hwnd"]) if main is not None else None


# ---------------------------------------------------------------------------
# Win32 read-only active viewport detection & PrintWindow/BitBlt capture
# ---------------------------------------------------------------------------


def _get_status_bar_active_view(hwnd: int) -> str:
    """Read ETABS's bottom-left status bar label showing the currently active viewport title."""
    if not _is_windows():
        return ""
    try:
        user32, _, _ = _win32()
        rr = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rr))
        h_tot = rr.bottom - rr.top
        if h_tot <= 0:
            return ""
        hits: list[tuple[int, str]] = []

        def ec(ch, _lp):
            ch_h_val = int(ch or 0)
            if not ch_h_val or not user32.IsWindowVisible(ch_h_val):
                return True
            r = wintypes.RECT()
            user32.GetWindowRect(ch_h_val, ctypes.byref(r))
            xr, yr = r.left - rr.left, r.top - rr.top
            ch_h = r.bottom - r.top
            if xr < 120 and yr > h_tot - 55 and 0 < ch_h < 40:
                txt = _window_text(ch_h_val).strip()
                if txt and any(txt.lower().startswith(p) for p in _VIEW_PREFIXES):
                    hits.append((xr, txt))
            return True

        user32.EnumChildWindows(hwnd, _WNDENUMPROC(ec), 0)
        if hits:
            hits.sort(key=lambda item: item[0])
            return hits[0][1]
    except Exception:
        pass
    return ""


def _get_main_pane_rect(
    hwnd: int,
    bgra_info: tuple[bytes, int, int] | None = None,
) -> tuple[int, int, int, int] | None:
    """Locate the active ETABS graphics viewport pane relative to the main window rect."""
    if not _is_windows():
        return None
    user32, _, _ = _win32()
    rr = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rr))
    w_tot = rr.right - rr.left
    h_tot = rr.bottom - rr.top
    if w_tot <= 0 or h_tot <= 0:
        return None

    cands_right: list[tuple[int, int, int, tuple[int, int, int, int]]] = []
    cands_any: list[tuple[int, int, int, tuple[int, int, int, int]]] = []
    view_children: list[tuple[str, tuple[int, int, int, int]]] = []

    def ec(ch, _lp):
        ch_val = int(ch or 0)
        if ch_val and user32.IsWindowVisible(ch_val):
            r = wintypes.RECT()
            user32.GetWindowRect(ch_val, ctypes.byref(r))
            xr, yr = r.left - rr.left, r.top - rr.top
            pw, ph = r.right - r.left, r.bottom - r.top
            if pw > 300 and 200 < ph < h_tot - 30:
                rect_rel = (xr, yr, r.right - rr.left, r.bottom - rr.top)
                entry = (ph, xr, yr, rect_rel)
                if xr > 150:
                    cands_right.append(entry)
                elif xr >= 24:
                    cands_any.append(entry)
                txt = _window_text(ch_val).strip()
                if txt and any(txt.lower().startswith(p) for p in _VIEW_PREFIXES):
                    view_children.append((txt, rect_rel))
        return True

    user32.EnumChildWindows(hwnd, _WNDENUMPROC(ec), 0)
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

    # 1. Pick the pane whose 24px tab bar is ETABS's active blue (highest B-R).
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

    # 3. Prefer the viewport child carrying a diagram/overlay suffix.
    if view_children:
        ranked = sorted(((len(txt), idx, rc) for idx, (txt, rc) in enumerate(view_children)), key=lambda z: (-z[0], z[1]))
        hit_pane = _pane_matching_child(ranked[0][2])
        if hit_pane is not None:
            return hit_pane

    pool.sort(key=lambda z: (-z[0], -z[1], z[2]))
    return pool[0][3]


def _window_capture_rect(hwnd: int, client_area_only: bool = False) -> tuple[int, int, int, int]:
    """Read `(left, top, width, height)` for `hwnd` without mutating window state."""
    if not _is_windows():
        raise EtabsError("Window capture is only supported on Windows.")
    user32, _, _ = _win32()
    if user32.IsIconic(hwnd):
        raise EtabsError("The ETABS window is minimized and cannot be captured in read-only mode.")

    rect = wintypes.RECT()
    if client_area_only:
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        left, top = int(pt.x), int(pt.y)
        width, height = int(rect.right - rect.left), int(rect.bottom - rect.top)
    else:
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        left, top = int(rect.left), int(rect.top)
        width, height = int(rect.right - rect.left), int(rect.bottom - rect.top)

    if width <= 0 or height <= 0:
        raise EtabsError("ETABS window has zero size.")
    return left, top, width, height


@contextmanager
def _gdi_surface(width: int, height: int) -> Iterator[tuple[Any, Any, Any]]:
    """Allocate a compatible GDI memory DC + 32-bit DIB reader with guaranteed cleanup."""
    user32, gdi32, _ = _win32()
    screen_dc = user32.GetDC(0)
    if not screen_dc:
        raise EtabsError("GetDC failed while capturing the ETABS window.")
    mem_dc = None
    bmp = None
    old_bmp = None
    try:
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            raise EtabsError("CreateCompatibleDC failed while capturing the ETABS window.")
        bmp = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
        if not bmp:
            raise EtabsError("CreateCompatibleBitmap failed while capturing the ETABS window.")
        old_bmp = gdi32.SelectObject(mem_dc, bmp)
        if not old_bmp:
            raise EtabsError("SelectObject failed while capturing the ETABS window.")

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(width * height * 4)

        def read_bits() -> bytes:
            lines = gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ctypes.byref(bmi), _DIB_RGB_COLORS)
            if not lines:
                raise EtabsError("GetDIBits failed while capturing the ETABS window.")
            return buf.raw

        yield screen_dc, mem_dc, read_bits
    finally:
        if mem_dc and old_bmp:
            gdi32.SelectObject(mem_dc, old_bmp)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)


def _grab_bgra_print_window(hwnd: int, width: int, height: int, *, client_area_only: bool = False) -> bytes | None:
    """Capture `hwnd` via Win32 PrintWindow; returns None if PrintWindow reports failure."""
    if not _is_windows():
        return None
    user32, _, _ = _win32()
    flags = _PW_RENDERFULLCONTENT | (_PW_CLIENTONLY if client_area_only else 0)
    with _gdi_surface(width, height) as (_screen_dc, mem_dc, read_bits):
        if not user32.PrintWindow(hwnd, mem_dc, flags):
            return None
        return read_bits()


def _grab_bgra_bitblt(left: int, top: int, width: int, height: int) -> bytes:
    """Fallback screen capture of `(left, top, width, height)` via GDI BitBlt."""
    if not _is_windows():
        raise EtabsError("Window capture is only supported on Windows.")
    _, gdi32, _ = _win32()
    with _gdi_surface(width, height) as (screen_dc, mem_dc, read_bits):
        if not gdi32.BitBlt(mem_dc, 0, 0, width, height, screen_dc, left, top, _SRCCOPY):
            raise EtabsError("BitBlt failed while capturing the ETABS window.")
        return read_bits()


def _capture_hwnd_bgra(hwnd: int, client_area_only: bool = False) -> tuple[bytes, int, int, str]:
    """Capture a Win32 window to a top-down BGRA buffer (PrintWindow with BitBlt fallback)."""
    left, top, width, height = _window_capture_rect(hwnd, client_area_only=client_area_only)
    user32, _, _ = _win32()
    if user32.IsHungAppWindow(hwnd):
        raw = _grab_bgra_bitblt(left, top, width, height)
        return raw, width, height, "BitBlt (window not responding)"
    raw = _grab_bgra_print_window(hwnd, width, height, client_area_only=client_area_only)
    if raw is not None and not _is_all_black_bgra(raw):
        return raw, width, height, "PrintWindow"
    raw = _grab_bgra_bitblt(left, top, width, height)
    return raw, width, height, "BitBlt"


def _capture_hwnd_to_png(
    hwnd: int,
    *,
    max_width: int = 1600,
    client_area_only: bool = False,
    crop_active_pane: bool = False,
) -> tuple[bytes, int, int, int, int, str, bool]:
    """Capture `hwnd` as PNG bytes plus `(orig_w, orig_h, out_w, out_h, method, cropped)`."""
    raw, orig_w, orig_h, method = _capture_hwnd_bgra(hwnd, client_area_only=client_area_only)
    cropped = False
    if crop_active_pane and not client_area_only:
        pane = _get_main_pane_rect(hwnd, bgra_info=(raw, orig_w, orig_h))
        if pane is not None:
            raw, orig_w, orig_h = _crop_active_pane_bgra(raw, orig_w, orig_h, pane)
            cropped = True
    png_bytes, out_w, out_h = _bgra_to_png(raw, orig_w, orig_h, max_width=max_width)
    return png_bytes, orig_w, orig_h, out_w, out_h, method, cropped


# ---------------------------------------------------------------------------
# Public diagnostics contract
# ---------------------------------------------------------------------------


def enumerate_etabs_processes() -> list[InstanceInfo]:
    """Every etabs.exe process with its main window (pid, window_title, hwnd). No COM."""
    pids = sorted(set(_list_etabs_pids()))
    if not pids:
        return []

    pid_set = set(pids)
    windows_by_pid: dict[int, list[dict]] = {pid: [] for pid in pids}
    for win in _list_top_level_windows():
        wpid = int(win.get("pid") or 0)
        if wpid in pid_set:
            windows_by_pid[wpid].append(win)

    instances: list[InstanceInfo] = []
    for pid in pids:
        main = _select_main_window(windows_by_pid[pid])
        instances.append(
            InstanceInfo(
                pid=pid,
                window_title=str(main["title"]) if main is not None else "",
                hwnd=int(main["hwnd"]) if main is not None else None,
                model_file=None,
                locked=None,
            )
        )
    return instances


def find_modal_dialogs(pid: int) -> list[dict]:
    """Visible dialogs owned by `pid`: [{"hwnd", "title", "class_name"}]."""
    if pid <= 0:
        return []
    windows = [w for w in _list_top_level_windows(pid_filter=pid) if int(w.get("pid") or 0) == pid]
    if not windows:
        return []
    main = _select_main_window(windows)
    main_hwnd = int(main["hwnd"]) if main is not None else None

    dialogs: list[dict] = []
    for win in windows:
        if _is_modal_dialog_window(win, main_hwnd):
            dialogs.append(
                {
                    "hwnd": int(win["hwnd"]),
                    "title": str(win.get("title") or ""),
                    "class_name": str(win.get("class_name") or ""),
                }
            )
    return dialogs


def capture_window_png(pid: int, crop_active_pane: bool = False) -> bytes:
    """PNG of the main window of `pid` via PrintWindow (BitBlt fallback)."""
    hwnd = _find_main_hwnd_for_pid(pid)
    if hwnd is None:
        raise EtabsError(f"Could not find a visible ETABS main window for PID {pid}.")
    png_bytes, *_ = _capture_hwnd_to_png(hwnd, crop_active_pane=crop_active_pane)
    return png_bytes


def snapshot(pid: int | None = None) -> dict:
    """{"worker": worker.busy_info(), "lock_free": worker.lock_is_free(), "dialogs": [...]}."""
    return {
        "worker": worker.busy_info(),
        "lock_free": worker.lock_is_free(),
        "dialogs": find_modal_dialogs(pid) if pid is not None else [],
    }

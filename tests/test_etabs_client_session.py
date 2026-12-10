"""Work item 1B (plan v3, phase 1): worker / diagnostics / session with mocks only (no ETABS)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
import struct
import threading
import time
from typing import Any

import pytest

from etabs_mcp.etabs_client import diagnostics, guards, session, worker
from etabs_mcp.etabs_client.errors import (
    ApiCallError,
    ComTimeoutError,
    EtabsError,
    InstanceSelectionRequiredError,
    WorkerBusyError,
    WrongModelError,
)
from etabs_mcp.etabs_client.results import InstanceInfo, SaveState, Target


# ---------------------------------------------------------------- helpers / fixtures


def _wait_worker_idle(timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while worker.is_busy() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not worker.is_busy(), f"worker still busy after {timeout_s}s: {worker.busy_info()}"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """Keep tests isolated from host env vars, Windows named mutex, and prior pin state."""
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")
    for var in ("ETABS_MCP_PID", "ETABS_EXE_PATH", "ETABS_MCP_COM_TIMEOUT_S", "ETABS_MCP_LOCK_TIMEOUT_S"):
        monkeypatch.delenv(var, raising=False)
    session.clear_pin()
    _wait_worker_idle()
    yield
    session.clear_pin()
    _wait_worker_idle()


class FakeComError(Exception):
    def __init__(self, hresult: int, message: str = "fake COM error"):
        super().__init__(hresult, message, None)
        self.hresult = hresult


class FakeSapModel:
    def __init__(
        self,
        filename: str = r"C:\Jobs\ModelA.EDB",
        *,
        short_filename: str | None = None,
        filepath: str | None = None,
        locked: bool = False,
        units_2: tuple[int, int, int] | None = (6, 5, 2),
        preset: int = 0,
        filename_errors: list[BaseException] | None = None,
    ):
        self.filename = filename
        self.short_filename = short_filename
        self.filepath = filepath
        self.locked = locked
        self.units_2 = units_2
        self.preset = preset
        self.filename_errors = list(filename_errors or [])
        self.filename_calls: list[bool] = []

    def GetModelFilename(self, include_path: bool = True) -> str:
        self.filename_calls.append(include_path)
        if self.filename_errors:
            raise self.filename_errors.pop(0)
        if include_path:
            return self.filename
        if self.short_filename is not None:
            return self.short_filename
        return os.path.basename(self.filename)

    def GetModelFilepath(self) -> str:
        if self.filepath is not None:
            return self.filepath
        return os.path.dirname(self.filename)

    def GetModelIsLocked(self) -> bool:
        return self.locked

    def GetPresentUnits(self) -> int:
        return self.preset

    def GetPresentUnits_2(self, *args: Any) -> list[int]:
        if self.units_2 is None:
            raise AttributeError("GetPresentUnits_2 unavailable")
        return [*self.units_2, 0]

    def SetPresentUnits_2(self, force: int, length: int, temperature: int) -> int:
        self.units_2 = (force, length, temperature)
        return 0


class FakeOAPI:
    def __init__(self, model: Any | None = None, *, start_ret: int = 0):
        self.SapModel = model
        self.start_ret = start_ret
        self.application_start_calls = 0

    def ApplicationStart(self) -> int:
        self.application_start_calls += 1
        return self.start_ret


class FakeHelper:
    """Mock cHelper that forbids legacy GetObject() and records GetObjectProcess/CreateObject calls."""

    def __init__(
        self,
        by_pid: dict[int, Any] | None = None,
        *,
        started_app: Any | None = None,
    ):
        self.by_pid: dict[int, Any] = dict(by_pid or {})
        self.started_app = started_app
        self.get_object_process_calls: list[tuple[str, int]] = []
        self.create_object_calls: list[str] = []
        self.create_object_progid_calls: list[str] = []

    def GetObject(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("GetObject() must never be called; session.py must use GetObjectProcess(PROG_ID, pid)")

    def GetObjectProcess(self, prog_id: str, pid: int) -> Any:
        self.get_object_process_calls.append((prog_id, pid))
        if pid not in self.by_pid:
            raise RuntimeError(f"No ETABS COM object registered for PID {pid}")
        entry = self.by_pid[pid]
        if callable(entry):
            entry = entry(pid)
        if isinstance(entry, BaseException):
            raise entry
        return entry

    def CreateObject(self, exe_path: str) -> Any:
        self.create_object_calls.append(exe_path)
        return self.started_app

    def CreateObjectProgID(self, prog_id: str) -> Any:
        self.create_object_progid_calls.append(prog_id)
        return self.started_app


def _make_win(
    hwnd: int,
    pid: int,
    title: str,
    *,
    class_name: str = "WindowsForms10.Window.8.app",
    owner: int = 0,
    area: int = 1920 * 1080,
    visible: bool = True,
    is_popup: bool = False,
    is_dialog_frame: bool = False,
    is_tool_window: bool = False,
) -> dict[str, Any]:
    return {
        "hwnd": hwnd,
        "pid": pid,
        "title": title,
        "class_name": class_name,
        "owner": owner,
        "area": area,
        "visible": visible,
        "is_popup": is_popup,
        "is_dialog_frame": is_dialog_frame,
        "is_tool_window": is_tool_window,
    }


def _solid_bgra(width: int, height: int, b: int = 40, g: int = 80, r: int = 120, a: int = 255) -> bytes:
    return bytes([b, g, r, a]) * (width * height)


def _png_dimensions(png: bytes) -> tuple[int, int]:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert png[12:16] == b"IHDR"
    return struct.unpack(">II", png[16:24])


def _install_fake_etabs(
    monkeypatch,
    instances: list[InstanceInfo],
    by_pid: dict[int, Any],
    *,
    dialogs_by_pid: dict[int, list[dict]] | None = None,
    started_app: Any | None = None,
) -> FakeHelper:
    helper = FakeHelper(by_pid, started_app=started_app)
    monkeypatch.setattr(session, "_helper", lambda: helper)
    monkeypatch.setattr(diagnostics, "enumerate_etabs_processes", lambda: list(instances))
    dlg_map = dialogs_by_pid or {}
    monkeypatch.setattr(diagnostics, "find_modal_dialogs", lambda pid: list(dlg_map.get(pid, [])))
    return helper


# ============================================================================
# 1. worker.py tests
# ============================================================================


def test_etabs_lock_reentrancy_and_cross_thread_exclusion():
    active = 0
    max_active = 0
    events: list[str] = []
    guard = threading.Lock()

    def run_thread(label: str) -> None:
        nonlocal active, max_active
        with worker.etabs_lock(timeout_s=2.0):
            # Nested acquire on same thread must succeed without deadlock.
            with worker.etabs_lock(timeout_s=0.5):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                    events.append(f"start:{label}")
                time.sleep(0.05)
                with guard:
                    events.append(f"end:{label}")
                    active -= 1

    t1 = threading.Thread(target=run_thread, args=("A",))
    t2 = threading.Thread(target=run_thread, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert max_active == 1
    assert len(events) == 4
    assert (events[0], events[1]) in (("start:A", "end:A"), ("start:B", "end:B"))


def test_etabs_lock_timeout_and_env_override(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with worker.etabs_lock(timeout_s=2.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(timeout=1.0)
        # Explicit timeout_s
        with pytest.raises(EtabsError, match="Timed out"):
            with worker.etabs_lock(timeout_s=0.06):
                pass
        # Env override ETABS_MCP_LOCK_TIMEOUT_S
        monkeypatch.setenv("ETABS_MCP_LOCK_TIMEOUT_S", "0.06")
        t0 = time.monotonic()
        with pytest.raises(EtabsError, match="Timed out"):
            with worker.etabs_lock():
                pass
        assert time.monotonic() - t0 < 1.0
    finally:
        release.set()
        t.join(timeout=2.0)

    # Invalid env falls back to DEFAULT_LOCK_TIMEOUT_S; floor is 0.05s
    monkeypatch.setenv("ETABS_MCP_LOCK_TIMEOUT_S", "not-a-number")
    assert worker._lock_timeout_s() == worker.DEFAULT_LOCK_TIMEOUT_S
    assert worker._lock_timeout_s(0.001) == 0.05


def test_etabs_lock_os_mutex_enable_disable_and_timeout(monkeypatch):
    class FakeKernel32:
        def __init__(self, wait_result: int = worker._WAIT_OBJECT_0):
            self.wait_result = wait_result
            self.created: list[str] = []
            self.waits: list[tuple[int, int]] = []
            self.released: list[int] = []
            self.closed: list[int] = []

        def CreateMutexW(self, _sa, _init_owner, name):
            self.created.append(name)
            return 77

        def WaitForSingleObject(self, handle, ms):
            self.waits.append((int(handle), int(ms)))
            return self.wait_result

        def ReleaseMutex(self, handle):
            self.released.append(int(handle.value if hasattr(handle, "value") else handle))
            return 1

        def CloseHandle(self, handle):
            self.closed.append(int(handle.value if hasattr(handle, "value") else handle))
            return 1

    # Disabled via env -> kernel32 never called
    fake_disabled = FakeKernel32()
    monkeypatch.setattr(worker, "_configure_kernel32", lambda: fake_disabled)
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "true")
    with worker.etabs_lock(timeout_s=0.5):
        pass
    assert fake_disabled.created == []

    if os.name != "nt":
        pytest.skip("Windows named mutex paths require os.name == 'nt'")

    # Enabled -> acquires once even on nested reentrant lock, releases + closes once on exit
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "0")
    fake_ok = FakeKernel32(worker._WAIT_OBJECT_0)
    monkeypatch.setattr(worker, "_configure_kernel32", lambda: fake_ok)
    with worker.etabs_lock(timeout_s=0.5):
        with worker.etabs_lock(timeout_s=0.5):
            pass
    assert fake_ok.created == [worker._LOCK_MUTEX_NAME]
    assert len(fake_ok.waits) == 1
    assert fake_ok.released == [77]
    assert fake_ok.closed == [77]

    # WAIT_ABANDONED still acquires and releases cleanly
    fake_abandoned = FakeKernel32(worker._WAIT_ABANDONED)
    monkeypatch.setattr(worker, "_configure_kernel32", lambda: fake_abandoned)
    with worker.etabs_lock(timeout_s=0.5):
        pass
    assert fake_abandoned.released == [77] and fake_abandoned.closed == [77]

    # WAIT_TIMEOUT raises EtabsError, closes handle, and leaves in-process lock free
    fake_timeout = FakeKernel32(worker._WAIT_TIMEOUT)
    monkeypatch.setattr(worker, "_configure_kernel32", lambda: fake_timeout)
    with pytest.raises(EtabsError, match="Timed out"):
        with worker.etabs_lock(timeout_s=0.1):
            pass
    assert fake_timeout.released == [] and fake_timeout.closed == [77]
    monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "1")
    assert worker.lock_is_free() is True


def test_lock_is_free_non_blocking_same_thread_and_cross_thread(monkeypatch):
    assert worker.lock_is_free() is True

    # Same thread holding reentrant lock -> must report False without blocking
    with worker.etabs_lock(timeout_s=1.0):
        assert worker.lock_is_free() is False
        with worker.etabs_lock(timeout_s=1.0):
            assert worker.lock_is_free() is False
        assert worker.lock_is_free() is False
    assert worker.lock_is_free() is True

    # Cross-thread holding lock -> must return False immediately
    entered = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with worker.etabs_lock(timeout_s=2.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(timeout=1.0)
        t0 = time.monotonic()
        assert worker.lock_is_free() is False
        assert time.monotonic() - t0 < 0.2
    finally:
        release.set()
        t.join(timeout=2.0)
    assert worker.lock_is_free() is True

    # Non-blocking OS mutex probe (timeout 0) when OS mutex is enabled
    if os.name == "nt":
        monkeypatch.setenv("ETABS_MCP_DISABLE_OS_MUTEX", "0")
        calls: list[tuple[str, Any]] = []

        class ProbeKernel32:
            def __init__(self, wait_res: int):
                self.wait_res = wait_res

            def CreateMutexW(self, _sa, _init_owner, name):
                calls.append(("create", name))
                return 88

            def WaitForSingleObject(self, handle, ms):
                calls.append(("wait", int(ms)))
                return self.wait_res

            def ReleaseMutex(self, handle):
                calls.append(("release", int(handle.value)))
                return 1

            def CloseHandle(self, handle):
                calls.append(("close", int(handle.value)))
                return 1

        monkeypatch.setattr(worker, "_configure_kernel32", lambda: ProbeKernel32(worker._WAIT_TIMEOUT))
        assert worker.lock_is_free() is False
        assert calls == [("create", worker._LOCK_MUTEX_NAME), ("wait", 0), ("close", 88)]

        calls.clear()
        monkeypatch.setattr(worker, "_configure_kernel32", lambda: ProbeKernel32(worker._WAIT_OBJECT_0))
        assert worker.lock_is_free() is True
        assert calls == [("create", worker._LOCK_MUTEX_NAME), ("wait", 0), ("release", 88), ("close", 88)]


def test_run_com_uses_single_sta_thread_and_tracks_busy_info():
    started = threading.Event()
    release = threading.Event()
    observed_info: list[dict | None] = []

    def thread_ident(tag: str, *, scale: int = 1) -> tuple[int, str, str, int]:
        th = threading.current_thread()
        return th.ident or 0, th.name, tag, scale

    def tracked_op() -> str:
        started.set()
        release.wait(timeout=2.0)
        return "done"

    async def main():
        r1 = await worker.run_com(thread_ident, "first", scale=2)
        r2 = await worker.run_com(thread_ident, "second", scale=3)
        assert r1[0] == r2[0]  # single dedicated thread
        assert r1[1].startswith("etabs-com")
        assert (r1[2], r1[3], r2[2], r2[3]) == ("first", 2, "second", 3)

        task = asyncio.create_task(worker.run_com(tracked_op))
        await asyncio.to_thread(started.wait, 1.0)
        assert worker.is_busy() is True
        info = worker.busy_info()
        assert info is not None
        assert info["operation"].endswith("tracked_op")
        assert info["operation_id"] is None
        assert info["timed_out"] is False
        assert info["elapsed_s"] >= 0.0
        assert datetime.fromisoformat(info["started_at"]).tzinfo is not None
        # Mutating returned dict must not affect internal state
        info["operation"] = "mutated"
        assert worker.busy_info()["operation"].endswith("tracked_op")
        observed_info.append(info)

        release.set()
        assert await task == "done"
        assert worker.is_busy() is False
        assert worker.busy_info() is None

    asyncio.run(main())
    assert len(observed_info) == 1


def test_run_com_timed_normal_return():
    def compute(a: int, b: int, *, mult: int = 1) -> int:
        return (a + b) * mult

    result = asyncio.run(
        worker.run_com_timed(
            compute,
            args=(3, 4),
            kwargs={"mult": 5},
            operation="compute_sum",
            timeout_s=2.0,
            operation_id="op-001",
        )
    )
    assert result == 35
    assert worker.is_busy() is False
    assert worker.busy_info() is None


def test_run_com_timed_propagates_normal_exception_and_clears_busy():
    def explode() -> None:
        raise ApiCallError("FrameObj.AddByCoord", 3)

    with pytest.raises(ApiCallError) as info:
        asyncio.run(worker.run_com_timed(explode, operation="add_frame", timeout_s=2.0, operation_id="op-fail"))
    assert (info.value.action, info.value.ret) == ("FrameObj.AddByCoord", 3)
    assert worker.is_busy() is False
    assert worker.busy_info() is None


def test_run_com_timed_timeout_busy_reject_and_recovery():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    secondary_called = False

    def slow_com_call() -> str:
        started.set()
        release.wait(timeout=3.0)
        finished.set()
        return "late-result"

    def quick_call() -> str:
        nonlocal secondary_called
        secondary_called = True
        return "ok"

    async def main():
        t0 = time.monotonic()
        with pytest.raises(ComTimeoutError) as info:
            await worker.run_com_timed(
                slow_com_call,
                operation="run_analysis",
                timeout_s=0.06,
                operation_id="op-hang-1",
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.8
        assert (info.value.operation, info.value.timeout_s, info.value.operation_id) == (
            "run_analysis",
            0.06,
            "op-hang-1",
        )

        # Underlying call was NOT cancelled and is still running
        assert started.is_set()
        assert not finished.is_set()
        assert worker.is_busy() is True
        b = worker.busy_info()
        assert b is not None
        assert b["operation"] == "run_analysis"
        assert b["operation_id"] == "op-hang-1"
        assert b["timed_out"] is True
        assert b["elapsed_s"] >= 0.0
        assert datetime.fromisoformat(b["started_at"]).tzinfo is not None

        # Subsequent run_com_timed while hung raises WorkerBusyError immediately without calling fn
        t1 = time.monotonic()
        with pytest.raises(WorkerBusyError, match="run_analysis"):
            await worker.run_com_timed(quick_call, operation="quick", timeout_s=1.0)
        assert time.monotonic() - t1 < 0.2
        assert secondary_called is False

        # Release the hung call -> runs to completion -> worker recovers cleanly
        release.set()
        assert await asyncio.to_thread(finished.wait, 2.0)
        await asyncio.to_thread(_wait_worker_idle, 2.0)

        assert worker.is_busy() is False
        assert worker.busy_info() is None
        assert await worker.run_com_timed(quick_call, operation="quick_after", timeout_s=1.0) == "ok"
        assert secondary_called is True

    try:
        asyncio.run(main())
    finally:
        release.set()


def test_run_com_timed_recovery_when_hung_call_raises_no_unretrieved_future():
    started = threading.Event()
    release = threading.Event()
    loop_errors: list[dict[str, Any]] = []

    def failing_hung_call() -> None:
        started.set()
        release.wait(timeout=3.0)
        raise RuntimeError("COM crashed after timeout")

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))

        with pytest.raises(ComTimeoutError):
            await worker.run_com_timed(
                failing_hung_call,
                operation="failing_hang",
                timeout_s=0.05,
                operation_id="op-err-1",
            )

        assert started.is_set()
        assert worker.is_busy() is True
        release.set()

        # Wait on the same event loop so done-callbacks fire and can be verified
        deadline = time.monotonic() + 2.0
        while worker.is_busy() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)

        assert worker.is_busy() is False
        assert worker.busy_info() is None
        assert loop_errors == []
        assert await worker.run_com_timed(lambda: "recovered", operation="after_err", timeout_s=1.0) == "recovered"

    try:
        asyncio.run(main())
    finally:
        release.set()


def test_run_com_timed_env_timeout_override_and_validation(monkeypatch):
    release = threading.Event()

    def block() -> str:
        release.wait(timeout=2.0)
        return "done"

    monkeypatch.setenv("ETABS_MCP_COM_TIMEOUT_S", "0.05")
    assert worker._com_timeout_s() == pytest.approx(0.05)

    try:
        with pytest.raises(ComTimeoutError) as info:
            asyncio.run(worker.run_com_timed(block, operation="env_timeout_op"))
        assert info.value.timeout_s == pytest.approx(0.05)
    finally:
        release.set()
        _wait_worker_idle()

    # Invalid env falls back to DEFAULT_COM_TIMEOUT_S
    monkeypatch.setenv("ETABS_MCP_COM_TIMEOUT_S", "invalid")
    assert worker._com_timeout_s() == worker.DEFAULT_COM_TIMEOUT_S
    monkeypatch.setenv("ETABS_MCP_COM_TIMEOUT_S", "-5")
    assert worker._com_timeout_s() == worker.DEFAULT_COM_TIMEOUT_S

    # Invalid explicit timeout_s raises EtabsError
    for bad in (0, -1.0, float("nan"), float("inf")):
        with pytest.raises(EtabsError, match="Invalid COM timeout"):
            asyncio.run(worker.run_com_timed(lambda: None, operation="bad", timeout_s=bad))


def test_run_com_timed_queues_normally_behind_non_timed_out_call():
    first_entered = threading.Event()
    release_first = threading.Event()
    order: list[str] = []

    def first() -> str:
        first_entered.set()
        release_first.wait(timeout=2.0)
        order.append("first")
        return "1"

    def second() -> str:
        order.append("second")
        return "2"

    async def main():
        t1 = asyncio.create_task(worker.run_com_timed(first, operation="first", timeout_s=2.0))
        await asyncio.to_thread(first_entered.wait, 1.0)
        t2 = asyncio.create_task(worker.run_com_timed(second, operation="second", timeout_s=2.0))
        await asyncio.sleep(0.03)
        release_first.set()
        assert await asyncio.gather(t1, t2) == ["1", "2"]

    try:
        asyncio.run(main())
    finally:
        release_first.set()
    assert order == ["first", "second"]


@pytest.mark.parametrize("first_timed", [False, True])
def test_run_com_timed_queued_timeout_cancels_call_so_it_never_runs(first_timed):
    """A call that times out while still queued must never reach ETABS later."""
    first_entered = threading.Event()
    release_first = threading.Event()
    ran: list[str] = []

    def first() -> str:
        first_entered.set()
        release_first.wait(timeout=3.0)
        ran.append("first")
        return "1"

    def queued_write() -> str:
        ran.append("queued_write")
        return "B"

    async def main():
        if first_timed:
            t1 = asyncio.create_task(worker.run_com_timed(first, operation="first", timeout_s=3.0))
        else:
            t1 = asyncio.create_task(worker.run_com(first))
        await asyncio.to_thread(first_entered.wait, 1.0)

        with pytest.raises(WorkerBusyError) as excinfo:
            await worker.run_com_timed(queued_write, operation="queued_write", timeout_s=0.1, operation_id="op-b")
        assert not isinstance(excinfo.value, ComTimeoutError)
        msg = str(excinfo.value)
        assert "queued_write (op-b)" in msg and "nothing was changed" in msg

        # The cancelled call is gone from the busy list; the running call is reported, not timed out.
        info = worker.busy_info()
        assert info is not None and info["timed_out"] is False
        assert info["operation"] != "queued_write"

        release_first.set()
        assert await t1 == "1"
        await asyncio.to_thread(_wait_worker_idle)
        # The worker is free and accepts new work; nothing was left marked as hung.
        assert await worker.run_com_timed(lambda: "after", operation="after", timeout_s=2.0) == "after"

    try:
        asyncio.run(main())
    finally:
        release_first.set()
    _wait_worker_idle()
    assert ran == ["first"]


# ============================================================================
# 2. diagnostics.py tests
# ============================================================================


def test_enumerate_etabs_processes_filters_selects_main_and_handles_multiple_pids(monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "_list_processes",
        lambda: [
            (400, "notepad.exe"),
            (200, "ETABS.EXE"),
            (150, "etabs-mcp.exe"),
            (100, "etabs.exe"),
            (100, "etabs.exe"),  # duplicate entry
            (300, "Etabs.exe"),  # process with no visible window yet
            (500, "SAP2000.exe"),
        ],
    )
    windows = [
        # PID 100: main window + larger popup + dialog + tool window + untitled window
        _make_win(1001, 100, "Warning", class_name="#32770", owner=1003, area=50000),
        _make_win(1002, 100, "Floating Popup", area=3000000, is_popup=True),
        _make_win(1003, 100, "ETABS Ultimate 22.7.0 - TowerA.EDB", area=1920 * 1040),
        _make_win(1004, 100, "Model Explorer", area=1920 * 1080, is_tool_window=True),
        _make_win(1005, 100, "", area=1920 * 1080),
        _make_win(1006, 100, "Owned Child", owner=1003, area=2500000),
        # PID 200: two unowned titled non-tool windows of equal area -> "etabs" tie-breaker wins
        _make_win(2001, 200, "Splash Screen", area=1600 * 900),
        _make_win(2002, 200, "ETABS Ultimate 22.7.0 - TowerB.EDB", area=1600 * 900),
        # Other PID
        _make_win(4001, 400, "Notepad", area=1000 * 800),
    ]
    monkeypatch.setattr(diagnostics, "_list_top_level_windows", lambda pid_filter=None: list(windows))

    result = diagnostics.enumerate_etabs_processes()
    assert result == [
        InstanceInfo(pid=100, window_title="ETABS Ultimate 22.7.0 - TowerA.EDB", hwnd=1003, model_file=None, locked=None),
        InstanceInfo(pid=200, window_title="ETABS Ultimate 22.7.0 - TowerB.EDB", hwnd=2002, model_file=None, locked=None),
        InstanceInfo(pid=300, window_title="", hwnd=None, model_file=None, locked=None),
    ]


def test_find_modal_dialogs_returns_owned_and_dialog_windows_only(monkeypatch):
    windows = [
        _make_win(1000, 100, "ETABS Ultimate 22.7.0 - TowerA.EDB", area=1920 * 1040),
        _make_win(1001, 100, "Analysis Warning", class_name="#32770", owner=1000, area=400 * 200),
        _make_win(1002, 100, "", class_name="#32770", owner=1000, area=300 * 150),  # #32770 included even if untitled
        _make_win(1003, 100, "Select Plan View", class_name="WindowsForms10.Window", owner=1000, area=500 * 400),
        _make_win(1004, 100, "Floating Modal", class_name="CustomDialog", is_dialog_frame=True, area=350 * 250),
        # Exclusions:
        _make_win(1005, 100, "", class_name="WindowsForms10.ToolStripDropDown", owner=1000, is_popup=True, area=200 * 300),
        _make_win(1006, 100, "Tooltip", class_name="tooltips_class32", owner=1000, area=100 * 20),
        _make_win(1007, 100, "Shadow", class_name="SysShadow", owner=1000, area=100 * 20),
        _make_win(1008, 100, "Hidden Dialog", class_name="#32770", owner=1000, visible=False, area=300 * 200),
        _make_win(2001, 200, "Other PID Dialog", class_name="#32770", owner=2000, area=300 * 200),
    ]
    monkeypatch.setattr(diagnostics, "_list_top_level_windows", lambda pid_filter=None: list(windows))

    dialogs = diagnostics.find_modal_dialogs(100)
    assert dialogs == [
        {"hwnd": 1001, "title": "Analysis Warning", "class_name": "#32770"},
        {"hwnd": 1002, "title": "", "class_name": "#32770"},
        {"hwnd": 1003, "title": "Select Plan View", "class_name": "WindowsForms10.Window"},
        {"hwnd": 1004, "title": "Floating Modal", "class_name": "CustomDialog"},
    ]
    assert diagnostics.find_modal_dialogs(0) == []
    assert diagnostics.find_modal_dialogs(-5) == []


def test_capture_window_png_print_window_and_bitblt_fallback(monkeypatch):
    from types import SimpleNamespace

    user32 = SimpleNamespace(IsHungAppWindow=lambda hwnd: False)
    monkeypatch.setattr(diagnostics, "_win32", lambda: (user32, None, None))
    monkeypatch.setattr(diagnostics, "_find_main_hwnd_for_pid", lambda pid: 555 if pid == 100 else None)
    monkeypatch.setattr(diagnostics, "_window_capture_rect", lambda hwnd, client_area_only=False: (10, 20, 64, 48))

    # 1. PrintWindow happy path -> valid PNG, BitBlt NOT called
    bitblt_calls: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(
        diagnostics,
        "_grab_bgra_print_window",
        lambda hwnd, w, h, client_area_only=False: _solid_bgra(w, h, b=10, g=20, r=30),
    )
    monkeypatch.setattr(
        diagnostics,
        "_grab_bgra_bitblt",
        lambda l, t, w, h: (bitblt_calls.append((l, t, w, h)), _solid_bgra(w, h, b=99, g=88, r=77))[1],
    )
    png = diagnostics.capture_window_png(100, crop_active_pane=False)
    assert _png_dimensions(png) == (64, 48)
    assert bitblt_calls == []

    # 2. PrintWindow returns None -> falls back to BitBlt
    monkeypatch.setattr(diagnostics, "_grab_bgra_print_window", lambda hwnd, w, h, client_area_only=False: None)
    png_fallback = diagnostics.capture_window_png(100, crop_active_pane=False)
    assert _png_dimensions(png_fallback) == (64, 48)
    assert bitblt_calls == [(10, 20, 64, 48)]

    # 3. PrintWindow returns all-black BGRA -> falls back to BitBlt
    bitblt_calls.clear()
    monkeypatch.setattr(
        diagnostics,
        "_grab_bgra_print_window",
        lambda hwnd, w, h, client_area_only=False: b"\x00\x00\x00\xff" * (w * h),
    )
    png_black_fallback = diagnostics.capture_window_png(100, crop_active_pane=False)
    assert _png_dimensions(png_black_fallback) == (64, 48)
    assert bitblt_calls == [(10, 20, 64, 48)]

    # 4. Missing main window for PID -> EtabsError
    with pytest.raises(EtabsError, match="PID 999"):
        diagnostics.capture_window_png(999)


def test_capture_window_png_minimized_or_zero_size_raises(monkeypatch):
    monkeypatch.setattr(diagnostics, "_is_windows", lambda: True)
    monkeypatch.setattr(diagnostics, "_find_main_hwnd_for_pid", lambda pid: 555)

    class FakeUser32:
        def __init__(self, *, iconic: bool = False, width: int = 800, height: int = 600):
            self.iconic = iconic
            self.width = width
            self.height = height

        def IsIconic(self, hwnd):
            return 1 if self.iconic else 0

        def GetWindowRect(self, hwnd, rect_ptr):
            rect = rect_ptr._obj
            rect.left, rect.top = 0, 0
            rect.right, rect.bottom = self.width, self.height
            return 1

    monkeypatch.setattr(diagnostics, "_win32", lambda: (FakeUser32(iconic=True), None, None))
    with pytest.raises(EtabsError, match="minimized"):
        diagnostics.capture_window_png(100)

    monkeypatch.setattr(diagnostics, "_win32", lambda: (FakeUser32(iconic=False, width=0, height=600), None, None))
    with pytest.raises(EtabsError, match="zero size"):
        diagnostics.capture_window_png(100)


def test_capture_window_png_crop_active_pane(monkeypatch):
    full_w, full_h = 400, 300
    buf = bytearray(_solid_bgra(full_w, full_h, b=255, g=255, r=255))
    # Draw non-white geometry inside pane rect (100, 40, 360, 260) below the 24px tab bar
    pane_rect = (100, 40, 360, 260)
    for y in range(40 + 24 + 40, 40 + 24 + 120):
        for x in range(100 + 50, 100 + 150):
            idx = (y * full_w + x) * 4
            buf[idx : idx + 4] = bytes([20, 40, 200, 255])

    monkeypatch.setattr(diagnostics, "_find_main_hwnd_for_pid", lambda pid: 777)
    monkeypatch.setattr(
        diagnostics,
        "_capture_hwnd_bgra",
        lambda hwnd, client_area_only=False: (bytes(buf), full_w, full_h, "PrintWindow"),
    )
    monkeypatch.setattr(diagnostics, "_get_main_pane_rect", lambda hwnd, bgra_info=None: pane_rect)

    png_full = diagnostics.capture_window_png(100, crop_active_pane=False)
    png_crop = diagnostics.capture_window_png(100, crop_active_pane=True)
    assert _png_dimensions(png_full) == (400, 300)
    cw, ch = _png_dimensions(png_crop)
    assert 0 < cw <= (pane_rect[2] - pane_rect[0])
    assert 0 < ch < (pane_rect[3] - pane_rect[1])


def test_diagnostics_snapshot_returns_immediately_while_worker_hung_and_lock_held(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    expected_dialogs = [{"hwnd": 9001, "title": "ETABS Warning", "class_name": "#32770"}]
    monkeypatch.setattr(diagnostics, "find_modal_dialogs", lambda pid: expected_dialogs if pid == 100 else [])

    def hung_com() -> str:
        started.set()
        release.wait(timeout=3.0)
        return "finally-done"

    async def main():
        with pytest.raises(ComTimeoutError):
            await worker.run_com_timed(
                hung_com,
                operation="run_concrete_design",
                timeout_s=0.05,
                operation_id="op-snap-1",
            )
        assert started.is_set()

        # Worker is hung AND holds etabs_lock on the STA thread; snapshot() must return immediately!
        t0 = time.monotonic()
        snap = diagnostics.snapshot(100)
        assert time.monotonic() - t0 < 0.2
        assert snap["lock_free"] is False
        assert snap["dialogs"] == expected_dialogs
        assert snap["worker"] is not None
        assert snap["worker"]["operation"] == "run_concrete_design"
        assert snap["worker"]["operation_id"] == "op-snap-1"
        assert snap["worker"]["timed_out"] is True

        release.set()
        await asyncio.to_thread(_wait_worker_idle, 2.0)

        idle_snap = diagnostics.snapshot(None)
        assert idle_snap == {"worker": None, "lock_free": True, "dialogs": []}

    try:
        asyncio.run(main())
    finally:
        release.set()


# ============================================================================
# 3. session.py tests
# ============================================================================


def test_attach_always_uses_get_object_process_for_0_1_2_and_env_pid(monkeypatch):
    m1 = FakeSapModel(r"C:\Jobs\A.EDB")
    m2 = FakeSapModel(r"C:\Jobs\B.EDB")
    app1, app2 = FakeOAPI(m1), FakeOAPI(m2)
    inst1 = InstanceInfo(pid=101, window_title="ETABS - A", hwnd=11)
    inst2 = InstanceInfo(pid=202, window_title="ETABS - B", hwnd=22)

    # 0 instances -> EtabsError
    helper0 = _install_fake_etabs(monkeypatch, [], {})
    with pytest.raises(EtabsError, match="No running ETABS instance"):
        session.attach()
    assert helper0.get_object_process_calls == []

    # 1 instance -> attaches via GetObjectProcess(PROG_ID, 101), never GetObject
    helper1 = _install_fake_etabs(monkeypatch, [inst1], {101: app1})
    assert session.attach() is app1
    assert helper1.get_object_process_calls == [(session.PROG_ID, 101)]

    # 2 instances, pid=None, no env -> InstanceSelectionRequiredError carrying instances
    helper2 = _install_fake_etabs(monkeypatch, [inst1, inst2], {101: app1, 202: app2})
    with pytest.raises(InstanceSelectionRequiredError) as info:
        session.attach()
    assert [i.pid for i in info.value.instances] == [101, 202]
    assert helper2.get_object_process_calls == []

    # Explicit pid selects target even with 2 instances
    assert session.attach(202) is app2
    assert helper2.get_object_process_calls == [(session.PROG_ID, 202)]

    # ETABS_MCP_PID env override selects target even with 2 instances
    monkeypatch.setenv("ETABS_MCP_PID", "101")
    assert session.attach() is app1
    assert helper2.get_object_process_calls[-1] == (session.PROG_ID, 101)

    # Invalid ETABS_MCP_PID -> EtabsError
    for bad_pid in ("abc", "0", "-10"):
        monkeypatch.setenv("ETABS_MCP_PID", bad_pid)
        with pytest.raises(EtabsError, match="Invalid ETABS_MCP_PID"):
            session.attach()

    # Null SapModel -> EtabsError
    monkeypatch.delenv("ETABS_MCP_PID", raising=False)
    _install_fake_etabs(monkeypatch, [inst1], {101: FakeOAPI(None)})
    with pytest.raises(EtabsError, match="null SapModel"):
        session.attach(101)


def test_start_default_progid_exe_override_and_application_start_check(monkeypatch):
    # Default ProgID
    oapi = FakeOAPI(FakeSapModel(), start_ret=0)
    helper = _install_fake_etabs(monkeypatch, [], {}, started_app=oapi)
    assert session.start() is oapi
    assert helper.create_object_progid_calls == [session.PROG_ID]
    assert helper.create_object_calls == []
    assert oapi.application_start_calls == 1

    # ETABS_EXE_PATH override
    oapi2 = FakeOAPI(FakeSapModel(), start_ret=0)
    helper2 = _install_fake_etabs(monkeypatch, [], {}, started_app=oapi2)
    exe_path = r"C:\Program Files\Computers and Structures\ETABS 22\ETABS.exe"
    monkeypatch.setenv("ETABS_EXE_PATH", exe_path)
    assert session.start() is oapi2
    assert helper2.create_object_calls == [exe_path]
    assert helper2.create_object_progid_calls == []
    assert oapi2.application_start_calls == 1

    # Non-zero ApplicationStart ret -> ApiCallError
    bad_oapi = FakeOAPI(FakeSapModel(), start_ret=2)
    _install_fake_etabs(monkeypatch, [], {}, started_app=bad_oapi)
    with pytest.raises(ApiCallError) as info:
        session.start()
    assert (info.value.action, info.value.ret) == ("ApplicationStart", 2)


def test_pin_rules_auto_pin_no_silent_switch_and_explicit_switch_resets_edits(monkeypatch):
    m1 = FakeSapModel(r"C:\Jobs\A.EDB")
    m2 = FakeSapModel(r"C:\Jobs\B.EDB")
    app1, app2 = FakeOAPI(m1), FakeOAPI(m2)
    inst1 = InstanceInfo(pid=101, window_title="ETABS - A", hwnd=11)
    inst2 = InstanceInfo(pid=202, window_title="ETABS - B", hwnd=22)

    # Unpinned + 2 instances -> refuses to auto-pin
    _install_fake_etabs(monkeypatch, [inst1, inst2], {101: app1, 202: app2})
    with pytest.raises(InstanceSelectionRequiredError):
        session.pin()
    assert session.pinned() is None

    # Unpinned + 1 instance -> auto-pins
    _install_fake_etabs(monkeypatch, [inst1], {101: app1})
    p1 = session.pin()
    assert p1 == Target(pid=101, model_path=r"C:\Jobs\A.EDB", session_id=session.SESSION_ID)
    assert session.pinned() == p1

    # Record MCP edit on pinned model
    session.record_mcp_edit()
    assert session.save_state(m1) is SaveState.UNSAVED_MCP_EDITS

    # Even if another instance appears or model changes, pin(None) NEVER silently switches pin
    _install_fake_etabs(monkeypatch, [inst2], {101: app1, 202: app2})
    assert session.pin() == p1
    assert session.save_state(m1) is SaveState.UNSAVED_MCP_EDITS

    # Re-pinning same PID + same model preserves edit counter
    assert session.pin(101) == p1
    assert session.save_state(m1) is SaveState.UNSAVED_MCP_EDITS

    # Explicit pin(202) switches pin and resets edit counter
    p2 = session.pin(202)
    assert p2 == Target(pid=202, model_path=r"C:\Jobs\B.EDB", session_id=session.SESSION_ID)
    assert session.pinned() == p2
    assert session.save_state(m2) is SaveState.UNKNOWN

    # clear_pin forgets pin and edit counter
    session.record_mcp_edit()
    session.clear_pin()
    assert session.pinned() is None
    assert session.save_state(m2) is SaveState.UNKNOWN


def test_app_caches_proxy_and_does_not_reconnect_on_non_disconnect_error(monkeypatch):
    m1 = FakeSapModel(r"C:\Jobs\A.EDB")
    app1 = FakeOAPI(m1)
    inst1 = InstanceInfo(pid=101, window_title="ETABS - A", hwnd=11)
    helper = _install_fake_etabs(monkeypatch, [inst1], {101: app1})

    # Outside a write call app() attaches once and never pins (1E-a); later calls reuse the proxy
    assert session.app() is app1
    assert session.sap_model() is m1
    assert session.pinned() is None
    assert len(helper.get_object_process_calls) == 1
    assert len(m1.filename_calls) >= 1  # health check in sap_model()

    # Non-disconnect COM error (E_FAIL) raises EtabsError without re-attaching
    m1.filename_errors.append(FakeComError(0x80004005, "E_FAIL"))
    with pytest.raises(EtabsError, match="health check failed"):
        session.app()
    assert len(helper.get_object_process_calls) == 1


@pytest.mark.parametrize(
    "hresult",
    [
        0x800706BA,  # RPC_S_SERVER_UNAVAILABLE unsigned
        -2147023174,  # RPC_S_SERVER_UNAVAILABLE signed
        0x80010108,  # RPC_E_DISCONNECTED unsigned
        -2147417848,  # RPC_E_DISCONNECTED signed
    ],
    ids=["rpc-unavail-u", "rpc-unavail-s", "rpc-disc-u", "rpc-disc-s"],
)
def test_app_reconnects_once_on_disconnect_and_verifies_target(monkeypatch, hresult):
    old_model = FakeSapModel(r"C:\Jobs\Tower.EDB")
    new_model = FakeSapModel(r"c:/jobs/sub/../tower.edb")  # same model after normalization
    old_app = FakeOAPI(old_model)
    new_app = FakeOAPI(new_model)
    apps = [old_app, new_app]
    inst1 = InstanceInfo(pid=101, window_title="ETABS - Tower", hwnd=11)
    helper = _install_fake_etabs(monkeypatch, [inst1], {101: lambda _pid: apps.pop(0)})

    assert session.app() is old_app
    assert len(helper.get_object_process_calls) == 1

    # Simulate disconnect on cached proxy health check -> re-attaches ONCE and caches new proxy
    old_model.filename_errors.append(FakeComError(hresult))
    assert session.app() is new_app
    assert len(helper.get_object_process_calls) == 2

    # Subsequent call uses the new cached proxy without another attach
    assert session.app() is new_app
    assert len(helper.get_object_process_calls) == 2


def test_app_reconnect_rejects_wrong_model_without_switching_pin(monkeypatch):
    old_model = FakeSapModel(r"C:\Jobs\TowerA.EDB")
    wrong_model = FakeSapModel(r"C:\Jobs\TowerB.EDB")
    apps = [FakeOAPI(old_model), FakeOAPI(wrong_model)]
    inst1 = InstanceInfo(pid=101, window_title="ETABS - TowerA", hwnd=11)
    helper = _install_fake_etabs(monkeypatch, [inst1], {101: lambda _pid: apps.pop(0)})

    pinned_before = session.pin(101)
    old_model.filename_errors.append(FakeComError(-2147023174))

    with pytest.raises(WrongModelError, match="not the pinned one") as info:
        session.app()
    assert info.value.pinned == pinned_before
    assert info.value.current is not None and info.value.current.model_path == r"C:\Jobs\TowerB.EDB"
    # Pin must NOT have switched, and wrong proxy must NOT have been cached
    assert session.pinned() == pinned_before
    assert session._cached_app is None
    assert len(helper.get_object_process_calls) == 2


def test_app_reconnect_failure_attempts_once_and_keeps_pin(monkeypatch):
    old_model = FakeSapModel(r"C:\Jobs\TowerA.EDB")
    attempts = [FakeOAPI(old_model), RuntimeError("ETABS exited")]
    inst1 = InstanceInfo(pid=101, window_title="ETABS - TowerA", hwnd=11)
    helper = _install_fake_etabs(monkeypatch, [inst1], {101: lambda _pid: attempts.pop(0)})

    pinned_before = session.pin(101)
    old_model.filename_errors.append(FakeComError(0x80010108))

    with pytest.raises(EtabsError, match="Cannot attach to ETABS PID 101"):
        session.app()
    assert len(helper.get_object_process_calls) == 2  # 1 initial pin + 1 reconnect attempt only
    assert session.pinned() == pinned_before
    assert session._cached_app is None


def test_resolve_model_path_unsaved_edb_and_dollar_et_mapping(tmp_path):
    # Unsaved models -> None
    for raw in ("", "   ", "(Untitled)", "(Untitled 1)"):
        assert session.resolve_model_path(FakeSapModel(raw)) is None

    # Regular .EDB normalized
    norm = session.resolve_model_path(FakeSapModel(r"C:/Jobs/sub/../Tower.EDB"))
    expected = os.path.normpath(r"C:/Jobs/sub/../Tower.EDB")
    assert norm == expected

    # *.$et mapped to existing sibling .EDB on disk (preserving actual on-disk casing)
    edb_file = tmp_path / "Building01.EDB"
    edb_file.write_bytes(b"fake-edb")
    et_path = str(tmp_path / "Building01.$et")
    resolved = session.resolve_model_path(FakeSapModel(et_path))
    assert resolved == os.path.normpath(str(edb_file))

    # Case-insensitive .$ET also maps to lowercase .edb on disk
    lower_edb = tmp_path / "LowerCase.edb"
    lower_edb.write_bytes(b"fake-edb")
    assert session.resolve_model_path(FakeSapModel(str(tmp_path / "LowerCase.$ET"))) == os.path.normpath(
        str(lower_edb)
    )

    # *.$et in a temp folder resolved via GetModelFilepath() + GetModelFilename(False)
    real_dir = tmp_path / "real_folder"
    real_dir.mkdir()
    real_edb = real_dir / "RealProject.EDB"
    real_edb.write_bytes(b"fake-edb")
    temp_et = str(tmp_path / "scratch_temp" / "TempCopy.$et")
    model_split = FakeSapModel(temp_et, filepath=str(real_dir), short_filename="RealProject")
    assert session.resolve_model_path(model_split) == os.path.normpath(str(real_edb))

    # *.$et with NO existing .EDB on disk -> returns normalized raw .$et path
    orphan_et = str(tmp_path / "Orphan.$et")
    assert session.resolve_model_path(FakeSapModel(orphan_et)) == os.path.normpath(orphan_et)


def test_current_target_uses_pinned_pid_and_resolved_path(tmp_path, monkeypatch):
    edb = tmp_path / "Frame.EDB"
    edb.write_bytes(b"fake")
    model = FakeSapModel(str(tmp_path / "Frame.$et"))
    inst = InstanceInfo(pid=303, window_title="ETABS - Frame", hwnd=33)
    _install_fake_etabs(monkeypatch, [inst], {303: FakeOAPI(model)})

    session.pin(303)
    target = session.current_target()
    assert target == Target(pid=303, model_path=os.path.normpath(str(edb)), session_id=session.SESSION_ID)


def test_save_state_and_pin_renewal_after_first_save(tmp_path, monkeypatch):
    model = FakeSapModel("(Untitled)")
    inst = InstanceInfo(pid=404, window_title="ETABS - (Untitled)", hwnd=44)
    _install_fake_etabs(monkeypatch, [inst], {404: FakeOAPI(model)})

    # Pin while unsaved -> model_path is None
    p = session.pin(404)
    assert p == Target(pid=404, model_path=None, session_id=session.SESSION_ID)
    assert session.save_state(model) is SaveState.NEVER_SAVED

    # MCP edit on unsaved model -> still NEVER_SAVED until saved to disk
    session.record_mcp_edit()
    assert session.save_state(model) is SaveState.NEVER_SAVED

    # Simulate first File.Save creating FirstSave.EDB while ETABS reports FirstSave.$et
    saved_edb = tmp_path / "FirstSave.EDB"
    saved_edb.write_bytes(b"saved")
    model.filename = str(tmp_path / "FirstSave.$et")

    session.record_saved()
    assert session.save_state(model) is SaveState.UNKNOWN
    renewed = session.pinned()
    assert renewed == Target(pid=404, model_path=os.path.normpath(str(saved_edb)), session_id=session.SESSION_ID)
    # 1A guards.require_target must now pass!
    guards.require_target(renewed, session.current_target(model))

    # Subsequent MCP edit -> UNSAVED_MCP_EDITS; Save As -> renews pin to new path & resets to UNKNOWN
    session.record_mcp_edit()
    assert session.save_state(model) is SaveState.UNSAVED_MCP_EDITS

    save_as_edb = tmp_path / "SecondSave.EDB"
    save_as_edb.write_bytes(b"saved-as")
    model.filename = str(save_as_edb)
    session.record_saved()
    assert session.save_state(model) is SaveState.UNKNOWN
    assert session.pinned().model_path == os.path.normpath(str(save_as_edb))


def _ctx(**kwargs) -> dict:
    """session.context() must run on the COM worker (review 1B, item 2)."""
    return asyncio.run(worker.run_com(session.context, **kwargs))


def test_list_instances_best_effort_enrichment_does_not_clobber_pin(tmp_path, monkeypatch):
    edb = tmp_path / "Live.EDB"
    edb.write_bytes(b"ok")
    m_ok = FakeSapModel(str(tmp_path / "Live.$et"), locked=True)
    inst_ok = InstanceInfo(pid=101, window_title="ETABS - Live", hwnd=11)
    inst_fail = InstanceInfo(pid=202, window_title="ETABS - Elevated", hwnd=22)

    _install_fake_etabs(
        monkeypatch,
        [inst_ok, inst_fail],
        {101: FakeOAPI(m_ok), 202: RuntimeError("Access denied")},
    )
    session.pin(101)
    pinned_before = session.pinned()

    listed = session.list_instances()
    assert listed == [
        InstanceInfo(pid=101, window_title="ETABS - Live", hwnd=11, model_file=os.path.normpath(str(edb)), locked=True),
        InstanceInfo(pid=202, window_title="ETABS - Elevated", hwnd=22, model_file=None, locked=None),
    ]
    assert session.pinned() == pinned_before


def test_context_zero_instances_unpinned(monkeypatch):
    _install_fake_etabs(monkeypatch, [], {})
    ctx = _ctx()
    assert ctx["worker_busy"] is False
    assert ctx["pinned"] is None
    assert ctx["pin_status"] == "unpinned"
    assert ctx["selection_required"] is False
    assert ctx["instances"] == []
    assert ctx["locked"] is None
    assert ctx["save_state"] is None
    assert ctx["result_units"] is None
    assert ctx["model_present_units"] is None


def test_context_single_instance_auto_pins_and_reports_custom_units(monkeypatch):
    # Custom units: tonf(6), cm(5), C(2) with GetPresentUnits() == 0 (NotApplicable)
    m1 = FakeSapModel(r"C:\Jobs\Tower.EDB", locked=True, units_2=(6, 5, 2), preset=0)
    inst1 = InstanceInfo(pid=101, window_title="ETABS - Tower", hwnd=11)
    _install_fake_etabs(monkeypatch, [inst1], {101: FakeOAPI(m1)})

    ctx = _ctx()
    assert ctx["worker_busy"] is False
    assert ctx["pin_status"] == "ok"
    assert ctx["pin_error"] is None
    assert ctx["selection_required"] is False
    assert ctx["pinned"] == {"pid": 101, "model_path": r"C:\Jobs\Tower.EDB", "session_id": session.SESSION_ID}
    assert ctx["model_path"] == r"C:\Jobs\Tower.EDB"
    assert ctx["locked"] is True
    assert ctx["save_state"] == "unknown"
    assert ctx["result_units"] is None
    assert ctx["model_present_units"] == {
        "force": "tonf",
        "length": "cm",
        "temperature": "C",
        "preset": None,
        "enums": {"force": 6, "length": 5, "temperature": 2, "preset": 0},
    }
    assert ctx["diagnostics"]["lock_free"] is True
    assert ctx["diagnostics"]["worker"] is None
    assert session.pinned() == Target(pid=101, model_path=r"C:\Jobs\Tower.EDB", session_id=session.SESSION_ID)


def test_context_two_instances_refuses_auto_pin_then_select_pid_pins(monkeypatch):
    m1 = FakeSapModel(r"C:\Jobs\A.EDB", locked=False, units_2=(4, 6, 2), preset=6)
    m2 = FakeSapModel(r"C:\Jobs\B.EDB", locked=True, units_2=(4, 6, 2), preset=6)
    inst1 = InstanceInfo(pid=101, window_title="ETABS - A", hwnd=11)
    inst2 = InstanceInfo(pid=202, window_title="ETABS - B", hwnd=22)
    _install_fake_etabs(monkeypatch, [inst1, inst2], {101: FakeOAPI(m1), 202: FakeOAPI(m2)})

    # First call: no auto-pin, lists both instances, does not raise
    ctx = _ctx()
    assert ctx["worker_busy"] is False
    assert ctx["pinned"] is None
    assert ctx["pin_status"] == "unpinned"
    assert ctx["selection_required"] is True
    assert [i["pid"] for i in ctx["instances"]] == [101, 202]
    assert session.pinned() is None

    # Explicit select_pid=202 pins PID 202
    ctx2 = _ctx(select_pid=202)
    assert ctx2["pin_status"] == "ok"
    assert ctx2["pinned"]["pid"] == 202
    assert ctx2["model_path"] == r"C:\Jobs\B.EDB"
    assert ctx2["locked"] is True
    assert session.pinned().pid == 202


def test_context_stale_closed_pin_and_live_model_mismatch_never_switch_silently(monkeypatch):
    m1 = FakeSapModel(r"C:\Jobs\A.EDB", units_2=(4, 6, 2), preset=6)
    m2 = FakeSapModel(r"C:\Jobs\B.EDB", units_2=(4, 6, 2), preset=6)
    inst1 = InstanceInfo(pid=101, window_title="ETABS - A", hwnd=11)
    inst2 = InstanceInfo(pid=202, window_title="ETABS - B", hwnd=22)

    _install_fake_etabs(monkeypatch, [inst1], {101: FakeOAPI(m1), 202: FakeOAPI(m2)})
    p1 = session.pin(101)

    # Case 1: Live open model inside pinned PID 101 changed from A.EDB to B.EDB
    m1.filename = r"C:\Jobs\B.EDB"
    ctx_mismatch = _ctx()
    assert ctx_mismatch["pin_status"] == "mismatch"
    assert ctx_mismatch["model_path"] == r"C:\Jobs\B.EDB"
    assert ctx_mismatch["pinned"] == p1.to_dict()
    assert session.pinned() == p1

    # Case 2: Pinned PID 101 closed while PID 202 is open -> disconnected, pin NOT switched
    _install_fake_etabs(monkeypatch, [inst2], {202: FakeOAPI(m2)})
    ctx_stale = _ctx()
    assert ctx_stale["pin_status"] == "disconnected"
    assert ctx_stale["selection_required"] is True
    assert "no longer running" in (ctx_stale["pin_error"] or "")
    assert "select_pid=202" in ctx_stale["pin_error"] and "clear_pin" not in ctx_stale["pin_error"]
    assert ctx_stale["pinned"] == p1.to_dict()
    assert [i["pid"] for i in ctx_stale["instances"]] == [202]
    assert session.pinned() == p1


def test_context_worker_busy_returns_immediately_without_touching_com(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    inst1 = InstanceInfo(pid=101, window_title="ETABS - Tower", hwnd=11)
    dlg = [{"hwnd": 5001, "title": "Save Changes?", "class_name": "#32770"}]
    helper = _install_fake_etabs(monkeypatch, [inst1], {101: FakeOAPI(FakeSapModel(r"C:\Jobs\Tower.EDB"))}, dialogs_by_pid={101: dlg})

    session.pin(101)
    com_calls_before = len(helper.get_object_process_calls)

    # Forbid ANY COM helper calls once worker is busy
    def forbid_com():
        raise AssertionError("session.context() must not touch COM while worker is busy")

    monkeypatch.setattr(session, "_helper", forbid_com)

    def hung_com() -> str:
        started.set()
        release.wait(timeout=3.0)
        return "done"

    async def main():
        with pytest.raises(ComTimeoutError):
            await worker.run_com_timed(hung_com, operation="run_analysis", timeout_s=0.05, operation_id="op-ctx-1")
        assert started.is_set()

        t0 = time.monotonic()
        ctx = session.context()
        assert time.monotonic() - t0 < 0.2
        assert ctx["worker_busy"] is True
        assert ctx["pin_status"] == "busy"
        assert ctx["pinned"]["pid"] == 101
        assert ctx["model_path"] == r"C:\Jobs\Tower.EDB"
        assert ctx["locked"] is None
        assert ctx["save_state"] is None
        assert ctx["result_units"] is None
        assert ctx["model_present_units"] is None
        assert ctx["diagnostics"]["lock_free"] is False
        assert ctx["diagnostics"]["worker"]["timed_out"] is True
        assert ctx["diagnostics"]["worker"]["operation"] == "run_analysis"
        assert ctx["diagnostics"]["dialogs"] == dlg
        assert len(helper.get_object_process_calls) == com_calls_before

        release.set()
        await asyncio.to_thread(_wait_worker_idle, 2.0)

    try:
        asyncio.run(main())
    finally:
        release.set()


def test_context_runs_cleanly_inside_worker_run_com(monkeypatch):
    """Real 1E get_context idle path: running session.context() on the STA worker thread."""
    m1 = FakeSapModel(r"C:\Jobs\Idle.EDB", locked=False, units_2=(4, 6, 2), preset=6)
    inst1 = InstanceInfo(pid=505, window_title="ETABS - Idle", hwnd=55)
    _install_fake_etabs(monkeypatch, [inst1], {505: FakeOAPI(m1)})

    ctx = asyncio.run(worker.run_com(session.context))
    assert ctx["worker_busy"] is False
    assert ctx["pin_status"] == "ok"
    assert ctx["pinned"]["pid"] == 505
    assert ctx["model_path"] == r"C:\Jobs\Idle.EDB"
    assert ctx["locked"] is False
    assert ctx["model_present_units"]["preset"] == "kN_m_C"
    assert worker.is_busy() is False


# ============================================================================
# 1E-a pin rules: reads never pin, writes auto-pin one window, pinned writes must match
# ============================================================================


def test_read_call_attaches_without_pinning_and_reports_model_file(monkeypatch):
    model = FakeSapModel(r"C:\Jobs\Tower.EDB")
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(model)})

    with session.tool_call(writes=False) as call:
        assert session.sap_model() is model
        result = session.annotate_result(call, {"rows": 3})
    assert session.pinned() is None
    assert result == {"rows": 3, "model_file": os.path.normpath(r"C:\Jobs\Tower.EDB")}
    # a result that already names its file, or is not a dict, is left alone
    assert session.annotate_result(call, {"model_file": "x"}) == {"model_file": "x"}
    assert session.annotate_result(call, [1, 2]) == [1, 2]


def test_read_call_that_never_touched_etabs_gets_no_model_file():
    with session.tool_call(writes=False) as call:
        result = session.annotate_result(call, {"ok": True})
    assert result == {"ok": True}


def test_write_call_auto_pins_the_only_window_and_reports_it(monkeypatch):
    model = FakeSapModel(r"C:\Jobs\Tower.EDB")
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(model)})

    with session.tool_call(writes=True) as call:
        assert session.sap_model() is model
        result = session.annotate_result(call, {"done": 1})
    target = Target(pid=101, model_path=os.path.normpath(r"C:\Jobs\Tower.EDB"), session_id=session.SESSION_ID)
    assert session.pinned() == target
    assert result == {"done": 1, "pinned_model": target.to_dict()}

    # next write on the same pin: no new auto-pin report
    with session.tool_call(writes=True) as call:
        session.sap_model()
        assert session.annotate_result(call, {"done": 2}) == {"done": 2}


def test_unpinned_call_with_two_windows_requires_selection_and_pins_nothing(monkeypatch):
    instances = [InstanceInfo(pid=101, window_title="A", hwnd=11), InstanceInfo(pid=202, window_title="B", hwnd=22)]
    _install_fake_etabs(
        monkeypatch, instances, {101: FakeOAPI(FakeSapModel(r"C:\A.EDB")), 202: FakeOAPI(FakeSapModel(r"C:\B.EDB"))}
    )
    for writes in (True, False):
        with session.tool_call(writes=writes):
            with pytest.raises(InstanceSelectionRequiredError):
                session.sap_model()
    assert session.pinned() is None


def test_pinned_write_rejects_other_model_but_read_reports_it(monkeypatch):
    model = FakeSapModel(r"C:\Jobs\TowerA.EDB")
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(model)})
    pinned_before = session.pin(101)
    model.filename = r"C:\Jobs\TowerB.EDB"  # the user opened another file in the same window

    with session.tool_call(writes=True):
        with pytest.raises(WrongModelError, match="not the pinned one"):
            session.sap_model()
    assert session.pinned() == pinned_before

    with session.tool_call(writes=False) as call:
        session.sap_model()
        result = session.annotate_result(call, {})
    assert result == {"model_file": os.path.normpath(r"C:\Jobs\TowerB.EDB")}
    assert session.pinned() == pinned_before


def test_tool_decorator_applies_pin_rules_on_the_worker(monkeypatch):
    import asyncio as _asyncio

    from etabs_mcp import app, com
    from etabs_mcp.app import _EtabsFastMCP, tool

    model = FakeSapModel(r"C:\Jobs\Tower.EDB")
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(model)})
    temp_mcp = _EtabsFastMCP("test-pin-rules")
    monkeypatch.setattr(app, "mcp", temp_mcp)
    monkeypatch.setattr(app, "_REGISTERED_AXES", {})
    monkeypatch.delenv("ETABS_MCP_READ_ONLY", raising=False)

    @tool()
    def pin_read() -> dict:
        com.sap_model()
        return {"n": 1}

    @tool(modifies_model=True)
    def pin_write() -> dict:
        com.sap_model()
        return {"n": 2}

    read_fn = temp_mcp._tool_manager.get_tool("pin_read").fn
    write_fn = temp_mcp._tool_manager.get_tool("pin_write").fn
    path = os.path.normpath(r"C:\Jobs\Tower.EDB")

    assert _asyncio.run(read_fn()) == {"n": 1, "model_file": path}
    assert session.pinned() is None
    assert _asyncio.run(write_fn()) == {
        "n": 2,
        "pinned_model": {"pid": 101, "model_path": path, "session_id": session.SESSION_ID},
    }
    assert session.pinned() is not None and session.pinned().pid == 101


def test_start_etabs_never_launches_another_when_several_are_open(monkeypatch):
    from etabs_mcp.tools import session as session_tools

    instances = [InstanceInfo(pid=101, window_title="A", hwnd=11), InstanceInfo(pid=202, window_title="B", hwnd=22)]
    helper = _install_fake_etabs(monkeypatch, instances, {}, started_app=FakeOAPI(FakeSapModel()))
    with pytest.raises(InstanceSelectionRequiredError):
        session_tools.start_etabs()
    assert helper.create_object_progid_calls == [] and helper.create_object_calls == []


class _FakeFile:
    def __init__(self, model: "_FakeStatusModel"):
        self._model = model

    def OpenFile(self, path: str) -> int:
        self._model.filename = path
        return 0


class _FakeStatusModel(FakeSapModel):
    def __init__(self, filename: str):
        super().__init__(filename)
        self.File = _FakeFile(self)

    def GetVersion(self) -> list:
        return ["22.7.0", 22.7, 0]


def test_open_model_moves_the_pin_to_the_opened_file(tmp_path, monkeypatch):
    from etabs_mcp.tools import session as session_tools

    model = _FakeStatusModel(r"C:\Jobs\Old.EDB")
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(model)})
    session.pin(101)
    new_file = tmp_path / "New.EDB"
    new_file.write_bytes(b"edb")

    with session.tool_call(writes=True):
        result = session_tools.open_model(str(new_file), discard_unsaved_changes=True)
    assert session.pinned().model_path == os.path.normpath(str(new_file))
    assert result["pinned_model"]["model_path"] == os.path.normpath(str(new_file))

    # the next write goes through: the open file matches the renewed pin
    with session.tool_call(writes=True):
        assert session.sap_model() is model


# ============================================================================
# 1E-d get_context: COM part on the worker with a short timeout, Win32 fallback
# ============================================================================


def test_context_refuses_to_call_com_off_the_worker_thread(monkeypatch):
    helper = _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="A", hwnd=11)], {})
    with pytest.raises(EtabsError, match="COM worker"):
        session.context()
    assert helper.get_object_process_calls == []
    # the Win32 part answers from any thread and never pins
    diag = session.context_diagnostics()
    assert diag["pin_status"] == "unchecked" and [i["pid"] for i in diag["instances"]] == [101]
    assert session.pinned() is None


def test_list_instances_never_attaches_to_windows_it_is_not_using(monkeypatch):
    instances = [InstanceInfo(pid=101, window_title="ETABS - A", hwnd=11), InstanceInfo(pid=202, window_title="ETABS - B", hwnd=22)]
    helper = _install_fake_etabs(
        monkeypatch, instances, {101: FakeOAPI(FakeSapModel(r"C:\A.EDB")), 202: FakeOAPI(FakeSapModel(r"C:\B.EDB"))}
    )
    listed = session.list_instances()
    assert [(i.pid, i.window_title, i.model_file) for i in listed] == [(101, "ETABS - A", None), (202, "ETABS - B", None)]
    assert helper.get_object_process_calls == []

    session.pin(202)
    calls = len(helper.get_object_process_calls)
    listed = session.list_instances()
    assert [i.model_file for i in listed] == [None, os.path.normpath(r"C:\B.EDB")]
    assert len(helper.get_object_process_calls) == calls  # reused the pinned proxy


def test_get_context_tool_idle_pins_the_only_window(monkeypatch):
    from etabs_mcp.tools import session as session_tools

    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(FakeSapModel(r"C:\Jobs\T.EDB"))})
    ctx = asyncio.run(session_tools.get_context())
    assert ctx["pin_status"] == "ok" and ctx["pinned"]["pid"] == 101
    assert ctx["diagnostics"]["worker"] is None and ctx["diagnostics"]["lock_free"] is True
    assert worker.is_busy() is False


def test_get_context_tool_falls_back_to_diagnostics_when_worker_is_stuck(monkeypatch):
    from etabs_mcp.tools import session as session_tools

    release = threading.Event()
    dlg = [{"hwnd": 5001, "title": "Analysis", "class_name": "#32770"}]
    _install_fake_etabs(
        monkeypatch,
        [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)],
        {101: FakeOAPI(FakeSapModel(r"C:\Jobs\T.EDB"))},
        dialogs_by_pid={101: dlg},
    )
    session.pin(101)

    async def main():
        with pytest.raises(ComTimeoutError):
            await worker.run_com_timed(lambda: release.wait(3.0), operation="run_analysis", timeout_s=0.05)
        t0 = time.monotonic()
        ctx = await session_tools.get_context(select_pid=101)
        assert time.monotonic() - t0 < 0.5  # WorkerBusyError at once, no queueing
        assert ctx["worker_busy"] is True and ctx["pin_status"] == "busy"
        assert "did not answer" in ctx["pin_error"] and "select_pid=101 was not applied" in ctx["pin_error"]
        assert ctx["diagnostics"]["worker"]["operation"] == "run_analysis"
        assert ctx["diagnostics"]["dialogs"] == dlg
        release.set()
        await asyncio.to_thread(_wait_worker_idle, 2.0)

    try:
        asyncio.run(main())
    finally:
        release.set()


def test_get_context_tool_times_out_when_etabs_hangs_inside_the_call(monkeypatch):
    from etabs_mcp.tools import session as session_tools

    release = threading.Event()

    class HangingModel(FakeSapModel):
        def GetModelIsLocked(self) -> bool:
            release.wait(3.0)  # ETABS stuck behind a dialog
            return False

    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(HangingModel(r"C:\Jobs\T.EDB"))})
    monkeypatch.setenv("ETABS_MCP_CONTEXT_TIMEOUT_S", "0.2")

    async def main():
        ctx = await session_tools.get_context()
        assert ctx["worker_busy"] is True
        assert "did not finish" in ctx["pin_error"]
        assert ctx["diagnostics"]["worker"]["operation"] == "get_context"
        release.set()
        await asyncio.to_thread(_wait_worker_idle, 2.0)

    try:
        asyncio.run(main())
    finally:
        release.set()


def test_dead_pinned_pid_with_two_other_windows_raises_selection_required(monkeypatch):
    old_model = FakeSapModel(r"C:\Jobs\1g_A.EDB")
    inst_dead = InstanceInfo(pid=101, window_title="ETABS - 1g_A", hwnd=11)
    inst_b = InstanceInfo(pid=202, window_title="ETABS - 1g_B", hwnd=22)
    inst_c = InstanceInfo(pid=303, window_title="ETABS - 1g_C", hwnd=33)
    _install_fake_etabs(monkeypatch, [inst_dead], {101: FakeOAPI(old_model)})
    pinned_before = session.pin(101)

    # Simulate PID 101 dying while 2 other ETABS windows remain open
    old_model.filename_errors.append(FakeComError(0x800706BA))
    helper = _install_fake_etabs(
        monkeypatch,
        [inst_b, inst_c],
        {202: FakeOAPI(FakeSapModel(r"C:\Jobs\1g_B.EDB")), 303: FakeOAPI(FakeSapModel(r"C:\Jobs\1g_C.EDB"))},
    )

    for writes in (False, True):
        with session.tool_call(writes=writes):
            with pytest.raises(InstanceSelectionRequiredError, match="no longer running") as info:
                session.sap_model()
        assert [i.pid for i in info.value.instances] == [202, 303]
        assert info.value.pinned == pinned_before
        assert "select_pid" in str(info.value)

    assert session.pinned() == pinned_before
    assert session._cached_app is None
    assert helper.get_object_process_calls == []


def test_dead_pinned_pid_with_one_other_window_raises_wrong_model_without_switching(monkeypatch):
    old_model = FakeSapModel(r"C:\Jobs\1g_A.EDB")
    inst_dead = InstanceInfo(pid=101, window_title="ETABS - 1g_A", hwnd=11)
    inst_b = InstanceInfo(pid=202, window_title="ETABS - 1g_B", hwnd=22)
    _install_fake_etabs(monkeypatch, [inst_dead], {101: FakeOAPI(old_model)})
    pinned_before = session.pin(101)

    old_model.filename_errors.append(FakeComError(0x80010108))
    helper = _install_fake_etabs(monkeypatch, [inst_b], {202: FakeOAPI(FakeSapModel(r"C:\Jobs\1g_B.EDB"))})

    with session.tool_call(writes=True):
        with pytest.raises(WrongModelError, match="PID 101.*no longer running") as info:
            session.sap_model()
    assert not isinstance(info.value, InstanceSelectionRequiredError)
    assert info.value.pinned == pinned_before
    assert "select_pid=202" in str(info.value)
    assert session.pinned() == pinned_before
    assert helper.get_object_process_calls == []


def test_dead_pinned_pid_with_no_windows_raises_clear_etabs_error(monkeypatch):
    old_model = FakeSapModel(r"C:\Jobs\1g_A.EDB")
    inst_dead = InstanceInfo(pid=101, window_title="ETABS - 1g_A", hwnd=11)
    _install_fake_etabs(monkeypatch, [inst_dead], {101: FakeOAPI(old_model)})
    pinned_before = session.pin(101)

    old_model.filename_errors.append(FakeComError(0x800706BA))
    helper = _install_fake_etabs(monkeypatch, [], {})

    with session.tool_call(writes=False):
        with pytest.raises(EtabsError, match="no longer running and no ETABS window is open") as info:
            session.sap_model()
    assert not isinstance(info.value, WrongModelError)
    assert session.pinned() == pinned_before
    assert helper.get_object_process_calls == []


# ============================================================================
# ETABS started with no model (GetModelFilename -> None, live 2026-12-07)
# ============================================================================


class _NoModelSap(FakeSapModel):
    """No model at all: filename None; lock and units may not answer."""

    def __init__(self, *, lock_value: Any = None, units_fail: bool = True):
        super().__init__("", units_2=None if units_fail else (4, 6, 2), preset=6)
        self.lock_value = lock_value
        self.units_fail = units_fail

    def GetModelFilename(self, include_path: bool = True):
        return None

    def GetModelIsLocked(self):
        return self.lock_value

    def GetPresentUnits(self):
        if self.units_fail:
            raise RuntimeError("no model")
        return 6


def test_context_no_model_reports_model_open_false_not_an_error(monkeypatch):
    m = _NoModelSap(lock_value=None, units_fail=True)
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(m)})
    ctx = _ctx()
    assert ctx["pin_status"] == "ok"
    assert ctx["model_open"] is False
    assert ctx["model_path"] is None and ctx["save_state"] == "never_saved"
    assert ctx["locked"] is None
    assert ctx["model_present_units"] is None and "units_read_error" in ctx


def test_context_no_model_lock_and_units_fail_independently(monkeypatch):
    m = _NoModelSap(lock_value=False, units_fail=True)
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(m)})
    ctx = _ctx()
    assert ctx["locked"] is False and ctx["model_present_units"] is None
    session.clear_pin()
    m2 = _NoModelSap(lock_value=None, units_fail=False)
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=102, window_title="ETABS", hwnd=12)], {102: FakeOAPI(m2)})
    ctx2 = _ctx()
    assert ctx2["locked"] is None and ctx2["model_present_units"]["enums"]["preset"] == 6


def test_context_untitled_model_is_open_but_never_saved(monkeypatch):
    m = FakeSapModel("", locked=False, units_2=(4, 6, 2), preset=6)  # grid created, not saved yet
    _install_fake_etabs(monkeypatch, [InstanceInfo(pid=101, window_title="ETABS", hwnd=11)], {101: FakeOAPI(m)})
    ctx = _ctx()
    assert ctx["model_open"] is True
    assert ctx["model_path"] is None and ctx["save_state"] == "never_saved"
    assert ctx["locked"] is False

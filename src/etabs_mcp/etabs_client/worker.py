"""COM worker: one STA thread + COM/GUI lock + watchdog (plan v3, section 2.8).
Work item 1B, owner: Gemini (Antigravity).

Moves the proven single-thread STA executor, `etabs_lock`, and `run_com` from
com.py unchanged in behaviour; com.py re-exports them in work item 1E.
`run_com_timed` adds a non-cancelling watchdog (`asyncio.wait_for(asyncio.shield(...))`)
plus lightweight lock-free busy tracking so `diagnostics.py` can inspect worker
state while a COM call is hung without ever waiting on `etabs_lock`.
"""

from __future__ import annotations

import asyncio
import ctypes
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from .errors import ComTimeoutError, EtabsError, WorkerBusyError

if os.name == "nt":
    import ctypes.wintypes as wintypes
else:  # pragma: no cover - non-Windows fallback
    wintypes = None  # type: ignore[assignment]

DEFAULT_LOCK_TIMEOUT_S = 30.0
DEFAULT_COM_TIMEOUT_S = 600.0  # override with env ETABS_MCP_COM_TIMEOUT_S

_LOCK_MUTEX_NAME = "Local\\EtabsMcpComGuiLock"
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF


def _init_com() -> None:
    try:
        import comtypes

        comtypes.CoInitialize()
    except ImportError:  # non-Windows: only the unit tests run here
        pass


# COM objects are apartment-bound, so every call goes through this one thread.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="etabs-com", initializer=_init_com)

# Reentrant in-process lock + best-effort Windows named mutex serialize COM & GUI calls
# both across threads in this process and across separate MCP/script processes.
_inproc_lock = threading.RLock()
_lock_state = threading.local()
_worker_call_state = threading.local()


@dataclass
class _CallState:
    token: int
    operation: str
    operation_id: str | None
    started_at: str
    started_mono: float
    timed_out: bool = False
    running: bool = False
    finished: bool = False
    # Set when the wait timed out before the call started: the call must never run.
    cancelled: bool = False


# Lightweight lock for busy/watchdog metadata only. NEVER hold while acquiring
# etabs_lock, running COM, or doing Win32 calls.
_state_lock = threading.Lock()
_inflight: list[_CallState] = []
_next_token = 0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fn_name(fn: Callable[..., Any]) -> str:
    target = getattr(fn, "func", fn) if hasattr(fn, "func") and not hasattr(fn, "__name__") else fn
    name = getattr(target, "__qualname__", None) or getattr(target, "__name__", None)
    return str(name) if name else type(fn).__name__


def _lock_timeout_s(override: float | None = None) -> float:
    if override is not None:
        return max(0.05, float(override))
    raw = os.environ.get("ETABS_MCP_LOCK_TIMEOUT_S", "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return DEFAULT_LOCK_TIMEOUT_S


def _com_timeout_s(override: float | None = None) -> float:
    if override is not None:
        try:
            val = float(override)
        except (TypeError, ValueError) as exc:
            raise EtabsError(f"Invalid COM timeout: {override!r} (expected a positive number).") from exc
        if not math.isfinite(val) or val <= 0:
            raise EtabsError(f"Invalid COM timeout: {override!r} (must be positive and finite).")
        return val
    raw = os.environ.get("ETABS_MCP_COM_TIMEOUT_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_COM_TIMEOUT_S


def _os_mutex_disabled() -> bool:
    return os.environ.get("ETABS_MCP_DISABLE_OS_MUTEX", "").strip().lower() in ("1", "true", "yes")


def _configure_kernel32() -> Any:
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _acquire_os_mutex(timeout_s: float) -> int | None:
    """Acquire a Windows named mutex to prevent cross-process COM/GUI collisions."""
    if os.name != "nt" or _os_mutex_disabled():
        return None
    kernel32 = _configure_kernel32()
    handle = kernel32.CreateMutexW(None, False, _LOCK_MUTEX_NAME)
    if not handle:
        return None
    wait_ms = max(1, int(timeout_s * 1000))
    res = int(kernel32.WaitForSingleObject(handle, wait_ms))
    if res in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
        return int(handle)
    kernel32.CloseHandle(handle)
    if res == _WAIT_TIMEOUT:
        raise EtabsError(
            f"Timed out after {timeout_s:.1f}s waiting for ETABS COM/GUI lock "
            "(another ETABS MCP call or dialog operation is in progress)."
        )
    return None


def _release_os_mutex(handle: int | None) -> None:
    if not handle or os.name != "nt":
        return
    try:
        kernel32 = _configure_kernel32()
        try:
            kernel32.ReleaseMutex(wintypes.HANDLE(handle))
        finally:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
    except Exception:
        pass


def _os_mutex_is_free() -> bool:
    """Non-blocking try-acquire (timeout 0) of the Windows named mutex. Never raises."""
    if os.name != "nt" or _os_mutex_disabled():
        return True
    try:
        kernel32 = _configure_kernel32()
        handle = kernel32.CreateMutexW(None, False, _LOCK_MUTEX_NAME)
        if not handle:
            return True
        acquired = False
        try:
            res = int(kernel32.WaitForSingleObject(handle, 0))
            if res in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                acquired = True
                return True
            return res != _WAIT_TIMEOUT
        finally:
            if acquired:
                try:
                    kernel32.ReleaseMutex(wintypes.HANDLE(handle))
                finally:
                    kernel32.CloseHandle(wintypes.HANDLE(handle))
            else:
                kernel32.CloseHandle(wintypes.HANDLE(handle))
    except Exception:
        return True


@contextmanager
def etabs_lock(timeout_s: float | None = None) -> Iterator[None]:
    """Reentrant in-process lock + Windows named mutex (moved from com.py as is)."""
    timeout = _lock_timeout_s(timeout_s)
    deadline = time.monotonic() + timeout
    if not _inproc_lock.acquire(timeout=timeout):
        raise EtabsError(
            f"Timed out after {timeout:.1f}s waiting for ETABS COM/GUI lock "
            "(another ETABS operation is already running)."
        )
    depth = getattr(_lock_state, "depth", 0)
    os_handle: int | None = None
    try:
        _lock_state.depth = depth + 1
        if depth == 0:
            remaining = max(0.05, deadline - time.monotonic())
            os_handle = _acquire_os_mutex(remaining)
        yield
    finally:
        _lock_state.depth = depth
        try:
            if depth == 0 and os_handle is not None:
                _release_os_mutex(os_handle)
        finally:
            _inproc_lock.release()


def _find_timed_out_call() -> _CallState | None:
    """Return the active timed-out call if any. Caller must hold _state_lock."""
    for call in _inflight:
        if call.timed_out:
            return call
    return None


def _current_busy_call() -> _CallState | None:
    """Return the call to report in busy_info(). Caller must hold _state_lock."""
    for call in _inflight:
        if call.timed_out:
            return call
    for call in _inflight:
        if call.running:
            return call
    return _inflight[0] if _inflight else None


def _worker_busy_error(call: _CallState) -> WorkerBusyError:
    elapsed = max(0.0, time.monotonic() - call.started_mono)
    op_ref = f"{call.operation} ({call.operation_id})" if call.operation_id else call.operation
    return WorkerBusyError(
        f"COM worker is still busy with earlier timed-out operation '{op_ref}' "
        f"(running for {elapsed:.1f}s). Wait for it to finish or check ETABS with "
        "get_context / capture_etabs_view for an open dialog."
    )


def _begin_call(
    operation: str,
    operation_id: str | None = None,
    *,
    reject_if_timed_out: bool = False,
) -> _CallState:
    global _next_token
    with _state_lock:
        if reject_if_timed_out:
            hung = _find_timed_out_call()
            if hung is not None:
                raise _worker_busy_error(hung)
        _next_token += 1
        state = _CallState(
            token=_next_token,
            operation=operation,
            operation_id=operation_id,
            started_at=_utc_now_iso(),
            started_mono=time.monotonic(),
        )
        _inflight.append(state)
        return state


def _finish_call(state: _CallState) -> None:
    with _state_lock:
        state.finished = True
        for idx, entry in enumerate(_inflight):
            if entry.token == state.token:
                _inflight.pop(idx)
                break


def _timeout_or_cancel(state: _CallState) -> bool:
    """On a watchdog timeout: True if the call never started (now cancelled and
    dropped from the busy list, so it will never run); False if it is running
    (marked timed_out; it keeps running and the worker stays busy).

    Atomic with the start check in _run_locked_tracked (both hold _state_lock).
    """
    with _state_lock:
        if state.finished:
            return False
        if not state.running:
            state.cancelled = True
            state.finished = True
            for idx, entry in enumerate(_inflight):
                if entry.token == state.token:
                    _inflight.pop(idx)
                    break
            return True
        state.timed_out = True
        return False


def _not_started_error(state: _CallState, timeout_s: float) -> WorkerBusyError:
    with _state_lock:
        blocker = _current_busy_call()
    if blocker is not None:
        b_ref = f"{blocker.operation} ({blocker.operation_id})" if blocker.operation_id else blocker.operation
        why = f"the COM worker was still busy with '{b_ref}'"
    else:
        why = "the COM worker was busy with earlier calls"
    op_ref = f"{state.operation} ({state.operation_id})" if state.operation_id else state.operation
    return WorkerBusyError(
        f"'{op_ref}' was not started within {timeout_s:g}s because {why}. "
        "It was cancelled before it reached ETABS, so nothing was changed. "
        "Try again once get_context shows the worker is free."
    )


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    """Retrieve and discard late exceptions from timed-out/abandoned futures."""
    if fut.cancelled():
        return
    try:
        fut.exception()
    except BaseException:
        pass


def _attach_exception_consumer(fut: asyncio.Future[Any]) -> None:
    if fut.done():
        _consume_future_exception(fut)
    else:
        fut.add_done_callback(_consume_future_exception)


def _in_worker_call() -> bool:
    """True when called synchronously from inside a worker-dispatched COM call."""
    return bool(getattr(_worker_call_state, "active", False))


def _unwrap_result(outcome: tuple[bool, Any]) -> Any:
    ok, payload = outcome
    if not ok:
        raise payload
    return payload


def _run_locked_tracked(
    state: _CallState,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[bool, Any]:
    with _state_lock:
        if state.cancelled:
            # The watchdog gave up before this call started; never run it.
            return (False, asyncio.CancelledError())
        state.running = True
    prev_active = getattr(_worker_call_state, "active", False)
    _worker_call_state.active = True
    try:
        with etabs_lock():
            return (True, fn(*args, **kwargs))
    except BaseException as exc:
        return (False, exc)
    finally:
        _worker_call_state.active = prev_active
        _finish_call(state)


async def run_com(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run fn on the COM thread under etabs_lock, no timeout (current com.run_com behaviour)."""
    loop = asyncio.get_running_loop()
    state = _begin_call(_fn_name(fn), None, reject_if_timed_out=False)
    try:
        future = loop.run_in_executor(_executor, _run_locked_tracked, state, fn, args, kwargs)
    except BaseException:
        _finish_call(state)
        raise
    try:
        outcome = await asyncio.shield(future)
    except asyncio.CancelledError:
        _attach_exception_consumer(future)
        raise
    return _unwrap_result(outcome)


async def run_com_timed(
    fn: Callable[..., Any],
    args: tuple = (),
    kwargs: dict | None = None,
    *,
    operation: str,
    timeout_s: float | None = None,
    operation_id: str | None = None,
) -> Any:
    """Like run_com, with a watchdog.

    - worker still busy with an earlier timed-out call -> WorkerBusyError (do not queue behind it)
    - not finished within timeout_s -> ComTimeoutError(operation, timeout_s, operation_id);
      the call keeps running and is_busy() stays True until it ends
    - timeout_s counts from submission, so it includes time queued behind other calls.
      If it runs out before this call has started, the call is cancelled and never
      runs -> WorkerBusyError (nothing reached ETABS), not ComTimeoutError
    """
    call_args = tuple(args)
    call_kwargs = dict(kwargs) if kwargs is not None else {}
    effective_timeout = _com_timeout_s(timeout_s)
    loop = asyncio.get_running_loop()
    state = _begin_call(operation, operation_id, reject_if_timed_out=True)
    try:
        future = loop.run_in_executor(_executor, _run_locked_tracked, state, fn, call_args, call_kwargs)
    except BaseException:
        _finish_call(state)
        raise
    try:
        outcome = await asyncio.wait_for(asyncio.shield(future), timeout=effective_timeout)
    except (TimeoutError, asyncio.TimeoutError):
        if _timeout_or_cancel(state):
            future.cancel()  # best effort; the cancelled flag is what stops it running
            _attach_exception_consumer(future)
            raise _not_started_error(state, effective_timeout) from None
        _attach_exception_consumer(future)
        raise ComTimeoutError(operation, effective_timeout, operation_id) from None
    except asyncio.CancelledError:
        _attach_exception_consumer(future)
        raise
    return _unwrap_result(outcome)


def is_busy() -> bool:
    """True while a call is running on the COM thread (including after a timeout)."""
    with _state_lock:
        return bool(_inflight)


def busy_info() -> dict | None:
    """{"operation", "operation_id", "started_at", "elapsed_s", "timed_out"} or None. Safe from any thread."""
    with _state_lock:
        call = _current_busy_call()
        if call is None:
            return None
        return {
            "operation": call.operation,
            "operation_id": call.operation_id,
            "started_at": call.started_at,
            "elapsed_s": max(0.0, time.monotonic() - call.started_mono),
            "timed_out": call.timed_out,
        }


def lock_is_free() -> bool:
    """Try-lock with timeout 0 and release at once; for diagnostics only. Never blocks."""
    if getattr(_lock_state, "depth", 0) > 0:
        return False
    if not _inproc_lock.acquire(blocking=False):
        return False
    try:
        if getattr(_lock_state, "depth", 0) > 0:
            return False
        return _os_mutex_is_free()
    finally:
        _inproc_lock.release()

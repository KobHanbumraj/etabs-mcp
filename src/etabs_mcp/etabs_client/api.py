"""OAPI return-value contract (plan v3, section 2.2). Work item 1A, owner: Claude.

Two kinds of OAPI methods:
- methods returning `[out..., ret]` (or a bare ret): use `check()` / `call()`;
- methods returning a value directly (bool, str, enum): use the typed getters
  below. Never pass those through `check()`: a True / enum value would be read
  as a failing return code.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Callable

from .errors import ApiCallError, InvalidApiValueError

# COM refused the call before taking it (safe to retry): RPC_E_CALL_REJECTED, RPC_E_SERVERCALL_RETRYLATER
RETRYABLE_HRESULTS: tuple[int, ...] = (0x80010001, 0x8001010A)
RETRY_DELAYS_S: tuple[float, ...] = (0.5, 1.0, 2.0)

_sleep = time.sleep  # tests replace this


def check(result: Any, action: str) -> list:
    """Return the [out] values; raise ApiCallError(action, ret) when ret != 0.

    Same behaviour as the current `com.check` (a bare int is the return code).
    """
    if isinstance(result, (list, tuple)):
        *outputs, code = result
    else:
        outputs, code = [], result
    if code != 0:
        raise ApiCallError(action, code)
    return outputs


def _hresult(exc: BaseException) -> int | None:
    """HRESULT of a comtypes COMError as an unsigned 32-bit int, else None.

    comtypes is not imported here (importing the client must not load it): a
    COMError is recognised by its `hresult` attribute, or by being an instance
    of comtypes.COMError when comtypes is already loaded.
    """
    code = getattr(exc, "hresult", None)
    if not isinstance(code, int) or isinstance(code, bool):
        com_error = getattr(sys.modules.get("comtypes"), "COMError", None)
        if not (isinstance(com_error, type) and isinstance(exc, com_error)):
            return None
        code = exc.args[0] if exc.args else None
        if not isinstance(code, int) or isinstance(code, bool):
            return None
    return code & 0xFFFFFFFF


def call(method: Callable[..., Any], *args: Any, action: str, **kwargs: Any) -> list:
    """Call an OAPI method, retrying only on RETRYABLE_HRESULTS (delays RETRY_DELAYS_S), then `check()`.

    COM rejected the call before running it, so a retry cannot apply a change
    twice. Any other exception, and the last rejection once the delays run
    out, propagates unchanged. A non-zero return code is never retried.
    """
    for delay in (*RETRY_DELAYS_S, None):
        try:
            result = method(*args, **kwargs)
        except Exception as exc:
            if delay is None or _hresult(exc) not in RETRYABLE_HRESULTS:
                raise
            _sleep(delay)
            continue
        return check(result, action)
    raise AssertionError("unreachable")  # pragma: no cover


def _as_bool(value: Any, method: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise InvalidApiValueError(method, value, "a bool (True/False or 0/1)")


def get_model_is_locked(model: Any) -> bool:
    """SapModel.GetModelIsLocked() -> bool. Anything not bool/0/1 -> InvalidApiValueError."""
    return _as_bool(model.GetModelIsLocked(), "GetModelIsLocked")


def get_model_filename(model: Any, include_path: bool = True) -> str:
    """SapModel.GetModelFilename(include_path) -> raw str (may be '', '(Untitled)' or end in '.$et').

    Raw value only: resolving `.$et` and unsaved models is session.resolve_model_path().
    """
    value = model.GetModelFilename(include_path)
    if not isinstance(value, str):
        raise InvalidApiValueError("GetModelFilename", value, "a str")
    return value


def get_open_model_filename(model: Any, include_path: bool = True) -> str:
    """Like get_model_filename(), but None reads as '' (no model open).

    A freshly started ETABS 22.7.0 with no model (not even a blank one) returns None
    from GetModelFilename (live, 2026-12-07). Callers treat '' like an untitled model.
    """
    value = model.GetModelFilename(include_path)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidApiValueError("GetModelFilename", value, "a str or None (no model open)")
    return value


def get_results_available(model: Any) -> bool:
    """SapModel.GetResultsAvailable() -> bool. False means 'no results', not an error."""
    return _as_bool(model.GetResultsAvailable(), "GetResultsAvailable")


def get_present_units_preset(model: Any) -> int:
    """SapModel.GetPresentUnits() -> eUnits 0..16. 0 = custom/mixed units: not an error."""
    value = model.GetPresentUnits()
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 16:
        raise InvalidApiValueError("GetPresentUnits", value, "an eUnits value 0..16 (0 = custom units)")
    return int(value)

"""Tool-call metrics from Pilot 1 (plan v3, section 2.8). Work item 1C.

One JSONL line per tool call at <state_dir>/metrics/<yyyymm>.jsonl. Response size
stands in for tokens (the server cannot see the LLM's token count). Never store
paths, member names, error messages or model data: only the error class name.
Disabled with ETABS_MCP_METRICS=0. Recording must never make a tool fail.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
import os
import re
import threading
from typing import Any

from .. import __version__
from . import oplog
from .errors import ComTimeoutError, EtabsError
from .results import WaitStatus

METRICS_ENV = "ETABS_MCP_METRICS"
_DISABLED_VALUES = frozenset({"0", "false", "no"})
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOTTED_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_DRIVE_OR_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:[\\/]")
_NON_ERROR_EXTENSIONS = frozenset(
    {"edb", "e2k", "ebk", "txt", "log", "json", "jsonl", "csv", "pdf", "png", "py"}
)
_MONTH_RE = re.compile(r"^([0-9]{4})-?([0-9]{2})$")
_WRITE_LOCK = threading.Lock()


def enabled() -> bool:
    """False when ETABS_MCP_METRICS is 0/false/no; True otherwise."""
    raw = os.environ.get(METRICS_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in _DISABLED_VALUES


def wait_status_for_error(exc: BaseException | None) -> WaitStatus:
    """Return TIMEOUT only for ComTimeoutError; COMPLETED for None, WorkerBusyError, and all other errors."""
    if isinstance(exc, ComTimeoutError):
        return WaitStatus.TIMEOUT
    return WaitStatus.COMPLETED


def error_type_name(exc: BaseException | None) -> str | None:
    """Return only the exception class name (never messages or paths), or None."""
    if exc is None:
        return None
    return sanitize_error_type(type(exc).__name__)


def sanitize_error_type(error_type: Any) -> str | None:
    """Sanitize error_type to a single Python identifier class name or None.

    Never stores paths, member names, error messages, or arbitrary text.
    """
    if error_type is None:
        return None
    if isinstance(error_type, BaseException):
        name = type(error_type).__name__
        return name if _IDENT_RE.fullmatch(name) else "UnknownError"
    if isinstance(error_type, type) and issubclass(error_type, BaseException):
        name = error_type.__name__
        return name if _IDENT_RE.fullmatch(name) else "UnknownError"
    if not isinstance(error_type, str):
        return "UnknownError"

    text = error_type.strip()
    if not text:
        return None
    if _DRIVE_OR_SCHEME_RE.match(text):
        return "UnknownError"

    head = re.split(r"[:\s]", text, maxsplit=1)[0]
    if not head:
        return "UnknownError"
    if _IDENT_RE.fullmatch(head):
        return head
    if _DOTTED_IDENT_RE.fullmatch(head):
        tail = head.rsplit(".", 1)[-1]
        if tail.lower() in _NON_ERROR_EXTENSIONS:
            return "UnknownError"
        return tail
    return "UnknownError"


def _coerce_nonneg_float(value: Any) -> float:
    if isinstance(value, bool):
        raise TypeError("duration_s must be a float, not bool")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        return 0.0
    return num


def _coerce_nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be an int, not bool")
    num = int(value)
    return num if num >= 0 else 0


def record(
    tool: str,
    *,
    duration_s: float,
    wait_status: WaitStatus,
    error_type: str | None,
    response_bytes: int,
    response_chars: int,
    operation_id: str | None = None,
) -> None:
    """Append one line (plus timestamp and server version). Swallow and ignore any I/O error."""
    try:
        if not enabled():
            return
        if not isinstance(tool, str):
            return
        tool_name = tool.strip()
        if not tool_name:
            return

        now = datetime.now().astimezone()
        yyyymm = now.strftime("%Y%m")
        ws = WaitStatus(wait_status).value
        err = sanitize_error_type(error_type)
        dur = _coerce_nonneg_float(duration_s)
        resp_bytes = _coerce_nonneg_int(response_bytes, "response_bytes")
        resp_chars = _coerce_nonneg_int(response_chars, "response_chars")
        if operation_id is None:
            op_id: str | None = None
        else:
            op_str = str(operation_id).strip()
            op_id = op_str or None

        entry = {
            "timestamp": now.isoformat(timespec="seconds"),
            "server_version": __version__,
            "tool": tool_name,
            "duration_s": dur,
            "wait_status": ws,
            "error_type": err,
            "response_bytes": resp_bytes,
            "response_chars": resp_chars,
            "operation_id": op_id,
        }
        line = json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n"
        metrics_dir = oplog.state_dir() / "metrics"
        log_path = metrics_dir / f"{yyyymm}.jsonl"

        with _WRITE_LOCK:
            metrics_dir.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
    except Exception:
        return


def _normalize_month(month: str | None) -> str:
    if month is None:
        return datetime.now().astimezone().strftime("%Y%m")
    if not isinstance(month, str) or "\n" in month or "\r" in month:
        raise EtabsError(f"Invalid metrics month {month!r}: expected 'YYYYMM' or 'YYYY-MM'.")
    text = month.strip()
    match = _MONTH_RE.fullmatch(text)
    if match is None:
        raise EtabsError(f"Invalid metrics month {month!r}: expected 'YYYYMM' or 'YYYY-MM'.")
    year_str, mon_str = match.group(1), match.group(2)
    mon_num = int(mon_str)
    if mon_num < 1 or mon_num > 12:
        raise EtabsError(f"Invalid metrics month {month!r}: month must be between 01 and 12.")
    return f"{year_str}{mon_str}"


def _percentile(sorted_values: list[float], pct: float) -> float:
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    pos = (pct / 100.0) * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac)


def _parse_nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        return None
    return num


def _parse_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def summary(month: str | None = None) -> dict[str, Any]:
    """Per tool: calls, error rate, p50/p95 duration, mean/max response size (for `etabs-mcp run metrics-summary`)."""
    yyyymm = _normalize_month(month)
    empty: dict[str, Any] = {
        "month": yyyymm,
        "total_calls": 0,
        "total_errors": 0,
        "total_timeouts": 0,
        "tools": {},
    }

    log_path = oplog.state_dir() / "metrics" / f"{yyyymm}.jsonl"
    try:
        with _WRITE_LOCK:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
    except (FileNotFoundError, NotADirectoryError):
        return empty
    except OSError as exc:
        raise EtabsError(f"Could not read metrics file {log_path.name}: {exc}") from exc

    buckets: dict[str, dict[str, Any]] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue

        tool = row.get("tool")
        if not isinstance(tool, str):
            continue
        tool_name = tool.strip()
        if not tool_name:
            continue

        dur = _parse_nonneg_float(row.get("duration_s"))
        resp_bytes = _parse_nonneg_int(row.get("response_bytes"))
        resp_chars = _parse_nonneg_int(row.get("response_chars"))
        if dur is None or resp_bytes is None or resp_chars is None:
            continue

        wait_status = row.get("wait_status")
        is_timeout = wait_status == WaitStatus.TIMEOUT.value
        raw_err = row.get("error_type")
        err_type = sanitize_error_type(raw_err)
        is_error = (err_type is not None) or is_timeout

        bucket = buckets.get(tool_name)
        if bucket is None:
            bucket = {
                "calls": 0,
                "errors": 0,
                "timeouts": 0,
                "error_types": {},
                "durations": [],
                "response_bytes": [],
                "response_chars": [],
            }
            buckets[tool_name] = bucket

        bucket["calls"] += 1
        if is_error:
            bucket["errors"] += 1
        if is_timeout:
            bucket["timeouts"] += 1
        if err_type is not None:
            bucket["error_types"][err_type] = bucket["error_types"].get(err_type, 0) + 1
        bucket["durations"].append(dur)
        bucket["response_bytes"].append(resp_bytes)
        bucket["response_chars"].append(resp_chars)

    if not buckets:
        return empty

    total_calls = 0
    total_errors = 0
    total_timeouts = 0
    tools_out: dict[str, dict[str, Any]] = {}

    for tool_name in sorted(buckets):
        b = buckets[tool_name]
        calls = b["calls"]
        errors = b["errors"]
        timeouts = b["timeouts"]
        durations = sorted(b["durations"])
        bytes_vals = b["response_bytes"]
        chars_vals = b["response_chars"]

        total_calls += calls
        total_errors += errors
        total_timeouts += timeouts

        tools_out[tool_name] = {
            "calls": calls,
            "errors": errors,
            "error_rate": errors / calls,
            "timeouts": timeouts,
            "error_types": dict(sorted(b["error_types"].items())),
            "duration_s": {
                "p50": _percentile(durations, 50.0),
                "p95": _percentile(durations, 95.0),
                "max": float(durations[-1]),
            },
            "response_bytes": {
                "mean": sum(bytes_vals) / calls,
                "max": max(bytes_vals),
            },
            "response_chars": {
                "mean": sum(chars_vals) / calls,
                "max": max(chars_vals),
            },
        }

    return {
        "month": yyyymm,
        "total_calls": total_calls,
        "total_errors": total_errors,
        "total_timeouts": total_timeouts,
        "tools": tools_out,
    }

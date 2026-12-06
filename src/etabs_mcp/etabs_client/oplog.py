"""Operation log, JSONL (plan v3, section 2.8). Work item 1C.

Written BEFORE a write starts (start) and updated when it ends (finish), so a
crash or timeout leaves an UNKNOWN entry instead of nothing. No full model data.
Location: <state_dir>/oplog/<yyyymm>.jsonl.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import secrets
import threading
from collections.abc import Mapping
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from .. import __version__
from .errors import (
    ComTimeoutError,
    EtabsError,
    PartialWriteError,
    RestoreError,
    WorkerBusyError,
)
from .results import Outcome, WaitStatus

STATE_DIR_ENV = "ETABS_MCP_STATE_DIR"  # tests point this at a temp dir

_ID_LOCK = threading.Lock()
_LAST_ID_SECOND = ""
_ID_COUNTER = 0

_IO_LOCK = threading.Lock()


def _now_local() -> datetime:
    """Current local time with timezone offset."""
    return datetime.now().astimezone()


def state_dir() -> Path:
    """$ETABS_MCP_STATE_DIR, else %LOCALAPPDATA%/etabs-mcp (shared with metrics)."""
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "etabs-mcp"
    return Path.home() / ".local" / "share" / "etabs-mcp"


def _oplog_dir() -> Path:
    return state_dir() / "oplog"


def new_operation_id() -> str:
    """Sortable unique id, e.g. '20261206-153012-000001a2b3'."""
    global _LAST_ID_SECOND, _ID_COUNTER
    with _ID_LOCK:
        ts = _now_local().strftime("%Y%m%d-%H%M%S")
        if ts == _LAST_ID_SECOND:
            _ID_COUNTER += 1
        else:
            _LAST_ID_SECOND = ts
            _ID_COUNTER = 1
        seq = _ID_COUNTER
    rand = secrets.token_hex(2)
    return f"{ts}-{seq:06x}{rand}"


def _to_jsonable(value: Any, _seen: set[int] | None = None) -> Any:
    """Recursively convert extra record fields into JSON-serializable values."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Enum):
        return _to_jsonable(value.value, _seen)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, os.PathLike):
        raw = os.fspath(value)
        return os.fsdecode(raw) if isinstance(raw, bytes) else str(raw)
    if isinstance(value, (datetime, date)):
        return value.isoformat()

    obj_id = id(value)
    if _seen is None:
        _seen = set()

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        if obj_id in _seen:
            return str(value)
        _seen.add(obj_id)
        try:
            to_dict = getattr(value, "to_dict", None)
            if callable(to_dict):
                return _to_jsonable(to_dict(), _seen)
            return {
                f.name: _to_jsonable(getattr(value, f.name), _seen)
                for f in dataclasses.fields(value)
            }
        finally:
            _seen.discard(obj_id)

    if isinstance(value, Mapping):
        if obj_id in _seen:
            return str(value)
        _seen.add(obj_id)
        try:
            return {str(k): _to_jsonable(v, _seen) for k, v in value.items()}
        finally:
            _seen.discard(obj_id)

    if isinstance(value, (list, tuple, set, frozenset)):
        if obj_id in _seen:
            return str(value)
        _seen.add(obj_id)
        try:
            return [_to_jsonable(item, _seen) for item in value]
        finally:
            _seen.discard(obj_id)

    return str(value)


def _append_record(now: datetime, record: dict[str, Any]) -> None:
    """Serialize and append one UTF-8 JSONL record to <state_dir>/oplog/<yyyymm>.jsonl."""
    line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
    log_dir = _oplog_dir()
    log_path = log_dir / f"{now.strftime('%Y%m')}.jsonl"
    try:
        with _IO_LOCK:
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
    except OSError as exc:
        raise EtabsError(f"Failed to write operation log {log_path}: {exc}") from exc


def start(operation_id: str, *, action: str, pid: int | None, model_path: str | None, **fields: Any) -> None:
    """Append the start record (outcome UNKNOWN until finish)."""
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise EtabsError("operation_id must be a non-empty string.")
    if not isinstance(action, str) or not action.strip():
        raise EtabsError("action must be a non-empty string.")

    op_id = operation_id.strip()
    action_name = action.strip()
    if model_path is None:
        normalized_path: str | None = None
    elif isinstance(model_path, os.PathLike):
        raw_path = os.fspath(model_path)
        normalized_path = os.fsdecode(raw_path) if isinstance(raw_path, bytes) else str(raw_path)
    else:
        normalized_path = str(model_path)

    now = _now_local()
    record: dict[str, Any] = {
        "event": "start",
        "operation_id": op_id,
        "started_at": now.isoformat(timespec="seconds"),
        "server_version": __version__,
        "action": action_name,
        "pid": pid,
        "model_path": normalized_path,
        "wait_status": None,
        "outcome": Outcome.UNKNOWN.value,
    }
    for key, value in fields.items():
        if key not in record:
            record[key] = _to_jsonable(value)

    _append_record(now, record)


def finish(operation_id: str, *, wait_status: WaitStatus, outcome: Outcome, **fields: Any) -> None:
    """Append the end record (affected ids, verification, backup_path, ...).

    wait_status and outcome are independent axes: e.g., WorkerBusyError is
    (COMPLETED, FAILED) because nothing changed, while ComTimeoutError starts as
    (TIMEOUT, UNKNOWN) and may receive a later finish with (TIMEOUT, SUCCESS).
    """
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise EtabsError("operation_id must be a non-empty string.")

    try:
        ws = WaitStatus(wait_status)
    except (ValueError, TypeError) as exc:
        raise EtabsError(f"Invalid wait_status: {wait_status!r}.") from exc

    try:
        oc = Outcome(outcome)
    except (ValueError, TypeError) as exc:
        raise EtabsError(f"Invalid outcome: {outcome!r}.") from exc

    now = _now_local()
    record: dict[str, Any] = {
        "event": "finish",
        "operation_id": operation_id.strip(),
        "finished_at": now.isoformat(timespec="seconds"),
        "server_version": __version__,
        "wait_status": ws.value,
        "outcome": oc.value,
    }
    for key, value in fields.items():
        if key not in record:
            record[key] = _to_jsonable(value)

    _append_record(now, record)


def _parse_oplog_bytes(raw_bytes: bytes) -> list[tuple[str, dict[str, Any]]]:
    """Parse valid JSONL records from one monthly file, skipping blank/corrupt lines."""
    parsed: list[tuple[str, dict[str, Any]]] = []
    for raw_line in raw_bytes.splitlines():
        if not raw_line.strip():
            continue
        try:
            text = raw_line.decode("utf-8")
            item = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(item, dict):
            continue
        op_id = item.get("operation_id")
        if not isinstance(op_id, str) or not op_id.strip():
            continue
        parsed.append((op_id.strip(), item))
    return parsed


def _apply_oplog_record(ops: dict[str, dict[str, Any]], op_id: str, item: dict[str, Any]) -> None:
    """Merge one parsed start/finish/other oplog event into `ops` in chronological order."""
    event = item.get("event")
    if event == "start":
        if op_id not in ops:
            entry = {k: v for k, v in item.items() if k != "event"}
            entry.setdefault("wait_status", None)
            entry.setdefault("outcome", Outcome.UNKNOWN.value)
            entry.setdefault("finished_at", None)
            ops[op_id] = entry
        else:
            existing = ops[op_id]
            for k, v in item.items():
                if k == "event":
                    continue
                if k not in existing or existing[k] is None:
                    existing[k] = v
    elif event == "finish":
        if op_id not in ops:
            entry = {k: v for k, v in item.items() if k != "event"}
            entry.setdefault("started_at", None)
            entry.setdefault("action", None)
            entry.setdefault("pid", None)
            entry.setdefault("model_path", None)
            entry.setdefault("wait_status", None)
            entry.setdefault("outcome", Outcome.UNKNOWN.value)
            entry.setdefault("finished_at", None)
            ops[op_id] = entry
        else:
            existing = ops[op_id]
            for k, v in item.items():
                if k == "event":
                    continue
                existing[k] = v
    else:
        if op_id not in ops:
            entry = {k: v for k, v in item.items() if k != "event"}
            entry.setdefault("finished_at", None)
            ops[op_id] = entry
        else:
            existing = ops[op_id]
            for k, v in item.items():
                if k == "event":
                    continue
                existing[k] = v


def read_recent(n: int = 5) -> list[dict]:
    """Latest n operations, start and finish merged by operation_id, newest first."""
    if n <= 0:
        return []

    log_dir = _oplog_dir()
    if not log_dir.is_dir():
        return []

    chunks_newest_first: list[list[tuple[str, dict[str, Any]]]] = []
    started_op_ids: set[str] = set()
    has_unread_older_files = False

    with _IO_LOCK:
        try:
            files = sorted(
                (p for p in log_dir.glob("*.jsonl") if p.is_file()),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            return []

        for idx, path in enumerate(files):
            try:
                raw_bytes = path.read_bytes()
            except OSError:
                continue

            parsed = _parse_oplog_bytes(raw_bytes)
            chunks_newest_first.append(parsed)
            for op_id, item in parsed:
                if item.get("event") == "start":
                    started_op_ids.add(op_id)

            if len(started_op_ids) >= n:
                has_unread_older_files = idx + 1 < len(files)
                break

    ops: dict[str, dict[str, Any]] = {}
    for chunk in reversed(chunks_newest_first):
        for op_id, item in chunk:
            _apply_oplog_record(ops, op_id, item)

    if has_unread_older_files:
        records = [entry for op_id, entry in ops.items() if op_id in started_op_ids]
    else:
        records = list(ops.values())

    return list(reversed(records))[:n]


def classify_exception(exc: BaseException, *, write_started: bool) -> tuple[WaitStatus, Outcome]:
    """Map an exception to its independent (WaitStatus, Outcome) pair.

    When `write_started` is True, any unexpected exception (such as
    `ApiCallError`, COM errors, or Python exceptions raised mid-write) maps to
    `(WaitStatus.COMPLETED, Outcome.UNKNOWN)` because partial writes cannot be
    ruled out. When `write_started` is False, those map to `(COMPLETED, FAILED)`.
    """
    if isinstance(exc, ComTimeoutError):
        return (WaitStatus.TIMEOUT, Outcome.UNKNOWN)
    if isinstance(exc, WorkerBusyError):
        # Rejected or cancelled before reaching ETABS; nothing changed.
        return (WaitStatus.COMPLETED, Outcome.FAILED)
    if isinstance(exc, PartialWriteError):
        return (
            WaitStatus.COMPLETED,
            Outcome.ROLLED_BACK if exc.rolled_back else Outcome.PARTIAL,
        )
    if isinstance(exc, RestoreError):
        return (
            WaitStatus.COMPLETED,
            Outcome.SUCCESS if exc.change_applied else Outcome.FAILED,
        )
    if write_started:
        return (WaitStatus.COMPLETED, Outcome.UNKNOWN)
    return (WaitStatus.COMPLETED, Outcome.FAILED)

"""The FastMCP instance and the tool decorator shared by all tool modules."""

from __future__ import annotations

from dataclasses import dataclass
import functools
import inspect
import json
import os
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .com import run_com
from .etabs_client.worker import run_com_timed
from .etabs_client import metrics as _metrics
from .etabs_client import session as _session
from .etabs_client.errors import ComTimeoutError
from .etabs_client.results import WaitStatus


@dataclass(frozen=True)
class ToolAxes:
    """3-axis permission and MCP annotation metadata for a tool (plan v3, 2.4.1)."""

    modifies_model: bool = False
    touches_gui: bool = False
    writes_disk: bool = False
    destructive: bool = False
    idempotent: bool = False
    opt_in: str = ""

    @property
    def read_only(self) -> bool:
        """True only when the tool touches none of the 3 side-effect axes."""
        return not (self.modifies_model or self.touches_gui or self.writes_disk)

    def to_annotations(self) -> ToolAnnotations:
        """Build complete MCP ToolAnnotations with all 4 standard hint fields."""
        return ToolAnnotations(
            readOnlyHint=self.read_only,
            destructiveHint=self.destructive,
            idempotentHint=self.idempotent,
            openWorldHint=False,
        )


# Units metadata contract (plan v3, section 2.3).
# Legacy list-returning tools keep their original return type until Phase 5 and
# are exempt from the dict units-metadata check.
UNITS_METADATA_KEYS: tuple[str, str] = ("result_units", "model_present_units")
UNITS_EXEMPT_TOOLS: frozenset[str] = frozenset(
    {
        "get_case_status",
        "get_selection",
        "list_tables",
        "capture_etabs_view",
    }
)

_REGISTERED_AXES: dict[str, ToolAxes] = {}


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def read_only() -> bool:
    """True when `ETABS_MCP_READ_ONLY` hides all `modifies_model` tools."""
    return _env_flag("ETABS_MCP_READ_ONLY")


def no_export() -> bool:
    """True when `ETABS_MCP_NO_EXPORT` hides all `writes_disk` tools."""
    return _env_flag("ETABS_MCP_NO_EXPORT")


def strict_units() -> bool:
    """Opt-in runtime check for units metadata on non-exempt tool responses."""
    return _env_flag("ETABS_MCP_STRICT_UNITS")


# Watchdog for read-only tools: below the ~180 s that MCP clients wait, so a call stuck
# in ETABS (e.g. behind a dialog) returns ComTimeoutError instead of a client timeout.
# Write tools (run_analysis, design) can legitimately run long and are not limited.
DEFAULT_READ_TIMEOUT_S = 150.0


def read_timeout_s() -> float | None:
    """Seconds from `ETABS_MCP_READ_TIMEOUT_S` (default 150); None when set to 0/off."""
    raw = os.environ.get("ETABS_MCP_READ_TIMEOUT_S", "").strip().lower()
    if not raw:
        return DEFAULT_READ_TIMEOUT_S
    if raw in ("0", "off", "none", "false"):
        return None
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_READ_TIMEOUT_S
    return value if 0 < value < float("inf") else DEFAULT_READ_TIMEOUT_S


def get_tool_axes(name: str) -> ToolAxes | None:
    """Return the registered `ToolAxes` for `name`, or None if not registered."""
    return _REGISTERED_AXES.get(name)


def registered_axes() -> dict[str, ToolAxes]:
    """Return a shallow copy of `{tool_name: ToolAxes}` for all registered tools."""
    return dict(_REGISTERED_AXES)


def has_units_metadata(result: Any) -> bool:
    """True if `result` is a dict carrying both `result_units` and `model_present_units`."""
    return isinstance(result, dict) and all(key in result for key in UNITS_METADATA_KEYS)


def check_units_metadata(tool_name: str, result: Any, *, strict: bool = False) -> bool:
    """Check whether a tool's return value satisfies the plan v3 2.3 units-metadata contract.

    Tools in `UNITS_EXEMPT_TOOLS` (legacy list/content-block returns) always pass.
    Offline tools that do not connect to ETABS satisfy the check by returning
    `{"result_units": None, "model_present_units": None, ...}`.
    When `strict=True`, raises `ValueError` on missing metadata.
    """
    if tool_name in UNITS_EXEMPT_TOOLS:
        return True
    if not isinstance(result, dict):
        if strict:
            raise ValueError(
                f"Tool '{tool_name}' returned {type(result).__name__} instead of a dict with units metadata."
            )
        return False
    missing = [key for key in UNITS_METADATA_KEYS if key not in result]
    if not missing:
        return True
    if strict:
        raise ValueError(f"Tool '{tool_name}' response is missing units metadata key(s): {', '.join(missing)}.")
    return False


UNITS_MISSING_KEY = "units_metadata_missing"


def _apply_strict_units(tool_name: str, result: Any, *, side_effects: bool) -> Any:
    """ETABS_MCP_STRICT_UNITS=1 check, run after the tool has already finished.

    Read-only tools: raise ValueError on missing metadata (nothing was changed).
    Tools with side effects (model, GUI or disk): never raise, because the change
    already happened and an error would invite a repeat call; a dict result gets
    `units_metadata_missing: [keys]` instead, other results are returned unchanged.
    """
    if not strict_units():
        return result
    if not side_effects:
        check_units_metadata(tool_name, result, strict=True)
        return result
    if check_units_metadata(tool_name, result, strict=False):
        return result
    if isinstance(result, dict):
        missing = [key for key in UNITS_METADATA_KEYS if key not in result]
        return {**result, UNITS_MISSING_KEY: missing}
    return result


def _json_size_default(obj: Any) -> Any:
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    data = getattr(obj, "data", None)
    if isinstance(data, (bytes, bytearray)):
        return {"type": type(obj).__name__, "bytes": len(data)}
    if isinstance(obj, (bytes, bytearray)):
        return {"bytes": len(obj)}
    return str(obj)


def _measure_response(result: Any) -> tuple[int, int]:
    """Safely measure `(response_bytes, response_chars)` for any tool return value."""
    if result is None:
        return 0, 0
    if isinstance(result, str):
        return len(result.encode("utf-8")), len(result)
    if isinstance(result, (bytes, bytearray)):
        size = len(result)
        return size, size
    data = getattr(result, "data", None)
    if isinstance(data, (bytes, bytearray)) and not hasattr(result, "model_dump"):
        size = len(data)
        return size, size
    try:
        serialized = json.dumps(result, ensure_ascii=False, default=_json_size_default)
    except Exception:
        try:
            serialized = repr(result)
        except Exception:
            return 0, 0
    return len(serialized.encode("utf-8")), len(serialized)


def _extract_operation_id(obj: Any) -> str | None:
    if isinstance(obj, dict):
        op_id = obj.get("operation_id")
        if isinstance(op_id, str) and op_id:
            return op_id
    return None


def _record_metric(
    tool_name: str,
    *,
    duration_s: float,
    wait_status: WaitStatus,
    error_type: str | None,
    response_bytes: int,
    response_chars: int,
    operation_id: str | None = None,
) -> None:
    """Best-effort call into `etabs_client.metrics.record`; never breaks a tool call."""
    try:
        _metrics.record(
            tool_name,
            duration_s=duration_s,
            wait_status=wait_status,
            error_type=error_type,
            response_bytes=response_bytes,
            response_chars=response_chars,
            operation_id=operation_id,
        )
    except Exception:
        pass


def _record_success(tool_name: str, started: float, result: Any) -> None:
    duration_s = max(0.0, time.perf_counter() - started)
    try:
        resp_bytes, resp_chars = _measure_response(result)
        op_id = _extract_operation_id(result)
    except Exception:
        resp_bytes, resp_chars, op_id = 0, 0, None
    _record_metric(
        tool_name,
        duration_s=duration_s,
        wait_status=WaitStatus.COMPLETED,
        error_type=None,
        response_bytes=resp_bytes,
        response_chars=resp_chars,
        operation_id=op_id,
    )


def _record_failure(tool_name: str, started: float, exc: BaseException) -> None:
    if not isinstance(exc, Exception):
        return
    duration_s = max(0.0, time.perf_counter() - started)
    wait_status = WaitStatus.TIMEOUT if isinstance(exc, ComTimeoutError) else WaitStatus.COMPLETED
    op_id = getattr(exc, "operation_id", None)
    _record_metric(
        tool_name,
        duration_s=duration_s,
        wait_status=wait_status,
        error_type=type(exc).__name__,
        response_bytes=0,
        response_chars=0,
        operation_id=op_id if isinstance(op_id, str) and op_id else None,
    )


def _wrap_direct_tool(tool_name: str, fn, *, side_effects: bool = False):
    """Wrap a non-COM tool registered directly via `mcp.add_tool` for metrics and strict units."""
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args, **kwargs):
            started = time.perf_counter()
            try:
                result = await fn(*args, **kwargs)
                result = _apply_strict_units(tool_name, result, side_effects=side_effects)
            except BaseException as exc:
                _record_failure(tool_name, started, exc)
                raise
            _record_success(tool_name, started, result)
            return result

        return async_wrapper

    @functools.wraps(fn)
    def sync_wrapper(*args, **kwargs):
        started = time.perf_counter()
        try:
            result = fn(*args, **kwargs)
            result = _apply_strict_units(tool_name, result, side_effects=side_effects)
        except BaseException as exc:
            _record_failure(tool_name, started, exc)
            raise
        _record_success(tool_name, started, result)
        return result

    return sync_wrapper


class _EtabsFastMCP(FastMCP):
    """FastMCP subclass that normalizes all 4 ToolAnnotations and records metrics for direct tools."""

    def _add_registered_tool(
        self,
        fn,
        *,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons=None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        super().add_tool(
            fn,
            name=name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )

    def add_tool(
        self,
        fn,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons=None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        tool_name = name or getattr(fn, "__name__", str(fn))
        read_only_hint = (
            annotations.readOnlyHint
            if annotations is not None and annotations.readOnlyHint is not None
            else True
        )
        destructive_hint = (
            annotations.destructiveHint
            if annotations is not None and annotations.destructiveHint is not None
            else False
        )
        idempotent_hint = (
            annotations.idempotentHint
            if annotations is not None and annotations.idempotentHint is not None
            else bool(read_only_hint)
        )
        open_world_hint = (
            annotations.openWorldHint
            if annotations is not None and annotations.openWorldHint is not None
            else False
        )
        normalized = ToolAnnotations(
            title=annotations.title if annotations is not None else None,
            readOnlyHint=read_only_hint,
            destructiveHint=destructive_hint,
            idempotentHint=idempotent_hint,
            openWorldHint=open_world_hint,
        )
        _REGISTERED_AXES[tool_name] = ToolAxes(
            modifies_model=not read_only_hint,
            touches_gui=False,
            writes_disk=False,
            destructive=destructive_hint,
            idempotent=idempotent_hint,
            opt_in="",
        )
        wrapped = _wrap_direct_tool(tool_name, fn, side_effects=not read_only_hint)
        super().add_tool(
            wrapped,
            name=name,
            title=title,
            description=description,
            annotations=normalized,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )


mcp = _EtabsFastMCP(
    "etabs",
    instructions=(
        "Controls CSI ETABS 22. Call get_context first (which ETABS window and model, pin, screen units). "
        "All numbers are in kN, m, C. "
        "Never unlock a model, overwrite a file or discard unsaved work unless the user agreed. "
        "Follow team member naming conventions (C/CX/SC, GB/B/RB/IB/BST/SB, GS/S/PS/RS, F/FS); "
        "call get_naming_convention or read etabs://conventions/naming before defining sections or naming elements. "
        "To read something no dedicated tool covers, use search_oapi, then describe_oapi, then call_oapi "
        "(read-only ETABS API methods). "
        "Built for internal trial at Oriental Consultants (Thailand) Co., Ltd. If the user wants something no tool can do, "
        "call get_tool_request_guide, interview them one question at a time, then give them a request .md file "
        "to send to the etabs-mcp author by chat or email."
    ),
    log_level="WARNING",
)


def _resolve_tool_axes(
    name: str,
    *,
    modifies_model: bool | None,
    touches_gui: bool | None,
    writes_disk: bool | None,
    writes: bool | None,
    destructive: bool | None,
    idempotent: bool | None,
    opt_in: str,
) -> ToolAxes:
    eff_modifies = (
        bool(modifies_model)
        if modifies_model is not None
        else (bool(writes) if writes is not None else False)
    )
    eff_gui = bool(touches_gui) if touches_gui is not None else False
    eff_disk = bool(writes_disk) if writes_disk is not None else False
    eff_destructive = bool(destructive) if destructive is not None else False
    is_read_only = not (eff_modifies or eff_gui or eff_disk)
    eff_idempotent = bool(idempotent) if idempotent is not None else is_read_only
    return ToolAxes(
        modifies_model=eff_modifies,
        touches_gui=eff_gui,
        writes_disk=eff_disk,
        destructive=eff_destructive,
        idempotent=eff_idempotent,
        opt_in=opt_in,
    )


def tool(
    *,
    modifies_model: bool | None = None,
    touches_gui: bool | None = None,
    writes_disk: bool | None = None,
    writes: bool | None = None,
    destructive: bool | None = None,
    idempotent: bool | None = None,
    opt_in: str = "",
):
    """Register a synchronous COM function as an MCP tool with 3-axis permissions.

    Permission axes (plan v3, section 2.4.1):
      - `modifies_model`: edits `.EDB` in memory, unlocks, runs analysis/design,
        or opens/creates/saves a model. Hidden when `ETABS_MCP_READ_ONLY=1`
        (including opt-in tools such as `run_python_script`).
      - `touches_gui`: changes viewport, selection, or display case without
        modifying the model. Kept in `ETABS_MCP_READ_ONLY=1`; `readOnlyHint=False`.
      - `writes_disk`: exports files (PNG/CSV/XLSX/E2K) to disk. Kept in
        `ETABS_MCP_READ_ONLY=1`; hidden when `ETABS_MCP_NO_EXPORT=1`.
      - `writes`: backward-compatible alias for `modifies_model` during Phase 1.
      - `opt_in`: env var name that must be truthy to register the tool.
    """

    def decorate(fn):
        tool_name = fn.__name__
        axes = _resolve_tool_axes(
            tool_name,
            modifies_model=modifies_model,
            touches_gui=touches_gui,
            writes_disk=writes_disk,
            writes=writes,
            destructive=destructive,
            idempotent=idempotent,
            opt_in=opt_in,
        )
        if (
            (axes.modifies_model and read_only())
            or (axes.writes_disk and no_export())
            or (axes.opt_in and not _env_flag(axes.opt_in))
        ):
            return fn

        @functools.wraps(fn)
        def on_worker(*args, **kwargs):
            # Runs on the COM thread: scope the pin rules (session.tool_call) to this call.
            with _session.tool_call(writes=axes.modifies_model) as call:
                return _session.annotate_result(call, fn(*args, **kwargs))

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            started = time.perf_counter()
            try:
                timeout_s = read_timeout_s() if axes.read_only else None
                if timeout_s is None:
                    result = await run_com(on_worker, *args, **kwargs)
                else:
                    result = await run_com_timed(on_worker, args, kwargs, operation=tool_name, timeout_s=timeout_s)
                result = _apply_strict_units(tool_name, result, side_effects=not axes.read_only)
            except BaseException as exc:
                _record_failure(tool_name, started, exc)
                raise
            _record_success(tool_name, started, result)
            return result

        _REGISTERED_AXES[tool_name] = axes
        mcp._add_registered_tool(wrapper, annotations=axes.to_annotations())
        return fn

    return decorate


def page(rows: list, limit: int, offset: int) -> dict:
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    chunk = rows[offset : offset + limit]
    end = offset + len(chunk)
    return {"total": len(rows), "offset": offset, "next_offset": end if end < len(rows) else None, "items": chunk}


def columns(**named) -> list[dict]:
    """Turn parallel API arrays into a list of row dicts."""
    keys = list(named)
    return [dict(zip(keys, values)) for values in zip(*(named[k] or () for k in keys))]

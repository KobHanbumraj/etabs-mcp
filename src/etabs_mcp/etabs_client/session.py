"""Attach, pin and identify the target ETABS model (plan v3, sections 2.5, 2.7).
Work item 1B, owner: Gemini (Antigravity).

[binding] cOAPI has no PID/HWND method and cHelper.GetObject(PROG_ID) returns the
first instance in the ROT, so always attach with cHelper.GetObjectProcess(PROG_ID, pid).
Pin rules (1E-a, user decision 2026-12-06): reads never pin; a write with nothing
pinned pins the only etabs.exe (several -> InstanceSelectionRequiredError); a pinned
write must match the pin. Never switch the pin silently. Functions that call COM must
run on the worker thread.
"""

from __future__ import annotations

import ntpath
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, NoReturn

from . import api, diagnostics, guards, oplog, units, worker
from .errors import EtabsError, InstanceSelectionRequiredError, WrongModelError
from .results import InstanceInfo, SaveState, Target, UnitsSnapshot

PROG_ID = "CSI.ETABS.API.ETABSObject"
SESSION_ID: str = uuid.uuid4().hex  # one per server process

# COM HRESULTs indicating a dead/disconnected RPC proxy (unsigned 32-bit).
RPC_S_SERVER_UNAVAILABLE = 0x800706BA
RPC_E_DISCONNECTED = 0x80010108
DISCONNECTED_HRESULTS: tuple[int, ...] = (RPC_S_SERVER_UNAVAILABLE, RPC_E_DISCONNECTED)

# Session state: pin, cached cOAPI proxy for the attached PID, and MCP edit counter.
_pinned: Target | None = None
_cached_app: Any | None = None
_cached_pid: int | None = None
_unsaved_mcp_edits: int = 0
# File.ExportFile(.e2k) makes GetModelFilename report the exported file although the open
# model is still the .EDB (ETABS 22.7.0, live test 2026-12-06). Normalized exported path ->
# .EDB path, so the pin still matches and an in-place save goes to the .EDB.
_export_renames: dict[str, str] = {}

# The tool call running now on the COM worker thread (set by app.tool via tool_call()).
_call_state = threading.local()


@dataclass
class ToolCall:
    """What one tool call did to the session; read by annotate_result()."""

    writes: bool
    oapi: Any = None  # the cOAPI this call used (None: the call never touched ETABS)
    auto_pinned: Target | None = None  # set when this write call pinned the only ETABS window
    target_checked: bool = False  # require_target already passed for this write call


@contextmanager
def tool_call(*, writes: bool) -> Iterator[ToolCall]:
    """Scope one tool call on the worker thread. `writes` = the tool modifies the model.

    Pin rules (user decision 2026-12-06, 1E-a):
    - read call: attach without pinning (the pin is never changed); annotate_result adds `model_file`.
    - write call, nothing pinned: one ETABS window -> pin it and report `pinned_model`;
      several -> InstanceSelectionRequiredError; none -> EtabsError.
    - write call, pinned: the open model must match the pin (guards.require_target) -> else WrongModelError.
    The pin is taken when the write tool first asks for the model (sap_model), so tools
    that never reach ETABS (start_etabs, offline checks) are not affected.
    """
    previous = getattr(_call_state, "call", None)
    call = ToolCall(writes=writes)
    _call_state.call = call
    try:
        yield call
    finally:
        _call_state.call = previous


def _current_call() -> ToolCall | None:
    return getattr(_call_state, "call", None)


def annotate_result(call: ToolCall, result: Any) -> Any:
    """Add `pinned_model` (write call that auto-pinned) or `model_file` (read call) to a dict result."""
    if not isinstance(result, dict):
        return result
    if call.writes:
        if call.auto_pinned is not None and "pinned_model" not in result:
            return {**result, "pinned_model": call.auto_pinned.to_dict()}
        return result
    if call.oapi is None or "model_file" in result:
        return result
    try:
        model_file = resolve_model_path(call.oapi.SapModel)
    except Exception:  # best effort: never fail a read that already succeeded
        return result
    return {**result, "model_file": model_file}


# ---------------------------------------------------------------- COM & path helpers


def _helper() -> Any:
    """Create the ETABS cHelper COM interface (lazy comtypes import)."""
    try:
        import comtypes.client
    except ImportError as exc:
        raise EtabsError("comtypes is unavailable; etabs-mcp only works on Windows.") from exc
    try:
        helper = comtypes.client.CreateObject("ETABSv1.Helper")
        import comtypes.gen.ETABSv1 as etabs_api

        return helper.QueryInterface(etabs_api.cHelper)
    except Exception as exc:
        raise EtabsError(
            f"Cannot load the ETABS API ({exc}). Check that ETABS 22 is installed; "
            "if it is, run RegisterETABS.exe from its folder as administrator."
        ) from exc


def _extract_hresult(exc: BaseException) -> int | None:
    """Return an unsigned 32-bit HRESULT from a COM/OSError exception, or None."""
    code = getattr(exc, "hresult", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code & 0xFFFFFFFF
    if exc.args:
        first = exc.args[0]
        if isinstance(first, int) and not isinstance(first, bool):
            return first & 0xFFFFFFFF
    return None


def _is_disconnected_error(exc: BaseException) -> bool:
    code = _extract_hresult(exc)
    return code in DISCONNECTED_HRESULTS


def _env_pid() -> int | None:
    raw = os.environ.get("ETABS_MCP_PID")
    if raw is None or not raw.strip():
        return None
    try:
        pid = int(raw.strip())
    except ValueError as exc:
        raise EtabsError(f"Invalid ETABS_MCP_PID value {raw!r}: expected a positive integer PID.") from exc
    if pid <= 0:
        raise EtabsError(f"Invalid ETABS_MCP_PID value {raw!r}: expected a positive integer PID.")
    return pid


def _resolve_target_pid(pid: int | None) -> int:
    if pid is not None:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise EtabsError(f"Invalid ETABS PID {pid!r}: expected a positive integer.")
        return pid
    env_pid = _env_pid()
    if env_pid is not None:
        return env_pid
    instances = diagnostics.enumerate_etabs_processes()
    if not instances:
        raise EtabsError(
            "No running ETABS instance found. Open ETABS (or call start_etabs). "
            "ETABS and the MCP client must run at the same privilege level "
            "(both normal or both as administrator)."
        )
    if len(instances) > 1:
        raise InstanceSelectionRequiredError(instances)
    return instances[0].pid


def _attach_pid(target_pid: int) -> Any:
    helper = _helper()
    try:
        oapi = helper.GetObjectProcess(PROG_ID, target_pid)
        if oapi is None:
            raise EtabsError(
                f"Cannot attach to ETABS PID {target_pid} (GetObjectProcess returned None). "
                "Check that this ETABS window is still open and that ETABS and the MCP client/terminal "
                "run at the same privilege level (both normal or both as administrator) in the same desktop session."
            )
        model = oapi.SapModel  # a null pointer / broken proxy fails here
        if model is None:
            raise EtabsError(f"ETABS PID {target_pid} returned a null SapModel.")
    except EtabsError:
        raise
    except Exception as exc:
        raise EtabsError(
            f"Cannot attach to ETABS PID {target_pid} ({exc}). "
            "Check that this ETABS window is still open and that ETABS and the MCP client "
            "run at the same privilege level (both normal or both as administrator)."
        ) from exc
    return oapi


def _health_check(oapi: Any) -> None:
    model = oapi.SapModel
    if model is None:
        raise EtabsError("Cached ETABS connection has a null SapModel.")
    api.get_open_model_filename(model, True)


def _norm_display_path(path: str) -> str:
    if os.name == "nt":
        return ntpath.normpath(path)
    return os.path.normpath(path)


def _join_path(folder: str, name: str) -> str:
    if os.name == "nt":
        return ntpath.join(folder, name)
    return os.path.join(folder, name)


def _split_path(path: str) -> tuple[str, str]:
    if os.name == "nt":
        return ntpath.dirname(path), ntpath.basename(path)
    return os.path.dirname(path), os.path.basename(path)


def _existing_path_with_disk_case(candidate: str) -> str | None:
    if not os.path.isfile(candidate):
        return None
    norm = _norm_display_path(candidate)
    parent, name = _split_path(norm)
    if parent and name and os.path.isdir(parent):
        try:
            entries = os.listdir(parent)
        except OSError:
            return norm
        if name in entries:
            return norm
        lower = name.lower()
        for entry in entries:
            if entry.lower() == lower:
                return _norm_display_path(_join_path(parent, entry))
    return norm


def _edb_candidates_for_name(folder: str, name: str) -> list[str]:
    _, base = _split_path(name)
    if not base or base.startswith("("):
        return []
    low = base.lower()
    if low.endswith(".edb"):
        return [_join_path(folder, base)]
    if low.endswith(".$et"):
        stem = base[:-4]
        return [_join_path(folder, stem + ".EDB"), _join_path(folder, stem + ".edb")]
    return [_join_path(folder, base + ".EDB"), _join_path(folder, base + ".edb")]


# ---------------------------------------------------------------- Public contract


def list_instances() -> list[InstanceInfo]:
    """All running etabs.exe (diagnostics.enumerate_etabs_processes, Win32 only).

    model_file / locked are filled only for the instance this session is already
    attached to (the cached proxy, normally the pin): attaching to the other
    windows could hang the COM worker behind their dialogs (review 1B, item 3).
    The others carry their window title only. Run on the COM worker.
    """
    enriched: list[InstanceInfo] = []
    for inst in diagnostics.enumerate_etabs_processes():
        model_file: str | None = inst.model_file
        locked: bool | None = inst.locked
        model = getattr(_cached_app, "SapModel", None) if inst.pid == _cached_pid else None
        if model is not None:
            try:
                model_file = resolve_model_path(model)
            except Exception:
                model_file = None
            try:
                locked = api.get_model_is_locked(model)
            except Exception:
                locked = None
        enriched.append(
            InstanceInfo(
                pid=inst.pid,
                window_title=inst.window_title,
                hwnd=inst.hwnd,
                model_file=model_file,
                locked=locked,
            )
        )
    return enriched


def attach(pid: int | None = None) -> Any:
    """Return cOAPI for `pid` via GetObjectProcess.

    pid None: use ETABS_MCP_PID, else the only running instance; several and none
    chosen -> InstanceSelectionRequiredError; none running -> EtabsError.
    """
    target_pid = _resolve_target_pid(pid)
    return _attach_pid(target_pid)


def start() -> Any:
    """Launch a new ETABS instance (current com.start behaviour) and return cOAPI."""
    helper = _helper()
    exe = os.environ.get("ETABS_EXE_PATH", "").strip()
    try:
        oapi = helper.CreateObject(exe) if exe else helper.CreateObjectProgID(PROG_ID)
    except EtabsError:
        raise
    except Exception as exc:
        raise EtabsError(f"Failed to launch ETABS ({exc}).") from exc
    if oapi is None:
        raise EtabsError("ETABS helper returned None when launching a new ETABS instance.")
    api.check(oapi.ApplicationStart(), "ApplicationStart")
    return oapi


def _raise_dead_pin_error(verify: Target, running: list[InstanceInfo]) -> NoReturn:
    """Raise a clear error when the pinned PID is no longer running (never switches pin)."""
    label = verify.model_path or "model never saved"
    if len(running) >= 2:
        raise InstanceSelectionRequiredError(
            running,
            pinned=verify,
            message=(
                f"Pinned ETABS PID {verify.pid} ({label}) is no longer running and "
                f"{len(running)} other ETABS windows are open. Pin was not switched automatically; "
                "call get_context(select_pid=...) with the PID of the model to work on. Nothing was changed."
            ),
        )
    if len(running) == 1:
        raise WrongModelError(
            f"Pinned ETABS PID {verify.pid} ({label}) is no longer running. "
            f"Another ETABS window (PID {running[0].pid}) is open; pin was not switched automatically. "
            f"Call get_context(select_pid={running[0].pid}) to re-pin. Nothing was changed.",
            pinned=verify,
            current=None,
        )
    raise EtabsError(
        f"Pinned ETABS PID {verify.pid} ({label}) is no longer running and no ETABS window is open. "
        "Open ETABS (or call start_etabs), then call get_context."
    )


def _connect(pid: int, *, verify: Target | None) -> Any:
    """Cached cOAPI for `pid` with a health check; one re-attach on RPC_S_SERVER_UNAVAILABLE /
    RPC_E_DISCONNECTED. With `verify` (the pin) the re-attached model must pass require_target."""
    global _cached_app, _cached_pid
    if _cached_app is not None and _cached_pid == pid:
        try:
            _health_check(_cached_app)
            return _cached_app
        except Exception as exc:
            if not _is_disconnected_error(exc):
                if isinstance(exc, EtabsError):
                    raise
                which = "pinned PID" if verify is not None else "PID"
                raise EtabsError(f"ETABS connection health check failed for {which} {pid}: {exc}") from exc
            _cached_app = None
            _cached_pid = None

    if verify is not None:
        running = diagnostics.enumerate_etabs_processes()
        if pid not in {inst.pid for inst in running}:
            _raise_dead_pin_error(verify, running)

    reattached = attach(pid)
    if verify is not None:
        try:
            actual = Target(pid=pid, model_path=resolve_model_path(reattached.SapModel), session_id=SESSION_ID)
        except EtabsError:
            raise
        except Exception as exc:
            raise EtabsError(f"Re-attached to ETABS PID {pid}, but could not verify the open model: {exc}") from exc
        guards.require_target(verify, actual)
    _cached_app = reattached
    _cached_pid = pid
    return reattached


def app() -> Any:
    """The cOAPI to use now (pin rules in tool_call()).

    Pinned: the pinned PID (cached, health-checked, one verified re-attach); a write
    call also checks require_target once. Not pinned: a write call pins via pin(None)
    (ETABS_MCP_PID or the only ETABS window, several -> InstanceSelectionRequiredError);
    any other call attaches the same way but never pins.
    """
    call = _current_call()
    if _pinned is None:
        if call is not None and call.writes:
            call.auto_pinned = pin(None)
            call.target_checked = True
            oapi = _cached_app
        else:
            oapi = _connect(_resolve_target_pid(None), verify=None)
    else:
        oapi = _connect(_pinned.pid, verify=_pinned)
        if call is not None and call.writes and not call.target_checked:
            guards.require_target(_pinned, current_target(oapi.SapModel))
            call.target_checked = True
    if call is not None:
        call.oapi = oapi
    return oapi


def sap_model() -> Any:
    """app().SapModel."""
    return app().SapModel


def pin(pid: int | None = None) -> Target:
    """Pin the target (explicit pid, or auto-pin under the rules above) and return it."""
    global _pinned, _cached_app, _cached_pid, _unsaved_mcp_edits
    if pid is None:
        if _pinned is not None:
            return _pinned
        target_pid = _resolve_target_pid(None)
    else:
        target_pid = _resolve_target_pid(pid)

    oapi = attach(target_pid)
    model_path = resolve_model_path(oapi.SapModel)
    new_target = Target(pid=target_pid, model_path=model_path, session_id=SESSION_ID)

    switched = (
        _pinned is None
        or _pinned.pid != new_target.pid
        or guards._norm_path(_pinned.model_path) != guards._norm_path(new_target.model_path)
    )
    _pinned = new_target
    _cached_app = oapi
    _cached_pid = target_pid
    if switched:
        _unsaved_mcp_edits = 0
    return _pinned


def pinned() -> Target | None:
    """The current pin, or None."""
    return _pinned


def clear_pin() -> None:
    """Forget the pin (e.g. after the user closed that ETABS)."""
    global _pinned, _cached_app, _cached_pid, _unsaved_mcp_edits
    _pinned = None
    _cached_app = None
    _cached_pid = None
    _unsaved_mcp_edits = 0
    _export_renames.clear()


def current_target(model: Any | None = None) -> Target:
    """Target of what is open now: attached PID + resolve_model_path() + SESSION_ID."""
    if model is None:
        model = sap_model()
    active_pid = _cached_pid if _cached_pid is not None else (_pinned.pid if _pinned is not None else None)
    if active_pid is None:
        active_pid = _resolve_target_pid(None)
    return Target(pid=active_pid, model_path=resolve_model_path(model), session_id=SESSION_ID)


def model_open(model: Any) -> bool | None:
    """False when ETABS has no model at all (GetModelFilename returns None), True when a
    model is open (saved or untitled), None when that cannot be read.

    resolve_model_path() returns None for both "no model" and "never saved", so it
    cannot tell them apart.
    """
    try:
        return model.GetModelFilename(True) is not None
    except Exception:
        return None


def resolve_model_path(model: Any) -> str | None:
    """Normalized .EDB path of the open model, or None if never saved.

    GetModelFilename(True) can return '*.$et' after File.Save: map it to the .EDB
    next to it (check GetModelFilepath() + GetModelFilename(False) and that the file exists).
    """
    raw = api.get_open_model_filename(model, True).strip()
    if not raw or raw.startswith("("):
        return None

    renamed_from = _export_renames.get(guards._norm_path(raw) or raw)
    if renamed_from is not None:
        return renamed_from

    if not raw.lower().endswith(".$et"):
        return _norm_display_path(raw)

    stem = raw[:-4]
    candidates: list[str] = [stem + ".EDB", stem + ".edb"]

    folder = ""
    get_filepath = getattr(model, "GetModelFilepath", None)
    if callable(get_filepath):
        try:
            fp = get_filepath()
            if isinstance(fp, str):
                folder = fp.strip()
        except Exception:
            folder = ""

    short_name = ""
    try:
        short_name = api.get_open_model_filename(model, False).strip()
    except Exception:
        short_name = ""

    if folder:
        if short_name:
            candidates.extend(_edb_candidates_for_name(folder, short_name))
        _, raw_base = _split_path(raw)
        if raw_base:
            candidates.extend(_edb_candidates_for_name(folder, raw_base))

    raw_dir, _ = _split_path(raw)
    if raw_dir and short_name:
        candidates.extend(_edb_candidates_for_name(raw_dir, short_name))

    seen: set[str] = set()
    for candidate in candidates:
        key = guards._norm_path(candidate) or candidate
        if key in seen:
            continue
        seen.add(key)
        found = _existing_path_with_disk_case(candidate)
        if found is not None:
            return found

    return _norm_display_path(raw)


def remember_export_rename(before: str | None, model: Any) -> str | None:
    """Call after File.ExportFile: if it changed the model filename, map the new name back.

    `before` is resolve_model_path() taken just before the export. Returns the filename
    ETABS now reports when the export changed it (and the mapping was stored), else None.
    """
    if not before:
        return None
    after = api.get_open_model_filename(model, True).strip()
    key = guards._norm_path(after) if after else None
    if not key or key == guards._norm_path(before):
        return None
    _export_renames[key] = before
    return after


def export_renamed_from(model: Any) -> str | None:
    """The .EDB path when the open model's filename was changed by an export, else None."""
    raw = api.get_open_model_filename(model, True).strip()
    if not raw:
        return None
    return _export_renames.get(guards._norm_path(raw) or raw)


def forget_export_renames() -> None:
    """Drop export filename mappings (a tool replaced the model in the window)."""
    _export_renames.clear()


def record_mcp_edit() -> None:
    """Count one successful MCP apply on the pinned model (unsaved_mcp_edits += 1)."""
    global _unsaved_mcp_edits
    _unsaved_mcp_edits += 1


def record_saved() -> None:
    """Reset unsaved_mcp_edits after a successful save_model and renew the pin path if needed."""
    global _pinned, _unsaved_mcp_edits
    _unsaved_mcp_edits = 0
    if _pinned is not None and _cached_app is not None and _cached_pid == _pinned.pid:
        model = getattr(_cached_app, "SapModel", None)
        if model is None:
            return
        new_path = resolve_model_path(model)
        if new_path is not None and new_path != _pinned.model_path:
            _pinned = Target(
                pid=_pinned.pid,
                model_path=new_path,
                session_id=_pinned.session_id,
            )


def save_state(model: Any) -> SaveState:
    """NEVER_SAVED / UNSAVED_MCP_EDITS / UNKNOWN (OAPI has no dirty flag)."""
    if resolve_model_path(model) is None:
        return SaveState.NEVER_SAVED
    if _unsaved_mcp_edits > 0:
        return SaveState.UNSAVED_MCP_EDITS
    return SaveState.UNKNOWN


def _context_dict(
    *,
    worker_busy: bool,
    pinned_target: Target | None,
    pin_status: str,
    instances: list[InstanceInfo],
    recent_operations: list[dict],
    diag: dict,
    pin_error: str | None = None,
    selection_required: bool = False,
    model_path: str | None = None,
    locked: bool | None = None,
    state: SaveState | None = None,
    unit_meta: dict | None = None,
    model_open: bool | None = None,
) -> dict:
    meta = unit_meta or {"result_units": None, "model_present_units": None}
    result = {
        "worker_busy": worker_busy,
        "session_id": SESSION_ID,
        "pinned": pinned_target.to_dict() if pinned_target is not None else None,
        "pin_status": pin_status,
        "pin_error": pin_error,
        "selection_required": selection_required,
        "instances": [inst.to_dict() for inst in instances],
        "model_path": model_path,
        "locked": locked,
        "save_state": state.value if state is not None else None,
        "result_units": meta["result_units"],
        "model_present_units": meta["model_present_units"],
        "recent_operations": recent_operations,
        "diagnostics": diag,
    }
    if model_open is not None:
        result["model_open"] = model_open  # False: ETABS has no model at all (not even untitled)
    if "units_read_error" in meta:
        result["units_read_error"] = meta["units_read_error"]
    return result


def _worker_busy_externally() -> bool:
    """True when another call owns the COM worker (False when already running inside run_com)."""
    in_worker = getattr(worker, "_in_worker_call", None)
    return bool(worker.is_busy()) and not (callable(in_worker) and in_worker())


def context_diagnostics(select_pid: int | None = None, *, pin_error: str | None = None) -> dict:
    """The part of get_context that needs no COM: Win32 instance list, the stored pin,
    worker state, modal dialogs of the target PID, recent operations.

    Safe from any thread and never waits on etabs_lock, so it answers while the
    worker is stuck (e.g. behind an ETABS dialog). The pin is never changed here.
    """
    current_pin = _pinned
    diag_pid = current_pin.pid if current_pin is not None else select_pid
    busy = bool(worker.is_busy())
    return _context_dict(
        worker_busy=busy,
        pinned_target=current_pin,
        pin_status="busy" if busy else "unchecked",
        pin_error=pin_error,
        instances=diagnostics.enumerate_etabs_processes(),
        model_path=current_pin.model_path if current_pin is not None else None,
        recent_operations=oplog.read_recent(5),
        diag=diagnostics.snapshot(diag_pid),
    )


def context(select_pid: int | None = None) -> dict:
    """Data for get_context: instances, pin (set by select_pid or auto-pin), model path,
    locked, save_state, model_present_units, recent operations.

    Calls COM, so it must run on the COM worker (worker.run_com / run_com_timed);
    called from another thread it raises EtabsError (review 1B, item 2). Exception:
    while another call holds the worker it returns context_diagnostics() at once.
    """
    if _worker_busy_externally():
        return context_diagnostics(select_pid)
    in_worker = getattr(worker, "_in_worker_call", None)
    if not (callable(in_worker) and in_worker()):
        raise EtabsError(
            "session.context() calls COM and must run on the COM worker (worker.run_com_timed); "
            "use context_diagnostics() from other threads."
        )
    return _context_on_worker(select_pid)


def _diag_on_worker(pid: int | None) -> dict:
    """diagnostics.snapshot() as seen from inside the worker: this call itself holds the
    worker and etabs_lock, so report no other call and a free lock; dialogs are real."""
    return {"worker": None, "lock_free": True, "dialogs": diagnostics.find_modal_dialogs(pid) if pid is not None else []}


def _context_on_worker(select_pid: int | None) -> dict:
    global _cached_app, _cached_pid

    processes = diagnostics.enumerate_etabs_processes()
    recent = oplog.read_recent(5)
    was_already_pinned = _pinned is not None

    if select_pid is not None:
        pin(select_pid)
    elif _pinned is None:
        env_pid = _env_pid()
        if env_pid is not None:
            pin(env_pid)
        elif len(processes) == 1:
            pin(processes[0].pid)
        else:
            return _context_dict(
                worker_busy=False,
                pinned_target=None,
                pin_status="unpinned",
                selection_required=len(processes) > 1,
                instances=processes,
                recent_operations=recent,
                diag=_diag_on_worker(None),
            )

    instances = list_instances()  # after pinning, so the pinned window carries model_file / locked

    pinned_target = _pinned
    assert pinned_target is not None  # guaranteed by the branches above
    running_pids = {inst.pid for inst in instances}

    if was_already_pinned and select_pid is None and pinned_target.pid not in running_pids:
        _cached_app = None
        _cached_pid = None
        if len(instances) == 1:
            next_step = f"call get_context(select_pid={instances[0].pid}) to work on the open ETABS window."
        elif instances:
            next_step = "call get_context(select_pid=...) with a pid from `instances`."
        else:
            next_step = "open ETABS (or call start_etabs), then call get_context(select_pid=...)."
        return _context_dict(
            worker_busy=False,
            pinned_target=pinned_target,
            pin_status="disconnected",
            pin_error=(
                f"Pinned ETABS PID {pinned_target.pid} is no longer running. "
                f"Pin was not switched automatically; {next_step}"
            ),
            selection_required=len(instances) > 0,
            instances=instances,
            model_path=pinned_target.model_path,
            recent_operations=recent,
            diag=_diag_on_worker(pinned_target.pid),
        )

    try:
        model = sap_model()
    except WrongModelError as exc:
        return _context_dict(
            worker_busy=False,
            pinned_target=pinned_target,
            pin_status="mismatch",
            pin_error=str(exc),
            instances=instances,
            model_path=exc.current.model_path if exc.current is not None else None,
            recent_operations=recent,
            diag=_diag_on_worker(pinned_target.pid),
        )
    except EtabsError as exc:
        return _context_dict(
            worker_busy=False,
            pinned_target=pinned_target,
            pin_status="disconnected",
            pin_error=str(exc),
            selection_required=len(instances) > 0,
            instances=instances,
            model_path=pinned_target.model_path,
            recent_operations=recent,
            diag=_diag_on_worker(pinned_target.pid),
        )

    live_path = resolve_model_path(model)
    is_open = model_open(model)
    # A freshly started ETABS with no model may not answer lock/units reads: report None, not an error.
    try:
        locked: bool | None = api.get_model_is_locked(model)
    except Exception:
        locked = None
    state = save_state(model)
    if (hasattr(model, "GetPresentUnits_2") and hasattr(model, "SetPresentUnits_2")) or hasattr(
        model, "GetPresentUnits"
    ):
        unit_meta = units.screen_units_metadata(model)
    else:
        unit_meta = units.units_metadata(None, in_guard=False)

    matches_pin = guards._norm_path(live_path) == guards._norm_path(pinned_target.model_path)
    pin_status = "ok" if matches_pin else "mismatch"
    pin_error = (
        None
        if matches_pin
        else (
            f"The open model in PID {pinned_target.pid} ({live_path or 'model never saved'}) "
            f"does not match the pinned model ({pinned_target.model_path or 'model never saved'}). "
            "Pin was not switched automatically; call get_context(select_pid=...) to re-pin."
        )
    )

    return _context_dict(
        worker_busy=False,
        pinned_target=pinned_target,
        pin_status=pin_status,
        pin_error=pin_error,
        instances=instances,
        model_path=live_path,
        locked=locked,
        state=state,
        unit_meta=unit_meta,
        model_open=is_open,
        recent_operations=recent,
        diag=_diag_on_worker(pinned_target.pid),
    )

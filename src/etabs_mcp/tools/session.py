"""Application and model-file tools."""

from __future__ import annotations

import os

from .. import com
from ..app import mcp, read_only, tool
from ..etabs_client import api, session, units, worker
from ..etabs_client.errors import ComTimeoutError, InstanceSelectionRequiredError, WorkerBusyError

DEFAULT_CONTEXT_TIMEOUT_S = 10.0  # override with env ETABS_MCP_CONTEXT_TIMEOUT_S


def _status(model) -> dict:
    version, number, code = model.GetVersion()
    com.check(code, "GetVersion")
    try:
        locked: bool | None = api.get_model_is_locked(model)
    except Exception:  # ETABS with no model open may not answer: report None
        locked = None
    return {
        **units.screen_units_metadata(model),
        "connected": True,
        "etabs_version": version,
        "model_open": session.model_open(model),
        # GetModelFilename can report the '.$et' sidecar after a save: report the .EDB.
        "model_file": session.resolve_model_path(model) or api.get_open_model_filename(model, True),
        "model_locked": locked,
        "units_in_tool_results": com.UNITS,
        "server_read_only": read_only(),
    }


def _renew_pin(result: dict) -> dict:
    """The tool replaced the model in the pinned window: pin the new file (user asked for it)."""
    target = session.pinned()
    if target is not None:
        result["pinned_model"] = session.pin(target.pid).to_dict()
    return result


def _context_timeout_s() -> float:
    raw = os.environ.get("ETABS_MCP_CONTEXT_TIMEOUT_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_CONTEXT_TIMEOUT_S
    except ValueError:
        return DEFAULT_CONTEXT_TIMEOUT_S
    return value if 0 < value < float("inf") else DEFAULT_CONTEXT_TIMEOUT_S


async def get_context(select_pid: int | None = None) -> dict:
    """Call this first. Which ETABS windows are open, which one this server works on
    (the pin), the open model file, lock state, save state, the units shown on screen,
    and the last operations.

    With one ETABS window and nothing pinned it pins that window. With several,
    nothing is pinned until you pass select_pid (a pid from `instances`); the pin
    never switches by itself. If ETABS does not answer within a few seconds (busy,
    or a dialog is open) you get a diagnostic answer without COM: `worker_busy`,
    the stuck operation, and open dialogs in `diagnostics`.
    """
    try:
        return await worker.run_com_timed(
            session.context, (select_pid,), operation="get_context", timeout_s=_context_timeout_s()
        )
    except (WorkerBusyError, ComTimeoutError) as exc:
        note = f"ETABS did not answer: {exc}"
        if select_pid is not None:
            note += f" select_pid={select_pid} was not applied; call get_context again once ETABS answers."
        return session.context_diagnostics(select_pid, pin_error=note)


mcp.add_tool(get_context)  # direct (not @tool): it must not queue behind a stuck COM call


@tool()
def get_status() -> dict:
    """Check the connection to the running ETABS and report the open model."""
    return _status(com.sap_model())


@tool(modifies_model=True, destructive=False, idempotent=True)
def start_etabs() -> dict:
    """Launch ETABS if none is running (needs an available licence)."""
    try:
        app = com.attach()
    except InstanceSelectionRequiredError:
        raise  # ETABS is already running (several windows): never launch another
    except com.EtabsError:
        app = com.start()
        com.check(app.SapModel.InitializeNewModel(com.KN_M_C), "InitializeNewModel")
    return _status(app.SapModel)


@tool(writes=True, destructive=True)
def open_model(path: str, discard_unsaved_changes: bool = False) -> dict:
    """Open an .edb / .e2k file. Replaces the model currently open in ETABS.

    Set discard_unsaved_changes=true only after the user confirmed the current
    model may be closed without saving.
    """
    if not discard_unsaved_changes:
        raise com.EtabsError("Opening replaces the current model. Ask the user, then pass discard_unsaved_changes=true.")
    if not os.path.isfile(path):
        raise com.EtabsError(f"File not found: {path}")
    model = com.sap_model()
    session.forget_export_renames()
    com.check(model.File.OpenFile(os.path.abspath(path)), "File.OpenFile")
    return _renew_pin(_status(model))


_E_POINTER = 0x80004003


def _is_invalid_pointer(exc: BaseException) -> bool:
    """COM E_POINTER ('Invalid pointer'), the error NewGridOnly gives while ETABS is minimized."""
    code = getattr(exc, "hresult", None)
    if not isinstance(code, int) and exc.args and isinstance(exc.args[0], int):
        code = exc.args[0]
    if isinstance(code, int) and not isinstance(code, bool) and code & 0xFFFFFFFF == _E_POINTER:
        return True
    return "invalid pointer" in str(exc).lower()


@tool(writes=True, destructive=True)
def new_grid_model(
    stories: int,
    story_height: float,
    bays_x: int,
    bays_y: int,
    spacing_x: float,
    spacing_y: float,
    discard_unsaved_changes: bool = False,
) -> dict:
    """Create a new model with a rectangular grid (metres). Replaces the current model.

    When ETABS has a model open, set discard_unsaved_changes=true only after the user
    confirmed it may be closed without saving. With no model open it is not needed.
    """
    if min(stories, bays_x, bays_y) < 1 or min(story_height, spacing_x, spacing_y) <= 0:
        raise com.EtabsError("Counts must be >= 1 and dimensions > 0.")
    model = com.sap_model()
    if not discard_unsaved_changes and session.model_open(model) is not False:
        raise com.EtabsError("This replaces the current model. Ask the user, then pass discard_unsaved_changes=true.")
    session.forget_export_renames()
    com.check(model.InitializeNewModel(com.KN_M_C), "InitializeNewModel")
    try:
        com.check(
            model.File.NewGridOnly(stories, story_height, story_height, bays_x + 1, bays_y + 1, spacing_x, spacing_y),
            "File.NewGridOnly",
        )
    except Exception as exc:
        if not _is_invalid_pointer(exc):
            raise
        # ETABS 22.7.0 fails NewGridOnly with COM 'Invalid pointer' while its window is minimized.
        raise com.EtabsError(
            f"{exc} ETABS had already cleared the previous model (InitializeNewModel), so it is "
            "now blank. If the ETABS window is minimized, restore it and call new_grid_model again."
        ) from exc
    return _renew_pin(_status(model))


@tool(writes=True, destructive=True)
def save_model(path: str = "", overwrite: bool = False) -> dict:
    """Save the model. Empty path saves in place; a new path is "save as" (.edb).

    After export_model(text_e2k) ETABS reports the .e2k as the model file; an in-place
    save then still goes to the .EDB that was open (`saved_to_edb_after_export`).
    """
    model = com.sap_model()
    edb_after_export: str | None = None
    if path:
        path = os.path.abspath(path)
        if not path.lower().endswith(".edb"):
            raise com.EtabsError("The path must end with .edb")
        if os.path.exists(path) and not overwrite:
            raise com.EtabsError("That file exists. Ask the user, then pass overwrite=true.")
        folder = os.path.dirname(path)
        if not os.path.isdir(folder):
            raise com.EtabsError(f"Folder does not exist: {folder}. Create it first or choose another path.")
        com.check(model.File.Save(path), "File.Save")
    else:
        edb_after_export = session.export_renamed_from(model)
        if edb_after_export:
            com.check(model.File.Save(edb_after_export), "File.Save")
        else:
            com.check(model.File.Save(), "File.Save")
    session.record_saved()  # a save-as moves the pin to the new file
    result = {
        **units.screen_units_metadata(model),
        # GetModelFilename can report the '.$et' sidecar right after a save: report the .EDB.
        "saved": session.resolve_model_path(model) or api.get_open_model_filename(model, True),
    }
    if edb_after_export:
        result["saved_to_edb_after_export"] = True
    return result

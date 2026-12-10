"""Pins the phase-1 contract of etabs_mcp.etabs_client (plan v3, part 6).

Owners of 1A/1B/1C fill in the bodies but keep these names and parameters.
Changing a line here means changing the contract: note it in HANDOFF.md and get the user's OK.
"""

import importlib
import inspect
import subprocess
import sys

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client import errors, results, units

# module -> {function: parameter shape}; "*x" var-positional, "@x" keyword-only, "**x" var-keyword
CONTRACT = {
    "api": {
        "check": "result action",
        "call": "method *args @action **kwargs",
        "get_model_is_locked": "model",
        "get_model_filename": "model include_path",
        "get_open_model_filename": "model include_path",
        "get_results_available": "model",
        "get_present_units_preset": "model",
    },
    "units": {
        "read_present_units": "model",
        "units_guard": "model",
        "units_metadata": "model_units @in_guard",
    },
    "guards": {
        "require_unlocked": "model",
        "require_locked": "model",
        "require_target": "pinned current",
    },
    "worker": {
        "etabs_lock": "timeout_s",
        "run_com": "fn *args **kwargs",
        "run_com_timed": "fn args kwargs @operation @timeout_s @operation_id",
        "is_busy": "",
        "busy_info": "",
        "lock_is_free": "",
    },
    "session": {
        "list_instances": "",
        "attach": "pid",
        "start": "",
        "app": "",
        "sap_model": "",
        "pin": "pid",
        "pinned": "",
        "clear_pin": "",
        "current_target": "model",
        "resolve_model_path": "model",
        "record_mcp_edit": "",
        "record_saved": "",
        "save_state": "model",
        "context": "select_pid",
    },
    "diagnostics": {
        "enumerate_etabs_processes": "",
        "find_modal_dialogs": "pid",
        "capture_window_png": "pid crop_active_pane",
        "snapshot": "pid",
    },
    "backup": {
        "sha256_file": "path",
        "backup_model": "model_path operation_id @keep",
        "latest_backup": "model_path",
        "rotate": "model_path keep",
    },
    "oplog": {
        "state_dir": "",
        "new_operation_id": "",
        "start": "operation_id @action @pid @model_path **fields",
        "finish": "operation_id @wait_status @outcome **fields",
        "read_recent": "n",
    },
    "metrics": {
        "enabled": "",
        "record": "tool @duration_s @wait_status @error_type @response_bytes @response_chars @operation_id",
        "summary": "month",
    },
}

_PREFIX = {
    inspect.Parameter.VAR_POSITIONAL: "*",
    inspect.Parameter.KEYWORD_ONLY: "@",
    inspect.Parameter.VAR_KEYWORD: "**",
}


def _shape(fn) -> str:
    return " ".join(_PREFIX.get(p.kind, "") + p.name for p in inspect.signature(fn).parameters.values())


@pytest.mark.parametrize("module_name", sorted(CONTRACT))
def test_public_functions_keep_their_signatures(module_name):
    module = importlib.import_module(f"etabs_mcp.etabs_client.{module_name}")
    for name, shape in CONTRACT[module_name].items():
        fn = getattr(module, name, None)
        assert callable(fn), f"{module_name}.{name} is missing"
        assert _shape(fn) == shape, f"{module_name}.{name}{inspect.signature(fn)} != contract ({shape})"


def test_importing_the_client_does_not_load_comtypes():
    code = (
        "import sys, importlib\n"
        "for m in " + repr(sorted(CONTRACT)) + ": importlib.import_module('etabs_mcp.etabs_client.' + m)\n"
        "sys.stdout.write(str('comtypes' in sys.modules))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out == "False"


def test_one_base_error_for_old_and_new_code():
    assert com.EtabsError is errors.EtabsError
    for name in (
        "ApiCallError", "InvalidApiValueError", "ModelLockedError", "ModelNotLockedError", "WrongModelError",
        "InstanceSelectionRequiredError", "ComTimeoutError", "WorkerBusyError", "PartialWriteError",
        "RestoreError", "BackupError",
    ):  # fmt: skip
        assert issubclass(getattr(errors, name), errors.EtabsError), name
    assert issubclass(errors.InstanceSelectionRequiredError, errors.WrongModelError)
    with pytest.raises(com.EtabsError):
        raise errors.ApiCallError("SetPresentUnits_2", 1)


def test_error_messages_carry_what_the_engineer_needs():
    e = errors.ApiCallError("FrameObj.AddByCoord", 1)
    assert (e.action, e.ret) == ("FrameObj.AddByCoord", 1) and "return code 1" in str(e)

    p = errors.PartialWriteError("add_frames", done=["1", "2"], failed_index=2, cause="ret 1")
    assert p.failed_index == 2 and "2 item(s) were written" in str(p) and not p.rolled_back

    t = errors.ComTimeoutError("run_analysis", 600, operation_id="op1")
    assert "UNKNOWN" in str(t) and "do not repeat" in str(t)

    r = errors.RestoreError("present units", "ret 1", change_applied=True)
    assert "do not repeat the write" in str(r)

    s = errors.InstanceSelectionRequiredError([1, 2])
    assert s.instances == [1, 2] and "select_pid" in str(s)


def test_result_enums_and_types():
    assert [o.value for o in results.Outcome] == ["SUCCESS", "FAILED", "PARTIAL", "UNKNOWN", "ROLLED_BACK"]
    assert [w.value for w in results.WaitStatus] == ["COMPLETED", "TIMEOUT"]
    assert [s.value for s in results.SaveState] == ["never_saved", "unsaved_mcp_edits", "unknown"]
    t = results.Target(pid=1, model_path="C:/m.EDB", session_id="s")
    assert t.to_dict() == {"pid": 1, "model_path": "C:/m.EDB", "session_id": "s"}
    with pytest.raises(Exception):
        t.pid = 2  # frozen


def test_unit_enums_match_the_installed_binding():
    api = pytest.importorskip("comtypes.gen.ETABSv1")
    for code, name in units.FORCE_UNITS.items():
        assert getattr(api, f"eForce_{name}") == code
    for code, name in units.LENGTH_UNITS.items():
        assert getattr(api, f"eLength_{name}") == code
    for code, name in units.TEMPERATURE_UNITS.items():
        assert getattr(api, f"eTemperature_{name}") == code
    for code, name in units.PRESET_UNITS.items():
        assert getattr(api, f"eUnits_{name}") == code
    assert (units.WORK_FORCE, units.WORK_LENGTH, units.WORK_TEMPERATURE) == (api.eForce_kN, api.eLength_m, api.eTemperature_C)
    for cls, method in (("cSapModel", "GetPresentUnits_2"), ("cSapModel", "SetPresentUnits_2"), ("cHelper", "GetObjectProcess")):
        assert hasattr(getattr(api, cls), method), f"{cls}.{method} missing in binding"
    # [binding] no GetComboStrength for concrete design (plan v3, 2.4 #18)
    assert not hasattr(api.cDesignConcrete, "GetComboStrength")
    assert hasattr(api.cDesignConcrete, "SetComboStrength")

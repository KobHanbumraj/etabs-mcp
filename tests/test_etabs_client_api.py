"""Work item 1A (plan v3, phase 1): api / units / guards with mocks only (no ETABS)."""

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client import api, guards, units
from etabs_mcp.etabs_client.errors import (
    ApiCallError,
    InvalidApiValueError,
    ModelLockedError,
    ModelNotLockedError,
    RestoreError,
    WrongModelError,
)
from etabs_mcp.etabs_client.results import Target, UnitsSnapshot

# ---------------------------------------------------------------- check / call


def test_check_returns_outputs_and_raises_with_action_and_ret():
    assert api.check([3, ["a", "b"], 0], "X.GetNameList") == [3, ["a", "b"]]
    assert api.check(0, "X.Set") == []
    with pytest.raises(ApiCallError) as info:
        api.check([0, [], 1], "FrameObj.AddByCoord")
    assert (info.value.action, info.value.ret) == ("FrameObj.AddByCoord", 1)
    assert "FrameObj.AddByCoord" in str(info.value) and "return code 1" in str(info.value)
    with pytest.raises(com.EtabsError):  # old `except com.EtabsError` still catches it
        api.check(2, "X.Set")


class FakeComError(Exception):
    def __init__(self, hresult):
        super().__init__(hresult, "fake", None)
        self.hresult = hresult


class Flaky:
    def __init__(self, errors, result=(7, 0)):
        self.errors = list(errors)
        self.result = result
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.args = (args, kwargs)
        if self.errors:
            raise self.errors.pop(0)
        return list(self.result)


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(api, "_sleep", slept.append)
    return slept


@pytest.mark.parametrize("hresult", [-2147418111, 0x80010001, -2147417846])  # signed and unsigned forms
def test_call_retries_call_rejected_then_succeeds(sleeps, hresult):
    method = Flaky([FakeComError(hresult), FakeComError(hresult)])
    assert api.call(method, "a", action="X.Get", flag=True) == [7]
    assert method.calls == 3 and sleeps == [0.5, 1.0]
    assert method.args == (("a",), {"flag": True})


def test_call_gives_up_after_three_retries_and_reraises(sleeps):
    method = Flaky([FakeComError(0x80010001)] * 5)
    with pytest.raises(FakeComError):
        api.call(method, action="X.Get")
    assert method.calls == 4 and sleeps == list(api.RETRY_DELAYS_S)


@pytest.mark.parametrize(
    "error",
    [FakeComError(0x800706BA), FakeComError(0x80004005), ValueError("boom"), RuntimeError(0x80010001)],
    ids=["rpc-unavailable", "e-fail", "value-error", "int-arg-not-comerror"],
)
def test_call_does_not_retry_other_errors(sleeps, error):
    method = Flaky([error])
    with pytest.raises(type(error)):
        api.call(method, action="X.Get")
    assert method.calls == 1 and sleeps == []


def test_call_does_not_retry_a_non_zero_return_code(sleeps):
    method = Flaky([], result=(0, 1))
    with pytest.raises(ApiCallError) as info:
        api.call(method, action="X.Set")
    assert info.value.ret == 1 and method.calls == 1 and sleeps == []


def test_call_recognises_a_real_comtypes_comerror(sleeps):
    comtypes = pytest.importorskip("comtypes")
    method = Flaky([comtypes.COMError(-2147418111, "Call was rejected by callee.", None)])
    assert api.call(method, action="X.Get") == [7]
    assert method.calls == 2


# ---------------------------------------------------------------- typed getters


class Model:
    def __init__(self, locked=False, filename="C:\\Jobs\\A.EDB", results=False, preset=6):
        self.locked, self.filename, self.results, self.preset = locked, filename, results, preset
        self.set_locked_calls = []

    def GetModelIsLocked(self):
        return self.locked

    def GetModelFilename(self, include_path=True):
        return self.filename

    def GetResultsAvailable(self):
        return self.results

    def GetPresentUnits(self):
        return self.preset

    def SetModelIsLocked(self, value):
        self.set_locked_calls.append(value)
        return 0


@pytest.mark.parametrize("value, expected", [(True, True), (False, False), (1, True), (0, False)])
def test_bool_getters_are_not_read_as_return_codes(value, expected):
    m = Model(locked=value, results=value)
    assert api.get_model_is_locked(m) is expected
    assert api.get_results_available(m) is expected


@pytest.mark.parametrize("value", [2, -1, None, "True", [True, 0]])
def test_bool_getters_reject_other_values(value):
    with pytest.raises(InvalidApiValueError) as info:
        api.get_model_is_locked(Model(locked=value))
    assert info.value.method == "GetModelIsLocked" and info.value.value == value
    with pytest.raises(InvalidApiValueError):
        api.get_results_available(Model(results=value))


@pytest.mark.parametrize("raw", ["C:\\Jobs\\A.EDB", "", "(Untitled)", "C:\\Jobs\\A.$et"])
def test_model_filename_is_returned_raw(raw):
    assert api.get_model_filename(Model(filename=raw)) == raw


def test_model_filename_rejects_non_str():
    with pytest.raises(InvalidApiValueError):
        api.get_model_filename(Model(filename=None))


@pytest.mark.parametrize("preset", [0, 6, 12, 16])
def test_present_units_preset_zero_is_not_an_error(preset):
    assert api.get_present_units_preset(Model(preset=preset)) == preset


@pytest.mark.parametrize("preset", [17, -1, True, None, "6"])
def test_present_units_preset_rejects_unknown_enums(preset):
    with pytest.raises(InvalidApiValueError):
        api.get_present_units_preset(Model(preset=preset))


# ---------------------------------------------------------------- units


class UnitsModel:
    """GetPresentUnits_2 / SetPresentUnits_2 like the ETABS 22.7.0 binding (in/out -> [f, l, t, ret])."""

    def __init__(self, force=6, length=5, temp=2, preset=0, get_ret=0, set_rets=None):
        self.units = (force, length, temp)
        self.preset = preset
        self.get_ret = get_ret
        self.set_rets = list(set_rets or [])
        self.set_calls = []

    def GetPresentUnits_2(self, *args):
        return [*self.units, self.get_ret]

    def SetPresentUnits_2(self, force, length, temp):
        self.set_calls.append((force, length, temp))
        ret = self.set_rets.pop(0) if self.set_rets else 0
        if ret == 0:
            self.units = (force, length, temp)
        return ret

    def GetPresentUnits(self):
        return self.preset


def test_read_present_units_mixed_custom_units():
    snap = units.read_present_units(UnitsModel(6, 5, 2, preset=0))  # tonf, cm, C
    assert (snap.force, snap.length, snap.temperature, snap.preset) == (6, 5, 2, None)
    assert snap.names == {"force": "tonf", "length": "cm", "temperature": "C", "preset": None}


def test_read_present_units_with_a_preset():
    snap = units.read_present_units(UnitsModel(4, 6, 2, preset=6))
    assert snap.preset == 6 and snap.names["preset"] == "kN_m_C"


@pytest.mark.parametrize(
    "axes", [(7, 6, 2), (4, 0, 2), (4, 6, 3), (True, 6, 2)], ids=["force", "length", "temperature", "bool"]
)
def test_read_present_units_rejects_unknown_enums(axes):
    with pytest.raises(InvalidApiValueError) as info:
        units.read_present_units(UnitsModel(*axes))
    assert info.value.method == "GetPresentUnits_2"


def test_read_present_units_checks_the_return_code():
    with pytest.raises(ApiCallError) as info:
        units.read_present_units(UnitsModel(get_ret=1))
    assert info.value.action == "GetPresentUnits_2"


def test_units_guard_switches_to_kn_m_c_and_restores_custom_units():
    m = UnitsModel(6, 5, 2, preset=0)
    with units.units_guard(m) as before:
        assert m.units == (4, 6, 2)
        assert before.names["force"] == "tonf"
    assert m.set_calls == [(4, 6, 2), (6, 5, 2)]
    assert m.units == (6, 5, 2)


def test_units_guard_restores_when_the_body_raises():
    m = UnitsModel(5, 1, 1)
    with pytest.raises(ApiCallError, match="FrameObj.AddByCoord"):
        with units.units_guard(m):
            api.check(1, "FrameObj.AddByCoord")
    assert m.units == (5, 1, 1) and m.set_calls[-1] == (5, 1, 1)


def test_restore_failure_keeps_the_original_exception_and_adds_a_note():
    m = UnitsModel(6, 5, 2, set_rets=[0, 1])  # switch ok, restore fails
    with pytest.raises(ApiCallError) as info:
        with units.units_guard(m):
            api.check(1, "FrameObj.AddByCoord")
    assert info.value.action == "FrameObj.AddByCoord"
    notes = getattr(info.value, "__notes__", [])
    assert len(notes) == 1 and "tonf-cm-C" in notes[0] and "SetPresentUnits_2" in notes[0]


def test_restore_failure_after_success_raises_restore_error_with_change_applied():
    m = UnitsModel(6, 5, 2, set_rets=[0, 1])
    done = []
    with pytest.raises(RestoreError) as info:
        with units.units_guard(m):
            done.append("write")
    assert done == ["write"]
    assert info.value.change_applied is True
    assert "do not repeat the write" in str(info.value) and "tonf-cm-C" in str(info.value)
    assert isinstance(info.value.__cause__, ApiCallError)


def test_switch_failure_raises_and_tries_to_put_the_units_back():
    m = UnitsModel(6, 5, 2, set_rets=[1])
    ran = []
    with pytest.raises(ApiCallError) as info:
        with units.units_guard(m):
            ran.append(True)
    assert info.value.action == "SetPresentUnits_2" and ran == []
    assert m.set_calls == [(4, 6, 2), (6, 5, 2)]


class PresetOnlyModel:
    """The older test mocks: GetPresentUnits / SetPresentUnits only."""

    def __init__(self, preset=12, set_ret=0):
        self.preset, self.set_ret = preset, set_ret
        self.set_calls = []

    def GetPresentUnits(self):
        return self.preset

    def SetPresentUnits(self, preset):
        self.set_calls.append(preset)
        if self.set_ret == 0:
            self.preset = preset
        return self.set_ret


def test_units_guard_falls_back_to_presets_for_old_mocks():
    m = PresetOnlyModel(preset=12)  # Ton_m_C
    with units.units_guard(m) as before:
        assert m.preset == 6
        assert (before.force, before.length, before.temperature) == (6, 6, 2)
        assert before.names == {"force": "tonf", "length": "m", "temperature": "C", "preset": "Ton_m_C"}
    assert m.set_calls == [6, 12] and m.preset == 12


def test_fallback_cannot_read_custom_units():
    with pytest.raises(InvalidApiValueError):
        units.read_present_units(PresetOnlyModel(preset=0))


def test_every_preset_decodes_to_its_three_axes():
    for code, name in units.PRESET_UNITS.items():
        snap = units.read_present_units(PresetOnlyModel(preset=code))
        f, l, t = name.split("_")
        assert snap.names["force"] == ("tonf" if f == "Ton" else f)
        assert snap.names["length"] == ("inch" if l == "in" else l)
        assert snap.names["temperature"] == t


def test_units_metadata():
    assert units.units_metadata(None, in_guard=False) == {"result_units": None, "model_present_units": None}
    assert units.units_metadata(None, in_guard=True) == {"result_units": None, "model_present_units": None}
    snap = units.read_present_units(UnitsModel(6, 5, 2, preset=0))
    meta = units.units_metadata(snap, in_guard=True)
    assert meta["result_units"] == {"force": "kN", "length": "m", "temperature": "C"}
    assert meta["model_present_units"] == {
        "force": "tonf", "length": "cm", "temperature": "C", "preset": None,
        "enums": {"force": 6, "length": 5, "temperature": 2, "preset": 0},
    }  # fmt: skip
    assert units.units_metadata(snap, in_guard=False)["result_units"] is None
    meta["result_units"]["force"] = "N"  # a copy: the shared constant is untouched
    assert units.RESULT_UNITS_KN_M_C["force"] == "kN"


def test_snapshot_type():
    assert isinstance(units.read_present_units(UnitsModel()), UnitsSnapshot)


# ---------------------------------------------------------------- guards


def test_require_unlocked_rejects_a_locked_model_without_unlocking():
    m = Model(locked=True)
    with pytest.raises(ModelLockedError, match="unlock_model"):
        guards.require_unlocked(m)
    assert m.set_locked_calls == []
    guards.require_unlocked(Model(locked=False))


def test_require_locked():
    m = Model(locked=False)
    with pytest.raises(ModelNotLockedError):
        guards.require_locked(m)
    guards.require_locked(Model(locked=True))
    assert m.set_locked_calls == []


def test_lock_guards_reject_an_unusable_lock_value():
    with pytest.raises(InvalidApiValueError):
        guards.require_unlocked(Model(locked=[False, 0]))


def T(pid=100, path="C:\\Jobs\\A.EDB", session="s1"):
    return Target(pid=pid, model_path=path, session_id=session)


def test_require_target_accepts_the_pinned_model():
    guards.require_target(T(), T())
    guards.require_target(T(path=None), T(path=None))  # same unsaved model in the same PID


def test_require_target_without_a_pin():
    with pytest.raises(WrongModelError, match="get_context") as info:
        guards.require_target(None, T())
    assert info.value.pinned is None and info.value.current == T()


def test_require_target_rejects_another_pid():
    with pytest.raises(WrongModelError, match="PID 200") as info:
        guards.require_target(T(pid=100), T(pid=200))
    assert info.value.pinned.pid == 100 and info.value.current.pid == 200


@pytest.mark.parametrize(
    "current_path", ["C:\\Jobs\\B.EDB", None, "", "(Untitled)"], ids=["other-file", "none", "empty", "untitled"]
)
def test_require_target_rejects_another_path(current_path):
    with pytest.raises(WrongModelError, match="not the pinned one"):
        guards.require_target(T(), T(path=current_path))


def test_require_target_rejects_a_file_saved_after_an_unsaved_pin():
    with pytest.raises(WrongModelError):
        guards.require_target(T(path=None), T(path="C:\\Jobs\\A.EDB"))


@pytest.mark.skipif(com.os.name != "nt", reason="Windows path rules")
def test_require_target_normalizes_windows_paths():
    guards.require_target(T(path="C:\\Jobs\\A.EDB"), T(path="c:/jobs/sub/../a.edb"))

"""A freshly started ETABS with no model returns None from GetModelFilename (live, ETABS 22.7.0,
2026-12-07). get_context / get_status / new_grid_model used to fail with
`GetModelFilename returned None`; None now reads as "no model open" (like an untitled model).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from etabs_mcp.etabs_client import api, session
from etabs_mcp.etabs_client.errors import InvalidApiValueError
from etabs_mcp.tools import session as session_tools


class _NoModel:
    def GetModelFilename(self, include_path=True):
        return None

    def GetModelFilepath(self):
        return None

    def GetVersion(self):
        return ["22.7.0", 22.7, 0]

    def GetModelIsLocked(self):
        return False


def test_open_model_filename_reads_none_as_empty():
    assert api.get_open_model_filename(_NoModel()) == ""
    assert api.get_open_model_filename(_NoModel(), False) == ""


@pytest.mark.parametrize("value", [0, 1.5, ["A.EDB", 0]])
def test_open_model_filename_rejects_other_non_str(value):
    model = SimpleNamespace(GetModelFilename=lambda include_path=True: value)
    with pytest.raises(InvalidApiValueError):
        api.get_open_model_filename(model)


def test_strict_getter_unchanged():
    with pytest.raises(InvalidApiValueError):
        api.get_model_filename(_NoModel())


def test_resolve_model_path_no_model_is_none():
    assert session.resolve_model_path(_NoModel()) is None
    assert session.export_renamed_from(_NoModel()) is None
    assert session.remember_export_rename("C:\\Jobs\\A.EDB", _NoModel()) is None


def test_health_check_accepts_no_model():
    session._health_check(SimpleNamespace(SapModel=_NoModel()))  # must not raise


def test_status_reports_no_model_file(monkeypatch):
    monkeypatch.setattr(session_tools.units, "screen_units_metadata", lambda model: {})
    status = session_tools._status(_NoModel())
    assert status["connected"] is True
    assert status["model_file"] == ""
    assert status["model_open"] is False


def test_status_lock_unreadable_is_none(monkeypatch):
    monkeypatch.setattr(session_tools.units, "screen_units_metadata", lambda model: {})
    model = _NoModel()
    model.GetModelIsLocked = lambda: None
    status = session_tools._status(model)
    assert status["model_open"] is False and status["model_locked"] is None


# --- new_grid_model from an ETABS with no model ----------------------------


class _GridModel(_NoModel):
    def __init__(self, fail: BaseException | None = None, ret: int = 0):
        self.created = False
        self.fail, self.ret = fail, ret
        model = self

        class File:
            def NewGridOnly(self, *args):
                if model.fail is not None:
                    raise model.fail
                model.created = model.ret == 0
                return model.ret

        self.File = File()

    def InitializeNewModel(self, units):
        return 0

    def GetModelFilename(self, include_path=True):
        return "" if self.created else None  # untitled after the grid is made


@pytest.fixture
def grid_env(monkeypatch):
    from etabs_mcp import com

    pins: list[int] = []
    monkeypatch.setattr(session_tools.units, "screen_units_metadata", lambda model: {})
    monkeypatch.setattr(session, "pinned", lambda: SimpleNamespace(pid=101))
    monkeypatch.setattr(session, "pin", lambda pid: pins.append(pid) or SimpleNamespace(to_dict=lambda: {"pid": pid}))

    def use(model):
        monkeypatch.setattr(com, "sap_model", lambda: model)
        return model

    return use, pins


def test_new_grid_model_from_no_model_creates_and_repins(grid_env):
    use, pins = grid_env
    model = use(_GridModel())
    result = session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0, discard_unsaved_changes=True)
    assert model.created and result["model_open"] is True and result["model_file"] == ""
    assert pins == [101] and result["pinned_model"] == {"pid": 101}


def test_new_grid_model_needs_no_discard_flag_without_a_model(grid_env):
    use, _pins = grid_env
    model = use(_GridModel())
    result = session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0)
    assert model.created and result["model_open"] is True


def test_new_grid_model_still_asks_before_replacing_an_open_model(grid_env):
    from etabs_mcp import com

    use, _pins = grid_env
    model = use(_GridModel())
    model.created = True  # an (untitled) model is open
    with pytest.raises(com.EtabsError, match="discard_unsaved_changes=true"):
        session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0)

    class _Unreadable(_GridModel):
        def GetModelFilename(self, include_path=True):
            raise OSError("RPC busy")

    use(_Unreadable())  # cannot tell whether a model is open -> still ask
    with pytest.raises(com.EtabsError, match="discard_unsaved_changes=true"):
        session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0)


def test_new_grid_model_minimized_hint_only_for_invalid_pointer(grid_env):
    from etabs_mcp import com
    from etabs_mcp.etabs_client.errors import ApiCallError

    use, _pins = grid_env

    class FakeComError(Exception):
        def __init__(self):
            super().__init__(-2147467261, "Invalid pointer", (None,) * 5)
            self.hresult = -2147467261  # E_POINTER

    use(_GridModel(fail=FakeComError()))
    with pytest.raises(com.EtabsError, match="minimized") as hint:
        session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0, discard_unsaved_changes=True)
    assert "already cleared the previous model" in str(hint.value)

    use(_GridModel(ret=1))  # a plain failing return code keeps its own error type and text
    with pytest.raises(ApiCallError) as info:
        session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0, discard_unsaved_changes=True)
    assert "minimized" not in str(info.value)

    use(_GridModel(fail=ValueError("bad spacing")))
    with pytest.raises(ValueError):
        session_tools.new_grid_model(2, 3.0, 2, 2, 6.0, 6.0, discard_unsaved_changes=True)

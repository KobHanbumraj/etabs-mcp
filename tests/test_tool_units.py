from types import SimpleNamespace

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client.errors import ApiCallError
from etabs_mcp.tools import model, query, session

SCREEN = {
    "force": "kgf", "length": "cm", "temperature": "C", "preset": "kgf_cm_C",
    "enums": {"force": 5, "length": 5, "temperature": 2, "preset": 14},
}


class FakeModel:
    axes = (5, 5, 2)

    def GetPresentUnits_2(self):
        return (*self.axes, 0)

    def GetPresentUnits(self):
        return {(5, 5, 2): 14, (4, 6, 2): 6}[self.axes]

    def SetPresentUnits_2(self, *axes):
        self.axes = axes
        return 0

    def GetModelIsLocked(self):
        return False


@pytest.fixture
def sap(monkeypatch):
    fake = FakeModel()
    monkeypatch.setattr(com, "sap_model", lambda: fake)
    return fake


def test_stories_read_in_work_units_and_restore_screen(sap):
    def stories():
        assert sap.axes == (4, 6, 2)
        height = 3.25 if sap.axes[1] == 6 else 325.0
        return (0, 1, ["L1"], [height], [height], [True], ["None"], [], [], [], 0)

    sap.Story = SimpleNamespace(GetStories_2=stories)
    result = query.get_stories()
    assert result["stories"][0]["height"] == 3.25
    assert result["result_units"] == {"force": "kN", "length": "m", "temperature": "C"}
    assert result["model_present_units"] == SCREEN
    assert sap.axes == (5, 5, 2)


def test_partial_load_write_restores_screen(sap):
    calls = []

    def write(name, pattern, value, *args):
        calls.append((name, value, sap.axes))
        return 1 if name == "B" else 0

    sap.AreaObj = SimpleNamespace(SetLoadUniform=write)
    result = model.assign_area_uniform_load(["A", "B", "C"], "LIVE", 2.5)
    assert calls == [("A", 2.5, (4, 6, 2)), ("B", 2.5, (4, 6, 2))]
    assert result["outcome"] == "PARTIAL"
    assert result["done"] == ["A"]
    assert result["model_present_units"] == SCREEN
    assert sap.axes == (5, 5, 2)


def test_status_reports_screen_without_switching(sap):
    sap.GetVersion = lambda: ("22", 22.0, 0)
    sap.GetModelFilename = lambda include_path: "test.edb"
    sap.SetPresentUnits_2 = lambda *args: pytest.fail("status changed units")
    result = session.get_status()
    assert result["model_present_units"] == SCREEN
    assert result["result_units"] is None


def test_story_write_exception_restores_screen(sap):
    def fail(*args):
        assert sap.axes == (4, 6, 2)
        return 1

    sap.DatabaseTables = SimpleNamespace()
    sap.Story = SimpleNamespace(SetStories_2=fail)
    with pytest.raises(ApiCallError, match="SetStories_2"):
        model.set_grids_stories(stories=[model.StorySpec(name="L1", height_m=3.25)])
    assert sap.axes == (5, 5, 2)


def test_write_succeeds_even_if_units_read_fails_afterwards(sap):
    """A change that already happened must not be reported as an error (the caller could repeat it)."""
    from etabs_mcp.tools import analysis

    unlocked = []
    sap.SetModelIsLocked = lambda flag: unlocked.append(flag) or 0
    sap.GetPresentUnits_2 = lambda: (0, 0, 0, 1)  # ret 1: ETABS refused (e.g. a dialog is open)
    result = analysis.unlock_model()
    assert unlocked == [False]
    assert result["model_locked"] is False
    assert result["result_units"] is None and result["model_present_units"] is None
    assert "GetPresentUnits_2" in result["units_read_error"]


def test_screen_units_metadata_reads_without_switching(sap):
    from etabs_mcp.etabs_client import units

    sap.SetPresentUnits_2 = lambda *args: pytest.fail("changed units")
    meta = units.screen_units_metadata(sap)
    assert meta == {"result_units": None, "model_present_units": SCREEN}

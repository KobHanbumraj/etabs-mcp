"""Regressions found while building a small test model through the tools (2026-12-06)."""

from __future__ import annotations

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client import guards
from etabs_mcp.tools import analysis, model, query
from etabs_mcp.tools import session as session_tools


def _ok(*outputs):
    return [*outputs, 0]


class _Units:
    model_file = r"C:\models\play.EDB"

    def GetPresentUnits(self):
        return 6

    def SetPresentUnits(self, units):
        return 0

    def GetModelFilename(self, include_path=True):
        return self.model_file


@pytest.fixture
def use_model(monkeypatch):
    def install(m):
        monkeypatch.setattr(com, "sap_model", lambda: m)
        monkeypatch.setattr(guards, "require_unlocked", lambda _m: None)
        return m

    return install


# --- 1. add_load_pattern: case-insensitive duplicate ------------------------------------


class FakeLoadPatterns:
    def __init__(self, names):
        self.names = list(names)
        self.added: list[str] = []

    def GetNameList(self):
        return _ok(len(self.names), tuple(self.names))

    def Add(self, name, *_args):
        self.added.append(name)
        return 0


class FakePatternModel(_Units):
    def __init__(self):
        self.LoadPatterns = FakeLoadPatterns(["Dead", "Live"])


def test_add_load_pattern_duplicate_name_is_explained(use_model):
    m = use_model(FakePatternModel())
    with pytest.raises(com.EtabsError, match="'Dead' already exists"):
        model.add_load_pattern("DEAD", "dead")
    assert m.LoadPatterns.added == []


def test_add_load_pattern_new_name_still_adds(use_model):
    m = use_model(FakePatternModel())
    assert model.add_load_pattern("SDL", "superdead")["load_pattern"] == "SDL"
    assert m.LoadPatterns.added == ["SDL"]


# --- 2./3. save_model: missing folder, reported path ------------------------------------


class FakeFile:
    def __init__(self, owner):
        self.owner = owner
        self.saved: list[str] = []

    def Save(self, path=""):
        self.saved.append(path)
        if path:
            # ETABS reports the .$et sidecar right after a save-as.
            self.owner.model_file = path[:-4] + ".$et"
        return 0


class FakeSaveModel(_Units):
    def __init__(self):
        self.File = FakeFile(self)

    def GetModelFilepath(self):
        return ""


def test_save_model_missing_folder_is_explained(use_model, tmp_path):
    m = use_model(FakeSaveModel())
    with pytest.raises(com.EtabsError, match="Folder does not exist"):
        session_tools.save_model(str(tmp_path / "nope" / "a.EDB"))
    assert m.File.saved == []


def test_save_model_reports_edb_not_dollar_et(use_model, tmp_path):
    use_model(FakeSaveModel())
    target = tmp_path / "play1.EDB"
    target.write_bytes(b"")  # ETABS writes it; the resolver checks it exists
    res = session_tools.save_model(str(target), overwrite=True)
    assert res["saved"].lower().endswith(".edb")


# --- 4. list_objects: unknown story, points on a story ----------------------------------


class FakeStory:
    def GetStories_2(self):
        names = ("Story1", "Story2")
        return _ok(0.0, 2, names, (3.2, 6.4), (3.2, 3.2), (False, True), ("", ""), (), (), ())


class FakePointObj:
    def GetNameList(self):
        return _ok(3, ("1", "2", "3"))

    def GetNameListOnStory(self, story):
        return _ok(1, ("1",)) if story == "Base" else _ok(0, ())

    def GetCoordCartesian(self, name):
        return _ok(0.0, 0.0, 0.0)


class FakeQueryModel(_Units):
    def __init__(self):
        self.Story = FakeStory()
        self.PointObj = FakePointObj()


def test_list_objects_unknown_story_raises(use_model):
    use_model(FakeQueryModel())
    with pytest.raises(com.EtabsError, match="Unknown story 'Roof'.*Base, Story1, Story2"):
        query.list_objects("points", story="Roof")


def test_list_objects_points_filtered_by_story_case_insensitive(use_model):
    use_model(FakeQueryModel())
    res = query.list_objects("points", story="base")
    assert [p["name"] for p in res["items"]] == ["1"]


# --- 5. get_results(modal) honours limit/offset -----------------------------------------


class FakeModalResults:
    class Setup:
        def DeselectAllCasesAndCombosForOutput(self):
            return 0

        def SetCaseSelectedForOutput(self, name, selected=True):
            return 0

        def GetCaseSelectedForOutput(self, name, *args):
            return [False, 0]

        def GetComboSelectedForOutput(self, name, *args):
            return [False, 0]

        def SetComboSelectedForOutput(self, name, selected=True):
            return 0

    def __init__(self):
        self.Setup = self.Setup()

    def ModalPeriod(self):
        n = 5
        modes = tuple(float(i) for i in range(1, n + 1))
        return _ok(n, ("Modal",) * n, ("Mode",) * n, modes, modes, modes, modes, modes)

    def ModalParticipatingMassRatios(self):
        n = 5
        z = (0.0,) * n
        # n, case, step type, step num, period, then UX..SumRZ (12 arrays)
        return _ok(n, ("Modal",) * n, ("Mode",) * n, z, z, *([z] * 12))


class FakeModalModel(_Units):
    def __init__(self):
        self.Results = FakeModalResults()

        class _Names:
            def GetNameList(self_inner):
                return _ok(1, ("Modal",))

        self.LoadCases = _Names()
        self.RespCombo = type("RC", (), {"GetNameList": lambda self_: _ok(0, ())})()


def test_modal_results_are_paged(use_model):
    use_model(FakeModalModel())
    res = analysis.get_results("modal", limit=2, offset=1)
    assert [r["mode"] for r in res["items"]] == [2.0, 3.0]
    assert res["total"] == 5

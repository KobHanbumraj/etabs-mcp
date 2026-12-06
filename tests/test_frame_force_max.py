"""get_results(kind="frame_force_max"): server-side ranking of the most loaded frames."""

from __future__ import annotations

import pytest

from etabs_mcp import com
from etabs_mcp.tools import analysis

COLUMN, BEAM = 1, 2


def _ok(*outputs):
    return [*outputs, 0]


class _Names:
    def __init__(self, names):
        self.names = list(names)

    def GetNameList(self, *args):
        return _ok(len(self.names), tuple(self.names))


class FakeSetup:
    def __init__(self):
        self.selected = {"DEAD"}  # engineer's own output selection

    def DeselectAllCasesAndCombosForOutput(self):
        self.selected = set()
        return 0

    def SetCaseSelectedForOutput(self, name, selected=True):
        if name not in ("DEAD", "LIVE"):
            return 1
        self.selected.add(name)
        return 0

    def SetComboSelectedForOutput(self, name, selected=True):
        if name != "ULS":
            return 1
        self.selected.add(name)
        return 0

    def GetCaseSelectedForOutput(self, name, *args):
        return [name in self.selected, 0]

    def GetComboSelectedForOutput(self, name, *args):
        return [name in self.selected, 0]


class FakeResults:
    """Each frame has stations 0 and L; values are (P, V2, V3, T, M2, M3) per station."""

    def __init__(self, setup, forces):
        self.Setup = setup
        self.forces = forces  # name -> list of (station, case, step_type, (p, v2, v3, t, m2, m3))
        self.calls: list[str] = []

    def FrameForce(self, name, item_type):
        self.calls.append(name)
        rows = self.forces.get(name, [])
        n = len(rows)
        col = lambda i: tuple(row[3][i] for row in rows)  # noqa: E731
        return _ok(
            n,
            tuple([name] * n),
            tuple(row[0] for row in rows),
            tuple([name] * n),
            tuple(row[0] for row in rows),
            tuple(row[1] for row in rows),
            tuple(row[2] for row in rows),
            tuple([0.0] * n),
            col(0), col(1), col(2), col(3), col(4), col(5),
        )


class FakeFrameObj:
    def __init__(self, frames, orientations):
        self.frames = frames  # list of (name, section, story)
        self.orientations = orientations

    def GetAllFrames(self):
        names = tuple(f[0] for f in self.frames)
        n = len(names)
        z = tuple([0.0] * n)
        return _ok(n, names, tuple(f[1] for f in self.frames), tuple(f[2] for f in self.frames),
                   names, names, z, z, z, z, z, z, z, tuple([0] * n))

    def GetDesignOrientation(self, name):
        code = self.orientations.get(name)
        if code is None:
            return [0, 1]
        return [code, 0]


class FakeStory:
    def GetStories_2(self):
        return _ok(0.0, 2, ("1F", "2F"))


def _f(m3, v2=0.0, p=0.0):
    return (p, v2, 0.0, 0.0, 0.0, m3)


class FakeModel:
    def __init__(self):
        self.setup = FakeSetup()
        self.Results = FakeResults(
            self.setup,
            {
                "B1": [(0.0, "ULS", "", _f(-120.0, v2=80.0)), (6.0, "ULS", "", _f(60.0, v2=-95.0))],
                "B2": [(0.0, "ULS", "", _f(-250.0, v2=40.0)), (8.0, "ULS", "", _f(110.0, v2=-30.0))],
                "B3": [(0.0, "ULS", "", _f(90.0, v2=120.0))],
                "C1": [(0.0, "ULS", "", _f(30.0, p=-2000.0))],
                "B4": [],  # no results (e.g. not analysed)
            },
        )
        self.FrameObj = FakeFrameObj(
            [("B1", "B30x60", "2F"), ("B2", "B40x80", "2F"), ("B3", "B30x60", "1F"),
             ("C1", "C50x50", "2F"), ("B4", "B30x60", "2F"), ("X1", "B30x60", "2F")],
            {"B1": BEAM, "B2": BEAM, "B3": BEAM, "C1": COLUMN, "B4": BEAM},  # X1 unreadable
        )
        self.Story = FakeStory()
        self.LoadCases = _Names(["DEAD", "LIVE"])
        self.RespCombo = _Names(["ULS"])

    def GetPresentUnits(self):
        return 6

    def SetPresentUnits(self, units):
        return 0

    def GetModelFilename(self, include_path=True):
        return r"C:\models\reference.EDB"


@pytest.fixture
def model(monkeypatch):
    m = FakeModel()
    monkeypatch.setattr(com, "sap_model", lambda: m)
    return m


def test_ranks_beams_by_m3_with_case_and_station(model):
    res = analysis.get_results("frame_force_max", combinations=["ULS"], limit=2)
    assert res["kind"] == "frame_force_max"
    assert [r["frame"] for r in res["items"]] == ["B2", "B1"]
    top = res["items"][0]
    assert top["rank"] == 1
    assert top["section"] == "B40x80" and top["story"] == "2F"
    assert top["m3"] == {"value": -250.0, "case": "ULS", "step_type": "", "station_m": 0.0}
    assert res["total"] == 3 and res["next_offset"] == 2
    assert "C1" not in model.Results.calls  # columns filtered before reading results


def test_reports_frames_without_results_and_unknown_orientation(model):
    res = analysis.get_results("frame_force_max", combinations=["ULS"])
    assert res["frames_checked"] == 4
    assert res["frames_without_results"] == 1
    assert res["frames_without_results_sample"] == ["B4"]
    assert res["orientation_unknown"] == 1
    assert res["orientation_unknown_sample"] == ["X1"]


def test_sort_by_shear_and_story_filter(model):
    res = analysis.get_results("frame_force_max", combinations=["ULS"], sort_by="v2")
    assert [r["frame"] for r in res["items"]] == ["B3", "B1", "B2"]
    assert res["items"][1]["v2"]["value"] == -95.0
    one = analysis.get_results("frame_force_max", combinations=["ULS"], story="1f")
    assert [r["frame"] for r in one["items"]] == ["B3"]
    assert one["story"] == "1F"


def test_columns_and_explicit_names(model):
    cols = analysis.get_results("frame_force_max", combinations=["ULS"], member_type="column", sort_by="p")
    assert [r["frame"] for r in cols["items"]] == ["C1"]
    named = analysis.get_results("frame_force_max", combinations=["ULS"], names=["C1", "B3"], story="2F")
    assert sorted(r["frame"] for r in named["items"]) == ["B3", "C1"]  # names ignore story/member_type
    assert named["member_type"] == "names given"


def test_rounds_solver_noise_and_breaks_ties_by_name(model):
    model.FrameObj.frames = [("14", "B", "2F"), ("11", "B", "2F"), ("2", "B", "2F")]
    model.FrameObj.orientations = {"14": BEAM, "11": BEAM, "2": BEAM}
    noisy = (0.0, 55.540494139799016, -1.6868323612174554e-14, -1.9e-14, -1.68e-14, -48.82103240453224)
    model.Results.forces = {
        "14": [(0.1750000001, "ULS", "", noisy)],
        "11": [(4.825, "ULS", "", tuple(-v if i == 1 else v for i, v in enumerate(noisy[:5])) + (-48.821032404532154,))],
        "2": [(0.0, "ULS", "", _f(-10.0))],
    }
    res = analysis.get_results("frame_force_max", combinations=["ULS"])
    assert [r["frame"] for r in res["items"]] == ["11", "14", "2"]  # tie on m3 -> name order
    top = res["items"][1]
    assert top["m3"]["value"] == -48.821 and top["v2"]["value"] == 55.5405
    assert top["v3"]["value"] == 0.0 and str(top["t"]["value"]) == "0.0"  # no -0.0
    assert top["m3"]["station_m"] == 0.175


def test_errors_and_selection_restored(model):
    with pytest.raises(com.EtabsError, match="Unknown frame name"):
        analysis.get_results("frame_force_max", combinations=["ULS"], names=["NOPE"])
    with pytest.raises(com.EtabsError, match="Unknown story"):
        analysis.get_results("frame_force_max", combinations=["ULS"], story="9F")
    with pytest.raises(com.EtabsError, match="No brace frames"):
        analysis.get_results("frame_force_max", combinations=["ULS"], member_type="brace")
    with pytest.raises(com.EtabsError, match="No results for the selected frames"):
        analysis.get_results("frame_force_max", combinations=["ULS"], names=["B4"])
    analysis.get_results("frame_force_max", combinations=["ULS"])
    assert model.setup.selected == {"DEAD"}

"""configure_lateral_and_mass auto seismic (ASCE 7-16) fixes from the live test (2026-12-06):
wrong nDir order, TopZ/BottomZ sent as 0 (base shear 0), Ct type as raw int, no read-back."""

from __future__ import annotations

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client import guards
from etabs_mcp.tools import lateral

STORIES = (["Story1", "Story2", "Roof"], [3.5, 7.0, 10.5])


class FakeAutoSeismic:
    def __init__(self, readback_override: dict | None = None):
        self.stored: dict[str, list] = {}
        self.set_calls: list[tuple] = []
        self.override = readback_override or {}

    def SetASCE716_1(self, name, ndir, *rest):
        self.set_calls.append((name, list(ndir), *rest))
        self.stored[name] = [list(ndir), *rest]
        return [list(ndir), 0]

    def GetASCE716_1(self, name, *_placeholders):
        values = list(self.stored[name])
        for index, value in self.override.items():
            values[index] = value
        return [*values, 0]


class FakeLoadPatterns:
    def __init__(self, auto: FakeAutoSeismic):
        self.names = ["Dead", "Live"]
        self.AutoSeismic = auto
        self.added: list[str] = []

    def GetNameList(self):
        return [len(self.names), tuple(self.names), 0]

    def Add(self, name, kind, sw, add_case):
        self.names.append(name)
        self.added.append(name)
        return 0


class FakeStory:
    def __init__(self, names, elevations):
        self.names, self.elevations = names, elevations

    def GetStories_2(self):
        n = len(self.names)
        return [0.0, n, tuple(self.names), tuple(self.elevations), (3.5,) * n, (), (), (), (), (), 0]


class FakeAnalyze:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.flags: dict[str, bool] = {}

    def SetRunCaseFlag(self, name, flag, all_cases):
        if self.fail:
            return 1
        self.flags[name] = flag
        return 0


class FakeModel:
    def __init__(self, auto: FakeAutoSeismic | None = None, stories=STORIES, analyze_fails: bool = False):
        self.auto = auto or FakeAutoSeismic()
        self.LoadPatterns = FakeLoadPatterns(self.auto)
        self.Story = FakeStory(*stories)
        self.Analyze = FakeAnalyze(analyze_fails)
        self.DatabaseTables = object()

    def GetPresentUnits(self):
        return 6

    def SetPresentUnits(self, units):
        return 0

    def GetModelFilename(self, include_path=True):
        return r"C:\models\seismic.EDB"


@pytest.fixture
def use_model(monkeypatch):
    def install(m):
        monkeypatch.setattr(com, "sap_model", lambda: m)
        monkeypatch.setattr(guards, "require_unlocked", lambda _m: None)
        return m

    return install


def _seismic(**kw):
    return lateral.AutoSeismicASCE716Spec(pattern_name=kw.pop("pattern_name", "EQX"), **kw)


def test_direction_index_follows_chm_order():
    assert lateral._DIR_INDEX == {"X": 0, "Y": 1, "X+ecc": 2, "Y+ecc": 3, "X-ecc": 4, "Y-ecc": 5}


@pytest.mark.parametrize(
    ("directions", "expected"),
    [
        (["X"], [True, False, False, False, False, False]),
        (["Y"], [False, True, False, False, False, False]),
        (["X+ecc", "X-ecc"], [False, False, True, False, True, False]),
        (["Y+ecc", "Y-ecc"], [False, False, False, True, False, True]),
    ],
)
def test_directions_and_story_range_are_sent_and_read_back(use_model, directions, expected):
    m = use_model(FakeModel())
    res = lateral.configure_lateral_and_mass(auto_seismic=[_seismic(directions=directions)])
    name, ndir, _ecc, _period, ct, _user_t, user_z, top_z, bottom_z, *_ = m.auto.set_calls[0]
    assert ndir == expected
    assert ct == 1 and user_z is False  # concrete_mf by default
    assert (top_z, bottom_z) == (10.5, 0.0)
    assert res["outcome"] == "SUCCESS" and res["done"] == ["auto_seismic"]
    row = res["auto_seismic"][0]
    assert row["top_story"] == "Roof" and row["bottom_story"] == "Base"
    assert row["top_z_m"] == 10.5 and row["directions"] == directions
    assert m.LoadPatterns.added == ["EQX"]


@pytest.mark.parametrize(("ct_type", "index"), [("steel_mf", 0), ("concrete_mf", 1), ("ebf", 2), ("other", 3)])
def test_ct_type_names_map_to_api_index(use_model, ct_type, index):
    m = use_model(FakeModel())
    lateral.configure_lateral_and_mass(auto_seismic=[_seismic(ct_type=ct_type)])
    assert m.auto.set_calls[0][4] == index


def test_ct_type_rejects_raw_int():
    with pytest.raises(ValueError):
        _seismic(ct_type=1)


def test_named_stories_are_case_insensitive(use_model):
    m = use_model(FakeModel())
    res = lateral.configure_lateral_and_mass(auto_seismic=[_seismic(top_story="story2", bottom_story="STORY1")])
    assert m.auto.set_calls[0][7:9] == (7.0, 3.5)
    assert res["auto_seismic"][0]["top_story"] == "Story2"
    assert res["auto_seismic"][0]["bottom_story"] == "Story1"


def test_unknown_story_fails_before_any_write(use_model):
    m = use_model(FakeModel())
    with pytest.raises(com.EtabsError, match="Unknown story 'Penthouse'"):
        lateral.configure_lateral_and_mass(
            auto_seismic=[_seismic(), _seismic(pattern_name="EQY", top_story="Penthouse")],
            run_case_flags={"Modal": True},
        )
    assert m.auto.set_calls == [] and m.LoadPatterns.added == [] and m.Analyze.flags == {}


def test_top_not_above_bottom_fails(use_model):
    use_model(FakeModel())
    with pytest.raises(com.EtabsError, match="must be above"):
        lateral.configure_lateral_and_mass(auto_seismic=[_seismic(top_story="Story1", bottom_story="Story2")])


def test_model_without_stories_fails(use_model):
    use_model(FakeModel(stories=([], [])))
    with pytest.raises(com.EtabsError, match="no stories above Base"):
        lateral.configure_lateral_and_mass(auto_seismic=[_seismic()])


def test_readback_mismatch_raises_when_nothing_else_was_written(use_model):
    use_model(FakeModel(FakeAutoSeismic({6: 0.0})))  # ETABS reads back TopZ = 0
    with pytest.raises(com.EtabsError, match=r"reads back other values: TopZ 0 != 10.5"):
        lateral.configure_lateral_and_mass(auto_seismic=[_seismic()])


def test_second_pattern_failure_is_partial(use_model):
    auto = FakeAutoSeismic()
    real_get = auto.GetASCE716_1

    def get(name, *rest):
        result = real_get(name, *rest)
        if name == "EQY":
            result[3] = 0  # CtType read back wrong
        return result

    auto.GetASCE716_1 = get
    use_model(FakeModel(auto))
    res = lateral.configure_lateral_and_mass(
        auto_seismic=[_seismic(), _seismic(pattern_name="EQY", directions=["Y"])], run_case_flags={"EQX": True}
    )
    assert res["outcome"] == "PARTIAL"
    assert res["done"] == [] and res["failed_section"] == "auto_seismic"
    assert [row["pattern"] for row in res["auto_seismic"]] == ["EQX"]
    assert "CtType 0 != 1" in res["error"]
    assert "run_case_flags" not in res


def test_later_section_failure_is_partial(use_model):
    use_model(FakeModel(analyze_fails=True))
    res = lateral.configure_lateral_and_mass(auto_seismic=[_seismic()], run_case_flags={"EQX": True})
    assert res["outcome"] == "PARTIAL"
    assert res["done"] == ["auto_seismic"] and res["failed_section"] == "run_case_flags"
    assert "SetRunCaseFlag(EQX)" in res["error"]

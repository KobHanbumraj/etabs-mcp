"""Track 2 regression tests: design summary coverage, audit load assignments, output-selection restore.

No ETABS needed: small in-memory fakes stand in for SapModel. Return values follow the
ETABS 22.7.0 OAPI as comtypes marshals it ([out values..., return code]); signatures were
checked against comtypes.gen.ETABSv1 (GetDesignOrientation, GetTypeOAPI_1, *.GetLoads,
StaticNonlinearStaged.GetStageDefinitions_2/GetStageData_2, Get*SelectedForOutput,
DesignConcreteSlab.GetSummaryResultsFlexureAndShear, GetModelFilename).
"""

from __future__ import annotations

import pytest

from etabs_mcp import com
from etabs_mcp.tools import analysis, audit, design
from etabs_mcp.tools.audit import _audit_data

MODEL_FILE = r"C:\models\reference.EDB"
COLUMN, BEAM, BRACE = 1, 2, 3


class _Units:
    def GetPresentUnits(self):
        return 6

    def SetPresentUnits(self, units):
        return 0

    def GetModelFilename(self, include_path=True):
        return MODEL_FILE


# --------------------------------------------------------------------------- design fakes

_BEAM_STR_IDX = {3, 8, 13, 18, 20, 22, 23}
_JOINT_STR_IDX = {2, 4, 6, 8, 10, 11}


def _summary(name: str, n: int, n_outputs: int, str_idx: set[int], error: str = "", warning: str = "") -> list:
    out: list = [n, tuple([name] * n)]
    for i in range(2, n_outputs):
        if i == n_outputs - 2:
            out.append(tuple([error] * n))
        elif i == n_outputs - 1:
            out.append(tuple([warning] * n))
        elif i in str_idx:
            out.append(tuple(["ULS1"] * n))
        else:
            out.append(tuple([0.0001 * (i + 1)] * n))
    return out + [0]


def beam_ok(name, n=2, **kw):
    return _summary(name, n, 24, _BEAM_STR_IDX, **kw)


def joint_ok(name, n=1, **kw):
    return _summary(name, n, 12, _JOINT_STR_IDX, **kw)


class FakeDesignConcrete:
    def __init__(self, results: dict):
        self.results = results  # frame -> result list | int (bare return code) | Exception
        self.calls: list[tuple] = []

    def GetCode(self):
        return ["ACI 318-19", 0]

    def GetResultsAvailable(self):
        return True

    def _read(self, method, name, *args, **kwargs):
        self.calls.append((method, name, args, kwargs))
        res = self.results[name]
        if isinstance(res, Exception):
            raise res
        return res

    def GetSummaryResultsBeam_2(self, name, *args, **kwargs):
        return self._read("beam", name, *args, **kwargs)

    def GetSummaryResultsColumn(self, name, *args, **kwargs):
        return self._read("column", name, *args, **kwargs)

    def GetSummaryResultsJoint(self, name, *args, **kwargs):
        return self._read("joint", name, *args, **kwargs)


class FakeDesignFrameObj:
    def __init__(self, names, orientations):
        self.names = list(names)
        self.orientations = orientations  # name -> int | Exception | ("rc", code)

    def GetNameList(self):
        return [len(self.names), tuple(self.names), 0]

    def GetDesignOrientation(self, name, *args):
        o = self.orientations.get(name)
        if isinstance(o, Exception):
            raise o
        if isinstance(o, tuple):
            return [0, o[1]]
        return [o, 0]


class FakeFrameObjNoOrientation:
    """A FrameObj without GetDesignOrientation (old typelib / mock)."""

    def __init__(self, names):
        self.names = list(names)

    def GetNameList(self):
        return [len(self.names), tuple(self.names), 0]


class FakeSlabDesign:
    def __init__(self, statuses):
        self.statuses = list(statuses)

    def GetSummaryResultsFlexureAndShear(self):
        n = len(self.statuses)

        def s(v):
            return tuple([v] * n)

        return [
            s("1F"),
            tuple(f"CSA{i}" for i in range(n)),
            s("1"),
            s("Start"),
            s("ULS1"),
            s(12.0),
            s(0.0003),
            s("ULS1"),
            s(-8.0),
            s(0.0002),
            s("ULS1"),
            s(30.0),
            s(0.0),
            tuple(self.statuses),
            s("A"),
            0,
        ]


class FakeDesignModel(_Units):
    def __init__(self, frame_obj=None, results=None, slab_statuses=()):
        self.FrameObj = frame_obj
        self.DesignConcrete = FakeDesignConcrete(results or {})
        self.DesignConcreteSlab = FakeSlabDesign(slab_statuses)


@pytest.fixture
def use_model(monkeypatch):
    def install(model):
        monkeypatch.setattr(com, "sap_model", lambda: model)
        return model

    return install


# --------------------------------------------------------------------------- 2.1 design summary


def test_slab_review_statuses_survive_only_errors(use_model):
    use_model(FakeDesignModel(slab_statuses=["OK", "No Messages", "", "TEST_REVIEW", "O/S", " passed "]))

    full = design.get_design_summary("slab")
    assert full["total"] == 6
    assert full["status_review_rows"] == 2
    assert full["model_file"] == MODEL_FILE
    assert full["coverage"] is None
    by_status = {row["status"]: row for row in full["items"]}
    assert by_status["TEST_REVIEW"]["needs_review"] is True
    assert by_status["O/S"]["needs_review"] is True
    assert by_status["OK"]["needs_review"] is False
    assert by_status["No Messages"]["needs_review"] is False
    assert by_status[""]["needs_review"] is False
    assert by_status[" passed "]["needs_review"] is False  # raw status kept untouched

    only = design.get_design_summary("slab", only_errors=True)
    assert sorted(row["status"] for row in only["items"]) == ["O/S", "TEST_REVIEW"]
    assert only["status_review_rows"] == 2
    for key in ("code", "member_type", "error_rows", "warning_rows", "total", "offset", "next_offset", "items"):
        assert key in only


def test_beam_whole_model_reports_wrong_type_and_failed_members(use_model):
    frames = FakeDesignFrameObj(
        ["B_OK", "C1", "B_BAD"],
        {"B_OK": BEAM, "C1": COLUMN, "B_BAD": BEAM},
    )
    m = use_model(FakeDesignModel(frames, {"B_OK": beam_ok("B_OK"), "C1": beam_ok("C1"), "B_BAD": [0] * 24 + [1]}))

    res = design.get_design_summary("beam")
    cov = res["coverage"]
    assert cov["mode"] == "whole_model"
    assert cov["checked_members"] == 3
    assert cov["expected_members"] == 2
    assert cov["succeeded_members"] == 1
    assert cov["wrong_type_members"] == 1
    assert cov["wrong_type_by_orientation"] == {"column": 1}
    assert "wrong_type" not in cov
    assert cov["failed_members"] == 1
    assert cov["failed"][0]["member"] == "B_BAD"
    assert cov["failed"][0]["return_code"] == 1
    assert "B_BAD" in cov["failed"][0]["error"]
    assert cov["complete"] is False
    assert cov["orientation_source"] == "GetDesignOrientation"
    assert {row["frame"] for row in res["items"]} == {"B_OK"}
    assert res["total"] == 2
    assert res["model_file"] == MODEL_FILE
    assert res["items"][0]["top_area_cm2"] == pytest.approx(round(0.0005 * 10_000, 3))

    # The column is never queried; ItemType goes by keyword (positional would land in NumberItems).
    called = [c[1] for c in m.DesignConcrete.calls]
    assert called == ["B_OK", "B_BAD"]
    assert all(c[2] == () and c[3] == {"ItemType": 0} for c in m.DesignConcrete.calls)


def test_beam_empty_result_and_exception_are_accounted(use_model):
    frames = FakeDesignFrameObj(["B_OK", "B_EMPTY", "B_EXC", "B_RC"], {n: BEAM for n in ("B_OK", "B_EMPTY", "B_EXC", "B_RC")})
    use_model(
        FakeDesignModel(
            frames,
            {
                "B_OK": beam_ok("B_OK", n=1),
                "B_EMPTY": [0] + [()] * 23 + [0],
                "B_EXC": RuntimeError("COM boom"),
                "B_RC": 3,  # bare return code, no arrays
            },
        )
    )
    cov = design.get_design_summary("beam")["coverage"]
    assert cov["expected_members"] == 4
    assert cov["succeeded_members"] == 1
    assert cov["empty_result"] == ["B_EMPTY"]
    failed = {f["member"]: f for f in cov["failed"]}
    assert set(failed) == {"B_EXC", "B_RC"}
    assert "COM boom" in failed["B_EXC"]["error"]
    assert failed["B_RC"]["return_code"] == 3
    assert cov["succeeded_members"] + cov["empty_result_members"] + cov["failed_members"] == cov["expected_members"]
    assert cov["complete"] is False


def test_orientation_unavailable_reads_everything_and_reports_failures(use_model):
    use_model(
        FakeDesignModel(
            FakeFrameObjNoOrientation(["B1", "C1"]),
            {"B1": beam_ok("B1"), "C1": [0] * 24 + [1]},
        )
    )
    cov = design.get_design_summary("beam")["coverage"]
    assert cov["orientation_source"] == "unavailable"
    assert cov["wrong_type_members"] == 0
    assert cov["succeeded_members"] == 1
    assert [f["member"] for f in cov["failed"]] == ["C1"]
    assert cov["failed"][0]["orientation"] == "unknown"


def test_orientation_partial_when_some_frames_unreadable(use_model):
    frames = FakeDesignFrameObj(["B1", "B2", "B3"], {"B1": BEAM, "B2": ("rc", 1), "B3": RuntimeError("x")})
    use_model(FakeDesignModel(frames, {n: beam_ok(n) for n in ("B1", "B2", "B3")}))
    cov = design.get_design_summary("beam")["coverage"]
    assert cov["orientation_source"] == "partial"
    assert cov["succeeded_members"] == 3
    assert cov["complete"] is True


def test_joint_reads_columns_only(use_model):
    # Live ETABS 22.7.0 (2026-12-06): beams return empty joint results, so they are wrong type.
    frames = FakeDesignFrameObj(["C1", "B1", "BR1"], {"C1": COLUMN, "B1": BEAM, "BR1": BRACE})
    m = use_model(FakeDesignModel(frames, {"C1": joint_ok("C1"), "B1": [0] + [()] * 11 + [0], "BR1": joint_ok("BR1")}))
    res = design.get_design_summary("joint")
    cov = res["coverage"]
    assert [c[1] for c in m.DesignConcrete.calls] == ["C1"]
    assert cov["wrong_type_by_orientation"] == {"beam": 1, "brace": 1}
    assert cov["expected_members"] == 1
    assert cov["succeeded_members"] == 1
    assert cov["empty_result"] == []
    assert {row["frame"] for row in res["items"]} == {"C1"}


def test_coverage_lists_are_capped_but_counts_are_exact(use_model):
    names = [f"B{i}" for i in range(60)] + [f"C{i}" for i in range(55)]
    orient = {n: (BEAM if n.startswith("B") else COLUMN) for n in names}
    use_model(FakeDesignModel(FakeDesignFrameObj(names, orient), {n: [0] * 24 + [2] for n in names}))
    cov = design.get_design_summary("beam")["coverage"]
    assert cov["failed_members"] == 60
    assert len(cov["failed"]) == 50 and cov["failed_truncated"] is True
    assert cov["wrong_type_members"] == 55
    assert cov["wrong_type_by_orientation"] == {"column": 55}
    assert cov["empty_result_truncated"] is False


def test_explicit_frame_names_still_raise_on_api_failure(use_model):
    use_model(FakeDesignModel(FakeDesignFrameObj([], {}), {"B_BAD": [0] * 24 + [1], "B1": beam_ok("B1")}))
    with pytest.raises(com.EtabsError, match=r"GetSummaryResultsBeam_2\(B_BAD\)"):
        design.get_design_summary("beam", frame_names=["B1", "B_BAD"])

    ok = design.get_design_summary("beam", frame_names=["B1"])
    assert ok["coverage"]["mode"] == "explicit"
    assert ok["coverage"]["orientation_source"] == "not_checked"
    assert ok["coverage"]["succeeded_members"] == 1


def test_column_rows_keep_existing_keys(use_model):
    frames = FakeDesignFrameObj(["C1"], {"C1": COLUMN})
    col = [1, ("C1",), (1,), (0.0,), ("ULS1",), (0.002,), (0.8,), ("ULS1",), (0.0001,), ("ULS1",), (0.0001,), ("",), ("w",), 0]
    use_model(FakeDesignModel(frames, {"C1": col}))
    res = design.get_design_summary("column", only_errors=True)
    assert res["warning_rows"] == 1
    assert res["status_review_rows"] == 0
    row = res["items"][0]
    assert row["pmm_ratio"] == 0.8 and row["pmm_area_cm2"] == 20.0


PIER_TABLE = "Shear Wall Pier Design Summary - ACI 318-19"
# Header and first row as exported live from ETABS 22.7.0 (scratch model, 2026-12-06).
PIER_FIELDS = (
    "Story,Pier,Station,DesignType,EdgeBar,EndBar,BarSpacing,ReinfPcent,CurrPcent,PierLeg,LegX1,LegY1,"
    "LegX2,LegY2,Length,Thickness,ShearAv,StrCompLft,StrCompRt,StrLimitLft,StrLimitRt,CDepthLeft,"
    "CLimitLeft,CDepthRight,CLimitRight,BZoneL,BZoneR,WarnMsg,ErrMsg"
).split(",")
PIER_ROW = (
    "Roof,P1,Top,Uniform,18,18,0.25,0.25,0.88,Top Leg 1,5.5,5,5.5,7.5,2.5,0.25,0.00063,846.37,301.57,"
    "5600,5600,,,,,,,No Message,No Message"
).split(",")


class FakeTables:
    def __init__(self, keys, tables=None):
        self.keys = tuple(keys)
        self.tables = tables or {}
        self.read: list[str] = []

    def GetAvailableTables(self):
        return [len(self.keys), self.keys, self.keys, tuple([0] * len(self.keys)), 0]

    def GetTableForDisplayArray(self, key, groups, field_list):
        self.read.append(key)
        if key not in self.tables:
            return [(), 0, (), 0, (), 1]
        fields, rows = self.tables[key]
        return [tuple(fields), 1, tuple(fields), len(rows), tuple(v for r in rows for v in r), 0]


class FakeShearWall:
    """Any call fails the test: these OAPI calls hung ETABS or crashed the server live."""

    def __getattr__(self, name):
        raise AssertionError(f"DesignShearWall.{name} must not be called")


@pytest.mark.parametrize("kind", ["pier", "spandrel"])
def test_wall_summary_without_design_tables_fails_fast(use_model, kind):
    m = use_model(FakeDesignModel())
    m.DatabaseTables = FakeTables(["Story Definitions", "Pier Section Properties", "Pier Forces"])
    m.DesignShearWall = FakeShearWall()
    with pytest.raises(com.EtabsError, match=f"No shear wall {kind} design results"):
        design.get_design_summary(kind)
    assert m.DatabaseTables.read == []


def test_pier_summary_reads_design_table_not_oapi(use_model):
    m = use_model(FakeDesignModel())
    m.DatabaseTables = FakeTables(
        ["Pier Forces", "Design Forces - Piers", PIER_TABLE], {PIER_TABLE: (PIER_FIELDS, [PIER_ROW, PIER_ROW])}
    )
    m.DesignShearWall = FakeShearWall()
    res = design.get_design_summary("pier", only_errors=True)
    assert m.DatabaseTables.read == [PIER_TABLE]
    assert res["source_table"] == PIER_TABLE
    assert res["total"] == 0  # 'No Message' is not a warning or error
    assert res["error_rows"] == 0 and res["warning_rows"] == 0

    row = design.get_design_summary("pier")["items"][0]
    assert row["story"] == "Roof" and row["pier"] == "P1" and row["pier_leg"] == "Top Leg 1"
    assert row["edge_bar"] == "18" and row["reinf_percent"] == 0.25 and row["current_percent"] == 0.88
    assert row["shear_av_m2_per_m"] == 0.00063 and row["shear_av_cm2_per_m"] == 6.3
    assert row["stress_limit_left_kn_m2"] == 5600.0
    assert row["c_depth_left_m"] is None and row["warning"] == "" and row["error"] == ""
    assert "leg_x1" not in row and "LegX1" not in row


def test_pier_summary_counts_real_errors(use_model):
    bad = list(PIER_ROW)
    bad[-1] = "Demand/capacity ratio exceeds limit"
    m = use_model(FakeDesignModel())
    m.DatabaseTables = FakeTables([PIER_TABLE], {PIER_TABLE: (PIER_FIELDS, [PIER_ROW, bad])})
    m.DesignShearWall = FakeShearWall()
    res = design.get_design_summary("pier", only_errors=True)
    assert res["error_rows"] == 1 and res["total"] == 1
    assert res["items"][0]["error"] == "Demand/capacity ratio exceeds limit"


def test_wall_summary_prefers_aci_318_19_table_and_keeps_unknown_fields(use_model):
    other = "Shear Wall Spandrel Design Summary - ACI 318-14"
    table = "Shear Wall Spandrel Design Summary - ACI 318-19"
    m = use_model(FakeDesignModel())
    m.DatabaseTables = FakeTables(
        ["Spandrel Label Definitions", other, table],
        {table: (["Story", "Spandrel", "AsTop", "WarnMsg"], [["L2", "S1", "0.0004", "No Message"]])},
    )
    m.DesignShearWall = FakeShearWall()
    res = design.get_design_summary("spandrel")
    assert res["source_table"] == table
    assert res["items"] == [{"story": "L2", "spandrel": "S1", "as_top": 0.0004, "warning": ""}]


def test_pier_summary_tries_default_table_when_table_list_is_unreadable(use_model):
    class BrokenListTables(FakeTables):
        def GetAvailableTables(self):
            raise RuntimeError("no tables API")

    m = use_model(FakeDesignModel())
    m.DatabaseTables = BrokenListTables([], {PIER_TABLE: (PIER_FIELDS, [PIER_ROW])})
    m.DesignShearWall = FakeShearWall()
    res = design.get_design_summary("pier")
    assert m.DatabaseTables.read == [PIER_TABLE]
    assert res["total"] == 1


def test_beam_negative_provided_rebar_sentinel_is_null(use_model):
    res = beam_ok("B1", n=1)
    res[7] = (-1e-6,)  # top_area_prov_m2
    res[12] = (-1e-6,)  # bot_area_prov_m2
    res[17] = (0.0004,)  # vmajor_area_prov_m2_per_m stays
    use_model(FakeDesignModel(FakeDesignFrameObj(["B1"], {"B1": BEAM}), {"B1": res}))
    row = design.get_design_summary("beam")["items"][0]
    assert row["top_area_prov_m2"] is None
    assert row["bot_area_prov_m2"] is None
    assert row["vmajor_area_prov_m2_per_m"] == 0.0004
    assert row["top_area_cm2"] == pytest.approx(5.0)


# --------------------------------------------------------------------------- 2.2 audit fakes


def _ok(*outputs):
    return [*outputs, 0]


class FakeStory:
    def GetStories_2(self):
        return _ok(0.0, 1, ("1F",))


class FakeAuditFrameObj:
    def __init__(self, frames, orientations):
        self.frames = frames
        self.orientations = orientations

    def GetAllFrames(self):
        f = self.frames
        n = len(f)

        def col(key):
            return tuple(x[key] for x in f)

        zeros = tuple([0.0] * n)
        return _ok(
            n,
            col("name"),
            col("section"),
            col("story"),
            col("point_i"),
            col("point_j"),
            col("xi"),
            col("yi"),
            col("zi"),
            col("xj"),
            col("yj"),
            col("zj"),
            *([zeros] * 7),
            tuple([10] * n),
        )

    def GetDesignOrientation(self, name, *args):
        return [self.orientations.get(name, 4), 0]


class FakeAuditPointObj:
    def __init__(self, points, restraints):
        self.points = points
        self.restraints = restraints

    def GetNameList(self):
        return _ok(len(self.points), tuple(self.points))

    def GetCoordCartesian(self, name, *args):
        return _ok(*self.points[name])

    def GetRestraint(self, name, *args):
        return _ok(tuple(self.restraints.get(name, [False] * 6)))


class _Names:
    def __init__(self, names):
        self.names = list(names)

    def GetNameList(self, *args):
        return _ok(len(self.names), tuple(self.names))


class FakeGetLoads:
    def __init__(self, loads: dict, layout: str):
        self.loads = loads  # case -> list of pattern names | int rc | Exception
        self.layout = layout

    def GetLoads(self, case, *args):
        v = self.loads.get(case, 1)
        if isinstance(v, Exception):
            raise v
        if isinstance(v, int):
            return [0] * 4 + [v]
        n = len(v)
        names = tuple(v)
        if self.layout == "static":
            return _ok(n, tuple(["Load"] * n), names, tuple([1.0] * n))
        if self.layout == "eigen":
            return _ok(n, tuple(["Load"] * n), names, tuple([99.0] * n), tuple([False] * n))
        if self.layout == "rs":
            return _ok(n, names, tuple(["Func"] * n), tuple([9.81] * n), tuple(["Global"] * n), tuple([0.0] * n))
        raise AssertionError(self.layout)


class FakeStaged:
    def __init__(self, stages: dict):
        self.stages = stages  # case -> list of lists of pattern names

    def GetStageDefinitions_2(self, case, *args):
        if case not in self.stages:
            return [0, (), (), (), (), 1]
        n = len(self.stages[case])
        return _ok(n, tuple([1.0] * n), tuple([True] * n), tuple([""] * n), tuple([""] * n))

    def GetStageData_2(self, case, stage, *args):
        names = self.stages[case][stage - 1]
        n = len(names)
        return _ok(stage, n, tuple([5] * n), tuple(["Group"] * n), tuple(["ALL"] * n), tuple([0.0] * n), tuple(["Load"] * n), tuple(names), tuple([1.0] * n))


class FakeAuditLoadCases(_Names):
    def __init__(self, types: dict):
        super().__init__(types)
        self.types = types  # case -> int case type | Exception
        self.StaticLinear = FakeGetLoads({"GRAVITY": ["DEAD", "LIVE"]}, "static")
        # Returns success with 0 loads for the staged case: must not stop the staged reader.
        self.StaticNonlinear = FakeGetLoads({"STAGED": []}, "static")
        self.StaticNonlinearStaged = FakeStaged({"STAGED": [["CONST"], ["DEAD"]]})
        self.ModalEigen = FakeGetLoads({"MODAL": ["UX", "UY"]}, "eigen")
        self.ModalRitz = FakeGetLoads({}, "eigen")
        self.ResponseSpectrum = FakeGetLoads({"RSX": ["U1"]}, "rs")
        self.ModHistLinear = FakeGetLoads({}, "static")
        self.ModHistNonlinear = FakeGetLoads({"NLHIST": RuntimeError("boom")}, "static")
        self.DirHistLinear = FakeGetLoads({}, "static")
        self.DirHistNonlinear = FakeGetLoads({}, "static")

    def GetTypeOAPI_1(self, case, *args):
        t = self.types[case]
        if isinstance(t, Exception):
            raise t
        return _ok(t, 1, 0, 0, 0)

    def GetTypeOAPI(self, case, *args):
        t = self.types[case]
        if isinstance(t, Exception):
            return [0, 0, 1]
        return _ok(t, 1)


class FakeAuditModel(_Units):
    def __init__(self, frames, points, restraints, orientations, patterns, case_types, combos=("ULS",)):
        self.Story = FakeStory()
        self.FrameObj = FakeAuditFrameObj(frames, orientations)
        self.PointObj = FakeAuditPointObj(points, restraints)
        self.LoadPatterns = _Names(patterns)
        self.LoadCases = FakeAuditLoadCases(case_types)
        self.RespCombo = _Names(combos)


def _frame(name, story, pi, pj, a, b, section="S"):
    return {
        "name": name,
        "section": section,
        "story": story,
        "point_i": pi,
        "point_j": pj,
        "xi": a[0],
        "yi": a[1],
        "zi": a[2],
        "xj": b[0],
        "yj": b[1],
        "zj": b[2],
    }


def _cantilever_model(case_types):
    frames = [
        _frame("C1", "1F", "p1", "p2", (0, 0, 0), (0, 0, 3)),
        _frame("B1", "1F", "p2", "p3", (0, 0, 3), (2, 0, 3)),
    ]
    points = {"p1": (0.0, 0.0, 0.0), "p2": (0.0, 0.0, 3.0), "p3": (2.0, 0.0, 3.0)}
    return FakeAuditModel(
        frames,
        points,
        {"p1": [True] * 6},
        {"C1": COLUMN, "B1": BEAM},
        ["DEAD", "LIVE", "UNUSED", "CONST"],
        case_types,
    )


# --------------------------------------------------------------------------- 2.2 audit


def test_audit_uses_real_case_assignments(use_model):
    use_model(
        _cantilever_model(
            {"GRAVITY": 1, "STAGED": 2, "MODAL": 3, "RSX": 4, "BUCK": 10, "NLHIST": 6}
        )
    )
    res = audit.audit_model()
    assert res["issues"]["unlinked_load_patterns"] == ["UNUSED"]
    assert res["counts"]["unlinked_load_patterns"] == 1

    check = res["load_case_check"]
    assert check["method"] == "case_assignments"
    assert check["used_load_patterns"] == ["CONST", "DEAD", "LIVE"]
    unread = {u["case"]: u for u in check["unread_cases"]}
    assert set(unread) == {"BUCK", "NLHIST"}
    assert unread["BUCK"]["case_type"] == "Buckling"
    assert "no load-assignment reader" in unread["BUCK"]["reason"]
    reason = unread["NLHIST"]["reason"]
    assert reason.startswith("all readers failed:")
    assert "ModHistLinear=rc 1" in reason
    assert "ModHistNonlinear=exception RuntimeError: boom" in reason
    assert "2 load case(s)" in check["note"]

    assert res["model_file"] == MODEL_FILE
    for key in ("total_flags", "counts", "issues"):
        assert key in res


def test_audit_gravity_case_without_unread_has_empty_note(use_model):
    use_model(_cantilever_model({"GRAVITY": 1, "STAGED": 2}))
    res = audit.audit_model()
    assert res["issues"]["unlinked_load_patterns"] == ["UNUSED"]
    assert res["load_case_check"]["unread_cases"] == []
    assert res["load_case_check"]["note"] == ""


def test_audit_case_type_unreadable_is_reported(use_model):
    use_model(_cantilever_model({"GRAVITY": 1, "WEIRD": RuntimeError("no type")}))
    unread = audit.audit_model()["load_case_check"]["unread_cases"]
    assert unread[0]["case"] == "WEIRD"
    assert unread[0]["case_type"] is None
    assert "GetTypeOAPI_1=exception RuntimeError: no type" in unread[0]["reason"]
    assert "GetTypeOAPI=rc 1" in unread[0]["reason"]


def test_floating_cantilever_end_has_location_and_hint(use_model):
    use_model(_cantilever_model({"GRAVITY": 1}))
    ends = audit.audit_model()["issues"]["floating_frame_ends"]
    assert len(ends) == 1
    e = ends[0]
    assert e["frame"] == "B1"
    assert e["story"] == "1F"
    assert e["end"] == "end"
    assert e["point"] == "p3"
    assert (e["x"], e["y"], e["z"]) == (2.0, 0.0, 3.0)
    assert e["orientation"] == "beam"
    assert e["design_orientation"] == "beam"
    assert e["other_end_point"] == "p2"
    assert e["other_end_supported"] is True
    assert e["hint"] == "possible_cantilever"


def test_floating_hints_for_isolated_member_and_free_column_top():
    frames = [
        _frame("LONE", "2F", "a", "b", (10, 0, 6), (12, 0, 6)),
        _frame("C9", "1F", "c", "d", (5, 5, 0), (5, 5, 3)),
    ]
    points = [{"name": n, "x": 0, "y": 0, "z": z} for n, z in (("a", 6), ("b", 6), ("c", 0), ("d", 3))]
    res = _audit_data(
        base_elevation=0.0,
        frames=frames,
        points=points,
        restraints={"c": [True] * 6},
        load_patterns=[],
        load_cases=[],
        load_combos=["ULS"],
    )
    hints = {(e["frame"], e["end"]): e for e in res["issues"]["floating_frame_ends"]}
    assert hints[("LONE", "start")]["hint"] == "isolated_member"
    assert hints[("LONE", "end")]["hint"] == "isolated_member"
    assert hints[("C9", "end")]["orientation"] == "column"
    assert hints[("C9", "end")]["hint"] == "check_connectivity"


def test_audit_data_legacy_name_match_and_used_patterns():
    kwargs = dict(
        base_elevation=0.0,
        frames=[],
        points=[],
        restraints={},
        load_patterns=["DEAD", "LIVE", "UNUSED"],
        load_cases=["GRAVITY", "DEAD"],
        load_combos=["ULS"],
    )
    assert _audit_data(**kwargs)["issues"]["unlinked_load_patterns"] == ["LIVE", "UNUSED"]
    used = _audit_data(**kwargs, used_load_patterns=["DEAD", "LIVE"])
    assert used["issues"]["unlinked_load_patterns"] == ["UNUSED"]
    assert used["total_flags"] == 1


# --------------------------------------------------------------------------- 2.3 output selection


class FakeSetup:
    def __init__(self, cases, combos, selected_cases=(), selected_combos=()):
        self.cases = set(cases)
        self.combos = set(combos)
        self.sel_cases = set(selected_cases)
        self.sel_combos = set(selected_combos)
        self.deselect_calls = 0
        self.fail_deselect_on: set[int] = set()
        self.unreadable: set[str] = set()

    def DeselectAllCasesAndCombosForOutput(self):
        self.deselect_calls += 1
        if self.deselect_calls in self.fail_deselect_on:
            return 1
        self.sel_cases.clear()
        self.sel_combos.clear()
        return 0

    def SetCaseSelectedForOutput(self, name, selected=True):
        if name not in self.cases:
            return 1
        (self.sel_cases.add if selected else self.sel_cases.discard)(name)
        return 0

    def SetComboSelectedForOutput(self, name, selected=True):
        if name not in self.combos:
            return 1
        (self.sel_combos.add if selected else self.sel_combos.discard)(name)
        return 0

    def GetCaseSelectedForOutput(self, name, *args):
        if name in self.unreadable:
            return [False, 1]
        return [name in self.sel_cases, 0]

    def GetComboSelectedForOutput(self, name, *args):
        return [name in self.sel_combos, 0]

    def state(self):
        return sorted(self.sel_cases), sorted(self.sel_combos)


class FakeResults:
    def __init__(self, setup):
        self.Setup = setup
        self.seen: list = []
        self.fail = False

    def BaseReact(self):
        self.seen.append(self.Setup.state())
        if self.fail:
            return [0] * 13 + [1]
        cases = tuple(sorted(self.Setup.sel_cases | self.Setup.sel_combos))
        n = len(cases)
        f = tuple([1.0] * n)
        return _ok(n, cases, tuple(["Max"] * n), tuple([0.0] * n), f, f, f, f, f, f, 0.0, 0.0, 0.0)


class FakeResultsModel(_Units):
    def __init__(self):
        self.setup = FakeSetup(["DEAD", "LIVE", "Modal"], ["SLS", "ULS"], ["DEAD"], ["SLS"])
        self.Results = FakeResults(self.setup)
        self.LoadCases = _Names(["DEAD", "LIVE", "Modal"])
        self.RespCombo = _Names(["SLS", "ULS"])


SET_A = (["DEAD"], ["SLS"])


def test_results_restore_selection_after_success(use_model):
    m = use_model(FakeResultsModel())
    res = analysis.get_results("base_reactions", combinations=["ULS"])
    assert [item["case"] for item in res["items"]] == ["ULS"]
    assert m.Results.seen == [([], ["ULS"])]  # set B while reading
    assert m.setup.state() == SET_A


def test_results_restore_selection_after_bad_case_name(use_model):
    m = use_model(FakeResultsModel())
    with pytest.raises(com.EtabsError, match=r"SetCaseSelectedForOutput\(NO_SUCH_CASE\)"):
        analysis.get_results("base_reactions", cases=["NO_SUCH_CASE"])
    assert m.setup.state() == SET_A


def test_results_restore_selection_after_read_failure(use_model):
    m = use_model(FakeResultsModel())
    m.Results.fail = True
    with pytest.raises(com.EtabsError, match="BaseReact"):
        analysis.get_results("base_reactions", combinations=["ULS"])
    assert m.setup.state() == SET_A


def test_restore_failure_does_not_hide_primary_error(use_model):
    m = use_model(FakeResultsModel())
    m.setup.fail_deselect_on = {2}  # the restore's deselect fails
    with pytest.raises(com.EtabsError, match=r"SetCaseSelectedForOutput\(NO_SUCH_CASE\)") as info:
        analysis.get_results("base_reactions", cases=["NO_SUCH_CASE"])
    notes = getattr(info.value, "__notes__", None)
    if notes is not None:  # Python >= 3.11
        assert any("Could not restore the previous ETABS output selection" in n for n in notes)


def test_restore_failure_after_success_raises(use_model):
    m = use_model(FakeResultsModel())
    m.setup.fail_deselect_on = {2}
    with pytest.raises(com.EtabsError, match="Could not restore the previous ETABS output selection"):
        analysis.get_results("base_reactions", combinations=["ULS"])


def test_unreadable_selection_changes_nothing(use_model):
    m = use_model(FakeResultsModel())
    m.setup.unreadable = {"LIVE"}
    with pytest.raises(com.EtabsError, match="case LIVE"):
        analysis.get_results("base_reactions", combinations=["ULS"])
    assert m.setup.deselect_calls == 0
    assert m.setup.state() == SET_A


# --------------------------------------------------------------------------- audit: walls (Branch C)

# Wall in plane y=0 from x=2..6, z=0..3 (corners only; the beam lands mid-edge, not on a corner).
WALL_Y0 = [(2.0, 0.0, 0.0), (6.0, 0.0, 0.0), (6.0, 0.0, 3.0), (2.0, 0.0, 3.0)]


class FakeAreaObj:
    def __init__(self, areas, cumulative=False, fail=False):
        self.areas, self.cumulative, self.fail = areas, cumulative, fail

    def GetAllAreas(self):
        if self.fail:
            raise RuntimeError("no areas")
        names, orients, delims, pn, xs, ys, zs = [], [], [], [], [], [], []
        for name, orient, pts in self.areas:
            names.append(name)
            orients.append(orient)
            for k, (x, y, z) in enumerate(pts):
                pn.append(f"{name}_{k}")
                xs.append(x)
                ys.append(y)
                zs.append(z)
            delims.append(len(xs) if self.cumulative else len(xs) - 1)
        return [len(names), tuple(names), tuple(orients), len(xs), tuple(delims), tuple(pn), tuple(xs), tuple(ys), tuple(zs), 0]


@pytest.mark.parametrize("cumulative", [False, True])
def test_wall_polygons_split_by_delimiter_and_keep_walls_only(cumulative):
    slab = [(0.0, 0.0, 3.0), (2.0, 0.0, 3.0), (2.0, 2.0, 3.0)]
    res = FakeAreaObj([("W1", 1, WALL_Y0), ("F1", 2, slab), ("W2", 1, WALL_Y0)], cumulative).GetAllAreas()[:-1]
    walls = audit._wall_polygons(res)
    assert [w["name"] for w in walls] == ["W1", "W2"]
    assert walls[1]["points"] == WALL_Y0


@pytest.mark.parametrize(
    ("point", "on"),
    [
        ((4.0, 0.0, 3.0), True),  # mid top edge
        ((4.0, 0.0, 1.5), True),  # inside the panel
        ((4.0, 0.03, 1.5), True),  # 3 cm off plane (within tol)
        ((4.0, 0.2, 1.5), False),  # 20 cm off plane
        ((7.0, 0.0, 3.0), False),  # past the wall end
        ((4.0, 0.0, 3.5), False),  # above the wall
    ],
)
def test_point_on_wall(point, on):
    assert audit._point_on_wall(point, WALL_Y0) is on


def test_beam_ending_on_wall_is_not_floating():
    frames = [
        _frame("C1", "1F", "p1", "p2", (0, 0, 0), (0, 0, 3)),
        _frame("B1", "1F", "p2", "p3", (0, 0, 3), (4, 0, 3)),  # lands on wall top edge
        _frame("B2", "1F", "p2", "p4", (0, 0, 3), (0, 2, 3)),  # true cantilever
        _frame("B3", "1F", "p5", "p6", (4, 0, 2), (4, 3, 2)),  # from the wall face to nothing
    ]
    points = [{"name": n, "x": x, "y": y, "z": z} for n, (x, y, z) in {
        "p1": (0, 0, 0), "p2": (0, 0, 3), "p3": (4, 0, 3), "p4": (0, 2, 3), "p5": (4, 0, 2), "p6": (4, 3, 2)}.items()]
    kw = dict(base_elevation=0.0, frames=frames, points=points, restraints={"p1": [True] * 6},
              load_patterns=[], load_cases=[], load_combos=["ULS"])

    without = audit._audit_data(**kw)
    assert {e["point"] for e in without["issues"]["floating_frame_ends"]} == {"p3", "p4", "p5", "p6"}

    res = audit._audit_data(**kw, walls=[{"name": "W1", "points": WALL_Y0}])
    ends = {e["point"]: e for e in res["issues"]["floating_frame_ends"]}
    assert set(ends) == {"p4", "p6"}
    assert ends["p6"]["other_end_supported"] is True and ends["p6"]["hint"] == "possible_cantilever"
    assert res["counts"]["wall_supported_ends"] == 2 and res["counts"]["walls"] == 1
    assert res["counts"]["floating_frame_ends"] == 2


def test_audit_model_reads_walls(use_model):
    m = use_model(_cantilever_model({"GRAVITY": 1}))
    m.AreaObj = FakeAreaObj([("W1", 1, [(2.0, -1.0, 0.0), (2.0, 1.0, 0.0), (2.0, 1.0, 3.0), (2.0, -1.0, 3.0)])])
    res = audit.audit_model()
    assert res["issues"]["floating_frame_ends"] == []  # B1 ends on the wall at x=2
    assert res["counts"]["wall_supported_ends"] == 1
    assert res["wall_check"] == {"source": "AreaObj.GetAllAreas", "error": ""}


def test_audit_model_without_area_api_still_runs(use_model):
    m = use_model(_cantilever_model({"GRAVITY": 1}))
    m.AreaObj = FakeAreaObj([], fail=True)
    res = audit.audit_model()
    assert len(res["issues"]["floating_frame_ends"]) == 1
    assert res["wall_check"]["source"] == "unavailable" and "no areas" in res["wall_check"]["error"]

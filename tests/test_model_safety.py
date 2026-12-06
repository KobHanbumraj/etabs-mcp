"""Track 1 regression tests: divide_frames load transfer/rollback and add_load_combos safety.

No ETABS needed: a small in-memory fake stands in for SapModel. Return values follow the
ETABS 22.7.0 OAPI as comtypes marshals it ([out values..., return code]); signatures were
checked against comtypes.gen.ETABSv1.
"""

from __future__ import annotations

import math

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client.errors import InvalidApiValueError, ModelLockedError
from etabs_mcp.tools import model as mt
from etabs_mcp.tools.model import DivideFramesSpec, LoadComboSpec

GRAVITY, GLOBAL_X, LOCAL_2, LOCAL_3 = 10, 4, 2, 3
FORCE, MOMENT = 1, 2


# --------------------------------------------------------------------------- fake ETABS


class _Failing:
    """Return-code / exception injection keyed by (method, nth call)."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.fail_on: dict[tuple[str, int], object] = {}
        self.log: list[tuple] = []

    def _hit(self, method: str, *args) -> int:
        self.counts[method] = self.counts.get(method, 0) + 1
        self.log.append((method, *args))
        action = self.fail_on.get((method, self.counts[method]))
        if isinstance(action, Exception):
            raise action
        return 0 if action is None else int(action)

    def called(self, method: str) -> int:
        return self.counts.get(method, 0)


class FakeFrameObj(_Failing):
    def __init__(self, points):
        super().__init__()
        self.points = points
        self.frames: dict[str, dict] = {}
        self._next = 100

    # -- helpers
    def add_frame(self, name, p1, p2, section="B200x400", **extra):
        self.frames[name] = {
            "p1": p1,
            "p2": p2,
            "section": section,
            "point": [],
            "dist": [],
            "temp": [],
            "local_axes": (0.0, False),
            "end_offset": (True, 0.0, 0.0, 0.0),
            "releases": ((False,) * 6, (False,) * 6, (0.0,) * 6, (0.0,) * 6),
            "set": {},
            **extra,
        }

    def length(self, name):
        f = self.frames[name]
        return math.dist(self.points[f["p1"]], self.points[f["p2"]])

    # -- read
    def GetNameList(self):
        return [len(self.frames), tuple(self.frames), 0]

    def GetPoints(self, name):
        f = self.frames[name]
        return [f["p1"], f["p2"], 0]

    def GetSection(self, name):
        return [self.frames[name]["section"], "", 0]

    def GetModifiers(self, name):
        return [(1.0,) * 8, 0]

    def GetReleases(self, name):
        return [*self.frames[name]["releases"], 0]

    def GetInsertionPoint_1(self, name):
        return [10, False, False, True, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), "Local", 0]

    def GetLocalAxes(self, name):
        return [*self.frames[name]["local_axes"], 0]

    def GetEndLengthOffset(self, name):
        return [*self.frames[name]["end_offset"], 0]

    def GetSpringAssignment(self, name):
        return ["None", 0]

    def GetMass(self, name):
        return [0.0, 0]

    def GetMaterialOverwrite(self, name):
        return ["None", 0]

    def GetTCLimits(self, name):
        return [False, 0.0, False, 0.0, 0]

    def GetGroupAssign(self, name):
        return [2, ("All", "BEAMS_2F"), 0]

    def GetPier(self, name):
        return ["None", 0]

    def GetSpandrel(self, name):
        return ["None", 0]

    def GetCurved_2(self, name):
        return [0, 0.0, 0, (), (), (), 0]

    def GetHingeAssigns(self, name):
        return [0, (), (), (), (), (), (), 0]

    def GetLateralBracing(self, name):
        return [0, (), (), (), (), (), (), (), 0]

    def GetLoadTemperature(self, name):
        t = self.frames[name]["temp"]
        return [len(t), (name,) * len(t), tuple(x[0] for x in t), (1,) * len(t), tuple(x[1] for x in t), ("",) * len(t), 0]

    def GetLoadPoint(self, name):
        loads, L = self.frames[name]["point"], self.length(name)
        n = len(loads)
        return [
            n,
            (name,) * n,
            tuple(ld["pattern"] for ld in loads),
            tuple(ld["my_type"] for ld in loads),
            tuple(ld["csys"] for ld in loads),
            tuple(ld["dir"] for ld in loads),
            tuple(ld["u"] for ld in loads),
            tuple(ld["u"] * L for ld in loads),
            tuple(ld["value"] for ld in loads),
            0,
        ]

    def GetLoadDistributed(self, name):
        loads, L = self.frames[name]["dist"], self.length(name)
        n = len(loads)
        return [
            n,
            (name,) * n,
            tuple(ld["pattern"] for ld in loads),
            tuple(ld["my_type"] for ld in loads),
            tuple(ld["csys"] for ld in loads),
            tuple(ld["dir"] for ld in loads),
            tuple(ld["a"] for ld in loads),
            tuple(ld["b"] for ld in loads),
            tuple(ld["a"] * L for ld in loads),
            tuple(ld["b"] * L for ld in loads),
            tuple(ld["v1"] for ld in loads),
            tuple(ld["v2"] for ld in loads),
            0,
        ]

    # -- write
    def AddByCoord(self, xi, yi, zi, xj, yj, zj, name, prop, *rest):
        rc = self._hit("AddByCoord", prop)
        if rc:
            return [name, rc]
        new = f"F{self._next}"
        self._next += 1
        pi, pj = f"{new}_i", f"{new}_j"
        self.points[pi] = (xi, yi, zi)
        self.points[pj] = (xj, yj, zj)
        self.add_frame(new, pi, pj, section=prop)
        return [new, 0]

    def Delete(self, name, item_type=0):
        rc = self._hit("Delete", name)
        if rc or name not in self.frames:
            return rc or 1
        del self.frames[name]
        return 0

    def SetLoadPoint(self, name, pat, my_type, direction, dist, val, csys, rel, replace, item_type=0):
        rc = self._hit("SetLoadPoint", name)
        if rc:
            return rc
        u = dist if rel else dist / self.length(name)
        self.frames[name]["point"].append(
            {"pattern": pat, "my_type": my_type, "dir": direction, "csys": csys, "u": u, "value": val}
        )
        return 0

    def SetLoadDistributed(self, name, pat, my_type, direction, d1, d2, v1, v2, csys, rel, replace, item_type=0):
        rc = self._hit("SetLoadDistributed", name)
        if rc:
            return rc
        L = self.length(name)
        a, b = (d1, d2) if rel else (d1 / L, d2 / L)
        self.frames[name]["dist"].append(
            {"pattern": pat, "my_type": my_type, "dir": direction, "csys": csys, "a": a, "b": b, "v1": v1, "v2": v2}
        )
        return 0

    def __getattr__(self, method):
        # Any other Set* property call: record it on the frame and succeed.
        if not method.startswith("Set"):
            raise AttributeError(method)

        def setter(name, *args):
            rc = self._hit(method, name)
            if not rc:
                self.frames[name]["set"][method] = args
            return rc

        return setter


class FakePointObj:
    def __init__(self, points):
        self.points = points

    def GetCoordCartesian(self, name, *rest):
        return [*self.points[name], 0]

    def GetNameList(self):
        return [len(self.points), tuple(self.points), 0]


class FakeRespCombo(_Failing):
    def __init__(self):
        super().__init__()
        self.combos: dict[str, dict] = {}

    def define(self, name, combo_type, items):
        self.combos[name] = {"type": combo_type, "items": list(items)}

    def GetNameList(self):
        return [len(self.combos), tuple(self.combos), 0]

    def GetTypeOAPI(self, name):
        if name not in self.combos:
            return [0, 1]
        return [self.combos[name]["type"], 0]

    def GetCaseList(self, name):
        if name not in self.combos:
            return [0, (), (), (), 1]
        items = self.combos[name]["items"]
        return [len(items), tuple(i[0] for i in items), tuple(i[1] for i in items), tuple(i[2] for i in items), 0]

    def Delete(self, name):
        rc = self._hit("Delete", name)
        if rc or name not in self.combos:
            return rc or 1
        del self.combos[name]
        # Worst case: ETABS drops references to the deleted combo from other combos.
        for other in self.combos.values():
            other["items"] = [i for i in other["items"] if not (i[0] == 1 and i[1] == name)]
        return 0

    def Add(self, name, combo_type):
        rc = self._hit("Add", name)
        if rc or name in self.combos:
            return rc or 1
        self.combos[name] = {"type": combo_type, "items": []}
        return 0

    def SetCaseList(self, name, ctype, cname, sf):
        rc = self._hit("SetCaseList", name, cname)
        if rc or name not in self.combos:
            return [ctype, rc or 1]
        items = self.combos[name]["items"]
        for k, (t, n, _sf) in enumerate(items):
            if (t, n) == (ctype, cname):
                items[k] = (ctype, cname, sf)
                break
        else:
            items.append((ctype, cname, sf))
        return [ctype, 0]


class FakeLoadCases:
    def __init__(self, names):
        self.names = list(names)

    def GetNameList(self, *rest):
        return [len(self.names), tuple(self.names), 0]


class FakeView:
    def RefreshView(self, *args):
        return 0


class FakeModel:
    def __init__(self):
        self.points: dict[str, tuple] = {}
        self.FrameObj = FakeFrameObj(self.points)
        self.PointObj = FakePointObj(self.points)
        self.RespCombo = FakeRespCombo()
        self.LoadCases = FakeLoadCases(["DEAD", "SDL", "LIVE", "WX"])
        self.View = FakeView()

    def GetModelIsLocked(self):
        return False

    def GetPresentUnits(self):
        return 6

    def SetPresentUnits(self, units):
        return 0


@pytest.fixture
def fake(monkeypatch):
    m = FakeModel()
    monkeypatch.setattr(com, "sap_model", lambda: m)
    return m


@pytest.mark.parametrize("locked, error", [(True, ModelLockedError), (1, ModelLockedError), ("yes", InvalidApiValueError)])
def test_editable_rejects_locked_or_invalid_state(fake, locked, error):
    fake.GetModelIsLocked = lambda: locked
    with pytest.raises(error):
        mt._editable()


def test_editable_returns_unlocked_model(fake):
    assert mt._editable() is fake


def test_batch_success():
    assert mt._batch([1, 2], str) == {"outcome": "SUCCESS", "done": ["1", "2"]}


@pytest.mark.parametrize("index, outcome", [(0, "FAILED"), (1, "PARTIAL")])
def test_batch_stops_at_first_error(index, outcome):
    calls = []

    def apply(item):
        calls.append(item)
        if item == index:
            raise RuntimeError("failed")
        return str(item)

    assert mt._batch([0, 1, 2], apply) == {
        "outcome": outcome,
        "done": ["0"][:index],
        "failed_index": index,
        "error": "failed",
        "remaining": 3 - index,
    }
    assert calls == list(range(index + 1))


def _beam(fake, name="B1", length=8.0, y=0.0):
    fake.points[f"{name}_I"] = (0.0, y, 3.0)
    fake.points[f"{name}_J"] = (length, y, 3.0)
    fake.FrameObj.add_frame(name, f"{name}_I", f"{name}_J")
    return fake.FrameObj.frames[name]


def _pt(pattern, u, value, direction=GRAVITY, csys="Global", my_type=FORCE):
    return {"pattern": pattern, "my_type": my_type, "dir": direction, "csys": csys, "u": u, "value": value}


def _dl(pattern, a, b, v1, v2, direction=GRAVITY, csys="Global", my_type=FORCE):
    return {"pattern": pattern, "my_type": my_type, "dir": direction, "csys": csys, "a": a, "b": b, "v1": v1, "v2": v2}


def _frame_resultants(fake, name, offset):
    fo = fake.FrameObj
    L = fo.length(name)
    return mt._load_resultants(fo.frames[name]["point"], fo.frames[name]["dist"], L, offset)


# --------------------------------------------------------------------------- pure helpers


def test_point_on_split_goes_to_exactly_one_segment():
    stops = [0.0, 0.5, 1.0]
    assert mt._locate_split_segment(0.0, stops) == 0
    assert mt._locate_split_segment(0.25, stops) == 0
    assert mt._locate_split_segment(0.5, stops) == 1
    assert mt._locate_split_segment(1.0, stops) == 1
    segs = mt._remap_point_loads([_pt("DEAD", 0.5, 20.0), _pt("DEAD", 1.0, 3.0)], stops)
    assert segs[0] == []
    assert [(ld["u"], ld["value"]) for ld in segs[1]] == [(0.0, 20.0), (1.0, 3.0)]


def test_absolute_distance_is_converted_and_out_of_range_is_refused():
    assert mt._to_relative(6.0, False, 8.0) == pytest.approx(0.75)
    assert mt._to_relative(0.4, True, 8.0) == pytest.approx(0.4)
    with pytest.raises(com.EtabsError):
        mt._to_relative(9.0, False, 8.0)


def test_trapezoid_is_interpolated_at_the_split():
    stops = [0.0, 0.5, 1.0]
    full, part = mt._remap_distributed_loads([_dl("DEAD", 0.0, 1.0, 4.0, 8.0), _dl("LIVE", 0.25, 0.75, 2.0, 6.0)], stops)
    assert [(d["pattern"], d["a"], d["b"], d["v1"], d["v2"]) for d in full] == [
        ("DEAD", 0.0, 1.0, 4.0, 6.0),
        ("LIVE", 0.5, 1.0, 2.0, 4.0),
    ]
    assert [(d["pattern"], d["a"], d["b"], d["v1"], d["v2"]) for d in part] == [
        ("DEAD", 0.0, 1.0, 6.0, 8.0),
        ("LIVE", 0.0, 0.5, 4.0, 6.0),
    ]


def test_balance_check_detects_a_lost_load():
    before = mt._load_resultants([_pt("DEAD", 0.5, 10.0)], [_dl("DEAD", 0.0, 1.0, 2.0, 2.0)], 8.0)
    assert mt._load_balance_errors(before, before) == []
    after = mt._load_resultants([], [_dl("DEAD", 0.0, 1.0, 2.0, 2.0)], 8.0)
    assert mt._load_balance_errors(before, after)
    moved = mt._load_resultants([_pt("DEAD", 0.25, 10.0)], [_dl("DEAD", 0.0, 1.0, 2.0, 2.0)], 8.0)
    assert mt._load_balance_errors(before, moved)  # same force, wrong position


# --------------------------------------------------------------------------- divide_frames


def test_divide_transfers_point_and_trapezoidal_loads(fake):
    """Criterion 1: point loads (mid-span and exactly on the split) + full and partial trapezoids."""
    beam = _beam(fake)
    beam["local_axes"] = (30.0, False)
    beam["releases"] = ((False, False, False, False, False, True), (False,) * 6, (0.0,) * 6, (0.0,) * 6)
    beam["end_offset"] = (False, 0.2, 0.3, 0.5)
    beam["point"] = [
        _pt("DEAD", 0.25, 10.0),
        _pt("DEAD", 0.5, 20.0),  # exactly on the split
        _pt("LIVE", 0.75, 5.0, direction=LOCAL_2, csys="Local", my_type=MOMENT),
    ]
    beam["dist"] = [
        _dl("DEAD", 0.0, 1.0, 4.0, 8.0),  # full span trapezoid
        _dl("LIVE", 0.25, 0.75, 2.0, 6.0, direction=GLOBAL_X),  # partial trapezoid across the split
        _dl("SDL", 0.1, 0.4, 3.0, 3.0, direction=LOCAL_3, csys="Local"),  # partial, first half only
    ]
    original = mt._load_resultants(beam["point"], beam["dist"], 8.0)

    out = mt.edit_geometry(divide_frames=DivideFramesSpec(frame_names=["B1"], ratios=[0.5]))

    fo = fake.FrameObj
    seg1, seg2 = out["divide_frames"]["divided"]["B1"]
    assert set(fo.frames) == {seg1, seg2}  # original deleted, nothing else left
    assert fo.length(seg1) == pytest.approx(4.0) and fo.length(seg2) == pytest.approx(4.0)

    # Point loads: the one on the split is written once, at the I-end of segment 2.
    all_points = fo.frames[seg1]["point"] + fo.frames[seg2]["point"]
    assert sum(1 for ld in all_points if ld["value"] == 20.0) == 1
    assert [(ld["pattern"], ld["u"], ld["value"], ld["dir"], ld["csys"]) for ld in fo.frames[seg1]["point"]] == [
        ("DEAD", 0.5, 10.0, GRAVITY, "Global")
    ]
    assert [(ld["pattern"], ld["my_type"], ld["u"], ld["value"], ld["dir"], ld["csys"]) for ld in fo.frames[seg2]["point"]] == [
        ("DEAD", FORCE, 0.0, 20.0, GRAVITY, "Global"),
        ("LIVE", MOMENT, 0.5, 5.0, LOCAL_2, "Local"),
    ]

    # Distributed loads: interpolated values, positions relative to each segment, dir/csys kept.
    d1 = {(ld["pattern"], ld["dir"], ld["csys"]): ld for ld in fo.frames[seg1]["dist"]}
    d2 = {(ld["pattern"], ld["dir"], ld["csys"]): ld for ld in fo.frames[seg2]["dist"]}
    assert (d1[("DEAD", GRAVITY, "Global")]["v1"], d1[("DEAD", GRAVITY, "Global")]["v2"]) == (4.0, 6.0)
    assert (d2[("DEAD", GRAVITY, "Global")]["v1"], d2[("DEAD", GRAVITY, "Global")]["v2"]) == (6.0, 8.0)
    live1, live2 = d1[("LIVE", GLOBAL_X, "Global")], d2[("LIVE", GLOBAL_X, "Global")]
    assert (live1["a"], live1["b"], live1["v1"], live1["v2"]) == (0.5, 1.0, 2.0, 4.0)
    assert (live2["a"], live2["b"], live2["v1"], live2["v2"]) == (0.0, 0.5, 4.0, 6.0)
    sdl = d1[("SDL", LOCAL_3, "Local")]
    assert (sdl["a"], sdl["b"]) == (pytest.approx(0.2), pytest.approx(0.8)) and ("SDL", LOCAL_3, "Local") not in d2

    # Total force and moment per (pattern, type, dir, csys) unchanged.
    after = mt._merge_resultants([_frame_resultants(fake, seg1, 0.0), _frame_resultants(fake, seg2, 4.0)])
    assert mt._load_balance_errors(original, after) == []
    for key, (f, _m) in original.items():
        assert after[key][0] == pytest.approx(f)

    # Properties: local axes on both, I-end release/offset only on segment 1, J-end offset only on segment 2.
    assert fo.frames[seg1]["set"]["SetLocalAxes"] == (30.0,)
    assert fo.frames[seg2]["set"]["SetLocalAxes"] == (30.0,)
    assert fo.frames[seg1]["set"]["SetReleases"][0][5] is True
    assert "SetReleases" not in fo.frames[seg2]["set"]
    assert fo.frames[seg1]["set"]["SetEndLengthOffset"] == (False, 0.2, 0.0, 0.5)
    assert fo.frames[seg2]["set"]["SetEndLengthOffset"] == (False, 0.0, 0.3, 0.5)
    assert fo.frames[seg1]["set"]["SetGroupAssign"] == ("BEAMS_2F", False)

    summary = out["divide_frames"]["transfer"]["B1"]
    assert summary["point_loads"] == 3 and summary["point_loads_written"] == 3
    assert summary["distributed_loads"] == 3 and summary["distributed_loads_written"] == 5
    assert summary["unread"] == []
    assert out["divide_frames"]["skipped"] == []


def test_divide_three_way_with_unsorted_ratios_balances(fake):
    beam = _beam(fake, length=9.0)
    beam["point"] = [_pt("DEAD", 3.0 / 9.0, 7.0)]  # on the first split
    beam["dist"] = [_dl("LIVE", 1.0 / 9.0, 8.0 / 9.0, 1.0, 9.0)]
    original = mt._load_resultants(beam["point"], beam["dist"], 9.0)

    out = mt.edit_geometry(divide_frames=DivideFramesSpec(frame_names=["B1"], ratios=[2 / 3, 1 / 3]))

    names = out["divide_frames"]["divided"]["B1"]
    assert len(names) == 3
    after = mt._merge_resultants([_frame_resultants(fake, n, off) for n, off in zip(names, (0.0, 3.0, 6.0))])
    assert mt._load_balance_errors(original, after) == []
    assert sum(len(fake.FrameObj.frames[n]["point"]) for n in names) == 1
    assert fake.FrameObj.frames[names[1]]["point"][0]["u"] == pytest.approx(0.0)


def test_divide_stops_before_writing_when_temperature_load_found(fake):
    """Criterion 2: an assignment that cannot be carried over stops the call before any write."""
    b1 = _beam(fake, "B1")
    b1["dist"] = [_dl("DEAD", 0.0, 1.0, 5.0, 5.0)]
    b2 = _beam(fake, "B2", y=5.0)
    b2["temp"] = [("TEMP", 25.0)]

    with pytest.raises(com.EtabsError, match="temperature"):
        mt.edit_geometry(divide_frames=DivideFramesSpec(frame_names=["B1", "B2"], ratios=[0.5]))

    fo = fake.FrameObj
    assert set(fo.frames) == {"B1", "B2"}  # B1 (checked first, clean) was not divided either
    assert fo.called("AddByCoord") == 0 and fo.called("Delete") == 0
    assert fo.frames["B1"]["dist"] == [_dl("DEAD", 0.0, 1.0, 5.0, 5.0)]
    assert fo.frames["B2"]["temp"] == [("TEMP", 25.0)]


def test_divide_stops_on_advanced_local_axes(fake):
    _beam(fake)["local_axes"] = (0.0, True)
    with pytest.raises(com.EtabsError, match="advanced local axes"):
        mt.edit_geometry(divide_frames=DivideFramesSpec(frame_names=["B1"], ratios=[0.5]))
    assert fake.FrameObj.called("AddByCoord") == 0 and set(fake.FrameObj.frames) == {"B1"}


@pytest.mark.parametrize(
    "failure",
    [
        ("AddByCoord", 2, 1),  # creating segment 2 returns an error code
        ("SetLoadDistributed", 2, 1),  # loading segment 2 fails
        ("SetLoadPoint", 2, RuntimeError("COM call failed")),  # COM raises instead of returning a code
        ("Delete", 1, 1),  # deleting the original fails after all segments were made
    ],
)
def test_divide_rolls_back_created_segments_on_com_failure(fake, failure):
    """Criterion 3: a failure mid-way deletes the new segments and keeps the original."""
    beam = _beam(fake)
    beam["point"] = [_pt("DEAD", 0.25, 10.0), _pt("DEAD", 0.75, 10.0)]
    beam["dist"] = [_dl("DEAD", 0.0, 1.0, 4.0, 8.0)]
    before = {k: list(v) if isinstance(v, list) else v for k, v in beam.items()}
    method, nth, action = failure
    fake.FrameObj.fail_on[(method, nth)] = action

    with pytest.raises(com.EtabsError, match="original frame 'B1' was kept") as err:
        mt.edit_geometry(divide_frames=DivideFramesSpec(frame_names=["B1"], ratios=[0.5]))

    fo = fake.FrameObj
    assert set(fo.frames) == {"B1"}  # no segment left overlapping the original
    assert fo.frames["B1"]["point"] == before["point"] and fo.frames["B1"]["dist"] == before["dist"]
    assert "rolled back new segments" in str(err.value)
    assert "Could NOT delete" not in str(err.value)


def test_divide_reports_segments_it_could_not_roll_back(fake):
    _beam(fake)["dist"] = [_dl("DEAD", 0.0, 1.0, 4.0, 4.0)]
    fake.FrameObj.fail_on[("SetLoadDistributed", 2)] = 1
    fake.FrameObj.fail_on[("Delete", 1)] = 1  # first rollback delete fails too
    with pytest.raises(com.EtabsError, match="Could NOT delete"):
        mt.edit_geometry(divide_frames=DivideFramesSpec(frame_names=["B1"], ratios=[0.5]))
    assert "B1" in fake.FrameObj.frames


# --------------------------------------------------------------------------- add_load_combos


def _combos_fixture(fake):
    rc = fake.RespCombo
    rc.define("ULS1", 0, [(0, "DEAD", 1.4)])
    rc.define("SLS1", 0, [(0, "DEAD", 1.0), (0, "LIVE", 1.0)])
    rc.define("ENV", 1, [(1, "ULS1", 1.0), (1, "SLS1", 1.0)])  # parent that uses ULS1
    return {k: {"type": v["type"], "items": list(v["items"])} for k, v in rc.combos.items()}


def test_combo_validation_is_whole_batch_and_pure():
    cases, combos = {"DEAD", "LIVE"}, {"ULS1"}
    resolved, errors = mt._validate_combo_batch(
        [
            LoadComboSpec(name="A", factors={"DEAD": 1.0, "ULS1": 1.0}),
            LoadComboSpec(name="B", factors={"A": 1.0, "C": 1.0}),  # C defined later
            LoadComboSpec(name="C", factors={"C": 1.0}),  # self reference
            LoadComboSpec(name="ULS1", factors={"DEAD": 1.2}),  # exists, overwrite=False
            LoadComboSpec(name="D", factors={}),
        ],
        cases,
        combos,
        overwrite=False,
    )
    assert resolved[0][1] == [(0, "DEAD", 1.0), (1, "ULS1", 1.0)]
    text = " | ".join(errors)
    assert "defined later in this batch" in text
    assert "refers to itself" in text
    assert "already exists" in text
    assert "at least one factor" in text
    assert mt._combo_member_errors([(0, "DEAD", 1.2)], [(0, "DEAD", 1.2)]) == []
    assert mt._combo_member_errors([(0, "DEAD", 1.2)], [(0, "DEAD", 1.4), (0, "LIVE", 1.6)])


def test_overwrite_with_bad_last_case_name_changes_nothing(fake):
    """Criterion 4: a wrong case name at the end of the list leaves the old combo untouched."""
    before = _combos_fixture(fake)
    with pytest.raises(com.EtabsError, match="nothing was changed.*'WX_TYPO' does not exist"):
        mt.add_load_combos(
            [LoadComboSpec(name="ULS1", factors={"DEAD": 1.2, "LIVE": 1.6, "WX_TYPO": 1.0})],
            overwrite=True,
        )
    rc = fake.RespCombo
    assert rc.called("Delete") == 0 and rc.called("Add") == 0 and rc.called("SetCaseList") == 0
    assert {k: {"type": v["type"], "items": v["items"]} for k, v in rc.combos.items()} == before


def test_existing_combo_without_overwrite_is_refused(fake):
    before = _combos_fixture(fake)
    with pytest.raises(com.EtabsError, match="overwrite=true"):
        mt.add_load_combos([LoadComboSpec(name="ULS1", factors={"DEAD": 1.2})])
    assert fake.RespCombo.called("Delete") == 0
    assert {k: {"type": v["type"], "items": v["items"]} for k, v in fake.RespCombo.combos.items()} == before


@pytest.mark.parametrize("action", [1, RuntimeError("COM call failed")])
def test_overwrite_restores_original_when_setcaselist_fails(fake, action):
    """Criterion 5: COM fails on the 2nd SetCaseList -> old combo comes back with every member and factor."""
    before = _combos_fixture(fake)
    fake.RespCombo.fail_on[("SetCaseList", 2)] = action

    with pytest.raises(com.EtabsError, match=r"restored \['ULS1'\]") as err:
        mt.add_load_combos(
            [LoadComboSpec(name="ULS1", factors={"DEAD": 1.2, "LIVE": 1.6}, combo_type="envelope")],
            overwrite=True,
        )

    assert "original combo definitions are back" in str(err.value)
    combos = fake.RespCombo.combos
    assert combos["ULS1"] == {"type": 0, "items": [(0, "DEAD", 1.4)]}
    assert sorted(combos["ENV"]["items"]) == sorted(before["ENV"]["items"])  # parent reference repaired
    assert {k: {"type": v["type"], "items": sorted(v["items"])} for k, v in combos.items()} == {
        k: {"type": v["type"], "items": sorted(v["items"])} for k, v in before.items()
    }


def test_failure_on_later_combo_rolls_back_whole_batch(fake):
    before = _combos_fixture(fake)
    rc = fake.RespCombo
    # Calls: NEW1 adds 1 member (#1), ULS1 adds 2 members (#2, #3): fail on ULS1's 2nd member.
    rc.fail_on[("SetCaseList", 3)] = 1
    with pytest.raises(com.EtabsError, match=r"removed \['NEW1'\]"):
        mt.add_load_combos(
            [
                LoadComboSpec(name="NEW1", factors={"SDL": 1.0}),
                LoadComboSpec(name="ULS1", factors={"DEAD": 1.2, "LIVE": 1.6}),
            ],
            overwrite=True,
        )
    assert "NEW1" not in rc.combos
    assert {k: {"type": v["type"], "items": sorted(v["items"])} for k, v in rc.combos.items()} == {
        k: {"type": v["type"], "items": sorted(v["items"])} for k, v in before.items()
    }


def test_overwrite_success_reads_back_and_supports_in_batch_combo_refs(fake):
    """Criterion 6: success path; members verified; a combo may use one made earlier in the batch."""
    _combos_fixture(fake)
    out = mt.add_load_combos(
        [
            LoadComboSpec(name="ULS1", factors={"DEAD": 1.2, "LIVE": 1.6}),
            LoadComboSpec(name="ULS2", factors={"DEAD": 0.9, "WX": 1.0}),
            LoadComboSpec(name="ENV_ULS", factors={"ULS1": 1.0, "ULS2": 1.0}, combo_type="envelope"),
        ],
        overwrite=True,
    )
    combos = fake.RespCombo.combos
    assert out["done"] == ["ULS1", "ULS2", "ENV_ULS"]
    assert out["overwritten"] == ["ULS1"]
    assert out["verified"] is True
    assert combos["ULS1"] == {"type": 0, "items": [(0, "DEAD", 1.2), (0, "LIVE", 1.6)]}
    assert combos["ULS2"] == {"type": 0, "items": [(0, "DEAD", 0.9), (0, "WX", 1.0)]}
    assert combos["ENV_ULS"] == {"type": 1, "items": [(1, "ULS1", 1.0), (1, "ULS2", 1.0)]}
    # ENV referenced ULS1; re-creating ULS1 dropped that reference and it was put back.
    assert sorted(combos["ENV"]["items"]) == [(1, "SLS1", 1.0), (1, "ULS1", 1.0)]
    assert out["repaired_references"] == ["ENV <- ULS1"]


def test_readback_mismatch_triggers_rollback(fake, monkeypatch):
    _combos_fixture(fake)
    rc = fake.RespCombo
    real = rc.SetCaseList

    def lossy(name, ctype, cname, sf):
        # ETABS silently stores a different factor for LIVE in the new ULS1
        return real(name, ctype, cname, 9.9 if (name, cname) == ("ULS1", "LIVE") else sf)

    monkeypatch.setattr(rc, "SetCaseList", lossy)
    with pytest.raises(com.EtabsError, match="read-back of combo 'ULS1' does not match"):
        mt.add_load_combos([LoadComboSpec(name="ULS1", factors={"DEAD": 1.2, "LIVE": 1.6})], overwrite=True)
    assert rc.combos["ULS1"] == {"type": 0, "items": [(0, "DEAD", 1.4)]}

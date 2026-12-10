"""1H: search_oapi / describe_oapi (offline index) and call_oapi (read-only Get*/Count*)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client import oapi_index
from etabs_mcp.tools import oapi


def _p(name, type_="str", direction="in", optional=False, py_type=None, **extra):
    row = {"name": name, "type": type_, "py_type": py_type or type_, "direction": direction, "optional": optional}
    row.update(extra)
    return row


def _m(path, cls, method, params, returns="int"):
    entry = {
        "class": cls, "method": method, "path": path, "name": f"{path}.{method}" if path else method,
        "description": "", "params": params, "returns": returns, "returns_py": returns, "property_get": False,
    }
    entry["read_only"] = oapi_index.is_read_method(entry)
    return entry


INDEX = {
    "format": oapi_index.CACHE_FORMAT,
    "methods": [
        _m("FrameObj", "cFrameObj", "GetSection", [_p("Name"), _p("PropName", direction="inout"), _p("SAuto", direction="inout")]),
        _m("FrameObj", "cFrameObj", "SetSection", [_p("Name"), _p("PropName"), _p("ItemType", "eItemType", optional=True, default=0, py_type="int")]),
        _m("FrameObj", "cFrameObj", "GetNameList", [_p("NumberNames", "int", "inout"), _p("MyName", "str[]", "inout")]),
        _m("PointObj", "cPointObj", "GetNameList", [_p("NumberNames", "int", "inout"), _p("MyName", "str[]", "inout")]),
        _m("", "cSapModel", "GetModelFilename", [_p("IncludePath", "bool", optional=True, default=True)], returns="str"),
        _m("DatabaseTables", "cDatabaseTables", "GetTableForDisplayCSVFile", [_p("TableKey"), _p("csvFilePath")]),
        _m("Results", "cAnalysisResults", "JointDispl", [
            _p("Name"), _p("ItemTypeElm", "eItemTypeElm", py_type="int"),
            _p("NumberResults", "int", "inout"), _p("Obj", "str[]", "inout"), _p("U1", "float[]", "inout"),
        ]),
        _m("DatabaseTables", "cDatabaseTables", "GetTableForDisplayArray", [
            _p("TableKey"), _p("FieldKeyList", "str[]", "inout", py_type="list[str]"), _p("GroupName"),
            _p("TableVersion", "int", "inout"), _p("FieldsKeysIncluded", "str[]", "inout", py_type="list[str]"),
        ]),
        _m("", "cSapModel", "GetPresentUnits", [], returns="eUnits"),
        _m("DesignSteel", "cDesignSteel", "GetSummaryResults", [_p("Name"), _p("NumberItems", "int", "inout")]),
        _m("DesignResults.DesignForces", "cDesignForces", "BeamDesignForces", [_p("Name")]),
        _m("PointObj", "cPointObj", "GetCoordCartesian", [
            _p("Name"), _p("X", "float", "inout"), _p("Y", "float", "inout"), _p("Z", "float", "inout"),
            _p("CSys", optional=True, default="Global"),
        ]),
    ],
    "enums": {
        "eItemType": {"eItemType_Objects": 0, "eItemType_Group": 1, "eItemType_SelectedObjects": 2},
        "eItemTypeElm": {"eItemTypeElm_ObjectElm": 0, "eItemTypeElm_Element": 1},
    },
}


@pytest.fixture(autouse=True)
def fake_index(monkeypatch):
    monkeypatch.setattr(oapi_index, "load_index", lambda refresh=False: INDEX)
    monkeypatch.setattr(oapi.oapi_docs, "try_load_docs", lambda typelib=None: (None, None))


# --- index queries ---------------------------------------------------------


def test_read_only_rule():
    names = {e["name"]: e["read_only"] for e in INDEX["methods"]}
    assert names["FrameObj.GetSection"] and names["GetModelFilename"] and names["Results.JointDispl"]
    assert names["FrameObj.SetSection"] is False
    assert names["DatabaseTables.GetTableForDisplayCSVFile"] is False  # writes a file
    crash = _m("DesignShearWall", "cDesignShearWall", "GetPierSummaryResults", [])
    assert crash["read_only"] is False and "crash" in oapi_index.blocked_reason(crash)
    for name in ("DesignSteel.GetSummaryResults", "DesignResults.DesignForces.BeamDesignForces"):
        assert names[name] is False, name  # every Design* root stays closed (review B2/B3)


def test_design_methods_blocked_by_full_name_and_class_alias():
    for name in ("DesignSteel.GetSummaryResults", "cDesignSteel.GetSummaryResults", "SapModel.DesignSteel.GetSummaryResults"):
        with pytest.raises(com.EtabsError, match="Design\\* methods are not enabled"):
            oapi.call_oapi(name, {"Name": "B1"})
    d = asyncio.run(oapi.describe_oapi("DesignResults.DesignForces.BeamDesignForces"))
    assert d["callable_with_call_oapi"] is False and "get_design_summary" in d["blocked_reason"]
    assert "signature" in d  # still described


def test_search_ranks_and_filters():
    res = oapi_index.search(INDEX, "frameobj section")
    assert [m["name"] for m in res["methods"]] == ["FrameObj.GetSection", "FrameObj.SetSection"]
    assert oapi_index.search(INDEX, "section", read_only=True)["total_methods"] == 1
    assert oapi_index.search(INDEX, "itemtype")["enums"] == ["eItemType", "eItemTypeElm"]
    with pytest.raises(com.EtabsError):
        oapi_index.search(INDEX, "  ")


def test_resolve_forms_and_ambiguity():
    assert oapi_index.resolve(INDEX, "SapModel.FrameObj.GetSection")["class"] == "cFrameObj"
    assert oapi_index.resolve(INDEX, "cFrameObj.GetSection")["name"] == "FrameObj.GetSection"
    assert oapi_index.resolve(INDEX, "GetSection")["name"] == "FrameObj.GetSection"
    with pytest.raises(com.EtabsError, match="ambiguous"):
        oapi_index.resolve(INDEX, "GetNameList")
    with pytest.raises(com.EtabsError, match="No OAPI method"):
        oapi_index.resolve(INDEX, "FrameObj.Nope")


def test_describe_method_and_enum():
    d = asyncio.run(oapi.describe_oapi("FrameObj.SetSection"))
    assert d["signature"] == "int FrameObj.SetSection(str Name, str PropName, eItemType ItemType = 0)"
    assert d["params"][2]["enum_values"]["eItemType_Group"] == 1
    assert d["callable_with_call_oapi"] is False
    g = asyncio.run(oapi.describe_oapi("FrameObj.GetSection"))
    assert "-> [PropName, SAuto, ret]" in g["python_call"]
    assert asyncio.run(oapi.describe_oapi("eitemtype")) == {"kind": "enum", "name": "eItemType", "values": INDEX["enums"]["eItemType"]}


def test_search_tool_is_async_and_offline():
    res = asyncio.run(oapi.search_oapi("GetModelFilename"))
    assert res["methods"][0]["name"] == "GetModelFilename"


# --- argument mapping ------------------------------------------------------


def _entry(name):
    return oapi_index.resolve(INDEX, name)


def test_build_kwargs_by_name_list_and_enums():
    jd = _entry("Results.JointDispl")
    assert oapi.build_kwargs(jd, {"name": "P1", "ItemTypeElm": "Element"}, INDEX["enums"]) == {"Name": "P1", "ItemTypeElm": 1}
    assert oapi.build_kwargs(jd, ["P1", 0], INDEX["enums"]) == {"Name": "P1", "ItemTypeElm": 0}
    assert oapi.build_kwargs(jd, {"Name": "P1", "ItemTypeElm": 0, "U1": [1, 2.5]}, INDEX["enums"])["U1"] == [1.0, 2.5]
    with pytest.raises(com.EtabsError, match="needs: ItemTypeElm"):
        oapi.build_kwargs(jd, {"Name": "P1"}, INDEX["enums"])
    with pytest.raises(com.EtabsError, match="not a member"):
        oapi.build_kwargs(jd, {"Name": "P1", "ItemTypeElm": "Nope"}, INDEX["enums"])
    with pytest.raises(com.EtabsError, match="at most 5"):
        oapi.build_kwargs(jd, ["P1", 0, 1, [], [], 9], INDEX["enums"])
    assert oapi.build_kwargs(_entry("GetModelFilename"), None, INDEX["enums"]) == {}  # optional input


def test_build_kwargs_accepts_ref_inputs_like_get_table():
    gt = _entry("DatabaseTables.GetTableForDisplayArray")
    kw = oapi.build_kwargs(gt, {"TableKey": "Story Drifts", "FieldKeyList": ["Story", "Drift"], "GroupName": "All"}, INDEX["enums"])
    assert kw == {"TableKey": "Story Drifts", "FieldKeyList": ["Story", "Drift"], "GroupName": "All"}
    by_list = oapi.build_kwargs(gt, ["Story Drifts", [""], "All"], INDEX["enums"])  # comtypes positional order
    assert by_list == {"TableKey": "Story Drifts", "FieldKeyList": [""], "GroupName": "All"}
    with pytest.raises(com.EtabsError, match="needs: GroupName"):  # ref values stay optional, [in] do not
        oapi.build_kwargs(gt, {"TableKey": "X"}, INDEX["enums"])
    shaped = oapi.shape_result(gt, [("Story", "Drift"), 1, ("Story", "Drift"), 0], 200)
    assert shaped["outputs"]["FieldKeyList"] == ["Story", "Drift"]  # a ref value passed in also comes back


def test_build_kwargs_type_errors_name_the_parameter():
    gt = _entry("DatabaseTables.GetTableForDisplayArray")
    with pytest.raises(com.EtabsError, match="FieldKeyList must be a list"):
        oapi.build_kwargs(gt, {"TableKey": "X", "GroupName": "All", "FieldKeyList": "Story"}, INDEX["enums"])
    with pytest.raises(com.EtabsError, match="FieldKeyList must be text"):
        oapi.build_kwargs(gt, {"TableKey": "X", "GroupName": "All", "FieldKeyList": [1]}, INDEX["enums"])
    with pytest.raises(com.EtabsError, match="TableKey must be text"):
        oapi.build_kwargs(gt, {"TableKey": 5, "GroupName": "All"}, INDEX["enums"])
    with pytest.raises(com.EtabsError, match="TableVersion must be a whole number"):
        oapi.build_kwargs(gt, {"TableKey": "X", "GroupName": "All", "TableVersion": 1.5}, INDEX["enums"])
    with pytest.raises(com.EtabsError, match="IncludePath must be true/false"):
        oapi.build_kwargs(_entry("GetModelFilename"), {"IncludePath": "yes"}, INDEX["enums"])


def test_shape_result_names_outputs_checks_ret_and_truncates():
    gs = _entry("FrameObj.GetSection")
    assert oapi.shape_result(gs, ["B30x60", "", 0], 200) == {
        "return_code": 0, "outputs": {"PropName": "B30x60", "SAuto": ""},
    }
    with pytest.raises(com.EtabsError):
        oapi.shape_result(gs, ["", "", 1], 200)
    names = _entry("PointObj.GetNameList")
    shaped = oapi.shape_result(names, [3, ("a", "b", "c"), 0], 2)
    assert shaped["outputs"]["MyName"] == ["a", "b"] and shaped["truncated"] == {"MyName": 3}
    assert oapi.shape_result(_entry("GetModelFilename"), r"C:\m\A.EDB", 200) == {"value": r"C:\m\A.EDB"}


# --- call_oapi against a fake ETABS ---------------------------------------


class _Setup:
    def __init__(self):
        self.selected = {"DEAD"}

    def DeselectAllCasesAndCombosForOutput(self):
        self.selected = set()
        return 0

    def SetCaseSelectedForOutput(self, name, selected=True):
        self.selected.add(name)
        return 0

    def SetComboSelectedForOutput(self, name, selected=True):
        self.selected.add(name)
        return 0

    def GetCaseSelectedForOutput(self, name, *args):
        return [name in self.selected, 0]

    def GetComboSelectedForOutput(self, name, *args):
        return [name in self.selected, 0]


class _Names:
    def __init__(self, names):
        self.names = names

    def GetNameList(self, *args):
        return [len(self.names), tuple(self.names), 0]


class _Model:
    def __init__(self):
        self.units = 6
        self.unit_history: list[int] = []
        self.calls: list[tuple] = []
        model = self

        class FrameObj:
            def GetSection(self, **kw):
                model.calls.append(("GetSection", kw))
                return ["B30x60", "", 0]

            def SetSection(self, **kw):  # must never be reached
                raise AssertionError("write method called")

        class Results:
            Setup = _Setup()

            def JointDispl(self, **kw):
                model.calls.append(("JointDispl", kw, set(Results.Setup.selected)))
                return [1, ("P1",), (0.012,), 0]

        self.FrameObj = FrameObj()
        self.Results = Results()
        self.LoadCases = _Names(["DEAD", "LIVE"])
        self.RespCombo = _Names(["ULS"])

    def GetPresentUnits(self):
        return self.units

    def SetPresentUnits(self, units):
        self.unit_history.append(units)
        self.units = units
        return 0

    def GetModelFilename(self, include_path=True):
        return r"C:\models\A.EDB"


@pytest.fixture
def model(monkeypatch):
    m = _Model()
    monkeypatch.setattr(com, "sap_model", lambda: m)
    return m


def test_call_oapi_reads_with_kwargs(model):
    res = oapi.call_oapi("FrameObj.GetSection", {"Name": "B1"})
    assert res["outputs"] == {"PropName": "B30x60", "SAuto": ""}
    assert res["method"] == "FrameObj.GetSection"
    assert model.calls == [("GetSection", {"Name": "B1"})]


def test_call_oapi_refuses_writes_and_file_methods(model):
    for name in ("FrameObj.SetSection", "DatabaseTables.GetTableForDisplayCSVFile"):
        with pytest.raises(com.EtabsError, match="not a read-only"):
            oapi.call_oapi(name, {"Name": "B1", "PropName": "X"})
    assert model.calls == []


def test_call_oapi_results_selects_and_restores_output(model):
    res = oapi.call_oapi("Results.JointDispl", {"Name": "P1", "ItemTypeElm": "ObjectElm"}, load_combinations=["ULS"])
    assert res["outputs"]["U1"] == [0.012]
    _name, kw, selected_during = model.calls[0]
    assert kw == {"Name": "P1", "ItemTypeElm": 0} and selected_during == {"ULS"}
    assert model.Results.Setup.selected == {"DEAD"}  # engineer's selection is back


def test_call_oapi_get_present_units_reports_the_screen_units(model):
    model.units = 10  # engineer works in another preset
    res = oapi.call_oapi("GetPresentUnits")
    assert res["value"] == 10  # not 6 (kN-m-C) from inside units_guard
    assert model.units == 10 and model.unit_history == []  # never switched
    assert res["result_units"] is None


def test_call_oapi_cases_only_for_results(model):
    with pytest.raises(com.EtabsError, match="Results"):
        oapi.call_oapi("FrameObj.GetSection", {"Name": "B1"}, load_cases=["DEAD"])


# --- the real type library (skipped where ETABS is not installed) ----------


def _real_tlb() -> Path | None:
    try:
        return oapi_index.find_typelib()
    except Exception:
        return None


@pytest.mark.skipif(_real_tlb() is None, reason="ETABSv1.tlb not installed")
def test_real_typelib_index(monkeypatch):
    index = oapi_index.build_index(_real_tlb())
    for e in index["methods"]:
        e["read_only"] = oapi_index.is_read_method(e)
    names = {e["name"]: e for e in index["methods"]}
    assert len(names) > 1000
    gs = names["FrameObj.GetSection"]
    assert [p["direction"] for p in gs["params"]] == ["in", "inout", "inout"] and gs["read_only"]
    assert names["Results.FrameForce"]["params"][1]["type"] == "eItemTypeElm"
    assert names["Results.Setup.SetCaseSelectedForOutput"]["read_only"] is False
    assert names["Results.StoryDrifts"]["read_only"] and not names["DesignShearWall.GetPierSummaryResults"]["read_only"]
    assert index["enums"]["eItemType"]["eItemType_Group"] == 1

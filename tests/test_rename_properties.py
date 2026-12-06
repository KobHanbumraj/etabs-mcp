"""Tests for rename_properties (materials, frame sections, area sections)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from etabs_mcp import com
from etabs_mcp.tools.model import PropertyRename, rename_properties


class _FakePropTable:
    def __init__(self, names: list[str]):
        self.names = list(names)
        self.calls: list[tuple[str, str]] = []

    def GetNameList(self):
        return (len(self.names), tuple(self.names), 0)

    def ChangeName(self, old_name: str, new_name: str):
        self.calls.append((old_name, new_name))
        idx = self.names.index(old_name)
        self.names[idx] = new_name
        return 0


def _fake_model(*, locked: bool = False):
    refreshed = []
    model = SimpleNamespace(
        GetModelIsLocked=lambda: locked,
        GetPresentUnits=lambda: 12,
        PropMaterial=_FakePropTable(["FC240", "SS400"]),
        PropFrame=_FakePropTable(["ST100x100", "C200x200"]),
        PropArea=_FakePropTable(["S100_CIP", "S100_PC"]),
        View=SimpleNamespace(RefreshView=lambda *a: refreshed.append(a)),
    )
    return model, refreshed


def test_rename_properties_all_categories(monkeypatch):
    model, refreshed = _fake_model()
    monkeypatch.setattr(com, "sap_model", lambda: model)

    res = rename_properties(
        materials=[PropertyRename(old_name="FC240", new_name="FC240_CYL")],
        frame_sections=[PropertyRename(old_name="ST100x100", new_name="SC1_100x100")],
        area_sections=[
            PropertyRename(old_name="S100_CIP", new_name="S1_100"),
            PropertyRename(old_name="S100_PC", new_name="PS1_100"),
        ],
    )

    assert res["result_units"] is None
    assert res["model_present_units"]["preset"] == "Ton_m_C"
    assert res["materials"]["done"] == [{"old_name": "FC240", "new_name": "FC240_CYL"}]
    assert res["frame_sections"]["done"] == [{"old_name": "ST100x100", "new_name": "SC1_100x100"}]
    assert res["area_sections"]["done"] == [
        {"old_name": "S100_CIP", "new_name": "S1_100"},
        {"old_name": "S100_PC", "new_name": "PS1_100"},
    ]
    assert model.PropArea.names == ["S1_100", "PS1_100"]
    assert len(refreshed) == 1


def test_rename_properties_prevalidates_before_mutating(monkeypatch):
    model, refreshed = _fake_model()
    monkeypatch.setattr(com, "sap_model", lambda: model)

    with pytest.raises(com.EtabsError, match="does not exist"):
        rename_properties(
            area_sections=[
                PropertyRename(old_name="S100_CIP", new_name="S1_100"),
                PropertyRename(old_name="MISSING", new_name="PS1_100"),
            ]
        )

    assert model.PropArea.calls == []
    assert model.PropArea.names == ["S100_CIP", "S100_PC"]
    assert refreshed == []


def test_rename_properties_rejects_duplicate_target(monkeypatch):
    model, _ = _fake_model()
    monkeypatch.setattr(com, "sap_model", lambda: model)

    with pytest.raises(com.EtabsError, match="already exists"):
        rename_properties(area_sections=[PropertyRename(old_name="S100_CIP", new_name="S100_PC")])

    assert model.PropArea.calls == []


def test_rename_properties_rejects_locked_model(monkeypatch):
    model, _ = _fake_model(locked=True)
    monkeypatch.setattr(com, "sap_model", lambda: model)

    with pytest.raises(com.EtabsError, match="locked"):
        rename_properties(area_sections=[PropertyRename(old_name="S100_CIP", new_name="S1_100")])


def test_rename_properties_requires_at_least_one_category():
    with pytest.raises(com.EtabsError, match="Provide at least one"):
        rename_properties()

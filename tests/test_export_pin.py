"""export_model(text_e2k) changed GetModelFilename to the .e2k (live, ETABS 22.7.0, 2026-12-06),
which made get_context report pin_status 'mismatch' and would block write tools."""

from __future__ import annotations

import pytest

from etabs_mcp import com
from etabs_mcp.etabs_client import guards, session
from etabs_mcp.etabs_client.results import Target
from etabs_mcp.tools import export
from etabs_mcp.tools import session as session_tools


class FakeFile:
    def __init__(self, model: "FakeModel", rename_on_export: bool):
        self.model = model
        self.rename_on_export = rename_on_export
        self.saved: list[str | None] = []
        self.opened: list[str] = []

    def ExportFile(self, path, file_type):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("$ fake e2k\n")
        if self.rename_on_export:
            self.model.filename = path
        return 0

    def Save(self, path=None):
        self.saved.append(path)
        if path:
            self.model.filename = path
        return 0

    def OpenFile(self, path):
        self.opened.append(path)
        self.model.filename = path
        return 0


class FakeModel:
    def __init__(self, filename: str, rename_on_export: bool = True):
        self.filename = filename
        self.File = FakeFile(self, rename_on_export)

    def GetModelFilename(self, include_path=True):
        return self.filename

    def GetVersion(self):
        return ["22.7.0", 22.7, 0]

    def GetModelIsLocked(self):
        return False

    def GetPresentUnits(self):
        return 6

    def GetPresentUnits_2(self):
        return [6, 5, 2, 0]


@pytest.fixture(autouse=True)
def _clean():
    session.clear_pin()
    yield
    session.clear_pin()


@pytest.fixture
def model(tmp_path, monkeypatch):
    edb = tmp_path / "Tower.EDB"
    edb.write_bytes(b"edb")
    m = FakeModel(str(edb))
    monkeypatch.setattr(com, "sap_model", lambda: m)
    return m


def _pin_matches(model) -> bool:
    pinned = Target(pid=1, model_path=str(model.edb), session_id=session.SESSION_ID)
    current = Target(pid=1, model_path=session.resolve_model_path(model), session_id=session.SESSION_ID)
    try:
        guards.require_target(pinned, current)
    except Exception:
        return False
    return True


def test_e2k_export_keeps_model_path_and_pin(model, tmp_path):
    edb = model.filename
    model.edb = edb
    out = tmp_path / "out" / "Tower.e2k"
    res = export.export_model(mode="text_e2k", output_path=str(out))

    assert model.filename == str(out.resolve())  # what ETABS reports after the export
    assert res["exists"] is True
    assert res["model_file"] == session.resolve_model_path(model)
    assert guards._norm_path(res["model_file"]) == guards._norm_path(edb)
    assert res["etabs_reports_model_file"] == str(out.resolve())
    assert "note" in res
    assert _pin_matches(model)


def test_in_place_save_after_e2k_export_goes_to_edb(model, tmp_path):
    edb = model.filename
    export.export_model(mode="text_e2k", output_path=str(tmp_path / "Tower.e2k"))
    res = session_tools.save_model()
    assert guards._norm_path(model.File.saved[0]) == guards._norm_path(edb)
    assert res["saved_to_edb_after_export"] is True
    assert guards._norm_path(res["saved"]) == guards._norm_path(edb)


def test_export_without_rename_changes_nothing(tmp_path, monkeypatch):
    edb = tmp_path / "Tower.EDB"
    edb.write_bytes(b"edb")
    m = FakeModel(str(edb), rename_on_export=False)
    monkeypatch.setattr(com, "sap_model", lambda: m)
    res = export.export_model(mode="db_xml", output_path=str(tmp_path / "Tower.xml"))
    assert "etabs_reports_model_file" not in res and "note" not in res
    session_tools.save_model()
    assert m.File.saved == [None]  # plain in-place save


def test_opening_the_exported_e2k_is_not_mapped_back(model, tmp_path):
    e2k = tmp_path / "Tower.e2k"
    export.export_model(mode="text_e2k", output_path=str(e2k))
    session_tools.open_model(path=str(e2k.resolve()), discard_unsaved_changes=True)
    assert guards._norm_path(session.resolve_model_path(model)) == guards._norm_path(str(e2k.resolve()))
    session_tools.save_model()
    assert model.File.saved == [None]


def test_unsaved_model_export_is_not_mapped(tmp_path, monkeypatch):
    m = FakeModel("")
    monkeypatch.setattr(com, "sap_model", lambda: m)
    res = export.export_model(mode="text_e2k", output_path=str(tmp_path / "New.e2k"))
    assert "etabs_reports_model_file" not in res
    assert session.export_renamed_from(m) is None

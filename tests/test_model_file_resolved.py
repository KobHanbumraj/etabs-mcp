"""Tools that report `model_file` show the .EDB, not the '.$et' sidecar ETABS reports after a save."""

from __future__ import annotations

from etabs_mcp.tools import design, view


class _Model:
    def __init__(self, full: str, short: str, folder: str):
        self.full, self.short, self.folder = full, short, folder

    def GetModelFilename(self, include_path=True):
        return self.full if include_path else self.short

    def GetModelFilepath(self):
        return self.folder


def test_et_sidecar_reported_as_edb(tmp_path):
    edb = tmp_path / "RC_DEMO_3F.EDB"
    edb.write_bytes(b"")
    model = _Model(str(tmp_path / "RC_DEMO_3F.$et"), "RC_DEMO_3F.$et", str(tmp_path))
    for reported in (view._safe_model_filename(model), design._model_file(model)):
        assert reported.lower().endswith(".edb")
        assert "$et" not in reported


def test_untitled_and_plain_edb_unchanged(tmp_path):
    untitled = _Model("(Untitled)", "(Untitled)", "")
    assert view._safe_model_filename(untitled) == "(Untitled)"
    assert design._model_file(untitled) == "(Untitled)"
    edb = tmp_path / "A.EDB"
    plain = _Model(str(edb), "A.EDB", str(tmp_path))
    assert view._safe_model_filename(plain).lower().endswith("a.edb")

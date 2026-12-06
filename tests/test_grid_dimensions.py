"""Unit tests for grid dimension lines and bubble size in set_grids_stories (no ETABS needed)."""

from __future__ import annotations

import asyncio

import pytest

from etabs_mcp import com, server  # noqa: F401
from etabs_mcp.app import mcp
from etabs_mcp.tools.model import (
    _apply_grid_bubble_size,
    _apply_grid_dimensions,
    _build_grid_dimension_rows,
)


class _FakeDB:
    def __init__(self, tables: dict[str, tuple[int, list[str], list[dict[str, str]]]]):
        self.tables = tables
        self.staged: dict[str, tuple[int, list[str], list[str]]] = {}

    def GetTableForEditingArray(self, table_key: str, _group: str):
        ver, fields, rows = self.tables[table_key]
        flat = [r.get(col, "") for r in rows for col in fields]
        return [ver, fields, len(rows), flat, 0]

    def SetTableForEditingArray(self, table_key: str, version: int, fields: list[str], num_records: int, flat: list[str]):
        assert len(flat) == num_records * len(fields)
        self.staged[table_key] = (version, list(fields), list(flat))
        return 0

    def ApplyEditedTables(self, _fill_empty: bool):
        for key, (ver, fields, flat) in self.staged.items():
            nf = len(fields)
            n = len(flat) // nf if nf else 0
            rows = [dict(zip(fields, flat[i * nf : (i + 1) * nf])) for i in range(n)]
            self.tables[key] = (ver, fields, rows)
        self.staged.clear()
        return [0, 0, 0, 0, "ok", 0]


def test_build_grid_dimension_rows_default_and_overall():
    rows, x_bays, y_bays = _build_grid_dimension_rows(
        grid_system="G1",
        xs=[8.0, 0.0, 3.5, 3.5],  # unsorted + duplicate
        ys=[0.0, 4.0, 7.5],
        offset_m=1.2,
        include_overall=True,
        x_dim_side="top",
        y_dim_side="left",
    )
    assert (x_bays, y_bays) == (2, 2)
    # 2 Y bays + 1 Y overall + 2 X bays + 1 X overall = 6
    assert len(rows) == 6

    y_overall = rows[2]
    assert (y_overall["DrawnX1"], y_overall["DrawnY1"], y_overall["DrawnY2"]) == ("0", "0", "7.5")
    assert (y_overall["DisplayX1"], y_overall["DisplayX2"]) == ("-2.4", "-2.4")

    x_overall = rows[5]
    assert (x_overall["DrawnX1"], x_overall["DrawnX2"], x_overall["DrawnY1"]) == ("0", "8", "7.5")
    assert (x_overall["DisplayY1"], x_overall["DisplayY2"]) == ("9.9", "9.9")


def test_build_grid_dimension_rows_bottom_and_right():
    rows, x_bays, y_bays = _build_grid_dimension_rows(
        grid_system="G1",
        xs=[1.0, 5.0],
        ys=[2.0, 6.0],
        offset_m=1.0,
        include_overall=True,  # only 2 lines per axis -> no overall dim needed
        x_dim_side="bottom",
        y_dim_side="right",
    )
    assert (x_bays, y_bays) == (1, 1)
    assert len(rows) == 2
    y_dim, x_dim = rows
    assert (y_dim["DrawnX1"], y_dim["DisplayX1"]) == ("5", "6")
    assert (x_dim["DrawnY1"], x_dim["DisplayY1"]) == ("2", "1")


def test_apply_grid_dimensions_preserves_other_systems_and_user_dims():
    fields = [
        "GridSystem",
        "DrawnX1",
        "DrawnY1",
        "DrawnX2",
        "DrawnY2",
        "DisplayX1",
        "DisplayY1",
        "DisplayX2",
        "DisplayY2",
        "GUID",
    ]
    existing = [
        {"GridSystem": "G1", "DrawnX1": "0", "DrawnY1": "0", "DrawnX2": "4", "DrawnY2": "0", "DisplayX1": "0", "DisplayY1": "5", "DisplayX2": "4", "DisplayY2": "5", "GUID": "old-g1"},
        {"GridSystem": "G2", "DrawnX1": "10", "DrawnY1": "0", "DrawnX2": "15", "DrawnY2": "0", "DisplayX1": "10", "DisplayY1": "5", "DisplayX2": "15", "DisplayY2": "5", "GUID": "keep-g2"},
        {"GridSystem": "", "DrawnX1": "0", "DrawnY1": "0", "DrawnX2": "2", "DrawnY2": "0", "DisplayX1": "0", "DisplayY1": "-1", "DisplayX2": "2", "DisplayY2": "-1", "GUID": "keep-user"},
    ]
    db = _FakeDB({"Dimension Line Object Geometry": (1, fields, existing)})

    res = _apply_grid_dimensions(
        db=db,
        grid_system="G1",
        xs=[0.0, 3.0, 7.0],
        ys=[0.0, 4.0],
        offset_m=1.0,
        include_overall=False,
        x_dim_side="top",
        y_dim_side="left",
    )
    assert res["count"] == 3
    saved = db.tables["Dimension Line Object Geometry"][2]
    assert [r["GUID"] for r in saved[:2]] == ["keep-g2", "keep-user"]
    assert len(saved) == 5

    # Re-applying should be idempotent (no duplicate G1 rows)
    _apply_grid_dimensions(
        db=db,
        grid_system="G1",
        xs=[0.0, 3.0, 7.0],
        ys=[0.0, 4.0],
        offset_m=1.0,
        include_overall=False,
        x_dim_side="top",
        y_dim_side="left",
    )
    assert len(db.tables["Dimension Line Object Geometry"][2]) == 5


def test_apply_grid_bubble_size():
    fields = ["Tower", "Name", "Type", "BubbleSize"]
    db = _FakeDB(
        {
            "Grid Definitions - General": (
                2,
                fields,
                [{"Tower": "T1", "Name": "G1", "Type": "Cartesian", "BubbleSize": "1.25"}],
            )
        }
    )
    out = _apply_grid_bubble_size(db, "G1", 0.7)
    assert out["bubble_size_m"] == 0.7
    assert db.tables["Grid Definitions - General"][2][0]["BubbleSize"] == "0.7"

    with pytest.raises(com.EtabsError):
        _apply_grid_bubble_size(db, "NO_SUCH_GRID", 0.7)


def test_set_grids_stories_schema_exposes_dimension_parameters():
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    props = tools["set_grids_stories"].inputSchema["properties"]
    for key in ("add_dimensions", "dim_offset_m", "include_overall_dim", "x_dim_side", "y_dim_side", "bubble_size_m"):
        assert key in props

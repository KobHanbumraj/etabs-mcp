"""Read-only model queries."""

from __future__ import annotations

from typing import Literal

from .. import com
from ..app import columns, page, tool
from ..etabs_client import units

_OBJECT_TYPES = {1: "point", 2: "frame", 3: "cable", 4: "tendon", 5: "area", 6: "solid", 7: "link"}


def _names(result, action: str) -> list[str]:
    _count, names = com.check(result, action)
    return list(names or ())


def _resolve_story(model, story: str) -> str:
    """Return the model's spelling of `story` (case-insensitive; 'Base' included), or raise.

    Without this an unknown story silently returned everything (points) or nothing (frames).
    """
    stories = list(com.check(model.Story.GetStories_2(), "Story.GetStories_2")[2] or ())
    for name in ["Base", *stories]:
        if name.casefold() == story.casefold():
            return name
    raise com.EtabsError(f"Unknown story {story!r}. Stories: {', '.join(['Base', *stories])}")


@tool()
def get_stories() -> dict:
    """List stories with elevation and height (m)."""
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        base, _n, names, elevations, heights, master, similar, _sa, _sh, _color = com.check(
            model.Story.GetStories_2(), "Story.GetStories_2"
        )
    return {
        **units.units_metadata(prev_units, in_guard=True),
        "base_elevation": base,
        "stories": columns(name=names, elevation=elevations, height=heights, is_master=master, similar_to=similar),
    }


@tool()
def list_objects(
    object_type: Literal["frames", "areas", "points"],
    story: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict:
    """List frame, area (slab/wall), or point objects with coordinates (m)."""
    model = com.sap_model()
    if story:
        story = _resolve_story(model, story)

    if object_type == "frames":
        with units.units_guard(model) as prev_units:
            r = com.check(model.FrameObj.GetAllFrames(), "FrameObj.GetAllFrames")
        rows = columns(
            name=r[1],
            section=r[2],
            story=r[3],
            point_i=r[4],
            point_j=r[5],
            xi=r[6],
            yi=r[7],
            zi=r[8],
            xj=r[9],
            yj=r[10],
            zj=r[11],
            angle=r[12],
        )
        if story:
            rows = [row for row in rows if row["story"] == story]
        return {**units.units_metadata(prev_units, in_guard=True), "object_type": "frames", **page(rows, limit, offset)}

    if object_type == "areas":
        if story:
            names = _names(model.AreaObj.GetNameListOnStory(story), "AreaObj.GetNameListOnStory")
        else:
            names = _names(model.AreaObj.GetNameList(), "AreaObj.GetNameList")
        result = page(names, limit, offset)
        items = []
        for name in result["items"]:
            (prop,) = com.check(model.AreaObj.GetProperty(name), "AreaObj.GetProperty")
            _n, points = com.check(model.AreaObj.GetPoints(name), "AreaObj.GetPoints")
            items.append({"name": name, "property": prop, "points": list(points or ())})
        result["items"] = items
        return {
            **units.screen_units_metadata(model),
            "object_type": "areas",
            **result,
        }

    if story:
        point_names = _names(model.PointObj.GetNameListOnStory(story), "PointObj.GetNameListOnStory")
    else:
        point_names = _names(model.PointObj.GetNameList(), "PointObj.GetNameList")
    with units.units_guard(model) as prev_units:
        result = page(point_names, limit, offset)
        items = []
        for name in result["items"]:
            x, y, z = com.check(model.PointObj.GetCoordCartesian(name), "PointObj.GetCoordCartesian")
            items.append({"name": name, "x": x, "y": y, "z": z})
        result["items"] = items
    return {**units.units_metadata(prev_units, in_guard=True), "object_type": "points", **result}


@tool()
def list_properties() -> dict:
    """List material, frame-section and area (slab/wall) property names."""
    model = com.sap_model()
    return {
        **units.screen_units_metadata(model),
        "materials": _names(model.PropMaterial.GetNameList(), "PropMaterial.GetNameList"),
        "frame_sections": _names(model.PropFrame.GetNameList(), "PropFrame.GetNameList"),
        "area_properties": _names(model.PropArea.GetNameList(), "PropArea.GetNameList"),
    }


@tool()
def list_loads() -> dict:
    """List load pattern, load case and load combination names."""
    model = com.sap_model()
    return {
        **units.screen_units_metadata(model),
        "load_patterns": _names(model.LoadPatterns.GetNameList(), "LoadPatterns.GetNameList"),
        "load_cases": _names(model.LoadCases.GetNameList(), "LoadCases.GetNameList"),
        "load_combinations": _names(model.RespCombo.GetNameList(), "RespCombo.GetNameList"),
    }


@tool()
def get_selection() -> list[dict]:
    """Return the objects the user currently has selected in ETABS."""
    model = com.sap_model()
    _n, types, names = com.check(model.SelectObj.GetSelected(), "SelectObj.GetSelected")
    return [{"type": _OBJECT_TYPES.get(t, str(t)), "name": n} for t, n in zip(types or (), names or ())]


@tool()
def list_tables(search: str = "") -> list[dict]:
    """List database tables that currently have data (Display > Show Tables)."""
    model = com.sap_model()
    _n, keys, names, _import = com.check(model.DatabaseTables.GetAvailableTables(), "DatabaseTables.GetAvailableTables")
    needle = search.lower()
    return [{"key": k, "name": n} for k, n in zip(keys or (), names or ()) if needle in f"{k} {n}".lower()]


@tool()
def table_fields(table_key: str) -> dict:
    """Inspect field keys, display names, descriptions and units of a database table."""
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        version, _n, keys, names, descs, field_units, importable = com.check(
            model.DatabaseTables.GetAllFieldsInTable(table_key),
            f"DatabaseTables.GetAllFieldsInTable({table_key})",
        )
    fields = []
    for k, n, d, u, imp in zip(keys or (), names or (), descs or (), field_units or (), importable or ()):
        unit_str = (u or "").strip()
        fields.append(
            {
                "key": k,
                "name": n,
                "description": d or "",
                "units": unit_str if unit_str else None,
                "units_reported": bool(unit_str),
                "importable": bool(imp),
            }
        )
    return {
        **units.units_metadata(prev_units, in_guard=True),
        "table_key": table_key,
        "table_version": version,
        "units_context": com.UNITS,
        "fields": fields,
    }


def split_table(fields, count: int, data) -> list[dict]:
    width = len(fields)
    if not width:
        return []
    return [dict(zip(fields, data[i * width : (i + 1) * width])) for i in range(count)]


@tool(modifies_model=False, touches_gui=True, destructive=False, idempotent=True)
def get_table(
    table_key: str,
    load_cases: list[str] | None = None,
    load_combinations: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Read one database table (key from list_tables). Values are strings, units kN-m.

    load_cases / load_combinations choose which results the table shows. Providing
    either one changes the table display selection in ETABS.
    """
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        db = model.DatabaseTables
        if load_cases is not None or load_combinations is not None:
            com.check(db.SetLoadCasesSelectedForDisplay(load_cases or [""]), "SetLoadCasesSelectedForDisplay")
            com.check(
                db.SetLoadCombinationsSelectedForDisplay(load_combinations or [""]),
                "SetLoadCombinationsSelectedForDisplay",
            )
        _keys, _version, fields, count, data = com.check(
            db.GetTableForDisplayArray(table_key, [""], "All"), f"GetTableForDisplayArray({table_key})"
        )
    return {**units.units_metadata(prev_units, in_guard=True), **page(split_table(list(fields or ()), count, list(data or ())), limit, offset)}


@tool(modifies_model=False, touches_gui=True, destructive=False, idempotent=True)
def select_frames(names: list[str], clear_first: bool = True) -> dict:
    """Highlight frame objects in the ETABS window (does not modify the model)."""
    model = com.sap_model()
    if clear_first:
        com.check(model.SelectObj.ClearSelection(), "SelectObj.ClearSelection")
    for name in names:
        com.check(model.FrameObj.SetSelected(name, True), f"FrameObj.SetSelected({name})")
    com.check(model.View.RefreshView(0, False), "View.RefreshView")
    return {**units.screen_units_metadata(model), "selected": len(names)}

"""Read-only model auditing and 3-way revision diff preview."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, Field

from .. import com
from ..app import columns, tool
from ..etabs_client import units
from .design import _DESIGN_ORIENTATION, _frame_orientation, _model_file
from .query import _names

# eLoadCaseType (verified in comtypes.gen.ETABSv1 for ETABS 22.7.0)
_CASE_TYPE_NAMES: dict[int, str] = {
    1: "LinearStatic",
    2: "NonlinearStatic",
    3: "Modal",
    4: "ResponseSpectrum",
    5: "LinearHistory",
    6: "NonlinearHistory",
    7: "LinearDynamic",
    8: "NonlinearDynamic",
    9: "MovingLoad",
    10: "Buckling",
    11: "SteadyState",
    12: "PowerSpectralDensity",
    13: "LinearStaticMultiStep",
    14: "HyperStatic",
}

# LoadCases sub-objects tried for each case type. All readers that succeed are unioned
# (a reader can return 0 loads for a case it does not own, e.g. StaticNonlinear on a
# staged-construction case). Types without a reader are reported as unread.
_HISTORY_READERS = ("ModHistLinear", "ModHistNonlinear", "DirHistLinear", "DirHistNonlinear")
_CASE_READERS: dict[int, tuple[str, ...]] = {
    1: ("StaticLinear",),
    2: ("StaticNonlinear", "StaticNonlinearStaged"),
    3: ("ModalEigen", "ModalRitz"),
    4: ("ResponseSpectrum",),
    5: _HISTORY_READERS,
    6: _HISTORY_READERS,
    7: _HISTORY_READERS,
    8: _HISTORY_READERS,
}

# Index of the LoadName array in each GetLoads output list (return code removed).
_LOAD_NAME_INDEX: dict[str, int] = {
    "StaticLinear": 2,  # NumberLoads, LoadType, LoadName, SF
    "StaticNonlinear": 2,  # NumberLoads, LoadType, LoadName, SF
    "ModalEigen": 2,  # NumberLoads, LoadType, LoadName, TargetPar, StaticCorrect
    "ModalRitz": 2,  # NumberLoads, LoadType, LoadName, RitzMaxCyc, TargetPar
    "ResponseSpectrum": 1,  # NumberLoads, LoadName, Func, SF, CSys, Ang
    "ModHistLinear": 2,  # NumberLoads, LoadType, LoadName, Func, SF, Tf, At, CSys, Ang
    "ModHistNonlinear": 2,
    "DirHistLinear": 2,
    "DirHistNonlinear": 2,
}
_STAGE_MYNAME_INDEX = 7  # GetStageData_2: Stage, NumberOperations, Operation, ObjectType, ObjectName, Age, MyType, MyName, SF


class _ReadFailed(Exception):
    pass


def _ok_outputs(res) -> list:
    if not isinstance(res, (list, tuple)) or not res:
        raise _ReadFailed(f"unexpected result {res!r}")
    if res[-1] != 0:
        raise _ReadFailed(f"rc {res[-1]}")
    return list(res[:-1])


def _case_type(load_cases_obj, case: str) -> tuple[int | None, str]:
    errors: list[str] = []
    for method in ("GetTypeOAPI_1", "GetTypeOAPI"):
        fn = getattr(load_cases_obj, method, None)
        if fn is None:
            errors.append(f"{method}=missing")
            continue
        try:
            out = _ok_outputs(fn(case))
            return int(out[0]), ""
        except _ReadFailed as exc:
            errors.append(f"{method}={exc}")
        except Exception as exc:
            errors.append(f"{method}=exception {type(exc).__name__}: {exc}")
    return None, "case type unreadable: " + ", ".join(errors)


def _reader_load_names(load_cases_obj, reader: str, case: str) -> list[str]:
    sub = getattr(load_cases_obj, reader)
    if reader == "StaticNonlinearStaged":
        n_stages = int(_ok_outputs(sub.GetStageDefinitions_2(case))[0] or 0)
        names: list[str] = []
        for stage in range(1, n_stages + 1):
            out = _ok_outputs(sub.GetStageData_2(case, stage))
            names.extend(out[_STAGE_MYNAME_INDEX] or ())
        return names
    out = _ok_outputs(sub.GetLoads(case))
    return list(out[_LOAD_NAME_INDEX[reader]] or ())


def _read_case_pattern_usage(model, load_cases: list[str], load_patterns: list[str]) -> tuple[list[str], list[dict[str, Any]]]:
    """Load patterns referenced by at least one load case, and the cases that could not be read.

    Only names that are load patterns count (response-spectrum / modal entries such as
    'U1' or 'Accel' are ignored). Returns `(sorted used patterns, unread cases)`.
    """
    lc = model.LoadCases
    pattern_set = set(load_patterns)
    used: set[str] = set()
    unread: list[dict[str, Any]] = []
    for case in load_cases:
        ctype, type_error = _case_type(lc, case)
        if ctype is None:
            unread.append({"case": case, "case_type": None, "reason": type_error})
            continue
        type_name = _CASE_TYPE_NAMES.get(ctype, str(ctype))
        readers = _CASE_READERS.get(ctype)
        if not readers:
            unread.append(
                {"case": case, "case_type": type_name, "reason": f"no load-assignment reader for case type {ctype} ({type_name})"}
            )
            continue
        read_ok = False
        errors: list[str] = []
        for reader in readers:
            try:
                names = _reader_load_names(lc, reader, case)
            except _ReadFailed as exc:
                errors.append(f"{reader}={exc}")
                continue
            except Exception as exc:
                errors.append(f"{reader}=exception {type(exc).__name__}: {exc}")
                continue
            read_ok = True
            used.update(n for n in names if n in pattern_set)
        if not read_ok:
            unread.append({"case": case, "case_type": type_name, "reason": "all readers failed: " + ", ".join(errors)})
    return sorted(used), unread


def _geom_orientation(dxy: float, dz: float) -> str:
    if dxy < 0.05 and dz >= 0.05:
        return "column"
    if dz < 0.05:
        return "beam" if dxy >= 0.05 else "unknown"
    return "brace"


_AREA_WALL = 1  # eAreaDesignOrientation.Wall
_WALL_TOL_M = 0.05

Point3 = tuple[float, float, float]


def _wall_polygons(res: list) -> list[dict[str, Any]]:
    """Walls from AreaObj.GetAllAreas outputs: [{"name", "points": [(x, y, z), ...]}].

    PointDelimiter holds, per area, the index of its last boundary point; a cumulative
    count (one past the last point) is accepted too.
    """
    _n, names, orients, n_pts, delims, _pnames, xs, ys, zs = res
    names, orients, delims = list(names or ()), list(orients or ()), [int(d) for d in (delims or ())]
    xs, ys, zs = list(xs or ()), list(ys or ()), list(zs or ())
    total = int(n_pts or len(xs))
    cumulative = bool(delims) and delims[-1] == total
    walls: list[dict[str, Any]] = []
    start = 0
    for name, orient, delim in zip(names, orients, delims):
        stop = delim if cumulative else delim + 1
        if int(orient) == _AREA_WALL and stop - start >= 3:
            walls.append(
                {"name": str(name), "points": [(float(xs[k]), float(ys[k]), float(zs[k])) for k in range(start, stop)]}
            )
        start = stop
    return walls


def _point_on_wall(p: Point3, wall: list[Point3], tol: float = _WALL_TOL_M) -> bool:
    """True if `p` lies in the wall's plane (within tol) and inside or on its boundary."""
    # Newell normal (robust for any planar polygon)
    nx = ny = nz = 0.0
    for k, a in enumerate(wall):
        b = wall[(k + 1) % len(wall)]
        nx += (a[1] - b[1]) * (a[2] + b[2])
        ny += (a[2] - b[2]) * (a[0] + b[0])
        nz += (a[0] - b[0]) * (a[1] + b[1])
    norm = math.sqrt(nx * nx + ny * ny + nz * nz)
    if norm < 1e-12:
        return False
    nx, ny, nz = nx / norm, ny / norm, nz / norm
    o = wall[0]
    if abs((p[0] - o[0]) * nx + (p[1] - o[1]) * ny + (p[2] - o[2]) * nz) > tol:
        return False
    # 2D basis in the plane: e1 along the first non-degenerate edge, e2 = n x e1
    e1 = None
    for b in wall[1:]:
        d = (b[0] - o[0], b[1] - o[1], b[2] - o[2])
        length = math.sqrt(d[0] ** 2 + d[1] ** 2 + d[2] ** 2)
        if length > 1e-9:
            e1 = (d[0] / length, d[1] / length, d[2] / length)
            break
    if e1 is None:
        return False
    e2 = (ny * e1[2] - nz * e1[1], nz * e1[0] - nx * e1[2], nx * e1[1] - ny * e1[0])

    def uv(q: Point3) -> tuple[float, float]:
        d = (q[0] - o[0], q[1] - o[1], q[2] - o[2])
        return d[0] * e1[0] + d[1] * e1[1] + d[2] * e1[2], d[0] * e2[0] + d[1] * e2[1] + d[2] * e2[2]

    pu, pv = uv(p)
    poly = [uv(q) for q in wall]
    inside = False
    for k, (au, av) in enumerate(poly):
        bu, bv = poly[(k + 1) % len(poly)]
        # on the boundary (within tol)?
        du, dv = bu - au, bv - av
        seg2 = du * du + dv * dv
        t = 0.0 if seg2 < 1e-18 else max(0.0, min(1.0, ((pu - au) * du + (pv - av) * dv) / seg2))
        if math.hypot(pu - (au + t * du), pv - (av + t * dv)) <= tol:
            return True
        if (av > pv) != (bv > pv) and pu < au + (pv - av) * du / dv:
            inside = not inside
    return inside


class IncomingFrame(BaseModel):
    source_id: str = Field(description="Stable source ID (e.g. DWG handle or PDF markup ID)")
    start: tuple[float, float, float] = Field(description="Start (x, y, z) in metres")
    end: tuple[float, float, float] = Field(description="End (x, y, z) in metres")
    story: str = ""
    section: str = ""


class ImportedFrameRecord(BaseModel):
    source_id: str
    etabs_name: str
    start: tuple[float, float, float]
    end: tuple[float, float, float]
    story: str = ""
    section: str = ""


def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _coords_equal(
    a_start: tuple[float, float, float],
    a_end: tuple[float, float, float],
    b_start: tuple[float, float, float],
    b_end: tuple[float, float, float],
    tol: float,
) -> tuple[bool, bool, bool]:
    """Compare endpoints directly (returns `(both_match, start_match, end_match)`)."""
    sm = _dist3(a_start, b_start) <= tol
    em = _dist3(a_end, b_end) <= tol
    return (sm and em), sm, em


def _endpoint_distance(
    a_start: tuple[float, float, float],
    a_end: tuple[float, float, float],
    b_start: tuple[float, float, float],
    b_end: tuple[float, float, float],
) -> float:
    """Minimum max-endpoint distance accounting for reversed I/J orientation."""
    direct = max(_dist3(a_start, b_start), _dist3(a_end, b_end))
    flipped = max(_dist3(a_start, b_end), _dist3(a_end, b_start))
    return min(direct, flipped)


def _audit_data(
    *,
    base_elevation: float,
    frames: list[dict[str, Any]],
    points: list[dict[str, Any]],
    restraints: dict[str, list[bool]],
    load_patterns: list[str],
    load_cases: list[str],
    load_combos: list[str],
    min_column_spacing_m: float = 0.50,
    used_load_patterns: Iterable[str] | None = None,
    walls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure audit over plain data.

    `used_load_patterns`: patterns referenced by at least one load case. When omitted,
    patterns are matched to load cases by name (legacy behaviour).
    `walls`: [{"name", "points": [(x, y, z), ...]}]; a frame end on a wall (in its plane,
    inside or on its edge) is supported. None = walls unknown (not checked).
    """
    missing_sections: list[dict[str, Any]] = []
    tilted_columns: list[dict[str, Any]] = []
    columns_list: list[dict[str, Any]] = []
    point_degree: dict[str, int] = {}

    for f in frames:
        pi, pj = f["point_i"], f["point_j"]
        point_degree[pi] = point_degree.get(pi, 0) + 1
        point_degree[pj] = point_degree.get(pj, 0) + 1

        if not str(f.get("section") or "").strip():
            missing_sections.append({"frame": f["name"], "story": f["story"]})

        xi, yi, zi = float(f["xi"]), float(f["yi"]), float(f["zi"])
        xj, yj, zj = float(f["xj"]), float(f["yj"]), float(f["zj"])
        dxy = math.hypot(xj - xi, yj - yi)
        dz = abs(zj - zi)
        if dxy < 0.05 and dz >= 0.05:
            columns_list.append(
                {
                    "name": f["name"],
                    "story": f["story"],
                    "x": (xi + xj) / 2.0,
                    "y": (yi + yj) / 2.0,
                    "z_bot": min(zi, zj),
                    "z_top": max(zi, zj),
                }
            )
        elif 0.05 <= dxy < 0.50 and dz >= 1.0:
            tilted_columns.append(
                {
                    "frame": f["name"],
                    "story": f["story"],
                    "horizontal_offset_m": round(dxy, 4),
                    "height_m": round(dz, 4),
                }
            )

    # Base points without translational restraint
    unrestrained_base_points: list[dict[str, Any]] = []
    restrained_pts: set[str] = set()
    for p in points:
        pname = p["name"]
        r = restraints.get(pname, [False] * 6)
        has_trans = any(bool(x) for x in r[:3])
        if has_trans:
            restrained_pts.add(pname)
        if float(p["z"]) <= base_elevation + 0.05 and not has_trans and point_degree.get(pname, 0) > 0:
            unrestrained_base_points.append(
                {"point": pname, "x": round(float(p["x"]), 4), "y": round(float(p["y"]), 4), "z": round(float(p["z"]), 4)}
            )

    # Close columns on the same story
    close_columns: list[dict[str, Any]] = []
    by_story: dict[str, list[dict[str, Any]]] = {}
    for c in columns_list:
        by_story.setdefault(c["story"], []).append(c)
    for st, cols in by_story.items():
        for i in range(len(cols)):
            for j in range(i + 1, len(cols)):
                d = math.hypot(cols[i]["x"] - cols[j]["x"], cols[i]["y"] - cols[j]["y"])
                if d < min_column_spacing_m:
                    close_columns.append(
                        {"story": st, "column_a": cols[i]["name"], "column_b": cols[j]["name"], "distance_m": round(d, 4)}
                    )

    # Discontinuous upper-story columns (no column below landing within 0.15 m)
    discontinuous_columns: list[dict[str, Any]] = []
    for c in columns_list:
        if c["z_bot"] <= base_elevation + 0.15:
            continue
        has_below = any(
            abs(other["z_top"] - c["z_bot"]) <= 0.15 and math.hypot(other["x"] - c["x"], other["y"] - c["y"]) <= 0.15
            for other in columns_list
            if other["name"] != c["name"]
        )
        if not has_below:
            discontinuous_columns.append(
                {
                    "frame": c["name"],
                    "story": c["story"],
                    "x": round(c["x"], 4),
                    "y": round(c["y"], 4),
                    "z_bot": round(c["z_bot"], 4),
                }
            )

    # Floating frame ends (degree == 1, not restrained, not on a wall). Support counts
    # frames, joint restraints and walls (not slabs), so a beam ending on a slab only is
    # still flagged; the hint is a lead for the reviewer, not a verdict.
    wall_polys = [w["points"] for w in walls or ()]
    on_wall_cache: dict[str, bool] = {}

    def _on_wall(pname: str, xyz: Point3) -> bool:
        if pname not in on_wall_cache:
            on_wall_cache[pname] = any(_point_on_wall(xyz, poly) for poly in wall_polys)
        return on_wall_cache[pname]

    def _supported(pname: str, xyz: Point3) -> bool:
        return point_degree.get(pname, 0) >= 2 or pname in restrained_pts or _on_wall(pname, xyz)

    floating_ends: list[dict[str, Any]] = []
    wall_supported_ends = 0
    for f in frames:
        xi, yi, zi = float(f["xi"]), float(f["yi"]), float(f["zi"])
        xj, yj, zj = float(f["xj"]), float(f["yj"]), float(f["zj"])
        orientation = _geom_orientation(math.hypot(xj - xi, yj - yi), abs(zj - zi))
        ends = (
            ("start", f["point_i"], (xi, yi, zi), f["point_j"], (xj, yj, zj)),
            ("end", f["point_j"], (xj, yj, zj), f["point_i"], (xi, yi, zi)),
        )
        for end_label, pname, (x, y, z), other, other_xyz in ends:
            if point_degree.get(pname, 0) == 1 and pname not in restrained_pts:
                if _on_wall(pname, (x, y, z)):
                    wall_supported_ends += 1
                    continue
                other_supported = _supported(other, other_xyz)
                if not other_supported:
                    hint = "isolated_member"
                elif orientation == "beam":
                    hint = "possible_cantilever"
                else:
                    hint = "check_connectivity"
                floating_ends.append(
                    {
                        "frame": f["name"],
                        "story": f["story"],
                        "end": end_label,
                        "point": pname,
                        "x": round(x, 4),
                        "y": round(y, 4),
                        "z": round(z, 4),
                        "orientation": orientation,
                        "other_end_point": other,
                        "other_end_supported": other_supported,
                        "hint": hint,
                    }
                )

    if used_load_patterns is None:
        case_set = set(load_cases)
        unlinked_patterns = [p for p in load_patterns if p not in case_set]
    else:
        used_set = set(used_load_patterns)
        unlinked_patterns = [p for p in load_patterns if p not in used_set]

    issues = {
        "missing_sections": missing_sections,
        "unrestrained_base_points": unrestrained_base_points,
        "tilted_columns": tilted_columns,
        "close_columns": close_columns,
        "discontinuous_columns": discontinuous_columns,
        "floating_frame_ends": floating_ends,
        "unlinked_load_patterns": unlinked_patterns,
        "has_load_combinations": bool(load_combos),
    }
    total_flags = (
        len(missing_sections)
        + len(unrestrained_base_points)
        + len(tilted_columns)
        + len(close_columns)
        + len(discontinuous_columns)
        + len(floating_ends)
        + len(unlinked_patterns)
        + (0 if load_combos else 1)
    )
    return {
        "total_flags": total_flags,
        "counts": {
            "frames": len(frames),
            "columns": len(columns_list),
            "points": len(points),
            "missing_sections": len(missing_sections),
            "unrestrained_base_points": len(unrestrained_base_points),
            "tilted_columns": len(tilted_columns),
            "close_columns": len(close_columns),
            "discontinuous_columns": len(discontinuous_columns),
            "floating_frame_ends": len(floating_ends),
            "wall_supported_ends": wall_supported_ends,
            "walls": len(wall_polys),
            "unlinked_load_patterns": len(unlinked_patterns),
            "load_combinations": len(load_combos),
        },
        "issues": issues,
    }


@tool()
def audit_model(min_column_spacing_m: float = 0.50) -> dict[str, Any]:
    """Read-only QA audit of the current ETABS model.

    Checks missing frame sections, unrestrained base points, slightly tilted
    columns, close/duplicate columns, discontinuous upper columns, floating
    frame ends, and unlinked load patterns / missing load combinations.

    Load patterns are checked against the loads actually assigned in load cases
    (`load_case_check` lists cases whose assignments could not be read). Floating
    frame ends carry story, point, coordinates, orientation and a hint
    (`possible_cantilever` / `isolated_member` / `check_connectivity`). A frame end on a
    wall (area with design orientation Wall, in its plane and inside/on its edge) counts
    as supported and is counted in `counts.wall_supported_ends`, not listed; slabs do not
    count. `wall_check.source` says whether walls could be read.
    """
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        model_file = _model_file(model)
        base_elev, *_ = com.check(model.Story.GetStories_2(), "Story.GetStories_2")
        r = com.check(model.FrameObj.GetAllFrames(), "FrameObj.GetAllFrames")
        frames = columns(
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
        )
        point_names = _names(model.PointObj.GetNameList(), "PointObj.GetNameList")
        points = []
        restraints: dict[str, list[bool]] = {}
        for pname in point_names:
            x, y, z = com.check(model.PointObj.GetCoordCartesian(pname), f"PointObj.GetCoordCartesian({pname})")
            (rest,) = com.check(model.PointObj.GetRestraint(pname), f"PointObj.GetRestraint({pname})")
            points.append({"name": pname, "x": x, "y": y, "z": z})
            restraints[pname] = [bool(v) for v in (rest or ())]
        load_patterns = _names(model.LoadPatterns.GetNameList(), "LoadPatterns.GetNameList")
        load_cases = _names(model.LoadCases.GetNameList(), "LoadCases.GetNameList")
        load_combos = _names(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
        used_patterns, unread_cases = _read_case_pattern_usage(model, load_cases, load_patterns)
        walls: list[dict[str, Any]] | None
        try:
            walls = _wall_polygons(com.check(model.AreaObj.GetAllAreas(), "AreaObj.GetAllAreas"))
            wall_check = {"source": "AreaObj.GetAllAreas", "error": ""}
        except Exception as exc:  # audit still runs; floating ends then ignore walls
            walls = None
            wall_check = {"source": "unavailable", "error": f"{type(exc).__name__}: {exc}"}

        result = _audit_data(
            base_elevation=float(base_elev),
            frames=frames,
            points=points,
            restraints=restraints,
            load_patterns=load_patterns,
            load_cases=load_cases,
            load_combos=load_combos,
            min_column_spacing_m=min_column_spacing_m,
            used_load_patterns=used_patterns,
            walls=walls,
        )
        for item in result["issues"]["floating_frame_ends"]:
            orient = _frame_orientation(model.FrameObj, item["frame"])
            item["design_orientation"] = "unknown" if orient is None else _DESIGN_ORIENTATION.get(orient, str(orient))

    result["model_file"] = model_file
    result["wall_check"] = wall_check
    result["load_case_check"] = {
        "method": "case_assignments",
        "used_load_patterns": used_patterns,
        "unread_cases": unread_cases,
        "note": (
            f"Load assignments of {len(unread_cases)} load case(s) could not be read; a pattern listed in "
            "unlinked_load_patterns may still be used by them. Verify in ETABS."
            if unread_cases
            else ""
        ),
    }
    return {**units.units_metadata(prev_units, in_guard=True), **result}


def _preview_frame_diff(
    incoming: list[IncomingFrame],
    last_import: list[ImportedFrameRecord],
    current_frames: list[dict[str, Any]],
    *,
    tolerance_m: float,
    candidate_radius_m: float,
    origin_offset: tuple[float, float, float],
    scope_stories: list[str] | None,
) -> dict[str, Any]:
    ox, oy, oz = origin_offset
    current_by_name = {
        f["name"]: {
            "name": f["name"],
            "story": f.get("story", ""),
            "section": f.get("section", ""),
            "start": (float(f["xi"]), float(f["yi"]), float(f["zi"])),
            "end": (float(f["xj"]), float(f["yj"]), float(f["zj"])),
        }
        for f in current_frames
    }
    last_by_source = {rec.source_id: rec for rec in last_import}

    if scope_stories is not None:
        active_scope = set(scope_stories)
    else:
        inferred = {item.story for item in incoming if item.story}
        active_scope = inferred

    results: list[dict[str, Any]] = []
    seen_sources: set[str] = set()

    for item in incoming:
        if active_scope and item.story and item.story not in active_scope:
            continue
        seen_sources.add(item.source_id)
        inc_start = (item.start[0] + ox, item.start[1] + oy, item.start[2] + oz)
        inc_end = (item.end[0] + ox, item.end[1] + oy, item.end[2] + oz)

        prev = last_by_source.get(item.source_id)
        if prev is not None and prev.etabs_name in current_by_name:
            cur = current_by_name[prev.etabs_name]
            inc_eq_prev, inc_s_eq_p, inc_e_eq_p = _coords_equal(inc_start, inc_end, prev.start, prev.end, tolerance_m)
            cur_eq_prev, _, _ = _coords_equal(cur["start"], cur["end"], prev.start, prev.end, tolerance_m)
            inc_eq_cur, _, _ = _coords_equal(inc_start, inc_end, cur["start"], cur["end"], tolerance_m)

            sec_inc_changed = bool(item.section and prev.section and item.section != prev.section)
            sec_cur_changed = bool(prev.section and cur["section"] and cur["section"] != prev.section)
            sec_inc_eq_cur = (not item.section) or (item.section == cur["section"])

            if inc_eq_cur and sec_inc_eq_cur:
                status = "unchanged"
                detail: dict[str, Any] = {}
            elif cur_eq_prev and not sec_cur_changed:
                status = "changed"
                moved = []
                if not inc_s_eq_p:
                    moved.append("start")
                if not inc_e_eq_p:
                    moved.append("end")
                detail = {
                    "moved_ends": moved,
                    "before": {"start": list(prev.start), "end": list(prev.end), "section": prev.section},
                    "after": {"start": list(inc_start), "end": list(inc_end), "section": item.section or cur["section"]},
                }
            elif inc_eq_prev and not sec_inc_changed:
                status = "needs_review"
                detail = {
                    "reason": "engineer_modified_in_etabs",
                    "last_import": {"start": list(prev.start), "end": list(prev.end), "section": prev.section},
                    "current_etabs": {"start": list(cur["start"]), "end": list(cur["end"]), "section": cur["section"]},
                }
            else:
                status = "needs_review"
                detail = {
                    "reason": "conflict_both_modified",
                    "last_import": {"start": list(prev.start), "end": list(prev.end), "section": prev.section},
                    "incoming": {"start": list(inc_start), "end": list(inc_end), "section": item.section},
                    "current_etabs": {"start": list(cur["start"]), "end": list(cur["end"]), "section": cur["section"]},
                }

            results.append(
                {
                    "status": status,
                    "source_id": item.source_id,
                    "story": item.story or cur["story"],
                    "etabs_name": prev.etabs_name,
                    **detail,
                }
            )
            continue

        # No valid source_id mapping -> search nearby ETABS frames in same story (if given)
        candidates = []
        for cur in current_by_name.values():
            if item.story and cur["story"] and cur["story"] != item.story:
                continue
            d = _endpoint_distance(inc_start, inc_end, cur["start"], cur["end"])
            if d <= candidate_radius_m:
                candidates.append((d, cur))
        candidates.sort(key=lambda pair: pair[0])

        if len(candidates) == 1 and candidates[0][0] <= tolerance_m:
            cur = candidates[0][1]
            sec_diff = bool(item.section and cur["section"] and item.section != cur["section"])
            results.append(
                {
                    "status": "changed" if sec_diff else "unchanged",
                    "source_id": item.source_id,
                    "story": item.story or cur["story"],
                    "etabs_name": cur["name"],
                    "matched_by": "geometry",
                    **(
                        {"before": {"section": cur["section"]}, "after": {"section": item.section}}
                        if sec_diff
                        else {}
                    ),
                }
            )
        elif len(candidates) >= 1:
            results.append(
                {
                    "status": "needs_review",
                    "reason": "ambiguous_missing_source_id",
                    "source_id": item.source_id,
                    "story": item.story,
                    "etabs_name": None,
                    "candidates": [
                        {"etabs_name": c["name"], "distance_m": round(d, 4), "section": c["section"]}
                        for d, c in candidates
                    ],
                }
            )
        else:
            results.append(
                {
                    "status": "added",
                    "source_id": item.source_id,
                    "story": item.story,
                    "etabs_name": None,
                    "after": {"start": list(inc_start), "end": list(inc_end), "section": item.section},
                }
            )

    # Scoped missing check: never treat out-of-scope stories as deletions.
    missing_in_scope = []
    for rec in last_import:
        if rec.source_id in seen_sources:
            continue
        if active_scope and rec.story and rec.story not in active_scope:
            continue
        missing_in_scope.append(
            {
                "source_id": rec.source_id,
                "story": rec.story,
                "etabs_name": rec.etabs_name,
                "exists_in_etabs": rec.etabs_name in current_by_name,
            }
        )

    counts = {"added": 0, "changed": 0, "unchanged": 0, "needs_review": 0}
    for row in results:
        counts[row["status"]] = counts.get(row["status"], 0) + 1

    return {
        "scope_stories": sorted(active_scope) if active_scope else "all",
        "tolerance_m": tolerance_m,
        "counts": {**counts, "missing_in_scope": len(missing_in_scope)},
        "items": results,
        "missing_in_scope": missing_in_scope,
    }


@tool()
def preview_model_changes(
    incoming_frames: list[IncomingFrame],
    last_import: list[ImportedFrameRecord] | None = None,
    tolerance_m: float = 0.02,
    candidate_radius_m: float = 0.50,
    origin_offset: tuple[float, float, float] = (0.0, 0.0, 0.0),
    scope_stories: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only 3-way diff between incoming drawing frames, last import snapshot, and current ETABS model.

    Classifies each item as `added`, `changed`, `unchanged`, or `needs_review`
    (conflicts when both drawing and engineer moved an element, or ambiguous
    nearby candidates when `source_id` is unmapped). Strictly respects
    `scope_stories` so partial-floor updates never treat other floors as deletions.
    """
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        r = com.check(model.FrameObj.GetAllFrames(), "FrameObj.GetAllFrames")
        current_frames = columns(
            name=r[1],
            section=r[2],
            story=r[3],
            xi=r[6],
            yi=r[7],
            zi=r[8],
            xj=r[9],
            yj=r[10],
            zj=r[11],
        )

    result = _preview_frame_diff(
        incoming_frames,
        list(last_import or ()),
        current_frames,
        tolerance_m=tolerance_m,
        candidate_radius_m=candidate_radius_m,
        origin_offset=origin_offset,
        scope_stories=scope_stories,
    )
    return {**units.units_metadata(prev_units, in_guard=True), **result}

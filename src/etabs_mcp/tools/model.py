"""Tools that modify the model. All lengths m, forces kN, stresses MPa where noted."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

from .. import com
from ..app import tool
from ..etabs_client import guards, units
from ..etabs_client.results import Outcome

LOAD_PATTERN_TYPES = {
    "dead": 1,
    "superdead": 2,
    "live": 3,
    "reducible_live": 4,
    "seismic": 5,
    "wind": 6,
    "roof_live": 11,
    "other": 8,
}
DIR_GRAVITY = 10

_MAT_TYPES = {"steel": 1, "concrete": 2, "rebar": 6}
_SLAB_TYPES = {"slab": 0, "drop": 1, "mat": 5, "footing": 6}
_SHELL_TYPES = {"shell_thin": 1, "shell_thick": 2, "membrane": 3}
_COMBO_TYPES = {"linear_add": 0, "envelope": 1, "abs_add": 2, "srss": 3, "range_add": 4}
_WALL_SPECIFIED = 1

_CARDINAL_POINTS: dict[str, int] = {
    "bottom_left": 1,
    "bottom_center": 2,
    "bottom_right": 3,
    "middle_left": 4,
    "middle_center": 5,
    "middle_right": 6,
    "top_left": 7,
    "top_center": 8,
    "top_right": 9,
    "centroid": 10,
    "shear_center": 11,
}

_LOAD_DIRS: dict[str, int] = {
    "local_1": 1,
    "local_2": 2,
    "local_3": 3,
    "global_x": 4,
    "global_y": 5,
    "global_z": 6,
    "projected_x": 7,
    "projected_y": 8,
    "projected_z": 9,
    "gravity": 10,
    "projected_gravity": 11,
}

_SPRING_NONLINEAR_OPT: dict[str, int] = {
    "linear": 0,
    "compression_only": 1,
    "tension_only": 2,
}


class StorySpec(BaseModel):
    name: str
    height_m: float = Field(gt=0, description="Story height in metres")
    is_master: bool = True
    similar_to: str = "None"


class GridLineSpec(BaseModel):
    id: str
    ordinate_m: float = Field(description="Grid ordinate in metres")
    bubble_loc: Literal["Start", "End"] = "End"
    visible: bool = True


class MaterialSpec(BaseModel):
    name: str
    kind: Literal["concrete", "rebar", "steel"]
    fc_mpa: float | None = Field(None, gt=0, description="Concrete cylinder f'c in MPa (concrete only)")
    fy_mpa: float | None = Field(None, gt=0, description="Yield strength fy in MPa (rebar/steel)")
    fu_mpa: float | None = Field(None, gt=0, description="Ultimate strength fu in MPa (default 1.25*fy)")
    e_mpa: float | None = Field(None, gt=0, description="Young's modulus E in MPa")
    poisson: float | None = Field(None, ge=0, lt=0.5)
    unit_weight_kn_m3: float | None = Field(None, ge=0, description="Unit weight in kN/m3")


class FrameSectionSpec(BaseModel):
    name: str
    material: str
    shape: Literal["rectangular", "tube", "i_section"] = "rectangular"
    depth_m: float = Field(gt=0, description="Section depth T3 in metres")
    width_m: float = Field(gt=0, description="Section width T2 in metres")
    tf_m: float | None = Field(None, gt=0, description="Flange thickness in metres (tube / i_section)")
    tw_m: float | None = Field(None, gt=0, description="Web thickness in metres (tube / i_section)")
    corner_radius_m: float | None = Field(None, gt=0, description="Outer corner radius in metres (tube; default 2*max(tf, tw))")
    rebar_role: Literal["none", "beam", "column"] = "none"
    long_rebar_material: str = Field("", description="Longitudinal rebar material name (required if rebar_role != none)")
    tie_rebar_material: str = Field("", description="Confinement/tie rebar material name (defaults to long_rebar_material)")
    cover_m: float = Field(0.04, gt=0, description="Clear cover to rebar centroid in metres")


class AreaSectionSpec(BaseModel):
    name: str
    kind: Literal["slab", "wall"] = "slab"
    material: str
    thickness_m: float = Field(gt=0, description="Thickness in metres")
    shell_type: Literal["shell_thin", "shell_thick", "membrane"] = "shell_thin"
    slab_type: Literal["slab", "drop", "mat", "footing"] = "slab"


class PropertyRename(BaseModel):
    old_name: str = Field(min_length=1, description="Existing property name in ETABS")
    new_name: str = Field(min_length=1, description="New property name")


class Frame(BaseModel):
    start: tuple[float, float, float] = Field(description="x, y, z in metres")
    end: tuple[float, float, float] = Field(description="x, y, z in metres")
    section: str = Field("Default", description="existing frame section name")


class Area(BaseModel):
    corners: list[tuple[float, float, float]] = Field(min_length=3, description="x, y, z of each corner, in order")
    property: str = Field("Default", description="existing slab/wall property name")


class FrameReleaseAssign(BaseModel):
    frame_names: list[str]
    start_pinned: bool = False
    end_pinned: bool = False
    ii: list[bool] | None = Field(None, min_length=6, max_length=6, description="Custom 6-DOF start releases [U1,U2,U3,R1,R2,R3]")
    jj: list[bool] | None = Field(None, min_length=6, max_length=6, description="Custom 6-DOF end releases [U1,U2,U3,R1,R2,R3]")


class FrameModifierAssign(BaseModel):
    frame_names: list[str]
    area: float = 1.0
    as2: float = 1.0
    as3: float = 1.0
    j: float = 1.0
    i22: float = 1.0
    i33: float = 1.0
    mass: float = 1.0
    weight: float = 1.0


class AreaModifierAssign(BaseModel):
    area_names: list[str]
    f11: float = 1.0
    f22: float = 1.0
    f12: float = 1.0
    m11: float = 1.0
    m22: float = 1.0
    m12: float = 1.0
    v13: float = 1.0
    v23: float = 1.0
    mass: float = 1.0
    weight: float = 1.0


class AreaOpeningAssign(BaseModel):
    area_names: list[str]
    is_opening: bool = True


class AreaDiaphragmAssign(BaseModel):
    area_names: list[str]
    diaphragm_name: str
    semi_rigid: bool = False


class AreaLocalAxesAssign(BaseModel):
    area_names: list[str]
    angle_deg: float = Field(description="Local axis 1 angle in degrees (controls one-way span direction)")


class FrameInsertionPointAssign(BaseModel):
    frame_names: list[str]
    cardinal_point: int | Literal[
        "bottom_left",
        "bottom_center",
        "bottom_right",
        "middle_left",
        "middle_center",
        "middle_right",
        "top_left",
        "top_center",
        "top_right",
        "centroid",
        "shear_center",
    ] = Field("centroid", description="Cardinal point (1-11 or name; e.g. 'top_center'=8 for beams)")
    mirror2: bool = False
    mirror3: bool = False
    stiff_transform: bool = True
    offset1_m: tuple[float, float, float] = Field((0.0, 0.0, 0.0), description="I-end offset (dx, dy, dz) in metres")
    offset2_m: tuple[float, float, float] = Field((0.0, 0.0, 0.0), description="J-end offset (dx, dy, dz) in metres")
    csys: str = Field("Global", description="'Global' or 'Local'")


class FrameEndLengthOffsetAssign(BaseModel):
    frame_names: list[str]
    auto_offset: bool = True
    length1_m: float = Field(0.0, ge=0.0)
    length2_m: float = Field(0.0, ge=0.0)
    rigid_zone_factor: float = Field(1.0, ge=0.0, le=1.0)


class AreaInsertionPointAssign(BaseModel):
    area_names: list[str]
    cardinal_point: Literal["Top", "Middle", "Bottom"] = "Top"
    offset_x_m: float = 0.0
    offset_y_m: float = 0.0
    offset_z_m: float = Field(0.0, description="Vertical slab offset in metres (e.g. -0.25 for sunken bathroom slab)")
    coord_sys: Literal["Global", "Local"] = "Global"
    transform: bool = True


class AreaAutoMeshAssign(BaseModel):
    area_names: list[str]
    kind: Literal["floor", "wall"] = "floor"
    option: Literal[
        "default",
        "no_auto_mesh",
        "diaphragm_mass_only",
        "mesh_n1_n2",
        "auto_cookie_cut",
        "auto_rectangular",
    ] = "auto_cookie_cut"
    n1: int | None = Field(None, ge=1, description="Divisions along edge 1 / vertical (for mesh_n1_n2)")
    n2: int | None = Field(None, ge=1, description="Divisions along edge 2 / horizontal (for mesh_n1_n2)")
    at_beams: bool = True
    at_walls: bool = True
    at_grids: bool = True
    max_size_m: float | None = Field(None, gt=0.0, description="Max submesh element size in metres (floor auto_cookie_cut)")
    restraints: bool = False


class PointSpringAssign(BaseModel):
    point_names: list[str]
    k_kn_m: list[float] | None = Field(
        None,
        min_length=6,
        max_length=6,
        description="Direct stiffness [Ux, Uy, Uz (kN/m), Rx, Ry, Rz (kN·m/rad)]",
    )
    property_name: str = Field("", description="Optional named point spring property (created if k_kn_m also given)")
    is_local_csys: bool = False
    csys: str = "Global"
    replace: bool = True


class AreaSpringAssign(BaseModel):
    area_names: list[str]
    property_name: str = Field(description="Area spring property name (e.g. 'SOIL_KS12000')")
    u1_kn_m3: float = Field(0.0, ge=0.0, description="Local 1 shear subgrade modulus (kN/m3)")
    u2_kn_m3: float = Field(0.0, ge=0.0, description="Local 2 shear subgrade modulus (kN/m3)")
    u3_kn_m3: float | None = Field(None, ge=0.0, description="Local 3 normal subgrade modulus Ks (kN/m3); if set, defines/updates the property")
    nonlinear_u3: Literal["linear", "compression_only", "tension_only"] = "linear"


class FrameSpringAssign(BaseModel):
    frame_names: list[str]
    property_name: str = Field(description="Line spring property name")
    u1_kn_m2: float = Field(0.0, ge=0.0)
    u2_kn_m2: float = Field(0.0, ge=0.0)
    u3_kn_m2: float | None = Field(None, ge=0.0, description="If set, defines/updates the line spring property")
    r1_kn_m_rad: float = Field(0.0, ge=0.0)
    nonlinear_u2: Literal["linear", "compression_only", "tension_only"] = "linear"
    nonlinear_u3: Literal["linear", "compression_only", "tension_only"] = "linear"


class PierSpandrelAssign(BaseModel):
    object_type: Literal["area", "frame"] = "area"
    names: list[str]
    pier_label: str = ""
    spandrel_label: str = ""


class FramePointLoadSpec(BaseModel):
    frame_names: list[str]
    load_pattern: str
    value: float = Field(description="Force (kN) or moment (kN·m); positive downward when direction='gravity'")
    dist: float = Field(ge=0.0, description="Distance from I-end (0..1 if relative_dist=True, else metres)")
    relative_dist: bool = True
    load_type: Literal["force", "moment"] = "force"
    direction: Literal[
        "gravity",
        "projected_gravity",
        "global_x",
        "global_y",
        "global_z",
        "local_1",
        "local_2",
        "local_3",
        "projected_x",
        "projected_y",
        "projected_z",
    ] = "gravity"
    csys: str = "Global"
    replace: bool = False


class FrameDistributedLoadSpec(BaseModel):
    frame_names: list[str]
    load_pattern: str
    val1: float = Field(description="Load intensity at dist1 (kN/m or kN·m/m)")
    val2: float | None = Field(None, description="Load intensity at dist2 (defaults to val1 for uniform partial load)")
    dist1: float = Field(0.0, ge=0.0, description="Start distance from I-end (0..1 if relative_dist=True, else metres)")
    dist2: float = Field(1.0, ge=0.0, description="End distance from I-end (0..1 if relative_dist=True, else metres)")
    relative_dist: bool = True
    load_type: Literal["force", "moment"] = "force"
    direction: Literal[
        "gravity",
        "projected_gravity",
        "global_x",
        "global_y",
        "global_z",
        "local_1",
        "local_2",
        "local_3",
        "projected_x",
        "projected_y",
        "projected_z",
    ] = "gravity"
    csys: str = "Global"
    replace: bool = False


class JointForceLoadSpec(BaseModel):
    point_names: list[str]
    load_pattern: str
    fx_kn: float = 0.0
    fy_kn: float = 0.0
    fz_kn: float = 0.0
    mx_kn_m: float = 0.0
    my_kn_m: float = 0.0
    mz_kn_m: float = 0.0
    csys: str = "Global"
    replace: bool = False


class MoveObjectsSpec(BaseModel):
    point_names: list[str] = Field(default_factory=list)
    frame_names: list[str] = Field(default_factory=list)
    area_names: list[str] = Field(default_factory=list)
    dx_m: float = 0.0
    dy_m: float = 0.0
    dz_m: float = 0.0


class FrameConnectivitySpec(BaseModel):
    frame_name: str
    point1: str
    point2: str


class DivideFramesSpec(BaseModel):
    frame_names: list[str]
    ratios: list[float] | None = Field(
        None,
        description="Internal split ratios strictly between 0 and 1 (e.g. [0.5] or [0.25, 0.75])",
    )
    at_intersections: bool = Field(
        False,
        description="Split frames wherever another frame or joint lies strictly along their interior",
    )
    tolerance_m: float = Field(0.01, gt=0.0, description="Geometric proximity tolerance in metres for intersection detection")


class LoadComboSpec(BaseModel):
    name: str
    factors: dict[str, float] = Field(description="Map of load case/combo name to scale factor")
    combo_type: Literal["linear_add", "envelope", "abs_add", "srss", "range_add"] = "linear_add"
    item_types: dict[str, Literal["case", "combo"]] | None = Field(
        None, description="Optional override ('case' or 'combo') per entry; auto-detected if omitted"
    )


def _editable():
    model = com.sap_model()
    guards.require_unlocked(model)
    return model


def _batch(items: list, apply) -> dict:
    """Apply one at a time; on failure report what was already done (no rollback in ETABS)."""
    done = []
    for index, item in enumerate(items):
        try:
            done.append(apply(item))
        except Exception as exc:
            return {
                "outcome": Outcome.PARTIAL.value if done else Outcome.FAILED.value,
                "done": done,
                "failed_index": index,
                "error": str(exc),
                "remaining": len(items) - index,
            }
    return {"outcome": Outcome.SUCCESS.value, "done": done}


def _sorted_unique_ordinates(values: list[float], tol: float = 1e-6) -> list[float]:
    ordered = sorted(float(v) for v in values)
    out: list[float] = []
    for v in ordered:
        if not out or abs(v - out[-1]) > tol:
            out.append(v)
    return out


def _build_grid_dimension_rows(
    grid_system: str,
    xs: list[float],
    ys: list[float],
    offset_m: float = 1.0,
    include_overall: bool = False,
    x_dim_side: Literal["top", "bottom"] = "top",
    y_dim_side: Literal["left", "right"] = "left",
) -> tuple[list[dict[str, str]], int, int]:
    """Build `Dimension Line Object Geometry` rows for Cartesian X/Y grids."""
    ux = _sorted_unique_ordinates(xs)
    uy = _sorted_unique_ordinates(ys)
    x_min, x_max = (ux[0], ux[-1]) if ux else (0.0, 0.0)
    y_min, y_max = (uy[0], uy[-1]) if uy else (0.0, 0.0)

    def fmt(v: float) -> str:
        return f"{round(v, 6):g}"

    rows: list[dict[str, str]] = []
    y_bays = 0
    x_bays = 0

    if len(uy) >= 2:
        if y_dim_side == "left":
            x_base = x_min
            x_disp = x_min - offset_m
            x_overall = x_min - 2.0 * offset_m
        else:
            x_base = x_max
            x_disp = x_max + offset_m
            x_overall = x_max + 2.0 * offset_m
        for a, b in zip(uy, uy[1:]):
            rows.append(
                {
                    "GridSystem": grid_system,
                    "DrawnX1": fmt(x_base),
                    "DrawnY1": fmt(a),
                    "DrawnX2": fmt(x_base),
                    "DrawnY2": fmt(b),
                    "DisplayX1": fmt(x_disp),
                    "DisplayY1": fmt(a),
                    "DisplayX2": fmt(x_disp),
                    "DisplayY2": fmt(b),
                    "GUID": "",
                }
            )
            y_bays += 1
        if include_overall and len(uy) > 2:
            rows.append(
                {
                    "GridSystem": grid_system,
                    "DrawnX1": fmt(x_base),
                    "DrawnY1": fmt(y_min),
                    "DrawnX2": fmt(x_base),
                    "DrawnY2": fmt(y_max),
                    "DisplayX1": fmt(x_overall),
                    "DisplayY1": fmt(y_min),
                    "DisplayX2": fmt(x_overall),
                    "DisplayY2": fmt(y_max),
                    "GUID": "",
                }
            )

    if len(ux) >= 2:
        if x_dim_side == "top":
            y_base = y_max
            y_disp = y_max + offset_m
            y_overall = y_max + 2.0 * offset_m
        else:
            y_base = y_min
            y_disp = y_min - offset_m
            y_overall = y_min - 2.0 * offset_m
        for a, b in zip(ux, ux[1:]):
            rows.append(
                {
                    "GridSystem": grid_system,
                    "DrawnX1": fmt(a),
                    "DrawnY1": fmt(y_base),
                    "DrawnX2": fmt(b),
                    "DrawnY2": fmt(y_base),
                    "DisplayX1": fmt(a),
                    "DisplayY1": fmt(y_disp),
                    "DisplayX2": fmt(b),
                    "DisplayY2": fmt(y_disp),
                    "GUID": "",
                }
            )
            x_bays += 1
        if include_overall and len(ux) > 2:
            rows.append(
                {
                    "GridSystem": grid_system,
                    "DrawnX1": fmt(x_min),
                    "DrawnY1": fmt(y_base),
                    "DrawnX2": fmt(x_max),
                    "DrawnY2": fmt(y_base),
                    "DisplayX1": fmt(x_min),
                    "DisplayY1": fmt(y_overall),
                    "DisplayX2": fmt(x_max),
                    "DisplayY2": fmt(y_overall),
                    "GUID": "",
                }
            )

    return rows, x_bays, y_bays


def _read_visible_grid_ordinates(db, grid_system: str) -> tuple[list[float], list[float]]:
    """Read visible Cartesian X/Y grid ordinates for `grid_system` from ETABS."""
    table_key = "Grid Definitions - Grid Lines"
    _ver, fields, count, data = com.check(
        db.GetTableForEditingArray(table_key, "All"),
        f"GetTableForEditingArray({table_key})",
    )
    field_list = list(fields or ())
    if not field_list or not count:
        return [], []
    nf = len(field_list)
    xs: list[float] = []
    ys: list[float] = []
    for i in range(int(count)):
        row = dict(zip(field_list, data[i * nf : (i + 1) * nf]))
        if row.get("Name") != grid_system:
            continue
        if str(row.get("Visible", "Yes")).strip().lower() == "no":
            continue
        raw_ord = str(row.get("Ordinate", "")).strip()
        if not raw_ord:
            continue
        val = float(raw_ord)
        lt = str(row.get("LineType", ""))
        if lt.startswith("X"):
            xs.append(val)
        elif lt.startswith("Y"):
            ys.append(val)
    return xs, ys


def _apply_grid_dimensions(
    db,
    grid_system: str,
    xs: list[float],
    ys: list[float],
    offset_m: float,
    include_overall: bool,
    x_dim_side: Literal["top", "bottom"],
    y_dim_side: Literal["left", "right"],
) -> dict:
    """Replace dimension lines belonging to `grid_system` while preserving other systems/user dims."""
    table_key = "Dimension Line Object Geometry"
    version, fields, existing_count, existing_data = com.check(
        db.GetTableForEditingArray(table_key, "All"),
        f"GetTableForEditingArray({table_key})",
    )
    field_list = list(fields or ())
    if not field_list:
        field_list = [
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

    preserved: list[dict[str, str]] = []
    if existing_count and existing_data:
        nf = len(field_list)
        for i in range(int(existing_count)):
            row = dict(zip(field_list, existing_data[i * nf : (i + 1) * nf]))
            if str(row.get("GridSystem", "")).strip() != grid_system:
                preserved.append(row)

    new_rows, x_bays, y_bays = _build_grid_dimension_rows(
        grid_system=grid_system,
        xs=xs,
        ys=ys,
        offset_m=offset_m,
        include_overall=include_overall,
        x_dim_side=x_dim_side,
        y_dim_side=y_dim_side,
    )
    combined = preserved + new_rows
    flat = [row.get(col, "") for row in combined for col in field_list]
    com.check(
        db.SetTableForEditingArray(table_key, version, field_list, len(combined), flat),
        f"SetTableForEditingArray({table_key})",
    )
    fatal, errs, warns, _infos, log = com.check(
        db.ApplyEditedTables(True),
        "DatabaseTables.ApplyEditedTables(DimensionLine)",
    )
    if fatal or errs:
        raise com.EtabsError(f"Dimension line apply failed (fatal={fatal}, errors={errs}): {log}")
    return {
        "grid_system": grid_system,
        "count": len(new_rows),
        "x_bays": x_bays,
        "y_bays": y_bays,
        "include_overall": include_overall,
        "offset_m": offset_m,
        "x_dim_side": x_dim_side,
        "y_dim_side": y_dim_side,
        "warnings": warns,
    }


def _apply_grid_bubble_size(db, grid_system: str, bubble_size_m: float) -> dict:
    """Update `BubbleSize` for `grid_system` in `Grid Definitions - General`."""
    table_key = "Grid Definitions - General"
    version, fields, count, data = com.check(
        db.GetTableForEditingArray(table_key, "All"),
        f"GetTableForEditingArray({table_key})",
    )
    field_list = list(fields or ())
    if not field_list or not count:
        raise com.EtabsError(f"Grid system '{grid_system}' not found in '{table_key}'.")
    nf = len(field_list)
    rows = [dict(zip(field_list, data[i * nf : (i + 1) * nf])) for i in range(int(count))]
    matched = False
    for row in rows:
        if row.get("Name") == grid_system:
            row["BubbleSize"] = f"{bubble_size_m:g}"
            matched = True
    if not matched:
        raise com.EtabsError(f"Grid system '{grid_system}' not found in '{table_key}'.")
    flat = [row.get(col, "") for row in rows for col in field_list]
    com.check(
        db.SetTableForEditingArray(table_key, version, field_list, len(rows), flat),
        f"SetTableForEditingArray({table_key})",
    )
    fatal, errs, warns, _infos, log = com.check(
        db.ApplyEditedTables(True),
        "DatabaseTables.ApplyEditedTables(GridGeneral)",
    )
    if fatal or errs:
        raise com.EtabsError(f"Grid general apply failed (fatal={fatal}, errors={errs}): {log}")
    return {"grid_system": grid_system, "bubble_size_m": bubble_size_m, "warnings": warns}


@tool(writes=True, destructive=True)
def set_grids_stories(
    stories: list[StorySpec] | None = None,
    base_elevation_m: float = 0.0,
    x_grids: list[GridLineSpec] | None = None,
    y_grids: list[GridLineSpec] | None = None,
    grid_system: str = "G1",
    add_dimensions: bool | None = None,
    dim_offset_m: float = 1.0,
    include_overall_dim: bool = False,
    x_dim_side: Literal["top", "bottom"] = "top",
    y_dim_side: Literal["left", "right"] = "left",
    bubble_size_m: float | None = None,
) -> dict:
    """Set unequal story heights (bottom-to-top), Cartesian X/Y grid lines (m), grid dimension lines, and bubble size.

    When `x_grids` or `y_grids` are provided, `add_dimensions` defaults to True so
    grid dimension lines stay synchronized with the updated grid spacings. Set
    `add_dimensions=True` alone to regenerate dimension lines for existing grids.
    Intended for initial model setup before drawing objects when changing stories;
    updating grid dimensions or `bubble_size_m` works on any unlocked model.
    """
    updating_grids = x_grids is not None or y_grids is not None
    do_dims = updating_grids if add_dimensions is None else bool(add_dimensions)

    if not stories and not updating_grids and not do_dims and bubble_size_m is None:
        raise com.EtabsError(
            "Provide at least one of `stories`, `x_grids`, `y_grids`, `add_dimensions=True`, or `bubble_size_m`."
        )
    if do_dims and dim_offset_m <= 0:
        raise com.EtabsError("`dim_offset_m` must be > 0.")
    if bubble_size_m is not None and bubble_size_m <= 0:
        raise com.EtabsError("`bubble_size_m` must be > 0.")

    out: dict = {}
    model = _editable()
    with units.units_guard(model) as prev_units:
        db = model.DatabaseTables
        if stories:
            n = len(stories)
            names = [s.name for s in stories]
            heights = [float(s.height_m) for s in stories]
            is_master = [bool(s.is_master) for s in stories]
            similar = ["None" if s.is_master else s.similar_to for s in stories]
            com.check(
                model.Story.SetStories_2(
                    float(base_elevation_m),
                    n,
                    names,
                    heights,
                    is_master,
                    similar,
                    [False] * n,
                    [0.0] * n,
                    [-1] * n,
                ),
                "Story.SetStories_2",
            )
            elev = float(base_elevation_m)
            story_summary = []
            for s in stories:
                elev += float(s.height_m)
                story_summary.append({"name": s.name, "height_m": s.height_m, "elevation_m": round(elev, 6)})
            out["base_elevation_m"] = base_elevation_m
            out["stories"] = story_summary

        if updating_grids:
            table_key = "Grid Definitions - Grid Lines"
            version, fields, _count, _existing = com.check(
                db.GetTableForEditingArray(table_key, "All"),
                f"GetTableForEditingArray({table_key})",
            )
            field_list = list(fields or ())
            if not field_list:
                field_list = ["Name", "LineType", "ID", "Ordinate", "BubbleLoc", "Visible"]

            rows: list[dict[str, str]] = []
            for g in (x_grids or []):
                rows.append(
                    {
                        "Name": grid_system,
                        "LineType": "X (Cartesian)",
                        "ID": g.id,
                        "Ordinate": f"{g.ordinate_m:g}",
                        "BubbleLoc": g.bubble_loc,
                        "Visible": "Yes" if g.visible else "No",
                    }
                )
            for g in (y_grids or []):
                rows.append(
                    {
                        "Name": grid_system,
                        "LineType": "Y (Cartesian)",
                        "ID": g.id,
                        "Ordinate": f"{g.ordinate_m:g}",
                        "BubbleLoc": g.bubble_loc,
                        "Visible": "Yes" if g.visible else "No",
                    }
                )
            flat: list[str] = []
            for row in rows:
                for col in field_list:
                    flat.append(row.get(col, ""))

            com.check(
                db.SetTableForEditingArray(table_key, version, field_list, len(rows), flat),
                f"SetTableForEditingArray({table_key})",
            )
            fatal, errs, warns, _infos, log = com.check(
                db.ApplyEditedTables(True),
                "DatabaseTables.ApplyEditedTables",
            )
            if fatal or errs:
                raise com.EtabsError(f"Grid table apply failed (fatal={fatal}, errors={errs}): {log}")
            out["grids"] = {
                "grid_system": grid_system,
                "x_count": len(x_grids or []),
                "y_count": len(y_grids or []),
                "warnings": warns,
            }

        if do_dims:
            if updating_grids:
                xs = [g.ordinate_m for g in (x_grids or []) if g.visible]
                ys = [g.ordinate_m for g in (y_grids or []) if g.visible]
            else:
                xs, ys = _read_visible_grid_ordinates(db, grid_system)
            out["dimensions"] = _apply_grid_dimensions(
                db=db,
                grid_system=grid_system,
                xs=xs,
                ys=ys,
                offset_m=float(dim_offset_m),
                include_overall=bool(include_overall_dim),
                x_dim_side=x_dim_side,
                y_dim_side=y_dim_side,
            )

        if bubble_size_m is not None:
            out["bubble"] = _apply_grid_bubble_size(db, grid_system, float(bubble_size_m))

        model.View.RefreshView(0, False)
    return {**units.units_metadata(prev_units, in_guard=True), **out}


@tool(writes=True, destructive=True)
def define_properties(
    materials: list[MaterialSpec] | None = None,
    frame_sections: list[FrameSectionSpec] | None = None,
    area_sections: list[AreaSectionSpec] | None = None,
    overwrite: bool = False,
) -> dict:
    """Batch-define materials (MPa, kN/m3), frame sections (m), and slab/wall sections (m).

    Concrete `fc_mpa` is cylinder compressive strength f'c (MPa).
    If `e_mpa` is omitted for concrete, ACI 318-19 normalweight default
    4700*sqrt(fc_mpa) is used.
    """
    if not materials and not frame_sections and not area_sections:
        raise com.EtabsError("Provide at least one of `materials`, `frame_sections`, or `area_sections`.")

    model = _editable()
    with units.units_guard(model) as prev_units:
        _, existing_mats = com.check(model.PropMaterial.GetNameList(), "PropMaterial.GetNameList")
        _, existing_frames = com.check(model.PropFrame.GetNameList(), "PropFrame.GetNameList")
        _, existing_areas = com.check(model.PropArea.GetNameList(), "PropArea.GetNameList")
        mat_set = set(existing_mats or ())
        frame_set = set(existing_frames or ())
        area_set = set(existing_areas or ())

        def apply_mat(m: MaterialSpec):
            if m.name in mat_set and not overwrite:
                raise com.EtabsError(f"Material '{m.name}' exists; pass overwrite=true to modify.")
            com.check(model.PropMaterial.SetMaterial(m.name, _MAT_TYPES[m.kind]), f"PropMaterial.SetMaterial({m.name})")
            if m.kind == "concrete":
                fc_mpa = m.fc_mpa or 28.0
                e_mpa = m.e_mpa or (4700.0 * math.sqrt(fc_mpa))
                nu = 0.2 if m.poisson is None else m.poisson
                wt = 24.0 if m.unit_weight_kn_m3 is None else m.unit_weight_kn_m3
                com.check(model.PropMaterial.SetMPIsotropic(m.name, e_mpa * 1000.0, nu, 9.9e-6), "SetMPIsotropic")
                com.check(model.PropMaterial.SetWeightAndMass(m.name, 1, wt), "SetWeightAndMass")
                com.check(
                    model.PropMaterial.SetOConcrete_1(m.name, fc_mpa * 1000.0, False, 0.0, 2, 4, 0.0022, 0.0052, -0.1),
                    "SetOConcrete_1",
                )
            elif m.kind == "rebar":
                fy_mpa = m.fy_mpa or 392.0
                fu_mpa = m.fu_mpa or (fy_mpa * 1.25)
                e_mpa = m.e_mpa or 200_000.0
                nu = 0.3 if m.poisson is None else m.poisson
                wt = 77.0 if m.unit_weight_kn_m3 is None else m.unit_weight_kn_m3
                com.check(model.PropMaterial.SetMPIsotropic(m.name, e_mpa * 1000.0, nu, 1.17e-5), "SetMPIsotropic")
                com.check(model.PropMaterial.SetWeightAndMass(m.name, 1, wt), "SetWeightAndMass")
                com.check(
                    model.PropMaterial.SetORebar_1(
                        m.name,
                        fy_mpa * 1000.0,
                        fu_mpa * 1000.0,
                        fy_mpa * 1100.0,
                        fu_mpa * 1100.0,
                        1,
                        1,
                        0.01,
                        0.09,
                        -0.1,
                        False,
                    ),
                    "SetORebar_1",
                )
            else:
                fy_mpa = m.fy_mpa or 245.0
                fu_mpa = m.fu_mpa or (fy_mpa * 1.6)
                e_mpa = m.e_mpa or 200_000.0
                nu = 0.3 if m.poisson is None else m.poisson
                wt = 77.0 if m.unit_weight_kn_m3 is None else m.unit_weight_kn_m3
                com.check(model.PropMaterial.SetMPIsotropic(m.name, e_mpa * 1000.0, nu, 1.17e-5), "SetMPIsotropic")
                com.check(model.PropMaterial.SetWeightAndMass(m.name, 1, wt), "SetWeightAndMass")
                com.check(
                    model.PropMaterial.SetOSteel_1(
                        m.name,
                        fy_mpa * 1000.0,
                        fu_mpa * 1000.0,
                        fy_mpa * 1100.0,
                        fu_mpa * 1100.0,
                        1,
                        1,
                        0.015,
                        0.11,
                        0.17,
                        -0.1,
                    ),
                    "SetOSteel_1",
                )
            mat_set.add(m.name)
            return m.name

        def apply_frame(s: FrameSectionSpec):
            if s.name in frame_set and not overwrite:
                raise com.EtabsError(f"Frame section '{s.name}' exists; pass overwrite=true to modify.")
            if s.shape == "rectangular":
                com.check(
                    model.PropFrame.SetRectangle(s.name, s.material, s.depth_m, s.width_m),
                    f"PropFrame.SetRectangle({s.name})",
                )
            elif s.shape == "tube":
                if s.tf_m is None or s.tw_m is None:
                    raise com.EtabsError(f"Frame section '{s.name}' (tube) requires `tf_m` and `tw_m`.")
                radius = s.corner_radius_m if s.corner_radius_m is not None else 2.0 * max(s.tf_m, s.tw_m)
                com.check(
                    model.PropFrame.SetTube_1(s.name, s.material, s.depth_m, s.width_m, s.tf_m, s.tw_m, radius),
                    f"PropFrame.SetTube_1({s.name})",
                )
            else:
                if s.tf_m is None or s.tw_m is None:
                    raise com.EtabsError(f"Frame section '{s.name}' (i_section) requires `tf_m` and `tw_m`.")
                com.check(
                    model.PropFrame.SetISection(
                        s.name, s.material, s.depth_m, s.width_m, s.tf_m, s.tw_m, s.width_m, s.tf_m
                    ),
                    f"PropFrame.SetISection({s.name})",
                )
            if s.rebar_role != "none":
                if not s.long_rebar_material:
                    raise com.EtabsError(f"Frame section '{s.name}' requires `long_rebar_material` when rebar_role={s.rebar_role}.")
                tie_mat = s.tie_rebar_material or s.long_rebar_material
                if s.rebar_role == "beam":
                    com.check(
                        model.PropFrame.SetRebarBeam(s.name, s.long_rebar_material, tie_mat, s.cover_m, s.cover_m, 0.0, 0.0, 0.0, 0.0),
                        f"PropFrame.SetRebarBeam({s.name})",
                    )
                else:
                    com.check(
                        model.PropFrame.SetRebarColumn(
                            s.name, s.long_rebar_material, tie_mat, 1, 1, s.cover_m, 0, 3, 3, "16", "10", 0.15, 2, 2, True
                        ),
                        f"PropFrame.SetRebarColumn({s.name})",
                    )
            frame_set.add(s.name)
            return s.name

        def apply_area(a: AreaSectionSpec):
            if a.name in area_set and not overwrite:
                raise com.EtabsError(f"Area property '{a.name}' exists; pass overwrite=true to modify.")
            shell_code = _SHELL_TYPES[a.shell_type]
            if a.kind == "slab":
                com.check(
                    model.PropArea.SetSlab(a.name, _SLAB_TYPES[a.slab_type], shell_code, a.material, a.thickness_m),
                    f"PropArea.SetSlab({a.name})",
                )
            else:
                com.check(
                    model.PropArea.SetWall(a.name, _WALL_SPECIFIED, shell_code, a.material, a.thickness_m),
                    f"PropArea.SetWall({a.name})",
                )
            area_set.add(a.name)
            return a.name

        result: dict = {}
        if materials:
            result["materials"] = _batch(materials, apply_mat)
        if frame_sections:
            result["frame_sections"] = _batch(frame_sections, apply_frame)
        if area_sections:
            result["area_sections"] = _batch(area_sections, apply_area)
    return {**units.units_metadata(prev_units, in_guard=True), **result}


@tool(writes=True, destructive=True)
def rename_properties(
    materials: list[PropertyRename] | None = None,
    frame_sections: list[PropertyRename] | None = None,
    area_sections: list[PropertyRename] | None = None,
) -> dict:
    """Rename existing materials, frame sections, or area (slab/wall) properties in-place.

    ETABS automatically updates all objects referencing the renamed property while preserving
    loads, meshing, modifiers, and assignments. Pre-validates all names before making changes.
    """
    if not materials and not frame_sections and not area_sections:
        raise com.EtabsError("Provide at least one of `materials`, `frame_sections`, or `area_sections`.")

    model = _editable()
    _, existing_mats = com.check(model.PropMaterial.GetNameList(), "PropMaterial.GetNameList")
    _, existing_frames = com.check(model.PropFrame.GetNameList(), "PropFrame.GetNameList")
    _, existing_areas = com.check(model.PropArea.GetNameList(), "PropArea.GetNameList")

    def _validate(label: str, items: list[PropertyRename] | None, current_names: set[str]) -> None:
        if not items:
            return
        sim = set(current_names)
        for item in items:
            if item.old_name == item.new_name:
                raise com.EtabsError(f"{label}: old_name and new_name are identical ('{item.old_name}').")
            if item.old_name not in sim:
                raise com.EtabsError(f"{label}: '{item.old_name}' does not exist; nothing was changed.")
            if item.new_name in sim:
                raise com.EtabsError(f"{label}: '{item.new_name}' already exists; nothing was changed.")
            sim.remove(item.old_name)
            sim.add(item.new_name)

    _validate("Material", materials, set(existing_mats or ()))
    _validate("Frame section", frame_sections, set(existing_frames or ()))
    _validate("Area section", area_sections, set(existing_areas or ()))

    def _apply_factory(prop_obj, api_label: str):
        def apply(item: PropertyRename) -> dict:
            com.check(
                prop_obj.ChangeName(item.old_name, item.new_name),
                f"{api_label}.ChangeName({item.old_name} -> {item.new_name})",
            )
            return {"old_name": item.old_name, "new_name": item.new_name}

        return apply

    result: dict = {}
    if materials:
        result["materials"] = _batch(materials, _apply_factory(model.PropMaterial, "PropMaterial"))
    if frame_sections:
        result["frame_sections"] = _batch(frame_sections, _apply_factory(model.PropFrame, "PropFrame"))
    if area_sections:
        result["area_sections"] = _batch(area_sections, _apply_factory(model.PropArea, "PropArea"))
    model.View.RefreshView(0, False)
    return {**units.screen_units_metadata(model), **result}


@tool(writes=True)
def add_frames(frames: list[Frame]) -> dict:
    """Draw beams/columns/braces by end coordinates. Returns the new object names."""
    model = _editable()
    with units.units_guard(model) as prev_units:
        def apply(f: Frame):
            name, = com.check(model.FrameObj.AddByCoord(*f.start, *f.end, "", f.section), "FrameObj.AddByCoord")
            return name

        result = _batch(frames, apply)
    model.View.RefreshView(0, False)
    return {**units.units_metadata(prev_units, in_guard=True), **result}


@tool(writes=True)
def add_areas(areas: list[Area]) -> dict:
    """Draw slabs/walls by corner coordinates. Returns the new object names."""
    model = _editable()
    with units.units_guard(model) as prev_units:
        def apply(a: Area):
            x, y, z = (list(axis) for axis in zip(*a.corners))
            *_xyz, name = com.check(
                model.AreaObj.AddByCoord(len(a.corners), x, y, z, "", a.property), "AreaObj.AddByCoord"
            )
            return name

        result = _batch(areas, apply)
    model.View.RefreshView(0, False)
    return {**units.units_metadata(prev_units, in_guard=True), **result}


@tool(writes=True, destructive=True)
def delete_objects(object_type: Literal["frames", "areas", "points"], names: list[str]) -> dict:
    """Delete frame, area, or unattached special point objects by name."""
    if not names:
        return {"object_type": object_type, "done": []}
    model = _editable()

    def apply(name: str):
        if object_type == "frames":
            com.check(model.FrameObj.Delete(name), f"FrameObj.Delete({name})")
        elif object_type == "areas":
            com.check(model.AreaObj.Delete(name), f"AreaObj.Delete({name})")
        else:
            com.check(model.PointObj.DeleteSpecialPoint(name), f"PointObj.DeleteSpecialPoint({name})")
        return name

    result = _batch(names, apply)
    model.View.RefreshView(0, False)
    return {
        **units.screen_units_metadata(model),
        "object_type": object_type,
        **result,
    }


@tool(modifies_model=True, destructive=True, idempotent=True)
def assign_frame_section(frame_names: list[str], section: str) -> dict:
    """Change the section of existing frame objects."""
    model = _editable()

    def apply(name: str):
        com.check(model.FrameObj.SetSection(name, section), f"FrameObj.SetSection({name})")
        return name

    return {**units.screen_units_metadata(model), **_batch(frame_names, apply)}


def _resolve_cardinal_point(cp: int | str) -> int:
    if isinstance(cp, int):
        if 1 <= cp <= 11:
            return cp
        raise com.EtabsError(f"Cardinal point integer must be 1..11, got {cp}.")
    key = str(cp).strip().lower()
    if key not in _CARDINAL_POINTS:
        raise com.EtabsError(f"Unknown cardinal point '{cp}'.")
    return _CARDINAL_POINTS[key]


def _edit_table_rows(db, table_key: str, updater) -> dict:
    """Read editable table rows, transform via `updater(rows, field_list)`, write back & apply."""
    version, fields, count, data = com.check(
        db.GetTableForEditingArray(table_key, "All"),
        f"GetTableForEditingArray({table_key})",
    )
    field_list = list(fields or ())
    if not field_list:
        raise com.EtabsError(f"Table '{table_key}' returned no editable fields.")
    nf = len(field_list)
    existing = [
        dict(zip(field_list, data[i * nf : (i + 1) * nf]))
        for i in range(int(count or 0))
    ]
    new_rows = updater(existing, field_list)
    flat = [str(row.get(col, "")) for row in new_rows for col in field_list]
    com.check(
        db.SetTableForEditingArray(table_key, version, field_list, len(new_rows), flat),
        f"SetTableForEditingArray({table_key})",
    )
    fatal, errs, warns, _infos, log = com.check(
        db.ApplyEditedTables(True),
        f"DatabaseTables.ApplyEditedTables({table_key})",
    )
    if fatal or errs:
        raise com.EtabsError(f"Table '{table_key}' apply failed (fatal={fatal}, errors={errs}): {log}")
    return {"table": table_key, "records": len(new_rows), "warnings": warns}


def _segment_split_ratios_3d(
    p0: tuple[float, float, float],
    p1: tuple[float, float, float],
    candidate_points: list[tuple[float, float, float]],
    candidate_segments: list[tuple[tuple[float, float, float], tuple[float, float, float]]],
    tol: float = 0.01,
) -> list[float]:
    """Compute sorted interior split parameters t in (0, 1) where points or segments meet segment p0->p1."""
    dx, dy, dz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
    len_sq = dx * dx + dy * dy + dz * dz
    if len_sq < 1e-12:
        return []
    seg_len = math.sqrt(len_sq)
    t_eps = max(tol / seg_len, 1e-4)
    hits: list[float] = []

    for q in candidate_points:
        t = ((q[0] - p0[0]) * dx + (q[1] - p0[1]) * dy + (q[2] - p0[2]) * dz) / len_sq
        if t_eps < t < 1.0 - t_eps:
            px, py, pz = p0[0] + t * dx, p0[1] + t * dy, p0[2] + t * dz
            dist = math.sqrt((q[0] - px) ** 2 + (q[1] - py) ** 2 + (q[2] - pz) ** 2)
            if dist <= tol:
                hits.append(t)

    # Segment-segment closest approach in 3D
    for q0, q1 in candidate_segments:
        ex, ey, ez = q1[0] - q0[0], q1[1] - q0[1], q1[2] - q0[2]
        wx, wy, wz = p0[0] - q0[0], p0[1] - q0[1], p0[2] - q0[2]
        a = len_sq
        b = dx * ex + dy * ey + dz * ez
        c = ex * ex + ey * ey + ez * ez
        d = dx * wx + dy * wy + dz * wz
        e_val = ex * wx + ey * wy + ez * wz
        denom = a * c - b * b
        if c < 1e-12 or abs(denom) < 1e-12:
            continue
        t = (b * e_val - c * d) / denom
        s = (a * e_val - b * d) / denom
        if t_eps < t < 1.0 - t_eps and -t_eps <= s <= 1.0 + t_eps:
            s_clamped = max(0.0, min(1.0, s))
            px, py, pz = p0[0] + t * dx, p0[1] + t * dy, p0[2] + t * dz
            qx, qy, qz = q0[0] + s_clamped * ex, q0[1] + s_clamped * ey, q0[2] + s_clamped * ez
            dist = math.sqrt((px - qx) ** 2 + (py - qy) ** 2 + (pz - qz) ** 2)
            if dist <= tol:
                hits.append(t)

    hits.sort()
    dedup: list[float] = []
    for t in hits:
        if not dedup or abs(t - dedup[-1]) > t_eps:
            dedup.append(round(t, 6))
    return dedup


_FLOOR_MESH_LABELS = {
    "default": "Default",
    "no_auto_mesh": "No Auto Mesh",
    "diaphragm_mass_only": "Diaphragm and Mass Only",
    "mesh_n1_n2": "Mesh N1 x N2",
    "auto_cookie_cut": "Auto Cookie Cut",
}
_WALL_MESH_LABELS = {
    "default": "Default",
    "mesh_n1_n2": "Mesh Nv x Nh",
    "auto_rectangular": "Auto Rectangular",
}


@tool(writes=True, destructive=True)
def assign_object_properties(
    frame_releases: list[FrameReleaseAssign] | None = None,
    frame_modifiers: list[FrameModifierAssign] | None = None,
    frame_insertion_points: list[FrameInsertionPointAssign] | None = None,
    frame_end_length_offsets: list[FrameEndLengthOffsetAssign] | None = None,
    area_modifiers: list[AreaModifierAssign] | None = None,
    area_openings: list[AreaOpeningAssign] | None = None,
    area_diaphragms: list[AreaDiaphragmAssign] | None = None,
    area_local_axes: list[AreaLocalAxesAssign] | None = None,
    area_insertion_points: list[AreaInsertionPointAssign] | None = None,
    area_auto_mesh: list[AreaAutoMeshAssign] | None = None,
    point_springs: list[PointSpringAssign] | None = None,
    area_springs: list[AreaSpringAssign] | None = None,
    frame_springs: list[FrameSpringAssign] | None = None,
    pier_spandrel: list[PierSpandrelAssign] | None = None,
) -> dict:
    """Batch-assign structural properties to frames, areas, and points.

    Supports releases, stiffness modifiers, frame/area insertion points (e.g.
    sunken slabs & eccentric beams), frame end-length offsets, floor/wall
    auto-mesh options, point/area/line soil springs, openings, diaphragms,
    local axes, and shear-wall pier/spandrel labels.
    """
    if not any(
        [
            frame_releases,
            frame_modifiers,
            frame_insertion_points,
            frame_end_length_offsets,
            area_modifiers,
            area_openings,
            area_diaphragms,
            area_local_axes,
            area_insertion_points,
            area_auto_mesh,
            point_springs,
            area_springs,
            frame_springs,
            pier_spandrel,
        ]
    ):
        raise com.EtabsError("Provide at least one assignment list.")

    out: dict = {}
    model = _editable()
    with units.units_guard(model) as prev_units:
        db = model.DatabaseTables

        if frame_releases:
            items = []
            for grp in frame_releases:
                ii = list(grp.ii) if grp.ii is not None else [False, False, False, False, grp.start_pinned, grp.start_pinned]
                jj = list(grp.jj) if grp.jj is not None else [False, False, False, False, grp.end_pinned, grp.end_pinned]
                for fn in grp.frame_names:
                    items.append((fn, ii, jj))

            def apply_rel(entry):
                fn, ii, jj = entry
                com.check(model.FrameObj.SetReleases(fn, list(ii), list(jj), [0.0] * 6, [0.0] * 6), f"FrameObj.SetReleases({fn})")
                return fn

            out["frame_releases"] = _batch(items, apply_rel)

        if frame_modifiers:
            items = [
                (fn, [g.area, g.as2, g.as3, g.j, g.i22, g.i33, g.mass, g.weight])
                for g in frame_modifiers
                for fn in g.frame_names
            ]

            def apply_fmod(entry):
                fn, mods = entry
                com.check(model.FrameObj.SetModifiers(fn, list(mods)), f"FrameObj.SetModifiers({fn})")
                return fn

            out["frame_modifiers"] = _batch(items, apply_fmod)

        if frame_insertion_points:
            items = [
                (
                    fn,
                    _resolve_cardinal_point(g.cardinal_point),
                    bool(g.mirror2),
                    bool(g.mirror3),
                    bool(g.stiff_transform),
                    [float(v) for v in g.offset1_m],
                    [float(v) for v in g.offset2_m],
                    g.csys,
                )
                for g in frame_insertion_points
                for fn in g.frame_names
            ]

            def apply_fins(entry):
                fn, cp, m2, m3, st, off1, off2, csys = entry
                com.check(
                    model.FrameObj.SetInsertionPoint_1(fn, cp, m2, m3, st, off1, off2, csys),
                    f"FrameObj.SetInsertionPoint_1({fn})",
                )
                return fn

            out["frame_insertion_points"] = _batch(items, apply_fins)

        if frame_end_length_offsets:
            items = [
                (fn, bool(g.auto_offset), float(g.length1_m), float(g.length2_m), float(g.rigid_zone_factor))
                for g in frame_end_length_offsets
                for fn in g.frame_names
            ]

            def apply_felo(entry):
                fn, auto_off, l1, l2, rz = entry
                com.check(
                    model.FrameObj.SetEndLengthOffset(fn, auto_off, l1, l2, rz),
                    f"FrameObj.SetEndLengthOffset({fn})",
                )
                return fn

            out["frame_end_length_offsets"] = _batch(items, apply_felo)

        if area_modifiers:
            items = [
                (an, [g.f11, g.f22, g.f12, g.m11, g.m22, g.m12, g.v13, g.v23, g.mass, g.weight])
                for g in area_modifiers
                for an in g.area_names
            ]

            def apply_amod(entry):
                an, mods = entry
                com.check(model.AreaObj.SetModifiers(an, list(mods)), f"AreaObj.SetModifiers({an})")
                return an

            out["area_modifiers"] = _batch(items, apply_amod)

        if area_openings:
            items = [(an, g.is_opening) for g in area_openings for an in g.area_names]

            def apply_open(entry):
                an, is_open = entry
                com.check(model.AreaObj.SetOpening(an, bool(is_open)), f"AreaObj.SetOpening({an})")
                return an

            out["area_openings"] = _batch(items, apply_open)

        if area_diaphragms:
            _, existing_diaphs = com.check(model.Diaphragm.GetNameList(), "Diaphragm.GetNameList")
            known_diaphs = set(existing_diaphs or ())
            items = []
            for g in area_diaphragms:
                if g.diaphragm_name not in known_diaphs:
                    com.check(
                        model.Diaphragm.SetDiaphragm(g.diaphragm_name, bool(g.semi_rigid)),
                        f"Diaphragm.SetDiaphragm({g.diaphragm_name})",
                    )
                    known_diaphs.add(g.diaphragm_name)
                for an in g.area_names:
                    items.append((an, g.diaphragm_name))

            def apply_diaph(entry):
                an, dname = entry
                com.check(model.AreaObj.SetDiaphragm(an, dname), f"AreaObj.SetDiaphragm({an})")
                return an

            out["area_diaphragms"] = _batch(items, apply_diaph)

        if area_local_axes:
            items = [(an, float(g.angle_deg)) for g in area_local_axes for an in g.area_names]

            def apply_axes(entry):
                an, ang = entry
                com.check(model.AreaObj.SetLocalAxes(an, ang), f"AreaObj.SetLocalAxes({an})")
                return an

            out["area_local_axes"] = _batch(items, apply_axes)

        if area_insertion_points:
            # Map each area to its number of corner points so every corner gets the offset.
            target_areas: dict[str, tuple[AreaInsertionPointAssign, int]] = {}
            for g in area_insertion_points:
                for an in g.area_names:
                    npts, _pts = com.check(model.AreaObj.GetPoints(an), f"AreaObj.GetPoints({an})")
                    target_areas[an] = (g, int(npts))

            def update_area_ins(existing: list[dict[str, str]], _fields: list[str]) -> list[dict[str, str]]:
                kept = [r for r in existing if r.get("UniqueName") not in target_areas]
                for an, (g, npts) in target_areas.items():
                    for pt_idx in range(1, npts + 1):
                        kept.append(
                            {
                                "UniqueName": an,
                                "CardinalPt": g.cardinal_point,
                                "CoordSys": g.coord_sys,
                                "PointNumber": str(pt_idx),
                                "Offset1": f"{g.offset_x_m:g}",
                                "Offset2": f"{g.offset_y_m:g}",
                                "Offset3": f"{g.offset_z_m:g}",
                                "Transform": "Yes" if g.transform else "No",
                            }
                        )
                return kept

            out["area_insertion_points"] = {
                "areas": list(target_areas),
                **_edit_table_rows(db, "Area Assignments - Insertion Point", update_area_ins),
            }

        if area_auto_mesh:
            floor_specs = [g for g in area_auto_mesh if g.kind == "floor"]
            wall_specs = [g for g in area_auto_mesh if g.kind == "wall"]
            mesh_out: dict = {}

            if floor_specs:
                by_area: dict[str, AreaAutoMeshAssign] = {}
                for g in floor_specs:
                    if g.option not in _FLOOR_MESH_LABELS:
                        raise com.EtabsError(
                            f"Floor auto-mesh option '{g.option}' is invalid. Use: {', '.join(_FLOOR_MESH_LABELS)}."
                        )
                    for an in g.area_names:
                        by_area[an] = g

                def update_floor_mesh(existing: list[dict[str, str]], _fields: list[str]) -> list[dict[str, str]]:
                    kept = [r for r in existing if r.get("UniqueName") not in by_area]
                    for an, g in by_area.items():
                        opt_label = _FLOOR_MESH_LABELS[g.option]
                        row = {
                            "UniqueName": an,
                            "MeshOption": opt_label,
                            "N1": str(g.n1) if g.option == "mesh_n1_n2" and g.n1 else "",
                            "N2": str(g.n2) if g.option == "mesh_n1_n2" and g.n2 else "",
                            "AtBeams": ("Yes" if g.at_beams else "No") if g.option == "auto_cookie_cut" else "",
                            "AtWalls": ("Yes" if g.at_walls else "No") if g.option == "auto_cookie_cut" else "",
                            "AtGrids": ("Yes" if g.at_grids else "No") if g.option == "auto_cookie_cut" else "",
                            "Submesh": ("Yes" if g.max_size_m is not None else "No") if g.option == "auto_cookie_cut" else "",
                            "SubmeshSize": f"{g.max_size_m:g}" if g.option == "auto_cookie_cut" and g.max_size_m is not None else "",
                            "Restraints": "Yes" if g.restraints else "No",
                        }
                        kept.append(row)
                    return kept

                mesh_out["floor"] = {
                    "areas": list(by_area),
                    **_edit_table_rows(db, "Area Assignments - Floor Auto Mesh Options", update_floor_mesh),
                }

            if wall_specs:
                by_wall: dict[str, AreaAutoMeshAssign] = {}
                for g in wall_specs:
                    if g.option not in _WALL_MESH_LABELS:
                        raise com.EtabsError(
                            f"Wall auto-mesh option '{g.option}' is invalid. Use: {', '.join(_WALL_MESH_LABELS)}."
                        )
                    for an in g.area_names:
                        by_wall[an] = g

                def update_wall_mesh(existing: list[dict[str, str]], _fields: list[str]) -> list[dict[str, str]]:
                    kept = [r for r in existing if r.get("UniqueName") not in by_wall]
                    for an, g in by_wall.items():
                        row = {
                            "UniqueName": an,
                            "MeshOption": _WALL_MESH_LABELS[g.option],
                            "Nv": str(g.n1) if g.option == "mesh_n1_n2" and g.n1 else "",
                            "Nh": str(g.n2) if g.option == "mesh_n1_n2" and g.n2 else "",
                            "Restraints": "Yes" if g.restraints else "No",
                        }
                        kept.append(row)
                    return kept

                mesh_out["wall"] = {
                    "areas": list(by_wall),
                    **_edit_table_rows(db, "Area Assignments - Wall Auto Mesh Options", update_wall_mesh),
                }

            out["area_auto_mesh"] = mesh_out

        if point_springs:
            items = []
            for g in point_springs:
                if not g.k_kn_m and not g.property_name:
                    raise com.EtabsError("PointSpringAssign requires `k_kn_m` and/or `property_name`.")
                if g.property_name and g.k_kn_m is not None:
                    com.check(
                        model.PropPointSpring.SetPointSpringProp(
                            g.property_name, 1, [float(v) for v in g.k_kn_m], g.csys
                        ),
                        f"PropPointSpring.SetPointSpringProp({g.property_name})",
                    )
                for pn in g.point_names:
                    items.append((pn, g))

            def apply_ps(entry):
                pn, g = entry
                if g.property_name:
                    com.check(
                        model.PointObj.SetSpringAssignment(pn, g.property_name),
                        f"PointObj.SetSpringAssignment({pn})",
                    )
                else:
                    com.check(
                        model.PointObj.SetSpring(
                            pn, [float(v) for v in g.k_kn_m], 0, bool(g.is_local_csys), bool(g.replace)
                        ),
                        f"PointObj.SetSpring({pn})",
                    )
                return pn

            out["point_springs"] = _batch(items, apply_ps)

        if area_springs:
            items = []
            for g in area_springs:
                if g.u3_kn_m3 is not None:
                    com.check(
                        model.PropAreaSpring.SetAreaSpringProp(
                            g.property_name,
                            float(g.u1_kn_m3),
                            float(g.u2_kn_m3),
                            float(g.u3_kn_m3),
                            _SPRING_NONLINEAR_OPT[g.nonlinear_u3],
                            1,
                        ),
                        f"PropAreaSpring.SetAreaSpringProp({g.property_name})",
                    )
                for an in g.area_names:
                    items.append((an, g.property_name))

            def apply_as(entry):
                an, pname = entry
                com.check(model.AreaObj.SetSpringAssignment(an, pname), f"AreaObj.SetSpringAssignment({an})")
                return an

            out["area_springs"] = _batch(items, apply_as)

        if frame_springs:
            items = []
            for g in frame_springs:
                if g.u3_kn_m2 is not None:
                    com.check(
                        model.PropLineSpring.SetLineSpringProp(
                            g.property_name,
                            float(g.u1_kn_m2),
                            float(g.u2_kn_m2),
                            float(g.u3_kn_m2),
                            float(g.r1_kn_m_rad),
                            _SPRING_NONLINEAR_OPT[g.nonlinear_u2],
                            _SPRING_NONLINEAR_OPT[g.nonlinear_u3],
                        ),
                        f"PropLineSpring.SetLineSpringProp({g.property_name})",
                    )
                for fn in g.frame_names:
                    items.append((fn, g.property_name))

            def apply_fs(entry):
                fn, pname = entry
                com.check(model.FrameObj.SetSpringAssignment(fn, pname), f"FrameObj.SetSpringAssignment({fn})")
                return fn

            out["frame_springs"] = _batch(items, apply_fs)

        if pier_spandrel:
            _, existing_piers = com.check(model.PierLabel.GetNameList(), "PierLabel.GetNameList")
            known_piers = set(existing_piers or ())
            spand_res = com.check(model.SpandrelLabel.GetNameList(), "SpandrelLabel.GetNameList")
            known_spands = set(spand_res[1] or ())
            items = []
            for g in pier_spandrel:
                if not g.pier_label and not g.spandrel_label:
                    raise com.EtabsError("PierSpandrelAssign requires `pier_label` and/or `spandrel_label`.")
                if g.pier_label and g.pier_label not in known_piers:
                    com.check(model.PierLabel.SetPier(g.pier_label), f"PierLabel.SetPier({g.pier_label})")
                    known_piers.add(g.pier_label)
                if g.spandrel_label and g.spandrel_label not in known_spands:
                    com.check(model.SpandrelLabel.SetSpandrel(g.spandrel_label, False), f"SpandrelLabel.SetSpandrel({g.spandrel_label})")
                    known_spands.add(g.spandrel_label)
                for nm in g.names:
                    items.append((g.object_type, nm, g.pier_label, g.spandrel_label))

            def apply_ps_label(entry):
                otype, nm, plab, slab = entry
                target = model.AreaObj if otype == "area" else model.FrameObj
                if plab:
                    com.check(target.SetPier(nm, plab), f"{otype}.SetPier({nm})")
                if slab:
                    com.check(target.SetSpandrel(nm, slab), f"{otype}.SetSpandrel({nm})")
                return nm

            out["pier_spandrel"] = _batch(items, apply_ps_label)

        model.View.RefreshView(0, False)
    return {**units.units_metadata(prev_units, in_guard=True), **out}


@tool(writes=True, destructive=True)
def assign_frame_loads(
    point_loads: list[FramePointLoadSpec] | None = None,
    distributed_loads: list[FrameDistributedLoadSpec] | None = None,
    joint_loads: list[JointForceLoadSpec] | None = None,
) -> dict:
    """Assign point loads, partial/trapezoidal distributed loads on frames, and force/moment loads on joints (kN, m).

    Use `replace=False` (default) to add multiple loads on the same frame/joint
    under the same load pattern, or `replace=True` to overwrite existing loads.
    """
    if not any([point_loads, distributed_loads, joint_loads]):
        raise com.EtabsError("Provide at least one of `point_loads`, `distributed_loads`, or `joint_loads`.")

    out: dict = {}
    model = _editable()
    with units.units_guard(model) as prev_units:
        if point_loads:
            items = [(fn, spec) for spec in point_loads for fn in spec.frame_names]

            def apply_pt(entry):
                fn, s = entry
                if s.relative_dist and not (0.0 <= s.dist <= 1.0):
                    raise com.EtabsError(f"Relative distance must be in [0, 1], got {s.dist}.")
                my_type = 1 if s.load_type == "force" else 2
                com.check(
                    model.FrameObj.SetLoadPoint(
                        fn,
                        s.load_pattern,
                        my_type,
                        _LOAD_DIRS[s.direction],
                        float(s.dist),
                        float(s.value),
                        s.csys,
                        bool(s.relative_dist),
                        bool(s.replace),
                    ),
                    f"FrameObj.SetLoadPoint({fn})",
                )
                return fn

            out["point_loads"] = _batch(items, apply_pt)

        if distributed_loads:
            items = [(fn, spec) for spec in distributed_loads for fn in spec.frame_names]

            def apply_dist(entry):
                fn, s = entry
                if s.dist2 < s.dist1:
                    raise com.EtabsError(f"dist2 ({s.dist2}) must be >= dist1 ({s.dist1}).")
                if s.relative_dist and not (0.0 <= s.dist1 <= 1.0 and 0.0 <= s.dist2 <= 1.0):
                    raise com.EtabsError(f"Relative distances must be in [0, 1], got [{s.dist1}, {s.dist2}].")
                my_type = 1 if s.load_type == "force" else 2
                v2 = float(s.val1 if s.val2 is None else s.val2)
                com.check(
                    model.FrameObj.SetLoadDistributed(
                        fn,
                        s.load_pattern,
                        my_type,
                        _LOAD_DIRS[s.direction],
                        float(s.dist1),
                        float(s.dist2),
                        float(s.val1),
                        v2,
                        s.csys,
                        bool(s.relative_dist),
                        bool(s.replace),
                    ),
                    f"FrameObj.SetLoadDistributed({fn})",
                )
                return fn

            out["distributed_loads"] = _batch(items, apply_dist)

        if joint_loads:
            items = [(pn, spec) for spec in joint_loads for pn in spec.point_names]

            def apply_jt(entry):
                pn, s = entry
                vals = [
                    float(s.fx_kn),
                    float(s.fy_kn),
                    float(s.fz_kn),
                    float(s.mx_kn_m),
                    float(s.my_kn_m),
                    float(s.mz_kn_m),
                ]
                com.check(
                    model.PointObj.SetLoadForce(pn, s.load_pattern, vals, bool(s.replace), s.csys),
                    f"PointObj.SetLoadForce({pn})",
                )
                return pn

            out["joint_loads"] = _batch(items, apply_jt)

        model.View.RefreshView(0, False)
    return {**units.units_metadata(prev_units, in_guard=True), **out}


# --- divide_frames: load remapping (pure helpers) --------------------------------------
#
# Loads are plain dicts so they can be unit tested without ETABS:
#   point:       {"pattern", "my_type", "dir", "csys", "u", "value"}
#   distributed: {"pattern", "my_type", "dir", "csys", "a", "b", "v1", "v2"}
# u, a and b are relative positions (0..1) along the frame they belong to.

_SPLIT_EPS = 1e-9
_REL_TOL = 1e-6


def _to_relative(dist: float, relative: bool, length: float) -> float:
    """Turn an ETABS load distance (relative or absolute metres) into u in [0, 1]."""
    if relative:
        u = float(dist)
    else:
        if length <= 0.0:
            raise com.EtabsError("Cannot convert an absolute load distance on a zero-length frame.")
        u = float(dist) / length
    if u < -_REL_TOL or u > 1.0 + _REL_TOL:
        raise com.EtabsError(f"Load position {dist} ({'relative' if relative else 'm'}) lies outside the frame.")
    return min(1.0, max(0.0, u))


def _locate_split_segment(u: float, stops: list[float], eps: float = _SPLIT_EPS) -> int:
    """Index k of the sub-segment [stops[k], stops[k+1]] that receives a point at u.

    A point exactly on an interior split goes to the later segment only (at its I-end),
    so it is never copied twice; u == 1 stays on the last segment.
    """
    last = len(stops) - 2
    for k in range(last):
        if u < stops[k + 1] - eps:
            return k
    return last


def _remap_point_loads(loads: list[dict], stops: list[float]) -> list[list[dict]]:
    """Distribute point loads over sub-segments; positions become relative to each segment."""
    out: list[list[dict]] = [[] for _ in range(len(stops) - 1)]
    for ld in loads:
        k = _locate_split_segment(ld["u"], stops)
        span = stops[k + 1] - stops[k]
        u_new = min(1.0, max(0.0, (ld["u"] - stops[k]) / span))
        out[k].append({**ld, "u": u_new})
    return out


def _remap_distributed_loads(loads: list[dict], stops: list[float], eps: float = _SPLIT_EPS) -> list[list[dict]]:
    """Cut (trapezoidal) distributed loads at the split stations with linear interpolation."""
    out: list[list[dict]] = [[] for _ in range(len(stops) - 1)]
    for ld in loads:
        a, b, v1, v2 = ld["a"], ld["b"], ld["v1"], ld["v2"]
        if b - a <= eps:
            continue  # zero-length load carries no force; reported by the caller

        def value_at(x: float) -> float:
            return v1 + (x - a) / (b - a) * (v2 - v1)

        for k in range(len(stops) - 1):
            t0, t1 = stops[k], stops[k + 1]
            s, e = max(a, t0), min(b, t1)
            if e - s <= eps:
                continue
            span = t1 - t0
            out[k].append(
                {
                    **ld,
                    "a": min(1.0, max(0.0, (s - t0) / span)),
                    "b": min(1.0, max(0.0, (e - t0) / span)),
                    "v1": value_at(s),
                    "v2": value_at(e),
                }
            )
    return out


def _load_key(ld: dict) -> tuple:
    return (ld["pattern"], int(ld["my_type"]), int(ld["dir"]), ld["csys"])


def _load_resultants(points: list[dict], dists: list[dict], length: float, offset: float = 0.0) -> dict:
    """Total force and first moment about the original I-end per (pattern, type, dir, csys).

    `length` is the length of the frame the loads sit on, `offset` its distance from the
    original I-end (both metres), so sub-segment results add up to the original frame's.
    """
    totals: dict[tuple, list[float]] = {}
    for ld in points:
        f = float(ld["value"])
        x = offset + ld["u"] * length
        acc = totals.setdefault(_load_key(ld), [0.0, 0.0])
        acc[0] += f
        acc[1] += f * x
    for ld in dists:
        x1, x2 = ld["a"] * length, ld["b"] * length
        v1, v2 = float(ld["v1"]), float(ld["v2"])
        f = 0.5 * (v1 + v2) * (x2 - x1)
        m_local = (x2 - x1) / 6.0 * (v1 * (2 * x1 + x2) + v2 * (x1 + 2 * x2))
        acc = totals.setdefault(_load_key(ld), [0.0, 0.0])
        acc[0] += f
        acc[1] += m_local + offset * f
    return totals


def _merge_resultants(parts: list[dict]) -> dict:
    merged: dict[tuple, list[float]] = {}
    for part in parts:
        for key, (f, m) in part.items():
            acc = merged.setdefault(key, [0.0, 0.0])
            acc[0] += f
            acc[1] += m
    return merged


def _load_balance_errors(before: dict, after: dict, abs_tol: float = 1e-6, rel_tol: float = 1e-6) -> list[str]:
    """Compare resultants; return human-readable mismatches (empty list = balanced)."""

    def close(x: float, y: float) -> bool:
        return abs(x - y) <= abs_tol + rel_tol * max(abs(x), abs(y))

    errors = []
    for key in sorted(set(before) | set(after), key=str):
        f0, m0 = before.get(key, (0.0, 0.0))
        f1, m1 = after.get(key, (0.0, 0.0))
        if not (close(f0, f1) and close(m0, m1)):
            pat, my_type, direction, csys = key
            errors.append(
                f"pattern={pat} type={my_type} dir={direction} csys={csys}: "
                f"force {f0:.6g} -> {f1:.6g}, moment@I {m0:.6g} -> {m1:.6g}"
            )
    return errors


def _segment_offsets(stops: list[float], length: float) -> list[tuple[float, float]]:
    """(offset from original I-end, segment length) for each sub-segment, metres."""
    return [(t0 * length, (t1 - t0) * length) for t0, t1 in zip(stops, stops[1:])]


# --- divide_frames: ETABS side ------------------------------------------------------


def _read_frame_point_loads(model, fn: str, length: float) -> list[dict]:
    n, _frames, pats, types, csys, dirs, rel, dist, vals = com.check(
        model.FrameObj.GetLoadPoint(fn), f"FrameObj.GetLoadPoint({fn})"
    )
    loads = []
    for i in range(int(n or 0)):
        rel_ok = -_REL_TOL <= float(rel[i]) <= 1.0 + _REL_TOL
        u = _to_relative(rel[i], True, length) if rel_ok else _to_relative(dist[i], False, length)
        loads.append(
            {"pattern": str(pats[i]), "my_type": int(types[i]), "dir": int(dirs[i]), "csys": str(csys[i]), "u": u, "value": float(vals[i])}
        )
    return loads


def _read_frame_distributed_loads(model, fn: str, length: float) -> list[dict]:
    n, _frames, pats, types, csys, dirs, rd1, rd2, d1, d2, v1, v2 = com.check(
        model.FrameObj.GetLoadDistributed(fn), f"FrameObj.GetLoadDistributed({fn})"
    )
    loads = []
    for i in range(int(n or 0)):
        rel_ok = all(-_REL_TOL <= float(r) <= 1.0 + _REL_TOL for r in (rd1[i], rd2[i]))
        if rel_ok:
            a, b = _to_relative(rd1[i], True, length), _to_relative(rd2[i], True, length)
        else:
            a, b = _to_relative(d1[i], False, length), _to_relative(d2[i], False, length)
        va, vb = float(v1[i]), float(v2[i])
        if b < a:
            a, b, va, vb = b, a, vb, va
        loads.append(
            {"pattern": str(pats[i]), "my_type": int(types[i]), "dir": int(dirs[i]), "csys": str(csys[i]), "a": a, "b": b, "v1": va, "v2": vb}
        )
    return loads


def _is_set_label(value) -> bool:
    return bool(value) and str(value).strip().lower() not in ("none", "")


def _divide_preflight(model, fn: str, c1: tuple, c2: tuple, ts: list[float]) -> dict:
    """Read everything about frame `fn` and build the full division plan. Writes nothing.

    Raises com.EtabsError when the frame carries assignments this tool cannot carry over,
    so no frame is created or deleted.
    """
    length = math.dist(c1, c2)
    if length <= 0.0:
        raise com.EtabsError(f"Frame '{fn}' has zero length; it cannot be divided.")
    stops = [0.0, *ts, 1.0]
    blockers: list[str] = []
    unread: list[str] = []

    (sec_name, _sauto) = com.check(model.FrameObj.GetSection(fn), f"FrameObj.GetSection({fn})")

    # Must-read: loads and assignments whose loss would change the analysis.
    (n_temp, *_rest) = com.check(model.FrameObj.GetLoadTemperature(fn), f"FrameObj.GetLoadTemperature({fn})")
    if int(n_temp or 0) > 0:
        blockers.append(f"{int(n_temp)} temperature load(s)")
    ang, advanced = com.check(model.FrameObj.GetLocalAxes(fn), f"FrameObj.GetLocalAxes({fn})")
    if advanced:
        blockers.append("advanced local axes")
    end_offset = tuple(com.check(model.FrameObj.GetEndLengthOffset(fn), f"FrameObj.GetEndLengthOffset({fn})"))
    point_loads = _read_frame_point_loads(model, fn, length)
    dist_loads = _read_frame_distributed_loads(model, fn, length)

    # Presence checks: block when found; a failed read is reported, not fatal.
    def presence(label: str, call, count_of):
        try:
            count = count_of(com.check(call(fn), f"FrameObj.{label}({fn})"))
        except Exception:
            unread.append(label)
            return
        if count:
            blockers.append(f"{label}: {count}")

    presence("GetCurved_2", model.FrameObj.GetCurved_2, lambda r: int(r[0] or 0))  # curve type != 0
    presence("GetHingeAssigns", model.FrameObj.GetHingeAssigns, lambda r: int(r[0] or 0))
    presence("GetLateralBracing", model.FrameObj.GetLateralBracing, lambda r: int(r[0] or 0))

    if blockers:
        raise com.EtabsError(
            f"divide_frames: frame '{fn}' has assignments that cannot be carried over to the new segments "
            f"({'; '.join(blockers)}). Nothing was created or deleted. Remove or re-assign them first."
        )

    # Optional properties: copied when readable; unreadable ones are listed in the summary.
    def optional(label: str, call):
        try:
            return com.check(call(fn), f"FrameObj.{label}({fn})")
        except Exception:
            unread.append(label)
            return None

    mods = optional("GetModifiers", model.FrameObj.GetModifiers)
    rels = optional("GetReleases", model.FrameObj.GetReleases)
    ins_pt = optional("GetInsertionPoint_1", model.FrameObj.GetInsertionPoint_1)
    spring = optional("GetSpringAssignment", model.FrameObj.GetSpringAssignment)
    mass = optional("GetMass", model.FrameObj.GetMass)
    mat_ow = optional("GetMaterialOverwrite", model.FrameObj.GetMaterialOverwrite)
    tc = optional("GetTCLimits", model.FrameObj.GetTCLimits)
    groups = optional("GetGroupAssign", model.FrameObj.GetGroupAssign)
    pier = optional("GetPier", model.FrameObj.GetPier)
    spandrel = optional("GetSpandrel", model.FrameObj.GetSpandrel)

    if any(ld["b"] - ld["a"] <= _SPLIT_EPS for ld in dist_loads):
        raise com.EtabsError(
            f"divide_frames: frame '{fn}' has zero-length distributed loads that cannot be split. Nothing was changed."
        )

    seg_points = _remap_point_loads(point_loads, stops)
    seg_dists = _remap_distributed_loads(dist_loads, stops)
    before = _load_resultants(point_loads, dist_loads, length)
    after = _merge_resultants(
        [
            _load_resultants(p, d, seg_len, offset)
            for p, d, (offset, seg_len) in zip(seg_points, seg_dists, _segment_offsets(stops, length))
        ]
    )
    errors = _load_balance_errors(before, after)
    if errors:
        raise com.EtabsError(f"divide_frames: load remap for '{fn}' does not balance ({'; '.join(errors)}). Nothing was changed.")

    coords = [tuple(c1[i] + t * (c2[i] - c1[i]) for i in range(3)) for t in stops]
    properties = ["section"]
    for label, value in (
        ("modifiers", mods),
        ("releases", rels),
        ("insertion_point", ins_pt),
        ("spring", spring if spring and _is_set_label(spring[0]) else None),
        ("mass", mass if mass and float(mass[0] or 0.0) != 0.0 else None),
        ("material_overwrite", mat_ow if mat_ow and _is_set_label(mat_ow[0]) else None),
        ("tc_limits", tc if tc and (tc[0] or tc[2]) else None),
        ("groups", groups if groups and int(groups[0] or 0) > 0 else None),
        ("pier", pier if pier and _is_set_label(pier[0]) else None),
        ("spandrel", spandrel if spandrel and _is_set_label(spandrel[0]) else None),
    ):
        if value is not None:
            properties.append(label)
    if abs(float(ang)) > 0.0:
        properties.append("local_axes")
    properties.append("end_length_offset")

    return {
        "frame": fn,
        "length": length,
        "stops": stops,
        "segments": list(zip(coords, coords[1:])),
        "section": sec_name,
        "local_axis_angle": float(ang),
        "end_offset": end_offset,
        "mods": mods,
        "rels": rels,
        "ins_pt": ins_pt,
        "spring": spring[0] if spring and _is_set_label(spring[0]) else None,
        "mass": float(mass[0]) if mass and float(mass[0] or 0.0) != 0.0 else None,
        "mat_ow": mat_ow[0] if mat_ow and _is_set_label(mat_ow[0]) else None,
        "tc": tuple(tc) if tc and (tc[0] or tc[2]) else None,
        "groups": [g for g in (groups[1] or ()) if str(g).strip().lower() != "all"] if groups else [],
        "pier": pier[0] if pier and _is_set_label(pier[0]) else None,
        "spandrel": spandrel[0] if spandrel and _is_set_label(spandrel[0]) else None,
        "seg_points": seg_points,
        "seg_dists": seg_dists,
        "resultants": before,
        "summary": {
            "point_loads": len(point_loads),
            "distributed_loads": len(dist_loads),
            "point_loads_written": sum(len(p) for p in seg_points),
            "distributed_loads_written": sum(len(d) for d in seg_dists),
            "properties": properties,
            "unread": unread,
        },
    }


def _apply_segment_properties(model, new_fn: str, idx: int, plan: dict) -> None:
    first, last = idx == 0, idx == len(plan["segments"]) - 1
    fo = model.FrameObj
    if plan["mods"] is not None:
        (mods,) = plan["mods"]
        com.check(fo.SetModifiers(new_fn, list(mods)), f"SetModifiers({new_fn})")
    if plan["rels"] is not None:
        ii_r, jj_r, sv, ev = plan["rels"]
        seg_ii = list(ii_r) if first else [False] * 6
        seg_jj = list(jj_r) if last else [False] * 6
        seg_sv = list(sv) if first else [0.0] * 6
        seg_ev = list(ev) if last else [0.0] * 6
        if any(seg_ii) or any(seg_jj):
            com.check(fo.SetReleases(new_fn, seg_ii, seg_jj, seg_sv, seg_ev), f"SetReleases({new_fn})")
    if plan["ins_pt"] is not None:
        cp, m2, m3, st, off1, off2, csys = plan["ins_pt"]
        com.check(
            fo.SetInsertionPoint_1(new_fn, int(cp), bool(m2), bool(m3), bool(st), list(off1), list(off2), str(csys)),
            f"SetInsertionPoint_1({new_fn})",
        )
    if plan["local_axis_angle"]:
        com.check(fo.SetLocalAxes(new_fn, plan["local_axis_angle"]), f"SetLocalAxes({new_fn})")
    auto, len1, len2, rz = plan["end_offset"]
    com.check(
        fo.SetEndLengthOffset(
            new_fn, bool(auto), float(len1) if first and not auto else 0.0, float(len2) if last and not auto else 0.0, float(rz)
        ),
        f"SetEndLengthOffset({new_fn})",
    )
    if plan["spring"]:
        com.check(fo.SetSpringAssignment(new_fn, plan["spring"]), f"SetSpringAssignment({new_fn})")
    if plan["mass"]:
        com.check(fo.SetMass(new_fn, plan["mass"], True), f"SetMass({new_fn})")
    if plan["mat_ow"]:
        com.check(fo.SetMaterialOverwrite(new_fn, plan["mat_ow"]), f"SetMaterialOverwrite({new_fn})")
    if plan["tc"]:
        ce, c, te, t = plan["tc"]
        com.check(fo.SetTCLimits(new_fn, bool(ce), float(c), bool(te), float(t)), f"SetTCLimits({new_fn})")
    for group in plan["groups"]:
        com.check(fo.SetGroupAssign(new_fn, str(group), False), f"SetGroupAssign({new_fn}, {group})")
    if plan["pier"]:
        com.check(fo.SetPier(new_fn, plan["pier"]), f"SetPier({new_fn})")
    if plan["spandrel"]:
        com.check(fo.SetSpandrel(new_fn, plan["spandrel"]), f"SetSpandrel({new_fn})")


def _apply_segment_loads(model, new_fn: str, idx: int, plan: dict) -> None:
    for ld in plan["seg_points"][idx]:
        com.check(
            model.FrameObj.SetLoadPoint(
                new_fn, ld["pattern"], ld["my_type"], ld["dir"], float(ld["u"]), float(ld["value"]), ld["csys"], True, False
            ),
            f"FrameObj.SetLoadPoint({new_fn}, {ld['pattern']})",
        )
    for ld in plan["seg_dists"][idx]:
        com.check(
            model.FrameObj.SetLoadDistributed(
                new_fn,
                ld["pattern"],
                ld["my_type"],
                ld["dir"],
                float(ld["a"]),
                float(ld["b"]),
                float(ld["v1"]),
                float(ld["v2"]),
                ld["csys"],
                True,
                False,
            ),
            f"FrameObj.SetLoadDistributed({new_fn}, {ld['pattern']})",
        )


def _verify_segment_loads(model, new_names: list[str], plan: dict) -> None:
    """Read the loads back from the new segments and compare resultants with the original."""
    parts = []
    for name, (offset, seg_len) in zip(new_names, _segment_offsets(plan["stops"], plan["length"])):
        parts.append(
            _load_resultants(
                _read_frame_point_loads(model, name, seg_len),
                _read_frame_distributed_loads(model, name, seg_len),
                seg_len,
                offset,
            )
        )
    errors = _load_balance_errors(plan["resultants"], _merge_resultants(parts))
    if errors:
        raise com.EtabsError(f"loads read back from the new segments do not match the original ({'; '.join(errors)})")


def _divide_execute(model, plan: dict) -> list[str]:
    """Create the segments, copy properties and loads, verify, then delete the original.

    Any failure before the original is deleted removes every segment created so far.
    """
    fn = plan["frame"]
    created: list[str] = []
    try:
        for idx, (s_pt, e_pt) in enumerate(plan["segments"]):
            (new_fn,) = com.check(
                model.FrameObj.AddByCoord(*s_pt, *e_pt, "", plan["section"]),
                f"FrameObj.AddByCoord(split {fn}#{idx})",
            )
            created.append(new_fn)
            _apply_segment_properties(model, new_fn, idx, plan)
            _apply_segment_loads(model, new_fn, idx, plan)
        _verify_segment_loads(model, created, plan)
        com.check(model.FrameObj.Delete(fn), f"FrameObj.Delete({fn})")
    except Exception as exc:
        rolled_back, left_over = [], []
        for name in reversed(created):
            try:
                com.check(model.FrameObj.Delete(name), f"FrameObj.Delete({name})")
                rolled_back.append(name)
            except Exception:
                left_over.append(name)
        msg = (
            f"divide_frames: dividing '{fn}' failed ({exc}). The original frame '{fn}' was kept; "
            f"rolled back new segments {rolled_back}."
        )
        if left_over:
            msg += f" Could NOT delete segments {left_over}; delete them by hand, they overlap '{fn}'."
        raise com.EtabsError(msg) from exc
    return created


@tool(writes=True, destructive=True)
def edit_geometry(
    move: MoveObjectsSpec | None = None,
    change_frame_connectivity: list[FrameConnectivitySpec] | None = None,
    divide_frames: DivideFramesSpec | None = None,
) -> dict:
    """Edit model geometry in place: move objects by (dx, dy, dz), re-connect frame endpoints,
    or divide frames by explicit ratios / at intersections with other frames and joints.

    Dividing frames recreates sub-segments while preserving section, stiffness modifiers,
    end releases and end length offsets (at outer ends), insertion point, local axis angle,
    line spring, added mass, material overwrite, T/C limits, groups, pier/spandrel labels,
    and all point and (trapezoidal) distributed frame loads, then deletes the original frame.
    Every frame is checked before anything is written: temperature loads, advanced local
    axes, curved frames, hinges or lateral bracing stop the call with nothing changed.
    Loads are cut at the split stations and their total force and moment are checked
    against the original, before writing and again after reading them back. If a step
    fails, the new segments of that frame are deleted and the original is kept.
    """
    if not any([move, change_frame_connectivity, divide_frames]):
        raise com.EtabsError("Provide at least one of `move`, `change_frame_connectivity`, or `divide_frames`.")

    out: dict = {}
    model = _editable()
    with units.units_guard(model) as prev_units:
        if move:
            if not any([move.point_names, move.frame_names, move.area_names]):
                raise com.EtabsError("`move` requires at least one of point_names, frame_names, or area_names.")
            com.check(model.SelectObj.ClearSelection(), "SelectObj.ClearSelection")
            try:
                for pn in move.point_names:
                    com.check(model.PointObj.SetSelected(pn, True), f"PointObj.SetSelected({pn})")
                for fn in move.frame_names:
                    com.check(model.FrameObj.SetSelected(fn, True), f"FrameObj.SetSelected({fn})")
                for an in move.area_names:
                    com.check(model.AreaObj.SetSelected(an, True), f"AreaObj.SetSelected({an})")
                com.check(
                    model.EditGeneral.Move(float(move.dx_m), float(move.dy_m), float(move.dz_m)),
                    "EditGeneral.Move",
                )
            finally:
                try:
                    model.SelectObj.ClearSelection()
                except Exception:
                    pass
            out["move"] = {
                "points": len(move.point_names),
                "frames": len(move.frame_names),
                "areas": len(move.area_names),
                "delta_m": [move.dx_m, move.dy_m, move.dz_m],
            }

        if change_frame_connectivity:
            def apply_conn(c: FrameConnectivitySpec):
                com.check(
                    model.EditFrame.ChangeConnectivity(c.frame_name, c.point1, c.point2),
                    f"EditFrame.ChangeConnectivity({c.frame_name})",
                )
                return c.frame_name

            out["change_frame_connectivity"] = _batch(change_frame_connectivity, apply_conn)

        if divide_frames:
            if not divide_frames.ratios and not divide_frames.at_intersections:
                raise com.EtabsError("`divide_frames` requires `ratios` and/or `at_intersections=True`.")

            # Gather all points & frame endpoints once if intersection detection is requested.
            all_pt_coords: list[tuple[float, float, float]] = []
            all_frame_segs: dict[str, tuple[tuple[float, float, float], tuple[float, float, float]]] = {}
            if divide_frames.at_intersections:
                _np, pnames = com.check(model.PointObj.GetNameList(), "PointObj.GetNameList")
                pt_map: dict[str, tuple[float, float, float]] = {}
                for pn in (pnames or ()):
                    x, y, z = com.check(model.PointObj.GetCoordCartesian(pn), f"PointObj.GetCoordCartesian({pn})")
                    pt_map[pn] = (float(x), float(y), float(z))
                all_pt_coords = list(pt_map.values())
                _nf, fnames = com.check(model.FrameObj.GetNameList(), "FrameObj.GetNameList")
                for fn in (fnames or ()):
                    p1, p2 = com.check(model.FrameObj.GetPoints(fn), f"FrameObj.GetPoints({fn})")
                    if p1 in pt_map and p2 in pt_map:
                        all_frame_segs[fn] = (pt_map[p1], pt_map[p2])

            divided: dict[str, list[str]] = {}
            skipped: list[str] = []
            plans: list[dict] = []
            # Pass 1 (read only): split stations + full preflight of every frame, so a frame
            # with an assignment we cannot carry over stops the call before anything is written.
            for fn in dict.fromkeys(divide_frames.frame_names):
                p1, p2 = com.check(model.FrameObj.GetPoints(fn), f"FrameObj.GetPoints({fn})")
                c1 = tuple(float(v) for v in com.check(model.PointObj.GetCoordCartesian(p1), f"GetCoordCartesian({p1})"))
                c2 = tuple(float(v) for v in com.check(model.PointObj.GetCoordCartesian(p2), f"GetCoordCartesian({p2})"))

                ts: list[float] = []
                if divide_frames.ratios:
                    for r in divide_frames.ratios:
                        if not (0.0 < float(r) < 1.0):
                            raise com.EtabsError(f"Split ratio must be strictly between 0 and 1, got {r}.")
                        ts.append(float(r))
                if divide_frames.at_intersections:
                    other_segs = [seg for k, seg in all_frame_segs.items() if k != fn]
                    ts.extend(_segment_split_ratios_3d(c1, c2, all_pt_coords, other_segs, tol=divide_frames.tolerance_m))

                # Deduplicate sorted ratios
                ts.sort()
                clean_ts: list[float] = []
                for t in ts:
                    if 1e-4 < t < 1.0 - 1e-4 and (not clean_ts or abs(t - clean_ts[-1]) > 1e-4):
                        clean_ts.append(t)
                if not clean_ts:
                    skipped.append(fn)
                    continue
                plans.append(_divide_preflight(model, fn, c1, c2, clean_ts))

            # Pass 2 (write): one frame at a time; a failure rolls back that frame's segments.
            transfer: dict[str, dict] = {}
            for plan in plans:
                try:
                    new_names = _divide_execute(model, plan)
                except com.EtabsError as exc:
                    if divided:
                        raise com.EtabsError(
                            f"{exc} Frames divided earlier in this call were kept: {divided}."
                        ) from exc
                    raise
                divided[plan["frame"]] = new_names
                transfer[plan["frame"]] = plan["summary"]

            out["divide_frames"] = {"divided": divided, "skipped": skipped, "transfer": transfer}

        model.View.RefreshView(0, False)
    return {**units.units_metadata(prev_units, in_guard=True), **out}


@tool(modifies_model=True, destructive=True, idempotent=True)
def set_restraints(point_names: list[str], support: Literal["fixed", "pinned", "roller", "free"]) -> dict:
    """Assign supports to points."""
    values = {
        "fixed": [True] * 6,
        "pinned": [True] * 3 + [False] * 3,
        "roller": [False, False, True, False, False, False],
        "free": [False] * 6,
    }[support]
    model = _editable()

    def apply(name: str):
        com.check(model.PointObj.SetRestraint(name, list(values)), f"PointObj.SetRestraint({name})")
        return name

    return {**units.screen_units_metadata(model), **_batch(point_names, apply)}


@tool(writes=True)
def add_load_pattern(
    name: str,
    type: Literal["dead", "superdead", "live", "reducible_live", "seismic", "wind", "roof_live", "other"],
    self_weight_multiplier: float = 0.0,
) -> dict:
    """Create a load pattern and its linear static load case."""
    model = _editable()
    _, existing = com.check(model.LoadPatterns.GetNameList(), "LoadPatterns.GetNameList")
    clash = next((n for n in (existing or ()) if n.casefold() == name.casefold()), None)
    if clash is not None:
        # ETABS names are case-insensitive; without this check Add() fails with a bare return code 1.
        raise com.EtabsError(
            f"Load pattern {clash!r} already exists (names are case-insensitive). Use it or choose another name."
        )
    com.check(model.LoadPatterns.Add(name, LOAD_PATTERN_TYPES[type], self_weight_multiplier, True), "LoadPatterns.Add")
    return {**units.screen_units_metadata(model), "load_pattern": name}


# --- add_load_combos helpers ----------------------------------------------------------
#
# A combo member is (cname_type, name, scale_factor); cname_type 0 = load case, 1 = combo
# (eCNameType_LoadCase / eCNameType_LoadCombo).

_CNAME_CASE = 0
_CNAME_COMBO = 1


def _validate_combo_batch(
    combos: list[LoadComboSpec], cases: set[str], existing_combos: set[str], overwrite: bool
) -> tuple[list[tuple[LoadComboSpec, list[tuple[int, str, float]]]], list[str]]:
    """Resolve every member of every combo before anything is written (pure).

    A member may be a load case, an existing combo, or a combo defined earlier in the
    same batch. Returns (resolved combos, errors); any error means nothing may be written.
    """
    errors: list[str] = []
    resolved: list[tuple[LoadComboSpec, list[tuple[int, str, float]]]] = []
    available = set(existing_combos)
    seen: set[str] = set()
    for c in combos:
        where = f"combo '{c.name}'"
        if not c.name.strip():
            errors.append("a combo has an empty name")
        if c.name in seen:
            errors.append(f"{where} appears twice in this batch")
        seen.add(c.name)
        if c.name in existing_combos and not overwrite:
            errors.append(f"{where} already exists; pass overwrite=true to replace it")
        if not c.factors:
            errors.append(f"{where} must have at least one factor entry")
        overrides = c.item_types or {}
        items: list[tuple[int, str, float]] = []
        for item_name, sf in c.factors.items():
            if item_name == c.name:
                errors.append(f"{where} refers to itself")
                continue
            if not math.isfinite(float(sf)):
                errors.append(f"{where}: factor for '{item_name}' is not a finite number")
                continue
            kind = overrides.get(item_name)
            in_cases, in_combos = item_name in cases, item_name in available
            later = any(o.name == item_name for o in combos)
            if kind is None:
                if in_cases and in_combos:
                    errors.append(
                        f"{where}: '{item_name}' is both a load case and a combo; set item_types to say which"
                    )
                    continue
                kind = "case" if in_cases else "combo" if (in_combos or later) else None
            if kind is None:
                errors.append(f"{where}: '{item_name}' does not exist (no load case or combo by that name)")
                continue
            if kind == "case" and not in_cases:
                errors.append(f"{where}: load case '{item_name}' does not exist")
                continue
            if kind == "combo" and not in_combos:
                errors.append(
                    f"{where}: combo '{item_name}' "
                    + ("is defined later in this batch; list it first" if later else "does not exist")
                )
                continue
            items.append((_CNAME_COMBO if kind == "combo" else _CNAME_CASE, item_name, float(sf)))
        resolved.append((c, items))
        available.add(c.name)
    return resolved, errors


def _combo_member_errors(actual: list[tuple[int, str, float]], expected: list[tuple[int, str, float]]) -> list[str]:
    """Compare a combo's member list with what it should be (pure; order does not matter)."""

    def as_map(items):
        return {(int(t), str(n)): float(sf) for t, n, sf in items}

    a, e = as_map(actual), as_map(expected)
    problems = []
    if len(actual) != len(expected):
        problems.append(f"{len(actual)} members instead of {len(expected)}")
    for key in e.keys() - a.keys():
        problems.append(f"missing {'combo' if key[0] else 'case'} '{key[1]}'")
    for key in a.keys() - e.keys():
        problems.append(f"unexpected {'combo' if key[0] else 'case'} '{key[1]}'")
    for key in e.keys() & a.keys():
        if abs(a[key] - e[key]) > 1e-9 + 1e-9 * abs(e[key]):
            problems.append(f"'{key[1]}' factor {a[key]} instead of {e[key]}")
    return problems


def _combo_items(model, name: str) -> list[tuple[int, str, float]]:
    n, types, names, sfs = com.check(model.RespCombo.GetCaseList(name), f"RespCombo.GetCaseList({name})")
    return [(int(types[i]), str(names[i]), float(sfs[i])) for i in range(int(n or 0))]


def _combo_type(model, name: str) -> int:
    (ctype,) = com.check(model.RespCombo.GetTypeOAPI(name), f"RespCombo.GetTypeOAPI({name})")
    return int(ctype)


def _write_combo(model, name: str, combo_type: int, items: list[tuple[int, str, float]]) -> None:
    com.check(model.RespCombo.Add(name, int(combo_type)), f"RespCombo.Add({name})")
    for ctype, item_name, sf in items:
        com.check(
            model.RespCombo.SetCaseList(name, int(ctype), item_name, float(sf)),
            f"RespCombo.SetCaseList({name}, {item_name})",
        )


def _verify_combo(model, name: str, combo_type: int, items: list[tuple[int, str, float]]) -> None:
    problems = _combo_member_errors(_combo_items(model, name), items)
    actual_type = _combo_type(model, name)
    if actual_type != int(combo_type):
        problems.append(f"combo type {actual_type} instead of {combo_type}")
    if problems:
        raise com.EtabsError(f"read-back of combo '{name}' does not match: {'; '.join(problems)}")


def _ensure_members(model, name: str, items: list[tuple[int, str, float]]) -> list[str]:
    """Re-add members missing from `name` (e.g. dropped when a referenced combo was re-created)."""
    present = {(t, n) for t, n, _sf in _combo_items(model, name)}
    added = []
    for ctype, item_name, sf in items:
        if (ctype, item_name) not in present:
            com.check(
                model.RespCombo.SetCaseList(name, int(ctype), item_name, float(sf)),
                f"RespCombo.SetCaseList({name}, {item_name})",
            )
            added.append(f"{name} <- {item_name}")
    return added


def _rollback_combos(model, journal: list[str], snapshots: dict, parents: dict) -> tuple[list[str], list[str], list[str]]:
    """Undo this call: delete combos it created, restore replaced ones from their snapshot."""
    restored, removed, failed = [], [], []
    for name in reversed(journal):
        try:
            model.RespCombo.Delete(name)  # may not exist if Add itself failed
        except Exception:
            pass
        if name not in snapshots:
            removed.append(name)
            continue
        snap = snapshots[name]
        try:
            _write_combo(model, name, snap["combo_type"], snap["items"])
            restored.append(name)
        except Exception as exc:
            failed.append(f"{name} ({exc})")
    # Re-creating one combo can drop references held by another, so check all at the end.
    to_check = [(n, snapshots[n]["combo_type"], snapshots[n]["items"]) for n in restored]
    to_check += [(p, None, items) for p, items in parents.items()]
    for name, ctype, items in to_check:
        try:
            _ensure_members(model, name, items)
            _verify_combo(model, name, _combo_type(model, name) if ctype is None else ctype, items)
        except Exception as exc:
            if name in restored:
                restored.remove(name)
            failed.append(f"{name} ({exc})")
    return restored, removed, failed


@tool(writes=True, destructive=True)
def add_load_combos(combos: list[LoadComboSpec], overwrite: bool = False) -> dict:
    """Create load combinations from explicit factor tables (e.g. ULS_*, SLS_*, FDN_*).

    The whole batch is checked first (every member must be an existing load case, an
    existing combo or a combo listed earlier in the batch); on any error nothing is changed.
    With overwrite=true the old definitions are saved first. Every combo is read back after
    writing; if a write or a check fails, the combos written by this call are removed and
    the replaced ones are restored from the saved definitions, then the error is raised.
    """
    model = _editable()
    _nc, case_names = com.check(model.LoadCases.GetNameList(), "LoadCases.GetNameList")
    _, existing = com.check(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
    cases, existing_set = set(case_names or ()), set(existing or ())

    resolved, errors = _validate_combo_batch(combos, cases, existing_set, overwrite)
    if errors:
        raise com.EtabsError("add_load_combos: nothing was changed. " + "; ".join(errors))

    batch_names = {c.name for c in combos}
    replaced = [c.name for c in combos if c.name in existing_set]
    snapshots = {name: {"combo_type": _combo_type(model, name), "items": _combo_items(model, name)} for name in replaced}
    # Combos outside the batch that use a combo we re-create: Delete may drop that reference.
    parents: dict[str, list[tuple[int, str, float]]] = {}
    if replaced:
        for other in sorted(existing_set - batch_names):
            items = _combo_items(model, other)
            if any(t == _CNAME_COMBO and n in snapshots for t, n, _sf in items):
                parents[other] = items

    journal: list[str] = []
    repaired: list[str] = []
    current = ""
    try:
        for spec, items in resolved:
            current = spec.name
            journal.append(spec.name)
            if spec.name in snapshots:
                com.check(model.RespCombo.Delete(spec.name), f"RespCombo.Delete({spec.name})")
            _write_combo(model, spec.name, _COMBO_TYPES[spec.combo_type], items)
            _verify_combo(model, spec.name, _COMBO_TYPES[spec.combo_type], items)
        # A later Delete may have dropped references from combos written earlier or from parents.
        current = "(final check)"
        for spec, items in resolved:
            repaired += _ensure_members(model, spec.name, items)
            _verify_combo(model, spec.name, _COMBO_TYPES[spec.combo_type], items)
        for parent, items in parents.items():
            repaired += _ensure_members(model, parent, items)
            _verify_combo(model, parent, _combo_type(model, parent), items)
    except Exception as exc:
        restored, removed, failed = _rollback_combos(model, journal, snapshots, parents)
        msg = (
            f"add_load_combos failed at '{current}': {exc}. Rolled back: restored {restored}, removed {removed}."
        )
        if failed:
            msg += f" Could NOT restore {failed}; check these combos in ETABS."
        else:
            msg += " The original combo definitions are back in place."
        raise com.EtabsError(msg) from exc

    return {
        **units.screen_units_metadata(model),
        "done": [c.name for c in combos],
        "overwritten": replaced,
        "verified": True,
        "repaired_references": repaired,
    }


@tool(writes=True, destructive=True)
def assign_frame_uniform_load(frame_names: list[str], load_pattern: str, value: float, replace: bool = True) -> dict:
    """Uniform gravity load on whole frames, kN/m (positive acts downward)."""
    model = _editable()
    with units.units_guard(model) as prev_units:
        def apply(name: str):
            com.check(
                model.FrameObj.SetLoadDistributed(
                    name, load_pattern, 1, DIR_GRAVITY, 0.0, 1.0, value, value, "Global", True, replace
                ),
                f"FrameObj.SetLoadDistributed({name})",
            )
            return name

        result = _batch(frame_names, apply)
    return {**units.units_metadata(prev_units, in_guard=True), **result}


@tool(writes=True, destructive=True)
def assign_area_uniform_load(area_names: list[str], load_pattern: str, value: float, replace: bool = True) -> dict:
    """Uniform gravity load on areas, kN/m2 (positive acts downward)."""
    model = _editable()
    with units.units_guard(model) as prev_units:
        def apply(name: str):
            com.check(
                model.AreaObj.SetLoadUniform(name, load_pattern, value, DIR_GRAVITY, replace, "Global"),
                f"AreaObj.SetLoadUniform({name})",
            )
            return name

        result = _batch(area_names, apply)
    return {**units.units_metadata(prev_units, in_guard=True), **result}

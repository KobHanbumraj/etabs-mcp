"""Concrete frame, shear wall, and slab design tools (ACI 318-19 default)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from .. import com
from ..app import columns, page, tool
from ..etabs_client import api, session, units
from .model import _batch, _edit_table_rows
from .query import _names, split_table

_ITEM_OBJECTS = 0  # eItemType.Objects

# Verified on ETABS 22.7.0 DesignConcrete.ACI318_19.SetOverwrite(frame, 1, val)
_ACI318_19_FRAMING_TYPES: dict[str, float] = {
    "program_default": 0.0,
    "sway_special": 1.0,
    "sway_intermediate": 2.0,
    "sway_ordinary": 3.0,
    "non_sway": 4.0,
}


class ConcreteOverwriteAssign(BaseModel):
    frame_names: list[str]
    framing_type: Literal[
        "program_default",
        "sway_special",
        "sway_intermediate",
        "sway_ordinary",
        "non_sway",
    ] | None = Field(None, description="ACI 318-19 seismic framing type (item 1)")
    raw_items: dict[int, float] | None = Field(
        None,
        description="Optional advanced ACI 318-19 overwrite items {item_index: value} (1..13; 0 resets to Program Determined)",
    )


@tool(modifies_model=True, destructive=False, idempotent=True)
def set_concrete_design_options(
    code: str = "",
    preferences: dict[str, str | int | float | bool] | None = None,
    frame_overwrites: list[ConcreteOverwriteAssign] | None = None,
    shear_wall_strength_combos: list[str] | None = None,
) -> dict:
    """Configure ACI 318-19 concrete design preferences, per-frame overwrites, and shear-wall combos.

    `preferences` edits keys in `Concrete Frame Design Preferences - ACI 318-19`
    (e.g. SDC, Omega0, Rho, Sds, PhiTen, PhiCompTied, PhiShrTor, PhiShrSeis,
    PatLLF, DCLimit, IgnorePu, Design4BCCR, MinEcc).
    `frame_overwrites` sets member-level ACI 318-19 overwrites (e.g. framing_type).
    """
    if not any([code, preferences, frame_overwrites, shear_wall_strength_combos is not None]):
        raise com.EtabsError("Provide at least one of `code`, `preferences`, `frame_overwrites`, or `shear_wall_strength_combos`.")

    out: dict = {}
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        dc = model.DesignConcrete
        if code:
            com.check(dc.SetCode(code), f"DesignConcrete.SetCode({code})")
        (active_code,) = com.check(dc.GetCode(), "DesignConcrete.GetCode")
        out["code"] = active_code

        if preferences:
            table_key = f"Concrete Frame Design Preferences - {active_code}"

            def update_prefs(existing: list[dict[str, str]], fields: list[str]) -> list[dict[str, str]]:
                if not existing:
                    raise com.EtabsError(f"Preferences table '{table_key}' has no rows.")
                unknown = [k for k in preferences if k not in fields]
                if unknown:
                    raise com.EtabsError(
                        f"Unknown preference key(s) for '{table_key}': {', '.join(unknown)}. Valid keys: {', '.join(fields)}"
                    )
                row = dict(existing[0])
                for k, v in preferences.items():
                    if isinstance(v, bool):
                        row[k] = "Yes" if v else "No"
                    else:
                        row[k] = str(v)
                return [row] + existing[1:]

            out["preferences"] = _edit_table_rows(model.DatabaseTables, table_key, update_prefs)

        if frame_overwrites:
            dc19 = dc.ACI318_19
            items = []
            for grp in frame_overwrites:
                pairs: list[tuple[int, float]] = []
                if grp.framing_type is not None:
                    pairs.append((1, _ACI318_19_FRAMING_TYPES[grp.framing_type]))
                if grp.raw_items:
                    for idx, val in grp.raw_items.items():
                        pairs.append((int(idx), float(val)))
                if not pairs:
                    raise com.EtabsError("ConcreteOverwriteAssign requires `framing_type` and/or `raw_items`.")
                for fn in grp.frame_names:
                    items.append((fn, pairs))

            def apply_ovw(entry):
                fn, pairs = entry
                for idx, val in pairs:
                    com.check(dc19.SetOverwrite(fn, idx, val, _ITEM_OBJECTS), f"ACI318_19.SetOverwrite({fn}, {idx})")
                return fn

            out["frame_overwrites"] = _batch(items, apply_ovw)

        if shear_wall_strength_combos is not None:
            all_combos = _names(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
            wanted = set(shear_wall_strength_combos)
            missing = wanted - set(all_combos)
            if missing:
                raise com.EtabsError(f"Unknown load combination(s): {', '.join(sorted(missing))}")
            dsw = model.DesignShearWall
            for cname in all_combos:
                com.check(dsw.SetComboStrength(cname, cname in wanted), f"DesignShearWall.SetComboStrength({cname})")
            out["shear_wall_strength_combos"] = shear_wall_strength_combos

    return {**units.units_metadata(prev_units, in_guard=True), **out}


@tool(modifies_model=True, destructive=True, idempotent=False)
def run_concrete_design(
    code: str = "",
    strength_combos: list[str] | None = None,
    design_target: Literal["frame", "slab"] = "frame",
) -> dict:
    """Run concrete frame design (e.g. code='ACI 318-19') or concrete slab strip design. Analysis must be run first."""
    model = com.sap_model()
    if not api.get_model_is_locked(model):
        raise com.EtabsError("Analysis results are required before running design. Run run_analysis first.")

    if design_target == "slab":
        com.check(model.DesignConcreteSlab.StartSlabDesign(), "DesignConcreteSlab.StartSlabDesign")
        return {
            **units.screen_units_metadata(model),
            "design_target": "slab",
            "completed": True,
        }

    dc = model.DesignConcrete
    if code:
        com.check(dc.SetCode(code), f"DesignConcrete.SetCode({code})")
    (active_code,) = com.check(dc.GetCode(), "DesignConcrete.GetCode")

    if strength_combos is not None:
        all_combos = _names(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
        wanted = set(strength_combos)
        missing = wanted - set(all_combos)
        if missing:
            raise com.EtabsError(f"Unknown load combination(s): {', '.join(sorted(missing))}")
        for cname in all_combos:
            com.check(dc.SetComboStrength(cname, cname in wanted), f"DesignConcrete.SetComboStrength({cname})")

    com.check(dc.StartDesign(), "DesignConcrete.StartDesign")
    return {
        **units.screen_units_metadata(model),
        "design_target": "frame",
        "code": active_code,
        "results_available": api.get_results_available(dc),
        "strength_combos_selected": strength_combos,
    }


# eFrameDesignOrientation (verified in comtypes.gen.ETABSv1 for ETABS 22.7.0)
_DESIGN_ORIENTATION: dict[int, str] = {1: "column", 2: "beam", 3: "brace", 4: "null", 5: "other"}

# Design orientations read for each frame member type in whole-model mode. Frames with
# any other known orientation are counted as `wrong_type` and not queried. Joint design
# results exist on columns only (checked live on ETABS 22.7.0, 2026-12-06: beams return
# empty joint results).
_EXPECTED_ORIENTATION: dict[str, frozenset[int]] = {
    "beam": frozenset({2}),
    "column": frozenset({1}),
    "joint": frozenset({1}),
}

# Slab strip statuses that clearly mean "passed" (compared stripped, case-insensitive).
# Every other status, including ones not recognised yet, is flagged for engineer review.
_SLAB_PASS_STATUSES = frozenset({"", "no messages", "ok", "pass", "passed"})

_COVERAGE_LIST_CAP = 50


def _slab_needs_review(status) -> bool:
    return str(status or "").strip().lower() not in _SLAB_PASS_STATUSES


def _model_file(model) -> str:
    """.EDB path of the open model (the '.$et' ETABS reports after a save is mapped back to the .EDB).

    Never saved -> ETABS's raw name (e.g. '(Untitled)'); '' if unreadable.
    """
    try:
        resolved = session.resolve_model_path(model)
        if resolved:
            return resolved
        name = api.get_open_model_filename(model, True)
    except Exception:
        return ""
    return name if isinstance(name, str) else ""


_BEAM_PROVIDED_KEYS = ("top_area_prov_m2", "bot_area_prov_m2", "vmajor_area_prov_m2_per_m")


def _is_negative(value) -> bool:
    try:
        return float(value) < 0.0
    except (TypeError, ValueError):
        return False


def _beam_rows(r: list) -> list[dict]:
    rows = columns(
        frame=r[1],
        location_m=r[2],
        top_combo=r[3],
        top_area_m2=r[4],
        top_area_req_m2=r[5],
        top_area_min_m2=r[6],
        top_area_prov_m2=r[7],
        bot_combo=r[8],
        bot_area_m2=r[9],
        bot_area_req_m2=r[10],
        bot_area_min_m2=r[11],
        bot_area_prov_m2=r[12],
        vmajor_combo=r[13],
        vmajor_area_m2_per_m=r[14],
        vmajor_area_req_m2_per_m=r[15],
        vmajor_area_min_m2_per_m=r[16],
        vmajor_area_prov_m2_per_m=r[17],
        tl_combo=r[18],
        tl_area_m2=r[19],
        tt_combo=r[20],
        tt_area_m2_per_m=r[21],
        error=r[22],
        warning=r[23],
    )
    for row in rows:
        # ETABS reports "no provided rebar" (design mode, rebar not assigned) as a small
        # negative sentinel such as -1e-6: report it as None rather than a fake area.
        for key in _BEAM_PROVIDED_KEYS:
            if _is_negative(row[key]):
                row[key] = None
        row["top_area_cm2"] = round(float(row["top_area_m2"]) * 10_000.0, 3)
        row["bot_area_cm2"] = round(float(row["bot_area_m2"]) * 10_000.0, 3)
        row["vmajor_area_cm2_per_m"] = round(float(row["vmajor_area_m2_per_m"]) * 10_000.0, 3)
        row["tl_area_cm2"] = round(float(row["tl_area_m2"]) * 10_000.0, 3)
        row["tt_area_cm2_per_m"] = round(float(row["tt_area_m2_per_m"]) * 10_000.0, 3)
    return rows


def _column_rows(r: list) -> list[dict]:
    rows = columns(
        frame=r[1],
        option=r[2],
        location_m=r[3],
        pmm_combo=r[4],
        pmm_area_m2=r[5],
        pmm_ratio=r[6],
        vmajor_combo=r[7],
        av_major_m2_per_m=r[8],
        vminor_combo=r[9],
        av_minor_m2_per_m=r[10],
        error=r[11],
        warning=r[12],
    )
    for row in rows:
        row["pmm_area_cm2"] = round(float(row["pmm_area_m2"]) * 10_000.0, 3)
        row["av_major_cm2_per_m"] = round(float(row["av_major_m2_per_m"]) * 10_000.0, 3)
        row["av_minor_cm2_per_m"] = round(float(row["av_minor_m2_per_m"]) * 10_000.0, 3)
    return rows


def _joint_rows(r: list) -> list[dict]:
    return columns(
        frame=r[1],
        js_major_combo=r[2],
        js_ratio_major=r[3],
        js_minor_combo=r[4],
        js_ratio_minor=r[5],
        bcc_major_combo=r[6],
        bcc_ratio_major=r[7],
        bcc_minor_combo=r[8],
        bcc_ratio_minor=r[9],
        error=r[10],
        warning=r[11],
    )


_FRAME_SUMMARY = {
    "beam": ("GetSummaryResultsBeam_2", _beam_rows),
    "column": ("GetSummaryResultsColumn", _column_rows),
    "joint": ("GetSummaryResultsJoint", _joint_rows),
}


def _frame_orientation(frame_obj, name: str) -> int | None:
    """eFrameDesignOrientation value, or None when it cannot be read."""
    try:
        res = frame_obj.GetDesignOrientation(name)
    except Exception:
        return None
    if not isinstance(res, (list, tuple)) or len(res) < 2 or res[-1] != 0:
        return None
    try:
        return int(res[0])
    except (TypeError, ValueError):
        return None


def _capped(items: list) -> list:
    return items[:_COVERAGE_LIST_CAP]


_WALL_TABLE_DEFAULT = {
    "pier": "Shear Wall Pier Design Summary - ACI 318-19",
    "spandrel": "Shear Wall Spandrel Design Summary - ACI 318-19",
}

# Table field -> output key. Field names verified on ETABS 22.7.0 (pier, Uniform design,
# live export 2026-12-06). Fields not listed keep a snake_case name; _WALL_SKIP drops
# leg end coordinates, which cost tokens and say nothing about the design.
_WALL_FIELDS = {
    "Story": "story",
    "Pier": "pier",
    "Spandrel": "spandrel",
    "Station": "station",
    "DesignType": "design_type",
    "PierLeg": "pier_leg",
    "EdgeBar": "edge_bar",
    "EndBar": "end_bar",
    "BarSpacing": "bar_spacing_m",
    "ReinfPcent": "reinf_percent",
    "CurrPcent": "current_percent",
    "Length": "length_m",
    "Thickness": "thickness_m",
    "ShearAv": "shear_av_m2_per_m",
    "StrCompLft": "stress_comp_left_kn_m2",
    "StrCompRt": "stress_comp_right_kn_m2",
    "StrLimitLft": "stress_limit_left_kn_m2",
    "StrLimitRt": "stress_limit_right_kn_m2",
    "CDepthLeft": "c_depth_left_m",
    "CLimitLeft": "c_limit_left_m",
    "CDepthRight": "c_depth_right_m",
    "CLimitRight": "c_limit_right_m",
    "BZoneL": "boundary_zone_left_m",
    "BZoneR": "boundary_zone_right_m",
    "WarnMsg": "warning",
    "ErrMsg": "error",
}
_WALL_SKIP = {"LegX1", "LegY1", "LegX2", "LegY2"}
_WALL_TEXT = {"story", "pier", "spandrel", "station", "design_type", "pier_leg", "edge_bar", "end_bar", "warning", "error"}
_NO_MESSAGE = {"", "no message", "no messages"}


def _snake(field: str) -> str:
    out = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", field)
    return re.sub(r"[^0-9a-zA-Z]+", "_", out).strip("_").lower()


def _wall_value(key: str, raw):
    text = "" if raw is None else str(raw).strip()
    if key in ("warning", "error"):
        return "" if text.lower() in _NO_MESSAGE else text
    if key in _WALL_TEXT:
        return text
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return text


def _wall_rows(fields: list[str], count: int, data: list) -> list[dict]:
    rows = []
    for record in split_table(fields, count, data):
        row = {}
        for field, raw in record.items():
            if field in _WALL_SKIP:
                continue
            key = _WALL_FIELDS.get(field) or _snake(field)
            row[key] = _wall_value(key, raw)
        av = row.get("shear_av_m2_per_m")
        if isinstance(av, float):
            row["shear_av_cm2_per_m"] = round(av * 10_000.0, 3)
        rows.append(row)
    return rows


def _wall_summary_table(model, kind: Literal["pier", "spandrel"]) -> str:
    """Return the shear wall `kind` design summary table key, or raise if wall design was not run.

    cDesignShearWall has no GetResultsAvailable (ETABS 22.7.0 OAPI). GetAvailableTables
    lists only tables that have data, so a missing `<kind> ... summary` table means wall
    design was not run. If the table list itself cannot be read, the ACI 318-19 table
    name is tried directly.
    """
    try:
        _n, keys, names, _import = com.check(
            model.DatabaseTables.GetAvailableTables(), "DatabaseTables.GetAvailableTables"
        )
    except Exception:
        return _WALL_TABLE_DEFAULT[kind]
    found = [key for key, name in zip(keys or (), names or ()) if kind in f"{key} {name}".lower() and "summary" in f"{key} {name}".lower()]
    if not found:
        raise com.EtabsError(
            f"No shear wall {kind} design results in this model (no {kind} design summary table). "
            "Run shear wall design in ETABS first (Design > Shear Wall Design > Start Design); "
            "this MCP cannot start shear wall design."
        )
    return next((key for key in found if "aci 318-19" in key.lower()), found[0])


def _read_wall_summary(model, kind: Literal["pier", "spandrel"]) -> tuple[str, list[dict]]:
    """Read shear wall pier/spandrel design results from the database table.

    DesignShearWall.Get{Pier,Spandrel}SummaryResults is never called: without wall design
    results it hung ETABS for over 3 minutes, and with them GetPierSummaryResults crashed
    the MCP server process (0xc0000005 access violation) in live tests on ETABS 22.7.0
    (2026-12-06), while the summary table read normally.
    """
    table = _wall_summary_table(model, kind)
    _keys, _version, fields, count, data = com.check(
        model.DatabaseTables.GetTableForDisplayArray(table, [""], "All"), f"GetTableForDisplayArray({table})"
    )
    return table, _wall_rows(list(fields or ()), count, list(data or ()))


def _count_by_orientation(wrong: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in wrong:
        counts[item["orientation"]] = counts.get(item["orientation"], 0) + 1
    return counts


def _read_frame_design(model, dc, member_type: str, targets: list[str], explicit: bool) -> tuple[list[dict], dict]:
    """Read beam/column/joint design summaries and account for every target member.

    explicit=True (caller named the frames): any API failure raises, as before.
    explicit=False (whole model): the design orientation is checked first; frames of
    another type are counted as `wrong_type`, read failures are listed in `failed`
    with the member name and return code / error, never dropped silently.
    """
    method_name, to_rows = _FRAME_SUMMARY[member_type]
    read = getattr(dc, method_name)
    wanted = _EXPECTED_ORIENTATION[member_type]

    rows: list[dict] = []
    succeeded = 0
    empty: list[str] = []
    failed: list[dict] = []
    wrong: list[dict] = []
    orient_read = orient_missing = 0

    for target in targets:
        orient: int | None = None
        if not explicit:
            orient = _frame_orientation(model.FrameObj, target)
            if orient is None:
                orient_missing += 1
            else:
                orient_read += 1
                if orient not in wanted:
                    wrong.append({"member": target, "orientation": _DESIGN_ORIENTATION.get(orient, str(orient))})
                    continue
        label = _DESIGN_ORIENTATION.get(orient, str(orient)) if orient is not None else "unknown"
        action = f"DesignConcrete.{method_name}({target})"

        if explicit:
            r = com.check(read(target, ItemType=_ITEM_OBJECTS), action)
        else:
            try:
                res = read(target, ItemType=_ITEM_OBJECTS)
            except Exception as exc:
                failed.append({"member": target, "orientation": label, "error": f"{type(exc).__name__}: {exc}"})
                continue
            if not isinstance(res, (list, tuple)) or not res:
                failed.append(
                    {
                        "member": target,
                        "orientation": label,
                        "return_code": res if isinstance(res, int) else None,
                        "error": f"{action} returned no result arrays.",
                    }
                )
                continue
            code = res[-1]
            if code != 0:
                failed.append(
                    {
                        "member": target,
                        "orientation": label,
                        "return_code": code,
                        "error": f"ETABS API call failed: {action} (return code {code}).",
                    }
                )
                continue
            r = list(res[:-1])

        if not r or not r[0]:
            empty.append(target)
            continue
        rows.extend(to_rows(r))
        succeeded += 1

    if explicit:
        source = "not_checked"
    elif orient_missing == 0:
        source = "GetDesignOrientation"
    elif orient_read == 0:
        source = "unavailable"
    else:
        source = "partial"

    expected = succeeded + len(empty) + len(failed)
    coverage = {
        "mode": "explicit" if explicit else "whole_model",
        "checked_members": len(targets),
        "expected_members": expected,
        "succeeded_members": succeeded,
        "wrong_type_members": len(wrong),
        "empty_result_members": len(empty),
        "failed_members": len(failed),
        "failed": _capped(failed),
        "failed_truncated": len(failed) > _COVERAGE_LIST_CAP,
        "empty_result": _capped(empty),
        "empty_result_truncated": len(empty) > _COVERAGE_LIST_CAP,
        # Counts only: listing every column when asking for beams costs tokens and says nothing.
        "wrong_type_by_orientation": _count_by_orientation(wrong),
        "orientation_source": source,
        "complete": succeeded + len(empty) == expected,
    }
    return rows, coverage


@tool()
def get_design_summary(
    member_type: Literal["beam", "column", "joint", "pier", "spandrel", "slab"],
    frame_names: list[str] | None = None,
    only_errors: bool = False,
    limit: int = 200,
    offset: int = 0,
) -> dict:
    """Read concrete design summary (beam/column/joint frame design, shear-wall pier/spandrel, or slab strips).

    Returns rebar areas in both m2 (or m2/m) and cm2 (or cm2/m), including
    required/min/provided breakdowns for beams, shear stirrups Av/s, torsion
    Al and At/s, column PMM ratios, joint shear/BCC ratios, and error/warning flags.

    Slab rows keep the raw ETABS `status`; only clearly passing statuses (empty,
    'No Messages', 'OK', 'Pass', 'Passed') are treated as passed, every other row gets
    `needs_review=True`, is counted in `status_review_rows` and is kept by `only_errors`.
    For beam/column/joint, `coverage` accounts for every member checked: succeeded,
    wrong type (counts per orientation), empty result, and failed reads (with member
    name and return code). Joint results exist on columns only. Beam `*_prov_*` fields
    are null when ETABS has no provided rebar.

    pier/spandrel need shear wall design run in ETABS itself (this MCP cannot start it);
    without it the call fails at once with a clear error. They are read from the
    `Shear Wall <Pier|Spandrel> Design Summary` table (named in `source_table`), one
    row per story/station/leg; 'No Message' warnings/errors become empty strings.
    """
    coverage: dict | None = None
    source_table: str | None = None
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        model_file = _model_file(model)
        dc = model.DesignConcrete
        active_code = ""
        try:
            (active_code,) = com.check(dc.GetCode(), "DesignConcrete.GetCode")
        except Exception:
            active_code = ""

        rows: list[dict] = []

        if member_type in ("beam", "column", "joint"):
            if not api.get_results_available(dc):
                raise com.EtabsError("No concrete frame design results available. Call run_concrete_design first.")
            explicit = bool(frame_names)
            targets = list(frame_names) if explicit else _names(model.FrameObj.GetNameList(), "FrameObj.GetNameList")
            rows, coverage = _read_frame_design(model, dc, member_type, targets, explicit)

        elif member_type in ("pier", "spandrel"):
            source_table, rows = _read_wall_summary(model, member_type)

        else:  # slab
            r = com.check(
                model.DesignConcreteSlab.GetSummaryResultsFlexureAndShear(),
                "DesignConcreteSlab.GetSummaryResultsFlexureAndShear",
            )
            rows = columns(
                story=r[0],
                strip=r[1],
                span_id=r[2],
                location=r[3],
                top_combo=r[4],
                top_moment_kn_m=r[5],
                top_area_m2=r[6],
                bot_combo=r[7],
                bot_moment_kn_m=r[8],
                bot_area_m2=r[9],
                v_combo=r[10],
                v_force_kn=r[11],
                v_area_m2_per_m=r[12],
                status=r[13],
                layer=r[14],
            )
            for row in rows:
                row["top_area_cm2"] = round(float(row["top_area_m2"]) * 10_000.0, 3)
                row["bot_area_cm2"] = round(float(row["bot_area_m2"]) * 10_000.0, 3)
                row["needs_review"] = _slab_needs_review(row["status"])

    error_count = sum(1 for row in rows if str(row.get("error") or "").strip())
    warning_count = sum(1 for row in rows if str(row.get("warning") or "").strip())
    review_count = sum(1 for row in rows if row.get("needs_review"))
    if only_errors:
        rows = [
            row
            for row in rows
            if str(row.get("error") or "").strip() or str(row.get("warning") or "").strip() or row.get("needs_review")
        ]

    return {
        **units.units_metadata(prev_units, in_guard=True),
        "code": active_code,
        "member_type": member_type,
        "model_file": model_file,
        "error_rows": error_count,
        "warning_rows": warning_count,
        "status_review_rows": review_count,
        "coverage": coverage,
        "source_table": source_table,
        **page(rows, limit, offset),
    }

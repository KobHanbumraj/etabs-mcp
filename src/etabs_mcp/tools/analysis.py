"""Running the analysis and reading results (kN, m)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Literal

from .. import com
from ..app import columns, page, tool
from ..etabs_client import api, units
from .design import _frame_orientation
from .query import _resolve_story

_CASE_STATUS = {1: "not run", 2: "could not start", 3: "not finished", 4: "finished"}
_OBJECT_ELM = 0  # eItemTypeElm.ObjectElm
_FORCE_COMPONENTS = ("p", "v2", "v3", "t", "m2", "m3")
_FORCE_INDEX = {"p": 8, "v2": 9, "v3": 10, "t": 11, "m2": 12, "m3": 13}  # FrameForce output positions
_MEMBER_ORIENTATION = {"column": 1, "beam": 2, "brace": 3}  # eFrameDesignOrientation
_LIST_CAP = 50


def _case_status(model) -> list[dict]:
    _n, names, status = com.check(model.Analyze.GetCaseStatus(), "Analyze.GetCaseStatus")
    return [{"case": n, "status": _CASE_STATUS.get(s, str(s))} for n, s in zip(names or (), status or ())]


@tool()
def get_case_status() -> list[dict]:
    """Report whether each load case has been analysed."""
    return _case_status(com.sap_model())


@tool(modifies_model=True, destructive=True, idempotent=False)
def run_analysis() -> dict:
    """Run the analysis. The model must already be saved; large models take minutes."""
    model = com.sap_model()
    filename = api.get_open_model_filename(model, True)
    if not filename or filename.startswith("("):
        raise com.EtabsError("Save the model first (save_model with a path).")
    com.check(model.Analyze.RunAnalysis(), "Analyze.RunAnalysis")
    return {**units.screen_units_metadata(model), "cases": _case_status(model)}


@tool(modifies_model=True, destructive=True, idempotent=True)
def unlock_model() -> dict:
    """Unlock the model for editing. THIS DELETES ALL ANALYSIS RESULTS - ask the user first."""
    model = com.sap_model()
    com.check(model.SetModelIsLocked(False), "SetModelIsLocked")
    return {**units.screen_units_metadata(model), "model_locked": False}


def _snapshot_output_selection(model, setup) -> tuple[list[str], list[str]]:
    """Cases and combos currently selected for output. Raises before anything is changed."""
    _nc, case_names = com.check(model.LoadCases.GetNameList(), "LoadCases.GetNameList")
    _nk, combo_names = com.check(model.RespCombo.GetNameList(), "RespCombo.GetNameList")
    selected_cases: list[str] = []
    selected_combos: list[str] = []
    unreadable: list[str] = []
    for kind, names, getter, out in (
        ("case", case_names, setup.GetCaseSelectedForOutput, selected_cases),
        ("combo", combo_names, setup.GetComboSelectedForOutput, selected_combos),
    ):
        for name in names or ():
            try:
                res = getter(name)
            except Exception as exc:
                unreadable.append(f"{kind} {name} ({type(exc).__name__}: {exc})")
                continue
            if not isinstance(res, (list, tuple)) or not res or res[-1] != 0:
                unreadable.append(f"{kind} {name} (return code {res[-1] if isinstance(res, (list, tuple)) and res else res})")
                continue
            if res[0]:
                out.append(name)
    if unreadable:
        raise com.EtabsError(
            "Cannot read the current output selection, so it could not be restored afterwards; "
            "nothing was changed. Unreadable: " + "; ".join(unreadable)
        )
    return selected_cases, selected_combos


def _restore_output_selection(setup, cases: list[str], combos: list[str], *, strict: bool, error: BaseException | None) -> None:
    """Put back the engineer's output selection.

    strict=True (the read succeeded): any failure raises EtabsError.
    strict=False (a primary exception is propagating): failures never replace it; they
    are attached to it as a note where Python supports that.
    """
    failures: list[str] = []

    def attempt(action: str, fn) -> None:
        try:
            res = fn()
        except Exception as exc:
            failures.append(f"{action} ({type(exc).__name__}: {exc})")
            return
        code = res[-1] if isinstance(res, (list, tuple)) and res else res
        if code != 0:
            failures.append(f"{action} (return code {code})")

    attempt("DeselectAllCasesAndCombosForOutput", setup.DeselectAllCasesAndCombosForOutput)
    for name in cases:
        attempt(f"SetCaseSelectedForOutput({name})", lambda n=name: setup.SetCaseSelectedForOutput(n))
    for name in combos:
        attempt(f"SetComboSelectedForOutput({name})", lambda n=name: setup.SetComboSelectedForOutput(n))

    if not failures:
        return
    message = "Could not restore the previous ETABS output selection: " + "; ".join(failures)
    if strict:
        raise com.EtabsError(message)
    add_note = getattr(error, "add_note", None)
    if add_note is not None:
        add_note(message)


@contextmanager
def _results(cases: list[str], combinations: list[str]):
    """Select output cases for reading, then restore the engineer's previous selection.

    The previous case/combo output selection is restored on success and on error; a
    failure while restoring never hides the original exception.
    """
    if not cases and not combinations:
        raise com.EtabsError("Give at least one load case or load combination (see list_loads).")
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        setup = model.Results.Setup
        prev_cases, prev_combos = _snapshot_output_selection(model, setup)
        error: BaseException | None = None
        try:
            com.check(setup.DeselectAllCasesAndCombosForOutput(), "DeselectAllCasesAndCombosForOutput")
            for name in cases:
                com.check(setup.SetCaseSelectedForOutput(name), f"SetCaseSelectedForOutput({name})")
            for name in combinations:
                com.check(setup.SetComboSelectedForOutput(name), f"SetComboSelectedForOutput({name})")
            yield model.Results, prev_units
        except BaseException as exc:
            error = exc
            raise
        finally:
            _restore_output_selection(setup, prev_cases, prev_combos, strict=error is None, error=error)


def _require(count: int) -> None:
    if not count:
        raise com.EtabsError("No results. Check get_case_status and run_analysis.")


_FORCE_DECIMALS = 4  # 0.0001 kN / kN-m / m: drops solver noise such as 1e-14 without hiding real values


def _clean(value: float) -> float:
    """Round to _FORCE_DECIMALS and turn -0.0 into 0.0."""
    return round(float(value), _FORCE_DECIMALS) + 0.0


def _natural_key(name: str) -> tuple:
    """Frame names in number order ("2" before "11"), others after them by text."""
    return (0, int(name), "") if name.isdigit() else (1, 0, name)


def _force_envelope(r) -> dict:
    """Largest |value| of each force component over all stations and cases of one FrameForce result."""
    count = int(r[0])
    out: dict = {}
    for comp in _FORCE_COMPONENTS:
        values = [_clean(v) for v in r[_FORCE_INDEX[comp]][:count]]
        best = max(range(count), key=lambda i: abs(values[i]))
        out[comp] = {
            "value": values[best],
            "case": r[5][best],
            "step_type": r[6][best],
            "station_m": _clean(r[2][best]),
        }
    return out


def _frame_force_max(
    case_list: list[str],
    combo_list: list[str],
    names: list[str],
    member_type: str,
    story: str,
    sort_by: str,
    limit: int,
    offset: int,
) -> dict:
    model = com.sap_model()
    frames = com.check(model.FrameObj.GetAllFrames(), "FrameObj.GetAllFrames")
    info = {n: {"story": s, "section": sec} for n, sec, s in zip(frames[1] or (), frames[2] or (), frames[3] or ())}

    orientation_unknown: list[str] = []
    if names:
        unknown = [n for n in names if n not in info]
        if unknown:
            raise com.EtabsError(f"Unknown frame name(s): {', '.join(unknown[:_LIST_CAP])}")
        targets = list(dict.fromkeys(names))
    else:
        targets = list(info)
        if story:
            story = _resolve_story(model, story)
            targets = [n for n in targets if info[n]["story"] == story]
        if member_type != "all":
            wanted = _MEMBER_ORIENTATION[member_type]
            kept = []
            for n in targets:
                code = _frame_orientation(model.FrameObj, n)
                if code is None:
                    orientation_unknown.append(n)
                elif code == wanted:
                    kept.append(n)
            targets = kept
    if not targets:
        where = f" on story {story}" if story else ""
        raise com.EtabsError(f"No {member_type} frames{where} to check.")

    rows: list[dict] = []
    without_results: list[str] = []
    with _results(case_list, combo_list) as (results, prev_units):
        for name in targets:
            r = com.check(results.FrameForce(name, _OBJECT_ELM), f"Results.FrameForce({name})")
            if not r[0]:
                without_results.append(name)
                continue
            rows.append({"frame": name, **info[name], **_force_envelope(r)})
    if not rows:
        raise com.EtabsError("No results for the selected frames. Check get_case_status and run_analysis.")

    # Equal values after rounding (symmetric members) rank by frame name, not by solver noise.
    rows.sort(key=lambda row: (-abs(row[sort_by]["value"]), _natural_key(row["frame"])))
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank
    return {
        **units.units_metadata(prev_units, in_guard=True),
        "kind": "frame_force_max",
        "member_type": "names given" if names else member_type,
        "story": story or None,
        "sort_by": sort_by,
        "frames_checked": len(targets),
        "frames_without_results": len(without_results),
        "frames_without_results_sample": without_results[:_LIST_CAP],
        "orientation_unknown": len(orientation_unknown),
        "orientation_unknown_sample": orientation_unknown[:_LIST_CAP],
        **page(rows, limit, offset),
    }


@tool()
def get_results(
    kind: Literal["base_reactions", "story_drifts", "modal", "joint_reactions", "frame_forces", "frame_force_max"],
    cases: list[str] | None = None,
    combinations: list[str] | None = None,
    names: list[str] | None = None,
    modal_case: str = "Modal",
    limit: int = 200,
    offset: int = 0,
    member_type: Literal["beam", "column", "brace", "all"] = "beam",
    story: str = "",
    sort_by: Literal["p", "v2", "v3", "t", "m2", "m3"] = "m3",
) -> dict:
    """Read analysis results in kN, m.

    - `base_reactions`: total base reactions per case/combination.
    - `story_drifts`: maximum story drift ratios per story and direction (paged).
    - `modal`: periods, frequencies and modal mass participation ratios (`modal_case`, paged).
    - `joint_reactions`: support reactions for `names` (point names).
    - `frame_forces`: internal forces P, V2, V3, T, M2, M3 along `names` (frame names, paged).
    - `frame_force_max`: one row per frame with the largest |P|, |V2|, |V3|, |T|, |M2|, |M3|
      over all stations and the given cases/combinations (signed value, case, station),
      ranked by |`sort_by`| (default M3), largest first. Use this, not `frame_forces`, to
      find the most loaded members: e.g. limit=10 for the top 10. Without `names` it checks
      every frame of `member_type` (design orientation), optionally on one `story`; with
      `names` it checks exactly those frames and ignores `member_type`/`story`.
    """
    case_list = list(cases or ())
    combo_list = list(combinations or ())

    if kind == "frame_force_max":
        return _frame_force_max(case_list, combo_list, list(names or ()), member_type, story, sort_by, limit, offset)

    if kind == "modal":
        with _results([modal_case], []) as (results, prev_units):
            p = com.check(results.ModalPeriod(), "Results.ModalPeriod")
            m = com.check(results.ModalParticipatingMassRatios(), "Results.ModalParticipatingMassRatios")
        _require(p[0])
        rows = columns(mode=p[3], period_s=p[4], frequency_hz=p[5])
        mass = columns(
            ux=m[5],
            uy=m[6],
            uz=m[7],
            sum_ux=m[8],
            sum_uy=m[9],
            sum_uz=m[10],
            rx=m[11],
            ry=m[12],
            rz=m[13],
            sum_rx=m[14],
            sum_ry=m[15],
            sum_rz=m[16],
        )
        return {
            **units.units_metadata(prev_units, in_guard=True),
            "kind": "modal",
            "modal_case": modal_case,
            **page([{**r, **mr} for r, mr in zip(rows, mass)], limit, offset),
        }

    if kind == "base_reactions":
        with _results(case_list, combo_list) as (results, prev_units):
            r = com.check(results.BaseReact(), "Results.BaseReact")
        _require(r[0])
        items = columns(case=r[1], step_type=r[2], step=r[3], fx=r[4], fy=r[5], fz=r[6], mx=r[7], my=r[8], mz=r[9])
        return {**units.units_metadata(prev_units, in_guard=True), "kind": "base_reactions", "items": items}

    if kind == "story_drifts":
        with _results(case_list, combo_list) as (results, prev_units):
            r = com.check(results.StoryDrifts(), "Results.StoryDrifts")
        _require(r[0])
        rows = columns(
            story=r[1],
            case=r[2],
            step_type=r[3],
            step=r[4],
            direction=r[5],
            drift=r[6],
            point_label=r[7],
            x=r[8],
            y=r[9],
            z=r[10],
        )
        return {**units.units_metadata(prev_units, in_guard=True), "kind": "story_drifts", **page(rows, limit, offset)}

    target_names = list(names or ())
    if not target_names:
        raise com.EtabsError(f"Provide `names` ({'point' if kind == 'joint_reactions' else 'frame'} names) for {kind}.")

    if kind == "joint_reactions":
        rows: list[dict] = []
        with _results(case_list, combo_list) as (results, prev_units):
            for name in target_names:
                r = com.check(results.JointReact(name, _OBJECT_ELM), f"Results.JointReact({name})")
                _require(r[0])
                rows += columns(
                    point=r[1],
                    case=r[3],
                    step_type=r[4],
                    step=r[5],
                    f1=r[6],
                    f2=r[7],
                    f3=r[8],
                    m1=r[9],
                    m2=r[10],
                    m3=r[11],
                )
        return {**units.units_metadata(prev_units, in_guard=True), "kind": "joint_reactions", "items": rows}

    rows = []
    with _results(case_list, combo_list) as (results, prev_units):
        for name in target_names:
            r = com.check(results.FrameForce(name, _OBJECT_ELM), f"Results.FrameForce({name})")
            _require(r[0])
            rows += columns(
                frame=r[1],
                station=r[2],
                case=r[5],
                step_type=r[6],
                step=r[7],
                p=r[8],
                v2=r[9],
                v3=r[10],
                t=r[11],
                m2=r[12],
                m3=r[13],
            )
    return {**units.units_metadata(prev_units, in_guard=True), "kind": "frame_forces", **page(rows, limit, offset)}

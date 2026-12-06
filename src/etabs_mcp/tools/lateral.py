"""Lateral analysis, mass source, P-Delta, modal, and response spectrum tools."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .. import com
from ..app import tool
from ..etabs_client import units
from ..etabs_client.results import Outcome
from .model import LOAD_PATTERN_TYPES, _edit_table_rows, _editable


class MassSourceSpec(BaseModel):
    name: str = "MsSrc1"
    is_default: bool = True
    include_lateral: bool = True
    include_vertical: bool = False
    lump_at_stories: bool = True
    include_self_weight: bool = True
    include_additional_mass: bool = True
    load_patterns: dict[str, float] | None = Field(
        None,
        description="Optional load pattern multipliers (e.g. {'Dead': 1.0, 'SDL': 1.0, 'Live': 0.25})",
    )


class PDeltaSpec(BaseModel):
    method: Literal["none", "mass", "iterative_loads"] = "iterative_loads"
    load_factors: dict[str, float] | None = Field(
        None,
        description="Load pattern scale factors for iterative_loads (e.g. {'Dead': 1.2, 'SDL': 1.2, 'Live': 0.5})",
    )
    rel_tol: float = Field(0.001, gt=0.0, description="Relative convergence tolerance for iterative P-Delta")


class ModalEigenSpec(BaseModel):
    name: str = "Modal"
    max_modes: int = Field(12, ge=1)
    min_modes: int = Field(1, ge=1)
    eigen_shift_freq: float = 0.0
    eigen_cutoff: float = 0.0
    eigen_tol: float = Field(1e-9, gt=0.0)
    allow_auto_freq_shift: bool = True


class ResponseSpectrumFuncSpec(BaseModel):
    name: str
    periods_s: list[float] = Field(min_length=2, description="Periods T (seconds), ascending")
    values: list[float] = Field(min_length=2, description="Spectral acceleration values (g or dimensionless)")
    damping_ratio: float = Field(0.05, gt=0.0, lt=1.0)


class ResponseSpectrumCaseSpec(BaseModel):
    name: str
    modal_case: str = "Modal"
    function_name: str
    direction: Literal["U1", "U2", "U3"] = "U1"
    scale_factor: float = Field(9.80665, description="Scale factor (e.g. g*I/R in m/s2; default 9.80665)")
    eccentricity: float = Field(0.05, ge=0.0, le=0.5)
    angle_deg: float = 0.0
    csys: str = "Global"


class AutoSeismicASCE716Spec(BaseModel):
    pattern_name: str
    directions: list[Literal["X", "X+ecc", "X-ecc", "Y", "Y+ecc", "Y-ecc"]] = Field(
        default_factory=lambda: ["X"],
        description="Seismic directions to enable on the load pattern",
    )
    eccentricity: float = Field(0.05, ge=0.0, le=0.5)
    period_method: Literal["approximate", "program_calculated", "user_defined"] = "program_calculated"
    ct_type: Literal["steel_mf", "concrete_mf", "ebf", "other"] = Field(
        "concrete_mf",
        description="ASCE 7 approximate period Ct, x: steel_mf 0.028/0.8, concrete_mf 0.016/0.9, "
        "ebf (eccentrically braced) 0.03/0.75, other 0.02/0.75",
    )
    top_story: str | None = Field(None, description="Highest story of the seismic load (default: top story)")
    bottom_story: str = Field("Base", description="Lowest story of the seismic load (default: Base)")
    user_t_s: float = Field(0.5, gt=0.0)
    r_factor: float = Field(3.0, gt=0.0)
    omega0: float = Field(3.0, gt=0.0)
    cd: float = Field(2.5, gt=0.0)
    importance: float = Field(1.0, gt=0.0)
    ss: float = Field(0.5, ge=0.0)
    s1: float = Field(0.2, ge=0.0)
    tl: float = Field(8.0, gt=0.0)
    site_class: Literal["A", "B", "C", "D", "E", "F"] = "D"
    fa: float = Field(1.4, gt=0.0)
    fv: float = Field(2.0, gt=0.0)


_PDELTA_LABELS = {
    "none": "None",
    "mass": "Non-iterative Based on Mass",
    "iterative_loads": "Iterative Based on Loads",
}
_SITE_CLASSES = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6}
_PERIOD_FLAGS = {"approximate": 1, "program_calculated": 2, "user_defined": 3}
# SetASCE716_1 nDir order per CSI API ETABS v1.chm (ETABS 22): X, Y, X+ecc, Y+ecc, X-ecc, Y-ecc.
# v0.2.0 used X, X+ecc, X-ecc, Y, Y+ecc, Y-ecc and switched on the wrong directions.
_DIR_INDEX = {"X": 0, "Y": 1, "X+ecc": 2, "Y+ecc": 3, "X-ecc": 4, "Y-ecc": 5}
_CT_TYPES = {"steel_mf": 0, "concrete_mf": 1, "ebf": 2, "other": 3}
_Z_TOL = 1e-4  # m


def _story_levels(model) -> list[tuple[str, float]]:
    """[(name, elevation_m)] from Base up (call inside units_guard)."""
    base, _n, names, elevations, *_rest = com.check(model.Story.GetStories_2(), "Story.GetStories_2")
    levels = [("Base", float(base))]
    levels += sorted(((str(n), float(z)) for n, z in zip(names or (), elevations or ())), key=lambda item: item[1])
    return levels


def _story_z(levels: list[tuple[str, float]], story: str) -> tuple[str, float]:
    for name, z in levels:
        if name.casefold() == story.strip().casefold():
            return name, z
    raise com.EtabsError(f"Unknown story {story!r}. Stories: {', '.join(name for name, _ in levels)}")


def _plan_auto_seismic(levels: list[tuple[str, float]], specs: list[AutoSeismicASCE716Spec]) -> list[dict]:
    """Resolve stories and directions for every pattern before anything is written."""
    if len(levels) < 2:
        raise com.EtabsError("The model has no stories above Base: auto seismic needs a top story.")
    plans = []
    for s in specs:
        if not s.directions:
            raise com.EtabsError(f"Auto seismic '{s.pattern_name}': give at least one direction.")
        top_name, top_z = _story_z(levels, s.top_story) if s.top_story else levels[-1]
        bottom_name, bottom_z = _story_z(levels, s.bottom_story)
        if top_z <= bottom_z + _Z_TOL:
            raise com.EtabsError(
                f"Auto seismic '{s.pattern_name}': top story {top_name} (z={top_z:g} m) must be above "
                f"bottom story {bottom_name} (z={bottom_z:g} m)."
            )
        ndir = [False] * 6
        for d in s.directions:
            ndir[_DIR_INDEX[d]] = True
        plans.append(
            {
                "spec": s,
                "ndir": ndir,
                "top_story": top_name,
                "top_z": top_z,
                "bottom_story": bottom_name,
                "bottom_z": bottom_z,
            }
        )
    return plans


def _apply_auto_seismic(model, plan: dict) -> dict:
    s: AutoSeismicASCE716Spec = plan["spec"]
    ct = _CT_TYPES[s.ct_type]
    auto = model.LoadPatterns.AutoSeismic
    com.check(
        auto.SetASCE716_1(
            s.pattern_name,
            list(plan["ndir"]),
            float(s.eccentricity),
            _PERIOD_FLAGS[s.period_method],
            ct,
            float(s.user_t_s),
            False,  # UserZ: not used in ETABS (CHM); TopZ/BottomZ are the load range
            float(plan["top_z"]),
            float(plan["bottom_z"]),
            float(s.r_factor),
            float(s.omega0),
            float(s.cd),
            float(s.importance),
            float(s.ss),
            float(s.s1),
            float(s.tl),
            _SITE_CLASSES[s.site_class],
            float(s.fa),
            float(s.fv),
        ),
        f"AutoSeismic.SetASCE716_1({s.pattern_name})",
    )
    back = com.check(
        auto.GetASCE716_1(
            s.pattern_name, [False] * 6, 0.0, 0, 0, 0.0, False, 0.0, 0.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0,
        ),
        f"AutoSeismic.GetASCE716_1({s.pattern_name})",
    )
    got_dir = [bool(v) for v in list(back[0] or ())[:6]]
    got_ct, got_top, got_bottom = int(back[3]), float(back[6]), float(back[7])
    wrong = []
    if got_dir != plan["ndir"]:
        wrong.append(f"nDir {got_dir} != {plan['ndir']}")
    if got_ct != ct:
        wrong.append(f"CtType {got_ct} != {ct}")
    if abs(got_top - plan["top_z"]) > _Z_TOL:
        wrong.append(f"TopZ {got_top:g} != {plan['top_z']:g}")
    if abs(got_bottom - plan["bottom_z"]) > _Z_TOL:
        wrong.append(f"BottomZ {got_bottom:g} != {plan['bottom_z']:g}")
    if wrong:
        raise com.EtabsError(
            f"Auto seismic '{s.pattern_name}' was written but ETABS reads back other values: {'; '.join(wrong)}."
        )
    return {
        "pattern": s.pattern_name,
        "directions": list(s.directions),
        "ct_type": s.ct_type,
        "top_story": plan["top_story"],
        "top_z_m": plan["top_z"],
        "bottom_story": plan["bottom_story"],
        "bottom_z_m": plan["bottom_z"],
    }


def _build_mass_source_rows(existing: list[dict[str, str]], spec: MassSourceSpec) -> list[dict[str, str]]:
    kept = [r for r in existing if r.get("Name") != spec.name]
    if spec.is_default:
        for r in kept:
            if r.get("IsDefault") == "Yes":
                r["IsDefault"] = "No"

    has_loads = bool(spec.load_patterns)
    items = list(spec.load_patterns.items()) if has_loads else [("", None)]
    for idx, (pat, mult) in enumerate(items):
        row = {
            "Name": spec.name,
            "IsDefault": ("Yes" if spec.is_default else "No") if idx == 0 else "",
            "IncLateral": ("Yes" if spec.include_lateral else "No") if idx == 0 else "",
            "IncVertical": ("Yes" if spec.include_vertical else "No") if idx == 0 else "",
            "LumpMass": ("Yes" if spec.lump_at_stories else "No") if idx == 0 else "",
            "SourceSelf": ("Yes" if spec.include_self_weight else "No") if idx == 0 else "",
            "SourceAdded": ("Yes" if spec.include_additional_mass else "No") if idx == 0 else "",
            "SourceLoads": ("Yes" if has_loads else "No") if idx == 0 else "",
            "MoveMass": "No" if idx == 0 else "",
            "RatioX": "",
            "RatioY": "",
            "LoadPattern": pat,
            "Multiplier": f"{mult:g}" if mult is not None else "",
            "GUID": "",
        }
        kept.append(row)
    return kept


def _build_pdelta_rows(spec: PDeltaSpec) -> list[dict[str, str]]:
    label = _PDELTA_LABELS[spec.method]
    if spec.method != "iterative_loads":
        return [{"LoadPattern": "", "ScaleFactor": "", "RelConTol": "", "AutoMethod": label}]
    if not spec.load_factors:
        raise com.EtabsError("`p_delta.load_factors` is required when method='iterative_loads'.")
    rows: list[dict[str, str]] = []
    for idx, (pat, sf) in enumerate(spec.load_factors.items()):
        rows.append(
            {
                "LoadPattern": pat,
                "ScaleFactor": f"{sf:g}",
                "RelConTol": f"{spec.rel_tol:g}" if idx == 0 else "",
                "AutoMethod": label if idx == 0 else "",
            }
        )
    return rows


def _build_rs_func_rows(existing: list[dict[str, str]], specs: list[ResponseSpectrumFuncSpec]) -> list[dict[str, str]]:
    replace_names = {s.name for s in specs}
    kept = [r for r in existing if r.get("Name") not in replace_names]
    for s in specs:
        if len(s.periods_s) != len(s.values):
            raise com.EtabsError(f"RS function '{s.name}': periods_s and values must have equal length.")
        for idx, (t, val) in enumerate(zip(s.periods_s, s.values)):
            kept.append(
                {
                    "Name": s.name,
                    "Period": f"{t:g}",
                    "Value": f"{val:g}",
                    "DampRatio": f"{s.damping_ratio:g}" if idx == 0 else "",
                    "GUID": "",
                }
            )
    return kept


@tool(modifies_model=True, destructive=True, idempotent=True)
def configure_lateral_and_mass(
    mass_source: MassSourceSpec | None = None,
    p_delta: PDeltaSpec | None = None,
    modal: ModalEigenSpec | None = None,
    rs_functions: list[ResponseSpectrumFuncSpec] | None = None,
    rs_cases: list[ResponseSpectrumCaseSpec] | None = None,
    auto_seismic: list[AutoSeismicASCE716Spec] | None = None,
    run_case_flags: dict[str, bool] | None = None,
) -> dict:
    """Configure seismic/wind lateral analysis settings: Mass Source, P-Delta, Modal Eigen,
    User-Defined Response Spectrum functions & cases (e.g. DPT 1301/1302), ASCE 7-16
    auto-seismic patterns, and load-case run flags.

    Auto seismic: `top_story` (default: top story) and `bottom_story` (default: Base) set
    the load range; each pattern is read back from ETABS and checked. Patterns made with
    etabs-mcp v0.2.0 had wrong directions and no load range (base shear 0): set them again.

    Sections are applied in the order above. All auto seismic stories are checked before
    anything is written. If a later section fails after earlier ones were written, the
    result has `outcome="PARTIAL"`, `done` (sections written), `failed_section` and `error`
    (ETABS has no rollback).
    """
    if not any([mass_source, p_delta, modal, rs_functions, rs_cases, auto_seismic, run_case_flags]):
        raise com.EtabsError("Provide at least one lateral/mass configuration section.")

    out: dict = {}
    done: list[str] = []
    model = _editable()
    with units.units_guard(model) as prev_units:
        db = model.DatabaseTables
        seismic_plans = _plan_auto_seismic(_story_levels(model), auto_seismic) if auto_seismic else []

        def do_mass_source():
            out["mass_source"] = _edit_table_rows(
                db,
                "Mass Source Definition",
                lambda existing, _f: _build_mass_source_rows(existing, mass_source),
            )

        def do_p_delta():
            out["p_delta"] = _edit_table_rows(
                db,
                "P-Delta Option Definition",
                lambda _existing, _f: _build_pdelta_rows(p_delta),
            )

        def do_modal():
            me = model.LoadCases.ModalEigen
            com.check(me.SetCase(modal.name), f"ModalEigen.SetCase({modal.name})")
            com.check(
                me.SetNumberModes(modal.name, int(modal.max_modes), int(modal.min_modes)),
                f"ModalEigen.SetNumberModes({modal.name})",
            )
            com.check(
                me.SetParameters(
                    modal.name,
                    float(modal.eigen_shift_freq),
                    float(modal.eigen_cutoff),
                    float(modal.eigen_tol),
                    1 if modal.allow_auto_freq_shift else 0,
                ),
                f"ModalEigen.SetParameters({modal.name})",
            )
            out["modal"] = {"name": modal.name, "max_modes": modal.max_modes, "min_modes": modal.min_modes}

        def do_rs_functions():
            out["rs_functions"] = _edit_table_rows(
                db,
                "Functions - Response Spectrum - User Defined",
                lambda existing, _f: _build_rs_func_rows(existing, rs_functions),
            )

        def do_rs_cases():
            rs = model.LoadCases.ResponseSpectrum
            out["rs_cases"] = done_cases = []
            for c in rs_cases:
                com.check(rs.SetCase(c.name), f"ResponseSpectrum.SetCase({c.name})")
                com.check(rs.SetModalCase(c.name, c.modal_case), f"ResponseSpectrum.SetModalCase({c.name})")
                com.check(rs.SetEccentricity(c.name, float(c.eccentricity)), f"ResponseSpectrum.SetEccentricity({c.name})")
                com.check(
                    rs.SetLoads(
                        c.name,
                        1,
                        [c.direction],
                        [c.function_name],
                        [float(c.scale_factor)],
                        [c.csys],
                        [float(c.angle_deg)],
                    ),
                    f"ResponseSpectrum.SetLoads({c.name})",
                )
                done_cases.append(c.name)

        def do_auto_seismic():
            _, existing_pats = com.check(model.LoadPatterns.GetNameList(), "LoadPatterns.GetNameList")
            known_pats = set(existing_pats or ())
            out["auto_seismic"] = done_seis = []
            for plan in seismic_plans:
                name = plan["spec"].pattern_name
                if name not in known_pats:
                    com.check(
                        model.LoadPatterns.Add(name, LOAD_PATTERN_TYPES["seismic"], 0.0, True),
                        f"LoadPatterns.Add({name})",
                    )
                    known_pats.add(name)
                done_seis.append(_apply_auto_seismic(model, plan))

        def do_run_case_flags():
            out["run_case_flags"] = updated_flags = {}
            for cname, flag in run_case_flags.items():
                com.check(model.Analyze.SetRunCaseFlag(cname, bool(flag), False), f"Analyze.SetRunCaseFlag({cname})")
                updated_flags[cname] = bool(flag)

        sections = [
            ("mass_source", mass_source, do_mass_source),
            ("p_delta", p_delta, do_p_delta),
            ("modal", modal, do_modal),
            ("rs_functions", rs_functions, do_rs_functions),
            ("rs_cases", rs_cases, do_rs_cases),
            ("auto_seismic", auto_seismic, do_auto_seismic),
            ("run_case_flags", run_case_flags, do_run_case_flags),
        ]
        for section, given, apply in sections:
            if not given:
                continue
            try:
                apply()
            except Exception as exc:
                partial_items = bool(out.get(section))  # e.g. some auto seismic patterns already written
                if not done and not partial_items:
                    raise
                return {
                    **units.units_metadata(prev_units, in_guard=True),
                    **out,
                    "outcome": Outcome.PARTIAL.value,
                    "done": done,
                    "failed_section": section,
                    "error": str(exc),
                }
            done.append(section)

    return {**units.units_metadata(prev_units, in_guard=True), **out, "outcome": Outcome.SUCCESS.value, "done": done}

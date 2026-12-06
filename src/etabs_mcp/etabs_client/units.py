"""Present-unit guard (plan v3, sections 2.2-2.3). Work item 1A, owner: Claude.

Uses GetPresentUnits_2 / SetPresentUnits_2 (force, length, temperature) so that
custom or mixed screen units (GetPresentUnits() == 0) are read and restored.
Enum values below are copied from comtypes.gen.ETABSv1 of ETABS 22.7.0 and
pinned by tests/test_etabs_client_contract.py.

Fallback: an object without GetPresentUnits_2 (the mocks of the older tests)
is read and restored through the GetPresentUnits()/SetPresentUnits() preset.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from .api import check, get_present_units_preset
from .errors import InvalidApiValueError, RestoreError
from .results import UnitsSnapshot

FORCE_UNITS: dict[int, str] = {1: "lb", 2: "kip", 3: "N", 4: "kN", 5: "kgf", 6: "tonf"}
LENGTH_UNITS: dict[int, str] = {1: "inch", 2: "ft", 3: "micron", 4: "mm", 5: "cm", 6: "m"}
TEMPERATURE_UNITS: dict[int, str] = {1: "F", 2: "C"}
PRESET_UNITS: dict[int, str] = {
    1: "lb_in_F", 2: "lb_ft_F", 3: "kip_in_F", 4: "kip_ft_F",
    5: "kN_mm_C", 6: "kN_m_C", 7: "kgf_mm_C", 8: "kgf_m_C",
    9: "N_mm_C", 10: "N_m_C", 11: "Ton_mm_C", 12: "Ton_m_C",
    13: "kN_cm_C", 14: "kgf_cm_C", 15: "N_cm_C", 16: "Ton_cm_C",
}  # fmt: skip

# The units every tool works in (and reports in result_units).
WORK_FORCE, WORK_LENGTH, WORK_TEMPERATURE = 4, 6, 2  # kN, m, C
RESULT_UNITS_KN_M_C: dict[str, str] = {"force": "kN", "length": "m", "temperature": "C"}

_WORK_PRESET = 6  # eUnits.kN_m_C, used only by the fallback path
# preset name parts -> axis codes ("Ton" in eUnits is the metric tonne-force, eForce.tonf)
_PRESET_FORCE = {"lb": 1, "kip": 2, "N": 3, "kN": 4, "kgf": 5, "Ton": 6}
_PRESET_LENGTH = {"in": 1, "ft": 2, "mm": 4, "cm": 5, "m": 6}
_PRESET_TEMPERATURE = {"F": 1, "C": 2}


def _has_units_2(model: Any) -> bool:
    return hasattr(model, "GetPresentUnits_2") and hasattr(model, "SetPresentUnits_2")


def _axis(value: Any, table: dict[int, str], method: str, enum: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in table:
        allowed = ", ".join(f"{k}={v}" for k, v in table.items())
        raise InvalidApiValueError(method, value, f"an {enum} value ({allowed})")
    return int(value)


def _snapshot(force: int, length: int, temperature: int, preset: int | None) -> UnitsSnapshot:
    preset = preset or None  # 0 = custom/mixed: not a preset
    return UnitsSnapshot(
        force=force,
        length=length,
        temperature=temperature,
        preset=preset,
        names={
            "force": FORCE_UNITS[force],
            "length": LENGTH_UNITS[length],
            "temperature": TEMPERATURE_UNITS[temperature],
            "preset": PRESET_UNITS.get(preset) if preset else None,
        },
    )


def _from_preset(preset: int) -> UnitsSnapshot:
    name = PRESET_UNITS.get(preset)
    if name is None:
        raise InvalidApiValueError(
            "GetPresentUnits", preset, "a preset 1..16 (custom units need GetPresentUnits_2, missing here)"
        )
    force, length, temperature = name.split("_")
    return _snapshot(_PRESET_FORCE[force], _PRESET_LENGTH[length], _PRESET_TEMPERATURE[temperature], preset)


def read_present_units(model: Any) -> UnitsSnapshot:
    """Read GetPresentUnits_2 (checked ret, each axis in its enum) + GetPresentUnits() preset."""
    if not _has_units_2(model):
        return _from_preset(get_present_units_preset(model))
    out = check(model.GetPresentUnits_2(), "GetPresentUnits_2")
    if len(out) != 3:
        raise InvalidApiValueError("GetPresentUnits_2", out, "[force, length, temperature, ret]")
    force = _axis(out[0], FORCE_UNITS, "GetPresentUnits_2", "eForce")
    length = _axis(out[1], LENGTH_UNITS, "GetPresentUnits_2", "eLength")
    temperature = _axis(out[2], TEMPERATURE_UNITS, "GetPresentUnits_2", "eTemperature")
    preset = get_present_units_preset(model) if hasattr(model, "GetPresentUnits") else None
    return _snapshot(force, length, temperature, preset)


def _set_units(model: Any, force: int, length: int, temperature: int, preset: int | None) -> None:
    if _has_units_2(model):
        check(model.SetPresentUnits_2(force, length, temperature), "SetPresentUnits_2")
    else:
        check(model.SetPresentUnits(preset), "SetPresentUnits")


def _describe(snap: UnitsSnapshot) -> str:
    n = snap.names
    return f"{n.get('force')}-{n.get('length')}-{n.get('temperature')}"


def _add_note(exc: BaseException, note: str) -> None:
    if hasattr(exc, "add_note"):
        exc.add_note(note)
    else:  # Python 3.10
        exc.__notes__ = [*getattr(exc, "__notes__", []), note]


@contextmanager
def units_guard(model: Any) -> Iterator[UnitsSnapshot]:
    """Switch to kN-m-C with SetPresentUnits_2(4, 6, 2); restore the previous three axes on exit.

    Yields the snapshot taken before switching. Restore failure while another
    exception is in flight -> add a note to that exception; restore failure after
    success -> RestoreError(change_applied=True).
    """
    previous = read_present_units(model)

    def restore() -> None:
        _set_units(model, previous.force, previous.length, previous.temperature, previous.preset)

    try:
        _set_units(model, WORK_FORCE, WORK_LENGTH, WORK_TEMPERATURE, _WORK_PRESET)
    except Exception as exc:  # a failed switch may still have changed an axis
        try:
            restore()
        except Exception as restore_exc:
            _add_note(exc, f"Also: could not restore the ETABS screen units to {_describe(previous)} ({restore_exc}).")
        raise

    try:
        yield previous
    except BaseException as exc:
        try:
            restore()
        except Exception as restore_exc:
            _add_note(
                exc,
                f"Also: could not restore the ETABS screen units to {_describe(previous)} ({restore_exc}). "
                "Set them back in ETABS by hand.",
            )
        raise
    try:
        restore()
    except Exception as restore_exc:
        raise RestoreError(
            f"present units ({_describe(previous)})", str(restore_exc), change_applied=True
        ) from restore_exc


def screen_units_metadata(model: Any) -> dict:
    """units_metadata(read_present_units(model), in_guard=False), but never raises.

    For tools that do not switch units, often called after a model change: a failed
    read must not turn a change that already happened into an error (the caller
    could repeat it). On failure: both fields None plus `units_read_error`.
    """
    try:
        return units_metadata(read_present_units(model), in_guard=False)
    except Exception as exc:
        return {"result_units": None, "model_present_units": None, "units_read_error": str(exc)}


def units_metadata(model_units: UnitsSnapshot | None, *, in_guard: bool) -> dict:
    """Return {"result_units": ..., "model_present_units": ...} for a tool response.

    result_units is RESULT_UNITS_KN_M_C only when the numbers were read inside
    units_guard(); offline tools pass model_units=None and get both fields None.
    """
    if model_units is None:
        return {"result_units": None, "model_present_units": None}
    names = model_units.names
    return {
        "result_units": dict(RESULT_UNITS_KN_M_C) if in_guard else None,
        "model_present_units": {
            "force": names.get("force"),
            "length": names.get("length"),
            "temperature": names.get("temperature"),
            "preset": names.get("preset"),
            "enums": {
                "force": model_units.force,
                "length": model_units.length,
                "temperature": model_units.temperature,
                "preset": model_units.preset or 0,
            },
        },
    }

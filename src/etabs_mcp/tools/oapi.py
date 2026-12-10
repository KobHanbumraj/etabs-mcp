"""Find and read any ETABS OAPI method (work item 1H).

search_oapi / describe_oapi read the installed type library and, when it can be read,
the ETABS API help file of this computer (oapi_docs): no ETABS needed.
call_oapi runs one read-only method (Get*/Count*) on the pinned model, in kN-m-C.
There is no generic write: edits go through the real tools (pin, lock, backup, plan).
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from mcp.types import ToolAnnotations

from .. import com
from ..app import mcp, tool
from ..etabs_client import api, oapi_docs, oapi_index, units
from . import analysis

_MAX_ITEMS_CAP = 5000


def _load() -> tuple[dict, dict | None, str | None]:
    index = oapi_index.load_index()
    try:
        typelib = oapi_index.find_typelib()
    except com.EtabsError:
        typelib = None
    docs, problem = oapi_docs.try_load_docs(typelib)
    return index, docs, problem


def _with_docs_note(result: dict, problem: str | None) -> dict:
    if problem:
        result["docs_note"] = f"Descriptions unavailable: {problem}"
    return result


async def search_oapi(query: str, limit: int = 20, read_only: bool = False) -> dict:
    """Search the ETABS OAPI (all 1,200+ methods of the installed ETABS) by words in the
    name or description, e.g. "FrameObj Section", "JointDispl", "story drift", "eItemType".

    Works without ETABS open. Each hit has its full signature, a one-line summary from the
    ETABS API help, and whether call_oapi may run it (read_only). Pass read_only=true to
    list only those. Use describe_oapi for parameter details and enum values. For tasks a
    dedicated tool covers, use that tool. The first call reads the help file (some seconds).
    """
    index, docs, problem = await asyncio.to_thread(_load)
    return _with_docs_note(oapi_index.search(index, query, limit, read_only, docs), problem)


async def describe_oapi(name: str) -> dict:
    """Signature of one OAPI method ("FrameObj.GetSection", "Results.FrameForce") or the
    values of an enum ("eItemType"): parameter order, in/ref/out direction, types,
    defaults, enum values, and how comtypes returns the ref/out values, plus the summary,
    parameter descriptions, return value and remarks from the ETABS API help file of this
    computer ('CSI API ETABS v1.chm').

    Works without ETABS open.
    """
    index, docs, problem = await asyncio.to_thread(_load)
    return _with_docs_note(oapi_index.describe(index, name, docs), problem)


mcp.add_tool(search_oapi, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True))
mcp.add_tool(describe_oapi, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True))


# ---------------------------------------------------------------------------
# call_oapi
# ---------------------------------------------------------------------------


def _enum_value(value: Any, enum_name: str, enums: dict[str, dict[str, int]], param: str) -> int:
    members = enums[enum_name]
    if isinstance(value, bool):
        raise com.EtabsError(f"{param}: give an {enum_name} value, not a boolean.")
    if isinstance(value, int):
        if value not in members.values():
            raise com.EtabsError(f"{param}: {value} is not a value of {enum_name} ({members}).")
        return value
    if isinstance(value, str):
        text = value.strip()
        for key, number in members.items():
            if text.casefold() in (key.casefold(), key.split("_", 1)[-1].casefold()):
                return number
    raise com.EtabsError(f"{param}: '{value}' is not a member of {enum_name} ({members}).")


_PY_CHECK = {
    "str": (lambda v: isinstance(v, str), "text"),
    "int": (lambda v: isinstance(v, int) and not isinstance(v, bool), "a whole number"),
    "float": (lambda v: isinstance(v, (int, float)) and not isinstance(v, bool), "a number"),
    "bool": (lambda v: isinstance(v, bool) or v in (0, 1), "true/false"),
}


def _convert(p: dict, value: Any, enums: dict[str, dict[str, int]]) -> Any:
    """Check one value against the typelib type; enum names -> numbers; int -> float."""
    is_array = p["type"].endswith("[]")
    base = p["type"][:-2] if is_array else p["type"]
    elem_py = p["py_type"][5:-1] if p["py_type"].startswith("list[") else p["py_type"]

    def one(v: Any) -> Any:
        if base in enums:
            return _enum_value(v, base, enums, p["name"])
        check = _PY_CHECK.get(elem_py)
        if check is not None and not check[0](v):
            raise com.EtabsError(f"{p['name']} must be {check[1]} ({p['type']}), got {type(v).__name__} {v!r}.")
        if elem_py == "float":
            return float(v)
        if elem_py == "bool":
            return bool(v)
        return v

    if is_array:
        if not isinstance(value, (list, tuple)):
            raise com.EtabsError(f"{p['name']} must be a list ({p['type']}), got {type(value).__name__}.")
        return [one(v) for v in value]
    if isinstance(value, (list, tuple, dict)):
        raise com.EtabsError(f"{p['name']} must be a single value ({p['type']}), got {type(value).__name__}.")
    return one(value)


def build_kwargs(entry: dict, args: dict[str, Any] | list[Any] | None, enums: dict[str, dict[str, int]]) -> dict[str, Any]:
    """Map the caller's values to the method's parameters by name (or in order).

    [in] parameters are inputs. ref ([in, out]) parameters may also be given (e.g. the
    FieldKeyList of DatabaseTables.GetTableForDisplayArray); when left out comtypes makes
    an empty one. Either way their values come back in `outputs`. A list fills [in] and
    ref parameters in declared order, as comtypes does. Pure [out] values are never passed.
    """
    accepted = [p for p in entry["params"] if p["direction"] in ("in", "inout")]
    by_name = {p["name"].casefold(): p for p in accepted}
    ins = [p["name"] for p in accepted if p["direction"] == "in"]
    refs = [p["name"] for p in accepted if p["direction"] == "inout"]
    listing = f"Inputs: {', '.join(ins) or 'none'}" + (f"; optional ref values: {', '.join(refs)}" if refs else "")
    if args is None:
        given: dict[str, Any] = {}
    elif isinstance(args, list):
        if len(args) > len(accepted):
            raise com.EtabsError(f"{entry['name']} takes at most {len(accepted)} value(s), got {len(args)}. {listing}.")
        given = {p["name"]: v for p, v in zip(accepted, args)}
    elif isinstance(args, dict):
        given = {}
        for key, value in args.items():
            param = by_name.get(str(key).casefold())
            if param is None:
                is_out = any(p["name"].casefold() == str(key).casefold() for p in entry["params"])
                why = " (it is an [out] value that ETABS returns; leave it out)" if is_out else ""
                raise com.EtabsError(f"{entry['name']} has no input '{key}'{why}. {listing}.")
            given[param["name"]] = value
    else:
        raise com.EtabsError("args must be an object {name: value} or a list in parameter order.")

    missing = [
        p["name"] for p in accepted
        if p["direction"] == "in" and p["name"] not in given and not p["optional"] and "default" not in p
    ]
    if missing:
        raise com.EtabsError(f"{entry['name']} needs: {', '.join(missing)} (see describe_oapi).")

    return {p["name"]: _convert(p, given[p["name"]], enums) for p in accepted if p["name"] in given}


def _plain(value: Any, max_items: int) -> tuple[Any, int | None]:
    """JSON-friendly value; arrays cut to max_items (returns the full length when cut)."""
    if isinstance(value, (list, tuple)):
        items = [_plain(v, max_items)[0] for v in value[:max_items]]
        return items, (len(value) if len(value) > max_items else None)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value), None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value, None
    return str(value), None


def shape_result(entry: dict, raw: Any, max_items: int) -> dict:
    """Name comtypes' return value: [ref/out..., ret] (ret checked) or a bare value."""
    outs = [p["name"] for p in entry["params"] if p["direction"] in ("out", "inout")]
    if not outs:
        value, total = _plain(raw, max_items)
        result: dict[str, Any] = {"value": value}
        if total is not None:
            result["truncated"] = {"value": total}
        return result
    values = api.check(raw, entry["name"])
    if len(values) != len(outs):
        raise com.EtabsError(f"{entry['name']} returned {len(values)} values, expected {len(outs)} ({', '.join(outs)}).")
    outputs: dict[str, Any] = {}
    truncated: dict[str, int] = {}
    for name, value in zip(outs, values):
        outputs[name], total = _plain(value, max_items)
        if total is not None:
            truncated[name] = total
    result = {"return_code": 0, "outputs": outputs}
    if truncated:
        result["truncated"] = truncated
    return result


def _resolve_object(model: Any, path: str) -> Any:
    obj = model
    for part in filter(None, path.split(".")):
        obj = getattr(obj, part)
    return obj


@tool()
def call_oapi(
    method: str,
    args: dict[str, Any] | list[Any] | None = None,
    load_cases: list[str] | None = None,
    load_combinations: list[str] | None = None,
    max_items: int = 200,
) -> dict:
    """Run one READ-ONLY ETABS OAPI method (Results.*, Get*, Count*) that no other tool covers.

    method: full name from search_oapi, e.g. "FrameObj.GetSection", "Results.JointDispl".
    args: input values by name {"Name": "B12"} or as a list in order. Enum values may be
    numbers or member names ("Objects"). ref values (e.g. FieldKeyList) may be given or left
    out; ref/out values come back in `outputs`. Design* methods are not enabled yet.
    Results.* methods: give load_cases and/or load_combinations; the engineer's output
    selection is restored afterwards. Numbers are kN, m, C. Arrays are cut at max_items
    (`truncated` gives the full length). Methods that change the model are refused.
    """
    index = oapi_index.load_index()
    entry = oapi_index.resolve(index, method)
    blocked = oapi_index.blocked_reason(entry)
    if blocked:
        raise com.EtabsError(f"{entry['name']} is blocked: {blocked}.")
    if not entry.get("read_only"):
        raise com.EtabsError(
            f"{entry['name']} is not a read-only method; call_oapi only runs Results.* and Get*/Count* methods. "
            "Use the matching tool, or get_tool_request_guide to ask for one."
        )
    kwargs = build_kwargs(entry, args, index["enums"])
    max_items = max(1, min(int(max_items), _MAX_ITEMS_CAP))
    is_results = entry["path"] == "Results"

    if is_results:
        with analysis._results(list(load_cases or ()), list(load_combinations or ())) as (_res, prev_units):
            fn = getattr(_resolve_object(com.sap_model(), entry["path"]), entry["method"])
            raw = fn(**kwargs)
            shaped = shape_result(entry, raw, max_items)
    elif entry["name"] in oapi_index.SCREEN_UNITS_METHODS:
        if load_cases or load_combinations:
            raise com.EtabsError("load_cases / load_combinations apply to Results.* methods only.")
        # Reads the units on screen: switching to kN-m-C first would report kN-m-C.
        model = com.sap_model()
        raw = getattr(model, entry["method"])(**kwargs)
        shaped = shape_result(entry, raw, max_items)
        return {
            **units.screen_units_metadata(model),
            "method": entry["name"],
            "signature": oapi_index.signature(entry),
            **shaped,
        }
    else:
        if load_cases or load_combinations:
            raise com.EtabsError("load_cases / load_combinations apply to Results.* methods only.")
        model = com.sap_model()
        with units.units_guard(model) as prev_units:
            fn = getattr(_resolve_object(model, entry["path"]), entry["method"])
            raw = fn(**kwargs)
            shaped = shape_result(entry, raw, max_items)
    return {
        **units.units_metadata(prev_units, in_guard=True),
        "method": entry["name"],
        "signature": oapi_index.signature(entry),
        **shaped,
    }

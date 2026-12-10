# Portions adapted from build_api_index_typelib.py, https://github.com/david-mamani/etabs-mcp
# MIT License
#
# Copyright (c) 2026 Shekh-Muhsen (original work: https://github.com/Shekh-Muhsen/ETABS-MCP)
# Copyright (c) 2026 David Mamani (modifications)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Index of the ETABS OAPI read from the installed type library (work item 1H).

Works without ETABS running and without attaching to it: the signatures come from
ETABSv1.tlb (registered by ETABS, or found in the install folder). The type library is
authoritative for method names, parameter order, in/out direction, defaults, enum names
and enum values, which is what comtypes uses when it calls ETABS.

The typelib reading below (`_describe_type`, `_extract_methods`, `_extract_enums`,
the interface-path resolution) is adapted from `build_api_index_typelib.py` of
https://github.com/david-mamani/etabs-mcp (MIT; Copyright (c) 2026 Shekh-Muhsen,
Copyright (c) 2026 David Mamani). See THIRD_PARTY_NOTICES.md.

The index is built once per type library file and cached as JSON in
state_dir()/oapi/ (keyed by the file's SHA-256). Nothing from CSI's CHM is stored.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from .errors import EtabsError
from .oplog import state_dir

ETABS_TYPELIB_GUID = "{542F7A9D-3A7D-4061-97B3-3A1276FF83BD}"  # ETABSv1 1.0
TLB_ENV = "ETABS_MCP_TLB_PATH"
CACHE_FORMAT = 1
_INSTALL_GLOBS = (
    r"C:\Program Files\Computers and Structures\ETABS 2*\NativeAPI\x64\ETABSv1.tlb",
    r"C:\Program Files\Computers and Structures\ETABS 2*\ETABSv1.tlb",
)

# VARTYPE -> Python type name (from the MIT builder)
_VT_TO_PY = {
    0: "None", 1: "None", 2: "int", 3: "int", 4: "float", 5: "float", 8: "str", 11: "bool",
    16: "int", 17: "int", 18: "int", 19: "int", 20: "int", 21: "int", 22: "int", 23: "int",
    24: "None", 25: "int",
}
_COM_INTERNALS = {"QueryInterface", "AddRef", "Release", "GetTypeInfoCount", "GetTypeInfo", "GetIDsOfNames", "Invoke"}

# Get* methods that still write or launch something: never callable through call_oapi.
_NOT_READ = re.compile(r"(CSVFile|CSVString|ToFile|ForEditing)", re.IGNORECASE)
# Read-only interfaces whose methods are not named Get*/Count* (analysis results).
_READ_PATHS = {"Results"}
# Known to hang or crash ETABS 22.7.0 through comtypes (live, 2026-12-06): see tools/design.py.
_UNSAFE = {
    "DesignShearWall.GetPierSummaryResults": "crashed the MCP server (access violation); use get_design_summary(kind='pier')",
    "DesignShearWall.GetSpandrelSummaryResults": "hung ETABS; use get_design_summary(kind='spandrel')",
}
# Design* interfaces stay closed until each method is tested live with and without design
# results (shear wall summaries hung/crashed without them). Open them one by one here.
_DESIGN_ALLOWED: set[str] = set()
# Methods that read the screen units themselves: call_oapi must not switch units around them.
SCREEN_UNITS_METHODS = {"GetPresentUnits", "GetPresentUnits_2"}

_lock = threading.Lock()
_memo: dict[str, Any] | None = None
_hash_memo: dict[tuple[str, int, int], str] = {}  # (path, mtime_ns, size) -> sha256


# ---------------------------------------------------------------------------
# Locating the type library
# ---------------------------------------------------------------------------


def find_typelib() -> Path:
    """$ETABS_MCP_TLB_PATH, else the registered ETABSv1 type library, else the newest install."""
    override = os.environ.get(TLB_ENV, "").strip()
    if override:
        path = Path(override)
        if not path.is_file():
            raise EtabsError(f"{TLB_ENV} points to a missing file: {override}")
        return path
    try:
        import comtypes
        import comtypes.typeinfo

        registered = comtypes.typeinfo.QueryPathOfRegTypeLib(comtypes.GUID(ETABS_TYPELIB_GUID), 1, 0)
        path = Path(str(registered).rstrip("\x00"))
        if path.is_file():
            return path
    except Exception:
        pass
    found = sorted({p for pattern in _INSTALL_GLOBS for p in glob.glob(pattern)})
    if found:
        return Path(found[-1])
    raise EtabsError(
        "Cannot find ETABSv1.tlb. Install ETABS 22 (or run RegisterETABS.exe as administrator), "
        f"or set {TLB_ENV} to the file (ETABS folder\\NativeAPI\\x64\\ETABSv1.tlb)."
    )


def _sha256(path: Path) -> str:
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key in _hash_memo:
        return _hash_memo[key]
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    _hash_memo[key] = digest.hexdigest()
    return _hash_memo[key]


# ---------------------------------------------------------------------------
# Reading the type library (adapted from the MIT builder)
# ---------------------------------------------------------------------------


def _describe_type(info: Any, desc: Any) -> tuple[str, str]:
    vt = int(desc.vt)
    if vt == 26:  # VT_PTR, including pointers to SAFEARRAY and enum values
        return _describe_type(info, desc._.lptdesc[0])
    if vt == 27:  # VT_SAFEARRAY
        cs_type, py_type = _describe_type(info, desc._.lptdesc[0])
        return cs_type + "[]", f"list[{py_type}]"
    if vt == 29:  # VT_USERDEFINED (enum or interface)
        ref = info.GetRefTypeInfo(desc._.hreftype)
        name = ref.GetDocumentation(-1)[0]
        return name, "int" if ref.GetTypeAttr().typekind == 0 else "Any"
    py_type = _VT_TO_PY.get(vt, "Any")
    return py_type, py_type


def _extract_methods(lib: Any) -> list[dict]:
    entries: list[dict] = []
    links: list[tuple[str, str, str]] = []
    for i in range(lib.GetTypeInfoCount()):
        info = lib.GetTypeInfo(i)
        attr = info.GetTypeAttr()
        class_name = lib.GetDocumentation(i)[0]
        if attr.typekind not in (3, 4) or not class_name.startswith("c"):
            continue
        for j in range(attr.cFuncs):
            fd = info.GetFuncDesc(j)
            method, description, *_ = info.GetDocumentation(fd.memid)
            if fd.invkind in (4, 8) or method in _COM_INTERNALS:  # property put / putref
                continue
            names = info.GetNames(fd.memid, fd.cParams + 1)
            params: list[dict] = []
            ret_cs = ret_py = "None"
            for k in range(fd.cParams):
                elem = fd.lprgelemdescParam[k]
                paramdesc = elem._.paramdesc
                flags = int(paramdesc.wParamFlags)
                cs_type, py_type = _describe_type(info, elem.tdesc)
                if flags & 8:  # FRETVAL: the value comtypes returns last
                    ret_cs, ret_py = cs_type, py_type
                    continue
                direction = "inout" if flags & 1 and flags & 2 else "out" if flags & 2 else "in"
                param: dict[str, Any] = {
                    "name": names[k + 1],
                    "type": cs_type,
                    "py_type": py_type,
                    "direction": direction,
                    "optional": bool(flags & 16),
                }
                if flags & 32:
                    try:
                        param["default"] = paramdesc.pparamdescex[0].varDefaultValue.value
                    except Exception:
                        pass
                params.append(param)
            if ret_cs == "None":  # dispatch view: the return value is the function's own type
                ret_cs, ret_py = _describe_type(info, fd.elemdescFunc.tdesc)
            property_get = fd.invkind == 2
            if property_get:
                links.append((class_name, method, ret_cs))
            entries.append(
                {
                    "class": class_name,
                    "method": method,
                    "description": description or "",
                    "params": params,
                    "returns": ret_cs,
                    "returns_py": ret_py,
                    "property_get": property_get,
                }
            )

    # Real paths below SapModel through interface-valued property getters (cOAPI.SapModel -> cSapModel).
    paths = {"cSapModel": ""}
    for _ in range(len(links) + 1):
        changed = False
        for owner, prop, target in links:
            if owner in paths and target.startswith("c") and target not in paths:
                paths[target] = f"{paths[owner]}.{prop}".lstrip(".")
                changed = True
        if not changed:
            break

    reachable: list[dict] = []
    for entry in entries:
        if entry["class"] not in paths or entry["property_get"]:
            continue  # cHelper / cOAPI / plugin callbacks; interface getters are paths, not calls
        path = paths[entry["class"]]
        entry["path"] = path
        entry["name"] = f"{path}.{entry['method']}" if path else entry["method"]
        reachable.append(entry)
    reachable.sort(key=lambda e: e["name"].casefold())
    return reachable


def _extract_enums(lib: Any) -> dict[str, dict[str, int]]:
    enums: dict[str, dict[str, int]] = {}
    for i in range(lib.GetTypeInfoCount()):
        info = lib.GetTypeInfo(i)
        attr = info.GetTypeAttr()
        if attr.typekind != 0:  # TKIND_ENUM
            continue
        name = lib.GetDocumentation(i)[0]
        values: dict[str, int] = {}
        for j in range(attr.cVars):
            var = info.GetVarDesc(j)
            values[info.GetDocumentation(var.memid)[0]] = int(var._.lpvarValue[0].value)
        enums[name] = values
    return enums


def build_index(tlb_path: Path) -> dict:
    """Read the type library (needs comtypes; no ETABS)."""
    import comtypes
    import comtypes.typeinfo

    try:  # may run on a fresh thread; on the COM worker it is already initialised
        comtypes.CoInitialize()
        initialised = True
    except OSError:
        initialised = False
    try:
        lib = comtypes.typeinfo.LoadTypeLibEx(str(tlb_path))
        methods = _extract_methods(lib)
        enums = _extract_enums(lib)
        del lib
    finally:
        if initialised:
            comtypes.CoUninitialize()
    return {"format": CACHE_FORMAT, "typelib": str(tlb_path), "methods": methods, "enums": enums}


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def _cache_file(sha: str) -> Path:
    return state_dir() / "oapi" / f"index-{sha[:16]}.json"


def load_index(refresh: bool = False) -> dict:
    """The index for the installed type library (memory, then disk cache, then build)."""
    global _memo
    with _lock:
        tlb = find_typelib()
        sha = _sha256(tlb)
        if _memo is not None and not refresh and _memo.get("sha256") == sha:
            return _memo
        cache = _cache_file(sha)
        index: dict | None = None
        if cache.is_file() and not refresh:
            try:
                data = json.loads(cache.read_text(encoding="utf-8"))
                if data.get("format") == CACHE_FORMAT and data.get("sha256") == sha:
                    index = data
            except (OSError, ValueError):
                index = None
        if index is None:
            index = build_index(tlb)
            index["sha256"] = sha
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, cache)
            except OSError:
                pass  # the cache is an optimisation only
        for entry in index["methods"]:  # the rule may change between versions: never trust the cache for it
            entry["read_only"] = is_read_method(entry)
        _memo = index
        return index


def set_index_for_tests(index: dict | None) -> None:
    global _memo
    _memo = index


# ---------------------------------------------------------------------------
# Queries (pure functions over an index dict)
# ---------------------------------------------------------------------------


def is_read_method(entry: dict) -> bool:
    """Callable by call_oapi: Results.* and Get*/Count* methods that neither write files nor
    prepare edits, minus blocked ones (Design*, known hangs/crashes)."""
    method = entry["method"]
    if entry.get("property_get") or blocked_reason(entry):
        return False
    if entry.get("path") in _READ_PATHS:
        return True
    if not method.startswith(("Get", "Count")):
        return False
    return not _NOT_READ.search(method)


def blocked_reason(entry: dict) -> str | None:
    """Why call_oapi refuses a method whose name looks read-only, if it does."""
    name = entry.get("name", "")
    if name in _UNSAFE:
        return f"it {_UNSAFE[name]}"
    root = (entry.get("path") or "").split(".", 1)[0]
    if root.startswith("Design") and name not in _DESIGN_ALLOWED:
        return (
            "Design* methods are not enabled yet: some hang or crash ETABS when no design results exist; "
            "use get_design_summary"
        )
    return None


def signature(entry: dict) -> str:
    """C#-like one-liner: `int FrameObj.GetSection(string Name, ref string PropName, ...)`."""
    parts = []
    for p in entry["params"]:
        prefix = {"inout": "ref ", "out": "out "}.get(p["direction"], "")
        opt = " = " + repr(p["default"]) if "default" in p else (" (optional)" if p["optional"] else "")
        parts.append(f"{prefix}{p['type']} {p['name']}{opt}")
    return f"{entry['returns']} {entry['name']}({', '.join(parts)})"


def python_call(entry: dict) -> str:
    """How comtypes calls it and what it returns (in/out values come back, not by reference)."""
    ins = [p["name"] for p in entry["params"] if p["direction"] == "in"]
    outs = [p["name"] for p in entry["params"] if p["direction"] in ("out", "inout")]
    call = f"SapModel.{entry['name']}({', '.join(ins)})"
    if outs:
        return f"{call}  # -> [{', '.join(outs)}, ret]  (ret 0 = OK; ref values may be passed by name or left out)"
    return f"{call}  # -> {entry['returns']} value"


def doc_for(entry: dict, docs: dict | None) -> dict:
    """Help-file texts (oapi_docs) for one method, or {}."""
    if not docs:
        return {}
    return docs.get("methods", {}).get(f"{entry['class']}.{entry['method']}", {})


def _first_sentence(text: str, limit: int = 160) -> str:
    head = text.split(". ")[0].rstrip(".") + "."
    return head if len(head) <= limit else head[: limit - 1].rstrip() + "\u2026"


def summary(entry: dict, docs: dict | None = None) -> dict:
    row = {"name": entry["name"], "signature": signature(entry), "read_only": entry.get("read_only", False)}
    text = doc_for(entry, docs).get("summary")
    if text:
        row["summary"] = _first_sentence(text)
    return row


def _score(name: str, method: str, terms: list[str]) -> int | None:
    folded = name.casefold()
    if not all(t in folded for t in terms):
        return None
    m = method.casefold()
    joined = "".join(terms)
    if m == joined:
        return 0
    if m.startswith(terms[-1]):
        return 1
    return 2 + len(name) // 20


_DOC_MATCH = 100  # description-only matches rank after every name match


def search(index: dict, query: str, limit: int = 20, read_only: bool = False, docs: dict | None = None) -> dict:
    """Methods (and enums) whose name contains every word of the query (case-insensitive).

    With help-file texts (`docs`), methods whose name plus summary contain every word
    also match, ranked after the name matches.
    """
    terms = [t.casefold() for t in re.split(r"[\s.,]+", query.strip()) if t]
    if not terms:
        raise EtabsError("Give one or more words, e.g. 'FrameObj Section' or 'JointDispl'.")
    limit = max(1, min(int(limit), 100))
    hits: list[tuple[int, str, dict]] = []
    for entry in index["methods"]:
        if read_only and not entry.get("read_only"):
            continue
        score = _score(entry["name"], entry["method"], terms)
        if score is None and docs:
            text = f"{entry['name']} {doc_for(entry, docs).get('summary', '')}".casefold()
            if all(t in text for t in terms):
                score = _DOC_MATCH + len(entry["name"]) // 20
        if score is not None:
            hits.append((score, entry["name"], entry))
    hits.sort(key=lambda h: (h[0], h[1].casefold()))
    enum_hits = sorted(
        name for name in index["enums"] if _score(name, name, terms) is not None
    )
    return {
        "query": query,
        "total_methods": len(hits),
        "methods": [summary(e, docs) for _s, _n, e in hits[:limit]],
        "enums": enum_hits[:limit],
        "next": "describe_oapi(name) for parameters; call_oapi(name, args) for read_only methods",
    }


def resolve(index: dict, name: str) -> dict:
    """Find one method by full name ('FrameObj.GetSection', with or without 'SapModel.'),
    class name ('cFrameObj.GetSection') or a unique method name ('GetSection')."""
    raw = name.strip()
    for prefix in ("SapModel.", "model.", "ETABSv1."):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    key = raw.casefold()
    methods = index["methods"]
    exact = [e for e in methods if e["name"].casefold() == key]
    if not exact and "." in raw:
        cls, _, method = raw.rpartition(".")
        exact = [e for e in methods if e["class"].casefold() == cls.casefold() and e["method"].casefold() == method.casefold()]
    if not exact and "." not in raw:
        exact = [e for e in methods if e["method"].casefold() == key]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise EtabsError(f"'{name}' is ambiguous: " + ", ".join(e["name"] for e in exact[:15]))
    near = [e["name"] for e in methods if key.rpartition(".")[2] in e["name"].casefold()][:10]
    hint = f" Did you mean: {', '.join(near)}?" if near else " Use search_oapi first."
    raise EtabsError(f"No OAPI method '{name}'.{hint}")


def describe(index: dict, name: str, docs: dict | None = None) -> dict:
    """Full signature of one method, or the members of an enum (e.g. 'eItemType').

    With help-file texts (`docs`, from oapi_docs) it adds the summary, each parameter's
    description, the return value and remarks.
    """
    enums = index["enums"]
    enum_key = {k.casefold(): k for k in enums}.get(name.strip().casefold())
    if enum_key is not None:
        result = {"kind": "enum", "name": enum_key, "values": enums[enum_key]}
        text = ((docs or {}).get("types", {}).get(enum_key) or {}).get("summary")
        if text:
            result["summary"] = text
        return result
    entry = resolve(index, name)
    doc = doc_for(entry, docs)
    param_docs = doc.get("params", {})
    params = []
    for p in entry["params"]:
        row = {k: p[k] for k in ("name", "type", "direction", "optional")}
        if "default" in p:
            row["default"] = p["default"]
        if p["type"].rstrip("[]") in enums:
            row["enum_values"] = enums[p["type"].rstrip("[]")]
        if param_docs.get(p["name"]):
            row["description"] = param_docs[p["name"]]
        params.append(row)
    result = {
        "kind": "method",
        "name": entry["name"],
        "interface": entry["class"],
        "signature": signature(entry),
        "python_call": python_call(entry),
    }
    if doc.get("summary"):
        result["summary"] = doc["summary"]
    result.update({
        "params": params,
        "returns": entry["returns"],
        "read_only": entry.get("read_only", False),
        "callable_with_call_oapi": entry.get("read_only", False),
    })
    if doc.get("returns"):
        result["returns_description"] = doc["returns"]
    if doc.get("remarks"):
        result["remarks"] = doc["remarks"]
    reason = blocked_reason(entry)
    if reason:
        result["blocked_reason"] = reason
    if entry.get("description"):
        result["description"] = entry["description"]
    if doc:
        result["note"] = (
            "Signatures come from the installed ETABSv1.tlb; descriptions from 'CSI API ETABS v1.chm' "
            "on this computer."
        )
    else:
        result["note"] = (
            "Signatures come from the installed ETABSv1.tlb. For the meaning of each parameter see "
            "'CSI API ETABS v1.chm' in the ETABS folder."
        )
    return result

"""Method and parameter descriptions from the ETABS API help file of this computer.

The help file ('CSI API ETABS v1.chm', in the ETABS folder) belongs to CSI and is not
copied into this package. On first use it is decompiled with the Windows help viewer
(hh.exe -decompile) into a temporary folder, each method page is read for its summary,
parameter descriptions, return value and remarks, and only those texts are kept in a
cache under the user's state folder (docs-<sha>.json). The HTML is deleted afterwards.

The idea of decompiling the user's own CHM with hh.exe and caching per-function texts
comes from csi-mcp (https://github.com/rclab-auth/csi-mcp, MIT, Copyright (c) 2026
Vassilis K. Papanikolaou); the code here is written for this package.
"""

from __future__ import annotations

import glob
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .errors import EtabsError
from .oplog import state_dir

CHM_ENV = "ETABS_MCP_CHM_PATH"
CHM_NAME = "CSI API ETABS v1.chm"
DOCS_FORMAT = 1
_INSTALL_GLOBS = (
    r"C:\Program Files\Computers and Structures\ETABS 2*\CSI API ETABS v1.chm",
    r"C:\Program Files (x86)\Computers and Structures\ETABS 2*\CSI API ETABS v1.chm",
)
_REMARKS_MAX = 1500

_lock = threading.Lock()
_memo: dict[str, Any] | None = None
_failed: dict[str, str] = {}  # sha256 -> error, so a broken CHM is not decompiled on every call


# ---------------------------------------------------------------------------
# Locating the help file
# ---------------------------------------------------------------------------


def find_chm(typelib: Path | None = None) -> Path | None:
    """$ETABS_MCP_CHM_PATH, else next to the type library's ETABS folder, else the newest install."""
    override = os.environ.get(CHM_ENV, "").strip()
    if override:
        path = Path(override)
        if not path.is_file():
            raise EtabsError(f"{CHM_ENV} points to a missing file: {override}")
        return path
    if typelib is not None:
        for parent in list(typelib.parents)[:4]:  # ...\ETABS 22\NativeAPI\x64\ETABSv1.tlb
            candidate = parent / CHM_NAME
            if candidate.is_file():
                return candidate
    found = sorted({p for pattern in _INSTALL_GLOBS for p in glob.glob(pattern)})
    return Path(found[-1]) if found else None


# ---------------------------------------------------------------------------
# Reading one help page (Sandcastle layout of the ETABS 22 help file)
# ---------------------------------------------------------------------------

_HELP_ID = re.compile(r'<meta name="Microsoft\.Help\.Id" content="([MT]):ETABSv1\.([^"(]+)')
_DESCRIPTION = re.compile(r'<meta name="Description" content="([^"]*)"')
_SUMMARY_DIV = re.compile(r'<div class="summary">(.*?)</div>', re.S)
_PARAMS = re.compile(r'<h4 class="subHeading">Parameters</h4>\s*<dl>(.*?)</dl>', re.S)
_PARAM = re.compile(r'<dt>\s*<span class="parameter">([^<]+)</span>\s*</dt>\s*<dd>(.*?)</dd>', re.S)
_RETURNS = re.compile(r'<h4 class="subHeading">Return Value</h4>(.*?)</div>', re.S)
_REMARKS = re.compile(
    r'/>Remarks</span>\s*</div>\s*<div id="\w+Section" class="collapsibleSection">(.*?)'
    r'(?:<div class="collapsibleAreaRegion"|</div>)',
    re.S,
)
_SCRIPT = re.compile(r"<script\b.*?</script>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


def _text(fragment: str) -> str:
    fragment = _SPACE.sub(" ", _SCRIPT.sub("", fragment))  # source line wraps are not breaks
    fragment = re.sub(r"<br\s*/?>|</p>|</li>", "\n", fragment, flags=re.I)
    text = html.unescape(_TAG.sub("", fragment))
    lines = (_SPACE.sub(" ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line).strip()


def _after_type_line(fragment: str) -> str:
    """Parameter and return blocks start with 'Type: X<br />'; keep what follows."""
    parts = re.split(r"<br\s*/?>", fragment, maxsplit=1, flags=re.I)
    return _text(parts[1] if len(parts) == 2 else fragment)


def parse_page(page: str) -> tuple[str, str, dict] | None:
    """(kind 'M' or 'T', 'cClass.Method' or type name, texts) for a method or type page."""
    match = _HELP_ID.search(page)
    if match is None:
        return None
    kind, key = match.group(1), match.group(2)
    doc: dict[str, Any] = {}
    desc = _DESCRIPTION.search(page)
    if desc and desc.group(1).strip():
        doc["summary"] = _SPACE.sub(" ", html.unescape(desc.group(1))).strip()
    else:
        div = _SUMMARY_DIV.search(page)
        text = _SPACE.sub(" ", _text(div.group(1))).strip() if div else ""
        if text:
            doc["summary"] = text
    if kind == "M":
        block = _PARAMS.search(page)
        if block:
            params = {name.strip(): _after_type_line(body) for name, body in _PARAM.findall(block.group(1))}
            params = {k: v for k, v in params.items() if v}
            if params:
                doc["params"] = params
        ret = _RETURNS.search(page)
        if ret:
            text = _after_type_line(ret.group(1))
            if text:
                doc["returns"] = text
        rem = _REMARKS.search(page)
        if rem:
            text = _text(rem.group(1))
            if text:
                doc["remarks"] = text[:_REMARKS_MAX]
    return kind, key, doc


# ---------------------------------------------------------------------------
# Decompiling and building the cache
# ---------------------------------------------------------------------------


def _hh_exe() -> str:
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    exe = Path(windir) / "hh.exe"
    if not exe.is_file():
        raise EtabsError(f"The Windows help viewer {exe} was not found; it is needed to read the ETABS API help.")
    return str(exe)


def build_docs(chm: Path) -> dict:
    """Decompile `chm` to a temporary folder, read every method/type page, delete the HTML."""
    work = Path(tempfile.mkdtemp(prefix="etabs-mcp-chm-"))
    try:
        copy = work / "oapi.chm"
        shutil.copyfile(chm, copy)
        out = work / "html"
        out.mkdir()
        try:
            # Relative paths from the work folder: hh.exe -decompile silently does nothing
            # when a path contains spaces (8.3 short names may be disabled on the drive).
            subprocess.run(
                [_hh_exe(), "-decompile", out.name, copy.name],
                cwd=work,
                check=False,
                timeout=180,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EtabsError(f"hh.exe could not decompile {chm}: {exc}") from exc
        methods: dict[str, dict] = {}
        types: dict[str, dict] = {}
        for page_path in out.rglob("*.htm"):
            try:
                parsed = parse_page(page_path.read_text(encoding="utf-8-sig", errors="replace"))
            except OSError:
                continue
            if parsed is None:
                continue
            kind, key, doc = parsed
            if not doc:
                continue
            (methods if kind == "M" else types).setdefault(key, doc)
        if not methods:
            # hh.exe reports nothing on failure: never cache an empty result.
            raise EtabsError(f"No method pages could be read from {chm} (hh.exe -decompile produced none).")
        return {"format": DOCS_FORMAT, "chm": str(chm), "methods": methods, "types": types}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _cache_file(sha: str) -> Path:
    return state_dir() / "oapi" / f"docs-{sha[:16]}.json"


def load_docs(typelib: Path | None = None, refresh: bool = False) -> dict:
    """Descriptions for the installed help file (memory, then disk cache, then build).

    Raises EtabsError when there is no help file or it cannot be read; callers treat the
    descriptions as optional.
    """
    from .oapi_index import _sha256  # same memoised hash as the type-library index

    global _memo
    with _lock:
        chm = find_chm(typelib)
        if chm is None:
            raise EtabsError(f"'{CHM_NAME}' was not found in the ETABS folder; set {CHM_ENV} to it.")
        sha = _sha256(chm)
        if _memo is not None and not refresh and _memo.get("sha256") == sha:
            return _memo
        if not refresh and sha in _failed:
            raise EtabsError(_failed[sha])
        cache = _cache_file(sha)
        docs: dict | None = None
        if cache.is_file() and not refresh:
            try:
                data = json.loads(cache.read_text(encoding="utf-8"))
                if data.get("format") == DOCS_FORMAT and data.get("sha256") == sha and data.get("methods"):
                    docs = data
            except (OSError, ValueError):
                docs = None
        if docs is None:
            try:
                docs = build_docs(chm)
            except EtabsError as exc:
                _failed[sha] = str(exc)
                raise
            docs["sha256"] = sha
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, cache)
            except OSError:
                pass  # the cache is an optimisation only
        _failed.pop(sha, None)
        _memo = docs
        return docs


def try_load_docs(typelib: Path | None = None) -> tuple[dict | None, str | None]:
    """(docs, None) or (None, reason): descriptions never block search/describe."""
    try:
        return load_docs(typelib), None
    except EtabsError as exc:
        return None, str(exc)
    except Exception as exc:  # pragma: no cover - defensive: unexpected help-file layout
        return None, f"Could not read the ETABS API help: {exc}"


def set_docs_for_tests(docs: dict | None) -> None:
    global _memo
    _memo = docs
    _failed.clear()

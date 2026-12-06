"""Run Python scripts (file or inline code) inside the ETABS COM thread."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import traceback
from pathlib import Path
from typing import Any

from .. import com
from ..app import tool

_MAX_OUTPUT_CHARS = 50_000


def _truncate(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return text[:_MAX_OUTPUT_CHARS] + f"\n... [truncated {len(text) - _MAX_OUTPUT_CHARS} chars]"


def _safe_json_value(value: Any) -> Any:
    try:
        serialized = json.dumps(value)
    except (TypeError, ValueError, OverflowError):
        return _truncate(repr(value))
    if len(serialized) > _MAX_OUTPUT_CHARS:
        return _truncate(serialized)
    return value


def _execute_python(
    source: str,
    *,
    filename: str,
    script_dir: str | None,
    args: list[str] | None,
    globals_extra: dict[str, Any],
) -> dict[str, Any]:
    """Execute Python source with stdin/stdout/stderr isolated and sys state restored."""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    old_argv = sys.argv
    old_path = list(sys.path)
    old_stdin = sys.stdin

    namespace: dict[str, Any] = {
        "__builtins__": __builtins__,
        "__name__": "__main__",
        "__file__": filename,
        "result": None,
        **globals_extra,
    }

    ok = True
    exit_code: int | str = 0
    error: str | None = None
    tb: str | None = None

    try:
        sys.argv = [filename, *(args or [])]
        sys.stdin = io.StringIO("")
        if script_dir and script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        compiled = compile(source, filename, "exec")
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            exec(compiled, namespace, namespace)
    except SystemExit as exc:
        code = exc.code
        if code in (None, 0):
            exit_code = 0
        else:
            ok = False
            exit_code = code if isinstance(code, int) else str(code)
            error = f"Script exited with code {exit_code}"
    except Exception as exc:
        ok = False
        exit_code = 1
        error = f"{type(exc).__name__}: {exc}"
        tb = _truncate(traceback.format_exc())
    finally:
        sys.argv = old_argv
        sys.path[:] = old_path
        sys.stdin = old_stdin

    response: dict[str, Any] = {
        "ok": ok,
        "exit_code": exit_code,
        "stdout": _truncate(stdout_buf.getvalue()),
        "stderr": _truncate(stderr_buf.getvalue()),
        "result": _safe_json_value(namespace.get("result")),
    }
    if error is not None:
        response["error"] = error
    if tb is not None:
        response["traceback"] = tb
    return response


@tool(writes=True, destructive=True, opt_in="ETABS_MCP_ALLOW_SCRIPT")
def run_python_script(
    code: str = "",
    script_path: str = "",
    args: list[str] | None = None,
    units_kn_m: bool = True,
    refresh_view: bool = True,
) -> dict[str, Any]:
    """Run a Python file or inline snippet inside the ETABS MCP COM thread.

    Pass either `script_path` (path to a .py file) or `code` (inline Python),
    not both. Pre-injected globals:
      - `SapModel` / `sap_model` / `model`: attached ETABS cSapModel
      - `app` / `etabs_object`: attached ETABS cOAPI application object
      - `etabs_com`: the `etabs_mcp.com` helper module (`check`, `kn_m`, `KN_M_C`)
      - `result`: assign any JSON-serializable value to return structured data

    `print()` output is captured and returned in `stdout`, and `sys.stdin` is
    replaced with an empty buffer so scripts cannot corrupt the MCP stdio stream.
    Caveats: do not spawn uncaptured `subprocess` calls or write directly to OS
    fd 1 / `sys.__stdout__`, always check ETABS return codes with
    `etabs_com.check(...)`, and avoid infinite loops (scripts run on the single
    COM thread without a killable timeout).

    Off by default: registered only with `ETABS_MCP_ALLOW_SCRIPT=1`, and never
    in read-only mode.
    """
    has_code = bool(code and code.strip())
    has_path = bool(script_path and script_path.strip())
    if has_code == has_path:
        raise com.EtabsError("Provide exactly one of `code` or `script_path`.")

    if has_path:
        resolved = Path(script_path).expanduser().resolve()
        if not resolved.is_file():
            raise com.EtabsError(f"Script file not found: {resolved}")
        source = resolved.read_text(encoding="utf-8-sig")
        filename = str(resolved)
        script_dir: str | None = str(resolved.parent)
    else:
        source = code
        filename = "<mcp-script>"
        script_dir = None

    app = com.attach()
    model = app.SapModel
    globals_extra = {
        "app": app,
        "etabs_object": app,
        "SapModel": model,
        "sap_model": model,
        "model": model,
        "etabs_com": com,
    }

    if units_kn_m:
        with com.kn_m(model):
            out = _execute_python(
                source,
                filename=filename,
                script_dir=script_dir,
                args=args,
                globals_extra=globals_extra,
            )
    else:
        out = _execute_python(
            source,
            filename=filename,
            script_dir=script_dir,
            args=args,
            globals_extra=globals_extra,
        )

    if refresh_view:
        try:
            model.View.RefreshView(0, False)
        except Exception:
            pass

    out["script"] = filename
    out["units_kn_m"] = units_kn_m
    return out

"""Entry point: `etabs-mcp` serves over stdio, `etabs-mcp doctor` checks the setup."""

from __future__ import annotations

import argparse
import asyncio
import sys

from . import __version__, com, tools  # noqa: F401
from .app import mcp
from .etabs_client import diagnostics, session, worker


def doctor() -> int:
    print(f"etabs-mcp {__version__}  (Python {sys.version.split()[0]}, {sys.platform})")
    instances = []
    try:
        asyncio.run(worker.run_com(com._helper))
        print("[ok]   ETABS API library loaded")
        instances = diagnostics.enumerate_etabs_processes()
        if instances:
            summary = ", ".join(
                f"PID {inst.pid} ({inst.window_title or 'window not visible from this terminal'})"
                for inst in instances
            )
            print(f"[info] Running ETABS: {summary}")
        model_path = asyncio.run(worker.run_com(lambda: session.resolve_model_path(session.sap_model())))
        print(f"[ok]   Attached to running ETABS, model: {model_path or '(none)'}")
    except com.EtabsError as exc:
        print(f"[fail] {exc}")
        if instances and all(inst.hwnd is None for inst in instances):
            print(
                "[hint] ETABS is running, but its window handle is not visible from this terminal "
                "(often caused by a privilege-level mismatch or a sandboxed/non-interactive shell). "
                "Run `etabs-mcp doctor` from a normal terminal at the same privilege level as ETABS."
            )
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="etabs-mcp", description="MCP server for CSI ETABS 22")
    parser.add_argument("command", nargs="?", choices=["serve", "doctor"], default="serve")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if args.command == "doctor":
        raise SystemExit(doctor())
    mcp.run()  # stdio; nothing else may write to stdout


if __name__ == "__main__":
    main()

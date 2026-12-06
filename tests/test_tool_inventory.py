"""The registered tool surface must match the recorded inventory.

A failure here means a tool was added, removed, renamed, or its input schema or
annotations changed. If that was intended, record it in HANDOFF.md and
regenerate the fixture with tests/fixtures/make_tool_inventory.py.
"""

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parent / "fixtures" / "make_tool_inventory.py"
_spec = importlib.util.spec_from_file_location("make_tool_inventory", _SCRIPT)
inventory = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inventory)

_EXPECTED = json.loads(inventory.FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("mode", sorted(inventory.MODES))
def test_tool_surface_matches_inventory(mode):
    actual = {t["name"]: t for t in inventory.collect(mode)}
    expected = {t["name"]: t for t in _EXPECTED["modes"][mode]}

    added = sorted(set(actual) - set(expected))
    removed = sorted(set(expected) - set(actual))
    changed = sorted(n for n in set(actual) & set(expected) if actual[n] != expected[n])
    assert not (added or removed or changed), (
        f"tool surface changed in mode {mode!r}: added={added} removed={removed} changed={changed}. "
        "If intended, note it in HANDOFF.md and regenerate tests/fixtures/make_tool_inventory.py."
    )


def test_script_tool_never_registered_in_read_only():
    names = {t["name"] for t in _EXPECTED["modes"]["read_only_and_allow_script"]}
    assert "run_python_script" not in names
    assert "run_python_script" in {t["name"] for t in _EXPECTED["modes"]["allow_script"]}

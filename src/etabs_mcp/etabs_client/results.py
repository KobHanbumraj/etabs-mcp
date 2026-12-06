"""Shared value types passed between client modules (plan v3, sections 2.3, 2.5, 2.7, 2.8).

Pure data: no COM, no I/O. Owners of api/units/guards/session/worker/backup/oplog/
metrics exchange these instead of ad-hoc dicts.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum


class WaitStatus(str, Enum):
    """Did the server get an answer from the worker in time? (independent of outcome)"""

    COMPLETED = "COMPLETED"
    TIMEOUT = "TIMEOUT"


class Outcome(str, Enum):
    """What happened to the model."""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"  # nothing changed
    PARTIAL = "PARTIAL"  # some items written, see done / failed_index
    UNKNOWN = "UNKNOWN"  # e.g. after TIMEOUT: never replay automatically
    ROLLED_BACK = "ROLLED_BACK"  # only after the rollback was verified


class SaveState(str, Enum):
    """OAPI has no dirty flag, so this is what the server can actually prove."""

    NEVER_SAVED = "never_saved"  # no file on disk yet
    UNSAVED_MCP_EDITS = "unsaved_mcp_edits"  # this server applied changes since the last save
    UNKNOWN = "unknown"  # no MCP edits since save, but the engineer may have edited by hand


@dataclass(frozen=True)
class Target:
    """The ETABS instance + model a write is allowed to touch (the pin)."""

    pid: int
    model_path: str | None  # normalized, `.$et` already resolved to `.EDB`; None if never saved
    session_id: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class InstanceInfo:
    """One running etabs.exe process, as listed by get_context."""

    pid: int
    window_title: str
    hwnd: int | None = None
    model_file: str | None = None
    locked: bool | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class UnitsSnapshot:
    """Present (screen) units as read by GetPresentUnits_2 (+ preset from GetPresentUnits)."""

    force: int  # eForce
    length: int  # eLength
    temperature: int  # eTemperature
    preset: int | None = None  # eUnits 1..16, None/0 when the combination is not a preset
    names: dict = field(default_factory=dict)  # {"force": "kN", "length": "m", "temperature": "C", "preset": ...}

    def to_dict(self) -> dict:
        return asdict(self)

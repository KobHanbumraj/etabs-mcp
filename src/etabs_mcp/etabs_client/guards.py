"""Model guards (plan v3, sections 2.5, 2.9). Work item 1A, owner: Claude.

No guard ever unlocks the model or changes the pin.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
from typing import Any

from .api import get_model_is_locked
from .errors import ModelLockedError, ModelNotLockedError, WrongModelError
from .results import Target


def require_unlocked(model: Any) -> None:
    """Raise ModelLockedError if the model is locked (replaces tools/model.py `_editable`)."""
    if get_model_is_locked(model):
        raise ModelLockedError()


def require_locked(model: Any) -> None:
    """Raise ModelNotLockedError if the model is not locked (used by unlock_model)."""
    if not get_model_is_locked(model):
        raise ModelNotLockedError(
            "The model is not locked (there are no analysis results to delete). Nothing was changed."
        )


def _norm_path(path: str | None) -> str | None:
    """Normalized path for comparison; None for a model never saved ('' or '(Untitled)')."""
    if path is None:
        return None
    path = path.strip()
    if not path or path.startswith("("):
        return None
    if os.name == "nt":  # Windows paths are case-insensitive; / and \ are the same separator
        return ntpath.normcase(ntpath.normpath(path))
    return posixpath.normpath(path)


def _label(target: Target | None) -> str:
    if target is None:
        return "none"
    return f"PID {target.pid}, {target.model_path or 'model never saved'}"


def require_target(pinned: Target | None, current: Target) -> None:
    """Raise WrongModelError unless `current` matches `pinned` (same PID and same normalized path).

    Pure comparison: the caller builds `current` with session.current_target(),
    which has already resolved `.$et` paths. No pin -> WrongModelError.

    A model never saved (path None) matches only another unsaved model in the
    same PID; once either side has a file the paths must agree, so a pin taken
    before the first save must be renewed with get_context.
    """
    if pinned is None:
        raise WrongModelError(
            "No ETABS model is pinned, so nothing was changed. Call get_context to pin the model to work on.",
            pinned=None,
            current=current,
        )
    if pinned.pid != current.pid:
        raise WrongModelError(
            f"ETABS now answering is PID {current.pid}, not the pinned PID {pinned.pid}. Nothing was changed. "
            "Check which ETABS window is open, then call get_context to pin it again.",
            pinned=pinned,
            current=current,
        )
    if _norm_path(pinned.model_path) != _norm_path(current.model_path):
        raise WrongModelError(
            f"The open model is not the pinned one (pinned: {_label(pinned)}; open now: {_label(current)}). "
            "Nothing was changed. Call get_context to pin the model to work on.",
            pinned=pinned,
            current=current,
        )

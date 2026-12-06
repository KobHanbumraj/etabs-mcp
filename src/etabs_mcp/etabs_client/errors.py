"""Error hierarchy for the ETABS client layer (plan v3, section 2.1).

`EtabsError` is the one base class: existing tools and tests catch it (it is
re-exported as `etabs_mcp.com.EtabsError`), so every new error must derive from it.
Messages are written for the engineer reading the tool result.
"""

from __future__ import annotations

from typing import Any


class EtabsError(RuntimeError):
    """Base class for every error raised by etabs-mcp."""


class ApiCallError(EtabsError):
    """An OAPI method returned a non-zero return code."""

    def __init__(self, action: str, ret: int, detail: str = ""):
        self.action = action
        self.ret = ret
        self.detail = detail
        msg = f"ETABS API call failed: {action} (return code {ret})."
        super().__init__(f"{msg} {detail}".strip())


class InvalidApiValueError(EtabsError):
    """An OAPI method that returns a value directly returned something unusable."""

    def __init__(self, method: str, value: Any, expected: str):
        self.method = method
        self.value = value
        self.expected = expected
        super().__init__(f"ETABS API {method} returned {value!r}; expected {expected}.")


class ModelLockedError(EtabsError):
    """A tool that changes the model was called while the model is locked."""

    def __init__(self, message: str = ""):
        super().__init__(
            message
            or "The model is locked (it has analysis results). Nothing was changed. "
            "Unlocking deletes the results: ask the engineer before calling unlock_model."
        )


class ModelNotLockedError(EtabsError):
    """A tool that needs a locked model (e.g. unlock_model) found it unlocked."""


class WrongModelError(EtabsError):
    """The ETABS instance or model now open is not the pinned target."""

    def __init__(self, message: str, *, pinned: Any = None, current: Any = None):
        self.pinned = pinned
        self.current = current
        super().__init__(message)


class InstanceSelectionRequiredError(WrongModelError):
    """More than one ETABS process is running and no target was chosen."""

    def __init__(self, instances: list[Any], *, message: str | None = None, pinned: Any = None):
        self.instances = instances
        super().__init__(
            message
            or (
                f"{len(instances)} ETABS windows are open. Nothing was pinned: "
                "call get_context(select_pid=...) with the PID of the model to work on."
            ),
            pinned=pinned,
        )


class ComTimeoutError(EtabsError):
    """Waiting for a COM call timed out. The call itself may still be running.

    wait_status is TIMEOUT and the outcome is UNKNOWN: do not repeat the call;
    check the model (get_context / audit) once the worker is free.
    """

    def __init__(self, operation: str, timeout_s: float, operation_id: str | None = None):
        self.operation = operation
        self.timeout_s = timeout_s
        self.operation_id = operation_id
        super().__init__(
            f"{operation} did not finish within {timeout_s:.0f}s; it may still be running in ETABS. "
            "Outcome UNKNOWN: do not repeat it. Check ETABS for an open dialog "
            "(capture_etabs_view / get_context) and verify the model before any new change."
        )


class WorkerBusyError(EtabsError):
    """The COM worker is still busy with an earlier call that timed out."""


class PartialWriteError(EtabsError):
    """A batch write stopped part way. The model now holds the `done` items.

    failed_index counts from 0. Nothing was rolled back unless `rolled_back` is True.
    """

    def __init__(self, action: str, done: list[Any], failed_index: int, cause: str, *, rolled_back: bool = False):
        self.action = action
        self.done = done
        self.failed_index = failed_index
        self.cause = cause
        self.rolled_back = rolled_back
        state = "rolled back" if rolled_back else f"{len(done)} item(s) were written and remain in the model"
        super().__init__(f"{action} stopped at item {failed_index} ({cause}); {state}.")


class RestoreError(EtabsError):
    """Restoring the user's units or selection failed after the main work.

    `change_applied` tells whether the model change itself succeeded, so the
    caller knows not to repeat the write.
    """

    def __init__(self, what: str, detail: str, *, change_applied: bool):
        self.what = what
        self.detail = detail
        self.change_applied = change_applied
        tail = "The model change itself succeeded: do not repeat the write." if change_applied else ""
        super().__init__(f"Could not restore {what}: {detail}. {tail}".strip())


class BackupError(EtabsError):
    """A required backup could not be made, so the model was not changed."""

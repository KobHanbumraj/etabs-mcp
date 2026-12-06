"""Compatibility shim over `etabs_client` (work item 1E-a).

Tool modules still call `com.check`, `com.sap_model`, `com.kn_m` and friends;
the logic now lives in `etabs_client` (worker / session / api). New code should
import from `etabs_client` directly.

comtypes returns, for a method with [in,out] arguments, a list of those
arguments in declaration order followed by the API return code.
"""

from __future__ import annotations

import os  # noqa: F401  (tests read com.os)
from contextlib import contextmanager

from .etabs_client import api, session, worker
from .etabs_client.errors import EtabsError  # noqa: F401  (one base class for old and new code)

PROG_ID = session.PROG_ID
KN_M_C = 6  # eUnits.kN_m_C
UNITS = "kN, m, C"

# One COM thread and one COM/GUI lock for the whole server (worker.py).
etabs_lock = worker.etabs_lock
run_com = worker.run_com

check = api.check  # raises ApiCallError (an EtabsError) on a non-zero return code
attach = session.attach
start = session.start
_helper = session._helper


def sap_model():
    """SapModel of the target ETABS (see session.app for the pin rules)."""
    return session.sap_model()


@contextmanager
def kn_m(model):
    """Work in kN-m-C, then restore whatever units the user had on screen (1E-c: units_guard)."""
    previous = model.GetPresentUnits()
    check(model.SetPresentUnits(KN_M_C), "SetPresentUnits")
    try:
        yield model
    finally:
        model.SetPresentUnits(previous)

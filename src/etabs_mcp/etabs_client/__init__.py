"""ETABS client layer: everything that talks to ETABS (COM or Win32) lives here.

Phase 1 of docs/REFACTOR_PLAN.md (v3). This package is the shared contract
between the phase-1 work items; each module has one owner (plan part 6):

| module          | work item | owner                    |
|-----------------|-----------|--------------------------|
| errors, results | contract  | Claude (done)            |
| api, units, guards | 1A     | Claude                   |
| worker, session, diagnostics | 1B | Gemini (Antigravity) |
| backup, oplog, metrics | 1C | GPT (Codex)              |

Rules for owners:
- Keep the public names and parameters declared here; tests/test_etabs_client_contract.py
  pins them. Changing the contract needs a note in HANDOFF.md and the user's OK.
- Importing this package must not import comtypes or touch ETABS.
- Raise only errors from .errors (all derive from EtabsError, which tool code already catches).
"""

from . import errors, results
from .errors import EtabsError

__all__ = ["EtabsError", "errors", "results"]

"""Initialize every newly started proxy with generation admission closed.

The durable ownership journal records the last coordinator state, not whether
Strata is currently running. Only the live ComfyUI Guard startup sequence may
open the proxy after checking Strata health and capturing its baseline.
"""

from __future__ import annotations

from pathlib import Path

from gpu_seatbelt.gate import StrataRequestGate


def gate_for_state_file(path: str | Path) -> StrataRequestGate:
    """Return a closed gate; persisted ownership is never proof of live health."""
    # Keep the path argument for API compatibility and to make the shared
    # journal relationship explicit. The journal is intentionally not used to
    # open admission during proxy process startup.
    del path
    return StrataRequestGate(initially_open=False)

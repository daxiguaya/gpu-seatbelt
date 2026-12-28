"""Initialize proxy admission from the shared durable ownership journal."""

from __future__ import annotations

import json
from pathlib import Path

from gpu_seatbelt.gate import StrataRequestGate


def gate_for_state_file(path: str | Path) -> StrataRequestGate:
    """Start closed unless the journal is absent or explicitly says Strata owns GPU."""
    state_path = Path(path)
    if not state_path.exists():
        return StrataRequestGate(initially_open=False)
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
        safe = (
            isinstance(payload, dict)
            and payload.get("version") == 1
            and payload.get("state") == "strata_active"
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        safe = False
    return StrataRequestGate(initially_open=safe)

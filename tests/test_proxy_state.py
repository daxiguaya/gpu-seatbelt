from __future__ import annotations

import json

import pytest

from gpu_seatbelt.proxy_state import gate_for_state_file


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1, "state": "strata_active"},
        {"version": 1, "state": "comfyui_active"},
        {"version": 1, "state": "faulted"},
        {"version": 999, "state": "strata_active"},
    ],
)
def test_proxy_starts_closed_regardless_of_persisted_state(tmp_path, payload) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert gate_for_state_file(path).accepting is False


def test_proxy_starts_closed_for_corrupt_state(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert gate_for_state_file(path).accepting is False


def test_proxy_starts_closed_without_journal(tmp_path) -> None:
    assert gate_for_state_file(tmp_path / "missing.json").accepting is False

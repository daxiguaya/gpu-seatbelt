from __future__ import annotations

import json

from gpu_seatbelt.proxy_state import gate_for_state_file


def test_proxy_starts_closed_for_non_strata_ownership(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"version": 1, "state": "comfyui_active"}))
    assert gate_for_state_file(path).accepting is False


def test_proxy_starts_open_for_verified_strata_state(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"version": 1, "state": "strata_active"}))
    assert gate_for_state_file(path).accepting is True


def test_proxy_starts_closed_for_corrupt_state(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json")
    assert gate_for_state_file(path).accepting is False


def test_proxy_starts_closed_without_journal(tmp_path) -> None:
    assert gate_for_state_file(tmp_path / "missing.json").accepting is False

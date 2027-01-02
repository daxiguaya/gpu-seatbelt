from __future__ import annotations

import asyncio
import json

import pytest

from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.recovery import RecoveryError, recover_faulted_to_strata


class FakeStrata:
    def __init__(self, *, healthy=True, fail_restore=False, restore_error=None):
        self.healthy = healthy
        self.fail_restore = fail_restore
        self.restore_error = restore_error
        self.calls = []

    async def is_healthy(self):
        self.calls.append("health")
        return self.healthy

    async def wait_until_idle(self, *, timeout):
        self.calls.append("idle")

    async def recover_expert_cache(self, *, minimum_restore_ratio, timeout):
        self.calls.append("restore")
        if self.restore_error is not None:
            raise self.restore_error
        if self.fail_restore:
            raise RuntimeError("restore failed")
        return {
            "service": "strata",
            "vram": {
                "expert_cache_mib": 7200,
                "expert_cache_full_mib": 8000,
            },
        }


class FakeGate:
    def __init__(self, *, open_fails=False, open_in_flight=0, open_waiters=0):
        self.accepting = False
        self.in_flight = 0
        self.waiters = 0
        self.open_fails = open_fails
        self.open_in_flight = open_in_flight
        self.open_waiters = open_waiters
        self.calls = []

    async def close_and_drain(self, *, timeout):
        self.calls.append("close")
        self.accepting = False

    async def read_health(self):
        self.calls.append("health")
        return {
            "ok": True,
            "accepting_generations": self.accepting,
            "in_flight": self.in_flight,
            "waiters": self.waiters,
        }

    async def open(self):
        self.calls.append("open")
        if self.open_fails:
            raise RuntimeError("open failed")
        self.accepting = True
        self.in_flight = self.open_in_flight
        self.waiters = self.open_waiters


def write_fault(path, reason=None):
    payload = {"version": 1, "state": "faulted"}
    if reason:
        payload["reason"] = reason
    path.write_text(json.dumps(payload), encoding="utf-8")


def recover(tmp_path, state_path, monkeypatch, *, strata=None, gate=None, **kwargs):
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    return asyncio.run(
        recover_faulted_to_strata(
            lock=InterProcessLock(tmp_path / "gpu.lock"),
            state_path=state_path,
            strata=strata or FakeStrata(),
            comfyui_url="http://127.0.0.1:8188",
            proxy_gate=gate or FakeGate(),
            **kwargs,
        )
    )


def test_recovery_restores_then_opens_gate(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    strata = FakeStrata()
    gate = FakeGate()

    result = recover(tmp_path, state_path, monkeypatch, strata=strata, gate=gate)

    assert result["state"] == "strata_active"
    assert result["expert_cache_mib"] == 7200
    assert result["expert_cache_full_mib"] == 8000
    assert strata.calls == ["health", "restore", "health"]
    assert gate.calls == ["close", "health", "open", "health"]
    assert gate.accepting is True
    assert json.loads(state_path.read_text())["state"] == "strata_active"


def test_recovery_allows_requests_to_enter_immediately_after_gate_opens(
    tmp_path, monkeypatch
):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    gate = FakeGate(open_in_flight=1, open_waiters=2)

    result = recover(tmp_path, state_path, monkeypatch, gate=gate)

    assert result["state"] == "strata_active"
    assert gate.accepting is True
    assert gate.in_flight == 1
    assert gate.waiters == 2
    assert json.loads(state_path.read_text())["state"] == "strata_active"


@pytest.mark.parametrize(
    ("accepting", "in_flight", "waiters"),
    [
        (False, 0, 0),
        (True, -1, 0),
        (True, 0, -1),
        (True, True, 0),
        (True, 0, False),
    ],
)
def test_recovery_rejects_invalid_open_gate_health(
    tmp_path, monkeypatch, accepting, in_flight, waiters
):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    gate = FakeGate()

    async def invalid_open():
        gate.calls.append("open")
        gate.accepting = accepting
        gate.in_flight = in_flight
        gate.waiters = waiters

    gate.open = invalid_open

    with pytest.raises(RecoveryError, match="open state could not be verified"):
        recover(tmp_path, state_path, monkeypatch, gate=gate)

    assert gate.accepting is False
    assert json.loads(state_path.read_text())["state"] == "faulted"


def test_recovery_refuses_non_faulted_journal(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"version": 1, "state": "strata_active"}))
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )

    with pytest.raises(RecoveryError, match="only from"):
        asyncio.run(
            recover_faulted_to_strata(
                lock=InterProcessLock(tmp_path / "gpu.lock"),
                state_path=state_path,
                strata=FakeStrata(),
                comfyui_url="http://127.0.0.1:8188",
                proxy_gate=FakeGate(),
            )
        )


def test_recovery_refuses_open_or_busy_gate(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    gate = FakeGate()
    gate.waiters = 1
    strata = FakeStrata()

    with pytest.raises(RecoveryError, match="closed and drained"):
        recover(tmp_path, state_path, monkeypatch, strata=strata, gate=gate)
    assert strata.calls == []


def test_recovery_failure_keeps_journal_faulted_and_gate_closed(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    gate = FakeGate()

    with pytest.raises(RuntimeError, match="restore failed"):
        recover(
            tmp_path, state_path, monkeypatch,
            strata=FakeStrata(fail_restore=True), gate=gate
        )
    assert json.loads(state_path.read_text())["state"] == "faulted"
    assert gate.accepting is False


def test_gate_open_failure_refaults_journal(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    gate = FakeGate(open_fails=True)

    with pytest.raises(RuntimeError, match="open failed"):
        recover(tmp_path, state_path, monkeypatch, gate=gate)
    assert json.loads(state_path.read_text())["state"] == "faulted"
    assert gate.accepting is False


def test_recovery_refuses_cache_residency_failure_without_manual_reload(
    tmp_path, monkeypatch
):
    state_path = tmp_path / "state.json"
    reason = (
        "ComfyUI session start failed: StrataAdapterError: "
        "STRATA_CACHE_STATE_UNTRUSTED: the driver refused to release an expert-cache segment"
    )
    write_fault(state_path, reason=reason)
    strata = FakeStrata()
    gate = FakeGate()

    with pytest.raises(RecoveryError, match="unload and load the model"):
        recover(tmp_path, state_path, monkeypatch, strata=strata, gate=gate)

    assert gate.calls == ["close", "health"]
    assert gate.accepting is False
    assert strata.calls == ["idle"]
    assert json.loads(state_path.read_text())["state"] == "faulted"


def test_recovery_after_manual_engine_reload_requires_explicit_flag(
    tmp_path, monkeypatch
):
    state_path = tmp_path / "state.json"
    reason = (
        "ComfyUI session start failed: StrataAdapterError: "
        "STRATA_CACHE_STATE_UNTRUSTED: VRAM: refilling the cache failed"
    )
    write_fault(state_path, reason=reason)
    strata = FakeStrata()
    gate = FakeGate()

    result = recover(
        tmp_path, state_path, monkeypatch, strata=strata, gate=gate,
        engine_reloaded=True
    )

    assert result["state"] == "strata_active"
    assert strata.calls == ["health", "restore", "health"]
    assert gate.accepting is True


def test_recovery_persists_cache_reload_marker_if_recovery_hits_same_failure(
    tmp_path, monkeypatch
):
    state_path = tmp_path / "state.json"
    write_fault(state_path, reason="previous unrelated timeout")
    strata = FakeStrata(
        restore_error=RuntimeError(
            "STRATA_CACHE_STATE_UNTRUSTED: refilling the cache failed"
        )
    )

    with pytest.raises(RuntimeError, match="STRATA_CACHE_STATE_UNTRUSTED"):
        recover(tmp_path, state_path, monkeypatch, strata=strata, gate=FakeGate())

    journal = json.loads(state_path.read_text(encoding="utf-8"))
    assert journal["state"] == "faulted"
    assert "STRATA_CACHE_STATE_UNTRUSTED" in journal["reason"]

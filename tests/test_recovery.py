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
        return {"expert_cache_mib": 7200, "expert_cache_full_mib": 8000}


class FakeGate:
    def __init__(self, *, open_fails=False):
        self.accepting = False
        self.in_flight = 0
        self.waiters = 0
        self.open_fails = open_fails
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


def write_fault(path, reason=None):
    payload = {"version": 1, "state": "faulted"}
    if reason:
        payload["reason"] = reason
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_recovery_restores_then_opens_gate(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    strata = FakeStrata()
    gate = FakeGate()

    result = asyncio.run(
        recover_faulted_to_strata(
            lock=InterProcessLock(tmp_path / "gpu.lock"),
            state_path=state_path,
            strata=strata,
            comfyui_url="http://127.0.0.1:8188",
            proxy_gate=gate,
        )
    )

    assert result["state"] == "strata_active"
    assert strata.calls == ["health", "restore", "health"]
    assert gate.calls == ["close", "health", "open", "health"]
    assert gate.accepting is True
    assert json.loads(state_path.read_text())["state"] == "strata_active"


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
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    gate = FakeGate()
    gate.waiters = 1
    strata = FakeStrata()

    with pytest.raises(RecoveryError, match="closed and drained"):
        asyncio.run(
            recover_faulted_to_strata(
                lock=InterProcessLock(tmp_path / "gpu.lock"),
                state_path=state_path,
                strata=strata,
                comfyui_url="http://127.0.0.1:8188",
                proxy_gate=gate,
            )
        )
    assert strata.calls == []


def test_recovery_failure_keeps_journal_faulted_and_gate_closed(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    gate = FakeGate()

    with pytest.raises(RuntimeError, match="restore failed"):
        asyncio.run(
            recover_faulted_to_strata(
                lock=InterProcessLock(tmp_path / "gpu.lock"),
                state_path=state_path,
                strata=FakeStrata(fail_restore=True),
                comfyui_url="http://127.0.0.1:8188",
                proxy_gate=gate,
            )
        )
    assert json.loads(state_path.read_text())["state"] == "faulted"
    assert gate.accepting is False


def test_gate_open_failure_refaults_journal(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    write_fault(state_path)
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    gate = FakeGate(open_fails=True)

    with pytest.raises(RuntimeError, match="open failed"):
        asyncio.run(
            recover_faulted_to_strata(
                lock=InterProcessLock(tmp_path / "gpu.lock"),
                state_path=state_path,
                strata=FakeStrata(),
                comfyui_url="http://127.0.0.1:8188",
                proxy_gate=gate,
            )
        )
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
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    strata = FakeStrata()
    gate = FakeGate()

    with pytest.raises(RecoveryError, match="unload and load the model"):
        asyncio.run(
            recover_faulted_to_strata(
                lock=InterProcessLock(tmp_path / "gpu.lock"),
                state_path=state_path,
                strata=strata,
                comfyui_url="http://127.0.0.1:8188",
                proxy_gate=gate,
            )
        )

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
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    strata = FakeStrata()
    gate = FakeGate()

    result = asyncio.run(
        recover_faulted_to_strata(
            lock=InterProcessLock(tmp_path / "gpu.lock"),
            state_path=state_path,
            strata=strata,
            comfyui_url="http://127.0.0.1:8188",
            proxy_gate=gate,
            engine_reloaded=True,
        )
    )

    assert result["state"] == "strata_active"
    assert strata.calls == ["health", "restore", "health"]
    assert gate.accepting is True


def test_recovery_persists_cache_reload_marker_if_recovery_hits_same_failure(
    tmp_path, monkeypatch
):
    state_path = tmp_path / "state.json"
    write_fault(state_path, reason="previous unrelated timeout")
    monkeypatch.setattr(
        "gpu_seatbelt.recovery._require_comfyui_stopped", lambda *_: None
    )
    strata = FakeStrata(
        restore_error=RuntimeError(
            "STRATA_CACHE_STATE_UNTRUSTED: refilling the cache failed"
        )
    )

    with pytest.raises(RuntimeError, match="STRATA_CACHE_STATE_UNTRUSTED"):
        asyncio.run(
            recover_faulted_to_strata(
                lock=InterProcessLock(tmp_path / "gpu.lock"),
                state_path=state_path,
                strata=strata,
                comfyui_url="http://127.0.0.1:8188",
                proxy_gate=FakeGate(),
            )
        )

    journal = json.loads(state_path.read_text(encoding="utf-8"))
    assert journal["state"] == "faulted"
    assert "STRATA_CACHE_STATE_UNTRUSTED" in journal["reason"]

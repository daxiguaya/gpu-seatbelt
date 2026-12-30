from __future__ import annotations

import asyncio

import pytest

from gpu_seatbelt.coordinator import HandoffCoordinator, HandoffFailed, HandoffSteps
from gpu_seatbelt.gate import StrataRequestGate
from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.state import SeatState


def make_step(result: bool = True):
    async def step() -> bool:
        return result
    return step


def test_handoff_runs_in_verified_order(tmp_path) -> None:
    calls: list[str] = []

    def named(name: str):
        async def step() -> bool:
            calls.append(name)
            return True
        return step

    steps = HandoffSteps(
        drain_strata=named("drain_strata"),
        yield_strata=named("yield_strata"),
        verify_comfyui_ready=named("verify_comfyui"),
        drain_comfyui=named("drain_comfyui"),
        release_comfyui=named("release_comfyui"),
        restore_strata=named("restore_strata"),
        verify_strata_ready=named("verify_strata"),
    )
    async def workload() -> bool:
        calls.append("workload")
        return True

    coordinator = HandoffCoordinator(InterProcessLock(tmp_path / "gpu.lock"), steps, StrataRequestGate())
    asyncio.run(coordinator.run_comfyui_window(workload))
    assert calls == [
        "drain_strata", "yield_strata", "verify_comfyui", "workload",
        "drain_comfyui", "release_comfyui", "restore_strata", "verify_strata",
    ]
    assert coordinator.machine.state is SeatState.STRATA_ACTIVE


def test_failed_release_faults_closed(tmp_path) -> None:
    steps = HandoffSteps(
        drain_strata=make_step(),
        yield_strata=make_step(),
        verify_comfyui_ready=make_step(),
        drain_comfyui=make_step(),
        release_comfyui=make_step(False),
        restore_strata=make_step(),
        verify_strata_ready=make_step(),
    )
    coordinator = HandoffCoordinator(InterProcessLock(tmp_path / "gpu.lock"), steps, StrataRequestGate())
    with pytest.raises(HandoffFailed):
        asyncio.run(coordinator.run_comfyui_window(make_step()))
    assert coordinator.machine.state is SeatState.FAULTED

def test_fault_is_persisted_and_blocks_new_coordinator(tmp_path) -> None:
    lock_path = tmp_path / "gpu.lock"
    steps = HandoffSteps(
        drain_strata=make_step(),
        yield_strata=make_step(),
        verify_comfyui_ready=make_step(),
        drain_comfyui=make_step(),
        release_comfyui=make_step(False),
        restore_strata=make_step(),
        verify_strata_ready=make_step(),
    )
    first = HandoffCoordinator(InterProcessLock(lock_path), steps, StrataRequestGate())
    with pytest.raises(HandoffFailed):
        asyncio.run(first.run_comfyui_window(make_step()))
    assert first.state_path.exists()

    second_gate = StrataRequestGate()
    second = HandoffCoordinator(InterProcessLock(lock_path), steps, second_gate)
    assert second.machine.state is SeatState.FAULTED
    assert second_gate.accepting is False
    with pytest.raises(HandoffFailed):
        asyncio.run(second.run_comfyui_window(make_step()))


def test_workload_exception_restores_strata_before_propagating(tmp_path) -> None:
    gate = StrataRequestGate()
    steps = HandoffSteps(
        drain_strata=make_step(),
        yield_strata=make_step(),
        verify_comfyui_ready=make_step(),
        drain_comfyui=make_step(),
        release_comfyui=make_step(),
        restore_strata=make_step(),
        verify_strata_ready=make_step(),
    )
    coordinator = HandoffCoordinator(
        InterProcessLock(tmp_path / "gpu.lock"), steps, gate
    )

    async def workload() -> bool:
        raise ValueError("simulated ComfyUI execution failure")

    with pytest.raises(ValueError, match="simulated ComfyUI"):
        asyncio.run(coordinator.run_comfyui_window(workload))
    assert coordinator.machine.state is SeatState.STRATA_ACTIVE
    assert gate.accepting is True


def test_gate_open_failure_is_reclosed_and_faulted(tmp_path) -> None:
    class UncertainOpenGate(StrataRequestGate):
        async def open(self) -> None:
            await super().open()
            raise RuntimeError("open acknowledgement lost")

    gate = UncertainOpenGate()
    steps = HandoffSteps(
        drain_strata=make_step(),
        yield_strata=make_step(),
        verify_comfyui_ready=make_step(),
        drain_comfyui=make_step(),
        release_comfyui=make_step(),
        restore_strata=make_step(),
        verify_strata_ready=make_step(),
    )
    coordinator = HandoffCoordinator(
        InterProcessLock(tmp_path / "gpu.lock"), steps, gate
    )
    with pytest.raises(HandoffFailed):
        asyncio.run(coordinator.run_comfyui_window(make_step()))
    assert coordinator.machine.state is SeatState.FAULTED
    assert gate.accepting is False


def test_split_session_holds_locks_until_explicit_end(tmp_path) -> None:
    gate = StrataRequestGate()
    calls: list[str] = []

    def named(name: str):
        async def step() -> bool:
            calls.append(name)
            return True
        return step

    steps = HandoffSteps(
        drain_strata=named("drain_strata"),
        yield_strata=named("yield_strata"),
        verify_comfyui_ready=named("verify_comfyui"),
        drain_comfyui=named("drain_comfyui"),
        release_comfyui=named("release_comfyui"),
        restore_strata=named("restore_strata"),
        verify_strata_ready=named("verify_strata"),
    )
    coordinator = HandoffCoordinator(InterProcessLock(tmp_path / "gpu.lock"), steps, gate)

    async def run() -> None:
        await coordinator.begin_comfyui_session()
        assert coordinator.machine.state is SeatState.COMFYUI_ACTIVE
        assert gate.accepting is False
        assert coordinator.lock._file is not None
        await coordinator.end_comfyui_session()
        assert coordinator.machine.state is SeatState.STRATA_ACTIVE
        assert gate.accepting is True
        assert coordinator.lock._file is None

    asyncio.run(run())
    assert calls == [
        "drain_strata", "yield_strata", "verify_comfyui",
        "drain_comfyui", "release_comfyui", "restore_strata", "verify_strata",
    ]

def test_start_journal_failure_still_releases_both_locks(tmp_path, monkeypatch) -> None:
    gate = StrataRequestGate()
    coordinator = HandoffCoordinator(
        InterProcessLock(tmp_path / "gpu.lock"),
        HandoffSteps(
            drain_strata=make_step(),
            yield_strata=make_step(),
            verify_comfyui_ready=make_step(),
            drain_comfyui=make_step(),
            release_comfyui=make_step(),
            restore_strata=make_step(),
            verify_strata_ready=make_step(),
        ),
        gate,
    )

    def fail_persist() -> None:
        raise OSError("simulated state journal disk failure")

    monkeypatch.setattr(coordinator, "_persist_state", fail_persist)

    async def run() -> None:
        with pytest.raises(OSError, match="journal disk failure"):
            await coordinator.begin_comfyui_session()
        assert coordinator._async_lock.locked() is False
        assert coordinator._process_lock_acquired is False
        assert coordinator.lock._file is None
        assert gate.accepting is False

    asyncio.run(run())


def test_abort_journal_failure_still_releases_both_locks(tmp_path, monkeypatch) -> None:
    gate = StrataRequestGate()
    coordinator = HandoffCoordinator(
        InterProcessLock(tmp_path / "gpu.lock"),
        HandoffSteps(
            drain_strata=make_step(),
            yield_strata=make_step(),
            verify_comfyui_ready=make_step(),
            drain_comfyui=make_step(),
            release_comfyui=make_step(),
            restore_strata=make_step(),
            verify_strata_ready=make_step(),
        ),
        gate,
    )

    async def run() -> None:
        await coordinator.begin_comfyui_session()

        def fail_persist() -> None:
            raise OSError("simulated state journal disk failure")

        monkeypatch.setattr(coordinator, "_persist_state", fail_persist)
        with pytest.raises(OSError, match="journal disk failure"):
            await coordinator.abort_comfyui_session("simulated executor failure")
        assert coordinator._async_lock.locked() is False
        assert coordinator._process_lock_acquired is False
        assert coordinator.lock._file is None
        assert gate.accepting is False

    asyncio.run(run())



def test_fault_journal_preserves_strata_cache_recovery_marker(tmp_path) -> None:
    import json

    async def fail_yield() -> bool:
        raise RuntimeError(
            "STRATA_CACHE_STATE_UNTRUSTED: the driver refused to release an expert-cache segment"
        )

    coordinator = HandoffCoordinator(
        InterProcessLock(tmp_path / "gpu.lock"),
        HandoffSteps(
            drain_strata=make_step(),
            yield_strata=fail_yield,
            verify_comfyui_ready=make_step(),
            drain_comfyui=make_step(),
            release_comfyui=make_step(),
            restore_strata=make_step(),
            verify_strata_ready=make_step(),
        ),
        StrataRequestGate(),
    )

    with pytest.raises(HandoffFailed):
        asyncio.run(coordinator.begin_comfyui_session())

    journal = json.loads(coordinator.state_path.read_text(encoding="utf-8"))
    assert journal["state"] == "faulted"
    assert "STRATA_CACHE_STATE_UNTRUSTED" in journal["reason"]

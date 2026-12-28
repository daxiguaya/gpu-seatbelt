from __future__ import annotations

import pytest

from gpu_seatbelt.state import InvalidTransition, SeatState, SeatStateMachine


def test_complete_handoff_cycle() -> None:
    machine = SeatStateMachine()
    sequence = [
        SeatState.STRATA_DRAINING,
        SeatState.STRATA_YIELDING,
        SeatState.COMFYUI_ACTIVE,
        SeatState.COMFYUI_DRAINING,
        SeatState.COMFYUI_RELEASING,
        SeatState.STRATA_RESTORING,
        SeatState.STRATA_ACTIVE,
    ]
    for state in sequence:
        machine.transition(state, f"test transition to {state.value}")
    assert machine.state is SeatState.STRATA_ACTIVE
    assert len(machine.events) == len(sequence)
    assert [event.sequence for event in machine.events] == list(range(1, 8))


def test_cannot_skip_yield_verification_phase() -> None:
    machine = SeatStateMachine()
    with pytest.raises(InvalidTransition):
        machine.transition(SeatState.COMFYUI_ACTIVE, "skip Strata yield")


def test_fault_blocks_normal_transitions() -> None:
    machine = SeatStateMachine()
    machine.fault("test fault")
    assert machine.state is SeatState.FAULTED
    with pytest.raises(InvalidTransition):
        machine.transition(SeatState.STRATA_ACTIVE, "resume without recovery")


def test_fault_recovery_requires_external_verification() -> None:
    machine = SeatStateMachine()
    machine.fault("simulated uncertain ownership")
    with pytest.raises(InvalidTransition):
        machine.recover_to_strata(verified=False, reason="not verified")
    machine.recover_to_strata(verified=True, reason="operator verified safe state")
    assert machine.state is SeatState.STRATA_ACTIVE


def test_transition_requires_reason() -> None:
    machine = SeatStateMachine()
    with pytest.raises(ValueError):
        machine.transition(SeatState.STRATA_DRAINING, " ")

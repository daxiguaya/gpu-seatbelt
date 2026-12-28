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
        requires_verification = state in {
            SeatState.COMFYUI_ACTIVE,
            SeatState.STRATA_RESTORING,
            SeatState.STRATA_ACTIVE,
        }
        machine.transition(
            state,
            f"test transition to {state.value}",
            verified=requires_verification,
        )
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


def test_gpu_ownership_boundary_requires_verification() -> None:
    machine = SeatStateMachine()
    machine.transition(SeatState.STRATA_DRAINING, "drain")
    machine.transition(SeatState.STRATA_YIELDING, "yield")
    with pytest.raises(InvalidTransition):
        machine.transition(SeatState.COMFYUI_ACTIVE, "not verified")
    machine.transition(SeatState.COMFYUI_ACTIVE, "verified yield", verified=True)


def test_transition_requires_reason() -> None:
    machine = SeatStateMachine()
    with pytest.raises(ValueError):
        machine.transition(SeatState.STRATA_DRAINING, " ")



def test_state_machine_can_start_from_persisted_state() -> None:
    machine = SeatStateMachine(SeatState.FAULTED)
    assert machine.state is SeatState.FAULTED

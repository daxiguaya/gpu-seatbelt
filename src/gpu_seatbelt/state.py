"""Pure, thread-safe GPU ownership state machine.

This module performs no I/O and cannot change Strata or ComfyUI state.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import StrEnum


class SeatState(StrEnum):
    STRATA_ACTIVE = "strata_active"
    STRATA_DRAINING = "strata_draining"
    STRATA_YIELDING = "strata_yielding"
    COMFYUI_ACTIVE = "comfyui_active"
    COMFYUI_DRAINING = "comfyui_draining"
    COMFYUI_RELEASING = "comfyui_releasing"
    STRATA_RESTORING = "strata_restoring"
    FAULTED = "faulted"


_ALLOWED: dict[SeatState, set[SeatState]] = {
    SeatState.STRATA_ACTIVE: {SeatState.STRATA_DRAINING, SeatState.FAULTED},
    SeatState.STRATA_DRAINING: {SeatState.STRATA_YIELDING, SeatState.FAULTED},
    SeatState.STRATA_YIELDING: {SeatState.COMFYUI_ACTIVE, SeatState.FAULTED},
    SeatState.COMFYUI_ACTIVE: {SeatState.COMFYUI_DRAINING, SeatState.FAULTED},
    SeatState.COMFYUI_DRAINING: {SeatState.COMFYUI_RELEASING, SeatState.FAULTED},
    SeatState.COMFYUI_RELEASING: {SeatState.STRATA_RESTORING, SeatState.FAULTED},
    SeatState.STRATA_RESTORING: {SeatState.STRATA_ACTIVE, SeatState.FAULTED},
    SeatState.FAULTED: set(),
}


@dataclass(frozen=True, slots=True)
class StateEvent:
    sequence: int
    previous: SeatState
    current: SeatState
    reason: str
    monotonic_time: float


class InvalidTransition(RuntimeError):
    """Raised when a requested ownership transition is not permitted."""


class SeatStateMachine:
    """In-memory state machine; persistence and cross-process locking are separate layers."""

    def __init__(self, initial_state: SeatState = SeatState.STRATA_ACTIVE) -> None:
        self._state = initial_state
        self._events: list[StateEvent] = []
        self._lock = threading.RLock()

    @property
    def state(self) -> SeatState:
        with self._lock:
            return self._state

    @property
    def events(self) -> tuple[StateEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def transition(self, target: SeatState, reason: str, *, verified: bool = False) -> StateEvent:
        if not reason.strip():
            raise ValueError("reason must not be empty")
        with self._lock:
            if target not in _ALLOWED[self._state]:
                raise InvalidTransition(f"{self._state.value} -> {target.value} is not allowed")
            verification_edges = {
                (SeatState.STRATA_YIELDING, SeatState.COMFYUI_ACTIVE),
                (SeatState.COMFYUI_RELEASING, SeatState.STRATA_RESTORING),
                (SeatState.STRATA_RESTORING, SeatState.STRATA_ACTIVE),
            }
            if (self._state, target) in verification_edges and not verified:
                raise InvalidTransition(
                    f"{self._state.value} -> {target.value} requires verified=True"
                )
            return self._record(target, reason)

    def fault(self, reason: str) -> StateEvent:
        """Move any non-faulted state to FAULTED."""
        if not reason.strip():
            raise ValueError("reason must not be empty")
        with self._lock:
            if self._state is SeatState.FAULTED:
                raise InvalidTransition("state machine is already faulted")
            return self._record(SeatState.FAULTED, reason)

    def recover_to_strata(self, *, verified: bool, reason: str) -> StateEvent:
        """Explicit recovery is allowed only after external verification."""
        if not reason.strip():
            raise ValueError("reason must not be empty")
        with self._lock:
            if self._state is not SeatState.FAULTED:
                raise InvalidTransition("recovery is only valid from FAULTED")
            if not verified:
                raise InvalidTransition("recovery requires verified Strata-safe state")
            return self._record(SeatState.STRATA_ACTIVE, reason)

    def _record(self, target: SeatState, reason: str) -> StateEvent:
        event = StateEvent(
            sequence=len(self._events) + 1,
            previous=self._state,
            current=target,
            reason=reason,
            monotonic_time=time.monotonic(),
        )
        self._state = target
        self._events.append(event)
        return event

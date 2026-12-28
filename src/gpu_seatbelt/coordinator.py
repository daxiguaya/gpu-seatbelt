"""Injectable handoff orchestration; no network calls are made by this module."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gpu_seatbelt.gate import RequestGate
from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.state import SeatState, SeatStateMachine


AsyncStep = Callable[[], Awaitable[bool]]
AsyncWorkload = Callable[[], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class HandoffSteps:
    """Verified adapter operations supplied by the runtime layer."""

    drain_strata: AsyncStep
    yield_strata: AsyncStep
    verify_comfyui_ready: AsyncStep
    drain_comfyui: AsyncStep
    release_comfyui: AsyncStep
    restore_strata: AsyncStep
    verify_strata_ready: AsyncStep


class HandoffFailed(RuntimeError):
    """Raised when any handoff step fails or cannot be verified."""


class HandoffCoordinator:
    """Serializes handoffs across processes and faults closed on uncertainty."""

    def __init__(
        self,
        lock: InterProcessLock,
        steps: HandoffSteps,
        request_gate: RequestGate,
        *,
        lock_timeout: float = 0.0,
        gate_drain_timeout: float = 120.0,
        state_path: str | Path | None = None,
    ) -> None:
        self.lock = lock
        self.steps = steps
        self.request_gate = request_gate
        self.gate_drain_timeout = gate_drain_timeout
        self.lock_timeout = lock_timeout
        self.state_path = Path(state_path) if state_path else lock.path.with_name(
            lock.path.name + ".state.json"
        )
        initial_state = self._read_persisted_state()
        self.machine = SeatStateMachine(initial_state)
        if initial_state is not SeatState.STRATA_ACTIVE:
            self.request_gate.close_now()
        self._async_lock = asyncio.Lock()

    async def run_comfyui_window(self, workload: AsyncWorkload) -> None:
        """Yield GPU, run one workload, release ComfyUI, then restore Strata.

        The caller must only invoke this after its request gate has prevented
        new Strata generations. Every adapter step must return True only after
        its external postcondition has been independently verified.
        """
        async with self._async_lock:
            acquire_task = asyncio.create_task(
                asyncio.to_thread(self.lock.acquire, self.lock_timeout)
            )
            try:
                await asyncio.shield(acquire_task)
            except asyncio.CancelledError:
                try:
                    await acquire_task
                except TimeoutError:
                    pass
                else:
                    self.lock.release()
                raise
            try:
                self.machine = SeatStateMachine(self._read_persisted_state())
                if self.machine.state is not SeatState.STRATA_ACTIVE:
                    await self.request_gate.close_and_drain(timeout=self.gate_drain_timeout)
                    raise HandoffFailed("persisted GPU ownership is faulted; manual recovery required")
                self._persist_state()
                await self._handoff(workload)
            finally:
                self.lock.release()

    async def _handoff(self, workload: AsyncWorkload) -> None:
        workload_error: BaseException | None = None
        try:
            self._transition(SeatState.STRATA_DRAINING, "block new work and drain Strata")
            await self.request_gate.close_and_drain(timeout=self.gate_drain_timeout)
            await self._require(self.steps.drain_strata, "Strata did not drain")
            self._transition(SeatState.STRATA_YIELDING, "release Strata expert cache")
            await self._require(self.steps.yield_strata, "Strata yield was not verified")
            await self._require(
                self.steps.verify_comfyui_ready, "ComfyUI GPU readiness was not verified"
            )
            self._transition(
                SeatState.COMFYUI_ACTIVE, "verified GPU handoff to ComfyUI", verified=True
            )
            try:
                await workload()
            except asyncio.CancelledError as exc:
                # The executor has unwound its finally block; complete GPU cleanup.
                workload_error = exc
            except Exception as exc:  # noqa: BLE001
                # Still free models and restore Strata before propagating.
                workload_error = exc
            self._transition(SeatState.COMFYUI_DRAINING, "stop accepting ComfyUI work")
            await self._require(self.steps.drain_comfyui, "ComfyUI queues did not drain")
            self._transition(SeatState.COMFYUI_RELEASING, "unload ComfyUI models")
            await self._require(self.steps.release_comfyui, "ComfyUI release was not verified")
            self._transition(
                SeatState.STRATA_RESTORING, "restore Strata expert cache", verified=True
            )
            await self._require(self.steps.restore_strata, "Strata restore request failed")
            await self._require(
                self.steps.verify_strata_ready, "Strata readiness was not verified"
            )
            self._transition(
                SeatState.STRATA_ACTIVE, "verified Strata GPU ownership restored", verified=True
            )
            await self.request_gate.open()
        except asyncio.CancelledError:
            if self.machine.state is not SeatState.FAULTED:
                self.machine.fault("handoff cancelled; GPU ownership is uncertain")
                self._persist_state()
            await self._close_gate_best_effort()
            raise
        except Exception as exc:
            if self.machine.state is not SeatState.FAULTED:
                self.machine.fault(f"handoff aborted: {type(exc).__name__}: {exc}")
                self._persist_state()
            await self._close_gate_best_effort()
            raise HandoffFailed(f"GPU handoff faulted in {self.machine.state.value}") from exc
        if workload_error is not None:
            raise workload_error

    @staticmethod
    async def _require(step: AsyncStep, message: str) -> None:
        if not await step():
            raise HandoffFailed(message)

    def mark_faulted(self, reason: str) -> None:
        if self.machine.state is not SeatState.FAULTED:
            self.machine.fault(reason)
        self._persist_state()

    async def _close_gate_best_effort(self) -> None:
        try:
            await self.request_gate.close_and_drain(timeout=self.gate_drain_timeout)
        except Exception:  # noqa: BLE001
            # The durable FAULTED journal keeps restarts closed if the control
            # endpoint itself is unavailable during this recovery attempt.
            return

    def persist_stable_state(self) -> None:
        if self.machine.state is not SeatState.STRATA_ACTIVE:
            raise HandoffFailed("cannot persist stable ownership while coordinator is not active")
        self._persist_state()

    def _transition(self, target: SeatState, reason: str, *, verified: bool = False) -> None:
        self.machine.transition(target, reason, verified=verified)
        self._persist_state()

    def _read_persisted_state(self) -> SeatState:
        if not self.state_path.exists():
            return SeatState.STRATA_ACTIVE
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return SeatState.FAULTED
            if payload.get("version") != 1:
                raise ValueError("unsupported state file version")
            state = SeatState(payload["state"])
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return SeatState.FAULTED
        # A prior process that stopped outside the stable state is not proof
        # that either engine currently owns the GPU safely.
        return state if state is SeatState.STRATA_ACTIVE else SeatState.FAULTED

    def _persist_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "state": self.machine.state.value},
            ensure_ascii=False,
            sort_keys=True,
        )
        descriptor, temporary = tempfile.mkstemp(
            prefix=self.state_path.name + ".", suffix=".tmp", dir=self.state_path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(payload + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

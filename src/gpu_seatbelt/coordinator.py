"""Injectable handoff orchestration; no network calls are made by this module."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.state import SeatState, SeatStateMachine


AsyncStep = Callable[[], Awaitable[bool]]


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
        *,
        lock_timeout: float = 0.0,
    ) -> None:
        self.lock = lock
        self.steps = steps
        self.lock_timeout = lock_timeout
        self.machine = SeatStateMachine()
        self._async_lock = asyncio.Lock()

    async def run_comfyui_window(self, workload: AsyncStep) -> None:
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
                await self._handoff(workload)
            finally:
                self.lock.release()

    async def _handoff(self, workload: AsyncStep) -> None:
        try:
            self.machine.transition(SeatState.STRATA_DRAINING, "block new work and drain Strata")
            await self._require(self.steps.drain_strata, "Strata did not drain")
            self.machine.transition(SeatState.STRATA_YIELDING, "release Strata expert cache")
            await self._require(self.steps.yield_strata, "Strata yield was not verified")
            await self._require(
                self.steps.verify_comfyui_ready, "ComfyUI GPU readiness was not verified"
            )
            self.machine.transition(
                SeatState.COMFYUI_ACTIVE, "verified GPU handoff to ComfyUI", verified=True
            )
            await self._require(workload, "ComfyUI workload failed")
            self.machine.transition(SeatState.COMFYUI_DRAINING, "stop accepting ComfyUI work")
            await self._require(self.steps.drain_comfyui, "ComfyUI queues did not drain")
            self.machine.transition(SeatState.COMFYUI_RELEASING, "unload ComfyUI models")
            await self._require(self.steps.release_comfyui, "ComfyUI release was not verified")
            self.machine.transition(
                SeatState.STRATA_RESTORING, "restore Strata expert cache", verified=True
            )
            await self._require(self.steps.restore_strata, "Strata restore request failed")
            await self._require(
                self.steps.verify_strata_ready, "Strata readiness was not verified"
            )
            self.machine.transition(
                SeatState.STRATA_ACTIVE, "verified Strata GPU ownership restored", verified=True
            )
        except BaseException as exc:
            if self.machine.state is not SeatState.FAULTED:
                self.machine.fault(f"handoff aborted: {type(exc).__name__}: {exc}")
            raise HandoffFailed(f"GPU handoff faulted in {self.machine.state.value}") from exc

    @staticmethod
    async def _require(step: AsyncStep, message: str) -> None:
        if not await step():
            raise HandoffFailed(message)

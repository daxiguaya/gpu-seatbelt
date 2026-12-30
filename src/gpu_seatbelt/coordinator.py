"""Fail-closed GPU ownership coordinator with split ComfyUI sessions."""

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
    """Owns the GPU from before the first ComfyUI task until its queue drains.

    begin_comfyui_session() and end_comfyui_session() intentionally split the
    ownership window. ComfyUI must be allowed to return from run_prompt so its
    worker can process the asynchronous /free flag before Strata is restored.
    """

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
        self._session_active = False
        self._process_lock_acquired = False

    async def begin_comfyui_session(self) -> None:
        """Close Strata admission, drain it, yield cache, and grant ComfyUI."""
        await self._async_lock.acquire()
        try:
            await self._acquire_process_lock()
        except asyncio.CancelledError:
            self._async_lock.release()
            raise
        except Exception as exc:
            self._async_lock.release()
            raise HandoffFailed("another process owns the GPU handoff lock") from exc

        self._process_lock_acquired = True
        try:
            self.machine = SeatStateMachine(self._read_persisted_state())
            if self.machine.state is not SeatState.STRATA_ACTIVE:
                await self.request_gate.close_and_drain(timeout=self.gate_drain_timeout)
                raise HandoffFailed("persisted GPU ownership is faulted; manual recovery required")

            self._persist_state()
            self._transition(SeatState.STRATA_DRAINING, "close Strata generation admission")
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
            self._session_active = True
        except asyncio.CancelledError:
            try:
                await self._fault_and_close("ComfyUI session start cancelled")
            finally:
                self._release_session_locks()
            raise
        except Exception as exc:
            try:
                await self._fault_and_close(
                    f"ComfyUI session start failed: {type(exc).__name__}: {exc}"
                )
            finally:
                # A failed journal write must never strand the in-process or
                # OS lock. The gate is closed best-effort by _fault_and_close.
                self._release_session_locks()
            if isinstance(exc, HandoffFailed):
                raise
            raise HandoffFailed(f"GPU handoff faulted in {self.machine.state.value}") from exc

    async def _acquire_process_lock(self) -> None:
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

    async def abort_comfyui_session(self, reason: str) -> None:
        """Fault and close the session after an executor-level exception."""
        try:
            await self._fault_and_close(reason)
        finally:
            self._release_session_locks()

    async def end_comfyui_session(self) -> None:
        """Release ComfyUI only after its worker has completed queued cleanup."""
        if not self._session_active:
            raise HandoffFailed("there is no active ComfyUI GPU session")
        try:
            self._transition(SeatState.COMFYUI_DRAINING, "ComfyUI execution queue drained")
            await self._require(self.steps.drain_comfyui, "ComfyUI execution is not idle")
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
            self._session_active = False
        except asyncio.CancelledError:
            await self._fault_and_close("ComfyUI session finalization cancelled")
            raise
        except Exception as exc:
            await self._fault_and_close(
                f"ComfyUI session finalization failed: {type(exc).__name__}: {exc}"
            )
            if isinstance(exc, HandoffFailed):
                raise
            raise HandoffFailed(f"GPU handoff faulted in {self.machine.state.value}") from exc
        finally:
            self._release_session_locks()

    async def run_comfyui_window(self, workload: AsyncWorkload) -> None:
        """Convenience API for tests and non-queued workloads."""
        await self.begin_comfyui_session()
        workload_error: BaseException | None = None
        try:
            await workload()
        except asyncio.CancelledError as exc:
            workload_error = exc
        except Exception as exc:  # noqa: BLE001
            workload_error = exc
        await self.end_comfyui_session()
        if workload_error is not None:
            raise workload_error

    async def _fault_and_close(self, reason: str) -> None:
        if self.machine.state is not SeatState.FAULTED:
            self.machine.fault(reason)
        try:
            self._persist_state()
        finally:
            await self._close_gate_best_effort()
        self._session_active = False

    async def _close_gate_best_effort(self) -> None:
        try:
            await self.request_gate.close_and_drain(timeout=self.gate_drain_timeout)
        except Exception:  # noqa: BLE001
            # The durable FAULTED journal keeps restarts closed if the control
            # endpoint itself is unavailable during this recovery attempt.
            return

    def _release_session_locks(self) -> None:
        self._session_active = False
        if self._process_lock_acquired:
            self._process_lock_acquired = False
            self.lock.release()
        if self._async_lock.locked():
            self._async_lock.release()

    @staticmethod
    async def _require(step: AsyncStep, message: str) -> None:
        if not await step():
            raise HandoffFailed(message)

    def mark_faulted(self, reason: str) -> None:
        if self.machine.state is not SeatState.FAULTED:
            self.machine.fault(reason)
        self._persist_state()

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
        return state if state is SeatState.STRATA_ACTIVE else SeatState.FAULTED

    def _persist_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        journal: dict[str, Any] = {
            "version": 1,
            "state": self.machine.state.value,
        }
        if self.machine.events:
            journal["reason"] = self.machine.events[-1].reason
        payload = json.dumps(
            journal,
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

"""ComfyUI v0.49.0 queue-lifecycle Guard for shared GPU ownership."""

from __future__ import annotations

import asyncio
import logging
import inspect
from types import SimpleNamespace
from typing import Any

from gpu_seatbelt.coordinator import HandoffCoordinator

logger = logging.getLogger("gpu-seatbelt")


class ComfyUIGuard:
    """Hold ComfyUI GPU ownership across all running queue tasks.

    PromptQueue.get is paused only during the final release phase. PromptQueue
    task_done starts finalization after the last running task is removed, which
    lets ComfyUI's worker process its asynchronous /free flag without deadlock.
    """

    def __init__(self) -> None:
        self._active_workflows = 0
        self._session_active = False
        self._releasing = False
        self._queue_instance: Any | None = None
        self._release_task: asyncio.Task[None] | None = None
        self._session_start_lock = asyncio.Lock()
        self._handoff_error: str | None = None
        self._startup_complete = asyncio.Event()
        self._startup_complete.set()
        self._startup_failed = False
        self._abort_task: asyncio.Task[None] | None = None

    def begin_startup(self) -> None:
        """Hold prompt execution until runtime activation has verified ownership."""
        if self._session_active or self._active_workflows:
            raise RuntimeError("cannot restart Guard activation while workflows are active")
        self._startup_failed = False
        self._handoff_error = None
        self._releasing = False
        self._startup_complete.clear()

    def complete_startup(self) -> None:
        """Release the startup barrier only after runtime activation succeeds."""
        if self._startup_failed:
            raise RuntimeError("cannot activate a Guard whose startup has failed")
        self._startup_complete.set()

    def fail_startup(self, reason: str) -> None:
        """Wake blocked prompt tasks into a fail-closed state after bootstrap failure."""
        self._startup_failed = True
        self._handoff_error = f"GPU Seatbelt startup failed: {reason}"
        self._releasing = True
        self._startup_complete.set()

    async def execution_idle(self) -> bool:
        return self._active_workflows == 0 and self._releasing

    async def _ensure_session(self, coordinator: HandoffCoordinator) -> None:
        # ComfyUI can dequeue prompts while the custom-node activation task is
        # still running. Never start a handoff until activation has completed.
        await self._startup_complete.wait()
        if self._startup_failed:
            raise RuntimeError(self._handoff_error or "GPU Seatbelt startup failed")
        async with self._session_start_lock:
            # A fault/release latch takes precedence over an earlier active
            # session flag. Otherwise concurrent or subsequent prompt tasks
            # could continue executing after an executor-level fault.
            if self._releasing:
                raise RuntimeError("ComfyUI queue is paused for GPU release")
            if self._handoff_error is not None:
                raise RuntimeError(self._handoff_error)
            if self._session_active:
                return
            try:
                await coordinator.begin_comfyui_session()
            except asyncio.CancelledError:
                self._releasing = True
                raise
            except Exception as exc:
                self._handoff_error = (
                    f"GPU Seatbelt handoff failed: {type(exc).__name__}: {exc}"
                )
                self._releasing = True
                raise RuntimeError(self._handoff_error) from exc
            self._session_active = True

    @staticmethod
    def _failed_prompt_run(
        executor: Any,
        original_execute: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        error: Exception,
    ) -> Any:
        """Return a normal ComfyUI PromptRun marked failed without executing its graph."""
        try:
            bound = inspect.signature(original_execute).bind_partial(
                executor, *args, **kwargs
            )
            prompt_id = bound.arguments.get("prompt_id")
            extra_data = bound.arguments.get("extra_data")
        except (TypeError, ValueError):
            prompt_id = None
            extra_data = None

        client_id = (
            extra_data.get("client_id")
            if isinstance(extra_data, dict)
            else None
        )
        prompt_run_type = getattr(original_execute, "__globals__", {}).get("PromptRun")
        try:
            if callable(prompt_run_type):
                run = prompt_run_type(prompt_id, client_id)
            else:
                raise TypeError("ComfyUI PromptRun type is unavailable")
        except Exception:
            logger.exception("GPU Seatbelt could not construct ComfyUI PromptRun")
            run = SimpleNamespace(
                prompt_id=prompt_id,
                client_id=client_id,
                blocked=False,
                interrupted=False,
                last_node_id=None,
                pending_async_nodes={},
                status_messages=[],
                success=False,
                history_result={},
            )

        run.success = False
        data = {
            "prompt_id": prompt_id,
            "node_id": None,
            "node_type": None,
            "executed": [],
            "exception_message": str(error),
            "exception_type": type(error).__name__,
            "traceback": [],
            "current_inputs": {},
            "current_outputs": [],
        }
        add_message = getattr(executor, "add_message", None)
        if callable(add_message):
            try:
                add_message(run, "execution_error", data, broadcast=False)
            except Exception:
                logger.exception("GPU Seatbelt could not emit ComfyUI execution_error")
                messages = getattr(run, "status_messages", None)
                if not isinstance(messages, list):
                    messages = []
                    run.status_messages = messages
                messages.append(("execution_error", data))
        else:
            messages = getattr(run, "status_messages", None)
            if not isinstance(messages, list):
                messages = []
                run.status_messages = messages
            messages.append(("execution_error", data))
        return run

    async def _finish_session(self, coordinator: HandoffCoordinator) -> None:
        try:
            await coordinator.end_comfyui_session()
        except Exception:
            logger.exception("GPU Seatbelt could not finalize ComfyUI GPU session")
            # Keep _releasing true. The queue must remain paused on uncertainty.
            return

        self._session_active = False
        self._releasing = False
        self._release_task = None
        queue = self._queue_instance
        if queue is not None:
            queue.on_change()

    def install(
        self,
        executor_class: type,
        queue_class: type,
        coordinator: HandoffCoordinator,
    ) -> bool:
        """Patch PromptExecutor and PromptQueue once; return False if already installed."""
        if getattr(queue_class, "_gpu_seatbelt_fail_closed", False):
            raise RuntimeError(
                "ComfyUI queue is fail-closed; restart after fixing GPU Seatbelt bootstrap"
            )
        executor_installed = getattr(executor_class, "_gpu_seatbelt_guard_installed", False)
        queue_installed = getattr(queue_class, "_gpu_seatbelt_guard_installed", False)
        if executor_installed and queue_installed:
            return False
        if executor_installed or queue_installed:
            raise RuntimeError("partial GPU Seatbelt ComfyUI hook installation detected")

        original_execute = getattr(executor_class, "execute_async", None)
        original_get = getattr(queue_class, "get", None)
        original_task_done = getattr(queue_class, "task_done", None)
        if not callable(original_execute):
            raise TypeError("ComfyUI PromptExecutor.execute_async was not found")
        if not callable(original_get) or not callable(original_task_done):
            raise TypeError("ComfyUI PromptQueue get/task_done hooks were not found")

        guard = self

        async def guarded_execute_async(executor: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                await guard._ensure_session(coordinator)
            except asyncio.CancelledError:
                guard._releasing = True
                raise
            except Exception as exc:  # noqa: BLE001
                # Catch every pre-execution adapter failure at this boundary so
                # ComfyUI receives a failed PromptRun instead of losing its worker.
                # begin_comfyui_session owns faulting the coordinator and closing
                # the Proxy Gate. Return a failed PromptRun so ComfyUI can call
                # PromptQueue.task_done instead of killing its prompt worker.
                guard._releasing = True
                if guard._handoff_error is None and not isinstance(exc, RuntimeError):
                    guard._handoff_error = (
                        f"GPU Seatbelt handoff failed: {type(exc).__name__}: {exc}"
                    )
                logger.error("GPU Seatbelt rejected ComfyUI prompt before execution: %s", exc)
                return guard._failed_prompt_run(
                    executor, original_execute, args, kwargs, exc
                )

            guard._active_workflows += 1
            try:
                return await original_execute(executor, *args, **kwargs)
            except asyncio.CancelledError as exc:
                guard._releasing = True
                await coordinator.abort_comfyui_session(
                    f"PromptExecutor cancelled: {type(exc).__name__}: {exc}"
                )
                raise
            except Exception as exc:  # noqa: BLE001
                guard._releasing = True
                try:
                    await coordinator.abort_comfyui_session(
                        f"PromptExecutor failed: {type(exc).__name__}: {exc}"
                    )
                except Exception:
                    logger.exception("GPU Seatbelt failed to mark executor failure as faulted")
                # Keep the ownership state FAULTED and the queue paused, but
                # let ComfyUI's worker call task_done() for this item. Re-raising
                # here terminates prompt_worker_loop when task.result() observes
                # the failed task, preventing later maintenance/cleanup work.
                return guard._failed_prompt_run(
                    executor, original_execute, args, kwargs, exc
                )
            finally:
                guard._active_workflows -= 1

        def guarded_queue_get(queue: Any, timeout: float | None = None) -> Any:
            guard._queue_instance = queue
            if guard._releasing:
                return None
            return original_get(queue, timeout=timeout)

        async def abort_after_task_done_failure(error: Exception) -> None:
            try:
                await coordinator.abort_comfyui_session(
                    f"PromptQueue.task_done failed: {type(error).__name__}: {error}"
                )
            except Exception:
                logger.exception("GPU Seatbelt could not fault the session after task_done failure")

        def guarded_task_done(queue: Any, *args: Any, **kwargs: Any) -> Any:
            guard._queue_instance = queue
            try:
                result = original_task_done(queue, *args, **kwargs)
            except Exception as exc:
                # task_done is part of the ownership lifecycle. If ComfyUI
                # cannot retire a queue item, do not leave the GPU session
                # apparently healthy or allow another prompt to start.
                guard._releasing = True
                guard._handoff_error = (
                    f"GPU Seatbelt queue cleanup failed: {type(exc).__name__}: {exc}"
                )
                try:
                    loop = asyncio.get_running_loop()
                    guard._abort_task = loop.create_task(abort_after_task_done_failure(exc))
                except RuntimeError:
                    logger.exception(
                        "GPU Seatbelt cannot schedule fault handling after task_done failure"
                    )
                raise
            if guard._session_active and not guard._releasing:
                with queue.mutex:
                    no_running_items = not queue.currently_running
                if no_running_items and guard._active_workflows == 0:
                    guard._releasing = True
                    loop = asyncio.get_running_loop()
                    guard._release_task = loop.create_task(
                        guard._finish_session(coordinator)
                    )
            return result

        guarded_execute_async._gpu_seatbelt_original = original_execute
        guarded_queue_get._gpu_seatbelt_original = original_get
        guarded_task_done._gpu_seatbelt_original = original_task_done
        executor_class.execute_async = guarded_execute_async
        queue_class.get = guarded_queue_get
        queue_class.task_done = guarded_task_done
        executor_class._gpu_seatbelt_guard_installed = True
        queue_class._gpu_seatbelt_guard_installed = True
        return True


def install_fail_closed_queue(queue_class: type) -> bool:
    """Block all prompt dequeues when Guard bootstrap cannot be trusted.

    Returning None makes ComfyUI's worker process maintenance flags but never
    starts a queued workflow. This is deliberately a deny-all fallback for a
    custom-node startup failure; restart ComfyUI after fixing the configuration.
    """
    if getattr(queue_class, "_gpu_seatbelt_guard_installed", False):
        return False
    if getattr(queue_class, "_gpu_seatbelt_fail_closed", False):
        return False
    original_get = getattr(queue_class, "get", None)
    if not callable(original_get):
        raise TypeError("ComfyUI PromptQueue.get was not found for fail-closed bootstrap")

    def blocked_get(queue: Any, timeout: float | None = None) -> None:
        return None

    blocked_get._gpu_seatbelt_original = original_get
    blocked_get._gpu_seatbelt_fail_closed = True
    queue_class.get = blocked_get
    queue_class._gpu_seatbelt_fail_closed = True
    return True

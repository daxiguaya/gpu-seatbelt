"""ComfyUI v0.49.0 queue-lifecycle Guard for shared GPU ownership."""

from __future__ import annotations

import asyncio
import logging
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

    async def execution_idle(self) -> bool:
        return self._active_workflows == 0 and self._releasing

    async def _ensure_session(self, coordinator: HandoffCoordinator) -> None:
        async with self._session_start_lock:
            if self._session_active:
                return
            if self._releasing:
                raise RuntimeError("ComfyUI queue is paused for GPU release")
            await coordinator.begin_comfyui_session()
            self._session_active = True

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
            raise RuntimeError("ComfyUI PromptExecutor.execute_async was not found")
        if not callable(original_get) or not callable(original_task_done):
            raise RuntimeError("ComfyUI PromptQueue get/task_done hooks were not found")

        guard = self

        async def guarded_execute_async(executor: Any, *args: Any, **kwargs: Any) -> Any:
            await guard._ensure_session(coordinator)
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
                raise
            finally:
                guard._active_workflows -= 1

        def guarded_queue_get(queue: Any, timeout: float | None = None) -> Any:
            guard._queue_instance = queue
            if guard._releasing:
                return None
            return original_get(queue, timeout=timeout)

        def guarded_task_done(queue: Any, *args: Any, **kwargs: Any) -> Any:
            guard._queue_instance = queue
            result = original_task_done(queue, *args, **kwargs)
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

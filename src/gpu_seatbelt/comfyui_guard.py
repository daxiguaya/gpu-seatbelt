"""Version-pinned ComfyUI PromptExecutor execution guard."""

from __future__ import annotations

import asyncio
from typing import Any

from gpu_seatbelt.coordinator import HandoffCoordinator


class ComfyUIGuard:
    """Serialize PromptExecutor runs and wrap each GPU window in a handoff.

    The guard is intentionally attached to PromptExecutor.execute_async, not
    the /prompt submission route: a submitted prompt may sit in the queue for
    an arbitrary time before it actually needs the GPU.
    """

    def __init__(self) -> None:
        self._active = False
        self._installed = False

    async def execution_idle(self) -> bool:
        return not self._active

    def install(self, executor_class: type, coordinator: HandoffCoordinator) -> bool:
        """Monkeypatch one ComfyUI PromptExecutor class; return False if already patched."""
        if getattr(executor_class, "_gpu_seatbelt_guard_installed", False):
            return False
        original = getattr(executor_class, "execute_async", None)
        if original is None or not callable(original):
            raise RuntimeError("ComfyUI PromptExecutor.execute_async was not found")

        guard = self

        async def guarded_execute_async(
            executor: Any, *args: Any, **kwargs: Any
        ) -> Any:
            lock = getattr(executor, "_gpu_seatbelt_execution_lock", None)
            if lock is None:
                lock = asyncio.Lock()
                setattr(executor, "_gpu_seatbelt_execution_lock", lock)
            async with lock:
                async def workload() -> Any:
                    guard._active = True
                    try:
                        return await original(executor, *args, **kwargs)
                    finally:
                        guard._active = False

                return await coordinator.run_comfyui_window(workload)

        guarded_execute_async._gpu_seatbelt_original = original
        executor_class.execute_async = guarded_execute_async
        executor_class._gpu_seatbelt_guard_installed = True
        self._installed = True
        return True

from __future__ import annotations

import asyncio

from gpu_seatbelt.comfyui_guard import ComfyUIGuard


class FakeCoordinator:
    def __init__(self) -> None:
        self.calls = 0

    async def run_comfyui_window(self, workload):
        self.calls += 1
        return await workload()


class FakeExecutor:
    async def execute_async(self, value: str) -> str:
        await asyncio.sleep(0)
        return value.upper()


def test_guard_wraps_executor_and_preserves_result() -> None:
    coordinator = FakeCoordinator()
    guard = ComfyUIGuard()
    assert guard.install(FakeExecutor, coordinator) is True
    assert asyncio.run(FakeExecutor().execute_async("hello")) == "HELLO"
    assert coordinator.calls == 1
    assert asyncio.run(guard.execution_idle()) is True


def test_guard_install_is_idempotent() -> None:
    class AnotherFakeExecutor(FakeExecutor):
        pass

    coordinator = FakeCoordinator()
    first = ComfyUIGuard()
    second = ComfyUIGuard()
    assert first.install(AnotherFakeExecutor, coordinator) is True
    assert second.install(AnotherFakeExecutor, coordinator) is False

from __future__ import annotations

import asyncio
import threading
from typing import Any

from gpu_seatbelt.comfyui_guard import ComfyUIGuard


class FakeCoordinator:
    def __init__(self, finish_event: asyncio.Event | None = None) -> None:
        self.begin_calls = 0
        self.end_calls = 0
        self.abort_calls = 0
        self.finish_event = finish_event

    async def begin_comfyui_session(self) -> None:
        self.begin_calls += 1

    async def end_comfyui_session(self) -> None:
        self.end_calls += 1
        if self.finish_event is not None:
            await self.finish_event.wait()

    async def abort_comfyui_session(self, reason: str) -> None:
        self.abort_calls += 1


class FakeQueue:
    def __init__(self) -> None:
        self.mutex = threading.RLock()
        self.pending: list[tuple[str, int]] = []
        self.currently_running: dict[int, tuple[str, int]] = {}
        self.change_count = 0
        self.on_change = self.changed

    def changed(self) -> None:
        self.change_count += 1

    def get(self, timeout: float | None = None) -> Any:
        with self.mutex:
            if not self.pending:
                return None
            item = self.pending.pop(0)
            self.currently_running[item[1]] = item
            return item, item[1]

    def task_done(
        self, item_id: int, history_result: dict | None = None, status: Any = None,
        process_item: Any = None,
    ) -> None:
        with self.mutex:
            self.currently_running.pop(item_id)
        self.on_change()


class FakeExecutor:
    active = 0
    maximum_active = 0

    async def execute_async(self, value: str) -> str:
        type(self).active += 1
        type(self).maximum_active = max(type(self).maximum_active, type(self).active)
        await asyncio.sleep(0.01)
        type(self).active -= 1
        return value.upper()


def install_guard(executor_class, queue_class, coordinator):
    guard = ComfyUIGuard()
    assert guard.install(executor_class, queue_class, coordinator) is True
    return guard


def test_guard_finalizes_only_after_prompt_queue_task_done() -> None:
    class Executor(FakeExecutor):
        pass

    class Queue(FakeQueue):
        pass

    coordinator = FakeCoordinator()
    guard = install_guard(Executor, Queue, coordinator)
    executor = Executor()
    queue = Queue()
    queue.currently_running[7] = ("prompt", 7)

    async def run() -> str:
        result = await executor.execute_async("hello")
        assert coordinator.begin_calls == 1
        assert coordinator.end_calls == 0
        queue.task_done(7, {}, None)
        await asyncio.sleep(0.01)
        return result

    assert asyncio.run(run()) == "HELLO"
    assert coordinator.end_calls == 1
    assert guard._releasing is False
    assert queue.change_count >= 2


def test_guard_pauses_new_queue_dequeues_until_gpu_release_finishes() -> None:
    class Executor(FakeExecutor):
        pass

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        finish = asyncio.Event()
        coordinator = FakeCoordinator(finish)
        guard = install_guard(Executor, Queue, coordinator)
        executor = Executor()
        queue = Queue()
        queue.currently_running[1] = ("active", 1)
        queue.pending.append(("next", 2))

        await executor.execute_async("done")
        queue.task_done(1, {}, None)
        await asyncio.sleep(0)
        assert guard._releasing is True
        assert await guard.execution_idle() is True
        assert queue.get(timeout=0) is None
        finish.set()
        assert guard._release_task is not None
        await guard._release_task
        assert guard._releasing is False
        assert queue.get(timeout=0) == (("next", 2), 2)

    asyncio.run(scenario())


def test_guard_shares_one_session_across_concurrent_workflows() -> None:
    class Executor(FakeExecutor):
        active = 0
        maximum_active = 0

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        coordinator = FakeCoordinator()
        guard = install_guard(Executor, Queue, coordinator)
        executor = Executor()
        queue = Queue()
        queue.currently_running.update({1: ("one", 1), 2: ("two", 2)})

        results = await asyncio.gather(
            executor.execute_async("one"),
            executor.execute_async("two"),
        )
        assert results == ["ONE", "TWO"]
        assert coordinator.begin_calls == 1
        assert coordinator.end_calls == 0
        assert Executor.maximum_active == 2
        queue.task_done(1, {}, None)
        assert coordinator.end_calls == 0
        queue.task_done(2, {}, None)
        await asyncio.sleep(0.01)
        assert coordinator.end_calls == 1
        assert guard._releasing is False

    asyncio.run(scenario())


def test_guard_install_is_idempotent() -> None:
    class Executor:
        async def execute_async(self, value: str) -> str:
            return value

    class Queue(FakeQueue):
        pass

    coordinator = FakeCoordinator()
    first = ComfyUIGuard()
    second = ComfyUIGuard()
    assert first.install(Executor, Queue, coordinator) is True
    assert second.install(Executor, Queue, coordinator) is False


def test_guard_and_coordinator_keep_queue_paused_until_strata_restored(tmp_path) -> None:
    from gpu_seatbelt.coordinator import HandoffCoordinator, HandoffSteps
    from gpu_seatbelt.locking import InterProcessLock
    from gpu_seatbelt.state import SeatState
    from gpu_seatbelt.gate import StrataRequestGate

    class Executor:
        async def execute_async(self, value: str) -> str:
            return value

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        gate = StrataRequestGate()
        release_started = asyncio.Event()
        release_continue = asyncio.Event()
        guard = ComfyUIGuard()

        async def success() -> bool:
            return True

        async def release_models() -> bool:
            release_started.set()
            await release_continue.wait()
            return True

        steps = HandoffSteps(
            drain_strata=success,
            yield_strata=success,
            verify_comfyui_ready=success,
            drain_comfyui=guard.execution_idle,
            release_comfyui=release_models,
            restore_strata=success,
            verify_strata_ready=success,
        )
        coordinator = HandoffCoordinator(
            InterProcessLock(tmp_path / "gpu.lock"), steps, gate
        )
        assert guard.install(Executor, Queue, coordinator) is True
        executor = Executor()
        queue = Queue()
        queue.currently_running[9] = ("active", 9)
        queue.pending.append(("next", 10))

        await executor.execute_async("finished")
        assert coordinator.machine.state is SeatState.COMFYUI_ACTIVE
        queue.task_done(9, {}, None)
        await release_started.wait()
        assert coordinator.machine.state is SeatState.COMFYUI_RELEASING
        assert gate.accepting is False
        assert queue.get(timeout=0) is None

        release_continue.set()
        assert guard._release_task is not None
        await guard._release_task
        assert coordinator.machine.state is SeatState.STRATA_ACTIVE
        assert gate.accepting is True
        assert queue.get(timeout=0) == (("next", 10), 10)

    asyncio.run(scenario())

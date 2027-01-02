from __future__ import annotations

import asyncio
import threading
from typing import Any

from gpu_seatbelt.comfyui_guard import ComfyUIGuard, install_fail_closed_queue
from gpu_seatbelt.coordinator import HandoffCoordinator, HandoffSteps
from gpu_seatbelt.gate import StrataRequestGate
from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.state import SeatState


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


class PromptRun:
    def __init__(self, prompt_id, client_id):
        self.prompt_id = prompt_id
        self.client_id = client_id
        self.blocked = False
        self.interrupted = False
        self.last_node_id = None
        self.pending_async_nodes = {}
        self.status_messages = []
        self.success = True
        self.history_result = {}


class HandoffFailingCoordinator(FakeCoordinator):
    async def begin_comfyui_session(self) -> None:
        self.begin_calls += 1
        raise RuntimeError("ComfyUI GPU readiness was not verified")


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


def test_handoff_failure_returns_failed_prompt_run_and_keeps_queue_paused() -> None:
    class Executor:
        async def execute_async(
            self, prompt, prompt_id, extra_data=None, execute_outputs=None
        ):
            raise AssertionError("the workflow graph must not execute after handoff failure")

        def add_message(self, run, event, data, broadcast):
            run.status_messages.append((event, data))

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        coordinator = HandoffFailingCoordinator()
        guard = install_guard(Executor, Queue, coordinator)
        executor = Executor()
        queue = Queue()
        queue.currently_running[41] = ("prompt", 41)
        queue.pending.append(("next", 42))

        run = await executor.execute_async(
            {"1": {}}, "prompt-41", {"client_id": "client-1"}, []
        )
        assert run.success is False
        assert run.prompt_id == "prompt-41"
        assert run.client_id == "client-1"
        assert run.history_result == {}
        assert run.status_messages[0][0] == "execution_error"
        assert run.status_messages[0][1]["exception_message"].find(
            "GPU Seatbelt handoff failed"
        ) >= 0
        assert coordinator.begin_calls == 1
        assert coordinator.abort_calls == 0
        assert guard._active_workflows == 0
        assert guard._releasing is True
        assert await guard.execution_idle() is True

        # A ComfyUI worker can now complete the failed queue item normally.
        queue.task_done(41, run.history_result, status={"status_str": "error"})
        assert 41 not in queue.currently_running
        assert queue.get(timeout=0) is None

        # Later submissions are failed closed without retrying the unsafe handoff.
        second = await executor.execute_async(
            {"1": {}}, "prompt-42", {"client_id": "client-1"}, []
        )
        assert second.success is False
        assert coordinator.begin_calls == 1
        assert queue.get(timeout=0) is None

    asyncio.run(scenario())


def test_executor_exception_faults_and_pauses_queue_without_killing_worker() -> None:
    class Executor:
        async def execute_async(
            self, prompt, prompt_id, extra_data=None, execute_outputs=None
        ):
            raise RuntimeError("unexpected executor failure")

        def add_message(self, run, event, data, broadcast):
            run.status_messages.append((event, data))

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        coordinator = FakeCoordinator()
        guard = install_guard(Executor, Queue, coordinator)
        executor = Executor()
        queue = Queue()
        queue.currently_running[51] = ("prompt", 51)
        queue.pending.append(("next", 52))

        run = await executor.execute_async(
            {"1": {}}, "prompt-51", {"client_id": "client-1"}, []
        )

        assert run.success is False
        assert run.prompt_id == "prompt-51"
        assert run.client_id == "client-1"
        assert run.status_messages[0][0] == "execution_error"
        assert "unexpected executor failure" in run.status_messages[0][1]["exception_message"]
        assert coordinator.abort_calls == 1
        assert guard._active_workflows == 0
        assert guard._releasing is True

        # Match ComfyUI's prompt_worker cleanup path. The worker can finish
        # this item and continue its loop, but the Guard blocks the next one.
        queue.task_done(51, run.history_result, status={"status_str": "error"})
        assert 51 not in queue.currently_running
        assert queue.get(timeout=0) is None
        assert queue.pending == [("next", 52)]

        # A subsequent executor call remains fail-closed without re-entering
        # the GPU handoff or executing its graph.
        later = await executor.execute_async(
            {"1": {}}, "prompt-52", {"client_id": "client-1"}, []
        )
        assert later.success is False
        assert coordinator.begin_calls == 1
        assert coordinator.abort_calls == 1

    asyncio.run(scenario())


def test_concurrent_handoff_failures_are_latched_once() -> None:
    class Executor:
        async def execute_async(
            self, prompt, prompt_id, extra_data=None, execute_outputs=None
        ):
            raise AssertionError("the workflow graph must not execute")

        def add_message(self, run, event, data, broadcast):
            run.status_messages.append((event, data))

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        coordinator = HandoffFailingCoordinator()
        guard = install_guard(Executor, Queue, coordinator)
        executor = Executor()
        results = await asyncio.gather(
            executor.execute_async({}, "one", {}, []),
            executor.execute_async({}, "two", {}, []),
            executor.execute_async({}, "three", {}, []),
        )
        assert len(results) == 3
        assert all(run.success is False for run in results)
        assert coordinator.begin_calls == 1
        assert coordinator.abort_calls == 0
        assert guard._releasing is True
        assert guard._active_workflows == 0

    asyncio.run(scenario())


def test_fail_closed_bootstrap_blocks_prompt_dequeue_without_consuming_queue() -> None:
    class Queue:
        def __init__(self) -> None:
            self.pending = [("prompt", 1)]

        def get(self, timeout: float | None = None):
            return self.pending.pop(0) if self.pending else None

    assert install_fail_closed_queue(Queue) is True
    queue = Queue()

    assert queue.get(timeout=0) is None
    assert queue.pending == [("prompt", 1)]
    assert Queue._gpu_seatbelt_fail_closed is True
    assert install_fail_closed_queue(Queue) is False


def test_guard_cannot_override_fail_closed_queue_without_restart() -> None:
    class Executor:
        async def execute_async(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
            return None

    class Queue:
        def get(self, timeout: float | None = None):
            return None

    install_fail_closed_queue(Queue)
    guard = ComfyUIGuard()
    try:
        guard.install(Executor, Queue, FakeCoordinator())
    except RuntimeError as exc:
        assert "restart" in str(exc)
    else:
        raise AssertionError("Guard install unexpectedly bypassed fail-closed queue")



def test_guard_waits_for_startup_activation_before_handoff() -> None:
    class Executor:
        async def execute_async(self, value: str) -> str:
            return value.upper()

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        coordinator = FakeCoordinator()
        guard = ComfyUIGuard()
        guard.begin_startup()
        assert guard.install(Executor, Queue, coordinator) is True
        executor = Executor()
        queue = Queue()
        queue.currently_running[61] = ("startup-race", 61)

        task = asyncio.create_task(executor.execute_async("ready"))
        await asyncio.sleep(0)
        assert coordinator.begin_calls == 0
        assert not task.done()

        guard.complete_startup()
        assert await task == "READY"
        assert coordinator.begin_calls == 1
        queue.task_done(61, {}, None)
        await asyncio.sleep(0)
        assert coordinator.end_calls == 1

    asyncio.run(scenario())


def test_guard_startup_failure_rejects_dequeued_prompt() -> None:
    class Executor:
        async def execute_async(
            self, prompt, prompt_id, extra_data=None, execute_outputs=None
        ):
            raise AssertionError("workflow graph must not execute after startup failure")

        def add_message(self, run, event, data, broadcast):
            run.status_messages.append((event, data))

    class Queue(FakeQueue):
        pass

    async def scenario() -> None:
        coordinator = FakeCoordinator()
        guard = ComfyUIGuard()
        guard.begin_startup()
        assert guard.install(Executor, Queue, coordinator) is True
        guard.fail_startup("activation probe failed")
        run = await Executor().execute_async({}, "startup-62", {"client_id": "client"}, [])
        assert run.success is False
        assert "activation probe failed" in run.status_messages[0][1]["exception_message"]
        assert coordinator.begin_calls == 0
        assert guard._releasing is True

    asyncio.run(scenario())


def test_task_done_failure_faults_session_and_keeps_queue_paused() -> None:
    class Executor:
        async def execute_async(self, value: str) -> str:
            return value

    class BrokenQueue(FakeQueue):
        def task_done(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("queue bookkeeping failed")

    async def scenario() -> None:
        coordinator = FakeCoordinator()
        guard = install_guard(Executor, BrokenQueue, coordinator)
        executor = Executor()
        queue = BrokenQueue()
        queue.currently_running[71] = ("active", 71)
        await executor.execute_async("running")

        try:
            queue.task_done(71, {}, None)
        except RuntimeError as exc:
            assert "queue bookkeeping failed" in str(exc)
        else:
            raise AssertionError("original task_done error was swallowed")

        assert guard._releasing is True
        assert guard._handoff_error is not None
        assert guard._abort_task is not None
        await guard._abort_task
        assert coordinator.abort_calls == 1
        assert queue.get(timeout=0) is None

    asyncio.run(scenario())

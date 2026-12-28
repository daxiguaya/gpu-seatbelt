from __future__ import annotations

import asyncio

import pytest

from gpu_seatbelt.gate import GateQueueFull, GateTimeout, StrataRequestGate


def test_gate_counts_until_response_stream_context_exits() -> None:
    gate = StrataRequestGate()

    async def run() -> None:
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def stream() -> None:
            async with gate.request():
                entered.set()
                await finish.wait()

        task = asyncio.create_task(stream())
        await entered.wait()
        assert gate.in_flight == 1
        drain = asyncio.create_task(gate.close_and_drain(timeout=1))
        await asyncio.sleep(0)
        assert not gate.accepting
        finish.set()
        await task
        await drain
        assert gate.in_flight == 0

    asyncio.run(run())


def test_close_blocks_new_requests_until_reopened() -> None:
    gate = StrataRequestGate(max_waiters=2, request_wait_timeout=1)

    async def run() -> None:
        await gate.close_and_drain()
        assert not gate.accepting
        task = asyncio.create_task(hold_request())
        await asyncio.sleep(0.01)
        assert gate.waiters == 1
        await gate.open()
        await task
        assert gate.in_flight == 0

    async def hold_request() -> None:
        async with gate.request():
            assert gate.in_flight == 1

    asyncio.run(run())


def test_wait_queue_is_bounded() -> None:
    gate = StrataRequestGate(max_waiters=1, request_wait_timeout=0.05)

    async def run() -> None:
        await gate.close_and_drain()
        first = asyncio.create_task(wait_for_request())
        await asyncio.sleep(0.01)
        with pytest.raises(GateQueueFull):
            async with gate.request():
                pass
        with pytest.raises(GateTimeout):
            await first

    async def wait_for_request() -> None:
        async with gate.request():
            pass

    asyncio.run(run())


def test_drain_timeout_keeps_gate_closed() -> None:
    gate = StrataRequestGate()

    async def run() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def active() -> None:
            async with gate.request():
                entered.set()
                await release.wait()

        task = asyncio.create_task(active())
        await entered.wait()
        with pytest.raises(GateTimeout):
            await gate.close_and_drain(timeout=0.01)
        assert not gate.accepting
        release.set()
        await task
        assert gate.in_flight == 0

    asyncio.run(run())

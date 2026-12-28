"""Async admission gate for Strata generation requests and SSE lifetimes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol


class GateError(RuntimeError):
    """Base error for Strata generation admission."""


class GateQueueFull(GateError):
    """Raised when the bounded wait queue is full."""


class GateTimeout(GateError):
    """Raised when a generation request cannot be admitted in time."""


class GateLease:
    """Idempotent release token for a single admitted generation request."""

    def __init__(self, gate: StrataRequestGate) -> None:
        self._gate = gate
        self._released = False
        self._lock = asyncio.Lock()

    async def release(self) -> None:
        async with self._lock:
            if self._released:
                return
            self._released = True
            await self._gate._leave()


class RequestGate(Protocol):
    """Control surface shared by local and remote proxy admission gates."""

    def close_now(self) -> None: ...

    async def close_and_drain(self, *, timeout: float = 120.0) -> None: ...

    async def open(self) -> None: ...


class StrataRequestGate:
    """Counts active requests until their response stream has fully completed.

    A proxy handler must hold the request context around the entire upstream
    response stream, not merely until response headers arrive.
    """

    def __init__(
        self,
        *,
        max_waiters: int = 64,
        request_wait_timeout: float = 300.0,
        initially_open: bool = True,
    ) -> None:
        if max_waiters < 0 or request_wait_timeout <= 0:
            raise ValueError("max_waiters must be non-negative and timeout must be positive")
        self.max_waiters = max_waiters
        self.request_wait_timeout = request_wait_timeout
        self._condition = asyncio.Condition()
        self._accepting = initially_open
        self._in_flight = 0
        self._waiters = 0

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def waiters(self) -> int:
        return self._waiters

    @property
    def accepting(self) -> bool:
        return self._accepting

    def close_now(self) -> None:
        """Close before the proxy starts accepting requests (startup only)."""
        if self._in_flight or self._waiters:
            raise RuntimeError("close_now is only safe before the gate begins serving")
        self._accepting = False

    async def acquire(self) -> GateLease:
        await self._enter()
        return GateLease(self)

    @asynccontextmanager
    async def request(self) -> AsyncIterator[None]:
        lease = await self.acquire()
        try:
            yield
        finally:
            await lease.release()

    async def _enter(self) -> None:
        async with self._condition:
            if not self._accepting and self._waiters >= self.max_waiters:
                raise GateQueueFull("Strata generation wait queue is full")
            self._waiters += 1
            try:
                try:
                    await asyncio.wait_for(
                        self._condition.wait_for(lambda: self._accepting),
                        timeout=self.request_wait_timeout,
                    )
                except TimeoutError as exc:
                    raise GateTimeout("timed out waiting for Strata GPU ownership") from exc
                self._in_flight += 1
            finally:
                self._waiters -= 1

    async def _leave(self) -> None:
        async with self._condition:
            if self._in_flight <= 0:
                raise RuntimeError("Strata request gate in-flight counter underflow")
            self._in_flight -= 1
            self._condition.notify_all()

    async def close_and_drain(self, *, timeout: float = 120.0) -> None:
        """Stop admitting new generations and wait for all active streams."""
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        async with self._condition:
            self._accepting = False
            try:
                await asyncio.wait_for(
                    self._condition.wait_for(lambda: self._in_flight == 0),
                    timeout=timeout,
                )
            except TimeoutError as exc:
                # Keep the gate closed. The caller must fault closed rather
                # than reopening while an upstream response may still exist.
                raise GateTimeout("timed out draining active Strata responses") from exc

    async def open(self) -> None:
        """Re-admit generation requests after Strata ownership is verified."""
        async with self._condition:
            self._accepting = True
            self._condition.notify_all()

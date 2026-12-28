"""Opt-in ComfyUI queue drain and asynchronous model-release verification."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any


JsonObject = dict[str, Any]
Transport = Callable[[str, str, JsonObject | None, float], JsonObject]
_MIB = 1024 * 1024


class ComfyUIAdapterError(RuntimeError):
    """Raised when ComfyUI queue or model release cannot be verified."""


def _http_json(method: str, url: str, body: JsonObject | None, timeout: float) -> JsonObject:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            if not raw:
                return {}
            payload = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ComfyUIAdapterError(f"{method} {url} failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise ComfyUIAdapterError(f"{method} {url} returned a non-object JSON response")
    return payload


def _queue_idle(payload: JsonObject) -> bool:
    running = payload.get("queue_running")
    pending = payload.get("queue_pending")
    if not isinstance(running, list) or not isinstance(pending, list):
        raise ComfyUIAdapterError("ComfyUI /queue response has unknown queue schema")
    return not running and not pending


def _cuda_free_mib(payload: JsonObject) -> float:
    devices = payload.get("devices")
    if not isinstance(devices, list) or not devices:
        raise ComfyUIAdapterError("ComfyUI /system_stats has no device list")
    values: list[float] = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        device_type = str(device.get("type", "")).lower()
        if device_type not in {"cuda", "gpu"}:
            continue
        free = device.get("torch_vram_free")
        if not isinstance(free, (int, float)) or isinstance(free, bool):
            free = device.get("vram_free")
        if not isinstance(free, (int, float)) or isinstance(free, bool):
            raise ComfyUIAdapterError("CUDA device has no numeric VRAM-free field")
        values.append(float(free) / _MIB)
    if not values:
        raise ComfyUIAdapterError("No CUDA VRAM-free metric was found")
    return sum(values)


class ComfyUIAdapter:
    """Drains all visible queue entries, then frees and verifies CUDA memory."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8188",
        *,
        enabled: bool = False,
        timeout: float = 5.0,
        poll_interval: float = 0.5,
        transport: Transport = _http_json,
    ) -> None:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        self.base_url = base_url.rstrip("/")
        self.enabled = enabled
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.transport = transport

    async def _request(
        self, method: str, path: str, body: JsonObject | None = None
    ) -> JsonObject:
        return await asyncio.to_thread(
            self.transport, method, f"{self.base_url}{path}", body, self.timeout
        )

    async def read_system_stats(self) -> JsonObject:
        return await self._request("GET", "/system_stats")

    async def cuda_free_mib(self) -> float:
        return _cuda_free_mib(await self.read_system_stats())

    async def queue_idle(self) -> bool:
        return _queue_idle(await self._request("GET", "/queue"))

    async def wait_until_idle(self, *, timeout: float = 300.0) -> None:
        await self._wait(
            self.queue_idle,
            timeout=timeout,
            message="ComfyUI queue did not become idle",
        )

    async def free_models_and_verify(
        self,
        *,
        minimum_free_increase_mib: float = 64.0,
        timeout: float = 60.0,
        queue_safe: Callable[[], Awaitable[bool]] | None = None,
    ) -> JsonObject:
        if not self.enabled:
            raise ComfyUIAdapterError(
                "mutating ComfyUI operations are disabled; construct with enabled=True explicitly"
            )
        if minimum_free_increase_mib <= 0:
            raise ValueError("minimum_free_increase_mib must be positive")
        if queue_safe is None:
            await self.wait_until_idle(timeout=timeout)
        else:
            await self._wait(
                queue_safe,
                timeout=timeout,
                message="ComfyUI Guard did not confirm execution idle",
            )
        before = await self._request("GET", "/system_stats")
        baseline_free = _cuda_free_mib(before)
        await self._request(
            "POST", "/free", {"unload_models": True, "free_memory": True}
        )

        async def released() -> bool:
            if queue_safe is None:
                if not await self.queue_idle():
                    return False
            elif not await queue_safe():
                return False
            stats = await self._request("GET", "/system_stats")
            return (
                _cuda_free_mib(stats) - baseline_free >= minimum_free_increase_mib
            )

        await self._wait(
            released,
            timeout=timeout,
            message="ComfyUI model unload / CUDA memory release was not verified",
        )
        return await self._request("GET", "/system_stats")

    async def _wait(
        self, check: Callable[[], Any], *, timeout: float, message: str
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                if await check():
                    return
                last_error = None
            except ComfyUIAdapterError as exc:
                last_error = exc
            await asyncio.sleep(min(self.poll_interval, max(0.0, deadline - time.monotonic())))
        detail = f": {last_error}" if last_error else ""
        raise ComfyUIAdapterError(f"{message}{detail}")

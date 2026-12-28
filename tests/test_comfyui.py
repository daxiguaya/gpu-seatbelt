from __future__ import annotations

import asyncio

import pytest

from gpu_seatbelt.comfyui import ComfyUIAdapter, ComfyUIAdapterError, _cuda_free_mib


_MIB = 1024 * 1024


def test_free_is_disabled_by_default() -> None:
    adapter = ComfyUIAdapter(transport=lambda *args: {})
    with pytest.raises(ComfyUIAdapterError, match="disabled"):
        asyncio.run(adapter.free_models_and_verify())


def test_free_waits_for_queue_and_observed_vram_increase() -> None:
    queue = [
        {"queue_running": [["job"]], "queue_pending": []},
        {"queue_running": [], "queue_pending": []},
        {"queue_running": [], "queue_pending": []},
        {"queue_running": [], "queue_pending": []},
    ]
    stats = [
        {"devices": [{"type": "cuda", "torch_vram_free": 2 * 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 2 * 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 3 * 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 3 * 1024 * _MIB}]},
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, url, body))
        if url.endswith("/queue"):
            return queue.pop(0)
        if url.endswith("/system_stats"):
            return stats.pop(0)
        return {"status": "success"}

    adapter = ComfyUIAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )
    result = asyncio.run(
        adapter.free_models_and_verify(minimum_free_increase_mib=512, timeout=1)
    )
    assert _cuda_free_mib(result) == 3 * 1024
    assert ("POST", "http://127.0.0.1:8188/free",
            {"unload_models": True, "free_memory": True}) in calls


def test_unknown_queue_schema_is_not_assumed_idle() -> None:
    adapter = ComfyUIAdapter(transport=lambda *args: {"queue_running": []})
    with pytest.raises(ComfyUIAdapterError, match="unknown queue schema"):
        asyncio.run(adapter.queue_idle())


def test_memory_metric_requires_cuda_device() -> None:
    with pytest.raises(ComfyUIAdapterError, match="No CUDA"):
        _cuda_free_mib({"devices": [{"type": "cpu", "vram_free": 123}]})


def test_guard_queue_safe_callback_replaces_empty_queue_check() -> None:
    stats = [
        {"devices": [{"type": "cuda", "torch_vram_free": 2 * 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 3 * 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 3 * 1024 * _MIB}]},
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append(url)
        if url.endswith("/system_stats"):
            return stats.pop(0)
        if method == "POST" and url.endswith("/free"):
            return {"ok": True}
        raise AssertionError("the Guard-safe path must not poll /queue")

    async def safe() -> bool:
        return True

    adapter = ComfyUIAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )
    result = asyncio.run(
        adapter.free_models_and_verify(
            minimum_free_increase_mib=512, timeout=1, queue_safe=safe
        )
    )
    assert _cuda_free_mib(result) == 3 * 1024
    assert all(not url.endswith("/queue") for url in calls)

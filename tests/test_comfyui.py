from __future__ import annotations

import asyncio
import hashlib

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

def test_zero_torch_vram_metric_falls_back_to_comfyui_vram_free() -> None:
    payload = {
        "devices": [
            {
                "type": "cuda",
                "torch_vram_free": 0,
                "vram_free": 15 * 1024 * _MIB,
            }
        ]
    }
    assert _cuda_free_mib(payload) == 15 * 1024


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


def test_view_bytes_and_sha256_survive_model_release() -> None:
    stats = [
        {"devices": [{"type": "cuda", "torch_vram_free": 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 2048 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 2048 * _MIB}]},
    ]
    json_calls = []
    view_calls = []

    def transport(method, url, body, timeout):
        json_calls.append((method, url))
        if url.endswith("/system_stats"):
            return stats.pop(0)
        if method == "POST" and url.endswith("/free"):
            return {}
        raise AssertionError(f"unexpected JSON request: {method} {url}")

    def bytes_transport(method, url, timeout):
        view_calls.append(url)
        return b"stable-output-image"

    async def safe() -> bool:
        return True

    adapter = ComfyUIAdapter(
        enabled=True,
        poll_interval=0.001,
        transport=transport,
        bytes_transport=bytes_transport,
    )
    result = asyncio.run(
        adapter.verify_view_survives_free(
            "result.png", minimum_free_increase_mib=64, timeout=1, queue_safe=safe
        )
    )
    assert result["size_bytes"] == len(b"stable-output-image")
    assert result["sha256"] == hashlib.sha256(b"stable-output-image").hexdigest()
    assert result["cuda_free_before_mib"] == 1024
    assert result["cuda_free_after_mib"] == 2048
    assert len(view_calls) == 2
    assert all("/view?filename=result.png" in url for url in view_calls)


def test_view_change_after_release_is_reported() -> None:
    stats = [
        {"devices": [{"type": "cuda", "torch_vram_free": 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 1024 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 2048 * _MIB}]},
        {"devices": [{"type": "cuda", "torch_vram_free": 2048 * _MIB}]},
    ]
    image_count = 0

    def transport(method, url, body, timeout):
        if url.endswith("/system_stats"):
            return stats.pop(0)
        if method == "POST" and url.endswith("/free"):
            return {}
        raise AssertionError(f"unexpected JSON request: {method} {url}")

    def bytes_transport(method, url, timeout):
        nonlocal image_count
        image_count += 1
        return b"before" if image_count == 1 else b"after"

    async def safe() -> bool:
        return True

    adapter = ComfyUIAdapter(
        enabled=True,
        poll_interval=0.001,
        transport=transport,
        bytes_transport=bytes_transport,
    )
    with pytest.raises(ComfyUIAdapterError, match="/view content changed"):
        asyncio.run(
            adapter.verify_view_survives_free(
                "result.png", minimum_free_increase_mib=64, timeout=1, queue_safe=safe
            )
        )

def test_memory_metric_prefers_total_reclaimable_vram_over_torch_cache() -> None:
    payload = {
        "devices": [
            {
                "type": "cuda",
                "vram_free": 14995 * _MIB,
                "torch_vram_free": 24 * _MIB,
            }
        ]
    }
    assert _cuda_free_mib(payload) == 14995


def test_memory_metric_falls_back_when_total_vram_free_is_missing() -> None:
    payload = {
        "devices": [
            {
                "type": "cuda",
                "torch_vram_free": 24 * _MIB,
            }
        ]
    }
    assert _cuda_free_mib(payload) == 24


def test_release_verification_uses_total_reclaimable_vram_delta() -> None:
    stats = [
        {"devices": [{"type": "cuda", "vram_free": 7 * 1024 * _MIB,
                      "torch_vram_free": 24 * _MIB}]},
        {"devices": [{"type": "cuda", "vram_free": 7 * 1024 * _MIB,
                      "torch_vram_free": 24 * _MIB}]},
        {"devices": [{"type": "cuda", "vram_free": 8 * 1024 * _MIB,
                      "torch_vram_free": 24 * _MIB}]},
        {"devices": [{"type": "cuda", "vram_free": 8 * 1024 * _MIB,
                      "torch_vram_free": 24 * _MIB}]},
    ]

    def transport(method, url, body, timeout):
        if url.endswith("/system_stats"):
            return stats.pop(0)
        if method == "POST" and url.endswith("/free"):
            return {"ok": True}
        raise AssertionError(f"unexpected request: {method} {url}")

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
    assert _cuda_free_mib(result) == 8 * 1024



def test_memory_metric_uses_comfyui_primary_cuda_device_only() -> None:
    payload = {
        "devices": [
            {"type": "cuda", "index": 1, "vram_free": 1024 * _MIB,
             "torch_vram_free": 32 * _MIB},
            {"type": "cuda", "index": 0, "vram_free": 15000 * _MIB,
             "torch_vram_free": 24 * _MIB},
        ]
    }
    # ComfyUI v0.49.0 explicitly places its primary device first.
    assert _cuda_free_mib(payload) == 1024


def test_memory_metric_does_not_fall_through_to_secondary_gpu() -> None:
    payload = {
        "devices": [
            {"type": "cuda", "index": 1, "torch_vram_free": -1},
            {"type": "cuda", "index": 0, "vram_free": 15000 * _MIB},
        ]
    }
    with pytest.raises(ComfyUIAdapterError, match="Primary CUDA device"):
        _cuda_free_mib(payload)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf")])
def test_memory_metric_rejects_non_finite_primary_vram(invalid: float) -> None:
    payload = {"devices": [{"type": "cuda", "vram_free": invalid}]}
    with pytest.raises(ComfyUIAdapterError, match="Primary CUDA device"):
        _cuda_free_mib(payload)


def test_memory_metric_rejects_non_finite_allocator_fallback() -> None:
    payload = {
        "devices": [
            {"type": "cuda", "vram_free": None, "torch_vram_free": float("nan")}
        ]
    }
    with pytest.raises(ComfyUIAdapterError, match="Primary CUDA device"):
        _cuda_free_mib(payload)


def test_memory_metric_rejects_negative_total_even_if_allocator_cache_is_large() -> None:
    payload = {
        "devices": [
            {
                "type": "cuda",
                "vram_free": -1024 * _MIB,
                "torch_vram_free": 8192 * _MIB,
            }
        ]
    }
    with pytest.raises(ComfyUIAdapterError, match="Primary CUDA device"):
        _cuda_free_mib(payload)

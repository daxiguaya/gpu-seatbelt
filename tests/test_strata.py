from __future__ import annotations

import asyncio

import pytest

from gpu_seatbelt.strata import StrataAdapterError, StrataElasticAdapter


def test_mutations_are_disabled_by_default() -> None:
    adapter = StrataElasticAdapter(transport=lambda *args: {})
    with pytest.raises(StrataAdapterError, match="disabled"):
        asyncio.run(adapter.yield_expert_cache(
            reserve_mib=8000, min_reduction_mib=100, min_free_vram_mib=1000
        ))


def test_yield_requires_observed_cache_reduction_and_free_vram() -> None:
    states = [
        {"expert_cache_mib": 7000, "expert_cache_full_mib": 8000,
         "in_flight": 0, "vram_free_mib": 500},
        {"expert_cache_mib": 2000, "expert_cache_full_mib": 8000,
         "in_flight": 0, "vram_free_mib": 5000},
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, url, body))
        if method == "POST":
            return {"ok": True}
        return states.pop(0)

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )
    async def run():
        await adapter.capture_baseline()
        return await adapter.yield_expert_cache(
            reserve_mib=8000, min_reduction_mib=1000, min_free_vram_mib=4000,
            timeout=1,
        )

    result = asyncio.run(run())
    assert result["expert_cache_mib"] == 2000
    assert ("POST", "http://127.0.0.1:8095/v1/vram", {"reserve_mib": 8000}) in calls


def test_restore_uses_null_reserve_and_verifies_cache() -> None:
    states = [
        {"expert_cache_mib": 7000, "expert_cache_full_mib": 8000,
         "in_flight": 0, "vram_free_mib": 500},
        {"expert_cache_mib": 6500, "expert_cache_full_mib": 8000,
         "in_flight": 0, "vram_free_mib": 800},
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, body))
        if method == "POST":
            return {"ok": True}
        return states.pop(0)

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )
    async def run():
        await adapter.capture_baseline()
        return await adapter.restore_expert_cache(timeout=1)

    result = asyncio.run(run())
    assert result["expert_cache_mib"] == 6500
    assert ("POST", {"reserve_mib": None}) in calls

def test_capture_baseline_primes_missing_status_metrics_with_startup_reserve() -> None:
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, url, body))
        if method == "GET":
            return {
                "loaded": True,
                "activity": {"in_flight": 0},
                "vram": {"elastic": True},
            }
        return {
            "status": "ok",
            "reserve_mib": None,
            "expert_cache_mib": 7300,
            "expert_cache_full_mib": 8192,
            "vram_free_mib": 1024,
        }

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    async def run():
        assert await adapter.is_healthy()
        return await adapter.capture_baseline()

    baseline = asyncio.run(run())
    assert baseline == 7300
    assert calls[-1] == (
        "POST",
        "http://127.0.0.1:8095/v1/vram",
        {"reserve_mib": None},
    )


def test_capture_baseline_refuses_non_ok_vram_response() -> None:
    def transport(method, url, body, timeout):
        if method == "GET":
            return {
                "loaded": True,
                "activity": {"in_flight": 0},
                "vram": {"elastic": True},
            }
        return {"status": "not loaded", "reserve_mib": None}

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    async def run():
        with pytest.raises(StrataAdapterError, match="startup VRAM reserve"):
            await adapter.capture_baseline()

    asyncio.run(run())




def test_fault_recovery_uses_full_capacity_not_old_process_baseline() -> None:
    states = [
        {"loaded": True, "elastic": True, "in_flight": 0,
         "expert_cache_mib": 1024, "expert_cache_full_mib": 8000},
        {"loaded": True, "elastic": True, "in_flight": 0,
         "expert_cache_mib": 7200, "expert_cache_full_mib": 8000},
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, body))
        if method == "POST":
            return {"status": "ok"}
        return states.pop(0)

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )
    result = asyncio.run(adapter.recover_expert_cache(timeout=1))
    assert result["expert_cache_mib"] == 7200
    assert adapter.baseline_cache_mib == 8000
    assert ("POST", {"reserve_mib": None}) in calls


def test_fault_recovery_primes_missing_status_metrics_after_restart() -> None:
    calls = []
    status_states = [
        {"loaded": True, "activity": {"in_flight": 0},
         "vram": {"elastic": True}},
        {"loaded": True, "activity": {"in_flight": 0},
         "vram": {"elastic": True, "expert_cache_mib": 7300,
                  "expert_cache_full_mib": 8030}},
    ]

    def transport(method, url, body, timeout):
        calls.append((method, body))
        if method == "POST":
            return {
                "status": "ok",
                "expert_cache_mib": 7300,
                "expert_cache_full_mib": 8030,
                "vram_free_mib": 1024,
            }
        return status_states.pop(0)

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )

    result = asyncio.run(adapter.recover_expert_cache(timeout=1))

    assert result["vram"]["expert_cache_mib"] == 7300
    assert adapter.baseline_cache_mib == 8030
    assert calls == [
        ("GET", None),
        ("POST", {"reserve_mib": None}),
        ("GET", None),
    ]


def test_fault_recovery_refuses_unverifiable_vram_initialization_response() -> None:
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, body))
        if method == "POST":
            return {"status": "ok", "reserve_mib": None}
        return {
            "loaded": True, "activity": {"in_flight": 0},
            "vram": {"elastic": True},
        }

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    with pytest.raises(StrataAdapterError, match="did not provide verifiable capacity"):
        asyncio.run(adapter.recover_expert_cache(timeout=1))

    assert calls == [
        ("GET", None),
        ("POST", {"reserve_mib": None}),
    ]


def test_fault_recovery_refuses_inflight_or_unloaded_strata() -> None:
    def transport(method, url, body, timeout):
        return {"loaded": True, "elastic": True, "in_flight": 1,
                "expert_cache_mib": 1024, "expert_cache_full_mib": 8000}

    adapter = StrataElasticAdapter(enabled=True, transport=transport)
    with pytest.raises(StrataAdapterError, match="no in-flight"):
        asyncio.run(adapter.recover_expert_cache(timeout=1))


def test_capture_baseline_clamps_small_capacity_overread() -> None:
    def transport(method, url, body, timeout):
        return {
            "expert_cache_mib": 8016,
            "expert_cache_full_mib": 8000,
            "in_flight": 0,
        }

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    baseline = asyncio.run(adapter.capture_baseline())

    assert baseline == 8000
    assert adapter.baseline_cache_mib == 8000


def test_capture_baseline_rejects_capacity_overread_above_tolerance() -> None:
    def transport(method, url, body, timeout):
        return {
            "expert_cache_mib": 8017,
            "expert_cache_full_mib": 8000,
            "in_flight": 0,
        }

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    with pytest.raises(StrataAdapterError, match="invalid Expert Cache"):
        asyncio.run(adapter.capture_baseline())

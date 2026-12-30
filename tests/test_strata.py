from __future__ import annotations

import asyncio
import io
import json
import urllib.error

import pytest

from gpu_seatbelt import strata as strata_module
from gpu_seatbelt.strata import StrataAdapterError, StrataElasticAdapter


def _status(
    *,
    cache: float | None = None,
    full: float | None = None,
    free: float | None = None,
    loaded: bool = True,
    elastic: bool = True,
    in_flight: int = 0,
) -> dict:
    vram = {"elastic": elastic}
    if cache is not None:
        vram["expert_cache_mib"] = cache
    if full is not None:
        vram["expert_cache_full_mib"] = full
    if free is not None:
        vram["vram_free_mib"] = free
    return {
        "loaded": loaded,
        "activity": {"in_flight": in_flight},
        "vram": vram,
    }


def test_mutations_are_disabled_by_default() -> None:
    adapter = StrataElasticAdapter(transport=lambda *args: {})
    with pytest.raises(StrataAdapterError, match="disabled"):
        asyncio.run(adapter.yield_expert_cache(
            reserve_mib=8000, min_reduction_mib=100, min_free_vram_mib=1000
        ))


def test_yield_requires_observed_cache_reduction_and_free_vram() -> None:
    states = [
        _status(cache=7000, full=8000, free=500),
        _status(cache=2000, full=8000, free=5000),
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, url, body))
        if method == "POST":
            return {"status": "ok", "expert_cache_mib": 2000,
                    "expert_cache_full_mib": 8000, "vram_free_mib": 5000}
        return states.pop(0) if len(states) > 1 else states[0]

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
    assert result["vram"]["expert_cache_mib"] == 2000
    assert ("POST", "http://127.0.0.1:8095/v1/vram", {"reserve_mib": 8000}) in calls


def test_restore_uses_null_reserve_and_verifies_loaded_elastic_cache() -> None:
    states = [
        _status(cache=7000, full=8000, free=500),
        _status(cache=6500, full=8000, free=800),
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, body))
        if method == "POST":
            return {"status": "ok"}
        return states.pop(0) if len(states) > 1 else states[0]

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )

    async def run():
        await adapter.capture_baseline()
        return await adapter.restore_expert_cache(timeout=1)

    result = asyncio.run(run())
    assert result["vram"]["expert_cache_mib"] == 6500
    assert ("POST", {"reserve_mib": None}) in calls


def test_capture_baseline_primes_missing_status_metrics_with_startup_reserve() -> None:
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, url, body))
        if method == "GET":
            return _status()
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
            return _status()
        return {"status": "not loaded", "reserve_mib": None}

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    with pytest.raises(StrataAdapterError, match="startup VRAM reserve"):
        asyncio.run(adapter.capture_baseline())


def test_capture_baseline_requires_loaded_elastic_idle_status() -> None:
    adapter = StrataElasticAdapter(
        enabled=True,
        transport=lambda method, url, body, timeout: _status(
            cache=8000, full=8000, loaded=False
        ),
    )
    with pytest.raises(StrataAdapterError, match="model is loaded"):
        asyncio.run(adapter.capture_baseline())


def test_fault_recovery_uses_full_capacity_not_old_process_baseline() -> None:
    states = [
        _status(cache=1024, full=8000),
        _status(cache=7200, full=8000),
    ]
    calls = []

    def transport(method, url, body, timeout):
        calls.append((method, body))
        if method == "POST":
            return {"status": "ok"}
        return states.pop(0) if len(states) > 1 else states[0]

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )
    result = asyncio.run(adapter.recover_expert_cache(timeout=1))
    assert result["vram"]["expert_cache_mib"] == 7200
    assert adapter.baseline_cache_mib == 8000
    assert ("POST", {"reserve_mib": None}) in calls


def test_fault_recovery_primes_missing_status_metrics_after_restart() -> None:
    calls = []
    status_states = [
        _status(),
        _status(cache=7300, full=8030),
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
        return status_states.pop(0) if len(status_states) > 1 else status_states[0]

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
        return _status()

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    with pytest.raises(StrataAdapterError, match="did not provide verifiable capacity"):
        asyncio.run(adapter.recover_expert_cache(timeout=1))

    assert calls == [
        ("GET", None),
        ("POST", {"reserve_mib": None}),
    ]


def test_fault_recovery_refuses_inflight_or_unloaded_strata() -> None:
    adapter = StrataElasticAdapter(
        enabled=True,
        transport=lambda *args: _status(cache=1024, full=8000, in_flight=1),
    )
    with pytest.raises(StrataAdapterError, match="no in-flight"):
        asyncio.run(adapter.recover_expert_cache(timeout=1))


def test_capture_baseline_clamps_small_capacity_overread() -> None:
    adapter = StrataElasticAdapter(
        enabled=True,
        transport=lambda *args: _status(cache=8016, full=8000),
    )
    baseline = asyncio.run(adapter.capture_baseline())
    assert baseline == 8000
    assert adapter.baseline_cache_mib == 8000


def test_capture_baseline_rejects_capacity_overread_above_tolerance() -> None:
    adapter = StrataElasticAdapter(
        enabled=True,
        transport=lambda *args: _status(cache=8017, full=8000),
    )
    with pytest.raises(StrataAdapterError, match="invalid Expert Cache"):
        asyncio.run(adapter.capture_baseline())


def test_yield_rejects_non_ok_vram_response_without_polling() -> None:
    calls = []

    def transport(method, url, body, timeout):
        calls.append(method)
        if method == "POST":
            return {"status": "not loaded"}
        return _status(cache=8000, full=8000)

    adapter = StrataElasticAdapter(enabled=True, transport=transport)

    async def run():
        await adapter.capture_baseline()
        await adapter.yield_expert_cache(
            reserve_mib=8000, min_reduction_mib=1000,
            min_free_vram_mib=4000, timeout=0.05,
        )

    with pytest.raises(StrataAdapterError, match="apply the Expert Cache yield"):
        asyncio.run(run())
    assert calls == ["GET", "POST"]


def test_yield_fails_closed_when_loaded_flag_is_false_despite_stale_cache_values() -> None:
    states = [
        _status(cache=8000, full=8000),
        _status(cache=2000, full=8000, free=6000, loaded=False),
    ]

    def transport(method, url, body, timeout):
        if method == "POST":
            return {"status": "ok"}
        return states.pop(0) if len(states) > 1 else states[0]

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )

    async def run():
        await adapter.capture_baseline()
        await adapter.yield_expert_cache(
            reserve_mib=8000, min_reduction_mib=1000,
            min_free_vram_mib=4000, timeout=0.02,
        )

    with pytest.raises(StrataAdapterError, match="was not verified"):
        asyncio.run(run())


def test_restore_fails_closed_when_model_is_unloaded_despite_full_stale_cache_values() -> None:
    states = [
        _status(cache=7000, full=8000),
        _status(cache=8000, full=8000, loaded=False),
    ]

    def transport(method, url, body, timeout):
        if method == "POST":
            return {"status": "ok"}
        return states.pop(0) if len(states) > 1 else states[0]

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )

    async def run():
        await adapter.capture_baseline()
        await adapter.restore_expert_cache(timeout=0.02)

    with pytest.raises(StrataAdapterError, match="was not verified"):
        asyncio.run(run())


def test_partial_yield_below_minimum_free_vram_is_rejected() -> None:
    states = [
        _status(cache=8000, full=8000),
        _status(cache=2000, full=8000, free=3000),
    ]

    def transport(method, url, body, timeout):
        if method == "POST":
            return {"status": "ok"}
        return states.pop(0) if len(states) > 1 else states[0]

    adapter = StrataElasticAdapter(
        enabled=True, poll_interval=0.001, transport=transport
    )

    async def run():
        await adapter.capture_baseline()
        await adapter.yield_expert_cache(
            reserve_mib=8000, min_reduction_mib=1000,
            min_free_vram_mib=4000, timeout=0.02,
        )

    with pytest.raises(StrataAdapterError, match="was not verified"):
        asyncio.run(run())


@pytest.mark.parametrize("status_code", [409, 503])
def test_http_conflict_and_unavailable_errors_are_wrapped(monkeypatch, status_code: int) -> None:
    def fail(*args, **kwargs):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:8095/v1/vram",
            status_code,
            "upstream error",
            {},
            io.BytesIO(b'{"error":{"message":"upstream error"}}'),
        )

    monkeypatch.setattr(strata_module.urllib.request, "urlopen", fail)
    with pytest.raises(StrataAdapterError, match=f"HTTP {status_code}"):
        strata_module._http_json(
            "POST", "http://127.0.0.1:8095/v1/vram", {"reserve_mib": 8000}, 1
        )


def test_non_finite_cache_metric_is_rejected() -> None:
    adapter = StrataElasticAdapter(
        enabled=True,
        transport=lambda *args: _status(cache=float("nan"), full=8000),
    )
    with pytest.raises(StrataAdapterError, match="finite numeric"):
        asyncio.run(adapter.capture_baseline())


def test_yield_rejects_zero_free_vram_floor() -> None:
    adapter = StrataElasticAdapter(enabled=True)
    with pytest.raises(ValueError, match="verification thresholds"):
        asyncio.run(
            adapter.yield_expert_cache(
                reserve_mib=8000,
                min_reduction_mib=1024,
                min_free_vram_mib=0,
            )
        )


@pytest.mark.parametrize(
    "message",
    [
        "the driver refused to release an expert-cache segment",
        "VRAM: refilling the cache failed: CUDA error",
    ],
)
def test_cache_residency_failure_is_marked_as_reload_required(
    monkeypatch, message: str
) -> None:
    body = json.dumps({"error": {"type": "invalid_request_error", "message": message}}).encode()

    def fail(*args, **kwargs):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:8095/v1/vram", 400, "Bad Request", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(strata_module.urllib.request, "urlopen", fail)
    with pytest.raises(StrataAdapterError, match="STRATA_CACHE_STATE_UNTRUSTED"):
        strata_module._http_json(
            "POST", "http://127.0.0.1:8095/v1/vram", {"reserve_mib": None}, 1
        )


def test_ordinary_strata_vram_400_does_not_require_cache_rebuild(monkeypatch) -> None:
    body = json.dumps(
        {"error": {"type": "invalid_request_error", "message": "Elastic VRAM is disabled"}}
    ).encode()

    def fail(*args, **kwargs):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:8095/v1/vram", 400, "Bad Request", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(strata_module.urllib.request, "urlopen", fail)
    with pytest.raises(StrataAdapterError, match="Elastic VRAM is disabled") as exc:
        strata_module._http_json(
            "POST", "http://127.0.0.1:8095/v1/vram", {"reserve_mib": None}, 1
        )
    assert "STRATA_CACHE_STATE_UNTRUSTED" not in str(exc.value)


def test_http_json_sends_optional_strata_bearer_key(monkeypatch) -> None:
    def fake_urlopen(request, timeout):
        assert request.get_header("Authorization") == "Bearer local-secret"
        return io.BytesIO(b'{"status":"ok"}')

    monkeypatch.setattr(strata_module.urllib.request, "urlopen", fake_urlopen)
    result = strata_module._http_json(
        "GET",
        "http://127.0.0.1:8095/v1/status",
        None,
        1,
        api_key="local-secret",
    )
    assert result == {"status": "ok"}


def test_strata_adapter_uses_configured_api_key(monkeypatch) -> None:
    def fake_urlopen(request, timeout):
        assert request.get_header("Authorization") == "Bearer adapter-secret"
        return io.BytesIO(b'{"loaded":true,"activity":{"in_flight":0},"vram":{"elastic":true}}')

    monkeypatch.setattr(strata_module.urllib.request, "urlopen", fake_urlopen)
    adapter = StrataElasticAdapter(
        enabled=True, api_key="adapter-secret"
    )
    result = asyncio.run(adapter.read_status())
    assert result["loaded"] is True

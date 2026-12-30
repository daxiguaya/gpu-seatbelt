"""Opt-in Strata Elastic VRAM adapter with observed-state verification."""

from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any


JsonObject = dict[str, Any]
Transport = Callable[[str, str, JsonObject | None, float], JsonObject]


class StrataAdapterError(RuntimeError):
    """Raised when Strata cannot be controlled or verified safely."""


CACHE_STATE_UNTRUSTED_MARKER = "STRATA_CACHE_STATE_UNTRUSTED"
_CACHE_STATE_FAILURES = (
    "the driver refused to release an expert-cache segment",
    "refilling the cache failed",
)


def _http_json(
    method: str,
    url: str,
    body: JsonObject | None,
    timeout: float,
    *,
    api_key: str | None = None,
) -> JsonObject:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        body_text = raw.decode("utf-8", errors="replace").strip()
        try:
            error_payload = json.loads(body_text) if body_text else {}
        except json.JSONDecodeError:
            error_payload = {}
        error = error_payload.get("error") if isinstance(error_payload, dict) else None
        message = (
            error.get("message")
            if isinstance(error, dict) and isinstance(error.get("message"), str)
            else error_payload.get("message")
            if isinstance(error_payload, dict) and isinstance(error_payload.get("message"), str)
            else body_text
        )
        detail = message or str(exc.reason)
        if (
            exc.code == 400
            and url.rstrip("/").endswith("/v1/vram")
            and any(marker in detail.lower() for marker in _CACHE_STATE_FAILURES)
        ):
            raise StrataAdapterError(
                f"{CACHE_STATE_UNTRUSTED_MARKER}: {detail}"
            ) from exc
        raise StrataAdapterError(
            f"{method} {url} returned HTTP {exc.code}: {detail}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StrataAdapterError(f"{method} {url} failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise StrataAdapterError(f"{method} {url} returned a non-object JSON response")
    return payload


def _values_for_key(value: Any, wanted: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() == wanted:
                found.append(child)
            found.extend(_values_for_key(child, wanted))
    elif isinstance(value, list):
        for child in value:
            found.extend(_values_for_key(child, wanted))
    return found


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _number(payload: JsonObject, key: str) -> float:
    values = _values_for_key(payload, key)
    if len(values) != 1 or not _is_finite_number(values[0]):
        raise StrataAdapterError(f"status must contain exactly one finite numeric {key!r} field")
    return float(values[0])


def _loaded_elastic_idle(payload: JsonObject) -> bool:
    """Require the live model, Elastic VRAM support, and an idle inference queue."""
    return (
        _values_for_key(payload, "loaded") == [True]
        and _values_for_key(payload, "elastic") == [True]
        and _number(payload, "in_flight") == 0
    )


def _require_vram_success(payload: JsonObject, operation: str) -> None:
    # Strata documents HTTP 200 with status='not loaded' as a non-operation.
    if payload.get("status") != "ok":
        status = payload.get("status", "missing")
        raise StrataAdapterError(f"Strata did not {operation}: VRAM endpoint status={status!r}")


class StrataElasticAdapter:
    """Controls /v1/vram only when explicitly enabled; verifies /v1/status."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8095",
        *,
        enabled: bool = False,
        timeout: float = 5.0,
        poll_interval: float = 0.5,
        api_key: str | None = None,
        transport: Transport = _http_json,
    ) -> None:
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("timeout and poll_interval must be positive")
        if api_key is not None and not isinstance(api_key, str):
            raise TypeError("Strata API key must be a string")
        self.base_url = base_url.rstrip("/")
        self.enabled = enabled
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.api_key = api_key.strip() if api_key and api_key.strip() else None
        self.transport = transport
        self._baseline_cache_mib: float | None = None

    async def _request(
        self, method: str, path: str, body: JsonObject | None = None
    ) -> JsonObject:
        if self.transport is _http_json:
            return await asyncio.to_thread(
                _http_json,
                method,
                f"{self.base_url}{path}",
                body,
                self.timeout,
                api_key=self.api_key,
            )
        return await asyncio.to_thread(
            self.transport, method, f"{self.base_url}{path}", body, self.timeout
        )

    async def read_status(self) -> JsonObject:
        return await self._request("GET", "/v1/status")

    async def is_healthy(self) -> bool:
        status = await self.read_status()
        return _loaded_elastic_idle(status)

    @property
    def baseline_cache_mib(self) -> float | None:
        return self._baseline_cache_mib

    async def wait_until_idle(self, *, timeout: float = 120.0) -> JsonObject:
        return await self._wait_for(
            lambda status: _number(status, "in_flight") == 0,
            timeout,
            "Strata still has in-flight requests",
        )

    async def is_cache_restored(self, *, minimum_ratio: float = 0.9) -> bool:
        if self._baseline_cache_mib is None:
            raise StrataAdapterError("capture the initial Strata cache baseline first")
        status = await self.read_status()
        return (
            _loaded_elastic_idle(status)
            and _number(status, "expert_cache_mib")
            >= self._baseline_cache_mib * minimum_ratio
        )

    async def capture_baseline(self) -> float:
        status = await self.read_status()
        if not _loaded_elastic_idle(status):
            raise StrataAdapterError(
                "cannot capture Strata VRAM baseline unless the model is loaded, Elastic-enabled, and idle"
            )
        cache_values = _values_for_key(status, "expert_cache_mib")
        full_values = _values_for_key(status, "expert_cache_full_mib")
        if not cache_values or not full_values:
            measured = await self._request(
                "POST", "/v1/vram", {"reserve_mib": None}
            )
            _require_vram_success(measured, "apply the startup VRAM reserve while capturing baseline")
            cache = _number(measured, "expert_cache_mib")
            full = _number(measured, "expert_cache_full_mib")
            _number(measured, "vram_free_mib")
        else:
            cache = _number(status, "expert_cache_mib")
            full = _number(status, "expert_cache_full_mib")
        if cache <= 0 or full <= 0 or cache > full + 16:
            raise StrataAdapterError("Strata returned invalid Expert Cache baseline values")
        self._baseline_cache_mib = min(cache, full)
        return self._baseline_cache_mib

    async def recover_expert_cache(
        self, *, minimum_restore_ratio: float = 0.9, timeout: float = 60.0
    ) -> JsonObject:
        """Restore cache from a faulted state using the engine's full configured capacity."""
        self._require_enabled()
        if not 0 < minimum_restore_ratio <= 1:
            raise ValueError("minimum_restore_ratio must be in (0, 1]")
        before = await self.read_status()
        if not _loaded_elastic_idle(before):
            raise StrataAdapterError(
                "recovery requires a loaded Elastic Strata engine with no in-flight requests"
            )
        try:
            full = _number(before, "expert_cache_full_mib")
            current = _number(before, "expert_cache_mib")
        except StrataAdapterError as status_error:
            # A freshly restarted Strata engine may report only "elastic" in
            # /v1/status until its VRAM endpoint has initialized the cache
            # accounting. Recovery already intends to restore the startup
            # reserve, so use that documented operation to prime the metrics.
            response = await self._request(
                "POST", "/v1/vram", {"reserve_mib": None}
            )
            try:
                _require_vram_success(response, "initialize VRAM metrics during fault recovery")
            except StrataAdapterError as response_status_error:
                raise response_status_error from status_error
            try:
                full = _number(response, "expert_cache_full_mib")
                current = _number(response, "expert_cache_mib")
                _number(response, "vram_free_mib")
            except StrataAdapterError as response_error:
                raise StrataAdapterError(
                    "Strata status omitted Expert Cache metrics and the VRAM "
                    "initialization response did not provide verifiable capacity"
                ) from response_error
        else:
            response = await self._request(
                "POST", "/v1/vram", {"reserve_mib": None}
            )
            _require_vram_success(response, "restore the Expert Cache during fault recovery")
        if full <= 0 or current <= 0 or current > full + 16:
            raise StrataAdapterError("Strata returned invalid Expert Cache capacity values")
        restored = await self._wait_for(
            lambda status: (
                _values_for_key(status, "loaded") == [True]
                and _values_for_key(status, "elastic") == [True]
                and _number(status, "in_flight") == 0
                and _number(status, "expert_cache_full_mib") >= full * 0.99
                and _number(status, "expert_cache_mib") >= full * minimum_restore_ratio
            ),
            timeout,
            "fault recovery could not verify the restored Strata Expert Cache",
        )
        self._baseline_cache_mib = full
        return restored

    async def yield_expert_cache(
        self,
        *,
        reserve_mib: int,
        min_reduction_mib: float,
        min_free_vram_mib: float,
        timeout: float = 30.0,
    ) -> JsonObject:
        self._require_enabled()
        if (
            isinstance(reserve_mib, bool)
            or not isinstance(reserve_mib, int)
            or reserve_mib < 0
            or not _is_finite_number(min_reduction_mib)
            or min_reduction_mib <= 0
            or not _is_finite_number(min_free_vram_mib)
            or min_free_vram_mib <= 0
        ):
            raise ValueError("invalid VRAM verification thresholds")
        if self._baseline_cache_mib is None:
            await self.capture_baseline()
        response = await self._request(
            "POST", "/v1/vram", {"reserve_mib": reserve_mib}
        )
        _require_vram_success(response, "apply the Expert Cache yield request")
        return await self._wait_for(
            lambda status: (
                _loaded_elastic_idle(status)
                and _number(status, "expert_cache_mib")
                <= self._baseline_cache_mib - min_reduction_mib
                and _number(status, "vram_free_mib") >= min_free_vram_mib
            ),
            timeout,
            "Strata Expert Cache yield / free VRAM was not verified",
        )

    async def restore_expert_cache(
        self, *, minimum_restore_ratio: float = 0.9, timeout: float = 45.0
    ) -> JsonObject:
        self._require_enabled()
        if self._baseline_cache_mib is None:
            raise StrataAdapterError("capture the initial Strata cache baseline before restore")
        if not 0 < minimum_restore_ratio <= 1:
            raise ValueError("minimum_restore_ratio must be in (0, 1]")
        response = await self._request("POST", "/v1/vram", {"reserve_mib": None})
        _require_vram_success(response, "restore the Expert Cache")
        return await self._wait_for(
            lambda status: (
                _loaded_elastic_idle(status)
                and _number(status, "expert_cache_mib")
                >= self._baseline_cache_mib * minimum_restore_ratio
            ),
            timeout,
            "Strata Expert Cache restoration was not verified",
        )

    async def _wait_for(
        self, predicate: Callable[[JsonObject], bool], timeout: float, message: str
    ) -> JsonObject:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                status = await self.read_status()
                if predicate(status):
                    return status
                last_error = None
            except StrataAdapterError as exc:
                last_error = exc
            await asyncio.sleep(min(self.poll_interval, max(0.0, deadline - time.monotonic())))
        detail = f": {last_error}" if last_error else ""
        raise StrataAdapterError(f"{message}{detail}")

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise StrataAdapterError(
                "mutating Strata operations are disabled; construct with enabled=True explicitly"
            )

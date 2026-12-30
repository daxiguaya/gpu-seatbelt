"""Read-only HTTP probes for Strata and ComfyUI.

This module deliberately exposes GET-only operations. It never changes model,
queue, VRAM, or application state.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urljoin


@dataclass(slots=True)
class ProbeResult:
    service: str
    ok: bool
    url: str
    http_status: int | None
    elapsed_ms: float
    data: dict[str, Any] | list[Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _get_json(
    base_url: str, path: str, timeout: float, *, api_key: str | None = None
) -> ProbeResult:
    url = urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    started = time.perf_counter()
    headers = {"Accept": "application/json", "User-Agent": "GPU-Seatbelt/0.1"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
        elapsed = (time.perf_counter() - started) * 1000
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return ProbeResult(
                service="",
                ok=False,
                url=url,
                http_status=status,
                elapsed_ms=round(elapsed, 1),
                error=f"Invalid JSON response: {exc}",
            )
        if not isinstance(payload, (dict, list)):
            return ProbeResult(
                service="",
                ok=False,
                url=url,
                http_status=status,
                elapsed_ms=round(elapsed, 1),
                error="Expected a JSON object or array",
            )
        return ProbeResult(
            service="",
            ok=True,
            url=url,
            http_status=status,
            elapsed_ms=round(elapsed, 1),
            data=payload,
        )
    except urllib.error.HTTPError as exc:
        elapsed = (time.perf_counter() - started) * 1000
        return ProbeResult(
            service="",
            ok=False,
            url=url,
            http_status=exc.code,
            elapsed_ms=round(elapsed, 1),
            error=f"HTTP {exc.code}: {exc.reason}",
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        elapsed = (time.perf_counter() - started) * 1000
        reason = getattr(exc, "reason", exc)
        return ProbeResult(
            service="",
            ok=False,
            url=url,
            http_status=None,
            elapsed_ms=round(elapsed, 1),
            error=f"{type(reason).__name__}: {reason}",
        )


def probe_strata(
    base_url: str, timeout: float = 3.0, *, api_key: str | None = None
) -> ProbeResult:
    """Read Strata's status endpoint; never sends a mutating request."""
    result = _get_json(base_url, "/v1/status", timeout, api_key=api_key)
    result.service = "strata"
    return result


def probe_comfyui(base_url: str, timeout: float = 3.0) -> ProbeResult:
    """Read ComfyUI's queue endpoint; never submits or interrupts a prompt."""
    result = _get_json(base_url, "/queue", timeout)
    result.service = "comfyui"
    return result


def _find_values(value: Any, wanted: set[str], prefix: str = "") -> dict[str, Any]:
    """Find known fields without assuming a particular API response nesting."""
    found: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else key
            if key.lower() in wanted and not isinstance(child, (dict, list)):
                found[path] = child
            found.update(_find_values(child, wanted, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.update(_find_values(child, wanted, f"{prefix}[{index}]"))
    return found


def summarize_strata(result: ProbeResult) -> dict[str, Any]:
    if not result.ok or result.data is None:
        return {"reachable": False, "error": result.error}
    fields = _find_values(
        result.data,
        {
            "loaded",
            "auto_load",
            "in_flight",
            "expert_cache_mib",
            "expert_cache_full_mib",
            "vram_free_mib",
            "reserve_mib",
        },
    )
    return {"reachable": True, "observed_fields": fields}


def summarize_comfyui(result: ProbeResult) -> dict[str, Any]:
    if not result.ok or result.data is None:
        return {"reachable": False, "error": result.error}
    payload = result.data if isinstance(result.data, dict) else {}
    running = payload.get("queue_running")
    pending = payload.get("queue_pending")
    running_count = len(running) if isinstance(running, list) else None
    pending_count = len(pending) if isinstance(pending, list) else None
    return {
        "reachable": True,
        "running_count": running_count,
        "pending_count": pending_count,
        "queue_idle": (
            running_count == 0 and pending_count == 0
            if running_count is not None and pending_count is not None
            else None
        ),
    }

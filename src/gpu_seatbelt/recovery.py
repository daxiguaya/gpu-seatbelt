"""Explicit, fail-closed recovery from a persisted GPU ownership fault."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.probes import probe_comfyui
from gpu_seatbelt.remote_gate import ProxyGateClient
from gpu_seatbelt.state import SeatState
from gpu_seatbelt.strata import CACHE_STATE_UNTRUSTED_MARKER, StrataElasticAdapter


class RecoveryError(RuntimeError):
    """Raised when fault recovery cannot prove safe Strata ownership."""


def _is_zero_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _is_nonnegative_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _numeric_field(payload: Any, name: str) -> int | float | None:
    """Return one unambiguous numeric field from a nested status payload."""
    matches: list[int | float] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key == name:
                    if isinstance(child, (int, float)) and not isinstance(child, bool):
                        matches.append(child)
                    else:
                        visit(child)
                else:
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(payload)
    return matches[0] if len(matches) == 1 else None


def _write_state(path: Path, state: SeatState, *, reason: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            payload: dict[str, Any] = {"version": 1, "state": state.value}
            if reason:
                payload["reason"] = reason
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _require_comfyui_stopped(base_url: str, timeout: float) -> None:
    result = probe_comfyui(base_url, timeout)
    if result.ok or result.http_status is not None:
        raise RecoveryError("ComfyUI is reachable; stop ComfyUI before fault recovery")
    error = (result.error or "").lower()
    refused = (
        "connection refused" in error
        or "actively refused" in error
        or "winerror 10061" in error
    )
    if not refused:
        raise RecoveryError(
            f"ComfyUI stop could not be verified (not a connection-refused result): {result.error}"
        )


def _require_gate_open(result: dict[str, Any]) -> None:
    """Verify admission is open without assuming no request raced the health read."""
    if (
        result.get("accepting_generations") is not True
        or not _is_nonnegative_count(result.get("in_flight"))
        or not _is_nonnegative_count(result.get("waiters"))
    ):
        raise RecoveryError("Proxy Gate open state could not be verified")


async def recover_faulted_to_strata(
    *,
    lock: InterProcessLock,
    state_path: str | Path,
    strata: StrataElasticAdapter,
    comfyui_url: str,
    proxy_gate: ProxyGateClient,
    minimum_restore_ratio: float = 0.9,
    timeout: float = 60.0,
    gate_drain_timeout: float = 120.0,
    engine_reloaded: bool = False,
) -> dict[str, Any]:
    """Recover only a FAULTED journal, then reopen admission after verification."""
    path = Path(state_path)
    if not 0 < minimum_restore_ratio <= 1 or timeout <= 0 or gate_drain_timeout <= 0:
        raise ValueError("invalid recovery thresholds or timeouts")

    await asyncio.to_thread(lock.acquire, 0.0)
    try:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RecoveryError(f"cannot read ownership journal: {exc}") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("version") != 1
            or payload.get("state") != SeatState.FAULTED.value
        ):
            raise RecoveryError("recovery is permitted only from a valid FAULTED journal")

        await proxy_gate.close_and_drain(timeout=gate_drain_timeout)
        gate_status = await proxy_gate.read_health()
        if (
            gate_status.get("accepting_generations") is not False
            or not _is_zero_count(gate_status.get("in_flight"))
            or not _is_zero_count(gate_status.get("waiters"))
        ):
            raise RecoveryError("Proxy Gate is not verified closed and drained")

        _require_comfyui_stopped(comfyui_url, min(timeout, 5.0))
        fault_reason = payload.get("reason", "")
        if (
            CACHE_STATE_UNTRUSTED_MARKER in str(fault_reason)
            and not engine_reloaded
        ):
            await strata.wait_until_idle(timeout=timeout)
            raise RecoveryError(
                "Strata reported an Expert Cache residency failure. ComfyUI is "
                "verified stopped and Strata is idle. Stop any direct Strata clients, "
                "unload and load the model in Strata, then rerun recovery with "
                "--engine-reloaded."
            )

        if not await strata.is_healthy():
            raise RecoveryError("Strata is not loaded, Elastic-enabled, and idle")

        try:
            restored = await strata.recover_expert_cache(
                minimum_restore_ratio=minimum_restore_ratio, timeout=timeout
            )
        except Exception as exc:
            if CACHE_STATE_UNTRUSTED_MARKER in str(exc):
                updated_reason = f"{fault_reason}; recovery: {exc}".strip("; ")
                _write_state(path, SeatState.FAULTED, reason=updated_reason)
            raise
        if not await strata.is_healthy():
            raise RecoveryError("Strata health changed after Expert Cache restoration")
        _require_comfyui_stopped(comfyui_url, min(timeout, 5.0))

        _write_state(path, SeatState.STRATA_ACTIVE)
        try:
            await proxy_gate.open()
            opened = await proxy_gate.read_health()
            # Requests may legitimately enter immediately after open(). A
            # non-zero in_flight/waiters count is therefore not a recovery
            # failure; validate counter types/ranges, not that they stay zero.
            _require_gate_open(opened)
        except Exception:
            try:
                await proxy_gate.close_and_drain(timeout=gate_drain_timeout)
            finally:
                _write_state(path, SeatState.FAULTED, reason=str(fault_reason) or None)
            raise

        return {
            "state": SeatState.STRATA_ACTIVE.value,
            "expert_cache_mib": _numeric_field(restored, "expert_cache_mib"),
            "expert_cache_full_mib": _numeric_field(restored, "expert_cache_full_mib"),
            "proxy_gate_accepting": True,
        }
    finally:
        lock.release()

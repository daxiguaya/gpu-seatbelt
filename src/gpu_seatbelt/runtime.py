"""Runtime composition for the ComfyUI PromptExecutor Guard."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gpu_seatbelt.comfyui import ComfyUIAdapter
from gpu_seatbelt.comfyui_guard import ComfyUIGuard
from gpu_seatbelt.coordinator import HandoffCoordinator, HandoffSteps
from gpu_seatbelt.locking import InterProcessLock
from gpu_seatbelt.remote_gate import ProxyGateClient
from gpu_seatbelt.strata import StrataElasticAdapter


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    strata_url: str
    comfyui_url: str
    proxy_control_url: str
    proxy_control_token: str
    lock_path: Path
    state_path: Path | None = None
    strata_api_key: str | None = None
    reserve_mib: int = 8000
    min_cache_reduction_mib: float = 1024.0
    min_free_vram_mib: float = 4096.0
    min_comfyui_release_mib: float = 64.0
    cache_restore_ratio: float = 0.9
    operation_timeout: float = 60.0
    gate_drain_timeout: float = 120.0

    def __post_init__(self) -> None:
        if not isinstance(self.proxy_control_token, str) or not self.proxy_control_token.strip():
            raise ValueError("proxy_control_token must not be empty")
        if self.strata_api_key is not None and not isinstance(self.strata_api_key, str):
            raise ValueError("strata_api_key must be a string when configured")
        if (
            isinstance(self.reserve_mib, bool)
            or not isinstance(self.reserve_mib, int)
            or self.reserve_mib < 0
        ):
            raise ValueError("reserve_mib must be a non-negative integer")
        numeric_options = {
            "min_cache_reduction_mib": self.min_cache_reduction_mib,
            "min_free_vram_mib": self.min_free_vram_mib,
            "min_comfyui_release_mib": self.min_comfyui_release_mib,
            "cache_restore_ratio": self.cache_restore_ratio,
            "operation_timeout": self.operation_timeout,
            "gate_drain_timeout": self.gate_drain_timeout,
        }
        for name, value in numeric_options.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} must be a finite number")
        if self.min_cache_reduction_mib <= 0 or self.min_free_vram_mib <= 0:
            raise ValueError("invalid Strata VRAM verification thresholds")
        if self.min_comfyui_release_mib <= 0:
            raise ValueError("min_comfyui_release_mib must be positive")
        if not 0 < self.cache_restore_ratio <= 1:
            raise ValueError("cache_restore_ratio must be in (0, 1]")
        if self.operation_timeout <= 0 or self.gate_drain_timeout <= 0:
            raise ValueError("timeouts must be positive")


def load_runtime_config(path: str | Path) -> RuntimeConfig:
    config_path = Path(path)
    payload: Any = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("runtime config must be a JSON object")

    reserve_mib = payload.get("reserve_mib", 8000)
    if isinstance(reserve_mib, bool) or not isinstance(reserve_mib, int):
        raise TypeError("reserve_mib in runtime config must be a JSON integer")

    def finite_number(name: str, default: float) -> float:
        value = payload.get(name, default)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"{name} in runtime config must be a finite number")
        return float(value)

    strata_api_key = payload.get("strata_api_key")
    if strata_api_key == "":
        strata_api_key = None

    return RuntimeConfig(
        strata_url=payload.get("strata_url", "http://127.0.0.1:8095"),
        comfyui_url=payload.get("comfyui_url", "http://127.0.0.1:8188"),
        proxy_control_url=payload.get("proxy_control_url", "http://127.0.0.1:8096"),
        proxy_control_token=payload["proxy_control_token"],
        lock_path=Path(payload.get(
            "lock_path", r"E:/AI/Data/GPUSeatbelt/gpu-seatbelt.lock"
        )),
        state_path=Path(payload["state_path"]) if payload.get("state_path") else None,
        strata_api_key=strata_api_key,
        reserve_mib=reserve_mib,
        min_cache_reduction_mib=finite_number("min_cache_reduction_mib", 1024),
        min_free_vram_mib=finite_number("min_free_vram_mib", 4096),
        min_comfyui_release_mib=finite_number("min_comfyui_release_mib", 64),
        cache_restore_ratio=finite_number("cache_restore_ratio", 0.9),
        operation_timeout=finite_number("operation_timeout", 60),
        gate_drain_timeout=finite_number("gate_drain_timeout", 120),
    )


@dataclass(slots=True)
class HandoffRuntime:
    coordinator: HandoffCoordinator
    guard: ComfyUIGuard
    strata: StrataElasticAdapter
    comfyui: ComfyUIAdapter
    proxy_gate: ProxyGateClient

    async def activate(self) -> None:
        try:
            if self.coordinator.machine.state.value != "strata_active":
                raise RuntimeError("persisted GPU ownership is faulted; manual recovery required")
            if not await self.strata.is_healthy():
                raise RuntimeError("Strata is not healthy or still has in-flight requests")
            await self.strata.capture_baseline()
            self.coordinator.persist_stable_state()
            await self.proxy_gate.open()
            self.guard.complete_startup()
        except BaseException as exc:
            # Cancellation can race the remote /gate/open request. Close the
            # remote gate and persist FAULTED before allowing startup to unwind.
            close_failure = ""
            try:
                await self.proxy_gate.close_and_drain(timeout=120.0)
            except Exception as close_exc:  # noqa: BLE001
                close_failure = f"; proxy gate closure also failed: {close_exc}"
            reason = f"{type(exc).__name__}: {exc}{close_failure}"
            try:
                self.coordinator.mark_faulted(f"startup activation failed: {reason}")
            finally:
                self.guard.fail_startup(reason)
            raise


def _write_fault_state(config: RuntimeConfig, reason: str) -> None:
    path = config.state_path or config.lock_path.with_name(
        config.lock_path.name + ".state.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "state": "faulted", "reason": reason}, stream)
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


def build_runtime(
    config: RuntimeConfig, executor_class: type, queue_class: type
) -> HandoffRuntime:
    strata = StrataElasticAdapter(
        config.strata_url, enabled=True, api_key=config.strata_api_key
    )
    comfyui = ComfyUIAdapter(config.comfyui_url, enabled=True)
    proxy_gate = ProxyGateClient(config.proxy_control_url, token=config.proxy_control_token)
    # Close admission before installing the executor hook. If bootstrap fails,
    # the proxy remains closed instead of silently running without the Guard.
    try:
        proxy_gate.close_now()
    except Exception as exc:
        _write_fault_state(
            config, f"proxy gate unavailable during Guard startup: {type(exc).__name__}: {exc}"
        )
        raise
    guard = ComfyUIGuard()
    # PromptQueue may start consuming work before the asynchronous activation
    # task below completes. Install the barrier before exposing the hooks.
    guard.begin_startup()

    async def drain_strata() -> bool:
        await strata.wait_until_idle(timeout=config.gate_drain_timeout)
        await strata.capture_baseline()
        return True

    async def yield_strata() -> bool:
        await strata.yield_expert_cache(
            reserve_mib=config.reserve_mib,
            min_reduction_mib=config.min_cache_reduction_mib,
            min_free_vram_mib=config.min_free_vram_mib,
            timeout=config.operation_timeout,
        )
        return True

    async def verify_comfyui_ready() -> bool:
        return await comfyui.cuda_free_mib() >= config.min_free_vram_mib

    async def drain_comfyui() -> bool:
        return await guard.execution_idle()

    async def release_comfyui() -> bool:
        await comfyui.free_models_and_verify(
            minimum_free_increase_mib=config.min_comfyui_release_mib,
            timeout=config.operation_timeout,
            queue_safe=guard.execution_idle,
        )
        return True

    async def restore_strata() -> bool:
        await strata.restore_expert_cache(timeout=config.operation_timeout)
        return True

    async def verify_strata_ready() -> bool:
        return await strata.is_cache_restored(
            minimum_ratio=config.cache_restore_ratio
        )

    steps = HandoffSteps(
        drain_strata=drain_strata,
        yield_strata=yield_strata,
        verify_comfyui_ready=verify_comfyui_ready,
        drain_comfyui=drain_comfyui,
        release_comfyui=release_comfyui,
        restore_strata=restore_strata,
        verify_strata_ready=verify_strata_ready,
    )
    coordinator = HandoffCoordinator(
        InterProcessLock(config.lock_path),
        steps,
        proxy_gate,
        gate_drain_timeout=config.gate_drain_timeout,
        state_path=config.state_path,
    )
    try:
        guard.install(executor_class, queue_class, coordinator)
    except Exception as exc:
        try:
            coordinator.mark_faulted(
                f"ComfyUI Guard installation failed: {type(exc).__name__}: {exc}"
            )
        finally:
            guard.fail_startup(f"Guard installation failed: {type(exc).__name__}: {exc}")
        raise
    return HandoffRuntime(coordinator, guard, strata, comfyui, proxy_gate)


def install_from_config(
    path: str | Path, executor_class: type, queue_class: type
) -> HandoffRuntime:
    return build_runtime(load_runtime_config(path), executor_class, queue_class)

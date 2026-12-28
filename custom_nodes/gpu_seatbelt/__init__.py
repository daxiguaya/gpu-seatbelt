"""GPU Seatbelt ComfyUI custom-node bootstrap.

Set GPU_SEATBELT_CONFIG to the JSON runtime config path before starting
ComfyUI. Activation is scheduled on ComfyUI's existing event loop because
custom nodes are imported from inside nodes.init_extra_nodes().
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from pathlib import Path

logger = logging.getLogger("gpu-seatbelt")
_config_path = Path(
    os.environ.get(
        "GPU_SEATBELT_CONFIG",
        r"E:/AI/Applications/GPUSeatbelt/config.json",
    )
)
_state_path = Path(
    os.environ.get(
        "GPU_SEATBELT_STATE_FILE",
        r"E:/AI/Data/GPUSeatbelt/gpu-seatbelt.lock.state.json",
    )
)


def _mark_startup_fault(reason: str) -> None:
    _state_path.parent.mkdir(parents=True, exist_ok=True)
    _state_path.write_text(
        json.dumps({"version": 1, "state": "faulted", "reason": reason}),
        encoding="utf-8",
    )
    token = os.environ.get("GPU_SEATBELT_PROXY_TOKEN")
    if token:
        request = urllib.request.Request(
            "http://127.0.0.1:8096/__seatbelt/gate/close",
            data=b'{"timeout":120}',
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=130):
                pass
        except Exception:
            logger.exception("Could not close running GPU Seatbelt proxy during startup failure")


if _config_path.is_file():
    try:
        import execution

        from gpu_seatbelt.runtime import install_from_config

        _runtime = install_from_config(
            _config_path, execution.PromptExecutor, execution.PromptQueue
        )

        async def _activate_runtime() -> None:
            try:
                await _runtime.activate()
                logger.warning("GPU Seatbelt Guard installed and proxy admission activated")
            except Exception:
                logger.exception("GPU Seatbelt startup activation failed; proxy remains closed")

        asyncio.get_running_loop().create_task(_activate_runtime())
    except Exception as exc:
        _mark_startup_fault(f"ComfyUI Guard bootstrap failed: {type(exc).__name__}: {exc}")
        raise
else:
    _mark_startup_fault(f"runtime config file not found: {_config_path}")
    logger.error("GPU Seatbelt Guard not installed; config file not found: %s", _config_path)

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

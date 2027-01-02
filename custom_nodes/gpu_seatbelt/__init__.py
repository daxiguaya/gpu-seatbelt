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
import tempfile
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
    # Close the remote admission gate before writing the journal. If disk I/O
    # fails, the proxy must still be closed.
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

    _state_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=_state_path.name + ".", suffix=".tmp", dir=_state_path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(
                {"version": 1, "state": "faulted", "reason": reason},
                stream,
                ensure_ascii=False,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, _state_path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _block_queue_locally(queue_class: type) -> bool:
    """Last-resort fallback that does not depend on importing gpu_seatbelt."""
    if getattr(queue_class, "_gpu_seatbelt_guard_installed", False):
        return False
    if getattr(queue_class, "_gpu_seatbelt_fail_closed", False):
        return False
    original_get = getattr(queue_class, "get", None)
    if not callable(original_get):
        raise TypeError("ComfyUI PromptQueue.get is unavailable")

    def blocked_get(queue, timeout=None):
        return None

    blocked_get._gpu_seatbelt_original = original_get
    blocked_get._gpu_seatbelt_fail_closed = True
    queue_class.get = blocked_get
    queue_class._gpu_seatbelt_fail_closed = True
    return True


def _fail_closed_startup(reason: str) -> None:
    # A missing or broken config must not leave ComfyUI accepting workflows
    # without the coordinator hook. Returning None from PromptQueue.get keeps
    # jobs queued while still allowing the worker to process maintenance flags.
    try:
        import execution

        try:
            from gpu_seatbelt.comfyui_guard import install_fail_closed_queue

            installed = install_fail_closed_queue(execution.PromptQueue)
        except Exception:
            logger.exception(
                "GPU Seatbelt package fallback unavailable; using local PromptQueue block"
            )
            installed = _block_queue_locally(execution.PromptQueue)

        logger.critical(
            "GPU Seatbelt startup failed; ComfyUI prompt queue is %s: %s",
            "blocked" if installed else "already protected",
            reason,
        )
    except Exception:
        logger.exception(
            "GPU Seatbelt could not install the fail-closed PromptQueue hook; "
            "manual intervention is required before running workflows"
        )

    try:
        _mark_startup_fault(reason)
    except Exception:
        logger.exception("Could not persist GPU Seatbelt FAULTED startup state")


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
            except asyncio.CancelledError:
                _runtime.guard.fail_startup("activation task was cancelled")
                raise
            except Exception as exc:
                _runtime.guard.fail_startup(f"{type(exc).__name__}: {exc}")
                logger.exception("GPU Seatbelt startup activation failed; proxy remains closed")

        asyncio.get_running_loop().create_task(_activate_runtime())
    except Exception as exc:
        _fail_closed_startup(
            f"ComfyUI Guard bootstrap failed: {type(exc).__name__}: {exc}"
        )
        raise
else:
    _fail_closed_startup(f"runtime config file not found: {_config_path}")
    logger.error("GPU Seatbelt Guard not installed; config file not found: %s", _config_path)

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

"""GPU Seatbelt ComfyUI custom-node bootstrap.

Set GPU_SEATBELT_CONFIG to the JSON runtime config path before starting
ComfyUI. This module intentionally fails import if configured but unable to
install the Guard; silently running unguarded would defeat GPU ownership safety.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

logger = logging.getLogger("gpu-seatbelt")

_config_path = Path(
    os.environ.get(
        "GPU_SEATBELT_CONFIG",
        r"E:/AI/Applications/GPUSeatbelt/config.json",
    )
)

if _config_path.is_file():
    import execution

    from gpu_seatbelt.runtime import install_from_config

    _runtime = install_from_config(_config_path, execution.PromptExecutor)
    asyncio.run(_runtime.activate())
    logger.warning("GPU Seatbelt Guard installed and proxy admission activated")
else:
    logger.warning(
        "GPU Seatbelt Guard not installed; config file not found: %s",
        _config_path,
    )

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

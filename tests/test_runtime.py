from __future__ import annotations

import json

import pytest

from gpu_seatbelt.runtime import RuntimeConfig, load_runtime_config


def test_runtime_config_rejects_missing_control_token() -> None:
    with pytest.raises(ValueError, match="proxy_control_token"):
        RuntimeConfig(
            strata_url="http://127.0.0.1:8095",
            comfyui_url="http://127.0.0.1:8188",
            proxy_control_url="http://127.0.0.1:8096",
            proxy_control_token=" ",
            lock_path=__import__("pathlib").Path("gpu.lock"),
        )


def test_load_runtime_config_uses_safe_local_defaults(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"proxy_control_token": "secret"}), encoding="utf-8")
    config = load_runtime_config(path)
    assert config.strata_url == "http://127.0.0.1:8095"
    assert config.proxy_control_url == "http://127.0.0.1:8096"
    assert config.lock_path.drive == "E:"

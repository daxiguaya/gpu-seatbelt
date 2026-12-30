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
    assert config.strata_api_key is None
    assert config.lock_path.drive == "E:"


def test_runtime_config_rejects_boolean_or_fractional_reserve_mib() -> None:
    from pathlib import Path

    base = {
        "strata_url": "http://127.0.0.1:8095",
        "comfyui_url": "http://127.0.0.1:8188",
        "proxy_control_url": "http://127.0.0.1:8096",
        "proxy_control_token": "secret",
        "lock_path": Path("gpu.lock"),
    }
    for invalid in (True, 8000.5):
        with pytest.raises(ValueError, match="reserve_mib"):
            RuntimeConfig(**base, reserve_mib=invalid)


@pytest.mark.parametrize("invalid", [True, float("nan"), float("inf")])
def test_load_runtime_config_rejects_invalid_reserve_and_threshold_values(
    tmp_path, invalid
) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"proxy_control_token": "secret", "min_free_vram_mib": invalid}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="min_free_vram_mib"):
        load_runtime_config(path)


def test_load_runtime_config_rejects_boolean_reserve_mib(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"proxy_control_token": "secret", "reserve_mib": True}),
        encoding="utf-8",
    )
    with pytest.raises(TypeError, match="reserve_mib"):
        load_runtime_config(path)


def test_load_runtime_config_reads_optional_strata_api_key(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"proxy_control_token": "secret", "strata_api_key": "strata-secret"}),
        encoding="utf-8",
    )
    assert load_runtime_config(path).strata_api_key == "strata-secret"

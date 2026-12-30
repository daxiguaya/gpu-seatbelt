from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from gpu_seatbelt.probes import (
    _get_json,
    probe_comfyui,
    probe_strata,
    summarize_comfyui,
    summarize_strata,
)


def _response(payload: object) -> MagicMock:
    response = MagicMock()
    response.status = 200
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = None
    return response


@patch("urllib.request.urlopen")
def test_strata_probe_uses_get_and_extracts_nested_fields(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _response({
        "loaded": True,
        "activity": {"in_flight": 0},
        "vram": {
            "expert_cache_mib": 2560,
            "expert_cache_full_mib": 8422,
            "vram_free_mib": 7652,
        },
    })
    result = probe_strata("http://127.0.0.1:8095")
    request = mock_urlopen.call_args.args[0]
    assert request.get_method() == "GET"
    assert request.full_url == "http://127.0.0.1:8095/v1/status"
    assert result.ok
    summary = summarize_strata(result)
    assert summary["observed_fields"]["activity.in_flight"] == 0
    assert summary["observed_fields"]["vram.expert_cache_mib"] == 2560


@patch("urllib.request.urlopen")
def test_comfyui_probe_counts_queue_items(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _response({
        "queue_running": [],
        "queue_pending": [[1, "prompt"], [2, "prompt"]],
    })
    result = probe_comfyui("http://127.0.0.1:8188")
    assert mock_urlopen.call_args.args[0].get_method() == "GET"
    assert summarize_comfyui(result) == {
        "reachable": True,
        "running_count": 0,
        "pending_count": 2,
        "queue_idle": False,
    }


@patch("urllib.request.urlopen")
def test_unavailable_service_is_reported_without_raising(mock_urlopen: MagicMock) -> None:
    mock_urlopen.side_effect = URLError("connection refused")
    result = probe_strata("http://127.0.0.1:8095")
    assert not result.ok
    assert result.http_status is None
    assert "connection refused" in (result.error or "")
    assert summarize_strata(result)["reachable"] is False


@patch("urllib.request.urlopen")
def test_invalid_json_is_reported(mock_urlopen: MagicMock) -> None:
    response = MagicMock()
    response.status = 200
    response.read.return_value = b"not-json"
    response.__enter__.return_value = response
    response.__exit__.return_value = None
    mock_urlopen.return_value = response
    result = _get_json("http://127.0.0.1:8095", "/v1/status", 1.0)
    assert not result.ok
    assert "Invalid JSON" in (result.error or "")


def test_unknown_comfyui_queue_shape_is_not_assumed_idle() -> None:
    from gpu_seatbelt.probes import ProbeResult

    result = ProbeResult("comfyui", True, "http://localhost/queue", 200, 1.0, data={"other": []})
    assert summarize_comfyui(result)["queue_idle"] is None


@patch("urllib.request.urlopen")
def test_strata_probe_sends_optional_bearer_key(mock_urlopen: MagicMock) -> None:
    mock_urlopen.return_value = _response({"loaded": True})
    result = probe_strata("http://127.0.0.1:8095", api_key="local-secret")
    request = mock_urlopen.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer local-secret"
    assert result.ok

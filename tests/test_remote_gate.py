from __future__ import annotations

import asyncio

import pytest

from gpu_seatbelt.remote_gate import ProxyGateClient, ProxyGateError


def test_close_and_drain_requires_closed_gate_and_zero_inflight(monkeypatch) -> None:
    client = ProxyGateClient(token="test-token")
    monkeypatch.setattr(
        client,
        "_post",
        lambda *args: {
            "ok": True,
            "accepting_generations": False,
            "in_flight": 0,
            "waiters": 3,
        },
    )
    asyncio.run(client.close_and_drain(timeout=1))


@pytest.mark.parametrize(
    "response",
    [
        {"ok": True, "accepting_generations": True, "in_flight": 0},
        {"ok": True, "accepting_generations": False, "in_flight": 1},
        {"ok": True, "accepting_generations": False, "in_flight": False},
        {"ok": True, "accepting_generations": False},
    ],
)
def test_close_and_drain_rejects_unverified_gate_state(monkeypatch, response) -> None:
    client = ProxyGateClient(token="test-token")
    monkeypatch.setattr(client, "_post", lambda *args: response)
    with pytest.raises(ProxyGateError, match="closed and drained"):
        asyncio.run(client.close_and_drain(timeout=1))


def test_open_requires_accepting_state(monkeypatch) -> None:
    client = ProxyGateClient(token="test-token")
    monkeypatch.setattr(
        client,
        "_post",
        lambda *args: {"ok": True, "accepting_generations": False},
    )
    with pytest.raises(ProxyGateError, match="verify open"):
        asyncio.run(client.open())


def test_close_now_verifies_closed_state(monkeypatch) -> None:
    client = ProxyGateClient(token="test-token")
    monkeypatch.setattr(
        client,
        "_post",
        lambda *args: {
            "ok": True,
            "accepting_generations": False,
            "in_flight": 0,
            "waiters": 0,
        },
    )
    client.close_now()

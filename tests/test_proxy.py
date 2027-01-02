from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from gpu_seatbelt.gate import StrataRequestGate
from gpu_seatbelt.proxy import create_proxy_app


class BytesStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self):
        yield self.body

    async def aclose(self) -> None:
        return None


def test_proxy_preserves_sse_and_releases_gate_after_stream() -> None:
    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-upstream": "strata"},
            stream=BytesStream(b"data: first\n\ndata: [DONE]\n\n"),
        )

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler))
    gate = StrataRequestGate()
    app = create_proxy_app("http://strata.local", gate, upstream_client=upstream_client)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={"model": "test", "messages": [], "stream": True},
            )
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["x-upstream"] == "strata"
            assert response.content == b"data: first\n\ndata: [DONE]\n\n"
            assert gate.in_flight == 0
    finally:
        asyncio.run(upstream_client.aclose())


def test_proxy_gates_generation_but_allows_status_reads() -> None:
    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=BytesStream(json.dumps({"path": request.url.path}).encode()),
        )

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler))
    gate = StrataRequestGate(request_wait_timeout=0.02, initially_open=False)
    app = create_proxy_app("http://strata.local", gate, upstream_client=upstream_client)
    try:
        with TestClient(app) as client:
            read = client.get("/v1/status")
            assert read.status_code == 200
            blocked = client.post("/v1/chat/completions", json={"messages": []})
            assert blocked.status_code == 504
            health = client.get("/__seatbelt/health")
            assert health.json()["accepting_generations"] is False
    finally:
        asyncio.run(upstream_client.aclose())




def test_authenticated_gate_control_endpoints() -> None:
    upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=BytesStream(b"{}"))
        )
    )
    gate = StrataRequestGate()
    app = create_proxy_app(
        "http://strata.local",
        gate,
        upstream_client=upstream_client,
        control_token="test-secret",
    )
    try:
        with TestClient(app) as client:
            denied = client.post("/__seatbelt/gate/close", json={"timeout": 1})
            assert denied.status_code == 401
            headers = {"Authorization": "Bearer test-secret"}
            closed = client.post(
                "/__seatbelt/gate/close", json={"timeout": 1}, headers=headers
            )
            assert closed.status_code == 200
            assert closed.json()["accepting_generations"] is False
            opened = client.post("/__seatbelt/gate/open", headers=headers)
            assert opened.status_code == 200
            assert opened.json()["accepting_generations"] is True
    finally:
        asyncio.run(upstream_client.aclose())


def test_proxy_blocks_unallowlisted_mutating_strata_endpoints() -> None:
    calls = []

    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, stream=BytesStream(b"{}"))

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler))
    app = create_proxy_app(
        "http://strata.local",
        StrataRequestGate(),
        upstream_client=upstream_client,
        control_token="secret",
    )
    try:
        with TestClient(app) as client:
            blocked = client.post("/v1/vram", json={"reserve_mib": 0})
            assert blocked.status_code == 404
            assert calls == []
    finally:
        asyncio.run(upstream_client.aclose())


def test_authenticated_gate_close_accepts_empty_body_with_default_timeout() -> None:
    gate = StrataRequestGate()
    app = create_proxy_app(
        "http://strata.local",
        gate,
        control_token="test-secret",
    )
    headers = {"Authorization": "Bearer test-secret"}
    with TestClient(app) as client:
        response = client.post("/__seatbelt/gate/close", content=b"", headers=headers)
        assert response.status_code == 200
        assert response.json()["accepting_generations"] is False
        assert gate.accepting is False


@pytest.mark.parametrize("body", [b"{", b"not-json"])
def test_gate_close_rejects_malformed_json_without_changing_gate(body: bytes) -> None:
    gate = StrataRequestGate()
    app = create_proxy_app("http://strata.local", gate, control_token="test-secret")
    headers = {"Authorization": "Bearer test-secret"}
    with TestClient(app) as client:
        response = client.post("/__seatbelt/gate/close", content=body, headers=headers)
        assert response.status_code == 400
        assert gate.accepting is True


@pytest.mark.parametrize("body", [b"null", b"[]", b'"text"', b"1"])
def test_gate_close_rejects_non_object_json_without_changing_gate(body: bytes) -> None:
    gate = StrataRequestGate()
    app = create_proxy_app("http://strata.local", gate, control_token="test-secret")
    headers = {"Authorization": "Bearer test-secret"}
    with TestClient(app) as client:
        response = client.post("/__seatbelt/gate/close", content=body, headers=headers)
        assert response.status_code == 422
        assert gate.accepting is True


@pytest.mark.parametrize(
    "body",
    [
        b'{"timeout": true}',
        b'{"timeout": "1"}',
        b'{"timeout": 0}',
        b'{"timeout": -1}',
        b'{"timeout": NaN}',
        b'{"timeout": Infinity}',
        b'{"timeout": 1e309}',
        b'{"timeout": ' + b"9" * 1000 + b'}',
    ],
)
def test_gate_close_rejects_invalid_timeout_without_changing_gate(body: bytes) -> None:
    gate = StrataRequestGate()
    app = create_proxy_app("http://strata.local", gate, control_token="test-secret")
    headers = {"Authorization": "Bearer test-secret"}
    with TestClient(app) as client:
        response = client.post("/__seatbelt/gate/close", content=body, headers=headers)
        assert response.status_code == 422
        assert gate.accepting is True


def test_gate_close_authorizes_before_parsing_request_body() -> None:
    gate = StrataRequestGate()
    app = create_proxy_app("http://strata.local", gate, control_token="test-secret")
    with TestClient(app) as client:
        response = client.post("/__seatbelt/gate/close", content=b"{")
        assert response.status_code == 401
        assert gate.accepting is True

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from gpu_seatbelt.gate import StrataRequestGate
from gpu_seatbelt.proxy import create_proxy_app


def test_proxy_preserves_sse_and_releases_gate_after_stream() -> None:
    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-upstream": "strata"},
            content=b"data: first\\n\\ndata: [DONE]\\n\\n",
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
            assert response.content == b"data: first\\n\\ndata: [DONE]\\n\\n"
            assert gate.in_flight == 0
    finally:
        import asyncio

        asyncio.run(upstream_client.aclose())


def test_proxy_gates_generation_but_allows_status_reads() -> None:
    async def upstream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": request.url.path})

    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler))
    gate = StrataRequestGate(request_wait_timeout=0.02)
    app = create_proxy_app("http://strata.local", gate, upstream_client=upstream_client)
    try:
        with TestClient(app) as client:
            asyncio_run(gate.close_and_drain())
            read = client.get("/v1/status")
            assert read.status_code == 200
            blocked = client.post("/v1/chat/completions", json={"messages": []})
            assert blocked.status_code == 504
            health = client.get("/__seatbelt/health")
            assert health.json()["accepting_generations"] is False
    finally:
        import asyncio

        asyncio.run(upstream_client.aclose())


def asyncio_run(coro) -> None:
    import asyncio

    asyncio.run(coro)

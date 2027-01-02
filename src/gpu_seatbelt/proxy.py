"""OpenAI-compatible Strata reverse proxy with full-response generation gating."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from gpu_seatbelt.gate import GateQueueFull, GateTimeout, StrataRequestGate


_GENERATION_PATHS = {
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/embeddings",
    "/v1/audio/speech",
    "/v1/audio/transcriptions",
    "/v1/images/generations",
    "/v1/images/edits",
}
_READ_ONLY_PATHS = {"/v1/models", "/v1/status", "/health", "/v1/health"}
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


def create_proxy_app(
    upstream_base_url: str,
    gate: StrataRequestGate,
    *,
    upstream_client: httpx.AsyncClient | None = None,
    connect_timeout: float = 10.0,
    control_token: str | None = None,
) -> FastAPI:
    """Create a streaming reverse proxy.

    Bind the returned app to loopback only. It intentionally has no remote
    authentication layer because it is designed as a local Open WebUI hop.
    """

    base_url = upstream_base_url.rstrip("/")
    owns_client = upstream_client is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if upstream_client is None:
            app.state.upstream = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=connect_timeout, read=None, write=60.0, pool=10.0),
                follow_redirects=False,
            )
        else:
            app.state.upstream = upstream_client
        try:
            yield
        finally:
            if owns_client:
                await app.state.upstream.aclose()

    app = FastAPI(title="GPU Seatbelt Strata Proxy", lifespan=lifespan)

    def authorize_control(request: Request) -> None:
        if control_token is None:
            raise HTTPException(status_code=404, detail="proxy control API is disabled")
        supplied = request.headers.get("authorization", "")
        expected = f"Bearer {control_token}"
        if not secrets.compare_digest(supplied, expected):
            raise HTTPException(status_code=401, detail="invalid proxy control token")

    @app.get("/__seatbelt/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "accepting_generations": gate.accepting,
            "in_flight": gate.in_flight,
            "waiters": gate.waiters,
        }

    @app.post("/__seatbelt/gate/close")
    async def close_gate(request: Request) -> dict[str, Any]:
        authorize_control(request)
        body = await request.body()
        if body:
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise HTTPException(status_code=400, detail="request body must be valid JSON") from exc
            if not isinstance(payload, dict):
                raise HTTPException(status_code=422, detail="request body must be a JSON object")
        else:
            # Keep compatibility with callers that close the gate without a body.
            payload = {}

        timeout = payload.get("timeout", 120.0)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise HTTPException(
                status_code=422,
                detail="timeout must be a finite positive number",
            )
        try:
            timeout_value = float(timeout)
        except OverflowError as exc:
            raise HTTPException(
                status_code=422,
                detail="timeout must be a finite positive number",
            ) from exc
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise HTTPException(
                status_code=422,
                detail="timeout must be a finite positive number",
            )
        await gate.close_and_drain(timeout=timeout_value)
        return {
            "ok": True,
            "accepting_generations": gate.accepting,
            "in_flight": gate.in_flight,
            "waiters": gate.waiters,
        }

    @app.post("/__seatbelt/gate/open")
    async def open_gate(request: Request) -> dict[str, Any]:
        authorize_control(request)
        await gate.open()
        return {"ok": True, "accepting_generations": gate.accepting}

    @app.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    async def forward(path: str, request: Request) -> StreamingResponse:
        upstream_path = "/" + path.lstrip("/")
        generation = request.method == "POST" and upstream_path in _GENERATION_PATHS
        read_only = (
            request.method in {"GET", "HEAD"}
            and (
                upstream_path in _READ_ONLY_PATHS
                or upstream_path.startswith("/v1/models/")
            )
        )
        if not generation and not read_only:
            raise HTTPException(status_code=404, detail="Strata proxy route is not allowlisted")
        lease = None
        if generation:
            try:
                lease = await gate.acquire()
            except GateQueueFull as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except GateTimeout as exc:
                raise HTTPException(status_code=504, detail=str(exc)) from exc

        query = str(request.url.query)
        url = f"{base_url}{upstream_path}"
        if query:
            url = f"{url}?{query}"
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in _HOP_BY_HOP
        }
        client: httpx.AsyncClient = app.state.upstream

        try:
            body = await request.body()
            upstream_request = client.build_request(
                request.method, url, headers=headers, content=body
            )
            upstream = await client.send(upstream_request, stream=True)
        except httpx.HTTPError as exc:
            if lease is not None:
                await lease.release()
            raise HTTPException(status_code=502, detail=f"Strata upstream error: {exc}") from exc
        except BaseException:
            if lease is not None:
                await lease.release()
            raise

        response_headers = {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in _HOP_BY_HOP
        }
        finalize_lock = asyncio.Lock()
        finalized = False

        async def finalize() -> None:
            nonlocal finalized
            async with finalize_lock:
                if finalized:
                    return
                finalized = True
                try:
                    await upstream.aclose()
                finally:
                    if lease is not None:
                        await lease.release()

        async def response_stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await finalize()

        return StreamingResponse(
            response_stream(),
            status_code=upstream.status_code,
            headers=response_headers,
            background=BackgroundTask(finalize),
        )

    return app

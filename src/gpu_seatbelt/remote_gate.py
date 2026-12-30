"""Authenticated control client for a separately hosted Strata proxy gate."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any


class ProxyGateError(RuntimeError):
    """Raised when the remote Strata proxy gate cannot be controlled."""


class ProxyGateClient:
    """Implements the coordinator gate protocol over loopback HTTP."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8096",
        *,
        token: str,
        timeout: float = 130.0,
    ) -> None:
        if not token.strip():
            raise ValueError("proxy control token must not be empty")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _post(self, path: str, payload: dict[str, float] | None = None) -> dict:
        body = json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProxyGateError(f"POST {path} failed: {exc}") from exc
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ProxyGateError(f"POST {path} returned an unexpected response")
        return result

    def _get_health(self) -> dict[str, Any]:
        request = urllib.request.Request(
            self.base_url + "/__seatbelt/health",
            headers={"Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProxyGateError(f"GET /__seatbelt/health failed: {exc}") from exc
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ProxyGateError("proxy health endpoint returned an unexpected response")
        return result

    async def read_health(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_health)

    @staticmethod
    def _require_closed(result: dict[str, Any]) -> None:
        in_flight = result.get("in_flight")
        if (
            result.get("accepting_generations") is not False
            or isinstance(in_flight, bool)
            or not isinstance(in_flight, int)
            or in_flight != 0
        ):
            raise ProxyGateError("proxy gate did not verify closed and drained")

    def close_now(self) -> None:
        """Startup-only synchronous close used when persisted state is faulted."""
        result = self._post("/__seatbelt/gate/close", {"timeout": self.timeout})
        self._require_closed(result)

    async def close_and_drain(self, *, timeout: float = 120.0) -> None:
        result = await asyncio.to_thread(
            self._post, "/__seatbelt/gate/close", {"timeout": timeout}
        )
        self._require_closed(result)

    async def open(self) -> None:
        result = await asyncio.to_thread(self._post, "/__seatbelt/gate/open")
        if result.get("accepting_generations") is not True:
            raise ProxyGateError("proxy gate did not verify open")

"""Command-line entry point for safe diagnostics and explicit recovery."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from gpu_seatbelt.probes import (
    probe_comfyui,
    probe_strata,
    summarize_comfyui,
    summarize_strata,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gpu-seatbelt",
        description="Diagnostics and local proxy for shared-GPU workloads.",
    )
    parser.add_argument("--version", action="version", version="gpu-seatbelt 0.1.0")
    subparsers = parser.add_subparsers(dest="command")
    status = subparsers.add_parser("status", help="probe Strata and ComfyUI (GET only)")
    status.add_argument("--strata-url", default="http://127.0.0.1:8095")
    status.add_argument("--comfyui-url", default="http://127.0.0.1:8188")
    status.add_argument("--timeout", type=float, default=3.0)
    status.add_argument(
        "--strata-api-key-env",
        default="GPU_SEATBELT_STRATA_API_KEY",
        help="environment variable containing the optional Strata API key",
    )
    status.add_argument("--json", action="store_true", help="print machine-readable JSON")
    recover = subparsers.add_parser(
        "recover", help="restore Strata ownership from a verified FAULTED state"
    )
    recover.add_argument("--config", required=True, help="GPU Seatbelt runtime config JSON")
    recover.add_argument(
        "--engine-reloaded",
        action="store_true",
        help="confirm Strata model was manually unloaded and loaded after an Expert Cache residency failure",
    )
    proxy = subparsers.add_parser("proxy", help="run the loopback Strata API proxy")
    proxy.add_argument("--strata-url", default="http://127.0.0.1:8095")
    proxy.add_argument("--port", type=int, default=8096)
    proxy.add_argument(
        "--state-file",
        default=os.environ.get(
            "GPU_SEATBELT_STATE_FILE",
            str(Path.home() / ".gpu-seatbelt" / "gpu-seatbelt.lock.state.json"),
        ),
        help="shared coordinator state journal (proxy always starts closed until Guard activation)",
    )
    proxy.add_argument(
        "--token-env",
        default="GPU_SEATBELT_PROXY_TOKEN",
        help="environment variable containing the proxy control token",
    )
    return parser


def run_status(
    strata_url: str,
    comfyui_url: str,
    timeout: float,
    as_json: bool = False,
    strata_api_key: str | None = None,
) -> int:
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")

    strata = probe_strata(strata_url, timeout, api_key=strata_api_key)
    comfyui = probe_comfyui(comfyui_url, timeout)
    strata_summary = summarize_strata(strata)
    comfyui_summary = summarize_comfyui(comfyui)
    report = {
        "mode": "read-only",
        "strata": {"probe": strata.to_dict(), "summary": strata_summary},
        "comfyui": {"probe": comfyui.to_dict(), "summary": comfyui_summary},
    }

    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for name, result, summary in (
            ("Strata", strata, strata_summary),
            ("ComfyUI", comfyui, comfyui_summary),
        ):
            state = "OK" if result.ok else "UNAVAILABLE"
            print(f"{name}: {state} ({result.elapsed_ms:.1f} ms)")
            if result.error:
                print(f"  Error: {result.error}")
            elif name == "Strata":
                for key, value in summary["observed_fields"].items():
                    print(f"  {key}: {value}")
                if not summary["observed_fields"]:
                    print("  No recognized status fields; use --json to inspect the response.")
            else:
                print(f"  Running jobs: {summary['running_count']}")
                print(f"  Pending jobs: {summary['pending_count']}")
                print(f"  Queue idle: {summary['queue_idle']}")
        print("Mode: READ-ONLY (GET requests only; no VRAM or queue changes)")

    return 0 if strata.ok and comfyui.ok else 2


def run_recovery(config_path: str, *, engine_reloaded: bool = False) -> int:
    from gpu_seatbelt.locking import InterProcessLock
    from gpu_seatbelt.recovery import recover_faulted_to_strata
    from gpu_seatbelt.remote_gate import ProxyGateClient
    from gpu_seatbelt.runtime import load_runtime_config
    from gpu_seatbelt.strata import StrataElasticAdapter

    config = load_runtime_config(config_path)
    state_path = config.state_path or config.lock_path.with_name(
        config.lock_path.name + ".state.json"
    )
    strata = StrataElasticAdapter(
        config.strata_url, enabled=True, api_key=config.strata_api_key
    )
    proxy_gate = ProxyGateClient(
        config.proxy_control_url, token=config.proxy_control_token
    )
    result = asyncio.run(
        recover_faulted_to_strata(
            lock=InterProcessLock(config.lock_path),
            state_path=state_path,
            strata=strata,
            comfyui_url=config.comfyui_url,
            proxy_gate=proxy_gate,
            minimum_restore_ratio=config.cache_restore_ratio,
            timeout=config.operation_timeout,
            gate_drain_timeout=config.gate_drain_timeout,
            engine_reloaded=engine_reloaded,
        )
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "status":
        try:
            return run_status(
                args.strata_url,
                args.comfyui_url,
                args.timeout,
                args.json,
                os.environ.get(args.strata_api_key_env),
            )
        except ValueError as exc:
            parser.error(str(exc))
    if args.command == "recover":
        try:
            return run_recovery(args.config, engine_reloaded=args.engine_reloaded)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            print(f"GPU Seatbelt recovery refused/failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
    if args.command == "proxy":
        token = os.environ.get(args.token_env)
        if not token:
            parser.error(f"environment variable {args.token_env} is not set")
        if not 1 <= args.port <= 65535:
            parser.error("proxy port must be between 1 and 65535")
        try:
            import uvicorn
            from gpu_seatbelt.proxy import create_proxy_app
        except ImportError as exc:
            parser.error(f"proxy dependencies missing; install gpu-seatbelt[proxy]: {exc}")
        from gpu_seatbelt.proxy_state import gate_for_state_file

        app = create_proxy_app(
            args.strata_url,
            gate_for_state_file(args.state_file),
            control_token=token,
        )
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

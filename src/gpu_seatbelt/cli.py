"""Command-line entry point.

The first milestone is read-only diagnostics. Until those probes are implemented,
the CLI intentionally performs no network calls and no resource-changing actions.
"""

from __future__ import annotations

import argparse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gpu-seatbelt",
        description="Coordinate shared-GPU workloads safely.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="gpu-seatbelt 0.1.0",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=("status",),
        help="status: read-only diagnostics (implementation pending)",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "status":
        parser.error("status diagnostics are not implemented yet; this command is read-only by design")
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

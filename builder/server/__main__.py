"""`python -m builder.server` -- run the NetFrame deckbuilder on this device.

Loopback-bound by default, pure Python standard library (plus `playtest.engine`
and `playtest.server.images`, which are themselves stdlib-only), so it runs
offline on Android under Termux with `pkg install python` and nothing else.
"""

from __future__ import annotations

import argparse

from .httpd import DEFAULT_HOST, DEFAULT_PORT, lan_addresses, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m builder.server",
        description="NetFrame Deckbuilder (offline, runs on this device)",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"bind address (default {DEFAULT_HOST}: this device only)",
    )
    parser.add_argument(
        "--port",
        "-p",
        type=int,
        default=DEFAULT_PORT,
        help=f"port to listen on (default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="suppress per-request logging",
    )
    args = parser.parse_args(argv)

    print(f"NetFrame Deckbuilder — http://127.0.0.1:{args.port}/", flush=True)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"  WARNING: bound to {args.host}, reachable from the network.",
            flush=True,
        )
        for addr in lan_addresses():
            print(f"    also at  http://{addr}:{args.port}/", flush=True)
    print("  Ctrl-C to stop.", flush=True)

    serve(host=args.host, port=args.port, quiet=args.quiet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

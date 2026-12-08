"""Pure standard-library HTTP server for the NetFrame Deckbuilder."""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from .routes import Router

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
MAX_BODY = 4 * 1024 * 1024


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "NetFrameDeckbuilder/1.0"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self._run("GET")

    def do_HEAD(self) -> None:
        self._run("HEAD", body_out=False)

    def do_POST(self) -> None:
        self._run("POST")

    def do_DELETE(self) -> None:
        self._run("DELETE")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _run(self, method: str, body_out: bool = True) -> None:
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            self.send_error(413, "request body too large")
            return
        body = self.rfile.read(length) if length > 0 else b""

        router: Router = self.server.router  # type: ignore[attr-defined]
        try:
            response = router.dispatch(method, parts.path, query, body)
        except Exception as exc:  # pragma: no cover - last resort
            self.log_error("unhandled error on %s %s: %r", method, self.path, exc)
            self.send_error(500, "internal error")
            return

        payload = response.body if body_out else b""
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.end_headers()
        if payload:
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
                pass

    def log_message(self, fmt: str, *args: object) -> None:
        if getattr(self.server, "quiet", False):
            return
        code = args[1] if len(args) > 1 else ""
        print(f"  {self.command} {self.path} -> {code}", flush=True)


class BuilderServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        router: Router,
        quiet: bool = False,
    ) -> None:
        super().__init__(address, RequestHandler)
        self.router = router
        self.quiet = quiet


def make_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    deck_dir: Optional[Path] = None,
    local_dir: Optional[Path] = None,
    quiet: bool = False,
) -> BuilderServer:
    router = Router(deck_dir=deck_dir, local_dir=local_dir)
    return BuilderServer((host, port), router, quiet=quiet)


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    deck_dir: Optional[Path] = None,
    local_dir: Optional[Path] = None,
    quiet: bool = False,
) -> None:
    server = make_server(
        host, port, deck_dir=deck_dir, local_dir=local_dir, quiet=quiet
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


class BackgroundServer:
    """Ephemeral-port server context manager for tests."""

    def __init__(
        self,
        *,
        deck_dir: Optional[Path] = None,
        local_dir: Optional[Path] = None,
        host: str = "127.0.0.1",
    ) -> None:
        self.server = make_server(
            host, 0, deck_dir=deck_dir, local_dir=local_dir, quiet=True
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://{self.server.server_address[0]}:{self.port}"

    def __enter__(self) -> "BackgroundServer":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def lan_addresses() -> list[str]:
    found: list[str] = []
    for probe in ("8.8.8.8", "192.168.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((probe, 80))
            addr = sock.getsockname()[0]
            if addr and not addr.startswith("127.") and addr not in found:
                found.append(addr)
        except OSError:
            pass
        finally:
            sock.close()
    return found

"""HTTP API and static file router for the NetFrame Deckbuilder.

Pure stdlib routing (`Router.dispatch(method, path, query, body) -> Response`)
so tests can drive every route directly without opening a socket.
Reuses bundled phone-sized card art and frame standees from `playtest/server/`.
"""

from __future__ import annotations

import json
import mimetypes
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Pattern
from urllib.parse import unquote

from playtest.server import images as card_images

from . import data as store

STATIC_DIR = Path(__file__).resolve().parent / "static"
PLAYTEST_STATIC_DIR = store.REPO_ROOT / "playtest" / "server" / "static"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

JSON_TYPE = "application/json; charset=utf-8"


class HttpError(Exception):
    def __init__(self, status: int, detail: str, error: str = "error") -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.error = error


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str = JSON_TYPE
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def json(
        cls,
        payload: Any,
        status: int = 200,
        headers: Optional[dict[str, str]] = None,
    ) -> "Response":
        return cls(
            status=status,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            content_type=JSON_TYPE,
            headers=dict(headers or {}),
        )

    def parsed(self) -> Any:
        if not self.body:
            return None
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None


Handler = Callable[..., Any]


class Router:
    """Method + regex path dispatcher for the deckbuilder."""

    def __init__(
        self,
        *,
        deck_dir: Optional[Path] = None,
        local_dir: Optional[Path] = None,
        static_dir: Optional[Path] = None,
    ) -> None:
        self.deck_dir = Path(deck_dir) if deck_dir is not None else None
        self.local_dir = Path(local_dir) if local_dir is not None else None
        self.static_dir = Path(static_dir) if static_dir is not None else STATIC_DIR
        self._routes: list[tuple[str, Pattern[str], Handler]] = []
        self._register()

    def route(self, method: str, pattern: str) -> Callable[[Handler], Handler]:
        compiled = re.compile(f"^{pattern}$")

        def decorate(fn: Handler) -> Handler:
            self._routes.append((method.upper(), compiled, fn))
            return fn

        return decorate

    def _register(self) -> None:
        r = self.route
        r("GET", "/api/health")(self._health)
        r("GET", "/api/catalogue")(lambda **kw: store.catalogue_payload())
        r("POST", "/api/validate")(self._validate)
        r("POST", "/api/suggest-hand")(self._suggest_hand)

        # Local decks (gitignored, shared with playtest)
        r("GET", "/api/local-decks")(self._list_local_decks)
        r("POST", "/api/local-decks")(self._create_local_deck)
        r("GET", "/api/local-decks/(?P<deck_id>[^/]+)")(self._get_local_deck)
        r("POST", "/api/local-decks/(?P<deck_id>[^/]+)")(self._save_local_deck)
        r("DELETE", "/api/local-decks/(?P<deck_id>[^/]+)")(self._delete_local_deck)

        # Repository decks (`decks/*.csv` with `card,is_opening_hand`)
        r("GET", "/api/repo-decks")(self._list_repo_decks)
        r("GET", "/api/repo-decks/(?P<name>[^/]+)")(self._get_repo_deck)
        r("POST", "/api/repo-decks/(?P<name>[^/]+)")(self._save_repo_deck)

        # Card art (reusing bundled 240px thumbnails from playtest/server/images)
        r("GET", "/api/card-image/(?P<key>.+)")(self._card_image)

    def dispatch(
        self,
        method: str,
        path: str,
        query: Optional[Mapping[str, str]] = None,
        body: bytes = b"",
    ) -> Response:
        method = method.upper()
        query = dict(query or {})
        try:
            for route_method, pattern, handler in self._routes:
                match = pattern.match(path)
                if not match:
                    continue
                if route_method != method:
                    if method == "HEAD" and route_method == "GET":
                        pass
                    else:
                        continue
                result = handler(query=query, body=body, **match.groupdict())
                if isinstance(result, Response):
                    return result
                return Response.json(result)
            if method in ("GET", "HEAD"):
                static = self._static(path)
                if static is not None:
                    return static
            raise HttpError(404, f"no route for {method} {path}", "not_found")
        except FileNotFoundError as exc:
            return Response.json(
                {"error": "not_found", "detail": str(exc)}, status=404
            )
        except ValueError as exc:
            return Response.json(
                {"error": "bad_request", "detail": str(exc)}, status=400
            )
        except HttpError as exc:
            return Response.json(
                {"error": exc.error, "detail": exc.detail}, status=exc.status
            )

    # -- endpoints -------------------------------------------------------

    def _health(self, **_: Any) -> dict[str, Any]:
        cat = store.catalogue_payload()
        return {
            "ok": True,
            "app": "netframe-deckbuilder",
            "server": "stdlib",
            "frames": len(cat["frames"]),
            "cards": len(cat["cards"]),
            "repoDecks": len(store.list_repo_decks(self.deck_dir)),
            "localDecks": len(store.list_local_decks(self.local_dir)),
            "images": len(card_images.available()),
        }

    def _validate(self, body: bytes, **_: Any) -> dict[str, Any]:
        payload = _json_body(body)
        frame = str(payload.get("frame") or "")
        cards = [str(k) for k in (payload.get("cards") or [])]
        hand = [str(k) for k in (payload.get("openingHand") or [])]
        return store.validate_deck_payload(frame, cards, hand)

    def _suggest_hand(self, body: bytes, **_: Any) -> dict[str, Any]:
        payload = _json_body(body)
        cards = [str(k) for k in (payload.get("cards") or [])]
        return {"openingHand": store.suggest_opening_hand(cards)}

    def _list_local_decks(self, **_: Any) -> dict[str, Any]:
        return {"decks": store.list_local_decks(self.local_dir)}

    def _get_local_deck(self, deck_id: str, **_: Any) -> dict[str, Any]:
        return store.read_local_deck(unquote(deck_id), self.local_dir)

    def _create_local_deck(self, body: bytes, **_: Any) -> dict[str, Any]:
        payload = _json_body(body)
        deck_id = str(payload.get("id") or payload.get("name") or "")
        return self._write_local(deck_id, payload)

    def _save_local_deck(self, deck_id: str, body: bytes, **_: Any) -> dict[str, Any]:
        payload = _json_body(body)
        return self._write_local(unquote(deck_id), payload)

    def _write_local(self, deck_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or deck_id).strip()
        frame = str(payload.get("frame") or "").strip()
        cards = payload.get("cards")
        if not isinstance(cards, list):
            raise HttpError(400, "local deck needs a 'cards' list", "bad_request")
        hand = payload.get("openingHand")
        if hand is None:
            hand = payload.get("opening_hand") or []
        if not isinstance(hand, list):
            raise HttpError(400, "'openingHand' must be a list", "bad_request")
        return store.write_local_deck(
            deck_id,
            name=name,
            frame=frame,
            cards=[str(c) for c in cards],
            opening_hand=[str(c) for c in hand],
            local_dir=self.local_dir,
        )

    def _delete_local_deck(self, deck_id: str, **_: Any) -> dict[str, Any]:
        if not store.remove_local_deck(unquote(deck_id), self.local_dir):
            raise HttpError(404, f"no such local deck: {deck_id}", "not_found")
        return {"ok": True}

    def _list_repo_decks(self, **_: Any) -> dict[str, Any]:
        return {"decks": store.list_repo_decks(self.deck_dir)}

    def _get_repo_deck(self, name: str, **_: Any) -> dict[str, Any]:
        return store.read_repo_deck(unquote(name), self.deck_dir)

    def _save_repo_deck(self, name: str, body: bytes, **_: Any) -> dict[str, Any]:
        payload = _json_body(body)
        cards = payload.get("cards")
        if not isinstance(cards, list):
            raise HttpError(400, "repo deck save needs a 'cards' list", "bad_request")
        hand = payload.get("openingHand")
        if hand is None:
            hand = payload.get("opening_hand") or []
        if not isinstance(hand, list):
            raise HttpError(400, "'openingHand' must be a list", "bad_request")
        return store.write_repo_deck(
            unquote(name),
            [str(c) for c in cards],
            [str(c) for c in hand],
            deck_dir=self.deck_dir,
        )

    def _card_image(self, key: str, query: Mapping[str, str], **_: Any) -> Response:
        path = card_images.find(unquote(key))
        if path is None:
            raise HttpError(404, f"no art for {key!r}", "no_such_image")
        try:
            width = int(query.get("w", card_images.DEFAULT_WIDTH))
        except (TypeError, ValueError):
            width = card_images.DEFAULT_WIDTH
        body, content_type = card_images.thumbnail(path, width)
        return Response(
            status=200,
            body=body,
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=604800"},
        )

    # -- static files ----------------------------------------------------

    def _static(self, path: str) -> Optional[Response]:
        # Share bundled frame standees & PWA icons directly from playtest/server/static
        if path.startswith("/static/frames/"):
            return self._serve_from(
                PLAYTEST_STATIC_DIR / "frames",
                path[len("/static/frames/"):],
                cache="public, max-age=604800",
            )
        if path in ("/static/favicon.png", "/static/icon-192.png", "/static/icon-512.png"):
            return self._serve_from(
                PLAYTEST_STATIC_DIR,
                path[len("/static/"):],
                cache="public, max-age=604800",
            )

        if path in ("", "/"):
            relative = "index.html"
        elif path == "/manifest.webmanifest":
            relative = "manifest.webmanifest"
        elif path.startswith("/static/"):
            relative = path[len("/static/"):]
        else:
            relative = path.lstrip("/")
        return self._serve_from(self.static_dir, relative, cache="no-cache")

    def _serve_from(
        self, root: Path, relative: str, *, cache: str
    ) -> Optional[Response]:
        if not root.is_dir():
            return None
        safe = posixpath.normpath("/" + relative).lstrip("/")
        if not safe or safe.startswith(".."):
            return None
        target = (root / safe).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            return None
        if not target.is_file():
            return None
        suffix = target.suffix.lower()
        content_type = CONTENT_TYPES.get(suffix) or (
            mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        )
        return Response(
            status=200,
            body=target.read_bytes(),
            content_type=content_type,
            headers={"Cache-Control": cache},
        )


def _json_body(body: bytes) -> dict[str, Any]:
    if not body:
        return {}
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HttpError(400, f"invalid JSON: {exc}", "bad_request") from exc
    if not isinstance(parsed, Mapping):
        raise HttpError(400, "body must be a JSON object", "bad_request")
    return dict(parsed)

"""Tests for the NetFrame Deckbuilder backend, storage, validation, and Playtest bridge."""

from __future__ import annotations

import ast
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from builder.server import data as store
from builder.server.httpd import BackgroundServer
from builder.server.routes import Router
from playtest.engine import GameConfig, cards as cardlib, new_game
from playtest.server.games import Registry
from playtest.server.routes import Router as PlaytestRouter


class Client:
    def __init__(self, deck_dir: Path | None = None, local_dir: Path | None = None) -> None:
        self.router = Router(deck_dir=deck_dir, local_dir=local_dir)

    def request(self, method: str, path: str, json_body: Any = None):
        parts = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        body = b"" if json_body is None else json.dumps(json_body).encode("utf-8")
        return self.router.dispatch(method, parts.path, query, body)

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, payload: Any = None):
        return self.request("POST", path, payload)

    def delete(self, path: str):
        return self.request("DELETE", path)


# --------------------------------------------------------------------------
# Offline / stdlib constraint
# --------------------------------------------------------------------------


def test_builder_server_uses_only_stdlib_and_repo_modules():
    """Runs offline on Android under Termux with `pkg install python` only."""
    stdlib = set(sys.stdlib_module_names)
    allowed_roots = stdlib | {"builder", "playtest"}
    server_dir = Path(__file__).resolve().parents[1] / "server"
    for py_file in sorted(server_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root in allowed_roots, f"{py_file.name} imports third-party {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                root = node.module.split(".")[0]
                assert root in allowed_roots, f"{py_file.name} imports third-party {node.module!r}"


# --------------------------------------------------------------------------
# Catalogue, validation, opening hand suggestion
# --------------------------------------------------------------------------


def test_catalogue_contains_frames_weapons_pilots_boosters_basics(tmp_path: Path):
    client = Client(local_dir=tmp_path)
    res = client.get("/api/catalogue")
    assert res.status == 200
    cat = res.parsed()
    assert len(cat["frames"]) == len(cardlib.load_frames())
    assert "Percival MkIV" in cat["framesByName"]
    assert cat["framesByName"]["Percival MkIV"]["defaultDeckName"] == "deck_aegis_percival"
    assert cat["framesByName"]["Fenrir"]["forbidsRanged"] is True
    assert len(cat["weaponGroups"]) > 10
    assert len(cat["pilots"]) == 6
    assert len(cat["boosters"]) > 0
    assert len(cat["basics"]) > 0
    assert len(cat["frameCards"]) > 0


def test_validate_shipped_deck_and_reject_illegal_builds(tmp_path: Path):
    client = Client(local_dir=tmp_path)
    shipped = client.get("/api/repo-decks/deck_aegis_percival").parsed()
    ok = client.post(
        "/api/validate",
        {
            "frame": shipped["frame"],
            "cards": shipped["cards"],
            "openingHand": shipped["openingHand"],
        },
    ).parsed()
    assert ok["deckLegal"] is True
    assert ok["handLegal"] is True
    assert ok["legal"] is True

    # Fenrir cannot use ranged weapons
    ranged_card = next(
        k for k, c in cardlib.load_cards().items()
        if c.card_type == "weapon" and c.is_ranged
    )
    bad = client.post(
        "/api/validate",
        {
            "frame": "Fenrir",
            "cards": [ranged_card],
            "openingHand": [ranged_card, ranged_card],
        },
    ).parsed()
    assert bad["deckLegal"] is False
    assert any("ranged weapon" in e for e in bad["errors"])
    assert bad["handLegal"] is False
    assert any("deck has 1" in e for e in bad["handErrors"])


def test_suggest_opening_hand_returns_seven_cards_from_deck(tmp_path: Path):
    client = Client(local_dir=tmp_path)
    shipped = client.get("/api/repo-decks/deck_aegis_percival").parsed()
    res = client.post("/api/suggest-hand", {"cards": shipped["cards"]})
    assert res.status == 200
    hand = res.parsed()["openingHand"]
    assert len(hand) == 7
    assert cardlib.validate_opening_hand(shipped["cards"], hand) == ()


# --------------------------------------------------------------------------
# Local deck CRUD and Repo deck save/load
# --------------------------------------------------------------------------


def test_local_deck_crud_and_validation(tmp_path: Path):
    local_dir = tmp_path / "local"
    client = Client(local_dir=local_dir)
    shipped = client.get("/api/repo-decks/deck_aegis_percival").parsed()

    save = client.post(
        "/api/local-decks/my_percival",
        {
            "name": "My Percival",
            "frame": "Percival MkIV",
            "cards": shipped["cards"],
            "openingHand": shipped["openingHand"],
        },
    )
    assert save.status == 200
    body = save.parsed()
    assert body["id"] == "my_percival"
    assert body["deckRef"] == "local:my_percival"
    assert body["validation"]["legal"] is True

    listed = client.get("/api/local-decks").parsed()["decks"]
    assert len(listed) == 1
    assert listed[0]["name"] == "My Percival"
    assert listed[0]["legal"] is True

    loaded = client.get("/api/local-decks/my_percival").parsed()
    assert loaded["cards"] == shipped["cards"]
    assert loaded["openingHand"] == shipped["openingHand"]

    # Reject unknown card and unknown frame
    assert client.post(
        "/api/local-decks/bad",
        {"name": "Bad", "frame": "NoSuchFrame", "cards": shipped["cards"]},
    ).status == 400
    assert client.post(
        "/api/local-decks/bad2",
        {"name": "Bad2", "frame": "Percival MkIV", "cards": ["Nope_Fake"]},
    ).status == 400

    # Delete
    assert client.delete("/api/local-decks/my_percival").status == 200
    assert client.get("/api/local-decks/my_percival").status == 404


def test_repo_deck_save_and_load_in_isolated_dir(tmp_path: Path):
    repo_decks = tmp_path / "decks"
    client = Client(deck_dir=repo_decks, local_dir=tmp_path / "local")
    percival_cards = cardlib.read_deck_keys(cardlib.DECK_DIR / "deck_aegis_percival.csv")
    percival_hand = cardlib.read_opening_hand("deck_aegis_percival")

    res = client.post(
        "/api/repo-decks/deck_aegis_percival",
        {
            "cards": percival_cards,
            "openingHand": percival_hand,
        },
    )
    assert res.status == 200
    payload = res.parsed()
    assert payload["ok"] is True
    assert payload["handCount"] == len(percival_hand)
    deck_file = repo_decks / "deck_aegis_percival.csv"
    assert deck_file.is_file()
    assert not (repo_decks / "hands").exists()
    text = deck_file.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "card,is_opening_hand"

    # Round-trip load
    loaded = client.get("/api/repo-decks/deck_aegis_percival").parsed()
    assert loaded["frame"] == "Percival MkIV"
    assert loaded["cards"] == percival_cards
    assert sorted(loaded["openingHand"]) == sorted(percival_hand)

    # Refuses non-frame decks and path traversal
    assert client.post(
        "/api/repo-decks/deck_terrain_assault",
        {"cards": percival_cards},
    ).status == 400
    assert client.post(
        "/api/repo-decks/..%2Fevil",
        {"cards": percival_cards},
    ).status == 400


# --------------------------------------------------------------------------
# Static files & live HTTP socket
# --------------------------------------------------------------------------


def test_static_assets_and_images_are_served(tmp_path: Path):
    client = Client(local_dir=tmp_path)
    index = client.get("/")
    assert index.status == 200
    assert "NetFrame Deckbuilder" in index.body.decode("utf-8")

    for asset in (
        "/manifest.webmanifest",
        "/static/app.css",
        "/static/js/app.js",
        "/static/js/api.js",
        "/static/js/rules.js",
        "/static/js/state.js",
        "/static/js/render.js",
        "/static/js/storage.js",
        "/static/frames/Percival_MkIV.png",
    ):
        resp = client.get(asset)
        assert resp.status == 200, f"missing static asset: {asset}"

    img = client.get("/api/card-image/Basic_Block?w=240")
    assert img.status == 200
    assert img.content_type.startswith("image/")


def test_builder_background_server_over_real_socket(tmp_path: Path):
    with BackgroundServer(local_dir=tmp_path) as srv:
        with urllib.request.urlopen(f"{srv.base_url}/api/health") as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["app"] == "netframe-deckbuilder"


# --------------------------------------------------------------------------
# End-to-end: Builder local deck -> Playtest engine & server
# --------------------------------------------------------------------------


def test_local_deck_built_in_builder_loads_and_plays_in_playtest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    local_dir = tmp_path / "local_decks"
    monkeypatch.setenv("NETFRAME_LOCAL_DECKS_DIR", str(local_dir))

    builder = Client(local_dir=local_dir)
    shipped = builder.get("/api/repo-decks/deck_aegis_percival").parsed()
    custom_hand = shipped["cards"][:7]

    save = builder.post(
        "/api/local-decks/percival_test_build",
        {
            "name": "Percival Test Build",
            "frame": "Percival MkIV",
            "cards": shipped["cards"],
            "openingHand": custom_hand,
        },
    )
    assert save.status == 200
    deck_ref = save.parsed()["deckRef"]
    assert deck_ref == "local:percival_test_build"

    # Playtest server exposes it under localDecks (without breaking decks count)
    pt_router = PlaytestRouter(Registry())
    decks_res = pt_router.dispatch("GET", "/api/decks").parsed()
    assert any(d["name"] == deck_ref and d["label"] == "Percival Test Build" for d in decks_res["localDecks"])

    # Engine starts a real game with the local deck and places custom_hand on top
    state = new_game(
        GameConfig(
            player_decks=[deck_ref],
            ai_decks=["deck_ouwa_kuwagata"],
            frames_per_side=1,
            seed=1234,
        )
    )
    blue_frame = next(f for f in state.frames.values() if f.seat == 0)
    assert blue_frame.spec.name == "Percival MkIV"
    top_seven = [state.cards[uid].key for uid in blue_frame.deck[:7]]
    assert top_seven == custom_hand

    # Playtest HTTP API can also start a game directly with the local deck
    create_res = pt_router.dispatch(
        "POST",
        "/api/game",
        body=json.dumps({
            "seed": 1234,
            "framesPerSide": 1,
            "playerDecks": [deck_ref],
            "aiDecks": ["deck_ouwa_kuwagata"],
        }).encode("utf-8"),
    )
    assert create_res.status == 200, create_res.body.decode("utf-8")
    created = create_res.parsed()
    assert created["gameId"]
    assert any(f["name"] == "Percival MkIV" and f["seat"] == 0 for f in created["view"]["frames"])

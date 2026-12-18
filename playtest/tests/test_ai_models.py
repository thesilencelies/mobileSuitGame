"""Tests for Goal-Oriented, Monte Carlo, and Monte Carlo Goal AI models,
registry wiring, determinism, server API selection, and arena integration.
"""

from __future__ import annotations

import json
import pytest

from playtest.ai import (
    Agent,
    DEFAULT_MODEL,
    GoalOrientedAgent,
    MonteCarloAgent,
    MonteCarloGoalAgent,
    list_models,
    make_agent,
    model_ids,
)
from playtest.ai.arena import DEFAULT_DECKS_A, DEFAULT_DECKS_B, parse_side, play_game
from playtest.ai.board_eval import ALL_FEATURE_NAMES, BoardEvaluator, ESSENTIAL_FEATURES
from playtest.ai.goals import DEFAULT_GOAL_REGISTRY, ESSENTIAL_GOALS
from playtest.engine import (
    GameConfig,
    apply_command,
    catalogue_json,
    is_over,
    load_cards,
    new_game,
    scores,
    view_for,
)
from playtest.server import ai_bridge, routes


@pytest.fixture(scope="module")
def cat_json():
    return catalogue_json(load_cards())


def _play_full(cat_json, model_a: str, model_b: str, seed: int = 11):
    cfg = GameConfig(
        player_decks=list(DEFAULT_DECKS_A[:2]),
        ai_decks=list(DEFAULT_DECKS_B[:2]),
        seed=seed,
        frames_per_side=2,
    )
    state = new_game(cfg)
    a0 = make_agent(0, cat_json, {"model": model_a, "think_ms": 0, "search_width": 16, "modelConfig": {"hyperparams": {"rollouts": 2, "max_candidates": 4, "turns_ahead": 1}}}, seed=seed * 2)
    a1 = make_agent(1, cat_json, {"model": model_b, "think_ms": 0, "search_width": 16, "modelConfig": {"hyperparams": {"rollouts": 2, "max_candidates": 4, "turns_ahead": 1}}}, seed=seed * 2 + 1)
    record = []
    steps = 0
    while not is_over(state) and steps < 5000:
        seat = int(state.pending.seat)
        cmd = (a0 if seat == 0 else a1).act(view_for(state, seat))
        assert cmd is not None
        record.append((seat, cmd.kind, cmd.payload))
        state = apply_command(state, cmd)
        steps += 1
    assert is_over(state)
    return state, record


def test_registry_lists_all_four_models():
    ids = model_ids()
    assert DEFAULT_MODEL == "heuristic"
    assert ids == ("heuristic", "goal_oriented", "monte_carlo", "monte_carlo_goal")
    listed = list_models()
    assert [m["id"] for m in listed] == list(ids)
    assert all(m["name"] and m["description"] for m in listed)


@pytest.mark.parametrize(
    ("model_id", "expected_cls"),
    [
        ("heuristic", Agent),
        ("goal_oriented", GoalOrientedAgent),
        ("monte_carlo", MonteCarloAgent),
        ("monte_carlo_goal", MonteCarloGoalAgent),
    ],
)
def test_make_agent_and_bridge_routing(cat_json, model_id, expected_cls):
    ag = make_agent(1, cat_json, {"model": model_id, "think_ms": 0}, seed=5)
    assert isinstance(ag, expected_cls)
    bridged = ai_bridge.make_agent({"model": model_id, "think_ms": 0}, seat=1, catalogue=cat_json, seed=5)
    assert isinstance(bridged._inner, expected_cls)


@pytest.mark.parametrize("model_id", ["goal_oriented", "monte_carlo", "monte_carlo_goal"])
def test_new_models_complete_full_game_deterministically(cat_json, model_id):
    st1, rec1 = _play_full(cat_json, model_id, "heuristic", seed=23)
    st2, rec2 = _play_full(cat_json, model_id, "heuristic", seed=23)
    assert rec1 == rec2
    assert scores(st1) == scores(st2)


def test_server_exposes_models_and_midgame_model_switch():
    router = routes.Router()
    r_models = router.dispatch("GET", "/api/ai/models")
    assert r_models.status == 200
    body = r_models.parsed()
    assert [m["id"] for m in body["models"]] == ["heuristic", "goal_oriented", "monte_carlo", "monte_carlo_goal"]

    r_params = router.dispatch("GET", "/api/ai/params")
    assert r_params.status == 200
    pbody = r_params.parsed()
    assert "models" in pbody and pbody["defaultModel"] == "heuristic"

    # Create a game with monte_carlo_goal and hot-swap to goal_oriented mid-game
    create_body = json.dumps({
        "playerDecks": list(DEFAULT_DECKS_A[:2]),
        "aiDecks": list(DEFAULT_DECKS_B[:2]),
        "framesPerSide": 2,
        "seed": 42,
        "aiParams": {"model": "monte_carlo_goal", "think_ms": 0},
    }).encode("utf-8")
    r_create = router.dispatch("POST", "/api/game", body=create_body)
    assert r_create.status == 200
    gid = r_create.parsed()["gameId"]
    assert r_create.parsed()["view"]["aiParams"]["model"] == "monte_carlo_goal"

    swap_body = json.dumps({"aiParams": {"model": "goal_oriented", "think_ms": 0}}).encode("utf-8")
    r_swap = router.dispatch("POST", f"/api/game/{gid}/ai-params", body=swap_body)
    assert r_swap.status == 200
    assert r_swap.parsed()["aiParams"]["model"] == "goal_oriented"


def test_arena_parses_all_model_specs():
    for spec in ("heuristic", "goal_oriented:prior_blend=1.2", "monte_carlo:rollouts=3", "monte_carlo_goal:turns_ahead=1"):
        side = parse_side(spec)
        assert side.label == spec


def test_goal_registry_and_board_eval_keep_essentials():
    goals = DEFAULT_GOAL_REGISTRY.get_by_ids(["seize_high_ground_elevation"])
    ids = {g.id for g in goals}
    assert ESSENTIAL_GOALS.issubset(ids)

    ev = BoardEvaluator(active_features=["elevation_advantage_diff"])
    assert ESSENTIAL_FEATURES.issubset(set(ev.active_features))
    assert len(ALL_FEATURE_NAMES) >= 24


@pytest.mark.parametrize("model_id", ["goal_oriented", "monte_carlo", "monte_carlo_goal"])
def test_advanced_models_never_feint_tokens_and_pivot_around_super_blocks(cat_json, model_id):
    """All advanced models share the Feint-vs-token and super-block-pivoting fixes."""
    from playtest.tests.test_ai import _flat_view

    # 1. Feint target choice: pick enemy frame with blocker, never the gang token.
    feint_key = next(
        k for k, v in cat_json.items()
        if "feint" in (v.get("keywords") or ()) and not any((v.get("ranges") or {}).values())
    )
    view = _flat_view(cat_json, next(iter(cat_json)))
    view["frames"][0]["committed"] = [
        {"uid": "f0", "key": feint_key, "resolved": False, "faceDown": False}
    ]
    view["frames"][1]["committed"] = [
        {"uid": "b_blk", "key": "Basic_Block", "resolved": True, "faceDown": False}
    ]
    view["board"]["objectives"] = [
        {
            "name": "Riverside", "owner": 0, "defend": 2, "attack": 1,
            "tiles": [], "status": "", "scorer": None, "settled": False,
            "cardTiles": [], "carrier": None, "tally": {},
        }
    ]
    view["tokens"] = [
        {
            "id": "t_gang", "kind": "gang", "pos": {"x": 5, "y": 4},
            "hp": 1, "maxHp": 1, "alive": True, "carrier": None, "owner": 1, "moves": True,
        }
    ]
    zones = {z: int(d) for z, d in (cat_json[feint_key].get("attacks") or {}).items() if int(d or 0) > 0}
    view["pending"] = {
        "kind": "attack_target", "seat": 0, "frameId": "a0",
        "card": feint_key,
        "prompt": f"Choose target for {feint_key}",
        "options": [
            {"kind": "token", "id": "t_gang", "zones": zones},
            {"kind": "frame", "id": "b0", "zones": zones},
        ],
    }
    ag = make_agent(
        0, cat_json,
        {
            "model": model_id, "think_ms": 0, "temperature": 0.0, "move_temperature": 0.0,
            "modelConfig": {"hyperparams": {"rollouts": 2, "turns_ahead": 1, "temperature": 0.0}},
        },
        seed=3,
    )
    cmd = ag.act(view)
    assert cmd is not None and cmd.kind == "attack_target"
    assert cmd.payload["kind"] == "frame" and cmd.payload["id"] == "b0", (
        f"{model_id} feinted a token instead of stripping an enemy frame: {cmd.payload}"
    )

    # 2. Pivot away from face-up Shield_Full Guard super block to open enemy b1.
    view2 = _flat_view(cat_json, next(iter(cat_json)))
    b1 = json.loads(json.dumps(view2["frames"][1]))
    b1["id"] = "b1"
    b1["pos"] = {"x": 5, "y": 4}
    b1["onField"] = []
    b1["committed"] = []
    view2["frames"].append(b1)
    view2["frames"][1]["damage"] = {"High": 4, "Mid": 0, "Low": 0}
    view2["frames"][1]["lastHit"] = {"High": True, "Mid": False, "Low": False}
    view2["frames"][1]["onField"] = [
        {"uid": "fg1", "key": "Shield_Full Guard", "resolved": True, "faceDown": False}
    ]
    view2["frames"][1]["committed"] = []
    view2["frames"][0]["committed"] = [
        {"uid": "hc1", "key": "Halberd_Crush", "resolved": False, "faceDown": False}
    ]
    view2["pending"] = {
        "kind": "attack_target", "seat": 0, "frameId": "a0",
        "card": "Halberd_Crush",
        "prompt": "Choose target for Halberd_Crush",
        "options": [
            {"kind": "frame", "id": "b0", "zones": {"High": 3}},
            {"kind": "frame", "id": "b1", "zones": {"High": 3}},
        ],
    }
    cmd2 = ag.act(view2)
    assert cmd2 is not None and cmd2.kind == "attack_target"
    assert cmd2.payload["id"] == "b1", (
        f"{model_id} attacked into Shield_Full Guard super block instead of pivoting to b1: {cmd2.payload}"
    )


def test_human_log_partial_replay_and_failure_analysis():
    """Saved human logs yield exact partial-replay checkpoints and failure diagnostics."""
    from playtest.ai.log_baseline import (
        analyze_game_log_failures,
        load_partial_replay_checkpoints,
        reconstruct_checkpoint_state,
    )
    from playtest.engine import is_over, load_cards

    cps = load_partial_replay_checkpoints(target_turns=(2,), max_checkpoints=4)
    assert len(cps) >= 2
    exact = [c for c in cps if c.exact]
    assert len(exact) >= 2, "Embedded deckDefinitions in saved logs should keep Dec 2026 logs 100% exact"
    assert exact[0].deck_definitions, "Partial replay checkpoints must carry embedded deckDefinitions"
    st = reconstruct_checkpoint_state(exact[0])
    assert not is_over(st)
    assert int(st.turn) == 2

    cards = load_cards()
    super_key = next(
        k for k, c in cards.items() if any(int(v or 0) >= 2 for v in (c.blocks or {}).values())
    )
    atk_key = next(k for k, c in cards.items() if c.is_attack and "feint" not in (c.keywords or ()))
    frames = {"Blue Alpha": {"seat": 0}, "Red Beta": {"seat": 1}}
    fake_log = [
        {"text": f"Blue Alpha resolves {atk_key} (initiative 5)"},
        {"text": f"Red Beta blocks with {super_key} (kept)"},
        {"text": f"Blue Alpha resolves {atk_key} (initiative 4)"},
        {"text": f"Red Beta blocks with {super_key} (discarded)"},
        {"text": f"{atk_key} has no legal target"},
    ]
    d0, d1 = analyze_game_log_failures(fake_log, frames, cards, feint_on_token_counts={0: 1, 1: 0})
    assert d0["super_block_wasted"] == 1
    assert d0["super_block_broken"] == 1
    assert d0["no_target"] == 1
    assert d0["whiff_cards"][atk_key] == 1
    assert d0["feint_on_token"] == 1
    assert d1["blocks_kept"] == 1 and d1["blocks_discarded"] == 1


def test_expanded_goals_and_board_eval_features_smoke():
    """All registered goals and non-negative board-eval features evaluate cleanly."""
    from playtest.ai.board_eval import ALL_FEATURE_NAMES, BoardEvaluator, EVAL_WEIGHT_MIN, extract_board_features
    from playtest.ai.goals import DEFAULT_GOAL_REGISTRY
    from playtest.ai.view import Catalogue, Snapshot
    from playtest.engine import GameConfig, catalogue_json, load_cards, new_game, view_for

    assert EVAL_WEIGHT_MIN >= 0.0
    assert len(DEFAULT_GOAL_REGISTRY.all_goal_ids(include_extended=True)) >= 37
    assert len(ALL_FEATURE_NAMES) >= 39

    cards = load_cards()
    cat_json = catalogue_json(cards)
    state = new_game(
        GameConfig(
            player_decks=["deck_aegis_percival", "deck_collective_adam", "deck_guild_nautilus"],
            ai_decks=["deck_revolution_flamekin", "deck_ouwa_kuwagata", "deck_church_hannael"],
            seed=123,
            frames_per_side=3,
            terrain_decks={0: "control", 1: "control"},
        )
    )
    ag = make_agent(0, cat_json, {"model": "heuristic", "think_ms": 0}, seed=1)
    cat = ag.catalogue
    snap = ag._snapshot(view_for(state, 0))
    feats = extract_board_features(snap, 0, cat)
    for fname in ALL_FEATURE_NAMES:
        assert fname in feats and isinstance(feats[fname], float)
    ev = BoardEvaluator(active_features=ALL_FEATURE_NAMES)
    val = ev.evaluate(snap, 0, cat)
    assert -1.0 <= val <= 1.0
    for g in DEFAULT_GOAL_REGISTRY.all_goals(include_extended=True):
        act = g.is_active(snap, 0, cat)
        prog = g.progress(snap, 0, cat)
        assert isinstance(act, float) and isinstance(prog, float)

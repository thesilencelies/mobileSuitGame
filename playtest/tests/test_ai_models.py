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

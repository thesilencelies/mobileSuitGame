"""Workstream D's tests: the AI plays legally, blindly, and reproducibly.

Four things are load-bearing and each has a test here:

* every command the agent emits is one the engine actually offered;
* it never reads another seat's hidden state -- enforced structurally, by
  handing it a JSON round-trip of its own redacted view and nothing else;
* it is deterministic under a fixed seed;
* a full AI-vs-AI game runs to completion through the public API.
"""

from __future__ import annotations

import ast
import io
import json
import pathlib
from dataclasses import replace

import pytest

from playtest.ai import (
    PARAM_SCHEMA,
    PRESETS,
    Agent,
    AIParams,
    BaiterAgent,
    CamperAgent,
    GreedyAgent,
    RandomAgent,
    params_from_dict,
    params_schema,
    preset,
)
from playtest.ai import arena, scoring as S
from playtest.ai.view import Catalogue, Snapshot
from playtest.engine import (
    GameConfig,
    IllegalCommand,
    apply_command,
    catalogue_json,
    is_over,
    legal_commands,
    load_cards,
    new_game,
    scores,
    view_for,
)
from playtest.engine.types import ZONES

DECKS_A = ["deck_aegis_percival", "deck_aegis_hector", "deck_collective_adam"]
DECKS_B = ["deck_guild_nautilus", "deck_ouwa_kamikiri", "deck_church_elemiah"]


@pytest.fixture(scope="module")
def catalogue():
    return catalogue_json(load_cards())


#: Everything the setup phase can ask: frames onto the board, then the tokens
#: and the bomb carrier the objectives on that board want.
SETUP_KINDS = ("deploy", "place_objective", "choose_frame")


def deployed(state, seed: int = 0):
    """Advance past the setup phase so every frame has a position.

    The engine now opens with `deploy` decisions, so a view taken straight
    after `new_game` has no frame positions at all.
    """
    agents = {s: RandomAgent(seat=s, seed=seed + s) for s in (0, 1)}
    guard = 0
    while (state.pending is not None
           and state.pending.kind in SETUP_KINDS and guard < 80):
        seat = int(state.pending.seat)
        state = apply_command(state, agents[seat].act(view_for(state, seat)))
        guard += 1
    return state


def make_game(seed: int = 11, frames: int = 2):
    return new_game(
        GameConfig(
            player_decks=DECKS_A[:frames],
            ai_decks=DECKS_B[:frames],
            seed=seed,
            frames_per_side=frames,
        )
    )


def play(state, agents, *, sanitise=True, record=None, limit=4000):
    """Drive a game with `agents`, handing each only its own redacted view."""
    steps = 0
    while not is_over(state) and state.pending is not None and steps < limit:
        seat = int(state.pending.seat)
        view = view_for(state, seat)
        if sanitise:
            # A JSON round trip: whatever the agent gets back is plain data
            # with no reference of any kind to the GameState.
            view = json.loads(json.dumps(view))
        command = agents[seat].act(view)
        assert command is not None, f"agent {seat} refused a {state.pending.kind}"
        if record is not None:
            record.append((seat, command.kind, json.dumps(command.payload, sort_keys=True)))
        state = apply_command(state, command)
        steps += 1
    return state


# --------------------------------------------------------------------------
# Legality
# --------------------------------------------------------------------------


def _matches(command, legal) -> bool:
    """Is `command` one of the `legal` ones, by the engine's own rules?

    The engine accepts a payload when some offered option agrees with every
    key the caller sent (`resolve._offered`), so a `move` may omit the `cost`
    the option carries. `commit_actions` is a set of uids, in any order.
    """
    for other in legal:
        if other.kind != command.kind or other.seat != command.seat:
            continue
        if command.kind == "commit_actions":
            if sorted(map(str, command.payload.get("uids", []))) == sorted(
                map(str, other.payload.get("uids", []))
            ):
                return True
            continue
        if all(other.payload.get(k) == v for k, v in command.payload.items()):
            return True
    return False


def test_agent_emits_only_legal_commands(catalogue):
    """Every command is one `legal_commands` offered, for every decision kind."""
    state = make_game(seed=5)
    agents = {s: Agent(seat=s, catalogue=catalogue, seed=100 + s) for s in (0, 1)}
    kinds = set()
    steps = 0
    while not is_over(state) and state.pending is not None and steps < 4000:
        seat = int(state.pending.seat)
        legal = legal_commands(state, seat)
        assert legal, "the engine offered a decision with no legal commands"
        command = agents[seat].act(json.loads(json.dumps(view_for(state, seat))))
        assert command is not None
        assert _matches(command, legal), f"illegal {command.kind}: {command.payload}"
        kinds.add(command.kind)
        state = apply_command(state, command)
        steps += 1
    # The interesting decisions must actually have come up, or the test is vacuous.
    assert {"commit_actions", "move"} <= kinds
    assert is_over(state)


def test_the_agent_spends_the_extra_action_hyper_buys(catalogue):
    """Hyper's whole effect is the third card, so the AI has to take it.

    The ceiling is on the decision, not in a constant, and the engine offers
    both two- and three-card commits -- an agent that still assumed two would
    play the card and then throw the action away.
    """
    from playtest.engine import effects
    from playtest.engine import resolve as R
    from playtest.engine.state import CardInstance

    state = deployed(make_game(seed=11), seed=11)
    assert state.pending.kind == "commit_actions"
    frame = state.frames[state.pending.frame_id]

    # Hyper resolved last turn: set aside in front of the frame.
    uid = state.next_uid()
    state.cards[uid] = CardInstance(
        uid=uid, key=effects.HYPER, owner=frame.id, location="aside")
    frame.aside.append(uid)
    state.pending = None
    assert R._planning_decision(state)
    assert state.pending.pick_max == 3

    seat = int(state.pending.seat)
    agent = Agent(seat=seat, catalogue=catalogue, seed=4)
    command = agent.act(json.loads(json.dumps(view_for(state, seat))))
    assert len(command.payload["uids"]) == 3, "the extra action went unspent"
    assert _matches(command, legal_commands(state, seat))
    after = apply_command(state, command)
    assert len(after.frames[frame.id].committed) == 3


def test_a_turret_is_not_built_in_the_enemys_face(catalogue):
    """A Gun Tower is immobile with two hit points and a range of 8.

    `_pick_tile` answers every "where do you want to stand" question with one
    rule, and that rule used to be "as close to the enemy as possible" -- which
    for a turret is the one placement that gets it killed for nothing. The
    engine puts the drone's printed reach on each option so the same rule can
    ask for a standoff instead.
    """
    from playtest.engine.types import Pos as EnginePos

    state = deployed(make_game(seed=1), seed=1)
    view = json.loads(json.dumps(view_for(state, 0)))
    agent = Agent(seat=0, catalogue=catalogue, seed=2)
    snap = agent._snapshot(view)
    enemy = next(f for f in snap.enemies() if f.pos is not None)

    ring = [
        {"x": enemy.pos.x + dx, "y": enemy.pos.y, "reach": reach}
        for dx in (1, 4, 7)
        for reach in (0, 8)
    ]
    melee = [o for o in ring if o["reach"] == 0]
    ranged = [o for o in ring if o["reach"] == 8]
    assert agent._pick_tile(snap, melee)["x"] == enemy.pos.x + 1, (
        "something that has to bite still closes"
    )
    assert agent._pick_tile(snap, ranged)["x"] == enemy.pos.x + 7, (
        "something that shoots 8 keeps its distance"
    )


def test_agent_never_sends_a_rejected_command(catalogue):
    """Belt and braces: the engine itself never raises on an agent command."""
    for seed in (3, 8):
        state = make_game(seed=seed)
        agents = {s: Agent(seat=s, catalogue=catalogue, seed=seed * 10 + s) for s in (0, 1)}
        try:
            state = play(state, agents)
        except IllegalCommand as exc:            # pragma: no cover - the failure
            pytest.fail(f"agent produced an illegal command: {exc}")
        assert is_over(state)


def test_random_and_greedy_baselines_are_legal(catalogue):
    state = make_game(seed=17)
    agents = {0: RandomAgent(seat=0, seed=1), 1: GreedyAgent(seat=1, seed=2)}
    state = play(state, agents)
    assert is_over(state)


def test_the_baiter_baseline_forces_blocks_and_plays_legally(catalogue):
    """The outside baseline built from how a human actually won.

    It need not be strong -- it is not -- but it has to actually apply the
    pressure it exists to apply, or `bait` is being measured against nothing.
    """
    state = make_game(seed=23)
    agents = {
        0: BaiterAgent(seat=0, catalogue=catalogue, seed=1),
        1: Agent(seat=1, catalogue=catalogue, seed=2),
    }
    state = play(state, agents)
    assert is_over(state)
    forced = sum(
        1 for entry in state.log
        if "blocks with" in str(entry.get("text", ""))
    )
    assert forced, "the point of it is to pull blocks out of the other side"


def test_the_baiter_baseline_forces_blocks_and_plays_legally(catalogue):
    """The outside baseline built from how a human actually won.

    It need not be strong -- it is not -- but it has to actually apply the
    pressure it exists to apply, or `bait` is being measured against nothing.
    """
    state = make_game(seed=23)
    agents = {
        0: BaiterAgent(seat=0, catalogue=catalogue, seed=1),
        1: Agent(seat=1, catalogue=catalogue, seed=2),
    }
    state = play(state, agents)
    assert is_over(state)
    forced = sum(
        1 for entry in state.log
        if "blocks with" in str(entry.get("text", ""))
    )
    assert forced, "the point of it is to pull blocks out of the other side"


def test_the_camper_baseline_plays_a_legal_game_and_goes_for_the_ground(catalogue):
    """The outside baseline: a strategy, not a weaker copy of the scorer."""
    state = make_game(seed=17)
    agents = {
        0: CamperAgent(seat=0, catalogue=catalogue, seed=1),
        1: GreedyAgent(seat=1, seed=2),
    }
    state = play(state, agents)
    assert is_over(state)
    # It is supposed to end up on the objectives, not merely to be legal.
    objectives = [
        obj for obj in state.objectives
        if obj.tiles and (obj.owner == 0 or obj.attack > 0)
    ]
    if objectives:
        tiles = {tile for obj in objectives for tile in obj.tiles}
        seen = any(
            f.pos in tiles for f in state.frames.values() if f.seat == 0 and f.pos
        )
        # Over five turns of walking at them, at least one camper got there --
        # or every objective it wanted was settled before it arrived.
        # `latched` is the field; `settled` is what the *view* calls it, and
        # asking the state for it silently raised as soon as a seed came
        # along where the camper did not arrive.
        assert seen or all(obj.latched is not None for obj in objectives)


# --------------------------------------------------------------------------
# No peeking
# --------------------------------------------------------------------------


def test_agent_input_carries_no_hidden_state(catalogue):
    """The redacted view an agent is handed contains no opponent secrets."""
    state = make_game(seed=21)
    view = view_for(state, 1)
    for frame in view["frames"]:
        if frame["seat"] == 1:
            continue
        assert "hand" not in frame, "an opponent's hand leaked into the view"
        for card in frame["committed"]:
            if card["faceDown"]:
                assert "key" not in card, "a face-down commitment leaked its identity"
    # And the whole thing is serialisable plain data -- no engine objects.
    json.dumps(view)


def test_agent_plays_a_whole_game_on_json_only(catalogue):
    """Structural proof: the agent only ever touches a JSON round trip.

    If the agent reached into a `GameState`, or held a reference to one
    through the view, this would fail -- `json.loads(json.dumps(...))` shares
    nothing with the state it came from.
    """
    state = make_game(seed=33)
    agents = {s: Agent(seat=s, catalogue=catalogue, seed=7 + s) for s in (0, 1)}
    state = play(state, agents, sanitise=True)
    assert is_over(state)
    assert sum(scores(state).values()) >= 0


def test_agent_refuses_another_seats_view(catalogue):
    state = make_game(seed=4)
    agent = Agent(seat=1, catalogue=catalogue, seed=1)
    wrong = view_for(state, 0)
    # Seat 0's view, force-labelled as a pending decision for seat 1.
    wrong = json.loads(json.dumps(wrong))
    wrong["pending"] = {"seat": 1, "kind": "commit_actions", "options": [{"uid": "x", "key": "y"}]}
    with pytest.raises(ValueError):
        agent.act(wrong)


def test_agent_returns_none_when_it_is_not_its_turn(catalogue):
    state = make_game(seed=4)
    idle = 1 - int(state.pending.seat)
    agent = Agent(seat=idle, catalogue=catalogue, seed=1)
    assert agent.act(json.loads(json.dumps(view_for(state, idle)))) is None


def test_ai_module_does_not_import_engine_internals():
    """The AI may use pure geometry and the frozen types; nothing stateful.

    Checked over the parsed import statements, so a module cannot reach the
    mutable game state at all -- `board` is pure geometry and `types` is the
    frozen contract, and nothing else in `engine` is importable from here.
    The harnesses are exempt: `arena` plays games and `review` replays one
    somebody else already played, and both legitimately drive the engine. The
    rule is about the agent, which must never see more than its own view.
    """
    # `hazards` is on the list for the same reason as `board` and `types`:
    # it is a table of rules with no state in it at all, and the alternative
    # is the AI keeping a second copy of which ground hurts.
    allowed = {"..engine.board", "..engine.hazards", "..engine.types",
               ".agent", ".baseline", ".params", ".scoring", ".view", "."}
    root = pathlib.Path(__file__).resolve().parents[1] / "ai"
    checked = 0
    for path in sorted(root.glob("*.py")):
        if path.name in (
            "arena.py", "review.py", "card_impact.py", "ga.py", "ab_test.py",
            "log_baseline.py", "meta_trainer.py",
        ):
            continue
        tree = ast.parse(path.read_text())
        checked += 1
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = "." * node.level + (node.module or "")
                assert not module.startswith("..engine") or module in allowed, (
                    f"{path.name} imports engine internals: {module}"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("playtest.engine"), (
                        f"{path.name} imports {alias.name}"
                    )
    assert checked >= 4


# --------------------------------------------------------------------------
# Determinism
# --------------------------------------------------------------------------


def test_agent_is_deterministic_under_a_fixed_seed(catalogue):
    """Same seeds in, byte-identical command sequence and result out.

    `think_ms=0` removes the wall-clock ceiling. With a clock-driven cutoff
    armed, play is only reproducible while the budget is not reached, which is
    machine- and load-dependent and so not something to assert in a test.
    """
    runs = []
    for _ in range(2):
        state = make_game(seed=64)
        agents = {
            s: Agent(seat=s, catalogue=catalogue, seed=999 + s,
                     params={"think_ms": 0})
            for s in (0, 1)
        }
        record: list = []
        state = play(state, agents, record=record)
        runs.append((record, scores(state)))
    assert runs[0][0] == runs[1][0]
    assert runs[0][1] == runs[1][1]
    assert len(runs[0][0]) > 20


def test_different_agent_seeds_diverge(catalogue):
    """The policy is genuinely mixed -- a different seed plays differently."""
    records = []
    for agent_seed in (1, 2):
        state = make_game(seed=64)
        agents = {
            s: Agent(seat=s, catalogue=catalogue, seed=agent_seed * 50 + s)
            for s in (0, 1)
        }
        record: list = []
        play(state, agents, record=record)
        records.append(record)
    assert records[0] != records[1]


def test_search_width_bounds_the_candidate_scan(catalogue):
    """The compute budget is a hard cap, not a suggestion."""
    narrow = Agent(seat=0, catalogue=catalogue, params={"search_width": 12})
    wide = Agent(seat=0, catalogue=catalogue, params={"search_width": 120})
    assert narrow.move_candidates == 12
    assert wide.move_candidates == 120
    assert narrow.opportunity_candidates < wide.opportunity_candidates
    # However tight the setting, a decision never drops below the floor.
    floor = Agent(seat=0, catalogue=catalogue, params={"search_width": 0})
    from playtest.ai.agent import MIN_CANDIDATES

    assert floor.move_candidates == MIN_CANDIDATES


def test_tight_time_budget_still_plays_a_legal_game(catalogue):
    """A 1ms ceiling degrades the search, it does not break or stall it."""
    state = make_game(seed=91)
    agents = {
        s: Agent(seat=s, catalogue=catalogue, seed=s,
                 params={"think_ms": 1, "search_width": 120})
        for s in (0, 1)
    }
    steps = 0
    while not is_over(state) and state.pending is not None and steps < 4000:
        seat = int(state.pending.seat)
        legal = legal_commands(state, seat)
        command = agents[seat].act(json.loads(json.dumps(view_for(state, seat))))
        assert command is not None
        assert _matches(command, legal)
        state = apply_command(state, command)
        steps += 1
    assert is_over(state)
    # The ceiling really did bite, otherwise this proves nothing.
    assert sum(a.stats.get("timeout", 0) for a in agents.values()) > 0
    assert sum(a.stats.get("fallback", 0) for a in agents.values()) == 0


def test_arena_pins_decks_to_seats(catalogue):
    """Swapping moves the sides between seats; the decks stay put.

    Guards the harness bug that made ten identical-vs-identical controls come
    out 58% to side A, because side A always played the stronger squad.
    """
    decks_a, decks_b = ["deck_aegis_percival"], ["deck_guild_nautilus"]
    side_a, side_b = arena.parse_side("beginner"), arena.parse_side("random")
    seats = []
    for swap in (False, True):
        result = arena.play_game(
            side_a, side_b, seed=15, decks_a=decks_a, decks_b=decks_b,
            swap=swap, catalogue=catalogue,
        )
        assert result.seat_decks == {0: decks_a, 1: decks_b}
        seats.append(result.seat_of[side_a.label])
    assert seats == [0, 1], "the sides must alternate seats"


def test_arena_records_think_time(catalogue):
    result = arena.play_game(
        arena.parse_side("standard"), arena.parse_side("random"),
        seed=19, decks_a=DECKS_A[:2], decks_b=DECKS_B[:2], catalogue=catalogue,
    )
    assert set(result.think) == {"standard", "random"}
    assert all(t >= 0.0 for times in result.think.values() for t in times)
    assert sum(len(t) for t in result.think.values()) == result.decisions


def test_arena_run_is_reproducible(catalogue):
    side_a = arena.parse_side("standard")
    side_b = arena.parse_side("random")
    first = arena.play_game(side_a, side_b, seed=12, decks_a=DECKS_A[:2],
                            decks_b=DECKS_B[:2], catalogue=catalogue)
    second = arena.play_game(side_a, side_b, seed=12, decks_a=DECKS_A[:2],
                             decks_b=DECKS_B[:2], catalogue=catalogue)
    assert first.vp == second.vp
    assert first.winner == second.winner
    assert first.decisions == second.decisions


# --------------------------------------------------------------------------
# A full AI-vs-AI game
# --------------------------------------------------------------------------


def test_full_ai_vs_ai_game_runs_to_completion(catalogue):
    result = arena.play_game(
        arena.parse_side("veteran"),
        arena.parse_side("standard"),
        seed=77,
        catalogue=catalogue,
    )
    assert result.turns >= 1
    assert result.decisions > 50
    assert set(result.vp) == {0, 1}
    assert all(v >= 0 for v in result.vp.values())


def test_panel_covers_every_opponent_and_squad_pairing(catalogue):
    """`--panel` is the tuning measurement, so its coverage is the contract."""
    reports = arena.run_panel("standard", games=1, seed=5, catalogue=catalogue,
                              panel={"greedy": "greedy", "camper": "camper"},
                              squads={k: arena.SQUADS[k]
                                      for k in ("aegis", "guild", "church")})
    assert [r.side_b for r in reports] == ["greedy", "camper"]
    # Three squads make six ordered pairings, one game each.
    for report in reports:
        assert len(report.results) == 6
        played = {tuple(r.seat_decks[0]) + tuple(r.seat_decks[1])
                  for r in report.results}
        assert len(played) == 6, "every ordered squad pairing must be played"
    arena.print_panel("standard", reports, file=io.StringIO())


def test_arena_match_reports_both_sides(catalogue):
    report = arena.run_match(
        arena.parse_side("standard"),
        arena.parse_side("random"),
        games=2,
        seed=300,
        decks_a=DECKS_A[:2],
        decks_b=DECKS_B[:2],
        catalogue=catalogue,
    )
    data = report.to_dict()
    assert data["games"] == 2
    assert set(data["sides"]) == {"standard", "random"}
    for summary in data["sides"].values():
        assert 0.0 <= summary["win_rate"] <= 1.0
        assert summary["vp"] >= 0.0


def test_arena_cli_smoke(capsys, monkeypatch):
    assert arena.main(["--games", "1", "--seed", "5", "--a", "beginner",
                       "--b", "random", "--decks-a", *DECKS_A[:2],
                       "--decks-b", *DECKS_B[:2]]) == 0
    out = capsys.readouterr().out
    assert "beginner" in out and "random" in out


# --------------------------------------------------------------------------
# The parameter schema (workstream C serves this verbatim)
# --------------------------------------------------------------------------


def test_param_schema_shape_is_stable():
    required = {"name", "label", "min", "max", "default", "help"}
    names = set()
    for entry in PARAM_SCHEMA:
        assert required <= set(entry), f"{entry.get('name')} is missing {required - set(entry)}"
        assert isinstance(entry["help"], str) and entry["help"].strip()
        assert entry["min"] <= entry["default"] <= entry["max"]
        assert entry["type"] in ("int", "float")
        names.add(entry["name"])
    # The parameters the spec names must all be present.
    assert {
        "defense", "concentration", "aggression", "objective_weight",
        "focus_fire", "pool", "temperature",
    } <= names
    # Every schema entry is a real field on the dataclass and vice versa.
    assert names == set(AIParams().to_dict())
    json.dumps(params_schema())


def test_presets_are_valid_parameter_sets():
    bounds = {e["name"]: (e["min"], e["max"]) for e in PARAM_SCHEMA}
    for name in PRESETS:
        params = preset(name)
        for key, value in params.to_dict().items():
            lo, hi = bounds[key]
            assert lo <= value <= hi, f"{name}.{key}={value} outside [{lo},{hi}]"


def test_params_from_dict_applies_preset_then_overrides():
    params = params_from_dict({"preset": "veteran", "aggression": 2.5, "bogus": 1})
    assert params.aggression == 2.5
    assert params.temperature == PRESETS["veteran"]["temperature"]
    assert not hasattr(params, "bogus")
    assert params_from_dict(None) == AIParams()


# --------------------------------------------------------------------------
# Scorer behaviour
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cat(catalogue):
    return Catalogue(catalogue)


def test_reload_awareness_penalises_a_shot_that_will_be_swallowed(cat):
    """A reloading weapon's next attack does nothing at all -- never pick it."""
    reload_cards = [
        c for c in cat.cards.values() if c.reload and c.is_attack
    ]
    assert reload_cards, "no reload attack cards in the catalogue"
    card = reload_cards[0]
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    health = {z: 4 for z in ZONES}
    free = S.score_hand([card], prof, params, health, reloading=())
    duded = S.score_hand([card], prof, params, health, reloading={card.group})
    assert duded < free, "a shot spent reloading must score strictly worse"


def test_two_shots_from_one_reloading_weapon_score_worse_than_one(cat):
    group_cards: dict[str, list] = {}
    for c in cat.cards.values():
        if c.is_attack and c.reload:
            group_cards.setdefault(c.group, []).append(c)
    pair = next((v for v in group_cards.values() if len(v) >= 2), None)
    if pair is None:
        pytest.skip("no weapon group with two reload attacks")
    other = next(
        c for c in cat.cards.values()
        if c.is_attack and not c.reload and c.group != pair[0].group
    )
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    health = {z: 4 for z in ZONES}
    stacked = S.score_hand([pair[0], pair[1]], prof, params, health)
    spread = S.score_hand([pair[0], other], prof, params, health)
    assert spread > stacked


def test_dominated_card_filter():
    """A card that does strictly less than another is never worth an action."""
    from playtest.ai.view import CardInfo

    def make(key, attacks, blocks, movement=0):
        return CardInfo(
            key=key, name=key, group="G", faction="", card_type="weapon",
            initiative=(5,), movement=movement,
            attacks={z: attacks.get(z, 0) for z in ZONES},
            ranges={z: 0 for z in ZONES},
            dtypes={z: None for z in ZONES},
            blocks={z: blocks.get(z, 0) for z in ZONES},
            text="", keywords=frozenset(), knockback=0, persistence=0,
        )

    spear = make("spear", {"High": 2}, {"High": 1})
    pilot = make("pilot", {}, {"High": 1})
    assert S.dominates(spear, pilot)
    assert not S.dominates(pilot, spear)
    # A super block is dominated by nothing -- it is never spent.
    guard = make("guard", {}, {"Mid": 2})
    assert not S.dominates(spear, guard)


def test_elevation_shift_matches_the_worked_examples():
    """rules.tex's two worked figures, which the engine treats as authoritative."""
    # Attacker at 1 vs defender at 3, Cleave (High 2, Mid 2): High -> Low,
    # Mid falls off the bottom.
    assert S.elevation_shift({"High": 2, "Mid": 2}, -2) == {"Low": 2}
    # Attacker at 2 vs defender at 1, Thrust (Mid 1): Mid -> High.
    assert S.elevation_shift({"Mid": 1}, 1) == {"High": 1}


def test_high_ground_moves_an_attack_past_a_known_blocker(cat, catalogue):
    """The elevation lever: attacking uphill into a zone they cannot block.

    Same card, same target, same distance -- the only difference is standing
    one elevation higher, which shifts a Mid attack into High. The target has
    a revealed Mid blocker and nothing for High, so the uphill attack is worth
    strictly more.
    """
    from playtest.ai.view import CardInfo

    mid_hitter = CardInfo(
        key="Test_Thrust", name="Thrust", group="Spear", faction="",
        card_type="weapon", initiative=(6,), movement=0,
        attacks={"High": 0, "Mid": 2, "Low": 0},
        ranges={z: 0 for z in ZONES},
        dtypes={z: None for z in ZONES},
        blocks={z: 0 for z in ZONES},
        text="", keywords=frozenset(), knockback=0, persistence=0,
    )
    mid_blocker = next(
        c for c in cat.cards.values()
        if c.blocks.get("Mid", 0) == 1 and c.blocks.get("High", 0) == 0
    )

    view = _flat_view(catalogue, blocker_key=mid_blocker.key)
    snap = Snapshot(view)
    me = snap.frames["a0"]
    them = snap.frames["b0"]
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()

    level = S.attack_value(snap, me, mid_hitter, me.pos, them, prof, params)
    # Now put the attacker one level up, adjacent on the other side.
    from playtest.engine.types import Pos

    uphill_pos = Pos(6, 5)                     # an elevation-1 tile, still adjacent
    assert snap.elevation(uphill_pos) == 1
    uphill = S.attack_value(snap, me, mid_hitter, uphill_pos, them, prof, params)
    assert S.landing_zones(snap, me, mid_hitter, uphill_pos, them) == {"High": 2}
    assert uphill > level


def _flat_view(catalogue, blocker_key: str) -> dict:
    """A tiny hand-built view: two adjacent frames and one raised tile."""
    width, height = 10, 10
    tiles = []
    for y in range(height):
        for x in range(width):
            tiles.append({
                "x": x, "y": y,
                "elev": 1 if (x, y) == (6, 5) else 0,
                "impassable": False, "obstacle": False,
                "objective": None, "card": "",
            })

    def frame(fid, seat, x, y):
        return {
            "id": fid, "seat": seat, "name": f"F{fid}", "faction": "Aegis",
            "pos": {"x": x, "y": y}, "elev": 0, "alive": True,
            "armour": {z: 4 for z in ZONES}, "damage": {z: 0 for z in ZONES},
            "lastHit": {z: False for z in ZONES},
            "movement": 4, "shields": 0,
            "statuses": {}, "committed": [], "onField": [], "aside": [],
            "deckCount": 10, "discardCount": 0,
        }

    me = frame("a0", 0, 4, 5)
    them = frame("b0", 1, 5, 5)
    them["onField"] = [
        {"uid": "z1", "key": blocker_key, "resolved": True, "faceDown": False}
    ]
    return {
        "gameId": "t", "turn": 1, "phase": "action", "priority": 0, "seat": 0,
        "board": {"width": width, "height": height, "tiles": tiles, "objectives": []},
        "frames": [me, them], "tokens": [], "pending": None, "log": [],
        "vp": {"0": 0, "1": 0}, "over": False,
    }


def test_known_face_up_blocker_beats_the_statistical_prior(cat, catalogue):
    """A revealed blocker is a fact; the profile is only a guess."""
    mid_blocker = next(
        c for c in cat.cards.values()
        if c.blocks.get("Mid", 0) == 1 and c.blocks.get("High", 0) == 0
    )
    snap = Snapshot(_flat_view(catalogue, mid_blocker.key))
    them = snap.frames["b0"]
    prof = S.profile(list(cat.cards.values())[:60])
    dummy = next(c for c in cat.cards.values() if c.is_attack)
    blocked = S.block_probability(them, ["Mid"], dummy, prof)
    open_zone = S.block_probability(them, ["High"], dummy, prof)
    assert blocked == pytest.approx(S.MAX_BLOCK_PROB)
    assert open_zone == 0.0            # nothing hidden, nothing covers High


def test_ranged_frame_does_not_want_to_stand_next_to_the_enemy(cat, catalogue):
    """A ranged attack may not target an adjacent frame, so adjacency is bad."""
    from playtest.ai.view import CardInfo
    from playtest.engine.types import Pos

    rifle = CardInfo(
        key="Test_Shot", name="Shot", group="Rifle", faction="",
        card_type="weapon", initiative=(5,), movement=0,
        attacks={"High": 0, "Mid": 2, "Low": 0},
        ranges={"High": 0, "Mid": 5, "Low": 0},
        dtypes={z: None for z in ZONES},
        blocks={z: 0 for z in ZONES},
        text="", keywords=frozenset(), knockback=0, persistence=0,
    )
    blocker = next(c for c in cat.cards.values() if c.blocks.get("Mid", 0) == 1)
    snap = Snapshot(_flat_view(catalogue, blocker.key))
    me = snap.frames["a0"]
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    adjacent = S.position_value(snap, me, Pos(4, 5), prof, params, primary=rifle)
    standoff = S.position_value(snap, me, Pos(1, 5), prof, params, primary=rifle)
    assert standoff > adjacent


def test_the_evaluator_will_not_park_a_frame_on_the_rails(cat, catalogue):
    """Standing on a hazard costs a hit at the end of every turn left.

    The AI reads the rule off `engine.hazards`, the same table the engine
    applies, so a tile it thinks is safe cannot disagree with the one the
    cleanup phase hurts.
    """
    from playtest.engine.types import Pos

    view = _flat_view(catalogue, next(iter(cat.cards)))
    for tile in view["board"]["tiles"]:
        if tile["x"] == 7:
            tile["card"] = "Railway"
            tile["tokenSpawn"] = True
    snap = Snapshot(view)
    params = AIParams()
    rails = S.terrain_value(snap, Pos(7, 5), params)
    ground = S.terrain_value(snap, Pos(8, 5), params)
    assert rails < ground, "the rails are worse ground than open ground"

    view["turn"] = 5
    late = S.terrain_value(Snapshot(view), Pos(7, 5), params)
    assert late > rails, "and less bad with only one turn left to stand there"


def test_the_objective_plan_divides_the_work(catalogue):
    """Three frames, three objectives -- not three frames on one tile.

    The scorer's objective term is a gradient, so every frame is pulled toward
    the best objective and they all walk at the same one. The plan assigns at
    most one objective per frame.
    """
    from playtest.engine import GameConfig, apply_command, legal_commands, new_game

    state = new_game(GameConfig(
        player_decks=["deck_aegis_percival", "deck_aegis_hector",
                      "deck_collective_adam"],
        ai_decks=["deck_guild_nautilus", "deck_ouwa_kamikiri",
                  "deck_church_elemiah"],
        seed=5, frames_per_side=3, terrain_decks={0: "siege", 1: "siege"},
    ))
    steps = 0
    while state.phase == "setup" and steps < 60:
        if state.pending is None:
            break
        state = apply_command(state, legal_commands(state, state.pending.seat)[0])
        steps += 1

    snap = Snapshot(json.loads(json.dumps(view_for(state, 1))))
    # Explicitly on: it ships off, because the arena does not yet show it
    # winning. What is asserted here is that it does what it says when it is
    # switched on.
    plan = S.plan_objectives(snap, AIParams().replace(planning=1.0))
    assert plan.assigned, "nobody was given anything to do"
    # One objective each: no two frames sent to the same one.
    assert len(set(plan.assigned.values())) == len(plan.assigned)
    # And a frame sees its own at full weight and another's at a discount.
    frame_id, index = next(iter(plan.assigned.items()))
    assert plan.weight_for(frame_id, index) == pytest.approx(1.0)
    others = [i for i in plan.assigned.values() if i != index]
    if others:
        assert plan.weight_for(frame_id, others[0]) < 1.0


def test_the_plan_is_rebuilt_when_the_board_changes_under_it(catalogue):
    """A plan cached for a whole turn is a plan about a board that has moved.

    Frames die, take damage and move *inside* a turn -- the AI's whole turn
    resolves inside one call. An assignment made before any of that has
    happened is stale, which is the half of "a plan needs updating as the game
    state changes" that a per-turn cache cannot do.
    """
    from playtest.engine import GameConfig, apply_command, legal_commands, new_game

    state = new_game(GameConfig(
        player_decks=["deck_aegis_percival", "deck_aegis_hector",
                      "deck_collective_adam"],
        ai_decks=["deck_guild_nautilus", "deck_ouwa_kamikiri",
                  "deck_church_elemiah"],
        seed=5, frames_per_side=3, terrain_decks={0: "siege", 1: "siege"},
    ))
    steps = 0
    while state.phase == "setup" and steps < 60:
        if state.pending is None:
            break
        state = apply_command(state, legal_commands(state, state.pending.seat)[0])
        steps += 1

    view = json.loads(json.dumps(view_for(state, 1)))
    agent = Agent(seat=1, catalogue=catalogue, params={"planning": 1.0}, seed=3)
    snap = Snapshot(view)
    first = agent.objective_plan(snap)
    assert agent.objective_plan(Snapshot(json.loads(json.dumps(view)))) is first, (
        "an unchanged board must reuse the plan -- that is what makes it shared"
    )

    # Hurt one of its frames. Same turn, different situation.
    hurt = json.loads(json.dumps(view))
    mine = [f for f in hurt["frames"] if f["seat"] == 1]
    mine[0]["damage"]["Mid"] = mine[0]["armour"]["Mid"] - 1
    assert agent.objective_plan(Snapshot(hurt)) is not first


def test_a_hurt_frame_values_standing_on_something_more(cat, catalogue):
    """"If you're damaged maybe better to bail and stand on an objective."

    A frame near death loses the trade it is in *and* hands over a victory
    point for losing it, while ground it is standing on is ground it still
    holds when the game is counted. `retreat` is how much of that the scorer
    believes; at 0 a frame values an objective the same whether it is fresh or
    one hit from dead.
    """
    from playtest.engine import GameConfig, apply_command, legal_commands, new_game

    state = new_game(GameConfig(
        player_decks=["deck_aegis_percival", "deck_aegis_hector",
                      "deck_collective_adam"],
        ai_decks=["deck_guild_nautilus", "deck_ouwa_kamikiri",
                  "deck_church_elemiah"],
        seed=5, frames_per_side=3, terrain_decks={0: "control", 1: "control"},
    ))
    steps = 0
    while state.phase == "setup" and steps < 60:
        if state.pending is None:
            break
        state = apply_command(state, legal_commands(state, state.pending.seat)[0])
        steps += 1

    view = json.loads(json.dumps(view_for(state, 1)))
    snap = Snapshot(view)
    frame = next(f for f in snap.mine() if f.pos is not None)
    # Whichever objective tile this seat is actually paid for standing on --
    # picked by asking the scorer, so the comparison below is not between two
    # zeroes.
    tiles = [t for o in snap.objectives for t in o.tiles]
    goal = max(tiles, key=lambda t: S.objective_value(snap, frame, t, AIParams()))
    assert S.objective_value(snap, frame, goal, AIParams()) > 0

    hurt_view = json.loads(json.dumps(view))
    target = next(f for f in hurt_view["frames"] if f["id"] == frame.id)
    for zone, armour in target["armour"].items():
        target["damage"][zone] = max(0, armour - 1)
    hurt = Snapshot(hurt_view)
    hurt_frame = hurt.frame(frame.id)

    assert S.frailty(hurt_frame) > S.frailty(frame)

    off = AIParams().replace(retreat=0.0)
    on = AIParams().replace(retreat=1.5)
    # With the lever off, being nearly dead changes nothing.
    assert S.objective_value(hurt, hurt_frame, goal, off) == pytest.approx(
        S.objective_value(snap, frame, goal, off)
    )
    # With it on, the hurt frame wants the ground more -- and the fresh one
    # is unchanged, so this is about damage and not about the weight.
    assert S.objective_value(hurt, hurt_frame, goal, on) > S.objective_value(
        hurt, hurt_frame, goal, off
    )
    assert S.objective_value(snap, frame, goal, on) == pytest.approx(
        S.objective_value(snap, frame, goal, off)
    )


def test_planning_zero_is_exactly_the_old_gradient(cat, catalogue):
    """The off switch has to be genuinely off, or the A/B measured nothing."""
    from playtest.engine import GameConfig, apply_command, legal_commands, new_game

    state = new_game(GameConfig(
        player_decks=["deck_aegis_percival", "deck_aegis_hector",
                      "deck_collective_adam"],
        ai_decks=["deck_guild_nautilus", "deck_ouwa_kamikiri",
                  "deck_church_elemiah"],
        seed=5, frames_per_side=3, terrain_decks={0: "control", 1: "control"},
    ))
    steps = 0
    while state.phase == "setup" and steps < 60:
        if state.pending is None:
            break
        state = apply_command(state, legal_commands(state, state.pending.seat)[0])
        steps += 1
    snap = Snapshot(json.loads(json.dumps(view_for(state, 1))))
    off = AIParams().replace(planning=0.0)
    plan = S.plan_objectives(snap, off)
    assert plan.assigned == {}
    frame = next(f for f in snap.mine() if f.pos is not None)
    for index in range(len(snap.objectives)):
        assert plan.weight_for(frame.id, index) == pytest.approx(1.0)
    # And the tile value it produces is the one with no plan at all.
    assert S.objective_value(snap, frame, frame.pos, off, plan) == pytest.approx(
        S.objective_value(snap, frame, frame.pos, off, None)
    )


def test_the_plan_will_not_send_a_frame_at_occupied_ground(cat, catalogue):
    """Ground an enemy is standing on is not ground you get by walking at it.

    A frame cannot move through another, so a stand-on objective that is
    entirely occupied is worth far less than its stake suggests -- which is
    the half of "can we actually score this" that the distance gradient has no
    way to express.
    """
    from playtest.engine import GameConfig, apply_command, legal_commands, new_game

    state = new_game(GameConfig(
        player_decks=["deck_aegis_percival", "deck_aegis_hector",
                      "deck_collective_adam"],
        ai_decks=["deck_guild_nautilus", "deck_ouwa_kamikiri",
                  "deck_church_elemiah"],
        seed=5, frames_per_side=3, terrain_decks={0: "control", 1: "control"},
    ))
    steps = 0
    while state.phase == "setup" and steps < 60:
        if state.pending is None:
            break
        state = apply_command(state, legal_commands(state, state.pending.seat)[0])
        steps += 1
    snap = Snapshot(json.loads(json.dumps(view_for(state, 1))))

    stand_on = next(
        (o for o in snap.objectives if o.tiles and o.name in S._STAND_ON), None
    )
    assert stand_on is not None, "control deals objectives you stand on"
    goals = list(stand_on.tiles)
    assert S._contested(snap, stand_on, goals) == pytest.approx(1.0)

    # Stand an enemy on every tile of it. It is now worth a fraction.
    enemies = [f for f in snap.enemies() if f.pos is not None]
    for enemy, tile in zip(enemies, goals):
        enemy.pos = tile
    covered = min(len(enemies), len(goals))
    if covered:
        assert S._contested(snap, stand_on, goals) < 1.0
    # A token hunt is never blocked this way: standing near a reactor does not
    # stop anyone shooting it.
    hunt = next((o for o in snap.objectives if o.name in S._TOKEN_HUNT), None)
    if hunt is not None:
        assert S._contested(snap, hunt, list(hunt.tiles)) == pytest.approx(1.0)


def test_objectives_pull_the_evaluator(cat, catalogue):
    from playtest.engine.types import Pos

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["board"]["objectives"] = [{
        "name": "The Egg", "owner": 1, "defend": 1, "attack": 2,
        "tiles": [[9, 9]], "status": "unscored", "value": 0,
    }]
    snap = Snapshot(view)
    me = snap.frames["a0"]
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    on_egg = S.objective_value(snap, me, Pos(9, 9), params)
    far = S.objective_value(snap, me, Pos(0, 0), params)
    assert on_egg > far > 0 or (on_egg > 0 and far == 0)
    assert S.objective_value(snap, me, Pos(9, 9), params.replace(objective_weight=0.0)) == 0.0


def _mk(key, attacks, blocks, *, keywords=frozenset(), movement=0, init=5):
    """A synthetic card, for scorer tests that need exact stats."""
    from playtest.ai.view import CardInfo

    return CardInfo(
        key=key, name=key, group=key.split("_")[0], faction="",
        card_type="weapon", initiative=(init,), movement=movement,
        attacks={z: attacks.get(z, 0) for z in ZONES},
        ranges={z: 0 for z in ZONES},
        dtypes={z: None for z in ZONES},
        blocks={z: blocks.get(z, 0) for z in ZONES},
        text="", keywords=keywords, knockback=0, persistence=0,
    )


def test_guard_break_is_stopped_by_one_wide_blocker(cat, catalogue):
    """One card covers every attacked zone it blocks, so a wide block ends it.

    The engine used to demand a separate card per zone. Against a defender
    holding a single all-zone blocker, a three-zone Guard Break now lands
    nothing at all, and the scorer must say so.
    """
    breaker = _mk("ZZTest_Breaker", {"High": 2, "Mid": 2, "Low": 2}, {},
                  keywords=frozenset({"guardbreak"}))
    wide = _mk("ZZTest_Wide", {}, {"High": 1, "Mid": 1, "Low": 1})
    S.set_catalogue({wide.key: wide})

    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    zones = {"High": 2, "Mid": 2, "Low": 2}

    def value_against(on_field):
        view = _flat_view(catalogue, next(iter(cat.cards)))
        view["frames"][1]["onField"] = on_field
        view["frames"][1]["committed"] = []
        target = Snapshot(view).frames["b0"]
        return S.zone_attack_value(breaker, zones, target, prof, params)

    covered = value_against(
        [{"uid": "z1", "key": wide.key, "resolved": True, "faceDown": False}]
    )
    naked = value_against([])
    # One three-zone card answers all three zones, so the damage collapses and
    # what is left is mostly the tempo of forcing that card out. Under the old
    # per-zone rule this attack would have punched through two of the three.
    assert covered < 0.5 * naked, f"covered={covered:.2f} naked={naked:.2f}"
    # But it is not worthless: stripping a card is exactly what Guard Break is
    # for now, so the scorer must still rate it above nothing.
    assert covered > 0.0


def test_guard_break_lands_on_the_zone_nothing_covers(cat, catalogue):
    """A narrow blocker leaves its uncovered zones open, and those land."""
    breaker = _mk("ZZTest_Breaker", {"High": 2, "Mid": 2, "Low": 2}, {},
                  keywords=frozenset({"guardbreak"}))
    narrow = _mk("ZZTest_Narrow", {}, {"High": 1})
    S.set_catalogue({narrow.key: narrow})

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["frames"][1]["onField"] = [
        {"uid": "z1", "key": narrow.key, "resolved": True, "faceDown": False}
    ]
    snap = Snapshot(view)
    target = snap.frames["b0"]
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()

    narrow_value = S.zone_attack_value(
        breaker, {"High": 2, "Mid": 2, "Low": 2}, target, prof, params
    )
    S.set_catalogue({"ZZTest_Wide": _mk(
        "ZZTest_Wide", {}, {"High": 1, "Mid": 1, "Low": 1})})
    view2 = _flat_view(catalogue, next(iter(cat.cards)))
    view2["frames"][1]["onField"] = [
        {"uid": "z1", "key": "ZZTest_Wide", "resolved": True, "faceDown": False}
    ]
    wide_value = S.zone_attack_value(
        breaker, {"High": 2, "Mid": 2, "Low": 2},
        Snapshot(view2).frames["b0"], prof, params,
    )
    assert narrow_value > wide_value, (
        "Guard Break must be worth more against a one-zone blocker than a "
        "three-zone one"
    )


def test_guard_break_does_not_drain_the_block_budget_per_zone(cat):
    """`score_hand` must spend the defender's capacity once, not once a zone.

    Drawing it down zone by zone left the later zones looking undefended and
    inflated every Guard Break card at `commit_actions`.
    """
    breaker = _mk("ZZTest_Breaker", {"High": 2, "Mid": 2, "Low": 2}, {},
                  keywords=frozenset({"guardbreak"}))
    plain = _mk("ZZTest_Plain", {"High": 2, "Mid": 2, "Low": 2}, {})
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    health = {z: 4 for z in ZONES}

    gb = S.score_hand([breaker], prof, params, health)
    normal = S.score_hand([plain], prof, params, health)
    # Guard Break is still better than the same attack without it -- each zone
    # is answered separately -- but not by the runaway margin the per-zone
    # drawdown produced.
    assert gb >= normal
    assert gb < normal * 2.0


def test_block_choice_prefers_the_widest_blocker_against_guard_break(catalogue):
    """The ordering win the engine leaves to the player.

    Blocking continues while any card covers any open zone, so answering with
    the three-zone card costs one card and answering with the one-zone card
    costs two.
    """
    agent = Agent(seat=0, catalogue=catalogue, seed=1)
    wide = next(
        c for c in agent.catalogue.cards.values()
        if len(c.block_zones) == 3 and 2 not in c.blocks.values()
    )
    narrow = next(
        c for c in agent.catalogue.cards.values()
        if len(c.block_zones) == 1 and not c.is_attack
    )
    breaker = next(
        c for c in agent.catalogue.cards.values() if c.guard_break and c.is_attack
    )

    view = _flat_view(catalogue, next(iter(agent.catalogue.cards)))
    mine = view["frames"][0]
    mine["committed"] = [
        {"uid": "w", "key": wide.key, "resolved": False, "faceDown": False},
        {"uid": "n", "key": narrow.key, "resolved": False, "faceDown": False},
    ]
    view["log"] = [{"turn": 1, "text": f"Fb0 resolves {breaker.key} (initiative 5)"}]
    view["pending"] = {
        "seat": 0, "kind": "choose_block", "frameId": "a0",
        "prompt": "Fa0 must block High/Mid/Low (blocking is compulsory)",
        "options": [
            {"uid": "w", "key": wide.key, "zones": ["High", "Mid", "Low"]},
            {"uid": "n", "key": narrow.key, "zones": ["High", "Mid", "Low"]},
        ],
    }
    command = agent.act(json.loads(json.dumps(view)))
    assert command is not None
    assert command.payload["uid"] == "w", (
        f"expected the 3-zone {wide.key}, got {command.payload['uid']}"
    )


def test_resolving_readout_identifies_the_card(catalogue):
    """`resolving` answers outright what the log was being parsed for."""
    agent = Agent(seat=0, catalogue=catalogue, seed=1)
    key = next(k for k, c in agent.catalogue.cards.items() if c.is_attack)
    view = _flat_view(catalogue, key)
    view["frames"][0]["committed"] = [
        {"uid": "m1", "key": key, "resolved": False, "faceDown": False},
    ]
    view["resolving"] = {"frameId": "a0", "frameName": "Fa0", "seat": 0,
                         "mine": True, "steps": ["attack"], "key": key}
    snap = Snapshot(json.loads(json.dumps(view)))
    assert agent._resolving_card(snap, snap.frames["a0"]).key == key
    # And it declines to answer for a frame the engine is not resolving.
    assert agent._resolving_card(snap, snap.frames["b0"]) is None


def test_block_choice_reads_the_attackers_card_not_the_defenders(catalogue):
    """During a compulsory block the two frame ids deliberately differ.

    `resolving.frameId` is the attacker; `pending.frameId` is us. Guard Break
    detection must follow the attacker, or a Guard Break coming in from a frame
    with a different name goes unnoticed.
    """
    agent = Agent(seat=0, catalogue=catalogue, seed=1)
    wide = next(
        c for c in agent.catalogue.cards.values()
        if len(c.block_zones) == 3 and 2 not in c.blocks.values()
    )
    narrow = next(
        c for c in agent.catalogue.cards.values()
        if len(c.block_zones) == 1 and not c.is_attack
    )
    breaker = next(
        c for c in agent.catalogue.cards.values() if c.guard_break and c.is_attack
    )
    view = _flat_view(catalogue, next(iter(agent.catalogue.cards)))
    view["frames"][0]["committed"] = [
        {"uid": "w", "key": wide.key, "resolved": False, "faceDown": False},
        {"uid": "n", "key": narrow.key, "resolved": False, "faceDown": False},
    ]
    # Attacker is b0; the decision belongs to a0. No log line at all, so the
    # readout is the only source.
    view["log"] = []
    view["resolving"] = {
        "frameId": "b0", "frameName": "Fb0", "seat": 1, "mine": False,
        "steps": [], "key": breaker.key,
        "attack": {"targetKind": "frame", "targetId": "a0",
                   "zones": {"High": 2, "Mid": 2, "Low": 2},
                   "blocked": [], "pendingZones": ["High", "Mid", "Low"],
                   "guardBreak": True},
    }
    view["pending"] = {
        "seat": 0, "kind": "choose_block", "frameId": "a0",
        "prompt": "must block", "options": [
            {"uid": "n", "key": narrow.key, "zones": ["High", "Mid", "Low"]},
            {"uid": "w", "key": wide.key, "zones": ["High", "Mid", "Low"]},
        ],
    }
    snap = Snapshot(json.loads(json.dumps(view)))
    assert agent._incoming_is_guard_break(snap) is True
    command = agent.act(json.loads(json.dumps(view)))
    assert command.payload["uid"] == "w"


def test_duplicate_frame_names_do_not_produce_a_wrong_answer(catalogue):
    """Two frames sharing a name: the log cannot say whose card resolved.

    The old code matched the log's frame name and would confidently hand back
    the *other* frame's card. Now the name check is gated on uniqueness, so it
    falls back to the structural face-up signal instead.
    """
    agent = Agent(seat=0, catalogue=catalogue, seed=1)
    mine_key, theirs_key = [
        k for k, c in list(agent.catalogue.cards.items()) if c.is_attack
    ][:2]
    view = _flat_view(catalogue, next(iter(agent.catalogue.cards)))
    for frame in view["frames"]:
        frame["name"] = "Percival MkIV"          # same frame on both sides
    view["frames"][0]["committed"] = [
        {"uid": "m1", "key": mine_key, "resolved": False, "faceDown": False},
    ]
    # The log's most recent line is the *opponent's* card, under the same name.
    view["log"] = [
        {"turn": 1, "text": f"Percival MkIV resolves {theirs_key} (initiative 5)"},
    ]
    snap = Snapshot(json.loads(json.dumps(view)))
    got = agent._resolving_card(snap, snap.frames["a0"])
    assert got is not None and got.key == mine_key, (
        f"took the other frame's card: {got.key if got else None}"
    )


def test_team_plan_is_formed_and_shared_across_frames(catalogue):
    """All three frames plan against the same enemy within one turn."""
    state = deployed(make_game(seed=44, frames=3))
    agent = Agent(seat=0, catalogue=catalogue, seed=1)
    seen: list = []
    steps = 0
    while not is_over(state) and state.pending is not None and steps < 400:
        seat = int(state.pending.seat)
        view = json.loads(json.dumps(view_for(state, seat)))
        if seat == 0 and state.pending.kind == "commit_actions":
            snap = Snapshot(view)
            agent._observe(snap)
            plan = agent.team_plan(snap)
            seen.append((snap.turn, plan.target_id, plan.zone))
        command = (agent if seat == 0 else RandomAgent(seat=1, seed=2)).act(view)
        state = apply_command(state, command)
        steps += 1
        if len(seen) >= 3:
            break
    assert len(seen) >= 3, "expected three frames to commit in turn 1"
    turns = {t for t, _, _ in seen}
    targets = {tgt for _, tgt, _ in seen}
    assert turns == {1}, "all three commits should be the same turn"
    assert len(targets) == 1, f"frames planned against different targets: {targets}"
    assert next(iter(targets)) is not None
    # And it names a zone to concentrate on.
    assert all(z in ZONES for _, _, z in seen)


def test_team_plan_is_reused_within_a_turn_and_replaced_between_turns(catalogue):
    """Formed once per turn, not re-derived per decision."""
    state = deployed(make_game(seed=52, frames=2))
    agent = Agent(seat=0, catalogue=catalogue, seed=3)
    snap = Snapshot(json.loads(json.dumps(view_for(state, 0))))
    agent._observe(snap)
    first = agent.team_plan(snap)
    again = agent.team_plan(snap)
    assert first is again, "the plan must be cached, not rebuilt every call"
    assert agent.stats.get("focus_formed") == 1

    # A later turn gets its own plan.
    later = Snapshot(json.loads(json.dumps(view_for(state, 0))))
    later.turn = first.turn + 1
    fresh = agent.team_plan(later)
    assert fresh is not first
    assert fresh.turn == first.turn + 1


def test_team_plan_is_abandoned_when_the_target_dies(catalogue):
    """Piling onto a corpse is worse than not focusing at all."""
    state = deployed(make_game(seed=61, frames=3))
    agent = Agent(seat=0, catalogue=catalogue, seed=5)
    view = json.loads(json.dumps(view_for(state, 0)))
    snap = Snapshot(view)
    agent._observe(snap)
    plan = agent.team_plan(snap)
    assert plan.target_id is not None

    # Kill the chosen target and re-ask within the same turn.
    dead = json.loads(json.dumps(view))
    for frame in dead["frames"]:
        if frame["id"] == plan.target_id:
            frame["alive"] = False
            frame["pos"] = None
    after = Snapshot(dead)
    replanned = agent.team_plan(after)
    assert replanned is not plan
    assert replanned.target_id != plan.target_id
    assert agent.stats.get("focus_abandoned") == 1
    # Whatever it switched to must be alive.
    if replanned.target_id is not None:
        assert after.frames[replanned.target_id].alive


def test_focus_prefers_a_target_the_squad_can_actually_reach(catalogue):
    """A focus target nobody can threaten is worthless, however soft it is."""
    agent = Agent(seat=0, catalogue=catalogue, seed=7)
    view = _flat_view(catalogue, next(iter(agent.catalogue.cards)))
    key = next(k for k, c in agent.catalogue.cards.items()
               if c.is_attack and not c.is_ranged)
    view["frames"][0]["hand"] = [{"uid": "h1", "key": key}]
    view["frames"][0]["movement"] = 1          # so 5 tiles really is out of reach
    # b0 is adjacent (reachable). Add a badly wounded but far-away enemy.
    far = json.loads(json.dumps(view["frames"][1]))
    far.update(id="b1", pos={"x": 9, "y": 9},
               damage={"High": 3, "Mid": 3, "Low": 3})
    view["frames"].append(far)
    snap = Snapshot(json.loads(json.dumps(view)))
    plan = agent._choose_focus(snap)
    assert plan.target_id == "b0", (
        "picked the unreachable wounded frame over the one it can hit"
    )


def test_focus_is_a_preference_not_a_rule(catalogue):
    """Setting focus_fire to 0 removes the bias entirely."""
    agent = Agent(seat=0, catalogue=catalogue, params={"focus_fire": 0.0}, seed=9)
    state = deployed(make_game(seed=70, frames=2))
    snap = Snapshot(json.loads(json.dumps(view_for(state, 0))))
    agent._observe(snap)
    target, weight = agent._focus_weight(agent.team_plan(snap), 1.0)
    assert (target, weight) == (None, 0.0)


def test_live_card_text_is_never_pruned_as_dominated(cat):
    """Reads the catalogue flag, so it corrects itself as effects land."""
    from playtest.ai.view import CardInfo

    def make(key, attacks, blocks, text="", deferred=False):
        return CardInfo(
            key=key, name=key, group="G", faction="", card_type="pilot",
            initiative=(5,), movement=0,
            attacks={z: attacks.get(z, 0) for z in ZONES},
            ranges={z: 0 for z in ZONES}, dtypes={z: None for z in ZONES},
            blocks={z: blocks.get(z, 0) for z in ZONES},
            text=text, keywords=frozenset(), knockback=0, persistence=0,
            not_implemented=deferred,
        )

    spear = make("ZZ_spear", {"High": 2}, {"High": 1})
    inert = make("ZZ_pilot_inert", {}, {"High": 1}, text="Do a thing", deferred=True)
    live = make("ZZ_pilot_live", {}, {"High": 1}, text="Do a thing", deferred=False)
    # While the text is inert the card is comparable on printed stats.
    assert S.dominates(spear, inert)
    # The day the engine implements it, it stops being dead weight.
    assert not S.dominates(spear, live)
    assert not S.carries_live_text(inert)
    assert S.carries_live_text(live)


def test_a_summoned_attacker_is_not_the_worst_card_in_the_hand(cat):
    """What three human wins were built on, and the scorer could not see.

    `Attack Dog_Rex and Rover` leaves a drone on the board that attacks every
    turn for free; in one of those games it dealt 4 damage and landed the
    killing blow. The scorer rated it **0.15** -- the worst card available --
    because a summon was not in its model of a card at all, so all it could
    see was a one-damage poke.
    """
    dog = cat.get("Attack Dog_Rex and Rover")
    poke = cat.get("Spear_Thrust")
    assert dog is not None and poke is not None
    assert dog.summons and not poke.summons

    prof = S.profile(cat.playable_for("Aegis"), peak_q=0.9)
    health = {"High": 4, "Mid": 4, "Low": 4}
    params = AIParams()
    blind = params.replace(tempo=0.0)

    # Turn 2 of five, with nothing yet in reach -- the turn it is played on.
    def rate(card, p):
        return S.score_hand([card], prof, p, health,
                            opportunity={0: p.reach}, turn=2)

    assert rate(dog, blind) < rate(poke, blind), (
        "this test is only meaningful while the old model rated it below a "
        "one-damage attack"
    )
    assert rate(dog, params) > rate(dog, blind)

    # And the value is in the turns it will get, so it is worth less late.
    early = S.score_hand([dog], prof, params, health,
                         opportunity={0: params.reach}, turn=1)
    late = S.score_hand([dog], prof, params, health,
                        opportunity={0: params.reach}, turn=5)
    assert early > late


def test_an_extra_action_is_worth_something_and_nothing_on_the_last_turn(cat):
    """`Wunderkid_Hyper` buys an action next turn -- and there is no next turn."""
    hyper = cat.get("Wunderkid_Hyper")
    assert hyper is not None and hyper.key in S.ACTION_ECONOMY
    prof = S.profile(cat.playable_for("Revolution"), peak_q=0.9)
    health = {"High": 4, "Mid": 4, "Low": 4}
    params = AIParams()

    def rate(p, turn):
        return S.score_hand([hyper], prof, p, health,
                            opportunity={0: p.reach}, turn=turn)

    assert rate(params, 2) > rate(params.replace(tempo=0.0), 2)
    assert rate(params, 5) == pytest.approx(rate(params.replace(tempo=0.0), 5))


def test_the_block_budget_is_spent_in_initiative_order(cat):
    """A cheap fast hit pulls the guard so the slow heavy one lands.

    Blocking is compulsory and the engine resolves by initiative, so the
    attack that lands first is the one that eats a blocker. The scorer used to
    draw the defender's block budget down in order of *decreasing damage* --
    handing the block to the biggest attack and letting the small one through,
    which is the exact inverse of the sequence, and left it unable to see that
    pairing a fast cheap attack with a slow heavy one is worth anything.
    """
    fast = cat.get("Spear_Thrust")            # initiative 7, 1 damage
    heavy = cat.get("Chainsaw_Disembowel")    # initiative 3, 4 damage
    assert fast is not None and heavy is not None
    assert fast.init > heavy.init
    assert sum(fast.attacks.values()) < sum(heavy.attacks.values())

    prof = S.profile(cat.playable_for("Revolution"), peak_q=0.9)
    health = {"High": 4, "Mid": 4, "Low": 4}
    # Offence alone: the defensive terms dwarf it and would hide the effect.
    params = AIParams().replace(
        defense=0.0, survival=0.0, caution=0.0, concentration=0.0, tempo=0.0
    )

    # The same two cards and the same damage either way -- only which of them
    # resolves first differs. The cheap one going first is the sequence that
    # works, because the block it pulls is a block the heavy one no longer
    # meets; the heavy one going first spends itself on the guard.
    cheap_first = S.score_hand([fast, heavy], prof, params, health, turn=2)
    swapped = S.score_hand(
        [
            replace(fast, initiative=heavy.initiative),
            replace(heavy, initiative=fast.initiative),
        ],
        prof, params, health, turn=2,
    )
    assert cheap_first > swapped


def test_a_rare_but_lethal_card_is_guarded_against(cat, catalogue):
    """The failure two real human wins were built on.

    Every one of the four frames that died across those games died to *one*
    card, from full health on that zone. The scorer's old test asked whether
    the pool's damped peak hit was lethal -- a question about the typical
    card -- and on the zone that actually killed the frame it answered no: 12
    of the 127 Mid-attacking cards in the pool could destroy Mid armour of 3
    outright, and the 0.9 quantile of that pool reads 2. So `one_shot` was
    False, `need` was 0, and the survival term contributed nothing at all.

    The replacement asks how likely it is that one of the cards they are about
    to play is lethal, which is the question a player is actually asking.
    """
    pool = [c for c in cat.cards.values() if c.attacks.get("Mid", 0) > 0][:200]
    assert pool, "the catalogue must have Mid attackers"
    prof = S.profile(pool, peak_q=0.9)
    armour = {"High": 4, "Mid": 3, "Low": 3}
    lethal = [c for c in pool if c.attacks.get("Mid", 0) >= armour["Mid"]]
    assert lethal, "and some of them must be able to one-shot Mid armour of 3"
    assert prof.peak_atk["Mid"] < armour["Mid"], (
        "this test is only meaningful while the damped peak misses them"
    )

    # The old model: blind to it. (Sustained pressure may still flag the zone
    # as risky -- what it cannot see is that one card ends the frame, which is
    # what decides whether the survival term counts full or half.)
    _risk, one_shot, need = S.threat_profile(prof, armour, 2, caution=0.0)
    assert one_shot["Mid"] is False

    # The shipped model: guards it, and asks for a blocker.
    _risk, one_shot, need = S.threat_profile(
        prof, armour, 2, caution=AIParams().caution
    )
    assert one_shot["Mid"] is True
    assert need["Mid"] >= 1

    # And it stays a claim about this zone. Nothing in the pool can take High
    # armour of 4 off in one hit, so High is not guarded as though it could.
    assert max(c.attacks.get("High", 0) for c in pool) < armour["High"]
    assert one_shot["High"] is False

    # And a hand that cannot cover it is scored as the gamble it is.
    blind = [c for c in pool if "Mid" not in c.block_zones][:2]
    if len(blind) == 2:
        assert S.survival_deficit(
            blind, prof, armour, caution=AIParams().caution
        ) > 0


def test_one_shot_risk_compounds_over_the_cards_they_will_play(cat):
    """Two cards at a 10% rate is 19%, not 20% -- as in `block_probability`."""
    pool = [c for c in cat.cards.values() if c.attacks.get("Mid", 0) > 0][:100]
    prof = S.profile(pool)
    armour = {"High": 9, "Mid": 3, "Low": 9}
    one = S.one_shot_risk(prof, armour, 1)["Mid"]
    two = S.one_shot_risk(prof, armour, 2)["Mid"]
    assert 0.0 < one < two < 1.0
    assert two == pytest.approx(1.0 - (1.0 - one) ** 2)
    # A zone nothing in the pool can one-shot carries no risk at all.
    assert S.one_shot_risk(prof, {"High": 99, "Mid": 99, "Low": 99}, 2)["Mid"] == 0.0


def test_the_beginner_preset_does_not_see_the_one_shot_coming(catalogue):
    """The difficulty gap is a model the beginner lacks, not a shaved weight."""
    assert preset("beginner").caution == 0.0
    assert preset("standard").caution > 0.0
    assert preset("veteran").caution > 0.0


def test_block_probability_is_not_linear_in_hidden_cards(cat, catalogue):
    """Two cards at a 0.4 block rate cover 64%, not 80%."""
    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["frames"][1]["onField"] = []          # no known blocker, only hidden
    view["frames"][1]["committed"] = [
        {"uid": "h1", "resolved": False, "faceDown": True},
        {"uid": "h2", "resolved": False, "faceDown": True},
    ]
    snap = Snapshot(view)
    target = snap.frames["b0"]
    prof = S.Profile(n=10)
    for z in ZONES:
        prof.block_freq[z] = 0.4
    dummy = next(c for c in cat.cards.values() if c.is_attack)
    assert S.block_probability(target, ["Mid"], dummy, prof) == pytest.approx(0.64)


def test_shiny_thing_is_valued_even_though_it_has_no_tiles(cat, catalogue):
    """The one objective whose `tiles` are empty -- it lives on its token.

    An earlier version skipped every objective with no tiles, which silently
    dropped the Shiny Thing: across six games nobody ever picked it up.
    """
    from playtest.engine.types import Pos

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["board"]["objectives"] = [{
        "name": "Shiny Thing", "owner": 1, "defend": 1, "attack": 2,
        "tiles": [], "status": "unscored", "value": 0,
    }]
    view["tokens"] = [{
        "id": "s1", "kind": "shiny", "pos": {"x": 8, "y": 8},
        "hp": 0, "maxHp": 0, "alive": True, "carrier": None,
    }]
    snap = Snapshot(view)
    me = snap.frames["a0"]
    params = AIParams()
    on_token = S.objective_value(snap, me, Pos(8, 8), params)
    beside = S.objective_value(snap, me, Pos(7, 8), params)
    far = S.objective_value(snap, me, Pos(0, 0), params)
    assert on_token > beside > far


def test_every_card_text_is_implemented(cat):
    """Nothing is deferred any more -- and the flag must stay honest if it is.

    A card whose text the engine ignores has to say so, because the scorer
    prices a card off its printed numbers and would otherwise happily pay for
    text that never fires.
    """
    deferred = [c for c in cat.cards.values() if c.not_implemented]
    assert not deferred, (
        "cards flagged as unimplemented: "
        + ", ".join(sorted(c.key for c in deferred))
    )
    # And a card whose value is all text still prices sanely off its block.
    pilot = next(c for c in cat.cards.values() if c.card_type == "pilot")
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()
    health = {z: 4 for z in ZONES}
    assert S.score_hand([pilot], prof, params, health, pressure=0.0) >= 0.0


def test_objective_view_parses_tally(cat, catalogue):
    """Snapshot parses tally dict and tally_label on objectives."""
    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["board"]["objectives"] = [{
        "name": "Solar Farm", "owner": None, "defend": 3, "attack": 3,
        "tiles": [[5, 5]], "status": "unscored", "value": 3,
        "tally": {"0": 4, "1": 2}, "tally_label": "charge",
    }]
    snap = Snapshot(view)
    assert len(snap.objectives) == 1
    assert snap.objectives[0].tally == {0: 4, 1: 2}
    assert snap.objectives[0].tally_label == "charge"


def test_solar_farm_tally_and_clinch(cat, catalogue):
    """Solar Farm value drops to 0 when charge lead exceeds max possible opponent gain."""
    from playtest.engine.types import Pos

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["turn"] = 4
    # On turn 4, cleanups_left = 6 - 4 + 1 = 3.
    # With 1 enemy frame, max opponent possible gain is 3 * 1 = 3.
    # Case 1: Clinched: our charge = 10, opp charge = 1 (10 > 1 + 3).
    view["board"]["objectives"] = [{
        "name": "Solar Farm", "owner": None, "defend": 3, "attack": 3,
        "tiles": [[5, 5]], "status": "unscored", "value": 3,
        "tally": {"0": 10, "1": 1},
    }]
    snap_clinched = Snapshot(view)
    me = snap_clinched.frames["a0"]
    params = AIParams()
    assert S.objective_value(snap_clinched, me, Pos(5, 5), params) == 0.0

    # Case 2: Not clinched: our charge = 2, opp charge = 1 (2 <= 1 + 3).
    view["board"]["objectives"][0]["tally"] = {"0": 2, "1": 1}
    snap_open = Snapshot(view)
    assert S.objective_value(snap_open, me, Pos(5, 5), params) > 0.0


def test_solar_farm_multi_frame_diminishing_returns(cat, catalogue):
    """Multiple frames huddling on Solar Farm receive diminishing or zero value."""
    from playtest.engine.types import Pos

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["turn"] = 2
    # Add a second and third teammate
    a1 = dict(view["frames"][0], id="a1", name="Fa1", pos={"x": 5, "y": 5})
    a2 = dict(view["frames"][0], id="a2", name="Fa2", pos={"x": 5, "y": 5})
    view["frames"].extend([a1, a2])

    view["board"]["objectives"] = [{
        "name": "Solar Farm", "owner": None, "defend": 3, "attack": 3,
        "tiles": [[5, 5]], "status": "unscored", "value": 3,
        "tally": {"0": 2, "1": 1},
    }]

    # Case A: 2 teammates already on Solar Farm -> value for a0 is 0.0
    snap_two_mates = Snapshot(view)
    a0 = snap_two_mates.frames["a0"]
    params = AIParams()
    assert S.objective_value(snap_two_mates, a0, Pos(5, 5), params) == 0.0

    # Case B: 1 teammate on Solar Farm, but our team is ahead (margin >= 1) -> 0.0
    view["frames"] = [view["frames"][0], view["frames"][1], a1]  # only a1 on farm
    view["board"]["objectives"][0]["tally"] = {"0": 3, "1": 1}
    snap_one_mate_ahead = Snapshot(view)
    assert S.objective_value(snap_one_mate_ahead, snap_one_mate_ahead.frames["a0"], Pos(5, 5), params) == 0.0

    # Case C: 1 teammate on Solar Farm, tied (margin == 0) -> small value (0.2x)
    view["board"]["objectives"][0]["tally"] = {"0": 1, "1": 1}
    snap_one_mate_tied = Snapshot(view)
    val_tied = S.objective_value(snap_one_mate_tied, snap_one_mate_tied.frames["a0"], Pos(5, 5), params)
    assert val_tied > 0.0

    # Case D: No teammates on Solar Farm -> full value (1.0x) > tied (0.2x)
    view["frames"] = [view["frames"][0], view["frames"][1]]  # remove a1
    snap_no_mates = Snapshot(view)
    val_none = S.objective_value(snap_no_mates, snap_no_mates.frames["a0"], Pos(5, 5), params)
    assert val_none > val_tied


def test_the_egg_camping_enemy_and_ally_priority(cat, catalogue):
    """Standing on The Egg is boosted when contesting an enemy, discounted if ally already there."""
    from playtest.engine.types import Pos

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["turn"] = 3
    egg_tile = [6, 5]
    view["board"]["objectives"] = [{
        "name": "The Egg", "owner": 1, "defend": 1, "attack": 2,
        "tiles": [egg_tile], "status": "unscored", "value": 0,
    }]
    # Case 1: Enemy is on egg_tile
    view["frames"][1]["pos"] = {"x": 6, "y": 5}
    snap_contested = Snapshot(view)
    me = snap_contested.frames["a0"]
    params = AIParams()
    val_contested = S.objective_value(snap_contested, me, Pos(6, 5), params)

    # Case 2: Enemy is elsewhere
    view["frames"][1]["pos"] = {"x": 0, "y": 0}
    snap_uncontested = Snapshot(view)
    val_uncontested = S.objective_value(snap_uncontested, snap_uncontested.frames["a0"], Pos(6, 5), params)
    assert val_contested > val_uncontested

    # Case 3: Teammate is already on The Egg
    a1 = dict(view["frames"][0], id="a1", name="Fa1", pos={"x": 6, "y": 5})
    view["frames"].append(a1)
    snap_ally_on_egg = Snapshot(view)
    val_ally_on_egg = S.objective_value(snap_ally_on_egg, snap_ally_on_egg.frames["a0"], Pos(6, 5), params)
    assert val_uncontested > val_ally_on_egg


def test_inferred_tactical_expectations_ranged_and_melee(cat, catalogue):
    """Inferred tactical expectations accurately reflect distance and elevation."""
    view = _flat_view(catalogue, next(iter(cat.cards)))
    snap = Snapshot(view)
    me = snap.frames["a0"]
    them = snap.frames["b0"]

    # At range 7 (out of melee reach since movement is 4): opponent MUST use ranged, blocking Mid 95%
    exp_blk_ranged, exp_atk_ranged = S.inferred_tactical_expectations(me, them, cur_dist=7)
    assert exp_blk_ranged["Mid"] >= 0.90
    assert exp_blk_ranged["Low"] <= 0.05

    # At distance 1 (melee range): heavy melee attacks bias Low blocks to 60%
    exp_blk_melee, exp_atk_melee = S.inferred_tactical_expectations(me, them, cur_dist=1)
    assert exp_blk_melee["Low"] >= 0.55

    # Elevation shift: when actor is higher (delta_elev > 0), opponent melee shifts down,
    # so incoming High attack is pruned and Mid/Low are primary.
    _, exp_atk_uphill = S.inferred_tactical_expectations(me, them, cur_dist=1, delta_elev=1)
    assert exp_atk_uphill["High"] <= 0.10
    assert exp_atk_uphill["Mid"] >= 0.50


def test_stripped_armor_survival_imperative(cat):
    """A frame with a stripped zone prioritizes holding blocks on that zone."""
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()

    low_blocker = _mk("ZZ_LowBlock", {"Mid": 2}, {"Low": 1})
    high_blocker = _mk("ZZ_HighBlock", {"Mid": 2}, {"High": 1})

    # Stripped Low zone under pressure
    health = {"High": 4, "Mid": 4, "Low": 0}
    last_hit = {"High": False, "Mid": False, "Low": True}

    score_low = S.score_hand([low_blocker], prof, params, health, pressure=1.0, last_hit=last_hit)
    score_high = S.score_hand([high_blocker], prof, params, health, pressure=1.0, last_hit=last_hit)

    assert score_low > score_high + 2.0, (
        f"Holding a block for a stripped zone must score significantly higher: "
        f"got {score_low} vs {score_high}"
    )


# --------------------------------------------------------------------------
# Two-level AI policies (Team Policy + Per-Frame Policies + Learned / GA)
# --------------------------------------------------------------------------


def test_every_shipped_deck_has_a_valid_baseline_policy():
    """Every shipped deck CSV has a baseline role and valid parameter nudges."""
    from playtest.ai.policy import DECK_BASELINES, ROLES, PolicyBundle, default_role_for
    from playtest.engine import available_decks, load_frames

    frame_names = set(load_frames())
    decks = available_decks()
    assert decks, "expected shipped decks"
    for deck in decks:
        assert deck in DECK_BASELINES, f"missing baseline policy for {deck}"
        baseline = DECK_BASELINES[deck]
        assert baseline.role in ROLES
        assert baseline.frame in frame_names
        assert default_role_for(deck) == baseline.role
        # Resolving against standard preset stays strictly inside schema bounds.
        resolved = PolicyBundle().resolve_frame(deck_name=deck, frame_name=baseline.frame)
        assert resolved.role == baseline.role
        assert resolved.source == "baseline"
        bounds = {e["name"]: (e["min"], e["max"]) for e in PARAM_SCHEMA}
        for key, val in resolved.params.to_dict().items():
            lo, hi = bounds[key]
            assert lo <= val <= hi, f"{deck}.{key}={val} outside [{lo},{hi}]"


def test_per_frame_policies_differentiate_duplicate_frames_and_custom_params(catalogue):
    """Two copies of the same frame can hold distinct roles and custom weights."""
    from playtest.ai.policy import FramePolicy, PolicyBundle, TeamPolicy

    state = deployed(
        new_game(
            GameConfig(
                player_decks=["deck_aegis_percival", "deck_aegis_hector"],
                ai_decks=["deck_ouwa_kuwagata", "deck_ouwa_kuwagata"],
                seed=7,
                frames_per_side=2,
            )
        ),
        seed=7,
    )
    bundle = PolicyBundle(
        team=TeamPolicy(preset="standard", params={"role_synergy": 1.2}),
        frame_slots=[
            FramePolicy(role="assassin", params={"lethality": 2.2}),
            FramePolicy(role="objective_holder", params={"objective_weight": 3.6}),
        ],
        deck_names=["deck_ouwa_kuwagata", "deck_ouwa_kuwagata"],
    )
    agent = Agent(seat=1, catalogue=catalogue, params=bundle, seed=4)
    snap = Snapshot(json.loads(json.dumps(view_for(state, 1))))
    mine = snap.mine()
    assert len(mine) == 2

    fp0 = agent.policy_for(mine[0], snap)
    fp1 = agent.policy_for(mine[1], snap)
    assert fp0.role == "assassin"
    assert fp1.role == "objective_holder"
    assert fp0.params.lethality == pytest.approx(2.2)
    assert fp1.params.objective_weight == pytest.approx(3.6)
    assert fp0.focus_affinity > fp1.focus_affinity
    assert fp1.objective_affinity > fp0.objective_affinity


def test_team_policy_routes_objectives_and_focus_by_frame_roles(catalogue):
    """Objective Holders claim stand-on ground while Snipers/Assassins hunt & focus."""
    from playtest.ai.policy import FramePolicy, PolicyBundle, TeamPolicy

    state = deployed(
        new_game(
            GameConfig(
                player_decks=["deck_aegis_percival", "deck_aegis_hector", "deck_collective_adam"],
                ai_decks=["deck_aegis_hector", "deck_guild_nautilus", "deck_collective_fenrir"],
                seed=19,
                frames_per_side=3,
                terrain_decks={0: "control", 1: "siege"},
            )
        ),
        seed=19,
    )
    bundle = PolicyBundle(
        team=TeamPolicy(preset="standard", params={"planning": 1.0, "role_synergy": 1.4}),
        frame_slots=[
            FramePolicy(role="objective_holder"),
            FramePolicy(role="sniper"),
            FramePolicy(role="assassin"),
        ],
        deck_names=["deck_aegis_hector", "deck_guild_nautilus", "deck_collective_fenrir"],
    )
    agent = Agent(seat=1, catalogue=catalogue, params=bundle, seed=9)
    snap = Snapshot(json.loads(json.dumps(view_for(state, 1))))
    mine = snap.mine()
    holder, sniper, assassin = mine[0], mine[1], mine[2]

    # TeamPlan gives the Assassin/Sniper higher focus participation than the Objective Holder.
    team_plan = agent.team_plan(snap)
    assert team_plan is not None and team_plan.target_id is not None
    assert team_plan.frame_focus[assassin.id] > team_plan.frame_focus[holder.id]
    assert team_plan.frame_focus[sniper.id] > team_plan.frame_focus[holder.id]

    # ObjectivePlan assigns higher role weight on stand-on objectives to the Objective Holder
    # and higher role weight on token hunts to the Sniper.
    obj_plan = agent.objective_plan(snap)
    stand_idx = next(
        (
            i for i, o in enumerate(snap.objectives)
            if o.name in S._STAND_ON and o.value_for(1) > 0 and S.objective_goals(snap, o)
        ),
        None,
    )
    hunt_idx = next(
        (
            i for i, o in enumerate(snap.objectives)
            if o.name in S._TOKEN_HUNT and o.value_for(1) > 0 and S.objective_goals(snap, o)
        ),
        None,
    )
    assert stand_idx is not None or hunt_idx is not None
    if stand_idx is not None:
        assert obj_plan.role_weights[(holder.id, stand_idx)] > obj_plan.role_weights[(sniper.id, stand_idx)]
    if hunt_idx is not None:
        assert obj_plan.role_weights[(sniper.id, hunt_idx)] > obj_plan.role_weights[(holder.id, hunt_idx)]


def test_learned_policies_roundtrip_and_ga_genome_encoding(tmp_path, catalogue):
    """Learned policies persist to JSON, load in Agent, and round-trip GA genomes."""
    from playtest.ai.policy import (
        FRAME_GENOME_KEYS,
        TEAM_GENOME_KEYS,
        FramePolicy,
        LearnedPolicyStore,
        PolicyBundle,
        TeamPolicy,
        decode_frame_genome,
        decode_team_genome,
        encode_frame_genome,
        encode_team_genome,
        genome_bounds,
        load_learned_policies,
        save_learned_policies,
    )

    # GA genome encode/decode round-trip.
    frame_vec = encode_frame_genome(AIParams().replace(aggression=1.75, lethality=1.5))
    assert len(frame_vec) == len(FRAME_GENOME_KEYS)
    assert len(genome_bounds(FRAME_GENOME_KEYS)) == len(FRAME_GENOME_KEYS)
    decoded_fp = decode_frame_genome(frame_vec, role="assassin", meta={"generation": 5})
    assert decoded_fp.params["aggression"] == pytest.approx(1.75)
    assert decoded_fp.params["lethality"] == pytest.approx(1.5)
    assert decoded_fp.meta["generation"] == 5

    team_vec = encode_team_genome(AIParams().replace(focus_fire=1.1, planning=0.4, role_synergy=1.3))
    assert len(team_vec) == len(TEAM_GENOME_KEYS)
    decoded_tp = decode_team_genome(team_vec)
    assert decoded_tp.params["focus_fire"] == pytest.approx(1.1)
    assert decoded_tp.params["role_synergy"] == pytest.approx(1.3)

    # Disk persistence + Agent resolution under role="learned".
    store = LearnedPolicyStore()
    store.set_frame(
        "deck_collective_fenrir",
        role="assassin",
        params={"aggression": 1.9, "lethality": 2.4, "tempo": 1.8},
        meta={"generation": 12, "fitness": 1.65},
    )
    path = save_learned_policies(store, tmp_path / "learned.json")
    loaded = load_learned_policies(path)
    assert "deck_collective_fenrir" in loaded.frames

    bundle = PolicyBundle(
        team=TeamPolicy(preset="standard"),
        frame_slots=[FramePolicy(role="learned")],
        deck_names=["deck_collective_fenrir"],
        learned_path=str(path),
    )
    agent = Agent(seat=1, catalogue=catalogue, params=bundle, seed=1)
    state = deployed(
        new_game(
            GameConfig(
                player_decks=["deck_aegis_percival"],
                ai_decks=["deck_collective_fenrir"],
                seed=5,
                frames_per_side=1,
            )
        ),
        seed=5,
    )
    snap = Snapshot(json.loads(json.dumps(view_for(state, 1))))
    resolved = agent.policy_for(snap.mine()[0], snap)
    assert resolved.source == "learned"
    assert resolved.params.aggression == pytest.approx(1.9)
    assert resolved.params.lethality == pytest.approx(2.4)
    # Full game plays legally under learned policies.
    final = play(
        make_game(seed=13),
        {
            0: Agent(seat=0, catalogue=catalogue, params=bundle, seed=1),
            1: Agent(seat=1, catalogue=catalogue, params={"useFrameRoles": False}, seed=2),
        },
    )
    assert is_over(final)


def test_arena_parses_roles_uniform_and_policy_json(tmp_path):
    """Arena supports uniform mode, per-slot roles, and @policy.json bundles."""
    from playtest.ai.policy import FramePolicy, PolicyBundle, TeamPolicy

    uniform = arena.parse_side("standard:use_frame_roles=0")
    assert isinstance(uniform.params, PolicyBundle)
    assert uniform.params.team.use_frame_roles is False

    roled = arena.parse_side("standard:roles=bruiser/sniper/objective_holder,role_synergy=1.4")
    assert [fp.role for fp in roled.params.frame_slots] == ["bruiser", "sniper", "objective_holder"]
    assert roled.params.team_params().role_synergy == pytest.approx(1.4)

    pfile = tmp_path / "ga_best.json"
    pfile.write_text(
        json.dumps(
            PolicyBundle(
                team=TeamPolicy(preset="veteran", params={"role_synergy": 1.3}),
                frame_slots=[FramePolicy(role="sniper", params={"standoff": 2.4})],
            ).to_dict()
        ),
        encoding="utf-8",
    )
    from_file = arena.parse_side(f"@{pfile}")
    assert from_file.label == "ga_best"
    assert from_file.params.frame_slots[0].role == "sniper"
    assert from_file.params.frame_slots[0].params["standoff"] == pytest.approx(2.4)


def test_ga_scratch_decks_mutations_and_crossover_stay_legal():
    """Every scratch-built, mutated, and crossed-over deck passes validate_deck & opening hand."""
    import random
    from playtest.ai import ga
    from playtest.engine import load_frames, validate_deck, validate_opening_hand

    rng = random.Random(123)
    catalogue = load_cards()
    frames = load_frames()
    pools = ga.build_frame_pools(frames, catalogue)
    assert len(pools) == len(frames)

    for fname, pool in pools.items():
        cards_a, hand_a = ga.build_random_deck(pool, catalogue, rng)
        cards_b, hand_b = ga.build_random_deck(pool, catalogue, rng)
        for cards, hand in ((cards_a, hand_a), (cards_b, hand_b)):
            rep = validate_deck([catalogue[k] for k in cards], pool.spec)
            assert rep.legal, f"{fname} scratch deck illegal: {rep.errors}"
            assert not validate_opening_hand(cards, hand)

        m_cards, m_hand = ga.mutate_deck(cards_a, hand_a, pool, catalogue, rng)
        rep_m = validate_deck([catalogue[k] for k in m_cards], pool.spec)
        assert rep_m.legal, f"{fname} mutated deck illegal: {rep_m.errors}"
        assert not validate_opening_hand(m_cards, m_hand)

        c_cards, c_hand = ga.crossover_decks(
            cards_a, hand_a, cards_b, hand_b, pool, catalogue, rng
        )
        rep_c = validate_deck([catalogue[k] for k in c_cards], pool.spec)
        assert rep_c.legal, f"{fname} crossover deck illegal: {rep_c.errors}"
        assert not validate_opening_hand(c_cards, c_hand)


def test_ga_permutation_schedule_covers_all_ordered_pairings_every_5_gens():
    """Over every 5 generations, 100% of P*(P-1) ordered pairings are covered exactly once."""
    from playtest.ai.ga import PermutationSchedule

    sched = PermutationSchedule(pop_size=12, cycle_gens=5, seed=7)
    assert sched.total_permutations == 132
    expected = {(i, j) for i in range(12) for j in range(12) if i != j}
    for cycle in range(3):
        seen: list[tuple[int, int]] = []
        for sub in range(5):
            round_pairs = sched.pairings_for(cycle * 5 + sub)
            assert 26 <= len(round_pairs) <= 27
            seen.extend(round_pairs)
        assert len(seen) == 132
        assert set(seen) == expected


def test_ga_default_generation_schedule_double_round_robin_and_4_per_anchor():
    """Default GA generation plays everyone vs everyone twice + 4 games per anchor."""
    import random
    from collections import Counter
    from playtest.ai import ga
    from playtest.engine import load_frames

    rng = random.Random(19)
    catalogue = load_cards()
    frames = load_frames()
    pools = ga.build_frame_pools(frames, catalogue)
    pop = ga.seed_population(12, 4, pools, catalogue, rng)
    anchors = [list(sq[:4]) for sq in ga.HUMAN_ANCHOR_SQUADS]

    # Verify CLI defaults match double round-robin + 4 games per anchor.
    args = ga.build_parser().parse_args([])
    assert args.cycle_gens == 1
    assert args.anchor_games_per_anchor == 4
    assert args.anchor_games is None

    sched = ga.PermutationSchedule(len(pop), cycle_gens=args.cycle_gens, seed=42)
    pairings = sched.pairings_for(0)
    tasks = ga.plan_generation_tasks(
        pop,
        pairings,
        anchors,
        gen=0,
        global_gen=1,
        cycle_gens=args.cycle_gens,
        anchor_games_per_anchor=args.anchor_games_per_anchor,
        anchor_games_per_squad=args.anchor_games,
        seed=42,
        search_width=20,
    )

    self_tasks = [t for t in tasks if t["kind"] == "self"]
    anchor_tasks = [t for t in tasks if t["kind"] == "anchor"]

    # 12*11 = 132 self-play games (everyone plays everyone twice, both seats)
    # + 12*3*4 = 144 anchor games (4 per anchor per squad) = 276 games/gen.
    assert len(self_tasks) == 132
    assert len(anchor_tasks) == 144
    assert len(tasks) == 276
    assert len({t["seed"] for t in tasks}) == 276

    # Every unordered pair {i, j} appears twice (both seat orders) on the same map.
    ordered_self = {(t["slot_a"], t["slot_b"]): t["terrain"] for t in self_tasks}
    assert len(ordered_self) == 132
    for i in range(12):
        for j in range(i + 1, 12):
            assert (i, j) in ordered_self and (j, i) in ordered_self
            assert ordered_self[(i, j)] == ordered_self[(j, i)]

    # Every (squad, anchor) plays 4 games: all 4 battlefields, 2 as seat 0 and 2 as seat 1.
    by_sq_anchor: dict[tuple[int, int], list[tuple[int, str]]] = {}
    for t in anchor_tasks:
        cand_seat = 0 if t["slot_a"] >= 0 else 1
        sq_idx = t["slot_a"] if cand_seat == 0 else t["slot_b"]
        by_sq_anchor.setdefault((sq_idx, t["anchor_idx"]), []).append((cand_seat, t["terrain"]))
    assert len(by_sq_anchor) == 12 * 3
    for (sq_idx, a_idx), games in by_sq_anchor.items():
        assert len(games) == 4, (sq_idx, a_idx, games)
        assert Counter(seat for seat, _ in games) == {0: 2, 1: 2}
        assert {terrain for _, terrain in games} == set(ga.OBJECTIVE_MIXES)


def test_ga_smoke_run_evolves_4v4_population():
    """End-to-end 2-generation 4v4 GA smoke run with fixed human-anchor games finishes cleanly."""
    from playtest.ai.ga import run_ga

    report = run_ga(
        generations=2,
        pop_size=4,
        frames_per_side=4,
        cycle_gens=2,
        elites=2,
        replace_per_gen=1,
        anchor_games_per_squad=1,
        search_width=12,
        workers=2,
        seed=7,
        save_outputs=False,
        validate_games=0,
        quiet=True,
    )
    # 12 self-play ordered pairings + 4*2 anchor games = 20 total games.
    assert report["totalGames"] == 20
    assert len(report["history"]) == 2
    assert len(report["champion"]["units"]) == 4
    assert report["champion"]["anchorStats"]["games"] > 0


def test_ga_3v3_anchors_cover_all_12_shipped_decks_and_4v4_resume_trims_cleanly(tmp_path):
    """3v3 mode uses four 3-frame anchors covering all 12 decks and trims 4v4 resumes cleanly."""
    import random
    from playtest.ai import ga
    from playtest.engine import load_frames

    anchors3 = ga.human_anchors_for(3)
    assert len(anchors3) == 4
    assert all(len(sq) == 3 for sq in anchors3)
    assert len({d for sq in anchors3 for d in sq}) == 12

    catalogue = load_cards()
    frames = load_frames()
    pools = ga.build_frame_pools(frames, catalogue)
    pop4 = ga.seed_population(4, 4, pools, catalogue, random.Random(31))
    # Force a duplicate frame into slot 0 to verify duplicate-dropping preference.
    pop4[0].units[2] = pop4[0].units[0].clone()
    fake_report = {
        "champion": pop4[0].to_dict(),
        "population": [s.to_dict() for s in pop4],
        "frameChampions": {
            u.frame: {"score": 1.0, **u.to_dict()}
            for s in pop4
            for u in s.units
        },
        "history": [{"gen": 10}],
    }
    rpath = tmp_path / "prev_4v4.json"
    rpath.write_text(json.dumps(fake_report), encoding="utf-8")

    pop3, _, offset, _ = ga._resume_population(rpath, 6, 3, pools, catalogue, random.Random(32))
    assert offset == 10
    assert len(pop3) == 6
    assert all(len(s.units) == 3 for s in pop3)
    # Champion's duplicate frame should have been dropped first, leaving 3 distinct frames.
    assert len({u.frame for u in pop3[0].units}) == 3


def test_ruleset_overrides_patch_engine_frames_cards_and_run_legally():
    """RulesetSpec patches frames, cards, bans, and engine rules without touching CSVs."""
    from playtest.engine import (
        GameConfig,
        apply_command,
        is_over,
        load_cards,
        load_frames,
        load_ruleset,
        load_ruleset_data,
        new_game,
        scores,
        view_for,
    )

    # Built-in template loads cleanly by short name.
    tpl = load_ruleset("balance_chassis_and_stun")
    assert tpl.name == "balance_chassis_and_stun"
    assert tpl.engine.status_magnitude == 1

    base_cards = load_cards()
    base_frames = load_frames()
    variant = load_ruleset({
        "name": "test_variant",
        "engine": {
            "turns_per_game": 2,
            "base_draw": 6,
            "actions_per_turn": 2,
            "status_magnitude": 1,
            "kill_vp": 2,
            "objective_vp_scale": 1.0,
        },
        "frame_overrides": {
            "Hector MkI": {"movement_delta": 1, "armour_delta": 1},
            "Adam": {"deck_size": 18},
        },
        "card_overrides": {
            "group:Booster": {"movement_delta": 1},
            "Basic_Kick": {"initiative_delta": 2},
        },
        "banned_groups": ["Chain"],
    })
    v_cards, v_frames, _ = load_ruleset_data(variant)
    assert v_frames["Hector MkI"].movement == base_frames["Hector MkI"].movement + 1
    assert v_frames["Hector MkI"].armour["High"] == base_frames["Hector MkI"].armour["High"] + 1
    assert v_frames["Adam"].deck_size == 18
    assert v_cards["Basic_Kick"].initiative[0] == base_cards["Basic_Kick"].initiative[0] + 2
    assert all(c.group != "Chain" for c in v_cards.values())
    some_booster = next(k for k, c in base_cards.items() if c.group == "Booster")
    assert v_cards[some_booster].movement == base_cards[some_booster].movement + 1

    # A deck containing a banned group is rejected cleanly by new_game.
    with pytest.raises(ValueError, match="unknown cards"):
        new_game(GameConfig(
            player_decks=["deck_aegis_percival", "deck_aegis_hector"],
            ai_decks=["deck_church_elemiah", "deck_church_hannael"],
            seed=91,
            frames_per_side=2,
            terrain_decks={0: "control", 1: "control"},
            ruleset=variant,
        ))

    # Play a full 2-turn game with legal non-banned decks under the variant ruleset.
    cfg = GameConfig(
        player_decks=["deck_aegis_percival", "deck_aegis_hector"],
        ai_decks=["deck_ouwa_kamikiri", "deck_church_hannael"],
        seed=91,
        frames_per_side=2,
        terrain_decks={0: "control", 1: "control"},
        ruleset=variant,
    )
    state = new_game(cfg)
    assert state.rules.turns_per_game == 2
    assert state.rules.kill_vp == 2
    hector = next(f for f in state.frames.values() if f.spec.name == "Hector MkI")
    assert hector.spec.movement == base_frames["Hector MkI"].movement + 1
    assert hector.status_magnitude == 1
    assert hector.base_draw == 6

    cat_j = catalogue_json(state.catalogue)
    agents = {
        0: Agent(0, cat_j, seed=101),
        1: Agent(1, cat_j, seed=102),
    }
    steps = 0
    while not is_over(state) and steps < 500:
        assert state.pending is not None
        cmd = agents[state.pending.seat].act(view_for(state, state.pending.seat))
        assert cmd is not None
        state = apply_command(state, cmd)
        steps += 1
    assert is_over(state)
    # 2-turn game ends once turn rolls past 2 (state.turn == 3) or wipeout.
    assert state.turn <= 3
    pts = scores(state)
    assert set(pts) == {0, 1}


def test_ab_test_smoke_run_evolves_both_rulesets_and_runs_2x2_matrix(tmp_path):
    """End-to-end A/B smoke test: paired GA runs from same seed + 2x2 cross-ruleset eval."""
    from playtest.ai import ab_test

    variant = {
        "name": "smoke_kill2_adam18",
        "description": "Smoke ruleset with kill_vp=2, status_magnitude=1, and Adam deck_size=18.",
        "engine": {
            "turns_per_game": 2,
            "status_magnitude": 1,
            "kill_vp": 2,
            "allow_duplicate_frames": False,
        },
        "frame_overrides": {
            "Adam": {"deck_size": 18},
        },
    }
    baseline = {
        "name": "smoke_current_2t",
        "engine": {"turns_per_game": 2},
    }
    out_dir = tmp_path / "ab_smoke"
    report = ab_test.run_ab_test(
        variant,
        baseline_ruleset=baseline,
        generations=1,
        pop_size=2,
        frames_per_side=3,
        cycle_gens=1,
        elites=1,
        replace_per_gen=1,
        anchor_games_per_squad=1,
        search_width=10,
        eval_search_width=10,
        final_gen_games_per_pair=1,
        champion_h2h_games=2,
        top3_reps=1,
        anchor_eval_games=2,
        validate_games=0,
        workers=2,
        seed=77,
        out_dir=out_dir,
        quiet=True,
    )

    assert (out_dir / "ga_current.json").is_file()
    assert (out_dir / "ga_variant.json").is_file()
    assert (out_dir / "ab_report.json").is_file()
    assert (out_dir / "ab_report.md").is_file()

    mat = report["crossRulesetMatrix"]
    for rs_key in ("current", "variant"):
        # 2x2 final gen = 4 games, champion H2H = 2 games, top3 (2x2) = 4 games, anchors = 2 games each.
        assert mat[rs_key]["finalGen_variantVsCurrent"]["overall"]["games"] == 4
        assert mat[rs_key]["champion_variantVsCurrent"]["overall"]["games"] == 2
        assert mat[rs_key]["top3_variantVsCurrent"]["overall"]["games"] == 4
        assert mat[rs_key]["anchors"]["currentChampVsHuman"]["games"] == 2
        assert mat[rs_key]["anchors"]["variantChampVsHuman"]["games"] == 2
        assert report["gameHealth"][rs_key]["games"] == 14

    md = (out_dir / "ab_report.md").read_text(encoding="utf-8")
    assert "2×2 Cross-Ruleset Matrix" in md
    assert "smoke_kill2_adam18" in md

    # compare_existing re-runs cleanly from saved artifacts.
    recomputed = ab_test.compare_existing(
        out_dir,
        eval_search_width=10,
        final_gen_games_per_pair=1,
        champion_h2h_games=2,
        top3_reps=1,
        anchor_eval_games=2,
        workers=2,
        seed=77,
        quiet=True,
    )
    assert recomputed["crossRulesetMatrix"]["variant"]["champion_variantVsCurrent"]["overall"]["games"] == 2


def test_ai_models_booster_text_multi_init_and_multi_drone_summons(cat):
    """Jump, Quick Step, Accelerate, and multi-drone Attack Dogs are parsed and valued."""
    from playtest.ai.view import FrameView
    from playtest.engine.types import Pos

    slow = FrameView(
        id="Blue Hector MkI", seat=0, name="Hector MkI", faction="Aegis",
        pos=Pos(5, 14), elev=0, alive=True,
        armour={"High": 5, "Mid": 4, "Low": 4},
        damage={"High": 0, "Mid": 0, "Low": 0},
        last_hit={"High": False, "Mid": False, "Low": False},
        movement=3, shields=0, statuses={}, committed=[], on_field=[], aside=[],
        deck_count=14, discard_count=0,
    )
    fast = FrameView(
        id="Blue Fenrir", seat=0, name="Fenrir", faction="Collective",
        pos=Pos(5, 14), elev=0, alive=True,
        armour={"High": 3, "Mid": 3, "Low": 3},
        damage={"High": 0, "Mid": 0, "Low": 0},
        last_hit={"High": False, "Mid": False, "Low": False},
        movement=6, shields=0, statuses={}, committed=[], on_field=[], aside=[],
        deck_count=7, discard_count=0,
    )

    jump = cat.cards["Booster_Jump"]
    quick = cat.cards["Booster_Quick Step"]
    accel = cat.cards["Booster_Accelerate"]
    dogs = cat.cards["Attack Dog_Rex and Rover"]

    assert S.card_climb_free(jump) is True
    assert S.card_climb_free(accel) is False
    assert S.effective_movement_budget(slow, quick) == 2 * S.movement_budget(slow, quick)
    assert S.boosted_turns_from_text(accel) == 2
    assert S.summon_count_from_text(dogs) == 2

    prof = S.profile(cat.playable_for("Church of the Net"), peak_q=0.9)
    params = AIParams().replace(defense=0.0, survival=0.0, caution=0.0, concentration=0.0)
    # Accelerate is worth more on a Mov-3 frame than on a Mov-6 frame, and 0 on Turn 5.
    slow_t1 = S.score_hand([accel], prof, params, slow.health, turn=1, frame_movement=slow.movement)
    fast_t1 = S.score_hand([accel], prof, params, fast.health, turn=1, frame_movement=fast.movement)
    slow_t5 = S.score_hand([accel], prof, params, slow.health, turn=5, frame_movement=slow.movement)
    assert slow_t1 > fast_t1 > 0.0
    assert slow_t5 == pytest.approx(0.0)


def test_ai_models_frame_utility_cards_contextually(cat, catalogue):
    """Bio-regen, Shield, and Call of Nature score high only when their condition is live."""
    view = _flat_view(catalogue, "Basic_Punch")
    view["frames"][0].update(
        name="Adam", faction="Collective", pos={"x": 5, "y": 8},
        armour={"High": 3, "Mid": 3, "Low": 3},
        damage={"High": 0, "Mid": 0, "Low": 0},
        lastHit={"High": False, "Mid": False, "Low": False},
        shields=0,
    )
    view["frames"][1].update(pos={"x": 5, "y": 5})  # distance 3 (within 6)
    view["board"]["objectives"] = [{
        "name": "Triangle", "owner": 1, "defend": 2, "attack": 2,
        "tiles": [[5, 5]], "settled": False, "latched": None,
        "tokens": [], "text": "",
    }]
    snap_healthy = Snapshot(json.loads(json.dumps(view)))
    params = AIParams()

    bio = cat.cards["Frame_Bio-regen"]
    shield = cat.cards["Frame_Shield"]
    call = cat.cards["Frame_Call of Nature"]

    # Healthy frame gets 0 from Bio-regen; damaged/stripped frame values it strongly.
    assert S.card_utility_value(bio, snap_healthy.frames["a0"], snap_healthy, params) == 0.0
    hurt_view = json.loads(json.dumps(view))
    hurt_view["frames"][0]["damage"] = {"High": 3, "Mid": 1, "Low": 0}
    hurt_view["frames"][0]["lastHit"] = {"High": True, "Mid": False, "Low": False}
    snap_hurt = Snapshot(hurt_view)
    assert S.card_utility_value(bio, snap_hurt.frames["a0"], snap_hurt, params) > 2.5

    # Shield scores positive below cap and 0 at cap.
    assert S.card_utility_value(shield, snap_healthy.frames["a0"], snap_healthy, params) > 1.0
    capped_view = json.loads(json.dumps(view))
    capped_view["frames"][0]["shields"] = 1
    snap_capped = Snapshot(capped_view)
    assert S.card_utility_value(shield, snap_capped.frames["a0"], snap_capped, params) == 0.0

    # Call of Nature values pulling an enemy off an unsettled objective much higher than open ground.
    on_obj = S.card_utility_value(call, snap_healthy.frames["a0"], snap_healthy, params)
    off_view = json.loads(json.dumps(view))
    off_view["frames"][1]["pos"] = {"x": 5, "y": 3}  # within 6, off objective
    snap_off = Snapshot(off_view)
    off_obj = S.card_utility_value(call, snap_off.frames["a0"], snap_off, params)
    assert on_obj > off_obj > 0.0


def test_ai_commits_full_speed_ahead_for_turn_1_objective_instead_of_vetoing(catalogue):
    """At low pressure (Turn 1 across the board), 0-block Boosters are not vetoed by survival_deficit."""
    view = _flat_view(catalogue, "Basic_Punch")
    view["turn"] = 1
    view["frames"][0].update(
        name="Hector MkI", faction="Aegis", movement=3, pos={"x": 5, "y": 9},
        armour={"High": 5, "Mid": 4, "Low": 4},
        damage={"High": 0, "Mid": 0, "Low": 0},
        lastHit={"High": False, "Mid": False, "Low": False},
    )
    view["frames"][1].update(
        name="Elemiah", faction="Church of the Net", movement=4, pos={"x": 5, "y": 0},
    )
    # Objective 8 tiles away on the 10x10 board (y=9 -> y=1): two Mov-3 cards
    # (6 tiles) cannot reach it, whereas Full speed ahead (+4 -> 7) + Halberd (2) = 9 tiles lands on it.
    view["board"]["objectives"] = [{
        "name": "Triangle", "owner": 1, "defend": 2, "attack": 3,
        "tiles": [[5, 1]], "settled": False, "latched": None,
        "tokens": [], "text": "",
    }]
    hand_keys = [
        "Booster_Full speed ahead",
        "Halberd_Thrust",
        "Halberd_Sweep",
        "Axe_Chop",
        "Axe_Split",
        "Basic_Block",
        "Basic_Punch",
    ]
    hand_opts = [{"uid": f"c{i}", "key": k} for i, k in enumerate(hand_keys)]
    view["frames"][0]["hand"] = hand_opts
    view["pending"] = {
        "kind": "commit_actions", "seat": 0, "frameId": "a0",
        "prompt": "Commit 2", "options": hand_opts, "pickMin": 2, "pickMax": 2,
    }

    agent = Agent(0, catalogue, params=AIParams().replace(temperature=0.0), seed=7)
    cmd = agent.act(view)
    assert cmd is not None and cmd.kind == "commit_actions"
    chosen_keys = {hand_keys[int(uid[1:])] for uid in cmd.payload["uids"]}
    assert "Booster_Full speed ahead" in chosen_keys, (
        f"Expected Full speed ahead to reach the 8-tile objective on Turn 1, got {chosen_keys}"
    )


def test_escape_tile_safety_and_stripped_exposure(cat, catalogue):
    """Escape safety scores full/melee exit, honors Dodge text, and stripped exposure climbs."""
    from playtest.engine.types import Pos

    dodge = cat.cards["Basic_Dodge"]
    fsa = cat.cards["Booster_Full speed ahead"]
    assert S.ranged_defense_from_text(dodge) == 8
    assert S.ranged_defense_from_text(fsa) == 0

    view = _flat_view(catalogue, "Basic_Punch")
    view["frames"][0].update(
        name="Percival", faction="Aegis", movement=4, pos={"x": 5, "y": 5},
        armour={"High": 4, "Mid": 4, "Low": 4},
        damage={"High": 0, "Mid": 0, "Low": 0},
        lastHit={"High": False, "Mid": False, "Low": False},
    )
    view["frames"][1].update(
        name="Kamikiri", faction="Ouwa", movement=3, pos={"x": 5, "y": 4},
    )
    view["board"]["objectives"] = [{
        "name": "The Egg", "owner": 1, "defend": 2, "attack": 2,
        "tiles": [[1, 9]], "settled": False, "latched": None,
        "tokens": [], "text": "",
    }, {
        "name": "Holo Spires", "owner": 1, "defend": 2, "attack": 2,
        "tiles": [[5, 5]], "settled": False, "latched": None,
        "tokens": [], "text": "",
    }]
    snap = Snapshot(json.loads(json.dumps(view)))
    me = snap.frames["a0"]
    prof = S.profile(cat.playable_for("Ouwa"), peak_q=0.9)
    params = AIParams()

    # Adjacent to enemy (dist 1, enemy chase reach = 5): unsafe (0.0).
    assert S.escape_tile_safety(snap, me, Pos(5, 5), prof) == 0.0
    # Outside melee chase reach (dist > 5): melee-clear (0.65) while in ranged LoS,
    # and completely safe (1.0) once ranged_reduction=8 (Dodge) or past ranged reach (dist 10).
    s_mid = S.escape_tile_safety(snap, me, Pos(5, 9), prof)  # dist 5 (within chase reach) -> 0.3 (new_min = cur+4 >= cur+3)
    s_far = S.escape_tile_safety(snap, me, Pos(0, 9), prof)  # dist 5 (Chebyshev) vs (5,4)
    # Move enemy to (5, 1) so (5, 9) is Chebyshev dist 8 (> chase 5, <= ranged 9)
    view_far = json.loads(json.dumps(view))
    view_far["frames"][1]["pos"] = {"x": 5, "y": 1}
    snap_far = Snapshot(view_far)
    me_far = snap_far.frames["a0"]
    assert S.escape_tile_safety(snap_far, me_far, Pos(5, 9), prof) >= 0.65
    assert S.escape_tile_safety(snap_far, me_far, Pos(5, 9), prof, ranged_reduction=8) == pytest.approx(1.0)

    assert S.is_uncontested_objective_tile(snap, Pos(1, 9)) is True
    assert S.is_uncontested_objective_tile(snap, Pos(5, 5)) is False
    assert S.is_escape_mobility_card(me, fsa) is True
    assert S.is_escape_mobility_card(me, dodge) is True
    assert S.is_escape_mobility_card(me, cat.cards["Booster_Jump"]) is True
    assert S.is_escape_mobility_card(me, cat.cards["Sword_Parry"]) is False
    assert S.is_escape_mobility_card(me, cat.cards["Basic_Block"]) is False

    # Stripped frame executing an escape move strongly increases exposure penalty.
    exp_healthy = S.exposure(snap, me, Pos(5, 5), prof, params)
    stripped_view = json.loads(json.dumps(view))
    stripped_view["frames"][0]["damage"] = {"High": 4, "Mid": 0, "Low": 0}
    stripped_view["frames"][0]["lastHit"] = {"High": True, "Mid": False, "Low": False}
    snap_stripped = Snapshot(stripped_view)
    exp_normal = S.exposure(snap_stripped, snap_stripped.frames["a0"], Pos(5, 5), prof, params)
    exp_escaping = S.exposure(
        snap_stripped, snap_stripped.frames["a0"], Pos(5, 5), prof, params, escaping=True
    )
    assert exp_escaping > exp_normal * 1.8 > exp_healthy


def test_ai_escapes_jeopardy_with_high_init_booster_onto_uncontested_objective(catalogue):
    """A stripped frame in melee jeopardy commits a high-init Booster and flees to safety."""
    view = _flat_view(catalogue, "Basic_Punch")
    view["turn"] = 3
    # Stripped in High and Low (lastHit=True), adjacent to an enemy melee bruiser.
    view["frames"][0].update(
        name="Percival", faction="Aegis", movement=4, pos={"x": 5, "y": 4},
        armour={"High": 4, "Mid": 4, "Low": 4},
        damage={"High": 4, "Mid": 2, "Low": 4},
        lastHit={"High": True, "Mid": False, "Low": True},
    )
    view["frames"][1].update(
        name="Hector MkI", faction="Aegis", movement=3, pos={"x": 5, "y": 3},
        armour={"High": 5, "Mid": 4, "Low": 4},
        damage={"High": 0, "Mid": 0, "Low": 0},
        lastHit={"High": False, "Mid": False, "Low": False},
    )
    # An uncontested objective is 6 tiles away at (1, 8): Full speed ahead (+4 -> 8)
    # reaches (1, 8) at Initiative 9, completely escaping enemy melee reach onto it.
    view["board"]["objectives"] = [{
        "name": "The Egg", "owner": 1, "defend": 2, "attack": 3,
        "tiles": [[1, 8]], "settled": False, "latched": None,
        "tokens": [], "text": "",
    }]
    hand_keys = [
        "Booster_Full speed ahead",
        "Basic_Punch",
        "Basic_Kick",
        "Basic_Block",
        "Axe_Chop",
        "Axe_Split",
        "Halberd_Thrust",
    ]
    hand_opts = [{"uid": f"c{i}", "key": k} for i, k in enumerate(hand_keys)]
    view["frames"][0]["hand"] = hand_opts
    view["pending"] = {
        "kind": "commit_actions", "seat": 0, "frameId": "a0",
        "prompt": "Commit 2", "options": hand_opts, "pickMin": 2, "pickMax": 2,
    }

    agent = Agent(
        0, catalogue,
        params=AIParams().replace(temperature=0.0, move_temperature=0.0),
        seed=7,
    )
    cmd = agent.act(view)
    assert cmd is not None and cmd.kind == "commit_actions"
    chosen_keys = {hand_keys[int(uid[1:])] for uid in cmd.payload["uids"]}
    assert "Booster_Full speed ahead" in chosen_keys, (
        f"Expected stripped frame in melee jeopardy to commit Full speed ahead to escape, got {chosen_keys}"
    )

    # Now verify the move choice itself flees out of enemy reach onto the safe
    # objective even when > move_candidates tiles are reachable (exercising _prerank).
    move_view = json.loads(json.dumps(view))
    move_view["frames"][0]["committed"] = [
        {"uid": "c0", "key": "Booster_Full speed ahead", "resolved": False, "faceDown": False},
        {"uid": "c3", "key": "Basic_Block", "resolved": False, "faceDown": False},
    ]
    all_reach = [
        {"x": x, "y": y}
        for x in range(10)
        for y in range(10)
        if abs(x - 5) + abs(y - 4) <= 8 and (x, y) != (5, 3)
    ]
    move_view["pending"] = {
        "kind": "move", "seat": 0, "frameId": "a0",
        "prompt": "Move up to 8", "budget": 8,
        "cardUid": "c0", "cardKey": "Booster_Full speed ahead",
        "climbFree": False,
        "options": all_reach,
    }
    move_cmd = agent.act(move_view)
    assert move_cmd is not None and move_cmd.kind == "move"
    assert (move_cmd.payload["x"], move_cmd.payload["y"]) == (1, 8), (
        f"Expected stripped frame to flee onto safe uncontested objective (1, 8), got {move_cmd.payload}"
    )

    # Also verify the unblocked-stripped case: stripped in High with NO High
    # block in hand still picks Full speed ahead over standing unblocked to die.
    no_blk_view = json.loads(json.dumps(view))
    no_blk_view["frames"][0]["damage"] = {"High": 4, "Mid": 0, "Low": 0}
    no_blk_view["frames"][0]["lastHit"] = {"High": True, "Mid": False, "Low": False}
    no_blk_keys = [
        "Booster_Full speed ahead",
        "Basic_Kick",
        "Halberd_Thrust",
        "Halberd_Sweep",
        "Spear_Thrust",
    ]
    no_blk_opts = [{"uid": f"n{i}", "key": k} for i, k in enumerate(no_blk_keys)]
    no_blk_view["frames"][0]["hand"] = no_blk_opts
    no_blk_view["pending"] = {
        "kind": "commit_actions", "seat": 0, "frameId": "a0",
        "prompt": "Commit 2", "options": no_blk_opts, "pickMin": 2, "pickMax": 2,
    }
    no_blk_cmd = agent.act(no_blk_view)
    assert no_blk_cmd is not None and no_blk_cmd.kind == "commit_actions"
    no_blk_chosen = {no_blk_keys[int(uid[1:])] for uid in no_blk_cmd.payload["uids"]}
    assert "Booster_Full speed ahead" in no_blk_chosen, (
        f"Expected unblocked stripped frame to commit Full speed ahead to escape, got {no_blk_chosen}"
    )


# --------------------------------------------------------------------------
# Feint vs tokens, super-block pivoting/breaking, and elevation tactics
# --------------------------------------------------------------------------


def test_feint_scores_zero_against_destroyable_tokens(cat, catalogue):
    """Feint attacks deal zero damage, so shooting objective/drone tokens does nothing."""
    from playtest.ai.view import Pos, TokenView

    feints = [c for c in cat.cards.values() if c.feint and c.is_attack]
    assert feints, "expected at least one Feint attack in the catalogue"
    params = AIParams()

    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["board"]["objectives"] = [
        {
            "name": "Riverside", "owner": 0, "defend": 2, "attack": 1,
            "tiles": [], "status": "", "scorer": None, "settled": False,
            "cardTiles": [], "carrier": None, "tally": {},
        },
        {
            "name": "The Tower", "owner": 1, "defend": 2, "attack": 1,
            "tiles": [[5, 6]], "status": "", "scorer": None, "settled": False,
            "cardTiles": [[5, 6]], "carrier": None, "tally": {},
        },
    ]
    view["tokens"] = [
        {
            "id": "t_gang", "kind": "gang", "pos": {"x": 5, "y": 4},
            "hp": 1, "maxHp": 1, "alive": True, "carrier": None,
            "owner": 1, "moves": True,
        },
        {
            "id": "t_tower", "kind": "tower", "pos": {"x": 5, "y": 6},
            "hp": 4, "maxHp": 4, "alive": True, "carrier": None,
            "owner": 1, "moves": False, "damageReduction": 1,
        },
        {
            "id": "t_drone", "kind": "drone", "pos": {"x": 4, "y": 5},
            "hp": 1, "maxHp": 1, "alive": True, "carrier": None,
            "owner": 1, "moves": True,
        },
    ]
    snap = Snapshot(view)
    attacker = snap.frames["a0"]
    for feint in feints:
        from_pos = Pos(5, 2) if feint.is_ranged else Pos(5, 5)
        for tok in snap.tokens:
            assert S.token_value(snap, attacker, feint, from_pos, tok, params) == 0.0, (
                f"{feint.key} must score 0.0 against {tok.kind}"
            )

    # Non-feint 1-damage attack against the Tower (damage_reduction=1) also deals 0.
    poke = _mk("ZZTest_Poke", {"High": 1}, {})
    tower = next(t for t in snap.tokens if t.kind == "tower")
    heavy = _mk("ZZTest_Heavy", {"High": 3}, {})
    assert S.token_value(snap, attacker, poke, Pos(5, 5), tower, params) == 0.0
    assert S.token_value(snap, attacker, heavy, Pos(5, 5), tower, params) > 0.0


def test_agent_with_feint_prefers_frame_over_token(cat, catalogue):
    """When resolving a Feint with both an enemy frame and a gang in reach, never feint the gang."""
    feint = next(c for c in cat.cards.values() if c.feint and c.is_melee)
    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["frames"][0]["committed"] = [
        {"uid": "f0", "key": feint.key, "resolved": False, "faceDown": False},
    ]
    view["frames"][1]["committed"] = [
        {"uid": "e0", "key": None, "resolved": False, "faceDown": True},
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
            "hp": 1, "maxHp": 1, "alive": True, "carrier": None,
            "owner": 1, "moves": True,
        }
    ]
    zones = {z: d for z, d in feint.attacks.items() if d > 0}
    view["pending"] = {
        "kind": "attack_target", "seat": 0, "frameId": "a0",
        "prompt": f"Choose target for {feint.key}",
        "options": [
            {"kind": "token", "id": "t_gang", "zones": zones},
            {"kind": "frame", "id": "b0", "zones": zones},
        ],
    }
    agent = Agent(0, catalogue, params=AIParams().replace(temperature=0.0), seed=1)
    cmd = agent.act(view)
    assert cmd is not None and cmd.kind == "attack_target"
    assert cmd.payload["kind"] == "frame" and cmd.payload["id"] == "b0"


def test_super_block_stops_attack_for_free_and_weak_zone_breaks_it(cat, catalogue):
    """Known super block -> 0.0 value; hitting its non-super zone breaks it; Guard Break punches past."""
    full_guard = _mk("ZZTest_FullGuard", {}, {"High": 2, "Mid": 1, "Low": 1})
    bash = _mk("ZZTest_Bash", {}, {"Mid": 2})
    S.set_catalogue({full_guard.key: full_guard, bash.key: bash})

    high_atk = _mk("ZZTest_HighHit", {"High": 3}, {})
    mid_atk = _mk("ZZTest_MidHit", {"Mid": 2}, {})
    gb_atk = _mk("ZZTest_GB", {"Mid": 2, "Low": 2}, {}, keywords=frozenset({"guardbreak"}))
    prof = S.profile(list(cat.cards.values())[:60])
    params = AIParams()

    # Target stripped on High, but holding face-up Full Guard (High=2 super block).
    view = _flat_view(catalogue, next(iter(cat.cards)))
    view["frames"][1]["damage"] = {"High": 4, "Mid": 0, "Low": 0}
    view["frames"][1]["lastHit"] = {"High": True, "Mid": False, "Low": False}
    view["frames"][1]["onField"] = [
        {"uid": "fg1", "key": full_guard.key, "resolved": True, "faceDown": False}
    ]
    view["frames"][1]["committed"] = []
    target_fg = Snapshot(view).frames["b0"]

    # Attacking High hits the super block -> 0 damage, 0 cards discarded -> 0.0!
    assert S.zone_attack_value(high_atk, {"High": 3}, target_fg, prof, params) == 0.0
    # Attacking ONLY Mid hits Full Guard's non-super zone (1) -> discards Full Guard!
    assert S.zone_attack_value(mid_atk, {"Mid": 2}, target_fg, prof, params) >= S.SUPER_BREAK_VALUE

    # Target holding face-up Shield_Bash (Mid=2 super block), stripped on Low:
    view2 = _flat_view(catalogue, next(iter(cat.cards)))
    view2["frames"][1]["damage"] = {"High": 0, "Mid": 0, "Low": 4}
    view2["frames"][1]["lastHit"] = {"High": False, "Mid": False, "Low": True}
    view2["frames"][1]["onField"] = [
        {"uid": "sb1", "key": bash.key, "resolved": True, "faceDown": False}
    ]
    view2["frames"][1]["committed"] = []
    target_bash = Snapshot(view2).frames["b0"]

    # Non-GB hitting Mid+Low is stopped for free by Mid=2 super block -> 0.0.
    plain_ml = _mk("ZZTest_PlainML", {"Mid": 2, "Low": 2}, {})
    assert S.zone_attack_value(plain_ml, {"Mid": 2, "Low": 2}, target_bash, prof, params) == 0.0
    # Guard Break hitting Mid+Low gets full kill credit on unblocked Low!
    gb_val = S.zone_attack_value(gb_atk, {"Mid": 2, "Low": 2}, target_bash, prof, params)
    assert gb_val >= S.KILL_VALUE, f"Expected Guard Break to credit unblocked Low kill, got {gb_val}"


def test_agent_pivots_away_from_super_blocked_target(cat, catalogue):
    """When Target A has a face-up super block stopping our attack, pivot to Target B."""
    full_guard = _mk("ZZTest_FG", {}, {"High": 2, "Mid": 1, "Low": 1})
    view = _flat_view(catalogue, next(iter(cat.cards)))
    # Add a second enemy b1 adjacent to a0 at (5, 4) with no super block.
    b1 = json.loads(json.dumps(view["frames"][1]))
    b1["id"] = "b1"
    b1["pos"] = {"x": 5, "y": 4}
    b1["onField"] = []
    b1["committed"] = []
    view["frames"].append(b1)
    # b0 is stripped in High (would look juicy!) BUT has Shield_Full Guard face-up!
    view["frames"][1]["damage"] = {"High": 4, "Mid": 0, "Low": 0}
    view["frames"][1]["lastHit"] = {"High": True, "Mid": False, "Low": False}
    view["frames"][1]["onField"] = [
        {"uid": "fg1", "key": "Shield_Full Guard", "resolved": True, "faceDown": False}
    ]
    view["frames"][1]["committed"] = []
    # a0 is resolving Halberd_Crush (High=3, non-Guard-Break)
    view["frames"][0]["committed"] = [
        {"uid": "a_c0", "key": "Halberd_Crush", "resolved": False, "faceDown": False}
    ]
    view["pending"] = {
        "kind": "attack_target", "seat": 0, "frameId": "a0",
        "prompt": "Choose target for Halberd_Crush",
        "options": [
            {"kind": "frame", "id": "b0", "zones": {"High": 3}},
            {"kind": "frame", "id": "b1", "zones": {"High": 3}},
        ],
    }
    agent = Agent(0, catalogue, params=AIParams().replace(temperature=0.0), seed=1)
    cmd = agent.act(view)
    assert cmd is not None and cmd.kind == "attack_target"
    assert cmd.payload["id"] == "b1", (
        f"Expected AI to pivot from super-blocked b0 to open b1, got {cmd.payload}"
    )


def test_agent_uses_elevation_drop_to_shift_into_stripped_zone_and_dodge_super_block(catalogue):
    """Melee frame steps DOWN onto a lower tile to shift High->Mid onto a stripped zone or dodge/break a super block."""
    # Board: enemy b0 stands at (5, 5) on elev 1.
    # Adjacent (5, 4) is elev 1 (delta=0); adjacent (4, 5) is elev 0 (delta=-1).
    view = _flat_view(catalogue, next(iter(catalogue)))
    for t in view["board"]["tiles"]:
        t["elev"] = 1 if (t["x"], t["y"]) in ((5, 5), (5, 4)) else 0
    view["frames"][0]["pos"] = {"x": 4, "y": 4}
    view["frames"][0]["elev"] = 0
    view["frames"][1]["pos"] = {"x": 5, "y": 5}
    view["frames"][1]["elev"] = 1
    view["frames"][1]["onField"] = []
    view["frames"][1]["committed"] = []

    # Scenario 1: b0's Mid is stripped, High is full. a0 resolves Halberd_Crush (High=3).
    # Stepping to (4, 5) (elev 0 -> delta=-1) shifts High->Mid for an instant KILL!
    view["frames"][1]["damage"] = {"High": 0, "Mid": 4, "Low": 0}
    view["frames"][1]["lastHit"] = {"High": False, "Mid": True, "Low": False}
    view["frames"][0]["committed"] = [
        {"uid": "hc1", "key": "Halberd_Crush", "resolved": False, "faceDown": False}
    ]
    view["pending"] = {
        "kind": "move", "seat": 0, "frameId": "a0",
        "prompt": "Move a0",
        "options": [{"x": 5, "y": 4}, {"x": 4, "y": 5}, {"x": 4, "y": 4}],
    }
    agent = Agent(0, catalogue, params=AIParams().replace(move_temperature=0.0), seed=1)
    cmd = agent.act(view)
    assert cmd is not None and cmd.kind == "move"
    assert (cmd.payload["x"], cmd.payload["y"]) == (4, 5), (
        f"Expected step down to (4, 5) to shift High->Mid for kill, got {cmd.payload}"
    )

    # Scenario 2: b0 is undamaged, holding face-up Shield_Full Guard (High=2, Mid=1, Low=1).
    # From (5, 4) (elev 1, delta=0): High=3 hits super block (0 value).
    # From (4, 5) (elev 0, delta=-1): High=3 shifts to Mid=3 -> DISCARDS Full Guard!
    view2 = json.loads(json.dumps(view))
    view2["frames"][1]["damage"] = {"High": 0, "Mid": 0, "Low": 0}
    view2["frames"][1]["lastHit"] = {"High": False, "Mid": False, "Low": False}
    view2["frames"][1]["onField"] = [
        {"uid": "fg1", "key": "Shield_Full Guard", "resolved": True, "faceDown": False}
    ]
    cmd2 = agent.act(view2)
    assert cmd2 is not None and cmd2.kind == "move"
    assert (cmd2.payload["x"], cmd2.payload["y"]) == (4, 5), (
        f"Expected step down to (4, 5) to shift High->Mid and break Shield_Full Guard, got {cmd2.payload}"
    )


def test_post_attack_move_positions_for_next_card_elevation(catalogue):
    """After attacking first (`attack -> movement`), reposition for the NEXT card's elevation shift."""
    view = _flat_view(catalogue, next(iter(catalogue)))
    for t in view["board"]["tiles"]:
        t["elev"] = 1 if (t["x"], t["y"]) in ((5, 5), (5, 4)) else 0
    view["frames"][0]["pos"] = {"x": 5, "y": 4}
    view["frames"][0]["elev"] = 1
    view["frames"][1]["pos"] = {"x": 5, "y": 5}
    view["frames"][1]["elev"] = 1
    view["frames"][1]["damage"] = {"High": 0, "Mid": 4, "Low": 0}
    view["frames"][1]["lastHit"] = {"High": False, "Mid": True, "Low": False}
    view["frames"][1]["onField"] = []
    view["frames"][1]["committed"] = []
    # Card 1 (Chainsaw_Disembowel, Mid=4) ALREADY attacked from elev 1 and is now moving.
    # Card 2 (Chainsaw_Rip, High=4) is still unresolved -> needs elev 0 (4, 5) to shift High->Mid!
    view["frames"][0]["committed"] = [
        {"uid": "cd1", "key": "Chainsaw_Disembowel", "resolved": False, "faceDown": False},
        {"uid": "cr1", "key": "Chainsaw_Rip", "resolved": False, "faceDown": True},
    ]
    view["resolving"] = {
        "frameId": "a0", "uid": "cd1", "key": "Chainsaw_Disembowel",
        "steps": ["movement"], "step": "movement",
    }
    view["pending"] = {
        "kind": "move", "seat": 0, "frameId": "a0",
        "prompt": "Move after attack",
        "options": [{"x": 5, "y": 4}, {"x": 4, "y": 5}],
    }
    agent = Agent(0, catalogue, params=AIParams().replace(move_temperature=0.0), seed=1)
    cmd = agent.act(view)
    assert cmd is not None and cmd.kind == "move"
    assert (cmd.payload["x"], cmd.payload["y"]) == (4, 5), (
        f"Expected post-attack move to step down to (4, 5) to set up Chainsaw_Rip High->Mid kill, got {cmd.payload}"
    )


def test_sim_models_feint_elevation_drop_and_super_block_retention(cat, catalogue):
    """TacticalSimState matches real combat rules for Feint, elevation drop, and super blocks."""
    import random
    from playtest.ai.sim import TacticalSimState
    from playtest.engine.types import Command

    # 1. Feint deals 0 damage to tokens and 0 damage to frames (while discarding normal blocks).
    feint = next(c for c in cat.cards.values() if c.feint and c.is_melee)
    view = _flat_view(catalogue, next(iter(catalogue)))
    view["frames"][0]["committed"] = [
        {"uid": "f0", "key": feint.key, "resolved": False, "faceDown": False}
    ]
    view["frames"][1]["committed"] = [
        {"uid": "b_norm", "key": "Basic_Block", "resolved": True, "faceDown": False}
    ]
    view["tokens"] = [
        {
            "id": "t_gang", "kind": "gang", "pos": {"x": 5, "y": 4},
            "hp": 1, "maxHp": 1, "alive": True, "carrier": None, "owner": 1, "moves": True,
        }
    ]
    snap = Snapshot(view)
    sim = TacticalSimState.from_snapshot(snap, cat, random.Random(1), determinize=False)
    sim.pending = {"kind": "attack_target", "frameId": "a0", "card": feint.key}
    sim.apply_command(0, Command("attack_target", 0, {"kind": "token", "id": "t_gang"}))
    assert sim.tokens[0].alive and sim.tokens[0].hp == 1, "Feint must deal 0 damage to tokens in sim"

    sim2 = TacticalSimState.from_snapshot(snap, cat, random.Random(1), determinize=False)
    sim2.pending = {"kind": "attack_target", "frameId": "a0", "card": feint.key}
    sim2.apply_command(0, Command("attack_target", 0, {"kind": "frame", "id": "b0"}))
    assert sum(sim2.frames["b0"].damage.values()) == 0, "Feint must deal 0 damage to frames in sim"
    assert len(sim2.frames["b0"].committed) == 0, "Feint must force normal blocker discard in sim"

    # 2. Elevation shift drops out-of-range zones instead of clamping (High at delta=+1 whiffs!).
    view_e = _flat_view(catalogue, next(iter(catalogue)))
    for t in view_e["board"]["tiles"]:
        t["elev"] = 1 if (t["x"], t["y"]) == (5, 5) else 0
    view_e["frames"][0]["pos"] = {"x": 5, "y": 5}
    view_e["frames"][0]["elev"] = 1
    view_e["frames"][1]["pos"] = {"x": 5, "y": 4}
    view_e["frames"][1]["elev"] = 0
    view_e["frames"][0]["committed"] = [
        {"uid": "hc", "key": "Halberd_Crush", "resolved": False, "faceDown": False}
    ]
    view_e["frames"][1]["committed"] = []
    view_e["frames"][1]["onField"] = []
    sim_e = TacticalSimState.from_snapshot(Snapshot(view_e), cat, random.Random(1), determinize=False)
    sim_e._resolve_attack_on_frame(sim_e.frames["a0"], cat["Halberd_Crush"], sim_e.frames["b0"])
    assert sum(sim_e.frames["b0"].damage.values()) == 0, "High attack from higher ground must whiff in sim"

    # 3. Super block is kept on `choose_block` in sim.
    view_sb = _flat_view(catalogue, next(iter(catalogue)))
    view_sb["frames"][0]["committed"] = [
        {"uid": "fg1", "key": "Shield_Full Guard", "resolved": True, "faceDown": False}
    ]
    sim_sb = TacticalSimState.from_snapshot(Snapshot(view_sb), cat, random.Random(1), determinize=False)
    sim_sb.pending = {
        "kind": "choose_block", "frameId": "a0",
        "options": [{"uid": "fg1", "key": "Shield_Full Guard", "zones": ["High"]}],
    }
    sim_sb.apply_command(0, Command("choose_block", 0, {"uid": "fg1"}))
    assert len(sim_sb.frames["a0"].committed) == 1, "Super block must be kept in sim choose_block"

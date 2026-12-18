"""Alternating AI & Deck Genetic Algorithm Meta-Trainer for NetFrame.

Co-evolves all four AI models (``heuristic``, ``goal_oriented``,
``monte_carlo``, ``monte_carlo_goal``) and the 12 per-frame decks in
alternating rounds (e.g. 10 rounds × 50 generations: odd rounds evolve AI
models on fixed decks; even rounds evolve decks across all four AI models),
with per-round behavioral diagnostics for manual error analysis and fixing.

Usage::

    # Run one 50-gen AI round (e.g. Round 1)
    python -m playtest.ai.meta_trainer ai --round 1 --generations 50 --workers 14

    # Run one 50-gen Deck round (e.g. Round 2)
    python -m playtest.ai.meta_trainer deck --round 2 --generations 50 --workers 14

    # Run a fresh-seed cross-model diagnostic audit with detailed error metrics
    python -m playtest.ai.meta_trainer audit --round 1 --games 16 --workers 14
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import random
import re
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..engine import (
    GameConfig,
    apply_command,
    catalogue_json,
    is_over,
    load_cards,
    load_frames,
    new_game,
    scores,
    view_for,
)
from ..engine import cards as cardlib
from .agent import Agent
from .arena import MAX_DECISIONS, OBJECTIVE_MIXES
from .baseline import BaiterAgent, CamperAgent, DuelistAgent
from .board_eval import (
    ALL_FEATURE_NAMES,
    DEFAULT_BOARD_EVAL_WEIGHTS,
    DEFAULT_FEATURE_NAMES,
    ESSENTIAL_FEATURES,
    EVAL_WEIGHT_MAX,
    EVAL_WEIGHT_MIN,
)
from .ga import (
    HUMAN_ANCHOR_SQUADS_3V3,
    UnitGenome,
    build_frame_pools,
    build_random_deck,
    crossover_decks,
    mutate_deck,
    repair_opening_hand,
    _frame_slug,
    _write_temp_deck,
)
from .goal_agent import GoalOrientedAgent
from .goals import DEFAULT_GOAL_REGISTRY, ESSENTIAL_GOALS, GOAL_WEIGHT_MAX, GOAL_WEIGHT_MIN
from .log_baseline import (
    DEFAULT_PRIORS_PATH,
    analyze_game_log_failures,
    evaluate_human_alignment,
    load_log_corpus,
    load_partial_replay_checkpoints,
    reconstruct_checkpoint_state,
)
from .model_params import default_model_params_path, load_model_params, save_model_params
from .monte_carlo_agent import MonteCarloAgent
from .monte_carlo_goal_agent import MonteCarloGoalAgent
from .params import AIParams, DEFAULT_PRESET, PARAM_BOUNDS, clamp_param, preset
from .policy import (
    DEFAULT_LEARNED_PATH,
    FRAME_GENOME_KEYS,
    ROLE_ORDER,
    TEAM_GENOME_KEYS,
    FramePolicy,
    PolicyBundle,
    TeamPolicy,
    load_learned_policies,
    save_learned_policies,
)
from .registry import make_agent

ALL_CATEGORIES: tuple[str, ...] = (
    "heuristic",
    "goal_oriented",
    "monte_carlo",
    "monte_carlo_goal",
)

REPORTS_DIR = Path(__file__).resolve().parent / "meta_runs"

# Safe domain bounds for heuristic team/base tuning
_HEURISTIC_KEYS: tuple[str, ...] = (
    "aggression",
    "defense",
    "concentration",
    "survival",
    "focus_fire",
    "lethality",
    "reach",
    "tempo",
    "caution",
    "bait",
    "objective_weight",
    "positioning",
    "approach",
    "elevation",
    "los_caution",
    "standoff",
    "contact",
    "planning",
    "role_synergy",
    "retreat",
    "token_greed",
    "approach_falloff",
    "endgame",
)

_SAFE_BOUNDS: dict[str, tuple[float, float]] = {
    "aggression": (0.85, 2.0),
    "defense": (0.75, 2.0),
    "concentration": (0.35, 2.0),
    "survival": (6.5, 14.0),
    "focus_fire": (0.65, 1.8),
    "lethality": (0.70, 2.2),
    "reach": (0.08, 0.45),
    "tempo": (0.95, 2.4),
    "caution": (0.85, 1.0),
    "bait": (0.0, 1.0),
    "objective_weight": (1.8, 3.8),
    "positioning": (0.6, 2.0),
    "approach": (0.5, 1.6),
    "elevation": (0.8, 2.4),
    "los_caution": (0.15, 1.2),
    "standoff": (0.8, 2.4),
    "contact": (0.0, 2.2),
    "planning": (0.0, 0.75),
    "role_synergy": (0.7, 1.8),
    "retreat": (0.0, 1.6),
    "token_greed": (0.6, 2.0),
    "approach_falloff": (0.4, 0.75),
    "endgame": (0.75, 1.6),
}

# Match log regexes for behavioral error diagnostics
_RE_RESOLVES = re.compile(r"^(?P<who>.+?) resolves (?P<key>.+?) \(initiative")
_RE_BLOCKS = re.compile(r"^(?P<who>.+?) blocks with (?P<key>.+?) \((?P<fate>kept|discarded)\)")
_RE_NO_TARGET = re.compile(r"^(?P<key>.+?) has no legal target$")
_RE_DESTROYED = re.compile(r"^(?P<who>.+?) is destroyed")
_RE_DAMAGE = re.compile(r"^(?P<who>.+?) takes (?P<n>\d+) (?P<zone>High|Mid|Low) damage$")


def _load_log_goal_hints() -> dict[str, float]:
    if DEFAULT_PRIORS_PATH.is_file():
        try:
            raw = json.loads(DEFAULT_PRIORS_PATH.read_text(encoding="utf-8"))
            hints = raw.get("goalPriorHints")
            if isinstance(hints, dict):
                return {str(k): float(v) for k, v in hints.items()}
        except Exception:
            pass
    return {}


def _load_winning_human_squads(frames_per_side: int = 3) -> list[tuple[str, ...]]:
    squads: list[tuple[str, ...]] = list(HUMAN_ANCHOR_SQUADS_3V3)
    if DEFAULT_PRIORS_PATH.is_file():
        try:
            raw = json.loads(DEFAULT_PRIORS_PATH.read_text(encoding="utf-8"))
            for sq in raw.get("winningHumanSquads") or ():
                if len(sq) == frames_per_side:
                    t = tuple(str(x) for x in sq)
                    if t not in squads:
                        squads.append(t)
        except Exception:
            pass
    return squads[:6]


def _ga_squads(frames_per_side: int = 3) -> list[tuple[str, ...]]:
    """Build 3-frame squads from current `decks/ga/ga_*.csv` if present."""
    if not cardlib.GA_DECK_DIR.is_dir():
        return []
    ga_files = sorted(cardlib.GA_DECK_DIR.glob("ga_*.csv"))
    refs = [f"{cardlib.GA_DECK_PREFIX}{p.stem}" for p in ga_files]
    if len(refs) < frames_per_side:
        return []
    out: list[tuple[str, ...]] = []
    for i in range(0, len(refs) - frames_per_side + 1, frames_per_side):
        out.append(tuple(refs[i : i + frames_per_side]))
    return out


# ---------------------------------------------------------------------------
# Worker process setup & match runner
# ---------------------------------------------------------------------------

_W_CARDS: Optional[dict[str, Any]] = None
_W_CAT_JSON: Optional[dict[str, Any]] = None
_W_TMP_DIR: Optional[Path] = None


def _worker_init() -> None:
    global _W_CARDS, _W_CAT_JSON, _W_TMP_DIR
    _W_CARDS = load_cards()
    _W_CAT_JSON = catalogue_json(_W_CARDS)
    _W_TMP_DIR = Path(tempfile.mkdtemp(prefix="nf_meta_"))
    cardlib.LOCAL_DECK_DIR = _W_TMP_DIR


def _build_side_agent(
    spec: Mapping[str, Any],
    seat: int,
    cat_json: Mapping[str, Any],
    seed: int,
    decks: Sequence[str],
    search_width: int,
) -> Any:
    kind = str(spec.get("kind", "heuristic"))
    if kind == "camper":
        return CamperAgent(seat=seat, catalogue=cat_json, seed=seed, name="camper")
    if kind == "baiter":
        return BaiterAgent(seat=seat, catalogue=cat_json, seed=seed, name="baiter")
    if kind == "duelist":
        return DuelistAgent(seat=seat, catalogue=cat_json, seed=seed, name="duelist")
    if kind == "baseline":
        return Agent(
            seat=seat,
            catalogue=cat_json,
            params={
                "preset": "standard",
                "search_width": search_width,
                "think_ms": 0,
                "useFrameRoles": True,
            },
            seed=seed,
            name="baseline",
            decks=decks,
        )

    base_params: dict[str, Any] = {
        "preset": "standard",
        "search_width": search_width,
        "think_ms": 0,
        "useFrameRoles": True,
        "model": kind,
    }
    if isinstance(spec.get("heuristicParams"), Mapping):
        base_params.update(spec["heuristicParams"])
        base_params["search_width"] = search_width
        base_params["think_ms"] = 0
        base_params["model"] = kind
    if isinstance(spec.get("modelConfig"), Mapping):
        base_params["modelConfig"] = dict(spec["modelConfig"])

    # Disable loading from disk when explicit modelConfig is passed so GA
    # candidates are evaluated purely on their own genome.
    if kind == "heuristic":
        return Agent(seat=seat, catalogue=cat_json, params=base_params, seed=seed, name=kind, decks=decks)
    if kind == "goal_oriented":
        return GoalOrientedAgent(
            seat=seat, catalogue=cat_json, params=base_params, seed=seed,
            name=kind, decks=decks, load_saved_params=bool(spec.get("loadSaved", False)),
        )
    if kind == "monte_carlo":
        return MonteCarloAgent(
            seat=seat, catalogue=cat_json, params=base_params, seed=seed,
            name=kind, decks=decks, load_saved_params=bool(spec.get("loadSaved", False)),
        )
    if kind == "monte_carlo_goal":
        return MonteCarloGoalAgent(
            seat=seat, catalogue=cat_json, params=base_params, seed=seed,
            name=kind, decks=decks, load_saved_params=bool(spec.get("loadSaved", False)),
        )
    return make_agent(seat=seat, catalogue=cat_json, params=base_params, seed=seed, decks=decks)


def _resolve_decks(deck_spec: Any, prefix: str) -> list[str]:
    if isinstance(deck_spec, list) and deck_spec and isinstance(deck_spec[0], str):
        return list(deck_spec)
    # Temp unit dicts for deck evolution
    assert _W_TMP_DIR is not None
    paths: list[str] = []
    for idx, unit in enumerate(deck_spec):
        paths.append(_write_temp_deck(f"{prefix}_{idx}", unit, _W_TMP_DIR))
    return paths


def _eval_game_worker(task: dict[str, Any]) -> dict[str, Any]:
    global _W_CARDS, _W_CAT_JSON, _W_TMP_DIR
    if _W_CAT_JSON is None:
        _worker_init()
    assert _W_CAT_JSON is not None and _W_CARDS is not None

    decks0 = _resolve_decks(task["decks0"], f"s0_{task['seed']}")
    decks1 = _resolve_decks(task["decks1"], f"s1_{task['seed']}")
    terrain = task.get("terrain", "control")
    sw = int(task.get("search_width", 20))
    seed = int(task["seed"])

    cfg = GameConfig(
        player_decks=decks0,
        ai_decks=decks1,
        seed=seed,
        frames_per_side=len(decks0),
        terrain_decks={0: terrain, 1: terrain},
    )
    state = new_game(cfg)
    a0 = _build_side_agent(task["side0"], 0, _W_CAT_JSON, seed * 2 + 1, decks0, sw)
    a1 = _build_side_agent(task["side1"], 1, _W_CAT_JSON, seed * 2 + 2, decks1, sw)

    t0 = time.perf_counter()
    steps = 0
    feint_on_token = {0: 0, 1: 0}
    while not is_over(state) and steps < MAX_DECISIONS:
        seat = int(state.pending.seat)
        cmd = (a0 if seat == 0 else a1).act(view_for(state, seat))
        if cmd is None:
            break
        if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "token":
            tid = str((cmd.payload or {}).get("id", ""))
            tok = state.tokens.get(tid)
            res = getattr(state, "resolution", None)
            if tok is not None and tok.kind != "image" and res is not None:
                inst = state.cards.get(res.uid)
                rc = _W_CARDS.get(inst.key) if inst is not None else None
                if rc is not None and "feint" in (rc.keywords or ()):
                    feint_on_token[seat] += 1
        state = apply_command(state, cmd)
        steps += 1
    dt = time.perf_counter() - t0

    sc = scores(state)
    vp0, vp1 = int(sc.get(0, 0)), int(sc.get(1, 0))
    kills = {
        0: sum(1 for f in state.frames.values() if f.seat == 1 and not f.alive),
        1: sum(1 for f in state.frames.values() if f.seat == 0 and not f.alive),
    }
    survivors = {
        0: sum(1 for f in state.frames.values() if f.seat == 0 and f.alive),
        1: sum(1 for f in state.frames.values() if f.seat == 1 and f.alive),
    }
    obj_vp = {0: max(0, vp0 - kills[0]), 1: max(0, vp1 - kills[1])}

    out: dict[str, Any] = {
        "tag": task.get("tag"),
        "vp": (vp0, vp1),
        "kills": (kills[0], kills[1]),
        "obj_vp": (obj_vp[0], obj_vp[1]),
        "survivors": (survivors[0], survivors[1]),
        "elapsed": round(dt, 3),
        "turns": int(state.turn),
        "seed": seed,
        "terrain": terrain,
    }

    if task.get("diagnostics"):
        out["diag"] = analyze_game_log_failures(
            state.log, state.frames, _W_CARDS, feint_on_token_counts=feint_on_token
        )

    return out


def _eval_partial_replay_worker(task: dict[str, Any]) -> dict[str, Any]:
    """Continue a saved human mid-game checkpoint with a candidate AI on one seat."""
    global _W_CARDS, _W_CAT_JSON
    if _W_CAT_JSON is None:
        _worker_init()
    assert _W_CAT_JSON is not None and _W_CARDS is not None

    cp = task["checkpoint"]
    state = reconstruct_checkpoint_state(cp)
    cand_seat = int(task["cand_seat"])
    sw = int(task.get("search_width", 20))
    seed = int(task.get("seed", 1))
    decks0 = list(cp["player_decks"])
    decks1 = list(cp["ai_decks"])
    opp_spec = task.get("opp_spec") or {"kind": "baseline"}

    side0 = task["cand_spec"] if cand_seat == 0 else opp_spec
    side1 = task["cand_spec"] if cand_seat == 1 else opp_spec
    a0 = _build_side_agent(side0, 0, _W_CAT_JSON, seed * 2 + 1, decks0, sw)
    a1 = _build_side_agent(side1, 1, _W_CAT_JSON, seed * 2 + 2, decks1, sw)

    start_log_len = len(state.log)
    t0 = time.perf_counter()
    steps = 0
    feint_on_token = {0: 0, 1: 0}
    while not is_over(state) and state.pending is not None and steps < MAX_DECISIONS:
        seat = int(state.pending.seat)
        cmd = (a0 if seat == 0 else a1).act(view_for(state, seat))
        if cmd is None:
            break
        if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "token":
            tid = str((cmd.payload or {}).get("id", ""))
            tok = state.tokens.get(tid)
            res = getattr(state, "resolution", None)
            if tok is not None and tok.kind != "image" and res is not None:
                inst = state.cards.get(res.uid)
                rc = _W_CARDS.get(inst.key) if inst is not None else None
                if rc is not None and "feint" in (rc.keywords or ()):
                    feint_on_token[seat] += 1
        state = apply_command(state, cmd)
        steps += 1
    dt = time.perf_counter() - t0

    sc = scores(state)
    vp0, vp1 = int(sc.get(0, 0)), int(sc.get(1, 0))
    kills = {
        0: sum(1 for f in state.frames.values() if f.seat == 1 and not f.alive),
        1: sum(1 for f in state.frames.values() if f.seat == 0 and not f.alive),
    }
    survivors = {
        0: sum(1 for f in state.frames.values() if f.seat == 0 and f.alive),
        1: sum(1 for f in state.frames.values() if f.seat == 1 and f.alive),
    }
    obj_vp = {0: max(0, vp0 - kills[0]), 1: max(0, vp1 - kills[1])}

    out: dict[str, Any] = {
        "tag": task.get("tag"),
        "game_id": cp["game_id"],
        "checkpoint_turn": cp["turn"],
        "exact": bool(cp.get("exact")),
        "cand_seat": cand_seat,
        "vp": (vp0, vp1),
        "kills": (kills[0], kills[1]),
        "obj_vp": (obj_vp[0], obj_vp[1]),
        "survivors": (survivors[0], survivors[1]),
        "elapsed": round(dt, 3),
    }
    if task.get("diagnostics"):
        # Analyze only the log entries generated AFTER the human checkpoint takeover!
        out["diag"] = analyze_game_log_failures(
            state.log[start_log_len:], state.frames, _W_CARDS,
            feint_on_token_counts=feint_on_token,
        )
    return out


_W_HUMAN_EXAMPLES: Optional[list[Any]] = None


def _eval_alignment_worker(task: dict[str, Any]) -> dict[str, Any]:
    """Evaluate off-policy winning human decision alignment for one AI spec."""
    global _W_CAT_JSON, _W_HUMAN_EXAMPLES
    if _W_CAT_JSON is None:
        _worker_init()
    if _W_HUMAN_EXAMPLES is None:
        _, _W_HUMAN_EXAMPLES = load_log_corpus(only_winning_human=True)
    assert _W_CAT_JSON is not None

    spec = task["spec"]
    sw = int(task.get("search_width", 20))
    max_ex = int(task.get("max_examples", 48))
    seed = int(task.get("seed", 17))

    def factory(seat: int, cat: Mapping[str, Any], s: int) -> Any:
        return _build_side_agent(spec, seat, cat, s, (), sw)

    res = evaluate_human_alignment(
        factory,
        _W_HUMAN_EXAMPLES,
        catalogue=_W_CAT_JSON,
        max_examples=max_ex,
        seed=seed,
    )
    return {"tag": task.get("tag"), "result": res}


# ---------------------------------------------------------------------------
# AI Genomes & Genetic Operators
# ---------------------------------------------------------------------------

def _clamp_heur(k: str, v: float) -> float:
    lo, hi = _SAFE_BOUNDS.get(k, PARAM_BOUNDS.get(k, (0.0, 5.0)))
    return round(max(lo, min(hi, float(v))), 4)


def _clamp_eval_w(v: float) -> float:
    return round(max(EVAL_WEIGHT_MIN, min(EVAL_WEIGHT_MAX, float(v))), 4)


def _clamp_goal_w(gid: str, v: float) -> float:
    lo = 1.2 if gid in ESSENTIAL_GOALS else GOAL_WEIGHT_MIN
    return round(max(lo, min(GOAL_WEIGHT_MAX, float(v))), 4)


@dataclass
class AIGenome:
    genome_id: str
    category: str
    # Category-specific payloads
    heuristic_params: dict[str, float] = field(default_factory=dict)
    active_goals: list[str] = field(default_factory=list)
    goal_weights: dict[str, float] = field(default_factory=dict)
    active_features: list[str] = field(default_factory=list)
    eval_weights: dict[str, float] = field(default_factory=dict)
    hyperparams: dict[str, Any] = field(default_factory=dict)
    # Rolling fitness metrics
    fitness: float = 0.0
    baseline_score: float = 0.0
    self_score: float = 0.0
    other_score: float = 0.0
    vp_margin: float = 0.0

    def to_side_spec(self, *, fast_mc: bool = True) -> dict[str, Any]:
        if self.category == "heuristic":
            return {"kind": "heuristic", "heuristicParams": dict(self.heuristic_params)}
        hp = dict(self.hyperparams)
        if fast_mc and self.category in ("monte_carlo", "monte_carlo_goal"):
            hp["rollouts"] = min(int(hp.get("rollouts", 2)), 2)
            hp["max_candidates"] = min(int(hp.get("max_candidates", 4)), 4)
            hp["turns_ahead"] = min(int(hp.get("turns_ahead", 2)), 2)
        if self.category == "goal_oriented":
            return {
                "kind": "goal_oriented",
                "modelConfig": {
                    "activeGoals": list(self.active_goals),
                    "goalWeights": dict(self.goal_weights),
                    "hyperparams": hp,
                },
            }
        if self.category == "monte_carlo":
            return {
                "kind": "monte_carlo",
                "modelConfig": {
                    "activeFeatures": list(self.active_features),
                    "evalWeights": dict(self.eval_weights),
                    "hyperparams": hp,
                },
            }
        return {
            "kind": "monte_carlo_goal",
            "modelConfig": {
                "activeGoals": list(self.active_goals),
                "goalWeights": dict(self.goal_weights),
                "hyperparams": hp,
            },
        }

    def export_saved_payload(self, round_num: int, total_gens: int) -> dict[str, Any]:
        meta = {
            "round": round_num,
            "generations": total_gens,
            "fitness": round(self.fitness, 4),
            "baselineScore": round(self.baseline_score, 4),
            "otherScore": round(self.other_score, 4),
            "selfScore": round(self.self_score, 4),
            "vpMargin": round(self.vp_margin, 3),
        }
        if self.category == "heuristic":
            return {"heuristicParams": dict(self.heuristic_params), "meta": meta}
        if self.category == "goal_oriented":
            return {
                "activeGoals": list(self.active_goals),
                "goalWeights": {g: round(float(self.goal_weights.get(g, 1.5)), 4) for g in self.active_goals},
                "hyperparams": dict(self.hyperparams),
                "meta": meta,
            }
        if self.category == "monte_carlo":
            return {
                "activeFeatures": list(self.active_features),
                "evalWeights": {f: round(float(self.eval_weights.get(f, 0.5)), 4) for f in self.active_features},
                "hyperparams": dict(self.hyperparams),
                "meta": meta,
            }
        return {
            "activeGoals": list(self.active_goals),
            "goalWeights": {g: round(float(self.goal_weights.get(g, 1.5)), 4) for g in self.active_goals},
            "hyperparams": dict(self.hyperparams),
            "meta": meta,
        }


def _default_genome(category: str, gid: str) -> AIGenome:
    log_hints = _load_log_goal_hints()
    if category == "heuristic":
        base = preset(DEFAULT_PRESET).to_dict()
        return AIGenome(
            genome_id=gid,
            category=category,
            heuristic_params={k: float(base[k]) for k in _HEURISTIC_KEYS},
        )
    if category == "goal_oriented":
        gw = DEFAULT_GOAL_REGISTRY.default_weights(include_extended=True)
        for k, v in log_hints.items():
            if k in gw:
                gw[k] = _clamp_goal_w(k, v)
        return AIGenome(
            genome_id=gid,
            category=category,
            active_goals=DEFAULT_GOAL_REGISTRY.all_goal_ids(include_extended=False),
            goal_weights=gw,
            hyperparams={"prior_blend": 0.85, "temperature": 0.22, "max_candidates": 12},
        )
    if category == "monte_carlo":
        return AIGenome(
            genome_id=gid,
            category=category,
            active_features=list(DEFAULT_FEATURE_NAMES),
            eval_weights=dict(DEFAULT_BOARD_EVAL_WEIGHTS),
            hyperparams={
                "rollouts": 4,
                "turns_ahead": 2,
                "max_candidates": 6,
                "prior_tiebreak": 0.48,
                "temperature": 0.08,
                "eval_scale": 5.0,
            },
        )
    gw = DEFAULT_GOAL_REGISTRY.default_weights(include_extended=True)
    for k, v in log_hints.items():
        if k in gw:
            gw[k] = _clamp_goal_w(k, v)
    return AIGenome(
        genome_id=gid,
        category="monte_carlo_goal",
        active_goals=DEFAULT_GOAL_REGISTRY.all_goal_ids(include_extended=False),
        goal_weights=gw,
        hyperparams={
            "rollouts": 4,
            "turns_ahead": 2,
            "max_candidates": 6,
            "prior_tiebreak": 0.45,
            "temperature": 0.08,
            "goal_scale": 8.0,
            "vp_weight": 1.6,
        },
    )


def _genome_from_saved(category: str, gid: str) -> Optional[AIGenome]:
    saved = load_model_params(default_model_params_path(category))
    if not saved:
        return None
    g = _default_genome(category, gid)
    if category == "heuristic" and isinstance(saved.get("heuristicParams"), Mapping):
        for k, v in saved["heuristicParams"].items():
            if k in g.heuristic_params and isinstance(v, (int, float)):
                g.heuristic_params[k] = _clamp_heur(k, float(v))
    elif category in ("goal_oriented", "monte_carlo_goal"):
        if isinstance(saved.get("activeGoals"), list):
            g.active_goals = [x.id for x in DEFAULT_GOAL_REGISTRY.get_by_ids(saved["activeGoals"])]
        if isinstance(saved.get("goalWeights"), Mapping):
            for k, v in saved["goalWeights"].items():
                if isinstance(v, (int, float)):
                    g.goal_weights[str(k)] = _clamp_goal_w(str(k), float(v))
        if isinstance(saved.get("hyperparams"), Mapping):
            g.hyperparams.update(saved["hyperparams"])
    elif category == "monte_carlo":
        if isinstance(saved.get("activeFeatures"), list):
            valid = set(ALL_FEATURE_NAMES)
            af = [str(x) for x in saved["activeFeatures"] if str(x) in valid]
            for req in sorted(ESSENTIAL_FEATURES):
                if req not in af:
                    af.append(req)
            g.active_features = af
        if isinstance(saved.get("evalWeights"), Mapping):
            for k, v in saved["evalWeights"].items():
                if k in g.eval_weights and isinstance(v, (int, float)):
                    g.eval_weights[k] = _clamp_eval_w(float(v))
        if isinstance(saved.get("hyperparams"), Mapping):
            g.hyperparams.update(saved["hyperparams"])
    return g


def _mutate_ai_genome(parent: AIGenome, new_id: str, rng: random.Random, sigma: float = 0.20) -> AIGenome:
    child = copy.deepcopy(parent)
    child.genome_id = new_id
    child.fitness = 0.0

    if child.category == "heuristic":
        for k in list(child.heuristic_params):
            if rng.random() < 0.35:
                lo, hi = _SAFE_BOUNDS[k]
                span = hi - lo
                child.heuristic_params[k] = _clamp_heur(k, child.heuristic_params[k] + rng.gauss(0.0, sigma * span))
        return child

    if child.category in ("goal_oriented", "monte_carlo_goal"):
        all_ids = DEFAULT_GOAL_REGISTRY.all_goal_ids(include_extended=True)
        cur = list(child.active_goals)
        # Subset mutation: add or drop 1–2 non-essential goals
        if rng.random() < 0.55:
            avail_add = [g for g in all_ids if g not in cur]
            if avail_add and rng.random() < 0.55:
                cur.append(rng.choice(avail_add))
            removable = [g for g in cur if g not in ESSENTIAL_GOALS]
            if len(removable) > 3 and rng.random() < 0.45:
                cur.remove(rng.choice(removable))
        child.active_goals = [g.id for g in DEFAULT_GOAL_REGISTRY.get_by_ids(cur)]

        for gid in child.active_goals:
            if rng.random() < 0.45:
                cur_w = float(child.goal_weights.get(gid, 1.5))
                child.goal_weights[gid] = _clamp_goal_w(gid, cur_w * math.exp(rng.gauss(0.0, sigma)))

        if child.category == "goal_oriented":
            if rng.random() < 0.4:
                child.hyperparams["prior_blend"] = round(max(0.15, min(2.5, float(child.hyperparams.get("prior_blend", 0.85)) + rng.gauss(0.0, 0.2))), 4)
            if rng.random() < 0.35:
                child.hyperparams["temperature"] = round(max(0.02, min(0.6, float(child.hyperparams.get("temperature", 0.22)) + rng.gauss(0.0, 0.06))), 4)
        else:
            if rng.random() < 0.4:
                child.hyperparams["prior_tiebreak"] = round(max(0.05, min(1.0, float(child.hyperparams.get("prior_tiebreak", 0.25)) + rng.gauss(0.0, 0.08))), 4)
            if rng.random() < 0.35:
                child.hyperparams["goal_scale"] = round(max(2.0, min(18.0, float(child.hyperparams.get("goal_scale", 8.0)) + rng.gauss(0.0, 1.5))), 4)
            if rng.random() < 0.35:
                child.hyperparams["vp_weight"] = round(max(0.4, min(4.0, float(child.hyperparams.get("vp_weight", 1.6)) + rng.gauss(0.0, 0.35))), 4)
        return child

    # Monte Carlo feature subset + weights + hyperparams
    cur_f = list(child.active_features)
    if rng.random() < 0.55:
        avail_add = [f for f in ALL_FEATURE_NAMES if f not in cur_f]
        if avail_add and rng.random() < 0.55:
            cur_f.append(rng.choice(avail_add))
        removable = [f for f in cur_f if f not in ESSENTIAL_FEATURES]
        if len(removable) > 4 and rng.random() < 0.45:
            cur_f.remove(rng.choice(removable))
    child.active_features = sorted(set(cur_f) | set(ESSENTIAL_FEATURES))
    for feat in child.active_features:
        if rng.random() < 0.45:
            cur_w = float(child.eval_weights.get(feat, DEFAULT_BOARD_EVAL_WEIGHTS.get(feat, 0.5)))
            child.eval_weights[feat] = _clamp_eval_w(cur_w + rng.gauss(0.0, sigma * 0.8))
    if rng.random() < 0.4:
        child.hyperparams["prior_tiebreak"] = round(max(0.05, min(1.0, float(child.hyperparams.get("prior_tiebreak", 0.28)) + rng.gauss(0.0, 0.08))), 4)
    if rng.random() < 0.35:
        child.hyperparams["eval_scale"] = round(max(3.5, min(12.0, float(child.hyperparams.get("eval_scale", 5.0)) + rng.gauss(0.0, 1.0))), 4)
    return child


def _crossover_ai_genomes(a: AIGenome, b: AIGenome, new_id: str, rng: random.Random) -> AIGenome:
    child = copy.deepcopy(a)
    child.genome_id = new_id
    child.fitness = 0.0
    if child.category == "heuristic":
        for k in child.heuristic_params:
            if rng.random() < 0.5:
                child.heuristic_params[k] = b.heuristic_params[k]
            elif rng.random() < 0.3:
                child.heuristic_params[k] = _clamp_heur(k, 0.5 * (a.heuristic_params[k] + b.heuristic_params[k]))
    elif child.category in ("goal_oriented", "monte_carlo_goal"):
        union = sorted(set(a.active_goals) | set(b.active_goals))
        picked = [g for g in union if g in ESSENTIAL_GOALS or rng.random() < 0.65]
        child.active_goals = [g.id for g in DEFAULT_GOAL_REGISTRY.get_by_ids(picked)]
        for gid in child.active_goals:
            wa = float(a.goal_weights.get(gid, 1.5))
            wb = float(b.goal_weights.get(gid, 1.5))
            child.goal_weights[gid] = _clamp_goal_w(gid, 0.5 * (wa + wb) if rng.random() < 0.5 else rng.choice((wa, wb)))
    elif child.category == "monte_carlo":
        union = sorted(set(a.active_features) | set(b.active_features))
        picked = [f for f in union if f in ESSENTIAL_FEATURES or rng.random() < 0.65]
        child.active_features = sorted(set(picked) | set(ESSENTIAL_FEATURES))
        for feat in child.active_features:
            wa = float(a.eval_weights.get(feat, 0.5))
            wb = float(b.eval_weights.get(feat, 0.5))
            child.eval_weights[feat] = _clamp_eval_w(0.5 * (wa + wb) if rng.random() < 0.5 else rng.choice((wa, wb)))
    return child


def _match_utility(vp_self: int, vp_opp: int) -> float:
    """Combined win + VP-margin utility in [0, 1] (0.5 = even)."""
    win = 1.0 if vp_self > vp_opp else (0.5 if vp_self == vp_opp else 0.0)
    margin = math.tanh((vp_self - vp_opp) / 4.0)  # in (-1, +1)
    return 0.55 * win + 0.45 * (0.5 + 0.5 * margin)


def _behavioral_shaping(diag: Mapping[str, Any]) -> float:
    """Small bounded failure-mode shaping in [-0.06, +0.04].

    VP and wins always dominate, while clean play (fewer no-target whiffs, fewer
    wasted super blocks, more broken super blocks, zero feint-on-token) breaks
    ties systematically in favor of stronger tactical habits.
    """
    nt = float(diag.get("no_target", 0) or 0)
    sb_w = float(diag.get("super_block_wasted", 0) or 0)
    sb_b = float(diag.get("super_block_broken", 0) or 0)
    f_tok = float(diag.get("feint_on_token", 0) or 0)
    adj = -0.008 * nt - 0.012 * sb_w + 0.010 * sb_b - 0.040 * f_tok
    return max(-0.06, min(0.04, adj))


HALL_OF_FAME_PATH = REPORTS_DIR / "hall_of_fame.json"


def _load_hall_of_fame() -> dict[str, list[dict[str, Any]]]:
    if HALL_OF_FAME_PATH.is_file():
        try:
            raw = json.loads(HALL_OF_FAME_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): list(v) for k, v in raw.items() if isinstance(v, list)}
        except Exception:
            pass
    return {}


def _record_hall_of_fame(cat: str, payload: Mapping[str, Any], max_entries: int = 3) -> None:
    hof = _load_hall_of_fame()
    entries = list(hof.get(cat) or [])
    sig = json.dumps(
        {k: payload.get(k) for k in ("params", "activeGoals", "goalWeights", "activeFeatures", "evalWeights", "hyperparams")},
        sort_keys=True,
    )
    entries = [
        e for e in entries
        if json.dumps(
            {k: e.get(k) for k in ("params", "activeGoals", "goalWeights", "activeFeatures", "evalWeights", "hyperparams")},
            sort_keys=True,
        ) != sig
    ]
    entries.insert(0, copy.deepcopy(dict(payload)))
    hof[cat] = entries[:max_entries]
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    HALL_OF_FAME_PATH.write_text(json.dumps(hof, indent=2) + "\n", encoding="utf-8")


def _hof_side_specs(exclude_cat: str) -> list[dict[str, Any]]:
    hof = _load_hall_of_fame()
    specs: list[dict[str, Any]] = []
    for cat in ALL_CATEGORIES:
        if cat == exclude_cat:
            continue
        entries = hof.get(cat) or []
        if entries:
            g = _genome_from_payload(cat, entries[0], f"hof_{cat}")
            if g is not None:
                specs.append(g.to_side_spec(fast_mc=False))
                continue
        saved = _genome_from_saved(cat, f"hof_saved_{cat}")
        if saved is not None:
            specs.append(saved.to_side_spec(fast_mc=False))
    return specs


def _genome_from_payload(cat: str, saved: Mapping[str, Any], genome_id: str) -> Optional[AIGenome]:
    g = _default_genome(cat, genome_id)
    if cat == "heuristic" and isinstance(saved.get("params"), dict):
        for k in _HEURISTIC_KEYS:
            if k in saved["params"]:
                g.heuristic_params[k] = _clamp_heur(k, float(saved["params"][k]))
        return g
    if cat in ("goal_oriented", "monte_carlo_goal"):
        if isinstance(saved.get("activeGoals"), list):
            g.active_goals = [x.id for x in DEFAULT_GOAL_REGISTRY.get_by_ids(saved["activeGoals"])]
        if isinstance(saved.get("goalWeights"), dict):
            for k, v in saved["goalWeights"].items():
                if DEFAULT_GOAL_REGISTRY.get(k) is not None:
                    g.goal_weights[k] = _clamp_goal_w(k, float(v))
        if isinstance(saved.get("hyperparams"), dict):
            g.hyperparams.update(saved["hyperparams"])
        return g
    if cat == "monte_carlo":
        if isinstance(saved.get("activeFeatures"), list):
            valid = set(ALL_FEATURE_NAMES)
            g.active_features = sorted(
                (set(str(f) for f in saved["activeFeatures"]) & valid) | set(ESSENTIAL_FEATURES)
            )
        if isinstance(saved.get("evalWeights"), dict):
            for k, v in saved["evalWeights"].items():
                if k in DEFAULT_BOARD_EVAL_WEIGHTS:
                    g.eval_weights[k] = _clamp_eval_w(float(v))
        if isinstance(saved.get("hyperparams"), dict):
            g.hyperparams.update(saved["hyperparams"])
        return g
    return None


def _make_novel_gene_explorers(
    cat: str, base_parent: AIGenome, round_num: int, rng: random.Random
) -> list[AIGenome]:
    """Seed focused 1-to-2 gene explorers for goals/features absent from `base_parent`.

    Testing +1/+2 newly added genes at a time (instead of dumping every missing
    gene simultaneously) avoids tanh dilution and lets models cleanly adopt
    individual high-value goals and evaluation heuristics on CRN seeds.
    """
    explorers: list[AIGenome] = []
    if cat in ("goal_oriented", "monte_carlo_goal"):
        all_ids = DEFAULT_GOAL_REGISTRY.all_goal_ids(include_extended=True)
        missing = [gid for gid in all_ids if gid not in base_parent.active_goals]
        if missing:
            # Explorer A: incumbent + newest 2 missing goals
            newest = missing[-2:]
            g_new = copy.deepcopy(base_parent)
            g_new.genome_id = f"{cat}_r{round_num}_novel_new"
            g_new.fitness = 0.0
            g_new.active_goals = [x.id for x in DEFAULT_GOAL_REGISTRY.get_by_ids(list(base_parent.active_goals) + newest)]
            for gid in newest:
                sg = DEFAULT_GOAL_REGISTRY.get(gid)
                if sg is not None:
                    g_new.goal_weights[gid] = _clamp_goal_w(gid, sg.default_weight)
            explorers.append(g_new)
            # Explorer B: incumbent + 1 randomly sampled missing goal (preferring recent half)
            if len(missing) >= 2:
                pool_b = missing[len(missing) // 2 :]
                pick_g = rng.choice(pool_b)
                g_one = copy.deepcopy(base_parent)
                g_one.genome_id = f"{cat}_r{round_num}_novel_one"
                g_one.fitness = 0.0
                g_one.active_goals = [x.id for x in DEFAULT_GOAL_REGISTRY.get_by_ids(list(base_parent.active_goals) + [pick_g])]
                sg = DEFAULT_GOAL_REGISTRY.get(pick_g)
                if sg is not None:
                    g_one.goal_weights[pick_g] = _clamp_goal_w(pick_g, sg.default_weight)
                explorers.append(g_one)
    elif cat == "monte_carlo":
        missing_f = [f for f in ALL_FEATURE_NAMES if f not in base_parent.active_features]
        if missing_f:
            newest_f = missing_f[-2:]
            g_new = copy.deepcopy(base_parent)
            g_new.genome_id = f"{cat}_r{round_num}_novel_new"
            g_new.fitness = 0.0
            g_new.active_features = sorted(set(base_parent.active_features) | set(newest_f))
            for feat in newest_f:
                g_new.eval_weights[feat] = _clamp_eval_w(DEFAULT_BOARD_EVAL_WEIGHTS.get(feat, 0.7))
            explorers.append(g_new)
            if len(missing_f) >= 2:
                pool_b = missing_f[len(missing_f) // 2 :]
                pick_f = rng.choice(pool_b)
                g_one = copy.deepcopy(base_parent)
                g_one.genome_id = f"{cat}_r{round_num}_novel_one"
                g_one.fitness = 0.0
                g_one.active_features = sorted(set(base_parent.active_features) | {pick_f})
                g_one.eval_weights[pick_f] = _clamp_eval_w(DEFAULT_BOARD_EVAL_WEIGHTS.get(pick_f, 0.7))
                explorers.append(g_one)
    return explorers


# ---------------------------------------------------------------------------
# AI Round (CRN co-evolution across all 4 models + Hall-of-Fame playoff)
# ---------------------------------------------------------------------------

def run_ai_round(
    *,
    round_num: int,
    generations: int = 50,
    pop_size: int = 5,
    workers: int = 14,
    search_width: int = 18,
    seed: int = 100,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run one CRN co-evolution round over all 4 AI models."""
    t0 = time.perf_counter()
    rng = random.Random(seed + round_num * 997)
    squads = _load_winning_human_squads(3) + _ga_squads(3)
    if len(squads) < 4:
        squads = list(HUMAN_ANCHOR_SQUADS_3V3)

    # Seed populations: incumbent champion + novel-gene explorers + mutations
    pops: dict[str, list[AIGenome]] = {}
    for cat in ALL_CATEGORIES:
        saved = _genome_from_saved(cat, f"{cat}_r{round_num}_saved")
        default_g = _default_genome(cat, f"{cat}_r{round_num}_default")
        members: list[AIGenome] = []
        if saved is not None:
            members.append(saved)
        base_parent = saved if saved is not None else default_g
        for exp_g in _make_novel_gene_explorers(cat, base_parent, round_num, rng):
            if len(members) < pop_size - 1:
                members.append(exp_g)
        if saved is None or len(members) < pop_size - 1:
            members.append(default_g)
        while len(members) < pop_size:
            members.append(
                _mutate_ai_genome(base_parent, f"{cat}_r{round_num}_init{len(members)}", rng, sigma=0.22)
            )
        pops[cat] = members[:pop_size]

    champions: dict[str, AIGenome] = {cat: copy.deepcopy(pops[cat][0]) for cat in ALL_CATEGORIES}
    history: list[dict[str, Any]] = []
    total_games = 0
    human_cps = [cp.to_dict() for cp in load_partial_replay_checkpoints(target_turns=(2, 3), max_checkpoints=12)]
    align_cache: dict[str, float] = {}

    def log(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    log(
        f"[AI Round {round_num}] Starting {generations} gens × {len(ALL_CATEGORIES)} models "
        f"(pop={pop_size}/model, CRN=paired, squads={len(squads)}, human_cps={len(human_cps)}, sw={search_width}, workers={workers})"
    )

    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        for gen in range(generations):
            t_gen = time.perf_counter()
            tasks: list[dict[str, Any]] = []
            align_tasks: list[dict[str, Any]] = []
            terrain_a = OBJECTIVE_MIXES[(gen * 2) % len(OBJECTIVE_MIXES)]
            terrain_b = OBJECTIVE_MIXES[(gen * 2 + 1) % len(OBJECTIVE_MIXES)]
            # Shared CRN matchup for the entire generation so every candidate in
            # a population is compared on identical seeds, squads, and terrains!
            sq_gen_a = list(squads[gen % len(squads)])
            sq_gen_b = list(squads[(gen + 1) % len(squads)])
            gen_seed = seed * 10000 + round_num * 1000 + gen * 73

            # Snapshot current top representative per category for other-play
            reps = {cat: pops[cat][0] for cat in ALL_CATEGORIES}

            for cat in ALL_CATEGORIES:
                other_cats = [c for c in ALL_CATEGORIES if c != cat]
                other_cat = other_cats[gen % len(other_cats)]
                other_rep = reps[other_cat]
                anchor_opp = {"kind": "duelist"} if (gen % 3 == 2) else {"kind": "baseline"}

                for idx, g in enumerate(pops[cat]):
                    g_spec = g.to_side_spec(fast_mc=True)
                    if g.genome_id not in align_cache:
                        align_tasks.append({
                            "tag": g.genome_id,
                            "spec": g_spec,
                            "search_width": search_width,
                            "max_examples": 40,
                            "seed": seed + round_num * 31,
                        })

                    # Mirrored paired CRN anchor games: BOTH seats on IDENTICAL
                    # (decks0, decks1, terrain, seed) so seat-0 and squad
                    # advantages cancel out to exact zero!
                    tasks.append({
                        "tag": ("base", cat, idx, 0),
                        "side0": g_spec, "side1": anchor_opp,
                        "decks0": sq_gen_a, "decks1": sq_gen_b,
                        "terrain": terrain_a, "seed": gen_seed + 1,
                        "search_width": search_width, "diagnostics": True,
                    })
                    tasks.append({
                        "tag": ("base", cat, idx, 1),
                        "side0": anchor_opp, "side1": g_spec,
                        "decks0": sq_gen_a, "decks1": sq_gen_b,
                        "terrain": terrain_a, "seed": gen_seed + 1,
                        "search_width": search_width, "diagnostics": True,
                    })

                    # Shared-seed other-category game (alternating seat by gen)
                    opp_spec = other_rep.to_side_spec(fast_mc=True)
                    if gen % 2 == 0:
                        tasks.append({
                            "tag": ("other", cat, idx, 0),
                            "side0": g_spec, "side1": opp_spec,
                            "decks0": sq_gen_a, "decks1": sq_gen_b,
                            "terrain": terrain_b, "seed": gen_seed + 3,
                            "search_width": search_width, "diagnostics": True,
                        })
                    else:
                        tasks.append({
                            "tag": ("other", cat, idx, 1),
                            "side0": opp_spec, "side1": g_spec,
                            "decks0": sq_gen_b, "decks1": sq_gen_a,
                            "terrain": terrain_a, "seed": gen_seed + 3,
                            "search_width": search_width, "diagnostics": True,
                        })

                # Intra-category self-play pairing
                perm = list(range(pop_size))
                rng.shuffle(perm)
                for p_i in range(0, len(perm) - 1, 2):
                    i0, i1 = perm[p_i], perm[p_i + 1]
                    tasks.append({
                        "tag": ("self", cat, i0, i1),
                        "side0": pops[cat][i0].to_side_spec(fast_mc=True),
                        "side1": pops[cat][i1].to_side_spec(fast_mc=True),
                        "decks0": sq_gen_a, "decks1": sq_gen_b,
                        "terrain": terrain_a if p_i % 4 == 0 else terrain_b,
                        "seed": gen_seed + 50 + p_i,
                        "search_width": search_width, "diagnostics": True,
                    })

            if align_tasks:
                for ares in ex.map(_eval_alignment_worker, align_tasks):
                    align_cache[str(ares["tag"])] = float(ares["result"].get("alignment", 0.5))

            results = list(ex.map(_eval_game_worker, tasks))
            total_games += len(results)

            # Aggregate per-candidate metrics + bounded failure-mode shaping
            acc: dict[tuple[str, int], dict[str, list[float]]] = {
                (cat, i): {"base": [], "other": [], "self": [], "vp": [], "diag": []}
                for cat in ALL_CATEGORIES for i in range(pop_size)
            }
            for res in results:
                tag = res["tag"]
                vp0, vp1 = res["vp"]
                diags = res.get("diag", ({}, {}))
                kind_t = tag[0]
                if kind_t in ("base", "other"):
                    _, cat, idx, seat = tag
                    my_vp = vp0 if seat == 0 else vp1
                    op_vp = vp1 if seat == 0 else vp0
                    acc[(cat, idx)][kind_t].append(_match_utility(my_vp, op_vp))
                    acc[(cat, idx)]["vp"].append(float(my_vp - op_vp))
                    acc[(cat, idx)]["diag"].append(_behavioral_shaping(diags[seat]))
                elif kind_t == "self":
                    _, cat, idx0, idx1 = tag
                    acc[(cat, idx0)]["self"].append(_match_utility(vp0, vp1))
                    acc[(cat, idx0)]["vp"].append(float(vp0 - vp1))
                    acc[(cat, idx0)]["diag"].append(_behavioral_shaping(diags[0]))
                    acc[(cat, idx1)]["self"].append(_match_utility(vp1, vp0))
                    acc[(cat, idx1)]["vp"].append(float(vp1 - vp0))
                    acc[(cat, idx1)]["diag"].append(_behavioral_shaping(diags[1]))

            gen_summary: dict[str, Any] = {"gen": gen + 1, "categories": {}}
            for cat in ALL_CATEGORIES:
                for idx, g in enumerate(pops[cat]):
                    b = acc[(cat, idx)]
                    bs = statistics.fmean(b["base"]) if b["base"] else 0.5
                    os_ = statistics.fmean(b["other"]) if b["other"] else 0.5
                    ss = statistics.fmean(b["self"]) if b["self"] else 0.5
                    ds = statistics.fmean(b["diag"]) if b["diag"] else 0.0
                    ha = align_cache.get(g.genome_id, 0.5)
                    g.baseline_score = bs
                    g.other_score = os_
                    g.self_score = ss
                    g.vp_margin = statistics.fmean(b["vp"]) if b["vp"] else 0.0
                    # CRN human-anchored + failure-mode-shaped fitness
                    new_fit = 0.36 * bs + 0.28 * os_ + 0.22 * ss + 0.14 * ha + ds
                    g.fitness = (0.50 * g.fitness + 0.50 * new_fit) if g.fitness > 0.0 else new_fit

                pops[cat].sort(key=lambda x: x.fitness, reverse=True)
                best = pops[cat][0]
                if best.fitness >= champions[cat].fitness:
                    champions[cat] = copy.deepcopy(best)

                gen_summary["categories"][cat] = {
                    "bestId": best.genome_id,
                    "fitness": round(best.fitness, 4),
                    "base": round(best.baseline_score, 3),
                    "other": round(best.other_score, 3),
                    "humanAlign": round(align_cache.get(best.genome_id, 0.5), 3),
                    "vp": round(best.vp_margin, 2),
                }

                # Elitism (top 2) + crossover & mutation for bottom slots
                if gen + 1 < generations:
                    elites = pops[cat][:2]
                    next_pop = list(elites)
                    sigma = max(0.06, 0.16 * (1.0 - 0.65 * (gen / max(1, generations))))
                    while len(next_pop) < pop_size:
                        if rng.random() < 0.45 and len(elites) >= 2:
                            child = _crossover_ai_genomes(elites[0], elites[1], f"{cat}_r{round_num}_g{gen+1}_{len(next_pop)}", rng)
                            child = _mutate_ai_genome(child, child.genome_id, rng, sigma=sigma * 0.8)
                        else:
                            parent = elites[0] if rng.random() < 0.7 else elites[-1]
                            child = _mutate_ai_genome(parent, f"{cat}_r{round_num}_g{gen+1}_{len(next_pop)}", rng, sigma=sigma)
                        next_pop.append(child)
                    pops[cat] = next_pop

            history.append(gen_summary)
            if (gen + 1) % 10 == 0 or gen == 0 or gen + 1 == generations:
                parts = " | ".join(
                    f"{c[:4]}:{gen_summary['categories'][c]['fitness']:.3f}(vp{gen_summary['categories'][c]['vp']:+.2f},ha{gen_summary['categories'][c]['humanAlign']:.2f})"
                    for c in ALL_CATEGORIES
                )
                log(f"  gen {gen+1:2d}/{generations} ({time.perf_counter()-t_gen:.1f}s): {parts}")

        # Finalist playoff: 24 paired fresh-seed games (8 baseline, 6 duelist,
        # 10 Hall-of-Fame cross-model champions) + 12 human partial replays
        # (including all exact Dec 2026 checkpoints) + 120-sample human alignment,
        # with champion hysteresis so noisy spikes never regress a proven champion.
        log(f"[AI Round {round_num}] Running 24-game Hall-of-Fame + 12-checkpoint human partial-replay finalist playoff...")
        playoff_tasks: list[dict[str, Any]] = []
        pr_tasks: list[dict[str, Any]] = []
        po_align_tasks: list[dict[str, Any]] = []
        finalists_by_cat: dict[str, list[AIGenome]] = {}
        for cat in ALL_CATEGORIES:
            cands: list[AIGenome] = []
            seen_ids: set[str] = set()
            for cand in (pops[cat][0], champions[cat], pops[cat][1] if len(pops[cat]) > 1 else None):
                if cand is not None and cand.genome_id not in seen_ids:
                    cands.append(cand)
                    seen_ids.add(cand.genome_id)
            pre = _genome_from_saved(cat, f"{cat}_pre")
            if pre is not None:
                cands.append(pre)
            cands.append(_default_genome(cat, f"{cat}_default"))
            finalists_by_cat[cat] = cands
            hof_opps = _hof_side_specs(cat)
            for f_idx, cand in enumerate(cands):
                spec = cand.to_side_spec(fast_mc=False)
                po_align_tasks.append({
                    "tag": (cat, f_idx),
                    "spec": spec,
                    "search_width": 24,
                    "max_examples": 120,
                    "seed": seed + round_num * 97,
                })
                for g_i in range(24):
                    pair_i = g_i // 2
                    sq_a = list(squads[pair_i % len(squads)])
                    sq_b = list(squads[(pair_i + 1) % len(squads)])
                    ter = OBJECTIVE_MIXES[pair_i % len(OBJECTIVE_MIXES)]
                    pseed = seed * 99991 + round_num * 3000 + pair_i * 13
                    if pair_i < 4:
                        opp_spec = {"kind": "baseline"}
                    elif pair_i < 7:
                        opp_spec = {"kind": "duelist"}
                    elif hof_opps:
                        opp_spec = hof_opps[(pair_i - 7) % len(hof_opps)]
                    else:
                        opp_spec = {"kind": "duelist"}
                    if g_i % 2 == 0:
                        playoff_tasks.append({
                            "tag": (cat, f_idx, 0),
                            "side0": spec, "side1": opp_spec,
                            "decks0": sq_a, "decks1": sq_b,
                            "terrain": ter, "seed": pseed,
                            "search_width": 24, "diagnostics": True,
                        })
                    else:
                        playoff_tasks.append({
                            "tag": (cat, f_idx, 1),
                            "side0": opp_spec, "side1": spec,
                            "decks0": sq_a, "decks1": sq_b,
                            "terrain": ter, "seed": pseed,
                            "search_width": 24, "diagnostics": True,
                        })
                # 12 partial-replay checks from saved human mid-game checkpoints
                for cp_i, cp in enumerate(human_cps[:12]):
                    cand_seat = cp["ai_seat"] if cp_i % 2 == 0 else cp["human_seat"]
                    opp_spec = {"kind": "duelist"} if cand_seat == cp["ai_seat"] else {"kind": "baseline"}
                    pr_tasks.append({
                        "tag": (cat, f_idx, cand_seat),
                        "checkpoint": cp,
                        "cand_seat": cand_seat,
                        "cand_spec": spec,
                        "opp_spec": opp_spec,
                        "search_width": 24,
                        "seed": seed * 4441 + round_num * 100 + cp_i,
                    })

        po_res = list(ex.map(_eval_game_worker, playoff_tasks))
        pr_res = list(ex.map(_eval_partial_replay_worker, pr_tasks)) if pr_tasks else []
        po_align_res = {
            r["tag"]: float(r["result"].get("alignment", 0.5))
            for r in ex.map(_eval_alignment_worker, po_align_tasks)
        }
        total_games += len(po_res) + len(pr_res)
        saved_paths: dict[str, str] = {}
        final_champs: dict[str, Any] = {}
        for cat in ALL_CATEGORIES:
            scored_cands: list[tuple[float, float, float, float, float, AIGenome]] = []
            pre_score: Optional[float] = None
            for f_idx, cand in enumerate(finalists_by_cat[cat]):
                sub = [r for r in po_res if r["tag"][0] == cat and r["tag"][1] == f_idx]
                utils, vps, d_sh = [], [], []
                for r in sub:
                    s = r["tag"][2]
                    my_vp, op_vp = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
                    utils.append(_match_utility(my_vp, op_vp))
                    vps.append(my_vp - op_vp)
                    d_sh.append(_behavioral_shaping(r.get("diag", ({}, {}))[s]))
                po_u = statistics.fmean(utils) if utils else 0.5
                po_vp = statistics.fmean(vps) if vps else 0.0
                po_diag = statistics.fmean(d_sh) if d_sh else 0.0

                pr_sub = [r for r in pr_res if r["tag"][0] == cat and r["tag"][1] == f_idx]
                pr_utils = []
                for r in pr_sub:
                    s = r["cand_seat"]
                    mv, ov = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
                    pr_utils.append(_match_utility(mv, ov))
                pr_u = statistics.fmean(pr_utils) if pr_utils else po_u
                ha = po_align_res.get((cat, f_idx), 0.5)
                combined = 0.55 * po_u + 0.30 * pr_u + 0.15 * ha + 0.5 * po_diag
                if cand.genome_id == f"{cat}_pre":
                    pre_score = combined
                scored_cands.append((combined, po_u, po_vp, pr_u, ha, cand))

            # Apply champion hysteresis so noise never displaces a proven incumbent
            best_row = max(scored_cands, key=lambda row: row[0])
            if pre_score is not None:
                pre_row = next((r for r in scored_cands if r[5].genome_id == f"{cat}_pre"), None)
                if pre_row is not None and best_row[5].genome_id != f"{cat}_pre":
                    margin_needed = 0.025 if best_row[5].genome_id.endswith("_default") else 0.008
                    if best_row[0] < pre_score + margin_needed:
                        best_row = pre_row

            _, po_u, po_vp, best_pr_u, best_ha, best_cand = best_row
            best_cand.baseline_score = po_u
            best_cand.vp_margin = po_vp
            champions[cat] = best_cand
            payload = best_cand.export_saved_payload(round_num, round_num * generations)
            payload["meta"]["partialReplayScore"] = round(best_pr_u, 4)
            payload["meta"]["humanAlignment"] = round(best_ha, 4)
            p = save_model_params(cat, payload, version=round_num)
            _record_hall_of_fame(cat, payload)
            saved_paths[cat] = str(p)
            final_champs[cat] = payload
            log(
                f"  -> {cat:17s} winner={best_cand.genome_id} "
                f"playoff={best_cand.baseline_score:.3f} vp={best_cand.vp_margin:+.2f} "
                f"partialReplay={best_pr_u:.3f} humanAlign={best_ha:.3f}"
            )

    elapsed = time.perf_counter() - t0
    report = {
        "schema": "netframe.meta-ai-round/1",
        "round": round_num,
        "generations": generations,
        "totalGames": total_games,
        "elapsedSeconds": round(elapsed, 2),
        "savedPaths": saved_paths,
        "champions": final_champs,
        "history": history,
    }
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"round_{round_num:02d}_ai.json"
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    log(f"[AI Round {round_num}] Completed in {elapsed:.1f}s ({total_games} games) -> {out_path}")
    return report


# ---------------------------------------------------------------------------
# Deck Round (50 generations evolving decks across ALL 4 AI models!)
# ---------------------------------------------------------------------------

def _load_shipped_units(
    pools: Mapping[str, Any],
    catalogue: Mapping[str, Any],
    rng: random.Random,
) -> dict[str, UnitGenome]:
    """Load shipped human-crafted decks (`decks/deck_*_<slug>.csv`) as strong seed units."""
    shipped_by_slug: dict[str, str] = {}
    for p in sorted(cardlib.DECK_DIR.glob("deck_*.csv")):
        stem = p.stem
        if stem.startswith("deck_terrain_") or stem.startswith("deck_objective_"):
            continue
        parts = stem.split("_")
        if len(parts) >= 3:
            shipped_by_slug[parts[-1].lower()] = stem
    units: dict[str, UnitGenome] = {}
    for fname, pool in sorted(pools.items()):
        slug = _frame_slug(fname).lower()
        deck_name = shipped_by_slug.get(slug)
        cards_list: Optional[list[str]] = None
        hand_list: Optional[list[str]] = None
        if deck_name:
            try:
                loaded_cards, loaded_hand = cardlib.load_deck(deck_name, catalogue)
                if loaded_cards:
                    cards_list = list(loaded_cards)
                    hand_list = list(loaded_hand) if loaded_hand else repair_opening_hand(cards_list, [], rng)
            except Exception:
                cards_list = None
        if cards_list is None:
            cards_list, hand_list = build_random_deck(pool, catalogue, rng)
        units[fname] = UnitGenome(
            frame=fname,
            cards=cards_list,
            opening_hand=hand_list or repair_opening_hand(cards_list, [], rng),
            role="balanced",
            frame_params={},
        )
    return units


def _load_current_ga_units(
    pools: Mapping[str, Any],
    catalogue: Mapping[str, Any],
    rng: random.Random,
) -> dict[str, UnitGenome]:
    """Load existing `decks/ga/ga_*.csv` decks as warm-start UnitGenomes."""
    units: dict[str, UnitGenome] = {}
    for fname, pool in sorted(pools.items()):
        slug = _frame_slug(fname)
        csv_path = cardlib.GA_DECK_DIR / f"ga_{slug}.csv"
        cards_list: Optional[list[str]] = None
        hand_list: Optional[list[str]] = None
        if csv_path.is_file():
            try:
                loaded_cards, loaded_hand = cardlib.load_deck(f"{cardlib.GA_DECK_PREFIX}ga_{slug}", catalogue)
                if loaded_cards:
                    cards_list = list(loaded_cards)
                    hand_list = list(loaded_hand) if loaded_hand else repair_opening_hand(cards_list, [], rng)
            except Exception:
                cards_list = None
        if cards_list is None:
            cards_list, hand_list = build_random_deck(pool, catalogue, rng)
        units[fname] = UnitGenome(
            frame=fname,
            cards=cards_list,
            opening_hand=hand_list or repair_opening_hand(cards_list, [], rng),
            role="balanced",
            frame_params={},
        )
    return units


def run_deck_round(
    *,
    round_num: int,
    generations: int = 50,
    pop_size: int = 8,
    frames_per_side: int = 3,
    workers: int = 14,
    search_width: int = 18,
    seed: int = 200,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run one 50-generation deck-evolution round evaluated across all 4 AI models."""
    t0 = time.perf_counter()
    rng = random.Random(seed + round_num * 1337)
    catalogue = load_cards()
    frames = load_frames()
    pools = build_frame_pools(frames, catalogue)
    frame_names = sorted(pools.keys())
    anchors = _load_winning_human_squads(frames_per_side)

    # Load frozen AI champions from the preceding AI round so decks must win
    # across ALL 4 AI models (Heuristic, Goal-Oriented, MC, MC-Goal).
    model_specs: list[dict[str, Any]] = []
    for cat in ALL_CATEGORIES:
        g = _genome_from_saved(cat, f"{cat}_frozen") or _default_genome(cat, f"{cat}_frozen")
        model_specs.append(g.to_side_spec(fast_mc=True))

    # Build initial deck squad population seeded from BOTH shipped human-crafted decks
    # and current GA decks (+ mutations) so Deck GA evolves upward from strong builds!
    base_units = _load_current_ga_units(pools, catalogue, rng)
    shipped_units = _load_shipped_units(pools, catalogue, rng)

    @dataclass
    class DeckSquad:
        id: str
        units: list[UnitGenome]
        fitness: float = 0.0
        anchor_vp: float = 0.0
        self_vp: float = 0.0
        games: int = 0

        def unit_dicts(self) -> list[dict[str, Any]]:
            return [{"frame": u.frame, "cards": list(u.cards), "openingHand": list(u.opening_hand)} for u in self.units]

    population: list[DeckSquad] = []
    # Cover all 12 frames evenly: half seeded from shipped human decks, half from GA decks + mutations
    for p_idx in range(pop_size):
        chosen_frames: list[str] = []
        for s_i in range(frames_per_side):
            chosen_frames.append(frame_names[(p_idx * frames_per_side + s_i) % len(frame_names)])
        units: list[UnitGenome] = []
        for fn in chosen_frames:
            src_map = shipped_units if (p_idx % 2 == 0) else base_units
            u = src_map[fn].clone()
            if p_idx >= 4:
                nc, nh = mutate_deck(u.cards, u.opening_hand, pools[fn], catalogue, rng)
                u.cards, u.opening_hand = nc, nh
            units.append(u)
        population.append(DeckSquad(id=f"ds_r{round_num}_init{p_idx}", units=units))

    frame_archive: dict[str, tuple[float, UnitGenome]] = {
        fn: (-99.0, u.clone()) for fn, u in base_units.items()
    }
    # Cumulative cross-generation stats per (frame, deck_sig) to prevent 1-game lucky spikes!
    cum_unit_scores: dict[tuple[str, str], list[float]] = {}
    cum_unit_objs: dict[tuple[str, str], UnitGenome] = {}
    history: list[dict[str, Any]] = []
    total_games = 0

    def log(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    log(
        f"[Deck Round {round_num}] Starting {generations} gens (pop={pop_size}, "
        f"{frames_per_side}v{frames_per_side}, mirror-matched across all 4 AI models, workers={workers})"
    )

    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        for gen in range(generations):
            t_gen = time.perf_counter()
            # Mirror match: BOTH sides use the EXACT same AI model in a game so
            # deck fitness measures deck quality, never AI-model asymmetry!
            ai_spec = model_specs[gen % len(model_specs)]
            ter_a = OBJECTIVE_MIXES[(gen * 2) % len(OBJECTIVE_MIXES)]
            ter_b = OBJECTIVE_MIXES[(gen * 2 + 1) % len(OBJECTIVE_MIXES)]

            tasks: list[dict[str, Any]] = []
            # Paired CRN anchor games: every squad in generation `gen` faces the
            # exact same anchor squad, terrain, and RNG seed (swapped seats) so
            # deck selection is not drowned out by seed/matchup variance.
            gen_anch = list(anchors[gen % len(anchors)])
            gen_bseed = seed * 10000 + round_num * 2000 + gen * 89
            for idx, sq in enumerate(population):
                ud = sq.unit_dicts()
                tasks.append({
                    "tag": ("anchor", idx, 0),
                    "side0": ai_spec, "side1": ai_spec,
                    "decks0": ud, "decks1": gen_anch,
                    "terrain": ter_a, "seed": gen_bseed + 1, "search_width": search_width,
                })
                tasks.append({
                    "tag": ("anchor", idx, 1),
                    "side0": ai_spec, "side1": ai_spec,
                    "decks0": gen_anch, "decks1": ud,
                    "terrain": ter_b, "seed": gen_bseed + 2, "search_width": search_width,
                })
            dperm = list(range(pop_size))
            rng.shuffle(dperm)
            for p_i in range(0, len(dperm) - 1, 2):
                i0, i1 = dperm[p_i], dperm[p_i + 1]
                tasks.append({
                    "tag": ("self", i0, i1),
                    "side0": ai_spec, "side1": ai_spec,
                    "decks0": population[i0].unit_dicts(), "decks1": population[i1].unit_dicts(),
                    "terrain": ter_a if p_i % 4 == 0 else ter_b,
                    "seed": seed * 10000 + round_num * 2000 + gen * 89 + 50 + p_i,
                    "search_width": search_width,
                })

            results = list(ex.map(_eval_game_worker, tasks))
            total_games += len(results)

            acc: dict[int, dict[str, list[float]]] = {
                i: {"a_u": [], "a_vp": [], "s_u": [], "s_vp": []} for i in range(pop_size)
            }
            unit_scores: dict[str, list[tuple[float, UnitGenome]]] = {}
            for res in results:
                tag = res["tag"]
                vp0, vp1 = res["vp"]
                if tag[0] == "anchor":
                    _, idx, seat = tag
                    mv, ov = (vp0, vp1) if seat == 0 else (vp1, vp0)
                    u = _match_utility(mv, ov)
                    acc[idx]["a_u"].append(u)
                    acc[idx]["a_vp"].append(float(mv - ov))
                    for unit in population[idx].units:
                        unit_scores.setdefault(unit.frame, []).append((float(mv - ov) + 2.0 * (u - 0.5), unit))
                else:
                    _, i0, i1 = tag
                    u0, u1 = _match_utility(vp0, vp1), _match_utility(vp1, vp0)
                    acc[i0]["s_u"].append(u0)
                    acc[i0]["s_vp"].append(float(vp0 - vp1))
                    acc[i1]["s_u"].append(u1)
                    acc[i1]["s_vp"].append(float(vp1 - vp0))
                    for unit in population[i0].units:
                        unit_scores.setdefault(unit.frame, []).append((0.7 * (vp0 - vp1) + 1.5 * (u0 - 0.5), unit))
                    for unit in population[i1].units:
                        unit_scores.setdefault(unit.frame, []).append((0.7 * (vp1 - vp0) + 1.5 * (u1 - 0.5), unit))

            # Update per-frame best deck archive using cumulative multi-gen shrinkage
            # so a 1-game lucky spike can never poison the archive!
            for fn, entries in unit_scores.items():
                for sc_val, u in entries:
                    sig = "|".join(sorted(u.cards)) + "::" + "|".join(sorted(u.opening_hand))
                    ckey = (fn, sig)
                    bucket = cum_unit_scores.setdefault(ckey, [])
                    bucket.append(sc_val)
                    if len(bucket) > 30:
                        del bucket[:-30]
                    cum_unit_objs[ckey] = u.clone()
                # Recompute best archived build for `fn` across all seen builds
                best_fn_score = -99.0
                best_fn_unit = base_units[fn]
                for (f_k, sig_k), vals in cum_unit_scores.items():
                    if f_k != fn or len(vals) < 4:
                        continue
                    shrunk = statistics.fmean(vals) * (len(vals) / (len(vals) + 4.0))
                    if shrunk > best_fn_score:
                        best_fn_score = shrunk
                        best_fn_unit = cum_unit_objs[(f_k, sig_k)]
                if best_fn_score > -90.0:
                    frame_archive[fn] = (best_fn_score, best_fn_unit.clone())

            for idx, sq in enumerate(population):
                a_u = statistics.fmean(acc[idx]["a_u"]) if acc[idx]["a_u"] else 0.5
                s_u = statistics.fmean(acc[idx]["s_u"]) if acc[idx]["s_u"] else 0.5
                new_fit = 0.60 * a_u + 0.40 * s_u
                sq.anchor_vp = statistics.fmean(acc[idx]["a_vp"]) if acc[idx]["a_vp"] else 0.0
                sq.self_vp = statistics.fmean(acc[idx]["s_vp"]) if acc[idx]["s_vp"] else 0.0
                sq.fitness = (0.35 * sq.fitness + 0.65 * new_fit) if sq.games > 0 else new_fit
                sq.games += len(acc[idx]["a_u"]) + len(acc[idx]["s_u"])

            population.sort(key=lambda s: s.fitness, reverse=True)
            best = population[0]
            history.append({
                "gen": gen + 1,
                "model": ai_spec["kind"],
                "bestId": best.id,
                "fitness": round(best.fitness, 4),
                "anchorVp": round(best.anchor_vp, 2),
                "meanAnchorVp": round(statistics.fmean(s.anchor_vp for s in population), 2),
            })

            if (gen + 1) % 10 == 0 or gen == 0 or gen + 1 == generations:
                log(
                    f"  gen {gen+1:2d}/{generations} ({time.perf_counter()-t_gen:.1f}s, {ai_spec['kind'][:6]}): "
                    f"best={best.fitness:.3f} anchVP={best.anchor_vp:+.2f} meanAnchVP={history[-1]['meanAnchorVp']:+.2f}"
                )

            if gen + 1 < generations:
                elites = population[:3]
                next_pop = list(elites)
                while len(next_pop) < pop_size:
                    pa = rng.choice(elites)
                    pb = rng.choice(population[: min(5, pop_size)])
                    new_units: list[UnitGenome] = []
                    used_f: set[str] = set()
                    for u_i in range(frames_per_side):
                        src = pa.units[u_i] if rng.random() < 0.65 else pb.units[u_i]
                        fn = src.frame
                        # Occasionally rotate in an underrepresented frame so all 12 frames evolve!
                        if rng.random() < 0.18 or fn in used_f:
                            alts = [f for f in frame_names if f not in used_f]
                            fn = rng.choice(alts) if alts else fn
                            src = frame_archive[fn][1]
                        used_f.add(fn)
                        # Crossover with archive or mutate deck + opening hand
                        if rng.random() < 0.40 and fn in frame_archive:
                            cc, ch = crossover_decks(
                                src.cards, src.opening_hand,
                                frame_archive[fn][1].cards, frame_archive[fn][1].opening_hand,
                                pools[fn], catalogue, rng,
                            )
                        else:
                            cc, ch = list(src.cards), list(src.opening_hand)
                        if rng.random() < 0.85:
                            cc, ch = mutate_deck(cc, ch, pools[fn], catalogue, rng)
                            # Curb Basic-card bloat (Basic_Kick / Basic_Punch) by preferring real
                            # faction boosters, drones, pilots, or frame cards when basics exceed 2.
                            basics_idx = [
                                bi for bi, ck in enumerate(cc)
                                if ck in ("Basic_Kick", "Basic_Punch")
                            ]
                            if len(basics_idx) >= 1 and rng.random() < 0.65:
                                repl_pool = list(pools[fn].boosters) + list(pools[fn].frame_cards)
                                if repl_pool:
                                    rep = rng.choice(repl_pool).key
                                    if cc.count(rep) < 2:
                                        cc[rng.choice(basics_idx)] = rep
                                        ch = repair_opening_hand(cc, ch, rng)
                        new_units.append(UnitGenome(frame=fn, cards=cc, opening_hand=ch, role="balanced", frame_params={}))
                    next_pop.append(DeckSquad(id=f"ds_r{round_num}_g{gen+1}_{len(next_pop)}", units=new_units))
                population = next_pop

        # Held-out per-group 3-way mirror gate: for each 3-frame group, run a
        # round-robin across (new GA, old GA, shipped human decks for the EXACT
        # same 3 frames) across all 4 AI models & terrains (12 games/group:
        # 4 new vs old, 4 new vs shipped, 4 old vs shipped). Pick the highest-
        # scoring build so GA decks strictly climb above shipped human decks and
        # can never drift downward by beating only a weak prior GA build.
        gate_tasks: list[dict[str, Any]] = []
        groups = [
            frame_names[i : i + frames_per_side]
            for i in range(0, len(frame_names) - frames_per_side + 1, frames_per_side)
        ]
        new_squads_3 = [
            [{"frame": fn, "cards": list(frame_archive[fn][1].cards), "openingHand": list(frame_archive[fn][1].opening_hand)}
             for fn in grp]
            for grp in groups
        ]
        old_squads_3 = [
            [{"frame": fn, "cards": list(base_units[fn].cards), "openingHand": list(base_units[fn].opening_hand)}
             for fn in grp]
            for grp in groups
        ]
        shipped_squads_3 = [
            [{"frame": fn, "cards": list(shipped_units[fn].cards), "openingHand": list(shipped_units[fn].opening_hand)}
             for fn in grp]
            for grp in groups
        ]
        cand_map_by_grp = [
            {"new": new_squads_3[i], "old": old_squads_3[i], "shipped": shipped_squads_3[i]}
            for i in range(len(groups))
        ]
        pairings = (("new", "old"), ("new", "shipped"), ("old", "shipped"))
        for grp_idx in range(len(groups)):
            for p_idx, (a_lbl, b_lbl) in enumerate(pairings):
                for g_i in range(4):
                    m_spec = model_specs[(grp_idx + p_idx + g_i) % len(model_specs)]
                    ter = OBJECTIVE_MIXES[(p_idx + g_i) % len(OBJECTIVE_MIXES)]
                    gseed = seed * 77773 + round_num * 500 + grp_idx * 31 + p_idx * 11 + g_i
                    sq_a = cand_map_by_grp[grp_idx][a_lbl]
                    sq_b = cand_map_by_grp[grp_idx][b_lbl]
                    if g_i % 2 == 0:
                        gate_tasks.append({
                            "tag": ("gate", grp_idx, a_lbl, b_lbl), "side0": m_spec, "side1": m_spec,
                            "decks0": sq_a, "decks1": sq_b,
                            "terrain": ter, "seed": gseed, "search_width": 20,
                        })
                    else:
                        gate_tasks.append({
                            "tag": ("gate", grp_idx, b_lbl, a_lbl), "side0": m_spec, "side1": m_spec,
                            "decks0": sq_b, "decks1": sq_a,
                            "terrain": ter, "seed": gseed, "search_width": 20,
                        })
        gate_res = list(ex.map(_eval_game_worker, gate_tasks))
        total_games += len(gate_res)
        chosen_source: dict[str, str] = {}
        for grp_idx, grp in enumerate(groups):
            sub = [r for r in gate_res if r["tag"][1] == grp_idx]
            scores_u: dict[str, list[float]] = {"new": [], "old": [], "shipped": []}
            scores_vp: dict[str, list[float]] = {"new": [], "old": [], "shipped": []}
            for r in sub:
                _, _, l0, l1 = r["tag"]
                v0, v1 = r["vp"]
                scores_u[l0].append(_match_utility(v0, v1))
                scores_vp[l0].append(float(v0 - v1))
                scores_u[l1].append(_match_utility(v1, v0))
                scores_vp[l1].append(float(v1 - v0))
            u_new = statistics.fmean(scores_u["new"]) if scores_u["new"] else 0.5
            u_old = statistics.fmean(scores_u["old"]) if scores_u["old"] else 0.5
            u_shp = statistics.fmean(scores_u["shipped"]) if scores_u["shipped"] else 0.5
            vp_new = statistics.fmean(scores_vp["new"]) if scores_vp["new"] else 0.0
            vp_old = statistics.fmean(scores_vp["old"]) if scores_vp["old"] else 0.0
            vp_shp = statistics.fmean(scores_vp["shipped"]) if scores_vp["shipped"] else 0.0
            # Require strict/clear win to replace old; adopt shipped if shipped clearly beats both
            if u_new >= max(u_old, u_shp) and u_new >= 0.50:
                winner = "new"
            elif u_shp > u_old + 0.04:
                winner = "shipped"
            else:
                winner = "old"
            for fn in grp:
                chosen_source[fn] = winner
            log(
                f"  [Deck Gate grp {grp_idx} {grp}]: new={u_new:.3f}({vp_new:+.2f}) "
                f"old={u_old:.3f}({vp_old:+.2f}) ship={u_shp:.3f}({vp_shp:+.2f}) -> {winner.upper()}"
            )

        cardlib.GA_DECK_DIR.mkdir(parents=True, exist_ok=True)
        updated_frames: dict[str, Any] = {}
        card_freq: Counter[str] = Counter()
        type_freq: Counter[str] = Counter()
        for fn in frame_names:
            src_kind = chosen_source.get(fn, "old")
            if src_kind == "new":
                sc_val, unit = frame_archive[fn]
            elif src_kind == "shipped":
                sc_val, unit = 0.0, shipped_units[fn]
            else:
                sc_val, unit = 0.0, base_units[fn]
            slug = _frame_slug(fn)
            if src_kind in ("new", "shipped"):
                csv_path = cardlib.GA_DECK_DIR / f"ga_{slug}.csv"
                csv_path.write_text(cardlib.format_deck_csv(unit.cards, unit.opening_hand), encoding="utf-8")
            for k in unit.cards:
                card_freq[k] += 1
                c = catalogue.get(k)
                if c:
                    type_freq[c.card_type] += 1
            updated_frames[fn] = {
                "archiveScore": round(sc_val, 3),
                "deck": f"ga:ga_{slug}",
                "openingHand": list(unit.opening_hand),
                "cards": list(unit.cards),
            }

    elapsed = time.perf_counter() - t0
    report = {
        "schema": "netframe.meta-deck-round/1",
        "round": round_num,
        "generations": generations,
        "totalGames": total_games,
        "elapsedSeconds": round(elapsed, 2),
        "championSquad": [u.frame for u in population[0].units],
        "championFitness": round(population[0].fitness, 4),
        "cardTypeMix": dict(type_freq),
        "topCards": card_freq.most_common(20),
        "frames": updated_frames,
        "history": history,
    }
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = REPORTS_DIR / f"round_{round_num:02d}_deck.json"
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    log(f"[Deck Round {round_num}] Completed in {elapsed:.1f}s ({total_games} games) -> {out_path}")
    return report


# ---------------------------------------------------------------------------
# Manual Error-Analysis Audit Harness (run after every round!)
# ---------------------------------------------------------------------------

def _summarize_model_games(sub: Sequence[Mapping[str, Any]], seat_fn) -> dict[str, Any]:
    wins = vps = kills = obj_vps = survs = 0.0
    blocks = blocks_disc = blocks_kept = no_targs = resolves = 0.0
    pilots = drones = frames_c = econ = dmg = 0.0
    sb_wasted = sb_broken = feint_tok = reloads = 0.0
    whiff_counter: Counter[str] = Counter()
    worst_losses: list[dict[str, Any]] = []
    for r in sub:
        s = seat_fn(r)
        my_vp, op_vp = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
        wins += 1.0 if my_vp > op_vp else (0.5 if my_vp == op_vp else 0.0)
        vps += my_vp - op_vp
        kills += r["kills"][s]
        obj_vps += r["obj_vp"][s]
        survs += r["survivors"][s]
        d = r.get("diag", ({}, {}))[s]
        blocks += d.get("blocks", 0)
        blocks_disc += d.get("blocks_discarded", 0)
        blocks_kept += d.get("blocks_kept", 0)
        no_targs += d.get("no_target", 0)
        resolves += d.get("resolves", 0)
        pilots += d.get("type_pilot", 0)
        drones += d.get("type_drone", 0)
        frames_c += d.get("type_frame", 0)
        econ += d.get("economy", 0)
        dmg += d.get("damage_dealt", 0)
        sb_wasted += d.get("super_block_wasted", 0)
        sb_broken += d.get("super_block_broken", 0)
        feint_tok += d.get("feint_on_token", 0)
        reloads += d.get("reloads_triggered", 0)
        for ck, cnt in (d.get("whiff_cards") or {}).items():
            whiff_counter[ck] += int(cnt)
        if my_vp - op_vp <= -2:
            worst_losses.append({
                "seed": r.get("seed", r.get("game_id")),
                "terrain": r.get("terrain", f"T{r.get('checkpoint_turn', '?')}"),
                "vp": f"{my_vp}-{op_vp}",
                "kills": r["kills"][s],
                "blocks": d.get("blocks", 0),
                "no_target": d.get("no_target", 0),
                "sb_wasted": d.get("super_block_wasted", 0),
                "feint_on_token": d.get("feint_on_token", 0),
            })
    n = max(1, len(sub))
    return {
        "games": len(sub),
        "scoreRate": round(wins / n, 4),
        "vpMargin": round(vps / n, 3),
        "killsPerGame": round(kills / n, 2),
        "objVpPerGame": round(obj_vps / n, 2),
        "survivorsPerGame": round(survs / n, 2),
        "dmgPerGame": round(dmg / n, 1),
        "blocksPerGame": round(blocks / n, 2),
        "blocksDiscardedPerGame": round(blocks_disc / n, 2),
        "blocksKeptPerGame": round(blocks_kept / n, 2),
        "noTargetPerGame": round(no_targs / n, 2),
        "superBlockWastedPerGame": round(sb_wasted / n, 2),
        "superBlockBrokenPerGame": round(sb_broken / n, 2),
        "feintOnTokenTotal": int(feint_tok),
        "reloadsPerGame": round(reloads / n, 2),
        "pilotShare": round(pilots / max(1, resolves), 3),
        "droneShare": round(drones / max(1, resolves), 3),
        "frameCardShare": round(frames_c / max(1, resolves), 3),
        "economyShare": round(econ / max(1, resolves), 3),
        "topWhiffCards": whiff_counter.most_common(6),
        "worstLosses": sorted(
            worst_losses,
            key=lambda x: int(x["vp"].split("-")[0]) - int(x["vp"].split("-")[1]),
        )[:3],
    }


def run_audit(
    *,
    round_num: int,
    games_per_matchup: int = 12,
    workers: int = 14,
    search_width: int = 24,
    seed: int = 777,
    quiet: bool = False,
) -> dict[str, Any]:
    """Fresh-seed + human-log partial-replay diagnostic audit across all 4 AI models & GA decks."""
    t0 = time.perf_counter()
    shipped = _load_winning_human_squads(3)
    ga_sq = _ga_squads(3) or shipped
    human_cps = [cp.to_dict() for cp in load_partial_replay_checkpoints(target_turns=(2, 3), max_checkpoints=12)]

    model_specs = {}
    for cat in ALL_CATEGORIES:
        g = _genome_from_saved(cat, f"{cat}_audit") or _default_genome(cat, f"{cat}_audit")
        model_specs[cat] = g.to_side_spec(fast_mc=False)

    tasks: list[dict[str, Any]] = []
    # 1. Each of the 4 models vs untuned baseline heuristic (mirrored seat-swap pairs
    #    on identical squads/terrain/seed so seat & roster asymmetry cancel to zero!)
    for cat in ALL_CATEGORIES:
        for g_i in range(games_per_matchup):
            pair_i = g_i // 2
            sq_a = list(shipped[pair_i % len(shipped)])
            sq_b = list(shipped[(pair_i + 1) % len(shipped)])
            ter = OBJECTIVE_MIXES[pair_i % len(OBJECTIVE_MIXES)]
            gseed = seed * 1000 + round_num * 100 + pair_i
            if g_i % 2 == 0:
                tasks.append({
                    "tag": ("model_vs_base", cat, 0),
                    "side0": model_specs[cat], "side1": {"kind": "baseline"},
                    "decks0": sq_a, "decks1": sq_b,
                    "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
                })
            else:
                tasks.append({
                    "tag": ("model_vs_base", cat, 1),
                    "side0": {"kind": "baseline"}, "side1": model_specs[cat],
                    "decks0": sq_a, "decks1": sq_b,
                    "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
                })

        # 2. Each of the 4 models vs human-style Duelist opponent (mirrored pairs)
        for g_i in range(max(4, games_per_matchup // 2)):
            pair_i = g_i // 2
            sq_a = list(shipped[pair_i % len(shipped)])
            sq_b = list(shipped[(pair_i + 2) % len(shipped)])
            ter = OBJECTIVE_MIXES[pair_i % len(OBJECTIVE_MIXES)]
            gseed = seed * 3000 + round_num * 100 + pair_i
            if g_i % 2 == 0:
                tasks.append({
                    "tag": ("model_vs_duelist", cat, 0),
                    "side0": model_specs[cat], "side1": {"kind": "duelist"},
                    "decks0": sq_a, "decks1": sq_b,
                    "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
                })
            else:
                tasks.append({
                    "tag": ("model_vs_duelist", cat, 1),
                    "side0": {"kind": "duelist"}, "side1": model_specs[cat],
                    "decks0": sq_a, "decks1": sq_b,
                    "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
                })

    # 3. GA evolved decks vs Shipped decks (mirrored same-frame pairs across all 4 models)
    for g_i in range(games_per_matchup):
        pair_i = g_i // 2
        m_cat = ALL_CATEGORIES[pair_i % len(ALL_CATEGORIES)]
        sq_sh = list(shipped[pair_i % len(shipped)])
        sq_ga = [
            f"{cardlib.GA_DECK_PREFIX}ga_{d.split('_')[-1].lower()}"
            if (cardlib.GA_DECK_DIR / f"ga_{d.split('_')[-1].lower()}.csv").is_file()
            else d
            for d in sq_sh
        ]
        ter = OBJECTIVE_MIXES[pair_i % len(OBJECTIVE_MIXES)]
        gseed = seed * 2000 + round_num * 100 + pair_i
        if g_i % 2 == 0:
            tasks.append({
                "tag": ("ga_deck_vs_shipped", m_cat, 0),
                "side0": model_specs[m_cat], "side1": model_specs[m_cat],
                "decks0": sq_ga, "decks1": sq_sh,
                "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
            })
        else:
            tasks.append({
                "tag": ("ga_deck_vs_shipped", m_cat, 1),
                "side0": model_specs[m_cat], "side1": model_specs[m_cat],
                "decks0": sq_sh, "decks1": sq_ga,
                "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
            })

    # 4. Human partial-replay checks (AI-seat recovery + Human-seat conversion)
    pr_tasks: list[dict[str, Any]] = []
    align_tasks: list[dict[str, Any]] = []
    for cat in ALL_CATEGORIES:
        align_tasks.append({
            "tag": cat,
            "spec": model_specs[cat],
            "search_width": search_width,
            "max_examples": 120,
            "seed": seed + round_num * 19,
        })
        for cp_i, cp in enumerate(human_cps):
            # Alternate AI-seat recovery (against duelist) and Human-seat conversion (against baseline)
            mode = "ai_recovery" if cp_i % 2 == 0 else "human_conversion"
            cand_seat = cp["ai_seat"] if mode == "ai_recovery" else cp["human_seat"]
            opp_spec = {"kind": "duelist"} if mode == "ai_recovery" else {"kind": "baseline"}
            pr_tasks.append({
                "tag": (cat, mode),
                "checkpoint": cp,
                "cand_seat": cand_seat,
                "cand_spec": model_specs[cat],
                "opp_spec": opp_spec,
                "search_width": search_width,
                "seed": seed * 5000 + round_num * 100 + cp_i,
                "diagnostics": True,
            })

    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        results = list(ex.map(_eval_game_worker, tasks))
        pr_results = list(ex.map(_eval_partial_replay_worker, pr_tasks)) if pr_tasks else []
        align_results = {r["tag"]: r["result"] for r in ex.map(_eval_alignment_worker, align_tasks)}

    model_report: dict[str, Any] = {}
    duelist_report: dict[str, Any] = {}
    partial_report: dict[str, Any] = {}
    global_whiffs: Counter[str] = Counter()
    total_feint_tok = 0
    total_sb_wasted = 0.0
    total_sb_broken = 0.0

    for cat in ALL_CATEGORIES:
        sub_base = [r for r in results if r["tag"][0] == "model_vs_base" and r["tag"][1] == cat]
        model_report[cat] = _summarize_model_games(sub_base, lambda r: r["tag"][2])
        sub_duel = [r for r in results if r["tag"][0] == "model_vs_duelist" and r["tag"][1] == cat]
        duelist_report[cat] = _summarize_model_games(sub_duel, lambda r: r["tag"][2])
        sub_pr = [r for r in pr_results if r["tag"][0] == cat]
        sub_pr_ai = [r for r in sub_pr if r["tag"][1] == "ai_recovery"]
        sub_pr_hu = [r for r in sub_pr if r["tag"][1] == "human_conversion"]
        partial_report[cat] = {
            "overall": _summarize_model_games(sub_pr, lambda r: r["cand_seat"]),
            "aiSeatRecovery": _summarize_model_games(sub_pr_ai, lambda r: r["cand_seat"]) if sub_pr_ai else {},
            "humanSeatConversion": _summarize_model_games(sub_pr_hu, lambda r: r["cand_seat"]) if sub_pr_hu else {},
        }
        for rep in (model_report[cat], duelist_report[cat], partial_report[cat]["overall"]):
            total_feint_tok += int(rep.get("feintOnTokenTotal", 0))
            total_sb_wasted += float(rep.get("superBlockWastedPerGame", 0.0)) * int(rep.get("games", 0))
            total_sb_broken += float(rep.get("superBlockBrokenPerGame", 0.0)) * int(rep.get("games", 0))
            for ck, cnt in rep.get("topWhiffCards", ()):
                global_whiffs[ck] += int(cnt)

    deck_sub = [r for r in results if r["tag"][0] == "ga_deck_vs_shipped"]
    d_wins = d_vps = 0.0
    for r in deck_sub:
        s = r["tag"][2]
        mv, ov = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
        d_wins += 1.0 if mv > ov else (0.5 if mv == ov else 0.0)
        d_vps += mv - ov
    nd = max(1, len(deck_sub))
    deck_report = {
        "games": len(deck_sub),
        "gaDeckScoreRate": round(d_wins / nd, 4),
        "gaDeckVpMargin": round(d_vps / nd, 3),
    }

    total_diag_games = sum(
        model_report[c]["games"] + duelist_report[c]["games"] + partial_report[c]["overall"]["games"]
        for c in ALL_CATEGORIES
    )
    failure_summary = {
        "totalAuditedGames": total_diag_games,
        "feintOnTokenTotal": total_feint_tok,
        "superBlockWastedPerGame": round(total_sb_wasted / max(1, total_diag_games), 2),
        "superBlockBrokenPerGame": round(total_sb_broken / max(1, total_diag_games), 2),
        "topWhiffCards": global_whiffs.most_common(12),
    }

    active_genes = {}
    for cat in ALL_CATEGORIES:
        g_cur = _genome_from_saved(cat, f"{cat}_genes") or _default_genome(cat, f"{cat}_genes")
        if cat in ("goal_oriented", "monte_carlo_goal"):
            active_genes[cat] = list(g_cur.active_goals)
        elif cat == "monte_carlo":
            active_genes[cat] = list(g_cur.active_features)

    report = {
        "round": round_num,
        "elapsedSeconds": round(time.perf_counter() - t0, 2),
        "modelsVsBaseline": model_report,
        "modelsVsDuelist": duelist_report,
        "humanPartialReplays": partial_report,
        "humanDecisionAlignment": align_results,
        "gaDecksVsShipped": deck_report,
        "commonFailureModes": failure_summary,
        "activeGenes": active_genes,
    }
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORTS_DIR / f"round_{round_num:02d}_audit.json"
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not quiet:
        print(json.dumps(report, indent=2))
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Alternating AI & Deck GA Meta-Trainer")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_ai = sub.add_parser("ai", help="Run a CRN AI model co-evolution round")
    p_ai.add_argument("--round", type=int, required=True)
    p_ai.add_argument("--generations", type=int, default=50)
    p_ai.add_argument("--pop-size", type=int, default=5)
    p_ai.add_argument("--workers", type=int, default=14)
    p_ai.add_argument("--search-width", type=int, default=18)
    p_ai.add_argument("--seed", type=int, default=100)

    p_dk = sub.add_parser("deck", help="Run a 50-gen Deck evolution round across all 4 AI models")
    p_dk.add_argument("--round", type=int, required=True)
    p_dk.add_argument("--generations", type=int, default=50)
    p_dk.add_argument("--pop-size", type=int, default=8)
    p_dk.add_argument("--frames", type=int, default=3)
    p_dk.add_argument("--workers", type=int, default=14)
    p_dk.add_argument("--search-width", type=int, default=18)
    p_dk.add_argument("--seed", type=int, default=200)

    p_au = sub.add_parser("audit", help="Run fresh-seed diagnostic audit for manual error analysis")
    p_au.add_argument("--round", type=int, required=True)
    p_au.add_argument("--games", type=int, default=12)
    p_au.add_argument("--workers", type=int, default=14)
    p_au.add_argument("--search-width", type=int, default=24)
    p_au.add_argument("--seed", type=int, default=777)

    args = parser.parse_args(argv)
    if args.mode == "ai":
        run_ai_round(
            round_num=args.round,
            generations=args.generations,
            pop_size=args.pop_size,
            workers=args.workers,
            search_width=args.search_width,
            seed=args.seed,
        )
    elif args.mode == "deck":
        run_deck_round(
            round_num=args.round,
            generations=args.generations,
            pop_size=args.pop_size,
            frames_per_side=args.frames,
            workers=args.workers,
            search_width=args.search_width,
            seed=args.seed,
        )
    elif args.mode == "audit":
        run_audit(
            round_num=args.round,
            games_per_matchup=args.games,
            workers=args.workers,
            search_width=args.search_width,
            seed=args.seed,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

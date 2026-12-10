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
from .baseline import BaiterAgent, CamperAgent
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
from .log_baseline import DEFAULT_PRIORS_PATH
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
    "aggression": (0.6, 2.0),
    "defense": (0.7, 2.0),
    "concentration": (0.2, 2.0),
    "survival": (6.5, 14.0),
    "focus_fire": (0.3, 1.8),
    "lethality": (0.0, 2.2),
    "reach": (0.08, 0.45),
    "tempo": (0.7, 2.4),
    "caution": (0.85, 1.0),
    "bait": (0.0, 1.4),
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
    while not is_over(state) and steps < MAX_DECISIONS:
        seat = int(state.pending.seat)
        cmd = (a0 if seat == 0 else a1).act(view_for(state, seat))
        if cmd is None:
            break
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
        diag = {
            0: Counter(),
            1: Counter(),
        }
        frame_seat = {f.id: f.seat for f in state.frames.values()}
        last_resolver_seat: Optional[int] = None
        for entry in state.log:
            txt = str(entry.text if hasattr(entry, "text") else entry.get("text", ""))
            m = _RE_RESOLVES.match(txt)
            if m:
                who, key = m.group("who"), m.group("key")
                s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
                last_resolver_seat = s
                diag[s]["resolves"] += 1
                c = _W_CARDS.get(key)
                if c is not None:
                    diag[s][f"type_{c.card_type}"] += 1
                    if len(c.initiative) >= 2 or "extra action" in (c.text or "").lower():
                        diag[s]["economy"] += 1
                continue
            m = _RE_BLOCKS.match(txt)
            if m:
                who = m.group("who")
                s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
                diag[s]["blocks"] += 1
                continue
            m = _RE_NO_TARGET.match(txt)
            if m:
                s = getattr(entry, "seat", None)
                if s not in (0, 1):
                    s = last_resolver_seat
                if s in (0, 1):
                    diag[s]["no_target"] += 1
                continue
            m = _RE_DAMAGE.match(txt)
            if m:
                who, dmg = m.group("who"), int(m.group("n"))
                victim_s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
                diag[1 - victim_s]["damage_dealt"] += dmg
        out["diag"] = (dict(diag[0]), dict(diag[1]))

    return out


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


# ---------------------------------------------------------------------------
# AI Round (50 generations across all 4 models)
# ---------------------------------------------------------------------------

def run_ai_round(
    *,
    round_num: int,
    generations: int = 50,
    pop_size: int = 4,
    workers: int = 14,
    search_width: int = 18,
    seed: int = 100,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run one 50-generation co-evolution round over all 4 AI models."""
    t0 = time.perf_counter()
    rng = random.Random(seed + round_num * 997)
    squads = _load_winning_human_squads(3) + _ga_squads(3)
    if len(squads) < 4:
        squads = list(HUMAN_ANCHOR_SQUADS_3V3)

    # Seed populations from saved champions + default anchor + mutations
    pops: dict[str, list[AIGenome]] = {}
    for cat in ALL_CATEGORIES:
        saved = _genome_from_saved(cat, f"{cat}_r{round_num}_saved")
        default_g = _default_genome(cat, f"{cat}_r{round_num}_default")
        members: list[AIGenome] = []
        if saved is not None:
            members.append(saved)
        members.append(default_g)
        base_parent = saved if saved is not None else default_g
        while len(members) < pop_size:
            members.append(
                _mutate_ai_genome(base_parent, f"{cat}_r{round_num}_init{len(members)}", rng, sigma=0.22)
            )
        pops[cat] = members[:pop_size]

    champions: dict[str, AIGenome] = {cat: copy.deepcopy(pops[cat][0]) for cat in ALL_CATEGORIES}
    history: list[dict[str, Any]] = []
    total_games = 0

    def log(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    log(
        f"[AI Round {round_num}] Starting {generations} gens × {len(ALL_CATEGORIES)} models "
        f"(pop={pop_size}/model, squads={len(squads)}, sw={search_width}, workers={workers})"
    )

    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        for gen in range(generations):
            t_gen = time.perf_counter()
            tasks: list[dict[str, Any]] = []
            terrain_a = OBJECTIVE_MIXES[(gen * 2) % len(OBJECTIVE_MIXES)]
            terrain_b = OBJECTIVE_MIXES[(gen * 2 + 1) % len(OBJECTIVE_MIXES)]

            # Snapshot current top representative per category for other-play
            reps = {cat: pops[cat][0] for cat in ALL_CATEGORIES}

            for cat in ALL_CATEGORIES:
                other_cats = [c for c in ALL_CATEGORIES if c != cat]
                other_cat = other_cats[gen % len(other_cats)]
                other_rep = reps[other_cat]

                for idx, g in enumerate(pops[cat]):
                    sq_a = list(squads[(gen + idx) % len(squads)])
                    sq_b = list(squads[(gen + idx + 1) % len(squads)])
                    g_spec = g.to_side_spec(fast_mc=True)
                    base_seed = seed * 10000 + round_num * 1000 + gen * 73 + idx * 7

                    # 1 baseline game (alternating seat & terrain each gen)
                    if (gen + idx) % 2 == 0:
                        tasks.append({
                            "tag": ("base", cat, idx, 0),
                            "side0": g_spec, "side1": {"kind": "baseline"},
                            "decks0": sq_a, "decks1": sq_b,
                            "terrain": terrain_a, "seed": base_seed + 1, "search_width": search_width,
                        })
                    else:
                        tasks.append({
                            "tag": ("base", cat, idx, 1),
                            "side0": {"kind": "baseline"}, "side1": g_spec,
                            "decks0": sq_b, "decks1": sq_a,
                            "terrain": terrain_b, "seed": base_seed + 2, "search_width": search_width,
                        })

                    # 1 other-category game (alternating seat by gen)
                    opp_spec = other_rep.to_side_spec(fast_mc=True)
                    if (gen + idx) % 2 == 1:
                        tasks.append({
                            "tag": ("other", cat, idx, 0),
                            "side0": g_spec, "side1": opp_spec,
                            "decks0": sq_a, "decks1": sq_b,
                            "terrain": terrain_b, "seed": base_seed + 3, "search_width": search_width,
                        })
                    else:
                        tasks.append({
                            "tag": ("other", cat, idx, 1),
                            "side0": opp_spec, "side1": g_spec,
                            "decks0": sq_b, "decks1": sq_a,
                            "terrain": terrain_a, "seed": base_seed + 3, "search_width": search_width,
                        })

                # Intra-category self-play pairing (disjoint pairs covering all pop_size)
                perm = list(range(pop_size))
                rng.shuffle(perm)
                for p_i in range(0, len(perm) - 1, 2):
                    i0, i1 = perm[p_i], perm[p_i + 1]
                    sq_a = list(squads[(gen + i0) % len(squads)])
                    sq_b = list(squads[(gen + i1 + 2) % len(squads)])
                    tasks.append({
                        "tag": ("self", cat, i0, i1),
                        "side0": pops[cat][i0].to_side_spec(fast_mc=True),
                        "side1": pops[cat][i1].to_side_spec(fast_mc=True),
                        "decks0": sq_a, "decks1": sq_b,
                        "terrain": terrain_a if p_i % 4 == 0 else terrain_b,
                        "seed": seed * 10000 + round_num * 1000 + gen * 73 + 50 + p_i,
                        "search_width": search_width,
                    })

            results = list(ex.map(_eval_game_worker, tasks))
            total_games += len(results)

            # Aggregate per-candidate metrics
            acc: dict[tuple[str, int], dict[str, list[float]]] = {
                (cat, i): {"base": [], "other": [], "self": [], "vp": []}
                for cat in ALL_CATEGORIES for i in range(pop_size)
            }
            for res in results:
                tag = res["tag"]
                vp0, vp1 = res["vp"]
                kind_t = tag[0]
                if kind_t in ("base", "other"):
                    _, cat, idx, seat = tag
                    my_vp = vp0 if seat == 0 else vp1
                    op_vp = vp1 if seat == 0 else vp0
                    acc[(cat, idx)][kind_t].append(_match_utility(my_vp, op_vp))
                    acc[(cat, idx)]["vp"].append(float(my_vp - op_vp))
                elif kind_t == "self":
                    _, cat, idx0, idx1 = tag
                    acc[(cat, idx0)]["self"].append(_match_utility(vp0, vp1))
                    acc[(cat, idx0)]["vp"].append(float(vp0 - vp1))
                    acc[(cat, idx1)]["self"].append(_match_utility(vp1, vp0))
                    acc[(cat, idx1)]["vp"].append(float(vp1 - vp0))

            gen_summary: dict[str, Any] = {"gen": gen + 1, "categories": {}}
            for cat in ALL_CATEGORIES:
                for idx, g in enumerate(pops[cat]):
                    b = acc[(cat, idx)]
                    bs = statistics.fmean(b["base"]) if b["base"] else 0.5
                    os_ = statistics.fmean(b["other"]) if b["other"] else 0.5
                    ss = statistics.fmean(b["self"]) if b["self"] else 0.5
                    g.baseline_score = bs
                    g.other_score = os_
                    g.self_score = ss
                    g.vp_margin = statistics.fmean(b["vp"]) if b["vp"] else 0.0
                    # Smooth rolling fitness with stronger multi-gen elite memory
                    new_fit = 0.45 * bs + 0.30 * os_ + 0.25 * ss
                    g.fitness = (0.55 * g.fitness + 0.45 * new_fit) if g.fitness > 0.0 else new_fit

                pops[cat].sort(key=lambda x: x.fitness, reverse=True)
                best = pops[cat][0]
                if best.fitness >= champions[cat].fitness:
                    champions[cat] = copy.deepcopy(best)

                gen_summary["categories"][cat] = {
                    "bestId": best.genome_id,
                    "fitness": round(best.fitness, 4),
                    "base": round(best.baseline_score, 3),
                    "other": round(best.other_score, 3),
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
                    f"{c[:4]}:{gen_summary['categories'][c]['fitness']:.3f}(vp{gen_summary['categories'][c]['vp']:+.2f})"
                    for c in ALL_CATEGORIES
                )
                log(f"  gen {gen+1:2d}/{generations} ({time.perf_counter()-t_gen:.1f}s): {parts}")

        # Finalist playoff on fresh seeds (16 games each vs baseline across all 4 terrains)
        # including BOTH pre-round saved champion AND clean default anchor so noisy spikes never regress.
        log(f"[AI Round {round_num}] Running 16-game fresh-seed finalist playoff...")
        playoff_tasks: list[dict[str, Any]] = []
        finalists_by_cat: dict[str, list[AIGenome]] = {}
        for cat in ALL_CATEGORIES:
            cands = [pops[cat][0]]
            if champions[cat].genome_id != pops[cat][0].genome_id:
                cands.append(champions[cat])
            pre = _genome_from_saved(cat, f"{cat}_pre")
            if pre is not None:
                cands.append(pre)
            cands.append(_default_genome(cat, f"{cat}_default"))
            finalists_by_cat[cat] = cands
            for f_idx, cand in enumerate(cands):
                spec = cand.to_side_spec(fast_mc=False)
                for g_i in range(16):
                    sq_a = list(squads[g_i % len(squads)])
                    sq_b = list(squads[(g_i + 1) % len(squads)])
                    ter = OBJECTIVE_MIXES[g_i % len(OBJECTIVE_MIXES)]
                    pseed = seed * 99991 + round_num * 3000 + g_i * 13
                    if g_i % 2 == 0:
                        playoff_tasks.append({
                            "tag": (cat, f_idx, 0),
                            "side0": spec, "side1": {"kind": "baseline"},
                            "decks0": sq_a, "decks1": sq_b,
                            "terrain": ter, "seed": pseed, "search_width": 24,
                        })
                    else:
                        playoff_tasks.append({
                            "tag": (cat, f_idx, 1),
                            "side0": {"kind": "baseline"}, "side1": spec,
                            "decks0": sq_b, "decks1": sq_a,
                            "terrain": ter, "seed": pseed, "search_width": 24,
                        })

        po_res = list(ex.map(_eval_game_worker, playoff_tasks))
        total_games += len(po_res)
        saved_paths: dict[str, str] = {}
        final_champs: dict[str, Any] = {}
        for cat in ALL_CATEGORIES:
            best_cand = finalists_by_cat[cat][0]
            best_po = -999.0
            for f_idx, cand in enumerate(finalists_by_cat[cat]):
                sub = [r for r in po_res if r["tag"][0] == cat and r["tag"][1] == f_idx]
                utils, vps = [], []
                for r in sub:
                    s = r["tag"][2]
                    my_vp, op_vp = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
                    utils.append(_match_utility(my_vp, op_vp))
                    vps.append(my_vp - op_vp)
                po_u = statistics.fmean(utils) if utils else 0.5
                po_vp = statistics.fmean(vps) if vps else 0.0
                if po_u > best_po:
                    best_po = po_u
                    best_cand = cand
                    best_cand.baseline_score = po_u
                    best_cand.vp_margin = po_vp
            champions[cat] = best_cand
            payload = best_cand.export_saved_payload(round_num, round_num * generations)
            p = save_model_params(cat, payload, version=round_num)
            saved_paths[cat] = str(p)
            final_champs[cat] = payload
            log(
                f"  -> {cat:17s} winner={best_cand.genome_id} "
                f"playoff_score={best_cand.baseline_score:.3f} vp={best_cand.vp_margin:+.2f}"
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
            # 2 anchor games per squad (swapped seats, identical AI) + disjoint self-play pairs
            for idx, sq in enumerate(population):
                anch = list(anchors[(gen + idx) % len(anchors)])
                bseed = seed * 10000 + round_num * 2000 + gen * 89 + idx * 5
                ud = sq.unit_dicts()
                tasks.append({
                    "tag": ("anchor", idx, 0),
                    "side0": ai_spec, "side1": ai_spec,
                    "decks0": ud, "decks1": anch,
                    "terrain": ter_a, "seed": bseed + 1, "search_width": search_width,
                })
                tasks.append({
                    "tag": ("anchor", idx, 1),
                    "side0": ai_spec, "side1": ai_spec,
                    "decks0": anch, "decks1": ud,
                    "terrain": ter_b, "seed": bseed + 2, "search_width": search_width,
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

        # Held-out per-group gate: test each 3-frame group independently (4 games per group
        # = 16 games across all 4 AI models & terrains) and accept each group that improves!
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
        for grp_idx in range(len(groups)):
            for g_i in range(4):
                m_spec = model_specs[(grp_idx + g_i) % len(model_specs)]
                ter = OBJECTIVE_MIXES[g_i % len(OBJECTIVE_MIXES)]
                gseed = seed * 77773 + round_num * 500 + grp_idx * 17 + g_i
                if g_i % 2 == 0:
                    gate_tasks.append({
                        "tag": ("gate", grp_idx, 0), "side0": m_spec, "side1": m_spec,
                        "decks0": new_squads_3[grp_idx], "decks1": old_squads_3[grp_idx],
                        "terrain": ter, "seed": gseed, "search_width": 20,
                    })
                else:
                    gate_tasks.append({
                        "tag": ("gate", grp_idx, 1), "side0": m_spec, "side1": m_spec,
                        "decks0": old_squads_3[grp_idx], "decks1": new_squads_3[grp_idx],
                        "terrain": ter, "seed": gseed, "search_width": 20,
                    })
        gate_res = list(ex.map(_eval_game_worker, gate_tasks))
        total_games += len(gate_res)
        accepted_frames: set[str] = set()
        for grp_idx, grp in enumerate(groups):
            sub = [r for r in gate_res if r["tag"][1] == grp_idx]
            g_utils, g_vps = [], []
            for r in sub:
                s = r["tag"][2]
                mv, ov = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
                g_utils.append(_match_utility(mv, ov))
                g_vps.append(mv - ov)
            gsr = statistics.fmean(g_utils) if g_utils else 0.5
            gvp = statistics.fmean(g_vps) if g_vps else 0.0
            ok = gsr >= 0.50 and gvp >= -0.10
            if ok:
                accepted_frames.update(grp)
            log(f"  [Deck Gate grp {grp_idx} {grp}]: util={gsr:.3f} vp={gvp:+.2f} -> {'ACCEPTED' if ok else 'KEPT'}")

        cardlib.GA_DECK_DIR.mkdir(parents=True, exist_ok=True)
        updated_frames: dict[str, Any] = {}
        card_freq: Counter[str] = Counter()
        type_freq: Counter[str] = Counter()
        for fn in frame_names:
            ok_fn = fn in accepted_frames
            sc_val, unit = frame_archive[fn] if ok_fn else (0.0, base_units[fn])
            slug = _frame_slug(fn)
            if ok_fn:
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

def run_audit(
    *,
    round_num: int,
    games_per_matchup: int = 12,
    workers: int = 14,
    search_width: int = 24,
    seed: int = 777,
    quiet: bool = False,
) -> dict[str, Any]:
    """Fresh-seed diagnostic benchmark of all 4 saved AI models + GA decks vs shipped anchors."""
    t0 = time.perf_counter()
    shipped = _load_winning_human_squads(3)
    ga_sq = _ga_squads(3) or shipped

    model_specs = {}
    for cat in ALL_CATEGORIES:
        g = _genome_from_saved(cat, f"{cat}_audit") or _default_genome(cat, f"{cat}_audit")
        model_specs[cat] = g.to_side_spec(fast_mc=False)

    tasks: list[dict[str, Any]] = []
    # 1. Each of the 4 models vs untuned baseline heuristic (shipped vs shipped)
    for cat in ALL_CATEGORIES:
        for g_i in range(games_per_matchup):
            sq_a = list(shipped[g_i % len(shipped)])
            sq_b = list(shipped[(g_i + 1) % len(shipped)])
            ter = OBJECTIVE_MIXES[g_i % len(OBJECTIVE_MIXES)]
            gseed = seed * 1000 + round_num * 100 + g_i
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
                    "decks0": sq_b, "decks1": sq_a,
                    "terrain": ter, "seed": gseed, "search_width": search_width, "diagnostics": True,
                })

    # 2. GA evolved decks vs Shipped decks (using all 4 models symmetrically)
    for g_i in range(games_per_matchup):
        m_cat = ALL_CATEGORIES[g_i % len(ALL_CATEGORIES)]
        sq_ga = list(ga_sq[g_i % len(ga_sq)])
        sq_sh = list(shipped[g_i % len(shipped)])
        ter = OBJECTIVE_MIXES[g_i % len(OBJECTIVE_MIXES)]
        gseed = seed * 2000 + round_num * 100 + g_i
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

    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        results = list(ex.map(_eval_game_worker, tasks))

    model_report: dict[str, Any] = {}
    for cat in ALL_CATEGORIES:
        sub = [r for r in results if r["tag"][0] == "model_vs_base" and r["tag"][1] == cat]
        wins = vps = kills = obj_vps = survs = blocks = no_targs = resolves = pilots = drones = frames_c = econ = dmg = 0.0
        worst_losses: list[dict[str, Any]] = []
        for r in sub:
            s = r["tag"][2]
            my_vp, op_vp = (r["vp"][0], r["vp"][1]) if s == 0 else (r["vp"][1], r["vp"][0])
            wins += 1.0 if my_vp > op_vp else (0.5 if my_vp == op_vp else 0.0)
            vps += my_vp - op_vp
            kills += r["kills"][s]
            obj_vps += r["obj_vp"][s]
            survs += r["survivors"][s]
            d = r.get("diag", ({}, {}))[s]
            blocks += d.get("blocks", 0)
            no_targs += d.get("no_target", 0)
            resolves += d.get("resolves", 0)
            pilots += d.get("type_pilot", 0)
            drones += d.get("type_drone", 0)
            frames_c += d.get("type_frame", 0)
            econ += d.get("economy", 0)
            dmg += d.get("damage_dealt", 0)
            if my_vp - op_vp <= -2:
                worst_losses.append({
                    "seed": r["seed"], "terrain": r["terrain"],
                    "vp": f"{my_vp}-{op_vp}", "kills": r["kills"][s],
                    "blocks": d.get("blocks", 0), "no_target": d.get("no_target", 0),
                })
        n = max(1, len(sub))
        model_report[cat] = {
            "games": len(sub),
            "scoreRate": round(wins / n, 4),
            "vpMargin": round(vps / n, 3),
            "killsPerGame": round(kills / n, 2),
            "objVpPerGame": round(obj_vps / n, 2),
            "survivorsPerGame": round(survs / n, 2),
            "dmgPerGame": round(dmg / n, 1),
            "blocksPerGame": round(blocks / n, 2),
            "noTargetPerGame": round(no_targs / n, 2),
            "pilotShare": round(pilots / max(1, resolves), 3),
            "droneShare": round(drones / max(1, resolves), 3),
            "frameCardShare": round(frames_c / max(1, resolves), 3),
            "economyShare": round(econ / max(1, resolves), 3),
            "worstLosses": sorted(worst_losses, key=lambda x: int(x["vp"].split("-")[0]) - int(x["vp"].split("-")[1]))[:3],
        }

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

    report = {
        "round": round_num,
        "elapsedSeconds": round(time.perf_counter() - t0, 2),
        "modelsVsBaseline": model_report,
        "gaDecksVsShipped": deck_report,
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

    p_ai = sub.add_parser("ai", help="Run a 50-gen AI model co-evolution round")
    p_ai.add_argument("--round", type=int, required=True)
    p_ai.add_argument("--generations", type=int, default=50)
    p_ai.add_argument("--pop-size", type=int, default=4)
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

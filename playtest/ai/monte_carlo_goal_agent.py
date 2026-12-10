"""Monte Carlo Goal-Progress rollout AI agent for NetFrame.

Combines determinized, paired two-sided Monte Carlo rollouts
(``TacticalSimState``) with a ``GoalStateEvaluator`` that scores each rollout
endpoint by weighted progress toward the squad's active strategic sub-goals
from ``playtest.ai.goals``:

- Terminal wins / losses evaluate to ``+1.0`` / ``-1.0``.
- Non-terminal rollout endpoints compute ``tanh(sum(w * eff_act * (prog_final - prog_root)) / scale)``
  where ``eff_act = max(act_root, 0.5 * act_final)`` so completing a root-active
  goal earns full credit even when its activation drops afterward, while newly
  triggered threats or opportunities during the rollout still register.

Supports configurable ``active_goal_ids``, ``goal_weights``, and search
hyperparameters persisted in ``playtest/ai/model_params/monte_carlo_goal.json``
for genetic meta-training.

Strictly isolated: imports only stdlib, ``..engine.types``, and sibling
``playtest.ai.*`` modules.
"""

from __future__ import annotations

import math
import random
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from ..engine.types import Command
from . import scoring as S
from .agent import Agent
from .candidates import STRATEGIC_KINDS, enumerate_candidates, normalize_priors
from .goals import (
    DEFAULT_GOAL_REGISTRY,
    GOAL_WEIGHT_MAX,
    GOAL_WEIGHT_MIN,
    GoalRegistry,
    SubGoal,
)
from .model_params import default_model_params_path, load_model_params
from .params import AIParams
from .policy import LearnedPolicyStore, PolicyBundle
from .sim import TacticalSimState
from .view import Catalogue, Snapshot


class GoalStateEvaluator:
    """Evaluates rollout transitions ``root -> final`` by weighted sub-goal progress."""

    def __init__(
        self,
        *,
        goal_registry: Optional[GoalRegistry] = None,
        active_goal_ids: Optional[Iterable[str]] = None,
        goal_weights: Optional[Mapping[str, float]] = None,
        scale: float = 8.0,
        vp_weight: float = 1.6,
    ) -> None:
        self.registry: GoalRegistry = (
            goal_registry if goal_registry is not None else DEFAULT_GOAL_REGISTRY
        )
        self.scale: float = max(0.5, float(scale))
        self.vp_weight: float = max(0.0, float(vp_weight))
        self.goal_weights: dict[str, float] = self.registry.default_weights(include_extended=True)
        if active_goal_ids is not None:
            picked = self.registry.get_by_ids(active_goal_ids)
            self.active_goals: list[SubGoal] = picked or self.registry.all_goals(include_extended=False)
        else:
            self.active_goals = self.registry.all_goals(include_extended=False)
        if goal_weights:
            for k, v in goal_weights.items():
                if isinstance(v, (int, float)):
                    self.goal_weights[str(k)] = max(GOAL_WEIGHT_MIN, min(GOAL_WEIGHT_MAX, float(v)))

    @staticmethod
    def _terminal_value(snap: Snapshot, seat: int) -> Optional[float]:
        opp = 1 - seat
        if snap.over:
            my_vp = int(snap.vp.get(str(seat), snap.vp.get(seat, 0)) or 0)
            opp_vp = int(snap.vp.get(str(opp), snap.vp.get(opp, 0)) or 0)
            if my_vp > opp_vp:
                return 1.0
            if opp_vp > my_vp:
                return -1.0
            return 0.0
        mine_alive = any(f.seat == seat and f.alive for f in snap.frames.values())
        opp_alive = any(f.seat != seat and f.alive for f in snap.frames.values())
        if mine_alive and not opp_alive:
            return 1.0
        if opp_alive and not mine_alive:
            return -1.0
        return None

    @staticmethod
    def _projected_obj_vp_diff(snap: Snapshot, seat: int) -> float:
        opp = 1 - seat
        mine_pos = {f.pos for f in snap.frames.values() if f.seat == seat and f.alive and f.pos is not None}
        opp_pos = {f.pos for f in snap.frames.values() if f.seat == opp and f.alive and f.pos is not None}
        diff = 0.0
        for o in snap.objectives:
            if o.settled:
                continue
            if o.scorer == seat:
                diff += float(o.value_for(seat))
            elif o.scorer == opp:
                diff -= float(o.value_for(opp))
            else:
                if o.carrier or any(t.alive for t in snap.tokens_for(o)):
                    continue
                tiles = o.tiles
                if tiles:
                    tset = set(tiles)
                    m_on = sum(1 for p in mine_pos if p in tset)
                    o_on = sum(1 for p in opp_pos if p in tset)
                    if m_on > o_on:
                        diff += 0.85 * float(o.value_for(seat))
                    elif o_on > m_on:
                        diff -= 0.85 * float(o.value_for(opp))
        return diff

    def snapshot_root(
        self,
        root_snap: Snapshot,
        seat: int,
        catalogue: Catalogue,
    ) -> tuple[float, float, list[tuple[SubGoal, float, float, float]]]:
        """Precompute root VP diff, projected obj VP diff, and ``(goal, weight, root_act, root_prog)``."""
        opp = 1 - seat
        vp_r = float(root_snap.vp.get(str(seat), root_snap.vp.get(seat, 0)) or 0) - float(
            root_snap.vp.get(str(opp), root_snap.vp.get(opp, 0)) or 0
        )
        obj_r = self._projected_obj_vp_diff(root_snap, seat)
        rows: list[tuple[SubGoal, float, float, float]] = []
        for g in self.active_goals:
            w = self.goal_weights.get(g.id, g.default_weight)
            act_r = g.is_active(root_snap, seat, catalogue)
            prog_r = g.progress(root_snap, seat, catalogue)
            rows.append((g, w, act_r, prog_r))
        return vp_r, obj_r, rows

    def evaluate_from_snapshot(
        self,
        root_info: tuple[float, float, list[tuple[SubGoal, float, float, float]]],
        final_snap: Snapshot,
        seat: int,
        catalogue: Catalogue,
    ) -> float:
        term = self._terminal_value(final_snap, seat)
        if term is not None:
            return term
        vp_r, obj_r, rows = root_info
        opp = 1 - seat
        vp_f = float(final_snap.vp.get(str(seat), final_snap.vp.get(seat, 0)) or 0) - float(
            final_snap.vp.get(str(opp), final_snap.vp.get(opp, 0)) or 0
        )
        obj_f = self._projected_obj_vp_diff(final_snap, seat)
        z = self.vp_weight * ((vp_f - vp_r) + 0.85 * (obj_f - obj_r) + 0.35 * obj_f)
        # Direct alive-frame & whiff safety anchor so goal scaling never drowns out kills/deaths
        my_alive_f = sum(1 for f in final_snap.frames.values() if f.seat == seat and f.alive)
        opp_alive_f = sum(1 for f in final_snap.frames.values() if f.seat != seat and f.alive)
        z += 0.95 * float(my_alive_f - opp_alive_f)
        my_whiffs = sum(int(f.statuses.get("_whiffs", 0) or 0) for f in final_snap.frames.values() if f.seat == seat)
        opp_whiffs = sum(int(f.statuses.get("_whiffs", 0) or 0) for f in final_snap.frames.values() if f.seat != seat)
        z += 0.55 * float(opp_whiffs - my_whiffs)

        active_w_sum = 0.0
        for g, w, act_r, prog_r in rows:
            act_f = g.is_active(final_snap, seat, catalogue)
            eff_act = act_r if act_r >= 0.5 * act_f else 0.5 * act_f
            if eff_act <= 0.0:
                continue
            prog_f = g.progress(final_snap, seat, catalogue)
            z += w * eff_act * (prog_f - prog_r)
            active_w_sum += w * eff_act
        # Scale by active weight sum so tanh stays in its sensitive linear region
        # regardless of whether the genome activates 8 goals or 20 goals.
        norm_scale = self.scale * max(1.0, active_w_sum / 12.0)
        return math.tanh(z / norm_scale)

    def export_weights(self) -> dict[str, float]:
        return {
            g.id: round(float(self.goal_weights.get(g.id, g.default_weight)), 4)
            for g in self.active_goals
        }


class MonteCarloGoalAgent:
    """Determinized Monte Carlo rollout agent guided by active sub-goal progress."""

    model_id = "monte_carlo_goal"
    model_name = "Monte Carlo Goal"
    model_description = (
        "Simulates determinized two-sided rollouts across turn horizons and "
        "picks the action maximizing expected progress toward active strategic sub-goals."
    )

    def __init__(
        self,
        seat: int,
        catalogue: Mapping[str, Mapping[str, Any]],
        params: AIParams | PolicyBundle | Mapping[str, Any] | None = None,
        seed: int = 0,
        name: str = "monte_carlo_goal",
        decks: Optional[Sequence[str]] = None,
        learned_policies: Optional[LearnedPolicyStore] = None,
        *,
        goal_registry: Optional[GoalRegistry] = None,
        rollouts: Optional[int] = None,
        turns_ahead: Optional[int] = None,
        max_candidates: Optional[int] = None,
        prior_tiebreak: Optional[float] = None,
        temperature: Optional[float] = None,
        goal_scale: Optional[float] = None,
        vp_weight: Optional[float] = None,
        active_goal_ids: Optional[Iterable[str]] = None,
        goal_weights: Optional[Mapping[str, float]] = None,
        params_path: Optional[str | Path] = None,
        load_saved_params: bool = True,
    ) -> None:
        self.seat = int(seat)
        self.name = name
        self._base = Agent(
            seat=seat,
            catalogue=catalogue,
            params=params,
            seed=seed,
            name=name,
            decks=decks,
            learned_policies=learned_policies,
        )
        self.catalogue = self._base.catalogue
        self.policy = self._base.policy
        self.params = self._base.params
        self.rng = random.Random(seed * 37 + 19)
        self.stats: dict[str, int] = self._base.stats

        self.registry: GoalRegistry = (
            goal_registry if goal_registry is not None else DEFAULT_GOAL_REGISTRY
        )
        self.rollouts: int = 4
        self.turns_ahead: int = 2
        self.max_candidates: int = 6
        self.prior_tiebreak: float = 0.45
        self.temperature: float = 0.08
        self.goal_scale: float = 8.0
        self.vp_weight: float = 1.6
        self.params_version: int = 0

        loaded_weights: dict[str, float] = {}
        loaded_goals: Optional[list[str]] = None

        if load_saved_params:
            cand_path = Path(params_path) if params_path is not None else default_model_params_path(self.model_id)
            saved = load_model_params(cand_path)
            if saved:
                self._ingest_config(saved, loaded_weights)
                if isinstance(saved.get("activeGoals"), list):
                    loaded_goals = [str(g) for g in saved["activeGoals"]]
                self.params_version = int(saved.get("version", 1))

        if isinstance(params, Mapping) and isinstance(params.get("modelConfig"), Mapping):
            mc_cfg = params["modelConfig"]
            self._ingest_config(mc_cfg, loaded_weights)
            if isinstance(mc_cfg.get("activeGoals"), list):
                loaded_goals = [str(g) for g in mc_cfg["activeGoals"]]

        if rollouts is not None:
            self.rollouts = max(1, min(24, int(rollouts)))
        if turns_ahead is not None:
            self.turns_ahead = max(1, min(3, int(turns_ahead)))
        if max_candidates is not None:
            self.max_candidates = max(2, min(16, int(max_candidates)))
        if prior_tiebreak is not None:
            self.prior_tiebreak = max(0.0, min(2.0, float(prior_tiebreak)))
        if temperature is not None:
            self.temperature = max(0.0, min(1.0, float(temperature)))
        if goal_scale is not None:
            self.goal_scale = max(0.5, min(30.0, float(goal_scale)))
        if vp_weight is not None:
            self.vp_weight = max(0.0, min(6.0, float(vp_weight)))
        if goal_weights:
            for k, v in goal_weights.items():
                if isinstance(v, (int, float)):
                    loaded_weights[str(k)] = float(v)

        resolved_goals = list(active_goal_ids) if active_goal_ids is not None else loaded_goals
        self.evaluator = GoalStateEvaluator(
            goal_registry=self.registry,
            active_goal_ids=resolved_goals,
            goal_weights=loaded_weights or None,
            scale=self.goal_scale,
            vp_weight=self.vp_weight,
        )

    def _ingest_config(self, cfg: Mapping[str, Any], weight_sink: dict[str, float]) -> None:
        gw = cfg.get("goalWeights") or cfg.get("weights")
        if isinstance(gw, Mapping):
            for k, v in gw.items():
                if isinstance(v, (int, float)):
                    weight_sink[str(k)] = float(v)
        hp = cfg.get("hyperparams") if isinstance(cfg.get("hyperparams"), Mapping) else cfg
        if isinstance(hp, Mapping):
            if isinstance(hp.get("rollouts"), (int, float)):
                self.rollouts = max(1, min(24, int(hp["rollouts"])))
            if isinstance(hp.get("turns_ahead"), (int, float)):
                self.turns_ahead = max(1, min(3, int(hp["turns_ahead"])))
            if isinstance(hp.get("max_candidates"), (int, float)):
                self.max_candidates = max(2, min(16, int(hp["max_candidates"])))
            if isinstance(hp.get("prior_tiebreak"), (int, float)):
                self.prior_tiebreak = max(0.0, min(2.0, float(hp["prior_tiebreak"])))
            if isinstance(hp.get("temperature"), (int, float)):
                self.temperature = max(0.0, min(1.0, float(hp["temperature"])))
            if isinstance(hp.get("goal_scale"), (int, float)):
                self.goal_scale = max(0.5, min(30.0, float(hp["goal_scale"])))
            if isinstance(hp.get("vp_weight"), (int, float)):
                self.vp_weight = max(0.0, min(6.0, float(hp["vp_weight"])))

    def _snapshot(self, view: Mapping[str, Any]) -> Snapshot:
        return self._base._snapshot(view)

    def policy_summary(self, snap: Optional[Snapshot] = None) -> dict[str, Any]:
        summary = self._base.policy_summary(snap)
        summary["model"] = self.model_id
        summary["rollouts"] = self.rollouts
        summary["activeGoals"] = [g.id for g in self.evaluator.active_goals]
        return summary

    def act(self, view: Mapping[str, Any]) -> Optional[Command]:
        pending = view.get("pending")
        if not pending or pending.get("waiting") or int(pending.get("seat", -1)) != self.seat:
            return None
        if int(view.get("seat", -1)) != self.seat:
            raise ValueError(
                f"agent for seat {self.seat} was handed seat {view.get('seat')}'s view"
            )
        kind = str(pending.get("kind", ""))
        options = list(pending.get("options") or ())
        if not options:
            return None
        if kind not in STRATEGIC_KINDS:
            return self._base.act(view)

        self._base._start_clock()
        snap = self._base._snapshot(view)
        self._base._los = {}
        self._base._observe(snap)
        self.stats[kind] = self.stats.get(kind, 0) + 1

        cands = enumerate_candidates(
            self._base, snap, pending, options, max_candidates=self.max_candidates
        )
        if len(cands) == 1:
            return cands[0].command

        norm_priors = normalize_priors(cands)
        root_info = self.evaluator.snapshot_root(snap, self.seat, self.catalogue)

        if kind == "deploy":
            base_sim = TacticalSimState.from_snapshot(
                snap, self.catalogue, self.rng, determinize=False
            )
            values: list[float] = []
            for idx, cand in enumerate(cands):
                sim = base_sim.clone()
                sim.apply_command(self.seat, cand.command)
                ev = self.evaluator.evaluate_from_snapshot(
                    root_info, sim.to_snapshot(self.seat), self.seat, self.catalogue
                )
                values.append(ev + max(0.35, self.prior_tiebreak) * norm_priors[idx])
            pick = S.softmax_pick(values, self.temperature * 0.5, self.rng)
            return cands[pick].command

        rollout_seeds = [self.rng.randrange(1, 2**30) for _ in range(self.rollouts)]
        base_worlds = [
            TacticalSimState.from_snapshot(
                snap,
                self.catalogue,
                random.Random(s),
                seen_enemy_keys=self._base._seen,
                determinize=True,
            )
            for s in rollout_seeds
        ]

        turns = self.turns_ahead if kind == "commit_actions" else 1
        deadline = (
            time.monotonic() + self.params.think_ms / 1000.0
            if self.params.think_ms > 0
            else float("inf")
        )

        # Precompute immediate 1-step goal alignment for each candidate so MC-Goal
        # combines razor-sharp immediate goal progress with multi-step MC rollout value.
        _, _, root_rows = root_info
        active_rows = [(g, w, act_r) for g, w, act_r, _ in root_rows if act_r > 0.0]
        raw_aligns: list[float] = []
        base_det = base_worlds[0]
        for cand in cands:
            sim1 = base_det.clone()
            sim1.apply_command(self.seat, cand.command)
            next_s = sim1.to_snapshot(self.seat)
            al = 0.0
            for g, w, act_r in active_rows:
                al += w * act_r * g.action_alignment(snap, self.seat, cand.command, next_s, self.catalogue)
            raw_aligns.append(al)
        if raw_aligns:
            lo_a, hi_a = min(raw_aligns), max(raw_aligns)
            span_a = hi_a - lo_a
            norm_aligns = [
                (2.0 * ((a - lo_a) / span_a) - 1.0) if span_a > 1e-9 else 0.0
                for a in raw_aligns
            ]
        else:
            norm_aligns = [0.0 for _ in cands]

        values = []
        for idx, cand in enumerate(cands):
            if idx >= 2 and time.monotonic() >= deadline:
                break
            acc = 0.0
            n_done = 0
            for r_idx, world in enumerate(base_worlds):
                if n_done >= 1 and idx >= 2 and time.monotonic() >= deadline:
                    break
                sim = world.clone()
                sim.apply_command(self.seat, cand.command)
                sim.rollout(turns, random.Random(rollout_seeds[r_idx] ^ (idx * 2654435761 & 0xFFFFFFFF)))
                end_snap = sim.to_snapshot(self.seat)
                acc += self.evaluator.evaluate_from_snapshot(
                    root_info, end_snap, self.seat, self.catalogue
                )
                n_done += 1
            mean_val = acc / max(1, n_done)
            values.append(
                0.65 * mean_val + 0.35 * norm_aligns[idx] + self.prior_tiebreak * norm_priors[idx]
            )

        cands = cands[: len(values)]
        eff_temp = 0.0 if (self.params.temperature <= 0.0 and self.params.move_temperature <= 0.0) else self.temperature
        pick = S.softmax_pick(values, eff_temp, self.rng)
        return cands[pick].command

    def export_config(self) -> dict[str, Any]:
        return {
            "activeGoals": [g.id for g in self.evaluator.active_goals],
            "goalWeights": self.evaluator.export_weights(),
            "hyperparams": {
                "rollouts": self.rollouts,
                "turns_ahead": self.turns_ahead,
                "max_candidates": self.max_candidates,
                "prior_tiebreak": round(self.prior_tiebreak, 4),
                "temperature": round(self.temperature, 4),
                "goal_scale": round(self.goal_scale, 4),
                "vp_weight": round(self.vp_weight, 4),
            },
        }

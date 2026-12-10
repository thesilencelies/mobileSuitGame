"""Goal-Oriented AI agent for NetFrame.

Identifies which strategic sub-goals from ``playtest.ai.goals`` are currently
active on the board, projects each legal candidate command through the
isolated ``TacticalSimState`` one step ahead, and picks the action that
maximizes weighted progress toward the active sub-goals (blended with a
tunable heuristic prior).

Supports configurable active sub-goal subsets (``active_goal_ids``) and
priority weights (``goal_weights``) persisted in
``playtest/ai/model_params/goal_oriented.json`` so genetic meta-training can
evolve both which sub-goals are active and their relative priorities.

Strictly isolated: imports only stdlib, ``..engine.types``, and sibling
``playtest.ai.*`` modules.
"""

from __future__ import annotations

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
from .view import Snapshot


class GoalOrientedAgent:
    """Extensible sub-goal policy agent compatible with NetFrame's Agent contract."""

    model_id = "goal_oriented"
    model_name = "Goal-Oriented"
    model_description = (
        "Tracks active NetFrame strategic sub-goals (objectives, action economy, "
        "kill conversion, block economy, survival) and picks actions maximizing "
        "weighted progress toward active goals."
    )

    def __init__(
        self,
        seat: int,
        catalogue: Mapping[str, Mapping[str, Any]],
        params: AIParams | PolicyBundle | Mapping[str, Any] | None = None,
        seed: int = 0,
        name: str = "goal_oriented",
        decks: Optional[Sequence[str]] = None,
        learned_policies: Optional[LearnedPolicyStore] = None,
        *,
        goal_registry: Optional[GoalRegistry] = None,
        active_goal_ids: Optional[Iterable[str]] = None,
        goal_weights: Optional[Mapping[str, float]] = None,
        prior_blend: Optional[float] = None,
        temperature: Optional[float] = None,
        max_candidates: int = 12,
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
        self.rng = random.Random(seed * 17 + 3)
        self.stats: dict[str, int] = self._base.stats

        self.registry: GoalRegistry = (
            goal_registry if goal_registry is not None else DEFAULT_GOAL_REGISTRY
        )
        self.max_candidates = max(2, int(max_candidates))
        self.prior_blend: float = 0.85
        self.temperature: float = 0.25
        self.goal_weights: dict[str, float] = self.registry.default_weights(include_extended=True)
        self.active_goals_list: list[SubGoal] = self.registry.all_goals(include_extended=False)
        self.params_version: int = 0

        # 1. Load saved model params if available
        if load_saved_params:
            cand_path = Path(params_path) if params_path is not None else default_model_params_path(self.model_id)
            saved = load_model_params(cand_path)
            if saved:
                self._apply_model_config(saved)
                self.params_version = int(saved.get("version", 1))

        # 2. Apply any modelConfig embedded in params dict (from API / arena / GA)
        if isinstance(params, Mapping) and isinstance(params.get("modelConfig"), Mapping):
            self._apply_model_config(params["modelConfig"])

        # 3. Apply explicit constructor overrides
        if active_goal_ids is not None:
            self.active_goals_list = self.registry.get_by_ids(active_goal_ids)
        if goal_weights:
            for k, v in goal_weights.items():
                if isinstance(v, (int, float)):
                    self.goal_weights[str(k)] = max(GOAL_WEIGHT_MIN, min(GOAL_WEIGHT_MAX, float(v)))
        if prior_blend is not None:
            self.prior_blend = max(0.0, min(4.0, float(prior_blend)))
        if temperature is not None:
            self.temperature = max(0.0, min(2.0, float(temperature)))

    def _apply_model_config(self, cfg: Mapping[str, Any]) -> None:
        if isinstance(cfg.get("activeGoals"), (list, tuple)):
            picked = self.registry.get_by_ids(cfg["activeGoals"])
            if picked:
                self.active_goals_list = picked
        if isinstance(cfg.get("goalWeights"), Mapping):
            for k, v in cfg["goalWeights"].items():
                if isinstance(v, (int, float)):
                    self.goal_weights[str(k)] = max(GOAL_WEIGHT_MIN, min(GOAL_WEIGHT_MAX, float(v)))
        hp = cfg.get("hyperparams") if isinstance(cfg.get("hyperparams"), Mapping) else cfg
        if isinstance(hp, Mapping):
            if isinstance(hp.get("prior_blend"), (int, float)):
                self.prior_blend = max(0.0, min(4.0, float(hp["prior_blend"])))
            if isinstance(hp.get("temperature"), (int, float)):
                self.temperature = max(0.0, min(2.0, float(hp["temperature"])))
            if isinstance(hp.get("max_candidates"), (int, float)):
                self.max_candidates = max(2, min(24, int(hp["max_candidates"])))

    def _snapshot(self, view: Mapping[str, Any]) -> Snapshot:
        return self._base._snapshot(view)

    def policy_summary(self, snap: Optional[Snapshot] = None) -> dict[str, Any]:
        summary = self._base.policy_summary(snap)
        summary["model"] = self.model_id
        summary["activeGoals"] = [g.id for g in self.active_goals_list]
        return summary

    def active_goals(self, snap: Snapshot) -> list[tuple[SubGoal, float, float]]:
        out: list[tuple[SubGoal, float, float]] = []
        for g in self.active_goals_list:
            act = g.is_active(snap, self.seat, self.catalogue)
            if act > 0.0:
                w = self.goal_weights.get(g.id, g.default_weight)
                out.append((g, act, w))
        return out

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

        active = self.active_goals(snap)
        if not active:
            return cands[0].command

        norm_priors = normalize_priors(cands)
        base_sim = TacticalSimState.from_snapshot(
            snap, self.catalogue, self.rng,
            seen_enemy_keys=self._base._seen,
            determinize=False,
        )

        # Compute raw goal scores + blend with normalized heuristic prior
        deadline = (
            time.monotonic() + self.params.think_ms / 1000.0
            if self.params.think_ms > 0
            else float("inf")
        )
        scores: list[float] = []
        for idx, cand in enumerate(cands):
            if idx >= 4 and time.monotonic() >= deadline:
                break
            sim = base_sim.clone()
            sim.apply_command(self.seat, cand.command)
            next_snap = sim.to_snapshot(self.seat)

            goal_total = 0.0
            for g, act_val, w in active:
                align = g.action_alignment(snap, self.seat, cand.command, next_snap, self.catalogue)
                goal_total += w * act_val * align
            scores.append(goal_total + self.prior_blend * 3.0 * norm_priors[idx])

        cands = cands[: len(scores)]
        eff_temp = (
            self.temperature * 0.45
            if kind in ("move", "choose_block", "attack_target")
            else self.temperature
        )
        if self.params.temperature <= 0.0 and self.params.move_temperature <= 0.0:
            eff_temp = 0.0
        pick = S.softmax_pick(scores, eff_temp, self.rng)
        return cands[pick].command

    def export_config(self) -> dict[str, Any]:
        return {
            "activeGoals": [g.id for g in self.active_goals_list],
            "goalWeights": {
                g.id: round(float(self.goal_weights.get(g.id, g.default_weight)), 4)
                for g in self.active_goals_list
            },
            "hyperparams": {
                "prior_blend": round(self.prior_blend, 4),
                "temperature": round(self.temperature, 4),
                "max_candidates": self.max_candidates,
            },
        }

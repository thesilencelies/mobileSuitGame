"""Determinized Monte Carlo rollout AI agent for NetFrame.

For each strategic decision (``commit_actions``, ``move``, ``attack_target``,
``choose_block``, ``deploy``), prunes legal actions to the top distinct
candidates using the heuristic prior, then runs paired determinized two-sided
rollouts (Common Random Numbers across candidates) through
``TacticalSimState`` to the end of the turn (and optionally into the next
turn) and selects the action that maximizes expected ``BoardEvaluator``
state quality.

Supports configurable ``active_features`` subsets and ``eval_weights``
persisted in ``playtest/ai/model_params/monte_carlo.json`` so genetic
meta-training can permute board-evaluator features and tune weights.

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
from .board_eval import BoardEvaluator
from .candidates import STRATEGIC_KINDS, enumerate_candidates, normalize_priors
from .model_params import default_model_params_path, load_model_params
from .params import AIParams
from .policy import LearnedPolicyStore, PolicyBundle
from .sim import TacticalSimState
from .view import Snapshot


class MonteCarloAgent:
    """Determinized two-sided Monte Carlo rollout estimator agent."""

    model_id = "monte_carlo"
    model_name = "Monte Carlo"
    model_description = (
        "Simulates determinized two-sided rollouts across turn horizons and "
        "picks the action maximizing expected multi-feature board state quality."
    )

    def __init__(
        self,
        seat: int,
        catalogue: Mapping[str, Mapping[str, Any]],
        params: AIParams | PolicyBundle | Mapping[str, Any] | None = None,
        seed: int = 0,
        name: str = "monte_carlo",
        decks: Optional[Sequence[str]] = None,
        learned_policies: Optional[LearnedPolicyStore] = None,
        *,
        rollouts: Optional[int] = None,
        turns_ahead: Optional[int] = None,
        max_candidates: Optional[int] = None,
        prior_tiebreak: Optional[float] = None,
        temperature: Optional[float] = None,
        eval_scale: Optional[float] = None,
        eval_weights: Optional[Mapping[str, float]] = None,
        active_features: Optional[Iterable[str]] = None,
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
        self.rng = random.Random(seed * 31 + 11)
        self.stats: dict[str, int] = self._base.stats

        self.rollouts: int = 4
        self.turns_ahead: int = 2
        self.max_candidates: int = 6
        self.prior_tiebreak: float = 0.48
        self.temperature: float = 0.08
        self.eval_scale: float = 5.0
        self.params_version: int = 0

        loaded_weights: dict[str, float] = {}
        loaded_features: Optional[list[str]] = None

        if load_saved_params:
            cand_path = Path(params_path) if params_path is not None else default_model_params_path(self.model_id)
            saved = load_model_params(cand_path)
            if saved:
                self._ingest_config(saved, loaded_weights)
                if isinstance(saved.get("activeFeatures"), list):
                    loaded_features = [str(f) for f in saved["activeFeatures"]]
                self.params_version = int(saved.get("version", 1))

        if isinstance(params, Mapping) and isinstance(params.get("modelConfig"), Mapping):
            mc_cfg = params["modelConfig"]
            self._ingest_config(mc_cfg, loaded_weights)
            if isinstance(mc_cfg.get("activeFeatures"), list):
                loaded_features = [str(f) for f in mc_cfg["activeFeatures"]]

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
        if eval_scale is not None:
            self.eval_scale = max(0.5, min(25.0, float(eval_scale)))
        if eval_weights:
            for k, v in eval_weights.items():
                if isinstance(v, (int, float)):
                    loaded_weights[str(k)] = float(v)

        resolved_features = list(active_features) if active_features is not None else loaded_features
        self.evaluator = BoardEvaluator(
            loaded_weights or None,
            active_features=resolved_features,
            scale=self.eval_scale,
        )

    def _ingest_config(self, cfg: Mapping[str, Any], weight_sink: dict[str, float]) -> None:
        ew = cfg.get("evalWeights") or cfg.get("weights")
        if isinstance(ew, Mapping):
            for k, v in ew.items():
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
            if isinstance(hp.get("eval_scale"), (int, float)):
                self.eval_scale = max(0.5, min(25.0, float(hp["eval_scale"])))

    def _snapshot(self, view: Mapping[str, Any]) -> Snapshot:
        return self._base._snapshot(view)

    def policy_summary(self, snap: Optional[Snapshot] = None) -> dict[str, Any]:
        summary = self._base.policy_summary(snap)
        summary["model"] = self.model_id
        summary["rollouts"] = self.rollouts
        summary["activeFeatures"] = list(self.evaluator.active_features)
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

        # On deploy, enemy positions are still incomplete; use 1-step evaluation
        # instead of noisy multi-turn combat rollouts.
        if kind == "deploy":
            return self._evaluate_deploy(snap, cands)

        norm_priors = normalize_priors(cands)
        root_eval = self.evaluator.evaluate(snap, self.seat, self.catalogue)

        # Common Random Numbers: build `self.rollouts` shared determinized bases
        # so every candidate is compared against the exact same opponent samples.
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

        # Full multi-turn horizon for planning (`commit_actions`); exact end-of-turn
        # horizon (`turns=1`) for tactical execution (`move`, `attack_target`, `choose_block`)
        # so turn-2 random hand noise never washes out turn-1 objective/LoS precision.
        turns = self.turns_ahead if kind == "commit_actions" else 1
        deadline = (
            time.monotonic() + self.params.think_ms / 1000.0
            if self.params.think_ms > 0
            else float("inf")
        )

        values: list[float] = []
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
                imm_val = self.evaluator.evaluate(sim.to_snapshot(self.seat), self.seat, self.catalogue)
                sim.rollout(turns, random.Random(rollout_seeds[r_idx] ^ (idx * 2654435761 & 0xFFFFFFFF)))
                end_snap = sim.to_snapshot(self.seat)
                end_val = self.evaluator.evaluate(end_snap, self.seat, self.catalogue)
                acc += (0.25 * imm_val + 0.75 * end_val) - 0.35 * root_eval
                n_done += 1
            mean_val = acc / max(1, n_done)
            values.append(mean_val + self.prior_tiebreak * norm_priors[idx])

        cands = cands[: len(values)]
        eff_temp = 0.0 if (self.params.temperature <= 0.0 and self.params.move_temperature <= 0.0) else self.temperature
        pick = S.softmax_pick(values, eff_temp, self.rng)
        return cands[pick].command

    def _evaluate_deploy(self, snap: Snapshot, cands: Sequence[Any]) -> Command:
        norm_priors = normalize_priors(cands)
        base_sim = TacticalSimState.from_snapshot(
            snap, self.catalogue, self.rng, determinize=False
        )
        values: list[float] = []
        for idx, cand in enumerate(cands):
            sim = base_sim.clone()
            sim.apply_command(self.seat, cand.command)
            ev = self.evaluator.evaluate(sim.to_snapshot(self.seat), self.seat, self.catalogue)
            values.append(ev + max(0.35, self.prior_tiebreak) * norm_priors[idx])
        pick = S.softmax_pick(values, self.temperature * 0.5, self.rng)
        return cands[pick].command

    def export_config(self) -> dict[str, Any]:
        return {
            "activeFeatures": list(self.evaluator.active_features),
            "evalWeights": self.evaluator.export_weights(),
            "hyperparams": {
                "rollouts": self.rollouts,
                "turns_ahead": self.turns_ahead,
                "max_candidates": self.max_candidates,
                "prior_tiebreak": round(self.prior_tiebreak, 4),
                "temperature": round(self.temperature, 4),
                "eval_scale": round(self.eval_scale, 4),
            },
        }

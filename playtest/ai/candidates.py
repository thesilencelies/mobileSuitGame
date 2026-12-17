"""Legal candidate enumeration and heuristic prior scoring for NetFrame AI models.

Shared by ``GoalOrientedAgent``, ``MonteCarloAgent``, and
``MonteCarloGoalAgent`` so every model evaluates 100% legal commands built
directly from the seat's redacted ``pending`` view, deduplicated by semantic
action (e.g. duplicate copies of the same card in hand), and pre-ranked with
the battle-tested heuristic prior from ``Agent``.

Strictly isolated: imports only stdlib, ``..engine.types``, and sibling
``.agent`` / ``.scoring`` / ``.view`` modules.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Any, Mapping, Sequence

from ..engine.types import ACTIONS_PER_TURN, Command, Pos, ZONES
from . import scoring as S
from .agent import (
    Agent,
    FOCUS_COMMIT_BONUS,
    FOCUS_MOVE_WEIGHT,
    FOCUS_TARGET_WEIGHT,
    FOCUS_ZONE_BONUS,
    GUARD_BREAK_WIDTH,
)
from .view import Snapshot

#: High-leverage tactical decision kinds scored by Goal / MC / MC-Goal models.
STRATEGIC_KINDS: frozenset[str] = frozenset({
    "deploy",
    "commit_actions",
    "move",
    "attack_target",
    "choose_block",
})


@dataclass(frozen=True)
class Candidate:
    """One legal candidate command and its heuristic prior score."""

    command: Command
    prior: float
    semantic_key: str


def normalize_priors(cands: Sequence[Candidate]) -> list[float]:
    """Normalize heuristic prior scores into roughly ``[-1, +1]``."""
    if not cands:
        return []
    vals = [c.prior for c in cands]
    lo, hi = min(vals), max(vals)
    span = hi - lo
    if span <= 1e-9:
        return [0.0 for _ in vals]
    return [2.0 * ((v - lo) / span) - 1.0 for v in vals]


def enumerate_candidates(
    base: Agent,
    snap: Snapshot,
    pending: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    *,
    max_candidates: int = 10,
) -> list[Candidate]:
    """Generate top ``max_candidates`` legal commands with heuristic priors."""
    kind = str(pending.get("kind", ""))
    seat = base.seat

    if kind == "commit_actions":
        return _commit_candidates(base, snap, pending, options, max_candidates)
    if kind == "move":
        return _move_candidates(base, snap, pending, options, max_candidates)
    if kind == "attack_target":
        return _attack_candidates(base, snap, pending, options, max_candidates)
    if kind == "choose_block":
        return _block_candidates(base, snap, pending, options, max_candidates)
    if kind == "deploy":
        return _deploy_candidates(base, snap, pending, options, max_candidates)

    return [
        Candidate(Command(kind, seat, dict(o)), 0.0, f"{kind}:{i}")
        for i, o in enumerate(options[:max_candidates])
    ]


def _commit_candidates(
    base: Agent,
    snap: Snapshot,
    pending: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    max_candidates: int,
) -> list[Candidate]:
    seat = base.seat
    frame = snap.frame(pending.get("frameId"))
    uids = [str(o["uid"]) for o in options]
    keys = [str(o.get("key", "")) for o in options]
    take = min(int(pending.get("pickMax") or ACTIONS_PER_TURN), len(uids))
    if frame is None or take < 1 or len(uids) <= take:
        return [Candidate(Command("commit_actions", seat, {"uids": uids[:take]}), 0.0, "|".join(sorted(keys[:take])))]

    cards = [base.catalogue.get(k) for k in keys]
    live = [i for i, c in enumerate(cards) if c is not None]
    if len(live) < take:
        return [Candidate(Command("commit_actions", seat, {"uids": uids[:take]}), 0.0, "|".join(sorted(keys[:take])))]

    prof = base.opponent_profile(snap)
    params = base.params_for(frame, snap)
    reloading = base._reloading(frame)
    pressure = base._pressure(snap, frame, prof)

    enemies = [e for e in snap.enemies() if e.pos is not None]
    min_e = min((snap.distance(frame.pos, e.pos) for e in enemies), default=8) if frame.pos else 8

    # Fast single-card prior score for pre-filtering large hands (e.g. take==3)
    enemy_tokens = [t for t in snap.tokens if t.alive and t.pos is not None and t.max_hp > 0 and t.owner != seat]
    min_tok = min((snap.distance(frame.pos, t.pos) for t in enemy_tokens), default=99) if frame.pos else 99
    min_tgt = min(min_e, min_tok)
    card_scores: dict[int, float] = {}
    for i in live:
        c = cards[i]
        assert c is not None
        u = S.card_utility_value(c, frame, snap, params)
        atk = sum(c.attacks.values())
        blk = sum(min(2, v) for v in c.blocks.values())
        rng = max(1, c.max_range) + S.effective_movement_budget(frame, c)
        if frame.name in S.RANGE_BONUS_FRAMES and c.is_ranged:
            rng += S.RANGE_BONUS_FRAMES[frame.name]
        # Feint deals zero damage to tokens, so only enemy frames count as targets.
        card_min_tgt = min_e if c.feint else min_tgt
        can_hit = (not c.is_attack) or (card_min_tgt <= rng)
        opp_mult = 1.0 if can_hit else min(params.reach, 0.12)
        eff_atk = (S.FORCE_WEIGHT * atk) if c.feint else (params.aggression * atk)
        sc = u + eff_atk * opp_mult + params.defense * blk * 0.7 * (0.4 + 0.6 * pressure)
        if c.is_attack and not can_hit:
            sc -= 1.4  # sharply penalize committing an attack that has no reachable target
        if c.group in reloading and c.is_attack:
            sc -= 4.0
        if c.key in S.ACTION_ECONOMY:
            sc += 2.2 * params.tempo * S.ACTION_ECONOMY[c.key]
        if c.summons:
            sc += 1.6 * params.tempo
        card_scores[i] = sc

    # Deduplicate by sorted card-key combination so duplicate copies don't crowd max_candidates
    best_by_key: dict[str, Candidate] = {}
    plan = base.team_plan(snap)
    focus_target = snap.frame(plan.target_id) if (plan is not None and plan.target_id) else None

    for combo in combinations(live, take):
        ckeys = tuple(sorted(keys[i] for i in combo))
        sem_key = "|".join(ckeys)
        if sem_key in best_by_key:
            continue
        combo_cards = [cards[i] for i in combo if cards[i] is not None]
        # Pair-aware prior: sum single-card utilities + pair coverage + init split + survival
        prior = sum(card_scores[i] for i in combo)
        # Zone block coverage across the pair
        cov_zones = {z for c in combo_cards for z in c.block_zones}
        prior += 0.55 * params.defense * len(cov_zones) * (0.4 + 0.6 * pressure)
        # Survival check on stripped zones
        stripped = [z for z in ZONES if frame.is_stripped(z)]
        if stripped:
            cov_s = sum(1 for z in stripped if any(c.blocks.get(z, 0) > 0 for c in combo_cards))
            has_fast_escape = any(c.card_type == "booster" and c.init >= 7 for c in combo_cards)
            prior += 1.8 * params.caution * cov_s + (1.4 if has_fast_escape else 0.0)
        # Pair movement assisting a slower attack
        tot_mov = sum(S.effective_movement_budget(frame, c) for c in combo_cards)
        for c in combo_cards:
            if c.is_attack and not c.feint and c.group not in reloading:
                rng = max(1, c.max_range)
                if frame.name in S.RANGE_BONUS_FRAMES and c.is_ranged:
                    rng += S.RANGE_BONUS_FRAMES[frame.name]
                if min_e <= rng + tot_mov:
                    prior += 0.45 * sum(c.attacks.values())
                if focus_target is not None and focus_target.pos is not None and frame.pos is not None:
                    df = snap.distance(frame.pos, focus_target.pos)
                    if df <= rng + tot_mov:
                        prior += FOCUS_COMMIT_BONUS * 0.4
                        if plan and plan.zone and c.attacks.get(plan.zone, 0) > 0:
                            prior += FOCUS_ZONE_BONUS * 0.4
        # Reward fast-feint + slower-heavy-hitter pairing when an enemy is reachable.
        if any(c.feint for c in combo_cards) and any(
            c.is_attack and not c.feint and c.group not in reloading for c in combo_cards
        ):
            fast_feint = max((c.init for c in combo_cards if c.feint), default=0)
            slow_hit = min(
                (c.init for c in combo_cards if c.is_attack and not c.feint and c.group not in reloading),
                default=99,
            )
            if fast_feint > slow_hit and min_e <= 2 + tot_mov:
                prior += 0.55
        cmd = Command("commit_actions", seat, {"uids": [uids[i] for i in combo]})
        best_by_key[sem_key] = Candidate(cmd, prior, sem_key)

    ranked = sorted(best_by_key.values(), key=lambda c: c.prior, reverse=True)
    return ranked[:max(1, max_candidates)]


def _move_candidates(
    base: Agent,
    snap: Snapshot,
    pending: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    max_candidates: int,
) -> list[Candidate]:
    seat = base.seat
    frame = snap.frame(pending.get("frameId"))
    if frame is None:
        return [
            Candidate(Command("move", seat, {"x": int(o["x"]), "y": int(o["y"])}), 0.0, f"{o['x']},{o['y']}")
            for o in options[:max_candidates]
        ]
    prof = base.opponent_profile(snap)
    params = base.params_for(frame, snap)
    primary = base._resolving_card(snap, frame)
    primary_uid = base._resolving_uid(frame, primary)
    attack_done = base._primary_attack_done(snap, frame, primary)
    others = [
        c for c in (
            base.card(ref.key)
            for ref in frame.committed
            if ref.key and ref.uid != primary_uid and not ref.resolved
        ) if c is not None
    ]
    tiles = [Pos(int(o["x"]), int(o["y"])) for o in options]
    cap = max(max_candidates * 2, min(base.move_candidates, 24))
    if len(tiles) > cap:
        tiles = base._prerank(
            snap, frame, tiles, (None if attack_done else primary), others, params,
            limit=cap,
        )

    focus_id, focus_weight = base._focus_weight(base.team_plan(snap), FOCUS_MOVE_WEIGHT, frame)
    plan = base.objective_plan(snap)
    cands: list[Candidate] = []
    invert = frame.seat != seat
    for tile in tiles:
        val = S.position_value(
            snap, frame, tile, prof, params,
            cards=others, primary=primary, primary_attack_done=attack_done,
            los_cache=base._los,
            focus_id=focus_id, focus_weight=focus_weight,
            plan=plan,
        )
        if invert:
            val = -val
        cands.append(Candidate(Command("move", seat, {"x": tile.x, "y": tile.y}), val, f"{tile.x},{tile.y}"))
    cands.sort(key=lambda c: c.prior, reverse=True)
    return cands[:max(1, max_candidates)]


def _attack_candidates(
    base: Agent,
    snap: Snapshot,
    pending: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    max_candidates: int,
) -> list[Candidate]:
    seat = base.seat
    frame = snap.frame(pending.get("frameId"))
    card = base._resolving_card(snap, frame)
    prof = base.opponent_profile(snap)
    if frame is None or card is None:
        return [
            Candidate(Command("attack_target", seat, {"kind": str(o["kind"]), "id": str(o["id"])}), 0.0, f"{o['kind']}:{o['id']}")
            for o in options[:max_candidates]
        ]
    fparams = base.params_for(frame, snap)
    focus_id, focus_weight = base._focus_weight(base.team_plan(snap), FOCUS_TARGET_WEIGHT, frame)
    cands: list[Candidate] = []
    for option in options:
        zones = {str(z): int(d) for z, d in (option.get("zones") or {}).items()}
        kind = str(option.get("kind"))
        tid = str(option.get("id"))
        if kind == "frame":
            target = snap.frame(tid)
            if target is None:
                val = 0.0
            else:
                distance = snap.distance(frame.pos, target.pos) if (frame.pos and target.pos) else None
                delta_elev = (snap.elevation(frame.pos) - snap.elevation(target.pos)) if (frame.pos and target.pos) else 0
                exp_blk, _ = S.inferred_tactical_expectations(frame, target, cur_dist=distance, delta_elev=delta_elev)
                val = S.zone_attack_value(card, zones, target, prof, fparams, expected_block=exp_blk, actor=frame)
                if target.id == focus_id:
                    val *= 1.0 + focus_weight
        else:
            token = next((t for t in snap.tokens if t.id == tid), None)
            if token is None or frame.pos is None:
                val = 0.0
            elif token.kind == "image":
                val = S.image_value(snap, frame, card, token, prof, fparams)
            else:
                val = S.token_value(snap, frame, card, frame.pos, token, fparams)
        cands.append(Candidate(Command("attack_target", seat, {"kind": kind, "id": tid}), val, f"{kind}:{tid}"))
    cands.sort(key=lambda c: c.prior, reverse=True)
    return cands[:max(1, max_candidates)]


def _block_candidates(
    base: Agent,
    snap: Snapshot,
    pending: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    max_candidates: int,
) -> list[Candidate]:
    seat = base.seat
    frame = snap.frame(pending.get("frameId"))
    hector_free = frame is not None and frame.name == "Hector MkI" and not base._hector_used(snap, frame)
    guard_break = base._incoming_is_guard_break(snap)
    cands: list[Candidate] = []
    for option in options:
        card = base.card(option.get("key"))
        zones = [str(z) for z in (option.get("zones") or ZONES)]
        uid = str(option["uid"])
        if card is None:
            cost = 10.0
        else:
            width = GUARD_BREAK_WIDTH * max(0, sum(1 for z in zones if card.blocks.get(z, 0) > 0) - 1) if guard_break else 0.0
            if any(card.blocks.get(z, 0) >= 2 for z in zones):
                cost = -2.0 - width
            else:
                raw_cost = base._card_loss(snap, frame, card, option)
                cost = (raw_cost * 0.1 - 1.0 if hector_free else raw_cost) - width
        cands.append(Candidate(Command("choose_block", seat, {"uid": uid}), -cost, uid))
    cands.sort(key=lambda c: c.prior, reverse=True)
    return cands[:max(1, max_candidates)]


def _deploy_candidates(
    base: Agent,
    snap: Snapshot,
    pending: Mapping[str, Any],
    options: Sequence[Mapping[str, Any]],
    max_candidates: int,
) -> list[Candidate]:
    seat = base.seat
    params = base.params
    use_roles = base._has_per_frame_policies()
    fpolicies = base.frame_policies(snap) if use_roles else {}
    synergy = max(0.0, float(params.role_synergy)) if use_roles else 0.0
    plan = S.plan_objectives(
        snap, params, frames=list(snap.mine()),
        frame_policies=(fpolicies if use_roles else None),
    )
    placed_by_id = {f.id: f.pos for f in snap.mine() if f.pos is not None}
    mid_x = ((snap.board.width - 1) / 2.0) if snap.board is not None else 5.5
    multi_frame = len({str(o.get("frame")) for o in options}) > 1

    cands: list[Candidate] = []
    for option in options:
        fid = str(option.get("frame"))
        frame = snap.frame(fid)
        tile = Pos(int(option["x"]), int(option["y"]))
        fp = fpolicies.get(fid)
        fparams = fp.params if fp is not None else params
        placed = [p for oid, p in placed_by_id.items() if oid != fid]
        val = S.terrain_value(snap, tile, fparams)
        if frame is not None:
            val += S.objective_value(snap, frame, tile, fparams, plan)
        obj_idx = plan.assigned.get(fid)
        if obj_idx is None and synergy > 0:
            obj_idx = plan.preferred.get(fid)
        if obj_idx is not None and 0 <= obj_idx < len(snap.objectives):
            goals = S.objective_goals(snap, snap.objectives[obj_idx])
            if goals:
                lat_gap = min(abs(tile.x - g.x) for g in goals)
                lat_w = 0.15 * (fp.objective_affinity if (fp and synergy > 0) else 1.0)
                val -= lat_w * min(lat_gap, 6)
        if synergy > 0 and fp is not None:
            cd = abs(tile.x - mid_x) / max(1.0, mid_x)
            if fp.frontline > 1.1:
                val += 0.25 * min(1.5, synergy) * (1.0 - cd)
            elif fp.frontline < 0.85:
                val += 0.15 * min(1.5, synergy) * cd
            if multi_frame:
                val += 0.35 * min(1.5, synergy) * (fp.frontline - 1.0)
        if placed:
            gap = min(snap.distance(tile, p) for p in placed)
            val -= 0.6 * abs(gap - 3)
        cmd = Command("deploy", seat, {"frame": fid, "x": tile.x, "y": tile.y})
        cands.append(Candidate(cmd, val, f"{fid}@{tile.x},{tile.y}"))
    cands.sort(key=lambda c: c.prior, reverse=True)
    return cands[:max(1, max_candidates)]

"""Fast, strictly-isolated, view-based determinized tactical simulator.

Used by ``MonteCarloAgent``, ``MonteCarloGoalAgent``, and ``GoalOrientedAgent``
to project candidate commands and run two-sided multi-turn rollouts without
ever touching ``playtest.engine.state`` or leaking hidden information.

How it works:
1. ``TacticalSimState.from_snapshot(snap, catalogue, rng)`` builds a lightweight
   mutable world directly from the seat's redacted ``Snapshot``.
2. Hidden opponent cards (face-down committed cards and unobserved enemy hands)
   are **determinized** by sampling plausible cards from each opponent frame's
   public faction pool (biased toward cards already revealed in the game log).
3. ``apply_command(seat, cmd)`` applies any candidate player/AI command
   (``deploy``, ``commit_actions``, ``move``, ``attack_target``, ``choose_block``,
   ``effect_choice``, ``resolve_order``, ``move_token``, ``place_objective``,
   ``choose_frame``, ``echo_card``).
4. ``rollout(turns_ahead, rng)`` resolves remaining actions in the current turn
   in initiative order (movement toward best objective/target, ranged/melee
   combat with LoS, elevation shift, compulsory blocking, kills, drones,
   hazards, end-of-turn objective scoring) and simulates up to ``turns_ahead``
   additional turns with two-sided fast heuristic card commits & resolution.
5. ``to_snapshot(seat)`` wraps the simulated state back into a lightweight
   ``Snapshot``-compatible object so ``BoardEvaluator`` and
   ``GoalStateEvaluator`` score endpoints directly.

Strictly isolated: imports only stdlib, ``..engine.board``, ``..engine.hazards``,
``..engine.types``, and sibling ``.view`` / ``.scoring`` modules.
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from ..engine.board import Board
from ..engine.hazards import hazard_for
from ..engine.types import Command, Pos, TURNS_PER_GAME, ZONES
from . import scoring as S
from .view import (
    _TOKEN_OBJECTIVE,
    CardInfo,
    CardRef,
    Catalogue,
    FrameView,
    ObjectiveView,
    Snapshot,
    TokenView,
)


@dataclass
class SimFrame:
    id: str
    seat: int
    name: str
    faction: str
    pos: Optional[Pos]
    elev: int
    alive: bool
    armour: dict[str, int]
    damage: dict[str, int]
    last_hit: dict[str, bool]
    movement: int
    shields: int
    statuses: dict[str, int]
    committed: list[CardRef]
    on_field: list[CardRef]
    aside: list[tuple[str, str]]
    hand: list[tuple[str, str]]
    deck_count: int
    discard_count: int
    cloaked: bool = False

    def clone(self) -> "SimFrame":
        return SimFrame(
            id=self.id,
            seat=self.seat,
            name=self.name,
            faction=self.faction,
            pos=self.pos,
            elev=self.elev,
            alive=self.alive,
            armour=dict(self.armour),
            damage=dict(self.damage),
            last_hit=dict(self.last_hit),
            movement=self.movement,
            shields=self.shields,
            statuses=dict(self.statuses),
            committed=[
                CardRef(c.uid, c.key, c.resolved, c.face_down, c.echo, c.exhausted)
                for c in self.committed
            ],
            on_field=[
                CardRef(c.uid, c.key, c.resolved, c.face_down, c.echo, c.exhausted)
                for c in self.on_field
            ],
            aside=list(self.aside),
            hand=list(self.hand),
            deck_count=self.deck_count,
            discard_count=self.discard_count,
            cloaked=self.cloaked,
        )

    def remaining(self, zone: str) -> int:
        return max(0, int(self.armour.get(zone, 0)) - int(self.damage.get(zone, 0)))

    def is_stripped(self, zone: str) -> bool:
        return bool(self.last_hit.get(zone)) or self.remaining(zone) <= 0

    def to_frame_view(self) -> FrameView:
        return FrameView(
            id=self.id,
            seat=self.seat,
            name=self.name,
            faction=self.faction,
            pos=self.pos,
            elev=self.elev,
            alive=self.alive,
            armour=dict(self.armour),
            damage=dict(self.damage),
            last_hit=dict(self.last_hit),
            movement=self.movement,
            shields=self.shields,
            statuses=dict(self.statuses),
            committed=[
                CardRef(c.uid, c.key, c.resolved, c.face_down, c.echo, c.exhausted)
                for c in self.committed
            ],
            on_field=[
                CardRef(c.uid, c.key, c.resolved, c.face_down, c.echo, c.exhausted)
                for c in self.on_field
            ],
            aside=list(self.aside),
            deck_count=self.deck_count,
            discard_count=self.discard_count,
            hand=list(self.hand),
            cloaked=self.cloaked,
        )


class SimSnapshot(Snapshot):
    """Lightweight Snapshot wrapper built directly from ``TacticalSimState``."""

    def __init__(
        self,
        *,
        seat: int,
        turn: int,
        phase: str,
        priority: int,
        over: bool,
        vp: Mapping[str, int],
        board: Optional[Board],
        frames: dict[str, FrameView],
        objectives: list[ObjectiveView],
        tokens: list[TokenView],
    ) -> None:
        self.raw = {}
        self.seat = seat
        self.turn = turn
        self.phase = phase
        self.priority = priority
        self.over = over
        self.pending = None
        self.log = ()
        self.vp = dict(vp)
        self.resolving = None
        self.board = board
        self.objectives = objectives
        self.tokens = tokens
        self.frames = frames


class TacticalSimState:
    """Fast determinized NetFrame tactical simulator built purely from a Snapshot."""

    def __init__(
        self,
        *,
        board: Optional[Board],
        catalogue: Catalogue,
        frames: dict[str, SimFrame],
        objectives: list[ObjectiveView],
        tokens: list[TokenView],
        vp: dict[int, int],
        turn: int,
        phase: str,
        priority: int,
        over: bool,
        pending: Optional[Mapping[str, Any]],
        faction_pools: dict[str, list[CardInfo]],
        resolving: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.board = board
        self.catalogue = catalogue
        self.frames = frames
        self.objectives = objectives
        self.tokens = tokens
        self.vp = vp
        self.turn = turn
        self.phase = phase
        self.priority = priority
        self.over = over
        self.pending = pending
        self._faction_pools = faction_pools
        self.resolving = resolving
        self._next_uid = 9000

    @classmethod
    def from_snapshot(
        cls,
        snap: Snapshot,
        catalogue: Catalogue,
        rng: random.Random,
        *,
        seen_enemy_keys: Sequence[str] = (),
        determinize: bool = True,
    ) -> "TacticalSimState":
        """Build a determinized simulator state purely from ``snap``."""
        faction_pools: dict[str, list[CardInfo]] = {}
        seen_cards = [catalogue.get(k) for k in seen_enemy_keys if catalogue.get(k) is not None]

        frames: dict[str, SimFrame] = {}
        for fid, f in snap.frames.items():
            sf = SimFrame(
                id=f.id,
                seat=f.seat,
                name=f.name,
                faction=f.faction,
                pos=f.pos,
                elev=f.elev,
                alive=f.alive,
                armour=dict(f.armour),
                damage=dict(f.damage),
                last_hit=dict(f.last_hit),
                movement=f.movement,
                shields=f.shields,
                statuses=dict(f.statuses),
                committed=[
                    CardRef(c.uid, c.key, c.resolved, c.face_down, c.echo, c.exhausted)
                    for c in f.committed
                ],
                on_field=[
                    CardRef(c.uid, c.key, c.resolved, c.face_down, c.echo, c.exhausted)
                    for c in f.on_field
                ],
                aside=list(f.aside),
                hand=list(f.hand),
                deck_count=f.deck_count,
                discard_count=f.discard_count,
                cloaked=f.cloaked,
            )
            if determinize and f.seat != snap.seat and f.alive:
                pool = faction_pools.get(f.faction)
                if pool is None:
                    raw_pool = catalogue.playable_for(f.faction)
                    if f.name in S.NO_RANGED_FRAMES:
                        raw_pool = [c for c in raw_pool if not c.is_ranged]
                    pool = raw_pool or list(catalogue.cards.values())
                    faction_pools[f.faction] = pool
                # Determinize any face-down committed / on-field cards for this enemy
                weighted = list(pool)
                if seen_cards:
                    fac_seen = [c for c in seen_cards if not c.faction or c.faction == f.faction]
                    if fac_seen:
                        weighted.extend(fac_seen * 2)
                for ref in sf.committed + sf.on_field:
                    if ref.key is None and weighted:
                        picked = rng.choice(weighted)
                        ref.key = picked.key
                # Sample a plausible hand of 4 cards for future-turn rollouts
                if not sf.hand and weighted:
                    for idx in range(4):
                        picked = rng.choice(weighted)
                        sf.hand.append((f"sim_h_{fid}_{idx}", picked.key))
            frames[fid] = sf

        objectives = [
            ObjectiveView(
                name=o.name,
                owner=o.owner,
                defend=o.defend,
                attack=o.attack,
                tiles=o.tiles,
                status=o.status,
                scorer=o.scorer,
                settled=o.settled,
                card_tiles=o.card_tiles,
                carrier=o.carrier,
                tally=dict(o.tally),
                tally_label=o.tally_label,
            )
            for o in snap.objectives
        ]
        tokens = [
            TokenView(
                id=t.id,
                kind=t.kind,
                pos=t.pos,
                hp=t.hp,
                max_hp=t.max_hp,
                alive=t.alive,
                carrier=t.carrier,
                owner=t.owner,
                moves=t.moves,
                frame=t.frame,
                real=t.real,
                damage_reduction=t.damage_reduction,
            )
            for t in snap.tokens
        ]
        vp = {
            0: int(snap.vp.get("0", snap.vp.get(0, 0)) or 0),
            1: int(snap.vp.get("1", snap.vp.get(1, 0)) or 0),
        }
        return cls(
            board=snap.board,
            catalogue=catalogue,
            frames=frames,
            objectives=objectives,
            tokens=tokens,
            vp=vp,
            turn=int(snap.turn),
            phase=str(snap.phase),
            priority=int(snap.priority),
            over=bool(snap.over),
            pending=snap.pending,
            faction_pools=faction_pools,
            resolving=snap.resolving,
        )

    def clone(self) -> "TacticalSimState":
        return TacticalSimState(
            board=self.board,
            catalogue=self.catalogue,
            frames={fid: f.clone() for fid, f in self.frames.items()},
            objectives=[
                ObjectiveView(
                    name=o.name,
                    owner=o.owner,
                    defend=o.defend,
                    attack=o.attack,
                    tiles=o.tiles,
                    status=o.status,
                    scorer=o.scorer,
                    settled=o.settled,
                    card_tiles=o.card_tiles,
                    carrier=o.carrier,
                    tally=dict(o.tally),
                    tally_label=o.tally_label,
                )
                for o in self.objectives
            ],
            tokens=[
                TokenView(
                    id=t.id,
                    kind=t.kind,
                    pos=t.pos,
                    hp=t.hp,
                    max_hp=t.max_hp,
                    alive=t.alive,
                    carrier=t.carrier,
                    owner=t.owner,
                    moves=t.moves,
                    frame=t.frame,
                    real=t.real,
                    damage_reduction=t.damage_reduction,
                )
                for t in self.tokens
            ],
            vp=dict(self.vp),
            turn=self.turn,
            phase=self.phase,
            priority=self.priority,
            over=self.over,
            pending=self.pending,
            faction_pools=self._faction_pools,
            resolving=self.resolving,
        )

    def to_snapshot(self, seat: int) -> SimSnapshot:
        return SimSnapshot(
            seat=seat,
            turn=self.turn,
            phase=self.phase,
            priority=self.priority,
            over=self.over,
            vp={"0": self.vp[0], "1": self.vp[1]},
            board=self.board,
            frames={fid: f.to_frame_view() for fid, f in self.frames.items()},
            objectives=self.objectives,
            tokens=self.tokens,
        )

    def _dist(self, a: Optional[Pos], b: Optional[Pos]) -> int:
        if a is None or b is None:
            return 99
        return max(abs(a.x - b.x), abs(a.y - b.y))

    def _elev(self, pos: Optional[Pos]) -> int:
        if pos is None or self.board is None:
            return 0
        try:
            return self.board.tile(pos).elevation
        except IndexError:
            return 0

    def _occupied(self, exclude: Optional[str] = None) -> frozenset[Pos]:
        out = {
            f.pos for f in self.frames.values()
            if f.alive and f.pos is not None and f.id != exclude
        }
        out |= {
            t.pos for t in self.tokens
            if t.alive and t.pos is not None and (t.kind in ("barricade", "cage") or t.moves)
        }
        return frozenset(out)

    def _has_los(self, a: Pos, b: Pos, flying_target: bool = False) -> bool:
        if self._dist(a, b) <= 1 or self.board is None:
            return True
        occ = self._occupied() - {a, b}
        try:
            return self.board.has_line_of_sight(a, b, occupied=occ, flying_target=flying_target)
        except TypeError:
            return self.board.has_line_of_sight(a, b, occupied=occ)

    def _apply_damage_to_frame(self, victim: SimFrame, zone: str, dmg: int, attacker_seat: int) -> None:
        if not victim.alive or dmg <= 0:
            return
        if victim.shields > 0:
            victim.shields -= 1
            return
        if victim.is_stripped(zone):
            victim.alive = False
            self.vp[attacker_seat] = self.vp.get(attacker_seat, 0) + 1
            # Drop carried objectives/tokens
            for o in self.objectives:
                if o.carrier == victim.id:
                    o.carrier = None
            for t in self.tokens:
                if t.carrier == victim.id:
                    t.carrier = None
            return
        rem = victim.remaining(zone)
        if dmg > rem:
            # Overflow past full remaining armor destroys the frame immediately!
            victim.damage[zone] = victim.armour.get(zone, 0)
            victim.last_hit[zone] = True
            victim.alive = False
            self.vp[attacker_seat] = self.vp.get(attacker_seat, 0) + 1
            for o in self.objectives:
                if o.carrier == victim.id:
                    o.carrier = None
            for t in self.tokens:
                if t.carrier == victim.id:
                    t.carrier = None
        else:
            victim.damage[zone] = victim.damage.get(zone, 0) + dmg
            if victim.remaining(zone) <= 0:
                victim.last_hit[zone] = True

    def _token_enemy_objective(
        self, seat: int, tok: TokenView
    ) -> tuple[bool, Optional[ObjectiveView]]:
        """Return `(is_enemy_target, matching_unsettled_objective)` for `tok`."""
        if not tok.alive or tok.pos is None or tok.max_hp <= 0:
            return False, None
        if tok.kind == "drone":
            return (tok.owner is None or tok.owner != seat), None
        wanted_obj = _TOKEN_OBJECTIVE.get(tok.kind)
        obj = next(
            (o for o in self.objectives if not o.settled and o.name == wanted_obj),
            None,
        )
        if obj is None:
            return False, None
        if tok.owner is not None:
            if tok.owner == seat:
                return False, None
        elif obj.owner == seat:
            return False, None
        return True, obj

    def _sim_landing_zones(
        self,
        attacker: SimFrame,
        card: CardInfo,
        from_pos: Pos,
        victim: SimFrame,
    ) -> dict[str, int]:
        """Exact post-range, post-elevation-shift zones for `card` from `from_pos`."""
        if victim.pos is None:
            return {}
        d = self._dist(from_pos, victim.pos)
        if card.is_ranged:
            if attacker.name in S.NO_RANGED_FRAMES or d <= 1:
                return {}
            bonus = S.RANGE_BONUS_FRAMES.get(attacker.name, 0)
            zones = S.zones_in_range(card, d, bonus)
            if not zones:
                return {}
            if not self._has_los(from_pos, victim.pos, flying_target=(victim.name == "Hannael")):
                return {}
            return zones
        if d != 1:
            return {}
        raw = {z: int(v) for z, v in card.attacks.items() if int(v or 0) > 0}
        if not raw:
            return {}
        elev_diff = self._elev(from_pos) - self._elev(victim.pos)
        return S.elevation_shift(raw, elev_diff)

    def _sim_attack_preview_score(
        self,
        attacker: SimFrame,
        card: CardInfo,
        from_pos: Pos,
        victim: SimFrame,
        carrier_ids: set[str],
    ) -> float:
        """Fast rollout-time tactical value of attacking `victim` from `from_pos`."""
        hits = self._sim_landing_zones(attacker, card, from_pos, victim)
        if not hits:
            return 0.0
        pool = [
            (ref, self.catalogue.get(ref.key))
            for ref in (victim.committed + victim.on_field)
            if ref.key and not (card.close_quarters and ref.resolved)
        ]
        pool = [(ref, bc) for ref, bc in pool if bc is not None]

        # Known super-block check: non-Guard-Break into a super block is 0 value!
        if not card.guard_break:
            if any(bc.blocks.get(z, 0) >= 2 for _, bc in pool for z in hits):
                return 0.0
            normal_hit = [
                (ref, bc) for ref, bc in pool
                if any(bc.blocks.get(z, 0) > 0 for z in hits)
            ]
            if normal_hit:
                # Hitting a super-block card in its non-super zone discards it!
                breaks_super = all(bool(bc.super_block_zones) for _, bc in normal_hit)
                return 2.2 if breaks_super else (0.7 if card.feint else 0.5)
            if card.feint:
                return 0.0
            open_hits = hits
        else:
            super_blocked: set[str] = set()
            for _, bc in pool:
                if any(bc.blocks.get(z, 0) >= 2 for z in hits):
                    for z in hits:
                        if bc.blocks.get(z, 0) > 0:
                            super_blocked.add(z)
            open_hits = {z: d for z, d in hits.items() if z not in super_blocked}
            if not open_hits:
                return 0.0
            # Filter zones covered by known normal blockers
            normal_blocked: set[str] = set()
            broke_super = False
            for _, bc in pool:
                if any(bc.blocks.get(z, 0) >= 2 for z in hits):
                    continue
                cov = [z for z in open_hits if bc.blocks.get(z, 0) > 0]
                if cov:
                    if bc.super_block_zones:
                        broke_super = True
                    normal_blocked.update(cov)
            open_hits = {z: d for z, d in open_hits.items() if z not in normal_blocked}
            if not open_hits:
                return 2.2 if broke_super else 0.6

        if card.feint:
            return 0.0
        sc = float(sum(open_hits.values()))
        for z, dmg in open_hits.items():
            rem = victim.remaining(z)
            if victim.is_stripped(z):
                sc += 6.5
            elif dmg >= rem:
                sc += 2.2
            else:
                arm = max(1, int(victim.armour.get(z, 0) or rem or 1))
                sc += 0.6 * dmg * (max(0, arm - rem) / float(arm))
        if victim.id in carrier_ids:
            sc += 3.0
        return sc

    def _resolve_attack_on_frame(
        self,
        attacker: SimFrame,
        card: CardInfo,
        victim: SimFrame,
    ) -> None:
        if not attacker.alive or not victim.alive or attacker.pos is None or victim.pos is None:
            return
        hits = self._sim_landing_zones(attacker, card, attacker.pos, victim)
        if not hits:
            return

        # Compulsory blocking: loop while any attacked zone remains open and
        # an unused eligible blocker covers it (exact Guard Break & normal rules).
        block_pool = victim.committed + victim.on_field
        blocked_zones: set[str] = set()
        open_zones: set[str] = set(hits.keys())
        used_uids: set[str] = set()
        while open_zones and block_pool:
            best_blk: Optional[tuple[float, int, CardRef, CardInfo, list[str]]] = None
            for idx_b, ref in enumerate(block_pool):
                if ref.uid in used_uids or not ref.key:
                    continue
                if card.close_quarters and ref.resolved:
                    continue
                bc = self.catalogue.get(ref.key)
                if bc is None:
                    continue
                cov = [z for z in open_zones if bc.blocks.get(z, 0) > 0]
                if not cov:
                    continue
                is_super = any(bc.blocks.get(z, 0) >= 2 for z in cov)
                if is_super:
                    cost = -4.0 - 1.2 * len(cov)
                else:
                    cost = (0.0 if ref.resolved else 2.0 + 0.4 * sum(bc.attacks.values()))
                    cost -= 1.2 * len(cov)
                if best_blk is None or cost < best_blk[0]:
                    best_blk = (cost, idx_b, ref, bc, cov)
            if best_blk is None:
                break
            _, _, ref, bc, cov = best_blk
            used_uids.add(ref.uid)
            # Engine rule: super block is kept iff at least one matched zone has >= 2.
            is_super = any(bc.blocks.get(z, 0) >= 2 for z in cov)
            if card.guard_break:
                blocked_zones.update(cov)
                open_zones.difference_update(cov)
            else:
                blocked_zones.update(hits.keys())
                open_zones.clear()
            if not is_super:
                if ref in victim.committed:
                    victim.committed.remove(ref)
                elif ref in victim.on_field:
                    victim.on_field.remove(ref)
                victim.discard_count += 1

        # Feint forces compulsory blocking (above) and deals zero damage.
        if card.feint:
            return

        for z, dmg in hits.items():
            if z in blocked_zones:
                continue
            self._apply_damage_to_frame(victim, z, dmg, attacker.seat)
            if not victim.alive:
                break

    def _step_frame_towards(self, frame: SimFrame, target: Pos, budget: int) -> None:
        if frame.pos is None or budget <= 0 or self.board is None:
            return
        cur = frame.pos
        occ = self._occupied(exclude=frame.id)
        rem = budget
        while rem > 0 and cur != target:
            dx = 0 if target.x == cur.x else (1 if target.x > cur.x else -1)
            dy = 0 if target.y == cur.y else (1 if target.y > cur.y else -1)
            candidates = [
                Pos(cur.x + dx, cur.y + dy),
                Pos(cur.x + dx, cur.y),
                Pos(cur.x, cur.y + dy),
            ]
            moved = False
            for nxt in candidates:
                if nxt == cur:
                    continue
                if not (0 <= nxt.x < self.board.width and 0 <= nxt.y < self.board.height):
                    continue
                if nxt in occ:
                    continue
                t = self.board.tile(nxt)
                if t.impassable:
                    continue
                step_cost = 1 + max(0, t.elevation - self._elev(cur))
                if frame.name == "Hannael":
                    step_cost = 1
                if step_cost <= rem:
                    cur = nxt
                    rem -= step_cost
                    moved = True
                    break
            if not moved:
                break
        frame.pos = cur
        frame.elev = self._elev(cur)
        self._check_carrier_events(frame)

    def _check_carrier_events(self, frame: SimFrame) -> None:
        if not frame.alive or frame.pos is None:
            return
        # Pick up uncarried shiny/relic tokens
        for t in self.tokens:
            if t.alive and not t.carrier and t.kind in ("shiny", "relic") and t.pos == frame.pos:
                t.carrier = frame.id
        # Deliver bomb/carrier objective upon reaching its target tile
        for o in self.objectives:
            if not o.settled and o.carrier == frame.id:
                tiles = o.tiles or o.card_tiles
                if tiles and frame.pos in set(tiles):
                    o.settled = True
                    o.scorer = frame.seat
                    self.vp[frame.seat] = self.vp.get(frame.seat, 0) + o.value_for(frame.seat)

    def _choose_sim_target_tile(self, frame: SimFrame, card: CardInfo) -> Optional[Pos]:
        """Fast heuristic destination target for rollout movement."""
        if frame.pos is None:
            return None
        enemies = [e for e in self.frames.values() if e.seat != frame.seat and e.alive and e.pos is not None]
        # 1. If carrying an objective, head straight to its drop zone
        for o in self.objectives:
            if not o.settled and o.carrier == frame.id:
                tiles = o.tiles or o.card_tiles
                if tiles:
                    return min(tiles, key=lambda t: self._dist(frame.pos, t))

        # 2. Hold an actual pure-control objective tile (`o.tiles` only, NEVER `card_tiles`
        #    and NEVER a siege/carrier objective where standing around scores nothing!).
        for o in self.objectives:
            if o.settled or o.carrier or not o.tiles:
                continue
            has_tokens = any(
                t.alive and _TOKEN_OBJECTIVE.get(t.kind) == o.name for t in self.tokens
            )
            if has_tokens:
                continue
            if frame.pos in set(o.tiles):
                return frame.pos
        best_obj_tile: Optional[Pos] = None
        best_obj_score = -1.0
        for o in self.objectives:
            if o.settled:
                continue
            # Siege / destroyable enemy tokens take priority for non-feint attackers
            if not card.feint:
                for tok in self.tokens:
                    is_tgt, tok_obj = self._token_enemy_objective(frame.seat, tok)
                    if is_tgt and tok_obj is o and tok.pos is not None:
                        d = self._dist(frame.pos, tok.pos)
                        sc = (float(o.value_for(frame.seat)) * 1.35) / (1.0 + 0.35 * d)
                        if sc > best_obj_score:
                            best_obj_score = sc
                            best_obj_tile = tok.pos
            tiles = o.tiles or o.card_tiles
            if not tiles:
                continue
            nearest = min(tiles, key=lambda t: self._dist(frame.pos, t))
            d = self._dist(frame.pos, nearest)
            sc = float(o.value_for(frame.seat)) / (1.0 + 0.45 * d)
            if sc > best_obj_score:
                best_obj_score = sc
                best_obj_tile = nearest

        # 3. Check enemy target if card is an attack (including elevation-aware
        #    adjacent tile selection for melee so rollouts model elevation shifts
        #    and super-block avoidance).
        if card.is_attack and enemies:
            carrier_ids = {o.carrier for o in self.objectives if not o.settled and o.carrier} | {
                t.carrier for t in self.tokens if t.alive and t.carrier
            }
            if card.is_melee and self.board is not None:
                budget = max(0, frame.movement + card.movement)
                occ = self._occupied(exclude=frame.id)
                best_adj: Optional[tuple[float, Pos]] = None
                for e in enemies:
                    if e.pos is None or self._dist(frame.pos, e.pos) > budget + 1:
                        continue
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            if dx == 0 and dy == 0:
                                continue
                            cand = Pos(e.pos.x + dx, e.pos.y + dy)
                            if not (0 <= cand.x < self.board.width and 0 <= cand.y < self.board.height):
                                continue
                            if cand in occ:
                                continue
                            if self.board.tile(cand).impassable:
                                continue
                            # Include elevation climb cost (unless flying or climb-free)
                            # so rollouts accurately predict slow melee whiffs on slopes!
                            climb = 0
                            if not getattr(frame, "flying", False) and not S.card_climb_free(card):
                                climb = max(0, self.board.tile(cand).elevation - self.board.tile(frame.pos).elevation)
                            if self._dist(frame.pos, cand) + climb > budget:
                                continue
                            sc = self._sim_attack_preview_score(frame, card, cand, e, carrier_ids)
                            if sc > 0.0 and (best_adj is None or sc > best_adj[0]):
                                best_adj = (sc, cand)
                if best_adj is not None:
                    return best_adj[1]
            weakest = min(
                enemies,
                key=lambda e: (
                    0 if any(e.is_stripped(z) for z in ZONES) else 1,
                    self._dist(frame.pos, e.pos),
                ),
            )
            d_e = self._dist(frame.pos, weakest.pos)
            rng = max(1, card.max_range)
            if frame.name in S.RANGE_BONUS_FRAMES and card.is_ranged:
                rng += S.RANGE_BONUS_FRAMES[frame.name]
            if d_e > rng and (best_obj_tile is None or d_e - rng <= 3 or any(weakest.is_stripped(z) for z in ZONES)):
                return weakest.pos

        return best_obj_tile

    def _resolve_card_effect_after_move(self, frame: SimFrame, card: CardInfo) -> None:
        """Resolve a card's non-movement effects (summon, economy, pilot/frame, attack) from `frame.pos`."""
        # Summon drone
        if card.summons and frame.pos is not None:
            self._next_uid += 1
            self.tokens.append(
                TokenView(
                    id=f"sim_drone_{self._next_uid}",
                    kind="drone",
                    pos=frame.pos,
                    hp=max(1, card.drone_health),
                    max_hp=max(1, card.drone_health),
                    alive=True,
                    carrier=None,
                    owner=frame.seat,
                    moves=card.drone_movement > 0,
                    frame=frame.id,
                )
            )

        # Action economy / tempo cards
        if card.key in S.ACTION_ECONOMY:
            frame.statuses["hyper"] = frame.statuses.get("hyper", 0) + 1
            frame.statuses["_econ_played"] = frame.statuses.get("_econ_played", 0) + 1
        elif len(card.initiative) >= 2:
            frame.statuses["_econ_played"] = frame.statuses.get("_econ_played", 0) + 1

        # Live Pilot & Frame signature utility (prevents MC from treating 0-atk pilots/frames as no-ops)
        if not card.not_implemented and card.card_type in ("pilot", "frame"):
            low_txt = (card.text or "").lower()
            frame.statuses["_utility_played"] = frame.statuses.get("_utility_played", 0) + (
                2 if card.card_type == "frame" else 1
            )
            if "shield" in low_txt or "evad" in low_txt or "cloak" in low_txt or "image" in low_txt:
                frame.shields = min(3, frame.shields + 1)
            elif "draw" in low_txt or "extra action" in low_txt or "resolve twice" in low_txt:
                frame.statuses["hyper"] = frame.statuses.get("hyper", 0) + 1
            if card.persistence:
                frame.aside.append((f"sim_p_{self._next_uid}", card.key))
                self._next_uid += 1

        # Attack resolution
        if card.is_attack and frame.pos is not None:
            bonus = S.RANGE_BONUS_FRAMES.get(frame.name, 0) if card.is_ranged else 0

            # Check enemy objective/drone tokens in range (NEVER with a Feint!)
            best_tok: Optional[tuple[float, TokenView, int]] = None
            if not card.feint:
                for t in self.tokens:
                    is_tgt, obj = self._token_enemy_objective(frame.seat, t)
                    if not is_tgt or t.pos is None:
                        continue
                    d = self._dist(frame.pos, t.pos)
                    if card.is_ranged:
                        if frame.name in S.NO_RANGED_FRAMES or d <= 1:
                            continue
                        if not self._has_los(frame.pos, t.pos):
                            continue
                    elif d != 1:
                        continue
                    zones = S.zones_in_range(card, d, bonus)
                    dmg = sum(max(0, v - t.damage_reduction) for v in zones.values())
                    if dmg <= 0:
                        continue
                    sc = (4.5 + 0.8 * obj.value_for(frame.seat)) if obj is not None else 1.5
                    if best_tok is None or sc > best_tok[0]:
                        best_tok = (sc, t, dmg)

            # Check enemy frames in range (using exact elevation shift & super-block awareness!)
            carrier_ids = {o.carrier for o in self.objectives if not o.settled and o.carrier} | {
                t.carrier for t in self.tokens if t.alive and t.carrier
            }
            best_enemy: Optional[tuple[float, SimFrame]] = None
            for e in self.frames.values():
                if e.seat == frame.seat or not e.alive or e.pos is None:
                    continue
                sc = self._sim_attack_preview_score(frame, card, frame.pos, e, carrier_ids)
                if sc > 0.0 and (best_enemy is None or sc > best_enemy[0]):
                    best_enemy = (sc, e)

            if best_enemy is not None and (best_tok is None or best_enemy[0] >= best_tok[0]):
                self._resolve_attack_on_frame(frame, card, best_enemy[1])
            elif best_tok is not None:
                tok, dmg = best_tok[1], best_tok[2]
                tok.hp = max(0, tok.hp - dmg)
                if tok.hp <= 0:
                    tok.alive = False
                    _, obj = self._token_enemy_objective(frame.seat, tok)
                    wanted_obj = _TOKEN_OBJECTIVE.get(tok.kind)
                    for o in self.objectives:
                        if not o.settled and o.name == wanted_obj:
                            otoks = [
                                x for x in self.tokens
                                if x.kind == tok.kind and (x.owner is None or x.owner != frame.seat)
                            ]
                            if otoks and all(not x.alive for x in otoks):
                                o.settled = True
                                o.scorer = frame.seat
                                self.vp[frame.seat] = self.vp.get(frame.seat, 0) + o.value_for(frame.seat)
            else:
                # Track whiffed / no-target attack so MC & MC-Goal penalize dead swings!
                frame.statuses["_whiffs"] = frame.statuses.get("_whiffs", 0) + 1

    def _resolve_single_card(self, frame: SimFrame, ref: CardRef) -> None:
        if not frame.alive or ref.resolved or not ref.key:
            ref.resolved = True
            return
        card = self.catalogue.get(ref.key)
        ref.resolved = True
        ref.face_down = False
        if card is None:
            return

        # Reload check
        reloading = {
            self.catalogue.get(k).group
            for _, k in frame.aside
            if self.catalogue.get(k) is not None and self.catalogue.get(k).reload
        }
        if card.reload and card.group in reloading and card.is_attack:
            frame.statuses["_whiffs"] = frame.statuses.get("_whiffs", 0) + 1
            return

        # Multi-initiative cards (e.g. Quick Step) act once per initiative printed
        acts = max(1, min(2, len(card.initiative)))
        for _ in range(acts):
            if not frame.alive:
                break
            budget = max(0, frame.movement + card.movement)
            if budget > 0 and frame.pos is not None:
                goal_tile = self._choose_sim_target_tile(frame, card)
                if goal_tile is not None:
                    self._step_frame_towards(frame, goal_tile, budget)
            self._resolve_card_effect_after_move(frame, card)

    def apply_command(self, seat: int, cmd: Command) -> None:
        """Apply one candidate command cleanly to this simulated state."""
        kind = cmd.kind
        payload = cmd.payload or {}
        pending = self.pending or {}

        if kind == "deploy":
            fid = str(payload.get("frame", ""))
            fr = self.frames.get(fid)
            if fr is not None and "x" in payload and "y" in payload:
                fr.pos = Pos(int(payload["x"]), int(payload["y"]))
                fr.elev = self._elev(fr.pos)
                self._check_carrier_events(fr)
            return

        if kind == "commit_actions":
            fid = str(pending.get("frameId") or pending.get("frame") or "")
            fr = self.frames.get(fid)
            if fr is None:
                return
            uids = [str(u) for u in (payload.get("uids") or ())]
            uid_to_key = {u: k for u, k in fr.hand}
            for item in (pending.get("options") or pending.get("hand") or ()):
                if isinstance(item, Mapping):
                    uid_to_key[str(item.get("uid", ""))] = str(item.get("key", ""))
            for u in uids:
                k = uid_to_key.get(u)
                fr.committed.append(CardRef(uid=u, key=k, resolved=False, face_down=False))
            fr.hand = [(u, k) for u, k in fr.hand if u not in set(uids)]
            return

        if kind == "move":
            fid = str(pending.get("frameId") or pending.get("frame") or "")
            fr = self.frames.get(fid)
            if fr is not None and "x" in payload and "y" in payload:
                fr.pos = Pos(int(payload["x"]), int(payload["y"]))
                fr.elev = self._elev(fr.pos)
                self._check_carrier_events(fr)
                # Mark the currently resolving card resolved and fire its post-move
                # effects/attack from THIS exact destination tile so rollout never
                # overwrites the move by moving the frame a second time!
                ckey = pending.get("card") or pending.get("cardKey")
                resolving_ref: Optional[CardRef] = None
                for ref in fr.committed:
                    if not ref.resolved and (ckey is None or ref.key == str(ckey)):
                        resolving_ref = ref
                        break
                if resolving_ref is not None:
                    resolving_ref.resolved = True
                    resolving_ref.face_down = False
                    card = self.catalogue.get(resolving_ref.key) if resolving_ref.key else None
                    # If the resolving readout tells us the attack step already ran
                    # before this move (`attack` not in remaining steps), don't fire
                    # a duplicate phantom attack after moving.
                    attack_already_done = (
                        isinstance(self.resolving, Mapping)
                        and str(self.resolving.get("frameId")) == fr.id
                        and "steps" in self.resolving
                        and "attack" not in (self.resolving.get("steps") or ())
                    )
                    if card is not None and not (attack_already_done and card.is_attack):
                        self._resolve_card_effect_after_move(fr, card)
            return

        if kind == "attack_target":
            fid = str(pending.get("frameId") or pending.get("frame") or "")
            fr = self.frames.get(fid)
            # Determine attacking card from resolving or first unresolved committed card
            card: Optional[CardInfo] = None
            ckey = pending.get("card") or pending.get("cardKey")
            if ckey:
                card = self.catalogue.get(str(ckey))
            if fr is not None:
                for ref in fr.committed:
                    if not ref.resolved and ref.key and (card is None or ref.key == card.key):
                        c = self.catalogue.get(ref.key)
                        if c is not None and c.is_attack:
                            if card is None:
                                card = c
                            ref.resolved = True
                            ref.face_down = False
                            break
            if fr is not None and card is not None:
                tkind = str(payload.get("kind", ""))
                tid = str(payload.get("id", ""))
                if tkind == "frame":
                    ef = self.frames.get(tid)
                    if ef is not None:
                        self._resolve_attack_on_frame(fr, card, ef)
                elif tkind == "token":
                    for t in self.tokens:
                        if t.id == tid and t.alive:
                            if t.kind == "image":
                                t.alive = False
                                break
                            if card.feint:
                                # Feint deals zero damage to non-image tokens!
                                break
                            bonus = S.RANGE_BONUS_FRAMES.get(fr.name, 0) if card.is_ranged else 0
                            d = self._dist(fr.pos, t.pos) if (fr.pos and t.pos) else 1
                            zones = S.zones_in_range(card, d, bonus)
                            dmg = sum(max(0, v - t.damage_reduction) for v in zones.values())
                            if dmg > 0:
                                t.hp = max(0, t.hp - dmg)
                                if t.hp <= 0:
                                    t.alive = False
                            break
            return

        if kind == "choose_block":
            fid = str(pending.get("frameId") or pending.get("frame") or "")
            fr = self.frames.get(fid)
            uid = str(payload.get("uid", ""))
            if fr is not None and uid:
                opt_zones: list[str] = []
                for opt in (pending.get("options") or ()):
                    if isinstance(opt, Mapping) and str(opt.get("uid", "")) == uid:
                        opt_zones = [str(z) for z in (opt.get("zones") or ())]
                        break
                for ref in list(fr.committed):
                    if ref.uid == uid:
                        bc = self.catalogue.get(ref.key) if ref.key else None
                        is_super = bool(
                            bc is not None
                            and any(bc.blocks.get(z, 0) >= 2 for z in (opt_zones or ZONES))
                        )
                        ref.face_down = False
                        if not is_super:
                            fr.committed.remove(ref)
                            fr.discard_count += 1
                        return
                for ref in list(fr.on_field):
                    if ref.uid == uid:
                        bc = self.catalogue.get(ref.key) if ref.key else None
                        is_super = bool(
                            bc is not None
                            and any(bc.blocks.get(z, 0) >= 2 for z in (opt_zones or ZONES))
                        )
                        ref.face_down = False
                        if not is_super:
                            fr.on_field.remove(ref)
                            fr.discard_count += 1
                        return
            return

        if kind == "move_token":
            tid = str(pending.get("token", payload.get("id", "")))
            if "x" in payload and "y" in payload:
                for t in self.tokens:
                    if t.id == tid:
                        t.pos = Pos(int(payload["x"]), int(payload["y"]))
                        break
            return

        if kind == "place_objective":
            if "x" in payload and "y" in payload:
                pos = Pos(int(payload["x"]), int(payload["y"]))
                for o in self.objectives:
                    if not o.tiles:
                        o.tiles = (pos,)
                        break
            return

        if kind == "choose_frame":
            fid = str(payload.get("frame", ""))
            if fid in self.frames:
                for o in self.objectives:
                    if o.carrier is None and not o.settled:
                        o.carrier = fid
                        break
            return

    def _finish_current_turn(self, rng: random.Random) -> None:
        """Resolve all remaining unresolved committed cards in initiative order + end-of-turn."""
        # If any alive frame has no committed cards yet during planning, fast-commit 2 cards
        for f in self.frames.values():
            if not f.alive or f.committed:
                continue
            if self.phase == "planning":
                self._fast_commit_for_frame(f, rng)

        # Build initiative queue of (init, prio_tie, frame_id, ref)
        queue: list[tuple[int, int, str, CardRef]] = []
        for f in self.frames.values():
            if not f.alive:
                continue
            for ref in f.committed:
                if ref.resolved or not ref.key:
                    continue
                c = self.catalogue.get(ref.key)
                ini = c.init if c is not None else 0
                prio_bonus = 1 if f.seat == self.priority else 0
                queue.append((ini, prio_bonus, f.id, ref))
        queue.sort(key=lambda item: (item[0], item[1]), reverse=True)

        for _, _, fid, ref in queue:
            fr = self.frames.get(fid)
            if fr is None or not fr.alive:
                continue
            if ref not in fr.committed:
                continue  # spent blocking earlier in the turn!
            self._resolve_single_card(fr, ref)

        # Drones deal 1 poke damage to nearest enemy within range 3
        for tok in self.tokens:
            if not tok.alive or tok.kind != "drone" or tok.pos is None or tok.owner is None:
                continue
            enemies = [
                e for e in self.frames.values()
                if e.seat != tok.owner and e.alive and e.pos is not None and self._dist(tok.pos, e.pos) <= 3
            ]
            if enemies:
                victim = min(enemies, key=lambda e: min(e.remaining(z) for z in ZONES))
                weakest_z = min(ZONES, key=lambda z: victim.remaining(z))
                self._apply_damage_to_frame(victim, weakest_z, 1, tok.owner)

        # End-of-turn hazard ticks
        if self.board is not None:
            for f in self.frames.values():
                if not f.alive or f.pos is None:
                    continue
                tile = self.board.tile(f.pos)
                if hazard_for(tile) is not None:
                    self._apply_damage_to_frame(f, "Low", 1, 1 - f.seat)

        # End-of-turn objective tallies / final scoring
        for o in self.objectives:
            if o.settled:
                continue
            tiles = o.tiles or o.card_tiles
            if not tiles:
                continue
            tset = set(tiles)
            c0 = sum(1 for f in self.frames.values() if f.seat == 0 and f.alive and f.pos in tset)
            c1 = sum(1 for f in self.frames.values() if f.seat == 1 and f.alive and f.pos in tset)
            if c0 > c1:
                o.scorer = 0
                o.tally[0] = o.tally.get(0, 0) + 1
            elif c1 > c0:
                o.scorer = 1
                o.tally[1] = o.tally.get(1, 0) + 1

        # Cleanup turn: move resolved committed to discard, advance turn
        for f in self.frames.values():
            f.committed.clear()
            f.on_field.clear()
        self.turn += 1
        self.priority = 1 - self.priority
        self.phase = "planning"

        alive0 = any(f.seat == 0 and f.alive for f in self.frames.values())
        alive1 = any(f.seat == 1 and f.alive for f in self.frames.values())
        if not alive0 or not alive1 or self.turn > TURNS_PER_GAME:
            self.over = True
            # Award unsettled end-of-game objectives
            for o in self.objectives:
                if not o.settled and o.scorer in (0, 1):
                    o.settled = True
                    self.vp[o.scorer] = self.vp.get(o.scorer, 0) + o.value_for(o.scorer)

    def _fast_commit_for_frame(self, f: SimFrame, rng: random.Random) -> None:
        """Fast heuristic 2-card commit used inside rollouts."""
        pool = self._faction_pools.get(f.faction)
        if not f.hand:
            if not pool:
                pool = self.catalogue.playable_for(f.faction) or list(self.catalogue.cards.values())
                self._faction_pools[f.faction] = pool
            for i in range(4):
                c = rng.choice(pool)
                self._next_uid += 1
                f.hand.append((f"sim_r_{self._next_uid}", c.key))

        # Score hand cards quickly and commit top 2 (or 3 if hyper)
        count = 3 if f.statuses.pop("hyper", 0) else 2
        enemies = [e for e in self.frames.values() if e.seat != f.seat and e.alive and e.pos is not None]
        min_e = min((self._dist(f.pos, e.pos) for e in enemies), default=8) if f.pos else 8

        scored: list[tuple[float, str, str]] = []
        for uid, key in f.hand:
            c = self.catalogue.get(key)
            if c is None:
                scored.append((0.0, uid, key))
                continue
            sc = 0.35 * sum(c.attacks.values()) + 0.3 * sum(min(2, v) for v in c.blocks.values())
            if c.is_attack:
                rng_c = max(1, c.max_range) + max(0, f.movement + c.movement)
                if min_e <= rng_c:
                    sc += 1.2
                else:
                    sc -= 0.6
            if c.summons or c.key in S.ACTION_ECONOMY:
                sc += 1.4
            if c.card_type == "booster":
                sc += 0.5
            sc += rng.uniform(-0.25, 0.25)
            scored.append((sc, uid, key))
        scored.sort(reverse=True)
        chosen = scored[: min(count, len(scored))]
        chosen_uids = {u for _, u, _ in chosen}
        for _, uid, key in chosen:
            f.committed.append(CardRef(uid=uid, key=key, resolved=False, face_down=False))
        f.hand = [(u, k) for u, k in f.hand if u not in chosen_uids]

    def rollout(self, turns_ahead: int, rng: random.Random) -> None:
        """Simulate the remainder of the current turn plus ``turns_ahead - 1`` future turns."""
        steps = max(1, int(turns_ahead))
        for _ in range(steps):
            if self.over:
                break
            self._finish_current_turn(rng)

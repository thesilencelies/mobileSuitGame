"""Extensible strategic sub-goal catalog for Goal-Oriented & Monte Carlo Goal AI.

Defines 24 NetFrame-native strategic sub-goals (12 core + 12 extended for
genetic subset mutation and per-role/objective specialization), directly
grounded in the 23 human playtest logs (`playtestlogs/*.json`) and the tactical
findings in `playtest-ai/SKILL.md`:

- Objective dominance (122 human vs 15 AI objective VP in playtestlogs)
- Action & card economy (pilots 43% vs 20%, drones 8% vs 3%, frame cards 6% vs 0%,
  extra-action/multi-init tempo 14% vs 6%)
- Kill conversion & fast-stripper / heavy-finisher sequencing (45 vs 11 kills)
- Survival & block economy (preventing 1-shot zone deaths; 3.7 vs 9.1 blocks/game)
- Terrain, elevation, line-of-sight cover, hazards, and lane spacing

Strictly isolated: imports only stdlib, ``..engine.hazards``, ``..engine.types``,
and sibling ``.view`` / ``.scoring`` modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from ..engine.hazards import hazard_for
from ..engine.types import Command, Pos, TURNS_PER_GAME, ZONES
from . import scoring as S
from .view import Catalogue, CardInfo, FrameView, ObjectiveView, Snapshot

GOAL_WEIGHT_MIN = 0.05
GOAL_WEIGHT_MAX = 8.0

# Goals that are always kept active during GA subset mutation so goal agents
# never drop core victory conditions (objectives, kills, survival).
ESSENTIAL_GOALS: frozenset[str] = frozenset({
    "control_scoring_objectives",
    "destroy_objective_tokens",
    "escort_and_deliver_carriables",
    "contest_and_deny_enemy_objectives",
    "focus_fire_kill_conversion",
    "prevent_one_shot_zone_death",
    "conserve_block_economy",
    "avoid_reload_and_dead_actions",
})


def _obj_tiles(obj: ObjectiveView) -> tuple[Pos, ...]:
    return obj.tiles if obj.tiles else obj.card_tiles


def _min_dist(pos: Optional[Pos], tiles: Sequence[Pos], snap: Snapshot) -> int:
    if pos is None or not tiles:
        return 99
    return min(snap.distance(pos, t) for t in tiles)


def _commit_cards(cmd: Command, snap: Snapshot, catalogue: Catalogue) -> list[CardInfo]:
    if cmd.kind != "commit_actions":
        return []
    pending = snap.pending or {}
    uid_to_key: dict[str, str] = {}
    for item in (pending.get("options") or pending.get("hand") or ()):
        if isinstance(item, Mapping):
            uid_to_key[str(item.get("uid", ""))] = str(item.get("key", ""))
    frame = _pending_frame(snap)
    if frame is not None:
        for uid, k in frame.hand:
            uid_to_key.setdefault(uid, k)
    out: list[CardInfo] = []
    for uid in (cmd.payload or {}).get("uids") or ():
        k = uid_to_key.get(str(uid))
        if k:
            c = catalogue.get(k)
            if c is not None:
                out.append(c)
    return out


def _pending_frame(snap: Snapshot) -> Optional[FrameView]:
    pending = snap.pending or {}
    fid = pending.get("frameId") or pending.get("frame")
    if fid:
        return snap.frame(str(fid))
    return None


def _cmd_pos(cmd: Command) -> Optional[Pos]:
    p = cmd.payload or {}
    if "x" in p and "y" in p and p["x"] is not None and p["y"] is not None:
        return Pos(int(p["x"]), int(p["y"]))
    return None


def _is_economy_card(card: CardInfo) -> bool:
    if card.key in S.ACTION_ECONOMY:
        return True
    if len(card.initiative) >= 2:
        return True
    low = (card.text or "").lower()
    return (
        "extra action" in low
        or "resolve twice" in low
        or "draw " in low
        or "second hand" in low
    )


def _frame_reloading_groups(frame: Optional[FrameView], catalogue: Catalogue) -> set[str]:
    if frame is None:
        return set()
    groups: set[str] = set()
    for _, key in frame.aside:
        c = catalogue.get(key)
        if c is not None and c.reload:
            groups.add(c.group)
    return groups


def _state_delta(
    prog_fn: Callable[[Snapshot, int, Catalogue], float],
    snap: Snapshot,
    next_snap: Optional[Snapshot],
    seat: int,
    catalogue: Catalogue,
) -> float:
    if next_snap is None:
        return 0.0
    return float(prog_fn(next_snap, seat, catalogue) - prog_fn(snap, seat, catalogue))


@dataclass(frozen=True)
class SubGoal:
    """One measurable strategic sub-goal."""

    id: str
    name: str
    category: str
    description: str
    default_weight: float
    extended: bool = False
    roles: frozenset[str] = field(default_factory=frozenset)  # empty => all roles
    is_active_fn: Callable[[Snapshot, int, Catalogue], float] = field(repr=False, default=lambda s, seat, c: 1.0)
    progress_fn: Callable[[Snapshot, int, Catalogue], float] = field(repr=False, default=lambda s, seat, c: 0.0)
    align_fn: Optional[Callable[[Snapshot, int, Command, Optional[Snapshot], Catalogue], float]] = field(
        repr=False, default=None
    )

    def applies_to(self, role: Optional[str] = None) -> bool:
        if not self.roles or not role:
            return True
        return role in self.roles

    def is_active(self, snap: Snapshot, seat: int, catalogue: Catalogue) -> float:
        return max(0.0, min(1.0, float(self.is_active_fn(snap, seat, catalogue))))

    def progress(self, snap: Snapshot, seat: int, catalogue: Catalogue) -> float:
        return float(self.progress_fn(snap, seat, catalogue))

    def action_alignment(
        self,
        snap: Snapshot,
        seat: int,
        cmd: Command,
        next_snap: Optional[Snapshot],
        catalogue: Catalogue,
    ) -> float:
        if self.align_fn is not None:
            return float(self.align_fn(snap, seat, cmd, next_snap, catalogue))
        return _state_delta(self.progress_fn, snap, next_snap, seat, catalogue)


# ---------------------------------------------------------------------------
# Sub-goal implementations (24 total: 12 core + 12 extended)
# ---------------------------------------------------------------------------

# 1. Control scoring objectives (CORE)
def _g_control_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    ctrl = [o for o in snap.objectives if not o.settled and _obj_tiles(o) and not snap.tokens_for(o)]
    if not ctrl:
        return 0.15
    return min(1.0, 0.65 + 0.10 * snap.turn)


def _g_control_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    opp = 1 - seat
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive and f.pos is not None]
    enemies = [f for f in snap.frames.values() if f.seat != seat and f.alive and f.pos is not None]
    score = 0.0
    for o in snap.objectives:
        if o.settled:
            if o.scorer == seat:
                score += float(o.value_for(seat))
            elif o.scorer == opp:
                score -= float(o.value_for(opp))
            continue
        if o.carrier or any(t.alive for t in snap.tokens_for(o)):
            continue
        tiles = o.tiles if o.tiles else o.card_tiles
        if not tiles:
            continue
        tset = set(tiles)
        vm = float(o.value_for(seat))
        vo = float(o.value_for(opp))
        me_on = sum(1 for f in mine if f.pos in tset)
        op_on = sum(1 for f in enemies if f.pos in tset)
        if me_on > op_on:
            score += vm * 0.9
        elif op_on > me_on:
            score -= vo * 0.9
        if mine:
            dm = min(_min_dist(f.pos, tiles, snap) for f in mine)
            score += (vm * 0.45) / (1.0 + 0.4 * dm)
        if enemies:
            do = min(_min_dist(f.pos, tiles, snap) for f in enemies)
            score -= (vo * 0.35) / (1.0 + 0.4 * do)
    return score


def _g_control_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_control_progress, snap, next_snap, seat, cat)
    if cmd.kind == "move":
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        if dest is not None and fr is not None and fr.pos is not None:
            bonus = 0.0
            for o in snap.objectives:
                if o.settled:
                    continue
                tiles = _obj_tiles(o)
                if not tiles:
                    continue
                vm = float(o.value_for(seat))
                d0 = _min_dist(fr.pos, tiles, snap)
                d1 = _min_dist(dest, tiles, snap)
                if d1 == 0 and d0 > 0:
                    bonus += 0.9 * vm
                elif d1 < d0:
                    bonus += 0.22 * vm * (d0 - d1) / (1.0 + 0.3 * d1)
                elif d0 == 0 and d1 > 0:
                    bonus -= 0.75 * vm
            return delta + bonus
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        fr = _pending_frame(snap)
        if fr is not None and fr.pos is not None:
            # Reward movement capacity if we are off objectives.
            min_d = min(
                (_min_dist(fr.pos, _obj_tiles(o), snap) for o in snap.objectives if not o.settled and _obj_tiles(o)),
                default=99,
            )
            if 0 < min_d < 99:
                mov = sum(max(0, fr.movement + c.movement) for c in cards)
                return delta + 0.14 * min(mov, min_d + 2)
    return delta


def _is_hostile_obj_token(obj: ObjectiveView, tok, seat: int) -> bool:
    """True if `seat` wants to destroy `tok` to score `obj` (handles Riverside/Car Park)."""
    if tok.owner is not None:
        return tok.owner != seat
    return obj.owner != seat


# 2. Destroy objective tokens (CORE)
def _g_siege_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    targets = [
        t for o in snap.objectives if not o.settled
        for t in snap.tokens_for(o)
        if t.alive and t.max_hp > 0 and _is_hostile_obj_token(o, t, seat)
    ]
    return 1.0 if targets else 0.0


def _g_siege_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    score = 0.0
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive and f.pos is not None]
    for o in snap.objectives:
        vm = float(o.value_for(seat))
        otoks = [t for t in snap.tokens_for(o) if t.max_hp > 0 and _is_hostile_obj_token(o, t, seat)]
        if not otoks:
            continue
        if o.settled and o.scorer == seat:
            score += vm
            continue
        for t in otoks:
            if not t.alive:
                score += vm * 0.6
            else:
                dmg_frac = 1.0 - max(0.0, t.hp / float(t.max_hp))
                score += vm * 0.5 * dmg_frac
                if t.pos and mine:
                    d = min(snap.distance(f.pos, t.pos) for f in mine)
                    score += (vm * 0.25) / (1.0 + 0.4 * d)
    return score


def _g_siege_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_siege_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "token":
        # Feint deals zero damage to tokens -- never reward feinting a siege token!
        resolving_key = (snap.resolving or {}).get("key") if isinstance(snap.resolving, dict) else None
        if not resolving_key and isinstance(snap.pending, dict):
            resolving_key = snap.pending.get("card") or snap.pending.get("cardKey")
        if resolving_key:
            rcard = cat.get(str(resolving_key))
            if rcard is not None and rcard.feint:
                return delta
        tid = str((cmd.payload or {}).get("id", ""))
        for t in snap.tokens:
            if t.id == tid and t.alive:
                obj = snap.objective_for_token(t)
                if obj is not None and _is_hostile_obj_token(obj, t, seat):
                    return delta + 1.4 * float(obj.value_for(seat))
    return delta


# 3. Escort & deliver carriables (CORE)
def _g_carrier_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    for o in snap.objectives:
        if o.settled:
            continue
        if o.carrier or any(t.alive and (t.carrier or t.kind in ("relic", "shiny")) for t in snap.tokens_for(o)):
            return 1.0
    return 0.0


def _g_carrier_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    score = 0.0
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive and f.pos is not None]
    for o in snap.objectives:
        if o.settled:
            continue
        vm = float(o.value_for(seat))
        anchors = _obj_tiles(o)
        if o.carrier:
            cf = snap.frame(o.carrier)
            if cf and cf.alive and cf.pos is not None:
                d = _min_dist(cf.pos, anchors, snap) if anchors else 6
                val = vm * (0.6 + 0.9 / (1.0 + 0.25 * d))
                score += val if cf.seat == seat else -val
        for t in snap.tokens_for(o):
            if not t.alive:
                continue
            if t.carrier:
                cf = snap.frame(t.carrier)
                if cf and cf.alive:
                    score += (0.9 * vm) if cf.seat == seat else (-0.9 * vm)
            elif t.kind in ("relic", "shiny") and t.pos is not None and mine:
                d = min(snap.distance(f.pos, t.pos) for f in mine)
                score += (0.65 * vm) / (1.0 + 0.35 * d)
    return score


def _attack_target_zones_and_card(
    snap: Snapshot, cmd: Command, cat: Catalogue
) -> tuple[Optional[Any], dict[str, int]]:
    """Resolve the attacking card and exact engine zones for an `attack_target` command."""
    if cmd.kind != "attack_target":
        return None, {}
    payload = cmd.payload or {}
    tid = str(payload.get("id", ""))
    tkind = str(payload.get("kind", ""))
    zones: dict[str, int] = {}
    pending = snap.pending if isinstance(snap.pending, dict) else {}
    for opt in (pending.get("options") or ()):
        if isinstance(opt, dict) and str(opt.get("id", "")) == tid and str(opt.get("kind", "")) == tkind:
            zones = {str(z): int(d) for z, d in (opt.get("zones") or {}).items() if int(d or 0) > 0}
            break
    key = (snap.resolving or {}).get("key") if isinstance(snap.resolving, dict) else None
    if not key:
        key = pending.get("card") or pending.get("cardKey")
    if not key:
        fr = _pending_frame(snap)
        if fr is not None:
            for ref in fr.committed:
                if not ref.face_down and not ref.resolved and ref.key:
                    key = ref.key
                    break
    rcard = cat.get(str(key)) if key else None
    return rcard, zones


def _attack_stopped_by_super_block(snap: Snapshot, cmd: Command, cat: Catalogue) -> bool:
    """True if this frame attack is non-Guard-Break and stopped for free by a face-up super block."""
    if cmd.kind != "attack_target" or (cmd.payload or {}).get("kind") != "frame":
        return False
    ef = snap.frame(str((cmd.payload or {}).get("id", "")))
    if ef is None or not ef.alive:
        return False
    rcard, zones = _attack_target_zones_and_card(snap, cmd, cat)
    if rcard is None or not zones or rcard.guard_break:
        return False
    return S.has_known_super_block(ef, zones.keys(), rcard)


def _g_carrier_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_carrier_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        if _attack_stopped_by_super_block(snap, cmd, cat):
            return delta - 1.2
        tid = str((cmd.payload or {}).get("id", ""))
        for o in snap.objectives:
            if o.settled:
                continue
            if o.carrier == tid or any(t.alive and t.carrier == tid for t in snap.tokens_for(o)):
                delta += 1.6 * float(o.value_for(1 - seat))
    elif cmd.kind == "move":
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        if dest is not None and fr is not None and fr.pos is not None and fr.seat == seat:
            for o in snap.objectives:
                if o.settled:
                    continue
                vm = float(o.value_for(seat))
                if o.carrier == fr.id:
                    anchors = _obj_tiles(o)
                    if anchors:
                        d0 = _min_dist(fr.pos, anchors, snap)
                        d1 = _min_dist(dest, anchors, snap)
                        delta += 0.45 * vm * (d0 - d1)
                for t in snap.tokens_for(o):
                    if t.alive and not t.carrier and t.kind in ("relic", "shiny") and t.pos is not None:
                        d0 = snap.distance(fr.pos, t.pos)
                        d1 = snap.distance(dest, t.pos)
                        if d1 == 0 and d0 > 0:
                            delta += 1.4 * vm
                        elif d1 < d0:
                            delta += 0.35 * vm * (d0 - d1)
    return delta


# 4. Contest & deny enemy objectives (CORE)
def _g_deny_obj_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    opp = 1 - seat
    enemies = [f for f in snap.frames.values() if f.seat == opp and f.alive and f.pos is not None]
    for o in snap.objectives:
        if o.settled:
            continue
        tset = set(_obj_tiles(o))
        if o.scorer == opp or any(e.pos in tset for e in enemies):
            return min(1.0, 0.7 + 0.1 * snap.turn)
    return 0.25


def _g_deny_obj_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    opp = 1 - seat
    enemies = [f for f in snap.frames.values() if f.seat == opp and f.alive and f.pos is not None]
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive and f.pos is not None]
    score = 0.0
    for o in snap.objectives:
        if o.settled:
            continue
        tset = set(_obj_tiles(o))
        if not tset:
            continue
        vo = float(o.value_for(opp))
        op_on = sum(1 for e in enemies if e.pos in tset)
        me_on = sum(1 for m in mine if m.pos in tset)
        if op_on > 0:
            if me_on >= op_on:
                score += 0.65 * vo
            else:
                score -= 0.75 * vo
    return score


def _g_deny_obj_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_deny_obj_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        if _attack_stopped_by_super_block(snap, cmd, cat):
            return delta - 0.8
        tid = str((cmd.payload or {}).get("id", ""))
        ef = snap.frame(tid)
        if ef and ef.pos:
            for o in snap.objectives:
                if not o.settled and ef.pos in set(_obj_tiles(o)):
                    delta += 0.65 * float(o.value_for(1 - seat))
    return delta


# 5. Focus fire kill conversion (CORE)
def _g_focus_kill_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [f for f in snap.frames.values() if f.seat != seat and f.alive]
    return 1.0 if enemies else 0.0


def _g_focus_kill_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [f for f in snap.frames.values() if f.seat != seat]
    dead_e = sum(1 for e in enemies if not e.alive)
    alive_e = [e for e in enemies if e.alive]
    # Reward concentrated damage on the weakest enemy rather than spread chip damage
    dmg_score = 0.0
    if alive_e:
        weakest = min(alive_e, key=lambda e: (min(e.remaining(z) for z in ZONES), e.total_remaining))
        w_min = min(weakest.remaining(z) for z in ZONES)
        dmg_score += max(0.0, 4.0 - w_min) * 0.55 + (1.2 if any(weakest.is_stripped(z) for z in ZONES) else 0.0)
        dmg_score += 0.25 * sum(max(0, sum(e.damage.values())) for e in alive_e)
    return dead_e * 3.5 + dmg_score


def _g_focus_kill_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_focus_kill_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        if _attack_stopped_by_super_block(snap, cmd, cat):
            return delta - 1.5
        tid = str((cmd.payload or {}).get("id", ""))
        ef = snap.frame(tid)
        if ef and ef.alive:
            # Prefer enemies with lowest remaining armor or fewer blockers remaining
            low_z = min(ef.remaining(z) for z in ZONES)
            spent_blk = max(0, 2 - len(ef.blockers()))
            delta += (2.0 if any(ef.is_stripped(z) for z in ZONES) else max(0.0, 1.2 - 0.25 * low_z))
            delta += 0.45 * spent_blk
    return delta


# 6. Exploit stripped zone lethal (CORE)
def _g_stripped_lethal_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [f for f in snap.frames.values() if f.seat != seat and f.alive]
    for e in enemies:
        if any(e.is_stripped(z) or e.remaining(z) <= 1 for z in ZONES):
            return 1.0
    return 0.2


def _g_stripped_lethal_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [f for f in snap.frames.values() if f.seat != seat]
    dead_e = sum(1 for e in enemies if not e.alive)
    stripped_e = sum(1 for e in enemies if e.alive and any(e.is_stripped(z) for z in ZONES))
    return dead_e * 4.0 + stripped_e * 1.1


def _g_stripped_lethal_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_stripped_lethal_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        if _attack_stopped_by_super_block(snap, cmd, cat):
            return delta - 1.5
        ef = snap.frame(str((cmd.payload or {}).get("id", "")))
        if ef and ef.alive:
            _, zones = _attack_target_zones_and_card(snap, cmd, cat)
            if zones:
                if any(ef.is_stripped(z) for z in zones):
                    delta += 2.2
            elif any(ef.is_stripped(z) for z in ZONES):
                delta += 2.2
    elif cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        enemies = [e for e in snap.enemies() if any(e.is_stripped(z) for z in ZONES)]
        if enemies and cards:
            bonus = 0.0
            for e in enemies:
                stripped_z = {z for z in ZONES if e.is_stripped(z)}
                for c in cards:
                    if any(z in stripped_z for z in c.attack_zones):
                        bonus += 0.55 + (0.25 if c.init >= 6 else 0.0)
            delta += min(2.0, bonus)
    return delta


# 7. Prevent one-shot zone death (CORE)
def _g_prevent_oneshot_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive]
    if any(any(f.is_stripped(z) or f.remaining(z) <= 2 for z in ZONES) for f in mine):
        return 1.0
    return 0.75


def _g_prevent_oneshot_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    mine = [f for f in snap.frames.values() if f.seat == seat]
    alive = sum(1 for f in mine if f.alive)
    dead = sum(1 for f in mine if not f.alive)
    vuln = sum(
        1 for f in mine if f.alive and any(f.is_stripped(z) for z in ZONES)
    )
    armor = sum(f.total_remaining + f.shields for f in mine if f.alive)
    return alive * 3.0 - dead * 4.0 - vuln * 1.1 + 0.15 * armor


def _g_prevent_oneshot_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_prevent_oneshot_progress, snap, next_snap, seat, cat)
    fr = _pending_frame(snap)
    if cmd.kind == "commit_actions" and fr is not None:
        cards = _commit_cards(cmd, snap, cat)
        stripped = [z for z in ZONES if fr.is_stripped(z)]
        if stripped:
            # Reward covering stripped zones with blocks OR high-init booster escape!
            covered = sum(1 for z in stripped if any(c.blocks.get(z, 0) > 0 for c in cards))
            escape = any(c.card_type == "booster" and c.init >= 7 for c in cards)
            delta += 0.9 * covered + (0.8 if escape else 0.0)
        else:
            # Cover at least 2 distinct zones when enemies are nearby
            zones_cov = {z for c in cards for z in c.block_zones}
            delta += 0.25 * len(zones_cov)
    elif cmd.kind == "choose_block" and fr is not None:
        # Never drop a block if incoming attack could kill a stripped/low zone
        uid = (cmd.payload or {}).get("uid")
        if uid and any(fr.is_stripped(z) for z in ZONES):
            delta += 0.8
    return delta


# 8. Conserve block economy (CORE - grounded in 9.1 AI vs 3.7 Human blocks/game)
def _g_block_econ_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    if (snap.pending or {}).get("kind") in ("choose_block", "commit_actions"):
        return 1.0
    return 0.5


def _g_block_econ_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive]
    # Unresolved high-value cards still alive on field / committed
    val = 0.0
    for f in mine:
        for ref in f.committed + f.on_field:
            if not ref.resolved:
                val += 0.55
            else:
                val += 0.25
    return val


def _g_block_econ_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_block_econ_progress, snap, next_snap, seat, cat)
    if cmd.kind == "choose_block":
        fr = _pending_frame(snap)
        uid = str((cmd.payload or {}).get("uid", ""))
        if fr is not None and uid:
            for ref in fr.committed + fr.on_field:
                if ref.uid == uid:
                    # Strongly prefer spending an ALREADY-RESOLVED card over an unresolved heavy attack!
                    if ref.resolved:
                        delta += 1.25
                    else:
                        c = cat.get(ref.key) if ref.key else None
                        if c is not None:
                            atk_sum = sum(c.attacks.values())
                            econ_pen = 1.1 if _is_economy_card(c) or c.summons else 0.0
                            delta -= 0.22 * atk_sum + econ_pen
                    break
    elif cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        if len(cards) >= 2:
            # Prefer pairing a high-value attack with a cheaper / fast blocker so the hammer isn't eaten
            inits = [c.init for c in cards]
            blks = [sum(c.blocks.values()) for c in cards]
            if max(blks) > 0 and min(inits) < max(inits):
                delta += 0.35
    return delta


# 9. Deploy action & card economy (CORE - grounded in human logs)
def _g_action_econ_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if snap.turn <= 4 else 0.35


def _g_action_econ_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive]
    val = 0.0
    for f in mine:
        val += 0.45 * len(f.aside)
        val += 1.0 * int(f.statuses.get("_econ_played", 0) or 0)
        if f.statuses.get("hyper"):
            val += 1.4
        for ref in f.committed + f.on_field:
            if ref.key:
                c = cat.get(ref.key)
                if c is not None and _is_economy_card(c):
                    val += 0.9
    return val


def _g_action_econ_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_action_econ_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        turns_left = max(1, TURNS_PER_GAME - snap.turn + 1)
        scale = min(1.3, 0.45 + 0.2 * turns_left)
        for c in cards:
            if c.key in S.ACTION_ECONOMY:
                delta += 1.35 * S.ACTION_ECONOMY[c.key] * scale
            elif len(c.initiative) >= 2:
                delta += 0.85 * scale
            elif _is_economy_card(c):
                delta += 0.65 * scale
    return delta


# 10. Establish drone network (CORE - grounded in human logs 8.2% vs 2.7%)
def _g_drones_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if snap.turn <= 4 else 0.25


def _g_drones_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    my_d = sum(1 for t in snap.tokens if t.alive and t.kind == "drone" and t.owner == seat)
    op_d = sum(1 for t in snap.tokens if t.alive and t.kind == "drone" and t.owner != seat)
    return 1.3 * my_d - 0.8 * op_d


def _g_drones_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_drones_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        turns_left = max(1, TURNS_PER_GAME - snap.turn + 1)
        for c in cards:
            if c.summons or c.card_type == "drone":
                delta += 0.55 * turns_left
    return delta


# 11. Leverage pilot & frame card synergy (CORE - grounded in 43% vs 20% pilots & 6% vs 0% frame cards)
def _g_pilot_frame_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.9 if snap.turn <= 4 else 0.55


def _g_pilot_frame_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive]
    score = 0.0
    for f in mine:
        score += 0.7 * int(f.statuses.get("_utility_played", 0) or 0)
        for ref in f.committed + f.on_field:
            if ref.key:
                c = cat.get(ref.key)
                if c is not None:
                    if c.card_type == "pilot" and not c.not_implemented:
                        score += 0.45
                    elif c.card_type == "frame" and not c.not_implemented:
                        score += 0.70
        score += 0.3 * len(f.aside)
    return score


def _g_pilot_frame_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_pilot_frame_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        for c in cards:
            if c.not_implemented:
                continue
            if c.card_type == "frame":
                delta += 0.95
            elif c.card_type == "pilot":
                delta += 0.55 + (0.25 if c.persistence else 0.0)
    return delta


# 12. Avoid reload duds & no-target dead actions (CORE - AI had 171 no-target resolves!)
def _g_avoid_dead_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0


def _g_avoid_dead_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    # Penalize whiffed attacks recorded during rollout + out-of-range committed attacks
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive]
    enemies = [f for f in snap.frames.values() if f.seat != seat and f.alive and f.pos is not None]
    score = 0.0
    for f in mine:
        score -= 1.5 * int(f.statuses.get("_whiffs", 0) or 0)
        if f.pos is None or not enemies:
            continue
        reloading = _frame_reloading_groups(f, cat)
        min_e = min(snap.distance(f.pos, e.pos) for e in enemies)
        for ref in f.committed:
            if ref.resolved or not ref.key:
                continue
            c = cat.get(ref.key)
            if c is None:
                continue
            if c.group in reloading and c.is_attack:
                score -= 1.6
            elif c.is_attack:
                reach = max(1, c.max_range) + max(0, f.movement + c.movement)
                if f.name in S.RANGE_BONUS_FRAMES and c.is_ranged:
                    reach += S.RANGE_BONUS_FRAMES[f.name]
                if min_e <= reach:
                    score += 0.4
                else:
                    score -= 0.75
    return score


def _g_avoid_dead_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_avoid_dead_progress, snap, next_snap, seat, cat)
    fr = _pending_frame(snap)
    if cmd.kind == "move" and fr is not None:
        dest = _cmd_pos(cmd)
        if dest is not None and fr.seat == seat:
            # Find the currently resolving attack card (if any) and verify whether `dest` has a legal target + LoS!
            pending = snap.pending or {}
            ckey = pending.get("card") or pending.get("cardKey")
            resolving: Optional[CardInfo] = cat.get(str(ckey)) if ckey else None
            if resolving is None:
                for ref in fr.committed:
                    if not ref.resolved and ref.key:
                        c = cat.get(ref.key)
                        if c is not None and c.is_attack:
                            resolving = c
                            break
            if resolving is not None and resolving.is_attack:
                rng = max(1, resolving.max_range)
                if fr.name in S.RANGE_BONUS_FRAMES and resolving.is_ranged:
                    rng += S.RANGE_BONUS_FRAMES[fr.name]
                occ = snap.occupied(exclude=fr.id)
                has_target = False
                for e in snap.enemies():
                    if e.pos is None:
                        continue
                    d = snap.distance(dest, e.pos)
                    if d <= rng:
                        if d <= 1 or snap.board is None:
                            has_target = True
                            break
                        try:
                            los = snap.board.has_line_of_sight(dest, e.pos, occupied=occ - {e.pos}, flying_target=e.flying)
                        except TypeError:
                            los = snap.board.has_line_of_sight(dest, e.pos, occupied=occ - {e.pos})
                        if los:
                            has_target = True
                            break
                if not has_target:
                    for t in snap.tokens:
                        if t.alive and t.pos is not None and t.max_hp > 0 and t.owner != seat:
                            if snap.distance(dest, t.pos) <= rng:
                                has_target = True
                                break
                delta += 0.9 if has_target else -1.1
        return delta
    if cmd.kind == "commit_actions" and fr is not None and fr.pos is not None:
        cards = _commit_cards(cmd, snap, cat)
        reloading = _frame_reloading_groups(fr, cat)
        enemies = [e for e in snap.enemies() if e.pos is not None]
        min_e = min((snap.distance(fr.pos, e.pos) for e in enemies), default=99)
        total_mov = sum(max(0, fr.movement + c.movement) for c in cards)
        for c in cards:
            if c.group in reloading and c.is_attack:
                delta -= 2.2
            elif c.is_attack:
                rng = max(1, c.max_range)
                if fr.name in S.RANGE_BONUS_FRAMES and c.is_ranged:
                    rng += S.RANGE_BONUS_FRAMES[fr.name]
                if min_e <= rng + total_mov:
                    delta += 0.65
                else:
                    delta -= 1.05
        # Penalize committing 2+ cards from the same Reload weapon group in one
        # turn (the second triggers a wasted reload dud).
        reload_grps: dict[str, int] = {}
        for c in cards:
            if c.reload and c.is_attack:
                reload_grps[c.group] = reload_grps.get(c.group, 0) + 1
        for cnt in reload_grps.values():
            if cnt >= 2:
                delta -= 1.8 * (cnt - 1)
    return delta


# --- EXTENDED SUB-GOALS (13..24) for GA subset mutation & specialization ---

# 13. Strip-then-hammer initiative sequencing (EXTENDED)
def _g_strip_hammer_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.85 if snap.enemies() else 0.0


def _g_strip_hammer_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    score = 0.0
    for f in snap.mine():
        inits = []
        for ref in f.committed:
            if ref.key:
                c = cat.get(ref.key)
                if c is not None and c.is_attack:
                    inits.append((c.init, sum(c.attacks.values())))
        if len(inits) >= 2:
            inits.sort(reverse=True)
            if inits[0][0] - inits[-1][0] >= 3 and inits[-1][1] >= inits[0][1]:
                score += 0.8
    return score


def _g_strip_hammer_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_strip_hammer_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        if len(cards) >= 2:
            ranked = sorted(cards, key=lambda c: c.init, reverse=True)
            fast, slow = ranked[0], ranked[-1]
            if fast.init - slow.init >= 4:
                delta += 0.55
                if (fast.feint or fast.guard_break or fast.card_type == "booster") and sum(slow.attacks.values()) >= 2:
                    delta += 0.65
    return delta


# 14. Maximize effective multi-zone damage (EXTENDED)
def _g_max_dmg_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if snap.enemies() else 0.0


def _g_max_dmg_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    opp_dmg = sum(sum(e.damage.values()) for e in snap.enemies(alive_only=False))
    opp_dead = sum(1 for e in snap.enemies(alive_only=False) if not e.alive)
    return 0.4 * opp_dmg + 2.5 * opp_dead


def _g_max_dmg_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_max_dmg_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        for c in cards:
            delta += 0.16 * sum(c.attacks.values())
            if len(c.attack_zones) >= 2:
                delta += 0.35
            if c.guard_break:
                delta += 0.45
    return delta


# 15. Spread objective coverage (EXTENDED)
def _g_obj_spread_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    open_objs = [o for o in snap.objectives if not o.settled and _obj_tiles(o)]
    return 0.9 if len(open_objs) >= 2 and len(snap.mine()) >= 2 else 0.0


def _g_obj_spread_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    mine = [f for f in snap.mine() if f.pos is not None]
    open_objs = [o for o in snap.objectives if not o.settled and _obj_tiles(o)]
    if not mine or not open_objs:
        return 0.0
    covered: set[int] = set()
    for f in mine:
        best_i = min(range(len(open_objs)), key=lambda i: _min_dist(f.pos, _obj_tiles(open_objs[i]), snap))
        if _min_dist(f.pos, _obj_tiles(open_objs[best_i]), snap) <= 3:
            covered.add(best_i)
    return 1.1 * len(covered)


# 16. Seize high-ground elevation (EXTENDED)
def _g_elevation_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.8


def _g_elevation_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    my_e = sum(snap.elevation(f.pos) for f in snap.mine() if f.pos is not None)
    op_e = sum(snap.elevation(e.pos) for e in snap.enemies() if e.pos is not None)
    return 0.55 * (my_e - op_e)


def _g_elevation_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_elevation_progress, snap, next_snap, seat, cat)
    if cmd.kind in ("move", "deploy"):
        dest = _cmd_pos(cmd)
        if dest is not None:
            delta += 0.35 * snap.elevation(dest)
    return delta


# 17. Protect damaged frames (EXTENDED)
def _g_protect_hurt_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    hurt = [f for f in snap.mine() if any(f.is_stripped(z) for z in ZONES)]
    return 1.0 if hurt else 0.0


def _g_protect_hurt_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 0.0
    score = 0.0
    for f in snap.mine():
        if f.pos is None or not any(f.is_stripped(z) for z in ZONES):
            continue
        min_e = min(snap.distance(f.pos, e.pos) for e in enemies)
        score += 0.35 * min(min_e, 6)
        tile = snap.tile(f.pos)
        if tile is not None and tile.obstacle:
            score += 0.4
    return score


# 18. Deny enemy LoS & exposure (EXTENDED)
def _g_los_cover_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.75 if snap.enemies() else 0.0


def _g_los_cover_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    board = snap.board
    if board is None:
        return 0.0
    occ = snap.occupied()
    enemies = [e for e in snap.enemies() if e.pos is not None]
    exposed = 0.0
    for f in snap.mine():
        if f.pos is None:
            continue
        for e in enemies:
            d = snap.distance(f.pos, e.pos)
            if d <= 7:
                try:
                    los = board.has_line_of_sight(e.pos, f.pos, occupied=occ - {e.pos, f.pos}, flying_target=f.flying)
                except TypeError:
                    los = board.has_line_of_sight(e.pos, f.pos, occupied=occ - {e.pos, f.pos})
                if los:
                    exposed += 0.45 if any(f.is_stripped(z) for z in ZONES) else 0.25
    return -exposed


# 19. Maintain ranged standoff (EXTENDED)
def _g_ranged_standoff_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.8 if snap.enemies() else 0.0


def _g_ranged_standoff_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 0.0
    score = 0.0
    for f in snap.mine():
        if f.pos is None or f.name in S.NO_RANGED_FRAMES:
            continue
        has_ranged = any(
            (cat.get(k) is not None and cat.get(k).is_ranged)
            for _, k in f.hand
        )
        if not has_ranged:
            continue
        d = min(snap.distance(f.pos, e.pos) for e in enemies)
        if 3 <= d <= 7:
            score += 0.65
        elif d <= 1:
            score -= 0.75
    return score


# 20. Close melee gap safely (EXTENDED)
def _g_melee_gap_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.85 if snap.enemies() else 0.0


def _g_melee_gap_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 0.0
    score = 0.0
    for f in snap.mine():
        if f.pos is None:
            continue
        melee_bias = f.name in S.NO_RANGED_FRAMES or all(
            (cat.get(k) is None or not cat.get(k).is_ranged)
            for _, k in f.hand if cat.get(k) and cat.get(k).is_attack
        )
        if not melee_bias:
            continue
        d = min(snap.distance(f.pos, e.pos) for e in enemies)
        if d <= 2:
            score += 0.9
        else:
            score += 0.5 / (1.0 + 0.35 * d)
    return score


# 21. Avoid hazard tiles (EXTENDED)
def _g_hazards_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.9


def _g_hazards_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    pen = 0.0
    for f in snap.mine():
        if f.pos is not None:
            t = snap.tile(f.pos)
            if t is not None and hazard_for(t) is not None:
                pen -= 1.2
    return pen


def _g_hazards_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_hazards_progress, snap, next_snap, seat, cat)
    if cmd.kind in ("move", "deploy"):
        dest = _cmd_pos(cmd)
        if dest is not None:
            t = snap.tile(dest)
            if t is not None and hazard_for(t) is not None:
                delta -= 1.4
    return delta


# 22. Balanced deployment lanes (EXTENDED)
def _g_deploy_lanes_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if snap.phase == "setup" or (snap.pending or {}).get("kind") == "deploy" else 0.0


def _g_deploy_lanes_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    xs = sorted(f.pos.x for f in snap.mine() if f.pos is not None)
    if len(xs) < 2:
        return 0.0
    score = 0.0
    for a, b in zip(xs, xs[1:]):
        gap = b - a
        score += max(-1.0, 1.0 - 0.35 * abs(gap - 3))
    return score


def _g_deploy_lanes_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_deploy_lanes_progress, snap, next_snap, seat, cat)
    if cmd.kind == "deploy":
        dest = _cmd_pos(cmd)
        if dest is not None:
            mine_x = [f.pos.x for f in snap.mine() if f.pos is not None]
            if mine_x:
                nearest_gap = min(abs(dest.x - x) for x in mine_x)
                delta += max(-1.2, 1.0 - 0.35 * abs(nearest_gap - 3))
            # Mild preference for elevated deployment tiles aligned with objective columns
            delta += 0.25 * snap.elevation(dest)
    return delta


# 23. Use mobility/boosters for contact & tempo (EXTENDED)
def _g_mobility_contact_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.85 if snap.turn <= 4 else 0.6


def _g_mobility_contact_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    score = 0.0
    for f in snap.mine():
        for ref in f.committed:
            if ref.key:
                c = cat.get(ref.key)
                if c is not None and c.card_type == "booster":
                    score += 0.55
    return score


def _g_mobility_contact_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_mobility_contact_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        for c in cards:
            if c.card_type == "booster":
                delta += 0.55 + (0.45 if len(c.initiative) >= 2 else 0.0)
    return delta


# 24. Punish exposed / block-exhausted enemies (EXTENDED)
def _g_punish_exposed_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    for e in snap.enemies():
        if len(e.blockers()) == 0 or e.statuses:
            return 1.0
    return 0.35


def _g_punish_exposed_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    score = 0.0
    for e in snap.enemies():
        if len(e.blockers()) == 0:
            score += 0.7
        score += 0.35 * len(e.statuses)
    return score


def _g_punish_exposed_align(snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue) -> float:
    delta = _state_delta(_g_punish_exposed_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        if _attack_stopped_by_super_block(snap, cmd, cat):
            return delta - 1.2
        ef = snap.frame(str((cmd.payload or {}).get("id", "")))
        if ef and ef.alive:
            if len(ef.blockers()) == 0:
                delta += 1.35
            elif len(ef.blockers()) == 1:
                delta += 0.45
    return delta


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

# 25. Break or bypass face-up super blocks (EXTENDED)
def _enemy_super_block_cards(enemy: FrameView, cat: Catalogue) -> list[CardInfo]:
    out: list[CardInfo] = []
    for ref in enemy.committed + enemy.on_field:
        if ref.key:
            c = cat.get(ref.key)
            if c is not None and any(int(v or 0) >= 2 for v in c.blocks.values()):
                out.append(c)
    return out


def _g_break_super_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if any(_enemy_super_block_cards(e, cat) for e in snap.enemies()) else 0.0


def _g_break_super_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    opp_sb = sum(len(_enemy_super_block_cards(e, cat)) for e in snap.enemies())
    my_sb = sum(len(_enemy_super_block_cards(m, cat)) for m in snap.mine())
    return 0.85 * (my_sb - opp_sb)


def _zones_stopped_by_super_block(
    target: FrameView, zones: Mapping[str, int], card: Optional[CardInfo], cat: Catalogue
) -> bool:
    if not zones:
        return False
    if card is not None and card.guard_break and len(zones) >= 2:
        return False
    sb_zones = {
        z
        for bc in _enemy_super_block_cards(target, cat)
        for z, bv in bc.blocks.items()
        if bv >= 2
    }
    if not sb_zones:
        return False
    if card is not None and card.guard_break:
        return all(z in sb_zones for z in zones)
    return any(z in sb_zones for z in zones)


def _g_break_super_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_break_super_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        target = snap.frame(str((cmd.payload or {}).get("id", "")))
        if target is not None and target.seat != seat:
            card, zones = _attack_target_zones_and_card(snap, cmd, cat)
            if _attack_stopped_by_super_block(snap, cmd, cat):
                delta -= 2.4
            else:
                sbs = _enemy_super_block_cards(target, cat)
                if sbs:
                    # Hitting a super-block holder in a non-super zone (or with Guard Break)
                    # forces them to discard the super-block card or take real damage!
                    sb_non_super = {
                        z for bc in sbs for z, bv in bc.blocks.items() if bv == 1
                    }
                    if any(z in sb_non_super for z in zones) or (card is not None and card.guard_break):
                        delta += 1.6
                    else:
                        delta += 0.9
                else:
                    # Pivoting onto an enemy without a face-up super block
                    if any(_enemy_super_block_cards(e, cat) for e in snap.enemies()):
                        delta += 0.75
    elif cmd.kind == "commit_actions":
        sb_zones_opp: set[str] = set()
        non_sb_zones_opp: set[str] = set()
        for e in snap.enemies():
            for bc in _enemy_super_block_cards(e, cat):
                for z, bv in bc.blocks.items():
                    if bv >= 2:
                        sb_zones_opp.add(z)
                    elif bv == 1:
                        non_sb_zones_opp.add(z)
        if sb_zones_opp:
            for c in _commit_cards(cmd, snap, cat):
                if not c.is_attack:
                    continue
                az = set(c.attack_zones)
                if c.guard_break or len(az) >= 2:
                    delta += 0.55
                if az & non_sb_zones_opp:
                    delta += 0.45
                elif az and az <= sb_zones_opp and not c.guard_break:
                    delta -= 0.45
    return delta


# 26. Exploit elevation-induced zone shifts & avoid off-band melee whiffs (EXTENDED)
def _g_elev_zone_shift_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.95 if snap.enemies() else 0.0


def _g_elev_zone_shift_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 0.0
    score = 0.0
    for f in snap.mine():
        if f.pos is None:
            continue
        f_elev = snap.elevation(f.pos)
        melee_cards: list[CardInfo] = []
        for ref in f.committed:
            if not ref.resolved and ref.key:
                c = cat.get(ref.key)
                if c is not None and c.is_attack and not c.is_ranged:
                    melee_cards.append(c)
        if not melee_cards:
            for _, k in f.hand:
                c = cat.get(k)
                if c is not None and c.is_attack and not c.is_ranged:
                    melee_cards.append(c)
        if not melee_cards:
            continue
        near = min(enemies, key=lambda e: snap.distance(f.pos, e.pos))
        if snap.distance(f.pos, near.pos) > 3:
            continue
        delta_e = f_elev - snap.elevation(near.pos)
        if delta_e == 0:
            continue
        for c in melee_cards[:3]:
            shifted = S.elevation_shift(c.attacks, delta_e)
            if not shifted:
                score -= 0.55
            else:
                for z, dmg in shifted.items():
                    if near.is_stripped(z) or near.remaining(z) <= dmg:
                        score += 0.65
                    elif near.damage.get(z, 0) > 0:
                        score += 0.25
    return score


def _pending_card(snap: Snapshot, cat: Catalogue) -> Optional[CardInfo]:
    pending = snap.pending or {}
    key = str(pending.get("card") or "")
    return cat.get(key) if key else None


def _g_elev_zone_shift_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_elev_zone_shift_progress, snap, next_snap, seat, cat)
    if cmd.kind == "move":
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        card = _pending_card(snap, cat)
        if dest is not None and fr is not None and card is not None and card.is_attack and not card.is_ranged:
            d_elev = snap.elevation(dest)
            best = None
            for e in snap.enemies():
                if e.pos is None or snap.distance(dest, e.pos) > 1:
                    continue
                ed = d_elev - snap.elevation(e.pos)
                shifted = S.elevation_shift(card.attacks, ed)
                if not shifted:
                    val = -1.35
                else:
                    val = 0.0
                    if _zones_stopped_by_super_block(e, shifted, card, cat):
                        val -= 1.2
                    else:
                        for z, dmg in shifted.items():
                            if e.is_stripped(z) or e.remaining(z) <= dmg:
                                val += 1.25
                            elif e.damage.get(z, 0) > 0:
                                val += 0.45
                            else:
                                val += 0.15
                if best is None or val > best:
                    best = val
            if best is not None:
                delta += best
    return delta


# 27. Avoid slow negative-movement whiff commits (EXTENDED)
def _g_slow_whiff_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 0.95 if snap.enemies() else 0.0


def _g_slow_whiff_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 0.0
    score = 0.0
    for f in snap.mine():
        if f.pos is None:
            continue
        min_e = min(snap.distance(f.pos, e.pos) for e in enemies)
        for ref in f.committed:
            if ref.resolved or not ref.key:
                continue
            c = cat.get(ref.key)
            if c is None or not c.is_attack:
                continue
            bud = max(0, f.movement + c.movement)
            if not c.is_ranged:
                if c.init <= 4 and c.movement <= -2 and min_e > bud:
                    score -= 0.9
                elif c.init <= 4 and min_e <= max(1, bud):
                    score += 0.3
            else:
                if bud == 0 and c.init <= 2 and min_e > c.max_range:
                    score -= 0.7
    return score


def _g_slow_whiff_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_slow_whiff_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        fr = _pending_frame(snap)
        enemies = [e for e in snap.enemies() if e.pos is not None]
        if fr is not None and fr.pos is not None and enemies:
            cards = _commit_cards(cmd, snap, cat)
            min_e = min(snap.distance(fr.pos, e.pos) for e in enemies)
            has_fast_mob = any(
                (c.card_type == "booster" or c.movement >= 2) and c.init >= 6 for c in cards
            )
            for c in cards:
                if not c.is_attack:
                    continue
                bud = max(0, fr.movement + c.movement)
                if not c.is_ranged:
                    # Slow negative-movement melee swings get kited unless already in contact
                    # or paired with a fast booster/mobility card.
                    if c.init <= 4 and c.movement <= -1:
                        eff_reach = bud + (2 if has_fast_mob else 0)
                        if min_e > eff_reach:
                            delta -= 1.25
                        elif min_e > 1 and c.movement <= -2 and not has_fast_mob:
                            delta -= 0.65
                        elif min_e <= 1:
                            delta += 0.40
                    # Single-zone Low/High melee cards risk off-band whiff if on mismatched elevation
                    if len(c.attack_zones) == 1 and min_e <= max(2, bud + 1):
                        near = min(enemies, key=lambda e: snap.distance(fr.pos, e.pos))
                        ed = snap.elevation(fr.pos) - snap.elevation(near.pos)
                        if not S.elevation_shift(c.attacks, ed):
                            delta -= 0.75
                else:
                    # Low-mobility ranged shots (e.g. Railgun mov -3, Cannon/AR mov -2)
                    # whiff if LoS is currently blocked and no earlier card repositions.
                    if (bud <= 1 and c.movement <= -2) and not has_fast_mob:
                        rng = c.max_range + (S.RANGE_BONUS_FRAMES.get(fr.name, 0))
                        has_any_los = any(
                            snap.distance(fr.pos, e.pos) <= rng
                            and (snap.board is None or S.has_los(snap, fr.pos, e))
                            for e in enemies
                        )
                        if not has_any_los:
                            delta -= 1.15 if bud == 0 else 0.70
    return delta


# 28. Frontload pilot, drone, and action-economy tempo in Turns 1-3 (EXTENDED)
def _g_frontload_econ_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if int(snap.turn) <= 3 else 0.4


def _g_frontload_econ_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    rem_mult = max(0.3, (TURNS_PER_GAME - int(snap.turn) + 1) / float(TURNS_PER_GAME))
    my_drones = sum(1 for t in snap.tokens if t.alive and t.kind == "drone" and t.owner == seat)
    op_drones = sum(1 for t in snap.tokens if t.alive and t.kind == "drone" and t.owner != seat)
    my_invest = 0.0
    for f in snap.mine():
        for ref in f.committed + f.on_field:
            if ref.key:
                c = cat.get(ref.key)
                if c is not None:
                    if c.card_type in ("pilot", "drone", "frame"):
                        my_invest += 0.65
                    elif len(c.initiative) >= 2 or "extra action" in (c.text or "").lower() or "resolve twice" in (c.text or "").lower():
                        my_invest += 0.75
    return rem_mult * (1.25 * (my_drones - op_drones) + my_invest)


def _g_frontload_econ_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_frontload_econ_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        rem_mult = max(0.35, (TURNS_PER_GAME - int(snap.turn) + 1) / float(TURNS_PER_GAME))
        for c in _commit_cards(cmd, snap, cat):
            if c.card_type == "drone":
                delta += 1.25 * rem_mult
            elif c.card_type == "pilot":
                delta += 1.05 * rem_mult
            elif c.card_type == "frame":
                delta += 0.90 * rem_mult
            elif len(c.initiative) >= 2 or "extra action" in (c.text or "").lower() or "resolve twice" in (c.text or "").lower() or "draw" in (c.text or "").lower():
                delta += 0.95 * rem_mult
    return delta


# 29. Defend own siege/objective tokens by intercepting & focusing attackers (EXTENDED)
def _own_defend_tokens(snap: Snapshot, seat: int):
    out = []
    for o in snap.objectives:
        if o.settled:
            continue
        for t in snap.tokens_for(o):
            if not t.alive or t.max_hp <= 0 or t.pos is None:
                continue
            defended = (t.owner == seat) if t.owner is not None else (o.owner == seat)
            if defended:
                out.append((o, t))
    return out


def _g_defend_tokens_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if _own_defend_tokens(snap, seat) else 0.0


def _g_defend_tokens_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    toks = _own_defend_tokens(snap, seat)
    if not toks:
        return 0.0
    score = 0.0
    enemies = [e for e in snap.enemies() if e.pos is not None]
    for o, t in toks:
        val = float(o.value_for(seat))
        score += 0.8 * val * (t.hp / float(max(1, t.max_hp)))
        # Penalize healthy enemies standing close to our defend token
        for e in enemies:
            d = snap.distance(e.pos, t.pos)
            if d <= 4:
                score -= (0.45 * val) / (1.0 + 0.5 * d)
    return score


def _g_defend_tokens_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_defend_tokens_progress, snap, next_snap, seat, cat)
    toks = _own_defend_tokens(snap, seat)
    if not toks:
        return delta
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        target = snap.frame(str((cmd.payload or {}).get("id", "")))
        if target is not None and target.seat != seat and target.pos is not None:
            if not _attack_stopped_by_super_block(snap, cmd, cat):
                min_td = min(snap.distance(target.pos, t.pos) for _, t in toks)
                if min_td <= 3:
                    delta += 1.4 / (1.0 + 0.35 * min_td)
    elif cmd.kind == "move":
        dest = _cmd_pos(cmd)
        if dest is not None:
            enemies_near_tok = [
                e for e in snap.enemies()
                if e.pos is not None and min(snap.distance(e.pos, t.pos) for _, t in toks) <= 4
            ]
            if enemies_near_tok:
                best_e = min(enemies_near_tok, key=lambda e: snap.distance(dest, e.pos))
                d_e = snap.distance(dest, best_e.pos)
                delta += 0.65 / (1.0 + 0.4 * d_e)
    return delta


# 30. Prioritize VP targets (frames & objective tokens) over 0-VP drone chasing (EXTENDED)
def _g_vp_over_drones_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    has_opp_drone = any(t.alive and t.kind == "drone" and t.owner != seat for t in snap.tokens)
    return 1.0 if has_opp_drone else 0.0


def _g_vp_over_drones_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    # Value VP + enemy frame wear above raw drone clearing
    opp = 1 - seat
    vp_diff = float(snap.vp.get(str(seat), snap.vp.get(seat, 0)) or 0) - float(
        snap.vp.get(str(opp), snap.vp.get(opp, 0)) or 0
    )
    opp_dmg = sum(sum(e.damage.values()) for e in snap.enemies(alive_only=False))
    return 1.2 * vp_diff + 0.25 * opp_dmg


def _g_vp_over_drones_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_vp_over_drones_progress, snap, next_snap, seat, cat)
    if cmd.kind == "attack_target":
        payload = cmd.payload or {}
        pending = snap.pending or {}
        opts = pending.get("options") or ()
        tok_by_id = {t.id: t for t in snap.tokens}
        has_vp_opt = any(
            o.get("kind") == "frame"
            or (
                o.get("kind") == "token"
                and str(o.get("id", "")) in tok_by_id
                and tok_by_id[str(o.get("id", ""))].kind not in ("drone", "image")
            )
            for o in opts
        )
        if payload.get("kind") == "token":
            tok = tok_by_id.get(str(payload.get("id", "")))
            if tok is not None and tok.kind == "drone" and has_vp_opt:
                card = _pending_card(snap, cat)
                dmg = sum(card.attacks.values()) if card is not None else 2
                # Penalize wasting a heavy swing on a 0-VP drone when a frame or
                # scoring objective token is also a legal target!
                delta -= 0.75 + 0.25 * dmg
        elif payload.get("kind") == "frame" and has_vp_opt:
            if not _attack_stopped_by_super_block(snap, cmd, cat):
                delta += 0.45
    return delta


# 31. Contest recurring / high-value control objectives early (EXTENDED)
def _recurring_control_objs(snap: Snapshot) -> list[ObjectiveView]:
    out: list[ObjectiveView] = []
    for o in snap.objectives:
        if o.settled:
            continue
        if snap.tokens_for(o) or o.carrier:
            continue
        tiles = _obj_tiles(o)
        if not tiles:
            continue
        # Recurring / tally / multi-VP control objectives (e.g. Dome Campus)
        if o.tally or o.value_for(0) >= 2 or o.value_for(1) >= 2:
            out.append(o)
    return out


def _g_recurring_obj_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if _recurring_control_objs(snap) else 0.0


def _g_recurring_obj_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    objs = _recurring_control_objs(snap)
    if not objs:
        return 0.0
    rem = max(0.5, (TURNS_PER_GAME - int(snap.turn) + 1) / 3.0)
    mine = [f for f in snap.mine() if f.pos is not None]
    enemies = [e for e in snap.enemies() if e.pos is not None]
    score = 0.0
    for o in objs:
        tiles = set(_obj_tiles(o))
        vm = float(o.value_for(seat))
        vo = float(o.value_for(1 - seat))
        me_on = sum(1 for f in mine if f.pos in tiles)
        op_on = sum(1 for e in enemies if e.pos in tiles)
        if me_on > op_on:
            score += rem * vm * 1.15
        elif op_on > me_on:
            score -= rem * vo * 1.35
        elif me_on > 0 and me_on == op_on:
            score += rem * 0.35 * vo  # actively denying recurring enemy score
    return score


def _g_recurring_obj_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_recurring_obj_progress, snap, next_snap, seat, cat)
    objs = _recurring_control_objs(snap)
    if not objs:
        return delta
    if cmd.kind in ("move", "deploy"):
        dest = _cmd_pos(cmd)
        if dest is not None:
            enemies = [e for e in snap.enemies() if e.pos is not None]
            for o in objs:
                tiles = _obj_tiles(o)
                tset = set(tiles)
                op_on = sum(1 for e in enemies if e.pos in tset)
                d1 = _min_dist(dest, tiles, snap)
                if d1 == 0:
                    # Huge bonus for stepping on an enemy-held recurring objective
                    delta += (1.35 if op_on > 0 else 0.85) * float(o.value_for(seat))
                elif op_on > 0 and d1 <= 2:
                    delta += 0.45 / (1.0 + 0.5 * d1)
    return delta


# 32. Endgame VP-lead lock vs comeback aggression (Turns 4-5) (EXTENDED)
def _g_endgame_lock_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if int(snap.turn) >= max(3, TURNS_PER_GAME - 1) else 0.0


def _g_endgame_lock_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    opp = 1 - seat
    my_vp = float(snap.vp.get(str(seat), snap.vp.get(seat, 0)) or 0)
    op_vp = float(snap.vp.get(str(opp), snap.vp.get(opp, 0)) or 0)
    mine = [f for f in snap.mine() if f.pos is not None]
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if my_vp >= op_vp:
        # Ahead or tied late: value surviving frames & keeping stripped frames alive
        safe_alive = sum(1.0 if not any(f.is_stripped(z) for z in ZONES) else 0.45 for f in mine)
        return 1.3 * (my_vp - op_vp) + 0.9 * safe_alive
    # Behind late: value stripping/killing enemy frames & contesting open objectives
    opp_hurt = sum(1.2 if any(e.is_stripped(z) for z in ZONES) else 0.2 * sum(e.damage.values()) for e in enemies)
    return 1.5 * (my_vp - op_vp) + 0.7 * opp_hurt - 1.1 * len(enemies)


def _g_endgame_lock_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_endgame_lock_progress, snap, next_snap, seat, cat)
    opp = 1 - seat
    my_vp = float(snap.vp.get(str(seat), snap.vp.get(seat, 0)) or 0)
    op_vp = float(snap.vp.get(str(opp), snap.vp.get(opp, 0)) or 0)
    if cmd.kind == "move":
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        if dest is not None and fr is not None and my_vp > op_vp and any(fr.is_stripped(z) for z in ZONES):
            # When protecting a late lead, pull a stripped frame away from lethal contact
            enemies = [e for e in snap.enemies() if e.pos is not None]
            if enemies:
                d_new = min(snap.distance(dest, e.pos) for e in enemies)
                d_old = min(snap.distance(fr.pos, e.pos) for e in enemies) if fr.pos is not None else d_new
                if d_new > d_old and d_old <= 2:
                    delta += 0.95
    elif cmd.kind == "attack_target" and my_vp < op_vp:
        if (cmd.payload or {}).get("kind") == "frame" and not _attack_stopped_by_super_block(snap, cmd, cat):
            target = snap.frame(str((cmd.payload or {}).get("id", "")))
            if target is not None and any(target.is_stripped(z) for z in ZONES):
                delta += 1.15
    return delta


# 33. Hunt Fugitive / Relic-carrier / high-bounty targets & protect our own (EXTENDED)
def _bounty_targets(snap: Snapshot, seat: int) -> tuple[list[FrameView], list[FrameView]]:
    """Return `(enemy_bounties, my_bounties)` for active Fugitive / carrier objectives."""
    enemy_b: list[FrameView] = []
    my_b: list[FrameView] = []
    seen: set[str] = set()
    for o in snap.objectives:
        if o.settled:
            continue
        fids = []
        if o.carrier:
            fids.append(o.carrier)
        for t in snap.tokens_for(o):
            if t.alive and t.carrier:
                fids.append(t.carrier)
        if getattr(o, "target", None):
            fids.append(str(o.target))
        for fid in fids:
            if fid in seen:
                continue
            fr = snap.frame(fid)
            if fr is not None and fr.alive:
                seen.add(fid)
                if fr.seat == seat:
                    my_b.append(fr)
                else:
                    enemy_b.append(fr)
    return enemy_b, my_b


def _g_hunt_bounty_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    eb, mb = _bounty_targets(snap, seat)
    return 1.0 if (eb or mb) else 0.0


def _g_hunt_bounty_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    eb, mb = _bounty_targets(snap, seat)
    score = 0.0
    mine = [f for f in snap.mine() if f.pos is not None]
    enemies = [e for e in snap.enemies() if e.pos is not None]
    for e in eb:
        score += 0.45 * sum(e.damage.values())
        if any(e.is_stripped(z) for z in ZONES):
            score += 1.6
        if e.pos is not None and mine:
            d = min(snap.distance(f.pos, e.pos) for f in mine)
            score += 1.1 / (1.0 + 0.4 * d)
    for m in mb:
        score -= 0.45 * sum(m.damage.values())
        if m.pos is not None and enemies:
            d = min(snap.distance(m.pos, e.pos) for e in enemies)
            if d <= 2:
                score -= 0.9 / (1.0 + 0.5 * d)
    return score


def _g_hunt_bounty_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_hunt_bounty_progress, snap, next_snap, seat, cat)
    eb, mb = _bounty_targets(snap, seat)
    eb_ids = {e.id for e in eb}
    if cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        tid = str((cmd.payload or {}).get("id", ""))
        if tid in eb_ids and not _attack_stopped_by_super_block(snap, cmd, cat):
            delta += 1.85
    elif cmd.kind == "move":
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        if dest is not None and fr is not None:
            if eb and fr.id not in {m.id for m in mb}:
                d1 = min((snap.distance(dest, e.pos) for e in eb if e.pos is not None), default=99)
                d0 = min((snap.distance(fr.pos, e.pos) for e in eb if e.pos is not None), default=99) if fr.pos is not None else d1
                if d1 < d0:
                    delta += 0.55 * (d0 - d1) / (1.0 + 0.35 * d1)
    return delta


# 34. Strip enemy block economy before heavy low-init finishers (EXTENDED)
def _g_block_strip_seq_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if snap.enemies() else 0.0


def _g_block_strip_seq_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    # Reward having enemies with few remaining uncommitted/face-up blocks while we
    # still have unresolved heavy attacks ready to land.
    my_heavy = 0
    for f in snap.mine():
        for ref in f.committed:
            if not ref.resolved and ref.key:
                c = cat.get(ref.key)
                if c is not None and c.is_attack and not c.feint and sum(c.attacks.values()) >= 3:
                    my_heavy += 1
    opp_drained = sum(1 for e in snap.enemies() if len(e.committed) + len(e.on_field) <= 1)
    return 0.45 * opp_drained * max(1, my_heavy)


def _g_block_strip_seq_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_block_strip_seq_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        if len(cards) >= 2:
            ranked = sorted(cards, key=lambda c: c.init, reverse=True)
            fast, slow = ranked[0], ranked[-1]
            # Fast stripper (multi-zone, guard_break, or feint at init >= 5)
            # followed by a heavy real finisher (>= 3 damage) at lower init!
            if fast.is_attack and slow.is_attack and not slow.feint and fast.init > slow.init:
                if sum(slow.attacks.values()) >= 3 and (fast.feint or fast.guard_break or len(fast.attack_zones) >= 2):
                    delta += 1.05
    elif cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        target = snap.frame(str((cmd.payload or {}).get("id", "")))
        card = _pending_card(snap, cat)
        if target is not None and target.seat != seat and card is not None and not card.feint:
            if not _attack_stopped_by_super_block(snap, cmd, cat):
                # Prefer landing heavy swings on enemies already low on blocks
                if sum(card.attacks.values()) >= 3 and len(target.committed) + len(target.on_field) <= 1:
                    delta += 0.95
    return delta


# 35. Overwhelm a worn-down or super-block target with cross-zone multi-frame pressure (EXTENDED)
def _g_overwhelm_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if len(snap.mine()) >= 2 and snap.enemies() else 0.0


def _g_overwhelm_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    mine = [f for f in snap.mine() if f.pos is not None]
    if not enemies or len(mine) < 2:
        return 0.0
    best = 0.0
    for e in enemies:
        # Count distinct attack zones committed by our frames within threat distance of `e`
        zones_cov: set[str] = set()
        n_frames = 0
        for f in mine:
            d = snap.distance(f.pos, e.pos)
            f_zones: set[str] = set()
            for ref in f.committed:
                if not ref.resolved and ref.key:
                    c = cat.get(ref.key)
                    if c is not None and c.is_attack and not c.feint:
                        rng = max(1, c.max_range) + (S.RANGE_BONUS_FRAMES.get(f.name, 0) if c.is_ranged else 0)
                        if d <= rng + max(0, f.movement + c.movement):
                            f_zones.update(c.attack_zones)
            if f_zones:
                n_frames += 1
                zones_cov.update(f_zones)
        if n_frames >= 2 or len(zones_cov) >= 2:
            vuln = 1.45 if (any(e.is_stripped(z) for z in ZONES) or _enemy_super_block_cards(e, cat)) else 1.0
            sc = vuln * (0.55 * len(zones_cov) + 0.50 * max(0, n_frames - 1))
            if sc > best:
                best = sc
    return best


def _g_overwhelm_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_overwhelm_progress, snap, next_snap, seat, cat)
    if cmd.kind == "commit_actions":
        cards = _commit_cards(cmd, snap, cat)
        az: set[str] = set()
        for c in cards:
            if c.is_attack and not c.feint:
                az.update(c.attack_zones)
        if len(az) >= 2:
            delta += 0.55 * (len(az) - 1)
    elif cmd.kind == "attack_target" and (cmd.payload or {}).get("kind") == "frame":
        target = snap.frame(str((cmd.payload or {}).get("id", "")))
        if target is not None and target.seat != seat and not _attack_stopped_by_super_block(snap, cmd, cat):
            if sum(target.damage.values()) >= 2 or _enemy_super_block_cards(target, cat):
                delta += 0.90
    return delta


# 36. Preserve unresolved offensive cards on choose_block & avoid crossfire block-shred (EXTENDED)
def _g_preserve_offense_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if snap.enemies() else 0.0


def _g_preserve_offense_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    def _unresolved_off(frames_list) -> float:
        tot = 0.0
        for f in frames_list:
            for ref in f.committed:
                if not ref.resolved and ref.key:
                    c = cat.get(ref.key)
                    if c is not None and c.is_attack and not c.feint:
                        tot += 0.55 + 0.25 * sum(c.attacks.values())
        return tot

    return 0.7 * (_unresolved_off(snap.mine()) - _unresolved_off(snap.enemies()))


def _g_preserve_offense_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_preserve_offense_progress, snap, next_snap, seat, cat)
    if cmd.kind == "choose_block":
        uid = str((cmd.payload or {}).get("uid", ""))
        pending = snap.pending or {}
        chosen = next((o for o in (pending.get("options") or ()) if str(o.get("uid", "")) == uid), None)
        if chosen is not None:
            key = str(chosen.get("key", ""))
            c = cat.get(key)
            zones = list(pending.get("zones") or ())
            if c is not None:
                # Keeping a super block is massive value (0 cards lost!)
                if any(c.blocks.get(z, 0) >= 2 for z in zones):
                    delta += 2.0
                elif chosen.get("resolved"):
                    delta += 1.25
                elif c.is_attack and not c.feint:
                    # Penalize burning an unresolved high-damage offensive card
                    delta -= 0.75 + 0.35 * sum(c.attacks.values())
    elif cmd.kind == "move":
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        if dest is not None and fr is not None:
            # Count how many unresolved non-feint attacks this frame still wants to fire
            unres = sum(
                1 for ref in fr.committed
                if not ref.resolved and ref.key and (cat.get(ref.key) is not None) and cat.get(ref.key).is_attack
            )
            if unres >= 1:
                threat_e = sum(
                    1 for e in snap.enemies()
                    if e.pos is not None and snap.distance(dest, e.pos) <= 2
                )
                if threat_e >= 2:
                    delta -= 0.65 * (threat_e - 1)
    return delta


# 37. Claim unobstructed ranged sightlines onto enemies & objectives (EXTENDED)
def _is_ranged_frame(frame: FrameView, cat: Catalogue) -> bool:
    if frame.name in S.NO_RANGED_FRAMES:
        return False
    for ref in frame.committed + frame.on_field:
        if ref.key:
            c = cat.get(ref.key)
            if c is not None and c.is_ranged and c.max_range >= 4:
                return True
    for _, k in frame.hand:
        c = cat.get(k)
        if c is not None and c.is_ranged and c.max_range >= 4:
            return True
    return False


def _g_ranged_los_active(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    return 1.0 if any(_is_ranged_frame(f, cat) for f in snap.mine()) else 0.0


def _g_ranged_los_progress(snap: Snapshot, seat: int, cat: Catalogue) -> float:
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies or snap.board is None:
        return 0.0
    score = 0.0
    for f in snap.mine():
        if f.pos is None or not _is_ranged_frame(f, cat):
            continue
        rng = 7 + S.RANGE_BONUS_FRAMES.get(f.name, 0)
        los_cnt = 0
        min_d = 99
        for e in enemies:
            d = snap.distance(f.pos, e.pos)
            if d < min_d:
                min_d = d
            if 2 <= d <= rng and S.has_los(snap, f.pos, e):
                los_cnt += 1
        score += 0.55 * min(2, los_cnt)
        if min_d <= 1:
            score -= 0.45
    return score


def _g_ranged_los_align(
    snap: Snapshot, seat: int, cmd: Command, next_snap: Optional[Snapshot], cat: Catalogue
) -> float:
    delta = _state_delta(_g_ranged_los_progress, snap, next_snap, seat, cat)
    if cmd.kind in ("move", "deploy") and snap.board is not None:
        dest = _cmd_pos(cmd)
        fr = _pending_frame(snap)
        if dest is not None and fr is not None and _is_ranged_frame(fr, cat):
            enemies = [e for e in snap.enemies() if e.pos is not None]
            rng = 7 + S.RANGE_BONUS_FRAMES.get(fr.name, 0)
            clear_e = sum(
                1 for e in enemies
                if 2 <= snap.distance(dest, e.pos) <= rng and S.has_los(snap, dest, e)
            )
            if clear_e > 0:
                delta += 0.70 * min(2, clear_e)
            elif enemies:
                delta -= 0.55
    return delta


class GoalRegistry:
    """Extensible registry of NetFrame strategic sub-goals."""

    def __init__(self, goals: Sequence[SubGoal] = ()) -> None:
        self._goals: dict[str, SubGoal] = {}
        for g in goals:
            self.register(g)

    def register(self, goal: SubGoal) -> SubGoal:
        self._goals[goal.id] = goal
        return goal

    def all_goals(self, *, include_extended: bool = True) -> list[SubGoal]:
        if include_extended:
            return list(self._goals.values())
        return [g for g in self._goals.values() if not g.extended]

    def all_goal_ids(self, *, include_extended: bool = True) -> list[str]:
        return [g.id for g in self.all_goals(include_extended=include_extended)]

    def get(self, goal_id: str) -> Optional[SubGoal]:
        return self._goals.get(goal_id)

    def get_by_ids(self, ids: Iterable[str]) -> list[SubGoal]:
        out: list[SubGoal] = []
        seen: set[str] = set()
        for gid in ids:
            g = self._goals.get(str(gid))
            if g is not None and g.id not in seen:
                out.append(g)
                seen.add(g.id)
        for req in sorted(ESSENTIAL_GOALS):
            if req not in seen and req in self._goals:
                out.append(self._goals[req])
                seen.add(req)
        return out

    def default_weights(self, *, include_extended: bool = True) -> dict[str, float]:
        return {g.id: float(g.default_weight) for g in self.all_goals(include_extended=include_extended)}


DEFAULT_GOALS: tuple[SubGoal, ...] = (
    # Core 12 goals (seeded with priorities informed by playtestlogs)
    SubGoal("control_scoring_objectives", "Control Objectives", "objectives",
            "Claim and hold scoring ground objectives through end of game.",
            3.40, False, frozenset(), _g_control_active, _g_control_progress, _g_control_align),
    SubGoal("destroy_objective_tokens", "Destroy Objective Tokens", "objectives",
            "Focus and destroy enemy siege/token objectives.",
            3.10, False, frozenset(), _g_siege_active, _g_siege_progress, _g_siege_align),
    SubGoal("escort_and_deliver_carriables", "Escort & Deliver Carriables", "objectives",
            "Pick up, protect, and deliver bomb/relic objective carriers.",
            2.90, False, frozenset(), _g_carrier_active, _g_carrier_progress, _g_carrier_align),
    SubGoal("contest_and_deny_enemy_objectives", "Deny Enemy Objectives", "objectives",
            "Contest enemy-held objectives or eliminate enemy holders.",
            2.65, False, frozenset(), _g_deny_obj_active, _g_deny_obj_progress, _g_deny_obj_align),
    SubGoal("focus_fire_kill_conversion", "Focus-Fire Kill Conversion", "combat",
            "Concentrate attacks on one vulnerable frame to exhaust blocks and kill.",
            2.60, False, frozenset(), _g_focus_kill_active, _g_focus_kill_progress, _g_focus_kill_align),
    SubGoal("exploit_stripped_zone_lethal", "Exploit Stripped Zone Lethal", "combat",
            "Finish enemy frames with a stripped or 1-HP armor zone.",
            2.80, False, frozenset(), _g_stripped_lethal_active, _g_stripped_lethal_progress, _g_stripped_lethal_align),
    SubGoal("prevent_one_shot_zone_death", "Prevent One-Shot Death", "survival",
            "Guard vulnerable zones and evade with high-init boosters when stripped.",
            2.45, False, frozenset(), _g_prevent_oneshot_active, _g_prevent_oneshot_progress, _g_prevent_oneshot_align),
    SubGoal("conserve_block_economy", "Conserve Block Economy", "survival",
            "Spend already-resolved or low-value cards to block; preserve heavy hitters.",
            2.05, False, frozenset(), _g_block_econ_active, _g_block_econ_progress, _g_block_econ_align),
    SubGoal("deploy_action_economy", "Deploy Action Economy", "economy",
            "Prioritize extra-action, multi-initiative, and draw/tempo cards early.",
            2.05, False, frozenset(), _g_action_econ_active, _g_action_econ_progress, _g_action_econ_align),
    SubGoal("establish_drone_network", "Establish Drone Network", "economy",
            "Summon persistent drones early for recurring free pressure.",
            1.95, False, frozenset(), _g_drones_active, _g_drones_progress, _g_drones_align),
    SubGoal("leverage_pilot_and_frame_synergy", "Pilot & Frame Synergy", "economy",
            "Play high-impact Pilot and Frame signature cards instead of raw attack spam.",
            1.85, False, frozenset(), _g_pilot_frame_active, _g_pilot_frame_progress, _g_pilot_frame_align),
    SubGoal("avoid_reload_and_dead_actions", "Avoid Dead Actions", "discipline",
            "Never commit reload duds or out-of-range attacks with no legal target.",
            2.20, False, frozenset(), _g_avoid_dead_active, _g_avoid_dead_progress, _g_avoid_dead_align),
    # Extended 12 goals (available for GA subset mutation)
    SubGoal("strip_then_hammer_sequencing", "Strip-Then-Hammer Sequencing", "combat",
            "Pair a fast stripper/feint/booster with a slower heavy finisher.",
            1.55, True, frozenset(), _g_strip_hammer_active, _g_strip_hammer_progress, _g_strip_hammer_align),
    SubGoal("maximize_effective_damage", "Maximize Effective Damage", "combat",
            "Favor multi-zone, Guard Break, and high-damage swings.",
            1.40, True, frozenset(), _g_max_dmg_active, _g_max_dmg_progress, _g_max_dmg_align),
    SubGoal("spread_objective_coverage", "Spread Objective Coverage", "objectives",
            "Divide frames across distinct open objectives rather than clumping.",
            1.65, True, frozenset(), _g_obj_spread_active, _g_obj_spread_progress, None),
    SubGoal("seize_high_ground_elevation", "Seize High Ground", "positioning",
            "Claim higher elevation for melee shifts and sightline advantage.",
            1.30, True, frozenset(), _g_elevation_active, _g_elevation_progress, _g_elevation_align),
    SubGoal("protect_damaged_frames", "Protect Damaged Frames", "survival",
            "Pull stripped frames to cover/distance while preserving objective value.",
            1.60, True, frozenset(), _g_protect_hurt_active, _g_protect_hurt_progress, None),
    SubGoal("deny_enemy_los_and_exposure", "Deny Enemy LoS", "positioning",
            "Minimize exposure to enemy ranged sightlines.",
            1.25, True, frozenset(), _g_los_cover_active, _g_los_cover_progress, None),
    SubGoal("maintain_ranged_standoff", "Maintain Ranged Standoff", "positioning",
            "Keep ranged frames in effective band outside enemy melee reach.",
            1.20, True, frozenset(), _g_ranged_standoff_active, _g_ranged_standoff_progress, None),
    SubGoal("close_melee_gap_safely", "Close Melee Gap", "positioning",
            "Advance melee frames into striking distance.",
            1.35, True, frozenset(), _g_melee_gap_active, _g_melee_gap_progress, None),
    SubGoal("avoid_hazard_tiles", "Avoid Hazard Tiles", "positioning",
            "Stay off damage-dealing hazard tiles unless winning decisive VP.",
            1.50, True, frozenset(), _g_hazards_active, _g_hazards_progress, _g_hazards_align),
    SubGoal("balanced_deployment_lanes", "Balanced Deployment Lanes", "positioning",
            "Deploy frames with clean lateral spacing and elevation.",
            1.45, True, frozenset(), _g_deploy_lanes_active, _g_deploy_lanes_progress, _g_deploy_lanes_align),
    SubGoal("use_mobility_for_contact", "Mobility & Boosters", "economy",
            "Use boosters and mobility cards to guarantee range and objective reach.",
            1.35, True, frozenset(), _g_mobility_contact_active, _g_mobility_contact_progress, _g_mobility_contact_align),
    SubGoal("punish_exposed_enemies", "Punish Exposed Enemies", "combat",
            "Attack enemies that have already exhausted their committed blocks.",
            1.70, True, frozenset(), _g_punish_exposed_active, _g_punish_exposed_progress, _g_punish_exposed_align),
    SubGoal("break_or_bypass_super_blocks", "Break or Bypass Super Blocks", "combat",
            "Force discard of face-up super blocks via non-super zones/Guard Break or pivot away.",
            2.10, True, frozenset(), _g_break_super_active, _g_break_super_progress, _g_break_super_align),
    SubGoal("exploit_elevation_zone_shift", "Elevation Zone Shift", "positioning",
            "Use elevation deltas to shift melee strikes into damaged/open zones and avoid off-band whiffs.",
            1.80, True, frozenset(), _g_elev_zone_shift_active, _g_elev_zone_shift_progress, _g_elev_zone_shift_align),
    SubGoal("avoid_slow_whiff_commits", "Avoid Slow Whiff Commits", "discipline",
            "Avoid committing slow negative-movement attacks out of reliable reach or LoS.",
            2.00, True, frozenset(), _g_slow_whiff_active, _g_slow_whiff_progress, _g_slow_whiff_align),
    SubGoal("frontload_pilot_drone_economy", "Frontload Pilot & Drone Tempo", "economy",
            "Prioritize pilots, drones, and extra-action economy in Turns 1-3 for compound value.",
            2.20, True, frozenset(), _g_frontload_econ_active, _g_frontload_econ_progress, _g_frontload_econ_align),
    SubGoal("defend_own_objective_tokens", "Defend Own Siege Tokens", "objectives",
            "Intercept and focus enemies threatening our defendable siege/objective tokens.",
            2.35, True, frozenset(), _g_defend_tokens_active, _g_defend_tokens_progress, _g_defend_tokens_align),
    SubGoal("prioritize_vp_over_drone_chasing", "VP Targets Over Drones", "combat",
            "Avoid wasting heavy swings on 0-VP enemy drones when frames or objective tokens are in range.",
            2.15, True, frozenset(), _g_vp_over_drones_active, _g_vp_over_drones_progress, _g_vp_over_drones_align),
    SubGoal("contest_recurring_objectives_early", "Contest Recurring Objectives", "objectives",
            "Claim and deny recurring/multi-VP control objectives before they snowball across turns.",
            2.30, True, frozenset(), _g_recurring_obj_active, _g_recurring_obj_progress, _g_recurring_obj_align),
    SubGoal("press_advantage_and_lock_vp_lead", "Endgame VP Lead Lock", "objectives",
            "Protect surviving frames and objective holds when leading late; escalate kills when behind.",
            2.10, True, frozenset(), _g_endgame_lock_active, _g_endgame_lock_progress, _g_endgame_lock_align),
    SubGoal("hunt_high_value_and_fugitive_targets", "Hunt Bounty & Carriers", "objectives",
            "Focus and pursue enemy Fugitive/Relic carriers while screening our own bounty frames.",
            2.45, True, frozenset(), _g_hunt_bounty_active, _g_hunt_bounty_progress, _g_hunt_bounty_align),
    SubGoal("strip_enemy_blocks_before_heavy_hit", "Block-Strip Sequencing", "combat",
            "Pair fast block-strippers ahead of heavy finishers and hammer block-drained targets.",
            2.05, True, frozenset(), _g_block_strip_seq_active, _g_block_strip_seq_progress, _g_block_strip_seq_align),
    SubGoal("overwhelm_cross_zone_focus", "Cross-Zone Overwhelm", "combat",
            "Converge multiple frames and distinct attack zones onto worn-down or super-block targets.",
            2.15, True, frozenset(), _g_overwhelm_active, _g_overwhelm_progress, _g_overwhelm_align),
    SubGoal("preserve_unresolved_offense_on_block", "Preserve Offense On Block", "survival",
            "Keep super/resolved blockers over burning unresolved attacks and avoid multi-enemy block-shred crossfire.",
            2.20, True, frozenset(), _g_preserve_offense_active, _g_preserve_offense_progress, _g_preserve_offense_align),
    SubGoal("claim_clear_ranged_sightlines", "Clear Ranged Sightlines", "positioning",
            "Position ranged frames on unobstructed sightlines onto enemies at safe standoff.",
            1.95, True, frozenset(), _g_ranged_los_active, _g_ranged_los_progress, _g_ranged_los_align),
)

DEFAULT_GOAL_REGISTRY = GoalRegistry(DEFAULT_GOALS)

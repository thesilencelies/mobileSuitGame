"""The tactical evaluation: what a card is worth, and what a tile is worth.

Two halves.

**The card scorer** is a port of the ideas in `simulation/simulate.py` --
relative initiative, zone coverage against the opponent's attack profile,
concentration, dominated-card filtering, reload-awareness and a survival
override. Those ideas survive the move to a real board, but the abstraction
they came from assumed every attack always connects. Here they are multiplied
by an **opportunity** term: what that card can actually do this turn, given
where the frames are standing, what it can reach, and whether anything is in
range and in line of sight.

**The positional evaluator** is the part the abstraction never had: expected
damage from a candidate tile (including the melee elevation shift), objective
proximity, exposure to enemy line of sight, and standoff range for ranged
weapons.

Nothing here reads game state -- it works entirely on a `Snapshot` built from
one seat's redacted view.
"""

from __future__ import annotations

import math
import random
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Sequence

from ..engine.hazards import hazard_for
from ..engine.types import Pos, TURNS_PER_GAME, ZONES
from .params import AIParams
from .policy import ResolvedFramePolicy
from .view import (
    NO_RANGED_FRAMES,
    RANGE_BONUS_FRAMES,
    CardInfo,
    CardRef,
    FrameView,
    ObjectiveView,
    Snapshot,
)

# --------------------------------------------------------------------------
# Constants that are not worth exposing as parameters
# --------------------------------------------------------------------------

#: Tempo value of an attack the opponent blocks, relative to one that lands.
FORCE_WEIGHT = 0.35

#: Value of breaking a face-up super-block card by attacking its non-super
#: zone (e.g. hitting Mid into Shield_Full Guard or Shield_Push on so it is
#: discarded instead of kept).
SUPER_BREAK_VALUE = 1.8

#: Extra tempo value of forcing a known face-up unresolved card to discard,
#: cancelling its own action for the turn.
UNRESOLVED_STRIP_BONUS = 0.75

#: Continuous per-zone wear-down weight: rewards concentrating hits onto an
#: already-damaged or thinner zone (e.g. via melee elevation shift) even when
#: `params.lethality` is 0.
ZONE_WEAR_WEIGHT = 0.45

#: Value of destroying an enemy frame, in "damage marks". One VP plus the loss
#: of everything that frame would have done for the rest of the game.
KILL_VALUE = 7.0

#: Value of pushing a zone to its last hit (the -1 initiative/cards/movement
#: penalty, plus being one hit from death).
LAST_HIT_VALUE = 1.2

#: Cost of one mark of hazard damage, per turn still to be played, for a tile
#: that deals it at the end of every turn (the Railway's rails). Priced above
#: a mark of ordinary incoming damage because it is certain rather than
#: likely, and no block stops it.
HAZARD_TILE_COST = 0.6

#: Multiplier on a card's offence when it has no reachable target this turn.
#: Not zero -- it can still block, and next turn exists. This is the default
#: behind `AIParams.reach`, which is what the agent actually reads; it stays a
#: module constant because `agent._card_loss` wants the same number for the
#: same reason and a parameterless caller should still get the old answer.
NO_TARGET = 0.15

#: Multiplier when the *other* committed card's movement could bring this one
#: into range, but this card cannot get there on its own.
PAIR_ASSIST = 0.65

#: Ceiling on the modelled chance an attack is blocked.
MAX_BLOCK_PROB = 0.88

#: Per-tile discount on an attack the frame cannot make yet. A melee weapon
#: three tiles from its target is worth 0.72**3 -- about a third -- of what it
#: would be worth landed, which is a gradient to walk up without ever rating a
#: future hit above a real one. The default behind `AIParams.approach_falloff`.
APPROACH_DISCOUNT = 0.72

#: The largest one-shot risk `caution` can be asked to ignore. A zone counts
#: as one-shot-able once the chance of it happening reaches
#: `CAUTION_SPAN * (1 - caution)`. The span is small because the risks are:
#: in the game this was calibrated on, 12 of 127 Mid-attacking cards in the
#: pool could destroy the frame's Mid armour outright, which over two played
#: cards is a 6% chance -- so a lever whose range stopped at 50% would have
#: had one useful setting at either end and nothing in between.
CAUTION_SPAN = 0.25

#: Extra actions a card buys, keyed by card. Everything else the scorer needs
#: it reads off printed numbers; this cannot be, because "play 1 extra action"
#: is text, and the AI does not read text. It is a table of three because
#: there are only three such cards in the game -- and leaving them out is not
#: neutral, it is scoring a whole second hand at zero.
#:
#: The value is in *actions bought*, which is the unit the tempo term wants.
#: `Parallel Action` buys no extra action; it buys a second hand to choose it
#: from, which is worth a fraction of one. There is precedent for a small
#: named table here: `view.NO_RANGED_FRAMES` and `RANGE_BONUS_FRAMES` are the
#: same shape of fact, and the same maintenance burden -- if a card is added
#: that buys actions, it belongs in this dict.
ACTION_ECONOMY: dict[str, float] = {
    "Wunderkid_Hyper": 1.0,              # next turn: play 1 extra action
    "Bruiser_Relentless Assault": 1.0,   # this turn: other actions resolve twice
    "Wunderkid_Parallel Action": 0.5,    # next turn: a second hand to pick from
}

#: What one action is worth, in the units `score_hand` already counts in.
#: Calibrated against the offence term: an action is roughly one landed attack
#: of average size, and the pool's average attack is a shade over 2 marks.
ACTION_VALUE = 2.2

#: How much of a summoned attacker's future output to believe. A drone with 1
#: hit point in front of three enemies does not get four turns of attacking,
#: and the scorer has no way to tell how long it will live -- so its damage is
#: counted per turn remaining and then halved.
SUMMON_CONFIDENCE = 0.5

#: Cost of committing an attack that a reload marker will swallow. The card
#: does nothing whatsoever -- it does not attack, force a block or trigger an
#: ability -- so it is a wholly wasted action, not merely a harmless one.
RELOAD_WASTE = 0.9


# --------------------------------------------------------------------------
# Deck / opponent profiles
# --------------------------------------------------------------------------


@dataclass
class Profile:
    """The tendencies of a set of cards, as the scorer needs them."""

    block_freq: dict[str, float] = field(default_factory=lambda: {z: 0.0 for z in ZONES})
    atk_weight: dict[str, float] = field(default_factory=lambda: {z: 0.0 for z in ZONES})
    atk_freq: dict[str, float] = field(default_factory=lambda: {z: 0.0 for z in ZONES})
    peak_atk: dict[str, int] = field(default_factory=lambda: {z: 0 for z in ZONES})
    atk_vals: dict[str, list[int]] = field(default_factory=lambda: {z: [] for z in ZONES})
    inits: list[int] = field(default_factory=list)
    ranged_share: float = 0.0
    n: int = 0


def quantile(values: Sequence[int], q: float) -> int:
    """The `q` quantile of `values`, nearest-rank. Empty -> 0."""
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[index]


def profile(cards: Sequence[CardInfo], *, peak_q: float = 1.0) -> Profile:
    """Aggregate cards into per-zone blocking/attacking tendencies.

    `peak_q` decides what counts as the opponent's "peak" hit on a zone. For
    cards actually seen in play the answer is the plain maximum (`1.0`) -- that
    card exists and can turn up again. For a *prior* built from the whole
    faction card pool the maximum is the scariest card in the game, which the
    opponent probably does not hold and is unlikely to commit this turn; taking
    a high quantile instead stops the survival term treating every zone as a
    one-shot risk from turn one and turtling the AI permanently.
    """
    prof = Profile()
    n = len(cards) or 1
    ranged = 0
    for card in cards:
        for zone in card.block_zones:
            # A super block is never spent, so it turns away more than one
            # attack over a game.
            prof.block_freq[zone] += 1.5 if card.blocks[zone] >= 2 else 1.0
        if card.is_ranged:
            ranged += 1
        prof.inits.append(card.init)
        if card.feint:
            continue                      # a feint deals no damage
        for zone in ZONES:
            damage = card.attacks.get(zone, 0)
            if damage <= 0:
                continue
            prof.atk_weight[zone] += damage
            prof.atk_freq[zone] += 1
            prof.atk_vals[zone].append(damage)
    for zone in ZONES:
        # Sorted once here so every later "how many of these hits kill me"
        # question is a bisect rather than a scan. `threat_profile` asks it
        # per zone per candidate hand, and the pool it asks about is the
        # opponent's whole faction list -- hundreds of cards.
        prof.atk_vals[zone].sort()
        prof.peak_atk[zone] = quantile(prof.atk_vals[zone], peak_q)
        prof.block_freq[zone] /= n
        prof.atk_weight[zone] /= n
        prof.atk_freq[zone] /= n
    prof.ranged_share = ranged / n
    prof.inits.sort()
    prof.n = len(cards)
    return prof


def blend(prior: Profile, observed: Profile, weight: float) -> Profile:
    """Mix an observed profile into a prior. `weight` is the observed share."""
    if observed.n == 0 or weight <= 0:
        return prior
    weight = min(1.0, max(0.0, weight))
    out = Profile()
    for zone in ZONES:
        out.block_freq[zone] = (
            prior.block_freq[zone] * (1 - weight) + observed.block_freq[zone] * weight
        )
        out.atk_weight[zone] = (
            prior.atk_weight[zone] * (1 - weight) + observed.atk_weight[zone] * weight
        )
        out.atk_freq[zone] = (
            prior.atk_freq[zone] * (1 - weight) + observed.atk_freq[zone] * weight
        )
        # A card seen dealing 3 to a zone is a fact and can do it again, so the
        # observed peak is taken at face value; the prior's peak has already
        # been damped to a quantile of the faction pool.
        out.peak_atk[zone] = max(prior.peak_atk[zone], observed.peak_atk[zone])
        out.atk_vals[zone] = sorted(
            list(prior.atk_vals[zone]) + list(observed.atk_vals[zone])
        )
    out.inits = sorted(prior.inits + observed.inits)
    out.ranged_share = (
        prior.ranged_share * (1 - weight) + observed.ranged_share * weight
    )
    out.n = max(prior.n, 1)
    return out


def rel_init(card: CardInfo, prof: Profile) -> float:
    """Where this card's initiative sits inside the opponent's spread.

    ~0 means it is slower than everything they have (so blocking with it costs
    it its own action); ~1 means it resolves first and can then block for free.
    """
    inits, n = prof.inits, len(prof.inits)
    if not n:
        return 0.5
    lo = bisect_left(inits, card.init)
    hi = bisect_right(inits, card.init)
    return (lo + hi) / (2 * n)


def carries_live_text(card: CardInfo) -> bool:
    """True when this card's worth is its text, and the engine runs that text.

    The scorer models printed stats, not card text. For an attacker the text is
    a rider on damage the scorer can already see, so comparing on stats is
    fair. For a card with no attack of its own the text *is* the card, and
    claiming another card "is never worse" than it is a claim about effects the
    scorer cannot see.

    Read straight off the catalogue's `notImplemented` flag, so it corrects
    itself as deferred effects land: the 24 pilot and 2 drone cards are
    currently inert and freely comparable, and the day their text is
    implemented they stop being pruned without anything here changing.
    """
    return bool(card.text.strip()) and not card.not_implemented and not card.is_attack


def dominates(a: CardInfo, b: CardInfo) -> bool:
    """True when playing `a` is never worse than `b`, and better somewhere.

    Feints are incomparable in both directions: a feint deals no damage but
    forces a block, which neither an attacker nor a blocker replicates. So is
    anything whose value lives in text the scorer does not model -- see
    `carries_live_text`.
    """
    if a.feint or b.feint:
        return False
    if carries_live_text(b):
        return False
    if a.key == b.key:
        return False
    if any(a.attacks.get(z, 0) < b.attacks.get(z, 0) for z in ZONES):
        return False
    if not set(b.block_zones) <= set(a.block_zones):
        return False
    if not set(b.super_block_zones) <= set(a.super_block_zones):
        return False
    if a.movement < b.movement:
        return False
    better = (
        any(a.attacks.get(z, 0) > b.attacks.get(z, 0) for z in ZONES)
        or len(a.block_zones) > len(b.block_zones)
        or len(a.super_block_zones) > len(b.super_block_zones)
        or a.movement > b.movement
    )
    return better


# --------------------------------------------------------------------------
# Frame-ability arithmetic the AI can work out from public information
# --------------------------------------------------------------------------


def movement_budget(frame: FrameView, card: Optional[CardInfo]) -> int:
    """`frame.movement` (already status- and damage-adjusted) plus the card."""
    budget = frame.movement
    if card is not None:
        move = card.movement
        if move < 0:
            name = frame.name
            if name == "Percival MkIV" and card.is_attack and len(card.block_zones) >= 2:
                move = min(0, move + 2)
            elif name == "VX4-Nautilus" and card.is_ranged:
                move = min(0, move + 2)
            elif name == "RipperSmasher":
                move = max(move, -1)
        budget += move
    return max(0, budget)


_BOOSTED_SELF_RE = re.compile(r"boosted\s*[({]?\s*(\d+)")
_REPAIR_RE = re.compile(r"repair\s+(\d+)")
_REPOSITION_RE = re.compile(r"opposing frame within\s+(\d+).*?move them\s+(\d+)")
_SUMMON_COUNT_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4}
_SUMMON_COUNT_RE = re.compile(r"summon\s+(one|two|three|four|\d+)")
_FRAME_SHIELD_CAP: Mapping[str, int] = {
    "Elemiah": 3,   # Shield 2 -> max 3
    "Hannael": 2,   # Shield 1 -> max 2
}


def card_climb_free(card: Optional[CardInfo]) -> bool:
    """True for cards whose text lets movement ignore elevation climb costs (`Booster_Jump`)."""
    return bool(card is not None and "ignores elevation" in (card.text or "").lower())


def effective_movement_budget(frame: FrameView, card: Optional[CardInfo]) -> int:
    """Total tiles this card lets `frame` traverse in a turn (including multi-initiative cards).

    `Booster_Quick Step` has `initiative = (8, 1)` and acts twice if not
    consumed, giving two full movement steps rather than one.
    """
    base = movement_budget(frame, card)
    if card is not None and len(card.initiative) > 1:
        return base * len(card.initiative)
    return base


def boosted_turns_from_text(card: Optional[CardInfo]) -> int:
    """Duration of a self-applied `Boosted N` buff parsed from card text (`Booster_Accelerate`)."""
    if card is None or not card.text:
        return 0
    low = card.text.lower()
    if any(w in low for w in ("opposing", "enemy", "target")):
        return 0
    m = _BOOSTED_SELF_RE.search(low)
    return int(m.group(1)) if m else 0


def summon_count_from_text(card: Optional[CardInfo]) -> int:
    """How many drones a summon card places (e.g. `Summon two attack dogs` -> 2)."""
    if card is None or not card.summons:
        return 0
    m = _SUMMON_COUNT_RE.search((card.text or "").lower())
    if not m:
        return 1
    tok = m.group(1)
    return _SUMMON_COUNT_WORDS.get(tok, int(tok) if tok.isdigit() else 1)


def repair_amount_from_text(card: Optional[CardInfo]) -> int:
    """Armour marks repaired by card text (`Frame_Bio-regen` -> 2)."""
    if card is None or not card.text:
        return 0
    m = _REPAIR_RE.search(card.text.lower())
    return int(m.group(1)) if m else 0


def adds_shield_from_text(card: Optional[CardInfo]) -> bool:
    """True for cards that add a shield counter (`Frame_Shield`)."""
    if card is None or not card.text:
        return False
    low = card.text.lower()
    return "add a shield" in low or "gain a shield" in low


def enemy_reposition_from_text(card: Optional[CardInfo]) -> tuple[int, int]:
    """`(reach, steps)` for cards that displace an opposing frame (`Frame_Call of Nature`)."""
    if card is None or not card.text:
        return (0, 0)
    m = _REPOSITION_RE.search(card.text.lower())
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def ranged_defense_from_text(card: Optional[CardInfo]) -> int:
    """Ranged-attack range reduction parsed from card text (`Basic_Dodge` -> 8)."""
    if card is None or not card.text:
        return 0
    m = re.search(r"ranged attacks target at\s*-\s*(\d+)\s*range", card.text.lower())
    return int(m.group(1)) if m else 0


def is_escape_mobility_card(frame: FrameView, card: Optional[CardInfo]) -> bool:
    """True for high-init non-attack cards designed to disengage or dodge out of jeopardy.

    Matches Boosters with extra mobility or free climb (Full speed ahead, Jump,
    Evasive Maneuvers, Quick Step at Init 8+) and ranged-defense dodges (Basic_Dodge),
    without firing on stationary defensive/economy cards like Parry or Parallel Action.
    """
    if card is None or card.is_attack:
        return False
    if effective_init(frame, card) < 8:
        return False
    if ranged_defense_from_text(card) > 0 or card_climb_free(card):
        return True
    return card.movement > 0 or card.group == "Booster"


def escape_tile_safety(
    snap: Snapshot,
    frame: FrameView,
    pos: Pos,
    prof: Profile,
    los_cache: Optional[dict] = None,
    *,
    ranged_reduction: int = 0,
) -> float:
    """How cleanly standing on `pos` gets `frame` out of enemy attack jeopardy, 0..1.

    1.0 means outside every alive enemy's immediate melee reach (`movement + 1`)
    AND clear of ranged line-of-sight (accounting for `Basic_Dodge`'s range
    reduction). 0.65 means clear of immediate melee contact even if a ranged
    shot still has LoS. 0.3 means not yet clear of melee reach, but strictly
    creates >= 3 tiles of extra separation from the closest threat.
    """
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 1.0

    melee_clear = True
    ranged_clear = True
    ranged_cap = max(1, 8 - max(0, ranged_reduction))
    for enemy in enemies:
        dist = snap.distance(pos, enemy.pos)
        if dist <= enemy.movement + 1:
            melee_clear = False
        if prof.ranged_share > 0.05 and 1 < dist <= ranged_cap:
            if has_los(snap, pos, enemy, frame, los_cache):
                ranged_clear = False

    if melee_clear and ranged_clear:
        return 1.0
    if melee_clear:
        # Clear of immediate melee reach: how safe that is depends on how much
        # of the opponent's deck can actually shoot us from range.
        return max(0.50, 1.0 - 0.65 * min(1.0, prof.ranged_share))
    if frame.pos is not None:
        cur_min = min(snap.distance(frame.pos, e.pos) for e in enemies)
        new_min = min(snap.distance(pos, e.pos) for e in enemies)
        if new_min >= cur_min + 3:
            return 0.3
    return 0.0


def is_uncontested_objective_tile(snap: Snapshot, pos: Pos) -> bool:
    """True if `pos` is on an unsettled objective tile with no enemy within 2 tiles."""
    enemies = [e.pos for e in snap.enemies() if e.pos is not None]
    for obj in snap.objectives:
        if obj.settled or pos not in obj.tiles:
            continue
        if not any(snap.distance(pos, ep) <= 2 for ep in enemies):
            return True
    return False


def card_utility_value(
    card: Optional[CardInfo],
    frame: FrameView,
    snap: Snapshot,
    params: AIParams,
) -> float:
    """Contextual value for non-attack / utility card text (repair, shields, pull/shove).

    Zero when the condition is absent (e.g. repairing at full health, adding a
    shield at cap, or pulling with no enemy in range) so the AI plays these
    cards when they actually matter and keeps attacks/boosters when they don't.
    """
    if card is None or not card.text:
        return 0.0
    total = 0.0

    # Repair (e.g. Frame_Bio-regen: "Repair 2")
    rep = repair_amount_from_text(card)
    if rep > 0:
        dmg = sum(int(frame.damage.get(z, 0)) for z in ZONES)
        if dmg > 0:
            healed = min(rep, dmg)
            stripped = sum(1 for z in ZONES if frame.is_stripped(z))
            total += params.defense * (0.75 * healed + (1.8 if stripped else 0.0))

    # Add a shield (e.g. Frame_Shield)
    if adds_shield_from_text(card):
        cap = _FRAME_SHIELD_CAP.get(frame.name, 1)
        if frame.shields < cap:
            total += params.defense * (1.4 + 0.9 * frailty(frame))

    # Reposition an enemy (e.g. Frame_Call of Nature: within 6, move them 2)
    reach, steps = enemy_reposition_from_text(card)
    if reach > 0 and steps > 0 and frame.pos is not None:
        in_range = [
            e for e in snap.enemies()
            if e.pos is not None and snap.distance(frame.pos, e.pos) <= reach
        ]
        if in_range:
            obj_tiles: set[Pos] = set()
            for obj in snap.objectives:
                if not obj.settled:
                    obj_tiles.update(obj.tiles)
            on_obj = any(e.pos in obj_tiles for e in in_range)
            total += 0.7 * params.positioning + (1.5 * params.objective_weight if on_obj else 0.0)

    return total


def effective_init(frame: FrameView, card: CardInfo, index: int = 0) -> int:
    """A card's initiative right now, including statuses and frame abilities."""
    printed = card.initiative[min(index, len(card.initiative) - 1)]
    value = printed
    if frame.statuses.get("stimmed", 0) > 0:
        value += 2
    if frame.statuses.get("stunned", 0) > 0:
        value -= 2
    if frame.last_hit.get("High"):
        value -= 1
    if frame.name == "Adam" and "pierce" in {
        card.dtypes.get(z) for z in card.attack_zones
    }:
        value += 2
    return value


def can_use(frame: FrameView, card: CardInfo) -> bool:
    """Fenrir cannot use ranged weapons at all."""
    return not (card.is_ranged and frame.name in NO_RANGED_FRAMES)


def range_bonus(frame: FrameView, card: CardInfo) -> int:
    return RANGE_BONUS_FRAMES.get(frame.name, 0) if card.is_ranged else 0


# --------------------------------------------------------------------------
# Attack geometry (mirrors engine/combat.py, over view data)
# --------------------------------------------------------------------------


def zones_in_range(card: CardInfo, distance: int, bonus: int = 0) -> dict[str, int]:
    """Zone -> damage for the zones that reach a target at this distance."""
    out: dict[str, int] = {}
    for zone in ZONES:
        damage = card.attacks.get(zone, 0)
        if damage <= 0:
            continue
        printed = card.ranges.get(zone, 0)
        if printed <= 0:
            if distance == 1:
                out[zone] = damage
        elif 1 < distance <= printed + bonus:
            out[zone] = damage
    return out


def elevation_shift(zones: Mapping[str, int], delta: int) -> dict[str, int]:
    """Melee only: shift toward High when higher, toward Low when lower."""
    if delta == 0:
        return dict(zones)
    shifted: dict[str, int] = {}
    for zone, damage in zones.items():
        index = ZONES.index(zone) - delta
        if 0 <= index < len(ZONES):
            shifted[ZONES[index]] = shifted.get(ZONES[index], 0) + damage
    return shifted


def landing_zones(
    snap: Snapshot,
    attacker: FrameView,
    card: CardInfo,
    from_pos: Pos,
    target: FrameView,
) -> dict[str, int]:
    """The zones and damage this card lands on `target` from `from_pos`."""
    if target.pos is None:
        return {}
    distance = snap.distance(from_pos, target.pos)
    zones = zones_in_range(card, distance, range_bonus(attacker, card))
    if not zones:
        return {}
    if not card.is_ranged:
        delta = snap.elevation(from_pos) - snap.elevation(target.pos)
        zones = elevation_shift(zones, delta)
    return {z: d for z, d in zones.items() if d > 0}


def can_reach_target(
    snap: Snapshot,
    attacker: FrameView,
    card: CardInfo,
    from_pos: Pos,
    target: FrameView,
    los_cache: Optional[dict] = None,
) -> bool:
    """Adjacency for melee; range, non-adjacency and LoS for ranged."""
    if target.pos is None or snap.board is None:
        return False
    distance = snap.distance(from_pos, target.pos)
    if card.is_ranged:
        if not can_use(attacker, card):
            return False
        if distance <= 1:
            return False
        return has_los(snap, from_pos, target, attacker, los_cache)
    return distance == 1


def has_los(
    snap: Snapshot,
    from_pos: Pos,
    target: FrameView,
    attacker: Optional[FrameView] = None,
    cache: Optional[dict] = None,
) -> bool:
    """Line of sight from a tile to a frame, using the engine's own predicate."""
    if snap.board is None or target.pos is None:
        return False
    key = (from_pos, target.pos, target.id)
    if cache is not None and key in cache:
        return cache[key]
    occupied = set(snap.occupied())
    occupied.discard(from_pos)
    occupied.discard(target.pos)
    try:
        result = snap.board.has_line_of_sight(
            from_pos,
            target.pos,
            occupied=frozenset(occupied),
            flying_attacker=bool(attacker and attacker.flying),
            flying_target=target.flying,
        )
    except (IndexError, TypeError):
        result = True
    if cache is not None:
        cache[key] = result
    return result


# --------------------------------------------------------------------------
# What an attack is worth
# --------------------------------------------------------------------------


def inferred_tactical_expectations(
    actor: Optional[FrameView],
    target: Optional[FrameView],
    cur_dist: Optional[int] = None,
    delta_elev: int = 0,
) -> tuple[dict[str, float], dict[str, float]]:
    """Inferred opponent block and attack expectations based on tactical state.

    Ported from `simulation/zone_tactics_sim.py` and `simulation/zone_information.py`:
      1. Ranged Mid-Block Lock: If opponent cannot melee, they must use ranged;
         ranged cards block Mid (96.4%). Attacks targeting High/Low bypass blocks.
      2. Heavy Melee Low-Block: In melee (distance 1), heavy melee attacks (3+ dmg)
         block Low (93.9%, 0% High), and attack High/Mid.
      3. Elevation Shift: If defender is higher, incoming melee cannot hit High (shifts to Mid/Low).
         If defender is lower, incoming melee cannot hit Low (shifts to High/Mid).
      4. Stripped Armour: Attack opponent's stripped zones (lethal!); defend own stripped zones (survival!).
         If self has a stripped zone, opponent seeks a lethal finish with heavy melee (blocks Low).
         If opponent's Low is stripped, opponent holds Low block (heavy melee attack High/Mid).
    """
    if target is None:
        return {z: 0.33 for z in ZONES}, {z: 0.33 for z in ZONES}

    if cur_dist is None:
        if actor is not None and actor.pos is not None and target.pos is not None:
            cur_dist = max(abs(actor.pos.x - target.pos.x), abs(actor.pos.y - target.pos.y))
        else:
            cur_dist = 1

    if delta_elev is None:
        if actor is not None and actor.pos is not None and target.pos is not None:
            delta_elev = actor.elev - target.elev
        else:
            delta_elev = 0

    opp_max_melee_reach = target.movement + 1
    opp_can_melee = (cur_dist - 1) <= opp_max_melee_reach

    opp_stripped = {z: target.is_stripped(z) for z in ZONES}
    self_stripped = {z: actor.is_stripped(z) for z in ZONES} if actor is not None else {z: False for z in ZONES}

    if not opp_can_melee:
        # Opponent cannot melee -> MUST use ranged -> RANGED BLOCKS MID (96.4%)!
        opp_expected_block = {"High": 0.02, "Mid": 0.95, "Low": 0.03}
        opp_expected_atk = {"High": 0.35, "Mid": 0.45, "Low": 0.20}
    else:
        # In melee:
        # Heavy melee attacks deal 3-4 dmg and BLOCK LOW (60% Low, 25% Mid, 15% High)!
        if cur_dist == 1:
            opp_expected_block = {"High": 0.15, "Mid": 0.25, "Low": 0.60}
            opp_expected_atk = {"High": 0.45, "Mid": 0.40, "Low": 0.15}
        elif cur_dist <= 2:
            opp_expected_block = {"High": 0.20, "Mid": 0.35, "Low": 0.45}
            opp_expected_atk = {"High": 0.40, "Mid": 0.40, "Low": 0.20}
        else:
            opp_expected_block = {"High": 0.15, "Mid": 0.60, "Low": 0.25}
            opp_expected_atk = {"High": 0.30, "Mid": 0.50, "Low": 0.20}

        # Apply Elevation Shift on top of melee expectations:
        if delta_elev > 0:
            # We are higher! Opponent melee shifts down (High -> Mid, Mid -> Low, Low whiffs)
            opp_expected_atk = {"High": 0.05, "Mid": 0.55, "Low": 0.40}
        elif delta_elev < 0:
            # We are lower! Opponent melee shifts up (Low -> Mid, Mid -> High, High whiffs)
            opp_expected_atk = {"High": 0.55, "Mid": 0.40, "Low": 0.05}

    # Stripped Armour coupling:
    # If self has ANY stripped zone, opponent seeks a lethal finish with heavy melee (blocks Low).
    if any(self_stripped.values()) and opp_can_melee:
        opp_expected_block["Low"] = max(opp_expected_block["Low"], 0.65)
        opp_expected_block["High"] = min(opp_expected_block["High"], 0.15)
        for z in ZONES:
            if self_stripped[z]:
                opp_expected_atk[z] = 0.65

    # If opponent's Low zone is stripped, they MUST hold a Low block to survive (heavy melee attacks High/Mid).
    if opp_stripped.get("Low") and opp_can_melee:
        opp_expected_atk["High"] = max(opp_expected_atk["High"], 0.50)
        opp_expected_atk["Mid"] = max(opp_expected_atk["Mid"], 0.40)
        opp_expected_atk["Low"] = 0.10

    return opp_expected_block, opp_expected_atk


def block_probability(
    target: FrameView,
    zones: Iterable[str],
    card: CardInfo,
    prof: Profile,
    *,
    expected_block: Optional[Mapping[str, float]] = None,
    actor: Optional[FrameView] = None,
) -> float:
    """Chance the defender stops the zones in `zones`.

    Two sources, and the known one dominates: a card already face up in front
    of the target (resolved, or revealed while resolving) is a *fact*, and it
    blocks whatever it prints. Anything still face down is modelled from the
    tactical context (expected block) and opponent profile.

    For the hidden cards this asks "does *any* of them cover this", which is
    `1 - (1 - coverage) ** hidden`, not `coverage * hidden`. The linear form
    over-counted badly once a frame had two or three cards out -- two cards at
    a 0.4 block rate came out as 0.8 rather than the correct 0.64.

    Call it with every attacked zone for an ordinary attack, where one
    matching zone stops the whole thing. Call it one zone at a time for Guard
    Break, where each zone is stopped or not on its own.
    """
    zones = list(zones)
    if not zones:
        return 0.0
    known = 0
    hidden = 0
    for ref in target.committed + target.on_field:
        if ref.key is None:
            hidden += 1
            continue
        if card.close_quarters and ref.resolved:
            continue                       # Close Quarters ignores spent cards
        known += 1 if _blocks_any(ref.key, zones) else 0
    if known:
        return MAX_BLOCK_PROB
    if hidden <= 0:
        return 0.0
    if expected_block is not None:
        coverage = min(1.0, max(expected_block.get(z, prof.block_freq.get(z, 0.0)) for z in zones))
    else:
        coverage = min(1.0, max(prof.block_freq.get(z, 0.0) for z in zones))
    return min(MAX_BLOCK_PROB, 1.0 - (1.0 - coverage) ** hidden)


#: key -> CardInfo, for the known-blocker test. Registered by every
#: `view.Catalogue` as it is built. The card list is static public data (the
#: same JSON the client fetches from `GET /api/cards`), identical for every
#: seat, so a shared registry carries no seat-specific information and cannot
#: leak anything between agents.
_CATALOGUE: dict[str, CardInfo] = {}


def set_catalogue(catalogue: Mapping[str, CardInfo]) -> None:
    """Merge a catalogue into the shared lookup."""
    _CATALOGUE.update(catalogue)


def _blocks_any(key: str, zones: Sequence[str]) -> bool:
    card = _CATALOGUE.get(key)
    if card is None:
        return False
    return any(card.blocks.get(z, 0) > 0 for z in zones)


def _known_blocker_cards(
    target: FrameView,
    card: CardInfo,
) -> tuple[list[tuple[CardRef, CardInfo]], int]:
    """Return `(face_up_blockers, hidden_count)` on `target` eligible against `card`."""
    known_cards: list[tuple[CardRef, CardInfo]] = []
    hidden = 0
    for ref in target.committed + target.on_field:
        if ref.key is None:
            hidden += 1
            continue
        if card.close_quarters and ref.resolved:
            continue                       # Close Quarters ignores spent cards
        bc = _CATALOGUE.get(ref.key)
        if bc is not None:
            known_cards.append((ref, bc))
    return known_cards, hidden


def _hidden_block_prob(
    hidden: int,
    zones: Sequence[str],
    prof: Profile,
    expected_block: Optional[Mapping[str, float]] = None,
) -> float:
    """Probability that at least one hidden face-down card covers any zone in `zones`."""
    if hidden <= 0 or not zones:
        return 0.0
    if expected_block is not None:
        coverage = min(
            1.0,
            max(expected_block.get(z, prof.block_freq.get(z, 0.0)) for z in zones),
        )
    else:
        coverage = min(1.0, max(prof.block_freq.get(z, 0.0) for z in zones))
    return min(MAX_BLOCK_PROB, 1.0 - (1.0 - coverage) ** hidden)


def _strip_card_value(ref: CardRef, bc: CardInfo, total_dmg: int) -> float:
    """Tempo worth of forcing `target` to discard known normal blocker `(ref, bc)`.

    Breaking a face-up super-block card by hitting its non-super zone (e.g.
    hitting Mid into Shield_Full Guard or Shield_Push on) removes a reusable
    wall; forcing an unresolved attack card cancels its action as well.
    """
    val = FORCE_WEIGHT * max(1.0, min(float(total_dmg), 2.5))
    if bc.super_block_zones:
        val += SUPER_BREAK_VALUE
    if not ref.resolved:
        val += UNRESOLVED_STRIP_BONUS + 0.30 * sum(bc.attacks.values())
    return val


def has_known_super_block(
    target: FrameView,
    zones: Iterable[str],
    card: CardInfo,
) -> bool:
    """True when `target` has a face-up card that super-blocks at least one zone in `zones`."""
    zlist = list(zones)
    if not zlist:
        return False
    known_cards, _ = _known_blocker_cards(target, card)
    return any(
        bc.blocks.get(z, 0) >= 2
        for _, bc in known_cards
        for z in zlist
    )


def attack_value(
    snap: Snapshot,
    attacker: FrameView,
    card: CardInfo,
    from_pos: Pos,
    target: FrameView,
    prof: Profile,
    params: AIParams,
    *,
    dud: bool = False,
) -> float:
    """Expected worth of pointing `card` at `target` from `from_pos`."""
    zones = landing_zones(snap, attacker, card, from_pos, target)
    distance = snap.distance(from_pos, target.pos) if target.pos else None
    delta_elev = (snap.elevation(from_pos) - snap.elevation(target.pos)) if target.pos else 0
    exp_blk, _ = inferred_tactical_expectations(attacker, target, cur_dist=distance, delta_elev=delta_elev)
    return zone_attack_value(
        card, zones, target, prof, params,
        dud=dud, expected_block=exp_blk, actor=attacker,
    )


def zone_attack_value(
    card: CardInfo,
    zones: Mapping[str, int],
    target: FrameView,
    prof: Profile,
    params: AIParams,
    *,
    dud: bool = False,
    expected_block: Optional[Mapping[str, float]] = None,
    actor: Optional[FrameView] = None,
) -> float:
    """Worth of an attack that lands `zones` on `target`.

    Split out from `attack_value` because at the `attack_target` decision the
    engine has already told us the exact post-range, post-elevation-shift
    zones, and its arithmetic is the one that counts.

    Models known face-up blockers accurately:
    - A face-up super block covering an attacked zone stops it for **free**
      (zero damage, zero cards discarded) so the AI pivots targets, changes
      elevation to shift zones, or uses Guard Break on other zones.
    - Attacking a super-block card *only* in its non-super zone(s) discards
      that wall (`SUPER_BREAK_VALUE`), rewarding deliberate zone targeting.
    - Known normal blockers stop 100% of damage on their zones (never leaking
      phantom kill value through `1 - MAX_BLOCK_PROB`) while still crediting
      the tempo of discarding the blocker.
    """
    if not zones:
        return 0.0
    total = sum(zones.values())
    if dud or total <= 0:
        return 0.0

    known_cards, hidden = _known_blocker_cards(target, card)
    hector_discount = 0.55 if target.name == "Hector MkI" else 1.0

    if card.feint:
        # A feint deals nothing but still forces a block -- pure tempo.
        # Against a known super block it is kept for free (0 value).
        # Against a known normal block (especially a super-block card hit in
        # its non-super zone!) it discards that card.
        if any(
            bc.blocks.get(z, 0) >= 2
            for _, bc in known_cards
            for z in zones
        ):
            return 0.0
        normal_hit = [
            (ref, bc) for ref, bc in known_cards
            if any(bc.blocks.get(z, 0) > 0 for z in zones)
        ]
        if normal_hit:
            return hector_discount * min(
                _strip_card_value(ref, bc, total) for ref, bc in normal_hit
            )
        blocked = _hidden_block_prob(hidden, list(zones.keys()), prof, expected_block)
        return FORCE_WEIGHT * total * blocked

    land_prob: dict[str, float] = {}
    landed = 0.0
    forced = 0.0

    if card.guard_break:
        # Guard Break is resolved zone by zone, but a single blocking card
        # covers *every* attacked zone it blocks, and is kept if ANY matched
        # zone is a super block (`blocks >= 2`).
        super_blocked: set[str] = set()
        for _, bc in known_cards:
            if any(bc.blocks.get(z, 0) >= 2 for z in zones):
                for z in zones:
                    if bc.blocks.get(z, 0) > 0:
                        super_blocked.add(z)
        for z in super_blocked:
            land_prob[z] = 0.0

        open_zones = [z for z in zones if z not in super_blocked]
        # Known normal blockers (including super-block cards whose super zone
        # was NOT attacked -- discarding them!). Defender picks cheapest/widest.
        used_uids: set[str] = set()
        while open_zones:
            candidates = [
                (ref, bc, [z for z in open_zones if bc.blocks.get(z, 0) > 0])
                for ref, bc in known_cards
                if ref.uid not in used_uids
                and not any(bc.blocks.get(z, 0) >= 2 for z in zones)
            ]
            candidates = [c for c in candidates if c[2]]
            if not candidates:
                break
            # Defender prefers covering the most open zones with the cheapest card.
            ref, bc, cov = min(
                candidates,
                key=lambda item: (
                    0 if item[0].resolved else 1,
                    -len(item[2]),
                    sum(item[1].attacks.values()),
                ),
            )
            used_uids.add(ref.uid)
            cov_dmg = sum(zones[z] for z in cov)
            forced += hector_discount * _strip_card_value(ref, bc, cov_dmg)
            for z in cov:
                land_prob[z] = 0.0
            open_zones = [z for z in open_zones if z not in cov]

        for z in open_zones:
            b_z = _hidden_block_prob(hidden, [z], prof, expected_block)
            p_land = 1.0 - b_z
            land_prob[z] = p_land
            landed += zones[z] * p_land
            forced += FORCE_WEIGHT * zones[z] * b_z
    else:
        # Non-Guard-Break: one matching zone stops the entire attack.
        if any(
            bc.blocks.get(z, 0) >= 2
            for _, bc in known_cards
            for z in zones
        ):
            # Stopped for free by a known face-up super block: 0 damage, 0 strip.
            return 0.0
        normal_hit = [
            (ref, bc) for ref, bc in known_cards
            if any(bc.blocks.get(z, 0) > 0 for z in zones)
        ]
        if normal_hit:
            # Stopped 100% by a known normal blocker (0% landed), but forces
            # the defender to discard their cheapest matching blocker.
            return hector_discount * min(
                _strip_card_value(ref, bc, total) for ref, bc in normal_hit
            )
        blocked = _hidden_block_prob(hidden, list(zones.keys()), prof, expected_block)
        p_land = 1.0 - blocked
        for z in zones:
            land_prob[z] = p_land
        landed = total * p_land
        forced = FORCE_WEIGHT * total * blocked

    value = params.aggression * landed + forced

    # Per-zone wear-down, last hits, and killing blows.
    # Under the destruction rule:
    # - If a zone is already stripped of all armour, any hit is a Killing Blow.
    # - If a zone still has armour, taking all remaining armour puts it at Last Hit.
    # - Armour is tracked per zone, so concentrating hits onto an already-damaged
    #   or thinner zone (e.g. via melee elevation shift) converts into kills far
    #   faster than spreading damage across all three zones.
    for zone, damage in zones.items():
        if damage <= 0:
            continue
        p_land = land_prob.get(zone, 0.0)
        if p_land <= 0.0:
            continue
        remaining = target.remaining(zone)
        max_arm = max(1, int(target.armour.get(zone, 0) or remaining or 1))
        if target.last_hit.get(zone) or remaining <= 0:
            value += KILL_VALUE * params.aggression * p_land
            if params.lethality > 0:
                value += params.aggression * params.lethality * damage * 2.0 * p_land
        else:
            if damage >= remaining:
                value += LAST_HIT_VALUE * p_land
            elif damage >= remaining - 1:
                value += (LAST_HIT_VALUE * 0.5) * p_land
            already_damaged = max(0, max_arm - remaining)
            wear_frac = already_damaged / float(max_arm)
            progress_frac = min(1.0, damage / float(remaining))
            value += params.aggression * (
                ZONE_WEAR_WEIGHT * damage * wear_frac
                + 0.25 * damage * progress_frac
            ) * p_land
            if params.lethality > 0:
                value += (
                    params.aggression * params.lethality
                    * damage * progress_frac * p_land
                )

    # Focus fire: finish what is already hurt.
    hurt = 1.0 - (target.total_remaining / max(1, sum(target.armour.values())))
    value *= 1.0 + params.focus_fire * hurt
    return value


#: Killing a drone is worth roughly this much per turn it would otherwise get
#: to attack for. It is not an objective, so nothing else prices it at all.
DRONE_KILL_VALUE = 1.1

#: Stripping one of a frame's Ephemeral Images. Worth more when it is the last
#: fake, because that leaves the frame standing in the open.
IMAGE_STRIP_VALUE = 0.8


def image_value(
    snap: Snapshot,
    attacker: FrameView,
    card: CardInfo,
    token,
    prof: Profile,
    params: AIParams,
) -> float:
    """Worth of shooting one of a frame's Ephemeral Images.

    Deliberately simple: one image in however many is the real frame, so the
    attack is worth that fraction of hitting it, plus what narrowing the guess
    is worth on its own. There is no attempt to track which image moved how --
    that is a memory the card is designed to defeat.
    """
    if token.pos is None or not token.alive or attacker.pos is None:
        return 0.0
    target = snap.frames.get(str(token.frame)) if token.frame else None
    if target is None:
        return 0.0
    live = [
        t for t in snap.tokens
        if t.alive and t.kind == "image" and t.frame == token.frame
    ]
    count = max(1, len(live))
    zones = zones_in_range(
        card, snap.distance(attacker.pos, token.pos), range_bonus(attacker, card)
    )
    if not zones:
        return 0.0
    hit = zone_attack_value(card, zones, target, prof, params)
    # Removing the second-to-last fake is what actually finds the frame.
    strip = IMAGE_STRIP_VALUE * (2.0 if count <= 2 else 1.0) * params.aggression
    return hit / count + strip * (count - 1) / count


#: Objectives that need several tokens gone before anything is scored, so one
#: kill is worth a fraction of the stake rather than all of it.
_TOKEN_SET_SCALE = {"Power Reactors": 0.45, "Riverside": 0.4, "Car Park": 0.4}


def token_value(
    snap: Snapshot,
    attacker: FrameView,
    card: CardInfo,
    from_pos: Pos,
    token,
    params: AIParams,
) -> float:
    """Worth of shooting an objective token (reactors, the Tower)."""
    if card.feint:
        # Feint deals zero damage, so attacking a destroyable token does nothing.
        # (Ephemeral Images are scored by `image_value`, not `token_value`.)
        return 0.0
    if token.pos is None or not token.alive or token.max_hp <= 0:
        return 0.0
    distance = snap.distance(from_pos, token.pos)
    zones = zones_in_range(card, distance, range_bonus(attacker, card))
    red = int(getattr(token, "damage_reduction", 0) or 0)
    damage = sum(max(0, d - red) for d in zones.values())
    if damage <= 0:
        return 0.0
    if token.kind == "drone":
        # A drone attacks again every turn it survives, and nothing else in
        # this function would price it -- it belongs to no objective.
        #
        # `token_greed` is the correction a real game asked for: at turn 2 this
        # came out at 2.2, as much as landing a 2-damage hit on a frame, and a
        # frame walked the length of the board to swat a one-hit-point drone,
        # arrived alone in front of three enemies and was killed. The value is
        # real; what is missing is that a token cannot be *finished off* the
        # way a frame can, so chasing one buys no victory points.
        turns_left = max(1, TURNS_PER_GAME - snap.turn + 1)
        progress = min(1.0, damage / max(1, token.hp))
        return (
            params.aggression * params.token_greed
            * DRONE_KILL_VALUE * progress * turns_left * 0.5
        )
    obj = snap.objective_for_token(token)
    if obj is None or obj.settled:
        return 0.0
    stake = obj.value_for(snap.seat)
    # Never shoot your own -- and "your own" is the side that *created* the
    # token, not the side that brought the card. Riverside's gangs belong to
    # the attacker and it is the card's own owner who has to clear them out.
    if token.owner is not None and token.owner == snap.seat:
        return 0.0
    if token.owner is None and obj.owner == snap.seat:
        return 0.0
    progress = min(1.0, damage / max(1, token.hp))
    # Some objectives need most of a set destroyed before they score at all.
    scale = _TOKEN_SET_SCALE.get(obj.name, 1.0)
    return params.objective_weight * stake * progress * scale * 2.0


# --------------------------------------------------------------------------
# Threat and survival (ported from simulate.py, per zone)
# --------------------------------------------------------------------------


def one_shot_risk(
    prof: Profile,
    health: Mapping[str, int],
    hand_len: int,
    *,
    last_hit: Optional[Mapping[str, bool]] = None,
) -> dict[str, float]:
    """Chance at least one card they play this turn strips all armour or destroys that zone outright.

    Read off the profile as a rate rather than a threshold: what share of the
    cards they could be holding would take a zone from `health` to depleted/dead in one
    hit, compounded over the number of cards they are about to play. The
    binomial form matters for the same reason it does in `block_probability` --
    two cards at a 10% rate is 19%, not 20%, and over a whole game the linear
    form drifts badly.
    """
    out: dict[str, float] = {}
    total = max(1, prof.n)
    for zone in ZONES:
        is_stripped = bool((last_hit and last_hit.get(zone)) or health.get(zone, 1) <= 0)
        need = 1 if is_stripped else max(1, health.get(zone, 99))
        values = prof.atk_vals[zone]
        lethal = len(values) - bisect_left(values, need)
        rate = min(1.0, lethal / total)
        out[zone] = 1.0 - (1.0 - rate) ** max(1, hand_len)
    return out


def threat_profile(
    prof: Profile,
    health: Mapping[str, int],
    hand_len: int,
    *,
    caution: float = 0.0,
    last_hit: Optional[Mapping[str, bool]] = None,
) -> tuple[dict[str, bool], dict[str, bool], dict[str, int]]:
    """`(kill_risk, one_shot, need)` per zone for a defender with `health`.

    `caution` is how small a chance of being depleted or destroyed outright is still worth
    covering: a zone counts as one-shot-able when that chance reaches
    `1 - caution`. At 0 the only test is the old one -- the profile's damped
    peak hit -- which is what this shipped with.

    Under the destruction rule, a zone counts as `one_shot` if a single card can
    deplete all remaining armour (need = health[zone]) or, if already stripped,
    land the fatal blow (need = 1).
    """
    press = {z: prof.atk_weight[z] * hand_len for z in ZONES}
    stripped = {
        z: bool((last_hit and last_hit.get(z)) or health.get(z, 1) <= 0)
        for z in ZONES
    }
    need_dmg = {z: 1 if stripped[z] else max(1, health.get(z, 99)) for z in ZONES}
    one_shot = {z: prof.peak_atk[z] >= need_dmg[z] for z in ZONES}
    if caution > 0.0:
        floor = CAUTION_SPAN * (1.0 - min(1.0, caution))
        risk = one_shot_risk(prof, health, hand_len, last_hit=last_hit)
        for zone in ZONES:
            one_shot[zone] = one_shot[zone] or (
                risk[zone] > 0.0 and risk[zone] >= floor
            )
    kill_risk = {
        z: one_shot[z] or (press[z] > 0 and press[z] * 2 >= need_dmg[z])
        for z in ZONES
    }
    n_atk = {
        z: min(hand_len, max(0, round(prof.atk_freq[z] * hand_len))) for z in ZONES
    }
    n_one = {
        z: (
            len(prof.atk_vals[z])
            - bisect_left(prof.atk_vals[z], need_dmg[z])
            if one_shot[z]
            else 0
        )
        for z in ZONES
    }
    need = {
        z: min(hand_len, max(n_atk[z] if kill_risk[z] else 0, min(n_one[z], hand_len)))
        for z in ZONES
    }
    return kill_risk, one_shot, need


def survival_deficit(
    cards: Sequence[CardInfo],
    prof: Profile,
    health: Mapping[str, int],
    *,
    caution: float = 0.0,
    last_hit: Optional[Mapping[str, bool]] = None,
) -> float:
    """How badly this hand fails to cover the coverable lethal threats."""
    kill_risk, one_shot, need = threat_profile(
        prof, health, len(cards), caution=caution, last_hit=last_hit
    )
    if not any(kill_risk.values()):
        return 0.0
    has_super = {z: False for z in ZONES}
    count = {z: 0 for z in ZONES}
    for card in cards:
        for zone in card.block_zones:
            if card.blocks[zone] >= 2:
                has_super[zone] = True
            else:
                count[zone] += 1
    deficit = 0.0
    for zone in ZONES:
        if not kill_risk[zone]:
            continue
        held = need[zone] if has_super[zone] else count[zone]
        deficit += (1.0 if one_shot[zone] else 0.5) * max(0, need[zone] - held)
    return deficit


# --------------------------------------------------------------------------
# Scoring a pair of committed actions
# --------------------------------------------------------------------------


def score_hand(
    cards: Sequence[CardInfo],
    prof: Profile,
    params: AIParams,
    health: Mapping[str, int],
    *,
    last_hit: Optional[Mapping[str, bool]] = None,
    reloading: Iterable[str] = (),
    opportunity: Optional[Mapping[int, float]] = None,
    board_value: Optional[Mapping[int, float]] = None,
    utility_value: Optional[Mapping[int, float]] = None,
    pressure: float = 1.0,
    turn: int = 1,
    frame_movement: int = 4,
    expected_block: Optional[Mapping[str, float]] = None,
    expected_atk: Optional[Mapping[str, float]] = None,
    escape_conf: float = 0.0,
) -> float:
    """Rate a combination of cards as one turn's actions.

    `opportunity[i]` is how much of card *i*'s offence is actually available
    this turn (1.0 = it can reach a target under its own movement); the
    abstraction this is ported from had no such term and would happily commit
    a melee weapon with every enemy nine tiles away. `board_value[i]` is the
    positional worth of playing it (objectives, elevation, standoff).
    `pressure` in [0,1] is how much the enemy can actually hurt us this turn --
    it scales the defensive terms, so the AI does not sit behind a wall of
    blocks while nothing can reach it. `turn` is which turn it is, which only
    the tempo term needs: a card that pays next turn pays nothing on the last
    one. `expected_block` and `expected_atk` supply context-aware tactical
    expectations ported from `simulation/zone_tactics_sim.py`.
    """
    if not cards:
        return 0.0
    opportunity = opportunity or {}
    board_value = board_value or {}
    utility_value = utility_value or {}
    n = len(cards)

    # -- reload: which chosen attacks are spent reloading -------------------
    # A weapon with a reload marker out does not attack at all on its next
    # shot: no attack, no effect, no block consumed, no ability triggered
    # (rules.tex:963). The card is a burnt action -- it cannot even bait a
    # block out of the defender -- so it is worth strictly less than the old
    # "an attack that deals zero damage" model implied. Only an *attack* from
    # the group clears the marker, and a card spent this way does not re-arm.
    dud: set[int] = set()
    reload_state = set(reloading)
    if reload_state or any(c.reload for c in cards):
        order = sorted(
            (i for i, c in enumerate(cards) if c.is_attack),
            key=lambda i: -cards[i].init,
        )
        for i in order:
            group = cards[i].group
            if group in reload_state:
                dud.add(i)
                reload_state.discard(group)
            elif cards[i].reload:
                reload_state.add(group)

    kill_risk, one_shot, need_lethal = threat_profile(
        prof, health, n, caution=params.caution, last_hit=last_hit
    )
    under_alpha = any(kill_risk.values()) and pressure > 0.3

    hitters = {z: 0 for z in ZONES}
    block_avail = {z: [] for z in ZONES}
    has_super = {z: False for z in ZONES}
    attackers: list[tuple[int, CardInfo, float]] = []

    for i, card in enumerate(cards):
        t = rel_init(card, prof)
        if card.is_attack and i not in dud:
            attackers.append((i, card, t))
            if not card.feint:
                for zone in card.attack_zones:
                    hitters[zone] += 1
        # A card that is going to be spent reloading has no action left to
        # forfeit, so blocking with it is completely free.
        avail = 1.0 if (not card.is_attack or i in dud) else t
        if card.committed_kw and card.is_attack and i not in dud:
            avail *= 0.4
        for zone in card.block_zones:
            if card.blocks[zone] >= 2:
                has_super[zone] = True
            else:
                block_avail[zone].append(avail)

    # -- offence -----------------------------------------------------------
    offense = 0.0
    landing = {z: 0.0 for z in ZONES}
    budget = {
        z: (expected_block[z] if expected_block is not None else prof.block_freq[z]) * n
        for z in ZONES
    }
    forced = {z: 0 for z in ZONES}
    # Initiative order, because that is the order the engine resolves in and
    # blocking is compulsory: the attack that lands first is the one that eats
    # a blocker, and what is left of the defender's hand is what the next
    # attack faces. This used to draw the budget down in order of *decreasing
    # damage*, which is not a thing that happens -- it handed the block to the
    # biggest attack and let the small one through, the exact inverse of the
    # sequence a human wins with (a cheap fast hit to pull the guard, the
    # heavy slow one behind it). Getting the order right is what lets the
    # scorer see that pairing is worth anything at all.
    for i, card, t in sorted(attackers, key=lambda x: (-x[1].init, -x[2])):
        opp = opportunity.get(i, 1.0)
        surv = (0.35 + 0.65 * t) if under_alpha else 1.0
        cqm = 0.5 if card.close_quarters else 1.0
        zones = [(z, card.attacks[z]) for z in card.attack_zones]
        if card.feint:
            # Feint deals zero damage, but still forces a compulsory block at
            # its initiative -- stripping a blocker before slower follow-ups.
            # Without a slower non-feint follow-up in the same hand, stripping a
            # block is much less valuable (only helps allied follow-ups).
            has_followup = any(
                (not oc.feint) and oc.init <= card.init
                for oi, oc, _ in attackers
                if oi != i
            )
            feint_mult = 1.0 if has_followup else 0.35
            zb = max(zones, key=lambda za: budget[za[0]])[0]
            blocked = min(1.0, max(0.0, budget[zb] * cqm))
            if blocked > 0.0 and forced[zb] < 1:
                offense += (
                    FORCE_WEIGHT * feint_mult * sum(d for _, d in zones) * blocked * t * opp
                )
                forced[zb] += 1
            if opp > 0.0:
                budget[zb] = max(0.0, budget[zb] - opp)
        elif card.guard_break:
            # Each zone is answered on its own, so every zone is checked
            # against the budget -- but one blocking card covers every zone it
            # has a block in, so answering a Guard Break does *not* cost the
            # defender a card per zone. Drawing the budget down zone by zone
            # (as this did) left later zones looking undefended and made Guard
            # Break score far above what it can actually do against a
            # multi-zone blocker. Spend the budget once, like any other attack.
            spent = 0.0
            for zone, damage in sorted(zones, key=lambda za: -za[1]):
                blocked = min(1.0, max(0.0, budget[zone] * cqm))
                land = damage * (1.0 - blocked)
                offense += land * surv * opp
                landing[zone] += land * opp
                if blocked > 0.0 and forced[zone] < 1:
                    offense += FORCE_WEIGHT * damage * blocked * t * opp
                    forced[zone] += 1
                spent = max(spent, blocked)
            for zone, _damage in zones:
                budget[zone] = max(0.0, budget[zone] - spent)
        else:
            zb = max(zones, key=lambda za: budget[za[0]])[0]
            blocked = min(1.0, max(0.0, budget[zb] * cqm))
            for zone, damage in zones:
                land = damage * (1.0 - blocked)
                offense += land * surv * opp
                landing[zone] += land * opp
            if blocked > 0.0 and forced[zb] < 1:
                offense += (
                    FORCE_WEIGHT * sum(d for _, d in zones) * blocked * t * opp
                )
                forced[zb] += 1
            budget[zb] = max(0.0, budget[zb] - 1.0)
    offense *= params.aggression

    # -- defence -----------------------------------------------------------
    defense = 0.0
    for zone in ZONES:
        freq = expected_atk[zone] if expected_atk is not None else prof.atk_freq[zone]
        want = max(1, round(freq * n))
        if has_super[zone]:
            covered = float(want)
        else:
            covered = sum(sorted(block_avail[zone], reverse=True)[:want])
        weight = expected_atk[zone] if expected_atk is not None else prof.atk_weight[zone]
        defense += weight * covered
    defense *= params.defense * pressure

    # -- survival ----------------------------------------------------------
    survival = 0.0
    for zone in ZONES:
        if not kill_risk[zone]:
            continue
        held = need_lethal[zone] if has_super[zone] else len(block_avail[zone])
        weight = params.survival if one_shot[zone] else params.survival * 0.5
        is_zone_stripped = bool((last_hit and last_hit.get(zone)) or health.get(zone, 1) <= 0)
        block_cov = float(min(held, need_lethal[zone]))
        esc_cov = (
            escape_conf * need_lethal[zone]
            if (is_zone_stripped and escape_conf >= 0.60)
            else 0.0
        )
        survival += weight * pressure * max(block_cov, esc_cov)
        # SURVIVAL IMPERATIVE: If self has a stripped zone under pressure,
        # either block it OR escape cleanly out of threat at high initiative.
        if is_zone_stripped and pressure > 0.3:
            if held > 0:
                survival += 4.0 * weight * pressure
            elif escape_conf >= 0.60:
                # Verified high-init exit avoids the fatal blow when no block
                # for this zone is held (scaled by confidence).
                survival += (2.0 * escape_conf - 1.0) * 4.0 * weight * pressure
            else:
                survival -= 4.0 * weight * pressure

    # -- what the compulsory block is going to cost ------------------------
    # Blocking is not optional: if a card in front of the frame covers the
    # zone, one of them is spent, and if it had not resolved yet its own
    # attack never happens. So the *shape* of a hand decides how much a turn
    # of incoming attacks costs -- and the engine spends the cheapest legal
    # blocker, so what matters per zone is the cheapest card covering it, not
    # the average.
    #
    # This is the trade two real human wins turned on. Across those games the
    # AI spent 8 and 6 blocks to the human's 3, and in the 4-2 it gave up 18
    # damage of its own attacks to stop 9 -- blocking a 1-damage drone poke
    # with a 5-damage Cannon and a 0-damage utility card with a 3-damage one.
    # Cheap fast attacks bait out the blocks, the big slow weapon is eaten
    # before it swings, and the kill lands on a frame with nothing left. The
    # old scorer only ever *rewarded* covering a zone; nothing charged for
    # covering it with the wrong card.
    bait = 0.0
    if params.bait > 0 and pressure > 0.2:
        for zone in ZONES:
            freq = expected_atk[zone] if expected_atk is not None else prof.atk_freq[zone]
            incoming = freq * n * pressure
            if incoming <= 0:
                continue
            spends = []
            for i, card in enumerate(cards):
                if card.blocks.get(zone, 0) <= 0:
                    continue
                if card.blocks[zone] >= 2:
                    spends.append(0.0)     # a super block is never discarded
                    continue
                if not card.is_attack or i in dud:
                    spends.append(0.0)     # nothing to forfeit
                    continue
                # Only an attack that has not resolved yet loses anything, so
                # this is the chance it is still waiting when the block lands.
                spends.append(
                    sum(card.attacks.values()) * (1.0 - rel_init(card, prof))
                )
            if spends:
                bait += params.bait * min(1.0, incoming) * min(spends)

    # -- value that arrives on a later turn --------------------------------
    # Everything above prices what a card does *now*. Two real games say that
    # is most of what the AI is missing on offence, not defence: in the 8-0 the
    # human committed 7 cards whose worth is later -- two drones, an extra
    # action, a second hand, three persistent effects -- against the AI's 0,
    # and the chain is legible in the log. Parallel Action drew a fresh hand,
    # which found Chainsaw_Disembowel, which killed a frame outright the next
    # turn. In the 4-2, where the AI matched the human 5 economy cards to 5,
    # the game was close.
    #
    # The scorer rated that hand exactly backwards: `Attack Dog_Rex and Rover`
    # -- a permanent free attacker that went on to deal 4 damage and land a
    # kill -- came out at 0.15, the worst card on the board, because a summon
    # was invisible and all it could see was a one-damage poke.
    tempo = 0.0
    if params.tempo > 0:
        turns_left = max(0, TURNS_PER_GAME - turn)
        for i, card in enumerate(cards):
            if card.summons:
                # A summoned attacker costs no action on any turn after this
                # one, which is the whole of its value: this turn it does what
                # any other card would. Account for multi-drone summons (e.g.
                # Attack Dog summons two dogs).
                count = summon_count_from_text(card)
                per_turn = (sum(card.attacks.values()) or 1) * count
                tempo += (
                    params.tempo * SUMMON_CONFIDENCE * per_turn * turns_left
                )
            boost_turns = boosted_turns_from_text(card)
            if boost_turns > 0 and turns_left > 0:
                # Self-Boosted (+2 movement for N turns): pays off on every
                # future action, and matters proportionally more for slower
                # frames (e.g. Mov 3 -> Mov 5 is a +67% speed jump).
                eff_turns = min(boost_turns, turns_left)
                slow_scale = 4.5 / max(2.0, float(frame_movement))
                tempo += params.tempo * 0.85 * eff_turns * slow_scale
            bought = ACTION_ECONOMY.get(card.key, 0.0)
            if bought:
                # An action next turn is worth nothing on the last turn.
                horizon = 1.0 if turns_left > 0 or card.key.endswith(
                    "Relentless Assault") else 0.0
                tempo += params.tempo * ACTION_VALUE * bought * horizon

    concentration = params.concentration * sum(
        landing[z] for z in ZONES if hitters[z] >= 2
    )
    positional = sum(board_value.get(i, 0.0) for i in range(n))
    utility = sum(utility_value.get(i, 0.0) for i in range(n))

    # A slot spent on a shot that will be swallowed by a reload is a slot that
    # did nothing at all. Charge for it explicitly, in proportion to the attack
    # that was thrown away, so the AI clears its reload with the cheapest card
    # in the group rather than its best one -- and does not stack two shots
    # from a reloading weapon into the same turn.
    waste = 0.0
    for i in dud:
        card = cards[i]
        waste += RELOAD_WASTE * params.aggression * (
            1.0 + sum(card.attacks.values())
        ) * opportunity.get(i, 1.0)

    return (
        offense + defense + concentration + survival + positional + tempo + utility
        - waste - bait
    )


def softmax_pick(scores: Sequence[float], temperature: float, rng: random.Random) -> int:
    """Index sampled ~ softmax(score/temperature); <=0 is argmax."""
    if not scores:
        raise ValueError("nothing to pick from")
    if temperature <= 0 or len(scores) == 1:
        return max(range(len(scores)), key=lambda i: (scores[i], rng.random()))
    hi = max(scores)
    weights = [math.exp(max(-60.0, (s - hi) / temperature)) for s in scores]
    total = sum(weights)
    if total <= 0:
        return rng.randrange(len(scores))
    roll = rng.random() * total
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if roll <= acc:
            return i
    return len(scores) - 1


# --------------------------------------------------------------------------
# Positional evaluation
# --------------------------------------------------------------------------

#: Objectives scored by standing somewhere at the end of the game, and how far
#: from the objective tiles still counts.
_STAND_ON = {"Triangle", "Holo Spires", "The Egg"}
_WITHIN_TWO = {"Church"}
#: Scored by clearing a set of tokens off the board. Which side does the
#: clearing is read off the tokens, not the card: Riverside's gangs belong to
#: the attacker and it is the defender who has to kill them.
_TOKEN_HUNT = {"Power Reactors", "The Tower", "Riverside", "Car Park"}


#: How much of an objective's value a frame still sees when the objective is
#: somebody else's job, or nobody's. Not zero: plans are made on partial
#: information and a frame that happens to walk past an objective should still
#: take it. But low enough that three frames stop converging on one tile.
OFF_PLAN = 0.2

#: What one turn of walking costs an objective's worth, when deciding whether
#: it is worth walking to at all. An objective four turns away in a five-turn
#: game is not a plan, it is a wish.
PLAN_TRAVEL_DECAY = 0.55


@dataclass
class ObjectivePlan:
    """Which objectives the squad is going for, and who is going.

    The scorer's objective term is a smooth gradient: every frame is pulled
    toward every unsettled objective, in proportion to its stake and how near
    it is. That reads well and plays badly, and two things it cannot express
    are what a real game turns on.

    **It cannot say no.** An objective the squad cannot reach in the turns
    that are left, or one an enemy is already standing on that we have no way
    to shift, still pulls -- so frames drift toward ground they will never
    hold, and the pull only gets stronger as `objective_weight` goes up. That
    is why the best weight swings by about half a victory point a game between
    the `control` and `siege` battlefields: on one it is buying ground, on the
    other it is buying a walk.

    **It cannot divide the work.** Three frames see the same best objective
    and all three walk at it, which scores it once and leaves the rest of the
    board to the other side.

    So this is an assignment, formed once a turn like `TeamPlan` and shared by
    every frame: at most one objective per frame, best first, and objectives
    nobody can get to are dropped rather than chased. It is deliberately a
    preference and not a rule -- `OFF_PLAN` leaves a frame enough of a pull to
    pick up an objective it happens to walk past.
    """

    turn: int
    #: What the board looked like when this was formed -- see
    #: `plan_signature`. A plan is only worth sharing while it is still about
    #: the game being played.
    signature: tuple = ()
    #: frame id -> index into `snap.objectives`.
    assigned: dict[str, int] = field(default_factory=dict)
    #: index -> what it is worth pursuing at all, 0..1.
    reachable: dict[int, float] = field(default_factory=dict)
    #: How far to believe the plan, from `AIParams.planning`. At 0 every
    #: objective is worth its full stake to every frame, which is the smooth
    #: gradient this replaced -- so the two can be measured against each other.
    strength: float = 1.0
    #: Team-level role preference per (frame_id, obj_index) when `role_synergy`
    #: is active. Modulates objective pull by archetype fit (e.g. Objective
    #: Holders -> ground sites, Snipers/Assassins -> token hunts).
    role_weights: dict[tuple[str, int], float] = field(default_factory=dict)
    #: Soft best-fit assignment (frame_id -> obj_index) computed even when
    #: `planning == 0`, so deployment and TeamPlan know who anchors what.
    preferred: dict[str, int] = field(default_factory=dict)

    def weight_for(self, frame_id: str, index: int) -> float:
        """How much of objective `index` this frame should be looking at."""
        if self.assigned.get(frame_id) == index:
            planned = 1.0
        elif index in self.assigned.values():
            planned = OFF_PLAN         # somebody else's job
        else:
            planned = OFF_PLAN + (1.0 - OFF_PLAN) * 0.5 * self.reachable.get(index, 0.0)
        base = 1.0 - self.strength * (1.0 - planned)
        return base * self.role_weights.get((frame_id, index), 1.0)


def frailty(frame: FrameView) -> float:
    """How close this frame is to being destroyed, 0 (untouched) to 1."""
    armour = sum(frame.armour.values())
    if armour <= 0:
        return 0.0
    return max(0.0, min(1.0, 1.0 - frame.total_remaining / armour))


def plan_signature(snap: Snapshot) -> tuple:
    """What a plan depends on, so it can be thrown away when that changes.

    Caching the plan for a whole turn was wrong in a way a real game shows:
    frames die, take damage and move *inside* a turn, and an assignment made
    before any of that is an assignment about a board that no longer exists.
    A frame that has just been hurt should be free to stop trading and go
    stand on something; a frame whose objective has just been settled by
    somebody else should stop walking at it.

    Cheap on purpose -- this is compared on every decision.
    """
    return (
        snap.turn,
        tuple(sorted(
            (f.id, f.alive, f.total_remaining, f.pos)
            for f in snap.mine(alive_only=False)
        )),
        tuple(o.settled for o in snap.objectives),
    )


def objective_goals(snap: Snapshot, obj: ObjectiveView) -> list[Pos]:
    """The tiles a frame has to get to for this objective to pay.

    Not always the objective's own tiles: a token hunt is wherever the tokens
    are standing, and a carried token is wherever it (or whoever is holding
    it) has got to.
    """
    if obj.name in _TOKEN_HUNT:
        return [
            t.pos for t in snap.tokens_for(obj)
            if t.alive and t.pos is not None and t.owner != snap.seat
        ]
    if obj.name == "Shiny Thing":
        return [t.pos for t in snap.tokens if t.kind == "shiny" and t.alive and t.pos]
    if obj.name == "Fugitive":
        spots = [t.pos for t in snap.tokens if t.kind == "fugitive" and t.alive and t.pos]
        return spots or list(obj.tiles)
    return list(obj.tiles)


def _objective_role_fit(
    frame: FrameView,
    obj: ObjectiveView,
    fp: ResolvedFramePolicy,
    synergy: float,
) -> float:
    """How strongly the Team Policy wants `frame` to handle `obj` (around 1.0)."""
    if synergy <= 0.0:
        return 1.0
    if obj.name in _TOKEN_HUNT:
        fit = fp.hunt_affinity
    elif obj.name in ("Dome Campus", "Shiny Thing", "Fugitive"):
        fit = 0.5 * fp.objective_affinity + 0.5 * fp.carrier_affinity
    else:
        # Stand-on / hold ground: favour Objective Holders and durable frames.
        durability = (frame.total_remaining + 2.0 * frame.shields) / 10.0
        fit = fp.objective_affinity * (1.0 + 0.12 * max(-0.5, min(0.8, durability - 1.0)))
    # Blend smoothly toward 1.0 by synergy; clamp so no frame ignores free VP.
    blended = 1.0 + 0.55 * min(2.0, synergy) * (fit - 1.0)
    return max(0.5, min(1.6, blended))


def plan_objectives(
    snap: Snapshot,
    params: AIParams,
    *,
    frames: Optional[Sequence[FrameView]] = None,
    frame_policies: Optional[Mapping[str, ResolvedFramePolicy]] = None,
) -> ObjectivePlan:
    """Assign at most one objective to each frame, best first.

    `frames` overrides which of our frames are being planned for, which is
    what deployment needs: at setup nobody has a position yet, so the caller
    supplies the frames in the order they are being placed.

    `frame_policies` supplies each frame's resolved per-frame policy so the
    Team Policy can route Objective Holders to ground sites, Snipers/Assassins
    to token hunts, and respect each frame's own `objective_weight` and
    `retreat` weights.
    """
    plan = ObjectivePlan(
        turn=snap.turn,
        strength=max(0.0, min(1.0, params.planning)),
        signature=plan_signature(snap),
    )
    synergy = max(0.0, float(params.role_synergy))
    has_roles = bool(frame_policies) and synergy > 0.0
    if params.objective_weight <= 0 and not has_roles:
        return plan
    if plan.strength <= 0 and not has_roles:
        return plan
    mine = list(frames) if frames is not None else [
        f for f in snap.mine() if f.pos is not None
    ]
    turns_left = max(1, TURNS_PER_GAME - snap.turn + 1)

    # (value, objective index, frame id) for every pairing worth considering.
    offers: list[tuple[float, int, str]] = []
    for index, obj in enumerate(snap.objectives):
        if obj.settled:
            continue
        stake = obj.value_for(snap.seat)
        if stake <= 0:
            continue
        goals = objective_goals(snap, obj)
        if not goals:
            # No tiles to stand on and no tokens left to shoot: nothing a plan
            # can do with it. The Egg and the like still have their own tiles.
            continue
        blocked = _contested(snap, obj, goals)
        best_reach = 0.0
        for frame in mine:
            fp = frame_policies.get(frame.id) if frame_policies else None
            fparams = fp.params if fp is not None else params
            if frame.pos is None:
                # Deployment: nobody has walked anywhere yet, so distance is
                # not a fact about this frame. Judge the objective on its own.
                reach = 1.0
            else:
                # Two actions per turn: a Mov-3 frame traverses ~5 tiles/turn
                # even before Boosters, not 4.
                speed = max(2, frame.movement * 2 - 1)
                turns = min(snap.distance(frame.pos, g) for g in goals) / speed
                reach = PLAN_TRAVEL_DECAY ** max(0.0, turns - (turns_left - 1))
            reach *= blocked
            best_reach = max(best_reach, reach)
            # A hurt frame has first claim. It is the one that gains most by
            # standing on something instead of swinging at somebody: it is
            # worth a victory point to whoever finishes it, it will not win
            # the fight it is in, and ground it is standing on it is still
            # holding. `retreat` is how strongly that is believed.
            role_fit = (
                _objective_role_fit(frame, obj, fp, synergy)
                if (fp is not None and has_roles)
                else 1.0
            )
            if has_roles and fp is not None:
                plan.role_weights[(frame.id, index)] = role_fit
            obj_scale = (
                (fparams.objective_weight / max(0.1, params.objective_weight))
                if (fp is not None and params.objective_weight > 0)
                else 1.0
            )
            claim = (
                stake
                * reach
                * (1.0 + fparams.retreat * frailty(frame))
                * role_fit
                * max(0.25, min(2.0, obj_scale))
            )
            offers.append((claim, index, frame.id))
        plan.reachable[index] = best_reach

    taken_frames: set[str] = set()
    taken_objectives: set[int] = set()
    for _value, index, frame_id in sorted(offers, key=lambda o: -o[0]):
        if frame_id in taken_frames or index in taken_objectives:
            continue
        if plan.reachable.get(index, 0.0) < 0.25:
            continue                    # not worth sending anyone
        plan.preferred[frame_id] = index
        if plan.strength > 0:
            plan.assigned[frame_id] = index
        taken_frames.add(frame_id)
        taken_objectives.add(index)
    return plan


def _contested(snap: Snapshot, obj: ObjectiveView, goals: Sequence[Pos]) -> float:
    """How much of this objective is still available to us, 0..1.

    A frame cannot walk through another, so ground an enemy is already
    standing on is ground we do not get by walking at it. Only the tiles that
    are actually free count -- and for something scored by *destroying* tokens
    an enemy standing nearby is not in the way at all.
    """
    if obj.name in _TOKEN_HUNT:
        return 1.0
    held = {e.pos for e in snap.enemies() if e.pos is not None}
    free = [g for g in goals if g not in held]
    if not free:
        return 0.15                     # every tile of it is occupied
    return len(free) / len(goals)


def objective_value(
    snap: Snapshot,
    frame: FrameView,
    pos: Pos,
    params: AIParams,
    plan: Optional[ObjectivePlan] = None,
) -> float:
    """What standing on `pos` is worth in objective points.

    Objectives are roughly half the victory points on offer, so this is not a
    tiebreak. End-of-game objectives ramp up as the game runs out; latching
    ones (the Egg, the Fugitive) count at full weight from turn one.

    `plan` is the squad's assignment for the turn (`plan_objectives`). Without
    it every objective pulls every frame, which is how three frames come to
    walk at the same tile and how a frame comes to chase ground it cannot
    reach. With it, a frame sees its own objective at full weight and the rest
    at `OFF_PLAN`.
    """
    if params.objective_weight <= 0:
        return 0.0
    total = 0.0
    # A frame that is nearly dead is worth more to its side standing on ground
    # than trading hits it is going to lose: the trade gives the other side a
    # victory point, and the ground is one it is still holding when the game
    # is counted.
    hurt = 1.0 + params.retreat * frailty(frame)
    late = min(1.0, 0.35 + 0.65 * (snap.turn / 5.0))
    if params.endgame != 1.0:
        # The end-of-game objectives are counted once, after turn 5, so what
        # standing on one is worth is really "will I still be standing here
        # then". The exponent is how hard the early turns are discounted for
        # that: >1 says grab them late, <1 says take the ground now and hold.
        late = late ** params.endgame
    for index, obj in enumerate(snap.objectives):
        if obj.settled:
            continue
        stake = obj.value_for(snap.seat)
        if stake <= 0:
            continue
        if plan is not None:
            stake *= plan.weight_for(frame.id, index)
            if stake <= 0:
                continue
        if obj.name == "Shiny Thing":
            # The only objective with no tiles of its own: it is wherever its
            # token is, so it must be handled before the tile lookup below.
            total += late * stake * _held_value(snap, frame, pos, "shiny")
            continue
        if obj.name in _TOKEN_HUNT:
            total += _hunt_value(snap, pos, obj, stake)
            continue
        if not obj.tiles:
            continue
        distance = min(snap.distance(pos, t) for t in obj.tiles)
        if obj.name == "The Egg":
            # Latches after two consecutive turns standing on it.
            enemy_on_egg = any(
                e.pos is not None and e.pos in obj.tiles for e in snap.enemies()
            )
            mate_on_egg = any(
                f.id != frame.id and f.pos is not None and f.pos in obj.tiles
                for f in snap.mine()
            )
            egg_mult = 1.0
            if enemy_on_egg:
                egg_mult = 1.6
            elif mate_on_egg:
                egg_mult = 0.35
            total += stake * egg_mult * (2.2 if distance == 0 else 0.55 * _falloff(distance, 6))
        elif obj.name in _STAND_ON:
            mate_on_obj = any(
                f.id != frame.id and f.pos is not None and f.pos in obj.tiles
                for f in snap.mine()
            )
            stand_mult = 0.15 if mate_on_obj else 1.0
            if obj.name == "Holo Spires" and obj.owner == snap.seat:
                # Defender scores by denying: standing there is still the way.
                total += late * stake * stand_mult * (1.0 if distance == 0 else 0.3 * _falloff(distance, 6))
            else:
                total += late * stake * stand_mult * (
                    1.4 if distance == 0 else 0.45 * _falloff(distance, 6)
                )
        elif obj.name in _WITHIN_TWO:
            near = 1.0 if distance <= 2 else 0.4 * _falloff(distance, 7)
            total += late * stake * near
        elif obj.name == "Fugitive":
            total += _fugitive_value(snap, frame, pos, obj, stake)
        elif obj.name == "Solar Farm":
            # A charge per frame per turn: most charge at game end scores.
            our_charge = obj.tally.get(snap.seat, 0)
            opp_charge = max((v for s, v in obj.tally.items() if s != snap.seat), default=0)
            margin = our_charge - opp_charge
            cleanups_left = max(0, TURNS_PER_GAME - snap.turn + 1)
            max_opp_possible = cleanups_left * max(1, len(snap.enemies()))
            if our_charge > opp_charge + max_opp_possible or (margin >= 2 and cleanups_left <= 2) or (margin >= 1 and cleanups_left <= 1):
                # Clinched or safe lead: mathematically impossible or highly unlikely to overtake, zero marginal VP.
                farm_mult = 0.0
            else:
                mates_on_farm = sum(
                    1 for f in snap.mine()
                    if f.id != frame.id and f.pos is not None and f.pos in obj.tiles
                )
                if mates_on_farm >= 2:
                    farm_mult = 0.0
                elif mates_on_farm >= 1:
                    if margin >= 1:
                        farm_mult = 0.0
                    elif margin == 0:
                        farm_mult = 0.2
                    else:
                        farm_mult = 0.5
                else:
                    other_mine = [
                        f for f in snap.mine()
                        if f.id != frame.id and f.pos is not None
                    ]
                    my_dist = min(snap.distance(frame.pos, t) for t in obj.tiles) if frame.pos else 99
                    best_other_dist = min(
                        (min(snap.distance(f.pos, t) for t in obj.tiles) for f in other_mine),
                        default=99,
                    )
                    if best_other_dist < my_dist:
                        farm_mult = 0.35
                    else:
                        farm_mult = 1.0
                    if snap.turn == 1:
                        farm_mult *= 0.6
            total += stake * farm_mult * (1.5 if distance == 0 else 0.5 * _falloff(distance, 7))
        elif obj.name == "Lake Crosses":
            total += _relic_value(snap, frame, pos, obj, stake, distance, late)
        elif obj.name == "Dome Campus":
            total += _bomb_value(snap, frame, pos, obj, stake, distance, late)
    return params.objective_weight * hurt * total


def _hunt_value(snap: Snapshot, pos: Pos, obj: ObjectiveView, stake: int) -> float:
    """Getting in reach of the tokens this objective wants destroyed."""
    marks = [
        t.pos for t in snap.tokens_for(obj)
        if t.alive and t.pos is not None and t.owner != snap.seat
    ]
    if not marks:
        return 0.0
    return 0.85 * stake * _falloff(min(snap.distance(pos, m) for m in marks), 8)


def _relic_value(
    snap: Snapshot, frame: FrameView, pos: Pos, obj: ObjectiveView,
    stake: int, distance: int, late: float,
) -> float:
    """Two platforms to stand on at once, then a relic to hold on to.

    Before the ritual this wants *both* platforms occupied, so it is worth
    standing on one only while the other is covered or coverable; after it,
    the relic is an ordinary carried token and reads like the Shiny Thing.
    """
    relic = next((t for t in snap.tokens_for(obj) if t.alive), None)
    if relic is not None and (relic.pos is not None or relic.carrier):
        return late * stake * _held_value(snap, frame, pos, relic.kind)
    if distance > 0:
        return late * stake * 0.4 * _falloff(distance, 7)
    # On a platform. Worth far more if a squadmate is on (or near) the other.
    others = [t for t in obj.tiles if t != pos]
    mates = [
        f for f in snap.mine()
        if f.id != frame.id and f.alive and f.pos is not None
    ]
    if not others or not mates:
        return late * stake * 0.5
    gap = min(snap.distance(f.pos, t) for f in mates for t in others)
    return late * stake * (1.6 if gap == 0 else 0.9 * _falloff(gap, 5))


def _bomb_value(
    snap: Snapshot, frame: FrameView, pos: Pos, obj: ObjectiveView,
    stake: int, distance: int, late: float,
) -> float:
    """Run the bomb in, or stand on the site so it cannot be run in."""
    if obj.carrier == frame.id:
        return stake * (2.0 if distance == 0 else 0.7 * _falloff(distance, 10))
    if obj.owner == snap.seat:
        # Defender: the site is one tile and a frame cannot walk through
        # another, so sitting on it is a real block.
        return late * stake * (0.9 if distance == 0 else 0.2 * _falloff(distance, 6))
    return 0.0


def _falloff(distance: int, span: int) -> float:
    return max(0.0, 1.0 - distance / float(span))


def _fugitive_value(
    snap: Snapshot, frame: FrameView, pos: Pos, obj: ObjectiveView, stake: int
) -> float:
    """Escorting the fugitive home (defender) or bodyblocking it (attacker)."""
    token = next((t for t in snap.tokens if t.kind == "fugitive" and t.alive), None)
    if token is None or token.pos is None:
        return 0.0
    if obj.owner == snap.seat:
        # Defender: stand next to it, and drag it toward the objective tile.
        goal = min(obj.tiles, key=lambda t: snap.distance(token.pos, t))
        touching = snap.distance(pos, token.pos) <= 1
        closing = _falloff(snap.distance(pos, goal), 12) if touching else 0.0
        return stake * (0.8 * (1.0 if touching else 0.35 * _falloff(
            snap.distance(pos, token.pos), 8)) + 1.2 * closing)
    # Attacker: sit on the road home.
    goal = min(obj.tiles, key=lambda t: snap.distance(token.pos, t))
    return 0.5 * stake * _falloff(snap.distance(pos, goal), 8)


def _held_value(snap: Snapshot, frame: FrameView, pos: Pos, kind: str) -> float:
    """Chasing, taking or keeping hold of a carried token.

    One shape for every carried token: hold it and stay alive, or walk onto
    the tile it is lying on, or run down whoever is carrying it.
    """
    token = next((t for t in snap.tokens if t.kind == kind and t.alive), None)
    if token is None:
        return 0.0
    if token.carrier == frame.id:
        return 1.2                      # already holding it: stay alive, stay put
    if token.carrier is not None:
        holder = snap.frames.get(token.carrier)
        if holder is not None and holder.seat == snap.seat:
            return 0.0
        return 0.5 * _falloff(snap.distance(pos, holder.pos), 8) if holder and holder.pos else 0.0
    if token.pos is None:
        return 0.0
    return 1.4 if pos == token.pos else 0.6 * _falloff(snap.distance(pos, token.pos), 8)


#: What a frame in contact with a pure gunline is still exposed to: the Basic
#: actions, which are melee and which every frame in the game carries.
MELEE_THREAT_FLOOR = 0.3

#: How hard a melee frame is pulled toward contact per tile of gap.
MELEE_CLOSE_PULL = 0.25

#: What arriving in contact with a shooter that has not fired yet is worth, on
#: top of whatever the frame does when it gets there. Deliberately a *contact*
#: bonus and not a longer pull: pulling harder from across the board just walks
#: frames off objectives (arena: 45.0% vs 51.7% over 60 games), while paying
#: for the last step in is the part that actually takes a turn off the enemy.
MELEE_PIN_VALUE = 1.5


def exposure(
    snap: Snapshot,
    frame: FrameView,
    pos: Pos,
    prof: Profile,
    params: AIParams,
    los_cache: Optional[dict] = None,
    *,
    escaping: bool = False,
) -> float:
    """How dangerous standing on `pos` is, in expected incoming damage.

    Ranged threat needs line of sight, so breaking LoS with terrain or an
    elevation drop genuinely reduces this -- which is what makes the AI use
    cover instead of standing in the open.
    """
    if params.los_caution <= 0:
        return 0.0
    threat = 0.0
    incoming = sum(prof.atk_weight.values()) or 1.0
    # Only the enemy's *melee* cards can hurt something standing on top of
    # them: "ranged attacks may not target an adjacent frame". So walking into
    # contact with a gunline is not the most dangerous thing on the board, it
    # is the safest -- and the AI used to score it as the most dangerous and
    # keep its distance from exactly the frames it should have been smothering.
    # The floor is the Basic actions: everybody has a Punch, so contact is
    # never free.
    melee_threat = MELEE_THREAT_FLOOR + (1.0 - MELEE_THREAT_FLOOR) * max(
        0.0, 1.0 - prof.ranged_share
    )
    for enemy in snap.enemies():
        if enemy.pos is None:
            continue
        distance = snap.distance(pos, enemy.pos)
        reach = enemy.movement + 1
        if distance <= reach:
            # Melee range this turn.
            threat += incoming * melee_threat * (1.0 if distance <= 1 else 0.6)
        elif distance <= reach + 2:
            threat += incoming * melee_threat * 0.3
        if prof.ranged_share > 0.05 and 1 < distance <= 8:
            # Only a frame that can see us can shoot us.
            if has_los(snap, pos, enemy, frame, los_cache):
                threat += incoming * prof.ranged_share * _falloff(distance, 10)
    # A frame close to death cares far more about being shot at or caught in
    # melee -- especially when a zone is already stripped (one hit from dying),
    # so escaping out of threat reach or onto an uncontested objective outweighs
    # lingering in combat.
    frac_hurt = 1.0 - frame.total_remaining / max(1, sum(frame.armour.values()))
    frailty_mult = 1.0 + 1.5 * frac_hurt
    if escaping and params.caution > 0:
        # Stripped frame actively executing a non-attack Booster / escape move:
        # strongly prefer tiles completely clear of enemy melee & LoS reach.
        frailty_mult += 1.8 * params.caution
    return params.los_caution * threat * frailty_mult


def terrain_value(snap: Snapshot, pos: Pos, params: AIParams) -> float:
    """A standing preference for high ground, and none at all for the rails.

    High ground shifts melee up a zone and sees further. A hazard tile is the
    opposite: it costs a hit at the end of every turn the frame is still on
    it, and nothing about it is worth that -- so it is priced by what it will
    cost over the turns that are left rather than as a flat dislike.
    """
    value = params.elevation * 0.25 * snap.elevation(pos)
    hazard = hazard_for(snap.tile(pos))
    if hazard is not None:
        turns_left = max(1, TURNS_PER_GAME - snap.turn + 1)
        value -= HAZARD_TILE_COST * hazard.amount * turns_left
    return value


def position_value(
    snap: Snapshot,
    frame: FrameView,
    pos: Pos,
    prof: Profile,
    params: AIParams,
    *,
    cards: Sequence[CardInfo] = (),
    primary: Optional[CardInfo] = None,
    primary_attack_done: bool = False,
    los_cache: Optional[dict] = None,
    focus_id: Optional[str] = None,
    focus_weight: float = 0.0,
    plan: Optional[ObjectivePlan] = None,
) -> float:
    """What it is worth for `frame` to be standing on `pos`.

    `primary` is the card resolving right now (its attack counts at full
    weight unless `primary_attack_done` is True, i.e. we already attacked and
    are now doing post-attack repositioning); `cards` are the frame's other
    committed actions, whose attacks count at a discount while `primary` still
    has an attack pending, or at full weight once `primary`'s attack is done
    so post-attack movement can set up elevation/range for the next card.
    """
    value = 0.0
    # Only engage active escape mode when the frame is stripped, is currently
    # threatened at its starting tile, AND is resolving a high-init escape
    # mobility/dodge card (e.g. Full speed ahead, Jump, Evasive Maneuvers,
    # Quick Step, Dodge) — never on Parry/Parallel Action or once already safe.
    escaping = False
    if (
        any(frame.is_stripped(z) for z in ZONES)
        and is_escape_mobility_card(frame, primary)
        and frame.pos is not None
    ):
        cur_safe = escape_tile_safety(snap, frame, frame.pos, prof, los_cache)
        escaping = cur_safe < 0.65
    active_primary = primary if (primary is not None and not primary_attack_done) else None
    if active_primary is not None and active_primary.is_attack:
        value += params.positioning * _best_attack_from(
            snap, frame, active_primary, pos, prof, params, los_cache,
            focus_id=focus_id, focus_weight=focus_weight,
        )
        value += params.contact * can_strike_from(
            snap, frame, active_primary, pos, los_cache, focus_id=focus_id
        )
    other_weight = 1.0 if primary_attack_done else 0.7
    for card in cards:
        if card.is_attack and card is not primary:
            # When a stripped frame is executing a high-init Booster escape
            # out of jeopardy, don't let a slow melee partner card drag it back
            # into melee contact to die before that card resolves.
            if escaping and not card.is_ranged:
                continue
            value += other_weight * params.positioning * _best_attack_from(
                snap, frame, card, pos, prof, params, los_cache,
                focus_id=focus_id, focus_weight=focus_weight,
            )
            value += other_weight * params.contact * can_strike_from(
                snap, frame, card, pos, los_cache, focus_id=focus_id
            )
    value += objective_value(snap, frame, pos, params, plan)
    value += terrain_value(snap, pos, params)
    value -= exposure(snap, frame, pos, prof, params, los_cache, escaping=escaping)
    if escaping and params.caution > 0:
        ranged_def = ranged_defense_from_text(primary)
        safe = escape_tile_safety(
            snap, frame, pos, prof, los_cache, ranged_reduction=ranged_def
        )
        # Keep below a 2-3 VP objective so an escaping frame prefers a safe
        # uncontested objective over an empty corner tile.
        value += params.caution * 1.6 * safe
    else:
        value += _standoff_value(snap, frame, pos, cards, active_primary, prof, params)
    return value


def can_strike_from(
    snap: Snapshot,
    frame: FrameView,
    card: CardInfo,
    pos: Pos,
    los_cache: Optional[dict] = None,
    *,
    focus_id: Optional[str] = None,
) -> float:
    """1.0 if this card could legally be pointed at somebody from `pos`.

    A *step*, not a gradient, and that is the whole point of it. The approach
    term already slopes toward the enemy, but the last step of that slope --
    the one that turns "nearly in range" into "attacking" -- is worth a whole
    action, and as a slope it is a smaller number than the exposure and
    standoff terms it competes with. The arena caught the consequence: frames
    stopping one tile short of contact with the tile they needed sitting in
    the option list.

    1.25 rather than 1.0 for the squad's agreed target, so when two tiles both
    reach something, the one that reaches the frame everybody else is hitting
    wins.
    """
    if not can_use(frame, card) or not card.is_attack:
        return 0.0
    best = 0.0
    for enemy in snap.enemies():
        if enemy.pos is None:
            continue
        if not can_reach_target(snap, frame, card, pos, enemy, los_cache):
            continue
        # Nothing lands if the elevation shift pushes every zone off the frame.
        if not landing_zones(snap, frame, card, pos, enemy):
            continue
        best = max(best, 1.25 if enemy.id == focus_id else 1.0)
        if best >= 1.25:
            break
    return best


def _standoff_value(
    snap: Snapshot,
    frame: FrameView,
    pos: Pos,
    cards: Sequence[CardInfo],
    primary: Optional[CardInfo],
    prof: Profile,
    params: AIParams,
) -> float:
    """Ranged frames want a gap; melee frames want to be on top of someone.

    A ranged attack may not target an adjacent frame, so standing next to the
    enemy with a rifle committed is worse than useless -- and the mirror of
    that is worth more than it looks: closing on a *shooter* does not just let
    a melee frame swing, it takes the shooter's whole turn away. The guns are
    also the slow cards, so the frame that walks in first is usually the one
    that gets to. `prof` is the enemy's profile, so the pull scales with how
    much of their damage is ranged.
    """
    if params.standoff <= 0:
        return 0.0
    considered = [c for c in list(cards) + ([primary] if primary else []) if c and c.is_attack]
    if not considered:
        return 0.0
    ranged = [c for c in considered if c.is_ranged]
    melee = [c for c in considered if not c.is_ranged]
    enemies = [e for e in snap.enemies() if e.pos is not None]
    if not enemies:
        return 0.0
    nearest = min(snap.distance(pos, e.pos) for e in enemies)
    value = 0.0
    if ranged and not melee:
        best = max(c.max_range for c in ranged)
        if nearest <= 1:
            value -= params.standoff * 3.0        # cannot shoot an adjacent frame
        elif nearest > best:
            value -= params.standoff * 0.4 * (nearest - best)
        else:
            value += params.standoff * 0.5
    elif melee and not ranged:
        value -= params.standoff * MELEE_CLOSE_PULL * max(0, nearest - 1)
        pinned = max(
            (
                _pin_value(enemy, prof)
                for enemy in enemies
                if snap.distance(pos, enemy.pos) <= 1
            ),
            default=0.0,
        )
        value += params.standoff * MELEE_PIN_VALUE * pinned
    return value


def _pin_value(enemy: FrameView, prof: Profile) -> float:
    """What standing on top of `enemy` takes away from it, 0..1.

    "Ranged attacks may not target an adjacent frame", so a shot it has not
    fired yet is a shot it does not get -- and the guns are the slow cards, so
    a frame that closes early usually closes before they go off. Worth nothing
    against an enemy that has already spent its actions, or one that was never
    going to shoot.
    """
    pending = sum(1 for card in enemy.committed if not card.resolved)
    if pending <= 0:
        return 0.0
    return prof.ranged_share * min(1.0, pending / 2.0)


def reach_gap(
    snap: Snapshot, frame: FrameView, card: CardInfo, pos: Pos, target_pos: Pos
) -> int:
    """Tiles short of a position this card could actually attack from.

    0 means it can attack from here. For a ranged weapon the window is
    `2 .. range`, since a ranged attack may not target an adjacent frame, so
    being *too close* is a gap as well.
    """
    distance = snap.distance(pos, target_pos)
    if card.is_ranged:
        high = card.max_range + range_bonus(frame, card)
        if distance < 2:
            return 2 - distance
        return max(0, distance - high)
    return max(0, distance - 1)


def _reference_zones(frame: FrameView, card: CardInfo) -> dict[str, int]:
    """The zones this card would land from a good position, elevation neutral."""
    if card.is_ranged:
        return zones_in_range(card, 2, range_bonus(frame, card))
    return zones_in_range(card, 1)


def _best_attack_from(
    snap: Snapshot,
    frame: FrameView,
    card: CardInfo,
    pos: Pos,
    prof: Profile,
    params: AIParams,
    los_cache: Optional[dict] = None,
    *,
    include_approach: bool = True,
    focus_id: Optional[str] = None,
    focus_weight: float = 0.0,
) -> float:
    """Best value this card gets from `pos`, now or after closing the gap.

    `focus_id` is the enemy the squad has agreed to converge on this turn; its
    value is scaled up by `focus_weight`, which is what makes three frames pick
    positions that all bear on the same target instead of each wandering off
    after its own nearest enemy.

    Without the approach term this returns 0 for every tile a melee weapon
    cannot already strike from, which is a flat landscape with no gradient --
    the frame has no reason to walk toward anybody, and two such AIs simply
    stand at opposite ends of the board trading nothing. The approach term
    values an attack we cannot make *yet* at a per-tile discount, which turns
    that flat landscape into a slope toward the enemy without ever rating a
    future hit above a real one.

    `include_approach=False` asks the strict question -- can this card do
    something *this turn* -- which is what the commit-time opportunity scan
    needs.
    """
    if not can_use(frame, card):
        return 0.0
    approach = params.approach if include_approach else 0.0
    falloff = params.approach_falloff
    best = 0.0
    for enemy in snap.enemies():
        if enemy.pos is None:
            continue
        weight = 1.0 + (focus_weight if enemy.id == focus_id else 0.0)
        if can_reach_target(snap, frame, card, pos, enemy, los_cache):
            best = max(
                best,
                weight * attack_value(snap, frame, card, pos, enemy, prof, params),
            )
        elif approach > 0:
            gap = reach_gap(snap, frame, card, pos, enemy.pos)
            delta_e = (snap.elevation(pos) - snap.elevation(enemy.pos)) if snap.board is not None else 0
            exp_blk, _ = inferred_tactical_expectations(frame, enemy, cur_dist=gap, delta_elev=delta_e)
            potential = zone_attack_value(
                card, _reference_zones(frame, card), enemy, prof, params,
                expected_block=exp_blk, actor=frame,
            )
            best = max(best, weight * approach * potential * falloff ** gap)
    if not card.feint:
        for token in snap.tokens:
            if not token.alive or token.max_hp <= 0 or token.pos is None:
                continue
            distance = snap.distance(pos, token.pos)
            in_range = (
                (1 < distance <= card.max_range + range_bonus(frame, card))
                if card.is_ranged else distance == 1
            )
            if in_range:
                best = max(best, token_value(snap, frame, card, pos, token, params))
            elif approach > 0:
                gap = reach_gap(snap, frame, card, pos, token.pos)
                if gap > 0:
                    potential = token_value(
                        snap, frame, card,
                        _step_toward(pos, token.pos, gap), token, params,
                    )
                    best = max(best, approach * potential * falloff ** gap)
    return best


def _step_toward(pos: Pos, goal: Pos, gap: int) -> Pos:
    """A notional position `gap` tiles closer to `goal`, for valuing approach."""
    dx = (goal.x > pos.x) - (goal.x < pos.x)
    dy = (goal.y > pos.y) - (goal.y < pos.y)
    return Pos(pos.x + dx * gap, pos.y + dy * gap)

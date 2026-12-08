#!/usr/bin/env python3
"""Card-balance combat simulator for mobileSuitGame.

This is a deliberately *simplified* combat model for testing the balance of card
stats against each other. It does NOT implement the full rules text. The
simplifications (as requested for balance testing) are:

  * Frames are always in range and always attacking each other. Range, movement,
    line-of-sight and terrain are ignored.
  * Frame abilities are ignored. Every frame simply has HEALTH (default 4) hit
    points in each of the three zones (High / Mid / Low), independent of frame.
  * Damage types are ignored; an attack deals damage equal to its attack score
    in each zone it attacks.
  * NvN fight: every frame on a team funnels all of its attacks onto a single
    designated *target* frame on the opposing team (focus fire).
  * Cards are drawn at random from each frame's deck (decks are expected to be
    skewed to steer the test).

Modelled faithfully (the parts that matter for balance):

  * Initiative ordering. Within a round all played cards resolve from highest
    initiative to lowest (rules.tex: "Higher numbers resolve before lower
    numbers"). Ties are broken randomly.
  * Block / attack semantics. Any card in a frame's hand with a matching block
    zone can be spent to block an incoming attack -- whether or not it has
    resolved yet. An attack is negated if ANY of its zones lines up with ANY zone
    of an available block; that block card is then *consumed* (one attack per
    block). Blocking is mandatory when possible.
  * Why initiative matters. Spending a card to block *before it resolves* means
    it never resolves -- its own attack never happens ("if a card is used to
    block before it resolves then it will never itself resolve"). A card that has
    already resolved (attacked) can therefore block for free, while a not-yet-
    resolved card must give up its attack to block. The higher-initiative side
    attacks first and can then still block with those resolved cards.
  * Super blocks. A zone whose Block value is >= 2 is a *super block*: it stops an
    attack like an ordinary block, but the card is NOT discarded -- it stays and
    can block again (and, if it hadn't resolved yet, still resolves). The defender
    prefers a super block when available, since it costs nothing.
  * Guard break. An attack with the guard-break keyword can't be turned away by a
    single block -- every zone it attacks must be blocked separately (mandatory
    where possible), and any zone left unblocked deals its damage. The defender
    spends its blocks on the highest-damage zones first.
  * Feint. Deals NO damage even when unblocked, but blocking is still mandatory --
    so its only effect is to bait out and drain one of the defender's blocks.
  * Committed. Discarded the instant it resolves, so (unlike a normal resolved
    card) it can't be kept on the field to block later in the round -- it forgoes
    the attack-first-then-block-free trick.
  * Close quarters. Cannot be blocked by a card that has already resolved; only a
    not-yet-resolved card (which forfeits its own action) can block it, which is
    what stops fast attackers from resolving and then blocking it for free.

Lethal: damage accumulates across rounds within a game. When a zone takes damage
>= HEALTH, all armour in that zone is removed. A frame is destroyed when it takes
damage in a zone again after all armour in that zone has already been removed.

Decks are the same one-`card/{Group}_{Name}`-per-line CSVs used elsewhere.
Balance-test (SIM) decks live in simulation/decks/sim/ and can be named by basename;
the real game decks live in decks/ (one per pilot). tournament can pit them against
each other and against every weapon group, grouped by provenance in the report.

Five sub-commands:
    match       one explicit matchup (team A vs team B)
    scale       the same deck-pair at 1v1, 2v2, 3v3 (each team all one deck)
    tournament  round-robin over a deck set, rendered as an HTML heatmap
    cards       every single card as a 1-card deck vs the chosen decks, as a table
    pool        marginal win% each card adds to a base deck vs the chosen decks

Run:
    python simulation/simulate.py match --team-a only_attack_high.csv \
                                        --team-b only_block_mid.csv
    python simulation/simulate.py scale --deck-a even_mix.csv \
                                        --deck-b only_attack_high.csv
    # real decks + sim decks + every weapon group, grouped by provenance:
    python simulation/simulate.py tournament --real --sim --weapon-groups \
                                        --intelligent --pool 7 --output build/tournament.html
    python simulation/simulate.py cards --decks-dir simulation/decks/sim \
                                        --output build/card_sweep.html
    python simulation/simulate.py pool --base even_mix.csv \
                                        --decks-dir simulation/decks/sim
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import random
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from html import escape
from itertools import combinations
from pathlib import Path

ZONES = ("High", "Mid", "Low")

# Balance-test decks are deliberately tiny (skewed to isolate a strategy), but a
# deck at or below the 7-card hand is seen in full every turn, so the shuffle can't
# add draw variance. Repeating the list up to this size (preserving card ratios)
# makes drawing a 7-card hand a representative random sample -- closer to a real
# game deck -- so the shuffle matters and hard-counters can't rely on always seeing
# their whole deck.
MIN_DECK_CARDS = 21


def scale_deck(deck: list, minimum: int = MIN_DECK_CARDS) -> list:
    """Repeat a deck's cards (keeping their ratios) until it holds >= `minimum`."""
    if not deck:
        return deck
    base = list(deck)
    out = list(deck)
    while len(out) < minimum:
        out.extend(base)
    return out

# Repo root = parent of the simulation/ folder, so the script works from anywhere.
ROOT = Path(__file__).resolve().parent.parent

# Action-card CSVs that decks draw from (frames / terrain are not action cards).
WEAPON_CSV = "Weapon actions.csv"
PILOT_CSV = "Pilot actions.csv"
CARD_CSVS = [
    WEAPON_CSV,
    "Basic actions.csv",
    "Booster actions.csv",
    "Drone actions.csv",
    PILOT_CSV,
]

# Deck sources, by provenance. REAL = the actual game decks (one per pilot) the card
# generator uses; SIM = our hand/search-built balance-probe decks. Weapon-group decks
# are synthetic (see load_deck's `weapon:` handling) and carry provenance "Weapon".
REAL_DECKS_DIR = ROOT / "decks"                       # deck_<faction>_<pilot>.csv
SIM_DECKS_DIR = ROOT / "simulation" / "decks" / "sim"
WEAPON6_DECKS_DIR = ROOT / "simulation" / "decks" / "weapon6"
BASE6W_DECKS_DIR = ROOT / "simulation" / "decks" / "base6w"      # 6 distinct weapons
BASE5W1P_DECKS_DIR = ROOT / "simulation" / "decks" / "base5w1p"  # 5 weapons + 1 pilot
BASE4W1P1I_DECKS_DIR = ROOT / "simulation" / "decks" / "base4w1p1i"  # 4 wpn+1 pilot+1 inert


def weapon_groups() -> list:
    """Every weapon group (Spear, Axe, ...) as listed in the Weapon actions CSV, in
    file order. These are the groups `tournament --weapon-groups` turns into decks."""
    import csv as _csv
    path = ROOT / WEAPON_CSV
    seen = []
    if path.exists():
        for row in _csv.DictReader(open(path, encoding="utf-8-sig")):
            g = (row.get("Group") or "").strip()
            if g and g not in seen:
                seen.append(g)
    return seen


def real_deck_paths() -> list:
    """The real combat decks (exclude terrain and objective lists; frames_deck is not a hand)."""
    return sorted(p for p in REAL_DECKS_DIR.glob("deck_*.csv")
                  if not p.stem.startswith("deck_terrain") and not p.stem.startswith("deck_objective"))


def _to_int(value: str) -> int:
    """Parse an int from a CSV cell, treating blanks / junk as 0."""
    value = (value or "").strip()
    if not value:
        return 0
    try:
        return int(float(value))
    except ValueError:
        return 0


@dataclass(frozen=True)
class Card:
    """A single action card, reduced to what the combat model needs."""

    key: str
    name: str
    group: str
    initiative: int
    attacks: tuple  # (high, mid, low) attack scores
    blocks: frozenset  # zones this card blocks, e.g. {"High", "Low"}
    # Zones blocked with a *super* block (Block value >= 2). A super block stops an
    # attack exactly like an ordinary block, but the card is NOT discarded when it
    # blocks -- it stays revealed and can block again. Subset of `blocks`.
    super_blocks: frozenset = frozenset()
    # Guard break: this attack consumes a block for EACH zone it hits (a single
    # block can't wipe the whole attack); any zone left unblocked deals its damage.
    guard_break: bool = False
    # Feint: if unblocked it deals NO damage, but blocking is still compulsory -- so
    # its only effect is to bait out and drain one of the defender's blocks.
    feint: bool = False
    # Committed: discarded the instant it resolves, so (unlike a normal resolved
    # card) it can NOT be kept on the field to block later this round.
    committed: bool = False
    # Close quarters: cannot be blocked by a card that has ALREADY resolved -- only
    # a not-yet-resolved card (which forfeits its own action) can block it.
    close_quarters: bool = False
    # Ranged: at least one of its attacks has a Range > 0 (a ranged weapon). Ranged
    # attacks almost all block Mid and trade initiative for reach, so they skew the
    # Mid-block stats; the combat model ignores range but flags it for filtering.
    ranged: bool = False
    # Reload (a downside): after a reload attack fires, this weapon GROUP must reload,
    # so the group's NEXT attack is a dud -- deals no damage and (per the rules note)
    # consumes no block. Cannon has it on every card (so ~half its shots dud); Plasma
    # Rifle only on Charged Shot. Ignoring it overstates those weapons.
    reload: bool = False
    # Movement penalty or bonus printed on card (e.g. -4 to +4)
    movement: int = 0
    # Range per zone (high, mid, low)
    ranges: tuple = (0, 0, 0)

    @property
    def attack_zones(self) -> frozenset:
        return frozenset(z for z, a in zip(ZONES, self.attacks) if a > 0)

    @property
    def is_attack(self) -> bool:
        return any(a > 0 for a in self.attacks)

    @property
    def max_range(self) -> int:
        return max(self.ranges) if self.ranges else 0


def load_cards() -> dict:
    """Build a {group}_{name} -> Card lookup from every action CSV."""
    cards: dict[str, Card] = {}
    for fname in CARD_CSVS:
        path = ROOT / fname
        if not path.exists():
            continue
        with open(path, encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                name = (row.get("Name") or "").strip()
                group = (row.get("Group") or "").strip()
                if not name:
                    continue
                key = f"{group}_{name}"
                attacks = tuple(_to_int(row.get(f"{z}Attack", "")) for z in ZONES)
                block_vals = {z: _to_int(row.get(f"{z}Block", "")) for z in ZONES}
                blocks = set(z for z in ZONES if block_vals[z] > 0)
                super_blocks = frozenset(z for z in ZONES if block_vals[z] >= 2)
                # Every pilot card carries a High block by rule -- it isn't written in
                # the CSV, so add it here now that real decks (which run pilot cards)
                # are simulated. It's an ordinary block (spent when used), not a super.
                if fname == PILOT_CSV:
                    blocks.add("High")
                blocks = frozenset(blocks)
                ranges = tuple(_to_int(row.get(f"{z}Range", "")) for z in ZONES)
                # Ranged if any attacked zone carries a Range value.
                ranged = any(r > 0 for z, r in zip(attacks, ranges) if z > 0)
                # Keyword flags parsed from the Text column (\kw and \fullkw both
                # contain the bare keyword, so a substring test catches either).
                text = (row.get("Text") or "").lower()
                cards[key] = Card(
                    key=key,
                    name=name,
                    group=group,
                    initiative=_to_int(row.get("Initiative", "")),
                    attacks=attacks,
                    blocks=blocks,
                    super_blocks=super_blocks,
                    guard_break="guardbreak" in text,
                    feint="feint" in text,
                    committed="committed" in text,
                    close_quarters="closequarters" in text,
                    ranged=ranged,
                    reload="reload" in text,
                    movement=_to_int(row.get("Movement", "")),
                    ranges=ranges,
                )
    return cards


def load_deck(deck_path: str, cards: dict) -> list:
    """Read a deck CSV (one `card/{group}_{name}` per line) into a list of Cards.

    A `weapon:<Group>` pseudo-path is a SYNTHETIC deck of every card in that weapon
    group (no file needed) -- used by `tournament --weapon-groups` to pit each weapon
    against the field."""
    if isinstance(deck_path, str) and deck_path.startswith("weapon:"):
        group = deck_path[len("weapon:"):]
        deck = [c for c in cards.values() if c.group == group]
        if not deck:
            raise ValueError(f"weapon group {group!r} has no cards")
        return scale_deck(deck)
    path = Path(deck_path)
    if not path.is_absolute() and not path.exists():
        # Balance decks live in simulation/decks/sim/, demo decks in simulation/test/;
        # fall back through those, then the repo root.
        for base in (ROOT / "simulation" / "decks" / "sim",
                     ROOT / "simulation" / "decks",
                     ROOT / "simulation" / "test", ROOT):
            if (base / deck_path).exists():
                path = base / deck_path
                break
    deck: list[Card] = []
    missing: list[str] = []
    first_seen = False
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.reader(fh):
            if not row:
                continue
            entry = row[0].strip()
            if not entry or entry.startswith("#"):
                continue  # blank line or a `# ...` comment/description
            if not first_seen and entry.lower() in ("card", "card_name", "name") and (
                len(row) < 2 or row[1].strip().lower() in ("is_opening_hand", "opening_hand", "hand")
            ):
                first_seen = True
                continue
            first_seen = True
            key = entry[5:] if entry.startswith("card/") else entry
            card = cards.get(key)
            if card is None:
                missing.append(key)
            else:
                deck.append(card)
    if missing:
        print(f"  warning: {path.name} has unknown cards: {missing}")
    if not deck:
        raise ValueError(f"deck {path} contains no usable cards")
    return scale_deck(deck)


class Pile:
    """A frame's draw pile: shuffled, drawn without replacement, reshuffled when
    it runs low so long games keep respecting the deck's card ratios."""

    def __init__(self, deck: list, rng: random.Random):
        self.deck = deck
        self.rng = rng
        self._pile: list = []
        self.reset()

    def reset(self) -> None:
        self._pile = list(self.deck)
        self.rng.shuffle(self._pile)

    def draw(self, n: int) -> list:
        # Never span a reshuffle mid-draw: that could deal the same card twice in
        # one hand. Cap at the deck size (a pool larger than the deck just means
        # "the whole deck"), and reshuffle first if the pile can't cover the draw.
        n = min(n, len(self.deck))
        if n > len(self._pile):
            self.reset()
        return [self._pile.pop() for _ in range(n)]


@dataclass(eq=False)  # identity-based, so Frames are hashable dict keys
class Frame:
    """A combatant. Only the two designated targets ever take damage, but every
    frame draws a hand and contributes its attacks at the enemy target."""

    name: str
    team: str
    pile: Pile
    damage: dict = field(default_factory=lambda: {z: 0 for z in ZONES})
    destroyed: bool = False
    is_target: bool = False
    opp_profile: dict = None  # opposing team's aggregate profile (intelligent mode)
    strategy: tuple = None    # (defense_weight, concentration_weight); None = defaults
    reloading: set = field(default_factory=set)  # weapon groups whose next attack duds

    def reset(self) -> None:
        self.damage = {z: 0 for z in ZONES}
        self.destroyed = False
        self.reloading = set()
        self.pile.reset()


class Play:
    """One card chosen as an action for the current turn, with its live state.

    A card may be spent to block an incoming attack whether or not it has already
    resolved. If it is spent *before* it resolves, it never resolves (its own
    attack never happens) -- that trade-off is what makes initiative matter."""

    __slots__ = ("card", "owner", "resolved", "consumed")

    def __init__(self, card: Card, owner: "Frame"):
        self.card = card
        self.owner = owner
        self.resolved = False   # has this card's own action happened yet?
        self.consumed = False   # has it been spent as a block?


def deck_profile(cards_list: list) -> dict:
    """Aggregate a deck (or team's decks) into the tendencies used to pick cards
    intelligently: how often it blocks each zone, how much attack it throws at
    each zone (average points per card), and its initiative spread (so 'high/low
    initiative' is judged relative to THIS opponent, not an absolute scale)."""
    n = len(cards_list) or 1
    block_freq = {z: 0.0 for z in ZONES}
    atk_weight = {z: 0.0 for z in ZONES}
    peak_atk = {z: 0 for z in ZONES}  # biggest single-card hit per zone (one-shot risk)
    atk_vals = {z: [] for z in ZONES}  # every positive attack value per zone
    for c in cards_list:
        for z in c.blocks:
            # A super block defends its zone more reliably -- it is never spent, so
            # it can turn away more than one attack over the game.
            block_freq[z] += 1.5 if z in c.super_blocks else 1
        if c.feint:
            continue  # a feint deals no damage, so it is not a damage threat
        for z, a in zip(ZONES, c.attacks):
            atk_weight[z] += a
            peak_atk[z] = max(peak_atk[z], a)
            if a > 0:
                atk_vals[z].append(a)
    atk_count = {z: 0 for z in ZONES}
    for c in cards_list:
        if c.feint:
            continue
        for z in c.attack_zones:
            atk_count[z] += 1
    return {"block_freq": {z: block_freq[z] / n for z in ZONES},
            "atk_weight": {z: atk_weight[z] / n for z in ZONES},
            "atk_freq": {z: atk_count[z] / n for z in ZONES},  # cards attacking z
            "peak_atk": peak_atk,   # max damage a single opposing card lands in z
            "atk_vals": atk_vals,   # every positive per-zone attack (to count one-shots)
            "inits": sorted(c.initiative for c in cards_list),
            "n": n}


def _rel_init(card: Card, prof: dict) -> float:
    """Where the card's initiative sits within the opponent's deck: ~0 = slower
    than all their cards (resolves last, blocks cost it its attack), ~1 = faster
    than all (resolves first, then blocks for free)."""
    inits, n = prof["inits"], prof["n"]
    lo = bisect_left(inits, card.initiative)
    hi = bisect_right(inits, card.initiative)
    return (lo + hi) / (2 * n) if n else 0.5


# Relative weights of the scoring terms (tune to taste).
DEFENSE_WEIGHT = 1.0
CONCENTRATION_WEIGHT = 0.6

# Tempo value of an attack the opponent BLOCKS, relative to one it lands. Forcing a
# block is worth something (it spends one of the opponent's cards), but far less than
# real damage -- and only the first "defensive attack" into a zone earns it. This is
# deliberately small so the scorer never rates hammering a zone the opponent reliably
# blocks (a redundantly-covered zone) anywhere near hitting an open one.
FORCE_WEIGHT = 0.35


# How badly the scorer wants a block for a zone the opponent can one-shot. Leaving
# such a zone open loses the game outright, so this must dominate raw attack points
# (a big attacker is worthless if you are dead before it resolves).
SURVIVAL_WEIGHT = 8.0

# Stochasticity of action choice. Rather than always playing the single best-scoring
# hand (a deterministic policy an opponent can hard-counter -- the optimal strategy
# in a rock-paper-scissors game is a MIXED one), the intelligent player samples a
# hand with probability softmax(score / TEMPERATURE). 0 = pure argmax (old
# behaviour); higher = more random. Tuned so strong plays still dominate but the
# policy is mixed enough not to be perfectly exploitable.
CHOICE_TEMPERATURE = 2.0


def _softmax_pick(scores: list, temperature: float, rng: random.Random) -> int:
    """Index into `scores`, chosen ~ softmax(score/temperature). temperature<=0 is
    argmax with a random tiebreak (the old deterministic policy)."""
    if temperature <= 0 or len(scores) == 1:
        return max(range(len(scores)), key=lambda i: (scores[i], rng.random()))
    hi = max(scores)
    weights = [math.exp((s - hi) / temperature) for s in scores]
    r = rng.random() * sum(weights)
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if r <= acc:
            return i
    return len(scores) - 1


def _threat_profile(prof: dict, health: int, hand_len: int,
                    current_damage: dict = None) -> tuple:
    """Per-zone threat the opponent `prof` poses to a defender playing `hand_len`
    cards: (kill_risk, one_shot, need).

    Under the destruction rule:
    - If a zone has already lost all armour (damage >= health), ANY attack that
      lands is an immediate one-shot kill.
    - If a zone still has armour (damage < health), no single card can one-shot
      kill; a kill requires either sustained 2-turn pressure or a 2-card combo.
    """
    aw, af = prof["atk_weight"], prof["atk_freq"]
    peak = prof.get("peak_atk", {z: 0 for z in ZONES})
    atk_vals = prof.get("atk_vals", {z: [] for z in ZONES})
    press = {z: aw[z] * hand_len for z in ZONES}
    cur_dmg = current_damage or {z: 0 for z in ZONES}

    # A zone is stripped of armour if its current damage >= health
    stripped = {z: (health is not None and cur_dmg.get(z, 0) >= health) for z in ZONES}
    rem = {z: max(0, health - cur_dmg.get(z, 0)) if health is not None else 99 for z in ZONES}

    # One-shot: only possible if all armour is already removed!
    one_shot = {z: (health is not None and stripped[z] and (peak[z] >= 1 or len(atk_vals[z]) > 0))
                for z in ZONES}

    # Kill risk: either immediate one-shot (stripped zone), or sustained pressure that can
    # deplete remaining armour + 1 extra hit over 2 turns, or a 2-hit combo in one turn
    kill_risk = {
        z: (health is not None and (
            one_shot[z]
            or (press[z] > 0 and press[z] * 2 >= rem[z] + 1)
            or (hand_len >= 2 and peak[z] >= rem[z] and af[z] * hand_len >= 1.2)
        ))
        for z in ZONES
    }
    n_atk_z = {z: min(hand_len, max(0, round(af[z] * hand_len))) for z in ZONES}
    n_oneshot = {
        z: (sum(1 for v in atk_vals[z] if v >= (1 if stripped[z] else rem[z])) if one_shot[z] else 0)
        for z in ZONES
    }
    need = {z: min(hand_len, max(n_atk_z[z] if kill_risk[z] else 0, n_oneshot[z]))
            for z in ZONES}
    return kill_risk, one_shot, need


def _dominates(a: "Card", b: "Card") -> bool:
    """True if playing card `a` is never worse than card `b` and is strictly better:
    `a` attacks at least as hard in every zone (feints count as no damage) and blocks
    (and super-blocks) every zone `b` does, plus strictly more somewhere. A card that
    is dominated by another AVAILABLE card is dead weight -- e.g. a pilot (blocks High
    only) is dominated by a spear that also blocks High but attacks too, so the mixed
    policy should never spend an action on the pilot when a spear is in hand. A super
    block is dominated by nothing (no attacker replicates a free, never-spent block),
    so genuine defensive holds are preserved.

    Feints are INCOMPARABLE (never dominate, never dominated): a feint deals no damage
    but forces a block on its own zone (tempo), a value neither a plain attacker nor a
    blocker replicates -- so a feint-tempo play is never pruned."""
    if a.feint or b.feint:
        return False
    if any(a.attacks[z] < b.attacks[z] for z in range(len(ZONES))):
        return False
    if not (b.blocks <= a.blocks and b.super_blocks <= a.super_blocks):
        return False
    return (any(a.attacks[z] > b.attacks[z] for z in range(len(ZONES)))
            or a.blocks > b.blocks or a.super_blocks > b.super_blocks)


def _survival_deficit(cards: list, prof: dict, health: int,
                      current_damage: dict = None) -> float:
    """How badly a hand FAILS to cover the opponent's coverable lethal threats: the
    (weighted) shortfall of blocks vs `need` on every kill-risk zone. 0 = every
    lethal threat is fully covered. Used to keep the mixed action policy from ever
    GAMBLING with survival: pick only among the survival-safest hands, then mix on
    offence among those. One-shot shortfalls (certain death) count double sustained
    ones (a turn of slack)."""
    if prof is None or health is None:
        return 0.0
    kill_risk, one_shot, need = _threat_profile(prof, health, len(cards), current_damage)
    if not any(kill_risk.values()):
        return 0.0
    has_super = {z: False for z in ZONES}
    cnt = {z: 0 for z in ZONES}
    for c in cards:
        for z in c.blocks:
            if z in c.super_blocks:
                has_super[z] = True
            else:
                cnt[z] += 1
    deficit = 0.0
    for z in ZONES:
        if not kill_risk[z]:
            continue
        held = need[z] if has_super[z] else cnt[z]
        deficit += (1.0 if one_shot[z] else 0.5) * max(0, need[z] - held)
    return deficit


def score_hand(cards: list, prof: dict, defense_weight: float = None,
               concentration_weight: float = None, health: int = None,
               reloading: set = None, current_damage: dict = None,
               target_damage: dict = None) -> float:
    """Rate a *combination* of cards chosen as one turn's actions, against the
    opponent's profile. `defense_weight` / `concentration_weight` override the
    module defaults (used for per-team strategy); `health` (HP per zone) turns on
    one-shot awareness. Follows the requested logic:

      * Survival first — if the opponent has a card that can deal >= HP to a zone
        in one hit (a one-shot), NOT holding a block for that zone loses the game
        outright, so covering every such zone is weighted above everything else.
        This is why, against an alpha-strike deck, the pick is fast blockers of the
        threatened zone rather than the two biggest attackers.
      * Attacks — an attack is credited for the damage it is likely to land (zones
        the opponent rarely blocks). A card that resolves BEFORE most of the
        opponent's cards gets an ADDITIONAL bonus for hitting zones they DO block
        (it forces them to spend a block and lose that card's attack). When the
        opponent can one-shot, a slow attack is discounted too -- it may never
        resolve, because its owner is dead first -- so speed is favoured.
      * Low-initiative cards prefer NOT to block (their block would cost them their
        attack); high-initiative and super blocks are free.
      * Concentration — two attacks on the SAME zone stack toward overwhelming that
        zone's HP, so shared attack zones get a bonus.
      * Coverage — blocks are valued per zone up to how many attacks the opponent
        actually throws at that zone. Against a spread attacker one block each on
        several zones wins; against a deck that CONCENTRATES on one zone, a second
        (and third) block on that zone is credited too, because each incoming
        attack must be blocked separately."""
    if prof is None:
        return 0.0
    dw = DEFENSE_WEIGHT if defense_weight is None else defense_weight
    cw = CONCENTRATION_WEIGHT if concentration_weight is None else concentration_weight
    bf, aw, af = prof["block_freq"], prof["atk_weight"], prof["atk_freq"]
    peak = prof.get("peak_atk", {z: 0 for z in ZONES})
    atk_vals = prof.get("atk_vals", {z: [] for z in ZONES})
    # Per-zone lethal threat (one-shot OR sustained focused fire) -- see
    # _threat_profile. `lethal`/`under_alpha` names kept for the terms below.
    kill_risk, one_shot, need_lethal = _threat_profile(prof, health, len(cards), current_damage)
    lethal = kill_risk
    under_alpha = any(kill_risk.values())

    # Reload: work out which chosen attacks will DUD (deal nothing) -- a weapon group
    # already reloading (from a past turn, via `reloading`) or one that fires a reload
    # attack earlier this turn leaves its next same-group shot empty. Walk the attacks
    # in resolution (initiative) order and flag the duds so their offence is zeroed --
    # so the AI won't, e.g., stack two Cannons in a hand and waste one.
    dud = set()
    if reloading or any(c.reload for c in cards):
        reload_state = set(reloading) if reloading else set()
        for i in sorted((i for i, c in enumerate(cards) if c.is_attack),
                        key=lambda i: -cards[i].initiative):
            g = cards[i].group
            if g in reload_state:
                dud.add(i)
                reload_state.discard(g)
            elif cards[i].reload:
                reload_state.add(g)

    hitters = {z: 0 for z in ZONES}         # how many chosen cards attack each zone
    block_avails = {z: [] for z in ZONES}   # availability of every ordinary block per zone
    has_super = {z: False for z in ZONES}   # do we hold a super block for this zone?
    attackers = []                          # (card, rel_init) for every non-feint hitter
    for i, c in enumerate(cards):
        t = _rel_init(c, prof)
        if not c.feint and c.is_attack and i not in dud:
            attackers.append((c, t))
            for z, a in zip(ZONES, c.attacks):
                if a:
                    hitters[z] += 1
        # A low-init attacker is reluctant to block (it would lose its attack); a
        # pure block or a high-init card blocks essentially for free. A committed
        # attacker is unreliable on defence -- once it resolves it can't block.
        avail = 1.0 if not c.is_attack else t
        if c.committed and c.is_attack:
            avail *= 0.4
        for z in c.blocks:
            if z in c.super_blocks:
                has_super[z] = True  # kept, so it defends this zone for free
            else:
                block_avails[z].append(avail)

    # ---- offence: resolve our attacks against the opponent's expected blocking ----
    # The opponent can field ~ block_freq[z] * hand_size blocks at each zone this
    # turn; model that as a per-zone budget that DRAWS DOWN as attacks force blocks.
    # Consequences that match how blocking really works:
    #   * A zone the opponent covers redundantly (budget >= our attacks there) eats
    #     everything -- those attacks land ~nothing, so hammering a wall is not
    #     rewarded. Only the first attack into a blocked zone earns a small tempo
    #     credit (the one worthwhile "defensive attack").
    #   * A SECOND attack on a zone only pays once it OVERWHELMS the budget there --
    #     i.e. the concentration "bet" that the opponent holds just one block.
    #   * A normal multi-zone attack is negated whole by a single block (the opponent
    #     spends its most-available covering zone); guard break must be blocked per
    #     zone, so each zone draws the budget down on its own.
    offense = 0.0
    landing = {z: 0.0 for z in ZONES}
    budget = {z: bf[z] * len(cards) for z in ZONES}
    forced = {z: 0 for z in ZONES}
    # Bigger threats first -- the opponent spends its blocks on the scariest attacks.
    for c, t in sorted(attackers, key=lambda ct: -sum(ct[0].attacks)):
        surv = (0.35 + 0.65 * t) if under_alpha else 1.0
        cqm = 0.5 if c.close_quarters else 1.0  # resolved free blocks can't stop CQ
        zones = [(z, a) for z, a in zip(ZONES, c.attacks) if a]
        if c.guard_break:
            for z, a in sorted(zones, key=lambda za: -za[1]):
                blocked = min(1.0, max(0.0, budget[z] * cqm))
                land = a * (1.0 - blocked)
                offense += land * surv
                landing[z] += land
                if blocked > 0.0 and forced[z] < 1:
                    offense += FORCE_WEIGHT * a * blocked * t
                    forced[z] += 1
                budget[z] = max(0.0, budget[z] - 1.0)
        else:
            # One block covering ANY attacked zone stops the whole attack; the
            # opponent uses whichever attacked zone it can most afford to block.
            zb = max(zones, key=lambda za: budget[za[0]])[0]
            blocked = min(1.0, max(0.0, budget[zb] * cqm))
            for z, a in zones:
                land = a * (1.0 - blocked)
                offense += land * surv
                landing[z] += land
            if blocked > 0.0 and forced[zb] < 1:
                offense += FORCE_WEIGHT * sum(a for _, a in zones) * blocked * t
                forced[zb] += 1
            budget[zb] = max(0.0, budget[zb] - 1.0)

    # Count only as many blocks per zone as the opponent is expected to attack it
    # (they play len(cards) actions/turn, af[z] of them at zone z). A super block
    # is never spent, so it covers every incoming attack on its zone by itself.
    defense = 0.0
    for z in ZONES:
        need = max(1, round(af[z] * len(cards)))
        if has_super[z]:
            covered = float(need)
        else:
            covered = sum(sorted(block_avails[z], reverse=True)[:need])
        defense += aw[z] * covered
    defense *= dw

    # Survival: an overriding reward for holding ENOUGH blocks to stop every one-
    # shot the opponent can throw at a lethal zone (a super block covers them all by
    # itself). Missing even one incoming one-shot is (near) certain death.
    survival = 0.0
    for z in ZONES:
        if not lethal[z]:
            continue
        held = need_lethal[z] if has_super[z] else len(block_avails[z])
        # A one-shot is certain death (full weight). A sustained (2-turn) threat is
        # urgent but leaves a turn of slack, so it is weighted lower -- enough to
        # beat a greedy extra attack, not so much the deck turtles blindly.
        w = SURVIVAL_WEIGHT if one_shot[z] else SURVIVAL_WEIGHT * 0.5
        survival += w * min(held, need_lethal[z])

    # Killing blow against an already-stripped zone
    tgt_dmg = target_damage or {z: 0 for z in ZONES}
    finish_bonus = 0.0
    for z in ZONES:
        if landing[z] > 0 and health is not None and tgt_dmg.get(z, 0) >= health:
            finish_bonus += 5.0 * landing[z]

    concentration = cw * sum(landing[z] for z in ZONES if hitters[z] >= 2)
    return offense + defense + concentration + survival + finish_bonus


def _choose_hand(frame: Frame, hand_size: int, intelligent: bool, pool: int,
                 rng: random.Random, health: int = None,
                 temperature: float = CHOICE_TEMPERATURE,
                 target_damage: dict = None) -> list:
    """The cards a frame commits as actions this turn. Random by default; in
    intelligent mode, draw a pool and score every COMBINATION of size hand_size (so
    synergy between the chosen cards counts), then SAMPLE one ~ softmax(score /
    temperature) rather than always taking the argmax -- a mixed policy an opponent
    can't perfectly hard-counter. `health` lets the scorer see lethal one-shots."""
    if intelligent and frame.opp_profile is not None:
        dw, cw = frame.strategy or (None, None)
        drawn = frame.pile.draw(max(pool, hand_size))
        k = min(hand_size, len(drawn))
        combos = list(combinations(range(len(drawn)), k))
        hands = [[drawn[i] for i in idx] for idx in combos]
        scores = [score_hand(h, frame.opp_profile, dw, cw, health, frame.reloading,
                             current_damage=frame.damage, target_damage=target_damage)
                  for h in hands]
        # Never GAMBLE with survival: the softmax exists to make our OFFENCE an
        # unexploitable mixed policy, but covering a coverable lethal threat is
        # strictly dominant -- randomising it away just leaks damage that accumulates
        # against a relentless focused attacker. So restrict the sampling to the
        # survival-safest hands available, then mix on score among those.
        deficits = [_survival_deficit(h, frame.opp_profile, health,
                                      current_damage=frame.damage) for h in hands]
        best = min(deficits)
        safe = [i for i, d in enumerate(deficits) if d <= best + 1e-9]
        # Don't spend an action on a DOMINATED card. A card another DRAWN card strictly
        # dominates (attacks as hard everywhere and blocks everything it does, plus
        # more -- see _dominates) is dead weight: playing it instead of the dominator
        # only loses value. Yet the softmax would still play it, taxing you every turn
        # merely for HOLDING dead cards (a pure artifact -- at full draw a rational
        # player pays only draw-dilution). So drop any hand that plays a card while a
        # dominator sits unused, then mix on score among the rest. This prunes inert
        # cards and redundant blocks (e.g. a pilot when a High-blocking attacker is in
        # hand) but never a super block (nothing dominates a free, never-spent block)
        # nor a card that is your only cover for some zone; if every option is
        # dominated (you drew only dead cards) the draw-dilution cost is preserved.
        n = len(drawn)
        dominators = [set() for _ in range(n)]
        for i in range(n):
            for j in range(n):
                if i != j and _dominates(drawn[j], drawn[i]):
                    dominators[i].add(j)

        def has_dead(c):
            idx = set(combos[c])
            return any(dominators[i] - idx for i in combos[c])

        keep = [c for c in safe if not has_dead(c)] or safe
        sub = _softmax_pick([scores[c] for c in keep], temperature, rng)
        return hands[keep[sub]]
    return frame.pile.draw(hand_size)


def play_game(team_a: list, team_b: list, target_a: Frame, target_b: Frame,
              hand_size: int, health: int, max_rounds: int,
              rng: random.Random, intelligent: bool = False, pool: int = 7,
              temperature: float = CHOICE_TEMPERATURE) -> tuple:
    """Play one game to destruction. Returns (winner, rounds).

    winner is "A", "B" (surviving team) or "draw" if max_rounds is hit."""
    for f in team_a + team_b:
        f.reset()

    all_frames = team_a + team_b
    enemy_target = {"A": target_b, "B": target_a}

    for rnd in range(1, max_rounds + 1):
        # Everyone chooses their actions for the turn.
        hands = {f: [Play(card, f) for card in
                     _choose_hand(f, hand_size, intelligent, pool, rng, health, temperature,
                                  target_damage=enemy_target[f.team].damage)]
                 for f in all_frames}
        # Resolve highest initiative first; random tiebreak.
        events = sorted(
            (p for plays in hands.values() for p in plays),
            key=lambda p: (p.card.initiative, rng.random()), reverse=True)

        for play in events:
            if play.consumed:
                continue  # spent as a block before resolving -> never resolves
            play.resolved = True
            card = play.card
            if not card.is_attack:
                continue

            # Reload downside: if this weapon group fired a reload attack earlier and
            # hasn't reloaded since, THIS shot is a dud -- it deals no damage and (per
            # the rules note, PENDING CONFIRMATION) consumes no block. Firing the dud
            # completes the reload, so the group is ready again next time. The card
            # still counts as resolved (it can block for free like any resolved card).
            if card.group in play.owner.reloading:
                play.owner.reloading.discard(card.group)
                continue

            tgt = enemy_target[play.owner.team]
            if not _dead(tgt, health):
                # A feint deals no damage even unblocked -- it only forces (and
                # drains) a block. Close quarters can't be blocked by a card that
                # has already resolved. Blocking stays mandatory either way.
                lands = not card.feint
                cq = card.close_quarters
                if card.guard_break:
                    # Guard break: every attacked zone must be blocked on its own, so
                    # the defender needs a separate block per zone. Protect the
                    # biggest threats first; zones left without a block deal damage.
                    for z, dmg in sorted(
                            ((z, d) for z, d in zip(ZONES, card.attacks) if d),
                            key=lambda zd: zd[1], reverse=True):
                        block = _choose_block(hands[tgt], frozenset((z,)), cq)
                        if block is None:
                            if lands:
                                _apply_damage(tgt, z, dmg, health)
                        elif z not in block.card.super_blocks:
                            block.consumed = True  # ordinary block: spent (super kept)
                else:
                    # Mandatory blocking. A single block negates the whole attack.
                    block = _choose_block(hands[tgt], card.attack_zones, cq)
                    if block is not None:
                        # A super block covering any attacked zone is kept, not spent.
                        if not (block.card.super_blocks & card.attack_zones):
                            block.consumed = True
                    elif lands:
                        for z, dmg in zip(ZONES, card.attacks):
                            if dmg:
                                _apply_damage(tgt, z, dmg, health)

                # A reload attack that fired now leaves the weapon needing a reload, so
                # this group's next attack will dud.
                if card.reload:
                    play.owner.reloading.add(card.group)

            # Committed: discarded the moment it resolves, so it can no longer be
            # held back as a block for the rest of the round.
            if card.committed:
                play.consumed = True

            # End the game the instant a target is destroyed.
            if _dead(target_a, health):
                return "B", rnd
            if _dead(target_b, health):
                return "A", rnd

    return "draw", max_rounds


def _choose_block(plays: list, attack_zones: frozenset, close_quarters: bool = False):
    """Pick a card to block an attack on `attack_zones`, or None if impossible.

    A block covers the attack if any of its zones lines up with any attacked
    zone. A `close_quarters` attack additionally cannot be blocked by a card that
    has already resolved, so only not-yet-resolved cards are candidates for it.
    Preference order (cheapest block first): a super block covering the attack
    (never discarded, so it costs nothing and stays for later), then an already-
    resolved card (its own action is done, so spending it is free), then the
    weakest-attacking card is sacrificed."""
    candidates = [p for p in plays
                  if not p.consumed and (p.card.blocks & attack_zones)
                  and not (close_quarters and p.resolved)]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if (p.card.super_blocks & attack_zones) else 1,
                                   0 if p.resolved else 1,
                                   sum(p.card.attacks),
                                   p.card.initiative))
    return candidates[0]


def _apply_damage(tgt: Frame, zone: str, dmg: int, health: int) -> None:
    """Apply damage to one zone of `tgt`.

    Destruction rule: when a zone takes damage equal to or exceeding `health`,
    all armour in that zone is removed. If the zone takes damage AGAIN after all
    its armour is already removed, the frame is destroyed.
    """
    if dmg <= 0 or tgt.destroyed:
        return
    already_lost_armour = tgt.damage[zone] >= health
    tgt.damage[zone] += dmg
    if already_lost_armour:
        tgt.destroyed = True


def _dead(frame: Frame, health: int = None) -> bool:
    return frame.destroyed


def build_team(deck_paths: list, team_name: str, cards: dict, target_index: int,
               rng: random.Random) -> tuple:
    frames = []
    for dp in deck_paths:
        deck = load_deck(dp, cards)
        frame = Frame(name=Path(dp).stem, team=team_name, pile=Pile(deck, rng))
        frames.append(frame)
    idx = max(0, min(target_index, len(frames) - 1))
    frames[idx].is_target = True
    return frames, frames[idx]


@dataclass
class SimConfig:
    """Everything a matchup needs besides the decks themselves."""
    games: int = 2500
    hand: int = 2
    health: int = 4
    max_rounds: int = 20
    target_a: int = 0
    target_b: int = 0
    intelligent: bool = False  # pick cards vs the opponent profile instead of random
    pool: int = 7              # cards drawn to choose from (game: draw 7, set 2)
    temperature: float = CHOICE_TEMPERATURE  # softmax randomness of action choice
    # Per-team scoring weights (None = module default). Lets each side play a
    # different strategy, e.g. one turtling on defense while the other attacks.
    defense_a: float = None
    concentration_a: float = None
    defense_b: float = None
    concentration_b: float = None


def _apply_profiles(team_a: list, team_b: list, cfg: SimConfig) -> None:
    """In intelligent mode each frame plays against the opposing team's profile,
    using its own team's strategy weights."""
    prof_a = deck_profile([c for f in team_a for c in f.pile.deck])
    prof_b = deck_profile([c for f in team_b for c in f.pile.deck])
    for f in team_a:
        f.opp_profile = prof_b
        f.strategy = (cfg.defense_a, cfg.concentration_a)
    for f in team_b:
        f.opp_profile = prof_a
        f.strategy = (cfg.defense_b, cfg.concentration_b)


def _collect_stats(team_a: list, target_a: Frame, team_b: list, target_b: Frame,
                   cfg: SimConfig, rng: random.Random) -> dict:
    """Play cfg.games between two already-built teams and aggregate the results.

    Returns a stats dict: win counts, win rates, avg rounds-to-kill, target names."""
    wins = {"A": 0, "B": 0, "draw": 0}
    rounds_on_win = {"A": [], "B": []}
    for _ in range(cfg.games):
        winner, rnds = play_game(team_a, team_b, target_a, target_b,
                                 cfg.hand, cfg.health, cfg.max_rounds, rng,
                                 cfg.intelligent, cfg.pool, cfg.temperature)
        wins[winner] += 1
        if winner in rounds_on_win:
            rounds_on_win[winner].append(rnds)

    g = cfg.games or 1
    return {
        "wins": wins,
        "rate": {k: 100.0 * v / g for k, v in wins.items()},
        "avg_rounds": {k: (sum(r) / len(r) if r else None)
                       for k, r in rounds_on_win.items()},
        "target_a": target_a.name,
        "target_b": target_b.name,
        "size": len(team_a),
    }


def run_matchup(deck_a: list, deck_b: list, cards: dict, cfg: SimConfig,
                rng: random.Random) -> dict:
    """Play cfg.games between team A (deck_a paths) and team B (deck_b paths).

    Returns a stats dict: win counts, win rates, avg rounds-to-kill, target names."""
    team_a, target_a = build_team(deck_a, "A", cards, cfg.target_a, rng)
    team_b, target_b = build_team(deck_b, "B", cards, cfg.target_b, rng)
    if cfg.intelligent:
        _apply_profiles(team_a, team_b, cfg)
    return _collect_stats(team_a, target_a, team_b, target_b, cfg, rng)


# --------------------------------------------------------------------------- #
# Sub-command: match  (explicit teams, the original behaviour)
# --------------------------------------------------------------------------- #

def _team_weights(args) -> tuple:
    """(defense_a, conc_a, defense_b, conc_b): per-team overrides fall back to the
    global --defense / --concentration, which fall back to the module defaults."""
    g_def, g_conc = args.defense, args.concentration
    return (
        getattr(args, "defense_a", None) if getattr(args, "defense_a", None) is not None else g_def,
        getattr(args, "concentration_a", None) if getattr(args, "concentration_a", None) is not None else g_conc,
        getattr(args, "defense_b", None) if getattr(args, "defense_b", None) is not None else g_def,
        getattr(args, "concentration_b", None) if getattr(args, "concentration_b", None) is not None else g_conc,
    )


def _mode_label(cfg: SimConfig) -> str:
    """A compact ' [intelligent ...]' banner showing pool and effective weights."""
    def w(d, c):
        d = DEFENSE_WEIGHT if d is None else d
        c = CONCENTRATION_WEIGHT if c is None else c
        return f"def={d:g},conc={c:g}"
    a, b = w(cfg.defense_a, cfg.concentration_a), w(cfg.defense_b, cfg.concentration_b)
    inner = a if a == b else f"A({a}) B({b})"
    return f" [intelligent pool={cfg.pool} {inner}]"


def cmd_match(args) -> None:
    rng = random.Random(args.seed)
    cards = load_cards()
    da, ca, db, cb = _team_weights(args)
    cfg = SimConfig(args.games, args.hand, args.health, args.max_rounds,
                    args.target_a, args.target_b,
                    intelligent=args.intelligent, pool=args.pool, temperature=args.temperature,
                    defense_a=da, concentration_a=ca, defense_b=db, concentration_b=cb)
    stats = run_matchup(args.team_a, args.team_b, cards, cfg, rng)

    print("=" * 64)
    print("mobileSuitGame balance simulation"
          + (_mode_label(cfg) if cfg.intelligent else ""))
    print("=" * 64)
    print(f"Team A: {[Path(d).stem for d in args.team_a]}  (target: {stats['target_a']})")
    print(f"Team B: {[Path(d).stem for d in args.team_b]}  (target: {stats['target_b']})")
    print(f"Games: {args.games}   hand={args.hand}   health={args.health}   "
          f"seed={args.seed}")
    print("-" * 64)
    _print_stat_lines(stats)
    print("=" * 64)


def _print_stat_lines(stats: dict) -> None:
    def line(label, key):
        n = stats["wins"][key]
        avg = stats["avg_rounds"].get(key)
        avg_str = f"{avg:5.1f}" if avg is not None else "  -  "
        print(f"  {label:<26} {n:>7}  ({stats['rate'][key]:5.1f}%)   "
              f"avg rounds to kill: {avg_str}")

    line("Team A wins (B destroyed)", "A")
    line("Team B wins (A destroyed)", "B")
    print(f"  {'Draws (round cap hit)':<26} {stats['wins']['draw']:>7}  "
          f"({stats['rate']['draw']:5.1f}%)")


# --------------------------------------------------------------------------- #
# Sub-command: scale  (same deck-pair at 1v1, 2v2, 3v3 ...)
# --------------------------------------------------------------------------- #

def cmd_scale(args) -> None:
    rng = random.Random(args.seed)
    cards = load_cards()
    da, ca, db, cb = _team_weights(args)
    cfg = SimConfig(args.games, args.hand, args.health, args.max_rounds,
                    intelligent=args.intelligent, pool=args.pool, temperature=args.temperature,
                    defense_a=da, concentration_a=ca, defense_b=db, concentration_b=cb)
    a, b = args.deck_a, args.deck_b

    print("=" * 72)
    print("mobileSuitGame team-size scaling"
          + (_mode_label(cfg) if cfg.intelligent else ""))
    print("=" * 72)
    print(f"Team A deck: {Path(a).stem}     Team B deck: {Path(b).stem}")
    print(f"Games each: {args.games}   hand={args.hand}   health={args.health}   "
          f"seed={args.seed}")
    print("-" * 72)
    print(f"  {'Size':<7}{'A wins':>10}{'B wins':>10}{'draws':>10}"
          f"{'avg rounds':>14}")
    for n in args.sizes:
        stats = run_matchup([a] * n, [b] * n, cards, cfg, rng)
        ar = [v for v in stats["avg_rounds"].values() if v is not None]
        avg = sum(ar) / len(ar) if ar else float("nan")
        print(f"  {f'{n}v{n}':<7}"
              f"{stats['rate']['A']:>9.1f}%{stats['rate']['B']:>9.1f}%"
              f"{stats['rate']['draw']:>9.1f}%{avg:>14.1f}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# Sub-command: tournament  (round-robin over a deck set -> HTML report)
# --------------------------------------------------------------------------- #

# Each grid cell is an independent matchup, so they parallelise cleanly. Workers
# load the card table once (in an initializer) and read the shared cfg from a
# module global rather than pickling either per task. Every cell is seeded from
# its own coordinates, so results are reproducible AND independent of the order
# the pool happens to run them in.
_WORKER_CARDS = None
_WORKER_CFG = None


def _tourney_init(cfg: "SimConfig") -> None:
    global _WORKER_CARDS, _WORKER_CFG
    _WORKER_CARDS = load_cards()
    _WORKER_CFG = cfg


def _tourney_cell(task: tuple) -> tuple:
    n, i, j, a_paths, b_paths, seed = task
    st = run_matchup(a_paths, b_paths, _WORKER_CARDS, _WORKER_CFG,
                     random.Random(seed))
    return (n, i, j, st)


def _run_cells(tasks: list, cfg: "SimConfig", jobs: int) -> list:
    """Run the tournament cells, in a process pool when jobs > 1."""
    if jobs and jobs > 1:
        import multiprocessing as mp
        with mp.Pool(jobs, initializer=_tourney_init, initargs=(cfg,)) as pool:
            return pool.map(_tourney_cell, tasks)
    _tourney_init(cfg)  # serial path: initialise this process and run inline
    return [_tourney_cell(t) for t in tasks]


PROVENANCE_ORDER = ("Real", "Sim", "Weapon6",
                    "Base6w", "Base5w1p", "Base4w1p1i", "Weapon", "Other")


def _provenance_order(provenance: list) -> list:
    """Provenance labels present, in a stable display order."""
    present = set(provenance)
    return [p for p in PROVENANCE_ORDER if p in present] + \
           sorted(p for p in present if p not in PROVENANCE_ORDER)


def _infer_provenance(path: str) -> str:
    """Best-guess provenance for a deck given by explicit path."""
    s = str(path).replace("\\", "/")
    if "/simulation/" in s or s.startswith("simulation/"):
        return "Sim"
    if "/decks/" in s and "/simulation/" not in s:
        return "Real"
    return "Other"


def _gather_tournament_decks(args) -> tuple:
    """Assemble the tournament field as parallel (load-spec, display-name, provenance)
    lists from every requested source, de-duplicated by spec (first wins). Sources:
    explicit --decks / --decks-dir (provenance inferred from path), --real (the game's
    pilot decks), --sim (our balance decks), --weapon-groups (one synthetic deck per
    weapon group)."""
    specs, names, prov = [], [], []
    seen = set()

    def add(spec, name, provenance):
        if spec in seen:
            return
        seen.add(spec)
        specs.append(spec); names.append(name); prov.append(provenance)

    for p in args.decks:
        add(p, Path(p).stem, _infer_provenance(p))
    if args.decks_dir:
        for p in sorted(Path(args.decks_dir).glob("*.csv")):
            add(str(p), p.stem, _infer_provenance(str(p)))
    if getattr(args, "real", False):
        for p in real_deck_paths():
            add(str(p), p.stem, "Real")
    if getattr(args, "sim", False):
        for p in sorted(SIM_DECKS_DIR.glob("*.csv")):
            add(str(p), p.stem, "Sim")
    if getattr(args, "weapon6", False):
        for p in sorted(WEAPON6_DECKS_DIR.glob("*.csv")):
            add(str(p), p.stem, "Weapon6")
    if getattr(args, "base6w", False):
        for p in sorted(BASE6W_DECKS_DIR.glob("*.csv")):
            add(str(p), p.stem, "Base6w")
    if getattr(args, "base5w1p", False):
        for p in sorted(BASE5W1P_DECKS_DIR.glob("*.csv")):
            add(str(p), p.stem, "Base5w1p")
    if getattr(args, "base4w1p1i", False):
        for p in sorted(BASE4W1P1I_DECKS_DIR.glob("*.csv")):
            add(str(p), p.stem, "Base4w1p1i")
    if getattr(args, "weapon_groups", False):
        for g in weapon_groups():
            add(f"weapon:{g}", g, "Weapon")
    return specs, names, prov


def cmd_tournament(args) -> None:
    # Each cell is row-deck (team A) vs column-deck (team B), so the A/B strategy
    # weights apply to rows vs columns respectively. Give them different weights
    # (e.g. --defense-a 0 --defense-b 4) to read attackers-vs-defenders off the grid.
    da, ca, db, cb = _team_weights(args)
    cfg = SimConfig(args.games, args.hand, args.health, args.max_rounds,
                    intelligent=args.intelligent, pool=args.pool, temperature=args.temperature,
                    defense_a=da, concentration_a=ca, defense_b=db, concentration_b=cb)

    deck_paths, names, provenance = _gather_tournament_decks(args)
    if len(deck_paths) < 2:
        raise SystemExit("tournament needs at least 2 decks (via --decks, --decks-dir, "
                         "--real/--sim/--weapon6/--base6w/--base5w1p/--weapon-groups)")
    d = len(deck_paths)

    # Optional --matchups filter: only compute cells between the named provenance
    # pairs (both directions), e.g. "Real:Base6w" -> just real-vs-baseline cells.
    # Cuts the grid down for performance and focuses the report on one comparison.
    allowed = None
    if getattr(args, "matchups", None):
        allowed = set()
        for tok in args.matchups:
            a, _, b = tok.partition(":")
            if not b:
                raise SystemExit(f"--matchups expects PROV_A:PROV_B tokens, got {tok!r}")
            allowed.add((a, b)); allowed.add((b, a))

    def cell_on(i, j):
        return allowed is None or (provenance[i], provenance[j]) in allowed

    base = 0 if args.seed is None else args.seed
    tasks = []
    for n in args.sizes:
        for i, a in enumerate(deck_paths):
            for j, b in enumerate(deck_paths):
                if not cell_on(i, j):
                    continue
                seed = (base * 2654435761 + n * 1000003 + i * 1009 + j) & 0x7FFFFFFF
                tasks.append((n, i, j, [a] * n, [b] * n, seed))
    jobs = args.jobs if args.jobs and args.jobs > 0 else 1
    print(f"Round-robin: {d} decks x sizes {args.sizes}, {args.games} games/cell "
          f"({len(tasks)} cells) on {jobs} worker(s) ...")

    # grids[size][i][j] = stats for row-deck i (team A) vs col-deck j (team B).
    grids = {n: [[None] * d for _ in range(d)] for n in args.sizes}
    for n, i, j, st in _run_cells(tasks, cfg, jobs):
        grids[n][i][j] = st
    print("  done")

    html = render_tournament_html(names, grids, cfg, provenance)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"\nWrote visual report -> {out}")

    # Text ranking per size by mean head-to-head win-ratio (draws excluded), grouped
    # by provenance so real decks and sim/weapon decks are read against each other.
    multi_prov = len(set(provenance)) > 1
    for n in args.sizes:
        grid = grids[n]
        played = {i for i in range(d) if any(grid[i][j] is not None for j in range(d))}
        means = {i: _row_mean(grid, i) for i in played}
        print(f"\nRanking at {n}v{n} (mean win-ratio vs opponents played, draws excluded):")
        for prov in _provenance_order([provenance[i] for i in played]):
            if multi_prov:
                print(f"  [{prov}]")
            scored = sorted(((means[i], names[i]) for i in played
                             if provenance[i] == prov), reverse=True)
            for rate, name in scored:
                print(f"  {'  ' if multi_prov else ''}{rate:5.1f}%  {name}")


# --------------------------------------------------------------------------- #
# Sub-command: cards  (every single card as a 1-card deck vs the chosen decks)
# --------------------------------------------------------------------------- #

def _card_label(card: Card) -> str:
    return f"{card.group}/{card.name}"


def _run_decks(deck_a: list, deck_b: list, cfg: SimConfig, rng: random.Random,
               name_a: str = "A", name_b: str = "B") -> dict:
    """Play cfg.games between two in-memory decks as a 1v1 (each a single frame).
    `deck_a` / `deck_b` are lists of Card. Returns the usual stats dict."""
    frame_a = Frame(name=name_a, team="A", pile=Pile(list(deck_a), rng), is_target=True)
    frame_b = Frame(name=name_b, team="B", pile=Pile(list(deck_b), rng), is_target=True)
    team_a, team_b = [frame_a], [frame_b]
    if cfg.intelligent:
        _apply_profiles(team_a, team_b, cfg)
    return _collect_stats(team_a, frame_a, team_b, frame_b, cfg, rng)


def cmd_cards(args) -> None:
    """Run every defined card, each as a deck of just that one card, against each
    of the chosen decks, and report the card's win rate as a table."""
    rng = random.Random(args.seed)
    cards = load_cards()
    da, ca, db, cb = _team_weights(args)
    cfg = SimConfig(args.games, args.hand, args.health, args.max_rounds,
                    intelligent=args.intelligent, pool=args.pool, temperature=args.temperature,
                    defense_a=da, concentration_a=ca, defense_b=db, concentration_b=cb)

    deck_paths = list(args.decks)
    if args.decks_dir:
        deck_paths += sorted(str(p) for p in Path(args.decks_dir).glob("*.csv"))
    if not deck_paths:
        raise SystemExit("cards needs at least one opponent deck "
                         "(via --decks and/or --decks-dir)")
    deck_names = [Path(p).stem for p in deck_paths]
    opp_decks = [load_deck(p, cards) for p in deck_paths]

    card_list = sorted(cards.values(), key=lambda c: (c.group, c.name))
    if args.attackers_only:
        card_list = [c for c in card_list if c.is_attack]

    total = len(card_list) * len(deck_paths) * cfg.games
    print(f"Card sweep: {len(card_list)} cards x {len(deck_paths)} decks, "
          f"{cfg.games} games/cell ({total} games) ...")

    # rows[i] = (card, [win% vs each deck], mean win%). Each card is a 1v1 game as
    # team A (a deck of just that card) against the chosen deck as team B.
    rows = []
    for c in card_list:
        rates = []
        for opp in opp_decks:
            st = _run_decks([c], opp, cfg, rng, name_a=c.name, name_b="opp")
            rates.append(st["rate"]["A"])
        rows.append((c, rates, sum(rates) / len(rates)))
    rows.sort(key=lambda r: r[2], reverse=True)

    _print_card_table(rows, deck_names, cfg)

    html = render_card_sweep_html(rows, deck_names, cfg)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"\nWrote visual report -> {out}")


def _print_card_table(rows: list, deck_names: list, cfg: SimConfig) -> None:
    """Text table: one row per card, one column per chosen deck (win% of the
    single-card deck), plus a mean column. Rows are sorted strongest-first."""
    label_w = max([len("Card")] + [len(_card_label(c)) for c, _, _ in rows])
    col_w = 8
    header = (f"  {'Card':<{label_w}}"
              + "".join(f"{nm[:col_w - 1]:>{col_w}}" for nm in deck_names)
              + f"{'mean':>{col_w}}")
    print("=" * len(header))
    print("mobileSuitGame card sweep — win% of a deck of just this card"
          + (_mode_label(cfg) if cfg.intelligent else ""))
    print("=" * len(header))
    print(header)
    print("-" * len(header))
    for c, rates, mean in rows:
        cells = "".join(f"{r:>{col_w}.1f}" for r in rates)
        print(f"  {_card_label(c):<{label_w}}{cells}{mean:>{col_w}.1f}")
    print("=" * len(header))


def render_card_sweep_html(rows: list, deck_names: list, cfg: SimConfig) -> str:
    """Self-contained HTML heatmap: rows are cards, columns are the chosen decks,
    each cell the single-card deck's win rate (blue = the card wins), plus a mean
    column. Every cell shows its number so meaning never rides on colour alone."""
    head_cells = "".join(f"<th class='col'><div>{escape(nm)}</div></th>"
                         for nm in deck_names)
    body_rows = []
    for c, rates, mean in rows:
        cells = []
        for nm, r in zip(deck_names, rates):
            rgb = _diverging(r)
            tip = f"{_card_label(c)} (init {c.initiative}) vs {nm}: {r:.1f}% win"
            cells.append(f"<td class='cell' style='background:rgb{rgb};"
                         f"color:{_ink_on(rgb)}' title='{escape(tip)}'>{r:.0f}</td>")
        mrgb = _diverging(mean)
        cells.append(f"<td class='cell avg' style='background:rgb{mrgb};"
                     f"color:{_ink_on(mrgb)}'>{mean:.0f}</td>")
        body_rows.append(f"<tr><th class='row'>{escape(_card_label(c))}</th>"
                         f"{''.join(cells)}</tr>")

    def _w(d, c):
        d = DEFENSE_WEIGHT if d is None else d
        c = CONCENTRATION_WEIGHT if c is None else c
        return f"def={d:g}, conc={c:g}"
    if not cfg.intelligent:
        play = "random play"
    else:
        wa, wb = _w(cfg.defense_a, cfg.concentration_a), _w(cfg.defense_b, cfg.concentration_b)
        play = (f"intelligent play ({wa}), pool {cfg.pool}" if wa == wb
                else f"intelligent play, pool {cfg.pool} &middot; "
                     f"cards played as A [{wa}] &middot; decks played as B [{wb}]")
    subtitle = (f"{len(rows)} cards &middot; {len(deck_names)} decks "
                f"&middot; {cfg.games} games/cell &middot; hand {cfg.hand} "
                f"&middot; {cfg.health} HP/zone &middot; {play}")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mobileSuitGame — card sweep</title>
<style>
  :root {{ --surface:#fcfcfb; --ink:#0b0b0b; --muted:#52514e; --line:#e7e6e2; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --surface:#1a1a19; --ink:#ffffff; --muted:#c3c2b7; --line:#33322f; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:2rem 1.5rem 3rem; background:var(--surface); color:var(--ink);
         font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  h1 {{ font-size:1.35rem; margin:0 0 .25rem; }}
  .sub {{ color:var(--muted); margin:0 0 .5rem; font-size:.9rem; }}
  .scroll {{ overflow-x:auto; }}
  table {{ border-collapse:separate; border-spacing:2px; }}
  th, td {{ padding:0; }}
  thead th.col {{ position:sticky; top:0; }}
  th.col div {{ writing-mode:vertical-rl; transform:rotate(180deg); white-space:nowrap;
               padding:.4rem .1rem; color:var(--muted); font-weight:600; font-size:.8rem; }}
  th.row {{ text-align:right; padding-right:.6rem; color:var(--muted); font-weight:600;
           white-space:nowrap; font-size:.85rem; }}
  td.cell {{ min-width:44px; height:30px; padding:0 4px; text-align:center;
            vertical-align:middle; font-variant-numeric:tabular-nums; font-weight:600;
            border-radius:4px; font-size:.78rem; white-space:nowrap; }}
  td.cell.avg {{ font-weight:800; }}
  .legend {{ display:flex; align-items:center; gap:.6rem; margin:1.25rem 0 .75rem; font-size:.82rem;
            color:var(--muted); flex-wrap:wrap; }}
  .bar {{ width:220px; height:12px; border-radius:6px;
         background:linear-gradient(90deg, rgb(208,59,59), rgb(240,239,236), rgb(42,120,214)); }}
</style></head>
<body>
  <h1>mobileSuitGame — card sweep</h1>
  <p class="sub">{subtitle}</p>
  <div class="legend">
    <span>card loses</span>
    <span class="bar"></span>
    <span>card wins</span>
    <span style="margin-left:.5rem">(win% of a deck of just that card, sorted by mean)</span>
  </div>
  <div class="scroll"><table>
    <thead><tr><th class="corner"></th>{head_cells}
      <th class="col"><div>mean</div></th></tr></thead>
    <tbody>{''.join(body_rows)}</tbody>
  </table></div>
</body></html>
"""


# --------------------------------------------------------------------------- #
# Sub-command: pool  (marginal value of adding each card to a base deck)
# --------------------------------------------------------------------------- #

def cmd_pool(args) -> None:
    """For every card, measure how a base deck does WITH that card added versus
    WITHOUT it, against each of the chosen opponent decks. The per-card delta is
    that card's marginal contribution to the pool."""
    rng = random.Random(args.seed)
    cards = load_cards()
    da, ca, db, cb = _team_weights(args)
    cfg = SimConfig(args.games, args.hand, args.health, args.max_rounds,
                    intelligent=args.intelligent, pool=args.pool, temperature=args.temperature,
                    defense_a=da, concentration_a=ca, defense_b=db, concentration_b=cb)

    deck_paths = list(args.decks)
    if args.decks_dir:
        deck_paths += sorted(str(p) for p in Path(args.decks_dir).glob("*.csv"))
    if not deck_paths:
        raise SystemExit("pool needs at least one opponent deck "
                         "(via --decks and/or --decks-dir)")
    deck_names = [Path(p).stem for p in deck_paths]
    opp_decks = [load_deck(p, cards) for p in deck_paths]
    base_deck = load_deck(args.base, cards)
    base_name = Path(args.base).stem

    card_list = sorted(cards.values(), key=lambda c: (c.group, c.name))
    if args.attackers_only:
        card_list = [c for c in card_list if c.is_attack]

    total = (len(card_list) + 1) * len(deck_paths) * cfg.games
    print(f"Pool test: base '{base_name}' + each of {len(card_list)} cards "
          f"x {len(deck_paths)} decks, {cfg.games} games/cell ({total} games) ...")

    # Baseline: the base deck (no addition) vs each opponent. Computed once.
    baseline = [_run_decks(base_deck, opp, cfg, rng, name_a=base_name)["rate"]["A"]
                for opp in opp_decks]

    # rows[i] = (card, [with-card win% per deck], [delta per deck], mean delta).
    rows = []
    for c in card_list:
        augmented = base_deck + [c]
        withs, deltas = [], []
        for opp, base_rate in zip(opp_decks, baseline):
            wr = _run_decks(augmented, opp, cfg, rng, name_a=base_name)["rate"]["A"]
            withs.append(wr)
            deltas.append(wr - base_rate)
        rows.append((c, withs, deltas, sum(deltas) / len(deltas)))
    rows.sort(key=lambda r: r[3], reverse=True)

    _print_pool_table(base_name, baseline, rows, deck_names, cfg)

    html = render_pool_html(base_name, baseline, rows, deck_names, cfg)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"\nWrote visual report -> {out}")


def _print_pool_table(base_name: str, baseline: list, rows: list,
                      deck_names: list, cfg: SimConfig) -> None:
    """Text table: one row per card showing the win% change (with the card minus
    without) it brings to the base deck against each opponent, plus a mean. A
    leading 'base' line gives the un-augmented win rates for reference."""
    base_label = f"(base) {base_name}"
    label_w = max([len("Card"), len(base_label)]
                  + [len(_card_label(c)) for c, _, _, _ in rows])
    col_w = 8
    header = (f"  {'Card (Δ = with − without)':<{label_w}}"
              + "".join(f"{nm[:col_w - 1]:>{col_w}}" for nm in deck_names)
              + f"{'mean':>{col_w}}")
    print("=" * len(header))
    print("mobileSuitGame pool test — win% change from adding each card to the base deck"
          + (_mode_label(cfg) if cfg.intelligent else ""))
    print("=" * len(header))
    print(header)
    print("-" * len(header))
    base_cells = "".join(f"{r:>{col_w}.1f}" for r in baseline)
    base_mean = sum(baseline) / len(baseline)
    print(f"  {base_label:<{label_w}}{base_cells}{base_mean:>{col_w}.1f}")
    print("-" * len(header))
    for c, _withs, deltas, md in rows:
        cells = "".join(f"{d:>+{col_w}.1f}" for d in deltas)
        print(f"  {_card_label(c):<{label_w}}{cells}{md:>+{col_w}.1f}")
    print("=" * len(header))


def render_pool_html(base_name: str, baseline: list, rows: list,
                     deck_names: list, cfg: SimConfig) -> str:
    """Self-contained HTML heatmap: rows are cards, columns the chosen decks, each
    cell the win% change (blue = the card helps the base deck, red = it hurts) plus
    a mean column. A muted top row shows the base deck's own win rates."""
    span = max([5.0] + [abs(d) for _c, _w, ds, _m in rows for d in ds]
               + [abs(m) for _c, _w, _ds, m in rows])

    head_cells = "".join(f"<th class='col'><div>{escape(nm)}</div></th>"
                         for nm in deck_names)

    base_mean = sum(baseline) / len(baseline)
    base_cells = "".join(f"<td class='cell base'>{r:.0f}</td>" for r in baseline)
    base_cells += f"<td class='cell base'>{base_mean:.0f}</td>"
    base_row = (f"<tr><th class='row'>(base) {escape(base_name)}</th>{base_cells}</tr>")

    body_rows = [base_row]
    for c, withs, deltas, md in rows:
        cells = []
        for nm, wr, d in zip(deck_names, withs, deltas):
            rgb = _diverging_signed(d, span)
            tip = (f"{_card_label(c)} added to {base_name} vs {nm}: "
                   f"{wr:.1f}% win ({d:+.1f} vs base)")
            cells.append(f"<td class='cell' style='background:rgb{rgb};"
                         f"color:{_ink_on(rgb)}' title='{escape(tip)}'>{d:+.0f}</td>")
        mrgb = _diverging_signed(md, span)
        cells.append(f"<td class='cell avg' style='background:rgb{mrgb};"
                     f"color:{_ink_on(mrgb)}'>{md:+.0f}</td>")
        body_rows.append(f"<tr><th class='row'>{escape(_card_label(c))}</th>"
                         f"{''.join(cells)}</tr>")

    play = "random play" if not cfg.intelligent else f"intelligent play, pool {cfg.pool}"
    subtitle = (f"base deck: {escape(base_name)} &middot; {len(rows)} candidate cards "
                f"&middot; {len(deck_names)} decks &middot; {cfg.games} games/cell "
                f"&middot; hand {cfg.hand} &middot; {cfg.health} HP/zone &middot; {play}")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mobileSuitGame — pool test</title>
<style>
  :root {{ --surface:#fcfcfb; --ink:#0b0b0b; --muted:#52514e; --line:#e7e6e2; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --surface:#1a1a19; --ink:#ffffff; --muted:#c3c2b7; --line:#33322f; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:2rem 1.5rem 3rem; background:var(--surface); color:var(--ink);
         font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  h1 {{ font-size:1.35rem; margin:0 0 .25rem; }}
  .sub {{ color:var(--muted); margin:0 0 .5rem; font-size:.9rem; }}
  .scroll {{ overflow-x:auto; }}
  table {{ border-collapse:separate; border-spacing:2px; }}
  th, td {{ padding:0; }}
  thead th.col {{ position:sticky; top:0; }}
  th.col div {{ writing-mode:vertical-rl; transform:rotate(180deg); white-space:nowrap;
               padding:.4rem .1rem; color:var(--muted); font-weight:600; font-size:.8rem; }}
  th.row {{ text-align:right; padding-right:.6rem; color:var(--muted); font-weight:600;
           white-space:nowrap; font-size:.85rem; }}
  td.cell {{ min-width:44px; height:30px; padding:0 4px; text-align:center;
            vertical-align:middle; font-variant-numeric:tabular-nums; font-weight:600;
            border-radius:4px; font-size:.78rem; white-space:nowrap; }}
  td.cell.avg {{ font-weight:800; }}
  td.cell.base {{ background:var(--line); color:var(--muted); font-weight:700; }}
  .legend {{ display:flex; align-items:center; gap:.6rem; margin:1.25rem 0 .75rem; font-size:.82rem;
            color:var(--muted); flex-wrap:wrap; }}
  .bar {{ width:220px; height:12px; border-radius:6px;
         background:linear-gradient(90deg, rgb(208,59,59), rgb(240,239,236), rgb(42,120,214)); }}
</style></head>
<body>
  <h1>mobileSuitGame — pool test</h1>
  <p class="sub">{subtitle}</p>
  <div class="legend">
    <span>−{span:.0f}% (card hurts the deck)</span>
    <span class="bar"></span>
    <span>+{span:.0f}% (card helps the deck)</span>
    <span style="margin-left:.5rem">(win% change vs the base deck, sorted by mean)</span>
  </div>
  <div class="scroll"><table>
    <thead><tr><th class="corner"></th>{head_cells}
      <th class="col"><div>mean</div></th></tr></thead>
    <tbody>{''.join(body_rows)}</tbody>
  </table></div>
</body></html>
"""


def _diverging(pct: float) -> tuple:
    """Diverging blue<->red fill for a win%: 50% neutral gray, 100% blue (row
    deck winning), 0% red (row deck losing). Returns (r, g, b)."""
    red, gray, blue = (0xD0, 0x3B, 0x3B), (0xF0, 0xEF, 0xEC), (0x2A, 0x78, 0xD6)
    if pct >= 50:
        t, lo, hi = (pct - 50) / 50, gray, blue
    else:
        t, lo, hi = (50 - pct) / 50, gray, red
    return tuple(round(lo[k] + (hi[k] - lo[k]) * t) for k in range(3))


def _diverging_signed(value: float, span: float) -> tuple:
    """Diverging fill centred at 0: +span blue (helps), -span red (hurts), 0 gray.
    `span` sets the saturation scale so the biggest swing reads as full colour."""
    red, gray, blue = (0xD0, 0x3B, 0x3B), (0xF0, 0xEF, 0xEC), (0x2A, 0x78, 0xD6)
    t = max(-1.0, min(1.0, value / span)) if span else 0.0
    lo, hi, tt = (gray, blue, t) if t >= 0 else (gray, red, -t)
    return tuple(round(lo[k] + (hi[k] - lo[k]) * tt) for k in range(3))


def _ink_on(rgb: tuple) -> str:
    """Pick black or white text for contrast against a background rgb."""
    r, g, b = (c / 255 for c in rgb)
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#0b0b0b" if lum > 0.6 else "#ffffff"


def _win_ratio(st: dict) -> float:
    """Head-to-head ratio row-wins / (row-wins + col-wins), as a 0-100 percent,
    ignoring draws. 50 when the two are equal OR every game drew."""
    wa, wb = st["wins"]["A"], st["wins"]["B"]
    return 100.0 * wa / (wa + wb) if (wa + wb) else 50.0


def _row_mean(grid: list, i: int) -> float:
    """Deck i's mean win-ratio over the opponents it actually PLAYED (cells left None
    by a --matchups filter are skipped). 0 if it played nothing."""
    vals = [_win_ratio(grid[i][j]) for j in range(len(grid)) if grid[i][j] is not None]
    return sum(vals) / len(vals) if vals else 0.0


def _render_heatmap(names: list, grid: list, n: int) -> str:
    """One <section> with the heatmap for team size n. Each cell shows the row
    deck's win count over the column deck's; colour is the win ratio (draws
    excluded) so a decisive 50/50 and an all-draws cell read differently."""
    d = len(names)
    row_avg = [_row_mean(grid, i) for i in range(d)]

    head_cells = "".join(f"<th class='col'><div>{escape(nm)}</div></th>" for nm in names)
    body_rows = []
    for i, nm in enumerate(names):
        cells = []
        for j in range(d):
            st = grid[i][j]
            if st is None:  # cell not played (a --matchups filter skipped it)
                cells.append("<td class='cell skip' title='not played'></td>")
                continue
            wa, wb, dr = st["wins"]["A"], st["wins"]["B"], st["wins"]["draw"]
            rgb = _diverging(_win_ratio(st))
            ar = st["avg_rounds"]["A"]
            tip = (f"{names[i]} (A) vs {names[j]} (B) @ {n}v{n}\n"
                   f"A wins {wa} ({st['rate']['A']:.1f}%)  |  B wins {wb} "
                   f"({st['rate']['B']:.1f}%)  |  draws {dr} ({st['rate']['draw']:.1f}%)"
                   + (f"\navg rounds to kill: {ar:.1f}" if ar is not None else ""))
            diag = " diag" if i == j else ""
            cells.append(f"<td class='cell{diag}' style='background:rgb{rgb};"
                         f"color:{_ink_on(rgb)}' title='{escape(tip)}'>"
                         f"<b>{wa}</b><span class='sl'>/</span>{wb}</td>")
        avg_rgb = _diverging(row_avg[i])
        cells.append(f"<td class='cell avg' style='background:rgb{avg_rgb};"
                     f"color:{_ink_on(avg_rgb)}'>{row_avg[i]:.0f}</td>")
        body_rows.append(f"<tr><th class='row'>{escape(nm)}</th>{''.join(cells)}</tr>")

    return f"""<section>
    <h2>{n}v{n}</h2>
    <div class="scroll"><table>
      <thead><tr><th class="corner"></th>{head_cells}
        <th class="col avghead"><div>row avg</div></th></tr></thead>
      <tbody>{''.join(body_rows)}</tbody>
    </table></div>
  </section>"""


def _render_summary(names: list, grid: list, n: int, provenance: list = None,
                    top: int = 5) -> str:
    """A leaderboard section for team size n: decks by mean head-to-head win-ratio,
    each annotated with the matchups that trouble it most (the opponents it loses to,
    or -- if it loses to none -- its closest game). When decks span several
    provenances (real game decks vs sim/weapon decks) it renders one ranked block per
    provenance so the groups can be read against each other; otherwise a single Top-N."""
    d = len(names)
    if provenance is None:
        provenance = ["Sim"] * d
    means = {i: _row_mean(grid, i) for i in range(d)}
    opp_of = {i: sorted(((_win_ratio(grid[i][j]), names[j]) for j in range(d)
                         if j != i and grid[i][j] is not None), key=lambda x: x[0])
              for i in range(d)}
    played = {i for i in range(d) if any(grid[i][j] is not None for j in range(d))}

    def chip(ratio, label, cls="mc"):
        rgb = _diverging(ratio)
        return (f"<span class='chip {cls}' style='background:rgb{rgb};"
                f"color:{_ink_on(rgb)}'>{label}</span>")

    def row(rank, i):
        opp = opp_of[i]
        losing = [(r, o) for r, o in opp if r < 50][:4]
        if losing:
            weak = ("<span class='wl'>loses to</span>"
                    + "".join(chip(r, f"{escape(o)} <b>{r:.0f}%</b>") for r, o in losing))
        elif opp:
            r0, o0 = opp[0]
            weak = ("<span class='wl good'>no losing matchup</span>"
                    + chip(r0, f"closest: {escape(o0)} <b>{r0:.0f}%</b>"))
        else:
            weak = ""
        return (f"<li class='drow'><span class='rank'>{rank}</span>"
                f"<span class='dn'>{escape(names[i])}</span>"
                + chip(means[i], f"{means[i]:.0f}%", "mean")
                + f"<span class='weak'>{weak}</span></li>")

    groups = _provenance_order([provenance[i] for i in played])
    if len(groups) <= 1:
        order = sorted(played, key=lambda i: means[i], reverse=True)[:min(top, len(played))]
        body = f"<ol class='ranklist'>{''.join(row(r, i) for r, i in enumerate(order, 1))}</ol>"
        intro = (f"Top {len(order)} decks by mean head-to-head win-ratio (draws "
                 "excluded).")
    else:
        blocks = []
        for prov in groups:
            idxs = sorted((i for i in played if provenance[i] == prov),
                          key=lambda i: means[i], reverse=True)
            if not idxs:
                continue
            gmean = sum(means[i] for i in idxs) / len(idxs)
            lst = "".join(row(r, i) for r, i in enumerate(idxs, 1))
            blocks.append(
                f"<div class='pgroup'><h3>{escape(prov)} decks "
                f"<span class='gmean'>· group avg {gmean:.0f}%</span></h3>"
                f"<ol class='ranklist'>{lst}</ol></div>")
        body = "".join(blocks)
        intro = ("Decks grouped by provenance, each ranked by mean head-to-head "
                 "win-ratio vs the WHOLE field (draws excluded) — so a group's numbers "
                 "read directly against the others'.")
        if "Real" in groups:
            intro += (" <em>Caveat:</em> real (pilot) decks include frame/pilot "
                      "ability cards the sim doesn't model, so they draw some dead "
                      "cards and read a bit low against the pure-combat sim decks; "
                      "their ranking <em>relative to each other</em> is the fair read.")
    return f"""<section class="summary">
    <h2>Summary — {n}v{n}</h2>
    <p class="note">{intro} Each chip is a tough matchup — the deck's win% as
    team&nbsp;A against that opponent; anything under 50% (red) is a loss. A deck with
    <em>no losing matchup</em> beats the whole field and is worth a second look.</p>
    {body}
  </section>"""


def render_tournament_html(names: list, grids: dict, cfg: SimConfig,
                           provenance: list = None) -> str:
    """Self-contained HTML with a leaderboard summary and one win-rate heatmap per
    team size. Cell (i, j) is deck i's win rate as team A against deck j as team B;
    every cell shows its number, so meaning never rides on colour alone."""
    summaries = "\n".join(_render_summary(names, grids[n], n, provenance)
                          for n in sorted(grids))
    sections = "\n".join(_render_heatmap(names, grids[n], n) for n in sorted(grids))

    def _w(d, c):
        d = DEFENSE_WEIGHT if d is None else d
        c = CONCENTRATION_WEIGHT if c is None else c
        return f"def={d:g}, conc={c:g}"
    if not cfg.intelligent:
        play = "random play"
        asym_note = ""
    else:
        wa, wb = _w(cfg.defense_a, cfg.concentration_a), _w(cfg.defense_b, cfg.concentration_b)
        if wa == wb:
            play = f"intelligent play ({wa}), pool {cfg.pool}"
            asym_note = ""
        else:
            play = (f"intelligent play, pool {cfg.pool} &middot; "
                    f"rows played as A [{wa}] &middot; columns played as B [{wb}]")
            asym_note = (" Because the two sides use different strategies, the grid is "
                         "<strong>not symmetric</strong> — cell (i,j) and (j,i) are different "
                         "matchups, so both triangles are informative.")
    subtitle = (f"{len(names)} decks &middot; sizes {', '.join(f'{n}v{n}' for n in sorted(grids))} "
                f"&middot; {cfg.games} games/cell &middot; hand {cfg.hand} "
                f"&middot; {cfg.health} HP/zone &middot; {play}")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mobileSuitGame — deck tournament</title>
<style>
  :root {{ --surface:#fcfcfb; --ink:#0b0b0b; --muted:#52514e; --line:#e7e6e2; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --surface:#1a1a19; --ink:#ffffff; --muted:#c3c2b7; --line:#33322f; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:2rem 1.5rem 3rem; background:var(--surface); color:var(--ink);
         font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  h1 {{ font-size:1.35rem; margin:0 0 .25rem; }}
  h2 {{ font-size:1rem; margin:2rem 0 .75rem; color:var(--muted); }}
  .sub {{ color:var(--muted); margin:0 0 .5rem; font-size:.9rem; }}
  .scroll {{ overflow-x:auto; }}
  table {{ border-collapse:separate; border-spacing:2px; }}
  th, td {{ padding:0; }}
  th.col div {{ writing-mode:vertical-rl; transform:rotate(180deg); white-space:nowrap;
               padding:.4rem .1rem; color:var(--muted); font-weight:600; font-size:.8rem; }}
  th.row {{ text-align:right; padding-right:.6rem; color:var(--muted); font-weight:600;
           white-space:nowrap; font-size:.85rem; }}
  td.cell {{ min-width:58px; height:38px; padding:0 4px; text-align:center;
            vertical-align:middle; font-variant-numeric:tabular-nums; font-weight:500;
            border-radius:4px; font-size:.78rem; white-space:nowrap; }}
  td.cell b {{ font-weight:800; }}
  td.cell .sl {{ opacity:.5; margin:0 1px; font-weight:400; }}
  td.cell.diag {{ outline:2px solid var(--surface); outline-offset:-2px; opacity:.85; }}
  td.cell.skip {{ background:repeating-linear-gradient(45deg,var(--line),var(--line) 4px,
                 transparent 4px,transparent 8px); opacity:.35; }}
  td.cell.avg {{ font-weight:800; min-width:44px; }}
  th.avghead div {{ color:var(--ink); }}
  .legend {{ display:flex; align-items:center; gap:.6rem; margin:1.25rem 0 .5rem; font-size:.82rem;
            color:var(--muted); flex-wrap:wrap; }}
  .bar {{ width:220px; height:12px; border-radius:6px;
         background:linear-gradient(90deg, rgb(208,59,59), rgb(240,239,236), rgb(42,120,214)); }}
  .note {{ margin-top:.5rem; color:var(--muted); font-size:.82rem; max-width:56ch; }}
  .summary {{ margin:1.75rem 0 .5rem; }}
  .ranklist {{ list-style:none; padding:0; margin:.6rem 0 0;
              display:flex; flex-direction:column; gap:.4rem; }}
  .drow {{ display:flex; align-items:center; gap:.5rem; flex-wrap:wrap;
          padding:.45rem .6rem; border:1px solid var(--line); border-radius:9px; }}
  .drow .rank {{ font-weight:800; color:var(--muted); min-width:1.4em; text-align:right; }}
  .drow .dn {{ font-weight:700; min-width:11rem; }}
  .chip {{ display:inline-block; padding:.08rem .5rem; border-radius:999px;
          font-size:.78rem; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  .chip.mean {{ font-weight:800; min-width:2.9rem; text-align:center; }}
  .weak {{ display:flex; align-items:center; gap:.35rem; flex-wrap:wrap; }}
  .weak .wl {{ color:var(--muted); font-size:.78rem; }}
  .weak .wl.good {{ color:#2a78d6; font-weight:700; }}
  .pgroup {{ margin:.9rem 0 0; }}
  .pgroup h3 {{ font-size:.9rem; margin:.3rem 0 .35rem; }}
  .pgroup h3 .gmean {{ color:var(--muted); font-weight:600; font-size:.82rem; }}
</style></head>
<body>
  <h1>mobileSuitGame — deck tournament</h1>
  <p class="sub">{subtitle}</p>
  <div class="legend">
    <span>row deck loses</span>
    <span class="bar"></span>
    <span>row deck wins</span>
    <span style="margin-left:.5rem">(head-to-head ratio, draws excluded)</span>
  </div>
  <p class="note">Each cell shows <strong><b>row&nbsp;wins</b> / column&nbsp;wins</strong>
  — the row deck (as team&nbsp;A) against the column deck (as team&nbsp;B). The colour
  is the ratio between those two, <em>ignoring draws</em>, so a genuine 50/50 fight
  (gray) is distinct from a cell that mostly drew (the two counts are both small).
  The diagonal is a deck against itself; <em>row&nbsp;avg</em> is that deck's mean
  win-ratio across all opponents — a rough power ranking. Hover any cell for the
  exact win/draw split.{asym_note}</p>
  {summaries}
  {sections}
</body></html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p, default_games=200):
        p.add_argument("--games", type=int, default=default_games,
                       help="games/matchup (default is quick: ~50-200 gives a good "
                            "directional read at a few %% variance; raise to ~2500 "
                            "for a ~1%% publish-quality number)")
        p.add_argument("--hand", type=int, default=2,
                       help="actions chosen per frame per turn")
        p.add_argument("--health", type=int, default=4, help="HP per zone")
        p.add_argument("--max-rounds", type=int, default=20,
                       help="round cap before a game is called a draw (a real game "
                            "resolves in a handful of rounds; 20 is a safe ceiling)")
        p.add_argument("--seed", type=int, default=None,
                       help="RNG seed for reproducibility")
        p.add_argument("--intelligent", action="store_true",
                       help="pick the best actions vs the opponent's deck profile "
                            "instead of playing random cards")
        p.add_argument("--pool", type=int, default=7,
                       help="cards seen to choose actions from in intelligent mode "
                            "(default 7 = the game's 'draw 7, set 2 face down'; capped "
                            "at deck size, so a big value = the whole deck every turn)")
        p.add_argument("--temperature", type=float, default=CHOICE_TEMPERATURE,
                       help="softmax randomness of intelligent action choice "
                            f"(default {CHOICE_TEMPERATURE}; 0 = deterministic argmax, "
                            "higher = more mixed/less exploitable play)")
        p.add_argument("--defense", type=float, default=None,
                       help="intelligent defense weight for BOTH teams "
                            f"(default {DEFENSE_WEIGHT})")
        p.add_argument("--concentration", type=float, default=None,
                       help="intelligent concentration weight for BOTH teams "
                            f"(default {CONCENTRATION_WEIGHT})")

    def add_per_team_strategy(p):
        # Per-team overrides so each side can play a different strategy.
        p.add_argument("--defense-a", type=float, default=None,
                       help="override defense weight for team A only")
        p.add_argument("--defense-b", type=float, default=None,
                       help="override defense weight for team B only")
        p.add_argument("--concentration-a", type=float, default=None,
                       help="override concentration weight for team A only")
        p.add_argument("--concentration-b", type=float, default=None,
                       help="override concentration weight for team B only")

    m = sub.add_parser("match", help="one explicit matchup (team A vs team B)")
    m.add_argument("--team-a", nargs="+", required=True, help="deck CSV(s) for team A")
    m.add_argument("--team-b", nargs="+", required=True, help="deck CSV(s) for team B")
    m.add_argument("--target-a", type=int, default=0,
                   help="index of team A's focus-fired frame (default 0)")
    m.add_argument("--target-b", type=int, default=0,
                   help="index of team B's focus-fired frame (default 0)")
    add_common(m)
    add_per_team_strategy(m)
    m.set_defaults(func=cmd_match)

    s = sub.add_parser("scale", help="same deck-pair at 1v1, 2v2, 3v3 ...")
    s.add_argument("--deck-a", required=True, help="deck CSV for every frame on team A")
    s.add_argument("--deck-b", required=True, help="deck CSV for every frame on team B")
    s.add_argument("--sizes", type=int, nargs="+", default=[1, 2, 3],
                   help="team sizes to test (default 1 2 3)")
    add_common(s)
    add_per_team_strategy(s)
    s.set_defaults(func=cmd_scale)

    t = sub.add_parser("tournament", help="round-robin over a deck set -> HTML report")
    t.add_argument("--decks", nargs="*", default=[], help="deck CSVs to include")
    t.add_argument("--decks-dir", help="also include every *.csv in this folder")
    t.add_argument("--real", action="store_true",
                   help="include the REAL game decks (decks/deck_*.csv, one per pilot)")
    t.add_argument("--sim", action="store_true",
                   help="include the SIM balance decks (simulation/decks/sim/*.csv)")
    t.add_argument("--weapon6", action="store_true",
                   help="include the 6-weapon-group decks (simulation/decks/weapon6/*.csv)")
    t.add_argument("--base6w", action="store_true",
                   help="include the random 6-distinct-weapon baseline decks "
                        "(simulation/decks/base6w/*.csv)")
    t.add_argument("--base5w1p", action="store_true",
                   help="include the random 5-weapon + 1-pilot baseline decks "
                        "(simulation/decks/base5w1p/*.csv) -- the dead-card test")
    t.add_argument("--base4w1p1i", action="store_true",
                   help="include the 4-weapon + 1-pilot + 1-inert(Booster) baseline "
                        "decks (simulation/decks/base4w1p1i/*.csv) -- real-deck shape")
    t.add_argument("--weapon-groups", action="store_true",
                   help="include one synthetic deck per weapon group (all its cards; "
                        "no CSV written) to pit each weapon against the field")
    t.add_argument("--matchups", nargs="+", metavar="PROV_A:PROV_B",
                   help="only play these provenance pairs (both directions), e.g. "
                        "Real:Base6w Real:Base5w1p -- skips all other cells for speed")
    t.add_argument("--sizes", type=int, nargs="+", default=[1, 2, 3],
                   help="team sizes, one heatmap each (default 1 2 3)")
    t.add_argument("--output", default="build/tournament.html", help="HTML report path")
    t.add_argument("--jobs", type=int, default=(os.cpu_count() or 1),
                   help="parallel worker processes for the grid cells "
                        "(default = CPU count; 1 disables multiprocessing)")
    add_common(t, default_games=50)  # d*d cells; 50 is enough for a directional grid
    add_per_team_strategy(t)  # rows play the A-strategy, columns the B-strategy
    t.set_defaults(func=cmd_tournament)

    c = sub.add_parser("cards",
                       help="every card as a deck of just that card vs the chosen decks -> table")
    c.add_argument("--decks", nargs="*", default=[],
                   help="opponent deck CSV(s) to test every card against")
    c.add_argument("--decks-dir",
                   help="also include every *.csv in this folder as an opponent deck")
    c.add_argument("--attackers-only", action="store_true",
                   help="skip cards with no attack (a block-only deck can never win)")
    c.add_argument("--output", default="build/card_sweep.html", help="HTML report path")
    add_common(c, default_games=50)  # cards x decks x games gets big; keep games modest
    add_per_team_strategy(c)  # cards play the A-strategy, decks the B-strategy
    c.set_defaults(func=cmd_cards)

    p = sub.add_parser("pool",
                       help="marginal win%% each card adds to a base deck vs the chosen decks -> table")
    p.add_argument("--base", required=True,
                   help="base deck CSV; every card is tried added to this pool")
    p.add_argument("--decks", nargs="*", default=[],
                   help="opponent deck CSV(s) to test the base deck against")
    p.add_argument("--decks-dir",
                   help="also include every *.csv in this folder as an opponent deck")
    p.add_argument("--attackers-only", action="store_true",
                   help="only try adding cards that have an attack")
    p.add_argument("--output", default="build/card_pool.html", help="HTML report path")
    add_common(p, default_games=50)  # cards x decks x games gets big; keep games modest
    add_per_team_strategy(p)  # base deck plays the A-strategy, opponents the B-strategy
    p.set_defaults(func=cmd_pool)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

"""Joint Deck + Policy Genetic Algorithm for 4-frame NetFrame tournaments.

Evolves complete 4-frame squads jointly:
  - 4 legal frame decks generated from scratch (`cards` + 7-card `opening_hand`),
  - 4 per-frame policies (`role` + 20 continuous `FRAME_GENOME_KEYS` weights),
  - 1 team policy (`focus_fire`, `planning`, `role_synergy`).

Every generation plays all `P * (P - 1)` ordered squad-vs-squad pairings by
default (`cycle_gens=1`, so every pair of squads plays twice each generation —
once in each seat on the same battlefield), plus `anchor_games_per_anchor`
(default `4`) games per squad against **each** of the 3 fixed human-made anchor
squads (covering all 4 terrain/objective mixes `control`, `siege`, `assault`,
`strike` with 2 games as seat 0 and 2 as seat 1).

Usage::

    python -m playtest.ai.ga --generations 20 --pop-size 12 --frames 4 --workers 14
"""

from __future__ import annotations

import argparse
import atexit
import copy
import difflib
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
    DEFAULT_RULESET,
    GameConfig,
    RulesetSpec,
    apply_command,
    catalogue_json,
    is_over,
    load_cards,
    load_frames,
    load_ruleset,
    load_ruleset_data,
    new_game,
    scores,
    validate_deck,
    validate_opening_hand,
    view_for,
)
from ..engine import cards as cardlib
from ..engine.types import Card, FrameSpec
from .agent import Agent
from .arena import MAX_DECISIONS, OBJECTIVE_MIXES
from .params import AIParams, DEFAULT_PRESET, PARAM_BOUNDS, clamp_param
from .policy import (
    DEFAULT_LEARNED_PATH,
    FRAME_GENOME_KEYS,
    ROLE_ORDER,
    TEAM_GENOME_KEYS,
    FramePolicy,
    LearnedPolicyStore,
    PolicyBundle,
    TeamPolicy,
    load_learned_policies,
    save_learned_policies,
)

# --------------------------------------------------------------------------
# Legal card pools & scratch deck construction / mutation
# --------------------------------------------------------------------------


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _frame_forbids_ranged(spec: FrameSpec) -> bool:
    low = (spec.ability_text or "").lower()
    return "ranged weapons" in low and (
        "can't" in low or "cannot" in low or "cant" in low
    )


def _card_allowed_for_frame(card: Card, spec: FrameSpec) -> bool:
    if card.faction and card.faction != spec.faction:
        return False
    if _frame_forbids_ranged(spec) and card.card_type in ("weapon", "drone") and card.is_ranged:
        return False
    lock = cardlib._frame_lock(card)
    if lock and _normalise(lock) != _normalise(spec.name):
        ratio = difflib.SequenceMatcher(
            None, _normalise(lock), _normalise(spec.name)
        ).ratio()
        if ratio < 0.85:
            return False
    return True


@dataclass(frozen=True)
class FrameCardPools:
    """Every legal card choice available to one `FrameSpec`."""

    spec: FrameSpec
    pilots_by_group: Mapping[str, tuple[Card, ...]]
    weapons_by_group: Mapping[str, tuple[Card, ...]]
    boosters: tuple[Card, ...]
    frame_cards: tuple[Card, ...]
    basics: tuple[Card, ...]


def build_frame_pools(
    frames: Mapping[str, FrameSpec], catalogue: Mapping[str, Card]
) -> dict[str, FrameCardPools]:
    pools: dict[str, FrameCardPools] = {}
    for name, spec in frames.items():
        pilots: dict[str, list[Card]] = {}
        weapons: dict[str, list[Card]] = {}
        boosters: list[Card] = []
        frame_cards: list[Card] = []
        basics: list[Card] = []
        for card in sorted(catalogue.values(), key=lambda c: c.key):
            if not _card_allowed_for_frame(card, spec):
                continue
            if card.card_type == "pilot":
                pilots.setdefault(card.group, []).append(card)
            elif card.card_type in ("weapon", "drone"):
                weapons.setdefault(card.group, []).append(card)
            elif card.card_type == "booster":
                boosters.append(card)
            elif card.card_type == "frame":
                frame_cards.append(card)
            elif card.card_type == "basic":
                basics.append(card)
        pools[name] = FrameCardPools(
            spec=spec,
            pilots_by_group={g: tuple(v) for g, v in sorted(pilots.items())},
            weapons_by_group={g: tuple(v) for g, v in sorted(weapons.items())},
            boosters=tuple(boosters),
            frame_cards=tuple(frame_cards),
            basics=tuple(basics),
        )
    return pools


def repair_opening_hand(
    cards: Sequence[str],
    hand: Sequence[str],
    rng: random.Random,
    *,
    expected_size: int = cardlib.OPENING_HAND_SIZE,
) -> list[str]:
    """Ensure `hand` is a legal subset of `cards` with exact opening-hand size."""
    target = min(expected_size, len(cards))
    deck_counts = Counter(cards)
    kept: list[str] = []
    used: Counter[str] = Counter()
    for key in hand:
        if used[key] < deck_counts.get(key, 0) and len(kept) < target:
            kept.append(key)
            used[key] += 1
    if len(kept) < target:
        remaining: list[str] = []
        for key, count in deck_counts.items():
            left = count - used.get(key, 0)
            if left > 0:
                remaining.extend([key] * left)
        rng.shuffle(remaining)
        kept.extend(remaining[: target - len(kept)])
    return kept


def repair_deck(
    raw_keys: Sequence[str],
    pools: FrameCardPools,
    catalogue: Mapping[str, Card],
    rng: random.Random,
) -> list[str]:
    """Repair any deck list into a 100% legal deck for `pools.spec`."""
    spec = pools.spec
    allowed_keys = (
        {c.key for group in pools.pilots_by_group.values() for c in group}
        | {c.key for group in pools.weapons_by_group.values() for c in group}
        | {c.key for c in pools.boosters}
        | {c.key for c in pools.frame_cards}
        | {c.key for c in pools.basics}
    )

    pilots: list[Card] = []
    weapons: list[Card] = []
    boosters: list[Card] = []
    frame_cards: list[Card] = []
    basics: list[Card] = []

    for key in raw_keys:
        if key not in allowed_keys or key not in catalogue:
            continue
        card = catalogue[key]
        if card.card_type == "pilot":
            pilots.append(card)
        elif card.card_type in ("weapon", "drone"):
            weapons.append(card)
        elif card.card_type == "booster":
            boosters.append(card)
        elif card.card_type == "frame":
            frame_cards.append(card)
        elif card.card_type == "basic":
            basics.append(card)

    # 1. Pilots: single pilot group, no duplicates, <= MAX_PILOT_CARDS.
    if pilots:
        group_counts = Counter(c.group for c in pilots)
        chosen_pg = max(group_counts, key=lambda g: (group_counts[g], rng.random()))
        seen_p: set[str] = set()
        clean_p: list[Card] = []
        for c in pilots:
            if c.group == chosen_pg and c.key not in seen_p:
                seen_p.add(c.key)
                clean_p.append(c)
        pilots = clean_p[: cardlib.MAX_PILOT_CARDS]

    # 2. Boosters: <= spec.booster_slots.
    if len(boosters) > spec.booster_slots:
        rng.shuffle(boosters)
        boosters = boosters[: spec.booster_slots]

    # 3. Frame cards: no duplicates.
    seen_f: set[str] = set()
    clean_f: list[Card] = []
    for c in frame_cards:
        if c.key not in seen_f:
            seen_f.add(c.key)
            clean_f.append(c)
    frame_cards = clean_f

    # 4. Weapon/drone slots: sum(max copies per group) <= spec.weapon_slots.
    while sum(cardlib.weapon_slots_used(weapons).values()) > spec.weapon_slots:
        slots = cardlib.weapon_slots_used(weapons)
        # Drop either a duplicated copy from a 2+ slot group, or a whole group.
        multi = [g for g, n in slots.items() if n > 1]
        if multi and rng.random() < 0.6:
            g = rng.choice(multi)
            cap = slots[g] - 1
            kept_w: list[Card] = []
            seen_w: Counter[str] = Counter()
            for c in weapons:
                if c.group != g:
                    kept_w.append(c)
                elif seen_w[c.key] < cap:
                    seen_w[c.key] += 1
                    kept_w.append(c)
            weapons = kept_w
        else:
            drop_g = rng.choice(list(slots))
            weapons = [c for c in weapons if c.group != drop_g]

    combined = pilots + weapons + boosters + frame_cards + basics

    # 5. Trim if over exact deck size (drop basics first, then weapon extras, etc.).
    if len(combined) > spec.deck_size:
        excess = len(combined) - spec.deck_size
        for bucket in (basics, weapons, boosters, frame_cards, pilots):
            if excess <= 0:
                break
            rng.shuffle(bucket)
            drop = min(excess, len(bucket))
            del bucket[:drop]
            excess -= drop
        combined = pilots + weapons + boosters + frame_cards + basics

    # 6. Pad if under exact deck size: prefer high-value faction cards (missing
    #    pilots from the equipped pilot group, boosters up to slot cap, faction
    #    frame cards, and unused cards from already-equipped weapon/drone groups)
    #    before falling back to weak Basic cards.
    while len(combined) < spec.deck_size:
        need = spec.deck_size - len(combined)
        added = False
        slots = cardlib.weapon_slots_used(weapons)
        counts = Counter(c.key for c in weapons)
        free_weapon_adds: list[Card] = []
        for grp, cap in slots.items():
            for c in pools.weapons_by_group.get(grp, ()):
                if counts[c.key] < cap:
                    free_weapon_adds.append(c)

        # Missing pilots from the equipped pilot group (up to MAX_PILOT_CARDS).
        free_pilot_adds: list[Card] = []
        if len(pilots) < cardlib.MAX_PILOT_CARDS and pools.pilots_by_group:
            pg = pilots[0].group if pilots else rng.choice(list(pools.pilots_by_group))
            have_p = {c.key for c in pilots}
            free_pilot_adds = [c for c in pools.pilots_by_group.get(pg, ()) if c.key not in have_p]

        # Missing boosters (up to spec.booster_slots) and unused frame cards.
        free_boost_adds = list(pools.boosters) if (len(boosters) < spec.booster_slots and pools.boosters) else []
        have_f = {c.key for c in frame_cards}
        free_frame_adds = [c for c in pools.frame_cards if c.key not in have_f]

        if free_pilot_adds and rng.random() < 0.55:
            pick = rng.choice(free_pilot_adds)
            pilots.append(pick)
            combined.append(pick)
            added = True
        elif free_boost_adds and rng.random() < 0.45:
            pick = rng.choice(free_boost_adds)
            boosters.append(pick)
            combined.append(pick)
            added = True
        elif free_frame_adds and rng.random() < 0.45:
            pick = rng.choice(free_frame_adds)
            frame_cards.append(pick)
            combined.append(pick)
            added = True
        elif free_weapon_adds and rng.random() < 0.90:
            pick = rng.choice(free_weapon_adds)
            weapons.append(pick)
            combined.append(pick)
            added = True
        elif free_pilot_adds:
            pick = rng.choice(free_pilot_adds)
            pilots.append(pick)
            combined.append(pick)
            added = True
        elif free_boost_adds:
            pick = rng.choice(free_boost_adds)
            boosters.append(pick)
            combined.append(pick)
            added = True
        elif free_weapon_adds:
            pick = rng.choice(free_weapon_adds)
            weapons.append(pick)
            combined.append(pick)
            added = True
        elif pools.basics:
            pick = rng.choice(pools.basics)
            basics.append(pick)
            combined.append(pick)
            added = True
        if not added:
            # Fallback: add a weapon group if a slot is still free.
            used_slots = sum(slots.values())
            unused_groups = [g for g in pools.weapons_by_group if g not in slots]
            if used_slots < spec.weapon_slots and unused_groups:
                grp = rng.choice(unused_groups)
                for c in pools.weapons_by_group[grp][:need]:
                    weapons.append(c)
                    combined.append(c)
            else:
                break

    keys = [c.key for c in combined]
    report = validate_deck([catalogue[k] for k in keys], spec)
    if not report.legal:
        raise RuntimeError(f"repair_deck failed for {spec.name}: {report.errors}")
    return keys


def build_random_deck(
    pools: FrameCardPools,
    catalogue: Mapping[str, Card],
    rng: random.Random,
) -> tuple[list[str], list[str]]:
    """Build a brand-new legal `(cards, opening_hand)` from scratch."""
    spec = pools.spec
    cards: list[str] = []

    # 1. Pilot group (usually 3-4 cards from 1 pilot group).
    if pools.pilots_by_group and rng.random() < 0.92:
        pg = rng.choice(list(pools.pilots_by_group))
        p_cards = list(pools.pilots_by_group[pg])
        rng.shuffle(p_cards)
        take = rng.randint(min(2, len(p_cards)), min(cardlib.MAX_PILOT_CARDS, len(p_cards)))
        cards.extend(c.key for c in p_cards[:take])

    # 2. Boosters (up to spec.booster_slots).
    if pools.boosters and spec.booster_slots > 0:
        b_pool = list(pools.boosters)
        rng.shuffle(b_pool)
        n_boost = rng.randint(min(1, spec.booster_slots), spec.booster_slots)
        for i in range(n_boost):
            cards.append(b_pool[i % len(b_pool)].key)

    # 3. Faction frame cards (0..all distinct).
    if pools.frame_cards:
        for fc in pools.frame_cards:
            if rng.random() < 0.65:
                cards.append(fc.key)

    # 4. Weapon & drone groups up to spec.weapon_slots.
    available_groups = list(pools.weapons_by_group)
    rng.shuffle(available_groups)
    slots_left = spec.weapon_slots
    chosen_groups: list[tuple[str, int]] = []
    idx = 0
    while slots_left > 0 and idx < len(available_groups):
        grp = available_groups[idx]
        idx += 1
        # Occasionally double up a weapon group if room permits.
        use_slots = 2 if (slots_left >= 2 and spec.deck_size >= 18 and rng.random() < 0.18) else 1
        chosen_groups.append((grp, use_slots))
        slots_left -= use_slots

    weapon_keys: list[str] = []
    for grp, mult in chosen_groups:
        grp_cards = list(pools.weapons_by_group[grp])
        for _ in range(mult):
            weapon_keys.extend(c.key for c in grp_cards)

    # Fit weapons into remaining room, leaving optional room for 0-2 basics.
    basic_reserve = rng.randint(0, 2) if pools.basics else 0
    room = max(0, spec.deck_size - len(cards) - basic_reserve)
    if len(weapon_keys) > room:
        rng.shuffle(weapon_keys)
        weapon_keys = weapon_keys[:room]
    cards.extend(weapon_keys)

    repaired = repair_deck(cards, pools, catalogue, rng)
    hand = repair_opening_hand(repaired, [], rng)
    return repaired, hand


def mutate_deck(
    cards: Sequence[str],
    opening_hand: Sequence[str],
    pools: FrameCardPools,
    catalogue: Mapping[str, Card],
    rng: random.Random,
    *,
    intensity: float = 1.0,
) -> tuple[list[str], list[str]]:
    """Apply legality-preserving structural mutations to deck + opening hand."""
    spec = pools.spec
    cur = list(cards)
    hand = list(opening_hand)

    n_edits = 1 + (1 if rng.random() < 0.45 * intensity else 0)
    for _ in range(n_edits):
        op = rng.random()
        if op < 0.38 and pools.weapons_by_group:
            # Swap one equipped weapon/drone group for another legal group.
            cur_cards = [catalogue[k] for k in cur if k in catalogue]
            slots = cardlib.weapon_slots_used(cur_cards)
            if slots:
                drop_grp = rng.choice(list(slots))
                drop_slots = slots[drop_grp]
                cur = [k for k in cur if catalogue[k].group != drop_grp]
                candidates = [g for g in pools.weapons_by_group if g not in slots]
                if candidates:
                    # Give legal drone groups a fair selection boost so Deck GA
                    # does not starve frames at 0 drones when drones exist in pool.
                    drone_cands = [
                        g for g in candidates
                        if any(c.card_type == "drone" for c in pools.weapons_by_group[g])
                    ]
                    if drone_cands and rng.random() < 0.25:
                        new_grp = rng.choice(drone_cands)
                    else:
                        new_grp = rng.choice(candidates)
                    new_cards = list(pools.weapons_by_group[new_grp])
                    for _copy in range(min(drop_slots, 2)):
                        cur.extend(c.key for c in new_cards)
        elif op < 0.56 and pools.pilots_by_group:
            # Swap pilot group or tweak a pilot card within the group.
            cur_pilots = [k for k in cur if catalogue[k].card_type == "pilot"]
            if cur_pilots and rng.random() < 0.45:
                pg = catalogue[cur_pilots[0]].group
                all_pg = [c.key for c in pools.pilots_by_group.get(pg, ())]
                missing = [k for k in all_pg if k not in cur_pilots]
                if missing and len(cur_pilots) < cardlib.MAX_PILOT_CARDS:
                    cur.append(rng.choice(missing))
                elif len(cur_pilots) > 1:
                    cur.remove(rng.choice(cur_pilots))
            else:
                cur = [k for k in cur if catalogue[k].card_type != "pilot"]
                new_pg = rng.choice(list(pools.pilots_by_group))
                p_list = list(pools.pilots_by_group[new_pg])
                rng.shuffle(p_list)
                take = rng.randint(min(2, len(p_list)), min(cardlib.MAX_PILOT_CARDS, len(p_list)))
                cur.extend(c.key for c in p_list[:take])
        elif op < 0.72 and pools.boosters and spec.booster_slots > 0:
            # Swap or add/drop a booster card.
            b_indices = [i for i, k in enumerate(cur) if catalogue[k].card_type == "booster"]
            if b_indices:
                idx = rng.choice(b_indices)
                cur[idx] = rng.choice(pools.boosters).key
            else:
                cur.append(rng.choice(pools.boosters).key)
        elif op < 0.85:
            # Swap a basic / frame / weapon card copy.
            if pools.frame_cards and rng.random() < 0.4:
                fc = rng.choice(pools.frame_cards).key
                if fc in cur:
                    cur.remove(fc)
                else:
                    cur.append(fc)
            elif pools.basics:
                b_indices = [i for i, k in enumerate(cur) if catalogue[k].card_type == "basic"]
                if b_indices:
                    cur[rng.choice(b_indices)] = rng.choice(pools.basics).key
                else:
                    cur.append(rng.choice(pools.basics).key)
        else:
            # Mutate the opening hand (swap 1-2 cards with the rest of the deck).
            pass

    repaired = repair_deck(cur, pools, catalogue, rng)
    hand = repair_opening_hand(repaired, hand, rng)

    # Opening-hand mutation: swap 1-2 cards between hand and deck remainder.
    if rng.random() < 0.6 * intensity and len(repaired) > len(hand):
        deck_rem = Counter(repaired) - Counter(hand)
        pool_rem = list(deck_rem.elements())
        swaps = min(len(hand), len(pool_rem), rng.randint(1, 2))
        for _ in range(swaps):
            out_idx = rng.randrange(len(hand))
            in_idx = rng.randrange(len(pool_rem))
            hand[out_idx], pool_rem[in_idx] = pool_rem[in_idx], hand[out_idx]

    hand = repair_opening_hand(repaired, hand, rng)
    return repaired, hand


def crossover_decks(
    cards_a: Sequence[str],
    hand_a: Sequence[str],
    cards_b: Sequence[str],
    hand_b: Sequence[str],
    pools: FrameCardPools,
    catalogue: Mapping[str, Card],
    rng: random.Random,
) -> tuple[list[str], list[str]]:
    """Combine two legal decks for the same frame into a legal child deck."""
    spec = pools.spec
    child: list[str] = []

    # Pilot group from A or B.
    src_p = cards_a if rng.random() < 0.5 else cards_b
    child.extend(k for k in src_p if k in catalogue and catalogue[k].card_type == "pilot")

    # Boosters from A or B.
    src_b = cards_a if rng.random() < 0.5 else cards_b
    child.extend(k for k in src_b if k in catalogue and catalogue[k].card_type == "booster")

    # Frame cards from A or B.
    src_f = cards_a if rng.random() < 0.5 else cards_b
    child.extend(k for k in src_f if k in catalogue and catalogue[k].card_type == "frame")

    # Weapon/drone groups blended up to spec.weapon_slots.
    slots_a = cardlib.weapon_slots_used([catalogue[k] for k in cards_a if k in catalogue])
    slots_b = cardlib.weapon_slots_used([catalogue[k] for k in cards_b if k in catalogue])
    all_groups = list(dict.fromkeys(list(slots_a) + list(slots_b)))
    rng.shuffle(all_groups)
    slots_left = spec.weapon_slots
    for grp in all_groups:
        in_a = grp in slots_a
        in_b = grp in slots_b
        src = cards_a if (in_a and (not in_b or rng.random() < 0.5)) else cards_b
        need = (slots_a if src is cards_a else slots_b)[grp]
        if need <= slots_left:
            child.extend(k for k in src if k in catalogue and catalogue[k].group == grp)
            slots_left -= need

    # Basics from A or B.
    src_bas = cards_a if rng.random() < 0.5 else cards_b
    child.extend(k for k in src_bas if k in catalogue and catalogue[k].card_type == "basic")

    repaired = repair_deck(child, pools, catalogue, rng)
    raw_hand = list(hand_a) if rng.random() < 0.5 else list(hand_b)
    # Mix a couple cards from the other parent's opening hand.
    other_hand = list(hand_b) if raw_hand is hand_a else list(hand_a)
    for k in other_hand[:2]:
        if rng.random() < 0.5:
            raw_hand.insert(0, k)
    hand = repair_opening_hand(repaired, raw_hand, rng)
    return repaired, hand


# --------------------------------------------------------------------------
# Joint Genomes: UnitGenome (1 frame) + SquadGenome (4 frames + team policy)
# --------------------------------------------------------------------------


def _sample_param_dict(keys: Sequence[str], rng: random.Random) -> dict[str, Any]:
    """Sample a scratch parameter dict uniformly inside `PARAM_BOUNDS`."""
    out: dict[str, Any] = {}
    for k in keys:
        lo, hi, kind = PARAM_BOUNDS[k]
        val = rng.uniform(lo, hi)
        out[k] = clamp_param(k, val)
    return out


def _mutate_param_dict(
    params: Mapping[str, Any],
    keys: Sequence[str],
    rng: random.Random,
    *,
    sigma: float = 0.14,
    prob: float = 0.35,
) -> dict[str, Any]:
    out = dict(params)
    for k in keys:
        lo, hi, _kind = PARAM_BOUNDS[k]
        cur = float(out.get(k, getattr(AIParams(), k)))
        if rng.random() < prob:
            span = hi - lo
            cur += rng.gauss(0.0, sigma * span)
        out[k] = clamp_param(k, cur)
    return out


def _crossover_param_dict(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    keys: Sequence[str],
    rng: random.Random,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in keys:
        va = float(a.get(k, getattr(AIParams(), k)))
        vb = float(b.get(k, getattr(AIParams(), k)))
        if rng.random() < 0.5:
            w = rng.uniform(0.25, 0.75)
            val = w * va + (1.0 - w) * vb
        else:
            val = va if rng.random() < 0.5 else vb
        out[k] = clamp_param(k, val)
    return out


#: Fixed human-made 4-frame anchor squads covering all 12 shipped decks.
#: Including games against these unmoving anchors every generation prevents
#: co-evolutionary drift and directly pressures evolution to surpass human-built
#: decks and baseline two-level policies across all four objective mixes.
HUMAN_ANCHOR_SQUADS: tuple[tuple[str, ...], ...] = (
    (
        "deck_aegis_percival",
        "deck_aegis_hector",
        "deck_guild_nautilus",
        "deck_collective_fenrir",
    ),
    (
        "deck_church_elemiah",
        "deck_church_hannael",
        "deck_ouwa_kamikiri",
        "deck_guild_salaryman",
    ),
    (
        "deck_revolution_ripper",
        "deck_revolution_flamekin",
        "deck_ouwa_kuwagata",
        "deck_collective_adam",
    ),
)

# Four fixed 3-frame human-made anchor squads covering all 12 shipped decks (4 x 3 = 12).
HUMAN_ANCHOR_SQUADS_3V3: tuple[tuple[str, ...], ...] = (
    (
        "deck_aegis_percival",
        "deck_aegis_hector",
        "deck_collective_fenrir",
    ),
    (
        "deck_church_elemiah",
        "deck_church_hannael",
        "deck_guild_salaryman",
    ),
    (
        "deck_ouwa_kamikiri",
        "deck_guild_nautilus",
        "deck_collective_adam",
    ),
    (
        "deck_revolution_ripper",
        "deck_revolution_flamekin",
        "deck_ouwa_kuwagata",
    ),
)


def human_anchors_for(frames_per_side: int) -> list[list[str]]:
    """Return fixed human-made anchor squads covering all 12 shipped decks."""
    if frames_per_side == 3:
        return [list(sq) for sq in HUMAN_ANCHOR_SQUADS_3V3]
    return [
        list(sq[:frames_per_side])
        for sq in HUMAN_ANCHOR_SQUADS
        if len(sq) >= frames_per_side
    ]


@dataclass
class UnitGenome:
    """One frame's joint deck + opening hand + per-frame policy genome."""

    frame: str
    cards: list[str]
    opening_hand: list[str]
    role: str
    frame_params: dict[str, Any]

    def clone(self) -> "UnitGenome":
        return UnitGenome(
            frame=self.frame,
            cards=list(self.cards),
            opening_hand=list(self.opening_hand),
            role=self.role,
            frame_params=dict(self.frame_params),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame,
            "cards": list(self.cards),
            "openingHand": list(self.opening_hand),
            "role": self.role,
            "params": dict(self.frame_params),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "UnitGenome":
        return cls(
            frame=str(raw["frame"]),
            cards=list(raw.get("cards") or ()),
            opening_hand=list(raw.get("openingHand") or ()),
            role=str(raw.get("role") or "balanced"),
            frame_params={
                k: clamp_param(k, v)
                for k, v in (raw.get("params") or {}).items()
                if k in PARAM_BOUNDS
            },
        )


@dataclass
class RollingStats:
    """Rolling fitness stats over recent tournament games (up to one 5-gen cycle)."""

    max_window: int = 24
    records: list[tuple[float, float, float, float, float]] = field(default_factory=list)
    # Each tuple: (vp_margin, score_pts, kills, obj_vp, survivors)

    def add(
        self,
        vp_margin: float,
        score_pts: float,
        kills: float,
        obj_vp: float,
        survivors: float,
    ) -> None:
        self.records.append((vp_margin, score_pts, kills, obj_vp, survivors))
        if len(self.records) > self.max_window:
            del self.records[: len(self.records) - self.max_window]

    @property
    def games(self) -> int:
        return len(self.records)

    @property
    def vp_margin(self) -> float:
        return statistics.fmean(r[0] for r in self.records) if self.records else 0.0

    @property
    def score_rate(self) -> float:
        return statistics.fmean(r[1] for r in self.records) if self.records else 0.5

    @property
    def kills(self) -> float:
        return statistics.fmean(r[2] for r in self.records) if self.records else 0.0

    @property
    def obj_vp(self) -> float:
        return statistics.fmean(r[3] for r in self.records) if self.records else 0.0

    @property
    def survivors(self) -> float:
        return statistics.fmean(r[4] for r in self.records) if self.records else 0.0

    @property
    def fitness(self) -> float:
        """Low-variance composite fitness: VP margin + win/draw bonus."""
        if not self.records:
            return -99.0
        # Small sample shrinkage toward neutral so 1 lucky game does not beat 20 strong games.
        n = len(self.records)
        conf = n / (n + 2.0)
        return conf * (self.vp_margin + 1.5 * (self.score_rate - 0.5))


@dataclass
class SquadGenome:
    """Complete 4-frame team genome (4 UnitGenomes + TeamPolicy)."""

    id: str
    born_gen: int
    units: list[UnitGenome]
    team_params: dict[str, Any]
    stats: RollingStats = field(default_factory=RollingStats)
    anchor_stats: RollingStats = field(default_factory=lambda: RollingStats(max_window=16))

    def clone(self, new_id: str, born_gen: int) -> "SquadGenome":
        return SquadGenome(
            id=new_id,
            born_gen=born_gen,
            units=[u.clone() for u in self.units],
            team_params=dict(self.team_params),
        )

    def combined_fitness(self, anchor_weight: float = 0.6) -> float:
        """Blend self-play league fitness with performance vs fixed human anchors."""
        has_self = self.stats.games > 0
        has_anchor = self.anchor_stats.games > 0
        if has_self and has_anchor and anchor_weight > 0:
            return (1.0 - anchor_weight) * self.stats.fitness + anchor_weight * self.anchor_stats.fitness
        if has_anchor and not has_self:
            return self.anchor_stats.fitness
        return self.stats.fitness

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, new_id: Optional[str] = None, born_gen: int = 0) -> "SquadGenome":
        return cls(
            id=str(new_id or raw.get("id") or "resumed"),
            born_gen=born_gen,
            units=[UnitGenome.from_dict(u) for u in (raw.get("units") or ())],
            team_params={
                k: clamp_param(k, v)
                for k, v in (raw.get("teamParams") or {}).items()
                if k in PARAM_BOUNDS
            },
        )

    def policy_bundle(
        self,
        deck_refs: Sequence[str],
        *,
        search_width: int = 24,
        think_ms: int = 0,
    ) -> PolicyBundle:
        team_merged = {
            **self.team_params,
            "search_width": search_width,
            "think_ms": think_ms,
        }
        return PolicyBundle(
            team=TeamPolicy(
                preset=DEFAULT_PRESET,
                params=team_merged,
                use_frame_roles=True,
            ),
            frame_slots=[
                FramePolicy(role=u.role, params=dict(u.frame_params))
                for u in self.units
            ],
            deck_names=list(deck_refs),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "bornGen": self.born_gen,
            "teamParams": dict(self.team_params),
            "units": [u.to_dict() for u in self.units],
            "stats": {
                "games": self.stats.games,
                "fitness": round(self.stats.fitness, 4),
                "combinedFitness": round(self.combined_fitness(), 4),
                "vpMargin": round(self.stats.vp_margin, 3),
                "scoreRate": round(self.stats.score_rate, 3),
                "kills": round(self.stats.kills, 3),
                "objVp": round(self.stats.obj_vp, 3),
                "survivors": round(self.stats.survivors, 3),
            },
        }
        if self.anchor_stats.games > 0:
            out["anchorStats"] = {
                "games": self.anchor_stats.games,
                "fitness": round(self.anchor_stats.fitness, 4),
                "vpMargin": round(self.anchor_stats.vp_margin, 3),
                "scoreRate": round(self.anchor_stats.score_rate, 3),
                "kills": round(self.anchor_stats.kills, 3),
                "objVp": round(self.anchor_stats.obj_vp, 3),
                "survivors": round(self.anchor_stats.survivors, 3),
            }
        return out


# --------------------------------------------------------------------------
# 5-generation full-permutation round-robin scheduler
# --------------------------------------------------------------------------


class PermutationSchedule:
    """Partition all `P * (P - 1)` ordered pairings into `cycle_gens` balanced subsets.

    Every generation plays `round = gen % cycle_gens`. Over every `cycle_gens`
    consecutive generations (default 5), **every single ordered permutation
    `(i, j)` for `i != j`** is played exactly once.
    """

    def __init__(self, pop_size: int, cycle_gens: int = 5, seed: int = 0) -> None:
        if pop_size < 2:
            raise ValueError("pop_size must be >= 2")
        if cycle_gens < 1:
            raise ValueError("cycle_gens must be >= 1")
        self.pop_size = pop_size
        self.cycle_gens = cycle_gens
        self._rng = random.Random(seed)
        self._cycle_cache: dict[int, list[list[tuple[int, int]]]] = {}

    @property
    def total_permutations(self) -> int:
        return self.pop_size * (self.pop_size - 1)

    def _build_cycle(self, cycle_idx: int) -> list[list[tuple[int, int]]]:
        rng = random.Random(cycle_idx * 10007 + 313)
        all_pairs = [
            (i, j)
            for i in range(self.pop_size)
            for j in range(self.pop_size)
            if i != j
        ]
        rng.shuffle(all_pairs)

        rounds: list[list[tuple[int, int]]] = [[] for _ in range(self.cycle_gens)]
        # Track per-round load per individual so every generation is balanced.
        load: list[Counter[int]] = [Counter() for _ in range(self.cycle_gens)]
        target_cap = [
            (len(all_pairs) // self.cycle_gens) + (1 if r < len(all_pairs) % self.cycle_gens else 0)
            for r in range(self.cycle_gens)
        ]

        for a, b in all_pairs:
            # Pick the round with capacity left where (a, b) have lowest current load.
            best_r = min(
                (r for r in range(self.cycle_gens) if len(rounds[r]) < target_cap[r]),
                key=lambda r: (
                    load[r][a] + load[r][b],
                    max(load[r][a], load[r][b]),
                    len(rounds[r]),
                ),
            )
            rounds[best_r].append((a, b))
            load[best_r][a] += 1
            load[best_r][b] += 1
        return rounds

    def pairings_for(self, gen: int) -> list[tuple[int, int]]:
        cycle = gen // self.cycle_gens
        if cycle not in self._cycle_cache:
            self._cycle_cache[cycle] = self._build_cycle(cycle)
        return list(self._cycle_cache[cycle][gen % self.cycle_gens])


# --------------------------------------------------------------------------
# Seed generation & evolutionary operators
# --------------------------------------------------------------------------


def seed_population(
    pop_size: int,
    frames_per_side: int,
    pools: Mapping[str, FrameCardPools],
    catalogue: Mapping[str, Card],
    rng: random.Random,
) -> list[SquadGenome]:
    """Generate `pop_size` initial squads completely from scratch.

    Distributes all available frames evenly across the initial population so
    every frame starts with multiple independent scratch decks & policies.
    """
    frame_names = sorted(pools.keys())
    bag: list[str] = []
    total_slots = pop_size * frames_per_side
    while len(bag) < total_slots:
        chunk = list(frame_names)
        rng.shuffle(chunk)
        bag.extend(chunk)

    population: list[SquadGenome] = []
    cursor = 0
    for idx in range(pop_size):
        # Try to give each initial squad distinct frames.
        chosen_frames: list[str] = []
        for _ in range(frames_per_side):
            pick = bag[cursor]
            cursor += 1
            if pick in chosen_frames:
                alts = [f for f in frame_names if f not in chosen_frames]
                if alts:
                    pick = rng.choice(alts)
            chosen_frames.append(pick)

        units: list[UnitGenome] = []
        for fname in chosen_frames:
            cards, hand = build_random_deck(pools[fname], catalogue, rng)
            role = rng.choice(ROLE_ORDER)
            fparams = _sample_param_dict(FRAME_GENOME_KEYS, rng)
            units.append(
                UnitGenome(
                    frame=fname,
                    cards=cards,
                    opening_hand=hand,
                    role=role,
                    frame_params=fparams,
                )
            )
        team_params = _sample_param_dict(TEAM_GENOME_KEYS, rng)
        population.append(
            SquadGenome(
                id=f"g0_s{idx}",
                born_gen=0,
                units=units,
                team_params=team_params,
            )
        )
    return population


def breed_offspring(
    parent_a: SquadGenome,
    parent_b: SquadGenome,
    *,
    child_id: str,
    gen: int,
    total_gens: int,
    pools: Mapping[str, FrameCardPools],
    catalogue: Mapping[str, Card],
    frame_archive: Mapping[str, tuple[float, UnitGenome]],
    missing_frames: Sequence[str],
    rng: random.Random,
    allow_duplicate_frames: bool = True,
    opening_hand_size: int = cardlib.OPENING_HAND_SIZE,
) -> SquadGenome:
    """Create a joint child squad via crossover + annealed mutation."""
    progress = gen / max(1, total_gens - 1)
    # Anneal mutation strength from exploration (early) to fine-tuning (late).
    sigma = 0.16 * (1.0 - 0.55 * progress)
    deck_mut_prob = 0.65 * (1.0 - 0.4 * progress)
    intensity = 1.15 - 0.45 * progress
    max_copies = 2 if allow_duplicate_frames else 1

    team_params = _crossover_param_dict(
        parent_a.team_params, parent_b.team_params, TEAM_GENOME_KEYS, rng
    )
    team_params = _mutate_param_dict(
        team_params, TEAM_GENOME_KEYS, rng, sigma=sigma, prob=0.55
    )

    units: list[UnitGenome] = []
    n_slots = len(parent_a.units)
    pool_units = list(parent_a.units) + list(parent_b.units)
    for slot in range(n_slots):
        ua = parent_a.units[slot]
        ub = parent_b.units[slot]
        used_frames = {x.frame for x in units}
        if ua.frame == ub.frame and sum(1 for x in units if x.frame == ua.frame) < max_copies:
            c_cards, c_hand = crossover_decks(
                ua.cards, ua.opening_hand, ub.cards, ub.opening_hand,
                pools[ua.frame], catalogue, rng,
            )
            c_params = _crossover_param_dict(
                ua.frame_params, ub.frame_params, FRAME_GENOME_KEYS, rng
            )
            c_role = ua.role if rng.random() < 0.5 else ub.role
            unit = UnitGenome(ua.frame, c_cards, c_hand, c_role, c_params)
        else:
            choices = [u for u in (ua, ub) if sum(1 for x in units if x.frame == u.frame) < max_copies]
            if not choices:
                choices = [u for u in pool_units if sum(1 for x in units if x.frame == u.frame) < max_copies]
            if choices:
                unit = rng.choice(choices).clone()
            else:
                alts = [f for f in pools if f not in used_frames] or list(pools)
                fname = rng.choice(alts)
                if fname in frame_archive:
                    unit = frame_archive[fname][1].clone()
                else:
                    cards, hand = build_random_deck(pools[fname], catalogue, rng)
                    unit = UnitGenome(
                        frame=fname,
                        cards=cards,
                        opening_hand=hand,
                        role=rng.choice(ROLE_ORDER),
                        frame_params=_sample_param_dict(FRAME_GENOME_KEYS, rng),
                    )

        # Frame diversity injection: if a frame is missing from the live population,
        # re-introduce it (mutated from its archive best or freshly built).
        avail_missing = [f for f in missing_frames if sum(1 for x in units if x.frame == f) < max_copies]
        if slot == n_slots - 1 and avail_missing and rng.random() < 0.75:
            fname = rng.choice(avail_missing)
            if fname in frame_archive and rng.random() < 0.75:
                unit = frame_archive[fname][1].clone()
            else:
                cards, hand = build_random_deck(pools[fname], catalogue, rng)
                unit = UnitGenome(
                    frame=fname,
                    cards=cards,
                    opening_hand=hand,
                    role=rng.choice(ROLE_ORDER),
                    frame_params=_sample_param_dict(FRAME_GENOME_KEYS, rng),
                )
        elif rng.random() < 0.08 * intensity:
            # Squad composition mutation: swap one frame for another frame from archive/scratch.
            other_frames = [
                f for f in pools
                if f != unit.frame and sum(1 for x in units if x.frame == f) < max_copies
            ]
            if other_frames:
                fname = rng.choice(other_frames)
                if fname in frame_archive and rng.random() < 0.7:
                    unit = frame_archive[fname][1].clone()
                else:
                    cards, hand = build_random_deck(pools[fname], catalogue, rng)
                    unit = UnitGenome(
                        frame=fname,
                        cards=cards,
                        opening_hand=hand,
                        role=rng.choice(ROLE_ORDER),
                        frame_params=_sample_param_dict(FRAME_GENOME_KEYS, rng),
                    )

        # Joint deck + opening-hand mutation.
        if rng.random() < deck_mut_prob:
            unit.cards, unit.opening_hand = mutate_deck(
                unit.cards, unit.opening_hand, pools[unit.frame], catalogue, rng,
                intensity=intensity,
            )
        if opening_hand_size != cardlib.OPENING_HAND_SIZE:
            unit.opening_hand = repair_opening_hand(
                unit.cards, unit.opening_hand, rng, expected_size=opening_hand_size
            )

        # Per-frame policy mutation.
        unit.frame_params = _mutate_param_dict(
            unit.frame_params, FRAME_GENOME_KEYS, rng, sigma=sigma, prob=0.35
        )
        if rng.random() < 0.14 * intensity:
            unit.role = rng.choice(ROLE_ORDER)

        units.append(unit)

    return SquadGenome(
        id=child_id,
        born_gen=gen,
        units=units,
        team_params=team_params,
    )


# --------------------------------------------------------------------------
# Parallel worker for 4v4 games
# --------------------------------------------------------------------------

_WORKER_CAT_CACHE: dict[str, dict[str, Any]] = {}
_WORKER_RULESET_CACHE: dict[str, tuple[dict[str, Card], dict[str, FrameSpec], dict[str, FrameCardPools], RulesetSpec]] = {}
_WORKER_TMP_DIR: Optional[Path] = None


def _worker_init() -> None:
    global _WORKER_TMP_DIR
    if _WORKER_TMP_DIR is None:
        tmp = Path(tempfile.mkdtemp(prefix=f"nf_ga_{os.getpid()}_"))
        _WORKER_TMP_DIR = tmp
        os.environ["NETFRAME_LOCAL_DECKS_DIR"] = str(tmp)
        atexit.register(shutil.rmtree, tmp, True)
    _worker_ruleset_bundle(None)


def _worker_ruleset_bundle(
    raw_ruleset: Optional[Any],
) -> tuple[dict[str, Any], dict[str, Card], dict[str, FrameSpec], dict[str, FrameCardPools], RulesetSpec]:
    rspec = load_ruleset(raw_ruleset)
    ck = rspec.cache_key()
    if ck not in _WORKER_CAT_CACHE:
        cat, frs, rspec = load_ruleset_data(rspec)
        _WORKER_CAT_CACHE[ck] = catalogue_json(cat)
        _WORKER_RULESET_CACHE[ck] = (cat, frs, build_frame_pools(frs, cat), rspec)
    cat, frs, pools, rspec = _WORKER_RULESET_CACHE[ck]
    return _WORKER_CAT_CACHE[ck], cat, frs, pools, rspec


def adapt_squad_for_ruleset(
    squad: SquadGenome,
    pools: Mapping[str, FrameCardPools],
    catalogue: Mapping[str, Card],
    *,
    opening_hand_size: int = cardlib.OPENING_HAND_SIZE,
    seed: int = 0,
) -> tuple[SquadGenome, int]:
    """Ensure every unit's deck is legal under `pools`/`catalogue`.

    Returns `(adapted_squad, repaired_unit_count)`. Units whose decks already
    pass `validate_deck` and `validate_opening_hand` are untouched.
    """
    rng = random.Random(seed)
    out = squad.clone(squad.id, squad.born_gen)
    repaired = 0
    for u in out.units:
        pool = pools.get(u.frame)
        if pool is None:
            continue
        cards_present = [catalogue[k] for k in u.cards if k in catalogue]
        all_present = len(cards_present) == len(u.cards)
        rep = validate_deck(cards_present, pool.spec) if all_present else None
        hand_err = validate_opening_hand(u.cards, u.opening_hand, expected_size=opening_hand_size)
        if not all_present or rep is None or not rep.legal or hand_err:
            u.cards = repair_deck(u.cards, pool, catalogue, rng)
            u.opening_hand = repair_opening_hand(
                u.cards, u.opening_hand, rng, expected_size=opening_hand_size
            )
            repaired += 1
    return out, repaired


def _write_temp_deck(slot_id: str, unit: Mapping[str, Any], tmp_dir: Path) -> str:
    saved = cardlib.save_local_deck(
        slot_id,
        name=slot_id,
        frame=str(unit["frame"]),
        cards=list(unit["cards"]),
        opening_hand=list(unit["openingHand"]),
        local_dir=tmp_dir,
    )
    return saved.deck_ref


def _eval_match_worker(task: dict[str, Any]) -> dict[str, Any]:
    """Play one game between two serialized squads (or shipped baselines)."""
    global _WORKER_TMP_DIR
    if _WORKER_TMP_DIR is None:
        _worker_init()
    assert _WORKER_TMP_DIR is not None

    cat_json, cat_cards, frames_db, pools, rspec = _worker_ruleset_bundle(task.get("ruleset"))
    seed = int(task["seed"])
    terrain = task.get("terrain")
    search_width = int(task.get("search_width", 24))
    think_ms = int(task.get("think_ms", 0))
    oh_size = rspec.engine.opening_hand_size

    seat_decks: dict[int, list[str]] = {}
    seat_bundles: dict[int, Any] = {}

    for seat, side_key in ((0, "side_a"), (1, "side_b")):
        side = task[side_key]
        if side["kind"] == "genome":
            refs: list[str] = []
            for idx, u in enumerate(side["units"]):
                refs.append(_write_temp_deck(f"s{seat}_u{idx}", u, _WORKER_TMP_DIR))
            seat_decks[seat] = refs
            seat_bundles[seat] = PolicyBundle(
                team=TeamPolicy(
                    preset=DEFAULT_PRESET,
                    params={
                        **side["teamParams"],
                        "search_width": search_width,
                        "think_ms": think_ms,
                    },
                    use_frame_roles=True,
                ),
                frame_slots=[
                    FramePolicy(role=u["role"], params=dict(u["params"]))
                    for u in side["units"]
                ],
                deck_names=refs,
            )
        else:
            # Shipped baseline decks + standard two-level policy.
            # If the active ruleset bans a card or changes a frame's deck_size,
            # deterministically repair a temp copy so anchor matches always stay legal.
            raw_refs = list(side["decks"])
            refs = []
            for idx, dref in enumerate(raw_refs):
                if rspec.is_default:
                    refs.append(dref)
                    continue
                fr = cardlib.frame_for_deck(dref, frames_db)
                if fr is None or fr.name not in pools:
                    refs.append(dref)
                    continue
                entries_dir = None
                if rspec.deck_dir:
                    cand_p = cardlib.deck_path(dref, Path(rspec.deck_dir))
                    if cand_p.is_file():
                        entries_dir = Path(rspec.deck_dir)
                entries = [k for k, _ in cardlib.read_deck_entries(cardlib.deck_path(dref, entries_dir))]
                hand = cardlib.read_opening_hand(dref, deck_dir=entries_dir)
                all_ok = all(k in cat_cards for k in entries)
                rep = validate_deck([cat_cards[k] for k in entries], fr) if all_ok else None
                hand_err = validate_opening_hand(entries, hand, expected_size=oh_size)
                if all_ok and rep is not None and rep.legal and not hand_err:
                    refs.append(dref)
                else:
                    rrng = random.Random(seed * 31 + seat * 7 + idx)
                    fixed_cards = repair_deck(entries, pools[fr.name], cat_cards, rrng)
                    fixed_hand = repair_opening_hand(fixed_cards, hand, rrng, expected_size=oh_size)
                    refs.append(
                        _write_temp_deck(
                            f"sh{seat}_u{idx}",
                            {"frame": fr.name, "cards": fixed_cards, "openingHand": fixed_hand},
                            _WORKER_TMP_DIR,
                        )
                    )
            seat_decks[seat] = refs
            seat_bundles[seat] = PolicyBundle(
                team=TeamPolicy(
                    preset=str(side.get("preset", DEFAULT_PRESET)),
                    params={"search_width": search_width, "think_ms": think_ms},
                    use_frame_roles=bool(side.get("use_frame_roles", True)),
                ),
                deck_names=refs,
            )

    n_frames = min(len(seat_decks[0]), len(seat_decks[1]))
    config = GameConfig(
        player_decks=seat_decks[0],
        ai_decks=seat_decks[1],
        seed=seed,
        frames_per_side=n_frames,
        terrain_decks=({0: terrain, 1: terrain} if terrain else None),
        ruleset=(None if rspec.is_default else rspec),
    )
    state = new_game(config)
    agents = {
        seat: Agent(
            seat=seat,
            catalogue=cat_json,
            params=seat_bundles[seat],
            seed=seed * 977 + seat,
            decks=seat_decks[seat],
        )
        for seat in (0, 1)
    }

    decisions = 0
    while not is_over(state) and decisions < MAX_DECISIONS:
        pending = state.pending
        if pending is None:
            break
        seat = int(pending.seat)
        cmd = agents[seat].act(view_for(state, seat))
        if cmd is None:
            break
        state = apply_command(state, cmd)
        decisions += 1

    pts = scores(state)
    kills = {s: int(state.kills.get(s, 0)) for s in (0, 1)}
    kill_vp = int(rspec.engine.kill_vp)
    obj_vp = {s: int(pts.get(s, 0)) - kills[s] * kill_vp for s in (0, 1)}
    survivors = {
        s: sum(1 for f in state.frames.values() if f.seat == s and f.alive)
        for s in (0, 1)
    }

    # Per-slot frame survival & remaining armour ratio for per-frame archiving.
    slot_perf: dict[int, list[float]] = {0: [], 1: []}
    for seat in (0, 1):
        seat_frames = [f for f in state.frames.values() if f.seat == seat]
        for f in seat_frames:
            max_arm = max(1, sum(f.spec.armour.values()))
            rem = sum(max(0, f.spec.armour[z] - f.damage.get(z, 0)) for z in f.spec.armour)
            slot_perf[seat].append((0.6 if f.alive else 0.0) + 0.4 * (rem / max_arm))

    return {
        "slot_a": task.get("slot_a"),
        "slot_b": task.get("slot_b"),
        "vp": {0: int(pts.get(0, 0)), 1: int(pts.get(1, 0))},
        "kills": kills,
        "obj_vp": obj_vp,
        "survivors": survivors,
        "turns": min(int(state.turn), rspec.engine.turns_per_game),
        "decisions": decisions,
        "slot_perf": slot_perf,
    }


# --------------------------------------------------------------------------
# Main GA Driver
# --------------------------------------------------------------------------


def _frame_slug(frame_name: str) -> str:
    """Short canonical suffix matching `frame_for_deck` token rules."""
    tokens = {
        "Percival MkIV": "percival",
        "Hector MkI": "hector",
        "Elemiah": "elemiah",
        "Hannael": "hannael",
        "Adam": "adam",
        "Fenrir": "fenrir",
        "VX4-Nautilus": "nautilus",
        "J7R-Salaryman": "salaryman",
        "Kamikiri": "kamikiri",
        "Kuwagata": "kuwagata",
        "Flamekin": "flamekin",
        "RipperSmasher": "ripper",
    }
    return tokens.get(frame_name, re.sub(r"[^a-z0-9]+", "", frame_name.lower()))


def _squad_payload(squad: SquadGenome) -> dict[str, Any]:
    return {
        "kind": "genome",
        "teamParams": dict(squad.team_params),
        "units": [u.to_dict() for u in squad.units],
    }


def _resume_population(
    resume_path: Path,
    pop_size: int,
    frames_per_side: int,
    pools: Mapping[str, FrameCardPools],
    catalogue: Mapping[str, Card],
    rng: random.Random,
) -> tuple[list[SquadGenome], dict[str, tuple[float, UnitGenome]], int, list[dict[str, Any]]]:
    """Hydrate a starting population and frame archive from a prior `ga_results.json`."""
    raw = json.loads(resume_path.read_text(encoding="utf-8"))
    prev_history = list(raw.get("history") or ())
    gen_offset = int(prev_history[-1]["gen"]) if prev_history else int(
        (raw.get("config") or {}).get("generations") or 0
    )

    frame_archive: dict[str, tuple[float, UnitGenome]] = {}
    for fname, entry in (raw.get("frameChampions") or {}).items():
        if fname in pools and isinstance(entry, Mapping):
            u = UnitGenome.from_dict(entry)
            u.cards = repair_deck(u.cards, pools[fname], catalogue, rng)
            u.opening_hand = repair_opening_hand(u.cards, u.opening_hand, rng)
            frame_archive[fname] = (float(entry.get("score", 0.0)), u)

    loaded: list[SquadGenome] = []
    seen_ids: set[str] = set()
    sources: list[Any] = []
    if isinstance(raw.get("champion"), Mapping):
        sources.append(raw["champion"])
    sources.extend(raw.get("population") or ())
    if len(sources) <= 1:
        sources.extend(raw.get("topSquads") or ())
    for idx, item in enumerate(sources):
        if not isinstance(item, Mapping):
            continue
        sid = str(item.get("id") or f"resumed_{idx}")
        if sid in seen_ids:
            continue
        sq = SquadGenome.from_dict(item, new_id=f"r{gen_offset}_{len(loaded)}", born_gen=gen_offset)
        if len(sq.units) > frames_per_side:
            # Adapt larger squads (e.g. 4v4 -> 3v3) by preferring to drop duplicate frames first.
            trimmed: list[UnitGenome] = []
            seen_fr: set[str] = set()
            extras: list[UnitGenome] = []
            for u in sq.units:
                if u.frame not in seen_fr:
                    seen_fr.add(u.frame)
                    trimmed.append(u)
                else:
                    extras.append(u)
            while len(trimmed) < frames_per_side and extras:
                trimmed.append(extras.pop(0))
            sq.units = trimmed[:frames_per_side]
        elif len(sq.units) < frames_per_side:
            continue
        for u in sq.units:
            if u.frame in pools:
                u.cards = repair_deck(u.cards, pools[u.frame], catalogue, rng)
                u.opening_hand = repair_opening_hand(u.cards, u.opening_hand, rng)
        seen_ids.add(sid)
        loaded.append(sq)
        if len(loaded) >= pop_size:
            break

    # Build additional diverse squads from the 12 archived frame champions + bred variants.
    all_frames = sorted(pools)
    rng.shuffle(all_frames)
    while len(loaded) < pop_size:
        if len(loaded) < 3 + len(sources) and len(frame_archive) >= frames_per_side:
            # Assemble a squad of distinct archived frame champions to ensure all 12 frames live.
            present = Counter(u.frame for s in loaded for u in s.units)
            ordered = sorted(all_frames, key=lambda f: (present[f], rng.random()))
            chosen = ordered[:frames_per_side]
            units = [
                frame_archive[f][1].clone()
                if f in frame_archive
                else UnitGenome(
                    frame=f,
                    cards=(d := build_random_deck(pools[f], catalogue, rng))[0],
                    opening_hand=d[1],
                    role=rng.choice(ROLE_ORDER),
                    frame_params=_sample_param_dict(FRAME_GENOME_KEYS, rng),
                )
                for f in chosen
            ]
            base_team = dict(loaded[0].team_params) if loaded else _sample_param_dict(TEAM_GENOME_KEYS, rng)
            team_params = _mutate_param_dict(base_team, TEAM_GENOME_KEYS, rng, sigma=0.12, prob=0.6)
            loaded.append(
                SquadGenome(
                    id=f"r{gen_offset}_{len(loaded)}",
                    born_gen=gen_offset,
                    units=units,
                    team_params=team_params,
                )
            )
        elif len(loaded) >= 2:
            pa, pb = rng.sample(loaded, 2)
            child = breed_offspring(
                pa, pb,
                child_id=f"r{gen_offset}_{len(loaded)}",
                gen=0,
                total_gens=50,
                pools=pools,
                catalogue=catalogue,
                frame_archive=frame_archive,
                missing_frames=[],
                rng=rng,
            )
            child.born_gen = gen_offset
            loaded.append(child)
        else:
            extra = seed_population(1, frames_per_side, pools, catalogue, rng)[0]
            extra.id = f"r{gen_offset}_{len(loaded)}"
            extra.born_gen = gen_offset
            loaded.append(extra)

    return loaded[:pop_size], frame_archive, gen_offset, prev_history


def plan_generation_tasks(
    population: Sequence[SquadGenome],
    pairings: Sequence[tuple[int, int]],
    anchors: Sequence[Sequence[str]],
    *,
    gen: int,
    global_gen: int,
    cycle_gens: int,
    anchor_games_per_anchor: int,
    anchor_games_per_squad: Optional[int],
    seed: int,
    search_width: int,
) -> list[dict[str, Any]]:
    """Build all self-play and fixed human-anchor match tasks for one generation.

    With the default ``cycle_gens=1`` and ``anchor_games_per_anchor=4``:
    - Every unordered pair ``{i, j}`` plays twice (both seat orders) on the same
      battlefield each generation (``P * (P - 1)`` self-play games).
    - Every squad plays ``4`` games against **each** anchor squad covering all 4
      battlefields (``control``, ``siege``, ``assault``, ``strike``) with 2 games
      as seat 0 and 2 games as seat 1.
    """
    tasks: list[dict[str, Any]] = []
    pop_size = len(population)
    seed_base = seed * 100000 + global_gen * 10000

    # 1) Self-play permutation pairings.
    for m_idx, (a_idx, b_idx) in enumerate(pairings):
        if cycle_gens == 1:
            lo, hi = (a_idx, b_idx) if a_idx < b_idx else (b_idx, a_idx)
            terrain = OBJECTIVE_MIXES[(lo * 3 + hi + global_gen) % len(OBJECTIVE_MIXES)]
        else:
            terrain = OBJECTIVE_MIXES[(global_gen * 7 + m_idx) % len(OBJECTIVE_MIXES)]
        tasks.append({
            "kind": "self",
            "slot_a": a_idx,
            "slot_b": b_idx,
            "side_a": _squad_payload(population[a_idx]),
            "side_b": _squad_payload(population[b_idx]),
            "terrain": terrain,
            "seed": seed_base + m_idx,
            "search_width": search_width,
            "think_ms": 0,
        })

    if not anchors:
        return tasks

    anchor_payloads = [
        {
            "kind": "shipped",
            "decks": list(anchor_decks),
            "preset": DEFAULT_PRESET,
            "use_frame_roles": True,
        }
        for anchor_decks in anchors
    ]
    anchor_seed_cursor = seed_base + 5000

    # 2) Fixed human-made anchor squad matches for every candidate squad.
    if anchor_games_per_squad is None:
        if anchor_games_per_anchor > 0:
            for s_idx in range(pop_size):
                cand_side = _squad_payload(population[s_idx])
                for anchor_idx, anchor_side in enumerate(anchor_payloads):
                    for rep in range(anchor_games_per_anchor):
                        terrain = OBJECTIVE_MIXES[(rep + global_gen) % len(OBJECTIVE_MIXES)]
                        swap = bool((rep + s_idx + anchor_idx + global_gen) % 2)
                        match_seed = anchor_seed_cursor
                        anchor_seed_cursor += 1
                        if swap:
                            tasks.append({
                                "kind": "anchor",
                                "anchor_idx": anchor_idx,
                                "slot_a": -1,
                                "slot_b": s_idx,
                                "side_a": anchor_side,
                                "side_b": cand_side,
                                "terrain": terrain,
                                "seed": match_seed,
                                "search_width": search_width,
                                "think_ms": 0,
                            })
                        else:
                            tasks.append({
                                "kind": "anchor",
                                "anchor_idx": anchor_idx,
                                "slot_a": s_idx,
                                "slot_b": -1,
                                "side_a": cand_side,
                                "side_b": anchor_side,
                                "terrain": terrain,
                                "seed": match_seed,
                                "search_width": search_width,
                                "think_ms": 0,
                            })
    elif anchor_games_per_squad > 0:
        for s_idx in range(pop_size):
            cand_side = _squad_payload(population[s_idx])
            for a_rep in range(anchor_games_per_squad):
                anchor_idx = (gen + s_idx + a_rep) % len(anchors)
                terrain = OBJECTIVE_MIXES[(gen + s_idx * 3 + a_rep) % len(OBJECTIVE_MIXES)]
                swap = bool((gen + s_idx + a_rep) % 2)
                match_seed = anchor_seed_cursor
                anchor_seed_cursor += 1
                anchor_side = anchor_payloads[anchor_idx]
                if swap:
                    tasks.append({
                        "kind": "anchor",
                        "anchor_idx": anchor_idx,
                        "slot_a": -1,
                        "slot_b": s_idx,
                        "side_a": anchor_side,
                        "side_b": cand_side,
                        "terrain": terrain,
                        "seed": match_seed,
                        "search_width": search_width,
                        "think_ms": 0,
                    })
                else:
                    tasks.append({
                        "kind": "anchor",
                        "anchor_idx": anchor_idx,
                        "slot_a": s_idx,
                        "slot_b": -1,
                        "side_a": cand_side,
                        "side_b": anchor_side,
                        "terrain": terrain,
                        "seed": match_seed,
                        "search_width": search_width,
                        "think_ms": 0,
                    })

    return tasks


def run_ga(
    *,
    generations: int = 45,
    pop_size: int = 12,
    frames_per_side: int = 4,
    cycle_gens: int = 1,
    elites: int = 4,
    replace_per_gen: int = 4,
    anchor_games_per_anchor: int = 4,
    anchor_games_per_squad: Optional[int] = None,
    anchor_weight: float = 0.6,
    search_width: int = 24,
    workers: int = 12,
    seed: int = 42,
    ruleset: Optional[RulesetSpec | Mapping[str, Any] | str | Path] = None,
    resume_from: Optional[str | Path] = None,
    results_out: Optional[str | Path] = None,
    save_outputs: bool = True,
    validate_games: int = 24,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run the full joint Deck + Policy GA tournament (optionally under a variant ruleset)."""
    t_start = time.perf_counter()
    rng = random.Random(seed)
    catalogue, frames, rspec = load_ruleset_data(ruleset)
    ruleset_payload = None if rspec.is_default else rspec.to_dict()
    oh_size = rspec.engine.opening_hand_size
    allow_dups = rspec.engine.allow_duplicate_frames
    pools = build_frame_pools(frames, catalogue)

    # Fresh scratch reference seeds for held-out before-vs-after validation.
    gen0_seeds = seed_population(pop_size, frames_per_side, pools, catalogue, random.Random(seed + 17))
    if oh_size != cardlib.OPENING_HAND_SIZE:
        oh_rng = random.Random(seed + 19)
        for sq in gen0_seeds:
            for u in sq.units:
                u.opening_hand = repair_opening_hand(u.cards, u.opening_hand, oh_rng, expected_size=oh_size)
    prev_history: list[dict[str, Any]] = []
    gen_offset = 0

    if resume_from is not None and Path(resume_from).is_file():
        population, frame_archive, gen_offset, prev_history = _resume_population(
            Path(resume_from), pop_size, frames_per_side, pools, catalogue, rng
        )
        if not allow_dups or oh_size != cardlib.OPENING_HAND_SIZE:
            for sq in population:
                if not allow_dups:
                    seen_fr: set[str] = set()
                    for idx_u, u in enumerate(sq.units):
                        if u.frame in seen_fr:
                            alts = [f for f in sorted(pools) if f not in seen_fr]
                            if alts:
                                nf = rng.choice(alts)
                                sq.units[idx_u] = (
                                    frame_archive[nf][1].clone()
                                    if nf in frame_archive
                                    else UnitGenome(
                                        frame=nf,
                                        cards=(d := build_random_deck(pools[nf], catalogue, rng))[0],
                                        opening_hand=d[1],
                                        role=rng.choice(ROLE_ORDER),
                                        frame_params=_sample_param_dict(FRAME_GENOME_KEYS, rng),
                                    )
                                )
                        seen_fr.add(sq.units[idx_u].frame)
                if oh_size != cardlib.OPENING_HAND_SIZE:
                    for u in sq.units:
                        u.opening_hand = repair_opening_hand(u.cards, u.opening_hand, rng, expected_size=oh_size)
    else:
        population = seed_population(pop_size, frames_per_side, pools, catalogue, rng)
        if oh_size != cardlib.OPENING_HAND_SIZE:
            for sq in population:
                for u in sq.units:
                    u.opening_hand = repair_opening_hand(u.cards, u.opening_hand, rng, expected_size=oh_size)
        gen0_seeds = [s.clone(f"gen0_{i}", 0) for i, s in enumerate(population)]
        frame_archive = {}
        for sq in population:
            for u in sq.units:
                if u.frame not in frame_archive:
                    frame_archive[u.frame] = (-99.0, u.clone())

    # Fixed human-made anchor squads covering all 12 shipped decks (3x4 in 4v4, 4x3 in 3v3).
    anchors = human_anchors_for(frames_per_side)
    if not anchors:
        effective_anchor_games = 0
        effective_per_anchor = 0
    elif anchor_games_per_squad is not None:
        effective_anchor_games = max(0, anchor_games_per_squad)
        effective_per_anchor = 0
    else:
        effective_per_anchor = max(0, anchor_games_per_anchor)
        effective_anchor_games = effective_per_anchor * len(anchors)
    effective_anchor_weight = anchor_weight if effective_anchor_games > 0 else 0.0

    schedule = PermutationSchedule(pop_size, cycle_gens=cycle_gens, seed=seed)
    self_games_per_sq_per_gen = max(1, (2 * (pop_size - 1)) // max(1, cycle_gens))
    self_window = max(24, self_games_per_sq_per_gen * 2)
    anchor_window = max(16, effective_anchor_games * 2)
    for sq in population:
        sq.stats.max_window = self_window
        sq.anchor_stats.max_window = anchor_window

    best_overall: Optional[tuple[float, SquadGenome]] = None
    history: list[dict[str, Any]] = list(prev_history)
    cycle_seen_pairs: set[tuple[int, int]] = set()
    total_games = 0
    next_id = pop_size

    def log(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    self_per_gen = schedule.total_permutations // max(1, cycle_gens)
    anchor_per_gen = pop_size * effective_anchor_games
    anchor_desc = (
        f"{effective_per_anchor}/anchor × {len(anchors)} = {effective_anchor_games}/squad/gen"
        if anchor_games_per_squad is None and anchors
        else f"{effective_anchor_games}/squad/gen"
    )
    log(
        f"[GA] Starting {frames_per_side}v{frames_per_side} joint Deck+Policy GA (ruleset={rspec.name}): "
        f"pop={pop_size}, gens={generations} (offset={gen_offset}), cycle={cycle_gens} "
        f"({self_per_gen} self + {anchor_per_gen} anchor = {self_per_gen + anchor_per_gen} games/gen), "
        f"anchors={len(anchors)} ({anchor_desc}, weight={effective_anchor_weight:.2f}), "
        f"workers={workers}, sw={search_width}, seed={seed}"
    )

    with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init) as ex:
        for gen in range(generations):
            global_gen = gen_offset + gen + 1
            t_gen = time.perf_counter()
            pairings = schedule.pairings_for(gen)
            if gen % cycle_gens == 0:
                cycle_seen_pairs = set()
            cycle_seen_pairs.update(pairings)

            tasks = plan_generation_tasks(
                population,
                pairings,
                anchors,
                gen=gen,
                global_gen=global_gen,
                cycle_gens=cycle_gens,
                anchor_games_per_anchor=effective_per_anchor,
                anchor_games_per_squad=anchor_games_per_squad,
                seed=seed,
                search_width=search_width,
            )
            if ruleset_payload is not None:
                for t in tasks:
                    t["ruleset"] = ruleset_payload

            results = list(ex.map(_eval_match_worker, tasks))
            total_games += len(results)

            # Accumulate rolling stats for squads and per-frame archive scores.
            gen_unit_scores: dict[str, list[tuple[float, UnitGenome]]] = {}
            gen_anchor_margins: list[float] = []
            gen_anchor_scores: list[float] = []
            for task, res in zip(tasks, results):
                vp0, vp1 = res["vp"][0], res["vp"][1]
                s0 = 1.0 if vp0 > vp1 else (0.5 if vp0 == vp1 else 0.0)
                s1 = 1.0 - s0

                if task["kind"] == "anchor":
                    cand_seat = 0 if int(task["slot_a"]) >= 0 else 1
                    sq_idx = int(task["slot_a"]) if cand_seat == 0 else int(task["slot_b"])
                    margin = (vp0 - vp1) if cand_seat == 0 else (vp1 - vp0)
                    sc = s0 if cand_seat == 0 else s1
                    population[sq_idx].anchor_stats.add(
                        margin, sc, res["kills"][cand_seat], res["obj_vp"][cand_seat], res["survivors"][cand_seat]
                    )
                    gen_anchor_margins.append(margin)
                    gen_anchor_scores.append(sc)
                    # Weight anchor games strongly in the per-frame archive.
                    perfs = res["slot_perf"][cand_seat]
                    for u_idx, unit in enumerate(population[sq_idx].units):
                        u_perf = perfs[u_idx] if u_idx < len(perfs) else 0.5
                        u_score = 1.4 * (margin + 1.5 * (sc - 0.5)) + 0.5 * u_perf
                        gen_unit_scores.setdefault(unit.frame, []).append((u_score, unit))
                else:
                    a_idx = int(res["slot_a"])
                    b_idx = int(res["slot_b"])
                    population[a_idx].stats.add(
                        vp0 - vp1, s0, res["kills"][0], res["obj_vp"][0], res["survivors"][0]
                    )
                    population[b_idx].stats.add(
                        vp1 - vp0, s1, res["kills"][1], res["obj_vp"][1], res["survivors"][1]
                    )
                    for seat, sq_idx, margin, sc in (
                        (0, a_idx, vp0 - vp1, s0),
                        (1, b_idx, vp1 - vp0, s1),
                    ):
                        sq = population[sq_idx]
                        perfs = res["slot_perf"][seat]
                        for u_idx, unit in enumerate(sq.units):
                            u_perf = perfs[u_idx] if u_idx < len(perfs) else 0.5
                            u_score = margin + 1.5 * (sc - 0.5) + 0.5 * u_perf
                            gen_unit_scores.setdefault(unit.frame, []).append((u_score, unit))

            # Update per-frame archive using mean performance of each unique unit build.
            for fname, entries in gen_unit_scores.items():
                by_sig: dict[str, list[tuple[float, UnitGenome]]] = {}
                for sc, u in entries:
                    sig = f"{u.role}|{'|'.join(sorted(u.cards))}"
                    by_sig.setdefault(sig, []).append((sc, u))
                for group in by_sig.values():
                    mean_sc = statistics.fmean(sc for sc, _ in group)
                    adj = mean_sc * (len(group) / (len(group) + 1.5))
                    cur_best = frame_archive.get(fname)
                    if cur_best is None or adj > cur_best[0]:
                        frame_archive[fname] = (adj, group[0][1].clone())

            # Rank current population by combined fitness (self-play + human anchors).
            ranked_indices = sorted(
                range(pop_size),
                key=lambda i: population[i].combined_fitness(effective_anchor_weight),
                reverse=True,
            )
            top_sq = population[ranked_indices[0]]
            top_fit = top_sq.combined_fitness(effective_anchor_weight)
            target_self = min(self_window, max(12, self_games_per_sq_per_gen))
            min_self = min(target_self, max(4, (gen + 1) * self_games_per_sq_per_gen))
            if effective_anchor_games > 0:
                target_anch = min(anchor_window, max(6, effective_anchor_games))
                min_anch = min(target_anch, (gen + 1) * effective_anchor_games)
            else:
                min_anch = 0
            if (
                top_sq.stats.games >= min_self
                and top_sq.anchor_stats.games >= min_anch
                and (best_overall is None or top_fit > best_overall[0])
            ):
                snap_champ = top_sq.clone(top_sq.id, top_sq.born_gen)
                snap_champ.stats = copy.deepcopy(top_sq.stats)
                snap_champ.anchor_stats = copy.deepcopy(top_sq.anchor_stats)
                best_overall = (top_fit, snap_champ)

            gen_elapsed = time.perf_counter() - t_gen
            mean_fit = statistics.fmean(
                s.combined_fitness(effective_anchor_weight) for s in population
            )
            live_frames = {u.frame for s in population for u in s.units}
            anchor_sr = statistics.fmean(gen_anchor_scores) if gen_anchor_scores else None
            anchor_vp = statistics.fmean(gen_anchor_margins) if gen_anchor_margins else None
            gen_summary: dict[str, Any] = {
                "gen": global_gen,
                "games": len(results),
                "cyclePermsCovered": len(cycle_seen_pairs),
                "cyclePermsTotal": schedule.total_permutations,
                "topFitness": round(top_fit, 4),
                "meanFitness": round(mean_fit, 4),
                "topVpMargin": round(top_sq.stats.vp_margin, 3),
                "topScoreRate": round(top_sq.stats.score_rate, 3),
                "topAnchorVpMargin": round(top_sq.anchor_stats.vp_margin, 3) if top_sq.anchor_stats.games else None,
                "topAnchorScoreRate": round(top_sq.anchor_stats.score_rate, 3) if top_sq.anchor_stats.games else None,
                "popAnchorScoreRate": round(anchor_sr, 3) if anchor_sr is not None else None,
                "popAnchorVpMargin": round(anchor_vp, 3) if anchor_vp is not None else None,
                "topSquadFrames": [u.frame for u in top_sq.units],
                "topTeamParams": dict(top_sq.team_params),
                "distinctFramesAlive": len(live_frames),
                "seconds": round(gen_elapsed, 2),
            }
            history.append(gen_summary)
            if len(tasks) >= 100 or (gen + 1) % 5 == 0 or gen == 0 or gen == generations - 1:
                anch_str = (
                    f" | vsHuman top={top_sq.anchor_stats.score_rate:.1%}"
                    f"({top_sq.anchor_stats.vp_margin:+.2f}VP) "
                    f"pop={anchor_sr:.1%}({anchor_vp:+.2f}VP)"
                    if anchor_sr is not None and top_sq.anchor_stats.games > 0
                    else ""
                )
                log(
                    f"  gen {global_gen:>2}/{gen_offset + generations} | games={len(results)} "
                    f"cycle={len(cycle_seen_pairs)}/{schedule.total_permutations} | "
                    f"top_fit={top_fit:+.3f} (self {top_sq.stats.score_rate:.1%} {top_sq.stats.vp_margin:+.2f}VP)"
                    f"{anch_str} | frames={len(live_frames)}/{len(pools)} | {gen_elapsed:.1f}s"
                )

            # Checkpoint every 10 generations so long runs preserve progress on disk.
            if (gen + 1) % 10 == 0 and gen < generations - 1 and (results_out is not None or save_outputs):
                ckpt_path = Path(results_out) if results_out is not None else (Path(__file__).resolve().parent / "ga_results.json")
                ckpt_ranked = [population[i] for i in ranked_indices]
                ckpt_champ = best_overall[1] if best_overall is not None else ckpt_ranked[0]
                ckpt_report = {
                    "schema": "netframe.ga-report/1",
                    "checkpoint": True,
                    "config": {
                        "generations": global_gen,
                        "runGenerations": gen + 1,
                        "targetGenerations": gen_offset + generations,
                        "popSize": pop_size,
                        "framesPerSide": frames_per_side,
                        "cycleGens": cycle_gens,
                        "selfGamesPerGen": self_per_gen,
                        "anchorGamesPerAnchor": effective_per_anchor if anchor_games_per_squad is None else None,
                        "anchorGamesPerSquad": effective_anchor_games,
                        "anchorGamesPerGen": anchor_per_gen,
                        "gamesPerGen": self_per_gen + anchor_per_gen,
                        "seed": seed,
                        "resumedFrom": str(resume_from) if resume_from else None,
                    },
                    "totalGames": total_games,
                    "elapsedSeconds": round(time.perf_counter() - t_start, 2),
                    "champion": ckpt_champ.to_dict(),
                    "topSquads": [s.to_dict() for s in ckpt_ranked[:4]],
                    "population": [s.to_dict() for s in ckpt_ranked],
                    "frameChampions": {
                        fname: {"score": round(sc, 4), **unit.to_dict()}
                        for fname, (sc, unit) in sorted(frame_archive.items())
                    },
                    "history": history,
                }
                ckpt_path.parent.mkdir(parents=True, exist_ok=True)
                ckpt_path.write_text(json.dumps(ckpt_report, indent=2) + "\n", encoding="utf-8")

            # Evolve bottom `replace_per_gen` squads (except after final generation).
            if gen < generations - 1:
                survivors = ranked_indices[: max(elites, pop_size - replace_per_gen)]
                to_replace = ranked_indices[len(survivors) :]
                surviving_frames = {
                    u.frame for i in survivors for u in population[i].units
                }
                missing = [f for f in sorted(pools) if f not in surviving_frames]

                def pick_parent() -> SquadGenome:
                    k = min(3, len(survivors))
                    cand = rng.sample(survivors, k)
                    best_i = max(
                        cand,
                        key=lambda i: population[i].combined_fitness(effective_anchor_weight),
                    )
                    return population[best_i]

                for slot_idx in to_replace:
                    pa = pick_parent()
                    pb = pick_parent()
                    child = breed_offspring(
                        pa,
                        pb,
                        child_id=f"g{global_gen}_s{next_id}",
                        gen=gen + 1,
                        total_gens=generations,
                        pools=pools,
                        catalogue=catalogue,
                        frame_archive=frame_archive,
                        missing_frames=missing,
                        rng=rng,
                        allow_duplicate_frames=allow_dups,
                        opening_hand_size=oh_size,
                    )
                    child.born_gen = global_gen
                    child.stats.max_window = self_window
                    child.anchor_stats.max_window = anchor_window
                    next_id += 1
                    population[slot_idx] = child
                    for u in child.units:
                        if u.frame in missing:
                            missing.remove(u.frame)

        # Finalize champion squad: prefer proven high-sample squad over small-sample outlier.
        ranked_final = sorted(
            population,
            key=lambda s: s.combined_fitness(effective_anchor_weight),
            reverse=True,
        )
        final_min_self = min(self_window, max(10, self_games_per_sq_per_gen))
        final_min_anch = min(anchor_window, max(6, effective_anchor_games)) if effective_anchor_games > 0 else 0
        proven_final = [
            s for s in ranked_final
            if s.stats.games >= final_min_self and s.anchor_stats.games >= final_min_anch
        ] or [
            s for s in ranked_final
            if s.stats.games >= 10 and (effective_anchor_games == 0 or s.anchor_stats.games >= 4)
        ] or ranked_final
        champion = proven_final[0]
        if (
            best_overall is not None
            and best_overall[0] > champion.combined_fitness(effective_anchor_weight)
        ):
            champion = best_overall[1]

        # When validating with anchors, de-bias champion selection against winner's curse
        # by running a quick 12-game finalist playoff vs all 3 human anchors on separate seeds
        # before the completely independent held-out sw=48 validation.
        if validate_games > 0 and anchors:
            finalists: list[SquadGenome] = []
            seen_ids: set[str] = set()
            for cand in [*proven_final[:3], *([best_overall[1]] if best_overall is not None else [])]:
                if cand.id not in seen_ids:
                    seen_ids.add(cand.id)
                    finalists.append(cand)
            if len(finalists) > 1:
                playoff_games = max(12, len(anchors) * 4)
                log(
                    f"[GA] Running finalist playoff ({len(finalists)} squads × {playoff_games} "
                    f"anchor games at sw={search_width}) to avoid winner's curse..."
                )
                po_tasks: list[dict[str, Any]] = []
                for f_idx, cand in enumerate(finalists):
                    for g in range(playoff_games):
                        terrain = OBJECTIVE_MIXES[g % len(OBJECTIVE_MIXES)]
                        swap = bool(g % 2)
                        anchor_idx = (g // 2) % len(anchors)
                        pseed = seed * 88883 + 4000 + g
                        if swap:
                            po_tasks.append({
                                "f_idx": f_idx, "slot_a": 1, "slot_b": 0,
                                "side_a": {"kind": "shipped", "decks": anchors[anchor_idx], "preset": "standard", "use_frame_roles": True},
                                "side_b": _squad_payload(cand),
                                "terrain": terrain, "seed": pseed, "search_width": search_width, "think_ms": 0,
                                **({"ruleset": ruleset_payload} if ruleset_payload is not None else {}),
                            })
                        else:
                            po_tasks.append({
                                "f_idx": f_idx, "slot_a": 0, "slot_b": 1,
                                "side_a": _squad_payload(cand),
                                "side_b": {"kind": "shipped", "decks": anchors[anchor_idx], "preset": "standard", "use_frame_roles": True},
                                "terrain": terrain, "seed": pseed, "search_width": search_width, "think_ms": 0,
                                **({"ruleset": ruleset_payload} if ruleset_payload is not None else {}),
                            })
                po_res = list(ex.map(_eval_match_worker, po_tasks))
                best_po: tuple[float, SquadGenome] | None = None
                for f_idx, cand in enumerate(finalists):
                    sub = [r for t, r in zip(po_tasks, po_res) if t["f_idx"] == f_idx]
                    margins, scs = [], []
                    for r in sub:
                        cs = 0 if r["slot_a"] == 0 else 1
                        vc, vo = r["vp"][cs], r["vp"][1 - cs]
                        margins.append(vc - vo)
                        scs.append(1.0 if vc > vo else (0.5 if vc == vo else 0.0))
                    m_vp = statistics.fmean(margins)
                    m_sr = statistics.fmean(scs)
                    po_score = m_vp + 1.5 * (m_sr - 0.5)
                    log(
                        f"    finalist {cand.id} ({[u.frame for u in cand.units]}): "
                        f"score={m_sr:.1%}, VP={m_vp:+.2f}, playoff={po_score:+.3f}"
                    )
                    if best_po is None or po_score > best_po[0]:
                        best_po = (po_score, cand)
                if best_po is not None:
                    champion = best_po[1]
                    log(f"  -> Playoff winner: {champion.id} ({[u.frame for u in champion.units]})")

        # Held-out validation at full search_width=48 on fresh seeds across all 4 terrains
        # and ALL 3 fixed human-made anchor squads (covering all 12 shipped decks!).
        validation: dict[str, Any] = {}
        if validate_games > 0:
            log(f"[GA] Running held-out validation ({validate_games} games each at sw=48)...")
            val_tasks_g0: list[dict[str, Any]] = []
            val_tasks_ship: list[dict[str, Any]] = []
            for g in range(validate_games):
                terrain = OBJECTIVE_MIXES[g % len(OBJECTIVE_MIXES)]
                swap = bool(g % 2)
                g0_opp = gen0_seeds[g % len(gen0_seeds)]
                anchor_idx = (g // 2) % len(anchors) if anchors else 0
                anchor_decks = anchors[anchor_idx] if anchors else list(HUMAN_ANCHOR_SQUADS[0][:frames_per_side])
                vseed = seed * 99991 + 7000 + g
                if swap:
                    val_tasks_g0.append({
                        "slot_a": 1, "slot_b": 0, "anchor_idx": anchor_idx,
                        "side_a": _squad_payload(g0_opp),
                        "side_b": _squad_payload(champion),
                        "terrain": terrain, "seed": vseed, "search_width": 48, "think_ms": 0,
                        **({"ruleset": ruleset_payload} if ruleset_payload is not None else {}),
                    })
                    val_tasks_ship.append({
                        "slot_a": 1, "slot_b": 0, "anchor_idx": anchor_idx,
                        "side_a": {"kind": "shipped", "decks": anchor_decks, "preset": "standard", "use_frame_roles": True},
                        "side_b": _squad_payload(champion),
                        "terrain": terrain, "seed": vseed + 500, "search_width": 48, "think_ms": 0,
                        **({"ruleset": ruleset_payload} if ruleset_payload is not None else {}),
                    })
                else:
                    val_tasks_g0.append({
                        "slot_a": 0, "slot_b": 1, "anchor_idx": anchor_idx,
                        "side_a": _squad_payload(champion),
                        "side_b": _squad_payload(g0_opp),
                        "terrain": terrain, "seed": vseed, "search_width": 48, "think_ms": 0,
                        **({"ruleset": ruleset_payload} if ruleset_payload is not None else {}),
                    })
                    val_tasks_ship.append({
                        "slot_a": 0, "slot_b": 1, "anchor_idx": anchor_idx,
                        "side_a": _squad_payload(champion),
                        "side_b": {"kind": "shipped", "decks": anchor_decks, "preset": "standard", "use_frame_roles": True},
                        "terrain": terrain, "seed": vseed + 500, "search_width": 48, "think_ms": 0,
                        **({"ruleset": ruleset_payload} if ruleset_payload is not None else {}),
                    })

            def summarise_val(res_list: list[dict[str, Any]]) -> dict[str, Any]:
                margins: list[float] = []
                scores_c: list[float] = []
                vp_c: list[float] = []
                vp_o: list[float] = []
                for r in res_list:
                    c_seat = 0 if r["slot_a"] == 0 else 1
                    o_seat = 1 - c_seat
                    vc, vo = r["vp"][c_seat], r["vp"][o_seat]
                    margins.append(vc - vo)
                    vp_c.append(vc)
                    vp_o.append(vo)
                    scores_c.append(1.0 if vc > vo else (0.5 if vc == vo else 0.0))
                return {
                    "games": len(res_list),
                    "scoreRate": round(statistics.fmean(scores_c), 4),
                    "vpMargin": round(statistics.fmean(margins), 3),
                    "championVp": round(statistics.fmean(vp_c), 3),
                    "opponentVp": round(statistics.fmean(vp_o), 3),
                }

            g0_res = list(ex.map(_eval_match_worker, val_tasks_g0))
            ship_res = list(ex.map(_eval_match_worker, val_tasks_ship))
            validation["vsGen0Seeds"] = summarise_val(g0_res)
            validation["vsShippedBaseline"] = summarise_val(ship_res)
            # Per-anchor breakdown across all 3 human-made anchor squads.
            per_anchor: dict[str, Any] = {}
            for a_i in range(len(anchors)):
                subset = [r for t, r in zip(val_tasks_ship, ship_res) if t["anchor_idx"] == a_i]
                if subset:
                    per_anchor[f"anchor_{a_i}"] = {
                        "decks": anchors[a_i],
                        **summarise_val(subset),
                    }
            validation["vsShippedByAnchor"] = per_anchor
            log(
                f"  vs Gen 0 seeds:      score={validation['vsGen0Seeds']['scoreRate']:.1%}, "
                f"VP margin={validation['vsGen0Seeds']['vpMargin']:+.2f}"
            )
            log(
                f"  vs Shipped (all 3):  score={validation['vsShippedBaseline']['scoreRate']:.1%}, "
                f"VP margin={validation['vsShippedBaseline']['vpMargin']:+.2f}"
            )
            for k, v in per_anchor.items():
                log(f"    {k}: score={v['scoreRate']:.1%}, VP margin={v['vpMargin']:+.2f}")

    # Persist evolved per-frame decks (`decks/ga/ga_<slug>.csv`) and learned policies.
    total_gens_done = gen_offset + generations
    exported_decks: dict[str, str] = {}
    if save_outputs:
        cardlib.GA_DECK_DIR.mkdir(parents=True, exist_ok=True)
        store = load_learned_policies(DEFAULT_LEARNED_PATH)
        store.set_team(
            "ga_4v4_champion",
            params=champion.team_params,
            preset_name=DEFAULT_PRESET,
            meta={
                "source": "ga",
                "generations": total_gens_done,
                "framesPerSide": frames_per_side,
                "fitness": round(champion.combined_fitness(effective_anchor_weight), 4),
                "vpMargin": round(champion.stats.vp_margin, 3),
                "scoreRate": round(champion.stats.score_rate, 3),
                **(
                    {
                        "anchorScoreRate": round(champion.anchor_stats.score_rate, 3),
                        "anchorVpMargin": round(champion.anchor_stats.vp_margin, 3),
                    }
                    if champion.anchor_stats.games > 0
                    else {}
                ),
            },
        )
        # Prefer champion's own units for frames in the champion squad if they outscore archive.
        champ_fit = champion.combined_fitness(effective_anchor_weight)
        merged_units: dict[str, tuple[float, UnitGenome]] = dict(frame_archive)
        for u in champion.units:
            cur = merged_units.get(u.frame)
            if cur is None or champ_fit >= cur[0]:
                merged_units[u.frame] = (champ_fit, u)

        for fname in sorted(pools):
            if fname not in merged_units:
                continue
            fit_score, unit = merged_units[fname]
            slug = _frame_slug(fname)
            deck_stem = f"ga_{slug}"
            deck_ref = f"{cardlib.GA_DECK_PREFIX}{deck_stem}"
            csv_path = cardlib.GA_DECK_DIR / f"{deck_stem}.csv"
            csv_path.write_text(
                cardlib.format_deck_csv(unit.cards, unit.opening_hand),
                encoding="utf-8",
            )
            exported_decks[fname] = deck_ref
            meta = {
                "source": "ga",
                "generation": total_gens_done,
                "fitness": round(fit_score, 3),
                "deck": deck_ref,
            }
            store.set_frame(deck_ref, role=unit.role, params=unit.frame_params, meta=meta)
            store.set_frame(fname, role=unit.role, params=unit.frame_params, meta=meta)

        save_learned_policies(store, DEFAULT_LEARNED_PATH)

    elapsed = time.perf_counter() - t_start
    report: dict[str, Any] = {
        "schema": "netframe.ga-report/1",
        "config": {
            "generations": total_gens_done,
            "runGenerations": generations,
            "popSize": pop_size,
            "framesPerSide": frames_per_side,
            "cycleGens": cycle_gens,
            "permutationsPerCycle": schedule.total_permutations,
            "selfGamesPerGen": self_per_gen,
            "anchorGamesPerAnchor": effective_per_anchor if anchor_games_per_squad is None else None,
            "anchorGamesPerSquad": effective_anchor_games,
            "anchorGamesPerGen": anchor_per_gen,
            "gamesPerGen": self_per_gen + anchor_per_gen,
            "elites": elites,
            "replacePerGen": replace_per_gen,
            "anchorWeight": effective_anchor_weight,
            "searchWidth": search_width,
            "seed": seed,
            "ruleset": rspec.to_dict(),
            "resumedFrom": str(resume_from) if resume_from else None,
        },
        "totalGames": total_games,
        "elapsedSeconds": round(elapsed, 2),
        "champion": champion.to_dict(),
        "topSquads": [s.to_dict() for s in ranked_final[:4]],
        "population": [s.to_dict() for s in ranked_final],
        "frameChampions": {
            fname: {
                "score": round(sc, 4),
                "deckRef": exported_decks.get(fname),
                **unit.to_dict(),
            }
            for fname, (sc, unit) in sorted(frame_archive.items())
        },
        "validation": validation,
        "history": history,
    }
    if results_out is not None or save_outputs:
        results_path = Path(results_out) if results_out is not None else (Path(__file__).resolve().parent / "ga_results.json")
        results_path.parent.mkdir(parents=True, exist_ok=True)
        results_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    log(
        f"[GA] Finished {generations} generations ({total_games} "
        f"{frames_per_side}v{frames_per_side} games, total gen={total_gens_done}) in {elapsed:.1f}s."
    )
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m playtest.ai.ga",
        description="Joint Deck + Policy Genetic Algorithm for 4-frame NetFrame tournaments.",
    )
    p.add_argument("--generations", type=int, default=45, help="number of generations to run")
    p.add_argument("--pop-size", type=int, default=12, help="number of squads in the population")
    p.add_argument("--frames", type=int, default=4, help="frames per side (default 4)")
    p.add_argument(
        "--cycle-gens",
        type=int,
        default=1,
        help="generations per full double round-robin cycle (default 1: everyone plays everyone twice each gen)",
    )
    p.add_argument("--elites", type=int, default=4, help="top squads protected each generation")
    p.add_argument("--replace", type=int, default=4, help="bottom squads replaced each generation")
    p.add_argument(
        "--anchor-games-per-anchor",
        type=int,
        default=4,
        help="games per squad against EACH fixed human-made anchor squad per gen (default 4: all 4 maps, 2 per seat)",
    )
    p.add_argument(
        "--anchor-games",
        type=int,
        default=None,
        help="optional override for total anchor games per squad per gen (overrides --anchor-games-per-anchor)",
    )
    p.add_argument("--anchor-weight", type=float, default=0.6, help="weight on vs-human-anchor fitness (0..1)")
    p.add_argument("--search-width", type=int, default=24, help="AI search_width during GA evolution")
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 2))
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--ruleset", default=None, help="optional path to ruleset JSON file (default: current rules)")
    p.add_argument("--resume-from", default=None, help="path to prior ga_results.json to continue evolving")
    p.add_argument("--results-out", default=None, help="optional custom path to write the GA report JSON")
    p.add_argument("--validate-games", type=int, default=24, help="held-out validation games per benchmark")
    p.add_argument("--no-save", action="store_true", help="do not overwrite decks/ga or learned_policies.json")
    p.add_argument("--quiet", action="store_true")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    report = run_ga(
        generations=args.generations,
        pop_size=args.pop_size,
        frames_per_side=args.frames,
        cycle_gens=args.cycle_gens,
        elites=args.elites,
        replace_per_gen=args.replace,
        anchor_games_per_anchor=args.anchor_games_per_anchor,
        anchor_games_per_squad=args.anchor_games,
        anchor_weight=args.anchor_weight,
        search_width=args.search_width,
        workers=args.workers,
        seed=args.seed,
        ruleset=args.ruleset,
        resume_from=args.resume_from,
        results_out=args.results_out,
        save_outputs=not args.no_save,
        validate_games=args.validate_games,
        quiet=args.quiet,
    )
    print(json.dumps({
        "totalGames": report["totalGames"],
        "totalGenerations": report["config"]["generations"],
        "elapsedSeconds": report["elapsedSeconds"],
        "championFrames": [u["frame"] for u in report["champion"]["units"]],
        "championTeamParams": report["champion"]["teamParams"],
        "championStats": report["champion"]["stats"],
        "championAnchorStats": report["champion"].get("anchorStats"),
        "validation": report["validation"],
    }, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

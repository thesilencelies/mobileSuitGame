"""Deckbuilder catalogue, validation, opening-hand suggestion, and storage.

All card and frame definitions come straight from `playtest.engine.cards` so a
CSV balance edit needs zero changes here. Local decks live in the shared
gitignored `local_decks/` folder (`playtest.engine.cards.local_deck_dir`), so
every deck saved locally in the builder is immediately playable in the playtest
app. Repository decks read/write unified `decks/*.csv` files (`card,is_opening_hand`).
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from playtest.engine import cards as cardlib
from playtest.engine.serialize import catalogue_json
from playtest.engine.types import Card, FrameSpec, ZONES

REPO_ROOT = cardlib.REPO_ROOT
OPENING_HAND_SIZE = cardlib.OPENING_HAND_SIZE

# Keywords marking a setup/buff card for opening-hand suggestion (matching
# generate_opening_hands.py).
_BUFF_KEYWORDS = (
    "boosted", "stimmed", "lucid", "extra action", "extra card",
    "allied", "ally", "allies", "this frame gets", "resolve twice",
    "guard break", "gain ", "chooses cards", "reflex", "shield",
)

# Simple LaTeX macro cleanup so card abilities read cleanly on a phone.
_LATEX_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (r"\\fullknockback\{(\d+)\}", r"Knockback \1"),
    (r"\\knockback\{(\d+)\}", r"Knockback \1"),
    (r"\\small(cut|pierce|impact|projectile|energy)x\{(\d+)\}", r"\2 \1"),
    (r"\\small(cut|pierce|impact|projectile|energy)", r"1 \1"),
    (r"\\fullguardbreak", "Guard Break"),
    (r"\\guardbreak", "Guard Break"),
    (r"\\fullclosequarters", "Close Quarters"),
    (r"\\closequarters", "Close Quarters"),
    (r"\\fullcommitted", "Committed"),
    (r"\\committed", "Committed"),
    (r"\\fullfeint", "Feint"),
    (r"\\feint", "Feint"),
    (r"\\fullreload", "Reload"),
    (r"\\reload", "Reload"),
    (r"\\full(stunned|stimmed|dazed|lucid|slowed|boosted|revealed)", lambda m: m.group(1).title()),
    (r"\\(stunned|stimmed|dazed|lucid|slowed|boosted|revealed)", lambda m: m.group(1).title()),
    (r"\\dronetext", "(Drone)"),
    (r"\\\\", " · "),
)


def clean_card_text(text: str) -> str:
    """Turn LaTeX-decorated CSV card text into clean mobile-readable prose."""
    out = (text or "").strip()
    for pattern, repl in _LATEX_REPLACEMENTS:
        out = re.sub(pattern, repl, out)  # type: ignore[arg-type]
    out = re.sub(r"\s+", " ", out).strip()
    out = re.sub(r"\s*·\s*·\s*", " · ", out)
    return out


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", str(name or "").strip()).strip("_")


def _forbids_ranged(frame: FrameSpec) -> bool:
    low = (frame.ability_text or "").lower()
    return "ranged weapons" in low and ("can't" in low or "cannot" in low or "cant" in low)


def frame_to_dict(spec: FrameSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "faction": spec.faction,
        "movement": spec.movement,
        "weaponSlots": spec.weapon_slots,
        "boosterSlots": spec.booster_slots,
        "deckSize": spec.deck_size,
        "armour": dict(spec.armour),
        "ability": clean_card_text(spec.ability_text),
        "rawAbility": spec.ability_text,
        "keywords": sorted(spec.keywords),
        "shield": spec.shield,
        "forbidsRanged": _forbids_ranged(spec),
        "defaultDeckName": cardlib.default_repo_deck_name(spec),
        "standeeUrl": f"/static/frames/{_slug(spec.name)}.png",
    }


def catalogue_payload() -> dict[str, Any]:
    """Full card & frame catalogue structured for the deckbuilder UI."""
    catalogue = cardlib.load_cards()
    frames_map = cardlib.load_frames()
    cards_out = catalogue_json(catalogue)

    for key, card in catalogue.items():
        entry = cards_out[key]
        entry["isRanged"] = card.is_ranged
        entry["isAttack"] = card.is_attack
        entry["frameLock"] = cardlib._frame_lock(card) or ""
        entry["cleanText"] = clean_card_text(card.text)
        entry["maxRange"] = max(
            (card.ranges[z] for z in ZONES if card.attacks[z] > 0),
            default=0,
        )

    # Group weapons and drones by group name.
    groups_map: dict[str, list[Card]] = {}
    for card in catalogue.values():
        if card.card_type in ("weapon", "drone"):
            groups_map.setdefault(card.group, []).append(card)

    weapon_groups: list[dict[str, Any]] = []
    for group_name in sorted(groups_map):
        members = groups_map[group_name]
        card_type = members[0].card_type
        factions = sorted({c.faction for c in members if c.faction})
        locks = sorted({cardlib._frame_lock(c) or "" for c in members if cardlib._frame_lock(c)})
        any_ranged = any(c.is_ranged for c in members)
        any_melee = any(c.is_attack and not c.is_ranged for c in members)
        inits = [i for c in members for i in c.initiative]
        max_range = max(
            (c.ranges[z] for c in members for z in ZONES if c.attacks[z] > 0),
            default=0,
        )
        atk_zones = {z: sum(1 for c in members if c.attacks[z] > 0) for z in ZONES}
        blk_zones = {z: sum(1 for c in members if c.blocks[z] > 0) for z in ZONES}
        weapon_groups.append({
            "group": group_name,
            "cardType": card_type,
            "faction": factions[0] if factions else "",
            "frameLock": locks[0] if locks else "",
            "isRanged": any_ranged,
            "isMelee": any_melee or (not any_ranged and card_type == "weapon"),
            "maxRange": max_range,
            "minInit": min(inits) if inits else 0,
            "maxInit": max(inits) if inits else 0,
            "attackZones": atk_zones,
            "blockZones": blk_zones,
            "cards": [c.key for c in members],
        })

    # Pilots grouped by pilot archetype.
    pilots_map: dict[str, list[str]] = {}
    for card in catalogue.values():
        if card.card_type == "pilot":
            pilots_map.setdefault(card.group, []).append(card.key)
    pilots = [
        {"group": name, "cards": pilots_map[name]}
        for name in sorted(pilots_map)
    ]

    boosters = [c.key for c in catalogue.values() if c.card_type == "booster"]
    frame_cards = [c.key for c in catalogue.values() if c.card_type == "frame"]
    basics = [c.key for c in catalogue.values() if c.card_type == "basic"]

    frames_list = [frame_to_dict(spec) for spec in frames_map.values()]
    frames_by_name = {f["name"]: f for f in frames_list}
    factions = sorted({spec.faction for spec in frames_map.values() if spec.faction})

    return {
        "frames": frames_list,
        "framesByName": frames_by_name,
        "factions": factions,
        "cards": cards_out,
        "weaponGroups": weapon_groups,
        "pilots": pilots,
        "boosters": boosters,
        "frameCards": frame_cards,
        "basics": basics,
        "maxPilotCards": cardlib.MAX_PILOT_CARDS,
        "openingHandSize": OPENING_HAND_SIZE,
    }


def validate_deck_payload(
    frame_name: str,
    card_keys: Sequence[str],
    opening_hand: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate a deck + opening hand and compute live breakdown stats."""
    catalogue = cardlib.load_cards()
    frames_map = cardlib.load_frames()
    spec = frames_map.get(frame_name)

    missing = [k for k in card_keys if k not in catalogue]
    cards = [catalogue[k] for k in card_keys if k in catalogue]

    report = cardlib.validate_deck(cards, spec)
    errors = list(report.errors)
    if missing:
        errors.insert(0, f"unknown cards: {missing}")

    hand_errors = list(cardlib.validate_opening_hand(card_keys, opening_hand))
    hand_missing = [k for k in opening_hand if k not in catalogue]
    if hand_missing:
        hand_errors.insert(0, f"unknown opening hand cards: {hand_missing}")

    weapon_slots = cardlib.weapon_slots_used(cards)
    pilots = [c for c in cards if c.card_type == "pilot"]
    pilot_groups = sorted({c.group for c in pilots})
    boosters = [c for c in cards if c.card_type == "booster"]
    frame_cards = [c for c in cards if c.card_type == "frame"]
    basics = [c for c in cards if c.card_type == "basic"]

    atk_zones = {z: sum(1 for c in cards if c.attacks[z] > 0) for z in ZONES}
    blk_zones = {z: sum(1 for c in cards if c.blocks[z] > 0) for z in ZONES}
    super_blk_zones = {z: sum(1 for c in cards if c.blocks[z] >= 2) for z in ZONES}
    ranged_count = sum(1 for c in cards if c.is_ranged)
    melee_count = sum(1 for c in cards if c.is_attack and not c.is_ranged)
    avg_mv = round(sum(c.movement for c in cards) / len(cards), 2) if cards else 0.0
    inits = [c.initiative[0] for c in cards if c.initiative]
    avg_init = round(sum(inits) / len(inits), 2) if inits else 0.0

    return {
        "frame": spec.name if spec else frame_name,
        "deckLegal": len(errors) == 0,
        "handLegal": len(hand_errors) == 0,
        "legal": len(errors) == 0 and len(hand_errors) == 0,
        "errors": errors,
        "handErrors": hand_errors,
        "stats": {
            "cardCount": len(card_keys),
            "deckSize": spec.deck_size if spec else 0,
            "weaponSlotsUsed": sum(weapon_slots.values()),
            "weaponSlotsMax": spec.weapon_slots if spec else 0,
            "weaponSlotsByGroup": weapon_slots,
            "boosterCount": len(boosters),
            "boosterMax": spec.booster_slots if spec else 0,
            "pilotCount": len(pilots),
            "pilotMax": cardlib.MAX_PILOT_CARDS,
            "pilotGroups": pilot_groups,
            "frameCardCount": len(frame_cards),
            "basicCount": len(basics),
            "handCount": len(opening_hand),
            "handTarget": min(OPENING_HAND_SIZE, spec.deck_size if spec else OPENING_HAND_SIZE),
            "attackZones": atk_zones,
            "blockZones": blk_zones,
            "superBlockZones": super_blk_zones,
            "rangedAttacks": ranged_count,
            "meleeAttacks": melee_count,
            "avgMovement": avg_mv,
            "avgInitiative": avg_init,
        },
    }


def suggest_opening_hand(card_keys: Sequence[str]) -> list[str]:
    """Suggest a 7-card opening hand from the current deck.

    Mirrors `generate_opening_hands.py`:
      - up to 2 boosters
      - up to 2 ranged attacks (longest range first; else fastest melee)
      - up to 3 setup cards (drones, pilot buffs, shields, tokens)
      - backfill from remaining cards (best blockers, then highest movement/init)
    """
    catalogue = cardlib.load_cards()
    pool = [k for k in card_keys if k in catalogue]
    target = min(OPENING_HAND_SIZE, len(pool))
    if target == 0:
        return []

    remaining = list(pool)
    chosen: list[str] = []

    def take(key: str) -> None:
        remaining.remove(key)
        chosen.append(key)

    def max_range(card: Card) -> int:
        return max((card.ranges[z] for z in ZONES if card.attacks[z] > 0), default=0)

    def is_setup(card: Card) -> bool:
        if card.card_type == "drone":
            return True
        low = card.text.lower()
        if "repair" in low and "shield" not in low:
            return False
        if card.card_type in ("pilot", "frame"):
            return any(kw in low for kw in _BUFF_KEYWORDS) or card.persistence != 0
        return False

    # 1. Up to 2 boosters (prefer high initiative + positive movement)
    boosters = sorted(
        [k for k in remaining if catalogue[k].card_type == "booster"],
        key=lambda k: (catalogue[k].movement, catalogue[k].initiative[0]),
        reverse=True,
    )
    for key in boosters[:2]:
        if len(chosen) < target and key in remaining:
            take(key)

    # 2. Up to 2 ranged attacks (longest range first); else fastest attacks
    ranged = sorted(
        [k for k in remaining if catalogue[k].is_ranged],
        key=lambda k: (max_range(catalogue[k]), sum(catalogue[k].attacks.values()), catalogue[k].movement),
        reverse=True,
    )
    if ranged:
        for key in ranged[:2]:
            if len(chosen) < target and key in remaining:
                take(key)
    else:
        attacks = sorted(
            [k for k in remaining if catalogue[k].is_attack],
            key=lambda k: (catalogue[k].movement, catalogue[k].initiative[0], sum(catalogue[k].attacks.values())),
            reverse=True,
        )
        for key in attacks[:2]:
            if len(chosen) < target and key in remaining:
                take(key)

    # 3. Up to 3 setup cards (drones first, then pilot/frame buffs, distinct groups)
    setup_pool = [k for k in remaining if is_setup(catalogue[k])]
    setup_pool.sort(
        key=lambda k: (
            2 if catalogue[k].card_type == "drone" else (1 if catalogue[k].persistence != 0 else 0),
            catalogue[k].initiative[0],
        ),
        reverse=True,
    )
    taken_setup = 0
    for key in setup_pool:
        if taken_setup >= 3 or len(chosen) >= target:
            break
        if key in remaining:
            take(key)
            taken_setup += 1

    # 4. Backfill from remaining cards (best blockers, then mobility/initiative)
    backfill = sorted(
        list(remaining),
        key=lambda k: (
            sum(catalogue[k].blocks.values()),
            catalogue[k].movement,
            catalogue[k].initiative[0],
        ),
        reverse=True,
    )
    for key in backfill:
        if len(chosen) >= target:
            break
        if key in remaining:
            take(key)

    return chosen


# --------------------------------------------------------------------------
# Repository decks (`decks/*.csv` with `card,is_opening_hand`)
# --------------------------------------------------------------------------


def sanitize_repo_deck_stem(raw: str) -> str:
    """Validate and normalize a repo deck filename stem (no path traversal)."""
    text = str(raw or "").strip()
    if text.lower().endswith(".csv"):
        text = text[:-4]
    if not text or "/" in text or "\\" in text or ".." in text:
        raise ValueError(f"invalid deck filename: {raw!r}")
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_-").lower()
    if not slug:
        raise ValueError(f"invalid deck filename: {raw!r}")
    if not slug.startswith("deck_"):
        slug = f"deck_{slug}"
    if slug.startswith(cardlib.NON_FRAME_DECK_PREFIXES) or slug == "frames_deck":
        raise ValueError(f"refusing to overwrite non-frame deck: {slug!r}")
    return slug


def list_repo_decks(deck_dir: Optional[Path] = None) -> list[dict[str, Any]]:
    base = Path(deck_dir) if deck_dir is not None else cardlib.DECK_DIR
    catalogue = cardlib.load_cards()
    frames_map = cardlib.load_frames()
    out: list[dict[str, Any]] = []
    for stem in cardlib.available_decks(base):
        path = base / f"{stem}.csv"
        try:
            entries = cardlib.read_deck_entries(path)
        except OSError:
            continue
        keys = [k for k, _ in entries]
        hand = [k for k, in_hand in entries if in_hand]
        spec = cardlib.frame_for_deck(stem, frames_map)
        missing = [k for k in keys if k not in catalogue]
        cards = [catalogue[k] for k in keys if k in catalogue]
        report = cardlib.validate_deck(cards, spec, deck_name=stem)
        errors = list(report.errors)
        if missing:
            errors.insert(0, f"unknown cards: {missing}")
        hand_errors = list(cardlib.validate_opening_hand(keys, hand)) if hand else []
        out.append({
            "name": stem,
            "filename": f"{stem}.csv",
            "frame": spec.name if spec else None,
            "faction": spec.faction if spec else "",
            "size": len(keys),
            "handSize": len(hand),
            "hasOpeningHand": len(hand) > 0,
            "legal": len(errors) == 0,
            "errors": errors,
            "handErrors": hand_errors,
            "source": "repo",
        })
    return out


def read_repo_deck(
    name: str, deck_dir: Optional[Path] = None
) -> dict[str, Any]:
    base = Path(deck_dir) if deck_dir is not None else cardlib.DECK_DIR
    stem = sanitize_repo_deck_stem(name)
    path = base / f"{stem}.csv"
    if not path.is_file():
        raise FileNotFoundError(f"no such repo deck: {stem}")
    entries = cardlib.read_deck_entries(path)
    keys = [k for k, _ in entries]
    hand = [k for k, in_hand in entries if in_hand]
    frames_map = cardlib.load_frames()
    spec = cardlib.frame_for_deck(stem, frames_map)
    return {
        "name": stem,
        "filename": path.name,
        "frame": spec.name if spec else "",
        "cards": keys,
        "openingHand": hand,
        "source": "repo",
    }


def write_repo_deck(
    name: str,
    cards: Sequence[str],
    opening_hand: Sequence[str] = (),
    *,
    deck_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Write unified `decks/<stem>.csv` with `card,is_opening_hand` columns."""
    base = Path(deck_dir) if deck_dir is not None else cardlib.DECK_DIR
    stem = sanitize_repo_deck_stem(name)
    catalogue = cardlib.load_cards()
    clean_cards = [str(k).strip() for k in cards if str(k).strip()]
    clean_hand = [str(k).strip() for k in opening_hand if str(k).strip()]

    missing = [k for k in clean_cards if k not in catalogue]
    if missing:
        raise ValueError(f"unknown cards in deck: {missing}")
    missing_hand = [k for k in clean_hand if k not in catalogue]
    if missing_hand:
        raise ValueError(f"unknown cards in opening hand: {missing_hand}")

    if clean_hand:
        deck_counts = Counter(clean_cards)
        hand_counts = Counter(clean_hand)
        for key, count in hand_counts.items():
            if count > deck_counts.get(key, 0):
                raise ValueError(
                    f"opening hand has {count}x {key}, but deck only has {deck_counts.get(key, 0)}"
                )

    base.mkdir(parents=True, exist_ok=True)
    deck_file = (base / f"{stem}.csv").resolve()
    deck_file.relative_to(base.resolve())
    deck_file.write_text(
        cardlib.format_deck_csv(clean_cards, clean_hand),
        encoding="utf-8",
    )

    frames_map = cardlib.load_frames()
    spec = cardlib.frame_for_deck(stem, frames_map)
    validation = validate_deck_payload(
        spec.name if spec else "",
        clean_cards,
        clean_hand,
    )
    return {
        "ok": True,
        "name": stem,
        "deckFile": f"decks/{deck_file.name}",
        "handCount": len(clean_hand),
        "frameRecognized": spec.name if spec else None,
        "validation": validation,
    }


# --------------------------------------------------------------------------
# Local decks (`local_decks/`, shared with playtest)
# --------------------------------------------------------------------------


def list_local_decks(local_dir: Optional[Path] = None) -> list[dict[str, Any]]:
    catalogue = cardlib.load_cards()
    frames_map = cardlib.load_frames()
    out: list[dict[str, Any]] = []
    for local in cardlib.available_local_decks(local_dir):
        missing = [k for k in local.cards if k not in catalogue]
        cards = [catalogue[k] for k in local.cards if k in catalogue]
        spec = frames_map.get(local.frame)
        report = cardlib.validate_deck(cards, spec, deck_name=local.deck_ref)
        errors = list(report.errors)
        if missing:
            errors.insert(0, f"unknown cards: {missing}")
        hand_errors = list(cardlib.validate_opening_hand(local.cards, local.opening_hand))
        out.append({
            "id": local.id,
            "deckRef": local.deck_ref,
            "name": local.name,
            "frame": spec.name if spec else local.frame,
            "faction": spec.faction if spec else "",
            "size": len(local.cards),
            "handSize": len(local.opening_hand),
            "legal": len(errors) == 0,
            "handLegal": len(hand_errors) == 0,
            "errors": errors,
            "handErrors": hand_errors,
            "updated": local.updated,
            "source": "local",
        })
    return out


def read_local_deck(
    deck_id: str, local_dir: Optional[Path] = None
) -> dict[str, Any]:
    local = cardlib.load_local_deck(deck_id, local_dir)
    return {
        "schema": "netframe.deck/1",
        "id": local.id,
        "deckRef": local.deck_ref,
        "name": local.name,
        "frame": local.frame,
        "cards": list(local.cards),
        "openingHand": list(local.opening_hand),
        "updated": local.updated,
        "source": "local",
    }


def write_local_deck(
    deck_id: str,
    *,
    name: str,
    frame: str,
    cards: Sequence[str],
    opening_hand: Sequence[str] = (),
    local_dir: Optional[Path] = None,
) -> dict[str, Any]:
    catalogue = cardlib.load_cards()
    frames_map = cardlib.load_frames()
    if frame not in frames_map:
        raise ValueError(f"unknown frame: {frame!r}")
    clean_cards = [str(k).strip() for k in cards if str(k).strip()]
    clean_hand = [str(k).strip() for k in opening_hand if str(k).strip()]
    missing = [k for k in clean_cards if k not in catalogue]
    if missing:
        raise ValueError(f"unknown cards in deck: {missing}")
    missing_hand = [k for k in clean_hand if k not in catalogue]
    if missing_hand:
        raise ValueError(f"unknown cards in opening hand: {missing_hand}")

    saved = cardlib.save_local_deck(
        deck_id or name or frame,
        name=name or deck_id or frame,
        frame=frame,
        cards=clean_cards,
        opening_hand=clean_hand,
        local_dir=local_dir,
    )
    validation = validate_deck_payload(frame, clean_cards, clean_hand)
    return {
        "ok": True,
        "id": saved.id,
        "deckRef": saved.deck_ref,
        "name": saved.name,
        "frame": saved.frame,
        "updated": saved.updated,
        "validation": validation,
    }


def remove_local_deck(deck_id: str, local_dir: Optional[Path] = None) -> bool:
    return cardlib.delete_local_deck(deck_id, local_dir)

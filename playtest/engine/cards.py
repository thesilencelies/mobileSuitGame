"""Card and deck loading, plus deck-legality validation.

Reads the repo-root action CSVs into the frozen `Card` contract from
`types.py`, reads `Frames.csv` into `FrameSpec`, loads `decks/*.csv` and
validates them against the deck-construction rules (rules.tex:812).

CSV quirks this module absorbs (see `simulation/simulate.py` for the same
set of traps in a different shape):

* `Initiative` may be a comma-separated list -- ``Quick Step`` is ``"8,3"``.
* `Movement` may carry an explicit ``+`` sign.
* Blank numeric cells mean 0; ``Pilot actions.csv`` has no attack/block
  columns at all.
* Every pilot card carries an implicit **High block** that is not printed
  in the CSV.
* Keywords live in the `Text` column as LaTeX macros; both ``\\kw`` and
  ``\\fullkw`` contain the bare keyword, so a lowercase substring test
  catches either form.
* `Persistence` is ``0`` (none), an integer turn count, or ``\\infty``.
* `PrintID` of ``0`` means the row is not part of the game.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

from .types import Card, CardType, FrameSpec, ZONES, Zone

# --------------------------------------------------------------------------
# Locations
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
DECK_DIR = REPO_ROOT / "decks"
GA_DECK_DIR = DECK_DIR / "ga"
GA_DECK_PREFIX = "ga:"
LOCAL_DECK_DIR = REPO_ROOT / "local_decks"
LOCAL_DECK_PREFIX = "local:"
OPENING_HAND_SIZE = 7

#: source CSV -> card type. `Basic actions.csv` holds two types; rows whose
#: Group is "Frame" are faction frame cards, everything else is a basic.
CARD_CSVS: Mapping[str, CardType] = {
    "Weapon actions.csv": "weapon",
    "Basic actions.csv": "basic",
    "Booster actions.csv": "booster",
    "Pilot actions.csv": "pilot",
    "Drone actions.csv": "drone",
}

FRAMES_CSV = "Frames.csv"

#: Bare keyword -> the substrings that indicate it in a lowercased Text cell.
_KEYWORD_MARKERS: Mapping[str, tuple[str, ...]] = {
    "feint": ("feint",),
    "guardbreak": ("guardbreak", "guard break"),
    "committed": ("committed",),
    "closequarters": ("closequarters", "close quarters"),
    "knockback": ("knockback",),
    "reload": ("reload",),
    "onhit": ("onhit", "on hit"),
    "flying": ("flying",),
    "shield": ("shield",),
    "deathstrike": ("deathstrike",),
    "exhaust": ("exhaust", "exhausted"),
}

_KNOCKBACK_RE = re.compile(r"knockback[^{(\d]*[{(]?\s*(\d+)")
_SHIELD_RE = re.compile(r"shield\s*[({]?\s*(\d+)")


# --------------------------------------------------------------------------
# Cell parsing
# --------------------------------------------------------------------------


def _to_int(cell: object, default: int = 0) -> int:
    """Parse a CSV cell that should be an integer. Blank -> `default`."""
    if cell is None:
        return default
    text = str(cell).strip().replace("+", "")
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        return default


def parse_initiative(cell: object) -> tuple[int, ...]:
    """`"8,3"` -> `(8, 3)`. A card acts once at each value it still has."""
    text = (str(cell) if cell is not None else "").strip().strip('"')
    if not text:
        return (0,)
    parts = [p.strip() for p in text.split(",") if p.strip()]
    values = tuple(_to_int(p) for p in parts)
    return values or (0,)


def parse_persistence(cell: object) -> Optional[int]:
    """`0`/blank -> 0 (none); `\\infty` -> None (permanent); else turn count."""
    text = (str(cell) if cell is not None else "").strip()
    if not text:
        return 0
    if "infty" in text or "∞" in text:
        return None
    return _to_int(text)


def parse_keywords(text: str) -> frozenset[str]:
    lowered = (text or "").lower()
    return frozenset(
        kw for kw, markers in _KEYWORD_MARKERS.items()
        if any(m in lowered for m in markers)
    )


def parse_knockback(text: str) -> int:
    match = _KNOCKBACK_RE.search((text or "").lower())
    return int(match.group(1)) if match else 0


def _zone_map(row: Mapping[str, str], suffix: str) -> dict[Zone, int]:
    return {z: _to_int(row.get(f"{z}{suffix}")) for z in ZONES}


def _dtype_map(row: Mapping[str, str]) -> dict[Zone, Optional[str]]:
    out: dict[Zone, Optional[str]] = {}
    for z in ZONES:
        raw = (row.get(f"{z}DType") or "").strip().lower()
        out[z] = raw or None
    return out


# --------------------------------------------------------------------------
# Cards
# --------------------------------------------------------------------------


def card_from_row(row: Mapping[str, str], card_type: CardType) -> Optional[Card]:
    """Build one `Card`, or None if the row is blank or `PrintID == 0`."""
    name = (row.get("Name") or "").strip()
    if not name:
        return None
    if _to_int(row.get("PrintID"), default=1) == 0:
        return None

    group = (row.get("Group") or "").strip()
    # `Basic actions.csv` carries the faction frame cards under Group "Frame".
    if card_type == "basic" and group.lower() == "frame":
        card_type = "frame"

    blocks = _zone_map(row, "Block")
    if card_type == "pilot":
        # Not printed in the CSV: every pilot card blocks High (an ordinary
        # block, spent when used -- not a super block).
        blocks["High"] = max(blocks["High"], 1)

    text = (row.get("Text") or "").strip()
    return Card(
        key=f"{group}_{name}",
        name=name,
        group=group,
        faction=(row.get("Faction") or "").strip(),
        card_type=card_type,
        initiative=parse_initiative(row.get("Initiative")),
        movement=_to_int(row.get("Movement")),
        attacks=_zone_map(row, "Attack"),
        ranges=_zone_map(row, "Range"),
        dtypes=_dtype_map(row),
        blocks=blocks,
        text=text,
        keywords=parse_keywords(text),
        knockback=parse_knockback(text),
        persistence=parse_persistence(row.get("Persistence")),
        drone_health=_to_int(row.get("Drone_Health")),
        drone_movement=_to_int(row.get("Drone_MV")),
        image=(row.get("CardImg") or "").strip(),
    )


def load_cards(root: Optional[Path] = None) -> dict[str, Card]:
    """The whole catalogue, keyed by `"{Group}_{Name}"`."""
    base = Path(root) if root is not None else REPO_ROOT
    catalogue: dict[str, Card] = {}
    for filename, card_type in CARD_CSVS.items():
        path = base / filename
        if not path.exists():
            continue
        with open(path, encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                card = card_from_row(row, card_type)
                if card is not None:
                    catalogue[card.key] = card
    return catalogue


def card_fingerprint(card: Card) -> str:
    """Eight hex characters over everything printed on this card.

    The point of it is a saved game. A log played before a balance pass is not
    evidence about the cards as they stand now, and the honest way to say so is
    per card: an edit to one weapon group does not invalidate a game that
    never saw it. So an export carries one of these per card that was in play,
    and `ai.review` diffs them against today's catalogue and names what moved.

    Everything the engine reads off the card goes in, text included -- a
    reworded ability is a different card. Nothing else does: the image path
    changes when art is regenerated and has no bearing on play.
    """
    parts = (
        card.key, card.card_type, card.group, card.faction,
        tuple(card.initiative), card.movement,
        tuple(sorted(card.attacks.items())),
        tuple(sorted(card.ranges.items())),
        tuple(sorted((z, d or "") for z, d in card.dtypes.items())),
        tuple(sorted(card.blocks.items())),
        tuple(sorted(card.keywords)), card.knockback, card.persistence,
        " ".join(card.text.split()),
        card.drone_health, card.drone_movement,
    )
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:8]


def frame_fingerprint(spec: FrameSpec) -> str:
    """The same, for a frame's printed stats. Armour decides every kill."""
    parts = (
        spec.name, spec.faction, spec.movement, spec.weapon_slots,
        spec.booster_slots, spec.deck_size,
        tuple(sorted(spec.armour.items())),
        " ".join(spec.ability_text.split()),
        tuple(sorted(spec.keywords)), spec.shield,
    )
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:8]


def load_frames(root: Optional[Path] = None) -> dict[str, FrameSpec]:
    """Frame stats from `Frames.csv`, keyed by frame name."""
    base = Path(root) if root is not None else REPO_ROOT
    path = base / FRAMES_CSV
    frames: dict[str, FrameSpec] = {}
    if not path.exists():
        return frames
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            name = (row.get("Name") or "").strip()
            if not name or _to_int(row.get("PrintID"), default=1) == 0:
                continue
            ability = (row.get("Abilities") or "").strip()
            lowered = ability.lower()
            keywords = frozenset(
                kw for kw in ("flying", "shield", "deathstrike") if kw in lowered
            )
            shield_match = _SHIELD_RE.search(lowered)
            frames[name] = FrameSpec(
                name=name,
                faction=(row.get("Faction") or "").strip(),
                movement=_to_int(row.get("Movement")),
                weapon_slots=_to_int(row.get("Weapon Slots")),
                booster_slots=_to_int(row.get("Boosters")),
                deck_size=_to_int(row.get("Deck size")),
                armour={
                    "High": _to_int(row.get("Top armour")),
                    "Mid": _to_int(row.get("Side armour")),
                    "Low": _to_int(row.get("Low armour")),
                },
                ability_text=ability,
                keywords=keywords,
                shield=int(shield_match.group(1)) if shield_match else 0,
                image=(row.get("CardImg") or "").strip(),
            )
    return frames


# --------------------------------------------------------------------------
# Local decks (gitignored, shared between builder and playtest)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LocalDeck:
    """One custom deck stored locally on disk (with its frame and opening hand)."""

    id: str
    name: str
    frame: str
    cards: tuple[str, ...]
    opening_hand: tuple[str, ...] = ()
    updated: float = 0.0

    @property
    def deck_ref(self) -> str:
        return f"{LOCAL_DECK_PREFIX}{self.id}"


def is_local_deck_name(name: str) -> bool:
    return str(name or "").startswith(LOCAL_DECK_PREFIX)


def is_ga_deck_name(name: str) -> bool:
    return str(name or "").startswith(GA_DECK_PREFIX)


def ga_deck_path(name: str, ga_dir: Optional[Path] = None) -> Path:
    raw = str(name or "").strip()
    if raw.startswith(GA_DECK_PREFIX):
        raw = raw[len(GA_DECK_PREFIX):]
    if raw.lower().endswith(".csv"):
        raw = raw[:-4]
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError(f"invalid GA deck id: {name!r}")
    base = (Path(ga_dir) if ga_dir is not None else GA_DECK_DIR).resolve()
    target = (base / f"{raw}.csv").resolve()
    target.relative_to(base)
    return target


def available_ga_decks(ga_dir: Optional[Path] = None) -> list[str]:
    """Tracked GA-evolved decks under `decks/ga/*.csv`, returned as `ga:<stem>`."""
    base = Path(ga_dir) if ga_dir is not None else GA_DECK_DIR
    if not base.is_dir():
        return []
    return sorted(f"{GA_DECK_PREFIX}{p.stem}" for p in base.glob("*.csv"))


def local_deck_dir(override: Optional[Path] = None) -> Path:
    if override is not None:
        return Path(override)
    env = os.environ.get("NETFRAME_LOCAL_DECKS_DIR")
    if env:
        return Path(env)
    return LOCAL_DECK_DIR


def sanitize_local_deck_id(raw: str) -> str:
    text = str(raw or "").strip()
    if text.startswith(LOCAL_DECK_PREFIX):
        text = text[len(LOCAL_DECK_PREFIX):]
    if text.lower().endswith(".json"):
        text = text[:-5]
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_-").lower()
    return slug or "custom_deck"


def local_deck_path(deck_id: str, local_dir: Optional[Path] = None) -> Path:
    raw = str(deck_id or "").strip()
    if raw.startswith(LOCAL_DECK_PREFIX):
        raw = raw[len(LOCAL_DECK_PREFIX):]
    if raw.lower().endswith(".json"):
        raw = raw[:-5]
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError(f"invalid local deck id: {deck_id!r}")
    safe = sanitize_local_deck_id(raw)
    base = local_deck_dir(local_dir).resolve()
    target = (base / f"{safe}.json").resolve()
    target.relative_to(base)
    return target


def load_local_deck(
    deck_id: str, local_dir: Optional[Path] = None
) -> LocalDeck:
    path = local_deck_path(deck_id, local_dir)
    if not path.is_file():
        raise FileNotFoundError(f"no such local deck: {deck_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"{path.name}: expected a JSON object")
    cards_raw = data.get("cards") or []
    hand_raw = data.get("openingHand") or data.get("opening_hand") or []
    cards = tuple(
        str(k).strip()[5:] if str(k).strip().startswith("card/") else str(k).strip()
        for k in cards_raw
        if str(k).strip()
    )
    hand = tuple(
        str(k).strip()[5:] if str(k).strip().startswith("card/") else str(k).strip()
        for k in hand_raw
        if str(k).strip()
    )
    did = sanitize_local_deck_id(str(data.get("id") or path.stem))
    name = str(data.get("name") or did).strip() or did
    frame = str(data.get("frame") or "").strip()
    try:
        updated = float(data.get("updated") or path.stat().st_mtime)
    except (TypeError, ValueError, OSError):
        updated = 0.0
    return LocalDeck(
        id=did,
        name=name,
        frame=frame,
        cards=cards,
        opening_hand=hand,
        updated=updated,
    )


def save_local_deck(
    deck_id: str,
    *,
    name: str,
    frame: str,
    cards: Sequence[str],
    opening_hand: Sequence[str] = (),
    local_dir: Optional[Path] = None,
) -> LocalDeck:
    safe_id = sanitize_local_deck_id(deck_id or name)
    base = local_deck_dir(local_dir)
    base.mkdir(parents=True, exist_ok=True)
    target = local_deck_path(safe_id, base)
    clean_name = (name or safe_id).strip() or safe_id
    clean_frame = (frame or "").strip()
    clean_cards = [str(k).strip() for k in cards if str(k).strip()]
    clean_hand = [str(k).strip() for k in opening_hand if str(k).strip()]
    now = time.time()
    payload = {
        "schema": "netframe.deck/1",
        "id": safe_id,
        "name": clean_name,
        "frame": clean_frame,
        "cards": clean_cards,
        "openingHand": clean_hand,
        "updated": now,
    }
    target.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return LocalDeck(
        id=safe_id,
        name=clean_name,
        frame=clean_frame,
        cards=tuple(clean_cards),
        opening_hand=tuple(clean_hand),
        updated=now,
    )


def delete_local_deck(
    deck_id: str, local_dir: Optional[Path] = None
) -> bool:
    try:
        target = local_deck_path(deck_id, local_dir)
    except ValueError:
        return False
    if not target.is_file():
        return False
    target.unlink()
    return True


def available_local_decks(
    local_dir: Optional[Path] = None,
) -> list[LocalDeck]:
    base = local_deck_dir(local_dir)
    if not base.is_dir():
        return []
    found: list[LocalDeck] = []
    for path in sorted(base.glob("*.json")):
        try:
            found.append(load_local_deck(path.stem, base))
        except Exception:
            continue
    found.sort(key=lambda d: (-d.updated, d.name.lower()))
    return found


def default_repo_deck_name(frame: FrameSpec) -> str:
    """Canonical `decks/deck_<faction>_<frame>` stem for a frame."""
    if frame.image:
        stem = Path(frame.image).stem
        if stem:
            return stem if stem.startswith("deck_") else f"deck_{stem}"
    faction_slug = re.sub(r"[^a-z0-9]+", "_", frame.faction.lower()).strip("_")
    frame_slug = re.sub(r"[^a-z0-9]+", "_", frame.name.lower()).strip("_")
    return f"deck_{faction_slug}_{frame_slug}" if faction_slug else f"deck_{frame_slug}"


def _is_deck_header(row: Sequence[str]) -> bool:
    """True for an optional header row like `card,is_opening_hand`."""
    if not row:
        return False
    first = row[0].strip().lower()
    if len(row) >= 2:
        second = row[1].strip().lower()
        if first in ("card", "card_name", "name") and second in (
            "is_opening_hand",
            "opening_hand",
            "hand",
        ):
            return True
    return first in ("card", "card_name")


def _parse_opening_flag(cell: str) -> bool:
    return cell.strip().lower() in ("1", "true", "yes", "y")


def parse_deck_csv(text: str) -> tuple[list[str], list[str]]:
    """Parse a deck CSV into `(cards, opening_hand)`.

    Supports:
    - Unified 2-column format (`card,is_opening_hand`, optional header):
      `Basic_Sprint,1` or `Bruiser_Lockdown,0`
    - Legacy 1-column format (`Group_Name`, one per line) -> empty opening hand
    - Optional `card/` prefix and `#` comment lines.
    """
    cards: list[str] = []
    hand: list[str] = []
    first_data_seen = False
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        raw_key = row[0].strip()
        if not raw_key or raw_key.startswith("#"):
            continue
        if not first_data_seen and _is_deck_header(row):
            first_data_seen = True
            continue
        first_data_seen = True
        key = raw_key[5:] if raw_key.startswith("card/") else raw_key
        in_hand = len(row) >= 2 and _parse_opening_flag(row[1])
        cards.append(key)
        if in_hand:
            hand.append(key)
    return cards, hand


def format_deck_csv(
    cards: Sequence[str], opening_hand: Sequence[str] = ()
) -> str:
    """Serialize `(cards, opening_hand)` to the unified `card,is_opening_hand` CSV.

    For duplicate cards, marks at most as many copies with `1` as appear in
    `opening_hand`.
    """
    remaining = Counter(str(k).strip() for k in opening_hand if str(k).strip())
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["card", "is_opening_hand"])
    for raw in cards:
        key = str(raw).strip()
        if not key:
            continue
        if remaining[key] > 0:
            writer.writerow([key, "1"])
            remaining[key] -= 1
        else:
            writer.writerow([key, "0"])
    return out.getvalue()


def read_deck_entries(path: Path) -> list[tuple[str, bool]]:
    """Read `(card_key, is_opening_hand)` pairs from a deck CSV."""
    entries: list[tuple[str, bool]] = []
    first_data_seen = False
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.reader(fh):
            if not row:
                continue
            raw_key = row[0].strip()
            if not raw_key or raw_key.startswith("#"):
                continue
            if not first_data_seen and _is_deck_header(row):
                first_data_seen = True
                continue
            first_data_seen = True
            key = raw_key[5:] if raw_key.startswith("card/") else raw_key
            in_hand = len(row) >= 2 and _parse_opening_flag(row[1])
            entries.append((key, in_hand))
    return entries


def read_opening_hand(
    deck_name: str,
    deck_dir: Optional[Path] = None,
    local_dir: Optional[Path] = None,
) -> list[str]:
    """Opening hand card keys for a repo deck (`decks/<stem>.csv` where
    `is_opening_hand == 1`), a GA deck (`ga:<stem>`), or a local deck (`local:<id>`)."""
    if is_local_deck_name(deck_name):
        try:
            return list(load_local_deck(deck_name, local_dir).opening_hand)
        except (FileNotFoundError, ValueError):
            return []
    if is_ga_deck_name(deck_name):
        try:
            path = ga_deck_path(deck_name)
        except ValueError:
            return []
        if not path.is_file():
            return []
        return [key for key, in_hand in read_deck_entries(path) if in_hand]
    path = deck_path(deck_name, deck_dir)
    if not path.is_file():
        return []
    return [key for key, in_hand in read_deck_entries(path) if in_hand]


def validate_opening_hand(
    deck_keys: Sequence[str],
    hand_keys: Sequence[str],
    *,
    expected_size: int = OPENING_HAND_SIZE,
) -> tuple[str, ...]:
    """Check that an opening hand has the right size and comes from the deck."""
    errors: list[str] = []
    target = min(expected_size, len(deck_keys)) if deck_keys else expected_size
    if len(hand_keys) != target:
        errors.append(
            f"opening hand has {len(hand_keys)} cards (expected {target})"
        )
    deck_counts = Counter(deck_keys)
    hand_counts = Counter(hand_keys)
    for key in sorted(hand_counts):
        if hand_counts[key] > deck_counts.get(key, 0):
            errors.append(
                f"opening hand lists {hand_counts[key]}x {key} but deck has "
                f"{deck_counts.get(key, 0)}"
            )
    return tuple(errors)


# --------------------------------------------------------------------------
# Decks
# --------------------------------------------------------------------------


def deck_path(name: str, deck_dir: Optional[Path] = None) -> Path:
    """Resolve a deck name (`"aegis_percival"`, `"deck_aegis_percival"`,
    `"deck_aegis_percival.csv"` or a full path) to a file."""
    base = Path(deck_dir) if deck_dir is not None else DECK_DIR
    candidate = Path(name)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    stem = candidate.name
    for guess in (stem, f"{stem}.csv", f"deck_{stem}", f"deck_{stem}.csv"):
        path = base / guess
        if path.exists():
            return path
    return base / stem


def read_deck_keys(path: Path) -> list[str]:
    """Read bare `Group_Name` card keys from a 1- or 2-column deck CSV."""
    return [key for key, _ in read_deck_entries(path)]


def load_deck(
    name: str,
    catalogue: Mapping[str, Card],
    deck_dir: Optional[Path] = None,
    local_dir: Optional[Path] = None,
) -> list[Card]:
    """Load a repo deck CSV, GA deck (`ga:<stem>`), or local deck (`local:<id>`). Unknown keys raise."""
    if is_local_deck_name(name):
        local = load_local_deck(name, local_dir)
        keys: Sequence[str] = local.cards
        source_label = local.deck_ref
    elif is_ga_deck_name(name):
        path = ga_deck_path(name)
        if not path.exists():
            raise FileNotFoundError(f"no such GA deck: {name}")
        keys = read_deck_keys(path)
        source_label = name
    else:
        path = deck_path(name, deck_dir)
        if not path.exists():
            raise FileNotFoundError(f"no such deck: {name}")
        keys = read_deck_keys(path)
        source_label = path.name
    deck: list[Card] = []
    missing: list[str] = []
    for key in keys:
        card = catalogue.get(key)
        if card is None:
            missing.append(key)
        else:
            deck.append(card)
    if missing:
        raise ValueError(f"{source_label}: unknown cards {missing}")
    return deck


def snapshot_deck(
    name: str,
    catalogue: Mapping[str, Card],
    frames: Mapping[str, FrameSpec],
    deck_dir: Optional[Path] = None,
    local_dir: Optional[Path] = None,
) -> dict[str, object]:
    """Capture an immutable, self-contained deck definition for log export/replay.

    Preserves the exact card order and opening-hand order so replaying with
    `GameConfig.deck_definitions` reproduces identical card UIDs and RNG shuffles
    even if the underlying CSV, GA deck, or local deck later changes or is deleted.
    """
    deck = load_deck(name, catalogue, deck_dir=deck_dir, local_dir=local_dir)
    hand = read_opening_hand(name, deck_dir=deck_dir, local_dir=local_dir)
    spec = frame_for_deck(name, frames, local_dir=local_dir)
    out: dict[str, object] = {
        "cards": [card.key for card in deck],
        "openingHand": list(hand),
    }
    if spec is not None:
        out["frame"] = spec.name
    return out


#: Deck files under `decks/` that are not frame decks. Terrain and objective
#: decks are the battlefield's, loaded by `setup.py`, not by `load_deck`.
NON_FRAME_DECK_PREFIXES = ("deck_terrain", "deck_objective")


def available_decks(deck_dir: Optional[Path] = None) -> list[str]:
    """Frame-deck names (not terrain or objective decks, not the frames list)."""
    base = Path(deck_dir) if deck_dir is not None else DECK_DIR
    if not base.exists():
        return []
    return sorted(
        p.stem for p in base.glob("deck_*.csv")
        if not p.stem.startswith(NON_FRAME_DECK_PREFIXES)
    )


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def frame_for_deck(
    deck_name: str,
    frames: Mapping[str, FrameSpec],
    local_dir: Optional[Path] = None,
) -> Optional[FrameSpec]:
    """Resolve a deck's frame -- explicitly for `local:<id>`, or by filename
    for shipped decks (`deck_<faction>_<frame>`).

    The shipped decks name the frame loosely -- `deck_revolution_ripper` is
    `RipperSmasher`, `deck_guild_salaryman` is `J7R-Salaryman` -- so the last
    filename token is matched as a substring of the normalised frame name.
    """
    if is_local_deck_name(deck_name):
        try:
            local = load_local_deck(deck_name, local_dir)
        except (FileNotFoundError, ValueError):
            return None
        if local.frame in frames:
            return frames[local.frame]
        target = _normalise(local.frame)
        if target:
            for spec in frames.values():
                if _normalise(spec.name) == target:
                    return spec
        return None
    stem = Path(deck_name).stem
    if stem.startswith(GA_DECK_PREFIX):
        stem = stem[len(GA_DECK_PREFIX):]
    if stem.startswith("deck_"):
        stem = stem[len("deck_"):]
    token = _normalise(stem.split("_")[-1])
    if not token:
        return None
    best: Optional[FrameSpec] = None
    for spec in frames.values():
        norm = _normalise(spec.name)
        if token and token in norm:
            if best is None or len(norm) < len(_normalise(best.name)):
                best = spec
    return best


# --------------------------------------------------------------------------
# Deck legality (rules.tex:812)
# --------------------------------------------------------------------------

MAX_PILOT_CARDS = 4


@dataclass(frozen=True)
class DeckReport:
    """The outcome of validating one deck against one frame."""

    deck: str
    frame: Optional[str]
    size: int
    errors: tuple[str, ...] = ()

    @property
    def legal(self) -> bool:
        return not self.errors


def weapon_slots_used(deck: Iterable[Card]) -> dict[str, int]:
    """Slots each weapon group consumes.

    "Each weapon is a set of up to 4 attack cards. For each weapon slot you
    can include up to 1 of each card in that weapon" -- so a group needs as
    many slots as the most-duplicated card in it. Drones take a weapon slot.
    """
    per_group: dict[str, Counter] = {}
    for card in deck:
        if card.card_type in ("weapon", "drone"):
            per_group.setdefault(card.group, Counter())[card.key] += 1
    return {group: max(counts.values()) for group, counts in per_group.items()}


def _frame_lock(card: Card) -> Optional[str]:
    """`"Can only be used by X"` in card text, if present."""
    match = re.search(r"can only be used by\s+([^\\\n]+)", card.text, re.I)
    return match.group(1).strip() if match else None


def validate_deck(
    deck: Sequence[Card],
    frame: Optional[FrameSpec],
    *,
    deck_name: str = "",
) -> DeckReport:
    """Check one deck against the deck-construction rules.

    Returns every violation found rather than stopping at the first.
    """
    errors: list[str] = []
    if frame is None:
        return DeckReport(deck_name, None, len(deck), ("no frame identified for deck",))

    # -- exact deck size -------------------------------------------------
    if len(deck) != frame.deck_size:
        errors.append(
            f"deck size {len(deck)} != {frame.name}'s deck size {frame.deck_size}"
        )

    # -- pilot cards -----------------------------------------------------
    pilots = [c for c in deck if c.card_type == "pilot"]
    if len(pilots) > MAX_PILOT_CARDS:
        errors.append(f"{len(pilots)} pilot cards (max {MAX_PILOT_CARDS})")
    pilot_groups = sorted({c.group for c in pilots})
    if len(pilot_groups) > 1:
        errors.append(f"pilot cards from several pilots: {pilot_groups}")
    dupe_pilots = [k for k, n in Counter(c.key for c in pilots).items() if n > 1]
    if dupe_pilots:
        errors.append(f"duplicate pilot cards: {sorted(dupe_pilots)}")

    # -- boosters --------------------------------------------------------
    boosters = [c for c in deck if c.card_type == "booster"]
    if len(boosters) > frame.booster_slots:
        errors.append(
            f"{len(boosters)} booster cards (max {frame.booster_slots})"
        )

    # -- weapons ---------------------------------------------------------
    slots = weapon_slots_used(deck)
    used = sum(slots.values())
    if used > frame.weapon_slots:
        detail = ", ".join(f"{g}x{n}" for g, n in sorted(slots.items()))
        errors.append(
            f"{used} weapon slots used (max {frame.weapon_slots}): {detail}"
        )

    # -- frame cards -----------------------------------------------------
    frame_cards = [c for c in deck if c.card_type == "frame"]
    dupe_frames = [k for k, n in Counter(c.key for c in frame_cards).items() if n > 1]
    if dupe_frames:
        errors.append(f"duplicate frame cards: {sorted(dupe_frames)}")

    # -- faction lock & frame restrictions -------------------------------
    forbid_ranged = "ranged weapons" in (frame.ability_text or "").lower() and (
        "can't" in (frame.ability_text or "").lower()
        or "cannot" in (frame.ability_text or "").lower()
        or "cant" in (frame.ability_text or "").lower()
    )
    for card in sorted({c.key: c for c in deck}.values(), key=lambda c: c.key):
        if card.faction and card.faction != frame.faction:
            errors.append(
                f"{card.key} is {card.faction}-only, frame is {frame.faction}"
            )
        if forbid_ranged and card.card_type in ("weapon", "drone") and card.is_ranged:
            errors.append(
                f"{card.key} is a ranged weapon ({frame.name} cannot use ranged weapons)"
            )
        lock = _frame_lock(card)
        if lock and _normalise(lock) != _normalise(frame.name):
            # The CSV misspells "J7R-Salryman"; accept a near match.
            import difflib

            ratio = difflib.SequenceMatcher(
                None, _normalise(lock), _normalise(frame.name)
            ).ratio()
            if ratio < 0.85:
                errors.append(f"{card.key} can only be used by {lock}")

    return DeckReport(deck_name or "", frame.name, len(deck), tuple(errors))


def validate_all_decks(
    root: Optional[Path] = None, deck_dir: Optional[Path] = None
) -> list[DeckReport]:
    """Validate every shipped `decks/deck_*.csv`."""
    catalogue = load_cards(root)
    frames = load_frames(root)
    reports: list[DeckReport] = []
    for name in available_decks(deck_dir):
        try:
            deck = load_deck(name, catalogue, deck_dir)
        except (ValueError, FileNotFoundError) as exc:
            reports.append(DeckReport(name, None, 0, (str(exc),)))
            continue
        spec = frame_for_deck(name, frames)
        reports.append(validate_deck(deck, spec, deck_name=name))
    return reports


if __name__ == "__main__":  # pragma: no cover - operator convenience
    for report in validate_all_decks():
        status = "OK  " if report.legal else "FAIL"
        print(f"{status} {report.deck} ({report.frame}, {report.size} cards)")
        for err in report.errors:
            print(f"       - {err}")

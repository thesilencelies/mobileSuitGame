"""Declarative ruleset and balance-override specifications for A/B testing.

A `RulesetSpec` lets the engine and the GA A/B harness evaluate proposed rules
or card/frame balance changes without mutating any tracked CSV files:

* **Engine rules (`EngineRules`)**: `turns_per_game`, `base_draw`,
  `actions_per_turn`, `status_magnitude`, `kill_vp`, `objective_vp_scale`,
  `objective_vp_delta`, `opening_hand_size`, and `allow_duplicate_frames`.
* **CSV overlay (`data_dir`)**: optional directory containing modified copies
  of `Frames.csv`, `Weapon actions.csv`, `Basic actions.csv`, etc. Any CSV
  present there replaces the repo-root file; missing files fall back to repo root.
* **Inline balance patches (`frame_overrides`, `card_overrides`)**: per-frame,
  per-card, per-group (`"group:Stun Baton"`), per-type (`"type:booster"`), or
  wildcard (`"*"`, `"faction:Aegis"`) absolute fields and `*_delta` adjustments.
* **Bans (`banned_cards`, `banned_groups`)**: exclude specific cards or weapon/
  pilot groups from the catalogue during a variant test.

All overrides produce fresh frozen `Card` / `FrameSpec` objects and re-parse
card text keywords/knockback cleanly so parsed-text effects stay in sync.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from . import cards as cardlib
from .types import (
    ACTIONS_PER_TURN,
    BASE_DRAW,
    STATUS_MAGNITUDE,
    TURNS_PER_GAME,
    Card,
    FrameSpec,
    ZONES,
)

_SHIELD_RE = re.compile(r"shield\s*[({]?\s*(\d+)")


@dataclass(frozen=True)
class EngineRules:
    """Core game-loop and scoring rules knobs (defaults = current shipped rules)."""

    turns_per_game: int = TURNS_PER_GAME
    base_draw: int = BASE_DRAW
    actions_per_turn: int = ACTIONS_PER_TURN
    status_magnitude: int = STATUS_MAGNITUDE
    kill_vp: int = 1
    objective_vp_scale: float = 1.0
    objective_vp_delta: int = 0
    opening_hand_size: int = cardlib.OPENING_HAND_SIZE
    allow_duplicate_frames: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Optional[Mapping[str, Any]]) -> "EngineRules":
        if not raw:
            return cls()
        return cls(
            turns_per_game=max(1, int(raw.get("turns_per_game", TURNS_PER_GAME))),
            base_draw=max(1, int(raw.get("base_draw", BASE_DRAW))),
            actions_per_turn=max(1, int(raw.get("actions_per_turn", ACTIONS_PER_TURN))),
            status_magnitude=max(0, int(raw.get("status_magnitude", STATUS_MAGNITUDE))),
            kill_vp=int(raw.get("kill_vp", 1)),
            objective_vp_scale=float(raw.get("objective_vp_scale", 1.0)),
            objective_vp_delta=int(raw.get("objective_vp_delta", 0)),
            opening_hand_size=max(1, int(raw.get("opening_hand_size", cardlib.OPENING_HAND_SIZE))),
            allow_duplicate_frames=bool(raw.get("allow_duplicate_frames", True)),
        )

    def scale_objective_vp(self, raw_value: int) -> int:
        """Apply objective VP scaling/delta to a non-zero objective score."""
        if raw_value == 0:
            return 0
        scaled = int(round(raw_value * self.objective_vp_scale)) + self.objective_vp_delta
        return max(0, scaled)


@dataclass(frozen=True)
class RulesetSpec:
    """Complete serializable ruleset definition (engine rules + data overrides)."""

    name: str = "current"
    description: str = ""
    engine: EngineRules = field(default_factory=EngineRules)
    data_dir: Optional[str] = None
    deck_dir: Optional[str] = None
    frame_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    card_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    banned_cards: tuple[str, ...] = ()
    banned_groups: tuple[str, ...] = ()

    @property
    def is_default(self) -> bool:
        return (
            self.engine == EngineRules()
            and not self.data_dir
            and not self.deck_dir
            and not self.frame_overrides
            and not self.card_overrides
            and not self.banned_cards
            and not self.banned_groups
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "engine": self.engine.to_dict(),
            "data_dir": self.data_dir,
            "deck_dir": self.deck_dir,
            "frame_overrides": {k: dict(v) for k, v in self.frame_overrides.items()},
            "card_overrides": {k: dict(v) for k, v in self.card_overrides.items()},
            "banned_cards": list(self.banned_cards),
            "banned_groups": list(self.banned_groups),
        }

    def cache_key(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_dict(
        cls,
        raw: Optional[Mapping[str, Any]],
        *,
        base_dir: Optional[Path] = None,
    ) -> "RulesetSpec":
        if not raw:
            return cls()
        data_dir = raw.get("data_dir")
        if data_dir is not None:
            p = Path(str(data_dir))
            if not p.is_absolute() and base_dir is not None:
                p = (base_dir / p).resolve()
            data_dir = str(p)
        deck_dir = raw.get("deck_dir")
        if deck_dir is not None:
            p = Path(str(deck_dir))
            if not p.is_absolute() and base_dir is not None:
                p = (base_dir / p).resolve()
            deck_dir = str(p)
        return cls(
            name=str(raw.get("name") or "variant"),
            description=str(raw.get("description") or ""),
            engine=EngineRules.from_dict(raw.get("engine")),
            data_dir=data_dir,
            deck_dir=deck_dir,
            frame_overrides={
                str(k): copy.deepcopy(dict(v))
                for k, v in (raw.get("frame_overrides") or {}).items()
                if isinstance(v, Mapping)
            },
            card_overrides={
                str(k): copy.deepcopy(dict(v))
                for k, v in (raw.get("card_overrides") or {}).items()
                if isinstance(v, Mapping)
            },
            banned_cards=tuple(str(x) for x in (raw.get("banned_cards") or ())),
            banned_groups=tuple(str(x) for x in (raw.get("banned_groups") or ())),
        )


DEFAULT_RULESET = RulesetSpec()


def load_ruleset(spec: Optional[RulesetSpec | Mapping[str, Any] | str | Path]) -> RulesetSpec:
    """Coerce `None` / `"current"` / JSON file path / dict / `RulesetSpec`."""
    if spec is None:
        return DEFAULT_RULESET
    if isinstance(spec, RulesetSpec):
        return spec
    if isinstance(spec, Mapping):
        return RulesetSpec.from_dict(spec)
    text = str(spec).strip()
    if not text or text.lower() in ("current", "default", "baseline"):
        return DEFAULT_RULESET
    path = Path(text)
    if not path.is_file():
        # Also allow bare filename inside playtest/ai/rulesets/.
        alt = Path(__file__).resolve().parents[1] / "ai" / "rulesets" / text
        if not alt.is_file() and not text.endswith(".json"):
            alt = alt.with_suffix(".json")
        if alt.is_file():
            path = alt
        else:
            raise FileNotFoundError(f"Ruleset file not found: {spec}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if "name" not in raw:
        raw["name"] = path.stem
    return RulesetSpec.from_dict(raw, base_dir=path.parent)


# --------------------------------------------------------------------------
# Applying overrides to frames and cards
# --------------------------------------------------------------------------


def _matches_frame_selector(selector: str, spec: FrameSpec) -> bool:
    if selector == "*":
        return True
    if selector.startswith("faction:"):
        return spec.faction.lower() == selector.split(":", 1)[1].strip().lower()
    return spec.name == selector


def _patch_frame(spec: FrameSpec, patch: Mapping[str, Any]) -> FrameSpec:
    movement = int(patch["movement"]) if "movement" in patch else spec.movement
    if "movement_delta" in patch:
        movement += int(patch["movement_delta"])
    movement = max(1, movement)

    weapon_slots = int(patch["weapon_slots"]) if "weapon_slots" in patch else spec.weapon_slots
    if "weapon_slots_delta" in patch:
        weapon_slots += int(patch["weapon_slots_delta"])
    weapon_slots = max(1, weapon_slots)

    booster_slots = int(patch["booster_slots"]) if "booster_slots" in patch else spec.booster_slots
    if "booster_slots_delta" in patch:
        booster_slots += int(patch["booster_slots_delta"])
    booster_slots = max(0, booster_slots)

    deck_size = int(patch["deck_size"]) if "deck_size" in patch else spec.deck_size
    if "deck_size_delta" in patch:
        deck_size += int(patch["deck_size_delta"])
    deck_size = max(7, deck_size)

    armour = dict(spec.armour)
    if "armour" in patch and isinstance(patch["armour"], Mapping):
        for z in ZONES:
            if z in patch["armour"]:
                armour[z] = max(1, int(patch["armour"][z]))
    for z, key in (("High", "armour_high"), ("Mid", "armour_mid"), ("Low", "armour_low")):
        if key in patch:
            armour[z] = max(1, int(patch[key]))
    if "armour_delta" in patch:
        delta = int(patch["armour_delta"])
        for z in ZONES:
            armour[z] = max(1, armour[z] + delta)

    ability_text = str(patch["ability_text"]) if "ability_text" in patch else spec.ability_text
    lowered = ability_text.lower()
    if "ability_text" in patch:
        keywords = frozenset(kw for kw in ("flying", "shield", "deathstrike") if kw in lowered)
        shield_match = _SHIELD_RE.search(lowered)
        shield = int(shield_match.group(1)) if shield_match else 0
    else:
        keywords = spec.keywords
        shield = spec.shield

    if "shield" in patch:
        shield = max(0, int(patch["shield"]))
        if shield > 0:
            keywords = keywords | {"shield"}
        else:
            keywords = keywords - {"shield"}
    if "shield_delta" in patch:
        shield = max(0, shield + int(patch["shield_delta"]))
        keywords = (keywords | {"shield"}) if shield > 0 else (keywords - {"shield"})
    if "keywords" in patch:
        keywords = frozenset(str(k).lower() for k in patch["keywords"])

    return replace(
        spec,
        movement=movement,
        weapon_slots=weapon_slots,
        booster_slots=booster_slots,
        deck_size=deck_size,
        armour=armour,
        ability_text=ability_text,
        keywords=keywords,
        shield=shield,
    )


def apply_ruleset_to_frames(
    frames: Mapping[str, FrameSpec],
    ruleset: RulesetSpec,
) -> dict[str, FrameSpec]:
    out = dict(frames)
    if not ruleset.frame_overrides:
        return out
    # Apply wildcards/faction selectors first, then exact frame-name selectors.
    ordered = sorted(
        ruleset.frame_overrides.items(),
        key=lambda kv: (0 if kv[0] == "*" else (1 if ":" in kv[0] else 2)),
    )
    for selector, patch in ordered:
        for name, spec in list(out.items()):
            if _matches_frame_selector(selector, spec):
                out[name] = _patch_frame(spec, patch)
    return out


def _matches_card_selector(selector: str, card: Card) -> bool:
    if selector == "*":
        return True
    if selector.startswith("group:"):
        return card.group.lower() == selector.split(":", 1)[1].strip().lower()
    if selector.startswith("type:"):
        return card.card_type.lower() == selector.split(":", 1)[1].strip().lower()
    if selector.startswith("faction:"):
        return card.faction.lower() == selector.split(":", 1)[1].strip().lower()
    return card.key == selector


def _patch_card(card: Card, patch: Mapping[str, Any]) -> Card:
    initiative = card.initiative
    if "initiative" in patch:
        raw_i = patch["initiative"]
        if isinstance(raw_i, Sequence) and not isinstance(raw_i, (str, bytes)):
            initiative = tuple(int(x) for x in raw_i) or (0,)
        else:
            initiative = (int(raw_i),)
    if "initiative_delta" in patch:
        d = int(patch["initiative_delta"])
        initiative = tuple(x + d for x in initiative)

    movement = int(patch["movement"]) if "movement" in patch else card.movement
    if "movement_delta" in patch:
        movement += int(patch["movement_delta"])

    attacks = dict(card.attacks)
    if "attacks" in patch and isinstance(patch["attacks"], Mapping):
        for z in ZONES:
            if z in patch["attacks"]:
                attacks[z] = max(0, int(patch["attacks"][z]))
    if "attack_delta" in patch:
        d = int(patch["attack_delta"])
        for z in ZONES:
            if attacks[z] > 0:
                attacks[z] = max(0, attacks[z] + d)

    blocks = dict(card.blocks)
    if "blocks" in patch and isinstance(patch["blocks"], Mapping):
        for z in ZONES:
            if z in patch["blocks"]:
                blocks[z] = max(0, int(patch["blocks"][z]))
    if "block_delta" in patch:
        d = int(patch["block_delta"])
        for z in ZONES:
            if blocks[z] > 0:
                blocks[z] = max(0, blocks[z] + d)

    ranges = dict(card.ranges)
    if "ranges" in patch and isinstance(patch["ranges"], Mapping):
        for z in ZONES:
            if z in patch["ranges"]:
                ranges[z] = max(0, int(patch["ranges"][z]))
    if "range_delta" in patch:
        d = int(patch["range_delta"])
        for z in ZONES:
            if ranges[z] > 0:
                ranges[z] = max(0, ranges[z] + d)

    text = str(patch["text"]) if "text" in patch else card.text
    if "text" in patch:
        keywords = cardlib.parse_keywords(text)
        knockback = cardlib.parse_knockback(text)
    else:
        keywords = card.keywords
        knockback = card.knockback

    if "keywords" in patch:
        keywords = frozenset(str(k).lower() for k in patch["keywords"])
    if "add_keywords" in patch:
        keywords = keywords | frozenset(str(k).lower() for k in patch["add_keywords"])
    if "remove_keywords" in patch:
        keywords = keywords - frozenset(str(k).lower() for k in patch["remove_keywords"])
    if "knockback" in patch:
        knockback = max(0, int(patch["knockback"]))

    persistence = card.persistence
    if "persistence" in patch:
        raw_p = patch["persistence"]
        persistence = None if raw_p is None else int(raw_p)

    return replace(
        card,
        initiative=initiative,
        movement=movement,
        attacks=attacks,
        blocks=blocks,
        ranges=ranges,
        text=text,
        keywords=keywords,
        knockback=knockback,
        persistence=persistence,
    )


def apply_ruleset_to_cards(
    catalogue: Mapping[str, Card],
    ruleset: RulesetSpec,
) -> dict[str, Card]:
    banned_cards = set(ruleset.banned_cards)
    banned_groups = {g.lower() for g in ruleset.banned_groups}
    out = {
        k: c for k, c in catalogue.items()
        if k not in banned_cards and c.group.lower() not in banned_groups
    }
    if not ruleset.card_overrides:
        return out
    ordered = sorted(
        ruleset.card_overrides.items(),
        key=lambda kv: (0 if kv[0] == "*" else (1 if ":" in kv[0] else 2)),
    )
    for selector, patch in ordered:
        for key, card in list(out.items()):
            if _matches_card_selector(selector, card):
                out[key] = _patch_card(card, patch)
    return out


def load_ruleset_data(
    ruleset: Optional[RulesetSpec | Mapping[str, Any] | str | Path] = None,
) -> tuple[dict[str, Card], dict[str, FrameSpec], RulesetSpec]:
    """Load `(catalogue, frames, RulesetSpec)` with CSV overlay + inline patches."""
    spec = load_ruleset(ruleset)
    catalogue = cardlib.load_cards()
    frames = cardlib.load_frames()

    if spec.data_dir:
        overlay_root = Path(spec.data_dir)
        if not overlay_root.is_dir():
            raise FileNotFoundError(f"Ruleset data_dir does not exist: {overlay_root}")
        overlay_cards = cardlib.load_cards(overlay_root)
        if overlay_cards:
            catalogue.update(overlay_cards)
        overlay_frames = cardlib.load_frames(overlay_root)
        if overlay_frames:
            frames.update(overlay_frames)

    catalogue = apply_ruleset_to_cards(catalogue, spec)
    frames = apply_ruleset_to_frames(frames, spec)
    return catalogue, frames, spec

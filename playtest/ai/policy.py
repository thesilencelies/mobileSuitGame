"""Two-level AI policy model: Team Policy + Per-Frame Policies.

The playtest AI is split into two cooperating layers:

1. **Per-frame policy (`FramePolicy`)**: tunes an individual frame to its
   strengths via either:
   - a named tactical role (`ROLES`: `balanced`, `bruiser`, `assassin`,
     `sniper`, `objective_holder`, `skirmisher`),
   - a deck's shipped baseline definition (`DECK_BASELINES`),
   - a specially learned parameter vector (`LearnedPolicyStore`, e.g. produced
     by a genetic algorithm or evolutionary search over decks & policies), or
   - explicit custom per-frame parameter overrides.

2. **Team policy (`TeamPolicy`)**: governs squad-wide coordination (`focus_fire`,
   `planning`, `role_synergy`, difficulty preset, search/sampling budget) and
   synthesizes a cohesive strategy *from* each frame's resolved parameters,
   role, and chassis strengths (assigning objectives by archetype fit,
   modulating focus-fire participation, ordering deployment and lanes, and
   choosing bomb/relic carriers).

Everything here serializes cleanly to/from plain JSON dicts so it round-trips
through the HTTP API, exported game transcripts, `playtest.ai.arena`, and
future GA/evolutionary optimization scripts.

Imports only stdlib and `.params` (never engine internals) so the AI isolation
invariant holds.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .params import (
    AIParams,
    DEFAULT_PRESET,
    FRAME_PARAM_NAMES,
    PARAM_BOUNDS,
    TEAM_PARAM_NAMES,
    clamp_param,
    params_from_dict,
    preset,
)

POLICY_SCHEMA_VERSION = "netframe.ai-policies/1"
DEFAULT_LEARNED_PATH = Path(__file__).resolve().parent / "learned_policies.json"

#: Special role tokens accepted in `FramePolicy.role`.
ROLE_DEFAULT = "default"
ROLE_LEARNED = "learned"
ROLE_CUSTOM = "custom"


# --------------------------------------------------------------------------
# Tactical roles (per-frame archetypes)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RoleSpec:
    """One per-frame tactical archetype.

    `scales` multiply the team's baseline parameter value (so lowering
    difficulty or shifting a team slider scales every role coherently).
    `deltas` add to parameters whose baseline default is 0 (`lethality`,
    `contact`, `retreat`), scaled down on beginner presets so weak presets stay
    weak. `team_profile` advertises this role's strategic strengths to the Team
    Policy.
    """

    id: str
    label: str
    short_label: str
    description: str
    scales: Mapping[str, float] = field(default_factory=dict)
    deltas: Mapping[str, float] = field(default_factory=dict)
    team_profile: Mapping[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "shortLabel": self.short_label,
            "description": self.description,
            "scales": dict(self.scales),
            "deltas": dict(self.deltas),
            "teamProfile": dict(self.team_profile),
        }


ROLES: dict[str, RoleSpec] = {
    "balanced": RoleSpec(
        id="balanced",
        label="Balanced",
        short_label="Balanced",
        description="General-purpose baseline weights with no archetype tilt.",
        scales={},
        deltas={},
        team_profile={
            "objective_affinity": 1.0,
            "hunt_affinity": 1.0,
            "focus_affinity": 1.0,
            "frontline": 1.0,
            "carrier_affinity": 1.0,
        },
    ),
    "bruiser": RoleSpec(
        id="bruiser",
        label="Tanky Bruiser",
        short_label="Bruiser",
        description=(
            "Frontline brawler: closes into melee, anchors contested ground, "
            "trades aggressively while holding strong blocks."
        ),
        scales={
            "aggression": 1.2,
            "defense": 1.15,
            "concentration": 1.2,
            "approach": 1.15,
            "standoff": 1.15,
            "los_caution": 0.65,
            "objective_weight": 0.95,
            "elevation": 1.1,
        },
        deltas={
            "contact": 0.35,
            "lethality": 0.35,
        },
        team_profile={
            "objective_affinity": 1.05,
            "hunt_affinity": 1.05,
            "focus_affinity": 1.2,
            "frontline": 1.4,
            "carrier_affinity": 1.15,
        },
    ),
    "assassin": RoleSpec(
        id="assassin",
        label="Fast Assassin",
        short_label="Assassin",
        description=(
            "High-lethality flanker and finisher: hunts soft or stripped "
            "targets, prioritizes tempo bursts and finishing blows."
        ),
        scales={
            "aggression": 1.3,
            "defense": 0.85,
            "concentration": 1.25,
            "approach": 1.2,
            "tempo": 1.25,
            "objective_weight": 0.82,
            "token_greed": 1.15,
            "approach_falloff": 1.08,
        },
        deltas={
            "lethality": 0.95,
            "contact": 0.3,
        },
        team_profile={
            "objective_affinity": 0.72,
            "hunt_affinity": 1.25,
            "focus_affinity": 1.45,
            "frontline": 0.75,
            "carrier_affinity": 0.95,
        },
    ),
    "sniper": RoleSpec(
        id="sniper",
        label="Sniper",
        short_label="Sniper",
        description=(
            "Long-range fire support: takes high ground, enforces standoff "
            "distance, uses cover, and punishes exposed targets."
        ),
        scales={
            "standoff": 1.45,
            "elevation": 1.35,
            "los_caution": 1.45,
            "positioning": 1.15,
            "approach": 0.72,
            "tempo": 1.15,
            "objective_weight": 0.85,
            "token_greed": 1.2,
        },
        deltas={
            "lethality": 0.55,
        },
        team_profile={
            "objective_affinity": 0.65,
            "hunt_affinity": 1.4,
            "focus_affinity": 1.3,
            "frontline": 0.4,
            "carrier_affinity": 0.5,
        },
    ),
    "objective_holder": RoleSpec(
        id="objective_holder",
        label="Objective Holder",
        short_label="Obj Holder",
        description=(
            "Anchors scoring sites: prioritizes holding objectives, guarding "
            "lethal zones, and staying alive to score."
        ),
        scales={
            "objective_weight": 1.3,
            "defense": 1.25,
            "survival": 1.25,
            "positioning": 1.15,
            "aggression": 0.82,
            "approach": 0.75,
            "los_caution": 1.2,
            "token_greed": 0.75,
        },
        deltas={
            "retreat": 0.5,
        },
        team_profile={
            "objective_affinity": 1.55,
            "hunt_affinity": 0.75,
            "focus_affinity": 0.7,
            "frontline": 1.2,
            "carrier_affinity": 1.45,
        },
    ),
    "skirmisher": RoleSpec(
        id="skirmisher",
        label="Skirmisher",
        short_label="Skirmisher",
        description=(
            "Elusive mobile contester: balances objective pressure, cover "
            "discipline, tempo utility, and hit-and-run survivability."
        ),
        scales={
            "positioning": 1.2,
            "objective_weight": 1.12,
            "los_caution": 1.35,
            "survival": 1.15,
            "tempo": 1.2,
            "aggression": 0.95,
        },
        deltas={
            "retreat": 0.4,
            "lethality": 0.25,
        },
        team_profile={
            "objective_affinity": 1.2,
            "hunt_affinity": 1.15,
            "focus_affinity": 0.95,
            "frontline": 0.85,
            "carrier_affinity": 1.3,
        },
    ),
}

ROLE_ORDER: tuple[str, ...] = (
    "balanced",
    "bruiser",
    "assassin",
    "sniper",
    "objective_holder",
    "skirmisher",
)


# --------------------------------------------------------------------------
# Shipped per-deck baseline definitions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DeckPolicyBaseline:
    """Initial baseline role & deck-specific micro-tuning for a shipped deck."""

    deck: str
    frame: str
    role: str
    notes: str = ""
    #: Relative scales on top of the role (small deck-specific nudges).
    scales: Mapping[str, float] = field(default_factory=dict)
    #: Additive nudges on 0-default params (e.g. lethality, retreat).
    deltas: Mapping[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "deck": self.deck,
            "frame": self.frame,
            "role": self.role,
            "notes": self.notes,
            "scales": dict(self.scales),
            "deltas": dict(self.deltas),
        }


DECK_BASELINES: dict[str, DeckPolicyBaseline] = {
    "deck_aegis_hector": DeckPolicyBaseline(
        deck="deck_aegis_hector",
        frame="Hector MkI",
        role="objective_holder",
        notes="5/4/4 armour and a free kept block each turn make Hector a premier site anchor with long-range fire support.",
        scales={"defense": 1.1, "standoff": 1.15, "objective_weight": 1.05},
    ),
    "deck_aegis_percival": DeckPolicyBaseline(
        deck="deck_aegis_percival",
        frame="Percival MkIV",
        role="objective_holder",
        notes="4/4/4 armour, Shield super-blocks, Barricade, Repairs and Attack Dog anchor contested objectives.",
        scales={"tempo": 1.15, "defense": 1.08},
    ),
    "deck_church_elemiah": DeckPolicyBaseline(
        deck="deck_church_elemiah",
        frame="Elemiah",
        role="bruiser",
        notes="Shield 2 plus melee Impact knockback (Hammer/Mace) and Chain control bully enemies off key ground.",
        scales={"approach": 1.05, "elevation": 1.1},
    ),
    "deck_church_hannael": DeckPolicyBaseline(
        deck="deck_church_hannael",
        frame="Hannael",
        role="sniper",
        notes="Flying mobility, Shield 1, Sniper Rifle and Ephemeral Images excel from high-ground sightlines.",
        scales={"elevation": 1.15, "los_caution": 1.1},
    ),
    "deck_collective_adam": DeckPolicyBaseline(
        deck="deck_collective_adam",
        frame="Adam",
        role="assassin",
        notes="Move 5, tight 14-card Specialist combo deck, and initiative bonus pick off exposed or softened frames.",
        scales={"concentration": 1.1},
        deltas={"lethality": 0.2},
    ),
    "deck_collective_fenrir": DeckPolicyBaseline(
        deck="deck_collective_fenrir",
        frame="Fenrir",
        role="assassin",
        notes="Move 6 melee-only hunter with Chainsaw/Halberd finishers and Wunderkid Hyper/Parallel Action tempo.",
        scales={"tempo": 1.15, "approach": 1.1},
        deltas={"lethality": 0.3, "contact": 0.2},
    ),
    "deck_guild_nautilus": DeckPolicyBaseline(
        deck="deck_guild_nautilus",
        frame="VX4-Nautilus",
        role="sniper",
        notes="Double Railgun + Assault Rifle + reduced ranged movement penalty deliver sustained long-range fire.",
        scales={"standoff": 1.1, "concentration": 1.1},
    ),
    "deck_guild_salaryman": DeckPolicyBaseline(
        deck="deck_guild_salaryman",
        frame="J7R-Salaryman",
        role="sniper",
        notes="Extended ranged reach, heavy Cannon/Plasma/Missile battery and Gun Tower summons dominate firing lanes.",
        scales={"tempo": 1.25, "standoff": 1.1},
    ),
    "deck_ouwa_kamikiri": DeckPolicyBaseline(
        deck="deck_ouwa_kamikiri",
        frame="Kamikiri",
        role="bruiser",
        notes="Tight 18-card melee kit with bonus cut Mid damage, Bruiser lockdown, Halberd and Spear pressure.",
        scales={"aggression": 1.08, "concentration": 1.1},
    ),
    "deck_ouwa_kuwagata": DeckPolicyBaseline(
        deck="deck_ouwa_kuwagata",
        frame="Kuwagata",
        role="assassin",
        notes="Hand-mulligan consistency, Wunderkid speed/Hyper tempo, Swarm drones and Greatsword/Great Axe bursts.",
        scales={"tempo": 1.15, "aggression": 1.05},
    ),
    "deck_revolution_flamekin": DeckPolicyBaseline(
        deck="deck_revolution_flamekin",
        frame="Flamekin",
        role="skirmisher",
        notes="2/2/2 glass armour with Repair 2/turn, Deathstrike, Teleport and Ephemeral Images rewards elusive objective play.",
        scales={"survival": 1.2, "los_caution": 1.2, "objective_weight": 1.08},
        deltas={"retreat": 0.25},
    ),
    "deck_revolution_ripper": DeckPolicyBaseline(
        deck="deck_revolution_ripper",
        frame="RipperSmasher",
        role="bruiser",
        notes="Deathstrike, capped movement penalty, Chainsaw, Great Axe, Cannon and Relentless Assault brawl relentlessly.",
        scales={"aggression": 1.1, "tempo": 1.1},
        deltas={"contact": 0.2},
    ),
}

#: Fallback role by frame model name (used for local/custom decks).
FRAME_DEFAULT_ROLES: dict[str, str] = {
    b.frame: b.role for b in DECK_BASELINES.values()
}


def default_role_for(
    deck_name: Optional[str] = None,
    frame_name: Optional[str] = None,
) -> str:
    """Default tactical role for a deck or frame model."""
    if deck_name and deck_name in DECK_BASELINES:
        return DECK_BASELINES[deck_name].role
    if frame_name and frame_name in FRAME_DEFAULT_ROLES:
        return FRAME_DEFAULT_ROLES[frame_name]
    return "balanced"


# --------------------------------------------------------------------------
# Policy configuration dataclasses (serializable / GA-ready)
# --------------------------------------------------------------------------


def _coerce_params(
    raw: Optional[Mapping[str, Any]], *, clamp: bool = False
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(raw, Mapping):
        return out
    for key, val in raw.items():
        if key not in PARAM_BOUNDS:
            continue
        try:
            if clamp:
                out[key] = clamp_param(key, val)
            else:
                kind = PARAM_BOUNDS[key][2]
                out[key] = int(val) if kind == "int" else float(val)
        except (TypeError, ValueError):
            continue
    return out


@dataclass(frozen=True)
class FramePolicy:
    """Per-frame policy specification.

    - `role`: `"default"` (use deck/frame baseline), `"learned"` (use learned
      policy from store if available, else baseline), `"custom"` (base +
      `params`), or any role id in `ROLES`.
    - `params`: optional explicit absolute parameter overrides (typically
      frame-scoped weights; used by manual tuning or GA candidate genomes).
    - `learned_id`: optional named variant inside a learned policy store.
    - `meta`: optional free-form metadata (e.g. `{"generation": 12, "fitness": 1.4}`).
    """

    role: str = ROLE_DEFAULT
    params: Mapping[str, Any] = field(default_factory=dict)
    learned_id: Optional[str] = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role}
        if self.params:
            out["params"] = dict(self.params)
        if self.learned_id:
            out["learnedId"] = self.learned_id
        if self.meta:
            out["meta"] = dict(self.meta)
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "FramePolicy":
        if isinstance(raw, FramePolicy):
            return raw
        if isinstance(raw, str):
            role = raw.strip() or ROLE_DEFAULT
            return cls(role=role)
        if not isinstance(raw, Mapping):
            return cls()
        role = str(raw.get("role") or ROLE_DEFAULT).strip() or ROLE_DEFAULT
        params = _coerce_params(raw.get("params"))
        # Also allow flat frame-parameter keys directly on the object for convenience.
        flat = _coerce_params(
            {k: v for k, v in raw.items() if k in PARAM_BOUNDS}
        )
        merged = {**flat, **params}
        learned_id = raw.get("learnedId") or raw.get("learned_id")
        meta = dict(raw.get("meta") or {}) if isinstance(raw.get("meta"), Mapping) else {}
        return cls(
            role=role,
            params=merged,
            learned_id=(str(learned_id) if learned_id else None),
            meta=meta,
        )


@dataclass(frozen=True)
class TeamPolicy:
    """Overall squad-level AI policy."""

    preset: str = DEFAULT_PRESET
    params: Mapping[str, Any] = field(default_factory=dict)
    #: When False, every frame plays with the exact uniform team AIParams
    #: (legacy single-policy mode; useful for A/B benchmarking in arena).
    use_frame_roles: bool = True

    def resolved_base(self) -> AIParams:
        """Team's baseline `AIParams` before per-frame specialization."""
        base = preset(self.preset)
        if not self.params:
            return base
        return params_from_dict({**base.to_dict(), **dict(self.params)})

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "preset": self.preset,
            "useFrameRoles": self.use_frame_roles,
        }
        if self.params:
            out["params"] = dict(self.params)
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "TeamPolicy":
        if isinstance(raw, TeamPolicy):
            return raw
        if isinstance(raw, AIParams):
            return cls(preset=DEFAULT_PRESET, params=raw.to_dict(), use_frame_roles=True)
        if not isinstance(raw, Mapping):
            return cls()
        preset_name = str(raw.get("preset") or DEFAULT_PRESET)
        nested = raw.get("params") if isinstance(raw.get("params"), Mapping) else {}
        flat = {k: v for k, v in raw.items() if k in PARAM_BOUNDS}
        merged = _coerce_params({**flat, **nested})
        use_roles_raw = raw.get("useFrameRoles", raw.get("use_frame_roles", True))
        if isinstance(use_roles_raw, str):
            use_roles = use_roles_raw.strip().lower() not in ("0", "false", "no", "off")
        else:
            use_roles = bool(use_roles_raw)
        return cls(preset=preset_name, params=merged, use_frame_roles=use_roles)


# --------------------------------------------------------------------------
# Learned policy persistence (for GA / evolutionary optimization)
# --------------------------------------------------------------------------


@dataclass
class LearnedPolicyStore:
    """Disk-backed store of specially learned team & frame policies."""

    team: dict[str, dict[str, Any]] = field(default_factory=dict)
    frames: dict[str, dict[str, Any]] = field(default_factory=dict)

    def frame_entry(
        self,
        deck_name: Optional[str] = None,
        frame_name: Optional[str] = None,
        learned_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Look up a learned frame policy by explicit id, deck name, or frame model."""
        for key in (learned_id, deck_name, frame_name):
            if key and key in self.frames:
                return self.frames[key]
        return None

    def set_frame(
        self,
        key: str,
        *,
        params: Mapping[str, Any],
        role: str = "balanced",
        meta: Optional[Mapping[str, Any]] = None,
    ) -> None:
        entry: dict[str, Any] = {
            "role": role if role in ROLES else "balanced",
            "params": _coerce_params(params),
        }
        if meta:
            entry["meta"] = dict(meta)
        self.frames[str(key)] = entry

    def set_team(
        self,
        key: str,
        *,
        params: Mapping[str, Any],
        preset_name: str = DEFAULT_PRESET,
        meta: Optional[Mapping[str, Any]] = None,
    ) -> None:
        entry: dict[str, Any] = {
            "preset": preset_name,
            "params": _coerce_params(params),
        }
        if meta:
            entry["meta"] = dict(meta)
        self.team[str(key)] = entry

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": POLICY_SCHEMA_VERSION,
            "team": {k: dict(v) for k, v in self.team.items()},
            "frames": {k: dict(v) for k, v in self.frames.items()},
        }

    @classmethod
    def from_dict(cls, raw: Optional[Mapping[str, Any]]) -> "LearnedPolicyStore":
        if not isinstance(raw, Mapping):
            return cls()
        team: dict[str, dict[str, Any]] = {}
        for k, v in (raw.get("team") or {}).items():
            if isinstance(v, Mapping):
                team[str(k)] = {
                    "preset": str(v.get("preset") or DEFAULT_PRESET),
                    "params": _coerce_params(v.get("params") or v),
                    **({"meta": dict(v["meta"])} if isinstance(v.get("meta"), Mapping) else {}),
                }
        frames: dict[str, dict[str, Any]] = {}
        for k, v in (raw.get("frames") or {}).items():
            if isinstance(v, Mapping):
                role = str(v.get("role") or "balanced")
                frames[str(k)] = {
                    "role": role if role in ROLES else "balanced",
                    "params": _coerce_params(v.get("params") or v),
                    **({"meta": dict(v["meta"])} if isinstance(v.get("meta"), Mapping) else {}),
                }
        return cls(team=team, frames=frames)


def load_learned_policies(path: Optional[str | Path] = None) -> LearnedPolicyStore:
    """Load learned policies from disk (returns an empty store if missing/invalid)."""
    target = Path(path) if path is not None else DEFAULT_LEARNED_PATH
    if not target.is_file():
        return LearnedPolicyStore()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return LearnedPolicyStore()
    return LearnedPolicyStore.from_dict(raw)


def save_learned_policies(
    store: LearnedPolicyStore | Mapping[str, Any],
    path: Optional[str | Path] = None,
) -> Path:
    """Write learned policies to disk as formatted JSON."""
    target = Path(path) if path is not None else DEFAULT_LEARNED_PATH
    payload = (
        store.to_dict()
        if isinstance(store, LearnedPolicyStore)
        else LearnedPolicyStore.from_dict(store).to_dict()
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


# --------------------------------------------------------------------------
# Resolved per-frame policy + Team/Frame bundle
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedFramePolicy:
    """Final effective policy for one frame instance during play."""

    params: AIParams
    role: str
    role_spec: RoleSpec
    #: Where the tuning came from: "uniform", "baseline", "role", "learned", "custom".
    source: str
    #: Strategic affinities read by the Team Policy (synthesizes role + effective params).
    objective_affinity: float
    hunt_affinity: float
    focus_affinity: float
    frontline: float
    carrier_affinity: float

    def summary(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "roleLabel": self.role_spec.label,
            "source": self.source,
            "affinities": {
                "objective": round(self.objective_affinity, 3),
                "hunt": round(self.hunt_affinity, 3),
                "focus": round(self.focus_affinity, 3),
                "frontline": round(self.frontline, 3),
                "carrier": round(self.carrier_affinity, 3),
            },
        }


def _apply_role_adjustments(
    base: AIParams,
    scales: Mapping[str, float],
    deltas: Mapping[str, float],
) -> AIParams:
    """Apply multiplicative scales and additive deltas on top of `base`."""
    data = base.to_dict()
    # On beginner-like weak presets (high temperature / zero caution), scale
    # additive tactical deltas down so beginner stays beginner.
    delta_scale = 0.25 if base.temperature >= 2.5 else 1.0
    for key, mult in scales.items():
        if key not in PARAM_BOUNDS:
            continue
        data[key] = clamp_param(key, float(data[key]) * float(mult))
    for key, add in deltas.items():
        if key not in PARAM_BOUNDS:
            continue
        data[key] = clamp_param(key, float(data[key]) + float(add) * delta_scale)
    return AIParams(**data)


def _derive_affinities(
    effective: AIParams,
    role_spec: RoleSpec,
    *,
    is_custom_or_learned: bool,
) -> tuple[float, float, float, float, float]:
    """Synthesize team-level affinities from both the role and actual params.

    When a frame carries a learned GA genome (or manual parameter overrides),
    the team policy reads its actual effective parameter ratios so the squad
    coordinates around the frame's *learned* strengths, not merely its label.
    """
    defaults = AIParams()
    tp = role_spec.team_profile

    def ratio(name: str, lo: float = 0.5, hi: float = 1.8) -> float:
        base = float(getattr(defaults, name))
        cur = float(getattr(effective, name))
        if base <= 1e-6:
            return 1.0
        return max(lo, min(hi, cur / base))

    # Continuous signals derived straight from effective AIParams:
    obj_sig = (
        0.55 * ratio("objective_weight")
        + 0.25 * ratio("defense")
        + 0.20 * ratio("survival")
    )
    hunt_sig = (
        0.45 * ratio("token_greed")
        + 0.35 * ratio("aggression")
        + 0.20 * ratio("standoff")
    )
    focus_sig = (
        0.45 * ratio("aggression")
        + 0.25 * ratio("concentration")
        + 0.15 * ratio("approach")
        + 0.15 * (1.0 + min(0.8, 0.35 * float(effective.lethality)))
    )
    front_sig = (
        0.40 * ratio("approach")
        + 0.30 * ratio("defense")
        + 0.30 * (1.0 / max(0.55, ratio("standoff")))
    )
    carrier_sig = (
        0.40 * ratio("objective_weight")
        + 0.35 * ratio("defense")
        + 0.25 * ratio("survival")
    )

    # Blend role prior with continuous param signals; learned/custom vectors
    # lean heavier on their actual parameter values.
    w_sig = 0.7 if is_custom_or_learned else 0.45
    w_role = 1.0 - w_sig

    def mix(role_key: str, sig: float) -> float:
        prior = float(tp.get(role_key, 1.0))
        val = w_role * prior + w_sig * sig
        return max(0.35, min(2.0, val))

    return (
        mix("objective_affinity", obj_sig),
        mix("hunt_affinity", hunt_sig),
        mix("focus_affinity", focus_sig),
        mix("frontline", front_sig),
        mix("carrier_affinity", carrier_sig),
    )


@dataclass
class PolicyBundle:
    """Complete two-level AI configuration for one seat.

    Combines a `TeamPolicy` with per-frame policies addressable by squad slot
    index (handling duplicate frames cleanly), deck name, or frame id/name.
    """

    team: TeamPolicy = field(default_factory=TeamPolicy)
    #: Indexed by squad slot (0, 1, 2, ...). Takes precedence over deck/frame maps.
    frame_slots: list[FramePolicy] = field(default_factory=list)
    #: Keyed by deck name (e.g. "deck_aegis_percival") or frame name/id.
    by_name: dict[str, FramePolicy] = field(default_factory=dict)
    #: Optional deck names in squad slot order, supplied by server/arena.
    deck_names: list[str] = field(default_factory=list)
    #: Optional path to a learned policies JSON file (None -> default path).
    learned_path: Optional[str] = None

    def team_params(self) -> AIParams:
        return self.team.resolved_base()

    def resolve_frame(
        self,
        *,
        frame_id: Optional[str] = None,
        frame_name: Optional[str] = None,
        slot_index: Optional[int] = None,
        deck_name: Optional[str] = None,
        learned_store: Optional[LearnedPolicyStore] = None,
    ) -> ResolvedFramePolicy:
        """Resolve the effective parameters & strategic affinities for one frame."""
        base = self.team_params()
        if deck_name is None and slot_index is not None and 0 <= slot_index < len(self.deck_names):
            deck_name = self.deck_names[slot_index]

        # Find the most specific FramePolicy configured for this frame.
        fp: Optional[FramePolicy] = None
        if frame_id and frame_id in self.by_name:
            fp = self.by_name[frame_id]
        elif slot_index is not None and 0 <= slot_index < len(self.frame_slots):
            fp = self.frame_slots[slot_index]
        elif deck_name and deck_name in self.by_name:
            fp = self.by_name[deck_name]
        elif frame_name and frame_name in self.by_name:
            fp = self.by_name[frame_name]

        # Legacy uniform single-policy mode when roles are disabled AND no
        # explicit per-frame policy override was supplied.
        if not self.team.use_frame_roles and fp is None:
            spec = ROLES["balanced"]
            return ResolvedFramePolicy(
                params=base,
                role="balanced",
                role_spec=spec,
                source="uniform",
                objective_affinity=1.0,
                hunt_affinity=1.0,
                focus_affinity=1.0,
                frontline=1.0,
                carrier_affinity=1.0,
            )

        requested_role = fp.role if fp is not None else ROLE_DEFAULT
        explicit_params = dict(fp.params) if fp is not None else {}
        learned_id = fp.learned_id if fp is not None else None
        baseline = DECK_BASELINES.get(deck_name) if deck_name else None

        source = "role"
        effective = base
        resolved_role = "balanced"

        if requested_role == ROLE_LEARNED or learned_id:
            store = learned_store if learned_store is not None else load_learned_policies(self.learned_path)
            learned_entry = store.frame_entry(
                deck_name=deck_name, frame_name=frame_name, learned_id=learned_id
            )
            if learned_entry is not None:
                resolved_role = str(learned_entry.get("role") or default_role_for(deck_name, frame_name))
                if resolved_role not in ROLES:
                    resolved_role = "balanced"
                lparams = _coerce_params(learned_entry.get("params"))
                effective = params_from_dict({**base.to_dict(), **lparams})
                source = "learned"
            else:
                # Fall back cleanly to the deck's baseline role if no learned entry exists.
                requested_role = ROLE_DEFAULT

        if source != "learned":
            if requested_role == ROLE_DEFAULT:
                resolved_role = default_role_for(deck_name, frame_name)
                spec = ROLES.get(resolved_role, ROLES["balanced"])
                effective = _apply_role_adjustments(base, spec.scales, spec.deltas)
                if baseline is not None and (baseline.scales or baseline.deltas):
                    effective = _apply_role_adjustments(effective, baseline.scales, baseline.deltas)
                source = "baseline"
            elif requested_role == ROLE_CUSTOM:
                resolved_role = default_role_for(deck_name, frame_name)
                effective = base
                source = "custom"
            else:
                resolved_role = requested_role if requested_role in ROLES else "balanced"
                spec = ROLES[resolved_role]
                effective = _apply_role_adjustments(base, spec.scales, spec.deltas)
                source = "role"

        if explicit_params:
            effective = params_from_dict({**effective.to_dict(), **explicit_params})
            source = "custom" if source != "learned" else "learned"

        spec = ROLES.get(resolved_role, ROLES["balanced"])
        obj_a, hunt_a, focus_a, front_a, carrier_a = _derive_affinities(
            effective,
            spec,
            is_custom_or_learned=(source in ("learned", "custom")),
        )
        return ResolvedFramePolicy(
            params=effective,
            role=resolved_role,
            role_spec=spec,
            source=source,
            objective_affinity=obj_a,
            hunt_affinity=hunt_a,
            focus_affinity=focus_a,
            frontline=front_a,
            carrier_affinity=carrier_a,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a backward-compatible `aiParams` JSON dict."""
        out: dict[str, Any] = {
            **self.team.params,
            "preset": self.team.preset,
            "useFrameRoles": self.team.use_frame_roles,
        }
        if self.frame_slots:
            out["framePolicies"] = [fp.to_dict() for fp in self.frame_slots]
        if self.by_name:
            out["framePoliciesByName"] = {
                k: fp.to_dict() for k, fp in self.by_name.items()
            }
        if self.deck_names:
            out["aiDecks"] = list(self.deck_names)
        if self.learned_path:
            out["learnedPath"] = self.learned_path
        return out

    @classmethod
    def from_input(
        cls,
        raw: Any,
        *,
        decks: Optional[Sequence[str]] = None,
    ) -> "PolicyBundle":
        """Build a `PolicyBundle` from `PolicyBundle`, `AIParams`, or a loose dict.

        Accepts both legacy flat `aiParams` dicts (`{"preset": "veteran",
        "aggression": 1.5}`) and nested two-level payloads (`{"teamPolicy": ...,
        "framePolicies": [...], "framePoliciesByName": {...}}`).
        """
        if isinstance(raw, PolicyBundle):
            if decks and not raw.deck_names:
                return PolicyBundle(
                    team=raw.team,
                    frame_slots=list(raw.frame_slots),
                    by_name=dict(raw.by_name),
                    deck_names=list(decks),
                    learned_path=raw.learned_path,
                )
            return raw
        if isinstance(raw, AIParams):
            # Explicit AIParams instance passed programmatically: preserve
            # exact weights unless roles were requested.
            return cls(
                team=TeamPolicy(
                    preset=DEFAULT_PRESET,
                    params=raw.to_dict(),
                    use_frame_roles=False,
                ),
                deck_names=list(decks or ()),
            )
        if not isinstance(raw, Mapping):
            return cls(deck_names=list(decks or ()))

        team_raw = raw.get("teamPolicy") or raw.get("team_policy") or raw.get("team")
        if isinstance(team_raw, Mapping):
            merged_team = dict(raw)
            merged_team.update(team_raw)
            team = TeamPolicy.from_dict(merged_team)
        else:
            team = TeamPolicy.from_dict(raw)

        slots: list[FramePolicy] = []
        by_name_from_slots: dict[str, FramePolicy] = {}
        raw_slots = raw.get("framePolicies")
        if raw_slots is None:
            raw_slots = raw.get("frame_policies")
        if isinstance(raw_slots, Sequence) and not isinstance(raw_slots, (str, bytes)):
            slots = [FramePolicy.from_dict(item) for item in raw_slots]
        elif isinstance(raw_slots, Mapping):
            # Allow dict form in `framePolicies` keyed by deck/frame name.
            by_name_from_slots = {
                str(k): FramePolicy.from_dict(v) for k, v in raw_slots.items()
            }

        by_name: dict[str, FramePolicy] = dict(by_name_from_slots)
        raw_by_name = raw.get("framePoliciesByName") or raw.get("frame_policies_by_name") or raw.get("frames")
        if isinstance(raw_by_name, Mapping):
            for k, v in raw_by_name.items():
                by_name[str(k)] = FramePolicy.from_dict(v)

        deck_list = list(decks) if decks else [
            str(d) for d in (raw.get("aiDecks") or raw.get("decks") or ())
        ]
        learned_path = raw.get("learnedPath") or raw.get("learned_path")
        return cls(
            team=team,
            frame_slots=slots,
            by_name=by_name,
            deck_names=deck_list,
            learned_path=(str(learned_path) if learned_path else None),
        )


# --------------------------------------------------------------------------
# Genetic Algorithm / Evolutionary Optimizer Helpers
# --------------------------------------------------------------------------

#: Ordered parameter keys for flat numeric genomes (excludes compute budgets).
TEAM_GENOME_KEYS: tuple[str, ...] = (
    "focus_fire",
    "planning",
    "role_synergy",
)
FRAME_GENOME_KEYS: tuple[str, ...] = FRAME_PARAM_NAMES


def genome_bounds(keys: Sequence[str]) -> list[tuple[float, float]]:
    """`(min, max)` bounds for each gene in `keys`."""
    return [(PARAM_BOUNDS[k][0], PARAM_BOUNDS[k][1]) for k in keys]


def encode_frame_genome(params: AIParams | Mapping[str, Any]) -> list[float]:
    """Encode frame-level parameters into a flat numeric vector for GA use."""
    src = params.to_dict() if isinstance(params, AIParams) else dict(params)
    defaults = AIParams().to_dict()
    return [float(src.get(k, defaults[k])) for k in FRAME_GENOME_KEYS]


def decode_frame_genome(
    vector: Sequence[float],
    *,
    role: str = "balanced",
    meta: Optional[Mapping[str, Any]] = None,
) -> FramePolicy:
    """Decode a flat GA vector back into a clamped `FramePolicy`."""
    if len(vector) != len(FRAME_GENOME_KEYS):
        raise ValueError(
            f"expected {len(FRAME_GENOME_KEYS)} frame genes, got {len(vector)}"
        )
    params = {
        k: clamp_param(k, v)
        for k, v in zip(FRAME_GENOME_KEYS, vector)
        if not math.isnan(float(v))
    }
    return FramePolicy(role=role, params=params, meta=dict(meta or {}))


def encode_team_genome(params: AIParams | Mapping[str, Any]) -> list[float]:
    """Encode team-level strategy parameters into a flat numeric vector."""
    src = params.to_dict() if isinstance(params, AIParams) else dict(params)
    defaults = AIParams().to_dict()
    return [float(src.get(k, defaults[k])) for k in TEAM_GENOME_KEYS]


def decode_team_genome(
    vector: Sequence[float],
    *,
    preset_name: str = DEFAULT_PRESET,
    use_frame_roles: bool = True,
) -> TeamPolicy:
    """Decode a flat GA vector back into a clamped `TeamPolicy`."""
    if len(vector) != len(TEAM_GENOME_KEYS):
        raise ValueError(
            f"expected {len(TEAM_GENOME_KEYS)} team genes, got {len(vector)}"
        )
    params = {
        k: clamp_param(k, v)
        for k, v in zip(TEAM_GENOME_KEYS, vector)
        if not math.isnan(float(v))
    }
    return TeamPolicy(
        preset=preset_name,
        params=params,
        use_frame_roles=use_frame_roles,
    )


# --------------------------------------------------------------------------
# Schema summary for GET /api/ai/params and GET /api/ai/policies
# --------------------------------------------------------------------------


def policy_schema(learned_path: Optional[str | Path] = None) -> dict[str, Any]:
    """Everything the UI needs to render team + per-frame role/learned controls."""
    store = load_learned_policies(learned_path)
    learned_frames = {
        k: {
            "role": v.get("role", "balanced"),
            "params": dict(v.get("params") or {}),
            "meta": dict(v.get("meta") or {}),
        }
        for k, v in store.frames.items()
    }
    learned_team = {
        k: {
            "preset": v.get("preset", DEFAULT_PRESET),
            "params": dict(v.get("params") or {}),
            "meta": dict(v.get("meta") or {}),
        }
        for k, v in store.team.items()
    }
    baselines: dict[str, Any] = {}
    for deck_name, base in DECK_BASELINES.items():
        entry = base.to_dict()
        entry["hasLearned"] = (
            deck_name in learned_frames or base.frame in learned_frames
        )
        baselines[deck_name] = entry
    return {
        "roles": [ROLES[rid].to_dict() for rid in ROLE_ORDER],
        "deckBaselines": baselines,
        "frameDefaultRoles": dict(FRAME_DEFAULT_ROLES),
        "learnedPolicies": {
            "team": learned_team,
            "frames": learned_frames,
        },
        "teamParamNames": list(TEAM_PARAM_NAMES),
        "frameParamNames": list(FRAME_PARAM_NAMES),
    }

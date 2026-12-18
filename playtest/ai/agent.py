"""The AI seat.

`Agent.act(view)` takes **only** the dict `view_for(state, seat)` returns and
gives back one `Command`. It never sees a `GameState`, so it cannot read the
opponent's hand, deck order or face-down commitments even by accident: those
keys are not in its input. Planning stays simultaneous because the agent
commits its two cards from a view in which the other seat's `pending` is just
`{"waiting": true}`.

What it knows about the opponent, it knows the way a player does:

* the public card list (deck construction is faction-locked, so the frame's
  faction bounds what can be in its deck);
* every card of theirs that has been revealed -- resolved, face up while
  resolving, spent blocking, or set aside -- accumulated across the game from
  the views it has been handed and from the shared event log.

Decisions, in the order the engine asks for them: `commit_actions`,
`resolve_order`, `move`, `attack_target`, `choose_block`, `effect_choice`,
`echo_card`.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field, replace
from itertools import combinations
from typing import Any, Mapping, Optional, Sequence

from ..engine.types import ACTIONS_PER_TURN, Command, Pos, ZONES
from .params import AIParams, params_from_dict
from .policy import (
    LearnedPolicyStore,
    PolicyBundle,
    ResolvedFramePolicy,
    load_learned_policies,
)
from . import scoring as S
from .view import Catalogue, CardInfo, FrameView, Snapshot, build_board

_RESOLVES_RE = re.compile(r"^(?P<who>.+?) resolves (?P<key>.+?) \(initiative")
_BLOCKS_RE = re.compile(r"^(?P<who>.+?) blocks with (?P<key>.+?) \((?:kept|discarded)\)")

#: Quantile of the faction card pool that counts as the opponent's peak hit on
#: a zone, before anything of theirs has been seen. The plain maximum is the
#: single scariest card in the game and made the survival term fire on every
#: zone from turn one.
PRIOR_PEAK_QUANTILE = 0.9

#: Weights inside the focus-target score. All are multiplied by `focus_fire`
#: at the point of use, so a single parameter still controls the whole tactic.
FOCUS_CONVERGENCE = 1.6      # per extra frame that can threaten the target
FOCUS_CLOSING = 1.2          # per frame, scaled by how near it is to threatening
FOCUS_LETHAL = 5.0           # the squad can plausibly finish it this turn
FOCUS_LAST_HIT = 2.0         # a zone already one hit from destroying it
FOCUS_EXHAUSTION = 1.1       # per blocking card it has already spent
FOCUS_SEQUENCING = 1.4       # we hold both a fast stripper and a slow hammer

#: How strongly the shared target biases the three decisions that use it.
#: Deliberately a preference, not a rule -- a frame with a clearly better local
#: option (a free kill elsewhere, an objective) can still defect.
FOCUS_MOVE_WEIGHT = 0.9      # scale on the target's value when choosing a tile
FOCUS_TARGET_WEIGHT = 0.7    # scale when choosing what to attack
FOCUS_COMMIT_BONUS = 1.3     # board value for a card that can reach the target
FOCUS_ZONE_BONUS = 0.7       # extra for a card hitting the target's soft zone

#: How much cheaper each *extra* zone a card covers makes it when answering a
#: Guard Break. Every zone the chosen blocker covers is a zone the defender
#: does not have to spend a second card on, so this is worth roughly a card.
GUARD_BREAK_WIDTH = 1.2

#: Fewest candidates a decision will ever look at, however tight the budget.
#: Below this the AI stops being an AI, so the time ceiling never goes here --
#: it degrades to this floor and no further.
MIN_CANDIDATES = 6


@dataclass
class TeamPlan:
    """Who the squad is trying to kill this turn, and where it is soft.

    Formed once, on the seat's first `commit_actions` of a turn, and then read
    by every frame's card scoring, movement and target selection for the rest
    of that turn. That shared reference is the whole point: a defender holds
    two committed cards, blocking is compulsory and spends the blocker, so
    several attacks arriving on *one* frame in a turn are not merely additive
    -- the early ones are eaten by blocks and the later ones land unopposed.
    Spread across three enemies the same damage cripples all of them and kills
    none.
    """

    turn: int
    target_id: Optional[str]
    #: The target's softest zone -- where to concentrate once its guard is gone.
    zone: Optional[str] = None
    score: float = 0.0
    #: How many of our frames could bring something to bear on it.
    converging: int = 0
    #: Per-frame participation multiplier computed by the Team Policy from
    #: each frame's role, parameters, and current objective duty.
    frame_focus: dict[str, float] = field(default_factory=dict)


class Agent:
    """One AI seat. Construct once per game; it remembers what it has seen.

    **Two-level policy.** Every seat holds a `PolicyBundle`: a **Team Policy**
    (`self.policy.team` / `self.params`) that coordinates focus fire, objective
    allocation, deployment, and carrier duties, plus a **Per-Frame Policy**
    resolved for each of its own frames (`self.policy_for(frame, snap)`). Each
    frame scores its cards and movement under its own resolved `AIParams`,
    while the Team Policy reads every frame's parameters and role affinities to
    produce a cohesive squad strategy.

    **Compute budget.** This ships onto a phone running CPython under Termux,
    so every decision is bounded twice. `params.search_width` is a hard,
    deterministic cap on how many candidates a decision scores -- that is what
    actually sets the cost, and it is the knob to turn for a slower device.
    `params.think_ms` is a wall-clock safety net on top: if a decision is still
    going when the budget runs out, it stops widening and answers from the
    candidates it has already scored, which are the pre-rank's best guesses.
    It degrades to a shallower search, never to a random one, and never below
    `MIN_CANDIDATES`.

    **Determinism.** Given a seed and the same sequence of views, play is
    reproducible *as long as the time ceiling is not reached* -- a clock-driven
    cutoff is by nature machine-dependent. Set `think_ms=0` to remove the
    ceiling and get bit-identical replays on any hardware; the deterministic
    `search_width` cap still bounds the work.
    """

    def __init__(
        self,
        seat: int,
        catalogue: Mapping[str, Mapping[str, Any]],
        params: AIParams | PolicyBundle | Mapping[str, Any] | None = None,
        seed: int = 0,
        name: str = "ai",
        decks: Optional[Sequence[str]] = None,
        learned_policies: Optional[LearnedPolicyStore] = None,
    ) -> None:
        self.seat = int(seat)
        self.catalogue = (
            catalogue if isinstance(catalogue, Catalogue) else Catalogue(catalogue)
        )
        self.policy = PolicyBundle.from_input(params, decks=decks)
        self.params = self.policy.team_params()
        self.rng = random.Random(seed)
        self.name = name

        self._learned_store = (
            learned_policies
            if learned_policies is not None
            else load_learned_policies(self.policy.learned_path)
        )
        self._frame_policies: dict[str, ResolvedFramePolicy] = {}
        self._board = None
        self._prior: dict[str, S.Profile] = {}
        self._seen: list[str] = []
        self._seen_keys: set[tuple[str, str]] = set()
        self._log_index = 0
        self._los: dict = {}
        self._deadline = float("inf")
        #: The squad's shared target for the current turn.
        self._plan: Optional[TeamPlan] = None
        #: The squad's objective assignment for the current turn.
        self._objectives: Optional[S.ObjectivePlan] = None
        #: Remembered (turn, frame_id, card_key) -> whether attack comes AFTER movement,
        #: so post-attack movement knows the primary attack already resolved even
        #: when `snap.resolving` is absent (e.g. headless arena views).
        self._attack_after_move: dict[tuple[int, str, str], bool] = {}
        #: Decision counters, for the arena's diagnostics.
        self.stats: dict[str, int] = {}

    # -- two-level policy resolution --------------------------------------

    def _has_per_frame_policies(self) -> bool:
        return bool(
            self.policy.team.use_frame_roles
            or self.policy.frame_slots
            or self.policy.by_name
        )

    def frame_policies(self, snap: Snapshot) -> dict[str, ResolvedFramePolicy]:
        """Resolve (and cache) the effective policy for each of our frames."""
        mine = snap.mine(alive_only=False)
        for slot_index, frame in enumerate(mine):
            if frame.id not in self._frame_policies:
                self._frame_policies[frame.id] = self.policy.resolve_frame(
                    frame_id=frame.id,
                    frame_name=frame.name,
                    slot_index=slot_index,
                    learned_store=self._learned_store,
                )
        return {
            frame.id: self._frame_policies[frame.id]
            for frame in mine
            if frame.id in self._frame_policies
        }

    def policy_for(
        self, frame: Optional[FrameView], snap: Optional[Snapshot] = None
    ) -> ResolvedFramePolicy:
        """Resolved per-frame policy for `frame` (own frames only)."""
        if frame is None or frame.seat != self.seat:
            return self.policy.resolve_frame(
                frame_id=(frame.id if frame else None),
                frame_name=(frame.name if frame else None),
                learned_store=self._learned_store,
            )
        if frame.id not in self._frame_policies:
            if snap is not None:
                self.frame_policies(snap)
            if frame.id not in self._frame_policies:
                self._frame_policies[frame.id] = self.policy.resolve_frame(
                    frame_id=frame.id,
                    frame_name=frame.name,
                    learned_store=self._learned_store,
                )
        return self._frame_policies[frame.id]

    def params_for(
        self, frame: Optional[FrameView], snap: Optional[Snapshot] = None
    ) -> AIParams:
        """Effective `AIParams` for `frame`, falling back to team baseline."""
        if frame is None or frame.seat != self.seat:
            return self.params
        return self.policy_for(frame, snap).params

    def policy_summary(self, snap: Optional[Snapshot] = None) -> dict[str, Any]:
        """Serializable summary of active team + per-frame policies."""
        if snap is not None:
            self.frame_policies(snap)
        return {
            "team": self.policy.team.to_dict(),
            "frames": {
                fid: fp.summary() for fid, fp in self._frame_policies.items()
            },
        }

    # -- compute budget ---------------------------------------------------

    @property
    def move_candidates(self) -> int:
        """Destinations a `move` decision scores in full.

        A 15x16 board can offer well over a hundred reachable tiles and the
        expensive part is line of sight, so the rest are dropped by a cheap
        pre-rank. This is the deterministic half of the budget.
        """
        return max(MIN_CANDIDATES, int(self.params.search_width))

    @property
    def opportunity_candidates(self) -> int:
        """Tiles the commit-time "can this card do anything" scan looks at."""
        return max(MIN_CANDIDATES, int(self.params.search_width) * 3 // 4)

    def _start_clock(self) -> None:
        budget = int(self.params.think_ms)
        self._deadline = (
            time.monotonic() + budget / 1000.0 if budget > 0 else float("inf")
        )

    def _out_of_time(self) -> bool:
        return time.monotonic() > self._deadline

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def act(self, view: Mapping[str, Any]) -> Optional[Command]:
        """The command this seat plays, or None if it is not its decision."""
        pending = view.get("pending")
        if not pending or pending.get("waiting") or int(pending.get("seat", -1)) != self.seat:
            return None
        if int(view.get("seat", -1)) != self.seat:
            raise ValueError(
                f"agent for seat {self.seat} was handed seat {view.get('seat')}'s view"
            )
        self._start_clock()
        snap = self._snapshot(view)
        self._los = {}
        self._observe(snap)
        kind = str(pending.get("kind"))
        options = list(pending.get("options") or ())
        self.stats[kind] = self.stats.get(kind, 0) + 1
        if not options:
            return None

        handler = {
            "deploy": self._deploy,
            "place_objective": self._place_objective,
            "choose_frame": self._choose_frame,
            "move_token": self._move_token,
            "choose_actor": self._choose_actor,
            "commit_actions": self._commit_actions,
            "resolve_order": self._resolve_order,
            "move": self._move,
            "attack_target": self._attack_target,
            "choose_block": self._choose_block,
            "effect_choice": self._effect_choice,
            "echo_card": self._echo_card,
        }.get(kind)
        if handler is None:
            return self._random_choice(kind, options)
        try:
            return handler(snap, pending, options)
        except Exception:                       # pragma: no cover - never stall
            self.stats["fallback"] = self.stats.get("fallback", 0) + 1
            return self._random_choice(kind, options)

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    def _snapshot(self, view: Mapping[str, Any]) -> Snapshot:
        board_json = view.get("board") or {}
        if self._board is None or (
            self._board.width != board_json.get("width")
            or self._board.height != board_json.get("height")
        ):
            self._board = build_board(board_json)
        return Snapshot(view, self._board)

    def _random_choice(self, kind: str, options: Sequence[Mapping[str, Any]]) -> Command:
        if kind == "commit_actions":
            uids = [str(o["uid"]) for o in options]
            take = min(2, len(uids))
            return Command(kind, self.seat, {"uids": self.rng.sample(uids, take)})
        return Command(kind, self.seat, dict(self.rng.choice(list(options))))

    def card(self, key: Optional[str]) -> Optional[CardInfo]:
        return self.catalogue.get(key) if key else None

    # ------------------------------------------------------------------
    # Opponent model
    # ------------------------------------------------------------------

    def _observe(self, snap: Snapshot) -> None:
        """Record every enemy card this seat is entitled to have seen."""
        for frame in snap.enemies(alive_only=False):
            refs = [(c.uid, c.key) for c in frame.committed + frame.on_field if c.key]
            refs += [(uid, key) for uid, key in frame.aside]
            for uid, key in refs:
                if (uid, key) not in self._seen_keys and key in self.catalogue:
                    self._seen_keys.add((uid, key))
                    self._seen.append(key)
        # The event log is shared, so anything named there was revealed in play.
        names = {}
        for frame in snap.frames.values():
            names.setdefault(frame.name, set()).add(frame.seat)
        entries = list(snap.log)
        for index in range(self._log_index, len(entries)):
            text = str(entries[index].get("text", ""))
            for pattern in (_RESOLVES_RE, _BLOCKS_RE):
                match = pattern.match(text)
                if not match:
                    continue
                seats = names.get(match.group("who"))
                key = match.group("key")
                if seats == {1 - self.seat} and key in self.catalogue:
                    marker = (f"log{index}", key)
                    if marker not in self._seen_keys:
                        self._seen_keys.add(marker)
                        self._seen.append(key)
        self._log_index = len(entries)

    def opponent_profile(self, snap: Snapshot) -> S.Profile:
        """Prior from the enemy's faction card pool, updated with what we saw."""
        factions = tuple(sorted({f.faction for f in snap.enemies(alive_only=False)}))
        key = "|".join(factions)
        prior = self._prior.get(key)
        if prior is None:
            pool: list[CardInfo] = []
            for faction in factions:
                pool.extend(self.catalogue.playable_for(faction))
            # The prior spans every card the enemy's faction could legally
            # bring, so its "peak" hit is damped to a high quantile rather
            # than the single scariest card in the pool -- see `S.profile`.
            prior = S.profile(pool, peak_q=PRIOR_PEAK_QUANTILE) if pool else S.Profile(n=1)
            self._prior[key] = prior
        if not self._seen:
            return prior
        observed = S.profile([self.catalogue[k] for k in self._seen])
        return S.blend(prior, observed, min(0.85, len(self._seen) / 14.0))

    def _pressure(self, snap: Snapshot, frame: FrameView, prof: S.Profile) -> float:
        """How much the enemy can plausibly hurt this frame this turn, 0..1."""
        if frame.pos is None:
            return 0.0
        best = 0.0
        for enemy in snap.enemies():
            if enemy.pos is None:
                continue
            distance = snap.distance(frame.pos, enemy.pos)
            reach = enemy.movement + 3          # +1 adjacency, +2 for a booster
            if distance <= reach:
                best = max(best, 1.0)
            elif distance <= reach + 3:
                best = max(best, 0.55)
            else:
                best = max(best, 0.15)
            if prof.ranged_share > 0.05 and 1 < distance <= 9:
                if S.has_los(snap, frame.pos, enemy, frame, self._los):
                    best = max(best, 0.5 + 0.5 * prof.ranged_share)
        return best

    # ------------------------------------------------------------------
    # The squad's shared target for the turn
    # ------------------------------------------------------------------

    def team_plan(self, snap: Snapshot) -> Optional[TeamPlan]:
        """The focus target for this turn, forming it on first use.

        Cached per turn so all three frames plan against the same enemy.
        Abandoned and re-formed when the target dies or leaves the board --
        piling onto a corpse is worse than not focusing at all.
        """
        plan = self._plan
        if plan is not None and plan.turn == snap.turn:
            target = snap.frame(plan.target_id)
            if target is not None and target.alive and target.pos is not None:
                return plan
            self.stats["focus_abandoned"] = self.stats.get("focus_abandoned", 0) + 1
            plan = None
        plan = self._choose_focus(snap)
        # A target-less plan is not cached. During the setup phase no frame has
        # a position yet, and caching the empty result would leave the whole of
        # turn 1 believing there was nobody to converge on.
        self._plan = plan if plan.target_id is not None else None
        return plan

    def objective_plan(self, snap: Snapshot) -> S.ObjectivePlan:
        """Which objective each frame is going for, formed once a turn.

        Cached exactly like `team_plan` and for the same reason: the whole
        value of an assignment is that every frame reads the *same* one. Three
        frames each re-planning from their own position would each conclude
        they should take the nearest objective, which is the behaviour this
        exists to stop.
        """
        plan = self._objectives
        if plan is None or plan.signature != S.plan_signature(snap):
            # Re-formed whenever the situation it was about has changed --
            # not once a turn. Frames die, take damage and move inside a turn,
            # and an assignment made before that is about a board that is no
            # longer there.
            fpolicies = (
                self.frame_policies(snap)
                if self._has_per_frame_policies()
                else None
            )
            plan = S.plan_objectives(snap, self.params, frame_policies=fpolicies)
            self._objectives = plan
        return plan

    def _squad_cards(self, frame: FrameView) -> list[CardInfo]:
        """What this frame could bring to bear: its hand, or what it committed.

        During planning we can see every one of our own frames' hands, which is
        what makes a squad-wide plan possible at all. Once a frame has
        committed, its hand is gone and the committed pair is the answer.
        """
        keys = [key for _uid, key in frame.hand]
        if not keys:
            keys = [ref.key for ref in frame.committed if ref.key]
        return [c for c in (self.card(k) for k in keys) if c is not None]

    def _can_threaten(
        self, snap: Snapshot, mine: FrameView, card: CardInfo, enemy: FrameView
    ) -> bool:
        """Could `mine` bring `card` to bear on `enemy` this turn?

        Straight-line reckoning rather than a reachability search: this runs
        over every frame/enemy/card triple and only needs to be roughly right.
        """
        if mine.pos is None or enemy.pos is None or not card.is_attack:
            return False
        if not S.can_use(mine, card):
            return False
        gap = S.reach_gap(snap, mine, card, mine.pos, enemy.pos)
        if gap > S.movement_budget(mine, card):
            return False
        if card.is_ranged and gap == 0:
            # Already at range: it only counts if it can actually see them.
            return S.has_los(snap, mine.pos, enemy, mine, self._los)
        return True

    def _holding_ground(self, snap: Snapshot, frame: FrameView) -> bool:
        """True if `frame` is currently standing on an unsettled hold objective."""
        if frame.pos is None:
            return False
        for obj in snap.objectives:
            if obj.settled or obj.value_for(self.seat) <= 0:
                continue
            if obj.name in (S._STAND_ON | {"Solar Farm", "Lake Crosses", "Dome Campus"}):
                if frame.pos in obj.tiles:
                    return True
        return False

    def _choose_focus(self, snap: Snapshot) -> Optional[TeamPlan]:
        """Score every living enemy as a convergence target and take the best.

        The Team Policy synthesizes each ally's role and effective parameters:
        - Offensive frames (Assassins, Snipers, Bruisers) carry higher weight
          in picking the focus target and get stronger convergence multipliers.
        - An Objective Holder already anchoring a live ground objective is not
          counted on to abandon its tile to chase a distant target, though its
          in-range fire still contributes.
        - Combined-arms convergence (both ranged and melee allies able to bear
          on the same enemy) receives a team synergy bonus.
        """
        mine = [f for f in snap.mine() if f.pos is not None]
        enemies = [e for e in snap.enemies() if e.pos is not None]
        if not mine or not enemies:
            return TeamPlan(turn=snap.turn, target_id=None)

        use_roles = self._has_per_frame_policies()
        fpolicies = self.frame_policies(snap) if use_roles else {}
        synergy = max(0.0, float(self.params.role_synergy)) if use_roles else 0.0
        holding = {
            f.id: self._holding_ground(snap, f)
            for f in mine
        }

        best: Optional[TeamPlan] = None
        for enemy in enemies:
            converging = 0
            ranged_threat = 0
            melee_threat = 0
            inits: list[int] = []
            damage = 0.0
            closing = 0.0
            for frame in mine:
                fp = fpolicies.get(frame.id)
                focus_aff = fp.focus_affinity if fp is not None else 1.0
                off_share = (
                    max(0.5, min(1.8, 1.0 + 0.45 * min(2.0, synergy) * (focus_aff - 1.0)))
                    if synergy > 0
                    else 1.0
                )
                cards = [
                    c for c in self._squad_cards(frame)
                    if c.is_attack and S.can_use(frame, c)
                ]
                usable = [c for c in cards if self._can_threaten(snap, frame, c, enemy)]
                if usable:
                    converging += 1
                    if any(c.is_ranged for c in usable):
                        ranged_threat += 1
                    if any(not c.is_ranged for c in usable):
                        melee_threat += 1
                    damage += max(sum(c.attacks.values()) for c in usable) * (
                        0.65 + 0.35 * off_share
                    )
                    inits.extend(S.effective_init(frame, c) for c in usable)
                if cards and enemy.pos is not None and frame.pos is not None:
                    # How near this frame is to being able to threaten it at
                    # all. On turn 1 the squads are the length of the board
                    # apart and nothing reaches anything, but that is exactly
                    # when agreeing where to go matters most -- so a target is
                    # still chosen, on how close the squad collectively is.
                    shortfall = min(
                        max(0, S.reach_gap(snap, frame, c, frame.pos, enemy.pos)
                            - S.movement_budget(frame, c))
                        for c in cards
                    )
                    close_w = off_share
                    if (
                        synergy > 0
                        and fp is not None
                        and holding.get(frame.id)
                        and fp.objective_affinity > 1.15
                        and not usable
                    ):
                        # Don't plan a chase around pulling an Objective Holder off its site.
                        close_w *= 0.4
                    closing += close_w / (1.0 + shortfall)
            score_closing = FOCUS_CLOSING * closing

            # How soft a target is only counts to the extent we can act on it.
            # A frame one hit from death on the far side of the board is not a
            # focus target, it is a wish -- so everything below is scaled by
            # whether the squad can actually touch it this turn.
            reach = 1.0 if converging else 0.3 * (closing / max(1, len(mine)))

            # Lethality: can we plausibly finish it, and is a zone already at
            # its last hit? Armour is per zone, so the softest zone is the one
            # the kill actually comes through.
            soft = min(ZONES, key=lambda z: enemy.remaining(z))
            weakest = enemy.remaining(soft)
            is_stripped = enemy.is_stripped(soft)
            score = FOCUS_CONVERGENCE * max(0, converging - 1) + score_closing
            # Combined-arms synergy: ranged fire + melee pin on the same target.
            if synergy > 0 and ranged_threat >= 1 and melee_threat >= 1:
                score += 0.8 * min(1.5, synergy)
            softness = 0.0
            if is_stripped:
                # Armour in this zone is already gone: any hit here kills the target!
                if damage >= 1:
                    softness += FOCUS_LETHAL
                softness += FOCUS_LAST_HIT
            else:
                # Still has armour: depleting all armour puts it at last hit
                if damage >= weakest:
                    softness += FOCUS_LAST_HIT
                # If we have multiple attacks and enough damage to de-armour and strike again
                if damage > weakest and len(inits) >= 2:
                    softness += FOCUS_LETHAL
                elif weakest <= 1:
                    softness += 0.5 * FOCUS_LAST_HIT

            # Card exhaustion: a frame that has already spent its cards
            # blocking is close to defenceless, which is exactly when to pile on.
            # Don't treat a frame behind a reusable face-up super block as exhausted.
            has_live_super = any(
                (self.card(ref.key) is not None and bool(self.card(ref.key).super_block_zones))
                for ref in (enemy.committed + enemy.on_field)
                if ref.key
            )
            spent = 0 if has_live_super else max(0, ACTIONS_PER_TURN - len(enemy.committed + enemy.on_field))
            softness += FOCUS_EXHAUSTION * spent

            # Initiative sequencing: a cheap fast attack strips the guard so the
            # slow heavy one lands. Only worth anything if we hold both.
            if len(inits) >= 2 and max(inits) - min(inits) >= 3:
                softness += FOCUS_SEQUENCING

            # A target already hurt is worth more than raw damage suggests.
            softness += 2.0 * (
                1.0 - enemy.total_remaining / max(1, sum(enemy.armour.values()))
            )

            # Objective threat: an enemy holding a carried token, or standing on The Egg
            # or a latching site, is an immediate VP threat that must be contested.
            for obj in snap.objectives:
                if obj.settled:
                    continue
                if obj.name == "The Egg" and enemy.pos in obj.tiles:
                    softness += 5.0
                elif obj.name == "Dome Campus" and obj.carrier == enemy.id:
                    softness += 6.0
            for t in snap.tokens:
                if t.alive and t.carrier == enemy.id and t.kind in ("shiny", "relic", "fugitive"):
                    softness += 5.0

            score += reach * softness
            if best is None or score > best.score:
                best = TeamPlan(
                    turn=snap.turn, target_id=enemy.id, zone=soft,
                    score=score, converging=converging,
                )
        if best is None:
            return TeamPlan(turn=snap.turn, target_id=None)

        # Compute cohesive per-frame focus participation multipliers.
        if synergy > 0 and best.target_id is not None:
            target = snap.frame(best.target_id)
            target_stripped = bool(
                target is not None and any(target.is_stripped(z) for z in ZONES)
            )
            for frame in mine:
                fp = fpolicies.get(frame.id)
                if fp is None:
                    best.frame_focus[frame.id] = 1.0
                    continue
                mult = 1.0 + 0.5 * min(2.0, synergy) * (fp.focus_affinity - 1.0)
                if target_stripped and fp.params.lethality > 0.25:
                    mult *= 1.0 + 0.2 * min(1.5, synergy)
                if holding.get(frame.id) and fp.objective_affinity > 1.15:
                    # Keep the site anchor anchored unless it's already shooting.
                    mult *= 0.6
                best.frame_focus[frame.id] = max(0.35, min(1.85, mult))

        self.stats["focus_formed"] = self.stats.get("focus_formed", 0) + 1
        return best

    def _focus_weight(
        self,
        plan: Optional[TeamPlan],
        scale: float,
        frame: Optional[FrameView] = None,
    ) -> tuple[Optional[str], float]:
        """`(target id, weight)` for a decision, or `(None, 0)` when not focusing."""
        if plan is None or plan.target_id is None or self.params.focus_fire <= 0:
            return None, 0.0
        mult = plan.frame_focus.get(frame.id, 1.0) if frame is not None else 1.0
        return plan.target_id, self.params.focus_fire * scale * mult

    def _reloading(self, frame: FrameView) -> set[str]:
        """Weapon groups whose reload marker is still set aside."""
        groups = set()
        for _uid, key in frame.aside:
            card = self.card(key)
            if card is not None and card.reload:
                groups.add(card.group)
        return groups

    # ------------------------------------------------------------------
    # commit_actions
    # ------------------------------------------------------------------

    def _deploy(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        """Setup: place one frame on its own edge.

        The row is fixed, so this is a choice of column, and it sets up the
        whole game: which objectives the frame can contest, what ground it
        starts on, and whether the squad arrives together or piecemeal. Scored
        with the same objective and terrain terms the movement evaluator uses,
        plus a spacing term -- frames deployed on top of each other funnel into
        the same approach lane and get blocked by their own squadmates, while
        frames scattered to opposite corners never converge on anything.

        The plan is rebuilt for each placement rather than cached, because each
        one changes the answer -- a frame already placed is judged on the
        distance it now has, so the next frame to go down takes the best
        objective *left*.

        **The objective term is worth almost nothing here, and that is not an
        oversight to go and fix.** Its falloff spans about six tiles and most
        objectives are further than that from a deployment row (on a sampled
        board: 2, 5, 9 and 12 tiles), and the board's distance is Chebyshev,
        so from a fixed row it saturates on the *row* difference -- every
        column is equally far from something eight rows away. So what actually
        decides this is terrain and the spacing term.
        
        Replacing that with a pull toward the column of the frame's own
        assigned objective was tried and is *worse* at every strength: the
        squad's mean column gap falls from 3.9 to 1.6 and the number of
        distinct objectives it deploys to cover falls from 2.2 to 1.6, because
        the objectives worth assigning tend to sit in the middle and pulling
        each frame to its own drags them all inward. The blunt spacing rule
        beats it. Whatever fixes deployment, it is not that.
        """
        params = self.params
        use_roles = self._has_per_frame_policies()
        fpolicies = self.frame_policies(snap) if use_roles else {}
        synergy = max(0.0, float(params.role_synergy)) if use_roles else 0.0
        # Every frame of ours, placed or not: the ones being deployed have no
        # position yet, so `plan_objectives` judges objectives by role fit and
        # stake and each remaining frame picks up what placed frames left.
        plan = S.plan_objectives(
            snap, params, frames=list(snap.mine()),
            frame_policies=(fpolicies if use_roles else None),
        )
        placed_by_id = {
            f.id: f.pos for f in snap.mine() if f.pos is not None
        }
        mid_x = ((snap.board.width - 1) / 2.0) if snap.board is not None else 5.5
        distinct_frames = {str(o.get("frame")) for o in options}
        multi_frame = len(distinct_frames) > 1

        values: list[float] = []
        for option in options:
            fid = str(option.get("frame"))
            frame = snap.frame(fid)
            tile = Pos(int(option["x"]), int(option["y"]))
            fp = fpolicies.get(fid)
            fparams = fp.params if fp is not None else params
            placed = [p for other_id, p in placed_by_id.items() if other_id != fid]

            value = S.terrain_value(snap, tile, fparams)
            if frame is not None:
                value += S.objective_value(snap, frame, tile, fparams, plan)

            obj_idx = plan.assigned.get(fid)
            if obj_idx is None and synergy > 0:
                obj_idx = plan.preferred.get(fid)
            if obj_idx is not None and 0 <= obj_idx < len(snap.objectives):
                assigned_goals = S.objective_goals(snap, snap.objectives[obj_idx])
                if assigned_goals:
                    # Gentle lateral corridor alignment; stronger for Objective Holders.
                    lat_gap = min(abs(tile.x - g.x) for g in assigned_goals)
                    lat_w = 0.15 * (fp.objective_affinity if (fp and synergy > 0) else 1.0)
                    value -= lat_w * min(lat_gap, 6)

            if synergy > 0 and fp is not None:
                # Team formation: frontline anchors (Bruisers/Holders) prefer
                # central lanes and deploy earlier, saving Snipers/Assassins to
                # counter-deploy on high ground or open flanks.
                center_dist = abs(tile.x - mid_x) / max(1.0, mid_x)
                if fp.frontline > 1.1:
                    value += 0.25 * min(1.5, synergy) * (1.0 - center_dist)
                elif fp.frontline < 0.85:
                    # Flankers/Snipers appreciate slightly wider angles.
                    value += 0.15 * min(1.5, synergy) * center_dist
                if multi_frame:
                    value += 0.35 * min(1.5, synergy) * (fp.frontline - 1.0)

            if placed:
                gap = min(snap.distance(tile, p) for p in placed)
                # Two or three tiles apart: close enough to support, far enough
                # not to queue up behind each other.
                value -= 0.6 * abs(gap - 3)
            values.append(value)
        index = S.softmax_pick(values, params.temperature * 0.3, self.rng)
        chosen = options[index]
        return Command("deploy", self.seat, {
            "frame": str(chosen["frame"]),
            "x": int(chosen["x"]), "y": int(chosen["y"]),
        })

    def _place_objective(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        """Where to put down a token the objectives hand you at setup.

        Fugitive, gangs, refugees: every one of them is a token the side
        placing it wants to *survive*, and every one has to live through five
        turns of somebody hunting it. So the only two things worth optimising
        are the head start and not stacking the whole set on one tile, where
        one splash attack would take the lot.
        """
        marks = [f.pos for f in snap.enemies() if f.pos is not None]
        mine = [
            t.pos for t in snap.tokens
            if t.alive and t.pos is not None and t.owner == self.seat
        ]
        if not marks and not mine:
            return Command("place_objective", self.seat, dict(options[0]))

        def value(option: Mapping[str, Any]) -> float:
            pos = Pos(int(option["x"]), int(option["y"]))
            away = min((snap.distance(pos, p) for p in marks), default=0)
            spread = min((snap.distance(pos, p) for p in mine), default=0)
            return away + 0.75 * min(spread, 4)

        return Command("place_objective", self.seat,
                       dict(max(options, key=value)))

    def _choose_frame(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        """One of your own frames, for what an objective needs one for.

        Two ask. **Dome Campus**, at setup: who runs the bomb in, which wants
        the frame that can actually get there -- fewest turns of walking, tie
        broken toward the one that can take a hit on the way. **The Lake
        Ritual**, at the end of a turn: who carries the relic, which wants the
        opposite kind of frame -- it is dropped the moment its carrier is
        damaged, so it goes to whichever of them is hardest to hurt.
        """
        use_roles = self._has_per_frame_policies()
        fpolicies = self.frame_policies(snap) if use_roles else {}
        synergy = max(0.0, float(self.params.role_synergy)) if use_roles else 0.0

        if str(snap.phase) == "cleanup":
            def relic_score(option: Mapping[str, Any]) -> float:
                frame = snap.frame(str(option.get("frame")))
                if frame is None:
                    return -1.0
                durability = float(sum(frame.health.values()) + 3 * frame.shields)
                fp = fpolicies.get(frame.id)
                if fp is not None and synergy > 0:
                    role_w = 1.0 + 0.35 * min(1.5, synergy) * (fp.carrier_affinity - 1.0)
                    def_w = 1.0 + 0.15 * (fp.params.defense - 1.0)
                    durability *= max(0.5, role_w) * max(0.7, def_w)
                return durability

            return Command("choose_frame", self.seat, dict(max(options, key=relic_score)))
        obj = next((o for o in snap.objectives if o.name == "Dome Campus"), None)
        tiles = tuple(obj.tiles) if obj is not None else ()

        def turns(option: Mapping[str, Any]) -> tuple[float, float]:
            frame = snap.frame(str(option.get("frame")))
            if frame is None or frame.pos is None or not tiles:
                return (99.0, 0.0)
            gap = min(snap.distance(frame.pos, t) for t in tiles)
            speed = max(1, frame.movement)
            eta = gap / float(speed)
            fp = fpolicies.get(frame.id)
            if fp is not None and synergy > 0:
                # Prefer high carrier_affinity frames and avoid saddling a Sniper with the bomb.
                eta /= max(0.55, 1.0 + 0.35 * min(1.5, synergy) * (fp.carrier_affinity - 1.0))
            return (eta, -float(sum(frame.health.values()) + 2 * frame.shields))

        return Command("choose_frame", self.seat,
                       dict(min(options, key=turns)))

    def _move_token(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        """A gang or a refugee, moved by the side that created it.

        Both cards score for the creator only while the token is *alive*, so
        this is a flight: away from anything that could shoot it, and out of
        the corner it would otherwise be pinned in.
        """
        marks = [f.pos for f in snap.enemies() if f.pos is not None]
        if not marks:
            return Command("move_token", self.seat, dict(options[0]))

        def value(option: Mapping[str, Any]) -> float:
            pos = Pos(int(option["x"]), int(option["y"]))
            return min(snap.distance(pos, p) for p in marks)

        return Command("move_token", self.seat, dict(max(options, key=value)))

    def _choose_actor(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        """Which of its own tied cards to resolve first.

        Move before swing: closing the distance can only make an attack better,
        and a card that repositions first may find a target the other one could
        not reach. Ties inside that break on the higher-rated card.
        """
        def rank(option: Mapping[str, Any]) -> tuple[float, float]:
            card = self.card(str(option.get("key")))
            if card is None:
                return (0.0, 0.0)
            return (1.0 if not card.is_attack else 0.0, float(card.movement))

        return Command("choose_actor", self.seat,
                       dict(max(options, key=rank)))

    def _commit_actions(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        frame = snap.frame(pending.get("frameId"))
        uids = [str(o["uid"]) for o in options]
        keys = [str(o.get("key", "")) for o in options]
        # Usually two, but Hyper buys a third and the engine says so on the
        # decision. Taking the extra action is the entire point of the card,
        # so the AI commits the ceiling rather than the constant.
        take = min(int(pending.get("pickMax") or ACTIONS_PER_TURN), len(uids))
        if frame is None or take < 2:
            return Command("commit_actions", self.seat, {"uids": uids[:take]})

        cards = [self.catalogue.get(k) for k in keys]
        live = [i for i, c in enumerate(cards) if c is not None]
        if len(live) < take:
            return Command("commit_actions", self.seat, {"uids": uids[:take]})

        prof = self.opponent_profile(snap)
        params = self.params_for(frame, snap)
        health = frame.health
        reloading = self._reloading(frame)
        pressure = self._pressure(snap, frame, prof)

        # Tactical expectations based on primary target / nearest threat:
        plan = self.team_plan(snap)
        focus_target = snap.frame(plan.target_id) if (plan is not None and plan.target_id) else None
        target = focus_target if (focus_target is not None and focus_target.alive and focus_target.pos is not None) else None
        if target is None:
            enemies_with_pos = [e for e in snap.enemies() if e.pos is not None]
            if enemies_with_pos and frame.pos is not None:
                target = min(enemies_with_pos, key=lambda e: snap.distance(frame.pos, e.pos))
            elif enemies_with_pos:
                target = enemies_with_pos[0]

        cur_dist = (
            snap.distance(frame.pos, target.pos)
            if (frame.pos is not None and target is not None and target.pos is not None)
            else None
        )
        delta_elev = (
            (snap.elevation(frame.pos) - snap.elevation(target.pos))
            if (snap.board is not None and frame.pos is not None and target is not None and target.pos is not None)
            else 0
        )
        expected_block, expected_atk = S.inferred_tactical_expectations(
            frame, target, cur_dist=cur_dist, delta_elev=delta_elev
        )

        budgets = {i: S.effective_movement_budget(frame, cards[i]) for i in live}
        climb_frees = {i: S.card_climb_free(cards[i]) for i in live}
        utilities = {i: S.card_utility_value(cards[i], frame, snap, params) for i in live}
        reach_cache: dict[tuple[int, bool], Mapping[Pos, int]] = {}

        def reach(budget: int, climb_free: bool = False) -> Mapping[Pos, int]:
            key = (budget, climb_free)
            if key not in reach_cache:
                if frame.pos is None or snap.board is None:
                    reach_cache[key] = {}
                else:
                    occ = snap.occupied(exclude=frame.id)
                    if climb_free:
                        try:
                            reach_cache[key] = snap.board.reachable(
                                frame.pos,
                                budget,
                                occupied=occ,
                                flying=frame.flying,
                                climb_free=True,
                            )
                        except TypeError:
                            reach_cache[key] = snap.board.reachable(
                                frame.pos,
                                budget,
                                occupied=occ,
                                flying=frame.flying,
                            )
                    else:
                        reach_cache[key] = snap.board.reachable(
                            frame.pos,
                            budget,
                            occupied=occ,
                            flying=frame.flying,
                        )
            return reach_cache[key]

        # -- what each card can actually do this turn ----------------------
        best_by_budget: dict[tuple[int, int, bool], float] = {}

        def opportunity_of(index: int, budget: int, climb_free: bool = False) -> float:
            card = cards[index]
            memo = (index, budget, climb_free)
            if memo in best_by_budget:
                return best_by_budget[memo]
            value = 0.0
            if card is not None and card.is_attack and S.can_use(frame, card):
                for c_idx, tile in enumerate(
                    self._candidate_tiles(snap, reach(budget, climb_free), card, frame)
                ):
                    # Strictly "can this card hit something *this turn*" -- the
                    # approach gradient belongs to movement, not to whether an
                    # action has a target.
                    value = max(
                        value,
                        S._best_attack_from(
                            snap, frame, card, tile, prof, params, self._los,
                            include_approach=False,
                        ),
                    )
                    if value > 0:
                        break              # the question is yes/no, so stop
                    if c_idx >= MIN_CANDIDATES and self._out_of_time():
                        self.stats["timeout"] = self.stats.get("timeout", 0) + 1
                        break
            best_by_budget[memo] = value
            return value

        # Own-budget reachability for single-card ranking; pair-specific reach
        # chaining is evaluated for each committed pair below so holding an
        # unplayed Booster never gives free PAIR_ASSIST credit to other cards.
        own_hit: dict[int, bool] = {}
        single_opp: dict[int, float] = {}
        min_e_dist = (
            min((snap.distance(frame.pos, e.pos) for e in snap.enemies() if e.pos is not None), default=99)
            if frame.pos is not None
            else 99
        )
        for i in live:
            card = cards[i]
            if card is None or not card.is_attack or card.summons:
                own_hit[i] = True
                single_opp[i] = 1.0
                continue
            own = opportunity_of(i, budgets[i], climb_frees[i])
            own_hit[i] = own > 0
            slow_immobile_melee = (not card.is_ranged) and card.init <= 4 and budgets[i] <= 1
            if own > 0:
                if slow_immobile_melee and budgets[i] == 0:
                    single_opp[i] = 0.60
                elif slow_immobile_melee and min_e_dist > 1:
                    single_opp[i] = 0.72
                else:
                    single_opp[i] = 1.0
            else:
                base_reach = max(0.0, float(params.reach))
                low_mob_ranged = card.is_ranged and budgets[i] <= 1 and card.movement <= -2
                if slow_immobile_melee:
                    single_opp[i] = base_reach * 0.45
                elif low_mob_ranged:
                    single_opp[i] = base_reach * 0.55
                else:
                    single_opp[i] = base_reach

        # -- positional worth of the movement each card buys ---------------
        # Deliberately cheap: objectives, high ground and closing distance, all
        # of which are pure arithmetic on tile coordinates. The expensive
        # line-of-sight scoring belongs to the `move` decision, where the frame
        # is actually choosing a tile rather than choosing how far it could go.
        enemy_positions = [e.pos for e in snap.enemies() if e.pos is not None]

        objectives = self.objective_plan(snap)

        def ground_value(tile: Pos) -> float:
            value = S.objective_value(
                snap, frame, tile, params, objectives
            ) + S.terrain_value(snap, tile, params)
            if enemy_positions and params.approach > 0:
                nearest = min(snap.distance(tile, e) for e in enemy_positions)
                value -= params.approach * 0.35 * nearest
            return value

        base_pos = ground_value(frame.pos) if frame.pos is not None else 0.0
        gain_cache: dict[tuple[int, bool], float] = {}

        def positional_gain(budget: int, climb_free: bool = False) -> float:
            key = (budget, climb_free)
            if key not in gain_cache:
                best = base_pos
                for tile in reach(budget, climb_free):
                    best = max(best, ground_value(tile))
                gain_cache[key] = max(0.0, best - base_pos)
            return gain_cache[key]

        board_value = {
            i: params.positioning * 0.5 * positional_gain(budgets[i], climb_frees[i])
            for i in live
        }

        # -- converge on the squad's shared target -------------------------
        # A preference, not a rule: a card that cannot reach the focus target
        # simply misses this bonus rather than being ruled out, so a frame with
        # a clearly better local option still takes it.
        focus_bonus: dict[int, float] = {i: 0.0 for i in live}
        focus_id, focus_commit = self._focus_weight(plan, FOCUS_COMMIT_BONUS, frame)
        _, focus_zone = self._focus_weight(plan, FOCUS_ZONE_BONUS, frame)
        if focus_id and focus_commit > 0:
            focus_frame = snap.frame(focus_id)
            if focus_frame is not None and focus_frame.alive:
                for i in live:
                    card = cards[i]
                    if card is None or not card.is_attack:
                        continue
                    if not self._can_threaten(snap, frame, card, focus_frame):
                        continue
                    bonus = focus_commit
                    if plan is not None and plan.zone:
                        hits_soft = card.attacks.get(plan.zone, 0) > 0
                        if not hits_soft and not card.is_ranged and snap.board is not None and focus_frame.pos is not None:
                            # Check whether a reachable adjacent tile shifts this
                            # melee attack onto the focus target's soft zone!
                            target_e = snap.elevation(focus_frame.pos)
                            for tile in reach(budgets[i], climb_frees[i]):
                                if snap.distance(tile, focus_frame.pos) == 1:
                                    shifted = S.elevation_shift(
                                        {z: d for z, d in card.attacks.items() if d > 0},
                                        snap.elevation(tile) - target_e,
                                    )
                                    if shifted.get(plan.zone, 0) > 0:
                                        hits_soft = True
                                        break
                        if hits_soft:
                            # Armour is per zone, so the kill comes through the
                            # soft one: concentrate there once the guard is gone.
                            bonus += focus_zone
                    focus_bonus[i] = bonus
                    board_value[i] += bonus

        # -- high-initiative escape options when currently in jeopardy ------
        # A high-initiative Booster (Full speed ahead 9, Jump 9, Evasive 8,
        # Quick Step 8, Explosive Exit 7, Dodge 8) resolves *before* slow
        # lethal attacks and can walk the frame completely out of threat --
        # ideally onto an uncontested objective -- without needing blocks in
        # every zone.
        is_stripped = any(frame.is_stripped(z) for z in ZONES)
        cur_safety = (
            S.escape_tile_safety(snap, frame, frame.pos, prof, self._los)
            if (is_stripped and pressure > 0.3 and frame.pos is not None)
            else 1.0
        )
        escape_info: dict[int, tuple[float, bool]] = {i: (0.0, False) for i in live}
        if is_stripped and pressure > 0.3 and cur_safety < 0.65 and frame.pos is not None:
            esc_cache: dict[tuple[int, bool, int], tuple[float, bool]] = {}
            for i in live:
                card = cards[i]
                if not S.is_escape_mobility_card(frame, card):
                    continue
                eff_init = S.effective_init(frame, card)
                ranged_def = S.ranged_defense_from_text(card)
                # Use single-activation movement_budget (NOT multi-init total):
                # only the FIRST high-init activation moves before the enemy swings.
                first_budget = S.movement_budget(frame, card)
                if first_budget <= 0 and ranged_def <= 0:
                    continue
                ekey = (first_budget, climb_frees[i], ranged_def)
                if ekey not in esc_cache:
                    best_safe = cur_safety
                    best_obj = False
                    for tile in reach(first_budget, climb_frees[i]):
                        if tile == frame.pos and ranged_def <= 0:
                            continue
                        s_val = S.escape_tile_safety(
                            snap, frame, tile, prof, self._los,
                            ranged_reduction=ranged_def,
                        )
                        if s_val > best_safe:
                            best_safe = s_val
                            best_obj = s_val >= 0.65 and S.is_uncontested_objective_tile(snap, tile)
                        elif s_val == best_safe and s_val >= 0.65 and not best_obj:
                            if S.is_uncontested_objective_tile(snap, tile):
                                best_obj = True
                    esc_cache[ekey] = (best_safe, best_obj)
                best_safe, best_obj = esc_cache[ekey]
                if best_safe - cur_safety > 0.25:
                    init_conf = max(S.rel_init(card, prof), 0.92 if eff_init >= 9 else 0.84)
                    escape_info[i] = (init_conf * best_safe, best_obj)

        # -- trim to the pool, then score every pair -----------------------
        singles = {
            i: S.score_hand(
                [cards[i]], prof, params, health,
                last_hit=frame.last_hit,
                reloading=reloading,
                opportunity={0: single_opp[i]},
                board_value={0: board_value[i]},
                utility_value={0: utilities[i]},
                pressure=pressure,
                turn=snap.turn,
                frame_movement=frame.movement,
                expected_block=expected_block,
                expected_atk=expected_atk,
                escape_conf=escape_info[i][0],
            )
            for i in live
        }
        pool = max(take, min(int(params.pool), len(live)))
        considered = sorted(live, key=lambda i: (-singles[i], i))[:pool]
        # Never prune the best mobility/climb booster, escape booster, summon,
        # or active utility card before pair scoring: Boosters like
        # `Full speed ahead` / `Jump` have 0 attacks and 0 blocks alone, and
        # only pay off inside a pair.
        if len(considered) < len(live):
            protected: list[int] = []
            best_mob = max(
                live,
                key=lambda i: (budgets[i], 1 if climb_frees[i] else 0, cards[i].init),
            )
            protected.append(best_mob)
            for i in live:
                c = cards[i]
                if (
                    climb_frees[i]
                    or S.boosted_turns_from_text(c) > 0
                    or (c is not None and c.summons)
                    or utilities[i] > 0.8
                    or escape_info[i][0] >= 0.55
                ):
                    protected.append(i)
            for i in protected:
                if i not in considered:
                    considered.append(i)

        hands = list(combinations(considered, take))
        if not hands:
            return Command("commit_actions", self.seat, {"uids": uids[:take]})

        scores: list[float] = []
        deficits: list[float] = []
        for combo in hands:
            hand = [cards[i] for i in combo]
            pair_budget = sum(budgets[i] for i in combo)
            pair_climb = any(climb_frees[i] for i in combo)
            pair_opp: dict[int, float] = {}
            for k, i in enumerate(combo):
                card = cards[i]
                if card is None or not card.is_attack or card.summons:
                    pair_opp[k] = 1.0
                elif own_hit[i]:
                    pair_opp[k] = 1.0
                elif pair_budget > budgets[i] and opportunity_of(i, pair_budget, pair_climb) > 0:
                    # A higher-initiative mobility partner (e.g. Full speed
                    # ahead at Init 9 or Jump at Init 9) moves *before* this
                    # weapon resolves, making the chained attack far more reliable.
                    earlier_mover = any(
                        j != i and budgets[j] > 0 and cards[j].init > card.init
                        for j in combo
                    )
                    pair_opp[k] = 0.85 if earlier_mover else S.PAIR_ASSIST
                else:
                    pair_opp[k] = max(0.0, float(params.reach))

            # Evaluate the pair's true combined 2-action movement reach (rather
            # than summing two overlapping single-card walks).
            pair_pos_gain = positional_gain(pair_budget, pair_climb)
            pair_pos_each = (params.positioning * 0.85 * pair_pos_gain) / max(1, len(combo))
            best_esc_conf, best_esc_obj = max(
                (escape_info[i] for i in combo), default=(0.0, False)
            )
            esc_bonus = 0.0
            if is_stripped and best_esc_conf >= 0.55 and params.caution > 0:
                # On the final turn, only reward escaping if it lands on an
                # uncontested objective (no Turn 6 to leverage staying alive).
                base_esc = 1.0 if snap.turn < S.TURNS_PER_GAME else 0.0
                obj_esc = 1.4 * params.objective_weight if best_esc_obj else 0.0
                esc_bonus = params.caution * best_esc_conf * (base_esc + obj_esc)
            esc_each = esc_bonus / max(1, len(combo))
            pair_board = {
                k: pair_pos_each + esc_each + focus_bonus[i]
                for k, i in enumerate(combo)
            }
            pair_util = {k: utilities[i] for k, i in enumerate(combo)}

            scores.append(
                S.score_hand(
                    hand, prof, params, health,
                    last_hit=frame.last_hit,
                    reloading=reloading,
                    opportunity=pair_opp,
                    board_value=pair_board,
                    utility_value=pair_util,
                    pressure=pressure,
                    turn=snap.turn,
                    frame_movement=frame.movement,
                    expected_block=expected_block,
                    expected_atk=expected_atk,
                    escape_conf=best_esc_conf,
                )
            )
            raw_def = S.survival_deficit(
                hand, prof, health, caution=params.caution, last_hit=frame.last_hit
            )
            if is_stripped and best_esc_conf >= 0.60:
                # Discount ONLY the deficit on stripped zones (leaving intact
                # zones untouched). If the hand ALREADY holds at least one real
                # block on every stripped zone, escaping at high init covers the
                # 2nd-attack deficit completely; if a stripped zone is unblocked,
                # only apply partial relief so a real block is never vetoed by a
                # 0-block escape, while escaping still beats standing unblocked.
                stripped_only = S.survival_deficit(
                    hand, prof,
                    {z: health[z] if frame.is_stripped(z) else 99 for z in ZONES},
                    caution=params.caution,
                    last_hit={z: frame.is_stripped(z) for z in ZONES},
                )
                all_stripped_blocked = all(
                    any(c.blocks.get(z, 0) > 0 for c in hand)
                    for z in ZONES
                    if frame.is_stripped(z)
                )
                relief = best_esc_conf if all_stripped_blocked else (0.5 * best_esc_conf)
                eff_def = raw_def - relief * min(raw_def, stripped_only)
            else:
                eff_def = raw_def
            deficits.append(eff_def)

        # Never gamble with survival when an enemy can actually threaten this
        # frame (`pressure > 0.3`). When no enemy can reach or shoot us (e.g.
        # Turn 1 across the board), allow 0-block Boosters, Drones, and setup
        # cards instead of hard-vetoing them.
        if pressure > 0.3:
            floor = min(deficits)
            safe = [i for i, d in enumerate(deficits) if d <= floor + 1e-9]
        else:
            safe = list(range(len(hands)))

        # Do not spend an action on a card another *available* card dominates.
        dominators = {
            i: {j for j in considered if j != i and S.dominates(cards[j], cards[i])}
            for i in considered
        }
        def has_dead(index: int) -> bool:
            chosen = set(hands[index])
            return any(dominators[i] - chosen for i in hands[index])

        keep = [i for i in safe if not has_dead(i)] or safe
        pick = keep[S.softmax_pick([scores[i] for i in keep], params.temperature, self.rng)]
        return Command("commit_actions", self.seat,
                       {"uids": [uids[i] for i in hands[pick]]})

    def _candidate_tiles(
        self,
        snap: Snapshot,
        reach: Mapping[Pos, int],
        card: CardInfo,
        frame: FrameView,
    ) -> list[Pos]:
        """The reachable tiles worth testing this card's attack from."""
        enemies = [e for e in snap.enemies() if e.pos is not None]
        targets = [e.pos for e in enemies]
        if not card.feint:
            targets += [
                t.pos for t in snap.tokens if t.alive and t.max_hp > 0 and t.pos is not None
            ]
        if not targets or not reach:
            return []
        if card.is_ranged:
            ideal = (2 + card.max_range + S.range_bonus(frame, card)) / 2.0
        else:
            ideal = 1.0

        def key(tile: Pos) -> float:
            return min(abs(snap.distance(tile, t) - ideal) for t in targets)

        return sorted(reach, key=lambda p: (key(p), p.y, p.x))[: self.opportunity_candidates]

    # ------------------------------------------------------------------
    # resolve_order
    # ------------------------------------------------------------------

    def _resolve_order(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        frame = snap.frame(pending.get("frameId"))
        card = self._resolving_card(snap, frame)
        move_first = True
        if frame is not None and card is not None and card.is_attack and frame.pos is not None:
            prof = self.opponent_profile(snap)
            fparams = self.params_for(frame, snap)
            budget = S.movement_budget(frame, card)
            here_hit = S._best_attack_from(
                snap, frame, card, frame.pos, prof, fparams, self._los,
                include_approach=False,
            )
            if here_hit <= 0.0 and budget > 0:
                # No legal attack from current tile: moving first is mandatory to avoid whiffing.
                move_first = True
            else:
                here = S._best_attack_from(
                    snap, frame, card, frame.pos, prof, fparams, self._los
                )
                elsewhere = here
                if budget > 0 and snap.board is not None:
                    reach = snap.board.reachable(
                        frame.pos, budget,
                        occupied=snap.occupied(exclude=frame.id),
                        flying=frame.flying,
                    )
                    for tile in self._candidate_tiles(snap, reach, card, frame):
                        elsewhere = max(
                            elsewhere,
                            S._best_attack_from(
                                snap, frame, card, tile, prof, fparams, self._los
                            ),
                        )
                # Already in the best spot? Then shoot first and reposition after --
                # the move can break line of sight, grab an objective, or step onto
                # the elevation needed for our next card.
                move_first = elsewhere > here + 1e-9

        def rank(order: Sequence[str]) -> tuple:
            order = list(order)
            effect_first = order.index("effect") if "effect" in order else 99
            if "movement" in order and "attack" in order:
                moves_first = order.index("movement") < order.index("attack")
            else:
                moves_first = move_first
            return (0 if moves_first == move_first else 1, effect_first)

        best = min(options, key=lambda o: rank(list(o.get("order") or ())))
        chosen_order = list(best["order"])
        if (
            frame is not None
            and card is not None
            and "movement" in chosen_order
            and "attack" in chosen_order
        ):
            self._attack_after_move[(snap.turn, frame.id, card.key)] = (
                chosen_order.index("movement") < chosen_order.index("attack")
            )
        return Command("resolve_order", self.seat, {"order": chosen_order})

    def _primary_attack_done(
        self,
        snap: Snapshot,
        frame: Optional[FrameView],
        primary: Optional[CardInfo],
    ) -> bool:
        """True if `primary` is an attack card whose attack step already ran before this move."""
        if frame is None or primary is None or not primary.is_attack:
            return False
        told = snap.resolving
        if told is not None and str(told.get("frameId")) == frame.id and "steps" in told:
            return "attack" not in (told.get("steps") or ())
        recorded = self._attack_after_move.get((snap.turn, frame.id, primary.key))
        return recorded is False

    def _resolving_card(
        self, snap: Snapshot, frame: Optional[FrameView]
    ) -> Optional[CardInfo]:
        """Which of `frame`'s cards the engine is part-way through resolving.

        `snap.resolving` answers this outright when the caller supplies it --
        it comes from `GameState.resolution`, which carries the frame id and
        the card uid, and the card is face up by the time it exists.

        Without it (a bare `view_for`, as the arena uses) fall back to the
        structural signal: the engine turns a card face up when it starts
        resolving, so a face-up unresolved card in front of the frame is the
        one. A card kept after a super block is face up too, so the log breaks
        the tie -- but only when the frame's *name* is unambiguous, because the
        log identifies frames by name and several decks share a frame.
        """
        if frame is None:
            return None
        told = snap.resolving
        if told is not None:
            if str(told.get("frameId")) != frame.id:
                return None          # the engine is resolving somebody else
            key = told.get("key")
            if key:
                return self.card(str(key))
        face_up = [c.key for c in frame.committed if c.key and not c.face_down]
        if len(face_up) == 1:
            return self.card(face_up[0])
        if self._name_is_unique(snap, frame.name):
            for entry in reversed(list(snap.log)):
                match = _RESOLVES_RE.match(str(entry.get("text", "")))
                if match and match.group("who") == frame.name:
                    key = match.group("key")
                    if not face_up or key in face_up:
                        return self.card(key)
                    break
        return self.card(face_up[0]) if face_up else None

    def _name_is_unique(self, snap: Snapshot, name: str) -> bool:
        """True when exactly one frame on the board carries this name.

        The event log says "Percival MkIV resolves ...", so with the same frame
        on both sides the log cannot say whose it was -- and guessing produces
        a confidently wrong answer rather than an error.
        """
        return sum(1 for f in snap.frames.values() if f.name == name) == 1

    def _resolving_uid(self, frame: Optional[FrameView], card: Optional[CardInfo]) -> Optional[str]:
        if frame is None:
            return None
        for ref in frame.committed:
            if not ref.face_down and ref.key and (card is None or ref.key == card.key):
                return ref.uid
        return None

    # ------------------------------------------------------------------
    # move
    # ------------------------------------------------------------------

    def _move(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        frame = snap.frame(pending.get("frameId"))
        if frame is None:
            return self._random_choice("move", options)
        prof = self.opponent_profile(snap)
        params = self.params_for(frame, snap)
        primary = self._resolving_card(snap, frame)
        primary_uid = self._resolving_uid(frame, primary)
        attack_done = self._primary_attack_done(snap, frame, primary)
        others = [
            c for c in (
                self.card(ref.key)
                for ref in frame.committed
                if ref.key and ref.uid != primary_uid and not ref.resolved
            ) if c is not None
        ]

        tiles = [Pos(int(o["x"]), int(o["y"])) for o in options]
        if len(tiles) > self.move_candidates:
            tiles = self._prerank(
                snap, frame, tiles, (None if attack_done else primary), others, params
            )

        focus_id, focus_weight = self._focus_weight(
            self.team_plan(snap), FOCUS_MOVE_WEIGHT, frame
        )
        values: list[float] = []
        for tile in tiles:
            values.append(
                S.position_value(
                    snap, frame, tile, prof, params,
                    cards=others, primary=primary, primary_attack_done=attack_done,
                    los_cache=self._los,
                    focus_id=focus_id, focus_weight=focus_weight,
                    plan=self.objective_plan(snap),
                )
            )
            if len(values) >= MIN_CANDIDATES and self._out_of_time():
                # Out of budget: choose among the tiles already scored. They
                # are the pre-rank's best guesses, so this degrades to a
                # shallower search rather than to a random one.
                self.stats["timeout"] = self.stats.get("timeout", 0) + 1
                tiles = tiles[: len(values)]
                break
        if frame.seat != self.seat:
            # System Override: "you choose which tile target frame moves to".
            # The scorer just worked out where that frame would *like* to
            # stand, and the whole point of the card is to put it somewhere
            # else -- so the same numbers are read upside down.
            values = [-v for v in values]
        # Movement is far less forgiving than card choice, so it has its own
        # (much colder) temperature rather than a share of the headline one.
        index = S.softmax_pick(values, params.move_temperature, self.rng)
        best = tiles[index]
        return Command("move", self.seat, {"x": best.x, "y": best.y})

    def _prerank(
        self,
        snap: Snapshot,
        frame: FrameView,
        tiles: Sequence[Pos],
        primary: Optional[CardInfo],
        others: Sequence[CardInfo],
        params: AIParams,
        *,
        limit: Optional[int] = None,
    ) -> list[Pos]:
        """Cheaply shortlist destinations before the expensive LoS scoring."""
        cap = max(MIN_CANDIDATES, int(limit)) if limit is not None else self.move_candidates
        attackers = [c for c in list(others) + ([primary] if primary else []) if c and c.is_attack]
        ideal = 1.0
        if attackers and all(c.is_ranged for c in attackers):
            ideal = (2 + max(c.max_range for c in attackers) + S.range_bonus(frame, attackers[0])) / 2.0
        enemies = [e.pos for e in snap.enemies() if e.pos is not None]
        is_stripped = any(frame.is_stripped(z) for z in ZONES)
        escaping = (
            frame.seat == self.seat
            and params.caution > 0
            and is_stripped
            and S.is_escape_mobility_card(frame, primary)
        )

        plan = self.objective_plan(snap)

        def key(tile: Pos) -> float:
            score = S.objective_value(
                snap, frame, tile, params, plan
            ) + S.terrain_value(snap, tile, params)
            if enemies:
                if escaping:
                    # Stripped frame moving on a Booster/non-attack card: keep
                    # distant retreat tiles & uncontested objectives in the pool.
                    score += 0.5 * min(snap.distance(tile, e) for e in enemies)
                else:
                    score -= 0.5 * min(abs(snap.distance(tile, e) - ideal) for e in enemies)
            return -score

        # A frame that is not ours is being moved *against* its own interest
        # (System Override), so the shortlist is taken from the other end.
        sign = 1 if frame.seat == self.seat else -1
        shortlist = sorted(
            tiles, key=lambda p: (sign * key(p), p.y, p.x)
        )[: cap]
        # For melee attackers, protect at least one adjacent tile per
        # (enemy, elevation) pair so flat `terrain_value` never prunes a lower-
        # elevation tile that shifts a melee attack onto a stripped zone or
        # around a super block.
        if (
            frame.seat == self.seat
            and not escaping
            and enemies
            and any(not c.is_ranged for c in attackers)
        ):
            elev_reps: dict[tuple[Pos, int], Pos] = {}
            for p in tiles:
                for epos in enemies:
                    if snap.distance(p, epos) == 1:
                        ek = (epos, snap.elevation(p))
                        prev = elev_reps.get(ek)
                        if prev is None or key(p) < key(prev):
                            elev_reps[ek] = p
            protected_adj = [p for p in elev_reps.values() if p not in shortlist]
            if protected_adj:
                # Replace the tail of shortlist if needed so protected elevation
                # tiles survive even tight caller caps (e.g. MC's `cap`).
                keep_base = max(MIN_CANDIDATES, cap - len(protected_adj))
                shortlist = shortlist[:keep_base] + [
                    p for p in protected_adj if p not in shortlist[:keep_base]
                ]
        # Even when a stripped frame is resolving an attack card (e.g.
        # Explosive Exit), keep a few top retreat tiles in the shortlist so
        # position_value can compare fleeing against pressing the fight.
        if (
            frame.seat == self.seat
            and is_stripped
            and params.caution > 0
            and not escaping
            and enemies
        ):
            retreat_k = max(4, cap // 4)
            retreat = sorted(
                tiles,
                key=lambda p: (
                    -(
                        S.objective_value(snap, frame, p, params, plan)
                        + S.terrain_value(snap, p, params)
                        + 0.5 * min(snap.distance(p, e) for e in enemies)
                    ),
                    p.y,
                    p.x,
                ),
            )[:retreat_k]
            for p in retreat:
                if p not in shortlist:
                    shortlist.append(p)
        if frame.pos is not None and frame.pos in tiles and frame.pos not in shortlist:
            shortlist.append(frame.pos)
        return shortlist

    # ------------------------------------------------------------------
    # attack_target
    # ------------------------------------------------------------------

    def _attack_target(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        frame = snap.frame(pending.get("frameId"))
        card = self._resolving_card(snap, frame)
        prof = self.opponent_profile(snap)
        if frame is None or card is None:
            return self._random_choice("attack_target", options)
        fparams = self.params_for(frame, snap)
        focus_id, focus_weight = self._focus_weight(
            self.team_plan(snap), FOCUS_TARGET_WEIGHT, frame
        )
        values = []
        for option in options:
            zones = {str(z): int(d) for z, d in (option.get("zones") or {}).items()}
            if str(option.get("kind")) == "frame":
                target = snap.frame(str(option.get("id")))
                if target is None:
                    values.append(0.0)
                    continue
                distance = snap.distance(frame.pos, target.pos) if (frame.pos and target.pos) else None
                delta_elev = (snap.elevation(frame.pos) - snap.elevation(target.pos)) if (frame.pos and target.pos) else 0
                exp_blk, _ = S.inferred_tactical_expectations(frame, target, cur_dist=distance, delta_elev=delta_elev)
                value = S.zone_attack_value(
                    card, zones, target, prof, fparams,
                    expected_block=exp_blk, actor=frame,
                )
                if target.id == focus_id:
                    value *= 1.0 + focus_weight
                values.append(value)
            else:
                token = next(
                    (t for t in snap.tokens if t.id == str(option.get("id"))), None
                )
                if token is None or frame.pos is None:
                    values.append(0.0)
                    continue
                if token.kind == "image":
                    values.append(
                        S.image_value(snap, frame, card, token, prof, fparams)
                    )
                else:
                    values.append(
                        S.token_value(
                            snap, frame, card, frame.pos, token, fparams
                        )
                    )
        index = S.softmax_pick(values, fparams.temperature * 0.3, self.rng)
        chosen = options[index]
        return Command(
            "attack_target",
            self.seat,
            {"kind": str(chosen["kind"]), "id": str(chosen["id"])},
        )

    # ------------------------------------------------------------------
    # choose_block  (compulsory -- there is no "decline")
    # ------------------------------------------------------------------

    def _choose_block(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        frame = snap.frame(pending.get("frameId"))
        costs = []
        hector_free = (
            frame is not None
            and frame.name == "Hector MkI"
            and not self._hector_used(snap, frame)
        )
        # Against Guard Break the order matters and the engine deliberately
        # leaves it to the player. Blocking continues while any remaining card
        # covers any still-open zone, and one card clears every zone it has a
        # block in -- so spending the widest blocker first can answer the whole
        # attack with one card where spending a narrow one first costs two.
        guard_break = self._incoming_is_guard_break(snap)
        for option in options:
            card = self.card(option.get("key"))
            zones = [str(z) for z in (option.get("zones") or ZONES)]
            if card is None:
                costs.append(10.0)
                continue
            width = 0.0
            if guard_break:
                covered = sum(1 for z in zones if card.blocks.get(z, 0) > 0)
                width = GUARD_BREAK_WIDTH * max(0, covered - 1)
            if any(card.blocks.get(z, 0) >= 2 for z in zones):
                costs.append(-2.0 - width)      # super block: never discarded
                continue
            cost = self._card_loss(snap, frame, card, option)
            # Hector's first block each turn is not discarded either, so the
            # first one is nearly as cheap as a super block.
            costs.append((cost * 0.1 - 1.0 if hector_free else cost) - width)
        index = min(range(len(costs)), key=lambda i: (costs[i], i))
        return Command(
            "choose_block", self.seat, {"uid": str(options[index]["uid"])}
        )

    def _incoming_card(self, snap: Snapshot) -> Optional[CardInfo]:
        """The card currently resolving -- during a block, the attack itself.

        Deliberately not filtered to our own frames: what is hitting us belongs
        to the opponent, so `snap.resolving["frameId"]` is the *attacker* while
        `pending["frameId"]` is us, the defender. This wants the attacker.

        The log fallback matches on the card key only, never on a frame name,
        so it is unaffected by two frames sharing a name.
        """
        told = snap.resolving
        if told is not None:
            key = told.get("key")
            return self.card(str(key)) if key else None
        for entry in reversed(list(snap.log)):
            match = _RESOLVES_RE.match(str(entry.get("text", "")))
            if match:
                return self.card(match.group("key"))
        return None

    def _incoming_is_guard_break(self, snap: Snapshot) -> bool:
        """Is the attack we are being asked to block a Guard Break?

        The engine says so directly on the attack in flight when the caller
        supplies `resolving`; otherwise read it off the attacking card.
        """
        told = snap.resolving
        attack = told.get("attack") if told else None
        if attack is not None and "guardBreak" in attack:
            return bool(attack["guardBreak"])
        incoming = self._incoming_card(snap)
        return bool(incoming and incoming.guard_break)

    def _hector_used(self, snap: Snapshot, frame: FrameView) -> bool:
        marker = "Hector's first block of the turn is not discarded"
        return any(
            entry.get("turn") == snap.turn and marker in str(entry.get("text", ""))
            for entry in snap.log
        )

    def _card_loss(
        self,
        snap: Snapshot,
        frame: Optional[FrameView],
        card: CardInfo,
        option: Mapping[str, Any],
    ) -> float:
        """What it costs to spend this card as a block.

        A card that has already resolved costs almost nothing -- its action is
        spent. An unresolved one forfeits whatever it was going to do, which
        is exactly the trade a cheap fast attack is trying to force.
        """
        uid = str(option.get("uid"))
        resolved = False
        if frame is not None:
            for ref in frame.committed + frame.on_field:
                if ref.uid == uid:
                    resolved = ref.resolved
                    break
        if resolved:
            return 0.1 + 0.05 * len(card.block_zones)
        if frame is not None and card.is_attack and card.group in self._reloading(frame):
            # It is about to be swallowed by the reload and do nothing at all,
            # so spending it on a block forfeits nothing.
            return 0.15
        fparams = self.params_for(frame, snap)
        forfeit = sum(card.attacks.values()) * fparams.aggression
        forfeit += 0.4 * len(card.block_zones)
        forfeit += 0.05 * card.init
        if frame is not None and frame.pos is not None and card.is_attack:
            # Only count the attack we were actually going to land.
            reachable = any(
                S.can_reach_target(snap, frame, card, frame.pos, e, self._los)
                for e in snap.enemies()
            )
            if not reachable:
                forfeit *= S.NO_TARGET + 0.35
        return forfeit

    # ------------------------------------------------------------------
    # effect_choice
    # ------------------------------------------------------------------

    def _effect_choice(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        if any("mulligan" in o for o in options):
            keep = self._mulligan(snap, pending)
            for option in options:
                if bool(option.get("mulligan")) == (not keep):
                    return Command("effect_choice", self.seat, dict(option))
        if any("frame" in o and "x" in o for o in options):
            return Command(
                "effect_choice", self.seat, dict(self._shove(snap, options))
            )
        # A bare list of tiles: a drone's move, Ace Reflexes, a Teleport. All
        # of them want the same thing -- somewhere useful to stand.
        if options and all(
            "x" in o and "y" in o and "frame" not in o for o in options
        ):
            return Command(
                "effect_choice", self.seat, dict(self._pick_tile(snap, options))
            )
        # A list of things to shoot at: the drone's target, which may be an
        # enemy frame or one of its Ephemeral Images.
        if options and all(("frame" in o) or ("token" in o) for o in options):
            return Command(
                "effect_choice", self.seat, dict(self._pick_victim(snap, options))
            )
        # Parallel Action: a second hand, and which of the actions already face
        # down to throw away for it.
        if any("swap" in o for o in options):
            return Command(
                "effect_choice", self.seat, dict(self._pick_swap(snap, pending, options))
            )
        if any("exhaust" in o for o in options):
            return Command(
                "effect_choice", self.seat, dict(self._pick_exhaust(snap, pending, options))
            )
        return Command("effect_choice", self.seat, dict(options[0]))

    def _pick_exhaust(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        """Choose which card to exhaust: rate cards and exhaust the lowest-value one."""
        frame = snap.frame(pending.get("frameId"))
        prof = self.opponent_profile(snap)
        fparams = self.params_for(frame, snap)
        health = frame.health if frame is not None else {z: 3 for z in ZONES}
        rated: list[tuple[float, Mapping[str, Any]]] = []
        for option in options:
            card = self.card(str(option.get("key")))
            if card is None:
                continue
            rated.append(
                (
                    S.score_hand(
                        [card], prof, fparams, health, turn=snap.turn
                    ),
                    option,
                )
            )
        if not rated:
            return options[0]
        return min(rated, key=lambda pair: pair[0])[1]

    def _pick_swap(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        """Parallel Action, both halves: worst card out, best card in.

        Rated one card at a time with the same function that rates a whole
        turn's hand, which is crude -- it cannot see that the two remaining
        actions want to be from the same weapon -- but it is the same yardstick
        the planner uses, so the swap at least moves in the planner's direction.
        """
        frame = snap.frame(pending.get("frameId"))
        prof = self.opponent_profile(snap)
        fparams = self.params_for(frame, snap)
        health = frame.health if frame is not None else {z: 3 for z in ZONES}
        rated: list[tuple[float, Mapping[str, Any]]] = []
        for option in options:
            card = self.card(str(option.get("key")))
            if card is None:
                continue
            rated.append(
                (
                    S.score_hand(
                        [card], prof, fparams, health, turn=snap.turn
                    ),
                    option,
                )
            )
        if not rated:
            return options[0]
        outgoing = any(o.get("swap") == "out" for o in options)
        if outgoing:
            worst_score, worst = min(rated, key=lambda pair: pair[0])
            done = next((o for o in options if o.get("done")), None)
            # Only spend the swap on something actually poor: a hand rated at
            # or above what the planner already chose is not worth churning.
            if done is not None and worst_score >= self._swap_floor(rated):
                return done
            return worst
        return max(rated, key=lambda pair: pair[0])[1]

    @staticmethod
    def _swap_floor(rated: Sequence[tuple[float, Mapping[str, Any]]]) -> float:
        """The middle of what is on offer -- swap the below-average half."""
        scores = sorted(score for score, _ in rated)
        return scores[len(scores) // 2]

    def _pick_tile(
        self, snap: Snapshot, options: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        """Stand where whatever is going there can actually do its job.

        Deliberately crude -- this answers a drone's move, a drone's placement,
        a reflex step and a Teleport with one rule, and none of them is worth a
        search. The rule is "get to the distance the thing wants to be at":
        that is 1 for anything melee, and its printed range for something that
        shoots, which the engine puts on the option as `reach`. Without that a
        Gun Tower -- immobile, two hit points, range 8 -- would be built in the
        enemy's face and die for nothing. Ties break toward the frame the team
        is already focusing on.
        """
        focus_id, _ = self._focus_weight(self.team_plan(snap), 0.0)
        marks = [
            f for f in snap.enemies() if f.pos is not None
        ]
        if not marks:
            return options[0]
        best, best_score = options[0], -1e9
        for option in options:
            pos = Pos(int(option["x"]), int(option["y"]))
            want = max(1, int(option.get("reach") or 0))
            gaps = [(snap.distance(pos, f.pos), f) for f in marks]
            gap, nearest = min(gaps, key=lambda pair: pair[0])
            # For melee (`want` 1) this is the old "adjacent is best, then as
            # close as you can get", in the same order.
            score = -abs(float(gap) - want)
            if nearest.id == focus_id:
                score += 0.5
            if score > best_score:
                best, best_score = option, score
        return best

    def _pick_victim(
        self, snap: Snapshot, options: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        """Whom a drone shoots: the focus target, else whoever is closest to dead."""
        focus_id, _ = self._focus_weight(self.team_plan(snap), 0.0)
        best, best_score = options[0], -1e9
        for option in options:
            if option.get("token"):
                # An image: worth a third of a real hit, and worth stripping.
                score = 0.5
            else:
                target = snap.frame(str(option.get("frame")))
                if target is None:
                    continue
                score = 3.0 - 0.4 * target.total_remaining
                if target.seat == self.seat:
                    # Several cards offer "target frame" without saying whose
                    # (Lockdown, Doom, System Override). Ours is never the
                    # answer when an enemy is on the list; when the card is a
                    # kindness (Battlefield Repairs, Encode) every option is
                    # ours and this shifts them all alike.
                    score -= 5.0
                if target.id == focus_id:
                    score += 1.5
            if score > best_score:
                best, best_score = option, score
        return best

    def _mulligan(self, snap: Snapshot, pending: Mapping[str, Any]) -> bool:
        """True to keep the hand. Kuwagata's once-per-game redraw."""
        frame = snap.frame(pending.get("frameId"))
        if frame is None or not frame.hand:
            return True
        cards = [self.card(key) for _uid, key in frame.hand]
        cards = [c for c in cards if c is not None]
        if not cards:
            return False
        prof = self.opponent_profile(snap)
        fparams = self.params_for(frame, snap)
        # Redraw a hand that cannot cover a lethal threat, or one with nothing
        # to hit with at all.
        best_pair = min(
            (
                S.survival_deficit(
                    [a, b], prof, frame.health,
                    caution=fparams.caution, last_hit=frame.last_hit
                )
                for a, b in combinations(cards, 2)
            ),
            default=0.0,
        )
        if best_pair > 0:
            return False
        attackers = sum(1 for c in cards if c.is_attack)
        blockers = sum(1 for c in cards if c.block_zones)
        return attackers >= 1 and blockers >= 1

    def _shove(
        self, snap: Snapshot, options: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        """`Frame_Call of Nature`: pick where to shove an enemy.

        Drag them off objective tiles and into the reach of whatever we still
        have committed.
        """
        prof = self.opponent_profile(snap)
        params = self.params
        objective_tiles = {t for obj in snap.objectives if not obj.settled for t in obj.tiles}
        best = options[0]
        best_score = -1e9
        for option in options:
            target = snap.frame(str(option.get("frame")))
            if target is None:
                continue
            dest = Pos(int(option["x"]), int(option["y"]))
            score = 0.0
            if target.pos in objective_tiles and dest not in objective_tiles:
                score += 3.0 * params.objective_weight
            if dest in objective_tiles:
                score -= 3.0 * params.objective_weight
            for mine in snap.mine():
                if mine.pos is None:
                    continue
                for ref in mine.committed:
                    card = self.card(ref.key)
                    if card is None or not card.is_attack or ref.resolved:
                        continue
                    moved = replace(target, pos=dest)
                    if S.can_reach_target(snap, mine, card, mine.pos, moved, self._los):
                        score += S.attack_value(
                            snap, mine, card, mine.pos, moved, prof,
                            self.params_for(mine, snap),
                        )
            if score > best_score:
                best_score, best = score, option
        return best

    # ------------------------------------------------------------------
    # echo_card
    # ------------------------------------------------------------------

    def _echo_card(
        self,
        snap: Snapshot,
        pending: Mapping[str, Any],
        options: Sequence[Mapping[str, Any]],
    ) -> Command:
        """Echoes of the fallen: a free extra card that can block. Always take it."""
        prof = self.opponent_profile(snap)
        hosts = [o for o in options if o.get("host")]
        if not hosts:
            return Command("echo_card", self.seat, dict(options[0]))
        best = max(
            hosts,
            key=lambda o: self._echo_host_value(snap, str(o["host"]), prof),
        )
        return Command(
            "echo_card", self.seat, {"dead": str(best["dead"]), "host": str(best["host"])}
        )

    def _echo_host_value(self, snap: Snapshot, host_id: str, prof: S.Profile) -> float:
        host = snap.frame(host_id)
        if host is None:
            return -1.0
        # The frame most likely to be shot at, and most likely to die if it is.
        frailty = 1.0 - host.total_remaining / max(1, sum(host.armour.values()))
        return self._pressure(snap, host, prof) * (1.0 + frailty)

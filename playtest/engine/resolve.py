"""Turn and phase state machine, and the initiative queue.

`advance()` drives the game forward until it needs a decision, at which point
it parks a `PendingDecision` on the state and returns. Every decision -- human
or AI -- comes back in through `handle_command()`. That is the only way the
game moves, which is what makes an AI-vs-AI headless game the same code path
as a human game.

Turn structure (rules.tex:366): planning -> action -> cleanup, five times.
"""

from __future__ import annotations

import contextlib
import itertools
import random
import threading
import uuid
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from . import cards as cardlib
from . import combat
from . import effects
from . import hazards
from . import keywords as kw
from . import objectives as objectivelib
from . import rulesets as rulesetlib
from .state import (
    CardInstance,
    FrameState,
    GameState,
    Resolution,
    apply_status,
    deal_damage,
    discard_card,
    discard_committed_card,
    draw,
    destroy_frame,
    move_card,
    record_movement,
    tick_statuses,
    victory_points,
)
from .types import (
    ACTIONS_PER_TURN,
    TURNS_PER_GAME,
    Card,
    Command,
    GameConfig,
    PendingDecision,
    Pos,
    Team,
    frame_id_for,
    team_name,
    Tile,
    ZONES,
)

STEPS = ("movement", "effect", "attack")


class IllegalCommand(ValueError):
    """The command was not one the engine offered."""


# --------------------------------------------------------------------------
# Watching the game happen
# --------------------------------------------------------------------------
#
# A single `apply_command` can cover a great deal: the AI's whole turn runs
# inside the call that answers the human's last decision, and cards that need
# no decision resolve invisibly inside it. To a player that is a jump cut --
# three frames have moved, something is on fire and nothing said so.
#
# `watching()` lets a caller see the beats in between. The callback is handed
# the live state at each moment worth looking at, and is expected to *read* it
# (the server takes a redacted snapshot) and nothing else -- an observer that
# mutates the state would break the purity `apply_command` promises.
#
# Watchers are per-thread: the server runs one game per request thread, and a
# global list would hand one game's callback another game's state.

#: `(state, event) -> None`. `event` is one of "card", "move", "effect",
#: "attack" -- the beat that just finished.
Watcher = Callable[[GameState, str], None]

_watchers = threading.local()


@contextlib.contextmanager
def watching(callback: Watcher) -> Iterator[None]:
    """Call `callback(state, event)` at each beat of resolution, in this thread."""
    active = getattr(_watchers, "list", None)
    if active is None:
        active = []
        _watchers.list = active
    active.append(callback)
    try:
        yield
    finally:
        active.remove(callback)


def _beat(state: GameState, event: str) -> None:
    for callback in list(getattr(_watchers, "list", None) or ()):
        callback(state, event)


# --------------------------------------------------------------------------
# Featureless board (tests only)
# --------------------------------------------------------------------------


class FlatBoard:
    """A featureless `BoardProtocol` for tests that do not care about terrain.

    Real games use `engine.board.Board`; this is **not** a fallback for it.
    Its geometry (adjacency, Chebyshev range, movement with elevation and
    obstacle costs) is real, so a test can build a board by editing tiles --
    but it has no terrain to reason about, so it cannot judge line of sight
    and refuses to pretend otherwise. See `has_line_of_sight`.
    """

    def __init__(
        self,
        width: int = 15,
        height: int = 16,
        *,
        los_always_clear: bool = False,
    ) -> None:
        self.width = width
        self.height = height
        #: Opt-in: answer every line-of-sight question with "clear". Only a
        #: caller that has decided it does not care about LoS may ask for
        #: this; the default refuses rather than inventing an answer.
        self.los_always_clear = los_always_clear
        self._tiles = {
            Pos(x, y): Tile(Pos(x, y))
            for x in range(width) for y in range(height)
        }

    def tile(self, pos: Pos) -> Tile:
        return self._tiles.get(pos, Tile(pos))

    def in_bounds(self, pos: Pos) -> bool:
        return 0 <= pos.x < self.width and 0 <= pos.y < self.height

    def neighbours(self, pos: Pos) -> list[Pos]:
        out = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if dx or dy:
                    nxt = Pos(pos.x + dx, pos.y + dy)
                    if self.in_bounds(nxt):
                        out.append(nxt)
        return out

    def distance(self, a: Pos, b: Pos) -> int:
        return max(abs(a.x - b.x), abs(a.y - b.y))

    def reachable(self, start, budget, *, occupied=frozenset(), flying=False,
                  climb_free=False):
        seen = {start: 0}
        frontier = [start]
        while frontier:
            pos = frontier.pop(0)
            cost = seen[pos]
            if cost >= budget:
                continue
            for nxt in self.neighbours(pos):
                if nxt in occupied or self.tile(nxt).impassable:
                    continue
                if not flying and self.tile(nxt).obstacle:
                    continue
                step = cost + 1
                if not flying and not climb_free:
                    climb = self.tile(nxt).elevation - self.tile(pos).elevation
                    if climb > 0:
                        step += climb
                if step <= budget and step < seen.get(nxt, 10**6):
                    seen[nxt] = step
                    frontier.append(nxt)
        return seen

    def path(self, start, goal, budget, *, occupied=frozenset(), flying=False,
             climb_free=False):
        reach = self.reachable(start, budget, occupied=occupied, flying=flying,
                               climb_free=climb_free)
        return [start, goal] if goal in reach else None

    def has_line_of_sight(self, attacker, target, *, occupied=frozenset(),
                          flying_attacker=False, flying_target=False):
        """Refuses to answer unless the caller opted into `los_always_clear`.

        Line of sight is a load-bearing rule -- it gates every ranged attack,
        the AI's threat model and the client's shading. A featureless board
        answering "clear" to everything would not fail; it would quietly play
        a different game. So this raises instead of guessing.
        """
        if self.los_always_clear:
            return True
        raise NotImplementedError(
            "FlatBoard has no terrain and cannot judge line of sight. Use "
            "engine.board.Board for a real game, or construct "
            "FlatBoard(los_always_clear=True) to state explicitly that this "
            "caller does not care about LoS."
        )


#: The server or workstream B1 can install a real battlefield builder here.
#: It is called as `factory(state, config)` and must set `state.board`, place
#: frames, and register objectives via `objectives.create_objective`.
BoardFactory = Callable[[GameState, GameConfig], None]
_BOARD_FACTORY: Optional[BoardFactory] = None


def set_board_factory(factory: Optional[BoardFactory]) -> None:
    global _BOARD_FACTORY
    _BOARD_FACTORY = factory


def _real_battlefield(state: GameState, config: GameConfig) -> None:
    """Deal a real board from the terrain decks (workstream B1's `setup.py`).

    Terrain decks come from `config.terrain_decks`, or are dealt round-robin
    from the shipped `decks/deck_terrain_*.csv` using the game's own rng, so
    the whole battlefield is reproducible from the seed.
    """
    from . import setup as _setup

    available = list(_setup.available_deck_pairs())
    chosen = dict(config.terrain_decks or {})
    pool = [name for name in available if name not in chosen.values()]
    state.rng.shuffle(pool)
    decks = {}
    for seat in state.seats:
        name = chosen.get(seat) or (pool.pop() if pool else available[0])
        # One call loads and validates the 10-card terrain deck and its
        # 5-card objective deck (rules.tex:253).
        decks[seat] = _setup.load_deck_pair(name)
        state.note(f"{team_name(seat)} brings terrain deck {name}")

    field = _setup.deal_battlefield(
        decks, rng=state.rng, frames_per_side=config.frames_per_side
    )
    state.board = field.board
    for info in field.objectives:
        objectivelib.create_objective(
            state,
            info.name,
            info.owner,
            defend=info.defend_points,
            attack=info.attack_points,
            tiles=info.tiles,
            spawns=info.token_tiles,
            text=info.rules_text,
            card_tiles=info.card_tiles,
        )
    # Deployment is a real decision, one frame at a time, alternating seats
    # (rules.tex Setup). `state.queue` holds the seats still to place.
    # "the player who deployed first receives the priority marker".
    order = _setup.deployment_order(config.frames_per_side, first_seat=state.seats[0])
    state.queue = list(order)
    state.priority = order[0] if order else state.seats[0]


def deployment_tiles(state: GameState, seat: Team) -> list[Pos]:
    """Legal, unoccupied deployment tiles for `seat` -- its own nearest edge."""
    from . import setup as _setup

    return [
        pos for pos in _setup.deployment_tiles(state.board, seat)
        if state.frame_at(pos) is None
    ]


def _objective_setup_decision(state: GameState) -> bool:
    """Ask anything the objectives still want at setup. True if one was asked.

    Fugitives, gangs and refugees go down -- and the bomb carrier is picked --
    once every frame is placed, so whoever is deciding can see the board they
    are deciding against. `objectives.setup_decision` knows which objective
    wants what; this only parks the answer.
    """
    decision = objectivelib.setup_decision(state)
    if decision is None:
        return False
    state.pending = decision
    return True


def _build_battlefield(state: GameState, config: GameConfig) -> None:
    """Deal the battlefield, or fail. There is deliberately no fallback.

    This used to swallow any exception from `_real_battlefield` and carry on
    with a featureless board. That is the worst possible failure mode: the
    game would keep playing, but on flat ground with unlimited line of sight,
    silently producing wrong rules. A broken setup must stop the game.
    """
    if _BOARD_FACTORY is not None:
        _BOARD_FACTORY(state, config)
    else:
        _real_battlefield(state, config)
    if state.board is None:
        raise RuntimeError(
            "the board factory did not set state.board -- a game cannot be "
            "played without a battlefield"
        )


# --------------------------------------------------------------------------
# New game
# --------------------------------------------------------------------------


def _resolve_deck_dir(deck_name: str, deck_dir: Optional[Any]) -> Optional[Any]:
    """Return `deck_dir` if `deck_name` exists there, else None (fall back to repo decks)."""
    if deck_dir is None or cardlib.is_local_deck_name(deck_name) or cardlib.is_ga_deck_name(deck_name):
        return None
    from pathlib import Path
    cand = cardlib.deck_path(deck_name, Path(deck_dir))
    return Path(deck_dir) if cand.is_file() else None


def _opening_hand(deck_name: str, deck_dir: Optional[Any] = None) -> list[str]:
    """Opening hand from the deck CSV (`is_opening_hand == 1`) or `local:<id>`."""
    return cardlib.read_opening_hand(deck_name, deck_dir=_resolve_deck_dir(deck_name, deck_dir))


def _seat_frame_ids(
    seat: Team, specs: Sequence[Any]
) -> list[str]:
    """Ids for one seat's frames: model name, numbered only where it repeats."""
    total: dict[str, int] = {}
    for spec in specs:
        total[spec.name] = total.get(spec.name, 0) + 1
    seen: dict[str, int] = {}
    out: list[str] = []
    for spec in specs:
        seen[spec.name] = seen.get(spec.name, 0) + 1
        ordinal = seen[spec.name] if total[spec.name] > 1 else None
        out.append(frame_id_for(seat, spec.name, ordinal))
    return out


def _build_frame(
    state: GameState,
    seat: Team,
    frame_id: str,
    spec: Any,
    deck_name: str,
    catalogue: Mapping[str, Card],
    *,
    deck_dir: Optional[Any] = None,
    deck_definition: Optional[Mapping[str, Any]] = None,
) -> FrameState:
    rules = state.rules
    frame = FrameState(
        id=frame_id,
        seat=seat,
        spec=spec,
        status_magnitude=(
            int(getattr(rules, "status_magnitude", 2)) if rules is not None else 2
        ),
        base_draw=(
            int(getattr(rules, "base_draw", 7)) if rules is not None else 7
        ),
    )
    frame.shields = spec.shield

    if deck_definition is not None and deck_definition.get("cards") is not None:
        raw_keys = [str(k) for k in (deck_definition.get("cards") or ())]
        deck: list[Card] = []
        missing: list[str] = []
        for key in raw_keys:
            card = catalogue.get(key)
            if card is None:
                missing.append(key)
            else:
                deck.append(card)
        if missing:
            raise ValueError(f"{deck_name}: unknown cards {missing}")
        wanted = [str(k) for k in (deck_definition.get("openingHand") or ())]
    else:
        eff_dir = _resolve_deck_dir(deck_name, deck_dir)
        deck = cardlib.load_deck(deck_name, catalogue, deck_dir=eff_dir)
        wanted = _opening_hand(deck_name, deck_dir=eff_dir)

    uids: list[str] = []
    for card in deck:
        uid = state.next_uid()
        state.cards[uid] = CardInstance(uid=uid, key=card.key, owner=frame_id)
        uids.append(uid)
    state.rng.shuffle(uids)

    # "choose your starting hand of 7, shuffle the deck then put those 7 on top"
    if wanted:
        chosen: list[str] = []
        pool = list(uids)
        for key in wanted:
            for uid in pool:
                if state.cards[uid].key == key:
                    chosen.append(uid)
                    pool.remove(uid)
                    break
        uids = chosen + pool
    frame.deck = uids
    return frame


def _frame_for_deck_with_defs(
    deck_name: str,
    frame_specs: Mapping[str, Any],
    deck_defs: Mapping[str, Mapping[str, Any]],
) -> Any:
    defn = deck_defs.get(deck_name)
    if defn is not None:
        fname = str(defn.get("frame") or "").strip()
        if fname:
            if fname in frame_specs:
                return frame_specs[fname]
            norm = "".join(ch for ch in fname.lower() if ch.isalnum())
            for spec in frame_specs.values():
                if "".join(ch for ch in spec.name.lower() if ch.isalnum()) == norm:
                    return spec
    return cardlib.frame_for_deck(deck_name, frame_specs)


def new_game(config: GameConfig) -> GameState:
    """Build a fresh game. Deterministic given `config.seed`."""
    if config.ruleset is not None:
        catalogue, frame_specs, rspec = rulesetlib.load_ruleset_data(config.ruleset)
        engine_rules = rspec.engine
        deck_dir = rspec.deck_dir
    else:
        catalogue = cardlib.load_cards()
        frame_specs = cardlib.load_frames()
        engine_rules = rulesetlib.DEFAULT_RULESET.engine
        deck_dir = None
    seed = config.seed if config.seed is not None else random.randrange(2 ** 31)
    state = GameState(
        game_id=uuid.UUID(int=random.Random(seed).getrandbits(128)).hex[:12],
        rng=random.Random(seed),
        catalogue=catalogue,
        board=None,
        seats=(0, 1),
        turn=1,
        phase="setup",
        priority=0,
        rules=engine_rules,
    )
    state.kills = {seat: 0 for seat in state.seats}
    deck_defs = dict(config.deck_definitions or {})
    for seat, decks in ((0, config.player_decks), (1, config.ai_decks)):
        chosen = list(decks[: config.frames_per_side])
        specs = []
        for deck_name in chosen:
            spec = _frame_for_deck_with_defs(deck_name, frame_specs, deck_defs)
            if spec is None:
                raise ValueError(f"cannot tell which frame {deck_name!r} belongs to")
            specs.append(spec)
        for frame_id, spec, deck_name in zip(
            _seat_frame_ids(seat, specs), specs, chosen
        ):
            frame = _build_frame(
                state,
                seat,
                frame_id,
                spec,
                deck_name,
                catalogue,
                deck_dir=deck_dir,
                deck_definition=deck_defs.get(deck_name),
            )
            state.frames[frame.id] = frame
    _build_battlefield(state, config)
    state.seed = seed
    state.note(f"game {state.game_id} begins")
    # The seed stays out of the public log: with the shipped deck CSVs it
    # would let either player replay the rng and read the other's deck order
    # and future draws.
    state.note_private(f"game {state.game_id} seed {seed}")
    state.phase = "setup"
    return state


# --------------------------------------------------------------------------
# Setup: deployment
# --------------------------------------------------------------------------


def _undeployed(state: GameState, seat: Team) -> list[FrameState]:
    return [f for f in state.frames_of(seat, alive_only=False) if f.pos is None]


def _deploy_decision(state: GameState) -> bool:
    """Ask the next seat in the deployment order to place one frame.

    "Each player takes it in turns to put one of their frames on nearest edge
    of their terrain cards" (rules.tex Setup) -- so the seat chooses both
    *which* frame and *where*, and the options enumerate the legal pairs.
    """
    while state.queue:
        seat = state.queue[0]
        frames = _undeployed(state, seat)
        tiles = deployment_tiles(state, seat)
        if not frames or not tiles:
            state.queue.pop(0)
            continue
        options = [
            {"frame": frame.id, "name": frame.spec.name, "x": pos.x, "y": pos.y}
            for frame in frames
            for pos in tiles
        ]
        state.pending = PendingDecision(
            kind="deploy",
            seat=seat,
            prompt=f"Deploy a frame on your edge ({len(frames)} left)",
            options=options,
        )
        return True
    return False


def perform_long_distance_sensing(state: GameState) -> None:
    """Before the first turn, each player reveals all weapons in each of
    their decks by showing one card from each weapon to their opponent
    (rules.tex "Long distance sensing")."""
    state.note("--- Long distance sensing ---")
    for frame in state.frames.values():
        if frame.sensed_weapons:
            continue
        frame_cards = [
            state.catalogue[c.key]
            for c in state.cards.values()
            if c.owner == frame.id and c.key in state.catalogue
        ]
        weapons: dict[str, str] = {}
        for card in frame_cards:
            if card.card_type in ("weapon", "drone") and card.group:
                if card.group not in weapons:
                    weapons[card.group] = card.key
        revealed_keys = [weapons[g] for g in sorted(weapons.keys())]
        frame.sensed_weapons = revealed_keys
        group_list = ", ".join(f"{g} ({weapons[g]})" for g in sorted(weapons.keys()))
        state.note(f"{frame.id} reveals weapons: {group_list}")


def _finish_setup(state: GameState) -> None:
    state.queue = []
    state.note("deployment complete")
    perform_long_distance_sensing(state)
    _begin_planning(state)


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def _begin_planning(state: GameState) -> None:
    if state.turn == 1 and any(not f.sensed_weapons for f in state.frames.values()):
        perform_long_distance_sensing(state)
    state.phase = "planning"
    state.resolution = None
    for frame in state.frames.values():
        frame.turn_flags = {}
        frame.moved_this_turn = False
    kw.start_of_turn(state)
    for frame in state.frames.values():
        if not frame.alive:
            continue
        drawn = draw(state, frame, frame.draw_count)
        state.note(f"{frame.id} draws {len(drawn)}")
    state.queue = [f.id for f in state.frames.values() if f.alive]
    state.note(f"--- turn {state.turn}: planning ---")
    # After the turn flags are cleared and under this turn's heading, so a
    # frame snapping back reads as something that happened this turn.
    effects.start_of_turn(state)


def _planning_decision(state: GameState) -> bool:
    """Emit the next planning decision. True if one was raised."""
    while state.queue:
        frame_id = state.queue[0]
        frame = state.frames[frame_id]
        if not frame.alive:
            state.queue.pop(0)
            continue
        # Kuwagata: "once, during planning; discard your hand and draw a new one"
        if (
            frame.spec.name == "Kuwagata"
            and not frame.mulligan_used
            and not frame.turn_flags.get("mulligan_offered")
        ):
            frame.turn_flags["mulligan_offered"] = True
            state.pending = PendingDecision(
                kind="effect_choice",
                seat=frame.seat,
                prompt=f"{frame.id}: discard your hand and draw a new one?",
                options=[{"mulligan": True}, {"mulligan": False}],
                frame_id=frame.id,
            )
            return True
        pool = effects.commit_pool(state, frame)
        low, high = _commit_range(state, frame, len(pool))
        how_many = str(low) if low == high else f"{low}-{high}"
        state.pending = PendingDecision(
            kind="commit_actions",
            seat=frame.seat,
            prompt=f"Commit {how_many} actions for {frame.id}",
            options=[
                {"uid": uid, "key": state.cards[uid].key} for uid in pool
            ],
            frame_id=frame.id,
            pick_min=low,
            pick_max=high,
        )
        return True
    return _echo_decision(state)


def _echo_decision(state: GameState) -> bool:
    """Echoes of the fallen (rules.tex:386): one offer per defeated frame."""
    for seat in state.seat_cycle():
        alive = [f for f in state.frames_of(seat) if f.alive]
        if not alive:
            continue
        for dead in state.frames.values():
            if dead.seat != seat or dead.alive:
                continue
            if dead.turn_flags.get("echo_offered_turn") == state.turn:
                continue
            if not dead.deck and not dead.discard:
                continue
            dead.turn_flags["echo_offered_turn"] = state.turn
            options: list[dict] = [
                {"dead": dead.id, "host": host.id, "hostName": host.spec.name}
                for host in alive
            ]
            options.append({"decline": True})
            state.pending = PendingDecision(
                kind="echo_card",
                seat=seat,
                prompt=f"Echo of {dead.id}: set its top card beside an ally?",
                options=options,
                frame_id=dead.id,
            )
            return True
    return False


def _end_planning(state: GameState) -> None:
    """Status counters come off at the *end* of planning (rules.tex:391)."""
    for frame in state.frames.values():
        tick_statuses(frame)
    for frame in state.frames.values():
        frame.turn_flags["committed_uids"] = list(frame.committed)
        for uid in list(frame.hand):
            move_card(state, uid, "discard")
    state.phase = "action"
    state.tie_value = None
    state.tie_index = 0
    state.note(f"--- turn {state.turn}: action ---")


# --------------------------------------------------------------------------
# Initiative queue
# --------------------------------------------------------------------------


def _actors(state: GameState) -> list[tuple[int, FrameState, str]]:
    """Every card still waiting to act, with its current initiative."""
    out: list[tuple[int, FrameState, str]] = []
    for frame in state.frames.values():
        if not frame.alive:
            continue
        for uid in list(frame.committed):
            inst = state.cards[uid]
            if inst.location != "committed" or inst.is_echo or getattr(inst, "exhausted", False):
                continue
            card = state.catalogue[inst.key]
            if inst.init_index >= len(card.initiative):
                continue
            out.append(
                (kw.effective_initiative(state, frame, card, inst.init_index),
                 frame, uid)
            )
    return out


def next_actors(state: GameState) -> list[tuple[FrameState, str]]:
    """Every card that could resolve next, all from one seat.

    "In the event of a tie the cards are resolved alternately, moving clockwise
    from the player with the priority marker" (rules.tex:442) settles *whose*
    turn it is, and the alternation is sticky across resolutions at the same
    value so two cards from one seat do not go back to back while the opponent
    still has one waiting. It says nothing about which of that seat's own tied
    cards goes first, because that is the player's call -- so when more than
    one comes back here, the engine asks.
    """
    actors = _actors(state)
    if not actors:
        return []
    best = max(value for value, _, _ in actors)
    tied = [(f, uid) for value, f, uid in actors if value == best]
    cycle = state.seat_cycle()
    if state.tie_value != best:
        state.tie_value = best
        state.tie_index = 0
    for offset in range(len(cycle)):
        seat = cycle[(state.tie_index + offset) % len(cycle)]
        mine = [(f, uid) for f, uid in tied if f.seat == seat]
        if mine:
            state.tie_index = (state.tie_index + offset + 1) % len(cycle)
            return mine
    return tied[:1]


def next_actor(state: GameState) -> Optional[tuple[FrameState, str]]:
    """The single card that resolves next, ignoring the owner's preference."""
    candidates = next_actors(state)
    return candidates[0] if candidates else None


def peek_actor(state: GameState) -> Optional[tuple[FrameState, str]]:
    """Who *would* act next, without advancing the tie alternation.

    `next_actors` moves `tie_index` on as a side effect -- that is how "in the
    event of a tie the cards are resolved alternately" stays honest across
    calls -- so anything that merely wants to *look* has to put it back, or a
    seat gets two cards in a row while the other waits.
    """
    value, index = state.tie_value, state.tie_index
    try:
        return next_actor(state)
    finally:
        state.tie_value, state.tie_index = value, index


def _actor_decision(
    state: GameState, actors: Sequence[tuple[FrameState, str]]
) -> PendingDecision:
    """Which of one seat's tied cards resolves next."""
    seat = actors[0][0].seat
    value = kw.effective_initiative(
        state, actors[0][0],
        state.catalogue[state.cards[actors[0][1]].key],
        state.cards[actors[0][1]].init_index,
    )
    return PendingDecision(
        kind="choose_actor",
        seat=seat,
        prompt=f"{len(actors)} of your actions are tied at initiative {value}",
        options=[
            {"uid": uid, "key": state.cards[uid].key, "frame": frame.id}
            for frame, uid in actors
        ],
    )


def _handle_choose_actor(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    uid = str(cmd.payload.get("uid"))
    option = next((o for o in pending.options if o["uid"] == uid), None)
    _require(option is not None, "that action is not one of the tied ones")
    assert option is not None
    _begin_resolution(state, state.frames[str(option["frame"])], uid)


def _begin_resolution(state: GameState, frame: FrameState, uid: str) -> None:
    inst = state.cards[uid]
    inst.face_down = False
    card = state.catalogue[inst.key]

    # Reload: the next attack from that weapon "has no effect or attack"
    # (rules.tex:963). The card still resolves and the frame still moves, but
    # the effect and attack steps are skipped entirely -- so no block is
    # consumed and no ability of any kind triggers, this card's own Reload
    # included (otherwise a Cannon, which prints Reload on every card, would
    # re-arm on its own dud and lock itself out for the rest of the game).
    spent_reloading = kw.is_reloading_attack(state, frame, card)
    if spent_reloading:
        kw.consume_reload(state, frame, card)

    steps = []
    if kw.movement_budget(state, frame, card) > 0:
        steps.append("movement")
    if not spent_reloading:
        if effects.has_effect_step(card, state, frame):
            steps.append("effect")
        if card.is_attack and not effects.delegates_attack(card):
            steps.append("attack")
            if frame.turn_flags.get("repeat_attacks") and card.key != effects.RELENTLESS:
                steps.append("attack")
    frame.turn_flags.setdefault("committed_uids", list(frame.committed))
    # The controller picks the order, out of the orders the card allows --
    # "Must attack before moving" (Explosive Exit) and the two boosters whose
    # effect has to be in force before they move. With one order left there is
    # nothing to ask, so the card just takes it.
    orders = effects.step_orders(card, steps, state=state, frame=frame)
    state.resolution = Resolution(
        frame_id=frame.id,
        uid=uid,
        steps=list(orders[0]) if orders else steps,
        spent_reloading=spent_reloading,
    )
    state.note(
        f"{frame.id} resolves {card.key} "
        f"(initiative {kw.effective_initiative(state, frame, card, inst.init_index)})"
    )
    _beat(state, "card")
    if len(orders) > 1:
        state.pending = PendingDecision(
            kind="resolve_order",
            seat=frame.seat,
            prompt=f"Order of resolution for {card.key}",
            options=[{"order": list(order)} for order in orders],
            frame_id=frame.id,
        )


def _finish_card(state: GameState) -> None:
    """The card has finished this act: bookkeeping, then back to the queue."""
    res = state.resolution
    state.resolution = None
    if res is None:
        return
    inst = state.cards.get(res.uid)
    if inst is None or inst.location != "committed":
        return
    frame = state.frames[res.frame_id]
    card = state.catalogue[inst.key]
    inst.init_index += 1
    inst.resolved = True
    inst.resolved_turn = state.turn
    inst.persist_left = card.persistence
    if kw.is_committed(card):
        state.note(f"{card.key} is Committed and is discarded")
        discard_committed_card(state, res.uid)
    elif res.spent_reloading:
        # "That attack has no effect or attack, and then this card is
        # discarded" (rules.tex:963). It must not persist: a Reload card
        # prints \infty so that the *marker* stays on the table until the
        # weapon fires, and this is the card that just fired it. Falling
        # through to the persistence rules parked the spent dud in the aside
        # row for the rest of the game -- doing nothing, and never coming back
        # to the deck.
        state.note(f"{card.key} finished reloading and is discarded")
        discard_card(state, res.uid)
    elif kw.is_reload(card):
        # A card spent as the reload dud triggers no abilities, its own
        # Reload included -- it must not re-arm the weapon it just cleared.
        kw.start_reload(state, frame, res.uid)
    effects.after_card_resolved(state, frame, res.uid)


# --------------------------------------------------------------------------
# Step execution
# --------------------------------------------------------------------------


def _run_steps(state: GameState) -> bool:
    """Run resolution steps until one needs a decision. True if parked."""
    res = state.resolution
    if res is None:
        return False
    frame = state.frames[res.frame_id]
    card = state.catalogue[state.cards[res.uid].key]
    while True:
        if not frame.alive or state.cards[res.uid].location != "committed":
            state.resolution = None
            return False
        if res.attack is not None:
            # Resume an attack that is part-way through its block decisions.
            if _block_loop(state):
                return True
            combo_uid = res.effect_state.pop("combo_uid", None)
            if combo_uid and _attack_step(state, frame, combo_uid):
                return True
            continue
        if not res.steps:
            break
        step = res.steps[0]
        res.step = step
        if step == "movement":
            if _movement_decision(state, frame, card):
                return True
            res.steps.pop(0)
        elif step == "effect":
            res.steps.pop(0)
            decision = effects.resolve_effect(state, frame, res.uid)
            if decision is not None:
                res.effect_state["awaiting"] = True
                state.pending = decision
                return True
            _beat(state, "effect")
        else:
            res.steps.pop(0)
            if _attack_step(state, frame, res.uid):
                return True
            combo_uid = res.effect_state.pop("combo_uid", None)
            if combo_uid and _attack_step(state, frame, combo_uid):
                return True
    res.step = ""
    _finish_card(state)
    return False


#: How far past the budget a movement decision prices tiles it is *not*
#: offering. Two is enough to cover a climb the frame cannot afford (entering
#: elevation 2 from the ground costs 3), which is the case that otherwise reads
#: as the engine refusing a step for no stated reason.
OUT_OF_REACH_MARGIN = 2


def _walk(state: GameState, frame: FrameState, card: Card, budget: int):
    """`walk_options` plus the effects that re-price it, at one budget."""
    options = state.walk_options(
        frame, budget,
        flying=kw.is_flying(frame),
        climb_free=effects.ignores_elevation(state, frame),
    )
    return effects.adjust_move_options(state, frame, budget, options)


def _out_of_reach(
    state: GameState,
    frame: FrameState,
    card: Card,
    budget: int,
    options: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Tiles the frame cannot afford *because of the terrain*, priced.

    Not answers -- they go in `context`, never in `options`. The point is the
    unexplained refusal: a tile that is simply too far away explains itself,
    but one the frame is standing next to and still cannot enter does not, and
    a player looking at a gap in the green is left inferring a rule from an
    absence. So this keeps only the tiles whose step off the frontier costs
    more than a step, which is exactly the climbs (entering elevation 2 from
    the ground is 3) and nothing else.
    """
    if state.board is None:
        return []
    reached = {(o["x"], o["y"]): int(o["cost"]) for o in options}
    out: list[dict[str, Any]] = []
    for option in _walk(state, frame, card, budget + OUT_OF_REACH_MARGIN):
        spot = (option["x"], option["y"])
        if spot in reached:
            continue
        cost = int(option["cost"])
        steps = [
            cost - reached[(n.x, n.y)]
            for n in state.board.neighbours(Pos(*spot))
            if (n.x, n.y) in reached
        ]
        if steps and min(steps) > 1:
            out.append({"x": spot[0], "y": spot[1], "cost": cost})
    return out


def _movement_decision(state: GameState, frame: FrameState, card: Card) -> bool:
    """The card's movement step. True if it parked on a decision.

    Behind Ephemeral Images this is several decisions rather than one: "these
    tokens use this frame's actions", so all three images walk. They are asked
    in an order the engine shuffles (`effects.begin_image_walk`), because the
    order itself would otherwise be the tell -- the real image moving first,
    every turn, is a free answer to the only question the card asks. The step
    loop comes back here after each answer and the queue drains one image at a
    time; the entry for the real image is the frame's own move below.
    """
    if not effects.is_cloaked(state, frame):
        return _frame_move_decision(state, frame, card)
    budget = kw.movement_budget(state, frame, card)
    if budget <= 0:
        return False
    effects.begin_image_walk(state, frame)
    while True:
        token_id = effects.image_walk_head(state, frame)
        if token_id is None:
            effects.end_image_walk(state, frame)
            return False
        if effects.image_is_real(state, frame, token_id):
            if _frame_move_decision(state, frame, card):
                return True
            effects.image_walk_pop(state, frame)
            continue
        decision = effects.image_move_decision(state, frame, token_id, budget)
        if decision is not None:
            state.pending = decision
            return True
        effects.image_walk_pop(state, frame)


def _frame_move_decision(
    state: GameState, frame: FrameState, card: Card
) -> bool:
    budget = kw.movement_budget(state, frame, card)
    if budget <= 0 or frame.pos is None or state.board is None:
        return False
    res = state.resolution
    if res is not None and res.effect_state.get("walked"):
        # Already taken this step. Only reachable if the images came down
        # part-way through their walk, which would otherwise hand the frame a
        # second move out of the same card.
        return False
    options = _walk(state, frame, card, budget)
    if not options:
        return False
    beyond = _out_of_reach(state, frame, card, budget, options)
    cloaked = effects.is_cloaked(state, frame)
    rec = effects._images(state).get(frame.id) if cloaked else None
    real_token = rec.get("real") if rec else None
    if cloaked and frame.pos:
        prompt = f"{card.name}: move REAL {frame.id} at ({frame.pos.x},{frame.pos.y}) (up to {budget})"
    else:
        prompt = f"{card.name}: move {frame.id} (up to {budget})"
    ctx = {"budget": budget}
    if beyond:
        ctx["outOfReach"] = beyond
    if cloaked and frame.pos:
        ctx["pos"] = {"x": frame.pos.x, "y": frame.pos.y}
        ctx["is_real"] = True
        if real_token:
            ctx["token"] = real_token
    state.pending = PendingDecision(
        kind="move",
        # Normally the frame's own seat -- but System Override hands the next
        # move of a frame to whoever played it.
        seat=effects.move_chooser(state, frame),
        # Named after the card, because a card with several steps asks several
        # questions and the corner panel says "Gravity Well" throughout all of
        # them. Without the name here, the movement step of a card that also
        # places something reads as part of the placing.
        prompt=prompt,
        options=options,
        frame_id=frame.id,
        context=ctx,
    )
    return True


def _attack_step(state: GameState, frame: FrameState, uid: str) -> bool:
    card = state.catalogue[state.cards[uid].key]
    options = combat.legal_targets(state, frame, card)
    if not options:
        state.note(f"{card.key} has no legal target")
        return False
    if len(options) == 1:
        _declare(state, frame, uid, options[0])
        return _block_loop(state)
    state.pending = PendingDecision(
        kind="attack_target",
        seat=frame.seat,
        prompt=f"Choose a target for {card.key}",
        options=options,
        frame_id=frame.id,
        context={"uid": uid},
    )
    return True


def _declare(state: GameState, frame: FrameState, uid: str, choice: Mapping) -> None:
    res = state.resolution
    attack = combat.declare_attack(
        state, frame, uid,
        target_kind=str(choice["kind"]), target_id=str(choice["id"]),
    )
    if res is not None:
        res.attack = attack


def _block_loop(state: GameState) -> bool:
    """Work through blocks and damage. True if parked on a block decision."""
    res = state.resolution
    if res is None or res.attack is None:
        return False
    attack = res.attack
    while attack.current is not None:
        target = attack.current
        if getattr(target, "exhaust_pending", False):
            target.exhaust_pending = False
            defender = state.frames.get(target.id)
            if defender is not None:
                dec = effects.exhaust_frame(state, defender)
                if dec is not None:
                    state.pending = dec
                    return True
        decision = combat.next_block_decision(state, attack)
        if decision is not None:
            zones, candidates = decision
            defender = state.frames[target.id]
            state.pending = PendingDecision(
                kind="choose_block",
                seat=effects.block_chooser(state, defender, attack),
                prompt=(
                    f"{defender.id} must block "
                    f"{'/'.join(zones)} (blocking is compulsory)"
                ),
                options=[
                    {"uid": uid, "key": state.cards[uid].key, "zones": list(zones)}
                    for uid in candidates
                ],
                frame_id=defender.id,
            )
            res.effect_state["block_zones"] = list(zones)
            return True
        combat.finish_target(state, attack)
        _beat(state, "attack")
        combat.advance_attack(state, attack)
    res.attack = None
    return False


# --------------------------------------------------------------------------
# Cleanup
# --------------------------------------------------------------------------


def cleanup_phase(state: GameState) -> None:
    """The cleanup phase itself (rules.tex:596), without advancing the turn.

    Split out from `_cleanup` so it can be exercised on its own -- calling the
    full step immediately starts the next planning phase and draws cards.
    """
    state.phase = "cleanup"
    state.note(f"--- turn {state.turn}: cleanup ---")
    for frame in state.frames.values():
        reload_markers = set(frame.reloading.values())
        for uid in list(frame.committed):
            inst = state.cards[uid]
            if inst.location != "committed":
                continue
            card = state.catalogue[inst.key]
            if inst.is_echo:
                inst.is_echo = False
                discard_card(state, uid)
                continue
            # A Reload marker stays out until the weapon fires again, whatever
            # the Persistence column says (`Railgun_Kinetic Barrage` prints 0).
            if uid in reload_markers:
                move_card(state, uid, "aside")
                inst.persist_left = None
                continue
            discard_committed_card(state, uid)
        for uid in list(frame.aside):
            inst = state.cards[uid]
            if inst.persist_left is None:
                continue                      # \infty -- permanent
            if inst.persist_left > 0:
                inst.persist_left -= 1
            else:
                discard_card(state, uid)
                state.note(f"{inst.key} expires")
        frame.reloading = {
            group: uid for group, uid in frame.reloading.items()
            if state.cards[uid].location == "aside"
        }
    kw.end_of_turn(state)
    for frame in state.frames.values():
        if frame.alive and frame.deathstrike_until is not None:
            if state.turn >= frame.deathstrike_until:
                if all(frame.damage[z] < frame.spec.armour[z] for z in ZONES):
                    frame.deathstrike_until = None
                    state.note(f"{frame.id} healed back all armour and survives Deathstrike")
                else:
                    state.note(f"{frame.id}'s Deathstrike runs out")
                    frame.deathstrike_until = None
                    destroy_frame(state, frame)
    _terrain_hazards(state)
    effects.end_of_turn(state)
    objectivelib.end_of_turn(state)
    state.rotate_priority()


def _terrain_hazards(state: GameState) -> None:
    """Terrain that hurts whatever ended the turn on it (the Railway's rails).

    Runs before the objectives are counted, so a frame the rails destroy is
    not also holding the ground it died on.
    """
    if state.board is None:
        return
    for frame in list(state.frames.values()):
        if not frame.alive or frame.pos is None:
            continue
        hazard = hazards.hazard_for(state.board.tile(frame.pos))
        if hazard is None:
            continue
        state.note(f"{frame.id} ends the turn on {hazard.what}")
        deal_damage(state, frame, hazard.zone, hazard.amount)


def _cleanup(state: GameState) -> None:
    """Cleanup, and then -- unless it asked something -- roll the turn over.

    The end of a turn can owe the player a question (the Lake Ritual hands out
    a token and the card lets the winner say which frame holds it). The phase
    stays `"cleanup"` while that is outstanding and the driver comes back
    here, so the turn does not roll forward with it unanswered, and it is
    still asked when the ritual is completed on the last turn of the game.
    """
    cleanup_phase(state)
    _finish_cleanup(state)


def _finish_cleanup(state: GameState) -> None:
    """Ask anything cleanup owes; when there is nothing left, roll the turn."""
    decision = objectivelib.cleanup_decision(state)
    if decision is not None:
        state.pending = decision
        return
    state.turn += 1
    max_turns = (
        int(getattr(state.rules, "turns_per_game", TURNS_PER_GAME))
        if state.rules is not None
        else TURNS_PER_GAME
    )
    if state.turn > max_turns:
        state.phase = "finished"
        state.note("game over")
        objectivelib.latch_objectives(state)
    else:
        _begin_planning(state)


# --------------------------------------------------------------------------
# The driver
# --------------------------------------------------------------------------


def advance(state: GameState) -> GameState:
    """Push the game forward until it needs a human/AI decision or ends."""
    guard = 0
    while state.pending is None and state.phase != "finished":
        guard += 1
        if guard > 20000:                     # pragma: no cover - safety net
            raise RuntimeError("engine failed to make progress")
        # Ephemeral Images: the fakes follow the frame wherever it was moved
        # from, and the trick ends when there is nothing left to hide behind.
        effects.sync_images(state)
        effects.sync_cages(state)
        if _team_wiped(state):
            state.phase = "finished"
            state.note("one side has no frames left")
            objectivelib.latch_objectives(state)
            break
        if state.phase == "setup":
            if _deploy_decision(state):
                break
            # Fugitives, gangs and refugees go down once every frame is
            # placed, so their owner can see the board they are hiding one on.
            if _objective_setup_decision(state):
                break
            _finish_setup(state)
        elif state.phase == "cleanup":
            # Parked mid-cleanup on a question the end of the turn owed.
            _finish_cleanup(state)
        elif state.phase == "planning":
            if _planning_decision(state):
                break
            _end_planning(state)
        elif state.phase == "action":
            if state.resolution is not None:
                if _run_steps(state):
                    break
                continue
            if effects.followup_decision(state):
                break
            # Gangs and refugees move at their own initiative, like a drone --
            # so they wait for everything that outranks them. Asked *before*
            # `next_actors`, which advances the tie alternation as a side
            # effect and must therefore be called once per card resolved.
            token_move = objectivelib.token_decision(
                state, max((v for v, _, _ in _actors(state)), default=None)
            )
            if token_move is not None:
                state.pending = token_move
                break
            actors = next_actors(state)
            if not actors:
                _cleanup(state)
                continue
            # Several of this seat's cards are tied. Which of its own goes
            # first is the player's call, not the engine's tie-break.
            if len(actors) > 1:
                state.pending = _actor_decision(state, actors)
                break
            _begin_resolution(state, *actors[0])
            if state.pending is not None:
                break
            if _run_steps(state):
                break
        else:
            state.phase = "finished"
    return state


def _team_wiped(state: GameState) -> bool:
    return any(not any(f.alive for f in state.frames_of(seat)) for seat in state.seats)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def legal_commands(state: GameState, seat: Team) -> list[Command]:
    pending = state.pending
    if pending is None or pending.seat != seat:
        return []
    if pending.kind == "commit_actions":
        uids = [str(o["uid"]) for o in pending.options]
        frame = state.frames.get(str(pending.frame_id)) if pending.frame_id else None
        low, high = _commit_range(state, frame, len(uids))
        return [
            Command("commit_actions", seat, {"uids": list(pair)})
            for size in range(low, high + 1)
            for pair in itertools.combinations(uids, size)
        ]
    return [Command(pending.kind, seat, dict(option)) for option in pending.options]


def _commit_range(
    state: GameState, frame: Optional[FrameState], available: int
) -> tuple[int, int]:
    """How many actions a frame may commit: `(minimum, maximum)`.

    Normally exactly `ACTIONS_PER_TURN`. Hyper ("next turn: play 1 extra
    action") raises the maximum only -- taking the extra action is the point of
    the card, but committing the usual two is never made illegal by it.
    """
    base_actions = (
        int(getattr(state.rules, "actions_per_turn", ACTIONS_PER_TURN))
        if state.rules is not None
        else ACTIONS_PER_TURN
    )
    low = min(base_actions, available)
    high = low if frame is None else min(effects.actions_to_commit(state, frame), available)
    return low, max(low, high)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise IllegalCommand(message)


def handle_command(state: GameState, cmd: Command) -> None:
    """Apply one decision to `state` (already a private copy)."""
    pending = state.pending
    _require(pending is not None, "no decision is pending")
    assert pending is not None
    _require(cmd.kind == pending.kind, f"expected {pending.kind}, got {cmd.kind}")
    _require(cmd.seat == pending.seat, f"decision belongs to seat {pending.seat}")
    state.pending = None
    handler = _HANDLERS.get(cmd.kind)
    _require(handler is not None, f"unsupported command {cmd.kind}")
    assert handler is not None
    handler(state, pending, cmd)


def _handle_commit(state: GameState, pending: PendingDecision, cmd: Command) -> None:
    frame = state.frames[str(pending.frame_id)]
    uids = [str(u) for u in cmd.payload.get("uids", [])]
    allowed = {str(o["uid"]) for o in pending.options}
    _require(len(set(uids)) == len(uids), "duplicate cards committed")
    _require(all(u in allowed for u in uids), "card is not in that frame's hand")
    low, high = _commit_range(state, frame, len(allowed))
    _require(
        low <= len(uids) <= high,
        f"commit {low} actions" if low == high
        else f"commit between {low} and {high} actions",
    )
    for uid in uids:
        move_card(state, uid, "committed")
        state.cards[uid].face_down = True
        state.cards[uid].resolved = False
        state.cards[uid].init_index = 0
    frame.turn_flags["committed_uids"] = list(frame.committed)
    for uid in list(frame.hand):
        move_card(state, uid, "discard")
    state.note(f"{frame.id} commits {len(uids)} actions")
    if state.queue and state.queue[0] == frame.id:
        state.queue.pop(0)


def _handle_effect_choice(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    frame = state.frames[str(pending.frame_id)] if pending.frame_id else None
    _require(frame is not None, "effect choice without a frame")
    assert frame is not None
    payload = dict(cmd.payload)
    _require(_offered(pending, payload), "that option was not offered")
    if "mulligan" in payload:
        # Declining spends nothing: the card is "once per game", so the offer
        # comes back every planning phase until it is actually taken. Only the
        # turn flag set when it was asked stops it being asked twice in one.
        if payload["mulligan"]:
            frame.mulligan_used = True
            for uid in list(frame.hand):
                move_card(state, uid, "discard")
            draw(state, frame, frame.draw_count)
            state.note(f"{frame.id} mulligans its hand")
        return
    res = state.resolution
    effects.apply_effect_choice(
        state, frame, res.uid if res is not None else "", payload
    )


def _offered(pending: PendingDecision, payload: Mapping[str, object]) -> bool:
    """True if some offered option agrees with every key the caller sent."""
    return any(
        all(option.get(key) == value for key, value in payload.items())
        for option in pending.options
    )


def _handle_place_objective(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    payload = dict(cmd.payload)
    _require(_offered(pending, payload), "that tile was not offered")
    token = state.tokens.get(str(payload.get("token")))
    _require(token is not None, "no such token")
    assert token is not None
    objectivelib.place_token(state, token, Pos(int(payload["x"]), int(payload["y"])))


def _handle_choose_frame(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    """One frame, picked for something an objective needs a frame for.

    Two objectives ask: Dome Campus for who carries the bomb, at setup, and
    the Lake Ritual for who ends up holding the relic, at the end of a turn.
    The phase tells them apart -- the bomb is only ever chosen during setup.
    """
    payload = dict(cmd.payload)
    _require(_offered(pending, payload), "that frame was not offered")
    frame = state.frames[str(payload["frame"])]
    _require(frame.seat == cmd.seat, "that frame belongs to the other seat")
    if state.phase == "cleanup":
        objectivelib.take_relic(state, frame)
        return
    # The copy that is asking, not the first one named: both players may bring
    # the same battlefield, which deals two Dome Campuses, and answering by
    # name wrote both answers onto the first -- so the second asked forever.
    objective = objectivelib.bomb_awaiting(state, cmd.seat)
    _require(objective is not None, "nothing is waiting on a frame")
    assert objective is not None
    objectivelib.set_bomb_carrier(state, objective, frame.id)


def _handle_move_token(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    payload = dict(cmd.payload)
    _require(_offered(pending, payload), "that tile was not offered")
    token = state.tokens.get(str(payload.get("token")))
    _require(token is not None, "no such token")
    assert token is not None
    _require(token.owner == cmd.seat, "that token belongs to the other side")
    objectivelib.move_token(state, token, Pos(int(payload["x"]), int(payload["y"])))


def _handle_echo(state: GameState, pending: PendingDecision, cmd: Command) -> None:
    payload = dict(cmd.payload)
    _require(_offered(pending, payload), "that option was not offered")
    if payload.get("decline"):
        return
    dead = state.frames[str(payload["dead"])]
    host = state.frames[str(payload["host"])]
    if not dead.deck:
        from .state import reshuffle

        reshuffle(state, dead)
    if not dead.deck:
        return
    uid = dead.deck.pop(0)
    inst = state.cards[uid]
    inst.location = "committed"
    inst.is_echo = True
    inst.face_down = False
    inst.resolved = False
    host.committed.append(uid)
    state.note(f"Echo of {dead.id}: {inst.key} joins {host.id}")


def _handle_resolve_order(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    res = state.resolution
    _require(res is not None, "nothing is resolving")
    assert res is not None
    order = [str(s) for s in cmd.payload.get("order", [])]
    _require(
        sorted(order) == sorted(res.steps), "order must be a permutation of the steps"
    )
    card = state.catalogue[state.cards[res.uid].key]
    frame = state.frames[res.frame_id]
    _require(
        order in effects.step_orders(card, res.steps, state=state, frame=frame),
        f"{card.name} does not allow that order",
    )
    res.steps = order


def _handle_move(state: GameState, pending: PendingDecision, cmd: Command) -> None:
    frame = state.frames[str(pending.frame_id)]
    dest = Pos(int(cmd.payload["x"]), int(cmd.payload["y"]))
    _require(
        any(o["x"] == dest.x and o["y"] == dest.y for o in pending.options),
        "that tile is not reachable",
    )
    old = frame.pos
    if dest != old:
        frame.pos = dest
        frame.moved_this_turn = True
        record_movement(state, frame, old, dest)
        state.note(effects.move_note(state, frame, dest))
    objectivelib.on_move(state, frame, old)
    effects.after_move(state, frame, old, dest)
    if dest != old:
        _beat(state, "move")
    res = state.resolution
    if res is not None and res.steps and res.steps[0] == "movement":
        res.effect_state["walked"] = True
        # Behind Ephemeral Images the frame's move is one of three: the step
        # stays at the head of the list until every image has walked.
        if not effects.image_walked(state, frame):
            res.steps.pop(0)


def _handle_attack_target(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    res = state.resolution
    _require(res is not None, "nothing is resolving")
    assert res is not None
    kind = str(cmd.payload.get("kind"))
    target_id = str(cmd.payload.get("id"))
    _require(
        any(o["kind"] == kind and o["id"] == target_id for o in pending.options),
        "that target was not offered",
    )
    frame = state.frames[res.frame_id]
    uid = str(pending.context.get("uid")) if pending.context and "uid" in pending.context else res.uid
    _declare(state, frame, uid, {"kind": kind, "id": target_id})


def _handle_choose_block(
    state: GameState, pending: PendingDecision, cmd: Command
) -> None:
    res = state.resolution
    _require(res is not None and res.attack is not None, "no attack is pending")
    assert res is not None and res.attack is not None
    uid = str(cmd.payload.get("uid"))
    allowed = {str(o["uid"]) for o in pending.options}
    _require(uid in allowed, "blocking is compulsory, but not with that card")
    zones = [str(z) for z in res.effect_state.get("block_zones", [])]
    defender = state.frames[str(pending.frame_id)]
    block_card = state.card(uid)
    combat.apply_block(state, defender, res.attack, uid, zones)
    attacker = state.frames.get(res.attack.attacker_id)
    attack_card = state.card(res.attack.uid) if res.attack else None
    effects.on_block(state, defender, block_card, attacker,
                     via_token=res.attack.via_token,
                     attack_card=attack_card)


def _handle_deploy(state: GameState, pending: PendingDecision, cmd: Command) -> None:
    payload = dict(cmd.payload)
    _require(_offered(pending, payload), "that deployment was not offered")
    frame = state.frames[str(payload["frame"])]
    _require(frame.seat == cmd.seat, "that frame belongs to the other seat")
    _require(frame.pos is None, "that frame is already deployed")
    frame.pos = Pos(int(payload["x"]), int(payload["y"]))
    state.note(
        f"{frame.id} deploys at ({frame.pos.x},{frame.pos.y})"
    )
    if state.queue and state.queue[0] == cmd.seat:
        state.queue.pop(0)


_HANDLERS: Mapping[str, Callable[[GameState, PendingDecision, Command], None]] = {
    "deploy": _handle_deploy,
    "commit_actions": _handle_commit,
    "choose_actor": _handle_choose_actor,
    "effect_choice": _handle_effect_choice,
    "place_objective": _handle_place_objective,
    "choose_frame": _handle_choose_frame,
    "move_token": _handle_move_token,
    "echo_card": _handle_echo,
    "resolve_order": _handle_resolve_order,
    "move": _handle_move,
    "attack_target": _handle_attack_target,
    "choose_block": _handle_choose_block,
}

"""Card impact, lethality, human choice ranking, and win rate lift analysis tool.

Ingests one or more exported NetFrame game logs (`netframe.game-export/1` JSON)
and generates comprehensive card performance tables:
- Most chosen cards and Bayesian-estimated human choice probability
- Deck-level selection rate (how often chosen when in deck)
- Hand-level pick rate (how often chosen when drawn into hand)
- Win rate lift and VP margin delta compared to baseline
- Offensive output (damage dealt, hits landed, damage per play)
- Defensive utility (blocks used, attacks blocked)
- Lethality (kills scored, kill conversion rate)
- Composite impact scoring

Usable as:
    python card_impact.py playtestlogs/*.json
    python -m playtest.ai.card_impact --dir path/to/logs/
    python card_impact.py --sort lift --markdown playtestlogs/*.json
"""

from __future__ import annotations

import argparse
import csv
import glob
import io
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..engine import (
    Command,
    GameConfig,
    apply_command,
    is_over,
    load_cards,
    load_frames,
    new_game,
    scores,
)
from ..engine.cards import DECK_DIR, load_deck
from ..engine.types import Card

# Regex patterns for event log parsing
_RESOLVES = re.compile(
    r"^(?P<who>.+?) resolves (?P<key>.+?) \(initiative (?P<init>\d+)\)"
)
_DAMAGE = re.compile(
    r"^(?P<who>.+?) takes (?P<n>\d+) (?P<zone>High|Mid|Low) damage$"
)
_HIT_CARD = re.compile(
    r"^(?P<attacker>.+?) hits (?P<target>.+?) with (?P<key>.+?) for (?P<dmg>\d+)$"
)
_HIT_GENERIC = re.compile(
    r"^(?P<attacker>.+?) hits (?P<target>.+?) for (?P<dmg>\d+)$"
)
_BLOCKS = re.compile(
    r"^(?P<who>.+?) blocks with (?P<key>.+?) \((?:kept|discarded)\)"
)
_IS_BLOCKED = re.compile(
    r"^(?P<key>.+?) is blocked by (?P<defender>.+)$"
)
_NO_TARGET = re.compile(
    r"^(?P<key>.+) has no legal target$"
)
_DESTROYED = re.compile(
    r"^(?P<who>.+?) is destroyed"
)


@dataclass
class CardStats:
    """Aggregated metrics for a single card across games."""

    key: str
    name: str = ""
    group: str = ""
    card_type: str = "unknown"

    # Deck opportunities
    games_in_deck: int = 0

    # Choice opportunities & selections in hand
    offered: int = 0
    chosen_when_offered: int = 0
    chosen: int = 0  # Total times chosen across all games

    # Game outcomes when card was chosen at least once
    games_chosen: int = 0
    games_won: int = 0
    vp_margins: list[float] = field(default_factory=list)

    # Resolution & combat stats
    resolved: int = 0
    damage: int = 0
    hits: int = 0
    kills: int = 0
    blocks: int = 0
    attacks_blocked: int = 0
    no_target: int = 0

    @property
    def deck_pick_rate_raw(self) -> float:
        """Percentage of games where card was in deck that it was chosen at least once."""
        return (self.games_chosen / self.games_in_deck) if self.games_in_deck > 0 else 0.0

    def deck_pick_rate_est(self, global_mean: float, m: float = 2.0) -> float:
        """Smoothed deck pick rate toward global average."""
        if self.games_in_deck <= 0:
            return 0.0
        return (self.games_chosen + m * global_mean) / (self.games_in_deck + m)

    @property
    def pick_rate_raw(self) -> Optional[float]:
        """Raw hand pick rate: chosen_when_offered / offered, or None if offers unknown."""
        return (self.chosen_when_offered / self.offered) if self.offered > 0 else None

    def pick_rate_est(self, global_mean: float, m: float = 3.0) -> Optional[float]:
        """Bayesian shrinkage pick rate toward global average: (chosen_when_offered + m*mu) / (offered + m)."""
        if self.offered <= 0:
            return None
        return (self.chosen_when_offered + m * global_mean) / (self.offered + m)

    @property
    def win_rate_raw(self) -> float:
        """Raw win rate in games where this card was chosen."""
        return (self.games_won / self.games_chosen) if self.games_chosen > 0 else 0.0

    def win_rate_est(self, baseline_win_rate: float, k: float = 2.0) -> float:
        """Empirical Bayes smoothed win rate toward overall baseline: (wins + k*base) / (games + k)."""
        if self.games_chosen <= 0:
            return baseline_win_rate
        return (self.games_won + k * baseline_win_rate) / (self.games_chosen + k)

    def lift_abs(self, baseline_win_rate: float, k: float = 2.0) -> float:
        """Absolute win rate lift: smoothed win rate minus baseline win rate."""
        return self.win_rate_est(baseline_win_rate, k) - baseline_win_rate

    def lift_ratio(self, baseline_win_rate: float, k: float = 2.0) -> float:
        """Multiplicative win rate lift ratio: smoothed win rate / max(baseline, 0.01)."""
        base = max(baseline_win_rate, 0.01)
        return self.win_rate_est(baseline_win_rate, k) / base

    @property
    def vp_margin_avg(self) -> float:
        """Average victory point margin when this card was chosen."""
        return (sum(self.vp_margins) / len(self.vp_margins)) if self.vp_margins else 0.0

    def vp_margin_delta(self, baseline_vp_margin: float) -> float:
        """Delta in VP margin compared to global average VP margin."""
        return self.vp_margin_avg - baseline_vp_margin

    @property
    def lethality_rate(self) -> float:
        """Kills per play (or per choice if not resolved)."""
        denom = self.resolved if self.resolved > 0 else self.chosen
        return (self.kills / denom) if denom > 0 else 0.0

    @property
    def damage_per_play(self) -> float:
        """Damage dealt per play (or per choice)."""
        denom = self.resolved if self.resolved > 0 else self.chosen
        return (self.damage / denom) if denom > 0 else 0.0

    @property
    def impact_score(self) -> float:
        """Composite impact: Damage + 1.5*Blocks + 4.0*Kills - 1.0*NoTarget."""
        return (
            self.damage
            + 1.5 * self.blocks
            + 4.0 * self.kills
            - 1.0 * self.no_target
        )

    @property
    def impact_per_choice(self) -> float:
        """Average impact score per time chosen."""
        return (self.impact_score / self.chosen) if self.chosen > 0 else 0.0


@dataclass
class GameSummary:
    """Summary of one parsed/replayed game export."""

    game_id: str
    seed: Optional[int]
    turn: int
    over: bool
    human_seat: int
    ai_seat: int
    scores: dict[int, int]
    human_won: bool
    human_vp_margin: int
    replayed: bool
    human_cards_chosen: set[str]
    all_cards_chosen: set[str]
    problems: list[str] = field(default_factory=list)


@dataclass
class AnalysisReport:
    """Aggregate analysis across a collection of game exports."""

    games: list[GameSummary]
    total_games: int
    games_replayed: int
    games_fallback: int
    human_wins: int
    human_losses: int
    human_ties: int
    baseline_win_rate: float
    baseline_vp_margin: float
    total_turns: int
    card_stats: dict[str, CardStats]
    global_hand_choice_rate: float
    global_deck_choice_rate: float
    side_filter: str


# --------------------------------------------------------------------------
# Loading & Discovery
# --------------------------------------------------------------------------


def load_doc(source: str | Path | dict[str, Any]) -> Optional[dict[str, Any]]:
    """Load and validate an exported game document."""
    if isinstance(source, dict):
        doc = source
    else:
        path = Path(source)
        if not path.is_file():
            return None
        try:
            doc = json.loads(path.read_text("utf-8"))
        except Exception:
            return None

    if not isinstance(doc, dict):
        return None
    # Support official schema or standard NetFrame export structures
    if doc.get("schema") != "netframe.game-export/1" and "transcript" not in doc and "log" not in doc:
        return None
    return doc


def discover_log_files(
    paths: Sequence[str], directory: Optional[str] = None
) -> list[Path]:
    """Find all matching JSON game log files."""
    found: set[Path] = set()
    for p in paths:
        path_obj = Path(p)
        if "*" in p or "?" in p:
            for matched in glob.glob(p):
                m_path = Path(matched)
                if m_path.is_file():
                    found.add(m_path.resolve())
        elif path_obj.is_dir():
            for child in path_obj.glob("**/*.json"):
                if child.is_file():
                    found.add(child.resolve())
        elif path_obj.is_file():
            found.add(path_obj.resolve())

    if directory:
        dir_obj = Path(directory)
        if dir_obj.is_dir():
            for child in dir_obj.glob("**/*.json"):
                if child.is_file():
                    found.add(child.resolve())

    return sorted(found)


# --------------------------------------------------------------------------
# Game Analysis Engine
# --------------------------------------------------------------------------


def _init_card_stats(key: str, catalogue: Mapping[str, Card]) -> CardStats:
    card = catalogue.get(key)
    if card is not None:
        return CardStats(
            key=key,
            name=card.name,
            group=card.group,
            card_type=card.card_type,
        )
    # Parse from key if not in catalogue (e.g. Group_Name)
    parts = key.split("_", 1)
    group = parts[0] if len(parts) > 1 else ""
    name = parts[1] if len(parts) > 1 else key
    return CardStats(key=key, name=name, group=group, card_type="unknown")


def analyze_game_events(
    doc: Mapping[str, Any],
    stats: dict[str, CardStats],
    target_seats: set[int],
    catalogue: Mapping[str, Card],
) -> None:
    """Extract card resolution, damage, kills, and blocks from the event log."""
    frames = doc.get("frames") or ()
    seat_of_frame: dict[str, int] = {
        str(f["id"]): int(f["seat"]) for f in frames if "id" in f and "seat" in f
    }

    current_resolving_card: Optional[str] = None
    current_resolving_seat: Optional[int] = None

    log_entries = doc.get("log") or ()
    for i, entry in enumerate(log_entries):
        text = str(entry.get("text", "")).strip()
        if not text:
            continue

        # 1. Resolves
        m = _RESOLVES.match(text)
        if m:
            who = m.group("who")
            card_key = m.group("key")
            seat = seat_of_frame.get(who)
            current_resolving_card = card_key
            current_resolving_seat = seat

            if seat in target_seats:
                if card_key not in stats:
                    stats[card_key] = _init_card_stats(card_key, catalogue)
                stats[card_key].resolved += 1
            continue

        # 2. Hits with card
        m = _HIT_CARD.match(text)
        if m:
            attacker = m.group("attacker")
            target = m.group("target")
            card_key = m.group("key")
            dmg = int(m.group("dmg"))
            seat = seat_of_frame.get(attacker) or current_resolving_seat

            if seat in target_seats:
                if card_key not in stats:
                    stats[card_key] = _init_card_stats(card_key, catalogue)
                stats[card_key].damage += dmg
                stats[card_key].hits += 1
            continue

        # 3. Generic hits (e.g. drone attack: "Rex hits ... for 2")
        m = _HIT_GENERIC.match(text)
        if m and current_resolving_card:
            dmg = int(m.group("dmg"))
            if current_resolving_seat in target_seats:
                if current_resolving_card not in stats:
                    stats[current_resolving_card] = _init_card_stats(
                        current_resolving_card, catalogue
                    )
                stats[current_resolving_card].damage += dmg
                stats[current_resolving_card].hits += 1
            continue

        # 4. Blocks with card
        m = _BLOCKS.match(text)
        if m:
            who = m.group("who")
            card_key = m.group("key")
            seat = seat_of_frame.get(who)
            if seat in target_seats:
                if card_key not in stats:
                    stats[card_key] = _init_card_stats(card_key, catalogue)
                stats[card_key].blocks += 1
            continue

        # 5. Attack was blocked
        m = _IS_BLOCKED.match(text)
        if m:
            card_key = m.group("key")
            if current_resolving_seat in target_seats:
                if card_key not in stats:
                    stats[card_key] = _init_card_stats(card_key, catalogue)
                stats[card_key].attacks_blocked += 1
            continue

        # 6. No legal target
        m = _NO_TARGET.match(text)
        if m:
            card_key = m.group("key")
            if current_resolving_seat in target_seats:
                if card_key not in stats:
                    stats[card_key] = _init_card_stats(card_key, catalogue)
                stats[card_key].no_target += 1
            continue

        # 7. Destruction / Kill
        m = _DESTROYED.match(text)
        if m:
            victim = m.group("who")
            victim_seat = seat_of_frame.get(victim)
            killer_card = current_resolving_card
            killer_seat = current_resolving_seat

            # Look around context for card if not set
            if not killer_card and i > 0:
                prev_text = str(log_entries[i - 1].get("text", ""))
                hit_m = _HIT_CARD.match(prev_text)
                if hit_m:
                    killer_card = hit_m.group("key")
                    killer_seat = seat_of_frame.get(hit_m.group("attacker"))

            if (
                killer_card
                and killer_seat in target_seats
                and killer_seat != victim_seat
            ):
                if killer_card not in stats:
                    stats[killer_card] = _init_card_stats(killer_card, catalogue)
                stats[killer_card].kills += 1
            continue


def try_replay_game(
    doc: Mapping[str, Any],
    stats: dict[str, CardStats],
    target_seats: set[int],
    catalogue: Mapping[str, Card],
    track_offers: bool = True,
) -> tuple[bool, list[str]]:
    """Replay transcript through the engine to track exact offered options."""
    transcript = list(doc.get("transcript") or ())
    if not transcript or any(entry.get("redacted") for entry in transcript):
        return False, ["transcript contains redacted entries"]

    config = dict(doc.get("config") or {})
    seed = config.get("seed")
    if seed is None:
        return False, ["no resolved seed recorded"]

    try:
        state = new_game(
            GameConfig(
                player_decks=list(config.get("playerDecks") or ()),
                ai_decks=list(config.get("aiDecks") or ()),
                seed=seed,
                frames_per_side=int(config.get("framesPerSide") or 3),
                terrain_decks={
                    int(seat): name
                    for seat, name in (config.get("terrainDecks") or {}).items()
                }
                or None,
                deck_definitions=config.get("deckDefinitions") or None,
            )
        )
    except Exception as exc:
        return False, [f"failed to initialize new game: {exc}"]

    problems: list[str] = []
    for entry in transcript:
        pending = state.pending
        if pending is None:
            break
        if pending.kind != entry.get("kind"):
            problems.append(
                f"step #{entry.get('n')}: expected {pending.kind}, transcript says {entry.get('kind')}"
            )
            return False, problems

        # When at commit_actions, track offered hand options and chosen picks
        if pending.kind == "commit_actions" and pending.seat in target_seats and track_offers:
            offered_keys = [
                opt["key"] for opt in (pending.options or ()) if "key" in opt
            ]
            for key in offered_keys:
                if key not in stats:
                    stats[key] = _init_card_stats(key, catalogue)
                stats[key].offered += 1

            payload = dict(entry.get("payload") or {})
            uids = [str(u) for u in (payload.get("uids") or ())]
            chosen_keys = [
                state.cards[u].key for u in uids if u in state.cards
            ] or list(entry.get("cards") or ())

            for key in chosen_keys:
                if key not in stats:
                    stats[key] = _init_card_stats(key, catalogue)
                stats[key].chosen_when_offered += 1

        try:
            state = apply_command(
                state,
                Command(
                    entry["kind"],
                    int(entry["seat"]),
                    dict(entry.get("payload") or {}),
                ),
            )
        except Exception as exc:
            problems.append(f"step #{entry.get('n')} error: {exc}")
            return False, problems

    return True, []


def analyze_single_doc(
    doc: Mapping[str, Any],
    stats: dict[str, CardStats],
    side: str = "human",
    try_replay: bool = True,
    catalogue: Optional[Mapping[str, Card]] = None,
) -> GameSummary:
    """Analyze one game export, updating card stats and returning a summary."""
    catalogue = catalogue or load_cards()
    human_seat = int(doc.get("humanSeat", 0))
    ai_seat = int(doc.get("aiSeat", 1))

    if side == "human":
        target_seats = {human_seat}
        target_decks = list(doc.get("config", {}).get("playerDecks") or ())
    elif side == "ai":
        target_seats = {ai_seat}
        target_decks = list(doc.get("config", {}).get("aiDecks") or ())
    else:
        target_seats = {human_seat, ai_seat}
        target_decks = list(doc.get("config", {}).get("playerDecks") or ()) + list(
            doc.get("config", {}).get("aiDecks") or ()
        )

    # Track games in brought decks
    brought_cards: set[str] = set()
    for d in target_decks:
        try:
            cards = load_deck(d, catalogue)
            for c in cards:
                brought_cards.add(c.key)
        except Exception:
            pass

    for key in brought_cards:
        if key not in stats:
            stats[key] = _init_card_stats(key, catalogue)
        stats[key].games_in_deck += 1

    scores_dict = {
        int(k): int(v) for k, v in (doc.get("scores") or {}).items()
    }
    human_score = scores_dict.get(human_seat, 0)
    ai_score = scores_dict.get(ai_seat, 0)
    human_won = human_score > ai_score
    human_vp_margin = human_score - ai_score

    # Determine which cards were chosen by target seat(s)
    human_chosen: set[str] = set()
    all_chosen: set[str] = set()

    # Check if this transcript already explicitly recorded offered cards
    has_transcript_offers = False
    for entry in doc.get("transcript") or ():
        if entry.get("kind") == "commit_actions":
            seat = int(entry.get("seat", -1))
            cards = list(entry.get("cards") or ())
            if seat in target_seats:
                for k in cards:
                    if k not in stats:
                        stats[k] = _init_card_stats(k, catalogue)
                    stats[k].chosen += 1
                if "offered" in entry:
                    has_transcript_offers = True
                    for off_k in entry.get("offered") or ():
                        if off_k not in stats:
                            stats[off_k] = _init_card_stats(off_k, catalogue)
                        stats[off_k].offered += 1
                    for ch_k in cards:
                        stats[ch_k].chosen_when_offered += 1
            if seat == human_seat:
                human_chosen.update(cards)
            all_chosen.update(cards)

    # Replay if requested and offers weren't already directly in transcript
    replayed = False
    problems: list[str] = []
    if try_replay:
        replayed, problems = try_replay_game(
            doc,
            stats,
            target_seats,
            catalogue,
            track_offers=not has_transcript_offers,
        )

    # Extract event actions (damage, kills, blocks) from the public log
    analyze_game_events(doc, stats, target_seats, catalogue)

    # Record game outcome for every card chosen by the target seat(s)
    cards_for_outcome = human_chosen if side == "human" else (
        (all_chosen - human_chosen) if side == "ai" else all_chosen
    )
    for key in cards_for_outcome:
        if key not in stats:
            stats[key] = _init_card_stats(key, catalogue)
        stats[key].games_chosen += 1
        if human_won and (side == "human" or (side == "all" and key in human_chosen)):
            stats[key].games_won += 1
        elif (ai_score > human_score) and (side == "ai" or (side == "all" and key not in human_chosen)):
            stats[key].games_won += 1
        margin = human_vp_margin if side == "human" else (-human_vp_margin if side == "ai" else human_vp_margin)
        stats[key].vp_margins.append(margin)

    return GameSummary(
        game_id=str(doc.get("gameId", "unknown")),
        seed=doc.get("config", {}).get("seed"),
        turn=int(doc.get("turn", 0)),
        over=bool(doc.get("over", False)),
        human_seat=human_seat,
        ai_seat=ai_seat,
        scores=scores_dict,
        human_won=human_won,
        human_vp_margin=human_vp_margin,
        replayed=replayed,
        human_cards_chosen=human_chosen,
        all_cards_chosen=all_chosen,
        problems=problems,
    )


def analyze_games(
    docs: Sequence[Mapping[str, Any]],
    side: str = "human",
    try_replay: bool = True,
) -> AnalysisReport:
    """Aggregate statistics across multiple game exports."""
    catalogue = load_cards()
    stats: dict[str, CardStats] = {}
    summaries: list[GameSummary] = []

    for doc in docs:
        summary = analyze_single_doc(
            doc, stats, side=side, try_replay=try_replay, catalogue=catalogue
        )
        summaries.append(summary)

    total_games = len(summaries)
    games_replayed = sum(1 for s in summaries if s.replayed)
    games_fallback = total_games - games_replayed

    if side == "human":
        wins = sum(1 for s in summaries if s.human_won)
        losses = sum(1 for s in summaries if s.scores.get(s.ai_seat, 0) > s.scores.get(s.human_seat, 0))
        margins = [s.human_vp_margin for s in summaries]
    elif side == "ai":
        wins = sum(1 for s in summaries if s.scores.get(s.ai_seat, 0) > s.scores.get(s.human_seat, 0))
        losses = sum(1 for s in summaries if s.human_won)
        margins = [-s.human_vp_margin for s in summaries]
    else:
        wins = sum(1 for s in summaries if s.human_won)
        losses = sum(1 for s in summaries if s.scores.get(s.ai_seat, 0) > s.scores.get(s.human_seat, 0))
        margins = [s.human_vp_margin for s in summaries]

    ties = total_games - wins - losses
    baseline_win_rate = (wins / total_games) if total_games > 0 else 0.5
    baseline_vp_margin = (sum(margins) / len(margins)) if margins else 0.0
    total_turns = sum(s.turn for s in summaries)

    # Global hand choice rate
    total_hand_offered = sum(cs.offered for cs in stats.values())
    total_hand_chosen = sum(cs.chosen_when_offered for cs in stats.values())
    global_hand_choice_rate = (
        (total_hand_chosen / total_hand_offered) if total_hand_offered > 0 else 0.28
    )

    # Global deck choice rate
    total_deck_games = sum(cs.games_in_deck for cs in stats.values())
    total_deck_picks = sum(cs.games_chosen for cs in stats.values())
    global_deck_choice_rate = (
        (total_deck_picks / total_deck_games) if total_deck_games > 0 else 0.45
    )

    return AnalysisReport(
        games=summaries,
        total_games=total_games,
        games_replayed=games_replayed,
        games_fallback=games_fallback,
        human_wins=wins,
        human_losses=losses,
        human_ties=ties,
        baseline_win_rate=baseline_win_rate,
        baseline_vp_margin=baseline_vp_margin,
        total_turns=total_turns,
        card_stats=stats,
        global_hand_choice_rate=global_hand_choice_rate,
        global_deck_choice_rate=global_deck_choice_rate,
        side_filter=side,
    )


# --------------------------------------------------------------------------
# Table Formatting & Reporting
# --------------------------------------------------------------------------


def sort_card_stats(
    items: list[CardStats],
    sort_key: str,
    baseline_win_rate: float,
    global_hand_rate: float,
    global_deck_rate: float = 0.45,
) -> list[CardStats]:
    """Sort card stats by the specified metric."""
    key = sort_key.lower().replace("_", "-")
    if key in ("lift", "win-lift"):
        return sorted(
            items,
            key=lambda cs: (cs.lift_abs(baseline_win_rate), cs.chosen),
            reverse=True,
        )
    if key in ("impact", "impact-score"):
        return sorted(items, key=lambda cs: (cs.impact_score, cs.damage), reverse=True)
    if key in ("chosen", "picks", "most-chosen"):
        return sorted(items, key=lambda cs: (cs.chosen, cs.impact_score), reverse=True)
    if key in ("lethal", "kills", "most-lethal"):
        return sorted(items, key=lambda cs: (cs.kills, cs.lethality_rate), reverse=True)
    if key in ("pick-rate", "choice-prob", "likelihood", "hand-pick"):
        return sorted(
            items,
            key=lambda cs: (
                cs.pick_rate_est(global_hand_rate) or 0.0,
                cs.chosen_when_offered,
                cs.chosen,
            ),
            reverse=True,
        )
    if key in ("deck-pick", "deck-rate"):
        return sorted(
            items,
            key=lambda cs: (
                cs.deck_pick_rate_est(global_deck_rate),
                cs.games_chosen,
                cs.chosen,
            ),
            reverse=True,
        )
    if key in ("win-rate", "winrate"):
        return sorted(
            items,
            key=lambda cs: (cs.win_rate_est(baseline_win_rate), cs.games_chosen),
            reverse=True,
        )
    if key in ("damage", "dmg"):
        return sorted(items, key=lambda cs: (cs.damage, cs.hits), reverse=True)
    if key in ("blocks", "defense"):
        return sorted(items, key=lambda cs: (cs.blocks, cs.chosen), reverse=True)

    # Default sort by lift
    return sorted(
        items,
        key=lambda cs: (cs.lift_abs(baseline_win_rate), cs.impact_score),
        reverse=True,
    )


def filter_cards(
    stats: Mapping[str, CardStats],
    group_filter: Optional[str] = None,
    type_filter: Optional[str] = None,
    min_games: int = 1,
) -> list[CardStats]:
    """Filter cards according to options."""
    out: list[CardStats] = []
    for cs in stats.values():
        if cs.chosen <= 0 and cs.blocks <= 0 and cs.resolved <= 0 and cs.games_in_deck <= 0:
            continue
        if cs.games_chosen < min_games and min_games > 1:
            continue
        if group_filter and cs.group.lower() != group_filter.lower():
            continue
        if type_filter and cs.card_type.lower() != type_filter.lower():
            continue
        out.append(cs)
    return out


def render_summary_header(report: AnalysisReport, file=None) -> None:
    file = file or sys.stdout
    win_pct = report.baseline_win_rate * 100.0
    print(
        f"Analyzed {report.total_games} game(s) "
        f"({report.games_replayed} replayed, {report.games_fallback} log-only) "
        f"across {report.total_turns} turns.",
        file=file,
    )
    print(
        f"Side: {report.side_filter.upper()}  |  "
        f"Record: {report.human_wins}W - {report.human_losses}L - {report.human_ties}T  |  "
        f"Baseline Win%: {win_pct:.1f}%  |  "
        f"Baseline VP Margin: {report.baseline_vp_margin:+.2f}",
        file=file,
    )
    print("", file=file)


def render_unified_table(
    report: AnalysisReport,
    cards: Sequence[CardStats],
    *,
    markdown: bool = False,
    top_n: Optional[int] = None,
    file=None,
) -> None:
    file = file or sys.stdout
    if top_n and top_n > 0:
        cards = cards[:top_n]

    headers = [
        "Rank",
        "Card Name",
        "Group",
        "Type",
        "Deck (Ch/In)",
        "Deck%",
        "Hand (Ch/Off)",
        "Hand%",
        "Games",
        "Win%",
        "Lift (Δ)",
        "Lift (x)",
        "VP Δ",
        "Chosen",
        "Res",
        "Dmg (Avg)",
        "Blk",
        "Kills",
        "Impact",
    ]

    rows = []
    for rank, cs in enumerate(cards, 1):
        win_pct = cs.win_rate_est(report.baseline_win_rate) * 100.0
        lift_abs = cs.lift_abs(report.baseline_win_rate) * 100.0
        lift_ratio = cs.lift_ratio(report.baseline_win_rate)
        vp_delta = cs.vp_margin_delta(report.baseline_vp_margin)

        deck_ratio = f"{cs.games_chosen}/{cs.games_in_deck}" if cs.games_in_deck > 0 else "-"
        deck_pct = f"{cs.deck_pick_rate_raw*100.0:.1f}%" if cs.games_in_deck > 0 else "-"

        hand_ratio = f"{cs.chosen_when_offered}/{cs.offered}" if cs.offered > 0 else "-"
        hand_est = cs.pick_rate_est(report.global_hand_choice_rate)
        hand_pct = f"{hand_est * 100.0:.1f}%" if hand_est is not None else "-"

        dmg_avg = f"{cs.damage_per_play:.1f}"
        dmg_str = f"{cs.damage} ({dmg_avg})" if cs.damage > 0 else "-"

        rows.append(
            [
                f"#{rank}",
                cs.name or cs.key,
                cs.group,
                cs.card_type,
                deck_ratio,
                deck_pct,
                hand_ratio,
                hand_pct,
                str(cs.games_chosen),
                f"{win_pct:.1f}%",
                f"{lift_abs:+.1f}%",
                f"{lift_ratio:.2f}x",
                f"{vp_delta:+.2f}",
                str(cs.chosen),
                str(cs.resolved),
                dmg_str,
                str(cs.blocks),
                str(cs.kills),
                f"{cs.impact_score:.1f}",
            ]
        )

    if markdown:
        col_align = [":--", ":--", ":--", ":--", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:", "--:"]
        print("| " + " | ".join(headers) + " |", file=file)
        print("| " + " | ".join(col_align) + " |", file=file)
        for row in rows:
            print("| " + " | ".join(row) + " |", file=file)
        return

    widths = [len(h) for h in headers]
    for row in rows:
        for idx, val in enumerate(row):
            widths[idx] = max(widths[idx], len(val))

    def fmt_row(vals: Sequence[str]) -> str:
        out = []
        for idx, val in enumerate(vals):
            w = widths[idx]
            if idx < 4:
                out.append(f"{val:<{w}}")
            else:
                out.append(f"{val:>{w}}")
        return "  ".join(out)

    print(fmt_row(headers), file=file)
    print("  ".join("-" * w for w in widths), file=file)
    for row in rows:
        print(fmt_row(row), file=file)


def render_breakdown_tables(
    report: AnalysisReport,
    cards: Sequence[CardStats],
    *,
    top_n: int = 10,
    markdown: bool = False,
    file=None,
) -> None:
    """Print specialized mini-tables for Lift, Impact, Chosen, Lethality, and Choice Likelihood."""
    file = file or sys.stdout

    sections = [
        (
            "Highest Win Rate Lift (Most Correlated with Winning)",
            "lift",
            ["Rank", "Card", "Group", "Games", "Win%", "Lift (Δ)", "Lift (x)", "VP Δ", "Impact"],
            lambda cs: [
                cs.name, cs.group, str(cs.games_chosen),
                f"{cs.win_rate_est(report.baseline_win_rate)*100.0:.1f}%",
                f"{cs.lift_abs(report.baseline_win_rate)*100.0:+.1f}%",
                f"{cs.lift_ratio(report.baseline_win_rate):.2f}x",
                f"{cs.vp_margin_delta(report.baseline_vp_margin):+.2f}",
                f"{cs.impact_score:.1f}",
            ],
        ),
        (
            "Highest Impact Cards (Damage + Defence + Kills - Misses)",
            "impact",
            ["Rank", "Card", "Group", "Impact", "Chosen", "Res", "Dmg", "Blk", "Kills", "Miss"],
            lambda cs: [
                cs.name, cs.group, f"{cs.impact_score:.1f}", str(cs.chosen),
                str(cs.resolved), str(cs.damage), str(cs.blocks), str(cs.kills),
                str(cs.no_target),
            ],
        ),
        (
            "Most Chosen Cards (Player Favorite Picks Across All Games)",
            "chosen",
            ["Rank", "Card", "Group", "Chosen", "Deck (Ch/In)", "Deck%", "Games", "Win%", "Impact"],
            lambda cs: [
                cs.name, cs.group, str(cs.chosen),
                f"{cs.games_chosen}/{cs.games_in_deck}" if cs.games_in_deck > 0 else "-",
                f"{cs.deck_pick_rate_raw*100.0:.1f}%" if cs.games_in_deck > 0 else "-",
                str(cs.games_chosen),
                f"{cs.win_rate_est(report.baseline_win_rate)*100.0:.1f}%",
                f"{cs.impact_score:.1f}",
            ],
        ),
        (
            "Human Deck Preference Ranking (How Reliably Chosen When in Deck)",
            "deck-pick",
            ["Rank", "Card", "Group", "Deck Pick%", "Chosen/InDeck", "Total Chosen", "Games", "Lift (Δ)"],
            lambda cs: [
                cs.name, cs.group,
                f"{cs.deck_pick_rate_est(report.global_deck_choice_rate)*100.0:.1f}%" if cs.games_in_deck > 0 else "-",
                f"{cs.games_chosen}/{cs.games_in_deck}" if cs.games_in_deck > 0 else "-",
                str(cs.chosen),
                str(cs.games_chosen),
                f"{cs.lift_abs(report.baseline_win_rate)*100.0:+.1f}%",
            ],
        ),
        (
            "Most Lethal Cards (Finishing Blows on Enemy Frames)",
            "lethal",
            ["Rank", "Card", "Group", "Kills", "Kill%", "Res", "Dmg", "Lift (Δ)", "Impact"],
            lambda cs: [
                cs.name, cs.group, str(cs.kills),
                f"{cs.lethality_rate*100.0:.1f}%",
                str(cs.resolved), str(cs.damage),
                f"{cs.lift_abs(report.baseline_win_rate)*100.0:+.1f}%",
                f"{cs.impact_score:.1f}",
            ],
        ),
    ]

    for title, sort_k, headers, row_fn in sections:
        sorted_list = sort_card_stats(
            list(cards), sort_k, report.baseline_win_rate, report.global_hand_choice_rate, report.global_deck_choice_rate
        )[:top_n]

        print(f"\n### {title}" if markdown else f"\n=== {title} ===", file=file)
        rows = [[f"#{r}"] + row_fn(cs) for r, cs in enumerate(sorted_list, 1)]

        if markdown:
            align = [":--", ":--", ":--"] + ["--:"] * (len(headers) - 3)
            print("| " + " | ".join(headers) + " |", file=file)
            print("| " + " | ".join(align) + " |", file=file)
            for r in rows:
                print("| " + " | ".join(r) + " |", file=file)
            continue

        widths = [len(h) for h in headers]
        for r in rows:
            for idx, val in enumerate(r):
                widths[idx] = max(widths[idx], len(val))

        def fmt_sec_row(vals: Sequence[str]) -> str:
            out = []
            for idx, val in enumerate(vals):
                w = widths[idx]
                if idx < 3:
                    out.append(f"{val:<{w}}")
                else:
                    out.append(f"{val:>{w}}")
            return "  ".join(out)

        print(fmt_sec_row(headers), file=file)
        print("  ".join("-" * w for w in widths), file=file)
        for r in rows:
            print(fmt_sec_row(r), file=file)


def export_csv(
    report: AnalysisReport, cards: Sequence[CardStats], file=None
) -> None:
    file = file or sys.stdout
    writer = csv.writer(file)
    writer.writerow(
        [
            "Rank",
            "Key",
            "Name",
            "Group",
            "Type",
            "Games_In_Deck",
            "Games_Chosen",
            "Deck_Pick_Rate",
            "Hand_Offered",
            "Hand_Chosen",
            "Hand_Pick_Rate_Est",
            "Total_Chosen",
            "Games_Won",
            "Win_Rate_Raw",
            "Win_Rate_Est",
            "Lift_Abs",
            "Lift_Ratio",
            "VP_Margin_Avg",
            "VP_Margin_Delta",
            "Resolved",
            "Damage",
            "Damage_Per_Play",
            "Hits",
            "Blocks",
            "Kills",
            "Lethality_Rate",
            "No_Target",
            "Impact_Score",
        ]
    )

    for rank, cs in enumerate(cards, 1):
        win_est = cs.win_rate_est(report.baseline_win_rate)
        lift_abs = cs.lift_abs(report.baseline_win_rate)
        lift_ratio = cs.lift_ratio(report.baseline_win_rate)
        hand_pick_est = cs.pick_rate_est(report.global_hand_choice_rate)

        writer.writerow(
            [
                rank,
                cs.key,
                cs.name,
                cs.group,
                cs.card_type,
                cs.games_in_deck,
                cs.games_chosen,
                f"{cs.deck_pick_rate_raw:.4f}",
                cs.offered,
                cs.chosen_when_offered,
                f"{hand_pick_est:.4f}" if hand_pick_est is not None else "",
                cs.chosen,
                cs.games_won,
                f"{cs.win_rate_raw:.4f}",
                f"{win_est:.4f}",
                f"{lift_abs:.4f}",
                f"{lift_ratio:.4f}",
                f"{cs.vp_margin_avg:.2f}",
                f"{cs.vp_margin_delta(report.baseline_vp_margin):.2f}",
                cs.resolved,
                cs.damage,
                f"{cs.damage_per_play:.2f}",
                cs.hits,
                cs.blocks,
                cs.kills,
                f"{cs.lethality_rate:.4f}",
                cs.no_target,
                f"{cs.impact_score:.2f}",
            ]
        )


# --------------------------------------------------------------------------
# CLI Main
# --------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m playtest.ai.card_impact",
        description="Analyze mobile game logs for card impact, lethality, human choice ranking, and win rate lift.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Exported game JSON file paths or glob patterns (e.g. logs/*.json)",
    )
    parser.add_argument(
        "--dir",
        dest="directory",
        help="Directory to scan recursively for game export JSON files",
    )
    parser.add_argument(
        "--side",
        choices=["human", "ai", "all"],
        default="human",
        help="Seat to analyze cards for (default: human)",
    )
    parser.add_argument(
        "--sort",
        default="lift",
        help="Metric to sort by: lift, impact, chosen, lethal, pick-rate, deck-pick, win-rate, damage (default: lift)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        help="Limit output table to top N cards",
    )
    parser.add_argument(
        "--min-games",
        type=int,
        default=1,
        help="Only display cards chosen in at least N games (default: 1)",
    )
    parser.add_argument(
        "--group",
        help="Filter cards by weapon/card group (e.g. Axe, Booster, Tactician)",
    )
    parser.add_argument(
        "--type",
        dest="card_type",
        help="Filter cards by card type (e.g. weapon, booster, pilot, drone, basic, frame)",
    )
    parser.add_argument(
        "--breakdown",
        action="store_true",
        help="Display separate specialized tables for Most Chosen, Most Impactful, Most Lethal, and Choice Ranking",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Output as GitHub Flavored Markdown table",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Output as raw CSV",
    )
    parser.add_argument(
        "--no-replay",
        action="store_true",
        help="Skip engine replay and parse events from logs directly",
    )

    args = parser.parse_args(argv)

    # 1. Gather files
    files = discover_log_files(args.paths, args.directory)
    if not files:
        if not sys.stdin.isatty():
            try:
                stdin_data = sys.stdin.read()
                doc = json.loads(stdin_data)
                docs = [doc]
            except Exception as exc:
                print(f"Error reading JSON from stdin: {exc}", file=sys.stderr)
                return 1
        else:
            print(
                "No game export files found. Provide files/glob or --dir.",
                file=sys.stderr,
            )
            return 1
    else:
        docs = []
        for f in files:
            doc = load_doc(f)
            if doc is not None:
                docs.append(doc)
            else:
                print(f"Warning: skipping invalid export file {f}", file=sys.stderr)

    if not docs:
        print("No valid game exports found.", file=sys.stderr)
        return 1

    # 2. Analyze
    report = analyze_games(
        docs, side=args.side, try_replay=not args.no_replay
    )

    # 3. Filter and Sort
    filtered = filter_cards(
        report.card_stats,
        group_filter=args.group,
        type_filter=args.card_type,
        min_games=args.min_games,
    )

    sorted_cards = sort_card_stats(
        filtered,
        args.sort,
        report.baseline_win_rate,
        report.global_hand_choice_rate,
        report.global_deck_choice_rate,
    )

    # 4. Render
    try:
        if args.csv:
            export_csv(report, sorted_cards)
            return 0

        render_summary_header(report)

        if args.breakdown:
            render_breakdown_tables(
                report,
                filtered,
                top_n=args.top or 10,
                markdown=args.markdown,
            )
        else:
            render_unified_table(
                report,
                sorted_cards,
                markdown=args.markdown,
                top_n=args.top,
            )
    except BrokenPipeError:
        try:
            sys.stderr.close()
        except Exception:
            pass
        return 0

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        try:
            sys.stderr.close()
        except Exception:
            pass
        sys.exit(0)

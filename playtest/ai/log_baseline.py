"""Human playtest log baseline analyzer and off-policy alignment evaluator.

Replays exported NetFrame game logs (``playtestlogs/*.json``) through the
engine to:
1. Extract real human vs AI behavioral metrics (VP split, kills, pilot/drone/
   frame/economy commit rates, initiative sequencing, block economy, movement
   and objective control patterns) that ground the Goal Catalog and Board
   Evaluator.
2. Build a reusable corpus of winning human decision snapshots
   ``(view, human_command, kind, turn, vp_margin)`` for off-policy baseline
   evaluation and training initialization.
3. Measure how closely any AI agent (``heuristic``, ``goal_oriented``,
   ``monte_carlo``, ``monte_carlo_goal``) aligns with winning human decisions
   across ``commit_actions``, ``move``, ``attack_target``, ``choose_block``,
   and ``deploy``.

This is a training/analysis harness (like ``review.py`` and ``card_impact.py``)
and is not imported by isolated gameplay agents.
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from ..engine import (
    Command,
    GameConfig,
    apply_command,
    catalogue_json,
    is_over,
    load_cards,
    new_game,
    scores,
    view_for,
)
from . import review

DEFAULT_LOGS_DIR = Path(__file__).resolve().parents[2] / "playtestlogs"
LOG_REPLAY_DECKS_DIR = Path(__file__).resolve().parent / "log_replay_decks"


def _resolve_log_decks(decks: Sequence[str], commit: str) -> list[str]:
    """Resolve historical `ga:*` deck references to frozen snapshots when available.

    Live `decks/ga/ga_*.csv` files evolve during meta-training; freezing the
    exact GA deck CSVs from a human playtest log's commit keeps step-for-step
    replay and partial-replay checkpoints 100% deterministic across rounds.
    """
    out: list[str] = []
    snap_dir = LOG_REPLAY_DECKS_DIR / commit if commit else None
    for d in decks:
        s = str(d)
        if snap_dir is not None and snap_dir.is_dir() and s.startswith("ga:"):
            stem = s[len("ga:") :]
            cand = snap_dir / f"{stem}.csv"
            if cand.is_file():
                out.append(str(cand))
                continue
        out.append(s)
    return out

TRACKED_KINDS: tuple[str, ...] = (
    "commit_actions",
    "move",
    "attack_target",
    "choose_block",
    "deploy",
)


@dataclass
class DecisionExample:
    """One decision captured from a replayed game log."""

    game_id: str
    turn: int
    kind: str
    seat: int
    view: dict[str, Any]
    command: Command
    vp_margin: int
    won: bool
    frame_name: str = ""
    card_keys: tuple[str, ...] = ()


@dataclass
class LogCorpusSummary:
    """Aggregate behavioral statistics extracted from human playtest logs."""

    games: int = 0
    replayed_games: int = 0
    human_wins: int = 0
    ai_wins: int = 0
    human_vp_total: int = 0
    ai_vp_total: int = 0
    human_kills: int = 0
    ai_kills: int = 0
    human_obj_vp: int = 0
    ai_obj_vp: int = 0
    human_commits: int = 0
    ai_commits: int = 0
    human_pilot_rate: float = 0.0
    ai_pilot_rate: float = 0.0
    human_drone_rate: float = 0.0
    ai_drone_rate: float = 0.0
    human_frame_card_rate: float = 0.0
    ai_frame_card_rate: float = 0.0
    human_economy_rate: float = 0.0
    ai_economy_rate: float = 0.0
    human_init_split_rate: float = 0.0
    ai_init_split_rate: float = 0.0
    human_blocks_per_game: float = 0.0
    ai_blocks_per_game: float = 0.0
    examples_by_kind: dict[str, int] = field(default_factory=dict)
    top_human_decks: list[tuple[str, int]] = field(default_factory=list)
    winning_human_squads: list[tuple[str, ...]] = field(default_factory=list)
    card_preference_lift: dict[str, float] = field(default_factory=dict)
    category_preference_lift: dict[str, float] = field(default_factory=dict)
    goal_prior_hints: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "games": self.games,
            "replayedGames": self.replayed_games,
            "humanWins": self.human_wins,
            "aiWins": self.ai_wins,
            "humanAvgVp": round(self.human_vp_total / max(1, self.games), 2),
            "aiAvgVp": round(self.ai_vp_total / max(1, self.games), 2),
            "humanKills": self.human_kills,
            "aiKills": self.ai_kills,
            "humanObjVp": self.human_obj_vp,
            "aiObjVp": self.ai_obj_vp,
            "humanPilotCommitRate": round(self.human_pilot_rate, 3),
            "aiPilotCommitRate": round(self.ai_pilot_rate, 3),
            "humanDroneCommitRate": round(self.human_drone_rate, 3),
            "aiDroneCommitRate": round(self.ai_drone_rate, 3),
            "humanFrameCardRate": round(self.human_frame_card_rate, 3),
            "aiFrameCardRate": round(self.ai_frame_card_rate, 3),
            "humanEconomyRate": round(self.human_economy_rate, 3),
            "aiEconomyRate": round(self.ai_economy_rate, 3),
            "humanInitSplitRate": round(self.human_init_split_rate, 3),
            "aiInitSplitRate": round(self.ai_init_split_rate, 3),
            "humanBlocksPerGame": round(self.human_blocks_per_game, 2),
            "aiBlocksPerGame": round(self.ai_blocks_per_game, 2),
            "examplesByKind": dict(self.examples_by_kind),
            "topHumanDecks": self.top_human_decks[:8],
            "winningHumanSquads": [list(s) for s in self.winning_human_squads[:8]],
            "categoryPreferenceLift": {
                k: round(v, 3) for k, v in sorted(self.category_preference_lift.items())
            },
            "topHumanCards": sorted(
                ((k, round(v, 3)) for k, v in self.card_preference_lift.items()),
                key=lambda item: item[1],
                reverse=True,
            )[:20],
            "goalPriorHints": {
                k: round(v, 3) for k, v in sorted(self.goal_prior_hints.items())
            },
        }


def _reconstruct_command(entry: Mapping[str, Any]) -> Command:
    return Command(
        kind=str(entry.get("kind", "")),
        seat=int(entry.get("seat", 0)),
        payload=dict(entry.get("payload") or {}),
    )


def _tolerant_match_command(
    state: Any,
    entry: Mapping[str, Any],
) -> Optional[Command]:
    """Match a recorded transcript entry against `state.pending` even if older deck/terrain drifted."""
    pending = getattr(state, "pending", None)
    if pending is None:
        return None
    seat = int(pending.seat)
    kind = str(pending.kind)
    if str(entry.get("kind", "")) != kind or int(entry.get("seat", -1)) != seat:
        return None
    opts = list(pending.options or ())
    if not opts:
        return None
    payload = dict(entry.get("payload") or {})

    if kind == "commit_actions":
        pick_max = getattr(pending, "pick_max", None) or len(payload.get("uids") or ()) or 2
        take = min(int(pick_max), len(opts))
        wanted_keys = list(entry.get("cards") or ())
        avail = [(str(o.get("uid", "")), str(o.get("key", ""))) for o in opts]
        chosen: list[str] = []
        used: set[str] = set()
        for wk in wanted_keys:
            for uid, key in avail:
                if uid not in used and key == wk:
                    chosen.append(uid)
                    used.add(uid)
                    break
            if len(chosen) >= take:
                break
        for uid, _ in avail:
            if len(chosen) >= take:
                break
            if uid not in used:
                chosen.append(uid)
                used.add(uid)
        return Command("commit_actions", seat, {"uids": chosen[:take]})

    if kind in ("deploy", "move", "place_objective", "move_token", "effect_choice"):
        if "x" in payload and "y" in payload:
            tx, ty = int(payload["x"]), int(payload["y"])
            target_frame = payload.get("frame")
            tiled = [
                o for o in opts
                if "x" in o and "y" in o
                and (target_frame is None or o.get("frame") == target_frame)
            ]
            if not tiled:
                tiled = [o for o in opts if "x" in o and "y" in o]
            if tiled:
                best = min(
                    tiled,
                    key=lambda o: max(abs(int(o["x"]) - tx), abs(int(o["y"]) - ty)),
                )
                return Command(kind, seat, dict(best))

    if kind == "choose_block":
        wanted_keys = list(entry.get("cards") or ())
        if wanted_keys:
            for o in opts:
                if str(o.get("key", "")) == wanted_keys[0]:
                    return Command("choose_block", seat, {"uid": str(o["uid"])})
        return Command("choose_block", seat, {"uid": str(opts[0]["uid"])})

    if kind == "attack_target":
        tid = str(payload.get("id", ""))
        tkind = str(payload.get("kind", ""))
        for o in opts:
            if str(o.get("id", "")) == tid and str(o.get("kind", "")) == tkind:
                return Command("attack_target", seat, {"kind": tkind, "id": tid})
        return Command("attack_target", seat, {"kind": str(opts[0]["kind"]), "id": str(opts[0]["id"])})

    if kind == "resolve_order":
        want = list(payload.get("order") or ())
        for o in opts:
            if list(o.get("order") or ()) == want:
                return Command("resolve_order", seat, {"order": want})
        return Command("resolve_order", seat, {"order": list(opts[0].get("order") or ())})

    if kind == "choose_actor":
        wanted_keys = list(entry.get("cards") or ())
        if wanted_keys:
            for o in opts:
                if str(o.get("key", "")) == wanted_keys[0]:
                    return Command("choose_actor", seat, dict(o))
        return Command("choose_actor", seat, dict(opts[0]))

    if kind == "choose_frame":
        want = str(payload.get("frame", ""))
        for o in opts:
            if str(o.get("frame", "")) == want:
                return Command("choose_frame", seat, dict(o))
        return Command("choose_frame", seat, dict(opts[0]))

    if kind == "echo_card":
        want_host = str(payload.get("host", ""))
        for o in opts:
            if str(o.get("host", "")) == want_host:
                return Command("echo_card", seat, dict(o))
        return Command("echo_card", seat, dict(opts[0]))

    return Command(kind, seat, dict(opts[0]))


def _is_nontrivial_pending(kind: str, pending: Mapping[str, Any]) -> bool:
    opts = pending.get("options") or ()
    if kind == "commit_actions":
        pick_max = int(pending.get("pickMax") or pending.get("count") or 2)
        return len(opts) > pick_max
    return len(opts) >= 2


def load_log_corpus(
    logs_dir: str | Path = DEFAULT_LOGS_DIR,
    *,
    only_winning_human: bool = True,
    kinds: Sequence[str] = TRACKED_KINDS,
    max_games: Optional[int] = None,
) -> tuple[LogCorpusSummary, list[DecisionExample]]:
    """Replay exported game logs and collect human decision snapshots."""
    root = Path(logs_dir)
    files = sorted(root.glob("*.json"))
    if max_games is not None:
        files = files[:max_games]

    cards = load_cards()
    wanted_kinds = frozenset(kinds)
    summary = LogCorpusSummary(games=len(files))
    examples: list[DecisionExample] = []

    deck_counter: Counter[str] = Counter()
    seen_squads: set[tuple[str, ...]] = set()
    h_st: Counter[str] = Counter()
    ai_st: Counter[str] = Counter()
    h_card_commits: Counter[str] = Counter()
    ai_card_commits: Counter[str] = Counter()
    h_card_wins: Counter[str] = Counter()
    h_card_games: Counter[str] = Counter()

    for path in files:
        try:
            doc = review.load(path)
        except Exception:
            continue

        cfg_raw = doc.get("config") or {}
        sc = doc.get("scores") or {}
        kl = doc.get("kills") or {}
        human_seat = int(doc.get("humanSeat", 0))
        ai_seat = int(doc.get("aiSeat", 1 - human_seat))
        h_vp = int(sc.get(str(human_seat), sc.get(human_seat, 0)) or 0)
        a_vp = int(sc.get(str(ai_seat), sc.get(ai_seat, 0)) or 0)
        h_k = int(kl.get(str(human_seat), kl.get(human_seat, 0)) or 0)
        a_k = int(kl.get(str(ai_seat), kl.get(ai_seat, 0)) or 0)
        h_won = h_vp > a_vp
        if h_won:
            summary.human_wins += 1
        elif a_vp > h_vp:
            summary.ai_wins += 1
        summary.human_vp_total += h_vp
        summary.ai_vp_total += a_vp
        summary.human_kills += h_k
        summary.ai_kills += a_k
        summary.human_obj_vp += max(0, h_vp - h_k)
        summary.ai_obj_vp += max(0, a_vp - a_k)

        p_decks = tuple(str(d) for d in (cfg_raw.get("playerDecks") or ()))
        for d in p_decks:
            deck_counter[d] += 1
        if h_won and len(p_decks) >= 3 and p_decks not in seen_squads:
            seen_squads.add(p_decks)
            summary.winning_human_squads.append(p_decks)

        transcript = doc.get("transcript") or []
        game_h_cards: set[str] = set()
        for step in transcript:
            kind = str(step.get("kind", ""))
            who = str(step.get("who", ""))
            st = h_st if who == "human" else ai_st
            if kind == "commit_actions":
                st["commits"] += 1
                keys = step.get("cards") or []
                inits: list[int] = []
                for k in keys:
                    if who == "human":
                        h_card_commits[k] += 1
                        game_h_cards.add(k)
                    else:
                        ai_card_commits[k] += 1
                    c = cards.get(k)
                    if not c:
                        continue
                    if c.initiative:
                        inits.append(max(c.initiative))
                    if c.card_type == "pilot":
                        st["pilot"] += 1
                    elif c.card_type == "drone":
                        st["drone"] += 1
                    elif c.card_type == "frame":
                        st["frame"] += 1
                    elif c.card_type == "booster":
                        st["booster"] += 1
                    low_txt = (c.text or "").lower()
                    if (
                        "extra action" in low_txt
                        or "draw" in low_txt
                        or "resolve twice" in low_txt
                        or len(c.initiative) >= 2
                    ):
                        st["economy"] += 1
                if len(inits) >= 2 and (max(inits) - min(inits)) >= 4:
                    st["init_split"] += 1
            elif kind == "choose_block":
                st["blocks"] += 1
        for k in game_h_cards:
            h_card_games[k] += 1
            if h_won:
                h_card_wins[k] += 1

        # Replay the transcript to capture exact redacted views before human choices.
        try:
            commit_hash = str((doc.get("build") or {}).get("commit") or "")
            player_decks = _resolve_log_decks(list(cfg_raw.get("playerDecks") or ()), commit_hash)
            ai_decks = _resolve_log_decks(list(cfg_raw.get("aiDecks") or ()), commit_hash)
            if not player_decks or not ai_decks:
                continue
            terrain_raw = cfg_raw.get("terrainDecks") or {}
            terrain_by_seat = {
                int(k): str(v) for k, v in terrain_raw.items() if v
            } or None
            gcfg = GameConfig(
                player_decks=player_decks,
                ai_decks=ai_decks,
                seed=cfg_raw.get("seed"),
                frames_per_side=int(cfg_raw.get("framesPerSide") or len(player_decks) or 3),
                terrain_decks=terrain_by_seat,
            )
            state = new_game(gcfg)
        except Exception:
            continue

        replayed_ok = True
        game_examples: list[DecisionExample] = []
        game_id = str(doc.get("gameId") or path.stem)
        for step in transcript:
            if is_over(state) or state.pending is None:
                break
            cmd = _reconstruct_command(step)
            is_human_tracked = (
                str(step.get("who", "")) == "human"
                and cmd.seat == human_seat
                and cmd.kind in wanted_kinds
                and (not only_winning_human or h_won)
            )
            pre_view = view_for(state, human_seat) if is_human_tracked else None
            try:
                next_state = apply_command(state, cmd)
                matched_cmd = cmd
            except Exception:
                replayed_ok = False
                # Tolerant fallback for older logs whose deck/terrain drifted slightly:
                # only record exact-match steps as gold off-policy examples.
                matched_cmd = _tolerant_match_command(state, step)
                if matched_cmd is None:
                    break
                try:
                    next_state = apply_command(state, matched_cmd)
                except Exception:
                    break
                pre_view = None
            if pre_view is not None:
                pending = pre_view.get("pending") or {}
                if _is_nontrivial_pending(matched_cmd.kind, pending):
                    game_examples.append(
                        DecisionExample(
                            game_id=game_id,
                            turn=int(state.turn),
                            kind=matched_cmd.kind,
                            seat=human_seat,
                            view=pre_view,
                            command=matched_cmd,
                            vp_margin=h_vp - a_vp,
                            won=h_won,
                            frame_name=str(step.get("frame", "")),
                            card_keys=tuple(str(k) for k in (step.get("cards") or ())),
                        )
                    )
            state = next_state

        if replayed_ok or len(game_examples) >= 5:
            summary.replayed_games += 1
            examples.extend(game_examples)

    summary.human_commits = h_st["commits"]
    summary.ai_commits = ai_st["commits"]
    nh = max(1, h_st["commits"])
    na = max(1, ai_st["commits"])
    summary.human_pilot_rate = h_st["pilot"] / nh
    summary.ai_pilot_rate = ai_st["pilot"] / na
    summary.human_drone_rate = h_st["drone"] / nh
    summary.ai_drone_rate = ai_st["drone"] / na
    summary.human_frame_card_rate = h_st["frame"] / nh
    summary.ai_frame_card_rate = ai_st["frame"] / na
    summary.human_economy_rate = h_st["economy"] / nh
    summary.ai_economy_rate = ai_st["economy"] / na
    summary.human_init_split_rate = h_st["init_split"] / nh
    summary.ai_init_split_rate = ai_st["init_split"] / na
    ng = max(1, summary.games)
    summary.human_blocks_per_game = h_st["blocks"] / ng
    summary.ai_blocks_per_game = ai_st["blocks"] / ng
    summary.top_human_decks = deck_counter.most_common(12)
    by_kind = Counter(ex.kind for ex in examples)
    summary.examples_by_kind = dict(by_kind)

    # Empirical human-vs-AI card & category preference lifts from all logs.
    for key, h_cnt in h_card_commits.items():
        h_rate = (h_cnt + 0.5) / (nh + 4.0)
        a_rate = (ai_card_commits.get(key, 0) + 0.5) / (na + 4.0)
        win_bonus = (h_card_wins.get(key, 0) + 1.0) / (h_card_games.get(key, 0) + 2.0)
        lift = (h_rate / max(1e-4, a_rate)) * (0.6 + 0.8 * win_bonus)
        if h_cnt >= 2:
            summary.card_preference_lift[key] = min(4.0, round(lift, 3))

    summary.category_preference_lift = {
        "pilot": min(3.0, (summary.human_pilot_rate + 0.05) / (summary.ai_pilot_rate + 0.05)),
        "drone": min(3.0, (summary.human_drone_rate + 0.02) / (summary.ai_drone_rate + 0.02)),
        "frame": min(3.0, (summary.human_frame_card_rate + 0.02) / (summary.ai_frame_card_rate + 0.02)),
        "economy": min(3.0, (summary.human_economy_rate + 0.05) / (summary.ai_economy_rate + 0.05)),
        "init_split": min(2.0, (summary.human_init_split_rate + 0.05) / (summary.ai_init_split_rate + 0.05)),
    }

    # Translate log gap into initial strategic goal priority hints.
    obj_ratio = (summary.human_obj_vp + 5.0) / max(5.0, summary.ai_obj_vp + 5.0)
    kill_ratio = (summary.human_kills + 3.0) / max(3.0, summary.ai_kills + 3.0)
    blk_ratio = (summary.ai_blocks_per_game + 1.0) / max(1.0, summary.human_blocks_per_game + 1.0)
    summary.goal_prior_hints = {
        "control_scoring_objectives": min(3.8, max(1.8, 1.5 + 0.35 * obj_ratio)),
        "destroy_objective_tokens": min(3.4, max(1.6, 1.4 + 0.30 * obj_ratio)),
        "escort_and_deliver_carriables": min(3.2, max(1.6, 1.5 + 0.25 * obj_ratio)),
        "contest_and_deny_enemy_objectives": min(3.0, max(1.4, 1.3 + 0.25 * obj_ratio)),
        "focus_fire_kill_conversion": min(3.2, max(1.6, 1.4 + 0.35 * kill_ratio)),
        "exploit_stripped_zone_lethal": min(3.4, max(1.8, 1.6 + 0.35 * kill_ratio)),
        "deploy_action_economy": min(2.8, max(1.2, 1.0 + 0.6 * summary.category_preference_lift["economy"])),
        "establish_drone_network": min(2.6, max(1.1, 0.9 + 0.5 * summary.category_preference_lift["drone"])),
        "leverage_pilot_and_frame_synergy": min(2.6, max(1.1, 0.9 + 0.5 * summary.category_preference_lift["pilot"])),
        "conserve_block_economy": min(2.8, max(1.2, 1.0 + 0.5 * blk_ratio)),
        "prevent_one_shot_zone_death": 2.4,
        "avoid_reload_and_dead_actions": 2.2,
    }
    return summary, examples


DEFAULT_PRIORS_PATH = Path(__file__).resolve().parent / "log_baseline_priors.json"


def save_log_priors(
    summary: LogCorpusSummary,
    path: str | Path = DEFAULT_PRIORS_PATH,
) -> Path:
    out = Path(path)
    out.write_text(json.dumps(summary.to_dict(), indent=2) + "\n", encoding="utf-8")
    return out


def _command_similarity(kind: str, pred: Optional[Command], target: Command, view: Mapping[str, Any]) -> float:
    """Compute a smooth [0, 1] agreement score between an agent's command and the human's."""
    if pred is None or pred.kind != target.kind:
        return 0.0
    pp = pred.payload or {}
    tp = target.payload or {}
    if kind == "commit_actions":
        p_uids = set(str(u) for u in (pp.get("uids") or ()))
        t_uids = set(str(u) for u in (tp.get("uids") or ()))
        if not t_uids:
            return 1.0 if not p_uids else 0.0
        if p_uids == t_uids:
            return 1.0
        # Partial credit for matching card keys (handles duplicate copies) or overlap.
        hand_map: dict[str, str] = {}
        pending = view.get("pending") or {}
        for item in (pending.get("options") or pending.get("hand") or ()):
            if isinstance(item, Mapping):
                hand_map[str(item.get("uid", ""))] = str(item.get("key", ""))
        p_keys = Counter(hand_map.get(u, u) for u in p_uids)
        t_keys = Counter(hand_map.get(u, u) for u in t_uids)
        overlap = sum((p_keys & t_keys).values())
        return overlap / max(1, sum(t_keys.values()))
    if kind == "move":
        px, py = pp.get("x"), pp.get("y")
        tx, ty = tp.get("x"), tp.get("y")
        if px is None or tx is None:
            return 1.0 if pp == tp else 0.0
        dist = max(abs(int(px) - int(tx)), abs(int(py) - int(ty)))
        if dist == 0:
            return 1.0
        if dist == 1:
            return 0.55
        if dist == 2:
            return 0.25
        return 0.0
    if kind == "deploy":
        if str(pp.get("frame", "")) == str(tp.get("frame", "")) and pp.get("x") == tp.get("x") and pp.get("y") == tp.get("y"):
            return 1.0
        if pp.get("x") is not None and tp.get("x") is not None:
            dist = max(abs(int(pp["x"]) - int(tp["x"])), abs(int(pp["y"]) - int(tp["y"])))
            return max(0.0, 0.7 - 0.15 * dist)
        return 0.0
    if kind == "attack_target":
        return 1.0 if str(pp.get("id", "")) == str(tp.get("id", "")) and str(pp.get("kind", "")) == str(tp.get("kind", "")) else 0.0
    if kind == "choose_block":
        return 1.0 if str(pp.get("uid", "")) == str(tp.get("uid", "")) else 0.0
    return 1.0 if pp == tp else 0.0


def evaluate_human_alignment(
    agent_factory: Callable[[int, Mapping[str, Any], int], Any],
    examples: Sequence[DecisionExample],
    *,
    catalogue: Optional[Mapping[str, Any]] = None,
    max_examples: int = 120,
    seed: int = 17,
) -> dict[str, Any]:
    """Evaluate how closely an AI model aligns with winning human decisions.

    Samples a deterministic stratified subset across decision kinds when
    ``len(examples) > max_examples`` so evaluation stays fast (~1–2s).
    """
    if catalogue is None:
        catalogue = catalogue_json(load_cards())
    rng = random.Random(seed)
    by_kind: dict[str, list[DecisionExample]] = {}
    for ex in examples:
        by_kind.setdefault(ex.kind, []).append(ex)

    sampled: list[DecisionExample] = []
    if len(examples) <= max_examples:
        sampled = list(examples)
    else:
        per_kind = max(1, max_examples // max(1, len(by_kind)))
        for k in sorted(by_kind):
            bucket = list(by_kind[k])
            rng.shuffle(bucket)
            sampled.extend(bucket[:per_kind])
        sampled = sampled[:max_examples]

    scores_by_kind: dict[str, list[float]] = {}
    exact_by_kind: dict[str, list[float]] = {}
    agent_cache: dict[tuple[str, int], Any] = {}

    for idx, ex in enumerate(sampled):
        key = (ex.game_id, ex.seat)
        agent = agent_cache.get(key)
        if agent is None:
            agent = agent_factory(ex.seat, catalogue, seed + idx)
            agent_cache[key] = agent
        try:
            pred = agent.act(ex.view)
        except Exception:
            pred = None
        sim = _command_similarity(ex.kind, pred, ex.command, ex.view)
        scores_by_kind.setdefault(ex.kind, []).append(sim)
        exact_by_kind.setdefault(ex.kind, []).append(1.0 if sim >= 0.999 else 0.0)

    overall_scores = [s for vals in scores_by_kind.values() for s in vals]
    overall_exact = [s for vals in exact_by_kind.values() for s in vals]
    return {
        "samples": len(sampled),
        "alignment": round(sum(overall_scores) / max(1, len(overall_scores)), 4),
        "exactMatch": round(sum(overall_exact) / max(1, len(overall_exact)), 4),
        "byKind": {
            k: {
                "n": len(vals),
                "alignment": round(sum(vals) / max(1, len(vals)), 4),
                "exactMatch": round(sum(exact_by_kind[k]) / max(1, len(exact_by_kind[k])), 4),
            }
            for k, vals in sorted(scores_by_kind.items())
        },
    }


# ---------------------------------------------------------------------------
# Partial replay checkpoints & log failure-mode analysis
# ---------------------------------------------------------------------------

_RE_LOG_RESOLVES = re.compile(r"^(?P<who>.+?) resolves (?P<key>.+?) \(initiative")
_RE_LOG_BLOCKS = re.compile(r"^(?P<who>.+?) blocks with (?P<key>.+?) \((?P<fate>kept|discarded)\)")
_RE_LOG_NO_TARGET = re.compile(r"^(?P<key>.+?) has no legal target$")
_RE_LOG_DAMAGE = re.compile(r"^(?P<who>.+?) takes (?P<n>\d+) (?P<zone>High|Mid|Low) damage$")
_RE_LOG_DESTROYED = re.compile(r"^(?P<who>.+?) is destroyed")
_RE_LOG_RELOAD = re.compile(r"^(?P<who>.+?)'s (?P<group>.+?) must reload$")


@dataclass
class PartialReplayCheckpoint:
    """A mid-game board state reconstructed from a saved human playtest log.

    Stores the game config and the exact sequence of commands that bring a fresh
    `GameState` to the checkpoint (`target_turn` planning phase) so worker
    processes can deterministically replay up to the mid-game human position and
    let candidate AIs play out the remainder of the game.
    """

    game_id: str
    turn: int
    human_seat: int
    ai_seat: int
    exact: bool
    player_decks: tuple[str, ...]
    ai_decks: tuple[str, ...]
    seed: Optional[int]
    frames_per_side: int
    terrain_decks: Optional[dict[int, str]]
    prefix_commands: tuple[tuple[str, int, dict[str, Any]], ...]
    orig_human_vp: int
    orig_ai_vp: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "turn": self.turn,
            "human_seat": self.human_seat,
            "ai_seat": self.ai_seat,
            "exact": self.exact,
            "player_decks": list(self.player_decks),
            "ai_decks": list(self.ai_decks),
            "seed": self.seed,
            "frames_per_side": self.frames_per_side,
            "terrain_decks": self.terrain_decks,
            "prefix_commands": [
                {"kind": k, "seat": s, "payload": p}
                for k, s, p in self.prefix_commands
            ],
            "orig_human_vp": self.orig_human_vp,
            "orig_ai_vp": self.orig_ai_vp,
        }


def reconstruct_checkpoint_state(cp: PartialReplayCheckpoint | Mapping[str, Any]):
    """Reconstruct the `GameState` at a saved `PartialReplayCheckpoint`."""
    d = cp.to_dict() if isinstance(cp, PartialReplayCheckpoint) else dict(cp)
    t_raw = d.get("terrain_decks")
    t_decks = {int(k): str(v) for k, v in t_raw.items()} if isinstance(t_raw, Mapping) else None
    gcfg = GameConfig(
        player_decks=list(d["player_decks"]),
        ai_decks=list(d["ai_decks"]),
        seed=d.get("seed"),
        frames_per_side=int(d.get("frames_per_side") or len(d["player_decks"]) or 3),
        terrain_decks=t_decks,
    )
    state = new_game(gcfg)
    for item in d.get("prefix_commands") or ():
        cmd = Command(str(item["kind"]), int(item["seat"]), dict(item.get("payload") or {}))
        state = apply_command(state, cmd)
    return state


def load_partial_replay_checkpoints(
    logs_dir: str | Path = DEFAULT_LOGS_DIR,
    *,
    target_turns: Sequence[int] = (2, 3),
    max_checkpoints: int = 16,
) -> list[PartialReplayCheckpoint]:
    """Build mid-game partial replay checkpoints from saved human logs.

    Prioritizes logs that replay 100% step-for-step (`exact=True`), then fills
    remaining slots with tolerant prefix replays from older winning human logs
    so partial replay checks cover diverse squads, factions, and terrains.
    """
    root = Path(logs_dir)
    files = sorted(root.glob("*.json"), reverse=True)
    wanted_turns = sorted(set(int(t) for t in target_turns))
    exact_cps: list[PartialReplayCheckpoint] = []
    tolerant_cps: list[PartialReplayCheckpoint] = []

    for path in files:
        try:
            doc = review.load(path)
        except Exception:
            continue
        cfg_raw = doc.get("config") or {}
        commit_hash = str((doc.get("build") or {}).get("commit") or "")
        player_decks = _resolve_log_decks(list(cfg_raw.get("playerDecks") or ()), commit_hash)
        ai_decks = _resolve_log_decks(list(cfg_raw.get("aiDecks") or ()), commit_hash)
        if not player_decks or not ai_decks:
            continue
        sc = doc.get("scores") or {}
        human_seat = int(doc.get("humanSeat", 0))
        ai_seat = int(doc.get("aiSeat", 1 - human_seat))
        h_vp = int(sc.get(str(human_seat), sc.get(human_seat, 0)) or 0)
        a_vp = int(sc.get(str(ai_seat), sc.get(ai_seat, 0)) or 0)
        if h_vp <= a_vp:
            continue
        terrain_raw = cfg_raw.get("terrainDecks") or {}
        terrain_by_seat = {
            int(k): str(v) for k, v in terrain_raw.items() if v
        } or None
        frames_per_side = int(cfg_raw.get("framesPerSide") or len(player_decks) or 3)
        try:
            state = new_game(
                GameConfig(
                    player_decks=player_decks,
                    ai_decks=ai_decks,
                    seed=cfg_raw.get("seed"),
                    frames_per_side=frames_per_side,
                    terrain_decks=terrain_by_seat,
                )
            )
        except Exception:
            continue

        game_id = str(doc.get("gameId") or path.stem)
        exact_so_far = True
        prefix: list[tuple[str, int, dict[str, Any]]] = []
        captured_turns: set[int] = set()
        max_t = max(wanted_turns)

        for step in doc.get("transcript") or []:
            if is_over(state) or state.pending is None:
                break
            cur_turn = int(state.turn)
            if cur_turn in wanted_turns and cur_turn not in captured_turns and str(state.phase) == "planning":
                cp = PartialReplayCheckpoint(
                    game_id=game_id,
                    turn=cur_turn,
                    human_seat=human_seat,
                    ai_seat=ai_seat,
                    exact=exact_so_far,
                    player_decks=tuple(player_decks),
                    ai_decks=tuple(ai_decks),
                    seed=cfg_raw.get("seed"),
                    frames_per_side=frames_per_side,
                    terrain_decks=terrain_by_seat,
                    prefix_commands=tuple(prefix),
                    orig_human_vp=h_vp,
                    orig_ai_vp=a_vp,
                )
                if exact_so_far:
                    exact_cps.append(cp)
                else:
                    tolerant_cps.append(cp)
                captured_turns.add(cur_turn)
                if cur_turn >= max_t:
                    break

            cmd = _reconstruct_command(step)
            try:
                state = apply_command(state, cmd)
                prefix.append((cmd.kind, int(cmd.seat), dict(cmd.payload)))
            except Exception:
                exact_so_far = False
                matched = _tolerant_match_command(state, step)
                if matched is None:
                    # Older log had an extra/missing intermediate prompt (e.g. choose_frame
                    # or mulligan); advance legally with the first offered option so we
                    # can still reach the Turn 2/3 mid-game checkpoint.
                    p_cur = getattr(state, "pending", None)
                    if p_cur is None or not p_cur.options:
                        break
                    p_kind = str(p_cur.kind)
                    p_seat = int(p_cur.seat)
                    if p_kind == "commit_actions":
                        pk = min(int(getattr(p_cur, "pick_max", 2) or 2), len(p_cur.options))
                        matched = Command(p_kind, p_seat, {"uids": [str(o["uid"]) for o in p_cur.options[:pk]]})
                    else:
                        matched = Command(p_kind, p_seat, dict(p_cur.options[0]))
                try:
                    state = apply_command(state, matched)
                    prefix.append((matched.kind, int(matched.seat), dict(matched.payload)))
                except Exception:
                    break

    combined = exact_cps + tolerant_cps
    return combined[:max_checkpoints]


def analyze_game_log_failures(
    log_entries: Sequence[Any],
    frames: Mapping[str, Any],
    cards: Mapping[str, Any],
    *,
    feint_on_token_counts: Optional[Mapping[int, int]] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract per-seat combat and failure-mode diagnostics from a finished game log."""
    diag: dict[int, Counter[str]] = {0: Counter(), 1: Counter()}
    whiff_cards: dict[int, Counter[str]] = {0: Counter(), 1: Counter()}
    frame_seat = {
        fid: int(f.seat if hasattr(f, "seat") else f.get("seat", 0))
        for fid, f in frames.items()
    }
    last_resolver_seat: Optional[int] = None
    last_resolver_card: Optional[str] = None

    for entry in log_entries:
        txt = str(entry.text if hasattr(entry, "text") else entry.get("text", ""))
        m = _RE_LOG_RESOLVES.match(txt)
        if m:
            who, key = m.group("who"), m.group("key")
            s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
            last_resolver_seat = s
            last_resolver_card = key
            diag[s]["resolves"] += 1
            c = cards.get(key)
            if c is not None:
                diag[s][f"type_{c.card_type}"] += 1
                if "feint" in (c.keywords or ()):
                    diag[s]["feint_resolves"] += 1
                if len(c.initiative) >= 2 or "extra action" in (c.text or "").lower() or "resolve twice" in (c.text or "").lower():
                    diag[s]["economy"] += 1
            continue
        m = _RE_LOG_BLOCKS.match(txt)
        if m:
            who, key, fate = m.group("who"), m.group("key"), m.group("fate")
            defender_s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
            attacker_s = 1 - defender_s
            diag[defender_s]["blocks"] += 1
            c = cards.get(key)
            is_super_card = bool(c is not None and any(int(v or 0) >= 2 for v in (c.blocks or {}).values()))
            if fate == "kept":
                diag[defender_s]["blocks_kept"] += 1
                if is_super_card:
                    diag[attacker_s]["super_block_wasted"] += 1
            else:
                diag[defender_s]["blocks_discarded"] += 1
                if is_super_card:
                    diag[attacker_s]["super_block_broken"] += 1
            continue
        m = _RE_LOG_NO_TARGET.match(txt)
        if m:
            key = m.group("key")
            s = getattr(entry, "seat", None)
            if s not in (0, 1):
                s = last_resolver_seat
            if s in (0, 1):
                diag[s]["no_target"] += 1
                whiff_cards[s][key] += 1
            continue
        m = _RE_LOG_DAMAGE.match(txt)
        if m:
            who, dmg = m.group("who"), int(m.group("n"))
            victim_s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
            diag[1 - victim_s]["damage_dealt"] += dmg
            continue
        m = _RE_LOG_RELOAD.match(txt)
        if m:
            who = m.group("who")
            s = frame_seat.get(who, 0 if who.startswith("Blue ") else 1)
            diag[s]["reloads_triggered"] += 1
            continue

    out = []
    for s in (0, 1):
        d = dict(diag[s])
        if feint_on_token_counts is not None:
            d["feint_on_token"] = int(feint_on_token_counts.get(s, 0))
        d["whiff_cards"] = dict(whiff_cards[s])
        out.append(d)
    return out[0], out[1]


def main() -> int:
    summary, examples = load_log_corpus()
    save_log_priors(summary)
    cps = load_partial_replay_checkpoints()
    print(json.dumps(summary.to_dict(), indent=2))
    print(f"Total nontrivial winning human decision examples: {len(examples)}")
    print(f"Partial replay checkpoints loaded: {len(cps)} (exact={sum(1 for c in cps if c.exact)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

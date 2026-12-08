"""Ruleset A/B testing harness built on top of the joint Deck + Policy GA.

Runs two paired evolutionary tournaments from the **exact same seed**:
  1. Baseline (`current` ruleset, or `--baseline-ruleset`) for `N` generations (default 50)
  2. Variant (`--ruleset <path.json>`) for `N` generations (default 50)

Then executes a full **2x2 Cross-Ruleset Evaluation Matrix** at high search width
(`--eval-sw 48`) under **both** rulesets (`current` and `variant`):
  - **Final Generation vs Final Generation**: all `P` final-gen squads from A
    against all `P` final-gen squads from B (`P * P` games per ruleset, balanced
    across seats and all 4 battlefields).
  - **Top Performers vs Top Performers**: Champion A vs Champion B (`48` games
    per ruleset) and Top-3 A vs Top-3 B (`36` games per ruleset).
  - **Fixed Human Anchors**: Champion A and Champion B against all shipped human
    anchor squads on paired seeds under each ruleset.

Outputs `ga_current.json`, `ga_variant.json`, `ab_report.json`, and a readable
Markdown analysis `ab_report.md` quantifying cross-ruleset adaptation, game
health (kills, ObjVP, draws, survivors), frame diversity/tier shifts, weapon and
card group shifts, and policy convergence.

Usage::

    python -m playtest.ai.ab_test \\
        --ruleset playtest/ai/rulesets/balance_chassis_and_stun.json \\
        --generations 50 --frames 4 --seed 5000 --workers 16
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..engine import (
    DEFAULT_RULESET,
    RulesetSpec,
    load_ruleset,
    load_ruleset_data,
)
from . import ga
from .arena import OBJECTIVE_MIXES

DEFAULT_AB_DIR = Path(__file__).resolve().parent / "ab_runs"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", text.strip().lower()).strip("_") or "variant"


def _shannon_entropy(counts: Mapping[str, int]) -> float:
    total = sum(counts.values())
    if total <= 0:
        return 0.0
    h = 0.0
    for c in counts.values():
        if c > 0:
            p = c / total
            h -= p * math.log2(p)
    return h


def _summarise_pairs(
    pairs: Sequence[tuple[dict[str, Any], dict[str, Any]]],
    *,
    seat_key: str,
) -> dict[str, Any]:
    """Summarise match results from the perspective of `task['meta'][seat_key]`."""
    if not pairs:
        return {
            "games": 0,
            "record": "0W-0D-0L",
            "scoreRate": 0.5,
            "scoreRateSE": 0.0,
            "vpMargin": 0.0,
            "vpMarginSE": 0.0,
            "drawRate": 0.0,
            "sideVp": 0.0,
            "oppVp": 0.0,
            "sideKills": 0.0,
            "oppKills": 0.0,
            "sideObjVp": 0.0,
            "oppObjVp": 0.0,
            "sideSurvivors": 0.0,
            "oppSurvivors": 0.0,
            "avgTurns": 0.0,
        }

    margins: list[float] = []
    scs: list[float] = []
    vp0s: list[float] = []
    vp1s: list[float] = []
    k0s: list[float] = []
    k1s: list[float] = []
    o0s: list[float] = []
    o1s: list[float] = []
    s0s: list[float] = []
    s1s: list[float] = []
    turns: list[float] = []
    w = d = l = 0
    for t, r in pairs:
        cs = int(t["meta"][seat_key])
        os_ = 1 - cs
        vc, vo = float(r["vp"][cs]), float(r["vp"][os_])
        margins.append(vc - vo)
        vp0s.append(vc)
        vp1s.append(vo)
        k0s.append(float(r["kills"][cs]))
        k1s.append(float(r["kills"][os_]))
        o0s.append(float(r["obj_vp"][cs]))
        o1s.append(float(r["obj_vp"][os_]))
        s0s.append(float(r["survivors"][cs]))
        s1s.append(float(r["survivors"][os_]))
        turns.append(float(r.get("turns", 5)))
        if vc > vo:
            scs.append(1.0)
            w += 1
        elif vc == vo:
            scs.append(0.5)
            d += 1
        else:
            scs.append(0.0)
            l += 1

    n = len(pairs)
    se_vp = statistics.stdev(margins) / math.sqrt(n) if n > 1 else 0.0
    se_sr = statistics.stdev(scs) / math.sqrt(n) if n > 1 else 0.0
    return {
        "games": n,
        "record": f"{w}W-{d}D-{l}L",
        "scoreRate": round(statistics.fmean(scs), 4),
        "scoreRateSE": round(se_sr, 4),
        "vpMargin": round(statistics.fmean(margins), 3),
        "vpMarginSE": round(se_vp, 3),
        "drawRate": round(d / n, 4),
        "sideVp": round(statistics.fmean(vp0s), 3),
        "oppVp": round(statistics.fmean(vp1s), 3),
        "sideKills": round(statistics.fmean(k0s), 3),
        "oppKills": round(statistics.fmean(k1s), 3),
        "sideObjVp": round(statistics.fmean(o0s), 3),
        "oppObjVp": round(statistics.fmean(o1s), 3),
        "sideSurvivors": round(statistics.fmean(s0s), 3),
        "oppSurvivors": round(statistics.fmean(s1s), 3),
        "avgTurns": round(statistics.fmean(turns), 2),
    }


def _game_health_from_pairs(
    pairs: Sequence[tuple[dict[str, Any], dict[str, Any]]],
    kill_vp: int,
) -> dict[str, Any]:
    """Aggregate ruleset-level game health across all matches played under one ruleset."""
    if not pairs:
        return {}
    total_vp: list[float] = []
    total_kills: list[float] = []
    total_obj: list[float] = []
    total_surv: list[float] = []
    turns: list[float] = []
    draws = 0
    margins: list[float] = []
    for _, r in pairs:
        v0, v1 = float(r["vp"][0]), float(r["vp"][1])
        k0, k1 = float(r["kills"][0]), float(r["kills"][1])
        o0, o1 = float(r["obj_vp"][0]), float(r["obj_vp"][1])
        s0, s1 = float(r["survivors"][0]), float(r["survivors"][1])
        total_vp.append(v0 + v1)
        total_kills.append(k0 + k1)
        total_obj.append(o0 + o1)
        total_surv.append(s0 + s1)
        turns.append(float(r.get("turns", 5)))
        margins.append(abs(v0 - v1))
        if v0 == v1:
            draws += 1
    mean_vp = statistics.fmean(total_vp)
    mean_kill_vp = statistics.fmean(total_kills) * kill_vp
    mean_obj_vp = statistics.fmean(total_obj)
    kill_share = (mean_kill_vp / mean_vp) if mean_vp > 0 else 0.0
    return {
        "games": len(pairs),
        "avgTotalVpPerGame": round(mean_vp, 3),
        "avgKillsPerGame": round(statistics.fmean(total_kills), 3),
        "avgKillVpPerGame": round(mean_kill_vp, 3),
        "avgObjVpPerGame": round(mean_obj_vp, 3),
        "killVpShare": round(kill_share, 4),
        "avgSurvivorsTotal": round(statistics.fmean(total_surv), 3),
        "avgAbsVpMargin": round(statistics.fmean(margins), 3),
        "drawRate": round(draws / len(pairs), 4),
        "avgTurns": round(statistics.fmean(turns), 2),
    }


def _meta_profile(report: Mapping[str, Any], ruleset: RulesetSpec) -> dict[str, Any]:
    """Extract frame diversity, card/weapon frequencies, and policy means for one GA run."""
    cat, frames, _ = load_ruleset_data(ruleset)
    pop = list(report.get("population") or ())
    top4 = list(report.get("topSquads") or pop[:4])
    hist = list(report.get("history") or ())
    fchamps = list((report.get("frameChampions") or {}).values())

    last20 = hist[-20:] if hist else []
    last10 = hist[-10:] if hist else []

    frame_pop = Counter(u["frame"] for s in pop for u in s["units"])
    frame_top4 = Counter(u["frame"] for s in top4 for u in s["units"])
    frame_last20 = Counter(f for h in last20 for f in (h.get("topSquadFrames") or ()))

    def group_rates(units: Sequence[Mapping[str, Any]]) -> dict[str, float]:
        if not units:
            return {}
        gc = Counter(cat[k].group for u in units for k in u["cards"] if k in cat)
        return {g: round(c / len(units), 3) for g, c in gc.most_common()}

    pop_units = [u for s in pop for u in s["units"]]
    top4_units = [u for s in top4 for u in s["units"]]

    team_keys = list(ga.TEAM_GENOME_KEYS)
    team_means = (
        {k: round(statistics.fmean(s["teamParams"].get(k, 0.0) for s in top4), 3) for k in team_keys}
        if top4
        else {}
    )
    unit_keys = (
        "aggression",
        "defense",
        "objective_weight",
        "caution",
        "tempo",
        "standoff",
    )
    unit_means = (
        {k: round(statistics.fmean(u["params"].get(k, 0.0) for u in top4_units), 3) for k in unit_keys}
        if top4_units
        else {}
    )

    anch_srs = [h["popAnchorScoreRate"] for h in last10 if h.get("popAnchorScoreRate") is not None]
    anch_vps = [h["popAnchorVpMargin"] for h in last10 if h.get("popAnchorVpMargin") is not None]
    n_frames_total = max(1, len(frames))
    max_ent = math.log2(n_frames_total)

    return {
        "rulesetName": ruleset.name,
        "championId": report["champion"]["id"],
        "championFrames": [u["frame"] for u in report["champion"]["units"]],
        "championRoles": [u["role"] for u in report["champion"]["units"]],
        "championTeamParams": dict(report["champion"]["teamParams"]),
        "last10PopVsHuman": {
            "scoreRate": round(statistics.fmean(anch_srs), 4) if anch_srs else None,
            "vpMargin": round(statistics.fmean(anch_vps), 3) if anch_vps else None,
        },
        "frameCountsPop": dict(frame_pop.most_common()),
        "frameCountsTop4": dict(frame_top4.most_common()),
        "frameCountsLast20TopSquad": dict(frame_last20.most_common()),
        "distinctFramesPop": len(frame_pop),
        "distinctFramesTop4": len(frame_top4),
        "distinctFramesLast20Top": len(frame_last20),
        "frameEntropyPop": round(_shannon_entropy(frame_pop), 3),
        "frameEntropyPopNorm": round(_shannon_entropy(frame_pop) / max_ent, 3) if max_ent > 0 else 0.0,
        "frameEntropyLast20": round(_shannon_entropy(frame_last20), 3),
        "frameEntropyLast20Norm": round(_shannon_entropy(frame_last20) / max_ent, 3) if max_ent > 0 else 0.0,
        "top4GroupRates": group_rates(top4_units),
        "popGroupRates": group_rates(pop_units),
        "frameChampionGroupRates": group_rates(fchamps),
        "top4TeamParamMeans": team_means,
        "top4UnitParamMeans": unit_means,
    }


def evaluate_ab_runs(
    current_report: Mapping[str, Any],
    variant_report: Mapping[str, Any],
    *,
    baseline_ruleset: RulesetSpec = DEFAULT_RULESET,
    variant_ruleset: RulesetSpec,
    eval_search_width: int = 48,
    final_gen_games_per_pair: int = 1,
    champion_h2h_games: int = 48,
    top3_reps: int = 4,
    anchor_eval_games: int = 48,
    workers: int = 12,
    seed: int = 5000,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run the 2x2 cross-ruleset evaluation matrix on two completed GA reports.

    Under **both** `baseline_ruleset` (`current`) and `variant_ruleset` (`variant`):
      1. Final generation of A vs Final generation of B (`P * P * final_gen_games_per_pair`)
      2. Champion A vs Champion B (`champion_h2h_games`)
      3. Top-3 A vs Top-3 B (`9 * top3_reps`)
      4. Champion A & Champion B vs fixed human anchors (`anchor_eval_games` each, paired seeds)
    """
    t0 = time.perf_counter()

    def log(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    frames_per_side = int((current_report.get("config") or {}).get("framesPerSide") or 4)
    anchors = ga.human_anchors_for(frames_per_side)

    pop_a_raw = [ga.SquadGenome.from_dict(s) for s in (current_report.get("population") or ())]
    pop_b_raw = [ga.SquadGenome.from_dict(s) for s in (variant_report.get("population") or ())]
    champ_a_raw = ga.SquadGenome.from_dict(current_report["champion"])
    champ_b_raw = ga.SquadGenome.from_dict(variant_report["champion"])
    top3_a_raw = [ga.SquadGenome.from_dict(s) for s in (current_report.get("topSquads") or ())[:3]]
    top3_b_raw = [ga.SquadGenome.from_dict(s) for s in (variant_report.get("topSquads") or ())[:3]]
    if not pop_a_raw:
        pop_a_raw = list(top3_a_raw) or [champ_a_raw]
    if not pop_b_raw:
        pop_b_raw = list(top3_b_raw) or [champ_b_raw]

    ruleset_entries: list[tuple[str, RulesetSpec]] = [
        ("current", baseline_ruleset),
        ("variant", variant_ruleset),
    ]

    tasks: list[dict[str, Any]] = []
    adaptation_notes: dict[str, dict[str, int]] = {}

    def make_task(
        eval_rs: str,
        kind: str,
        meta: dict[str, Any],
        side_a: dict[str, Any],
        side_b: dict[str, Any],
        terrain: str,
        mseed: int,
        rs_payload: Optional[dict[str, Any]],
    ) -> dict[str, Any]:
        t = {
            "eval_rs": eval_rs,
            "kind": kind,
            "meta": meta,
            "slot_a": 0,
            "slot_b": 1,
            "side_a": side_a,
            "side_b": side_b,
            "terrain": terrain,
            "seed": mseed,
            "search_width": eval_search_width,
            "think_ms": 0,
        }
        if rs_payload is not None:
            t["ruleset"] = rs_payload
        return t

    for rs_idx, (rs_key, rspec) in enumerate(ruleset_entries):
        cat, frs, _ = load_ruleset_data(rspec)
        pools = ga.build_frame_pools(frs, cat)
        oh_size = rspec.engine.opening_hand_size
        rs_payload = None if rspec.is_default else rspec.to_dict()
        rs_seed_offset = seed * 100000 + rs_idx * 500000

        # Ensure every squad is legal under `rspec` (repairs 0 units if deck_size/cards unchanged).
        rep_a = rep_b = 0
        pop_a: list[ga.SquadGenome] = []
        for idx, sq in enumerate(pop_a_raw):
            ad, cnt = ga.adapt_squad_for_ruleset(sq, pools, cat, opening_hand_size=oh_size, seed=seed + 101 + idx)
            pop_a.append(ad)
            rep_a += cnt
        pop_b: list[ga.SquadGenome] = []
        for idx, sq in enumerate(pop_b_raw):
            ad, cnt = ga.adapt_squad_for_ruleset(sq, pools, cat, opening_hand_size=oh_size, seed=seed + 201 + idx)
            pop_b.append(ad)
            rep_b += cnt
        champ_a, c_rep_a = ga.adapt_squad_for_ruleset(champ_a_raw, pools, cat, opening_hand_size=oh_size, seed=seed + 301)
        champ_b, c_rep_b = ga.adapt_squad_for_ruleset(champ_b_raw, pools, cat, opening_hand_size=oh_size, seed=seed + 401)
        top3_a = [
            ga.adapt_squad_for_ruleset(sq, pools, cat, opening_hand_size=oh_size, seed=seed + 501 + i)[0]
            for i, sq in enumerate(top3_a_raw)
        ]
        top3_b = [
            ga.adapt_squad_for_ruleset(sq, pools, cat, opening_hand_size=oh_size, seed=seed + 601 + i)[0]
            for i, sq in enumerate(top3_b_raw)
        ]
        adaptation_notes[rs_key] = {
            "popARepairedUnits": rep_a,
            "popBRepairedUnits": rep_b,
            "champARepairedUnits": c_rep_a,
            "champBRepairedUnits": c_rep_b,
        }

        # 1) Final generation of A vs Final generation of B (P_a x P_b x reps).
        fg_idx = 0
        for ia, sa in enumerate(pop_a):
            for ib, sb in enumerate(pop_b):
                for rep in range(max(0, final_gen_games_per_pair)):
                    terrain = OBJECTIVE_MIXES[(ia + ib + rep) % len(OBJECTIVE_MIXES)]
                    swap = bool((ia + ib + rep) % 2)
                    mseed = rs_seed_offset + 1000 + fg_idx * 17
                    fg_idx += 1
                    if swap:
                        tasks.append(make_task(
                            rs_key, "final_gen",
                            {"b_seat": 0, "ia": ia, "ib": ib, "terrain": terrain},
                            ga._squad_payload(sb), ga._squad_payload(sa),
                            terrain, mseed, rs_payload,
                        ))
                    else:
                        tasks.append(make_task(
                            rs_key, "final_gen",
                            {"b_seat": 1, "ia": ia, "ib": ib, "terrain": terrain},
                            ga._squad_payload(sa), ga._squad_payload(sb),
                            terrain, mseed, rs_payload,
                        ))

        # 2) Champion B vs Champion A (mirrored seat pairs across all 4 terrains).
        for g in range(max(0, champion_h2h_games)):
            terrain = OBJECTIVE_MIXES[g % len(OBJECTIVE_MIXES)]
            swap = bool(g % 2)
            pair_i = g // 2
            mseed = rs_seed_offset + 100000 + pair_i * 23 + (1 if swap else 0)
            if swap:
                tasks.append(make_task(
                    rs_key, "champion_h2h",
                    {"b_seat": 0, "terrain": terrain},
                    ga._squad_payload(champ_b), ga._squad_payload(champ_a),
                    terrain, mseed, rs_payload,
                ))
            else:
                tasks.append(make_task(
                    rs_key, "champion_h2h",
                    {"b_seat": 1, "terrain": terrain},
                    ga._squad_payload(champ_a), ga._squad_payload(champ_b),
                    terrain, mseed, rs_payload,
                ))

        # 3) Top-3 B vs Top-3 A.
        t3_idx = 0
        for ia, sa in enumerate(top3_a):
            for ib, sb in enumerate(top3_b):
                for rep in range(max(0, top3_reps)):
                    terrain = OBJECTIVE_MIXES[(ia + ib + rep) % len(OBJECTIVE_MIXES)]
                    swap = bool(rep % 2)
                    mseed = rs_seed_offset + 200000 + t3_idx * 19
                    t3_idx += 1
                    if swap:
                        tasks.append(make_task(
                            rs_key, "top3_h2h",
                            {"b_seat": 0, "ia": ia, "ib": ib, "terrain": terrain},
                            ga._squad_payload(sb), ga._squad_payload(sa),
                            terrain, mseed, rs_payload,
                        ))
                    else:
                        tasks.append(make_task(
                            rs_key, "top3_h2h",
                            {"b_seat": 1, "ia": ia, "ib": ib, "terrain": terrain},
                            ga._squad_payload(sa), ga._squad_payload(sb),
                            terrain, mseed, rs_payload,
                        ))

        # 4) Both Champions vs Fixed Human Anchors on paired seeds under `rspec`.
        if anchors and anchor_eval_games > 0:
            for c_label, c_sq in (("champ_current", champ_a), ("champ_variant", champ_b)):
                for g in range(anchor_eval_games):
                    anchor_idx = (g // 2) % len(anchors)
                    terrain = OBJECTIVE_MIXES[g % len(OBJECTIVE_MIXES)]
                    swap = bool(g % 2)
                    mseed = rs_seed_offset + 300000 + g * 29
                    anchor_side = {
                        "kind": "shipped",
                        "decks": anchors[anchor_idx],
                        "preset": "standard",
                        "use_frame_roles": True,
                    }
                    if swap:
                        tasks.append(make_task(
                            rs_key, f"anchor_{c_label}",
                            {"c_seat": 1, "anchor_idx": anchor_idx, "terrain": terrain},
                            anchor_side, ga._squad_payload(c_sq),
                            terrain, mseed, rs_payload,
                        ))
                    else:
                        tasks.append(make_task(
                            rs_key, f"anchor_{c_label}",
                            {"c_seat": 0, "anchor_idx": anchor_idx, "terrain": terrain},
                            ga._squad_payload(c_sq), anchor_side,
                            terrain, mseed, rs_payload,
                        ))

    log(
        f"[A/B] Running {len(tasks)} cross-ruleset evaluation games at sw={eval_search_width} "
        f"on {workers} workers..."
    )
    with ProcessPoolExecutor(max_workers=workers, initializer=ga._worker_init) as ex:
        outs = list(ex.map(ga._eval_match_worker, tasks))

    grouped: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    by_rs: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    for t, r in zip(tasks, outs):
        grouped[(t["eval_rs"], t["kind"])].append((t, r))
        by_rs[t["eval_rs"]].append((t, r))

    matrix: dict[str, Any] = {}
    health: dict[str, Any] = {}
    for rs_key, rspec in ruleset_entries:
        fg_pairs = grouped[(rs_key, "final_gen")]
        ch_pairs = grouped[(rs_key, "champion_h2h")]
        t3_pairs = grouped[(rs_key, "top3_h2h")]
        ac_pairs = grouped[(rs_key, "anchor_champ_current")]
        av_pairs = grouped[(rs_key, "anchor_champ_variant")]

        matrix[rs_key] = {
            "rulesetName": rspec.name,
            "adaptation": adaptation_notes[rs_key],
            # All H2H metrics are from Variant (B) perspective vs Current (A).
            "finalGen_variantVsCurrent": {
                "overall": _summarise_pairs(fg_pairs, seat_key="b_seat"),
                "byMap": {
                    m: _summarise_pairs([p for p in fg_pairs if p[0]["meta"]["terrain"] == m], seat_key="b_seat")
                    for m in OBJECTIVE_MIXES
                },
            },
            "champion_variantVsCurrent": {
                "overall": _summarise_pairs(ch_pairs, seat_key="b_seat"),
                "byMap": {
                    m: _summarise_pairs([p for p in ch_pairs if p[0]["meta"]["terrain"] == m], seat_key="b_seat")
                    for m in OBJECTIVE_MIXES
                },
            },
            "top3_variantVsCurrent": {
                "overall": _summarise_pairs(t3_pairs, seat_key="b_seat"),
            },
            "anchors": {
                "currentChampVsHuman": _summarise_pairs(ac_pairs, seat_key="c_seat"),
                "variantChampVsHuman": _summarise_pairs(av_pairs, seat_key="c_seat"),
            },
        }
        health[rs_key] = _game_health_from_pairs(by_rs[rs_key], kill_vp=rspec.engine.kill_vp)

    # Adaptation / Specialization Index: how much better Variant-evolved squads perform
    # under Variant rules relative to how they perform under Current rules.
    fg_cur = matrix["current"]["finalGen_variantVsCurrent"]["overall"]
    fg_var = matrix["variant"]["finalGen_variantVsCurrent"]["overall"]
    ch_cur = matrix["current"]["champion_variantVsCurrent"]["overall"]
    ch_var = matrix["variant"]["champion_variantVsCurrent"]["overall"]
    t3_cur = matrix["current"]["top3_variantVsCurrent"]["overall"]
    t3_var = matrix["variant"]["top3_variantVsCurrent"]["overall"]

    specialization = {
        "finalGenScoreRateDelta": round(fg_var["scoreRate"] - fg_cur["scoreRate"], 4),
        "finalGenVpMarginDelta": round(fg_var["vpMargin"] - fg_cur["vpMargin"], 3),
        "championScoreRateDelta": round(ch_var["scoreRate"] - ch_cur["scoreRate"], 4),
        "championVpMarginDelta": round(ch_var["vpMargin"] - ch_cur["vpMargin"], 3),
        "top3ScoreRateDelta": round(t3_var["scoreRate"] - t3_cur["scoreRate"], 4),
        "top3VpMarginDelta": round(t3_var["vpMargin"] - t3_cur["vpMargin"], 3),
    }

    prof_cur = _meta_profile(current_report, baseline_ruleset)
    prof_var = _meta_profile(variant_report, variant_ruleset)

    # Compute exact frame & card group shifts (Variant - Current).
    all_frames = sorted(set(prof_cur["frameCountsLast20TopSquad"]) | set(prof_var["frameCountsLast20TopSquad"])
                        | set(prof_cur["frameCountsPop"]) | set(prof_var["frameCountsPop"]))
    cur_pop_total = max(1, sum(prof_cur["frameCountsPop"].values()))
    var_pop_total = max(1, sum(prof_var["frameCountsPop"].values()))
    frame_shifts = []
    for fn in all_frames:
        c_share = prof_cur["frameCountsPop"].get(fn, 0) / cur_pop_total
        v_share = prof_var["frameCountsPop"].get(fn, 0) / var_pop_total
        frame_shifts.append({
            "frame": fn,
            "currentPopCount": prof_cur["frameCountsPop"].get(fn, 0),
            "variantPopCount": prof_var["frameCountsPop"].get(fn, 0),
            "currentPopShare": round(c_share, 4),
            "variantPopShare": round(v_share, 4),
            "popShareDelta": round(v_share - c_share, 4),
            "currentLast20Top": prof_cur["frameCountsLast20TopSquad"].get(fn, 0),
            "variantLast20Top": prof_var["frameCountsLast20TopSquad"].get(fn, 0),
        })
    frame_shifts.sort(key=lambda r: abs(r["popShareDelta"]), reverse=True)

    all_groups = sorted(set(prof_cur["top4GroupRates"]) | set(prof_var["top4GroupRates"]))
    group_shifts = []
    for g in all_groups:
        c_r = prof_cur["top4GroupRates"].get(g, 0.0)
        v_r = prof_var["top4GroupRates"].get(g, 0.0)
        group_shifts.append({
            "group": g,
            "currentTop4PerUnit": round(c_r, 3),
            "variantTop4PerUnit": round(v_r, 3),
            "delta": round(v_r - c_r, 3),
        })
    group_shifts.sort(key=lambda r: abs(r["delta"]), reverse=True)

    elapsed = round(time.perf_counter() - t0, 2)
    log(f"[A/B] Evaluation finished ({len(tasks)} games) in {elapsed:.1f}s.")
    return {
        "schema": "netframe.ab-report/1",
        "elapsedSeconds": elapsed,
        "evalConfig": {
            "evalSearchWidth": eval_search_width,
            "framesPerSide": frames_per_side,
            "finalGenGamesPerPair": final_gen_games_per_pair,
            "championH2hGames": champion_h2h_games,
            "top3Reps": top3_reps,
            "anchorEvalGames": anchor_eval_games,
            "totalEvalGames": len(tasks),
            "seed": seed,
        },
        "rulesets": {
            "current": baseline_ruleset.to_dict(),
            "variant": variant_ruleset.to_dict(),
        },
        "crossRulesetMatrix": matrix,
        "specializationIndex": specialization,
        "gameHealth": health,
        "metaProfiles": {
            "current": prof_cur,
            "variant": prof_var,
        },
        "shifts": {
            "frames": frame_shifts,
            "cardGroupsTop4": group_shifts,
        },
    }


def format_markdown_report(ab_report: Mapping[str, Any]) -> str:
    """Render a concise GitHub-Markdown summary of an A/B ruleset report."""
    rs_cur = ab_report["rulesets"]["current"]
    rs_var = ab_report["rulesets"]["variant"]
    mat = ab_report["crossRulesetMatrix"]
    spec = ab_report["specializationIndex"]
    hlth = ab_report["gameHealth"]
    prof_c = ab_report["metaProfiles"]["current"]
    prof_v = ab_report["metaProfiles"]["variant"]

    def _fmt_cell(st: Mapping[str, Any]) -> str:
        return f"{st['scoreRate']:.1%} ({st['vpMargin']:+.2f} VP, {st['record']})"

    lines = [
        f"# Ruleset A/B Report: `{rs_cur['name']}` vs `{rs_var['name']}`",
        "",
    ]
    if rs_var.get("description"):
        lines.extend([f"> {rs_var['description']}", ""])

    lines.extend([
        "## 1. 2×2 Cross-Ruleset Matrix (`Variant` perspective vs `Current`)",
        "",
        "| Matchup | Under `current` rules | Under `variant` rules | Adaptation Delta (Var − Cur) |",
        "|---|---|---|---|",
        f"| **Final Gen vs Final Gen** | {_fmt_cell(mat['current']['finalGen_variantVsCurrent']['overall'])} | {_fmt_cell(mat['variant']['finalGen_variantVsCurrent']['overall'])} | {spec['finalGenScoreRateDelta']:+.1%} ({spec['finalGenVpMarginDelta']:+.2f} VP) |",
        f"| **Top-3 vs Top-3** | {_fmt_cell(mat['current']['top3_variantVsCurrent']['overall'])} | {_fmt_cell(mat['variant']['top3_variantVsCurrent']['overall'])} | {spec['top3ScoreRateDelta']:+.1%} ({spec['top3VpMarginDelta']:+.2f} VP) |",
        f"| **Champion vs Champion** | {_fmt_cell(mat['current']['champion_variantVsCurrent']['overall'])} | {_fmt_cell(mat['variant']['champion_variantVsCurrent']['overall'])} | {spec['championScoreRateDelta']:+.1%} ({spec['championVpMarginDelta']:+.2f} VP) |",
        f"| **Current Champ vs Human Anchors** | {_fmt_cell(mat['current']['anchors']['currentChampVsHuman'])} | {_fmt_cell(mat['variant']['anchors']['currentChampVsHuman'])} | — |",
        f"| **Variant Champ vs Human Anchors** | {_fmt_cell(mat['current']['anchors']['variantChampVsHuman'])} | {_fmt_cell(mat['variant']['anchors']['variantChampVsHuman'])} | — |",
        "",
        "## 2. Game Health Comparison",
        "",
        "| Metric | Under `current` | Under `variant` | Delta |",
        "|---|---:|---:|---:|",
    ])
    hc, hv = hlth["current"], hlth["variant"]
    for label, key, fmt in (
        ("Avg Total VP / game", "avgTotalVpPerGame", ".2f"),
        ("Avg Kills / game", "avgKillsPerGame", ".2f"),
        ("Avg Kill VP / game", "avgKillVpPerGame", ".2f"),
        ("Avg Obj VP / game", "avgObjVpPerGame", ".2f"),
        ("Kill VP Share", "killVpShare", ".1%"),
        ("Avg Total Survivors", "avgSurvivorsTotal", ".2f"),
        ("Draw Rate", "drawRate", ".1%"),
        ("Avg Turns", "avgTurns", ".2f"),
    ):
        vc, vv = hc.get(key, 0.0), hv.get(key, 0.0)
        lines.append(f"| {label} | {format(vc, fmt)} | {format(vv, fmt)} | {format(vv - vc, '+' + fmt)} |")

    lines.extend([
        "",
        "## 3. Meta Diversity & Policy Shifts",
        "",
        f"- **Current Champion**: `{prof_c['championFrames']}` (`team={prof_c['championTeamParams']}`)",
        f"- **Variant Champion**: `{prof_v['championFrames']}` (`team={prof_v['championTeamParams']}`)",
        f"- **Frame Diversity (Final Pop Entropy)**: `{prof_c['frameEntropyPop']:.3f}` ({prof_c['frameEntropyPopNorm']:.1%}) → `{prof_v['frameEntropyPop']:.3f}` ({prof_v['frameEntropyPopNorm']:.1%})",
        f"- **Frame Diversity (Last-20 #1 Squad Entropy)**: `{prof_c['frameEntropyLast20']:.3f}` ({prof_c['frameEntropyLast20Norm']:.1%}) → `{prof_v['frameEntropyLast20']:.3f}` ({prof_v['frameEntropyLast20Norm']:.1%})",
        f"- **Top-4 Team Policy Means**: `{prof_c['top4TeamParamMeans']}` → `{prof_v['top4TeamParamMeans']}`",
        f"- **Top-4 Unit Policy Means**: `{prof_c['top4UnitParamMeans']}` → `{prof_v['top4UnitParamMeans']}`",
        "",
        "### Largest Frame Share Shifts (Final Population)",
        "",
        "| Frame | Current Pop | Variant Pop | Share Delta | Last-20 #1 (Cur → Var) |",
        "|---|---:|---:|---:|---:|",
    ])
    for row in ab_report["shifts"]["frames"][:12]:
        lines.append(
            f"| {row['frame']} | {row['currentPopCount']} ({row['currentPopShare']:.1%}) | "
            f"{row['variantPopCount']} ({row['variantPopShare']:.1%}) | {row['popShareDelta']:+.1%} | "
            f"{row['currentLast20Top']} → {row['variantLast20Top']} |"
        )

    lines.extend([
        "",
        "### Largest Card / Weapon Group Shifts (Top-4 Squads, copies/unit)",
        "",
        "| Group | Current | Variant | Delta |",
        "|---|---:|---:|---:|",
    ])
    for row in ab_report["shifts"]["cardGroupsTop4"][:12]:
        lines.append(
            f"| {row['group']} | {row['currentTop4PerUnit']:.2f} | "
            f"{row['variantTop4PerUnit']:.2f} | {row['delta']:+.2f} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_ab_test(
    variant_ruleset: RulesetSpec | Mapping[str, Any] | str | Path,
    *,
    baseline_ruleset: Optional[RulesetSpec | Mapping[str, Any] | str | Path] = None,
    generations: int = 50,
    pop_size: int = 12,
    frames_per_side: int = 4,
    cycle_gens: int = 1,
    elites: int = 4,
    replace_per_gen: int = 4,
    anchor_games_per_anchor: int = 4,
    anchor_games_per_squad: Optional[int] = None,
    anchor_weight: float = 0.6,
    search_width: int = 20,
    eval_search_width: int = 48,
    final_gen_games_per_pair: int = 1,
    champion_h2h_games: int = 48,
    top3_reps: int = 4,
    anchor_eval_games: int = 48,
    validate_games: int = 24,
    workers: int = 12,
    seed: int = 5000,
    resume_from: Optional[str | Path] = None,
    out_dir: Optional[str | Path] = None,
    quiet: bool = False,
) -> dict[str, Any]:
    """Run paired GA evolution under `current` and `variant` from the same seed, then cross-evaluate."""
    t_total = time.perf_counter()
    rs_cur = load_ruleset(baseline_ruleset)
    rs_var = load_ruleset(variant_ruleset)
    target_dir = Path(out_dir) if out_dir is not None else (
        DEFAULT_AB_DIR / f"{_slug(rs_var.name)}_f{frames_per_side}_g{generations}_s{seed}"
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "ruleset_current.json").write_text(
        json.dumps(rs_cur.to_dict(), indent=2) + "\n", encoding="utf-8"
    )
    (target_dir / "ruleset_variant.json").write_text(
        json.dumps(rs_var.to_dict(), indent=2) + "\n", encoding="utf-8"
    )

    def log(msg: str) -> None:
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    cur_path = target_dir / "ga_current.json"
    var_path = target_dir / "ga_variant.json"

    log(f"[A/B] === Phase 1/3: Evolving baseline ruleset '{rs_cur.name}' ({generations} gens, seed={seed}) ===")
    cur_report = ga.run_ga(
        generations=generations,
        pop_size=pop_size,
        frames_per_side=frames_per_side,
        cycle_gens=cycle_gens,
        elites=elites,
        replace_per_gen=replace_per_gen,
        anchor_games_per_anchor=anchor_games_per_anchor,
        anchor_games_per_squad=anchor_games_per_squad,
        anchor_weight=anchor_weight,
        search_width=search_width,
        workers=workers,
        seed=seed,
        ruleset=rs_cur,
        resume_from=resume_from,
        results_out=cur_path,
        save_outputs=False,
        validate_games=validate_games,
        quiet=quiet,
    )

    log(f"[A/B] === Phase 2/3: Evolving variant ruleset '{rs_var.name}' ({generations} gens, seed={seed}) ===")
    var_report = ga.run_ga(
        generations=generations,
        pop_size=pop_size,
        frames_per_side=frames_per_side,
        cycle_gens=cycle_gens,
        elites=elites,
        replace_per_gen=replace_per_gen,
        anchor_games_per_anchor=anchor_games_per_anchor,
        anchor_games_per_squad=anchor_games_per_squad,
        anchor_weight=anchor_weight,
        search_width=search_width,
        workers=workers,
        seed=seed,
        ruleset=rs_var,
        resume_from=resume_from,
        results_out=var_path,
        save_outputs=False,
        validate_games=validate_games,
        quiet=quiet,
    )

    log("[A/B] === Phase 3/3: Running 2x2 cross-ruleset evaluation (Final Gen + Top Performers) ===")
    ab_report = evaluate_ab_runs(
        cur_report,
        var_report,
        baseline_ruleset=rs_cur,
        variant_ruleset=rs_var,
        eval_search_width=eval_search_width,
        final_gen_games_per_pair=final_gen_games_per_pair,
        champion_h2h_games=champion_h2h_games,
        top3_reps=top3_reps,
        anchor_eval_games=anchor_eval_games,
        workers=workers,
        seed=seed,
        quiet=quiet,
    )
    ab_report["outDir"] = str(target_dir)
    ab_report["totalElapsedSeconds"] = round(time.perf_counter() - t_total, 2)

    (target_dir / "ab_report.json").write_text(
        json.dumps(ab_report, indent=2) + "\n", encoding="utf-8"
    )
    (target_dir / "ab_report.md").write_text(
        format_markdown_report(ab_report), encoding="utf-8"
    )
    log(f"[A/B] Complete! Wrote {target_dir / 'ab_report.json'} and {target_dir / 'ab_report.md'}")
    return ab_report


def compare_existing(
    out_dir: str | Path,
    *,
    eval_search_width: int = 48,
    final_gen_games_per_pair: int = 1,
    champion_h2h_games: int = 48,
    top3_reps: int = 4,
    anchor_eval_games: int = 48,
    workers: int = 12,
    seed: int = 5000,
    quiet: bool = False,
) -> dict[str, Any]:
    """Re-run cross-ruleset evaluation and report generation on a finished A/B directory."""
    d = Path(out_dir)
    cur_report = json.loads((d / "ga_current.json").read_text(encoding="utf-8"))
    var_report = json.loads((d / "ga_variant.json").read_text(encoding="utf-8"))
    rs_cur = load_ruleset(d / "ruleset_current.json") if (d / "ruleset_current.json").is_file() else load_ruleset(
        (cur_report.get("config") or {}).get("ruleset")
    )
    rs_var = load_ruleset(d / "ruleset_variant.json") if (d / "ruleset_variant.json").is_file() else load_ruleset(
        (var_report.get("config") or {}).get("ruleset")
    )
    ab_report = evaluate_ab_runs(
        cur_report,
        var_report,
        baseline_ruleset=rs_cur,
        variant_ruleset=rs_var,
        eval_search_width=eval_search_width,
        final_gen_games_per_pair=final_gen_games_per_pair,
        champion_h2h_games=champion_h2h_games,
        top3_reps=top3_reps,
        anchor_eval_games=anchor_eval_games,
        workers=workers,
        seed=seed,
        quiet=quiet,
    )
    ab_report["outDir"] = str(d)
    (d / "ab_report.json").write_text(json.dumps(ab_report, indent=2) + "\n", encoding="utf-8")
    (d / "ab_report.md").write_text(format_markdown_report(ab_report), encoding="utf-8")
    return ab_report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m playtest.ai.ab_test",
        description="A/B test ruleset or balance changes via paired 50-gen GA runs + 2x2 cross-ruleset evaluation.",
    )
    p.add_argument("--ruleset", default=None, help="path (or name in playtest/ai/rulesets/) of candidate variant ruleset JSON")
    p.add_argument("--baseline-ruleset", default=None, help="optional baseline ruleset JSON (default: current shipped rules)")
    p.add_argument("--compare-only", default=None, help="re-run only the 2x2 evaluation on an existing A/B output directory")
    p.add_argument("--out-dir", default=None, help="directory to store ga_current.json, ga_variant.json, and ab_report.*")
    p.add_argument("--generations", type=int, default=50, help="generations per ruleset (default 50)")
    p.add_argument("--pop-size", type=int, default=12)
    p.add_argument("--frames", type=int, default=4, help="frames per side (4 or 3)")
    p.add_argument("--cycle-gens", type=int, default=1)
    p.add_argument("--elites", type=int, default=4)
    p.add_argument("--replace", type=int, default=4)
    p.add_argument("--anchor-games-per-anchor", type=int, default=4)
    p.add_argument("--anchor-games", type=int, default=None)
    p.add_argument("--anchor-weight", type=float, default=0.6)
    p.add_argument("--search-width", type=int, default=20, help="search_width during GA evolution")
    p.add_argument("--eval-sw", type=int, default=48, help="search_width during 2x2 cross-ruleset evaluation")
    p.add_argument("--final-gen-reps", type=int, default=1, help="games per (popA[i], popB[j]) pair per ruleset")
    p.add_argument("--champ-games", type=int, default=48, help="Champion A vs Champion B games per ruleset")
    p.add_argument("--top3-reps", type=int, default=4, help="games per (top3A[i], top3B[j]) pair per ruleset")
    p.add_argument("--anchor-eval-games", type=int, default=48, help="anchor benchmark games per champion per ruleset")
    p.add_argument("--validate-games", type=int, default=24)
    p.add_argument("--resume-from", default=None, help="optional shared starting ga_results.json for both runs")
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 2))
    p.add_argument("--seed", type=int, default=5000)
    p.add_argument("--quiet", action="store_true")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.compare_only:
        report = compare_existing(
            args.compare_only,
            eval_search_width=args.eval_sw,
            final_gen_games_per_pair=args.final_gen_reps,
            champion_h2h_games=args.champ_games,
            top3_reps=args.top3_reps,
            anchor_eval_games=args.anchor_eval_games,
            workers=args.workers,
            seed=args.seed,
            quiet=args.quiet,
        )
    else:
        if not args.ruleset:
            raise SystemExit("error: --ruleset is required unless --compare-only is given")
        report = run_ab_test(
            args.ruleset,
            baseline_ruleset=args.baseline_ruleset,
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
            eval_search_width=args.eval_sw,
            final_gen_games_per_pair=args.final_gen_reps,
            champion_h2h_games=args.champ_games,
            top3_reps=args.top3_reps,
            anchor_eval_games=args.anchor_eval_games,
            validate_games=args.validate_games,
            workers=args.workers,
            seed=args.seed,
            resume_from=args.resume_from,
            out_dir=args.out_dir,
            quiet=args.quiet,
        )
    print(format_markdown_report(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

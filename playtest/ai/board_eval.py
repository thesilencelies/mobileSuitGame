"""Configurable multi-feature board-state evaluator for Monte Carlo AI.

Computes a bounded state-quality estimate in ``[-1.0, +1.0]`` from a
``Snapshot`` (real or simulated by ``playtest.ai.sim``) using a selectable
subset of tactical features (``active_features``) so genetic meta-training
can permute which features are active and tune their weights.

Strictly isolated: imports only stdlib, ``..engine.hazards``, ``..engine.types``,
and sibling ``.view`` / ``.scoring`` modules.
"""

from __future__ import annotations

import math
from typing import Iterable, Mapping, Optional, Sequence

from ..engine.hazards import hazard_for
from ..engine.types import Pos, TURNS_PER_GAME, ZONES
from . import scoring as S
from .view import Catalogue, FrameView, ObjectiveView, Snapshot

EVAL_WEIGHT_MIN = 0.0
EVAL_WEIGHT_MAX = 4.0

#: Core tactical features always enabled by default.
DEFAULT_FEATURE_NAMES: tuple[str, ...] = (
    "vp_diff",
    "projected_obj_vp_diff",
    "alive_frames_diff",
    "total_armor_diff",
    "stripped_frames_diff",
    "critical_zone_diff",
    "control_obj_occupancy_diff",
    "control_obj_proximity_diff",
    "siege_token_hp_diff",
    "carrier_progress_diff",
    "drone_count_diff",
    "card_economy_diff",
    "block_coverage_diff",
    "elevation_advantage_diff",
    "threat_projection_diff",
    "focus_convergence_diff",
)

#: Extended tactical features available for GA subset permutation.
EXTENDED_FEATURE_NAMES: tuple[str, ...] = (
    "drone_threat_diff",
    "initiative_tempo_diff",
    "los_safety_diff",
    "hazard_exposure_diff",
    "status_advantage_diff",
    "melee_contact_diff",
    "ranged_standoff_diff",
    "objective_spread_diff",
    "late_turn_vp_urgency_diff",
    "kill_conversion_potential_diff",
    "super_block_pressure_diff",
    "elevation_zone_match_diff",
    "action_reach_reliability_diff",
    "early_tempo_investment_diff",
    "siege_defense_pressure_diff",
    "zone_wear_asymmetry_diff",
    "recurring_objective_lock_diff",
    "endgame_lead_conversion_diff",
    "bounty_and_carrier_threat_diff",
    "reload_and_ammo_efficiency_diff",
    "multi_angle_overwhelm_diff",
    "unresolved_offense_integrity_diff",
    "ranged_sightline_coverage_diff",
)

ALL_FEATURE_NAMES: tuple[str, ...] = DEFAULT_FEATURE_NAMES + EXTENDED_FEATURE_NAMES

#: Features that are always kept active during GA feature-subset mutation so
#: Monte Carlo never becomes blind to VP, kills, or objective scoring.
ESSENTIAL_FEATURES: frozenset[str] = frozenset({
    "vp_diff",
    "projected_obj_vp_diff",
    "alive_frames_diff",
    "total_armor_diff",
    "stripped_frames_diff",
    "control_obj_occupancy_diff",
    "control_obj_proximity_diff",
    "siege_token_hp_diff",
    "carrier_progress_diff",
    "card_economy_diff",
})

#: Default weights grounded in the 23 human playtest logs (where objectives
#: drove 122 of 167 VP and kills + survival drove the remaining 45 VP).
DEFAULT_BOARD_EVAL_WEIGHTS: dict[str, float] = {
    "vp_diff": 2.40,
    "projected_obj_vp_diff": 2.05,
    "alive_frames_diff": 1.95,
    "total_armor_diff": 0.45,
    "stripped_frames_diff": 0.85,
    "critical_zone_diff": 0.55,
    "control_obj_occupancy_diff": 1.85,
    "control_obj_proximity_diff": 0.70,
    "siege_token_hp_diff": 0.90,
    "carrier_progress_diff": 1.15,
    "drone_count_diff": 0.55,
    "card_economy_diff": 0.45,
    "block_coverage_diff": 0.40,
    "elevation_advantage_diff": 0.35,
    "threat_projection_diff": 0.65,
    "focus_convergence_diff": 0.55,
    # Extended features
    "drone_threat_diff": 0.45,
    "initiative_tempo_diff": 0.35,
    "los_safety_diff": 0.40,
    "hazard_exposure_diff": 0.50,
    "status_advantage_diff": 0.35,
    "melee_contact_diff": 0.35,
    "ranged_standoff_diff": 0.30,
    "objective_spread_diff": 0.40,
    "late_turn_vp_urgency_diff": 0.85,
    "kill_conversion_potential_diff": 0.75,
    "super_block_pressure_diff": 0.65,
    "elevation_zone_match_diff": 0.55,
    "action_reach_reliability_diff": 0.65,
    "early_tempo_investment_diff": 0.70,
    "siege_defense_pressure_diff": 0.75,
    "zone_wear_asymmetry_diff": 0.85,
    "recurring_objective_lock_diff": 0.85,
    "endgame_lead_conversion_diff": 0.80,
    "bounty_and_carrier_threat_diff": 0.90,
    "reload_and_ammo_efficiency_diff": 0.70,
    "multi_angle_overwhelm_diff": 0.75,
    "unresolved_offense_integrity_diff": 0.75,
    "ranged_sightline_coverage_diff": 0.65,
}


def _objective_anchor_tiles(obj: ObjectiveView) -> tuple[Pos, ...]:
    return obj.tiles if obj.tiles else obj.card_tiles


def _min_dist_to_tiles(pos: Optional[Pos], tiles: Sequence[Pos], snap: Snapshot) -> int:
    if pos is None or not tiles:
        return 99
    return min(snap.distance(pos, t) for t in tiles)


def extract_board_features(
    snap: Snapshot,
    seat: int,
    catalogue: Optional[Catalogue] = None,
) -> dict[str, float]:
    """Extract all 26 normalized tactical features from ``seat``'s perspective."""
    opp = 1 - seat
    mine = [f for f in snap.frames.values() if f.seat == seat and f.alive]
    enemies = [f for f in snap.frames.values() if f.seat != seat and f.alive]

    my_vp = float(snap.vp.get(str(seat), snap.vp.get(seat, 0)) or 0)
    opp_vp = float(snap.vp.get(str(opp), snap.vp.get(opp, 0)) or 0)
    vp_diff = (my_vp - opp_vp) / 3.0

    turn = max(1, min(TURNS_PER_GAME + 1, int(snap.turn)))
    late_factor = min(1.5, max(0.3, (turn / float(TURNS_PER_GAME)) ** 1.4))

    # Alive frames & armor health
    alive_frames_diff = float(len(mine) - len(enemies))
    my_armor = sum(f.total_remaining + f.shields for f in mine)
    opp_armor = sum(f.total_remaining + f.shields for f in enemies)
    total_armor_diff = (my_armor - opp_armor) / 6.0

    my_stripped = sum(1 for f in mine if any(f.is_stripped(z) for z in ZONES))
    opp_stripped = sum(1 for f in enemies if any(f.is_stripped(z) for z in ZONES))
    stripped_frames_diff = float(opp_stripped - my_stripped)

    my_crit = sum(
        1 for f in mine for z in ZONES if f.is_stripped(z) or f.remaining(z) <= 1
    )
    opp_crit = sum(
        1 for f in enemies for z in ZONES if f.is_stripped(z) or f.remaining(z) <= 1
    )
    critical_zone_diff = (opp_crit - my_crit) / 2.0

    # Objectives: occupancy, projected VP, proximity, siege tokens, carriers
    proj_my_vp = 0.0
    proj_opp_vp = 0.0
    occ_my = 0.0
    occ_opp = 0.0
    prox_my = 0.0
    prox_opp = 0.0
    siege_score = 0.0
    carrier_score = 0.0
    my_obj_claimed: set[int] = set()
    opp_obj_claimed: set[int] = set()

    for idx, obj in enumerate(snap.objectives):
        if obj.settled:
            continue
        val_me = float(obj.value_for(seat))
        val_opp = float(obj.value_for(opp))

        # Tally / current scorer
        if obj.scorer == seat:
            proj_my_vp += val_me
        elif obj.scorer == opp:
            proj_opp_vp += val_opp
        if obj.tally:
            t_me = float(obj.tally.get(seat, 0))
            t_opp = float(obj.tally.get(opp, 0))
            proj_my_vp += 0.25 * t_me
            proj_opp_vp += 0.25 * t_opp

        # Objective tokens (siege / destroyable or carriable)
        obj_tokens = [t for t in snap.tokens_for(obj) if t.alive]
        if obj_tokens:
            for tok in obj_tokens:
                if tok.max_hp > 0:
                    hp_frac = max(0.0, min(1.0, tok.hp / float(tok.max_hp)))
                    # Creator/owner defends token; the other side wants it destroyed.
                    # (Riverside/Car Park tokens belong to the enemy, so the
                    # objective's owner is the side hunting them.)
                    tok_defended_by_me = (
                        (tok.owner == seat) if tok.owner is not None else (obj.owner == seat)
                    )
                    if tok_defended_by_me:
                        siege_score += val_me * 0.35 * hp_frac
                    else:
                        siege_score += val_me * 0.45 * (1.0 - hp_frac)
                    if tok.pos is not None:
                        if not tok_defended_by_me and mine:
                            d_me = min((snap.distance(f.pos, tok.pos) for f in mine if f.pos is not None), default=99)
                            if d_me < 99:
                                prox_my += (val_me * 0.25) / (1.0 + 0.45 * d_me)
                        elif tok_defended_by_me and enemies:
                            d_op = min((snap.distance(f.pos, tok.pos) for f in enemies if f.pos is not None), default=99)
                            if d_op < 99:
                                prox_opp += (val_opp * 0.25) / (1.0 + 0.45 * d_op)
                if tok.carrier:
                    cf = snap.frame(tok.carrier)
                    if cf and cf.alive:
                        if cf.seat == seat:
                            carrier_score += 0.7 * val_me
                        else:
                            carrier_score -= 0.7 * val_opp

        if obj.carrier:
            cf = snap.frame(obj.carrier)
            if cf and cf.alive and cf.pos is not None:
                anchors = _objective_anchor_tiles(obj)
                d_goal = _min_dist_to_tiles(cf.pos, anchors, snap) if anchors else 6
                prog = 1.0 / (1.0 + 0.25 * d_goal)
                if cf.seat == seat:
                    carrier_score += val_me * (0.5 + 0.6 * prog)
                else:
                    carrier_score -= val_opp * (0.5 + 0.6 * prog)

        # Only count ground occupancy/proximity for pure control objectives
        # (never treat a siege-token or bomb-delivery card_tiles patch as control ground).
        if obj_tokens or obj.carrier:
            continue
        anchors = obj.tiles if obj.tiles else obj.card_tiles
        if not anchors:
            continue
        anchor_set = set(anchors)
        me_on = sum(1 for f in mine if f.pos in anchor_set)
        opp_on = sum(1 for f in enemies if f.pos in anchor_set)
        if me_on > opp_on:
            occ_my += val_me
            proj_my_vp += val_me * 0.55
            my_obj_claimed.add(idx)
        elif opp_on > me_on:
            occ_opp += val_opp
            proj_opp_vp += val_opp * 0.55
            opp_obj_claimed.add(idx)
        elif me_on > 0 and me_on == opp_on:
            # Contested: half credit toward denying opponent
            occ_my += 0.2 * val_me
            occ_opp += 0.2 * val_opp

        # Proximity gradient (best frame per side)
        if mine:
            best_d_me = min(_min_dist_to_tiles(f.pos, anchors, snap) for f in mine)
            if best_d_me < 99:
                prox_my += (val_me * 0.45) / (1.0 + 0.45 * best_d_me)
                if best_d_me <= 2:
                    my_obj_claimed.add(idx)
        if enemies:
            best_d_op = min(_min_dist_to_tiles(f.pos, anchors, snap) for f in enemies)
            if best_d_op < 99:
                prox_opp += (val_opp * 0.45) / (1.0 + 0.45 * best_d_op)
                if best_d_op <= 2:
                    opp_obj_claimed.add(idx)

    projected_obj_vp_diff = (proj_my_vp - proj_opp_vp) / 3.0
    control_obj_occupancy_diff = (occ_my - occ_opp) / 3.0
    control_obj_proximity_diff = (prox_my - prox_opp) / 2.5
    objective_spread_diff = float(len(my_obj_claimed) - len(opp_obj_claimed)) / 2.0

    # Drones
    my_drones = [t for t in snap.tokens if t.alive and t.kind == "drone" and t.owner == seat]
    opp_drones = [t for t in snap.tokens if t.alive and t.kind == "drone" and t.owner == opp]
    drone_count_diff = float(len(my_drones) - len(opp_drones))
    my_drone_threat = 0.0
    for d in my_drones:
        if d.pos and enemies:
            md = min((snap.distance(d.pos, e.pos) for e in enemies if e.pos is not None), default=99)
            if md < 99:
                my_drone_threat += 1.0 / (1.0 + 0.3 * md)
    opp_drone_threat = 0.0
    for d in opp_drones:
        if d.pos and mine:
            md = min((snap.distance(d.pos, m.pos) for m in mine if m.pos is not None), default=99)
            if md < 99:
                opp_drone_threat += 1.0 / (1.0 + 0.3 * md)
    drone_threat_diff = my_drone_threat - opp_drone_threat

    # Card economy, block coverage, initiative tempo, statuses, elevation, hazards
    my_econ = 0.0
    opp_econ = 0.0
    my_blocks = 0.0
    opp_blocks = 0.0
    my_init = 0.0
    opp_init = 0.0
    my_elev = 0.0
    opp_elev = 0.0
    my_haz = 0.0
    opp_haz = 0.0
    my_stat = 0.0
    opp_stat = 0.0

    def _accumulate_side(frames: list[FrameView]) -> tuple[float, float, float, float, float, float]:
        econ = blk = ini = elv = haz = st_val = 0.0
        for f in frames:
            active_refs = f.committed + f.on_field
            econ += len(f.aside) * 0.55 + len(f.committed) * 0.35 + len(f.hand) * 0.05
            blk += len(active_refs) * 0.55
            if catalogue is not None:
                for ref in active_refs:
                    if ref.key:
                        c = catalogue.get(ref.key)
                        if c is not None:
                            blk += 0.25 * sum(min(2, v) for v in c.blocks.values())
                            ini += 0.08 * c.init
                            if c.key in S.ACTION_ECONOMY:
                                econ += S.ACTION_ECONOMY[c.key]
                            if c.summons:
                                econ += 0.7
            if f.pos is not None:
                elv += float(snap.elevation(f.pos))
                tile = snap.tile(f.pos)
                if tile is not None and hazard_for(tile) is not None:
                    haz += 1.0
            for sk, sv in (f.statuses or {}).items():
                low_s = sk.lower()
                if low_s == "_whiffs":
                    econ -= 1.35 * int(sv or 0)
                    continue
                if low_s == "_econ_played":
                    econ += 0.95 * int(sv or 0)
                    continue
                if low_s == "_utility_played":
                    econ += 0.65 * int(sv or 0)
                    continue
                if low_s in ("hyper", "shield", "evasion", "stealth", "cloak", "boost"):
                    st_val += 0.5 * max(1, int(sv or 1))
                else:
                    st_val -= 0.45 * max(1, int(sv or 1))
        return econ, blk, ini, elv, haz, st_val

    my_econ, my_blocks, my_init, my_elev, my_haz, my_stat = _accumulate_side(mine)
    opp_econ, opp_blocks, opp_init, opp_elev, opp_haz, opp_stat = _accumulate_side(enemies)

    card_economy_diff = (my_econ - opp_econ) / 3.0
    block_coverage_diff = (my_blocks - opp_blocks) / 3.0
    initiative_tempo_diff = (my_init - opp_init) / 2.0
    elevation_advantage_diff = (my_elev - opp_elev) / 3.0
    hazard_exposure_diff = opp_haz - my_haz
    status_advantage_diff = (my_stat - opp_stat) / 2.0

    # Spatial combat features: threat projection, focus convergence, LoS safety,
    # melee contact, ranged standoff, kill conversion potential.
    my_threat = 0.0
    opp_threat = 0.0
    my_melee_contact = 0.0
    opp_melee_contact = 0.0
    my_standoff = 0.0
    opp_standoff = 0.0
    my_los_exposed = 0.0
    opp_los_exposed = 0.0
    enemy_threateners: dict[str, int] = {e.id: 0 for e in enemies}
    ally_threateners: dict[str, int] = {m.id: 0 for m in mine}
    my_kill_conv = 0.0
    opp_kill_conv = 0.0

    board = snap.board
    occupied = snap.occupied()

    def _frame_max_range(f: FrameView) -> int:
        best = 1
        if catalogue is not None:
            for ref in f.committed + f.on_field:
                if ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and c.max_range > best:
                        best = c.max_range
            for _, k in f.hand:
                c = catalogue.get(k)
                if c is not None and c.max_range > best:
                    best = c.max_range
        if f.name in S.RANGE_BONUS_FRAMES and best > 1:
            best += S.RANGE_BONUS_FRAMES[f.name]
        if f.name in S.NO_RANGED_FRAMES:
            best = min(best, 2)
        return best

    my_ranges = {m.id: _frame_max_range(m) for m in mine}
    opp_ranges = {e.id: max(4, _frame_max_range(e)) if e.name not in S.NO_RANGED_FRAMES else 2 for e in enemies}

    for m in mine:
        if m.pos is None:
            continue
        mr = my_ranges[m.id]
        closest_e = 99
        for e in enemies:
            if e.pos is None:
                continue
            d = snap.distance(m.pos, e.pos)
            if d < closest_e:
                closest_e = d
            if d <= mr:
                has_los = True
                if d > 1 and board is not None:
                    try:
                        has_los = board.has_line_of_sight(
                            m.pos, e.pos, occupied=occupied - {m.pos, e.pos},
                            flying_target=e.flying,
                        )
                    except TypeError:
                        has_los = board.has_line_of_sight(m.pos, e.pos, occupied=occupied - {m.pos, e.pos})
                if has_los:
                    my_threat += 0.6
                    enemy_threateners[e.id] = enemy_threateners.get(e.id, 0) + 1
                    if d <= 2 and mr <= 2:
                        my_melee_contact += 1.0
                    elif d >= 3 and mr >= 4:
                        my_standoff += 0.7
                    if any(e.is_stripped(z) for z in ZONES):
                        my_kill_conv += 1.1
                    elif e.total_remaining <= 4:
                        my_kill_conv += 0.5
        if mr >= 4 and closest_e <= 2:
            my_standoff -= 0.5

    for e in enemies:
        if e.pos is None:
            continue
        er = opp_ranges[e.id]
        closest_m = 99
        for m in mine:
            if m.pos is None:
                continue
            d = snap.distance(e.pos, m.pos)
            if d < closest_m:
                closest_m = d
            if d <= er:
                has_los = True
                if d > 1 and board is not None:
                    try:
                        has_los = board.has_line_of_sight(
                            e.pos, m.pos, occupied=occupied - {e.pos, m.pos},
                            flying_target=m.flying,
                        )
                    except TypeError:
                        has_los = board.has_line_of_sight(e.pos, m.pos, occupied=occupied - {e.pos, m.pos})
                if has_los:
                    opp_threat += 0.6
                    ally_threateners[m.id] = ally_threateners.get(m.id, 0) + 1
                    my_los_exposed += 0.5
                    if d <= 2 and er <= 2:
                        opp_melee_contact += 1.0
                    elif d >= 3 and er >= 4:
                        opp_standoff += 0.7
                    if any(m.is_stripped(z) for z in ZONES):
                        opp_kill_conv += 1.1
                    elif m.total_remaining <= 4:
                        opp_kill_conv += 0.5
        if er >= 4 and closest_m <= 2:
            opp_standoff -= 0.5

    # Focus convergence: extra value when >=2 frames threaten the SAME enemy
    my_focus = sum(max(0, c - 1) * (1.5 if any(snap.frames[eid].is_stripped(z) for z in ZONES) else 1.0)
                   for eid, c in enemy_threateners.items())
    opp_focus = sum(max(0, c - 1) * (1.5 if any(snap.frames[mid].is_stripped(z) for z in ZONES) else 1.0)
                    for mid, c in ally_threateners.items())
    opp_los_exposed = sum(0.5 * c for c in enemy_threateners.values())

    threat_projection_diff = (my_threat - opp_threat) / 2.5
    focus_convergence_diff = (my_focus - opp_focus) / 2.0
    los_safety_diff = (opp_los_exposed - my_los_exposed) / 2.5
    melee_contact_diff = (my_melee_contact - opp_melee_contact) / 2.0
    ranged_standoff_diff = (my_standoff - opp_standoff) / 2.0
    kill_conversion_potential_diff = (my_kill_conv - opp_kill_conv) / 2.0
    late_turn_vp_urgency_diff = late_factor * (vp_diff + 0.75 * projected_obj_vp_diff)

    # New tactical heuristics: super-block pressure, elevation-shifted zone match,
    # and slow-card reach reliability.
    my_sb_press = 0.0
    opp_sb_press = 0.0
    my_elev_match = 0.0
    opp_elev_match = 0.0
    my_reach_rel = 0.0
    opp_reach_rel = 0.0
    if catalogue is not None:
        for m in mine:
            for ref in m.committed + m.on_field:
                if ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and any(int(v or 0) >= 2 for v in c.blocks.values()):
                        my_sb_press += 1.0
            if m.pos is not None and enemies:
                near_e = min((e for e in enemies if e.pos is not None), key=lambda e: snap.distance(m.pos, e.pos), default=None)
                if near_e is not None and near_e.pos is not None:
                    d_ne = snap.distance(m.pos, near_e.pos)
                    de = snap.elevation(m.pos) - snap.elevation(near_e.pos)
                    for ref in m.committed:
                        if ref.resolved or not ref.key:
                            continue
                        c = catalogue.get(ref.key)
                        if c is None or not c.is_attack:
                            continue
                        bud = max(0, m.movement + c.movement)
                        if not c.is_ranged:
                            if d_ne <= max(1, bud):
                                my_reach_rel += 0.5
                            elif c.init <= 4 and c.movement <= -2:
                                my_reach_rel -= 0.7
                            if d_ne <= 2 and de != 0:
                                sh = S.elevation_shift(c.attacks, de)
                                if not sh:
                                    my_elev_match -= 0.6
                                elif any(near_e.is_stripped(z) or near_e.remaining(z) <= dmg for z, dmg in sh.items()):
                                    my_elev_match += 0.8
                                else:
                                    my_elev_match += 0.2
                        else:
                            rng_c = c.max_range + S.RANGE_BONUS_FRAMES.get(m.name, 0)
                            if d_ne <= rng_c + bud:
                                my_reach_rel += 0.4
                            else:
                                my_reach_rel -= 0.5
        for e in enemies:
            for ref in e.committed + e.on_field:
                if ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and any(int(v or 0) >= 2 for v in c.blocks.values()):
                        opp_sb_press += 1.0
            if e.pos is not None and mine:
                near_m = min((m for m in mine if m.pos is not None), key=lambda m: snap.distance(e.pos, m.pos), default=None)
                if near_m is not None and near_m.pos is not None:
                    d_nm = snap.distance(e.pos, near_m.pos)
                    de = snap.elevation(e.pos) - snap.elevation(near_m.pos)
                    for ref in e.committed:
                        if ref.resolved or not ref.key:
                            continue
                        c = catalogue.get(ref.key)
                        if c is None or not c.is_attack:
                            continue
                        bud = max(0, e.movement + c.movement)
                        if not c.is_ranged:
                            if d_nm <= max(1, bud):
                                opp_reach_rel += 0.5
                            elif c.init <= 4 and c.movement <= -2:
                                opp_reach_rel -= 0.7
                            if d_nm <= 2 and de != 0:
                                sh = S.elevation_shift(c.attacks, de)
                                if not sh:
                                    opp_elev_match -= 0.6
                                elif any(near_m.is_stripped(z) or near_m.remaining(z) <= dmg for z, dmg in sh.items()):
                                    opp_elev_match += 0.8
                                else:
                                    opp_elev_match += 0.2
                        else:
                            rng_c = c.max_range + S.RANGE_BONUS_FRAMES.get(e.name, 0)
                            if d_nm <= rng_c + bud:
                                opp_reach_rel += 0.4
                            else:
                                opp_reach_rel -= 0.5

    super_block_pressure_diff = (my_sb_press - opp_sb_press) / 2.0
    elevation_zone_match_diff = (my_elev_match - opp_elev_match) / 2.0
    action_reach_reliability_diff = (my_reach_rel - opp_reach_rel) / 2.5

    # Early-turn tempo investment (pilots/drones/economy weighted by remaining turns)
    rem_mult = max(0.25, (TURNS_PER_GAME - turn + 1) / float(TURNS_PER_GAME))
    my_tempo_inv = float(len(my_drones))
    opp_tempo_inv = float(len(opp_drones))
    if catalogue is not None:
        for m in mine:
            for ref in m.committed + m.on_field:
                if ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and (c.card_type in ("pilot", "drone", "frame") or len(c.initiative) >= 2 or "extra action" in (c.text or "").lower()):
                        my_tempo_inv += 0.65
        for e in enemies:
            for ref in e.committed + e.on_field:
                if ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and (c.card_type in ("pilot", "drone", "frame") or len(c.initiative) >= 2 or "extra action" in (c.text or "").lower()):
                        opp_tempo_inv += 0.65
    early_tempo_investment_diff = rem_mult * (my_tempo_inv - opp_tempo_inv) / 2.5

    # Siege token defense pressure: penalize enemies near our defend tokens,
    # reward our frames threatening enemy siege attackers / tokens.
    siege_def = 0.0
    for obj in snap.objectives:
        if obj.settled:
            continue
        for tok in snap.tokens_for(obj):
            if not tok.alive or tok.max_hp <= 0 or tok.pos is None:
                continue
            tok_mine = (tok.owner == seat) if tok.owner is not None else (obj.owner == seat)
            if tok_mine:
                for e in enemies:
                    if e.pos is not None:
                        d_et = snap.distance(e.pos, tok.pos)
                        if d_et <= 4:
                            siege_def -= 0.7 / (1.0 + 0.45 * d_et)
                for m in mine:
                    if m.pos is not None:
                        d_mt = snap.distance(m.pos, tok.pos)
                        if d_mt <= 3:
                            siege_def += 0.3 / (1.0 + 0.5 * d_mt)
            else:
                for m in mine:
                    if m.pos is not None:
                        d_mt = snap.distance(m.pos, tok.pos)
                        if d_mt <= 4:
                            siege_def += 0.7 / (1.0 + 0.45 * d_mt)
    siege_defense_pressure_diff = siege_def / 2.0

    # Continuous single-zone wear-down asymmetry: convex (damage/armour)^2 rewards
    # focusing one enemy armor zone across turns toward stripping & lethal!
    def _zone_wear_sum(frames_list):
        tot = 0.0
        for f in frames_list:
            for z in ZONES:
                arm = max(1, int(f.armour.get(z, 1) or 1))
                dmg_z = max(0, int(f.damage.get(z, 0) or 0))
                frac = min(1.2, dmg_z / float(arm))
                tot += frac * frac
        return tot

    zone_wear_asymmetry_diff = (_zone_wear_sum(enemies) - _zone_wear_sum(mine)) / 2.0

    # Recurring / multi-turn control objective lock weighted by remaining turns
    rec_lock = 0.0
    for obj in snap.objectives:
        if obj.settled or snap.tokens_for(obj) or obj.carrier:
            continue
        anchors = obj.tiles if obj.tiles else obj.card_tiles
        if not anchors:
            continue
        if obj.tally or obj.value_for(seat) >= 2 or obj.value_for(opp) >= 2:
            aset = set(anchors)
            me_on = sum(1 for f in mine if f.pos in aset)
            op_on = sum(1 for e in enemies if e.pos in aset)
            if me_on > op_on:
                rec_lock += rem_mult * float(obj.value_for(seat))
            elif op_on > me_on:
                rec_lock -= rem_mult * float(obj.value_for(opp))
    recurring_objective_lock_diff = rec_lock / 2.5

    # Endgame VP-lead conversion (Turns 4-5): when ahead, lock surviving frames
    # + safe objective holds; when behind, escalate kill/contest pressure.
    if turn >= max(3, TURNS_PER_GAME - 1):
        end_w = 0.7 if turn == TURNS_PER_GAME - 1 else 1.25
        if (my_vp + proj_my_vp) >= (opp_vp + proj_opp_vp):
            endgame_lead_conversion_diff = end_w * (
                0.55 * vp_diff + 0.50 * projected_obj_vp_diff + 0.45 * alive_frames_diff + 0.30 * los_safety_diff
            )
        else:
            endgame_lead_conversion_diff = end_w * (
                0.65 * projected_obj_vp_diff + 0.55 * kill_conversion_potential_diff + 0.40 * control_obj_occupancy_diff
            )
    else:
        endgame_lead_conversion_diff = 0.0

    # Bounty / carrier / Fugitive threat differential
    bounty_score = 0.0
    for obj in snap.objectives:
        if obj.settled:
            continue
        b_fids = []
        if obj.carrier:
            b_fids.append(obj.carrier)
        for tok in snap.tokens_for(obj):
            if tok.alive and tok.carrier:
                b_fids.append(tok.carrier)
        if getattr(obj, "target", None):
            b_fids.append(str(obj.target))
        for fid in b_fids:
            bf = snap.frame(fid)
            if bf is None or not bf.alive or bf.pos is None:
                continue
            dmg_ratio = sum(bf.damage.values()) / float(max(1, sum(bf.armour.values())))
            if bf.seat != seat:
                bounty_score += 1.4 * dmg_ratio
                if mine:
                    d = min((snap.distance(m.pos, bf.pos) for m in mine if m.pos is not None), default=99)
                    bounty_score += 0.9 / (1.0 + 0.4 * d)
            else:
                bounty_score -= 1.4 * dmg_ratio
                if enemies:
                    d = min((snap.distance(e.pos, bf.pos) for e in enemies if e.pos is not None), default=99)
                    if d <= 2:
                        bounty_score -= 0.9 / (1.0 + 0.5 * d)
    bounty_and_carrier_threat_diff = bounty_score / 2.0

    # Reload / ammo efficiency: penalize frames locked in Reload (`aside`) or
    # committing 2+ cards from the same Reload group in the same turn.
    def _reload_penalty(frames_list) -> float:
        pen = 0.0
        if catalogue is None:
            return pen
        for f in frames_list:
            reloading_grps = set()
            for _, k in f.aside:
                c = catalogue.get(k)
                if c is not None and c.reload:
                    reloading_grps.add(c.group)
            pen += 0.7 * len(reloading_grps)
            grp_counts: dict[str, int] = {}
            for ref in f.committed:
                if not ref.resolved and ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and c.reload and c.is_attack:
                        if c.group in reloading_grps:
                            pen += 1.2
                        grp_counts[c.group] = grp_counts.get(c.group, 0) + 1
            for cnt in grp_counts.values():
                if cnt >= 2:
                    pen += 1.0 * (cnt - 1)
        return pen

    reload_and_ammo_efficiency_diff = (_reload_penalty(enemies) - _reload_penalty(mine)) / 2.0

    # Multi-angle cross-zone overwhelm: count distinct attack zones + allied frames
    # converging simultaneously on worn-down or super-block enemy frames.
    def _overwhelm_score(attackers, defenders) -> float:
        if catalogue is None or not attackers or not defenders:
            return 0.0
        tot = 0.0
        for df in defenders:
            if df.pos is None:
                continue
            zset: set[str] = set()
            n_att = 0
            for af in attackers:
                if af.pos is None:
                    continue
                d = snap.distance(af.pos, df.pos)
                af_z: set[str] = set()
                for ref in af.committed:
                    if not ref.resolved and ref.key:
                        c = catalogue.get(ref.key)
                        if c is not None and c.is_attack and not c.feint:
                            rng = max(1, c.max_range) + (S.RANGE_BONUS_FRAMES.get(af.name, 0) if c.is_ranged else 0)
                            if d <= rng + max(0, af.movement + c.movement):
                                af_z.update(c.attack_zones)
                if af_z:
                    n_att += 1
                    zset.update(af_z)
            if len(zset) >= 2 and n_att >= 1:
                vuln = 1.4 if (any(df.is_stripped(z) for z in ZONES) or sum(df.damage.values()) >= 2) else 1.0
                tot += vuln * (0.45 * len(zset) + 0.45 * max(0, n_att - 1))
        return tot

    multi_angle_overwhelm_diff = (_overwhelm_score(mine, enemies) - _overwhelm_score(enemies, mine)) / 2.5

    # Unresolved offense integrity: remaining committed offensive punch discounted
    # when exposed to multi-attacker crossfire (prevents 10+ block 0-kill spirals).
    def _offense_integrity(frames_list, threats_map) -> float:
        if catalogue is None:
            return 0.0
        tot = 0.0
        for f in frames_list:
            unres_dmg = 0.0
            for ref in f.committed:
                if not ref.resolved and ref.key:
                    c = catalogue.get(ref.key)
                    if c is not None and c.is_attack and not c.feint:
                        unres_dmg += 0.5 + 0.25 * sum(c.attacks.values())
            if unres_dmg > 0.0:
                n_th = threats_map.get(f.id, 0)
                surv_factor = 1.0 / (1.0 + 0.30 * max(0, n_th - 1))
                tot += unres_dmg * surv_factor
        return tot

    unresolved_offense_integrity_diff = (
        _offense_integrity(mine, ally_threateners) - _offense_integrity(enemies, enemy_threateners)
    ) / 3.0

    # Ranged sightline coverage: unobstructed standoff LoS lanes from ranged frames
    # onto enemies (reduces ranged LoS whiffs on Assault Rifle / Railgun / Cannon).
    my_rlos = 0.0
    opp_rlos = 0.0
    if board is not None:
        for m in mine:
            if m.pos is None or my_ranges[m.id] < 4:
                continue
            hits_m = 0
            for e in enemies:
                if e.pos is None:
                    continue
                d = snap.distance(m.pos, e.pos)
                if 2 <= d <= my_ranges[m.id] and S.has_los(snap, m.pos, e):
                    hits_m += 1
            my_rlos += min(2, hits_m)
        for e in enemies:
            if e.pos is None or opp_ranges[e.id] < 4:
                continue
            hits_e = 0
            for m in mine:
                if m.pos is None:
                    continue
                d = snap.distance(e.pos, m.pos)
                if 2 <= d <= opp_ranges[e.id] and S.has_los(snap, e.pos, m):
                    hits_e += 1
            opp_rlos += min(2, hits_e)
    ranged_sightline_coverage_diff = (my_rlos - opp_rlos) / 2.5

    return {
        "vp_diff": vp_diff,
        "projected_obj_vp_diff": projected_obj_vp_diff,
        "alive_frames_diff": alive_frames_diff,
        "total_armor_diff": total_armor_diff,
        "stripped_frames_diff": stripped_frames_diff,
        "critical_zone_diff": critical_zone_diff,
        "control_obj_occupancy_diff": control_obj_occupancy_diff,
        "control_obj_proximity_diff": control_obj_proximity_diff,
        "siege_token_hp_diff": siege_score / 3.0,
        "carrier_progress_diff": carrier_score / 3.0,
        "drone_count_diff": drone_count_diff,
        "card_economy_diff": card_economy_diff,
        "block_coverage_diff": block_coverage_diff,
        "elevation_advantage_diff": elevation_advantage_diff,
        "threat_projection_diff": threat_projection_diff,
        "focus_convergence_diff": focus_convergence_diff,
        "drone_threat_diff": drone_threat_diff,
        "initiative_tempo_diff": initiative_tempo_diff,
        "los_safety_diff": los_safety_diff,
        "hazard_exposure_diff": hazard_exposure_diff,
        "status_advantage_diff": status_advantage_diff,
        "melee_contact_diff": melee_contact_diff,
        "ranged_standoff_diff": ranged_standoff_diff,
        "objective_spread_diff": objective_spread_diff,
        "late_turn_vp_urgency_diff": late_turn_vp_urgency_diff,
        "kill_conversion_potential_diff": kill_conversion_potential_diff,
        "super_block_pressure_diff": super_block_pressure_diff,
        "elevation_zone_match_diff": elevation_zone_match_diff,
        "action_reach_reliability_diff": action_reach_reliability_diff,
        "early_tempo_investment_diff": early_tempo_investment_diff,
        "siege_defense_pressure_diff": siege_defense_pressure_diff,
        "zone_wear_asymmetry_diff": zone_wear_asymmetry_diff,
        "recurring_objective_lock_diff": recurring_objective_lock_diff,
        "endgame_lead_conversion_diff": endgame_lead_conversion_diff,
        "bounty_and_carrier_threat_diff": bounty_and_carrier_threat_diff,
        "reload_and_ammo_efficiency_diff": reload_and_ammo_efficiency_diff,
        "multi_angle_overwhelm_diff": multi_angle_overwhelm_diff,
        "unresolved_offense_integrity_diff": unresolved_offense_integrity_diff,
        "ranged_sightline_coverage_diff": ranged_sightline_coverage_diff,
    }


class BoardEvaluator:
    """Weighted linear + tanh board-state evaluator over a selectable feature subset."""

    def __init__(
        self,
        weights: Optional[Mapping[str, float]] = None,
        *,
        active_features: Optional[Iterable[str]] = None,
        scale: float = 5.0,
    ) -> None:
        self.weights: dict[str, float] = dict(DEFAULT_BOARD_EVAL_WEIGHTS)
        if weights:
            for k, v in weights.items():
                if k in self.weights and isinstance(v, (int, float)):
                    self.weights[k] = max(EVAL_WEIGHT_MIN, min(EVAL_WEIGHT_MAX, float(v)))
        if active_features is None:
            self.active_features: tuple[str, ...] = DEFAULT_FEATURE_NAMES
        else:
            seen: list[str] = []
            valid = set(ALL_FEATURE_NAMES)
            for f in active_features:
                fs = str(f)
                if fs in valid and fs not in seen:
                    seen.append(fs)
            for req in sorted(ESSENTIAL_FEATURES):
                if req not in seen:
                    seen.append(req)
            self.active_features = tuple(seen) if seen else DEFAULT_FEATURE_NAMES
        self.scale: float = max(0.5, float(scale))

    def evaluate(
        self,
        snap: Snapshot,
        seat: int,
        catalogue: Optional[Catalogue] = None,
    ) -> float:
        """Return state quality in ``[-1.0, +1.0]`` from ``seat``'s perspective."""
        opp = 1 - seat
        if snap.over:
            my_vp = int(snap.vp.get(str(seat), snap.vp.get(seat, 0)) or 0)
            opp_vp = int(snap.vp.get(str(opp), snap.vp.get(opp, 0)) or 0)
            if my_vp > opp_vp:
                return 1.0
            if opp_vp > my_vp:
                return -1.0
            return 0.0
        mine_alive = any(f.seat == seat and f.alive for f in snap.frames.values())
        opp_alive = any(f.seat != seat and f.alive for f in snap.frames.values())
        if mine_alive and not opp_alive:
            return 1.0
        if opp_alive and not mine_alive:
            return -1.0

        feats = extract_board_features(snap, seat, catalogue)
        z = 0.0
        for name in self.active_features:
            z += self.weights.get(name, 0.0) * feats.get(name, 0.0)
        # Always penalize whiffed attacks recorded during sim rollouts so MC never
        # learns to ignore dead/unreachable commits even if weights drift.
        my_whiffs = sum(int(f.statuses.get("_whiffs", 0) or 0) for f in snap.frames.values() if f.seat == seat)
        opp_whiffs = sum(int(f.statuses.get("_whiffs", 0) or 0) for f in snap.frames.values() if f.seat != seat)
        z += 0.80 * (opp_whiffs - my_whiffs)
        return math.tanh(z / self.scale)

    def evaluate_delta(
        self,
        root_snap: Snapshot,
        final_snap: Snapshot,
        seat: int,
        catalogue: Optional[Catalogue] = None,
    ) -> float:
        """Evaluate improvement from ``root_snap`` to ``final_snap``."""
        return self.evaluate(final_snap, seat, catalogue) - 0.35 * self.evaluate(
            root_snap, seat, catalogue
        )

    def export_weights(self) -> dict[str, float]:
        return {k: round(float(self.weights[k]), 4) for k in self.active_features}

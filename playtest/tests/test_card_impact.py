"""Tests for playtest.ai.card_impact."""

from __future__ import annotations

import io
import json
import random
from pathlib import Path

import pytest

from playtest.ai import card_impact
from playtest.ai.card_impact import (
    CardStats,
    analyze_games,
    analyze_single_doc,
    discover_log_files,
    export_csv,
    filter_cards,
    render_breakdown_tables,
    render_summary_header,
    render_unified_table,
    sort_card_stats,
)
from playtest.tests.test_server import Client, auto_payload, send, start


@pytest.fixture()
def client() -> Client:
    return Client()


def test_card_stats_math() -> None:
    """CardStats mathematical methods produce expected Bayesian and impact numbers."""
    cs = CardStats(
        key="Axe_Chop",
        name="Chop",
        group="Axe",
        card_type="weapon",
        games_in_deck=5,
        offered=10,
        chosen_when_offered=8,
        chosen=8,
        games_chosen=4,
        games_won=3,
        vp_margins=[2.0, 4.0, -1.0, 3.0],
        resolved=6,
        damage=12,
        hits=4,
        kills=2,
        blocks=3,
        no_target=1,
    )

    # Deck pick rate: 4 / 5 = 0.80
    assert cs.deck_pick_rate_raw == pytest.approx(0.80)
    assert cs.deck_pick_rate_est(0.50, m=2.0) == pytest.approx((4 + 2 * 0.50) / (5 + 2))

    # Pick rate
    assert cs.pick_rate_raw == pytest.approx(0.80)
    # Global mean = 0.30, m = 3.0 -> (8 + 3*0.30) / (10 + 3) = 8.9 / 13 ~= 0.6846
    assert cs.pick_rate_est(0.30, m=3.0) == pytest.approx(8.9 / 13)

    # Win rate & Lift
    assert cs.win_rate_raw == pytest.approx(0.75)
    # Baseline = 0.50, k = 2.0 -> (3 + 2*0.50) / (4 + 2) = 4.0 / 6.0 ~= 0.6667
    win_est = cs.win_rate_est(0.50, k=2.0)
    assert win_est == pytest.approx(4.0 / 6.0)
    assert cs.lift_abs(0.50, k=2.0) == pytest.approx(win_est - 0.50)
    assert cs.lift_ratio(0.50, k=2.0) == pytest.approx(win_est / 0.50)

    # VP margin
    assert cs.vp_margin_avg == pytest.approx(2.0)
    assert cs.vp_margin_delta(0.5) == pytest.approx(1.5)

    # Combat metrics
    assert cs.damage_per_play == pytest.approx(2.0)  # 12 / 6
    assert cs.lethality_rate == pytest.approx(2.0 / 6.0)
    # Impact = 12 + 1.5*3 + 4*2 - 1*1 = 12 + 4.5 + 8 - 1 = 23.5
    assert cs.impact_score == pytest.approx(23.5)
    assert cs.impact_per_choice == pytest.approx(23.5 / 8.0)


def _simulate_game(client: Client, seed: int = 42) -> dict:
    """Helper to simulate and export a finished game."""
    game_id, view = start(client, seed=seed)
    rng = random.Random(seed)
    for _ in range(600):
        if view["over"]:
            break
        kind, payload = auto_payload(view["pending"], rng)
        view = send(client, game_id, kind, payload)
    return client.get(f"/api/game/{game_id}/export").json()


def test_analyze_game_with_replay(client: Client) -> None:
    """Replaying a valid game tracks offered hand options and choices."""
    doc = _simulate_game(client, seed=101)
    stats: dict[str, CardStats] = {}
    summary = analyze_single_doc(doc, stats, side="human", try_replay=True)

    assert summary.replayed is True
    assert summary.turn > 0
    assert len(summary.human_cards_chosen) > 0

    # Ensure cards have tracked offers and choices
    cards_with_offers = [cs for cs in stats.values() if cs.offered > 0]
    assert len(cards_with_offers) > 0

    # Ensure chosen cards have chosen > 0
    cards_with_choices = [cs for cs in stats.values() if cs.chosen > 0]
    assert len(cards_with_choices) > 0
    for cs in cards_with_choices:
        assert cs.chosen <= cs.offered, f"Card {cs.key} chosen ({cs.chosen}) > offered ({cs.offered})"


def test_analyze_game_fallback_no_replay(client: Client) -> None:
    """Fallback mode extracts choices and combat data without running replay."""
    doc = _simulate_game(client, seed=102)
    stats: dict[str, CardStats] = {}
    summary = analyze_single_doc(doc, stats, side="human", try_replay=False)

    assert summary.replayed is False
    cards_with_choices = [cs for cs in stats.values() if cs.chosen > 0]
    assert len(cards_with_choices) > 0


def test_aggregate_multiple_games(client: Client) -> None:
    """Multiple games aggregate baseline win rate, VP margin, and card lifts."""
    docs = [
        _simulate_game(client, seed=103),
        _simulate_game(client, seed=104),
    ]

    report = analyze_games(docs, side="human", try_replay=True)
    assert report.total_games == 2
    assert report.games_replayed == 2
    assert report.baseline_win_rate in (0.0, 0.5, 1.0)
    assert len(report.card_stats) > 0

    # Filter and sort
    cards = filter_cards(report.card_stats, min_games=1)
    assert len(cards) > 0

    sorted_by_lift = sort_card_stats(
        cards, "lift", report.baseline_win_rate, report.global_hand_choice_rate, report.global_deck_choice_rate
    )
    assert len(sorted_by_lift) == len(cards)

    sorted_by_impact = sort_card_stats(
        cards, "impact", report.baseline_win_rate, report.global_hand_choice_rate, report.global_deck_choice_rate
    )
    assert sorted_by_impact[0].impact_score >= sorted_by_impact[-1].impact_score

    sorted_by_chosen = sort_card_stats(
        cards, "chosen", report.baseline_win_rate, report.global_hand_choice_rate, report.global_deck_choice_rate
    )
    assert sorted_by_chosen[0].chosen >= sorted_by_chosen[-1].chosen


def test_discover_log_files(tmp_path: Path) -> None:
    """Discovery finds individual files, globs, and directories."""
    f1 = tmp_path / "game1.json"
    f2 = tmp_path / "game2.json"
    f3 = tmp_path / "sub" / "game3.json"
    (tmp_path / "sub").mkdir()

    f1.write_text("{}", "utf-8")
    f2.write_text("{}", "utf-8")
    f3.write_text("{}", "utf-8")

    # Discover via directory
    found = discover_log_files([], directory=str(tmp_path))
    assert len(found) == 3

    # Discover via specific file and glob
    found_glob = discover_log_files([str(tmp_path / "game*.json")])
    assert len(found_glob) == 2


def test_render_formats(client: Client) -> None:
    """Table renderers (text, markdown, CSV, breakdown) execute without errors."""
    doc = _simulate_game(client, seed=105)
    report = analyze_games([doc], side="human", try_replay=True)
    cards = filter_cards(report.card_stats, min_games=1)

    # 1. Text Summary Header
    buf_hdr = io.StringIO()
    render_summary_header(report, file=buf_hdr)
    assert "Analyzed 1 game(s)" in buf_hdr.getvalue()

    # 2. Unified Text Table
    buf_txt = io.StringIO()
    render_unified_table(report, cards, markdown=False, file=buf_txt)
    txt_out = buf_txt.getvalue()
    assert "Rank" in txt_out and "Lift" in txt_out

    # 3. Markdown Table
    buf_md = io.StringIO()
    render_unified_table(report, cards, markdown=True, file=buf_md)
    md_out = buf_md.getvalue()
    assert "| Rank |" in md_out

    # 4. Breakdown Tables
    buf_bk = io.StringIO()
    render_breakdown_tables(report, cards, top_n=5, markdown=False, file=buf_bk)
    bk_out = buf_bk.getvalue()
    assert "Highest Impact Cards" in bk_out
    assert "Highest Win Rate Lift" in bk_out

    # 5. CSV Export
    buf_csv = io.StringIO()
    export_csv(report, cards, file=buf_csv)
    csv_out = buf_csv.getvalue()
    assert "Key,Name,Group,Type" in csv_out


def test_cli_main(tmp_path: Path, client: Client) -> None:
    """CLI main parses arguments and executes successfully."""
    doc = _simulate_game(client, seed=106)
    game_file = tmp_path / "game.json"
    game_file.write_text(json.dumps(doc), "utf-8")

    # Run default CLI
    rc = card_impact.main([str(game_file), "--top", "5"])
    assert rc == 0

    # Run markdown breakdown
    rc_md = card_impact.main([str(game_file), "--breakdown", "--markdown"])
    assert rc_md == 0

    # Run CSV
    rc_csv = card_impact.main([str(game_file), "--csv"])
    assert rc_csv == 0

#!/usr/bin/env python3
"""
generate_deck_json.py

Generates json/decks.json: Tabletop Simulator metadata for each playable Frame's
action deck from decks/.

The schema matches (sorted by faction, then frame name):

    {
      "<Name of Frame>": {
        "frame": "<Name of Frame>",
        "faction": "<Faction>",
        "back": "<raw.githubusercontent URL of frame back in TTSImages/>",
        "cards": {
          "<Name of Card 1>": "true",
          "<Name of Card 2>": "false",
          ...
        }
      }, ...
    }

The "true"/"false" string indicates whether the card is included in the frame's
starting hand (column `is_opening_hand` in `decks/deck_<prefix>.csv`).

Usage:
    python generate_deck_json.py
    python generate_deck_json.py --output json/decks.json --quiet
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

WORKSPACE = Path(__file__).parent
FRAMES_CSV = WORKSPACE / "Frames.csv"
DECKS_DIR = WORKSPACE / "decks"
TTS_IMAGES_DIR = WORKSPACE / "TTSImages"
DEFAULT_OUTPUT = WORKSPACE / "json" / "decks.json"

ACTION_CSVS = (
    "Weapon actions.csv",
    "Basic actions.csv",
    "Booster actions.csv",
    "Pilot actions.csv",
    "Drone actions.csv",
)

GITHUB_REPO_RAW = (
    "https://raw.githubusercontent.com/thesilencelies/mobileSuitGame/"
    "refs/heads/master/"
)
TTS_IMAGES_URL = GITHUB_REPO_RAW + "TTSImages/"


def _cell(row: dict, column: str) -> str:
    return (row.get(column) or "").strip()


def _print_id_nonzero(row: dict) -> bool:
    val = _cell(row, "PrintID")
    if not val:
        return True
    try:
        return int(val) != 0
    except ValueError:
        return True


def card_display_name(row: dict) -> str:
    """"Axe" + "Hook" -> "Axe Hook". A card with group and name matching
    ("Swarm"/"Swarm" -> "Swarm Swarm", "Cannon"/"Cannon" -> "Cannon Cannon")
    keeps both names. A card already carrying its group's name as a prefix
    ("Missile Rack"/"Missile Rack 1") does not say it twice."""
    group, name = _cell(row, "Group"), _cell(row, "Name")
    if not group or name.startswith(group + " "):
        return name
    return f"{group} {name}"


def load_card_display_map() -> dict[str, str]:
    """Map '{Group}_{Name}' keys to card display names matching cards.json."""
    mapping: dict[str, str] = {}
    for csv_name in ACTION_CSVS:
        path = WORKSPACE / csv_name
        if not path.is_file():
            continue
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if not _print_id_nonzero(row):
                    continue
                group = _cell(row, "Group")
                name = _cell(row, "Name")
                if not group or not name:
                    continue
                key = f"{group}_{name}"
                mapping[key] = card_display_name(row)
    return mapping


def ensure_deck_back(prefix: str, quiet: bool = False) -> None:
    """Ensures TTSImages/<prefix>_back.png exists; renders from build/back_<prefix>.tex if missing."""
    target_png = TTS_IMAGES_DIR / f"{prefix}_back.png"
    if target_png.is_file():
        return

    source_tex = WORKSPACE / "build" / f"back_{prefix}.tex"
    if not source_tex.is_file():
        if not quiet:
            print(f"Warning: source card back not found: {source_tex}", file=sys.stderr)
        return

    TTS_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    build_dir = WORKSPACE / "build"
    single_back_stem = f"{prefix}_back"
    single_back_tex = build_dir / f"{single_back_stem}.tex"

    if not quiet:
        print(f"Rendering missing single-card back: {target_png.name}")

    cmd_sheet = [
        sys.executable, str(WORKSPACE / "generate_card_sheet.py"),
        f"--csv=back_{prefix}.tex",
        f"--output={single_back_tex}",
        "--repeat", "--cols=1", "--rows=1",
    ]
    subprocess.run(cmd_sheet, cwd=WORKSPACE, check=True, capture_output=True)

    subprocess.run(
        ["pdflatex", "-interaction=nonstopmode", f"{single_back_stem}.tex"],
        cwd=build_dir, check=True, capture_output=True,
    )

    subprocess.run(
        ["convert", "-density", "300", "-compress", "lzw", f"{single_back_stem}.pdf", str(target_png)],
        cwd=build_dir, check=True, capture_output=True,
    )


def generate_decks_data(card_map: dict[str, str], quiet: bool = False) -> dict[str, dict]:
    if not FRAMES_CSV.is_file():
        sys.exit(f"Error: Frames CSV not found: {FRAMES_CSV}")

    decks_data: dict[str, dict] = {}

    with open(FRAMES_CSV, newline="", encoding="utf-8") as fh:
        frames = [row for row in csv.DictReader(fh) if _print_id_nonzero(row)]

    frames.sort(key=lambda r: (_cell(r, "Faction").lower(), _cell(r, "Name").lower()))

    for row in frames:
        frame_name = _cell(row, "Name")
        if not frame_name:
            continue
        faction = _cell(row, "Faction")

        card_img = _cell(row, "CardImg")
        prefix = Path(card_img).stem
        deck_csv_path = DECKS_DIR / f"deck_{prefix}.csv"

        if not deck_csv_path.is_file():
            if not quiet:
                print(f"Warning: deck file not found for frame '{frame_name}': {deck_csv_path}", file=sys.stderr)
            continue

        ensure_deck_back(prefix, quiet=quiet)
        back_image_name = f"{prefix}_back.png"
        back_url = TTS_IMAGES_URL + quote(back_image_name)

        # Read deck cards and opening hand flags from the unified 2-column CSV
        cards_dict: dict[str, str] = {}
        with open(deck_csv_path, newline="", encoding="utf-8-sig") as dfh:
            first_seen = False
            for row in csv.reader(dfh):
                if not row:
                    continue
                key = row[0].strip()
                if not key or key.startswith("#"):
                    continue
                if not first_seen and key.lower() in ("card", "card_name", "name") and (
                    len(row) < 2 or row[1].strip().lower() in ("is_opening_hand", "opening_hand", "hand")
                ):
                    first_seen = True
                    continue
                first_seen = True

                stripped_key = key[5:] if key.startswith("card/") else key
                disp_name = card_map.get(key) or card_map.get(stripped_key, key)
                in_hand = len(row) >= 2 and row[1].strip().lower() in ("1", "true", "yes", "y")

                # Preserve "true" if any copy of a duplicate card is in the opening hand.
                if in_hand or disp_name not in cards_dict:
                    cards_dict[disp_name] = "true" if in_hand else "false"

        decks_data[frame_name] = {
            "frame": frame_name,
            "faction": faction,
            "back": back_url,
            "cards": cards_dict,
        }

    return decks_data


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate json/decks.json for Tabletop Simulator decks.")
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Destination JSON path (default: {DEFAULT_OUTPUT.relative_to(WORKSPACE)})",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress informational stdout output.",
    )
    args = parser.parse_args()

    card_map = load_card_display_map()
    decks = generate_decks_data(card_map, quiet=args.quiet)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(decks, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    if not args.quiet:
        total_cards = sum(len(d["cards"]) for d in decks.values())
        total_starting = sum(
            sum(1 for v in d["cards"].values() if v == "true")
            for d in decks.values()
        )
        print(
            f"Wrote {len(decks)} decks ({total_cards} unique cards, {total_starting} in starting hands) to {args.output.relative_to(WORKSPACE)}"
        )


if __name__ == "__main__":
    main()

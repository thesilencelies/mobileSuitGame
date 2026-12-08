#!/usr/bin/env python3
r"""
generate_card_sheet.py

Reads a CSV file of card .tex filenames (one per line, no header) and generates
a LaTeX file that lays them out in a grid suitable for Tabletop Simulator
custom card sheets.

Each card is a TikZ image of 6.9cm × 9.4cm (6.4cm × 8.9cm with 2.5mm bleed on all sides), included via \input{}.
Cards fill left-to-right, top-to-bottom. If the final sheet has fewer cards
than the grid, the remaining cells are left blank.

Usage:
    python generate_card_sheet.py --csv cards.csv --output card_sheet.tex
    python generate_card_sheet.py --csv cards.csv --cols 10 --rows 7
    python generate_card_sheet.py --csv cards.csv --cols 5 --rows 4 --bleed 0.1
    python generate_card_sheet.py --csv decks/deck_x.csv --type card

Arguments:
    --csv       Path to the CSV file listing card .tex filenames (required)
    --output    Path for the generated .tex file (default: card_sheet.tex)
    --type      Deck type (card/terrain/frame); prepends that build/ subfolder to
                bare CSV entries so decks can list plain names. Entries that already
                name a folder (e.g. mixed decks) are left untouched. Default: none.
    --cols      Number of columns per sheet (default: 10)
    --rows      Number of rows per sheet (default: 7)
    --bleed     Gap between cards in cm (default: 0.0 — cards flush together)
    --a4        Format sheet for A4 landscape paper (centered grid)
    --sheets    Number of sheets to generate (useful with --repeat)
"""

import argparse
import csv
import math
import os
import sys

# ---------------------------------------------------------------------------
# Layout defaults (overridable via CLI)
# ---------------------------------------------------------------------------
DEFAULT_COLS = 10
DEFAULT_ROWS = 7

CARD_WIDTH_CM  = 6.9
CARD_HEIGHT_CM = 9.4

# Maps a deck --type to the build/ subfolder its card .tex files live in.
# Per-card, frame and terrain tiles live in their own subfolders (see generateCards.py),
# so a typed deck can list bare names and have the folder prepended here.
TYPE_PREFIXES = {"card": "card/", "terrain": "terrain/", "frame": "frame/"}

# ---------------------------------------------------------------------------
# LaTeX template pieces
# ---------------------------------------------------------------------------

PREAMBLE = r"""\documentclass{{article}}
\usepackage[none]{{hyphenat}}
\hyphenpenalty=10000
\exhyphenpenalty=10000
\usepackage{{tikz}}
 \usepackage[export]{{adjustbox}}
\usepackage{{geometry}}
\usepackage{{contour}}
\contourlength{{0.8pt}}
\input{{card_macros.tex}}
 \usetikzlibrary{{positioning}}
 \usetikzlibrary{{patterns}}
 \usetikzlibrary{{arrows.meta}}
 \usetikzlibrary{{calc}}

{geometry}

\setlength{{\parindent}}{{0pt}}
\setlength{{\parskip}}{{0pt}}
\setlength{{\topskip}}{{0pt}}
\pagestyle{{empty}}

\begin{{document}}
"""

SHEET_BEGIN = r"""%% --- Sheet {sheet_num} ({first_card}–{last_card}) ---
\noindent
"""

# Each card is placed in a \hbox of exact card dimensions, clipped so that
# any TikZ drawing that strays outside the card boundary doesn't shift
# neighbouring cells. No outer tikzpicture — cards contain their own.
CARD_INCLUDE = r"""\hbox to {width}cm{{\hss
  \begin{{minipage}}[t][{height}cm][t]{{{width}cm}}%
    \vspace{{0pt}}%
    \input{{{filename}}}%
  \end{{minipage}}%
  \hss}}%
"""

EMPTY_CELL = r"""\hbox to {width}cm{{\hss
  \begin{{minipage}}[t][{height}cm][t]{{{width}cm}}%
  \end{{minipage}}%
  \hss}}%
"""

FINAL_CELL = r"""\hbox to {width}cm{{\hss
  \begin{{minipage}}[t][{height}cm][t]{{{width}cm}}%
    \vspace{{0pt}}%
    \begin{{tikzpicture}}[backbox/.style= {{rectangle, minimum height = 8.4cm, minimum width =5.9cm, rounded corners = 0.3cm, fill=white, opacity=0.75}}]
    \node (cardbleed) [rectangle, minimum width = 6.9cm, minimum height = 9.4cm, fill=black] at (3.45,4.7){{}};
    \useasboundingbox (0,0) rectangle (6.9, 9.4);
    \clip (0,0) rectangle (6.9, 9.4);
    \node (cardbg) [rectangle, minimum width = 5.9cm, minimum height = 8.4cm, fill=black!70!white!30] at (3.45,4.7){{}};
    \draw[<->, line width=12pt, draw={color}] (0.8,0.7) -- (6.1, 8.7);
    \draw[<->, line width=12pt, draw={color}] (6.1,0.7) -- (0.8, 8.7);
    \node [rectangle, draw, rounded corners = 0.4cm, minimum width = 4.8cm, minimum height=1.8cm, fill=blue!10] at (3.45,4.7) {{}};
    \node [circle, draw, minimum width = 3.2cm, fill=blue!10] at (3.45,4.7) {{\Large{{{text}}}}};
    \fill[black, even odd rule] (cardbleed.south west) rectangle (cardbleed.north east) (cardbg.south west) rectangle (cardbg.north east);
    \end{{tikzpicture}}
  \end{{minipage}}%
  \hss}}%
"""

ROW_BEGIN = r"""\noindent\makebox[0pt][l]{}%
"""

ROW_END = r"""\par\vspace{0pt}%
"""

SHEET_END = r"""\newpage
"""

POSTAMBLE = r"""\end{document}
"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def read_card_list(csv_path: str, prefix: str = "") -> list[str]:
    """Read a single-column CSV (no header) and return a list of .tex filenames.

    CSV entries list card base names without the .tex extension; it is appended
    here so the generated \\input picks up the right file. When a ``prefix`` is
    given (from a deck ``--type``), it is prepended to bare entries — entries that
    already name a folder (e.g. mixed decks like individual_cards.csv) are left
    untouched.
    """
    if not os.path.isfile(csv_path):
        sys.exit(f"Error: CSV file not found: {csv_path}")

    cards = []
    first_seen = False
    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        for row in reader:
            if not row:  # skip completely blank lines
                continue
            filename = row[0].strip()
            if not filename or filename.startswith("#"):
                continue
            if not first_seen and filename.lower() in ("card", "card_name", "name") and (
                len(row) < 2 or row[1].strip().lower() in ("is_opening_hand", "opening_hand", "hand")
            ):
                first_seen = True
                continue
            first_seen = True
            if prefix and "/" not in filename:
                filename = prefix + filename
            if not filename.endswith(".tex"):
                filename += ".tex"
            cards.append(filename)

    if not cards:
        sys.exit("Error: No card filenames found in the CSV.")

    return cards



def generate_latex(cards: list[str], bleed: float, cols: int, rows: int,
                    back_text: str, back_color: str, add_back: bool,
                    a4: bool = False) -> str:
    """Build the full LaTeX source string."""

    cards_per_sheet = cols * rows
    num_sheets = math.ceil(len(cards) / cards_per_sheet)

    if a4:
        A4_WIDTH_CM = 29.7
        A4_HEIGHT_CM = 21.0
        grid_width  = cols * CARD_WIDTH_CM  + (cols - 1) * bleed
        grid_height = rows * CARD_HEIGHT_CM + (rows - 1) * bleed
        margin_x = max(0.0, (A4_WIDTH_CM - grid_width) / 2.0)
        margin_top = max(0.0, (A4_HEIGHT_CM - grid_height) / 2.0)
        # Give textheight enough vertical slack at the bottom so LaTeX does not break
        # across pages between rows (cards are physically positioned from margin_top).
        margin_bottom = max(0.0, min(margin_top, 0.4))
        geometry = (
            f"% A4 landscape with cards centered\n"
            f"\\geometry{{\n"
            f"    a4paper,\n"
            f"    landscape,\n"
            f"    left={margin_x:.4f}cm,\n"
            f"    right={margin_x:.4f}cm,\n"
            f"    top={margin_top:.4f}cm,\n"
            f"    bottom={margin_bottom:.4f}cm\n"
            f"}}"
        )
    else:
        # Per-row slack must exceed LaTeX's per-page overhead (~5pt/0.18cm from
        # baselineskip/strut depth around each row's content), or a sheet with few
        # rows comes out "Overfull" and pdflatex silently inserts a spurious blank
        # page before the very first sheet, shifting every card by one page. Every
        # existing multi-row deck has enough slack to hide this; single-row sheets
        # (e.g. one-card-per-page renders) do not.
        row_slack_cm = 0.2
        page_width  = cols * CARD_WIDTH_CM  + (cols - 1) * bleed
        page_height = rows * (CARD_HEIGHT_CM + row_slack_cm) + (rows - 1) * bleed
        geometry = (
            f"% Page size matches the exact grid: {page_width:.4f}cm x {page_height:.4f}cm\n"
            f"\\geometry{{\n"
            f"    paperwidth={page_width:.4f}cm,\n"
            f"    paperheight={page_height:.4f}cm,\n"
            f"    margin=0cm\n"
            f"}}"
        )

    w = f"{CARD_WIDTH_CM:.4f}"
    h = f"{CARD_HEIGHT_CM:.4f}"

    lines = []
    lines.append(PREAMBLE.format(geometry=geometry))

    for sheet in range(num_sheets):
        first_idx  = sheet * cards_per_sheet
        last_idx   = min(first_idx + cards_per_sheet, len(cards))
        sheet_cards = cards[first_idx:last_idx]

        lines.append(SHEET_BEGIN.format(
            sheet_num=sheet + 1,
            first_card=first_idx + 1,
            last_card=last_idx,
        ))

        for row in range(rows):
            lines.append(ROW_BEGIN)
            for col in range(cols):
                if add_back and row == 0 and col == 0:
                    lines.append(FINAL_CELL.format(width=w, height=h, text=back_text, color=back_color))
                else:
                    pos = row * cols + col
                    if add_back:
                        pos -= 1
                    if pos < len(sheet_cards):
                        lines.append(CARD_INCLUDE.format(
                            width=w, height=h,
                            filename=sheet_cards[pos],
                        ))
                    else:
                        lines.append(EMPTY_CELL.format(width=w, height=h))
            lines.append(ROW_END)

        lines.append(SHEET_END)

    lines.append(POSTAMBLE)
    return "".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Generate a LaTeX card sheet for Tabletop Simulator."
    )
    parser.add_argument(
        "--csv", required=True,
        help="Path to the single-column CSV listing card .tex filenames."
    )
    parser.add_argument(
        "--output", default="card_sheet.tex",
        help="Output .tex filename (default: card_sheet.tex)."
    )
    parser.add_argument(
        "--type", choices=sorted(TYPE_PREFIXES), default=None,
        help="Deck type; prepends the matching build/ subfolder (card/, terrain/, "
             "frame/) to bare CSV entries. Entries that already name a folder are "
             "left as-is. Default: none (entries used verbatim)."
    )
    parser.add_argument(
        "--cols", type=int, default=DEFAULT_COLS,
        help=f"Number of card columns per sheet (default: {DEFAULT_COLS})."
    )
    parser.add_argument(
        "--rows", type=int, default=DEFAULT_ROWS,
        help=f"Number of card rows per sheet (default: {DEFAULT_ROWS})."
    )
    parser.add_argument(
        "--bleed", type=float, default=0.0,
        help="Gap between cards in cm (default: 0.0)."
    )
    parser.add_argument(
        "--back_text", default="NetFrame",
        help="text to write on the back of the card"
    )
    parser.add_argument(
        "--back_color", default="blue", help="color for the lines on the back"
    )
    parser.add_argument(
        "--add_back", action="store_true"
    )
    parser.add_argument(
        "--repeat", action="store_true"
    )
    parser.add_argument(
        "--sheets", type=int, default=None,
        help="Number of sheets to generate (useful with --repeat to match front page count)."
    )
    parser.add_argument(
        "--a4", action="store_true",
        help="Format the sheet for A4 landscape paper (centered grid)."
    )
    args = parser.parse_args()

    cards_per_sheet = args.cols * args.rows
    if args.repeat:
        num_repeat_sheets = args.sheets if args.sheets is not None else 1
        cards = [args.csv] * (cards_per_sheet * num_repeat_sheets)
    else:
        cards = read_card_list(args.csv, prefix=TYPE_PREFIXES.get(args.type, ""))

    print(f"Grid: {args.cols}×{args.rows} ({cards_per_sheet} cards per sheet)")
    print(f"Found {len(cards)} card(s) → "
          f"{math.ceil(len(cards) / cards_per_sheet)} sheet(s).")

    latex_source = generate_latex(cards, bleed=args.bleed, cols=args.cols, rows=args.rows,
                                   back_text=args.back_text, back_color=args.back_color,
                                   add_back=args.add_back, a4=args.a4)

    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(latex_source)

    print(f"LaTeX file written to: {args.output}")
    print(f"Compile with:  pdflatex {args.output}")


if __name__ == "__main__":
    main()

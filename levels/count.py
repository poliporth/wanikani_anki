#!/usr/bin/env python3
"""Count radicals, kanji and vocabulary in the level files lying next to this script.
Reads every <n>.toml (n = 1-60) in this folder and prints the totals for the whole range
and for each group of ten levels, as WaniKani groups them. Python 3.11+, standard library only.
"""
import sys
import tomllib
import unicodedata
from pathlib import Path

GROUPS = [("快 PLEASANT", 1, 10), ("苦 PAINFUL", 11, 20), ("死 DEATH", 21, 30),
          ("地獄 HELL", 31, 40), ("天国 PARADISE", 41, 50), ("現実 REALITY", 51, 60)]
KINDS = ("radicals", "kanji", "vocabulary")
HEADER = ("group", "levels", "found", "radicals", "kanji", "vocabulary", "total")


def width(text):
    """Display width: kanji take two terminal columns."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def load(folder):
    """Return {level number: (radicals, kanji, vocabulary)} for every level file in the folder."""
    counts = {}
    for path in sorted(folder.glob("*.toml")):
        stem = path.stem
        if not (stem.isascii() and stem.isdigit() and 1 <= int(stem) <= 60):
            print(f"skipped {path.name}: not a level file (1-60)", file=sys.stderr)
            continue
        try:
            items = tomllib.loads(path.read_text("utf-8")).get("items", {})
        except (OSError, tomllib.TOMLDecodeError) as error:
            print(f"skipped {path.name}: {error}", file=sys.stderr)
            continue
        counts[int(stem)] = tuple(len(items.get(kind, [])) for kind in KINDS)
    return counts


def summarize(label, first, last, counts):
    present = [counts[n] for n in range(first, last + 1) if n in counts]
    sums = [sum(level[i] for level in present) for i in range(len(KINDS))]
    return (label, f"{first}-{last}", f"{len(present)}/{last - first + 1}", *sums, sum(sums))


def main():
    counts = load(Path(__file__).resolve().parent)
    if not counts:
        print("no level files found next to count.py", file=sys.stderr)
        return 1
    body = [summarize(name, first, last, counts) for name, first, last in GROUPS]
    total = summarize("all", 1, 60, counts)

    table = [HEADER, *body, total]
    widths = [max(width(str(row[i])) for row in table) for i in range(len(HEADER))]

    def fmt(row):
        cells = []
        for i, cell in enumerate(map(str, row)):
            pad = " " * (widths[i] - width(cell))
            cells.append(cell + pad if i < 3 else pad + cell)  # text left, numbers right
        return "  ".join(cells)

    line = "-" * width(fmt(HEADER))
    print(fmt(HEADER))
    print(line)
    for row in body:
        print(fmt(row))
    print(line)
    print(fmt(total))
    return 0


if __name__ == "__main__":
    sys.exit(main())

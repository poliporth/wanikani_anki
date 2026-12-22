#!/usr/bin/env python3
"""Download WaniKani level pages and write <n>.toml

    python3 update.py                   # levels 1-60 beside this script
    python3 update.py 12 20-25          # only these levels

Existing files are never overwritten (use --force). Only public pages are read, one request at
a time with a pause in between (--delay). Standard library only, Python 3.11+.

Items are read from every link on the page that points to /radicals/<slug>, /kanji/<characters>
or /vocabulary/<characters>, in page order. Kanji and vocabulary characters come from the link
itself; reading and meaning from the text inside it (by class name when there is one, otherwise
by what the text looks like: kana = reading, Latin letters = meaning).
"""
from __future__ import annotations

import argparse
import datetime
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote

BASE = "https://www.wanikani.com"
UA = "wk-anki-levels/1.0 (personal flashcard builder; one polite request at a time)"
HREF = re.compile(r"^(?:https?://(?:www\.)?wanikani\.com)?/(radicals|kanji|vocabulary)/([^/?#]+)/?$")
KINDS = ("radicals", "kanji", "vocabulary")
KANA_ONLY = re.compile(r"[\u3040-\u30ff\u30fc\uff66-\uff9f\u30fb\u3001,\s]+")
LATIN = re.compile(r"[A-Za-z]")
CONFUSABLE = {"\u301c", "\uff5e"}  # wave dash / full-width tilde: always written as \uXXXX
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class ParseError(Exception):
    pass


# ----------------------------------------------------------------- fetching --

def fetch(url: str, retries: int = 4, timeout: int = 30) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html",
                                                   "Accept-Language": "en"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode(response.headers.get_content_charset() or "utf-8", "replace")
        except urllib.error.HTTPError as error:
            if error.code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = error.headers.get("Retry-After", "")
                time.sleep(int(wait) if wait.isdigit() else 5 * 2 ** attempt)
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt >= retries:
                raise
            time.sleep(5 * 2 ** attempt)
    raise RuntimeError("unreachable")


# ------------------------------------------------------------------ parsing --

class LinkParser(HTMLParser):
    """Collects, in page order, every link to a radical / kanji / vocabulary page with its text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[dict] = []
        self._stack: list[tuple[str, str]] = []
        self._cur: dict | None = None
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and self._cur is None:
            match = HREF.match(attrs.get("href") or "")
            if match:
                self._cur = {"kind": match.group(1), "slug": unquote(match.group(2)), "nodes": []}
                self._depth = len(self._stack)
        if tag not in VOID:
            self._stack.append((tag, attrs.get("class") or ""))

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break
        if tag == "a" and self._cur is not None and len(self._stack) <= self._depth:
            self.links.append(self._cur)
            self._cur = None

    def handle_data(self, data):
        text = " ".join(data.split())
        if text and self._cur is not None and self._stack:
            self._cur["nodes"].append((text, self._stack[-1][1]))


def _hinted(nodes, word):
    return next((t for t, cls in nodes if word in cls.lower()), None)


def _split_single(text: str) -> list[str]:
    """One text node holding several parts ("悪 あく Bad"): split it, keeping English words together."""
    parts: list[str] = []
    for token in text.split():
        if parts and LATIN.search(token) and LATIN.search(parts[-1]):
            parts[-1] += " " + token
        else:
            parts.append(token)
    return parts


def _clean(link: dict) -> dict:
    kind, slug, nodes = link["kind"], link["slug"], link["nodes"]
    if len(nodes) == 1 and not any(w in nodes[0][1].lower() for w in ("reading", "meaning", "characters")):
        nodes = [(t, "") for t in _split_single(nodes[0][0])]
    texts = [t for t, _ in nodes]
    if kind == "radicals":
        meaning = _hinted(nodes, "meaning") or next((t for t in texts if LATIN.search(t)), None)
        chars = _hinted(nodes, "characters")
        if chars is None:
            chars = next((t for t in texts if t != meaning and not LATIN.search(t)), "")
        return {"kind": kind, "chars": chars if not LATIN.search(chars) else "", "meaning": meaning, "slug": slug}

    chars = slug
    start = texts.index(chars) + 1 if chars in texts else 0
    after = texts[start:]
    reading = _hinted(nodes, "reading")
    if reading is None:
        reading = next((t for t in after if KANA_ONLY.fullmatch(t)), None)
    if reading is None and KANA_ONLY.fullmatch(chars):
        reading = chars
    meaning = _hinted(nodes, "meaning")
    if meaning is None:
        tail = after[after.index(reading) + 1:] if reading in after else after
        meaning = next((t for t in tail if LATIN.search(t)), None)
    return {"kind": kind, "chars": chars, "reading": reading, "meaning": meaning, "slug": slug}


def parse_level(html: str) -> dict[str, list[dict]]:
    parser = LinkParser()
    parser.feed(html)
    parser.close()
    result: dict[str, list[dict]] = {k: [] for k in KINDS}
    seen: set[tuple[str, str]] = set()
    problems = []
    for link in parser.links:
        key = (link["kind"], link["slug"])
        if key in seen:
            continue
        seen.add(key)
        item = _clean(link)
        label = f'{link["kind"]}/{link["slug"]}'
        if not item["meaning"]:
            problems.append(f"{label}: no meaning found in {link['nodes']}")
        elif link["kind"] != "radicals" and not (item["reading"] and KANA_ONLY.fullmatch(item["reading"])):
            problems.append(f"{label}: no reading found in {link['nodes']}")
        result[link["kind"]].append(item)
    if problems:
        raise ParseError("\n".join(problems[:10]) + (f"\n... and {len(problems) - 10} more" if len(problems) > 10 else ""))
    if not any(result.values()):
        raise ParseError("no radical / kanji / vocabulary links found on the page")
    return result


def kanji_links(html: str, limit: int) -> list[str]:
    parser = LinkParser()
    parser.feed(html)
    parser.close()
    found: list[str] = []
    for link in parser.links:
        if link["kind"] == "kanji" and link["slug"] not in found:
            found.append(link["slug"])
    return found[:limit]


# ------------------------------------------------------------------ writing --

def toml_str(text: str) -> str:
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ord(ch) < 0x20 or ord(ch) == 0x7F or ch in CONFUSABLE:
            out.append("\\u%04X" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def entry(kind: str, item: dict, found_in: list[str]) -> str:
    if kind == "radicals":
        parts = []
        if item["chars"]:
            parts.append(f'chars = {toml_str(item["chars"])}')
        parts.append(f'meaning = {toml_str(item["meaning"])}')
        if item["slug"] != re.sub(r"\s+", "-", item["meaning"].strip().lower()):
            parts.append(f'slug = {toml_str(item["slug"])}')
        if not item["chars"]:
            parts.append("found_in = [" + ", ".join(toml_str(k) for k in found_in) + "]")
    else:
        parts = [f'chars = {toml_str(item["chars"])}', f'reading = {toml_str(item["reading"])}',
                 f'meaning = {toml_str(item["meaning"])}']
    return "  { " + ", ".join(parts) + " },"


HEADER = """\
# WaniKani level {n} -> Anki
# Source: {base}/level/{n} (page read on {date})
#
# Every list below is in the order of the page. The build gives the new cards
# exactly this order: radicals, then kanji, then vocabulary, one card per item
# (reading and meaning are recalled together). Move a line to change the study order.
#
# Per entry:  chars    the item as written on the page
#             meaning  primary meaning on the page
#             reading  primary reading on the page (kanji and vocabulary)
# Radicals without a Unicode character use `found_in` (kanji that contain it)
# and may use `image = "media/<file>"` (a picture you saved yourself).
# Links to the WaniKani pages are derived from chars / meaning.

[deck]
name = "WaniKani::Level {n:02d}"
description = "WaniKani level {n}: {r} radicals, {k} kanji, {v} vocabulary. Source: {base}/level/{n}"
tags = ["wanikani", "wk-level-{n:02d}"]
output = "wk_level_{n:02d}.apkg"

[items]
"""


def render(n: int, parsed: dict[str, list[dict]], found: dict[str, list[str]], today: str) -> str:
    text = HEADER.format(n=n, base=BASE, date=today, r=len(parsed["radicals"]),
                         k=len(parsed["kanji"]), v=len(parsed["vocabulary"]))
    for kind in KINDS:
        text += "\n"
        if kind == "vocabulary" and any(c in CONFUSABLE for item in parsed[kind] for c in item["chars"]):
            text += '# "\\u301C" is the wave dash used on the page (written as an escape so that it\n'
            text += "# cannot be confused with the full-width tilde).\n"
        text += f"{kind} = [\n"
        for item in parsed[kind]:
            text += entry(kind, item, found.get(item["slug"], [])) + "\n"
        text += "]\n"
    return text


# --------------------------------------------------------------------- main --

def level_numbers(specs: list[str]) -> list[int]:
    if not specs:
        return list(range(1, 61))
    numbers: list[int] = []
    for spec in specs:
        low, _, high = spec.partition("-")
        numbers.extend(range(int(low), int(high or low) + 1))
    return sorted(set(numbers))


def main(argv=None, fetcher=fetch, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("levels", nargs="*", help="levels to fetch: 12, 20-25 ... (default: 1-60)")
    ap.add_argument("-o", "--out", type=Path, default=Path(__file__).resolve().parent,
                    help="output folder (default: beside this script)")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds to wait between requests (default 2)")
    ap.add_argument("--force", action="store_true", help="overwrite existing files")
    ap.add_argument("--max-found-in", type=int, default=6,
                    help="how many kanji to list for an image-only radical (default 6)")
    a = ap.parse_args(argv)

    numbers = level_numbers(a.levels)
    today = datetime.date.today().isoformat()
    first_request = True
    written, skipped, failed = [], [], []

    def get(url: str) -> str:
        nonlocal first_request
        if not first_request:
            sleep(a.delay)
        first_request = False
        return fetcher(url)

    for n in numbers:
        target = a.out / f"{n:02d}.toml"
        if target.exists() and not a.force:
            print(f"level {n}: {target.name} exists, skipped")
            skipped.append(n)
            continue
        try:
            html = get(f"{BASE}/level/{n}")
            try:
                parsed = parse_level(html)
            except ParseError as error:
                debug = a.out / "_debug" / f"level-{n}.html"
                debug.parent.mkdir(parents=True, exist_ok=True)
                debug.write_text(html, "utf-8")
                raise ParseError(f"{error}\n(page saved to {debug})") from None
            found: dict[str, list[str]] = {}
            for radical in parsed["radicals"]:
                if not radical["chars"]:
                    page = get(f"{BASE}/radicals/{quote(radical['slug'])}")
                    found[radical["slug"]] = kanji_links(page, a.max_found_in)
                    if not found[radical["slug"]]:
                        print(f"  warning: no kanji found for image radical {radical['slug']}; fill found_in by hand")
            counts = f"{len(parsed['radicals'])} radicals, {len(parsed['kanji'])} kanji, {len(parsed['vocabulary'])} vocabulary"
            a.out.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".toml.tmp")
            tmp.write_text(render(n, parsed, found, today), "utf-8")
            tomllib.loads(tmp.read_text("utf-8"))  # must parse back
            tmp.replace(target)
            print(f"level {n}: {counts} -> {target}")
            written.append(n)
        except (ParseError, urllib.error.URLError, TimeoutError) as error:
            print(f"level {n}: FAILED: {error}", file=sys.stderr)
            failed.append(n)
    print(f"done: {len(written)} written, {len(skipped)} skipped, {len(failed)} failed" +
          (f" ({', '.join(map(str, failed))})" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

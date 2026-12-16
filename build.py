#!/usr/bin/env python3
"""Compile a WaniKani level TOML into an Anki .apkg.

    python3 build.py levels/12.toml [-o out.apkg] [--common layout.toml]

Standard library only (Python 3.11+ for tomllib). The package is written in the
classic collection.anki2 layout, which every current Anki imports. It carries:
  * the "WaniKani recall" note type (templates and CSS from layout.toml): one card per item,
    reading and meaning are recalled together,
  * the "WaniKani SRS" deck preset (import it with "Import any deck presets"),
  * the notes, with new-card positions that follow the order of the level file.
Ids and guids are stable, so re-importing a rebuilt file updates instead of duplicating.

It also writes the wk_stages/ add-on (beside this script, or --addon-dir): it installs the stage
scheduler (buttons 1/2 = one stage down, 3/4 = one stage up) into Custom Scheduling and tags every
WaniKani note with its current stage, so the Browser can show and sort by it.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import itertools
import json
import re
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

try:
    import tomllib
except ModuleNotFoundError:
    sys.exit("This script needs Python 3.11+ (tomllib).")

WK = "https://www.wanikani.com"
KANJI_RE = re.compile("[\u3005\u3006\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
KINDS = (("radicals", "radical", "Radical"),
         ("kanji", "kanji", "Kanji"),
         ("vocabulary", "vocabulary", "Vocabulary"))

# Deck-option enums as Anki stores them (rslib deck_config.proto / schema 11 names).
GATHER = {"deck": 0, "ascending": 1, "descending": 2, "random_notes": 3,
          "random_cards": 4, "deck_random_notes": 5}
SORT = {"template": 0, "gathered": 1, "template_random": 2, "random_note": 3, "random": 4}
MIX = {"mix": 0, "after": 1, "before": 2}
LEECH = {"suspend": 0, "tag": 1}

SCHEMA = """
CREATE TABLE col (id integer primary key, crt integer not null, mod integer not null,
  scm integer not null, ver integer not null, dty integer not null, usn integer not null,
  ls integer not null, conf text not null, models text not null, decks text not null,
  dconf text not null, tags text not null);
CREATE TABLE notes (id integer primary key, guid text not null, mid integer not null,
  mod integer not null, usn integer not null, tags text not null, flds text not null,
  sfld integer not null, csum integer not null, flags integer not null, data text not null);
CREATE TABLE cards (id integer primary key, nid integer not null, did integer not null,
  ord integer not null, mod integer not null, usn integer not null, type integer not null,
  queue integer not null, due integer not null, ivl integer not null, factor integer not null,
  reps integer not null, lapses integer not null, left integer not null, odue integer not null,
  odid integer not null, flags integer not null, data text not null);
CREATE TABLE revlog (id integer primary key, cid integer not null, usn integer not null,
  ivl integer not null, lastIvl integer not null, factor integer not null,
  time integer not null, type integer not null);
CREATE TABLE graves (usn integer not null, oid integer not null, type integer not null);
CREATE INDEX ix_notes_usn on notes (usn);
CREATE INDEX ix_cards_usn on cards (usn);
CREATE INDEX ix_revlog_usn on revlog (usn);
CREATE INDEX ix_cards_nid on cards (nid);
CREATE INDEX ix_cards_sched on cards (did, queue, due);
CREATE INDEX ix_revlog_cid on revlog (cid);
CREATE INDEX ix_notes_csum on notes (csum);
"""

LATEX_PRE = ("\\documentclass[12pt]{article}\n\\special{papersize=3in,5in}\n"
             "\\usepackage[utf8]{inputenc}\n\\usepackage{amssymb,amsmath}\n"
             "\\pagestyle{empty}\n\\setlength{\\parindent}{0in}\n\\begin{document}\n")
LATEX_POST = "\\end{document}"


def die(msg: str) -> "NoReturn":  # noqa: F821
    sys.exit(f"error: {msg}")


def stable_id(text: str) -> int:
    return int(hashlib.sha1(text.encode("utf-8")).hexdigest()[:12], 16) + 2


def make_guid(text: str) -> str:
    digest = hashlib.sha1(text.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:10]


def field_checksum(first_field: str) -> int:
    plain = html.unescape(re.sub(r"<[^>]*>", "", first_field)).strip()
    return int(hashlib.sha1(plain.encode("utf-8")).hexdigest()[:8], 16)


def step_minutes(step: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd])\s*", step)
    if not m:
        die(f"bad learning step {step!r} (use forms like 10m, 4h, 2d)")
    return float(m[1]) * {"s": 1 / 60, "m": 1, "h": 60, "d": 1440}[m[2]]


def pick(table: dict, key: str, value: str) -> int:
    if value not in table:
        die(f"preset.{key} = {value!r}; allowed: {', '.join(table)}")
    return table[value]


# ------------------------------------------------------------ JSON builders --

def preset_json(p: dict, now: int) -> dict:
    return {
        "id": p["id"], "mod": now, "name": p["name"], "usn": -1,
        "maxTaken": 60, "autoplay": True, "timer": 0, "replayq": True, "dyn": False,
        "new": {
            "bury": bool(p["bury_new_siblings"]),
            "delays": [step_minutes(s) for s in p["learning_steps"]],
            "initialFactor": round(p["starting_ease"] * 1000),
            "ints": [p["graduating_interval"], p["easy_interval"], 7],
            "order": 1,  # sequential insertion (legacy value 1 = "due")
            "perDay": p["new_per_day"],
        },
        "rev": {
            "bury": bool(p["bury_review_siblings"]),
            "ease4": 1.3, "ivlFct": 1.0, "hardFactor": 1.2,
            "maxIvl": p["maximum_interval"], "perDay": p["reviews_per_day"],
        },
        "lapse": {
            "delays": [step_minutes(s) for s in p["relearning_steps"]],
            "leechAction": pick(LEECH, "leech_action", p["leech_action"]),
            "leechFails": p["leech_threshold"],
            "minInt": p["minimum_interval"],
            "mult": p["lapse_new_interval"],
        },
        "newMix": pick(MIX, "new_review_mix", p["new_review_mix"]),
        "newPerDayMinimum": 0,
        "interdayLearningMix": 0,
        "reviewOrder": 0,
        "newSortOrder": pick(SORT, "new_sort_order", p["new_sort_order"]),
        "newGatherPriority": pick(GATHER, "new_gather_order", p["new_gather_order"]),
        "buryInterdayLearning": bool(p["bury_interday_siblings"]),
    }


def default_preset_json(now: int) -> dict:
    return {
        "id": 1, "mod": now, "name": "Default", "usn": -1,
        "maxTaken": 60, "autoplay": True, "timer": 0, "replayq": True, "dyn": False,
        "new": {"bury": False, "delays": [1.0, 10.0], "initialFactor": 2500,
                "ints": [1, 4, 7], "order": 1, "perDay": 20},
        "rev": {"bury": False, "ease4": 1.3, "ivlFct": 1.0, "hardFactor": 1.2,
                "maxIvl": 36500, "perDay": 200},
        "lapse": {"delays": [10.0], "leechAction": 1, "leechFails": 8, "minInt": 1, "mult": 0.0},
        "newMix": 0, "newPerDayMinimum": 0, "interdayLearningMix": 0, "reviewOrder": 0,
        "newSortOrder": 0, "newGatherPriority": 0, "buryInterdayLearning": False,
    }


def deck_json(did: int, name: str, conf: int, desc: str, now: int) -> dict:
    return {
        "collapsed": False, "browserCollapsed": False, "conf": conf, "desc": desc, "dyn": 0,
        "extendNew": 0, "extendRev": 50, "id": did, "mod": now, "name": name, "usn": -1,
        "lrnToday": [0, 0], "newToday": [0, 0], "revToday": [0, 0], "timeToday": [0, 0],
    }


def model_json(nt: dict, deck_id: int, now: int) -> dict:
    fields = [{"name": n, "ord": i, "sticky": False, "rtl": False, "font": "Arial",
               "size": 20, "media": []} for i, n in enumerate(nt["fields"])]
    names = nt["fields"]

    def ords(*wanted: str) -> list[int]:
        return [names.index(w) for w in wanted]

    tmpls = []
    for i, t in enumerate(nt["templates"]):
        tmpls.append({"name": t["name"], "ord": i, "qfmt": t["front"].strip() + "\n",
                      "afmt": t["back"].strip() + "\n", "bqfmt": "", "bafmt": "",
                      "bfont": "", "bsize": 0, "did": None})
    # Legacy "req" block; current Anki recomputes it, old versions read it.
    req = [[0, "any", ords("Characters", "Image", "Hint")]]
    return {
        "css": nt["css"].strip() + "\n", "did": deck_id, "flds": fields, "id": str(nt["id"]),
        "latexPost": LATEX_POST, "latexPre": LATEX_PRE, "latexsvg": False, "mod": now,
        "name": nt["name"], "req": req[: len(tmpls)], "sortf": 0, "tags": [],
        "tmpls": tmpls, "type": 0, "usn": -1, "vers": [],
    }


# -------------------------------------------------------------------- items --

def esc(text: str) -> str:
    return html.escape(text, quote=False)


def load_items(level: dict, base: Path, media: list[Path]) -> list[dict]:
    out, seen = [], set()
    for key, kind, label in KINDS:
        for e in level.get("items", {}).get(key, []):
            meaning = e.get("meaning")
            if not meaning:
                die(f"{key}: entry without meaning: {e}")
            chars = e.get("chars", "")
            if kind == "radical":
                slug = e.get("slug") or re.sub(r"\s+", "-", meaning.strip().lower())
                url = f"{WK}/radicals/{slug}"
            else:
                if not chars:
                    die(f"{key}: entry without chars: {e}")
                url = f"{WK}/{kind}/{quote(chars)}"
            if url in seen:
                die(f"duplicate item {url}")
            seen.add(url)

            # Kana-only words are asked by meaning only, as on WaniKani.
            reading = e.get("reading", "") if KANJI_RE.search(chars) else ""
            image_html, hint_html = "", ""
            if not chars:
                if e.get("image"):
                    path = base / e["image"]
                    if path.is_file():
                        media.append(path)
                        image_html = f'<img src="wk-{path.name}">'
                    else:
                        print(f"warning: image {path} not found, using the kanji hint", file=sys.stderr)
                found = " ".join(esc(k) for k in e.get("found_in", []))
                hint_html = (f'<span class="hint-kanji">{found}</span>'
                             '<span class="hint-note">image-only radical, found in these kanji</span>')
            out.append({"kind": label, "url": url, "meaning": meaning, "reading": reading,
                        "chars": chars, "image": image_html, "hint": hint_html})
    if not out:
        die("no items found under [items]")
    return out


# -------------------------------------------------------------------- build --

def build(level_path: Path, common_path: Path, out_path: Path) -> list[tuple[str, str]]:
    common = tomllib.loads(common_path.read_text("utf-8"))
    level = tomllib.loads(level_path.read_text("utf-8"))
    nt, preset, deck = common["notetype"], common["preset"], level["deck"]
    for name in ("Meaning", "Reading", "Characters", "Type", "URL", "Image", "Hint"):
        if name not in nt["fields"]:
            die(f"note type lacks field {name}")

    media: list[Path] = []
    items = load_items(level, level_path.parent, media)

    now = int(time.time())
    ids = itertools.count(int(time.time() * 1000))
    tag_str = " " + " ".join(list(deck.get("tags", []))) + " "

    # Deck tree; every ancestor gets the same preset, so studying from the parent
    # deck keeps the same options as studying from the level deck.
    parts = deck["name"].split("::")
    decks = {"1": deck_json(1, "Default", 1, "", now)}
    for i in range(1, len(parts) + 1):
        name = "::".join(parts[:i])
        leaf = i == len(parts)
        did = deck["id"] if leaf else stable_id("deck:" + name)
        decks[str(did)] = deck_json(did, name, preset["id"],
                                    deck.get("description", "") if leaf else "", now)
    deck_id = deck["id"]

    models = {str(nt["id"]): model_json(nt, deck_id, now)}
    dconf = {"1": default_preset_json(now), str(preset["id"]): preset_json(preset, now)}
    conf = {"activeDecks": [deck_id], "addToCur": True, "collapseTime": 1200, "curDeck": deck_id,
            "curModel": str(nt["id"]), "dueCounts": True, "estTimes": True, "newBury": True,
            "newSpread": 0, "nextPos": len(items) + 1, "sortBackwards": False,
            "sortType": "noteFld", "timeLim": 0}

    study_order: list[tuple[str, str]] = []
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "collection.anki2"
        con = sqlite3.connect(db_path)
        con.executescript(SCHEMA)
        con.execute("INSERT INTO col VALUES(1,?,?,?,11,0,0,0,?,?,?,?,?)",
                    (1411124400, now * 1000, now * 1000, json.dumps(conf), json.dumps(models),
                     json.dumps(decks), json.dumps(dconf), "{}"))

        media_map = {}
        for idx, path in enumerate(dict.fromkeys(media)):
            media_map[str(idx)] = f"wk-{path.name}"

        for position, it in enumerate(items, start=1):
            values = {
                "Meaning": esc(it["meaning"]), "Reading": esc(it["reading"]),
                "Characters": esc(it["chars"]), "Type": it["kind"], "URL": it["url"],
                "Image": it["image"], "Hint": it["hint"],
            }
            flds = [values[n] for n in nt["fields"]]
            first = flds[0]
            nid = next(ids)
            tags = tag_str + it["kind"].lower() + " "
            con.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (nid, make_guid("wanikani-recall:" + it["url"]), nt["id"], now, -1, tags,
                         "\x1f".join(flds), first, field_checksum(first), 0, ""))
            # One card per item. due = position of the item in the level file,
            # so Anki shows the new cards in exactly that order.
            con.execute("INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (next(ids), nid, deck_id, 0, now, -1, 0, 0, position,
                         0, 0, 0, 0, 0, 0, 0, 0, ""))
            study_order.append((it["kind"], it["chars"] or it["meaning"]))
        con.commit()
        con.close()

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(db_path, "collection.anki2")
            z.writestr("media", json.dumps(media_map))
            for idx, path in enumerate(dict.fromkeys(media)):
                z.write(path, str(idx))
    return study_order


def verify(apkg: Path, expected: list[tuple[str, str]]) -> None:
    """Read the package back and confirm the study order matches the level file."""
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(apkg) as z:
            z.extract("collection.anki2", tmp)
        con = sqlite3.connect(Path(tmp) / "collection.anki2")
        rows = con.execute(
            "SELECT n.flds FROM cards c JOIN notes n ON n.id = c.nid "
            "ORDER BY c.due, c.ord").fetchall()
        con.close()
    got = []
    for (flds,) in rows:
        f = flds.split("\x1f")
        got.append((f[3], html.unescape(f[2]) or html.unescape(f[0])))
    if got != expected:
        die("card order in the package differs from the level file (this is a bug)")


# ---------------------------------------------------------- stage scheduler --

SCHEDULER_JS = r"""// wk-stages v2: WaniKani-style stages. Buttons 1 and 2 move a card down one stage,
// buttons 3 and 4 move it up one stage. Only decks matching "scope" are touched.
// Generated by build.py from layout.toml: edit the TOML, not this file.
(function () {
  var CFG = __CFG__;
  if (typeof ctx === "undefined" || !ctx || typeof ctx.deckName !== "string") return;
  if (ctx.deckName !== CFG.scope && ctx.deckName.indexOf(CFG.scope + "::") !== 0) return;
  var cur = states.current && states.current.normal;
  if (!cur) return; // filtered or preview card: keep Anki's own states

  // Stages 0..N-1 are learning steps (0 = lesson quiz, 1 = Apprentice 1, ...);
  // Master, Enlightened and Burned are review intervals.
  var N = CFG.stepsSecs.length;
  var REVIEW_DAYS = [CFG.masterDays, CFG.enlightenedDays, CFG.burnedDays];
  var LAST = N + REVIEW_DAYS.length - 1;

  function nearestReview(days) {
    var best = 0, bestDist = Infinity;
    for (var i = 0; i < REVIEW_DAYS.length; i++) {
      var dist = Math.abs(Math.log(Math.max(days, 1)) - Math.log(REVIEW_DAYS[i]));
      if (dist < bestDist) { bestDist = dist; best = i; }
    }
    return best;
  }

  var stage = 0, lapses = 0;
  if (cur.learning) {
    stage = Math.min(Math.max(N - cur.learning.remainingSteps, 0), N - 1);
  } else if (cur.review) {
    stage = N + nearestReview(cur.review.scheduledDays);
    lapses = cur.review.lapses || 0;
  } else if (cur.relearning) {
    stage = 1;
    lapses = (cur.relearning.review && cur.relearning.review.lapses) || 0;
  }

  function stateFor(s) {
    if (s < N) {
      return { learning: { remainingSteps: N - s, scheduledSecs: CFG.stepsSecs[s], elapsedSecs: 0 } };
    }
    return { review: { scheduledDays: REVIEW_DAYS[s - N], elapsedDays: 0,
                       easeFactor: CFG.ease, lapses: lapses, leeched: false } };
  }
  function down(s) { return s === 0 ? 0 : Math.max(1, s - CFG.down); }
  function up(s) { return Math.min(LAST, s + CFG.up); }

  states.again.normal = stateFor(down(stage));
  states.hard.normal = stateFor(down(stage));
  states.good.normal = stateFor(up(stage));
  states.easy.normal = stateFor(up(stage));
})();
"""

ADDON_PY = r'''"""WaniKani stages for Anki (generated by build.py from layout.toml).

* Installs scheduler.js into Custom Scheduling: buttons 1/2 move a card one stage down,
  buttons 3/4 one stage up.
* Keeps one stage tag (00-new, 01-apprentice-1, ... 10-burned) on every WaniKani note, so the
  Browser can show the stage (Tags column) and sort by it (the stage tag sorts first).
"""
import json
import re
import time
import traceback
from math import log
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "config.json").read_text("utf-8"))
JS = (HERE / "scheduler.js").read_text("utf-8")
MARK = "// wk-stages"
KEY = "cardStateCustomizer"

STEPS = CFG["steps"]              # learning stages 0..STEPS-1 (0 = lesson quiz)
REVIEW_DAYS = CFG["reviewDays"]   # review stages: Master, Enlightened, Burned
NAMES = CFG["names"]              # one name per stage


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


TAGS = ["%02d-%s" % (i, _slug(name)) for i, name in enumerate(NAMES)]
NEW_TAG = "00-new"
ALL_TAGS = set(TAGS) | {NEW_TAG}


def stage_of(ctype, left, ivl):
    """Stage of a card from its stored data. Mirrors scheduler.js.
    ctype: 0 new, 1 learning, 2 review, 3 relearning."""
    if ctype == 0:
        return 0
    if ctype == 2:
        days = max(ivl, 1)
        nearest = min(range(len(REVIEW_DAYS)), key=lambda i: abs(log(days) - log(REVIEW_DAYS[i])))
        return STEPS + nearest
    if ctype == 3:
        return 1
    return min(max(STEPS - (left % 1000), 0), STEPS - 1)


def tag_for(ctype, left, ivl):
    return NEW_TAG if ctype == 0 else TAGS[stage_of(ctype, left, ivl)]


def _save(col, notes):
    """Write notes without adding an undo entry (so Undo still undoes your last answer)."""
    try:
        col._backend.update_notes(notes=[n._to_backend_note() for n in notes], skip_undo_entry=True)
    except Exception:
        for note in notes:
            note.flush()


def refresh(col):
    """Give every WaniKani note the tag of its card's current stage. Returns the number of notes changed."""
    scope = CFG["scope"]
    ids = [d.id for d in col.decks.all_names_and_ids()
           if d.name == scope or d.name.startswith(scope + "::")]
    notetype = col.models.by_name(CFG["notetype"])
    if not ids or not notetype:
        return 0
    marks = ",".join(str(int(i)) for i in ids)
    rows = col.db.all(
        "select n.id, n.tags, c.type, c.left, c.ivl from cards c join notes n on n.id = c.nid "
        "where n.mid = ? and (c.did in (%s) or c.odid in (%s))" % (marks, marks), notetype["id"])
    wanted = {}
    for nid, tags, ctype, left, ivl in rows:
        want = tag_for(ctype, left, ivl)
        if [t for t in tags.split() if t in ALL_TAGS] != [want]:
            wanted[nid] = want
    notes = []
    for nid, want in wanted.items():
        note = col.get_note(nid)
        note.tags = [t for t in note.tags if t not in ALL_TAGS] + [want]
        notes.append(note)
    if notes:
        _save(col, notes)
    return len(notes)


def install_js(col):
    """Put scheduler.js into Custom Scheduling. Returns a short message, or "" if nothing changed."""
    current = col.get_config(KEY, "") or ""
    if current == JS:
        return ""
    if current.strip() and not current.lstrip().startswith(MARK):
        return "Custom Scheduling already holds other code, left untouched"
    col.set_config(KEY, JS)
    return "scheduler installed"


try:
    from aqt import gui_hooks, mw
    from aqt.qt import QAction
    from aqt.utils import tooltip
except ImportError:  # imported outside Anki (tests)
    mw = None


def _log():
    traceback.print_exc()


def _on_profile_open(*_args):
    if mw.col is None:
        return
    messages = []
    try:
        message = install_js(mw.col)
        if message:
            messages.append(message)
    except Exception:
        _log()
    try:
        changed = refresh(mw.col)
        if changed:
            messages.append("%d stage tags updated" % changed)
    except Exception:
        _log()
    if messages:
        tooltip("WaniKani stages: " + "; ".join(messages), period=8000)


def _on_sync_finished(*_args):
    try:
        if mw.col is not None:
            refresh(mw.col)
    except Exception:
        _log()


_last_refresh = [0.0]


def _on_browser_search(context):
    """Refresh the stage tags before the Browser searches, so sorting by stage is current."""
    now = time.monotonic()
    if mw.col is None or now - _last_refresh[0] < 3:
        return
    _last_refresh[0] = now
    try:
        if refresh(mw.col) and getattr(context, "browser", None) is not None:
            context.browser.sidebar.refresh()
    except Exception:
        _log()


def _on_menu_action(*_args):
    try:
        changed = refresh(mw.col)
        tooltip("WaniKani stages: %d stage tags updated" % changed)
    except Exception:
        _log()
        tooltip("WaniKani stages: refresh failed, see the console")


if mw is not None:
    gui_hooks.profile_did_open.append(_on_profile_open)
    gui_hooks.sync_did_finish.append(_on_sync_finished)
    gui_hooks.browser_will_search.append(_on_browser_search)
    _action = QAction("WaniKani: refresh stage tags", mw)
    _action.triggered.connect(_on_menu_action)
    mw.form.menuTools.addAction(_action)
'''


def write_scheduler(common: dict, folder: Path) -> Path:
    p, s = common["preset"], common["stages"]
    steps = [round(step_minutes(x) * 60) for x in p["learning_steps"]]
    master, enlightened, burned = p["graduating_interval"], s["enlightened_interval"], p["maximum_interval"]
    if not steps or steps != sorted(steps):
        die("preset.learning_steps must be a non-empty, increasing list")
    if not master < enlightened < burned:
        die("need graduating_interval < stages.enlightened_interval < maximum_interval")
    if s["down"] < 1 or s["up"] < 1:
        die("stages.down and stages.up must be at least 1")
    names = s["names"]
    if len(names) != len(steps) + 3:
        die(f"stages.names needs {len(steps) + 3} entries (lesson + learning steps, then Master, "
            f"Enlightened, Burned), got {len(names)}")
    cfg = {"scope": s["scope"], "stepsSecs": steps, "masterDays": master,
           "enlightenedDays": enlightened, "burnedDays": burned,
           "ease": p["starting_ease"], "down": s["down"], "up": s["up"]}
    addon_cfg = {"scope": s["scope"], "notetype": common["notetype"]["name"], "steps": len(steps),
                 "reviewDays": [master, enlightened, burned], "names": names}
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "scheduler.js").write_text(SCHEDULER_JS.replace("__CFG__", json.dumps(cfg)), "utf-8")
    (folder / "config.json").write_text(json.dumps(addon_cfg, ensure_ascii=False, indent=2) + "\n", "utf-8")
    (folder / "__init__.py").write_text(ADDON_PY, "utf-8")
    return folder


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("level", type=Path, help="level TOML, e.g. levels/12.toml")
    ap.add_argument("-o", "--output", type=Path, help="output .apkg (default: [deck].output next to the level file)")
    ap.add_argument("--common", type=Path, default=Path(__file__).with_name("layout.toml"),
                    help="shared note type + preset TOML (default: layout.toml beside this script)")
    ap.add_argument("--addon-dir", type=Path, default=Path(__file__).resolve().parent / "wk_stages",
                    help="where to write the Anki add-on (default: wk_stages beside this script)")
    a = ap.parse_args()

    level = tomllib.loads(a.level.read_text("utf-8"))
    out = a.output or a.level.parent / level["deck"].get("output", a.level.stem + ".apkg")
    order = build(a.level, a.common, out)
    verify(out, order)
    addon = write_scheduler(tomllib.loads(a.common.read_text("utf-8")), a.addon_dir)

    counts = {k: sum(1 for x in order if x[0] == k) for k in ("Radical", "Kanji", "Vocabulary")}
    print(f"wrote {out}")
    print(f"  items: {counts['Radical']} radicals, {counts['Kanji']} kanji, {counts['Vocabulary']} vocabulary"
          f"  ->  {len(order)} cards")
    print("  first cards in study order:")
    for kind, text in order[:6]:
        print(f"    {kind:<10} {text}")
    print(f"wrote {addon}/  (Anki add-on: stage scheduler + stage tags; copy it into Anki's addons21 folder)")


if __name__ == "__main__":
    main()

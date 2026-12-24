"""Audio-safe keep edges: every cut a keep-writing tool makes lands in the
quietest moment near where it was asked for, never inside a word.

WHY (judges, Oct 2026 round 7)

The transcript's word times are not the sound. Whisper marks the voiced
core of a word: its onset can sit 50-80 ms after the real one and its end
before the release of the last consonant. Cutting on those times — or a
few hundredths off them — clipped words the viewer hears:

  * Elon's hook kept 130.80 for 'ever' (sound from ~130.75): "somebody
    was... 'ver good"; its first span ended 30 ms inside 'was';
  * the Jobs cut at 9.25 s left the tail of 'fonts,' at -13 dBFS and
    chopped it into room tone;
  * Thiel's edit log carried eleven "boundary lands inside the word"
    warnings that nobody acted on.

So the keep tools no longer only warn: each edge of a real cut they write
(not the source's own start or end, not a split of one continuous run) is
moved, before the write, to the quietest point within REACH_S of where it
was written — measured on the source's sound over a window a little wider
than the crossfade the renderer joins with (renderer.JOIN_XFADE_S), on the
hundredths grid the EDL stores. The transcript bounds the search, so a cut
never reaches into the word on its far side:

  * an edge the transcript puts inside a word, where the sound is loud, is
    a mid-word cut: it moves OUT of the word (a start before its onset, an
    end past its release), to the quietest point there — unless it keeps
    less than KEEP_WORD_FRAC of the word: then it was aimed at the word's
    far edge and moves past the word, which is cut (_past_word);
  * an edge the transcript puts inside a word where the sound is already
    quiet is the transcript being early or late: it is left where it is;
  * any other edge moves only when a point within reach is at least
    MIN_GAIN_DB quieter (the gap between two words, a breath's end);
  * an edge still in sound after that (a trailing 's', a breath) reaches
    up to TAIL_REACH_S into the removed side for the first quiet point, and
    a start may sit ONSET_SLACK_S past an early transcript onset;
  * an END is judged a frame either side too: on the renderer's block
    clock a span's sound is a whole number of frames long, so it really
    cuts up to a frame from the keep's end (a start is exact).

Without the source's sound (a test context, a lane that cannot read it) an
edge inside a word moves to the word's edge with a short pad, and nothing
else moves. Every move is reported, with the level before and after.

Pure functions over (keep, words, a level reader); ``source_levels`` is the
one reader that touches media (a single ffmpeg call over short windows).
"""
from __future__ import annotations

import bisect
import math
import os
import shutil
import subprocess
import tempfile
import time

import http_inputs

REACH_S = 0.08          # how far an edge may move (the judges' ±80 ms)
CROSSFADE_S = 0.012     # what renderer.JOIN_XFADE_S mixes at a cut
# The level AT a cut is read over a little more than the crossfade: a
# 12 ms window finds one-cycle dips inside a decaying word (Elon's
# 'Actually,' read -41 dB at 129.26 between -30 dB neighbours), which are
# not pauses.
LEVEL_WIN_S = 0.024
GRID_S = 0.01           # EDL keep times are hundredths (schemas._r)
MIN_GAIN_DB = 3.0       # a move must buy at least this much quiet
QUIET_DB = 8.0          # within this of the local floor = already quiet
QUIET_ABS_DB = -42.0    # ...or this quiet outright (room tone, a pause)
LOUD_ABS_DB = -30.0     # this loud is sound at a cut whatever its floor
TAIL_REACH_S = 0.25     # an edge still in sound looks this far into the cut
# A start on a CONTIGUOUS transcript boundary (the removed word ends where
# the kept one starts) that is already in sound looks back this far for the
# pause before the kept word — the index's onsets run 50-110 ms late there.
CONTIGUOUS_S = 0.02
ONSET_LEAD_S = 0.12
ONSET_DIP_DB = 12.0     # ...for a dip this far under the sound at the cut
ONSET_SLACK_S = 0.03    # a start may sit this far past the transcript onset
FAR_MARGIN_S = 0.03     # ...stopping this short of the removed side's word
FLOOR_REACH_S = 0.30    # the local floor: the quietest point this close
DIST_DB_PER_S = 20.0    # 0.2 dB per 10 ms: the nearer of two equal minima
WORD_EPS = 0.011        # word containment, as audit.word_at_boundary
# Without the sound: an edge inside a word moves to its edge, padded (the
# transcript's onset runs late and its end early).
PAD_START_S = 0.04
PAD_END_S = 0.08
# An edge keeping less than this share of the word it lands in was aimed at
# the word's FAR edge (audit.KEEP_WORD_FRAC): it moves past the word, which
# is cut, instead of out to the near side, which kept the stutter or doubled
# word the editor was removing ('Yeah.|We', kept 16%; Oct 2026).
KEEP_WORD_FRAC = 0.4
SR = 16000
FETCH_PAD_S = FLOOR_REACH_S + 0.1
MAX_INPUTS = 24         # windows per ffmpeg call
SILENT_DB = -90.0


# ── which edges are cuts ────────────────────────────────────────────────

def cut_edges(keep, duration=None, prev_keep=None):
    """[(span index, 'start'|'end', time)] for every keep edge that is a
    real cut this write introduces: not the source's start or end, not an
    edge where two spans touch (one continuous run, split for a camera or a
    speed change), and not an edge the previous keep already had."""
    old = set()
    for s, e in prev_keep or []:
        old.add(("start", round(float(s), 2)))
        old.add(("end", round(float(e), 2)))
    out = []
    spans = [(float(s), float(e)) for s, e in keep or []]
    for i, (s, e) in enumerate(spans):
        if s > 0.005 and not (i and abs(spans[i - 1][1] - s) < 0.011) \
                and ("start", round(s, 2)) not in old:
            out.append((i, "start", s))
        last = duration is not None and e >= float(duration) - 0.005
        if not last and not (i + 1 < len(spans)
                             and abs(spans[i + 1][0] - e) < 0.011) \
                and ("end", round(e, 2)) not in old:
            out.append((i, "end", e))
    return out


# ── the transcript's bounds ─────────────────────────────────────────────

class _Words:
    def __init__(self, words):
        rows = []
        for w in words or []:
            try:
                t0 = float(w["t0"] if isinstance(w, dict) else w.t0)
                t1 = float(w["t1"] if isinstance(w, dict) else w.t1)
                text = (w.get("w") if isinstance(w, dict) else w.w) or ""
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if t1 > t0:
                rows.append((t0, t1, str(text)))
        rows.sort()
        self.rows = rows
        self.starts = [r[0] for r in rows]
        self.ends = sorted(r[1] for r in rows)

    def inside(self, b):
        """The word whose interior strictly holds b, or None."""
        i = bisect.bisect_right(self.starts, b)
        for t0, t1, text in self.rows[max(0, i - 3):i]:
            if t0 + WORD_EPS < b < t1 - WORD_EPS:
                return (t0, t1, text)
        return None

    # A word edge within WORD_EPS of t is AT t (the containment rule):
    # the index times words to 5 ms and the EDL keeps hundredths, so a start
    # written at 1574.15 for 'a' (1574.155) sits 5 ms before 'pulling' ends
    # — 'pulling' is the removed side's word there, which the tail reach
    # must not cross (it reached 0.24 s back into it; Oct 2026).
    def end_before(self, t):
        """The latest word end at or before t (+WORD_EPS), or None."""
        i = bisect.bisect_right(self.ends, t + WORD_EPS)
        return self.ends[i - 1] if i else None

    def start_after(self, t):
        """The earliest word start at or after t (-WORD_EPS), or None."""
        i = bisect.bisect_left(self.starts, t - WORD_EPS)
        return self.starts[i] if i < len(self.starts) else None

    def word_starting(self, t):
        i = bisect.bisect_left(self.starts, t - 1e-6)
        return self.rows[i] if i < len(self.rows) else None

    def word_ending(self, t):
        best = None
        for t0, t1, text in self.rows:
            if t1 <= t + 1e-6 and (best is None or t1 > best[1]):
                best = (t0, t1, text)
        return best


def _grid(lo, hi):
    a = int(math.ceil(lo / GRID_S - 1e-6))
    b = int(math.floor(hi / GRID_S + 1e-6))
    return [round(k * GRID_S, 2) for k in range(a, b + 1)]


def _quietest(level, lo, hi, b):
    """(t, dB) — the quietest hundredth in [lo, hi], nearer ones preferred
    among near-equals; None when there is none or no sound to read."""
    best = None
    for t in _grid(lo, hi):
        db = level(t)
        if db is None:
            return None
        cost = db + DIST_DB_PER_S * abs(t - b)
        if best is None or cost < best[2] - 1e-9:
            best = (t, db, cost)
    return None if best is None else (best[0], best[1])


def _floor(level, b):
    vals = [level(t) for t in _grid(b - FLOOR_REACH_S, b + FLOOR_REACH_S)]
    vals = [v for v in vals if v is not None]
    return min(vals) if vals else None


def place_edge(side, b, words, level=None, lo_limit=None, hi_limit=None,
               _may_drop=True):
    """Where one cut edge should sit: a dict {t, why, word, db_was, db,
    loud} (t == b when it stays). ``side`` is 'start' (sound kept AFTER b)
    or 'end' (sound kept BEFORE b). ``level(t)`` is the source's level
    (dBFS) over the crossfade centred on t, or None without sound.

    The search never crosses into the word on the REMOVED side (for a
    start, the word before; for an end, the word after) and, when the
    transcript puts b inside a word, never moves further into it: a
    mid-word edge only moves out of its word."""
    ws = words if isinstance(words, _Words) else _Words(words)
    lo_limit = 0.0 if lo_limit is None else float(lo_limit)
    hi_limit = math.inf if hi_limit is None else float(hi_limit)
    hit = ws.inside(b)
    if _may_drop and hit and _kept_share(side, b, hit) < KEEP_WORD_FRAC:
        return _past_word(side, b, hit, ws, level, lo_limit, hi_limit)
    db_b = level(b) if level else None
    out = {"t": b, "why": None, "word": hit[2] if hit else None,
           "db_was": db_b, "db": db_b, "loud": False}
    if db_b is None:
        if not hit:
            return out
        t0, t1, _text = hit
        if side == "start":
            prv = ws.end_before(t0)
            t = t0 - PAD_START_S
            if prv is not None:
                t = max(t, prv + 0.01)
            t = math.floor(min(t, t0) / GRID_S + 1e-6) * GRID_S
        else:
            nxt = ws.start_after(t1)
            t = t1 + PAD_END_S
            if nxt is not None:
                t = min(t, nxt - 0.01)
            t = math.ceil(max(t, t1) / GRID_S - 1e-6) * GRID_S
        t = round(min(max(t, lo_limit), hi_limit), 2)
        if abs(t - b) >= 0.005:
            out.update(t=t, why="word")
        return out
    floor = _floor(level, b)
    loud = _is_loud(db_b, floor)
    if hit and not loud:
        # The transcript holds a word here but the sound is quiet: its
        # timing is off (Whisper's onsets run late, its ends early).
        out["quiet_already"] = True
        return out
    onset = None
    if side == "start":
        far = ws.end_before(hit[0] if hit else b)
        lo = b - REACH_S if far is None else max(b - REACH_S, far)
        if hit:
            hi = b
        else:
            onset = ws.start_after(b)
            # Whisper's onset can also run EARLY (Elon's 'if': 129.28 in the
            # transcript, sound from 129.30): the pause may sit just past it.
            hi = b + REACH_S if onset is None \
                else min(b + REACH_S, onset + ONSET_SLACK_S)
            if far is not None and b - far <= CONTIGUOUS_S and loud:
                # ...but on a contiguous boundary already in sound the
                # kept word is sounding (the index's onsets run LATE there):
                # a pause just past it is the gap after that word, and
                # moving there drops it (JRE #2190 s10, 'there' 911.16-911.20
                # under an index onset of 911.21).
                hi = b
    else:
        far = ws.start_after(hit[1] if hit else b)
        hi = b + REACH_S if far is None else min(b + REACH_S, far)
        if hit:
            lo = b
        else:
            prv = ws.end_before(b)
            lo = b - REACH_S if prv is None else max(b - REACH_S, prv)
    lo, hi = max(lo, lo_limit), min(hi, hi_limit)
    q = _quietest(level, min(lo, b), max(hi, b), b) \
        if hi >= lo - 1e-9 else None
    if q is not None and onset is not None and q[0] > onset + 1e-6 and \
            _is_loud(q[1], floor):
        # past the transcript's onset only into a real pause
        q = _quietest(level, min(lo, b), max(min(hi, onset), b), b)
    if q is None:
        out["loud"] = loud
        return out
    t, db = q
    if abs(t - b) >= 0.005 and db_b - db >= MIN_GAIN_DB:
        out.update(t=t, db=db, why="word" if hit else "quiet")
        loud = _is_loud(db, floor)
    if loud and side == "start" and not hit:
        onset = _contiguous_onset(b, ws, level, lo_limit,
                                  out["db"] if out["db"] is not None else db_b)
        if onset is not None:
            out.update(t=onset[0], db=onset[1], why="quiet")
            loud = False
    if loud:
        # Still in sound: a word's release (a trailing 's', a breath) runs
        # past Whisper's end and an onset starts before its start. Reach
        # further into the REMOVED side — keeping more of the release or
        # the lead-in, never the far word — for the nearest quiet point.
        if side == "end":
            far = ws.start_after(hit[1] if hit else b)
            hi = b + TAIL_REACH_S if far is None \
                else min(b + TAIL_REACH_S, far - FAR_MARGIN_S)
            grid = _grid(out["t"], min(hi, hi_limit))
        else:
            far = ws.end_before(hit[0] if hit else b)
            lo = b - TAIL_REACH_S if far is None \
                else max(b - TAIL_REACH_S, far + FAR_MARGIN_S)
            grid = list(reversed(_grid(max(lo, lo_limit), out["t"])))
        for k, x in enumerate(grid):
            dx = level(x)
            if dx is None:
                break
            if not _is_loud(dx, floor):
                # settle on the local minimum just past the first quiet point
                best = (x, dx)
                for y in grid[k + 1:k + 4]:
                    dy = level(y)
                    if dy is None or dy >= best[1]:
                        break
                    best = (y, dy)
                out.update(t=best[0], db=best[1],
                           why="word" if hit else "quiet")
                loud = False
                break
    out["loud"] = loud
    return out


def _contiguous_onset(b, ws, level, lo_limit, db_at):
    """(t, dB) of the pause a START at b really follows, or None.

    The transcript ends the removed word exactly where the kept one starts
    (CONTIGUOUS_S): an aligner's boundary, not a pause, and the index's
    onsets run 50-110 ms late there. When the sound at b is already running
    and a clear dip (ONSET_DIP_DB under it) sits within ONSET_LEAD_S before
    b, the kept word began after that dip: the start belongs there. The
    owner's JRE #2190 run (Oct 15): 'Galaxy' kept from 3931.95 (-13 dB),
    its sound rising from 3931.86 after a -37 dB pause at 3931.84; the cut
    read 'Policy Quest' and took a fix pass and a local ASR to find."""
    far = ws.end_before(b)
    if far is None or b - far > CONTIGUOUS_S:
        return None
    q = _quietest(level, max(b - ONSET_LEAD_S, lo_limit), b - 0.02, b)
    if q is None or db_at is None or db_at - q[1] < ONSET_DIP_DB:
        return None
    return q


def _kept_share(side, b, hit):
    t0, t1 = hit[0], hit[1]
    span = max(1e-6, t1 - t0)
    return (t1 - b) / span if side == "start" else (b - t0) / span


def _past_word(side, b, hit, ws, level, lo_limit, hi_limit):
    """place_edge for an edge that keeps only a sliver of its word: the
    word is cut — a start moves past its end, an end before its start —
    placed there as an edge between words (never back into the word)."""
    t0, t1, text = hit
    # on the hundredths grid the edge rounds toward the cut word, never
    # into the kept word that may touch it (the index times words to 5 ms)
    edge = (math.floor(t1 / GRID_S + 1e-6) if side == "start"
            else math.ceil(t0 / GRID_S - 1e-6)) * GRID_S
    edge = round(min(max(edge, lo_limit), hi_limit), 2)
    if ws.inside(edge) == hit:
        # the span's own limits keep the edge inside the word (a span that
        # ends just past it): it cannot be cut here, so it is kept whole as
        # before (this used to recurse until RecursionError, which dropped
        # the whole write's audio-safe placement)
        return place_edge(side, b, ws, level, lo_limit, hi_limit, _may_drop=False)
    db_b = level(b) if level else None
    got = place_edge(side, edge, ws, level, lo_limit, hi_limit, _may_drop=False)
    t = got["t"]
    if level is None:
        # no sound to read: clear the word's release (Whisper ends it early)
        # or its onset (it starts it late), never reaching the next word
        if side == "start":
            nxt = ws.start_after(t1)
            pad = PAD_END_S if nxt is None else min(PAD_END_S, max(0.0, nxt - t1) / 2)
            t = math.floor((t1 + pad) / GRID_S + 1e-6) * GRID_S
        else:
            prv = ws.end_before(t0)
            pad = PAD_START_S if prv is None else min(PAD_START_S, max(0.0, t0 - prv) / 2)
            t = math.ceil((t0 - pad) / GRID_S - 1e-6) * GRID_S
        t = round(min(max(t, lo_limit), hi_limit), 2)
    out = {"t": b, "why": None, "word": text, "db_was": db_b,
           "db": got.get("db"), "loud": bool(got.get("loud")), "dropped": True}
    if abs(t - b) >= 0.005:
        out.update(t=t, why="word")
    return out


def _is_loud(db, floor):
    """Sound (not a pause) at a cut: past the room-tone level and either
    plainly loud or well over the local floor."""
    return db > QUIET_ABS_DB and (db > LOUD_ABS_DB or floor is None
                                  or db > floor + QUIET_DB)


def _robust(level, slack):
    """level(t) as the loudest of t and t +- slack: where the renderer may
    really cut. On the block clock a kept span's sound is exactly as long as
    its block — a whole number of frames — so its END lands up to a frame
    either side of the keep's end (renderer.block_clock); a span's start is
    exact."""
    if level is None or not slack:
        return level

    def lv(t):
        vals = [level(round(t + d, 4)) for d in (-slack, 0.0, slack)]
        return None if any(v is None for v in vals) else max(vals)
    return lv


def refine_keep(keep, words, duration=None, prev_keep=None, level=None,
                end_slack=0.0, content_end=None):
    """(new keep, moves, checked): every cut edge this write introduces
    (cut_edges) placed by place_edge. moves: [{side, old, new, why, word,
    db_was, db}]; checked: how many edges were read against the sound.
    ``end_slack`` (seconds, a frame): an END is placed where the sound is
    quiet that far either side too (_robust). Spans stay sorted and never
    cross their neighbours; a span the moves would leave shorter than
    0.05 s keeps its edges. ``content_end`` (source seconds, the upload's
    measured last picture: index.source_screen.safe_end_s) bounds an END
    written at or before it: the quiet point is never looked for in the
    black or the slate after the picture ends (EDIT-CORE gate, 17 Nov 2026:
    p5717's end at 91.42 moved to 91.63 into the music video's black end)."""
    spans = [[float(s), float(e)] for s, e in keep or []]
    if not spans:
        return spans, [], 0
    ws = _Words(words)
    end_level = _robust(level, end_slack)
    moves, checked = [], 0
    for i, side, b in cut_edges(spans, duration, prev_keep):
        lo_limit = spans[i - 1][1] + 0.02 if side == "start" and i else 0.0
        hi_limit = (spans[i + 1][0] - 0.02 if side == "end"
                    and i + 1 < len(spans) else
                    (float(duration) if duration is not None else None))
        if side == "start":
            hi_limit = spans[i][1] - 0.05
        else:
            lo_limit = spans[i][0] + 0.05
            if content_end is not None and b <= float(content_end) + 1e-6:
                hi_limit = (float(content_end) if hi_limit is None
                            else min(hi_limit, float(content_end)))
        got = place_edge(side, b, ws, end_level if side == "end" else level,
                         lo_limit, hi_limit)
        if got.get("db_was") is not None:
            checked += 1
        if got["why"] is None:
            if got.get("quiet_already"):
                moves.append({"side": side, "old": b, "new": b,
                              "why": "quiet_word", "word": got["word"],
                              "db_was": got["db_was"], "db": got["db"]})
            elif got.get("loud"):
                moves.append({"side": side, "old": b, "new": b,
                              "why": "loud", "word": got["word"],
                              "db_was": got["db_was"], "db": got["db"]})
            continue
        new = round(got["t"], 2)
        spans[i][0 if side == "start" else 1] = new
        moves.append({"side": side, "old": b, "new": new, "why": got["why"],
                      "word": got["word"], "db_was": got["db_was"],
                      "db": got["db"], "loud": bool(got.get("loud")),
                      "dropped": bool(got.get("dropped"))})
    spans = [s for s in spans if s[1] - s[0] >= 0.05]
    spans.sort(key=lambda x: x[0])
    merged = []
    for s, e in spans:
        if merged and s <= merged[-1][1] + 1e-6:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged, moves, checked


def report(moves, checked):
    """The lines a keep tool appends to its result ([] when nothing to say)."""
    real = [m for m in moves if m["why"] in ("quiet", "word")]
    kept = [m for m in moves if m["why"] == "quiet_word"]
    loud = [m for m in moves if m["why"] == "loud"
            or (m["why"] in ("quiet", "word") and m.get("loud"))]
    if not real and not kept and not loud:
        return []
    bits = []
    for m in real:
        lvl = ""
        if m.get("db_was") is not None and m.get("db") is not None:
            lvl = f", {m['db_was']:.0f} -> {m['db']:.0f} dB"
        what = (f"past '{m['word']}', which it kept only a sliver of: cut"
                if m["why"] == "word" and m["word"] and m.get("dropped") else
                f"out of '{m['word']}'" if m["why"] == "word" and m["word"]
                else "to the quiet point")
        bits.append(f"{m['side']} {m['old']:g}->{m['new']:g} ({what}{lvl})")
    lines = []
    if real:
        basis = ("measured on the source sound" if checked
                 else "no source sound to measure: moved to the word's edge")
        lines.append(
            f"AUDIO-SAFE CUTS: moved {len(real)} keep edge"
            f"{'s' if len(real) != 1 else ''} so no cut clips a word ({basis}): "
            + "; ".join(bits) + ". Pass snap_to_words=false to keep exact "
            "times.")
    if kept:
        lines.append(
            "AUDIO-SAFE CUTS: " + ", ".join(
                f"{m['old']:g}" for m in kept)
            + " sit in quiet sound although the transcript places a word "
            "there (its timing is off): left as written.")
    if loud:
        lines.append(
            "AUDIO-SAFE CUTS: no pause within 80 ms of "
            + ", ".join(f"{m['side']} {m['new']:g} ({m['db']:.0f} dB)"
                        for m in loud)
            + ": the cut joins running speech or sound (a crossfade "
            "softens it, it cannot hide it). Keep it only if it sounds "
            "clean; else cut at a breath or sentence end.")
    return lines


def clipped_onsets(keep, words, duration=None, level=None, prev_keep=None):
    """START edges that cut the onset of the word they keep: each real cut
    start (cut_edges) on a contiguous transcript boundary, already in sound,
    with a clear pause just before it (_contiguous_onset) —
    [{"b", "t", "db_b", "db_t", "word"}]. For writes that keep their exact
    times (snap_to_words=false, an edit batch) and for the render's audit,
    which otherwise judge an edge only against the transcript's words: five
    of the JRE #2190 run's 24 shorts went back for a clipped first word."""
    if level is None:
        return []
    ws = words if isinstance(words, _Words) else _Words(words)
    spans = [(float(s), float(e)) for s, e in keep or []]
    out = []
    for i, side, b in cut_edges(spans, duration, prev_keep):
        if side != "start" or ws.inside(b):
            continue
        db_b = level(b)
        if db_b is None or not _is_loud(db_b, _floor(level, b)):
            continue
        lo_limit = spans[i - 1][1] + 0.02 if i else 0.0
        got = _contiguous_onset(b, ws, level, lo_limit, db_b)
        if got is None:
            continue
        nxt = ws.word_starting(b)
        out.append({"b": b, "t": got[0], "db_b": db_b, "db_t": got[1],
                    "word": nxt[2] if nxt else None})
    return out


def onset_lines(found):
    """One line per clipped onset (clipped_onsets)."""
    return [f"start {f['b']:g} clips the onset of "
            + (f"'{f['word']}'" if f.get("word") else "the word it keeps")
            + f": its sound is already running there ({f['db_b']:.0f} dB) "
            f"after a pause at {f['t']:g} ({f['db_t']:.0f} dB) — start at "
            f"{f['t']:g}" for f in found]


def clipped_releases(keep, words, duration=None, level=None, prev_keep=None):
    """Ends on an early ASR boundary that still cut audible word release.

Require a nearby kept word, loud sound at the cut and a measured quiet point
after it, before the next word. Continuous speech/music with no such evidence
is not classified as a clipped release. Source edges and existing seams stay.
"""
    if level is None:
        return []
    ws = words if isinstance(words, _Words) else _Words(words)
    spans = [(float(s), float(e)) for s, e in keep or []]
    out = []
    for i, side, b in cut_edges(spans, duration, prev_keep):
        if side != 'end' or ws.inside(b):
            continue
        word = ws.word_ending(b)
        if not word or b - word[1] > TAIL_REACH_S:
            continue
        db_b = level(b)
        if db_b is None or not _is_loud(db_b, _floor(level, b)):
            continue
        limit = spans[i + 1][0] if i + 1 < len(spans) else duration
        got = place_edge('end', b, ws, level, lo_limit=b, hi_limit=limit)
        if got['t'] > b + .005 and not got.get('loud') and got.get('db') is not None \
                and db_b - got['db'] >= ONSET_DIP_DB:
            out.append({'b': b, 't': got['t'], 'db_b': db_b, 'db_t': got['db'], 'word': word[2]})
    return out


def release_lines(found):
    return [f"end {f['b']:g} clips the release of '{f['word']}': its sound is still "
            f"running ({f['db_b']:.0f} dB), before a pause at {f['t']:g} "
            f"({f['db_t']:.0f} dB) — end at {f['t']:g}" for f in found]


def unsafe_edges(keep, words, duration=None, prev_keep=None, level=None):
    """Advisory form for writers that must keep their exact times (an edit
    batch): [(side, old, suggested, why)] for each edge refine_keep would
    move."""
    _new, moves, _checked = refine_keep(keep, words, duration, prev_keep,
                                        level)
    return [(m["side"], m["old"], m["new"], m["why"]) for m in moves
            if m["why"] in ("quiet", "word", "loud")]


# ── reading the sound ───────────────────────────────────────────────────

def _windows(times, duration=None):
    """Merged fetch windows around edge times: [(a, b)]."""
    spans = []
    for t in sorted(float(x) for x in times):
        a = max(0.0, t - FETCH_PAD_S)
        b = t + FETCH_PAD_S
        if duration is not None:
            b = min(float(duration), b)
        if spans and a <= spans[-1][1] + 0.5:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    return [(a, b) for a, b in spans if b - a > 0.05]


def fetch(source, windows, timeout=30.0, ffmpeg="ffmpeg"):
    """{(a, b): mono float32 samples at SR} for each window of ``source``
    (a local path or a URL ffmpeg can range-read). One ffmpeg process per
    MAX_INPUTS windows; a window that fails to decode is left out.
    ``timeout`` bounds the whole read, not each process: a keep write over
    a slow remote file falls back to the transcript instead of stalling."""
    out = {}
    windows = list(windows)
    if not source or not windows:
        return out
    import numpy as np
    deadline = time.monotonic() + float(timeout)
    tmp = tempfile.mkdtemp(prefix="cutaudio_")
    try:
        for k in range(0, len(windows), MAX_INPUTS):
            left = deadline - time.monotonic()
            if left <= 0.5:
                break
            chunk = windows[k:k + MAX_INPUTS]
            cmd = [ffmpeg, "-v", "error", "-nostdin", "-y"]
            for a, b in chunk:
                cmd += ["-ss", f"{a:.4f}", "-t", f"{b - a:.4f}", "-i", source]
            paths = []
            for j, _w in enumerate(chunk):
                p = os.path.join(tmp, f"w{k + j}.f32")
                paths.append(p)
                cmd += ["-map", f"{j}:a:0", "-ac", "1", "-ar", str(SR),
                        "-f", "f32le", p]
            try:
                subprocess.run(http_inputs.resilient(cmd),
                               capture_output=True, timeout=left, check=False)
            except Exception:
                continue
            for w, p in zip(chunk, paths):
                try:
                    x = np.fromfile(p, dtype=np.float32)
                except Exception:
                    continue
                if len(x) > SR * 0.05:
                    out[w] = x
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def level_reader(samples_by_window):
    """level(t) -> dBFS RMS over LEVEL_WIN_S centred on t, or None outside
    every fetched window."""
    import numpy as np
    rows = sorted(samples_by_window.items())
    half = int(round(LEVEL_WIN_S * SR / 2.0))

    def level(t):
        for (a, b), x in rows:
            if a + LEVEL_WIN_S / 2 <= t <= b - LEVEL_WIN_S / 2:
                c = int(round((t - a) * SR))
                seg = x[max(0, c - half):c + half]
                if len(seg) < half:
                    return None
                r = float(np.sqrt(np.mean(np.square(seg, dtype=np.float64))))
                return max(SILENT_DB, 20.0 * math.log10(r + 1e-12))
        return None
    return level


def source_levels(source, times, duration=None, timeout=30.0):
    """A level reader over windows around ``times`` of ``source``, or None
    when nothing could be read."""
    try:
        got = fetch(source, _windows(times, duration), timeout=timeout)
    except Exception:
        return None
    return level_reader(got) if got else None


# A stretch is quiet when its sound stays under this level (dBFS RMS over
# QUIET_FRAME_S frames): the index's silence floor (config.SILENCE_NOISE_DB).
QUIET_FLOOR_DB = -35.0
QUIET_FRAME_S = 0.05


def quiet_parts(source, spans, min_s, floor_db=QUIET_FLOOR_DB, timeout=60.0):
    """{(a, b): [(qa, qb), ...]} — for each span of ``source`` that could be
    read, the runs at least ``min_s`` long whose sound stays under
    ``floor_db``. A span missing from the answer was not measured. Used by
    cut_silences so a gap in the words is cut only where the sound is quiet
    (p6906, #3532: 24.2 s louder than -35 dB, a girl's stage performance
    among it, was cut from transcript gaps alone)."""
    import numpy as np
    spans = [(round(float(a), 3), round(float(b), 3)) for a, b in spans
             if float(b) - float(a) >= min_s]
    got = fetch(source, spans, timeout=timeout) if source and spans else {}
    out, n = {}, int(round(QUIET_FRAME_S * SR))
    for (a, b), x in got.items():
        frames = len(x) // n
        if frames <= 0:
            continue
        blocks = x[:frames * n].astype(np.float64).reshape(frames, n)
        db = 20.0 * np.log10(np.sqrt(np.mean(blocks * blocks, axis=1)) + 1e-12)
        quiet = db < float(floor_db)
        runs, start = [], None
        for i, q in enumerate(list(quiet) + [False]):
            if q and start is None:
                start = i
            elif not q and start is not None:
                qa = a + start * QUIET_FRAME_S
                qb = min(b, a + i * QUIET_FRAME_S)
                if qb - qa >= min_s:
                    runs.append((round(qa, 2), round(qb, 2)))
                start = None
        # the decoded stretch may be shorter than asked (end of file): what
        # was not decoded is not measured, so it is not called quiet
        out[(a, b)] = runs
    return out

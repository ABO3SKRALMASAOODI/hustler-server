"""Source-timeline <-> output-timeline mapping for a set of keep segments,
optionally with inserts spliced at keep boundaries and speed spans remapping
time (round 35).

Everything the agent writes is in SOURCE seconds (except music, voiceover,
overlays and texts, which are output-positioned by definition). The renderer
uses this mapping to place captions, volume automation, and ducking windows
on the OUTPUT (final program) timeline after the cuts are applied, speed
ramps remap time, and inserts are spliced in. A JS mirror of this math lives
in the studio page (frontend repo) — keep in sync.

Speed model: `speed` is the EDL's list of SOURCE-time spans with a constant
factor each (validated non-overlapping). Each keep segment is split into
constant-rate pieces by schemas.speed_pieces — the single source of truth
for the split — and a piece of source length L occupies L/factor output
seconds. With no speed spans every code path below reduces EXACTLY to the
pre-speed behavior (piece factor 1.0, one piece per segment).
"""

try:
    from schemas import (speed_pieces, clip_anim, keep_boundaries,
                         SCREEN_TAKEOVER_MIN_S, MIN_SPAN_S)
except ImportError:      # loaded standalone by the backend (importlib):
    # routes/video.py registers the schemas module as 'worker_schemas'
    from worker_schemas import (speed_pieces, clip_anim, keep_boundaries,
                                SCREEN_TAKEOVER_MIN_S, MIN_SPAN_S)


_SOUNDS = []


def _sound_library():
    """worker/sound_library (pure) — also when this file is loaded standalone
    by the backend, where only its path is known — or None if unavailable
    (library sounds then re-anchor by their start, as plain sounds do)."""
    if not _SOUNDS:
        try:
            import sound_library as mod
        except ImportError:
            try:
                import importlib.util
                import os
                spec = importlib.util.spec_from_file_location(
                    "worker_sound_library",
                    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "sound_library.py"))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            except Exception:  # noqa: BLE001
                mod = None
        _SOUNDS.append(mod)
    return _SOUNDS[0]


def _ins_tuple(i):
    if isinstance(i, dict):
        return (float(i["at_output_s"]), float(i["duration_s"]))
    return (float(i.at_output_s), float(i.duration_s))


def is_hold_insert(i):
    """Is this insert a payoff hold (schemas.InsertItem.hold): an image the
    renderer replaces with the previous block's last composed frame?"""
    if isinstance(i, dict):
        kind, hold = i.get("kind"), i.get("hold")
    else:
        kind, hold = getattr(i, "kind", None), getattr(i, "hold", None)
    return kind == "image" and isinstance(hold, dict)


def _ins_sort_key(i):
    """Program order of the inserts, and ONLY at_output_s decides it.

    Round 61. Two inserts can legitimately share a boundary — that is the only
    way the timeline can express "this clip, then that clip, both spliced at
    the same cut", and it is exactly what splitting one inserted clip in two
    produces (both halves stay at the boundary; source_start_s says which half
    is which). The order used to fall out of sorting the (at, duration) TUPLE,
    which made the SHORTER half play first: split a 24s clip at 15s and the
    tail played before the head. Duration is not an intention. List order is —
    it is the order the halves were written, the order the agent appended its
    b-roll, the order the user sees in the EDL — so ties keep it, which
    Python's stable sort gives for free.

    Nothing else in this module cares: every offset here sums the durations at
    or before a boundary, and a sum does not have an order.
    """
    return _ins_tuple(i)[0]


def _ins_id(i):
    return i.get("id") if isinstance(i, dict) else getattr(i, "id", None)


def _clip_element_motion(item, new_duration_s):
    """Keep element-local graphic curves valid when a window is shortened."""
    motion = item.get("motion")
    if not isinstance(motion, dict):
        return
    motion = dict(motion)
    changed = False
    for prop in ("x", "y", "scale", "rotation", "opacity"):
        if isinstance(motion.get(prop), list):
            clipped = clip_anim(motion[prop], new_duration_s)
            if clipped != motion[prop]:
                motion[prop] = clipped
                changed = True
    if changed:
        item["motion"] = motion


# Kept as a private compatibility alias for older tests/callers that named
# the helper before vectors shared the same motion language.
_clip_text_motion = _clip_element_motion


def _ins_asset(inserts, iid):
    for i in (inserts or []):
        if _ins_id(i) == iid:
            return (i.get("asset_key") if isinstance(i, dict)
                    else getattr(i, "asset_key", None))
    return None


def insert_windows(inserts, tl):
    """{insert id: (program_start, program_end)} for a Timeline built from
    the SAME insert list.

    Timeline sorts its inserts by at_output_s (see _ins_sort_key) and
    insert_positions() returns windows in that order, so re-sorting the
    items by the same key pairs each id with its own window. Python's sort
    is stable, so two inserts sharing a position stay in list order on both
    sides and still get the right window each — the ambiguity that made
    callers guess a "last matching index" before.
    """
    ordered = sorted((inserts or []), key=_ins_sort_key)
    out = {}
    for item, (start, dur) in zip(ordered, tl.insert_positions()):
        iid = _ins_id(item)
        if iid:
            out[iid] = (round(start, 2), round(start + dur, 2))
    return out


def card_text_window(card_start, card_end):
    """Program window for text that OWNS a spliced card, held a hair inside
    it so the entrance/exit animation plays on the blank frame instead of
    bleeding onto the footage either side. One definition, used both when
    the card is created and every time it is re-anchored."""
    pad = min(0.12, (card_end - card_start) / 8.0)
    return round(card_start + pad, 2), round(card_end - pad, 2)


# ── words a cut kept the SOUND of (kept_words(rescue=True)) ───────────────
# A kept part of a word shorter than this is a boundary graze, not a word.
RESCUE_MIN_PART_S = 0.04
# Whisper's word intervals swallow the pause BEFORE a word: a word this much
# longer than it takes to say (spoken_s) holds a silence, and without an
# envelope its voice is taken to sit at the END of the interval.
RESCUE_LONG_EXTRA_S = 0.15
# The kept part must hold this much of the word's voice to be heard.
RESCUE_VOICED_S = 0.06
# The stored envelope (worker/perception.py vb_env) indexes analysis frames
# by WINDOW START; a frame's sound is centred half an FFT window later.
VOICE_CENTER_S = 1024 / 22050
# Voiced = this share of the local speech level (the 80th percentile of the
# envelope within VOICE_CONTEXT_S), and never below VOICE_FLOOR.
VOICE_REL = 0.3
VOICE_FLOOR = 0.05
VOICE_CONTEXT_S = 3.0


def spoken_s(token):
    """Roughly how long ``token`` takes to say (seconds)."""
    n = sum(1 for c in str(token or "") if c.isalnum())
    return min(0.55, max(0.12, 0.055 * n + 0.08))


class Voice:
    """The index's speech-band envelope (perception sidecar ``vb_env``, a
    0-1 peak-pooled amplitude at ``vb_env_fps``): where in a word's interval
    the speaker's voice actually is. Pure Python — the backend loads this
    module standalone."""

    def __init__(self, env, fps):
        self.env = [float(v or 0.0) for v in env]
        self.fps = float(fps)

    @classmethod
    def from_index(cls, index):
        p = (index or {}).get("perception") if isinstance(index, dict) else None
        if not isinstance(p, dict):
            return None
        env, fps = p.get("vb_env"), p.get("vb_env_fps")
        try:
            fps = float(fps)
        except (TypeError, ValueError):
            return None
        if not env or not isinstance(env, list) or fps <= 0:
            return None
        return cls(env, fps)

    def _bin(self, t):
        return int((t - VOICE_CENTER_S) * self.fps)

    def covers(self, a, b):
        return self._bin(a) >= 0 and self._bin(b) < len(self.env)

    def threshold(self, a, b):
        lo = max(0, self._bin(a - VOICE_CONTEXT_S))
        hi = min(len(self.env), self._bin(b + VOICE_CONTEXT_S) + 1)
        ctx = sorted(self.env[lo:hi]) or [0.0]
        ref = ctx[min(len(ctx) - 1, int(0.8 * len(ctx)))]
        return max(VOICE_FLOOR, VOICE_REL * ref)

    def voiced(self, a, b, thr):
        """(seconds of [a, b] in voiced bins, first voiced source time)."""
        if b <= a:
            return 0.0, None
        step = 1.0 / self.fps
        total, first = 0.0, None
        k = max(0, self._bin(a))
        while k < len(self.env):
            s = k * step + VOICE_CENTER_S
            e = s + step
            if s >= b:
                break
            if self.env[k] >= thr:
                ov = min(b, e) - max(a, s)
                if ov > 0:
                    total += ov
                    first = max(a, s) if first is None else first
            k += 1
        return total, first


def voiced_part(parts, t0, t1, token, voice=None):
    """(lo, hi, segment, onset) of the kept part [lo, hi] of word [t0, t1]
    that holds its voice, or None. ``parts`` = [(lo, hi, segment)].

    With an envelope that hears the voice, the part with the most voiced
    seconds wins (ties: the later one), and the word's onset is its first
    voiced moment there. An envelope that hears voice only in the CUT says
    the word is gone. Without an envelope (or one silent over the word), a
    word no longer than it takes to say had its middle clipped and stays
    out; a longer one holds the pause before it, so its voice is the last
    spoken_s of the interval."""
    if voice is not None and voice.covers(t0, t1):
        thr = voice.threshold(t0, t1)
        total = voice.voiced(t0, t1, thr)[0]
        best = None
        for lo, hi, i in parts:
            secs, first = voice.voiced(lo, hi, thr)
            if best is None or secs >= best[0] - 1e-9:
                best = (secs, lo, hi, i, first)
        # most of the voice must be in that part: a keep starting on the
        # last 60 ms of "say" keeps a sliver of it, not the word
        if best[0] >= max(RESCUE_VOICED_S, 0.5 * total):
            secs, lo, hi, i, first = best
            return lo, hi, i, max(lo, first if first is not None else lo)
        if total >= RESCUE_VOICED_S:
            return None                 # the voice is in what was cut
    d = spoken_s(token)
    if t1 - t0 <= d + RESCUE_LONG_EXTRA_S:
        return None
    v0 = t1 - d
    best = None
    for lo, hi, i in parts:
        ov = min(hi, t1) - max(lo, v0)
        if best is None or ov >= best[0] - 1e-9:
            best = (ov, lo, hi, i)
    if best is None or best[0] < min(0.08, 0.5 * d):
        return None
    _ov, lo, hi, i = best
    return lo, hi, i, max(lo, t1 - 1.6 * d)


class Timeline:
    def __init__(self, keep, inserts=None, speed=None):
        """keep: sorted, non-overlapping [[s, e], ...] in source seconds.
        inserts: items with at_output_s (a position in the PRE-INSERT output
        timeline, i.e. a keep boundary) and duration_s. An insert at a
        boundary plays BEFORE the segment that starts there.
        speed: the EDL's speed span list (dicts or SpeedSpan models), or
        None for the classic 1:1 timeline."""
        self.segs = [(float(s), float(e)) for s, e in keep]
        self.speed = list(speed or [])
        # The insert ITEMS, retained verbatim (round 75): remap_program_items
        # needs the OLD inserts' ids and windows — to let a zoom follow its
        # insert when a clip is spliced in front of it, and to let a takeover
        # find its handoff after a shift bigger than a near-match tolerates —
        # and the old Timeline is the only thing every caller already passes
        # that ever saw them. Pure retention; no math reads this.
        self.items = list(inserts or [])
        # Stable, keyed on at_output_s alone — insert_windows pairs ids to
        # windows by sorting the SAME way, so the two must agree exactly.
        self.ins = [_ins_tuple(i)
                    for i in sorted((inserts or []), key=_ins_sort_key)]
        # Constant-rate pieces per segment: [(src_s, src_e, factor)].
        self.pieces = [speed_pieces(s, e, self.speed) for s, e in self.segs]
        self.seg_out_len = [
            sum((pe - ps) / f for ps, pe, f in pcs) for pcs in self.pieces]
        pre = []                   # pre-insert output start of each segment
        acc = 0.0
        for L in self.seg_out_len:
            pre.append(acc)
            acc += L
        self.pre_duration = acc
        self.ins = self._ins_on_cuts(pre + [acc])
        self.inserted_total = sum(d for _, d in self.ins)
        # Final-program start of each segment: its pre-insert start shifted
        # by every insert at or before that boundary.
        self.offsets = [
            p + sum(d for at, d in self.ins if at <= p + 1e-6) for p in pre]
        self.out_duration = acc + self.inserted_total

    def _ins_on_cuts(self, cuts):
        """self.ins with every position moved onto the exact cut it names.

        The saved at_output_s is keep_boundaries()' figure, rounded to 0.01 s
        at every step, while the cuts here are exact. A cut at 823.105 s is
        saved as 823.11, which read as AFTER the cut: the renderer spliced the
        insert one whole kept segment late, and the footage behind it kept the
        clock of a program without the insert (P0 #77, project 6878, 21 Dec
        2026: 0.2 s inserts, six failed preview checks). A position that names
        no cut is left as it is."""
        if not self.segs or not self.ins:
            return self.ins
        named = keep_boundaries(self.segs, self.speed)
        out = []
        for at, d in self.ins:
            if min(abs(at - c) for c in cuts) > 1e-6:
                j = min(range(len(named)), key=lambda k: abs(named[k] - at))
                if abs(named[j] - at) <= 0.02 + 1e-6:
                    at = cuts[j]
            out.append((at, d))
        return out

    def insert_positions(self):
        """[(final_start, duration)] for each insert, in program order."""
        out, consumed = [], 0.0
        for at, d in self.ins:
            # Canvas positions already describe the gapless clip order.
            # Adding their authored position a second time invents gaps
            # that the renderer's concat never plays.
            out.append((at + consumed if self.segs else consumed, d))
            consumed += d
        return out

    def seg_program_range(self, t):
        """(program_start, program_end) of the kept segment containing source
        time t, or None if t is cut. This is the continuous run of program
        time that footage plays in — nothing spliced can fall inside it."""
        for i, (s, e) in enumerate(self.segs):
            if s - 1e-6 <= t <= e + 1e-6:
                return self.offsets[i], self.offsets[i] + self.seg_out_len[i]
        return None

    def src_to_out(self, t):
        """Map a source time to final-program time. Times inside a cut
        region map to None."""
        for (s, e), pcs, off in zip(self.segs, self.pieces, self.offsets):
            if s - 1e-6 <= t <= e + 1e-6:
                tt = min(max(t, s), e)
                acc = 0.0
                for ps, pe, f in pcs:
                    if tt <= pe + 1e-9:
                        return off + acc + max(0.0, tt - ps) / f
                    acc += (pe - ps) / f
                return off + acc
        return None

    def out_to_src(self, t):
        """Map a final-program time back to source time. Times inside a
        spliced insert (or past the end) map to None."""
        for (s, e), pcs, off, L in zip(self.segs, self.pieces, self.offsets,
                                       self.seg_out_len):
            if off - 1e-6 <= t <= off + L + 1e-6:
                rem = min(max(t - off, 0.0), L)
                for ps, pe, f in pcs:
                    plen = (pe - ps) / f
                    if rem <= plen + 1e-9:
                        return ps + rem * f
                    rem -= plen
                return e
        return None

    def ramp_over(self, t0, t1):
        """(id, factor) of the first speed span that RETIMES source [t0, t1]
        (factor != 1), or None. A subject mask is frame-for-frame with the
        source, so once footage is sped or slowed the mask measured on it
        can no longer follow the picture."""
        for sp in self.speed:
            get = (sp.get if isinstance(sp, dict)
                   else lambda k, _sp=sp: getattr(_sp, k, None))
            a, b = float(get("start")), float(get("end"))
            f = float(get("factor") or 1.0)
            if b > t0 + 1e-3 and a < t1 - 1e-3 and abs(f - 1.0) > 1e-6:
                return get("id"), f
        return None

    @staticmethod
    def _off_in_pieces(pcs, tt):
        """Offset of source time tt within ONE segment's own pieces
        (segment-local output seconds)."""
        acc = 0.0
        for ps, pe, f in pcs:
            if tt <= pe + 1e-9:
                return acc + max(0.0, tt - ps) / f
            acc += (pe - ps) / f
        return acc

    def span_to_out(self, t0, t1):
        """Map a source span to a list of output spans (a span crossing cut
        regions splits into pieces; fully-cut spans map to []).

        Endpoints resolve within the CURRENT iterated segment — never via
        src_to_out, whose in-order first-match resolves a time shared by two
        CONTIGUOUS keep segments (the shape insert_media's mid-take split
        writes) through the EARLIER one, silently dropping the spliced
        insert's duration from the later span. That bug shipped briefly in
        round 35 and changed legacy duck windows; the per-segment arithmetic
        below is byte-identical to the pre-round-35 renderer for factor-1.0
        pieces."""
        out = []
        for (s, e), pcs, off in zip(self.segs, self.pieces, self.offsets):
            lo, hi = max(t0, s), min(t1, e)
            if hi - lo > 1e-3:
                if len(pcs) == 1 and pcs[0][2] == 1.0:
                    a = off + lo - s       # exact legacy arithmetic
                    b = off + hi - s
                else:
                    a = off + self._off_in_pieces(pcs, lo)
                    b = off + self._off_in_pieces(pcs, hi)
                if b - a > 1e-3:
                    out.append((a, b))
        return out

    def _seg_out(self, i, t):
        """Program time of source time ``t`` inside segment ``i`` (resolved
        in THAT segment, never the earlier one sharing a boundary)."""
        s, e = self.segs[i]
        tt = min(max(t, s), e)
        pcs = self.pieces[i]
        if len(pcs) == 1 and pcs[0][2] == 1.0:
            return self.offsets[i] + tt - s
        return self.offsets[i] + self._off_in_pieces(pcs, tt)

    def _segs_over(self, t0, t1):
        """Indices of the keep segments overlapping source [t0, t1], in
        order. Captions ask this of EVERY transcript word a cut removed —
        most of a long source — so sorted keeps are searched by bisection
        instead of scanned (an unsorted keep list is scanned)."""
        starts = getattr(self, "_seg_starts", None)
        if starts is None:
            starts = [s for s, _e in self.segs]
            if any(b[0] < a[0] or b[1] < a[1] for a, b in zip(self.segs, self.segs[1:])):
                starts = False
            self._seg_starts = starts
        if starts is False:
            return [i for i, (s, e) in enumerate(self.segs) if s < t1 and e > t0]
        import bisect
        j = bisect.bisect_left(starts, t1) - 1
        out = []
        while j >= 0 and self.segs[j][1] > t0:
            out.append(j)
            j -= 1
        return out[::-1]

    def heard_part(self, t0, t1, token, voice=None):
        """(segment index, voiced source onset, source end) of the kept part
        of a word whose MIDPOINT a cut removed but whose sound survives it,
        or None. See kept_words(rescue=True) and voiced_part."""
        parts = []
        for i in self._segs_over(t0, t1):
            s, e = self.segs[i]
            lo, hi = max(t0, s), min(t1, e)
            if hi - lo >= RESCUE_MIN_PART_S:
                parts.append((lo, hi, i))
        if not parts:
            return None
        got = voiced_part(parts, t0, t1, token, voice)
        if got is None:
            return None
        lo, hi, i, onset = got
        return i, onset, hi

    def kept_words(self, words, rescue=False, voice=None):
        """Words (objects or dicts with t0/t1) whose midpoint survives the
        cut, with output-mapped times. Returns [{'w', 't0', 't1'}] in output
        time, in order.

        ``rescue`` (captions and the kept transcript): ALSO keep a word whose
        midpoint a cut removed when its SOUND is in the kept footage. Whisper
        hands the silence before a word to the word (Jobs, 1983: "has"
        1692.96-1694.10 is spoken at 1693.96-1694.10), so a pause cut takes
        the word's midpoint while every syllable plays: the old rule burned
        "Every computer to date / used / weird / on the screen" over audible
        "has", "a" and "type". ``voice`` is the speech-band envelope
        (Voice.from_index) that decides which kept part holds the voice;
        without one a long word's voice is assumed at its END. A rescued word
        carries ``heard`` = True; a word whose middle was really clipped
        (normal length, no voice in the kept part) stays out."""
        out = []
        for w in words:
            t0 = w["t0"] if isinstance(w, dict) else w.t0
            t1 = w["t1"] if isinstance(w, dict) else w.t1
            token = w["w"] if isinstance(w, dict) else w.w
            mid = (t0 + t1) / 2.0
            o = self.src_to_out(mid)
            if o is None:
                got = self.heard_part(float(t0), float(t1), token, voice) \
                    if rescue else None
                if got is not None:
                    i, onset, end = got
                    out.append({"w": token, "t0": self._seg_out(i, onset),
                                "t1": self._seg_out(i, end),
                                "src_t0": onset, "src_t1": end, "heard": True})
                continue
            o0 = self.src_to_out(t0)
            o1 = self.src_to_out(t1)
            half = (t1 - t0) / 2.0
            t0o = o0 if o0 is not None else max(0.0, o - half)
            t1o = o1 if o1 is not None else min(self.out_duration, o + half)
            # Keep the word inside the ONE run of program time it actually
            # plays in. A word's edges map independently, and a source time
            # sitting exactly on a keep boundary is ambiguous — src_to_out
            # resolves it to the earlier segment. So a word starting exactly
            # where a segment was split (which is where insert_media splits,
            # deliberately, to avoid clipping a word) had its start mapped
            # BEFORE the spliced media and its end AFTER it: the caption for
            # that word stretched across the whole insert and burned over it.
            # That is the "captions overlap the title card" report. Clamping
            # to the midpoint's own segment makes the ambiguity resolve the
            # same way the footage does.
            rng = self.seg_program_range(mid)
            if rng:
                lo, hi = rng
                t0o = min(max(t0o, lo), hi)
                t1o = min(max(t1o, lo), hi)
            out.append({"w": token, "t0": t0o, "t1": t1o,
                        # Runtime-only provenance for spatial caption
                        # placement. Render timing remains output time.
                        "src_t0": t0, "src_t1": t1})
        return out


def program_blocks(edl):
    """The ASSEMBLED PROGRAM in viewer order — round 71.

    Users think in OUTPUT scenes ("the second scene is the laptop shot"),
    while every index artifact speaks source time and the EDL summary only
    counts inserts without placing them. This is the missing map: one entry
    per render block (keep segment or spliced insert), in the exact order
    build_filtergraph assembles them — the block loop below is the same one
    transition_junctions uses and renderer.build_filtergraph mirrors, so a
    scene number here IS the piece of program the viewer sees at that time.

    Returns [{"n", "kind": "footage"|"insert", "out_start", "out_end",
              "src_start"/"src_end" (footage) or
              "id"/"asset_key"/"media"/"clip_start_s" (insert)}].
    A canvas program (no keep) is just its inserts in order.
    """
    keep = [(float(k[0]), float(k[1])) for k in (edl.get("keep") or [])
            if k is not None and len(k) >= 2]
    inserts = sorted(list(edl.get("inserts") or []), key=_ins_sort_key)
    tl = Timeline(keep, inserts, edl.get("speed"))
    ins_order = [_ins_tuple(i) for i in inserts]
    at_list = [at for at, _d in ins_order]
    blocks, ins_j, pre = [], 0, 0.0
    for i, (s, e) in enumerate(keep):
        while ins_j < len(at_list) and at_list[ins_j] <= pre + 1e-6:
            blocks.append(("ins", ins_j))
            ins_j += 1
        blocks.append(("seg", i))
        pre += tl.seg_out_len[i]
    while ins_j < len(at_list):
        blocks.append(("ins", ins_j))
        ins_j += 1

    out, acc = [], 0.0
    for n, (kind, i) in enumerate(blocks, start=1):
        if kind == "seg":
            L = tl.seg_out_len[i]
            out.append({"n": n, "kind": "footage",
                        "out_start": round(acc, 2),
                        "out_end": round(acc + L, 2),
                        "src_start": round(keep[i][0], 2),
                        "src_end": round(keep[i][1], 2)})
        else:
            item = inserts[i]
            d = float(item.get("duration_s") if isinstance(item, dict)
                      else item.duration_s)
            get = (item.get if isinstance(item, dict)
                   else lambda k, _i=item: getattr(_i, k, None))
            out.append({"n": n, "kind": "insert",
                        "out_start": round(acc, 2),
                        "out_end": round(acc + d, 2),
                        "id": get("id"),
                        "asset_key": get("asset_key"),
                        "media": get("kind") or "video",
                        "clip_start_s": get("source_start_s"),
                        # rate (round 76): output seconds inside this block
                        # cover rate x as much clip — every consumer mapping
                        # an output moment to a clip moment must multiply.
                        "rate": get("rate") or 1.0,
                        # crop (round 77): the scene shows ONE region of the
                        # clip, letterboxed — consumers that show frames
                        # (look_at) must apply it or they lie about geometry.
                        "crop": get("crop"),
                        # fit (round 79): per-insert canvas mapping override
                        # ('pad' letterboxes the whole picture) — same
                        # consumers as crop.
                        "fit": get("fit")})
            L = d
        acc += L
    return out


def _peak(v, default):
    """The largest value an AnimFloat reaches (a number or keyframes)."""
    if isinstance(v, (int, float)):
        return float(v)
    vals = []
    for k in (v if isinstance(v, list) else (v or {}).get("keyframes") or []):
        try:
            vals.append(float(k.get("v", k.get("value")) if isinstance(k, dict) else k[1]))
        except (TypeError, ValueError, IndexError, AttributeError):
            continue
    return max(vals) if vals else default


def broll_coverage(edl, min_scale=0.8):
    """(program seconds, seconds a cutaway covers, the longest stretch with
    none as (start, end)) in output time: inserted clips plus video/image
    overlays big enough to replace the picture (a logo or a small PIP is not
    b-roll). None for an empty program or one with no cutaway at all.

    Ticket #51 (30 Oct): asked for b-roll "throughout" an 18 s talk, the
    agent covered 1-7 s at the one literal keyword and rendered; nothing it
    read said that 7-15.4 s was still the bare talking head."""
    try:
        blocks = program_blocks(edl)
    except Exception:
        return None
    if not blocks:
        return None
    total = float(blocks[-1]["out_end"])
    # a keep_segments repeat (id "rep*") is the main video again, not b-roll
    spans = [(float(b["out_start"]), float(b["out_end"]))
             for b in blocks if b["kind"] == "insert"
             and not str(b.get("id") or "").startswith("rep")]
    for o in (edl or {}).get("overlays") or []:
        get = o.get if isinstance(o, dict) else (lambda k, _o=o: getattr(_o, k, None))
        try:
            start, dur = float(get("start")), float(get("duration_s"))
        except (TypeError, ValueError):
            continue
        # fit cover/picture fills the frame whatever its scale (the
        # renderer crops it to the canvas): user 2666's two clips were
        # scale 0.4, fit cover, and covered the speaker fully
        full = get("fit") in ("cover", "picture")
        if (full or _peak(get("scale"), 0.4) >= min_scale) and dur > 0:
            spans.append((max(0.0, start), min(total, start + dur)))
    # source_broll's cutaways are EDL.fx items (type "broll", program time)
    for it in (edl or {}).get("fx") or []:
        if isinstance(it, dict) and it.get("type") == "broll":
            try:
                a, b = float(it.get("start")), float(it.get("end"))
            except (TypeError, ValueError):
                continue
            if b > a:
                spans.append((max(0.0, a), min(total, b)))
    if not spans:
        return None
    spans.sort()
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    covered = sum(max(0.0, b - a) for a, b in merged)
    gaps, prev = [], 0.0
    for a, b in merged:
        gaps.append((prev, a))
        prev = max(prev, b)
    gaps.append((prev, total))
    bare = max(gaps, key=lambda g: g[1] - g[0])
    return round(total, 2), round(covered, 2), (round(bare[0], 2), round(bare[1], 2))


_PROGRAM_RUN_MIN = 4


def describe_program(edl, name_of=None):
    """Multi-line, viewer-ordered scene listing of the assembled program.

    This is what lets the agent resolve "the second scene": scenes are
    numbered in OUTPUT order, each with its program window and where its
    pixels come from (main-footage source range, or the inserted clip and
    the offset into it). `name_of` optionally maps an asset_key to a
    display filename. Returns "" for an empty program.
    """
    try:
        blocks = program_blocks(edl)
    except Exception:
        return ""
    if not blocks:
        return ""
    total = blocks[-1]["out_end"]
    lines = [f"THE ASSEMBLED PROGRAM — {len(blocks)} scene"
             f"{'s' if len(blocks) != 1 else ''}, {total:g}s, in the order "
             "the VIEWER sees them (output seconds). \"The second scene\" "
             "means scene 2 of THIS list:"]
    # Scenes that simply follow each other in the footage are one line: the
    # map exists to resolve "the second scene", and 83 lines saying the same
    # thing were resent on every model call of a slideshow.
    run = []

    def flush():
        if len(run) < _PROGRAM_RUN_MIN:
            for b in run:
                lines.append(f"  scene {b['n']}  {b['out_start']:g}-"
                             f"{b['out_end']:g}s: main footage "
                             f"{b['src_start']:g}-{b['src_end']:g}s "
                             "(source clock)")
        else:
            offset = run[0]["src_start"] - run[0]["out_start"]
            clock = ("output time = source time" if abs(offset) < 0.01
                     else f"source time = output time + {offset:g}s")
            lines.append(
                f"  scenes {run[0]['n']}-{run[-1]['n']}  "
                f"{run[0]['out_start']:g}-{run[-1]['out_end']:g}s: main "
                f"footage in source order ({clock}), scene starts: "
                + ", ".join(f"{b['out_start']:g}" for b in run))
        run.clear()

    for b in blocks:
        span = f"  scene {b['n']}  {b['out_start']:g}-{b['out_end']:g}s: "
        if b["kind"] == "footage":
            if run and not (
                    abs(run[-1]["src_end"] - b["src_start"]) < 0.02
                    and abs(run[-1]["out_end"] - b["out_start"]) < 0.02):
                flush()
            run.append(b)
        else:
            flush()
            name = None
            if name_of:
                try:
                    name = name_of(b["asset_key"])
                except Exception:
                    name = None
            label = name or (b["asset_key"] or "?").split("/")[-1]
            frm = (f" from {b['clip_start_s']:g}s of that clip"
                   if b.get("clip_start_s") else "")
            crp = b.get("crop")
            reg = (f", showing only region x{crp[0]:g}-{crp[2]:g} "
                   f"y{crp[1]:g}-{crp[3]:g} of it (letterboxed)"
                   if crp else "")
            fitv = b.get("fit")
            if not crp and fitv in ("pad", "pad_blur"):
                reg = (", fitted whole into the frame ("
                       + ("blurred backdrop" if fitv == "pad_blur"
                          else "black bars") + ")")
            lines.append(span + f"inserted {b['media']} '{label}' "
                         f"[{b['id']}]{frm}{reg}")
    flush()
    return "\n".join(lines)


def keep_anchor_times(keep):
    """The SOURCE time that identifies each keep boundary.

    keep_boundaries() gives the OUTPUT position of every splice point; those
    positions move whenever ANY earlier segment is trimmed or deleted, so they
    cannot say WHICH junction an insert was sitting at. The source time can:
    boundary i is the seam immediately BEFORE keep[i], so it is identified by
    that segment's start (an insert at a boundary plays before the segment that
    starts there — see Timeline), and the final boundary is the end of the last
    segment.

    Returns len(keep) + 1 anchors, index-aligned with keep_boundaries().
    """
    keep = [(float(s), float(e)) for s, e in (keep or [])]
    if not keep:
        return [0.0]
    return [s for s, _e in keep] + [keep[-1][1]]


def resnap_inserts(inserts, old_keep, new_keep, old_speed=None,
                   new_speed=None):
    """Follow every insert to the same JUNCTION after the keep list changed.

    Returns (new_inserts, notes).

    An insert's at_output_s must land exactly on a keep boundary or
    validate_edl rejects the whole EDL — so every write that changes the keep
    list has to move the inserts with it. Doing that by nearest OUTPUT VALUE is
    what shipped before, and it is wrong in both directions:

      * It can miss entirely. A real session (project 246) held one clip at the
        LAST boundary, 33.57s, of keep [[111.85, 130.08], [339.27, 354.61]].
        Deleting either take removes that boundary, the nearest surviving one is
        18.23s — 15s away — and the backend UI ops never re-snapped at all, so
        the user clicked delete and got
        "at_output_s 33.57 is not on a keep-segment boundary" with nothing
        deleted. There was no way out of that state from the timeline.
      * When it does snap, it can snap to the WRONG cut, because every boundary
        after an edit has a different output value than it had before. Trimming
        4s off take one moves take two's junction 4s earlier, and an insert
        that was at take three can land at take two.

    So the junction is followed through the SOURCE, exactly like the
    content-anchored effects in remap_program_items: the anchor is the footage
    the insert sat in front of, which does not move when something upstream is
    cut. Ties resolve to the LATER anchor — when the take an insert sat in
    front of is deleted outright, its seam collapses onto the footage that now
    follows, which is where the clip visibly was.

    With the keep list unchanged (a speed write) the anchors are identical, so
    every insert matches its own anchor exactly and this reduces to
    "same junction index, new speed-remapped clock" — the behaviour
    _write_speed had to special-case before.
    """
    inserts = list(inserts or [])
    if not inserts:
        return inserts, []
    old_bounds = keep_boundaries(old_keep, old_speed)
    new_bounds = keep_boundaries(new_keep, new_speed)
    old_anchors = keep_anchor_times(old_keep)
    new_anchors = keep_anchor_times(new_keep)
    if len(old_bounds) != len(old_anchors) or \
            len(new_bounds) != len(new_anchors) or not new_bounds:
        return inserts, []          # cannot reason; leave it to validation
    out, notes = [], []
    for ins in inserts:
        at = float(ins["at_output_s"] if isinstance(ins, dict)
                   else ins.at_output_s)
        oi = min(range(len(old_bounds)),
                 key=lambda k: (abs(old_bounds[k] - at), -k))
        anchor = old_anchors[oi]
        nj = min(range(len(new_anchors)),
                 key=lambda k: (abs(new_anchors[k] - anchor), -new_anchors[k]))
        new_at = new_bounds[nj]
        if abs(new_at - at) > 0.01:
            iid = _ins_id(ins) or "?"
            where = ("the start of the edit" if nj == 0
                     else "the end of the edit" if nj == len(new_bounds) - 1
                     else f"the cut at {new_at}s")
            notes.append(f"note: insert {iid} now splices at {new_at}s — "
                         f"{where}, still in front of the same footage.")
        if isinstance(ins, dict):
            out.append({**ins, "at_output_s": new_at})
        else:
            ins.at_output_s = new_at
            out.append(ins)
    return out, notes


def remap_program_span(old_tl, new_tl, s, e):
    """Follow a program-time span from an OLD cut to a NEW one via the SOURCE
    footage underneath it.

    Content-anchored effects (a zoom placed on a moment) must move with that
    moment when an unrelated cut shifts it earlier — otherwise the zoom silently
    lands on different footage. Returns (new_s, new_e), None when the footage the
    span covered was cut away entirely, or None when an endpoint sits inside a
    spliced insert (which has no source time) and the caller must fall back to
    clamping. A span straddling an internal cut maps to one contiguous span
    because the new timeline collapses the removed middle.
    """
    a, b = old_tl.out_to_src(s), old_tl.out_to_src(e)
    if a is None or b is None:
        return None
    pieces = new_tl.span_to_out(a, b)
    if not pieces:
        return None
    return round(pieces[0][0], 2), round(pieces[-1][1], 2)


def cut_points(tl):
    """Program seconds where the picture cuts on the timeline alone: every
    keep join that skips source time and both edges of every spliced insert
    (captions.program_cuts' rule; indexed camera cuts inside a kept span are
    not the timeline's to know)."""
    if not tl or not getattr(tl, "segs", None):
        return []
    cuts = set()
    for i in range(len(tl.segs) - 1):
        end = tl.offsets[i] + tl.seg_out_len[i]
        nxt = tl.offsets[i + 1]
        if nxt - end > 1e-6 or tl.segs[i + 1][0] - tl.segs[i][1] > 1e-3:
            cuts.update((end, nxt))
    for ws, wd in tl.insert_positions():
        cuts.update((ws, ws + wd))
    return sorted(c for c in cuts if 1e-3 < c < float(tl.out_duration) - 1e-3)


# A cut step (conceal_jump_cuts) whose edge lands this far from any cut
# after a re-cut would step the framing mid-shot.
CUT_STEP_EDGE_TOL_S = 0.05


def _cut_step_lost(z, ns, ne, old_tl, new_tl):
    """Why a cut-step zoom (ZoomItem.cut_step: a HARD framing step from a
    same-angle jump cut to the next cut) cannot follow its footage to
    [ns, ne] — the jump cut it starts on, or the cut/end it releases on, is
    gone, so the step would jump the framing inside a continuous shot — or
    ''. An end that sat on a camera cut inside a kept span (not a timeline
    cut) moves with that footage."""
    tol = CUT_STEP_EDGE_TOL_S
    new_cuts, old_cuts = cut_points(new_tl), cut_points(old_tl)
    new_end, old_end = float(new_tl.out_duration), float(old_tl.out_duration)
    if not any(abs(ns - x) <= tol for x in new_cuts):
        return "the jump cut it concealed is gone"
    e0 = float(z["end"])
    was_on = abs(e0 - old_end) <= tol or any(abs(e0 - x) <= tol for x in old_cuts)
    if was_on and not (abs(ne - new_end) <= tol
                       or any(abs(ne - x) <= tol for x in new_cuts)):
        return "the cut it stepped back on is gone"
    return ""


# Motion templates whose MG-SPEC is ``persistent`` (the headline band,
# motion_templates.persistent). Named here because this module is shared
# with the backend, which does not load the motion registry; a test keeps
# the two in step.
PINNED_MOTION_TEMPLATES = ("headline",)
# Opening titles cued to frame 0 rather than to the words under them: the
# cover headline (worker/cover.py). Named here for the same reason.
OPENING_TITLE_TEMPLATES = ("cover_headline",)
# An item ending this close to the programme's end ran to the end (a payoff,
# the last card): after a re-cut it still ends on the new end.
RUNS_TO_END_S = 0.05
# A motion graphic starting on the first frame is the OPENING (the hook):
# after a re-cut it still opens the programme, and a trim before its word
# never leaves it shorter than this (JRE #2054 part 2: a 0.84 s head trim
# left p25's hook word_slam 0.77 s long, an earlier start moved it to
# 0.88-2.25 s and opened the short bare; p14's collapsed to 0.61 s).
OPENING_HOLD_MIN_S = 1.2
# How far an opening item's own footage may move down the programme and still
# be read as a head trim. Further than this, the re-cut put other footage in
# front of it: the item still opens the programme, at its own length, instead
# of stretching from 0 to wherever its footage now ends (p5728, 19 Nov: a
# 1.47 s "ДЖЕБ" title over the opening became 0-29.44 s and covered the
# fighters for 29 s after a re-cut moved its footage to 28.8 s).
OPENING_DRIFT_S = 1.0


def opening_window(moved, s0, e0, prog, hold_min=0.0):
    """(0, end) for an item that opened the programme. Its footage moved by a
    head trim: it ends where that footage now ends (never under
    ``hold_min``). Its footage moved far: it keeps its own length."""
    own = max(0.0, float(e0) - float(s0))
    if moved is None or float(moved[0]) > OPENING_DRIFT_S:
        return (0.0, round(min(prog, own), 2))
    end = float(moved[1])
    if hold_min:
        end = max(end, min(own, hold_min))
    return (0.0, round(min(prog, end), 2))


def slide_members(edl, aligned=True):
    """Link the compiler's printed lines and picture to their native slide page."""
    pages = {o["id"][3:]: o for o in edl.get("overlays") or []
             if (o.get("id") or "").startswith("ov.") and o.get("kind") == "image"}
    members = {}
    for item in [*(edl.get("texts") or []), *(edl.get("overlays") or [])]:
        ident = item.get("id") or ""
        if ident.startswith("cd.") and ident.endswith(".photo"):
            key = ident[3:-6]
        elif ident.startswith("tx.") and ".print." in ident:
            key = ident[3:].split(".print.", 1)[0]
        else:
            continue
        page = pages.get(key)
        if page is None:
            continue
        start = item["start"]
        end = item["end"] if "end" in item else start + item["duration_s"]
        if not aligned or (abs(start - page["start"]) < .011 and
                           abs(end - page["start"] - page["duration_s"]) < .011):
            members[ident] = page["id"]
    return members


def seat_slide_item(item, page):
    duration = page["duration_s"]
    if "end" in item:
        item["end"] = round(page["start"] + duration, 6)
    else:
        if item.get("kind") == "video" and duration != item["duration_s"]:
            item["rate"] = (item.get("rate") or 1.) * item["duration_s"] / duration
        item["duration_s"] = duration
    item["start"] = page["start"]


def _picture_edges(edl):
    """(kind, id, side) -> programme seconds, for every overlay and zoom."""
    out = {}
    for o in edl.get("overlays") or []:
        if isinstance(o.get("start"), (int, float)) and isinstance(o.get("duration_s"), (int, float)):
            out[("ov", o.get("id"), "a")] = float(o["start"])
            out[("ov", o.get("id"), "z")] = float(o["start"]) + float(o["duration_s"])
    for z in ((edl.get("effects") or {}).get("zooms") or []):
        if isinstance(z.get("start"), (int, float)) and isinstance(z.get("end"), (int, float)):
            out[("zm", z.get("id"), "a")] = float(z["start"])
            out[("zm", z.get("id"), "z")] = float(z["end"])
    return out


JOIN_SLACK_S = 2.5 / 30     # edges that drift less than this apart after a remap were one join before it


def _rejoin_picture_edges(edl, met):
    """Edges that met before the remap meet after it. Each layer is mapped through its own window, and a
    centisecond apart is a frame of the bare base between them: p6329's slide ended at 54.84 s and the camera that
    takes it over started at 54.85 s, so frame 1371 dropped to the small whole-source window."""
    now = _picture_edges(edl)
    by = {}
    for o in edl.get("overlays") or []:
        by[("ov", o.get("id"))] = o
    for z in ((edl.get("effects") or {}).get("zooms") or []):
        by[("zm", z.get("id"))] = z
    for end, start in met:
        if end not in now or start not in now:
            continue
        gap = now[start] - now[end]
        if gap == 0 or abs(gap) > JOIN_SLACK_S:
            continue
        kind, iid, _ = start
        item = by.get((kind, iid))
        t = round(now[end], 3)
        if item is None:
            continue
        if kind == "ov":
            stop = float(item["start"]) + float(item["duration_s"])
            if stop - t > 0.02:
                item["start"], item["duration_s"] = t, round(stop - t, 3)
        elif float(item["end"]) - t > 0.02:
            item["start"] = t


def remap_program_items(edl, old_tl, new_tl):
    before = _picture_edges(edl)
    ends = [(k, v) for k, v in before.items() if k[2] == "z"]
    starts = [(k, v) for k, v in before.items() if k[2] == "a"]
    met = [(e, a) for e, te in ends for a, ta in starts if a[:2] != e[:2] and abs(ta - te) < 1e-3]
    notes = _remap_program_items(edl, old_tl, new_tl)
    if met:
        _rejoin_picture_edges(edl, met)
    return notes


def _remap_program_items(edl, old_tl, new_tl):
    """Re-anchor every program-time collection after the program's time base
    changed — a keep write, a speed write, or ANY insert add/move/resize/
    removal (all of them shift where footage lands in the output). Mutates
    edl in place, returns disclosure notes. A stale item that no longer fits
    would fail validation and reject the whole write — so a pre-existing
    zoom could make an unrelated cut impossible. Shared by the worker tools
    AND the backend UI ops (routes/video.py loads this module), so both
    surfaces apply ONE anchor policy. Each collection follows its own anchor:
      zooms /    - CONTENT-anchored ("push in on the skyline", "grain that
      stylize      moment"): remap through the source so the window stays on
                   the footage it was placed on; drop it when that footage
                   is cut away. Output-time units do NOT decide the anchor —
                   what the item is attached to decides it.
      sfx        - CONTENT-anchored one-shot ("a whoosh on that cut"): remap
                   the POINT through the source; drop when cut away.
      music /    - PROGRAM-anchored ("music under the whole video", "narrate
      voiceover    at 10s"): clamp to the new program length.
      regions    - PROGRAM-anchored censor window: clamp (drop if outside).
      overlays / - CONTENT-anchored when cued to words (a b-roll cutaway, a
      texts        callout): they follow their footage like a motion
                   graphic; one held over the whole programme is layout and
                   keeps the programme. Ends past the programme clamp;
                   keyframed x/y is trimmed (clip_anim) when a window
                   shrinks, or validation rejects the stranded keyframes."""
    region_notes = []
    prog = round(new_tl.out_duration, 2)

    # OLD insert windows by id (round 75), read off the items the old
    # Timeline retained. Everything insert-anchored resolves through these:
    # a zoom that sits ON a spliced scene has no source time to follow, but
    # its scene's window moved by a knowable delta, and "keep the program
    # position" while every scene shifts 16s is how a choreographed zoom
    # ends up over a different recording entirely.
    old_items = [i for i in getattr(old_tl, "items", [])
                 if isinstance(i, dict) and i.get("id")]
    old_wins = insert_windows(old_items, old_tl) if old_items else {}
    new_wins_all = insert_windows(edl.get("inserts") or [], new_tl)

    def _insert_shift(s, e):
        """One common delta when the span rides inserts that all moved
        together. None when the span touches kept footage (footage does not
        move with the inserts), when any underlying insert left the edit,
        when the overlapped inserts moved apart, or when nothing moved."""
        if not old_wins:
            return None
        if old_tl.out_to_src(s) is not None \
                or old_tl.out_to_src(e) is not None:
            return None
        deltas, cover = [], 0.0
        for iid, (w0, w1) in old_wins.items():
            if w1 > s + 1e-6 and w0 < e - 1e-6:
                nw = new_wins_all.get(iid)
                if nw is None:
                    return None
                deltas.append(nw[0] - w0)
                cover += min(e, w1) - max(s, w0)
        if not deltas or cover < (e - s) - 0.1:
            return None
        if any(abs(d - deltas[0]) > 0.05 for d in deltas):
            return None
        return deltas[0] if abs(deltas[0]) > 0.01 else None

    old_by_id = {_ins_id(i): i for i in old_items}
    new_items = [i for i in (edl.get("inserts") or [])
                 if isinstance(i, dict) and i.get("id")]
    new_by_id = {i["id"]: i for i in new_items}

    class _CannotReason(Exception):
        """Not enough information to anchor this point — fall back to the
        window-level logic instead of guessing."""

    def _map_point(t):
        """OLD program time -> NEW program time, through the content that
        played there. Kept footage maps via its source second; a spliced
        scene via its CLIP second — rate-aware, and re-found by asset key
        when a split gave the covering half a new id. Returns None when that
        content left the edit; raises _CannotReason when the point cannot be
        attributed to anything (caller falls back)."""
        src = old_tl.out_to_src(t)
        if src is not None:
            return new_tl.src_to_out(src)
        for iid, (w0, w1) in old_wins.items():
            if not (w0 - 1e-6 <= t <= w1 + 1e-6):
                continue
            old_it = old_by_id.get(iid)
            if not isinstance(old_it, dict):
                raise _CannotReason()
            if (old_it.get("kind") or "video") == "image":
                nw = new_wins_all.get(iid)
                if nw is None:
                    return None
                rel = (t - w0) / max(w1 - w0, 1e-6)
                return nw[0] + rel * (nw[1] - nw[0])
            r_old = float(old_it.get("rate") or 1.0)
            clip_t = float(old_it.get("source_start_s") or 0.0) \
                + (t - w0) * r_old
            cands = []
            if iid in new_by_id:
                cands.append(new_by_id[iid])
            cands += [ni for ni in new_items
                      if ni.get("id") != iid
                      and ni.get("asset_key") == old_it.get("asset_key")
                      and (ni.get("kind") or "video") == "video"]
            for ni in cands:
                nw = new_wins_all.get(ni.get("id"))
                if nw is None:
                    continue
                r_new = float(ni.get("rate") or 1.0)
                c0 = float(ni.get("source_start_s") or 0.0)
                c1 = c0 + (nw[1] - nw[0]) * r_new
                if c0 - 0.05 <= clip_t <= c1 + 0.05:
                    return nw[0] + (min(max(clip_t, c0), c1) - c0) / r_new
            return None
        raise _CannotReason()

    def _follow_span(s0, e0, old_prog):
        """(new start, new end) of a program span whose two ends follow
        their own content (footage through the source, a spliced scene
        through its window); an end at the old programme's end lands on
        the new end. "gone" when its footage left the edit; None when an
        end cannot be attributed (the caller keeps its program time)."""
        e0m = min(e0, old_prog)
        moved = remap_program_span(old_tl, new_tl, s0, e0m)
        if moved is None:
            try:
                a, b = _map_point(s0), _map_point(e0m)
            except _CannotReason:
                return None
            if a is None and b is None:
                return "gone"
            if a is None or b is None or b - a < 1e-3:
                return None
            moved = (round(a, 2), round(b, 2))
        if e0 >= old_prog - RUNS_TO_END_S:
            moved = (moved[0], prog)
        if moved[1] - moved[0] < 1e-3:
            return "gone"
        return moved

    def _cued_window(s0, e0, old_prog, min_s):
        """Where a cutaway or a callout cued to words (a b-roll overlay, an
        add_text label) lands after the re-cut: (new start, new end) through
        the content under it, the same policy as a motion graphic's — the
        opening still opens and an item that ran to the end still does.
        "gone" when its footage left the edit (or under ``min_s`` of it
        survives); None when it cannot be attributed (it keeps its program
        time). Earnings run (w1023): a 0.31 s head trim left 4527's ov1/ov2
        and tx1 0.31 s late on their words while the motion graphics moved,
        and 4563's three cutaways 1.26 s late; every editor re-timed them by
        hand after "SYNC REVIEW REQUIRED"."""
        e0m = min(e0, old_prog)
        if old_tl.out_to_src(s0) is not None \
                and old_tl.out_to_src(e0m) is not None:
            moved = remap_program_span(old_tl, new_tl, s0, e0m)
            if moved is None or moved[1] - moved[0] < min_s:
                return "gone"
            if e0 >= old_prog - RUNS_TO_END_S:
                moved = (moved[0], prog)
            if s0 <= RUNS_TO_END_S:
                moved = (0.0, prog) if e0 >= old_prog - RUNS_TO_END_S \
                    else opening_window(moved, s0, e0m, prog)
            return moved
        d = _insert_shift(s0, e0)
        if d:
            return round(s0 + d, 2), round(e0 + d, 2)
        moved = _follow_span(s0, e0, old_prog)
        if moved in (None, "gone") or moved[1] - moved[0] < min_s:
            return None
        return moved

    def _remap_path_zoom(z):
        """Round 77. A travelling zoom's KEYFRAMES are program-time points
        stored as fractions of the window — and remapping only the window
        endpoints (all any earlier round did) silently stretches the middle
        whenever content is added, moved, re-rated or removed inside the
        span, landing every interior beat on the wrong scene. The observed
        failure: a 3s meme dragged in after scene 6 pushed the later scenes
        3s right while the keyframe fractions stayed put, so the chat
        close-up choreographed for the next scene played ON the meme.

        Each keyframe now re-anchors THROUGH ITS OWN CONTENT — the same
        policy windows already follow — with two repairs on top:
          * a tight pair (an instant re-aim at a cut) whose halves got
            pushed apart keeps its jump: the first aim is HELD to just
            before the second, otherwise the invisible cut-jump becomes a
            multi-second on-screen drift;
          * brand-new content (an asset the old edit never held) dropped
            INSIDE the move plays WIDE — the old aims mean nothing on
            pixels that did not exist when they were chosen.

        Returns (status, z2, notes): 'ok' | 'drop' | 'fallback'."""
        s0, e0 = float(z["start"]), float(z["end"])
        span = e0 - s0
        pts = [dict(p) for p in (z.get("path") or [])]
        zid = z.get("id")
        if span <= 1e-6 or len(pts) < 2:
            return ("fallback", None, [])
        mapped, dropped = [], 0
        try:
            for p in pts:
                t_old = s0 + float(p["f"]) * span
                t_new = _map_point(t_old)
                if t_new is None:
                    dropped += 1
                    continue
                mapped.append([round(min(max(t_new, 0.0), prog), 3),
                               t_old, p])
        except _CannotReason:
            return ("fallback", None, [])
        if len(mapped) < 2:
            return ("drop", None,
                    [f"note: zoom {zid} was removed — the scenes its "
                     "keyframes were choreographed on are no longer in the "
                     "edit."])
        mapped.sort(key=lambda m: m[0])
        for k in range(1, len(mapped)):     # keep the instants distinct
            if mapped[k][0] - mapped[k - 1][0] < 0.05:
                mapped[k][0] = round(min(mapped[k - 1][0] + 0.05, prog), 3)
        aug = [(tn, p) for tn, _to, p in mapped]

        def _kf(t, ref, s):
            return (round(t, 3), {"f": 0.0,
                                  "cx": ref.get("cx", 0.5),
                                  "cy": ref.get("cy", 0.5),
                                  "s": round(float(s), 3)})

        def _near(t):
            return any(abs(t0 - t) < 0.06 for t0, _p in aug)

        # WIDE PASSAGES FIRST: brand-new content inside the move plays wide.
        # Order matters — the pair-stretch repair below must see these, or a
        # separated cut-pair would hold its close-up ACROSS the new scene
        # instead of letting it play wide.
        old_assets = {i.get("asset_key") for i in old_items}
        wide_notes = []
        for ni in new_items:
            nid = ni.get("id")
            if nid in old_wins or ni.get("asset_key") in old_assets:
                continue
            nw = new_wins_all.get(nid)
            if not nw or nw[1] - nw[0] < 0.8:
                continue
            nw0, nw1 = nw
            aug.sort(key=lambda ap: ap[0])
            before = [ap for ap in aug if ap[0] <= nw0 + 0.05]
            after = [ap for ap in aug if ap[0] >= nw1 - 0.05]
            if not before or not after:
                continue                    # outside the move — no zoom here
            if any(nw0 + 0.1 < t < nw1 - 0.1 for t, _p in aug):
                continue                    # something already governs it
            a = max(before, key=lambda ap: ap[0])
            b = min(after, key=lambda ap: ap[0])
            sa = float(a[1].get("s") or 0.0)
            if max(sa, float(b[1].get("s") or 0.0)) <= 0.3:
                continue                    # already wide across it
            inj = [_kf(nw0 + 0.05, b[1], 0.0)]
            if not _near(nw0 - 0.05):       # hold the old aim to the cut
                inj.append(_kf(nw0 - 0.05, a[1], sa))
            if not _near(nw1 - 0.05):       # stay wide to the far cut
                inj.append(_kf(nw1 - 0.05, b[1], 0.0))
            aug += inj
            wide_notes.append(
                f"note: new scene [{nid}] landed inside zoom {zid}'s move — "
                "it plays WIDE (the existing aims mean nothing on it); "
                "re-aim deliberately if it deserves a shot.")
        # PAIR-STRETCH REPAIR: a tight pair (an instant re-aim at a cut)
        # whose halves got pushed apart keeps its jump — unless something
        # (a wide passage) now governs the gap.
        aug.sort(key=lambda ap: ap[0])
        for k in range(len(mapped) - 1):
            tn, to, p = mapped[k]
            tn2, to2, _p2 = mapped[k + 1]
            if to2 - to > 0.25 or tn2 - tn <= 0.6:
                continue
            if any(tn + 0.02 < t < tn2 - 0.02 for t, _p in aug):
                continue
            aug.append((round(tn2 - 0.15, 3), dict(p)))
        aug.sort(key=lambda ap: ap[0])
        new_s, new_e = aug[0][0], aug[-1][0]
        if new_e - new_s < 0.2 or new_s > max(0.0, prog - 0.2):
            return ("drop", None,
                    [f"note: zoom {zid} was removed — its choreography no "
                     "longer fits the edit."])
        nspan = new_e - new_s
        new_path = []
        for t, p in aug:
            q = {"f": round((t - new_s) / nspan, 4),
                 "cx": p.get("cx"), "cy": p.get("cy")}
            if p.get("s") is not None:
                q["s"] = p["s"]
            new_path.append(q)
        z2 = dict(z)
        z2["start"], z2["end"] = round(new_s, 2), round(new_e, 2)
        z2["path"] = new_path
        ss = [float(q["s"]) for q in new_path if q.get("s") is not None]
        if ss and max(ss) > 0:
            z2["strength"] = round(max(max(ss), 0.05), 2)
        unchanged = (
            z2["start"] == round(s0, 2) and z2["end"] == round(e0, 2)
            and len(new_path) == len(pts)
            and all(abs(a["f"] - float(b["f"])) < 0.002
                    and abs(float(a.get("s") or 0) - float(b.get("s") or 0))
                    < 0.01
                    for a, b in zip(new_path, pts)))
        if unchanged:
            return ("ok", dict(z), [])
        notes2 = [f"note: zoom {zid}'s choreography re-anchored to its "
                  f"scenes ({z2['start']}-{z2['end']}s output time)."]
        if dropped:
            notes2.append(
                f"note: {dropped} keyframe(s) of zoom {zid} were dropped — "
                "the footage they aimed at left the edit.")
        return ("ok", z2, notes2 + wide_notes)

    fx = dict(edl.get("effects") or {})
    # A lowered source picture and its camera are one visual piece. Keep
    # that attachment only while the two still share their authored edges.
    old_cameras = {z.get("id"): z for z in fx.get("zooms") or []}
    slide_parts = slide_members(edl)
    slide_pages = {}
    picture_cameras = {}
    for o in edl.get("overlays") or []:
        oid = o.get("id") or ""
        if o.get("fit") == "source_blur" and oid.startswith("ov."):
            zid = "z." + oid[3:]
            z = old_cameras.get(zid)
            if z and abs(z["start"] - o["start"]) < .001 and abs(z["end"] - o["start"] - o["duration_s"]) < .001:
                picture_cameras[oid] = zid
    fx_changed = False
    if fx.get("zooms"):
        kept_zooms = []
        for z in fx["zooms"]:
            z = dict(z)
            if z.get("mode") == "path" and len(z.get("path") or []) >= 2 \
                    and old_items:
                status, z2, pnotes = _remap_path_zoom(z)
                if status != "fallback":
                    region_notes.extend(pnotes)
                    if status == "drop":
                        fx_changed = True
                        continue
                    if pnotes:
                        fx_changed = True
                    kept_zooms.append(z2)
                    continue
            moved = remap_program_span(
                old_tl, new_tl, float(z["start"]), float(z["end"]))
            if moved is None:
                # Endpoints inside a spliced insert have no source time; only
                # a genuinely cut-away zoom maps to nothing.
                if old_tl.out_to_src(float(z["start"])) is None or \
                        old_tl.out_to_src(float(z["end"])) is None:
                    # FOLLOW the scene first (round 75): when every insert
                    # under the window moved by one delta — a clip spliced
                    # in front shifted them all — the zoom moves with them.
                    # A 20s travelling zoom choreographed over two chat
                    # bubbles stayed at its absolute seconds while its
                    # scenes moved 16s later, and played over a different
                    # recording entirely.
                    d = _insert_shift(float(z["start"]), float(z["end"]))
                    if d:
                        z["start"] = round(float(z["start"]) + d, 2)
                        z["end"] = round(float(z["end"]) + d, 2)
                        region_notes.append(
                            f"note: zoom {z.get('id')} moved to "
                            f"{z['start']}-{z['end']}s (output time) so it "
                            "stays on the same spliced footage.")
                        fx_changed = True
                    elif old_items \
                            and old_tl.out_to_src(float(z["start"])) is None \
                            and old_tl.out_to_src(float(z["end"])) is None:
                        # Round 77: the follow above needs ONE common delta
                        # across everything under the span; a zoom inside a
                        # single re-ordered (or re-rated) scene has a
                        # perfectly knowable new home even when the other
                        # inserts went elsewhere. Map each endpoint through
                        # its own content, like path keyframes. PURE-insert
                        # spans only: a span straddling kept footage and a
                        # scene that moved 16s away has no contiguous home,
                        # and stretching it across the gap would cover the
                        # spliced-in middle — those stay put (clamped), as
                        # the round-75 test pins.
                        try:
                            a2 = _map_point(float(z["start"]))
                            b2 = _map_point(float(z["end"]))
                        except _CannotReason:
                            a2 = b2 = None
                        if a2 is not None and b2 is not None \
                                and b2 - a2 >= 0.2:
                            na, nb = round(a2, 2), round(b2, 2)
                            if (na, nb) != (z["start"], z["end"]):
                                z["start"], z["end"] = na, nb
                                region_notes.append(
                                    f"note: zoom {z.get('id')} moved to "
                                    f"{na}-{nb}s (output time) so it stays "
                                    "on the same spliced footage.")
                                fx_changed = True
                    # Kept — but CLAMPED to the new program (round 74).
                    # Stylize has clamped this exact case since round 71;
                    # zooms never did, so an insert-anchored zoom left
                    # hanging past a shortened edit made validate_edl
                    # reject the WHOLE write: a user splitting the last
                    # scene and deleting the tail chunk was refused with a
                    # raw "effects.zooms[0]: end 9.5 exceeds the limit
                    # 8.88s" — blocked from an ordinary cut by a zoom the
                    # cut never touched.
                    if float(z["start"]) > max(0.0, prog - 0.2):
                        region_notes.append(
                            f"note: zoom {z.get('id')} was removed — its "
                            "window falls outside the shortened edit.")
                        fx_changed = True
                        continue
                    if float(z["end"]) > prog:
                        z["end"] = round(prog, 2)
                        region_notes.append(
                            f"note: zoom {z.get('id')} now ends at "
                            f"{z['end']}s to fit the shortened edit.")
                        fx_changed = True
                    kept_zooms.append(z)
                    continue
                region_notes.append(
                    f"note: zoom {z.get('id')} was removed — the footage it "
                    "was on is no longer in the edit.")
                fx_changed = True
                continue
            ns, ne = moved
            lost = (_cut_step_lost(z, ns, ne, old_tl, new_tl)
                    if z.get("cut_step") else "")
            if lost:
                region_notes.append(
                    f"note: cut step {z.get('id')} was removed — {lost}, so "
                    "it would step the framing inside a continuous shot. "
                    "Re-run conceal_jump_cuts after re-cutting if cuts "
                    "still pop.")
                fx_changed = True
                continue
            if ne - ns < 0.2:
                region_notes.append(
                    f"note: zoom {z.get('id')} was removed — only "
                    f"{ne - ns:.2f}s of the footage it was on survives the "
                    "cut.")
                fx_changed = True
                continue
            if (ns, ne) != (z["start"], z["end"]):
                region_notes.append(
                    f"note: zoom {z.get('id')} moved to {ns}-{ne}s (output "
                    "time) so it stays on the same footage.")
                z["start"], z["end"] = ns, ne
                fx_changed = True
            kept_zooms.append(z)
        if fx_changed:
            fx["zooms"] = kept_zooms
    if fx.get("stylize"):
        # Content-anchored like zooms — "make THAT moment VHS" must follow
        # the moment. Whole-video items (start None) have no window to move.
        kept_st = []
        st_changed = False
        for st in fx["stylize"]:
            st = dict(st)
            if st.get("start") is None:
                kept_st.append(st)
                continue
            moved = remap_program_span(
                old_tl, new_tl, float(st["start"]), float(st["end"]))
            if moved is None:
                if old_tl.out_to_src(float(st["start"])) is None or \
                        old_tl.out_to_src(float(st["end"])) is None:
                    # anchored inside a spliced insert: keep the program
                    # window, but clamp so validation cannot reject the write
                    if float(st["start"]) > max(0.0, prog - 0.1):
                        region_notes.append(
                            f"note: stylize {st.get('id')} "
                            f"({st.get('kind')}) was removed — its window "
                            "falls outside the shortened edit.")
                        st_changed = True
                        continue
                    if float(st["end"]) > prog:
                        st["end"] = round(prog, 2)
                        region_notes.append(
                            f"note: stylize {st.get('id')} "
                            f"({st.get('kind')}) now ends at {st['end']}s "
                            "to fit the shortened edit.")
                        st_changed = True
                    kept_st.append(st)
                    continue
                region_notes.append(
                    f"note: stylize {st.get('id')} ({st.get('kind')}) was "
                    "removed — the footage it was on is no longer in the "
                    "edit.")
                st_changed = True
                continue
            ns, ne = moved
            if ne - ns < 0.1:
                region_notes.append(
                    f"note: stylize {st.get('id')} ({st.get('kind')}) was "
                    "removed — almost none of the footage it was on "
                    "survives the cut.")
                st_changed = True
                continue
            if (ns, ne) != (st["start"], st["end"]):
                region_notes.append(
                    f"note: stylize {st.get('id')} ({st.get('kind')}) moved "
                    f"to {ns}-{ne}s so it stays on the same footage.")
                st["start"], st["end"] = ns, ne
                st_changed = True
            kept_st.append(st)
        if st_changed:
            fx["stylize"] = kept_st
            fx_changed = True
    if fx.get("custom"):
        # Round 96 — agent-written chains, content-anchored exactly like the
        # stylize they generalize: "make THAT moment look scanned" must
        # follow the moment through later cuts.
        kept_cf = []
        cf_changed = False
        for cf in fx["custom"]:
            cf = dict(cf)
            name = cf.get("label") or "custom filter"
            if cf.get("start") is None:
                kept_cf.append(cf)
                continue
            moved = remap_program_span(
                old_tl, new_tl, float(cf["start"]), float(cf["end"]))
            if moved is None:
                if old_tl.out_to_src(float(cf["start"])) is None or \
                        old_tl.out_to_src(float(cf["end"])) is None:
                    if float(cf["start"]) > max(0.0, prog - 0.1):
                        region_notes.append(
                            f"note: custom filter {cf.get('id')} ('{name}') "
                            "was removed — its window falls outside the "
                            "shortened edit.")
                        cf_changed = True
                        continue
                    if float(cf["end"]) > prog:
                        cf["end"] = round(prog, 2)
                        region_notes.append(
                            f"note: custom filter {cf.get('id')} ('{name}') "
                            f"now ends at {cf['end']}s to fit the shortened "
                            "edit.")
                        cf_changed = True
                    kept_cf.append(cf)
                    continue
                region_notes.append(
                    f"note: custom filter {cf.get('id')} ('{name}') was "
                    "removed — the footage it was on is no longer in the "
                    "edit.")
                cf_changed = True
                continue
            ns, ne = moved
            if ne - ns < 0.1:
                region_notes.append(
                    f"note: custom filter {cf.get('id')} ('{name}') was "
                    "removed — almost none of the footage it was on "
                    "survives the cut.")
                cf_changed = True
                continue
            if (ns, ne) != (cf["start"], cf["end"]):
                region_notes.append(
                    f"note: custom filter {cf.get('id')} ('{name}') moved "
                    f"to {ns}-{ne}s so it stays on the same footage.")
                cf["start"], cf["end"] = ns, ne
                cf_changed = True
            kept_cf.append(cf)
        if cf_changed:
            fx["custom"] = kept_cf
            fx_changed = True
    if fx.get("regions"):
        kept_regs = []
        rg_changed = False
        for r in fx["regions"]:
            r = dict(r)
            if r.get("end") is not None and r["end"] > prog:
                if (r.get("start") or 0.0) >= prog - 0.05:
                    region_notes.append(
                        f"note: censor region {r.get('id')} was removed — "
                        "its time window falls entirely outside the "
                        "shortened edit.")
                    rg_changed = True
                    continue
                r["end"] = round(prog, 2)
                region_notes.append(
                    f"note: censor region {r.get('id')}'s time window now "
                    f"ends at {r['end']}s to fit the shortened edit.")
                rg_changed = True
            kept_regs.append(r)
        if rg_changed:
            fx["regions"] = kept_regs
            fx_changed = True
    if fx.get("picture_cards"):
        cards = []
        old_prog = round(old_tl.out_duration, 2)
        for card in fx["picture_cards"]:
            card = dict(card)
            s0, e0 = float(card["start"]), float(card["end"])
            # A card fed from the source (a rect, panels or a per-shot
            # source_track in SOURCE seconds) is framed on the shots under
            # it: it follows that footage through an earlier cut, like a
            # zoom. Left in program time, every card after a trimmed span
            # opened on the previous shot's framing (Oct 22 Kamath run:
            # br1 3801 v30 -> v31, a 0.41 s trim left c_d, c_f and c_g
            # 0.41 s late on their shots; editors re-keyed cards by hand).
            # A card of the composed program stays a span of the edit.
            if card.get("source") or card.get("panels") or \
                    card.get("source_track"):
                moved = _follow_span(s0, e0, old_prog)
                if moved == "gone":
                    region_notes.append(
                        f"note: picture card {card['id']} was removed — the "
                        "footage it was framed on is no longer in the edit.")
                    continue
                if moved is not None and moved != "gone" \
                        and s0 <= RUNS_TO_END_S and moved[0] > OPENING_DRIFT_S:
                    moved = opening_window(moved, s0, e0, prog)
                if moved is not None and moved != "gone" \
                        and s0 <= RUNS_TO_END_S and moved[0] > 0.0:
                    # A card that opened the programme still opens it, like
                    # a motion graphic or a cutaway that did: restoring
                    # 0.05-0.34 s at the head moved the card to start there
                    # and the first frames played full-frame (CHM 2013 run,
                    # 23 Oct: 4508 v27 card1 0.05 s, v29 0.34 s, 4505 v19
                    # 0.05 s: ORPHAN FRAMES; set by hand back to 0 each time).
                    moved = (0.0, moved[1])
                if moved is not None and moved != (s0, e0):
                    card["start"], card["end"] = moved
                    if card.get("full_duration_s") is not None:
                        card["end"] = min(
                            card["end"], round(card["start"] + float(
                                card["full_duration_s"])
                                - float(card.get("phase_s") or 0.0), 2))
                    region_notes.append(
                        f"note: picture card {card['id']} moved to "
                        f"{card['start']:g}-{card['end']:g}s with its footage.")
            end = min(card["end"], prog)
            if end-card["start"] < MIN_SPAN_S:
                region_notes.append(f"note: picture card {card['id']} removed outside the shortened edit.")
                continue
            card["end"] = end
            cards.append(card)
        cards.sort(key=lambda c: float(c["start"]))
        for k in range(len(cards) - 1, 0, -1):
            a, b = cards[k - 1], cards[k]
            if float(b["start"]) < float(a["end"]) - .001:
                # a program-anchored card a moved neighbour now overlaps
                if float(b["start"]) - float(a["start"]) >= MIN_SPAN_S:
                    a["end"] = b["start"]
                    region_notes.append(
                        f"note: picture card {a['id']} now ends at "
                        f"{a['end']:g}s, where {b['id']} starts.")
                else:
                    region_notes.append(
                        f"note: picture card {a['id']} was removed — "
                        f"{b['id']} now covers its window.")
                    cards.pop(k - 1)
        if cards != fx["picture_cards"]:
            fx["picture_cards"] = cards or None
            fx_changed = True
    if fx.get("frame_shifts"):
        # CONTENT-anchored POINT, exactly like an sfx: "go vertical when he
        # says X" belongs to the moment he says it. Left in program time, a cut
        # made earlier would have the frame close in over the wrong sentence —
        # and unlike a drifting sound, a drifting matte is a full-screen
        # change nobody could mistake for anything but a bug.
        kept_fs, fs_changed = [], False
        for sh in fx["frame_shifts"]:
            sh = dict(sh)
            at = float(sh["at"])
            src = old_tl.out_to_src(at)
            new_at = new_tl.src_to_out(src) if src is not None else at
            if new_at is None:
                region_notes.append(
                    f"note: aspect shift {sh.get('id')} was removed — the "
                    "moment it was placed on is no longer in the edit.")
                fs_changed = True
                continue
            if abs(new_at - at) > 0.01:
                region_notes.append(
                    f"note: aspect shift {sh.get('id')} moved to "
                    f"{round(new_at, 2)}s so it stays on the same moment.")
                fs_changed = True
            sh["at"] = round(new_at, 2)
            if sh["at"] > max(0.0, prog - 0.05):
                region_notes.append(
                    f"note: aspect shift {sh.get('id')} was removed — it "
                    "sits after the end of the shortened edit.")
                fs_changed = True
                continue
            kept_fs.append(sh)
        if fs_changed:
            fx["frame_shifts"] = kept_fs or None
            fx_changed = True
    if fx_changed:
        edl["effects"] = fx

    if edl.get("music"):
        old_prog = round(old_tl.out_duration, 2)
        kept_music = []
        for m in edl["music"]:
            m = dict(m)
            # A bed laid under the WHOLE video follows the program in both
            # directions. Clamping only (the old behaviour) meant any insert
            # that GREW the program left the music short: add a title card
            # and the last seconds of the edit silently lose their music,
            # with nothing said. The agent had to notice and call
            # set_music_fit by hand, and when it forgot, the studio drew a
            # music lane visibly shorter than the video — which is exactly
            # what the founder reported seeing.
            covers_all = (float(m["start"]) <= 0.05
                          and float(m["end"]) >= old_prog - 0.05)
            if covers_all:
                if abs(float(m["end"]) - prog) > 0.01:
                    m["end"] = round(prog, 2)
                    region_notes.append(
                        f"note: music {m.get('id')} now runs to {m['end']}s, "
                        "still covering the whole video.")
                kept_music.append(m)
                continue
            # A deliberately shorter cue keeps its own length; only trim it
            # when the edit no longer reaches that far.
            if m["end"] > prog:
                if m["start"] >= prog - 0.1:
                    region_notes.append(
                        f"note: music {m.get('id')} was removed — it starts "
                        "after the end of the shortened edit.")
                    continue
                m["end"] = round(prog, 2)
                region_notes.append(
                    f"note: music {m.get('id')} now ends at {m['end']}s to "
                    "fit the shortened edit.")
            kept_music.append(m)
        edl["music"] = kept_music
    if edl.get("voiceover"):
        kept_vo = []
        for v in edl["voiceover"]:
            v = dict(v)
            if v["start_output_s"] > max(0.0, prog - 0.05):
                region_notes.append(
                    f"note: voiceover {v.get('id')} was removed — it starts "
                    "after the end of the shortened edit.")
                continue
            kept_vo.append(v)
        edl["voiceover"] = kept_vo
    if edl.get("sfx"):
        # CONTENT-anchored, like a zoom — NOT program-anchored like music. The
        # prompt tells the agent to land a whoosh ON a cut point and an impact
        # ON the reveal, so the sound belongs to a moment in the footage and
        # has to follow it. Left in program time it silently drifts by the
        # length of every cut made before it: trim 10s off the front and the
        # whoosh that was on the cut now fires 10s into the next take, with no
        # note, while write_edl still reports success.
        #
        # A point, not a span, so remap_program_span is no use here — a
        # zero-length span maps to no output pieces and returns None. Map the
        # point itself through the source.
        kept_sfx = []
        sounds = _sound_library()
        for s in edl["sfx"]:
            s = dict(s)
            # A library recording starts early so its peak HITS a moment:
            # that moment is the anchor, and the lead is re-applied after.
            at = sounds.hit_at(s) if sounds else float(s["at"])
            lead = at - float(s["at"])
            src, shift = old_tl.out_to_src(at), 0.0
            if src is None and lead > 0:
                # A hit right ON a spliced insert's entry (a junction whoosh)
                # has no source time: follow the footage it leads in from.
                src, shift = old_tl.out_to_src(float(s["at"])), lead
            # No source time means the point sits inside a spliced insert;
            # those keep their program position.
            if src is None:
                new_at = at
            else:
                new_at = new_tl.src_to_out(src)
                if new_at is not None:
                    new_at += shift
            if new_at is None:
                region_notes.append(
                    f"note: sound effect {s.get('id')} was removed — the "
                    "moment it was placed on is no longer in the edit.")
                continue
            if abs(new_at - at) > 0.01:
                region_notes.append(
                    f"note: sound effect {s.get('id')} moved to "
                    f"{round(new_at, 2)}s so it stays on the same moment.")
            if sounds:
                if abs(new_at - at) > 1e-6:
                    # only the timing moves: where it stops in the file stays
                    sounds.retime(s, new_at, keep_length=True)
            else:
                s["at"] = round(new_at, 2)
            # A point past the end of a shortened edit is dropped, not
            # clamped: clamping would pile every orphan onto the last frame.
            # Without this the sfx bounds check in validate_edl rejects the
            # whole CUT — the user asks to trim the end and is told the edit
            # is invalid, over a sound they never mentioned. Judged on where
            # the sound STARTS (what that check bounds): an older library
            # sound placed by file start near the end can peak past it.
            if float(s["at"]) > max(0.0, prog - 0.05):
                region_notes.append(
                    f"note: sound effect {s.get('id')} was removed — it sits "
                    "after the end of the shortened edit.")
                continue
            kept_sfx.append(s)
        edl["sfx"] = kept_sfx
    if edl.get("overlays"):
        kept_ov = []
        # A screen takeover is pinned to a clip, not to a span of the edit: its
        # window has to END exactly where the clip it hands off to begins, or
        # the one join the effect exists to hide becomes a jump. So it follows
        # the CLIP through the remap and is re-derived from where that clip
        # ended up, rather than being clamped like an ordinary overlay — and
        # when the clip is gone, so is the takeover. Clamping it (the generic
        # path below) would leave a push into a screen that hands off to
        # nothing, which renders as the shot snapping back at full zoom.
        tk_windows = new_wins_all

        def _scene_floor(t):
            """out_start of the program block that ENDS at t — the scene the
            push actually films. Falls back to the block containing t."""
            try:
                blocks = program_blocks(edl)
            except Exception:
                return 0.0
            for b in blocks:
                if abs(b["out_end"] - t) < 0.05:
                    return float(b["out_start"])
            for b in blocks:
                if b["out_start"] - 1e-6 <= t - 0.01 < b["out_end"]:
                    return float(b["out_start"])
            return 0.0

        old_prog_ov = round(old_tl.out_duration, 2)
        for ov in edl["overlays"]:
            ov = dict(ov)
            if ov.get("id") in slide_parts:
                continue  # attached to its page below, including when that page is removed
            if not ov.get("screen"):
                start = float(ov.get("start", 0))
                d0 = float(ov.get("duration_s", 0))
                end = start + d0
                # One laid over the whole programme is layout (a frame, an
                # externally cropped copy of the programme): it keeps the
                # programme. Anything shorter is a cutaway or a picture cued
                # to words, and follows them like a motion graphic.
                whole = start <= RUNS_TO_END_S \
                    and end >= old_prog_ov - RUNS_TO_END_S
                win = None if whole else _cued_window(start, end,
                                                      old_prog_ov, 0.2)
                if win == "gone":
                    region_notes.append(
                        f"note: overlay {ov.get('id')} was removed — the "
                        "moment it was cued to is no longer in the edit.")
                    continue
                if win is not None:
                    ns, ne = win
                    nd = round(ne - ns, 2)
                    if ov.get("kind") == "video" and nd > d0:
                        # the clip's own length is unknown here: never ask
                        # it for more than it played
                        nd = round(d0, 2)
                    if (round(ns, 2), nd) != (round(start, 2), round(d0, 2)):
                        ov["start"] = round(ns, 2)
                        if nd < d0 - 1e-6:
                            for prop in ("x", "y", "scale", "rotation",
                                         "opacity"):
                                if isinstance(ov.get(prop), list):
                                    ov[prop] = clip_anim(ov[prop], nd)
                        ov["duration_s"] = nd
                        region_notes.append(
                            f"note: overlay {ov.get('id')} moved to "
                            f"{ov['start']:g}-{round(ov['start'] + nd, 2):g}s "
                            "with its moment.")
                elif ov.get("kind") == "video":
                    probes = [start + (end-start)*fraction for fraction in (.01, .5, .99)]
                    if any(old_tl.out_to_src(t) != new_tl.out_to_src(t) for t in probes):
                        region_notes.append(
                            f"SYNC REVIEW REQUIRED: video overlay {ov.get('id')} remains "
                            "anchored to program time, but its underlying source changed. "
                            "An externally cropped program may now be out of sync; inspect "
                            "or replace it with source-time frame.focus_track crops.")
            if ov.get("screen"):
                old_arr = float(ov["start"]) + float(ov["duration_s"])
                # The handoff is found by the OLD windows first (round 75):
                # id-stable, so an arrival shifted 16s by a clip spliced in
                # FRONT still resolves to the same insert. The near-match
                # below caps at 2.5s and read that shift as "clip gone",
                # silently dropping a transition the user had tuned.
                hit = None
                for iid, w in old_wins.items():
                    if abs(w[0] - old_arr) < 0.05 \
                            and _ins_asset(old_items, iid) \
                            == ov.get("asset_key"):
                        nw = tk_windows.get(iid)
                        if nw:
                            hit = (iid, nw)
                        break
                if hit is None:
                    hit = next(((iid, w) for iid, w in tk_windows.items()
                                if _ins_asset(edl.get("inserts"), iid)
                                == ov.get("asset_key")
                                and abs(w[0] - old_arr) < 2.5),
                               None)
                if hit is None:
                    region_notes.append(
                        f"note: screen takeover {ov.get('id')} was removed — "
                        "the clip it pushed into is no longer in the edit.")
                    continue
                h_id, win = hit
                dur = float(ov["duration_s"])
                # The push films ONE scene (round 74). Its corners were
                # measured on the shot right before the handoff, so a window
                # crossing the cut BEHIND that shot pins content onto
                # different footage: a real launch video carried a 2.42s
                # push whose device shot had shrunk to 1.88s, and the first
                # half-second of the "transition" played over the previous
                # scene. The push shortens to the scene instead of bleeding
                # across the cut behind it.
                floor = _scene_floor(win[0])
                room = round(win[0] - floor - 0.05, 2)
                if room < SCREEN_TAKEOVER_MIN_S:
                    region_notes.append(
                        f"note: screen takeover {ov.get('id')} was removed — "
                        f"only {max(room, 0.0):.2f}s of the shot it pushes "
                        "into survives, too short for the push.")
                    continue
                if dur > room:
                    shift = round(dur - room, 3)
                    scr = dict(ov.get("screen") or {})
                    path = scr.get("corner_path")
                    if path:
                        # Knots are seconds from the window START, and the
                        # cut came off the FRONT: shift every knot and drop
                        # the ones now before zero. The renderer holds flat
                        # before the first surviving knot, so nothing needs
                        # interpolating; under two knots is no track at all.
                        kept_p = [[round(float(p[0]) - shift, 3)]
                                  + [float(v) for v in p[1:]]
                                  for p in path
                                  if float(p[0]) >= shift - 1e-6]
                        scr["corner_path"] = kept_p if len(kept_p) >= 2 \
                            else None
                        ov["screen"] = scr
                    ov["duration_s"] = dur = room
                    region_notes.append(
                        f"note: screen takeover {ov.get('id')} now pushes "
                        f"for {room}s — the shot it pushes into shrank, and "
                        "the push stays inside it.")
                new_start = round(win[0] - dur, 2)
                if new_start < 0.0:
                    region_notes.append(
                        f"note: screen takeover {ov.get('id')} was removed — "
                        "there is no longer room before the clip for the push.")
                    continue
                if abs(new_start - float(ov["start"])) > 0.01:
                    region_notes.append(
                        f"note: screen takeover {ov.get('id')} moved to "
                        f"{new_start}-{win[0]}s, staying joined to its clip.")
                    ov["start"] = new_start
                # The handoff is invisible ONLY while the pin's last frame
                # is the clip's first frame. The offset is re-derived from
                # the clip EVERY pass: a clip whose own clip_start changed
                # (set_insert_window) otherwise leaves the pin ending short
                # of the frame the clip opens on — a real EDL carried
                # source_start 5.66 against a clip at 8.78, a 0.7s jump
                # inside the one join the effect exists to hide.
                if ov.get("kind") == "video":
                    h_ins = next((i for i in (edl.get("inserts") or [])
                                  if i.get("id") == h_id), None)
                    if h_ins is not None:
                        want = round(max(0.0, float(
                            h_ins.get("source_start_s") or 0.0) - dur), 2)
                        if abs(want - float(ov.get("source_start_s")
                                            or 0.0)) > 0.01:
                            ov["source_start_s"] = want
                            region_notes.append(
                                f"note: screen takeover {ov.get('id')} "
                                "re-aligned its pinned footage so the "
                                "handoff stays on the same frame.")
                kept_ov.append(ov)
                continue
            if float(ov["start"]) > max(0.0, prog - 0.2):
                region_notes.append(
                    f"note: overlay {ov.get('id')} was removed — it starts "
                    "after the end of the shortened edit.")
                continue
            if float(ov["start"]) + float(ov["duration_s"]) > prog + 0.01:
                nd = round(prog - float(ov["start"]), 2)
                if nd < 0.2:
                    region_notes.append(
                        f"note: overlay {ov.get('id')} was removed — under "
                        "0.2s of its window survives the shortened edit.")
                    continue
                ov["duration_s"] = nd
                # keyframed motion must shrink WITH the window, or the
                # stranded keyframes make validation reject the whole write
                for prop in ("x", "y", "scale", "rotation", "opacity"):
                    if isinstance(ov.get(prop), list):
                        ov[prop] = clip_anim(ov[prop], nd)
                region_notes.append(
                    f"note: overlay {ov.get('id')} now ends at "
                    f"{round(float(ov['start']) + nd, 2)}s to fit the "
                    "shortened edit.")
            kept_ov.append(ov)
        if picture_cameras:
            cameras = {z.get("id"): z for z in fx.get("zooms") or []}
            for ov in kept_ov:
                camera = cameras.get(picture_cameras.get(ov.get("id")))
                if not camera:
                    continue
                dur = round(camera["end"] - camera["start"], 4)
                if dur >= .2 and (abs(dur - ov["duration_s"]) > 1e-6 or ov["start"] != camera["start"]):
                    # Following both mapped edges also keeps the last source
                    # frame inside the authored cutaway when the word edge moves.
                    if not ov.get("hold") and abs(dur - ov["duration_s"]) > 1e-6:
                        ov["rate"] = (ov.get("rate") or 1.) * ov["duration_s"] / dur
                    ov["start"], ov["duration_s"] = camera["start"], dur
                    for prop in ("x", "y", "scale", "rotation", "opacity"):
                        if isinstance(ov.get(prop), list):
                            ov[prop] = clip_anim(ov[prop], dur)
        if slide_parts:
            slide_pages = {o["id"]: o for o in kept_ov if o.get("id") in slide_parts.values()}
            for o in edl["overlays"]:
                page = slide_pages.get(slide_parts.get(o.get("id")))
                if page:
                    member = dict(o)
                    seat_slide_item(member, page)
                    kept_ov.append(member)
        edl["overlays"] = kept_ov
    if edl.get("texts"):
        # A text carrying anchor_insert does not live in program time at all
        # — it belongs to a spliced card, and the card moves whenever any
        # earlier insert is added, moved, resized or removed. Re-derive it
        # from the card's NEW window (and drop it when the card is gone) so
        # the words can never be left behind on the footage while the card
        # renders blank.
        windows = insert_windows(edl.get("inserts"), new_tl)
        kept_tx = []
        for tx in edl["texts"]:
            tx = dict(tx)
            if tx.get("id") in slide_parts:
                page = slide_pages.get(slide_parts[tx["id"]])
                if page:
                    seat_slide_item(tx, page)
                    kept_tx.append(tx)
                continue
            behind = tx.get("behind")
            if behind:
                # CONTENT-anchored, and it has to be: the mask is pixels of
                # PARTICULAR footage (behind.src_start/src_end are source
                # seconds). Clamped in program time like an ordinary text, the
                # words would slide off their own matte the first time anything
                # upstream was trimmed — and the subject would then be cut out
                # of a different second of video, which reads as the person
                # being erased in the wrong place.
                moved = remap_program_span(old_tl, new_tl, float(tx["start"]),
                                           float(tx["end"]))
                if moved is None:
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\", behind the "
                        "subject) was removed — the footage it was on is no "
                        "longer in the edit.")
                    continue
                ns, ne = moved
                if ne - ns < 0.4:
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\", behind the "
                        "subject) was removed — too little of the footage it "
                        "was measured on survives the cut.")
                    continue
                src = (float(behind["src_start"]), float(behind["src_end"]))
                ramp = new_tl.ramp_over(*src)
                if (ns, ne) != (tx.get("start"), tx.get("end")):
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") moved to "
                        f"{ns}-{ne}s" + (" with its footage." if ramp else
                                         ", staying behind the same subject."))
                    tx["start"], tx["end"] = ns, ne
                if ramp and not old_tl.ramp_over(*src):
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") now has speed "
                        f"ramp {ramp[0]} ({ramp[1]:g}x) over its footage, so "
                        "its subject mask (measured frame-for-frame at 1x) "
                        "cannot follow the picture — it burns as a plain title "
                        "ON TOP of the picture until the ramp is removed.")
                kept_tx.append(tx)
                continue
            anchor = tx.get("anchor_insert")
            if anchor:
                win = windows.get(anchor)
                if win is None:
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") was removed "
                        "with the card it was on.")
                    continue
                ns, ne = card_text_window(*win)
                if ne - ns < 0.3:      # card too short to hold readable text
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") was removed — "
                        "its card is now too short to show it.")
                    continue
                if (ns, ne) != (tx.get("start"), tx.get("end")):
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") moved to "
                        f"{ns}-{ne}s, staying on its card.")
                    if ne - ns < float(tx["end"]) - float(tx["start"]):
                        _clip_text_motion(tx, ne - ns)
                    tx["start"], tx["end"] = ns, ne
                kept_tx.append(tx)
                continue
            # A callout is cued to what is said (add_text 'SIMULATION' on the
            # rocket shot): it follows its words like a motion graphic; one
            # held over the whole programme keeps the programme.
            t0, t1 = float(tx["start"]), float(tx["end"])
            old_prog_tx = round(old_tl.out_duration, 2)
            if not (t0 <= RUNS_TO_END_S and t1 >= old_prog_tx - RUNS_TO_END_S):
                win = _cued_window(t0, t1, old_prog_tx, 0.3)
                if win == "gone":
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") was removed — "
                        "the moment it was cued to is no longer in the edit.")
                    continue
                if win is not None and (round(win[0], 2), round(win[1], 2)) \
                        != (round(t0, 2), round(t1, 2)):
                    ns, ne = round(win[0], 2), round(win[1], 2)
                    if ne - ns < t1 - t0 - 1e-6:
                        _clip_text_motion(tx, ne - ns)
                    tx["start"], tx["end"] = ns, ne
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") moved to "
                        f"{ns:g}-{ne:g}s with its moment.")
            if float(tx["end"]) > prog:
                if float(tx["start"]) >= prog - 0.3:
                    region_notes.append(
                        f"note: text {tx.get('id')} "
                        f"(\"{str(tx.get('text', ''))[:24]}\") was removed — "
                        "its window falls outside the shortened edit.")
                    continue
                tx["end"] = round(prog, 2)
                _clip_text_motion(tx, tx["end"] - float(tx["start"]))
                region_notes.append(
                    f"note: text {tx.get('id')} now ends at {tx['end']}s to "
                    "fit the shortened edit.")
            kept_tx.append(tx)
        edl["texts"] = kept_tx
    if edl.get("vectors"):
        # A vector graphic is cued to what is said (a threshold line drawn
        # on 'line', a cross over the b-roll it rejects): it follows its
        # moment through a re-cut like a text callout or a motion graphic;
        # one held over the whole programme is layout and keeps the
        # programme. Altman run (w1023): vec2-vec4 on 4590 and 4587 stayed
        # at their old program times after every keep change, with no note,
        # and each editor re-timed them by hand.
        kept_vec = []
        old_prog_vec = round(old_tl.out_duration, 2)
        for vec in edl["vectors"]:
            vec = dict(vec)
            t0, t1 = float(vec["start"]), float(vec["end"])
            if not (t0 <= RUNS_TO_END_S
                    and t1 >= old_prog_vec - RUNS_TO_END_S):
                win = _cued_window(t0, t1, old_prog_vec, 0.2)
                if win == "gone":
                    region_notes.append(
                        f"note: vector {vec.get('id')} ({vec.get('kind')}) "
                        "was removed — the moment it was cued to is no "
                        "longer in the edit.")
                    continue
                if win is not None and (round(win[0], 2), round(win[1], 2)) \
                        != (round(t0, 2), round(t1, 2)):
                    ns, ne = round(win[0], 2), round(win[1], 2)
                    if ne - ns < t1 - t0 - 1e-6:
                        _clip_element_motion(vec, ne - ns)
                    vec["start"], vec["end"] = ns, ne
                    region_notes.append(
                        f"note: vector {vec.get('id')} ({vec.get('kind')}) "
                        f"moved to {ns:g}-{ne:g}s with its moment.")
            if float(vec["end"]) > prog:
                if float(vec["start"]) >= prog - 0.3:
                    region_notes.append(
                        f"note: vector {vec.get('id')} ({vec.get('kind')}) "
                        "was removed — its window falls outside the "
                        "shortened edit.")
                    continue
                vec["end"] = round(prog, 2)
                _clip_element_motion(
                    vec, vec["end"] - float(vec["start"]))
                region_notes.append(
                    f"note: vector {vec.get('id')} now ends at "
                    f"{vec['end']}s to fit the shortened edit.")
            kept_vec.append(vec)
        edl["vectors"] = kept_vec
    if edl.get("motion"):
        # Motion graphics are usually cued to words ("10x" lands as he says
        # it), so over kept footage they follow that content through upstream
        # cuts, like behind-subject text. Over spliced media they ride the
        # insert's shift; otherwise they clamp like vectors.
        kept_mo = []
        cover_kept = []                 # (old end, new end) of a kept cover
        old_prog = round(old_tl.out_duration, 2)
        for mo in edl["motion"]:
            mo = dict(mo)
            s0, e0 = float(mo["start"]), float(mo["end"])
            if mo.get("template") in PINNED_MOTION_TEMPLATES and \
                    s0 <= 0.05 and e0 >= old_prog - 0.05:
                # a persistent headline held for the whole program stays
                # the whole program (it is layout, not a cued moment)
                if (s0, e0) != (0.0, prog):
                    mo["start"], mo["end"] = 0.0, prog
                kept_mo.append(mo)
                continue
            # an end a hair past the old programme end (rounding) still
            # ran to the end: read it at the end
            e0m = min(e0, old_prog)
            on_footage = (old_tl.out_to_src(s0) is not None
                          and old_tl.out_to_src(e0m) is not None)
            behind = (mo.get("behind")
                      if mo.get("layer") == "behind_subject" else None)
            if behind:
                # Behind-subject graphics are bound to the pixels their mask
                # was measured on, exactly like behind-subject text: follow
                # the mask's SOURCE span, die with that footage, and say so
                # when a later cut lands inside it (the renderer then draws
                # the graphic above the picture rather than mis-matting it).
                pieces = new_tl.span_to_out(float(behind["src_start"]),
                                            float(behind["src_end"]))
                moved = remap_program_span(old_tl, new_tl, s0, e0)
                if moved is None and pieces:
                    moved = (round(pieces[0][0], 2), round(pieces[-1][1], 2))
                if not pieces or moved is None or moved[1] - moved[0] < 0.4:
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} "
                        f"({mo.get('template')}, behind the subject) was "
                        "removed — the footage its subject mask was measured "
                        "on is no longer in the edit.")
                    continue
                ns, ne = moved
                src = (float(behind["src_start"]), float(behind["src_end"]))
                ramp = new_tl.ramp_over(*src)
                if (ns, ne) != (s0, e0):
                    mo["start"], mo["end"] = ns, ne
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} moved to "
                        f"{ns}-{ne}s" + (
                            " with its footage." if len(pieces) > 1 or ramp
                            else ", staying behind the same subject."))
                if len(pieces) > 1 and len(old_tl.span_to_out(*src)) <= 1:
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} now has a cut "
                        "inside its window, so its subject mask cannot follow "
                        "the picture — it renders ABOVE the footage until it "
                        "is moved back inside one take (set_motion_graphic "
                        "re-measures).")
                if ramp and not old_tl.ramp_over(*src):
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} now has speed "
                        f"ramp {ramp[0]} ({ramp[1]:g}x) over its footage, so "
                        "its subject mask (measured frame-for-frame at 1x) "
                        "cannot follow the picture — it renders ABOVE the "
                        "footage until the ramp is removed or the graphic is "
                        "moved onto footage at normal speed "
                        "(set_motion_graphic re-measures).")
                kept_mo.append(mo)
                continue
            if on_footage:
                moved = remap_program_span(old_tl, new_tl, s0, e0m)
                if (moved is None or moved[1] - moved[0] < 0.3) and \
                        mo.get("template") in OPENING_TITLE_TEMPLATES and \
                        s0 <= RUNS_TO_END_S and prog - (e0 - s0) >= 0.3:
                    # The cover headline is the short's title, cued to frame
                    # 0, not to the words under it: cutting the head footage
                    # it opened on keeps it opening the programme (CHM 2013
                    # run, 23 Oct: cut_output_range on 4498 v38 -> v39
                    # removed 'cover' and the band took frame 0).
                    mo["start"], mo["end"] = 0.0, round(e0 - s0, 2)
                    cover_kept.append((e0, mo["end"]))
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} "
                        f"({mo.get('template')}) keeps the opening "
                        f"0-{mo['end']:g}s — the footage it opened on was "
                        "cut, and it is the short's title.")
                    kept_mo.append(mo)
                    continue
                if moved is None or moved[1] - moved[0] < 0.3:
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} "
                        f"({mo.get('template')}) was removed — the moment it "
                        "was cued to is no longer in the edit.")
                    continue
                if e0 >= old_prog - RUNS_TO_END_S:
                    moved = (moved[0], prog)     # it ran to the end: still does
                opening = False
                if s0 <= RUNS_TO_END_S:
                    # the hook still opens the programme, and stays readable
                    if e0 >= old_prog - RUNS_TO_END_S:
                        held = (0.0, prog)
                    else:
                        held = opening_window(moved, s0, e0, prog,
                                              OPENING_HOLD_MIN_S)
                    opening = held != tuple(moved)
                    moved = held
                if (moved[0], moved[1]) != (s0, e0):
                    mo["start"], mo["end"] = moved
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} moved to "
                        f"{moved[0]}-{moved[1]}s "
                        + ("— it opens the programme, so it keeps the "
                           "opening." if opening else "with its moment."))
            else:
                d = _insert_shift(s0, e0)
                if d:
                    mo["start"], mo["end"] = round(s0 + d, 2), round(e0 + d, 2)
                else:
                    # It starts on footage and ends on a spliced insert (a
                    # payoff held over the closing still, br1 3801 v30 -> v31:
                    # a 0.41 s trim left it 0.41 s late on its word): each
                    # end follows its own content.
                    moved = _follow_span(s0, e0, old_prog)
                    if moved not in (None, "gone") and \
                            moved[1] - moved[0] >= 0.3 and moved != (s0, e0):
                        mo["start"], mo["end"] = moved
                        region_notes.append(
                            f"note: motion graphic {mo.get('id')} moved to "
                            f"{moved[0]}-{moved[1]}s with its moment.")
            if float(mo["end"]) > prog:
                if float(mo["start"]) >= prog - 0.3:
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} was removed — "
                        "its window falls outside the shortened edit.")
                    continue
                mo["end"] = round(prog, 2)
            kept_mo.append(mo)
        for old_end, new_end in cover_kept:
            # the band that followed the cover still starts where it ends
            for mo in kept_mo:
                if mo.get("template") in PINNED_MOTION_TEMPLATES and \
                        any(abs(float(o.get("start") or 0) - old_end) <= 0.05
                            for o in edl["motion"] if o.get("id") == mo.get("id")) \
                        and float(mo["start"]) < new_end and \
                        float(mo["end"]) - new_end >= 0.3:
                    mo["start"] = new_end
                    region_notes.append(
                        f"note: motion graphic {mo.get('id')} starts at "
                        f"{new_end:g}s, where the cover ends.")
        edl["motion"] = kept_mo
    if edl.get("caption_mutes"):
        # CONTENT-anchored: a mute exists to keep captions off a particular
        # moment (the effect / graphic it was paired with), so it must follow
        # that footage exactly like the stylize it shadows. Left program-
        # anchored, a cut upstream would slide the mute onto innocent speech
        # and silently delete those captions instead.
        kept_mu = []
        for m0, m1 in edl["caption_mutes"]:
            moved = remap_program_span(old_tl, new_tl, float(m0), float(m1))
            if moved is None:
                # Anchored inside spliced media (which is never captioned
                # anyway): keep the window, clamped so it still validates.
                if old_tl.out_to_src(float(m0)) is None or \
                        old_tl.out_to_src(float(m1)) is None:
                    if float(m0) < max(0.0, prog - 0.05):
                        kept_mu.append([float(m0),
                                        round(min(float(m1), prog), 2)])
                    continue
                region_notes.append(
                    "note: a caption mute was dropped — the footage it was "
                    "on is no longer in the edit, so those captions show "
                    "again.")
                continue
            ns, ne = moved
            if ne - ns < 0.05:
                region_notes.append(
                    "note: a caption mute was dropped — almost none of the "
                    "footage it was on survives the cut.")
                continue
            if (ns, ne) != (m0, m1):
                region_notes.append(
                    f"note: a caption mute moved to {ns}-{ne}s so it stays "
                    "on the same moment.")
            kept_mu.append([ns, ne])
        edl["caption_mutes"] = kept_mu
    if edl.get("fx"):
        region_notes += _remap_fx(edl, old_tl, new_tl)
    region_notes += _reveal_follow(edl, getattr(new_tl, "segs", None)
                                   or edl.get("keep") or [],
                                   getattr(old_tl, "segs", None))
    return region_notes


# EDL.fx re-anchoring (Wave 0 seams, INTERFACES.md §4.1). A picture-stage
# device is CONTENT-anchored like a zoom or a stylize ("flash him white on
# that word" follows the word); a junction device decorates a CUT and follows
# that cut through the content either side of it; a music_bus device follows
# its music item. Devices of at most this long keep their exact length when
# their footage moves — a 1-frame negate stays one frame.
_FX_SHORT_S = 0.25


def _fx_cut_after_remap(at, old_tl, new_tl):
    """New program second of the cut at old program second ``at``, found
    through the content either side of it (the incoming shot first), or None
    when no cut of that content survives."""
    eps = 0.005
    new_cuts = cut_points(new_tl)
    cands = []
    src_in = old_tl.out_to_src(at + eps)
    if src_in is not None:
        t = new_tl.src_to_out(src_in)
        if t is not None:
            cands.append(t - eps)
    src_out = old_tl.out_to_src(at - eps)
    if src_out is not None:
        t = new_tl.src_to_out(src_out)
        if t is not None:
            cands.append(t + eps)
    if src_in is None and src_out is None:
        cands.append(at)            # insert to insert: the edit position
    for c in cands:
        near = [x for x in new_cuts if abs(x - c) <= 0.02]
        if near:
            return min(near, key=lambda x: abs(x - c))
    return None


def _remap_fx(edl, old_tl, new_tl):
    """Move EDL.fx items with their anchors after a time-base change;
    mutates ``edl["fx"]``, returns disclosure notes."""
    notes, kept = [], []
    prog = round(new_tl.out_duration, 2)
    music_ids = {m.get("id") for m in edl.get("music") or []
                 if isinstance(m, dict)}
    old_cuts = cut_points(old_tl)
    for it in edl.get("fx") or []:
        if not isinstance(it, dict):
            kept.append(it)
            continue
        it = dict(it)
        fid, stage = it.get("id"), it.get("stage")
        what = f"{it.get('type')} {fid}"
        if stage == "music_bus":
            if it.get("music_id") in music_ids:
                kept.append(it)
            else:
                notes.append(f"note: {what} was removed — its music item is "
                             "no longer in the edit.")
            continue
        if stage == "junction":
            at = float(it.get("at") or 0.0)
            if any(abs(at - c) <= 0.02 for c in old_cuts):
                new_at = _fx_cut_after_remap(at, old_tl, new_tl)
            else:
                # not on a cut: a moment of the footage, like an sfx
                src = old_tl.out_to_src(at)
                new_at = new_tl.src_to_out(src) if src is not None else at
            if new_at is None or new_at > prog + 0.01:
                notes.append(f"note: {what} was removed — the cut it "
                             "decorated is no longer in the edit.")
                continue
            if abs(new_at - at) > 0.005:
                notes.append(f"note: {what} moved to {round(new_at, 2)}s so "
                             "it stays on the same cut.")
            it["at"] = round(new_at, 2)
            kept.append(it)
            continue
        if it.get("start") is None or it.get("end") is None:
            kept.append(it)
            continue
        s0, e0 = float(it["start"]), float(it["end"])
        moved = remap_program_span(old_tl, new_tl, s0, e0)
        if moved is None:
            if old_tl.out_to_src(s0) is None or old_tl.out_to_src(e0) is None:
                # anchored inside a spliced insert: keep its program window,
                # clamped so validation cannot reject the write
                if s0 > max(0.0, prog - 0.01):
                    notes.append(f"note: {what} was removed — its window "
                                 "falls outside the shortened edit.")
                    continue
                if e0 > prog:
                    it["end"] = prog
                    notes.append(f"note: {what} now ends at {prog}s to fit "
                                 "the shortened edit.")
                kept.append(it)
                continue
            notes.append(f"note: {what} was removed — the footage it was on "
                         "is no longer in the edit.")
            continue
        ns, ne = moved
        if e0 - s0 <= _FX_SHORT_S:
            ne = round(min(prog, ns + (e0 - s0)), 2)
        if ne - ns < 0.01:
            notes.append(f"note: {what} was removed — almost none of the "
                         "footage it was on survives the cut.")
            continue
        if (ns, ne) != (round(s0, 2), round(e0, 2)):
            notes.append(f"note: {what} moved to {ns}-{ne}s so it stays on "
                         "the same footage.")
        it["start"], it["end"] = ns, ne
        kept.append(it)
    edl["fx"] = kept
    return notes


# follow.MOVE_MIN_S: the shortest glide a face-following crop plays on screen
# (kept equal by tests; this module stays importable by the backend alone).
FOLLOW_GLIDE_MIN_S = 0.8


def revealed_follow(spans, keep, old_keep=None, glide=FOLLOW_GLIDE_MIN_S):
    """(spans, n) — face-following paths (frame.follow / a card's follow,
    worker/follow.py) whose quick re-aims now PLAY: follow.plan hides a
    re-aim inside footage the edit had cut (a jump cut), as short as that
    gap. When a later edit keeps that footage again the re-aim would whip
    across the screen, so each move shorter than ``glide`` that now
    overlaps kept footage by more than a frame — and did not before
    (``old_keep``; a move already on screen, a walk's pan, is left as
    planned) — is stretched to ``glide`` (as far as its neighbouring keys
    allow), centred where it was. n is the number of moves slowed. Pure:
    no measuring, no other key moves."""
    kept = [(float(a), float(b)) for a, b in keep or []]
    was = None if old_keep is None else [(float(a), float(b)) for a, b in old_keep]

    def shows(a, b, segs):
        return any(min(b, e) - max(a, s) > 1.0 / 30.0 for s, e in segs)
    out, n = [], 0
    for sp in spans or []:
        if not isinstance(sp, dict):
            out.append(sp)
            continue
        try:
            keys = [[float(k[0]), float(k[1]), float(k[2])] for k in sp.get("k") or []]
            t0, t1 = float(sp.get("t0")), float(sp.get("t1"))
        except (TypeError, ValueError, IndexError):
            out.append(sp)
            continue
        changed = False
        for i in range(len(keys) - 1):
            a, b = keys[i][0], keys[i + 1][0]
            if keys[i][1:] == keys[i + 1][1:] or b - a >= glide - 1e-3:
                continue
            if not shows(a, b, kept) or (was is not None and shows(a, b, was)):
                continue
            lo = keys[i - 1][0] + .04 if i > 0 else min(a, t0)
            hi = keys[i + 2][0] - .04 if i + 2 < len(keys) else max(b, t1)
            c = (a + b) / 2.0
            na, nb = max(lo, c - glide / 2.0), min(hi, c + glide / 2.0)
            if nb - na < glide:          # blocked on one side: lean the other
                na = max(lo, nb - glide)
                nb = min(hi, na + glide)
            na, nb = round(min(na, a), 3), round(max(nb, b), 3)
            if nb - na <= (b - a) + 1e-3:
                continue
            keys[i][0], keys[i + 1][0] = na, nb
            changed = True
            n += 1
        out.append(dict(sp, k=keys) if changed else sp)
    return out, n


def _reveal_follow(edl, keep, old_keep=None):
    """revealed_follow over the frame's and every card's follow paths."""
    total = 0
    frame = edl.get("frame")
    if isinstance(frame, dict) and frame.get("follow"):
        frame["follow"], n = revealed_follow(frame["follow"], keep, old_keep)
        total += n
    for card in (edl.get("effects") or {}).get("picture_cards") or []:
        if isinstance(card, dict) and card.get("follow"):
            card["follow"], n = revealed_follow(card["follow"], keep, old_keep)
            total += n
        # a stack panel that follows its speaker (CardPanel.follow)
        for panel in (card.get("panels") or []) if isinstance(card, dict) else []:
            if isinstance(panel, dict) and panel.get("follow"):
                panel["follow"], n = revealed_follow(panel["follow"], keep,
                                                     old_keep)
                total += n
    if not total:
        return []
    return [f"note: {total} face-following re-aim{'s' if total != 1 else ''} "
            "that happened on a jump cut now play{} on screen (that footage is "
            "kept again) — slowed to a {:g}s glide.".format(
                "s" if total == 1 else "", FOLLOW_GLIDE_MIN_S)]


def _shot_at(shots, t):
    """Which indexed shot contains source second `t`, or None.

    Shots are contiguous and sorted, so a plain scan is fine (a long video has
    tens of them, not thousands). `t` is nudged INWARD by a frame's worth of
    time by the caller, because a keep segment's own end lands exactly on a
    shot boundary about as often as not and the answer there is ambiguous.
    """
    for sh in shots:
        try:
            if float(sh["start"]) - 1e-6 <= t < float(sh["end"]) + 1e-6:
                return int(sh["id"])
        except (KeyError, TypeError, ValueError):
            continue
    return None


# A keep segment's endpoints sit ON the cut. Comparing the exact endpoints
# would ask "which shot owns this instant", which is ambiguous at a boundary;
# stepping ~one frame inside each side asks "which shot is the footage either
# side of this cut from", which is the real question.
_JUNCTION_EPS = 0.04


def transition_junctions(edl, index, n_blocks=None):
    """Which junctions a transition should land on.

    Returns a set of junction indices, where junction k sits between render
    block k and block k+1 (blocks are the keep segments with inserts spliced in
    at their boundaries — the same order build_filtergraph assembles).

    THE POINT OF THIS FUNCTION. After cut_silences a talking-head video has one
    junction per removed pause, and nearly all of them are inside a single
    continuous shot. Those are jump cuts, and a jump cut works by being
    invisible. A whip pan on each one fires a full-screen effect every couple
    of seconds through footage that never changed scene — a real user shipped
    exactly that and called it broken. So scope 'scene' keeps only the
    junctions where the footage genuinely changes:

      * either side is an INSERT (b-roll, title card, generated clip) — always
        a real scene change;
      * the two keep segments either side come from DIFFERENT indexed shots.

    With no shots in the index (a canvas program, or an index too old to carry
    them) there is nothing to distinguish a scene change from a jump cut, so
    this returns every junction — the honest answer is the previous behaviour,
    not silently zero transitions.
    """
    keep = [(float(k[0]), float(k[1])) for k in (edl.get("keep") or [])
            if k is not None and len(k) >= 2]
    inserts = list(edl.get("inserts") or [])
    transition = ((edl.get("effects") or {}).get("transition") or {})
    scope = transition.get("scope") or "scene"

    def selected(rows):
        requested = transition.get("junctions")
        if requested is None:
            return set(rows)
        try:
            exact = {int(value) for value in requested if int(value) >= 0}
        except (TypeError, ValueError):
            return set(rows)
        return set(rows) & exact

    # Rebuild the block order build_filtergraph uses: inserts splice in at
    # their keep boundary, before the segment that starts there. Segment
    # lengths must be the speed-REMAPPED ones, exactly as the renderer uses,
    # or an edit with speed spans would place its inserts at the wrong blocks.
    try:
        seg_out_len = Timeline(keep, inserts, edl.get("speed")).seg_out_len
    except Exception:
        seg_out_len = [max(0.0, e - s) for s, e in keep]
    # ONE ordering, shared with ins_durs below and with Timeline.ins — the
    # block list indexes into both, so a different tie-break in either would
    # pair a junction with another insert's length.
    ins_order = [_ins_tuple(i) for i in sorted(inserts, key=_ins_sort_key)]
    at_list = [at for at, _d in ins_order]
    blocks, ins_j, pre = [], 0, 0.0
    for i, (s, e) in enumerate(keep):
        while ins_j < len(at_list) and at_list[ins_j] <= pre + 1e-6:
            blocks.append(("ins", ins_j))
            ins_j += 1
        blocks.append(("seg", i))
        pre += seg_out_len[i] if i < len(seg_out_len) else max(0.0, e - s)
    while ins_j < len(at_list):
        blocks.append(("ins", ins_j))
        ins_j += 1
    if n_blocks is not None and len(blocks) != n_blocks:
        # The renderer is authoritative about its own block count. If the two
        # ever disagree, fall back to every junction rather than dropping
        # transitions the user asked for at the wrong places.
        return selected(range(max(0, n_blocks - 1)))

    n_junctions = max(0, len(blocks) - 1)

    # A SCREEN TAKEOVER'S HANDOFF IS NOT A CUT (round 55). The clip a takeover
    # hands off to is spliced in like any other, so every rule above calls its
    # junction a scene change — and a dip to black or a whip pan lands in the
    # exact middle of the one join the whole effect exists to make invisible.
    # It is also the junction a user is least likely to spot in a tool result
    # and most likely to describe as "the transition is broken". These are
    # excluded before scope is even consulted, so 'every_cut' cannot reinstate
    # them either: nothing about a takeover is a cut the user chose.
    ends = set()
    for ov in (edl.get("overlays") or []):
        if isinstance(ov, dict) and ov.get("screen"):
            ends.add(round(float(ov["start"]) + float(ov["duration_s"]), 2))
    protected = set()
    if ends:
        ins_durs = [d for _at, d in ins_order]
        acc, starts = 0.0, []
        for kind, i in blocks:
            starts.append(round(acc, 2))
            if kind == "seg":
                acc += (seg_out_len[i] if i < len(seg_out_len)
                        else max(0.0, keep[i][1] - keep[i][0]))
            else:
                acc += ins_durs[i] if i < len(ins_durs) else 0.0
        for k in range(n_junctions):
            # junction k sits at the START of block k+1
            if any(abs(starts[k + 1] - e) < 0.06 for e in ends):
                protected.add(k)
    # A PAYOFF HOLD IS NOT A CUT either (round 7): the renderer shows the
    # footage block before it stopped on its last composed frame
    # (renderer.hold_video_parts), so a dip or a whip there would break the
    # one join the hold exists to hide.
    ins_sorted = sorted(inserts, key=_ins_sort_key)
    for k in range(n_junctions):
        kind, j = blocks[k + 1]
        if kind == "ins" and blocks[k][0] == "seg" and j < len(ins_sorted) \
                and is_hold_insert(ins_sorted[j]):
            protected.add(k)

    if scope == "every_cut":
        return selected(set(range(n_junctions)) - protected)
    if scope == "media":
        return selected({k for k in range(n_junctions)
                         if k not in protected
                         and (blocks[k][0] == "ins"
                              or blocks[k + 1][0] == "ins")})

    shots = (index or {}).get("shots") or []
    if not shots:
        return selected(set(range(n_junctions)) - protected)

    out = set()
    for k in range(n_junctions):
        if k in protected:
            continue
        a_kind, a_i = blocks[k]
        b_kind, b_i = blocks[k + 1]
        if a_kind == "ins" or b_kind == "ins":
            out.add(k)                      # spliced media: a real change
            continue
        a_end = keep[a_i][1] - _JUNCTION_EPS
        b_start = keep[b_i][0] + _JUNCTION_EPS
        sa, sb = _shot_at(shots, a_end), _shot_at(shots, b_start)
        # Unknown on either side (a keep span outside every shot) counts as a
        # change: a transition the user did not want is a smaller error than
        # silently dropping one at a real scene boundary.
        if sa is None or sb is None or sa != sb:
            out.add(k)
    return selected(out)


def merge_spans(spans, gap=0.3):
    """Merge output spans closer than `gap` — keeps ffmpeg enable expressions
    short when there are hundreds of speech spans."""
    if not spans:
        return []
    spans = sorted(spans)
    merged = [list(spans[0])]
    for s, e in spans[1:]:
        if s - merged[-1][1] <= gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]

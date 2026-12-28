"""Department ``rhythm`` (Wave 2 track 2C): the clock, measured.

  analyze_music   the structure of the edit's track (tempo, beats, bars,
                  sections, drops, gaps, kicks/snares/hats, 808s, filter
                  openings) as a one-screen map, with where each lands in
                  the program. No track yet: it says so, and that one can be
                  placed (Valmera may choose the music); the speech prosody
                  grid is the clock meanwhile.
  get_syllables   syllable onsets of the words said in a program window
                  ("try / ing.") for syllable-timed type and cuts
  check_speech    deterministic listening over a program window: which
                  words are audible, what sound no word covers (an
                  untranscribed "um", a fragment of a cut word, a breath),
                  clipping and clicks — measured, never guessed
  align_lyrics    the user's lyrics on the singer's timing (DP alignment to
                  the recognised vocal words)

All four are READ verbs (no EDL write). Every lane runs them: numpy +
ffmpeg, no model.
"""

import json
import os

DEPARTMENT = "rhythm"
VERBS = ("analyze_music", "get_syllables", "check_speech", "align_lyrics")
USER_PROVENANCE = ("user_upload", "user_named", "user_picked_library", "valmera_chosen")


def _latest(ctx):
    return json.loads(json.dumps(ctx.latest_edl()["json"]))


def _tl(edl):
    from timeline import Timeline
    return Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                    edl.get("speed") or [])


def _user_music(edl):
    """Every sounding music item on the timeline, the user's own first.

    #2330 (p6534): a track fetched from a link carried no user provenance,
    so analyze_music/plan_to_music answered "no music item the user
    supplied" while the song was playing in the edit. Whatever music is in
    the film is the music to read; provenance only orders the choice."""
    items = [m for m in edl.get("music") or [] if isinstance(m, dict)
             and not m.get("mute")]
    rank = {p: i for i, p in enumerate(USER_PROVENANCE)}
    return sorted(items, key=lambda m: rank.get(str(m.get("provenance")
                                                    or "legacy"), 99))


def _asset_number(ref):
    digits = "".join(c for c in str(ref) if c.isdigit())
    return int(digits) if digits and len(digits) == len(str(ref).strip()
                                                       .lstrip("#")) else None


def find_music(ctx, edl, music_id=None):
    """(items, note): the music items ``music_id`` names, matched by item
    id, storage key or asset id; with no music_id, every sounding item.
    A music_id that names an uploaded audio file that is not on the
    timeline comes back as a synthetic item {storage_key, id: None,
    unplaced: True} so the caller can read or place it."""
    items = _user_music(edl)
    if not music_id:
        return items, ""
    ref = str(music_id).strip()
    hit = [m for m in items if ref in (str(m.get("id")),
                                       str(m.get("storage_key")),
                                       str(m.get("asset_key")))]
    if hit:
        return hit, ""
    try:
        import agent_tools
        rows = ctx.db.run(lambda conn: agent_tools._music_assets(
            conn, ctx.project_id)) or []
    except Exception:  # noqa: BLE001 - no asset table here
        rows = []
    num = _asset_number(ref)
    for row in rows:
        if ref == str(row.get("storage_key")) or (num is not None and
                                                  num == row.get("id")):
            placed = [m for m in items if m.get("storage_key") ==
                      row["storage_key"]]
            if placed:
                return placed, ""
            return [{"id": None, "storage_key": row["storage_key"],
                     "unplaced": True}], ""
    if items:
        return items[:1], (f"NOTE: no music item or upload is named "
                           f"'{ref}'; used '{items[0].get('id')}', the music "
                           "in the edit.")
    return [], ""


def _no_track():
    return ("There is no music in this edit to read yet. Place a track that "
            "fits the film (add_library_music: Valmera may choose it, and the "
            "customer decides whether to keep it; or the user's own upload) "
            "and call this again. Without music the clock is the SPEECH: "
            "suggest_devices and the punctuation verbs bind to the prosody "
            "grid (stresses, phrase ends, pauses).")


def _music_asset(ctx, item):
    import agent_tools
    asset, err = agent_tools._resolve_media_asset(
        ctx, item.get("storage_key") or item.get("asset_key"),
        ("music", "audio", "video_clip"))
    if err:
        raise ValueError(err)
    path = agent_tools._asset_local_path(ctx, asset)
    return asset, path


def _fmt_t(t):
    return f"{t:.2f}s"


def structure_map(rmap, item=None, program_s=None, max_lines=14):
    """The one-screen text of a RhythmMap (media clock), with program
    positions when the music item says where the track plays."""
    def prog(t):
        if not item:
            return ""
        try:
            p = float(item.get("start") or 0.0) + t - float(
                item.get("offset_s") or 0.0)
        except (TypeError, ValueError):
            return ""
        if p < 0 or (program_s and p > program_s):
            return " (not in the program)"
        return f" (program {p:.2f}s)"
    from collections import Counter
    on = Counter(o["cls"] for o in rmap.get("onsets") or [])
    lines = [
        f"tempo {rmap.get('bpm') or '—'} BPM, confidence "
        f"{rmap.get('confidence', 0):.2f} (bar phase "
        f"{rmap.get('downbeat_confidence', 0):.2f}); "
        f"{len(rmap.get('beats') or [])} beats, "
        f"{len(rmap.get('downbeats') or [])} bars",
        "onsets: " + ", ".join(f"{k} {v}" for k, v in on.most_common()) +
        f"; 808 notes {len(rmap.get('808') or [])}",
    ]
    secs = rmap.get("sections") or []
    if secs:
        lines.append("sections: " + "; ".join(
            f"{s['label']} {s['t0']:.1f}-{s['t1']:.1f}s" for s in secs[:10]))
    for d in (rmap.get("drops") or [])[:6]:
        lines.append(f"DROP at {_fmt_t(d)}{prog(d)}")
    for g in (rmap.get("gaps") or [])[:6]:
        lines.append(f"gap {g['t0']:.2f}-{g['t1']:.2f}s{prog(g['t0'])}")
    for o in (rmap.get("openings") or [])[:4]:
        lines.append(f"filter opens at {_fmt_t(o)}{prog(o)}")
    if rmap.get("confidence", 0) < 0.35:
        lines.append("LOW CONFIDENCE: use the onsets only; do not cut to a "
                     "beat grid on this track")
    return "\n- ".join([""] + lines[:max_lines]).strip("\n")


# A main video whose sound carries more words than this per second is
# speech; its pulse is not a song's (a measured density, never words read).
SPEECH_WORDS_PER_S = 1.0


def main_song_map(ctx):
    """(rmap, sound_asset) of the MAIN video's own sound, or (None, None).

    p6952 (#3647, 27 Dec): the customer uploaded an 84 s song edit and asked
    for the shot changes on the verse changes. analyze_music read only a
    placed or uploaded track and answered "There is no music in this edit",
    so nothing measured the song the customer meant. The song inside the
    upload is read like any track (the proxy's sound, cached by its bytes)."""
    if not getattr(ctx, "has_main_video", False):
        return None, None
    cached = (getattr(ctx, "_w2_rhythm", None) or {}).get("__main__")
    if cached:
        return cached
    import agent_tools
    try:
        asset = ctx.db.run(agent_tools.dbx.latest_asset, ctx.project_id,
                           "proxy")
        path = ctx.proxy_path()
    except Exception:  # noqa: BLE001 - no proxy: nothing to read
        return None, None
    if not asset or not path:
        return None, None
    import rhythm
    sha = asset.get("sha256") or ("proxy:" + str(asset.get("storage_key")))
    rmap = rhythm.map_for(path, sha, getattr(ctx, "duration", None),
                          ref={"storage_key": asset.get("storage_key"),
                               "sha256": asset.get("sha256"),
                               "music_id": "__main__"})
    ctx._w2_rhythm = getattr(ctx, "_w2_rhythm", {})
    ctx._w2_rhythm["__main__"] = (rmap, asset)
    return rmap, asset


def _speech_density(ctx):
    words = (getattr(ctx, "index", None) or {}).get("words") or []
    dur = float(getattr(ctx, "duration", 0) or 0)
    return len(words) / dur if dur > 0 else 0.0


def section_changes(rmap):
    """Source seconds where one section of the song gives way to the next."""
    return [round(float(s["t0"]), 3) for s in (rmap.get("sections") or [])[1:]]


def _main_song_text(ctx, edl, rmap):
    tl = _tl(edl)
    lines = []
    for s in (rmap.get("sections") or [])[:16]:
        p = tl.src_to_out(float(s["t0"]))
        at = f" (program {p:.2f}s)" if p is not None else " (cut out)"
        lines.append(f"{s['label']} from {float(s['t0']):.2f}s{at}")
    changes = section_changes(rmap)
    bpm = rmap.get("bpm")
    head = ("The song is the main video's OWN sound (no separate track is "
            "placed). Its structure, in upload seconds:\n- tempo " +
            (f"{bpm:.1f} BPM, confidence {rmap.get('confidence', 0):.2f}"
             if bpm else "not measured") + "\n- sections: " +
            ("; ".join(lines) if lines else "one section only"))
    if not changes:
        return head + ("\nNo section change was measured in the song; the "
                       "energy lines below are the strongest moments.")
    return (head + "\n- SECTION CHANGES (upload seconds): " +
            ", ".join(f"{t:.2f}s" for t in changes) +
            "\nbeat_align_cuts(source='sections') lands the upload's own "
            "shot changes on these section changes in ONE call, the song "
            "playing on unbroken; at_s=[...] names the section changes to "
            "use (upload seconds from this list) when only some are wanted.")


def analyze_music(ctx, music_id=None):
    """READ: the structure of the user's track."""
    edl = _latest(ctx)
    items, note = find_music(ctx, edl, music_id)
    if not items:
        if _speech_density(ctx) < SPEECH_WORDS_PER_S:
            try:
                rmap, _a = main_song_map(ctx)
            except Exception as e:  # noqa: BLE001
                return (f"The upload's own sound could not be read for its "
                        f"song ({str(e)[:160]}). " + _no_track())
            if rmap and (rmap.get("beats") or rmap.get("sections")):
                return _main_song_text(ctx, edl, rmap)
        return _no_track()
    item = items[0]
    try:
        asset, path = _music_asset(ctx, item)
    except Exception as e:  # noqa: BLE001
        return f"Music analysis could not read the track ({str(e)[:160]})."
    import rhythm
    try:
        rmap = rhythm.map_for(path, asset.get("sha256"),
                              asset.get("duration_s"),
                              ref={"storage_key": asset.get("storage_key"),
                                   "sha256": asset.get("sha256"),
                                   "music_id": item.get("id")})
    except Exception as e:  # noqa: BLE001
        return f"Music analysis failed ({str(e)[:160]})."
    ctx._w2_rhythm = getattr(ctx, "_w2_rhythm", {})
    ctx._w2_rhythm[item.get("id")] = rmap
    prog = float(_tl(edl).out_duration or 0.0)
    if item.get("unplaced"):
        return ("Structure of the uploaded track " + str(item["storage_key"]) +
                " (not on the timeline yet; track seconds):\n" +
                structure_map(rmap, None, prog) +
                "\nplan_to_music(music_id='" + str(item["storage_key"]) +
                "') places it under the film and cuts to it in one call.")
    used = (f"Used: '{item.get('id')}' ({item.get('storage_key')}, "
            f"{item.get('provenance') or 'placed'}). ")
    return ((note + "\n" if note else "") + used +
            "Structure of the track '" + str(item.get("id")) +
            "' (track seconds; program positions in brackets):\n" +
            structure_map(rmap, item, prog) +
            "\nCut on the kick one frame early (plan_to_music does it); land "
            "the payoff on a DROP; a gap before it is the held breath.")


def _source_audio(ctx, a, b, sr=16000):
    """Mono samples of the main video's source sound over [a, b]."""
    import cut_audio
    src = None
    hook = getattr(ctx, "cut_sound_source", None)
    if callable(hook):
        try:
            src = hook()
        except Exception:  # noqa: BLE001
            src = None
    if not src:
        try:
            src = ctx.proxy_path()
        except Exception:  # noqa: BLE001
            src = None
    if not src:
        return None
    got = cut_audio.fetch(src, [(max(0.0, a), b)], timeout=30.0)
    if not got:
        return None
    (w0, _w1), y = next(iter(got.items()))
    return w0, y


def _program_words(ctx, edl, s, e):
    import device_planner
    pw = device_planner.program_words(edl, getattr(ctx, "index", None) or {},
                                      _tl(edl))
    return [w for w in pw if s - 1e-3 <= w["t0"] < e]


def get_syllables(ctx, start, end):
    """READ: syllable onsets (program seconds) of the words said in
    [start, end]."""
    edl = _latest(ctx)
    try:
        s, e = float(start), float(end)
    except (TypeError, ValueError):
        return "REJECTED: start and end are program seconds."
    if e - s > 30.0:
        return "REJECTED: ask for a window of at most 30 s."
    ws = _program_words(ctx, edl, s, e)
    if not ws:
        return f"Nothing is said between {s:g}s and {e:g}s."
    a = min(w["s0"] for w in ws) - 0.2
    b = max(w["s1"] for w in ws) + 0.2
    got = _source_audio(ctx, a, b)
    import syllables
    rows = []
    for w in ws:
        if got is not None:
            w0, y = got
            syl = syllables.word_syllables(y, 16000, w["s0"] - w0,
                                           w["s1"] - w0, w["w"])
            shift = w["t0"] - (w["s0"] - w0)
        else:
            syl = syllables._even(syllables.split_word(w["w"]), w["s0"],
                                  w["s1"])
            shift = w["t0"] - w["s0"]
        rows.append(f"{w['w']}: " + " / ".join(
            f"{x['text']}@{x['t0'] + shift:.2f}" for x in syl))
    head = ("Syllables (program seconds; split by hyphenation, timed on the "
            "sound" + ("" if got is not None else
                       " — NO sound readable here: spaced evenly") + "; BETA: "
            "about two in three onsets land within 2 frames, so proof the "
            "landing on a preview before building on it):\n")
    return head + "\n".join(rows[:60])


# The longest program window check_speech reads in one call (a whole short).
CHECK_SPEECH_MAX_S = 60.0


def _kept_pieces(tl, s, e):
    """[(p0, p1, a, b, f)]: the kept footage under program [s, e] — its
    program span, its source span and rate — one row per kept piece, so a
    window across a cut reads each side's own sound."""
    out = []
    for pcs, off in zip(tl.pieces, tl.offsets):
        acc = float(off)
        for ps, pe, f in pcs:
            plen = (pe - ps) / f
            p0, p1 = max(s, acc), min(e, acc + plen)
            if p1 - p0 > 0.02:
                out.append((p0, p1, ps + (p0 - acc) * f,
                            ps + (p1 - acc) * f, f))
            acc += plen
    return out


def _listen_sources(ctx):
    src = None
    hook = getattr(ctx, "cut_sound_source", None)
    if callable(hook):
        try:
            src = hook()
        except Exception:  # noqa: BLE001
            src = None
    if not src:
        try:
            src = ctx.proxy_path()
        except Exception:  # noqa: BLE001
            src = None
    return src


def check_speech(ctx, start=None, end=None):
    """READ: deterministic listening over [start, end] (program s). Each
    kept span under the window is read on its own source sound and reported
    on the PROGRAM clock (Oct 22 Kamath run: a window across a cut read the
    whole source range between its ends, cut-away words and fillers
    included, on a clock that ran off after the first cut). Without a
    window it reads the whole short (its first 60 s): three calls with no
    window were refused 'missing 2 required positional arguments' in the
    JRE #2054 part 2 run."""
    edl = _latest(ctx)
    if start is None and end is None:
        start, end = 0.0, min(CHECK_SPEECH_MAX_S, _tl(edl).out_duration)
    elif start is None:
        start = max(0.0, float(end) - CHECK_SPEECH_MAX_S)
    elif end is None:
        end = min(float(start) + CHECK_SPEECH_MAX_S, _tl(edl).out_duration)
    try:
        s, e = float(start), float(end)
    except (TypeError, ValueError):
        return "REJECTED: start and end are program seconds."
    if e <= s:
        return "REJECTED: end must be after start (program seconds)."
    if e - s > CHECK_SPEECH_MAX_S:
        return (f"REJECTED: ask for a window of at most "
                f"{CHECK_SPEECH_MAX_S:g} s (a whole short fits).")
    tl = _tl(edl)
    pieces = _kept_pieces(tl, s, e)
    if not pieces:
        return ("No main footage plays in that window (a spliced insert or "
                "past the end): there is no speech of the source to check.")
    src = _listen_sources(ctx)
    import cut_audio
    windows = [(max(0.0, a - 0.05), b + 0.05) for _p0, _p1, a, b, _f in pieces]
    got = cut_audio.fetch(src, windows, timeout=30.0) if src else {}
    if not got:
        return ("The source sound cannot be read on this lane; nothing was "
                "guessed. Try again after the preview renders.")
    import audio_checks
    words = [w for w in (getattr(ctx, "index", None) or {}).get("words") or []
             if isinstance(w, dict) and "t0" in w]
    heard, extra, floors, clipped, clicks, unread = [], [], [], 0.0, [], []
    for (p0, p1, a, b, f), win in zip(pieces, windows):
        y = got.get(win)
        if y is None:
            unread.append(f"{p0:.2f}-{p1:.2f}s")
            continue
        rep = audio_checks.listen(y, 16000, words, a, b, clock_offset=win[0])

        def prog(t, _p0=p0, _a=a, _f=f):
            return _p0 + (float(t) - _a) / _f
        floors.append(rep["floor_db"])
        heard += [f"{r['w']}@{max(p0, prog(r['t0'])):.2f}"
                  + ("" if r["audible"] else " (inaudible)")
                  for r in rep["words"]]
        extra += [f"UNTRANSCRIBED sound {max(p0, prog(u['t0'])):.2f}-"
                  f"{min(p1, prog(u['t1'])):.2f}s ({u['db']} dBFS): "
                  f"{u['guess']}" for u in rep["unexplained"]]
        clipped += float(rep["clipped_s"] or 0.0)
        clicks += [prog(c) for c in rep["clicks"]]
    cuts = [round(p1, 2) for _p0, p1, *_r in pieces[:-1]]
    lines = [f"Measured sound over program {s:.2f}-{e:.2f}s (floor "
             f"{min(floors) if floors else '?'} dBFS"
             + (f"; {len(pieces)} kept spans, cut at "
                + ", ".join(f"{c:g}s" for c in cuts[:8]) if cuts else "")
             + "; program seconds):"]
    lines.append("transcript words: " + (", ".join(heard) or "none"))
    lines += extra
    if clipped > 0:
        lines.append(f"CLIPPING: {clipped:.3f}s of full-scale samples")
    if clicks:
        lines.append("CLICKS at " + ", ".join(f"{c:.2f}s" for c in clicks[:8]))
    if unread:
        lines.append("NOT READ (the source sound did not decode): "
                     + ", ".join(unread))
    edge_lines = _cut_edge_lines(ctx, edl, pieces, words, src)
    if len(lines) == 2:
        lines.append("no untranscribed sound, clipping or clicks")
    return "\n".join(lines + edge_lines + _repeat_lines(edl, pieces, words))


def _repeat_lines(edl, pieces, words):
    """Words heard twice in a row under the window (audit.repeated_phrases,
    the verification's repeated_phrase / speaker_stutter rule), each with
    the source cut that drops the first saying. Earnings run (w1023): 4563
    v21 kept 'you don't you don't' and a cut made 'to be | To to be'; no
    tool named either."""
    import audit
    keep = [[float(a), float(b)] for a, b in (edl or {}).get("keep") or []]
    try:
        hits = audit.repeated_phrases(keep, words, audit.ducked_spans(edl))
    except Exception:  # noqa: BLE001 — a diagnostic never fails the read
        return []
    out = []
    for h in hits:
        t = float(h["first"][0])
        hit = next(((p0 + (t - a) / f) for p0, _p1, a, b, f in pieces
                    if a - 0.05 <= t <= b + 0.05), None)
        if hit is None:
            continue
        if h["across_join"]:
            fix = (f"the cut repeats it: end the kept span before "
                   f"{h['first'][0]:g} or start the next after "
                   f"{h['second'][1]:g}")
        else:
            fix = (f"cut source {h['cut'][0]:g}-{h['cut'][1]:g} to drop the "
                   "first saying" + (" (a single doubled word: only where a "
                                     "quiet gap allows a clean cut)"
                                     if h["n"] == 1 else ""))
        out.append(f"REPEATED WORDS: \"{h['text']}\" at {max(0.0, hit):.2f}s "
                   f"-> {fix}")
    return out


def _cut_edge_lines(ctx, edl, pieces, words, src):
    """The keep's cut edges under the window, judged by the one sound-based
    rule the keep tools, the render's MID-WORD AUDIT and critique_short use
    (audit.edge_verdicts): a cut the transcript puts inside a word is named
    only when the source still sounds there, with the edge to move it to.
    Before, check_speech said nothing about edges while the other three
    gave three different answers (ASR word edges run 0.05-0.25 s off the
    sound; Diamandis 4416-4425, Gates 4364/4383)."""
    import audit
    import cut_audio
    keep = [[float(a), float(b)] for a, b in (edl or {}).get("keep") or []]
    if not keep or not words or not src:
        return []
    duration = getattr(ctx, "duration", None)
    srcs = [round(a, 2) for _p0, _p1, a, _b, _f in pieces] + \
        [round(b, 2) for _p0, _p1, _a, b, _f in pieces]
    hits = [h for h in audit.midword_boundaries(keep, words, duration,
                                                audit.ducked_spans(edl))
            if round(float(h["boundary"]), 2) in srcs]
    edges = sum(1 for i, side, b in cut_audio.cut_edges(keep, duration)
                if round(b, 2) in srcs)
    if not edges:
        return []
    if not hits:
        return [f"CUT EDGES: {edges} cut edge{'s' if edges != 1 else ''} "
                "here, none inside a transcript word"]
    try:
        level = cut_audio.source_levels(src, [h["boundary"] for h in hits],
                                        duration, timeout=20.0)
    except Exception:  # noqa: BLE001
        level = None
    if level is None:
        return ["CUT EDGES: " + ", ".join(
            f"{h['kind']} {h['boundary']:g} inside '{h['word']}'"
            for h in hits) + " (transcript only: the sound at the cut was "
            "not read)"]
    try:
        fps = float(((getattr(ctx, "index", None) or {}).get("video") or {})
                    .get("fps") or 30.0)
    except (TypeError, ValueError):
        fps = 30.0
    verdicts = audit.edge_verdicts(hits, level, 1.0 / max(fps, 1.0), keep,
                                   words)
    bad = [v for v in verdicts if v["loud"]]
    out = []
    for v in bad:
        out.append(
            f"CUT INSIDE A SOUNDING WORD: {v['kind']} {v['boundary']:g} in "
            f"'{v['word']}' ({v['db']:.0f} dB at the cut)"
            + (f" -> move it to {v['safe']:g} (the sound-safe edge)"
               if v.get("safe") is not None else
               " -> no quiet point within reach: cut at a breath or "
               "sentence end"))
    quiet = len(verdicts) - len(bad)
    out.append(f"CUT EDGES: {edges} here; {quiet} the transcript puts in a "
               "word sit in quiet sound (its word timing is off: clean)"
               if quiet else f"CUT EDGES: {edges} here")
    return out


def align_lyrics(ctx, lyrics, music_id=None):
    """READ: the user's lyrics on the singer's timing."""
    edl = _latest(ctx)
    items = _user_music(edl)
    if music_id:
        items = [m for m in items if m.get("id") == music_id]
    if not items:
        return _no_track()
    item = items[0]
    try:
        asset, _path = _music_asset(ctx, item)
    except Exception as e:  # noqa: BLE001
        return f"Could not read the track ({str(e)[:160]})."
    words = ((asset.get("meta") or {}).get("vocal_words") or
             (asset.get("meta") or {}).get("words"))
    if not words:
        return ("The track's vocal has not been transcribed yet: run "
                "separate_music on it (the vocal stem is transcribed on the "
                "batch lane), then align_lyrics again. Nothing was guessed.")
    import lyrics_align
    rows = lyrics_align.align(lyrics, words)
    est = sum(1 for r in rows if r["estimated"])
    out = [f"{r['w']}@{r['t0']:.2f}" + ("~" if r["estimated"] else "")
           for r in rows]
    return (f"Lyrics aligned to the vocal ({len(rows) - est} matched, {est} "
            "interpolated ~; track seconds):\n" + " ".join(out[:200]))


TOOL_SPECS = {
    "analyze_music": (
        analyze_music,
        "READ: the structure of the edit's track — tempo, beats, bars, "
        "sections, drops, gaps, kicks/snares/hats, 808s, filter openings — "
        "with program positions. With no track placed, a main video whose own "
        "sound is a song (a song edit, a music video) is read itself, with "
        "its SECTION CHANGES (verse/chorus/drop lines) in upload seconds; "
        "otherwise it says there is no music (the speech prosody grid is "
        "the clock meanwhile).",
        {"music_id": {"type": "string"}}),
    "get_syllables": (
        get_syllables,
        "READ: syllable onsets of the words said in a program window, for "
        "syllable-timed type ('try / ing.') and cuts.",
        {"start": {"type": "number"}, "end": {"type": "number"}}),
    "check_speech": (
        check_speech,
        "READ: deterministic listening over a program window (up to 60 s: "
        "a whole short) — audible transcript words, untranscribed sound (an "
        "'um', a cut word's tail, a breath), clipping, clicks, all on the "
        "program clock; a window across cuts reads each kept span's own "
        "sound, and a cut inside a word that still sounds is named with "
        "the sound-safe edge to move it to (the edge keep_segments, the "
        "render's MID-WORD AUDIT and critique_short name). Measured, never "
        "guessed; use it before and after a cut. Omit start/end to read the "
        "whole short.",
        {"start": {"type": "number"}, "end": {"type": "number"}}),
    "align_lyrics": (
        align_lyrics,
        "READ: the user's lyrics text aligned to the singer's timing on "
        "their track (after separate_music).",
        {"lyrics": {"type": "string"}, "music_id": {"type": "string"}}),
}
REQUIRED_ARGS = {"get_syllables": ["start", "end"],
                 "check_speech": ["start", "end"],
                 "align_lyrics": ["lyrics"]}
WRITE_TOOLS = set()
COMPACT = {
    "analyze_music": "READ: the user's track's tempo/bars/sections/drops/"
                     "gaps/onsets with program positions; refuses without "
                     "a user track.",
    "get_syllables": "READ: syllable onsets of the words in a program "
                     "window.",
    "check_speech": "READ: measured listening over a window: audible words, "
                    "untranscribed sound (um, cut-word tails), clipping, "
                    "clicks.",
    "align_lyrics": "READ: user lyrics aligned to the vocal timing.",
}


# ── Shot changes onto the song's section changes (p6952, #3647, #3373) ──
#
# The song is the upload's own sound, so a cut that trims footage also cuts
# the song (it jumps). The song is therefore lifted onto its own track (the
# upload's sound, playing unbroken from the first kept second), the upload's
# sound under the picture is silenced, and the PICTURE between two chosen
# shot changes plays a little faster or slower, so each chosen shot change
# lands exactly on its section change. No footage is dropped or repeated.

LAND_MIN_SLOT_S = 0.6       # a section change closer than this to the next is merged
PARTIAL_FACTOR = 0.02       # smallest visible-free speed step a span takes


def _kept_len(keep, a, b):
    return sum(max(0.0, min(e, b) - max(s, a)) for s, e in keep)


def _match_shots(targets, shots, keep, s0, s_end):
    """Shot change (source s) for each target (source s), strictly
    increasing, minimising the squared log speed of every slot weighted by
    its length (dynamic programming over the measured shot changes)."""
    import math
    n, m = len(targets), len(shots)
    if not n or not m:
        return []
    INF = float("inf")

    def cost(c0, c1, t0, t1):
        foot = _kept_len(keep, c0, c1)
        if foot <= 0.05 or t1 - t0 <= 0.05:
            return INF
        r = foot / (t1 - t0)
        return (t1 - t0) * math.log(r) ** 2

    # best[k][j]: cost of assigning targets[0..k] with targets[k] -> shots[j]
    best = [[INF] * m for _ in range(n)]
    back = [[-1] * m for _ in range(n)]
    for j in range(m):
        best[0][j] = cost(s0, shots[j], s0, targets[0])
    for k in range(1, n):
        for j in range(k, m):
            for i in range(k - 1, j):
                if best[k - 1][i] == INF:
                    continue
                c = best[k - 1][i] + cost(shots[i], shots[j],
                                          targets[k - 1], targets[k])
                if c < best[k][j]:
                    best[k][j], back[k][j] = c, i
    k = min(n, m) - 1
    # with fewer shot changes than targets, the latest targets go unmatched
    targets = targets[:k + 1]
    tail = [best[k][j] + cost(shots[j], s_end, targets[k], s_end)
            if best[k][j] < INF else INF for j in range(m)]
    j = min(range(m), key=lambda x: tail[x])
    if tail[j] == INF:
        return []
    out = []
    for kk in range(k, -1, -1):
        out.append((targets[kk], shots[j]))
        j = back[kk][j]
    return out[::-1]


def _slot_spans(keep, c0, c1, t0, t1, sid):
    """Speed spans over source [c0, c1] so its kept footage plays in exactly
    t1 - t0 program seconds."""
    foot = _kept_len(keep, c0, c1)
    want = t1 - t0
    if abs(foot - want) < 0.004:
        return []
    r = foot / want
    if abs(r - 1.0) >= PARTIAL_FACTOR:
        return [{"id": sid, "start": round(c0, 3), "end": round(c1, 3),
                 "factor": round(r, 3)}]
    # a change too small for a whole-slot factor: part of the slot takes the
    # smallest step, the rest plays at its own speed
    f = 1.0 + PARTIAL_FACTOR if r > 1 else 1.0 - PARTIAL_FACTOR
    x = (foot - want) / (1.0 - 1.0 / f)
    if x < 0.2 or x > c1 - c0:
        return [{"id": sid, "start": round(c0, 3), "end": round(c1, 3),
                 "factor": round(r, 3)}] if abs(r - 1) >= 0.01 else []
    return [{"id": sid, "start": round(c0, 3), "end": round(c0 + x, 3),
             "factor": f}]


def land_shots_on_sections(ctx, at_s=None):
    """Land the upload's own shot changes on the song's section changes, the
    song playing unbroken (see the block comment above)."""
    import agent_tools
    from timeline import Timeline
    edl = _latest(ctx)
    keep = [[float(a), float(b)] for a, b in (edl.get("keep") or [])]
    if not keep:
        return ("NO CHANGE: this program has no footage of an upload to "
                "re-time. Do NOT tell the user the shots were moved.")
    s0, s_end = keep[0][0], keep[-1][1]
    if at_s:
        try:
            targets = sorted({round(float(t), 3) for t in at_s})
        except (TypeError, ValueError):
            return ("REJECTED: at_s is a list of upload seconds, the section "
                    "changes analyze_music lists.")
        src = "the section changes you named"
    else:
        placed = _user_music(edl)
        rmap = None
        if placed:
            try:
                asset, path = _music_asset(ctx, placed[0])
                import rhythm
                rmap = rhythm.map_for(path, asset.get("sha256"),
                                      asset.get("duration_s"))
            except Exception:  # noqa: BLE001
                rmap = None
            if rmap is not None:
                off = float(placed[0].get("offset_s") or 0.0)
                st = float(placed[0].get("start") or 0.0)
                # a placed track: its section changes on the program clock,
                # in upload seconds through the current cut
                tl0 = _tl(edl)
                targets = [tl0.out_to_src(st + t - off)
                           for t in section_changes(rmap)]
                targets = [t for t in targets if t is not None]
        if rmap is None:
            rmap, _a = main_song_map(ctx)
            targets = section_changes(rmap or {})
        src = "the song's measured section changes"
    targets = [t for t in targets if s0 + LAND_MIN_SLOT_S < t
               < s_end - LAND_MIN_SLOT_S]
    merged = []
    for t in targets:
        if not merged or t - merged[-1] >= LAND_MIN_SLOT_S:
            merged.append(t)
    targets = merged
    if not targets:
        return ("NO CHANGE: no section change was measured inside the kept "
                "footage (analyze_music shows the song's sections). Tell the "
                "user which sections were found; pass at_s=[...] with the "
                "upload seconds of the changes they mean.")
    shots = sorted({round(float(q.get("start") or 0.0), 3)
                    for q in (ctx.index or {}).get("shots") or []
                    if isinstance(q, dict)})
    shots = [c for c in shots if s0 + 0.2 < c < s_end - 0.2]
    pairs = _match_shots(targets, shots, keep, s0, s_end)
    if not pairs:
        return ("NO CHANGE: the upload has no measured shot change inside "
                "the kept footage, so there is no shot change to move. Tell "
                "the user plainly.")
    # 1. the song on its own track: the upload's sound, unbroken from s0
    song_note = ""
    have = [m for m in (edl.get("music") or [])
            if (m.get("purpose") or "").startswith("the upload's own song")]
    placed_other = [m for m in _user_music(edl) if m not in have]
    music = list(edl.get("music") or [])
    prog_len = s_end - s0
    if not placed_other:
        try:
            proxy = ctx.db.run(agent_tools.dbx.latest_asset, ctx.project_id,
                               "proxy")
            got, _note, err = agent_tools._audio_from_clip(ctx, proxy)
        except Exception as e:  # noqa: BLE001
            got, err = None, f"could not read the upload's sound ({e})"
        if err or not got:
            return (f"The upload's song could not be lifted onto its own "
                    f"track ({str(err)[:160]}), so the shots were not "
                    "moved. Do NOT tell the user they were.")
        music = [m for m in music if m not in have]
        item = {"id": agent_tools._next_item_id(music, "mus"),
                "storage_key": got["storage_key"], "start": 0.0,
                "end": round(prog_len, 3), "gain_db": 0.0, "duck": False,
                "offset_s": round(s0, 3), "loop": False,
                "purpose": "the upload's own song, playing unbroken under "
                           "the re-timed shots",
                "provenance": "user_upload"}
        import music_gate
        music_gate.grant(ctx, got["storage_key"], "user_upload")
        music.append(item)
        song_note = ("The song plays from its own track, unbroken from "
                     f"{s0:.2f}s of the upload; the upload's sound under the "
                     "picture is silenced so it never doubles. ")
        vol = [dict(v) for v in (edl.get("volume") or [])
               if float(v.get("end", 0)) <= s0
               or float(v.get("start", 0)) >= s_end]
        vol.append({"start": round(s0, 3), "end": round(s_end, 3),
                    "gain_db": agent_tools.GAIN_MIN_DB})
        edl["volume"] = sorted(vol, key=lambda v: float(v["start"]))
    edl["music"] = music
    # 2. the upload's own footage spliced in by a first cut is re-laid here
    main_keys = set()
    for kind in ("original", "proxy"):
        try:
            a = ctx.db.run(agent_tools.dbx.latest_asset, ctx.project_id, kind)
            if a and a.get("storage_key"):
                main_keys.add(a["storage_key"])
        except Exception:  # noqa: BLE001
            pass
    ins = edl.get("inserts") or []
    own = [i for i in ins if i.get("asset_key") in main_keys]
    edl["inserts"] = [i for i in ins if i not in own]
    # 3. the picture between chosen shot changes takes the slot's length
    speeds = [dict(sp) for sp in (edl.get("speed") or [])
              if float(sp["end"]) <= s0 or float(sp["start"]) >= s_end]
    replaced = len(edl.get("speed") or []) - len(speeds)
    cs = [s0] + [c for _t, c in pairs] + [s_end]
    ts = [s0] + [t for t, _c in pairs] + [s_end]
    for k in range(len(cs) - 1):
        speeds += _slot_spans(keep, cs[k], cs[k + 1], ts[k] - s0,
                              ts[k + 1] - s0, f"sec{k}")
    edl["speed"] = sorted(speeds, key=lambda sp: float(sp["start"]))
    old_tl = _tl(_latest(ctx))
    new_tl = Timeline(keep, edl["inserts"], edl["speed"])
    notes = agent_tools._remap_program_items(edl, old_tl, new_tl)
    desc = (f"shot changes landed on {len(pairs)} section change"
            f"{'' if len(pairs) == 1 else 's'} ({src})")
    res = ctx.write_edl(edl, desc)
    if not (isinstance(res, str) and res.startswith("EDL v")):
        return res
    rows, worst = [], 1.0
    for t, c in pairs:
        p = new_tl.src_to_out(c)
        rows.append(f"shot change at {c:.2f}s -> {p:.2f}s (section change "
                    f"{t - s0:.2f}s)")
    for sp in edl["speed"]:
        if s0 <= float(sp["start"]) < s_end:
            worst = max(worst, sp["factor"], 1.0 / sp["factor"])
    out = (res + "\n" + song_note +
           f"Landed {len(pairs)} of the upload's shot changes on {src} "
           "(program seconds = song seconds): " + "; ".join(rows) +
           f". The picture between them plays at most {abs(worst - 1) * 100:.0f}% "
           "faster or slower; no footage was dropped or repeated.")
    if len(pairs) < len(targets):
        out += (f" {len(targets) - len(pairs)} section change(s) had no shot "
                "change left to land on.")
    if own:
        out += (f" {len(own)} spliced piece(s) of the upload's own footage "
                "were folded back into the re-timed picture.")
    if notes:
        out += "\n" + "\n".join(str(n) for n in notes)
    if replaced:
        out += f" {replaced} earlier speed setting(s) in this stretch were replaced."
    return (out + " Name these times in the reply.")

"""Real voices cut in (lane VO2, 14 Nov 2026): the narrator stops and the person the film is about speaks.

Why. All four critic reels cut in a real voice (judge/metromedia/TEARDOWN.md, W2): Musk's own interview for 25 s of
one film, a podcast host's line in a quote card, broadcast sound over the title goal. Palmer Luckey's opens on his own
voice for 11.7 s. Our narrated films were the narrator only.

How, inside one footage run (run.find, after the sources are open and the person's face is known):
  pick      a model reads the transcripts of the sources that show a named person (interviews, speeches, news) with
            the film's lines and chooses up to MOST sentences the person says in their own voice that belong right
            after a line; it copies the words from the transcript                                       (gpt-6-sol)
  hear      the stretch around the choice is heard again on the Mac's listener with word times (faster-whisper),
            and the chosen words are found in it by string alignment: the cut starts and ends on word edges
  face      frames inside the stretch must show the person (SFace against the photographs the picture check
            passed): a host, a reporter or an interviewer speaking is never cut in as the person
  cut       the picture from the source's best stream (cut.grab, reframed by cut.finish) and the sound from the same
            seconds of the scanning copy, 48 kHz mono, so lips and voice stay together
The record: {after, person, said, words [{w, start, end}] relative to the clip, seconds, file (picture), wav (sound),
source {url, title, channel}, time_range}. narrate.py's `splice` puts the sound into the narration after its line,
and the film pins the picture over those seconds.

Rights: the footage switch (switch.py) governs voices as it governs pictures.
"""
import difflib
import json
import os
import subprocess
import time

from . import ask, cut, fetch, identity

MOST = 2                  # cut-ins a film may carry (the critic reels: one to three)
MIN_S, MAX_S = 1.8, 9.5   # a cut-in's length
FACE_FRAMES = 3           # frames checked inside the stretch; two must show the person
PAD_IN, PAD_OUT = 0.06, 0.14

# repair=True (a workflow opts in; the product's defaults above are unchanged). Every step that refused a chosen voice
# repairs it instead (stories round 1, 19 Nov: Jobs's own Macworld 1997 words were refused twice, once for 11.6 s
# against a 9.5 s ceiling the references break, once because 1984 and 2010 photographs did not match 1997 stage frames):
#   length  a choice longer than the band is trimmed on word edges to its best span (sentence edges first, best_span);
#           the ceiling is the references' (Luckey 11.7 s), up to Musk's 25 s when the film's line is the person's own
#           sentence; a choice shorter than the band runs on to its sentence's end
#   face    the person's face is the source's own: frames of this source the look passed for the person are anchors
#           beside the photographs, each anchor compared on its own (several anchors, never one averaged face); a
#           stretch where the person is not matched but plausible (a wide stage, the screen, the crowd, a face near the
#           threshold) is looked at again on more frames, and when still unseen the voice is kept and plays over the
#           source's own frames of the person
#   route   a pick the provider does not answer (a daily cap, a 5xx) is an outage, never a verdict: it is asked again on
#           each route FOOTAGE_VOICE_ROUTES names (none by default: a route the caller's environment cannot reach only
#           adds waits), and when still unanswered it is carried (carry): its sources' scanning copies and transcripts
#           are kept beside the record (voices_pending.json) and a later call asks again (resume, `python -m
#           footage.voice resume <record>`), once more of the cap or a route is there
REPAIR_MAX_S = 12.0       # the references' cut-ins: Palmer Luckey's opening 11.7 s
OWN_MAX_S = 25.0          # a line that is the person's own sentence: Musk's own interview ran 25 s
OWN_SHARE = 0.6           # the line's words found in the person's words: the line is the person's own sentence
PLAUSIBLE = 0.20          # SFace cosine under MATCH but above this: maybe the person (era, light, resolution)
MORE_FRAMES = 6           # frames looked at again inside a stretch where the person was not yet seen
ROUTES = [m.strip() for m in os.environ.get("FOOTAGE_VOICE_ROUTES", "").split(",") if m.strip()]
PENDING = "voices_pending.json"   # an unanswered pick carried to a later call (carry, resume)
SPAN_DEFAULT = "about 2 to 9 seconds spoken"
SPAN_REPAIR = (f"about 2 to {REPAIR_MAX_S:.0f} seconds spoken (up to {OWN_MAX_S:.0f} when the film's line is the person's own "
               f"sentence, which the person then says in their own voice)")

PICK_SYSTEM = """You choose where a short documentary's narrator stops and the real person speaks in their own voice, the way the best story channels cut in a founder's own interview. You get the film's numbered lines, the people the film is about, and timed transcripts of real videos of them (pieces of about 12 seconds, [start-end] text), each with its title and channel.

Choose up to {most} moments where one of these people says, in their own voice, one or two sentences that belong right after one of the film's lines: the line's point said by the person who lived it, or the film's turn in their words. Rules:
- the speaker must be the person, not an interviewer, a host, a reporter or a narrator: judge by the title and channel and by what is said (first person, the person's own story);
- the words stand alone: whole sentences, {span}, no interviewer's question inside;
- they never contradict a line of the film and never just repeat a line;
- "said" is copied exactly, word for word, from one transcript piece (or two neighbouring pieces of the same video).
Answer with one JSON object only: {{"voices":[{{"src": video number, "piece_t0": start seconds of the piece where the words begin, "after": line number, "person": the person's name, "said": the exact words}}]}}, best first, or {{"voices":[]}} when no video has such a moment."""


def _tok(w):
    return "".join(c for c in str(w).lower() if c.isalnum() or c == "'")


def _ask_routes(system, content, budget_s, routes):
    """ask.ask on the engine's own model, then on each next route when the provider does not answer (an outage, never a
    verdict: a daily call cap does not lift on a retry of the same route). (text, usd); raises the last failure, which
    find_voices carries to a later call (carry)."""
    models = [None] + [r for r in routes if r]
    for k, model in enumerate(models):
        try:
            return ask.ask(system, content, "footage_voice_pick", budget_s=budget_s, max_tokens=4000, model=model)
        except Exception:  # noqa: BLE001 the next route, else carried
            if k == len(models) - 1:
                raise
            time.sleep(min(2.0 * (k + 1), 6.0))


def pick(lines, persons, sources, most=MOST, budget_s=120.0, repair=False):
    """([{src, piece_t0, after, person, said}], usd). sources: [{title, channel, transcript}] (index = src).
    repair: the references' span in the prompt, and an unanswered call asked again on any route named (ROUTES)."""
    blocks = []
    for k, s in enumerate(sources):
        tr = [f"[{p['t0']:.0f}-{p['t1']:.0f}] {p['text']}" for p in s.get("transcript") or [] if p.get("text")]
        if tr:
            blocks.append(f"## video {k}: {s.get('title')!r} ({s.get('channel') or 'unknown channel'})\n" + "\n".join(tr))
    if not blocks:
        return [], 0.0
    content = (f"# The film's lines\n" + "\n".join(f"{ln['i']}. {ln.get('say') or ''}" for ln in lines)
               + f"\n\n# The people\n{json.dumps(persons, ensure_ascii=False)}\n\n# Transcripts\n" + "\n\n".join(blocks))
    system = PICK_SYSTEM.format(most=most, span=SPAN_REPAIR if repair else SPAN_DEFAULT)
    if repair:
        text, usd = _ask_routes(system, content, budget_s, ROUTES)
    else:
        text, usd = ask.ask(system, content, "footage_voice_pick", budget_s=budget_s, max_tokens=4000)
    got = (ask.json_obj(text) or {}).get("voices") or []
    out = []
    for g in got:
        try:
            out.append(dict(src=int(g["src"]), piece_t0=float(g["piece_t0"]), after=int(g["after"]), person=str(g["person"]),
                            said=str(g["said"]).strip()))
        except (KeyError, TypeError, ValueError):
            continue
    return [g for g in out if 0 <= g["src"] < len(sources) and g["said"]][: most * 2], usd


_WHISPER = {}
# One hearing at a time on the shared model, on one CPU thread (8 Dec, Walkman: four footage threads shared one
# WhisperModel and ctranslate2's int8 GEMM waited forever in ruy's thread pool, BlockingCounter::Wait, 0% CPU for
# 9 hours). A single-threaded ruy has no cross-thread barrier to lose a wake-up on.
_HEAR = __import__("threading").Lock()


def listener():
    """faster-whisper with word times (large-v3-turbo on the CPU; FOOTAGE_VOICE_ASR names another)."""
    if "m" not in _WHISPER:
        from faster_whisper import WhisperModel
        _WHISPER["m"] = WhisperModel(os.environ.get("FOOTAGE_VOICE_ASR") or "large-v3-turbo", device="cpu", compute_type="int8",
                                     cpu_threads=int(os.environ.get("FOOTAGE_VOICE_THREADS") or 1), num_workers=1)
    return _WHISPER["m"]


def audio(src_path, t0, t1, out_wav, sr=16000):
    r = subprocess.run([fetch.ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{max(t0, 0):.3f}", "-i", src_path,
                        "-t", f"{t1 - max(t0, 0):.3f}", "-vn", "-ac", "1", "-ar", str(sr), "-c:a", "pcm_s16le", "-y", out_wav],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not os.path.exists(out_wav):
        raise RuntimeError("audio cut failed: " + (r.stderr or "")[-200:])
    return out_wav


def heard_words(proxy, t0, t1, work):
    """[{w, start, end}] in the source's own seconds, for [t0, t1] of the scanning copy."""
    wav = audio(proxy, t0, t1, os.path.join(work, f"voice_{int(t0 * 100)}.wav"))
    import wave

    import numpy as np
    with wave.open(wav) as wf:          # samples, not a path: faster-whisper's own decoder breaks on some PyAV builds
        x = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    out = []
    with _HEAR:                         # the segments are a lazy generator: it is consumed inside the lock
        segs, _ = listener().transcribe(x, language="en", word_timestamps=True, vad_filter=False, beam_size=5)
        for s in segs:
            for w in s.words or []:
                out.append(dict(w=w.word.strip(), start=round(t0 + w.start, 3), end=round(t0 + w.end, 3)))
    return out


def align(words, said):
    """(i, j, share): the run words[i:j] that says `said`, by string alignment of the tokens; share = the part of
    said's tokens found in order inside that run."""
    a = [_tok(w["w"]) for w in words]
    b = [t for t in (_tok(x) for x in said.split()) if t]
    if not a or not b:
        return None
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    blocks = [m for m in sm.get_matching_blocks() if m.size]
    if not blocks:
        return None
    # the densest stretch: drop leading or trailing blocks that sit far from the rest (another sentence with the same words)
    while len(blocks) > 1 and blocks[1].a - (blocks[0].a + blocks[0].size) > 6:
        blocks = blocks[1:]
    while len(blocks) > 1 and blocks[-1].a - (blocks[-2].a + blocks[-2].size) > 6:
        blocks = blocks[:-1]
    i, j = blocks[0].a, blocks[-1].a + blocks[-1].size
    found = sum(m.size for m in blocks)
    # the cut takes the said words' own edges: words of `said` outside the matched run at its ends are allowed back in
    i = max(0, i - blocks[0].b)
    j = min(len(a), j + (len(b) - (blocks[-1].b + blocks[-1].size)))
    return i, j, found / len(b)


_STOP = (".", "!", "?")
_SOFT = (",", ";", ":", "\u2014", "-")


def _ends(w, marks):
    return str(w.get("w") or "").rstrip("\"')\u201d\u2019 ").endswith(marks)


def edges(words, i, j):
    """(t0, t1) of words[i:j] on word edges: the pads, never into the neighbouring words."""
    t0 = words[i]["start"] - PAD_IN
    t1 = words[j - 1]["end"] + PAD_OUT
    if i > 0:
        t0 = max(t0, (words[i - 1]["end"] + words[i]["start"]) / 2)
    if j < len(words):
        t1 = min(t1, (words[j - 1]["end"] + words[j]["start"]) / 2)
    return t0, t1


def best_span(words, i, j, max_s, min_s=MIN_S):
    """(a, b): the best run words[a:b] inside words[i:j] that lasts at most max_s on its word edges: ending a sentence
    first (the heard words' own punctuation), then a clause, then starting a sentence, then the longest; a span of at
    least min_s before any shorter one. The chosen
    choice's own start is preferred among equals, so the cut opens where the person's sentence opens."""
    best, key = None, None
    for a in range(i, j):
        starts = a == i or _ends(words[a - 1], _STOP)
        for b in range(a + 1, j + 1):
            t0, t1 = edges(words, a, b)
            d = t1 - t0
            if d > max_s:
                break
            k = (d >= min_s, _ends(words[b - 1], _STOP), _ends(words[b - 1], _STOP + _SOFT), starts, round(d, 2), a == i)
            if key is None or k > key:
                best, key = (a, b), k
    return best or (i, i + 1)


def run_on(words, i, j, max_s):
    """(i, j2): a choice shorter than the band runs on, word by word, to its sentence's end when that end is heard
    within max_s (the person finishing their own sentence); else as it was."""
    for b in range(j, len(words) + 1):
        t0, t1 = edges(words, i, b)
        if t1 - t0 > max_s:
            break
        if _ends(words[b - 1], _STOP) and t1 - t0 >= MIN_S:
            return i, b
    return i, j


def own_line(line_say, heard):
    """The share of the film's line found, in order, in the person's heard words (align): near 1 when the narrator's
    line is the person's own sentence."""
    al = align([dict(w=w) for w in str(heard or "").split()], str(line_say or ""))
    return al[2] if al else 0.0


def face_shows(proxy, t0, t1, anchors, work):
    """How many of FACE_FRAMES frames inside [t0, t1] show the anchored person (SFace, identity.MATCH)."""
    m = identity.models()
    if not m or not anchors:
        return None
    import cv2
    import numpy as np
    det = cv2.FaceDetectorYN.create(m[0], "", (320, 320), 0.7, 0.3, 50)
    rec = cv2.FaceRecognizerSF.create(m[1], "")

    def unit(v):
        v = np.asarray(v, dtype=np.float32).ravel()
        return v / (np.linalg.norm(v) + 1e-9)
    feats = []
    for a in anchors:
        feats += [unit(f[0]) for f in sorted(identity.faces(a, det, rec), key=lambda f: -f[2])[:1]]
    if not feats:
        return None
    centre = unit(np.mean(feats, axis=0))
    hits = 0
    for k in range(FACE_FRAMES):
        t = t0 + (t1 - t0) * (k + 0.5) / FACE_FRAMES
        p = identity.full_frame(proxy, t, os.path.join(work, f"vface_{int(t * 100)}.jpg"))
        fs = identity.faces(p, det, rec) if p else []
        if any(float(unit(f[0]) @ centre) >= identity.MATCH for f in fs):
            hits += 1
    return hits


def face_check(proxy, t0, t1, anchors, own_frames, work):
    """repair's face step: {verdict, matched, frames, other, faceless, plausible, best}. anchors: photographs of the
    person; own_frames: [frame paths] of this same source the look passed for the person (same era, light and
    resolution as the stretch). Each anchor face is compared on its own, never through one averaged face. FACE_FRAMES
    frames first; a stretch with no match yet is looked at again on MORE_FRAMES more. verdict:
      "seen"   the person matched on two frames, or on one with nothing that contradicts it
      "other"  the source's own frames anchor the person, faces show on most frames and none of them even plausibly
               the person (an audience shot, a guest on the big screen, an interviewer on camera)
      "unseen" otherwise (no face model, a wide stage, the screen, the crowd, a face near the threshold)
    A verdict is a fact about the picture, never about who speaks (the pick attributed the words from the transcript):
    on "other" and "unseen" find_voices keeps the voice and plays it over the source's own frames of the person, or,
    with none, under the film's own planned picture of them."""
    m = identity.models()
    if not m:
        return dict(verdict="unseen", matched=0, frames=0, why="no face model")
    import cv2
    import numpy as np
    det = cv2.FaceDetectorYN.create(m[0], "", (320, 320), 0.7, 0.3, 50)
    rec = cv2.FaceRecognizerSF.create(m[1], "")

    def unit(v):
        v = np.asarray(v, dtype=np.float32).ravel()
        return v / (np.linalg.norm(v) + 1e-9)

    def biggest(path):
        fs = sorted(identity.faces(path, det, rec), key=lambda f: -f[2])[:1] if path else []
        return [unit(f[0]) for f in fs]
    photo = [v for a in anchors or () for v in biggest(a)]
    own = [v for a in own_frames or () for v in biggest(a)]
    if len(own) >= 3:            # the person recurs on their own frames; a face that agrees with no other is someone else
        own = [v for k, v in enumerate(own) if any(float(v @ w) >= identity.MATCH for q, w in enumerate(own) if q != k)
               or any(float(v @ w) >= identity.MATCH for w in photo)] or own
    feats = own + photo
    if not feats:
        return dict(verdict="unseen", matched=0, frames=0, why="no anchor face")
    rows = []

    def look_at(ts):
        for t in ts:
            p = identity.full_frame(proxy, t, os.path.join(work, f"vface_{int(t * 1000)}.jpg"))
            fs = identity.faces(p, det, rec) if p else []
            sims = [max(float(unit(f[0]) @ a) for a in feats) for f in fs]
            rows.append(dict(t=round(t, 3), faces=len(fs), best=round(max(sims), 3) if sims else None))
    look_at([t0 + (t1 - t0) * (k + 0.5) / FACE_FRAMES for k in range(FACE_FRAMES)])
    if sum(1 for r in rows if (r["best"] or 0) >= identity.MATCH) < 2:
        look_at([t0 + (t1 - t0) * (k + 0.25) / MORE_FRAMES for k in range(MORE_FRAMES)])
    matched = sum(1 for r in rows if (r["best"] or 0) >= identity.MATCH)
    faceless = sum(1 for r in rows if not r["faces"])
    plausible = sum(1 for r in rows if r["faces"] and PLAUSIBLE <= (r["best"] or 0) < identity.MATCH)
    other = sum(1 for r in rows if r["faces"] and (r["best"] or 0) < PLAUSIBLE)
    if matched >= 2 or (matched == 1 and other == 0):
        verdict = "seen"
    elif own and matched == 0 and plausible == 0 and other * 3 >= 2 * len(rows):
        verdict = "other"
    else:
        verdict = "unseen"
    return dict(verdict=verdict, matched=matched, frames=len(rows), other=other, faceless=faceless, plausible=plausible,
                best=max((r["best"] or 0) for r in rows) if rows else None)


CANDIDATES = 3            # the pick proposes this many moments per cut-in the film carries; story_fit ranks them
FIT_FRAMES = 3            # frames of the stretch the fit step looks at

FIT_SYSTEM = """You place a real person's own voice inside a short documentary: the narrator stops after one line, the person speaks, then the narrator goes on with the next line. You get the line before, the line after, the person's passage (with the words heard just before it in the same video), and frames from the seconds the passage plays, showing what is on screen and in the speaker's hands.

Judge whether this passage, at this place, continues the film's chain of meaning for a viewer:
- it is about the same thing the line before is about (the same product, event or decision; a passage about another product, another device, another time or an unrelated memory does not continue the chain, even when the words could be read that way);
- what the frames show (the object in the speaker's hands, what the speaker is doing) agrees with what the line before says; a viewer believes the picture;
- it starts at the start of a thought, not in the middle of a sentence, and makes sense on its own;
- the line after still follows naturally once the passage has played.
Answer with one JSON object only: {"about": what the passage is about, in a few words, "in_frames": what the frames show the speaker holding or doing, "continues": true or false, "starts_mid_thought": true or false, "grade": 0-5 (5 = the passage is the line's point said by the person, the frames agree), "why": one sentence}."""


def story_fit(line_before, line_after, person, said, before_words, frames, budget_s=120.0):
    """(verdict, usd): a model reads the passage against the lines either side and looks at the frames (what the speaker
    holds and does). verdict: {about, in_frames, continues, starts_mid_thought, grade, why}; an unanswered call is an
    outage, never a verdict: {"unjudged": True}."""
    content = [dict(type="text", text=(
        f"# The line before\n{line_before or '(the film opens with the voice)'}\n\n# The line after\n{line_after or '(the film ends after the voice)'}\n\n"
        f"# The person\n{person}\n\n# Heard just before the passage in the same video\n{before_words or '(nothing: the passage starts the piece)'}\n\n"
        f"# The passage\n{said}\n\n# Frames from the seconds the passage plays, in order"))]
    for f in frames:
        try:
            content.append(ask.image_block(f))
        except (OSError, TypeError):      # a frame that could not be read: judged on the words and the other frames
            continue
    try:
        text, usd = ask.ask(FIT_SYSTEM, content, "footage_voice_fit", budget_s=budget_s, max_tokens=800)
    except Exception:  # noqa: BLE001 an outage is not a verdict
        return {"unjudged": True}, 0.0
    v = ask.json_obj(text)
    if not v or "continues" not in v:
        return {"unjudged": True}, usd
    try:
        grade = float(v.get("grade") or 0)
    except (TypeError, ValueError):
        grade = 0.0
    return dict(about=str(v.get("about") or "")[:160], in_frames=str(v.get("in_frames") or "")[:160],
                continues=v.get("continues") is True, starts_mid_thought=v.get("starts_mid_thought") is True,
                grade=grade, why=str(v.get("why") or "")[:240]), usd


def start_of_sentence(words, i, back=14):
    """The index of the first word of the sentence word i is in (the word after the last sentence end before it), at
    most `back` words back; i itself when no sentence end is heard in that stretch."""
    for k in range(i - 1, max(-1, i - back - 1), -1):
        if _ends(words[k], (".", "?", "!")):
            return k + 1
    return i


def fit_rank(v):
    """The order candidates are cut in: passages that continue the chain and start a thought first, by grade; a passage
    no model could judge comes after every judged fitting one. A judged misfit (another product, another time, an
    unrelated memory, or a mid-thought start that could not be run back) is never cut in: the next fitting passage
    is, or none (round 5 brief)."""
    if v.get("unjudged"):
        return (1, 0.0)
    if v.get("continues") and not v.get("starts_mid_thought"):
        return (2, v.get("grade") or 0.0)
    return (0, v.get("grade") or 0.0)


def _picture_at(s, t0, t1, own_t):
    """The seconds of the source to show under a voice whose speaker is not on camera: the same length of the source's
    own frames of the person, around the frame the look passed nearest the stretch (their own lips are not at those
    seconds, so it plays as the source's picture of the person, like the references' broadcast sound over pictures).
    None when the look passed no frame of the person in this source: the stretch's own seconds may show an interviewer,
    a host or a crowd, so the voice carries no picture and the film shows its own planned picture of the person."""
    if not own_t:
        return None
    c = min(own_t, key=lambda t: abs(t - (t0 + t1) / 2))
    d = t1 - t0
    a = max(0.0, c - d / 2)
    dur = float(s.get("duration") or 0)
    if dur and a + d > dur:
        a = max(0.0, dur - d)
    return a, a + d


def find_voices(lines, subjects, sources, anchors, out_dir, W, H, stream_of=None, log=print, most=MOST, tried=None,
                repair=False, own=None):
    """The film's real-voice cut-ins: (records, usd). sources: the run's open sources (proxy, transcript, subjects);
    subjects: the run's planned subjects (kind "person" ones are heard); anchors: {person: [checked photographs]}.
    tried (a list, opt-in): every candidate considered is appended with its outcome ({person, after, source, said,
    reason}; reason None when it was cut in), and a run that had no candidate at all appends why.
    repair (a workflow opts in; see REPAIR_MAX_S): a choice is trimmed or run on to the band instead of refused, the face
    step is face_check, and an unanswered pick is carried to a later call (carry, resume). own: {source key: [(subject name, t)]} the frames
    of each source the look passed, per subject (run.find), the person's own anchors for face_check."""
    tried = tried if tried is not None else []

    def note(g, s, reason):
        tried.append(dict(person=(g or {}).get("person"), after=(g or {}).get("after"), said=str((g or {}).get("said") or "")[:200],
                          source=dict(url=s.get("url"), title=s.get("title")) if s else None, reason=reason))
    people = [s for s in subjects if s.get("kind") == "person"]
    if not people:
        note(None, None, "no person among the planned subjects")
        return [], 0.0
    idx = {s["name"]: si for si, s in enumerate(subjects)}
    mine = [s for s in sources if s.get("transcript") and s.get("proxy") and any(idx.get(p["name"]) in s.get("subjects", []) for p in people)]
    if not mine:
        note(None, None, "no opened source of a person was heard")
        return [], 0.0
    work = os.path.join(out_dir, "voices_work")
    os.makedirs(work, exist_ok=True)
    os.makedirs(os.path.join(out_dir, "voices"), exist_ok=True)
    try:
        picks, usd = pick(lines, [p["name"] for p in people], [dict(title=s["title"], channel=s.get("channel"), transcript=s["transcript"]) for s in mine], most * CANDIDATES,
                          **({"repair": True} if repair else {}))
    except Exception as e:  # noqa: BLE001 repair: an unanswered pick is an outage, carried to a later call
        if not repair:
            raise
        where = carry(out_dir, lines, subjects, mine, anchors, own, W, H, most, e, log=log)
        note(None, None, f"the pick was not answered ({str(e)[:100]}); carried to a later call ({where})")
        subprocess.run(["rm", "-rf", work])
        return [], 0.0
    say_of = {int(ln.get("i", k)): ln.get("say") for k, ln in enumerate(lines)}
    log(f"voices: {len(picks)} moments chosen from {len(mine)} sources")
    if not picks:
        note(None, None, f"the model chose no moment in {len(mine)} heard sources")
    out, used_lines = [], set()
    cands, outage = [], False
    try:
        for g in picks[: most * CANDIDATES]:
            s = mine[g["src"]]
            try:
                words = heard_words(s["proxy"], max(g["piece_t0"] - 3.0, 0.0), g["piece_t0"] + 28.0, work)
            except Exception as e:  # noqa: BLE001
                log(f"voices: hearing {s['key']} at {g['piece_t0']:.0f}s failed: {str(e)[:120]}")
                note(g, s, f"hearing failed: {str(e)[:100]}")
                continue
            al = align(words, g["said"])
            if not al or al[2] < 0.8:
                log(f"voices: {s['key']} at {g['piece_t0']:.0f}s: the chosen words are not heard there ({al and round(al[2], 2)})")
                note(g, s, f"the chosen words are not heard there (share {al and round(al[2], 2)})")
                continue
            i, j, share = al
            t0, t1 = edges(words, i, j)
            fixed = None
            if repair:
                own_s = own_line(say_of.get(g["after"]), " ".join(w["w"] for w in words[i:j]))
                top = OWN_MAX_S if own_s >= OWN_SHARE else REPAIR_MAX_S
                if t1 - t0 > top:
                    was = t1 - t0
                    i, j = best_span(words, i, j, top)
                    t0, t1 = edges(words, i, j)
                    fixed = f"trimmed on word edges from {was:.1f} s to {t1 - t0:.1f} s"
                elif t1 - t0 < MIN_S:
                    was = t1 - t0
                    i, j = run_on(words, i, j, top)
                    t0, t1 = edges(words, i, j)
                    if t1 - t0 > was:
                        fixed = f"ran on to its sentence's end, {was:.1f} s to {t1 - t0:.1f} s"
                if fixed:
                    log(f"voices: {s['key']} {fixed}")
            elif not MIN_S <= t1 - t0 <= MAX_S:
                log(f"voices: {s['key']} {t1 - t0:.1f}s is outside {MIN_S}-{MAX_S}s")
                note(g, s, f"{t1 - t0:.1f} s is outside {MIN_S}-{MAX_S} s")
                continue
            # what the passage says and what is in the speaker's hands, against the lines either side (round 5, 9 Dec:
            # a 1980 clip of Morita describing a typing machine played as if it were the Walkman, right after "built
            # just to play tapes"; a phonograph memory sat between two lines it connected to neither)
            frames = [identity.full_frame(s["proxy"], t0 + (t1 - t0) * (k + 0.5) / FIT_FRAMES,
                                          os.path.join(work, f"vfit_{s['key']}_{int(t0 * 100)}_{k}.jpg")) for k in range(FIT_FRAMES)]
            before = " ".join(w["w"] for w in words[max(0, i - 12):i])
            if outage:
                verdict, fu = {"unjudged": True}, 0.0         # the fit model is out: the rest are not asked (an outage, not a verdict)
            else:
                verdict, fu = story_fit(say_of.get(g["after"]), say_of.get(g["after"] + 1), g["person"],
                                        " ".join(w["w"] for w in words[i:j]), before, frames)
                outage = bool(verdict.get("unjudged")) and not fu     # no answer at all; a paid but unreadable one is not an outage
            usd += fu
            if verdict.get("continues") and verdict.get("starts_mid_thought"):
                # repaired, not refused: the passage runs back to its sentence's start, inside the length band
                a = start_of_sentence(words, i)
                if repair:
                    own_b = own_line(say_of.get(g["after"]), " ".join(w["w"] for w in words[a:j]))
                    band = OWN_MAX_S if own_b >= OWN_SHARE else REPAIR_MAX_S
                else:
                    band = MAX_S
                if a < i and words[j - 1]["end"] - words[a]["start"] + PAD_IN + PAD_OUT <= band:
                    i = a
                    t0, t1 = edges(words, i, j)
                    verdict = dict(verdict, starts_mid_thought=False, repaired="ran back to its sentence's start")
                    log(f"voices: {s['key']} ran back to its sentence's start, now {t0:.1f}-{t1:.1f}s")
            cands.append(dict(g=g, s=s, words=words, i=i, j=j, share=share, t0=t0, t1=t1, fixed=fixed, fit=verdict))
            if repair and len({c["g"]["after"] for c in cands if fit_rank(c["fit"])[0] == 2}) >= most:
                break        # enough passages that continue the chain (repair keeps every one past the face step): no more hearing
        cands.sort(key=lambda c: fit_rank(c["fit"]), reverse=True)
        for c in cands:
            g, s, words, i, j, share, t0, t1, fixed, verdict = (c[k] for k in ("g", "s", "words", "i", "j", "share", "t0", "t1", "fixed", "fit"))
            face = None
            if fit_rank(verdict)[0] == 0:
                why = verdict.get("why") or "it does not continue the lines either side"
                log(f"voices: {s['key']} {t0:.1f}-{t1:.1f}s after line {g['after']}: not this passage ({verdict.get('about')}; {why})")
                note(g, s, f"does not continue the chain: {why}"[:200])
                continue
            if len(out) >= most or g["after"] in used_lines:
                note(g, s, "enough voices already, or one already after this line")
                continue
            pic_t = (t0, t1)
            if repair:
                mine_t = sorted(t for nm, t in (own or {}).get(s["key"]) or () if str(g["person"]).casefold() in str(nm).casefold())
                own_jpgs = [identity.full_frame(s["proxy"], t, os.path.join(work, f"vown_{s['key']}_{int(t * 1000)}.jpg")) for t in mine_t[:8]]
                face = face_check(s["proxy"], t0, t1, (anchors or {}).get(g["person"]) or (), [p for p in own_jpgs if p], work)
                seen = face.get("matched")
                if face["verdict"] != "seen":
                    # the pick attributed the words to the person from the transcript; a face on camera that is not
                    # theirs (an audience shot, a guest on the big screen, an interviewer) is not who speaks: the voice
                    # is kept and plays over the source's own frames of the person, or under the film's own picture
                    pic_t = _picture_at(s, t0, t1, mine_t)
                    over = "their own frames of this source" if pic_t else "the film's own picture of them"
                    log(f"voices: {s['key']} {t0:.1f}-{t1:.1f}s: the person is not on camera ({face}); the voice plays over {over}")
            else:
                seen = face_shows(s["proxy"], t0, t1, (anchors or {}).get(g["person"]) or (), work)
                if seen is None or seen < 2:
                    log(f"voices: {s['key']} {t0:.1f}-{t1:.1f}s: the person is on {seen} of {FACE_FRAMES} frames; not cut in")
                    note(g, s, f"the person is on {seen} of {FACE_FRAMES} frames")
                    continue
            base = f"voice_{len(out)}_{s['key']}_{int(t0 * 100)}"
            wav = os.path.join(out_dir, "voices", base + ".wav")
            audio(s["proxy"], t0, t1, wav, sr=48000)
            pic = os.path.join(out_dir, "voices", base + ".mp4") if pic_t else None
            try:
                if pic:
                    raw = os.path.join(work, base + "_raw.mp4")
                    if s.get("whole"):          # a source opened whole (run.find whole_first): cut from that file, never fetched again
                        cut.local(s["whole"], pic_t[0], pic_t[1], raw)
                    else:
                        cut.grab((stream_of or {}).get(s["key"]), s["url"], pic_t[0], pic_t[1], raw)
                    cut.finish(raw, pic, W, H, 0.5)
            except Exception as e:  # noqa: BLE001 the sound alone still carries the person; the film shows its own picture
                log(f"voices: picture for {base} failed: {str(e)[:120]}")
                pic = None
            out.append(dict(after=g["after"], person=g["person"], said=" ".join(w["w"] for w in words[i:j]), chosen=g["said"],
                            share=round(share, 3), seconds=round(t1 - t0, 2), face_frames=seen,
                            words=[dict(w=w["w"], start=round(w["start"] - t0, 3), end=round(w["end"] - t0, 3)) for w in words[i:j]],
                            wav=os.path.relpath(wav, out_dir), file=os.path.relpath(pic, out_dir) if pic else None,
                            source=dict(url=s["url"], title=s["title"], channel=s.get("channel"), where=s.get("where")),
                            time_range=[round(t0, 3), round(t1, 3)],
                            **({"repaired": fixed} if fixed else {}),
                            fit=verdict,
                            **({"face": face} if face else {}),
                            **({"picture_range": [round(pic_t[0], 3), round(pic_t[1], 3)]} if pic_t and pic_t != (t0, t1) else {}),
                            **({} if pic_t else {"picture": "the film's own picture of the person"})))
            used_lines.add(g["after"])
            note(g, s, None)
            log(f"voices: {g['person']} after line {g['after']}: {t1 - t0:.1f}s from {s['title'][:50]!r}")
    finally:
        subprocess.run(["rm", "-rf", work])
    return out, usd


def _keep_file(src, dst):
    """src kept at dst (hard link, else a copy); dst when it is already that file."""
    if not src or not os.path.isfile(src):
        return None
    if os.path.exists(dst) and os.path.samefile(src, dst):
        return dst
    try:
        os.link(src, dst)
    except OSError:
        import shutil
        shutil.copyfile(src, dst)
    return dst


def carry(out_dir, lines, subjects, mine, anchors, own, W, H, most, err, log=print):
    """An unanswered pick (repair) carried to a later call: each heard source's scanning copy (and whole file) kept
    beside the run's kept sources (FOOTAGE_KEEP_SOURCES, else the record's own folder), its transcript and every input of
    the pick written to <out_dir>/voices_pending.json, which resume reads. Returns that path."""
    keep = os.environ.get("FOOTAGE_KEEP_SOURCES")
    kdir = os.path.join(keep, "voices_pending", os.path.basename(os.path.normpath(out_dir))) if keep else os.path.join(out_dir, "voices_pending")
    os.makedirs(kdir, exist_ok=True)
    pf = os.path.join(out_dir, PENDING)
    try:
        tries = int((json.load(open(pf)) or {}).get("tries") or 0) if os.path.exists(pf) else 0
    except (OSError, ValueError):
        tries = 0
    srcs = []
    for s in mine:
        ext = os.path.splitext(s["proxy"])[1] or ".mp4"
        proxy = _keep_file(s["proxy"], os.path.join(kdir, f"{s['key']}_proxy{ext}"))
        whole = None
        if s.get("whole"):
            whole = proxy if os.path.realpath(s["whole"]) == os.path.realpath(s["proxy"]) else \
                _keep_file(s["whole"], os.path.join(kdir, f"{s['key']}_whole{os.path.splitext(s['whole'])[1] or '.mp4'}"))
        if not proxy:
            continue
        srcs.append({**{k: s.get(k) for k in ("key", "url", "title", "channel", "where", "duration", "dur_read", "rung", "subjects", "transcript")},
                     "proxy": proxy, **({"whole": whole} if whole else {})})
    rec = dict(lines=lines, subjects=subjects, sources=srcs, anchors=anchors or {},
               own={k: [list(x) for x in v] for k, v in (own or {}).items()}, W=W, H=H, most=most,
               error=str(err)[:300], tries=tries + 1, kept=kdir, at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    tmp = pf + ".part"
    with open(tmp, "w") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(tmp, pf)
    log(f"voices: the pick was not answered ({str(err)[:120]}); {len(srcs)} sources kept for a later call ({pf})")
    return pf


def resume(out_dir, log=print):
    """A carried pick asked again (carry): the voices it finds are added to <out_dir>/footage.json (voices, voices_tried,
    credits, spend) exactly as the first call would have written them. Still unanswered, it stays carried. Returns
    {resumed, voices, pending}."""
    pf = os.path.join(out_dir, PENDING)
    if not os.path.exists(pf):
        return dict(resumed=False, voices=0, pending=False)
    pend = json.load(open(pf))
    sources = []
    for s in pend.get("sources") or []:
        if s.get("proxy") and os.path.isfile(s["proxy"]):
            sources.append(dict(s) if s.get("whole") and os.path.isfile(s["whole"]) else {k: v for k, v in s.items() if k != "whole"})
    own = {k: [tuple(x) for x in v] for k, v in (pend.get("own") or {}).items()}
    tried = []
    os.replace(pf, pf + ".asking")         # carry writes it again when the pick is still unanswered
    try:
        voices, usd = find_voices(pend.get("lines") or [], pend.get("subjects") or [], sources, pend.get("anchors") or {}, out_dir,
                                  pend.get("W") or 1080, pend.get("H") or 1920, log=log, most=pend.get("most") or MOST, tried=tried,
                                  repair=True, own=own)
    except Exception:
        if not os.path.exists(pf):
            os.replace(pf + ".asking", pf)
        raise
    if os.path.exists(pf + ".asking"):
        os.remove(pf + ".asking")
    still = os.path.exists(pf)
    rp = os.path.join(out_dir, "footage.json")
    rec = json.load(open(rp)) if os.path.exists(rp) else {}
    rec["voices"] = (rec.get("voices") or []) + voices
    rec["voices_tried"] = (rec.get("voices_tried") or []) + tried
    rec["credits"] = (rec.get("credits") or []) + [dict(line=v["after"], url=v["source"]["url"], channel=v["source"]["channel"],
                                                        title=v["source"]["title"], time_range=v["time_range"], voice=v["person"]) for v in voices]
    sp = dict(rec.get("spend") or {})
    sp["voices"] = round(float(sp.get("voices") or 0.0) + usd, 5)
    sp["usd"] = round(float(sp.get("usd") or 0.0) + usd, 4)
    rec["spend"] = sp
    if still:
        rec["voices_pending"] = PENDING
    else:
        rec.pop("voices_pending", None)
        if pend.get("kept"):            # the kept copies are links: the run's own kept sources stay
            import shutil
            shutil.rmtree(pend["kept"], ignore_errors=True)
    tmp = rp + ".part"
    with open(tmp, "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    os.replace(tmp, rp)
    log(f"voices: carried pick asked again: {len(voices)} voices{', still carried' if still else ''}")
    return dict(resumed=True, voices=len(voices), pending=still)


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "resume":
        print(json.dumps(resume(sys.argv[2], log=lambda m: print(m, file=sys.stderr))))
    else:
        print("usage: python -m footage.voice resume <footage record folder>", file=sys.stderr)
        sys.exit(2)

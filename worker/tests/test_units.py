"""Pure-logic unit tests (no ffmpeg, no DB, no network).

Run from the worker/ directory:  python tests/test_units.py
"""

import ast
import os
import re
import sys
import subprocess
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import captions as caplib                                    # noqa: E402
from renderer import build_filtergraph                       # noqa: E402
from schemas import (EDLValidationError, default_edl,        # noqa: E402
                     canvas_edl, is_canvas_program, program_duration,
                     describe_edl, edl_signature, output_duration,
                     validate_edl)
from timeline import Timeline, merge_spans                   # noqa: E402
from transcribe import group_sentences                       # noqa: E402
from schemas import Word                                     # noqa: E402

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL: {name}"
    PASS += 1
    print(f"  ok  {name}")


def expect_reject(name, edl, duration):
    try:
        validate_edl(edl, duration)
    except EDLValidationError as e:
        check(f"{name} (rejected: {str(e)[:60]})", True)
        return
    raise AssertionError(f"FAIL: {name} should have been rejected")


print("== EDL validation ==")
d = default_edl(60.0)
check("default keeps whole video", d["keep"] == [[0.0, 60.0]])

ok = validate_edl({"keep": [[10.0, 5.0 + 10.0], [20, 30]],
                   "captions": {"mode": "from_transcript"}}, 60)
check("valid EDL passes", output_duration(ok.keep) == 15.0)

ok2 = validate_edl({"keep": [[20, 30], [0, 10]]}, 60)
check("unsorted input is sorted", ok2.keep == [[0.0, 10.0], [20.0, 30.0]])

expect_reject("overlap", {"keep": [[0, 10], [5, 20]]}, 60)
expect_reject("negative", {"keep": [[-1, 10]]}, 60)
expect_reject("beyond duration", {"keep": [[0, 75]]}, 60)
expect_reject("tiny span", {"keep": [[1, 1.02]]}, 60)
expect_reject("empty keep", {"keep": []}, 60)
expect_reject("caption out of range",
              {"keep": [[0, 60]],
               "captions": [{"text": "hi", "start": 59, "end": 70}]}, 60)
expect_reject("music gain crazy",
              {"keep": [[0, 60]],
               "music": [{"storage_key": "music/1/a.mp3", "start": 0,
                          "end": 10, "gain_db": 40}]}, 60)
expect_reject("volume span reversed",
              {"keep": [[0, 60]],
               "volume": [{"start": 10, "end": 9, "gain_db": -5}]}, 60)

# ── canvas programs (round 34): image/clip-only timelines, no main video ──────
cp = validate_edl({
    "keep": [],
    "canvas": {"width": 1080, "height": 1920, "fps": 30},
    "inserts": [{"id": "i1", "asset_key": "generated/p/a.png",
                 "kind": "image", "at_output_s": 0, "duration_s": 3.0}],
})
check("canvas program validates with empty keep",
      cp.keep == [] and cp.canvas is not None and cp.canvas.width == 1080)
check("canvas program is flagged as such", is_canvas_program(cp.model_dump()))
check("canvas single insert stays at 0", cp.inserts[0].at_output_s == 0.0)
check("canvas program duration = sum of inserts",
      program_duration(cp.model_dump()) == 3.0)

cp2 = validate_edl({
    "keep": [],
    "canvas": {"width": 1920, "height": 1080},
    "inserts": [
        {"id": "b", "asset_key": "k2", "kind": "image",
         "at_output_s": 99, "duration_s": 4.0},
        {"id": "a", "asset_key": "k1", "kind": "video",
         "at_output_s": 0, "duration_s": 3.0}],
})
check("canvas inserts lay end-to-end in at_output_s order",
      [i.id for i in cp2.inserts] == ["a", "b"] and
      [i.at_output_s for i in cp2.inserts] == [0.0, 3.0])
check("canvas program duration spans both inserts",
      program_duration(cp2.model_dump()) == 7.0)

cpm = validate_edl({
    "keep": [], "canvas": {"width": 1080, "height": 1080},
    "inserts": [{"id": "i", "asset_key": "k", "kind": "image",
                 "at_output_s": 0, "duration_s": 5.0}],
    "music": [{"storage_key": "music/a.mp3", "start": 0, "end": 5}],
    "sfx": [{"id": "s", "storage_key": "sfx:whoosh", "at": 1.0}],
})
check("canvas program takes program-time music + sfx",
      len(cpm.music) == 1 and len(cpm.sfx) == 1)

expect_reject("canvas without inserts",
              {"keep": [], "canvas": {"width": 1080, "height": 1080}}, None)
expect_reject("empty keep without canvas is still rejected",
              {"keep": [], "inserts": [{"id": "i", "asset_key": "k",
               "kind": "image", "at_output_s": 0, "duration_s": 3.0}]}, None)
expect_reject("canvas rejects from_transcript captions",
              {"keep": [], "canvas": {"width": 1080, "height": 1080},
               "inserts": [{"id": "i", "asset_key": "k", "kind": "image",
                            "at_output_s": 0, "duration_s": 3.0}],
               "captions": {"mode": "from_transcript"}}, None)
expect_reject("canvas rejects source-time volume",
              {"keep": [], "canvas": {"width": 1080, "height": 1080},
               "inserts": [{"id": "i", "asset_key": "k", "kind": "image",
                            "at_output_s": 0, "duration_s": 3.0}],
               "volume": [{"start": 0, "end": 2, "gain_db": -5}]}, None)

ce = canvas_edl("9:16")
check("canvas_edl helper picks 9:16 dims",
      ce["keep"] == [] and ce["canvas"]["width"] == 1080
      and ce["canvas"]["height"] == 1920)
check("default_edl is not a canvas program",
      not is_canvas_program(default_edl(10.0)))
mv = validate_edl({"keep": [[0, 30]]}, 60).model_dump()
check("main-video EDL signature omits the canvas key",
      "canvas" not in edl_signature(mv))

desc = describe_edl(ok.model_dump(), 60)
check("describe mentions segments", "2 segments" in desc)

print("== Timeline mapping ==")
tl = Timeline([[0, 10], [20, 30], [40, 45]])
check("out duration", tl.out_duration == 25.0)
check("map inside seg1", tl.src_to_out(5.0) == 5.0)
check("map inside seg2", tl.src_to_out(25.0) == 15.0)
check("map inside seg3", tl.src_to_out(42.0) == 22.0)
check("cut region maps to None", tl.src_to_out(15.0) is None)
spans = tl.span_to_out(8.0, 22.0)
check("span crossing a cut splits", spans == [(8.0, 10.0), (10.0, 12.0)])
check("fully cut span is empty", tl.span_to_out(11.0, 19.0) == [])
check("merge_spans merges close",
      merge_spans([(0, 1), (1.1, 2), (5, 6)], gap=0.3) == [(0, 2), (5, 6)])

words = [{"w": "hello", "t0": 1.0, "t1": 1.4},
         {"w": "world", "t0": 15.0, "t1": 15.5},   # cut
         {"w": "again", "t0": 21.0, "t1": 21.5}]
kept = tl.kept_words(words)
check("kept_words drops cut words",
      [w["w"] for w in kept] == ["hello", "again"])
check("kept word remapped to output time", abs(kept[1]["t0"] - 11.0) < 0.01)

print("== Sentence grouping ==")
ws = [Word(w="One", t0=0.0, t1=0.3), Word(w="two.", t0=0.4, t1=0.7),
      Word(w="Three", t0=3.0, t1=3.3),   # >1s gap forces new sentence anyway
      Word(w="four", t0=3.4, t1=3.6)]
sents = group_sentences(ws)
check("splits on punctuation", sents[0].text == "One two.")
check("ids sequential", [s.id for s in sents] == ["s1", "s2"])
check("word index ranges", (sents[0].wi0, sents[0].wi1) == (0, 1))

print("== Captions ==")
out_words = [{"w": "hello", "t0": 0.0, "t1": 0.4},
             {"w": "this", "t0": 0.5, "t1": 0.8},
             {"w": "is", "t0": 0.9, "t1": 1.0},
             {"w": "a", "t0": 1.1, "t1": 1.2},
             {"w": "really-long-word-that-keeps-going-on", "t0": 1.3, "t1": 2.0},
             {"w": "and", "t0": 2.1, "t1": 2.3},
             {"w": "more", "t0": 2.4, "t1": 2.6},
             {"w": "words", "t0": 2.7, "t1": 3.0},
             {"w": "to", "t0": 3.1, "t1": 3.2},
             {"w": "overflow", "t0": 3.3, "t1": 3.8},
             {"w": "the", "t0": 3.9, "t1": 4.0},
             {"w": "event", "t0": 4.1, "t1": 4.5},
             {"w": "limit", "t0": 4.6, "t1": 5.0}]
events = caplib.events_from_transcript(out_words)
check("multiple events created", len(events) >= 2)
check("events start at first word", abs(events[0]["start"] - 0.0) < 0.01)
for ev in events:
    for line in ev["text"].split(r"\N"):
        check(f"line <=42 chars ('{line[:20]}...')", len(line) <= 42)

with tempfile.TemporaryDirectory() as td:
    p = caplib.write_ass(events, os.path.join(td, "t.ass"))
    content = open(p).read()
    check("ass has header", "[Events]" in content and "Dialogue:" in content)

tl2 = Timeline([[0, 10]])
evs = caplib.events_from_items(
    [{"text": "shown", "start": 2, "end": 4},
     {"text": "cut away", "start": 12, "end": 14}], tl2)
check("explicit caption in cut region dropped", len(evs) == 1)
check("explicit caption kept + mapped", evs[0]["start"] == 2.0)

print("== Filtergraph builder ==")
edl = validate_edl({"keep": [[0, 10], [20, 30]],
                    "captions": {"mode": "from_transcript"},
                    "volume": [{"start": 2, "end": 4, "gain_db": -6}]},
                   60).model_dump()
tl3 = Timeline(edl["keep"])
index = {"video": {"duration": 60}, "words": [], "sentences":
         [{"t0": 1.0, "t1": 3.0}, {"t0": 22.0, "t1": 25.0}]}
g = build_filtergraph(edl, 60.0, True, tl3, "/tmp/x.ass", [], index,
                      preview=True)
check("graph has split", "split=2" in g and "asplit=2" in g)
check("graph trims both segments",
      "trim=start=0.000:end=10.000" in g and
      "trim=start=20.000:end=30.000" in g)
check("graph concats", "concat=n=2:v=1:a=1" in g)
check("graph burns subtitles", "subtitles=filename='/tmp/x.ass'" in g)
check("graph applies volume automation in source time",
      "volume=-6.0dB:enable='between(t,2.00,4.00)'" in g)
check("preview scales to 480", "min(480" in g)
check("yuv420p output", "format=yuv420p" in g)

g2 = build_filtergraph(edl, 60.0, True, tl3, None,
                       [(1, {"storage_key": "music/1/a.mp3", "start": 0.0,
                             "end": 15.0, "gain_db": -18, "duck": True}, 120.0)],
                       index, preview=False)
check("music at t=0 has no adelay (portability)", "adelay" not in g2)
check("ducking windows present", "volume=-12.0dB:enable=" in g2)
check("amix normalize off", "amix=inputs=2:duration=first:normalize=0" in g2)

g2b = build_filtergraph(edl, 60.0, True, tl3, None,
                        [(1, {"storage_key": "music/1/a.mp3", "start": 3.0,
                              "end": 15.0, "gain_db": -18, "duck": False}, 120.0)],
                        index, preview=False)
check("music at t=3 delayed into the output timeline",
      ",adelay=3000:all=1" in g2b)

edl_single = validate_edl({"keep": [[5, 25]]}, 60).model_dump()
g3 = build_filtergraph(edl_single, 60.0, False, Timeline(edl_single["keep"]),
                       None, [], index, preview=True, silence_idx=1)
check("single segment skips split", "split=" not in g3)
check("silent source uses lavfi input label", "[1:a]" in g3)
check("plain cut keeps the cheap graph (no per-segment scaling)",
      "force_original_aspect_ratio" not in g3)

print("== Caption styling (issue 2) ==")
styled = validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript", "max_words_per_caption": 3,
                  "style": {"color": "#ff0000", "size": "l",
                            "position": "top"}}}, 60).model_dump()
check("style normalized to upper hex",
      styled["captions"]["style"]["color"] == "#FF0000")
# 26 Nov: a colour name is a colour (repaired, not refused); only a value
# that names no colour is refused.
_named = validate_edl({"keep": [[0, 60]],
                       "captions": {"mode": "from_transcript",
                                    "style": {"color": "red"}}}, 60).model_dump()
check("named colour repaired to hex",
      _named["captions"]["style"]["color"] == "#FF0000")
expect_reject("bad hex color",
              {"keep": [[0, 60]],
               "captions": {"mode": "from_transcript",
                            "style": {"color": "banana"}}}, 60)
# Round 35: out-of-range grouping CLAMPS instead of rejecting — a taste
# value to trim, not an impossible state (§ cap-removal policy).
_mw = validate_edl({"keep": [[0, 60]],
                    "captions": {"mode": "from_transcript",
                                 "max_words_per_caption": 40}}, 60
                   ).model_dump()
check("max words clamps to 16",
      _mw["captions"]["max_words_per_caption"] == 16)

legacy = validate_edl({"keep": [[0, 60]],
                       "captions": {"mode": "from_transcript",
                                    "style": "default"}}, 60).model_dump()
check("legacy string style coerced to defaults",
      legacy["captions"]["style"] is None)

sty_words = [{"w": "one", "t0": 0.0, "t1": 0.3},
             {"w": "two", "t0": 0.4, "t1": 0.7},
             {"w": "three", "t0": 0.8, "t1": 1.1},
             {"w": "four", "t0": 1.2, "t1": 1.5},
             {"w": "five", "t0": 1.6, "t1": 1.9}]
sty_index = {"video": {"duration": 60}, "words": sty_words, "sentences": []}
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(styled, sty_index, Timeline(styled["keep"]),
                         os.path.join(td, "styled.ass"))
    content = open(p).read()
    # #FF0000 in ASS &H00BBGGRR order is &H000000FF
    style_row = next(l for l in content.splitlines()
                     if l.startswith("Style: Default"))
    fields = style_row.split(",")
    check("PrimaryColour is &H000000FF (red in BBGGRR)",
          fields[3] == "&H000000FF")
    check("Fontsize 52 for size 'l' at base res", fields[2] == "52")
    check("Alignment 8 for position 'top'", fields[18] == "8")
    dialogues = [l for l in content.splitlines() if l.startswith("Dialogue:")]
    check("chunking produced 2 events for 5 words @3",
          len(dialogues) == 2)
    for d in dialogues:
        n_words = len(d.split(",,0,0,0,,")[1].replace(r"\N", " ").split())
        check(f"event has <= 3 words ({n_words})", n_words <= 3)
    check("first event starts at the real first-word time",
          ",0:00:00.00," in dialogues[0])
    check("second event starts at word 4's real timestamp (1.2s)",
          ",0:00:01.20," in dialogues[1])

with tempfile.TemporaryDirectory() as td:
    # per-item override on manual captions
    items_edl = validate_edl(
        {"keep": [[0, 60]],
         "captions": [{"text": "plain", "start": 1, "end": 3},
                      {"text": "loud", "start": 5, "end": 7,
                       "style": {"color": "#00FF00", "size": "s"}}]},
        60).model_dump()
    p = caplib.build_ass(items_edl, sty_index, Timeline(items_edl["keep"]),
                         os.path.join(td, "items.ass"))
    content = open(p).read()
    check("override created a second named style",
          "Style: VS1," in content)
    check("override colour green in BBGGRR", "&H0000FF00" in content)
    check("plain item uses Default", ",Default,,0,0,0,,plain" in content)
    check("styled item uses VS1", ",VS1,,0,0,0,,loud" in content)

print("== Cut-before-caption remap (issue 4) ==")
cut_tl = Timeline([[10.0, 20.0]])
with tempfile.TemporaryDirectory() as td:
    remap_edl = validate_edl(
        {"keep": [[10, 20]],
         "captions": [
             {"text": "shifted", "start": 12, "end": 14},   # -> 2..4 out
             {"text": "straddles", "start": 5, "end": 15},  # clipped -> 0..5
             {"text": "gone", "start": 0, "end": 8}]},      # fully cut
        60).model_dump()
    p = caplib.build_ass(remap_edl, sty_index, cut_tl,
                         os.path.join(td, "remap.ass"))
    content = open(p).read()
    check("caption after a cut appears at remapped output time (2s not 12s)",
          "Dialogue: 0,0:00:02.00,0:00:04.00" in content)
    check("caption straddling the cut is clipped to the kept piece",
          "Dialogue: 0,0:00:00.00,0:00:05.00" in content)
    check("fully-cut caption dropped", "gone" not in content)
    check("no caption at source time 12s", "0:00:12" not in content)

# music + volume + ducking remap through the filtergraph (output vs source)
remap_edl2 = validate_edl(
    {"keep": [[10, 20], [40, 50]],
     "volume": [{"start": 12, "end": 14, "gain_db": -6}],
     "captions": None}, 60).model_dump()
tl_r = Timeline(remap_edl2["keep"])
speech_index = {"video": {"duration": 60}, "words": [],
                "sentences": [{"t0": 41.0, "t1": 43.0}]}   # out: 11..13
g_r = build_filtergraph(remap_edl2, 60.0, True, tl_r, None,
                        [(1, {"storage_key": "music/1/a.mp3", "start": 5.0,
                              "end": 18.0, "gain_db": -18, "duck": True}, 120.0)],
                        speech_index, preview=False)
check("volume stays in SOURCE time (pre-trim)",
      "volume=-6.0dB:enable='between(t,12.00,14.00)'" in g_r)
check("music positioned in OUTPUT time (adelay 5000)",
      ",adelay=5000:all=1" in g_r)
check("duck window remapped source 41-43 -> output 11-13",
      "between(t,11.00,13.00)" in g_r)

print("== Sentence caps (issue 6) ==")
run_on = [Word(w=f"w{i}", t0=i * 0.4, t1=i * 0.4 + 0.3) for i in range(13)]
sents = group_sentences(run_on)
check("13 unpunctuated words split into 2 sentences", len(sents) == 2)
check("no sentence over 12 words",
      max(s.wi1 - s.wi0 + 1 for s in sents) <= 12)

slow = [Word(w=f"s{i}", t0=i * 1.4, t1=i * 1.4 + 1.35) for i in range(6)]
sents = group_sentences(slow)
check("long-duration speech split by the 6s cap",
      all(s.t1 - s.t0 <= 6.0 for s in sents) and len(sents) >= 2)

gappy = [Word(w="a", t0=0.0, t1=0.3), Word(w="b", t0=1.05, t1=1.3),
         Word(w="c", t0=1.4, t1=1.7)]
sents = group_sentences(gappy)
check("0.75s pause splits a sentence",
      len(sents) == 2 and sents[0].text == "a")

print("== Word-boundary protection ==")
import audit                                                  # noqa: E402
import agent_tools                                            # noqa: E402
from agent_loop import _reply_violations                      # noqa: E402
from agent_tools import (get_words, get_transcript,           # noqa: E402
                         merge_caption_style, _parse_partial_style)


class StubCtx:
    def __init__(self, index, duration):
        self.index = index
        self.duration = duration

    def clamp(self, t):
        return round(min(max(float(t), 0.0), self.duration), 2)


check("subtract middle", audit.subtract_spans([[0, 10]], [[2, 3]]) ==
      [(0.0, 2.0), (3.0, 10.0)])
check("subtract across spans",
      audit.subtract_spans([[0, 10], [20, 30]], [[5, 25]]) ==
      [(0.0, 5.0), (25.0, 30.0)])
check("subtract everything", audit.subtract_spans([[2, 3]], [[0, 10]]) == [])

WORD = {"w": "ridiculous", "t0": 28.33, "t1": 29.21}
words_r3 = [{"w": "is", "t0": 27.9, "t1": 28.1}, WORD]
sil_r3 = [[26.5, 27.8]]
hits = audit.midword_boundaries([[0.0, 28.81]], words_r3, 60.0)
check("28.81 lands inside 'ridiculous'",
      len(hits) == 1 and hits[0]["word"] == "ridiculous")
check("word-edge boundary is clean",
      audit.midword_boundaries([[0.0, 28.33]], words_r3, 60.0) == [])
check("video-end boundary excluded",
      audit.midword_boundaries([[0.0, 60.0]], words_r3, 60.0) == [])
warn = audit.boundary_warning_lines([[0.0, 28.81]], words_r3, sil_r3, 60.0)
check("warning names the word and both edges",
      "ridiculous" in warn[0] and "28.33 (word start)" in warn[0]
      and "29.21 (word end)" in warn[0])
check("warning offers the silence midpoint", "27.15" in warn[0])

# Round 100: snapped edges carry breath padding — whisper's word t1 runs
# early, so ending exactly AT it audibly clips the final consonant. End =
# word end + 0.12 (clamped to the next word), start = word start - 0.05
# (clamped to the previous word's end).
check("snap: keep end moves outward past the word end with breath",
      audit.snap_keep_to_words([[0.0, 28.81]], words_r3, 60.0) ==
      [[0.0, 29.33]])
check("snap: keep start moves outward with lead-in, clamped off 'is'",
      audit.snap_keep_to_words([[28.81, 40.0]], words_r3, 60.0) ==
      [[28.28, 40.0]])
check("snap merges spans that now overlap",
      audit.snap_keep_to_words([[0.0, 28.81], [28.9, 40.0]], words_r3, 60.0)
      == [[0.0, 40.0]])

idx_r3 = {"silences": [[0.0, 2.83]],
          "sentences": [
              {"id": "s1", "t0": 0.5, "t1": 1.5, "text": "hello world"},
              {"id": "s5", "t0": 6.33, "t1": 8.13, "text": "hello world"}]}
w = audit.regression_warnings([[2.83, 60.0]], [[0.0, 60.0]], idx_r3)
check("re-included leading silence flagged",
      w and "re-includes 0.00-2.83" in w[0] and "leading silence" in w[0])
w = audit.regression_warnings([[0.0, 6.0]], [[0.0, 8.2]], idx_r3)
check("re-included duplicate sentence flagged",
      w and "s5 is a verbatim duplicate of s1" in w[0])
check("no warning when nothing re-included",
      audit.regression_warnings([[0.0, 60.0]], [[0.0, 30.0]], idx_r3) == [])

print("== get_words ==")
# Round 35: the 60s hard window is gone — any range is allowed, bounded by
# a word-count cap with an honest truncation tail instead.
long_words = [{"w": f"w{i}", "t0": i, "t1": i + 0.4} for i in range(100)]
sctx = StubCtx({"words": long_words,
                "sentences": [{"id": "s1", "t0": 0, "t1": 3,
                               "text": "w0 w1 w2"}]}, 120.0)
r = get_words(sctx, 0, 120)
check("full-range window allowed now", "w99" in r
      and not r.startswith("REJECTED"))
many = [{"w": f"w{i}", "t0": i * 0.2, "t1": i * 0.2 + 0.1}
        for i in range(500)]
mctx = StubCtx({"words": many, "sentences": []}, 120.0)
r = get_words(mctx, 0, 120)
check("over-cap word count truncates honestly",
      "w399" in r and "w450" not in r and "more words" in r)
r = get_words(sctx, 10, 20)
check("word timings returned", "10.00-10.40 w10" in r)
check("get_transcript points at get_words",
      "get_words" in get_transcript(sctx, 0, 5))

print("== Reply honesty detectors ==")
LIE = ("Cuts applied at the 23.91 silence midpoint and the final phrase is "
       "preserved. Captions are now red (#FF0000). Preview rendered.")
v = _reply_violations(LIE, wrote=False, previewed=False)
check("turn-4 lie trips both detectors", len(v) == 2)
v = _reply_violations("The EDL didn't change — captions were already "
                      "word-timed.", wrote=True, previewed=True)
check("denial after real writes trips the deny detector", len(v) == 1)
check("honest 'nothing was changed' is clean",
      _reply_violations("I couldn't find that phrase, so nothing was "
                        "changed.", wrote=False, previewed=False) == [])
check("honest 'no preview was rendered' is clean",
      _reply_violations("No preview was rendered because the EDL is "
                        "unchanged.", wrote=False, previewed=False) == [])
check("honest summary after real writes is clean",
      _reply_violations("Removed the dead air; preview rendered on the "
                        "right.", wrote=True, previewed=True) == [])

print("== set_caption_style merge ==")
p = _parse_partial_style({"color": "#ff0000"})
check("partial style keeps only provided keys", p == {"color": "#FF0000"})
check("unknown style field rejected",
      isinstance(_parse_partial_style({"font": "arial"}), str))
merged = merge_caption_style({"mode": "from_transcript",
                              "max_words_per_caption": 3,
                              "style": {"position": "top"}},
                             {"color": "#FF0000"})
check("merge preserves max_words + position",
      merged["max_words_per_caption"] == 3 and
      merged["style"] == {"position": "top", "color": "#FF0000"})
merged = merge_caption_style([{"text": "a", "start": 0, "end": 1,
                               "style": {"size": "l"}},
                              {"text": "b", "start": 2, "end": 3}],
                             {"color": "#00FF00"})
check("manual items each get the patch, overrides kept",
      merged[0]["style"] == {"size": "l", "color": "#00FF00"} and
      merged[1]["style"] == {"color": "#00FF00"})

print("== No-op detection (issue 3) ==")
a = validate_edl({"keep": [[0, 30], [40, 60]],
                  "captions": {"mode": "from_transcript"}}, 60).model_dump()
b = validate_edl({"captions": {"mode": "from_transcript"},
                  "keep": [[40, 60], [0, 30]]}, 60).model_dump()
check("identical EDLs (different key/segment order) have equal signatures",
      edl_signature(a) == edl_signature(b))
c = validate_edl({"keep": [[0, 30], [40, 60]],
                  "captions": {"mode": "from_transcript",
                               "max_words_per_caption": 3}}, 60).model_dump()
check("real change alters the signature",
      edl_signature(a) != edl_signature(c))

print("== Output frame (round 4, issue 1) ==")
from renderer import frame_dims                               # noqa: E402

check("9:16 from 1080p landscape", frame_dims(1920, 1080, "9:16")
      == (1080, 1920))
check("16:9 from 1080p is identity", frame_dims(1920, 1080, "16:9")
      == (1920, 1080))
check("1:1 from 1080p", frame_dims(1920, 1080, "1:1") == (1080, 1080))
check("4:5 from 1080p", frame_dims(1920, 1080, "4:5") == (1080, 1350))
check("9:16 from a square source caps at the source long side",
      frame_dims(1000, 1000, "9:16") == (562, 1000))
check("source ratio untouched", frame_dims(1280, 720, None) == (1280, 720))
w_odd, h_odd = frame_dims(1281, 721, None)
check("odd dims rounded even", w_odd % 2 == 0 and h_odd % 2 == 0)

f_edl = validate_edl({"keep": [[0, 60]],
                      "frame": {"ratio": "9:16", "mode": "crop"}},
                     60).model_dump()
check("frame survives validation", f_edl["frame"]["ratio"] == "9:16")
check("explicit source frame normalizes to None",
      validate_edl({"keep": [[0, 60]],
                    "frame": {"ratio": "source"}}, 60).model_dump()["frame"]
      is None)
expect_reject("bad ratio", {"keep": [[0, 60]],
                            "frame": {"ratio": "3:7"}}, 60)
check("describe mentions the frame",
      "frame 9:16 (crop)" in describe_edl(f_edl, 60))

old_dump = {"keep": [[0.0, 30.0]], "captions": None, "music": [],
            "volume": []}   # what a pre-round-4 EDL row looks like
new_dump = validate_edl({"keep": [[0, 30]]}, 60).model_dump()
check("old EDL rows compare NO CHANGE against new dumps (frame/inserts keys)",
      edl_signature(old_dump) == edl_signature(new_dump))

print("== Inserts + voiceover validation (round 4, issue 4) ==")
ins_edl = validate_edl(
    {"keep": [[0, 10], [20, 30]],
     "inserts": [{"id": "ins1", "asset_key": "clips/1/a.mp4",
                  "kind": "video", "at_output_s": 10.0, "duration_s": 2.0}],
     "voiceover": [{"id": "vo1", "asset_key": "music/1/v.mp3",
                    "start_output_s": 5.0}]}, 60).model_dump()
check("insert at a boundary passes", ins_edl["inserts"][0]["at_output_s"]
      == 10.0)
check("voiceover default gain/duck",
      ins_edl["voiceover"][0]["gain_db"] == 0.0 and
      ins_edl["voiceover"][0]["duck_others"] is True)
check("describe mentions inserts + voiceover",
      "inserts x1 (+2.0s)" in describe_edl(ins_edl, 60) and
      "voiceover x1" in describe_edl(ins_edl, 60))
expect_reject("insert off-boundary",
              {"keep": [[0, 10], [20, 30]],
               "inserts": [{"id": "i", "asset_key": "k", "kind": "image",
                            "at_output_s": 5.0, "duration_s": 3.0}]}, 60)
expect_reject("duplicate insert ids",
              {"keep": [[0, 10]],
               "inserts": [
                   {"id": "i", "asset_key": "k", "kind": "image",
                    "at_output_s": 0.0, "duration_s": 3.0},
                   {"id": "i", "asset_key": "k2", "kind": "image",
                    "at_output_s": 10.0, "duration_s": 3.0}]}, 60)
expect_reject("voiceover past the program end",
              {"keep": [[0, 10]],
               "voiceover": [{"id": "v", "asset_key": "k",
                              "start_output_s": 55.0}]}, 60)
check("music validated against the PROGRAM duration (keep + inserts)",
      validate_edl({"keep": [[0, 10]],
                    "inserts": [{"id": "i", "asset_key": "k",
                                 "kind": "image", "at_output_s": 10.0,
                                 "duration_s": 5.0}],
                    "music": [{"storage_key": "m", "start": 0,
                               "end": 14.0}]}, 60)
      .model_dump()["music"][0]["end"] == 14.0)

print("== Timeline with inserts (both directions) ==")
tli = Timeline([[0, 10], [20, 30]],
               [{"at_output_s": 10.0, "duration_s": 5.0}])
check("insert extends the program", tli.out_duration == 25.0)
check("src before the insert unshifted", tli.src_to_out(5.0) == 5.0)
check("src after the insert shifted by its duration",
      tli.src_to_out(25.0) == 20.0)
check("out inside main maps back", tli.out_to_src(5.0) == 5.0)
check("out inside the INSERT maps to None", tli.out_to_src(12.0) is None)
check("out after the insert maps back shifted", tli.out_to_src(20.0) == 25.0)
check("insert final position", tli.insert_positions() == [(10.0, 5.0)])
tli0 = Timeline([[0, 10]], [{"at_output_s": 0.0, "duration_s": 3.0}])
check("insert at 0 shifts everything", tli0.src_to_out(0.0) == 3.0 and
      tli0.out_to_src(1.0) is None and tli0.out_to_src(4.0) == 1.0)
check("kept words shift around an insert",
      Timeline([[0, 10]], [{"at_output_s": 0.0, "duration_s": 3.0}])
      .kept_words([{"w": "hi", "t0": 1.0, "t1": 1.4}])[0]["t0"] == 4.0)

print("== Filtergraph with frame + insert + voiceover ==")
edl_i = validate_edl(
    {"keep": [[0, 10], [20, 30]],
     "frame": {"ratio": "9:16", "mode": "crop"},
     "inserts": [{"id": "ins1", "asset_key": "images/1/a.png",
                  "kind": "image", "at_output_s": 10.0,
                  "duration_s": 3.0}]}, 60).model_dump()
tl_i = Timeline(edl_i["keep"], edl_i["inserts"])
g_i = build_filtergraph(
    edl_i, 60.0, True, tl_i, None, [], index, preview=False,
    W=720, H=1280, fps=30.0, frame_mode="crop",
    insert_inputs=[(2, edl_i["inserts"][0], False)],
    vo_inputs=[(3, {"id": "vo1", "asset_key": "m", "start_output_s": 1.0,
                    "gain_db": 0.0, "duck_others": True}, 4.0)],
    silence_idx=1)
check("every block normalized to the frame",
      g_i.count("scale=720:1280:force_original_aspect_ratio=increase,"
                "crop=720:1280") == 3)
check("insert spliced between the segments",
      "[v_seg0][a_seg0][v_ins0][a_ins0][v_seg1][a_seg1]concat=n=3:v=1:a=1"
      in g_i)
check("image insert audio comes from the anullsrc slice",
      "[sil0]atrim=start=0:end=3.000" in g_i)
check("program audio ducks -12dB under the voiceover window",
      "volume=-12.0dB:enable='between(t,1.00,5.00)'" in g_i)
check("voiceover delayed to its output position and mixed",
      ",adelay=1000:all=1" in g_i and "amix=inputs=2" in g_i)

g_pb = build_filtergraph(
    validate_edl({"keep": [[0, 10]],
                  "frame": {"ratio": "1:1", "mode": "pad_blur"}},
                 60).model_dump(),
    60.0, True, Timeline([[0, 10]]), None, [], index, preview=False,
    W=720, H=720, fps=30.0, frame_mode="pad_blur")
check("pad_blur builds the blurred-backdrop overlay",
      "boxblur=20" in g_pb and "overlay=(W-w)/2:(H-h)/2" in g_pb)
g_pad = build_filtergraph(
    validate_edl({"keep": [[0, 10]]}, 60).model_dump(),
    60.0, True, Timeline([[0, 10]]), None, [], index, preview=False,
    W=720, H=720, fps=30.0, frame_mode="pad")
check("pad mode letterboxes with centered black bars",
      "pad=720:720:(ow-iw)/2:(oh-ih)/2:color=black" in g_pad)

print("== Filtergraph: canvas program (no main video) ==")
# One generated image, 3s, on a 9:16 canvas — the image IS the whole program.
cv_edl = validate_edl(
    {"keep": [], "canvas": {"width": 1080, "height": 1920, "fps": 30},
     "inserts": [{"id": "i1", "asset_key": "generated/p/a.png",
                  "kind": "image", "at_output_s": 0, "duration_s": 3.0}]}
).model_dump()
cv_tl = Timeline(cv_edl["keep"], cv_edl["inserts"])
g_cv = build_filtergraph(
    cv_edl, cv_tl.out_duration, False, cv_tl, None, [], {}, preview=False,
    W=1080, H=1920, fps=30.0, frame_mode=None,
    insert_inputs=[(1, cv_edl["inserts"][0], False)], silence_idx=0)
check("canvas program never references a main video input [0:v]",
      "0:v" not in g_cv)
check("canvas program builds no main-audio [asrc] chain", "[asrc]" not in g_cv)
check("canvas single insert is the whole concat",
      "[v_ins0][a_ins0]concat=n=1:v=1:a=1[vc][ac]" in g_cv)
check("canvas image insert draws silence from the anullsrc",
      "[sil0]atrim=start=0:end=3.000" in g_cv and "[0:a]anull[sil0]" in g_cv)
check("canvas insert normalized to the canvas frame",
      "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
      in g_cv)

# Two clips back-to-back on a canvas, plus one library sfx.
cv2_edl = validate_edl(
    {"keep": [], "canvas": {"width": 1920, "height": 1080},
     "inserts": [{"id": "a", "asset_key": "video_clip/p/x.mp4", "kind": "video",
                  "at_output_s": 0, "duration_s": 4.0},
                 {"id": "b", "asset_key": "generated/p/y.png", "kind": "image",
                  "at_output_s": 4, "duration_s": 3.0}],
     "sfx": [{"id": "s", "storage_key": "sfx:whoosh", "at": 1.0}]}
).model_dump()
cv2_tl = Timeline(cv2_edl["keep"], cv2_edl["inserts"])
g_cv2 = build_filtergraph(
    cv2_edl, cv2_tl.out_duration, False, cv2_tl, None, [], {}, preview=False,
    W=1920, H=1080, fps=30.0, frame_mode=None,
    insert_inputs=[(1, cv2_edl["inserts"][0], True),
                   (2, cv2_edl["inserts"][1], False)],
    silence_idx=0, sfx_inputs=[(3, cv2_edl["sfx"][0], None)])
check("canvas concatenates both clips in order",
      "[v_ins0][a_ins0][v_ins1][a_ins1]concat=n=2:v=1:a=1[vc][ac]" in g_cv2)
check("canvas program mixes the sfx over the concatenated audio",
      "amix=inputs=2" in g_cv2 and ",adelay=1000:all=1" in g_cv2)

print("== Captions at 9:16 with middle position (issues 1+3) ==")
mid_edl = validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript",
                  "style": {"position": "middle"}}}, 60).model_dump()
check("middle position accepted",
      mid_edl["captions"]["style"]["position"] == "middle")
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(mid_edl, sty_index, Timeline(mid_edl["keep"]),
                         os.path.join(td, "mid.ass"), play_res=(1080, 1920))
    content = open(p).read()
    check("PlayRes matches the 9:16 output frame",
          "PlayResX: 1080" in content and "PlayResY: 1920" in content)
    style_row = next(l for l in content.splitlines()
                     if l.startswith("Style: Default"))
    fields = style_row.split(",")
    check("Alignment 5 for middle", fields[18] == "5")
    check("middle ignores MarginV (0)", fields[21] == "0")
    # round 7: fonts scale with the LARGER frame factor so 9:16 verticals
    # get readable text (width-only scaling left 'm' at 34px on a 1920-tall
    # frame — ~1.8% of the height).
    check("font scales with frame height on verticals (40 -> 107 @1920/720)",
          fields[2] == "107")
with tempfile.TemporaryDirectory() as td:
    top_edl = validate_edl(
        {"keep": [[0, 60]],
         "captions": {"mode": "from_transcript",
                      "style": {"position": "top"}}}, 60).model_dump()
    p = caplib.build_ass(top_edl, sty_index, Timeline(top_edl["keep"]),
                         os.path.join(td, "top.ass"), play_res=(1080, 1920))
    fields = next(l for l in open(p).read().splitlines()
                  if l.startswith("Style: Default")).split(",")
    check("top MarginV scales with frame height (40 -> 107 @1920/720)",
          fields[21] == "107")

print("== Capabilities digest (issue 2) ==")
digest = agent_tools.capabilities_digest()
for tool_name in agent_tools.WRITE_TOOLS:
    if agent_tools._tool_disabled(tool_name):
        continue    # service-gated tools are covered in their own section
    check(f"digest covers {tool_name}", f"- {tool_name}(" in digest)
check("digest is write-tools only", "get_transcript(" not in digest)

print("== Round-4 honesty: 9:16 fabrication + fallback ==")
from agent_loop import (FALLBACK_REPLY, _nearest_alternative)  # noqa: E402
LIE916 = ("The video is now cropped to 9:16 (1080x1920) for TikTok with "
          "the subject centered. Preview attached.")
v = _reply_violations(LIE916, wrote=False, previewed=False)
check("9:16 fabrication trips edit + render detectors", len(v) == 2)
check("violation names the fabricated claim",
      any("is now cropped" in x for x in v))
v = _reply_violations("Captions are vertically centered now.",
                      wrote=False, previewed=False)
check("middle-position fabrication detected", len(v) == 1)
check("same sentence fine after a real write",
      _reply_violations("Captions are vertically centered now.",
                        wrote=True, previewed=True) == [])
check("fallback text never claims a change",
      _reply_violations(FALLBACK_REPLY, wrote=False, previewed=False) == [])
check("alternative hint for aspect requests",
      "output frame" in _nearest_alternative("make the video 9:16"))
check("alternative hint for caption requests",
      "podcast" in _nearest_alternative("move the captions to the middle")
      and "position" in _nearest_alternative("captions in a cool font"))
check("no hint when nothing matches",
      _nearest_alternative("do the thing") is None)

print("== Round-6 honesty: audio/volume claims ==")
LIEMUS = ("The music now plays only from 0.0 to 15.0 seconds in the output "
          "timeline and is cut thereafter. Captions remain large and "
          "word-chunked. Rendering preview now.")
v = _reply_violations(LIEMUS, wrote=False, previewed=False)
check("music fabrication trips edit + render detectors", len(v) == 2)
check("violation names the music claim",
      any("music now plays" in x for x in v))
v = _reply_violations("The captions are active and the music volume is "
                      "lowered by 6dB for better speech clarity.",
                      wrote=False, previewed=False)
check("volume-lowered fabrication detected", len(v) == 1)
check("'Rendering preview now' alone is a render claim",
      len(_reply_violations("Rendering preview now.",
                            wrote=True, previewed=False)) == 1)
check("honest offer to change music is clean",
      _reply_violations("I can make the music quieter or remove it — "
                        "which would you like?",
                        wrote=False, previewed=False) == [])
check("music claim fine after a real write",
      _reply_violations("The music is now lowered to -12dB.",
                        wrote=True, previewed=True) == [])
_audio_hint = _nearest_alternative("lower the music volume")
# Assert the CAPABILITY is offered, not one phrasing of it — the previous
# literal "louder/quieter" broke on a reword that still advertised gain.
check("audio hint mentions gain control",
      "louder" in _audio_hint and "quieter" in _audio_hint)

print("== Round-6 music tools ==")
import json                                                   # noqa: E402
import schemas                                                # noqa: E402
from agent_tools import (set_audio_gain, remove_music,        # noqa: E402
                         add_music, set_volume, _frame_context)


class ToolCtx:
    def __init__(self, edl, asset=None, index=None):
        self._edl = {"version": 1, "json": edl}
        self.written = None
        self.db = self
        self.project_id = 1
        self._asset = asset
        # Real ctx always carries the video index; tests default to an empty
        # transcript (so caption honesty warnings fire — asserted below).
        self.index = index if index is not None else {"words": []}
        # These mocks all stand in for main-video edits (they carry a keep
        # list); the canvas-program path is exercised by its own tests below.
        self.has_main_video = True

    def latest_edl(self):
        return self._edl

    def clamp(self, value):
        return round(float(value), 3)

    def write_edl(self, edl, desc):
        self.written = edl
        return f"EDL v1 -> v2: {desc}"

    def run(self, fn, *a, **k):          # stands in for ctx.db.run
        return self._asset

MUS_EDL = {"keep": [[0.0, 30.0]],
           "music": [{"id": "mus1", "storage_key": "music/1/a.mp3",
                      "start": 0.0, "end": 30.0, "gain_db": -18.0,
                      "duck": True}],
           "voiceover": [{"id": "vo1", "asset_key": "music/1/a.mp3",
                          "start_output_s": 0.0, "gain_db": 0.0,
                          "duck_others": True}]}

tctx = ToolCtx(json.loads(json.dumps(MUS_EDL)))
r = set_audio_gain(tctx, "voiceover", "vo1", -12)
check("set_audio_gain lowers the voiceover item",
      tctx.written["voiceover"][0]["gain_db"] == -12.0 and
      "-12.0dB" in r)
tctx = ToolCtx(json.loads(json.dumps(MUS_EDL)))
r = set_audio_gain(tctx, "music", "mus1", -99)
check("set_audio_gain clamps to the gain floor",
      tctx.written["music"][0]["gain_db"] == -60.0)
r = set_audio_gain(ToolCtx(json.loads(json.dumps(MUS_EDL))),
                   "music", "nope", -6)
check("unknown id rejected listing existing ids",
      r.startswith("REJECTED") and "mus1" in r)
check("bad kind rejected",
      set_audio_gain(ToolCtx({}), "speech", "x", -6)
      .startswith("REJECTED"))

volume_ctx = ToolCtx({"keep": [[0.0, 30.0]], "volume": [
    {"start": 0.0, "end": 30.0, "gain_db": -4.0},
]})
set_volume(volume_ctx, 0, 30, 2)
check("set_volume replaces an exact range instead of stacking gain",
      volume_ctx.written["volume"] == [
          {"start": 0.0, "end": 30.0, "gain_db": 2.0}])

volume_ctx = ToolCtx({"keep": [[0.0, 30.0]], "volume": [
    {"start": 0.0, "end": 30.0, "gain_db": -4.0},
]})
set_volume(volume_ctx, 10, 20, -8)
check("set_volume splits older automation around the replaced window",
      volume_ctx.written["volume"] == [
          {"start": 0.0, "end": 10.0, "gain_db": -4.0},
          {"start": 10.0, "end": 20.0, "gain_db": -8.0},
          {"start": 20.0, "end": 30.0, "gain_db": -4.0}])

set_volume(volume_ctx, 8, 22, 0)
check("set_volume 0dB clears automation inside the requested window",
      volume_ctx.written["volume"] == [
          {"start": 0.0, "end": 8.0, "gain_db": -4.0},
          {"start": 22.0, "end": 30.0, "gain_db": -4.0}])

tctx = ToolCtx(json.loads(json.dumps(MUS_EDL)))
r = remove_music(tctx, "mus1")
check("remove_music removes the bed",
      tctx.written["music"] == [] and "removed music mus1" in r)
r = remove_music(ToolCtx(json.loads(json.dumps(MUS_EDL))), "musX")
check("remove_music unknown id is a no-op that lists existing",
      not r.startswith("REJECTED") and "already absent" in r and "mus1" in r)

tctx = ToolCtx(json.loads(json.dumps(MUS_EDL)))
tctx._asset = {"kind": "music", "storage_key": "music/1/a.mp3", "meta": {}}
r = add_music(tctx, "music/1/a.mp3", 0, 15)
check("add_music assigns the next id",
      any(m.get("id") == "mus2" for m in tctx.written["music"]))
check("add_music warns when the file is also a voiceover",
      "WARNING" in r and "vo1" in r and "TWICE" in r)

print("== Round-6 letterbox-aware self-check ==")
check("pad frame context flags letterboxing as expected",
      "letterboxed" in _frame_context({"frame": {"ratio": "9:16",
                                                 "mode": "pad"}})
      and "EXPECTED" in _frame_context({"frame": {"ratio": "9:16",
                                                  "mode": "pad"}}))
check("pad_blur mentions blurred bars",
      "blurred" in _frame_context({"frame": {"ratio": "1:1",
                                             "mode": "pad_blur"}}))
check("crop frame context mentions the crop",
      "center-cropped to 9:16" in
      _frame_context({"frame": {"ratio": "9:16", "mode": "crop"}}))
check("no frame -> no context", _frame_context({}) == "")

print("== Round-6 MusicItem ids ==")
mus_ok = {"keep": [[0.0, 30.0]],
          "music": [{"storage_key": "m.mp3", "start": 0, "end": 10},
                    {"id": "mus1", "storage_key": "m.mp3",
                     "start": 10, "end": 20}]}
validated = schemas.validate_edl(mus_ok, 30.0)
check("legacy id-less music items still validate",
      validated.music[0].id is None and validated.music[1].id == "mus1")
try:
    schemas.validate_edl(
        {"keep": [[0.0, 30.0]],
         "music": [{"id": "mus1", "storage_key": "a", "start": 0, "end": 5},
                   {"id": "mus1", "storage_key": "b", "start": 5,
                    "end": 10}]}, 30.0)
    check("duplicate music ids rejected", False)
except schemas.EDLValidationError:
    check("duplicate music ids rejected", True)
old_dump = schemas.validate_edl(
    {"keep": [[0.0, 30.0]],
     "music": [{"storage_key": "m.mp3", "start": 0, "end": 10}]},
    30.0).model_dump()
check("id-less music dump stays signature-stable (id=None stripped)",
      schemas.edl_signature(old_dump) == schemas.edl_signature(
          {"keep": [[0.0, 30.0]],
           "music": [{"storage_key": "m.mp3", "start": 0.0, "end": 10.0,
                      "gain_db": -18.0, "duck": True}]}))

# ─── Round 7: caption sizes/dynamic, kept transcript, repetition audit ───────

print("== Caption xl + vertical sizing (round 7) ==")
xl_edl = schemas.validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript",
                  "style": {"size": "xl"}}}, 60).model_dump()
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(xl_edl, sty_index, Timeline(xl_edl["keep"]),
                         os.path.join(td, "xl.ass"))
    fields = next(l for l in open(p).read().splitlines()
                  if l.startswith("Style: Default")).split(",")
    check("size xl accepted and 68px at base res", fields[2] == "68")
    p = caplib.build_ass(xl_edl, sty_index, Timeline(xl_edl["keep"]),
                         os.path.join(td, "xl916.ass"),
                         play_res=(1080, 1920))
    fields = next(l for l in open(p).read().splitlines()
                  if l.startswith("Style: Default")).split(",")
    check("xl on 9:16 1080x1920 is 181px (~9.5% of height)",
          fields[2] == "181")
check("line width budget shrinks on narrow frames (l @1080x1920)",
      caplib.line_chars_for({"size": "l"}, (1080, 1920)) == 13)
check("line width budget stays 42 at base res",
      caplib.line_chars_for({"size": "m"}, (1280, 720)) == 42)

print("== Dynamic word-pop captions (round 7) ==")
dyn_edl = schemas.validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript",
                  "style": {"size": "xl", "dynamic": True}}}, 60).model_dump()
check("dynamic:true survives validation",
      dyn_edl["captions"]["style"]["dynamic"] is True)
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(dyn_edl, sty_index, Timeline(dyn_edl["keep"]),
                         os.path.join(td, "dyn.ass"), play_res=(1080, 1920))
    dialogues = [l for l in open(p).read().splitlines()
                 if l.startswith("Dialogue:")]
    check("dynamic renders one event per word",
          len(dialogues) == len(sty_words))
    check("karaoke: the spoken word pops and lights up (default yellow)",
          all(r"\1c&H4DE1FF&" in d and r"\t(0,90" in d for d in dialogues))
    # xl on a 9:16 frame only fits ~2 short words per line — the word group
    # must shrink to the frame instead of wrapping mid-pop (round-8 fix), so
    # the >=3-word group check renders at the base 16:9 res where they fit
    p = caplib.build_ass(dyn_edl, sty_index, Timeline(dyn_edl["keep"]),
                         os.path.join(td, "dyn_wide.ass"))
    wide_dialogues = [l for l in open(p).read().splitlines()
                      if l.startswith("Dialogue:")]
    check("karaoke shows the word group, not bare single words",
          any(len(re.sub(r"\{[^}]*\}", " ", d.split(",,0,0,0,,")[1])
                  .split()) >= 3 for d in wide_dialogues))
sig_a = schemas.edl_signature(schemas.validate_edl(
    {"keep": [[0.0, 30.0]],
     "captions": {"mode": "from_transcript",
                  "style": {"size": "l", "color": "#FFFFFF",
                            "position": "top"}}}, 30.0).model_dump())
sig_b = schemas.edl_signature(
    {"keep": [[0.0, 30.0]],
     "captions": {"mode": "from_transcript", "max_words_per_caption": None,
                  "style": {"size": "l", "color": "#FFFFFF",
                            "position": "top"}}})
check("pre-round-7 caption styles stay signature-stable (dynamic=None "
      "stripped)", sig_a == sig_b)
check("style parser accepts dynamic",
      agent_tools._parse_partial_style({"dynamic": True}) ==
      {"dynamic": True})
check("style parser accepts xl",
      agent_tools._parse_partial_style({"size": "xl"}) == {"size": "xl"})
check("style parser still rejects unknown fields",
      isinstance(agent_tools._parse_partial_style({"font": "Arial"}), str))

print("== Repeated-phrase detection (round 7) ==")
def _mk_words(text, t0=0.0):
    out, t = [], t0
    for w in text.split():
        out.append({"w": w, "t0": round(t, 2), "t1": round(t + 0.3, 2)})
        t += 0.4
    return out

rep_words = _mk_words(
    "we just built the ultimate ai pipeline tool and then "
    "we just built the ultimate ai pipeline tool where you can drop")
reps = agent_tools.find_repeated_phrases(rep_words)
check("repeated phrase detected once (merged, not per-shingle)",
      len(reps) == 1)
check("repeat reports both program times",
      len(reps[0][1]) == 2 and reps[0][1][0] < reps[0][1][1])
check("repeat text is the merged long phrase",
      "we just built the ultimate ai pipeline tool" in reps[0][0])
check("unique text has no repeats",
      agent_tools.find_repeated_phrases(_mk_words(
          "every word here is different from all of the other ones "
          "nothing repeats in this sentence at all today")) == [])

print("== get_kept_transcript (round 7) ==")
class KeptCtx(ToolCtx):
    def __init__(self, edl, words):
        super().__init__(edl)
        self.index = {"words": words,
                      "video": {"duration": 60.0}}

kctx = KeptCtx({"keep": [[0.0, 10.0], [20.0, 30.0]], "inserts": []},
               rep_words)
out = agent_tools.get_kept_transcript(kctx)
check("kept transcript header names the EDL version",
      out.startswith("Program transcript of EDL v1"))
check("kept transcript lines carry program + source spans",
      "| src " in out)
check("kept transcript flags surviving repetitions",
      "POSSIBLE REPETITIONS" in out and
      "we just built the ultimate ai pipeline tool" in out)
kctx2 = KeptCtx({"keep": [[0.0, 4.0]], "inserts": []}, rep_words)
out2 = agent_tools.get_kept_transcript(kctx2)
check("no false repetition flag when only one take survives",
      "No repeated phrases detected" in out2)
check("kept transcript maps cut source times away",
      "20.00" not in out2)

print("== Transcript budget (round 7) ==")
check("default tool cap still truncates at 12k",
      len(agent_tools._cap("x" * 20000)) < 13000)
check("transcript budget keeps 20k chars intact",
      agent_tools._cap("x" * 20000,
                       budget=agent_tools.config.TRANSCRIPT_CHAR_BUDGET)
      == "x" * 20000)

# ─── Round 8: source-audio guard, mid-take inserts, effects, karaoke ────────

print("== Round-8 source-audio can never masquerade as music ==")
tctx = ToolCtx(json.loads(json.dumps(MUS_EDL)))
tctx._asset = {"kind": "audio", "storage_key": "audio/1/deadbeef.wav",
               "meta": {}, "id": 5}
r = add_music(tctx, "audio/1/deadbeef.wav", 0, 15)
check("add_music rejects the extracted source audio, explaining why",
      r.startswith("REJECTED") and "OWN extracted audio" in r
      and tctx.written is None)
r = agent_tools._resolve_media_asset(tctx, "audio/1/deadbeef.wav",
                                     ("music",))[1]
check("voiceover/insert resolution rejects it too",
      r and "OWN extracted" in r)

print("== Round-8 insert_media: mid-take split + clip window ==")


class InsCtx(ToolCtx):
    def __init__(self, edl, asset, words):
        super().__init__(edl, asset)
        self.index = {"words": words, "video": {"duration": 60.0}}
        self.workdir = "/tmp"


CLIP = {"kind": "video_clip", "storage_key": "clips/1/rec.mp4",
        "duration_s": 522.5, "meta": {"filename": "rec.mp4"}, "id": 9}
ins_words = [{"w": "mid", "t0": 5.5, "t1": 5.8}]
seq_ctx = InsCtx({"keep": [[0.0, 60.0]], "inserts": []}, CLIP, ins_words)
seq_ctx.canvas_ratio = "16:9"
seq_r = agent_tools.start_media_sequence(
    seq_ctx, "clips/1/rec.mp4", duration_s=4.0, clip_start_s=12.0)
check("start_media_sequence atomically replaces main footage with a canvas clip",
      seq_r.startswith("EDL v1 -> v2") and seq_ctx.written["keep"] == []
      and seq_ctx.written["canvas"] and len(seq_ctx.written["inserts"]) == 1
      and seq_ctx.written["inserts"][0]["source_start_s"] == 12.0)
ictx = InsCtx({"keep": [[2.67, 9.29]], "inserts": []}, CLIP, ins_words)
r = agent_tools.insert_media(ictx, "clips/1/rec.mp4", 3.0,
                             duration_s=2.5, clip_start_s=120.0)
check("mid-take insert splits the keep segment instead of snapping to 0",
      ictx.written["keep"] == [[2.67, 5.8], [5.8, 9.29]])
check("insert sits on the new mid-take boundary",
      ictx.written["inserts"][0]["at_output_s"] == 3.13)
check("clip window recorded (source_start_s)",
      ictx.written["inserts"][0]["source_start_s"] == 120.0)
check("diff explains the split at a word edge",
      "split the take at source 5.8s" in r and "clip 120.0-122.5s" in r)
check("the split EDL passes full validation (boundary backstop)",
      schemas.validate_edl(ictx.written, 60.0)
      .inserts[0].at_output_s == 3.13)

ictx2 = InsCtx({"keep": [[2.67, 9.29]], "inserts": []}, CLIP, ins_words)
r = agent_tools.insert_media(ictx2, "clips/1/rec.mp4", 3.0)
check("long clips can be inserted whole without a keyword gate",
      r.startswith("EDL v1 -> v2")
      and ictx2.written["inserts"][0]["duration_s"] == 522.5
      and ictx2.written["inserts"][0].get("source_start_s") is None)
r = agent_tools.insert_media(ictx2, "clips/1/rec.mp4", 3.0,
                             duration_s=5.0, clip_start_s=520.0)
check("window past the end of the clip is clamped to remaining length",
      r.startswith("EDL") and "used 2.5s" in r
      and ictx2.written["inserts"][-1]["duration_s"] == 2.5)
ictx3 = InsCtx({"keep": [[2.67, 9.29]], "inserts": []}, CLIP, ins_words)
agent_tools.insert_media(ictx3, "clips/1/rec.mp4", 0.1, duration_s=2.0,
                         clip_start_s=10.0)
check("positions near a boundary use it (no needless split)",
      ictx3.written["keep"] == [[2.67, 9.29]] and
      ictx3.written["inserts"][0]["at_output_s"] == 0.0)

# insert_media on a project with NO main video mints a canvas program whose
# frame matches the placed image, and the result is a valid canvas EDL.
GEN_IMG = {"kind": "image_ref", "storage_key": "generated/1/a.png",
           "width": 1080, "height": 1920,
           "meta": {"filename": "generated-1.png"}, "id": 11}


class CanvasInsCtx(ToolCtx):
    def __init__(self):
        super().__init__({"keep": [], "canvas": None}, GEN_IMG)
        self.has_main_video = False
        self.index = {}
        self.canvas_ratio = "16:9"
        self.workdir = "/tmp"


cictx = CanvasInsCtx()
r_cv = agent_tools.insert_media(cictx, "generated/1/a.png", 0.0, duration_s=3.0,
                                motion="zoom_in")
check("insert on a no-video project builds a canvas program",
      cictx.written is not None and cictx.written["keep"] == []
      and cictx.written["canvas"]["width"] == 1080
      and cictx.written["canvas"]["height"] == 1920)
check("the placed image is the program's first insert",
      cictx.written["inserts"][0]["asset_key"] == "generated/1/a.png"
      and cictx.written["inserts"][0]["motion"] == "zoom_in")
check("the canvas program validates and runs 3s",
      program_duration(
          schemas.validate_edl(cictx.written).model_dump()) == 3.0)


# Fix: the FIRST placed asset replaces the seeded DEFAULT canvas with one that
# matches its aspect — a vertical clip on a no-video project must not pillar-box.
class CanvasSeededCtx(ToolCtx):
    def __init__(self):
        super().__init__({"keep": [], "canvas": {"width": 1920, "height": 1080,
                          "fps": 30.0, "bg_color": "#000000"}}, GEN_IMG)
        self.has_main_video = False
        self.index = {}
        self.canvas_ratio = "16:9"
        self.workdir = "/tmp"


cs = CanvasSeededCtx()
agent_tools.insert_media(cs, "generated/1/a.png", 0.0, duration_s=3.0)
check("first placed asset overrides the seeded default canvas aspect",
      cs.written["canvas"]["width"] == 1080
      and cs.written["canvas"]["height"] == 1920)

# Fix: a canvas program's aspect is fixed by the canvas, so set_frame must be
# rejected (otherwise the agent claims a reframe the renderer silently drops).
expect_reject("canvas rejects set_frame (aspect fixed by the canvas)",
              {"keep": [], "canvas": {"width": 1080, "height": 1080},
               "inserts": [{"id": "i", "asset_key": "k", "kind": "image",
                            "at_output_s": 0, "duration_s": 3.0}],
               "frame": {"ratio": "9:16", "mode": "crop"}}, None)

# (AI sound generation is deleted, 2026-08-08 — real sounds are fetched
# from the web instead: search_sfx/fetch_sfx, gated on SFX_SEARCH_ENABLED.)

check("validate strips source_start_s from images and zero offsets",
      schemas.validate_edl(
          {"keep": [[0, 10]],
           "inserts": [{"id": "i1", "asset_key": "k", "kind": "image",
                        "at_output_s": 0.0, "duration_s": 3.0,
                        "source_start_s": 4.0},
                       {"id": "i2", "asset_key": "k", "kind": "video",
                        "at_output_s": 10.0, "duration_s": 3.0,
                        "source_start_s": 0.0}]}, 60)
      .model_dump()["inserts"][0]["source_start_s"] is None)
expect_reject("negative source_start_s",
              {"keep": [[0, 10]],
               "inserts": [{"id": "i", "asset_key": "k", "kind": "video",
                            "at_output_s": 0.0, "duration_s": 3.0,
                            "source_start_s": -2.0}]}, 60)

print("== Round-8 effects: schema + tools ==")
fx_edl = schemas.validate_edl(
    {"keep": [[0, 20]],
     "effects": {"grade": "vibrant",
                 "zooms": [{"id": "zm1", "start": 2, "end": 4,
                            "strength": 0.3}],
                 "fade_out_s": 0.8}}, 60).model_dump()
check("effects survive validation",
      fx_edl["effects"]["grade"] == "vibrant" and
      fx_edl["effects"]["zooms"][0]["strength"] == 0.3)
check("describe mentions the effects",
      "grade vibrant" in describe_edl(fx_edl, 60) and
      "zoom x1" in describe_edl(fx_edl, 60) and
      "fade out" in describe_edl(fx_edl, 60))
# Round 35: out-of-range strengths/fades CLAMP instead of rejecting (the
# cap-removal policy: validation trims taste values, rejects only the
# impossible).
_zc = validate_edl({"keep": [[0, 20]],
                    "effects": {"zooms": [{"id": "z", "start": 0, "end": 2,
                                           "strength": 9.0}]}}, 60
                   ).model_dump()
check("zoom strength clamps to 4.5 (the round-76 ceiling)",
      _zc["effects"]["zooms"][0]["strength"] == 4.5)
_fc = validate_edl({"keep": [[0, 20]], "effects": {"fade_in_s": 30}}, 60
                   ).model_dump()
check("fade clamps to 10s", _fc["effects"]["fade_in_s"] == 10.0)
check("all-empty effects normalize away (signature-stable with old EDLs)",
      schemas.edl_signature(schemas.validate_edl(
          {"keep": [[0.0, 20.0]], "effects": {"zooms": []}}, 60)
          .model_dump())
      == schemas.edl_signature(schemas.validate_edl(
          {"keep": [[0.0, 20.0]]}, 60).model_dump()))

tctx = ToolCtx({"keep": [[0.0, 20.0]]})
r = agent_tools.set_color_grade(tctx, "warm")
check("set_color_grade writes the preset",
      tctx.written["effects"]["grade"] == "warm" and "warm" in r)
check("set_color_grade rejects unknown presets listing the real ones",
      agent_tools.set_color_grade(ToolCtx({}), "sepia")
      .startswith("REJECTED"))
tctx = ToolCtx({"keep": [[0.0, 20.0]]})
agent_tools.add_zoom(tctx, 2, 4, strength=9.0, cx=0.5, cy=0.5)
check("add_zoom clamps strength and assigns an id",
      tctx.written["effects"]["zooms"][0]["strength"] == 4.5 and
      tctx.written["effects"]["zooms"][0]["id"] == "zm1")
zctx = ToolCtx({"keep": [[0.0, 20.0]],
                "effects": {"zooms": [{"id": "zm1", "start": 2.0,
                                       "end": 4.0, "strength": 0.25}]}})
r = agent_tools.remove_zoom(zctx, "zm9")
check("remove_zoom unknown id is a no-op that lists existing",
      not r.startswith("REJECTED") and "zm1" in r)
agent_tools.remove_zoom(zctx, "zm1")
check("remove_zoom removes it", zctx.written["effects"]["zooms"] == [])
tctx = ToolCtx({"keep": [[0.0, 20.0]]})
agent_tools.set_fades(tctx, fade_in_s=0.5, fade_out_s=99)
check("set_fades clamps to the 5s ceiling",
      tctx.written["effects"]["fade_in_s"] == 0.5 and
      tctx.written["effects"]["fade_out_s"] == 5.0)
check("set_fades with nothing to do is rejected",
      agent_tools.set_fades(ToolCtx({})).startswith("REJECTED"))

print("== Round-8 effects: filtergraph ==")
fx_tl = Timeline(fx_edl["keep"], [])
g_fx = build_filtergraph(fx_edl, 60.0, True, fx_tl, None, [], index,
                         preview=False, W=720, H=1280, fps=30.0,
                         frame_mode=None)
# Round 91: the vibrant grade is emitted as a baked lutyuv table (gradelut),
# not the literal eq chain — same values per 8-bit input, several times
# cheaper. The graph carries a [vgrade] link either way; on a machine with no
# ffmpeg the bake falls back to the legacy eq string, so accept both forms.
# Perf round: a normalized program grades inside each block (on the fewest
# pixels) instead of after concat, so the table sits in the [segv0] chain.
check("grade filter lands in the graph as a table (or legacy fallback)",
      ("[vgrade]" in g_fx or
       any(seg.startswith("[segv0]") and ("lutyuv=" in seg or "eq=" in seg)
           for seg in g_fx.split(";"))) and
      ("lutyuv=" in g_fx or "eq=saturation=1.35:contrast=1.08" in g_fx))
# The sub-pixel camera (worker/camera.py) replaced zoompan: one perspective
# warp whose zoom is 1 + strength * envelope over the program-time window.
check("zoom becomes a camera window in program time",
      "perspective=" in g_fx and "1+0.3*" in g_fx
      and "gte(ld(9),2)*lt(ld(9),4)" in g_fx)
check("zooms force per-segment normalization to exact frames",
      "scale=720:1280" in g_fx)
check("video fades out at the end of the program",
      "fade=t=out:st=19.20:d=0.80" in g_fx)
check("audio fades with the video",
      "afade=t=out:st=19.20:d=0.80" in g_fx)
g_plain = build_filtergraph(
    validate_edl({"keep": [[0, 10]]}, 60).model_dump(),
    60.0, True, Timeline([[0, 10]]), None, [], index, preview=False,
    W=720, H=720, fps=30.0, frame_mode=None)
check("no effects -> no zoompan/fade in the graph",
      "zoompan" not in g_plain and "fade=" not in g_plain)

print("== Round-8 insert window rendering ==")
win_edl = validate_edl(
    {"keep": [[0, 5], [5, 10]],
     "inserts": [{"id": "ins1", "asset_key": "clips/1/rec.mp4",
                  "kind": "video", "at_output_s": 5.0, "duration_s": 2.5,
                  "source_start_s": 120.0}]}, 60).model_dump()
win_tl = Timeline(win_edl["keep"], win_edl["inserts"])
g_win = build_filtergraph(win_edl, 60.0, True, win_tl, None, [], index,
                          preview=False, W=720, H=720, fps=30.0,
                          frame_mode=None,
                          insert_inputs=[(2, win_edl["inserts"][0], True)],
                          silence_idx=1)
check("insert video window starts at clip_start_s",
      "trim=start=120.000:end=122.500" in g_win)
check("insert audio window matches",
      "atrim=start=120.000:end=122.500" in g_win)

print("== Round-8 karaoke style knobs ==")
check("style parser accepts highlight_color",
      agent_tools._parse_partial_style({"highlight_color": "#FF00AA"}) ==
      {"highlight_color": "#FF00AA"})
check("style parser rejects bad highlight_color hex",
      isinstance(agent_tools._parse_partial_style(
          {"highlight_color": "reddish"}), str))
hl_edl = schemas.validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript",
                  "style": {"dynamic": True,
                            "highlight_color": "#FF0000"}}}, 60).model_dump()
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(hl_edl, sty_index, Timeline(hl_edl["keep"]),
                         os.path.join(td, "hl.ass"))
    check("custom highlight color reaches the karaoke tag (BGR order)",
          r"\1c&H0000FF&" in open(p).read())
check("manual items never get dynamic/highlight written into them",
      agent_tools.merge_caption_style(
          [{"text": "t", "start": 0, "end": 2, "style": None}],
          {"dynamic": True, "highlight_color": "#FF0000",
           "color": "#00FF00"})[0]["style"] == {"color": "#00FF00"})

print("== Round-8 capabilities cover the new tools ==")
digest = agent_tools.capabilities_digest()
for t in ("set_color_grade", "add_zoom", "set_fades", "remove_insert",
          "insert_media"):
    check(f"digest lists {t}", t + "(" in digest)
check("insert_media digest advertises any-position splicing",
      "ANY position" in digest)

print("== Round-8 review fixes: karaoke overlap / width / cap honesty ==")
# fast speech (word starts < 80ms apart) must not produce stacked captions
fast = [{"w": "a", "t0": 1.00, "t1": 1.04},
        {"w": "b", "t0": 1.05, "t1": 1.09},
        {"w": "c", "t0": 1.10, "t1": 1.60}]
evs = caplib.events_dynamic(fast)
check("fast-speech karaoke events never overlap the next",
      all(evs[i]["end"] <= evs[i + 1]["start"] + 1e-9
          for i in range(len(evs) - 1)))
# degenerate zero-duration chunk-final word must not bleed into next chunk
deg = [{"w": "u", "t0": 0.0, "t1": 0.2}, {"w": "v", "t0": 0.2, "t1": 0.4},
       {"w": "x", "t0": 0.5, "t1": 0.5}, {"w": "y", "t0": 0.5, "t1": 0.9}]
evs = caplib.events_dynamic(deg)
check("degenerate chunk-final word never overlaps the next chunk at all",
      all(evs[i]["end"] <= evs[i + 1]["start"] + 1e-9
          for i in range(len(evs) - 1)))
check("events still have positive duration",
      all(e["end"] > e["start"] for e in evs))
# two words at the identical output t0 (cut-seam clamping) -> the sliver
# event is DROPPED, not left overlapping for a stacked frame
same = [{"w": "a", "t0": 3.0, "t1": 3.0}, {"w": "b", "t0": 3.0, "t1": 3.5}]
evs = caplib.events_dynamic(same)
check("identical-t0 words drop the sliver instead of stacking",
      len(evs) == 1 and evs[0]["start"] == 3.0 and
      all(evs[i]["end"] <= evs[i + 1]["start"] + 1e-9
          for i in range(len(evs) - 1)))
# chunks respect the line char budget so pops never move a wrap point
wide = [{"w": "wwwwww", "t0": i * 0.5, "t1": i * 0.5 + 0.3}
        for i in range(6)]
evs = caplib.events_dynamic(wide, line_chars=14)
plain = [re.sub(r"\{[^}]*\}", "", e["text"]) for e in evs]
check("karaoke chunks stay within the line char budget",
      all(len(t) <= 14 for t in plain))
narrow_edl = schemas.validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript",
                  "style": {"dynamic": True, "size": "xl"}}},
    60).model_dump()
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(narrow_edl, sty_index, Timeline(narrow_edl["keep"]),
                         os.path.join(td, "n.ass"), play_res=(608, 1080))
    lines = [ln for ln in open(p) if ln.startswith("Dialogue:")]
    budget = caplib.line_chars_for({"dynamic": True, "size": "xl"},
                                   (608, 1080))
    plain = [re.sub(r"\{[^}]*\}", "", ln.rsplit(",,", 1)[-1]).strip()
             for ln in lines]
    check("9:16 xl karaoke chunks sized to the narrow frame",
          lines and all(len(t) <= budget for t in plain))

# the 4-word karaoke cap is applied to stored state and disclosed
kctx = ToolCtx({"keep": [[0.0, 30.0]]})
r = agent_tools.add_captions(kctx, mode="from_transcript",
                             style={"dynamic": True},
                             max_words_per_caption=8)
check("add_captions clamps karaoke group size in the stored EDL",
      kctx.written["captions"]["max_words_per_caption"] == 6)
check("add_captions discloses the karaoke cap",
      "at most 6 words" in r and "instead of 8" in r)
kctx = ToolCtx({"keep": [[0.0, 30.0]]})
r = agent_tools.add_captions(kctx, mode="from_transcript",
                             max_words_per_caption=8)
check("non-dynamic captions keep the requested group size",
      kctx.written["captions"]["max_words_per_caption"] == 8 and
      "Note" not in r)
kctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": 8, "style": None}})
r = agent_tools.set_caption_style(kctx, {"dynamic": True})
check("set_caption_style clamps stored group size when enabling karaoke",
      kctx.written["captions"]["max_words_per_caption"] == 6)
check("set_caption_style discloses the clamp", "lowered from 8" in r)

print("== Round-8 review fixes: honesty vocabulary + hint routing ==")
import agent_loop as al                                       # noqa: E402
for s in ("Added a vibrant grade, a punch-in on the opening line and a "
          "closing fade to black.",
          "The captions now light up word by word in green.",
          "I've color-graded the video warm and added a fade-out.",
          "The whole video is now graded cinematic.",
          "A punch-in zoom was applied at 0:05 for emphasis.",
          "Karaoke captions are enabled with a green highlight."):
    check(f"EDIT_CLAIM catches effects fabrication: {s[:44]!r}",
          al.EDIT_CLAIM.search(s))
for s in ("No music was added — that file is the video's own voice "
          "recording; attach a real music file and I'll mix it in.",
          "I can set a fade-out at the end and add a vibrant color grade "
          "— want me to go ahead?",
          "I can make the captions karaoke-style where each spoken word "
          "pops and lights up. Want that?",
          # negated / status phrasings the verify pass flagged
          "No grade was applied — the timeline is empty.",
          "No color grade was applied this turn.",
          "No zoom was added this turn because the write failed.",
          "I haven't added a grade yet — want me to?",
          "The tool call failed, so it never applied the grade.",
          "Nothing was added — karaoke captions need a transcript first.",
          "The captions are not karaoke yet — say the word and I'll "
          "switch them.",
          "The captions are still static, not dynamic.",
          "The captions are already karaoke-style, so there was nothing "
          "to change."):
    check(f"honest phrasing passes: {s[:44]!r}",
          not al._reply_violations(s, wrote=False, previewed=False) or
          al.DENY_CLAIM.search(s))
check("bare-fade fabrication caught",
      al._reply_violations("The fade was added at the end.",
                           wrote=False, previewed=False))
check("negation rescue is per-sentence, not per-draft",
      al._reply_violations("No zoom was added earlier. I've now applied "
                           "a vibrant grade.", wrote=False, previewed=False))
for q in ("add an animated zoom on my face",
          "can you zoom into the middle of the shot at 0:05",
          "make it a viral tiktok edit with zooms and filters"):
    check(f"effects hint wins for {q[:36]!r}",
          "color-grade" in (al._nearest_alternative(q) or ""))
check("caption hint still owns caption asks",
      "captions" in (al._nearest_alternative("animated captions please")
                     or ""))
# Round 35: a logo ask routes to the OVERLAY capability (a real corner
# logo now exists) — with the no-tracking limit stated honestly.
check("logo hint routes to overlays with the tracking limit",
      "logo" in (al._nearest_alternative("splice my logo into the video")
                 or "") and
      "track" in al._nearest_alternative("splice my logo into the video"))

print("== Round-8 review fixes: attachment context skips 'audio' kind ==")


class _AttDB:
    def __init__(self, asset):
        self._a = asset

    def run(self, fn, *a, **k):
        return self._a


class _AttCtx:
    project_id = 1
    workdir = "/tmp"


aud = {"id": 5, "project_id": 1, "kind": "audio", "meta": {},
       "storage_key": "audio/1/x.wav", "duration_s": 10.4, "bytes": 100}
msg = {"meta": {"attachments": [5]}}
check("extracted-audio attachment produces no music context line",
      al._attachment_context(_AttDB(aud), _AttCtx(), msg) == "")
mus = dict(aud, kind="music", storage_key="music/1/song.mp3",
           meta={"filename": "song.mp3"})
check("real audio attachment still produces the context line without "
      "assuming its editorial role",
      "User attached an audio file" in
      al._attachment_context(_AttDB(mus), _AttCtx(), msg))

# ─── Round 9: transitions, zoom modes, Ken Burns inserts, caption anim ──────

print("== Round-9 schema: transitions / zoom modes / insert motion ==")
tr_edl = validate_edl(
    {"keep": [[0, 5], [10, 20]],
     "effects": {"transition": {"style": "dip_black",
                                "duration_s": 0.3}}}, 60).model_dump()
check("transition survives validation",
      tr_edl["effects"]["transition"] == {"style": "dip_black",
                                          "duration_s": 0.3,
                                          "scope": "scene",
                                          "junctions": None,
                                          "motion_motif": None,
                                          "per_junction": None})
# Round 48: an EDL written before `scope` existed reads as 'scene'. Every one
# of those carries the every-cut defect, so defaulting them to the fixed
# behaviour repairs them on their next render instead of grandfathering a bug.
check("a scope-less transition defaults to scene, not every cut",
      tr_edl["effects"]["transition"]["scope"] == "scene")
check("describe mentions transitions",
      "transitions dip_black 0.3s" in describe_edl(tr_edl, 60))
check("describe says WHERE the transitions land",
      "at scene changes" in describe_edl(tr_edl, 60))
# Round 35: over-long transition durations clamp (cap-removal policy)
_tc = validate_edl({"keep": [[0, 20]],
                    "effects": {"transition": {"style": "dip_black",
                                               "duration_s": 3.0}}}, 60
                   ).model_dump()
check("transition duration clamps to 1.5s",
      _tc["effects"]["transition"]["duration_s"] == 1.5)
expect_reject("unknown transition style",
              {"keep": [[0, 20]],
               "effects": {"transition": {"style": "crossfade",
                                          "duration_s": 0.3}}}, 60)
zm_edl = validate_edl(
    {"keep": [[0, 20]],
     "effects": {"zooms": [{"id": "z1", "start": 1, "end": 4,
                            "strength": 0.3, "mode": "ease"},
                           {"id": "z2", "start": 5, "end": 8,
                            "strength": 0.3, "mode": "punch"}]}},
    60).model_dump()
check("zoom mode survives validation and 'punch' normalizes to None",
      zm_edl["effects"]["zooms"][0]["mode"] == "ease" and
      zm_edl["effects"]["zooms"][1]["mode"] is None)
expect_reject("unknown zoom mode",
              {"keep": [[0, 20]],
               "effects": {"zooms": [{"id": "z", "start": 0, "end": 2,
                                      "strength": 0.3,
                                      "mode": "wobble"}]}}, 60)
km_edl = validate_edl(
    {"keep": [[0, 10]],
     "inserts": [{"id": "i1", "asset_key": "images/1/a.jpg",
                  "kind": "image", "at_output_s": 0.0, "duration_s": 3.0,
                  "motion": "zoom_in"}]}, 60).model_dump()
check("image insert motion survives validation",
      km_edl["inserts"][0]["motion"] == "zoom_in")
vm_edl = validate_edl(
    {"keep": [[0, 10]],
     "inserts": [{"id": "i1", "asset_key": "clips/1/a.mp4",
                  "kind": "video", "at_output_s": 0.0,
                  "duration_s": 3.0, "motion": "zoom_in"}]}, 60).model_dump()
check("video insert motion survives validation",
      vm_edl["inserts"][0]["motion"] == "zoom_in")
check("caption animation survives validation",
      validate_edl({"keep": [[0, 10]],
                    "captions": {"mode": "from_transcript",
                                 "style": {"animation": "pop"}}}, 60)
      .model_dump()["captions"]["style"]["animation"] == "pop")
expect_reject("unknown caption animation",
              {"keep": [[0, 10]],
               "captions": {"mode": "from_transcript",
                            "style": {"animation": "spin"}}}, 60)
check("old EDLs keep their signatures (new fields all optional)",
      schemas.edl_signature(validate_edl(
          {"keep": [[0.0, 20.0]],
           "effects": {"zooms": [{"id": "z1", "start": 1.0, "end": 4.0,
                                  "strength": 0.3}]}}, 60).model_dump())
      == schemas.edl_signature(validate_edl(
          {"keep": [[0.0, 20.0]],
           "effects": {"zooms": [{"id": "z1", "start": 1.0, "end": 4.0,
                                  "strength": 0.3, "mode": "punch"}]}},
          60).model_dump()))

print("== Round-9 tools: set_transitions / add_zoom modes / KB inserts ==")
tctx = ToolCtx({"keep": [[0.0, 5.0], [10.0, 20.0]]})
r = agent_tools.set_transitions(tctx, "dip_black")
check("set_transitions writes style + default duration",
      tctx.written["effects"]["transition"] == {"style": "dip_black",
                                                "duration_s": 0.3,
                                                "scope": "scene"} and
      "dip_black" in r)
check("set_transitions counts the junctions", "1 junction" in r)
_ctx_baked = ToolCtx({"keep": [[0.0, 80.0]]})
_ctx_baked.index = {"shots": [
    {"id": 1, "start": 0.0, "end": 40.0},
    {"id": 2, "start": 40.0, "end": 80.0},
]}
_rb = agent_tools.set_transitions(_ctx_baked, "dip_black")
check("set_transitions exposes a baked source cut in a continuous keep",
      _ctx_baked.written["keep"] == [[0.0, 40.0], [40.0, 80.0]]
      and "1 of 1 junction" in _rb and "without changing" in _rb)
# ── Round 48: a transition marks a SCENE CHANGE, not every cut ──────────
# A real edit shipped 45 whip pans through one continuous shot: cut_silences
# leaves one junction per removed pause, and every one of them is a jump cut
# in the same framing. A jump cut is supposed to be invisible.
_shots2 = {"shots": [{"id": 1, "start": 0.0, "end": 40.0},
                     {"id": 2, "start": 40.0, "end": 80.0}]}
# 5 kept pieces of ONE shot (silence removal) then one piece of the next.
_jump_edl = {"keep": [[0.0, 2.0], [5.0, 7.0], [10.0, 12.0],
                      [20.0, 22.0], [30.0, 32.0], [50.0, 52.0]],
             "effects": {"transition": {"style": "whip_left",
                                        "duration_s": 0.2}}}
import timeline as timeline_mod                        # noqa: E402
_sc = timeline_mod.transition_junctions(_jump_edl, _shots2)
check("only the real shot change gets a transition", _sc == {4})
check("the same-shot jump cuts get none", len(_sc) == 1 and 0 not in _sc)
_every = dict(_jump_edl, effects={"transition": {
    "style": "whip_left", "duration_s": 0.2, "scope": "every_cut"}})
check("scope='every_cut' still puts one on all of them",
      timeline_mod.transition_junctions(_every, _shots2) == {0, 1, 2, 3, 4})
check("no shots in the index falls back to every junction — never to zero",
      timeline_mod.transition_junctions(_jump_edl, {}) == {0, 1, 2, 3, 4})
# An insert is a real scene change on both sides of itself.
_ins_edl = {"keep": [[0.0, 2.0], [5.0, 7.0]],
            "inserts": [{"id": "i1", "kind": "image", "at_output_s": 2.0,
                         "duration_s": 1.5, "storage_key": "k"}],
            "effects": {"transition": {"style": "dip_black",
                                       "duration_s": 0.3}}}
check("both sides of a spliced insert are scene changes",
      timeline_mod.transition_junctions(_ins_edl, _shots2) == {0, 1})
# Gate R2 (p5728): an edit whose every cut is a join inside one shot, asked
# for transitions, gets them on those joins and is told what they are; the
# cadence line measures how often they fire. Never a refusal.
_ctxj = ToolCtx({"keep": [[0.0, 2.0], [5.0, 7.0], [10.0, 12.0]]})
_ctxj.index = _shots2
_rj = agent_tools.set_transitions(_ctxj, "whip_left", 0.2)
check("an all-jump-cut edit asked for transitions gets them",
      _rj.startswith("EDL") and _ctxj.written is not None
      and _ctxj.written["effects"]["transition"]["scope"] == "every_cut"
      and "2 of 2 junctions" in _rj)
check("...and it says the joins are inside one shot",
      "inside one continuous shot" in _rj)
_ctxs = ToolCtx(dict(_jump_edl, effects={}))
_ctxs.index = _shots2
_rs = agent_tools.set_transitions(_ctxs, "whip_left", 0.2)
check("the result reports the junctions it ACTUALLY used, not the cut count",
      "1 of 5 junctions" in _rs)
check("...and names what it skipped and why", "jump cut inside one" in _rs)
check("scope is written into the EDL so the renderer cannot guess",
      _ctxs.written["effects"]["transition"]["scope"] == "scene")
_ctxe = ToolCtx(dict(_jump_edl, effects={}))
_ctxe.index = _shots2
_re = agent_tools.set_transitions(_ctxe, "whip_left", 0.2, scope="every_cut")
check("explicit every_cut is honoured", "5 of 5 junctions" in _re and
      _ctxe.written["effects"]["transition"]["scope"] == "every_cut")
_dense = ToolCtx({"keep": [[i * 3.0, i * 3.0 + 2.0]
                            for i in range(10)]})
_dense_result = agent_tools.set_transitions(_dense, "dip_black", 0.2)
check("dense scene transitions are refused before writing",
      _dense_result.startswith("NOT APPLIED") and _dense.written is None)
_dense_capped = ToolCtx({"keep": [[i * 3.0, i * 3.0 + 2.0]
                                   for i in range(10)]})
_capped_result = agent_tools.set_transitions(
    _dense_capped, "dip_black", 0.2, max_transitions=3)
check("max_transitions writes a selective junction treatment",
      len(_dense_capped.written["effects"]["transition"]["junctions"]) == 3
      and len(timeline_mod.transition_junctions(
          _dense_capped.written, _dense_capped.index)) == 3
      and "3 of 9 junctions" in _capped_result)
check("an unknown scope is rejected with guidance",
      agent_tools.set_transitions(ToolCtx({"keep": [[0, 5], [6, 9]]}),
                                  "dip_black",
                                  scope="everything").startswith("REJECTED"))
check("set_transitions rejects crossfade asks with guidance",
      agent_tools.set_transitions(ToolCtx({"keep": [[0.0, 5.0]]}),
                                  "crossfade").startswith("REJECTED"))
check("clearing transitions when none exist is a NO CHANGE",
      agent_tools.set_transitions(
          ToolCtx({"keep": [[0.0, 5.0]]}), "none").startswith("NO CHANGE"))
tctx2 = ToolCtx({"keep": [[0.0, 5.0]],
                 "effects": {"transition": {"style": "dip_white",
                                            "duration_s": 0.5}}})
agent_tools.set_transitions(tctx2, "none")
check("set_transitions 'none' clears an existing transition",
      tctx2.written["effects"]["transition"] is None)
tctx3 = ToolCtx({"keep": [[0.0, 20.0]]})
r = agent_tools.add_zoom(tctx3, 2, 6, strength=0.3, mode="push_in",
                         cx=0.5, cy=0.5)
check("add_zoom stores non-default modes",
      tctx3.written["effects"]["zooms"][0]["mode"] == "push_in" and
      "Ken Burns push-in" in r)
tctx4 = ToolCtx({"keep": [[0.0, 20.0]]})
agent_tools.add_zoom(tctx4, 2, 6, strength=0.3, cx=0.5, cy=0.5)
check("add_zoom defaults to ease, not punch",
      tctx4.written["effects"]["zooms"][0]["mode"] == "ease")
tctx4p = ToolCtx({"keep": [[0.0, 20.0]]})
agent_tools.add_zoom(tctx4p, 2, 6, strength=0.3, mode="punch",
                     cx=0.5, cy=0.5)
check("add_zoom omits mode when punch is explicit (legacy default)",
      "mode" not in tctx4p.written["effects"]["zooms"][0])
check("add_zoom rejects unknown modes listing the real ones",
      agent_tools.add_zoom(ToolCtx({"keep": [[0.0, 20.0]]}), 2, 6,
                           mode="wobble").startswith("REJECTED"))
IMG = {"kind": "image_ref", "storage_key": "images/1/logo.jpg",
       "duration_s": None, "meta": {"filename": "logo.jpg"}, "id": 7}
ictx_kb = InsCtx({"keep": [[2.67, 9.29]], "inserts": []}, IMG, ins_words)
r = agent_tools.insert_media(ictx_kb, "images/1/logo.jpg", 0.0,
                             motion="zoom_in")
check("image insert stores the Ken Burns motion",
      ictx_kb.written["inserts"][0]["motion"] == "zoom_in" and
      "local zoom_in camera move" in r)
ictx_kb2 = InsCtx({"keep": [[2.67, 9.29]], "inserts": []}, CLIP, ins_words)
r = agent_tools.insert_media(ictx_kb2, "clips/1/rec.mp4", 0.0,
                             duration_s=2.0, clip_start_s=1.0,
                             motion="zoom_in")
# Production evidence: agents requested local motion on video B-roll 89 times
# in one week. It is a real capability now, not a rejected or ignored argument.
check("motion on a video clip is stored and the insert lands",
      not r.startswith("REJECTED") and
      ictx_kb2.written is not None and
      ictx_kb2.written["inserts"][0]["motion"] == "zoom_in")
check("...and the result describes the local camera treatment",
      "local zoom_in camera move" in r and "ignored" not in r)
check("style parser accepts animation",
      agent_tools._parse_partial_style({"animation": "slide_up"})
      == {"animation": "slide_up"})
check("style parser still rejects unknown fields, listing animation",
      "animation" in agent_tools._parse_partial_style({"font": "Arial"}))

print("== Round-9 filtergraph: transitions / zoom modes / insert motion ==")
tr_tl = Timeline(tr_edl["keep"], [])
g_tr = build_filtergraph(tr_edl, 60.0, True, tr_tl, None, [], index,
                         preview=False, W=720, H=720, fps=30.0,
                         frame_mode=None)
check("first block fades out only (no fade-in at program start)",
      "fade=t=out:st=4.70:d=0.30:c=black" in g_tr and
      "fade=t=in:st=0:d=0.30:c=black[vtr0]" not in g_tr)
check("second block fades in only (no fade-out at program end)",
      "fade=t=in:st=0:d=0.30:c=black" in g_tr)
check("audio is untouched by transitions (only the join's micro-crossfade)",
      all("curve=qsin" in f for f in g_tr.split(",")
          if f.startswith("afade")) and "afade=t=out:st=4.70" not in g_tr)
wt_edl = validate_edl(
    {"keep": [[0, 5], [10, 20]],
     "effects": {"transition": {"style": "dip_white",
                                "duration_s": 0.4}}}, 60).model_dump()
g_wt = build_filtergraph(wt_edl, 60.0, True,
                         Timeline(wt_edl["keep"], []), None, [], index,
                         preview=False, W=720, H=720, fps=30.0,
                         frame_mode=None)
check("dip_white uses white fades", "c=white" in g_wt)
zm_tl = Timeline(zm_edl["keep"], [])
g_zm = build_filtergraph(zm_edl, 60.0, True, zm_tl, None, [], index,
                         preview=False, W=720, H=720, fps=30.0,
                         frame_mode=None)
check("eased zoom uses clip ramps",
      "clip((ld(9)-1)/0.5,0,1)" in g_zm and
      "clip((4-ld(9))/0.5,0,1)" in g_zm)
check("punch zoom attacks fast and steps out at the window end",
      "0.3*ifnot(st(7,clip((ld(9)-5)/0.15,0,1))" in g_zm
      and "gte(ld(9),5)*lt(ld(9),8)" in g_zm)
pi_edl = validate_edl(
    {"keep": [[0, 20]],
     "effects": {"zooms": [{"id": "z1", "start": 2, "end": 10,
                            "strength": 0.4, "mode": "push_in"}]}},
    60).model_dump()
g_pi = build_filtergraph(pi_edl, 60.0, True, Timeline(pi_edl["keep"], []),
                         None, [], index, preview=False, W=720, H=720,
                         fps=30.0, frame_mode=None)
check("push_in zoom ramps across the window",
      "1+0.4*" in g_pi and "clip((ld(9)-2)/8,0,1)" in g_pi
      and "gte(ld(9),2)*lt(ld(9),10)" in g_pi)
g_kb = build_filtergraph(km_edl, 60.0, True,
                         Timeline(km_edl["keep"], km_edl["inserts"]),
                         None, [], index, preview=False, W=720, H=720,
                         fps=30.0, frame_mode=None,
                         insert_inputs=[(2, km_edl["inserts"][0], False)],
                         silence_idx=1)
check("image insert motion rides the shared camera over its window",
      "perspective=" in g_kb
      and "clip(ld(9)/3,0,1)*0.25*gte(ld(9),0)*lt(ld(9),3)" in g_kb)
check("motion zoompan feeds the concat block",
      "[v_ins0]" in g_kb)
g_vm = build_filtergraph(vm_edl, 60.0, True,
                         Timeline(vm_edl["keep"], vm_edl["inserts"]),
                         None, [], index, preview=False, W=720, H=720,
                         fps=30.0, frame_mode=None,
                         insert_inputs=[(2, vm_edl["inserts"][0], True)],
                         silence_idx=1)
check("video insert motion uses the same shared camera push",
      "clip(ld(9)/3,0,1)*0.25*gte(ld(9),0)*lt(ld(9),3)" in g_vm)

print("== Round-9 captions: entrance animations ==")
anim_events = [{"start": 0.0, "end": 2.0, "text": "HELLO"}]
with tempfile.TemporaryDirectory() as td:
    p = caplib.write_ass([dict(e) for e in anim_events],
                         os.path.join(td, "a.ass"),
                         {"animation": "fade"}, play_res=(720, 1280))
    body = open(p).read()
    check("fade animation emits \\fad", r"\fad(160,120)" in body)
    p = caplib.write_ass([dict(e) for e in anim_events],
                         os.path.join(td, "b.ass"),
                         {"animation": "pop"}, play_res=(720, 1280))
    body = open(p).read()
    check("pop animation emits scale transforms",
          r"\fscx70\fscy70" in body and r"\t(0,120," in body)
    p = caplib.write_ass([dict(e) for e in anim_events],
                         os.path.join(td, "c.ass"),
                         {"animation": "slide_up", "position": "bottom"},
                         play_res=(720, 1280))
    body = open(p).read()
    check("slide_up animation emits \\move at the bottom anchor",
          r"\move(360," in body)
    p = caplib.write_ass([dict(e) for e in anim_events],
                         os.path.join(td, "d.ass"),
                         {"animation": "fade", "dynamic": True},
                         play_res=(720, 1280))
    body = open(p).read()
    check("dynamic style suppresses entrance animation",
          r"\fad(" not in body)
    ov_events = [{"start": 0.0, "end": 2.0, "text": "TITLE",
                  "item_style": {"animation": "pop"}}]
    p = caplib.write_ass(ov_events, os.path.join(td, "e.ass"),
                         None, play_res=(720, 1280))
    body = open(p).read()
    check("per-item animation override reaches the event",
          r"\fscx70" in body)

print("== Round-9 tool notes: animation vs karaoke disclosure ==")
tctx5 = ToolCtx({"keep": [[0.0, 20.0]]})
r = agent_tools.add_captions(
    tctx5, mode="from_transcript",
    style={"dynamic": True, "animation": "pop"})
check("add_captions discloses animation is ignored in karaoke mode",
      "ignored" in r)
tctx6 = ToolCtx({"keep": [[0.0, 20.0]],
                 "captions": {"mode": "from_transcript",
                              "style": {"dynamic": True}}})
r = agent_tools.set_caption_style(tctx6, {"animation": "fade"})
check("set_caption_style discloses the karaoke-ignores-animation rule",
      "ignored" in r)

print("== Round-9 honesty: new effect claims are caught ==")
for s in ("Added smooth transitions between all the cuts.",
          "The captions now fade in at the bottom.",
          "A Ken Burns zoom was applied to the intro.",
          "Transitions are now added at every cut.",
          "Animations were applied to your captions."):
    m = next((mm for mm in al.EDIT_CLAIM.finditer(s)
              if not al._negated_claim(s, mm)), None)
    check(f"EDIT_CLAIM catches: {s[:44]!r}", m is not None)
for s in ("No transitions were added this turn.",
          "I haven't added any animations yet.",
          "I can add dip-to-black transitions at every cut if you like."):
    m = next((mm for mm in al.EDIT_CLAIM.finditer(s)
              if not al._negated_claim(s, mm)), None)
    check(f"honest phrasing passes: {s[:44]!r}", m is None)
check("effects hint mentions transitions and Ken Burns",
      "transition" in al._nearest_alternative("add transitions please") and
      "Ken Burns" in al._nearest_alternative("animate the photo"))
check("capabilities digest lists set_transitions",
      "set_transitions(" in agent_tools.capabilities_digest())

print("== Round-9 triage: offers are not claims; hints include animation ==")
for s in ("I can make the captions fade in if you'd like.",
          "Want the captions to pop in? I could add that.",
          "I could have the captions slide in from the bottom."):
    m = next((mm for mm in al.EDIT_CLAIM.finditer(s)
              if not al._negated_claim(s, mm)
              and not al._offered_claim(s, mm)), None)
    check(f"caption-anim offer passes: {s[:44]!r}", m is None)
for s in ("The captions now fade in at the bottom.",
          "Captions pop in on every cut.",
          "The captions slide in from below now."):
    m = next((mm for mm in al.EDIT_CLAIM.finditer(s)
              if not al._negated_claim(s, mm)
              and not al._offered_claim(s, mm)), None)
    check(f"caption-anim fabrication caught: {s[:40]!r}", m is not None)
check("violations: honest alternative offer survives",
      al._reply_violations("I can't add stickers, but I can make the "
                           "captions fade in — want that?",
                           wrote=False, previewed=False) == [])
v = al._reply_violations("Done — the captions now fade in.",
                         wrote=False, previewed=False)
check("violations: caption-anim fabrication still flagged", len(v) == 1)
check("partial-style empty hint mentions animation",
      "animation" in agent_tools._parse_partial_style({}))
check("partial-style pydantic hint mentions animation",
      "animation" in agent_tools._parse_partial_style({"animation": "bounce"}))

print("== Concierge round: LLM greetings guard their honesty ==")
import ast                                                    # noqa: E402
import config as wconfig                                      # noqa: E402
import indexer                                                # noqa: E402
import llm as wllm                                            # noqa: E402

for s in ("I've cut the silences and it's much tighter now.",
          "I have already trimmed the intro for you.",
          "I just edited your video and rendered a preview.",
          "I cut the dead air while analyzing."):
    check(f"greet claim caught: {s[:44]!r}",
          indexer._GREET_CLAIM.search(s) is not None)
for s in ("Your video is ready to edit — 5.0 min, 9 shots.",
          "Tell me what you'd like — for example: cut the dead air.",
          "I'll cut the silences as soon as you say the word.",
          "I'm starting on the request you sent while I was analyzing."):
    check(f"greet honest draft passes: {s[:44]!r}",
          indexer._GREET_CLAIM.search(s) is None)

_key_backup = wconfig.OPENAI_API_KEY
wconfig.OPENAI_API_KEY = ""
check("ask_text without key returns None",
      wllm.ask_text("s", "u") is None)
check("greet without key skips LLM (no DB touched)",
      indexer._greet_via_llm(None, 1, "5.0 min, 9 shots", None, False,
                             {"words": []}) is None)
wconfig.OPENAI_API_KEY = _key_backup

# The backend concierge guard lives in Flask-land (heavy imports) — test
# the SHIPPED pattern by extracting it from the source with ast.
_vid_src = os.path.join(os.path.dirname(__file__), "..", "..",
                        "backend", "routes", "video.py")
_pattern = None
for node in ast.walk(ast.parse(open(_vid_src).read())):
    if (isinstance(node, ast.Assign) and
            any(getattr(t, "id", "") == "_CONCIERGE_CLAIM"
                for t in node.targets)):
        _pattern = node.value.args[0].value
check("concierge claim pattern found in video.py", _pattern is not None)
_cc = re.compile(_pattern)
for s in ("I've already edited your clip.",
          "I just analyzed the footage you sent.",
          "Your video is ready — tell me what to change."):
    check(f"concierge claim caught: {s[:40]!r}", _cc.search(s) is not None)
for s in ("Hi! Upload a video on the right and I'll get to work.",
          "Your request is saved — I'll start once analysis finishes.",
          "I can cut silences, add captions, music and zooms."):
    check(f"concierge honest draft passes: {s[:40]!r}",
          _cc.search(s) is None)

# The stage mapper decides what the concierge may claim about the user's
# upload — a failed index must never be presented as "no video yet".
# Pure function: extract and exec it from the source.
_stage_fn = None
for node in ast.walk(ast.parse(open(_vid_src).read())):
    if isinstance(node, ast.FunctionDef) and node.name == "_concierge_stage":
        _ns = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]),
                     "<video.py>", "exec"), _ns)
        _stage_fn = _ns["_concierge_stage"]
check("concierge stage mapper found in video.py", _stage_fn is not None)
for st, want in (("queued", "indexing"), ("running", "indexing"),
                 ("failed", "index_failed"), (None, "no_video"),
                 ("done", "ready")):
    check(f"concierge stage {st!r} -> {want}", _stage_fn(st) == want)
# post_message must fetch the error for the failed stage, and the reply
# builder must have a dedicated failed-index branch.
_src_text = open(_vid_src).read()
check("post_message selects index error",
      "SELECT state, error FROM video_jobs" in _src_text)
check("reply builder handles index_failed",
      'stage == "index_failed"' in _src_text)
check("capability facts declare themselves exhaustive",
      "lists are exhaustive" in _src_text)

print("== generate_image ==")
import config as cfg                                          # noqa: E402
import llm as llmmod                                          # noqa: E402
import agent_tools as at                                      # noqa: E402

# Endpoint derivation: DashScope bases yield the native image endpoint,
# anything else disables image features unless IMAGE_API_URL overrides.
# NOTE: derivation keys off IMAGE_BASE_URL, not the chat base. The agent runs on
# DeepSeek, which has no /images/generations endpoint at all, so inheriting the
# chat base here would 404 every generation instead of disabling the tool.
_old = (cfg.IMAGE_API_URL, cfg.IMAGE_BASE_URL, cfg.IMAGE_GEN_MODEL,
        cfg.IMAGE_API_KEY)
cfg.IMAGE_API_URL = ""
cfg.IMAGE_BASE_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
check("image endpoint derived from dashscope-intl base",
      llmmod.image_api_url() == "https://dashscope-intl.aliyuncs.com"
      "/api/v1/services/aigc/multimodal-generation/generation")
cfg.IMAGE_BASE_URL = "https://api.openai.com/v1"
check("non-dashscope base disables image endpoint",
      llmmod.image_api_url() is None)
cfg.IMAGE_API_URL = "https://example.com/img"
check("IMAGE_API_URL overrides derivation",
      llmmod.image_api_url() == "https://example.com/img")
cfg.IMAGE_API_URL = ""

# The chat provider must not decide anything about images: an xAI image base
# stays 'openai' (and stays usable) while the agent talks to DeepSeek.
_chat0 = cfg.OPENAI_BASE_URL
cfg.OPENAI_BASE_URL = "https://api.deepseek.com"
cfg.IMAGE_BASE_URL = "https://api.x.ai/v1"
cfg.IMAGE_GEN_MODEL = "grok-imagine-image-quality"
cfg.IMAGE_API_KEY = ""
check("image gen is OFF, not broken, when the image key is missing",
      not llmmod.image_available()
      and "generate_image" not in at.capabilities_digest()
      and all(t["function"]["name"] != "generate_image"
              for t in at.openai_tools()))
cfg.IMAGE_API_KEY = "xai-test-key"
check("image gen returns once its own provider key is set",
      llmmod.image_available() and llmmod.image_provider() == "openai")
llmmod._image_client = None      # drop the pooled client so it re-reads config
check("image client points at the IMAGE provider, not the chat provider",
      str(llmmod.image_client().base_url).rstrip("/") == "https://api.x.ai/v1")
llmmod._image_client = None
cfg.OPENAI_BASE_URL = _chat0

cfg.IMAGE_BASE_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
cfg.IMAGE_API_KEY = "test-key"
cfg.IMAGE_GEN_MODEL = "qwen-image-plus"
check("image_available true with key+model+dashscope",
      llmmod.image_available())

check("v1 model gets v1 sizes",
      llmmod.image_size_for("9:16", "qwen-image-plus") == "928*1664")
check("2.x model gets 2.x sizes",
      llmmod.image_size_for("9:16", "qwen-image-2.0-pro") == "1536*2688")
check("unknown aspect -> None (model default)",
      llmmod.image_size_for("21:9", "qwen-image-plus") is None)

# Tool visibility: production evidence retired generate_image even when an
# environment key makes the provider look configured.
check("digest keeps generate_image retired when configured",
      "generate_image" not in at.capabilities_digest())
check("openai_tools keeps generate_image retired when configured",
      all(t["function"]["name"] != "generate_image"
          for t in at.openai_tools()))
cfg.IMAGE_GEN_MODEL = ""
check("digest keeps generate_image retired when disabled",
      "generate_image" not in at.capabilities_digest())
check("openai_tools keeps generate_image retired when disabled",
      all(t["function"]["name"] != "generate_image"
          for t in at.openai_tools()))
cfg.IMAGE_GEN_MODEL = "qwen-image-plus"

# search_sfx / generate_video: hidden when their capability is off, so the
# agent never advertises something that would only answer 'unavailable'.
import videogen as _videogen                                   # noqa: E402
_saved_sfx_search = cfg.SFX_SEARCH_ENABLED
_saved_web_sfx = cfg.WEB_SFX_ENABLED
cfg.SFX_SEARCH_ENABLED = True
cfg.WEB_SFX_ENABLED = False
check("search_sfx hidden by default (owner rule: web sounds off)",
      all(t["function"]["name"] not in ("search_sfx", "fetch_sfx",
                                        "audition_sfx_candidates",
                                        "add_web_sfx")
          for t in at.openai_tools()))
cfg.WEB_SFX_ENABLED = True
cfg.SFX_SEARCH_ENABLED = False
check("search_sfx hidden when sfx search is off",
      all(t["function"]["name"] not in ("search_sfx", "fetch_sfx")
          for t in at.openai_tools()))
cfg.SFX_SEARCH_ENABLED = True
check("search_sfx appears when the owner turns web sounds on",
      any(t["function"]["name"] == "search_sfx" for t in at.openai_tools())
      and any(t["function"]["name"] == "fetch_sfx"
              for t in at.openai_tools()))
cfg.SFX_SEARCH_ENABLED = _saved_sfx_search
cfg.WEB_SFX_ENABLED = _saved_web_sfx

check("generate_video is hidden without a configured provider",
      all(t["function"]["name"] != "generate_video"
          for t in at.openai_tools()))
cfg.FAL_KEY = "test-key"
cfg.VIDEO_PROVIDER = "fal"
check("generate_video appears when a video provider is configured",
      any(t["function"]["name"] == "generate_video"
          for t in at.openai_tools()))
cfg.FAL_KEY = ""

# look_at's `question` is dropped from the schema when the model reads frames
# itself (direct sight) — it is only echoed back to the model there, and the
# blind fallback (model=None / no multimodal) is the only path that uses it as
# the vision prompt. Removing it stops ~175 chars of narration on nearly every
# look_at call.
def _look_at_props(tools):
    for t in tools:
        if t["function"]["name"] == "look_at":
            return t["function"]["parameters"]["properties"]
    return {}
_saved_mm = cfg.AGENT_MULTIMODAL
cfg.AGENT_MULTIMODAL = True
check("look_at keeps `question` for a blind model (no model given)",
      "question" in _look_at_props(at.openai_tools()))
check("look_at drops `question` when the model sees the frames itself",
      "question" not in _look_at_props(at.openai_tools("some-sighted-model")))
check("look_at_asset drops `question` under direct sight too",
      all("question" not in t["function"]["parameters"]["properties"]
          for t in at.openai_tools("some-sighted-model")
          if t["function"]["name"] == "look_at_asset"))
cfg.AGENT_MULTIMODAL = False
check("look_at keeps `question` when the model cannot see (multimodal off)",
      "question" in _look_at_props(at.openai_tools("any-model")))
cfg.AGENT_MULTIMODAL = _saved_mm

check("video price = base for the base window, per-second beyond",
      _videogen.price_for(5) == 0.35 and _videogen.price_for(10) == 0.70)


class GenCtx(ToolCtx):
    def __init__(self, edl=None):
        super().__init__(edl or {"keep": [[0.0, 30.0]]})
        self.images_generated = []
        self.sfx_generated = []
        self.videos_generated = []
        self.gen_extra_cost_usd = 0.0
        self.credit_budget = None          # uncapped in tests
        self.tokens_in = self.tokens_out = 0
        self.workdir = tempfile.mkdtemp()
        self.index = {"video": {"duration": 30.0, "width": 1920,
                                "height": 1080, "fps": 30.0,
                                "has_audio": True}}
        self.duration = 30.0

    def clamp(self, t):
        return round(min(max(float(t), 0.0), self.duration), 2)

    def run(self, fn, *a, **k):          # actually dispatch, unlike ToolCtx
        return fn(None, *a, **k)


check("empty prompt rejected",
      at.generate_image(GenCtx(), "  ").startswith("REJECTED"))
check("both sources rejected",
      at.generate_image(GenCtx(), "x", from_video_time_s=1,
                        from_asset_key="images/1/a.png")
      .startswith("REJECTED"))
check("bad aspect rejected",
      at.generate_image(GenCtx(), "x", aspect="21:9")
      .startswith("REJECTED"))
check("image generation has no fixed per-turn count cap",
      not hasattr(cfg, "MAX_GENERATED_IMAGES_PER_TURN"))
cfg.IMAGE_GEN_MODEL = ""
check("honest unavailable message when disabled",
      "unavailable" in at.generate_image(GenCtx(), "x"))
cfg.IMAGE_GEN_MODEL = "qwen-image-plus"

# Success path with the network + storage stubbed out.
_calls = {}


def _fake_gen(prompt, out_path, aspect=None):
    _calls["gen"] = (prompt, aspect)
    with open(out_path, "wb") as f:
        f.write(b"\x89PNG fake")
    return True, None


def _fake_upload(path, key, content_type):
    _calls["upload"] = (key, content_type)


def _fake_insert_asset(conn, project_id, kind, storage_key, **kw):
    _calls["asset"] = (project_id, kind, storage_key, kw.get("meta"))
    return 42


_g0 = (llmmod.generate_image, at.storage.upload_file, at.dbx.insert_asset)
llmmod.generate_image = _fake_gen
at.storage.upload_file = _fake_upload
at.dbx.insert_asset = _fake_insert_asset
try:
    gctx = GenCtx()
    r = at.generate_image(gctx, "a cat wearing a crown")
    check("success result names the storage_key",
          "storage_key=generated/1/" in r)
    check("success result says it is NOT in the video yet",
          "NOT in the video yet" in r)
    check("success result explains the still-frame mechanics",
          "still moment" in r)
    check("aspect defaults to nearest source ratio (16:9 for 1920x1080)",
          _calls["gen"][1] == "16:9")
    check("asset row is image_ref with generated meta",
          _calls["asset"][1] == "image_ref"
          and _calls["asset"][3]["generated"] is True)
    check("uploaded as png", _calls["upload"][1] == "image/png")
    check("ctx tracks the generated image",
          len(gctx.images_generated) == 1
          and gctx.images_generated[0]["storage_key"].startswith(
              "generated/1/"))

    gctx2 = GenCtx({"keep": [[0.0, 30.0]], "frame": {"ratio": "9:16",
                                                     "mode": "crop"}})
    at.generate_image(gctx2, "vertical poster")
    check("aspect defaults to the output frame when set",
          _calls["gen"][1] == "9:16")

    def _fake_gen_fail(prompt, out_path, aspect=None):
        return False, "DataInspectionFailed: content policy"
    llmmod.generate_image = _fake_gen_fail
    r = at.generate_image(GenCtx(), "something rejected")
    check("failure result forbids claiming success",
          "FAILED" in r and "do NOT claim" in r)
finally:
    llmmod.generate_image, at.storage.upload_file, at.dbx.insert_asset = _g0
    (cfg.IMAGE_API_URL, cfg.IMAGE_BASE_URL, cfg.IMAGE_GEN_MODEL,
     cfg.IMAGE_API_KEY) = _old

# Honesty wiring: a truthful "I made an image" on a zero-EDL-write turn is
# not a fabrication when acted=True; the denial check still keys on the EDL.
check("image-only turn: edit-verb sentence passes with acted",
      _reply_violations("I made a new image of the character and can "
                        "insert it wherever you like.",
                        wrote=False, previewed=False, acted=True) == [])
check("image-only turn: honest 'EDL unchanged' is not a false denial",
      _reply_violations("The edit is unchanged — I only generated an "
                        "image so far.",
                        wrote=False, previewed=False, acted=True) == [])
check("no action at all still catches fabricated edits",
      len(_reply_violations("I've added the image at 5s.",
                            wrote=False, previewed=False, acted=False)) == 1)

# ─── Round 12: censor regions + honesty echo guard (user-76 failures) ──────

print("== Round-12 regions: schema validation ==")
rg_ok = validate_edl(
    {"keep": [[0, 30]],
     "effects": {"regions": [{"id": "rg1", "x": 0.6, "y": 0.02,
                              "w": 0.38, "h": 0.1}]}}, 60)
check("region EDL passes with blur default and no window",
      rg_ok.effects.regions[0].mode == "blur" and
      rg_ok.effects.regions[0].start is None)
rg_clamp = validate_edl(
    {"keep": [[0, 30]],
     "effects": {"regions": [{"id": "rg1", "x": 0.9, "y": -0.2,
                              "w": 0.5, "h": 0.3}]}}, 60)
check("region rect is clamped into the frame",
      rg_clamp.effects.regions[0].y == 0.0 and
      abs(rg_clamp.effects.regions[0].w - 0.1) < 1e-9)
expect_reject("region too small",
              {"keep": [[0, 30]],
               "effects": {"regions": [{"id": "rg1", "x": 0.5, "y": 0.5,
                                        "w": 0.005, "h": 0.2}]}}, 60)
expect_reject("region start without end",
              {"keep": [[0, 30]],
               "effects": {"regions": [{"id": "rg1", "x": 0.1, "y": 0.1,
                                        "w": 0.2, "h": 0.2,
                                        "start": 1.0}]}}, 60)
expect_reject("region window beyond the program",
              {"keep": [[0, 30]],
               "effects": {"regions": [{"id": "rg1", "x": 0.1, "y": 0.1,
                                        "w": 0.2, "h": 0.2,
                                        "start": 0.0, "end": 45.0}]}}, 60)
expect_reject("duplicate region ids",
              {"keep": [[0, 30]],
               "effects": {"regions": [
                   {"id": "rg1", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
                   {"id": "rg1", "x": 0.5, "y": 0.5, "w": 0.2, "h": 0.2}]}},
              60)
check("empty regions list is the absence of regions",
      validate_edl({"keep": [[0, 30]],
                    "effects": {"regions": []}}, 60).effects is None)
rg_old = validate_edl({"keep": [[0, 30]],
                       "effects": {"grade": "warm"}}, 60).model_dump()
rg_stored = json.loads(json.dumps(rg_old))
del rg_stored["effects"]["regions"]     # a pre-round-12 stored row
check("pre-round-12 effects EDLs keep their signature",
      edl_signature(rg_stored) == edl_signature(rg_old))

print("== Round-12 regions: filtergraph ==")
rgn_edl = validate_edl(
    {"keep": [[0, 20]],
     "effects": {"regions": [{"id": "rg1", "x": 0.6, "y": 0.02,
                              "w": 0.38, "h": 0.1}]}}, 60).model_dump()
g_rg = build_filtergraph(rgn_edl, 60.0, True, Timeline(rgn_edl["keep"]),
                         None, [], index, preview=False,
                         W=720, H=720, fps=30.0, frame_mode=None)
check("blur region crops the rectangle at exact pixels",
      "crop=274:72:432:14" in g_rg)
check("blur region blurs and overlays back onto the segment",
      "gblur=sigma=12:steps=2" in g_rg and "overlay=432:14[v_seg0]" in g_rg)
check("regions alone do not force normalization",
      "scale=720:720" not in g_rg)
rgb_edl = validate_edl(
    {"keep": [[0, 20]],
     "effects": {"regions": [{"id": "rg1", "mode": "black", "x": 0.0,
                              "y": 0.0, "w": 0.5, "h": 0.2,
                              "start": 1.0, "end": 5.0}]}}, 60).model_dump()
g_rgb = build_filtergraph(rgb_edl, 60.0, True, Timeline(rgb_edl["keep"]),
                          None, [], index, preview=False,
                          W=720, H=720, fps=30.0, frame_mode=None)
check("black region is a filled drawbox limited to its window",
      "drawbox=x=0:y=0:w=360:h=144:color=black:t=fill"
      ":enable='between(t,1.00,5.00)'" in g_rgb)
rgp_edl = validate_edl(
    {"keep": [[0, 20]],
     "effects": {"regions": [{"id": "rg1", "mode": "pixelate", "x": 0.25,
                              "y": 0.25, "w": 0.5, "h": 0.5}]}},
    60).model_dump()
g_rgp = build_filtergraph(rgp_edl, 60.0, True, Timeline(rgp_edl["keep"]),
                          None, [], index, preview=False,
                          W=720, H=720, fps=30.0, frame_mode=None)
check("pixelate region downscales then neighbor-upscales",
      "flags=neighbor" in g_rgp)

# review round: regions are SOURCE-frame coords applied per segment BEFORE
# the reframe — a 9:16 pad must not smear the letterbox bar, and inserted
# material must never be censored
g_rgf = build_filtergraph(rgn_edl, 60.0, True, Timeline(rgn_edl["keep"]),
                          None, [], index, preview=False,
                          W=1080, H=1920, fps=30.0, frame_mode="pad",
                          src_w=1920, src_h=1080)
check("region pixels come from the SOURCE dims, not the output canvas",
      "crop=730:108:1152:22" in g_rgf)
check("region is burned in before the pad normalization",
      g_rgf.index("overlay=1152:22") < g_rgf.index("pad=1080:1920"))
rgw_edl = validate_edl(
    {"keep": [[0, 2], [3, 5]],
     "effects": {"regions": [{"id": "rg1", "mode": "black", "x": 0.0,
                              "y": 0.0, "w": 0.5, "h": 0.2,
                              "start": 0.5, "end": 3.0}]}}, 60).model_dump()
g_rgw = build_filtergraph(rgw_edl, 60.0, True, Timeline(rgw_edl["keep"]),
                          None, [], index, preview=False,
                          W=720, H=720, fps=30.0, frame_mode=None)
check("windowed region maps program time into each segment's local time",
      "enable='between(t,0.50,2.00)'" in g_rgw and
      "enable='between(t,0.00,1.00)'" in g_rgw)
rgi_edl = validate_edl(
    {"keep": [[0, 5], [5, 10]],
     "inserts": [{"id": "ins1", "asset_key": "clips/1/rec.mp4",
                  "kind": "video", "at_output_s": 5.0, "duration_s": 2.5}],
     "effects": {"regions": [{"id": "rg1", "x": 0.6, "y": 0.02,
                              "w": 0.38, "h": 0.1}]}}, 60).model_dump()
rgi_tl = Timeline(rgi_edl["keep"], rgi_edl["inserts"])
g_rgi = build_filtergraph(rgi_edl, 60.0, True, rgi_tl, None, [], index,
                          preview=False, W=720, H=720, fps=30.0,
                          frame_mode=None,
                          insert_inputs=[(2, rgi_edl["inserts"][0], True)],
                          silence_idx=1)
check("whole-video region censors each source segment once",
      g_rgi.count("gblur") == 2)
check("inserted clips are never censored",
      "[insv0]scale=" in g_rgi)

print("== Round-12 blur_region / remove_blur tools ==")
tctx = ToolCtx({"keep": [[0.0, 20.0]]})
r = agent_tools.blur_region(tctx, 0.6, 0.02, 0.38, 0.1)
check("blur_region writes a region with an id, blur mode implicit",
      tctx.written["effects"]["regions"][0]["id"] == "rg1" and
      "mode" not in tctx.written["effects"]["regions"][0])
check("blur_region success demands sheet verification",
      "CHECK the sheet" in r)
check("blur_region rejects pixel coordinates with guidance",
      agent_tools.blur_region(ToolCtx({}), 300, 20, 200, 50)
      .startswith("REJECTED"))
check("blur_region rejects an unknown mode",
      agent_tools.blur_region(ToolCtx({}), 0.1, 0.1, 0.2, 0.2,
                              mode="rainbow").startswith("REJECTED"))
check("blur_region rejects start without end",
      agent_tools.blur_region(ToolCtx({}), 0.1, 0.1, 0.2, 0.2, start=1.0)
      .startswith("REJECTED"))
RG_EDL = {"keep": [[0.0, 20.0]],
          "effects": {"regions": [{"id": "rg1", "x": 0.1, "y": 0.1,
                                   "w": 0.2, "h": 0.2}]}}
rmctx = ToolCtx(json.loads(json.dumps(RG_EDL)))
agent_tools.remove_blur(rmctx)
check("remove_blur with no id clears all regions",
      rmctx.written["effects"]["regions"] == [])
check("remove_blur unknown id lists existing ones",
      "rg1" in agent_tools.remove_blur(
          ToolCtx(json.loads(json.dumps(RG_EDL))), "zz"))
check("remove_blur with none present is NO CHANGE",
      agent_tools.remove_blur(ToolCtx({"keep": [[0.0, 5.0]]}))
      .startswith("NO CHANGE"))
check("capabilities digest advertises the censor tool",
      "blur_region" in agent_tools.capabilities_digest())
# review round: x=1.0 would clamp to a useless 1% sliver reported as
# success; an empty-string id must not silently mean 'remove all'
check("blur_region rejects a box that falls off the frame edge",
      "TOP-LEFT" in agent_tools.blur_region(ToolCtx({}), 1.0, 0.4,
                                            0.3, 0.1))
check("remove_blur rejects an empty-string id",
      agent_tools.remove_blur(ToolCtx(json.loads(json.dumps(RG_EDL))),
                              "").startswith("REJECTED"))
check("schema coerces mode null to blur (TS mirror allows null)",
      validate_edl({"keep": [[0, 30]],
                    "effects": {"regions": [{"id": "rg1", "mode": None,
                                             "x": 0.6, "y": 0.02,
                                             "w": 0.38, "h": 0.1}]}},
                   60).effects.regions[0].mode == "blur")

print("== Round-12 honesty: versioned render claims + echo guard ==")
PROD_ECHO = ("The preview is now clean: no black frames, no distortion, no "
             "overexposure — just a consistent desert scene with the text "
             "overlay and an intentional costume change at 0:01–0:02.\n\n"
             "Final edit:\n- Kept [0.0–1.8s]: stable opening shot\n"
             "- Dip-black transition masks the jump\n"
             "- Total duration: 4.06 seconds\n\n"
             "Preview v6 is attached and ready.")
check("versioned render claim is caught ('Preview v6 is attached')",
      al.RENDER_CLAIM.search("Preview v6 is attached and ready."))
check("the job-135 echoed reply now violates on a zero-render turn",
      len(al._reply_violations(PROD_ECHO, wrote=False, previewed=False))
      >= 1)
check("honest 'no preview was rendered' still passes",
      al._reply_violations("No preview was rendered because nothing "
                           "changed.", wrote=False, previewed=False) == [])
echo_msgs = [{"role": "system", "content": "facts"},
             {"role": "assistant", "content": PROD_ECHO},
             {"role": "user", "content": "The edit failed. Start over."}]
check("verbatim echo of the previous reply is detected",
      al._echo_violation(PROD_ECHO, echo_msgs) is not None)
check("near-verbatim echo (whitespace/case drift) is detected",
      al._echo_violation(PROD_ECHO.upper().replace("\n", "  "),
                         echo_msgs) is not None)
check("a fresh reply is not an echo",
      al._echo_violation(
          "Understood — I restored the full 15-second video, removed the "
          "dip-black transitions, and rendered a new preview so you can "
          "confirm the original footage is back untouched.",
          echo_msgs) is None)
check("short repeated answers are exempt",
      al._echo_violation("Yes.", [{"role": "assistant",
                                   "content": "Yes."}]) is None)
check("this turn's tool-call carrier messages are ignored",
      al._echo_violation(PROD_ECHO,
                         [{"role": "assistant", "content": PROD_ECHO,
                           "tool_calls": [{"id": "t1"}]}]) is None)
# review round: a longer fresh reply sharing a formulaic opener with a
# short earlier reply must not be clipped to the opener's length and
# flagged; only a truncated history copy justifies prefix comparison
OPENER = ("I placed a blur region over the username in the top-right "
          "corner and rendered a fresh preview for you to check.")
check("longer fresh reply sharing an opener is NOT an echo",
      al._echo_violation(
          OPENER + " This time I widened the box to cover the last two "
          "characters that were still visible, re-rendered, and the sheet "
          "now shows the whole tag hidden across every frame I sampled — "
          "the gameplay around it is untouched and everything else in the "
          "edit stays exactly as it was.",
          [{"role": "assistant", "content": OPENER}]) is None)
LONGPREV = ("the preview shows the full edit with every requested change "
            "applied and nothing else modified anywhere in the timeline. "
            ) * 20
check("echo of a truncation-length reply is still caught by prefix",
      al._echo_violation(LONGPREV + "and this tail differs completely "
                         "from anything stored in the history copy",
                         [{"role": "assistant",
                           "content": LONGPREV[:2000]}]) is not None)

print("== Round-12 keep_segments large-drop warning ==")


class DropCtx(ToolCtx):
    def __init__(self, edl):
        super().__init__(edl)
        self.index = {"words": [], "silences": [],
                      "video": {"duration": 60.0}}
        self.duration = 60.0

    def clamp(self, t):
        return round(min(max(float(t), 0.0), 60.0), 2)


r = agent_tools.keep_segments(DropCtx({"keep": [[0.0, 60.0]]}), [[0.0, 4.0]])
check("dropping 93% of the kept footage warns loudly",
      "WARNING (large drop)" in r and "EXPLICITLY" in r)
r2 = agent_tools.keep_segments(DropCtx({"keep": [[0.0, 60.0]]}),
                               [[0.0, 40.0]])
check("a modest trim does not warn", "large drop" not in r2)
# review round: cut_range can destroy just as much footage as keep_segments
r3 = agent_tools.cut_range(DropCtx({"keep": [[0.0, 60.0]]}), 0, 45)
check("an equally destructive cut_range warns too",
      "WARNING (large drop)" in r3)

print("== Round-12 review: shortening clamps region windows ==")
RGWIN_EDL = {"keep": [[0.0, 60.0]],
             "effects": {"regions": [{"id": "rg1", "x": 0.6, "y": 0.02,
                                      "w": 0.38, "h": 0.1,
                                      "start": 10.0, "end": 40.0}]}}
wctx = DropCtx(json.loads(json.dumps(RGWIN_EDL)))
r = agent_tools.keep_segments(wctx, [[0.0, 20.0]])
check("shortening below a region window succeeds and clamps it",
      r.startswith("EDL v") and "now ends at 20.0s" in r and
      wctx.written["effects"]["regions"][0]["end"] == 20.0)
RGOUT_EDL = {"keep": [[0.0, 60.0]],
             "effects": {"regions": [{"id": "rg1", "x": 0.6, "y": 0.02,
                                      "w": 0.38, "h": 0.1,
                                      "start": 30.0, "end": 50.0}]}}
octx = DropCtx(json.loads(json.dumps(RGOUT_EDL)))
r = agent_tools.keep_segments(octx, [[0.0, 20.0]])
check("a region whose window vanishes is dropped with a note",
      r.startswith("EDL v") and "was removed" in r and
      octx.written["effects"]["regions"] == [])
check("the stored previous version was not mutated in place",
      wctx._edl["json"]["effects"]["regions"][0]["end"] == 40.0)

print("== Round-13: caption size_scale (continuous magnitude) ==")
from schemas import CaptionStyle                              # noqa: E402
check("size_scale 1.0 collapses to None (neutral no-op)",
      CaptionStyle(size_scale=1.0).size_scale is None)
check("size_scale clamps above 3.0",
      CaptionStyle(size_scale=9).size_scale == 3.0)
check("size_scale clamps below 0.5",
      CaptionStyle(size_scale=0.1).size_scale == 0.5)


def _font_of(style):
    return int(caplib.style_line("Default", style).split(",")[2])


base_font = _font_of({"size": "m"})
scaled_font = _font_of({"size": "m", "size_scale": 1.5})
check("size_scale 1.5 makes the font ~50% bigger",
      scaled_font == round(base_font * 1.5))
check("size_scale changes line_chars wrapping too",
      caplib.line_chars_for({"size": "m", "size_scale": 2.0}) <
      caplib.line_chars_for({"size": "m"}))
# size_scale survives validate_edl and an edl_signature round-trip
_ss_edl = validate_edl({"keep": [[0, 60]], "captions": {
    "mode": "from_transcript", "style": {"size_scale": 1.4}}}, 60).model_dump()
check("size_scale persists through EDL validation",
      _ss_edl["captions"]["style"]["size_scale"] == 1.4)

print("== Jul-22: Montserrat font bundled + wired end-to-end ==")
check("Montserrat is offered in CAPTION_FONTS",
      "Montserrat" in agent_tools.CAPTION_FONTS)
check("schema accepts font='Montserrat'",
      CaptionStyle(font="Montserrat").font == "Montserrat")
# A font in the allowlist with no bundled .ttf makes libass SILENTLY fall back
# to a default while the agent tells the user the font was applied — the same
# silent-drop class the composer comment warns about. Assert the file exists.
_ttfs = [f.lower() for f in os.listdir(caplib.FONTS_DIR)
         if f.lower().endswith(".ttf")]
check("a Montserrat .ttf is bundled in FONTS_DIR",
      any("montserrat" in f for f in _ttfs))
# Drift guard: the schema Literal and the tool enum MUST list the same fonts,
# or a font offered in one place is unstyleable through the other.
import typing as _typing                                      # noqa: E402
_font_ann = CaptionStyle.model_fields["font"].annotation
_font_lit = next((a for a in _typing.get_args(_font_ann)
                  if a is not type(None)), None)
_schema_fonts = set(_typing.get_args(_font_lit)) if _font_lit else set()
check("CAPTION_FONTS matches the schema font Literal exactly",
      _schema_fonts == set(agent_tools.CAPTION_FONTS))
# A bare font override (no preset) must render the requested family — it used
# to hardcode DejaVu Sans, silently dropping the font while the agent claimed
# it was applied. Montserrat's ONLY path is a bare override, so this matters.
check("bare font override renders the requested family (not DejaVu)",
      caplib.style_line("Default", {"size": "m", "font": "Montserrat"})
      .split(",")[1] == "Montserrat")
check("no font override still defaults to DejaVu Sans",
      caplib.style_line("Default", {"size": "m"}).split(",")[1] == "DejaVu Sans")

print("== Round-13: compound editing tools ==")
import agent_tools                                            # noqa: E402

# cut_silences: cuts every gap >= threshold, keeping padding around speech.
# NO transcript here, so it falls back to the quiet-waveform spans — the only
# signal a speechless video (slideshow, montage) offers.
_cs = DropCtx({"keep": [[0.0, 60.0]]})
_cs.index = {"words": [], "video": {"duration": 60.0},
             "silences": [[10.0, 12.0], [20.0, 25.0], [30.0, 30.3]]}
r = agent_tools.cut_silences(_cs, min_silence_s=0.5, padding_s=0.12)
check("cut_silences cut the two long gaps, kept the sub-padding one",
      r.startswith("EDL v") and "cut 2 quiet span" in r)
_kept = output_duration([list(x) for x in _cs.written["keep"]])
check("cut_silences kept ~53.5s (60 - 1.76 - 4.76)",
      53.0 < _kept < 54.0)
_cs2 = DropCtx({"keep": [[0.0, 60.0]]})
_cs2.index = {"words": [], "video": {"duration": 60.0}, "silences": []}
check("cut_silences reports nothing to cut when there are no silences",
      "nothing to cut by silence" in agent_tools.cut_silences(_cs2))

# Round 40 regression — the gameplay clip that got told it was already tight.
# Continuous game audio keeps the waveform above the noise floor, so
# silencedetect returns NOTHING while the player says nothing for most of the
# clip. "Silence" must mean nobody talking, or this user is lied to again.
# (DropCtx is a 60s double, so the real 2-minute case is scaled to fit it.)
_gp = DropCtx({"keep": [[0.0, 60.0]]})
_gp.index = {"video": {"duration": 60.0}, "silences": [],
             "words": ([{"w": "a", "t0": i * 0.5, "t1": i * 0.5 + 0.4}
                        for i in range(16)] +            # talks 0.0-7.9s
                       [{"w": "b", "t0": 50 + i * 0.5, "t1": 50 + i * 0.5 + 0.4}
                        for i in range(12)])}            # talks 50.0-55.9s
_blocked = agent_tools.cut_silences(
    _gp, min_silence_s=0.7, padding_s=0.12)
check("cut_silences never refuses a mostly-nonquiet trim: nothing quiet, "
      "NO CHANGE with the kept gaps and the opt-in (#1078)",
      _blocked.startswith("NO CHANGE") and "REJECTED" not in _blocked and
      "KEPT 2 of 2" in _blocked and "allow_nonquiet=true" in _blocked and
      _gp.written is None)
# Ticket #1078: the same trim with one truly silent gap among sounded ones
# cuts the silent one and keeps the sounded ones, instead of refusing all.
_mq = DropCtx({"keep": [[0.0, 60.0]]})
_mq.index = {"video": {"duration": 60.0}, "silences": [[7.9, 14.0]],
             "words": ([{"w": "a", "t0": i * 0.5, "t1": i * 0.5 + 0.4}
                        for i in range(16)] +            # talks 0.0-7.9s
                       [{"w": "c", "t0": 14 + i * 0.5, "t1": 14 + i * 0.5 + 0.4}
                        for i in range(4)] +             # talks 14.0-15.9s
                       [{"w": "b", "t0": 50 + i * 0.5, "t1": 50 + i * 0.5 + 0.4}
                        for i in range(12)])}            # talks 50.0-55.9s
_mr = agent_tools.cut_silences(_mq, min_silence_s=0.7, padding_s=0.12)
_mkept = output_duration([list(x) for x in (_mq.written or {}).get("keep", [[0, 60]])])
check("cut_silences cuts the quiet gap and keeps the sounded ones (#1078)",
      _mr.startswith("EDL v") and "cut 1 quiet gap" in _mr and
      "KEPT" in _mr and "allow_nonquiet=true" in _mr and 54.0 < _mkept < 57.5)
from tool_outcome import from_legacy as _fl                   # noqa: E402
check("...and neither answer counts as a refusal (#1078)",
      _fl(_blocked).status == "success" and _fl(_mr).status == "success")
_gr = agent_tools.cut_silences(
    _gp, min_silence_s=0.7, padding_s=0.12, allow_nonquiet=True)
check("cut_silences finds the pauses a game/music bed hides from silencedetect",
      _gr.startswith("EDL v") and "gap(s) in the speech" in _gr)
check("...and says the cut audio was NOT actually quiet",
      "HONESTY" in _gr and "NOT quiet" in _gr)
_gkept = output_duration([list(x) for x in _gp.written["keep"]])
check("...cutting the ~42s + ~4s nobody was talking over, keeping the talking",
      13.0 < _gkept < 16.0)
check("find_silences reports talking gaps, not an empty waveform answer",
      "gap(s) in the speech" in agent_tools.find_silences(_gp))

# remove_filler_words: cuts exact word spans for um/uh/etc.
_fw = DropCtx({"keep": [[0.0, 60.0]]})
_fw.index = {"video": {"duration": 60.0}, "silences": [], "words": [
    {"w": "So", "t0": 0.0, "t1": 0.4}, {"w": "um,", "t0": 0.4, "t1": 0.9},
    {"w": "this", "t0": 0.9, "t1": 1.3}, {"w": "uh", "t0": 5.0, "t1": 5.4},
    {"w": "works", "t0": 5.4, "t1": 6.0}]}
r = agent_tools.remove_filler_words(_fw)
check("remove_filler_words cut the um and uh spans",
      r.startswith("EDL v") and "'uh'×1" in r and "'um'×1" in r)
_fw2 = DropCtx({"keep": [[0.0, 60.0]]})
_fw2.index = {"video": {"duration": 60.0}, "silences": [],
              "words": [{"w": "clean", "t0": 0.0, "t1": 0.5}]}
check("remove_filler_words reports none found when transcript is clean",
      "No filler words" in agent_tools.remove_filler_words(_fw2))

check("both compound tools are registered write tools",
      {"cut_silences", "remove_filler_words"} <= agent_tools.WRITE_TOOLS and
      "cut_silences" in agent_tools.capabilities_digest())

print("== Round-13: add_music clamps to FULL program duration ==")
_mus_asset = {"kind": "music", "storage_key": "music/1/song.mp3"}
_am_edl = {"keep": [[0.0, 30.0]], "inserts": [
    {"id": "ins1", "asset_key": "clips/1/b.mp4", "kind": "video",
     "at_output_s": 30.0, "duration_s": 10.0}]}
_am = ToolCtx(json.loads(json.dumps(_am_edl)), asset=_mus_asset)
r = agent_tools.add_music(_am, "music/1/song.mp3", 0, 40)
check("music end reaches 40s (30s kept + 10s insert), not clamped to 30",
      _am.written["music"][-1]["end"] == 40.0)

print("== Round-13: full index in context (Q1) ==")
import agent_loop                                             # noqa: E402
_short_index = {
    "video": {"duration": 120.0, "fps": 30, "width": 1920, "height": 1080,
              "has_audio": True},
    "sentences": [{"id": "s1", "t0": 0.0, "t1": 3.0, "text": "Hello there."},
                  {"id": "s2", "t0": 3.0, "t1": 6.0, "text": "Second line."}],
    "words": [{"w": "Hello", "t0": 0.0, "t1": 0.5}],
    "shots": [{"id": 1, "start": 0.0, "end": 6.0,
               "caption": {"setting": "office", "people": "one man",
                           "action": "talking", "on_screen_text": ""}}],
    "silences": [], "language": "en"}
_full = agent_loop._index_summary(_short_index)
# v10: the index summary is transcript + shot BOUNDARIES + language — the
# picture itself is the filmstrip tiles, so no caption prose is inlined.
check("short video inlines the COMPLETE transcript + boundaries + language",
      "COMPLETE" in _full and "Second line." in _full and
      "SHOT BOUNDARIES" in _full and
      "LANGUAGE OF THE SPEECH IN THE FOOTAGE: en" in _full)
# v10: the ONLY gate on inlining is the char budget — a 1-hour video whose
# transcript is two lines still inlines them (nothing is gained by hiding
# two lines behind a tool call). Overflow the budget to see the elision.
_long_index = dict(_short_index,
                   video=dict(_short_index["video"], duration=3600.0),
                   sentences=[{"id": f"s{i}", "t0": float(i),
                               "t1": float(i) + 1.0,
                               "text": f"Sentence number {i} keeps talking "
                                       "about the thing at hand."}
                              for i in range(1500)])
_elided = agent_loop._index_summary(_long_index)
check("over-budget transcript falls back to elided summary + retrieval "
      "pointers",
      "COMPLETE" not in _elided and "get_transcript" in _elided)

print("== Round-13: render verification (duration check) ==")
import media                                                 # noqa: E402
import renderer                                               # noqa: E402
_ok_edl = {"keep": [[0.0, 10.0]]}
_orig_black = media.black_seconds
media.black_seconds = lambda *a, **k: 0.0        # keep the check pure (no ffmpeg)
try:
    renderer._verify_render(_ok_edl, "x.mp4", 10.0, 1, "preview")
    check("a correct-length render passes verification", True)
    try:
        renderer._verify_render(_ok_edl, "x.mp4", 4.0, 1, "preview")
        check("a wrong-length render is rejected", False)
    except media.MediaError as e:
        check("a wrong-length render raises MediaError",
              "wrong length" in str(e))
finally:
    media.black_seconds = _orig_black

print("== Round-13 review fixes ==")
# remove_filler_words: multi-word phrases now match consecutive words
_fwp = DropCtx({"keep": [[0.0, 60.0]]})
_fwp.index = {"video": {"duration": 60.0}, "silences": [], "words": [
    {"w": "So", "t0": 0.0, "t1": 0.4}, {"w": "you", "t0": 0.4, "t1": 0.7},
    {"w": "know", "t0": 0.7, "t1": 1.0}, {"w": "this", "t0": 1.0, "t1": 1.3}]}
r = agent_tools.remove_filler_words(_fwp, words=["you know"])
check("remove_filler_words matches a multi-word phrase",
      r.startswith("EDL v") and "'you know'×1" in r)
# default list no longer cuts affirmations (uh-huh / mm / hmm)
_fwa = DropCtx({"keep": [[0.0, 60.0]]})
_fwa.index = {"video": {"duration": 60.0}, "silences": [], "words": [
    {"w": "uh-huh", "t0": 0.0, "t1": 0.5}, {"w": "yeah", "t0": 0.5, "t1": 1.0},
    {"w": "mm", "t0": 1.0, "t1": 1.3}]}
check("default filler list no longer cuts affirmations",
      "No filler words" in agent_tools.remove_filler_words(_fwa))

# render verification: black check is relative to the SOURCE, duration clamps
import media                                                  # noqa: E402
import renderer                                               # noqa: E402
_ob = media.black_seconds
try:
    # Finals carry the branded end card, so the rendered file is longer than
    # the EDL by exactly that much. Every expectation below is programme+outro.
    _OUT = renderer.outro_seconds(False)
    media.black_seconds = lambda p, d=None, **_k: d      # every frame black
    try:
        renderer._verify_render({"keep": [[0.0, 10.0]]}, "out.mp4", 10.0 + _OUT,
                                1, "final", src_path="src.mp4", src_dur=10.0)
        check("mostly-black output passes when the SOURCE is also black", True)
    except media.MediaError:
        check("mostly-black output passes when the SOURCE is also black", False)
    media.black_seconds = lambda p, d=None, **_k: (d if "out" in p else 0.0)
    try:
        renderer._verify_render({"keep": [[0.0, 10.0]]}, "out.mp4", 10.0 + _OUT,
                                1, "final", src_path="src.mp4", src_dur=10.0)
        check("newly-black output (black where source wasn't) is rejected", False)
    except media.MediaError as e:
        check("newly-black output (black where source wasn't) is rejected",
              "black" in str(e))
    media.black_seconds = lambda p, d=None, **_k: 0.0
    try:
        # keep claims 120s but real source is 90s; a 90s output must PASS
        renderer._verify_render({"keep": [[0.0, 120.0]]}, "out.mp4", 90.0 + _OUT,
                                1, "final", src_path="s", src_dur=90.0)
        check("duration check clamps keep ends to the real source duration", True)
    except media.MediaError:
        check("duration check clamps keep ends to the real source duration", False)
finally:
    media.black_seconds = _ob

print("== image provider switch (independent of the chat provider) ==")
import config as _cfg                                         # noqa: E402
import llm as _llm                                           # noqa: E402
_save = (_cfg.IMAGE_BASE_URL, _cfg.IMAGE_API_KEY,
         _cfg.IMAGE_GEN_MODEL, _cfg.IMAGE_API_URL)
try:
    _cfg.IMAGE_API_KEY = "k"
    _cfg.IMAGE_GEN_MODEL = "grok-imagine-image-quality"
    _cfg.IMAGE_API_URL = ""
    _cfg.IMAGE_BASE_URL = "https://api.x.ai/v1"
    check("xAI base -> openai image provider (generate only, no editing)",
          _llm.image_provider() == "openai" and _llm.image_available()
          and not _llm.image_edit_available())
    _cfg.IMAGE_BASE_URL = \
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    check("dashscope base -> dashscope provider (editing available)",
          _llm.image_provider() == "dashscope" and _llm.image_available()
          and _llm.image_edit_available())
    _cfg.IMAGE_GEN_MODEL = ""
    check("empty IMAGE_GEN_MODEL disables image gen everywhere",
          not _llm.image_available())
finally:
    (_cfg.IMAGE_BASE_URL, _cfg.IMAGE_API_KEY,
     _cfg.IMAGE_GEN_MODEL, _cfg.IMAGE_API_URL) = _save

print("== Round-13: timeline golden vectors (cross-repo drift tripwire) ==")
import json as _json                                          # noqa: E402
with open(os.path.join(os.path.dirname(__file__),
                       "timeline_golden.json")) as _f:
    _golden = _json.load(_f)
for _c in _golden["cases"]:
    _tl = Timeline(_c["keep"], _c["inserts"])
    check(f"golden[{_c['name']}] out_duration",
          _tl.out_duration == _c["out_duration"])
    check(f"golden[{_c['name']}] src_to_out",
          all(_tl.src_to_out(t) == exp for t, exp in _c["src_to_out"]))
    check(f"golden[{_c['name']}] out_to_src",
          all(_tl.out_to_src(t) == exp for t, exp in _c["out_to_src"]))

print("== Round-16: frame_at never lies about writing a frame ==")
# Regression: an index died with "[Errno 2] ... thumbs/shot_1.jpg" and the
# user was told "I couldn't analyze that video. Try a different format like
# mp4" — for a video that HAD been analyzed fine. Cause: through ffmpeg 6 a
# seek past the last frame exits 0 without writing the file, so frame_at
# reported success, the caller kept the path, and the upload blew up. These
# stub media.run to play each ffmpeg behaviour without invoking ffmpeg.
import media as mediamod                                      # noqa: E402

_real_run = mediamod.run
_tmpd = tempfile.mkdtemp()


def _stub_run(behaviours):
    """behaviours: list of 'nothing' | 'empty' | 'frame' | 'fail', one per
    ffmpeg invocation, so seek-fallback ordering is testable."""
    calls = {"n": 0}

    def _run(cmd, timeout=None, progress_cb=None, expected_out_s=None):
        b = behaviours[min(calls["n"], len(behaviours) - 1)]
        calls["n"] += 1
        dst = cmd[-1]
        if b == "fail":
            raise mediamod.MediaError("ffmpeg failed: synthetic")
        if b == "empty":
            open(dst, "wb").close()
        elif b == "frame":
            with open(dst, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0jpegbytes")
        return ""
    return _run, calls


try:
    # ffmpeg 5.x flavour: exit 0, no file. MUST raise, not return a bad path.
    mediamod.run, _c = _stub_run(["nothing", "nothing"])
    _dst = os.path.join(_tmpd, "a.jpg")
    try:
        mediamod.frame_at("p.mp4", 99.0, _dst)
        check("exit-0-but-no-file raises instead of returning a phantom path",
              False)
    except mediamod.MediaError as e:
        check("exit-0-but-no-file raises instead of returning a phantom path",
              "no frame at 99.000s" in str(e) and "wrote no frame" in str(e))
    # Three now: input seek, output seek, and the fully explicit
    # -map/-f image2 -update 1 form for builds where the image2 muxer refuses
    # to guess that a filename with no %d is a single still.
    check("every seek mode is tried before giving up", _c["n"] == 3)

    # A zero-byte file must not pass as a frame, and must not be left behind
    # to fool the next existence check.
    mediamod.run, _c = _stub_run(["empty", "empty"])
    _dst = os.path.join(_tmpd, "b.jpg")
    try:
        mediamod.frame_at("p.mp4", 1.0, _dst)
        check("zero-byte output is rejected", False)
    except mediamod.MediaError:
        check("zero-byte output is rejected", True)
    check("zero-byte leftover is cleaned up", not os.path.exists(_dst))

    # The happy path still returns, and stops after the fast seek.
    mediamod.run, _c = _stub_run(["frame"])
    _dst = os.path.join(_tmpd, "c.jpg")
    check("a real frame returns the path", mediamod.frame_at("p.mp4", 1.0,
                                                             _dst) == _dst)
    check("fast input seek alone is enough on the happy path", _c["n"] == 1)

    # Sparse keyframes / edit lists (phone screen recordings): input seek
    # yields nothing, output seek lands the frame — must recover, not fail.
    mediamod.run, _c = _stub_run(["nothing", "frame"])
    _dst = os.path.join(_tmpd, "d.jpg")
    check("output seek recovers a frame input seek missed",
          mediamod.frame_at("p.mp4", 5.0, _dst) == _dst and _c["n"] == 2)

    # A hard ffmpeg error on the first mode still gets the second chance.
    mediamod.run, _c = _stub_run(["fail", "frame"])
    _dst = os.path.join(_tmpd, "e.jpg")
    check("a failed input seek still tries output seek",
          mediamod.frame_at("p.mp4", 5.0, _dst) == _dst)

    # ...and when BOTH seek modes come back empty, the explicit muxer form is
    # the last chance. Whole paid turns went blind on 2026-07-25 because
    # look_at could not land a single frame off a proxy that rendered fine.
    mediamod.run, _c = _stub_run(["fail", "nothing", "frame"])
    _dst = os.path.join(_tmpd, "f.jpg")
    check("the explicit -update 1 form is the last chance",
          mediamod.frame_at("p.mp4", 5.0, _dst) == _dst and _c["n"] == 3)
    _explicit = []
    mediamod.run = lambda cmd, **kw: (_explicit.append(list(cmd)), "")[1]
    try:
        mediamod.frame_at("p.mp4", 5.0, os.path.join(_tmpd, "g.jpg"))
    except mediamod.MediaError:
        pass
    check("the last attempt pins the video stream and names the muxer",
          _explicit and "-update" in _explicit[-1]
          and "0:v:0" in _explicit[-1] and "image2" in _explicit[-1])
finally:
    mediamod.run = _real_run

# v10: the cosmetic artifact is the FILMSTRIP. The indexer must treat it as
# cosmetic — a tile failure degrades to a warning, never fails the job —
# while the proxy upload stays load-bearing. Shipped source is checked so
# the isolation can't be refactored away silently.
_idx_src = open(os.path.join(os.path.dirname(__file__), "..",
                             "indexer.py")).read()
_idx_fns = {node.name: node for node in ast.walk(ast.parse(_idx_src))
            if isinstance(node, ast.FunctionDef)}
check("index job found", "run_index_job" in _idx_fns)
check("tile builder found", "_build_and_upload_tiles" in _idx_fns)
_guarded = []
for fn_name in ("run_index_job", "_build_and_upload_tiles"):
    for node in ast.walk(_idx_fns[fn_name]):
        if isinstance(node, ast.Try):
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and
                        getattr(sub.func, "attr", "") in ("upload_file",
                                                          "result")):
                    _guarded.append(sub.lineno)
check("tile + required uploads resolve inside try blocks",
      len(_guarded) >= 2)
check("a filmstrip failure degrades to a warning",
      "filmstrip build failed" in _idx_src and
      "filmstrip tiles" in _idx_src)
# ...and the load-bearing ones are NOT best-effort: a proxy that never reached
# storage is an index that cannot be previewed or looked at, so it must raise.
check("the proxy upload still fails the job",
      "proxy upload failed" in _idx_src and "raise" in _idx_src)
# Tiles are addressed positionally (time order), so a mid-strip upload
# failure truncates the strip rather than mislabeling later tiles.
check("tile keys stay in time order and stop at the first hole",
      "keys.append(ok[i])" in _idx_src and "break" in _idx_src)
_tiles_src = open(os.path.join(os.path.dirname(__file__), "..",
                               "tiles.py")).read()
check("tile frame seeks are clamped to the decodable range",
      "seek_ceiling" in _idx_src and "min(t, seek_ceiling)" in _tiles_src)

print("== Round-16b: probe describes the video a PLAYER shows ==")
# Regression: an index claimed 16.654s / 1284x2778 portrait for a clip whose
# own proxy came out 2.374s / 1558x720 landscape. The agent announced "0.3 min"
# while the player showed 0:02, and every shot pointed past the last frame —
# which is what made shot_1's thumbnail unmakeable in the first place.
_probe_json = {
    "format": {"duration": "16.654"},
    "streams": [
        {"codec_type": "video", "width": 1284, "height": 2778,
         "duration": "2.374", "r_frame_rate": "600/1",
         "avg_frame_rate": "14517/250",
         "side_data_list": [{"side_data_type": "Display Matrix",
                             "rotation": 90}]},
        {"codec_type": "audio", "duration": "16.654"},
    ],
}
_real_run2 = mediamod.run
try:
    mediamod.run = lambda *a, **k: _json.dumps(_probe_json)
    _p = mediamod.probe("phone.mp4")
    # display size, not coded size: ffmpeg auto-rotates before -vf, so the
    # 1558x720 proxy it produced was landscape while the index said portrait
    check("rotated source reports DISPLAY size (landscape)",
          (_p["width"], _p["height"]) == (2778, 1284))
    check("container duration is still what a player shows",
          _p["duration"] == 16.654)
    check("picture track's own length is reported separately",
          _p["video_duration"] == 2.374)
    check("fps + vfr unchanged", _p["fps"] == 58.068 and _p["vfr"] is True)

    # 180 must NOT swap; 0/absent must not swap
    _probe_json["streams"][0]["side_data_list"] = [{"rotation": 180}]
    check("180 rotation does not swap width/height",
          (mediamod.probe("x")["width"], mediamod.probe("x")["height"])
          == (1284, 2778))
    _probe_json["streams"][0]["side_data_list"] = [{"rotation": -90}]
    check("-90 rotation swaps too",
          mediamod.probe("x")["width"] == 2778)
    del _probe_json["streams"][0]["side_data_list"]
    _probe_json["streams"][0]["tags"] = {"rotate": "90"}
    check("older ffprobe 'rotate' tag is honoured",
          mediamod.probe("x")["width"] == 2778)
    del _probe_json["streams"][0]["tags"]
    check("unrotated source keeps coded size",
          (mediamod.probe("x")["width"], mediamod.probe("x")["height"])
          == (1284, 2778))
    # a container with no per-stream duration must not crash or invent one
    del _probe_json["streams"][0]["duration"]
    check("missing per-stream duration -> video_duration None",
          mediamod.probe("x")["video_duration"] is None)
finally:
    mediamod.run = _real_run2

# make_proxy holds the last frame when the picture track runs out early.
_enc_calls = []


def _fake_encode(src, dst, fps, vfr, has_audio, pad_s=0.0, progress_cb=None,
                 expected_out_s=None, lead=False):
    _enc_calls.append(round(pad_s, 3))


_real_enc, _real_probe = mediamod._encode_proxy, mediamod.probe
try:
    mediamod._encode_proxy = _fake_encode
    # picture ends at 2.374 of a 16.654s recording -> pad the 14.28s remainder
    mediamod.probe = lambda p: {"duration": 16.672, "video_duration": 2.374}
    _enc_calls.clear()
    mediamod.make_proxy("s", "d", 58.068, True, True, duration=16.654)
    check("short picture track triggers a second, padded encode",
          len(_enc_calls) == 2 and _enc_calls[0] == 0.0)
    check("pad exactly covers the gap (14.28s)", _enc_calls[1] == 14.28)

    # a normal video must never be re-encoded
    mediamod.probe = lambda p: {"duration": 16.67, "video_duration": 16.67}
    _enc_calls.clear()
    mediamod.make_proxy("s", "d", 30.0, False, True, duration=16.654)
    check("normal video encodes once, unpadded", _enc_calls == [0.0])

    # rounding on the last frame must not trip it
    mediamod.probe = lambda p: {"duration": 16.65, "video_duration": 16.42}
    _enc_calls.clear()
    mediamod.make_proxy("s", "d", 30.0, False, True, duration=16.654)
    check("last-frame rounding is not mistaken for a short track",
          _enc_calls == [0.0])

    # no duration passed -> caller opted out, single encode, no probe
    mediamod.probe = lambda p: (_ for _ in ()).throw(AssertionError("probed"))
    _enc_calls.clear()
    mediamod.make_proxy("s", "d", 30.0, False, True)
    check("without an expected duration make_proxy stays a single encode",
          _enc_calls == [0.0])
finally:
    mediamod._encode_proxy, mediamod.probe = _real_enc, _real_probe

# The final render (from the ORIGINAL) must hold the frame exactly like the
# proxy, or an approved preview and its export disagree.
_pad_tl = Timeline([[0.0, 16.654]], [])
_g = build_filtergraph({"keep": [[0.0, 16.654]], "captions": {"enabled": False}},
                       16.654, True, _pad_tl, None, [], {"words": []}, True,
                       W=720, H=1280, fps=30.0, src_w=720, src_h=1280,
                       src_pad=14.28)
check("render holds the last frame across a short picture track",
      "tpad=stop_mode=clone:stop_duration=14.280" in _g and "[vpad]" in _g)
_g0 = build_filtergraph({"keep": [[0.0, 16.654]], "captions": {"enabled": False}},
                        16.654, True, _pad_tl, None, [], {"words": []}, True,
                        W=720, H=1280, fps=30.0, src_w=720, src_h=1280)
check("a normal render graph is untouched (no tpad)",
      "tpad" not in _g0 and "[vpad]" not in _g0)
_gs = build_filtergraph({"keep": [[0.0, 5.0], [8.0, 16.0]],
                         "captions": {"enabled": False}},
                        16.654, True, Timeline([[0.0, 5.0], [8.0, 16.0]], []),
                        None, [], {"words": []}, True,
                        W=720, H=1280, fps=30.0, src_w=720, src_h=1280,
                        src_pad=14.28)
check("multi-segment renders split from the padded source, not the raw one",
      "[vpad]split=2" in _gs)


# ---------------------------------------------------------------- #
#  Round-18: a stale program-time effect can't reject a cut          #
# ---------------------------------------------------------------- #
# Regression from production (project 39, EDL v8): the agent tried to trim the
# screen-recording UI off both ends and BOTH cuts were rejected by a zoom that
# the cut itself invalidated —
#   cut_range{"start": 0.0, "end": 2.0}   -> REJECTED: effects.zooms[2]: end
#                                            14.5 exceeds the limit 13.4s.
#   cut_range{"start": 13.4, "end": 15.4} -> REJECTED: (same)
# It then burned 4 calls deleting and re-adding the zooms by hand. Worse, the
# surviving zoom silently kept its old output time and so landed on DIFFERENT
# footage after the shift.
print("== round-18: cuts are not blocked by their own side effects ==")

from agent_tools import _write_keep, cut_range              # noqa: E402
from timeline import remap_program_span                     # noqa: E402


class EdlStubCtx(StubCtx):
    """Exercises the real _write_keep -> validate_edl path."""

    def __init__(self, index, duration, edl):
        super().__init__(index, duration)
        self._rows = [{"version": 8, "json": edl}]
        self.versions_written = []

    def latest_edl(self):
        return self._rows[-1]

    def write_edl(self, new_edl_dict, change_desc):
        prev = self.latest_edl()
        try:
            normalized = validate_edl(new_edl_dict, self.duration).model_dump()
        except EDLValidationError as e:
            return f"REJECTED (EDL v{prev['version']} unchanged): {e}"
        if edl_signature(normalized) == edl_signature(prev["json"]):
            return "NO CHANGE"
        v = prev["version"] + 1
        self._rows.append({"version": v, "json": normalized})
        self.versions_written.append(v)
        return f"EDL v{prev['version']} -> v{v}: {change_desc}."


# The real v8, byte for byte.
def _v8():
    return {"keep": [[0.0, 15.4]], "music": [], "volume": [],
            "effects": {"grade": "cinematic", "zooms": [
                {"id": "zm1", "start": 0.3, "end": 2.0, "strength": 0.2,
                 "mode": "push_in"},
                {"id": "zm2", "start": 8.5, "end": 11.0, "strength": 0.25,
                 "mode": "ease"},
                {"id": "zm3", "start": 12.0, "end": 14.5, "strength": 0.2,
                 "mode": "push_in"}]}}


_idx18 = {"words": [], "silences": []}
ctx18 = EdlStubCtx(_idx18, 16.654, _v8())
r18 = cut_range(ctx18, 0.0, 2.0)
check("the production cut that used to be rejected now succeeds",
      r18.startswith("EDL v8 -> v9") and "REJECTED" not in r18)
_z18 = {z["id"]: (z["start"], z["end"])
        for z in ctx18.latest_edl()["json"]["effects"]["zooms"]}
check("zm1 is dropped — the footage it zoomed on was cut away",
      "zm1" not in _z18)
check("zm2 follows its footage 2s earlier (8.5-11.0 -> 6.5-9.0)",
      _z18["zm2"] == (6.5, 9.0))
check("zm3 shifts with the cut too (12.0-14.5 -> 10.0-12.5)",
      _z18["zm3"] == (10.0, 12.5))
check("every surviving zoom fits the new 13.4s program",
      all(e <= 13.4 + 0.01 for _, e in _z18.values()))
check("the agent is told what moved and why",
      "zm1" in r18 and "no longer in the edit" in r18
      and "stays on the same footage" in r18)

# The other real call: trimming the TAIL must not disturb what precedes it.
ctx18b = EdlStubCtx(_idx18, 16.654, _v8())
r18b = cut_range(ctx18b, 13.4, 15.4)
_z18b = {z["id"]: (z["start"], z["end"])
         for z in ctx18b.latest_edl()["json"]["effects"]["zooms"]}
check("the tail cut that used to be rejected now succeeds",
      r18b.startswith("EDL v8 -> v9"))
check("a tail cut leaves earlier zooms exactly where they were",
      _z18b["zm1"] == (0.3, 2.0) and _z18b["zm2"] == (8.5, 11.0))
check("a zoom straddling the cut keeps only the surviving part",
      _z18b["zm3"] == (12.0, 13.4))

# Program-anchored collections clamp instead of following content.
_mv = {"keep": [[0.0, 15.4]],
       "music": [{"id": "mus1", "storage_key": "music/1/a.mp3", "start": 0.0,
                  "end": 15.4, "gain_db": -18.0, "duck": True},
                 {"id": "mus2", "storage_key": "music/1/b.mp3", "start": 14.0,
                  "end": 15.4, "gain_db": -18.0, "duck": True}],
       "voiceover": [{"id": "vo1", "asset_key": "music/1/v.mp3",
                      "start_output_s": 14.5, "gain_db": 0.0}],
       "volume": []}
ctx18c = EdlStubCtx(_idx18, 16.654, _mv)
r18c = cut_range(ctx18c, 0.0, 2.0)
_j = ctx18c.latest_edl()["json"]
check("music under the whole video still covers the shortened program",
      r18c.startswith("EDL v8 -> v9")
      and _j["music"][0]["start"] == 0.0 and _j["music"][0]["end"] == 13.4)
check("music starting past the new end is dropped, not left to reject the cut",
      all(m["id"] != "mus2" for m in _j["music"]))
check("voiceover starting past the new end is dropped too",
      _j["voiceover"] == [])
check("music/voiceover removals are disclosed",
      "mus2" in r18c and "vo1" in r18c)

# A cut that touches nothing must stay byte-identical.
ctx18d = EdlStubCtx(_idx18, 16.654, _v8())
r18d = cut_range(ctx18d, 15.0, 15.4)
check("a cut clear of every effect leaves the zooms untouched",
      r18d.startswith("EDL v8 -> v9")
      and [(z["start"], z["end"])
           for z in ctx18d.latest_edl()["json"]["effects"]["zooms"]]
      == [(0.3, 2.0), (8.5, 11.0), (12.0, 14.5)])

# The mapping itself.
_ot, _nt = Timeline([[0.0, 15.4]]), Timeline([[0.0, 5.0], [10.0, 15.4]])
check("a span straddling an internal cut maps to one contiguous span",
      remap_program_span(_ot, _nt, 3.0, 12.0) == (3.0, 7.0))
check("a span wholly inside a removed region maps to nothing",
      remap_program_span(_ot, _nt, 6.0, 9.0) is None)

# ---------------------------------------------------------------- #
#  Round-18: Deepgram transcription (parsing/dispatch/fallback)      #
# ---------------------------------------------------------------- #
# The live call needs a real key and is NOT covered here — everything below is
# the logic around it, which is where the bugs would be.
print("== round-18: deepgram transcription ==")

import tempfile                                             # noqa: E402
import types                                                # noqa: E402
import transcribe as tr                                     # noqa: E402


def _raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True


_dg_ok = {"results": {"channels": [{
    "detected_language": "en",
    "alternatives": [{"words": [
        {"word": "damn", "punctuated_word": "Damn.", "start": 8.1, "end": 8.5},
        {"word": "ok", "punctuated_word": "OK", "start": 9.0, "end": 9.24},
    ]}]}]}}
_w, _lang = tr._parse_deepgram(_dg_ok)
check("deepgram words keep the punctuation group_sentences splits on",
      [x.w for x in _w] == ["Damn.", "OK"])
check("deepgram word timestamps survive", (_w[0].t0, _w[0].t1) == (8.1, 8.5))
check("deepgram detected language is used", _lang == "en")
check("punctuated deepgram words group into sentences",
      [s.text for s in group_sentences(_w)] == ["Damn.", "OK"])
check("a deepgram word with no timestamps raises, never a silent gap",
      _raises(lambda: tr._parse_deepgram({"results": {"channels": [{
          "alternatives": [{"words": [{"word": "hi"}]}]}]}})))
# An empty transcript is what the agent turns into "this video has no speech" —
# a shape we don't understand must never masquerade as that.
check("an unrecognised deepgram shape raises instead of 'no speech'",
      _raises(lambda: tr._parse_deepgram({"results": {"channels": []}}))
      and _raises(lambda: tr._parse_deepgram({})))
check("deepgram falling back to the bare 'word' still works",
      [x.w for x in tr._parse_deepgram({"results": {"channels": [{
          "alternatives": [{"words": [
              {"word": "hi", "start": 0.0, "end": 0.2}]}]}]}})[0]] == ["hi"])

# --- dispatch + fallback ---
_wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
_wav.write(b"RIFF....WAVEfmt "); _wav.close()

_orig = (wconfig.TRANSCRIBER, wconfig.DEEPGRAM_API_KEY, tr.requests,
         tr._transcribe_whisper, tr.time.sleep)
_whisper_hits = []
tr._transcribe_whisper = lambda p: (_whisper_hits.append(p) or
                                    ([Word(w="local", t0=0.0, t1=0.1)], "en"))

wconfig.TRANSCRIBER = "whisper"
_warns = []
tr.transcribe(_wav.name, _warns)
check("whisper stays the default when no deepgram key is set",
      len(_whisper_hits) == 1 and _warns == [])


class _Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload or {}, text

    def json(self):
        return self._p


def _stub_post(responses):
    calls = []

    def post(url, params=None, data=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "headers": headers})
        r = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r
    tr.requests = types.SimpleNamespace(
        post=post, RequestException=_orig[2].RequestException)
    return calls


wconfig.TRANSCRIBER = "deepgram"
wconfig.DEEPGRAM_API_KEY = "test-key"
# No real backoff in tests. tr.time IS the process-wide time module, so the
# original sleep is restored at the end of this section: left patched, it
# made every later time.sleep a no-op for the whole session (CI runs the suite
# in one process: test_q8_speed's slow library "answered" inside its 0.3 s
# deadline and deploy-cloudflare-executor failed on 0e16144f, 30 Oct).
tr.time.sleep = lambda s: None

_calls = _stub_post([_Resp(200, _dg_ok)])
_whisper_hits.clear(); _warns = []
_words, _lg = tr.transcribe(_wav.name, _warns)
check("deepgram is used when configured, whisper untouched",
      [x.w for x in _words] == ["Damn.", "OK"] and _whisper_hits == []
      and _warns == [])
check("the request carries the model, key and word-timestamp formatting",
      _calls[0]["params"]["model"] == wconfig.DEEPGRAM_MODEL
      and _calls[0]["headers"]["Authorization"] == "Token test-key"
      and _calls[0]["params"]["smart_format"] == "true")
# Round 67: brand keyterm biasing is OFF by default. The old default
# ("Valmera, valmera.io") hallucinated "Valmera." as a real customer's ENTIRE
# transcript (index 201, project 293) — the bias belongs only on deployments
# that explicitly set WHISPER_HOTWORDS for their own demo footage.
check("no keyterm biasing is sent by default (round 67)",
      "keyterm" not in _calls[0]["params"])
_saved_hot = wconfig.WHISPER_HOTWORDS
wconfig.WHISPER_HOTWORDS = "Valmera, valmera.io"
_calls = _stub_post([_Resp(200, _dg_ok)])
_whisper_hits.clear()
tr.transcribe(_wav.name, [])
check("env-set hotwords still ride along as deepgram keyterms",
      "Valmera" in _calls[0]["params"]["keyterm"])
wconfig.WHISPER_HOTWORDS = _saved_hot

# 5xx is transient -> retry, then fall back rather than fail the index.
_calls = _stub_post([_Resp(503, text="upstream"), _Resp(200, _dg_ok)])
_whisper_hits.clear(); _warns = []
_words, _lg = tr.transcribe(_wav.name, _warns)
check("a 503 is retried and the retry's transcript is used",
      len(_calls) == 2 and [x.w for x in _words] == ["Damn.", "OK"]
      and _whisper_hits == [])

# 4xx (bad key / bad audio) fails identically forever — don't burn retries.
_calls = _stub_post([_Resp(401, text="bad key")])
_whisper_hits.clear(); _warns = []
_words, _lg = tr.transcribe(_wav.name, _warns)
check("a 401 is not retried — it would fail identically forever",
      len(_calls) == 1)
check("deepgram failing falls back to local whisper, index still succeeds",
      len(_whisper_hits) == 1 and [x.w for x in _words] == ["local"])
check("the fallback is disclosed, not passed off as the good transcript",
      len(_warns) == 1 and _warns[0].startswith(tr._FALLBACK_PREFIX)
      and "less accurate" in _warns[0])

# The indexer retries transcribe() once — one index, one notice.
_calls = _stub_post([_Resp(401, text="bad key")])
tr.transcribe(_wav.name, _warns)
check("the fallback notice is not repeated when the indexer retries",
      len(_warns) == 1)

_calls = _stub_post([_orig[2].RequestException("connection reset")])
_whisper_hits.clear(); _warns = []
tr.transcribe(_wav.name, _warns)
check("a dead connection retries, then falls back",
      len(_calls) == tr.DEEPGRAM_RETRIES + 1 and len(_whisper_hits) == 1)

check("transcribe still works with no warnings list to write to",
      tr.transcribe(_wav.name)[0][0].w == "local")

(wconfig.TRANSCRIBER, wconfig.DEEPGRAM_API_KEY, tr.requests,
 tr._transcribe_whisper, tr.time.sleep) = _orig
check("the Deepgram section leaves the process-wide time.sleep as it found it",
      tr.time.sleep is _orig[4])
os.unlink(_wav.name)

# ------------------------------------------------------------------ #
# Round-19: a long index must not look frozen (or silently vanish)
# ------------------------------------------------------------------ #
# A real 19.3-min upload spent 894s inside the proxy encode reporting NOTHING:
# the job sat at 12% for 15 minutes while the customer watched a dead bar.

import indexer as idx                                        # noqa: E402

_writes = []


class _ProgDb:
    def run(self, fn, *a, **kw):
        _writes.append(a)


# The throttle is time-based; drive the clock instead of sleeping.
_clock = [1000.0]
_real_time = idx.time
idx.time = types.SimpleNamespace(monotonic=lambda: _clock[0])

_cb = idx._stage_progress(_ProgDb(), 77, 12, 30)
_cb(0.0)
check("proxy progress maps 0.0 onto the band's floor",
      _writes and _writes[-1] == (77, 12))


def _force(cb, frac):
    """Let the throttle through: pretend PROGRESS_EVERY_S elapsed."""
    _clock[0] += idx.PROGRESS_EVERY_S + 1
    cb(frac)


_force(_cb, 0.5)
check("proxy progress maps 0.5 to the band's midpoint",
      _writes[-1] == (77, 21))
_force(_cb, 1.0)
check("proxy progress maps 1.0 onto the band's ceiling (never past it)",
      _writes[-1] == (77, 30))
_force(_cb, 2.5)
check("a frac past 1.0 still cannot exceed the band",
      _writes[-1] == (77, 30))

_n = len(_writes)
_cb(0.6), _cb(0.7), _cb(0.8)
check("ffmpeg's ~2/sec progress lines are throttled, not one DB write each",
      len(_writes) == _n)


class _DeadDb:
    def run(self, fn, *a, **kw):
        raise RuntimeError("connection reset")


_dead = idx._stage_progress(_DeadDb(), 77, 12, 30)
try:
    _force(_dead, 0.5)
    check("a progress write that fails never kills the encode", True)
except Exception:
    check("a progress write that fails never kills the encode", False)

idx.time = _real_time

# The proxy is an analysis/preview artifact — encoding it at source resolution
# was 894s of pure transcode for no resolution change at all.
_pcmd = []
_real_run3 = mediamod.run
try:
    mediamod.run = lambda cmd, **kw: _pcmd.append((cmd, kw))
    mediamod._encode_proxy("s", "d", 30.0, False, True,
                           progress_cb=lambda f: None, expected_out_s=10.0)
    _cmd, _kw = _pcmd[-1]
    check("proxy scales to PROXY_HEIGHT, not the source's height",
          f"min({wconfig.PROXY_HEIGHT}\\," in " ".join(_cmd))
    check("proxy encode asks ffmpeg for progress when a callback is given",
          "-progress" in _cmd and "pipe:1" in _cmd)
    check("proxy encode hands run() the callback (so it gets the stall "
          "watchdog)", _kw.get("progress_cb") and _kw.get("expected_out_s") == 10.0)
    _pcmd.clear()
    mediamod._encode_proxy("s", "d", 30.0, False, True)
    check("no callback -> no -progress plumbing", "-progress" not in _pcmd[-1][0])
finally:
    mediamod.run = _real_run3

# Project 42: index failed, and the reaper said NOTHING because 'index' was
# missing from its notes. The customer waited 88 minutes on a spinner.
import main as workermain                                    # noqa: E402

check("a reaper-killed index tells the user (it used to say nothing)",
      bool(workermain.REAPER_NOTES.get("index")))
check("a reaper-killed preview tells the user too",
      bool(workermain.REAPER_NOTES.get("preview")))
check("every job type the reaper can fail has a note",
      all(t in workermain.REAPER_NOTES
          for t in ("index", "preview", "final", "agent_turn")))
check("the reaper's index note does not blame the user's file",
      "format" not in workermain.REAPER_NOTES["index"]
      and "wasn't a problem with your file"
      in workermain.REAPER_NOTES["index"])

# ------------------------------------------------------------------ #
# Round-19: a deploy must not spend a job's retry budget
# ------------------------------------------------------------------ #
# Job 205's third and final death was the redeploy from setting an env var.
import db as wdb                                             # noqa: E402


class _RelCur:
    # rowcount is not decoration: since round 73 set_progress RETURNS whether
    # the row was still ours, and that answer is what stops an abandoned
    # executor rendering a job its own retry has already taken over.
    def __init__(self, sink): self.sink, self.rowcount = sink, 1
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=None): self.sink.append((sql, params))
    def fetchall(self): return [{"id": 1}, {"id": 2}]


class _RelConn:
    def __init__(self): self.sql = []
    def cursor(self): return _RelCur(self.sql)


_rc = _RelConn()
check("release_jobs hands back 'n' jobs", wdb.release_jobs(_rc, [1, 2]) == 2)
_sql = _rc.sql[0][0]
check("released jobs go back to 'queued', not 'failed'",
      "state = 'queued'" in _sql and "failed" not in _sql)
check("a deploy REFUNDS the attempt it cost (this is the whole point)",
      "attempts = GREATEST(0, attempts - 1)" in _sql)
check("an agent_turn is NOT released — replaying it would re-apply side effects",
      "type <> 'agent_turn'" in _sql)
check("only a job we still hold is released",
      "state = 'running'" in _sql)
check("no ids -> no query at all", wdb.release_jobs(_RelConn(), []) == 0)

# set_progress also writes heartbeat_at, so without the same clause a job you
# cancel keeps looking ALIVE: a hung render stamped progress onto a job that
# had been 'failed' for 20 minutes, so the row read failed + 0s-old heartbeat
# and nothing in the DB could tell you whether the process had actually died.
_pc = _RelConn()
wdb.set_progress(_pc, 42, 89)
_psql = _pc.sql[0][0]
check("set_progress cannot resurrect a cancelled job's heartbeat",
      "state = 'running'" in _psql)
check("set_progress still writes the heartbeat (that is why it needs the clause)",
      "heartbeat_at = NOW()" in _psql)

# The whisper cache is a liability once whisper is only the fallback: 'medium'
# holds ~1.5GB for the process's life and that resident memory is what
# OOM-killed the worker mid-customer.
_ot = (wconfig.TRANSCRIBER, tr._transcribe_whisper, tr._transcribe_deepgram,
       tr._model)
_loaded = []
tr._model = "PRETEND-1.5GB-MODEL"


def _fake_whisper(_p):
    _loaded.append(tr._model)
    return [Word(w="x", t0=0.0, t1=0.1)], "en"


tr._transcribe_whisper = _fake_whisper
tr._transcribe_deepgram = lambda _p: (_ for _ in ()).throw(RuntimeError("down"))

wconfig.TRANSCRIBER = "deepgram"
tr.transcribe("/tmp/x.wav")
check("deepgram deployment: the fallback frees the model after use",
      tr._model is None)

tr._model = "PRETEND-1.5GB-MODEL"
wconfig.TRANSCRIBER = "whisper"
tr.transcribe("/tmp/x.wav")
check("whisper deployment: the model stays cached (it is used every index)",
      tr._model == "PRETEND-1.5GB-MODEL")

(wconfig.TRANSCRIBER, tr._transcribe_whisper, tr._transcribe_deepgram,
 tr._model) = _ot

# ══ Round 20: premium caption presets ════════════════════════════════════
print("== premium caption presets ==")
from agent_tools import add_captions, set_caption_style       # noqa: E402

PWORDS = [{"w": "So", "t0": 0.5, "t1": 0.62},
          {"w": "I'm", "t0": 0.74, "t1": 0.9},
          {"w": "22", "t0": 1.0, "t1": 1.2},
          {"w": "I", "t0": 1.3, "t1": 1.35},
          {"w": "want", "t0": 1.45, "t1": 1.65},
          {"w": "to", "t0": 1.75, "t1": 1.85},
          {"w": "create", "t0": 1.95, "t1": 2.3},
          {"w": "opportunities.", "t0": 2.4, "t1": 3.0}]
V916 = (1080, 1920)   # 9:16 vertical; frame factor = 1920/720

pevs = caplib.events_premium(PWORDS, style={"preset": "podcast"},
                             play_res=V916,
                             emphasis_words=["create", "Opportunities"])
check("reveal: one event per word", len(pevs) == len(PWORDS))
check("reveal: events start on REAL word times (never invented)",
      abs(pevs[0]["start"] - 0.5) < 1e-6 and
      abs(pevs[2]["start"] - 1.0) < 1e-6)
check("reveal: text accumulates word by word",
      [e["text"].count(r"\fnInter Display ExtraBold") for e in pevs[:3]]
      == [1, 2, 3])
check("reveal: explicit anchored geometry (no jumping)",
      pevs[0]["text"].startswith(r"{\an7\pos("))
check("reveal: the appearing word pops in",
      r"\t(0,100,\fscx108\fscy108)" in pevs[0]["text"])
check("reveal: digits render HUGE in the accent color",
      r"\1c&H4DE1FF&\fs216" in pevs[2]["text"])
check("reveal: emphasis matches case-insensitively through punctuation",
      r"\1c&H4DE1FF&\fs150" in pevs[6]["text"] and    # create -> accent
      r"\xbord26" in pevs[7]["text"])                 # opportunities. -> box
check("reveal: box text goes dark on the accent",
      r"\1c&H101010&\3c&H4DE1FF&" in pevs[7]["text"])
check("reveal: sentence punctuation is dropped from display",
      "opportunities." not in pevs[7]["text"].replace(r"\fs", ""))
check("reveal: last event holds after the final word",
      abs(pevs[-1]["end"] - (3.0 + 0.9)) < 1e-6)
check("reveal: events never overlap",
      all(pevs[i]["end"] <= pevs[i + 1]["start"] + 1e-9
          for i in range(len(pevs) - 1)))
check("premium events are flagged (skip legacy anim prefix)",
      all(e.get("premium") for e in pevs))

bevs = caplib.events_premium(PWORDS, style={"preset": "beast"},
                             play_res=V916, emphasis_words=["create"])
check("beast: uppercase by default", "CREATE" in bevs[6]["text"])
check("beast: centered anchored geometry",
      bevs[0]["text"].startswith(r"{\an5\pos("))
check("beast: whole chunk visible from the first event of the chunk",
      bevs[0]["text"].count(r"\fnAnton") >= 2)
check("beast karaoke: ONLY the spoken word carries the accent",
      all(e["text"].count("&H4DE1FF&") <= 1 for e in bevs))
first_22 = next(e for e in bevs if e["start"] == 1.0)
check("beast karaoke: inactive digits keep size but not color",
      r"\fs" in first_22["text"])

kevs = caplib.events_premium(PWORDS, style={"preset": "karaoke"},
                             play_res=V916)
active_k = next(e for e in kevs if e["start"] == 1.95)
check("karaoke preset: the accent box FOLLOWS the spoken word",
      r"\1c&H101010&\3c&H4DE1FF&\xbord" in active_k["text"])

eevs = caplib.events_premium(PWORDS, style={"preset": "elegant"},
                             play_res=V916, emphasis_words=["create"])
check("elegant: static chunks, not per-word events",
      1 <= len(eevs) < len(PWORDS))
check("elegant: fade entrance", r"\fad(180,140)" in eevs[0]["text"])
check("elegant: serif italic accent",
      any(rf"\fn{caplib.SERIF_FONT}\i1" in e["text"] for e in eevs))

# style overrides
uevs = caplib.events_premium(PWORDS[:2],
                             style={"preset": "beast", "uppercase": False,
                                    "position": "bottom",
                                    "highlight_color": "#FF0000"},
                             play_res=V916)
check("uppercase override respected", "So" in uevs[0]["text"])
check("highlight_color drives the accent", "&H0000FF&" in uevs[0]["text"])

# premium style lines use the real fonts, no synthetic bold
sline = caplib.style_line("Default", {"preset": "podcast"}, V916)
check("podcast style line: Inter Display ExtraBold, Bold=0",
      "Inter Display ExtraBold" in sline and ",0,0,0,0,100,100," in sline)
check("legacy style line unchanged without a preset",
      "DejaVu Sans" in caplib.style_line("Default", None, V916))
check("'classic' preset = the legacy look",
      "DejaVu Sans" in caplib.style_line("Default", {"preset": "classic"},
                                         V916))

# manual premium items: preset look, VERBATIM text (no invented emphasis)
tl_p = Timeline([[0, 10]])
mevs = caplib.events_from_items(
    [{"text": "Chapter 22 begins", "start": 2, "end": 4,
      "style": {"preset": "beast"}}], tl_p, V916)
check("manual premium item: uppercase + geometry + flagged",
      "CHAPTER 22" in mevs[0]["text"] and "BEGINS" in mevs[0]["text"] and
      r"{\an5\pos(" in mevs[0]["text"] and mevs[0]["premium"])
check("manual premium item: dictated digits NOT auto-emphasized",
      "&H4DE1FF&" not in mevs[0]["text"])

# build_ass dispatches presets end-to-end
with tempfile.TemporaryDirectory() as td:
    pa = caplib.build_ass(
        {"captions": {"mode": "from_transcript",
                      "style": {"preset": "podcast"},
                      "emphasis_words": ["create"]}},
        {"words": PWORDS}, Timeline([[0, 10]]),
        os.path.join(td, "p.ass"), play_res=V916)
    pcontent = open(pa).read()
    check("build_ass premium: preset font in styles",
          "Inter Display ExtraBold" in pcontent)
    check("build_ass premium: one Dialogue per word",
          pcontent.count("Dialogue:") == len(PWORDS))

# schema: validation, normalization, signature stability
okp = validate_edl({"keep": [[0, 10]],
                    "captions": {"mode": "from_transcript",
                                 "style": {"preset": "podcast",
                                           "uppercase": False},
                                 "emphasis_words": [" create ", "", "22"]}},
                   60)
capd = okp.model_dump()["captions"]
check("schema: preset + uppercase survive validation",
      capd["style"]["preset"] == "podcast" and
      capd["style"]["uppercase"] is False)
check("schema: emphasis_words trimmed and emptied entries dropped",
      capd["emphasis_words"] == ["create", "22"])
check("schema: position default is None (presets may place)",
      capd["style"]["position"] is None)
sig1 = edl_signature(okp.model_dump())
sig2 = edl_signature(validate_edl(okp.model_dump(), 60).model_dump())
check("schema: premium EDL signature stable across re-validation",
      sig1 == sig2)
expect_reject("bad preset name",
              {"keep": [[0, 10]],
               "captions": {"mode": "from_transcript",
                            "style": {"preset": "hollywood"}}}, 60)
ok_empty = validate_edl({"keep": [[0, 10]],
                         "captions": {"mode": "from_transcript",
                                      "emphasis_words": []}}, 60)
check("schema: empty emphasis_words collapses to None (signature-safe)",
      ok_empty.model_dump()["captions"]["emphasis_words"] is None)

# fontsdir reaches the burn filter
gfp = build_filtergraph(edl, 60.0, True, tl3, "/tmp/x.ass", [], index,
                        preview=True)
check("filtergraph: fontsdir points at the bundled fonts",
      ":fontsdir='" in gfp and "worker/fonts" in gfp)

# agent tools: presets + emphasis flow through, disclosures fire
tctx = ToolCtx({"keep": [[0.0, 30.0]]})
r = add_captions(tctx, mode="from_transcript",
                 style={"preset": "podcast"},
                 emphasis_words=["money", "22"])
check("add_captions: preset + emphasis stored",
      tctx.written["captions"]["style"]["preset"] == "podcast" and
      tctx.written["captions"]["emphasis_words"] == ["money", "22"] and
      "preset podcast" in r)
tctx = ToolCtx({"keep": [[0.0, 30.0]]})
r = add_captions(tctx, mode="from_transcript", emphasis_words=["money"])
check("add_captions: emphasis without a preset disclosed",
      "only take effect with a premium preset" in r)
tctx = ToolCtx({"keep": [[0.0, 30.0]]})
r = add_captions(tctx, mode="from_transcript",
                 style={"preset": "beast", "dynamic": True},
                 max_words_per_caption=8)
check("add_captions: preset+dynamic disclosed, no legacy karaoke clamp",
      "'dynamic' flag is ignored" in r and
      tctx.written["captions"]["max_words_per_caption"] == 8)
check("add_captions: bad emphasis_words rejected",
      add_captions(ToolCtx({"keep": [[0.0, 30.0]]}),
                   mode="from_transcript",
                   emphasis_words="money").startswith("REJECTED"))
tctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": None,
                             "style": None}})
r = set_caption_style(tctx, {"preset": "podcast"},
                      emphasis_words=["future"])
check("set_caption_style: preset patch + emphasis replace",
      tctx.written["captions"]["style"]["preset"] == "podcast" and
      tctx.written["captions"]["emphasis_words"] == ["future"])
check("_parse_partial_style: preset+uppercase accepted",
      agent_tools._parse_partial_style({"preset": "beast",
                                        "uppercase": True})
      == {"preset": "beast", "uppercase": True})
check("_parse_partial_style: unknown field still rejected",
      "ERR" in agent_tools._parse_partial_style({"font": "Arial"}))

# review-round fixes
tctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": None,
                             "style": {"color": "#FFFFFF", "size": "m",
                                       "position": "bottom"}}})
r = set_caption_style(tctx, {"preset": "podcast"})
check("preset apply DROPS the stale auto-filled bottom position",
      "position" not in tctx.written["captions"]["style"])
tctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": None,
                             "style": {"position": "bottom"}}})
r = set_caption_style(tctx, {"preset": "podcast", "position": "bottom"})
check("explicitly patched position survives a preset apply",
      tctx.written["captions"]["style"]["position"] == "bottom")
tctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": 8,
                             "style": {"preset": "classic"}}})
r = set_caption_style(tctx, {"dynamic": True})
check("preset 'classic' still gets the legacy karaoke clamp",
      tctx.written["captions"]["max_words_per_caption"] == 6 and
      "at most 6" in r)
tctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": None,
                             "style": {"preset": "podcast"}}})
r = set_caption_style(tctx, emphasis_words=["future", "wealth"])
check("emphasis-only update works without a style arg",
      tctx.written["captions"]["emphasis_words"] == ["future", "wealth"] and
      "emphasis words set (2)" in r)
check("style-less, emphasis-less call rejected helpfully",
      set_caption_style(ToolCtx({"keep": [[0.0, 30.0]],
                                 "captions": {"mode": "from_transcript"}}))
      .startswith("REJECTED"))
tctx = ToolCtx({"keep": [[0.0, 30.0]],
                "captions": {"mode": "from_transcript",
                             "max_words_per_caption": None, "style": None}})
r = set_caption_style(tctx, emphasis_words=["x"])
check("emphasis without a preset disclosed in set_caption_style too",
      "only take effect with a premium preset" in r)
tctx = ToolCtx({"keep": [[0.0, 30.0]]})
r = add_captions(tctx, mode="from_transcript",
                 style={"uppercase": True})
check("uppercase without a preset disclosed in add_captions",
      "uppercase only applies with a premium preset" in r)

print("== Round-21 reliability: caption honesty + word-time clamp + "
      "pipeline version ==")
# A real music-heavy upload transcribed to ONE hallucinated word that the
# edit then cut; the agent claimed captions were on and the user saw nothing.
r = add_captions(ToolCtx({"keep": [[0.0, 30.0]]}),
                 mode="from_transcript", style={"preset": "podcast"})
check("empty transcript => explicit no-captions warning",
      "WARNING" in r and "EMPTY" in r and "NO text" in r)
_IDX_OUT = {"words": [{"w": "hey", "t0": 20.0, "t1": 20.4}]}
r = add_captions(ToolCtx({"keep": [[0.0, 10.0]]}, index=_IDX_OUT),
                 mode="from_transcript", style={"preset": "podcast"})
check("all words cut => 'not be visible' warning",
      "WARNING" in r and "not be visible" in r)
_IDX_SPARSE = {"words": [{"w": "so", "t0": 1.0, "t1": 1.2},
                         {"w": "yeah", "t0": 2.0, "t1": 2.3}]}
r = add_captions(ToolCtx({"keep": [[0.0, 30.0]]}, index=_IDX_SPARSE),
                 mode="from_transcript", style={"preset": "podcast"})
check("sparse transcript => sparse note, not a false success",
      "very sparse" in r)
_IDX_RICH = {"words": [{"w": f"w{i}", "t0": i * 1.0, "t1": i * 1.0 + 0.4}
                       for i in range(12)]}
r = add_captions(ToolCtx({"keep": [[0.0, 30.0]]}, index=_IDX_RICH),
                 mode="from_transcript", style={"preset": "podcast"})
check("healthy transcript => no caption-visibility warning",
      "WARNING" not in r and "very sparse" not in r)

# clamp_word_times: ASR on music produced a 'word' spanning 15.36-34.72s on a
# 16.65s file — ends clamp to the video, words past the end drop entirely.
_cw = schemas.clamp_word_times(
    [{"w": "ok", "t0": 15.36, "t1": 34.72},
     {"w": "ghost", "t0": 17.0, "t1": 18.0},
     {"w": "fine", "t0": 1.0, "t1": 1.5}], 16.65)
check("word ending past the video is clamped to the duration",
      any(w["w"] == "ok" and w["t1"] == 16.65 for w in _cw))
check("word starting past the video is dropped",
      not any(w["w"] == "ghost" for w in _cw))
check("in-range words come through untouched",
      any(w["w"] == "fine" and w["t0"] == 1.0 and w["t1"] == 1.5
          for w in _cw))
_cwm = schemas.clamp_word_times(
    [schemas.Word(w="tail", t0=10.0, t1=99.0)], 16.65)
check("Word models clamp too and stay models",
      _cwm[0].t1 == 16.65 and isinstance(_cwm[0], schemas.Word))
check("no duration => words returned unchanged",
      schemas.clamp_word_times([{"w": "x", "t0": 0, "t1": 99}], None)
      [0]["t1"] == 99)

# The pipeline version is a single shared constant — the env-per-service
# split re-indexed every project on every open for a day when the two
# drifted. config must re-export schemas' value verbatim.
import config as wconfig                                       # noqa: E402
check("pipeline version: config re-exports the schemas constant",
      wconfig.PIPELINE_VERSION == schemas.PIPELINE_VERSION
      and isinstance(schemas.PIPELINE_VERSION, int))

print("== Round-22: the opening frame carries a caption (paused player) ==")
# A mobile player loads paused at t=0 and never autoplays. Reveal captions
# otherwise start at the first spoken word, so that frame was blank and the
# user concluded "captions didn't apply". build_ass now carries the first
# from_transcript caption back to t=0 when speech starts within the lead-in.
_lead_edl = validate_edl(
    {"keep": [[0, 60]],
     "captions": {"mode": "from_transcript",
                  "style": {"preset": "podcast"}}}, 60).model_dump()
_lead_index = {"video": {"duration": 60}, "sentences": [],
               "words": [{"w": "hey", "t0": 0.16, "t1": 0.5},
                         {"w": "there", "t0": 0.5, "t1": 0.9},
                         {"w": "friends", "t0": 0.9, "t1": 1.4}]}
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(_lead_edl, _lead_index,
                         Timeline(_lead_edl["keep"]),
                         os.path.join(td, "lead.ass"), play_res=(1080, 1920))
    first = next(l for l in open(p).read().splitlines()
                 if l.startswith("Dialogue:"))
    check("first caption starts at 0:00:00.00 (no blank opening frame)",
          first.split(",")[1].strip() == "0:00:00.00")

# A genuine silent intro (first word well past the lead-in) is NOT pulled to
# 0 — a caption held over real silence would misrepresent the timing.
_intro_index = {"video": {"duration": 60}, "sentences": [],
                "words": [{"w": "later", "t0": 5.0, "t1": 5.4},
                          {"w": "words", "t0": 5.4, "t1": 5.9}]}
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(_lead_edl, _intro_index,
                         Timeline(_lead_edl["keep"]),
                         os.path.join(td, "intro.ass"), play_res=(1080, 1920))
    first = next(l for l in open(p).read().splitlines()
                 if l.startswith("Dialogue:"))
    check("a long silent intro keeps the real first-word time",
          first.split(",")[1].strip() != "0:00:00.00")

# An inserted clip opening the program is NOT overwritten: the clamp must not
# pull a main-footage word back over an untranscribed title card / b-roll.
_ins_edl = validate_edl(
    {"keep": [[0, 60]],
     "inserts": [{"id": "i0", "kind": "image", "asset_key": "img/x.png",
                  "at_output_s": 0, "duration_s": 1.0}],
     "captions": {"mode": "from_transcript", "style": {"preset": "podcast"}}},
    60).model_dump()
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(_ins_edl, _lead_index,
                         Timeline(_ins_edl["keep"], _ins_edl["inserts"]),
                         os.path.join(td, "ins.ass"), play_res=(1080, 1920))
    first = next(l for l in open(p).read().splitlines()
                 if l.startswith("Dialogue:"))
    check("clamp skipped when an inserted clip opens the program",
          first.split(",")[1].strip() != "0:00:00.00")

# Non-preset (legacy transcript) captions get the same opening-frame fix.
_lead_legacy = validate_edl(
    {"keep": [[0, 60]], "captions": {"mode": "from_transcript"}}, 60
).model_dump()
with tempfile.TemporaryDirectory() as td:
    p = caplib.build_ass(_lead_legacy, _lead_index,
                         Timeline(_lead_legacy["keep"]),
                         os.path.join(td, "leg.ass"), play_res=(1080, 1920))
    first = next(l for l in open(p).read().splitlines()
                 if l.startswith("Dialogue:"))
    check("legacy transcript captions also fill the opening frame",
          first.split(",")[1].strip() == "0:00:00.00")

print("== Round-22: render cache invalidates on transcript change ==")
# from_transcript captions burn from the mutable index, so the render cache
# must key on a caption fingerprint too — otherwise a caption-less render is
# served forever after the index gains words (a re-render becomes a no-op).
import renderer as _rnd                                        # noqa: E402
_fp_edl = {"keep": [[0, 10]],
           "captions": {"mode": "from_transcript", "style": {"preset": "podcast"}}}
_fp_a = _rnd._caption_index_fp(
    _fp_edl, {"words": [{"w": "hi", "t0": 0.1, "t1": 0.4}]})
_fp_b = _rnd._caption_index_fp(
    _fp_edl, {"words": [{"w": "hi", "t0": 0.1, "t1": 0.4},
                        {"w": "there", "t0": 0.5, "t1": 0.9}]})
check("caption fingerprint is stable for identical words",
      _fp_a == _rnd._caption_index_fp(
          _fp_edl, {"words": [{"w": "hi", "t0": 0.1, "t1": 0.4}]}))
check("caption fingerprint changes when the transcript changes",
      _fp_a != _fp_b and _fp_a and _fp_b)
check("caption-off render keeps the cheap (version, sha) cache — no fingerprint",
      _rnd._caption_index_fp({"keep": [[0, 10]], "captions": None},
                             {"words": [{"w": "hi", "t0": 0.1, "t1": 0.4}]})
      is None)
check("explicit-item captions don't get a transcript fingerprint",
      _rnd._caption_index_fp(
          {"keep": [[0, 10]], "captions": [{"text": "x", "start": 1, "end": 2}]},
          {"words": [{"w": "hi", "t0": 0.1, "t1": 0.4}]}) is None)

print("== Round-23: a render the user can't play must be re-creatable ==")
# The incident: a captioned render sat correct in R2 but would not play in the
# user's browser. Every recovery path led back to the SAME object — the cache
# served it, and a re-render overwrote the same key — so the studio's Retry
# button was structurally incapable of changing anything.

# (a) Render keys are unique per render and free of blocker-bait words.
_k1 = _rnd._render_stamp(252)
_k2 = _rnd._render_stamp(252)
check("two renders of the same job never share a key", _k1 != _k2)
check("the key is traceable to its job", _k1.startswith("252-") and _k2.startswith("252-"))
_full = f"media/51/{_k1}.mp4"
check("no 'preview'/'render' substrings for a content blocker to match",
      "preview" not in _full and "render" not in _full)

# (b) force=1 bypasses the render cache. Proven by where the job DIES: with a
# cache hit available it returns the cached asset; forced, it walks past the
# cache and fails at the next step (index lookup stubbed missing).
class _FakeDB:
    def __init__(self, calls): self.calls = calls
    def run(self, fn, *a, **kw):
        name = getattr(fn, "__name__", str(fn))
        self.calls.append(name)
        if name == "render_account":
            return False, "free"
        if name == "get_edl_version":
            return {"json": {"keep": [[0, 10]], "captions": None}, "version": 2}
        if name == "latest_asset":
            return {"sha256": "abc123", "storage_key": "originals/51/x.mp4"}
        if name == "find_render_asset":
            return {"id": 248, "storage_key": "media/51/252-deadbeef.mp4",
                    "duration_s": 56.8,
                    "meta": {"src_sha256": "abc123", "variant": "preview",
                             "edl_version": 2, "sheet_key": None,
                             "audio_peak_v": 1}}
        if name == "get_index_by_sha":
            return None          # forces the post-cache RuntimeError
        return None

_orig_exists = _rnd.storage.exists
_rnd.storage.exists = lambda k: True
try:
    _calls = []
    _job = {"id": 300, "project_id": 51, "type": "preview",
            "payload": {"edl_version": 2}}
    _res = _rnd.run_render_job(_FakeDB(_calls), _job)
    check("without force, the cached render is served",
          _res.get("cached") is True and _res.get("render_asset_id") == 248)
    check("without force, the cache is consulted", "find_render_asset" in _calls)

    _calls2 = []
    _job2 = {"id": 301, "project_id": 51, "type": "preview",
             "payload": {"edl_version": 2, "force": True}}
    try:
        _rnd.run_render_job(_FakeDB(_calls2), _job2)
        _forced_past_cache = False
    except RuntimeError as e:
        _forced_past_cache = "index missing" in str(e).lower()
    check("force walks PAST the cache instead of serving the dead render",
          _forced_past_cache)
    check("force never even queries the cache",
          "find_render_asset" not in _calls2)
finally:
    _rnd.storage.exists = _orig_exists



# ── Round-24: the caption composer ───────────────────────────────────────
import schemas                                                # noqa: E402
import agent_tools                                            # noqa: E402

print("== round-24: caption composition engine ==")

_CW = [{"w": w, "t0": a, "t1": b} for w, a, b in
       [("Your", 0.0, 0.34), ("videos", 0.34, 0.86), ("don't", 0.86, 1.20),
        ("get", 1.20, 1.46), ("views", 1.46, 1.98)]]
_CE = ["videos", "views"]


def _stack(**style):
    st = {"preset": "stacked"}
    st.update(style)
    return caplib.events_premium(_CW, style=st, play_res=(1080, 1920),
                                 emphasis_words=_CE)


# The three-layer consistency guard. A style field declared in only some of
# these places is DROPPED SILENTLY: pydantic ignores undeclared fields, so the
# EDL signature never changes, write_edl reports "NO CHANGE", no render runs —
# and the agent reports success. This test is the reason that cannot recur.
_schema_fields = set(schemas.CaptionStyle.model_fields)
check("composer: every STYLE_KEY is a real CaptionStyle field",
      set(caplib.STYLE_KEYS) <= _schema_fields)
_tool_props = set(agent_tools.TOOLS["add_captions"][2]["style"]["properties"])
check("composer: every STYLE_KEY is offered to the agent",
      set(caplib.STYLE_KEYS) <= _tool_props)
check("composer: add_captions and set_caption_style expose the SAME style",
      agent_tools.TOOLS["add_captions"][2]["style"]["properties"]
      is agent_tools.TOOLS["set_caption_style"][2]["style"]["properties"])
_bad = agent_tools._parse_partial_style({"leading": 0.8})
check("composer: the partial-style allowlist accepts composer fields",
      isinstance(_bad, dict) and _bad.get("leading") == 0.8)
check("composer: every preset name is accepted by the schema",
      set(agent_tools.CAPTION_PRESETS) - {"classic"}
      <= set(caplib.PRESETS) | {"classic"})
check("composer: numeric style fields survive a falsy-looking value",
      caplib._norm_style({"preset": "stacked", "leading": 0.5})["leading"]
      == 0.5)

_ev = _stack()
check("stack: each LINE is its own Dialogue (never \\N-joined)",
      all(r"\N" not in e["text"] for e in _ev))
check("stack: every line carries explicit \\pos geometry",
      all(re.search(r"\\(pos|move)\(", e["text"]) for e in _ev))
check("stack: timing still comes ONLY from real transcript words",
      {round(e["start"], 4) for e in _ev}
      <= {round(w["t0"], 4) for w in _CW})

# The defect that motivated the whole treatment rewrite: making a word bigger
# used to force a colour change too, so the reference frame (one WHITE word at
# 2x its white neighbours) could not be expressed at all.
_big = [e for e in _ev if r"\fs" in e["text"]]
_accent = caplib._inline_hl(caplib.DEFAULT_HIGHLIGHT)
check("stack: 'big' emphasis scales a word WITHOUT recolouring it",
      any(r"\fs" in e["text"] and _accent not in e["text"] for e in _ev))
check("stack: emphasis_scale actually changes the rendered size",
      _stack(emphasis_scale=1.2)[0]["text"] != _stack(emphasis_scale=2.8)[0]["text"])


def _ys(evs):
    return [int(m.group(1)) for e in evs
            for m in [re.search(r"\\pos\(-?\d+,(-?\d+)\)", e["text"])] if m]


check("stack: tighter leading pulls the lines closer together",
      (max(_ys(_stack(leading=1.6))) - min(_ys(_stack(leading=1.6))))
      > (max(_ys(_stack(leading=0.6))) - min(_ys(_stack(leading=0.6)))))

# Width-aware layout. If a line's real rendered width exceeds the usable box,
# libass re-wraps it — and a wrapped row is positioned by libass, not by the
# composer, so leading/stagger/\pos silently stop applying to it.
_p = caplib.PRESETS["stacked"]
_s = caplib._norm_style({"preset": "stacked"})
_px = caplib._premium_font_px(_p, _s, (1080, 1920))
_usable = 1080 - 2 * caplib.PREMIUM_MARGIN_X[_p["align"]] * 1080
_disp = [w["w"] for w in _CW]
_treats, _ = caplib._assign_treatments(_CW, {"videos", "views"}, _p, 0)
_mults = caplib._stack_mults(_disp, _treats, _p, _s, _px, _usable)
_lines = caplib._stack_layout(_disp, _mults, _p, _px, _usable)
check("stack: no laid-out line can overflow and trigger a libass re-wrap",
      all(sum(len(_disp[i]) * _p["char_w"] * _px * _mults[i] for i in ln)
          <= _usable + 1 for ln in _lines))
check("stack: an over-wide word is shrunk rather than allowed to wrap",
      all(len(_disp[i]) * _p["char_w"] * _px * _mults[i] <= _usable + 1
          for i in range(len(_disp))))

# Layered effects, verified against real libass before being built on.
_ir = caplib.events_premium(_CW, style={"preset": "iridescent"},
                            play_res=(1080, 1920), emphasis_words=_CE)
check("chroma: draws offset colour copies UNDER the text",
      {e.get("layer", 0) for e in _ir} == {1, 5}
      and any(r"\1c&H0000FF&" in e["text"] for e in _ir))
_chr = caplib.events_premium(_CW, style={"preset": "chrome"},
                             play_res=(1080, 1920), emphasis_words=_CE)
check("chrome: emits \\clip'd metal bands plus a shadow backing",
      any(r"\clip(" in e["text"] for e in _chr)
      and {e.get("layer", 0) for e in _chr} == {3, 4, 5})

# ASS override tags PERSIST across segments and _base_tags does not restate
# \alpha, so the mask used to hide non-target words leaked forward and made
# every later word invisible — the chrome word vanished entirely.
check("effects: the visibility mask never leaks past the word it hides",
      all(e["text"].count(r"\alpha&HFF&") == 0
          or r"\alpha&H00&" in e["text"]
          for e in _chr if r"\alpha&HFF&" in e["text"]))

check("stack: states never overlap (no stacked duplicate phrases)",
      all(_ev[i]["end"] <= _ev[i + 1]["start"] + 1e-9
          for i in range(len(_ev) - 1)
          if _ev[i]["start"] != _ev[i + 1]["start"]))
check("composer: an explicit font overrides the preset's family",
      r"\fnPoppins Black" in _stack(font="Poppins Black")[0]["text"])

print("== Round-25: music fitting ==")
import agent_prompt                                           # noqa: E402
from agent_tools import (swap_music, set_music_fit,           # noqa: E402
                         _resolve_music)

# --- the silent-drop guard (round-24's lesson, applied to music) ---
# A fitting field declared in only SOME layers is dropped without a trace:
# signature unchanged -> write_edl says NO CHANGE -> no render -> and the
# agent still reports success. Pin every layer to the same field set.
FIT_FIELDS = {"offset_s", "fade_in_s", "fade_out_s", "loop"}
_mus_fields = set(schemas.MusicItem.model_fields)
check("music: every fitting field is a real MusicItem field",
      FIT_FIELDS <= _mus_fields)
check("music: add_music offers every fitting field to the agent",
      FIT_FIELDS <= set(agent_tools.TOOLS["add_music"][2]))
check("music: set_music_fit offers every fitting field",
      FIT_FIELDS <= set(agent_tools.TOOLS["set_music_fit"][2]))
check("music: the fit tools mutate the EDL (tracked for honesty)",
      {"swap_music", "set_music_fit"} <= agent_tools.WRITE_TOOLS)

# --- back-compat: a pre-library EDL must hash IDENTICALLY ---
# write_edl compares a fresh validated dump against the RAW stored json, so a
# non-None default on any new field would mint a phantom version and re-render
# every project that has music.
_old = {"keep": [[0.0, 30.0]],
        "music": [{"id": "mus1", "storage_key": "music/1/a.mp3",
                   "start": 0.0, "end": 30.0, "gain_db": -18.0,
                   "duck": True}]}
_fresh = schemas.validate_edl(json.loads(json.dumps(_old)), 30.0).model_dump()
check("music: pre-library EDLs keep their exact signature",
      schemas.edl_signature(_fresh) == schemas.edl_signature(_old))
check("music: unset fitting fields normalize to None",
      all(_fresh["music"][0][f] is None for f in FIT_FIELDS))

# loop is opt-IN: defaulting it on would change existing renders with no new
# version, so a cached render and a fresh one would disagree.
_lp = json.loads(json.dumps(_old))
_lp["music"][0]["loop"] = False
check("music: loop=False normalizes to None (no phantom version)",
      schemas.validate_edl(_lp, 30.0).model_dump()["music"][0]["loop"] is None)
_lp["music"][0]["loop"] = True
check("music: loop=True is preserved",
      schemas.validate_edl(_lp, 30.0).model_dump()["music"][0]["loop"] is True)

# fades clamp to half the span so a sting cannot fade in past its own end
_fd = json.loads(json.dumps(_old))
_fd["music"][0].update({"start": 0.0, "end": 4.0, "fade_in_s": 10.0})
check("music: a fade longer than half the span is clamped",
      schemas.validate_edl(_fd, 30.0).model_dump()["music"][0]["fade_in_s"] == 2.0)
for _bad, _f in ((-1.0, "offset_s"), (-1.0, "fade_out_s")):
    _b = json.loads(json.dumps(_old))
    _b["music"][0][_f] = _bad
    try:
        schemas.validate_edl(_b, 30.0)
        _ok = False
    except schemas.EDLValidationError:
        _ok = True
    check(f"music: negative {_f} is rejected", _ok)

# --- the diff line must SHOW a fit change, or the agent reads back nothing ---
_d1 = schemas.describe_edl(_fresh, 30.0)
_d2s = json.loads(json.dumps(_old))
_d2s["music"][0]["loop"] = True
_d2 = schemas.describe_edl(schemas.validate_edl(_d2s, 30.0).model_dump(), 30.0)
check("music: a fit-only change looks different in the diff line", _d1 != _d2)
check("music: the diff line names the fit", "looped" in _d2)

# (The bundled music library and its whitelist-resolution checks lived
# here until 2026-08-08, when the pack was deleted outright — tracks
# copied to R2 under legacy-music/, every EDL reference rewritten to
# those plain storage keys. The sfx pack's copy of the same security
# property is still pinned in the Round-26 section below. The CC0
# CATALOGUE came back on 2026-10-09 as worker/music_library.py — exact-slug
# whitelist, project-scoped copies; its pins live in
# tests/test_music_library_and_looks.py.)

# --- swap / refit behaviour the user asked for by name ---
_sc = ToolCtx(json.loads(json.dumps(_old)))
r = swap_music(_sc, "nope", "music/1/a.mp3")
check("swap_music rejects an unknown id", r.startswith("REJECTED"))

_fc = ToolCtx(json.loads(json.dumps(_old)))
r = set_music_fit(_fc, "mus1", start=5.0, fade_out_s=3.0, loop=True)
check("set_music_fit retimes in place",
      _fc.written["music"][0]["start"] == 5.0
      and _fc.written["music"][0]["fade_out_s"] == 3.0
      and _fc.written["music"][0]["loop"] is True)
check("set_music_fit leaves untouched fields alone",
      _fc.written["music"][0]["gain_db"] == -18.0
      and _fc.written["music"][0]["duck"] is True)
_fc2 = ToolCtx(json.loads(json.dumps(_old)))
r2 = set_music_fit(_fc2, "mus1")
check("set_music_fit reports NO CHANGE rather than a phantom edit",
      r2.startswith("NO CHANGE") and _fc2.written is None)
_fc3 = ToolCtx(json.loads(json.dumps(_old)))
r3 = set_music_fit(_fc3, "nope", start=1.0)
check("set_music_fit rejects an unknown id", r3.startswith("REJECTED"))

# An offset past the end of the track renders SILENCE, and the renderer
# discards it — so storing one would make get_edl report a setting the audio
# does not have. Both writers must refuse it up front.
_oc = ToolCtx(json.loads(json.dumps(_old)),
              asset={"kind": "music", "duration_s": 30.0})
_ro = add_music(_oc, "music/1/a.mp3", offset_s=45.0)
check("add_music rejects an offset past the end of the track",
      _ro.startswith("REJECTED") and _oc.written is None)
_oc2 = ToolCtx(json.loads(json.dumps(_old)),
               asset={"kind": "music", "duration_s": 30.0})
_ro2 = set_music_fit(_oc2, "mus1", offset_s=45.0)
check("set_music_fit rejects an offset past the end of the track",
      _ro2.startswith("REJECTED") and _oc2.written is None)
_oc3 = ToolCtx(json.loads(json.dumps(_old)),
               asset={"kind": "music", "duration_s": 30.0})
_ro3 = add_music(_oc3, "music/1/a.mp3", offset_s=8.0)
check("add_music accepts an offset inside the track",
      _oc3.written is not None
      and _oc3.written["music"][-1]["offset_s"] == 8.0)

# --- the renderer must actually ACT on the fit ---
# The nastiest variant of the silent-drop bug: the field reaches the EDL, the
# signature moves, a version IS written and a render DOES happen — and the
# audio is byte-identical. Pin the filters themselves.
_mf_edl = schemas.validate_edl({"keep": [[0.0, 30.0]]}, 30.0).model_dump()
_mf_item = {"storage_key": "legacy-music/demo.mp3", "start": 0.0, "end": 30.0,
            "gain_db": -18.0, "duck": False, "offset_s": 12.0,
            "fade_in_s": 1.0, "fade_out_s": 2.0, "loop": True}
_gf = build_filtergraph(_mf_edl, 30.0, True, Timeline(_mf_edl["keep"]), None,
                        [(1, _mf_item, 20.0)], {"words": []}, preview=False)
check("renderer: offset seeks INTO the track",
      "atrim=start=12.000:end=42.000" in _gf)
check("renderer: the item's own fade-in is applied",
      "afade=t=in:st=0:d=1.00" in _gf)
check("renderer: the fade-out lands at the END of the span",
      "afade=t=out:st=28.00:d=2.00" in _gf)
check("renderer: fades come BEFORE adelay (t=0 is the music's own start)",
      _gf.index("afade=t=in") < _gf.index("volume=-18.0dB"))
# An offset past the end of the track would render pure silence.
_mf_bad = dict(_mf_item, offset_s=999.0)
_gb = build_filtergraph(_mf_edl, 30.0, True, Timeline(_mf_edl["keep"]), None,
                        [(1, _mf_bad, 20.0)], {"words": []}, preview=False)
check("renderer: an offset past the track end falls back to 0",
      "atrim=start=0.000" in _gb)
# A legacy item (no fitting fields at all) must render as it always did.
_mf_old = {"storage_key": "music/1/a.mp3", "start": 0.0, "end": 15.0,
           "gain_db": -18, "duck": False}
_go = build_filtergraph(_mf_edl, 30.0, True, Timeline(_mf_edl["keep"]), None,
                        [(1, _mf_old, 120.0)], {"words": []}, preview=False)
check("renderer: a pre-fitting music item gains no fades",
      "afade" not in _go and "atrim=start=0.000:end=15.000" in _go)

# --- the WIRING a filtergraph test cannot see ---
# One kind of music reference: a storage key. The migrated legacy-music/
# keys must ride exactly the same fetch as any other object — a special
# case here is where the round-25 render-failure bug lived.
from renderer import music_source                              # noqa: E402
_fetched = []
check("renderer: a normal music key is fetched from storage",
      music_source("music/1/a.mp3", lambda k: (_fetched.append(k), "/tmp/x")[1])
      == "/tmp/x" and _fetched == ["music/1/a.mp3"])
_legacy = []
check("renderer: a migrated legacy-music key is an ordinary storage fetch",
      music_source("legacy-music/hiphop-abducted.mp3",
                   lambda k: (_legacy.append(k), "/tmp/y")[1]) == "/tmp/y"
      and _legacy == ["legacy-music/hiphop-abducted.mp3"])

# --- honesty: the prompt must no longer send users to the paperclip ---
check("prompt: music no longer requires an upload",
      "do not attempt anything else" not in agent_prompt.system_prompt())

# v10: the system prompt is CAPABILITY-NEUTRAL by design — the gated music
# claim lives in the STATE BLOCK (present exactly when tracks shipped) and
# the audio skill tells the agent to read it there. A neutral prompt cannot
# advertise a library an image doesn't ship, in either direction.
check("prompt: capability-neutral (no library claim baked in)",
      "list_music_library" not in agent_prompt.system_prompt())
# The bundled library is deleted and the generic open-catalog chain is retired
# after producing no downloadable assets in the production window. The state
# block offers only working upload/link/named-song paths.
import config as _cfg                                         # noqa: E402
import music_search                                           # noqa: E402
_sb_kwargs = dict(keep_line=None, captions_line=None, program_lines=None)
_sb_on = agent_prompt.project_state_block("v", "i", "e", [], [], **_sb_kwargs)
_saved_ms = _cfg.MUSIC_SEARCH_ENABLED
try:
    _cfg.MUSIC_SEARCH_ENABLED = False
    _sb_off = agent_prompt.project_state_block("v", "i", "e", [], [],
                                               **_sb_kwargs)
finally:
    _cfg.MUSIC_SEARCH_ENABLED = _saved_ms
check("state: retired music search is never offered",
      "search_music" not in _sb_on
      and "search_music" not in _sb_off)
check("state: the CC0 library is offered exactly when its manifest ships",
      "list_music_library" in _sb_on)
# The fallback hint must describe only working paths too.
_hint = _nearest_alternative("add some background music")
check("audio hint does not revive generic music search",
      "genre/vibe" not in _hint.lower()
      and "find online" not in _hint.lower())
check("the restored CC0 library tools are registered",
      "list_music_library" in agent_tools.TOOLS
      and "add_library_music" in agent_tools.TOOLS)
check("music search tools stay retired even if their provider is enabled",
      all(name not in agent_tools.TOOLS for name in
          ("search_music", "research_music",
           "audition_music_candidates", "fetch_music")))

print("== Round-26: sound effects + the branded end card ==")

from agent_tools import (add_sfx, move_sfx, remove_sfx,       # noqa: E402
                         _resolve_sfx, _track_name)

# --- the silent-drop guard, applied to sfx ---------------------------------
# Same lesson as FIT_FIELDS above: a field declared in only SOME layers is
# dropped without a trace and the agent still reports success.
SFX_FIELDS = {"id", "storage_key", "at", "gain_db", "purpose", "offset_s", "dur_s"}
check("sfx: the item model declares exactly the intended fields",
      SFX_FIELDS == set(schemas.SfxItem.model_fields))
check("sfx: the EDL model carries an sfx list",
      "sfx" in schemas.EDL.model_fields)
check("sfx: add_sfx offers source offset as well as placement to the agent",
      {"storage_key", "at", "gain_db", "purpose", "offset_s", "dur_s"} ==
      set(agent_tools.TOOLS["add_sfx"][2]))
check("sfx: the write tools are tracked for honesty",
      {"add_sfx", "move_sfx", "remove_sfx"} <= agent_tools.WRITE_TOOLS)
check("sfx: set_audio_gain accepts kind 'sfx'",
      "sfx" in agent_tools.TOOLS["set_audio_gain"][2]["kind"]["enum"])
# id is REQUIRED — MusicItem's Optional id is a legacy escape hatch that sfx
# must not inherit, or two sounds can share an id and remove_sfx picks one.
check("sfx: id is required (no legacy escape hatch)",
      schemas.SfxItem.model_fields["id"].is_required())

# --- back-compat: a pre-sfx EDL must hash IDENTICALLY ----------------------
_pre = {"keep": [[0.0, 30.0]], "captions": None, "music": [], "volume": []}
_post = validate_edl(dict(_pre), 30.0).model_dump()
check("sfx: an EDL written before sfx existed hashes identically",
      edl_signature(_pre) == edl_signature(_post))
check("sfx: an empty sfx list is dropped from the signature",
      edl_signature({**_pre, "sfx": []}) == edl_signature(_pre))

# --- validation ------------------------------------------------------------
_base = {"keep": [[0.0, 30.0]], "captions": None}
_ok = validate_edl({**_base, "sfx": [
    {"id": "sx1", "storage_key": "sfx:whoosh", "at": 5.0}]}, 30.0)
check("sfx: a valid one-shot validates", _ok.sfx[0].at == 5.0)
check("sfx: gain defaults to -6dB", _ok.sfx[0].gain_db == -6.0)
# Three layers, one number. A default that drifts between the schema, the tool
# and the renderer means the stored EDL and the rendered audio disagree.
# (Oct 2026: add_sfx's gain_db is optional — a library recording is levelled
# against the voice at its hit — and any other sound falls back to the same
# -6 dB the schema and the renderer use.)
import inspect as _insp                                       # noqa: E402
check("sfx: schema, tool and renderer agree on the default gain",
      schemas.SfxItem.model_fields["gain_db"].default == -6.0
      and _insp.signature(agent_tools.add_sfx)
          .parameters["gain_db"].default is None
      and agent_tools.SFX_DEFAULT_GAIN_DB == -6.0
      and "item.get('gain_db', -6.0)" in _insp.getsource(
          renderer.build_filtergraph))
expect_reject("sfx past the end of the program",
              {**_base, "sfx": [{"id": "s", "storage_key": "sfx:whoosh",
                                 "at": 99.0}]}, 30.0)
expect_reject("sfx at a negative time",
              {**_base, "sfx": [{"id": "s", "storage_key": "sfx:whoosh",
                                 "at": -1.0}]}, 30.0)
expect_reject("sfx with a negative source offset",
              {**_base, "sfx": [{"id": "s", "storage_key": "sfx:whoosh",
                                 "at": 1.0, "offset_s": -1.0}]}, 30.0)
expect_reject("sfx with a duplicate id",
              {**_base, "sfx": [{"id": "s", "storage_key": "sfx:whoosh", "at": 1.0},
                                {"id": "s", "storage_key": "sfx:pop", "at": 2.0}]},
              30.0)
expect_reject("sfx with an empty storage_key",
              {**_base, "sfx": [{"id": "s", "storage_key": "", "at": 1.0}]}, 30.0)
expect_reject("sfx with an out-of-range gain",
              {**_base, "sfx": [{"id": "s", "storage_key": "sfx:whoosh",
                                 "at": 1.0, "gain_db": 99.0}]}, 30.0)
# A point event must NOT be routed through _check_span, whose MIN_SPAN_S rule
# would reject every sfx ever written.
_pt = validate_edl({**_base, "sfx": [
    {"id": "sx1", "storage_key": "sfx:whoosh", "at": 0.0}]}, 30.0)
check("sfx: at=0 is valid (a point, not a zero-length span)",
      _pt.sfx[0].at == 0.0)
# canonical order, so re-emitting the same sounds is not a phantom version
_sorted = validate_edl({**_base, "sfx": [
    {"id": "b", "storage_key": "sfx:pop", "at": 9.0},
    {"id": "a", "storage_key": "sfx:whoosh", "at": 2.0}]}, 30.0).model_dump()
check("sfx: items are sorted by time",
      [x["at"] for x in _sorted["sfx"]] == [2.0, 9.0])
check("sfx: reordering the same set is NOT a new signature",
      edl_signature(_sorted) == edl_signature(validate_edl({**_base, "sfx": [
          {"id": "a", "storage_key": "sfx:whoosh", "at": 2.0},
          {"id": "b", "storage_key": "sfx:pop", "at": 9.0}]}, 30.0).model_dump()))

# --- the diff the agent reads back must DIVERGE when a sound moves ---------
_d1 = describe_edl(validate_edl({**_base, "sfx": [
    {"id": "a", "storage_key": "sfx:whoosh", "at": 2.0}]}, 30.0).model_dump())
_d2 = describe_edl(validate_edl({**_base, "sfx": [
    {"id": "a", "storage_key": "sfx:whoosh", "at": 7.0}]}, 30.0).model_dump())
check("sfx: moving a sound changes the summary the agent reads", _d1 != _d2)
check("sfx: the summary names the sound, not just a count", "whoosh" in _d1)

# (The bundled sfx pack and its whitelist checks lived here until
# 2026-08-08, when the pack was deleted — sounds copied to R2 under
# legacy-sfx/, every EDL reference rewritten to those plain keys. Sounds
# are FETCHED from the web now: search_sfx/fetch_sfx.)
check("_track_name is the plain upload/fetch filename (no packs left)",
      _track_name(None, "sfx/7/abc.mp3") == "abc.mp3")

# --- the WIRING a filtergraph test cannot see ------------------------------
# One kind of sfx reference: a storage key (the migrated legacy-sfx/
# objects included) — same one-door wiring as music_source.
from renderer import sfx_source                               # noqa: E402
check("renderer: a normal storage key IS fetched",
      sfx_source("media/1/boom.wav", lambda k: f"/tmp/{k}") == "/tmp/media/1/boom.wav")
check("renderer: a migrated legacy-sfx key is an ordinary storage fetch",
      sfx_source("legacy-sfx/whoosh.wav",
                 lambda k: f"/tmp/{k}") == "/tmp/legacy-sfx/whoosh.wav")

print("== Round-26: sfx in the filtergraph ==")
_tl_sfx = Timeline([[0.0, 20.0]], [])
_g_sfx = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "sfx": [{"id": "a", "storage_key": "sfx:whoosh",
                                     "at": 4.0, "gain_db": -6.0}]},
    20.0, True, _tl_sfx, None, [], {"words": []}, True,
    W=1080, H=1920, fps=30.0,
    sfx_inputs=[(1, {"id": "a", "storage_key": "sfx:whoosh", "at": 4.0,
                     "gain_db": -6.0}, 0.72)])
check("sfx: delayed to its program-time position",
      "adelay=4000:all=1" in _g_sfx)
check("sfx: its gain is applied", "volume=-6.0dB" in _g_sfx)
check("sfx: it is mixed in", "[sfx0]" in _g_sfx and "amix=inputs=2" in _g_sfx)
# The two things that make it an ACCENT rather than a bed.
check("sfx: never ducked under speech",
      "[sfx0]" in _g_sfx and _g_sfx.split("[sfx0]")[0].split("[1:a]")[-1]
      .count("enable=") == 0)
check("sfx: never trimmed — a one-shot plays its full length",
      "atrim" not in _g_sfx.split("[1:a]")[-1].split("[sfx0]")[0])
_g_sfx_offset = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "sfx": [{"id": "a", "storage_key": "long.mp3",
                                     "at": 4.0, "offset_s": 148.0}]},
    20.0, True, _tl_sfx, None, [], {"words": []}, True,
    W=1080, H=1920, fps=30.0,
    sfx_inputs=[(1, {"id": "a", "storage_key": "long.mp3", "at": 4.0,
                     "offset_s": 148.0}, 171.0)])
check("sfx: a requested source offset trims and resets its audio clock",
      "atrim=start=148.000,asetpts=PTS-STARTPTS" in _g_sfx_offset)
_g_sfx_dur = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "sfx": [{"id": "a", "storage_key": "typing.flac",
                                     "at": 4.0, "dur_s": 0.6}]},
    20.0, True, _tl_sfx, None, [], {"words": []}, True,
    W=1080, H=1920, fps=30.0,
    sfx_inputs=[(1, {"id": "a", "storage_key": "typing.flac", "at": 4.0,
                     "dur_s": 0.6}, 3.5)])
check("sfx: dur_s stops a long recording with its visible event, faded",
      "atrim=start=0.000:end=0.600,asetpts=PTS-STARTPTS,afade=t=out:st=0.480:d=0.120" in _g_sfx_dur)
# Peak protection must compensate its lookahead so it cannot shift SFX
# against the picture while preventing clipping in unmastered mixes.
check("sfx: peak protection compensates its lookahead",
      "alimiter=limit=0.75" in _g_sfx and "latency=1" in _g_sfx)

print("== Round-26: the end card ==")
_tl_o = Timeline([[0.0, 20.0]], [])
_g_out = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]]}, 20.0, True, _tl_o, None, [], {"words": []}, False,
    W=1080, H=1920, fps=30.0, outro_s=2.5, card_idx=7)
check("outro: the programme and the card are concatenated",
      "concat=n=2:v=1:a=1[vout][aout]" in _g_out)
check("outro: the card is composited over black at the output geometry",
      "color=c=black:s=1080x1920" in _g_out and "overlay=(W-w)/2:(H-h)/2" in _g_out)
check("outro: the card input is the one the renderer allocated",
      "[7:v]scale=" in _g_out)
check("outro: geometry is forced before concat (the cheap graph guarantees none)",
      "scale=1080:1920,setsar=1" in _g_out)
# v15 (owner, 22 Oct 2026: "a brief freeze before the end card"): the card
# no longer fades in from black over its own black-starting reveal. Its head
# dissolves over the programme's last live frames (alpha ramp), and it still
# fades out at its far edge.
check("outro: the card dissolves in over the programme, never from black",
      "fade=t=in:st=0" not in _g_out
      and "fade=t=in:s=0:n=10:alpha=1" in _g_out
      and "fade=t=out:st=2.15" in _g_out)
check("outro: its audio is real silence, not the music mix",
      "anullsrc=r=48000:cl=stereo:d=2.500" in _g_out)
# The card must NOT be routed through amix: that mix is duration=first, keyed
# to the programme, so appending silence there extends every music item.
check("outro: the silence is concatenated, never mixed",
      "[osil]" in _g_out and "amix" not in _g_out.split("[osil]")[1])
check("outro: the programme audio fades so it does not cut dead into silence",
      "afade=t=out:st=19.75" in _g_out)

# A score that reaches the exact final program frame is different: it remains
# one continuous source-phase stream through the card. Video concatenates by
# itself; the already-complete audio mix owns the full program+card clock.
_tail_music = {
    "id": "mus-tail", "storage_key": "music/score.mp3",
    "start": 2.0, "end": 20.0, "offset_s": 3.0,
    "gain_db": -18.0, "duck": True, "duck_mode": "smooth",
    "fade_out_s": 2.0,
}
_tail_vo = {"id": "vo-tail", "asset_key": "audio/vo.wav",
            "start_output_s": 19.0, "source_offset_s": 0.0,
            "gain_db": 0.0, "duck_others": False}
_tail_sfx = {"id": "sfx-tail", "storage_key": "sfx/hit.wav",
             "at": 19.0, "gain_db": -6.0}
_g_tail = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "music": [_tail_music],
     "voiceover": [_tail_vo], "sfx": [_tail_sfx]},
    20.0, True, _tl_o, None, [(1, _tail_music, 120.0)],
    {"sentences": [{"t0": 19.2, "t1": 20.0}]}, False,
    W=1080, H=1920, fps=30.0,
    vo_inputs=[(2, _tail_vo, 5.0)],
    sfx_inputs=[(3, _tail_sfx, None)],
    outro_s=5.0, card_idx=7)
check("outro music: video concatenates without manufacturing card audio",
      "[vprog][ovid]concat=n=2:v=1:a=0[vout]" in _g_tail
      and "concat=n=2:v=1:a=1" not in _g_tail
      and "[osil]" not in _g_tail)
check("outro music: the same source window reaches the card's exact edge",
      "[1:a]atrim=start=3.000:end=26.000" in _g_tail)
_tail_music_chain = _g_tail.split("[1:a]", 1)[1].split("[mus0]", 1)[0]
check("outro music: the item's ordinary program-edge fade is ignored",
      "afade=t=out" not in _tail_music_chain)
check("outro music: only the completed mix fades over the final 0.75s",
      "afade=t=out:st=24.25:d=0.75" in _g_tail
      and "afade=t=out:st=19.75" not in _g_tail)
check("outro music: smooth ducking releases into a silent reference",
      "apad,atrim=end=25.000[acard]" in _g_tail
      and "[acard]asplit=2[aduckm][dialoguekey]" in _g_tail
      and "[dialoguekey]highpass=f=250,lowpass=f=3500,volume=0:enable='not(" in _g_tail
      and ",asplit=1[dref0]" in _g_tail
      and "[mus0][dref0]sidechaincompress=" in _g_tail
      and "release=550" in _g_tail)
_tail_vo_chain = _g_tail.split("[2:a]", 1)[1].split("[vo0]", 1)[0]
_tail_sfx_chain = _g_tail.split("[3:a]", 1)[1].split("[sfx0]", 1)[0]
check("outro music: voiceover and SFX are hard-bounded to program time",
      "atrim=end=20.000" in _tail_vo_chain
      and "atrim=end=20.000" in _tail_sfx_chain)

# The normally-disabled OUTRO_ON_PREVIEW path uses the same tail semantics;
# only its post-concat geometry differs.
_g_tail_preview = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "music": [_tail_music]},
    20.0, True, _tl_o, None, [(1, _tail_music, 120.0)],
    {"sentences": []}, True, W=1080, H=1920, fps=30.0,
    outro_s=5.0, card_idx=7)
check("outro music: an actual outro-bearing preview carries the same score",
      "concat=n=2:v=1:a=0[vcat]" in _g_tail_preview
      and "[vcat]scale=-2:min(480" in _g_tail_preview
      and "afade=t=out:st=24.25:d=0.75" in _g_tail_preview)

# A whole-program fade is authored intent, not the renderer's default music
# treatment. It must land picture and sound in silence at the program edge;
# carrying the score would otherwise discard the requested audio fade while
# the picture still faded to black.
_faded_tail_edl = {
    "keep": [[0.0, 20.0]], "music": [_tail_music],
    "effects": {"fade_out_s": 2.0},
}
_g_faded_tail = renderer.build_filtergraph(
    _faded_tail_edl, 20.0, True, _tl_o, None,
    [(1, _tail_music, 120.0)], {"sentences": []}, False,
    W=1080, H=1920, fps=30.0, outro_s=5.0, card_idx=7)
check("outro music: an explicit program fade disables score carry",
      renderer._music_carry_outro_s(_faded_tail_edl, 5.0) == 0.0
      and "[acard]" not in _g_faded_tail
      and "concat=n=2:v=1:a=1[vout][aout]" in _g_faded_tail
      and "afade=t=out:st=18.00:d=2.00" in _g_faded_tail)

# A music item that has already stopped before the final frame must not be
# revived. The renderer keeps the old silent card and 0.25s program fade.
_early_music = {
    "id": "mus-early", "storage_key": "music/early.mp3",
    "start": 0.0, "end": 19.9, "gain_db": -18.0, "duck": False,
    "fade_out_s": 1.0,
}
_g_early = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "music": [_early_music]},
    20.0, True, _tl_o, None, [(1, _early_music, 120.0)],
    {"sentences": []}, False, W=1080, H=1920, fps=30.0,
    outro_s=5.0, card_idx=7)
check("outro music: a score ending before the last frame is not revived",
      "[1:a]atrim=start=0.000:end=19.900" in _g_early
      and "concat=n=2:v=1:a=1[vout][aout]" in _g_early
      and "afade=t=out:st=19.75:d=0.25" in _g_early)
_muted_tail = dict(_tail_music, mute=True)
check("outro music: muted music can never qualify for a carried tail",
      renderer._music_render_span(_muted_tail, 20.0, 5.0, 30.0) is None)

# Audio-only stitched-preview work prunes the independent video concat cleanly
# and retains the same continuous music graph the full render would mux.
_g_tail_audio = renderer._prune_graph_to_audio(_g_tail)
check("outro music: audio-only pruning retains music and drops card video",
      "[1:a]" in _g_tail_audio and "[aout]" in _g_tail_audio
      and "[7:v]" not in _g_tail_audio and "[ovid]" not in _g_tail_audio
      and "v=1:a=0" not in _g_tail_audio)

# With no actual outro, even end-aligned music keeps the historical graph:
# program-length trim, its own fade, no padding/tail labels or extra concat.
_g_no_outro_music = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "music": [_tail_music]},
    20.0, True, _tl_o, None, [(1, _tail_music, 120.0)],
    {"sentences": []}, True, W=1080, H=1920, fps=30.0)
check("outro music: a normal card-less preview graph is unchanged",
      "[1:a]atrim=start=3.000:end=21.000" in _g_no_outro_music
      and "afade=t=out:st=16.00:d=2.00" in _g_no_outro_music
      and "[acard]" not in _g_no_outro_music
      and "concat=n=2" not in _g_no_outro_music)

# A graph with no outro must be byte-identical to what it always was.
_g_none = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]]}, 20.0, True, _tl_o, None, [], {"words": []}, False,
    W=1080, H=1920, fps=30.0)
# NB the base graph always joins its segments with concat=n=1, so absence of
# "concat" is the wrong probe — pin the outro's own filters instead.
check("outro: an un-branded render's graph gains nothing",
      "concat=n=2" not in _g_none and "[ovid]" not in _g_none
      and "[osil]" not in _g_none and "color=c=black" not in _g_none
      and "[vout]" in _g_none and "[aout]" in _g_none)

# The preview downscale must survive the concat. Applying it BEFORE the card
# and then forcing the programme back to WxH for concat compatibility scaled a
# 480p preview back UP to full resolution — a preview slower to encode and
# larger than the final it stands in for.
_g_pv = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]]}, 20.0, True, _tl_o, None, [], {"words": []}, True,
    W=1080, H=1920, fps=30.0, outro_s=2.5, card_idx=7)
check("outro: on a preview the 480p downscale happens AFTER the concat",
      "concat=n=2:v=1:a=1[vcat]" in _g_pv
      and "[vcat]scale=-2:min(480" in _g_pv)
check("outro: the programme is not pre-downscaled before the card",
      _g_pv.index("scale=1080:1920") < _g_pv.index("[vcat]scale=-2:min(480"))

# --- the outro is NOT in the EDL ------------------------------------------
check("outro: it never appears in the programme duration",
      schemas.program_duration({"keep": [[0.0, 20.0]]}) == 20.0)
check("outro: it never changes an EDL signature",
      edl_signature(validate_edl({"keep": [[0.0, 20.0]]}, 20.0).model_dump())
      == edl_signature({"keep": [[0.0, 20.0]]}))
check("outro: no tool can add or remove it",
      not any("outro" in t or "end_card" in t for t in agent_tools.TOOLS))
check("outro: previews carry no card, finals do",
      renderer.outro_seconds(True) == 0.0 and renderer.outro_seconds(False) > 0)
check("outro: the shipped asset is really in the build",
      bool(renderer.endcard_path()))
check("outro: the production card is motion, not a looped poster",
      renderer.endcard_path().endswith(".mp4"))
check("outro: the motion asset has the configured duration",
      abs(media.duration_of(renderer.endcard_path())
          - wconfig.OUTRO_DURATION_S) < 0.06)
_ecard_args = renderer._endcard_input_args(
    renderer.endcard_path(), wconfig.OUTRO_DURATION_S, 30.0)
check("outro: the motion input is loop-safe and explicitly bounded",
      "-stream_loop" in _ecard_args and "-t" in _ecard_args)
_poster_args = renderer._endcard_input_args(
    "brand/endcard.png", wconfig.OUTRO_DURATION_S, 30.0)
check("outro: the poster remains a bounded graceful fallback",
      "-loop" in _poster_args and "-t" in _poster_args)

# --- render verification must expect programme + card ---------------------
_ob2 = media.black_seconds
try:
    media.black_seconds = lambda p, d=None, **_k: 0.0
    _OS = renderer.outro_seconds(False)
    renderer._verify_render({"keep": [[0.0, 10.0]]}, "o.mp4", 10.0 + _OS, 1,
                            "final", src_path="s", src_dur=10.0)
    check("outro: a final of programme+card passes verification", True)
    try:
        renderer._verify_render({"keep": [[0.0, 10.0]]}, "o.mp4", 10.0, 1,
                                "final", src_path="s", src_dur=10.0)
        check("outro: a final MISSING the card fails verification", False)
    except media.MediaError:
        check("outro: a final MISSING the card fails verification", True)
    # The black check must measure the PROGRAMME window only, or every short
    # export reads as newly-black against a source that has no card.
    _win = []
    media.black_seconds = lambda p, d=None, **_k: (_win.append(d) or 0.0)
    renderer._verify_render({"keep": [[0.0, 10.0]]}, "o.mp4", 10.0 + _OS, 1,
                            "final", src_path="s", src_dur=10.0)
    check("outro: the black check excludes the card's seconds",
          _win and abs(_win[0] - 10.0) < 0.01)
finally:
    media.black_seconds = _ob2

# black_seconds must actually HONOUR that window — it accepted and ignored
# `duration` for a long time, so passing it used to be a silent no-op.
import inspect                                                # noqa: E402
check("media.black_seconds actually applies its duration window",
      '"-t"' in inspect.getsource(media.black_seconds))

# --- cache grandfathering: absent stamp means "no card", not "unknown" ----
_OV = wconfig.OUTRO_VERSION
check("outro: a pre-card FINAL is NOT served from cache (it must re-encode)",
      not renderer.outro_current({"src_sha256": "x"}, "final"))
check("outro: a current FINAL still IS served from cache",
      renderer.outro_current({"outro_v": _OV}, "final"))
check("outro: a pre-card PREVIEW still IS served from cache "
      "(re-rendering every preview would starve the box)",
      renderer.outro_current({"src_sha256": "x"}, "preview")
      and renderer.outro_current(None, "preview"))
check("outro: bumping the card version busts every stale final",
      not renderer.outro_current({"outro_v": _OV - 1}, "final"))
# The backend mirrors this rule so a stale final is never even reported as
# downloadable; the two constants must agree or exports silently stay stale.
_bev = open(os.path.join(os.path.dirname(__file__),
                         "../../backend/routes/video.py")).read()
check("outro: the backend's OUTRO_VERSION matches the worker's",
      f"OUTRO_VERSION = {_OV}" in _bev)
# Round 40: the backend gates whether the studio ever ASKS for a re-render, so
# a presence-only check silently pinned every pre-bump final. A real export
# kept serving the v1 card after the v2 design shipped. Exercised against the
# backend's own function so the two halves cannot drift apart again.
_bmod = {"OUTRO_VERSION": _OV}
exec(compile(_bev[_bev.index("def _final_is_current"):
                  _bev.index("@video_bp.route", _bev.index(
                      "def _final_is_current"))],
             "video.py", "exec"), _bmod)
_fic = _bmod["_final_is_current"]
check("outro: a final carrying an OLD card version re-exports",
      not _fic({"outro_v": _OV - 1}))
check("outro: a final carrying the CURRENT card is left alone",
      _fic({"outro_v": _OV}))
check("outro: a deliberately card-less final is NOT re-exported forever "
      "(Download must never become a silent no-op)",
      _fic({"outro_v": 0}))
check("outro: a pre-card final (no stamp at all) still re-exports",
      not _fic({"src_sha256": "x"}) and not _fic(None))

# --- round 48: scene-scoped transitions bust the same two caches ----------
# Renders are cached by (project, variant, EDL VERSION), not by content, so a
# render-pipeline change is invisible to the cache — exactly the trap the end
# card fell into. A real customer's preview has 45 whip pans through one
# continuous shot sitting in that cache right now.
_TV = wconfig.TRANSITION_VERSION
_tr_edl = {"effects": {"transition": {"style": "whip_left",
                                      "duration_s": 0.2}}}
check("transitions: an EDL with NO transition keeps its cache",
      renderer.transitions_current(None, {"keep": [[0, 5]]})
      and renderer.transitions_current({}, {"effects": {}}))
check("transitions: a pre-round-48 render of a transition EDL is busted",
      not renderer.transitions_current({"src_sha256": "x"}, _tr_edl)
      and not renderer.transitions_current(None, _tr_edl))
check("transitions: a current render is left alone",
      renderer.transitions_current({"trans_v": _TV}, _tr_edl))
check("transitions: the render stamps trans_v",
      '"trans_v": config.TRANSITION_VERSION' in
      open(os.path.join(os.path.dirname(__file__),
                        "../renderer.py")).read())
check("transitions: the backend's TRANSITION_VERSION matches the worker's",
      f"TRANSITION_VERSION = {_TV}" in _bev)
_bmod2 = {"TRANSITION_VERSION": _TV}
exec(compile(_bev[_bev.index("def _transitions_are_current"):
                  _bev.index("@video_bp.route",
                             _bev.index("def _transitions_are_current"))],
             "video.py", "exec"), _bmod2)
_tic = _bmod2["_transitions_are_current"]
check("transitions: the backend re-exports a final rendered before the fix",
      not _tic({"outro_v": _OV}) and not _tic(None))
check("transitions: the backend leaves a current final alone",
      _tic({"trans_v": _TV}))

# --- honesty: the agent is told the card exists ---------------------------
_sp = agent_prompt.system_prompt()
check("outro: the agent is told exports carry the card",
      "end card" in _sp.lower())
check("outro: the agent is told NOT to cut footage to remove it",
      "Don't cut the user's footage" in _sp
      and "part of every export" in _sp)

# --- capability gating, both directions (v10: the gated claim lives in the
# STATE BLOCK; the prompt itself is capability-neutral) ---------------------
check("sfx: the prompt is capability-neutral",
      "list_sfx_library" not in _sp and "search_sfx" not in _sp)
# The gated claim lives in the state block: found sounds advertised exactly
# when sfx search is on (the pack and its browse tool are deleted).
_saved_sfx_state = cfg.SFX_SEARCH_ENABLED
_saved_web_state = cfg.WEB_SFX_ENABLED
try:
    cfg.SFX_SEARCH_ENABLED = True
    cfg.WEB_SFX_ENABLED = True
    _sb_on2 = agent_prompt.project_state_block("v", "i", "e", [], [])
    check("sfx: found sounds claimed in state when search is on",
          "search_sfx" in _sb_on2)
    cfg.SFX_SEARCH_ENABLED = False
    _sb0 = agent_prompt.project_state_block("v", "i", "e", [], [])
    check("sfx: search off -> no state claim",
          "search_sfx" not in _sb0 and "sound-effects pack" not in _sb0)
    check("sfx: the search tools hide when the capability is off",
          agent_tools._tool_disabled("search_sfx")
          and agent_tools._tool_disabled("fetch_sfx"))
    check("sfx: the fallback hint stops offering found sounds",
          "find on the web" not in
          agent_loop._nearest_alternative("add a whoosh please"))
finally:
    cfg.SFX_SEARCH_ENABLED = _saved_sfx_state
    cfg.WEB_SFX_ENABLED = _saved_web_state
print("== Round-26: sfx through the real tool path ==")
# The layer the schema tests do not reach: tools -> _write_keep -> validate_edl.
# The resolver is stubbed (its own rejections have their own checks); the
# ADD->EDL machinery is what is under test here.
_sctx = EdlStubCtx({"video": {"duration": 60.0}, "words": [], "silences": [],
                    "sentences": []}, 60.0,
                   {"keep": [[0.0, 40.0]], "captions": None})
_saved_rsfx = agent_tools._resolve_sfx
agent_tools._resolve_sfx = lambda ctx, key: (
    {"name": os.path.basename(key), "duration_s": 1.0, "library": False,
     "storage_key": key}, None)
try:
    _r = agent_tools.add_sfx(_sctx, storage_key="sfx/1/whoosh.mp3", at=10.0)
    check("add_sfx writes a version", _r.startswith("EDL v"))
    check("add_sfx stored the sound",
          _sctx.latest_edl()["json"]["sfx"][0]["at"] == 10.0)
    _r2 = agent_tools.add_sfx(_sctx, storage_key="sfx/1/boom.mp3", at=25.0)
    _ids = [x["id"] for x in _sctx.latest_edl()["json"]["sfx"]]
    check("add_sfx mints unique ids", len(set(_ids)) == 2, )
    check("move_sfx retimes it",
          agent_tools.move_sfx(_sctx, id=_ids[0], at=12.0).startswith("EDL v"))
    check("set_audio_gain works on kind 'sfx'",
          agent_tools.set_audio_gain(_sctx, kind="sfx", id=_ids[1],
                                     gain_db=-12.0).startswith("EDL v"))
    check("remove_sfx deletes it",
          agent_tools.remove_sfx(_sctx, id=_ids[0]).startswith("EDL v")
          and len(_sctx.latest_edl()["json"]["sfx"]) == 1)
    # #1690 (20 Nov): removing a sound already gone is the asked outcome.
    _gone = agent_tools.remove_sfx(_sctx, id="nope")
    check("remove_sfx on an unknown id says it is already absent",
          not _gone.startswith("REJECTED") and "already absent" in _gone)
    check("add_sfx refuses a position past the program",
          agent_tools.add_sfx(_sctx, storage_key="sfx/1/pop.mp3",
                              at=999.0).startswith("REJECTED"))
    # A cut that shortens the program must DROP orphaned sounds, not reject
    # the cut.
    _before = len(_sctx.latest_edl()["json"]["sfx"])
    _cut = agent_tools.cut_range(_sctx, start=5.0, end=39.0)
    check("cutting the program drops orphaned sfx instead of rejecting the cut",
          _cut.startswith("EDL v") and "sound effect" in _cut.lower()
          and len(_sctx.latest_edl()["json"]["sfx"]) < _before)
finally:
    agent_tools._resolve_sfx = _saved_rsfx

print("== Round-26 review fixes ==")
# (1) HIGH: sfx is CONTENT-anchored. The prompt tells the agent to land a
# whoosh ON a cut, so a later cut must carry the sound with its moment —
# treating it as program-anchored drifted it by the length of every earlier cut.
_rctx = EdlStubCtx({"video": {"duration": 60.0}, "words": [], "silences": [],
                    "sentences": []}, 60.0,
                   {"keep": [[0.0, 60.0]], "captions": None,
                    "effects": {"zooms": [{"id": "z1", "start": 40.0,
                                           "end": 42.0, "scale": 1.2}]},
                    "sfx": [{"id": "sx1", "storage_key": "sfx:boom",
                             "at": 40.0, "gain_db": -6.0}]})
_rres = agent_tools.cut_range(_rctx, start=10.0, end=20.0)
_rj = _rctx.latest_edl()["json"]
_rtl = Timeline(_rj["keep"], [])
check("sfx follows its moment through a cut, like a zoom",
      abs(_rtl.out_to_src(_rj["sfx"][0]["at"])
          - _rtl.out_to_src(_rj["effects"]["zooms"][0]["start"])) < 0.02)
check("sfx lands back on the ORIGINAL source moment after a cut",
      abs(_rtl.out_to_src(_rj["sfx"][0]["at"]) - 40.0) < 0.02)
check("the agent is TOLD the sound moved (a silent remap is still a lie)",
      "sound effect" in _rres and "moved to" in _rres)
# and a sound whose footage is cut away is dropped, with a note
_dctx = EdlStubCtx({"video": {"duration": 60.0}, "words": [], "silences": [],
                    "sentences": []}, 60.0,
                   {"keep": [[0.0, 60.0]], "captions": None,
                    "sfx": [{"id": "sx1", "storage_key": "sfx:boom",
                             "at": 30.0, "gain_db": -6.0}]})
_dres = agent_tools.cut_range(_dctx, start=25.0, end=40.0)
check("a sound whose moment is cut away is dropped, not left drifting",
      not _dctx.latest_edl()["json"].get("sfx")
      and "no longer in the edit" in _dres)

# (2) removing an INSERT shortens the program exactly like a keep cut — it
# runs the SAME shared remap (round 35.1: the old sfx-only drop left new
# item kinds to reject the removal, and let content-anchored items drift).
import timeline as _tlmod                                      # noqa: E402
_ins = {"keep": [[0.0, 10.0]], "captions": None,
        "inserts": [{"id": "ins1", "asset_key": "media/1/b.mp4",
                     "kind": "clip", "at_output_s": 10.0, "duration_s": 6.0}],
        "sfx": [{"id": "sx1", "storage_key": "sfx:ding", "at": 13.0,
                 "gain_db": -6.0}]}
_i2 = dict(_ins, inserts=[])
_notes = _tlmod.remap_program_items(
    _i2, _tlmod.Timeline(_ins["keep"], _ins["inserts"], None),
    _tlmod.Timeline(_i2["keep"], [], None))
check("remove_insert's remap drops sfx orphaned by the shorter program",
      _i2["sfx"] == [] and any("sound effect" in n for n in _notes))
check("the orphan is actually removed, so validate_edl accepts the write",
      validate_edl(dict(_i2), 60.0).sfx == [])
# content-anchored items FOLLOW their footage through an insert removal —
# a whoosh 1.5s after a 6s insert must fire 1.5s after the junction, not
# 6s late on different footage.
_i3 = {"keep": [[0.0, 5.0], [5.0, 10.0]], "captions": None, "inserts": [],
       "sfx": [{"id": "sx1", "storage_key": "sfx:ding", "at": 12.5,
                "gain_db": -6.0}]}
_tlmod.remap_program_items(
    _i3, _tlmod.Timeline(_i3["keep"],
                         [{"at_output_s": 5.0, "duration_s": 6.0}], None),
    _tlmod.Timeline(_i3["keep"], [], None))
check("remove_insert's remap shifts sfx back with their footage",
      abs(_i3["sfx"][0]["at"] - 6.5) < 0.01)

# (2b) beat_align_cuts must never CLOSE a cut gap: a removed filler is ~2x
# the default tolerance wide, and without the 0.1s neighbour margin both of
# its edges could snap to the SAME beat — silently restoring the footage
# the user removed, as touching spans validate_edl accepts.
_bctx = EdlStubCtx({"words": [], "silences": []}, 20.0,
                   {"keep": [[0.0, 10.0], [10.4, 20.0]], "captions": None})
_bctx.has_main_video = True
_orig_gp = agent_tools._get_perception
agent_tools._get_perception = lambda ctx: {
    "v": 1, "bpm": 120.0, "bpm_conf": 0.9,
    "beats": [9.7, 10.2, 10.7], "vb_env": [], "vb_env_fps": 8.0}
try:
    _bres = agent_tools.beat_align_cuts(_bctx, tolerance_s=0.35)
finally:
    agent_tools._get_perception = _orig_gp
_bkeep = _bctx.latest_edl()["json"]["keep"]
check("beat_align moves the edge that fits (end -> the 10.2 beat)",
      _bres.startswith("EDL v") and abs(_bkeep[0][1] - 10.2) < 0.01)
check("beat_align leaves a gap the collapse would have destroyed",
      _bkeep[1][0] - _bkeep[0][1] >= 0.1 - 1e-9)

# (3) a card-less final must not be permanently undownloadable: the worker
# legitimately stamps outro_v=0, and demanding OUTRO_VERSION would hide it
# forever while the worker's cache kept serving it as current.
#
# This asserted the literal source text `'"outro_v" in (meta or {})'`, which
# pinned the IMPLEMENTATION rather than the intent — and that implementation
# (presence alone) was what let a bumped card version keep exporting the old
# design. The intent is asserted behaviourally above, against the backend's
# real function: outro_v=0 stays current, a stale version does not.
check("a card-less final is still downloadable (intent preserved)",
      _fic({"outro_v": 0}) and not _fic({"outro_v": _OV - 1}))

# (4) the sfx fallback hint must not be swallowed by the effects hint, whose
# regex matches the bare word "effect". (Round 85 retired the pack, so the
# hint's WORDING varies with what's configured — the routing is the check.)
check("'add some sound effects' reaches the sfx hint, not the effects hint",
      "sound" in agent_loop._nearest_alternative("add some sound effects")
      and "color-grade" not in agent_loop._nearest_alternative(
          "add some sound effects"))
check("'make the captions pop' still reaches the captions hint",
      "captions" in agent_loop._nearest_alternative("make the captions pop"))
check("'make it engaging and viral' still reaches the effects hint",
      "color-grade" in agent_loop._nearest_alternative(
          "make it engaging and viral"))

# (5)+(6) the end card must not change geometry or frame rate that the render
# would otherwise have kept. Both were measured as real regressions.
_g_anam = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]]}, 20.0, True, _tl_o, None, [], {"words": []}, False,
    W=1280, H=720, fps=30.0, outro_s=2.5, card_idx=7,
    src_sar=2.0, src_fps=30.0)
check("outro: an anamorphic source is widened, not squashed",
      "scale=2560:720,setsar=1" in _g_anam
      and "color=c=black:s=2560x720" in _g_anam)
_g_fast = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]]}, 20.0, True, _tl_o, None, [], {"words": []}, False,
    W=640, H=360, fps=60.0, outro_s=2.5, card_idx=7,
    src_sar=1.0, src_fps=120.0)
check("outro: a high-fps source keeps its own rate",
      "r=120.000" in _g_fast and "fps=60.000[vprog]" not in _g_fast)
# ...but when the pipeline already normalized, those ARE the right targets.
_g_norm = renderer.build_filtergraph(
    {"keep": [[0.0, 20.0]], "frame": {"ratio": "9:16", "mode": "crop"}},
    20.0, True, _tl_o, None, [], {"words": []}, False,
    W=1080, H=1920, fps=30.0, frame_mode="crop", outro_s=2.5, card_idx=7,
    src_sar=2.0, src_fps=120.0, src_w=1280, src_h=720)
check("outro: a normalized render ignores the source's sar/fps",
      "scale=1080:1920,setsar=1" in _g_norm and "r=30.000" in _g_norm)

# The description the model actually reads must list what the enum accepts —
# a tool whose prose says "music or voiceover" while its enum takes sfx is a
# capability the agent may never discover.
_sag = agent_tools.TOOLS["set_audio_gain"]
check("set_audio_gain's description matches its own enum",
      all(k in _sag[1] for k in ("music", "sfx", "voiceover")))

check("sfx: the honesty layer recognises a sound-effect claim",
      bool(agent_loop.EDIT_CLAIM.search("Added a whoosh on the first cut."))
      and not agent_loop.EDIT_CLAIM.search("I have not added any whoosh."))

# ── Fetching media from a link ───────────────────────────────────────────────
# The security half of these is the point. net_fetch is the only thing between
# a URL the USER chose and a worker holding DATABASE_URL and S3 credentials on
# a network with no egress policy, so each address class gets its own check —
# a regression that re-admits one of them is not visible any other way.

import net_fetch                                              # noqa: E402
import url_media                                              # noqa: E402


def _fetch_refused(url):
    try:
        net_fetch.check_url(url)
    except net_fetch.FetchError:
        return True
    return False


for _bad, _why in [
        ("http://127.0.0.1/x", "loopback"),
        ("http://localhost/x", "loopback by name"),
        ("http://10.0.0.5/x", "RFC1918 10/8"),
        ("http://192.168.1.1/x", "RFC1918 192.168/16"),
        ("http://172.16.0.1/x", "RFC1918 172.16/12"),
        ("http://169.254.169.254/latest/meta-data/", "cloud metadata"),
        ("http://[::1]/x", "IPv6 loopback"),
        ("http://0.0.0.0/x", "unspecified"),
        ("file:///etc/passwd", "file scheme"),
        ("gopher://x/y", "non-HTTP scheme"),
        ("ftp://example.com/x", "non-HTTP scheme"),
        ("notaurl", "no scheme"),
        ("", "empty")]:
    check(f"fetch refuses {_why}: {_bad[:40] or '(empty)'}",
          _fetch_refused(_bad))

# The all-or-nothing rule. A hostname answering with one public AND one
# private address must be refused outright — we do not get to choose which
# address the connect path picks, so accepting it on the strength of the
# public one leaves the decision to whoever controls the DNS.
_real_getaddrinfo = net_fetch.socket.getaddrinfo


def _fake_gai(addrs):
    def gai(host, *a, **k):
        return [(2, 1, 6, "", (ip, 0)) for ip in addrs]
    return gai


try:
    net_fetch.socket.getaddrinfo = _fake_gai(["93.184.216.34"])
    check("a purely public hostname resolves fine",
          net_fetch.check_url("https://example.com/a.mp4") == "example.com")
    net_fetch.socket.getaddrinfo = _fake_gai(["93.184.216.34", "127.0.0.1"])
    check("one private address among public ones refuses the whole host",
          _fetch_refused("https://example.com/a.mp4"))
    net_fetch.socket.getaddrinfo = _fake_gai(["10.1.2.3"])
    check("a hostname resolving only to RFC1918 is refused",
          _fetch_refused("https://internal.example.com/a.mp4"))
finally:
    net_fetch.socket.getaddrinfo = _real_getaddrinfo

# The dot-anchoring that keeps an allowlist an allowlist. Still exercised
# because callers may pass allowed_hosts, and `endswith("archive.org")`
# accepting `evil-archive.org` is the classic way this breaks.
check("allowlist is dot-anchored, not a suffix match",
      net_fetch._host_ok("ia801.archive.org", ["archive.org"])
      and net_fetch._host_ok("archive.org", ["archive.org"])
      and not net_fetch._host_ok("evil-archive.org", ["archive.org"]))

check("a private address is rejected even when allowlisted",
      not net_fetch._ip_is_public(net_fetch._parse_ip("127.0.0.1"))
      and not net_fetch._ip_is_public(net_fetch._parse_ip("169.254.169.254"))
      and net_fetch._ip_is_public(net_fetch._parse_ip("8.8.8.8")))

# Round 40 — the bot-wall fallback chain. A pasted YouTube link failed for a
# real customer AND for the founder's own music-video link; walking alternate
# player clients is the best we can do without operator cookies, so the
# control flow around it is pinned here.
_real_extract = url_media._extract
_real_pause = url_media.config.FETCH_WALL_PAUSE_S
url_media.config.FETCH_WALL_PAUSE_S = 0      # the second walk has its own tests
try:
    _tried = []

    def _walled(url, workdir, prefer=None, client_override=None,
                use_cookies=True, format_mode="adaptive"):
        _tried.append((client_override, use_cookies, format_mode))
        raise url_media.FetchMediaError("Sign in to confirm you're not a bot")

    url_media._extract = _walled
    try:
        url_media._extract_with_fallback("https://youtu.be/x", "/tmp")
        _msg = ""
    except url_media.FetchMediaError as _e:
        _msg = str(_e)
    _expected = [(x["client"], x["cookies"], x["format"])
                 for x in url_media.ytaccess.extraction_strategies()]
    check("every isolated YouTube strategy is tried on a bot wall",
          _tried == _expected)
    check("...then the user is told to attach the file, not just 'failed'",
          "paperclip" in _msg and "not a problem with the link" in _msg)

    # A different error behind the wall means a client got THROUGH and hit
    # something real — that is the useful error, so stop cycling.
    _tried.clear()

    def _private(url, workdir, prefer=None, client_override=None,
                 use_cookies=True, format_mode="adaptive"):
        _tried.append((client_override, use_cookies, format_mode))
        raise url_media.FetchMediaError(
            "Sign in to confirm you're not a bot" if len(_tried) == 1
            else "Private video")

    url_media._extract = _private
    try:
        url_media._extract_with_fallback("https://youtu.be/x", "/tmp")
        _msg2 = ""
    except url_media.FetchMediaError as _e:
        _msg2 = str(_e)
    check("a real error behind the wall stops the chain and is reported",
          _tried == _expected[:2]
          and "Private video" in _msg2)

    # A non-bot-wall first failure must not burn retries at all.
    _tried.clear()

    def _404(url, workdir, prefer=None, client_override=None,
             use_cookies=True, format_mode="adaptive"):
        _tried.append((client_override, use_cookies, format_mode))
        raise url_media.FetchMediaError("HTTP Error 404")

    url_media._extract = _404
    try:
        url_media._extract_with_fallback("https://x.com/y", "/tmp")
    except url_media.FetchMediaError:
        pass
    check("a non-YouTube failure keeps the original extraction path",
          _tried == [(None, True, "adaptive")])

    # And a client that gets through returns immediately.
    _tried.clear()

    def _recovers(url, workdir, prefer=None, client_override=None,
                  use_cookies=True, format_mode="adaptive"):
        _tried.append((client_override, use_cookies, format_mode))
        if len(_tried) == 2:
            return ("/tmp/dl.mp4", {"title": "ok"})
        raise url_media.FetchMediaError("Sign in to confirm you're not a bot")

    url_media._extract = _recovers
    _p, _i = url_media._extract_with_fallback("https://youtu.be/x", "/tmp")
    check("a client that gets through wins and stops the chain",
          _p == "/tmp/dl.mp4"
          and _tried == _expected[:2])
finally:
    url_media.config.FETCH_WALL_PAUSE_S = _real_pause
    url_media._extract = _real_extract

# URLs as models actually pass them.
check("a markdown link is unwrapped",
      agent_tools._clean_url("[my song](https://x.com/a.mp3)")
      == "https://x.com/a.mp3")
check("angle brackets are stripped",
      agent_tools._clean_url("<https://x.com/a.mp4>") == "https://x.com/a.mp4")
check("trailing sentence punctuation is stripped",
      agent_tools._clean_url("https://x.com/a.mp4).") == "https://x.com/a.mp4")
check("a bare url survives untouched",
      agent_tools._clean_url(" https://x.com/a.mp4 ")
      == "https://x.com/a.mp4")

check("a media extension routes straight to a direct download",
      url_media.looks_direct("https://x.com/a/b.MP4")
      and url_media.looks_direct("https://x.com/a.mp3?token=1")
      and not url_media.looks_direct("https://youtube.com/watch?v=abc"))

# Every kind classify() can return needs a byte ceiling and a next step, or a
# fetched file lands with no limit applied / the agent is told nothing about
# how to use it.
for _k in (url_media.KIND_VIDEO, url_media.KIND_AUDIO, url_media.KIND_IMAGE):
    check(f"kind '{_k}' has a byte ceiling, a label and a next step",
          _k in url_media.KIND_MAX_BYTES and _k in url_media.KIND_LABEL
          and _k in agent_tools._FETCH_NEXT_STEP)

# Fetched media reuses the EXISTING asset kinds, so it shows up in the studio
# with no frontend change. A new kind here would need a DB migration and a
# branch in every surface that already renders these.
check("fetched media uses kinds the schema already allows",
      {url_media.KIND_VIDEO, url_media.KIND_AUDIO, url_media.KIND_IMAGE}
      == {"video_clip", "music", "image_ref"})

check("fetched objects live under their own prefix",
      url_media.storage_key(7, url_media.KIND_VIDEO, "x.mp4")
      .startswith("fetched/7/"))
check("the fetched prefix keeps the file extension",
      url_media.storage_key(7, url_media.KIND_AUDIO, "x.mp3").endswith(".mp3"))

# The honesty layer is where a side-effect tool silently breaks: a truthful
# "I downloaded your song" on a zero-EDL-write turn must not be deleted as a
# fabrication, and the turn facts must still say it is not IN the video.
# Same sentence, same zero-write turn, opposite verdicts — the ONLY
# difference is whether a fetch happened. This is the check that would have
# caught forgetting to OR ctx.urls_fetched into `acted`, which silently
# deletes a correctly-working tool's truthful summary.
_claim = "I added your song to the project."
check("a fetch counts as having acted, so a truthful report survives",
      not agent_loop._reply_violations(
          _claim, wrote=False, previewed=False, acted=True))
check("with nothing fetched, the same sentence is caught as fabrication",
      agent_loop._reply_violations(
          _claim, wrote=False, previewed=False, acted=False))

check("a pasted link reaches the link hint, not the music hint",
      "What I CAN do with a link" in
      (agent_loop._nearest_alternative(
          "add this song https://youtube.com/watch?v=x") or ""))
check("a music request with no link still reaches the music hint",
      "What I CAN do:" in
      (agent_loop._nearest_alternative("add some music") or "")
      and "with a link" not in
      (agent_loop._nearest_alternative("add some music") or ""))

# Deployment gating (v10). The old str.replace claim tables are gone — the
# CORE prompt is capability-neutral by construction, so there is nothing to
# swap out per deployment. Assert the neutrality directly: none of the gated
# capabilities may be claimed unconditionally in the prompt (the CAPABILITIES
# block, the state block and the skills' own "when listed" phrasing are the
# gated surfaces).
_core = agent_prompt.CORE_PROMPT
for _tok in ("list_music_library", "list_sfx_library", "fetch_url",
             "record_website", "search_stock", "generate_image",
             "generate_video"):
    check(f"core prompt never claims {_tok} unconditionally",
          _tok not in _core)

# A URL can LOOK direct and not be one — Wikipedia and many CMSes serve HTML
# at a path ending ".webm"/".mp4". Found by smoke-testing a real Commons file
# page: the direct GET 404'd and the extractor was never tried, so a link that
# works fine was reported to the user as broken.
_real_direct, _real_extract = url_media._download_direct, url_media._extract
_real_avail = url_media._ytdlp_available
_real_check = net_fetch.check_url


def _boom(*a, **k):
    raise net_fetch.FetchError("HTTP 404")


try:
    # These hosts do not resolve, and the address policy would (correctly)
    # refuse them before any of the routing below is reached.
    net_fetch.check_url = lambda url, allowed_hosts=None: "site.example"
    url_media._ytdlp_available = lambda: True
    url_media._download_direct = _boom
    _calls = []

    def _fake_extract(url, workdir, prefer=None):
        _calls.append(url)
        raise url_media.FetchMediaError("Private video")

    url_media._extract = _fake_extract
    try:
        url_media.fetch("https://site.example/page/thing.webm", "/tmp")
        _err = None
    except url_media.FetchMediaError as e:
        _err = str(e)
    check("a direct URL that 404s still falls through to the extractor",
          _calls == ["https://site.example/page/thing.webm"])
    # ...and when BOTH fail, the HTTP error is the one the user can act on.
    check("both routes failing reports the actionable HTTP error",
          _err == "HTTP 404")

    # A page URL that never looked direct must report the EXTRACTOR's reason,
    # not a fabricated HTTP one.
    _calls.clear()
    try:
        url_media.fetch("https://site.example/watch?v=abc", "/tmp")
        _err2 = None
    except url_media.FetchMediaError as e:
        _err2 = str(e)
    check("a page link reports the extractor's own reason",
          _err2 == "Private video")
finally:
    url_media._download_direct = _real_direct
    url_media._extract = _real_extract
    url_media._ytdlp_available = _real_avail
    net_fetch.check_url = _real_check

check("a title carrying its own extension does not get a doubled one",
      url_media._title_from("https://x/", {"title": "My Song.mp3"}, "music")
      == "My Song.mp3"
      and url_media._title_from("https://x/", {"title": "clip.webm"},
                                "video_clip") == "clip.mp4")
check("a missing title falls back to the URL's last segment",
      url_media._title_from("https://x.com/a/track.mp3", {}, "music")
      == "track.mp3")

# The link hint is FIRST in the scan, so an over-broad pattern steals every
# message it touches. `youtu\.?be` used to match the bare word "youtube".
check("a bare mention of youtube is not treated as a link",
      "with a link" not in
      (agent_loop._nearest_alternative(
          "make it look like a youtube video") or "")
      and "with a link" not in
      (agent_loop._nearest_alternative("crop it for tiktok") or ""))
check("a real link is still treated as one",
      "with a link" in
      (agent_loop._nearest_alternative(
          "use this https://vimeo.com/12345") or "")
      and "with a link" in
      (agent_loop._nearest_alternative("grab youtu.be/abc123") or ""))

# yt-dlp's stderr reaches the user, and the URL is attacker-chosen — so an
# unredacted message is a port scanner with a readable oracle. The prose is
# what makes an error actionable, so only addresses are removed.
check("an extractor error keeps its reason but loses the address",
      url_media._safe_detail(
          "ERROR: [generic] Connection refused http://10.0.0.5:8080/x")
      == "[generic] Connection refused …"
      and url_media._safe_detail("ERROR: [youtube] abc: Private video.")
      == "[youtube] abc: Private video."
      and "fd00" not in url_media._safe_detail("connect [fd00::1]:9200 failed"))
check("an empty extractor error still says something",
      url_media._safe_detail("") == "no media found at that link")


class _FakeCtx:
    def __init__(self, urls=(), images=()):
        self.urls_fetched = list(urls)
        self.images_generated = list(images)


# Every system-authored "nothing changed" message keys on the EDL, which is
# not the same as the project: a turn can download a file and THEN time out,
# and telling the user nothing happened sends them off to re-paste a link
# whose media is already in their picker.
check("a timed-out turn that downloaded something says so",
      "1 file downloaded from your link" in
      agent_loop._assets_made_note(_FakeCtx(urls=[{"a": 1}])))
check("plurals read correctly",
      "2 files downloaded from your links" in
      agent_loop._assets_made_note(_FakeCtx(urls=[1, 2])))
check("a turn that made nothing adds no note",
      agent_loop._assets_made_note(_FakeCtx()) == "")
check("downloads and generated images are both reported",
      "downloaded" in agent_loop._assets_made_note(
          _FakeCtx(urls=[1], images=[1]))
      and "generated image" in agent_loop._assets_made_note(
          _FakeCtx(urls=[1], images=[1])))

check("a fetched file keeps the extension it was actually saved with",
      url_media._title_from("https://x/", {"title": "clip"}, "music",
                            "/tmp/dl.wav") == "clip.wav"
      and url_media._title_from("https://x/", {"title": "clip"}, "video_clip",
                                "/tmp/dl.mov") == "clip.mov")

check("fetch_url is visible while the deployment enables it",
      agent_tools._tool_disabled("fetch_url") is False
      and wconfig.URL_FETCH_ENABLED)

# ...and actually disappears when it does not. Asserting the flag flips the
# tool is the point: a gate that is declared but never consulted reads exactly
# like a working one until a deployment turns it off.
try:
    wconfig.URL_FETCH_ENABLED = False
    check("fetch_url disappears from the schema when disabled",
          agent_tools._tool_disabled("fetch_url") is True
          and "fetch_url" not in
          [t["function"]["name"] for t in agent_tools.openai_tools()]
          and "- fetch_url(" not in agent_tools.capabilities_digest())
finally:
    wconfig.URL_FETCH_ENABLED = True

# ---- round 36: context-aware music defaults --------------------------------
# The prod failure this pins: a 13s wave-ambience video (0 transcribed words)
# got music at -14dB with a sidechain duck keyed on the waves — the user said
# "im not hearing the music" twice. With no speech under the window the tool
# must make the music the lead audio, not a bed.
_saved_resolve = agent_tools._resolve_music
agent_tools._resolve_music = lambda ctx, key: (
    {"name": "Song", "duration_s": 200.0, "storage_key": key}, None)
try:
    _idx_speech = {"sentences": [{"t0": 1.0, "t1": 9.0}], "words": [],
                   "silences": []}
    _idx_mute = {"sentences": [], "words": [], "silences": []}
    ctx_m1 = EdlStubCtx(_idx_speech, 20.0, {"keep": [[0.0, 20.0]]})
    agent_tools.add_music(ctx_m1, "library:x")
    _m = ctx_m1.latest_edl()["json"]["music"][0]
    check("music under speech defaults to the -18dB smooth-duck bed",
          _m["gain_db"] == -18.0 and _m["duck"] is True
          and _m["duck_mode"] == "smooth")
    ctx_m2 = EdlStubCtx(_idx_mute, 20.0, {"keep": [[0.0, 20.0]]})
    _r2 = agent_tools.add_music(ctx_m2, "library:x")
    _m2 = ctx_m2.latest_edl()["json"]["music"][0]
    check("missing transcript and loudness data keep an unclassified recording as a bed",
          _m2["gain_db"] == -18.0 and _m2["duck"])
    ctx_m3 = EdlStubCtx(_idx_mute, 20.0, {"keep": [[0.0, 20.0]]})
    _r3 = agent_tools.add_music(ctx_m3, "library:x", gain_db=-14.0)
    check("an explicit gain on a speechless video is preserved",
          ctx_m3.latest_edl()["json"]["music"][0]["gain_db"] == -14.0)
    ctx_m4 = EdlStubCtx(_idx_speech, 20.0, {"keep": [[10.0, 20.0]]})
    ctx_m4._music_levels = {"source": -65.0, "library:x": None}
    agent_tools.add_music(ctx_m4, "library:x")
    check("a measured quiet programme with the speech removed lets the music lead",
          ctx_m4.latest_edl()["json"]["music"][0]["gain_db"] == -4.0)
finally:
    agent_tools._resolve_music = _saved_resolve

# ---- round 36: subject-aware crop + b-roll cover in the graph ---------------
_edl_focus = default_edl(60.0)
_edl_focus["keep"] = [[0.0, 30.0]]
_edl_focus["frame"] = {"ratio": "9:16", "mode": "crop", "focus_x": 0.31}
_edl_focus = validate_edl(_edl_focus, 60.0).model_dump()
import renderer as _rnd                                       # noqa: E402
_gf = _rnd.build_filtergraph(
    _edl_focus, 60.0, True, Timeline(_edl_focus["keep"]), None, [],
    {"sentences": [], "words": [], "silences": []}, preview=True,
    W=1080, H=1920, frame_mode="crop", src_w=1920, src_h=1080,
    frame_focus=(0.31, None))
# Perf round: with the probed source size the cover crop cuts its window out
# of the SOURCE first (renderer._cover_geometry reproduces the legacy
# scale-then-crop framing); the focus point positions that window.
_fx_geo = _rnd._cover_geometry(1920, 1080, 1080, 1920, (0.31, None))
check("focused crop aims the source window at the focus point",
      f"crop='min(iw,{_fx_geo[2]})':'min(ih,{_fx_geo[3]})'"
      f":'min({_fx_geo[0]},iw-ow)'" in _gf
      and _fx_geo[0] + _fx_geo[2] / 2 < 1920 * 0.45)
_gf_center = _rnd.build_filtergraph(
    _edl_focus, 60.0, True, Timeline(_edl_focus["keep"]), None, [],
    {"sentences": [], "words": [], "silences": []}, preview=True,
    W=1080, H=1920, frame_mode="crop", src_w=1920, src_h=1080,
    frame_focus=None)
_c_geo = _rnd._cover_geometry(1920, 1080, 1080, 1920, None)
check("no focus keeps a centered source window",
      f":'min({_c_geo[0]},iw-ow)'" in _gf_center
      and abs(_c_geo[0] + _c_geo[2] / 2 - 960) <= 4
      and "clip(iw*" not in _gf_center)

_edl_cov = default_edl(60.0)
_edl_cov["keep"] = [[0.0, 30.0]]
_edl_cov["overlays"] = [{"id": "ov1", "asset_key": "clips/1/b.mp4",
                         "kind": "video", "start": 5.0, "duration_s": 4.0,
                         "fit": "cover"}]
_edl_cov = validate_edl(_edl_cov, 60.0).model_dump()
check("fit=cover survives validation", _edl_cov["overlays"][0]["fit"] == "cover")
_gc = _rnd.build_filtergraph(
    _edl_cov, 60.0, True, Timeline(_edl_cov["keep"]), None, [],
    {"sentences": [], "words": [], "silences": []}, preview=True,
    W=1280, H=720, src_w=1280, src_h=720,
    overlay_inputs=[(1, _edl_cov["overlays"][0])])
check("cover overlay scales to FILL the frame and crops the overflow",
      "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720"
      in _gc)
check("cover overlay still windows on program time",
      "enable='gte(t,5.000)*lt(t,9.000)'" in _gc)

# ---- round 36: record_website honesty gates --------------------------------
import webrecord as _wrec                                     # noqa: E402
check("record_website visibility tracks browser availability exactly",
      agent_tools._tool_disabled("record_website") == (not _wrec.available()))
if not _wrec.available():
    check("record_website vanishes from schema and capabilities",
          "record_website" not in
          [t["function"]["name"] for t in agent_tools.openai_tools()]
          and "- record_website(" not in agent_tools.capabilities_digest())
    import agent_prompt as _ap                                # noqa: E402
    check("prompt drops the WEBSITE CAPTURE bullet without the browser",
          "WEBSITE CAPTURE" not in _ap.system_prompt())

print(f"\nALL {PASS} CHECKS PASSED")

print("== Round-41: free-tier watermark ==")
import graphics as _gfx                                        # noqa: E402

# The mark ships ENABLED by the owner's decision. Asserted explicitly so the
# shipped state is always a deliberate one, in either direction.
check("watermark: ships ENABLED (owner's call; /tools copy still outstanding)",
      wconfig.WATERMARK_ENABLED is True)
# Everything below tests the LOGIC, which must be correct whatever the
# deployment switch says, so the flag is forced on for the duration.
_wm_was = wconfig.WATERMARK_ENABLED
wconfig.WATERMARK_ENABLED = True

# Entitlement. The asymmetry is the point: marking a PAYING customer's export
# is a broken promise, so both the variant and the plan must say "mark it".
check("watermark: a free user's FINAL is marked",
      renderer.wants_watermark("final", is_paid=False))
check("watermark: a paid user's FINAL is clean",
      not renderer.wants_watermark("final", is_paid=True))
check("watermark: previews are NEVER marked (free or paid)",
      not renderer.wants_watermark("preview", is_paid=False)
      and not renderer.wants_watermark("preview", is_paid=True))
check("watermark: wm_v stamps the version for free, 0 for paid",
      renderer.watermark_version("final", False) == wconfig.WATERMARK_VERSION
      and renderer.watermark_version("final", True) == 0)

# Cache. This is the end-card bug's shape: the worker busts correctly only if
# something asks it to, and an upgrade MUST invalidate a marked export.
check("watermark: an upgraded user's cached MARKED final re-encodes",
      not renderer.watermark_current({"wm_v": 1}, "final", is_paid=True))
check("watermark: a lapsed user's cached CLEAN final re-encodes",
      not renderer.watermark_current({"wm_v": 0}, "final", is_paid=False))
check("watermark: a correctly-marked final is served from cache",
      renderer.watermark_current({"wm_v": wconfig.WATERMARK_VERSION},
                                 "final", is_paid=False))
check("watermark: a paid user's clean final is served from cache",
      renderer.watermark_current({"wm_v": 0}, "final", is_paid=True))
check("watermark: previews ignore the mark entirely (no re-render storm)",
      renderer.watermark_current({}, "preview", is_paid=False)
      and renderer.watermark_current(None, "preview", is_paid=True))
check("watermark: changing the admin position invalidates a marked final",
      not renderer.watermark_current(
          {"wm_v": wconfig.WATERMARK_VERSION, "wm_p": "frame"},
          "final", is_paid=False,
          settings={"enabled": True, "force": False, "scene_top": True})
      and renderer.watermark_current(
          {"wm_v": wconfig.WATERMARK_VERSION, "wm_p": "scene"},
          "final", is_paid=False,
          settings={"enabled": True, "force": False, "scene_top": True}))
check("watermark: lower position has its own cache identity",
      not renderer.watermark_current(
          {"wm_v": wconfig.WATERMARK_VERSION, "wm_p": "frame"},
          "final", is_paid=False,
          settings={"enabled": True, "force": False, "lower": True})
      and renderer.watermark_current(
          {"wm_v": wconfig.WATERMARK_VERSION, "wm_p": "lower"},
          "final", is_paid=False,
          settings={"enabled": True, "force": False, "lower": True}))

# The backend half must agree, or the studio serves a stale final forever.
_bev2 = open(os.path.join(os.path.dirname(__file__),
                          "../../backend/routes/video.py")).read()
check("watermark: the backend's WATERMARK_VERSION matches the worker's",
      f"WATERMARK_VERSION = {wconfig.WATERMARK_VERSION}" in _bev2)

# ---- the two halves must agree on the TOGGLES too, not just the version ----
# This is the deadlock that shipped: the worker read the admin `force` switch
# and the backend did not, so a PAID account with Force on rendered wm_v=1,
# the backend's gate wanted 0, hid the finished export as "stale", asked for a
# re-render, got the identical cached asset back, and hid it again. Download
# spun forever and no file ever reached the user. A version match alone could
# never catch that -- the rule is what drifted, so the rule is what is tested.
# The backend's own source is exec'd (Flask-land is too heavy to import) and
# driven through the same truth table as the worker's wants_watermark.
_wm_ns = {"WATERMARK_VERSION": wconfig.WATERMARK_VERSION}
exec(compile(ast.Module(
    body=[n for n in ast.parse(_bev2).body
          if isinstance(n, ast.FunctionDef)
          and n.name in ("_watermark_wanted", "_watermark_is_current")],
    type_ignores=[]), "<backend video.py>", "exec"), _wm_ns)
check("watermark: the backend exposes the toggle rule as its own function",
      "_watermark_wanted" in _wm_ns and "_watermark_is_current" in _wm_ns)
check("watermark: the backend actually READS video_settings",
      "_watermark_settings" in _bev2 and "watermark_force" in _bev2
      and "watermark_scene_top" in _bev2 and "watermark_lower" in _bev2)

for _paid in (False, True):
    for _en in (False, True):
        for _force in (False, True):
            _s = {"enabled": _en, "force": _force}
            _worker_marks = renderer.wants_watermark("final", _paid, _s)
            _worker_v = (wconfig.WATERMARK_VERSION if _worker_marks else 0)
            _backend_v = _wm_ns["_watermark_wanted"](_paid, _s)
            check(f"watermark agree: paid={_paid} enabled={_en} "
                  f"force={_force} -> worker {_worker_v} == backend "
                  f"{_backend_v}", _worker_v == _backend_v)
            # And the gate must ACCEPT what the worker just produced, or the
            # studio hides a finished export and loops on it forever.
            check(f"watermark no-deadlock: paid={_paid} enabled={_en} "
                  f"force={_force}",
                  _wm_ns["_watermark_is_current"]({"wm_v": _worker_v},
                                                  _paid, _s))

for _position, _placement in (
        ("frame", {"scene_top": False, "lower": False}),
        ("lower", {"scene_top": False, "lower": True}),
        ("scene", {"scene_top": True, "lower": False})):
    _s = {"enabled": True, "force": False, **_placement}
    _meta = {"wm_v": wconfig.WATERMARK_VERSION, "wm_p": _position}
    check(f"watermark position agree: {_position}",
          renderer.watermark_current(_meta, "final", False, _s)
          and _wm_ns["_watermark_is_current"](_meta, False, _s))

# Geometry (v6): the sponsor-style mark at the TOP-RIGHT — its three lines
# end on ONE right edge, the robot sits left of the wordmark and clear of
# it, and the whole mark (its soft shade included) stays inside the frame.
for _W, _H in ((1080, 1920), (1920, 1080), (1080, 1080), (864, 1080)):
    _g = renderer.watermark_geometry(_W, _H)
    _ix0, _iy0, _ix1, _iy1 = _g["ink"]
    _rows = _g["rows"]
    check(f"watermark {_W}x{_H}: the mark (shade included) fits inside the frame",
          _g["image"][0] >= 0 and _g["image"][1] >= 0
          and _g["image"][0] + _g["image"][2] <= _W
          and _g["image"][1] + _g["image"][3] < _H)
    check(f"watermark {_W}x{_H}: it sits top-RIGHT",
          _ix0 > _W * 0.45 and _ix1 == _W - _g["margin_x"])
    check(f"watermark {_W}x{_H}: the three lines end on one right edge",
          all(abs(r[2] - _ix1) <= 1 for r in _rows.values()))
    check(f"watermark {_W}x{_H}: EDITED USING / Valmera AI / valmera.io read "
          f"top to bottom",
          _rows["kick"][3] <= _rows["name"][1] and _rows["name"][3] <= _rows["url"][1])
    check(f"watermark {_W}x{_H}: the robot sits left of the wordmark, clear of it",
          _g["rx"] + _g["rw"] < _rows["name"][0] and _g["rx"] >= _ix0
          and _g["ry"] < _rows["name"][1] and _g["ry"] + _g["rh"] > _rows["name"][3])

# v3's whole point, kept on the right edge: on a 9:16 reel Instagram's
# full-screen "cover" zoom crops ~9% off EACH side and overlays its header on
# the top strip — the mark's right edge must clear the side-crop and its top
# must sit below the UI band, or a zoomed Reel eats the mark again
# (2026-08-10: it did, at the old single 3% margin).
_g916 = renderer.watermark_geometry(1080, 1920)
check("watermark 9:16: the mark's right edge clears Instagram's ~9% side-crop",
      1080 - _g916["ink"][2] >= int(1080 * 0.095))
check("watermark 9:16: the mark sits below the top UI band (>=4.5% of H)",
      _g916["top"] >= int(1920 * 0.045) and _g916["ink"][1] == _g916["top"])
# v7, the brand slot (owner, 24 Oct 2026, after Senra's "PRESENTED BY ramp"):
# below the Shorts/TikTok/Reels top controls (they reach ~9-10.5% down), at
# 12.5% of the height -- the first clear band, the same on every short.
check("watermark 9:16: the mark takes the brand slot under the feeds' top "
      "controls (top at 12.5% of H)",
      _g916["top"] == int(round(1920 * 0.125)) and _g916["top"] > int(1920 * 0.105))

_lower_y = renderer.watermark_anchor_y(
    {}, 1080, 1920, 1080, 1920,
    {"enabled": True, "force": False, "lower": True})
_glower = renderer.watermark_geometry(1080, 1920, _lower_y)
check("watermark lower: preserves the original horizontal alignment",
      _glower["ink"][0] == _g916["ink"][0] and _glower["ink"][2] == _g916["ink"][2]
      and _glower["rx"] == _g916["rx"])
check("watermark lower: moves down by 5% of frame height (12.5% -> 17.5%)",
      _glower["top"] == int(round(1920 * 0.125)) + int(round(1920 * 0.05))
      and _glower["top"] > _g916["top"]
      and _glower["ink"][3] < 1920)

_scene_edl = {"frame": {"ratio": "9:16", "mode": "pad_blur"}}
_scene_y = renderer.watermark_anchor_y(
    _scene_edl, 1920, 1080, 1080, 1920,
    {"enabled": True, "force": False, "scene_top": True})
_scene_fit = renderer.fit_fractions(1920, 1080, 1080, 1920, "pad_blur")
_scene_top = int(round(_scene_fit[2] * 1920))
_scene_bottom = int(round(_scene_fit[4] * 1920))
check("watermark scene-top: horizontal footage in a padded 9:16 frame "
      "moves the mark onto the visible scene",
      _scene_y is not None and _scene_top < _scene_y < _scene_bottom
      and _scene_y > _g916["top"])
check("watermark scene-top: current corner and ineligible layouts stay put",
      renderer.watermark_anchor_y(
          _scene_edl, 1920, 1080, 1080, 1920,
          {"scene_top": False}) is None
      and renderer.watermark_anchor_y(
          {"frame": {"ratio": "9:16", "mode": "crop"}},
          1920, 1080, 1080, 1920, {"scene_top": True}) is None
      and renderer.watermark_anchor_y(
          {"frame": {"ratio": "16:9", "mode": "pad"}},
          1920, 1080, 1920, 1080, {"scene_top": True}) is None)

# Font drift: a family-name mismatch falls back to DejaVu SILENTLY, which is
# exactly how a bare font override once shipped the wrong face.
_wm_ttf = os.path.join(os.path.dirname(__file__), "..", "fonts",
                       "PlusJakartaSans-ExtraBold.ttf")
check("watermark: the wordmark font is bundled", os.path.exists(_wm_ttf))
# Resolved through fontconfig (fc-scan), which is what libass itself uses to
# turn a style's Fontname into a face -- so this asserts the real lookup, not
# a parallel guess at it. fontTools is tried first only because it needs no
# external binary. If NEITHER is available the check must FAIL LOUDLY rather
# than pass silently: a name mismatch falls back to DejaVu with no error
# anywhere, which is how a bare font override once shipped the wrong face.
_fam = None
try:
    from fontTools.ttLib import TTFont as _TTF
    _fam = {r.toUnicode() for r in _TTF(_wm_ttf)["name"].names
            if r.nameID in (1, 4, 16)}
except ImportError:
    try:
        _out = subprocess.run(["fc-scan", "--format", "%{family}", _wm_ttf],
                              capture_output=True, text=True, timeout=20)
        if _out.returncode == 0:
            _fam = {x.strip() for x in _out.stdout.split(",") if x.strip()}
    except (OSError, subprocess.SubprocessError):
        _fam = None
check("watermark: the bundled font really answers to WATERMARK_FONT_NAME "
      "(a mismatch falls back to DejaVu with no error anywhere)",
      bool(_fam) and wconfig.WATERMARK_FONT_NAME in _fam)

# The robot's aspect is pinned: a regenerated asset with another shape
# changes the mark's lockup, which must be a deliberate, version-bumped act.
try:
    from PIL import Image as _Img
    _rw, _rh = _Img.open(renderer.robot_path()).size
    check("watermark: WATERMARK_ROBOT_ASPECT matches the bundled robot.png",
          abs(_rw / _rh - wconfig.WATERMARK_ROBOT_ASPECT) < 0.01)
except ImportError:
    pass

# v6 draws the whole mark (type, robot, soft shade) into ONE image laid by
# one overlay: no libass layer, no motion, one steady signature.
_wm_dir = tempfile.mkdtemp()
_wm_img = renderer.watermark_image(_wm_dir, 1080, 1920)
check("watermark: the mark image is drawn", bool(_wm_img) and os.path.exists(_wm_img))
try:
    from PIL import Image as _Img
    _im = _Img.open(_wm_img)
    check("watermark: the image is RGBA at the size the overlay lays",
          _im.mode == "RGBA" and list(_im.size) == _g916["image"][2:])
except ImportError:
    pass
check("watermark: the retired libass text layer is not written",
      renderer.build_watermark_ass(os.path.join(_wm_dir, "wm.ass"), 25.0,
                                   1080, 1920) is None)
check("watermark: agreed attribution and address",
      wconfig.WATERMARK_TEXT == "Edited using Valmera AI"
      and wconfig.WATERMARK_KICKER_TEXT == "EDITED USING"
      and wconfig.WATERMARK_NAME_TEXT == "Valmera AI"
      and wconfig.WATERMARK_URL_TEXT == "valmera.io")
# The overlay MUST end with the programme. The mark is a looped still, so
# with overlay's default shortest=0 the filter emits frames forever after the
# video ends and ffmpeg encodes into the void -- this hung a real export at
# 89% for 8 minutes with a healthy heartbeat, which reads as "slow", not
# "broken", and never finishes.
_wm_graph = ";".join(renderer._watermark_parts("v0", "vout", 9, None,
                                               1080, 1920))
check("watermark: the overlay ends with the programme (shortest=1)",
      "shortest=1" in _wm_graph)
check("watermark: one overlay at the mark's own corner, no text layer",
      f"overlay={_g916['image'][0]}:{_g916['image'][1]}:" in _wm_graph
      and "subtitles=" not in _wm_graph)
check("watermark: the looped mark input is bounded by -t like every other "
      "still in the renderer",
      'f"{tl.out_duration + 5.0:.3f}"' in open(
          os.path.join(os.path.dirname(__file__), "..", "renderer.py")).read())

# The kill switch is the one-env-var undo if the mark has to come off in a
# hurry, so it is asserted directly rather than inferred from the default.
wconfig.WATERMARK_ENABLED = False
check("watermark: WATERMARK_ENABLED=0 really disables the mark",
      not renderer.wants_watermark("final", is_paid=False)
      and renderer.watermark_version("final", False) == 0)
wconfig.WATERMARK_ENABLED = _wm_was

# ── Live admin toggles (db.video_settings) ───────────────────────────────
_ON = {"enabled": True, "force": False}
_OFF = {"enabled": False, "force": False}
_FORCE = {"enabled": True, "force": True}
check("toggle: master OFF marks nobody, free included",
      not renderer.wants_watermark("final", False, _OFF)
      and not renderer.wants_watermark("final", True, _OFF))
check("toggle: master ON marks free but not paid",
      renderer.wants_watermark("final", False, _ON)
      and not renderer.wants_watermark("final", True, _ON))
check("toggle: FORCE marks paid too (so the owner can see it)",
      renderer.wants_watermark("final", True, _FORCE)
      and renderer.wants_watermark("final", False, _FORCE))
check("toggle: FORCE does NOT override the master switch",
      not renderer.wants_watermark("final", True,
                                   {"enabled": False, "force": True}))
check("toggle: FORCE still never touches previews",
      not renderer.wants_watermark("preview", False, _FORCE))
check("toggle: flipping a switch busts the cached final both ways",
      not renderer.watermark_current({"wm_v": 1}, "final", False, _OFF)
      and not renderer.watermark_current({"wm_v": 0}, "final", True, _FORCE))

# The backend owns the table; the worker must survive it not existing yet.
_bav = open(os.path.join(os.path.dirname(__file__),
                         "../../backend/routes/admin_video.py")).read()
check("toggle: the backend creates video_settings lazily (not in models.py)",
      "CREATE TABLE IF NOT EXISTS video_settings" in _bav)
check("toggle: the backend migrates the scene-top choice on the live table",
      "ADD COLUMN IF NOT EXISTS" in _bav
      and "watermark_scene_top BOOLEAN DEFAULT FALSE" in _bav)
check("toggle: the backend migrates the lower choice on the live table",
      "ADD COLUMN IF NOT EXISTS" in _bav
      and "watermark_lower BOOLEAN DEFAULT FALSE" in _bav)
check("toggle: the worker checks to_regclass before reading the table "
      "(a failed statement would poison the render's transaction)",
      "to_regclass('public.video_settings')" in
      open(os.path.join(os.path.dirname(__file__), "..", "db.py")).read())

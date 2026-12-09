"""Round 5 (9 Dec): pictures by scene, and the cutter's ladder before a narration card."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fit
import reel
import wf3


def test_short_lines_get_period_scene_searches_that_photo_searches_can_read(monkeypatch):
    sc = dict(title="The Walkman", segments=[dict(say="Sony staff rode the Yamanote Line handing out players."),
                                             dict(say="It sold out.")])
    rows = [dict(i=0, short=True, missing=[dict(thing="Staff demonstrate playback to commuters", word_i=3)]),
            dict(i=1, short=False, missing=[])]
    answer = {"lines": [{"i": 0, "scenes": [{"thing": "Yamanote Line train, Tokyo 1979", "must_show": "a 1979 Yamanote train",
                                              "as_of": "1979", "photo": ["Yamanote Line 1979"],
                                              "video": ["Tokyo commuter train 1979 archival footage"]}]}]}
    seen = {}

    def ask(system, content, **kw):
        seen["text"] = content[0]["text"]
        return json.dumps(answer), dict(provider="openai", model="m", usd=0.0)
    monkeypatch.setattr(wf3.writer, "ask", ask)
    ctx = SimpleNamespace(log=lambda m: None)
    out, use = wf3.scene_briefs(ctx, sc, rows)
    brief, = out[0]
    assert brief["word_i"] == 3 and brief["scene"] and brief["video_searches"] == ["Tokyo commuter train 1979 archival footage"]
    assert "Staff demonstrate playback to commuters" in seen["text"]
    named = [wf3.scene_named(brief)]
    asks = wf3.photo_searches({"segments": [{"see": [brief]}]}, named)
    assert asks and asks[0]["searches"][0] == "Yamanote Line 1979"


def test_an_unanswered_scene_call_leaves_the_notes_to_the_top_up(monkeypatch):
    monkeypatch.setattr(wf3.writer, "ask", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("503")))
    out, use = wf3.scene_briefs(SimpleNamespace(log=lambda m: None), dict(segments=[dict(say="x")]),
                                [dict(i=0, short=True, missing=[dict(thing="t")])])
    assert out == {} and use is None


def _clock(words):
    return SimpleNamespace(segs=[(0, len(words))], seg_words=lambda _: [dict(w=w, t0=i) for i, w in enumerate(words)])


def test_a_phrase_with_nothing_of_its_own_takes_an_unseen_picture_of_the_neighbouring_line():
    # line 1 (the press preview) has no fitting picture; line 0's second photograph fits line 0 and is not yet on screen
    words0, words1 = ["Morita", "ordered", "the", "batch"], ["The", "press", "came", "to", "Yoyogi"]
    clock = SimpleNamespace(segs=[(0, 4), (4, 9)],
                            seg_words=lambda i: [dict(w=w, t0=k + (4 if i else 0)) for k, w in enumerate(words1 if i else words0)])
    sc = dict(segments=[dict(say=" ".join(words0), see=[dict(thing="Morita", word_i=0)]),
                        dict(say=" ".join(words1), see=[dict(thing="press preview", word_i=0)])])
    v = dict(fits_line=True, exact_thing=True, time_ok=True, version_ok=True, contradicts=False, grade=5)
    table = {"morita.jpg": {0: {0: dict(v, phrases={0: v})}}, "factory.jpg": {0: {0: dict(v, grade=4, phrases={0: v})}}}
    sp = reel.Supply({"Morita": [dict(path="morita.jpg"), dict(path="factory.jpg")]}, {}, fit=fit.fits(table))
    sp.verdicts = table
    rows = reel.cut_fit(sc, clock, sp, 270, [])
    assert "designed" not in [r[2] for r in rows]
    line1 = [r for r in rows if r[4].get("pick_line") == 1]
    assert line1 and line1[0][4]["path"] in ("morita.jpg", "factory.jpg")


def test_a_photograph_is_reused_at_most_twice_and_the_least_seen_first():
    words = "one two three four five six".split()
    sc = dict(segments=[dict(say=" ".join(words), see=[dict(thing="a", word_i=k) for k in range(6)])])
    v = dict(fits_line=True, exact_thing=True, time_ok=True, version_ok=True, contradicts=False, grade=5)
    no = dict(v, fits_line=False, exact_thing=False)
    table = {"p.jpg": {0: {0: dict(v, phrases={0: v, **{k: no for k in range(1, 6)}})}}}
    sp = reel.Supply({"a": [dict(path="p.jpg")]}, {}, fit=fit.fits(table))
    sp.verdicts = table
    rows = reel.cut_fit(sc, _clock(words), sp, 180, [])
    shown = [r for r in rows if r[2] == "photo"]
    assert len(shown) <= reel.PHOTO_SHOWN_MAX
    assert all(r[1] - r[0] <= max(reel.HOLD_MAX_S * reel.FPS, 30) for r in shown)


def test_a_held_clip_runs_on_at_its_own_speed_or_is_not_held():
    room = dict(src=[10.0, 11.5], take=[9.0, 20.0], seconds=30.0)
    tight = dict(src=[10.0, 11.5], take=[9.0, 12.0], seconds=30.0)
    assert reel.clip_runs_on(room, 5.0) and not reel.clip_runs_on(tight, 5.0)
    assert not reel.clip_runs_on(dict(src=[10.0, 11.5], take=[9.0, 40.0], seconds=12.0), 5.0)   # never past the file's end

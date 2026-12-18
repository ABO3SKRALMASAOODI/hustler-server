"""EDIT-CORE gate W4 (8 Dec 2026) defects, at their sources.

p5590: "Turn this into a punchy 9:16 short" typed under the automatic 11 s first cut was read as the
57.7 s upload (the ledger's kind film said a short is always made from the full upload), and the film
ended on the source's black tail under speech. p5756: a gameplay edit asked to remove boring moments
with zooms at important moments got 3 zooms (the ledger's invented "at least 3") and one coarse cut
(the keep-the-performance guidance went into every note)."""
import json
import os
import subprocess
from types import SimpleNamespace as NS

import pytest

import agent_tools
import black_cover
from score import asks


def _ask(kind="edit", **kw):
    a = {"said": "x", "want": "y", "kind": kind, "items": [], "how": "look", "where": "whole film", "pass": "z"}
    a.update(kw)
    return a


# ------------------------------------------------------------------ p5590: "this" is the film on screen

def test_source_need_is_decided_before_start_and_no_text_ties_a_short_to_the_upload():
    props = list(asks.LEDGER_SCHEMA["properties"])
    assert props.index("source_need") < props.index("start")
    req = asks.LEDGER_SCHEMA["required"]
    assert req.index("source_need") < req.index("start")
    need = asks.LEDGER_SCHEMA["properties"]["source_need"]["description"]
    assert "punchier cut, a short, vertical" in need and "none" in need
    assert "never on an automatic first cut" not in asks.LEDGER_SYSTEM
    assert "kind says what the work is, not which film it starts from" in asks.LEDGER_SYSTEM
    assert "the customer watched that film before typing" in asks.LEDGER_SYSTEM


def test_a_start_from_the_upload_needs_a_named_source_need():
    edl = {"keep": [[0.0, 11.0]]}
    assert asks.settle({"start": "upload", "source_need": "none", "asks": [_ask("film")]}, edl)["start"] == "current"
    assert asks.settle({"start": "upload", "source_need": "omitted_footage", "asks": [_ask("film")]}, edl)["start"] == "upload"
    assert asks.settle({"start": "current", "source_need": "start_over", "asks": [_ask("film")]}, edl)["start"] == "current"


@pytest.mark.parametrize("origin,expect", [
    ({"made_by": "automatic_first_cut", "customer_requests_since": 0}, "watched the current film"),
    ({"made_by": "automatic_first_cut", "customer_requests_since": 0,
      "request_written_before_first_cut": True}, "before the first cut existed"),
    (None, "editing the current film"),
])
def test_the_ledger_is_told_what_the_customer_was_looking_at(monkeypatch, origin, expect):
    seen = {}

    def fake(ctx, name, schema, system, content, max_tokens=4000, **kw):
        seen["content"] = content
        return {"lang": "en", "start": "current", "source_need": "none",
                "asks": [_ask("film", said="Turn this into a punchy 9:16 short")]}, {}
    monkeypatch.setattr(asks, "_call", fake)
    monkeypatch.setattr(asks, "asset_names", lambda ctx, edl: {})
    ctx = NS(index={"video": {"duration": 57.7, "width": 1920, "height": 1080}}, duration=57.7,
             request_edit_origin=origin)
    led = asks.build(ctx, "Turn this into a punchy 9:16 short with big kinetic captions", [],
                     {"keep": [[3.0, 8.0], [20.0, 26.0]], "frame": {"ratio": "9:16"}})
    assert expect in seen["content"]
    assert "The current film is 11.0 s of the 57.7 s upload, frame 9:16." in seen["content"]
    assert led["start"] == "current"


# ------------------------------------------------------------------ p5756: no invented floors, cut guidance

def test_a_pass_names_no_count_the_customer_did_not_give():
    assert "A count or minimum appears in pass only when the customer gave one" in asks.LEDGER_SYSTEM
    item = asks.LEDGER_SCHEMA["properties"]["asks"]["items"]["properties"]["pass"]["description"]
    assert "only when the customer gave it" in item


def test_open_zoom_and_sound_asks_are_named_with_their_tools_not_told_to_recut():
    # p5756 (gate R2): open zoom and sound asks got the "cut again" note; the editor re-ran
    # keep_segments and stopped with neither added.
    led = {"asks": [_ask("film", id="a1", cut="new", said="Elimina los momentos aburridos"),
                    _ask("edit", id="a3", said="añade zooms en momentos importantes", write_tool="add_zoom"),
                    _ask("edit", id="a4", said="efectos de sonido divertidos", write_tool="add_sfx")]}
    verdict = {"asks": [{"id": "a1", "state": "done", "seen": "dull stretches cut"},
                        {"id": "a3", "state": "not_done", "seen": "no zoom"},
                        {"id": "a4", "state": "not_done", "seen": "no sound effect"}]}
    note = asks.repair_note(led, verdict)
    assert "Build it with add_zoom." in note and "Build it with add_sfx." in note
    assert "cutting again on the current version" not in note


def test_a_new_cut_is_told_to_cut_and_only_a_kept_upload_hears_keep_the_performance():
    cut = {"asks": [_ask("film", id="a1", cut="new", said="Elimina los momentos aburridos"),
                    _ask("edit", id="a2", said="añade zooms en momentos importantes", write_tool="add_zoom")]}
    kept = {"asks": [_ask("film", id="a1", cut="keep", said="keep my whole talk, add pictures", length="upload")]}
    assert not asks.preserves_upload(cut) and asks.preserves_upload(kept)
    note = asks.editor_note(cut)
    assert "Rhythm can come from camera, cutaways and sound while all the source plays" not in note
    assert "the cut itself does that work" in note and "as many as those moments call for" in note
    assert "Rhythm can come from camera, cutaways and sound while all the source plays" in asks.editor_note(kept)
    verdict = {"asks": [{"id": "a1", "state": "partly", "seen": "slow walking at 8:54"}]}
    repair = asks.repair_note(cut, verdict)
    assert "cutting again on the current version" in repair
    assert "A source-length ask keeps the upload's own performance" not in repair
    repair = asks.repair_note(kept, verdict)
    assert "A source-length ask keeps the upload's own performance" in repair
    assert "cutting again" not in repair


# ------------------------------------------------------------------ p5590: black source picture in the cut

@pytest.fixture(scope="module")
def black_tail_source(tmp_path_factory):
    """6 s of picture, 3 s of black, 2 s of picture: 11 s at 25 fps (a source with a black stretch)."""
    out = str(tmp_path_factory.mktemp("blk") / "src.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=6",
                    "-f", "lavfi", "-i", "color=c=black:size=320x180:rate=25:duration=3",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=2",
                    "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]",
                    "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", out], check=True)
    return out


def test_black_source_picture_is_measured_on_the_pixels(black_tail_source):
    samples = black_cover.measure(black_tail_source, 11.0)
    assert len(samples) >= 40
    runs = black_cover.black_runs(samples, 11.0)
    assert len(runs) == 1
    run = runs[0]
    assert abs(run["start"] - 6.0) <= 0.2 and abs(run["end"] - 9.0) <= 0.2
    assert 5.0 <= run["hold"] < 6.0
    # a fade-length dip is left alone
    assert black_cover.black_runs([(0, .5), (.25, .01), (.5, .5)], 1.0) == []


RUN = [{"start": 54.75, "end": 57.72, "hold": 54.5}]
WORDS = [{"w": "my", "t0": 55.1, "t1": 55.3}, {"w": "flaps", "t0": 55.3, "t1": 55.7},
         {"w": "large", "t0": 56.6, "t1": 57.1}]


def test_black_under_speech_is_held_and_silent_black_is_trimmed():
    edl = {"keep": [[0.0, 28.66], [54.79, 57.72]]}           # p5590 v20's keep
    acts = black_cover.plan(edl, RUN, WORDS, [])
    assert [a["do"] for a in acts] == ["hold"]
    assert acts[0]["hold"] == 54.5 and acts[0]["words"] == 3
    (o0, o1), = acts[0]["out"]
    assert abs(o0 - 28.66) < 1e-3 and abs(o1 - 31.59) < 1e-3
    # no words and silent source sound: the black is cut
    acts = black_cover.plan(edl, RUN, [], [[54.0, 57.72]])
    assert [a["do"] for a in acts] == ["trim"] and acts[0]["src"] == [54.79, 57.72]
    # no words but the source still sounds (a song's ending, p5717): the source's own, left as it is
    assert black_cover.plan(edl, RUN, [], []) == []
    # already under a full-frame picture, or not in the cut: nothing to do
    covered = dict(edl, overlays=[{"id": "ov1", "fit": "cover", "start": 28.66, "duration_s": 2.93}])
    assert black_cover.plan(covered, RUN, WORDS, []) == []
    assert black_cover.plan({"keep": [[0.0, 28.66]]}, RUN, WORDS, []) == []


@pytest.fixture(scope="module")
def credit_source(tmp_path_factory):
    """p5717's ending: picture, then 3 s of a small dim credit on black, 3 s of true black, picture."""
    font = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "motion", "fonts", "Inter-Variable.ttf")
    out = str(tmp_path_factory.mktemp("credit") / "src.mp4")
    card = (f"drawtext=fontfile='{font}':text='SLIM MOSES':fontsize=18:fontcolor=0x8c8c8c:"
            "x=(w-text_w)/2:y=(h-text_h)/2")
    proc = subprocess.run(["ffmpeg", "-v", "error", "-y",
                           "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=6",
                           "-f", "lavfi", "-i", "color=c=black:size=640x360:rate=25:duration=3",
                           "-f", "lavfi", "-i", "color=c=black:size=640x360:rate=25:duration=3",
                           "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=2",
                           "-filter_complex", f"[1:v]{card}[c];[0:v][c][2:v][3:v]concat=n=4:v=1:a=0[v]",
                           "-map", "[v]", "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", out],
                          capture_output=True)
    if proc.returncode:
        pytest.skip("this ffmpeg cannot draw text: " + proc.stderr.decode()[-200:])
    return out


def test_a_credit_on_black_is_the_sources_own_and_only_true_black_is_a_run(credit_source):
    samples = black_cover.measure(credit_source, 14.0)
    card = [s for s in samples if 6.3 <= s[0] <= 8.7]
    black = [s for s in samples if 9.3 <= s[0] <= 11.7]
    assert card and black
    # both are dark by the 2% rule; the credit lights a little of the frame in sharp edges
    assert all(s[1] < black_cover.BLACK_SHARE for s in card + black)
    assert not any(black_cover.blank(s) for s in card) and all(black_cover.blank(s) for s in black)
    runs = black_cover.black_runs(samples, 14.0)
    assert len(runs) == 1
    assert abs(runs[0]["start"] - 9.0) <= 0.2 and abs(runs[0]["end"] - 12.0) <= 0.2


def test_a_camera_move_under_a_held_frame_goes_on_the_held_frame():
    edl = {"keep": [[0.0, 28.66], [54.79, 57.72]],
           "overlays": [{"id": "ov1", "kind": "image", "fit": "cover", "start": 28.66, "duration_s": 2.93,
                         "asset_key": "generated/1/freeze-x.png"}],
           "effects": {"zooms": [{"id": "zm1", "mode": "push_in", "start": 29.0, "end": 31.59,
                                  "strength": 0.08, "cx": None, "cy": None}]}}
    (mv,) = black_cover.held_moves(edl, RUN, crop=[0.2, 0.0, 0.5, 1.0])
    assert mv["id"] == "ov1" and mv["path"] == "push_in" and mv["amount"] == 0.08
    assert abs(mv["focus_x"] - 0.35) < 1e-3 and abs(mv["focus_y"] - 0.5) < 1e-3
    # no zoom there, or the still is not over black: nothing to move
    assert black_cover.held_moves(dict(edl, effects={}), RUN) == []
    assert black_cover.held_moves(dict(edl, overlays=[dict(edl["overlays"][0], start=5.0)]), RUN) == []
    # once moving (a still_motion item) the black counts as covered: no second hold
    moving = {"keep": edl["keep"], "motion": [{"id": "ov1", "template": "still_motion",
                                               "start": 28.66, "end": 31.59}]}
    assert black_cover.plan(moving, RUN, WORDS, []) == []


def test_the_held_frame_sits_where_the_crop_showed_the_picture():
    edl = {"frame": {"mode": "crop", "ratio": "9:16", "focus_x": 0.52, "focus_y": 0.54}}
    left, top, right, bottom = black_cover.crop_for_frame(edl, {"width": 1920, "height": 1080})
    assert top == 0.0 and bottom == 1.0
    assert abs((right - left) - 0.3164) < 1e-3 and abs((left + right) / 2 - 0.52) < 1e-3
    assert black_cover.crop_for_frame({"frame": {"ratio": "source"}}, {"width": 1920, "height": 1080}) is None
    assert black_cover.crop_for_frame({}, {"width": 1920, "height": 1080}) is None


def _ctx(src, edl, tmp_path):
    state = {"edl": edl, "v": 20}
    return NS(has_main_video=True, proxy_path=lambda: src, duration=11.0, workdir=str(tmp_path),
              index={"words": [{"w": "large", "t0": 7.0, "t1": 7.5}], "silences": [],
                     "video": {"width": 320, "height": 180}},
              latest_edl=lambda: {"version": state["v"], "json": state["edl"]}, state=state)


def test_repair_holds_the_last_lit_frame_over_black_under_speech_once(monkeypatch, tmp_path, black_tail_source):
    ctx = _ctx(black_tail_source, {"keep": [[0.0, 11.0]], "frame": {"mode": "crop", "ratio": "9:16"}}, tmp_path)
    grabbed, placed = [], []
    monkeypatch.setattr(agent_tools, "_freeze_frame_asset",
                        lambda c, t, *a: (grabbed.append(t), ("generated/1/freeze.png", None))[1])

    def overlay(c, key, start, duration_s=None, **kw):
        placed.append((key, start, duration_s, kw))
        c.state["edl"] = dict(c.state["edl"], overlays=[{"id": "ov1", "fit": kw.get("fit"), "start": start,
                                                         "duration_s": duration_s}])
        c.state["v"] += 1
        return f"EDL v{c.state['v'] - 1} -> v{c.state['v']}: overlay"
    monkeypatch.setattr(agent_tools, "add_overlay", overlay)
    monkeypatch.setattr(agent_tools, "cut_range", lambda *a, **k: pytest.fail("speech under the black was cut"))
    note = black_cover.repair(ctx)
    assert len(placed) == 1 and 5.0 <= grabbed[0] < 6.0
    key, start, dur, kw = placed[0]
    assert abs(start - 6.0) <= 0.2 and abs(start + dur - 9.0) <= 0.2
    assert kw["fit"] == "cover" and kw["source_crop"] is not None
    assert note.startswith("BLACK PICTURE REPAIRED") and "1 spoken word" in note
    # the next render finds the black covered and writes nothing
    assert black_cover.repair(ctx) == "" and len(placed) == 1
    assert any(name.startswith("black_runs_") for name in os.listdir(tmp_path))


def test_repair_cuts_silent_black(monkeypatch, tmp_path, black_tail_source):
    ctx = _ctx(black_tail_source, {"keep": [[0.0, 11.0]]}, tmp_path)
    ctx.index.update(words=[], silences=[[5.8, 9.3]])
    cuts = []

    def cut(c, s, e, snap_to_words=None):
        cuts.append((s, e, snap_to_words))
        c.state["edl"] = {"keep": [[0.0, s], [e, 11.0]]}
        return "EDL v20 -> v21: cut"
    monkeypatch.setattr(agent_tools, "cut_range", cut)
    monkeypatch.setattr(agent_tools, "add_overlay", lambda *a, **k: pytest.fail("silent black was covered"))
    note = black_cover.repair(ctx)
    assert len(cuts) == 1 and abs(cuts[0][0] - 6.0) <= 0.2 and abs(cuts[0][1] - 9.0) <= 0.2
    assert cuts[0][2] is False and "silent black source picture" in note


def test_every_render_passes_through_the_repair(monkeypatch):
    import black_cover as bc
    monkeypatch.setattr(bc, "repair", lambda ctx: "BLACK PICTURE REPAIRED before this render: x.\n")
    monkeypatch.setattr(agent_tools, "_render_preview", lambda ctx, **kw: "Preview v21 rendered: 31.5s")
    assert agent_tools.render_preview(NS()) == ("BLACK PICTURE REPAIRED before this render: x.\n"
                                                "Preview v21 rendered: 31.5s")
    monkeypatch.setattr(bc, "repair", lambda ctx: pytest.fail("a stored report read repaired"))
    assert agent_tools.render_preview(NS(), report=True) == "Preview v21 rendered: 31.5s"

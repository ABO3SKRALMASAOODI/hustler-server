"""p6846 (#1100, 16 Dec 2026): an 8.3 s 4:3 logo animation was cropped to 9:16 through its own logo
("DUCATION", the tagline cut on both sides, the emblem out of frame) by both cuts. The layout read had only
the index's text evidence ("most frames have no description", no image sent) and said no designed layout;
the logo, shown for the last 1.8 s, was under perception's 30% floor; the reply said "9 shots" and "sound on
its key moments" of a film that measures 2 shots."""
import json
import subprocess

import pytest

import source_typography as st
from score import compiler, film


def _thin_index():
    rows = [{"evidence_id": f"ve_{i}", "representative_t": i * 1.0, "visible_text": None,
             "semantic_description": None} for i in range(6)]
    rows[2]["visible_text"] = "20"
    return {"visual_storyboard": {"evidence": rows}, "video": {"duration": 8.3}}


def test_thin_text_evidence_is_read_on_the_frames(tmp_path):
    clip = tmp_path / "logo.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=640x480:r=25:d=8.3", "-c:v", "libx264", "-preset", "ultrafast",
                    str(clip)], check=True)
    seen = {}

    def ask(prompt, paths, **kw):
        seen["n"] = len(paths)
        last = len(paths) - 1
        return json.dumps({"finished_piece": True, "designed_layout": True, "reason": "a logo reveal",
                           "marks": [{"frame": f"F{last}", "what": "wordmark", "box": [0.08, 0.55, 0.92, 0.68]},
                                     {"frame": f"F{last - 1}", "what": "wordmark", "box": [0.1, 0.56, 0.9, 0.67]},
                                     {"frame": f"F{last}", "what": "emblem", "box": [0.4, 0.2, 0.6, 0.5]}]})

    idx = _thin_index()
    assert st.thin(idx)
    out = st.with_frames(idx, {"caption_track": "unknown", "designed_layout": False}, str(clip), 8.3,
                         [{"start": 0, "end": 4.5}, {"start": 4.5, "end": 8.3}], str(tmp_path), ask)
    assert seen["n"] >= 8
    assert out["finished_piece"] and out["designed_layout"] and out["read"] == "frames"
    assert out["caption_track"] == "unknown"
    word = [m for m in out["marks"] if m["what"] == "wordmark"]
    assert len(word) == 1 and word[0]["t"][1] >= 8.0 and word[0]["box"][0] <= 0.08


def test_rich_text_evidence_is_not_read_again():
    idx = _thin_index()
    for r in idx["visual_storyboard"]["evidence"]:
        r["semantic_description"] = "a person talking"
    idx["words"] = [{"w": "palavra", "t0": i * 0.3, "t1": i * 0.3 + 0.25} for i in range(28)]
    assert not st.thin(idx) and not st.unspoken_short(idx, 8.3)
    called = []
    out = st.with_frames(idx, {"designed_layout": False}, "x.mp4", 8.3, [], "/tmp",
                         lambda *a, **k: called.append(1))
    assert out == {"designed_layout": False} and not called


def test_no_model_answer_is_no_verdict(tmp_path):
    clip = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=320x240:r=25:d=3", "-c:v", "libx264", "-preset", "ultrafast",
                    str(clip)], check=True)
    out = st.with_frames(_thin_index(), {"designed_layout": False}, str(clip), 3.0, [], str(tmp_path),
                         lambda *a, **k: None)
    assert out == {"designed_layout": False}


def test_a_late_logo_reaches_the_marks_every_crop_holds_whole():
    per = {"text": []}
    typ = {"marks": [{"what": "wordmark", "box": [0.08, 0.55, 0.92, 0.68], "t": [6.4, 8.3]}]}
    per = film.designed_marks_into(per, typ)
    assert per["text"][0]["t"] == [6.4, 8.3]

    class C:
        perc = per
        faces = []
    marks = compiler.main_marks(C(), 6.5, 8.0, aspect=0.75)
    target = (9 / 16) * (480 / 640)           # a 9:16 frame over a 4:3 source, in source fractions
    crop = [0.5 - target / 2, 0.0, 0.5 + target / 2, 1.0]
    held = compiler.hold_whole(crop, marks, target)
    assert held[0] <= 0.08 and held[2] >= 0.92     # the wordmark whole: wider than the source -> fitted whole


def test_the_reply_counts_the_shots_a_viewer_sees():
    items = [{"k": "shot", "f": [0, 40], "pic": "main", "src": [0.0, 1.333]},
             {"k": "shot", "f": [40, 80], "pic": "main", "src": [1.333, 2.667]},      # a re-crop, same take
             {"k": "shot", "f": [80, 135], "pic": "main", "src": [2.667, 4.5]},
             {"k": "shot", "f": [135, 224], "pic": "main", "src": [4.9, 7.86]}]       # the jump: a new shot
    assert film.picture_changes({"items": items, "fps": 30}) == 2
    assert film.picture_changes({"items": items[:3], "fps": 30}) == 1


def test_a_short_wordless_upload_is_read_on_its_frames_even_when_described():
    idx = _thin_index()
    for r in idx["visual_storyboard"]["evidence"]:
        r["semantic_description"] = "a fan edit of a match"
    assert not st.thin(idx)
    assert st.unspoken_short(idx, 25.0)
    assert not st.unspoken_short(idx, 300.0)

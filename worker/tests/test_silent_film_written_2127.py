"""#2127: two first films were refused at the write and their customers got the plain cut. p6744's beats were all
silent, so the edit held no stretch of the upload; p6439's words ended 0.03 s before its picture clock, so the
closing shot's camera was 0.17 s long. And #3717: the reply counted the timeline's pieces, not the shots seen."""
import json
import os
import shutil
import subprocess
import types

import numpy as np
import pytest

import schemas
from score import compiler, film, lower, taste
from tests.test_score_compiler import wordless_index

FILM = {"k": "film", "v": 1, "fps": 30, "frame": "9:16", "spine": "main", "band": "P2", "seed": 7}


def lowered(tmp_path, beats, seconds=12.63):
    idx = wordless_index(seconds)
    idx["shots"] = [{"id": 1, "start": 0.0, "end": 4.0}, {"id": 2, "start": 4.0, "end": seconds}]
    comp = compiler.compile_score("\n".join(json.dumps(x) for x in [FILM] + beats) + "\n", index=idx)
    return comp, *lower.lower(comp.l1, str(tmp_path))


def test_a_film_of_silent_beats_is_written_on_its_own_take_and_stays_silent(tmp_path):
    comp, edl, _l, rep = lowered(tmp_path, [
        {"k": "b", "id": "b01", "f": 60, "job": "j", "cut": "hold", "pic": "main@2"},
        {"k": "b", "id": "b02", "f": 90, "job": "j", "cut": "hold", "pic": "main@5"}])
    assert not comp.l1["spine"]                                  # p6744's shape: nothing of the upload underneath
    model = schemas.validate_edl(edl, 12.63)
    (a, b), = [tuple(k) for k in model.keep]
    assert a == pytest.approx(5.0) and rep["silent_take"].startswith("b02")
    assert [(v.start, v.end, v.gain_db) for v in model.volume] == [(0.0, 12.63, -60.0)]
    total = b - a + sum(i.duration_s for i in model.inserts)
    assert total == pytest.approx(comp.l1["dur_f"] / 30, abs=0.02)
    # the other shot still covers its own time: the black under it is never seen
    gap, = model.inserts
    over = next(o for o in model.overlays if o.id == "ov.b01.s0")
    assert over.start == 0 and over.duration_s >= gap.duration_s - 0.011


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on PATH")
def test_the_rendered_silent_film_lets_no_sound_through(tmp_path):
    import renderer
    src, out = str(tmp_path / "source.mp4"), str(tmp_path / "out.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=180x320:r=30:d=12.63", "-f", "lavfi", "-i", "sine=f=440:d=12.63",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", src], check=True)
    _c, edl, locals_, _rep = lowered(tmp_path, [
        {"k": "b", "id": "b01", "f": 60, "job": "j", "cut": "hold", "pic": "main@2"},
        {"k": "b", "id": "b02", "f": 90, "job": "j", "cut": "hold", "pic": "main@5"}])
    index = {"video": {"fps": 30.0, "width": 180, "height": 320, "duration": 12.63, "has_audio": True}, "words": [], "sentences": [], "shots": []}
    files = {k: v if os.path.isabs(v) else str(tmp_path / v) for k, v in locals_.items()}
    renderer.render_edl(schemas.validate_edl(edl, 12.63).model_dump(), index, src, out, str(tmp_path), True, asset_locals=dict(files, main=src))
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", out, "-ac", "1", "-ar", "8000", "-f", "f32le", "-"], capture_output=True, check=True).stdout
    assert float(np.abs(np.frombuffer(pcm, np.float32)).max()) < 0.02      # a 21 ms burst at full level came through at the cut


def test_a_film_of_pictures_alone_is_written_too(tmp_path):
    comp, edl, _l, _rep = lowered(tmp_path, [{"k": "b", "id": "b01", "f": 60, "job": "j", "cut": "hold", "pic": {"plate": "#C2080D"}}])
    model = schemas.validate_edl(edl, 12.63)
    assert model.keep and model.volume and model.overlays[0].duration_s == pytest.approx(2.0)


def test_a_film_with_sound_under_it_is_lowered_as_before(tmp_path):
    _c, edl, _l, rep = lowered(tmp_path, [{"k": "b", "id": "b01", "at": "0.5..3", "job": "j", "cut": "hold", "pic": "main"}])
    assert "volume" not in edl and "silent_take" not in rep and edl["keep"]


def test_a_closing_camera_cut_short_by_the_words_joins_the_shot_before_it():
    l1 = {"fps": 30, "spine": [{"f": [0, 205], "src": [0.0, 6.8], "at_s": 0.0}]}
    shots = [{"id": "a", "pic": "main", "f": [0, 199], "src": [0.0, 6.6333]},
             {"id": "b", "pic": "main", "f": [199, 205], "src": [6.6333, 6.8]}]
    runs = lower.shot_runs(shots, 6)
    assert [r[1:3] for r in runs] == [(0, 199), (199, 205)]
    (it, a, b, n), = lower.whole_tail(l1, runs, 6.8, 30.0)       # 6.63-6.80 is the span p6439 was refused for
    assert (it["id"], a, b, n) == ("a", 0, 205, 2)
    assert lower.whole_tail(l1, runs, 6.83, 30.0) == runs        # long enough: left alone


def test_the_reply_counts_the_shots_a_viewer_sees():
    shot = lambda a, z, s0, pic="main": {"f": [a, z], "pic": pic, "src": [s0, s0 + (z - a) / 30]}  # noqa: E731
    # p6954: an opening from later in the take, one continuous run in four pieces, then a jump ahead
    seen = [shot(0, 19, 3.1), shot(19, 46, 0.1), shot(46, 70, 1.0), shot(70, 90, 1.8), shot(90, 113, 2.4667), shot(113, 187, 3.8)]
    ctx = types.SimpleNamespace(fps=30, shots=seen, kshots={1: (0.0, 6.33)})
    assert taste.shots_seen(ctx) == 3
    ctx.kshots = {1: (0.0, 1.5), 2: (1.5, 6.33)}                 # the upload's own cut inside a piece is seen too
    assert taste.shots_seen(ctx) == 4
    ctx.kshots = {1: (0.0, 1.0), 2: (1.0, 6.33)}                 # and one that falls between two pieces
    assert taste.shots_seen(ctx) == 4
    assert film._applied({}, {"items": []}, None, {"shots_seen": 3}) == ["3 shots"]
    assert film._applied({}, {"items": []}, None, {"shots_seen": 1}) == ["a directed cut"]

"""Flaws in the delivered Marketing batch of 9-10 Dec 2026, fixed at their source.

1. Music: a showcase's plan carries no caption, so the music reader saw no line, no mood, and every film got a funk
   loop. The workflow now hands its spoken lines (l1["lines"]) and music_film reads them like any film's.
2. Film 05: white caption words over a bright sky, nearly illegible; two stills held ~3 s each with no move.
"""
import os
import subprocess
import sys

from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import camera  # noqa: E402
import captions as caplib  # noqa: E402
import music_film  # noqa: E402
import renderer  # noqa: E402
from schemas import default_edl, validate_edl  # noqa: E402
from timeline import Timeline  # noqa: E402


# ---------------------------------------------------------------- 1. music reads the showcase's own words

def test_a_plan_without_captions_reads_the_lines_its_workflow_hands():
    l1 = dict(fps=30, items=[dict(k="shot", f=[0, 300], pic="dv_ex")], spine=[],
              lines=[[0.1, "Keep up this exercise, you'll reach a point"], [6.4, "where light cannot escape."]])
    assert music_film.lines_of(l1, None) == [(0.1, "Keep up this exercise, you'll reach a point"),
                                             (6.4, "where light cannot escape.")]


def test_the_story_reader_gets_the_showcase_lines(monkeypatch):
    seen = []

    def call(system, prompt, schema):
        seen.append(prompt)
        return {"turn_s": None, "payoff_s": 6.4, "close_s": None, "mood": "driven, rising", "tone": "wonder", "arc": {}}
    l1 = dict(fps=30, items=[], spine=[], lines=[[6.4, "where light cannot escape."]])
    got = music_film.story_marks(music_film.lines_of(l1), 30.0, call, brief="for video editors")
    assert got and got["mood"] == "driven, rising" and "light cannot escape" in seen[0]


# ---------------------------------------------------------------- 2a. captions readable on any picture

def _ass(tmp_path, colour="#FFFFFF"):
    style = {"font_size": 64, "color": colour, "position": "bottom"}
    events = [{"start": 6.0, "end": 7.2, "text": "Oak trees worms"},
              {"start": 9.0, "end": 10.0, "text": "the xenomorph"}]
    path = str(tmp_path / "captions.ass")
    caplib.write_ass(events, path, style, (1080, 1920))
    return path


def test_white_caption_over_a_bright_sky_gets_a_soft_dark_scrim_only_there(tmp_path):
    path = _ass(tmp_path)
    before = open(path, encoding="utf-8").read()
    cols, rows = 18, 32
    sky, studio = [235.0] * (cols * rows), [40.0] * (cols * rows)

    def measure(times):          # the oak photo under the first caption, a dark studio under the second
        return [sky if t < 8.0 else studio for t in times]
    firmed = caplib.firm_contrast(path, measure, (1080, 1920), cols)
    after = open(path, encoding="utf-8").read()
    assert len(firmed) == 1 and firmed[0]["t"] == 6.0 and firmed[0]["ratio"] < caplib.CAPTION_MIN_CONTRAST
    oak = next(ln for ln in after.splitlines() if "Oak trees worms" in ln)
    xeno = next(ln for ln in after.splitlines() if "the xenomorph" in ln)
    assert r"\3c&H000000&" in oak and r"\blur" in oak and r"\bord" in oak       # a soft glyph scrim on that caption
    assert xeno == next(ln for ln in before.splitlines() if "the xenomorph" in ln)   # untouched where it reads
    assert len(after.splitlines()) == len(before.splitlines())                   # never a caption dropped or added


def test_a_caption_that_already_reads_is_left_as_built(tmp_path):
    path = _ass(tmp_path)
    before = open(path, encoding="utf-8").read()
    assert caplib.firm_contrast(path, lambda ts: [[30.0] * (18 * 32) for _ in ts], (1080, 1920), 18) == []
    assert open(path, encoding="utf-8").read() == before


def test_the_caption_box_sits_where_libass_draws_it():
    st = {"Fontsize": "64", "Alignment": "2", "MarginV": "300", "MarginL": "60", "MarginR": "60"}
    x0, y0, x1, y1 = caplib.caption_box("Oak trees worms", st, (1080, 1920))
    assert y1 == 1620 and 1540 < y0 < 1560 and x0 > 0 and x1 < 1080 and abs((x0 + x1) / 2 - 540) < 1
    x0, y0, x1, y1 = caplib.caption_box(r"{\an5\pos(540,960)}Oak", st, (1080, 1920))
    assert y0 < 960 < y1


# ---------------------------------------------------------------- 2b. a still held over 2 s moves

def _cover_frames(tmp_path, dur):
    W, H = 180, 320
    img = Image.new("RGB", (360, 640), (30, 60, 90))
    d = ImageDraw.Draw(img)
    for k in range(0, 360, 24):
        d.line([(k, 0), (k, 640)], fill=(240, 240, 240), width=3)
    for k in range(0, 640, 24):
        d.line([(0, k), (360, k)], fill=(240, 200, 40), width=3)
    png = str(tmp_path / "xenomorph.png")
    img.save(png)
    edl = default_edl(dur)
    edl["overlays"] = [dict(id="xeno", asset_key="xeno.png", kind="image", start=0.0, duration_s=dur, fit="cover")]
    edl = validate_edl(edl, dur).model_dump()
    graph = renderer.build_filtergraph(
        edl, dur, False, Timeline(edl["keep"]), None, [], {"words": [], "sentences": [], "silences": [], "shots": []},
        False, W=W, H=H, fps=30.0, frame_mode=None, src_w=W, src_h=H, silence_idx=1,
        overlay_inputs=[(2, edl["overlays"][0])])
    out = str(tmp_path / "still.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=blue:s={W}x{H}:d={dur}:r=30",
                    "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={dur}",
                    *renderer._overlay_input(edl["overlays"][0], png, 30.0)[0],
                    "-filter_complex", graph, "-map", "[vout]", "-map", "[aout]", "-t", f"{dur}",
                    "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p", "-c:a", "aac", out], check=True, timeout=60)
    frames = []
    for t in (0.2, dur - 0.2):
        p = str(tmp_path / f"f{t:.1f}.png")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t}", "-i", out, "-frames:v", "1", p], check=True, timeout=15)
        frames.append(Image.open(p).convert("L"))
    return frames, graph


def _diff(a, b):
    pa, pb = a.getdata(), b.getdata()
    return sum(abs(x - y) for x, y in zip(pa, pb)) / len(pa)


def test_a_photo_held_three_seconds_gets_a_slow_push(tmp_path):
    (a, b), graph = _cover_frames(tmp_path, 3.0)
    assert "perspective" in graph
    assert _diff(a, b) > 4.0                     # the picture moved across the hold


def test_a_short_photo_is_not_moved(tmp_path):
    (a, b), graph = _cover_frames(tmp_path, 1.5)
    assert "perspective" not in graph and _diff(a, b) < 1.0


def test_a_still_with_its_own_move_is_not_given_another():
    assert camera.still_holds(3.0) and not camera.still_holds(1.9)
    assert not camera.still_holds(3.0, motion="zoom_in") and not camera.still_holds(3.0, motif={"id": "m"})

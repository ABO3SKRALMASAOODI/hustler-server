"""#3242 (p6850, 17 Dec): after a grade the film measured mean luma 123 ->
107 while the editor told the customer 'brighter'; #3261 (p6859): black
level 61 -> 80 after 'natural colours'. Every rendered preview now measures
the film's light against the upload at the same moments, and the editor
reads it in the render result."""
import shutil
import subprocess
import time

import pytest

import render_qc

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def _clip(path, vf, w=320, h=180):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=size={w}x{h}:rate=25:duration=4", "-vf", vf,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                   check=True)


def _plan(W=320, H=180, covered=()):
    return {"src_of": lambda t: t, "program_s": 4.0, "W": W, "H": H,
            "src_wh": [320, 180], "others": list(covered), "cards": []}


@needs_ffmpeg
def test_a_darker_film_with_lifted_black_is_measured(tmp_path):
    src, film = tmp_path / "src.mp4", tmp_path / "film.mp4"
    _clip(src, "null")
    # darker body, greyer blacks: what an offset grade did on p6850/p6859
    _clip(film, "eq=brightness=0.06:contrast=0.7")
    light = render_qc.light_change(str(film), _plan(), str(src),
                                   time.monotonic() + 30)
    assert light and light["n"] >= 2, light
    line = render_qc.light_line(light)
    assert light["p1"][1] - light["p1"][0] >= render_qc.BLACK_STEP
    assert "hazier" in line and "LIGHT" in line


@needs_ffmpeg
def test_the_same_light_reads_the_same(tmp_path):
    src = tmp_path / "src.mp4"
    _clip(src, "null")
    light = render_qc.light_change(str(src), _plan(), str(src),
                                   time.monotonic() + 30)
    line = render_qc.light_line(light)
    assert "about the same light" in line and "held" in line


def test_covered_moments_are_not_read():
    plan = _plan(covered=[(0.0, 4.0)])
    assert render_qc.light_moments(plan) == []
    assert render_qc.light_line(None) == ""

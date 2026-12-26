"""#2733 (job 144230, p6669 v48): the black-frame check failed a preview that was
drawn right. The edit put a dark film in a small box on a black canvas, so 98% of
each frame's pixels were dark. A render is broken only when its picture is missing.
Job 140344 (27 Nov): a 0.08 s keep plus the end card failed its export the same way.
Real files through the real ffmpeg.
"""
import subprocess

import pytest

import media
import renderer

DARK = "color=0x0c0c10:s=640x360:r=24:d=6"
TEXT = "drawbox=x=220:y=140:w=200:h=60:color=0xb0b0b0:t=fill"


def make(path, src, vf=None):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *src,
                    *(["-vf", vf] if vf else []), "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return str(path)


@pytest.fixture(scope="module")
def film(tmp_path_factory):
    d = tmp_path_factory.mktemp("dark")
    src = make(d / "src.mp4", ["-f", "lavfi", "-i", DARK], TEXT)
    return d, src


@pytest.fixture(autouse=True)
def no_card(monkeypatch):
    monkeypatch.setattr(renderer, "outro_seconds", lambda *a, **k: 0.0)


def verify(out, src, variant="preview"):
    renderer._verify_render({"keep": [[0.0, 6.0]]}, out, 6.0, 2733, variant,
                            src_path=src, src_dur=6.0)


def test_a_small_picture_on_a_black_canvas_is_delivered(film):
    d, src = film
    out = make(d / "pad.mp4", ["-i", src],
               "scale=-2:90,pad=640:360:(ow-iw)/2:133:black")
    assert media.black_seconds(out, 6.0) > 5.0, "the customer's shape: dark"
    assert media.black_seconds(src, 6.0) == 0.0
    verify(out, src)


def test_a_dark_picture_is_delivered(film):
    d, src = film
    verify(make(d / "dim.mp4", ["-f", "lavfi", "-i", DARK]), src)


@pytest.mark.parametrize("variant", ["preview", "final"])
def test_a_render_with_no_picture_still_fails(film, variant):
    d, src = film
    out = make(d / f"blank-{variant}.mp4", [
        "-f", "lavfi", "-i", "color=black:s=640x360:r=24:d=6"])
    with pytest.raises(media.MediaError, match="black-frame check failed"):
        verify(out, src, variant)


def test_a_programme_of_two_frames_is_not_judged_on_its_share(film, monkeypatch):
    d, src = film
    monkeypatch.setattr(renderer, "outro_seconds", lambda *a, **k: 2.5)
    out = make(d / "tiny.mp4", [
        "-f", "lavfi", "-i", "color=black:s=640x360:r=24:d=2.58"])
    renderer._verify_render({"keep": [[0.0, 0.08]]}, out, 2.58, 140344, "final",
                            src_path=src, src_dur=6.0)

"""Ticket #2731: a pad_blur backdrop on a small frame (a picture-in-picture
inset at preview scale) got boxblur radius 20; on yuv420p the chroma plane of
a 60 px frame allows under 15, so ffmpeg refused the whole preview (exit 234,
"Invalid chroma_param radius value 20, must be >= 0 and < 15")."""
import shutil
import subprocess

import pytest

import renderer


def test_radius_keeps_20_on_full_frames_and_fits_small_ones():
    assert renderer.pad_blur_radius(1080, 1920) == 20
    assert renderer.pad_blur_radius(84, 84) == 20
    for w, h in [(60, 60), (61, 33), (40, 200), (8, 8), (2, 2)]:
        r = renderer.pad_blur_radius(w, h)
        # chroma plane of yuv420p: ceil(w/2) x ceil(h/2); boxblur needs r < min/2
        assert 1 <= r < min((w + 1) // 2, (h + 1) // 2) / 2 or r == 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on PATH")
@pytest.mark.parametrize("W,H", [(60, 60), (61, 34), (36, 64), (1080, 1920)])
def test_pad_blur_graph_renders_on_small_frames(W, H):
    parts = []
    renderer._normalize_video(parts, "0:v", "out", W, H, 30, "pad_blur", "t")
    graph = ";".join(parts)
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=s=320x240:d=0.3:r=30", "-filter_complex", graph,
         "-map", "[out]", "-f", "null", "-"],
        capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr[-800:]

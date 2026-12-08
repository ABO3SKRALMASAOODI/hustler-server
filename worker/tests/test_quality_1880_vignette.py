"""#1880 (p6634 frame 846.1 s, p6636): add_stylize vignette drew a hard black
oval with black corners on every landscape frame. Measured on flat grey."""
import shutil
import subprocess

import numpy as np
import pytest

import renderer

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def _measure(w, h, vf):
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"color=c=0x808080:s={w}x{h}:d=0.1", "-vf", vf + ",format=gray",
         "-frames:v", "1", "-f", "rawvideo", "-"],
        capture_output=True, check=True).stdout
    a = np.frombuffer(raw, np.uint8).reshape(h, w) / 128.0
    return a.mean(), a[:16, :16].mean(), a[h // 2, :16].mean()


@needs_ffmpeg
@pytest.mark.parametrize("w,h", [(1920, 1080), (1080, 1920), (1080, 1080),
                                 (3840, 2160)])
@pytest.mark.parametrize("i", [0.3, 0.35, 1.0])
def test_the_corners_never_go_black(w, h, i):
    mean, corner, _left = _measure(w, h, renderer.vignette_filter(i, w / h))
    assert corner >= 0.3, (w, h, i, corner)
    if i <= 0.35:
        assert mean >= 0.82 and corner >= 0.5, (w, h, i, mean, corner)

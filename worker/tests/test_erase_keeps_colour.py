"""p6833 #3137: an erase patch keeps the source's colour over the whole frame (15 Dec 2026)."""
import shutil
import subprocess

import numpy as np
import pytest


def _planes(path, t, w, h):
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
                                   "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"])
    b = np.frombuffer(raw, np.uint8)
    n = w * h
    return b[:n].mean(), b[n:n + n // 4].mean(), b[n + n // 4:].mean()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_patch_over_grey_footage_stays_grey(tmp_path):
    import inpaint
    src, out = tmp_path / "bw.mp4", tmp_path / "patch.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "gradients=s=640x360:r=30:d=3:c0=0x303030:c1=0xc0c0c0:type=linear,format=gray",
                    "-vf", "format=yuv420p", "-c:v", "libx264", "-crf", "16", "-colorspace", "bt709",
                    "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv", str(src)],
                   check=True)
    inpaint.build_patch(str(src), [{"x": .4, "y": .4, "w": .07, "h": .06, "fill": "box"}], (1.0, 2.0), str(out))
    y0, u0, v0 = _planes(src, 1.5, 640, 360)
    y1, u1, v1 = _planes(out, 0.5, 640, 360)
    assert abs(u1 - u0) < 0.3 and abs(v1 - v0) < 0.3, (u0, v0, u1, v1)   # was 128 -> 127: a green cast
    assert abs(y1 - y0) < 1.0, (y0, y1)                                   # was about -2

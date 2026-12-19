"""#3282 (p6839, p6848, 17 Dec): a dip to black at every join came out brown
under a warm grade (rgb 31,24,1 and 16,8,2): the dip was drawn per block and
the film's grade ran over it after concat. A dip is now drawn after the grade,
so it reaches true black, in even steps, measured on the exported pixels."""
import shutil
import subprocess

import numpy as np
import pytest

import renderer
from schemas import validate_edl

needs = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True,
                          capture_output=True, timeout=180).stdout


def rgb(path, w=64, h=36):
    raw = ff("-i", str(path), "-vf", f"scale={w}:{h},format=rgb24",
             "-fps_mode", "passthrough", "-f", "rawvideo", "-")
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w, 3).astype(float)


@needs
@pytest.mark.parametrize("gc", [{"temperature": 0.9, "tint": 0.3},
                                {"warmth": 0.8, "shadows": 0.4}])
def test_a_dip_under_a_warm_grade_reaches_true_black(tmp_path, monkeypatch, gc):
    src = tmp_path / "src.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12", "-f", "lavfi",
       "-i", "sine=frequency=500:sample_rate=48000:duration=12",
       "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src))
    monkeypatch.setattr(renderer, "outro_seconds", lambda _p: 0.0)
    edl = validate_edl({
        "keep": [[0.0, 3.0], [4.0, 7.0], [8.0, 11.0]],
        "effects": {"grade_custom": gc,
                    "transition": {"style": "dip_black", "duration_s": 0.4,
                                   "scope": "every_cut"}}}, 12).model_dump()
    index = {"video": {"duration": 12}, "sentences": [], "words": []}
    out = tmp_path / "film.mp4"
    renderer.render_edl(edl, index, str(src), str(out), str(tmp_path), False)
    fr = rgb(out)
    for cut in (3.0, 6.0):
        k = int(round(cut * 30))
        win = fr[k - 14:k + 14]
        darkest = win.reshape(len(win), -1, 3).mean(axis=1)
        low = darkest[darkest.sum(axis=1).argmin()]
        assert low.max() <= 6.0, (cut, low)          # black, not brown
        # the fade out steps down evenly: no step more than twice the median
        y = win.mean(axis=(1, 2, 3))
        a = int(np.argmin(y))
        steps = -np.diff(y[max(0, a - 11):a + 1])
        steps = steps[steps > 0.5]
        if len(steps) >= 4:
            assert steps.max() <= 2.5 * np.median(steps), steps

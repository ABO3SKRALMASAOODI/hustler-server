"""#3261 (p6859 "natural colours", 17 Dec: black level p1 61 -> 80) and
#2745 (q1208 p6665): exposure was an eq brightness offset that lifted black
with everything else. Exposure is light now: black and white stay where they
are in every grade_custom path that lifted them (exposure, shadows, a
flatter contrast) and in a flatter grade window. Taken alone from 1d0b7862f,
without its dissolve levelling (held 13 Dec)."""
import shutil
import subprocess

import pytest

import gradewin
import renderer

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def _grey(chain, value):
    hexv = f"{value:02x}" * 3
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"color=c=0x{hexv}:s=16x16", "-frames:v", "1", "-vf",
         f"format=yuv444p,{chain},format=rgb24", "-f", "rawvideo", "-"],
        capture_output=True, timeout=30).stdout
    return tuple(out[:3])


@needs_ffmpeg
@pytest.mark.parametrize("gc", [{"exposure": 0.4}, {"shadows": 0.6},
                                {"contrast": 0.85},
                                {"exposure": 0.3, "contrast": 0.92,
                                 "shadows": 0.16}])
def test_custom_grade_keeps_black_black(gc):
    chain = renderer.grade_custom_chain(gc)
    assert "brightness" not in chain
    assert max(_grey(chain, 0)) <= 3, (gc, _grey(chain, 0))


@needs_ffmpeg
def test_exposure_still_brightens_the_picture():
    chain = renderer.grade_custom_chain({"exposure": 0.4})
    assert _grey(chain, 100)[0] > 112


def test_a_flatter_window_keeps_its_ends():
    t = gradewin.y_table(contrast=0.85)
    assert t[16] == 16 and t[235] == 235
    assert t[200] < 200 and t[60] > 60          # still flatter in the body


def test_exposure_and_gain_add_as_stops():
    both = renderer.grade_custom_chain({"exposure": 0.3, "gain": 0.2})
    one = renderer.grade_custom_chain({"gain": 0.5})
    assert both == one


@needs_ffmpeg
def test_an_underexposed_picture_brightens_without_haze():
    # p6853: a near-black phone clip; a full stop of exposure must lift the
    # body clearly while black stays black
    chain = renderer.grade_custom_chain({"exposure": 1.0})
    assert _grey(chain, 30)[0] >= 45
    assert max(_grey(chain, 0)) <= 3

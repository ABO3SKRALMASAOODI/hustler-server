"""29 Dec 2026 (p6957 #3725, p6954 #3168): one take, one grade, fitted to the take.

The first cut publishes its pieces of the take under the upload's storage key, not "main", so the renderer gave
the main track the keyed tone and left the overlay pieces of the same take neutral: the film flipped colour at
every piece. And the look's hue was dosed only against a target distance off the upload, so a daylight road
went brown and a white pool deck cream. The render now knows the take by its storage keys, and every hue dose
is searched under a measured cap on how far the take's own neutrals move.
"""
import numpy as np
import pytest

import lutlib
import renderer
import schemas
from score import grade

from tests.test_take_overlay_tone import WARM, TAKE, _frame, needs_ffmpeg

KEY = "originals/6957/DJI_0008.mp4"


def test_a_piece_named_by_the_uploads_storage_key_takes_the_tone():
    piece = dict(TAKE, asset_key=KEY)
    assert not renderer.takes_tone(piece)                 # outside a render of that upload it is any clip
    token = renderer._TAKE_KEYS.set(frozenset({KEY}))
    try:
        assert renderer.takes_tone(piece)
        assert renderer.takes_tone(TAKE)
        assert not renderer.takes_tone(dict(piece, asset_key="u/1/broll.mp4"))
        assert not renderer.takes_tone(dict(piece, fit="contain"))
    finally:
        renderer._TAKE_KEYS.reset(token)


@needs_ffmpeg
def test_the_published_take_piece_is_one_colour_with_the_take(tmp_path):
    import subprocess
    src = str(tmp_path / "take.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=s=320x180:r=25:d=4,trim=end_frame=1,loop=loop=-1:size=1,"
         "trim=duration=4,setpts=N/25/TB", "-f", "lavfi", "-i",
         "sine=frequency=330:sample_rate=48000:duration=4",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", src],
        check=True, capture_output=True)
    index = {"words": [], "sentences": [], "silences": [],
             "video": {"duration": 4.0, "width": 320, "height": 180, "fps": 25.0}}
    outs = {}
    token = renderer._TAKE_KEYS.set(frozenset({KEY}))
    try:
        for name, overlays in (("base", []), ("take", [dict(TAKE, asset_key=KEY)])):
            edl = schemas.validate_edl({
                "keep": [[0.0, 4.0]], "frame": {"ratio": "source", "mode": "crop"},
                "fx": [WARM], "overlays": overlays}, 4.0).model_dump()
            out = str(tmp_path / f"out_{name}.mp4")
            work = tmp_path / name
            work.mkdir()
            renderer.render_edl(edl, index, src, out, str(work), preview=True,
                                asset_locals={KEY: src})
            outs[name] = out
    finally:
        renderer._TAKE_KEYS.reset(token)
    plain = _frame(src, 1.6)
    base, take = _frame(outs["base"], 1.6), _frame(outs["take"], 1.6)
    graded = np.abs(base - plain).mean()
    assert graded > 3
    assert np.abs(take - base).mean() < graded / 2, (np.abs(take - base).mean(), graded)


def _street(seed=1):
    rng = np.random.default_rng(seed)
    a = np.zeros((4, 60, 96, 3), np.int16)
    a[:, :20] = [150, 185, 225]           # sky
    a[:, 20:35] = [90, 110, 80]           # trees
    a[:, 35:] = [53, 50, 47]              # the grey road (p6954)
    a[:, 30:35, 10:40] = [235, 232, 228]  # a white wall (p6957's deck)
    a[:, 45:, 40:60] = [200, 60, 40]      # the truck
    return np.clip(a + rng.integers(-6, 6, a.shape), 0, 255).astype(np.uint8)


@pytest.mark.parametrize("name", ["golden", "warm_low", "cream_teal", "cold_doc"])
def test_the_look_keeps_the_takes_neutrals_neutral(name):
    arr = _street()
    look = grade.solve(arr, name, None)
    px = grade.pixels(arr)
    lab0 = lutlib.rgb_to_lab(px)
    out, _ = grade.apply(px, look)
    lab = lutlib.rgb_to_lab(out)
    for rows in ((slice(35, 60), slice(0, 40)), (slice(30, 35), slice(10, 40))):     # road, wall
        m = np.zeros(arr.shape[:3], bool)
        m[:, rows[0], rows[1]] = True
        m = m.reshape(-1)
        shift = np.hypot(lab[m, 1] - lab0[m, 1], lab[m, 2] - lab0[m, 2]).mean()
        assert shift <= grade.NEUTRAL_SHIFT + 1.0, (name, rows, shift)
    assert look["neutral_shift"] <= grade.NEUTRAL_SHIFT
    assert look["de"] > 1.0                                                          # still a look

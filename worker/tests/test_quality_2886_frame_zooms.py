"""p6728 (#2886): the first cut reframes a 16:9 upload in a 9:16 pad_blur
frame with a path zoom of 1 + 2.16 (the cover). The user then picked 1:1
and 16:9 in the Studio and the same zoom cut the subjects' heads. A frame
change re-solves the zooms: never less of the picture's height shown."""
import copy
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import schemas  # noqa: E402

PATH = [{"f": 0.0, "s": 2.16, "cx": 0.709, "cy": 0.5},
        {"f": 1.0, "s": 2.16, "cx": 0.701, "cy": 0.5}]


def _edl(frame):
    return {"frame": frame, "effects": {"zooms": [
        {"id": "z.b01.s0", "start": 0.0, "end": 3.7, "mode": "path",
         "strength": 2.16, "path": copy.deepcopy(PATH)},
        {"id": "z.pulse", "start": 5.0, "end": 5.3, "mode": "pulse",
         "strength": 0.1}]}}


def _shown_height(frame_ar, src_ar, m):
    cover = max(src_ar / frame_ar, frame_ar / src_ar)
    return min(1.0, cover / m)


def test_square_keeps_the_full_height():
    e = _edl({"ratio": "9:16", "mode": "pad_blur"})
    n = schemas.reframe_zooms(e, e["frame"], {"ratio": "1:1",
                                              "mode": "pad_blur"}, 1920, 1080)
    z = e["effects"]["zooms"][0]
    assert n == 1                           # the pulse already fits
    assert abs(z["path"][0]["s"] - 0.778) < 0.01
    assert _shown_height(1.0, 16 / 9, 1 + z["path"][0]["s"]) > 0.99
    assert z["path"][0]["cx"] == 0.709      # full-width picture: same aim
    assert e["effects"]["zooms"][1]["strength"] == 0.1


def test_landscape_shows_the_whole_picture():
    e = _edl({"ratio": "9:16", "mode": "pad_blur"})
    schemas.reframe_zooms(e, e["frame"], {"ratio": "16:9",
                                          "mode": "pad_blur"}, 1920, 1080)
    z = e["effects"]["zooms"][0]
    assert z["path"][0]["s"] == 0.0 and z["path"][1]["s"] == 0.0
    assert z["strength"] == schemas.ZOOM_STRENGTH_MIN


def test_a_taller_frame_or_a_crop_frame_keeps_its_zooms():
    e = _edl({"ratio": "1:1", "mode": "pad_blur"})
    before = copy.deepcopy(e)
    assert schemas.reframe_zooms(e, e["frame"], {"ratio": "9:16",
                                                 "mode": "pad_blur"},
                                 1920, 1080) == 0
    assert e == before
    e = _edl({"ratio": "9:16", "mode": "crop"})
    assert schemas.reframe_zooms(e, e["frame"], {"ratio": "1:1",
                                                 "mode": "pad"},
                                 1920, 1080) == 0


def test_the_studio_frame_op_refits(monkeypatch):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)),
                                    "backend"))
    try:
        from routes import video
    except Exception:  # noqa: BLE001 — backend deps absent in this venv
        import pytest
        pytest.skip("backend not importable here")
    e = _edl({"ratio": "9:16", "mode": "pad_blur"})
    new, desc = video._apply_edl_op(e, "set_frame",
                                    {"ratio": "1:1", "mode": "pad_blur"},
                                    {}, src_wh=(1920, 1080))
    assert "refitted" in desc
    assert new["effects"]["zooms"][0]["path"][0]["s"] < 0.8
    assert e["effects"]["zooms"][0]["path"][0]["s"] == 2.16

"""#1824 p6507: "make 54 second original orientation version" of a 22 s
vertical first cut started again from the bare upload and lost its captions,
b-roll and music bed. A change of length or format re-lays the first cut's
layers on the new film; what framed the old 9:16 crop is left out and named."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agent_loop                                             # noqa: E402
import schemas                                                # noqa: E402

FIRST_CUT = {
    "keep": [[13.76, 15.645], [15.73, 19.045], [24.285, 30.86]],
    "frame": {"mode": "crop", "ratio": "9:16"},
    "captions": [{"start": 0.07, "end": 0.4, "text": "every",
                  "style": {"font": "Inter Display Bold", "anchor_x": 0.32,
                            "anchor_y": 0.68}}],
    "music": [{"id": "bed", "storage_key": "music/1/bed.m4a", "start": 0.0,
               "end": 11.8}],
    "overlays": [
        {"id": "ov.crop", "asset_key": "originals/1/a.mp4", "kind": "video",
         "start": 1.8, "duration_s": 0.8, "fit": "cover",
         "source_crop": [0.35, 0.0, 0.67, 1.0], "source_start_s": 24.4},
        {"id": "pl.pool", "asset_key": "fetched/1/b.png", "kind": "image",
         "start": 6.0, "duration_s": 1.06, "y": 0.78, "scale": 0.79}],
    "effects": {"zooms": [{"id": "z1", "start": 0.0, "end": 0.93,
                           "mode": "push_in", "strength": 0.2}]},
}


def test_p6507_original_orientation_relays_the_layers():
    fresh, carried, dropped = agent_loop._upload_carrying_first_cut(
        FIRST_CUT, 54.5, keep_frame=False)
    e = schemas.validate_edl(fresh, 54.5).model_dump()
    assert e["captions"]["mode"] == "from_transcript"
    assert e["captions"]["style"]["position"] == "bottom"
    assert e["music"][0]["start"] == 0.0 and e["music"][0]["end"] == 54.5 \
        and e["music"][0]["loop"] is True
    # the b-roll image sat on program 6.0 s = source 24.285 + (6.0 - 5.215)
    pool = [o for o in e["overlays"] if o["id"] == "pl.pool"][0]
    assert abs(pool["start"] - 25.07) < 0.02 and pool["duration_s"] == 1.06
    assert not any(o["id"] == "ov.crop" for o in e["overlays"])
    assert any("ov.crop" in d for d in dropped) and any("z1" in d for d in dropped)
    assert "the music bed under the whole film" in carried


def test_the_same_frame_keeps_its_zooms_on_their_moments():
    fresh, _c, _d = agent_loop._upload_carrying_first_cut(
        dict(FIRST_CUT, frame=None), 54.5, keep_frame=True)
    assert fresh["effects"]["zooms"][0]["start"] == 0.0
    assert any(o["id"] == "ov.crop" for o in fresh["overlays"])

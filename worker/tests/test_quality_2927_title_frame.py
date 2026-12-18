"""#2927 p6744 (11 Dec): the customer set the output frame from 9:16 back to
the 16:9 source; the hook title broke into two 250 px lines on the 852x480
preview and ran off the top. The template sized in pixels of a 1080-px short
side with no height limit; it now scales to the frame and holds the block
inside the frame's safe band. Measured on the rendered template."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pytest  # noqa: E402

import hook_fit  # noqa: E402

P = {"y": 0.42, "exit": "blur", "font": "Anton", "size": 1.6, "text": "Lost in *fog*",
     "align": "center", "color": "#FFFFFF", "scrim": 0.35, "accent": "#FFFFFF", "shadow": 0.55,
     "band_top": 0.0, "entrance": "cut", "base_size": 0.0, "treatment": "serif",
     "uppercase": True, "band_bottom": 0.0}


@pytest.mark.parametrize("w,h", [(1080, 1920), (1920, 1080), (852, 480), (480, 852), (1080, 1080)])
def test_the_estimate_keeps_the_block_inside_the_frame(w, h):
    e = hook_fit.estimate(P, w, h)
    block = e["lines"] * hook_fit.LINE_H * e["type_px"]
    assert h * 0.42 - block / 2 >= 0 and h * 0.42 + block / 2 <= h


def test_the_rendered_title_stays_in_a_landscape_frame_and_portrait_is_unchanged():
    import motion_engine
    import motion_templates
    if not motion_engine.available():
        pytest.skip(motion_engine.unavailable_reason())
    got = {}
    for w, h in ((1080, 1920), (1920, 1080), (852, 480)):
        item = {"id": "mg1", "template": "hook_title", "start": 0.0, "end": 3.0,
                "params": P, "layer": "above_captions"}
        rep = motion_engine.probe([motion_templates.build_job(item, w, h, 30)], [[1.0]])[0]
        assert not rep.get("errors")
        got[(w, h)] = rep
    for key in ((1920, 1080), (852, 480)):
        x0, y0, x1, y1 = got[key]["ink"][0]
        assert y0 > 0.05 and y1 < 0.95, (key, got[key]["ink"])
    # the 480p preview lays out like the export
    assert got[(852, 480)]["info"]["lines"] == got[(1920, 1080)]["info"]["lines"]
    # 9:16 as before this change (measured on the old template: 2 lines, 356 px, rows 0.237-0.596)
    assert got[(1080, 1920)]["info"]["lines"] == 2
    assert abs(got[(1080, 1920)]["ink"][0][1] - 0.237) < 0.01

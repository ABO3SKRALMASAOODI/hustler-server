"""p6876 (#3366, 19 Dec 2026): a backlit beach clip could not be corrected. feather_px 120 was
refused, the lift on two people was a fixed box that stayed on the sand, and negative highlights
turned the clipped sun into a flat grey disc that read wider than in the upload."""
import shutil
import subprocess

import numpy as np
import pytest

import regions
import renderer
from fx_schemas import FxRegion
from tools_ext import finish_tools as ft


def test_a_person_region_follows_the_people():
    r = FxRegion(shape="person", feather_px=12)
    assert r.shape == "person"
    with pytest.raises(ValueError):
        FxRegion(shape="person", box=[0.1, 0.1, 0.5, 0.5])

    class Plan:
        pass

    asked = []
    import fxgraph
    orig = fxgraph.request_matte
    fxgraph.request_matte = lambda plan, item, label="person", space="world": asked.append(label)
    try:
        assert regions.prepare(Plan(), {"id": "gw1"}, {"shape": "person"}) is None
    finally:
        fxgraph.request_matte = orig
    assert asked == ["person"]

    class Ctx:
        H = 1080

        def __init__(self, have):
            self.have = have

        def mask(self, name):
            return name if name in self.have else None
    assert regions.pad(Ctx({"person", "face"}), {"id": "gw1"}, {"shape": "person"}) == "person"
    assert regions.pad(Ctx({"face"}), {"id": "gw1"}, {"shape": "person"}) == "face"    # matte not measured


def test_feather_past_its_range_is_clamped_and_a_fixed_box_is_named():
    region, note = ft._region_repair({"shape": "ellipse", "box": [0.5, 0.7, 0.8, 1.0], "feather_px": 120}, 30.0)
    assert region["feather_px"] == 64.0 and "feather_px 120 -> 64" in note
    assert "fixed box" in note and "'person'" in note
    region, note = ft._region_repair({"shape": "person", "feather_px": 20}, 30.0)
    assert region == {"shape": "person", "feather_px": 20.0} and note == ""


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_recovering_highlights_never_widens_a_clipped_sun():
    # a clipped sun (r < 60 px pure white) with its halo falling off to the sky
    W = H = 256
    sun = ("geq=lum='clip(255-max(0,hypot(X-128,Y-128)-60)*2.2,40,255)':cb=128:cr=128")

    def bright_area(chain):
        vf = sun + ("," + chain if chain else "") + ",format=gray"
        raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=black:s={W}x{H}:d=0.04",
                              "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "-"],
                             capture_output=True, check=True).stdout
        y = np.frombuffer(raw, np.uint8).astype(float)
        return int((y >= y.max() - 12).sum()), float(y.max())
    upload, top = bright_area("")
    recovered, rtop = bright_area(renderer.grade_custom_chain({"highlights": -1.0}))
    assert rtop >= top - 3                       # the clipped core stays white
    assert recovered <= upload                    # the bright disc is never wider than the upload's

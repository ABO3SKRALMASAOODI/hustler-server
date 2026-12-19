"""#3328 (p6868, 17 Dec 2026): "hide the taskbar" on a silent 852x480 screen
recording. set_frame's picture=[0,0,1,0.9] placed the picture in the top 90%
of the OUTPUT on black (a black strip over the bottom 48 rows for the whole
film, the taskbar still there) and six such calls answered plain success.

set_frame(source=...) crops a region of the UPLOAD and fills the frame with
it, and every set_frame says what the frame shows, measured on a frame drawn
through the renderer's own geometry, black rows included."""
import subprocess

import pytest

import agent_tools
from schemas import default_edl, validate_edl

W, H, DUR = 852, 480, 6.0


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    """A grey 'desktop' with a white header (rows 0-40) and a dark-blue
    taskbar on the bottom 48 rows, like p6868's upload."""
    path = str(tmp_path_factory.mktemp("rec") / "rec.mp4")
    vf = ("drawbox=x=0:y=0:w=iw:h=40:color=white:t=fill,"
          "drawbox=x=0:y=432:w=iw:h=48:color=0x1a2a6c:t=fill")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    f"color=c=0x808080:s={W}x{H}:d={DUR}:r=30", "-vf", vf,
                    "-pix_fmt", "yuv420p", "-y", path], check=True)
    return path


class _Ctx:
    def __init__(self, proxy):
        import os
        self.project_id = 1
        self.workdir = os.path.dirname(proxy)
        self.duration = DUR
        self.index = {"video": {"duration": DUR, "width": W, "height": H, "fps": 30},
                      "words": [], "sentences": []}
        self.has_main_video = True
        self._proxy = proxy
        self.written = []
        self._edl = validate_edl(default_edl(DUR), DUR).model_dump()

    def proxy_path(self):
        return self._proxy

    def latest_edl(self):
        return {"version": len(self.written) + 1, "json": self._edl}

    def write_edl(self, edl, desc):
        self._edl = validate_edl(dict(edl), self.duration).model_dump()
        self.written.append(desc)
        return f"EDL v{len(self.written)}: {desc}"


def test_picture_says_it_draws_black_where_the_upload_has_picture(recording):
    ctx = _Ctx(recording)
    res = agent_tools.set_frame(ctx, "16:9", picture=[0, 0, 1, 0.9])
    assert res.startswith("EDL v")
    assert "FRAME (measured" in res
    assert "bottom rows" in res and "this edit draws the black" in res
    assert "use source=[left, top, right, bottom]" in res


def test_source_crop_fills_the_frame_without_the_taskbar(recording):
    ctx = _Ctx(recording)
    res = agent_tools.set_frame(ctx, "source", source=[0, 0, 1, 0.9])
    assert "SOURCE CROP" in res, res
    zooms = ctx._edl["effects"]["zooms"]
    assert len(zooms) == 1 and zooms[0]["purpose"].startswith("source crop")
    # the viewport is the top 90% (the taskbar's 10% gone), full height of it
    k = 1.0 + zooms[0]["strength"]
    assert abs(k - 1 / 0.9) < 0.02
    assert zooms[0]["cy"] < 0.02
    assert "no black band at any edge" in res
    # a second crop replaces the first; a set_frame without source removes it
    agent_tools.set_frame(ctx, "source", source=[0, 0.08, 1, 0.9])
    assert len(ctx._edl["effects"]["zooms"]) == 1
    res = agent_tools.set_frame(ctx, "16:9")
    assert not [z for z in (ctx._edl.get("effects") or {}).get("zooms") or []
                if z.get("purpose", "").startswith("source crop")]


def test_a_vertical_crop_aims_at_the_region(recording):
    ctx = _Ctx(recording)
    res = agent_tools.set_frame(ctx, "9:16", source=[0.6, 0.1, 0.9, 0.9])
    assert "SOURCE CROP" in res, res
    assert abs(ctx._edl["frame"]["focus_x"] - 0.75) < 0.01
    assert "no black band at any edge" in res
    # 852x480 enlarged 4x by the 9:16 crop already: the cap holds the camera
    # back and the result says so instead of claiming the region fills it
    assert "caps the enlargement" in res


def test_a_bad_region_is_repaired_not_refused():
    region, note = agent_tools._source_region([0.9, 1.2, 0.1, 0.0])
    assert region == [0.1, 0.0, 0.9, 1.0] and note == ""
    region, note = agent_tools._source_region([0.5, 0.2, 0.51, 0.8])
    assert region[2] - region[0] >= 0.04 - 1e-9 and "widened" in note

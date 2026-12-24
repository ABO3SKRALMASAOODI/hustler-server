"""A push-in asked where a full-frame cutaway covers the base moves the picture
the viewer sees (p6929 v6/v7 and p6915 v8/v9 were byte-identical, #3543)."""
import shutil
import subprocess

import numpy as np
import pytest

import camera
import renderer


def test_overlay_shots_are_on_the_overlays_own_clock():
    zooms = [{"id": "zm1", "start": 1.0, "end": 2.0, "strength": 0.2, "mode": "ease"},
             {"id": "zm2", "start": 6.0, "end": 7.0, "strength": 0.2},
             {"id": "zm3", "start": 0.5, "end": 1.5, "mode": "follow", "path": []}]
    shots = camera.overlay_shots(zooms, 0.67, 4.63, 30.0)
    assert [s.src["id"] for s in shots] == ["zm1"]
    assert shots[0].a == pytest.approx(0.33) and shots[0].b == pytest.approx(1.33)


def _render(tmp_path, name, zooms):
    pic = str(tmp_path / "pic.mp4")
    if not (tmp_path / "pic.mp4").exists():
        # a cutaway with detail at its edges: a push-in changes them
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=160x288:r=30:d=3", "-c:v", "libx264",
                        "-threads", "1", "-preset", "ultrafast", pic],
                       check=True, capture_output=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=black:s=160x288:r=30:d=3", "-c:v", "libx264",
                        "-threads", "1", "-preset", "ultrafast",
                        str(tmp_path / "base.mp4")], check=True, capture_output=True)
    edl = dict(keep=[[0, 3.0]], canvas=dict(width=160, height=288, fps=30),
               frame=dict(ratio="9:16", mode="crop"),
               overlays=[dict(id="ov1", asset_key="pic", kind="video", fit="cover",
                              start=0.0, duration_s=3.0)],
               effects={"zooms": zooms} if zooms else {})
    out = str(tmp_path / f"{name}.mp4")
    renderer.render_edl(edl, dict(words=[], sentences=[], silences=[], video=dict(duration=3.0)),
                        str(tmp_path / "base.mp4"), out, str(tmp_path), False,
                        suppress_outro=True, asset_locals={"pic": pic})
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", out, "-vf", "scale=160:288", "-pix_fmt", "gray",
                                   "-threads", "1", "-f", "rawvideo", "-"])
    return np.frombuffer(raw, np.uint8).reshape(-1, 288, 160).astype(float)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_a_zoom_over_a_full_frame_cutaway_changes_the_frames(tmp_path):
    plain = _render(tmp_path, "plain", None)
    zoomed = _render(tmp_path, "zoomed", [{"id": "zm1", "start": 1.0, "end": 2.5,
                                           "strength": 0.3, "mode": "push_in",
                                           "cx": 0.5, "cy": 0.5}])
    assert plain.shape == zoomed.shape
    diff = np.abs(plain - zoomed).mean(axis=(1, 2))
    assert diff[:25].max() < 2.0                 # before the zoom: the same
    assert diff[60:72].min() > 4.0, diff.tolist()   # inside it: the cutaway moved

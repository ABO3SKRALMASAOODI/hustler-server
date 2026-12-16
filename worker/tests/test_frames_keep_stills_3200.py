"""Ticket 3200, 15 Dec 2026 (project 6839): ten looks at 4K clips ran beside
five analyses. The stills were done, the motion scan that follows them was
still decoding when the 300 s lease ended, and the whole call was lost: "Could
not extract frames from that clip". A measurement that runs out of time now
costs only itself."""
import shutil
import subprocess
import time

import pytest

import config
import frameserve
import motion_judge
import picture_map

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"),
                                  reason="ffmpeg is not installed")


@pytest.fixture()
def clip(tmp_path):
    path = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=320x180:r=30:d=4", "-pix_fmt", "yuv420p",
                    str(path)], check=True)
    return str(path)


@pytest.fixture()
def stored(clip, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(frameserve.storage, "object_bytes", lambda key: 1024)
    monkeypatch.setattr(frameserve.storage, "download_to",
                        lambda key, path: shutil.copyfile(clip, path))
    monkeypatch.setattr(frameserve.storage, "upload_file", lambda *a: None)
    return {"project_id": 1, "payload": {
        "storage_key": "uploads/1/clip.mp4", "times": [0.5, 2.0],
        "motion_profile": True, "picture_map": True}}


@needs_ffmpeg
def test_stills_come_back_when_the_lease_has_no_room_for_the_scans(
        stored, monkeypatch):
    monkeypatch.setattr(config, "cloudflare_timeout_for",
                        lambda kind: frameserve.SCAN_RESERVE_S)
    got = frameserve.run_frames_job(None, stored)
    assert all(got["keys"]) and len(got["keys"]) == 2
    assert got["motion_profile"] is None and got["picture_map"] is None
    assert got["duration_s"] == pytest.approx(4.0, abs=0.1)


@needs_ffmpeg
def test_the_scans_still_run_inside_an_ordinary_lease(stored):
    got = frameserve.run_frames_job(None, stored)
    assert all(got["keys"])
    assert got["motion_profile"]["samples"] >= 2
    assert got["picture_map"]["shots"]


def test_a_stuck_motion_decode_ends_at_the_deadline(monkeypatch):
    asked = []

    def run(cmd, **kw):
        asked.append(kw["timeout"])
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(motion_judge.subprocess, "run", run)
    with pytest.raises(motion_judge.MotionProfileError):
        motion_judge.analyze_video("a.mp4", 60.0,
                                   deadline=time.monotonic() + 4)
    assert len(asked) == 1 and asked[0] <= 4


@needs_ffmpeg
def test_a_map_that_runs_out_of_time_is_not_a_shorter_map(clip):
    assert picture_map.run_on(clip, deadline=time.monotonic()) is None
    assert picture_map.run_on(clip, deadline=time.monotonic() + 60)["shots"]

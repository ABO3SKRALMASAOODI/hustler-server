"""Ticket 93 (p6404): an uploaded still never got its depth measured, so
depth parallax fell back to Ken Burns on every render. The still's ref named
the render box's local path as its storage key (the remote depth lane cannot
read it), and the depth child decoded no frame from a 0.04 s one-frame still."""
import numpy as np


def test_depth_samples_the_first_frame_of_a_photo_at_the_batch_rate(tmp_path, monkeypatch):
    import cv2
    import analysis_jobs
    import depth_fx
    import depth_track

    photo = tmp_path / "local.png"
    image = np.zeros((48, 64, 3), np.uint8)
    image[:, 32:] = 255
    assert cv2.imwrite(str(photo), image)
    ref = depth_fx._asset_ref(str(photo), "fetched/31/photo.png", 31)
    assert (ref.storage_key, ref.project_id) == ("fetched/31/photo.png", 31)
    assert analysis_jobs.sidecars.chunks_for([], ref.duration_s, [(0, .04)]) == [(0, .04)]
    monkeypatch.setattr(depth_track, "_net", lambda *args: object())
    monkeypatch.setattr(depth_track, "infer", lambda net, bgr, size: bgr[:, :, 0])
    path, info = depth_track.child_depth(
        {"params": {"fps": 8, "max_side": 64}, "source": {"width": 64, "height": 48},
         "engine": {"path": "test"}, "src": str(photo), "outdir": str(tmp_path)},
        {"t0": 0, "t1": .04, "out_key": "photo"})
    assert info["frames"] == 1
    with np.load(path) as data:
        assert data["depth"].shape == (1, 48, 64)
        assert data["depth"].max() > data["depth"].min()


def test_a_slow_lane_publishes_a_sparser_chunk_before_its_deadline(tmp_path, monkeypatch):
    """p6513: 110 keyframes at 6-7 s each overran the child's budget and the
    whole chunk was lost twice. Near its deadline the child now publishes the
    keyframes it has, spread over the whole window (coarse to fine)."""
    import time
    import analysis_jobs
    import depth_track

    frames = [np.full((8, 6, 3), i, np.uint8) for i in range(40)]
    monkeypatch.setattr(analysis_jobs, "_decode", lambda *a, **k: iter(frames))
    monkeypatch.setattr(depth_track, "_net", lambda *args: object())
    clock = {"t": 1000.0}
    monkeypatch.setattr(depth_track.time, "time", lambda: clock["t"])

    def slow(net, bgr, size):
        clock["t"] += 5.0          # each keyframe costs 5 s on this lane
        return bgr[:, :, 0].astype(np.float32) + np.arange(6, dtype=np.float32)

    monkeypatch.setattr(depth_track, "infer", slow)
    path, info = depth_track.child_depth(
        {"params": {"fps": 8, "max_side": 8}, "source": {"width": 6, "height": 8},
         "engine": {"path": "test"}, "src": "x.mp4", "outdir": str(tmp_path)},
        {"t0": 10.0, "t1": 15.0, "out_key": "slow",
         "deadline_unix": 1000.0 + depth_track.SAVE_RESERVE_S + 60.0})
    assert 5 <= info["frames"] < 40
    assert info["keyframes_planned"] == 40
    with np.load(path) as data:
        t = data["t"]
    assert np.all(np.diff(t) > 0)
    assert t[0] == 10.0 and abs(t[-1] - (10.0 + 39 / 8)) < 1e-4
    assert np.max(np.diff(t)) <= 1.0 + 1e-6   # at least every 8th keyframe


def test_without_a_deadline_every_keyframe_is_measured_in_time_order(tmp_path, monkeypatch):
    import analysis_jobs
    import depth_track

    frames = [np.full((8, 6, 3), i, np.uint8) for i in range(17)]
    monkeypatch.setattr(analysis_jobs, "_decode", lambda *a, **k: iter(frames))
    monkeypatch.setattr(depth_track, "_net", lambda *args: object())
    monkeypatch.setattr(depth_track, "infer",
                        lambda net, bgr, size: bgr[:, :, 0].astype(np.float32)
                        + np.arange(6, dtype=np.float32))
    path, info = depth_track.child_depth(
        {"params": {"fps": 8, "max_side": 8}, "source": {"width": 6, "height": 8},
         "engine": {"path": "test"}, "src": "x.mp4", "outdir": str(tmp_path)},
        {"t0": 0.0, "t1": 17 / 8, "out_key": "all"})
    assert info["frames"] == 17 and info["qa"]["coverage"] == 1.0
    with np.load(path) as data:
        assert list(data["depth"][:, 0, 0]) == sorted(data["depth"][:, 0, 0])
        assert np.allclose(data["t"], np.arange(17) / 8)


def test_coarse_to_fine_covers_both_ends_first_and_every_index_once():
    import depth_track
    order = depth_track.coarse_to_fine(20)
    assert sorted(order) == list(range(20))
    assert order[:4] == [0, 8, 16, 19]


def test_threads_follow_the_container_quota_not_the_host(monkeypatch):
    import builtins
    import io
    import analysis_jobs
    monkeypatch.setattr(analysis_jobs.os, "sched_getaffinity",
                        lambda pid: set(range(8)), raising=False)
    real_open = builtins.open

    def fake_open(path, *a, **k):
        if path == "/sys/fs/cgroup/cpu.max":
            return io.StringIO("300000 100000\n")
        return real_open(path, *a, **k)

    monkeypatch.setattr(builtins, "open", fake_open)
    assert analysis_jobs.effective_cpus() == 3


def test_a_timed_out_chunk_is_tried_again_in_minutes_not_hours():
    import sidecars
    old = {"reason": "timeout", "attempts": 2, "retryable": True,
           "at": 1000.0, "retry_after": 1000.0 + 21600}
    assert sidecars._retry_after(old) <= 1000.0 + 600.0
    broken = dict(old, reason="decode")
    assert sidecars._retry_after(broken) == 1000.0 + 21600
    assert sidecars.failed_marker("timeout", 2)["retry_after"] - __import__("time").time() <= 601

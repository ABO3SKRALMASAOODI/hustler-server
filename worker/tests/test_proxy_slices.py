"""Ticket #3203, 16 Dec 2026: a 223 s 4K59.94 HEVC clip was ready 23 minutes
after it landed (job 145910; Send's own job 145933 waited on it). Its decode is
a chain of frames with nothing reordered, so one ffmpeg kept 1.8 of the slot's
4 CPUs busy. Such a clip's proxy is now encoded as concurrent stretches of time;
the picture and the sound must be the ones a single encode makes."""
import json
import subprocess

import pytest

import analysis_jobs
import media

FPS = "60000/1001"
RATE = 60000 / 1001


def _ff(*a):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *a], check=True)


def _clip(tmp_path, seconds=8, bframes=0, sound_at=0.0):
    out = tmp_path / f"src{bframes}.mp4"
    _ff("-f", "lavfi", "-i", f"testsrc2=s=640x360:r={FPS}:d={seconds}",
        "-itsoffset", str(sound_at), "-f", "lavfi", "-i",
        f"sine=440:beep_factor=4:d={seconds - sound_at}:r=48000",
        "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        f"bframes={bframes}:keyint=30:log-level=error", "-pix_fmt", "yuv420p",
        "-c:a", "aac", str(out))
    return str(out)


@pytest.fixture
def small(monkeypatch):
    """The real gate, scaled to a clip a test can encode."""
    monkeypatch.setattr(media, "_UHD_PIXELS", 640 * 360)
    monkeypatch.setattr(media, "PROXY_SLICE_MIN_S", 2.0)
    monkeypatch.setattr(analysis_jobs, "effective_cpus", lambda: 4)


def _packets(path, stream):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
         "packet=pts_time,flags", "-of", "json", path],
        check=True, capture_output=True, text=True).stdout
    return sorted((round(float(p["pts_time"]), 3), p["flags"][0])
                  for p in json.loads(out)["packets"])


def _samples(path):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a", "-af",
         "aresample=async=1:first_pts=0", "-f", "s16le", "-ac", "1", "-"],
        check=True, capture_output=True).stdout


@pytest.mark.parametrize("sound_at", [0.0, 0.5])
def test_the_joined_proxy_is_the_single_encode(small, tmp_path, sound_at):
    src = _clip(tmp_path, sound_at=sound_at)
    info = media.probe(src)
    slices, rate = media._proxy_slices(src, info["duration"])
    assert len(slices) == 3 and rate == FPS
    assert all(first % 30 == 0 for first, _n in slices)
    one, many = str(tmp_path / "one.mp4"), str(tmp_path / "many.mp4")
    media._encode_proxy(src, one, info["fps"], False, True)
    seen = []
    media.make_proxy(src, many, info["fps"], False, True,
                     duration=info["duration"], progress_cb=seen.append)
    a, b = _packets(one, "v:0"), _packets(many, "v:0")
    assert len(a) == len(b) == sum(n for _k, n in slices)
    assert max(abs(x[0] - y[0]) for x, y in zip(a, b)) <= 0.002
    assert [x[1] for x in a] == [x[1] for x in b]        # same keyframe grid
    assert abs(len(_samples(one)) - len(_samples(many))) <= 2 * 48
    # Every frame is its own moment: testsrc2 changes on each frame, so a
    # dropped or repeated one at a join reads as another picture.
    worst = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", one, "-i", many, "-lavfi",
         "ssim=stats_file=-", "-f", "null", "-"],
        check=True, capture_output=True, text=True).stdout
    scores = [float(line.split("All:")[1].split()[0])
              for line in worst.splitlines() if "All:" in line]
    assert len(scores) == len(a) and min(scores) > 0.97
    assert seen == sorted(seen) and seen[-1] <= 1
    assert not list(tmp_path.glob("proxy_slices_*"))


def test_a_failed_slice_still_delivers_the_proxy(small, tmp_path, monkeypatch):
    src = _clip(tmp_path)
    real = media.run

    def run(cmd, **kw):
        if str(cmd[-1]).endswith("/1.mp4"):
            raise media.MediaError("injected")
        return real(cmd, **kw)
    monkeypatch.setattr(media, "run", run)
    out = str(tmp_path / "p.mp4")
    d = media.probe(src)["duration"]
    media.make_proxy(src, out, RATE, False, True, duration=d)
    assert abs(media.probe(out)["duration"] - d) < 0.1


def test_everything_else_stays_one_encode(small, tmp_path, monkeypatch):
    d = 8.0
    src = _clip(tmp_path)
    assert media._proxy_slices(_clip(tmp_path, bframes=3), d)[0] is None
    assert media._proxy_slices(src, 3.0)[0] is None
    assert media._proxy_slices(src, 20.0)[0] is None     # frames end early
    assert media._proxy_slices(src, None)[0] is None
    monkeypatch.setattr(analysis_jobs, "effective_cpus", lambda: 2)
    assert media._proxy_slices(src, d)[0] is None


def test_a_cancelled_job_stops_every_slice(small, tmp_path):
    src = _clip(tmp_path)
    with pytest.raises(media.MediaError):
        media.make_proxy(src, str(tmp_path / "p.mp4"), RATE, False, True,
                         duration=media.probe(src)["duration"],
                         cancelled_cb=lambda: True)
    assert not list(tmp_path.glob("proxy_slices_*"))

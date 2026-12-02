"""picture_look measures what a look request changed on full-resolution frames (gate 1128, p5873)."""
import subprocess
import types

import pytest

import picture_look
from score import asks


def _render(path, vf):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "gradients=s=360x640:d=3:speed=0.01:c0=0x806040:c1=0x5070a0:seed=3",
                    "-vf", vf, "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=120)
    return str(path)


@pytest.fixture(scope="module")
def films(tmp_path_factory):
    d = tmp_path_factory.mktemp("look")
    return {
        "clean": _render(d / "clean.mp4", "null"),
        "grain": _render(d / "grain.mp4", "noise=alls=14:allf=t"),
        "warm": _render(d / "warm.mp4", "colorchannelmixer=rr=1.15:bb=0.85"),
    }


def test_grain_and_warmth_are_measured(films):
    clean = picture_look.measure(films["clean"], 3, 360, 640, samples=3)
    grain = picture_look.measure(films["grain"], 3, 360, 640, samples=3)
    warm = picture_look.measure(films["warm"], 3, 360, 640, samples=3)
    assert clean["frames"] == grain["frames"] == 3
    assert grain["grain"] > clean["grain"] + 1.0
    assert warm["warmth"] > clean["warmth"] + 5
    assert abs(warm["grain"] - clean["grain"]) < 0.5

    row = picture_look.compare(grain, clean)
    assert row["change"]["grain"] > 1.0 and row["change"].get("grain_pct", 100) > 50
    assert abs(row["change"]["warmth"]) < 2


def test_compare_skips_a_base_of_another_size():
    now = {"grain": 2.0, "warmth": 10, "saturation": 30, "contrast": 100, "brightness": 120, "frames": 6, "size": [720, 1280]}
    before = dict(now, size=[850, 480])
    row = picture_look.compare(now, before)
    assert "change" not in row and row["now"]["grain"] == 2.0


def test_check_reads_the_look_against_the_request_start(monkeypatch):
    base = {"grain": 1.0, "warmth": 4.0, "saturation": 40.0, "contrast": 150.0, "brightness": 110.0,
            "frames": 6, "size": [720, 1280]}
    now = dict(base, grain=1.8, warmth=12.0, saturation=34.0)
    monkeypatch.setattr(asks, "stored_preview", lambda ctx, v: {"picture_look": base} if v == 3 else None)
    ctx = types.SimpleNamespace(turn_start_edl={"version": 3})
    row = asks.look_numbers(ctx, {"edl_version": 9, "picture_look": now})
    assert row["change"]["grain"] == 0.8 and row["change"]["warmth"] == 8.0
    assert row["change"]["saturation_pct"] == -15.0
    assert asks.look_numbers(ctx, {"edl_version": 9}) is None

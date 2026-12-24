"""look_at(native_resolution=true) on SOURCE frames reads the original upload
at its own width (p6907, #3531: "source frames at working size" made a
legible gamertag unreadable and the agent stopped)."""
import os
import shutil
import subprocess
import types

import pytest

import agent_tools


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_native_source_frames_come_from_the_original_at_its_width(tmp_path, monkeypatch):
    orig = str(tmp_path / "orig.mp4")
    proxy = str(tmp_path / "proxy.mp4")
    for path, size in ((orig, "1280x720"), (proxy, "320x180")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=s={size}:r=30:d=2", "-c:v", "libx264",
                        "-preset", "ultrafast", path], check=True, capture_output=True)
    delivered = {}

    def deliver(ctx, frames, labels, question, subject, provenance=None, separate=False):
        delivered.update(frames=frames, subject=subject, separate=separate)
        return "ok"
    monkeypatch.setattr(agent_tools, "_deliver_frames", deliver)
    monkeypatch.setattr(agent_tools, "_original_local", lambda ctx: orig)
    ctx = types.SimpleNamespace(
        workdir=str(tmp_path), duration=2.0, index={"video": {"width": 1280, "height": 720}},
        clamp=lambda t: min(max(float(t), 0.0), 2.0), proxy_path=lambda: proxy,
        latest_edl=lambda: {"json": {}})
    assert agent_tools.look_at(ctx, times=[1.0], native_resolution=True) == "ok"
    out = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                   "-show_entries", "stream=width", "-of", "csv=p=0",
                                   delivered["frames"][0]]).decode().strip()
    assert out == "1280"
    assert delivered["separate"] is True
    assert "native size (1280 px wide, from the original upload" in delivered["subject"]
    # without the flag: the working-size proxy, as before
    delivered.clear()
    agent_tools.look_at(ctx, times=[1.5])
    out = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                   "-show_entries", "stream=width", "-of", "csv=p=0",
                                   delivered["frames"][0]]).decode().strip()
    assert out == "320"

"""A short range is searched on dense frames from the footage itself (p6930,
#2559: a 72 s game run was searched on stills about 1 s apart, so the falls
and the landed jumps between two samples could not be told apart)."""
import json
import os
import shutil
import subprocess

import pytest
from PIL import Image

import agent_tools


class _Ctx:
    def __init__(self, workdir, proxy):
        self.workdir = str(workdir)
        self.duration = 12.0
        self.index = {"video": {"duration": 12.0}, "tile_step_s": 1.0,
                      "tile_keys": ["tiles/1/tile_000.jpg", "tiles/1/tile_001.jpg",
                                    "tiles/1/tile_002.jpg"]}
        self.job = {}
        self.editing_metrics = {}
        self._proxy = proxy

    def proxy_path(self):
        return self._proxy


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_a_quarter_second_event_between_the_indexed_samples_is_found(monkeypatch, tmp_path):
    proxy = str(tmp_path / "proxy.mp4")
    # grey footage with a red event at 5.25-5.5 s: between the 1 s samples
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=gray:s=320x180:r=30:d=12", "-vf",
                    "drawbox=color=red:t=fill:enable='between(t,5.25,5.49)'",
                    "-c:v", "libx264", "-preset", "ultrafast", proxy],
                   check=True, capture_output=True)
    looked = []

    def ask(prompt, paths, **kwargs):
        # the model's eye, measured: which tiles of the 4-across sheet are red
        sheet = Image.open(paths[0]).convert("RGB")
        n = int(kwargs["image_names"][0].split()[-1]) - 1
        looked.append(n)
        hits = []
        for i in range(16):
            x, y = (i % 4) * 320 + 160, (i // 4) * 262 + 120
            if y >= sheet.height:
                break
            r, g, b = sheet.getpixel((x, y))
            if r > 180 and g < 90:
                hits.append({"time": round((n * 16 + i) * 0.25, 2),
                             "confidence": "high", "evidence": "red event"})
        return json.dumps(hits)
    monkeypatch.setattr(agent_tools.storage, "download_to",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("tiles read")))
    monkeypatch.setattr(agent_tools.llm, "vision_available", lambda: True)
    monkeypatch.setattr(agent_tools.llm, "ask_vision", ask)
    monkeypatch.setattr(agent_tools.llm, "get_recorder", lambda: None)
    out = agent_tools.find_visual_moments(_Ctx(tmp_path, proxy), "the red flash")
    assert "frame spacing 0.25s" in out, out
    assert "@5.25s" in out, out
    assert sorted(looked) == [0, 1, 2]           # 48 frames, 16 to a sheet

from types import SimpleNamespace as NS

from PIL import Image
import media
import agent_tools
from tools_ext.finish_tools import _frames


def test_samples_actual_retimed_insert_and_one_frame_window(monkeypatch, tmp_path):
    calls = []
    def sample(path, t, dst, **kw):
        calls.append((path, t))
        Image.new("RGB", (2, 2)).save(dst)
    monkeypatch.setattr(media, "frame_at", sample)
    monkeypatch.setattr(agent_tools, "_asset_local_path", lambda ctx, asset: "insert")
    ctx = NS(project_id=1, db=NS(run=lambda *a: {"fps": 25}), workdir=tmp_path,
             index={}, proxy_path=lambda: "main")
    edl = {"keep": [[1, 5]], "inserts": [{"id": "i", "kind": "video", "asset_key": "clip",
            "at_output_s": 0, "duration_s": 1.97, "source_start_s": 1.5, "rate": .5}]}
    frames = _frames(ctx, edl, [.100, .101, 2.97])
    assert len(frames) == 2
    assert calls == [("insert", 1.52), ("main", 2)]

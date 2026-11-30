"""Exercise the normal timing promotion and the native alternative selection."""
import json
import subprocess
from pathlib import Path

import numpy as np
import wf3
import voice  # sets the native narration module path
import voice_joins
from test_timing import _ctx, _sc


def test_reader_clock_survives_alignment_failure(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    ctx.tmp = str(tmp_path)
    clock = tmp_path/"words.json"
    clock.write_text('{"words":[{"w":"the","start":0.12,"end":0.2}]}')
    original = clock.read_bytes()
    monkeypatch.setattr(wf3.PX, "narrate", lambda *a, **kw: dict(words=str(clock), wav="source.wav"))

    def unavailable(argv, **kwargs):
        assert Path(kwargs["env"]["VALMERA_CTC_MODELS"]).is_absolute()
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", unavailable)
    result = wf3.narrate_script(ctx, _sc(), str(tmp_path))
    assert Path(result["words"]).read_bytes() == original


def test_native_alternate_compares_both_neighbor_registers(monkeypatch):
    monkeypatch.setattr(voice_joins.measure, '_f0_med', lambda x, sr: np.median(x))
    def take(left, right):
        return dict(_sr=100, _x=np.r_[np.full(150, left), np.full(150, right)])
    expected = [120, 160]
    assert voice_joins.native_edge_cost(take(120, 160), expected) == 0
    assert voice_joins.native_edge_cost(take(100, 160), expected) > 0
    assert voice_joins.native_edge_cost(take(120, 140), expected) > 0

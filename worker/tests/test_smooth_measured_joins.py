from unittest.mock import Mock

import numpy as np
import pytest

from renderer import _same_join_picture
from tools_ext import punctuation_tools as pt


def test_blend_only_for_aligned_detail_with_a_small_tonal_step():
    frame = np.random.default_rng(17).integers(15, 220, (192, 288, 3), dtype=np.uint8)
    for other, expected in ((frame, False), (frame + 18, True),
                            (np.roll(frame, 15, axis=1), False), (255-frame, False)):
        a, b = Mock(), Mock()
        a.read.return_value = True, frame
        b.read.return_value = True, other
        assert _same_join_picture(a, 2., 4., incoming=b, blend=True) is expected


def test_beat_and_short_neighbors_remain_hard(monkeypatch):
    import renderer
    ctx = Mock(index={})
    edl = {"keep": [[0, 3], [5, 8], [10, 10.5], [13, 16], [20, 23]]}
    targets = [(t, 1, {}) for t in (3., 6., 6.5, 9.5)]
    monkeypatch.setattr(pt, "_music_moments", lambda *a: ([(3.02, 1, {})], None))
    monkeypatch.setattr(renderer, "_join_capture", lambda path: Mock())
    compare = Mock(return_value=True)
    monkeypatch.setattr(renderer, "_same_join_picture", compare)
    assert pt._smooth_durations(ctx, edl, targets, 30, .3) == {9.5: pytest.approx(4/30)}
    assert compare.call_count == 1


def test_range_replaces_only_its_global_dip_and_writes_once(monkeypatch):
    import agent_tools
    import shutil
    from schemas import default_edl
    from w0c_support import tool_context
    edl = default_edl(12)
    edl.update(keep=[[0, 3], [4, 7], [8, 11]],
               effects={"transition": {"style": "dip_black", "scope": "every_cut",
                                       "duration_s": .2}})
    ctx, _ = tool_context(edl, duration=12)
    try:
        monkeypatch.setattr(pt, "_smooth_durations", lambda *args: {})
        monkeypatch.setattr(pt, "_supported", lambda *_: None)
        before = ctx.latest_edl()["version"]
        agent_tools.set_transitions(ctx, "smooth", scope="every_cut", start=2, end=4)
        saved = ctx.latest_edl()
        assert saved["version"] == before + 1
        assert saved["json"]["effects"]["transition"]["junctions"] == [1]
    finally:
        shutil.rmtree(ctx.workdir)

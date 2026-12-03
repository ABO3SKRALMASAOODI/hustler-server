"""p6494 (#2245): a 401 s slideshow whose 197 scene spans carry dissolves.
Every cut_output_range collapsed the spans to one segment (cut_audio's
refine_keep joined spans that only touched) and silently dropped the 196
dissolves, which the agent then re-set each time."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import agent_tools                                            # noqa: E402
import cut_audio                                              # noqa: E402
from schemas import default_edl                               # noqa: E402
from test_cut_output_range import _Ctx                        # noqa: E402


def _slideshow():
    e = default_edl(40.0)
    e["keep"] = [[float(i * 2), float(i * 2 + 2)] for i in range(20)]
    e["fx"] = [{"id": f"jn{i}", "type": "junction", "stage": "junction",
                "at": float(i * 2), "style": "dissolve", "duration_s": 0.5,
                "device": "xfade", "bind": {"on": "cut", "ref": float(i * 2)}}
               for i in range(1, 20)]
    e["music"] = [{"storage_key": "music/1/song.mp3", "start": 0.0,
                   "end": 40.0}]
    ctx = _Ctx(e, duration=40.0)
    ctx.index["shots"] = [{"start": float(i * 2), "end": float(i * 2 + 2)}
                          for i in range(20)]
    return ctx


def test_cut_output_range_keeps_the_scene_spans_and_their_dissolves():
    ctx = _slideshow()
    out = agent_tools.cut_output_range(ctx, 37.0, 40.0)
    assert out.startswith("EDL"), out
    keep = ctx._edl["keep"]
    assert len(keep) == 19 and keep[-1] == [36.0, 37.0]
    ats = [f["at"] for f in ctx._edl["fx"] if f["type"] == "junction"]
    assert ats == [float(i * 2) for i in range(1, 19)]


def test_refine_keep_joins_only_overlap():
    merged, _m, _c = cut_audio.refine_keep([[0, 2], [2, 4], [3.5, 6]], [],
                                           10.0)
    assert merged == [[0, 2], [2, 6]]

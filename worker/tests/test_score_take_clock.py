"""A view of the stretch the spine is playing runs on the take's clock (p6337, round 6).

Three views of the walk started 0.7-1.0 s behind the base under them, so the same steps played twice.
"""
from types import SimpleNamespace

from score.compiler import on_the_take_clock


def _ctx():
    found = []
    # programme frames 0-75 play source 9.6-12.1 at 30 fps; frames 75-150 play 18.6-21.1
    spine = [{"f": [0, 75], "src": [9.6, 12.1]}, {"f": [75, 150], "src": [18.6, 21.1]}]
    return SimpleNamespace(spine=spine, fps=30.0, find=found.append, found=found)


def _view(t0, t1=None):
    return {"kind": "main", "asset": "main", "sync": False, "t0": t0, "t1": t1, "_view": "v2"}


def test_a_view_of_the_stretch_under_it_continues_the_clock_instead_of_replaying_it():
    ctx = _ctx()
    ref = on_the_take_clock(ctx, _view(9.49, 10.5), 27, 57)     # a cut at 0.9 s into the stretch
    assert abs(ref["t0"] - 10.5) < 1e-6 and ref["t1"] >= ref["t0"] + 1.0
    assert ref["_view"] == "v2" and ctx.found


def test_a_view_of_another_moment_is_left_alone():
    ctx = _ctx()
    ref = _view(30.0, 31.0)
    assert on_the_take_clock(ctx, ref, 27, 57) is ref
    assert on_the_take_clock(ctx, _view(18.64), 27, 57)["t0"] == 18.64    # the next stretch, not this one


def test_the_voice_and_the_take_on_its_clock_are_untouched():
    ctx = _ctx()
    sync = {"kind": "main", "asset": "main", "sync": True}
    assert on_the_take_clock(ctx, sync, 27, 57) is sync
    now = _view(10.5)
    assert on_the_take_clock(ctx, now, 27, 57) is now

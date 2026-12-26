"""taste's moments and the compiler's shown moments are two lists (p6889, q1224-land-fc).

The compiler kept the moments it had shown in `ctx._moments`, which taste uses as its cache of the seconds where
something happens. Whichever ran second read the other's values: the Director fell to the chain on
"unsupported operand type(s) for -: 'float' and 'tuple'" and the film became one plain crop of the upload.
"""
from types import SimpleNamespace

from score import taste
from score.compiler import moment_used, on_the_take_clock


def _ctx():
    found = []
    spine = [{"f": [0, 75], "src": [9.6, 12.1]}, {"f": [75, 150], "src": [18.6, 21.1]}]
    return SimpleNamespace(spine=spine, spine_talk=[False, False], index={"shots": [], "perception": {"beats": [3.0]}},
                           fps=30.0, find=found.append, found=found,
                           kshots={1: (0.0, 9.0), 2: (9.0, 40.0)},
                           perc={"events": [{"t": 5.5}], "audio": {"onsets": [7.25]}})


def _view(t0, t1=None):
    return {"kind": "main", "asset": "main", "sync": False, "t0": t0, "t1": t1, "_view": "v2"}


def test_taste_first_then_the_compiler():
    ctx = _ctx()
    seconds = list(taste._moments(ctx))
    assert seconds == [0.0, 3.0, 5.5, 7.25, 9.0]
    assert moment_used(ctx, 30.0, 31.0) is False             # taste's floats are not shown moments
    ref = _view(30.0, 31.0)
    assert on_the_take_clock(ctx, ref, 27, 57) is ref          # another moment: recorded as shown
    assert moment_used(ctx, 30.0, 31.0) is True
    assert taste._moments(ctx) == seconds                      # taste's seconds are untouched


def test_the_compiler_first_then_taste():
    ctx = _ctx()
    ref = _view(30.0, 31.0)
    assert on_the_take_clock(ctx, ref, 27, 57) is ref
    assert moment_used(ctx, 30.0, 31.0) is True
    seconds = taste._moments(ctx)
    assert all(isinstance(t, float) for t in seconds)          # never a (t0, t1) pair
    assert any(abs(t - 5.4) <= taste.MOMENT_S for t in seconds)

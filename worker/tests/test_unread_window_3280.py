"""#3280 / #787 (job 147108): a 4K final with still cutaways was killed at
12 GB and went out without its effects. The cutaway kept an unread copy of the
programme, which pulled it ahead of the encoder up to the window."""
import types

import finish


def graph(build):
    parts, n = [], iter(range(99))
    ctx = types.SimpleNamespace(parts=parts, fps=30.0, W=640, H=360,
                                uid=lambda p="u": f"{p}{next(n)}")
    out = finish.window_composite(ctx, "vc", [(900, 960)], build, uid="w")
    return out, ";".join(parts)


def test_a_replaced_window_leaves_no_copy_of_the_programme():
    def replace(parts, src, uid):
        parts.append(f"[{src}]nullsink")
        parts.append("[3:v]null[clip]")
        return "clip"
    out, g = graph(replace)
    assert "nullsink" not in g and "split" not in g and "[wi]" not in g
    assert g.startswith("[vc]null[wa];[3:v]null[clip];[clip]")
    assert "[wa][ww]overlay" in g and out == "wo"


def test_a_window_that_reads_its_frames_keeps_its_branch():
    def tint(parts, src, uid):
        parts.append(f"[{src}]negate[neg]")
        return "neg"
    _out, g = graph(tint)
    assert "[vc]split[wa][wb]" in g and "[wi]negate[neg]" in g

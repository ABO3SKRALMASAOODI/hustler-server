"""A long programme cut into hundreds of pieces of one source must not render
at a crawl (ticket #2494, project 6777: 525 shot pieces of a 74 min podcast,
`split=525` + trims twice, the draft preview ran at 0.49x realtime for over
two hours while the agent waited turn after turn). `_graph_args` routes such
splits through `segment`/`asegment`, which hand each frame to one output, and
the rendered picture and sound stay bit-identical."""

import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import renderer                                            # noqa: E402


def _pieces(n, dur, gap=0.0, frames=False):
    """[0:v]split=n -> trims -> concat, optionally with gaps between pieces."""
    step = dur / n
    v, a = [], []
    for i in range(n):
        s, e = i * step, (i + 1) * step - gap
        if frames:
            v.append(f"[vin{i}]trim=start_frame={int(s * 25)}:end_frame="
                     f"{int(e * 25)},setpts=PTS-STARTPTS[v{i}]")
        else:
            v.append(f"[vin{i}]trim=start={s:.3f}:end={e:.3f},"
                     f"setpts=PTS-STARTPTS[v{i}]")
        a.append(f"[ain{i}]atrim=start={s:.6f}:end={e:.6f},"
                 f"asetpts=PTS-STARTPTS[a{i}]")
    head = [f"[0:v]split={n}" + "".join(f"[vin{i}]" for i in range(n)),
            f"[0:a]asplit={n}" + "".join(f"[ain{i}]" for i in range(n))]
    tail = ["".join(f"[v{i}][a{i}]" for i in range(n))
            + f"concat=n={n}:v=1:a=1[vout][aout]"]
    return ";".join(head + v + a + tail)


def test_contiguous_pieces_become_segments():
    g = renderer._route_splits(_pieces(20, 10.0))
    assert "split=" not in g.replace("segment=", "")
    assert g.startswith("[0:v]segment=timestamps=0.500|1.000|")
    assert "[0:a]asegment=timestamps=0.500000|" in g
    # the last piece's end closes the stream; what follows it is discarded
    assert g.count("nullsink") == 2


def test_frame_trims_count_from_their_own_segment():
    g = renderer._route_splits(_pieces(20, 8.0, frames=True))
    assert "[0:v]segment=frames=10|20|" in g
    assert "[vin3]trim=end_frame=10,setpts=PTS-STARTPTS[v3]" in g
    assert "start_frame" not in g


def test_gaps_go_to_a_sink():
    g = renderer._route_splits(_pieces(20, 10.0, gap=0.1))
    # each gap between pieces is its own discarded output
    assert g.count("[0:v]segment=") == 1 and g.count("nullsink") >= 20


def test_overlapping_or_shared_outputs_are_left_alone():
    small = _pieces(4, 4.0)
    assert renderer._route_splits(small) == small          # below the floor
    over = _pieces(20, 10.0).replace("trim=start=0.500:", "trim=start=0.400:")
    assert "[0:v]split=20" in renderer._route_splits(over)
    tap = _pieces(20, 10.0).replace("[0:v]split=20", "[0:v]split=21[extra]",
                                    1) + ";[extra]nullsink"
    assert "[0:v]split=21" in renderer._route_splits(tap)


def test_quoted_semicolons_survive():
    g = _pieces(20, 10.0) + ";[vout]lutrgb=r='st(0,val);ld(0)'[vq]"
    out = renderer._route_splits(g)
    assert "lutrgb=r='st(0,val);ld(0)'[vq]" in out


def test_graph_args_routes_the_split(tmp_path):
    args = renderer._graph_args(_pieces(20, 10.0), str(tmp_path))
    graph = args[-1] if args[-2] == "-filter_complex" else open(args[-1]).read()
    assert "[0:v]segment=" in graph


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("gap,frames", [(0.0, False), (0.13, False),
                                        (0.0, True)])
def test_render_is_identical(tmp_path, gap, frames):
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=25", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000", "-t", "12",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
                    "-c:a", "pcm_s16le", "-shortest", str(tmp_path / "s.mov")],
                   check=True)
    src = tmp_path / "s.mov"
    old = _pieces(24, 12.0, gap=gap, frames=frames)
    new = renderer._route_splits(old)
    assert new != old

    def md5s(graph):
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(src), "-filter_complex",
             graph, "-map", "[vout]", "-map", "[aout]",
             "-f", "framemd5", "-"], check=True, capture_output=True,
            text=True)
        return [ln for ln in out.stdout.splitlines()
                if ln and not ln.startswith("#")]

    before, after = md5s(old), md5s(new)
    assert len(before) > 200 and after == before

"""A source credit on black is the film's own picture, not a black tail (p5717, gate R3)."""
import subprocess
import time

import render_qc


def _clip(path, tail):
    # 2 s of picture, then 1 s of black, then 1 s of `tail` (a small credit on black, or black).
    card = ("drawbox=x=1350:y=1000:w=170:h=10:color=white@1:t=fill,"
            "drawbox=x=1350:y=1016:w=120:h=4:color=white@1:t=fill") if tail == "credit" else "null"
    subprocess.run(["ffmpeg", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=25:d=2",
                    "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=25:d=1",
                    "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=25:d=1",
                    "-filter_complex", f"[2:v]{card}[t];[0:v][1:v][t]concat=n=3:v=1:a=0[v]",
                    "-map", "[v]", "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=120)
    return str(path)


def test_a_small_credit_on_black_is_not_a_black_tail(tmp_path):
    credit = _clip(tmp_path / "credit.mp4", "credit")
    black = _clip(tmp_path / "black.mp4", "black")
    deadline = time.monotonic() + 120
    assert render_qc._ends_on_card(credit, 4.0, 1920, 1080, 25.0, deadline)
    assert not render_qc._ends_on_card(black, 4.0, 1920, 1080, 25.0, deadline)
    plan_ = {"fps": 25.0, "W": 1920, "H": 1080, "program_s": 4.0}
    rows = [("black", 2.0, 4.0)]
    assert render_qc.black_tail(credit, plan_, deadline, stall_rows=rows) is None
    assert render_qc.black_tail(black, plan_, deadline, stall_rows=rows) is not None


def test_the_black_before_a_source_credit_is_not_a_stall(tmp_path):
    credit = _clip(tmp_path / "credit.mp4", "credit")
    black = _clip(tmp_path / "black.mp4", "black")
    deadline = time.monotonic() + 120
    plan_ = {"fps": 25.0, "W": 1920, "H": 1080, "program_s": 4.0}
    assert not [r for r in render_qc.boundary_stall(credit, plan_, deadline) if r[0] == "black"]
    assert [r for r in render_qc.boundary_stall(black, plan_, deadline) if r[0] == "black"]

"""q1228 cause 3 (p6949, p6950, p6948; #1239, #1898, #3703): first-cut titles, labels and captions on the subject.

Measured on production's index: p6949's span had one face sample, with no face (a drawn character); p6950 had 64
samples, no face, and text boxes only on the hotbar, so its menus were neither face nor text; p6948's face was seen.
"""
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import keepout  # noqa: E402
import media  # noqa: E402
import motion_tools  # noqa: E402
import subject_look  # noqa: E402
import score.compiler as C  # noqa: E402

EYES = [0.30, 0.10, 0.70, 0.45]
MENU = [0.05, 0.40, 0.75, 0.95]      # an inventory: over a quarter of the frame


def _vision(calls):
    def look(prompt, frames, **kw):
        calls.append((prompt, list(frames), kw))
        n = len(frames)
        rows = ",".join(f'{{"frame": {i + 1}, "boxes": [{{"kind": "face", "box": {EYES}}}, '
                        f'{{"kind": "panel", "box": {MENU}}}]}}' for i in range(n))
        return '{"frames": [' + rows + "]}"
    return look


@pytest.fixture
def ctx(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg grabs the frames")
    src = tmp_path / "proxy.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x180:r=10:d=20",
                    "-pix_fmt", "yuv420p", str(src)], check=True, timeout=60)
    index = {"video": {"duration": 20.0, "width": 320, "height": 180},
             "spatial": {"samples": [{"t": 4.0, "faces": [], "text": [[0.3, 0.85, 0.7, 0.95]]}]}}
    return NS(index=index, workdir=str(tmp_path), proxy_path=lambda: str(src), has_main_video=True)


def test_a_blind_stretch_is_looked_at_once_and_its_subjects_join_the_samples(ctx):
    calls = []
    rep = subject_look.see(ctx, [[2.0, 12.0]], vision=_vision(calls))
    assert rep["looked"] and rep["faces"] == 8 and rep["panels"] == 8 and len(calls) == 1
    assert len(calls[0][1]) == 8 and calls[0][2]["purpose"] == "subject_look"
    vis = [s for s in ctx.index["spatial"]["samples"] if s.get("seen_by") == "vision"]
    assert len(vis) == 8 and all(2.0 <= s["t"] <= 12.0 for s in vis)
    assert vis[0]["faces"] == [EYES] and vis[0]["text"] == [MENU]
    assert not [p for p in os.listdir(ctx.workdir) if p.startswith("subject_")]       # its frames are deleted
    near = subject_look.boxes_near(ctx.index, vis[3]["t"] + 0.2)
    assert tuple(EYES) in near and tuple(MENU) in near
    # the same stretch is not looked at twice, and a stretch where a face is seen is never looked at
    assert subject_look.see(ctx, [[2.0, 12.0]], vision=_vision(calls))["looked"] is False and len(calls) == 1
    seen = NS(index={"spatial": {"samples": [{"t": 5.0, "faces": [[0.4, 0.1, 0.6, 0.4]]}]}},
              workdir=ctx.workdir, proxy_path=ctx.proxy_path)
    assert subject_look.see(seen, [[0.0, 10.0]], vision=_vision(calls))["looked"] is False and len(calls) == 1


def test_no_answer_leaves_the_index_as_it_was(ctx):
    before = [dict(s) for s in ctx.index["spatial"]["samples"]]
    rep = subject_look.see(ctx, [[0.0, 10.0]], vision=lambda *a, **k: None)
    assert rep["looked"] is False and ctx.index["spatial"]["samples"] == before


def test_the_title_keep_out_measures_a_drawn_face_the_detectors_miss(ctx, monkeypatch):
    subject_look.see(ctx, [[0.0, 6.0]], vision=_vision([]))
    monkeypatch.setattr(keepout, "detect_faces", lambda fp: [])
    monkeypatch.setattr(media, "frame_at", lambda src, t, fp, width=480: open(fp, "wb").close())
    measure = motion_tools._face_measure(ctx)
    got = measure(1.2)
    assert got and tuple(EYES) in [tuple(b) for b in got]


def test_the_directors_type_clearance_sees_a_game_menu(ctx):
    subject_look.see(ctx, [[0.0, 6.0]], vision=_vision([]))
    t = [s for s in ctx.index["spatial"]["samples"] if s.get("seen_by") == "vision"][1]["t"]
    cctx = NS(perc={"text": []}, index=ctx.index, faces=[])
    text, _faces = C.seen_rows(cctx, "main", t)
    assert MENU in text


def test_a_label_keeps_one_ink_through_one_scene(monkeypatch):
    """p6950: "04 bucket" black at 14.7 s, white at 15.0 s; the detector had put a cut inside one scene."""
    shots = [{"f": [0, 30], "pic": "main"}, {"f": [30, 60], "pic": "main"}]
    added = []
    cctx = NS(dur_f=60, governed=True, dna={"ink": "#FFFFFF"}, shots=shots, own={}, assets={}, items=[],
              add=added.append, fps=30)
    # bright ground for the first half, mid-grey for the second: per shot, dark then light
    monkeypatch.setattr(C, "under_rect", lambda c, s, f, rect: (0.75, 0.95) if f < 30 else (0.35, 0.6))
    C.place_word(cctx, "lab.04", "bucket", {"px": 40}, 0.5, 0.5, 0, 60, None, "label", region=[0.4, 0.45, 0.6, 0.5])
    inks = {it["ink"] for it in added}
    assert len(inks) == 1, added

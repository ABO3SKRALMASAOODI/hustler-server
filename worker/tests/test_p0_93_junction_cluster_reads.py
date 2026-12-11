"""#93 P0 (p6743): a 70 s cut of an 86-minute source with dissolves decoded
the whole source on every draft (7-14 min a preview), because any junction
with source handles turned the bounded per-cluster reads off. The handles now
read from the cluster that holds their span; the programme is unchanged."""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import renderer  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None,
                                  reason="ffmpeg not installed")


def _junction(at, hold=None):
    return {"at": at, "id": f"jn{at}", "type": "junction", "stage": "junction",
            "style": "dissolve", "device": "junction_dissolve",
            "duration_s": 0.3, "hold": hold,
            "bind": {"on": "cut", "ref": at, "rhythm": None, "offset_f": 0}}


EDL = {"keep": [[8.0, 10.0], [11.0, 12.5], [45.0, 47.0], [88.0, 90.0]],
       "fx": [_junction(2.0), _junction(3.5), _junction(5.5, hold=True)]}


def test_junction_edits_widen_cluster_windows():
    assert renderer._has_junction_fx(EDL)
    assert not renderer._has_junction_fx({"keep": EDL["keep"]})


def _render_cmds(tmp_path, monkeypatch, src, edl):
    index = {"words": [], "sentences": [], "silences": [], "video": {}}
    commands = {}
    real_run = renderer._render_media_run

    def capture(cmd, **kw):
        if "[adlg]" in cmd:
            return real_run(cmd, **kw)
        cmd = list(cmd)
        for flag in ("-/filter_complex", "-filter_complex_script"):
            if flag in cmd:
                i = cmd.index(flag)
                with open(cmd[i + 1], encoding="utf-8") as fh:
                    cmd[i:i + 2] = ["-filter_complex", fh.read()]
        commands["cmd"] = [c for c in cmd
                           if c not in ("-progress", "pipe:1", "-nostats")]
        raise StopIteration

    monkeypatch.setattr(renderer, "_render_media_run", capture)
    out = {}
    for gap in (0.0, 20.0):
        monkeypatch.setattr(renderer.config, "KEEP_CLUSTER_GAP_S", gap)
        o = str(tmp_path / f"out_{int(gap)}.mp4")
        work = tmp_path / f"work_{int(gap)}"
        work.mkdir()
        with pytest.raises(StopIteration):
            renderer.render_edl(edl, index, src, o, str(work), preview=True)
        out[gap] = (list(commands["cmd"]), o)
    return out


@needs_ffmpeg
def test_dissolve_handles_read_from_cluster_inputs_identically(
        tmp_path, monkeypatch):
    src = str(tmp_path / "long.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=s=320x180:r=30:d=95", "-f", "lavfi", "-i",
         "sine=frequency=330:sample_rate=48000:duration=95",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "60",
         "-pix_fmt", "yuv420p", "-c:a", "aac", src],
        check=True, capture_output=True, timeout=120)
    runs = _render_cmds(tmp_path, monkeypatch, src, EDL)
    clustered = runs[20.0][0]
    graph = clustered[clustered.index("-filter_complex") + 1]
    assert "fxh" in graph, "the dissolves have source handles"
    assert "[0:v]" not in graph, "the source between clusters is never decoded"
    assert clustered.count("-i") == runs[0.0][0].count("-i") + 3
    digests = []
    for gap in (0.0, 20.0):
        cmd, o = runs[gap]
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)
        frames = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", o, "-map", "0:v", "-f",
             "framemd5", "-"], capture_output=True, text=True,
            check=True).stdout
        audio = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", o, "-map", "0:a", "-f", "md5",
             "-"], capture_output=True, text=True, check=True).stdout
        digests.append(([ln for ln in frames.splitlines()
                         if not ln.startswith("#")], audio))
    assert digests[1][0] == digests[0][0], "every frame identical"
    assert digests[1][1] == digests[0][1], "audio identical"

"""P0 #419: a long programme renders its picture and its sound as two
processes at once (renderer._split_av_render).

Job 145105, a 75-minute draft with 525 keeps, a grade, grain, captions and a
ducked music bed, encoded for 6,320 s on a 2-core box slot: one filtergraph
thread carried the picture and the sound coupled through the programme
concat. The split render must give the same picture, frame for frame and
timestamp for timestamp, and the same sound within a millisecond.
"""
import array
import shutil
import subprocess

import pytest

import config
import media
import renderer
from schemas import validate_edl


def ff(args):
    return subprocess.run(["ffmpeg", "-v", "error", *args], check=True,
                          capture_output=True, timeout=120).stdout


def test_video_prune_feeds_the_programme_concat_silence_of_each_keep():
    graph = ";".join([
        "[0:a]anull[asrc]",
        "[0:v]split=2[vin0][vin1]",
        "[asrc]asplit=2[ain0][ain1]",
        "[vin0]trim=start_frame=0:end_frame=30,setpts=PTS-STARTPTS[v_seg0]",
        "[vin1]trim=start_frame=30:end_frame=45,setpts=PTS-STARTPTS[v_seg1]",
        "[ain0]atrim=start=0:end=1,aresample=48000,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo[a_seg0]",
        "[ain1]atrim=start=1:end=1.5,aresample=48000,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo[a_seg1]",
        "[v_seg0][a_seg0][v_seg1][a_seg1]concat=n=2:v=1:a=1[vc][ac]",
        # a quoted ';' inside an argument is not a chain boundary
        "[vc]lutrgb=r='st(0,val);ld(0)',format=yuv420p[vout]",
        "[ac]loudnorm=I=-14[aout]",
    ])
    out = renderer._prune_graph_to_video(graph, 30)
    assert "lutrgb=r='st(0,val);ld(0)'" in out
    assert "anullsrc=r=48000:cl=stereo,atrim=end_sample=48000" in out
    assert "atrim=end_sample=24000" in out
    assert "[v_seg0][vsil0][v_seg1][vsil1]concat=n=2:v=1:a=1[vc][ac]" in out
    assert out.endswith("[ac]anullsink")
    for gone in ("asplit", "loudnorm", "[0:a]", "aout"):
        assert gone not in out


def test_video_prune_refuses_a_keep_whose_length_it_cannot_read():
    graph = ";".join([
        "[0:v]trim=start=0:end=1[v_seg0]",
        "[0:a]atrim=start=0:end=1,aresample=48000,"
        "aformat=channel_layouts=stereo[a_seg0]",
        "[v_seg0][a_seg0]concat=n=1:v=1:a=1[vout][aout]",
    ])
    with pytest.raises(media.MediaError):
        renderer._prune_graph_to_video(graph, 30)


def _frames(path):
    out = ff(["-i", str(path), "-map", "0:v", "-f", "framemd5", "-"])
    return [tuple(x.strip() for x in (line.split(",")[2], line.split(",")[-1]))
            for line in out.decode().splitlines() if not line.startswith("#")]


def _pcm(path):
    return array.array("f", ff(["-i", str(path), "-map", "0:a", "-ac", "1",
                                "-f", "f32le", "-"]))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_split_render_is_the_combined_render(tmp_path, monkeypatch):
    src = tmp_path / "src.mp4"
    ff(["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=24",
        "-f", "lavfi", "-i", "sine=frequency=300:duration=24",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2",
        "-c:a", "aac", "-shortest", str(src)])
    music = tmp_path / "music.mp3"
    ff(["-f", "lavfi", "-i", "sine=frequency=500:duration=8", str(music)])
    # many short keeps, as a vlog's: odd lengths, so the sound's sample
    # rounding meets the frame clock at the programme concat
    keeps, t = [], 0.0
    for i in range(40):
        d = 0.137 + (i % 7) * 0.083
        keeps.append([round(t, 3), round(t + d, 3)])
        t += d + 0.031
    edl = validate_edl({
        "keep": keeps,
        "captions": [{"start": 1.0, "end": 2.5, "text": "Hola chicos"}],
        "music": [{"id": "m1", "start": 0.0, "end": 20.0, "duck": True,
                   "loop": True, "gain_db": -20.0,
                   "storage_key": "music/1/m.mp3"}],
        "master": {"loudness": "social"},
        "effects": {"grade": "cinematic",
                    "stylize": [{"id": "s1", "kind": "grain",
                                 "intensity": 0.15}]},
    }, duration=24.0).model_dump()
    locals_ = {"music/1/m.mp3": str(music)}
    split_ran = []
    real_split = renderer._split_av_render
    monkeypatch.setattr(renderer, "_split_av_render", lambda *a, **k:
                        split_ran.append(real_split(*a, **k)) or split_ran[-1])
    outs = {}
    for name, threshold in (("combined", 0), ("split", 1)):
        monkeypatch.setattr(config, "SPLIT_AV_RENDER_S", threshold)
        work = tmp_path / name
        work.mkdir()
        out = tmp_path / f"{name}.mp4"
        renderer.render_edl(edl, {}, str(src), str(out), str(work), True,
                            asset_locals=locals_)
        outs[name] = out
    assert split_ran == [True]
    split_frames = _frames(outs["split"])
    assert len(split_frames) > 300
    assert split_frames == _frames(outs["combined"])
    a, b = _pcm(outs["combined"]), _pcm(outs["split"])
    assert abs(len(a) - len(b)) <= 48          # within a millisecond
    assert not list(tmp_path.glob("split.mp4.*"))  # the two passes are gone

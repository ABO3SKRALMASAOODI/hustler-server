"""#2947 p6751 (11 Dec): "recreate this fan edit shot for shot" from the full
film. The model's sampled stills missed the scenes and the agent said they
were not in the movie. Picture match finds every shot of a reference edit in
the long source, in the reference's order, cropped to 9:16, graded and with
text over it, with a measured score."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

import activity  # noqa: E402
import picture_match  # noqa: E402

# the "film": distinct moving scenes, 12 s each, letterboxed 2.39:1 inside 16:9
# (a still picture has no single time to find: the tool reports it as not
# confident, score equal to the runner-up; a self-similar zoom such as a
# Mandelbrot is genuinely the same picture at another time and scale)
SCENES = [("testsrc2=s=640x268:r=25", ""),
          ("testsrc=s=640x268:r=25", "hue=h=60:s=2,rotate=-0.35*t:c=darkgreen"),
          ("testsrc2=s=640x268:r=25", "hue=h=120,rotate=0.25*t:c=black"),
          ("testsrc2=s=640x268:r=25", "vflip,hue=h=300:s=1.5,rotate=0.5*t:c=olive,scale=iw*1.0:ih"),
          ("gradients=s=640x268:r=25:speed=0.25:seed=23:n=5", "rotate=0.3*t:c=maroon"),
          ("testsrc2=s=640x268:r=25", "hflip,hue=s=0,negate,rotate=-0.2*t:c=gray"),
          ("gradients=s=640x268:r=25:speed=0.15:seed=11:c0=red:c1=blue", ""),  # featureless
          ("testsrc=s=640x268:r=25", "rotate=0.4*t:c=navy")]
SCENE_S = 12.0
# the fan edit: (scene, seconds into it, length), out of film order
PICKS = [(5, 3.0, 2.0), (1, 6.0, 1.5), (3, 2.0, 2.5), (6, 4.0, 1.2), (2, 7.0, 2.0)]
FEATURELESS = {6}       # a smooth colour ramp: no picture structure to place it by


def _run(args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("p2947")
    parts = []
    for i, (src, extra) in enumerate(SCENES):
        p = str(d / f"s{i}.mp4")
        _run(["-f", "lavfi", "-t", str(SCENE_S), "-i", src, "-vf",
              (extra + "," if extra else "") + "pad=640:360:0:46:black,format=yuv420p", "-c:v", "libx264",
              "-preset", "ultrafast", "-g", "50", p])
        parts.append(p)
    lst = d / "list.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    film = str(d / "film.mp4")
    _run(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", film])
    clips = []
    for k, (sc, at, ln) in enumerate(PICKS):
        c = str(d / f"r{k}.mp4")
        # a 9:16 crop of the picture, zoomed, graded, with text over it
        _run(["-ss", str(sc * SCENE_S + at), "-t", str(ln), "-i", film, "-vf",
              "crop=150:268:245:46,scale=540:960,eq=contrast=1.25:brightness=0.06:saturation=1.4,"
              "drawbox=x=60:y=420:w=420:h=90:color=white@0.8:t=fill,format=yuv420p",
              "-r", "25", "-c:v", "libx264", "-preset", "ultrafast", c])
        clips.append(c)
    (d / "rl.txt").write_text("".join(f"file '{c}'\n" for c in clips))
    ref = str(d / "ref.mp4")
    _run(["-f", "concat", "-safe", "0", "-i", str(d / "rl.txt"), "-c", "copy", ref])
    return film, ref


def test_every_reference_shot_is_found_in_order(media, monkeypatch):
    film, ref = media
    monkeypatch.setattr(activity, "CHUNK_S", 30.0)
    dur = len(SCENES) * SCENE_S
    idx = list(range(activity.chunk_count(dur)))
    windows = activity.measure_chunks(film, dur, idx, 120.0,
                                      measure_fn=picture_match.measure_window)
    assert sorted(windows) == idx
    frames, times = picture_match.join(windows, idx)
    shots = picture_match.reference_shots(ref, sum(p[2] for p in PICKS))
    assert len(shots) == len(PICKS)
    refs = picture_match._reference_frames(ref, shots)
    rows = picture_match.match(frames, times, refs, shots, ref_aspect=540 / 960,
                               src_aspect=16 / 9)
    for row, (sc, at, ln) in zip(rows, PICKS):
        want = sc * SCENE_S + at
        assert row["source"] is not None
        if sc in FEATURELESS:
            # honest: placed somewhere, but not called a match
            assert not picture_match.confident(row), row
            continue
        assert abs(row["source"][0] - want) <= 1.0, (row, want)
        assert abs((row["source"][1] - row["source"][0]) - ln) < 0.15
        # better than any place more than 5 s away (four test scenes share one
        # test pattern, so the margin is thin here; film shots are distinct)
        assert row["score"] > row["runner_up"], row


def test_a_window_round_trips_through_storage_bytes():
    w = {"version": 1, "fps": 2.0, "t0": 600.0,
         "frames": np.arange(2 * 36 * 64, dtype=np.uint8).reshape(2, 36, 64)}
    back = picture_match.from_bytes(picture_match.to_bytes(w))
    assert back["t0"] == 600.0 and back["fps"] == 2.0
    assert np.array_equal(back["frames"], w["frames"])


def test_a_reference_order_plays_as_listed():
    import agent_tools
    listed = [[63.0, 65.0], [18.0, 19.5], [38.0, 40.5], [31.0, 33.0]]
    base, replays = agent_tools._plan_keep_repeats(listed, as_listed=True)
    played = [base[0]] + [r for _a, r in replays]
    assert played == listed
    # the default keeps today's behaviour exactly
    assert agent_tools._plan_keep_repeats(listed)[0] == sorted(listed)


def test_the_agent_can_reach_it():
    import agent_tools
    assert "match_reference_shots" in agent_tools.TOOLS
    assert "play_as_listed" in json_props(agent_tools.TOOLS["keep_segments"])


def json_props(spec):
    import json
    return json.dumps(spec[2])

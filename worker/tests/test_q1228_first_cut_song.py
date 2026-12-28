"""q1228 cause 2 (p6952, #3709, #3710): the first cut breaks the song and hides that the upload is mostly blank.

The first cut of an 84 s song edit moved source 4.0-5.6 s to the front with its sound, so the song played 4.0-5.6 s
and then started again from 0. After "get the old clips back" (a first turn had changed nothing) that piece and the
nine first-cut overlays stayed. About 70 s of the upload is alternating black and white frames; nothing said so.
"""
import json
import os
import shutil
import subprocess
import sys
import wave
from types import SimpleNamespace as NS

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_loop  # noqa: E402
import media  # noqa: E402
import request_contract  # noqa: E402
from score import bed, film, lower  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg decodes the test media")


def _source(path, dur=12.0, blank_from=None):
    """A test upload: a rising tone (so a sample says where in the song it is) over noise, optionally blank
    (black and white frames alternating) from ``blank_from``."""
    vf = "noise=alls=60:allf=t"
    if blank_from is not None:
        vf += (f",geq=lum='if(gte(T,{blank_from}),if(eq(mod(N,2),0),0,255),lum(X,Y))'"
               f":cb='if(gte(T,{blank_from}),128,cb(X,Y))':cr='if(gte(T,{blank_from}),128,cr(X,Y))'")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=gray:s=160x90:r=10:d={dur}",
                    "-f", "lavfi", "-i", f"aevalsrc='sin(2*PI*(200+40*t)*t)':s=48000:d={dur}",
                    "-vf", vf, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True, timeout=60)


def _first_cut_edl():
    return {"keep": [[0.0, 4.0], [5.6, 6.5], [9.0, 11.6]],
            "inserts": [{"id": "spine0", "asset_key": "main", "kind": "video", "at_output_s": 0.0,
                         "duration_s": 1.6, "source_start_s": 4.0}]}


@needs_ffmpeg
def test_a_moved_opening_brings_only_its_picture_and_the_song_plays_from_its_start(tmp_path):
    src = tmp_path / "source.mp4"
    _source(src)
    bed._write(str(tmp_path), {"on": False, "own_track": True, "why": "own"})
    edl, rep = _first_cut_edl(), {}
    bk = lower.Bake(str(tmp_path))
    assert lower.own_song_under(edl, str(tmp_path), bk, 9.1, rep, source=str(src))
    song = edl["music"][0]
    assert song["start"] == 0.0 and song["end"] == 9.1 and song["provenance"] == "user_upload" and not song["duck"]
    assert edl["inserts"][0]["mute"] is True                               # the moved opening: picture only
    assert edl["volume"] == [{"start": 0.0, "end": 11.6, "gain_db": -60.0}]  # the cut sound never doubles the song
    with wave.open(bk.locals[song["storage_key"]]) as w:                   # the song from 0, unbroken, 9.1 s
        n, sr = w.getnframes(), w.getframerate()
        y = np.frombuffer(w.readframes(n), np.int16).reshape(-1, 2)[:, 0].astype(float)
    assert abs(n / sr - 9.1) < 0.05
    head = y[:sr // 5]
    zc = np.count_nonzero(np.diff(np.sign(head)) > 0) / 0.2                # about 200 Hz: the song's own first second
    assert 180 <= zc <= 230, zc


def test_no_moved_piece_or_no_own_track_leaves_the_cut_as_it_was(tmp_path):
    bed._write(str(tmp_path), {"on": False, "own_track": True})
    edl = {"keep": [[0.0, 4.0], [5.6, 6.5]], "inserts": []}
    assert not lower.own_song_under(edl, str(tmp_path), lower.Bake(str(tmp_path)), 4.9, {})
    bed._write(str(tmp_path), {"on": False, "why": "library down"})
    assert not lower.own_song_under(_first_cut_edl(), str(tmp_path), lower.Bake(str(tmp_path)), 9.1, {})


def test_the_own_track_is_recorded_even_without_a_music_library(tmp_path, monkeypatch):
    monkeypatch.setattr(bed, "available", lambda: False)
    per = {"dur": 84.0, "audio": {"rms_db": [-12.0] * 168}}
    bed.prechoose(str(tmp_path), {}, per, {"words": []})
    assert bed._read(str(tmp_path)).get("own_track") is True


def test_the_own_song_survives_a_film_with_no_chosen_bed(tmp_path):
    own = {"id": "song.own", "storage_key": "music/1/own.wav", "start": 0.0, "end": 9.1, "provenance": "user_upload"}
    edl = {"music": [own], "fx": []}
    ctx = NS(director_state={"work": str(tmp_path)})
    film._publish_bed(ctx, None, edl)
    assert edl["music"] == [own]


def test_a_first_turn_that_changed_nothing_has_not_built_on_the_first_cut():
    rows = [{"id": 10, "role": "assistant", "meta": {"kind": "first_cut", "edl_version": 6}},
            {"id": 11, "role": "user", "content": "I wanted the shots on the verses"},
            {"id": 12, "role": "assistant", "meta": {}}]
    origin = request_contract.edit_origin(rows, 13)
    assert origin["customer_requests_since"] == 1 and origin["first_cut_version"] == 6
    first = {"keep": [[0.0, 4.0], [5.6, 6.5], [9.0, 11.6]], "frame": {"mode": "pad_blur", "ratio": "9:16"},
             "inserts": _first_cut_edl()["inserts"], "overlays": [{"id": "ov.b02.s0", "kind": "video"}]}
    writes = []
    c = NS(request_edit_origin=origin, has_main_video=True, versions_written=[], duration=83.633,
           latest_edl=lambda: {"version": 6, "json": first})

    def write(edl, what):
        writes.append(edl)
        c.versions_written.append(7)
        return "EDL v6 -> v7: " + what
    c.write_edl = write
    note = agent_loop._typed_start_from_upload(c, {"start": "upload", "frame": "first_cut", "asks": []}, {"id": 1})
    assert writes and writes[-1]["keep"] == [[0.0, 83.63]]
    assert not writes[-1].get("inserts") and not writes[-1].get("overlays")   # the first cut's additions go with it
    assert "full upload" in note
    # once an edit was made after the first cut, the customer's film is theirs
    writes.clear()
    c.latest_edl = lambda: {"version": 8, "json": first}
    assert agent_loop._typed_start_from_upload(c, {"start": "upload", "asks": []}, {"id": 2}) == "" and not writes


@needs_ffmpeg
def test_blank_stretches_are_measured_and_put_in_front_of_the_editor(tmp_path):
    src = tmp_path / "upload.mp4"
    _source(src, dur=12.0, blank_from=3.0)
    spans = media.blank_stretches(str(src), 12.0)
    assert len(spans) == 1 and abs(spans[0][0] - 3.0) <= 0.3 and spans[0][1] >= 11.7, spans
    line = agent_loop.blank_line({"video": {"duration": 12.0, "blank_spans": spans}})
    assert "BLANK PICTURE" in line and f"{spans[0][0]:.1f}-{spans[0][1]:.1f}s" in line and "reply" in line
    assert media.blank_stretches(str(tmp_path / "missing.mp4")) == []
    assert agent_loop.blank_line({"video": {"duration": 12.0}}) is None


def test_blank_runs_bridge_one_frame_and_drop_flashes():
    flat = [False] * 4 + [True] * 6 + [False] + [True] * 5 + [False] * 4 + [True] * 3
    assert media.blank_runs(flat, 4.0, least_s=2.0) == [[1.0, 4.0]]
    assert json.dumps(media.blank_runs([True] * 10, 4.0)) == "[[0.0, 2.5]]"

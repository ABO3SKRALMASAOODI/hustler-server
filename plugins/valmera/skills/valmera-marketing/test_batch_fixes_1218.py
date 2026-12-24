"""Flaws in the delivered Marketing batch of 17-18 Dec 2026 (the first made with fix-76/77/78/79), fixed at their source
(offline: no model, no stack; the colour measure reads frames made here with ffmpeg).

1. Film 03 printed "22 MIN LATER": the job clock counted seconds a job ran while five recordings shared the machine.
2. The Studio beat was 9-12 s of tiny chat text (analysis progress, the reply, the download banner, unchanged follow-ups).
3. Film 04: one framing for 38 s: the typed sentence never asked for the camera moves the product has.
5. Film 05: sepia and pale tan pictures under full-colour footage were called "colour matched".
6. Five films from three sources: the batch picked the first idea of a style whatever its source.
"""
import os
import subprocess
import sys

import pytest

import studio as S
from test_devices import EDL_B, EXPORT, LIB, UI, UPLOAD
from test_proof import P

D = P.D
FPS = 30
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "_shell"))


# ----------------------------------------------------------------- 1. no time made by contention

def test_film_03s_contended_job_clock_prints_no_time():
    # records/03.json: first_result_work_s 1315.9 on a machine shared with four other recordings (no shared measure)
    assert P.later_label(dict(first_result_s=1326.1, first_result_work_s=1315.9)) is None
    # the clock measured the machine shared for most of it: no time either
    assert P.later_label(dict(first_result_work_s=1315.9, first_result_shared_s=1200.0)) is None
    # the product alone on the machine: its own time
    assert P.later_label(dict(first_result_work_s=170.0, first_result_shared_s=6.0)) == "3 MIN"


def test_the_job_clock_marks_the_seconds_another_recording_shared():
    now = [0.0]

    def jobs(pid):
        return [dict(state="running" if 10 <= now[0] < 110 else "done")]

    def others(pid):                       # another recording's analysis runs from 50 s to 80 s
        return [dict(state="running")] if 50 <= now[0] < 80 else []
    clock = S.JobClock(jobs, lambda: now[0], others=others, busy=lambda: False)
    for t in range(0, 120):
        now[0] = float(t)
        clock.sample(7)
    spans = clock.close()
    assert S.work_seconds(spans, 0.0, 120.0) == 100.0
    assert S.work_seconds(clock.shared, 0.0, 120.0) == 30.0
    assert P.later_label(dict(first_result_work_s=100.0, first_result_shared_s=30.0)) is None


# ----------------------------------------------------------------- 2. the Studio beat: typing, Send, the result

# film 05's two sentences as typed (records/05.json)
TWO = ("Make it a vertical short with bold captions, cut the pauses, and show a lab, a protein and a trial room as he names "
       "each stage End the short before the other speaker's turn starts, on the finished sentence. Also color match the "
       "lab, protein and trial room pictures to the speaker's warm look.")


def test_the_studio_beat_is_about_three_and_a_half_seconds_for_any_sentence():
    for typed in ("Make it a vertical short with bold captions", TWO):
        mk = D.showcase_marks([2.0, 5.4], [0.0, 20.0], len(typed.split()))
        studio_s = (mk["push"][1] - mk["studio"][0]) / FPS
        assert studio_s <= 3.7, f"{len(typed.split())} words: the Studio takes {studio_s:.1f} s"


def test_only_the_composer_and_the_sent_bubble_are_shown_never_the_replies_or_banners():
    typed = "Make it a vertical short with bold captions and cut the pauses"
    n = len(typed.split())
    rows = [dict(box=[0.05, 0.90 - 0.02 * (k // 4), 0.85, 0.95], scroll=0, font=0.04) for k in range(n)]
    ui = dict(UI, typing=[f"type_00_{k:02d}.png" for k in range(n + 1)], fields={"00": dict(text=typed, words=rows)},
              bubble=[0.20, 0.26])
    l1, beats = D.showcase(upload=UPLOAD, export=EXPORT, edl_b=EDL_B, typed=typed, window=[0.0, 18.58], hook=[13.65, 16.45],
                           ui=ui, page=UI["site"], lib=LIB, lead_f=3)
    screens = [it for it in l1["items"] if str(it["id"]).startswith("st.ui")]
    assert screens
    for it in screens:
        crop = it.get("crop")
        assert crop and crop[3] - crop[1] <= 0.12, f"{it['id']} shows {crop}: the reply and banners above the composer"
    last = [it for it in screens if it["id"] == f"st.ui{n:02d}"]
    assert last and last[0]["crop"][1] < 0.90 - 0.02 * ((n - 1) // 4) + 1e-6     # the grown field shown whole
    sent = [it for it in screens if it["id"] == "st.ui_sent"][0]
    assert sent["crop"][1] <= 0.20 and sent["crop"][3] >= 0.26 and sent["crop"][3] - sent["crop"][1] <= 0.08


def test_a_follow_up_that_changed_nothing_is_not_shown():
    rec = dict(asks=[dict(text="Make it a vertical short with bold captions", phase="before_first_result"),
                     dict(text="The pauses between sentences are still there. Please trim every gap", follow_up=True,
                          changed=False)],
               exports=[], upload=dict(file="/x/u.mp4"))
    assert [a["text"] for a in P.shown_asks(rec)] == [rec["asks"][0]["text"]]
    rec["asks"][1]["changed"] = True
    assert len(P.shown_asks(rec)) == 2


# ----------------------------------------------------------------- 3. the camera moves with the speech

def test_the_typed_sentence_asks_for_the_camera_moves_and_the_check_holds_to_them():
    assert "punch" in P.WHOLE_EDIT_ASK
    must = P.whole_edit_must_see([["a lab"]], 1)
    assert any("punch" in x for x in must[0])
    assert len("Make it a vertical short with bold captions, cut the pauses, punch in on his key words, and show a lab, "
               "a protein and a trial room as he names each") <= P.ASK_MAX_CHARS


# ----------------------------------------------------------------- 5. a colour match is measured

def _clip(path, colour_s, sepia_s):
    """colour_s seconds of full-colour bars, then sepia_s seconds of the same bars toned sepia, 1080x1920."""
    ff = P.PX.FF
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", f"smptebars=s=1080x1920:d={colour_s}:r=10",
                    "-f", "lavfi", "-i", f"smptebars=s=1080x1920:d={sepia_s}:r=10",
                    "-filter_complex", "[1]colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131[s];[0][s]concat=n=2:v=1[v]",
                    "-map", "[v]", "-pix_fmt", "yuv420p", path], check=True, timeout=120)


def test_sepia_pictures_under_colour_footage_are_not_called_matched(tmp_path):
    if not os.path.exists(P.PX.FF):
        pytest.skip("no ffmpeg")
    clip = str(tmp_path / "ex.mp4")
    _clip(clip, 2, 2)
    els = [dict(asked="color match the pictures to the speaker's warm look", ask=2, visible=True, how="all warm",
                colour_match=dict(pictures=[[2.2, 3.8]], footage=[[0.2, 1.8]])),
           dict(asked="captions", ask=1, visible=True)]
    out = P.measure_colour_matches(clip, els)
    assert out[0]["visible"] is False and out[0]["colour_measured"]["pictures"] < out[0]["colour_measured"]["footage"]
    assert out[1]["visible"] is True
    same = P.measure_colour_matches(clip, [dict(asked="match", visible=True, colour_match=dict(pictures=[[0.2, 0.9]],
                                                                                             footage=[[1.0, 1.8]]))])
    assert same[0]["visible"] is True
    assert P.delivered_count(dict(elements=out), 2) == 1                           # the film claims the first sentence only


# ----------------------------------------------------------------- 6. one source per film

def test_a_batch_takes_an_unused_source_before_a_used_one():
    import batch_films as B
    todo = [(0, dict(source="hassabis"), None), (1, dict(source="hassabis"), None), (2, dict(source="amodei"), None),
            (3, dict(source="tyson"), None), (4, dict(source="lecun"), None)]
    used, picked = set(), []
    while todo:
        job = B.next_job(todo, "any", used)
        todo.remove(job)
        used.add(job[1]["source"])
        picked.append(job[1]["source"])
    assert picked[:4] == ["hassabis", "amodei", "tyson", "lecun"]                 # four films, four sources
    assert B.next_job([(5, dict(source="x"), "neon")], "neon", {"x"})[0] == 5       # a used source only when none is left


def test_the_pool_holds_at_least_five_sources(monkeypatch):
    pool = [dict(id=c, file=f"/x/{c}.mp4") for c in "abcdefg"]
    got = iter(pool[1:])
    have = [pool[0]]

    def supply(*a, **k):
        s = next(got)
        have.append(s)
        return s
    monkeypatch.setattr(P, "sources", lambda: list(have))
    ctx = type("C", (), dict(log=lambda self, *a: None, workflow="wf2"))()
    assert P.pool_size(5 + 3) >= 5 and P.pool_size(7 + 3) >= 7 and P.pool_size(2 + 3) >= 5
    srcs = P.batch_sources(ctx, pool[:1], P.pool_size(5 + 3), supply=supply)
    assert len({s["id"] for s in srcs}) >= 5

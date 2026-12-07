"""A view of the stretch the spine is playing runs on the take's clock (p6337, round 6).

Three views of the walk started 0.7-1.0 s behind the base under them, so the same steps played twice.
"""
from types import SimpleNamespace

from score.compiler import on_the_take_clock


def _ctx():
    found = []
    # programme frames 0-75 play source 9.6-12.1 at 30 fps; frames 75-150 play 18.6-21.1
    spine = [{"f": [0, 75], "src": [9.6, 12.1]}, {"f": [75, 150], "src": [18.6, 21.1]}]
    return SimpleNamespace(spine=spine, spine_talk=[False, False], index={"shots": []}, fps=30.0, find=found.append, found=found)


def _view(t0, t1=None):
    return {"kind": "main", "asset": "main", "sync": False, "t0": t0, "t1": t1, "_view": "v2"}


def test_a_view_of_the_stretch_under_it_continues_the_clock_instead_of_replaying_it():
    ctx = _ctx()
    ref = on_the_take_clock(ctx, _view(9.49, 10.5), 27, 57)     # a cut at 0.9 s into the stretch
    assert abs(ref["t0"] - 10.5) < 1e-6 and ref["t1"] >= ref["t0"] + 1.0
    assert ref["_view"] == "v2" and ctx.found


def test_a_view_of_another_moment_is_left_alone():
    ctx = _ctx()
    ref = _view(30.0, 31.0)
    assert on_the_take_clock(ctx, ref, 27, 57) is ref
    assert on_the_take_clock(ctx, _view(18.64), 27, 57)["t0"] == 18.64    # the next stretch, not this one


def test_the_voice_and_the_take_on_its_clock_are_untouched():
    ctx = _ctx()
    sync = {"kind": "main", "asset": "main", "sync": True}
    assert on_the_take_clock(ctx, sync, 27, 57) is sync
    now = _view(10.5)
    assert on_the_take_clock(ctx, now, 27, 57) is now


def test_a_view_of_the_speaker_from_his_own_shot_plays_the_words_he_is_saying():
    """p6338: a view from source 102.4 s (another microphone) played over his words from 30.6 s."""
    ctx = _ctx()
    ctx.spine_talk = [True, True]
    face = [[.4, .2, .6, .5]]
    ctx.index = {"shots": [{"start": 0.0, "end": 168.5}],
                 "visual_storyboard": {"evidence": [{"representative_t": 10.0, "faces": face},
                                                    {"representative_t": 102.0, "faces": face}]}}
    ref = on_the_take_clock(ctx, _view(102.4, 103.2), 27, 57)
    assert abs(ref["t0"] - 10.5) < 1e-6


def test_a_view_from_another_shot_under_the_voice_stays_a_cutaway():
    ctx = _ctx()
    ctx.spine_talk = [True, True]
    ctx.index = {"shots": [{"start": 0.0, "end": 50.0}, {"start": 50.0, "end": 168.5}]}
    ref = _view(102.4, 103.2)
    assert on_the_take_clock(ctx, ref, 27, 57) is ref


def test_a_label_with_no_clear_seat_goes_where_it_covers_the_least_print():
    """p6092: with a game dialog filling the frame, HEAL stayed on the dialog's Complete button."""
    from score.compiler import least_covered
    label = [.35, .70, .65, .76]
    dialog = [[.05, .15, .95, .30], [.05, .32, .95, .55], [.10, .66, .90, .80], [.05, .86, .95, .92]]
    dx, dy, left = least_covered(label, dialog, .08, .90)
    moved = [label[0] + dx, label[1] + dy, label[2] + dx, label[3] + dy]
    assert left == 0.0 and not any(moved[1] < q[3] and q[1] < moved[3] and moved[0] < q[2] and q[0] < moved[2] for q in dialog)
    assert least_covered([.35, .56, .65, .62], dialog, .08, .90) is None      # already clear: it stays


def test_a_title_too_tall_for_the_free_band_is_set_smaller_until_it_has_a_clear_seat():
    """p6345: the two-line title above a tall window sat on the window's status rows."""
    from types import SimpleNamespace
    from score import compiler as C
    voices = {"t": {"font": "Anton-Regular.ttf", "px": 160}}
    ctx = SimpleNamespace(voices=voices, W=1080, H=1920)
    members = [{"k": "word", "v": "t", "t": "OBS", "x": .4, "y": .14}]
    window = [[0., .16, 1., .84]]

    def bounds(ms):
        return [min(C.type_rect(ctx, it)[0] for it in ms), min(C.type_rect(ctx, it)[1] for it in ms),
                max(C.type_rect(ctx, it)[2] for it in ms), max(C.type_rect(ctx, it)[3] for it in ms)]
    l1 = {"voices": dict(voices)}
    got = C.fit_smaller(ctx, l1, members, window, .02, .98, bounds)
    assert got is not None and got[0] < 1
    r = bounds(members)
    assert r[3] <= .16 and r[1] >= .02 and members[0]["v"] != "t" and voices["t"]["px"] == 160


def test_over_printed_narration_a_moment_that_prints_another_line_plays_the_line_being_said(monkeypatch):
    """p6329: inserts printed a subtitle the narrator was not saying."""
    from score import compiler as C
    ctx = _ctx()
    ctx.spine_talk = [True, True]
    ctx.index = {"shots": [{"start": 0.0, "end": 10.0}, {"start": 10.0, "end": 200.0}],
                 "spatial": {"samples": [{"t": 74.5, "text": [[.2, .85, .8, .9]]}, {"t": 40.0, "text": []}]}}
    ctx._narration_printed = True
    ref = on_the_take_clock(ctx, _view(74.4, 75.3), 27, 57)
    assert abs(ref["t0"] - 10.5) < 1e-6                      # on the clock: the line being spoken
    wordless = _view(40.0, 40.9)
    assert on_the_take_clock(ctx, wordless, 27, 57) is wordless        # a moment with no line stays a cutaway
    again = on_the_take_clock(ctx, _view(40.0, 40.9), 60, 90)
    assert again["t0"] != 40.0                                          # used once: the second use plays the clock

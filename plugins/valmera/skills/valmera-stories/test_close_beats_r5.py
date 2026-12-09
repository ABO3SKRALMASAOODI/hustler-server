"""Coherence round 5 (9 Dec 2026): the story reel closes on a moving picture and its sound hears the beat sheet.

The independent rater on the round-4 Walkman: the last image before the brand's end card was a static "WENT WITH
YOU." card in rounds 3 and 4 (W20), and the film carried no sound effects. Two causes in the builder: the coda's last
phrase had no picture of its own, so cut_fit printed it as a card and nothing replaced it; and a beat-sheet script
names its payoff only in script["beats"] (the Walkman's payoff segment is a "close" segment), so reading the segment
roles alone gave the sound design no payoff (turn_f None) and the payoff figure no accent.

    $PY -m pytest -q test_close_beats_r5.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(os.path.dirname(HERE), "_shell")]
import reel as R  # noqa: E402
from test_reel import _files, _fit_script, _fit_supply, _words  # noqa: E402

OPEN = "/x/l00_0_s1_11185.mp4"


def _row(a, b, kind, path, **rec):
    return [a, b, kind, None, dict(path=path, **rec)]


def _walkman_tail():
    """The round-4 Walkman's timeline at its two ends (frames at 30 fps, from its beats.json)."""
    return [_row(0, 25, "clip", OPEN, src=[11.2, 12.03], take=[11.2, 16.4], tier="clip", pick_line=0, word_i=0),
            _row(25, 34, "clip", "/x/flop.mp4", src=[3.0, 3.3], take=[3.0, 6.0], tier="clip", pick_line=0, word_i=4),
            _row(34, 65, "clip", OPEN, src=[12.03, 13.06], take=[11.2, 16.4], tier="clip", pick_line=0, word_i=6),
            _row(3044, 3070, "clip", "/x/woman.mp4", src=[1.0, 1.9], take=[0.0, 5.0], tier="clip", pick_line=10, word_i=20),
            _row(3070, 3113, "designed", "spoken:11:0", text="The Walkman only had to play,", tier="missing", fallback=True,
                 pick_line=11, word_i=0, transcribes_voice=True),
            _row(3113, 3128, "clip", "/x/portrait.mp4", src=[2.0, 2.5], take=[0.0, 4.0], tier="callback", pick_line=11, word_i=6),
            _row(3128, 3161, "designed", "spoken:11:9", text="went with you.", tier="missing", fallback=True,
                 pick_line=11, word_i=9, transcribes_voice=True)]


def test_the_film_closes_on_the_opening_picture_moving_not_on_a_word_card():
    timeline, close = R.close_on_moving(_walkman_tail())
    a, b, kind, _name, rec = timeline[-1]
    assert (a, b) == (3128, 3161) and kind == "clip" and rec["path"] == OPEN       # live footage, the opening's picture
    assert rec["tier"] == "callback" and rec["close_callback"] and not rec.get("transcribes_voice")
    lo, hi = rec["take"]
    assert lo <= rec["src"][0] < rec["src"][1] <= hi
    assert abs((rec["src"][1] - rec["src"][0]) - (b - a) / 30) < 0.01               # it plays at its own speed
    assert [r[2] for r in timeline[:-1]] == [r[2] for r in _walkman_tail()[:-1]]   # nothing before the close changes
    assert close["took"] == ["spoken:11:9"] and close["picture"] == OPEN


def test_a_short_last_card_takes_the_cards_before_it_up_to_a_second():
    tail = _walkman_tail()
    tail[-1][0] = 3150                                                    # a 0.4 s last card
    tail[-2][1] = 3150
    tail[-2][2] = "designed"
    tail[-2][4] = dict(path="spoken:11:7", text="and your music", tier="missing", pick_line=11, word_i=7)
    timeline, close = R.close_on_moving(tail)
    assert timeline[-1][2] == "clip" and timeline[-1][1] - timeline[-1][0] >= R.CLOSE_MIN_F
    assert all(r[2] != "designed" for r in timeline[-1:])


def test_a_film_that_already_closes_on_a_picture_or_has_none_keeps_its_close():
    moving = _walkman_tail()[:4]
    assert R.close_on_moving(moving) == (moving, None)
    cards = [_row(0, 40, "designed", "spoken:0:0", text="A", tier="missing"), _row(40, 80, "designed", "spoken:0:3", text="B", tier="missing")]
    assert R.close_on_moving(cards) == (cards, None)


def test_a_beat_sheet_script_names_its_payoff_for_the_sound_and_the_music():
    sc = dict(segments=[dict(beat=b) for b in ("hook", "setup", "setup", "low", "turn", "close", "setup")],
              beats={"hook": 0, "setback": 3, "turn": 4, "payoff": 5, "meaning": 5, "coda": 6})
    assert R.story_beat(sc, "payoff") == 5 and R.story_beat(sc, "setback") == 3 and R.story_beat(sc, "turn") == 4
    older = dict(segments=[dict(beat=b) for b in ("hook", "setup", "low", "turn", "payoff", "close")])
    assert R.story_beat(older, "payoff") == 4 and R.story_beat(older, "setback") == 2
    assert R.story_beat(dict(segments=[dict(beat="setup")]), "payoff") is None


def test_the_reel_hands_its_payoff_and_beats_to_the_sound_design(tmp_path):
    sc = _fit_script(n=6, words=14)
    for s, role in zip(sc["segments"], ("hook", "setup", "setup", "low", "turn", "close")):
        s["beat"] = role                                                  # a beat-sheet script: its payoff is a "close" segment
    sc["beats"] = {"hook": 0, "setback": 3, "turn": 4, "payoff": 5, "meaning": 5}
    for s in sc["segments"]:
        s["phrases"] = [[0, 4], [4, 9], [9, 14]]
    pics, footage = _fit_supply(n_clips=4)
    _files(tmp_path, footage, pics)
    fit = {c["path"]: [i] for i, lst in footage.items() for c in lst}
    fit.update({r["path"]: [0, 1, 2, 3, 4, 5] for lst in pics.values() for r in lst})
    sup = dict(sid="t", words=_words(sc), narration=str(tmp_path / "none.wav"), ffmpeg="ffmpeg", pictures=pics, sounds={},
               footage=[dict(i=i, clips=v) for i, v in footage.items()], fit=fit, fit_verdicts={}, work=str(tmp_path / "fin"))
    l1, beats = R.build(sc, sup, "reel", {})
    assert beats["turn_f"] is not None and beats["turn_by"] == "payoff"             # round 4: None
    roles = {b["role"]: b["f"] for b in l1["sound_beats"]}
    assert set(roles) == {"setback", "turn", "payoff"}
    assert roles["setback"] < roles["turn"] < roles["payoff"] <= beats["turn_f"] + 4


def test_a_long_last_card_keeps_its_words_and_gives_the_close_its_last_moment():
    tail = _walkman_tail()
    tail[-1][0] = 2900                                                    # one card over the whole coda (8.7 s)
    tail[-2:-1] = []
    tail[-2:-1] = []
    timeline, close = R.close_on_moving(tail)
    card, end = timeline[-2], timeline[-1]
    assert card[2] == "designed" and card[4]["text"] == "went with you." and card[:2] == [2900, 3161 - R.CLOSE_MAX_F]
    assert end[2] == "clip" and end[:2] == [3161 - R.CLOSE_MAX_F, 3161] and end[4]["path"] == OPEN

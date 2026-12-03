"""p6494 (#2245): the render report's BLACK TAIL line told the agent to
cut_output_range the black ending while the song the user asked to keep
played under it; cut, restore, cut three times. Under music the outcome is
the last picture held to the end."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import render_qc                                              # noqa: E402


def test_black_under_the_song_is_held_not_cut():
    p = {"fps": 30.0, "music_spans": [[0.0, 401.0]]}
    text = render_qc.black_tail_finding((392.5, 401.0, True), p)
    assert "add_freeze_frame(at_output_s=392.47" in text
    assert "audio_mode='continue'" in text
    assert "cut_output_range" not in text


def test_black_with_no_music_under_it_is_still_cut():
    text = render_qc.black_tail_finding((392.5, 401.0, True),
                                        {"fps": 30.0, "music_spans": []})
    assert "cut_output_range(start=392.50, end=401.00)" in text


def test_music_that_ends_before_the_black_is_not_under_it():
    p = {"fps": 30.0, "music_spans": [[0.0, 392.0]]}
    assert "cut_output_range" in render_qc.black_tail_finding(
        (392.5, 401.0, True), p)


def test_the_plan_carries_the_music():
    assert render_qc._music_spans({"music": [
        {"start": 0, "end": 30}, {"start": 5, "end": 9, "muted": True}]}) \
        == [[0.0, 30.0]]


def test_p6528_three_black_frames_under_a_kept_word_are_held():
    # the edge repair kept 'Plot' whole: end 917.14 -> 917.235 (source),
    # so the programme's last 3 frames are black with the word under them
    p = {"fps": 30.0, "music_spans": [], "tail_words": [[526.6, 526.967]]}
    text = render_qc.black_tail_finding((526.867, 526.967, True), p)
    assert text and "add_freeze_frame(at_output_s=526.67" in text
    assert "a word plays under it" in text


def test_a_short_black_breath_with_no_sound_is_still_not_a_finding():
    p = {"fps": 30.0, "music_spans": [], "tail_words": [[520.0, 526.0]]}
    assert render_qc.black_tail_finding((526.867, 526.967, True), p) is None

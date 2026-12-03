"""#2278 p6511: a finished 96 s Arabic drama. The repeated-words finding
called a performed line a retake ('ليه متطر؟ ليه متطر' at 43.38 s) and the
agent cut and restored those 0.76 s for an hour over 15 full previews."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import audit                                                  # noqa: E402


def _w(w, t0, t1, speaker=None):
    return {"w": w, "t0": t0, "t1": t1, "filler": False, "speaker": speaker}


# p6511's own words, 42.46-45.70 s, as its index has them
P6511 = [_w("ما", 42.46, 42.8), _w("عم", 42.8, 42.94), _w("بفهم", 42.94, 43.38),
         _w("ليه", 43.38, 43.68), _w("متطر؟", 43.68, 44.14),
         _w("ليه", 44.14, 44.3), _w("متطر", 44.3, 44.7), _w("عم", 44.7, 44.9),
         _w("بررلك", 44.9, 45.4), _w("وقلك", 45.4, 45.7)]


def test_p6511_performed_echo_is_not_a_retake():
    assert audit.repeated_phrases([[0.0, 96.41]], P6511) == []


def test_a_restart_is_still_found():
    words = [_w("you", 1.0, 1.2), _w("don't", 1.2, 1.5), _w("you", 1.6, 1.8),
             _w("don't", 1.8, 2.1), _w("know", 2.1, 2.4)]
    hits = audit.repeated_phrases([[0.0, 5.0]], words)
    assert hits and hits[0]["text"] == "you don't you don't"


def test_a_fragment_the_recogniser_closed_is_still_a_restart():
    # 'We need. We need to go': the first saying opens its own sentence
    words = [_w("so.", 0.2, 0.5), _w("we", 1.0, 1.2), _w("need.", 1.2, 1.5),
             _w("we", 1.6, 1.8), _w("need", 1.8, 2.1), _w("to", 2.1, 2.2),
             _w("go", 2.2, 2.5)]
    assert audit.repeated_phrases([[0.0, 5.0]], words)


def test_two_speakers_saying_it_is_dialogue():
    words = [_w("why", 1.0, 1.3, 0), _w("now", 1.3, 1.6, 0),
             _w("why", 1.7, 2.0, 1), _w("now", 2.0, 2.3, 1)]
    assert audit.repeated_phrases([[0.0, 5.0]], words) == []



def test_a_phrase_that_trails_off_is_a_restart():
    # golden p5592 at 2590.2 s: 'Because these are... These are not'
    words = [_w("because", 2589.6, 2590.2), _w("these", 2590.2, 2590.5),
             _w("are...", 2590.5, 2590.93), _w("these", 2591.3, 2591.5),
             _w("are", 2591.5, 2591.7), _w("not", 2591.7, 2592.0)]
    hits = audit.repeated_phrases([[2580.0, 2600.0]], words)
    assert hits and hits[0]["text"] == "these are these are"

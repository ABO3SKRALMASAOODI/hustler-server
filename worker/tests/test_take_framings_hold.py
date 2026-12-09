"""A talking head must not hold one framing for ~25 s (Raj Shamani 20, 9 Dec 2026): the eased moves of a take (4-7 % each)
only counted as a new picture after two or three of them, and a hold section's moves are seconds apart."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from scene import pace  # noqa: E402

FPS = 30


def _take(frames):
    return dict(id="take", f=[0, frames], pic="main", pw=3840, ph=2160, src=[0.0, frames / FPS], faces=[[0.40, 0.18, 0.22, 0.30]],
                keep={})


def _framings(band, motivated=None, seed=3):
    stress = [(f, 0.2 + 0.6 * ((f // 7) % 3 == 0)) for f in range(0, 800, 3)]
    band = dict(band, **({"motivated_frames": motivated} if motivated is not None else {}))
    items, log = pace.drive([_take(780)], stress, FPS, (1080, 1920), "podcast", seed=seed, band=band)
    return log


def _longest(log, end=780):
    fr = sorted(set(log.get("framings") or []))
    return max((y - x) / FPS for x, y in zip(fr, fr[1:] + [end]))


def test_a_hold_section_still_shows_a_new_framing_inside_its_never():
    band = dict(hold=(1.4, 4.0), never=4.6, ease_takes=True)
    # three small moves in a row (clamped on a head already as tight as it stays whole) used to run 8-10 s on a seed
    assert all(_longest(_framings(band, seed=k)) <= 7.0 for k in range(1, 9))


def test_motivated_frames_that_leave_a_stretch_bare_are_filled_in():
    band = dict(hold=(0.9, 2.6), never=3.5, ease_takes=True)
    log = _framings(band, motivated=[60])                # one motivated move in 26 s of take
    assert _longest(log) <= 3.5 + 2.6

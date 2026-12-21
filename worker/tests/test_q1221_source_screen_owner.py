"""q1221 (p6855): the source-screen review called a seafood shop's own closing card
("Рыбный День", its logo and slogan) a "sponsor sign-off", so the first film was
bounded at 7.74 s of a 9.86 s ad and lost its payoff on both the Director and the
chain. The review now names whose screen it is; only an editing app's, a platform's
or a reposting channel's screen bounds the film. Measured through the proxy on
Haiku (the production fallback): the shop card is content (safe end 9.80 s) and a
synthetic CapCut outro is still cut (safe end 5.94 s of 8.5 s)."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import source_screen  # noqa: E402

TIMES = [round(0.33 * k, 3) for k in range(30)]


def _answer(owner, present=True):
    return json.dumps({"reviewed_all_frames": True, "branding_screen_present": present,
                       "screen_owner": owner, "last_content_frame_id": 23 if present else None,
                       "first_branding_frame_id": 24 if present else None, "reason": "r"})


def test_the_pieces_own_card_is_content():
    got = source_screen.interpret(_answer("piece"), TIMES, 9.856, 29.97)
    assert got["safe_end_s"] == 9.856


def test_an_app_or_platform_outro_still_bounds_the_film():
    for owner in ("app", "platform", "channel", None):
        got = source_screen.interpret(_answer(owner), TIMES, 9.856, 29.97)
        assert got["safe_end_s"] < TIMES[24], owner


def test_the_prompt_asks_whose_screen_it_is():
    import inspect
    src = inspect.getsource(source_screen.build)
    assert "screen_owner" in src and "advertised business" in src

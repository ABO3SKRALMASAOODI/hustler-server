"""q1221 (p6855): the Director's reply said "11 shots, 6 found pictures" (the plan's
shot items and the whole picture bin) on a film with 5 shots and 1 found picture.
The reply now counts the film as written: every picture change on the program clock
and the distinct pictures placed that are not the upload."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from score import film  # noqa: E402

INDEX = {"shots": [{"start": 0.0, "end": 2.6}, {"start": 2.6, "end": 5.5},
                   {"start": 5.5, "end": 8.0}, {"start": 8.0, "end": 9.8}]}


def _edl():
    return {"keep": [[0.0, 5.7]], "inserts": [],
            "fx": [{"type": "broll", "id": "b1", "start": 0.6, "end": 1.16,
                    "source": {"asset_key": "broll/1/dog.mp4"}}],
            "overlays": []}


def test_counts_are_the_films_own():
    shots, found = film.film_counts(_edl(), INDEX)
    # 0-0.6 face, 0.6-1.16 dog, 1.16-2.6 face, 2.6-5.5, 5.5-5.7
    assert (shots, found) == (5, 1)


class _Ctx:
    index = INDEX

    def latest_edl(self):
        return {"json": _edl()}


def test_the_reply_uses_them_not_the_plan():
    l1 = {"items": [{"k": "shot"}] * 11}
    out = film._applied({"counts": {"captions": 1}}, l1, {"items": [{}] * 6}, _Ctx())
    assert "5 shots" in out and "1 found pictures" in out
    assert "11 shots" not in out and "6 found pictures" not in out

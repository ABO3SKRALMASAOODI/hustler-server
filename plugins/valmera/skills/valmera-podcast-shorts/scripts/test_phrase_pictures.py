"""Raj Shamani delivery, 9 Dec 2026 (rating cause 1): picture supply planned only for script.named. A clip naming no one
got no window at all (films 09, 12, 13, 14: 0 pictures), and a clip naming one got its pictures there and then held
the speaker 15-32 s. The plan now measures the stretches it leaves on the speaker and a model plans pictures for what
their phrases say, over the whole film."""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
import wf1_coverage as coverage
import wf1_phrase_pictures as phrase

SAID = ("so anything which is let say tobacco betting smoking we don't do that and even when I was broke and working "
        "alone I said no to them and now all the health brands will pay you twice at least one and a half times").split()


def words():
    return [dict(w=w, start=round(i * 1.4, 2), end=round(i * 1.4 + 1.1, 2)) for i, w in enumerate(SAID)]


def model(answers):
    """A stand-in reader: the coverage plan's own answer first, then the phrase pictures' answers in turn."""
    asked = []

    def ask(system, content, **k):
        asked.append((system, content))
        if "numbered stretch" in system:
            payload = json.loads(content.split("\n\nAfter your last answer")[0])
            return json.dumps(answers.pop(0)(payload) if answers else {"stretches": []}), {}
        return json.dumps({"windows": [], "moves": []}), {}
    return SimpleNamespace(ask=ask, json_block=json.loads), asked


def every_three_words(payload):
    out = []
    for s in payload["stretches"]:
        rows = [dict(first=a, last=min(a + 2, s["last"]), name=f"phrase {a}", must_show=f"any genuine example of {a}",
                     video_searches=[f"search {a}"], depictions=[dict(name="kind", must_show="its kind", video_searches=["k"])])
                for a in range(s["first"], s["last"] + 1, 3)]
        out.append(dict(id=s["id"], face=False, windows=rows))
    return dict(stretches=out)


def test_a_clip_that_names_no_one_gets_pictures_for_what_its_phrases_say_over_the_whole_film(tmp_path):
    w = words()
    llm, asked = model([every_three_words])
    out = coverage.plan(w, "Saying No Pays More", str(tmp_path), llm, named=[])
    assert out["windows"], "a clip with no named referent must still get pictures (film 14 had none)"
    assert all(x["association"] is True and x["external"] is True and x["video_searches"] for x in out["windows"])
    assert out["windows"][0]["depictions"][0]["name"] == "kind" and out["windows"][0]["rung"] == 0
    # spread over the whole film: no stretch of the speaker alone longer than the bar is left
    assert out["phrase_pictures"]["holds_left"] == []
    spans = phrase.covered(out, out["windows"], len(w))
    assert phrase.holds(w, spans) == []
    assert any("numbered stretch" in s for s, _ in asked)


def test_pictures_bunched_at_the_start_leave_only_the_rest_of_the_film_to_plan(tmp_path):
    w = words()
    seen = []

    def answer(payload):
        seen.extend(payload["stretches"])
        return every_three_words(payload)
    llm, _ = model([answer])
    plan = dict()
    first = [dict(first=0, last=3, name="Tobacco", external=True, must_show="tobacco", t0=w[0]["start"], t1=w[3]["end"])]
    windows = phrase.fill(plan, first, w, {}, llm, [])
    assert seen and seen[0]["first"] == 4                     # only the stretch after the named picture is asked about
    assert windows[0]["name"] == "Tobacco" and len(windows) > 1
    assert plan["phrase_pictures"]["holds_left"] == []


def test_a_stretch_where_his_face_is_the_moment_stays_on_him_and_is_not_asked_again(tmp_path):
    w = words()
    llm, asked = model([lambda p: dict(stretches=[dict(id=s["id"], face=True, why="the confession to camera", windows=[])
                                                  for s in p["stretches"]])])
    plan = dict()
    windows = phrase.fill(plan, [], w, {}, llm, [])
    assert windows == [] and plan["face_holds"] and plan["face_holds"][0]["why"] == "the confession to camera"
    assert len(asked) == 1 and plan["phrase_pictures"]["holds_left"] == []


def test_the_reading_never_decides_from_word_lists():
    src = open(os.path.join(os.path.dirname(__file__), "wf1_phrase_pictures.py")).read()
    assert "import re\n" not in src and "re.search" not in src and "re.findall" not in src


def test_the_stretch_before_the_payoffs_close_up_holds_only_what_the_close_up_leaves():
    # Raj Shamani 13 remake: 4.7 s with no picture before the payoff's 4 s close-up measured 7.8 s on the film
    w = [dict(w=str(i), start=float(i), end=i + 0.9) for i in range(20)]
    last = phrase.holds(w, [(0, 12)])                  # pictures to 12.9 s; the close-up is the last 4 s (15.9-19.9)
    assert last and last[0]["first"] == 13 and last[0]["seconds"] == 3.0
    assert phrase.holds(w, [(0, 13)]) == []            # 2 s before the close-up stands
    assert phrase.holds(w, [(0, 3), (11, 19)])[0]["seconds"] == 7.1              # a middle stretch keeps the full bar

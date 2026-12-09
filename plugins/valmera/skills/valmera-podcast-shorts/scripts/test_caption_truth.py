"""Caption truth (coherence round 5): a second hearing and the delivered film's captions settle the window's words."""
import json

import wf1_caption_truth as truth


def _words(text, t0=0.0, step=0.3, seg=0):
    return [dict(w=w, start=round(t0 + i * step, 3), end=round(t0 + (i + 1) * step - .02, 3), seg=seg)
            for i, w in enumerate(text.split())]


GHODSI_30 = _words("Product management hands it to engineering organization. optimization, engineering builds products,")
AGAIN_30 = [dict(w=w["w"], t0=w["start"], t1=w["end"]) for w in
            _words("product management hands it to engineering organization, engineering builds products,")]
DELIVERED_30 = ["Product management hands it to engineering organization. organization, engineering builds products, that goes to marketing"]


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def ask(self, system, content, **kw):
        self.calls.append(json.loads(content))
        return json.dumps(self.answer), dict(usd=0)

    @staticmethod
    def json_block(text):
        return json.loads(text)


def test_a_word_only_one_hearing_has_is_asked_with_every_witness():
    qs = truth.merge(truth.disagreements(GHODSI_30, AGAIN_30) + truth.delivered_disagreements(GHODSI_30, DELIVERED_30))
    assert len(qs) == 1 and qs[0]["first"] == qs[0]["last"] == 7
    assert qs[0]["delivered_all"] == DELIVERED_30


def test_the_settled_word_replaces_the_mishearing_on_its_own_clock(tmp_path):
    llm = FakeLLM(dict(fixes=[dict(q=0, text="organization,")], form=[]))
    new, rep = truth.settle(GHODSI_30, AGAIN_30, DELIVERED_30, [(1227.3, "organization.")], 1199.25, llm, str(tmp_path))
    assert [w["w"] for w in new][7] == "organization,"
    assert new[7]["start"] == GHODSI_30[7]["start"] and new[7]["end"] == GHODSI_30[7]["end"]
    asked = llm.calls[0]["questions"][0]
    assert asked["caption_words"] == "optimization," and asked["delivered_captions"] == DELIVERED_30
    assert rep["changes"][0]["was"] == "optimization," and rep["changes"][0]["now"] == "organization,"
    # a resume asks nothing again
    again = FakeLLM(dict(fixes=[], form=[]))
    new2, _ = truth.settle(GHODSI_30, AGAIN_30, DELIVERED_30, [], 1199.25, again, str(tmp_path))
    assert not again.calls and [w["w"] for w in new2] == [w["w"] for w in new]


def test_raw_stretches_are_cased_and_punctuated_without_changing_a_letter():
    words = _words("But we've moved the goalpost.", seg=8) + _words("you know so uh so i actually think we have all", t0=2, seg=9) + \
        _words("I spent 10 -12 hours", t0=6, seg=10)
    answer = dict(fixes=[], form=[dict(first=5, last=15, text="You know, so, uh, so I actually think we have all"),
                                  dict(first=18, last=19, text="10-12"),
                                  dict(first=0, last=1, text="But we have")])          # not the same letters: not a form
    new, rep = truth.apply(words, [], answer)
    text = " ".join(w["w"] for w in new)
    assert "You know, so, uh, so I actually think we have all" in text and "10-12 hours" in text
    assert text.startswith("But we've moved")
    assert [w["seg"] for w in new if w["w"] in ("You", "all")] == [9, 9]
    joined = next(w for w in new if w["w"] == "10-12")
    assert joined["start"] == words[18]["start"] and joined["end"] == words[19]["end"]
    assert {c["kind"] for c in rep} == {"form"}


def test_a_fixed_word_keeps_its_own_time_wherever_the_second_hearing_put_it():
    """Review, round 5 (#3): the second hearing's times were taken unbounded ("organization" at 2.8 s between words
    at 1.6 and 1.9). A fix of the same count keeps the old times; a count change stays inside its span, in order."""
    words = _words("we have customers they give us feedback")
    second = [dict(w=w, t0=1.2 + i * .3, t1=1.45 + i * .3) for i, w in enumerate("we have customers. They give us feedback.".split())]
    words[3]["w"] = "day"
    qs = truth.merge(truth.disagreements(words, second))
    new, _ = truth.apply(words, qs, dict(fixes=[dict(q=0, text="They")]), second)
    assert new[3]["w"] == "They" and (new[3]["start"], new[3]["end"]) == (words[3]["start"], words[3]["end"])
    new, _ = truth.apply(words, [dict(first=3, last=3)], dict(fixes=[dict(q=0, text="they, you know,")]), second)
    assert [w["w"] for w in new][3:6] == ["they,", "you", "know,"]
    assert words[3]["start"] <= new[3]["start"] and new[5]["end"] <= words[4]["start"] + 1e-6
    assert all(a["start"] <= b["start"] for a, b in zip(new, new[1:]))


def test_an_empty_second_hearing_asks_nothing_and_moves_no_word(tmp_path):
    """Review, round 5 (#1): a second hearing that timed out made every word a question, and an answer of another
    count spread every word over the film ("it." moved 1.5 s). An empty hearing is no witness; any count change keeps
    every word that stays where it was."""
    assert truth.disagreements(GHODSI_30, []) == []
    llm = FakeLLM(dict(fixes=[], form=[]))
    new, rep = truth.settle(GHODSI_30, [], [], [], 0.0, llm, str(tmp_path))
    assert rep["questions"] == 0 and llm.calls[0]["questions"] == [] and new == GHODSI_30
    words = _words("So it's somewhat easy up until it. And here we go")
    new, _ = truth.apply(words, [dict(first=0, last=len(words) - 1)], dict(fixes=[dict(q=0, text="So, uh, it's somewhat easy up until it. And here we go")]))
    kept = {w["w"]: (w["start"], w["end"]) for w in new}
    assert kept["it."] == (words[6]["start"], words[6]["end"]) and kept["go"] == (words[-1]["start"], words[-1]["end"])
    assert all(a["start"] <= b["start"] for a, b in zip(new, new[1:]))
    gap = [dict(w=w, t0=t, t1=t + .2) for w, t in (("So", 0.0), ("go", 3.0))]
    assert all(q["last"] - q["first"] < 3 or q.get("again_all") != [""] for q in truth.disagreements(words, gap))


def test_a_form_across_a_fixed_word_keeps_the_fix():
    """Review, round 5 (#2): a form on words 0-5 that started before a fix on word 3 won, and "optimization," stayed.
    Fixes are made first; the form is laid on the fixed words by their letters."""
    words = _words("hands it to engineering organization. optimization, engineering builds")
    qs = [dict(first=5, last=5)]
    answer = dict(fixes=[dict(q=0, text="organization,")],
                  form=[dict(first=0, last=7, text="Hands it to engineering organization. optimization, Engineering builds")])
    new, rep = truth.apply(words, qs, answer)
    assert [w["w"] for w in new] == "Hands it to engineering organization. organization, Engineering builds".split()
    assert [c["kind"] for c in rep] == ["fix", "form"]


def test_a_model_answer_that_is_not_an_object_changes_nothing(tmp_path):
    """Review, round 5 (#4): json_block can return a list; apply raised outside the try and stopped the supply."""
    class Listy(FakeLLM):
        @staticmethod
        def json_block(text):
            return ["fixes"]
    new, rep = truth.settle(GHODSI_30, AGAIN_30, DELIVERED_30, [], 0.0, Listy({}), str(tmp_path))
    assert new == GHODSI_30 and rep["changes"] == []
    assert truth.apply(GHODSI_30, [], ["x"])[0] == GHODSI_30


def test_an_unreachable_model_leaves_the_words_as_heard(tmp_path):
    class Down:
        def ask(self, *a, **k):
            raise RuntimeError("openai 502")
    new, rep = truth.settle(GHODSI_30, AGAIN_30, DELIVERED_30, [], 0.0, Down(), str(tmp_path))
    assert new == GHODSI_30 and "502" in rep["error"]


def test_the_delivered_record_gives_its_caption_text():
    record = dict(checks=dict(podcast=dict(rendered_check=dict(placements=[
        dict(words="Dunbar's number, which is 150.", context="It's somewhat easy up until Dunbar's number, which is 150.",
             caption_words=[dict(f=[45, 60], text="up until Dunbar's number,"), dict(f=[3, 31], text="It's somewhat easy")])]))))
    got = truth.delivered_phrases(record)
    assert got[:2] == ["Dunbar's number, which is 150.", "It's somewhat easy up until Dunbar's number, which is 150."]
    assert got[2:] == ["It's somewhat easy", "up until Dunbar's number,"]


def test_supply_settles_the_window_words_and_records_why(tmp_path, monkeypatch):
    import wf1_short as wf
    from types import SimpleNamespace
    logs = []
    ctx = SimpleNamespace(supply=str(tmp_path), args=dict(delivered_captions=DELIVERED_30), log=logs.append, run_id="r")
    monkeypatch.setattr(wf, "second_hearing", lambda ctx, src: AGAIN_30)
    monkeypatch.setattr(wf, "_llm", lambda: FakeLLM(dict(fixes=[dict(q=0, text="organization,")], form=[])))
    new, report = wf.caption_truth(ctx, dict(window=[1199.25, 1244.77]), "/w.mp4", GHODSI_30, [])
    assert new[7]["w"] == "organization,"
    assert json.load(open(tmp_path / "caption_truth.json"))["changes"][0]["now"] == "organization,"
    assert any("optimization" in line for line in logs)

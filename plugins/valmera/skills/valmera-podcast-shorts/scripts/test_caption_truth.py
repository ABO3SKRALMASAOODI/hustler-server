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


def test_a_fix_with_the_second_hearings_words_takes_its_times():
    words = _words("we have customers they give us feedback")
    second = [dict(w="we", t0=0.0, t1=.28), dict(w="have", t0=.3, t1=.58), dict(w="customers.", t0=.6, t1=1.0),
              dict(w="They", t0=1.1, t1=1.2), dict(w="give", t0=1.2, t1=1.4), dict(w="us", t0=1.4, t1=1.5),
              dict(w="feedback.", t0=1.5, t1=2.0)]
    words[3]["w"] = "day"
    qs = truth.merge(truth.disagreements(words, second))
    new, _ = truth.apply(words, qs, dict(fixes=[dict(q=0, text="They")]), second)
    assert new[3]["w"] == "They" and (new[3]["start"], new[3]["end"]) == (1.1, 1.2)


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

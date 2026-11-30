"""Support and story measurements supplied to the writer before a whole-script revision."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import writer  # noqa: E402
import ear  # noqa: E402
from test_facts import GOOD, page, script, web  # noqa: E402,F401
from test_line_support import answers, judge, use  # noqa: E402

INTERESTED = "Hanks told the studio, I'm interested in the part, and waited."
SAID_IN = "And I said, I'm in."
FIRST_FEATURE = "Toy Story was Pixar's first feature film."
CHANGES = "Lasseter's team went back to make the necessary changes."
HALT = "Katzenberg and Schneider halted production on Toy Story."
EDGE = "Katzenberg pushed for an edgier Woody."


def quiet(m):
    pass


def pages(web, *quotes):
    web.routes[GOOD] = page(*quotes)


def fact(i, q):
    return dict(id=i, claim=q, quote=q, url=GOOD)


# ----------------------------------------------------------------- defect A: word-bounded verbatim matching

def test_defect_a_a_quoted_span_must_match_whole_words_never_a_substring():
    seg = dict(say="He told them, I'm in.", facts=["f1"])
    assert writer.speech_backed("I'm in", seg, {"f1": INTERESTED})            # "I'm in" is not in "I'm interested in"
    assert writer.speech_backed("I'm in", seg, {"f1": SAID_IN}) is None
    assert writer.speech_backed("I’M IN", seg, {"f1": SAID_IN}) is None       # case and the curly apostrophe are one form
    assert not writer.has_words("I'm interested in the part", "I'm in")
    assert not writer.has_words("the cartoon", "car")
    assert writer.has_words("Ｃafé ﬁlm, I’m in.", "café film I'm in")          # Unicode-normalised


def test_defect_a_a_line_whose_quoted_words_only_prefix_a_quote_is_unsupported_whatever_the_judge_says(web):
    pages(web, INTERESTED, FIRST_FEATURE)
    sc = script([fact("f1", INTERESTED), fact("f2", FIRST_FEATURE)],
                [dict(say="Toy Story was Pixar's first feature.", beat="hook", facts=["f2"], show=[]),
                 dict(say="Hanks said it plainly. I'm in.", beat="setup", facts=["f1"], show=[],
                      quotes=[dict(words="I'm in", who="Tom Hanks", fact="f1")])])
    got, _ = writer.judge_support(sc, [0, 1], ask=judge(lambda i, say: (True, "", [])))
    assert got[0]["ok"] and not got[1]["ok"] and "I'm in" in got[1]["why"]
    assert writer.verify(sc)["speech_unbacked"][0]["words"] == "I'm in"


# ----------------------------------------------------------------- defect B: a loosely copied span fails closed

def test_defect_b_a_span_the_judge_copied_loosely_makes_the_line_unsupported(web):
    """The quote holds "I'm in"; the judge calls the line supported but copies the span as "Im in". That span stands
    verbatim in no verified quote, so the line counts as unsupported (fail closed), whatever the verdict says."""
    pages(web, SAID_IN)
    sc = script([fact("f1", SAID_IN)], [dict(say="He said, I'm in.", beat="hook", facts=["f1"], show=[])])
    loose = judge(lambda i, say: (True, "", [{"words": "Im in", "who": "Tom Hanks"}]))
    got, _ = writer.judge_support(sc, [0], ask=loose)
    assert not got[0]["ok"] and got[0]["bad_speech"][0]["words"] == "Im in"
    exact = judge(lambda i, say: (True, "", [{"words": "I'm in", "who": "Tom Hanks"}]))
    assert writer.judge_support(sc, [0], ask=exact)[0][0]["ok"]


# ----------------------------------------------------------------- the final pass after the ear

def woody(web):
    pages(web, FIRST_FEATURE, CHANGES, HALT, EDGE)
    facts = [fact("f1", FIRST_FEATURE), fact("f2", CHANGES), fact("f3", HALT), fact("f4", EDGE)]
    segs = [dict(say="Katzenberg wanted an edgier Woody. Then he shut Toy Story down.", beat="hook", facts=["f4", "f3"], show=[]),
            dict(say="It was Pixar's first feature film.", beat="setup", facts=["f1"], show=[]),
            dict(say="So the team went back to make the necessary changes.", beat="turn", facts=["f2"], show=[]),
            dict(say="Toy Story was Pixar's first feature.", beat="close", facts=["f1"], show=[])]
    return script(facts, segs)


def ear_model(rewrites, changed=()):
    """writer.ask_openai stand-in for the ear: its rewrite (by segment index) and its audit."""
    def ask(system, content, **k):
        ask.calls.append((k.get("what"), k.get("model"), content))
        if k.get("what") == "ear":
            segs = json.loads(content.split("# The script, segment by segment\n", 1)[1].split("\n\nNever say", 1)[0])
            out = []
            for v in segs:
                say = rewrites.get(v["i"], v["say"])
                out.append(dict(i=v["i"], say=say, emphasis=[say.split()[-1].strip(".")], pause_after=0.22, melody="falling",
                                pace="steady", direction="even"))
            return json.dumps({"segments": out}), use()
        return json.dumps({"changed": [{"i": i, "why": "x"} for i in changed]}), use()
    ask.calls = []
    return ask


def test_an_ear_rewrite_that_adds_a_fact_is_caught_by_the_final_pass(web, monkeypatch):
    sc = woody(web)
    model = ear_model({1: "Pixar had never made a movie this long."})
    monkeypatch.setattr(writer, "ask_openai", model)
    sc_ear, er = ear.for_ear(sc, "story", log=quiet)
    assert er["ok"] and sc_ear["segments"][1]["say"] == "Pixar had never made a movie this long."
    ear_prompt = model.calls[0][2]
    assert model.calls[0][1] == ear.EAR_MODEL and FIRST_FEATURE in ear_prompt and "its_quotes" in ear_prompt
    assert FIRST_FEATURE in model.calls[1][2]                     # the auditor reads the quotes too

    j = judge(lambda i, say: (False, "the quote says only first feature, never 'this long'", []) if "this long" in say
              else (True, "", []))
    readings, _ = writer.judge_support(sc_ear, range(len(sc_ear["segments"])), ask=j)
    assert [i for i, row in readings.items() if not row["ok"]] == [1]
    assert "first feature" in readings[1]["why"]
    sent = json.loads(j.calls[0].split("# Lines and local citations\n", 1)[1])
    assert [line["i"] for line in sent] == [0, 1, 2, 3]


@pytest.mark.parametrize(("index", "beat"), [(0, "hook"), (1, "setup"), (2, "turn"), (3, "close")])
def test_wrong_actor_is_reported_to_the_writer_with_the_original_line(web, index, beat):
    sc = woody(web)
    line = dict(say="Disney halted the film.", beat=beat, facts=["f3"], show=[])
    sc["segments"][index] = line.copy()
    reader = judge(lambda i, say: (False, "the source names Katzenberg and Schneider", [])
                   if i == index else (True, "", []))
    readings, _ = writer.judge_support(sc, range(4), ask=reader)
    assert not readings[index]["ok"] and "Schneider" in readings[index]["why"]
    assert HALT in reader.calls[0]
    assert sc["segments"][index] == line


@pytest.mark.parametrize("carried", [False, True])
def test_hook_measurement_tracks_its_actual_claim_and_quote(web, carried):
    sc = woody(web)
    sc["spine"] = [dict(beat="hook", claim="The executive who wanted edge participated in the shutdown.", by=["f3", "f4"])]
    reader = answers(dict(beats=[dict(beat="hook", carried=carried, lost="" if carried else "the collision")]))
    measured, _ = writer.judge_spine(sc, reader)
    assert measured["hook"] == dict(carried=carried, line=0, lost="" if carried else "the collision")
    assert sc["spine"][0]["claim"] in reader.calls[0] and HALT in reader.calls[0]

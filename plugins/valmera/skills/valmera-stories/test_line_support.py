"""Line integrity after settle (15 Nov 2026, the independent check of the fact gate): a fact whose quote is replaced,
and every rewritten line, is judged again for support by a model; words given as someone's own must stand verbatim in a
verified quote; a rewrite that repeats another line is caught; the archive's 429s cost a page at most two short waits.

    /Users/masaoodi/Documents/Valmera/.valmera/venv-worker/bin/python -m pytest -q test_line_support.py

No network and no model: every fetch goes through a stubbed writer._get, every model call is a stand-in.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import writer  # noqa: E402
from test_facts import GOOD, LIVE, QUOTE, _ask, page, script, supported, web  # noqa: E402,F401

OLD_F9 = "And that right there, I said, 'I think I get it. I'm in.'"
NEW_F9 = "And I said, 'Well, it looks fine to me. Let's do it!'"
OLD_WORDS = "I think I get it. I'm in."
NEW_WORDS = "Well, it looks fine to me. Let's do it!"
HANKS_LINE = "As he later recalled saying, I think I get it. I'm in."


def use():
    return dict(provider="openai", model="gpt-6.1-sol", usd=0.002)


def asked(content):
    return [x["i"] for x in json.loads(content.split("# Lines and local citations\n", 1)[1])]


def judge(fn):
    """A line-support judge: fn(i, say) -> (supported, why, speech spans)."""
    def ask(system, content):
        ask.calls.append(content)
        lines = json.loads(content.split("# Lines and local citations\n", 1)[1])
        out = []
        for x in lines:
            ok, why, speech = fn(x["i"], x["say"])
            out.append({"i": x["i"], "supported": ok, "unsupported": why, "speech": speech})
        return json.dumps({"lines": out}), use()
    ask.calls = []
    return ask


def answers(*seq):
    """A model stand-in that gives these answers in order (the last one again after that)."""
    def ask(system, content):
        ask.calls.append(content)
        return json.dumps(seq[min(len(ask.calls) - 1, len(seq) - 1)]), use()
    ask.calls = []
    return ask


def hanks(declared):
    facts = [dict(id="f1", claim="Woody was mean in the early cut", quote=QUOTE, url=GOOD),
             dict(id="f9", claim="Hanks agreed to voice Woody after the pitch", quote=OLD_F9, url=LIVE)]
    s9 = dict(say=HANKS_LINE, beat="setup", facts=["f9"], show=[])
    if declared:
        s9["quotes"] = [dict(words=OLD_WORDS, who="Tom Hanks", fact="f9")]
    segs = [dict(say="Woody threw Buzz out of the window.", beat="hook", facts=["f1"], show=[]), s9,
            dict(say="The cowboy nearly sank the film.", beat="close", facts=["f1"], show=[])]
    return script(facts, segs)


def hanks_web(web):
    web.routes[GOOD] = page(QUOTE)
    web.routes[LIVE] = 403
    web.routes["https://www.hanks.example/interview"] = page("Hanks on the pitch.", NEW_F9)
    return _ask({"facts": [{"id": "f9", "sources": [{"url": "https://www.hanks.example/interview", "quote": NEW_F9}]}]})


def sourced_hanks(web, declared):
    sc = hanks(declared)
    research = hanks_web(web)
    failed = [r for r in writer.verify(sc)["facts"] if not r["found"]]
    replacements, _ = writer.research(sc, failed, ask=research)
    sc["facts"][1].update(replacements["f9"][0])
    assert writer.check_fact(sc["facts"][1])["found"]
    return sc, {f["id"]: f["quote"] for f in sc["facts"]}


def test_a_changed_primary_quote_exposes_unbacked_attributed_speech(web):
    sc, bank = sourced_hanks(web, True)
    measured, _ = writer.judge_support(sc,[1],judge(lambda i,say: (True,"",[])),bank)
    assert not measured[1]["ok"] and OLD_WORDS in measured[1]["why"]
    assert sc["segments"][1]["say"] == HANKS_LINE


def test_undeclared_spoken_quote_is_checked_against_the_replacement_source(web):
    sc, bank = sourced_hanks(web, False)
    utterance = {"who":"Tom Hanks","words":OLD_WORDS}
    measured,_ = writer.judge_support(sc,[1],judge(lambda i,say:(True,"",[utterance])),bank)
    assert not measured[1]["ok"] and measured[1]["speech"]


def test_a_real_source_can_still_fail_to_support_what_the_speaker_said(web):
    sc, bank = sourced_hanks(web, False)
    reason = "The speaker is describing a different conversation."
    measured,_ = writer.judge_support(sc,[1],judge(lambda i,say:(False,reason,[])),bank)
    assert measured[1]["ok"] is False and reason in measured[1]["why"]


def test_unavailable_line_measurement_keeps_its_reason_and_script(web):
    sc,bank = sourced_hanks(web,False)
    def unavailable(*args):
        raise TimeoutError("source measurement unavailable")
    result,_ = writer.judge_support(sc,[0,2],unavailable,bank)
    assert "TimeoutError" in result["_error"] and not result[0]["ok"] and not result[2]["ok"]
    assert len(sc["segments"]) == 3


def test_a_restated_line_keeps_the_checked_words_and_their_speaker(web):
    sc,bank = sourced_hanks(web,False)
    sc["segments"][1].update(say=NEW_WORDS,quotes=[dict(words=NEW_WORDS,who="Tom Hanks",fact="f9")])
    sc["facts"][1]["speaker"] = "Tom Hanks"
    result,_ = writer.judge_support(sc,[1],judge(lambda i,say:(True,"",[])),bank)
    assert result[1]["ok"]


def test_repetition_measurement_records_both_lines_and_keeps_the_whole_draft():
    sc = dict(segments=[dict(say="The early Woody was a bully.",beat="hook"),
                        dict(say="Early Woody bullied the other toys.",beat="turn")])
    repeated, _ = writer.judge_repeats(sc,ask=answers({"repeats":[{"i":1,"of":0,"why":"same claim"}]}))
    assert repeated == [dict(i=1,of=0,why="same claim")] and len(sc["segments"])==2


def test_a_revised_line_with_a_new_consequence_has_no_repeat_measurement():
    sc = dict(segments=[dict(say="The early Woody was a bully.",beat="hook"),
                        dict(say="Lasseter stopped production for two weeks.",beat="turn")])
    repeated, _ = writer.judge_repeats(sc,ask=answers({"repeats":[]}))
    assert repeated == [] and "two weeks" in sc["segments"][1]["say"]


def test_wayback_429_is_waited_on_at_most_twice_and_ten_seconds_then_the_page_moves_on(web, monkeypatch):
    slept = []
    monkeypatch.setattr(writer, "_sleep", slept.append)
    web.routes[LIVE] = 403
    web.routes["https://archive.org/wayback/available*"] = 429
    web.routes["https://web.archive.org/*"] = 429
    rep = writer.verify(script([dict(id="f1", claim="c", quote=QUOTE, url=LIVE)], [dict(say="x", beat="hook", facts=["f1"], show=[])]))
    assert not rep["ok"]
    live_waits = slept[:1]
    archive = [u for u in web.calls if "archive.org" in u]
    assert live_waits == [writer.BACKOFF_S] and len(slept) - 1 <= 2 and sum(slept[1:]) <= 10
    assert len(archive) <= 3                                    # one ask and at most two asks again, then on


def test_wayback_snapshot_429_after_the_api_answers_is_bounded_too(web, monkeypatch):
    slept = []
    monkeypatch.setattr(writer, "_sleep", slept.append)
    web.routes[LIVE] = 403
    web.routes["https://archive.org/wayback/available*"] = json.dumps(
        {"archived_snapshots": {"closest": {"status": "200", "available": True, "timestamp": "20260101000000"}}})
    web.routes["https://web.archive.org/*"] = 429
    writer.verify(script([dict(id="f1", claim="c", quote=QUOTE, url=LIVE)], [dict(say="x", beat="hook", facts=["f1"], show=[])]))
    snaps = [u for u in web.calls if u.startswith("https://web.archive.org/")]
    assert len(slept) - 1 <= 2 and sum(slept[1:]) <= 10 and len(snaps) <= 3
    assert not any(str(writer.time.gmtime().tm_year) + "id_" in u for u in snaps)    # a refused archive is not asked for a second copy

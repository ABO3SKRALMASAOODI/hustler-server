"""Source recovery, exact quote receipts, and repair of on-screen figures."""
import gzip
import json
import os
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "_shell"))
os.environ.setdefault("STORY_NO_REEXEC", "1")
import writer  # noqa: E402

LIVE = "https://studylib.example/doc/woody"
WIKI = "https://en.wikipedia.org/wiki/Toy_Story"
GOOD = "https://www.pixar.example/toy-story-history"
QUOTE = "In the early version Woody threw Buzz out the window out of spite."


def page(*paras):
    return "<html><head><script>var q = 'not this';</script></head><body>" + "".join(f"<p>{p}</p>" for p in paras) + "</body></html>"


@pytest.fixture
def web(monkeypatch):
    """A stub web: {url: html | int status | callable}; every request is recorded in web.calls."""
    routes, calls = {}, []

    def get(url, timeout):
        calls.append(url)
        for k, v in routes.items():
            if url == k or (k.endswith("*") and url.startswith(k[:-1])):
                v = v(url) if callable(v) else v
                if isinstance(v, int):
                    raise writer.FetchError(f"HTTP Error {v}", status=v)
                if isinstance(v, bytes):
                    return writer._decompress(v, "").decode("utf-8")
                return v
        raise writer.FetchError("HTTP Error 404", status=404)
    monkeypatch.setattr(writer, "_get", get)
    monkeypatch.setattr(writer, "_sleep", lambda s: None)

    def no_model(*a, **k):
        raise AssertionError("no model call in these tests: every call is a stand-in")
    monkeypatch.setattr(writer, "ask_openai", no_model)
    for name in ("_PAGES", "TRIED", "_VIA", "FETCHED", "_RAW"):        # every test reads its own pages
        monkeypatch.setattr(writer, name, {})
    return types.SimpleNamespace(routes=routes, calls=calls)


def script(facts, segs):
    return dict(title="The window", facts=facts, segments=segs, hook_line=segs[0]["say"], close_line=segs[-1]["say"])


# ----------------------------------------------------------------- the fetch: retry, Wikipedia's API, the Wayback copy

def test_a_403_is_asked_again_then_read_from_the_wayback_copy(web):
    """The live page refuses twice (a 403, then the retry after a backoff); the Wayback Machine's latest copy (its raw
    gzip bytes, as id_ serves them) holds the quote: the fact verifies, and the row lists every fetch with its status."""
    web.routes[LIVE] = 403
    web.routes["https://archive.org/wayback/available*"] = json.dumps(
        {"archived_snapshots": {"closest": {"status": "200", "available": True, "timestamp": "20260101000000"}}})
    web.routes[f"https://web.archive.org/web/20260101000000id_/{LIVE}"] = gzip.compress(page("Toy Story notes.", QUOTE).encode())
    sc = script([dict(id="f1", claim="Woody threw Buzz out", quote=QUOTE, url=LIVE)],
                [dict(say="Woody threw Buzz out of the window.", beat="hook", facts=["f1"], show=[])])
    rep = writer.verify(sc)
    assert rep["ok"] and rep["facts"][0]["read"] == "wayback"
    assert [(f["via"], f["status"]) for f in rep["facts"][0]["fetches"]] == [("live", 403), ("live", 403), ("wayback_api", 200), ("wayback", 200)]
    assert web.calls.count(LIVE) == 2                       # one retry, not a storm


def test_wikipedia_is_read_through_its_own_api_when_the_page_refuses(web):
    web.routes[WIKI] = 429
    web.routes["https://en.wikipedia.org/api/rest_v1/page/html/Toy_Story"] = page("Pixar screened the first half of the film "
                                                                                  "for Disney executives on November 19, 1993.")
    sc = script([dict(id="f1", claim="the screening", quote="Pixar screened the first half of the film for Disney executives on "
                                                             "November 19, 1993.", url=WIKI)],
                [dict(say="November nineteenth.", beat="hook", facts=["f1"], show=["1993"])])
    rep = writer.verify(sc)
    assert rep["ok"] and rep["facts"][0]["read"] == "wikipedia_rest" and not rep["numbers_unbacked"]
    assert not any("archive.org" in u for u in web.calls)   # Wikipedia's own door first


def test_quote_presence_is_measured_on_readable_text_not_markup(web):
    web.routes[GOOD] = ("<html><body><p>In the early version <b>Woody</b> threw <a href='/b'>Buzz</a> out the window out of spite."
                        "</p><script>var s = 'Woody kissed Buzz on the moon';</script></body></html>")
    ok = dict(id="f1", claim="c", quote=QUOTE, url=GOOD)
    hidden = dict(id="f2", claim="c", quote="Woody kissed Buzz on the moon", url=GOOD)
    rep = writer.verify(script([ok, hidden], [dict(say="x", beat="hook", facts=["f1", "f2"], show=[])]))
    assert [r["found"] for r in rep["facts"]] == [True, False]


def test_another_copy_the_writer_cited_carries_the_quote(web):
    web.routes[LIVE] = 403
    web.routes[GOOD] = page(QUOTE)
    rep = writer.verify(script([dict(id="f1", claim="c", quote=QUOTE, url=LIVE, also=[GOOD])],
                               [dict(say="x", beat="hook", facts=["f1"], show=[])]))
    assert rep["ok"] and rep["facts"][0]["read"] == "also:here" and rep["facts"][0]["source"] == GOOD


# ----------------------------------------------------------------- re-research, rewrite, and the core

def _ask(answer):
    calls = []

    def ask(system, content):
        calls.append(content)
        return json.dumps(answer), dict(provider="openai", model="gpt-6.1-sol", usd=0.01)
    ask.calls = calls
    return ask


def supported():
    """A line-support judge that finds every line it is asked about supported, naming no quoted speech."""
    def ask(system, content):
        ask.calls.append(content)
        lines = json.loads(content.split("# Lines and local citations\n", 1)[1])
        return json.dumps({"lines": [{"i": x["i"], "supported": True, "unsupported": "", "speech": []} for x in lines]}), \
            dict(provider="openai", model="gpt-6.1-sol", usd=0.002)
    ask.calls = []
    return ask


def test_an_absent_quote_is_researched_again_and_the_new_source_verifies(web):
    web.routes[LIVE] = page("A page about something else entirely.")
    web.routes[GOOD] = page("Toy Story history.", QUOTE)
    sc = script([dict(id="f1", claim="Woody threw Buzz out", quote=QUOTE, url=LIVE)],
                [dict(say="Woody threw Buzz out of the window.", beat="hook", facts=["f1"], show=[])])
    research = _ask({"facts": [{"id": "f1", "sources": [{"url": LIVE, "quote": QUOTE}, {"url": GOOD, "quote": QUOTE}]}]})
    rows = writer.verify(sc)["facts"]
    sources, usage = writer.research(sc, rows, research)
    receipts = [writer.check_fact(dict(sc["facts"][0], **src)) for src in sources["f1"]]
    assert [r["found"] for r in receipts] == [False, True]
    assert receipts[1]["source"] == GOOD and usage["usd"] > 0
    assert len(research.calls) == 1 and LIVE in research.calls[0]


@pytest.mark.parametrize("beat", ["hook", "setup", "payoff", "close"])
def test_unavailable_citation_is_reported_on_the_beat_that_uses_it(web, beat):
    web.routes[LIVE] = 403
    web.routes[GOOD] = page(QUOTE)
    facts = [dict(id="f1", quote=QUOTE, url=GOOD), dict(id="f2", quote="The old version was preserved in a separate featurette.", url=LIVE)]
    segs = [dict(say="An early draft had a different ending.", beat=beat, facts=["f1", "f2"], show=[])]
    sc = script(facts, segs)
    report = writer.verify(sc)
    assert report["facts_unverified"] == ["f2"]
    assert report["verified"] == 1 and "403" in report["facts"][1]["error"]
    assert writer.verify(script(facts, [dict(segs[0], facts=["f1"])]))["ok"]
    assert sc["segments"][0]["facts"] == ["f1", "f2"]


def test_payoff_keeps_its_verified_figure_when_the_exact_total_has_no_receipt(web):
    quote = "Toy Story opened at number one with $29.1 million over the weekend."
    web.routes[GOOD] = page(quote)
    sc = script([dict(id="f3", quote=quote, url=GOOD)],
                [dict(say="It opened at number one.", beat="payoff", facts=["f3"],
                      show=[dict(text="$29,140,617", role="figure"), dict(text="$29.1M", role="figure")])])
    repaired = writer.repair_display(sc, writer.verify(sc))
    assert repaired["segments"][0]["show"] == [dict(text="$29.1M", role="figure")]
    assert repaired["segments"][0]["say"] == sc["close_line"]
    assert writer.verify(repaired)["ok"]


def test_a_quote_copied_off_a_table_row_is_found_letter_for_letter(web):
    web.routes[GOOD] = ("<table><tr><td>Nov 24-26</td><td>Thanksgiving 3-day weekend gross of Toy Story</td><td>1</td>"
                        "<td>$29,140,617</td></tr></table>")
    rep = writer.verify(script([dict(id="f1", claim="c", quote="Nov 24-26Thanksgiving 3-day weekend gross of Toy Story 1 $29,140,617", url=GOOD),
                                dict(id="f2", claim="c", quote="Nov 24-26Thanksgiving 3-day weekend gross of Toy Story 1 $29,140,618", url=GOOD),
                                dict(id="f3", claim="c", quote="Nov 24-26Thanksgiving 3-day", url=GOOD)],
                               [dict(say="x", beat="hook", facts=["f1", "f2", "f3"], show=[])]))
    assert [r["found"] for r in rep["facts"]] == [True, False, False]
    assert rep["facts"][2]["thin"] and "bare number or date" in rep["facts"][2]["missing"]      # a bare row verifies nothing


def test_recovered_source_receipt_follows_its_exact_quote(web):
    web.routes[LIVE] = 403
    sc = script([dict(id="f1", quote=QUOTE, url=LIVE)],
                [dict(say="Woody threw Buzz out.", beat="hook", facts=["f1"], show=[])])
    receipt = {(LIVE, QUOTE): dict(read="prior", source=GOOD)}
    report = writer.verify(sc, previous=receipt)
    assert report["ok"] and report["facts"][0]["source"] == GOOD
    sc["facts"][0]["quote"] = "A different quotation."
    assert writer.verify(sc, previous=receipt)["facts_unverified"] == ["f1"]


def test_a_list_ordinal_is_not_a_figure_but_a_rank_is(web):
    web.routes[GOOD] = page("Toy Story was the highest grossing domestic film of 1995.")
    facts = [dict(id="f1", claim="top film", quote="Toy Story was the highest grossing domestic film of 1995.", url=GOOD)]
    segs = [dict(say="Three things.", beat="hook", facts=["f1"], show=[dict(text="1995", role="figure")]),
            dict(say="One.", beat="setup", facts=[], show=[dict(text="1.", role="ordinal")]),
            dict(say="Two.", beat="setup", facts=[], show=[dict(text="2.", role="ordinal")]),
            dict(say="Three.", beat="payoff", facts=["f1"], show=[dict(text="3.", role="ordinal")])]
    assert writer.verify(script(facts, segs))["ok"]          # 1., 2., 3. number the film's own list
    lone = json.loads(json.dumps(segs[:2]))                  # a lone "1." is no list: it is read as a figure
    assert writer.verify(script(facts, lone))["numbers_unbacked"] == ["1"]
    rank = [dict(segs[0], show=[dict(text="1995 · #1 DOMESTIC", role="figure")])]
    assert writer.verify(script(facts, rank))["numbers_unbacked"] == ["1"]
    dressed = [dict(segs[0], show=[dict(text="#1", role="ordinal")]), dict(segs[1], show=[dict(text="#2 2020", role="ordinal")])]
    assert writer.verify(script(facts, dressed))["numbers_unbacked"] == ["1", "2", "2020"]


def test_an_unbacked_number_leaves_the_screen_not_the_film(web):
    web.routes[GOOD] = page("Toy Story was the highest grossing domestic film of 1995.")
    facts = [dict(id="f1", claim="top film", quote="Toy Story was the highest grossing domestic film of 1995.", url=GOOD)]
    segs = [dict(say="It topped the year.", beat="payoff", facts=["f1"],
                 show=[dict(text="1995 · #1 DOMESTIC", role="figure"), dict(text="1995", role="figure")])]
    sc = script(facts, segs)
    repaired = writer.repair_display(sc, writer.verify(sc))
    assert writer.verify(repaired)["ok"]
    assert repaired["segments"][0]["show"] == [dict(text="1995", role="figure")]
    assert repaired["segments"][0]["say"] == sc["segments"][0]["say"]

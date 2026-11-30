"""Exercise whole-script revision and idea recovery on four saved factory scripts and their verified banks."""
import copy
import json
import os
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import writer  # noqa: E402
from test_facts import page, web  # noqa: E402,F401
from test_line_support import use  # noqa: E402


def quiet(m):
    pass


def fixture(rid):
    return json.load(open(os.path.join(HERE, "fixtures_fix64", f"{rid}.json")))


def serve(web, *fx):
    """The saved pages: every saved fact's quote is on its url."""
    by_url = {}
    for f in fx:
        for fact in f["script"]["facts"] + f["bank"]["facts"]:
            by_url.setdefault(fact["url"], set()).add(fact["quote"])
    for url, quotes in by_url.items():
        web.routes[url] = page(*sorted(quotes))


RESTATED = {"214460": "Manufacturers refused to license the bagless design, and Dyson launched it under his own name.",
            "5fbbbf": "Three M gave free samples in Boise and asked the people who tried them if they would buy."}


@pytest.mark.parametrize("rid,beat,k", [
    ("214460","close",14), ("5fbbbf","close",12), ("4ef100","turn",7), ("c7d6b0","close",11)])
def test_source_measurements_reach_the_revision_of_the_recorded_beat(web, tmp_path, monkeypatch, rid, beat, k):
    import wf3
    import story_chain
    fx = fixture(rid)
    serve(web,fx)
    original = fx["script"]
    bank = fx["bank"]
    sheet = {"sheet":[], "meaning_line":original["segments"][-1]["say"]}
    note = "Restate the consequence using the original source."
    quote = next(f["quote"] for f in original["facts"] if f["id"] in original["segments"][k]["facts"])
    replacement = RESTATED.get(rid, quote)
    monkeypatch.setattr(writer,"spine_bank", lambda *args,**kw: (bank,[]))
    monkeypatch.setattr(story_chain,"plan", lambda *args: (sheet,{}))
    monkeypatch.setattr(wf3,"timed", lambda ctx,sc: {"close_s":4})
    def measure(sc, verified):
        assert verified and sc["segments"][k] == original["segments"][k]
        return {"support":{k:{"ok":False,"why":note}}, "spine":{beat:{"carried":False,"line":k}}}, []
    monkeypatch.setattr(writer,"measurements",measure)
    def write(*args,notes,sheet):
        sc = copy.deepcopy(original)
        if notes is not None:
            findings = json.loads(notes)["measurements"]
            assert findings["support"][str(k)]["why"] == note
            assert findings["spine"][beat]["line"] == k
            sc["segments"][k]["say"] = replacement
        return sc, {}
    monkeypatch.setattr(writer,"write_from_bank",write)
    ctx = types.SimpleNamespace(run_dir=str(tmp_path),args={},log=quiet)
    result = wf3.from_spine(ctx,fx["idea"],{},[],0)
    assert result["ok"] and result["script"]["segments"][k]["say"] == replacement
    assert result["script"]["segments"][k]["facts"] == original["segments"][k]["facts"]
    assert result["verify"]["facts"] and all(f["found"] for f in result["verify"]["facts"])


def stage(web, tmp_path, monkeypatch, fixtures, hold_ok, replacements=()):
    """wf3.script on saved descriptors: the bank, the script and the idea of each fixture; hold_ok(title) says whether the
    spine of that idea holds. Returns (wf3, ctx, ideas_out, log)."""
    import wf3
    serve(web, *fixtures)
    by = {f["idea"]["title"]: f for f in fixtures}
    def prepare(ctx,pick,card,spend,n,verified=()):
        fx = by[pick["title"]]
        if not hold_ok(fx["script"]["title"]):
            return dict(ok=False,tried=dict(title=pick["title"],why="The underlying source is unavailable."))
        return dict(ok=True,script=fx["script"],verify=writer.verify(fx["script"]),bank=fx["bank"])
    monkeypatch.setattr(wf3, "from_spine", prepare)
    monkeypatch.setattr(wf3, "able_cards", lambda ctx: [dict(id="window", name="Window", look="framed", buildable=True),
                                                        dict(id="archive", name="Archive", look="grain", buildable=True)])
    swept = []
    monkeypatch.setattr(wf3, "replacement_ideas", lambda ctx, avoid, able, style, spend: (swept.append(list(avoid)), list(replacements))[1])
    log = []
    ctx = types.SimpleNamespace(run_dir=str(tmp_path), log=log.append, args={"ear": False, "annotate": False, "timing": False})
    ideas_out = dict(ideas=[dict(f["idea"], supply=dict(ok=True)) for f in fixtures if f not in replacements])
    return wf3, ctx, ideas_out, log, swept


def test_3_a_run_whose_only_idea_cannot_stand_takes_a_replacement_idea(web, tmp_path, monkeypatch):
    dead, good = fixture("214460"), fixture("4ef100")
    rep_idea = dict(good["idea"], supply=dict(ok=True))
    wf3, ctx, ideas_out, log, swept = stage(web, tmp_path, monkeypatch, [dead, good], lambda t: t == good["script"]["title"], [rep_idea])
    ideas_out["ideas"] = [dict(dead["idea"], supply=dict(ok=True))]
    r = wf3.script(ctx, ideas_out)                                          # the old stage: "no idea's spine stands on verified quotes"
    assert r["idea"] == good["idea"]["title"] and [t["title"] for t in r["ideas_tried"]] == [dead["idea"]["title"]]
    assert swept == [[dead["idea"]["title"]]] and any("replacement round 1" in m for m in log)


def test_3_every_idea_of_the_list_is_tried_not_only_the_first_three(web, tmp_path, monkeypatch):
    fxs = [fixture("214460"), fixture("5fbbbf"), fixture("c7d6b0"), fixture("4ef100")]
    wf3, ctx, ideas_out, log, swept = stage(web, tmp_path, monkeypatch, fxs, lambda t: t == fxs[3]["script"]["title"])
    r = wf3.script(ctx, ideas_out)
    assert r["idea"] == fxs[3]["idea"]["title"] and len(r["ideas_tried"]) == 3 and not swept


def test_a_verified_idea_reaches_the_film_with_its_original_source_receipts(web,tmp_path,monkeypatch):
    first = fixture("5fbbbf")
    wf3,ctx,ideas_out,_,_ = stage(web,tmp_path,monkeypatch,[first],lambda title: True)
    result = wf3.script(ctx,ideas_out)
    assert result["idea"] == first["idea"]["title"] and not result["ideas_tried"]
    assert all(row["found"] for row in result["verify"]["facts"])


def test_3_only_when_no_idea_can_be_found_the_stage_stops_with_a_precise_reason(web, tmp_path, monkeypatch):
    dead = fixture("214460")
    wf3, ctx, ideas_out, log, swept = stage(web, tmp_path, monkeypatch, [dead], lambda t: False)
    with pytest.raises(RuntimeError, match=r"no idea's spine stands on verified quotes .*1 ideas tried, replacements searched 2 times"):
        wf3.script(ctx, ideas_out)
    assert len(swept) == wf3.REPLACEMENT_ROUNDS


def test_3_replacement_ideas_avoid_what_was_tried_and_keep_the_delivery_style(web, tmp_path, monkeypatch):
    import wf3
    seen = {}

    def find(form, cards, avoid=(), line=None, n=3, delivered=""):
        seen.update(cards=[c["id"] for c in cards], avoid=list(avoid))
        return [dict(title="New one", style="archive", subject="x"), dict(title="New two", style="window", subject="y")], dict(web_searches=1)
    monkeypatch.setattr(writer, "find_ideas", find)
    monkeypatch.setattr(wf3, "ledger_rows", lambda ctx: [dict(idea="Delivered one")])
    monkeypatch.setattr(wf3, "probe", lambda i: dict(ok=True, covered=3, pictures=6))
    monkeypatch.setattr(wf3, "spine_probe", lambda i: dict(beats=dict(hook=True), share=1.0, ok=True))
    monkeypatch.setattr(wf3.DL, "prompt_block", lambda wf: "")
    (tmp_path / "batch" / "work" / "r1").mkdir(parents=True)
    json.dump(dict(ideas=[dict(title="Sibling film", subject="sibling")]), open(tmp_path / "batch" / "plan.json", "w"))
    ctx = types.SimpleNamespace(run_dir=str(tmp_path / "batch" / "work" / "r1"), log=quiet, workflow="wf3",
                                args=dict(line=None, shared_style_root="/x", batch_previous=["Earlier"]))
    able = {"window": dict(id="window"), "archive": dict(id="archive")}
    spend = []
    out = wf3.replacement_ideas(ctx, ["Tried one"], able, "window", spend)
    assert seen["cards"] == ["window"] and {"Tried one", "Delivered one", "Earlier", "sibling"} <= set(seen["avoid"])
    assert [i["style"] for i in out] == ["window", "window"] and spend

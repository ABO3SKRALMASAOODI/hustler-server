"""Empty picture supply never leaves one bare face (17 Dec 2026 rating, films 13 and 14).

Film 13 held the speaker 7.8 s (34.3-42.1) and film 14 10.6 s (16.5-27.1). Both records said film.ok false and both
films were delivered that way: once research and the depiction ladder were spent, the render stopped repairing. The
film check's own bare holds now drive the repair: a type card from what is said there, then real framing changes.
"""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "_shell"))
import wf1_hold_fill as HF  # noqa: E402

FPS, LEAD = 30, 3
# film 13's close, on its own clock: "These are the five pillars of content which get maximum views in India. I think
# around the globe, it's going to be something around this only."
SAID = ("These are the five pillars of content which get maximum views in India. I think around the globe, it's going "
        "to be something around this only.").split()
WORDS = [dict(w=w, start=34.2 + 0.36 * i, end=34.2 + 0.36 * i + 0.3) for i, w in enumerate(SAID)]


class LLM:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def ask(self, system, content, **kw):
        self.asked.append(json.loads(content))
        return json.dumps(self.answer), dict(input=1, output=1)

    @staticmethod
    def json_block(text):
        return json.loads(text)


def test_a_bare_stretch_gets_a_card_of_what_is_said_and_framing_changes_for_the_rest():
    llm = LLM({"cards": [dict(stretch=0, first=2, last=4, lines=["five", "pillars of content"], key=0, kind="number")]})
    step = HF.next_step(None, [[34.3, 42.1]], WORDS, {}, llm, FPS, LEAD)
    assert step["level"] == 1 and len(step["cards"]) == 1
    card = step["cards"][0]
    a, b = card["f"]
    # on the words that say it, inside the stretch, a readable beat but never a held card
    assert 34.3 * FPS <= a < b <= 42.1 * FPS
    assert HF.CARD_MIN_S * FPS <= b - a <= HF.CARD_MAX_S * FPS
    assert card["lines"] == ["five", "pillars of content"]
    assert llm.asked[0]["stretches"][0]["say"].startswith("These are the five")
    # what the card leaves is cut by framing changes: no run of one framing inside the stretch outlasts BREAK_S
    edges = sorted({int(34.3 * FPS), int(42.1 * FPS), a, b, *[x for br in step["breaks"] for x in br]})
    assert max(y - x for x, y in zip(edges, edges[1:])) <= HF.BREAK_S * FPS + 1


def test_a_stretch_the_model_gives_no_card_is_still_filled_by_framing_changes():
    llm = LLM({"cards": []})
    step = HF.next_step(None, [[16.5, 27.1]], [dict(w="x", start=16.0 + i * 0.4, end=16.3 + i * 0.4) for i in range(30)],
                        {}, llm, FPS, LEAD)
    lo, hi = int(16.5 * FPS), int(27.1 * FPS)
    edges = sorted({lo, hi, *[x for br in step["breaks"] for x in br]})
    assert step["breaks"] and max(y - x for x, y in zip(edges, edges[1:])) <= HF.BREAK_S * FPS + 1


def test_what_still_measures_bare_cuts_tighter_and_then_the_measure_is_on_record():
    llm = LLM({"cards": []})
    one = HF.next_step(None, [[16.5, 27.1]], WORDS, {}, llm, FPS, LEAD)
    two = HF.next_step(one, [[20.0, 27.1]], WORDS, {}, llm, FPS, LEAD)
    assert two["level"] == 2 and two["tight"] is True and len(two["holds"]) == 2
    assert HF.next_step(two, [[20.0, 27.1]], WORDS, {}, llm, FPS, LEAD) is None
    assert HF.next_step(one, [], WORDS, {}, llm, FPS, LEAD) is None


def test_the_take_cuts_to_a_close_framing_and_back_inside_a_bare_stretch():
    import wf1_film
    cuts = [dict(t0=0.0, t1=50.0, faces=[dict(box=[0.4, 0.1, 0.6, 0.4], eyes=[0.5, 0.2])])]
    pieces = wf1_film.take_pieces(cuts, 50.0, closes=[[600, 700]], fps=FPS, lead=LEAD)
    spans = [(p["f"][0], p["f"][1], p["punch"]) for p in pieces]
    assert (600, 700, True) in spans
    assert any(b == 600 and not punch for a, b, punch in spans) and any(a == 700 and not punch for a, b, punch in spans)


def test_the_render_fills_the_holds_its_film_check_names_once_research_is_spent(tmp_path, monkeypatch):
    import wf1_short as wf
    supply = tmp_path / "supply"
    supply.mkdir()
    pack = dict(holds_researched=2, coverage=dict(words=WORDS, face_holds=[], story={}))
    (supply / "pack.json").write_text(json.dumps(dict(pack=pack)))
    film = tmp_path / "film.mp4"
    film.write_bytes(b"x")
    logs = []
    ctx = SimpleNamespace(supply=str(supply), log=logs.append)
    llm = LLM({"cards": [dict(stretch=0, first=2, last=4, lines=["five pillars"], key=0, kind="number")]})
    monkeypatch.setattr(wf, "_llm", lambda: llm)
    rd = dict(film=str(film), measured_cuts=dict(cuts=30, cuts_per_10s=6.4, longest_hold_s=7.8, seconds=46.8,
                                                 holds=[[34.3, 42.1]]))
    sc = dict(beats=dict(pictures=[{}] * 18, style="footage-cut"))
    assert wf._fill_bare_holds(ctx, {}, sc, rd) is True
    stored = json.loads((supply / "pack.json").read_text())["pack"]["hold_fill"]
    assert stored["level"] == 1 and stored["cards"][0]["lines"] == ["five pillars"]
    # the next build hands the fill to the film
    assert "knobs[\"hold_fill\"] = pack[\"hold_fill\"]" in open(os.path.join(os.path.dirname(__file__), "wf1_short.py")).read()
    # nothing bare: nothing laid
    rd["measured_cuts"] = dict(rd["measured_cuts"], holds=[[10.0, 15.0]], longest_hold_s=5.0)
    assert wf._fill_bare_holds(ctx, {}, sc, rd) is False


def test_the_payoff_line_gets_its_own_type_moment_clear_of_the_face():
    """17 Dec rating: film 13 printed its payoff across the speaker's brows; film 14 shrank him to a strip for it."""
    llm = LLM({"cards": [dict(stretch=0, first=20, last=23, lines=["not going", "to do any of this"], key=0, kind="phrase"),
                         dict(stretch=0, first=24, last=25, lines=["second"], key=0, kind="phrase")]})
    pay_words = WORDS + [dict(w=w, start=42.0 + 0.3 * i, end=42.25 + 0.3 * i) for i, w in
                         enumerate("Day one, our value system is like, we're not going to do any of this.".split())]
    step = HF.next_step(None, [], pay_words, {}, llm, FPS, LEAD, payoff=[42.0, 46.0])
    assert step["level"] == 1 and step["breaks"] == []
    assert llm.asked[0]["stretches"][0].get("payoff") is True
    cards = [c for c in step["cards"] if c.get("payoff")]
    assert len(cards) == 1 and 42.0 * FPS <= cards[0]["f"][0] < cards[0]["f"][1] <= 46.0 * FPS + 1
    # once laid, a film with nothing bare is done
    assert HF.next_step(step, [], pay_words, {}, llm, FPS, LEAD, payoff=[42.0, 46.0]) is None


def test_the_payoff_close_up_is_never_a_panel_of_him_on_a_page():
    """17 Dec rating, film 14: the payoff line shrank the speaker to a strip on grey (51.1-55.5)."""
    import wf1_film
    faces = [[.40, .20, .30, .45]]
    medium = dict(who="speaker", punch=False)
    assert wf1_film.live_panel(medium, .316, faces, None, None, False) is True
    assert wf1_film.live_panel(dict(medium, punch=True), .316, faces, None, None, False) is False
    assert wf1_film.live_panel(dict(medium, punch=True), .316, [[.4, .2, .1, .2]], (.1, .6), None, False) is False


def test_a_long_bare_stretch_outside_every_window_takes_a_spare_picture_checked_on_its_own_words():
    """Coherence round 4, Ghodsi 14: one framing held 19 s while found pictures sat unused, because the planner gave
    those lines no window and fill_holes fills only inside windows. A stretch over STRETCH_S outside every window takes
    spare pictures, each checked against the words under it; one the check turns down is not placed."""
    import wf1_film
    FPS = wf1_film.FPS
    clip = lambda n: dict(path=f"/c/{n}.mp4", seconds=2.0, subject="Coding")  # noqa: E731
    coverage = dict(windows=[dict(name="Coding", must_show="coding agents at work", t0=0.0, t1=3.5)])
    ins = [[wf1_film.LEAD_F, wf1_film.LEAD_F + 3 * FPS, "clip", "Coding", dict(clip("shown"), window=0, src=[0, 1.5])]]
    footage = {0: [clip("shown"), clip("ide"), clip("terminal"), clip("unfit")]}
    checked = []

    def checker(rows):
        checked.extend(r for r in rows)
        ok = [r for r in rows if r[4]["path"] != "/c/unfit.mp4"]
        return ok, dict(placements=[], spend=[dict(usd=0.0)])
    last = wf1_film.LEAD_F + 20 * FPS
    out, rep = wf1_film.fill_stretches(ins, coverage, footage, {}, dict(segments=[dict(say="a", pictures=[])]), [0],
                                       wf1_film.LEAD_F + FPS, last, [], checker)
    added = [x for x in out if x[4].get("stretch_fill")]
    assert added and all(x[0] >= ins[0][1] for x in added)                       # only on the bare take after the window
    assert all(x[4]["window"] is None and x[4]["clause"] is None for x in checked)  # judged on the words under them
    assert "/c/unfit.mp4" not in {x[4]["path"] for x in out} and "/c/shown.mp4" not in {x[4]["path"] for x in added}
    assert rep["proposed"] == len(checked) and rep["accepted"] == len(added)

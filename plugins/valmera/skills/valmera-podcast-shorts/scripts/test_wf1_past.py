"""The black-and-white past follows the story (9 Dec 2026, Raj Shamani rating cause 8): the take stays in colour, and a
picture takes the past finish only where the story is told in the past AND a model reading its provenance says it shows
that past. A memory finish the Director laid over a section is laid only over those pictures."""
import json

import wf1_past


SEGMENTS = ["Fifty people watched my first episode.", "I uploaded it from my bedroom in 2017.",
            "Today the show gets 1.6 billion views a month."]


def test_only_pictures_over_past_sentences_are_read_and_only_those_the_model_calls_past_take_it(tmp_path):
    asked = []

    def ask(system, content, **kw):
        asked.append(content)
        return json.dumps({"pictures": [{"id": 0, "past": True, "why": "a 2017 vlog"},
                                        {"id": 1, "past": False, "why": "the studio today"}]}), {}
    rows = [(1, {"path": "old_vlog.mp4", "source": {"title": "My first podcast episode (2017)", "channel": "Raj Shamani"}}),
            (1, {"path": "studio_today.mp4", "source_evidence": {"title": "Inside the studio 2026"}}),
            (2, {"path": "views.png"})]                                   # over the present: never asked, never past
    got = wf1_past.past_pictures(SEGMENTS, [0, 1], rows, interview={"upload_date": "20261118"}, ask=ask, cache_dir=str(tmp_path))
    assert got == {"old_vlog.mp4": True, "studio_today.mp4": False}
    assert "views.png" not in asked[0] and "S1 PAST" in asked[0] and "S2 PAST" not in asked[0]
    again = wf1_past.past_pictures(SEGMENTS, [0, 1], rows, interview={"upload_date": "20261118"},
                                   ask=lambda *a, **k: (_ for _ in ()).throw(AssertionError("cached")), cache_dir=str(tmp_path))
    assert again == got                                                   # one reading a film


def test_no_reading_keeps_every_picture_in_the_present():
    def broken(*a, **k):
        raise RuntimeError("route down")
    assert wf1_past.past_pictures(SEGMENTS, [1], [(1, {"path": "a.mp4"})], ask=broken) == {}
    assert wf1_past.past_pictures(SEGMENTS, [], [(1, {"path": "a.mp4"})], ask=broken) == {}


def test_a_memory_finish_is_laid_only_over_the_pictures_of_the_past():
    asks = [{"dev": "finish", "id": "ds16", "surface": "gate", "f": [100, 900]},
            {"dev": "finish", "id": "ds40", "surface": "projector", "f": [1000, 1200]},
            {"dev": "finish", "id": "ds50", "surface": "thermal", "f": [1300, 1400]},
            {"dev": "type_run", "id": "dr3", "f": [534, 600]}]
    out, notes = wf1_past.past_finishes(asks, [(200, 260), (255, 300), (700, 720)])
    gate = [a for a in out if str(a["id"]).startswith("ds16")]
    assert [a["f"] for a in gate] == [[200, 300], [700, 720]]            # the 87% section became the past pictures' frames
    assert not any(str(a["id"]).startswith("ds40") for a in out)          # no picture of the past: the present keeps colour
    assert any(a["id"] == "ds50" for a in out) and any(a["id"] == "dr3" for a in out)
    assert any("ds40" in n for n in notes)

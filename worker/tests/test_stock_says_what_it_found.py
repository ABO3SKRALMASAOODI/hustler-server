"""p6798 / p6721 (#3139, #1619, #1595): stock search keeps the kind and count asked and says plainly
what it could not find (15 Dec 2026)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import stock                                                 # noqa: E402


def _hit(i, kind="video", **kw):
    return {"provider": "pexels", "kind": kind, "id": f"pexels:{kind}:{i}", "width": 1920, "height": 1080,
            "duration_s": 5, "description": f"clip {i}", **kw}


def test_count_over_eight_reaches_the_libraries(monkeypatch):
    asked = {}

    def pexels(query, kind, orientation, count):
        asked["count"] = count
        return [_hit(i) for i in range(count)]
    monkeypatch.setattr(stock, "PEXELS_KEY", "k")
    monkeypatch.setattr(stock, "PIXABAY_KEY", "")
    monkeypatch.setattr(stock, "NAMED_ROUTE", False)
    monkeypatch.setattr(stock, "_pexels_search", pexels)
    hits = stock.search("stomach pain", kind="video", count=20)
    assert asked["count"] == 20 and len(hits) == 20


def test_named_route_keeps_the_kind_asked_and_says_what_it_lacked(monkeypatch):
    import broll_source
    monkeypatch.setattr(broll_source, "find_named",
                        lambda sub, kind, count, also=(): ([_hit(1, kind="photo"), _hit(2, kind="photo")], {}))
    try:
        stock._named_hits([{"name": "Germany"}], "video", 8, [], query="bird in germany")
        raise AssertionError("photos must not come back for kind=video")
    except stock.NamedNotFound as e:
        assert "No checked video of Germany" in str(e) and "kind='photo'" in str(e)
    monkeypatch.setattr(broll_source, "find_named",
                        lambda sub, kind, count, also=(): (
                            [_hit(3)] if sub["name"] == "A" else [], {"say": f"No picture of {sub['name']}."}))
    hits = stock._named_hits([{"name": "A"}, {"name": "B"}], "video", 8, [], query="a and b")
    assert [h["id"] for h in hits] == ["pexels:video:3"]
    assert "No picture of B." in stock.LAST_NOTES.pop("a and b")


def test_reply_says_none_shows_the_subject_and_the_short_count():
    import agent_tools
    hits = [_hit(i, description="a close-up of skin", shows_query=False) for i in range(8)]
    note = agent_tools._stock_found_note("mosquito", "video", 20, hits)
    assert "8 found of the 20 asked for" in note
    assert "NOT FOUND: none of these 8 visibly shows \"mosquito\"" in note
    some = [_hit(1, shows_query=True), _hit(2, shows_query=False)]
    note = agent_tools._stock_found_note("mosquito", "video", 2, some)
    assert "1 of these 2 do not visibly show" in note and "NOT FOUND" not in note


def test_naming_rule_keeps_a_generic_subject_in_a_named_place():
    import broll_source
    assert "a bird, photographed in Germany" in broll_source.NAME_SYSTEM

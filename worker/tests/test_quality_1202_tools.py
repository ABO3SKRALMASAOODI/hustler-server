"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


def test_erase_window_in_program_seconds_lands_on_the_mark():
    # p6493 (#2243): the end card's PROGRAM window 54.2-57.6 s was erased
    # at SOURCE 54.2-57.6 s of a 167 s source cut to 54.6 s.
    from types import SimpleNamespace as NS
    edl = {"keep": [[0.0, 30.0], [80.0, 90.0], [152.6, 167.2]]}
    ctx = NS(workdir="/nonexistent", proxy_path=lambda: None)
    a, b, note = agent_tools._erase_source_window(ctx, edl, 54.2, 54.6)
    # source 54.2 is cut, so the program reading wins outright
    assert (a, b) == (166.8, 167.2) and "PROGRAM" in note
    # a source window the program plays where the mark is stays as passed
    a, b, note = agent_tools._erase_source_window(ctx, edl, 160.0, 161.0)
    assert (a, b, note) == (160.0, 161.0, "")


def test_erase_ids_are_never_reissued_and_one_region_comes_out(monkeypatch):
    from types import SimpleNamespace as NS
    ctx = NS()
    assert agent_tools._next_erase_id(ctx, [{"id": "er4"}, {"id": "pa1"}]) == "er5"
    # er1-er6 were replaced by one patch: the next id is still er7
    assert agent_tools._next_erase_id(ctx, []) == "er6"
    assert agent_tools._next_erase_id(ctx, []) == "er7"
    calls = {}
    monkeypatch.setattr(agent_tools, "_apply_patches",
                        lambda c, items, what, drop=None: calls.update(
                            items=items, drop=drop) or "EDL v2 -> v3: " + what)
    patch = {"id": "pa1", "regions": [{"id": "er4"}, {"id": "er5"},
                                      {"id": "er6"}]}
    ctx = NS(latest_edl=lambda: {"json": {"keep": [[0, 9]],
                                          "patches": [patch]}})
    res = agent_tools.remove_erase(ctx, "er5")
    assert [r["id"] for r in calls["items"]] == ["er4", "er6"]
    assert calls["drop"] == [patch] and "kept er4, er6" in res

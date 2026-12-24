"""The first film follows what the footage is, as its planner read it
(p6917, #3563: a riser, an impact and a yellow word slam over a funeral)."""
import types

import first_cut
import first_film_sound


def test_both_planner_prompts_ask_what_the_footage_is():
    for system in (first_cut.SCOUT_SYSTEM, first_cut.TRIM_SYSTEM,
                   first_cut._with_broll(first_cut.SCOUT_SYSTEM, True)):
        assert "REGISTER" in system
        assert '"register": "solemn|calm|lively"' in system


def test_the_planners_register_is_kept_and_nothing_else():
    ctx = types.SimpleNamespace()
    assert first_cut.note_register(ctx, {"register": "Solemn"}) == "solemn"
    assert first_cut.register(ctx) == "solemn"
    other = types.SimpleNamespace()
    assert first_cut.note_register(other, {"register": "sad-ish"}) is None
    assert first_cut.register(other) is None


def test_a_solemn_film_gets_no_risers_or_impacts(monkeypatch):
    from score import sound

    def no_design(*a, **k):
        raise AssertionError("the sound designer ran on a solemn film")
    monkeypatch.setattr(sound, "design", no_design)
    written = []
    ctx = types.SimpleNamespace(
        first_cut_register="solemn",
        latest_edl=lambda: {"json": {"keep": [[0.0, 14.0]]}},
        apply_score=lambda edl, why: written.append(edl))
    report = first_film_sound.chain(ctx)
    assert report == {"register": "solemn", "placed_on_chain": 0}
    assert ctx.first_cut_phases["chain_sound"]["register"] == "solemn"
    assert not written


def test_a_calm_film_s_key_line_rises_in(monkeypatch):
    calls = []
    monkeypatch.setattr(first_cut, "_keep", lambda ctx: [[0.0, 30.0]])
    monkeypatch.setattr(first_cut, "_run",
                        lambda ctx, steps, tool, args, started: calls.append((tool, args)) or "OK")
    monkeypatch.setattr(first_cut, "_ok", lambda r: True)
    ctx = types.SimpleNamespace(latest_edl=lambda: {"json": {"keep": [[0.0, 30.0]]}})
    for soft, entrance in ((True, "rise"), (False, "pop")):
        calls.clear()
        first_cut.beat_slams(ctx, [], 0.0, [(10.0, 10.8, "keepsake")], 3.0, None, soft=soft)
        slams = [a for t, a in calls if t == "add_motion_graphic"]
        assert slams and slams[0]["params"]["entrance"] == entrance

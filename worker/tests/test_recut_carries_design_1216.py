"""#2705 (p6845): the typed re-cut of a first cut dropped its title, its cards and its sounds, and
nothing replaced them. The opening title keeps opening the film, a card moves to the moment it sat
on, the whole-film look carries, and a sound placed on a cut stays on a cut of the re-cut film."""
import agent_loop
import timeline
from timeline import Timeline


FIRST_CUT = {
    "keep": [[10.0, 14.0], [40.0, 46.0], [80.0, 84.0]],          # 14 s of a 120 s upload
    "motion": [{"id": "mg1", "template": "hook_title", "start": 0.0, "end": 3.0, "params": {"text": "Um teólogo roubou uma pera"}},
               {"id": "mg2", "template": "lower_third", "start": 6.0, "end": 8.0, "params": {"text": "Agostinho"}}],
    "fx": [{"id": "look.base", "type": "grade_window", "start": 0.0, "end": 14.0, "stage": "screen", "contrast": 1.1}],
    "sfx": [{"id": "s1", "storage_key": "sound:whoosh", "at": 4.0}],
}


def test_the_reset_carries_the_title_the_cards_and_the_look():
    fresh, carried, dropped = agent_loop._upload_carrying_first_cut(FIRST_CUT, 120.0)
    mg = {m["id"]: m for m in fresh["motion"]}
    assert (mg["mg1"]["start"], mg["mg1"]["end"]) == (0.0, 3.0)            # the opening title opens the film
    assert (mg["mg2"]["start"], mg["mg2"]["end"]) == (42.0, 44.0)          # the card on its moment (6 s -> source 42 s)
    assert fresh["fx"][0]["start"] == 0.0 and fresh["fx"][0]["end"] == 120.0
    assert not any("mg1" in d or "mg2" in d or "look.base" in d for d in dropped)


def test_an_opening_hook_title_keeps_the_opening_when_its_footage_is_cut():
    edl = {"keep": [[0.0, 120.0]], "motion": [dict(FIRST_CUT["motion"][0])]}
    old_tl = Timeline([[0.0, 120.0]], [], [])
    edl["keep"] = [[20.0, 30.0], [50.0, 60.0]]
    new_tl = Timeline(edl["keep"], [], [])
    timeline.remap_program_items(edl, old_tl, new_tl)
    assert edl["motion"] and edl["motion"][0]["start"] == 0.0


def test_a_sound_on_a_cut_moves_to_a_cut_of_the_recut_film():
    edl = {"keep": [[10.0, 14.0], [40.0, 46.0]],
           "sfx": [{"id": "s1", "storage_key": "sound:whoosh", "at": 4.0}]}   # on the cut at 4.0 s
    old_tl = Timeline(edl["keep"], [], [])
    edl["keep"] = [[0.0, 5.0], [60.0, 66.0], [90.0, 95.0]]                    # its footage is gone
    new_tl = Timeline(edl["keep"], [], [])
    notes = timeline.remap_program_items(edl, old_tl, new_tl)
    assert edl["sfx"], notes
    assert any(abs(float(edl["sfx"][0]["at"]) - c) <= 0.3 for c in timeline.cut_points(new_tl))


def test_a_sound_inside_a_moment_still_goes_with_it():
    edl = {"keep": [[10.0, 20.0]], "sfx": [{"id": "s1", "storage_key": "sound:pop", "at": 5.0}]}
    old_tl = Timeline(edl["keep"], [], [])
    edl["keep"] = [[30.0, 40.0], [50.0, 60.0]]
    new_tl = Timeline(edl["keep"], [], [])
    timeline.remap_program_items(edl, old_tl, new_tl)
    assert edl["sfx"] == []

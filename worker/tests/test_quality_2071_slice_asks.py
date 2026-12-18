"""#2071 p6740 (11 Dec): a 13-ask brief ran over four slices; slices 2-4 had no
checklist, the repair note put "cannot_tell" asks beside never-made ones in ledger
order, and an ask closing on the film was not progress while repairing. Voice-over
and subtitles were never attempted and the turn stopped as "no progress"."""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import agent_loop  # noqa: E402
from score import asks  # noqa: E402

LEDGER = {"asks": [
    {"id": "a5", "kind": "edit", "want": "Professional text animations", "pass": "titles move"},
    {"id": "a7", "kind": "edit", "want": "Improve colours", "pass": "graded"},
    {"id": "a9", "kind": "edit", "want": "English AI voice-over", "pass": "a voice-over plays"},
    {"id": "a10", "kind": "edit", "want": "Subtitles", "pass": "captions on"},
]}
VERDICT = {"edl_version": 23, "asks": [
    {"id": "a5", "state": "cannot_tell", "seen": "frames show static text"},
    {"id": "a7", "state": "done", "seen": "cinematic grade"},
    {"id": "a9", "state": "not_done", "seen": "voiceover count is 0"},
    {"id": "a10", "state": "not_done", "seen": "captions are off"},
]}


def test_repair_note_puts_never_made_asks_first():
    note = asks.repair_note(LEDGER, VERDICT)
    assert note.index("a9") < note.index("a5") and note.index("a10") < note.index("a5")
    assert "not on the film yet" in note and "could not see it" in note


def test_a_continued_slice_reads_the_ledger_with_the_last_check():
    note = asks.slice_note(LEDGER, VERDICT)
    assert "continues the same request" in note
    assert note.index("a9") < note.index("a5")
    assert "voiceover count is 0" in note
    assert "Already done" in note and "a7" in note.split("Already done")[1]


def test_a_continued_slice_before_any_check_gets_the_whole_ledger():
    note = asks.slice_note(LEDGER, None)
    for i in ("a5", "a7", "a9", "a10"):
        assert i in note


def test_typed_asks_start_hands_the_ledger_to_every_slice():
    ctx = SimpleNamespace()
    cont = {"ask_ledger": dict(LEDGER, cfg={"check": True}), "ask_verdict": VERDICT}
    note = agent_loop._typed_asks_start(ctx, None, {"id": 1}, 1, {}, cont)
    assert "a9" in note and "a10" in note


def _ctx(verdict):
    return SimpleNamespace(
        edit_plan=None, editing_metrics={}, versions_written=[1], write_calls=[],
        rendered_versions={1}, last_visual_critic=None, last_story_review=None,
        last_audio_review=None, images_generated=[], videos_generated=[], urls_fetched=[],
        web_recordings=[], audio_extracted=[], audio_fetched=[], stock_added=[],
        ask_verdict=verdict)


def test_an_ask_closing_on_the_film_is_progress_even_while_repairing():
    before = agent_loop._semantic_progress_marker(_ctx(VERDICT))
    before["verification_rank"] = 1          # repairing: new setters alone are not progress
    frontier = json.loads(json.dumps(agent_loop._serializable_progress_marker(before)))
    closed = json.loads(json.dumps(VERDICT))
    closed["asks"][2]["state"] = "done"
    after = agent_loop._semantic_progress_marker(_ctx(closed))
    assert agent_loop._slice_boundary_resolution(frontier, after, "fp")["action"] == "continue_progress"
    # the same asks done again is not new progress
    again = agent_loop._merge_progress_frontier(frontier, after)
    assert agent_loop._slice_boundary_resolution(again, after, "fp")["action"] == "continue_recovery"


def test_the_ledger_reads_an_open_brief_as_a_finished_edit():
    assert "never for the upload left as it is" in asks.LEDGER_SYSTEM

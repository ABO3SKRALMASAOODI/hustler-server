"""EDIT-CORE wave 4, gate 1128 rater findings: the reply says what the film is, and a new brief is
edited as asked.

p5728 request 2: "Музыкальные дорожки заменены" while the same Night Terrors bed played at the
same level; only its end followed the recut film. p5737 request 1: a reply-checked proposal ask
kept an earlier draft's verdict and was pushed as a film change, the reply said "I can't make
further edits in this session" and "9:16 on the speaker" and gave no proposals. p5737 request 2:
request 1's met "preserve my narration" rode into "edit my fireworks footage to the song" and the
film kept every second of the upload under stock cutaways.

Owner's rule: a fix removes the real error at its source so the product reaches the outcome;
nothing here asserts a refusal.
"""
import json
from types import SimpleNamespace as NS

import agent_loop
import claude_trial
import reply_grounding as g
from score import asks


# ------------------------------------------------------------------ p5728: what changed in the music

def _recut(keep_end, music_end, **music):
    item = {"id": "mus1", "end": music_end, "duck": True, "loop": True, "mute": None, "start": 0.0,
            "duck_db": None, "gain_db": -18.6, "purpose": "energetic music bed, cuts synced to its rhythm",
            "offset_s": None, "duck_mode": "smooth", "fade_in_s": 1.0, "automation": None,
            "fade_out_s": 1.0, "provenance": "valmera_chosen", "storage_key": "music/1/library-mk-334.mp3"}
    item.update(music)
    return {"keep": [[0.0, keep_end]], "music": [item], "speed": [], "inserts": []}


def test_a_bed_that_follows_the_recut_film_to_its_new_end_is_not_a_music_change():
    before, after = _recut(43.12, 43.12), _recut(42.39, 42.39)
    text = g.change_list_text(g.edl_changes(before, after))
    assert "music" not in text, text
    assert not g.layer_changed(before, after, "music")
    assert "cut 0.7s" in text


def test_a_real_music_change_is_named_for_what_changed():
    before = _recut(43.12, 43.12)
    swapped = _recut(43.12, 43.12, storage_key="music/1/library-mk-101.mp3")
    assert g.change_list_text(g.edl_changes(before, swapped)) == "replaced 1 music track"
    assert g.layer_changed(before, swapped, "music")
    louder = _recut(43.12, 43.12, gain_db=-12.0)
    assert g.change_list_text(g.edl_changes(before, louder)) == "changed the music track's level"
    shorter = _recut(43.12, 20.0)
    assert g.change_list_text(g.edl_changes(before, shorter)) == "changed the music track's timing"
    renamed = _recut(43.12, 43.12, purpose="a new note", provenance="user_named")
    assert g.change_list_text(g.edl_changes(before, renamed)) == "nothing in the edit changed"
    assert "added 1 music track" in g.change_list_text(
        g.edl_changes({"keep": [[0.0, 43.12]], "music": []}, before))


# ------------------------------------------------------------------ p5737 request 1: reply-checked asks

class _Ctx(NS):
    def latest_edl(self):
        return {"version": self.version, "json": self.edl}


def _proposal_ledger():
    led = asks.settle({"lang": "en", "asks": [
        {"said": "propose supporting visuals ... subject, action, look and intended timing",
         "want": "The reply proposes supporting visuals, each with its source, subject, action, look and timing.",
         "kind": "edit", "items": [], "how": "reply", "where": "whole film", "pass": "p",
         "write_tool": "add_overlay"},
        {"said": "show a representative preview", "want": "One preview visual early in the film.",
         "kind": "edit", "items": [], "how": "look", "where": "0-10 s", "pass": "p",
         "write_tool": "add_overlay"}]}, {"keep": [[0.0, 51.0]]})
    led["cfg"] = {"check": True}
    return led


def test_a_reply_checked_ask_is_read_again_on_every_new_draft_of_the_same_film(monkeypatch):
    ledger = _proposal_ledger()
    assert asks.reply_bound(ledger["asks"][0]) and not asks.reply_bound(ledger["asks"][1])
    ctx = _Ctx(edl={"keep": [[0.0, 51.0]]}, version=9, ask_ledger=ledger, ask_verdict=None,
               last_preview={"edl_version": 9, "asset_id": 1}, versions_written=[9])
    calls = []

    def check(ctx, ledger, reply_text, *a, **k):
        calls.append(k.get("fixed") or {})
        done = "Proposals:" in reply_text
        return {"asks": [{"id": "a1", "state": "done" if done else "partly", "seen": "s", "line": "l"},
                         {"id": "a2", "state": "done", "seen": "s", "line": "l"}],
                "unasked": [], "usage": {}}
    monkeypatch.setattr(asks, "check", check)
    monkeypatch.setattr(agent_loop, "_turn_change_list", lambda c: "")
    opening = "Your cut keeps all 51 s of your footage with one preview cutaway at 9.8 s. " * 4
    assert agent_loop._asks_check(ctx, opening)
    # Same film, a new draft whose proposals come after the same opening: a1 is asked again on it.
    note = agent_loop._asks_check(ctx, opening + "Proposals: (1) your own golden burst at 15.9 s ...")
    assert "a1" not in calls[-1] and "a2" in calls[-1]
    assert note is None
    assert asks.open_asks(ctx.ask_verdict) == []


def test_notes_name_a_reply_ask_as_reply_work_never_as_a_film_change():
    ledger = _proposal_ledger()
    verdict = {"asks": [{"id": "a1", "state": "partly", "seen": "The reply gives no proposals.", "line": ""},
                        {"id": "a2", "state": "done", "seen": "s", "line": ""}], "unasked": []}
    unmoved = asks.unmoved_note(ledger, verdict)
    assert "Write it in the reply itself" in unmoved
    assert "Change the film" not in unmoved
    assert "you can keep editing this request" in unmoved
    repair = asks.repair_note(ledger, verdict)
    assert "answered in your reply" in repair and "Write it in the reply itself" in repair
    # No ask here keeps the upload's length, so no length guidance rides along.
    assert "source-length" not in repair
    film_open = {"asks": [dict(verdict["asks"][0]), {"id": "a2", "state": "not_done", "seen": "none", "line": ""}],
                 "unasked": []}
    assert "Change the film for each film ask now" in asks.unmoved_note(ledger, film_open)


def test_the_next_write_never_sends_a_reply_ask_to_a_picture_tool():
    ledger = _proposal_ledger()
    ctx = NS(ask_ledger=ledger, turn_tool_outcomes=[], ask_verdict=None)
    note = agent_loop._next_ask_write(ctx)
    assert "One preview visual early in the film" in note
    assert "proposes supporting visuals" not in note
    assert agent_loop._next_ask_write(ctx) == ""


def test_the_trial_note_frames_the_subject_not_a_speaker():
    assert "9:16 on the speaker" not in claude_trial.FIRST_RESULT_NOTE
    assert "9:16 on its subject" in claude_trial.FIRST_RESULT_NOTE


# ------------------------------------------------------------------ p5737 request 2: a new brief

def _ask(said, **kw):
    a = {"said": said, "want": said, "kind": "edit", "items": [], "how": "look", "where": "whole film",
         "pass": said, "span": "whole", "cut": "none", "length": "none", "otherwise": "", "devices": [],
         "write_tool": "", "source_assets": [], "creative_direction": False}
    a.update(kw)
    return a


def _previous():
    return [dict(_ask("propose supporting visuals", how="reply", write_tool="add_overlay"), id="a1", state="partly"),
            dict(_ask("preserve my narration", kind="keep", length="upload", how="measure"), id="a2", state="done")]


def _build(monkeypatch, request, model_asks, decisions):
    answer = {"lang": "en", "asks": model_asks, "previous": decisions}
    monkeypatch.setattr(asks, "_call", lambda *a, **k: (json.loads(json.dumps(answer)),
                                                         {"usd": 0.0, "s": 0.0, "model": "m"}))
    ctx = NS(latest_edl=lambda: {"version": 9, "json": {"keep": [[0.0, 51.0]]}}, index={}, duration=51.0,
             previous_ask_ledger={"asks": _previous()})
    return asks.build(ctx, request)


def test_a_completed_earlier_ask_does_not_ride_into_a_new_brief(monkeypatch):
    request = ("Edit my uploaded fireworks footage like a professional human video editor. "
               "Synchronize cuts with the music rhythm.")
    film = _ask("Edit my uploaded fireworks footage", kind="film", cut="new")
    carried_open = dict(_previous()[0])
    carried_done = dict(_previous()[1])
    for a in (carried_open, carried_done):
        a.pop("id"), a.pop("state")
    ledger = _build(monkeypatch, request, [dict(film, id="a1"), dict(carried_open, id="a2"),
                                           dict(carried_done, id="a3")],
                    [{"id": "a1", "status": "carried", "ask_id": "a2"},
                     {"id": "a2", "status": "carried", "ask_id": "a3"}])
    assert [a["said"] for a in ledger["asks"]] == ["Edit my uploaded fireworks footage",
                                                   "propose supporting visuals"]
    assert not any(a["length"] == "upload" for a in ledger["asks"])
    assert ledger["previous"] == [{"id": "a1", "ask_id": "a2", "status": "carried"},
                                  {"id": "a2", "ask_id": "", "status": "done"}]
    note = asks.editor_note(ledger)
    assert "whole upload" not in note and "cutaways" not in note


def test_an_earlier_ask_the_new_request_says_again_or_reopens_stays(monkeypatch):
    request = "Add music, and preserve my narration."
    done = dict(_previous()[1])
    done.pop("id"), done.pop("state")
    ledger = _build(monkeypatch, request, [dict(_ask("Add music"), id="a1"), dict(done, id="a2")],
                    [{"id": "a1", "status": "dropped", "ask_id": ""},
                     {"id": "a2", "status": "carried", "ask_id": "a2"}])
    assert [a["said"] for a in ledger["asks"]] == ["Add music", "preserve my narration"]
    assert "keeps the upload's whole length" in asks.editor_note(ledger)
    assert "When a whole upload is to be preserved" in asks.editor_note(ledger)
    reopened = _build(monkeypatch, "the narration is cut off at the end", [dict(done, id="a1")],
                      [{"id": "a1", "status": "dropped", "ask_id": ""},
                       {"id": "a2", "status": "reopened", "ask_id": "a1"}])
    assert [a["said"] for a in reopened["asks"]] == ["preserve my narration"]


def test_the_ledger_reads_a_new_brief_as_superseding_the_earlier_request():
    assert "supersedes the earlier request" in asks.LEDGER_SYSTEM
    assert "A completed ask stays done" in asks.LEDGER_SYSTEM

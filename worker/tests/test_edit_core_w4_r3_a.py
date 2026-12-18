"""EDIT-CORE wave 4, round 3 (lane A): the defects of the independent rating R2 (gate 1128).

p5756: a named 16:9 is made by the frame write and checked on the measured frame; cuts are counted
where the source jumps; an open ask keeps driving its own write with measured places, and asks left
open go on in a fresh slice. p5591: a replace finding drives a replacement placement. p5873: a look
ask is judged on the measured numbers, a done row carries over when its layers did not change, and
tiles inside a transition are labelled. p5737: a new brief drops an earlier preview layer.
No model is called: every model answer here is a stub.
"""
import json
import random
from types import SimpleNamespace as NS

import agent_loop
import agent_tools
import ask_targets
from score import asks


def _ask(**kw):
    a = {"said": "x", "want": "y", "kind": "edit", "items": [], "how": "look", "where": "whole film",
         "pass": "z"}
    a.update(kw)
    return a


class _Ctx(NS):
    def latest_edl(self):
        return {"version": self.version, "json": self.edl}

    def write_edl(self, new, desc):
        self.edl = new
        self.version += 1
        self.versions_written.append(self.version)
        self.desc = desc
        return f"EDL v{self.version}: {desc}"


def _track():
    """Two minutes of footage: busy 10-25, 60-75 and 100-110 s with a peak in each, idle between."""
    random.seed(1)
    fps, motion = 4, []
    for i in range(120 * fps):
        t = i / fps
        busy = 10 <= t < 25 or 60 <= t < 75 or 100 <= t < 110
        peak = abs(t - 17) < 0.6 or abs(t - 66) < 0.6 or abs(t - 104) < 0.6
        motion.append((5.0 + 3 * peak if busy else 0.2) + random.random() * 0.1)
    return {"fps": fps, "motion": motion, "duration": 120}


# ------------------------------------------------------------------ p5756 (a): a named frame shape

def _ratio_ledger():
    led = asks.settle({"lang": "es", "asks": [
        _ask(said="Mantén el formato horizontal 16:9", kind="keep", how="measure", frame_ratio="16:9")]}, {})
    led["cfg"] = {"check": True}
    return led


def test_a_named_ratio_is_checked_on_the_measured_frame_not_the_uploads_shape(monkeypatch):
    led = _ratio_ledger()
    assert led["asks"][0]["frame_ratio"] == "16:9" and led["asks"][0]["write_tool"] == "set_frame"
    monkeypatch.setattr(asks, "_call", lambda *a, **k: ({"asks": [{
        "id": "a1", "state": "done", "seen": "Same shape as the source.", "rests_on": ["numbers"],
        "line": "Kept the format.", "fulfilled_by": []}], "unasked": []}, {"usd": 0, "s": 0, "model": "m"}))
    monkeypatch.setattr(asks, "frame_pages", lambda ctx, preview, limit=3, windows=None: [])
    ctx = NS(workdir="/tmp", index={"video": {"width": 1376, "height": 712}})
    v = asks.check(ctx, led, "Kept it.", {"keep": [[0.0, 60.0]]},
                   {"duration_s": 60.0, "edl_version": 2, "width": 926, "height": 480})
    row = v["asks"][0]
    assert row["state"] == "not_done" and "926x480" in row["seen"] and "16:9" in row["seen"]
    # a 16:9 render meets it
    v = asks.check(ctx, led, "Kept it.", {"keep": [[0.0, 60.0]]},
                   {"duration_s": 60.0, "edl_version": 2, "width": 1266, "height": 712})
    assert v["asks"][0]["state"] == "done"


def test_a_named_ratio_the_film_is_not_resolves_to_the_frame_write(monkeypatch):
    led = _ratio_ledger()
    calls = []

    def set_frame(ctx, ratio, mode="crop", **kw):
        calls.append((ratio, mode))
        return ctx.write_edl(dict(ctx.edl, frame={"ratio": ratio, "mode": mode}), f"output frame set to {ratio}")
    monkeypatch.setattr(agent_tools, "set_frame", set_frame)
    monkeypatch.setattr(asks, "check", lambda *a, **k: {"asks": [
        {"id": "a1", "state": "not_done", "seen": "1.93:1", "line": ""}], "unasked": [], "usage": {}})
    monkeypatch.setattr(agent_loop, "_turn_change_list", lambda c: "")
    ctx = _Ctx(edl={"keep": [[0.0, 60.0]]}, version=4, versions_written=[4], ask_ledger=led, ask_verdict=None,
               index={"video": {"width": 1376, "height": 712}},
               last_preview={"edl_version": 4, "width": 926, "height": 480, "duration_s": 60})
    note = agent_loop._asks_check(ctx, "No pude llevarlo a 16:9.")
    assert calls == [("16:9", "crop")] and "FRAME" in note and ctx.edl["frame"]["ratio"] == "16:9"


# ------------------------------------------------------------------ p5756 (b): real cuts

def test_cuts_are_counted_where_the_source_jumps_not_at_split_joins():
    edl = {"keep": [[0.0, 5.0], [5.0, 10.0], [10.0, 12.0], [20.0, 30.0], [30.0, 40.0]]}
    got = asks.facts(edl, {"duration_s": 32.0})
    assert got["cuts"] == 1 and got["kept_stretches"] == 2 and got["joins_inside_continuous_footage"] == 3
    edl["effects"] = {"transition": {"style": "zoom_punch", "scope": "every_cut", "junctions": [0, 1, 2, 3],
                                     "duration_s": 0.3}}
    tr = asks.measured(edl)["transitions"]
    assert tr["on_edit_cuts"] == 1 and tr["edit_cuts"] == 1
    assert "2 kept stretch(es)" in asks.digest(edl)[0].splitlines()[0]


# ------------------------------------------------------------------ p5756 (c): the loop goes on

def _gameplay_ledger():
    led = asks.settle({"lang": "es", "asks": [
        _ask(said="Elimina los momentos aburridos", want="Boring stretches removed", write_tool="cut_range"),
        _ask(said="zooms en momentos importantes", want="Zooms on the important moments",
             write_tool="add_zoom", devices=["zoom"])]}, {})
    led["cfg"] = {"check": True}
    return led


def test_an_open_ask_keeps_driving_its_own_write_with_measured_places(monkeypatch):
    monkeypatch.setattr(ask_targets, "_track", lambda ctx: _track())
    led = _gameplay_ledger()
    edl = {"keep": [[0.0, 120.0]], "effects": {"zooms": [{"start": 16.0, "end": 18.0}]}}
    ctx = _Ctx(edl=edl, version=7, versions_written=[7], ask_ledger=led, has_main_video=True,
               turn_tool_outcomes=[{"tool": "cut_range"}, {"tool": "add_zoom"}],
               ask_verdict={"asks": [{"id": "a1", "state": "partly", "seen": "idle walking at 30 s"},
                                     {"id": "a2", "state": "partly", "seen": "zooms aim at nothing"}]})
    note = agent_loop._next_ask_write(ctx)
    # both tools already ran this request; both asks are still open, so both are sent back
    assert "Use cut_range" in note and "Use add_zoom" in note
    assert "25-60.25 s" in note                               # the longest idle stretch still kept
    peaks = note.split("no camera move yet")[1]
    assert "66" in peaks and "104" in peaks and "17 s" not in peaks   # 17 s already has a zoom
    assert agent_loop._next_ask_write(ctx) == ""              # once per version
    ctx.version = 8                                           # a new version still open: again
    assert "Use cut_range" in agent_loop._next_ask_write(ctx)


def test_asks_left_open_after_unmoved_passes_continue_in_a_fresh_slice(monkeypatch):
    monkeypatch.setattr(ask_targets, "_track", lambda ctx: _track())
    led = _gameplay_ledger()
    monkeypatch.setattr(asks, "check", lambda *a, **k: {"asks": [
        {"id": "a1", "state": "partly", "seen": "s", "line": "l"},
        {"id": "a2", "state": "done", "seen": "s", "line": "l"}], "unasked": [], "usage": {}})
    monkeypatch.setattr(agent_loop, "_turn_change_list", lambda c: "")
    ctx = _Ctx(edl={"keep": [[0.0, 120.0]]}, version=17, versions_written=[17], ask_ledger=led, ask_verdict=None,
               has_main_video=True, turn_tool_outcomes=[], last_preview={"edl_version": 17, "asset_id": 1})
    assert agent_loop._asks_check(ctx, "first") and ctx.ask_resume is None
    assert "changed nothing" in agent_loop._asks_check(ctx, "second")
    # the third answer without a change does not ship the reply with a1 open: a fresh slice gets it
    assert agent_loop._asks_check(ctx, "third") is None
    assert ctx.ask_resume and "cut_range" in ctx.ask_resume and "25-60.25 s" in ctx.ask_resume
    # the fresh slice that again changes nothing is its answer for this film state
    assert agent_loop._asks_check(ctx, "fourth") is None and ctx.ask_resume is None


def test_asks_open_when_the_slice_runs_short_continue_instead_of_shipping(monkeypatch):
    led = _gameplay_ledger()
    monkeypatch.setattr(asks, "check", lambda *a, **k: {"asks": [
        {"id": "a1", "state": "partly", "seen": "s", "line": "l"}], "unasked": [], "usage": {}})
    monkeypatch.setattr(agent_loop, "_turn_change_list", lambda c: "")
    ctx = _Ctx(edl={"keep": [[0.0, 120.0]]}, version=3, versions_written=[3], ask_ledger=led, ask_verdict=None,
               last_preview={"edl_version": 3, "asset_id": 1})
    assert agent_loop._asks_check(ctx, "draft", allow_repair=False) is None
    assert ctx.ask_resume and "not done" in ctx.ask_resume


# ------------------------------------------------------------------ p5591: a replace finding

def test_a_replace_finding_drives_a_replacement_placement():
    led = asks.settle({"lang": "en", "asks": [_ask(said="Add image of Oscar Piastri in McLaren",
                                                   want="Oscar Piastri in a McLaren is shown",
                                                   write_tool="add_stock_media")]}, {})
    led["required_pictures"] = [{"id": "picture1", "candidates": ["required:picture1:w81"]}]
    ctx = _Ctx(edl={"keep": [[0.0, 22.5]], "overlays": [{"id": "ov1", "asset_key": "fetched/1/pexels.jpg",
                                                         "start": 19.9, "duration_s": 2.6}]},
               version=23, versions_written=[23], ask_ledger=led,
               turn_tool_outcomes=[{"tool": "search_stock"}, {"tool": "add_stock_media"}],
               stock_results={"required:picture1:w81": {"asset_key": "wikimedia/piastri81.jpg"}},
               ask_verdict={"asks": [{"id": "a1", "state": "partly", "seen": "one cutaway"}],
                            "unasked": [{"what": "generic road cars, not Piastri", "at_s": 19.9,
                                         "items": ["overlays:ov1"], "fix": "replace", "evidence": "e"}]})
    note = agent_loop._next_ask_write(ctx)
    assert "Replace the picture at 19.9 s (overlays:ov1)" in note
    assert "required:picture1:w81" in note and "Oscar Piastri in a McLaren is shown" in note
    assert "Replace the picture" not in agent_loop._next_ask_write(ctx)


# ------------------------------------------------------------------ p5873: the look converges

def _look_ledger():
    led = asks.settle({"lang": "en", "asks": [
        _ask(said="warm, subtle grain", want="warm with subtle grain", write_tool="set_color_grade",
             look=[{"measure": "warmth", "direction": "up", "amount": "subtle"},
                   {"measure": "grain", "direction": "up", "amount": "subtle"}])]}, {})
    led["cfg"] = {"check": True}
    return led


def test_a_look_ask_is_judged_on_the_measured_numbers_so_the_same_pixels_keep_their_verdict(monkeypatch):
    import picture_look
    led = _look_ledger()
    before = {"grain": 1.0, "warmth": 10.0, "saturation": 30.0, "contrast": 150.0, "brightness": 100.0,
              "frames": 6, "size": [640, 360]}
    now = dict(before, grain=2.2, warmth=18.0)
    monkeypatch.setattr(asks, "look_numbers", lambda ctx, preview: picture_look.compare(now, before))
    monkeypatch.setattr(asks, "frame_pages", lambda ctx, preview, limit=3, windows=None: [])
    states = []
    for answer in ("partly", "not_done", "done"):          # the model answers differently each time
        monkeypatch.setattr(asks, "_call", lambda *a, _s=answer, **k: ({"asks": [{
            "id": "a1", "state": _s, "seen": "tiles too small", "rests_on": ["frames"], "line": "l",
            "fulfilled_by": []}], "unasked": []}, {"usd": 0, "s": 0, "model": "m"}))
        v = asks.check(NS(workdir="/tmp"), led, "Done.", {"keep": [[0.0, 35.0]]},
                       {"duration_s": 35.0, "edl_version": 9})
        states.append(v["asks"][0]["state"])
    assert states == ["done", "done", "done"]
    # pushed to heavy grain, a subtle ask is no longer met, on every reading
    now = dict(before, grain=5.5, warmth=18.0)
    v = asks.check(NS(workdir="/tmp"), led, "Done.", {"keep": [[0.0, 35.0]]}, {"duration_s": 35.0, "edl_version": 9})
    assert v["asks"][0]["state"] == "partly" and "grain +4.50 (asked up, subtle" in v["asks"][0]["seen"]


def test_a_done_look_row_carries_to_a_version_that_left_its_layers_alone(monkeypatch):
    led = _look_ledger()
    led["asks"].append(asks.settle({"asks": [_ask(said="elevated transitions", write_tool="set_transitions")]},
                                   {})["asks"][0] | {"id": "a2"})
    edl = {"keep": [[0.0, 35.0]], "effects": {"grade": "warm"}, "fx": [{"id": "fi1", "type": "finish"}]}
    seen = {}

    def check(ctx, ledger, draft, e, preview, changes, fixed=None):
        seen["fixed"] = fixed
        return {"asks": [{"id": "a1", "state": "done", "seen": "s", "line": "l"},
                         {"id": "a2", "state": "partly", "seen": "s", "line": "l"}],
                "unasked": [], "usage": {}, "layers": {"a1": asks.ask_layers(ledger["asks"][0], e)}}
    monkeypatch.setattr(asks, "check", check)
    monkeypatch.setattr(agent_loop, "_turn_change_list", lambda c: "")
    ctx = _Ctx(edl=edl, version=5, versions_written=[5], ask_ledger=led, ask_verdict=None, turn_tool_outcomes=[],
               last_preview={"edl_version": 5, "asset_id": 5})
    agent_loop._asks_check(ctx, "first")
    # only the transitions changed: the look ask keeps its done verdict
    ctx.edl = json.loads(json.dumps(edl))
    ctx.edl["effects"]["transition"] = {"style": "dissolve", "duration_s": 0.5}
    ctx.version, ctx.last_preview = 6, {"edl_version": 6, "asset_id": 6}
    agent_loop._asks_check(ctx, "second")
    assert set(seen["fixed"] or {}) == {"a1"}
    # the grade changed: the look is judged again
    ctx.edl = json.loads(json.dumps(ctx.edl))
    ctx.edl["effects"]["grade"] = "teal"
    ctx.version, ctx.last_preview = 7, {"edl_version": 7, "asset_id": 7}
    agent_loop._asks_check(ctx, "third")
    assert not seen["fixed"]


def test_tiles_inside_a_transition_are_labelled_as_the_transition(monkeypatch):
    edl = {"keep": [[0.0, 3.2], [10.0, 20.0]],
           "fx": [{"id": "jn1", "type": "junction", "at": 3.2, "style": "dissolve", "duration_s": 0.6}]}
    spans = asks.transition_spans(edl)
    assert spans == [(2.9, 3.5, "dissolve")]
    assert "inside a dissolve transition 2.90-3.50 s" in asks._tile_label(0, {"time_s": 3.3, "reason": "cut"}, spans)
    assert "transition" not in asks._tile_label(1, {"time_s": 8.0}, spans)
    got = {}
    monkeypatch.setattr(asks, "frame_pages", lambda ctx, preview, limit=3, windows=None: got.setdefault("w", windows) and [])
    monkeypatch.setattr(asks, "_call", lambda *a, **k: ({"asks": [], "unasked": []}, {"usd": 0, "s": 0, "model": "m"}))
    led = asks.settle({"lang": "en", "asks": [_ask(write_tool="set_junction")]}, edl)
    asks.check(NS(workdir="/tmp"), led, "Done.", edl, {"duration_s": 13.2, "edl_version": 3})
    assert got["w"] == spans
    assert "never ghosting" in asks.CHECK_SYSTEM


# ------------------------------------------------------------------ p5737: a new brief, the footage

def test_a_new_brief_starts_from_the_footage_without_the_earlier_preview_layer():
    edl = {"keep": [[0.0, 51.0]],
           "fx": [{"id": "br1", "type": "broll", "start": 2.9, "end": 5.7, "moment": "eye close-up"}],
           "music": [{"id": "mus1", "storage_key": "m.mp3", "start": 0, "end": 51}]}
    film = _ask(said="Edit my uploaded fireworks footage to LUZ ROJA", kind="film", cut="new")
    led = asks.settle({"lang": "en", "drop_items": ["fx:br1", "captions"], "asks": [film]}, edl)
    assert led["drop_items"] == ["fx:br1"]
    ctx = _Ctx(edl=json.loads(json.dumps(edl)), version=6, versions_written=[6])
    note = agent_loop._typed_drop_preview_layers(ctx, led, {"id": 10})
    assert "fx:br1" in note and not ctx.edl["fx"] and ctx.edl["music"] and ctx.version == 7
    # a follow-up to the film on screen never takes its layers out
    follow = asks.settle({"lang": "en", "drop_items": ["fx:br1"], "asks": [_ask(said="louder music")]}, edl)
    assert follow["drop_items"] == []
    assert agent_loop._typed_drop_preview_layers(_Ctx(edl=edl, version=6, versions_written=[6]), follow, {}) == ""

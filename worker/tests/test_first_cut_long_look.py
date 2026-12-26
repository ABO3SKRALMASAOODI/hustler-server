"""A long source's first cut is chosen by its picture as well as its words (p6940, #2567, #3650).

23 minutes of Roblox with sparse commentary: the scout read only transcript sentences and cut 16.6 s of lobby
talk; a split name ("Mr. / Beats challenge.") became a full-screen card that hid the game.
"""
from types import SimpleNamespace as NS

from PIL import Image

import claude_lane
import first_cut
import first_cut_long_look as fll
from score import boards


def _index(duration=25 * 60):
    sentences, words, t, i = [], [], 0.0, 0
    while t < duration - 5:
        sid = f"s{i}"
        sentences.append({"id": sid, "t0": t, "t1": t + 2.0, "text": "We wait in the lobby."})
        for k, w in enumerate(("We", "wait", "in", "the", "lobby.")):
            words.append({"w": w, "t0": t + 0.4 * k, "t1": t + 0.4 * k + 0.35, "confidence": 0.95})
        t += 20.0
        i += 1
    words[10]["w"], words[10]["confidence"] = "NexGen", 0.44
    return {"video": {"duration": duration, "width": 1920, "height": 1080},
            "words": words, "sentences": sentences, "shots": [{"start": 900.0}, {"start": 930.0}],
            "perception": {"energy_bin_s": 0.5, "energy": [-30.0] * int(duration * 2)}}


class Ctx:
    def __init__(self, index):
        self.index = index
        self.duration = index["video"]["duration"]
        self.first_cut_model = "claude-haiku-5-5"
        self.first_cut_q1 = False

    def proxy_path(self):
        return "/proxy.mp4"


def _grab(path, t, width=None, timeout=None, **_kw):
    """A lobby that barely changes, a horde from 900 s on that changes every half second."""
    shade = (255 if int(t * 2) % 2 else 0) if 900 <= t < 960 else 60
    return Image.new("RGB", (width or 320, (width or 320) * 9 // 16), (shade, 80, 80))


def _fake(answer, seen):
    def create(model, messages, max_tokens=None, effort=None, **kw):
        seen["system"], seen["user"] = messages[0]["content"], messages[-1]["content"]
        return NS(choices=[NS(message=NS(content=answer))], usage=NS(provider_cost_usd=0.0))
    return create


def test_the_scout_sees_the_whole_picture_and_may_choose_by_seconds(monkeypatch):
    seen = {}
    monkeypatch.setattr(claude_lane, "available", lambda: True)
    monkeypatch.setattr(boards, "grab", _grab)
    monkeypatch.setattr(first_cut.llm, "record", lambda *a: None)
    monkeypatch.setattr(claude_lane, "create", _fake(
        '{"start_id": "s45", "end_id": null, "start_s": 900.2, "end_s": 945.0, "title": "The horde arrives",'
        ' "hook": "Here they *come*", "beats": [{"id": "s45", "words": "the lobby", "say": "the horde"}]}', seen))
    ctx = Ctx(_index())
    start, end, title, how = first_cut.scout_range(ctx, None, {"usd": 0.0})
    assert how == "scout_picture" and title == "The horde arrives"
    assert start == 900.0 and end == 945.0                     # never cutting "We" at 900.0-900.35
    assert "PICTURE:" in seen["system"] and "\"start_s\"" in seen["system"] and "\"say\"" in seen["system"]
    parts = seen["user"]
    assert any(p.get("type") == "image_url" for p in parts)    # the board of the whole source
    table = next(p["text"] for p in parts if p.get("type") == "text" and "picture_change" in p["text"])
    assert "[15:" in table                                     # the windows reach past the lobby
    assert any("NexGen 0.44" in p.get("text", "") for p in parts if p.get("type") == "text")
    assert ctx.first_cut_beats and ctx.first_cut_beats[0][2] == "the horde"


def test_the_table_measures_where_the_picture_moves():
    times = fll.board_times(1500.0)
    changes = [fll.frame_change(_grab("", t), _grab("", t + 0.5)) for t in times]
    rows = fll.measure(_index(1500.0), times, 1500.0, changes)
    moving = [r for r in rows if r["picture_change"] > 5]
    assert moving and all(875 <= r["t"] <= 960 for r in moving)
    assert sum(r["shot_changes"] for r in rows) == 2


def test_a_short_source_keeps_its_words_only_scout(monkeypatch):
    seen = {}
    monkeypatch.setattr(claude_lane, "available", lambda: True)
    monkeypatch.setattr(first_cut.llm, "record", lambda *a: None)
    monkeypatch.setattr(claude_lane, "create", _fake('{"start_id": "s1", "end_id": "s3"}', seen))
    first_cut.scout_range(Ctx(_index(170.0)), None, {"usd": 0.0})
    assert "PICTURE:" not in seen["system"]


def test_a_card_never_hides_a_moving_picture(monkeypatch):
    calls = []
    edl = {"keep": [[0.0, 60.0]], "vectors": [], "motion": []}

    def run(ctx, steps, name, args, started):
        calls.append(name)
        return "EDL v2 ok"
    monkeypatch.setattr(first_cut, "_run", run)
    monkeypatch.setattr(first_cut, "_card_to_slam", lambda *a: None)
    monkeypatch.setattr(boards, "grab", _grab)
    import schemas
    monkeypatch.setattr(schemas, "program_duration", lambda j: 60.0)
    ctx = Ctx(_index(60.0))
    ctx.latest_edl = lambda: {"json": edl}
    ctx.index["shots"] = []
    still = [(10.0, 11.0, "first"), (20.0, 21.0, "still")]
    assert first_cut.beat_slams(ctx, [], 0.0, still, 3.0, 0.7) == 2
    assert calls.count("add_vector_graphic") == 1              # a still picture keeps its card
    calls.clear()
    monkeypatch.setattr(first_cut, "_picture_moves", lambda c, a, b: True)
    assert first_cut.beat_slams(ctx, [], 0.0, still, 3.0, 0.7) == 2
    assert "add_vector_graphic" not in calls                   # the action stays on screen

"""p6714 (#2751): add_captions drew a second subtitle track on a film that
already burns in its own subtitles, at the same place. The film's own line
is kept where it shows the speech; the new captions run only elsewhere."""
import agent_tools
import captions
import spatial
from schemas import default_edl

LINE = [0.25, 0.80, 0.75, 0.86]          # a measured subtitle line


class Ctx:
    enforce_spatial = True
    duration = 10.0
    user_message = "add captions"
    edit_plan = None
    index = {"video": {"duration": 10.0, "width": 1080, "height": 1920},
             "words": [{"w": "hello", "t0": 0.5, "t1": 0.9},
                       {"w": "world", "t0": 1.5, "t1": 2.0},
                       {"w": "later", "t0": 8.0, "t1": 8.5}]}

    def __init__(self):
        self.edl = default_edl(self.duration)

    def latest_edl(self):
        return {"version": 1, "json": self.edl}

    def write_edl(self, edl, _summary):
        self.edl = edl
        return "EDL v1 -> v2"


def _sidecar(with_line):
    return {"samples": [
        {"t": t, "faces": [], "dense_ui": False,
         "text": [LINE] if with_line(t) else []}
        for t in (0.6, 1.2, 1.8, 8.2)]}


def test_windows_follow_the_film_s_own_lines():
    side = _sidecar(lambda t: t < 5)
    wins = spatial.burned_caption_windows(side, Ctx.index["words"])
    assert len(wins) == 1 and wins[0][0] < 0.6 and 1.8 < wins[0][1] < 5


def test_add_captions_keeps_the_film_s_own_subtitles(monkeypatch):
    monkeypatch.setattr(agent_tools, "_get_spatial",
                        lambda _c: _sidecar(lambda t: t < 5))
    ctx = Ctx()
    out = agent_tools.add_captions(ctx, mode="from_transcript",
                                   style={"preset": "clean"})
    assert out.startswith("EDL v1 -> v2"), out
    assert "KEPT the film's own burned-in subtitles" in out
    # The film's own line is stored on the SOURCE clock, on the captions.
    own = ctx.edl["captions"]["own_print"]
    assert own and own[0][0] < 0.6 and own[-1][1] < 8.0
    assert not ctx.edl.get("caption_mutes")
    mutes = captions.effective_caption_mutes(ctx.edl)
    assert mutes and mutes[0][0] < 0.6 and mutes[-1][1] < 8.0


def test_the_film_s_own_line_follows_later_cuts_and_speed(monkeypatch):
    """p6714: captions were added, then cut_range / keep_segments / set_speed
    moved the footage; program-time mutes stayed put and the new captions
    landed on the burned lines. The source-clock spans move with it."""
    monkeypatch.setattr(agent_tools, "_get_spatial",
                        lambda _c: _sidecar(lambda t: t >= 1.2))
    ctx = Ctx()
    agent_tools.add_captions(ctx, mode="from_transcript",
                             style={"preset": "clean"})
    own = ctx.edl["captions"]["own_print"]
    assert own[-1][0] > 6.5                  # source ~7.4-9.0 s
    # Later the agent cuts 2-6 s out and doubles the speed of the rest.
    edl = dict(ctx.edl)
    edl["keep"] = [[0.0, 2.0], [6.0, 10.0]]
    edl["speed"] = [{"id": "sp1", "start": 6.0, "end": 10.0, "factor": 2.0}]
    after = captions.effective_caption_mutes(edl)
    # source 7.4 s now plays at 2 + (7.4 - 6) / 2 = 2.7 s
    assert 2.6 < after[-1][0] < 2.8 and after[-1][1] <= 4.01
    from timeline import Timeline
    tl = Timeline(edl["keep"], [], edl["speed"])
    later = tl.src_to_out(8.2)               # the burned line's sample
    assert any(a <= later <= b for a, b in after)


def test_a_batch_rewrite_of_the_captions_keeps_the_measured_line():
    import edit_batch
    before = default_edl(10.0)
    before["captions"] = {"mode": "from_transcript",
                          "own_print": [[0.1, 2.6]]}
    ops = [{"layer": "captions", "action": "set",
            "value": {"mode": "from_transcript",
                      "style": {"preset": "clean"}}}]
    after = edit_batch.apply_batch(before, ops, 10.0, {"captions"})
    assert after["captions"]["own_print"] == [[0.1, 2.6]]


def test_an_erased_film_gets_the_new_captions_everywhere(monkeypatch):
    monkeypatch.setattr(agent_tools, "_get_spatial",
                        lambda _c: _sidecar(lambda t: True))
    ctx = Ctx()
    ctx.edl["source_clean"] = {"regions": [{"x0": 0.2, "y0": 0.8, "x1": 0.8,
                                            "y1": 0.9}]}
    out = agent_tools.add_captions(ctx, mode="from_transcript",
                                   style={"preset": "clean"})
    assert "KEPT" not in out
    assert not ctx.edl.get("caption_mutes")
    assert not ctx.edl["captions"].get("own_print")

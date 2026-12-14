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


# ── p6714 measured: the film's own line read on its caption band ──────────
import glob as _glob
import shutil as _shutil
import subprocess as _subprocess

import pytest as _pytest

_FONT = next(iter(_glob.glob("/System/Library/Fonts/Supplemental/Arial.ttf")
                  + _glob.glob("/usr/share/fonts/**/DejaVuSans.ttf",
                               recursive=True)), None)


def _has_drawtext():
    if not _shutil.which("ffmpeg") or not _FONT:
        return False
    out = _subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                          capture_output=True, text=True).stdout
    return "drawtext" in out


@_pytest.mark.skipif(not _has_drawtext(), reason="ffmpeg drawtext/font")
def test_the_band_read_finds_the_film_s_own_lines(tmp_path):
    """A busy picture with burned white-outlined subtitles at 1-3 s and
    5-7 s, speech 0.5-7.5 s: the film's own lines are measured where they
    show, not where they do not, with no gate on a sampled score."""
    clip = tmp_path / "subbed.mp4"
    draw = ",".join(
        f"drawtext=fontfile={_FONT}:text='{txt}':fontsize=34:"
        "fontcolor=white:borderw=3:bordercolor=black:x=(w-text_w)/2:"
        f"y=h*0.70:enable='between(t,{a},{b})'"
        for txt, a, b in (("Vinte e dois anos", 1, 3),
                          ("Voces tem coragem", 5, 7)))
    _subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
                     "-i", "testsrc2=s=360x640:r=25:d=8", "-vf", draw,
                     "-c:v", "libx264", "-preset", "ultrafast",
                     str(clip)], check=True)

    class _C:
        index = {"words": [{"w": f"w{i}", "t0": 0.5 + i * 0.5,
                            "t1": 0.9 + i * 0.5} for i in range(14)]}

        def proxy_path(self):
            return str(clip)

    spans = agent_tools._film_own_lines(_C())
    assert spans, "the caption band was not found"
    covered = lambda t: any(a <= t <= b for a, b in spans)  # noqa: E731
    assert covered(2.0) and covered(6.0)
    assert not covered(4.0)


def test_a_connector_never_stands_alone_on_two_word_cards():
    """p6728: 2-word captions left 'y' and 'de' alone between full cards."""
    words = [{"w": w, "t0": i * 0.3, "t1": i * 0.3 + 0.25}
             for i, w in enumerate(["abundancia", "salud", "y",
                                    "prosperidad", "este", "año"])]
    words[2]["t0"], words[2]["t1"] = 0.62, 0.70   # 'y' after a short gap
    chunks = captions._merge_orphans([words[:2], words[2:3], words[3:5],
                                      words[5:]], 2)
    assert not any(len(c) == 1 and c[0]["w"] == "y" for c in chunks)
    assert max(len(c) for c in chunks) <= 3

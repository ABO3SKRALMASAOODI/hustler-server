"""#2360 (p6545): the caption tools rejected their own arguments three times.
- set_caption_fixes 'Tei' -> 'Ți' refused as 'a different word' although the
  recogniser was unsure of 'Tei' (confidence 0.70): asr_unsure read only "p".
- add_captions(mode='items') with no items: refused.
- set_caption_fixes(operation='clear') with no transcript captions: refused."""
import agent_tools
import caption_truth
from schemas import default_edl
from w0c_support import tool_context


def _ctx(captions, conf_key="confidence", p=0.699):
    edl = default_edl(20.0)
    edl["keep"] = [[0.0, 20.0]]
    edl["captions"] = captions
    ctx, _f = tool_context(edl, duration=20.0)
    words = "Tei saturad de anime".split()
    ctx.index = dict(ctx.index, words=[
        {"w": w, "t0": 1.0 + .5 * i, "t1": 1.4 + .5 * i, "i": i, conf_key: p}
        for i, w in enumerate(words)])
    return ctx


def test_an_unsure_word_read_from_confidence_may_be_corrected():
    ctx = _ctx({"mode": "from_transcript"})
    assert caption_truth.asr_unsure(ctx.index, {"from": "Tei"})
    out = agent_tools.set_caption_fixes(ctx, [["Tei", "Ți"]], operation="append")
    assert out.startswith("EDL v"), out
    caps = ctx.latest_edl()["json"]["captions"]
    assert [r["to"] for r in caps["corrections"]] == ["Ți"]


def test_a_sure_word_still_keeps_what_was_said():
    ctx = _ctx({"mode": "from_transcript"}, p=0.99)
    out = agent_tools.set_caption_fixes(ctx, [["Tei", "Ți"]])
    assert "would change what was said" in out


def test_clear_without_transcript_captions_is_a_plain_no_change():
    ctx = _ctx(None)
    out = agent_tools.set_caption_fixes(ctx, operation="clear")
    assert out.startswith("NO CHANGE") and "REJECTED" not in out


def test_items_mode_without_items_converts_the_captions_on_screen(monkeypatch):
    ctx = _ctx({"mode": "from_transcript"})
    import json
    monkeypatch.setattr(agent_tools, "audit_captions", lambda c, **k: json.dumps(
        {"event_page": [
            {"start": 1.0, "end": 1.5, "text_lines": ["Ți saturad"]},
            {"start": 1.5, "end": 2.0, "text_lines": ["Ți saturad"]},
            {"start": 2.0, "end": 2.9, "text_lines": ["de anime"]}]}))
    out = agent_tools.add_captions(ctx, mode="items")
    assert out.startswith("EDL v"), out
    assert "CONVERTED the 2 captions" in out
    items = ctx.latest_edl()["json"]["captions"]
    assert [i["text"] for i in items] == ["Ți saturad", "de anime"]
    assert abs(items[0]["start"] - 1.0) < 0.02 and abs(items[0]["end"] - 2.0) < 0.02


def test_a_clip_past_the_allowance_reaches_the_picture_as_a_moving_still(monkeypatch):
    """p6545 19:06: generate_video answered 'not enough credits' three times."""
    import config
    ctx = _ctx({"mode": "from_transcript"})
    monkeypatch.setattr(agent_tools.videogen, "video_gen_available", lambda: True)
    monkeypatch.setattr(agent_tools.videogen, "price_for", lambda s: 0.81)
    monkeypatch.setattr(agent_tools.videogen, "needs_image", lambda: False)
    monkeypatch.setattr(agent_tools.llm, "image_available", lambda: True)
    monkeypatch.setattr(config, "IMAGE_PRICE_USD", 0.04)

    def budget(c, usd, what):
        return "REJECTED: not enough credits" if usd > 0.1 else None
    monkeypatch.setattr(agent_tools, "_gen_budget_reject", budget)
    monkeypatch.setattr(agent_tools, "generate_image",
                        lambda c, p, **k: "Image generated: generated/1/abc.png")
    out = agent_tools.generate_video(ctx, "anime street with lanterns")
    assert out.startswith("WITHIN ALLOWANCE") and "generated/1/abc.png" in out
    assert "motion=" in out
    monkeypatch.setattr(agent_tools, "_gen_budget_reject",
                        lambda c, usd, what: "REJECTED: not enough credits")
    out = agent_tools.generate_video(ctx, "anime street with lanterns")
    assert out.startswith("NOT GENERATED") and "search_stock" in out

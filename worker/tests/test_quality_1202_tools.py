"""quality-1202: editing tools repair and report what they did."""
import agent_tools
import renderer
from tests.test_edits_succeed_1025 import _VolCtx


class _SameCtx(_VolCtx):
    def write_edl(self, edl, desc):
        if edl == self._edl["json"]:
            return "NO CHANGE — the EDL is identical to v1"
        return super().write_edl(edl, desc)


def test_mute_is_silence_and_reports_it():
    # p6407 (#2117): -60 left speech a checker heard; -90 said NO CHANGE.
    ctx = _VolCtx({"keep": [[0.0, 6.31]], "frame": {"ratio": "9:16"}})
    res = agent_tools.set_volume(ctx, 0, 6.31, -120)
    assert "MUTED" in res
    assert ctx.written["volume"][0]["gain_db"] == -60.0
    assert renderer._source_gain_expr(-60.0) == "0"
    assert renderer._source_gain_expr(-12.0) == "-12.0dB"


def test_mute_again_says_already_silent():
    edl = {"keep": [[0.0, 6.31]], "frame": {"ratio": "16:9"},
           "volume": [{"start": 0.0, "end": 6.31, "gain_db": -60.0}]}
    ctx = _SameCtx(edl, width=1920, height=1080)
    res = agent_tools.set_volume(ctx, 0, 6.31, -90)
    assert res.startswith("ALREADY SILENT")


def test_lowercase_title_is_drawn_lowercase_and_reported_as_drawn():
    import graphics
    tpl = graphics.TEMPLATES["title"]
    assert tpl["uppercase"] is True
    assert graphics.drawn_text({"text": "just a little vibe"}, tpl) \
        == "just a little vibe"
    assert graphics.drawn_text({"text": "Open the Website"}, tpl) \
        == "OPEN THE WEBSITE"
    assert graphics.drawn_text({"text": "keep me", "uppercase": True}, tpl) \
        == "KEEP ME"
    assert graphics.drawn_text({"text": "Keep Me", "uppercase": False}, tpl) \
        == "Keep Me"


def test_step_card_with_eyebrow_fits_instead_of_refusing():
    # p6460 (#2156): four calls, each refused "too dense (eyebrow line)".
    import editorial_graphics as eg
    res = eg.compose(id="step1", kind="chapter", text="Open the MMM website",
                     eyebrow="STEP 1", start=2.0, end=6.0,
                     box=[0.06, 0.78, 0.5, 0.92], treatment="panel",
                     palette="ink", motion="settle", W=1920, H=1080,
                     fit="auto")
    sizes = {r["id"].split("__")[1]: r["font_size"] for r in res["texts"]}
    assert min(sizes.values()) >= eg.MIN_CARD_FONT
    x0, y0, x1, y1 = res["fit"]["box"]
    assert y1 - y0 > 0.14 and 0.03 <= y0 and y1 <= 0.97
    assert any("card enlarged" in n for n in res["fit"]["notes"])


def test_motion_template_near_name_and_text_fields_are_carried():
    # p6460 (#2159): 'chapter' refused, then chapter_title {text, eyebrow}
    # refused "needs 'title'".
    import motion_templates as mt
    assert mt.resolve("chapter") == (
        "chapter_title", "template 'chapter' resolved to 'chapter_title'")
    assert mt.resolve("chapter_title") == ("chapter_title", None)
    params, notes = mt.adapt_params(
        "chapter_title", {"text": "Open the website", "eyebrow": "STEP 01"})
    clean = mt.check_params("chapter_title", params)
    assert clean["title"] == "Open the website"
    assert clean["label"] == "STEP 01"
    assert notes == ["text → title", "eyebrow → label"]
    # A caller who used the template's own fields is untouched.
    same, none = mt.adapt_params("chapter_title", {"title": "Go"})
    assert same == {"title": "Go"} and none == []


def test_depth_values_outside_the_schema_apply_at_the_nearest_value():
    # p6449 (#2152): ease 'ease_in_out', blur 6 and a dof with a still were
    # each refused by EDL validation.
    from tools_ext import depth_tools as dt
    from fx_schemas.depth import DepthFx
    item = {"id": "dp1", "type": "depth", "stage": "screen", "start": 3.6,
            "end": 4.6, "kind": "parallax", "source": None,
            "move": {"path": "push_in", "amount": 0.2, "ease": "ease_in_out"},
            "focus": None, "blur": None, "strength": None}
    notes = dt._fit_depth_item(item)
    assert item["move"]["ease"] == "in_out" and notes
    DepthFx.model_validate({k: v for k, v in item.items() if v is not None})
    dof = {"id": "dp2", "type": "depth", "stage": "world", "start": 3.6,
           "end": 4.6, "kind": "dof", "focus": {"on": "subject"}, "blur": 6,
           "source": {"kind": "asset", "asset_key": "generated/1/f.png"}}
    notes = dt._fit_depth_item(dof)
    assert dof["blur"] == 1.0 and dof["source"] is None and len(notes) == 2
    DepthFx.model_validate({k: v for k, v in dof.items() if v is not None})


def test_freeze_still_named_by_its_file_name_resolves(monkeypatch):
    from types import SimpleNamespace as NS
    from tools_ext import depth_tools as dt
    rows = [{"id": 7, "storage_key": "generated/6449/freeze-0f2f05c43b5d.png",
             "meta": {"filename": "freeze-4.10s.png"}}]
    ctx = NS(project_id=6449, db=NS(run=lambda fn, *a: rows))
    hit = dt._asset_by_name(ctx, "generated/6449/freeze-4.10s.png")
    assert hit["storage_key"] == "generated/6449/freeze-0f2f05c43b5d.png"


def test_kinetic_text_on_a_one_image_programme():
    # p6445 (#2072): refused "no main video to put kinetic text on".
    from tests.test_round82e_grammar import _KCtx
    ctx = _KCtx([], keep=[])
    ctx.has_main_video = False
    ctx._edl["json"]["inserts"] = [{"id": "ins1", "asset_key": "a/b.png",
                                    "kind": "image", "at_output_s": 0.0,
                                    "duration_s": 8.0}]
    r = agent_tools.add_kinetic_text(ctx, phrases=[
        {"text": "WAIT FOR IT", "start": 0.5, "end": 2.0},
        {"text": "NO WAY", "start": 3.0, "end": 4.5}])
    assert r.startswith("EDL v"), r
    assert [t["text"] for t in ctx.written["texts"]] == ["WAIT FOR IT", "NO WAY"]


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


def _toks(spec, t=0.0, step=0.12):
    out = []
    for tok in spec:
        out.append({"w": tok, "t0": round(t, 3), "t1": round(t + step, 3)})
        t += step
    return out


def test_thai_tokens_become_words_never_split_inside_a_cluster():
    # p6484 (#1897): per-syllable Thai tokens, a vowel sign on its own.
    import captions
    import word_segment
    toks = _toks(["สวัส", "ดี", "ครับ", "วัน", "นี้", "เรา", "จะ", "พูด",
                  "เรื่อง", "ความ", "ละ", "เอียด"])
    out = captions.rejoin_split_words(toks)
    words = [w["w"] for w in out]
    assert "".join(words) == "".join(t["w"] for t in toks)
    if word_segment._runtime():
        assert "สวัสดี" in words and "ละเอียด" in words
    # no word starts with a combining mark (a detached vowel/tone sign)
    import unicodedata
    assert all(not unicodedata.category(w[0]).startswith("M") for w in words)
    assert all(a["t1"] <= b["t0"] + 1e-6 for a, b in zip(out, out[1:]))


def test_detached_mark_rejoins_without_a_runtime(monkeypatch):
    import word_segment
    monkeypatch.setattr(word_segment, "_icu_bounds", lambda lang, text: None)
    toks = _toks(["ก", "ี", "ด"])          # ี is a combining vowel sign
    out = word_segment.regroup(toks)
    assert [w["w"] for w in out][0].startswith("กี")


def test_english_captions_untouched():
    import captions
    toks = _toks(["hello", "world"])
    assert captions.rejoin_split_words(toks) is toks

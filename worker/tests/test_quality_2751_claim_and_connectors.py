"""own-print-1214's two parts that RATING-1218 found working, shipped without
its caption mute: the first cut claims 'captions' only when the delivered EDL
draws a caption word (p6726), and a lone connector rides one word over a
narrowed caption cap instead of flashing alone (p6728)."""
import captions
import first_cut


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


def test_a_strict_look_cap_takes_no_extra_word():
    words = [{"w": w, "t0": i * 0.3, "t1": i * 0.3 + 0.25}
             for i, w in enumerate(["abundancia", "salud", "y", "prosperidad"])]
    chunks = captions._merge_orphans([words[:2], words[2:3], words[3:]], 2,
                                     room=0)
    assert max(len(c) for c in chunks) <= 2


def test_first_cut_claims_captions_only_when_drawn(monkeypatch):
    class _Ctx:
        index = {"words": []}

    assert first_cut._captions_render(_Ctx(), {"keep": [[0, 5]]}) is False
    assert first_cut._captions_render(_Ctx(), None) is True     # cannot tell
    edl = {"keep": [[0, 5]], "captions": {"style": "bold"}}
    monkeypatch.setattr(captions, "caption_words", lambda e, i, t: [])
    assert first_cut._captions_render(_Ctx(), edl) is False
    monkeypatch.setattr(captions, "caption_words",
                        lambda e, i, t: [{"w": "hi", "t0": 0, "t1": 0.4}])
    assert first_cut._captions_render(_Ctx(), edl) is True

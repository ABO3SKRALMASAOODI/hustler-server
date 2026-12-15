"""Replay p6768 (13 Dec): the caption moved clear of the upload's printed line and printed the same words again
under it (8.6 s, 10.9 s). A chunk the main picture already prints is not drawn (15 Dec 2026)."""
from types import SimpleNamespace

from score import compiler
from source_typography import printed_words

INDEX = {"visual_storyboard": {"evidence": [
    {"representative_t": 8.6, "covered_ranges": [[8.0, 9.5]], "visible_text": "اللي بدكم إياه جددنا"},
    {"representative_t": 12.0, "covered_ranges": [[11.5, 13.0]], "visible_text": "SALE"}]}}


def test_printed_words_reads_the_frames_text_at_the_words_seconds():
    assert printed_words(INDEX, [{"w": "اللي", "t0": 8.7}, {"w": "بدكم", "t0": 8.9}])
    assert not printed_words(INDEX, [{"w": "جددنا", "t0": 12.2}])          # printed elsewhere, not here
    assert not printed_words(INDEX, [{"w": "today", "t0": 8.7}])           # not what the frame prints
    assert not printed_words({}, [{"w": "اللي", "t0": 8.7}])


def test_a_chunk_the_upload_prints_is_not_drawn(monkeypatch):
    ctx = SimpleNamespace(index=INDEX, words=[{"w": "اللي", "t0": 8.7, "t1": 8.8, "filler": False},
                                              {"w": "بدكم", "t0": 8.9, "t1": 9.0, "filler": False}],
                          governed=True)
    monkeypatch.setattr(compiler, "word_text", lambda ctx, w: ctx.words[w]["w"])
    monkeypatch.setattr(compiler, "shot_at", lambda ctx, f: {"pic": "main"})
    c = {"ws": [(0, False), (1, False)], "on": 10, "off": 30}
    assert compiler.printed_already(ctx, c)
    monkeypatch.setattr(compiler, "shot_at", lambda ctx, f: {"pic": "fetched/x.png"})
    assert not compiler.printed_already(ctx, c)                            # a cutaway covers the print

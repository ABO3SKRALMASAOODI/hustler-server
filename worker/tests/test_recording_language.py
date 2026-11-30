import recording_language as edit


def test_short_guess_follows_tamil_but_clear_english_switch_survives():
    rows = [{"speech_s": 9, "scores": {"ta": .96, "hi": .02}},
            {"speech_s": .5, "scores": {"hi": .60, "ta": .34}},
            {"speech_s": 3, "scores": {"en": .94, "ta": .04}}]
    assert edit.decide(rows, None) == "ta"
    assert [r["language"] for r in rows] == ["ta", "ta", "en"]


def test_account_script_resolves_close_hindustani_scores():
    history = [{"role": "user", "content": "بہت خوب"}, {"role": "assistant", "content": "बहुत सुंदर"}]
    rows = [{"speech_s": 5, "scores": {"hi": .52, "ur": .44}}]
    assert edit.decide(rows, edit.script_preference(history)) == "ur"
    assert edit.decide([{"speech_s": 5, "scores": {"ta": .97, "ur": .01}}], "ur") == "ta"


def test_copy_reindex_redecodes_cached_speech():
    from indexer import _reuse_transcript
    cached = {"json": {"words": [{"w": "old"}]}}
    assert not _reuse_transcript(cached, {"payload": {"reindex": True}})
    assert _reuse_transcript(cached, {"payload": {}})

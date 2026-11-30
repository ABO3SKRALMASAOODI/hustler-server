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


def test_first_cut_remeasures_legacy_speech_and_explicit_reindex_redecodes():
    from indexer import _reuse_transcript
    cached = {"json": {"words": [{"w": "old"}]}}
    assert not _reuse_transcript(cached, {"payload": {}})
    cached["json"]["language_evidence"] = {"chunks": [{"language": "ta"}]}
    assert not _reuse_transcript(cached, {"payload": {"reindex": True}})
    assert _reuse_transcript(cached, {"payload": {}})
    assert _reuse_transcript({"json": {"words": []}}, {"payload": {}})


def test_uncertain_window_is_redecoded_even_when_file_label_is_correct(tmp_path):
    import wave
    from schemas import Word

    path = tmp_path / "recording.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(3 * 16000 * 2))
    rows = [{"start": i, "end": i + 1, "language": "ta", "scores": scores}
            for i, scores in enumerate([{"hi": .5, "ta": .4}, {"ta": .94}, {"en": .55, "ta": .4}])]
    attempts = []
    def decode(audio, language):
        attempts.append(language)
        if len(attempts) == 1:
            raise RuntimeError("decoder failed on one window")
        return [Word(t0=1.2, t1=1.4, w="தமிழ்")], language

    result = edit.repair(path, [], "ta", rows, decode)
    assert attempts == ["ta", "ta"]
    assert rows[0]["decode_error"] == "RuntimeError"
    assert rows[2]["retranscribed"]
    assert [(w.t0, w.w) for w in result] == [(2.2, "தமிழ்")]


def test_typed_language_resolves_acoustic_contenders_without_exposing_source_messages(monkeypatch):
    import llm
    history = [{"role": "user", "content": "Use the wording in the language I specified."}]
    evidence = edit.LanguageEvidence(history)
    monkeypatch.setattr(llm, "ask_text", lambda *args, **kw: {"text": "ur"})
    rows = [{"speech_s": 7, "scores": {"pa": .35, "ur": .31, "hi": .29}}]
    assert edit.decide(rows, None, evidence.requested_language) == "ur"
    assert dict(evidence) == {"script_preference": "ur", "preference_source": "customer_language_direction"}
    strong = [{"speech_s": 7, "scores": {"ta": .98, "ur": .01}}]
    assert edit.decide(strong, None, lambda _: 1/0) == "ta"


def test_brief_typed_during_indexing_is_read_at_the_tie():
    history = []
    evidence = edit.LanguageEvidence(load_history=lambda: history)
    history.append({"role": "user", "content": "براہ کرم اردو"})
    rows = [{"speech_s": 5, "scores": {"hi": .64, "ur": .32}}]
    assert edit.decide(rows, None, evidence.requested_language) == "ur"
    assert evidence["preference_source"] == "account_writing_system"


def test_account_resolved_audio_uses_baked_decoder_and_recovers_when_absent(monkeypatch):
    import faster_whisper
    import transcribe

    assert transcribe._recording_decoder({}) is transcribe._transcribe_whisper
    requested = []
    def weights(name, *, local_files_only):
        requested.append((name, local_files_only))
        return "/weights/v3"

    model = object()
    monkeypatch.setattr(faster_whisper, "download_model", weights)
    monkeypatch.setattr(transcribe, "_release_model", lambda: None)
    monkeypatch.setattr(transcribe, "_guard_model_ram", lambda name: None)
    monkeypatch.setattr(transcribe, "_load_whisper", lambda path: model)
    monkeypatch.setattr(transcribe, "_transcribe_whisper", lambda audio, *, recognizer, language: (recognizer, language))
    evidence = {"preference_source": "customer_language_direction"}
    assert transcribe._recording_decoder(evidence)(b"", language="ur") == (model, "ur")
    assert requested == [("large-v3-turbo", True)]
    assert evidence["repair_model"] == "large-v3-turbo"

    def unavailable(*args, **kwargs):
        raise OSError("weights absent")
    monkeypatch.setattr(faster_whisper, "download_model", unavailable)
    assert transcribe._recording_decoder(evidence) is transcribe._transcribe_whisper
    assert evidence["repair_model"] == transcribe.config.WHISPER_MODEL

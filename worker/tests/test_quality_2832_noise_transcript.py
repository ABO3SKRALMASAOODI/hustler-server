"""#944 #2825 #2832 (p6699, p6700, 8 Dec): the recogniser's confidence did not
mark its own noise (25 copies of one Sinhala token at 0.92 on a wordless demo;
1.4 s tokens of 110+ looping Kannada letters at 0.82 inside Arabic speech).
Captions burned it, and the editor stopped instead of building the brief from
the pictures. Noise is measured on the recogniser's output; captions leave
it out, the editor is told to build from the pictures, and #2834 / p6700's
caption_mutes shape are repaired."""
import agent_loop
import captions
import edit_batch
import schemas
import transcript_noise as TN
from timeline import Timeline

LOOP = "ಹಾಂದಿಯಾಕಿಂತಾರಿ" + "ತಿ" * 60 + "�"


def _arabic():
    ws = [("اذا", 0.2, 0.9, .11), ("كنت", 0.9, 1.4, .63), ("تريد", 1.4, 2.3, .53),
          ("بعمل", 12.5, 13.1, .67), ("تطبيقات", 13.1, 13.18, .76),
          (LOOP, 13.18, 14.58, .82), ("بشكل", 14.66, 15.5, .59),
          ("جيد", 15.5, 15.8, .86), (LOOP, 18.2, 19.6, .86)]
    return [{"w": w, "t0": a, "t1": b, "confidence": p} for w, a, b, p in ws]


def _demo():
    t, out = 0.0, []
    for d in (0.44, 0.42, 2.1, 2.9, 2.2, 0.08, 0.48, 0.4, 1.86, 1.08, 0.76,
              0.8, 0.94, 0.42, 1.16, 1.04, 2.52, 6.64, 0.56) * 1:
        out.append({"w": "විස්", "t0": t, "t1": t + d, "confidence": 0.92})
        t += d
    return out


def test_looping_tokens_inside_speech_are_noise_and_the_speech_stays():
    ws = _arabic()
    spans = TN.noise_spans(ws)
    assert [(round(a, 2), round(b, 2)) for a, b, _w in spans] == \
        [(13.18, 14.58), (18.2, 19.6)]
    assert not TN.unusable(ws)
    assert [w["w"] for w in TN.speech_words(ws)] == \
        ["اذا", "كنت", "تريد", "بعمل", "تطبيقات", "بشكل", "جيد"]


def test_a_decoder_loop_is_a_transcript_with_no_speech():
    assert TN.unusable(_demo())
    assert TN.noise_spans(_demo())[0][2].startswith("the same token")


def test_speech_that_repeats_or_stretches_stays_speech():
    # a shouted "sag sag sag ..." at speech pace, a held "and" over a pause,
    # a long German compound: none of it is noise
    sag = [{"w": "sağ", "t0": 25 + .4 * i, "t1": 25.3 + .4 * i}
           for i in range(24)]
    talk = [{"w": f"w{i}", "t0": i * .3, "t1": i * .3 + .25} for i in range(60)]
    held = [{"w": "and", "t0": 639.7, "t1": 646.9}]
    compound = [{"w": "Donaudampfschifffahrtsgesellschaft", "t0": 1, "t1": 2.4}]
    assert TN.noise_words(talk + sag) == []
    assert TN.noise_words(held + compound) == []


def test_captions_leave_the_noise_out():
    index = {"words": _arabic(), "video": {"duration": 20.0}}
    edl = schemas.validate_edl(schemas.default_edl(20.0), 20.0).model_dump()
    edl["captions"] = {"enabled": True, "source": "transcript"}
    tl = Timeline([[0, 20.0]], [], [])
    shown = [w.get("w") for w in captions.heard_words(edl, index, tl, 0, 20)]
    assert LOOP not in shown and "بشكل" in shown


def test_the_editor_is_told_to_build_from_the_pictures():
    line = agent_loop._noise_line(_demo())
    assert line.startswith("TRANSCRIPT IS NOISE") and "pictures" in line
    part = agent_loop._noise_line(_arabic())
    assert part.startswith("TRANSCRIPT NOISE") and "13.2-14.6s" in part
    talk = [{"w": f"w{i}", "t0": i * .3, "t1": i * .3 + .25} for i in range(9)]
    assert agent_loop._noise_line(talk) == ""


def test_caption_mutes_written_as_objects_are_spans():
    edl = schemas.validate_edl(schemas.default_edl(20.0), 20.0).model_dump()
    edl["caption_mutes"] = [{"start": 13.1, "end": 14.7},
                            {"end": 19.8, "start": 18.1}]
    out = schemas.validate_edl(edl, 20.0).model_dump()
    assert out["caption_mutes"] == [[13.1, 14.7], [18.1, 19.8]]


def test_removing_a_zoom_named_under_effects_removes_it():
    edl = schemas.validate_edl(schemas.default_edl(20.0), 20.0).model_dump()
    edl["effects"] = dict(edl.get("effects") or {}, zooms=[
        {"id": "zm1", "start": 1.0, "end": 2.0, "strength": 1.1},
        {"id": "zm2", "start": 5.0, "end": 6.0, "strength": 1.1}])
    notes = []
    ops = [{"action": "remove", "layer": "effects", "id": "zm1"}]
    out = edit_batch.apply_batch(edl, ops, 20.0, set(), notes=notes)
    assert [z["id"] for z in out["effects"]["zooms"]] == ["zm2"]


def test_a_loop_alternating_spellings_of_one_syllable_is_noise():
    # q1209 p6699 replay: "විස්" and "විස" (with and without the virama)
    # alternated, so no identical run reached 8 and the captions burned it
    import transcript_noise as tn
    words, t = [], 0.0
    for k in range(20):
        w = "විස්" if k % 3 else "විස"
        words.append({"w": w, "t0": t, "t1": t + 1.1})
        t += 1.1
    assert tn.unusable(words)
    assert tn.speech_words(words) == []


def test_a_phrase_loop_over_a_song_is_noise_and_leaves_no_captions():
    # p6726 (#2905): whisper looped "子供たちの" over a Bengali wedding
    import transcript_noise as tn
    words, t = [], 0.0
    for k in range(30):
        for ch in "子供たちの":
            words.append({"w": ch, "t0": t, "t1": t + 0.1})
            t += 0.1
    words += [{"w": w, "t0": t + i, "t1": t + i + 0.3}
              for i, w in enumerate("They are not far down there".split())]
    assert tn.unusable(words)
    assert tn.speech_words(words) == []


def test_real_speech_with_a_short_chant_stays():
    import transcript_noise as tn
    text = ("so we went down to the river and everyone was shouting "
            "go go go go go go go go go go and then the boat came round "
            "the bend and we all cheered for the crew who had rowed").split()
    words = [{"w": w, "t0": i * 0.3, "t1": i * 0.3 + 0.25}
             for i, w in enumerate(text)]
    assert tn.speech_words(words) == words


def test_the_fallback_engine_is_not_chosen_for_a_loop(monkeypatch):
    import transcribe
    from schemas import Word
    loop = [Word(w=ch, t0=i * 0.1, t1=i * 0.1 + 0.1)
            for i, ch in enumerate("子供たちの" * 60)]
    real = [Word(w=w, t0=i, t1=i + 0.4) for i, w in enumerate("ami tomake bhalobashi".split())]
    monkeypatch.setattr(transcribe.config, "TRANSCRIBER", "deepgram")
    monkeypatch.setattr(transcribe, "_transcribe_deepgram", lambda p: (real, "id"))
    monkeypatch.setattr(transcribe, "_wav_duration_s", lambda p: 600.0)
    monkeypatch.setattr(transcribe, "_transcribe_whisper", lambda p, **k: (loop, "ja"))
    words, lang = transcribe._primary_transcription("x.wav", [], None)
    assert lang == "id" and words == real


def test_gap_recovery_decodes_in_the_transcript_language(monkeypatch):
    # p6709 (#2392): 24 Arabic words recovered over an English gameplay video
    import transcribe
    seen = []
    monkeypatch.setattr(transcribe, "_transcribe_whisper",
                        lambda src, **k: (seen.append(k.get("language")) or ([], "ar")))
    import numpy as np
    transcribe._decode_window([(np.zeros(1600, "float32"), 0.0, 0.0, 0.1)],
                              language="en")
    assert seen == ["en"]

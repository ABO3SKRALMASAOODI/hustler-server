"""Transcription -> word list + sentence grouping.

Two providers behind one function: Deepgram nova-3 (hosted, better on the noisy
music-over-speech audio this product is full of) and faster-whisper (local CPU,
the default and the automatic fallback). See config.TRANSCRIBER.

Words are the atomic unit ({w, t0, t1}); sentences are speaker-agnostic
groups split on terminal punctuation, pauses, or hard length/duration caps
so the transcript panel can never show a run-on line. The agent is told to
snap every cut to these word boundaries.
"""

import gc
import inspect
import itertools
import math
import os
import re
import subprocess
import time

import requests

import config
from schemas import Word, Sentence, is_filler_token

_model = None
_supports_hotwords = None

SENTENCE_END = re.compile(r"[.!?…]['\")\]]*$")
MAX_SENTENCE_WORDS = 12
MAX_SENTENCE_S = 6.0
SENTENCE_GAP_S = 0.6


# Approximate resident cost of loading each faster-whisper size (weights +
# CTranslate2 runtime on CPU). Conservative on purpose: the price of guessing
# low is not a slow load, it is the kernel killing the WHOLE worker — every
# in-flight turn — the moment the fallback fires on a small instance. An
# unknown name is priced as medium-class so it can never sneak a big load
# past the guard.
_GB = 1024 ** 3
_MODEL_RAM_BYTES = (
    ("tiny", int(0.4 * _GB)),
    ("base", int(0.6 * _GB)),
    ("small", int(1.2 * _GB)),
    ("medium", int(2.6 * _GB)),
    ("large", int(4.6 * _GB)),
)


def _guard_model_ram():
    """Refuse to load the local model when the container cannot hold it.

    Deepgram is the primary transcriber; this local model exists as its
    fallback. On a 512MB instance the fallback's own load is an instant OOM —
    indistinguishable from a crash, and it takes every running job with it.
    Raising here instead fails ONE index job with an honest message, and the
    retry usually lands back on the cloud service anyway."""
    import storage
    avail = storage._cgroup_memory_available()
    if avail is None:
        return                    # cannot measure: never block on a guess
    name = (config.WHISPER_MODEL or "").lower()
    need = next((b for prefix, b in _MODEL_RAM_BYTES
                 if name.startswith(prefix)), int(2.6 * _GB))
    if avail < need:
        raise RuntimeError(
            f"local speech model '{config.WHISPER_MODEL}' needs about "
            f"{need / _GB:.1f} GB to load and this instance has "
            f"{avail / _GB:.2f} GB free — refusing (the load would be "
            "OOM-killed and take every running job with it). Cloud "
            "transcription will retry.")


def get_model():
    global _model
    if _model is None:
        _guard_model_ram()
        from faster_whisper import WhisperModel
        from follow import cpu_count
        # Use the slot's CPU allocation, capped to avoid oversubscribing a
        # shared host. Model weights and decoding remain exactly the same.
        threads = max(1, min(8, math.ceil(cpu_count())))
        _model = WhisperModel(config.WHISPER_MODEL,
                              device=config.WHISPER_DEVICE,
                              compute_type=config.WHISPER_COMPUTE,
                              cpu_threads=threads)
    return _model


def _hotword_terms():
    """The brand vocabulary as discrete terms (Deepgram 'keyterm'); whisper
    takes the same list as one raw 'hotwords' string."""
    return [t for t in (x.strip()
                        for x in re.split(r"[,\n]", config.WHISPER_HOTWORDS))
            if t]


DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
DEEPGRAM_RETRIES = 2
_FALLBACK_PREFIX = "speech recognition fell back to the local model"
_SPARSE_PREFIX = "speech recognition re-ran on the local model"


def _wav_duration_s(wav_path):
    """Duration of the index wav from its header alone (16k mono PCM — a
    few bytes read, never the audio). 0.0 when unreadable, which disables
    the sparse check rather than failing the index."""
    try:
        import wave
        with wave.open(wav_path, "rb") as w:
            rate = w.getframerate() or 16000
            return w.getnframes() / float(rate)
    except Exception:
        return 0.0


def _too_sparse(words, dur):
    """Is this transcript impossibly thin for audio this long?

    Deepgram nova-3 supports a short list of languages, and detect_language
    picks the nearest member of THAT list — so Arabic speech comes back as
    "Portuguese" or "Turkish" with ZERO words, as a 2xx the caller reads as
    success (projects 295/296, Jul 31 2026: a man visibly talking for 130s,
    0 words, and the agent told the user their video had no speech). An
    HTTP success carrying no transcript for real-length audio is a failed
    transcription wearing a success code; whisper (which handles ~100
    languages, Arabic included) must get its turn. Thresholds are deliberately
    conservative: a file nobody speaks in is settled by _no_voice in under a
    second, while a false negative costs a user their whole edit."""
    if not words:
        return dur >= 3.0
    if dur < 20.0:
        return False
    # Under ~3 words per minute of audio: nobody talks that slowly; this is
    # a mis-detected language emitting near-nothing (a real case emitted
    # exactly one hallucinated word for 27s of continuous speech).
    return len(words) < max(3.0, dur * 0.05)


class HostedLanguage(str):
    """The hosted engine's language name, carrying how sure it was of it."""
    confidence = None


def _parse_deepgram(payload):
    """Deepgram response -> ([Word], language). Raises on a shape we don't
    recognise rather than silently returning an empty transcript — an empty
    transcript is indistinguishable from 'this video has no speech', which is
    a claim we then make to the user's face."""
    results = payload.get("results") or {}
    channels = results.get("channels") or []
    if not channels:
        raise ValueError("deepgram response has no channels")
    ch = channels[0]
    alts = ch.get("alternatives") or []
    if not alts:
        raise ValueError("deepgram response has no alternatives")
    words = []
    for w in (alts[0].get("words") or []):
        # punctuated_word carries the terminal punctuation group_sentences
        # splits on; plain 'word' is stripped of it.
        token = str(w.get("punctuated_word") or w.get("word") or "").strip()
        if not token:
            continue
        try:
            t0, t1 = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("deepgram word is missing start/end timestamps")
        # None, not 0, when the response carries no speaker: "everyone is
        # speaker 0" and "nobody diarized this" are different facts, and only
        # one of them can be acted on.
        spk = w.get("speaker")
        try:
            spk = int(spk) if spk is not None else None
        except (TypeError, ValueError):
            spk = None
        words.append(Word(w=token, t0=round(t0, 3), t1=round(t1, 3),
                          speaker=spk, confidence=w.get("confidence"),
                          filler=is_filler_token(token)))
    lang = HostedLanguage(ch.get("detected_language")
                          or alts[0].get("language") or "en")
    lang.confidence = ch.get("language_confidence")
    return words, lang


def _upload_payload(wav_path):
    """(bytes, content_type) for the Deepgram request.

    The index wav is 16k mono PCM; FLAC is lossless and roughly halves the
    bytes on the wire, so transcription of a long video starts seconds
    sooner. Only the ENCODED payload changes — the sparse check and every
    duration read still use the wav on disk. Any failure (no ffmpeg, a
    conversion error, a flac that somehow came out bigger) falls back to the
    wav bytes, never to a dead index."""
    if config.DEEPGRAM_UPLOAD == "flac":
        flac_path = wav_path + ".flac"
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", wav_path,
                 "-c:a", "flac", "-compression_level", "5", flac_path],
                check=True, capture_output=True, timeout=120)
            if 0 < os.path.getsize(flac_path) < os.path.getsize(wav_path):
                with open(flac_path, "rb") as f:
                    return f.read(), "audio/flac"
        except Exception as e:
            print(f"[transcribe] flac conversion skipped "
                  f"({str(e)[:120]}) — sending wav", flush=True)
        finally:
            try:
                os.unlink(flac_path)
            except OSError:
                pass
    with open(wav_path, "rb") as f:
        return f.read(), "audio/wav"


def _transcribe_deepgram(wav_path, language=None, model=None):
    params = {
        "model": model or config.DEEPGRAM_MODEL,
        # punctuation + capitalisation: group_sentences splits on terminal
        # punctuation, so an unpunctuated transcript would be one long run-on.
        "smart_format": "true",
        "punctuate": "true",
    }
    # A known language is sent as such; otherwise Deepgram guesses it.
    if language:
        params["language"] = language
    else:
        params["detect_language"] = "true"
    # Round 69. Both are included in nova-3's per-minute price and both were
    # off, which cost far more than it looks:
    #   diarize      — without it the index knows what was said and never who
    #                  said it, so "keep only the interviewer" has no data.
    #   filler_words — nova-3 DROPS "um"/"uh" unless asked. remove_filler_words
    #                  cuts the video at word timestamps, so with no fillers in
    #                  the transcript there is nothing to cut: measured across
    #                  85 prod indexes and 12,263 words, ZERO filler tokens.
    #                  That tool has been a guaranteed no-op on every video
    #                  ever uploaded.
    if config.DEEPGRAM_DIARIZE:
        params["diarize"] = "true"
    if config.DEEPGRAM_FILLER_WORDS:
        params["filler_words"] = "true"
    # Billed per feature on top of transcription — opt-in only.
    for feat in config.DEEPGRAM_INTELLIGENCE:
        params[feat] = "true"
    terms = _hotword_terms()
    if terms:
        params["keyterm"] = terms      # requests repeats the key per term
    audio, content_type = _upload_payload(wav_path)
    return _parse_deepgram(_ask_deepgram(params, audio, content_type))


def _ask_deepgram(params, audio, content_type, retries=None):
    """The service's answer to one request, waiting out a 429 or a 5xx."""
    retries = DEEPGRAM_RETRIES if retries is None else retries
    last = None
    for attempt in range(retries + 1):
        try:
            r = requests.post(
                DEEPGRAM_URL, params=params, data=audio,
                headers={"Authorization": f"Token {config.DEEPGRAM_API_KEY}",
                         "Content-Type": content_type},
                timeout=config.DEEPGRAM_TIMEOUT_S)
        except requests.RequestException as e:
            last = e
        else:
            if r.status_code < 300:
                return r.json()
            # 4xx (bad key, bad audio) will fail identically forever — only a
            # 429/5xx is worth waiting on.
            if r.status_code < 500 and r.status_code != 429:
                raise ValueError(
                    f"deepgram {r.status_code}: {r.text[:160]}")
            last = ValueError(f"deepgram {r.status_code}: {r.text[:160]}")
        if attempt < retries:
            time.sleep(1.5 * 2 ** attempt)
    raise last


def _deepgram_gap(audio, language):
    """[Word] the hosted engine hears in one packed window of gaps.

    What a transcript leaves out is mostly speech in another language than its
    own: English in a Spanish travel film, Shona in an English service. The
    window is read in any language and in the transcript's, and the reading
    with more words the engine is sure of stands. Raises when neither came."""
    readings, failed = [], None
    for name in ("multi", str(language).split("-")[0].lower()):
        try:
            payload = _ask_deepgram(
                {"model": config.DEEPGRAM_MODEL, "smart_format": "true",
                 "punctuate": "true", "language": name},
                audio, "audio/wav", retries=HOSTED_GAP_RETRIES)
            channels = (payload.get("results") or {}).get("channels") or []
            # A channel with no alternatives is how it says it heard nothing.
            readings.append([] if channels and not channels[0].get("alternatives")
                            else _parse_deepgram(payload)[0])
        except Exception as exc:  # noqa: BLE001 - the other reading may stand
            failed = exc
    if not readings:
        raise failed
    return max(readings, key=lambda words: sum(w.confidence or 0.0 for w in words))


def _release_model():
    """Drop the cached whisper model and give the memory back.

    `_model` is a process-lifetime cache, which is right when whisper IS the
    transcriber (every index uses it) and actively harmful when it is only the
    fallback: 'medium' holds ~1.5GB for the life of the process to save a reload
    on a path that should almost never run. That resident 1.5GB is what
    OOM-killed the worker in prod — job 204 transcribed a 19-min video, then the
    SAME process ran the next index's proxy encode + a preview render + an agent
    turn, and the box died with no traceback (SIGKILL), taking a customer's
    video down with it.
    """
    global _model
    _model = None
    gc.collect()


def _report_progress(progress_cb, fraction):
    """Report bounded ASR progress without making telemetry fatal."""
    if not progress_cb:
        return
    try:
        progress_cb(max(0.0, min(1.0, float(fraction))))
    except Exception:
        # A UI/heartbeat callback must never turn a valid transcript into a
        # failed index. The executor's independent lease heartbeat remains the
        # authority if progress reporting itself is unavailable.
        pass


def _voiced_gaps(wav, words):
    """Yield voiced PCM and its original sample offset inside holes in the index."""
    import numpy as np
    from faster_whisper.vad import get_speech_timestamps

    rate = wav.getframerate()
    end = wav.getnframes()
    cursor = 0
    for word in [*words, None]:
        stop = end if word is None else min(end, round(word.t0 * rate))
        # Two seconds is Whisper VAD's normal pause between utterances. A
        # partial index can have long holes even when its total count looks fine.
        if stop - cursor >= 2 * rate:
            # Overlap adjacent blocks so a sentence crossing a read boundary
            # has context on both sides. Each word has one owner by midpoint.
            for core in range(cursor, stop, 45 * rate):
                core_end = min(stop, core + 45 * rate)
                start = max(cursor, core - rate)
                finish = min(stop, core_end + rate)
                wav.setpos(start)
                samples = np.frombuffer(wav.readframes(finish - start), dtype="<i2").astype("float32") / 32768
                if not samples.any():
                    continue
                for speech in get_speech_timestamps(samples, sampling_rate=rate, min_speech_duration_ms=250):
                    left, right = int(speech["start"]), int(speech["end"])
                    yield samples[left:right], (start + left) / rate, core / rate, core_end / rate
        if word is not None:
            cursor = max(cursor, min(end, round(word.t1 * rate)))


# Whisper decodes a fixed 30 s window per call, however short the audio it is
# given: a 0.4 s span costs a whole window. A long source with music or crowd
# under the dialogue has thousands of short voiced spans in its gaps, and one
# call each kept a 2.3-hour upload's index on the box CPU for hours (#555,
# job 142365). Spans are packed into windows just under whisper's own, apart
# by a pause, decoded once per window, and every word goes back to its span.
RECOVERY_WINDOW_S = 28.0
RECOVERY_PAUSE_S = 0.5


def _packed_windows(spans, rate=16000):
    """Group (audio, offset, start, end) spans into decode windows."""
    pause = int(RECOVERY_PAUSE_S * rate)
    limit = int(RECOVERY_WINDOW_S * rate)
    batch, length = [], 0
    for span in spans:
        need = len(span[0]) + (pause if batch else 0)
        if batch and length + need > limit:
            yield batch
            batch, length, need = [], 0, len(span[0])
        batch.append(span)
        length += need
    if batch:
        yield batch


def _packed_audio(batch, rate=16000):
    """(samples, places): one window's spans laid out a pause apart, and where
    each lies: (from, to, offset, start, end, clip)."""
    import numpy as np
    gap = np.zeros(int(RECOVERY_PAUSE_S * rate), dtype="float32")
    parts, places, at = [], [], 0.0
    for i, (audio, offset, start, end) in enumerate(batch):
        if i:
            parts.append(gap)
            at += RECOVERY_PAUSE_S
        clip = len(audio) / rate
        places.append((at, at + clip, offset, start, end, clip))
        parts.append(np.asarray(audio, dtype="float32"))
        at += clip
    return (parts[0] if len(parts) == 1 else np.concatenate(parts)), places


def _at_their_spans(recovered, places):
    """Words timed in a packed window -> [(word, offset, start, end, clip_end)]."""
    half = RECOVERY_PAUSE_S / 2
    out = []
    for word in recovered:
        mid = (word.t0 + word.t1) / 2
        for p0, p1, offset, start, end, clip in places:
            if p0 - half <= mid < p1 + half:
                out.append((word.model_copy(update={
                    "t0": max(0.0, word.t0 - p0), "t1": min(clip, word.t1 - p0)}),
                    offset, start, end, clip))
                break
    return out


def _decode_window(batch, rate=16000, language=None):
    """One whisper pass over packed spans -> [(word, offset, start, end, clip_end)]."""
    source, places = _packed_audio(batch, rate)
    if language:
        recovered, lang = _transcribe_whisper(source, presegmented=True,
                                              language=language)
    else:
        recovered, lang = _transcribe_whisper(source, presegmented=True)
    return _at_their_spans(recovered, places), lang


# The gaps used to be decoded by the local model on the box's CPU: 88 windows
# of a 3-hour upload took 8,332 s, 2.3 of the 2.5 hours its owner waited
# (#555, #2036, job 146817), and wrote its Shona as broken English. Read again
# by the hosted engine in any language, the same windows took 7 s and gave
# 1,994 words for the local 2,021; p6907's Romanian, 1,954 for 1,321. The
# local model decodes only a window the service did not answer, so a busy
# service is waited out (45 s at most) first: a window costs the CPU 95 s.
HOSTED_GAP_CALLS = 6
HOSTED_GAP_RETRIES = 5
HOSTED_GAP_GROUP = 16


def _hosted_windows(batches, language, rate=16000):
    """{window number: its placed words} for every window the hosted engine
    answered. One it did not answer is missing, and is decoded locally."""
    import io
    import wave
    from concurrent.futures import ThreadPoolExecutor

    def ask(item):
        number, batch = item
        try:
            source, places = _packed_audio(batch, rate)
            pcm = (source * 32767).clip(-32768, 32767).astype("<i2")
            body = io.BytesIO()
            with wave.open(body, "wb") as out:
                out.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                out.writeframes(pcm.tobytes())
            words = _deepgram_gap(body.getvalue(), language)
            return number, _at_their_spans(words, places)
        except Exception as exc:  # noqa: BLE001 - the local model decodes it
            print(f"[transcribe] hosted gap window {number}: "
                  f"{type(exc).__name__}: {str(exc)[:120]}", flush=True)
            return number, None

    with ThreadPoolExecutor(HOSTED_GAP_CALLS) as pool:
        return {n: got for n, got in pool.map(ask, enumerate(batches))
                if got is not None}


def _recover_missing_dialogue(wav_path, words, lang, warnings):
    """Decode untranscribed voiced passages, keeping primary words and diarization intact."""
    import wave
    additions = []
    began, spans, windows, hosted = time.monotonic(), 0, 0, 0
    try:
        with wave.open(str(wav_path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                return words, lang
            packed = _packed_windows(_voiced_gaps(wav, words))
            # A few windows' audio in memory at a time, however long the file.
            while batches := list(itertools.islice(packed, HOSTED_GAP_GROUP)):
                # A transcript with words has a language to name; without one
                # the local model's own detection is what finds it.
                answers = (_hosted_windows(batches, lang)
                           if words and lang and config.TRANSCRIBER == "deepgram"
                           else {})
                hosted += len(answers)
                for number, batch in enumerate(batches):
                    spans += len(batch)
                    windows += 1
                    # p6709 (#2392): each gap window detected its own language
                    # and game noise in an English video came back as Arabic
                    # words; gaps are decoded in the transcript's language
                    recovered, recovered_lang = (
                        (answers[number], lang) if number in answers
                        else _decode_window(batch, language=lang)
                        if words and lang else _decode_window(batch))
                    for word, offset, start, end, clip_end in recovered:
                        t0 = round(offset + max(0.0, word.t0), 3)
                        t1 = round(offset + min(clip_end, word.t1), 3)
                        if t1 > t0 and start <= (t0 + t1) / 2 < end:
                            additions.append(word.model_copy(update={"t0": t0, "t1": t1}))
                    if not words and recovered:
                        lang = recovered_lang
    except Exception as exc:
        print(f"[transcribe] missing-dialogue recovery: {type(exc).__name__}", flush=True)
    if spans:
        print(f"[transcribe] missing-dialogue recovery: {spans} voiced span(s) in "
              f"{windows} window(s) ({hosted} hosted), "
              f"{len(additions)} word(s), "
              f"{time.monotonic() - began:.0f}s", flush=True)
    if additions:
        # p6726 (#2905): whisper over music in the gaps loops one phrase;
        # recovered words that are mostly a measured loop are not dialogue
        import transcript_noise
        if transcript_noise.unusable(additions):
            print(f"[transcribe] missing-dialogue recovery: {len(additions)} "
                  "word(s) are a decoder loop over non-speech; not added",
                  flush=True)
            return words, lang
        additions = transcript_noise.speech_words(additions)
    if additions:
        if warnings is not None:
            warnings.append(f"Recovered {len(additions)} words from speech in gaps in the original transcript.")
        return sorted([*words, *additions], key=lambda w: w.t0), lang
    return words, lang


# Where the spelling of an English hesitation is an everyday word: "um" is "a"
# or "one" in Portuguese, "around" or "in order to" in German.
WORDS_NOT_HESITATIONS = {"pt": {"um"}, "de": {"um"}}


def _keep_real_words(words, lang):
    """Untag the hesitations that are words in the spoken language. Captions
    leave a tagged word out, and 17 of 25 Portuguese uploads had "um" tagged
    (#3185). Decided once, here: only now is the language settled."""
    real = WORDS_NOT_HESITATIONS.get(str(lang or "").split("-")[0].lower())
    if not real:
        return words
    return [w.model_copy(update={"filler": False})
            if w.filler and "".join(c for c in w.w.lower() if c.isalpha()) in real
            else w for w in words]


def transcribe(wav_path, warnings=None, progress_cb=None):
    """Returns (words: [Word], language: str)."""
    _report_progress(progress_cb, 0.0)
    try:
        words, lang = _primary_transcription(wav_path, warnings, progress_cb)
        words, lang = _recover_missing_dialogue(wav_path, words, lang, warnings)
        return _keep_real_words(words, lang), lang
    finally:
        if config.TRANSCRIBER == "deepgram" and _model is not None:
            _release_model()


# How sure the hosted engine is of a language it names right: 0.9998 and up on
# clear Turkish and Hindi. It read ten minutes of Catalan as Spanish at 0.94.
SURE_LANGUAGE = 0.99


def _detect_spoken_language(wav_path):
    """Whisper's guess at the language spoken in the file, or None.

    Only the language-identification step runs: VAD finds the speech and
    whisper reads a few 30 s windows of it. Nothing is decoded into words, so
    this costs a minute on a two-hour file where a full local transcription
    costs hours (#555: a 1.9 h Japanese wedding Deepgram heard as 'id' spent
    5.5 h in local whisper)."""
    try:
        _segments, info = get_model().transcribe(
            wav_path, vad_filter=True, language_detection_segments=4)
        lang = str(getattr(info, "language", "") or "").strip().lower()
        return lang or None
    except Exception as e:
        print(f"[transcribe] language detection failed ({str(e)[:160]})",
              flush=True)
        return None


def _mostly_unheard(wav_path, words):
    """Does the audio hold more voiced time without words than the transcript
    covers? Measured with the recovery's own gaps, so it needs no guess at
    how fast people talk."""
    import wave
    try:
        with wave.open(str(wav_path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                return False
            missed = sum(len(span[0]) for span in _voiced_gaps(wav, words)) / 16000
    except Exception as e:
        print(f"[transcribe] voiced coverage not measured ({str(e)[:120]})",
              flush=True)
        return False
    covered = sum(max(0.0, w.t1 - w.t0) for w in words) + sum(
        max(0.0, b.t0 - a.t1) for a, b in zip(words, words[1:])
        if b.t0 - a.t1 < 2.0)
    # Under one recovery window, the local decode is as quick as asking again.
    return missed > RECOVERY_WINDOW_S and missed > covered


# What whisper's decode passes to its voice detector (_transcribe_whisper).
WHISPER_VAD = {"min_silence_duration_ms": 500, "speech_pad_ms": 400}


def _no_voice(wav_path):
    """True when whisper's own voice detector passes nothing in the file.

    Whisper decodes only what this detector passes, at these settings, so
    over such a file it returns no words: loading it and asking is minutes
    for the answer already in hand. The settings are the ones it decodes
    with (WHISPER_VAD), not the gap finder's, which skips voices under 250 ms:
    four of project 6939's clips hold one, and whisper heard words in them.
    False whenever this was not measured."""
    import wave
    import numpy as np
    try:
        from faster_whisper.vad import get_speech_timestamps
        with wave.open(str(wav_path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                return False
            # A minute at a time, each with the second before it, so a voice
            # across a boundary is whole in one of them.
            rate, end = 16000, wav.getnframes()
            for core in range(0, end, 60 * rate):
                start = max(0, core - rate)
                wav.setpos(start)
                samples = np.frombuffer(
                    wav.readframes(min(end, core + 60 * rate) - start),
                    dtype="<i2").astype("float32") / 32768
                if samples.any() and get_speech_timestamps(
                        samples, sampling_rate=rate, **WHISPER_VAD):
                    return False
            return True
    except Exception as e:
        print(f"[transcribe] voice not measured ({str(e)[:120]})", flush=True)
        return False


def _reheard_in_spoken_language(wav_path, words, lang, dur, warnings):
    """(words, lang): the hosted transcript, asked again in the language that
    is spoken when most of the speech has no words.

    #555, job 146685: 16 minutes of Romanian were guessed 'it' and came back
    as 60 words, just over the sparse limit. Recovery then decoded 37 windows
    on the CPU, in Italian, for over half an hour. Named 'ro', the same engine
    returned 1902 words in 9 s. It is kept only when it hears most of the speech.

    A close relative's words cover the speech and are still the wrong ones:
    p6948's Catalan came back as 935 half-Spanish words (#3689). So a guess
    the engine itself was unsure of is checked too, and the named reading
    then stands when it hears about as much."""
    sure = getattr(lang, "confidence", None)
    unsure = sure is not None and float(sure) < SURE_LANGUAGE
    unheard = _mostly_unheard(wav_path, words)
    if not unheard and not unsure:
        return words, lang
    heard = _detect_spoken_language(wav_path)
    if not heard or heard == str(lang).split("-")[0].lower():
        return words, lang
    found = _deepgram_in_language(wav_path, heard, dur)
    import transcript_noise
    if found is None or transcript_noise.unusable(found[0]):
        return words, lang
    before = len(transcript_noise.speech_words(words))
    after = len(transcript_noise.speech_words(found[0]))
    if (after <= before if unheard else after < 0.9 * before) or \
            _mostly_unheard(wav_path, found[0]):
        return words, lang
    if warnings is not None:
        warnings.append(
            f"speech recognition re-ran with the language named: the hosted "
            f"engine guessed '{lang}' and heard {len(words)} words; told the "
            f"language is '{heard}', it transcribed {len(found[0])} words")
    return found


def _deepgram_in_language(wav_path, lang, dur):
    """Deepgram again with the language named, on the configured model and
    then on nova-2 (which covers more languages). (words, lang) or None."""
    for model in dict.fromkeys((config.DEEPGRAM_MODEL, "nova-2")):
        try:
            words, _ = _transcribe_deepgram(wav_path, language=lang,
                                            model=model)
        except Exception as e:
            print(f"[transcribe] deepgram {model} in '{lang}' failed "
                  f"({str(e)[:160]})", flush=True)
            continue
        if not _too_sparse(words, dur):
            print(f"[transcribe] deepgram {model} in '{lang}' heard "
                  f"{len(words)} word(s)", flush=True)
            return words, lang
    return None


def _primary_transcription(wav_path, warnings, progress_cb):
    def transcribe_local():
        # Preserve the historical one-argument call when progress is unused;
        # downstream integrations and tests may wrap this seam.
        if progress_cb is None:
            return _transcribe_whisper(wav_path)
        return _transcribe_whisper(wav_path, progress_cb=progress_cb)

    if config.TRANSCRIBER == "deepgram":
        try:
            words, lang = _transcribe_deepgram(wav_path)
            dur = _wav_duration_s(wav_path)
            if not _too_sparse(words, dur):
                words, lang = _reheard_in_spoken_language(
                    wav_path, words, lang, dur, warnings)
                _report_progress(progress_cb, 1.0)
                return words, lang
            # Both engines agree when nobody speaks. #555, project 6939: of
            # 54 generated clips with music and effects but no speech, most
            # kept the local model on the CPU for 30 to 75 s each to find no
            # words, and the last was ready 21 minutes after Send. In 30 days
            # that was 46% of all clip analysis. Most such clips hold no
            # voice, which takes under a second to measure.
            if not words and _no_voice(wav_path):
                print(f"[transcribe] no words and no voice in {dur:.0f}s of "
                      "audio: nobody speaks", flush=True)
                _report_progress(progress_cb, 1.0)
                return words, lang
            # A 2xx with (near-)zero words on minutes of audio is not a
            # transcript, it is nova-3 meeting a language it does not
            # support. Whisper covers ~100; run it and keep whichever
            # engine actually heard the speech.
            print(f"[transcribe] deepgram returned {len(words)} word(s) for "
                  f"{dur:.0f}s of audio (detected '{lang}') — likely an "
                  "unsupported language", flush=True)
            # Usually the guess was wrong, not the engine: ask whisper which
            # language is spoken and give Deepgram that language. A full
            # local transcription of a long file takes hours on the CPU, so
            # it stays the last resort.
            heard = _detect_spoken_language(wav_path)
            if heard and heard != str(lang).lower():
                found = _deepgram_in_language(wav_path, heard, dur)
                if found is not None:
                    if warnings is not None:
                        warnings.append(
                            f"speech recognition re-ran with the language "
                            f"named: the hosted engine guessed '{lang}' and "
                            f"heard {len(words)} words; told the language is "
                            f"'{heard}', it transcribed {len(found[0])} words")
                    _report_progress(progress_cb, 1.0)
                    return found
            print("[transcribe] re-running on local whisper", flush=True)
            try:
                w_words, w_lang = transcribe_local()
            except Exception as e:
                print(f"[transcribe] whisper retry failed ({str(e)[:160]}); "
                      "keeping the deepgram result", flush=True)
                _report_progress(progress_cb, 1.0)
                return words, lang
            # p6726 (#2905): the count compares SPEECH, not tokens. Whisper
            # over a wedding song looped one phrase 6733 times and beat
            # deepgram's 23 real words on raw count.
            # An engine whose output is mostly a measured loop is not heard
            # speech anywhere: its remainder is the same hallucination.
            import transcript_noise
            if not transcript_noise.unusable(w_words) and \
                    len(transcript_noise.speech_words(w_words)) > \
                    len(transcript_noise.speech_words(words)):
                if warnings is not None and not any(
                        w.startswith(_SPARSE_PREFIX) for w in warnings):
                    warnings.append(
                        f"{_SPARSE_PREFIX}: the hosted engine heard almost "
                        f"nothing (detected '{lang}', {len(words)} words) but "
                        f"local whisper transcribed {len(w_words)} words "
                        f"(language '{w_lang}') — the local engine's "
                        "transcript is in use")
                return w_words, w_lang
            return words, lang
        except Exception as e:
            # A hosted ASR having a bad day must not fail the whole index — but
            # the user is then reading a transcript from the WEAKER engine, and
            # every cut and caption is snapped to it. Say so instead of passing
            # it off as the good one.
            print(f"[transcribe] deepgram failed ({str(e)[:160]}); "
                  "falling back to local whisper", flush=True)
            # The indexer retries transcribe() once, so guard against saying
            # this twice in one index.
            if warnings is not None and not any(
                    w.startswith(_FALLBACK_PREFIX) for w in warnings):
                warnings.append(
                    f"{_FALLBACK_PREFIX} ({str(e)[:100]}) — the transcript "
                    "may be less accurate than usual on noisy audio")
    return transcribe_local()


def _transcribe_whisper(wav_path, progress_cb=None, *, presegmented=False,
                        language=None):
    """Returns (words: [Word], language: str). ``language``: decode in it
    instead of detecting one per pass."""
    global _supports_hotwords
    model = get_model()
    # speech_pad_ms keeps VAD from shaving word tails (especially the very
    # last words of the clip); 500ms min-silence keeps short gaps inside
    # sentences from being dropped as non-speech.
    kwargs = dict(
        word_timestamps=True, vad_filter=not presegmented,
        beam_size=config.WHISPER_BEAM_SIZE,
        # A temperature-fallback ladder + these thresholds are whisper's own
        # anti-hallucination guard: if a window decodes with a bad avg-logprob
        # (garbage) it retries hotter instead of emitting confident nonsense.
        # NOTE: compression_ratio_threshold is DISABLED by default (None). The
        # library's 2.4 reads "the speaker repeated themselves" as a looping
        # hallucination and collapses the repeats — and any replacement number
        # would just be a cap on how often a user may repeat a take, which is
        # unknowable for the raw footage this product exists to cut. See the
        # config note; VAD + no_speech + logprob still guard hallucination.
        temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        compression_ratio_threshold=config.WHISPER_COMPRESSION_RATIO_THRESHOLD,
        log_prob_threshold=-1.0,
        no_speech_threshold=0.6,
        # Each window decoded independently — one mis-heard proper noun can't
        # snowball into the next window's context.
        condition_on_previous_text=False,
        vad_parameters=dict(WHISPER_VAD))
    if language:
        kwargs["language"] = str(language).split("-")[0].lower()
    if config.WHISPER_INITIAL_PROMPT.strip():
        kwargs["initial_prompt"] = config.WHISPER_INITIAL_PROMPT.strip()
    # 'hotwords' biases every window toward domain vocab (brand names). Guarded
    # by a signature check so an older faster-whisper can't crash the index.
    if _supports_hotwords is None:
        _supports_hotwords = "hotwords" in inspect.signature(
            model.transcribe).parameters
    hot = config.WHISPER_HOTWORDS.strip()
    if hot and _supports_hotwords:
        kwargs["hotwords"] = hot
    segments, info = model.transcribe(wav_path, **kwargs)
    duration = (_wav_duration_s(wav_path)
                or float(getattr(info, "duration", 0.0) or 0.0))
    words = []
    for seg in segments:
        for w in (seg.words or []):
            token = (w.word or "").strip()
            if not token:
                continue
            # No speaker: whisper does not diarize, and inventing one would
            # make an undiarized transcript indistinguishable from a
            # single-speaker one.
            words.append(Word(w=token,
                              t0=round(float(w.start), 3),
                              t1=round(float(w.end), 3),
                              confidence=getattr(w, "probability", None),
                              filler=is_filler_token(token)))
        if duration > 0:
            _report_progress(
                progress_cb, float(getattr(seg, "end", 0.0) or 0.0)
                / duration)
    _report_progress(progress_cb, 1.0)
    return words, getattr(info, "language", "en")


def group_sentences(words):
    """[Word] -> [Sentence].

    Breaks on terminal punctuation, a pause > SENTENCE_GAP_S, a SPEAKER
    change, or — hard caps that make run-ons impossible — when adding the
    next word would exceed MAX_SENTENCE_WORDS words or MAX_SENTENCE_S
    seconds.

    The speaker break is round 69 and is not cosmetic: a sentence spanning
    two people is a line the transcript panel attributes to one of them, a
    caption that puts an interruption on the wrong face, and a cut range
    that lands mid-handover.
    """
    sentences = []
    start_i = 0
    for i, w in enumerate(words):
        is_last = i == len(words) - 1
        punct_break = bool(SENTENCE_END.search(w.w))
        gap_break = (not is_last and
                     words[i + 1].t0 - w.t1 > SENTENCE_GAP_S)
        speaker_break = (not is_last and w.speaker is not None
                         and words[i + 1].speaker is not None
                         and words[i + 1].speaker != w.speaker)
        cap_break = (not is_last and (
            (i - start_i + 2) > MAX_SENTENCE_WORDS or
            (words[i + 1].t1 - words[start_i].t0) > MAX_SENTENCE_S))
        if punct_break or gap_break or speaker_break or cap_break or is_last:
            chunk = words[start_i:i + 1]
            spk = {x.speaker for x in chunk if x.speaker is not None}
            sentences.append(Sentence(
                id=f"s{len(sentences) + 1}",
                text=" ".join(x.w for x in chunk),
                t0=chunk[0].t0,
                t1=chunk[-1].t1,
                wi0=start_i,
                wi1=i,
                speaker=spk.pop() if len(spk) == 1 else None,
            ))
            start_i = i + 1
    return sentences

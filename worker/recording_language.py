"""Recording and local language decisions from recognizer posteriors on speech."""
from collections import Counter
import json
import unicodedata
import wave

import numpy as np


def script_preference(history):
    counts = Counter()
    for row in history:
        if row.get("role") != "user":
            continue
        for ch in str(row.get("content") or ""):
            if ch.isalpha():
                counts[unicodedata.name(ch, "").split(" ", 1)[0]] += 1
    arabic, devanagari = counts["ARABIC"], counts["DEVANAGARI"]
    if max(arabic, devanagari) >= 4 and max(arabic, devanagari) > 2 * min(arabic, devanagari):
        return "ur" if arabic > devanagari else "hi"
    return None


class LanguageEvidence(dict):
    """Serializable measurements; customer messages are only used to resolve an acoustic tie."""
    def __init__(self, history=(), load_history=None):
        super().__init__(script_preference=script_preference(history))
        self.history = history
        self.load_history = load_history

    def requested_language(self, candidates):
        # A Studio request can be typed while the upload is still indexing.
        # Read it when the recognizer actually needs the tie-break.
        try:
            history = self.load_history() if self.load_history else self.history
        except Exception as exc:
            self["preference_unavailable"] = type(exc).__name__
            return None
        messages = [{"scope": "this recording" if row.get("current_project", True) else "other recording",
                     "text": row["content"]} for row in history if row.get("role") == "user" and row.get("content")]
        if not messages:
            return None
        local = [r for r in history if r.get("current_project", True)]
        script = script_preference(local) or script_preference(history)
        if candidates[0] in ("hi", "ur") and script in candidates:
            self.update(script_preference=script, preference_source="account_writing_system")
            return script
        import llm
        answer = llm.ask_text(
            "Read the quoted customer's language directions. Among the acoustic candidates, which "
            "language does the customer identify for this recording's speech, captions or on-screen "
            "wording? Other recordings are only evidence of a stated account-wide preference. A direction "
            "for another film is not a direction for this one. Use a named language even when written in another "
            "script. A translation target alone does not identify the spoken language. Return one "
            "candidate ISO code, or und when there is no evidence.",
            json.dumps({"candidates": candidates, "customer_messages": messages}, ensure_ascii=False),
            max_tokens=12, temperature=0, purpose="recording_script_preference")
        code = str((answer or {}).get("text") or "").strip().lower()
        if code in candidates:
            self.update(script_preference=code, preference_source="customer_language_direction")
            return code
        return None


def decide(rows, preference, resolve=None):
    totals = Counter()
    for row in rows:
        for language, probability in row["scores"].items():
            totals[language] += row["speech_s"] * probability
    if not totals:
        return None
    primary = max(totals, key=totals.get)
    contenders = [code for code in sorted(totals, key=totals.get, reverse=True)
                  if totals[code] >= .65 * totals[primary] or
                  (code in ("hi", "ur") and primary in ("hi", "ur") and totals[code] >= .45 * totals[primary])]
    if (primary in ("hi", "ur") and preference in ("hi", "ur")
            and totals[preference] >= .45 * totals[primary]):
        primary = preference
    elif resolve and len(contenders) > 1:
        explicit = resolve(contenders)
        if explicit in contenders:
            primary = explicit
    for row in rows:
        scores = row["scores"]
        local = max(scores, key=scores.get)
        # A clear switch heard over sustained speech survives the recording prior.
        confident = row["speech_s"] >= 1.2 and scores[local] >= .82 and scores[local] >= 4 * scores.get(primary, 0.)
        row["language"] = local if confident else primary
    return primary


def measure(wav, recognizer, preference, resolve=None):
    from faster_whisper.vad import get_speech_timestamps
    profile = []
    with wave.open(str(wav), "rb") as source:
        rate = source.getframerate()
        if (rate, source.getnchannels(), source.getsampwidth()) != (16000, 1, 2):
            return [], None
        for start in range(0, source.getnframes(), rate * 10):
            samples = np.frombuffer(source.readframes(rate * 10), dtype="<i2").astype("float32") / 32768
            speech = get_speech_timestamps(samples, sampling_rate=rate, min_speech_duration_ms=200)
            if not speech:
                continue
            voiced = np.concatenate([samples[r["start"]:r["end"]] for r in speech])
            _, _, scores = recognizer.detect_language(audio=voiced)
            profile.append({"start": start / rate, "end": (start + len(samples)) / rate,
                            "speech_s": round(len(voiced)/rate, 3),
                            "scores": {lang: round(float(p), 5) for lang, p in scores[:8]}})
    return profile, decide(profile, preference, resolve)


def repair(wav, words, primary, profile, decode):
    """Replace only the words owned by a successfully decoded discordant window."""
    with wave.open(str(wav), "rb") as source:
        for row in profile:
            detected = max(row["scores"], key=row["scores"].get)
            if detected == row["language"] == primary:
                continue
            a, b = row["start"], row["end"]
            left = max(0., a - 1.)
            source.setpos(round(left * 16000))
            audio = np.frombuffer(source.readframes(round((b+1-left)*16000)), dtype="<i2").astype("float32") / 32768
            try:
                recovered, _ = decode(audio, language=row["language"])
            except (OSError, ValueError, RuntimeError) as exc:
                row["decode_error"] = type(exc).__name__
                continue
            prior = [w for w in words if a <= (w.t0+w.t1)/2 < b]
            replacement = []
            for w in recovered:
                middle = left + (w.t0+w.t1)/2
                if a <= middle < b:
                    speaker = next((p.speaker for p in prior if p.t0 <= middle <= p.t1), None)
                    replacement.append(w.model_copy(update={"t0": round(left+w.t0,3),
                                                            "t1": round(left+w.t1,3), "speaker": speaker}))
            if replacement:
                words = [w for w in words if not a <= (w.t0+w.t1)/2 < b] + replacement
                row["retranscribed"] = True
    return sorted(words, key=lambda w: w.t0)

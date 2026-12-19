"""Narration from text in the Studio (#879, p6868, 17 Dec 2026).

"Add a female American voice-over" on a silent screen recording ended with the
Studio asking the user for a recording: add_voiceover only lays an uploaded
file, and nothing could speak a script. The workflows have narrated with
Phonon 31M since 14 Nov (owner's pick: the Easton voice; ptts runtime, CPU,
Apache-2.0, free, no API). This is the same narrator for the Studio: the
editor writes the words, names a voice from the pinned catalog (the user may
name it), and the line is spoken here, on the lane's own CPU.

Pinned like plugins/valmera/skills/_shell/narrate/phonon.json: the model and
the voice catalog are Hub commits, never a moving branch. When VALMERA_MODELS_DIR
holds the model folder (phonon/config.json and model.q8.gguf) it is read from
there; otherwise ptts fetches the pinned revisions once and caches them.
"""
from __future__ import annotations

import os
import threading

MODEL = "hf://gradium/phonon-31m-en@92741c5b07d085ff840e26fea8ce43110b87852f"
CATALOG = "hf://gradium/phonon-voices@da6c9ec0d47be8df5c87c730a3aa97187f3229c3"
DEFAULT_VOICE = "Easton"            # the owner's narrator (14 Nov 2026)
LINE_GAP_S = 0.28                    # a breath between sentences
SAMPLE_RATE = 24000

# The English voices of the pinned catalog: (name, accent, gender, age).
VOICES = (
    ("Zoey", "American", "female", "adult"), ("Juniper", "American", "female", "young adult"),
    ("Everly", "American", "female", "middle-aged"), ("Harper", "American", "female", "adult"),
    ("Hadley", "American", "female", "middle-aged"), ("Delia", "American", "female", "middle-aged"),
    ("Easton", "American", "male", "young adult"), ("Micah", "American", "male", "young adult"),
    ("Trevor", "American", "male", "middle-aged"), ("Russell", "American", "male", "adult"),
    ("Preston", "American", "male", "middle-aged"), ("Miles", "American", "male", "young adult"),
    ("Maeve", "British", "female", "adult"), ("Freya", "British", "female", "young"),
    ("Pippa", "British", "female", "adult"), ("Elodie-Rose", "British", "female", "young"),
    ("Imogen", "British", "female", "adult"), ("Lottie", "British", "female", "young adult"),
    ("Bryony", "British", "female", "middle-aged"), ("Alfie", "British", "male", "young adult"),
    ("Hugh", "British", "male", "middle-aged"), ("Edwin", "British", "male", "middle-aged"),
    ("Spencer", "British", "male", "middle-aged"), ("Toby", "British", "male", "adult"),
    ("Teddy", "British", "male", "young adult"),
)
_BY_NAME = {v[0].casefold(): v[0] for v in VOICES}
_TTS = {}
_LOCK = threading.Lock()


def voice_table():
    """One line per voice, for the tool's description and its notes."""
    return "; ".join(f"{n} ({a} {g}, {age})" for n, a, g, age in VOICES)


def resolve_voice(name):
    """(voice, note): the catalog's own spelling of ``name``; an unknown or
    empty name gets the default voice and a note naming the choices."""
    key = str(name or "").strip().casefold()
    if key in _BY_NAME:
        return _BY_NAME[key], ""
    if not key:
        return DEFAULT_VOICE, ""
    return DEFAULT_VOICE, (f"'{name}' is not a narrator voice, so {DEFAULT_VOICE} read it. "
                           f"Voices: {voice_table()}.")


def _model_source():
    base = os.environ.get("VALMERA_MODELS_DIR") or "/app/models"
    local = os.environ.get("PHONON_DIR") or os.path.join(base, "phonon")
    if os.path.exists(os.path.join(local, "config.json")) and \
            os.path.exists(os.path.join(local, "model.q8.gguf")):
        return local
    return MODEL


def _tts():
    with _LOCK:
        if "tts" not in _TTS:
            import ptts
            _TTS["tts"] = ptts.TTS(_model_source(), lang="en", quant="q8",
                                   voice_catalog=CATALOG)
        return _TTS["tts"]


def lines_of(text):
    """The script as spoken lines: its own line breaks, and each paragraph's
    sentences (a sentence ends at . ! ? followed by a space). Long lines are
    split at commas so one synth call never runs past ~220 characters."""
    out = []
    for para in str(text or "").replace("\r", "").split("\n"):
        para = " ".join(para.split())
        if not para:
            continue
        buf = ""
        for i, ch in enumerate(para):
            buf += ch
            nxt = para[i + 1] if i + 1 < len(para) else " "
            if ch in ".!?" and nxt == " ":
                out.append(buf.strip())
                buf = ""
        if buf.strip():
            out.append(buf.strip())
    final = []
    for ln in out:
        while len(ln) > 220:
            cut = ln.rfind(",", 0, 220)
            cut = cut if cut > 40 else ln.rfind(" ", 0, 220)
            cut = cut if cut > 40 else 220
            final.append(ln[:cut + 1].strip())
            ln = ln[cut + 1:].strip()
        if ln:
            final.append(ln)
    return final


def speak(text, voice, out_path, seed=7):
    """Write the narration of ``text`` in ``voice`` to ``out_path`` (WAV,
    24 kHz mono). Returns (duration_s, [(line, start_s, end_s)])."""
    import wave

    import numpy as np
    tts = _tts()
    sr = int(getattr(tts, "sample_rate", SAMPLE_RATE) or SAMPLE_RATE)
    gap = np.zeros(int(LINE_GAP_S * sr), np.float32)
    parts, timing, t = [], [], 0.0
    for i, line in enumerate(lines_of(text)):
        x = np.asarray(tts.synth(line, voice=voice, seed=seed + 7 * i), np.float32).reshape(-1)
        peak = float(np.abs(x).max()) if x.size else 0.0
        if peak > 0.98:
            x = x * (0.98 / peak)
        if parts:
            parts.append(gap)
            t += LINE_GAP_S
        parts.append(x)
        timing.append((line, round(t, 2), round(t + len(x) / sr, 2)))
        t += len(x) / sr
    if not parts:
        raise ValueError("no words to speak")
    audio = np.concatenate(parts)
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(out_path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return round(len(audio) / sr, 2), timing

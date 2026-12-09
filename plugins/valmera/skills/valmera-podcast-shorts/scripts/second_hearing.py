#!/usr/bin/env python3
"""A second, independent hearing of a short's window: local faster-whisper, word-timed, no API (coherence round 5).

    python second_hearing.py <window media> <out.json> [model]

The window's first hearing (mlx whisper large-v3, or a hearing cached by an earlier run) is never trusted alone: this
one is heard again from the window's own audio by a different recogniser, so a mis-heard word shows as a place where
the two disagree (caption_truth.reconcile). Writes {"engine", "words": [{"w", "t0", "t1", "p"}]} on the window clock.
One model, one CPU thread pool inside this process only (faster-whisper shares nothing with any other hearing).
"""
import json
import os
import subprocess
import sys
import tempfile
import wave

MODEL = os.environ.get("SECOND_HEARING_MODEL", "medium.en")
THREADS = int(os.environ.get("SECOND_HEARING_THREADS", "4"))


def ffmpeg():
    here = os.path.dirname(os.path.realpath(__file__))
    shell = os.path.join(os.path.dirname(here), "..", "_shell")
    sys.path.insert(0, os.path.realpath(shell))
    try:
        import brand
        return brand.FF
    except Exception:  # noqa: BLE001 - the PATH's ffmpeg
        return "ffmpeg"


def hear(src, model=MODEL):
    import numpy as np
    cache = os.path.expanduser(f"~/.cache/huggingface/hub/models--Systran--faster-whisper-{model}")
    if os.path.isdir(cache):
        os.environ.setdefault("HF_HUB_OFFLINE", "1")      # the model is here: never reach the network for it
    from faster_whisper import WhisperModel
    with tempfile.TemporaryDirectory(prefix="hear2-", dir=os.environ.get("TMPDIR")) as tmp:
        wav = os.path.join(tmp, "a.wav")
        subprocess.run([ffmpeg(), "-v", "error", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav],
                       check=True, timeout=600)
        with wave.open(wav, "rb") as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
    m = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=THREADS)
    segments, _ = m.transcribe(pcm, language="en", beam_size=5, word_timestamps=True, vad_filter=False,
                               condition_on_previous_text=True)
    words = []
    for seg in segments:
        for w in seg.words or []:
            text = (w.word or "").strip()
            if text:
                words.append(dict(w=text, t0=round(float(w.start), 3), t1=round(float(w.end), 3),
                                  p=round(float(w.probability or 0), 3)))
    return dict(engine=f"faster-whisper {model}", words=words)


if __name__ == "__main__":
    src, out = sys.argv[1], sys.argv[2]
    got = hear(src, sys.argv[3] if len(sys.argv) > 3 else MODEL)
    with open(out + ".part", "w") as f:
        json.dump(got, f, ensure_ascii=False)
    os.replace(out + ".part", out)
    print(json.dumps(dict(words=len(got["words"]), engine=got["engine"])))

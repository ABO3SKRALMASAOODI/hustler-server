"""Pause trimming never removes a voice the transcript missed (p6936, #3620).

cut_silences cuts the gaps between transcribed words. On a 17-minute Bengali cartoon the transcriber timed some
words short and missed others, so the gaps held speech: the first cut kept "should" and lost the "not" after it,
and removed "he said" and nearly all of "look", so the scene ended before its question.

Before a gap is cut, its sound is measured with the voice detector the transcriber already uses
(faster_whisper's Silero VAD). Where a voice sounds, that part of the gap stays, with the same padding as speech;
only the parts without a voice are cut. A source whose sound cannot be read is cut as before, and says so.
"""
import subprocess

RATE = 16000
HULL_MAX_S = 900.0        # one decode for the cuts' whole stretch up to this long, else one per cut
EDGE_S = 0.3              # sound read on each side of a cut, so a voice crossing its edge is whole


def _decode(src, t0, t1):
    import numpy as np
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, t0):.3f}", "-t", f"{max(0.05, t1 - t0):.3f}",
           "-i", src, "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=120).stdout
    return np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0


def _voices(samples, offset):
    from faster_whisper.vad import get_speech_timestamps
    if not len(samples) or not samples.any():
        return []
    found = get_speech_timestamps(samples, sampling_rate=RATE, min_speech_duration_ms=120,
                                  min_silence_duration_ms=120, speech_pad_ms=30)
    return [(offset + s["start"] / RATE, offset + s["end"] / RATE) for s in found]


def voiced(src, cuts, decode=None, detect=None):
    """[(t0, t1)] source seconds where a voice sounds inside or at the edges of `cuts`; None when unmeasured."""
    decode, detect = decode or _decode, detect or _voices
    if not src or not cuts:
        return None
    try:
        lo = max(0.0, min(a for a, _b in cuts) - EDGE_S)
        hi = max(b for _a, b in cuts) + EDGE_S
        if hi - lo <= HULL_MAX_S:
            return detect(decode(src, lo, hi), lo)
        out = []
        for a, b in cuts:
            a0 = max(0.0, a - EDGE_S)
            out += detect(decode(src, a0, b + EDGE_S), a0)
        return out
    except Exception as exc:  # noqa: BLE001 — unmeasured: the cuts stand, and the caller says so
        print(f"[voice_gaps] voice not measured: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
        return None


def spare(cuts, voices, pad, min_cut=0.1):
    """(cuts with every voiced span and its padding taken out, seconds spared)."""
    held = [(a - pad, b + pad) for a, b in voices or []]
    out, spared = [], 0.0
    for a, b in cuts:
        pieces = [(float(a), float(b))]
        for va, vb in held:
            nxt = []
            for pa, pb in pieces:
                if vb <= pa or va >= pb:
                    nxt.append((pa, pb))
                    continue
                if va > pa:
                    nxt.append((pa, va))
                if vb < pb:
                    nxt.append((vb, pb))
            pieces = nxt
        kept = [[round(pa, 2), round(pb, 2)] for pa, pb in pieces if pb - pa >= min_cut]
        spared += (float(b) - float(a)) - sum(pb - pa for pa, pb in kept)
        out.extend(kept)
    return out, round(spared, 2)

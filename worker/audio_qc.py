"""Deterministic audio QC over a finished render — taste.py for the ears.

Round 98. Every existing audit reads the EDL or the frames; nothing ever
measured the SOUND that actually shipped, and sound is half of why an edit
reads as amateur: a mix mastered 8dB quiet, a true peak that platform
limiters will crush, three seconds of dead air where a cut dropped the
room tone. All of it is measurable in one ffmpeg pass over the file the
executor is already holding, so the render result can state it as fact.

Same contract as taste.critique: pure measurement in, plain-language
findings out, never a hard block — the agent fixes them or keeps one
deliberately and says why. Runs on the EXECUTOR (renderer.py) where the
rendered file is local; the dispatcher only ever reads the numbers.

One decode serves everything: silencedetect logs gaps to stderr while
ebur128 (peak=true) logs integrated loudness / true peak / LRA. The same pass
is the true-peak guard's first reading (renderer: true_peak.guard(measured=)),
so a render measures its sound once. ebur128 replaced loudnorm here on 16 Nov
2026 (B4): loudnorm resamples to 192 kHz for its peak, 99.9 s against 29.5 s on
a 59-minute preview, the same BS.1770 numbers (I -18.0 LUFS, TP -2.6 dBTP on
p5857 v16). Old loudnorm text still parses. Failure returns None — a render
never fails over its own review.
"""

import json
import math
import re
import subprocess

# The social/streaming loudness target the renderer itself masters to (by
# default on 9:16/4:5/1:1, on request elsewhere: renderer loudnorm
# I=-14:TP=-2.0 plus a hard ceiling). QC judges against the same numbers so
# the check and the fix can never disagree.
TARGET_I = -14.0
TARGET_TP = -2.0
# The never-exceed ceiling on a delivered file (true_peak.CEILING_DBTP; kept
# literal so this module stays import-light), and the reading over it that
# is a finding — 0.1 dB of slack for loudnorm against ebur128 measurement.
TP_CEILING_DBTP = -1.0
TP_FINDING_DBTP = TP_CEILING_DBTP + 0.1

# Louder/quieter than this from target = worth a finding. ±4 LU is far past
# taste differences — it is "phone speakers at max still quiet" territory.
LOUDNESS_SLACK_LU = 4.0

# Internal silence long enough to read as dead air, and the head/tail slack
# where silence is normal (fades, a breath before the first word).
DEAD_AIR_MIN_S = 1.5
EDGE_SLACK_S = 1.0

_SIL_START = re.compile(r"silence_start:\s*([0-9.]+)")
_SIL_END = re.compile(r"silence_end:\s*([0-9.]+)")


def _run_ffmpeg(path, timeout=None):
    """stderr of the single analysis pass, or None. The timeout grows with the file (a 59-minute
    preview on the box's 2 vCPU must not run out of a fixed 180 s)."""
    if timeout is None:
        timeout = 180.0
        try:
            import media
            timeout = max(180.0, 0.25 * float(media.duration_of(path) or 0))
        except Exception:  # noqa: BLE001
            pass
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", path,
           "-map", "0:a:0", "-af",
           "silencedetect=n=-50dB:d=1.0,ebur128=peak=true:framelog=quiet",
           "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception:
        return None
    return (proc.stderr or b"").decode("utf-8", "replace")


def analysis(path):
    """The one analysis pass (stderr) for measure(analysis=) and true_peak_of(); None on failure."""
    return _run_ffmpeg(path)


_EBU_I = re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[0-9.]+|-inf)\s*LUFS")
_EBU_LRA = re.compile(r"Loudness range:\s*\n\s*LRA:\s*(-?[0-9.]+|-inf)\s*LU")
_EBU_TP = re.compile(r"True peak:\s*\n\s*Peak:\s*(-?[0-9.]+|-inf)\s*dBFS")
# ebur128 floors a silent programme's integrated loudness at its absolute gate.
_EBU_SILENT_LUFS = -70.0


def _ebur128(stderr_text):
    """loudnorm-shaped {"input_i", "input_tp", "input_lra"} from ebur128's summary, or None."""
    text = stderr_text or ""
    if "Summary:" not in text:
        return None
    text = text[text.rindex("Summary:"):]
    i, lra, tp = _EBU_I.search(text), _EBU_LRA.search(text), _EBU_TP.search(text)
    if not i:
        return None
    value = i.group(1)
    if value != "-inf" and float(value) <= _EBU_SILENT_LUFS:
        value = "-inf"
    return {"input_i": value, "input_tp": tp.group(1) if tp else None,
            "input_lra": lra.group(1) if lra else None}


def true_peak_of(stderr_text):
    """The pass's true peak in dBTP (float), or None when unmeasured or silent."""
    loud, _sil = _parse(stderr_text or "")
    try:
        tp = float((loud or {}).get("input_tp"))
    except (TypeError, ValueError):
        return None
    return tp if math.isfinite(tp) else None


def _parse(stderr_text):
    """(loudnorm dict or None, [(silence_start, silence_end)])."""
    loud = None
    # loudnorm prints its JSON as the last {...} block on stderr.
    blocks = re.findall(r"\{[^{}]+\}", stderr_text)
    for b in reversed(blocks):
        if "input_i" in b:
            try:
                loud = json.loads(b)
                break
            except Exception:
                pass
    if loud is None:
        loud = _ebur128(stderr_text)
    silences, start = [], None
    for line in stderr_text.splitlines():
        m = _SIL_START.search(line)
        if m:
            start = float(m.group(1))
            continue
        m = _SIL_END.search(line)
        if m and start is not None:
            silences.append((start, float(m.group(1))))
            start = None
    return loud, silences


def measure(path, duration_s=None, master=None, silent_by_design=False, analysis=None):
    """The QC record for one rendered file, or None when analysis failed.

    {"i": integrated LUFS, "tp": true peak dBTP, "lra": loudness range,
     "silences": [[s, e], ...] internal dead-air spans,
     "findings": [plain-language strings, worst first]}
    A file with no audio stream returns findings saying exactly that.

    `master` is what the render applied (schemas.master_loudness, or the
    EDL's explicit 'natural'): a loudness finding must not prescribe
    set_master_loudness for a mix that is already mastered, or quietly
    overrule a user who asked for the natural level.

    `silent_by_design`: nothing in this program carries sound (a source with
    no audio track, or a website capture, and no music, effects or voice-over
    authored). A silent mix is then the faithful result, not a fault: the
    SILENT finding would push the editor to add music nobody requested and
    to report a finished edit as unfinished. The measurement itself is kept.
    """
    err = analysis if analysis is not None else _run_ffmpeg(path)
    if err is None:
        return None
    if "Stream map '0:a:0' matches no streams" in err \
            or "does not contain any stream" in err:
        return {"i": None, "tp": None, "lra": None, "silences": [],
                "findings": ["the program has NO audio track at all — "
                             "if that is not deliberate, the sound was "
                             "lost somewhere and the user will notice "
                             "before you do"]}
    loud, silences = _parse(err)
    findings = []
    i = tp = lra = None
    if loud:
        try:
            i = float(loud.get("input_i"))
            tp = float(loud.get("input_tp"))
            lra = float(loud.get("input_lra"))
        except (TypeError, ValueError):
            i = tp = lra = None
        # ffmpeg reports a perfectly silent program as ``-inf``. Python's
        # JSON encoder accepts that extension, but PostgreSQL JSON correctly
        # rejects it; the completed render then gets retried even though its
        # bytes are already valid. Preserve the useful silence verdict with a
        # finite sentinel and omit the measurements that have no finite
        # meaning. The terminal DB boundary also sanitizes defensively, but
        # keeping this record finite makes the agent's audio review truthful.
        if i is not None and not math.isfinite(i):
            i = -100.0 if i < 0 else None
        if tp is not None and not math.isfinite(tp):
            tp = None
        if lra is not None and not math.isfinite(lra):
            lra = None
    if i is not None and i < -70.0 and silent_by_design:
        pass
    elif i is not None and i < -70.0:
        findings.append("the mix is essentially SILENT (integrated "
                        f"{i:.1f} LUFS) — every audio layer is muted or "
                        "missing")
    elif i is not None:
        off = (i < TARGET_I - LOUDNESS_SLACK_LU
               or i > TARGET_I + LOUDNESS_SLACK_LU)
        if off and master == "social":
            findings.append(
                f"the mix measures {i:.1f} LUFS even though it is mastered "
                f"to {TARGET_I:.0f} — most of the program is silence or a "
                "layer is muted; check the volume automation and the bed")
        elif off and master == "natural":
            findings.append(
                f"the mix is {i:.1f} LUFS against the {TARGET_I:.0f} social "
                "target, at its natural level by request — only "
                "set_master_loudness(enabled=true) if the user wants it "
                "mastered after all")
        elif i < TARGET_I - LOUDNESS_SLACK_LU:
            findings.append(
                f"the whole mix is quiet: {i:.1f} LUFS against the "
                f"{TARGET_I:.0f} social target — set_master_loudness "
                "fixes it in one call")
        elif i > TARGET_I + LOUDNESS_SLACK_LU:
            findings.append(
                f"the mix is hot: {i:.1f} LUFS against the "
                f"{TARGET_I:.0f} social target — platforms will turn it "
                "down and squash it; set_master_loudness fixes it")
        if tp is not None and tp > TP_FINDING_DBTP:
            # The renderer's own guard (true_peak.guard) holds every
            # delivered file at the ceiling, so this means the guard could
            # not hold it — never advice to call set_master_loudness on a
            # mix it already masters (project 2592: the editor re-ran it
            # four times against a master that was on).
            if master == "social":
                fix = ("the render's peak guard could not hold the "
                       f"{TP_CEILING_DBTP:.0f} dBTP ceiling — mastering is "
                       "already on, so re-render (render_preview) and "
                       "report it if it persists")
            else:
                fix = ("the render's peak guard could not hold the "
                       f"{TP_CEILING_DBTP:.0f} dBTP ceiling — "
                       "set_master_loudness masters the mix to "
                       f"{TARGET_I:.0f} LUFS under a {TARGET_TP:.0f} dBTP "
                       "target")
            findings.append(
                f"true peak {tp:.1f} dBTP over the {TP_CEILING_DBTP:.0f} "
                "dBTP delivery ceiling: upload transcodes will distort the "
                f"loud moments; {fix}")
    dead = []
    dur = float(duration_s or 0.0)
    for s, e in silences:
        if e - s < DEAD_AIR_MIN_S:
            continue
        if s <= EDGE_SLACK_S:
            continue
        if dur and e >= dur - EDGE_SLACK_S:
            continue
        dead.append([round(s, 2), round(e, 2)])
    for s, e in dead[:3]:
        findings.append(silence_finding(s, e))
    return {"i": i, "tp": tp, "lra": lra, "silences": dead,
            "findings": findings}


def silence_finding(start, end):
    """Display text for a structured measured pause; shared with verification."""
    return (f"dead air: {start:.1f}-{end:.1f}s is silent for {end - start:.1f}s — "
            "tighten the cut, or let music/room tone cover it if the "
            "pause is deliberate")


def listen_windows(verify_times, duration, max_windows=2, halo_s=2.5,
                   max_len_s=8.0):
    """The spans worth LISTENING to after a render: a halo around each
    changed moment (the same verify_times the proof frames use), merged and
    clamped. When there are more candidates than the audio model can accept,
    spread them across the *whole finished mix* instead of taking the first
    N — the old behavior could hear three early SFX and miss a broken second
    half completely. Returns [(t0, t1)]."""
    dur = max(0.0, float(duration or 0.0))
    max_windows = max(0, int(max_windows or 0))
    if dur <= 0.2 or max_windows == 0:
        return []
    times = sorted(float(t) for t in (verify_times or [])
                   if 0.0 <= float(t) <= dur)
    if not times:
        return [(0.0, min(6.0, dur))]
    wins = []
    for t in times:
        s, e = max(0.0, t - halo_s), min(dur, t + halo_s)
        if wins and s <= wins[-1][1] + 0.5:
            wins[-1] = (wins[-1][0], e)
        else:
            wins.append((s, e))
    if len(wins) > max_windows:
        indexes = sorted({round(i * (len(wins) - 1) / (max_windows - 1))
                          for i in range(max_windows)}) \
            if max_windows > 1 else [len(wins) // 2]
        wins = [wins[i] for i in indexes]
    out = []
    for s, e in wins:
        out.append((round(s, 2), round(min(e, s + max_len_s), 2)))
    return out


def _mono(path, seconds, offset=0.0, loop=False, sample_rate=8000):
    import numpy as np
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    if offset:
        cmd += ["-ss", str(offset)]
    cmd += ["-i", path, "-vn", "-t", str(seconds), "-map", "0:a:0", "-ac", "1",
            "-ar", str(sample_rate), "-f", "f32le", "pipe:1"]
    data = subprocess.run(cmd, capture_output=True, check=True, timeout=max(45, seconds)).stdout
    return np.frombuffer(data, dtype="<f4")


def matched_layer(mix, source, start, duration, rate=8000):
    """Fit a delayed copy of the named stem against the delivered PCM, per half second.
    Report recovered energy against the residual programme; uncorrelated windows
    are below the detection floor, even if they contain unrelated loud sound."""
    import numpy as np
    origin = round(start * rate)
    count = min(round(duration * rate), max(0, len(mix) - origin))
    block, lag = rate // 2, round(.045 * rate)
    hit_samples = 0
    recovered = residual = 0.
    for off in range(0, min(len(source), count), block):
        n = min(block, count - off, len(source) - off)
        if n < 80:
            continue
        x = source[off:off+n].astype("float64")
        x -= x.mean()
        xx = float(x @ x)
        if xx < 1e-10:
            continue
        lo = max(0, origin + off - lag)
        y = mix[lo:min(len(mix), origin+off+n+lag)].astype("float64")
        if len(y) < n:
            continue
        size = 1 << (len(y) + n - 2).bit_length()
        cross = np.fft.irfft(np.fft.rfft(y, size) * np.fft.rfft(x[::-1], size), size)[n-1:len(y)]
        k = int(np.argmax(np.abs(cross)))
        aligned = y[k:k+n] - y[k:k+n].mean()
        yy = float(aligned @ aligned)
        power = min(yy, cross[k]**2 / xx)
        # Multiple-lag noise significance plus a relative masking threshold.
        detected = power > yy * max(16/n, .00397)
        residual += max(0., yy - power) if detected else yy
        if detected:
            hit_samples += n
            recovered += power
    return {"audible_pct": round(100 * hit_samples / count, 1) if count else None,
            "relative_db": round(10*math.log10(recovered/max(residual, 1e-12)), 1) if recovered else None,
            "span_s": round(count/rate, 3)}


def describe_layers(edl, measurements):
    """Join measured stems to their actual recording and the gain control that placed them."""
    from schemas import is_ambience_bed
    items = {(lane, item.get("id")): item for lane in ("music", "sfx")
             for item in edl.get(lane) or [] if isinstance(item, dict)}
    described = []
    for row in measurements or []:
        lane = row.get("lane") or row.get("kind")
        item = items.get((lane, row.get("id"))) or {}
        row = dict(row, lane=lane, kind="recorded ambience" if lane == "music" and is_ambience_bed(item) else lane)
        if item:
            row.update(purpose=item.get("purpose"), storage_key=item.get("storage_key"), gain_db=item.get("gain_db"))
            if row.get("relative_db") is not None and row["kind"] == "music" and item.get("gain_db") is not None:
                # Fixed programme, linear gain: a dB of stem gain changes its
                # level against the residual programme by the same amount.
                row["gain_db_for_bed_10_db_under_programme"] = round(max(-60, min(12,
                    item["gain_db"] - 10 - row["relative_db"])), 1)
        described.append(row)
    return described


def layer_levels(path, edl, duration, resolve):
    """Measure music and SFX on their output clock using their actual source files."""
    rows = []
    items = [(kind, it) for kind in ("music", "sfx") for it in edl.get(kind) or []]
    if not items:
        return rows
    mix = _mono(path, duration)
    for kind, item in items:
        start = float(item.get("start") if kind == "music" else item.get("at"))
        end = min(duration, float(item["end"]) if kind == "music" else
                  start + float(item.get("dur_s") or duration))
        if end <= start:
            continue
        row = {"id": item.get("id"), "kind": kind, "start": start}
        try:
            reference = _mono(resolve(item["storage_key"]), end-start,
                              float(item.get("offset_s") or 0), bool(item.get("loop")))
            span = end-start if kind == "music" else min(end-start, len(reference)/8000)
            row.update(matched_layer(mix, reference, start, span))
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            row["measurement_error"] = type(exc).__name__
        rows.append(row)
    return describe_layers(edl, rows)


def summary_line(qc):
    """One compact measurement line for the render note, or ''."""
    if not qc or qc.get("i") is None:
        return ""
    tp = qc.get("tp")
    return (f" Mix measured: {qc['i']:.1f} LUFS integrated"
            + (f", true peak {tp:.1f} dBTP" if tp is not None else "")
            + "." + "".join(
                f" {r.get('id')}: audible {r['audible_pct']}% of span"
                + (f", {r['relative_db']:+g} dB against the programme." if r.get("relative_db") is not None else ".")
                for r in qc.get("layers") or [] if r.get("audible_pct") is not None))

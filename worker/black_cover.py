"""Black source picture inside the cut is covered or trimmed before a render.

EDIT-CORE gate W4 (p5590): a short restored the upload's last 2.9 s, whose
picture is black while the speaker still talks ("my flaps are rather large").
The render check named the BLACK TAIL, the editor kept it, and the delivered
short ended on 2.8 s of black under speech and captions.

Measured on the picture, never on words: the source proxy is read at a few
frames a second, a frame with under 2% lit pixels is black (render_qc's
rule), and runs of black at least MIN_BLACK_S long that the cut keeps are
repaired at the point every render passes through (render_preview):

- under speech or other sound the source carries, the picture holds the last
  lit source frame before the black (a still overlay over the black window,
  so the speech, captions, music and timing run on unchanged);
- with no words and silent source sound, the black stretch is cut out.

The repair writes ordinary EDL versions through the ordinary tools and
returns one sentence saying what it did. Never raises (a lost job lease is
re-raised)."""
import hashlib
import json
import os
import re
import subprocess

LIT_LUMA = 26            # render_qc.STALL_LIT: a pixel brighter than this is lit
BLACK_SHARE = 0.02       # render_qc.STALL_BLACK_SHARE: a frame under this lit share is black
HOLD_LIT_SHARE = 0.25    # a frame held over the black shows picture over at least this share
HOLD_REACH_S = 3.0       # ...looked for this far before the black (a fade dims the last frames)
MIN_BLACK_S = 0.75       # shorter is a dip or a fade between shots, left as it is
SAMPLE_FPS = 4.0
KEYFRAMES_ONLY_S = 600.0  # a longer source is read at its keyframes (the proxy: one a second)
SILENT_SHARE = 0.8       # source sound under a black run this much inside measured silence is silent
COVERED_SHARE = 0.9      # a black window already this much under a full-frame picture is covered
W, H = 64, 36


def measure(path, duration=None):
    """[(t, lit_share)] of the video at ``path``, in source seconds, or [] when it can't be read."""
    sparse = bool(duration and float(duration) >= KEYFRAMES_ONLY_S)
    vf = (f"scale={W}:{H},format=gray,showinfo" if sparse
          else f"fps={SAMPLE_FPS:g},scale={W}:{H},format=gray,showinfo")
    cmd = (["ffmpeg", "-v", "info", "-nostdin"] + (["-skip_frame", "nokey"] if sparse else [])
           + ["-i", path, "-an", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "gray", "-"])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception:  # noqa: BLE001 - nothing measured, nothing repaired
        return []
    raw, log = proc.stdout, proc.stderr.decode("utf-8", "replace")
    times = [float(m) for m in re.findall(r"\bpts_time:\s*([-0-9.]+)", log)]
    size = W * H
    n = min(len(raw) // size, len(times))
    if n < 2:
        return []
    import numpy as np
    frames = np.frombuffer(raw[:n * size], np.uint8).reshape(n, size)
    lit = (frames > LIT_LUMA).mean(axis=1)
    return [(round(times[i], 3), float(lit[i])) for i in range(n)]


def black_runs(samples, duration, min_s=MIN_BLACK_S):
    """[{"start", "end", "hold"}] in source seconds: each run of black samples at least ``min_s`` long,
    its edges half-way to the neighbouring lit samples (the source's own end when it runs out), and
    ``hold`` the source second of the frame to hold over it (the last well-lit sample shortly before
    it, else the nearest lit one; None when the whole source is black)."""
    samples = sorted(samples)
    duration = float(duration or (samples[-1][0] if samples else 0.0))
    runs, i = [], 0
    while i < len(samples):
        if samples[i][1] >= BLACK_SHARE:
            i += 1
            continue
        j = i
        while j + 1 < len(samples) and samples[j + 1][1] < BLACK_SHARE:
            j += 1
        before = samples[i - 1] if i > 0 else None
        after = samples[j + 1] if j + 1 < len(samples) else None
        start = (before[0] + samples[i][0]) / 2.0 if before else 0.0
        end = (samples[j][0] + after[0]) / 2.0 if after else duration
        if end - start >= min_s:
            lit_before = [s for s in samples[:i] if s[1] >= BLACK_SHARE]
            bright = [s for s in lit_before if s[1] >= HOLD_LIT_SHARE and s[0] >= start - HOLD_REACH_S]
            hold = (bright[-1][0] if bright else lit_before[-1][0] if lit_before
                    else next((s[0] for s in samples[j + 1:] if s[1] >= BLACK_SHARE), None))
            runs.append({"start": round(start, 3), "end": round(end, 3), "hold": hold})
        i = j + 1
    return runs


def _overlap(spans, a, b):
    total = 0.0
    for s, e in spans:
        total += max(0.0, min(b, e) - max(a, s))
    return total


def _covered_spans(edl):
    """Program windows a full-frame picture already covers (cover overlays and cutaways)."""
    spans = []
    for o in edl.get("overlays") or []:
        if isinstance(o, dict) and o.get("fit") in ("cover", "picture") and o.get("start") is not None:
            a = float(o["start"])
            spans.append((a, a + float(o.get("duration_s") or 0.0)))
    for it in edl.get("fx") or []:
        if (isinstance(it, dict) and it.get("type") == "broll" and it.get("fit") == "cover"
                and it.get("start") is not None and it.get("end") is not None):
            spans.append((float(it["start"]), float(it["end"])))
    return spans


def plan(edl, runs, words=(), silences=()):
    """What to do with the black the cut keeps: [{"do": "hold"|"trim", "src": [a, b], "out": [[o0, o1]],
    "hold": t, "words": n}]. Pure set arithmetic on the measured runs, the transcript's word times and
    the measured silences."""
    from timeline import Timeline
    keep = [list(k) for k in edl.get("keep") or []]
    if not keep or not runs:
        return []
    tl = Timeline(keep, edl.get("inserts") or [], edl.get("speed") or [])
    covered = _covered_spans(edl)
    quiet = [(float(s[0]), float(s[1])) for s in silences or []]
    acts = []
    for run in runs:
        for s, e in tl.segs:
            lo, hi = max(run["start"], s), min(run["end"], e)
            if hi - lo < MIN_BLACK_S:
                continue
            out = [list(map(lambda v: round(v, 3), p)) for p in tl.span_to_out(lo, hi)]
            shown = sum(b - a for a, b in out)
            if shown <= 0 or _overlap(covered, *(out[0][0], out[-1][1])) >= COVERED_SHARE * shown:
                continue
            said = [w for w in words or [] if float(w.get("t1", w.get("end", 0))) > lo
                    and float(w.get("t0", w.get("start", 0))) < hi]
            silent = not said and _overlap(quiet, lo, hi) >= SILENT_SHARE * (hi - lo)
            if silent:
                acts.append({"do": "trim", "src": [round(lo, 3), round(hi, 3)], "out": out, "words": 0})
            elif run.get("hold") is not None:
                acts.append({"do": "hold", "src": [round(lo, 3), round(hi, 3)], "out": out,
                             "hold": run["hold"], "words": len(said)})
    return acts


def crop_for_frame(edl, video):
    """The source rectangle the film's crop frame shows, so a held frame sits where the picture was;
    None for an uncropped frame or an unknown source shape."""
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    ratio = str(frame.get("ratio") or "source")
    sw, sh = float((video or {}).get("width") or 0), float((video or {}).get("height") or 0)
    if frame.get("mode", "crop") != "crop" or ratio == "source" or ":" not in ratio or sw <= 0 or sh <= 0 \
            or edl.get("source_rotation") or (video or {}).get("display_rotation"):
        return None
    try:
        rw, rh = (float(x) for x in ratio.split(":")[:2])
    except ValueError:
        return None
    want, have = rw / rh, sw / sh
    cw, ch = min(1.0, want / have), min(1.0, have / want)
    if cw < 0.04 or ch < 0.04 or (cw > 0.999 and ch > 0.999):
        return None
    fx = float(frame.get("focus_x") if frame.get("focus_x") is not None else 0.5)
    fy = float(frame.get("focus_y") if frame.get("focus_y") is not None else 0.5)
    left = min(max(fx - cw / 2.0, 0.0), 1.0 - cw)
    top = min(max(fy - ch / 2.0, 0.0), 1.0 - ch)
    return [round(left, 4), round(top, 4), round(left + cw, 4), round(top + ch, 4)]


def _runs_for(ctx):
    """The source's measured black runs, read once per source file (memory, then the work folder)."""
    path = ctx.proxy_path()
    cache = getattr(ctx, "_black_runs", None)
    if cache is None:
        cache = {}
        try:
            ctx._black_runs = cache
        except Exception:  # noqa: BLE001
            pass
    if path in cache:
        return cache[path]
    st = os.stat(path)
    token = hashlib.sha256(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]
    stored = os.path.join(ctx.workdir, f"black_runs_{token}.json") if getattr(ctx, "workdir", None) else None
    if stored and os.path.isfile(stored):
        with open(stored) as fh:
            runs = json.load(fh)
    else:
        duration = float(getattr(ctx, "duration", 0) or 0)
        runs = black_runs(measure(path, duration), duration)
        if stored:
            with open(stored, "w") as fh:
                json.dump(runs, fh)
    cache[path] = runs
    return runs


def repair(ctx):
    """Cover or trim the black source picture the current cut keeps. Returns what it did ("" when
    nothing), for the render's result."""
    import agent_tools
    import db as dbx
    try:
        if not getattr(ctx, "has_main_video", False):
            return ""
        runs = _runs_for(ctx)
        if not runs:
            return ""
        index = getattr(ctx, "index", None) or {}
        words, silences = index.get("words") or [], index.get("silences") or []
        done = []
        for act in sorted((a for a in plan(ctx.latest_edl()["json"], runs, words, silences)
                           if a["do"] == "trim"), key=lambda a: -a["src"][0]):
            res = str(agent_tools.cut_range(ctx, act["src"][0], act["src"][1], snap_to_words=False))
            if res.startswith("EDL v"):
                done.append(f"cut {act['src'][1] - act['src'][0]:.1f} s of silent black source picture "
                            f"({act['src'][0]:.2f}-{act['src'][1]:.2f} s)")
        edl = ctx.latest_edl()["json"]
        crop = crop_for_frame(edl, index.get("video") or {})
        for act in plan(edl, runs, words, silences):
            if act["do"] != "hold":
                continue
            key, err = agent_tools._freeze_frame_asset(ctx, act["hold"])
            if err:
                print(f"[black_cover] no frame to hold at {act['hold']}: {err[:120]}", flush=True)
                continue
            for o0, o1 in act["out"]:
                res = str(agent_tools.add_overlay(ctx, key, o0, duration_s=round(o1 - o0, 3), x=0.5, y=0.5,
                                                  scale=1.0, fit="cover", source_crop=crop))
                if res.startswith("EDL v"):
                    done.append(f"held the source frame at {act['hold']:.2f} s over {o0:.2f}-{o1:.2f} s, where "
                                f"the source picture is black under {act['words']} spoken word(s) and its sound")
                else:
                    print(f"[black_cover] hold at {o0:.2f}-{o1:.2f}s not placed: {res[:160]}", flush=True)
        if not done:
            return ""
        print("[black_cover] " + "; ".join(done), flush=True)
        return ("BLACK PICTURE REPAIRED before this render: " + "; ".join(done)
                + ". Say it in the reply if it matters to the customer.\n")
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - the render goes on with the cut as it is
        print(f"[black_cover] not measured: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return ""

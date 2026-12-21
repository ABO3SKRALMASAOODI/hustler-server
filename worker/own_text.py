"""The upload's own titles keep the screen (#904, p6881, 20 Dec 2026).

p6881: the upload was a finished Arabic edit with outlined titles burned in. The
first cut drew its running captions on top of them: at 33.7 s and 47.6-49.4 s the
lines collided and the last one could not be read. The caption track only stood
down when the upload's text was a complete caption track (source_typography) or
caption-like lines in half the speech (score.taste.upload_captions); titles that
come and go, in the middle of the frame, passed both.

Here the type is read on the frames the film actually shows: the program is
sampled every SAMPLE_S, each sample's source frame is taken from the proxy and the
text-line detector the index uses (spatial.analyze_frame: MSER line boxes, any
script) keeps only frames that hold any type at all. Geometry cannot tell a title
from a shop sign (the golden teaser p5873 "holds text" in 67 of 71 samples), so
one model call reads those frames and names the ones whose type was ADDED in
editing (titles, captions, labels), not filmed (signs, screens, products) and not
a small corner logo or a game's interface. Where the upload's own type is on
screen, the film's captions stand down (caption_mutes on the program clock) and
the upload's text speaks for those seconds; everywhere else the captions run.
No model, no answer: the captions stay as they were.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from concurrent import futures

PAD_S = 0.5               # captions leave the upload's type this long before and after it


def _covered(edl):
    out = []
    for it in edl.get("fx") or []:
        if isinstance(it, dict) and it.get("type") == "broll" and it.get("start") is not None:
            out.append((float(it["start"]), float(it["end"])))
    for o in edl.get("overlays") or []:
        if isinstance(o, dict) and o.get("fit") == "cover" and o.get("start") is not None:
            a = float(o["start"])
            out.append((a, a + float(o.get("duration_s") or 0.0)))
    return out


SYSTEM = (
    "You see numbered frames of a video, in time order. For each, decide whether it shows text that "
    "was ADDED ON TOP of the picture in editing: a title, a caption, a subtitle, a label or animated "
    "type, in any language. Text that is part of the filmed scene does not count (a shop sign, a "
    "screen, a product, a poster, clothing), nor a small logo or watermark in a corner, nor a game's "
    "or an app's interface. Answer JSON only: {\"added\": [<frame numbers with added text>]}.")
SHEET_S = 1.0              # one frame a second is read by the model


def measure(ctx, edl):
    """[(program t, jpeg bytes, has text lines)] on the frames this edit shows of the upload."""
    import schemas
    import spatial
    from timeline import Timeline
    prog = float(schemas.program_duration(edl))
    tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed") or [])
    cover = _covered(edl)
    src = ctx.proxy_path()
    jobs = []
    t = 0.25
    while t < prog - 0.05:
        if not any(a <= t < b for a, b in cover):
            s = tl.out_to_src(t)
            if s is not None:
                jobs.append((round(t, 2), float(s)))
        t += SHEET_S
    work = tempfile.mkdtemp(prefix="own-text-", dir=getattr(ctx, "workdir", None))

    def one(job):
        pt, st = job
        path = os.path.join(work, f"{pt:.2f}.jpg")
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{st:.3f}", "-i", src,
                        "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5", "-y", path],
                       capture_output=True, timeout=60)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            data = fh.read()
        return pt, data, bool(spatial.analyze_frame(path).get("text"))
    try:
        with futures.ThreadPoolExecutor(4) as ex:
            return [r for r in ex.map(one, jobs) if r], prog
    finally:
        shutil.rmtree(work, ignore_errors=True)


def read_added(ctx, frames, spend=None):
    """The program times whose frame carries type added in editing (one model call)."""
    import base64
    import json
    import claude_lane
    import edit_rung
    import first_cut_models
    import llm
    cand = [f for f in frames if f[2]][:90]
    if not cand:
        return []
    model = edit_rung.fallback_model()
    if not (claude_lane.is_claude_model(model) and first_cut_models.available(model)):
        return None
    parts = []
    for n, (t, data, _txt) in enumerate(cand, 1):
        parts.append({"type": "text", "text": f"Frame {n} ({t:.1f} s)"})
        parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                  "data": base64.b64encode(data).decode()}})
    resp = claude_lane.create(model, [{"role": "system", "content": SYSTEM},
                                      {"role": "user", "content": parts}],
                              max_tokens=1500, effort="low")
    text = resp.choices[0].message.content or ""
    if spend is not None:
        spend["usd"] = spend.get("usd", 0.0) + float(getattr(resp.usage, "provider_cost_usd", 0) or 0)
    llm.record("first_cut_own_text", {"model": model, "frames": len(cand)}, {"content": text}, resp.usage)
    try:
        v = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except (ValueError, TypeError):
        return None
    nums = {n for n in v.get("added") or [] if type(n) is int and 1 <= n <= len(cand)}
    return [cand[n - 1][0] for n in sorted(nums)]


def spans_of(times, prog, step=SHEET_S):
    """Program spans [[a, b]] around the frames read as carrying added type."""
    out = []
    for t in sorted(times):
        a, b = max(0.0, t - step / 2 - PAD_S), min(prog, t + step / 2 + PAD_S)
        if out and a <= out[-1][1] + 1e-6:
            out[-1][1] = round(max(out[-1][1], b), 2)
        else:
            out.append([round(a, 2), round(b, 2)])
    return out


def stand_down(ctx, steps, started, run, spend=None):
    """Mute the film's captions where the upload's own type is on screen.
    Returns the muted program spans (empty when nothing collides)."""
    try:
        edl = ctx.latest_edl()["json"]
    except Exception:  # noqa: BLE001
        return []
    if not edl.get("captions"):
        return []
    try:
        frames, prog = measure(ctx, edl)
        times = read_added(ctx, frames, spend)
    except Exception as exc:  # noqa: BLE001 - the captions stay as they are, said in the steps
        steps.append({"tool": "own_text", "ok": False, "note": f"{type(exc).__name__}: {str(exc)[:140]}"})
        return []
    if times is None:
        steps.append({"tool": "own_text", "ok": False, "note": "no reader for the upload's type"})
        return []
    spans = spans_of(times, prog)
    print(f"[first_cut] the upload's own type: {len(frames)} frames, "
          f"{sum(1 for f in frames if f[2])} with lines, {len(times)} with added type; spans {spans[:8]}",
          flush=True)
    if not spans:
        return []
    have = [list(x) for x in (edl.get("caption_mutes") or [])]
    res = run(ctx, steps, "set_caption_mutes", {"spans": have + spans}, started)
    return spans if str(res).startswith("EDL v") else []

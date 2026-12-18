"""Department ``picture``: camera shake and meme inserts, each under the name
a customer's words point to.

``stabilize_video``: p6311 asked to "remove the camera shake". Stabilizing
existed only as one kind of add_stylize, a name nothing about shake points
to, so the agent never loaded it and the ask ended "cannot tell, no step".
This tool measures the camera's frame-to-frame motion on the footage, writes
the whole-video stabilize pass (renderer.stabilize_filter, the very chain the
render runs) and reports the jitter before and after that chain, measured on
the same frames.

``find_meme``: #935 "put memes in it" was skipped: no tool's name said meme,
and find_footage's own guidance steers away from meme frames and reaction
clips. This searches short meme / reaction clips (YouTube, the same search and
fetch path as find_footage) and shows their thumbnails, so the agent picks one
by looking and drops it on the punchline as a short insert.
"""

import subprocess

import numpy as np

DEPARTMENT = "picture"

PROBE_S = 4.0
PROBE_SIZE = 256
PROBE_WINDOWS = 4


def _footage(ctx):
    try:
        return ctx.proxy_path()
    except Exception:  # noqa: BLE001 - the original is the same picture
        import agent_tools
        return agent_tools._original_local(ctx)


def _frames(path, start, dur, vf=None, size=PROBE_SIZE, pre=""):
    """Grey probe frames of ``dur`` s from ``start``, through ``vf`` first.
    ``pre`` (steady_source.rate_vf) brings a faster clip to the 60 fps the
    proxy and the steadied copy have, before anything measures it."""
    chain = pre + (vf + "," if vf else "") + \
        f"scale={size}:{size},format=gray"
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t",
         f"{dur:.3f}", "-i", path, "-vf", chain, "-an", "-f", "rawvideo",
         "-"], capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode(errors="replace")[-240:])
    n = len(r.stdout) // (size * size)
    return np.frombuffer(r.stdout[:n * size * size], np.uint8).reshape(
        n, size, size).astype(np.float32)


def _subpixel(c, i, n):
    """Parabolic refinement of a correlation peak along one axis."""
    a, b, d = c[(i - 1) % n], c[i], c[(i + 1) % n]
    den = a - 2 * b + d
    return 0.0 if abs(den) < 1e-12 else 0.5 * (a - d) / den


MOVING_PX = 2.0         # 1080p px: a step that moved more than this


def jitter(frames, sx=1.0, sy=1.0, fps=None):
    """Mean global frame-to-frame shift and the share of steps that moved
    more than MOVING_PX (phase correlation, sub-pixel). The probe squashes
    the frame to a square, so a horizontal step is scaled by ``sx`` and a
    vertical one by ``sy`` (pixels of the measured frame per probe pixel,
    each axis on its own).

    ``shake_px`` is the part of each step that is SHAKE: the step minus the
    camera's intended motion around it (the steps' mean over a fifth of a
    second). A steady pan or a walk's glide moves every frame by about the
    same amount and reads 0 shake; a wobble reads in full. Stabilizing
    removes shake and keeps intended motion, so this is the number it is
    judged by."""
    if len(frames) < 3:
        return None
    size = frames.shape[1]
    win = np.outer(np.hanning(size), np.hanning(size)).astype(np.float32)
    shifts = []
    steps = []
    prev = np.fft.fft2((frames[0] - frames[0].mean()) * win)
    for f in frames[1:]:
        cur = np.fft.fft2((f - f.mean()) * win)
        r = prev * np.conj(cur)
        r /= np.abs(r) + 1e-9
        c = np.fft.ifft2(r).real
        y, x = np.unravel_index(int(np.argmax(c)), c.shape)
        dy = y + _subpixel(c[:, x], y, size)
        dx = x + _subpixel(c[y, :], x, size)
        if dy > size / 2:
            dy -= size
        if dx > size / 2:
            dx -= size
        shifts.append(float(np.hypot(dx * sx, dy * sy)))
        steps.append((dx * sx, dy * sy))
        prev = cur
    s = np.array(shifts)
    st = np.array(steps)
    k = max(3, int(round((fps or 25.0) / 5.0)) | 1)
    if len(st) >= k:
        ker = np.ones(k) / k
        pad = k // 2
        trend = np.stack([np.convolve(np.pad(st[:, i], pad, mode="edge"),
                                      ker, mode="valid") for i in (0, 1)],
                         axis=1)
        shake = float(np.hypot(*(st - trend).T).mean())
    else:
        shake = float(s.mean())
    return {"mean_px": round(float(s.mean()), 3),
            "shake_px": round(shake, 3),
            "moving_share": round(float((s > MOVING_PX).mean()), 3)}


def _scale(ctx, path):
    """(sx, sy): 1080p pixels per probe pixel along each axis. The footage
    is measured at 1080p scale on its SHORT side, so a 16:9 frame is 1920
    wide and a 9:16 one 1920 tall, and a step along the long axis counts
    in full."""
    v = ((getattr(ctx, "index", None) or {}).get("video") or {})
    w, h = v.get("width"), v.get("height")
    if not (w and h):
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height", "-of", "csv=p=0",
                 path], capture_output=True, text=True, timeout=30)
            w, h = (int(x) for x in r.stdout.strip().split(",")[:2])
        except Exception:  # noqa: BLE001 - measured as a square frame
            w = h = 1080
    w, h = float(w), float(h)
    k = 1080.0 / max(1.0, min(w, h))
    return w * k / PROBE_SIZE, h * k / PROBE_SIZE


def probe_starts(dur, span=PROBE_S, most=PROBE_WINDOWS):
    """Where the probe windows start: spread over the whole footage, its
    head and tail included (a clip handheld at its ends and steady in the
    middle reads its shake)."""
    if dur <= span * 1.5:
        return [round(max(0.0, dur / 2.0 - span / 2.0), 3)]
    n = int(min(most, max(2, dur // span)))
    return [round((dur - span) * i / (n - 1), 3) for i in range(n)]


def measure(path, start, dur, intensity, sx=1.0, sy=1.0):
    before = jitter(_frames(path, start, dur), sx, sy)
    after = jitter(_frames(path, start, dur, _stabilize_chain(intensity)),
                   sx, sy)
    return before, after


TRY_STRENGTHS = (0.3, 0.5, 0.8)
VIDSTAB_STRENGTHS = (0.2, 0.5, 1.0)


def _rate(ctx, path):
    v = ((getattr(ctx, "index", None) or {}).get("video") or {})
    try:
        f = float(v.get("fps") or 0.0)
    except (TypeError, ValueError):
        f = 0.0
    if f <= 0:
        import steady_source
        f = steady_source.frame_rate(path)
    return f


def _vidstab_reads(path, start, span, strengths, sx, sy, fps, pre, workdir):
    """{strength: jitter} of the two-pass stabilizer on the window: pass one
    once, pass two at each strength's smoothing, measured on its frames."""
    import os
    import tempfile
    import steady_source
    out = {}
    d = tempfile.mkdtemp(prefix="steady_", dir=workdir or None)
    try:
        trf = os.path.join(d, "w.trf")
        steady_source.detect(path, trf, seek=start, dur=span, timeout=300,
                             pre=pre)
        for inten in strengths:
            sm = steady_source.smoothing_frames(
                steady_source.smoothing_seconds(inten), fps)
            j = jitter(_frames(path, start, span,
                               steady_source.transform_vf(trf, sm),
                               pre=pre), sx, sy, fps)
            if j:
                out[inten] = j
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    return out


def stabilize_video(ctx, strength=None):
    """WRITE: the whole-video stabilize pass, measured.

    The pass is always written: the customer asked for it. The camera's
    shake is measured on windows spread over the whole footage. On the
    shakiest one the two-pass stabilizer (steady_source: the camera path of
    every frame, smoothed, each frame moved onto it) is measured at the
    asked strength and at light, medium and strong smoothing, and the one
    that leaves the least shake is written. Where this ffmpeg has no
    libvidstab the in-graph deshake pass is measured and written instead.
    The result reports the numbers as measured."""
    import agent_tools
    import steady_source
    if not getattr(ctx, "has_main_video", False):
        return ("This project is a canvas of pictures and clips with no main "
                "footage; there is no camera to steady.")
    try:
        asked = None if strength is None else \
            min(max(float(strength), 0.05), 1.0)
    except (TypeError, ValueError):
        asked = None
    first = asked if asked is not None else 0.5
    dur = float(getattr(ctx, "duration", 0.0) or 0.0)
    span = min(PROBE_S, dur or PROBE_S)
    path = _footage(ctx)
    sx, sy = _scale(ctx, path)
    pre = steady_source.rate_vf(_rate(ctx, path))
    fps = min(_rate(ctx, path), steady_source.MAX_FPS)
    err = None
    reads = []
    for st in probe_starts(dur, span):
        try:
            j = jitter(_frames(path, st, span, pre=pre), sx, sy, fps)
        except Exception as e:  # noqa: BLE001 - the other windows measure
            err = str(e)[:160]
            continue
        if j:
            reads.append((st, j))
    start, before = max(reads, key=lambda r: r[1]["shake_px"]) if reads \
        else (None, None)
    results = {}
    method = "deshake"
    if before and steady_source.available():
        try:
            results = _vidstab_reads(
                path, start, span,
                [first] + [x for x in VIDSTAB_STRENGTHS if x != first],
                sx, sy, fps, pre, getattr(ctx, "workdir", None))
            method = "vidstab" if results else "deshake"
        except Exception as e:  # noqa: BLE001 - deshake is measured instead
            err = "two-pass stabilizer: " + str(e)[:140]
            results = {}
    if before and not results:
        method = "deshake"
        for inten in [first] + [x for x in TRY_STRENGTHS if x != first]:
            try:
                after = jitter(_frames(path, start, span,
                                       _stabilize_chain(inten), pre=pre),
                               sx, sy, fps)
            except Exception as e:  # noqa: BLE001 - next strength
                err = str(e)[:160]
                continue
            if after:
                results[inten] = after
    best = min(results, key=lambda k: (results[k]["shake_px"],
                                       k != first)) if results else None
    # the asked strength stays when it is within 10% of the best one
    if best is not None and first in results and \
            results[first]["shake_px"] <= results[best]["shake_px"] * 1.1:
        best = first
    inten = best if best is not None else first
    if not steady_source.available():
        method = "deshake"
    out = _write_pass(ctx, agent_tools, inten, method)
    if not (out.startswith("EDL v") or out.startswith("NO CHANGE")):
        return out
    if not before or inten not in results:
        return (out + "\nThe pass is on the whole video; its shake could "
                f"not be measured here ({err or 'too few frames'}).")
    b, a = before, results[inten]
    where = (f"{span:g} s from {start:.1f} s, the shakiest of "
             f"{len(reads)} stretch{'es' if len(reads) != 1 else ''} "
             "measured across the footage" if len(reads) > 1 else
             f"{span:g} s of the footage from {start:.1f} s")
    how = ("two-pass stabilizer (each frame's camera motion measured, the "
           "path smoothed over "
           f"{steady_source.smoothing_seconds(inten):g} s each side, every "
           "frame moved onto it, zoomed in only as far as each stretch needs to hide the edges)"
           if method == "vidstab" else "deshake pass")
    note = (f"\nMeasured on {where} with the {how}: camera shake "
            f"{b['shake_px']:.2f} px per frame before, {a['shake_px']:.2f} "
            f"px after; total frame-to-frame movement {b['mean_px']:.2f} -> "
            f"{a['mean_px']:.2f} px (1080p scale; frames moving > "
            f"{MOVING_PX:g} px: {b['moving_share'] * 100:.0f}% -> "
            f"{a['moving_share'] * 100:.0f}%), strength {inten:g}.")
    if len(reads) > 1:
        note += (" Shake by stretch: " + ", ".join(
            f"{st:.0f} s {j['shake_px']:.2f} px" for st, j in reads) + ".")
    others = [k for k in results if k != inten]
    if others:
        note += (" Also measured: " + ", ".join(
            f"strength {k:g} {results[k]['shake_px']:.2f} px"
            for k in sorted(others)) + ".")
    if b["shake_px"] < 0.3:
        note += (" The camera holds nearly still in every stretch measured; "
                 "the pass keeps it so.")
    elif a["shake_px"] >= b["shake_px"]:
        note += (" No strength lowered the shake measured here: the camera "
                 "moves smoothly already (a pan or a glide), which the pass "
                 "keeps. Tell the user exactly that.")
    elif method == "vidstab":
        note += (" Intended moves (a pan, a walk's direction) are kept and "
                 "the shake around them removed. Every render now reads the "
                 "steadied footage; the first render after this makes it "
                 "once, which takes about as long as the clip plays.")
    return out + note


def _stabilize_chain(inten):
    import renderer
    return renderer.stabilize_filter(inten)


def _write_pass(ctx, agent_tools, inten, method="deshake"):
    import steady_source
    edl = dict(ctx.latest_edl()["json"])
    fx = dict(edl.get("effects") or {})
    sts = [dict(s) for s in fx.get("stylize") or [] if isinstance(s, dict)]
    old = next((s for s in sts if s.get("kind") == "stabilize"), None)
    if old is None and method != "vidstab":
        return agent_tools.add_stylize(ctx, "stabilize", None, None, inten)
    if old is None:
        ids = {s.get("id") for s in sts}
        n = 1
        while f"st{n}" in ids:
            n += 1
        old = {"id": f"st{n}", "kind": "stabilize"}
        sts.append(old)
    # one pass: a second stabilize on the first one's output only softens
    old["intensity"] = round(inten, 3)
    if method == "vidstab":
        old["method"] = "vidstab"
        old["smoothing_s"] = steady_source.smoothing_seconds(inten)
    else:
        old.pop("method", None)
        old.pop("smoothing_s", None)
    fx["stylize"] = sts
    edl["effects"] = fx
    out = ctx.write_edl(edl, f"stabilize pass ({method}) strength {inten:g} "
                             f"[{old.get('id')}]")
    return out


def find_meme(ctx, query):
    """READ: candidate meme / reaction clips for a punchline."""
    import agent_tools
    import song_find
    if not song_find.footage_available():
        return ("Meme search runs on the web footage search, which is off on "
                "this deployment. Use search_stock for a reaction image, a "
                "generated image, or a link the user pastes (fetch_url).")
    q = " ".join(str(query or "").split())
    if not q:
        return ("Name the meme or the reaction to find ('surprised pikachu', "
                "'this is fine dog', 'crowd cheering reaction').")
    try:
        hits = agent_tools._search_named_youtube(ctx, q + " meme", "footage")
    except song_find.SongFindError as e:
        return (f"Meme search failed ({e}). search_stock (reaction images) "
                "and generated images still work; tell the user if none fits.")
    hits = song_find.rank_memes(hits)
    if not hits:
        return (f"No meme clips found for \"{q}\". Try the meme's common "
                "name, or a reaction ('shocked face', 'slow clap').")
    lines = "\n- ".join(song_find.describe(h) for h in hits[:5])
    seen = agent_tools._queue_candidate_thumbs(ctx, hits)
    eye = ("\nTheir thumbnails are attached below, labeled by link: pick the "
           "clip whose picture IS the meme (the recognisable face, animal or "
           "scene), not a compilation or a person talking about it. "
           if seen else "\n")
    return (f"{min(len(hits), 5)} meme clip(s) for \"{q}\", shortest and "
            "closest first:\n- " + lines + eye +
            "Then fetch_url(url, as_kind='clip'), look_at_asset to find the "
            "meme's 1-3 seconds, and place it as an insert (or a "
            "picture-in-picture overlay) right on the line it answers, with "
            "its sound when the sound is the joke. One meme per beat that "
            "earns it. Tell the user which clips you used (title + channel).")


TOOL_SPECS = {
    "stabilize_video": (
        stabilize_video,
        "Remove camera shake: a whole-video two-pass stabilizer (the "
        "camera path measured on every frame, smoothed, each frame moved "
        "onto it), steadies handheld and walking footage while keeping "
        "intended pans. The result reports the measured shake before and "
        "after on the shakiest stretch, so say the numbers; the strength "
        "that leaves the least shake is written. strength 0.05-1 (default "
        "0.5: about 0.9 s of smoothing). One pass per edit (a new call "
        "replaces it).",
        {"strength": {"type": "number"}}),
    "find_meme": (
        find_meme,
        "Find MEME and reaction clips for a punchline ('put memes in it', "
        "'add funny reactions'): searches short meme clips by the meme's "
        "name or the reaction ('surprised pikachu', 'this is fine dog', "
        "'slow clap'), shortest first, with thumbnails to pick by looking. "
        "Then fetch_url(url, as_kind='clip') and place 1-3 s as an insert "
        "or overlay on the line it answers.",
        {"query": {"type": "string"}}),
}

REQUIRED_ARGS = {"stabilize_video": [], "find_meme": ["query"]}

WRITE_TOOLS = {"stabilize_video"}


def _footage_off():
    import song_find
    return not song_find.footage_available()


DISABLED = {"find_meme": _footage_off}

COMPACT = {
    "stabilize_video": (
        "Camera shake: whole-video two-pass stabilizer; reports measured "
        "shake before/after. strength 0.05-1."),
    "find_meme": (
        "Meme/reaction clips by name ('surprised pikachu', 'slow clap'), "
        "shortest first with thumbnails; then fetch_url as clip and insert "
        "1-3 s on the punchline."),
}

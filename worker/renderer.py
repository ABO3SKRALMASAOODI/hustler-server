"""Frame-accurate EDL renderer.

Always re-encodes (never stream-copies): trim+concat of keep segments with
inserts spliced at their boundaries, captions burned from a generated .ass,
music mixed with gain + speech ducking, voiceover mixed with program-audio
ducking, volume automation via enable='between(t,a,b)'.

Every source — the main video, inserted clips, inserted images — is
normalized to the project's output frame (EDL.frame), fps and audio format
before concat, so mixed-resolution material can never distort.

previews read the 720p PROXY and encode fast at 480p with dense keyframes
(Safari scrubbing accuracy); finals read the ORIGINAL at source resolution.
Every render also emits a 3x3 contact sheet for the agent's self-check.
"""

import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

import audio_qc
import engine_branch
import audit
import camera
import captions as caplib
import chroma_key
import config
import execution_inputs
import db as dbx
import export_context
from export_branding import CLEAN_EXPORT_PLANS
import dialogue_level
import follow
import fxgraph
import fxprims
import gradelut
import graphics
import matte_track
import media
import media_cache
import render_plan
from render_plan import first_frame_at
import screenframe
import motion_captions
import motion_layer
import photo_craft
import picture_cards
import plate
import screening
import sheets
import stitch
import steady_source
import storage
import timeline as timeline_mod
import travel
import true_peak
from schemas import (clean_fingerprint, patch_fingerprint, patch_clip_key,
                     EDLValidationError,
                     is_canvas_program, keep_boundaries, master_loudness,
                     quad_bbox, sounding_volume, speed_pieces,
                     strip_unknown_fx, subject_matte_geom, validate_edl)
from timeline import Timeline, merge_spans, transition_junctions

DUCK_DB = -12.0            # music under speech AND program audio under voiceover
MAX_ENABLE_SPANS = 80
AUDIO_NORM = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
# Audio at keep joins (cut hygiene, Oct 2026). A join that skips source time
# butted two waveforms together at arbitrary phase — and wherever a block's
# picture ran longer than its sound, `concat` put up to a frame of silence
# between them: a click on each side (the judged Jobs short measured ~26 dB
# over the local HF level at its joins). On the block clock (block_clock)
# nothing gaps, and each such join is an equal-power (qsin) crossfade this
# long, CENTRED on the cut: each side lends the other half of it from its
# source handle, so every block keeps its exact length and the picture its
# sync. Where footage meets a spliced insert there is no shared handle, and
# off the clock a join may still gap, so those sides fade over JOIN_FADE_S.
JOIN_XFADE_S = 0.012
JOIN_FADE_S = 0.006
# Payoff holds (round 7): the kept sound fades into the hold's room tone
# over this long (a word's or a laugh's decay, never a chop), and the room
# tone itself fades in over HOLD_TONE_FADE_S.
HOLD_FADE_S = 0.15
HOLD_TONE_FADE_S = 0.05
HOLD_DIM_EASE_S = 0.3
_RENDER_DETAIL = ContextVar("render_detail", default=None)
_RENDER_JOB_TYPE = ContextVar("render_job_type", default=None)
# True while a render reads the two-pass steadied copy of its source (#2469):
# the stabilize stylize is then already in the picture.
_STEADY_SOURCE = ContextVar("steady_source", default=False)
CANVAS_MAX_DIRECT_INPUTS = 8


@contextmanager
def _pending_picture_check(picture):
    """Read immutable frames beside sheets/uploads; always join before cleanup."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="picture-review") as pool:
        pending = pool.submit(copy_context().run, picture)
        yield pending.result


def _joined_media_checks(picture, sound):
    """Sound keeps the caller's DB thread; both readers finish before return."""
    with _pending_picture_check(picture) as finish_picture:
        sound()
        finish_picture()


@contextmanager
def _measure_render_detail(name):
    started = time.monotonic()
    try:
        yield
    finally:
        detail = _RENDER_DETAIL.get()
        if detail is not None:
            detail[name] = round(detail.get(name, 0) + time.monotonic() - started, 4)


# A filtergraph travels as ONE argv string, and Linux caps a single argument
# at 128 KiB (MAX_ARG_STRLEN) — past it exec fails before ffmpeg starts. The
# sub-pixel camera writes per-frame corner expressions, so a long programme
# with a zoom every few seconds can cross that. Long graphs therefore go
# through a file: `-/filter_complex FILE` on ffmpeg >= 7 (the shipped static
# build), `-filter_complex_script FILE` on the older apt fallback build.
GRAPH_ARG_MAX_BYTES = 96 * 1024


# Every scaler in a graph, written or auto-inserted at a format change, starts
# its own pool of one thread per filter thread, and it starts them when the
# first frame reaches it. A graph with hundreds of scalers therefore runs out
# of threads part-way through the programme (slot pids limit 4096, macOS 6144 a
# process): the scaler fails with EAGAIN, ffmpeg still exits 0, and every block
# after it comes out empty. 82 dissolves on a 348 s slideshow: 448 scalers on
# 15 cores, the picture ended at the block where the threads ran out, 33 s
# early, on every retry (p5520). A big graph gets fewer threads per filter, so
# its thread count stays under the budget; a normal graph is left alone.
GRAPH_THREAD_BUDGET = 2400


def _cpus():
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def _graph_thread_args(graph, max_threads=None):
    scalers = graph.count("scale") + graph.count("format")
    if max_threads is not None:
        return ["-filter_complex_threads", str(max(1, min(
            int(max_threads), GRAPH_THREAD_BUDGET // max(1, scalers))))]
    if scalers * _cpus() <= GRAPH_THREAD_BUDGET:
        return []
    return ["-filter_complex_threads",
            str(max(1, GRAPH_THREAD_BUDGET // scalers))]


def _graph_args(graph, workdir, max_threads=None):
    threads = _graph_thread_args(graph, max_threads=max_threads)
    if len(graph.encode("utf-8")) <= GRAPH_ARG_MAX_BYTES:
        return [*threads, "-filter_complex", graph]
    path = os.path.join(workdir, f"filtergraph-{uuid.uuid4().hex[:12]}.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(graph)
    return [*threads, _graph_file_flag(), path]


_GRAPH_FILE_FLAG = []


def _graph_file_flag():
    if not _GRAPH_FILE_FLAG:
        flag = "-/filter_complex"
        try:
            import subprocess
            out = subprocess.run(["ffmpeg", "-hide_banner", "-version"],
                                 capture_output=True, text=True,
                                 timeout=30).stdout
            m = re.search(r"ffmpeg version n?(\d+)\.", out)
            if m and int(m.group(1)) < 7:
                flag = "-filter_complex_script"
        except Exception:
            pass
        _GRAPH_FILE_FLAG.append(flag)
    return _GRAPH_FILE_FLAG[0]


def _render_media_run(cmd, **kwargs):
    # Includes ranged network reads made inside FFmpeg; never call this
    # "codec time". These detail counters are subsets of the stage walls.
    if _RENDER_JOB_TYPE.get() == "final":
        # A final from a long original may hold its output clock while it
        # decodes through a gap between distant keeps; it keeps the
        # wall-clock, silence and overrun watchdogs (media.run).
        kwargs.setdefault("clock_stall_s", 0)
        if kwargs.get("timeout") and kwargs.get("expected_out_s"):
            kwargs.setdefault("hard_timeout", _render_ffmpeg_lease_limit(False))
    with _measure_render_detail("ffmpeg_read_and_render_s"):
        return media.run(cmd, **kwargs)


def _render_probe(path):
    with _measure_render_detail("input_probe_s"):
        return media.probe(path)


class RenderVerificationError(media.MediaError, dbx.PermanentJobError):
    """The same bytes and EDL will fail identically; a retry only rebills it."""


def _bounded_review_times(times, cap):
    """At most ``cap`` review times, spread evenly, first and last kept.

    Caption review pages every risky caption state into contact sheets, one
    frame seek each. On a full-length podcast preview that was thousands of
    seeks: Oct 2026 preview 63863 spent 11,923 s (3.3 h of an interactive
    shard) building caption sheets for a 48-minute program. A short's
    handful of states is unaffected.
    """
    times = list(times or [])
    cap = int(cap or 0)
    if cap <= 0 or len(times) <= cap:
        return times
    if cap == 1:
        return times[:1]
    picks = sorted({round(i * (len(times) - 1) / (cap - 1))
                    for i in range(cap)})
    return [times[i] for i in picks]


def caption_review_times(edl, index, workdir, duration, max_times=16):
    """High-information output times at real compiled caption state changes.

    Uniform overview sampling routinely misses short words. Compile the same
    ASS source as the renderer, deduplicate its drawing layers into visual
    states, then sample across those exact state boundaries.
    """
    if not edl.get("captions"):
        return []
    try:
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed") or [])
        if edl.get("motion"):
            # the same caption placement the render used (its footprint
            # measurements are cached in this process)
            video = (index or {}).get("video") or {}
            edl = json.loads(json.dumps(edl))
            motion_layer.fill_footprints(edl, *frame_dims(
                float(video.get("width") or 1920), float(video.get("height") or 1080),
                (edl.get("frame") or {}).get("ratio")), index=index, tl=tl)
        path = caplib.build_ass(
            edl, index, tl, os.path.join(workdir, "caption_review.ass"))
        states = sorted(set(stitch.ass_events(path))) if path else []
    except Exception:
        return []
    if not states:
        return []
    # Risk coverage rather than an even-N sample: include first/last, extreme
    # duration states, every manual layout/placement change, and one active
    # caption state over every distinct visual cluster/background. The caller
    # may set max_times=0 to page all of this evidence into cheap contact
    # sheets; a positive value remains a physical-request compatibility cap.
    selected = {states[0], states[-1]}
    by_duration = sorted(states, key=lambda pair: pair[1] - pair[0])
    selected.update(by_duration[:3])
    selected.update(by_duration[-3:])

    def _active_at(output_t):
        return next((pair for pair in states
                     if pair[0] <= output_t <= pair[1]), None)

    for item in (edl.get("captions") or []) \
            if isinstance(edl.get("captions"), list) else []:
        try:
            pair = _active_at((float(item.get("start", 0))
                               + float(item.get("end", 0))) / 2)
        except (TypeError, ValueError):
            pair = None
        if pair:
            selected.add(pair)
    storyboard = (index or {}).get("visual_storyboard") or {}
    for evidence in storyboard.get("evidence") or []:
        ranges = evidence.get("covered_ranges") or []
        if not ranges and evidence.get("covered_time_range"):
            ranges = [evidence["covered_time_range"]]
        for source_a, source_b in ranges:
            try:
                output_t = tl.src_to_out(
                    (float(source_a) + float(source_b)) / 2)
            except (TypeError, ValueError):
                output_t = None
            pair = _active_at(output_t) if output_t is not None else None
            if pair:
                selected.add(pair)
                break
    # Compatibility callers may ask for a provider-sized orientation page.
    # Fill that page with diverse real caption states when the high-risk set
    # alone is sparse. Production verification passes max_times=0 and pages
    # the evidence selected above without treating this as a logical quota.
    if max_times:
        count = min(len(states), max(1, int(max_times)))
        if len(selected) < count and count > 1:
            indexes = {round(i * (len(states) - 1) / (count - 1))
                       for i in range(count)}
            selected.update(states[i] for i in indexes)
    picks = sorted(selected)
    if max_times and len(picks) > max(1, int(max_times)):
        count = max(1, int(max_times))
        indexes = sorted({round(i * (len(picks) - 1) / (count - 1))
                          for i in range(count)}) if count > 1 else [0]
        picks = [picks[i] for i in indexes]
    return [round(min(max(s + min(0.06, max(0.01, (e - s) / 2.0)), 0.0),
                      max(0.0, float(duration) - 0.01)), 3)
            for s, e in picks]

# Color-grade presets (EDL.effects.grade). Applied to all footage after
# concat, BEFORE captions burn — text never gets graded.
GRADE_FILTERS = {
    "vibrant": "eq=saturation=1.35:contrast=1.08",
    "warm": "colorbalance=rs=.08:gs=.02:bs=-.08,eq=saturation=1.12",
    "cool": "colorbalance=rs=-.05:bs=.08,eq=saturation=1.05",
    "bw": "hue=s=0,eq=contrast=1.1",
    "vintage": "curves=preset=vintage,eq=saturation=0.85",
    "cinematic": ("colorbalance=bs=.05:rs=-.03,"
                  "eq=contrast=1.12:saturation=1.12:brightness=-0.02"),
}


# Texture kinds a full-frame cutaway shares with the footage it replaces
# (the Look's film: grain and vignette). Blurs, glows and flashes are
# moments of the main picture, not its stock.
CUTAWAY_TEXTURES = ("grain", "vignette")


def _frame_aspect(edl):
    """Width / height of the film's frame from its ratio ("9:16" -> 0.5625),
    or None when the film keeps the source's frame."""
    ratio = str(((edl or {}).get("frame") or {}).get("ratio") or "")
    try:
        w, h = ratio.split(":")
        return float(w) / float(h)
    except (TypeError, ValueError):
        return None


def vignette_filter(intensity, aspect=None, en=""):
    """The vignette at ``intensity`` (0..1): an edge falloff that follows the
    frame (aspect = width / height) and never darkens the picture's middle.

    It was ``vignette=a=PI/(4.8 - 2.2 i)``, a circle on any frame: at 0.25 a
    9:16 picture lost 32% of its mean light and the top and bottom thirds
    went to a third (measured on flat grey: mean 0.68, top edge 0.35); p5744
    v2c's "softer, lighter" lofi grade came out L 50 -> 31 and p5873 v2b's
    warm grade 31% darker, from the vignette alone. Now, on 9:16: 0.15 keeps
    mean 0.96 with corners 0.86, 0.25 mean 0.94 / corners 0.82, 0.5 mean
    0.89 / corners 0.70, 1.0 mean about 0.80 / corners 0.45."""
    try:
        i_ = max(0.0, min(1.0, float(intensity)))
    except (TypeError, ValueError):
        i_ = 0.5
    try:
        r = float(aspect) if aspect else 1.0
    except (TypeError, ValueError):
        r = 1.0
    # #1880 (p6634, p6636: a hard black oval, black corners on every 16:9
    # frame): ffmpeg's ``aspect`` scales only the VERTICAL distance and
    # zeroes every pixel past the half-diagonal, so W/H > 1 on a landscape
    # frame turned the corners pure black (flat grey 1920x1080 at 0.35:
    # mean 0.72, corners 0.00). A portrait frame takes its W/H (< 1: the
    # falloff follows the frame); landscape and square take the circle, with
    # the angle capped so full strength keeps the corners at 0.33 or more.
    if r < 0.999:
        return (f"vignette=a={0.30 + 0.55 * i_:.3f}"
                f":aspect={max(0.2, r):.4f}{en}")
    return f"vignette=a={0.30 + 0.33 * i_:.3f}{en}"


def takes_tone(item):
    """Whether an overlay is the take itself shown full-frame (the main
    upload, fit cover or picture, opacity not animated): the render grades
    it with the take's own keyed grade windows (take_tone_windows), so a
    film that cuts its take in as a picture keeps one colour."""
    return (item or {}).get("asset_key") == "main" \
        and item.get("fit") in ("cover", "picture") \
        and item.get("kind") in ("video", "image") \
        and not isinstance(item.get("opacity"), list)


def take_tone_windows(edl, o_start, o_dur):
    """The grade windows cutaway_look_chain leaves to the footage (a keyed
    tone, a hue isolate, skin protection: gradewin.grade_graph), whole over
    [o_start, o_start + o_dur], with no region, LUT or ramp. A take overlay
    (takes_tone) takes them too."""
    a0, a1 = float(o_start), float(o_start) + float(o_dur)
    out = []
    try:
        import gradewin
        for it in (edl or {}).get("fx") or []:
            if not isinstance(it, dict) or it.get("type") != "grade_window" \
                    or it.get("region") or it.get("lut") \
                    or it.get("start") is None \
                    or it.get("ramp_in_f") or it.get("ramp_out_f"):
                continue
            need = gradewin._needs(it, it.get("brand_hue"))
            if not (need.get("iso") or need.get("protect")
                    or need.get("tone")):
                continue
            if float(it["start"]) <= a0 + 1e-3 and \
                    float(it["end"]) >= a1 - 1e-3:
                out.append(it)
    except Exception as e:  # noqa: BLE001 - the overlay keeps the plain look
        print(f"[render] take tone windows skipped ({str(e)[:120]})",
              flush=True)
    return out


def cutaway_look_chain(edl, o_start, o_dur, aspect=None):
    """Filters that give a FULL-FRAME cutaway (an overlay with fit
    'cover' or 'picture': b-roll that replaces the speaker) the Look the
    footage around it has: the grade preset and grade_custom, the Look's
    grain and vignette, and every simple grade window (worker/gradewin.py:
    saturation, exposure, contrast — a B&W section, a mono -> colour drop)
    over the overlap, on the overlay's own clock (t = 0 at its start).

    Oct 11 podcast run (s05): under a black-and-white grade with grain and
    vignette, both stock cutaways rendered in full colour and clean — the
    grade and the stylize chain run on the main footage before overlays
    are laid. [] when the edit has no look to share."""
    fx = (edl or {}).get("effects") or {}
    out = []
    chain = global_grade_chain(fx.get("grade"), fx.get("grade_custom"))
    if chain:
        out.append(chain)
    a0, a1 = float(o_start), float(o_start) + float(o_dur)
    try:
        import gradewin
        for it in (edl or {}).get("fx") or []:
            if not isinstance(it, dict) or it.get("type") != "grade_window" \
                    or it.get("region") or it.get("start") is None:
                continue
            need = gradewin._needs(it, it.get("brand_hue"))
            if need.get("iso") or need.get("protect") or need.get("tone") \
                    or it.get("lut"):
                continue          # keyed / LUT windows grade the footage only
            s_, e_ = max(a0, float(it["start"])), min(a1, float(it["end"]))
            if e_ - s_ <= 1e-3:
                continue
            import finish
            yt = finish.table_expr(gradewin.y_table(it.get("ev"),
                                                    it.get("contrast")))
            sat = 1.0 if it.get("saturation") is None else \
                float(it["saturation"])
            ct = finish.table_expr(gradewin.sat_table(sat))
            out.append(f"lutyuv=y='{yt}':u='{ct}':v='{ct}':enable="
                       f"'between(t,{s_ - a0:.3f},{e_ - a0:.3f})'")
    except Exception as e:  # noqa: BLE001 — the cutaway keeps its colour
        print(f"[render] cutaway grade windows skipped ({str(e)[:120]})",
              flush=True)
    for st in fx.get("stylize") or []:
        kind = (st or {}).get("kind")
        if kind not in CUTAWAY_TEXTURES:
            continue
        i_ = float(st.get("intensity") or 0.5)
        en = ""
        if st.get("start") is not None:
            s_, e_ = max(a0, float(st["start"])), min(a1, float(st["end"]))
            if e_ - s_ <= 1e-3:
                continue
            en = f":enable='between(t,{s_ - a0:.3f},{e_ - a0:.3f})'"
        if kind == "grain":
            out.append(f"noise=alls={5 + int(25 * i_)}:allf=t+u{en}")
        else:
            out.append(vignette_filter(i_, aspect or _frame_aspect(edl), en))
    return out


# warmth (grade_custom), per unit: the red and blue curves' mid-grey and white
# points, as a white balance. temperature/tint above lean the shadows only:
# ffmpeg's colorbalance weighs by max + min of the pixel, so its shadow and
# midtone ranges end near a code value of 0.4 and mid-grey and whites never
# move (measured on p5873's frames: temperature 1.0 left whites and mid-tones
# at the same a*/b*; the Director's shadow hue relies on exactly that).
# Warmth moves the whole picture, blacks fixed, toward amber rather than
# yellow (p5873 v2c read "yellow, not sun-touched": mid-tones a* fell): on
# p5873 +1.0 raises whites b* by about 10 with a* near +1, and mid-tones a*
# by about 5 and b* by about 8, lightness kept.
WARMTH_WARM = {"r_mid": 0.065, "g_white": 0.035, "b_mid": 0.06,
               "b_white": 0.10}
WARMTH_COOL = {"r_mid": 0.044, "r_white": 0.062, "g_mid": 0.019,
               "g_white": 0.037, "b_mid": 0.075}


def warmth_curves(warmth):
    """The curves filter for grade_custom.warmth (-1 cool .. 1 warm): the
    picture's white balance, black kept black. '' when neutral."""
    try:
        w = max(-1.0, min(1.0, float(warmth or 0.0)))
    except (TypeError, ValueError):
        return ""
    if abs(w) < 1e-4:
        return ""
    if w > 0:
        k = WARMTH_WARM
        r = (0.5 + k["r_mid"] * w, 1.0)
        g = (0.5, 1.0 - k["g_white"] * w)
        b = (0.5 - k["b_mid"] * w, 1.0 - k["b_white"] * w)
    else:
        c, k = -w, WARMTH_COOL
        r = (0.5 - k["r_mid"] * c, 1.0 - k["r_white"] * c)
        g = (0.5 - k["g_mid"] * c, 1.0 - k["g_white"] * c)
        b = (0.5 + k["b_mid"] * c, 1.0)
    return ("curves=" + ":".join(
        f"{n}='0/0 0.5/{p[0]:.3f} 1/{p[1]:.3f}'"
        for n, p in (("r", r), ("g", g), ("b", b))))


def gain_curves(gain):
    """The curves filter for grade_custom.gain (-1 .. 1 stops): exposure as
    light, multiplied in linear light with a soft shoulder, so black stays
    black and the brightest detail rolls off instead of clipping. '' when
    neutral.

    grade_custom.exposure is eq brightness, an offset: p5873 v2c's exposure
    0.8 put black at Y 53 (the dips to black passed through a muddy olive),
    lifted p5 L from 20 to 28, pushed the whites into the clip (their own
    texture and the grain flattened: frame-to-frame noise 3.5 against the
    source's 5.4) and lowered the contrast it had raised."""
    try:
        g = max(-1.0, min(1.0, float(gain or 0.0)))
    except (TypeError, ValueError):
        return ""
    if abs(g) < 1e-3:
        return ""
    k = 2.0 ** g
    knee = 0.75

    def lin(v):
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    def srgb(v):
        return 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055

    pts, last = [], -1.0
    for i in range(17):
        x = i / 16.0
        y = lin(x) * k
        if y > knee:
            # soft shoulder: approaches 1.0, never past it
            y = knee + (1 - knee) * (1 - math.exp(-(y - knee) / (1 - knee)))
        y = min(1.0, srgb(max(0.0, y)))
        y = max(y, last + 1e-3) if i else 0.0
        last = y
        pts.append(f"{x:.4f}/{min(1.0, y):.4f}")
    return "curves=master='" + " ".join(pts) + "'"


# The footage's RGB frames, for the grade. Left to itself ffmpeg gives lutrgb
# packed rgb24, whose conversions are slower than the planar ones; at the
# source's own size the values are the same bit for bit. (A graph that resizes
# folds the resize into the conversion, and there the two round chroma
# differently: it keeps the packed frames.) Measured on the box on 4K footage with the merged
# table (#787): 9.1 s against 10.9 s. Every depth, so 10-bit stays 10-bit.
GRADE_PLANAR = ("format=gbrp|gbrp10le|gbrp12le|gbrp14le|gbrp16le|"
                "gbrap|gbrap10le|gbrap12le|gbrap16le")


def global_grade_chain(grade, gc, footage=False):
    """The whole global grade as one fast filter chain, "" when there is none.

    Preset and custom are baked together: the preset ends and the custom
    starts with YUV controls, which become one table instead of two passes
    over every pixel (#787, a graded 549 s 4K export). Same values.
    ``footage``: the main picture of a final that is never resized, graded on
    planar frames (GRADE_PLANAR)."""
    chain = ",".join(c for c in (GRADE_FILTERS.get(grade or "", ""),
                                 grade_custom_chain(gc) if gc else "") if c)
    fast = gradelut.fast_chain(chain) if chain else ""
    return (fast.replace("lutrgb=", f"{GRADE_PLANAR},lutrgb=") if footage
            else fast)


def grade_custom_chain(gc):
    """The grade_custom filter chain, as build_filtergraph emits it — shared
    with the agent's grade contact strip (round 91), which must show EXACTLY
    the chain the render will run. Returns "" when nothing is set.

    Continuous color controls, applied AFTER the preset so "cinematic but
    warmer" composes. exposure maps to eq brightness (+-0.35 full scale);
    temperature/tint to colorbalance shadows+midtones — the portable
    approximation (colortemperature exists but its neutral point drifts
    across ffmpeg majors; colorbalance does not).
    """
    eq_bits = []
    if gc.get("exposure") is not None:
        eq_bits.append(f"brightness={0.35 * float(gc['exposure']):.3f}")
    if gc.get("contrast") is not None:
        eq_bits.append(f"contrast={float(gc['contrast']):.3f}")
    if gc.get("saturation") is not None:
        eq_bits.append(f"saturation={float(gc['saturation']):.3f}")
    cb_bits = []
    temp = float(gc.get("temperature") or 0.0)
    tint = float(gc.get("tint") or 0.0)
    rs = 0.10 * temp + 0.03 * tint
    bs = -0.12 * temp + 0.05 * tint
    gs = -0.08 * tint
    if abs(rs) > 1e-4:
        cb_bits.append(f"rs={rs:.3f}:rm={rs * 0.6:.3f}")
    if abs(gs) > 1e-4:
        cb_bits.append(f"gs={gs:.3f}:gm={gs * 0.6:.3f}")
    if abs(bs) > 1e-4:
        cb_bits.append(f"bs={bs:.3f}:bm={bs * 0.6:.3f}")
    chain = []
    if eq_bits:
        chain.append("eq=" + ":".join(eq_bits))
    if cb_bits:
        chain.append("colorbalance=" + ":".join(cb_bits))
    warm = warmth_curves(gc.get("warmth"))
    if warm:
        chain.append(warm)
    lift = gain_curves(gc.get("gain"))
    if lift:
        chain.append(lift)
    # shadows/highlights are TONAL-REGION controls, so they are a master
    # curve, not eq: a fixed midpoint (0.5) and a moved quarter-point is
    # what makes "lift the shadows" brighten the dark corners without
    # washing the whole image the way eq brightness does. The clamps keep
    # the five points strictly monotone for any in-range value, which is
    # all ffmpeg's curves requires.
    sh = float(gc.get("shadows") or 0.0)
    hl = float(gc.get("highlights") or 0.0)
    if abs(sh) > 1e-4 or abs(hl) > 1e-4:
        y0 = min(max(0.12 * sh, 0.0), 0.35)
        y1 = min(max(0.25 + 0.14 * sh, 0.02), 0.48)
        y2 = min(max(0.75 + 0.14 * hl, 0.52), 0.98)
        y3 = min(1.0, max(1.0 + 0.10 * hl, y2 + 0.01))
        chain.append(f"curves=master='0/{y0:.3f} 0.25/{y1:.3f} 0.5/0.5 "
                     f"0.75/{y2:.3f} 1/{y3:.3f}'")
    return ",".join(chain)


def measured_duck(spans, depth_db, origin=0.0, ramp=0.15):
    """The volume filter that dips a music item by ``depth_db`` over each
    spoken span (program seconds), easing in and out over ``ramp`` seconds.
    It runs after adelay, where t is the program clock (``origin`` 0), like
    the step duck's enable windows: a bed seated for the words it plays
    under (MusicItem.duck_db)."""
    terms = []
    for a, b in spans[:60]:
        a, b = float(a) - origin, float(b) - origin
        terms.append(f"clip((t-({a - ramp:.3f}))/{ramp:.3f},0,1)*"
                     f"clip(({b + ramp:.3f}-t)/{ramp:.3f},0,1)")
    if not terms:
        return "anull"
    env = terms[0]
    for t in terms[1:]:
        env = f"max({env},{t})"
    return (f"volume=volume='pow(10,({float(depth_db):.2f}*({env}))/20)'"
            ":eval=frame")


def _enable_expr(spans):
    return "+".join(f"between(t,{s:.2f},{e:.2f})" for s, e in spans)


def _reduced_gblur(W, H, sigma):
    """(down, blur, up) filter strings for a gaussian blur of `sigma` OUTPUT
    pixels computed at 1/2 or 1/4 resolution and scaled back to WxH.

    A wide blur keeps no detail finer than its own radius, so resampling it
    is lossless to the eye: glow, halation and dream_blur measured 60-63 dB,
    59-60 dB and 56-57 dB PSNR against the full-resolution pass, at about a
    quarter of the cost (1080x1920, 30 s: glow 7.8 s -> 1.8 s, halation
    13.3 s -> 3.2 s, dream_blur 9.8 s -> 1.5 s). Area down-sampling, a
    proportionally smaller sigma, bicubic back up. Small sigmas and tiny
    frames keep the plain full-resolution gblur (down/up empty)."""
    k = 4 if sigma >= 6 else 2 if sigma >= 2 else 1
    if k == 1 or not W or not H or min(W, H) < 16 * k:
        return "", f"gblur=sigma={sigma:.1f}", ""
    return (f"scale={_even(W / k)}:{_even(H / k)}:flags=area,",
            f"gblur=sigma={sigma / k:.2f}",
            f",scale={W}:{H}:flags=bicubic")


# ── The screen takeover (round 55) ──────────────────────────────────────────
# Transparent border, in pixels, padded around the asset before it is warped.
# `perspective` samples outside the source by CLAMPING to the edge pixel, so
# without this the pixels outside the destination quad are the asset's own
# opaque border smeared across the whole frame — the base video disappears.
# Two is enough to give the interpolator something transparent to reach for,
# and small enough that the compensation below is sub-pixel honest.
SCREEN_PAD_PX = 2
# What makes the takeover read as ONE camera move instead of an effect
# followed by a cut (round 62b, from a real user's "it should be so smooth
# you can't even tell where it switches"):
#   * the content FADES onto the glass over the window's first beat — its
#     first frame is never pixel-identical to what the filmed screen really
#     displays, and snapping it on read as a pop exactly where the move
#     begins;
#   * the momentum CARRIES THROUGH the cut — the push used to stop dead on
#     the arrival frame, and a dead stop is where the eye finds the seam. A
#     short landing keeps moving: the picture punches past full frame and
#     settles, the classic through-the-glass overshoot. It starts at exactly
#     zero extra zoom on the arrival frame itself, so the frame-identical
#     handoff (the round-55 invariant) is untouched.
SCREEN_FADE_IN_S = 0.35
SCREEN_LAND_ZOOM = 0.08
SCREEN_LAND_S = 0.55
# Round 64, from the user watching the round-63b render: "the next scene is
# appearing before even the laptop screen becomes full frame". He is right
# again, and the cause was WHEN the content faded on, not how: the fade ran
# from the WINDOW'S START (st=0), so with an accelerating 1.5s push the
# recording was fully opaque on the glass while the camera had covered ~10% of
# its travel — the viewer sat in a wide shot of the room watching the laptop
# play the next scene for a full second. The scene switch must happen where
# the eye cannot compare the two pictures: LATE in the dive, when the glass
# already dominates the frame. So the content's appearance is now a function
# of the PUSH'S PROGRESS, not of wall clock — alpha ramps from
# SCREEN_APPEAR_E0 to SCREEN_APPEAR_E1 of the eased zoom travel (the same e
# that drives z), which on an accelerating ease lands the dissolve in the
# fastest, most magnified part of the move. Until then the glass shows what
# the camera actually filmed — the professional grammar: push into the REAL
# screen, and the content materializes as it swells to meet the frame.
SCREEN_APPEAR_E0 = 0.45
SCREEN_APPEAR_E1 = 0.85
# A dissolve shorter than this reads as the pop the round-62b fade was added
# to kill, so the start slides earlier to protect it.
SCREEN_APPEAR_MIN_S = 0.12
# Round 63b, from the user watching the round-63 render: "it doesn't make
# sense to switch scenes unless the first one is zoomed close to full frame".
# He is right, and the geometry was hiding it: the push reached full frame
# EXACTLY at the cut, so with an accelerating ease the room was still visible
# around the glass until the final ~0.2s and the entire scene switch lived in
# a blink at the end of the dive. The arrival now happens EARLY: the push
# completes SCREEN_HOLD_S before the handoff, the content rides full-frame
# for that beat, and the landing punch starts AT THE ARRIVAL and carries
# THROUGH the cut with one continuous sin profile — the overlay grows past
# identity pre-cut and the program zoom continues the same curve post-cut, so
# the cut sits strictly inside a moving, already-full-frame picture. Both
# sides of the cut show the same content at the same magnification.
SCREEN_HOLD_S = 0.30
# Where along the push the shape/skew correction is allowed to begin, as a
# fraction of the eased travel (see the g weight in screen_lock_corner_paths).
SCREEN_CORR_E0 = 0.6
# Extra seconds of content decoded past the window end so the pinned branch
# can never run out of frames before the cut (round 66 — see the trim in the
# takeover chain). Display is still gated by the overlay's enable window.
SCREEN_SUPPLY_PAD_S = 0.35


def screen_lock_hold(dur):
    """How long the content rides full frame before the handoff. ONE
    function: the overlay's corner paths, the camera push and the landing
    term all read it, so the three cannot disagree about when the push
    actually lands."""
    return min(SCREEN_HOLD_S, max(0.0, float(dur)) * 0.25)


def _ease_expr(kind, p):
    """The move's shape as an ffmpeg expression over p (already clipped 0-1).

    'smooth' is smoothstep — zero velocity at both ends, which is what stops a
    push from starting with a visible lurch and stopping with a visible thud.
    """
    if kind == "linear":
        return p
    if kind == "accelerate":
        return f"({p})*({p})"
    return f"({p})*({p})*(3-2*({p}))"


def _ease_inv(kind, e):
    """The time fraction p at which _ease_expr reaches progress e — the ease
    functions are monotonic on [0,1], so each has a closed-form inverse.
    Used to place the content's appearance at a chosen point of the ZOOM
    TRAVEL (round 64): 'appear at 45% of the push' is a statement about e,
    and this converts it into the branch-local second `fade` needs."""
    e = min(max(float(e), 0.0), 1.0)
    if kind == "linear":
        return e
    if kind == "accelerate":
        return math.sqrt(e)
    # smoothstep: e = p*p*(3-2p). The real root on [0,1], via the
    # trigonometric solution of the depressed cubic.
    return 0.5 - math.sin(math.asin(1.0 - 2.0 * e) / 3.0)


def _screen_lock_ease(lock, tvar, t0, dur, fps):
    """The eased 0-1 progress of a takeover, as an expression over `tvar`.

    The denominator is the window MINUS one frame, not the window: the last
    frame a filter emits inside [t0, t0+dur] sits at t0+dur-1/fps, so dividing
    by the full window means the move stops just short of arriving and the pin
    hands off a pixel or two out of register. Both the camera push and the
    corner pin call this — the same string, so they cannot drift apart even by
    a rounding.
    """
    span = max(dur - 1.0 / max(fps, 1e-6), dur * 0.5, 1e-3)
    p = f"clip(({tvar}-{t0:.3f})/{span:.5f},0,1)" if t0 else \
        f"clip(({tvar})/{span:.5f},0,1)"
    return _ease_expr(lock.get("ease") or "smooth", p)


def screen_appear_window(lock, dur, fps):
    """(fade_start, fade_end) of the content's dissolve, in branch-local
    seconds. ONE function — the overlay chain emits it and the tests assert
    against it, so 'when does the content appear' has a single answer.

    The window is placed on the push's PROGRESS (e in [SCREEN_APPEAR_E0,
    SCREEN_APPEAR_E1]), converted to seconds through the ease's inverse: on
    an accelerating dive that lands the dissolve late and fast, which is the
    point — the room must already be gone from view when the scene changes.

    EXCEPT when the corners are MATCHED (round 65): then the quad came from
    finding the content's own pixels on the filmed glass, which means the
    screen is already displaying this very content — so the pin can live on
    the glass from the window's start (a short fade only smooths the residual
    exposure difference between the filmed emitter and the clean clip), and
    delaying it would HIDE the continuity the match just proved.
    """
    if lock.get("corners_source") == "matched":
        return 0.0, min(SCREEN_FADE_IN_S, dur * 0.5)
    hold = screen_lock_hold(dur)
    dur_push = dur - hold
    span = max(dur_push - 1.0 / max(fps, 1e-6), dur_push * 0.5, 1e-3)
    kind = lock.get("ease") or "smooth"
    f0 = span * _ease_inv(kind, SCREEN_APPEAR_E0)
    f1 = span * _ease_inv(kind, SCREEN_APPEAR_E1)
    if f1 - f0 < SCREEN_APPEAR_MIN_S:
        f0 = max(0.0, f1 - SCREEN_APPEAR_MIN_S)
    if f1 <= SCREEN_APPEAR_MIN_S:
        # A window too short to stage the late appearance at all: the old
        # start-of-window fade is the honest fallback.
        return 0.0, min(SCREEN_FADE_IN_S, dur * 0.5)
    return f0, f1


def screen_lock_geometry(lock):
    """The two numbers a screen takeover is defined by, from its quad alone.

    Returns (cx, cy, zoom_end): where the camera aims, and how far in it goes
    for the quad to exactly fill the frame. ONE function, called by the zoom
    stage AND by the corner pin, so the camera and the content cannot be
    computed from different arithmetic — that is the whole reason the takeover
    is a single EDL item and not a zoom sitting next to an overlay.
    """
    corners = [float(v) for v in lock["corners"]]
    x, y, w, h = quad_bbox(corners)
    cx, cy = x + w / 2.0, y + h / 2.0
    # max, not min: the quad must COVER the frame at the end, so the push is
    # driven by whichever side of it is furthest from filling.
    span = max(w, h, 1e-4)
    z_full = 1.0 / span
    push = min(max(float(lock.get("push", 1.0)), 0.0), 1.0)
    return cx, cy, 1.0 + push * (z_full - 1.0)


def _screen_lock_terms(lock, t, a, b, fps):
    """(strength_term, cx_term, cy_term) for the shared zoompan.

    The takeover's camera push is emitted as one more term of the SAME zoompan
    every other zoom rides, so a takeover and an unrelated zoom compose instead
    of fighting over the geometry filter — and so there is exactly one place
    the frame's crop is decided.
    """
    cx, cy, z_end = screen_lock_geometry(lock)
    # The ease spans the window MINUS the hold (round 63b): the camera lands
    # early and z rides at z_end through the hold — the clip() inside the
    # ease pins it at 1 for the remainder of the window.
    e = _screen_lock_ease(lock, t, a,
                          (b - a) - screen_lock_hold(b - a), fps)
    win = f"between({t},{a:.3f},{b:.3f})"
    strength = f"{z_end - 1.0:.5f}*({e})*{win}"
    cxt = (f"{cx - 0.5:.5f}*{win}" if abs(cx - 0.5) > 1e-6 else None)
    cyt = (f"{cy - 0.5:.5f}*{win}" if abs(cy - 0.5) > 1e-6 else None)
    return strength, cxt, cyt


def screen_lock_corner_paths(lock, W, H, fps, dur):
    """The eight per-frame `perspective` expressions that pin the content.

    Geometry, once, so the next reader does not have to re-derive it:

    The base is zoomed about (cx, cy) by z(t). The renderer's targeted zoom
    crops at offset (1-1/z)*cx and shows a window 1/z wide, so a point at frame
    fraction u lands on screen at (u - (1-1/z)*cx)*z. Note what that gives for
    u = cx: the quad's CENTRE is pinned at cx for every z — the screen does not
    drift across the frame as the camera pushes, it only grows. That is the
    property that makes the move read as a dolly rather than a pan.

    At z_end the quad exactly fills the frame in its longer dimension. Whatever
    is left over — the short dimension of a screen that is not the output's
    aspect, and the SKEW of a screen shot at an angle — is closed by adding the
    quad's own end-state error, weighted by g. Writing the correction as
    (frame_corner - lock_corner_at_end) and not as a blend toward the frame is
    what keeps a frontal, output-aspect screen glued to the glass for the whole
    push: its error is zero, so the correction term is identically zero and the
    content never detaches. An angled screen's error is its skew, and g rides
    it out over the tail of the move — the glass flattening into the frame,
    which IS the transition people mean when they say "it opens up".

    g is the ease SQUARED on purpose: the un-skew has to happen late, while the
    screen is already large and the correction is least visible.

    Expressions are in `on/fps`, not `t`: vf_perspective exposes W, H, `in` and
    `on` — there is no `t` variable. The chain forces CFR at the render rate
    first, so on/fps is exactly the local second.
    """
    cx, cy, z_end = screen_lock_geometry(lock)
    corners = [float(v) for v in lock["corners"]]
    tvar = f"on/{fps:.3f}"
    hold = screen_lock_hold(dur)
    dur_push = dur - hold
    e = _screen_lock_ease(lock, tvar, 0.0, dur_push, fps)
    z = f"(1+{z_end - 1.0:.5f}*({e}))"
    # The correction weight (round 65 reshape). g closes the quad's SKEW and
    # its SHAPE GAP: a 16:10 laptop filmed at an angle is ~1.5:1 on screen
    # while the output is 16:9, so the content must stretch ~15% of the frame
    # to become frame-shaped, and WHEN that happens is visible. e*e ran it
    # through the whole second half of the push — at 85% travel the content
    # already overhung the glass by a sixth of the frame width with the room
    # still visible around it, which a real user read (correctly) as a flat
    # rectangle floating over the room, "not tuned to the rotation of the
    # laptop". The correction now starts at SCREEN_CORR_E0 of the travel and
    # runs quadratically to the arrival: the content stays GLUED to the true
    # quad until the glass dominates the frame, and the un-shape happens
    # inside the fastest, most magnified stretch of the dive, where the room
    # is already at the edges. Still exactly 1 at the arrival, so the
    # frame-identical handoff is untouched.
    gl = f"clip(({e}-{SCREEN_CORR_E0})/{1.0 - SCREEN_CORR_E0:.3f},0,1)"
    g = f"(({gl})*({gl}))"
    # The through-cut punch (round 63b): from the moment the push lands
    # (dur_push), the content keeps moving — it grows past identity on the
    # same sin curve the program-side landing continues after the handoff,
    # so the cut sits inside one uninterrupted zoom instead of at the exact
    # first full-frame instant. Zero during the push itself.
    l_tot = max(hold + SCREEN_LAND_S, 1e-3)
    # land=False (round 71g): a dead-flat landing — no overshoot on either
    # side of the cut. Must gate BOTH this overlay-side grow and the
    # program-side post-cut term below in build_filtergraph, or the two
    # halves of the cut disagree by the settle amount on the handoff frame.
    grow = (f"(1+{SCREEN_LAND_ZOOM:.3f}"
            f"*sin(PI*clip(({tvar}-{dur_push:.3f})/{l_tot:.4f},0,1))"
            f"*gt({tvar},{dur_push:.3f}))") \
        if hold > 0.02 and lock.get("land") is not False else "1"
    # The destination is grown by the transparent border's share so the CONTENT
    # (which sits inset by SCREEN_PAD_PX) lands where the quad says. Without
    # this the takeover hands off two pixels small and the cut shows.
    kx = W / max(1.0, W - 2.0 * SCREEN_PAD_PX)
    ky = H / max(1.0, H - 2.0 * SCREEN_PAD_PX)
    # Round 63: a TRACKED screen. corner_path carries the quad's measured
    # motion through the window (the shot is handheld — the glass wobbles),
    # so each corner coordinate becomes a piecewise-linear function of time
    # instead of a constant. `corners` stays the ARRIVAL quad: it is what the
    # camera geometry above was computed from, and the end-state correction
    # below must aim at where the screen IS when the move lands, or the
    # un-skew would chase a moving target and overshoot.
    path = lock.get("corner_path")
    out = []
    # Storage order is the filter's order (TL, TR, BL, BR); the frame corner
    # each one has to arrive at follows the same order.
    frame_corners = ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0))
    for i, (fx, fy) in enumerate(frame_corners):
        if path:
            # The tracked coordinate is blended toward the ARRIVAL corner by
            # g — the same weight that closes the skew. Two reasons, one
            # mechanism: the ease reaches 1 on the LAST EMITTED frame
            # (dur - 1/fps, the round-55 minus-one-frame rule) while the
            # path's final knot sits at dur, so an unblended lerp lands the
            # handoff a few pixels out of identity; and near the landing the
            # screen fills most of the frame, where chasing hand wobble
            # would shake the whole picture — the blend retires the wobble
            # exactly as fast as the un-skew takes over.
            px = _piecewise_linear_expr(tvar,
                                        [(p[0], p[1 + 2 * i]) for p in path])
            py = _piecewise_linear_expr(tvar,
                                        [(p[0], p[2 + 2 * i]) for p in path])
            ax, ay = corners[2 * i], corners[2 * i + 1]
            qx = f"({px}*(1-{g})+{ax:.5f}*{g})"
            qy = f"({py}*(1-{g})+{ay:.5f}*{g})"
            lock_x = f"(({qx}-(1-1/{z})*{cx:.5f})*{z})"
            lock_y = f"(({qy}-(1-1/{z})*{cy:.5f})*{z})"
        else:
            qx, qy = corners[2 * i], corners[2 * i + 1]
            lock_x = f"(({qx:.5f}-(1-1/{z})*{cx:.5f})*{z})"
            lock_y = f"(({qy:.5f}-(1-1/{z})*{cy:.5f})*{z})"
        # the end state comes from the ARRIVAL quad in both branches
        eqx, eqy = corners[2 * i], corners[2 * i + 1]
        end_x = (eqx - (1.0 - 1.0 / z_end) * cx) * z_end
        end_y = (eqy - (1.0 - 1.0 / z_end) * cy) * z_end
        ex = f"({lock_x}+{g}*{fx - end_x:.5f})"
        ey = f"({lock_y}+{g}*{fy - end_y:.5f})"
        # fractions -> pixels, expanded about the frame centre by the border
        # share and by the through-cut punch (identity during the push).
        out.append(f"{W}*(0.5+({ex}-0.5)*{kx:.6f}*{grow})")
        out.append(f"{H}*(0.5+({ey}-0.5)*{ky:.6f}*{grow})")
    return out


def _piecewise_linear_expr(tvar, kfs):
    """Piecewise-linear value over `tvar` from [(t, v), ...] (ascending t).
    Held flat before the first knot and after the last. Segments are
    half-open [t_i, t_{i+1}) so shared knots are counted exactly once."""
    if len(kfs) == 1:
        return f"{kfs[0][1]:.5f}"
    terms = [f"{kfs[0][1]:.5f}*lt({tvar},{kfs[0][0]:.3f})"]
    for (t0, v0), (t1, v1) in zip(kfs, kfs[1:]):
        span = max(t1 - t0, 1e-4)
        seg = f"({v0:.5f}+{v1 - v0:.5f}*({tvar}-{t0:.3f})/{span:.4f})"
        terms.append(f"{seg}*gte({tvar},{t0:.3f})*lt({tvar},{t1:.3f})")
    terms.append(f"{kfs[-1][1]:.5f}*gte({tvar},{kfs[-1][0]:.3f})")
    return "(" + "+".join(terms) + ")"


def _even(x):
    return max(2, int(round(x / 2.0)) * 2)


def _anim_expr(v, tvar):
    """Compile an AnimFloat (a constant or a keyframe list — see schemas)
    to an ffmpeg expression over `tvar` (an expression yielding the
    ELEMENT-LOCAL time in seconds). Easing curves are the same closed forms
    anim_value evaluates python-side, so tools, tests and renders agree.
    Nested if() rather than summed between(): keyframe segments share
    endpoints, and summed windows double-count exactly at the shared
    instant."""
    if not isinstance(v, list):
        return f"{float(v):.4f}"
    kfs = [(k["t"], k["v"], k.get("ease")) if isinstance(k, dict)
           else (k.t, k.v, k.ease) for k in v]
    expr = f"{kfs[-1][1]:.4f}"          # after the last keyframe: hold
    for i in range(len(kfs) - 1, 0, -1):
        t0, v0, _ = kfs[i - 1]
        t1, v1, ease = kfs[i]
        if t1 - t0 <= 1e-9 or ease == "hold":
            seg = f"{v0:.4f}"
        else:
            p = f"(({tvar}-{t0:.3f})/{t1 - t0:.3f})"
            if ease == "in":
                p = f"pow({p},2)"
            elif ease == "out":
                p = f"({p}*(2-{p}))"
            elif ease == "in_out":
                p = f"({p}*{p}*(3-2*{p}))"
            seg = f"({v0:.4f}+{v1 - v0:.4f}*{p})"
        expr = f"if(lt({tvar},{t1:.3f}),{seg},{expr})"
    return f"if(lt({tvar},{kfs[0][0]:.3f}),{kfs[0][1]:.4f},{expr})"


def _atempo_chain(factor):
    """atempo accepts 0.5-2.0 per instance; chain instances for the rest.
    Returns e.g. 'atempo=2.0,atempo=1.5' for 3.0x."""
    steps = []
    f = float(factor)
    while f > 2.0 + 1e-9:
        steps.append(2.0)
        f /= 2.0
    while f < 0.5 - 1e-9:
        steps.append(0.5)
        f /= 0.5
    steps.append(round(f, 4))
    return ",".join(f"atempo={s:g}" for s in steps)


def frame_dims(src_w, src_h, ratio, *, delivery=False):
    """Output dims for a target aspect ratio, never exceeding the source's
    pixel budget: the output's short side is the source's short side, the
    long side derived from the ratio and capped at the source's long side
    (re-deriving the short side when capped). 1920x1080 at 9:16 -> 1080x1920;
    at 1:1 -> 1080x1080; at 4:5 -> 1080x1350."""
    if delivery:
        # Footage detail and the raster used for new type/branding are separate.
        # Establish the delivery canvas BEFORE any captions or graphics burn.
        # Keep larger originals; cap enlargement at the HD envelope so unusual
        # aspect ratios cannot accidentally allocate an enormous frame.
        native = frame_dims(src_w, src_h, ratio)
        if ratio and ratio != "source":
            target = frame_dims(1920, 1080, ratio)
            if native[0] < target[0] and native[1] < target[1]:
                return target
        scale = min(1080 / min(native), 1920 / max(native))
        return tuple(_even(n * scale) for n in native) if scale > 1 else native
    if not ratio or ratio == "source":
        return _even(src_w), _even(src_h)
    rw, rh = (int(x) for x in ratio.split(":"))
    short_src, long_src = min(src_w, src_h), max(src_w, src_h)
    r_long, r_short = max(rw, rh), min(rw, rh)
    long_out = short_src * r_long / r_short
    short_out = short_src
    if long_out > long_src:
        long_out = long_src
        short_out = long_out * r_short / r_long
    if rh >= rw:                       # portrait or square target
        return _even(short_out), _even(long_out)
    return _even(long_out), _even(short_out)


# (short, long) box of each export class: 2K is QHD 2560x1440, 4K is UHD.
DELIVERY_BOX = {"2k": (1440, 2560), "4k": (2160, 3840)}


def stabilize_filter(intensity=0.5):
    """The stabilize stylize's deshake chain. FFmpeg accepts only multiples
    of 16 for the search radii (#1199); ``edge=mirror`` hides the small
    transformed borders without a permanent crop. stabilize_video dry-runs
    this exact chain to measure the jitter it removes."""
    i_ = max(0.0, min(1.0, float(0.5 if intensity is None else intensity)))
    radius = max(16, 16 * int(round((8 + 40 * i_) / 16)))
    return (f"deshake=rx={radius}:ry={radius}:edge=mirror:"
            "blocksize=8:search=less")


def delivery_resolution_dims(W, H, resolution):
    """(W, H) of a final export at ``resolution`` ("2k" / "4k"): the HD master
    scaled up, aspect kept, until it fills that class's box (a 9:16 master
    becomes 1440x2560, a 2.35:1 one 2560x1088), both edges even. (W, H)
    unchanged when the class is unknown or the master already fills it."""
    box = DELIVERY_BOX.get(str(resolution or "").lower())
    if not box or not W or not H:
        return int(W), int(H)
    k = min(box[0] / float(min(W, H)), box[1] / float(max(W, H)))
    if k <= 1.0:
        return int(W), int(H)
    return _even(W * k), _even(H * k)


# Contrast-adaptive sharpening at the upscaled size (p6311: "sharpen,
# denoise, improve the detail (upscale)" got a plain lanczos 2K whose frames
# read soft). Measured at 0.6 (26 Nov) on three p6311 frames scaled
# 540->270 and back, against the real 540 frames: Laplacian detail 9.7 ->
# 12.0, 10.7 -> 12.9, 7.8 -> 10.3 and PSNR 28.05 -> 28.21, 28.33 -> 28.49,
# 28.31 -> 28.43 dB against plain lanczos: closer to the true picture, not
# merely crisper. A malformed UPSCALE_DETAIL falls back to 0.6.
def _upscale_detail(raw):
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 0.6
    return v if v == v and v >= 0 else 0.6


UPSCALE_DETAIL = _upscale_detail(os.getenv("UPSCALE_DETAIL", "0.6"))


def upscale_filter(W2, H2):
    """The 2K/4K delivery scale: lanczos, then the detail step."""
    chain = f"scale={W2}:{H2}:flags=lanczos"
    if UPSCALE_DETAIL > 0:
        chain += f",cas=strength={min(1.0, UPSCALE_DETAIL):.2f}"
    return chain + ",setsar=1"


def delivery_upscale(edl, out_path, workdir, cancelled_cb=None):
    """A final whose frame asks for "2k" / "4k" is re-encoded at that size
    (lanczos, the sound copied untouched). Returns (W, H) written, or None
    when nothing was asked or the file is already that large (#861)."""
    resolution = ((edl or {}).get("frame") or {}).get("resolution")
    if not resolution:
        return None
    info = media.probe(out_path)
    W, H = int(info["width"]), int(info["height"])
    W2, H2 = delivery_resolution_dims(W, H, resolution)
    if (W2, H2) == (W, H):
        return None
    fps = max(1.0, min(float(info.get("fps") or 30.0), 60.0))
    tmp = os.path.join(workdir, f"upscale_{uuid.uuid4().hex[:8]}.mp4")
    target = export_video_kbps(edl, float(info.get("duration") or 0.0))
    media.run(["ffmpeg", "-y", "-v", "error", "-i", out_path,
               "-map", "0:v:0", "-map", "0:a?",
               "-vf", upscale_filter(W2, H2),
               *final_video_encode(W2, H2, fps, target), "-pix_fmt", "yuv420p",
               "-c:a", "copy", "-movflags", "+faststart", tmp],
              cancelled_cb=cancelled_cb)
    os.replace(tmp, out_path)
    return W2, H2


def export_fps(edl):
    """The frame rate the EDL's export asks for, or None (the source's own)."""
    ex = (edl or {}).get("export") if isinstance(edl, dict) else None
    try:
        v = float((ex or {}).get("fps") or 0)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# Motion-compensated interpolation is the real thing but costs about a second of CPU per output frame at 1080p;
# past this many output pixels a blend of the neighbouring frames carries the rate instead.
INTERPOLATE_MAX_PIXELS = 1920 * 1080 * 60 * 90


def frame_rate_filter(src_fps, target, W, H, duration):
    """(filter, how) that turns a src_fps picture into target fps: 'interpolated' (motion-compensated new
    frames), 'blended' (each new frame a mix of its neighbours) or 'decimated' (a faster source drops frames)."""
    if target < src_fps:
        return f"fps={target:.3f}", "decimated"
    if W * H * target * max(duration, 0.1) <= INTERPOLATE_MAX_PIXELS:
        return (f"minterpolate=fps={target:.3f}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1",
                "interpolated")
    return f"framerate=fps={target:.3f}", "blended"


def conform_frame_rate(edl, out_path, workdir, preview=False, cancelled_cb=None):
    """p6786 (#3009): "export 60 fps 4K". The rendered file is brought to the export's frame rate: new frames are
    made between the source's own when it is slower, frames are dropped when it is faster, the sound is copied.
    Returns {"from", "to", "how"} or None when nothing was asked or the file already runs at that rate."""
    target = export_fps(edl)
    if not target:
        return None
    info = media.probe(out_path)
    src = float(info.get("fps") or 0.0)
    if src <= 0 or abs(src - target) < 0.5:
        return None
    W, H = int(info["width"]), int(info["height"])
    dur = float(info.get("duration") or 0.0)
    vf, how = frame_rate_filter(src, target, W, H, dur)
    tmp = os.path.join(workdir, f"fps_{uuid.uuid4().hex[:8]}.mp4")
    enc = preview_video_encode() if preview else final_video_encode(W, H, target, export_video_kbps(edl, dur))
    media.run(["ffmpeg", "-y", "-v", "error", "-i", out_path, "-map", "0:v:0", "-map", "0:a?",
               "-vf", vf + ",format=yuv420p", "-r", f"{target:.3f}", *enc,
               "-c:a", "copy", "-movflags", "+faststart", tmp], cancelled_cb=cancelled_cb)
    os.replace(tmp, out_path)
    return {"from": round(src, 3), "to": round(target, 3), "how": how}


def delivery_canvas_current(asset, variant):
    """Keep HD/history caches, but never reuse a pre-fix tiny final picture."""
    if variant != "final":
        return True
    meta = (asset or {}).get("meta") or {}
    if meta.get("delivery_v") == config.DELIVERY_VERSION:
        return True
    width, height = (asset or {}).get("width"), (asset or {}).get("height")
    # Unknown historical geometry stays compatible. The backend applies the
    # same targeted gate only to assets with measured small dimensions.
    return not (width and height and min(width, height) < 1080
                and max(width, height) < 1920)


def _needs_preview_downscale(H):
    """Is a trailing preview downscale still worth emitting?

    False whenever the graph is already at (or under) the preview height,
    which since this round is every graph built through preview_geometry. A
    scale to the size you already are is not free — it is one more full-frame
    pass through swscale for every frame — so it is skipped rather than
    emitted and relied upon to be a no-op.

    TRUE when H is unknown. A caller that builds a graph without dimensions
    has not been through preview_geometry, so nothing has capped it and the
    height could be anything; the two outcomes are not symmetric. Emitting a
    scale that turns out to be redundant costs one pass, while skipping one
    that was needed ships a full-resolution file as the "preview" — slower to
    encode and larger than the final it stands in for.
    """
    cap = (config.APPROVAL_MAX_LONG_EDGE if _PREVIEW_QUALITY.get() == "approval"
           else config.PREVIEW_MAX_HEIGHT)
    if not cap:
        return False
    return H is None or H > cap


_PREVIEW_QUALITY = ContextVar("preview_quality", default="draft")
_FRAME_SHIFT_BARS = ContextVar("frame_shift_bars", default=True)
_FIRST_CUT_ORIGINAL = ContextVar("first_cut_original", default=False)
# Whether this preview job's programme is long (config.PREVIEW_LONG_PROGRAM_S):
# set once per job by run_render_job, read by preview_geometry, so every graph
# and every stitched piece of the job is drawn on the same frame.
_PREVIEW_LONG = ContextVar("preview_long", default=False)


def long_program(edl):
    """Is this EDL's programme long enough for the long-programme draft frame?"""
    try:
        if is_canvas_program(edl):
            return False
        program = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                           edl.get("speed")).out_duration
    except Exception:  # noqa: BLE001 — the ordinary frame
        return False
    return bool(config.PREVIEW_LONG_PROGRAM_S) and \
        program >= config.PREVIEW_LONG_PROGRAM_S
# Whether this render's account has paid. Off until the job has read it, so a
# path that never asks gets the smaller frame, not the paywall's.
_PREVIEW_PAID = ContextVar("preview_paid", default=False)


def preview_encode_stamp():
    """What a preview's picture was encoded with: pieces are spliced only into a
    render with the same stamp, because one stream cannot change its H.264
    profile at a splice."""
    if _PREVIEW_QUALITY.get() == "approval":
        return f"{config.APPROVAL_PRESET}:{config.APPROVAL_CRF}"
    return f"{config.PREVIEW_PRESET}:{config.PREVIEW_CRF}"


# Every preview before the stamp existed.
PREVIEW_ENCODE_BEFORE_STAMPS = "ultrafast:27"


def preview_video_encode():
    """The picture encode of a preview. Dense keyframes so Safari scrubbing
    lands precisely (~1.6 s GOP)."""
    if _PREVIEW_QUALITY.get() == "approval":
        return ["-c:v", "libx264", "-preset", config.APPROVAL_PRESET,
                "-crf", str(config.APPROVAL_CRF), "-bf", "0",
                "-g", "48", "-keyint_min", "24"]
    return ["-c:v", "libx264", "-preset", config.PREVIEW_PRESET,
            "-crf", str(config.PREVIEW_CRF), "-g", "48", "-keyint_min", "24"]


def _quality_label():
    """What a render's asset and result say about its quality.

    "draft"/"approval" are PREVIEW qualities; a final export rendered from
    the original is "final" (every final used to be labelled "draft" because
    the preview context variable defaulted to it; run report C12).
    """
    if _RENDER_JOB_TYPE.get() == "final":
        return "final"
    return _PREVIEW_QUALITY.get()


def preview_geometry(W, H, fps):
    """Shrink a PREVIEW's frame and rate to the proof-of-the-edit budget.

    Returns (W, H, fps) unchanged for a final export, or scaled down for a
    preview — see config.PREVIEW_MAX_LONG_EDGE for why this is the largest
    single speed lever in the product.

    The aspect ratio is preserved exactly (the long edge is capped, the short
    edge derived and made even), so nothing in the graph has to know: text,
    captions, watermark and zoom viewports are all expressed against W/H and
    scale with them. NEVER up-scales — a 540p source stays 540p.

    TWO CAPS USED TO DISAGREE, AND THE GRAPH PAID FOR IT. The long-edge cap
    below decided the size every filter ran at, and then a SECOND, unrelated
    `scale=-2:min(480,...)` at the very end of the graph decided the size the
    file was actually written at. For every real project the second one won:
    a 960x540 proxy sailed under the 1280 long-edge cap untouched, ran the
    whole stack at 540p, and was then thrown away down to 854x480. So the
    grade, the custom grade, the vignette, the unsharp, the zoom, the burned
    captions and the watermark each processed 1.26x the pixels that survived
    — and on the project this was measured against that stack is SIX
    full-frame passes at 6-9s apiece.

    Measured on project 368's real graph (55s, 960x540 proxy): the whole
    chain takes 43.2s with the downscale last, and 32.2s with it first — 25%
    of the render, paid for pixels nobody ever sees. Capping here instead
    means the trailing scale has nothing left to do and every filter runs at
    output size, which is also where sharpening and text SHOULD happen: text
    burned at 480 is text rendered at 480, not text rendered at 540 and then
    resampled.
    """
    approval = _PREVIEW_QUALITY.get() == "approval"
    cap = config.APPROVAL_MAX_LONG_EDGE if approval else config.PREVIEW_MAX_LONG_EDGE
    if cap and max(W, H) > cap:
        k = cap / float(max(W, H))
        W, H = _even(W * k), _even(H * k)
    hcap = config.APPROVAL_MAX_LONG_EDGE if approval else config.PREVIEW_MAX_HEIGHT
    if not approval and _PREVIEW_LONG.get() and config.PREVIEW_LONG_MAX_HEIGHT:
        hcap = min(hcap or config.PREVIEW_LONG_MAX_HEIGHT,
                   config.PREVIEW_LONG_MAX_HEIGHT)
    if hcap and H > hcap:
        k = hcap / float(H)
        W, H = _even(W * k), _even(H * k)
    short = config.APPROVAL_MAX_SHORT_EDGE
    if approval and short and not _PREVIEW_PAID.get() and min(W, H) > short:
        k = short / float(min(W, H))
        W, H = _even(W * k), _even(H * k)
    if config.PREVIEW_MAX_FPS:
        fps = min(fps, config.PREVIEW_MAX_FPS)
    return W, H, fps


def block_tail(fps, seg_dur=None, frames=None):
    """The tail every main/insert block ends with: CFR at ``fps``, bounded
    to its length, sar 1, yuv420p. With ``frames`` (the block clock) the
    bound is the frame count: two clones go in BEFORE `fps` — how a build's
    `fps` ends a stream (on the last frame's timestamp, or past it) decides
    whether the last real frame is emitted, and with the clones behind it,
    it always is. They are shown only when the clock gives the block a frame
    more than its source span holds. Source-fed picture-card blocks
    (picture_cards.layout_filter) end with the same tail."""
    bound = ("" if seg_dur is None
             else f"trim=end={float(seg_dur):.3f},setpts=PTS-STARTPTS,")
    lead = ""
    if frames is not None and seg_dur is not None:
        lead = "tpad=stop_mode=clone:stop=2,"
        bound = (f"trim=end_frame={max(1, int(frames))},"
                 "setpts=PTS-STARTPTS,")
    return f"{lead}fps={fps:.3f},{bound}setsar=1,format=yuv420p"


def same_shot_tail(e, index, src_fps, out_fps, src_end, edges=()):
    """How far past a kept span's end (SOURCE second ``e``) its PICTURE may
    be read, in seconds, or 0.0 (render polish, Oct 2026).

    On the block clock a block is an exact number of frames; when the
    source's frame grid gives its span one frame fewer than that, block_tail
    clones the last frame — a held frame right before the cut (the judged
    one-frame hitch before Thiel's 7.22 and 24.10 jump cuts). Reading one
    more frame of the SAME shot instead fills that slot with the next real
    frame, as a frame-accurate cut does; a block that already holds enough
    frames is cut to its count and never shows it. Never across a camera
    cut: a frame of the next shot would be a flash. So only with a shot
    list (the index's ``shots``; without one a measured cut cannot be told
    from an edit) and no shot boundary, focus or follow edge (``edges``)
    within 1.5 frames of the stretch read."""
    shots = (index or {}).get("shots") or []
    if not shots:
        return 0.0
    try:
        sf = float(src_fps or out_fps or 30.0)
        of = float(out_fps or src_fps or 30.0)
        e = float(e)
    except (TypeError, ValueError):
        return 0.0
    if sf <= 0 or of <= 0:
        return 0.0
    reach = max(1.0 / of, 1.0 / sf)
    if src_end is not None and e + reach > float(src_end) - 1e-3:
        return 0.0
    slack = HANDOFF_JOIN_FRAMES / sf
    lo, hi = e - slack, e + reach + slack
    for shot in shots:
        try:
            c = float(shot["start"])
        except (KeyError, TypeError, ValueError):
            return 0.0              # an unreadable shot list is no evidence
        if c > 0.0 and lo < c <= hi:
            return 0.0
    if any(lo < float(x) <= hi for x in edges or ()):
        return 0.0
    return round(reach, 6)


def hold_room_tone(item):
    """(start, end) source seconds of a hold insert's room tone, or None."""
    hold = (item or {}).get("hold") if isinstance(item, dict) else None
    if not isinstance(hold, dict) or (item or {}).get("kind") != "image":
        return None
    rt = hold.get("room_tone")
    try:
        a, b = float(rt[0]), float(rt[1])
    except (TypeError, ValueError, IndexError):
        return None
    return (a, b) if b - a >= 0.05 else None


def hold_video_parts(in_label, out_label, prev_frames, frames, dim=None,
                     tag="h"):
    """Filtergraph parts that turn the previous block (``in_label``) into a
    hold block (``out_label``): its last frame, cloned to ``frames`` frames,
    dimmed by ``dim`` (0-0.85: luma and chroma scaled toward black) over
    HOLD_DIM_EASE_S so the dim reads as a settle, never a cut."""
    last = max(0, int(prev_frames) - 1)
    n = max(1, int(frames))
    still = (f"trim=start_frame={last},setpts=PTS-STARTPTS,"
             f"tpad=stop_mode=clone:stop={n},"
             f"trim=end_frame={n},setpts=PTS-STARTPTS,setsar=1,"
             "format=yuv420p")
    try:
        k = 1.0 - min(max(float(dim or 0.0), 0.0), 0.85)
    except (TypeError, ValueError):
        k = 1.0
    if k >= 0.999:
        return [f"[{in_label}]{still}[{out_label}]"]
    return [
        f"[{in_label}]{still},split[{tag}a][{tag}b]",
        f"[{tag}b]lutyuv=y='16+(val-16)*{k:.3f}'"
        f":u='128+(val-128)*{k:.3f}':v='128+(val-128)*{k:.3f}'[{tag}d]",
        f"[{tag}a][{tag}d]blend=all_expr='A+(B-A)*min(T/{HOLD_DIM_EASE_S:g},1)'"
        f",format=yuv420p[{out_label}]"]


def hold_audio_chain(room_tone, length):
    """The filter chain (no labels) that turns a tap of the programme's
    source sound into a hold's room tone: its [start, end] span, looped
    when shorter than the hold, faded in, exactly ``length`` long."""
    a, b = room_tone
    L = float(length)
    span = b - a
    loop = ""
    if span < L - 1e-3:
        loop = f",aloop=loop=-1:size={max(1, int(span * 48000))}"
    fade = min(HOLD_TONE_FADE_S, L / 4.0)
    return (f"atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,"
            f"{AUDIO_NORM}{loop},atrim=start=0:end={L:.6f},"
            f"afade=t=in:st=0:d={fade:.3f}:curve=qsin,"
            f"apad=whole_dur={L:.6f},atrim=start=0:end={L:.6f}")


def edge_fades(total_s, head=True, tail=True, fade_in=0.0, fade_out=0.0,
               carry_music=False):
    """The de-click fades at the TRUE programme edges (render polish, Oct
    2026): (fade-in s, fade-out s), 0.0 where none applies.

    A programme whose first kept span starts mid-sound opens on a step from
    silence to wherever the waveform is — Thiel's first sample was -0.64, an
    audible click on frame 0. PROGRAM_EDGE_FADE_S (a few ms, far below any
    audible fade) takes the start, and the end of a programme that stops
    without an end card, from zero. Never on a stitched piece or proof
    window that does not hold the edge (``head``/``tail`` False), never on
    an internal join (those have their own crossfades), and not where the
    EDL already fades that edge or a carried score plays through the card
    (its own fade at the card's far edge ends the mix)."""
    d = float(config.PROGRAM_EDGE_FADE_S)
    if d <= 0.0 or total_s <= 4 * d:
        return 0.0, 0.0
    fi = d if head and not fade_in else 0.0
    fo = d if tail and not fade_out and not carry_music else 0.0
    return fi, fo


def final_rate_cap_kbps(W, H, fps):
    """The VBV ceiling (kb/s) for a final export at W x H and ``fps``
    (render polish, Oct 2026), or None when uncapped.

    CRF alone sets the quality, so the size follows the picture: animated
    grain over a 1.9x-upscaled 480p archival plate encoded the Jobs short at
    21.6 Mb/s (116 MB for 43 s) where a clean talking head takes 2-5 Mb/s.
    Every platform re-encodes the upload to a few Mb/s anyway; the ceiling
    only bites on such pathological pictures. config.FINAL_MAXRATE_KBPS is
    the ceiling for 1080x1920 at 30 fps, scaled with the pixel rate (within
    0.25-5x), so a 4K or 60 fps export is not starved."""
    base = float(config.FINAL_MAXRATE_KBPS or 0)
    if base <= 0:
        return None
    try:
        rate = float(W) * float(H) * max(1.0, float(fps or 30.0))
    except (TypeError, ValueError):
        return int(base)
    k = min(5.0, max(0.25, rate / (1080.0 * 1920.0 * 30.0)))
    return int(round(base * k))


def final_video_encode(W, H, fps, target_kbps=None):
    """x264 settings of a final export: CRF quality under the VBV ceiling
    (final_rate_cap_kbps), bufsize FINAL_BUFSIZE_S seconds of it.

    ``target_kbps`` (export_video_kbps: the EDL's file size or bitrate
    target) lowers that ceiling: CRF still sets the quality where the picture
    is cheap, and VBV holds every second at or under the target, so the
    file's video can never exceed target x length (constrained VBR). Its
    buffer is one second of the target, so the bound is tight."""
    cap = final_rate_cap_kbps(W, H, fps)
    tight = bool(target_kbps and (not cap or int(target_kbps) < cap))
    # A large export whose owner asked for a bitrate at or above the ceiling
    # wants bits, not a small file: config.FINAL_PRESET_LARGE spends them and
    # encodes sooner. Every other export keeps its preset and its size. Both
    # presets write the same SPS/PPS, so stitched pieces join.
    rich = bool(target_kbps and cap and int(target_kbps) >= cap)
    large = float(W) * float(H) >= config.FINAL_LARGE_PIXELS
    preset = (config.FINAL_PRESET_LARGE if large and rich
              else config.FINAL_PRESET)
    enc = ["-c:v", "libx264", "-preset", preset,
           "-crf", str(config.FINAL_CRF), "-g", "120"]
    if tight:
        cap = max(int(target_kbps), 1)
        enc += ["-maxrate", f"{cap}k", "-bufsize", f"{cap}k"]
    elif cap:
        buf = int(round(cap * max(0.5, float(config.FINAL_BUFSIZE_S))))
        enc += ["-maxrate", f"{cap}k", "-bufsize", f"{buf}k"]
    return enc


# ── Export size and bitrate targets (16 Nov 2026, p5857: "make the download
# less than 4.5GB so it can fit onto a DVD"). The EDL's ``export`` names what
# the FILE must fit; the final's encode is held under the bitrate that fits
# (final_video_encode), then the delivered file is measured and, when it
# still lands over, re-encoded in two passes until it fits
# (fit_export_size). Previews never read it.
EXPORT_AUDIO_KBPS = 192
# MP4 headers, sample tables and the moov atom: well under 1% of a film at
# any real bitrate; 1.5% plus 2 MB is room for a short low-rate one too.
EXPORT_CONTAINER_HEADROOM = 0.015
EXPORT_CONTAINER_FIXED_BYTES = 2_000_000
# The first pass aims a little under the line: VBV holds the peak rate,
# rounding of the length does the rest.
EXPORT_TARGET_MARGIN = 0.03
# When the sound alone would take more than this share of the budget, it is
# re-encoded smaller so the picture keeps the rest.
EXPORT_AUDIO_MAX_SHARE = 0.25
EXPORT_FIT_PASSES = 4


def export_target(edl):
    """The EDL's export target as {"max_bytes", "video_kbps"} (either may be
    None), or None when the export has no target."""
    ex = (edl or {}).get("export") if isinstance(edl, dict) else None
    if not isinstance(ex, dict):
        return None
    try:
        mb = float(ex["max_size_mb"]) if ex.get("max_size_mb") else None
        kbps = int(ex["video_kbps"]) if ex.get("video_kbps") else None
    except (TypeError, ValueError):
        return None
    if not mb and not kbps:
        return None
    return {"max_bytes": int(mb * 1_000_000) if mb else None,
            "video_kbps": kbps}


def size_target_video_kbps(max_bytes, duration_s,
                           audio_kbps=EXPORT_AUDIO_KBPS,
                           margin=EXPORT_TARGET_MARGIN):
    """The video bitrate (kb/s) that puts a ``duration_s`` film with
    ``audio_kbps`` of sound inside ``max_bytes``, after the container's
    headroom and ``margin``. Never under the schema's floor: a target too
    small for any picture still gets the smallest real file."""
    from schemas import EXPORT_MIN_VIDEO_KBPS
    dur = max(float(duration_s or 0.0), 0.5)
    usable = float(max_bytes) * (1.0 - EXPORT_CONTAINER_HEADROOM - margin) \
        - EXPORT_CONTAINER_FIXED_BYTES
    video_bits = usable * 8.0 - float(audio_kbps) * 1000.0 * dur
    return max(int(video_bits / dur / 1000.0), EXPORT_MIN_VIDEO_KBPS)


def export_video_kbps(edl, duration_s):
    """The video ceiling (kb/s) a final of ``edl`` lasting ``duration_s``
    encodes under, or None when the EDL names no export target."""
    t = export_target(edl)
    if not t:
        return None
    rates = [t["video_kbps"]] if t.get("video_kbps") else []
    if t.get("max_bytes"):
        rates.append(size_target_video_kbps(t["max_bytes"], duration_s))
    return min(rates) if rates else None


def _stream_bytes(path, kind):
    """Bytes of the first ``kind`` ("v"/"a") stream's packets, measured by
    ffprobe (0 when absent)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", f"{kind}:0",
         "-show_entries", "packet=size", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=600)
    total = 0
    for line in (out.stdout or "").splitlines():
        line = line.strip().rstrip(",")
        if line.isdigit():
            total += int(line)
    return total


def fit_export_size(edl, out_path, workdir, cancelled_cb=None):
    """Make the delivered file fit the EDL's export size target.

    Measures the file. When it is over the target, re-encodes the picture
    in two passes at the bitrate the measured length and the measured sound
    leave (the sound is copied, or re-encoded smaller when it alone would
    take more than EXPORT_AUDIO_MAX_SHARE of the budget), measures again and
    repeats with the shortfall taken off until it fits. Returns a report
    (``bytes``, ``target_bytes``, ``fits``, ``passes``, ``video_kbps``) or
    None when the EDL has no size target."""
    t = export_target(edl)
    if not t or not t.get("max_bytes"):
        return None
    target = int(t["max_bytes"])
    size = os.path.getsize(out_path)
    report = {"target_bytes": target, "bytes": size,
              "first_bytes": size, "passes": 0, "fits": size <= target,
              "video_kbps": None, "audio_kbps": None}
    if size <= target:
        return report
    dur = float(media.duration_of(out_path) or 0.0) or 1.0
    info = media.probe(out_path)
    W, H = int(info["width"]), int(info["height"])
    fps = max(1.0, min(float(info.get("fps") or 30.0), 60.0))
    audio_bytes = _stream_bytes(out_path, "a")
    audio_args = ["-c:a", "copy"]
    if audio_bytes > EXPORT_AUDIO_MAX_SHARE * target:
        akbps = max(32, int(EXPORT_AUDIO_MAX_SHARE * target * 8 / dur
                            / 1000 * 0.9))
        audio_args = ["-c:a", "aac", "-b:a", f"{akbps}k"]
        audio_bytes = int(akbps * 1000 / 8 * dur)
        report["audio_kbps"] = akbps
    audio_kbps = audio_bytes * 8 / dur / 1000.0
    margin = EXPORT_TARGET_MARGIN
    src = os.path.join(workdir, f"fit_src_{uuid.uuid4().hex[:8]}.mp4")
    os.replace(out_path, src)
    tmp = passlog = None
    try:
        for attempt in range(EXPORT_FIT_PASSES):
            if cancelled_cb and cancelled_cb():
                raise dbx.JobLeaseLost("export size fit: job was cancelled")
            kbps = size_target_video_kbps(target, dur, audio_kbps, margin)
            passlog = os.path.join(workdir,
                                   f"fit_pass_{uuid.uuid4().hex[:8]}")
            tmp = os.path.join(workdir, f"fit_{uuid.uuid4().hex[:8]}.mp4")
            common = ["-c:v", "libx264", "-preset", config.FINAL_PRESET,
                      "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k",
                      "-bufsize", f"{int(kbps * 2)}k", "-g", "120",
                      "-pix_fmt", "yuv420p", "-passlogfile", passlog]
            timeout = max(900.0, dur * 4.0)
            media.run(["ffmpeg", "-y", "-v", "error", "-i", src,
                       "-map", "0:v:0", *common, "-pass", "1", "-an",
                       "-f", "mp4", os.devnull],
                      timeout=timeout, cancelled_cb=cancelled_cb)
            media.run(["ffmpeg", "-y", "-v", "error", "-i", src,
                       "-map", "0:v:0", "-map", "0:a?", *common,
                       "-pass", "2", *audio_args,
                       "-movflags", "+faststart", tmp],
                      timeout=timeout, cancelled_cb=cancelled_cb)
            for leftover in (passlog + "-0.log", passlog + "-0.log.mbtree"):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
            size = os.path.getsize(tmp)
            report.update(bytes=size, passes=attempt + 1, video_kbps=kbps,
                          width=W, height=H, fps=round(fps, 3))
            if size <= target:
                os.replace(tmp, out_path)
                report["fits"] = True
                return report
            # Over again: take the measured shortfall off the next pass.
            margin += (size - target) / float(target) + 0.01
            if attempt == EXPORT_FIT_PASSES - 1:
                os.replace(tmp, out_path)       # the smallest one made
            else:
                os.remove(tmp)
        report["fits"] = os.path.getsize(out_path) <= target
        return report
    finally:
        if os.path.exists(src):
            if not os.path.exists(out_path):
                os.replace(src, out_path)
            else:
                os.remove(src)
        # a pass that failed leaves its half-written file and logs behind
        for leftover in ([tmp] if tmp else []) + (
                [passlog + "-0.log", passlog + "-0.log.mbtree"]
                if passlog else []):
            try:
                if leftover != out_path and os.path.exists(leftover):
                    os.remove(leftover)
            except OSError:
                pass


def _same_export_target(variant, prev_edl, edl):
    """A final is reused or stitched only from a final made for the same
    export target: its encode was held under that target's bitrate. Previews
    never read export, so any two previews share their picture."""
    if variant != "final":
        return True
    return (((prev_edl or {}).get("export") or None)
            == ((edl or {}).get("export") or None))


def export_fit_failed_report(edl, out_path, error):
    """The measured report for a delivered file whose size fit could not
    run: the file as it is, its size, and why (never a failed export)."""
    t = export_target(edl) or {}
    try:
        size = os.path.getsize(out_path)
    except OSError:
        size = 0
    target = t.get("max_bytes")
    return {"target_bytes": target, "bytes": size, "first_bytes": size,
            "passes": 0, "fits": bool(target) and 0 < size <= target,
            "video_kbps": None, "audio_kbps": None,
            "error": f"{type(error).__name__}: {str(error)[:200]}"}


def export_size_text(report):
    """One plain line of what the delivered file measured."""
    if not report:
        return ""

    def size(n):
        n = float(n or 0)
        return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"
    how = (f"re-encoded in {report['passes']} two-pass run(s) at "
           f"{report['video_kbps']} kb/s video" if report.get("passes")
           else "first encode")
    if report.get("error"):
        how += (f"; the size re-encode could not run ({report['error']}), "
                "so the verified first encode shipped")
    target = (f"the {size(report['target_bytes'])} target"
              if report.get("target_bytes") else "no size target")
    return (f"export measured {size(report['bytes'])} ({report['bytes']} "
            f"bytes) against {target}: "
            f"{'fits' if report.get('fits') else 'OVER'} ({how})")


def pad_blur_radius(W, H):
    """The pad_blur backdrop's boxblur radius for a W x H frame: 20, the look
    every full canvas has always had, or less on a small frame. boxblur's
    radius applies to the chroma planes too, and on yuv420p it must stay under
    half the CHROMA plane's short side (a quarter of the frame's): a
    picture-in-picture inset of 60 px got radius 20 against a limit of 15 and
    ffmpeg refused the whole preview (exit 234, ticket #2731)."""
    return max(1, min(20, min(int(W), int(H)) // 4 - 1))


def _normalize_video(parts, in_label, out_label, W, H, fps, mode, uid,
                     focus=None, seg_dur=None, picture=None, grade=None,
                     src_size=None, frames=None, fill=None):
    """Append graph parts that bring in_label to exactly WxH @ fps, sar 1.
    mode: crop (center-crop), pad (black bars), pad_blur (blurred backdrop).

    focus (round 36): (fx, fy) fractions of the source frame the crop window
    centers on, or None for the legacy center crop. Only the crop mode uses
    it — pad modes never discard picture. None/center emits the EXACT legacy
    filter string, so every stored EDL (all focus-less) renders
    byte-identically.

    seg_dur (round 56): this block's own PROGRAM length, when the block is
    about to become a `concat` segment. `fps` is what makes that concat legal
    — kept spans, a looped PNG title card and a clip from another file all
    arrive at different rates and concat needs one — but on **ffmpeg 5.1.9**
    (Debian bookworm, which is what this image installs) `fps` after a
    `setpts=PTS-STARTPTS` emits frames PAST the segment's real content, and
    concat then honours that longer duration when placing the next segment.

    Three things kept it hidden for a day of forensics:
      * ffmpeg 8.1.2 renders the IDENTICAL graph to the correct length, so it
        never reproduced on a dev machine.
      * Video alone is correct even on 5.1 — the stretch appears only when
        audio shares the concat, because that is when the padded video is what
        the segment's length is taken from.
      * A preview renders from our own proxy and a final from the customer's
        original, which made it look like a property of their file.

    Measured on the export that exposed it (project 226, 14 kept spans + a 1.5s
    title card): 158.58s for a 150.48s edit on 5.1.9, +0.6s per segment
    compounding, and 150.53s from the same graph on 8.1.2. It failed
    verification three times and the user was told only "the render is the
    wrong length".

    So the block is bounded to the length the EDL says it is. On 5.1 that
    discards the padding; on 8.1 there is nothing to discard and the trim is a
    no-op — which is what makes it safe to apply unconditionally instead of
    sniffing an ffmpeg version into a filter chain. Verified on both builds
    against the real EDL: 150.60s and 150.53s for 150.48s expected.

    grade (perf round): the global grade chain (already gradelut-baked),
    applied INSIDE the block instead of once after concat, so it runs where
    the fewest pixels flow — on the source-resolution crop window before an
    up-scale, or on the letterboxed content before its bars are padded. The
    grade is a per-pixel map, so moving it ahead of crop/pad changes nothing
    and ahead of a resample changes only interpolation order. Bars stay what
    the post-concat grade made them: they are padded in graded black
    (_graded_black). build_filtergraph decides when this is allowed at all.
    src_size: the (w, h) of the frames entering the block when known — it
    picks the grade position and the up-scale resampler (frame_fit_filter).

    frames (cut hygiene, Oct 2026): the block's EXACT frame count on the
    programme's block clock (build_filtergraph). The last frame is cloned
    twice ahead of `fps` and the block cut to `frames` after it — the bound
    is then a frame count, not a time — so its length no longer depends on
    where the source's frame grid falls or on how an ffmpeg build's `fps`
    ends a stream, and the cut lands on the frame the camera, captions and
    sound expect.

    fill: (photo_fill item, span): this block's picture on a blurred copy of
    itself (photo_craft.fill_chain), whatever the frame's mode.
    """
    if fill and src_size and not picture:
        late = f",{grade},format=yuv420p" if grade else ""
        photo_craft.fill_chain(parts, in_label, out_label, W, H, uid,
                               item=fill[0], span=fill[1], src_size=src_size,
                               tail=block_tail(fps, seg_dur, frames),
                               late=late, frames=frames, fps=fps)
        return
    if picture:
        x, y, pw, ph = picture_pixels(W, H, picture)
        inner = f"pic_{uid}"
        bars = _graded_black(grade) if grade else "black"
        _normalize_video(parts, in_label, inner, pw, ph, fps, mode, uid + "p",
                         focus=focus, seg_dur=seg_dur,
                         grade=grade if bars else None, src_size=src_size,
                         frames=frames)
        late = f",{grade},format=yuv420p" if grade and not bars else ""
        parts.append(f"[{inner}]pad={W}:{H}:{x}:{y}:color={bars or 'black'}"
                     f"{late}[{out_label}]")
        return
    tail = block_tail(fps, seg_dur, frames)
    # Where the grade lands when it cannot go earlier: after the block's own
    # format=yuv420p, i.e. on exactly the frames the post-concat grade saw.
    late = f",{grade},format=yuv420p" if grade else ""
    if mode == "pad":
        bars = _graded_black(grade) if grade else None
        if bars:
            parts.append(
                f"[{in_label}]{frame_fit_filter(mode, W, H, pad_color=bars, grade=grade)},"
                f"{tail}[{out_label}]")
        else:
            parts.append(
                f"[{in_label}]{frame_fit_filter(mode, W, H)},{tail}{late}"
                f"[{out_label}]")
    elif mode == "pad_blur":
        # The backdrop is footage too, so graded footage on both branches is
        # the post-concat grade exactly. Grade before the split only when
        # the source frame is smaller than the canvas.
        early = bool(grade and src_size
                     and src_size[0] * src_size[1] < W * H)
        head = f"format=yuv420p,{grade}," if early else ""
        parts.append(f"[{in_label}]{head}split[pbA{uid}][pbB{uid}]")
        parts.append(f"[pbA{uid}]scale={W}:{H}:"
                     f"force_original_aspect_ratio=increase,crop={W}:{H},"
                     f"boxblur={pad_blur_radius(W, H)}[pbBG{uid}]")
        parts.append(f"[pbB{uid}]scale={W}:{H}:"
                     f"force_original_aspect_ratio=decrease[pbFG{uid}]")
        parts.append(f"[pbBG{uid}][pbFG{uid}]overlay=(W-w)/2:(H-h)/2,"
                     f"{tail}{'' if early or not grade else late}[{out_label}]")
    else:                              # crop
        parts.append(f"[{in_label}]"
                     f"{frame_fit_filter(mode, W, H, focus, src_size=src_size, grade=grade)},"
                     f"{tail}[{out_label}]")


def _follow_video(parts, in_label, out_label, W, H, fps, uid, fol, seg_dur,
                  frames, src_size, picture=None, grade=None,
                  interpolation=None):
    """A main-footage block whose crop FOLLOWS the speaker (worker/
    follow.py): the cover crop of _normalize_video, its window centred on
    the follow path at every frame instead of one aim. fol = (time_map,
    key_span, key times on the block clock, x centres, y centres) —
    renderer.build_filtergraph's _follow_of."""
    tmap, kspan, ts, xs, ys = fol
    if picture:
        x, y, pw, ph = picture_pixels(W, H, picture)
        bars = _graded_black(grade) if grade else "black"
        inner = f"pic_{uid}"
        _follow_video(parts, in_label, inner, pw, ph, fps, uid + "p", fol,
                      seg_dur, frames, src_size, None,
                      grade if bars else None, interpolation)
        late = f",{grade},format=yuv420p" if grade and not bars else ""
        parts.append(f"[{inner}]pad={W}:{H}:{x}:{y}:color={bars or 'black'}"
                     f"{late}[{out_label}]")
        return
    sw, sh = float(src_size[0]), float(src_size[1])
    k = max(W / sw, H / sh)
    ww, wh = W / k, H / k
    ox = [min(max(x * sw - ww / 2.0, 0.0), max(0.0, sw - ww)) for x in xs]
    oy = [min(max(y * sh - wh / 2.0, 0.0), max(0.0, sh - wh)) for y in ys]
    flags = (f":flags={UPSCALE_SCALER}"
             if k > 1.0 + 1e-6 and UPSCALE_SCALER != "bicubic" else "")
    sharpen = (f",unsharp=3:3:{UPSCALE_SHARPEN:.2f}:3:3:0"
               if UPSCALE_SHARPEN > 0 and k >= UPSCALE_SHARPEN_MIN_FACTOR
               else "")
    follow.window_chain(
        parts, in_label, out_label, uid, src_size=(sw, sh), out_size=(W, H),
        k=k, ts=ts, ox=ox, oy=oy, length=seg_dur, fps=fps,
        tail=block_tail(fps, seg_dur, frames), grade=grade,
        interpolation=interpolation, sharpen=sharpen, flags=flags,
        time_map=tmap, key_span=kspan)


_GRADED_BLACK = {}


def _graded_black(chain):
    """The colour the grade turns the bars' black into, as 0xRRGGBB — or None.

    Bars were always padded black and THEN graded with the footage, so a
    lifted/tinted look tinted the bars too. Grading the content before the
    pad has to pad in that same colour to stay the same picture. Measured by
    pushing pad's own black (yuv420p 16/128/128) through the real chain on
    this build's ffmpeg; any failure returns None and the caller keeps the
    grade after the pad, exactly as before. Only answers are memoized: a
    timeout under load must not pin this chain to the slow path for the
    life of the process.
    """
    if chain in _GRADED_BLACK:
        return _GRADED_BLACK[chain]
    color = _measure_graded_black(chain)
    if color is not None:
        if len(_GRADED_BLACK) >= 64:
            _GRADED_BLACK.clear()
        _GRADED_BLACK[chain] = color
    return color


def _measure_graded_black(chain):
    try:
        p = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-f", "rawvideo",
             "-pix_fmt", "yuv420p", "-s", "2x2", "-i", "-", "-vf",
             f"format=yuv420p,{chain},format=yuv420p,format=rgb24",
             "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            input=bytes([16] * 4 + [128, 128]), capture_output=True,
            timeout=15)
        if p.returncode != 0 or len(p.stdout) < 3:
            return None
        r, g, b = p.stdout[:3]
        return f"0x{r:02X}{g:02X}{b:02X}"
    except Exception:
        return None


# Cover-crop resampling (perf round). A 16:9 podcast cropped into a 9:16 final
# enlarges a 608x1080 window 1.78x; swscale's default bicubic makes that soft.
# Lanczos keeps more of the detail the source has, and past the factor below a
# light luma-only 3x3 unsharp — run on the SOURCE window before the enlargement,
# where it costs a third of a 5x5 pass at 1080x1920 for the same look —
# restores the edge contrast the enlargement spreads. Env overrides need no
# code deploy: UPSCALE_SHARPEN=0 disables the sharpening, UPSCALE_SCALER=bicubic
# restores the old resampler.
UPSCALE_SHARPEN = float(os.getenv("UPSCALE_SHARPEN", "0.6"))
UPSCALE_SHARPEN_MIN_FACTOR = 1.3
UPSCALE_SCALER = os.getenv("UPSCALE_SCALER", "lanczos")


def frame_fit_filter(mode, W, H, focus=None, pad_color="black", picture=None,
                     src_size=None, grade=None):
    """The scale (+crop or +pad) that maps a SOURCE frame onto the output frame.

    Extracted from _normalize_video so that anything which has to land in
    EXACTLY the same geometry as the picture can ask for it instead of
    re-deriving it — worker/matte.py measures a subject mask that is composited
    over the render, and a mask cropped differently from the frame is a subject
    cut out of the wrong part of the picture.

    Byte-identical to what _normalize_video emitted before the extraction
    (several tests compare whole filtergraphs against stored legacy strings)
    whenever src_size is None — which is every caller except the renderer's
    own main-footage blocks.
    'pad_blur' shares pad's geometry: the picture content lands in the same
    fitted rectangle, and the blurred backdrop behind it is the base picture's
    business, not a mask's.

    src_size (perf round): the (w, h) of the incoming frames. With it, a cover
    crop cuts its window out of the SOURCE first and scales only that window
    (_cover_geometry reproduces the scale-then-crop framing to within one
    output pixel) instead of enlarging the whole 1920x1080 frame to
    3413x1920 and throwing 68% of it away: 0.83 s -> 0.43 s per 30 s of a
    1080x1920 final. A window that is ENLARGED resamples with lanczos, and
    past UPSCALE_SHARPEN_MIN_FACTOR gets a light luma-only unsharp first.
    grade: a per-pixel chain placed where the fewest pixels flow (see
    _normalize_video) — before the up-scale on the source window, or on the
    scaled content before pad mode's bars (padded in pad_color).
    """
    if picture:
        x, y, pw, ph = picture_pixels(W, H, picture)
        return (frame_fit_filter(mode, pw, ph, focus, pad_color,
                                 src_size=src_size) +
                f",pad={W}:{H}:{x}:{y}:color={pad_color}")
    if mode in ("pad", "pad_blur"):
        graded = f",format=yuv420p,{grade}" if grade else ""
        return (f"scale={W}:{H}:force_original_aspect_ratio=decrease{graded},"
                f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color={pad_color}")
    post = f",format=yuv420p,{grade}" if grade else ""
    if src_size and src_size[0] and src_size[1]:
        sw, sh = int(src_size[0]), int(src_size[1])
        xa, ya, wa, ha, twa, tha, xo, yo = _cover_geometry(sw, sh, W, H,
                                                           focus)
        up = max(twa / float(wa), tha / float(ha))
        early = bool(grade) and wa * ha < W * H
        pre = f",format=yuv420p,{grade}" if early else ""
        flags = (f":flags={UPSCALE_SCALER}"
                 if up > 1.0 + 1e-6 and UPSCALE_SCALER != "bicubic" else "")
        sharpen = (f",unsharp=3:3:{UPSCALE_SHARPEN:.2f}:3:3:0"
                   if UPSCALE_SHARPEN > 0 and up >= UPSCALE_SHARPEN_MIN_FACTOR
                   else "")
        # min() against the live frame keeps the chain valid even if a
        # decoder ever delivered frames of another size than the probe said.
        window = (f"crop='min(iw,{wa})':'min(ih,{ha})'"
                  f":'min({xa},iw-ow)':'min({ya},ih-oh)'")
        final = ("" if (twa, tha, xo, yo) == (W, H, 0, 0) else
                 f",crop={W}:{H}:'min({xo},iw-ow)':'min({yo},ih-oh)'")
        return (f"{window}{pre}{sharpen},scale={twa}:{tha}{flags}{final}"
                f"{'' if early else post}")
    fx = focus[0] if focus else None
    fy = focus[1] if focus else None
    if (fx is not None and abs(float(fx) - 0.5) > 1e-6) or \
            (fy is not None and abs(float(fy) - 0.5) > 1e-6):
        # Fractions survive the uniform scale, so the focus point maps
        # straight onto the SCALED frame; clip() keeps the window inside
        # the picture when the subject sits near an edge.
        xe = (f"x='clip(iw*{float(fx if fx is not None else 0.5):.4f}"
              f"-ow/2,0,iw-ow)'")
        ye = (f"y='clip(ih*{float(fy if fy is not None else 0.5):.4f}"
              f"-oh/2,0,ih-oh)'")
        return (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                f"crop={W}:{H}:{xe}:{ye}{post}")
    return (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H}{post}")


def _cover_geometry(sw, sh, W, H, focus=None):
    """Window-first equivalent of `scale=W:H:force_original_aspect_ratio=
    increase,crop=W:H[:x:y]` on a sw x sh source.

    Returns (xa, ya, wa, ha, tw, th, xo, yo): crop the even-aligned source
    window (xa, ya, wa, ha), scale it to tw x th, crop WxH at (xo, yo). The
    legacy chain scaled the whole frame by tw0/sw (tw0 = round(H*sw/sh)) and
    cropped at an even offset; the window here spans that same source span
    plus a small margin, is scaled by the same factor, and the margin start is
    chosen among a few even positions so the final (even) offset lands where
    the legacy one did. Simulated over 2,688 source/output/focus shapes the
    mapping stays within one output pixel of the legacy chain (under half a
    pixel for every 16:9 -> 9:16 shape); every crop value is even, so yuv420p
    chroma stays aligned and nothing is rounded again.
    """
    def rnd(v):                 # av_rescale's round-half-away-from-zero
        return int(math.floor(v + 0.5))

    fx = focus[0] if focus else None
    fy = focus[1] if focus else None
    tw0, th0 = max(rnd(H * sw / sh), W), max(rnd(W * sh / sw), H)

    def axis(src, t, size, f):
        # the legacy offset: crop's own expression, lrint, clamp, even floor
        v = ((t - size) / 2.0 if f is None or abs(float(f) - 0.5) <= 1e-6
             else t * float(f) - size / 2.0)
        o = int(round(min(max(v, 0.0), t - size))) & ~1
        if t == size:                       # this axis is not cropped
            return 0, src & ~1, t, 0
        k = t / float(src)
        x0, x1 = o / k, (o + size) / k
        lo, hi = int(math.floor(x0)) & ~1, (int(math.ceil(x1)) + 1) & ~1
        best = None
        for a in range(8):
            xa = lo - 2 * a
            if xa < 0:
                break
            for b in range(8):
                end = hi + 2 * b
                if end > src:
                    break
                wa = end - xa
                ta = rnd(wa * k)
                xo = int(round((o - xa * k) * ta / (wa * k) / 2.0)) * 2
                if xo < 0 or xo + size > ta:
                    continue
                # worst misplacement across the row, in output pixels
                err = k * max(abs(xa + (xo + i + .5) * wa / ta - .5
                                  - ((o + i + .5) / k - .5))
                              for i in (0, size - 1))
                if best is None or err < best[0] - 1e-9:
                    best = (err, xa, wa, ta, xo)
        if best is None:        # window touches both edges: legacy shape
            return 0, src & ~1, rnd((src & ~1) * k), o
        return best[1:]

    xa, wa, tw, xo = axis(sw, tw0, W, fx)
    ya, ha, th, yo = axis(sh, th0, H, fy)
    return xa, ya, wa, ha, tw, th, xo, yo


def picture_pixels(W, H, picture=None):
    """One even-pixel rectangle shared by renders, previews and spatial QA."""
    if not picture:
        return 0, 0, W, H
    x0, y0, x1, y1 = picture
    x, y = int(W*x0)//2*2, int(H*y0)//2*2
    right, bottom = int(W*x1)//2*2, int(H*y1)//2*2
    return x, y, max(2, right-x), max(2, bottom-y)


def picture_mapping(src_w, src_h, W, H, mode=None, focus=None, picture=None):
    """Return source crop and destination rect, both normalized, without IO."""
    x, y, pw, ph = picture_pixels(W, H, picture)
    kind, x0, y0, x1, y1 = fit_fractions(src_w, src_h, pw, ph, mode, focus)
    src = [x0, y0, x1, y1] if kind == "crop" else [0., 0., 1., 1.]
    dest = ([x/W, y/H, (x+pw)/W, (y+ph)/H] if kind == "crop" else
            [(x+x0*pw)/W, (y+y0*ph)/H, (x+x1*pw)/W, (y+y1*ph)/H])
    return src, dest


def fit_fractions(src_w, src_h, W, H, mode=None, focus=None):
    """Python mirror of frame_fit_filter's geometry, in FRACTIONS.

    Round 72: look_at(output_times) shows the assembled program, and 'what
    the viewer sees' includes how a frame lands on the canvas — a 16:10
    screen recording cover-cropped into a 16:9 program does not show its top
    and bottom edges, and every aimed coordinate is a fraction of the CANVAS,
    not of the raw frame. This returns what the two ffmpeg chains above
    produce, without running them:

      ('crop', x0, y0, x1, y1)  — the rect OF THE SOURCE frame the output
          shows (cover fit; focus mirrors the clip() expressions above)
      ('pad',  x0, y0, x1, y1)  — the rect OF THE OUTPUT frame the whole
          source lands in (contain fit; the rest is bars)

    Tests assert this against the emitted filter strings' arithmetic — the
    two must never drift."""
    src_ar = float(src_w) / float(src_h)
    out_ar = float(W) / float(H)
    if (mode or "crop") in ("pad", "pad_blur"):
        if src_ar >= out_ar:            # bars top/bottom
            fh = out_ar / src_ar
            return ("pad", 0.0, (1.0 - fh) / 2.0, 1.0, (1.0 + fh) / 2.0)
        fw = src_ar / out_ar            # bars left/right
        return ("pad", (1.0 - fw) / 2.0, 0.0, (1.0 + fw) / 2.0, 1.0)
    # cover fit: the shown rect keeps the output aspect and fills one axis
    if src_ar >= out_ar:                # sides cropped
        fw = out_ar / src_ar
        fx = 0.5 if not focus or focus[0] is None else float(focus[0])
        x0 = min(max(fx - fw / 2.0, 0.0), 1.0 - fw)
        return ("crop", x0, 0.0, x0 + fw, 1.0)
    fh = src_ar / out_ar                # top/bottom cropped
    fy = 0.5 if not focus or focus[1] is None else float(focus[1])
    y0 = min(max(fy - fh / 2.0, 0.0), 1.0 - fh)
    return ("crop", 0.0, y0, 1.0, y0 + fh)


def _atempo_chain(rate):
    """atempo stage(s) for an insert's rate — one stage covers [0.5, 4];
    below 0.5 two stages chain (atempo's own floor is 0.5). Pitch-corrected
    by the filter itself."""
    if rate >= 0.5:
        return f"atempo={rate:.4f}"
    return f"atempo=0.5,atempo={rate / 0.5:.4f}"


def _clip01(v):
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _path_value_at(pts, key, t, a, b, default, ease):
    """Python mirror of travel.path_value_expr — keyframe interpolation as a
    running sum of eased deltas, matching the emitted expression term for
    term (including its skip of near-zero segments and deltas)."""
    v = float(pts[0].get(key, default))
    for p0, p1 in zip(pts, pts[1:]):
        t0 = a + float(p0["f"]) * (b - a)
        t1 = a + float(p1["f"]) * (b - a)
        dt = t1 - t0
        if dt <= 1e-4:
            continue
        dv = float(p1.get(key, default)) - float(p0.get(key, default))
        if abs(dv) < 1e-4:
            continue
        v += dv * travel.ease_value((t - t0) / dt, ease)
    return v


def zoom_state_at(zooms, t, out_duration, size=None):
    """(z, cx, cy) of the shared camera at output second t — the python
    mirror of the term emission below (the eased punch/ease/push/landing/
    pulse curves from worker/camera.py, plus the travelling follow/path
    shapes), so a caller can know the zoomed viewport without rendering.
    Round 72: look_at(output_times) crops frames through this, which is
    what lets the agent SEE a zoom's framing before a render instead of
    discovering it from the user's complaint.

    Only the zooms list is evaluated — a screen takeover's push and an
    aspect shift's compensation ride the same camera at render time but are
    their own subsystems; callers overlapping those windows say so instead
    of approximating them. The viewport at (z, cx, cy) is
    x0=(1-1/z)*cx, width 1/z (the filter's clamp is mirrored by clamping
    cx/cy to 0-1). A roll or shake raises z to the cover zoom the filter
    uses (`size` = (W, H) sets the aspect that cover needs; 9:16 when
    unknown); the roll itself and the shake's travel are not part of a
    viewport and are left out."""
    z = 1.0
    cxo = 0.0
    cyo = 0.0
    terms = []                          # camera.Terms (floats) per zoom
    for zm in zooms or []:
        a = max(0.0, float(zm["start"]))
        b = min(float(out_duration), float(zm["end"]))
        if b - a < 0.05:
            continue
        st = float(zm.get("strength", 0.25))
        mode = zm.get("mode") or "punch"
        inside = a <= t < b
        if mode in ("follow", "path"):
            pts = travel.path_points(zm)
            if len(pts) < 2:
                continue
            ease = zm.get("ease")
            if mode == "follow":
                r = max(0.15, min(0.4, (b - a) / 4.0))
                z += st * _clip01((t - a) / r) * _clip01((b - t) / r)
            elif inside:
                z += _path_value_at(pts, "s", t, a, b, st, ease)
            if inside:
                cxo += _path_value_at(pts, "cx", t, a, b, 0.5, ease) - 0.5
                cyo += _path_value_at(pts, "cy", t, a, b, 0.5, ease) - 0.5
            terms.append(camera.add_shake(camera.Terms(), zm, float(t), a, b))
            continue
        terms.append(camera.zoom_terms(zm, float(t), a, b))
    for tm in terms:
        z += float(tm.z)
        cxo += float(tm.cx) if tm.cx is not None else 0.0
        cyo += float(tm.cy) if tm.cy is not None else 0.0
    rot = sum(float(tm.rot) for tm in terms)
    amp = sum(float(tm.amp) for tm in terms)
    if abs(rot) > 0 or amp > 0:
        z = max(min(max(z, 1.0), camera.ZOOM_MAX),
                camera.cover_zoom(rot, amp,
                                  camera.aspect_k(*(size or (9, 16)))))
    return z, _clip01(0.5 + cxo), _clip01(0.5 + cyo)


def _aim_at(track, t, base):
    """(x, y, mode) of the crop at source second t — build_filtergraph's
    _frame_for, reduced to what changes the picture."""
    for sp in track:
        try:
            if float(sp.get("t0", 0)) <= t <= float(sp.get("t1", 0)):
                return (sp["x"] if sp.get("x") is not None else base[0],
                        sp["y"] if sp.get("y") is not None else base[1],
                        sp.get("mode") or base[2])
        except (TypeError, ValueError, AttributeError):
            continue
    return base


def camera_cuts(edl, index, tl, fps=None, src_fps=None, origin=None):
    """Program seconds where the PICTURE changes shot — what a zoom edge
    snaps onto and holds through (camera.hold_through_cuts).

    Every keep join that skips source time and both edges of every insert
    (captions.program_cuts); every indexed camera cut inside a kept span —
    including the one a source-contiguous join was split for; and every
    focus_track handoff where the crop's aim or mode changes. Source-clock
    edges are placed where the renderer's trims put the new shot's first
    frame (focus_handoff, half a frame before it), so the camera's
    half-open windows split on the same frame as the picture."""
    if tl is None:
        return []
    cuts = set(caplib.program_cuts(tl))
    if not getattr(tl, "segs", None):
        # A canvas programme is its inserts, cut one to the next.
        for ws, wd in tl.insert_positions():
            cuts.update((ws, ws + wd))
    video = (index or {}).get("video") or {}
    try:
        # The same frame rate build_filtergraph splits focus handoffs on.
        sfps = float(src_fps or fps or video.get("fps") or 30.0)
    except (TypeError, ValueError):
        sfps = 30.0
    out_fps = float(fps or sfps)

    def at_join(k):
        """Program seconds of keep edge k (both sides of an insert)."""
        for i, (s, e) in enumerate(tl.segs):
            if abs(s - k) <= 1e-6:
                cuts.add(tl.offsets[i])
            if abs(e - k) <= 1e-6:
                cuts.add(tl.offsets[i] + tl.seg_out_len[i])

    def at_source(x, composition=False):
        if composition:
            # A crop switch lands where build_filtergraph switches the crop
            # (composition_edge): on the keep edge it stands for, or on the
            # handoff of the indexed cut it stands for.
            kind, value = composition_edge(x, tl.segs, index, sfps)
            if kind == "join":
                at_join(value)
                return
            x = value
        h = focus_handoff(x, sfps, origin, out_fps)
        for s, e in tl.segs:
            if s + 1e-3 < h < e - 1e-3:
                p = tl.src_to_out(h)
                if p is not None:
                    cuts.add(p)
                return

    for shot in (index or {}).get("shots") or []:
        try:
            c = float(shot["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if c > 0.0:
            at_source(c)
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    track = [sp for sp in (frame or {}).get("focus_track") or []
             if isinstance(sp, dict)]
    if track:
        base = (frame.get("focus_x"), frame.get("focus_y"),
                frame.get("mode") or "crop")
        edges = set()
        for sp in track:
            for key in ("t0", "t1"):
                try:
                    edges.add(float(sp[key]))
                except (KeyError, TypeError, ValueError):
                    continue
        for edge in sorted(edges)[1:-1]:
            if _aim_at(track, edge - 1e-3, base) != \
                    _aim_at(track, edge + 1e-3, base):
                at_source(edge, composition=True)
    end = float(tl.out_duration)
    return sorted(round(c, 4) for c in cuts if 1e-3 < c < end - 1e-3)


def stacked_card_windows(edl):
    """Program windows of the stacked (multi-panel) picture cards: zooms do
    not play inside them (one camera move would drag one panel's picture
    into the other)."""
    cards = ((edl or {}).get("effects") or {}).get("picture_cards") or []
    return [(float(c["start"]), float(c["end"])) for c in cards
            if isinstance(c, dict) and c.get("panels")]


def transition_windows(edl, tl):
    """[(program second of the cut, half its window)] for the junction items
    a render draws: both pictures are on screen for the window, so the camera
    must not step inside it (camera.cross_zooms). The window is capped as
    fxgraph.junction_specs caps it, at half the shorter neighbour."""
    items = [i for i in (edl or {}).get("fx") or []
             if isinstance(i, dict) and i.get("type") == "junction"]
    if not items or tl is None:
        return []
    marks = sorted({0.0, float(tl.out_duration),
                    *(float(i.get("at") or 0.0) for i in items)})
    marks = sorted(set(marks) | {float(c) for c in caplib.program_cuts(tl)})
    out = []
    for it in items:
        c = float(it.get("at") or 0.0)
        before = max((m for m in marks if m < c - 1e-6), default=0.0)
        after = min((m for m in marks if m > c + 1e-6),
                    default=float(tl.out_duration))
        half = min(float(it.get("duration_s") or 0.4) / 2.0,
                   (c - before) / 2.0, (after - c) / 2.0)
        if half > 0.02:
            out.append((c, round(half, 3)))
    return out


def camera_zooms(edl, index, tl=None, fps=None, src_fps=None, origin=None,
                 zooms=None):
    """The EDL's zooms as the camera renders them: cut out of stacked
    picture-card windows (_zooms_outside), then every edge near a program
    cut moved onto it and held through it (camera.hold_through_cuts). The
    renderer's camera and its python mirrors (look_at output frames, the
    taste notes, the face keep-out) read this one list. ``zooms`` = the
    list to hold when the caller already cut it."""
    if zooms is None:
        zooms = list(((edl or {}).get("effects") or {}).get("zooms") or [])
        stacks = stacked_card_windows(edl)
        if stacks and zooms:
            zooms = _zooms_outside(zooms, stacks)
    zooms = list(zooms)
    if not zooms:
        return zooms
    if tl is None:
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed"))
    canvas = edl.get("canvas") if isinstance(edl.get("canvas"), dict) else {}
    try:
        fps = float(fps or ((index or {}).get("video") or {}).get("fps")
                    or (canvas or {}).get("fps") or 30.0)
    except (TypeError, ValueError):
        fps = 30.0
    return camera.hold_through_cuts(
        zooms, camera_cuts(edl, index, tl, fps, src_fps, origin), fps,
        tl.out_duration, soft=transition_windows(edl, tl))


def block_clock(lengths, fps):
    """Frame counts for the concat blocks of a multi-block programme.

    Block j starts on frame first_frame_at(T_j), T_j being its programme
    start (the Timeline's): exactly where a camera window, a caption cue or
    a motion graphic timed to the cut switches. Before this (Oct 2026) each
    block took however many frames its trim and `fps` happened to produce —
    within a frame of its length, either way — and `concat` placed the next
    block after the LONGER of its picture and sound: a cut could land a
    frame before or after every zoom edge timed to it, and the sound gapped
    with silence for up to a frame at the join. Every block gets at least
    one frame."""
    out, acc, k_prev = [], 0.0, 0
    for L in lengths:
        acc += float(L)
        k = max(k_prev + 1, first_frame_at(acc, fps))
        out.append(k - k_prev)
        k_prev = k
    return out


def program_render_s(tl, fps):
    """How long the rendered programme runs: to the frame its Timeline end
    names, up to a frame past tl.out_duration. On the block clock every
    multi-block programme (focus-track splits of one kept span included)
    and every canvas programme ends there, and a single normalized block's
    time bound keeps exactly those frames too (`trim=end` after `fps`), so
    the output's -t (and the progress bar) use this and the end card after
    it is never trimmed. A -t past the last frame of a programme without a
    card changes nothing."""
    out = float(tl.out_duration)
    try:
        fps = round(float(fps or 0.0), 3)
    except (TypeError, ValueError):
        return out
    if fps <= 0:
        return out
    return max(out, first_frame_at(out, fps) / fps)


# A layer that runs to the programme's end is extended this far past the
# render's last frame, so its exit (a card's fade or lift, a graphic's
# exit, a text's fade-out) falls after the cut to the end card instead of
# inside the last frames of the programme.
END_LAYER_TAIL_S = 0.6


def layers_to_render_end(edl, tl, fps):
    """Layers that run with the programme to its end hold to its LAST frame.

    An item ending at the programme end used to end its window there: the
    render runs up to a frame past tl.out_duration (program_render_s) under
    half-open windows (enable gte(t,start)*lt(t,end), an ASS event's end,
    motion_layer clamping its items to the bound it is given), and every exit
    animation — a card's 0.45 s fade or lift, a graphic's exit, a text's
    fade-out — played in the programme's last frames, right before the end
    card. The owner's runs, Oct 2026: Zuckerberg s24 (project 3635 v16) lost
    the standing headline and the payoff from 38.29 s of a 38.33 s
    programme; Steve Jobs MIT s18 'flashing back to raw footage' 0.03 s
    before the end and s16 'a picture-card layout shift during the ending
    hold'. Items ending within a frame of the programme end now run
    END_LAYER_TAIL_S past the render's end, in this render's own copy of the
    EDL (never the stored one): they hold to the last frame and the cut to
    the end card is their exit. Returns the bound the layer builders clamp
    to."""
    out = float(tl.out_duration)
    try:
        fps = round(float(fps or 0.0), 3)
    except (TypeError, ValueError):
        return out
    if fps <= 0 or out <= 0:
        return out
    to = round(max(out, program_render_s(tl, fps)) + END_LAYER_TAIL_S, 4)
    reach = 1.0 / fps

    def runs_to_end(e):
        try:
            e = float(e)
        except (TypeError, ValueError):
            return False
        return out - reach - 1e-6 <= e <= out + 0.011

    def extend(items):
        for it in items or []:
            if isinstance(it, dict) and it.get("end") is not None \
                    and runs_to_end(it["end"]):
                it["end"] = to
    for key in ("motion", "texts", "vectors"):
        extend(edl.get(key))
    for it in edl.get("overlays") or []:
        try:
            s, d = float(it["start"]), float(it["duration_s"])
        except (KeyError, TypeError, ValueError):
            continue
        if runs_to_end(s + d):
            it["duration_s"] = round(to - s, 4)
    fx = edl.get("effects") if isinstance(edl.get("effects"), dict) else {}
    for key in ("picture_cards", "zooms", "stylize", "custom", "regions"):
        extend(fx.get(key))
    for it in edl.get("fx") or []:
        # picture devices only: a music-bus item's end is the score's, and a
        # junction has no window
        if isinstance(it, dict) and it.get("start") is not None and \
                it.get("stage") in fxgraph.PICTURE_STAGES:
            extend([it])
    return to


def join_fades(spans, seg_len, src_dur, cut_after, insert_before=None,
               insert_after=None, crossfade=True):
    """How each kept segment's audio meets its neighbours, as four lists of
    seconds per segment: (xl, xr, fl, fr).

    spans: each segment's own audio, (source start, source end).
    cut_after[i]: the join after segment i skips source time (a jump or a
    camera cut) — a source-contiguous join (a split for a focus handoff or a
    speed ramp) is one continuous waveform and gets nothing.

    xl/xr: half of the equal-power crossfade at the left/right join between
    two kept spans. The segment's audio is read xl before its start and xr
    past its end (its handles), faded across the cut, and the handles are
    mixed into the neighbours (build_filtergraph), so the join is a 2·x
    crossfade centred on the cut and every block keeps its length. fl/fr: a
    one-sided fade where an insert meets the segment, or at a cut when
    `crossfade` is False (the speed path and the unnormalized cheap path,
    whose joins can gap with up to a frame of silence — fading into a gap
    is clean, crossfading into one is not). A crossfade is shortened to the
    source room and a quarter of either segment, and dropped below 2 ms.
    All zeros keeps the legacy chain."""
    n = len(spans)
    xl, xr, fl, fr = [0.0] * n, [0.0] * n, [0.0] * n, [0.0] * n
    before = list(insert_before or [False] * n)
    after = list(insert_after or [False] * n)

    def ms(v):
        return math.floor(max(0.0, v) * 1000.0 + 1e-6) / 1000.0

    for i in range(n - 1):
        if after[i] or before[i + 1] or not cut_after[i]:
            continue
        if not crossfade:
            fr[i] = ms(min(JOIN_FADE_S, seg_len[i] / 4.0))
            fl[i + 1] = ms(min(JOIN_FADE_S, seg_len[i + 1] / 4.0))
            continue
        h = ms(min(JOIN_XFADE_S / 2.0, float(spans[i + 1][0]),
                   float(src_dur) - float(spans[i][1]),
                   seg_len[i] / 4.0, seg_len[i + 1] / 4.0))
        if h >= 0.002:
            xr[i] = xl[i + 1] = h
    for i in range(n):
        if before[i]:
            fl[i] = ms(min(JOIN_FADE_S, seg_len[i] / 4.0))
        if after[i]:
            fr[i] = ms(min(JOIN_FADE_S, seg_len[i] / 4.0))
    return xl, xr, fl, fr


def _shift_push_window(zpts, prog):
    """(a, b) program seconds outside which an aspect shift's push term
    (travel.path_value_expr over `zpts` on [0, prog]) is exactly zero, or
    None. Mirrors the expression's own segment skips: the value is the
    running sum of each segment's delta, so it is zero before the first
    moving segment and after a segment that brings it back to zero. A
    return to zero between two shifts leaves one window spanning both —
    the expression is one term and must be summed once per frame."""
    if prog <= 0 or len(zpts) < 2:
        return None
    v = float(zpts[0].get("v", 0.0))
    lo = 0.0 if abs(v) > 1e-4 else None
    hi = None
    for p0, p1 in zip(zpts, zpts[1:]):
        t0, t1 = float(p0["f"]) * prog, float(p1["f"]) * prog
        dv = float(p1.get("v", 0.0)) - float(p0.get("v", 0.0))
        if t1 - t0 <= 1e-4 or abs(dv) < 1e-4:
            continue
        if lo is None:
            lo = t0
        v += dv
        hi = t1 if abs(v) <= 1e-4 else None
    if lo is None:
        return None
    # The expression rounds its times to the millisecond; pad past that.
    return max(0.0, lo - 0.01), (prog if hi is None
                                 else min(prog, hi + 0.01))


def _region_parts(parts, in_label, out_label, regions, sw, sh,
                  seg_start, seg_dur, uid):
    """Censor-region chain for ONE source segment, in SOURCE-frame pixels
    (the coordinate space the agent measures with look_at). Windowed regions
    are mapped from program time to segment-local time; regions whose window
    misses this segment entirely are skipped. Always ends on out_label."""
    todo = []
    for rg in regions:
        if rg.get("start") is not None and rg.get("end") is not None:
            a = max(0.0, float(rg["start"]) - seg_start)
            b = min(seg_dur, float(rg["end"]) - seg_start)
            if b - a < 0.02:
                continue
            win = None if (a <= 0.01 and b >= seg_dur - 0.01) else (a, b)
        else:
            win = None
        todo.append((rg, win))
    if not todo:
        parts.append(f"[{in_label}]null[{out_label}]")
        return
    cur = in_label
    for k, (rg, win) in enumerate(todo):
        rx = min(int(round(float(rg["x"]) * sw)), sw - 4)
        ry = min(int(round(float(rg["y"]) * sh)), sh - 4)
        rw = min(max(4, int(round(float(rg["w"]) * sw))), sw - rx)
        rh = min(max(4, int(round(float(rg["h"]) * sh))), sh - ry)
        enable = (f":enable='between(t,{win[0]:.2f},{win[1]:.2f})'"
                  if win else "")
        last = out_label if k == len(todo) - 1 else f"rgc{uid}_{k}"
        if rg.get("mode") == "black":
            parts.append(f"[{cur}]drawbox=x={rx}:y={ry}:w={rw}:h={rh}:"
                         f"color=black:t=fill{enable}[{last}]")
        else:
            if rg.get("mode") == "pixelate":
                pf = max(2, min(rw, rh) // 8)
                obscure = (f"scale={max(2, rw // pf)}:{max(2, rh // pf)},"
                           f"scale={rw}:{rh}:flags=neighbor")
            else:                       # blur
                # gblur, not boxblur: boxblur's radius must stay under the
                # CHROMA plane's min(w,h)/2 (half the pixel dims on
                # yuv420p), which small regions violate; gblur has no such
                # constraint
                sigma = max(3, min(min(rw, rh) // 6, 30))
                obscure = f"gblur=sigma={sigma}:steps=2"
            parts.append(f"[{cur}]split[rgA{uid}_{k}][rgB{uid}_{k}]")
            parts.append(f"[rgA{uid}_{k}]crop={rw}:{rh}:{rx}:{ry},"
                         f"{obscure}[rgF{uid}_{k}]")
            parts.append(f"[rgB{uid}_{k}][rgF{uid}_{k}]overlay={rx}:{ry}"
                         f"{enable}[{last}]")
        cur = last


def _program_speech(index, tl):
    """The transcript's speech on the program clock ([(a, b)]), [] for a
    transcribed source with no speech, None when no transcript is known."""
    index = index or {}
    rows = index.get("sentences") or index.get("words")
    if rows is None:
        return None
    try:
        spans = []
        for r in rows or []:
            spans.extend(tl.span_to_out(float(r["t0"]), float(r["t1"])))
        return merge_spans(spans, 0.3)
    except Exception:  # noqa: BLE001 - read without the transcript
        return None


def _speech_spans_out(index, tl):
    spans = []
    for sent in index.get("sentences", []):
        spans.extend(tl.span_to_out(sent["t0"], sent["t1"]))
    gap = 0.3
    merged = merge_spans(spans, gap)
    while len(merged) > MAX_ENABLE_SPANS:
        gap *= 2
        merged = merge_spans(merged, gap)
    return merged


_BRAND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand")
# The card is a real motion signature. Keep the poster as a deliberate graceful
# fallback: one missing binary asset should cost the animation, not every
# customer's export.
ENDCARD_PATH = os.path.join(_BRAND_DIR, "endcard.mp4")
ENDCARD_POSTER_PATH = os.path.join(_BRAND_DIR, "endcard.png")
# The mark's robot: the same white robot the end card and the site navbar
# use, so the corner watermark and the brand are one character
# (worker/brandmark.py draws the mark around it).
ROBOT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "brand", "robot.png")


def _screen_frame_input(edl, workdir, W, H, fps, out_dur, extra_inputs,
                        next_idx):
    """Build the floating-window plate and append it as a looped still input.

    Returns (input_index, (pw, ph, ox, oy)) or (None, None). A plate that
    cannot be drawn degrades to NO framing rather than failing the render —
    the same contract endcard_path() documents: the user loses a cosmetic
    treatment, not their export.
    """
    sf = ((edl.get("effects") or {}).get("screen_frame")) or None
    if not sf or not W or not H:
        return None, None
    path = screenframe.plate_path(workdir, W, H, sf)
    try:
        if not os.path.exists(path):
            screenframe.build_plate(path, W, H, sf)
        box = screenframe.picture_box(W, H, float(sf.get("inset", 0.08)))
    except Exception as e:
        print(f"[render] screen_frame plate could not be built "
              f"({str(e)[:160]}) — rendering without it", flush=True)
        return None, None
    extra_inputs += ["-loop", "1", "-t", f"{out_dur + 5.0:.3f}",
                     "-r", f"{fps:.3f}", "-i", path]
    return next_idx, box


def robot_path():
    """The bundled robot, or None. Same contract as endcard_path(): a missing
    brand asset degrades the render rather than failing it."""
    return ROBOT_PATH if os.path.exists(ROBOT_PATH) else None


def endcard_path():
    """The bundled animated end card, its poster fallback, or ``None``.

    Returning None (rather than raising) is deliberate. A missing brand asset
    means a broken build, and the two ways to react are: ship exports without
    branding, or ship no exports at all. Failing every export takes the product
    down over a cosmetic asset, and main.py's failure notes would tell the user
    to "press Download to try again" — advice that could not possibly help,
    which that module's own rule forbids. So the render proceeds and the
    caller logs loudly instead; the miss is visible in logs and in the job
    result, not buried in a customer's confusing failure.
    """
    if os.path.exists(ENDCARD_PATH):
        return ENDCARD_PATH
    if os.path.exists(ENDCARD_POSTER_PATH):
        return ENDCARD_POSTER_PATH
    return None


def _endcard_input_args(path, duration_s, fps):
    """Return a bounded ffmpeg input for the motion card or poster fallback.

    Input ``-t`` is non-negotiable for both branches. A looped brand input
    without a bound once produced an endless encode that kept reporting
    progress, so neither the stall watchdog nor the old duration check could
    stop it.
    """
    if path.lower().endswith(IMAGE_EXTS):
        return ["-loop", "1", "-t", f"{duration_s:.3f}",
                "-r", f"{fps:.3f}", "-i", path]
    return ["-stream_loop", "-1", "-t", f"{duration_s:.3f}", "-i", path]


def outro_join_frames(ofps, program_s=None):
    """How many programme frames the card dissolves over (OUTRO_JOIN_S at the
    output rate; at least 1, and never more than half a short programme)."""
    d = float(config.OUTRO_JOIN_S)
    if program_s is not None:
        d = min(d, max(0.0, float(program_s)) / 2)
    return max(1, int(round(d * float(ofps))))


def outro_card_parts(card_idx, oW, H, ofps, outro_s, card_csp="",
                     motion=True, program_s=None):
    """The end card's graph: (parts, join_n).

    Two outputs. ``[ohead]`` (RGBA, ``join_n`` frames) is the card's head,
    its alpha ramping up frame by frame, which the caller lays over the
    programme's last ``join_n`` frames. ``[ovid]`` (yuv420p, the outro's own
    ``outro_s``) is the rest, concatenated after the programme.

    The card's clock is shifted by the dissolve, not stretched: its reveal
    starts ``join_n`` frames before the programme ends, plays up to the frame
    where every element has settled (ENDCARD_SETTLE_S), holds that frame for
    ``join_n`` frames (inside the card's own static hold, so nothing visibly
    pauses) and then continues on EXACTLY the old clock, so every frame of the
    card from the end of the old fade-in on is the same as before. The poster
    fallback has no reveal: its first frame is already settled.
    """
    cw, ch = _even(oW * 0.98), _even(H * 0.98)
    n = max(1, int(round(float(outro_s) * float(ofps))))
    j = outro_join_frames(ofps, program_s)
    # The first composite frame that shows the settled card (the overlay
    # below shows the latest card frame at or before each output frame).
    settle = (math.ceil(config.ENDCARD_SETTLE_S * float(ofps) - 1e-6)
              if motion else 0)
    r = min(n, max(1, settle + 1))
    fo = min(config.OUTRO_FADE_OUT_S, outro_s / 3)
    return [
        # v7: the motion card is a full 9:16 sheet that carries its own
        # margins, so it fills the frame rather than being inset again.
        f"color=c=black:s={oW}x{H}:r={ofps:.3f}:d={outro_s:.3f},"
        "format=rgba[obg]",
        # One 9:16 card fits every aspect ratio: scaled to FIT (never crop)
        # inside a box that is a fraction of BOTH dimensions, it lands
        # proportionate on 9:16, 16:9, 1:1 and 4:5 without a per-ratio asset
        # — height-bound on the wide ratios, edge-to-edge on vertical.
        f"[{card_idx}:v]scale={cw}:{ch}:"
        "force_original_aspect_ratio=decrease,format=rgba[ocard]",
        "[obg][ocard]overlay=(W-w)/2:(H-h)/2:shortest=0[ocomp]",
        # The far-edge fade-out first, on the composite's own frames,
        # timestamps and pixel format exactly as before (the head converts
        # to RGBA on its own branch below: an alpha need here would pull
        # this whole branch into RGBA, where the same fade lands a level or
        # two apart). Then the reveal (frames 0..r-1), the settled frame
        # held join_n frames, and the card's own frames from r on: `loop`
        # repeats the one frame and shifts the rest by exactly its frames.
        f"[ocomp]fade=t=out:st={outro_s - fo:.2f}:d={fo:.2f},"
        f"loop=loop={j}:size=1:start={r - 1},split=2[ohd][ort]",
        # the head: alpha 1/(j+1) .. j/(j+1) — the first dissolve frame
        # already carries the card, the last is nearly all card (the clone
        # frame tpad adds in front is the ramp's zero, dropped again)
        f"[ohd]trim=end_frame={j},setpts=PTS-STARTPTS,format=rgba,"
        "tpad=start=1:start_mode=clone,"
        f"fade=t=in:s=0:n={j + 1}:alpha=1,"
        "trim=start_frame=1,setpts=PTS-STARTPTS[ohead]",
        f"[ort]trim=start_frame={j},setpts=PTS-STARTPTS,"
        f"{card_csp}format=yuv420p,setsar=1[ovid]",
    ], j


# ffprobe colour-matrix name -> the swscale out_color_matrix that writes it.
_SCALE_MATRIX = {"bt709": "bt709", "smpte170m": "smpte170m",
                 "bt470bg": "bt470", "fcc": "fcc", "smpte240m": "smpte240m",
                 "bt2020nc": "bt2020"}


def _outro_matrix(src_color_space):
    """The YUV matrix the end-card join is pinned to, or None to leave it free.

    concat makes every segment share one colour space, and the card branch is
    born RGB, so nothing anchored the join: ffmpeg settled on "unknown" and
    converted the programme into it — the BT.601 matrix, under a tag players
    read as BT.709 on HD. A final with the card came out up to ~3 luma levels
    off the approval preview (which has no card and keeps the source's
    matrix), worst where the grade had already left the programme in RGB or
    in BT.709 YUV. Pinning both sides of the join to the SOURCE's own matrix
    converts — and tags — the final like the preview. An untagged source has
    nothing to match and keeps the old free negotiation, which already agrees
    with its preview.
    """
    return _SCALE_MATRIX.get(str(src_color_space or "").strip().lower())


def clean_source_key(edl_json, variant, src_sha=None):
    """Round 39 — the REPAINTED source this EDL renders from, or None.

    When the agent erased burned-in text or an object, the pixels were fixed in
    a copy of the source and the EDL points at it: full-res for the final, the
    repainted 540p proxy for the preview, so the preview the user approves is
    the one that ships. A preview with no repainted proxy falls back to the
    full-res clean rather than to the ORIGINAL — slower, but showing the user
    the text they just watched disappear would be a lie the reply would not
    catch. Nothing else about rendering changes: the cleaned file has the same
    duration, rate and audio, so every EDL and index timestamp still lands on
    the same frame.
    """
    clean = (edl_json or {}).get("source_clean") or {}
    key = clean.get("asset_key")
    if not key:
        return None
    # An EDL outlives a video REPLACEMENT (uploading a new file keeps the
    # project's edit), so a repaint of the old upload would otherwise render
    # the old footage entirely — the user swaps their video and watches the
    # previous one come back. The fingerprint ties the cleaned file to the
    # source sha it was made from: when it no longer matches, this project's
    # current video was simply never cleaned, so render it as it is.
    if src_sha and clean.get("fp") and clean["fp"] != clean_fingerprint(
            src_sha, clean.get("regions") or []):
        print(f"[render] ignoring cleaned source {key}: it is a repaint of a "
              "different upload (the video was replaced)", flush=True)
        return None
    if variant == "preview":
        return clean.get("proxy_key") or key
    return key


_RENDER_PLAN = ContextVar("render_plan_id", default=None)


def outro_seconds(preview, plan=None):
    """How much time the end card adds to a render of this variant.

    The single source of truth for the outro's length. Everything that must
    agree — the duration check, the progress estimate, the result-sheet
    sampling window, the filtergraph — reads it from here, because these have
    to move together or the render fails verification.
    """
    plan = plan or _RENDER_PLAN.get() or export_context.account_plan()
    if plan in CLEAN_EXPORT_PLANS:
        return 0.0
    if preview and not config.OUTRO_ON_PREVIEW:
        return 0.0
    return config.OUTRO_DURATION_S if endcard_path() else 0.0


def outro_current(meta, variant):
    """Does this cached render carry the end card this variant should have?

    An ABSENT stamp means 0 — "no card baked in" — not "unknown". That
    distinction is the whole grandfathering rule: a pre-card FINAL (wants 1)
    busts and re-encodes, while a pre-card PREVIEW (wants 0) still matches and
    is served. Treating absent as unknown would re-render every cached preview
    on the platform for nothing, which on a ~1 vCPU box is exactly how real
    customers got starved before.

    A module-level function, not an inline comparison, so the rule is
    testable — the same reason sfx_source/music_source exist.
    """
    want = config.OUTRO_VERSION if outro_seconds(variant == "preview") else 0
    return ((meta or {}).get("outro_v") or 0) == want


def edl_has_shaped_text(edl):
    """Does this EDL burn any text in a script that needs complex shaping?"""
    return any(graphics.needs_shaping(t.get("text") or "")
               for t in ((edl or {}).get("texts") or []))


def audio_peak_current(meta, edl):
    # Social mastering already had a limiter. Only previously unmastered
    # mixes need their cached render rebuilt on the next render request.
    return ((edl.get("master") or {}).get("loudness") == "social"
            or (meta or {}).get("audio_peak_v") == config.AUDIO_PEAK_VERSION)


def true_peak_current(meta):
    """Does this cached render's sound hold the true-peak ceiling?

    Every render since the post-encode guard (true_peak.guard, studio project
    2592, 22 Oct 2026: +0.33 dBTP on a mastered preview) is stamped
    ``tp_v``. An older render whose own audio QC measured it over the
    ceiling is rendered again so the guard runs on it. One that was never
    measured (finals carry no audio QC) is trusted, as caption_fp trusts
    renders older than it: re-encoding every cached export on a ~1 vCPU box
    for a peak nobody measured is not worth it.
    """
    meta = meta or {}
    if (meta.get("tp_v") or 0) >= config.TRUE_PEAK_GUARD_VERSION:
        return True
    tp = (meta.get("audio_qc") or {}).get("tp")
    if tp is None:
        return True
    try:
        return float(tp) <= audio_qc.TP_FINDING_DBTP
    except (TypeError, ValueError):
        return True


def master_current(meta, edl, src_w=None, src_h=None):
    """Does this cached render carry the mastering its EDL now resolves to?

    Only EDLs that resolve to social mastering (schemas.master_loudness:
    explicit 'social', or unset on a 9:16/4:5/1:1 frame) are ever busted —
    a short rendered before social became the format default shipped at the
    source's own level, and one mastered before dialogue leveling sounds
    different from today's preview of the same version. Natural mixes keep
    their cache. src_w/src_h are the source's display size, needed only when
    the frame is 'source'.
    """
    if master_loudness(edl, src_w, src_h) != "social":
        return True
    return ((meta or {}).get("master_v") or 0) == config.MASTER_VERSION


def shaping_current(meta, edl):
    """Does this cached render predate the complex-script text fix?

    Only EDLs that actually contain a shaped script are ever busted. For
    everything else this is unconditionally True, so Latin renders keep their
    cache — same reasoning as outro_current's grandfathering, and the same
    reason it is a named function rather than an inline comparison.
    """
    if not edl_has_shaped_text(edl):
        return True
    return ((meta or {}).get("gfx_shape_v") or 0) == config.GFX_SHAPING_VERSION


def title_shadow_current(meta, edl):
    if not any(graphics.soft_title_shadow(t) for t in (edl or {}).get("texts") or []):
        return True
    return (meta or {}).get("title_shadow_v") == config.TITLE_SHADOW_VERSION


def _music_overhang(edl, out_duration):
    """Seconds authored music extends past the picture/program boundary."""
    ends = [float(m.get("end") or 0.0) for m in (edl or {}).get("music") or []
            if not m.get("mute")]
    end = max(ends) if ends else 0.0
    return max(0.0, min(end, out_duration + 3600.0) - out_duration)


def _music_program_span(item, out_duration):
    """Audible portion of one music item without rewriting its EDL range."""
    if item.get("mute"):
        return None
    start = max(0.0, min(float(item.get("start") or 0.0), out_duration))
    end = max(0.0, min(float(item.get("end") or 0.0), out_duration))
    return (start, end) if end - start > 0.001 else None


def _music_on_final_frame(item, out_duration, fps=30.0):
    """Whether an unmuted item overlaps the program's final video frame.

    EDL music ranges are second-based while the picture has discrete frames.
    Testing overlap with the final frame (rather than float equality with the
    program boundary) keeps a two-decimal EDL honest at 24/30/60 fps.
    """
    span = _music_program_span(item, out_duration)
    if not span or out_duration <= 0.0:
        return False
    frame_start = max(0.0, out_duration - 1.0 / max(float(fps), 1.0))
    return span[0] < out_duration and span[1] > frame_start


def _music_render_span(item, out_duration, outro_s=0.0, fps=30.0):
    """Audio window needed for this render without changing the EDL.

    Only music that is actually sounding on the program's final frame may
    cross into a real end card. Its source phase stays continuous: the trim is
    one uninterrupted window from the item's ordinary start through the far
    edge of the card. Everything else remains clamped to picture time.
    """
    span = _music_program_span(item, out_duration)
    if not span:
        return None
    if outro_s > 0.0 and _music_on_final_frame(item, out_duration, fps):
        return span[0], out_duration + outro_s
    return span


def _music_carry_outro_s(edl, outro_s):
    """Card seconds available to music after honoring a program fade-out.

    A set_fades fade is an explicit whole-program instruction: picture and
    sound must both reach silence at the authored program boundary. The
    renderer's default card treatment may carry an ending score only when that
    instruction is absent.
    """
    try:
        fade_out = float(((edl or {}).get("effects") or {}).get(
            "fade_out_s") or 0.0)
    except (TypeError, ValueError):
        fade_out = 0.0
    return 0.0 if fade_out > 0.0 else max(0.0, float(outro_s or 0.0))


def music_tail_ext(edl, out_duration):
    """Rendered extension past picture time (intentionally always zero).

    Music may remain parked past the program in the workbench, but export and
    preview clocks are picture clocks.  The audio graph clamps its temporary
    mix window while the persisted EDL remains untouched.
    """
    return 0.0


def music_tail_current(meta, edl, out_duration):
    """Does this cached render use the current music-overhang policy?

    Only EDLs whose music outlives the program are busted: v1 rendered that
    overhang over generated black, while v2 clamps the mix to picture time.
    """
    if _music_overhang(edl, out_duration) <= 0.05:
        return True
    return ((meta or {}).get("tail_v") or 0) == config.MUSIC_TAIL_VERSION


def transitions_current(meta, edl):
    """Does this cached render predate scene-scoped transitions?

    Renders are cached by (project, variant, EDL VERSION), not by content, so
    a render-pipeline change is invisible to the cache — the same problem the
    end card had. Every render made before round 48 put a junction effect on
    EVERY cut, which on a silence-cut talking head is a full-screen effect
    every couple of seconds through one continuous shot. A real customer's
    preview is sitting in that cache right now; leaving it there means she
    keeps being served the broken video no matter what she does next.

    Only EDLs that actually carry a transition are ever busted — everything
    else keeps its cache, same grandfathering discipline as shaping_current
    and outro_current, and the same reason this is a named function rather
    than an inline comparison.
    """
    if not ((edl or {}).get("effects") or {}).get("transition"):
        return True
    return ((meta or {}).get("trans_v") or 0) == config.TRANSITION_VERSION


def camera_current(meta, edl, index=None):
    """May this render's pixels be spliced into (or reused for) a newer
    version's render without mixing two cameras in one video?

    True unless the EDL moves the camera — zooms, a screen takeover's push,
    an insert's Ken Burns motion, an aspect shift with its push — and the
    render predates config.CAMERA_VERSION. A pre-camera render with zooms
    has instant-step zoompan punches; stitching new sub-pixel eased windows
    into it would put both cameras in one preview until a full re-render.
    Only the splice/reuse path asks: a cached render served for its own
    version is self-consistent and keeps its cache.

    A v1 render (before cut hygiene) stays current when no zoom of this EDL
    sits near a program cut: camera.hold_through_cuts leaves every such zoom
    untouched, so v2 draws the same frames. `index` supplies the indexed
    camera cuts; where the render put a focus handoff depends on the
    source's first-frame origin, which the index does not keep, so every
    origin a render can use must leave the zooms untouched.
    """
    edl = edl or {}
    fx = edl.get("effects") or {}
    moves = bool(fx.get("zooms")) \
        or any(it.get("motion") for it in edl.get("inserts") or []) \
        or any(it.get("screen") for it in edl.get("overlays") or []) \
        or any(sh.get("zoom", True) for sh in fx.get("frame_shifts") or [])
    if not moves:
        return True
    cam_v = (meta or {}).get("cam_v") or 0
    if cam_v == config.CAMERA_VERSION:
        return True
    if cam_v != 1:
        return False
    try:
        zooms = list(fx.get("zooms") or [])
        stacks = stacked_card_windows(edl)
        if stacks and zooms:
            zooms = _zooms_outside(zooms, stacks)
        try:
            fps = float(((index or {}).get("video") or {}).get("fps")
                        or 30.0)
        except (TypeError, ValueError):
            fps = 30.0
        # The render places a focus handoff or an indexed camera cut on the
        # source's own first-frame origin (focus_handoff), which the index
        # does not record: every placement a render can choose is checked.
        return not any(
            camera.changed(zooms, camera_zooms(edl, index, origin=origin,
                                               zooms=zooms))
            for origin in (None, 0.0, 1.0 / max(fps, 1.0)))
    except Exception:
        return False


def block_clock_current(meta, edl):
    """May this render's picture be spliced into (or reused under new sound
    for) a newer version? True for a single-block programme (nothing about
    it changed) or a render on today's block clock (config.
    BLOCK_CLOCK_VERSION); an older multi-block render's cuts sit a fraction
    of a frame off the clock, so new pieces or new sound would drift from
    it. Only the splice/reuse path asks. A focus_track splits one kept
    span into several blocks, so it counts as multi-block."""
    edl = edl or {}
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    if len(edl.get("keep") or []) + len(edl.get("inserts") or []) < 2 \
            and not (frame or {}).get("focus_track") and not edl.get("overlays"):
        return True
    return ((meta or {}).get("clock_v") or 0) == config.BLOCK_CLOCK_VERSION


def captions_current(meta, edl):
    """May this render's caption pixels be spliced into (or reused for) a
    newer version's render?

    True unless the EDL burns transcript captions whose timing moved with
    config.CAPTION_TIMING_VERSION — a motion look (crisp reveals, lines that
    clear on cuts) or a design-v2 track (v1: over a program with a cut; v2:
    any, its cards keep names whole) — and the render predates it. Only the splice/reuse path asks, exactly like
    camera_current: a cached render served for its own version keeps its
    cache.
    """
    edl = edl or {}
    caps = edl.get("captions")
    if not (isinstance(caps, dict) and caps.get("mode") == "from_transcript"):
        return True
    cap_v = (meta or {}).get("cap_v") or 0
    if cap_v == config.CAPTION_TIMING_VERSION:
        return True
    if motion_captions.look_of(edl):
        return False
    if caps.get("design_version") != caplib.CAPTION_DESIGN_VERSION:
        return True
    if cap_v < 3:
        return False      # v2: name/noun-phrase-aware cards; v3: orphan pages joined
    return not caplib.program_cuts(Timeline(edl.get("keep") or [],
                                            edl.get("inserts") or [],
                                            edl.get("speed")))

def legibility_current(meta, edl):
    """Was this render's motion layer drawn with today's legibility pass?

    Only EDLs the motion engine draws on (motion items, or a motion caption
    look) can be stale: before config.LEGIBILITY_VERSION their light type
    sat on bright shirts with only a soft shadow, and secondary text could
    be too small to read on a phone. Same grandfathering discipline as
    transitions_current: everything else keeps its cache, and a missing
    stamp on such an EDL means the render predates the pass.
    """
    edl = edl or {}
    if not (edl.get("motion") or motion_captions.look_of(edl)):
        return True
    return ((meta or {}).get("legib_v") or 0) == config.LEGIBILITY_VERSION


def plate_current(meta, edl):
    """Were this render's caption plates drawn behind their text?

    Before config.CAPTION_PLATE_VERSION a premium caption plate was centred
    on the preset's anchor, not the style's own anchor_y, and a dictated
    caption line wider than the frame was cut by it (project 5574 v35, 9 Nov
    2026). Only EDLs whose captions those rules touch are stale."""
    if not caplib.plate_rule_applies(edl or {}):
        return True
    return ((meta or {}).get("plate_v") or 0) == config.CAPTION_PLATE_VERSION


def caption_tool_defects(edl, index, workdir, out_info, out_dur=None,
                         job_id=None):
    """caption_qc on the captions ASS this render burned, drawn again by the
    same libass at the output's size at every caption state: plates and
    shadows off their glyphs, glyphs cut by the frame, overlapping items.
    Runs with the other checks, after the asset row exists; [] when there is
    nothing to check or the check cannot run (never a render failure)."""
    edl = edl or {}
    if not edl.get("captions") or motion_captions.look_of(edl):
        return []
    try:
        import caption_qc
        W, H = int(out_info["width"]), int(out_info["height"])
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed") or [])
        if edl.get("motion"):
            video = (index or {}).get("video") or {}
            edl = json.loads(json.dumps(edl))
            motion_layer.fill_footprints(edl, *frame_dims(
                float(video.get("width") or 1920),
                float(video.get("height") or 1080),
                (edl.get("frame") or {}).get("ratio")), index=index, tl=tl)
        qdir = os.path.join(workdir, "caption_qc")
        os.makedirs(qdir, exist_ok=True)
        path = caplib.build_ass(edl, index, tl,
                                os.path.join(qdir, "captions.ass"),
                                play_res=(W, H))
        defects = caption_qc.check(path, W, H, qdir,
                                   fontsdir=caplib.FONTS_DIR,
                                   duration=out_dur)
    except Exception as exc:  # noqa: BLE001
        print(f"[render {job_id}] caption QC skipped: {str(exc)[:200]}",
              flush=True)
        return []
    if defects:
        print(f"[render {job_id}] CAPTION TOOL DEFECTS: "
              + "; ".join(f"{d['cause_key']} @{d['t']}s" for d in defects),
              flush=True)
    return defects


def carry_current(meta, edl):
    """Were this render's captions planned with today's caption plan (one
    reading path, worker/caption_carry.py)?

    Only transcript-caption EDLs with motion graphics, and EDLs with a
    phrase_build lockup (its words now land on their spoken onsets), can be
    stale: before config.CAPTION_CARRY_VERSION every caption under a muting
    graphic was hidden for its whole window (v1), captions ran under a
    graphic in a different text from the phrase it showed (v2), and words a
    graphic did not show were muted or set as micro bridge rows, and a
    card layout's captions sat on its seams (v3: transcript captions over
    picture cards are stamped too), and captions anchored inside a card
    left their anchor for the mouth or ran past its sides (v5). Same
    grandfathering discipline as legibility_current: everything else keeps
    its cache, and a missing stamp on such an EDL means the render predates
    the plan.
    """
    edl = edl or {}
    caps = edl.get("captions")
    lockup = any(isinstance(m, dict) and m.get("template") == "phrase_build"
                 for m in edl.get("motion") or [])
    cards = bool(((edl.get("effects") or {}) if isinstance(edl.get("effects"), dict)
                  else {}).get("picture_cards"))
    if not ((isinstance(caps, dict) and caps.get("mode") == "from_transcript"
             and (edl.get("motion") or cards)) or lockup):
        return True
    return ((meta or {}).get("carry_v") or 0) == config.CAPTION_CARRY_VERSION


def follow_current(meta, edl):
    """Was this render drawn with today's face-following crops and cards?

    Only EDLs that carry a follow path (Frame.follow, PictureCard.follow)
    can be stale: a render without the stamp was made by a pipeline that
    drew the static crop instead (an older lane validates the field away),
    and one with an older stamp drew another path. Same grandfathering
    discipline as carry_current: everything else keeps its cache."""
    edl = edl or {}
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    cards = ((edl.get("effects") or {}).get("picture_cards")) or []
    if not ((frame or {}).get("follow")
            or any(isinstance(c, dict) and (
                c.get("follow") or any(isinstance(p, dict) and p.get("follow")
                                       for p in c.get("panels") or []))
                for c in cards)):
        return True
    return ((meta or {}).get("follow_v") or 0) == config.FOLLOW_VERSION


def patch_clock(src_start, src_end, fps, origin=None):
    """(shift, enable_from, enable_to): where a repaint patch clip sits on
    the source clock the main trims read, and the window its overlay
    replaces — so patch frame k replaces the very source frame it was
    painted from.

    inpaint.build_patch snaps the window OUTWARD to the frame grid
    (floor(src_start * fps) / fps) and decodes from there: its frame 0 is the
    first source frame at or after that snapped start. The overlay used to
    shift the clip by the REQUESTED src_start (345.14 where frame 0 sat at
    345.1365), so every patch frame landed a few ms after its own source
    frame and overlay — which shows the latest secondary frame at or before
    each main frame — showed the PREVIOUS patch frame: the whole repainted
    window ran one frame late. At a camera cut inside the window, the crop
    and the picture cards (switched on the source's real cut) then framed
    the last frame of the old shot with the new shot's layout: Gates s15
    (4368, 6.72 s, patch over 1171.05-1175.63, cut 1174.882) and s23 (4356,
    25.36 s, patch over 345.14-349.47, cut 348.723) — the orphan frames no
    EDL edit could move.

    Here frame 0's time is computed on the main picture's own grid
    (origin + k / fps, origin = the picture's first-frame time, 0 when
    unknown) and the clip goes HALF a frame before it, so float rounding
    on either side cannot pick the neighbour; the enable window spans the
    same frames, half a frame either side. fps None/0 (a VFR or unknown
    picture) keeps the legacy placement."""
    ps, pe = float(src_start), float(src_end)
    try:
        fps = float(fps or 0.0)
    except (TypeError, ValueError):
        fps = 0.0
    if fps <= 0:
        return ps, ps, pe
    o = float(origin or 0.0)
    snapped = math.floor(ps * fps) / fps           # inpaint.build_patch
    end = math.ceil(pe * fps) / fps
    k0 = math.ceil((snapped - o) * fps - 1e-3)
    t0 = o + k0 / fps
    frames = max(1, int(round((end - snapped) * fps)))
    half = 0.5 / fps
    return t0 - half, t0 - half, t0 + frames / fps - half


def patch_clock_current(meta, edl):
    """Was this render's repainted window drawn on its own source frames
    (config.PATCH_CLOCK_VERSION, patch_clock)? Only EDLs that carry a
    repaint patch can be stale; everything else keeps its cache."""
    if not any(isinstance(p, dict) for p in (edl or {}).get("patches") or []):
        return True
    return ((meta or {}).get("patch_v") or 0) == config.PATCH_CLOCK_VERSION


def lost_effects_current(meta):
    """False for a film that went out without effects the encoder lost, when
    the graph has been made lighter since (config.GRAPH_MEMORY_VERSION): the
    same version, exported again, is drawn again with them."""
    meta = meta or {}
    if not any(isinstance(r, dict) and r.get("graph_failed")
               for r in meta.get("devices") or []):
        return True
    return ((meta.get("rules") or {}).get("GRAPH_MEMORY_VERSION")
            == config.GRAPH_MEMORY_VERSION)


def cards_current(meta, edl):
    """Was this render's layout drawn by today's cards and headline band
    (config.CARD_LAYOUT_VERSION)? Only EDLs that carry a picture card or a
    persistent headline can be stale; everything else keeps its cache."""
    import motion_templates
    cards = (((edl or {}).get("effects") or {}).get("picture_cards")) or []
    band = any(isinstance(m, dict) and motion_templates.persistent(m)
               for m in (edl or {}).get("motion") or [])
    if not band and not any(isinstance(c, dict) for c in cards):
        return True
    return ((meta or {}).get("card_v") or 0) == config.CARD_LAYOUT_VERSION


def matte_status_now(edl, index):
    """The person matte's status over the items of ``edl`` that use it
    (matte_track.matte_status: ready | partial | absent | unused | unknown).
    A read only: it never launches analysis."""
    try:
        return (matte_track.matte_status(edl, index or {}) or {}).get(
            "status") or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def analysis_current(meta, edl, index_of):
    """May a render drawn while its analysis was still measuring be served
    (or stitched from) again?

    A render stores the person matte's status it was drawn with
    (``matte_status``). Drawn ``partial`` or ``absent``, its matte devices
    and behind-subject words took their substitute in those windows; once
    the matte is measured, serving that render again (the cache) or copying
    its unchanged windows (a stitched preview) kept the substitute until a
    NEW version (the 1F review's sticky degradations). Such a render is
    current only while the matte has not improved. ``index_of()`` returns
    the index, read only when needed."""
    st = (meta or {}).get("matte_status")
    if st not in ("partial", "absent"):
        return True
    try:
        now = matte_status_now(edl, index_of() or {})
    except Exception:  # noqa: BLE001 — the cache is a fine answer
        return True
    if now == "ready":
        return False
    return not (st == "absent" and now == "partial")


def look_current(meta):
    """May new pieces be spliced into this cached render (stitched preview)?

    Only when it was drawn with today's picture look (config.
    RENDER_LOOK_VERSION). An absent stamp predates the stamp and is a
    different look. Serving or reusing a whole old render is unaffected.
    """
    return ((meta or {}).get("look_v") or 0) == config.RENDER_LOOK_VERSION


def finish_current(asset, variant):
    """Does this cached render carry today's export finishing (config.
    FINISH_VERSION: the rate ceiling, the de-click edges, same-shot block
    tails)?

    Only FINALS are ever busted, and only those whose stored size runs over
    today's ceiling (final_rate_cap_kbps at the asset's own size and rate,
    with 10% slack for the sound track and the container): the 100+ MB
    exports the ceiling exists for. Every other render keeps its cache — an
    absent stamp on a small final is grandfathered, like outro_current's
    previews."""
    if variant != "final":
        return True
    asset = asset or {}
    if ((asset.get("meta") or {}).get("finish_v") or 0) >= \
            config.FINISH_VERSION:
        return True
    try:
        cap = final_rate_cap_kbps(int(asset["width"]), int(asset["height"]),
                                  float(asset.get("fps") or 30.0))
        kbps = float(asset["bytes"]) * 8.0 / 1000.0 / float(
            asset["duration_s"])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return True
    return cap is None or kbps <= cap * 1.1


def watermark_font_path():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "fonts", "PlusJakartaSans-ExtraBold.ttf")
    return p if os.path.exists(p) else None


def wants_watermark(variant, is_paid, settings=None):
    """Should THIS render carry the free-tier mark?

    Finals only (a preview is a working artefact, not the thing the user
    keeps), and only when the user has no paid plan. Also requires both the
    robot and the wordmark font to be present: half a watermark — a robot
    with no text, or text in a fallback font that is not the site's — would
    be worse than none, so a missing asset means no mark at all rather than
    a degraded one.

    `settings` are the admin panel's live toggles (db.video_settings):
      enabled — master switch, off means nobody is marked.
      force   — mark EVERY final, paid included. This exists because the
                owner of the product is on a paid plan and therefore cannot
                see the feature on their own exports; without it the only
                way to check the mark is to register a throwaway account.
                It overrides the plan check, NOT the master switch.
    When settings is None the config default stands, so a worker that cannot
    reach the table still behaves sensibly.
    """
    s = settings or {"enabled": config.WATERMARK_ENABLED, "force": False,
                     "scene_top": False, "lower": False}
    if variant != "final" or not s.get("enabled"):
        return False
    if is_paid and not s.get("force"):
        return False
    return bool(robot_path() and watermark_font_path())


def watermark_version(variant, is_paid, settings=None):
    """The `wm_v` stamp for a render: the version burned in, or 0 for none.
    0 is a real answer ("this file carries no mark"), never "unknown"."""
    return (config.WATERMARK_VERSION
            if wants_watermark(variant, is_paid, settings) else 0)


def watermark_position(settings=None):
    """The cache stamp for the admin-selected placement.

    "scene" means scene-aware when the render has an eligible horizontal
    picture inside a 9:16 padded frame; every other layout falls back to the
    normal frame corner. "lower" keeps the same horizontal alignment as that
    corner and adds a little vertical space. Keeping the selected mode in
    metadata makes a live admin flip invalidate the previously rendered final
    in either direction.
    """
    s = settings or {}
    if s.get("scene_top"):
        return "scene"
    if s.get("lower"):
        return "lower"
    return "frame"


def watermark_current(meta, variant, is_paid, settings=None):
    """Does this cached render carry the mark THIS user should have now?

    The upgrade path is the whole point. A free user exports (wm_v=1), pays,
    and downloads again: without this the cached marked file is served
    forever and they are still looking at the watermark they just paid to
    remove. It busts downward too — a lapsed subscriber's clean export
    re-encodes with the mark.

    An ABSENT stamp means 0, matching outro_current: renders predating the
    feature carry no mark, which is correct for a paid user and stale for a
    free one, so only free users re-encode.
    """
    want = watermark_version(variant, is_paid, settings)
    if ((meta or {}).get("wm_v") or 0) != want:
        return False
    if not want:
        return True
    return ((meta or {}).get("wm_p") or "frame") == \
        watermark_position(settings)


# watermark_anchor_y's answer for an EDL whose own layout occupies the brand
# slot (laid out before v7): the v6 corner, top 6% / right 10% of the short
# side, the place that layout was designed around.
WATERMARK_CORNER = "corner"


def watermark_feed(W, H):
    """A vertical-feed frame (9:16 and taller): the Shorts/TikTok/Reels
    player draws its controls over the top of it, so the mark takes the
    brand slot below them."""
    return float(H) / max(1.0, float(W)) >= config.WATERMARK_FEED_ASPECT


def watermark_corner(W, H):
    """(right, top) px of the v6 corner: the ink's right edge 10% of the
    short side in, its top 6% down. The mark's place on 16:9, 1:1 and 4:5
    (no feed chrome over those pictures) and on a legacy layout."""
    margin_x = max(10, int(round(min(W, H) * config.WATERMARK_MARGIN_X_FRAC)))
    return (int(W) - margin_x,
            max(10, int(round(H * config.WATERMARK_MARGIN_Y_FRAC))))


def watermark_slot(W, H):
    """(right, top) px of the mark's ink on a W x H output: the BRAND SLOT
    on a vertical feed (v7: top 12.5% of the height, right edge 9.5% of
    the width in -- the first clear band under the platforms' top controls,
    the same place on every short), the v6 corner elsewhere."""
    if not watermark_feed(W, H):
        return watermark_corner(W, H)
    return (int(W) - max(10, int(round(W * config.WATERMARK_SLOT_RIGHT_FRAC))),
            max(10, int(round(H * config.WATERMARK_SLOT_TOP_FRAC))))


def watermark_anchor_y(edl, src_w, src_h, W, H, settings=None):
    """Where this render's mark goes when it is not the brand slot: a top
    edge in px (the admin's lower and scene placements), WATERMARK_CORNER
    (a legacy layout, below), or None -- the slot.

    Lower is a pure Y-axis move, preserving the established X (the mark's
    right edge). The scene-aware position is intentionally narrow: a
    horizontal main picture contained inside a 9:16 `pad`/`pad_blur` output.
    In that layout fit_fractions gives the exact foreground rectangle emitted
    by frame_fit_filter, so the mark sits just inside the scene's top edge
    rather than high in the portrait bars/backdrop. Crop layouts already fill
    the frame and all other ratios retain the established position.

    The slot is fixed: every layout written since v7 keeps clear of it
    (keepout.watermark_zone). An EDL laid out before it -- a band headline
    under the old corner, a card whose top edge crosses the slot, a graphic
    placed there (keepout.slot_occupied) -- keeps the v6 corner it was
    designed around, so a re-export never burns the mark over its type.
    """
    position = watermark_position(settings)
    _right, slot_top = watermark_slot(W, H)
    if position == "lower":
        return slot_top + max(10, int(round(H * config.WATERMARK_LOWER_STEP_FRAC)))
    if position == "scene":
        top = _watermark_scene_top(edl, src_w, src_h, W, H)
        if top is not None:
            return top
    if watermark_feed(W, H):
        try:
            import keepout
            if keepout.slot_occupied(edl, W, H):
                return WATERMARK_CORNER
        except Exception:  # noqa: BLE001 -- unmeasurable: the slot
            pass
    return None


def _watermark_scene_top(edl, src_w, src_h, W, H):
    frame = (edl or {}).get("frame") or {}
    if frame.get("ratio") != "9:16" or (not frame.get("picture") and
            frame.get("mode") not in ("pad", "pad_blur")):
        return None
    try:
        if float(src_w) <= float(src_h) and not frame.get("picture"):
            return None
        _src, dest = picture_mapping(src_w, src_h, W, H, frame.get("mode"),
                                    picture=frame.get("picture"))
        y0, y1 = dest[1], dest[3]
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if y0 <= 0.0 or y1 >= 1.0:
        return None
    content_top = int(round(y0 * H))
    content_bottom = int(round(y1 * H))
    content_h = max(1, content_bottom - content_top)
    ink = watermark_geometry(W, H)["ink"]
    mark_h = ink[3] - ink[1]
    inset = max(10, int(round(content_h * config.WATERMARK_SCENE_INSET_FRAC)))
    return max(content_top, min(content_top + inset,
                                content_bottom - mark_h - 10))


def watermark_geometry(W, H, anchor_y=None):
    """Pixel geometry of the mark on a W x H output (brandmark.layout): {
      "ink": [x0, y0, x1, y1]  the type and the robot (no shade),
      "image": [x, y, w, h]    where the overlay image is laid,
      "rx", "ry", "rw", "rh"   the robot as drawn,
      "rows"                   each line's ink box,
      "right", "top"           the ink's right edge and top}.
    One function, so the overlay, keepout.watermark_zone (the box every
    layout keeps clear) and render_qc's crop can never drift apart.

    Top-RIGHT since v6 (the sponsor-mark signature); in the BRAND SLOT on a
    vertical feed since v7 (watermark_slot: below the platforms' top
    controls, the same place on every short). ``anchor_y``
    (watermark_anchor_y): a top in px moves only the top (the lower and
    scene placements); WATERMARK_CORNER puts it in the v6 corner."""
    if anchor_y == WATERMARK_CORNER:
        right, top = watermark_corner(W, H)
    else:
        right, top = watermark_slot(W, H)
        if anchor_y is not None:
            top = max(0, int(round(float(anchor_y))))
    import brandmark
    g = brandmark.layout(int(W), int(H), right=right, top=top)
    rx, ry, rw, rh = g["robot"]
    return {"ink": g["ink"], "image": g["image"], "rows": g["rows"],
            "rx": rx, "ry": ry, "rw": rw, "rh": rh,
            "right": right, "top": top, "margin_x": int(W) - right}


def watermark_image(workdir, W, H):
    """The mark as an RGBA image for this output (brandmark.render), written
    once into ``workdir``; None when it cannot be drawn (the render then
    goes out unmarked rather than failing — the endcard_path() contract)."""
    try:
        import brandmark
        return brandmark.image_path(int(H), workdir)
    except Exception as e:  # noqa: BLE001 — a cosmetic asset never fails a render
        print(f"[render] watermark image could not be drawn ({str(e)[:160]}) "
              "— rendering without it", flush=True)
        return None


def adaptive_ink_pass(out_path, workdir, W, H, fps, program_s, anchor_y=None):
    """The mark's dark ink where the picture under it is bright (owner, 16 Nov
    2026: "when the video is white it appears in black"): the finished export's
    brightness under the mark is read back through the white mark it carries
    (brandmark.ink_levels with the drawn image taken out), and only when some
    stretch is bright (brandmark.ink_spans: hysteresis, a minimum hold) is the
    programme laid again with the dark twin cross-faded over those stretches;
    the sound is copied, the end card untouched. Returns the dark spans. A
    fault keeps the export exactly as it was."""
    try:
        import numpy as np
        import brandmark
        g = watermark_geometry(W, H, anchor_y)
        under = np.asarray(brandmark.render(int(W), int(H)))
        spans = brandmark.ink_spans(brandmark.ink_levels(
            out_path, int(W), int(H), fps, ff="ffmpeg", until_s=program_s,
            geometry=g, under=under), fps)
        spans = [(a, min(b, float(program_s))) for a, b in spans if a < float(program_s) - 0.05]
        if not spans:
            return []
        dark = brandmark.image_path(int(H), workdir, dark=True)
        x, y = g["image"][0], g["image"][1]
        parts = brandmark.ink_parts("0:v", "vout", None, 1, x, y, spans)
        tmp = out_path + ".ink.mp4"
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", out_path, "-loop", "1",
               "-t", f"{float(program_s) + 5.0:.3f}", "-r", f"{fps:.3f}",
               "-i", dark, "-filter_complex", ";".join(parts),
               "-map", "[vout]", "-map", "0:a?", *final_video_encode(W, H, fps),
               "-c:a", "copy", "-movflags", "+faststart", tmp]
        subprocess.run(cmd, check=True, capture_output=True, timeout=3600)
        os.replace(tmp, out_path)
        return spans
    except Exception as e:  # noqa: BLE001 — the white mark stands
        print(f"[render] adaptive mark ink skipped ({str(e)[:160]})", flush=True)
        try:
            os.remove(out_path + ".ink.mp4")
        except OSError:
            pass
        return []


def watermark_opaque_mask(W, H, anchor_y=None):
    """A W x H bool mask of the pixels the mark covers FULLY (its image's
    alpha 255: the type's and the robot's cores). Whatever any stage drew
    under it, a marked frame shows the mark's own colour there — what the
    brand-integrity checks compare."""
    import numpy as np
    import brandmark
    g = watermark_geometry(W, H, anchor_y)
    a = np.asarray(brandmark.render(int(W), int(H)))[..., 3] == 255
    m = np.zeros((int(H), int(W)), bool)
    x, y = g["image"][0], g["image"][1]
    h, w = a.shape
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(int(W), x + w), min(int(H), y + h)
    m[y0:y1, x0:x1] = a[y0 - y:y1 - y, x0 - x:x1 - x]
    return m


def build_watermark_ass(path, out_duration_s, W, H, anchor_y=None):
    """Retired with v6: the mark's type is drawn into its image
    (brandmark.render), so there is no libass layer. Kept, returning None,
    for callers that still ask."""
    return None


def _watermark_parts(vlabel, out_label, mark_idx, wm_ass_path, W, H,
                     anchor_y=None):
    """Filtergraph for the corner mark: its image (watermark_image, the
    type, the robot and their soft shade in one RGBA picture) laid at the
    top-right by one overlay. ``wm_ass_path`` is ignored (v5's libass text
    layer; v6 draws its type into the image).

    Applied to the PROGRAM stream before the end card is concatenated, so the
    mark never lands on the card (which is already branded).
    """
    g = watermark_geometry(W, H, anchor_y)
    x, y = g["image"][0], g["image"][1]
    # shortest=1 is load-bearing: the mark is a LOOPED still, so with
    # overlay's default shortest=0 ("do not end when the shortest input
    # ends") the filter keeps emitting frames forever after the programme
    # finishes and ffmpeg encodes into the void. That is not theoretical --
    # it hung a real export at 89% for 8 minutes with a healthy heartbeat,
    # which looks exactly like "slow" and never ends. The main stream drives
    # the length; the input is ALSO bounded with -t as a second line of
    # defence, generously, so it can never be the shorter one and truncate.
    return [f"[{mark_idx}:v]format=rgba[wmbot]",
            f"[{vlabel}][wmbot]overlay={x}:{y}:"
            f"format=auto:shortest=1[{out_label}]"]


def sfx_source(key, fetch):
    """Local path for an sfx item's audio — every key is a bucket object.

    The bundled `sfx:` scheme is gone: its 18 sounds were copied to R2
    under legacy-sfx/ and every EDL row rewritten to those plain storage
    keys (2026-08-08), so this is the same one-door wiring as
    music_source."""
    return fetch(key)


def music_source(key, fetch):
    """Local path for a music item's audio — every key is a bucket object.

    The bundled `library:` scheme is gone: its 24 tracks were copied to R2
    under legacy-music/ and every EDL row in the database was rewritten to
    those plain storage keys (2026-08-08), so the render path has exactly
    one kind of music reference again."""
    return fetch(key)


def focus_handoff(edge, src_fps, origin, out_fps=None):
    """Where an INTERNAL focus_track edge splits the local render blocks, on
    the clock ffmpeg's trim reads.

    The edge names the first frame of the new composition: frame
    n = round(edge * fps), because a shot cut is PySceneDetect's frame index
    over the frame rate, rounded to 0.01 s. That frame sits at
    origin + n / fps, where origin is the picture's first-frame time on the
    trim clock — 0 on most downloads, one frame on ffmpeg/x264 encodes whose
    B-frame delay starts the video a frame after the audio. The split goes
    HALF a frame before it, so neither neighbour can land on the wrong side
    of a rounded edge or a 3-decimal trim.

    Until Oct 2026 every edge moved one frame later instead. That was right
    only for one-frame-origin files (project 642); on a zero-origin source the
    first new-shot frame kept the OLD crop — the judged Elon showcase flash, a
    misframed Rogan wide for one frame at the 138.04 cut. origin None (VFR,
    or unknown) keeps that legacy rule."""
    if origin is None or not src_fps or src_fps <= 0:
        return edge + 1.0 / max(float(out_fps or src_fps or 30.0), 1.0)
    fps = float(src_fps)
    return float(origin) + (round(float(edge) * fps) - 0.5) / fps


# A focus_track edge this close (source frames) to a keep edge, with no
# indexed camera cut as close, stands for that keep edge.
HANDOFF_JOIN_FRAMES = 1.5


def _indexed_cut_near(index, t, reach):
    """The indexed camera cut nearest SOURCE second t within reach, or None."""
    best = None
    for shot in (index or {}).get("shots") or []:
        try:
            c = float(shot["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if c > 0.0 and abs(c - float(t)) <= reach and \
                (best is None or abs(c - float(t)) < abs(best - float(t))):
            best = c
    return best


def composition_edge(edge, keep, index, src_fps):
    """What a focus_track edge stands for: ("cut", c) an indexed camera cut
    within HANDOFF_JOIN_FRAMES of it, ("join", k) else a keep edge that
    close, else ("edge", edge).

    focus_handoff reads an edge as a MEASURED camera cut (the new shot's
    frame index over the frame rate) and splits the render block half a
    frame before that frame — right for a cut the index measured, so a
    near indexed cut is the edge the handoff is computed from. An edge with
    no indexed cut near it is no measurement: it is where the editor (or
    auto_reframe) switched the crop, and when a keep edge sits that close,
    the keep edge is the cut it means — the programme's blocks already
    change there, and the crop switches with them. Splitting on the rounded
    frame instead gave the last frame before the join the NEXT composition
    and released the zoom held to it a frame early: the judged Elon pop at
    21.888 s (focus edge 152.63 on a keep join at 152.63, the source's own
    cut a frame later at 152.653, an index with no shots). Keep joins are
    known cuts whether or not the index has shots.

    One exception, only where the index carries NO shot list (shot
    detection never ran, so a measured cut cannot be told from an edit): a
    SOURCE-CONTIGUOUS join whose edge names a frame (_names_a_frame) is
    read as the measured cut it was written from (the 138.04 join, the
    first Rogan frame 2 ms before it). With a shot list, an edge with no
    indexed cut near it is editorial wherever it sits; and a join that
    skips source time is the programme's cut whatever the edge's digits —
    the measured handoff there gave the last frame before it the next
    composition (an edge at 10.07 on 30 fps footage split [10.05, 10.07])."""
    try:
        fps = float(src_fps or 30.0)
        edge = float(edge)
    except (TypeError, ValueError):
        return "edge", edge
    fps = fps if fps > 0 else 30.0
    reach = HANDOFF_JOIN_FRAMES / fps + 1e-9
    cut = _indexed_cut_near(index, edge, reach)
    if cut is not None:
        return "cut", cut
    spans = [(float(s), float(e)) for s, e in keep or []]
    best = None
    for s, e in spans:
        for k in (s, e):
            if abs(k - edge) <= reach and (best is None or
                                           abs(k - edge) < abs(best - edge)):
                best = k
    if best is None:
        return "edge", edge
    if not (index or {}).get("shots") and _names_a_frame(edge, fps) and \
            any(abs(e - best) <= 1e-6 for _s, e in spans) and \
            any(abs(s - best) <= 1e-6 for s, _e in spans):
        return "edge", edge
    return "join", best


def _names_a_frame(edge, fps):
    """True when ``edge`` is a frame's time rounded to the hundredth — what
    a shot cut written from a measured frame index looks like (138.04 for
    the frame at 138.0379): on a source-contiguous join of an index with no
    shot list such an edge keeps the measured handoff (the judged Elon
    flash at the 138.04 join, where the first Rogan frame sat 2 ms before
    the join). 152.63 names no frame at 29.97 fps (the nearest sit 11 and
    23 ms away): it is an editorial edge, and the join it sits on is the
    cut. About a third of all hundredths name a frame at ~30 fps, which is
    why the test is confined to that one ambiguous case."""
    n = round(float(edge) * float(fps))
    return abs(n / float(fps) - float(edge)) <= 0.0051


def composition_join(edge, keep, index, src_fps):
    """The keep edge a focus_track edge stands for (composition_edge), or
    None when it splits a block on a measured handoff."""
    kind, value = composition_edge(edge, keep, index, src_fps)
    return value if kind == "join" else None


def composition_handoff(edge, keep, index, src_fps, origin, out_fps=None):
    """Where a focus_track edge splits the local render blocks
    (focus_handoff of what it stands for), or None when it stands for a
    keep edge (composition_edge) and adds no split."""
    kind, value = composition_edge(edge, keep, index, src_fps)
    if kind == "join":
        return None
    return focus_handoff(value, src_fps, origin, out_fps)


def _internal_focus_edges(edl):
    frame = (edl or {}).get("frame")
    if not isinstance(frame, dict):
        return []
    edges = set()
    for sp in frame.get("focus_track") or []:
        if not isinstance(sp, dict):
            continue
        for key in ("t0", "t1"):
            try:
                edges.add(float(sp[key]))
            except (KeyError, TypeError, ValueError):
                continue
    return sorted(edges)[1:-1]


def block_span_edges(edl, tl):
    """SOURCE seconds, beyond follow.edges, where what a block draws changes
    inside a kept span: each picture of a blurred fill (photo_fill spans) and
    a source card's re-aim (source_track) or cut step inside its window.

    A block is drawn with the span holding its midpoint, so the render splits
    its blocks on these exactly as on a follow edge. Unsplit, a span no
    block's midpoint fell in drew nothing: p5537, three tall photos in one
    kept span, one block with its midpoint at 15 s, no fill on any of them
    while the device said "full". The card window's own edges are split by
    the card itself."""
    out = set()
    for it in photo_craft.fill_items(edl):
        for sp in it.get("spans") or []:
            for key in ("t0", "t1"):
                try:
                    out.add(float(sp[key]))
                except (KeyError, TypeError, ValueError):
                    continue
    for card in ((edl or {}).get("effects") or {}).get("picture_cards") or []:
        if not isinstance(card, dict) or not picture_cards.source_fed(card):
            continue
        bounds = []
        for key in ("start", "end"):
            try:
                src_t = tl.out_to_src(float(card[key])) if tl else None
            except (KeyError, TypeError, ValueError):
                src_t = None
            if src_t is not None:
                bounds.append(float(src_t))
        for sp in (card.get("source_track") or []) + \
                (card.get("cut_steps") or []):
            for key in ("t0", "t1"):
                try:
                    t = float(sp[key])
                except (KeyError, TypeError, ValueError):
                    continue
                if all(abs(t - b) > 0.05 for b in bounds):
                    out.add(t)
    return out


def handoff_affected(edl, index):
    """True when composition_edge moves a crop switch of this EDL: an
    internal focus_track edge stands for a keep edge or for an indexed cut
    it is not exactly on, and the handoff the render used before (on any
    first-frame origin) differs and fell inside a kept span — a sliver
    block, or a camera cut, a frame off."""
    edges = _internal_focus_edges(edl)
    if not edges:
        return False
    keep = [(float(s), float(e)) for s, e in (edl or {}).get("keep") or []]
    try:
        fps = float(((index or {}).get("video") or {}).get("fps") or 30.0)
    except (TypeError, ValueError):
        fps = 30.0
    fps = fps if fps > 0 else 30.0

    def inside(h):
        return h is not None and any(s + 1e-3 < h < e - 1e-3 for s, e in keep)
    for edge in edges:
        kind, _value = composition_edge(edge, keep, index, fps)
        if kind == "edge":
            continue
        for origin in (None, 0.0, 1.0 / fps):
            old = focus_handoff(edge, fps, origin, fps)
            new = composition_handoff(edge, keep, index, fps, origin, fps)
            if (new is None or abs(new - old) > 1e-6) and \
                    (inside(old) or inside(new)):
                return True
    return False


def handoff_may_matter(edl):
    """Cheap pre-check (no index): an internal focus_track edge sits near a
    keep edge, so handoff_current needs the index to decide. "Near" is
    HANDOFF_JOIN_FRAMES at the lowest frame rate a source plausibly has
    (10 fps: 0.15 s) — composition_edge's reach grows as the rate falls, and
    a tighter pre-check served a stale cache for a 15 fps screen recording
    whose edge sat 0.08 s before its join."""
    edges = _internal_focus_edges(edl)
    keep = [(float(s), float(e)) for s, e in (edl or {}).get("keep") or []]
    reach = HANDOFF_JOIN_FRAMES / 10.0 + 1e-9
    return any(abs(k - t) <= reach for t in edges for s, e in keep
               for k in (s, e))


def handoff_current(meta, edl, index):
    """Was this render's crop switched on today's composition joins?
    True unless handoff_affected(edl, index) and the render predates
    config.HANDOFF_VERSION (its last frame before such a join showed the
    next shot's crop, and a zoom held to the join released a frame early).
    Everything else keeps its cache."""
    if not handoff_affected(edl, index):
        return True
    return ((meta or {}).get("handoff_v") or 0) == config.HANDOFF_VERSION


def _keep_layout_tags(parts, mark, in_label, out_label, uid, fps):
    """Wrap the stage appended to ``parts`` since ``mark`` (``in_label`` ->
    ``out_label``) so its frames keep the layout tags of the frames that
    entered it (picture_cards.LAYOUT_TAG_KEY). zoompan and tmix rebuild
    their frames without the source frame's metadata, so a source-fed card
    downstream would find no frame of its run. Both sides are put on one
    frame grid (the clock zoompan's output already runs on) and the stage's
    output is laid, opaque, over the tagged frames: identical pixels, the
    entering frame's tags. Only used when such a card exists."""
    stage = parts[mark:]
    del parts[mark:]
    grid = f"settb=AVTB,setpts=N/{float(fps):.6f}/TB"
    parts.append(f"[{in_label}]{grid},split[lt{uid}k][lt{uid}w]")
    parts.extend(p.replace(f"[{in_label}]", f"[lt{uid}w]") for p in stage)
    parts.append(f"[{out_label}]{grid}[lt{uid}d]")
    parts.append(f"[lt{uid}k][lt{uid}d]overlay=0:0:eof_action=pass[lt{uid}o]")
    return f"lt{uid}o"


def _zooms_outside(zooms, windows):
    """``zooms`` with every program window in ``windows`` cut out of them.
    The pieces either side keep the visible motion (stitch's proof clipper
    samples a cut eased curve as a path; a punch cut after its snap stays
    punched in), and a piece under 0.2 s is dropped. The camera switches
    off on the stacked card's own edge, where the picture changes anyway."""
    out = []
    for z in zooms:
        pieces = [z]
        for a, b in sorted(windows):
            kept = []
            for piece in pieces:
                s, e = float(piece["start"]), float(piece["end"])
                if min(b, e) - max(a, s) <= 1e-3:
                    kept.append(piece)
                    continue
                kept.extend(stitch._clip_program_zooms([piece], 0.0, a))
                kept.extend({**q, "start": round(q["start"] + b, 3),
                             "end": round(q["end"] + b, 3)}
                            for q in stitch._clip_program_zooms(
                                [piece], b, e + 1.0))
            pieces = kept
        out.extend(pieces)
    return out


def _render_junctions(edl, index, blk_tags):
    """transition_junctions on the RENDER blocks. Pieces of one kept segment
    (split at a focus or picture-card edge) are one EDL block: the junction
    between them is never a cut. With no split this is exactly
    transition_junctions(edl, index, n_blocks=len(blk_tags))."""
    groups = []
    for k, tag in enumerate(blk_tags):
        if not groups:
            groups.append(0)
        elif tag[0] == "seg" and tag == blk_tags[k - 1]:
            groups.append(groups[-1])
        else:
            groups.append(groups[-1] + 1)
    n_groups = (groups[-1] + 1) if groups else 0
    if n_groups == len(blk_tags):
        return transition_junctions(edl, index, n_blocks=len(blk_tags))
    real = transition_junctions(edl, index, n_blocks=n_groups)
    return {k for k in range(len(blk_tags) - 1)
            if groups[k] != groups[k + 1] and groups[k] in real}


def _fx_picture_stage(stage, parts, vlabel, fx_plan, card_runs, fps):
    """fxgraph.apply_stage for a stage UPSTREAM of the picture cards: when a
    source-fed card exists its frames must keep their layout tags, so the
    stage is wrapped like stylize is (_keep_layout_tags). No items: no
    filters, ``vlabel`` unchanged."""
    mark = len(parts)
    out = fxgraph.apply_stage(stage, parts, vlabel, fx_plan)
    # Only a stage whose compilers rebuild frames (zoompan, tmix: their
    # output loses the tags) is wrapped — as stylize wraps only shake and
    # motion_blur. The wrapper re-stamps the whole program on its own grid,
    # which moved a t-gated graphic by a frame on the Jobs showcase (Wave 0
    # integration); fxprims composites keep the entering frame and its tags.
    if out != vlabel and card_runs \
            and not fxgraph.stage_keeps_frame_tags(stage, fx_plan):
        out = _keep_layout_tags(parts, mark, vlabel, out, f"fx{stage[0]}",
                                fps)
    return out


def _fx_cuts(order, keep, edl_keep, blk_frames):
    """[(k, cut_frame, frames_before, frames_after)] for every real cut
    between render blocks k and k+1 on the block clock. Pieces of one kept
    span (focus, follow or card splits) are not cuts."""
    if not blk_frames:
        return []
    ek = [(float(a), float(b)) for a, b in edl_keep or []]

    def origin(kind, idx):
        if kind != "seg":
            return ("ins", idx)
        s_, e_ = keep[idx]
        for j, (a, b) in enumerate(ek):
            if a - 1e-6 <= s_ and e_ <= b + 1e-6:
                return ("seg", j)
        return ("local", s_)

    cuts, acc = [], 0
    for k in range(len(order) - 1):
        ka, ia, _l = order[k]
        kb, ib, _l = order[k + 1]
        na, nb = blk_frames.get((ka, ia)), blk_frames.get((kb, ib))
        if na is None or nb is None:
            return []
        acc += na
        oa, ob = origin(ka, ia), origin(kb, ib)
        if oa == ob and oa[0] == "seg":
            continue
        cuts.append((k, acc, na, nb))
    return cuts


# Junction windows laid over the program each cost a full program of padding:
# fxprims.repad keeps a branch in step with the program by generating its
# frames ahead of the window, so N windows push N * (frames before each) black
# W x H frames through N overlays. Below this, that is nothing. p5520's 82
# dissolves on a 348 s slideshow took 505 s, 350 of them in the kernel.
WEAVE_MIN_WINDOWS = 4

# Kept blocks that draw the same picture share one picture chain from this
# many blocks on (renderer.build_filtergraph's _shared_picture): each chain
# keeps its frame pools for the whole render, so per-block chains made peak
# memory grow with the number of cuts (p6311: 156 spans, 2.4-2.8 GB, OOM).
# Below it a programme's graph is the per-block one, byte for byte.
SHARED_PICTURE_MIN_BLOCKS = 8
# Junctions drawn through one shared chain (fxgraph.batch_junctions) read one
# frame ahead, which decodes the next block to its end and holds every frame of
# it. Drawn alone, each junction keeps pools worth about this many frames
# (130 MB at 4K). Whichever holds less is used: 13 dissolves between 3-6 s
# clips of 4K60 took 13.5 GB shared and 5 GB alone (job 146085, p6848, #2658);
# 135 dissolves between jump cuts stay shared (p6311).
JUNCTION_POOL_FRAMES = 11

# A still overlay shown at least this long is fed only while it changes (its
# fade in, its fade out); the overlay repeats the last frame between them. Fed
# as a stream of its window's length it made ffmpeg decode the programme far
# ahead of it and hold the frames: a 51 s logo over a 55 s film of 4K60 clips
# went past 14 GB and 3.5 GB without the stream, same picture (job 146092,
# p6848, #2658).
HELD_STILL_MIN_S = 2.0


# A scale filter starts one thread per core for itself, on top of the graph's
# pool, and keeps them for the life of the graph: 300 scalers measured 4,537
# threads on a 15-core Mac. Past the process's limit (6,144 here; a box slot's
# PidsLimit is 4,096) a scaler fails to start on its first frame, its block
# comes out empty and ffmpeg still exits 0: p5520 lost the last 16 s of its
# picture, with the sound running on. Under this budget nothing changes.
FILTER_THREAD_BUDGET = 1500


def _filter_thread_args(graph):
    """ffmpeg's -filter_complex_threads for a graph with many scalers: the
    most each filter may take with the whole graph inside the budget."""
    text = graph if isinstance(graph, str) else str(graph)
    scalers = (text.count("scale=") - text.count("threads=1")
               + text.count("format=yuva420p") + text.count("format=gray"))
    cores = (os.cpu_count() or 8) + 1
    if scalers * cores <= FILTER_THREAD_BUDGET:
        return []
    return ["-filter_complex_threads",
            str(max(1, FILTER_THREAD_BUDGET // max(1, scalers)))]


def _require_whole_picture(path, expected_s):
    """A picture track that stops short of its own sound is a failed render,
    whatever ffmpeg's exit code said: the container's length is the sound's,
    so nothing downstream would notice. A program that runs out with BOTH
    tracks (an old EDL's keep past the source's real end) is only shorter, and
    fails nothing: that render succeeded before this check existed."""
    info = media.probe(path)
    have = info.get("video_duration")
    whole = min(float(expected_s), float(info.get("duration") or expected_s))
    if have is not None and float(have) < whole - 1.0:
        raise media.MediaError(
            f"the render's picture stops at {float(have):.1f}s of "
            f"{float(expected_s):.1f}s")


def _weaves_windows(windows, pm, card_runs):
    """Weave this render's junction windows instead of overlaying them? Not
    when the matte's own program runs beside the picture, and not on a card
    program: an overlay keeps each entering frame and its layout tags."""
    return len(windows) >= WEAVE_MIN_WINDOWS and pm is None and not card_runs


def _weave_windows(parts, blocks, frames, windows, fps):
    """Build [vc] and [ac] with each compiled junction window IN the picture.

    ``frames``: each block's frame count. ``windows``: [(cut, h, label, k)],
    the window replacing the last h frames of block k and the first h of
    block k+1. Each block's picture becomes the end of the window before it,
    what is left of its own frames, and the start of the window after it:
    the same number of frames, so it pairs with its own sound in the one
    concat the plain program uses, and the work grows with the frames shown,
    not with windows times frames.

    Picture and sound stay in ONE concat on purpose. In two, the sound runs
    ahead of a slow picture chain, and at the source's end ffmpeg 8 closed
    the picture with the frames it still held: 32 s of a 348 s film gone,
    every last block empty, exit code 0."""
    by_k = {int(w[3]): w for w in windows}
    halves = {}
    for k, (_cut, h, label, *_rest) in by_k.items():
        h = int(h)
        parts.append(f"[{label}]split[fxw{k}p][fxw{k}n]")
        parts.append(f"[fxw{k}p]trim=end_frame={h},setpts=PTS-STARTPTS"
                     f"[fxw{k}a]")
        parts.append(f"[fxw{k}n]trim=start_frame={h},setpts=PTS-STARTPTS"
                     f"[fxw{k}b]")
        halves[k] = (f"fxw{k}a", f"fxw{k}b")
    woven = []
    for k, (vlab, alab, bd) in enumerate(blocks):
        nb = int(frames[k])
        head = int(by_k[k - 1][1]) if k - 1 in by_k else 0
        tail = int(by_k[k][1]) if k in by_k else 0
        if not head and not tail:
            woven.append((vlab, alab, bd))
            continue
        pieces = [halves[k - 1][1]] if head else []
        # A block the two windows cover whole still drains through its own
        # piece, as an empty trim: a nullsink here is a sink of the graph,
        # and ffmpeg asks the sink with the oldest stamp for frames first,
        # which pulled the source to that block's place at the very start
        # and held every frame before it in the other branches (p6311:
        # 135 dissolves, 1.4-3.0 GB, the executor's OOM killer).
        parts.append(f"[{vlab}]trim=start_frame={head}:end_frame="
                     f"{max(head, nb - tail)},setpts=PTS-STARTPTS[fxk{k}]")
        pieces.append(f"fxk{k}")
        if tail:
            pieces.append(halves[k][0])
        chain = ("".join(f"[{p}]" for p in pieces)
                 + f"concat=n={len(pieces)}:v=1:a=0,") if len(pieces) > 1 \
            else f"[{pieces[0]}]"
        # the count is written out so the picture and the sound can still be
        # rendered apart (_prune_graph_to_video reads each keep's length)
        parts.append(f"{chain}settb=AVTB,"
                     f"setpts='round(N/{fxprims.fps3(fps):.3f}/TB)',"
                     f"trim=start_frame=0:end_frame={nb}[fxv{k}]")
        woven.append((f"fxv{k}", alab, bd))
    pairs = "".join(f"[{v}][{a}]" for v, a, _d in woven)
    parts.append(f"{pairs}concat=n={len(woven)}:v=1:a=1[vc][ac]")


def _fx_handle_src(entry, keep, blk_frames, h, fps, side, no_source,
                   card_layout, src_dur, shot_starts=()):
    """Where a junction side's source handle comes from: the main footage
    past a plain kept span's out-point (side "out") or before its in-point
    ("in") — or None (the edge frame is frozen): an insert, a card block, a
    sped / censored / repainted / padded program, no footage there, or a
    SOURCE camera cut inside the handle (Wave 1 integration: a column wipe
    onto a span that starts on a camera change revealed the previous
    camera's frames under the incoming side; ``shot_starts`` are the
    index's shot boundaries). The in-side floor is a second before the
    first kept span (the main input may seek there)."""
    kind, idx, _l = entry
    if kind != "seg" or no_source or idx in card_layout:
        return None
    f3 = round(float(fps), 3)
    s_, _e = (float(v) for v in keep[idx])
    nf = blk_frames.get((kind, idx))
    if nf is None:
        return None
    eps = 0.5 / f3
    if side == "out":
        end = s_ + nf / f3
        if end + h / f3 > float(src_dur) + 1e-3:
            return None
        if any(end - eps <= c < end + h / f3 for c in shot_starts):
            return None
        return {"seg": idx, "frames": nf}
    start = s_ - h / f3
    floor = max(0.0, min(float(a) for a, _b in keep) - 1.0)
    if start < floor - 1e-6:
        return None
    if any(start < c <= s_ + eps for c in shot_starts):
        return None
    return {"seg": idx, "start": round(start, 6)}


# Junction styles that lay the two pictures over each other: on a cut baked
# into the upload (no handles) their sides hold the edge frame while fainter
# instead of playing at half speed (see the junction window above).
BLEND_JUNCTION_STYLES = ("dissolve", "double_exposure", "fadegrays")


def _joined_in_source(a, b, keep):
    """Do these two blocks' spans touch on the source clock?"""
    if a[0] != "seg" or b[0] != "seg":
        return False
    return abs(float(keep[a[1]][1]) - float(keep[b[1]][0])) < 0.02


def _index_shot_starts(index):
    out = []
    for sh in (index or {}).get("shots") or []:
        try:
            v = float(sh.get("start") if isinstance(sh, dict) else sh)
        except (TypeError, ValueError, AttributeError):
            continue
        if v > 0:
            out.append(v)
    return sorted(out)


def build_filtergraph(edl, src_dur, has_audio, tl, ass_path,
                      music_inputs, index, preview,
                      W=None, H=None, fps=30.0, frame_mode=None,
                      insert_inputs=None, vo_inputs=None, silence_idx=None,
                      src_w=None, src_h=None, src_pad=0.0, src_lead=0.0,
                      sfx_inputs=None, outro_s=0.0, card_idx=None,
                      stem_inputs=None, clean_input=None,
                      src_sar=1.0, src_fps=None, src_color_space=None,
                      overlay_inputs=None, gfx_ass_path=None,
                      motion_inputs=None,
                      frame_focus=None, robot_idx=None, wm_ass_path=None,
                      wm_anchor_y=None,
                      plate_idx=None, plate_box=None, behind_inputs=None,
                      patch_inputs=None, cap_burn_offset=None,
                      key_input=None,
                      picture_card_inputs=None, main_video_inputs=None,
                      loudness="auto", dialogue_gain=None,
                      dialogue_probe=False, focus_origin=None,
                      program_edges=None, fx_plan=None, ambient_bed=False):
    """Input layout: [0] main source video; anullsrc at silence_idx when
    needed (no main audio, image inserts, or silent clip inserts); then one
    input per music item, insert item and voiceover item in EDL order.

    insert_inputs: [(input_idx, item, has_audio)] aligned with the sorted
    EDL inserts (same order as tl.insert_positions()).
    vo_inputs: [(input_idx, item, vo_duration_s)].
    main_video_inputs: [(input_idx, src_start, src_end)] — bounded extra
    reads of the MAIN source, one per distant cluster of keep spans
    (_keep_clusters). Each segment's picture is tapped from the input whose
    window holds it, so the gaps between clusters are never decoded; audio
    still comes from [0]. None (or any segment left uncovered) keeps the
    single [0:v] split.
    focus_origin: where the main picture's first frame sits on the clock its
    trims read (focus_handoff); None keeps the legacy one-frame handoff.
    src_pad: seconds of the source whose picture track ran out early (a phone
    screen recording stops writing frames while the screen is static). The last
    frame is held across them, matching what a player shows, what the proxy
    holds and therefore what the user approved in the preview — trimming a keep
    span that lands in there would otherwise yield no picture at all.
    src_lead: seconds the source's picture starts after its sound
    (media.picture_lead). Its first frame is held from 0 across them, as a
    player and the proxy show it; unfilled, every trim rebased the picture a
    lead early and ended it before the sound (ticket #104).
    loudness: 'auto' resolves the EDL's mastering (schemas.master_loudness on
    the source shape); 'social'/None force it — the bounded canvas base stages
    pass None, because mastering belongs to the final composition.
    dialogue_gain: dialogue_level knots that level the program bed [ac] before
    anything is mixed onto it (_dialogue_gain measures them).
    ambient_bed: the measured bed holds no speech or music, only the room's
    own sound (dialogue_level.read_bed). With no music or voiceover mixed
    onto it either, the program is not lifted to the social target: its
    room tone stays at the level it was recorded (EDIT-CORE A2).
    dialogue_probe: build the graph the leveler MEASURES — identical except
    that the source volume automation is left out, so a deliberate "quieter
    here" is not counted as quiet speech to undo.
    program_edges: (head, tail) — does this graph hold the programme's TRUE
    start / end? Those edges get the de-click fades (edge_fades). None (a
    bare graph, a stitched piece) adds none.
    fx_plan: fxgraph.prepare's plan for the EDL's fx items (Wave 0 seams,
    INTERFACES.md §4.4). None or an empty plan emits the exact legacy graph:
    every stage hook appends nothing when it has no items.
    """
    # The program clock is the picture clock. Music can remain parked beyond
    # this boundary in the EDL, but its temporary render window is clamped.
    total_dur = tl.out_duration
    keep = [(max(0.0, s), min(e, src_dur)) for s, e in edl["keep"]]
    keep = [(s, e) for s, e in keep if e - s > 0.01]
    # focus_track is source-time composition state. A later word-safe cut can
    # legitimately merge two adjacent keep spans back across a camera cut;
    # if rendering then chooses one mode from the merged segment's midpoint,
    # the whole segment inherits either fit or crop. Project 632 had the right
    # EDL ([wide=pad_blur, close-up=crop]) yet rendered the close-up as a tiny
    # inset for exactly this reason. Re-split the *local render blocks* at
    # every focus boundary. This does not alter the EDL, duration or timeline;
    # it only guarantees one normalization mode/aim per ffmpeg block.
    focus_track = ((edl.get("frame") or {}).get("focus_track")
                   if isinstance(edl.get("frame"), dict) else None) or []
    if keep and focus_track:
        raw_focus_edges = set()
        for span in focus_track:
            for key in ("t0", "t1"):
                try:
                    raw_focus_edges.add(float(span[key]))
                except (KeyError, TypeError, ValueError):
                    continue
        # A focus edge names the first frame of the new composition (a shot
        # cut is PySceneDetect's frame index / fps, rounded to 0.01 s). Each
        # INTERNAL handoff splits the local blocks where that frame really
        # sits on the clock trim reads (focus_handoff), so the old
        # composition owns the last old-shot frame and the new one the first
        # new-shot frame. Do not shift the track's outer bounds: that would
        # invent 40ms blocks at the beginning/end of every video.
        # An edge stands for what is near it (composition_edge): an indexed
        # cut splits on that cut's handoff; with none, a keep edge switches
        # the crop ON that edge (the blocks already change there: no split).
        ordered_focus_edges = sorted(raw_focus_edges)
        handoff_of = {}
        for edge in ordered_focus_edges[1:-1]:
            h = composition_handoff(edge, keep, index, src_fps or fps,
                                    focus_origin, fps)
            if h is not None:
                handoff_of[h] = edge
        split_keep = []
        for s, e in keep:
            edges = [s] + sorted(
                x for x in handoff_of if s + 0.01 < x < e - 0.01) + [e]
            split_keep.extend((a, b) for a, b in zip(edges, edges[1:])
                              if b - a > 0.01)
        keep = split_keep
    else:
        handoff_of = {}
    # Follow spans (worker/follow.py): one face-following path per shot. An
    # edge strictly inside a kept segment (a camera cut the span stops on)
    # splits the local render blocks exactly as a focus handoff does, so a
    # block follows at most one span and a cut may jump.
    follow_edges = sorted(follow.edges(edl) | block_span_edges(edl, tl)) \
        if keep else []
    if follow_edges:
        _sfps = float(src_fps or fps or 30.0)
        inner = {}
        for edge in follow_edges:
            if edge in handoff_of.values():
                continue
            if any(s + 2.0 / _sfps < edge < e - 2.0 / _sfps for s, e in keep):
                inner[focus_handoff(edge, src_fps or fps, focus_origin,
                                    fps)] = edge
        if inner:
            handoff_of.update(inner)
            split_keep = []
            for s, e in keep:
                cuts_ = [s] + sorted(x for x in inner
                                     if s + 0.01 < x < e - 0.01) + [e]
                split_keep.extend((a, b) for a, b in zip(cuts_, cuts_[1:])
                                  if b - a > 0.01)
            keep = split_keep
    # Source-fed picture cards (picture_cards.layout_filter) re-compose the
    # main footage inside their PROGRAM window. A window edge inside a kept
    # segment splits the local render block there — like a focus edge, the
    # EDL keeps its real cuts and the timeline does not change.
    # A card edge on a focus handoff (a camera cut the focus track re-aims
    # on, split half a frame before the cut frame) takes that split instead:
    # the first frame of the new shot belongs to the card, not to a sliver
    # of the old framing.
    fx_cards = [c for c in ((edl.get("effects") or {}).get("picture_cards")
                            or []) if picture_cards.source_fed(c)]
    card_windows = {}
    # Where the footage itself cuts to another shot (focus edges and their
    # handoffs, follow spans): a card edge there is a cut, never a dissolve.
    cam_edges = set(handoff_of) | {float(x) for x in follow_edges}
    for span in focus_track:
        for key in ("t0", "t1"):
            try:
                cam_edges.add(float(span[key]))
            except (KeyError, TypeError, ValueError):
                continue
    if keep and fx_cards:
        card_edges = set()
        reach = 1.5 / float(src_fps or fps or 30.0)
        for card in fx_cards:
            window = []
            for t in (float(card["start"]), float(card["end"])):
                src_t = tl.out_to_src(t)
                if src_t is not None:
                    near = [x for x in handoff_of if abs(x - src_t) <= reach]
                    # Explicit source cards need the same measured-frame
                    # handoff even when no focus/follow track was authored.
                    # Splitting on a rounded shot timestamp can otherwise
                    # put the new camera's first frame in the old card.
                    if not near:
                        cut = _indexed_cut_near(index, src_t, reach)
                        if cut is not None:
                            h = focus_handoff(cut, src_fps or fps,
                                              focus_origin, fps)
                            if any(s + .01 < src_t < e - .01
                                   and s + .01 < h < e - .01
                                   for s, e in keep):
                                handoff_of[h] = cut
                                cam_edges.update((h, cut))
                                card_edges.add(h)
                                near = [h]
                    if near:
                        x = min(near, key=lambda v: abs(v - src_t))
                        x_out = tl.src_to_out(x)
                        t = t if x_out is None else x_out
                    else:
                        card_edges.add(round(float(src_t), 6))
                window.append(t)
            card_windows[card["id"]] = tuple(window)
            # The dissolve's inner edge (the entrance's end, the exit's
            # start) splits the block too: the blocks composed as the shot
            # with the panels dissolving in are exactly the animation's.
            ent_w, ext_w = picture_cards.animation_windows(card)
            for t in ((ent_w or (None, None))[1], (ext_w or (None, None))[0]):
                if t is not None and window[0] + .02 < t < window[1] - .02:
                    src_t = tl.out_to_src(t)
                    if src_t is not None:
                        card_edges.add(round(float(src_t), 6))
        split_keep = []
        for s, e in keep:
            edges = [s] + sorted(x for x in card_edges
                                 if s + 0.01 < x < e - 0.01) + [e]
            split_keep.extend((a, b) for a, b in zip(edges, edges[1:])
                              if b - a > 0.01)
        keep = split_keep
    # A canvas program (image/clip-only, no main video) has no keep segments and
    # no input [0]: its program is the inserts alone, concatenated on the canvas.
    canvas_prog = not (edl.get("keep") or []) and bool(edl.get("canvas"))
    if not keep and not canvas_prog:
        raise EDLValidationError("All keep segments fall outside the video.")
    insert_inputs = insert_inputs or []
    vo_inputs = vo_inputs or []
    n = len(keep)
    parts = []
    _fills, fill_drawn = [], set()     # (fill id, span t0) a block drew
    # The program matte (Wave 1, track 1A): built only when this render's
    # fx compilers or behind-subject items asked for it and something under
    # their windows is measured (worker/matte_track.py). None: not one mask
    # filter is added (md5 identity).
    pm = getattr(fx_plan, "pm", None) if fx_plan is not None else None
    if pm is not None and not (pm.active and pm.wants):
        pm = None
    if pm is not None:
        pm.begin_graph()
    pm_cur = {}                     # label -> the matte's current label

    def _mask_kernels(parts_, mark):
        """A program-matte block's chain (parts_[mark:]) resampled as a
        MASK: the picture's enlarging kernel (lanczos) and its luma
        sharpen give a matte ringing and cost the most per frame; the
        geometry — every crop, size and offset — is untouched."""
        sharp = f",unsharp=3:3:{UPSCALE_SHARPEN:.2f}:3:3:0"
        for k_ in range(mark, len(parts_)):
            p_ = parts_[k_].replace(sharp, "")
            if UPSCALE_SCALER and UPSCALE_SCALER != "bilinear":
                p_ = p_.replace(f":flags={UPSCALE_SCALER}", ":flags=bilinear")
            parts_[k_] = p_

    def _pm_chain(chain, tag):
        """The picture's post-concat geometry, on the matte too."""
        for lab in list(pm_cur):
            out = f"pm{lab[0]}{tag}"
            parts.append(f"[{pm_cur[lab]}]{chain},format=gray[{out}]")
            pm_cur[lab] = out

    if n > 0:
        if stem_inputs:
            # Round 97: the source audio IS the premixed stems. Everything
            # downstream — volume automation, per-segment trims, ducking,
            # music, loudnorm — reads [asrc] exactly as before, so the split
            # changes the source of truth and nothing else.
            svi, sai, vdb, mdb = stem_inputs
            parts.append(f"[{svi}:a]volume={vdb}dB[stv]")
            parts.append(f"[{sai}:a]volume={mdb}dB[stm]")
            parts.append("[stv][stm]amix=inputs=2:duration=longest:"
                         "normalize=0[stemsrc]")
            asrc = "stemsrc"
        elif clean_input is not None and has_audio:
            # EDIT-CORE A3: the source's own sound, its noise cleaned
            asrc = f"{clean_input}:a"
        else:
            asrc = "0:a" if has_audio else f"{silence_idx}:a"
        # Source-time volume automation runs before trimming, so between(t,a,b)
        # windows are in source seconds — exactly what the agent wrote.
        vol_filters = "" if dialogue_probe else "".join(
            f",volume={v['gain_db']}dB:enable='between(t,{v['start']:.2f},{v['end']:.2f})'"
            for v in sounding_volume(edl))   # a level tied to a removed or muted bed is gone with it
        parts.append(f"[{asrc}]anull{vol_filters}[asrc]")

    # Payoff holds (round 7): an image insert carrying ``hold`` plays the
    # main source's room tone instead of a silent slice (hold_room_tone).
    rt_js = [j for j, (_idx, it, hs) in enumerate(insert_inputs)
             if not hs and n > 0 and hold_room_tone(it) is not None]
    rt_taps = "".join(f"[art{j}]" for j in rt_js)
    # anullsrc slices for silent blocks (image inserts / clips without audio)
    n_silent_blocks = sum(1 for j, (_idx, _it, hs) in enumerate(insert_inputs)
                          if not hs and j not in rt_js)
    if n_silent_blocks:
        if n_silent_blocks == 1:
            parts.append(f"[{silence_idx}:a]anull[sil0]")
        else:
            parts.append(f"[{silence_idx}:a]asplit={n_silent_blocks}"
                         + "".join(f"[sil{i}]" for i in range(n_silent_blocks)))

    # A plain single-source cut needs no per-segment normalization (the old,
    # cheap graph). The moment a frame is set, foreign material is spliced
    # in, or a zoom needs exact CFR WxH frames, EVERY block must land on
    # identical dims/fps/audio before concat. Round 35 widens the list:
    # speed pieces need CFR so their concat is seamless; overlays compute
    # their geometry from exact WxH; the whip/zoom_punch/glitch junctions
    # run per-block zoompan/overlay math that assumes CFR WxH; shake is a
    # zoompan.
    fx = edl.get("effects") or {}
    zooms = fx.get("zooms") or []
    # A stacked card shows two regions in two boxes; one camera move would
    # drag one panel's picture into the other. Zooms do not play inside a
    # stacked window (set_picture_card says so when it writes one); the rest
    # of a zoom that meets one still plays, exactly as authored.
    stack_windows = stacked_card_windows(edl)
    if stack_windows and zooms:
        zooms = _zooms_outside(zooms, stack_windows)
    regions = fx.get("regions") or []
    speed = edl.get("speed") or []
    stylize = fx.get("stylize") or []
    custom_filters = fx.get("custom") or []
    grade_custom = fx.get("grade_custom") or {}
    overlay_inputs = overlay_inputs or []
    # A screen takeover is an overlay that carries a ScreenLock. It leaves the
    # ordinary PIP loop entirely: it needs the zoom stage to have already run
    # (its corner path is expressed in POST-push screen space) and it must not
    # pick up the PIP loop's static scale/position, which the pin overrides.
    takeovers = [(i, it) for i, it in overlay_inputs if it.get("screen")]
    overlay_inputs = [(i, it) for i, it in overlay_inputs
                      if not it.get("screen")]
    master = (master_loudness(edl, src_w, src_h) if loudness == "auto"
              else loudness)
    transition = fx.get("transition") or None
    tstyle = (transition or {}).get("style")
    shifts = fx.get("frame_shifts") or []
    screen_frame = fx.get("screen_frame") or None
    # An aspect shift pushes the picture in via the same zoompan the zooms use,
    # and the floating frame scales the finished picture to an exact WxH box —
    # both need the CFR WxH guarantee every other geometry effect needs.
    # A behind-subject composite is per-pixel geometry against a mask measured
    # at exact WxH, so it needs the same CFR WxH guarantee everything else here
    # needs. Without this a plain single-source cut would take the cheap graph
    # and alphamerge a WxH mask onto frames of some other size.
    do_norm = (bool(insert_inputs) or frame_mode is not None or bool(zooms)
               or bool((edl.get("frame") or {}).get("picture"))
               or bool(speed) or bool(overlay_inputs) or bool(takeovers)
               or tstyle in ("whip_left", "whip_right", "zoom_punch")
               or bool(shifts) or screen_frame is not None
               or bool(fx.get("picture_cards"))
               or bool(behind_inputs)
               or any(s.get("kind") == "shake" for s in stylize)
               # fx windows address program frames (enable on n): the
               # program must run on the normalized block clock
               or bool(fx_plan is not None and fx_plan.needs_cfr)
               # A preview whose frame preview_geometry shrank (a 4K source
               # at 720x1280): the cheap graph never scales, and the trailing
               # preview scale reads the CAPPED H, so a plain whole-take cut
               # shipped its "preview" at native size (ticket #64: 2160x3840,
               # 448 MB, 412 s, on every box approval of a large source).
               or bool(preview and W and H and src_w and src_h
                       and (_even(src_w), _even(src_h)) != (int(W), int(H))))
    mode = frame_mode or (edl.get("frame") or {}).get("mode") or "crop"

    # The global grade (preset, then custom) is a per-pixel map. Run after
    # concat it graded every pixel of the 1080x1920 canvas through the RGB
    # round trip colorbalance/curves need — 9.9 s per 30 s of a final, against
    # 1.1 s on the 608x1080 source window it was cropped from. When every
    # block is normalized anyway, each block grades its own pixels where they
    # are fewest (_normalize_video); the picture is the same because nothing
    # between the blocks and the old position touches a pixel's value —
    # EXCEPT junction transitions that draw constant colour (dips, flashes,
    # whips over black) or noise, which the old order graded and the new
    # would not. Those keep the post-concat grade; zoom_punch is pure
    # geometry and allowed.
    _grade = global_grade_chain(
        fx.get("grade"), grade_custom,
        footage=bool(not preview and not do_norm and W and H
                     and (src_w, src_h) == (W, H)))
    if fx_plan is not None:
        # A picture stage that brings in its own frames grades them alike.
        fx_plan.grade_chain = global_grade_chain(
            fx.get("grade"), grade_custom) or None
    block_grade = (_grade
                   if _grade and do_norm
                   and (not transition or tstyle == "zoom_punch")
                   and os.getenv("BLOCK_GRADE_DISABLE", "").strip() != "1"
                   else None)
    main_src_size = ((int(src_w), int(src_h))
                     if src_w and src_h else None)

    # Censor regions are burned into each SOURCE segment BEFORE any
    # reframe/normalization: their fractions are of the SOURCE frame
    # (exactly what look_at showed the agent), a later crop/pad moves the
    # censored footage as one, and inserted material is never censored.
    # Pieces per segment: with no speed spans every segment is one piece at
    # factor 1 and the classic emission below runs untouched. seg_out_len is
    # the segment's PROGRAM length (speed-remapped) — the number every block
    # duration and program-time accumulation must use.
    seg_pcs = [speed_pieces(s, e, speed) for s, e in keep]
    seg_out_len = [sum((pe - ps) / f for ps, pe, f in pcs)
                   for pcs in seg_pcs]

    def _block_mid(s, e):
        """A block's composition moment on the SOURCE clock: its midpoint,
        judged on the edges it stands for when it is bounded by a handoff
        (one that opens at a handoff belongs to the span starting there)."""
        m = (handoff_of.get(s, s) + handoff_of.get(e, e)) / 2.0
        if s in handoff_of:
            m = max(m, handoff_of[s] + 1e-4)
        if e in handoff_of:
            m = min(m, handoff_of[e] - 1e-4)
        return m

    # Which main blocks a source-fed card composes (by the block's program
    # midpoint — the edges were split above). Consecutive composed blocks
    # with no insert between them form a RUN, and every frame of a run is
    # tagged with its name (picture_cards.layout_filter) so the card branch
    # covers exactly those frames. A spliced insert inside the window ends a
    # run: it plays full-frame. The walk mirrors the program-order loop below.
    # card_runs = {card id: [[tag, program start, program end], ...]} — the
    # run's span lets its card branch wait for exactly that stretch of the
    # program (picture_cards._append_source_fed MEMORY).
    card_layout, card_runs = {}, {}
    card_blocks, card_anim, card_dissolve = {}, {}, {}
    if fx_cards and n > 0:
        _at = [tl.ins[j][0] for j in range(len(insert_inputs))]
        _pre = _prog = 0.0
        _j = 0
        order = []                  # ("ins", None, None) / ("seg", i, start)
        for i in range(n):
            while _j < len(_at) and _at[_j] <= _pre + 1e-6:
                order.append(("ins", None, None))
                _prog += float(insert_inputs[_j][1]["duration_s"])
                _j += 1
            order.append(("seg", i, _prog))
            _pre += seg_out_len[i]
            _prog += seg_out_len[i]
        for j, card in enumerate(fx_cards):
            a, b = card_windows.get(card["id"]) or (float(card["start"]),
                                                    float(card["end"]))
            run = None
            for kind, i, t0 in order:
                mid = None if kind != "seg" else t0 + seg_out_len[i] / 2.0
                if kind == "seg" and i not in card_layout and a <= mid < b:
                    if run is None:
                        tag = f"c{j}r{len(card_runs.get(card['id'], []))}"
                        run = [tag, t0, t0]
                        card_runs.setdefault(card["id"], []).append(run)
                    run[2] = t0 + seg_out_len[i]
                    # a re-aimed card (source_track) frames each block with
                    # the span holding the block's own source midpoint; a
                    # following card (follow) moves that rect along its path
                    mid_src = _block_mid(keep[i][0], keep[i][1])
                    card_layout[i] = (picture_cards.card_panels(
                        card, mid_src), run[0],
                        follow.span_at(card.get("follow"), mid_src)
                        if card.get("source") and not card.get("panels")
                        else None,
                        picture_cards.step_scale_at(card, mid_src)
                        is not None,
                        [follow.span_at(p.get("follow"), mid_src)
                         for p in card.get("panels") or []] or None,
                        card.get("grain"),
                        [p.get("conceal") for p in card.get("panels") or []]
                        or None)
                    card_blocks.setdefault(card["id"], []).append(i)
                else:
                    run = None
        # Which end of each card DISSOLVES (picture_cards module docstring):
        # an animated end whose neighbouring block is the same footage
        # running on — the same kept span, no camera cut, no other card's
        # layout. Every other animated end cuts in with its panels
        # already populated. The blocks under a dissolve are composed as the
        # shot with the panels dissolving in (layout_filter ``under``).
        seg_t0 = {i: t0 for kind, i, t0 in order if kind == "seg"}
        pos = {i: k for k, (kind, i, _t) in enumerate(order) if kind == "seg"}
        cam_reach = 1.5 / float(src_fps or fps or 30.0)

        def _runs_on(i, j):
            """Block j plays the footage of block i on, uncut."""
            if not (0 <= j < n) or j in card_layout or \
                    abs(pos.get(i, -9) - pos.get(j, -9)) != 1:
                return False
            a, b = (i, j) if i < j else (j, i)
            seam = float(keep[b][0])
            return (abs(float(keep[a][1]) - seam) < 1e-3
                    and not any(abs(seam - x) <= cam_reach for x in cam_edges))
        for card in fx_cards:
            blocks = card_blocks.get(card["id"])
            if not blocks:
                continue
            ent_w, ext_w = picture_cards.animation_windows(card)
            if ent_w and not _runs_on(blocks[0], blocks[0] - 1):
                ent_w = None
            if ext_w and not _runs_on(blocks[-1], blocks[-1] + 1):
                ext_w = None
            card_anim[card["id"]] = (ent_w, ext_w)
            for i in blocks:
                t0, L = seg_t0[i], seg_out_len[i]
                rows = [(kind, w[0] - t0, w[1] - w[0])
                        for kind, w in (("in", ent_w), ("out", ext_w))
                        if w and t0 < w[1] - 1e-3 and t0 + L > w[0] + 1e-3]
                if rows:
                    card_dissolve[i] = rows
    sw = sh = None
    seg_prog = []
    if regions:
        sw, sh = int(src_w or W), int(src_h or H)
        # program-time start of every keep segment (inserts included), for
        # mapping windowed regions into segment-local time — mirrors the
        # block-order loop below. Uses the SPED segment lengths: a windowed
        # region's program times only line up when the accumulation matches
        # what the viewer's clock does.
        _at = [tl.ins[j][0] for j in range(len(insert_inputs))]
        _pre = _prog = 0.0
        _j = 0
        for i, (s, e) in enumerate(keep):
            while _j < len(_at) and _at[_j] <= _pre + 1e-6:
                _prog += float(insert_inputs[_j][1]["duration_s"])
                _j += 1
            seg_prog.append(_prog)
            _pre += seg_out_len[i]
            _prog += seg_out_len[i]

    # ---- the block clock and the joins (cut hygiene, Oct 2026) ----------
    # Concat order: an insert splices in before the segment that starts at
    # its boundary (the blocks loop below assembles the same order).
    _ins_at = [tl.ins[j][0] for j in range(len(insert_inputs))]
    order = []                          # (kind, index, programme length)
    ins_before, ins_after = [False] * n, [False] * n
    _j, _pre = 0, 0.0
    for i in range(n):
        _j0 = _j
        while _j < len(_ins_at) and _ins_at[_j] <= _pre + 1e-6:
            order.append(("ins", _j,
                          float(insert_inputs[_j][1]["duration_s"])))
            _j += 1
        if _j > _j0:
            ins_before[i] = True
            if i > 0:
                ins_after[i - 1] = True
        order.append(("seg", i, seg_out_len[i]))
        _pre += seg_out_len[i]
    if n and _j < len(_ins_at):
        ins_after[n - 1] = True
    while _j < len(_ins_at):
        order.append(("ins", _j, float(insert_inputs[_j][1]["duration_s"])))
        _j += 1
    # A normalized programme of two or more blocks runs on the block clock
    # (block_clock): each block an exact number of frames starting on the
    # frame its Timeline start names, and its sound exactly as long, so
    # nothing gaps at a join and every cut lands on the frame the camera's
    # windows switch on. A canvas programme always does: a long one is
    # assembled in bounded batches and recomposed as ONE clip, which must
    # come out exactly as long as the direct multi-clip render. One kept
    # span, or the unnormalized cheap path, keeps the legacy graph byte for
    # byte.
    blk_frames, blk_len = {}, {}
    if do_norm and order and (len(order) >= 2 or canvas_prog):
        for (kind, idx, _L), nf in zip(order, block_clock(
                [L for _k, _i, L in order], fps)):
            blk_frames[(kind, idx)] = nf
            blk_len[(kind, idx)] = nf / round(float(fps), 3)
    # ---- fx junctions (Wave 0 seams): which cut each junction item names,
    # its window, and where its source handles come from. Only on the block
    # clock (fx junction items force do_norm), so every cut has a frame.
    fx_juncs = []
    if fx_plan is not None and fx_plan.junction_items:
        fx_juncs = fxgraph.junction_specs(
            fx_plan, _fx_cuts(order, keep, edl.get("keep"), blk_frames))
        shot_starts = _index_shot_starts(index)
        for spec in fx_juncs:
            ka, kb = spec["k"], spec["k"] + 1
            # Past a join between two spans that touch in the source lies the
            # other side's own picture, and an item a tool measured against
            # a baked cut says so: both edges hold.
            hold = _joined_in_source(order[ka], order[kb], keep) or any(
                it.get("hold") for it in spec["items"])
            spec["spread"] = hold
            spec["a_src"] = None if hold else _fx_handle_src(
                order[ka], keep, blk_frames, spec["h"], fps, "out",
                speed or regions or patch_inputs or src_pad > 0,
                card_layout, src_dur, shot_starts)
            spec["b_src"] = None if hold else _fx_handle_src(
                order[kb], keep, blk_frames, spec["h"], fps, "in",
                speed or regions or patch_inputs or src_pad > 0,
                card_layout, src_dur, shot_starts)
    fx_taps = [sp for sp in fx_juncs for key in ("a_src", "b_src")
               if sp.get(key)]
    # Each segment's own sound: its span of the source, as long as its block.
    # Across a source-contiguous join (a focus-handoff or speed split) the
    # sound runs on from where the previous block's left off, so a block a
    # fraction of a frame longer or shorter than its span never skips or
    # repeats a sliver of one continuous waveform.
    cut_after = [i + 1 < n and (ins_after[i] or
                                float(keep[i + 1][0]) - float(keep[i][1])
                                > 1e-3) for i in range(n)]
    # Where nothing of the source follows (the programme's end, or an
    # insert), a block longer than its span is made up with silence, never
    # with the removed material after it.
    a_spans, a_pad = [], {}
    for i, (s_, e_) in enumerate(keep):
        if ("seg", i) not in blk_len:
            a_spans.append((float(s_), float(e_)))
            continue
        V = blk_len[("seg", i)]
        a0 = float(s_)
        if i > 0 and not cut_after[i - 1]:
            a0 = a_spans[-1][1]
        if (i == n - 1 or ins_after[i]) and a0 + V > float(e_) + 1e-6:
            a_spans.append((a0, float(e_)))
            a_pad[i] = V
        else:
            a_spans.append((a0, a0 + V))
    if has_audio or stem_inputs:
        jx_l, jx_r, jf_l, jf_r = join_fades(
            a_spans, [b - a for a, b in a_spans], src_dur, cut_after,
            ins_before, ins_after,
            crossfade=not speed and bool(blk_len))
    else:
        jx_l = jx_r = jf_l = jf_r = [0.0] * n
    # Payoff holds (round 7): a hold insert right after a kept segment shows
    # that block's LAST composed frame (crop, card, grade), and the
    # segment's sound fades into the hold's room tone over HOLD_FADE_S (a
    # word's or a laugh's decay) instead of the few-ms insert fade.
    hold_prev = {}                      # insert j -> segment i it holds
    for k, (kind, idx, _L) in enumerate(order):
        if kind != "ins" or k == 0 or order[k - 1][0] != "seg":
            continue
        it = insert_inputs[idx][1]
        i_prev = order[k - 1][1]
        if it.get("kind") == "image" and isinstance(it.get("hold"), dict) \
                and blk_frames.get(("seg", i_prev)) \
                and blk_frames.get(("ins", idx)):
            hold_prev[idx] = i_prev
            # Source-fed cards finish their backdrop/rounded treatment only
            # after concat. The hold clones the panel layout below, so it must
            # remain in that same card run through the held block; otherwise
            # append_graph drops the backdrop and exposes the layout's black
            # intermediate canvas. This is derived at render time, including
            # cards authored after the hold and old saved fallback assets.
            if i_prev in card_layout:
                card_tag = card_layout[i_prev][1]
                hold_end = sum(float(x[2]) for x in order[:k + 1])
                for runs in card_runs.values():
                    for run in runs:
                        if run[0] == card_tag:
                            run[2] = hold_end
            if has_audio or stem_inputs:
                L_prev = a_spans[i_prev][1] - a_spans[i_prev][0]
                jf_r[i_prev] = max(jf_r[i_prev], math.floor(
                    min(HOLD_FADE_S, L_prev / 4.0) * 1000.0 + 1e-6) / 1000.0)

    def _join_fade_text(i, off, L):
        """The afade chain of segment i's join treatment, on a stream whose
        own audio starts `off` in and runs L ('' when it has none)."""
        out = ""
        if jx_l[i]:
            out += f",afade=t=in:st=0:d={2 * jx_l[i]:.3f}:curve=qsin"
        if jf_l[i]:
            out += f",afade=t=in:st=0:d={jf_l[i]:.3f}:curve=qsin"
        if jx_r[i]:
            out += (f",afade=t=out:st={off + L - jx_r[i]:.6f}"
                    f":d={2 * jx_r[i]:.3f}:curve=qsin")
        if jf_r[i]:
            out += (f",afade=t=out:st={off + L - jf_r[i]:.6f}"
                    f":d={jf_r[i]:.3f}:curve=qsin")
        return out

    def _seg_audio(i, a_in):
        """[a_in] -> [a_seg{i}]: the segment's sound (a_spans[i]) with its
        join treatment. A crossfaded join reads the source xl before / xr
        past the span (its handles), fades the whole run, keeps the span as
        the block's own sound and hands the handles to the neighbours'
        mixes, so the block keeps its exact length and its sync."""
        norm = f",{AUDIO_NORM}" if do_norm else ""
        if i in a_pad:
            norm = f",apad=whole_dur={a_pad[i]:.6f}{norm}"
        s_, e_ = a_spans[i]
        xl, xr = jx_l[i], jx_r[i]
        L = e_ - s_
        fades = _join_fade_text(i, xl, L)
        exact = ("seg", i) in blk_len
        fmt = (lambda v: f"{v:.6f}") if exact else (lambda v: f"{v:.3f}")
        if not fades:
            parts.append(f"[{a_in}]atrim=start={fmt(s_)}:end={fmt(e_)},"
                         f"asetpts=PTS-STARTPTS{norm}[a_seg{i}]")
            return
        head = (f"[{a_in}]atrim=start={fmt(s_ - xl)}:end={fmt(e_ + xr)},"
                f"asetpts=PTS-STARTPTS{fades}")
        if not (xl or xr):
            parts.append(f"{head}{norm}[a_seg{i}]")
            return
        outs = ([f"axc{i}"] + ([f"axp{i}"] if xl else [])
                + ([f"axq{i}"] if xr else []))
        parts.append(f"{head},asplit={len(outs)}"
                     + "".join(f"[{o}]" for o in outs))
        parts.append(f"[axc{i}]atrim=start={xl:.3f}:end={xl + L:.6f},"
                     f"asetpts=PTS-STARTPTS[axk{i}]")
        if xl:
            # The first half of this side's fade-in, heard under the end of
            # the previous block's fade-out.
            prev = a_spans[i - 1][1] - a_spans[i - 1][0]
            parts.append(f"[axp{i}]atrim=start=0:end={xl:.3f},"
                         f"asetpts=PTS-STARTPTS,"
                         f"adelay=delays={(prev - xl) * 1000:.3f}:all=1"
                         f"[axpre{i}]")
        if xr:
            # The second half of this side's fade-out, heard under the start
            # of the next block's fade-in.
            parts.append(f"[axq{i}]atrim=start={xl + L:.6f},"
                         f"asetpts=PTS-STARTPTS[axpost{i}]")
        mix = ([f"axk{i}"] + ([f"axpost{i - 1}"] if xl else [])
               + ([f"axpre{i + 1}"] if xr else []))
        parts.append("".join(f"[{x}]" for x in mix)
                     + f"amix=inputs={len(mix)}:duration=first:"
                     f"dropout_transition=0:normalize=0{norm}[a_seg{i}]")

    # A block on the block clock whose span holds one frame fewer than its
    # count would show its last frame twice before the cut (block_tail's
    # clone): it reads the next frame of the same shot instead
    # (same_shot_tail). Only where nothing of the source follows the block
    # in the programme (a cut, an insert, the end) — across a
    # source-contiguous split the next block owns that frame — and never
    # under repaint patches, censor regions or a held picture pad, whose
    # windows stop at the span's end.
    tail_edges = ()
    if blk_frames and not (regions or patch_inputs or src_pad > 0):
        tail_edges = tuple(follow_edges) + tuple(
            float(sp[k]) for sp in focus_track for k in ("t0", "t1")
            if isinstance(sp, dict) and isinstance(sp.get(k), (int, float)))

    def _video_end(i, e):
        if ("seg", i) not in blk_frames or regions or patch_inputs \
                or src_pad > 0 or not (i == n - 1 or cut_after[i]):
            return e
        return e + same_shot_tail(e, index, src_fps or fps, fps, src_dur,
                                  tail_edges)

    def _seg_video(i, in_label, s, e):
        vlab = f"segv{i}" if do_norm else f"v_seg{i}"
        if regions:
            parts.append(f"[{in_label}]trim=start={s:.3f}:end={e:.3f},"
                         f"setpts=PTS-STARTPTS[segraw{i}]")
            _region_parts(parts, f"segraw{i}", vlab, regions, sw, sh,
                          seg_prog[i], e - s, f"s{i}")
        else:
            ev = _video_end(i, e)
            parts.append(f"[{in_label}]trim=start={s:.3f}:end={ev:.3f},"
                         f"setpts=PTS-STARTPTS[{vlab}]")

    def _seg_pieces_video_audio(i, v_in, a_in, s, e):
        """Speed path: one keep segment -> constant-rate pieces, each
        trimmed, censored (windows mapped into the piece's own pre-speed
        clock), retimed with setpts/atempo, then concatenated back into
        [segv{i}]/[a_seg{i}]. Only reached when the EDL carries speed spans
        (do_norm is forced on, so segv{i} is normalized right after)."""
        pcs = seg_pcs[i]
        k = len(pcs)
        if k > 1:
            parts.append(f"[{v_in}]split={k}"
                         + "".join(f"[pv{i}_{j}]" for j in range(k)))
            parts.append(f"[{a_in}]asplit={k}"
                         + "".join(f"[pa{i}_{j}]" for j in range(k)))
        else:
            parts.append(f"[{v_in}]null[pv{i}_0]")
            parts.append(f"[{a_in}]anull[pa{i}_0]")
        p_acc = 0.0        # sped seconds consumed within this segment so far
        for j, (ps, pe, f) in enumerate(pcs):
            spts = "" if abs(f - 1.0) < 1e-9 else f"/{f:.4f}"
            if regions:
                # Region windows arrive in PROGRAM time; inside a sped piece
                # the local pre-speed clock runs `f` times program speed.
                # The piece's program start accumulates from seg_prog — the
                # same insert-aware walk the non-speed path uses — NEVER via
                # tl.src_to_out(ps): at a contiguous keep boundary (the
                # mid-take-insert split shape) src_to_out first-matches the
                # EARLIER segment and returns a time missing the insert's
                # duration, landing the censor window on the wrong footage.
                p0 = seg_prog[i] + p_acc
                p1 = p0 + (pe - ps) / f
                local_rgs = []
                for rg in regions:
                    if rg.get("start") is not None:
                        a = max(float(rg["start"]), p0)
                        b = min(float(rg["end"]), p1)
                        if b - a < 0.02:
                            continue
                        local_rgs.append(dict(rg, start=(a - p0) * f,
                                              end=(b - p0) * f))
                    else:
                        local_rgs.append(dict(rg, start=None, end=None))
                parts.append(f"[pv{i}_{j}]trim=start={ps:.3f}:end={pe:.3f},"
                             f"setpts=PTS-STARTPTS[pvr{i}_{j}]")
                _region_parts(parts, f"pvr{i}_{j}", f"pvt{i}_{j}", local_rgs,
                              sw, sh, 0.0, pe - ps, f"sp{i}_{j}")
                parts.append(f"[pvt{i}_{j}]setpts=PTS{spts}[pvz{i}_{j}]")
            else:
                parts.append(f"[pv{i}_{j}]trim=start={ps:.3f}:end={pe:.3f},"
                             f"setpts=(PTS-STARTPTS){spts}[pvz{i}_{j}]")
            tempo = "" if abs(f - 1.0) < 1e-9 else f",{_atempo_chain(f)}"
            # Joins INSIDE a sped segment meet two independently retimed
            # pieces: the waveform steps (a click measured at 2.25x the
            # local peak, W2 review). A 4 ms fade on each side of an
            # internal join removes the step without moving a sample's
            # time (the block length is exact either way).
            plen = (pe - ps) / f
            jf = ""
            if k > 1 and plen > 0.02:
                if j > 0:
                    jf += ",afade=t=in:st=0:d=0.004"
                if j < k - 1:
                    jf += f",afade=t=out:st={max(0.0, plen - 0.004):.6f}:d=0.004"
            parts.append(f"[pa{i}_{j}]atrim=start={ps:.3f}:end={pe:.3f},"
                         f"asetpts=PTS-STARTPTS{tempo},{AUDIO_NORM}{jf}"
                         f"[paz{i}_{j}]")
            p_acc += (pe - ps) / f
        # On the block clock the sped sound is padded or trimmed to its
        # block's exact length (a fraction of a frame), then faded at a cut.
        V = blk_len.get(("seg", i))
        tail = (f",apad=whole_dur={V:.6f},atrim=start=0:end={V:.6f}"
                if V is not None else "")
        tail += _join_fade_text(i, 0.0, V if V is not None
                                else seg_out_len[i])
        a_out = f"a_segr{i}" if tail else f"a_seg{i}"
        if k == 1:
            parts.append(f"[pvz{i}_0]null[segv{i}]")
            parts.append(f"[paz{i}_0]anull[{a_out}]")
        else:
            pairs = "".join(f"[pvz{i}_{j}][paz{i}_{j}]" for j in range(k))
            parts.append(f"{pairs}concat=n={k}:v=1:a=1[segv{i}][{a_out}]")
        if tail:
            parts.append(f"[{a_out}]{tail[1:]}[a_seg{i}]")

    # main segments: trim (+ censor regions), then (when needed) normalize
    # to the output frame. Skipped entirely for a canvas program (no [0]).
    if n >= 1:
        vsrc = "0:v"
        if src_lead > 0:
            parts.append(f"[0:v]{media.lead_vf(src_fps or fps)}[vlead]")
            vsrc = "vlead"
        if src_pad > 0:
            parts.append(f"[{vsrc}]tpad=stop_mode=clone:"
                         f"stop_duration={src_pad:.3f}[vpad]")
            vsrc = "vpad"
        # Repainted windows (round 92): each patch clip replaces its span of
        # the SOURCE stream, before any trim, speed, zoom or grade — so every
        # downstream stage reads the repainted pixels, exactly as it read a
        # cleaned source. setpts shifts the clip onto the source clock;
        # scale2ref pins it to the main stream's exact frame size (whatever
        # SAR/rotation the decoder produced); enable bounds the replacement
        # to the patch's own window and eof_action=pass hands the stream
        # back to the untouched source after the last patch frame.
        for pj, (pidx, pit) in enumerate(patch_inputs or []):
            # On the frame each patch frame was painted from (patch_clock):
            # the requested src_start ran the whole window a frame late.
            pps, pon, ppe = patch_clock(pit["src_start"], pit["src_end"],
                                        src_fps, focus_origin)
            parts.append(f"[{pidx}:v]setpts=PTS+{pps:.6f}/TB[ptc{pj}]")
            # The patch builder records display-sized, square-pixel frames.
            # Scale them back to the decoded source's pixel grid before the
            # source is normalized.  scale2ref looked convenient here, but
            # on FFmpeg 5/7 its reference output ends with the short patch and
            # truncates the entire programme.  The probed source dimensions
            # already include autorotation; scale also restores anamorphic SAR.
            patch_w = max(2, int(src_w or W or 1920))
            patch_h = max(2, int(src_h or H or 1080))
            parts.append(
                f"[ptc{pj}]scale={patch_w}:{patch_h}[pts{pj}]")
            # Spell out both framesync flags.  FFmpeg 7 (and the Debian
            # fallback build) can otherwise end the entire composed video
            # when this short secondary reaches EOF despite eof_action=pass;
            # with the renderer's output -shortest that truncated an 8s
            # programme to the patch window.  The primary must always run on.
            parts.append(f"[{vsrc}][pts{pj}]overlay=eof_action=pass:"
                         "shortest=0:repeatlast=0"
                         f":enable='between(t,{pon:.6f},{ppe:.6f})'"
                         f"[vptc{pj}]")
            vsrc = f"vptc{pj}"
    # Distant keep clusters read from their own bounded inputs (render_edl
    # opens them only when nothing touches the [0:v] stream before the trims
    # except a key on a still background). Decided here, before the key: a
    # key then runs once per cluster input instead of on the whole source.
    owners = None
    handle_owner = {}
    if main_video_inputs and n > 1 and not patch_inputs and src_pad <= 0 \
            and (not fx_taps or key_input is None) \
            and (key_input is None
                 or chroma_key.per_input_ok(key_input[1])):
        owners = []
        for seg_a, seg_b in keep:
            hit = [ix for ix, a, b in main_video_inputs
                   if a - 0.01 <= seg_a and seg_b <= b + 0.01]
            if not hit:
                owners = None
                break
            owners.append(hit[0])
        # A junction's source handles read the cluster input whose window
        # holds them (render_edl widens the windows by
        # KEEP_CLUSTER_HANDLE_PAD_S); one handle outside every window keeps
        # the single whole-source read (#93).
        if owners is not None and fx_taps:
            f3h = round(float(fps), 3)
            for sp in fx_juncs:
                for key in ("a_src", "b_src"):
                    src = sp.get(key)
                    if not src:
                        continue
                    i = src["seg"]
                    if key == "a_src":
                        h0 = float(keep[i][0])
                        h1 = h0 + (src["frames"] + sp["h"] + 2) / f3h
                    else:
                        h0 = float(src["start"])
                        h1 = float(keep[i][0]) + 2.0 / f3h
                    own = owners[i]
                    if not any(ix == own and a - 0.01 <= h0
                               and h1 <= b + 0.01
                               for ix, a, b in main_video_inputs):
                        owners, handle_owner = None, {}
                        break
                    handle_owner[(sp["k"], key)] = own
                if owners is None:
                    break
    if n >= 1 and key_input is not None and owners is None:
        # Chroma key (worker/chroma_key.py): the screen keyed out of the
        # SOURCE picture and the new background laid under it, so every
        # trim, framing, grade and caption downstream sees the composite.
        # Only the frames the edit keeps (and its fx handles) go through
        # it: a 60-minute upload cut to 10 keys 10 minutes, not 60.
        handle_s = max([float(sp.get("h") or 0) / float(fps or 30.0)
                        for sp in fx_juncs] or [0.0])
        sel = chroma_key.kept_select(keep, 1.0 + handle_s)
        if sel:
            parts.append(f"[{vsrc}]{sel}[vkeysel]")
            vsrc = "vkeysel"
        kparts, vsrc = chroma_key.graph_parts(
            vsrc, key_input[1], key_input[0], src_w or W, src_h or H)
        parts.extend(kparts)
    # With owners, each segment's video tap comes from the cluster input that
    # holds it; every frame it receives carries the same source timestamp
    # (-copyts) the single split delivered.
    handle_taps = {}
    if fx_taps and owners:
        # Source handles from their own cluster input (#93): one more output
        # of that input's split each, carrying the same source timestamps.
        t_n = 0
        for sp in fx_juncs:
            for key in ("a_src", "b_src"):
                if sp.get(key):
                    tap = f"fxh{t_n}"
                    t_n += 1
                    sp[key]["tap"] = tap
                    handle_taps.setdefault(
                        handle_owner[(sp["k"], key)], []).append(tap)
    elif fx_taps:
        # Source handles for fx junctions read the main picture like the
        # blocks do: one more tap each (no cluster read holds them all).
        taps = [f"fxh{i}" for i in range(sum(
            1 for sp in fx_juncs for key in ("a_src", "b_src")
            if sp.get(key)))]
        parts.append(f"[{vsrc}]split={len(taps) + 1}[fxsrc]"
                     + "".join(f"[{t}]" for t in taps))
        vsrc = "fxsrc"
        t_iter = iter(taps)
        for sp in fx_juncs:
            for key in ("a_src", "b_src"):
                if sp.get(key):
                    sp[key]["tap"] = next(t_iter)

    def _video_taps():
        uniq = list(dict.fromkeys(owners))
        bgs = {}
        if key_input is not None and key_input[0] is not None:
            # one still background, one copy per cluster's key
            bgs = {ix: f"kbg{ix}" for ix in uniq}
            parts.append(f"[{key_input[0]}:v]split={len(uniq)}"
                         + "".join(f"[{b}]" for b in bgs.values())
                         if len(uniq) > 1 else
                         f"[{key_input[0]}:v]null[{bgs[uniq[0]]}]")
        for ix in uniq:
            segs = [i for i, o in enumerate(owners) if o == ix]
            src = f"{ix}:v"
            if key_input is not None:
                kparts, src = chroma_key.graph_parts(
                    src, key_input[1], bgs.get(ix), src_w or W, src_h or H,
                    tag=f"ck{ix}_")
                parts.extend(kparts)
            outs = [f"vin{i}" for i in segs] + handle_taps.get(ix, [])
            if len(outs) == 1:
                parts.append(f"[{src}]null[{outs[0]}]")
            else:
                parts.append(f"[{src}]split={len(outs)}"
                             + "".join(f"[{o}]" for o in outs))

    if speed and n >= 1:
        # Speed path: every segment needs its own video AND audio tap.
        if n == 1:
            parts.append(f"[{vsrc}]null[vin0]")
            parts.append(f"[asrc]asplit={1 + len(rt_js)}[ain0]{rt_taps}"
                         if rt_js else "[asrc]anull[ain0]")
        else:
            if owners:
                _video_taps()
            else:
                parts.append(f"[{vsrc}]split=" + str(n)
                             + "".join(f"[vin{i}]" for i in range(n)))
            parts.append("[asrc]asplit=" + str(n + len(rt_js))
                         + "".join(f"[ain{i}]" for i in range(n)) + rt_taps)
        for i, (s, e) in enumerate(keep):
            _seg_pieces_video_audio(i, f"vin{i}", f"ain{i}", s, e)
    elif n == 1:
        _seg_video(0, vsrc, keep[0][0], keep[0][1])
        if rt_js:
            parts.append(f"[asrc]asplit={1 + len(rt_js)}[ain0]{rt_taps}")
        _seg_audio(0, "ain0" if rt_js else "asrc")
    elif n > 1:
        if owners:
            _video_taps()
        else:
            parts.append(f"[{vsrc}]split=" + str(n)
                         + "".join(f"[vin{i}]" for i in range(n)))
        parts.append("[asrc]asplit=" + str(n + len(rt_js))
                     + "".join(f"[ain{i}]" for i in range(n)) + rt_taps)
        for i, (s, e) in enumerate(keep):
            _seg_video(i, f"vin{i}", s, e)
            _seg_audio(i, f"ain{i}")
    if do_norm:
        # focus_track (round 100): a kept segment whose midpoint falls inside
        # a span crops on that span's own aim — how the crop FOLLOWS a subject
        # that sits in different places in different shots (the seeder splits
        # keep segments at shot cuts, so an aim change lands on a cut). No
        # track, or no covering span, keeps the single frame_focus exactly.
        # build_filtergraph splits LOCAL render blocks at focus edges above;
        # the EDL keep list remains the user's real editorial cuts and never
        # gains fake mid-word boundaries merely to express composition.
        _ftrack = focus_track

        def _frame_for(s, e):
            if not _ftrack:
                return frame_focus, mode
            # A block bounded by a handoff is judged on the composition's
            # own clock (the edge it stands for), not the frame-grid split:
            # one that OPENS at a handoff belongs to the span starting there,
            # even when a keep junction on the cut closes it a frame later.
            m = (handoff_of.get(s, s) + handoff_of.get(e, e)) / 2.0
            if s in handoff_of:
                m = max(m, handoff_of[s] + 1e-4)
            if e in handoff_of:
                m = min(m, handoff_of[e] - 1e-4)
            for sp in _ftrack:
                try:
                    if float(sp.get("t0", 0)) <= m <= float(sp.get("t1", 0)):
                        fx, fy = sp.get("x"), sp.get("y")
                        span_mode = sp.get("mode") or mode
                        if fx is None and fy is None:
                            return frame_focus, span_mode
                        return ((fx if fx is not None else
                                 (frame_focus[0] if frame_focus else None),
                                 fy if fy is not None else
                                 (frame_focus[1] if frame_focus else None)),
                                span_mode)
                except (TypeError, ValueError):
                    continue
            return frame_focus, mode

        # Face-following blocks (worker/follow.py) resample their moving
        # window like the camera does: linearly on a draft preview, cubic on
        # approval previews and finals.
        follow_interp = ("linear" if preview
                         and _PREVIEW_QUALITY.get() != "approval" else None)
        _fspans = follow.frame_spans(edl)
        _fills = photo_craft.fill_items(edl)

        def _follow_of(i, span):
            """The block's follow on its own clock: (time_map, key_span,
            key times shifted to the block) — speed pieces map the block's
            program seconds onto the source clock."""
            s_, e_ = keep[i]
            ts_, xs_, ys_ = follow.keys_of(span)
            tmap = follow.block_time_map(seg_pcs[i], s_) if speed else None
            return (tmap, None if tmap is None else (0.0, e_ - s_),
                    [t - s_ for t in ts_], xs_, ys_)

        def _fill_of(i):
            """(item, span) when block i's picture is on its blurred copy."""
            return photo_craft.fill_at(_fills, _block_mid(*keep[i])) \
                if _fills else None

        def _full_frame(i, in_label, out_label, uid, mask=False):
            """Block i composed as the program shows it full-frame.
            ``mask``: the same geometry for a program-matte block (no grade;
            a blurred-backdrop pad is a black one — the backdrop is not the
            subject)."""
            seg_focus, seg_mode = _frame_for(*keep[i])
            grade = None if mask else block_grade
            if mask and seg_mode == "pad_blur":
                seg_mode = "pad"
            fill = _fill_of(i) if not mask else None
            if fill:
                _normalize_video(parts, in_label, out_label, W, H, fps,
                                 seg_mode, uid, seg_dur=seg_out_len[i],
                                 frames=blk_frames.get(("seg", i)),
                                 grade=grade, src_size=main_src_size,
                                 fill=fill)
                return fill if main_src_size else None
            fspan = (follow.span_at(_fspans, _block_mid(*keep[i]))
                     if _fspans and seg_mode == "crop" else None)
            if fspan and main_src_size and follow.moves(fspan):
                _follow_video(parts, in_label, out_label, W, H, fps,
                              uid, _follow_of(i, fspan), seg_out_len[i],
                              blk_frames.get(("seg", i)), main_src_size,
                              (edl.get("frame") or {}).get("picture"),
                              grade, follow_interp)
                return
            if fspan:
                # one held position: the static crop, aimed there
                seg_focus = follow.centre_at(fspan, _block_mid(*keep[i]))
            _normalize_video(parts, in_label, out_label, W, H, fps,
                             seg_mode, uid, focus=seg_focus,
                             seg_dur=seg_out_len[i],
                             frames=blk_frames.get(("seg", i)),
                             picture=(edl.get("frame") or {}).get("picture"),
                             grade=grade, src_size=main_src_size)

        def _card_block(i, seg_in, out_label, uid, under=None, mask=False):
            """Block i composed for its source-fed card (``mask``: the same
            panels for a program-matte block — no grade, grain, tag or
            conceal: geometry only)."""
            cspan = card_layout[i][2] if len(card_layout[i]) > 2 else None
            pspans = card_layout[i][4] if len(card_layout[i]) > 4 else None
            picture_cards.layout_filter(
                parts, seg_in, out_label, W, H, fps,
                card_layout[i][0], uid, src_size=main_src_size,
                seg_dur=seg_out_len[i],
                grade=None if mask else block_grade,
                tag=None if mask else card_layout[i][1],
                frames=blk_frames.get(("seg", i)),
                follow_block=(_follow_of(i, cspan) + (follow_interp,)
                              if cspan and follow.moves(cspan) else None),
                bounded=bool(len(card_layout[i]) > 3
                             and card_layout[i][3]),
                under=under, dissolve=card_dissolve.get(i) if under else None,
                panel_follow=[_follow_of(i, sp) + (follow_interp,)
                              if sp and follow.moves(sp) else None
                              for sp in pspans] if pspans else None,
                grain=(None if mask else card_layout[i][5]
                       if len(card_layout[i]) > 5 else None),
                panel_conceal=(None if mask else card_layout[i][6]
                               if len(card_layout[i]) > 6 else None))

        def _shared_key(i):
            """What block i's picture chain depends on, when it is the plain
            _normalize_video chain on the block clock (else None): blocks
            with the same key draw the same picture from the same frames."""
            if i in card_layout or blk_frames.get(("seg", i)) is None \
                    or seg_out_len[i] is None or _fill_of(i):
                return None
            seg_focus, seg_mode = _frame_for(*keep[i])
            if _fspans and seg_mode == "crop" and \
                    follow.span_at(_fspans, _block_mid(*keep[i])):
                return None
            return (seg_focus, seg_mode)

        def _shared_picture(run, key):
            """Blocks ``run`` through ONE picture chain (p6311, ticket 1844).

            Every block's chain (scale, crop, blurred backdrop, grade) keeps
            its frame pools for the life of the graph, so memory grew with
            the number of cuts: 156 spans of one 41 s upload peaked at 2.4-
            2.8 GB and the executor's OOM killer took every dissolve. Here
            each block is first put on its exact frames (block_tail's clock,
            at source size: same frames, same count), the run is joined, the
            picture is drawn once, and each block is cut back out by frame
            count. The same frames meet the same per-frame filters, so the
            picture is identical; the chain is one, however many cuts."""
            seg_focus, seg_mode = key
            u = f"sp{run[0]}"
            for i in run:
                nf = max(1, int(blk_frames[("seg", i)]))
                parts.append(f"[segv{i}]tpad=stop_mode=clone:stop=2,"
                             f"fps={fps:.3f},trim=end_frame={nf},"
                             f"setpts=PTS-STARTPTS[{u}c{i}]")
            # Restamped by frame number: the blocks are already exactly
            # their frames, and concat's own offsets (a 1-frame block's
            # length) must not let `fps` drop or repeat one.
            parts.append("".join(f"[{u}c{i}]" for i in run)
                         + f"concat=n={len(run)}:v=1:a=0,settb=AVTB,"
                         f"setpts='round(N/{fxprims.fps3(fps):.3f}/TB)'"
                         f"[{u}r]")
            _normalize_video(parts, f"{u}r", f"{u}p", W, H, fps, seg_mode, u,
                             focus=seg_focus,
                             picture=(edl.get("frame") or {}).get("picture"),
                             grade=block_grade, src_size=main_src_size)
            parts.append(f"[{u}p]split={len(run)}"
                         + "".join(f"[{u}s{i}]" for i in run))
            at = 0
            for i in run:
                nf = max(1, int(blk_frames[("seg", i)]))
                parts.append(f"[{u}s{i}]trim=start_frame={at}:end_frame="
                             f"{at + nf},setpts=PTS-STARTPTS[v_seg{i}]")
                at += nf

        shared = {}
        if n >= SHARED_PICTURE_MIN_BLOCKS:
            keys = [_shared_key(i) for i in range(n)]
            i = 0
            while i < n:
                j = i
                while keys[i] is not None and j + 1 < n \
                        and keys[j + 1] == keys[i]:
                    j += 1
                if j > i:
                    shared[i] = list(range(i, j + 1))
                    for k in range(i + 1, j + 1):
                        shared[k] = None
                i = j + 1

        for i in range(n):
            # frame_focus reaches ONLY the main footage: the focus point was
            # measured on the source video, so inserts (below) keep the
            # center crop.
            if i in shared:
                if shared[i]:
                    _shared_picture(shared[i], _shared_key(i))
                continue
            if i in card_layout:
                cspan = card_layout[i][2] if len(card_layout[i]) > 2 else None
                pspans = card_layout[i][4] if len(card_layout[i]) > 4 else None
                under, seg_in = None, f"segv{i}"
                if i in card_dissolve:
                    # the shot itself, for the panels to dissolve over
                    parts.append(f"[segv{i}]split[segv{i}u][segv{i}l]")
                    _full_frame(i, f"segv{i}u", f"v_seg{i}u", f"s{i}u")
                    under, seg_in = f"v_seg{i}u", f"segv{i}l"
                picture_cards.layout_filter(
                    parts, seg_in, f"v_seg{i}", W, H, fps,
                    card_layout[i][0], f"s{i}", src_size=main_src_size,
                    seg_dur=seg_out_len[i], grade=block_grade,
                    tag=card_layout[i][1], frames=blk_frames.get(("seg", i)),
                    follow_block=(_follow_of(i, cspan) + (follow_interp,)
                                  if cspan and follow.moves(cspan) else None),
                    bounded=bool(len(card_layout[i]) > 3
                                 and card_layout[i][3]),
                    under=under, dissolve=card_dissolve.get(i),
                    panel_follow=[_follow_of(i, sp) + (follow_interp,)
                                  if sp and follow.moves(sp) else None
                                  for sp in pspans] if pspans else None,
                    grain=card_layout[i][5] if len(card_layout[i]) > 5 else None,
                    panel_conceal=(card_layout[i][6] if len(card_layout[i]) > 6
                                   else None))
                continue
            drew = _full_frame(i, f"segv{i}", f"v_seg{i}", f"s{i}")
            if drew:
                fill_drawn.add((drew[0].get("id"), drew[1].get("t0")))

    # insert blocks: trim to their window (source_start_s picks where in
    # the clip the window starts), normalize like everything else
    sil_i = 0
    insert_motion = []                  # (insert index, motion, duration)
    seg_vlab = {}                       # segment i -> its block's label
    for j, (idx, item, ins_audio) in enumerate(insert_inputs):
        dur = float(item["duration_s"])
        if j in hold_prev:
            # The held frame: the previous block's last frame, cloned for
            # this block's frames (hold_video_parts), dimmed when asked.
            i_prev = hold_prev[j]
            parts.append(f"[v_seg{i_prev}]split[v_seg{i_prev}h][vhold{j}]")
            seg_vlab[i_prev] = f"v_seg{i_prev}h"
            hold_label = f"v_ins{j}raw" if i_prev in card_layout else f"v_ins{j}"
            parts.extend(hold_video_parts(
                f"vhold{j}", hold_label, blk_frames[("seg", i_prev)],
                blk_frames[("ins", j)], (item.get("hold") or {}).get("dim"),
                tag=f"hd{j}"))
            if i_prev in card_layout:
                # Explicitly retain the panel identity on tpad-created frames.
                parts.append(f"[{hold_label}]metadata=mode=add:"
                             f"key={picture_cards.LAYOUT_TAG_KEY}:"
                             f"value={card_layout[i_prev][1]}[v_ins{j}]")
            V = blk_len.get(("ins", j))
            if j in rt_js:
                parts.append(f"[art{j}]" + hold_audio_chain(
                    hold_room_tone(item), V if V is not None else dur)
                    + f"[a_ins{j}]")
            else:
                end = f"{V:.6f}" if V is not None else f"{dur:.3f}"
                parts.append(f"[sil{sil_i}]atrim=start=0:end={end},"
                             f"asetpts=PTS-STARTPTS,{AUDIO_NORM}[a_ins{j}]")
                sil_i += 1
            continue
        off = float(item.get("source_start_s") or 0.0) \
            if item["kind"] != "image" else 0.0
        # rate (round 76): the spliced clip plays FASTER in place — the
        # block still occupies duration_s of the program, but consumes
        # duration_s*rate of source. rate None/1.0 emits the exact legacy
        # strings (tests pin whole filtergraphs, and cached renders match
        # by EDL signature that _sig_canon keeps stable for None).
        rate = float(item.get("rate") or 1.0) if item["kind"] != "image" \
            else 1.0
        if abs(rate - 1.0) > 1e-6:
            parts.append(
                f"[{idx}:v]trim=start={off:.3f}:end={off + dur * rate:.3f},"
                f"setpts=(PTS-STARTPTS)/{rate:.4f}[insv{j}]")
        else:
            parts.append(f"[{idx}:v]trim=start={off:.3f}:end={off + dur:.3f},"
                         f"setpts=PTS-STARTPTS[insv{j}]")
        # crop (round 77): the scene IS one region of the clip — cut it out
        # before normalizing, and normalize with 'pad' so the strip lands
        # letterboxed at full width instead of being cover-cropped back to
        # the canvas (which would undo the crop). trunc(.../2)*2 keeps the
        # dims legal for yuv420p. crop None emits the exact legacy chain.
        # fit (round 79): a per-insert override of the program frame mode —
        # 'pad' shows the whole picture letterboxed instead of cover-cropping
        # it to the canvas. None emits the exact legacy chain.
        crop = item.get("crop")
        ins_in, imode = f"insv{j}", (item.get("fit") or mode)
        rotation = int(item.get("rotation") or 0) % 360
        if rotation:
            if rotation == 90:
                rot_filter = "transpose=clock"
            elif rotation == 180:
                rot_filter = "hflip,vflip"
            else:
                rot_filter = "transpose=cclock"
            parts.append(f"[{ins_in}]{rot_filter}[insvr{j}]")
            ins_in = f"insvr{j}"
        if crop:
            cx0, cy0, cx1, cy1 = (float(c) for c in crop)
            parts.append(
                f"[{ins_in}]crop=trunc(iw*{cx1 - cx0:.4f}/2)*2"
                f":trunc(ih*{cy1 - cy0:.4f}/2)*2"
                f":trunc(iw*{cx0:.4f}/2)*2"
                f":trunc(ih*{cy0:.4f}/2)*2[insvc{j}]")
            ins_in, imode = f"insvc{j}", "pad"
        # Local camera motion on any insert (a push or pan that keeps a
        # still alive). It is NOT applied here per block any more: all
        # inserts' moves ride ONE sub-pixel camera chain right after the
        # concat below, as Shots on each insert's program window (zoompan's
        # whole-pixel crop stair-stepped every edge of a photo through the
        # push, and a perspective filter per insert would cost a full-frame
        # sampling map each). No motion keeps the legacy block graph
        # byte-identical.
        motion = item.get("motion")
        if motion:
            insert_motion.append((j, motion, dur))
        _normalize_video(parts, ins_in, f"v_ins{j}", W, H, fps,
                         imode, f"i{j}", seg_dur=dur,
                         picture=(edl.get("frame") or {}).get("picture"),
                         grade=block_grade,
                         frames=blk_frames.get(("ins", j)))
        # On the block clock the block's sound is exactly its frames long.
        V = blk_len.get(("ins", j))
        pad = (f"apad=whole_dur={V:.6f},atrim=start=0:end={V:.6f}"
               if V is not None else f"apad=whole_dur={dur:.3f}")
        if ins_audio:
            if abs(rate - 1.0) > 1e-6:
                parts.append(
                    f"[{idx}:a]atrim=start={off:.3f}"
                    f":end={off + dur * rate:.3f},"
                    f"asetpts=PTS-STARTPTS,{_atempo_chain(rate)},"
                    f"{AUDIO_NORM},{pad}[a_ins{j}]")
            else:
                parts.append(f"[{idx}:a]atrim=start={off:.3f}"
                             f":end={off + dur:.3f},"
                             f"asetpts=PTS-STARTPTS,{AUDIO_NORM},"
                             f"{pad}[a_ins{j}]")
        elif j in rt_js:
            # a hold with no composed frame before it: its stored still,
            # with the room tone all the same
            parts.append(f"[art{j}]" + hold_audio_chain(
                hold_room_tone(item), V if V is not None else dur)
                + f"[a_ins{j}]")
        else:
            end = f"{V:.6f}" if V is not None else f"{dur:.3f}"
            parts.append(f"[sil{sil_i}]atrim=start=0:end={end},"
                         f"asetpts=PTS-STARTPTS,{AUDIO_NORM}[a_ins{j}]")
            sil_i += 1

    # ---- the program matte's blocks (Wave 1, track 1A) -------------------
    # Every render block again, on the matte (worker/matte_track.py): the
    # source-clock mask trimmed exactly like the picture's block (same span,
    # same speed pieces), then the same normalize / follow / card geometry
    # and the same block tail — so each mask frame lands on the picture
    # frame it was measured on, cut for cut, reframe for reframe. Inserts
    # are black (no main-footage subject); a payoff hold holds the matte's
    # last frame like the picture's.
    pm_blk = {}                     # (label, kind, idx) -> mask block label
    pm_up = {}                      # label -> its upscale to the source size
    pm_grid = pm_cover = None
    if pm is not None and do_norm and n > 0:
        grid = pm_grid = (focus_origin if focus_origin is not None else 0.0,
                          float(src_fps or fps))
        # Only the blocks under a window someone asked for carry the
        # matte; every other block is black (inert) and costs nothing —
        # one text behind the subject in a minute-long program decodes and
        # reframes the matte of its own seconds, not the minute's.
        seg_win, acc_ = {}, 0.0
        for kind_, idx_, L_ in order:
            Lb = blk_len.get((kind_, idx_), L_)
            if kind_ == "seg":
                seg_win[idx_] = (acc_, acc_ + Lb)
            elif idx_ in hold_prev:
                a_, b_ = seg_win[hold_prev[idx_]]
                seg_win[hold_prev[idx_]] = (a_, acc_ + Lb)   # it holds on
            acc_ += Lb
        f3k = round(float(fps), 3)
        pm_need = {i for i in range(n)
                   if not blk_frames.get(("seg", i))
                   or any(t1 > seg_win[i][0] - 2.0 / f3k
                          and t0 < seg_win[i][1] + 2.0 / f3k
                          for t0, t1, *_r in pm.wants)}
        cover = pm_cover = [(float(s), float(_video_end(i, e)))
                            for i, (s, e) in enumerate(keep)
                            if i in pm_need] or [(float(keep[0][0]),
                                                  float(keep[0][1]))]
        f3j = round(float(fps), 3)
        for sp_ in fx_juncs:
            # junction handles read past an out-point / before an in-point
            for key_ in ("a_src", "b_src"):
                hs = sp_.get(key_)
                if not hs:
                    continue
                s0 = float(keep[hs["seg"]][0])
                if key_ == "a_src":
                    cover.append((s0, s0 + (hs["frames"] + sp_["h"] + 2)
                                  / f3j))
                else:
                    cover.append((float(hs["start"]), s0 + 2.0 / f3j))
        for lab in pm.streams():
            x = lab[0]
            dims = pm.dims(lab)
            up = ""
            if main_src_size and tuple(dims) != tuple(main_src_size):
                up = (f",scale={main_src_size[0]}:{main_src_size[1]}"
                      ":flags=bilinear,format=gray")
            pm_up[lab] = up
            for i, (s, e) in enumerate(keep):
                if i not in pm_need:
                    nf = blk_frames[("seg", i)]
                    parts.append(f"color=c=black:s={W}x{H}:r={f3k:.3f}:"
                                 f"d={(nf + 2) / f3k:.6f},format=gray,"
                                 f"trim=end_frame={nf},setpts=PTS-STARTPTS"
                                 f"[pm{x}b{i}]")
                    pm_blk[(lab, "seg", i)] = f"pm{x}b{i}"
                    continue
                tap = pm.source_tap(parts, lab, cover, grid)
                raw = f"pm{x}r{i}"
                if speed:
                    pcs = seg_pcs[i]
                    qs = [f"pm{x}q{i}_{j}" for j in range(len(pcs))]
                    parts.append(f"[{tap}]split={len(qs)}"
                                 + "".join(f"[{q}]" for q in qs)
                                 if len(qs) > 1 else f"[{tap}]null[{qs[0]}]")
                    zs = []
                    for j, (ps, pe, f) in enumerate(pcs):
                        spts = "" if abs(f - 1.0) < 1e-9 else f"/{f:.4f}"
                        parts.append(f"[{qs[j]}]trim=start={ps:.3f}:"
                                     f"end={pe:.3f},setpts=(PTS-STARTPTS)"
                                     f"{spts}[pm{x}z{i}_{j}]")
                        zs.append(f"pm{x}z{i}_{j}")
                    parts.append(f"[{zs[0]}]null{up}[{raw}]" if len(zs) == 1
                                 else "".join(f"[{z}]" for z in zs)
                                 + f"concat=n={len(zs)}:v=1:a=0{up}[{raw}]")
                else:
                    ev = _video_end(i, e)
                    parts.append(f"[{tap}]trim=start={s:.3f}:end={ev:.3f},"
                                 f"setpts=PTS-STARTPTS{up}[{raw}]")
                out = f"pm{x}b{i}"
                mark = len(parts)
                if i in card_layout:
                    under = None
                    if i in card_dissolve:
                        parts.append(f"[{raw}]split[{raw}u][{raw}l]")
                        _full_frame(i, f"{raw}u", f"{out}u", f"m{x}{i}u",
                                    mask=True)
                        under, raw = f"{out}u", f"{raw}l"
                    _card_block(i, raw, f"{out}y", f"m{x}{i}", under=under,
                                mask=True)
                else:
                    _full_frame(i, raw, f"{out}y", f"m{x}{i}", mask=True)
                _mask_kernels(parts, mark)
                parts.append(f"[{out}y]format=gray[{out}]")
                pm_blk[(lab, "seg", i)] = out
            f3 = round(float(fps), 3)
            for j, (_idx, item, _ha) in enumerate(insert_inputs):
                nf = blk_frames.get(("ins", j))
                out = f"pm{x}i{j}"
                if j in hold_prev:
                    i_prev = hold_prev[j]
                    prev = pm_blk[(lab, "seg", i_prev)]
                    parts.append(f"[{prev}]split[{prev}h][{out}s]")
                    pm_blk[(lab, "seg", i_prev)] = f"{prev}h"
                    parts.extend(hold_video_parts(
                        f"{out}s", f"{out}y", blk_frames[("seg", i_prev)],
                        nf, None, tag=f"pm{x}h{j}"))
                    parts.append(f"[{out}y]format=gray[{out}]")
                elif nf:
                    parts.append(f"color=c=black:s={W}x{H}:r={f3:.3f}:"
                                 f"d={(nf + 2) / f3:.6f},format=gray,"
                                 f"trim=end_frame={nf},setpts=PTS-STARTPTS"
                                 f"[{out}]")
                else:
                    dur = float(item["duration_s"])
                    parts.append(f"color=c=black:s={W}x{H}:r={f3:.3f}:"
                                 f"d={dur + 0.5:.6f},format=gray,"
                                 f"trim=end={dur:.3f},setpts=PTS-STARTPTS"
                                 f"[{out}]")
                pm_blk[(lab, "ins", j)] = out
    elif pm is not None:
        pm = None                   # no block chain to mirror: no matte

    # program order: inserts splice at their keep boundary, before the
    # segment that starts there (mirrors Timeline)
    blocks, ins_j, pre = [], 0, 0.0
    # Which EDL block each render block belongs to: focus and card edges
    # split kept segments into several local blocks, and a junction between
    # two pieces of one segment is not a cut.
    edl_keep = [(float(k[0]), float(k[1])) for k in edl.get("keep") or []]

    def _origin(s, e):
        for j, (a, b) in enumerate(edl_keep):
            if a - 1e-6 <= s and e <= b + 1e-6:
                return ("seg", j)
        return ("local", s)

    blk_tags = []
    at_list = [tl.ins[j][0] for j in range(len(insert_inputs))]
    for i, (s, e) in enumerate(keep):
        while ins_j < len(insert_inputs) and at_list[ins_j] <= pre + 1e-6:
            blocks.append((f"v_ins{ins_j}", f"a_ins{ins_j}", blk_len.get(
                ("ins", ins_j),
                float(insert_inputs[ins_j][1]["duration_s"]))))
            blk_tags.append(("ins", ins_j))
            ins_j += 1
        # seg_out_len, not e - s: a sped segment's block duration is its
        # REMAPPED length (identical to e - s when no speed spans exist).
        # On the block clock, its exact frames.
        blocks.append((seg_vlab.get(i, f"v_seg{i}"), f"a_seg{i}",
                       blk_len.get(("seg", i), seg_out_len[i])))
        blk_tags.append(_origin(s, e))
        pre += seg_out_len[i]
    while ins_j < len(insert_inputs):
        blocks.append((f"v_ins{ins_j}", f"a_ins{ins_j}", blk_len.get(
            ("ins", ins_j), float(insert_inputs[ins_j][1]["duration_s"]))))
        blk_tags.append(("ins", ins_j))
        ins_j += 1

    # Transitions: a junction effect at every cut/insert boundary, chosen
    # from TRANSITION_STYLES. Every style is duration-preserving by
    # construction — each block animates within its own footage (video only;
    # audio concat is untouched), so no timeline math anywhere changes.
    # Styles that manufacture geometry (whip/zoom_punch) forced do_norm
    # above, so W/H/fps here are the real per-block dimensions.
    trans_post = None    # (style, tdur) applied ONCE after concat, not per block
    # WHICH junctions get one. Not all of them, by default — after cut_silences
    # nearly every junction is a jump cut inside one continuous shot, and a
    # full-screen effect every couple of seconds through footage that never
    # changed scene is what a real user shipped and called broken. The set is
    # resolved by timeline.transition_junctions so this and set_transitions'
    # own count can never disagree; scope 'every_cut' returns all of them.
    junctions = (_render_junctions(edl, index, blk_tags)
                 if transition and len(blocks) > 1 else set())
    if transition and len(blocks) > 1 and not junctions:
        transition = None       # nothing qualified — emit clean hard cuts
    if transition and len(blocks) > 1:
        tdur = float(transition.get("duration_s") or 0.3)
        style = transition.get("style") or "dip_black"
        nb = len(blocks)
        if style in ("whip_left", "whip_right", "zoom_punch"):
            # Geometry-manufacturing styles run as ONE post-concat instance
            # (below): per-block emission put a full-resolution overlay/
            # color/zoompan chain in the graph for EVERY block, so graph
            # size and filter frame queues scaled with the cut count on the
            # OOM-prone 1-vCPU worker. dip/flash/glitch stay per block —
            # fade/eq/rgbashift are cheap and enable-gated.
            trans_post = (style, tdur)
        else:
            faded = []
            for k, (vlab, alab, bd) in enumerate(blocks):
                td = min(tdur, max(0.0, bd / 2 - 0.05))
                # `first`/`last` have always meant "no incoming edge" / "no
                # outgoing edge" — they were just spelled as the ends of the
                # timeline because every junction qualified. Now a junction
                # only exists where transition_junctions says so, and the two
                # ends fall out for free (junction -1 and junction nb-1 are
                # never in the set).
                first = (k - 1) not in junctions
                last = k not in junctions
                if td < 0.05 or (first and last):
                    faded.append((vlab, alab, bd))
                    continue
                out_lab = f"vtr{k}"
                # edge windows this block participates in (an interior block
                # has both: an incoming edge at t=0, an outgoing edge at bd)
                spans = []
                if not first:
                    spans.append((0.0, td))
                if not last:
                    spans.append((max(0.0, bd - td), bd))
                en = "+".join(f"between(t,{a:.3f},{b:.3f})"
                              for a, b in spans)
                if style in ("dip_black", "dip_white"):
                    tcolor = "white" if style == "dip_white" else "black"
                    chain = []
                    if not first:
                        chain.append(f"fade=t=in:st=0:d={td:.2f}:c={tcolor}")
                    if not last:
                        chain.append(f"fade=t=out:st={max(0.0, bd - td):.2f}:"
                                     f"d={td:.2f}:c={tcolor}")
                    parts.append(f"[{vlab}]{','.join(chain)}[{out_lab}]")
                elif style == "flash":
                    # Additive white pop peaking exactly ON the cut — eq's
                    # brightness accepts a per-frame expression, so the ramp
                    # is continuous, unlike a dip's fade-through.
                    terms = []
                    if not last:
                        terms.append(
                            f"0.85*max(0,1-({bd:.3f}-t)/{td:.3f})")
                    if not first:
                        terms.append(f"0.85*max(0,1-t/{td:.3f})")
                    parts.append(f"[{vlab}]eq=brightness='{'+'.join(terms)}'"
                                 f":eval=frame[{out_lab}]")
                elif style == "glitch":
                    rr = max(4, int(round((W or 1280) * 0.008)))
                    parts.append(
                        f"[{vlab}]rgbashift=rh={rr}:bh=-{rr}:enable='{en}',"
                        f"noise=alls=18:allf=t:enable='{en}'[{out_lab}]")
                else:
                    faded.append((vlab, alab, bd))
                    continue
                faded.append((out_lab, alab, bd))
            blocks = faded

    # ---- fx junctions (Wave 0 seams, INTERFACES.md §4.4) ----------------
    # Each junction item's cut gets two 2h-frame streams: the outgoing
    # block's last h frames + h frames of its footage past the out-point,
    # and h frames before the incoming block's in-point + its first h
    # frames (the edge frame frozen where there is no source handle). The
    # compiled window replaces program frames [cut-h, cut+h) after concat.
    # No junction items: nothing here runs.
    fx_windows = []
    pm_blk_taps = {}

    def pm_blk_tap(lab, kind, idx):
        """A program-matte block, shared by the matte's concat and any
        junction handle that asks for it (matte_track.Tap)."""
        key = (lab, kind, idx)
        if key not in pm_blk_taps:
            pm_blk_taps[key] = matte_track.Tap(pm_blk[key])
            pm.extra_taps.append(pm_blk_taps[key])
        return pm_blk_taps[key]

    def _pm_handle(spec, side):
        """fxgraph.handle_matte for one junction side (INTERFACES_W1.md
        §1.2): the person matte of the side's 2h-frame handle stream — the
        block's own last (first) h matte frames and h frames of the matte
        measured past its out-point (before its in-point), normalized like
        the picture's handle; frozen where the picture's edge frame is."""
        if pm is None or "person" not in pm.streams():
            return None
        lab, h, ka = "person", spec["h"], spec["k"]
        k = ka if side == "a" else ka + 1
        kind, idx, _L = order[k]
        f3 = round(float(fps), 3)
        uu = f"pmpj{ka}{side}"
        own = pm_blk_tap(lab, kind, idx).take()
        nb = blk_frames[(kind, idx)]
        sel = (f"trim=start_frame={max(0, nb - h)}" if side == "a"
               else f"trim=end_frame={h}")
        parts.append(f"[{own}]{sel},setpts=PTS-STARTPTS[{uu}o]")
        src = spec.get(f"{side}_src")
        tail = f"fps={f3:.3f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p"
        if not src:
            pad = (f"tpad=stop_mode=clone:stop={h}" if side == "a"
                   else f"tpad=start_mode=clone:start={h}")
            parts.append(f"[{uu}o]{pad},{tail},format=gray[{uu}m]")
            return f"{uu}m"
        i = src["seg"]
        if side == "a":
            a0 = float(keep[i][0])
            a1 = a0 + (src["frames"] + h + 2) / f3
            pick = (f"trim=start_frame={src['frames']}:"
                    f"end_frame={src['frames'] + h}")
        else:
            a0 = float(src["start"])
            a1 = float(keep[i][0]) + 2.0 / f3
            pick = f"trim=end_frame={h}"
        tap = pm.source_tap(parts, lab, pm_cover, pm_grid)
        parts.append(f"[{tap}]trim=start={a0:.3f}:end={a1:.3f},"
                     f"setpts=PTS-STARTPTS,fps={f3:.3f},{pick},"
                     f"setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop={h},"
                     f"trim=end_frame={h}{pm_up[lab]}[{uu}r]")
        seg_focus, seg_mode = _frame_for(*keep[i])
        if seg_mode == "pad_blur":
            seg_mode = "pad"
        fspan = (follow.span_at(_fspans, _block_mid(*keep[i]))
                 if _fspans and seg_mode == "crop" else None)
        if fspan:
            edge = float(keep[i][1]) if side == "a" else float(keep[i][0])
            seg_focus = follow.centre_at(fspan, edge)
        mark = len(parts)
        _normalize_video(parts, f"{uu}r", f"{uu}h", W, H, fps, seg_mode,
                         f"{uu}n", focus=seg_focus, seg_dur=h / f3, frames=h,
                         picture=(edl.get("frame") or {}).get("picture"),
                         grade=None, src_size=main_src_size)
        _mask_kernels(parts, mark)
        pair = (f"[{uu}o][{uu}h]" if side == "a" else f"[{uu}h][{uu}o]")
        parts.append(f"{pair}concat=n=2:v=1:a=0,{tail},format=gray[{uu}m]")
        return f"{uu}m"

    # Many windows are drawn through shared chains (fxgraph.batch_junctions):
    # a chain per window held its frame pools for the whole render.
    batching = len(fx_juncs) >= SHARED_PICTURE_MIN_BLOCKS and max(
        blk_frames[order[sp["k"] + 1][:2]] for sp in fx_juncs) \
        <= JUNCTION_POOL_FRAMES * len(fx_juncs)
    if batching:
        fxgraph.batch_junctions(parts, fx_plan)
    # [key, [(raw label, out label, h)]]: source handles drawn through one
    # picture chain per side and look (_shared_handles)
    handle_batch = [] if batching else None

    def _shared_handles(groups):
        """Source handles through ONE picture chain per side and look
        (ticket 1844, after review).

        Each handle is h frames of the source past a cut, drawn through its
        own scale, crop, blurred backdrop and grade: two chains a window,
        each keeping its frame pools for the whole render (80 dissolves on
        jump cuts: 159 backdrops, 1.8 GB at 1080x1920). Here a group's
        handles, each already exactly its h frames on the render clock, are
        joined in program order, drawn once and cut back out by frame
        count: the same frames meet the same per-frame filters, so every
        handle is the picture it was alone."""
        picture = (edl.get("frame") or {}).get("picture")
        f3s = fxprims.fps3(fps)
        for g, ((side, seg_mode, seg_focus), rows) in enumerate(groups):
            if len(rows) == 1:
                raw, out, hh = rows[0]
                _normalize_video(parts, raw, out, W, H, fps, seg_mode,
                                 out[:-1] + "n", focus=seg_focus,
                                 seg_dur=hh / f3s, frames=hh,
                                 picture=picture, grade=block_grade,
                                 src_size=main_src_size)
                continue
            u = f"hs{side}{g}"
            total = sum(hh for _r, _o, hh in rows)
            parts.append("".join(f"[{raw}]" for raw, _o, _h in rows)
                         + f"concat=n={len(rows)}:v=1:a=0,settb=AVTB,"
                         f"setpts='round(N/{f3s:.3f}/TB)'[{u}r]")
            _normalize_video(parts, f"{u}r", f"{u}p", W, H, fps, seg_mode, u,
                             focus=seg_focus, seg_dur=total / f3s,
                             frames=total, picture=picture,
                             grade=block_grade, src_size=main_src_size)
            parts.append(f"[{u}p]split={len(rows)}"
                         + "".join(f"[{u}s{k}]" for k in range(len(rows))))
            at = 0
            for k, (_raw, out, hh) in enumerate(rows):
                parts.append(f"[{u}s{k}]trim=start_frame={at}:end_frame="
                             f"{at + hh},setpts=PTS-STARTPTS[{out}]")
                at += hh
    for spec in fx_juncs:
        h, ka, kb = spec["h"], spec["k"], spec["k"] + 1
        u = f"fxj{ka}"
        f3 = round(float(fps), 3)
        tail = f"fps={f3:.3f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p"

        def _own(k, side):
            vlab, alab, bd = blocks[k]
            parts.append(f"[{vlab}]split[{vlab}{u}{side}][{u}{side}t]")
            blocks[k] = (f"{vlab}{u}{side}", alab, bd)
            nb = blk_frames[order[k][:2]]
            if side == "a":
                parts.append(f"[{u}at]trim=start_frame={max(0, nb - h)},"
                             f"setpts=PTS-STARTPTS[{u}ao]")
            else:
                parts.append(f"[{u}bt]trim=end_frame={h},"
                             f"setpts=PTS-STARTPTS[{u}bo]")
            return f"{u}{side}o"

        def _handle(src, side):
            # the block's own frame grid: same trim start, same fps, so
            # handle frame j is the frame the block would have shown next
            i = src["seg"]
            if side == "a":
                a0 = float(keep[i][0])
                a1 = a0 + (src["frames"] + h + 2) / f3
                sel = (f"trim=start_frame={src['frames']}:"
                       f"end_frame={src['frames'] + h}")
            else:
                a0 = float(src["start"])
                a1 = float(keep[i][0]) + 2.0 / f3
                sel = f"trim=end_frame={h}"
            parts.append(f"[{src['tap']}]trim=start={a0:.3f}:end={a1:.3f},"
                         f"setpts=PTS-STARTPTS,fps={f3:.3f},{sel},"
                         f"setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop={h},"
                         f"trim=end_frame={h}[{u}{side}r]")
            seg_focus, seg_mode = _frame_for(*keep[i])
            fspan = (follow.span_at(_fspans, _block_mid(*keep[i]))
                     if _fspans and seg_mode == "crop" else None)
            if fspan:
                edge = float(keep[i][1]) if side == "a" else float(keep[i][0])
                seg_focus = follow.centre_at(fspan, edge)
            hfill = _fill_of(i)
            if handle_batch is not None and not hfill:
                key = (side, seg_mode, seg_focus)
                row = (f"{u}{side}r", f"{u}{side}h", h)
                for group in handle_batch:
                    if group[0] == key:
                        group[1].append(row)
                        break
                else:
                    handle_batch.append([key, [row]])
                return f"{u}{side}h"
            _normalize_video(parts, f"{u}{side}r", f"{u}{side}h", W, H, fps,
                             seg_mode, f"{u}{side}n", focus=seg_focus,
                             seg_dur=h / f3, frames=h,
                             picture=None if hfill else
                             (edl.get("frame") or {}).get("picture"),
                             grade=block_grade, src_size=main_src_size,
                             fill=hfill)
            return f"{u}{side}h"

        a_own, b_own = _own(ka, "a"), _own(kb, "b")
        # A cut baked into the source has no footage past it. For a style
        # that MOVES pictures (a slide, a wipe, a whip) its h frames run at
        # half speed across the 2h of the window rather than stopping dead
        # on the edge frame, and end on the frame the program goes on from.
        # A style that BLENDS the two pictures (a dissolve) does not: both
        # pictures at half speed, laid over each other for the whole window,
        # is the ghosted double exposure p5873 got on every join of a
        # cut-together teaser (16 Nov), and it slides every frame off its
        # beat. There each side plays its own frames at their own times and
        # holds its edge frame only while it is the fainter picture: the
        # outgoing shot runs to the cut and fades on its last frame, the
        # incoming one starts on the cut over its first frame. No frame
        # moves in time and the translucent picture never moves.
        spread_ok = spec.get("spread") and not all(
            it.get("style") in BLEND_JUNCTION_STYLES
            for it in spec.get("items") or ())
        spread = (f"setpts=2*(PTS-STARTPTS),fps={f3:.3f},"
                  f"tpad=stop_mode=clone:stop=2,trim=end_frame={2 * h},{tail}")
        if spec.get("a_src"):
            a_h = _handle(spec["a_src"], "a")
            parts.append(f"[{a_own}][{a_h}]concat=n=2:v=1:a=0,{tail}"
                         f"[{u}A]")
        elif spread_ok:
            parts.append(f"[{a_own}]{spread}[{u}A]")
        else:
            parts.append(f"[{a_own}]tpad=stop_mode=clone:stop={h},{tail}"
                         f"[{u}A]")
        if spec.get("b_src"):
            b_h = _handle(spec["b_src"], "b")
            parts.append(f"[{b_h}][{b_own}]concat=n=2:v=1:a=0,{tail}"
                         f"[{u}B]")
        elif spread_ok:
            parts.append(f"[{b_own}]{spread}[{u}B]")
        else:
            parts.append(f"[{b_own}]tpad=start_mode=clone:start={h},{tail}"
                         f"[{u}B]")
        jw = fxgraph.apply_junction(
            parts, f"{u}A", f"{u}B",
            {"k": ka, "frame": spec["frame"], "h": h, "items": spec["items"],
             "at": spec["frame"] / f3,
             "a_handle": "source" if spec.get("a_src") else "freeze",
             "b_handle": "source" if spec.get("b_src") else "freeze",
             # fxgraph.handle_matte (Wave 1, 1A): the sides' person matte
             **({"matte": (lambda side, _sp=spec: _pm_handle(_sp, side))}
                if pm is not None and pm_blk else {})},
            fx_plan)
        if jw:
            fx_windows.append((spec["frame"], h, jw, ka))
    if batching:
        _shared_handles(handle_batch)
        fxgraph.flush_junctions(parts, fx_plan)

    if _weaves_windows(fx_windows, pm, card_runs):
        # Many windows are woven in, not laid over: see _weave_windows.
        _weave_windows(parts, blocks, [blk_frames[o[:2]] for o in order],
                       fx_windows, fps)
        fx_windows = []
    else:
        pairs = "".join(f"[{v}][{a}]" for v, a, _d in blocks)
        parts.append(f"{pairs}concat=n={len(blocks)}:v=1:a=1[vc][ac]")
    if pm is not None:
        # the matte's blocks in the very order the picture's were joined
        for lab in pm.streams():
            labs = [pm_blk_tap(lab, kind, idx).take()
                    for kind, idx, _L in order]
            out = f"pm{lab[0]}w0"
            parts.append(f"[{labs[0]}]null[{out}]" if len(labs) == 1 else
                         "".join(f"[{x}]" for x in labs)
                         + f"concat=n={len(labs)}:v=1:a=0[{out}]")
            edge = matte_track.edge_lut() if lab == "person" else None
            if edge:
                # the edge at render resolution (matte_track.edge_lut)
                parts.append(f"[{out}]lut=c0='{edge}'[{out}e]")
                out = f"{out}e"
            pm_cur[lab] = out

    vlabel = "vc"
    if fx_windows:
        vlabel = fxgraph.junction_overlay(parts, vlabel, fx_windows, fx_plan)
    # Draft previews (capped at 480 high) resample the camera linearly:
    # ~2.2x cheaper, ~5% softer only while a move is on screen. Approval
    # previews and finals stay cubic (zoompan's sharpness). Stitching only
    # ever splices a preview of the same quality. See worker/camera.py COST.
    cam_interp = ("linear" if preview and _PREVIEW_QUALITY.get() != "approval"
                  else None)
    if insert_motion:
        # Insert Ken Burns moves (see the insert loop above): their OWN
        # camera chain on the spliced programme, at the point in the
        # processing order where the per-block zoompan used to sit — right
        # after the splice and BEFORE the post-concat transition, grade,
        # stylize (vignette/grain/...), custom filters, behind-subject text
        # and the shared camera. On the shared camera instead, a vignette or
        # a drawbox border slid and scaled with the photo, and a user zoom
        # over an insert added to its push instead of multiplying with it.
        # Inserts never overlap and never hold, so two per-frame instances
        # at most (one sampling map each). Pans aim, so targeted maths.
        positions = tl.insert_positions()
        parts.extend(camera.camera_chain(
            vlabel, "vcins", W, H, fps,
            [camera.insert_motion_shot(motion, positions[j][0], dur, fps)
             for j, motion, dur in insert_motion],
            targeted=True, max_groups=2, max_instances=2,
            interpolation=cam_interp))
        vlabel = "vcins"
    if trans_post:
        # Junction list in PROGRAM time. Each side of a junction keeps the
        # per-block rule: it participates only when its own block affords
        # td >= 0.05 (min(tdur, bd/2 - 0.05)). Terms are half-open-windowed
        # (gte*lt) so the junction frame belongs to the incoming side — the
        # exact frame ownership concat gave the per-block version.
        style, tdur = trans_post
        cum, juncs = 0.0, []
        for k in range(len(blocks) - 1):
            bd_k, bd_n = blocks[k][2], blocks[k + 1][2]
            cum += bd_k
            # `cum` must keep accumulating for EVERY block — it is the junction's
            # position in program time. Only whether we emit a whip here is
            # conditional. Skipping the accumulation instead of the append would
            # slide every later transition onto the wrong moment.
            if k not in junctions:
                continue
            td_o = min(tdur, max(0.0, bd_k / 2 - 0.05))
            td_i = min(tdur, max(0.0, bd_n / 2 - 0.05))
            juncs.append((cum, td_o if td_o >= 0.05 else None,
                          td_i if td_i >= 0.05 else None))

        def _win(tvar, a, b):
            return f"gte({tvar},{a:.3f})*lt({tvar},{b:.3f})"

        if style in ("whip_left", "whip_right"):
            # The frame whips off in the cut direction over a black backdrop
            # while a directional blur smears the motion; the next block
            # whips in from the opposite edge. Quadratic easing so the move
            # accelerates INTO the cut.
            dirn = -1 if style == "whip_left" else 1
            xterms, enspans = [], []
            for c, td_o, td_i in juncs:
                if td_o:
                    xterms.append(
                        f"{dirn}*{W}*pow(max(0,"
                        f"(t-{c - td_o:.3f})/{td_o:.3f}),2)"
                        f"*{_win('t', c - td_o, c)}")
                    enspans.append((c - td_o, c))
                if td_i:
                    # ({-dirn}) not -({dirn}): terms are '+'-joined, and
                    # ffmpeg's expression parser rejects the '+-(' sequence
                    # a leading unary minus would produce.
                    xterms.append(
                        f"({-dirn})*{W}*pow(max(0,"
                        f"1-(t-{c:.3f})/{td_i:.3f}),2)"
                        f"*{_win('t', c, c + td_i)}")
                    enspans.append((c, c + td_i))
            if xterms:
                total_bd = sum(b for _, _, b in blocks)
                blur_r = max(6, int(round((W or 1280) * 0.012)))
                en = "+".join(f"between(t,{a:.3f},{b:.3f})"
                              for a, b in merge_spans(enspans, gap=0.0))
                if card_runs:
                    # The black under the whip is cut from the program's own
                    # frames, so every frame keeps its timestamp and the
                    # layout tags a source-fed card is built from.
                    parts.append(f"[{vlabel}]split[wsrc][wbase]")
                    parts.append("[wbase]drawbox=x=0:y=0:w=iw:h=ih"
                                 ":color=black:t=fill[wbg]")
                    whip_in = "wsrc"
                else:
                    parts.append(f"color=c=black:s={W}x{H}:r={fps:.3f}:"
                                 f"d={total_bd:.3f}[wbg]")
                    whip_in = vlabel
                parts.append(f"[wbg][{whip_in}]overlay="
                             f"x='{'+'.join(xterms)}':y=0:"
                             f"eof_action=pass[wov]")
                parts.append(f"[wov]dblur=angle=0:radius={blur_r}:"
                             f"enable='{en}'[vwhip]")
                vlabel = "vwhip"
                for lab in list(pm_cur):
                    # the matte whips off and in with the picture, over black
                    x = lab[0]
                    parts.append(f"color=c=black:s={W}x{H}:r={fps:.3f}:"
                                 f"d={total_bd:.3f},format=gray[pm{x}wbg]")
                    parts.append(f"[pm{x}wbg][{pm_cur[lab]}]overlay="
                                 f"x='{'+'.join(xterms)}':y=0:"
                                 f"eof_action=pass,dblur=angle=0:"
                                 f"radius={blur_r}:enable='{en}',"
                                 f"format=gray[pm{x}wh]")
                    pm_cur[lab] = f"pm{x}wh"
        else:                          # zoom_punch
            # Accelerating push INTO the cut; the next block lands from an
            # over-zoom and settles. zoompan needs CFR (do_norm forced), so
            # on/fps is program time.
            #
            # Round 63 — what makes this read as ONE camera move instead of
            # two zooms with a cut between them ("smooth transition... without
            # the user even noticing", from a real user's brief):
            #   * VELOCITY CONTINUITY. The incoming over-zoom is scaled so its
            #     initial rate matches the outgoing side's final rate
            #     (B = A*td_i/td_o): the apparent camera decelerates through
            #     the cut instead of changing speed exactly where the eye
            #     must not be given a reason to look.
            # Do not add tmix at the peak. On discontinuous concat junctions
            # its five-frame history has produced large neon-green/blocky
            # frames on otherwise valid H.264 sources in production. The
            # accelerating zoom still supplies the transition movement; a
            # clean cut at its peak is vastly safer than corrupting the user's
            # footage. A future blur must reset history per block, not span a
            # concat discontinuity.
            T = f"on/{fps:.3f}"
            A = 0.55
            zterms = []
            for c, td_o, td_i in juncs:
                if td_o:
                    zterms.append(
                        f"{A}*pow(max(0,({T}-{c - td_o:.3f})"
                        f"/{td_o:.3f}),2)*{_win(T, c - td_o, c)}")
                if td_i:
                    B = min(A * (td_i / td_o) if td_o else 0.35, 0.6)
                    zterms.append(
                        f"{B:.3f}*pow(max(0,1-({T}-{c:.3f})"
                        f"/{td_i:.3f}),2)*{_win(T, c, c + td_i)}")
            if zterms:
                mark = len(parts)
                zp = (f"zoompan=z='1+{'+'.join(zterms)}'"
                      f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                      f":d=1:s={W}x{H}:fps={fps:.3f}")
                parts.append(f"[{vlabel}]{zp}[vpunch]")
                _pm_chain(zp, "zp")
                vlabel = (_keep_layout_tags(parts, mark, vlabel, "vpunch",
                                            "tp", fps)
                          if card_runs else "vpunch")
    # effects: grade -> custom grade -> stylize -> zooms -> overlays ->
    # (captions burn) -> (graphics burn) -> fades. Zooms use one zoompan
    # whose z steps up inside each window; do_norm guarantees the frames
    # entering it are exact CFR WxH so on/fps is program time. Overlays sit
    # ABOVE zooms deliberately (a corner PIP must not scale when the footage
    # punches) and BELOW both text layers (words always win).
    if _grade and not block_grade:
        # gradelut turns the per-pixel grade math into baked table filters —
        # same values, several times cheaper — or returns the chain untouched
        # when it can't (see worker/gradelut.py).
        parts.append(f"[{vlabel}]{_grade}[vgrade]")
        vlabel = "vgrade"
    for si, styl in enumerate(stylize):
        kind = styl.get("kind")
        i_ = float(styl.get("intensity") or 0.5)
        a = styl.get("start")
        b = styl.get("end")
        if a is not None:
            a = max(0.0, float(a))
            b = min(tl.out_duration, float(b))
            if b - a < 0.05:
                continue
            en = f":enable='between(t,{a:.3f},{b:.3f})'"
            win = f"between(t,{a:.3f},{b:.3f})"
        else:
            en = ""
            win = "1"
        out_lab = f"vsty{si}"
        mark = len(parts)
        if kind == "grain":
            parts.append(f"[{vlabel}]noise=alls={5 + int(25 * i_)}"
                         f":allf=t+u{en}[{out_lab}]")
        elif kind == "vignette":
            parts.append(f"[{vlabel}]"
                         f"{vignette_filter(i_, (W / H) if W and H else None, en)}"
                         f"[{out_lab}]")
        elif kind == "chromatic":
            r = 2 + int(10 * i_)
            parts.append(f"[{vlabel}]rgbashift=rh={r}:bh=-{r}{en}"
                         f"[{out_lab}]")
        elif kind == "dream_blur":
            if en:
                # gblur's own enable keeps the cost inside the window; a
                # reduced-resolution chain (scale has no enable) would pay
                # its two resamples on every frame of the programme.
                parts.append(f"[{vlabel}]gblur=sigma={2 + 8 * i_:.1f}{en}"
                             f"[{out_lab}]")
            else:
                down, blur, up = _reduced_gblur(W, H, 2 + 8 * i_)
                parts.append(f"[{vlabel}]{down}{blur}{up}[{out_lab}]")
        elif kind == "vhs":
            parts.append(f"[{vlabel}]rgbashift=rh=3:bh=-3{en},"
                         f"noise=alls=12:allf=t{en},"
                         f"eq=saturation=0.8:contrast=1.05{en}[{out_lab}]")
        elif kind == "flash":
            parts.append(f"[{vlabel}]eq=brightness={0.15 + 0.45 * i_:.2f}"
                         f"{en}[{out_lab}]")
        elif kind == "glow":
            # split -> blur -> screen-blend. blend's enable passes the TOP
            # (first) input through when off, which is the ungraded main —
            # exactly the off state a windowed glow needs.
            # The bloom is computed at reduced resolution (_reduced_gblur):
            # a sigma-20 blur has nothing left at full resolution to keep.
            # The screen blend runs in RGB (gbrp): screen on YUV's chroma
            # planes lifts U and V both above neutral, a magenta-blue cast
            # over the WHOLE picture (EDIT-CORE gate, 17 Nov 2026, p5873).
            down, blur, up = _reduced_gblur(W, H, 10 + 25 * i_)
            parts.append(f"[{vlabel}]format=gbrp,split[glA{si}][glB{si}]")
            parts.append(f"[glB{si}]{down}{blur}{up}[glG{si}]")
            parts.append(f"[glA{si}][glG{si}]blend=all_mode=screen"
                         f":all_opacity={0.25 + 0.4 * i_:.2f}{en},"
                         f"format=yuv420p[{out_lab}]")
        elif kind == "halation":
            # Film halation is not generic white glow: only highlights bleed,
            # and the bloom is warm/red because light reflects through the
            # emulsion. Isolate high luma, neutralize its chroma, tint it,
            # diffuse it, then screen it back over the untouched base.
            threshold = int(205 - 45 * i_)
            # The bloom is screened back in RGB (gbrp): a screen blend of
            # YUV planes lifts both chroma planes above neutral and casts the
            # WHOLE picture magenta-blue, not only its highlights (EDIT-CORE
            # gate, 17 Nov 2026, p5873: whites a* -0.9 -> +17, b* +6.8 ->
            # -6.6 at intensity 0.08; "warm, creamy neutrals" came out
            # pink-mauve however the grade was turned).
            parts.append(f"[{vlabel}]split[halA{si}][halB{si}]")
            # Threshold at full resolution (a highlight must not be averaged
            # away before it is selected), then diffuse and tint the bloom at
            # reduced resolution — the tint's RGB round trip included.
            # The tint MULTIPLIES the bloom (red kept, green and blue cut),
            # so black stays black and only the light that bleeds turns warm.
            # It was colorbalance's shadows range, which tints nothing above
            # about a quarter grey and lifts pure black to RGB (45, 5, 0): the
            # highlights bloomed white and the screen laid that dim red over
            # every pixel outside them, a red cast of +4 to +5 on a neutral
            # grey at intensity 0.3 (CI on ffmpeg 8.1, 18 Nov 2026).
            down, blur, up = _reduced_gblur(W, H, 8 + 24 * i_)
            parts.append(
                f"[halB{si}]{gradelut.YUV8},"
                f"lutyuv=y='if(gte(val,{threshold}),val,16)'"
                f":u=128:v=128,{down}{blur},format=gbrp,"
                f"colorchannelmixer=rr=1:gg={0.78 - 0.22 * i_:.2f}:"
                f"bb={0.55 - 0.25 * i_:.2f}"
                f"{up},format=gbrp[halG{si}]")
            parts.append(f"[halA{si}]format=gbrp[halR{si}]")
            parts.append(
                f"[halR{si}][halG{si}]blend=all_mode=screen:"
                f"all_opacity={0.16 + 0.28 * i_:.2f}{en},"
                f"format=yuv420p[{out_lab}]")
        elif kind == "sharpen":
            # unsharp with a 5x5 kernel: the honest answer to "make it
            # clearer". It recovers apparent detail a phone's encoder smeared;
            # it does NOT add resolution, and past ~0.8 it starts ringing on
            # edges, which is why the amount tops out below the filter's own
            # maximum.
            parts.append(f"[{vlabel}]unsharp=5:5:{0.35 + 1.05 * i_:.2f}"
                         f":5:5:{0.15 + 0.45 * i_:.2f}{en}[{out_lab}]")
        elif kind == "denoise":
            # hqdn3d before sharpening is what stops a sharpen pass from
            # amplifying sensor noise into crawling grain. Low-light phone
            # footage is the case; it costs detail, so the default is gentle.
            parts.append(f"[{vlabel}]hqdn3d={1.5 + 3.5 * i_:.2f}"
                         f":{1.0 + 2.5 * i_:.2f}:{4.0 + 6.0 * i_:.2f}"
                         f":{3.0 + 5.0 * i_:.2f}{en}[{out_lab}]")
        elif kind == "motion_blur":
            # Real frame blending — each output frame is the average of the
            # last N — which is what "motion blur" means on already-shot
            # footage. Only reads on MOVEMENT (a whip, a sprint, a speed ramp);
            # on a static shot it does nothing, which is correct and worth
            # telling the user.
            n = 2 + int(round(3 * i_))
            parts.append(f"[{vlabel}]tmix=frames={n}:weights='"
                         + " ".join(["1"] * n) + f"'{en}[{out_lab}]")
        elif kind == "shake":
            # Windowed handheld wobble via zoompan: z=1 outside the window,
            # so there is NO hidden crop on the rest of the program (a naive
            # crop-shift shakes cheaply but permanently zooms everything).
            T = f"on/{fps:.3f}"
            winT = win.replace("t,", f"{T},") if win != "1" else "1"
            amp = (W or 1280) * 0.006 * (0.5 + i_)
            z_amt = 0.04 + 0.06 * i_
            zp = (f"zoompan=z='1+{z_amt:.3f}*({winT})'"
                  f":x='iw/2-(iw/zoom/2)+{amp:.1f}*sin({T}*{13 + 8 * i_:.1f})"
                  f"*({winT})'"
                  f":y='ih/2-(ih/zoom/2)+{amp * 0.7:.1f}*cos({T}*{11 + 6 * i_:.1f})"
                  f"*({winT})'"
                  f":d=1:s={W}x{H}:fps={fps:.3f}")
            parts.append(f"[{vlabel}]{zp}[{out_lab}]")
            _pm_chain(zp, f"sk{si}")
        elif kind == "stabilize":
            if styl.get("method") == "vidstab" and _STEADY_SOURCE.get():
                # #2469: the two-pass stabilizer already steadied the source
                # this render reads (steady_source.materialize).
                continue
            # deshake performs temporal block matching and has no timeline
            # `enable`; schema/tool validation therefore make it whole-video
            # only instead of silently pretending a window works. `mirror`
            # hides the small transformed borders without a permanent crop.
            # FFmpeg accepts only multiples of 16 here, despite exposing
            # rx/ry as integer options. Intermediate strengths used to
            # compile (e.g. 28 at .5) but fail at filter initialization.
            parts.append(f"[{vlabel}]{stabilize_filter(i_)}[{out_lab}]")
        else:
            continue
        if card_runs and kind in ("shake", "motion_blur"):
            # zoompan / tmix drop the frame metadata source cards select by.
            out_lab = _keep_layout_tags(parts, mark, vlabel, out_lab,
                                        f"s{si}", fps)
        vlabel = out_lab

    # Round 96 — agent-written chains, spliced after the preset stylize so a
    # custom look composes on top of the same picture a preset would get.
    # The chain went through custom_chain_error at write time (no graph
    # syntax, no file access), so it can never restructure this graph; the
    # add tool's dry run pinned geometry/fps unchanged, so downstream stages
    # (zoompan, overlays) see the CFR WxH they assume.
    for ci, cf in enumerate(custom_filters):
        chain = (cf.get("chain") or "").strip().strip(",")
        if not chain:
            continue
        a = cf.get("start")
        out_lab = f"vcusf{ci}"
        mark = len(parts)
        if a is None:
            parts.append(f"[{vlabel}]{chain}[{out_lab}]")
        else:
            a = max(0.0, float(a))
            b = min(tl.out_duration, float(cf.get("end") or 0.0))
            if b - a < 0.05:
                continue
            # The agent's chain may contain filters with no timeline
            # support, so ':enable=' cannot be appended to it — process a
            # split branch and composite it back only inside the window
            # instead (the glow trick above, generalized).
            parts.append(f"[{vlabel}]split[cusA{ci}][cusB{ci}]")
            parts.append(f"[cusB{ci}]{chain}[cusP{ci}]")
            parts.append(f"[cusA{ci}][cusP{ci}]overlay=eof_action=pass"
                         f":enable='between(t,{a:.3f},{b:.3f})'[{out_lab}]")
        if card_runs:
            # An agent's chain may rebuild frames without their metadata.
            out_lab = _keep_layout_tags(parts, mark, vlabel, out_lab,
                                        f"c{ci}", fps)
        vlabel = out_lab

    # Full-source cutaways replace the take before its reading camera. Fit
    # both branches from the same timed video, so a change of source instant
    # cannot expose the preceding shot or a solid colour in the margins.
    for j, (idx, item) in enumerate(overlay_inputs):
        if item.get("fit") != "source_blur":
            continue
        start, duration = float(item["start"]), float(item["duration_s"])
        off, rate = float(item.get("source_start_s") or 0), float(item.get("rate") or 1)
        tag = f"sourcefit{j}"
        parts.append(f"[{idx}:v]setpts=(PTS-{off:.6f}/TB)/{rate:.12f},"
                     f"fps={fps}:round=up:start_time=0,trim=duration={duration:.6f},"
                     f"tpad=stop_mode=clone:stop_duration=0.15[{tag}raw]")
        look = cutaway_look_chain(edl, start, duration)
        if item.get("source_crop"):
            left, top, right, bottom = item["source_crop"]
            parts.append(f"[{tag}raw]crop=w='trunc(iw*{right-left:.8f}/2)*2':"
                         f"h='trunc(ih*{bottom-top:.8f}/2)*2':"
                         f"x='iw*{left:.8f}':y='ih*{top:.8f}'[{tag}region]")
        _normalize_video(parts, tag + ("region" if item.get("source_crop") else "raw"), tag + "fit", W, H, fps,
                         "pad_blur", tag, grade=",".join(look) if look else None)
        # Framesync selects the latest secondary PTS <= the primary PTS.
        # Centre its sample between primary ticks: sub-microsecond concat
        # rounding can otherwise expose the base on the first active frame.
        # The half-open frame gate controls exactly when it is visible.
        a, b = first_frame_at(start, fps), first_frame_at(start + duration, fps)
        parts.append(f"[{tag}fit]settb=AVTB,setpts=floor((N+{a}-.5)/{fps:.9f}/TB)[{tag}timed]")
        parts.append(f"[{vlabel}][{tag}timed]overlay=0:0:eof_action=pass:"
                     f"enable='gte(n,{a})*lt(n,{b})'[{tag}]")
        vlabel = tag

    # ---- the program matte in WORLD space: the picture's geometry before
    # the camera (Wave 1, track 1A). Its consumers each take a fresh copy.
    if pm is not None:
        for lab in pm.streams():
            pm.set_world(lab, pm_cur[lab])

    # ---- fx: world stage (Wave 0 seams) — on the footage, before the
    # behind-subject composite and the camera, so it rides every zoom.
    if fx_plan is not None and _fills:
        fx_plan.fill_missed = photo_craft.fill_missed(
            _fills, keep, fill_drawn, 1.5 / float(fps or 30.0))
    vlabel = _fx_picture_stage("world", parts, vlabel, fx_plan, card_runs,
                               fps)

    # ---- words BEHIND the subject (round 60) -----------------------------
    # The one composite that has to happen BEFORE the zoom stage.
    #
    # Everything else about text is drawn late, on top of everything, because
    # words win. These words lose on purpose: they are in the SCENE, painted on
    # the wall the subject walks past. Three consequences, all deliberate:
    #
    #   * It is emitted here, after the grade and before the zoom, because the
    #     mask was measured on source frames in output geometry — the same
    #     geometry the picture has at this point in the graph, and NOT the
    #     geometry it has after zoompan. A mask composited after a punch zoom is
    #     a subject cut out of the wrong part of the frame.
    #   * The text therefore rides the zoom with the picture, which is what it
    #     should do: a push into a wall pushes into the writing on it too.
    #   * The subject's pixels come from the render's OWN picture (split, then
    #     alphamerge the mask onto the copy), never from the mask clip. That is
    #     what lets the mask be measured on the 540p proxy and still composite
    #     into a 4K export: scaling a MASK softens an edge, where scaling a
    #     cut-out subject would drop a blurry patch into a sharp frame.
    #
    # Motion graphics on layer='behind_subject' use the very same composite:
    # their entry carries {"motion": (clip_input, item, clip)} instead of an
    # ASS file, and the clip is overlaid on the copy where the words burn.
    def _pm_window(j, win, space, seg):
        """The program matte (``space``) over one item's window, black
        (inert) on the rest of ``seg`` = [a, b) program frames — the frames
        the item's composite runs on, stamped where they sit in the
        program. None: no matte on this render."""
        pad = pm.pad(space, "person") if pm is not None else None
        if pad is None:
            return None
        f0, f1 = fxgraph.fxprims.frame_span(win[0], win[1], fps)
        a, b = seg
        # the composite's own edge: a pixel or two inside the subject's
        # contour, so no sliver of the wall behind the subject is laid
        # over the type (matte_track.behind_inset)
        shrink = matte_track.behind_inset(H)
        parts.append(f"[{pad}]trim=start_frame={f0}:end_frame={f1},"
                     f"setpts=PTS-STARTPTS{shrink},"
                     f"tpad=start={f0 - a}:stop={max(0, b - f1) + 2}:"
                     "start_mode=add:stop_mode=add:color=black,"
                     # rounded, never truncated: N/fps/TB on a 1/fps
                     # link is 56.999... for N = 57 at 25 fps, and a
                     # truncated stamp pairs the frame one early
                     f"setpts='floor((N+{a})/{fxgraph.fxprims.fps3(fps):.3f}"
                     f"/TB+0.5)',format=gray[bhm{j}]")
        return f"bhm{j}"

    def _pm_composite(j, vlabel, item, win, space):
        """One program-matte item composited behind the subject ON ITS OWN
        FRAMES: the picture's window (two frames either side) is split off
        with its timestamps, composited there (motion_layer.composite_behind,
        the seam 1C extends) and laid back over the untouched picture — the
        rest of the programme passes through without a mask, an alphamerge
        or an overlay pass of its own. None: no matte on this render."""
        f0, f1 = fxgraph.fxprims.frame_span(win[0], win[1], fps)
        seg = (max(0, f0 - 2), f1 + 2)
        mask = _pm_window(j, win, space, seg)
        if mask is None:
            return None
        parts.append(f"[{vlabel}]split[pcf{j}][pcs{j}]")
        parts.append(f"[pcs{j}]trim=start_frame={seg[0]}:"
                     f"end_frame={seg[1]}[pcw{j}]")
        comp = motion_layer.composite_behind(
            parts, f"pcw{j}", mask, j, fps=fps, motion=item.get("motion"),
            ass_path=item.get("ass"), fonts_dir=caplib.FONTS_DIR,
            plan=fx_plan)
        parts.append(f"[pcf{j}][{comp}]overlay=0:0:eof_action=pass[pco{j}]")
        return f"pco{j}"

    def _in_front(j, vlabel, item):
        """A program-matte item this render cannot set behind (the fx
        graph fell back, the matte was dropped): drawn in front, as Wave 0
        demoted it — a hero word is not drawn over the face."""
        if item.get("motion"):
            m_idx, m_item, m_clip = item["motion"]
            if motion_layer.is_hero(m_item):
                motion_layer.warn(f"hero word '{m_item.get('id')}' not "
                                  "drawn: its person matte is unavailable")
                return vlabel
            motion_layer.warn(f"motion '{m_item.get('id')}' rendered above "
                              "the picture instead of behind the subject: "
                              "its person matte is unavailable on this "
                              "render")
            return motion_layer.overlay_clip(parts, vlabel, m_idx, m_item,
                                             m_clip, fps, f"mgs{j}",
                                             plan=fx_plan)
        print(f"[render] behind-text {(item.get('item') or {}).get('id')}: "
              "its person matte is unavailable on this render — burning it "
              "as a plain title", flush=True)
        parts.append(f"[{vlabel}]subtitles=filename='{item['ass']}'"
                     f":fontsdir='{caplib.FONTS_DIR}'[bht{j}]")
        return f"bht{j}"

    screen_behind = []
    for j, (idx, item, win) in enumerate(behind_inputs or []):
        if item.get("program"):
            # through the program matte (Wave 1): a screen-locked item
            # (composite.stage 'screen') after the camera, the rest here
            if item.get("stage") == "screen":
                screen_behind.append((j, item, win))
                continue
            out = _pm_composite(j, vlabel, item, win, "world")
            vlabel = out if out is not None else _in_front(j, vlabel, item)
            continue
        b_start, b_end = win
        b_dur = max(0.05, b_end - b_start)
        tail_pad = max(0.0, tl.out_duration - b_end)
        # tpad black-fills the mask to the WHOLE programme so alphamerge — a
        # framesync filter — has a frame to pair with every frame of the
        # picture, from t=0. Black in a gray mask is alpha 0: outside the
        # window the "subject" layer is fully transparent, so the composite is
        # the picture, exactly. Padding in the graph rather than encoding
        # thousands of black frames into the artifact.
        # mask_offset: seconds into the mask where this program's window
        # begins (a proof fragment that starts mid-window); 0 for every
        # whole window, which keeps the historical trim.
        m_off = float(item.get("mask_offset") or 0.0)
        chain = [(f"trim=start={m_off:.3f}:end={m_off + b_dur:.3f}" if m_off > 0
                  else f"trim=start=0:end={b_dur:.3f}"), "setpts=PTS-STARTPTS",
                 f"scale={W}:{H}", "format=gray",
                 f"fps={fps:.3f}"]
        if item.get("motion"):
            # The mask's source span ends ~a frame before the graphic does
            # (it is measured to out_to_src(end - 0.02), rounded), and the
            # clip stays on screen to its end: hold the last mask frame over
            # that gap, or the final frame draws the graphic OVER the subject.
            gap = max(0.0, float(item["motion"][1]["end"]) - b_end)
            chain.append(f"tpad=stop_mode=clone:stop_duration="
                         f"{min(gap, 0.1) + 1.0 / max(fps, 1.0):.3f}")
        if b_start > 0.001:
            chain.append(f"tpad=start_duration={b_start:.3f}"
                         f":start_mode=add:color=black")
        if tail_pad > 0.001:
            chain.append(f"tpad=stop_duration={tail_pad + 1.0:.3f}"
                         f":stop_mode=add:color=black")
        parts.append(f"[{idx}:v]{','.join(chain)}[bhm{j}]")
        # The words (an ASS file) or a browser-rendered motion graphic
        # (layer='behind_subject') drawn on one copy of the picture in its
        # program window, and the subject, lifted off the OTHER copy by the
        # mask, laid back over them (motion_layer.composite_behind: exactly
        # the filters this loop emitted inline before Wave 1).
        vlabel = motion_layer.composite_behind(
            parts, vlabel, f"bhm{j}", j, fps=fps, motion=item.get("motion"),
            ass_path=item.get("ass"), fonts_dir=caplib.FONTS_DIR,
            plan=fx_plan)

    # A takeover always aims (at the screen), so it forces the targeted branch
    # for the whole camera. It must be decided BEFORE the zoom loop: that loop
    # only emits a zoom's own cx/cy terms when the graph is already targeted,
    # so flipping this afterwards would silently drop them.
    zoom_targeted = bool(takeovers) or any(
        z.get("cx") is not None or z.get("cy") is not None or z.get("path")
        for z in zooms)
    # The camera is a chain of sub-pixel `perspective` filters built by
    # worker/camera.py (zoompan cropped on whole pixels and shimmered on
    # every slow move). Each zoom, takeover push and aspect-shift push is a
    # Shot: its window plus its zoom / aim / roll / shake terms. Shots that
    # overlap in time sum into one filter — the single-zoompan maths — and
    # each filter runs only on its own frames. perspective's `on` counter is
    # 1-based, so program time is (on-1)/fps: the same frames the old
    # zoompan's on/fps addressed.
    shots = []
    T = camera.time_var(fps)
    t = str(T)
    # Cut hygiene (camera.hold_through_cuts): a zoom edge within a few frames
    # of a program cut moves onto the cut and holds through it, so an eased
    # release never completes in the frames before a cut (a flash of the
    # wide) and a zoom starting on a jump cut is already in on its first
    # frame. Zooms nowhere near a cut come back untouched — their text, and
    # so their render, is exactly what it was before the rule.
    if zooms:
        zooms = camera.hold_through_cuts(
            zooms, camera_cuts(edl, index, tl, fps, src_fps, focus_origin),
            fps, tl.out_duration, soft=transition_windows(edl, tl))
    for z in zooms:
        a = max(0.0, float(z["start"]))
        b = min(tl.out_duration, float(z["end"]))
        if b - a < 0.05:
            continue
        zmode = z.get("mode") or "punch"
        if zmode in ("follow", "path"):
            # Round 45 / round 51. The travelling zoom: the CENTRE glides
            # along the waypoints while the frame stays pushed in, instead of
            # cutting out and back between two subjects. 'follow' holds one
            # strength and ramps it at the window edges; 'path' keyframes the
            # strength too. Both shapes — and both callers, showcase_demo and
            # add_zoom_path — go through worker/travel.py, which emits ONE
            # expression per axis.
            cxe, cye = travel.centre_terms(z, t, a, b)
            terms = camera.Terms(travel.strength_term(z, t, a, b), cxe, cye)
            shots.append(camera.Shot(a, b, camera.add_shake(
                terms, z, T, a, b)))
            continue
        # punch / ease / push_in / pull_out / landing / pulse / shake: the
        # eased curves, roll and shake (and zoom_state_at's python mirror)
        # all live in worker/camera.py.
        shots.append(camera.zoom_shot(z, a, b, fps, targeted=zoom_targeted))
    # An aspect shift optionally pushes the picture in as the frame narrows, so
    # the subject holds its size instead of just losing its sides. It rides the
    # SAME camera as the zooms (one geometry stage, not two) and is emitted
    # as one more term — which also means a zoom and a shift over the same
    # moment compose rather than fight.
    # A screen takeover's camera push is a zoom term like any other — one
    # geometry stage, and the same resolver the corner pin below reads, so the
    # shot and the content it is pinned to can never be computed differently.
    for idx, item in takeovers:
        a = max(0.0, float(item["start"]))
        b = min(tl.out_duration, a + float(item["duration_s"]))
        if b - a < 0.05:
            continue
        st, cxt, cyt = _screen_lock_terms(item["screen"], t, a, b, fps)
        zt = [st]
        # The landing (round 62b, reshaped in 63b): momentum through the cut.
        # ONE sin profile starts at the ARRIVAL (b minus the hold — where the
        # push actually lands now), rises past full frame and settles. Its
        # pre-cut half is applied by the OVERLAY's own corner growth (the
        # program picture is covered there); this term is the post-cut half,
        # picking up the SAME curve at the SAME value on the frame after the
        # handoff — both sides of the cut show the same content at the same
        # magnification, so the join sits inside one uninterrupted zoom.
        tvar = t
        hold = screen_lock_hold(b - a)
        bp = b - hold
        le = min(tl.out_duration, bp + hold + SCREEN_LAND_S)
        # land=False: no post-cut settle — see the matching gate on the
        # overlay-side `grow` term in _screen_pin_filter.
        if le - b > 0.05 and (item.get("screen") or {}).get("land") \
                is not False:
            p = f"clip(({tvar}-{bp:.3f})/{le - bp:.5f},0,1)"
            zt.append(f"{SCREEN_LAND_ZOOM:.3f}*sin(PI*{p})"
                      f"*gt({tvar},{b:.3f})*lt({tvar},{le:.3f})")
        shots.append(camera.Shot(a, max(b, le),
                                 camera.Terms("+".join(zt), cxt, cyt)))
    shift_w, shift_h, shift_z = ([], [], [])
    if shifts:
        shift_w, shift_h, shift_z = screenframe.shift_tracks(
            shifts, W or 1280, H or 720, tl.out_duration)
        if screenframe.track_varies(shift_z):
            zexp = travel.path_value_expr(
                shift_z, "v", t, 0.0, tl.out_duration,
                default=0.0, ease="cubic_in_out")
            win = _shift_push_window(shift_z, tl.out_duration)
            if zexp and win:
                # A shift's push can hold across any span of the programme,
                # so it runs per frame — but only from its first move to
                # where it returns to zero (or the end): every frame before
                # the first shift passes through untouched.
                shots.append(camera.Shot(win[0], win[1],
                                         camera.Terms(f"({zexp})")))
    if shots:
        parts.extend(camera.camera_chain(
            vlabel, "vzoom", W, H, fps, shots, targeted=zoom_targeted,
            interpolation=cam_interp))
        vlabel = "vzoom"
    if pm is not None and shots and ("screen" in pm.spaces or screen_behind):
        # the program matte in SCREEN space: the same camera on the matte
        pm.build_screen(parts, lambda a, b: camera.camera_chain(
            a, b, W, H, fps, shots, targeted=zoom_targeted,
            interpolation=cam_interp), force=bool(screen_behind))
    # ---- screen-locked words / graphics BEHIND the subject (Wave 1, 1A) --
    # composite.stage 'screen': composited after the camera through the
    # screen-space matte, so a push the user asked for moves the picture
    # and the subject while the type holds still (ROADMAP AT-1A-3).
    for j, item, win in screen_behind:
        out = _pm_composite(j, vlabel, item, win, "screen")
        vlabel = out if out is not None else _in_front(j, vlabel, item)
    # ---- screen takeovers (round 55): content pinned INTO the footage ----
    # Emitted after the zoom because the corner path is written in POST-push
    # screen space, and before the PIP overlays because a takeover is the
    # PICTURE for its window — a logo or a caption still belongs on top of it.
    for j, (idx, item) in enumerate(takeovers):
        o_start = float(item["start"])
        o_dur = float(item["duration_s"])
        lock = item["screen"]
        pad = SCREEN_PAD_PX
        iw_, ih_ = _even((W or 1280) - 2 * pad), _even((H or 720) - 2 * pad)
        chain = []
        if item["kind"] != "image":
            off = float(item.get("source_start_s") or 0.0)
            # The content supply runs PAST the window end (round 66). Trimmed
            # to exactly o_dur, fractional frame rates (59.969...) leave the
            # pinned branch exhausted one or two frames BEFORE the cut, and
            # `overlay eof_action=pass` then shows the zoomed BASE for those
            # frames — a 16-33ms flash of the room between the full-frame
            # content and the incoming clip, which a real user described as
            # "a frame of the old screen reappears and goes off very fast".
            # The extra frames are the same pixels the spliced clip opens
            # with (source time runs continuously across the handoff), and
            # the enable window below still gates what is DISPLAYED.
            chain.append(
                f"trim=start={off:.3f}"
                f":end={off + o_dur + SCREEN_SUPPLY_PAD_S:.3f}")
            chain.append("setpts=PTS-STARTPTS")
        # The content is cover-fitted to the OUTPUT frame, not to the screen's
        # shape: the takeover ENDS full-frame, and an asset that changed aspect
        # on the way there would have to squash to get out of the glass.
        chain.append(f"scale={iw_}:{ih_}:force_original_aspect_ratio=increase")
        chain.append(f"crop={iw_}:{ih_}")
        chain.append("format=rgba")
        # The content FADES onto the glass (round 62b) — but LATE in the dive
        # (round 64). At the window's start the push has not moved and the
        # viewer is looking at a wide shot of the room: content appearing
        # there is the next scene playing on a laptop across the room, which
        # a real user called out as exactly wrong. The dissolve is placed on
        # the PUSH'S PROGRESS instead — from SCREEN_APPEAR_E0 to
        # SCREEN_APPEAR_E1 of the eased zoom travel, converted to
        # branch-local seconds through the ease's inverse — so the glass
        # shows what was filmed until it dominates the frame, and the content
        # is fully opaque with the last stretch of the push still to run
        # (plus the whole full-frame hold) before the cut.
        f0, f1 = screen_appear_window(lock, o_dur, fps)
        if f1 - f0 >= 0.05:
            chain.append(
                f"fade=t=in:st={f0:.3f}:d={f1 - f0:.3f}:alpha=1")
        chain.append(f"pad={W}:{H}:{pad}:{pad}:color=black@0")
        # vf_perspective has no `t` — only `on` — so the frames reaching it
        # have to be at the render rate or every corner expression is off by
        # the ratio of the asset's fps to ours.
        chain.append(f"fps={fps:.3f}")
        cs = screen_lock_corner_paths(lock, W or 1280, H or 720, fps, o_dur)
        chain.append(
            "perspective=" + ":".join(
                f"{k}='{v}'" for k, v in zip(
                    ("x0", "y0", "x1", "y1", "x2", "y2", "x3", "y3"), cs))
            + ":sense=destination:eval=frame:interpolation=cubic")
        op = item.get("opacity")
        if op is not None and float(op) < 0.999:
            chain.append(f"colorchannelmixer=aa={float(op):.3f}")
        chain.append(f"setpts=PTS+{o_start:.3f}/TB")
        parts.append(f"[{idx}:v]{','.join(chain)}[tko{j}]")
        parts.append(
            f"[{vlabel}][tko{j}]overlay=0:0:eof_action=pass"
            f":enable='between(t,{o_start:.3f},{o_start + o_dur:.3f})'"
            f"[vtk{j}]")
        vlabel = f"vtk{j}"
    # ---- fx: screen stage — after the camera, screen-locked.
    vlabel = _fx_picture_stage("screen", parts, vlabel, fx_plan, card_runs,
                               fps)
    # ---- overlays (round 35): PIP / b-roll / logo layer -----------------
    for j, (idx, item) in enumerate(overlay_inputs):
        if item.get("fit") == "source_blur":
            continue
        if item.get('_cover_windows') is not None:
            # This internal input already contains the authored per-shot
            # crop and look. Gaps expose the original picture, never black.
            enabled = '+'.join(f'gte(n,{a})*lt(n,{b})'
                               for a, b in item['_cover_windows']) or '0'
            # Like a normal cutaway, keep its last frame through a
            # fractional-rate framesync handoff. EOF must not reveal the
            # base picture before the authored window ends.
            # Concat demuxer durations round to microseconds. Restore the
            # exact frame grid so a sub-microsecond positive offset cannot
            # make framesync retain the previous shot for another frame.
            parts.append(f'[{idx}:v]settb=AVTB,setpts=floor((N-.5)/{fps:.9f}/TB),'
                         f'tpad=stop_mode=clone:stop_duration=0.15[ovp{j}]')
            parts.append(f"[{vlabel}][ovp{j}]overlay=0:0:eof_action=pass"
                         f":enable='{enabled}'[vov{j}]")
            vlabel = f'vov{j}'
            continue
        o_start = float(item["start"])
        o_dur = float(item["duration_s"])
        scale_value = item.get("scale", 0.4)
        scale_animated = isinstance(scale_value, list)
        op = item.get("opacity")
        opacity_animated = isinstance(op, list)
        chain = []
        if item["kind"] != "image":
            off = float(item.get("source_start_s") or 0.0)
            # Keep a frame available through a fractional-rate handoff;
            # otherwise EOF can expose the source for the last frame.
            if item.get("rate") is not None:
                rate = float(item["rate"])
                # Sample the preceding decoded source frame on the output
                # clock. A source interval shorter than one frame may have
                # no timestamp inside it, but still has a visible picture.
                chain.append(f"setpts=(PTS-{off:.6f}/TB)/{rate:.12f}")
                chain.append(f"fps={fps}:round=up:start_time=0")
                chain.append(f"trim=duration={o_dur:.6f}")
                chain.append("tpad=stop_mode=clone:stop_duration=0.15")
            else:
                chain.append(f"trim=start={off:.3f}:end={off + o_dur + .15:.3f}")
                chain.append("tpad=stop_mode=clone:stop_duration=0.15")
                chain.append("setpts=PTS-STARTPTS")
        if item.get("source_crop"):
            left, top, right, bottom = item["source_crop"]
            chain.append(
                f"crop=w='trunc(iw*{right-left:.6f}/2)*2':"
                f"h='trunc(ih*{bottom-top:.6f}/2)*2':"
                f"x='trunc(iw*{left:.6f}/2)*2':y='trunc(ih*{top:.6f}/2)*2'")
        # The animated opacity is a per-pixel geq, which costs per source
        # pixel: run on a 4K still before its scale it took 76 s of CPU for
        # 5 s of overlay against 9 s after it, and twelve such stills made
        # a 582 s draft preview run 13-45 min (P0 #419). The alpha factor
        # depends on time only, so it commutes with the scale: apply it at
        # the overlay's final size. geq negotiates its output size from its
        # first frame, so under an animated scale it must still run at a
        # stable size before the scale curve; that stable size is capped at
        # the largest width the curve reaches.
        alpha_geq = []
        if opacity_animated:
            alpha_geq = [
                "format=rgba",
                "geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)'"
                f":a='alpha(X,Y)*({_anim_expr(op, 'T')})'"]
            if scale_animated and item.get("fit") not in ("cover", "picture"):
                cap = _even((W or 1280) * max(
                    float(k["v"]) for k in scale_value))
                chain.append(f"scale=w='min(iw,{cap})':h=-2")
                chain += alpha_geq
                alpha_geq = []
        picture_cover = item.get("fit") == "picture"
        look = (cutaway_look_chain(edl, o_start, o_dur)
                if item.get("fit") in ("cover", "picture")
                and item["kind"] in ("video", "image") else [])
        if look and "format=rgba" in chain:
            # graded before the alpha geq (the chain is rgba after it)
            chain[chain.index("format=rgba"):chain.index("format=rgba")] = \
                ["format=yuv420p"] + look
            look = []
        if item.get("fit") in ("cover", "picture"):
            # Cover either the canvas or its authored picture rectangle.
            # Picture-only cutaways preserve the independent headline band
            # and keep the original dialogue playing underneath.
            rect = picture_pixels(W or 1280, H or 720,
                (edl.get("frame") or {}).get("picture") if picture_cover else None)
            chain.append(f"scale={rect[2]}:{rect[3]}:"
                         f"force_original_aspect_ratio=increase,"
                         f"crop={rect[2]}:{rect[3]}")
        else:
            if scale_animated:
                scale_expr = _anim_expr(scale_value, "t")
                chain.append(
                    f"scale=w='{W or 1280}*({scale_expr})':h=-2:eval=frame")
            else:
                ow = _even((W or 1280) * float(scale_value or 0.4))
                chain.append(f"scale={ow}:-2")
        if look:
            # the Look of the footage it replaces, at the cutaway's own size
            chain += ["format=yuv420p"] + look
        ov_src = f"{idx}:v"
        tone = take_tone_windows(edl, o_start, o_dur) \
            if takes_tone(item) else []
        if tone:
            # The take shown as a picture takes the take's own keyed grade,
            # exactly the windows the footage under it gets (gradewin).
            import gradewin
            parts.append(f"[{idx}:v]{','.join(chain + ['format=yuv420p'])}"
                         f"[ovt{j}]")
            ov_src = f"ovt{j}"
            for k, it in enumerate(tone):
                ov_src = gradewin.grade_graph(parts, ov_src, f"ovt{j}_{k}",
                                              it, rect[2], rect[3])
            chain = []
        if alpha_geq:
            chain += alpha_geq
        elif not opacity_animated:
            chain.append("format=rgba")
        if not opacity_animated and op is not None and float(op) < 0.999:
            chain.append(f"colorchannelmixer=aa={float(op):.3f}")
        ent, ext = item.get("entrance"), item.get("exit")
        ed = min(float(item.get("transition_s") or 0.35), o_dur / 3)
        # A still whose picture stops changing once it is in needs only the
        # frames that change (HELD_STILL_MIN_S above).
        fps3 = fxprims.fps3(fps)
        hold = None
        if item["kind"] == "image" and not look and not tone \
                and not scale_animated and not opacity_animated \
                and not isinstance(item.get("rotation"), list) \
                and o_dur >= HELD_STILL_MIN_S:
            hold = (math.ceil(ed * fps3) + 2,
                    max(0, math.floor((o_dur - ed) * fps3) - 1))
        base_chain = list(chain)
        if hold:
            chain.append(f"trim=end_frame={hold[0]}")
        if ent == "fade":
            chain.append(f"fade=t=in:st=0:d={ed:.2f}:alpha=1")
        fade_out = (f"fade=t=out:st={max(0.0, o_dur - ed):.2f}"
                    f":d={ed:.2f}:alpha=1")
        if ext == "fade" and not hold:
            chain.append(fade_out)
        fades_end = len(chain)
        rot = item.get("rotation")
        if isinstance(rot, list):
            rad = f"({_anim_expr(rot, 't')})*PI/180"
            if scale_animated:
                # rotate's ow/oh are init-only.  If its input starts small,
                # an ordinary hypot(iw,ih) canvas permanently crops a later
                # scale-up.  Pad every frame onto one canvas derived from the
                # largest authored width (and the source aspect), then rotate
                # that fixed canvas in place.  Position remains center-based.
                max_scale = max(float(k["v"]) for k in scale_value)
                max_width = _even((W or 1280) * max_scale)
                diagonal = (
                    f"ceil(hypot({max_width},ih*{max_width}/iw)/2)*2")
                chain.append(
                    f"pad=w='{diagonal}':h='{diagonal}':"
                    "x='(ow-iw)/2':y='(oh-ih)/2':"
                    "color=black@0:eval=frame")
                chain.append(
                    f"rotate=angle='{rad}':c=black@0.0:ow=iw:oh=ih")
            else:
                chain.append(
                    f"rotate=angle='{rad}':c=black@0.0:"
                    "ow='hypot(iw,ih)':oh='hypot(iw,ih)'")
        elif rot and scale_animated:
            # A tilted card that settles: rotate sizes its canvas once, from
            # the first frame, and an eval=frame scale then hands it frames
            # of another size. It read past the smaller frames' edges: a
            # wrapped sliver of the picture at one side and a coloured line
            # under it (p5374, rated broken_render / off_centre_card). Every
            # frame goes onto one fixed canvas first, as for an animated tilt.
            rad = float(rot) * 3.14159265 / 180.0
            max_width = _even((W or 1280) * max(float(k["v"])
                                                for k in scale_value))
            diagonal = f"ceil(hypot({max_width},ih*{max_width}/iw)/2)*2"
            chain.append(f"pad=w='{diagonal}':h='{diagonal}':"
                         "x='(ow-iw)/2':y='(oh-ih)/2':"
                         "color=black@0:eval=frame")
            chain.append(f"rotate={rad:.4f}:c=black@0.0:ow=iw:oh=ih")
        elif rot:
            rad = float(rot) * 3.14159265 / 180.0
            chain.append(f"rotate={rad:.4f}:c=black@0.0"
                         f":ow=rotw({rad:.4f}):oh=roth({rad:.4f})")
        first_frame = first_frame_at(o_start, fps)
        end_frame = first_frame_at(o_start + o_dur, fps)
        rot_part = chain[fades_end:]

        def _placed(offset):
            # Integer frame gates own the handoff: frame n of this stream
            # lands on programme frame first_frame + offset + n.
            return [f"settb=AVTB,setpts=floor((N+{first_frame + offset}-.5)"
                    f"/{fps:.9f}/TB)"]
        chain.append(f"fps={fps}:start_time=0")
        if item["kind"] == "image":
            # The demuxer's bounded still can end before framesync samples
            # its final enabled frame. The integer gate owns the handoff.
            chain.append("tpad=stop_mode=clone:stop=2")
        chain += _placed(0)
        out_from = None   # the programme frame a held still's fade-out takes
        if hold and ext == "fade":
            # its own short stream: the still's frames from just before the
            # fade, on the frames they have in the looped still
            out_from = first_frame + hold[1]
            tail = [f"trim=end_frame={math.ceil(o_dur * fps3) - hold[1] + 1}",
                    f"setpts='(N+{hold[1]})/{fps3:.3f}/TB'", fade_out,
                    *rot_part, *_placed(hold[1])]
            parts.append(f"[{ov_src}]{','.join(base_chain)},split"
                         f"[ovh{j}][ovt{j}]")
            parts.append(f"[ovh{j}]{','.join(chain[len(base_chain):])}"
                         f"[ovp{j}]")
            parts.append(f"[ovt{j}]{','.join(tail)}[ovq{j}]")
        else:
            parts.append(f"[{ov_src}]{','.join(chain)}[ovp{j}]")
        # position: keyframed fractions of the MAIN frame, center-anchored.
        # Slide entrance/exit rides the position expression (quadratic ease
        # from/to one frame-width/height away).
        lt = f"(t-{o_start:.3f})"
        xe = f"main_w*({_anim_expr(item.get('x', 0.5), lt)})-w/2"
        ye = f"main_h*({_anim_expr(item.get('y', 0.5), lt)})-h/2"
        if item.get("fit") in ("cover", "picture"):
            # Fit owns both size and position. A full-frame cutaway carrying
            # a PIP y=.8 otherwise exposes the speaker's forehead above it.
            # x/y/scale are ignored by the cover contract (OverlayItem).
            xe = f"{rect[0]}+({rect[2]}-w)/2"
            ye = f"{rect[1]}+({rect[3]}-h)/2"
        if ent == "slide_left":       # arrives moving leftward: from right
            xe += f"+main_w*pow(max(0,1-{lt}/{ed:.2f}),2)"
        elif ent == "slide_right":
            xe += f"-main_w*pow(max(0,1-{lt}/{ed:.2f}),2)"
        elif ent == "slide_up":       # arrives moving upward: from below
            ye += f"+main_h*pow(max(0,1-{lt}/{ed:.2f}),2)"
        xt0 = max(0.0, o_dur - ed)
        if ext == "slide_left":
            xe += f"-main_w*pow(max(0,({lt}-{xt0:.2f})/{ed:.2f}),2)"
        elif ext == "slide_right":
            xe += f"+main_w*pow(max(0,({lt}-{xt0:.2f})/{ed:.2f}),2)"
        elif ext == "slide_up":
            ye += f"-main_h*pow(max(0,({lt}-{xt0:.2f})/{ed:.2f}),2)"
        shown_to = end_frame if out_from is None else out_from
        parts.append(
            f"[{vlabel}][ovp{j}]overlay=x='{xe}':y='{ye}'"
            f":eof_action={'repeat' if hold else 'pass'}"
            f":enable='gte(n,{first_frame})*lt(n,{shown_to})'"
            f"[vov{j}]")
        vlabel = f"vov{j}"
        if out_from is not None:
            parts.append(
                f"[{vlabel}][ovq{j}]overlay=x='{xe}':y='{ye}':eof_action=pass"
                f":enable='gte(n,{shown_to})*lt(n,{end_frame})'[vox{j}]")
            vlabel = f"vox{j}"
    # Picture design precedes typography: captions, labels, and branding keep
    # their delivery-resolution geometry when the footage opens into a card.
    vlabel = picture_cards.append_graph(
        parts, vlabel, picture_card_inputs, W, H, fps,
        (edl.get("frame") or {}).get("picture"),
        runs=card_runs, anim=card_anim)
    # Browser-rendered motion design under the dialogue captions...
    vlabel = motion_layer.append_graph(parts, vlabel, motion_inputs,
                                       "below_captions", fps, plan=fx_plan)
    # ---- fx: pre_captions stage — over cards and graphics, under the words.
    vlabel = fxgraph.apply_stage("pre_captions", parts, vlabel, fx_plan)
    if ass_path:
        # fontsdir points libass at the premium fonts bundled with the
        # worker (worker/fonts) — system fontconfig still supplies DejaVu
        # and the Noto fallbacks for scripts the bundled fonts lack.
        #
        # cap_burn_offset (round 93): a stitched-preview PIECE burns its
        # captions from the FULL program's ASS at full-program TIMESTAMPS —
        # the frames time-travel to output clock w0 for the burn, then come
        # back. libass picks the frame's events statelessly, so an event
        # already mid-display at the piece boundary renders exactly as the
        # full render would — karaoke, transforms and fades included. This
        # is what freed stitch boundaries from caption timing entirely (a
        # dynamic-caption project tiles the whole program with animated
        # events; no boundary could avoid them).
        if cap_burn_offset:
            parts.append(
                f"[{vlabel}]setpts=PTS+{cap_burn_offset:.4f}/TB,"
                f"subtitles=filename='{ass_path}'"
                f":fontsdir='{caplib.FONTS_DIR}',"
                f"setpts=PTS-STARTPTS[vsub]")
        else:
            parts.append(f"[{vlabel}]subtitles=filename='{ass_path}'"
                         f":fontsdir='{caplib.FONTS_DIR}'[vsub]")
        vlabel = "vsub"
    if gfx_ass_path:
        # The motion-graphics layer burns on its own pass ABOVE captions —
        # a title always wins over a caption crossing it (see graphics.py
        # for why it is a separate file, not extra caption events).
        parts.append(f"[{vlabel}]subtitles=filename='{gfx_ass_path}'"
                     f":fontsdir='{caplib.FONTS_DIR}'[vgfx]")
        vlabel = "vgfx"
    # ...and designed moments above every text layer (still under the
    # frame-shift bars, floating plate, watermark and end card).
    vlabel = motion_layer.append_graph(parts, vlabel, motion_inputs,
                                       "above_captions", fps, plan=fx_plan)
    # ---- fx: over_type stage — over every text layer, and still UNDER the
    # aspect bars, the screen-frame plate, the watermark and the end card
    # (owner rule 4; tests/test_w0b_render.py pins it bit-exact).
    vlabel = fxgraph.apply_stage("over_type", parts, vlabel, fx_plan)
    if pm is not None:
        # every program-matte branch nobody took ends here, before the
        # bars, the plate, the watermark and the end card
        pm.close(parts)
    # ---- mid-video aspect change (round 51) -----------------------------
    # The bars go on ABOVE the captions on purpose: when the frame narrows to
    # 9:16, anything outside the new window is outside the FRAME, and a caption
    # half-hanging into the letterbox is the single artefact that would give
    # the effect away as a matte rather than a reframe.
    if shifts and _FRAME_SHIFT_BARS.get():
        # NOT drawbox. drawbox evaluates x/y/w/h ONCE, at configuration time —
        # verified against ffmpeg, where a box with w='320*t/2' renders at a
        # constant width for the whole clip (and w=0 means "the input's full
        # width", so a zero-thickness bar blanks the frame instead of
        # disappearing). overlay DOES re-evaluate its position per frame with
        # eval=frame, so each bar is a full-frame colour plate slid in from
        # off-screen: the visible part of it IS the bar, and its thickness
        # animates because its position does.
        col = (shifts[0].get("color") or "#000000").lstrip("#")
        # The expressions are resolved BEFORE the split is emitted. Deciding
        # how many bar copies to fan out and then skipping one in the loop
        # would leave a split output unconnected, which ffmpeg rejects — the
        # whole render dies rather than one effect being missing.
        axes = []
        for axis, pts, dim in (("w", shift_w, W or 1280),
                               ("h", shift_h, H or 720)):
            if not screenframe.track_varies(pts):
                continue
            expr = travel.path_value_expr(pts, "v", "t", 0.0, tl.out_duration,
                                          default=1.0, ease="cubic_in_out")
            if expr:
                axes.append((axis, dim, expr))
        if axes:
            n_bars = 2 * len(axes)
            parts.append(
                f"color=c=0x{col}:s={W or 1280}x{H or 720}:r={fps:.3f}:"
                f"d={tl.out_duration + 1.0:.3f},format=rgba,split"
                + (f"={n_bars}" if n_bars > 2 else "")
                + "".join(f"[fsb{i}]" for i in range(n_bars)))
        bar_i = 0
        for axis, dim, expr in axes:
            # bar thickness = half of what the target aspect gives up
            thick = f"({dim}*(1-({expr}))/2)"
            for k, pos in enumerate((f"({thick})-{dim}", f"{dim}-({thick})")):
                out_lab = f"vfs{axis}{k}"
                xy = (f"x='{pos}':y=0" if axis == "w"
                      else f"x=0:y='{pos}'")
                # shortest=1: the bar plate runs 1 s past the programme, and
                # without it the overlay held the programme's last frame for
                # that second — the end card started late and lost its last
                # second (owner rule 4; found by the Wave 0 brand test).
                parts.append(
                    f"[{vlabel}][fsb{bar_i}]overlay={xy}:eval=frame:"
                    f"format=auto:shortest=1[{out_lab}]")
                vlabel = out_lab
                bar_i += 1
    # ---- the floating rounded window (round 51) -------------------------
    # ONE composite: the finished picture is scaled into the plate's hole and
    # the plate — backdrop, shadow and rounded corners already drawn — is laid
    # over it. Applied after captions and graphics so the whole finished video
    # is what floats, which is what the look means.
    if plate_idx is not None and plate_box:
        pw, ph, ox, oy = plate_box
        parts.append(f"[{vlabel}]scale={pw}:{ph},setsar=1[vsfp]")
        parts.append(f"[vsfp]pad={W}:{H}:{ox}:{oy}:color=black[vsfb]")
        parts.append(f"[{plate_idx}:v]format=rgba[vsfpl]")
        # shortest=1: the looped plate input runs 5 s past the programme;
        # without it the overlay held the programme's last frame through
        # those 5 s and the end card was never shown (owner rule 4).
        parts.append("[vsfb][vsfpl]overlay=0:0:format=auto:shortest=1[vsf]")
        vlabel = "vsf"
    fade_in = float(fx.get("fade_in_s") or 0.0)
    fade_out = float(fx.get("fade_out_s") or 0.0)
    if fade_in:
        parts.append(f"[{vlabel}]fade=t=in:st=0:d={fade_in:.2f}[vfi]")
        vlabel = "vfi"
    if fade_out:
        st = max(0.0, total_dur - fade_out)
        parts.append(f"[{vlabel}]fade=t=out:st={st:.2f}:d={fade_out:.2f}[vfo]")
        vlabel = "vfo"
    # ---- branded end card ---------------------------------------------
    # Placed AFTER the grade, captions and fades. Upstream of the grade it
    # would be recoloured (GRADE_FILTERS['bw'] desaturates the brand red,
    # 'vintage' tints it); upstream of fade_out a user's fade-to-black would
    # swallow the branding instead of ending the programme. It is deliberately
    # Video is concatenated independently from audio when a score reaches the
    # last program frame. That lets exactly that music continue through the
    # card without reviving speech, voiceover, sound effects, or room tone.
    #
    # The preview downscale happens AFTER the concat, not before. Doing it
    # first and then forcing the programme back to WxH for concat compatibility
    # would scale a 480p preview back UP to full resolution — a preview that is
    # slower to encode and larger than the final it is standing in for.
    # Free-tier mark on the PROGRAM stream, before any end card is
    # concatenated — the card is already branded, and marking it would stack
    # two logos on one frame.
    if robot_idx is not None:
        parts.extend(_watermark_parts(vlabel, "vwm", robot_idx,
                                      wm_ass_path, W, H, wm_anchor_y))
        vlabel = "vwm"

    outro_here = outro_s > 0.0 and card_idx is not None
    if outro_here:
        # Force exact geometry before concat. concat demands identical
        # dimensions, SAR and pixel format across segments, and the cheap
        # graph (no inserts, no reframe, no zoom) makes no such guarantee.
        #
        # But "exact" must not mean "different from what this render would
        # otherwise have produced". Two properties the cheap graph passes
        # through untouched, both measured as regressions before this:
        #
        #  * SAR. Anamorphic sources (a 16:9 picture stored in 4:3 pixels)
        #    carry a non-1 pixel aspect. A blanket setsar=1 at the coded width
        #    squashes the picture, so the width is widened to the DISPLAY
        #    width first and the result genuinely is square-pixel.
        #  * Frame rate. `fps` is capped at 60 for the normalized path; the
        #    cheap path keeps the source's own rate. Forcing the cap turned a
        #    120fps export into 60fps only because it gained an end card.
        #
        # When do_norm already ran, the programme is W x H, SAR 1, at `fps` —
        # so those are the right targets and no correction applies.
        sar = 1.0 if do_norm else (float(src_sar) or 1.0)
        oW = W if abs(sar - 1.0) < 0.001 else _even(W * sar)
        ofps = fps if (do_norm or not src_fps) else float(src_fps)
        # Both sides of the join are pinned to the source's matrix
        # (_outro_matrix): an explicit scale converts with the right
        # coefficients, where a relabel (setparams) would only retag them.
        pin = _outro_matrix(src_color_space)
        csp = f":out_color_matrix={pin}:out_range=tv" if pin else ""
        card_csp = f"scale=out_color_matrix={pin}:out_range=tv," if pin else ""
        card_parts, join_n = outro_card_parts(
            card_idx, oW, H, ofps, outro_s, card_csp,
            motion=not str(endcard_path() or "").lower().endswith(IMAGE_EXTS),
            program_s=total_dur)
        parts.extend(card_parts)
        # The join (OUTRO_VERSION 15): the card's head — its reveal, alpha
        # ramping in — dissolves over the programme's last live frames, on the
        # programme's own geometry, so the card is fully formed on the frame
        # the programme ends and [ovid] continues it with no black frame, no
        # held frame and no second fade. Laid over the FINISHED programme
        # (after the mark): the mark is drawn exactly as before on every
        # programme frame — the same pixels, the same format negotiation —
        # and leaves with the picture it is on, never landing on the card.
        # Before t_join the overlay has no frame and passes the programme
        # through untouched.
        parts.append(f"[ohead]{card_csp}format=yuva420p"
                     + (f",scale={W}:{H}" if oW != W else "") + "[oheadp]")
        head = "oheadp"
        # On the programme's own frame grid (its frames are those before
        # program_render_s), a quarter frame early so each head frame meets
        # exactly its programme frame whatever the two time bases round to
        # (re-based to microseconds first: on the card's 1/fps base a
        # sub-frame offset rounds to a whole frame).
        n_prog = math.ceil(program_render_s(tl, ofps) * ofps - 1e-6)
        t_join = (n_prog - join_n - 0.25) / ofps
        parts.append(f"[{head}]settb=AVTB,setpts=PTS-STARTPTS+"
                     f"{max(0.0, t_join):.6f}/TB[oheadt]")
        parts.append(f"[{vlabel}][oheadt]overlay=0:0:format=auto:"
                     "eof_action=repeat[vjoin]")
        vlabel = "vjoin"
    v_final = "vout"
    # Only when the programme is still taller than the preview height —
    # preview_geometry now caps H there, so on every path that goes through it
    # this is a no-op and is skipped rather than emitted as an extra
    # full-frame pass. Kept for any caller that builds a graph without it.
    if not outro_here and preview and _needs_preview_downscale(H):
        parts.append(rf"[{vlabel}]scale=-2:min({config.PREVIEW_MAX_HEIGHT}\,"
                     r"floor(ih/2)*2)[vsc]")
        vlabel = "vsc"
    if outro_here:
        parts.append(f"[{vlabel}]scale={oW}:{H}{csp},setsar=1,"
                     f"format=yuv420p[vprog]")
        v_final = "vprog"
    else:
        parts.append(f"[{vlabel}]format=yuv420p[vout]")

    # program audio: level the dialogue, duck it under active voiceover, then
    # mix music + voiceover + sfx onto it.
    alabel = "ac"
    if dialogue_gain and master == "social":
        # Mastered mixes level the program's own speech first (see
        # dialogue_level): the sfx/music/voiceover gains then sit against a
        # steady -20 LUFS voice instead of whatever the mic recorded, and two
        # speakers on different mics meet in the middle. Program time, after
        # concat, before the voiceover duck and the card's silent pad.
        parts.append(f"[ac]{dialogue_level.volume_filter(dialogue_gain)}"
                     "[alev]")
        alabel = "alev"
    music_gain = (edl.get("master") or {}).get("recorded_music_gain_db")
    if sfx_inputs and music_gain:
        parts.append(f"[{alabel}]volume={music_gain:.2f}dB[arecordedmusic]")
        alabel = "arecordedmusic"
    for j, (_, item, _) in enumerate(sfx_inputs or []):
        depth = item.get("source_duck_db")
        if depth or item.get("_recorded_cue"):
            import sound_library
            at = sound_library.hit_at(item)
            left, right, depth = item.get("_recorded_cue") or (at, at+.09, depth)
            env = measured_duck([(max(0., left-.045), right+.025)], -depth, ramp=.09)
            parts.append(f"[{alabel}]{env}[cuebg{j}]")
            alabel = f"cuebg{j}"
    duck_wins = merge_spans(
        [(max(0.0, float(vo["start_output_s"])),
          min(tl.out_duration, float(vo["start_output_s"]) + vd))
         for _idx, vo, vd in vo_inputs if vo.get("duck_others", True)], 0.05)
    duck_wins = [(s, e) for s, e in duck_wins if e - s > 0.05]
    if duck_wins:
        parts.append(f"[{alabel}]volume={DUCK_DB}dB:"
                     f"enable='{_enable_expr(duck_wins)}'[aduck]")
        alabel = "aduck"

    mix_labels = []
    music_inputs = [entry for entry in (music_inputs or [])
                    if _music_program_span(entry[1], total_dur)]
    carry_outro_s = _music_carry_outro_s(edl, outro_s)
    carry_js = {
        j for j, (_i, item, _d) in enumerate(music_inputs)
        if carry_outro_s > 0.0
        and _music_on_final_frame(item, total_dur, fps)}
    carry_music = bool(carry_js)
    audio_dur = total_dur + carry_outro_s if carry_music else total_dur
    if carry_music:
        # Extend the FIRST input of amix with SILENCE so duration=first remains
        # an exact program+card clock. Only qualifying music branches below
        # contain sound in the extra window. Padding before asplit also gives
        # smooth-duck sidechains a silent reference to release into instead of
        # ending abruptly at the program/card junction.
        parts.append(f"[{alabel}]apad,"
                     f"atrim=end={audio_dur:.3f}[acard]")
        alabel = "acard"
    # Smooth (sidechain) ducking: each opted-in music item compresses
    # against a copy of the program audio, so the bed dips WITH the voice
    # and swells back in the gaps instead of the legacy -12dB step. Split
    # the program feed once, before the mix consumes it.
    smooth_js = [j for j, (_i, item, _d) in enumerate(music_inputs or [])
                 if item.get("duck", True)
                 and item.get("duck_mode") == "smooth"]
    if smooth_js:
        taps = "".join(f"[dref{j}]" for j in smooth_js)
        parts.append(f"[{alabel}]asplit={len(smooth_js) + 1}"
                     f"[aduckm]{taps}")
        alabel = "aduckm"
    if music_inputs:
        speech = _speech_spans_out(index, tl)
        for j, (input_idx, item, track_dur) in enumerate(music_inputs):
            m_start, m_end = _music_render_span(
                item, total_dur,
                outro_s=carry_outro_s if j in carry_js else 0.0, fps=fps)
            dur = m_end - m_start
            # Offset seeks INTO the track — start on the drop instead of the
            # intro. With -stream_loop the trim window runs straight across
            # repeats, so this one atrim expresses both "seek in" and
            # "loop until the span is full".
            off = max(0.0, float(item.get("offset_s") or 0.0))
            if track_dur and off >= track_dur - 0.05:
                off = 0.0          # past the end would render pure silence
            smooth = j in smooth_js
            duck = ""
            if item.get("duck", True) and not smooth and speech:
                win = [(max(s, m_start), min(e, m_end)) for s, e in speech
                       if min(e, m_end) - max(s, m_start) > 0.05]
                if win and item.get("duck_db") is not None:
                    duck = "," + measured_duck(win, float(item["duck_db"]))
                elif win:
                    duck = f",volume={DUCK_DB}dB:enable='{_enable_expr(win)}'"
            # Fades are the music item's OWN, and must land before adelay
            # while t=0 still means "the music's first sample". Clamped to
            # half the span so a 2s sting can't fade in past its own end.
            fades = ""
            fi = min(max(0.0, float(item.get("fade_in_s") or 0.0)), dur / 2)
            # A carried score is one continuous source window. Its authored
            # item fade belongs to the old program edge and would turn the
            # whole five-second card silent, so the renderer-owned final-mix
            # fade below replaces it. Non-carried items remain untouched.
            fo = 0.0 if j in carry_js else min(
                max(0.0, float(item.get("fade_out_s") or 0.0)), dur / 2)
            if fi > 0.01:
                fades += f",afade=t=in:st=0:d={fi:.2f}"
            if fo > 0.01:
                fades += (f",afade=t=out:st={max(0.0, dur - fo):.2f}"
                          f":d={fo:.2f}")
            delay_ms = int(m_start * 1000)
            delay = f",adelay={delay_ms}:all=1" if delay_ms > 0 else ""
            parts.append(
                f"[{input_idx}:a]atrim=start={off:.3f}:end={off + dur:.3f},"
                f"asetpts=PTS-STARTPTS{fades},"
                f"volume={item.get('gain_db', -18)}dB,"
                f"aresample=48000{delay}{duck}[mus{j}]")
            # fx: music_bus stage — this item's bus, on the program clock,
            # after its own fit and fades, before ducking and the mix.
            mus = fxgraph.apply_music_bus(parts, f"mus{j}", item.get("id"),
                                          fx_plan)
            windows = item.get("_cue_windows") or []
            if windows:
                # Concurrent hits share a single dip on the bed.
                terms = [f"{db:.1f}*clip((t-({t-.10:.4f}))/.10,0,1)*"
                         f"clip(({t+.32:.4f}-t)/.20,0,1)" for t, db in windows]
                while len(terms) > 1:
                    terms = [f"max({terms[i]},{terms[i+1]})" if i+1 < len(terms)
                             else terms[i] for i in range(0, len(terms), 2)]
                parts.append(f"[{mus}]volume='pow(10,-({terms[0]})/20)':eval=frame[seat{j}]")
                mus = f"seat{j}"
            if smooth:
                # After adelay both streams share the program clock, so the
                # compressor reacts to the words playing at that instant.
                # threshold 0.03 ~= -30dBFS: real speech, not room tone.
                parts.append(f"[{mus}][dref{j}]sidechaincompress="
                             f"threshold=0.03:ratio=12:attack=180:"
                             f"release=550[musc{j}]")
                mix_labels.append(f"[musc{j}]")
            else:
                mix_labels.append(f"[{mus}]")
    for j, (input_idx, vo, vd) in enumerate(vo_inputs):
        delay_ms = int(max(0.0, float(vo["start_output_s"])) * 1000)
        delay = f",adelay={delay_ms}:all=1" if delay_ms > 0 else ""
        off = max(0.0, float(vo.get("source_offset_s") or 0.0))
        trim = (f"atrim=start={off:.3f}:end={off + vd:.3f},"
                "asetpts=PTS-STARTPTS,")
        tail_guard = (f",atrim=end={total_dur:.3f}"
                      if carry_music else "")
        parts.append(f"[{input_idx}:a]{trim}"
                     f"volume={vo.get('gain_db', 0.0)}dB,"
                     f"aresample=48000{delay}{tail_guard}[vo{j}]")
        mix_labels.append(f"[vo{j}]")
    for j, (input_idx, item, _sdur) in enumerate(sfx_inputs or []):
        at = max(0.0, min(float(item.get("at") or 0.0), tl.out_duration))
        delay_ms = int(at * 1000)
        delay = f",adelay={delay_ms}:all=1" if delay_ms > 0 else ""
        offset = max(0.0, float(item.get("offset_s") or 0.0))
        trim = f"atrim=start={offset:.3f},asetpts=PTS-STARTPTS," if offset else ""
        span = float(item.get("dur_s") or 0.0)
        if span > 0:
            # dur_s stops a long recording (a typing run) with its visible
            # event; the short fade keeps the stop from clicking.
            fade = min(0.12, span / 3.0)
            trim = (f"atrim=start={offset:.3f}:end={offset + span:.3f},asetpts=PTS-STARTPTS,"
                    f"afade=t=out:st={max(0.0, span - fade):.3f}:d={fade:.3f},")
        # No ducking. A normal one-shot plays its full length; offset_s is an
        # explicit exception for taking the requested hit from inside a long
        # extracted audio track. amix still stops its tail at programme end.
        tail_guard = (f",atrim=end={total_dur:.3f}"
                      if carry_music else "")
        parts.append(f"[{input_idx}:a]{trim}"
                     f"volume={item.get('gain_db', -6.0)}dB,"
                     f"aresample=48000{delay}{tail_guard}[sfx{j}]")
        mix_labels.append(f"[sfx{j}]")

    outro_on = outro_here          # one predicate, so the video and audio
    loud = master == "social"
    if loud and ambient_bed and not music_inputs and not vo_inputs:
        # Nothing to master: the program's sound is its room tone (and any
        # sound effects placed on it). loudnorm would raise that floor to
        # -14 LUFS (p5744: +28 dB of room tone over the upload).
        loud = False
    a_prog = "aprog"
    # De-click edges (edge_fades): the programme's own sound, measured on
    # its own clock — on the block clock that is the blocks' exact length.
    edge_in, edge_out = edge_fades(
        total_dur, *(program_edges or (False, False)), fade_in=fade_in,
        fade_out=fade_out or outro_on, carry_music=carry_music)
    prog_audio_s = (sum(blk_len.values()) if blk_len else total_dur)
    a_final = "apre" if (fade_in or fade_out or outro_on
                         or edge_in or edge_out) else a_prog
    if mix_labels:
        parts.append(f"[{alabel}]" + "".join(mix_labels) +
                     f"amix=inputs={1 + len(mix_labels)}:duration=first:"
                     f"normalize=0[{a_final}]")
    else:
        parts.append(f"[{alabel}]anull[{a_final}]")
    if a_final == "apre":
        # Deliberately NO limiter on the sfx mix. The obvious guard against a
        # one-shot summing past 0 dBFS is an alimiter, but alimiter has 5ms of
        # lookahead and therefore DELAYS the whole programme audio by 5ms
        # against the picture — measured, by differencing two renders that
        # should have been identical outside the sfx. Trading a global A/V
        # offset for a hypothetical transient clip is a bad deal, and the
        # pipeline already sums voiceover at 0 dB with no limiter. Headroom is
        # handled where it belongs instead: the pack is normalized to -16 LUFS
        # and sfx default to -6 dB, so the loudest one peaks near -7 dBFS.
        chain = []
        if fade_in:
            chain.append(f"afade=t=in:st=0:d={fade_in:.2f}")
        if edge_in:
            chain.append(f"afade=t=in:st=0:d={edge_in:.3f}")
        if edge_out:
            chain.append(f"afade=t=out:st={prog_audio_s - edge_out:.6f}"
                         f":d={edge_out:.3f}")
        if carry_music:
            # The carried path has exactly one ending fade, on the completed
            # mix at the far edge of the card. It replaces both the item's
            # normal fade and the silent-card 0.25s program fade, preserving
            # level and compressor release across the junction.
            d = min(config.OUTRO_MUSIC_FADE_OUT_S, carry_outro_s,
                    audio_dur / 2)
            if d > 0.01:
                chain.append(f"afade=t=out:st={audio_dur - d:.2f}"
                             f":d={d:.2f}")
        elif fade_out:
            st = max(0.0, total_dur - fade_out)
            chain.append(f"afade=t=out:st={st:.2f}:d={fade_out:.2f}")
        elif outro_on:
            # Without this the programme's music or speech cuts dead into the
            # card's silence. Skipped when the EDL sets its own fade_out,
            # which already lands the programme in silence.
            d = min(config.OUTRO_AUDIO_TAIL_FADE_S, total_dur / 2)
            if d > 0.01:
                chain.append(f"afade=t=out:st={total_dur - d:.2f}"
                             f":d={d:.2f}")
        parts.append(f"[apre]{','.join(chain) or 'anull'}[{a_prog}]")

    # The mastered sound restamped on its samples wherever the card concat
    # below does not do it (a card-less programme — every preview — and a
    # carried score; render polish review, Oct 2026). loudnorm stamps its
    # frames on its own grid: on the Thiel preview it left a 39 ms hole in
    # the timestamps at 30 s with no sample missing, so the export's -t cut
    # the programme's last 39 ms of sound (and the de-click fade-out there)
    # and the file carried a 39 ms A/V jump for players that honour stamps.
    # The stream is contiguous from 0 (asetpts=PTS-STARTPTS blocks, amix),
    # so N/SR is its true clock.
    restamp = ",asetpts=N/SR/TB" if (not outro_on or carry_music) else ""
    if loud:
        # Master loudness: -14 LUFS with codec-safe true-peak headroom.
        # loudnorm's single pass can miss short nonlinear mixes and AAC can
        # add inter-sample overs. A latency-compensated hard ceiling follows
        # it, so QC cannot report positive dBTP while picture/audio stay in
        # sync. The limiter does not auto-level back to 0 dBFS (`level=0`).
        # Ordinarily this is the PROGRAM only (the silent card is concatenated
        # afterward). A carried score is one continuous mix instead; measuring
        # it as one stream avoids a gain discontinuity at the card junction.
        # loudnorm internally resamples to 192k, so pin the format back after.
        nxt = "amst" if outro_on else "aout"
        parts.append(f"[{a_prog}]loudnorm=I=-14:TP=-2.0:LRA=11,"
                     "alimiter=limit=0.75:attack=5:release=50:level=0:"
                     "latency=1,"
                     f"{AUDIO_NORM}{restamp}[{nxt}]")
        a_prog = nxt
    else:
        nxt = "amst" if outro_on else "aout"
        parts.append(f"[{a_prog}]alimiter=limit=0.75:attack=5:release=50:"
                     f"level=0:latency=1,{AUDIO_NORM}{restamp}[{nxt}]")
        a_prog = nxt

    if outro_on:
        shrink = preview and _needs_preview_downscale(H)
        cat_v = "vcat" if shrink else "vout"
        if carry_music:
            # Picture concatenates alone; [a_prog] already spans the exact
            # program+card duration and contains only carried music after the
            # program boundary. Never route VO/SFX/ambience into this tail.
            parts.append(f"[{v_final}][ovid]"
                         f"concat=n=2:v=1:a=0[{cat_v}]")
            parts.append(f"[{a_prog}]anull[aout]")
        else:
            # Existing silent-card behavior when no score reaches the final
            # program frame. concat starts the card after the LATER of the
            # programme's picture and sound, and the mastering chain stamps
            # the sound's last frames up to 0.1 s past its last sample
            # (loudnorm flushes on its own 100 ms grid): the card began up to
            # three frames late, the programme's last frame repeated into the
            # gap and -t cut the card's own last frames (cut hygiene, Oct
            # 2026). Restamped on its samples, the sound ends with the
            # picture and the card follows the programme's last frame.
            parts.append(f"anullsrc=r=48000:cl=stereo:d={outro_s:.3f},"
                         "aformat=sample_fmts=fltp:"
                         "channel_layouts=stereo[osil]")
            parts.append(f"[{a_prog}]asetpts=N/SR/TB[aprogc]")
            parts.append(f"[{v_final}][aprogc][ovid][osil]"
                         f"concat=n=2:v=1:a=1[{cat_v}][aout]")
        if shrink:
            parts.append(rf"[vcat]scale=-2:min({config.PREVIEW_MAX_HEIGHT}\,"
                         r"floor(ih/2)*2),format=yuv420p[vout]")

    return ";".join(parts)


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")

# A still is downscaled once, before the graph, to the pixels the graph can
# use: the cover size of the output frame (insert camera moves ride the
# normalized W x H program after concat, so more source pixels are never
# sampled). Only when it saves at least this share of the pixels.
STILL_PRESCALE_MAX_SCALE = 0.8
# Pillow modes a prescale may touch (8 bits per channel, no colour model of
# its own); anything else is left to ffmpeg exactly as before.
_STILL_PRESCALE_MODES = ("RGB", "RGBA", "L", "LA", "P")


def _insert_still(path, item, W, H, workdir, cover=False):
    """A still downscaled to cover W x H (crop and rotation honoured), or
    ``path`` itself when that would save little or anything goes wrong.

    Symmetric in orientation (EXIF or the insert's own rotation), so it
    never leaves fewer pixels than either orientation's cover needs. The
    EXIF block is preserved, so ffmpeg sees the same orientation as before.

    cover=True (the caller resolved the insert to the centre-crop mode on a
    full-frame picture) goes one step further and centre-crops to exactly
    W x H, which is what the graph's scale+crop would produce: every looped
    image input holds ~8 decoded frames, so frame size IS the per-input
    memory (30 photos: 3.0 GB at camera size, 2.5 GB at cover size, 1.7 GB
    at W x H; the graph's own scale/crop become identities). Never for an
    insert crop, a rotation or an EXIF-rotated photo.
    """
    try:
        from PIL import Image
        crop = item.get("crop")
        fw = fh = 1.0
        if crop:
            x0, y0, x1, y1 = (float(c) for c in crop)
            fw, fh = max(0.05, x1 - x0), max(0.05, y1 - y0)
        with Image.open(path) as im:
            w0, h0 = im.size
            fmt = (im.format or "").upper()
            need = max(W / (w0 * fw), H / (h0 * fh),
                       W / (h0 * fh), H / (w0 * fw))
            if need >= STILL_PRESCALE_MAX_SCALE or fmt not in (
                    "JPEG", "PNG", "WEBP"):
                return path
            # Only pictures Pillow converts to 8-bit RGB(A) without loss of
            # meaning. A 16-bit grayscale scan (an archive photo, "I;16")
            # clips to white in convert("RGB") where ffmpeg reads it as
            # gray16; CMYK conversion differs from ffmpeg's; an animated
            # PNG/WebP would freeze on its first frame. Those keep the
            # original file and the graph's own scale, as before.
            if im.mode not in _STILL_PRESCALE_MODES \
                    or getattr(im, "is_animated", False):
                return path
            # EXIF is carried only JPEG -> JPEG. A PNG/WebP with an EXIF
            # block would become a JPEG whose orientation tag ffmpeg may
            # honour where it ignored the original's.
            if fmt != "JPEG" and im.info.get("exif"):
                return path
            tw = max(16, int(math.ceil(w0 * need / 2.0)) * 2)
            th = max(16, int(math.ceil(h0 * need / 2.0)) * 2)
            try:
                orientation = int(im.getexif().get(0x0112) or 1)
            except Exception:
                orientation = 0
            exact = (cover and not crop and orientation == 1
                     and not int(item.get("rotation") or 0) % 360)
            if exact:
                scale = max(W / w0, H / h0)
                tw = max(W, int(math.ceil(w0 * scale)))
                th = max(H, int(math.ceil(h0 * scale)))
            digest = hashlib.sha1(
                f"{os.path.abspath(path)}:{os.path.getsize(path)}:"
                f"{tw}x{th}:{int(W)}x{int(H) if exact else 0}".encode()
            ).hexdigest()[:16]
            alpha = im.mode in ("RGBA", "LA") or (
                im.mode == "P" and "transparency" in im.info)
            out = os.path.join(workdir, "stills",
                               f"{digest}.{'png' if alpha else 'jpg'}")
            if os.path.exists(out):
                return out
            os.makedirs(os.path.dirname(out), exist_ok=True)
            exif = im.info.get("exif")
            if fmt == "JPEG":
                im.draft("RGB", (tw, th))
            small = im.convert("RGBA" if alpha else "RGB").resize(
                (tw, th), Image.LANCZOS)
            if exact:
                left, top = (tw - int(W)) // 2, (th - int(H)) // 2
                small = small.crop((left, top, left + int(W), top + int(H)))
            tmp = out + ".part"
            if alpha:
                small.save(tmp, "PNG")
            else:
                kwargs = {"quality": 95}
                if exif:
                    kwargs["exif"] = exif
                small.save(tmp, "JPEG", **kwargs)
            os.replace(tmp, out)
            return out
    except Exception as e:
        print(f"[render] still prescale skipped ({str(e)[:120]})", flush=True)
        return path


def _plate_probe(edl, tl, src_path, src_size, W, H, frame_mode, frame_focus,
                 insert_locals, captions=False):
    """The plate probe for one render's motion layer (worker/plate.py): the
    program picture under every graphic and motion-caption cue, measured
    before the compositions render so light type can firm up its own backing
    over a bright plate. None when nothing is drawn by the motion engine."""
    if not (edl.get("motion") or captions) or \
            not motion_layer.motion_engine.available():
        return None
    return plate.Probe(edl, tl, src_path, src_size, W, H, tl.out_duration,
                       frame_mode=frame_mode, frame_focus=frame_focus,
                       insert_locals=insert_locals)


def has_picture(path):
    """True if the file carries a video stream. Permissive on a probe
    failure: a flaky probe must not drop a layer that has a picture."""
    try:
        out = media.run(["ffprobe", "-v", "error", "-select_streams", "v",
                         "-show_entries", "stream=index", "-of", "csv=p=0",
                         path], timeout=60)
        return bool(str(out).strip())
    except Exception:  # noqa: BLE001 - permissive, see above
        return True


def _sound_only_overlays(edl_dict, workdir, asset_locals=None):
    """A video overlay whose file has NO picture plays as sound.

    p6336 (27 Nov 2026, ticket #1938): a customer dropped a 4-hour lofi mix,
    an audio-only .mp4, on the Studio timeline as a video layer. The graph
    asked for that input's [N:v], which does not exist, so every preview of
    every later version failed ("No video stream found in file", ffmpeg exit
    234) and the project could not be rendered at all. The file is music: it
    now sounds at the overlay's window on the music lane (offset by its
    source start, under the speech like any bed), and the picture is the
    programme's own. A file with neither picture nor sound adds nothing. The
    stored EDL is untouched; only this render's copy changes, and the log
    says what it did."""
    overlays = (edl_dict or {}).get("overlays") or []
    if not overlays:
        return edl_dict
    kept, moved = [], []
    for item in overlays:
        key = str(item.get("asset_key") or "")
        if item.get("kind") != "video" or not key \
                or key.lower().endswith(IMAGE_EXTS):
            kept.append(item)
            continue
        local = _render_asset_source(key, "overlay", 0, workdir, asset_locals)
        if asset_locals is not None and os.path.exists(local):
            asset_locals[key] = local      # the render reads these bytes once
        if has_picture(local):
            kept.append(item)
            continue
        start = max(0.0, float(item.get("start") or 0.0))
        end = start + max(0.0, float(item.get("duration_s") or 0.0))
        print(f"[render] overlay {item.get('id')} ({key}) has no picture: "
              f"it plays as sound at {start:.2f}-{end:.2f}s", flush=True)
        if end - start > 0.001 and media.has_audio_stream(local):
            moved.append({
                "id": f"{item.get('id') or 'ov'}-sound", "storage_key": key,
                "start": start, "end": end,
                "offset_s": max(0.0, float(item.get("source_start_s") or 0.0)),
                "provenance": "user_upload"})
    if not moved and len(kept) == len(overlays):
        return edl_dict
    out = dict(edl_dict)
    out["overlays"] = kept
    out["music"] = list(out.get("music") or []) + moved
    return out


def _render_canvas_edl(edl_dict, out_path, workdir, preview, progress_cb=None,
                       want_wm=False, wm_settings=None, cancelled_cb=None,
                       audio_only=False, asset_locals=None, suppress_outro=False,
                       cap_ass_override=None, cap_burn_offset=None,
                       render_fragment=False, _base_stage=False,
                       _batch_window=None, _source_stage=False,
                       discard_audio=False, program_edges=None,
                       join_window=False):
    """Render a canvas program (round 34): a timeline with NO main video, where
    the ordered inserts (clips/images) are concatenated on the canvas, plus
    music / sfx / voiceover / manual captions / effects. Mirrors render_edl but
    assembles the ffmpeg inputs with NO input [0] main video — every input
    (silence, music, sfx, inserts, voiceover, end card) starts at index 0 — and
    takes the output geometry from the canvas rather than probing a source.
    discard_audio, program_edges: see render_edl."""
    if program_edges is None:
        program_edges = (not render_fragment, not render_fragment)
    asset_locals = dict(asset_locals or {})
    canvas_dict, fx_dropped = strip_unknown_fx(
        _sound_only_overlays(edl_dict, workdir, asset_locals))
    if fx_dropped:
        fxgraph.note_dropped(edl_dict, fx_dropped)
    edl = validate_edl(canvas_dict,
                       render_fragment=render_fragment).model_dump()
    canvas = edl["canvas"]
    W, H = int(canvas["width"]), int(canvas["height"])
    fps = max(1.0, min(float(canvas.get("fps") or 30.0), 60.0))
    if preview:
        W, H, fps = preview_geometry(W, H, fps)
    wm_anchor_y = watermark_anchor_y(edl, W, H, W, H, wm_settings)

    inserts = edl.get("inserts") or []
    voiceover = edl.get("voiceover") or []
    # keep=[] -> Timeline.out_duration == sum of insert durations (the program).
    tl = Timeline(edl["keep"], inserts)
    # Graphics that run to the programme's end cover its last frame.
    layer_end = layers_to_render_end(edl, tl, fps)
    # Resolve this before opening music inputs: a looped track may need five
    # more seconds of source to stay phase-continuous across the real card.
    outro_s = 0.0 if suppress_outro else outro_seconds(preview)
    music_outro_s = _music_carry_outro_s(edl, outro_s)
    ass_path = cap_ass_override if cap_ass_override is not None else caplib.build_ass(edl, {}, tl,
                                os.path.join(workdir, "captions.ass"),
                                play_res=(W, H))
    gfx_path = graphics.build_gfx_ass(edl, layer_end,
                                      os.path.join(workdir, "graphics.ass"),
                                      play_res=(W, H))

    # A single graph opened all 62 inputs for a repeatedly failing 4K assembly.
    # Normalize one remote source at a time, assemble at most six local clips,
    # then compose/mix/master against one local input.
    # This is an execution plan only: the saved timeline and its IDs stay intact.
    if len(inserts) > CANVAS_MAX_DIRECT_INPUTS and not audio_only and not _base_stage:
        original_progress = progress_cb
        edl, asset_locals = _bounded_canvas_program(
            edl, workdir, preview, asset_locals, cancelled_cb,
            (lambda f: original_progress(f * 0.8))
            if original_progress else None)
        inserts = edl["inserts"]
        tl = Timeline(edl["keep"], inserts)
        layer_end = layers_to_render_end(edl, tl, fps)
        if original_progress:
            progress_cb = lambda f: original_progress(0.8 + f * 0.2)

    def _fetch(key, tag, idx):
        return _render_asset_source(key, tag, idx, workdir, asset_locals)

    edl, _ = _sound_only_overlays_to_music(
        edl, lambda k: _fetch(k, "overlay", 0))

    music_inputs, insert_inputs, vo_inputs, sfx_inputs = [], [], [], []
    extra_inputs = []
    next_idx = 0                       # no main video: inputs start at [0]

    # Shared anullsrc: the program audio base and the silence under image
    # inserts / silent clips. Always present on a canvas program.
    max_len = tl.out_duration + 1
    extra_inputs += ["-f", "lavfi", "-t", f"{max_len:.2f}",
                     "-i", "anullsrc=r=48000:cl=stereo"]
    silence_idx = next_idx
    next_idx += 1

    for item in edl.get("music", []):
        # Muted and wholly out-of-program pieces stay on the workbench but do
        # not need fetching or an ffmpeg input for this render.
        audible = _music_render_span(
            item, tl.out_duration, outro_s=music_outro_s, fps=fps)
        if not audible:
            continue
        local = music_source(item["storage_key"],
                             lambda k: _fetch(k, "music", next_idx))
        # Round 79L — the item may be a VIDEO whose soundtrack plays (a song
        # dropped on the music lane); a file with NO audio stream is skipped
        # or the graph would reference a stream that does not exist.
        if not media.has_audio_stream(local):
            continue
        try:
            track_dur = media.probe_audio_duration(local)
        except Exception:
            track_dur = None
        span = audible[1] - audible[0]
        offset = max(0.0, float(item.get("offset_s") or 0.0))
        if (item.get("loop") and track_dur
                and (track_dur - offset) < span - 0.05):
            extra_inputs += ["-stream_loop", "-1"]
        extra_inputs += ["-i", local]
        music_inputs.append((next_idx, item, track_dur))
        next_idx += 1

    for item in edl.get("sfx", []):
        local = sfx_source(item["storage_key"],
                           lambda k: _fetch(k, "sfx", next_idx))
        extra_inputs += ["-i", local]
        sfx_inputs.append((next_idx, item, None))
        next_idx += 1

    insert_locals = {}           # asset key -> local file (the plate probe)
    for item in inserts:
        if audio_only and (item["kind"] == "image" or item.get("mute")):
            # The pruned graph only needs the silence branch. Do not open a
            # large visual source whose pixels and sound are both unused.
            insert_inputs.append((silence_idx, item, False))
            continue
        local = _fetch(item["asset_key"], "insert", next_idx)
        insert_locals[item["asset_key"]] = local
        if item["kind"] == "image":
            local = _insert_still(local, item, W, H, workdir)
        input_args, graph_item = render_plan.insert_input(
            item, local, fps, copy_timestamps=False)
        extra_inputs += input_args
        has_ins_audio = (item["kind"] != "image" and not item.get("mute")
                         and _render_probe(local)["has_audio"])
        insert_inputs.append((next_idx, graph_item, has_ins_audio))
        next_idx += 1

    for item in voiceover:
        local = _fetch(item["asset_key"], "vo", next_idx)
        extra_inputs += ["-i", local]
        vo_dur = max(0.0, media.probe_audio_duration(local) -
                     float(item.get("source_offset_s") or 0.0))
        if item.get("duration_s") is not None:
            vo_dur = min(vo_dur, max(0.0, float(item["duration_s"])))
        vo_inputs.append((next_idx, item, vo_dur))
        next_idx += 1

    overlay_inputs = []
    for item in edl.get("overlays") or []:
        local = _fetch(item["asset_key"], "overlay", next_idx)
        input_args, graph_item = _overlay_input(item, local, fps,
                                                copy_timestamps=False)
        extra_inputs += input_args
        overlay_inputs.append((next_idx, graph_item))
        next_idx += 1

    card_idx = None
    if outro_s > 0.0:
        extra_inputs += _endcard_input_args(endcard_path(), outro_s, fps)
        card_idx = next_idx
        next_idx += 1

    robot_idx, wm_ass_path = None, None
    mark_img = watermark_image(workdir, W, H) if want_wm else None
    if mark_img:
        extra_inputs += ["-loop", "1",
                         "-t", f"{tl.out_duration + 5.0:.3f}",
                         "-r", f"{fps:.3f}", "-i", mark_img]
        robot_idx = next_idx
        next_idx += 1

    plate_idx, plate_box = _screen_frame_input(
        edl, workdir, W, H, fps, tl.out_duration, extra_inputs, next_idx)
    if plate_idx is not None:
        next_idx += 1

    picture_card_inputs, next_idx = picture_cards.prepare_inputs(
        edl, workdir, W, H, fps, extra_inputs, next_idx)
    motion_inputs = []
    if not audio_only:
        motion_inputs, next_idx = motion_layer.prepare_inputs(
            edl, workdir, W, H, fps, layer_end, extra_inputs, next_idx,
            fetch_asset=lambda k: _fetch(k, "motion", next_idx),
            plate=_plate_probe(edl, tl, None, None, W, H,
                               (edl.get("frame") or {}).get("mode"), None,
                               insert_locals),
            behind_why=lambda m: "a canvas program has no subject footage",
            # Wave 3: layout pages fill their video slots from assets and
            # read their engine data (no footage: anchors stay authored)
            world=_world_ctx(edl, W, H, fps, tl, None, preview, None, 0.0,
                             workdir, None))
        motion_inputs = motion_layer.demote_behind(
            motion_inputs, "a canvas program has no subject footage")
    # Base stages are lossless building blocks: the final composition alone
    # masters (and levels) the joined program, exactly once.
    master = None if _base_stage else master_loudness(edl)
    # fx belong to the final composition, never to a bounded base stage.
    fx_box = [fxgraph.prepare({} if _base_stage else edl, tl=tl, W=W, H=H,
                              fps=fps, preview=preview, workdir=workdir,
                              media={"src_path": None,
                                     "asset_locals": asset_locals,
                                     "index": None,
                                     "audio_only": bool(audio_only)})]
    next_idx = fx_box[0].bind_inputs(extra_inputs, next_idx)

    def _graph(**extra):
        return build_filtergraph(edl, tl.out_duration, False, tl, ass_path,
                                 music_inputs, {}, preview,
                                 W=W, H=H, fps=fps, frame_mode=None,
                                 insert_inputs=insert_inputs,
                                 vo_inputs=vo_inputs, silence_idx=silence_idx,
                                 src_w=W, src_h=H, src_pad=0.0,
                                 sfx_inputs=sfx_inputs, outro_s=outro_s,
                                 card_idx=card_idx, src_sar=1.0, src_fps=fps,
                                 overlay_inputs=overlay_inputs,
                                 gfx_ass_path=gfx_path, robot_idx=robot_idx,
                                 wm_ass_path=wm_ass_path,
                                 wm_anchor_y=wm_anchor_y,
                                 plate_idx=plate_idx, plate_box=plate_box,
                                 cap_burn_offset=cap_burn_offset,
                                 picture_card_inputs=picture_card_inputs,
                                 motion_inputs=motion_inputs,
                                 loudness=master,
                                 program_edges=program_edges,
                                 fx_plan=fx_box[0], **extra)

    dialogue_gain, ambient_bed = None, False
    if master == "social" and not discard_audio:
        reading = _dialogue_reading(
            _graph, extra_inputs, workdir, tl.out_duration, preview,
            cancelled_cb=cancelled_cb)
        dialogue_gain = reading["knots"]
        ambient_bed = reading["content"] is False
        _note_ambient(edl, out_path, ambient_bed and not music_inputs
                      and not vo_inputs)
    graph = _graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed)

    if audio_only:
        graph = _prune_graph_to_audio(graph)
        expected_out_s = (program_render_s(tl, fps)
                          + music_tail_ext(edl, tl.out_duration) + outro_s)
        def _audio_cmd(g):
            return ["ffmpeg", "-y", *extra_inputs,
                    *_graph_args(g, workdir), "-map", "[aout]",
                    "-c:a", "aac", "-b:a", "128k" if preview else "192k",
                    "-t", f"{expected_out_s:.3f}", "-movflags", "+faststart",
                    "-progress", "pipe:1", "-nostats", out_path]
        _fx_run(_audio_cmd(graph), fx_box,
                lambda: _audio_cmd(_prune_graph_to_audio(
                    _graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed))),
                cancelled_cb,
                timeout=_render_ffmpeg_timeout(preview, expected_out_s),
                progress_cb=progress_cb, expected_out_s=expected_out_s)
        return media.probe_audio_duration(out_path)

    if _source_stage:
        # Lossless, delivery-sized staging prevents remote A/V skew from
        # queueing multiple 4K decoders behind the concat filter.
        encode = ["-c:v", "ffv1", "-level", "3", "-threads:v", "2",
                  "-c:a", "pcm_s16le"]
    elif _base_stage:
        # Lossless audio keeps clip boundaries sample-continuous. The final pass alone
        # applies the authored score, loudness normalization and delivery codec.
        encode = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
                  "-threads:v", "2", "-c:a", "pcm_s16le"]
    elif preview:
        encode = [*preview_video_encode(), "-c:a", "aac", "-b:a", "128k"]
    else:
        encode = [*final_video_encode(W, H, fps, export_video_kbps(
                      edl, program_render_s(tl, fps)
                      + music_tail_ext(edl, tl.out_duration) + outro_s)),
                  "-c:a", "aac", "-b:a", "192k"]

    expected_out_s = (program_render_s(tl, fps)
                      + music_tail_ext(edl, tl.out_duration) + outro_s)
    # A window another follows holds its whole frames and no more.
    window_frames = (round(tl.out_duration * fps)
                     if join_window and not program_edges[1] else None)
    keyframes = []
    if _batch_window is not None:
        start, span = _batch_window
        start = math.ceil((start - 1e-8) * fps) / fps
        keyframes = ["-force_key_frames", f"{start:.6f},{start + span:.6f}"]
    def _video_cmd(g):
        out, shared = "[vout]", []
        if join_window:
            g, out, shared = _window_format(g, window_frames,
                                            join_window == "unlike")
        return ["ffmpeg", "-y",
                *(["-filter_complex_threads", "2"] if _base_stage else []),
                *_stable_video_inputs(extra_inputs, decoder_threads=(
                    4 if _source_stage else 1 if _base_stage else None)),
                *_graph_args(g, workdir), "-map", out, "-map", "[aout]",
                *encode, *shared, *keyframes, *_output_clock(fps),
                "-t", f"{expected_out_s:.6f}",
                *([] if _base_stage else ["-movflags", "+faststart"]),
                "-progress", "pipe:1", "-nostats", out_path]
    _fx_run(_video_cmd(graph), fx_box,
            lambda: _video_cmd(_graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed)),
            cancelled_cb,
            timeout=_render_ffmpeg_timeout(preview, expected_out_s),
            progress_cb=progress_cb, expected_out_s=expected_out_s)
    if mark_img and not preview and not _base_stage and _batch_window is None:
        adaptive_ink_pass(out_path, workdir, W, H, fps, tl.out_duration, wm_anchor_y)
    return media.duration_of(out_path)


def _bounded_canvas_program(edl, workdir, preview, asset_locals,
                            cancelled_cb, progress_cb):
    """Materialize a large clip assembly without parallel remote decoders.

    Neighbor clips give transitions their original context. Global effects and
    sound layers are applied once by the caller on the full program clock.
    """
    duration = sum(float(item["duration_s"]) for item in edl["inserts"])
    canvas = edl["canvas"]
    fps = float(canvas["fps"])
    if preview:
        _w, _h, fps = preview_geometry(canvas["width"], canvas["height"], fps)
    stage_dir = os.path.join(workdir, "canvas_base_" + uuid.uuid4().hex[:12])
    os.makedirs(stage_dir)
    pieces, durations = [], []
    normalized = {}
    for i, batch in enumerate(render_plan.canvas_batches(edl)):
        if cancelled_cb and cancelled_cb():
            raise dbx.JobLeaseLost("Canvas assembly execution lease ended")
        part_dir = os.path.join(stage_dir, str(i))
        os.makedirs(part_dir)
        context_path = os.path.join(part_dir, "context.nut")
        path = os.path.join(part_dir, "base.nut")
        span = batch["end"] - batch["start"]
        def progress(frac, start=batch["start"], length=span):
            if progress_cb:
                progress_cb((start + frac * length) / duration)
        batch_edl = batch["edl"]
        indexes = range(batch["input_first"], batch["input_last"])
        missing = [j for j in indexes if j not in normalized]
        for n, j in enumerate(missing):
            if cancelled_cb and cancelled_cb():
                raise dbx.JobLeaseLost("Canvas source preparation lease ended")
            clip_dir = os.path.join(stage_dir, f"clip_{j}")
            os.makedirs(clip_dir)
            clip_path = os.path.join(clip_dir, "normalized.nut")
            clip = json.loads(json.dumps(edl["inserts"][j]))
            clip["at_output_s"] = 0.0
            source_edl = {"keep": [], "canvas": canvas, "inserts": [clip]}
            _render_canvas_edl(
                source_edl, clip_path, clip_dir, preview,
                lambda f, n=n: progress(.85 * (n + f) / len(missing)),
                cancelled_cb=cancelled_cb, asset_locals=asset_locals,
                suppress_outro=True, render_fragment=True, _base_stage=True,
                _source_stage=True)
            normalized[j] = clip_path
        local_inputs = {}
        for item, j in zip(batch_edl["inserts"], indexes):
            key = f"normalized-canvas-clip-{j}.nut"
            local_inputs[key] = normalized[j]
            # The source pass already applied every per-clip transform.
            item.clear()
            item.update(id=f"ins_normalized_{j}", asset_key=key, kind="video",
                        at_output_s=0.0, source_start_s=0.0,
                        duration_s=edl["inserts"][j]["duration_s"])
        _render_canvas_edl(
            batch_edl, context_path, part_dir, preview,
            lambda f: progress(.85 + .15 * f),
            cancelled_cb=cancelled_cb, asset_locals=local_inputs,
            suppress_outro=True, render_fragment=True, _base_stage=True,
            _batch_window=(batch["trim_start"], span))
        # Finish the bounded graph before trimming. Terminating a concat graph
        # at a speed-adjusted audio boundary can leave atempo spinning on EOF.
        # Decode the bounded LOCAL batch when extracting its owned interval.
        # Stream-copy seeks can snap behind the forced keyframe at fractional
        # phone frame rates (21.43 fps repeated the 6.6s context clip). Trim on
        # decoded timestamps and reset the output clock instead.
        # PCM retains sample-accurate audio at the seam, without AAC priming.
        video_start = math.ceil((batch["trim_start"] - 1e-8) * fps) / fps
        media.run(["ffmpeg", "-y", "-v", "error", "-i", context_path,
                   "-t", f"{span:.6f}", "-map", "0:v:0", "-map", "0:a:0",
                   "-vf", f"trim=start={video_start:.6f}:duration={span:.6f},setpts=PTS-STARTPTS",
                   "-af", f"atrim=start={batch['trim_start']:.6f}:duration={span:.6f},asetpts=N/SR/TB,apad=whole_dur={span:.6f},atrim=duration={span:.6f}",
                   "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
                   "-threads:v", "2", *_output_clock(fps),
                   "-c:a", "pcm_s16le", path],
                  timeout=180, cancelled_cb=cancelled_cb)
        actual = media.duration_of(path)
        if abs(actual - span) > max(0.15, 2.0 / float(edl["canvas"]["fps"])):
            raise RenderVerificationError(
                f"Canvas batch {i} produced {actual:.3f}s, expected {span:.3f}s")
        pieces.append(path)
        durations.append(span)
        os.remove(context_path)
        # Retain only the two clips that can be reused as next-batch context.
        for j in list(normalized):
            if j < batch["owned_last"] - 1:
                os.remove(normalized.pop(j))
    program = os.path.join(stage_dir, "program.nut")
    listing = os.path.join(stage_dir, "concat.txt")
    with open(listing, "w", encoding="utf-8") as handle:
        for path, span in zip(pieces, durations):
            handle.write(f"file '{path}'\nduration {span:.6f}\n")
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
               "-i", listing, "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
               program], timeout=180, cancelled_cb=cancelled_cb)
    # Joining succeeds before any owned intermediate is removed.
    for path in pieces:
        os.remove(path)
    for path in normalized.values():
        os.remove(path)
    key = "internal-canvas-program-" + uuid.uuid4().hex + ".nut"
    composed = json.loads(json.dumps(edl))
    composed["inserts"] = [{"id": "ins_base", "asset_key": key, "kind": "video",
                            "at_output_s": 0.0, "source_start_s": 0.0,
                            "duration_s": duration}]
    composed["effects"] = {**(composed.get("effects") or {}), "transition": None}
    print(f"[render] assembled {len(edl['inserts'])} clips in {len(pieces)} "
          "bounded batches; composing from one local program", flush=True)
    return composed, {**(asset_locals or {}), key: program}


# Renders whose program was left unmastered because its bed is only room
# tone (EDIT-CORE A2): the post-encode loudness guard must not lift them to
# -14 LUFS either. Keyed by output path and by EDL signature (a stitched
# preview's loudness guard runs on another file than the measured track).
_AMBIENT_RENDERS = {}
_AMBIENT_LOCK = threading.Lock()


def _ambient_keys(edl, out_path):
    keys = []
    if out_path:
        keys.append("path:" + os.path.abspath(str(out_path)))
    try:
        from schemas import edl_signature
        keys.append("edl:" + str(edl_signature(edl)))
    except Exception:  # noqa: BLE001 — the path key still serves
        pass
    return keys


def _note_ambient(edl, out_path, ambient):
    with _AMBIENT_LOCK:
        for k in _ambient_keys(edl, out_path):
            if ambient:
                _AMBIENT_RENDERS[k] = True
            else:
                _AMBIENT_RENDERS.pop(k, None)
        while len(_AMBIENT_RENDERS) > 512:
            _AMBIENT_RENDERS.pop(next(iter(_AMBIENT_RENDERS)))


def ambient_program(edl, out_path):
    """Was this render's program left at its natural level because its sound
    is only room tone (no speech, music or voiceover)?"""
    with _AMBIENT_LOCK:
        return any(_AMBIENT_RENDERS.get(k)
                   for k in _ambient_keys(edl, out_path))


def _dialogue_gain(build, input_args, workdir, expected_s, preview,
                   cancelled_cb=None):
    """The leveling knots alone (see _dialogue_reading)."""
    return _dialogue_reading(build, input_args, workdir, expected_s, preview,
                             cancelled_cb=cancelled_cb)["knots"]


def _dialogue_reading(build, input_args, workdir, expected_s, preview,
                      cancelled_cb=None, speech=None, cue_source=None):
    """Measure the program's dialogue bed: {"knots", "content"}. knots are
    the dialogue_level knots that level it, or None — nothing to level
    (silence, too little speech, only room tone), or the measurement failed,
    in which case the master still runs, just without leveling. content is
    False when the bed holds no speech or music (dialogue_level.read_bed),
    None when it could not be measured.

    `build(**kw)` builds this render's own filtergraph. The probe is that
    graph with the source volume automation left out (dialogue_probe),
    pruned to the concatenated program audio [ac] — the exact bed the
    leveler will act on, inserts, speed and stems included — measured with
    ebur128 into a small metadata file. Audio-only, so no frame is decoded.
    """
    try:
        graph = _prune_graph_to_audio(build(dialogue_probe=True), target="ac")
    except media.MediaError as e:
        print(f"[render] dialogue leveling skipped (probe graph: "
              f"{str(e)[:160]})", flush=True)
        return {"knots": None, "content": None}
    path = os.path.join(workdir, f"dialogue-{uuid.uuid4().hex[:12]}.txt")
    tap = "ac"
    if cue_source:
        graph += ";[ac]asplit[aclevels][acmeter]"
        tap = "aclevels"
    graph += f";[{tap}]{dialogue_level.probe_chain(path)}[adlg]"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", *input_args,
           *_graph_args(graph, workdir), "-map", "[adlg]", "-f", "null", "-"]
    if cue_source:
        cmd.extend(["-map", "[acmeter]", "-ac", "1", "-ar", "12000", "-f", "f32le", cue_source])
    try:
        _render_media_run(cmd, timeout=_render_ffmpeg_timeout(preview,
                                                              expected_s),
                          cancelled_cb=cancelled_cb)
        with open(path, encoding="utf-8", errors="replace") as fh:
            blocks = dialogue_level.parse_probe(fh.read())
    except (media.MediaError, OSError) as e:
        if cancelled_cb and cancelled_cb():
            raise
        print(f"[render] dialogue leveling skipped (measurement: "
              f"{str(e)[:160]})", flush=True)
        return {"knots": None, "content": None}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    bed = dialogue_level.read_bed(blocks, speech=speech)
    if not bed["content"]:
        print(f"[render] the bed is room tone only (level {bed['level']} "
              f"LUFS, floor {bed['floor']}, top {bed['top']}): not leveled "
              "or lifted by the master", flush=True)
    return {"knots": dialogue_level.gain_knots(blocks, speech=speech),
            "content": bool(bed["content"])}


def _prune_graph_to_audio(graph, target="aout"):
    """The filter_complex with every chain the audio output does not need
    removed — the whole video pipeline drops away, and with it its cost.

    The audio chains and the video chains of our graphs never share a filter
    node (they share INPUT FILES only), so backward reachability from the
    audio output label yields a self-contained audio graph whose semantics
    are byte-identical to the full render's audio — which is the entire
    point: render_edl(audio_only=True) must produce EXACTLY the track the
    full render would have muxed (round 97, timeline-stitched previews).

    The one node our graphs genuinely share across domains is the segment
    `concat=v=1:a=1`, which eats interleaved [v][a] pairs and produces both
    a video and an audio output from one filter. When only its audio side
    is needed, the node is REWRITTEN to `v=0` with just its audio inputs and
    outputs — and the whole video decode/trim tree above it prunes away on
    the second reachability pass, so the audio render never decodes a frame.

    Raises when the pruned graph would still leave a dangling output — an
    unexpected cross-domain filter — and the caller's fallback is the full
    render: pruning failures cost speed, never correctness."""

    def _parse(g):
        out = []
        for chain in _graph_chains(g):
            s = chain.strip()
            if not s:
                continue
            ins = []
            while True:
                m = re.match(r"^\[([^\]]+)\]", s)
                if not m:
                    break
                ins.append(m.group(1))
                s = s[m.end():]
            outs = []
            while True:
                m = re.search(r"\[([^\]]+)\]$", s)
                if not m:
                    break
                outs.append(m.group(1))
                s = s[:m.start()].rstrip()
            out.append((chain.strip(), ins, list(reversed(outs)), s))
        return out

    def _reach(parsed):
        need = {target}
        keep = [False] * len(parsed)
        changed = True
        while changed:
            changed = False
            for i, (_c, ins, outs, _f) in enumerate(parsed):
                if not keep[i] and any(o in need for o in outs):
                    keep[i] = True
                    need.update(ins)
                    changed = True
        return keep, need

    parsed = _parse(graph)
    # A card concat can retain a program concat's video on the first reach
    # pass. Remove coupled outputs to a fixed point before checking sinks.
    for _ in range(len(parsed) + 1):
        keep, need = _reach(parsed)
        rewritten = []
        for i, (chain, ins, outs, body) in enumerate(parsed):
            if not keep[i]:
                rewritten.append(chain)                 # dropped on second pass
                continue
            # A concat may lead a chain (a junction side, a woven block).
            m = re.match(r"^concat(?:=([^\s,]*))?(?:,.*)?$", body)
            if m:
                args = dict(kv.split("=", 1) for kv in (m.group(1) or "").split(
                    ":") if "=" in kv)
                n = int(args.get("n", 2))
                nv = int(args.get("v", 1))
                na = int(args.get("a", 0))
                v_outs, a_outs = outs[:nv], outs[nv:nv + na]
                if na > 0 and nv > 0 and not any(o in need for o in v_outs):
                    a_ins = []
                    for seg in range(n):
                        base = seg * (nv + na)
                        a_ins += ins[base + nv:base + nv + na]
                    rewritten.append(
                        "".join(f"[{x}]" for x in a_ins)
                        + f"concat=n={n}:v=0:a={na}"
                        + "".join(f"[{x}]" for x in a_outs))
                    continue
            rewritten.append(chain)
        revised = _parse(";".join(rewritten))
        if revised == parsed:
            break
        parsed = revised
    keep, need = _reach(parsed)
    kept = [p for i, p in enumerate(parsed) if keep[i]]
    if not kept:
        raise media.MediaError(f"prune found no [{target}]")
    consumed = set()
    for _c, ins, _outs, _f in kept:
        consumed.update(ins)
    for _c, _ins, outs, _f in kept:
        for o in outs:
            if o != target and o not in consumed:
                raise media.MediaError(
                    f"audio-only prune left [{o}] dangling")
    return ";".join(_grouped_sound_taps(kept))


# A sound split with more taps than this is read in groups of it.
SOUND_TAPS_PER_SPLIT = 16


def _grouped_sound_taps(chains):
    """The chains of a sound graph, with a wide asplit made a two-level one.

    Every kept piece reads its own atrim of the whole source's sound, so an
    asplit over 338 pieces handed each of 95 minutes of audio frames to 338
    filters, 337 of which dropped it: the loudness pass and the mix of p6906
    took 241 s and 359 s (#2494). Neighbouring pieces now share a tap cut to
    the source they read, a second wider at either end. Timestamps are left
    alone, so each piece's own atrim takes the very same samples.

    chains: [(chain, inputs, outputs, body)]."""
    reads = {}
    for _chain, ins, _outs, body in chains:
        m = re.match(r"^atrim=start=([\d.]+):end=([\d.]+)(?:,|$)", body)
        if len(ins) == 1 and m:
            reads[ins[0]] = (float(m.group(1)), float(m.group(2)))
    out = []
    for chain, ins, outs, body in chains:
        taps = [o for o in outs if o in reads]
        if (not re.fullmatch(r"asplit=\d+", body) or len(ins) != 1
                or len(taps) <= SOUND_TAPS_PER_SPLIT):
            out.append(chain)
            continue
        groups = [taps[i:i + SOUND_TAPS_PER_SPLIT]
                  for i in range(0, len(taps), SOUND_TAPS_PER_SPLIT)]
        names = [f"{ins[0].replace(':', '_')}_grp{i}"
                 for i in range(len(groups))]
        direct = [o for o in outs if o not in reads]
        out.append(f"[{ins[0]}]asplit={len(names) + len(direct)}"
                   + "".join(f"[{o}]" for o in names + direct))
        for name, group in zip(names, groups):
            a = max(0.0, min(reads[o][0] for o in group) - 1.0)
            b = max(reads[o][1] for o in group) + 1.0
            out.append(f"[{name}]atrim=start={a:.6f}:end={b:.6f},"
                       f"asplit={len(group)}"
                       + "".join(f"[{o}]" for o in group))
    return out


def _graph_chains(graph):
    """The chains of a filter_complex. A filter argument may hold ';'
    inside quotes (lutrgb's grade expressions): only a top-level ';' ends a
    chain."""
    parts, cur, quoted = [], [], False
    for ch in graph:
        if ch == "'":
            quoted = not quoted
        if ch == ";" and not quoted:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _chain_labels(chain):
    """(input labels, output labels, filter body) of one chain."""
    s = chain.strip()
    ins, outs = [], []
    while True:
        m = re.match(r"^\[([^\]]+)\]", s)
        if not m:
            break
        ins.append(m.group(1))
        s = s[m.end():]
    while True:
        m = re.search(r"\[([^\]]+)\]$", s)
        if not m:
            break
        outs.append(m.group(1))
        s = s[:m.start()].rstrip()
    return ins, list(reversed(outs)), s


def _prune_graph_to_video(graph, fps, target="vout"):
    """The picture side of a render's graph, for a picture pass that runs
    beside the sound pass (_split_av_render).

    The programme concat interleaves each keep's picture and sound and
    starts every keep at the later of the two ends, so the sound's sample
    rounding places the picture's frames: dropping the sound side moved
    frames by a tick and lost 2-4 of them at the cfr output. Feeding the
    concat each keep's sound side as generated silence of the keep's own
    length (its frame count at ``fps``, in samples at the sound's rate)
    keeps that clock exactly (3,505 of 3,505 frames and timestamps equal on
    the replayed graph of ticket #419) without decoding, splitting and
    crossfading the sound, which made the combined render 2.6x slower.

    Everything else the picture does not need is removed. Raises
    media.MediaError when a keep's length or its sound's format cannot be
    read: the caller then renders the combined graph, as before."""
    chains = [c.strip() for c in _graph_chains(graph) if c.strip()]
    parsed = [(c, *_chain_labels(c)) for c in chains]
    producer = {}
    for c, ins, outs, body in parsed:
        for o in outs:
            producer[o] = body
    fps = float(fps or 0)
    if fps <= 0:
        raise media.MediaError("video-only prune needs the frame rate")
    rewritten, sinks, n_sil = [], [], 0
    for c, ins, outs, body in parsed:
        m = re.match(r"^concat=([^\s,]*)$", body)
        args = dict(kv.split("=", 1) for kv in (m.group(1) if m else "").split(
            ":") if "=" in kv)
        nv, na = int(args.get("v", 1)), int(args.get("a", 0))
        if not m or nv != 1 or na != 1:
            rewritten.append(c)
            continue
        n = int(args.get("n", 2))
        if len(ins) != 2 * n or len(outs) != 2:
            raise media.MediaError(f"video-only prune: concat inputs {len(ins)}")
        new_ins = []
        for seg in range(n):
            v, a = ins[2 * seg], ins[2 * seg + 1]
            fm = re.search(r"trim=start_frame=(\d+):end_frame=(\d+)",
                           producer.get(v, ""))
            abody = producer.get(a, "")
            rm = re.findall(r"aresample=(\d+)", abody)
            lm = re.findall(r"channel_layouts=(\w+)", abody)
            if not fm or not rm or not lm:
                raise media.MediaError(
                    f"video-only prune: keep [{v}][{a}] length unread")
            frames = int(fm.group(2)) - int(fm.group(1))
            rate, layout = int(rm[-1]), lm[-1]
            label = f"vsil{n_sil}"
            n_sil += 1
            rewritten.append(
                f"anullsrc=r={rate}:cl={layout},"
                f"atrim=end_sample={round(frames / fps * rate)},"
                f"aformat=sample_fmts=fltp:channel_layouts={layout}[{label}]")
            new_ins += [v, label]
        rewritten.append("".join(f"[{x}]" for x in new_ins) + body
                         + "".join(f"[{x}]" for x in outs))
        sinks.append(outs[1])
    parsed = [(c, *_chain_labels(c)) for c in rewritten]
    need = {target} | set(sinks)
    keep = [False] * len(parsed)
    changed = True
    while changed:
        changed = False
        for i, (_c, ins, outs, _b) in enumerate(parsed):
            if not keep[i] and any(o in need for o in outs):
                keep[i] = True
                need.update(ins)
                changed = True
    kept = [p for i, p in enumerate(parsed) if keep[i]]
    if not any(target in outs for _c, _i, outs, _b in kept):
        raise media.MediaError(f"video-only prune found no [{target}]")
    consumed = {x for _c, ins, _o, _b in kept for x in ins}
    for _c, _i, outs, _b in kept:
        for o in outs:
            if o != target and o not in consumed and o not in sinks:
                raise media.MediaError(f"video-only prune left [{o}] dangling")
    return ";".join([c for c, _i, _o, _b in kept]
                    + [f"[{o}]anullsink" for o in sinks])


def _resolve_asset_local(key, asset_locals, fallback):
    """Return a known byte-identical local path before fetching ``key``."""
    aliased = (asset_locals or {}).get(key)
    if aliased and os.path.exists(aliased):
        return aliased
    return fallback(key)


def _overlay_input(item, local, fps, *, copy_timestamps=False):
    """Input options and graph item for one overlay: a still loops for its
    window; a video is a BOUNDED read of its window, like an insert.

    A plain ``-i`` made ffmpeg decode an overlay from the file's first frame
    to its source_start_s before the overlay could emit anything, holding the
    whole graph meanwhile: GTC Berlin preview 106663 (24 Oct 2026) overlaid
    27 minutes into the project's own 92-minute original, spent 248 s
    encoding and came back 24.73 s long for a 37.69 s edit (on Cloudflare
    both files are streamed, and the starved main read ended early)."""
    if item["kind"] == "image" or str(local).endswith(IMAGE_EXTS):
        return (["-loop", "1", "-t", f"{item['duration_s']:.3f}",
                 "-r", f"{fps:.3f}", "-i", local], item)
    # the screen-takeover supply pad and the PIP clone tail read past the
    # window; insert_input's one-second tail covers both
    return render_plan.insert_input(item, local, fps,
                                    copy_timestamps=copy_timestamps)


_NOISE_CLEAN_LOCK = threading.Lock()


def _noise_clean_local(nc, audio_path, index, workdir, fetch, applies_to):
    """A local file of ``audio_path``'s sound with its noise cleaned, or None
    (the render then plays the original sound and says so in its log).
    The tool's stored track serves when it was made for the same target;
    otherwise the track is computed from ``audio_path`` itself and kept in
    the box's source cache, so any writer of the node (the editing model,
    an MCP batch, the Studio) gets the cleaned sound."""
    import noise_clean
    try:
        strength = float(nc.get("strength") if nc.get("strength") is not None
                         else 0.8)
    except (TypeError, ValueError):
        strength = 0.8
    key = nc.get("audio_key")
    if key and (nc.get("applies_to") or "source") == applies_to:
        try:
            return fetch(key, "noiseclean", 0)
        except Exception as exc:  # noqa: BLE001 - computed below instead
            print(f"[render] stored noise-clean track unavailable "
                  f"({str(exc)[:120]}): cleaning from the source", flush=True)
    try:
        st = os.stat(audio_path)
        tag = hashlib.sha1(
            f"{os.path.abspath(audio_path)}|{st.st_size}|{int(st.st_mtime)}|"
            f"{strength:.2f}|v{noise_clean.NOISE_CLEAN_VERSION}".encode()
        ).hexdigest()[:24]
        cache_dir = os.path.join(config.TMP_DIR, "srccache")
        os.makedirs(cache_dir, exist_ok=True)
        out = os.path.join(cache_dir, f"noiseclean_{tag}.m4a")
        with _NOISE_CLEAN_LOCK:
            if not (os.path.isfile(out) and os.path.getsize(out) > 0):
                spans = [[float(w["t0"]), float(w["t1"])]
                         for w in (index or {}).get("words") or []
                         if applies_to == "source"]
                tmp = out + f".{uuid.uuid4().hex[:6]}.m4a"
                rep = noise_clean.clean(audio_path, tmp, spans, strength)
                os.replace(tmp, out)
                print(f"[render] background noise cleaned ({applies_to}): "
                      f"floor {rep['floor_db']} dBFS lowered "
                      f"{rep['reduction_db']} dB", flush=True)
        return out
    except Exception as exc:  # noqa: BLE001 - the original sound still plays
        print(f"[render] noise clean failed ({type(exc).__name__}: "
              f"{str(exc)[:160]}): the original sound plays", flush=True)
        return None


def _sound_only_overlays_to_music(edl, fetch):
    """A video overlay whose file has no picture plays as sound.

    A sound-only .mp4 (p6336, 27 Nov 2026: a lofi music mix) dropped on the
    overlay track bound [idx:v] to nothing and every preview and export
    failed with "Error binding filtergraph inputs/outputs". What the person
    placed is a sound, so it is heard exactly where it sits: a music cue on
    the overlay's own window (start, length, source offset), at the music
    lane's default level and ducking. A file with neither picture nor sound
    contributes nothing. Returns (edl, notes); the EDL is a copy and is only
    rebuilt when something moved."""
    overlays = edl.get("overlays") or []
    kept, cues, notes = [], [], []
    for item in overlays:
        key = item.get("asset_key")
        if item.get("kind") != "video" or not key or item.get("screen"):
            kept.append(item)
            continue
        try:
            local = fetch(key)
        except Exception:  # noqa: BLE001 - the normal staging reports it
            kept.append(item)
            continue
        if media.has_video_stream(local):
            kept.append(item)
            continue
        start = max(0.0, float(item.get("start") or 0.0))
        dur = max(0.0, float(item.get("duration_s") or 0.0))
        if dur > 0.0 and media.has_audio_stream(local):
            cue = {"id": f"{item.get('id') or 'ov'}_sound",
                   "storage_key": key, "start": round(start, 3),
                   "end": round(start + dur, 3),
                   "offset_s": max(0.0, float(item.get("source_start_s")
                                              or 0.0))}
            cues.append(cue)
            notes.append(f"overlay {item.get('id')} has sound but no picture: "
                         "played as sound on its window")
        else:
            notes.append(f"overlay {item.get('id')} has no picture or sound: "
                         "nothing to show")
    if not notes:
        return edl, notes
    out = dict(edl)
    out["overlays"] = kept
    out["music"] = list(edl.get("music") or []) + cues
    for n in notes:
        print(f"[render] {n}", flush=True)
    return out, notes


# A preview decodes every video insert at the size it will be SHOWN, not at
# the size it was shot (P0 #419, 7 Dec 2026). p6604: 74 inserts from 107 4K
# b-roll clips (H.264 30 fps and HEVC 60 fps, up to 3.7 GB), 570 s of a 582 s
# programme. Each 854x480 draft opened ~159 inputs in one graph and decoded
# every one of those 4K windows inside it: 1,000-3,057 s per preview on a
# 4-vCPU slot, 9.4 GB peak, kernel OOM kills. Each large window is now read
# once, on its own, into a small local file at the preview's size (two at a
# time), and the graph reads that. Finals keep the originals. The window
# files are cached on the slot, so the next preview of the same cut reads
# them again without decoding a 4K frame.
PREVIEW_WINDOW_MIN_FACTOR = 0.7       # scale below this: worth a pre-pass
PREVIEW_WINDOW_MARGIN_S = 1.0
PREVIEW_WINDOW_WORKERS = 2
PREVIEW_WINDOW_CACHE_BYTES = 3 * 1024 ** 3
_PREVIEW_WINDOW_LOCK = threading.Lock()
# A clip whose windows cover this share of it is cheaper to decode once into
# its 540p proxy (kept in storage for every later preview, on any slot) than
# window by window on every preview (P0 #419, p6872, 19 Dec 2026).
CLIP_PROXY_MIN_SHARE = 0.4


def _preview_window_dims(item, info, W, H):
    """(width, height) the window is pre-scaled to, or None to read it as is.
    ``info`` is media.probe's: width and height are already as displayed.

    The insert is cover-fitted to the canvas and may show only a crop of the
    clip; the target keeps enough pixels for the cropped region at canvas
    size, with headroom for a camera move."""
    try:
        sw, sh = int(info.get("width") or 0), int(info.get("height") or 0)
    except (TypeError, ValueError):
        return None
    if sw <= 0 or sh <= 0 or W <= 0 or H <= 0:
        return None
    if abs(float(info.get("sar") or 1.0) - 1.0) > 0.01:
        return None                      # anamorphic: keep the original read
    crop = item.get("crop")
    cw = ch = 1.0
    if crop and len(crop) == 4:
        try:
            cw = max(0.05, min(1.0, float(crop[2]) - float(crop[0])))
            ch = max(0.05, min(1.0, float(crop[3]) - float(crop[1])))
        except (TypeError, ValueError):
            cw = ch = 1.0
    factor = max(W / (sw * cw), H / (sh * ch)) * 1.5
    if factor >= PREVIEW_WINDOW_MIN_FACTOR:
        return None
    return (max(2, int(sw * factor) // 2 * 2), max(2, int(sh * factor) // 2 * 2))


def _preview_window_cache_dir():
    path = os.path.join(config.TMP_DIR, "srccache", "preview_windows")
    os.makedirs(path, exist_ok=True)
    return path


def _trim_preview_window_cache(cache_dir, keep):
    try:
        files = [os.path.join(cache_dir, f) for f in os.listdir(cache_dir)
                 if f.endswith((".mkv", ".mp4")) and ".part." not in f]
        files.sort(key=lambda f: os.stat(f).st_mtime, reverse=True)
        total = 0
        for f in files:
            total += os.stat(f).st_size
            if total > PREVIEW_WINDOW_CACHE_BYTES and f not in keep:
                os.remove(f)
    except OSError:
        pass


def _proxy_serves(item, pinfo, W, H):
    """True when a 540p proxy holds every pixel the insert shows at the
    preview's size (its crop included), so reading it loses nothing."""
    try:
        pw, ph = int(pinfo.get("width") or 0), int(pinfo.get("height") or 0)
    except (TypeError, ValueError):
        return False
    if pw <= 0 or ph <= 0:
        return False
    crop = item.get("crop")
    cw = ch = 1.0
    if crop and len(crop) == 4:
        try:
            cw = max(0.05, min(1.0, float(crop[2]) - float(crop[0])))
            ch = max(0.05, min(1.0, float(crop[3]) - float(crop[1])))
        except (TypeError, ValueError):
            cw = ch = 1.0
    return max(W / (pw * cw), H / (ph * ch)) <= 1.05


def _clip_preview_proxy(key, local, info, need_s, fetch_proxy, cache_dir,
                        cancelled_cb=None):
    """Local 540p proxy of a large clip, or None.

    The clip's index keeps one in storage (media.preview_proxy_key). A clip
    indexed before that, or analysed from a cached index, has none: when the
    preview's windows cover most of the clip, decoding it once into the
    proxy costs about what its windows cost, and every later preview of any
    cut, on any slot, reads 540p instead of 4K. Otherwise None: the windows
    are pre-scaled as before."""
    pkey = media.preview_proxy_key(key)
    if not pkey:
        return None
    try:
        if storage.exists(pkey):
            return fetch_proxy(pkey)
    except Exception as exc:  # noqa: BLE001 - build or pre-scale instead
        if isinstance(exc, dbx.JobLeaseLost):
            raise
        print(f"[render] clip proxy {pkey} not read ({str(exc)[:120]})",
              flush=True)
    dur = float(info.get("duration") or 0.0)
    if dur <= 0 or need_s < CLIP_PROXY_MIN_SHARE * dur or info.get("limit_s"):
        return None
    out = os.path.join(cache_dir, pkey.rsplit("/", 1)[-1])
    if os.path.exists(out):
        os.utime(out, None)
        return out
    tmp = out + f".{uuid.uuid4().hex[:8]}.part.mp4"
    t0 = time.monotonic()
    try:
        media.make_proxy(local, tmp, info.get("fps") or 30.0,
                         bool(info.get("vfr")), bool(info.get("has_audio")),
                         duration=dur, cancelled_cb=cancelled_cb)
        os.replace(tmp, out)
    except Exception as exc:  # noqa: BLE001 - windows pre-scaled instead
        if os.path.exists(tmp):
            os.remove(tmp)
        if cancelled_cb and cancelled_cb():
            raise dbx.JobLeaseLost(
                "job was cancelled or handed to another worker")
        print(f"[render] clip proxy of {key} not made ({str(exc)[:160]}); "
              "pre-scaling its windows", flush=True)
        return None
    try:
        storage.upload_file(out, pkey, "video/mp4")
    except Exception as exc:  # noqa: BLE001 - this render still reads it
        print(f"[render] clip proxy {pkey} not stored ({str(exc)[:120]})",
              flush=True)
    print(f"[render] clip proxy of {key}: {dur:.0f}s decoded once in "
          f"{time.monotonic() - t0:.0f}s, stored for later previews",
          flush=True)
    return out


def _prescale_preview_inserts(inserts, fetch, W, H, cancelled_cb=None):
    """{insert index: (local window file, item re-timed onto it)} for every
    large video insert of a preview. A clip with a 540p proxy is read from
    it (the item keeps its clock); the rest are pre-scaled window by window.
    An insert neither can serve keeps its original read: the preview is
    still made, only slower."""
    from concurrent.futures import ThreadPoolExecutor
    plans = []
    for n, item in enumerate(inserts or []):
        if item.get("kind") != "video" or item.get("hold"):
            continue
        try:
            local = fetch(item["asset_key"], n)
            info = _render_probe(local)
        except Exception as exc:  # noqa: BLE001 - the normal read reports it
            print(f"[render] preview window {item.get('id')}: source not "
                  f"probed ({str(exc)[:120]}); read as is", flush=True)
            continue
        dims = _preview_window_dims(item, info, W, H)
        if not dims:
            continue
        start = max(0.0, float(item.get("source_start_s") or 0.0))
        rate = float(item.get("rate") or 1.0)
        begin = max(0.0, start - PREVIEW_WINDOW_MARGIN_S)
        span = (start - begin) + float(item["duration_s"]) * rate \
            + 2 * PREVIEW_WINDOW_MARGIN_S
        mute = bool(item.get("mute")) or not info.get("has_audio")
        tag = hashlib.sha1(
            f"{item['asset_key']}|{begin:.3f}|{span:.3f}|{dims[0]}x{dims[1]}|"
            f"{int(mute)}|v1".encode()).hexdigest()[:24]
        plans.append((n, item, local, begin, start, span, dims, mute, tag,
                      info))
    if not plans:
        return {}
    cache_dir = _preview_window_cache_dir()

    # Clips first: one proxy per large clip serves all its windows.
    need, first = {}, {}
    for plan in plans:
        n, item, local, begin, start, span = plan[:6]
        key = item["asset_key"]
        need[key] = need.get(key, 0.0) + span
        first.setdefault(key, (n, local, plan[9]))

    def clip_proxy(key):
        n, local, info = first[key]
        got = _clip_preview_proxy(
            key, local, info, need[key],
            lambda pk: fetch(pk, n), cache_dir, cancelled_cb)
        return key, got

    proxies = {}
    with ThreadPoolExecutor(max_workers=PREVIEW_WINDOW_WORKERS) as pool:
        for key, got in pool.map(clip_proxy, list(first)):
            if got:
                proxies[key] = (got, _render_probe(got))
    out = {}
    rest = []
    for plan in plans:
        n, item = plan[0], plan[1]
        held = proxies.get(item["asset_key"])
        if held and _proxy_serves(item, held[1], W, H):
            out[n] = (held[0], item)
        else:
            rest.append(plan)
    plans = rest
    from_proxy = len(out)

    def stop_if_cancelled():
        # The preview was replaced: the windows still to come are for nobody.
        if cancelled_cb and cancelled_cb():
            raise dbx.JobLeaseLost(
                "job was cancelled or handed to another worker")

    def build(plan):
        n, item, local, begin, start, span, (w, h), mute, tag = plan[:9]
        stop_if_cancelled()
        out = os.path.join(cache_dir, f"{tag}.mkv")
        if not os.path.exists(out):
            tmp = out + f".{uuid.uuid4().hex[:8]}.part.mkv"
            cmd = ["ffmpeg", "-y", "-v", "error", "-threads:v", "2",
                   "-ss", f"{begin:.3f}", "-t", f"{span:.3f}", "-i", local,
                   "-map", "0:v:0",
                   *([] if mute else ["-map", "0:a:0?"]),
                   "-vf", f"scale={w}:{h}:flags=bilinear,setsar=1",
                   "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                   "-threads:v", "2",
                   *(["-an"] if mute else ["-c:a", "pcm_s16le"]),
                   tmp]
            try:
                _render_media_run(cmd, timeout=max(120.0, span * 20),
                                   cancelled_cb=cancelled_cb)
                os.replace(tmp, out)
            except Exception as exc:  # noqa: BLE001 - original read instead
                if os.path.exists(tmp):
                    os.remove(tmp)
                if isinstance(exc, dbx.JobLeaseLost):
                    raise
                stop_if_cancelled()
                print(f"[render] preview window {item.get('id')} not "
                      f"pre-scaled ({str(exc)[:160]}); read as is", flush=True)
                return n, None
        else:
            os.utime(out, None)
        moved = dict(item)
        moved["source_start_s"] = round(start - begin, 3)
        if mute:
            moved["mute"] = True
        return n, (out, moved)

    with ThreadPoolExecutor(max_workers=PREVIEW_WINDOW_WORKERS) as pool:
        for n, got in pool.map(build, plans):
            if got:
                out[n] = got
    with _PREVIEW_WINDOW_LOCK:
        _trim_preview_window_cache(cache_dir, {p for p, _ in out.values()})
    if out:
        print(f"[render] preview: {len(out)} large insert window(s) read at "
              f"the preview's size instead of the source's "
              f"({from_proxy} from clip proxies)", flush=True)
    return out


def _render_asset_source(key, tag, idx, workdir, asset_locals=None):
    with _measure_render_detail("input_fetch_s"):
        return _render_asset_source_impl(key, tag, idx, workdir, asset_locals)


def _render_asset_source_impl(key, tag, idx, workdir, asset_locals=None):
    """Use resident bytes first, then range-read large inserted video.

    A cache miss must not download an entire multi-GB original just to read
    three seconds. Both timeline representations use this same policy.
    Images and audio retain their existing cached download path.
    """
    known = (asset_locals or {}).get(key)
    if known and (os.path.isfile(known) or str(known).startswith(("http://", "https://"))):
        return known
    resident = _resident_source(key)
    if resident:
        leased = _lease_cached_source(resident, workdir, key)
        if leased:
            os.utime(leased, None)
            return leased
    if (os.getenv("EXECUTOR_PROVIDER") in ("cloudflare", "box")
            and tag in ("insert", "overlay")
            and os.path.splitext(key)[1].lower() not in IMAGE_EXTS):
        size = storage.object_bytes(key)
        if size and execution_inputs.streams_asset(key, size):
            return storage.presign_get(key, expires=21600)
    cached = _job_cached_source(key, workdir)
    if cached:
        return cached
    return _fetch_into(workdir, key, f"{tag}_{idx}")


# Peak memory one extra cluster read holds per source megapixel (decoder
# reference frames + queued frames, 2 decoder threads). Measured with 4-thread
# finals on ffmpeg 8.0: 1080p +65 MB, 4K +216..237 MB per extra read.
_CLUSTER_MB_PER_MPIX = 30.0


def _cluster_input_cap(width, height):
    """How many bounded reads of the source a render may open: every read
    beyond the first costs memory in proportion to the frame size, so the
    count is held to KEEP_CLUSTER_MEM_MB of extra peak memory as well as to
    KEEP_CLUSTER_MAX_INPUTS (1080p: 8 reads, 4K: 3, 8K: none)."""
    mpix = max(0.1, float(width or 1920) * float(height or 1080) / 1e6)
    afford = 1 + int(max(0.0, config.KEEP_CLUSTER_MEM_MB)
                     // (_CLUSTER_MB_PER_MPIX * mpix))
    return max(1, min(int(config.KEEP_CLUSTER_MAX_INPUTS), afford))


def _has_junction_fx(edl):
    """True when the EDL holds a junction fx item (a dissolve, a wipe ...)
    whose handles read source frames past the kept spans."""
    return any(isinstance(it, dict) and it.get("stage") == "junction"
               for it in (edl.get("fx") or []))


def _keep_clusters(keep, gap_s, max_clusters):
    """Group keep spans (source seconds) into clusters separated by at least
    `gap_s` of unused source, as sorted (start, end) windows. Spans may be in
    any program order; a cluster is a source window, not a program range.
    Past `max_clusters` the closest clusters merge (each cluster is one more
    demuxer + decoder). gap_s <= 0 disables clustering (one window)."""
    spans = sorted((float(a), float(b)) for a, b in keep or []
                   if float(b) - float(a) > 0.01)
    if not spans:
        return []
    if gap_s <= 0:
        return [(spans[0][0], max(b for _a, b in spans))]
    clusters = [list(spans[0])]
    for a, b in spans[1:]:
        if a - clusters[-1][1] < gap_s:
            clusters[-1][1] = max(clusters[-1][1], b)
        else:
            clusters.append([a, b])
    while len(clusters) > max(1, int(max_clusters)):
        k = min(range(len(clusters) - 1),
                key=lambda i: clusters[i + 1][0] - clusters[i][1])
        clusters[k][1] = max(clusters[k][1], clusters[k + 1][1])
        del clusters[k + 1]
    return [(a, b) for a, b in clusters]


def _repair_legacy_insert_boundaries(edl_dict):
    """Snap only legacy off-boundary inserts so an old broken EDL can render.

    The backend used the last kept SOURCE timestamp when a trimmed project
    submitted a second tray.  Those versions are already in production and a
    schema fix cannot rewrite history.  Rendering that exact legacy signature
    at the edited end is what the corrected submit path would have done; every
    other validation rule remains strict in ``validate_edl`` below.
    """
    if is_canvas_program(edl_dict):
        return edl_dict
    bounds = keep_boundaries(edl_dict.get("keep") or [],
                             edl_dict.get("speed") or [])
    if not bounds:
        return edl_dict
    try:
        legacy_source_end = float((edl_dict.get("keep") or [])[-1][1])
    except (TypeError, ValueError, IndexError):
        return edl_dict
    edited_end = bounds[-1]
    repaired = None
    for n, item in enumerate(edl_dict.get("inserts") or []):
        try:
            at = float(item.get("at_output_s"))
        except (TypeError, ValueError, AttributeError):
            continue                      # normal validation names the defect
        if any(abs(boundary - at) <= 0.02 for boundary in bounds):
            continue
        # The old path always wrote keep[-1][1]. Do not disguise any other
        # invalid anchor as legacy data; normal validation must reject it.
        if abs(at - legacy_source_end) > 0.02:
            continue
        if repaired is None:
            repaired = dict(edl_dict)
            repaired["inserts"] = [dict(x)
                                   for x in edl_dict.get("inserts") or []]
        repaired["inserts"][n]["at_output_s"] = edited_end
        print(f"[render] recovered legacy insert {item.get('id', n)}: "
              f"{at:g}s -> boundary {edited_end:g}s", flush=True)
    return repaired or edl_dict


def _fx_run(cmd, fx_box, rebuild, cancelled_cb, **run_kw):
    """Run a render command; when it fails with fx items in the graph, run
    it once more WITHOUT them (every item reported ``omit`` with the cause):
    a creative device can degrade, it can never fail a render (ROADMAP A3).
    Cancellation, a lost lease and a timeout are not retried — the budget is
    spent. ``fx_box`` holds the plan the graph builder reads; ``rebuild()``
    returns the command for the graph rebuilt from it."""
    try:
        return _render_media_run(cmd, cancelled_cb=cancelled_cb, **run_kw)
    except media.MediaError as e:
        plan = fx_box[0]
        # a program matte (Wave 1, 1A) is fx plumbing too: an EDL whose only
        # device is a word behind the subject retries without it as well —
        # but only when the graph carried one (every render with an indexed
        # source holds a ProgramMatte; one nothing asked for emits nothing,
        # and its failure is the legacy graph's, raised as before)
        pm = getattr(plan, "pm", None)
        pm_on = pm is not None and bool(pm.active and pm.wants)
        comp_on = bool(getattr(plan, "has_composites", False)
                       and not getattr(plan, "no_composites", False))
        if plan is None or (plan.empty and not pm_on and not comp_on) \
                or (cancelled_cb and cancelled_cb()) \
                or "timed out" in str(e) or "cancelled" in str(e):
            raise
        print(f"[render] fx graph failed ({str(e).splitlines()[-1][:200] if str(e) else e!r})"
              " — re-rendering without fx", flush=True)
        fx_box[0] = fxgraph.without_fx(plan, e)
        if getattr(fx_box[0], "pm", None) is not None:
            fx_box[0].pm = None        # the behind items are drawn in front
        return _render_media_run(rebuild(), cancelled_cb=cancelled_cb,
                                 **run_kw)


def _fx_source(edl, index):
    """The sidecar source a render's devices read (fxgraph.prepare): the
    index's source identity and shot grid, with no storage key, so a render
    only READS sidecar status — analysis is launched by the device write
    (ROADMAP A1). None when nothing in the EDL is a device or the index does
    not name its source."""
    if not any(isinstance(i, dict) and i.get("device")
               for i in (edl or {}).get("fx") or []):
        return None
    try:
        import sidecars
        sha = sidecars.index_source_sha(index)
        video = (index or {}).get("video") or {}
        if not sha or not video.get("duration"):
            return None
        return sidecars.source_from(sha, None, video, None,
                                    (index or {}).get("shots"))
    except Exception:  # noqa: BLE001 — absent sidecars: the substitute rung
        return None


def _world_ctx(edl, W, H, fps, tl, index, preview, plan, clock_offset,
               workdir, src_path):
    """The render context the world compositor reads (Wave 3,
    devices/INTERFACES_W3.md §4): None unless a motion item is anchored or
    uses a Wave 3 template, so every other render is exactly as before."""
    try:
        import world_layer
        if not world_layer.needed(edl):
            return None
        src = matte_track.read_source(index) if index else None
        ctx = world_layer.Ctx(edl, W, H, fps, tl=tl, source=src,
                              index=index, preview=preview, plan=plan,
                              clock_offset=clock_offset, workdir=workdir,
                              src_path=src_path,
                              out_duration=tl.out_duration)
        # the measurements its items read, launched where this render may
        # launch (a stale client wrote them with no verb to ask); a final
        # waits within the render's sidecar budget, a preview never
        world_layer.warm(ctx, matte_track.RENDER_LAUNCH.get(),
                         0.0 if preview else float(getattr(
                             config, "SIDECAR_FINAL_WAIT_S",
                             matte_track.FINAL_WAIT_S)))
        return ctx
    except Exception as e:  # noqa: BLE001 — the world never fails a render
        print(f"[render] world compositor off ({str(e)[:160]})", flush=True)
        return None


def render_edl(edl_dict, index, src_path, out_path, workdir, preview,
               progress_cb=None, want_wm=False, wm_settings=None,
               cancelled_cb=None,
               patch_locals=None, cap_ass_override=None,
               suppress_outro=False, cap_burn_offset=None,
               audio_only=False, asset_locals=None, render_fragment=False,
               discard_audio=False, program_edges=None, join_window=False):
    """Render an EDL against a source file. Returns output duration (s).

    patch_locals (round 92): {patch id: local file} for the EDL's `patches` —
    repainted windows the graph overlays on the source clock before anything
    else touches the frames. Resolved by run_render_job (which picks the
    proxy-res clip for previews and materializes the full-res twin for
    finals); a patch with no local file is skipped with a log line rather
    than failing the render — the un-patched source is the honest fallback.

    audio_only (round 97): build the IDENTICAL graph, prune it to the audio
    output, and encode just the track (AAC in an mp4/m4a container). Used by
    timeline-mode stitched previews, whose video is spliced from stream
    copies and windowed re-encodes but whose audio must be rebuilt whole —
    audio cannot be spliced (adaptive loudnorm, output-anchored music, no
    clean AAC cut points). Same inputs, same filters, same order: the track
    is the one the full render would have produced, by construction.

    discard_audio: the caller throws this file's audio away — a stitched
    preview's re-encoded picture window, muxed with the previous preview's
    track or a separately rebuilt one. The dialogue leveler's measurement
    pass is skipped: it would be one more ffmpeg run per window, every input
    reopened, for a track nobody hears.

    program_edges: (head, tail) — does this file hold the programme's TRUE
    start / end (the de-click edge fades, edge_fades)? Default: both for a
    whole programme, neither for a render_fragment (a stitched piece or a
    proof window decides for itself).

    join_window: this file is joined to others as a stream copy, so it takes
    the one clock they all share, and one colour format when it is
    "unlike" (_window_format).
    """
    if program_edges is None:
        program_edges = (not render_fragment, not render_fragment)
    edl_dict = render_plan.join_contiguous_keeps(
        render_plan.canonical_program(edl_dict))
    if edl_dict.get("direction") and not audio_only:
        import customer_direction
        edl_dict, asset_locals = customer_direction.materialize(
            edl_dict, index, src_path, workdir, preview, asset_locals, patch_locals, cancelled_cb)
    if is_canvas_program(edl_dict):
        # No main video: the program is built on the canvas from inserts alone.
        return _render_canvas_edl(edl_dict, out_path, workdir, preview,
                                  progress_cb, want_wm=want_wm,
                                  wm_settings=wm_settings,
                                  cancelled_cb=cancelled_cb,
                                  audio_only=audio_only, asset_locals=asset_locals,
                                  suppress_outro=suppress_outro,
                                  cap_ass_override=cap_ass_override,
                                  cap_burn_offset=cap_burn_offset,
                                  render_fragment=render_fragment,
                                  discard_audio=discard_audio,
                                  program_edges=program_edges,
                                  join_window=join_window)
    info = media.probe(src_path)
    src_dur = info["duration"]
    asset_locals = dict(asset_locals or {})
    render_dict = _repair_legacy_insert_boundaries(
        _sound_only_overlays(edl_dict, workdir, asset_locals))
    # Version skew (INTERFACES.md §4.1): an fx type this lane does not know
    # is dropped and reported (rung omit) — never a failed render.
    render_dict, fx_dropped = strip_unknown_fx(render_dict)
    if fx_dropped:
        fxgraph.note_dropped(edl_dict, fx_dropped)
    keep_end = max(
        (float(e) for _s, e in (render_dict.get("keep") or [])),
        default=0.0)
    edl = validate_edl(render_dict, max(src_dur, keep_end),
                       render_fragment=render_fragment).model_dump()

    # Long-source edits often keep a short window hours into the file.  A
    # plain ``-i source`` makes ffmpeg decode every 4K frame from zero before
    # the first trim can emit anything; the progress pipe therefore remains
    # at 0 while all CPUs are busy, and the stall watchdog correctly (but
    # misleadingly) kills it.  Input seeking plus ``-copyts`` skips that dead
    # decode while retaining the original source clock used by keep, volume,
    # patches, captions and focus tracks.  One second of preroll is generous
    # for decoder/keyframe state; ffmpeg's input seek itself backs up to the
    # preceding keyframe as needed.
    first_source_s = min(float(span[0]) for span in edl["keep"])
    source_seek_s = max(0.0, first_source_s - 1.0)
    # A late picture (media.picture_lead) is filled from t=0 on the plain
    # input's clock, so it never seeks.
    src_lead = media.picture_lead(info)
    # A preview whose keeps start at the head but leave long stretches of the
    # source out reads only its kept stretches too (B4, 16 Nov 2026): p5857's
    # 59-minute cut of an 81-minute film starts at 0 s, so the main input never
    # seeked, the distant-cluster reads below never ran, and every preview
    # decoded all 81 minutes, the 21 minutes it cut included. The seeking path
    # is the one every keep starting 5 s or later already takes.
    distant_keeps = bool(
        preview and config.RENDER_SEEK_DISTANT_KEEPS and len(_keep_clusters(
            edl["keep"], config.KEEP_CLUSTER_GAP_S, 2)) > 1)
    seek_main_source = (source_seek_s >= 5.0 or distant_keeps) and not src_lead
    # -start_at_zero puts the seeking path on the plain input's clock: every
    # input's own start is taken off its timestamps (the seek is not), so a
    # keep of [70, 76] reads the same frames whether the input seeked or not.
    # Without it -copyts kept the container clock, and a source whose format
    # starts at 1.48 s trimmed every keep 1.48 s early on the seeking path,
    # behind the seek point: 16.5 s of preview for an 18 s cut, its frames
    # apart from the final export's from 5 s on (16 Nov 2026 review).
    main_input_args = (["-copyts", "-start_at_zero",
                        "-ss", f"{source_seek_s:.3f}", "-i", src_path]
                       if seek_main_source else ["-i", src_path])
    # Where the picture's first frame sits on the clock the main trims read:
    # both paths shift the input so its earliest stream starts at 0. Focus
    # handoffs land on real frames with it (focus_handoff). A VFR picture has
    # no frame grid to land on.
    focus_origin = None
    if src_lead:
        focus_origin = 0.0      # the held first frame starts the grid at 0
    elif info.get("video_start") is not None and not info.get("vfr"):
        focus_origin = float(info["video_start"]) - float(info.get("format_start") or 0.0)

    frame = edl.get("frame") or None
    if frame and (frame.get("ratio") or "source") == "source":
        # a source frame holds only the export resolution (#861), which
        # delivery_upscale applies after the render: no geometry here
        frame = None
    W, H = frame_dims(info["width"], info["height"],
                      (frame or {}).get("ratio"), delivery=not preview or (_FIRST_CUT_ORIGINAL.get() and _PREVIEW_QUALITY.get() == "approval"))
    frame_mode = (frame or {}).get("mode", "crop") if frame else None
    if not preview and (W, H) != (info["width"], info["height"]) and not frame_mode:
        frame_mode = "pad"
    frame_focus = ((frame.get("focus_x"), frame.get("focus_y"))
                   if frame and (frame.get("focus_x") is not None or
                                 frame.get("focus_y") is not None) else None)
    fps = max(1.0, min(float(info["fps"]) or 30.0, 60.0))
    if preview:
        W, H, fps = preview_geometry(W, H, fps)
    wm_anchor_y = watermark_anchor_y(
        edl, info["width"], info["height"], W, H, wm_settings)

    inserts = edl.get("inserts") or []
    voiceover = edl.get("voiceover") or []
    tl = Timeline(edl["keep"], inserts, edl.get("speed"))
    # Graphics, cards and zooms that run to the programme's end cover its
    # last frame (the render runs up to a frame past tl.out_duration).
    layer_end = layers_to_render_end(edl, tl, fps)
    # A final whose graph would open dozens of video decoders at once renders
    # its picture window by window (render_plan.bounded_windows): job 144027
    # (p6604, 74 clips of 4K camera originals) was OOM-killed on the 12 GiB
    # batch lane twice. Same EDL, same frames, bounded memory.
    if not render_fragment and not audio_only \
            and not discard_audio and cap_burn_offset is None:
        bounded = _bounded_main_program(
            edl_dict, edl, tl, index, src_path, out_path, workdir, (W, H, fps),
            progress_cb=progress_cb, want_wm=want_wm, wm_settings=wm_settings,
            cancelled_cb=cancelled_cb, patch_locals=patch_locals,
            cap_ass_override=cap_ass_override, suppress_outro=suppress_outro,
            asset_locals=asset_locals, info=info, preview=preview)
        if bounded is not None:
            return bounded
    # A stitched piece suppresses the card entirely. Otherwise resolve the
    # real card duration before opening music inputs, because a looped score
    # may need additional demuxer source for its continuous carried tail.
    outro_s = 0.0 if suppress_outro else outro_seconds(preview)
    music_outro_s = _music_carry_outro_s(edl, outro_s)
    # A stitched-preview PIECE (round 93) burns captions from the FULL
    # program's ASS, time-shifted by the stitcher — the piece's own windowed
    # timeline would regroup caption lines at its edges. "" means the caller
    # decided nothing burns here.
    if cap_ass_override is not None:
        ass_path = cap_ass_override or None
    else:
        # Word-level caption muting places the words a graphic does not show
        # clear of the box it draws (its footprint); items without a measured
        # footprint here — none, another frame shape, or only the browserless
        # lane's estimate — are measured now (worker/caption_carry.py).
        if not audio_only:
            motion_layer.fill_footprints(edl, W, H, fps, index=index, tl=tl)
        ass_path = caplib.build_ass(edl, index, tl,
                                    os.path.join(workdir, "captions.ass"),
                                    play_res=(W, H))
    # Motion captions: the browser engine draws the transcript captions
    # instead of libass (worker/motion_captions.py). Stitched pieces never
    # reach here with a motion look — the stitchers refuse those programs.
    caption_motion_items = []
    if not audio_only and cap_ass_override is None and \
            motion_captions.look_of(edl):
        try:
            caption_motion_items = motion_captions.items(edl, index, tl, canvas=(W, H))
            ass_path = None
        except Exception as e:  # noqa: BLE001 — fall back to libass captions
            motion_layer.warn(
                f"motion captions unavailable ({str(e)[:160]}) — "
                "burned ordinary captions instead")
            caption_motion_items = []
    # TWO text layers, not one. A behind-subject text is burned early (under the
    # subject); everything else is burned last (over everything). Splitting the
    # LIST rather than teaching graphics.py about depth keeps the ASS builder
    # exactly as it was — including its concurrent-text stacking, which is now
    # per-layer: a behind text and a front text that overlap in time no longer
    # de-stack against each other, which is the right trade (they are at
    # different depths, so they read as different planes anyway).
    behind_texts = [t for t in (edl.get("texts") or []) if t.get("behind")]
    front_texts = [t for t in (edl.get("texts") or []) if not t.get("behind")]
    gfx_path = graphics.build_gfx_ass(dict(edl, texts=front_texts),
                                      layer_end,
                                      os.path.join(workdir, "graphics.ass"),
                                      play_res=(W, H))

    def _fetch(key, tag, idx):
        return _render_asset_source(key, tag, idx, workdir, asset_locals)

    edl, _ = _sound_only_overlays_to_music(
        edl, lambda k: _fetch(k, "overlay", 0))

    music_inputs, insert_inputs, vo_inputs, sfx_inputs = [], [], [], []
    extra_inputs = []
    next_idx = 1

    # Repainted windows (round 92) — one short clip per patch, overlaid on
    # the source clock BEFORE segments/speed/zoom/grade, so every later
    # stage sees the repainted pixels exactly as it would a cleaned source.
    patch_inputs = []
    for item in edl.get("patches") or []:
        local = (patch_locals or {}).get(item["id"])
        if not local or not os.path.exists(local):
            print(f"[render] patch {item['id']} has no local clip — "
                  "rendering that window un-repainted", flush=True)
            continue
        extra_inputs += ["-i", local]
        patch_inputs.append((next_idx, item))
        next_idx += 1

    # Chroma key (green / blue screen): its background picture is one more
    # input, keyed on the source clock right after the patches. A fetch that
    # fails is tried again; a picture that still cannot be read keys onto the
    # neutral gradient plate (never black, never a failed render) and the
    # render log says why. A fringe clean needs no input.
    key_input = None
    if (edl.get("effects") or {}).get("key") and not audio_only:
        args, key_item = chroma_key.input_args(
            edl, workdir, info.get("width"), info.get("height"),
            lambda k: _fetch(k, "overlay", next_idx))
        if key_item.get("fallback"):
            print(f"[render] key: {key_item['fallback']} — keyed onto the "
                  "neutral gradient", flush=True)
        if args and seek_main_source and "-stream_loop" in args:
            # A looping video background on the seeking path starts on the
            # main clock at its last whole loop before the seek point: never
            # decoded from 0 up to the seek point, same frames as unseeked.
            args, key_item = chroma_key.seek_background(
                args, key_item, source_seek_s)
        if args:
            extra_inputs += args
            key_input = (next_idx, key_item)
            next_idx += 1
        else:
            key_input = (None, key_item)

    # Separated stems (round 97): when the EDL rebalances music vs voice,
    # the two stem files become inputs and build_filtergraph premixes them
    # in place of the original track. Any failure here DEGRADES to the
    # original audio with a log line — a missing stem object must never
    # fail a render the untouched track can honestly serve.
    stem_inputs = None
    clean_input = None
    sm = edl.get("stem_mix") or None
    nc = edl.get("noise_clean") or None
    if sm:
        try:
            v_local = _fetch(sm["vocals_key"], "stemv", next_idx)
            a_local = _fetch(sm["accomp_key"], "stema", next_idx + 1)
            if nc:
                # the cleaned voice stem: the background is the other stem
                v_local = _noise_clean_local(nc, v_local, index, workdir,
                                             _fetch, "vocals") or v_local
            stem_seek = (["-ss", f"{source_seek_s:.3f}"]
                         if seek_main_source else [])
            extra_inputs += [*stem_seek, "-i", v_local,
                             *stem_seek, "-i", a_local]
            stem_inputs = (next_idx, next_idx + 1,
                           float(sm.get("voice_gain_db") or 0.0),
                           float(sm.get("music_gain_db") or 0.0))
            next_idx += 2
        except Exception as e:
            print(f"[render] stem_mix set but stems unavailable "
                  f"({str(e)[:120]}) — rendering the original audio",
                  flush=True)
            stem_inputs = None
    if nc and stem_inputs is None and info["has_audio"]:
        # EDIT-CORE A3: the footage's sound with its background noise
        # cleaned (noise_clean.py) plays wherever the graph would read the
        # original track. Measured and stored once per source and strength;
        # computed here from the source itself when no stored track serves.
        c_local = _noise_clean_local(nc, src_path, index, workdir, _fetch,
                                     "source")
        if c_local:
            c_seek = (["-ss", f"{source_seek_s:.3f}"]
                      if seek_main_source else [])
            extra_inputs += [*c_seek, "-i", c_local]
            clean_input = next_idx
            next_idx += 1

    # one shared anullsrc covers a silent main track AND silent insert blocks
    needs_silence = (not info["has_audio"]) or any(
        i["kind"] == "image" for i in inserts) or bool(inserts)
    silence_idx = None
    if needs_silence:
        max_len = max(src_dur, tl.out_duration) + 1
        extra_inputs += ["-f", "lavfi", "-t", f"{max_len:.2f}",
                         "-i", "anullsrc=r=48000:cl=stereo"]
        silence_idx = next_idx
        next_idx += 1

    mix_paths = {}
    for item in edl.get("music", []):
        # Muted and wholly out-of-program pieces stay on the workbench but do
        # not need fetching or an ffmpeg input for this render.
        audible = _music_render_span(
            item, tl.out_duration, outro_s=music_outro_s, fps=fps)
        if not audible:
            continue
        local = music_source(item["storage_key"],
                             lambda k: _fetch(k, "music", next_idx))
        # Round 79L — the item may be a VIDEO whose soundtrack plays (a song
        # dropped on the music lane); a file with NO audio stream is skipped
        # or the graph would reference a stream that does not exist.
        if not media.has_audio_stream(local):
            continue
        try:
            track_dur = media.probe_audio_duration(local)
        except Exception:
            track_dur = None      # unknown: never loop, just play what's there
        span = audible[1] - audible[0]
        offset = max(0.0, float(item.get("offset_s") or 0.0))
        # -stream_loop repeats the file at the demuxer, so a short track can
        # fill a long span. Only ask for it when the track genuinely cannot
        # cover the span from its offset: looping is a MUSICAL compromise (the
        # seam lands wherever the phrase happens to end), so we never pay it
        # when the track is long enough. Deliberately not aloop, which buffers
        # the whole track in RAM — this worker has OOM-crashed before, and
        # measured output was identical (no gaps, no seam discontinuity).
        # Opt-IN, never defaulted on: an EDL written before loop existed must
        # render exactly as it always did, or a cached render and a fresh one
        # of the SAME version would differ. add_music opts new music in.
        if (item.get("loop") and track_dur
                and (track_dur - offset) < span - 0.05):
            extra_inputs += ["-stream_loop", "-1"]
        extra_inputs += ["-i", local]
        mix_paths[item["storage_key"]] = local
        music_inputs.append((next_idx, item, track_dur))
        next_idx += 1

    for item in edl.get("sfx", []):
        local = sfx_source(item["storage_key"],
                           lambda k: _fetch(k, "sfx", next_idx))
        # No duration probe, unlike music: nothing in the graph needs it (a
        # one-shot is never trimmed or looped, and amix's duration=first
        # already stops a late tail overrunning the programme). Probing would
        # spawn an ffprobe per sound per render on a ~1 vCPU box for a number
        # that is then discarded. add_sfx warns about an over-long tail at
        # write time, where the duration is already known.
        extra_inputs += ["-i", local]
        mix_paths[item["storage_key"]] = local
        sfx_inputs.append((next_idx, item, None))
        next_idx += 1

    if music_inputs and sfx_inputs and (edl.get("master") or {}).get("measure_cue_bed"):
        import first_film_sound
        try:
            music_inputs = first_film_sound.delivery_music_windows(music_inputs, sfx_inputs, mix_paths)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[render] using arranged cue levels: {type(exc).__name__}", flush=True)

    insert_locals = {}           # asset key -> local file (the plate probe)
    windows = {}
    if preview and not audio_only:
        windows = _prescale_preview_inserts(
            inserts, lambda k, n: _fetch(k, "insert", n), W, H, cancelled_cb)
    for n_ins, item in enumerate(inserts):
        if audio_only and (item["kind"] == "image" or item.get("mute")):
            # The pruned graph only needs the silence branch. Do not open a
            # large visual source whose pixels and sound are both unused.
            insert_inputs.append((silence_idx, item, False))
            continue
        if n_ins in windows:
            local, item = windows[n_ins]
        else:
            local = _fetch(item["asset_key"], "insert", next_idx)
        insert_locals[item["asset_key"]] = local
        if item["kind"] == "image":
            local = _insert_still(
                local, item, W, H, workdir,
                cover=((item.get("fit") or frame_mode
                        or (edl.get("frame") or {}).get("mode")
                        or "crop") == "crop"
                       and not (edl.get("frame") or {}).get("picture")))
        input_args, graph_item = render_plan.insert_input(
            item, local, fps, copy_timestamps=seek_main_source)
        extra_inputs += input_args
        has_ins_audio = (item["kind"] != "image" and not item.get("mute")
                         and _render_probe(local)["has_audio"])
        insert_inputs.append((next_idx, graph_item, has_ins_audio))
        next_idx += 1

    for item in voiceover:
        local = _fetch(item["asset_key"], "vo", next_idx)
        extra_inputs += ["-i", local]
        vo_dur = max(0.0, media.probe_audio_duration(local) -
                     float(item.get("source_offset_s") or 0.0))
        if item.get("duration_s") is not None:
            vo_dur = min(vo_dur, max(0.0, float(item["duration_s"])))
        vo_inputs.append((next_idx, item, vo_dur))
        next_idx += 1

    overlay_inputs = []
    overlay_folder = None
    overlay_items = edl.get("overlays") or []
    if not audio_only:
        import overlay_stream
        prepared = overlay_stream.prepare(
            overlay_items, edl, W, H, fps, workdir,
            lambda key: _fetch(key, 'overlay_stream', next_idx),
            _overlay_input, cutaway_look_chain, cancelled_cb,
            graph_only=lambda it: takes_tone(it) and bool(take_tone_windows(
                edl, float(it['start']), float(it['duration_s']))))
        if prepared:
            local, item, count, overlay_folder = prepared
            extra_inputs += ['-i', local]
            overlay_inputs.append((next_idx, item))
            next_idx += 1
            overlay_items = overlay_items[count:]
    for item in overlay_items:
        local = _fetch(item["asset_key"], "overlay", next_idx)
        input_args, graph_item = _overlay_input(
            item, local, fps, copy_timestamps=seek_main_source)
        extra_inputs += input_args
        overlay_inputs.append((next_idx, graph_item))
        next_idx += 1

    # Finals render from the ORIGINAL, previews from the proxy — and the proxy
    # already holds its last frame across a short picture track. Without the
    # same hold here the two would disagree: the user approves a preview and
    # exports something else.
    # A late picture is short at its start, not its end (src_lead).
    src_pad = 0.0
    vdur = info.get("video_duration")
    if vdur and src_dur - vdur - src_lead > max(
            media.PROXY_SHORT_MIN_S, media.PROXY_SHORT_FRAC * src_dur):
        src_pad = src_dur - vdur - src_lead

    # Distant keep spans (perf round). The main input seeks once, to the first
    # keep, and the [0:v] split then decodes EVERY frame up to the last keep:
    # 12 s of output from two moments 20 minutes apart took 13.4 s instead of
    # 1.3 s. Each distant cluster of spans gets its own bounded read of the
    # same file (-ss/-t, 1 s preroll; -copyts is already on, so frames keep
    # their source timestamps and every trim is unchanged). Audio keeps coming
    # from [0] — volume automation, stems and loudness see the same track.
    # Only when nothing rewrites [0:v] before the trims (repaint patches, the
    # picture-track pad), and never for an audio-only rebuild.
    main_video_inputs = None
    if seek_main_source and not patch_inputs and src_pad <= 0 \
            and not audio_only and (key_input is None or
                                    chroma_key.per_input_ok(key_input[1])):
        # Junction handles (a dissolve's frames past a span's out-point or
        # before its in-point) are read from the cluster that holds their
        # span, so each window reaches JUNCTION_HANDLE_PAD_S past its spans
        # when the edit has junctions (#93, p6743: 30 dissolves on a 70 s cut
        # of an 86-minute source turned the bounded reads off and every
        # draft decoded all 86 minutes, 7-14 min a preview).
        pad = (max(0.0, float(config.KEEP_CLUSTER_HANDLE_PAD_S))
               if _has_junction_fx(edl) else 0.0)
        cluster_keep = ([[max(0.0, float(a) - pad),
                          min(float(src_dur), float(b) + pad)]
                         for a, b in edl["keep"]] if pad else edl["keep"])
        clusters = _keep_clusters(
            cluster_keep, config.KEEP_CLUSTER_GAP_S,
            _cluster_input_cap(info.get("width"), info.get("height")))
        if len(clusters) > 1:
            main_video_inputs = []
            threads = max(0, int(config.KEEP_CLUSTER_THREADS))
            # A small frame (a preview's 540p proxy) decodes on ffmpeg's own
            # thread count: the reads follow one another in the programme, so
            # two threads each left the CPU idle (p5857 v16, 59-min preview:
            # 120 s with 2 threads, 74 s auto, 313 MB peak against 1191 MB
            # for the whole-source read).
            mpix = float(info.get("width") or 0) * float(info.get("height") or 0) / 1e6
            if 0 < mpix <= config.KEEP_CLUSTER_AUTO_THREADS_MAX_MPIX:
                threads = 0
            for a, b in clusters:
                seek = max(0.0, a - 1.0)
                if threads:
                    extra_inputs += ["-threads:v", str(threads)]
                extra_inputs += ["-ss", f"{seek:.3f}",
                                 "-t", f"{b - seek + 1.0:.3f}",
                                 "-i", src_path]
                main_video_inputs.append((next_idx, a, b))
                next_idx += 1

    # The end card is its own bounded ffmpeg input — an MP4 in the healthy
    # build, or its PNG poster fallback. No filter conjures a bundled asset out
    # of nothing, and the explicit input -t prevents either branch from ever
    # turning into an unbounded encode.
    # A stitched-preview piece suppresses it: the card belongs to the end of
    # the PROGRAM, and the tail that carries it is stream-copied from the
    # previous preview.
    card_idx = None
    if outro_s > 0.0:
        extra_inputs += _endcard_input_args(endcard_path(), outro_s, fps)
        card_idx = next_idx
        next_idx += 1

    # Same deal for the free-tier mark: a looped still input, held for the
    # PROGRAM's length (not the outro's — the mark stops before the card).
    robot_idx, wm_ass_path = None, None
    mark_img = watermark_image(workdir, W, H) if want_wm else None
    if mark_img:
        extra_inputs += ["-loop", "1",
                         "-t", f"{tl.out_duration + 5.0:.3f}",
                         "-r", f"{fps:.3f}", "-i", mark_img]
        robot_idx = next_idx
        next_idx += 1

    plate_idx, plate_box = _screen_frame_input(
        edl, workdir, W, H, fps, tl.out_duration, extra_inputs, next_idx)
    if plate_idx is not None:
        next_idx += 1

    # ---- behind-subject text: one mask input + one ASS per item -------------
    # The window comes from the mask's SOURCE span, not from the text's program
    # window, because the mask is pixels of particular footage and has to land
    # wherever that footage now plays. tl.span_to_out is the same map captions
    # and duck windows use, so a cut made after the mask was measured moves the
    # composite with the shot instead of leaving it behind.
    #
    # Every failure here DEGRADES to an ordinary title rather than failing the
    # render: footage cut away, a mask object that will not download, an ASS
    # with nothing to burn. A user who loses the depth still gets their words.
    behind_inputs = []
    # The framing a mask is stamped with (newer masks only) has to be the
    # framing it composites into: after a set_frame the mask would cut the
    # subject out of the old crop's coordinates.
    geom_now = subject_matte_geom(edl.get("frame"))
    # ---- the program matte (Wave 1, track 1A; worker/matte_track.py) ----
    # One person matte for the whole program, measured once in SOURCE space
    # (matte.person sidecars) and carried through the picture's own block
    # chain. It serves every behind-subject item whose stored mask no longer
    # fits (a follow crop, a cut, a ramp, a card, a new framing — the ones
    # Wave 0 drew in front) and every fx compiler that asks
    # (fxgraph.request_matte). An item whose stored mask fits keeps its
    # Wave 0 path byte for byte, and so does an item the program matte
    # cannot serve on this render (not measured yet: the next render has it).
    fx_source = _fx_source(edl, index)
    pm = None
    if not audio_only and matte_track.live():
        pm_src = matte_track.read_source(index)
        lacks = fxgraph.missing_filters(matte_track.FILTERS) \
            if pm_src is not None else []
        if lacks:
            print(f"[render] program matte off: this ffmpeg lacks "
                  f"{', '.join(lacks)}", flush=True)
            pm_src = None
        if pm_src is not None:
            pm = matte_track.ProgramMatte(
                tl, pm_src, preview=preview, workdir=workdir,
                params=matte_track.sidecar_params(edl),
                launch=matte_track.RENDER_LAUNCH.get(),
                final_wait_s=(0.0 if preview
                              else float(getattr(config,
                                                 "SIDECAR_FINAL_WAIT_S",
                                                 matte_track.FINAL_WAIT_S))))
            if fx_source is None and any(isinstance(i, dict)
                                         for i in edl.get("fx") or []):
                fx_source = pm_src
            # Both paths read the input on a clock that starts at 0
            # (-copyts runs with -start_at_zero), the sidecars' own clock
            pm.clock_offset = 0.0
    pm_items = {}               # (layer, id) -> serves on the program matte

    def _screen_stage(item):
        # composite.stage 'screen' (1C's slot): screen-locked under a push
        return (item.get("composite") or {}).get("stage") == "screen"

    def _program_serves(item, layer="motion"):
        """The program matte serves this behind item on THIS render: its
        window is wanted, and every chunk under it is measured. Asked once
        per item (a hero's clip decision and its composite must agree)."""
        key = (layer, item.get("id"))
        if key in pm_items:
            return pm_items[key]
        ok = False
        if pm is not None:
            s_, e_ = float(item["start"]), float(item["end"])
            pm.want(s_, e_, item.get("id"), "person",
                    "screen" if _screen_stage(item) else "world")
            ok = pm.covers(s_, e_)
        pm_items[key] = ok
        return ok

    def _program_entry(item, extra):
        entry = dict(extra, program=True, item=item)
        if _screen_stage(item):
            entry["stage"] = "screen"
        return (None, entry, (round(float(item["start"]), 3),
                              round(float(item["end"]), 3)))

    def _program_why(item):
        if pm is None:
            return None
        info = pm.info("person")
        return f"its person matte is not ready ({info['reason']})"

    for bi, item in enumerate(behind_texts):
        b = item["behind"]
        if pm is not None and matte_track.stored_mask_why(
                edl, tl, item, geom_now) and _program_serves(item, "texts"):
            # through the program matte: the text's own program window
            ass = graphics.build_gfx_ass(
                dict(edl, texts=[item], vectors=[]), layer_end,
                os.path.join(workdir, f"behind_{bi}.ass"), play_res=(W, H))
            if ass:
                behind_inputs.append(_program_entry(item, {"ass": ass}))
                continue
        if matte_track.is_program(b):
            # names the program matte, which this render does not have
            print(f"[render] behind-text {item.get('id')}: "
                  f"{_program_why(item) or 'the program matte is off'} — "
                  "burning it as a plain title", flush=True)
            front_texts.append(item)
            continue
        pieces = tl.span_to_out(float(b["src_start"]), float(b["src_end"]))
        # A speed ramp over the mask's footage (added after it was measured)
        # retimes the picture but not the 1x mask, which would then drift
        # off the subject: a plain title is the honest fallback.
        ramp = tl.ramp_over(float(b["src_start"]), float(b["src_end"]))
        why = (f"speed ramp {ramp[0]} now covers its footage" if ramp else
               "the framing changed since its mask was measured"
               if b.get("geom") and b["geom"] != geom_now else
               "a source-fed picture card re-frames its footage"
               if picture_cards.overlaps_source_card(edl, pieces) else
               "the crop follows the speaker across its footage"
               if follow.moves_during(edl, [(float(b["src_start"]),
                                             float(b["src_end"]))]) else None)
        if pieces and why:
            print(f"[render] behind-text {item.get('id')}: {why} — burning "
                  "it as a plain title", flush=True)
            front_texts.append(item)
            continue
        ass = None
        if pieces:
            ass = graphics.build_gfx_ass(
                # This ASS is composited under the subject matte and belongs
                # to this text alone. Program vectors stay in the ordinary
                # front graphics file; carrying them here would burn every
                # shape twice and incorrectly put one copy behind the person.
                dict(edl, texts=[item], vectors=[]), layer_end,
                os.path.join(workdir, f"behind_{bi}.ass"), play_res=(W, H))
        if not pieces or not ass:
            print(f"[render] behind-text {item.get('id')}: "
                  f"{'its footage is no longer in the edit' if not pieces else 'nothing to burn'}"
                  f" — burning it as a plain title", flush=True)
            front_texts.append(item)
            continue
        try:
            local = _fetch(b["asset_key"], "matte", next_idx)
        except Exception as e:
            print(f"[render] behind-text {item.get('id')}: mask unavailable "
                  f"({str(e)[:120]}) — burning it as a plain title", flush=True)
            front_texts.append(item)
            continue
        extra_inputs += ["-i", local]
        behind_inputs.append((next_idx, {"ass": ass}, (round(pieces[0][0], 3),
                                                      round(pieces[-1][1], 3))))
        next_idx += 1
    if behind_texts:
        # Rebuild the front layer — anything that degraded above belongs in it.
        gfx_path = graphics.build_gfx_ass(dict(edl, texts=front_texts),
                                          layer_end,
                                          os.path.join(workdir,
                                                       "graphics.ass"),
                                          play_res=(W, H))

    picture_card_inputs, next_idx = picture_cards.prepare_inputs(
        edl, workdir, W, H, fps, extra_inputs, next_idx)
    motion_inputs = []
    hero_masks = {}

    def _hero_behind_why(m):
        # A hero word's clip is drawn at head height for its behind-subject
        # composite, so a mask that cannot be fetched must be known BEFORE
        # the clip renders: then the hero becomes its face-safe display slam
        # (motion_layer.hero_front). Found after, it could only be dropped —
        # and the words it carries with it.
        why = matte_track.stored_mask_why(edl, tl, m, geom_now)
        if (why or _screen_stage(m)) and _program_serves(m):
            return None                # behind, on the program matte
        if why and pm is not None:
            why = _program_why(m) if matte_track.is_program(
                m.get("behind")) else why
        key = (m.get("behind") or {}).get("asset_key")
        if why or not key:
            return why
        try:
            hero_masks[key] = _fetch(key, "matte", next_idx)
        except Exception as e:  # noqa: BLE001 — the swap is the fallback
            return f"mask unavailable ({str(e)[:120]})"
        return None
    if not audio_only:
        motion_inputs, next_idx = motion_layer.prepare_inputs(
            edl, workdir, W, H, fps, layer_end, extra_inputs, next_idx,
            fetch_asset=lambda k: _fetch(k, "motion", next_idx),
            extra_items=caption_motion_items, source_path=src_path,
            plate=_plate_probe(edl, tl, src_path,
                               (info["width"], info["height"]), W, H,
                               frame_mode, frame_focus, insert_locals,
                               bool(caption_motion_items)),
            behind_why=_hero_behind_why,
            world=_world_ctx(edl, W, H, fps, tl, index, preview, None,
                             0.0, workdir, src_path))
        if caption_motion_items and not any(
                str(it.get("id", "")).startswith("__captions_")
                for _i, it, _c in motion_inputs):
            # The caption track failed to render: never ship captionless.
            motion_layer.warn(
                "motion caption track did not render — burned ordinary "
                "captions instead")
            ass_path = caplib.build_ass(edl, index, tl,
                                        os.path.join(workdir, "captions.ass"),
                                        play_res=(W, H))
        # ---- behind-subject motion graphics: one mask input per item -------
        # The same contract as the behind texts above: the mask lands where
        # its SOURCE span now plays, and anything that stops the composite
        # from being exact DEGRADES the graphic to an ordinary above-captions
        # layer instead of failing the render. A cut that now falls inside
        # the window degrades too: the mask is one continuous clip, so past
        # the cut it would cut the subject out of the wrong second of video.
        # (motion_layer.behind_why holds the rules; a hero word that breaks
        # one was already drawn as its face-safe display slam above)
        for k, (m_idx, m_item, m_clip) in enumerate(motion_inputs):
            if m_item.get("layer") != "behind_subject":
                continue
            b = m_item.get("behind") or {}
            why, local = matte_track.stored_mask_why(edl, tl, m_item,
                                                     geom_now), None
            if (why or _screen_stage(m_item)) and _program_serves(m_item):
                # through the program matte: the graphic's own window
                behind_inputs.append(_program_entry(
                    m_item, {"motion": (m_idx, m_item, m_clip)}))
                continue
            if why and matte_track.is_program(b):
                why = _program_why(m_item) or why
            if not why:
                try:
                    local = (hero_masks.get(b.get("asset_key"))
                             or _fetch(b["asset_key"], "matte", next_idx))
                except Exception as e:
                    why = f"mask unavailable ({str(e)[:120]})"
            if why:
                # (None: a hero clip that cannot be drawn safely above)
                motion_inputs[k] = (m_idx, motion_layer.demote(m_item, why),
                                    m_clip)
                continue
            pieces = tl.span_to_out(float(b["src_start"]), float(b["src_end"]))
            # Where in the mask this program's window starts: 0 for a whole
            # window; a proof fragment that begins mid-window skips ahead.
            a_src = tl.out_to_src(pieces[0][0] + 1e-3)
            m_off = (max(0.0, float(a_src) - 1e-3 - float(b["src_start"]))
                     if a_src is not None else 0.0)
            extra_inputs += ["-i", local]
            behind_inputs.append((next_idx, {"motion": (m_idx, m_item, m_clip),
                                             "mask_offset": (round(m_off, 3)
                                                             if m_off > 0.02 else 0.0)},
                                  (round(pieces[0][0], 3),
                                   round(pieces[0][1], 3))))
            next_idx += 1
        motion_inputs = [mi for mi in motion_inputs if mi[1] is not None]
    # EDL.fx (Wave 0 seams): rungs decided and inputs allocated once; an
    # EDL without fx gets an empty plan and the exact legacy graph. Prepared
    # AFTER the motion graphics (Wave 1 integration): 1C's glyph regions
    # and letter windows read the clips prepare_inputs registers, and 1A had
    # moved this before them, which omitted every glyph device ("its glyphs
    # are absent"). The compilers' matte requests still share the one
    # program matte with the behind items (wants are order-free); its
    # inputs are bound after the motion inputs, as before.
    pm_token = matte_track.CURRENT.set(pm)
    try:
        fx_box = [fxgraph.prepare(edl, tl=tl, W=W, H=H, fps=fps,
                                  preview=preview, workdir=workdir,
                                  source=fx_source,
                                  media={"src_path": src_path,
                                         "asset_locals": asset_locals,
                                         "index": index,
                                         "audio_only": bool(audio_only)})]
    finally:
        matte_track.CURRENT.reset(pm_token)
    if pm is not None:
        fx_box[0].pm = pm
        fx_box[0].edl = edl
    # The program matte's chunk files (and face clip) join the fx plan's
    # inputs: fetched only when a consumer asked and something is measured.
    if pm is not None:
        try:
            pm.materialize(fx_box[0])
        except Exception as e:  # noqa: BLE001 — a matte never fails a render
            print(f"[render] program matte unavailable ({str(e)[:160]})",
                  flush=True)
        for note in pm.notes:
            print(f"[render] program matte: {note}", flush=True)
    next_idx = fx_box[0].bind_inputs(extra_inputs, next_idx)

    def _graph(**extra):
        return build_filtergraph(edl, src_dur, info["has_audio"], tl, ass_path,
                                 music_inputs, index, preview,
                                 W=W, H=H, fps=fps, frame_mode=frame_mode,
                                 insert_inputs=insert_inputs,
                                 vo_inputs=vo_inputs, silence_idx=silence_idx,
                                 src_w=info["width"], src_h=info["height"],
                                 src_pad=src_pad, src_lead=src_lead,
                                 sfx_inputs=sfx_inputs,
                                 outro_s=outro_s, card_idx=card_idx,
                                 stem_inputs=stem_inputs,
                                 clean_input=clean_input,
                                 src_sar=info.get("sar") or 1.0,
                                 src_fps=float(info["fps"]) or fps,
                                 src_color_space=info.get("color_space"),
                                 overlay_inputs=overlay_inputs,
                                 gfx_ass_path=gfx_path,
                                 frame_focus=frame_focus, robot_idx=robot_idx,
                                 wm_ass_path=wm_ass_path,
                                 wm_anchor_y=wm_anchor_y,
                                 plate_idx=plate_idx, plate_box=plate_box,
                                 behind_inputs=behind_inputs,
                                 patch_inputs=patch_inputs,
                                 key_input=key_input,
                                 cap_burn_offset=cap_burn_offset,
                                 picture_card_inputs=picture_card_inputs,
                                 motion_inputs=motion_inputs,
                                 main_video_inputs=main_video_inputs,
                                 focus_origin=focus_origin,
                                 program_edges=program_edges,
                                 fx_plan=fx_box[0],
                                 **extra)

    # Mastered mixes level the dialogue first, from one measurement pass of
    # the same graph's audio. Previews, finals and the audio-only rebuilds
    # (picture reuse, timeline stitches) all come through here, so what the
    # user approves and what ships carry the same curve.
    dialogue_gain, ambient_bed = None, False
    if not discard_audio \
            and master_loudness(edl, info["width"], info["height"]) == "social":
        spoken = _program_speech(index, tl)
        recorded_gain = (edl.get("master") or {}).get("recorded_music_gain_db")
        cue_source = (os.path.join(workdir, f"cue-source-{uuid.uuid4().hex}.pcm")
                      if sfx_inputs and recorded_gain is not None and not spoken else None)
        try:
            reading = _dialogue_reading(
                _graph, main_input_args + extra_inputs, workdir,
                tl.out_duration, preview, cancelled_cb=cancelled_cb,
                speech=spoken, **({"cue_source": cue_source} if cue_source else {}))
            if cue_source and os.path.isfile(cue_source):
                import first_film_sound
                try:
                    sfx_inputs = first_film_sound.recorded_cue_windows(
                        sfx_inputs, mix_paths, cue_source, reading["knots"], recorded_gain)
                except (OSError, subprocess.SubprocessError) as exc:
                    print(f"[render] using scored cue windows: {type(exc).__name__}", flush=True)
        finally:
            if cue_source:
                try:
                    os.unlink(cue_source)
                except FileNotFoundError:
                    pass
        dialogue_gain = reading["knots"]
        ambient_bed = reading["content"] is False
        _note_ambient(edl, out_path, ambient_bed and not music_inputs
                      and not vo_inputs)
    graph = _graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed)

    expected_out_s = program_render_s(tl, fps) + music_tail_ext(edl, tl.out_duration) + outro_s

    def _audio_cmd(g, destination=out_path):
        return ["ffmpeg", "-y", *main_input_args, *extra_inputs,
                *_graph_args(g, workdir), "-map", "[aout]",
                "-c:a", "aac", "-b:a", "128k" if preview else "192k",
                "-t", f"{expected_out_s:.3f}", "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", destination]

    if (not discard_audio and not render_fragment and sfx_inputs
            and (edl.get("master") or {}).get("measure_cue_bed")):
        import first_film_sound
        with tempfile.TemporaryDirectory(dir=workdir) as audition:
            proof = os.path.join(audition, "master.m4a")
            try:
                for _ in range(2):
                    media.run(_audio_cmd(_prune_graph_to_audio(graph), proof),
                              cancelled_cb=cancelled_cb, expected_out_s=expected_out_s)
                    levels = first_film_sound.encoded_cue_levels(
                        proof, [item for _, item, _ in sfx_inputs], mix_paths)
                    if all(r["over_residual_db"] >= 6 for r in levels):
                        break
                    sfx_inputs, music_inputs = first_film_sound.make_cue_space(sfx_inputs, music_inputs, levels)
                    graph = _graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed)
            except (OSError, subprocess.SubprocessError, media.MediaError) as exc:
                if cancelled_cb and cancelled_cb():
                    raise
                print(f"[render] master audition: {type(exc).__name__}", flush=True)

    if audio_only:
        graph = _prune_graph_to_audio(graph)
        _fx_run(_audio_cmd(graph), fx_box,
                lambda: _audio_cmd(_prune_graph_to_audio(
                    _graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed))),
                cancelled_cb,
                timeout=_render_ffmpeg_timeout(preview, expected_out_s),
                progress_cb=progress_cb, expected_out_s=expected_out_s)
        return media.probe_audio_duration(out_path)

    audio_encode = ["-c:a", "aac", "-b:a", "128k" if preview else "192k"]
    if preview:
        video_encode = preview_video_encode()
    else:
        # veryfast keeps export wall time low (the graph, not x264, is the
        # cost); config.FINAL_CRF sets the delivered quality (see config),
        # under the export's rate ceiling (final_video_encode).
        # An export size or bitrate target (EDL export) lowers the ceiling.
        video_encode = final_video_encode(W, H, fps, export_video_kbps(
            edl, program_render_s(tl, fps)
            + music_tail_ext(edl, tl.out_duration) + outro_s))
    encode = [*video_encode, *audio_encode]

    expected_out_s = (program_render_s(tl, fps)
                      + music_tail_ext(edl, tl.out_duration) + outro_s)

    # A window another follows holds its whole frames and no more.
    window_frames = (round(tl.out_duration * fps)
                     if join_window and not program_edges[1] else None)

    # Every reused source window opens a decoder. A Director first film
    # with 20 windows of one 4K upload otherwise gives each read and each
    # RGB scaler a full CPU-sized pool, multiplying buffered full-size
    # frames even though only a few windows are visible at once (p5716).
    video_reads = 1 + sum(item.get("kind") == "video" for _, item in overlay_inputs)
    video_reads += sum(item.get("kind") != "image" for _, item, _ in insert_inputs)
    bounded_threads = (2 if overlay_folder else
                       _many_video_threads(info["width"], info["height"], video_reads))

    def _video_cmd(g):
        out, shared = "[vout]", []
        if join_window:
            g, out, shared = _window_format(g, window_frames,
                                            join_window == "unlike")
        return ["ffmpeg", "-y", *_filter_thread_args(g),
                *_stable_video_inputs(main_input_args + extra_inputs,
                                      decoder_threads=bounded_threads),
                *_graph_args(g, workdir, max_threads=bounded_threads), "-map", out, "-map", "[aout]",
                *encode, *shared, *_output_clock(fps), "-t", f"{expected_out_s:.3f}",
                "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats", out_path]
    # Progress is percent-of-expected, so it must be the RENDERED length. Left
    # at the programme duration the bar hits 99.9% at programme end and then
    # flatlines through the whole end card.
    try:
        split_done = False
        if expected_out_s >= config.SPLIT_AV_RENDER_S > 0 and not join_window:
            split_done = _split_av_render(
                graph, main_input_args + extra_inputs, workdir, out_path,
                fps, expected_out_s, video_encode, audio_encode,
                bounded_threads, preview, progress_cb, cancelled_cb)
        if not split_done:
            _fx_run(_video_cmd(graph), fx_box,
                    lambda: _video_cmd(_graph(dialogue_gain=dialogue_gain, ambient_bed=ambient_bed)),
                    cancelled_cb,
                    timeout=_render_ffmpeg_timeout(preview, expected_out_s),
                    progress_cb=progress_cb, expected_out_s=expected_out_s)
    finally:
        if overlay_folder:
            shutil.rmtree(overlay_folder)
    _require_whole_picture(out_path, expected_out_s)
    if mark_img and not preview:
        adaptive_ink_pass(out_path, workdir, W, H, fps, tl.out_duration, wm_anchor_y)
    return media.duration_of(out_path)


def _split_av_render(graph, inputs, workdir, out_path, fps, expected_out_s,
                     video_encode, audio_encode, video_threads, preview,
                     progress_cb, cancelled_cb):
    """Render a long programme's picture and sound as two ffmpeg processes
    at once, from the SAME graph pruned to each side, and mux the streams.

    One ffmpeg runs a filter_complex on one filtergraph thread: the picture
    chains and the sound chains (an asplit per keep, a crossfade per joint,
    the music duck, loudnorm) took turns on it, and the segment concat
    interleaved them. Ticket #419, job 145105: a 75-minute draft with 525
    keeps encoded for 6,320 s on a 2-core box slot that used 1.2 of its cores,
    past its deadline. Apart, the two graphs ran 2.5x faster in wall time on
    the replayed graph, for less CPU in total. Same filters, same order, same
    inputs: the muxed file is the combined render's picture and track.

    Returns True when the file is written; False sends the caller to the
    combined render (a graph whose sides cannot be separated, or a pass that
    failed for a reason the combined render's own retry may handle).
    Cancellation and timeouts propagate: their budget is spent either way."""
    try:
        vgraph = _prune_graph_to_video(graph, fps)
        agraph = _prune_graph_to_audio(graph)
    except media.MediaError as e:
        print(f"[render] split render not possible ({str(e)[:160]}) — "
              "combined render", flush=True)
        return False
    vpath = f"{out_path}.picture.mp4"
    apath = f"{out_path}.sound.m4a"
    timeout = _render_ffmpeg_timeout(preview, expected_out_s)
    t = f"{expected_out_s:.3f}"
    vcmd = ["ffmpeg", "-y", *_filter_thread_args(vgraph),
            *_stable_video_inputs(inputs, decoder_threads=video_threads),
            *_graph_args(vgraph, workdir, max_threads=video_threads),
            "-map", "[vout]", *video_encode, *_output_clock(fps), "-t", t,
            "-progress", "pipe:1", "-nostats", vpath]
    acmd = ["ffmpeg", "-y", *inputs, *_graph_args(agraph, workdir),
            "-map", "[aout]", *audio_encode, "-t", t,
            "-progress", "pipe:1", "-nostats", apath]
    sound_error = []
    picture_failed = [False]

    def _sound_cancelled():
        return picture_failed[0] or bool(cancelled_cb and cancelled_cb())

    def _sound():
        try:
            _render_media_run(acmd, cancelled_cb=_sound_cancelled,
                              timeout=timeout, expected_out_s=expected_out_s)
        except BaseException as e:  # noqa: BLE001 — joined below
            sound_error.append(e)

    import contextvars
    worker = threading.Thread(target=contextvars.copy_context().run,
                              args=(_sound,), daemon=True,
                              name="render-sound")
    worker.start()
    try:
        try:
            _render_media_run(vcmd, cancelled_cb=cancelled_cb,
                              timeout=timeout, progress_cb=progress_cb,
                              expected_out_s=expected_out_s)
        except BaseException:
            picture_failed[0] = True       # the sound pass stops with it
            raise
        finally:
            worker.join()
        for e in sound_error:
            raise e
        # both files already end at the programme's length (-t above)
        _render_media_run(["ffmpeg", "-y", "-i", vpath, "-i", apath,
                           "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                           "-movflags", "+faststart", out_path],
                          cancelled_cb=cancelled_cb, timeout=timeout)
        return True
    except media.MediaError as e:
        if (cancelled_cb and cancelled_cb()) or "timed out" in str(e) \
                or "cancelled" in str(e):
            raise
        print(f"[render] split render failed ({str(e).splitlines()[-1][:200] if str(e) else e!r})"
              " — combined render", flush=True)
        return False
    finally:
        for p in (vpath, apath):
            try:
                os.remove(p)
            except OSError:
                pass


# ------------------------------------------------------------------ #
#  Job entrypoint (types: preview | final)                             #
# ------------------------------------------------------------------ #

# What a render's checks may take beyond the picture check's own budget: the
# sound measures and listening excerpts, which run after it.
RENDER_CHECKS_GRACE_S = 15.0


def _many_video_threads(width, height, readers):
    """Bound frame-thread buffering for multiple high-resolution readers.

    Sixteen megapixels across at least four readers already retain hundreds
    of MB per frame in their reference and conversion queues. Two threads
    per reader/filter keep parallel decoding without changing the picture,
    timestamps, requested resolution or authored effects.
    """
    return 2 if readers >= 4 and width * height * readers >= 16_000_000 else None


def _stable_video_inputs(args, decoder_threads=None):
    """Preserve the program clock when a clip changes pixel/color properties.

    FFmpeg normally restarts the entire filtergraph on a changed input frame,
    discarding buffered frames and resetting concat, trim and audio clocks.
    Mixed-format B-roll reproduced 13s output from a 26s edit (2144/2182).
    Our scale/format stages handle those frames without restarting the graph;
    duration and visual verification still reject an invalid rendition.
    """
    stable = []
    for arg in args:
        if arg == "-i":
            if decoder_threads is not None:
                stable.extend(["-threads:v", str(decoder_threads)])
            stable.extend(["-reinit_filter:v", "0"])
        stable.append(arg)
    return stable


def _unlike_pictures(edl, info, workdir, asset_locals):
    """Do this film's videos differ in colour matrix or range?"""
    keys = {i["asset_key"] for i in (edl.get("inserts") or [])
            + (edl.get("overlays") or []) if i.get("kind") == "video"}
    seen = [info or {}] + [_render_probe(_render_asset_source(
        k, "insert", 0, workdir, asset_locals)) for k in sorted(keys)]
    return len({(x.get("color_space"), x.get("color_range"))
                for x in seen}) > 1


def _window_format(graph, frames=None, unlike=False):
    """(graph, output label, encoder options) that give every window of one
    film the same picture format and track clock, and exactly its ``frames``
    (None: all of them, the last window). ``unlike``: the film's videos do
    not share one colour format; where they do, every window already has it.

    A graph takes its range, matrix and time base from the clips in it, and
    the windows are joined as stream copies. With phone clips (full range,
    BT.601, 29.97) beside drone clips (limited, BT.709, 59.94) the joined film
    changed colour format at each window and held one frame for 14.8 s where
    the next window's clock began (replay of job 146073, p6839, #3278).

    A window's length in milliseconds can let one extra frame in, which puts
    every later window a frame late. It is dropped by ``select``: ending the
    picture early instead (a shorter -t, or trim) leaves ffmpeg 8.1 and 9.0
    spinning for ever on some graphs whose sound runs on."""
    steps = [f"select='lt(n,{int(frames)})'"] if frames else []
    if unlike:
        steps.append("scale=out_color_matrix=bt709:out_range=tv,"
                     "format=yuv420p,setparams=range=tv:colorspace=bt709:"
                     "color_primaries=bt709:color_trc=bt709")
    return (graph + f";[vout]{','.join(steps) or 'null'}[vjoin]", "[vjoin]",
            ["-video_track_timescale", "90000"])


def _output_clock(fps):
    """Output timing options for every render.

    Round 52. The rendered file's length should come from the filtergraph's
    TIMESTAMPS and nothing else. Left unpinned it also depends on the frame
    rate the last filter link happens to ADVERTISE, because ffmpeg's default
    frame handling re-times the stream to that declared rate — so a link whose
    declared rate disagrees with the PTS it is carrying stretches or squeezes
    the whole video, which is exactly what a wrong-length export is.

    Two real exports failed verification on 2026-07-27 — 102.40s for a 93.50s
    edit, 47.11s for a 45.38s one — and one user pressed Download ten times for
    the same message. BE PRECISE ABOUT WHAT IS KNOWN: their PREVIEWS were
    correct and repeatable, both stored EDLs render to the exact expected
    length here against synthetic CFR, VFR and short-picture-track sources, and
    the customers' originals are not reachable from a dev box, so the specific
    property of those two files was never reproduced. What IS established is
    the structural asymmetry — a preview renders from our own proxy, whose
    encode already pins `-fps_mode cfr -r` for anything it detected as VFR, and
    a final renders from the customer's original, which nothing pinned.

    So this closes the whole family rather than one instance: the output clock
    is now declared, both paths agree, and frames are duplicated or dropped
    only where the timestamps say to. If a length mismatch survives it,
    _stream_report names the offending stream in the worker log — which is the
    datum this investigation did not have.
    """
    return ["-fps_mode", "cfr", "-r", f"{max(1.0, min(float(fps or 30.0), 120.0)):.3f}"]


def _render_ffmpeg_lease_limit(preview):
    """Absolute encode ceiling, with staging/review time reserved in the lease."""
    provider = os.getenv("EXECUTOR_PROVIDER", "")
    if provider not in {"cloudflare", "modal", "box"} or (preview and provider == "modal"):
        return config.FFMPEG_TIMEOUT_S
    kind = _RENDER_JOB_TYPE.get() or ("preview" if preview else "final")
    envelope = (config.cloudflare_timeout_for(kind)
                if provider in {"cloudflare", "box"} else config.modal_timeout_for(kind))
    margin = min(600, max(30, int(envelope * .2)))
    return max(1, min(config.FINAL_FFMPEG_TIMEOUT_MAX_S, envelope - margin))


def _render_ffmpeg_timeout(preview, expected_out_s):
    """Budget healthy encodes by output duration within the provider lease.

    Cloudflare and Modal durable renders can outlive the old HTTP ceiling.
    Reserve up to ten minutes for staging, verification and publication;
    proof jobs retain their shorter envelope. Stall, overrun and lost-lease watchdogs
    continue to stop unproductive work independently of this ceiling.
    """
    provider = os.getenv("EXECUTOR_PROVIDER", "")
    if provider not in {"cloudflare", "modal", "box"} or (
            preview and provider == "modal"):
        return config.FFMPEG_TIMEOUT_S
    requested = max(config.FFMPEG_TIMEOUT_S,
                    int(float(expected_out_s or 0.0) * 2.0 + 600.0))
    return min(requested, _render_ffmpeg_lease_limit(preview))


def _stream_report(path):
    """Per-stream durations, rates and frame counts of a rendered file, as one
    log line. Best-effort: a diagnostic must never be the thing that fails."""
    try:
        out = media.run(["ffprobe", "-v", "error", "-print_format", "json",
                         "-show_format", "-show_streams",
                         "-count_frames" if os.path.getsize(path) < 60_000_000
                         else "-show_format", path], timeout=120)
        data = json.loads(out)
    except Exception as e:
        return f"stream probe failed ({str(e)[:80]})"
    bits = [f"container={float(data.get('format', {}).get('duration') or 0):.2f}s"]
    for st in data.get("streams", []):
        kind = st.get("codec_type")
        if kind not in ("video", "audio"):
            continue
        piece = f"{kind}={float(st.get('duration') or 0):.2f}s"
        if kind == "video":
            piece += (f" r={st.get('r_frame_rate')} avg={st.get('avg_frame_rate')}"
                      f" frames={st.get('nb_read_frames') or st.get('nb_frames') or '?'}")
        bits.append(piece)
    return " ".join(bits)


def _picture_gap(path):
    """Seconds by which the audio stream outlasts the video stream of a
    rendered file (0 or less when the picture covers the sound), or None
    when either stream or its length is missing or the probe fails: a
    diagnostic gap must never be the thing that fails a render."""
    try:
        out = media.run(["ffprobe", "-v", "error", "-print_format", "json",
                         "-show_streams", path], timeout=60)
        streams = json.loads(out).get("streams", [])
    except Exception:
        return None

    def length(kind):
        for st in streams:
            if st.get("codec_type") == kind:
                try:
                    v = float(st.get("duration"))
                except (TypeError, ValueError):
                    return None
                return v if v > 0 else None
        return None
    video, audio = length("video"), length("audio")
    if video is None or audio is None:
        return None
    return round(audio - video, 3)


def fitted_window_share(edl, video, width, height, fps, duration):
    """Fraction of content frames exposing the fitted source's blurred margin."""
    if not video.get("width") or not video.get("height") or not fps or not duration:
        return None
    import numbers
    aspect = (width / height) * (video["height"] / video["width"])
    count = max(1, first_frame_at(duration, fps))
    zooms = (edl.get("effects") or {}).get("zooms") or []
    frame = edl.get("frame") or {}
    # Paint only opaque full-frame picture layers, in their actual stacking order.
    # A cover or source_blur layer fills the canvas whatever its `scale`
    # (render_edl sizes it to the frame and reads scale only for a PIP), so
    # scale never decides whether it hides the base picture's margin.
    ratios = [aspect if frame.get("mode") == "pad_blur" else None] * count
    for o in sorted(edl.get("overlays") or [], key=lambda o: o.get("z_index") or 0):
        if o.get("fit") not in {"cover", "source_blur"}:
            continue
        opacity = o.get("opacity")
        if opacity is not None and (not isinstance(opacity, numbers.Real) or opacity < .98):
            continue
        crop = o.get("source_crop") or [0, 0, 1, 1]
        ratio = aspect * (crop[3]-crop[1]) / (crop[2]-crop[0]) if o["fit"] == "source_blur" else None
        a = min(count, max(0, first_frame_at(o["start"], fps)))
        b = min(count, max(a, first_frame_at(o["start"] + o["duration_s"], fps)))
        ratios[a:b] = [ratio] * (b-a)
    windowed = 0
    for n, ratio in enumerate(ratios):
        if ratio is None:
            continue
        zoom, cx, cy = zoom_state_at(zooms, n/fps, duration)
        band = (1-min(ratio,1/ratio))/2
        left = (1-1/zoom)*(cy if ratio<1 else cx)
        windowed += left < band-.007 or left+1/zoom > 1-band+.007
    return windowed/count


def picture_qc(edl_json, index, out_path, out_info, variant, want_wm,
               wm_settings=None, src_shape=None, job_id=None, budget_s=None,
               src_path=None):
    """render_qc on a finished render, or None (a render never fails over
    its own review). The plan reads the EDL exactly as render_edl does
    (render_plan.canonical_program), on the output's own geometry;
    ``src_path`` (the source the render read) is where the faces inside
    picture cards are read."""
    try:
        import render_qc
        edl = validate_edl(strip_unknown_fx(
            render_plan.canonical_program(edl_json))[0], 1e9).model_dump()
        W, H = int(out_info["width"]), int(out_info["height"])
        fps = float(out_info.get("fps") or 30.0)
        src_w, src_h = (src_shape or (None, None))[:2]
        video = (index or {}).get("video") or {}
        anchor = None
        if want_wm:
            anchor = watermark_anchor_y(edl, src_w or video.get("width"),
                                        src_h or video.get("height"), W, H,
                                        wm_settings)
        plan_ = render_qc.plan(
            edl, index or {}, W=W, H=H, fps=fps,
            outro_s=outro_seconds(variant == "preview"), want_wm=bool(want_wm),
            wm_anchor_y=anchor, src_fps=video.get("fps"))
        res = render_qc.check(out_path, plan_,
                              budget_s=budget_s or render_qc.BUDGET_S,
                              src_path=src_path)
        if res and res.get("findings"):
            print(f"[render {job_id}] PICTURE QC {variant}: "
                  + "; ".join(f[:120] for f in res["findings"]), flush=True)
        return res
    except Exception as exc:
        print(f"[render {job_id}] picture QC skipped: {str(exc)[:200]}",
              flush=True)
        return None


def _picture_pixels(path):
    """Width x height of a file's picture, or None when it cannot be read."""
    try:
        info = media.probe(path)
        return int(info["width"]) * int(info["height"])
    except Exception:  # noqa: BLE001 — only picks how the check reads it
        return None


def _verify_render(edl_json, out_path, out_dur, job_id, variant,
                   src_path=None, src_dur=None):
    """Fail a render whose output is the wrong length or newly-black. The EDL
    gives the expected program duration, but keep spans may legitimately extend
    past the real source content (render_edl validates against the larger of
    src_dur / max keep end, and ffmpeg's trim truncates at real content end),
    so each keep end is clamped to the actual source duration before computing
    the expectation — otherwise a container whose metadata overstates its
    content would falsely fail forever. The black check only fails when the
    output is black where the SOURCE was not, so legitimately-black uploads
    (podcast audio over a black screen) render fine, and only when the picture is
    really missing: a dark picture, or a small one on a black canvas, is what
    the edit asked for (#2733). Raises media.MediaError on a real defect."""
    keep = edl_json["keep"]
    if src_dur:
        keep = [[s, min(e, src_dur)] for s, e in keep if s < src_dur]
        keep = keep or edl_json["keep"]     # never let clamping empty it out
    program = Timeline(keep, edl_json.get("inserts") or [],
                       edl_json.get("speed")).out_duration
    # Authored music can remain beyond this boundary in the workbench, but
    # rendered media is clamped to the program clock.
    tail = 0.0
    # The rendered file is the programme PLUS the branded end card. The
    # tolerance does not absorb it: 2.5s exceeds max(0.75s, 3%) for anything
    # under ~83s, so without this every short export fails verification and
    # retries forever.
    outro = outro_seconds(variant == "preview")
    expected = program + outro
    tol = max(config.RENDER_DURATION_TOLERANCE_S,
              config.RENDER_DURATION_TOLERANCE_FRAC * expected)
    if abs(out_dur - expected) > tol:
        # Name the stream before failing. "The render is the wrong length" was
        # all a user got, ten times in a row, while pressing Download — and it
        # was all WE got too, which is why the cause took a day of forensics to
        # narrow. Which stream is long (and by how many frames) separates the
        # three possible causes — a stretched picture clock, an audio tail that
        # outruns the programme, or a genuinely mis-built graph — in one line.
        print(f"[render {job_id}] LENGTH MISMATCH {variant}: "
              f"{_stream_report(out_path)} | expected {expected:.2f}s "
              f"(programme {program:.2f}s + outro {outro:.2f}s)", flush=True)
        raise RenderVerificationError(
            f"{variant} render duration check failed: output is "
            f"{out_dur:.2f}s but the edit is {expected:.2f}s "
            f"(tolerance {tol:.2f}s) — the render is the wrong length")
    gap = _picture_gap(out_path)
    if gap is not None and gap > tol:
        # The PICTURE must cover the sound. The length check above reads the
        # container, i.e. the longer stream, so a video stream that stopped
        # early passed it: a streamed input cut off mid-read looks like end
        # of file to ffmpeg, and on 22-25 Oct three delivered renders showed
        # no picture for their last 34-60 s (video 566.9 s against audio
        # 601.3 s; ticket render-video-ends-before-audio). Retryable on
        # purpose: a fresh read usually completes; if it fails again the job
        # fails and the outcome loop files it, never a silent broken export.
        print(f"[render {job_id}] PICTURE SHORT {variant}: "
              f"{_stream_report(out_path)} | gap {gap:.2f}s", flush=True)
        raise media.MediaError(
            f"{variant} render picture check failed: the video stream ends "
            f"{gap:.2f}s before the sound (tolerance {tol:.2f}s) — the "
            "picture was cut short")
    # Measure the PROGRAMME only. The end card is black by design, and the
    # source it is compared against has none, so counting it is pure
    # unmatched numerator in the out_black - src_black comparison below.
    # A programme under a second is one or two frames: no share to measure (job
    # 140344, a 0.08 s keep plus the card, failed its export as "100% black").
    prog_dur = max(0.1, out_dur - outro - tail)
    if prog_dur > 1.0:
        out_black = min(1.0, max(
            0.0, media.black_seconds(out_path, prog_dur,
                                     pixels=_picture_pixels(out_path))
            / prog_dur))
        if out_black > config.RENDER_BLACK_MAX_RATIO:
            # The output is mostly black — but that's only a DEFECT if the
            # source wasn't. Probe the source (once, only in this rare case).
            src_black = 0.0
            if src_path and src_dur and src_dur > 1.0:
                src_black = min(1.0, max(
                    0.0, media.black_seconds(src_path, src_dur) / src_dur))
            elif src_dur is None and out_black < 0.98:
                # Canvas program (no source to compare): a lyric/caption or dark
                # program can be legitimately black. Only a near-total black
                # frame is a real defect, so treat anything less as intended.
                src_black = out_black
            if out_black - src_black > config.RENDER_BLACK_MAX_RATIO:
                # Dark is not missing. p6669 v48 put a dark film in a small box
                # on a black canvas: drawn right, 90% dark, and the customer's
                # preview failed (#2733). Only frames with no picture at all
                # are a broken render.
                blank = min(1.0, max(0.0, media.black_seconds(
                    out_path, prog_dur, pixels=_picture_pixels(out_path),
                    blank=True) / prog_dur))
                if blank > config.RENDER_BLACK_MAX_RATIO:
                    raise media.MediaError(
                        f"{variant} render black-frame check failed: output is "
                        f"{100 * blank:.0f}% black vs {100 * src_black:.0f}% in "
                        "the source — the render looks broken")
                print(f"[render {job_id}] dark picture kept {variant}: "
                      f"{100 * out_black:.0f}% dark, {100 * blank:.0f}% blank",
                      flush=True)
    print(f"[render {job_id}] verified {variant}: {out_dur:.2f}s "
          f"(expected {expected:.2f}s)", flush=True)


def _caption_index_fp(edl_json, index):
    """Fingerprint of the inputs that decide from_transcript caption TEXT.

    from_transcript captions are burned from the index words at render time, and
    the index row is mutable (self-heal re-index, Deepgram heal, transcript
    edits all upsert it in place). The render cache is otherwise keyed only by
    (version, sha), so a version once rendered against an empty/old transcript
    was served forever — a re-render was a silent no-op and captions never
    updated. Mixing this fingerprint into the cache guard invalidates exactly
    those renders. Returns None when captions don't depend on the transcript, so
    caption-off and explicit-item renders keep the cheap (version, sha) cache.
    """
    caps = edl_json.get("captions")
    if not (isinstance(caps, dict) and caps.get("mode") == "from_transcript"):
        return None
    h = hashlib.sha256()
    h.update(b"caption-compiler:program-end-clamp-v1;")
    import script_words
    if script_words.caption_family(index.get("language")):
        h.update(b"caption-words:script-v2;")
    words = index.get("words") or []
    # Renders burned before split-token rejoining showed whisper's tails
    # ("-player", a lone "%"). Only transcripts that contain one change
    # their fingerprint, so every other caption render keeps its cache.
    if caplib.has_split_words(words):
        h.update(b"caption-words:rejoin-v1;")
    # Renders burned before a word whose midpoint a cut removed was kept for
    # its surviving SOUND (Timeline.kept_words rescue) left those words out.
    # Only programs where a word is rescued change their fingerprint (the
    # rescued words themselves are mixed in: a speech envelope added to the
    # index later can move them).
    if edl_json.get("keep") and words:
        try:
            rescued = caplib.rescued_words(index, Timeline(
                edl_json.get("keep") or [], edl_json.get("inserts") or [],
                edl_json.get("speed")))
        except Exception:  # noqa: BLE001 — the fingerprint never fails a render
            rescued = []
        if rescued:
            h.update(("caption-words:heard-v1:" + json.dumps(rescued) + ";")
                     .encode("utf-8"))
    for w in words:
        h.update(f"{w.get('w', '')}|{w.get('t0')}|{w.get('t1')};"
                 .encode("utf-8"))
    return h.hexdigest()[:16]


def _prune_source_cache(cache_dir, protect=None):
    """Bound the persistent executor cache by age, item size and total bytes.

    Cloud Run reuses an instance between unrelated customers.  That makes a
    source cache valuable, but it also means a huge file from the previous job
    can consume the scratch reservation of the next one. ``protect`` covers
    the narrow download/return window. Active jobs hold hardlinks in their own
    workdirs, so unlinking a cache-directory entry cannot invalidate an input
    between probe and ffmpeg open when the executor runs concurrent requests.
    """
    now = time.time()
    entries = []
    inflight_size = 0
    for fn in os.listdir(cache_dir):
        fp = os.path.join(cache_dir, fn)
        if fp == protect:
            continue
        try:
            st = os.stat(fp)
        except OSError:
            continue
        # A concurrent preview/check can be downloading this .part file.
        # Do not mistake every unfinished transfer for an abandoned one.
        # Recent transfers count as protected bytes; completed cache entries
        # give way first. Failed writers clean up their own partials below.
        if ".part" in fn and now - st.st_mtime <= 6 * 3600:
            inflight_size += st.st_size
            continue
        # Inclusive limits: an exactly-4-GiB source is still cacheable.
        if now - st.st_mtime > 6 * 3600 \
                or st.st_size > config.SOURCE_CACHE_MAX_ITEM_BYTES:
            try:
                os.remove(fp)
            except OSError:
                pass
            continue
        entries.append((st.st_mtime, st.st_size, fp))

    protected_size = 0
    if protect:
        try:
            protected_size = os.path.getsize(protect)
        except OSError:
            protected_size = 0
    total = inflight_size + protected_size + sum(size for _mtime, size, _fp in entries)
    for _mtime, size, fp in sorted(entries):
        if total <= config.SOURCE_CACHE_MAX_BYTES:
            break
        try:
            os.remove(fp)
            total -= size
        except OSError:
            pass


def _lease_cached_source(local, lease_dir, storage_key):
    """Hardlink a cache hit into a job workdir before returning it.

    Modal admits two render requests per container. A second request may prune
    the cache path after the first request probes it but before ffmpeg opens it.
    A hardlink gives the first job its own directory entry for the same inode:
    pruning can reclaim the cache name, while the bytes remain valid until the
    job's normal workdir cleanup. If a link cannot be made, callers fall back
    to an ordinary job-owned download instead of accepting the race.
    """
    if not lease_dir:
        return local
    try:
        os.makedirs(lease_dir, exist_ok=True)
        suffix = os.path.splitext(local)[1].lower()
        digest = hashlib.sha256(storage_key.encode()).hexdigest()[:32]
        leased = os.path.join(lease_dir, f"cached_{digest}{suffix}")
        try:
            os.link(local, leased)
        except FileExistsError:
            if os.path.getsize(leased) <= 0:
                return None
        return leased
    except OSError as exc:
        print(f"[render] source cache lease failed ({exc}) — "
              "downloading into the workdir", flush=True)
        return None


def _cached_source(storage_key):
    """A sha-keyed local copy of an IMMUTABLE storage object (proxies are
    content-addressed, originals/clean sources never change under a key), so
    the second and third render of an agent turn stop re-downloading the
    same file. Returns the shared cache path; production consumers immediately
    acquire it through ``_job_cached_source`` before passing it to ffmpeg.
    Falls back to None on any failure — the caller downloads into its workdir.

    Round 84: an agent turn typically renders 2-3 times (edit → check → fix
    → check); the source download was the fixed tax on every one of them.
    A copy the tools' media cache already holds is shared, not downloaded
    again (``_resident_source``).
    """
    try:
        cache_dir = media_cache.source_cache_dir()
        os.makedirs(cache_dir, exist_ok=True)
        _prune_source_cache(cache_dir)
        resident = _resident_source(storage_key)
        if resident:
            return resident
        local = media_cache.source_cache_path(storage_key)
        object_size = storage.object_bytes(storage_key)
        # Unknown-size objects take the ordinary workdir path, where the
        # download remains job-owned and is removed in finally.  Large files
        # do the same: caching them is precisely what starved the next final.
        if not object_size or object_size > config.SOURCE_CACHE_MAX_ITEM_BYTES:
            return None
        tmp = local + f".part{uuid.uuid4().hex[:6]}"
        try:
            storage.download_to(storage_key, tmp)
            os.replace(tmp, local)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        _prune_source_cache(cache_dir, protect=local)
        return local
    except Exception as e:
        print(f"[render] source cache miss-path failed ({e}) — "
              "downloading into the workdir", flush=True)
        return None


def _resident_source(storage_key):
    """The source-cache copy of an object this container already holds, or
    None — never a download.

    The tools' media cache (media_cache.lease, TMP_DIR/toolcache) keeps the
    same immutable objects under the same keys: a long film's proxy was held
    there and here as two inodes, each downloaded (898 MB twice on a
    59-minute film, 4 Dec 2026). Its complete copy is hardlinked in as this
    cache's entry, so the bytes live on disk once while each cache keeps its
    own name, LRU and caps. A copy above SOURCE_CACHE_MAX_ITEM_BYTES is not
    taken into this cache: its tool-cache path is returned for the job to
    lease directly. Any failure is a miss (the caller downloads as before).
    """
    try:
        local = media_cache.source_cache_path(storage_key)
        if os.path.exists(local) and os.path.getsize(local) > 0:
            os.utime(local, None)      # LRU touch
            return local
        peer = media_cache.tool_cache_path(storage_key)
        size = media_cache.complete_bytes(peer)
        if not size:
            return None
        if size > config.SOURCE_CACHE_MAX_ITEM_BYTES:
            return peer
        cache_dir = os.path.dirname(local)
        os.makedirs(cache_dir, exist_ok=True)
        if not media_cache.shared_copy(peer, local):
            return None
        os.utime(local, None)          # LRU touch (the shared inode)
        _prune_source_cache(cache_dir, protect=local)
        return local
    except Exception as e:  # noqa: BLE001 - a cache never fails a render
        print(f"[render] resident source check failed ({e}) — "
              "treated as a cache miss", flush=True)
        return None


def _job_cached_source(storage_key, workdir):
    """Acquire a cache path as a job-owned hardlink or refuse the cache hit."""
    local = _cached_source(storage_key)
    if not local:
        return None
    return _lease_cached_source(local, workdir, storage_key)


def _pending_original_aliases(edl_json, original, src_asset, src_local,
                              exists=None):
    """{original key: local proxy} whenever a preview renders from the proxy
    and the edit's windows name the project's own original.

    Tickets #1851-#1853/#1857 (p6329, 26 Nov): a slow link sent the upload
    proxy-first, and the Director's First cut drew 59 cutaway windows whose
    asset_key is the project's own original. The main source had already
    switched to the proxy, but every window fetched the original's key, which
    was still uploading: HeadObject 404 on the approval render, the proof and
    the user's preview.

    Ticket #77 (p6406, job 140821, 29 Nov): with the original landed, a draft
    preview of a 9:16 cut on a 1.29 GB 2160x3840 upload opened that 4K
    original over HTTPS once per cutaway window (six at once) beside the
    proxy main input; the decoders' frames exceeded the slot and the kernel
    OOM-killed the encode, so the agent stripped 27 overlays and the sound
    effects just to get a render. The proxy is the same footage on the same
    clock at the preview's size, so a preview's windows always read it;
    finals (src_asset is the original) still read the original.
    ``exists`` is kept for callers; the alias no longer depends on it.
    """
    if not original or not src_asset or not src_local:
        return {}
    key = original.get("storage_key")
    if not key or src_asset.get("storage_key") == key:
        return {}
    if not os.path.exists(src_local):      # a streamed proxy: nothing local
        return {}
    try:
        named = key in json.dumps(edl_json or {})
    except (TypeError, ValueError):
        named = False
    if not named:
        return {}
    return {key: src_local}


def _stream_cloudflare_source(asset):
    """Use sparse R2 ranged reads for long sources on Cloudflare.

    Generated Shorts share a multi-hour source while keeping only a few
    seconds. Parallel Containers downloading that proxy in full is pure
    startup tax; every consumer on this path is ffmpeg-family and already
    supports the presigned-URL fallback used for oversized workdirs.
    """
    return execution_inputs.executor_streams_source(asset)


def _fetch_into(workdir, key, tag):
    """Plain download into the job workdir — the fallback when the sha cache
    is unavailable. Raises on failure; callers decide how loud to be."""
    local = os.path.join(workdir, f"fetch_{tag}"
                         + os.path.splitext(key)[1].lower())
    storage.download_to(key, local)
    return local


def _reuse_picture_with_new_audio(previous, current, prev_asset, index,
                                  src_local, workdir, out_local, *, preview,
                                  progress_cb=None, cancelled_cb=None,
                                  asset_locals=None):
    """Reuse all encoded video when only the audio dependencies changed.

    Caller validates quality, source and renderer stamps. A duration change
    (including a music tail) refuses reuse; final packaging is never cut with
    -shortest, which could silently remove the end of an export.
    """
    if not render_plan.can_reuse_picture(previous, current):
        return None
    tl = Timeline(current.get("keep") or [], current.get("inserts") or [],
                  current.get("speed"))
    if abs(music_tail_ext(previous, tl.out_duration)
           - music_tail_ext(current, tl.out_duration)) > 1e-6:
        return None
    picture = _render_asset_source(prev_asset["storage_key"], "picture", 0,
                                   workdir)
    track = os.path.join(workdir, "replacement-audio.m4a")
    duration = render_edl(current, index, src_local, track, workdir,
                          preview=preview, audio_only=True,
                          progress_cb=progress_cb, cancelled_cb=cancelled_cb,
                          asset_locals=asset_locals)
    if abs(float(prev_asset.get("duration_s") or 0) - duration) > 0.08:
        return None
    media.run(["ffmpeg", "-y", "-i", picture, "-i", track,
               "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
               "-movflags", "+faststart", out_local],
              timeout=_render_ffmpeg_timeout(preview, duration),
              cancelled_cb=cancelled_cb)
    return media.duration_of(out_local)


def _composition_geometry(edl, src_local, preview):
    if is_canvas_program(edl):
        info = edl["canvas"]
        W, H = info["width"], info["height"]
    else:
        info = media.probe(src_local)
        W, H = frame_dims(info["width"], info["height"],
                          (edl.get("frame") or {}).get("ratio"), delivery=not preview or (_FIRST_CUT_ORIGINAL.get() and _PREVIEW_QUALITY.get() == "approval"))
    fps = max(1., min(float(info.get("fps") or 30.), 60.))
    return preview_geometry(W, H, fps) if preview else (W, H, fps)


def _same_preview_frame(asset, edl, src_local):
    """Would a preview of ``edl`` now be drawn on ``asset``'s frame? Splicing
    onto, or reusing the picture of, a render of another size would ship a file
    of two sizes or the wrong one: an account that paid since, or a render from
    before the approval box. A row with no size stays compatible."""
    width, height = (asset or {}).get("width"), (asset or {}).get("height")
    if not width or not height:
        return True
    W, H, _fps = _composition_geometry(edl, src_local, True)
    return (int(width), int(height)) == (int(W), int(H))


def _main_video_reads(edl, tl):
    """[(a, b)] output spans of every video decoder a main-source render
    opens besides the main source: video inserts and video overlays."""
    inserts = edl.get("inserts") or []
    video = {i.get("id") for i in inserts if i.get("kind") == "video"}
    spans = [tuple(w) for iid, w in timeline_mod.insert_windows(
        inserts, tl).items() if iid in video]
    for o in edl.get("overlays") or []:
        if o.get("kind") == "video":
            s = float(o.get("start") or 0.0)
            spans.append((s, s + float(o.get("duration_s") or 0.0)))
    return spans


def _continuable_clips(edl, tl):
    """{insert id: (a, b)} output spans of the video inserts two windows of a
    final may share: nothing in them runs on the clip's own clock."""
    inserts = edl.get("inserts") or []
    plain = {i.get("id") for i in inserts if i.get("kind") == "video"
             and not any(i.get(k) for k in ("motion", "motion_motif", "hold"))}
    return {iid: (float(w[0]), float(w[1])) for iid, w in
            timeline_mod.insert_windows(inserts, tl).items() if iid in plain}


def _continue_cut_clip(edl, window, clip_at, w0, fps, workdir, asset_locals):
    """A window that opens inside a clip carries it on from the very next
    source frame (render_plan.continue_source)."""
    for item in window.get("inserts") or []:
        a, b = clip_at.get(item.get("id")) or (w0, w0)
        if not a + 0.5 / fps < w0 < b - 0.5 / fps:
            continue
        whole = next(i for i in edl["inserts"] if i.get("id") == item["id"])
        start = render_plan.continue_source(
            whole.get("source_start_s") or 0.0,
            round(w0 * fps) - first_frame_at(a, fps), fps,
            item.get("rate") or 1.0,
            _render_probe(_render_asset_source(
                item["asset_key"], "insert", 0, workdir, asset_locals)))
        if start is not None:
            item["source_start_s"] = start


def _render_at_once(tasks, stopped, report, workers=None):
    """Run render tasks side by side, at most ``workers`` at a time, and
    return their results in order. The first failure sets ``stopped``, which
    ends the others, and is raised."""
    from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
    from contextvars import copy_context
    with ThreadPoolExecutor(max_workers=workers or len(tasks),
                            thread_name_prefix="render-section") as pool:
        futures = [pool.submit(copy_context().run, t) for t in tasks]
        try:
            pending = set(futures)
            while pending:
                finished, pending = wait(pending, timeout=1.0,
                                         return_when=FIRST_EXCEPTION)
                for f in finished:
                    f.result()
                report()
        except BaseException:
            stopped.set()
            raise
        return [f.result() for f in futures]


def _parallel_sections(preview=False):
    """How many picture sections this machine's memory holds at once."""
    import resource_usage
    draft = preview and _PREVIEW_QUALITY.get() != "approval"
    sections = max(1, int(config.PARALLEL_PREVIEW_SECTIONS if preview
                          else config.PARALLEL_FINAL_SECTIONS))
    each = (config.PARALLEL_DRAFT_SECTION_MIB if draft
            else config.PARALLEL_FINAL_SECTION_MIB)
    limit = resource_usage.snapshot().get("container_memory_limit_mib")
    if limit:
        sections = min(sections, max(1, int(float(limit) // max(1, each))))
    return sections


def _windowed_fx(items):
    """Does every effect draw the same frames in a window as in the whole
    programme? A transition reads only the frames either side of its cut,
    and no window is cut inside one (stitch._item_windows). The two styles
    that need a pass over the footage first keep the single graph."""
    return all(isinstance(i, dict) and i.get("stage") == "junction"
               and i.get("type") == "junction"
               and i.get("style") not in ("matte_cut", "datamosh")
               for i in items or [])


def _parallel_windows(edl, tl, geometry, info, reads, blocked,
                      preview=False):
    """Output windows of a long render to draw a few at a time, or None: from
    PARALLEL_FINAL_MIN_S for a large picture, PARALLEL_FINAL_LONG_S for any,
    PARALLEL_PREVIEW_MIN_S for a preview. A programme of many pieces gets more
    windows than run at once (PARALLEL_WINDOW_PIECES): ffmpeg looks through
    every filter of a graph at each step, so its cost per frame grows with
    the number of cuts in the graph (#2494).

    Only programmes a window reproduces exactly: nothing whose look runs on
    the whole programme's clock or reads another moment's frames. The rest
    keep the single graph."""
    W, H, fps = geometry
    fx = edl.get("effects") or {}
    large = float(W) * float(H) >= config.FINAL_LARGE_PIXELS
    if tl.out_duration < (config.PARALLEL_PREVIEW_MIN_S if preview
                          else config.PARALLEL_FINAL_MIN_S if large
                          else config.PARALLEL_FINAL_LONG_S):
        return None
    origin = (None if info.get("vfr") or info.get("video_start") is None
              else float(info["video_start"])
              - float(info.get("format_start") or 0.0))
    if (origin is None or media.picture_lead(info)
            or abs(float(info.get("fps") or 0.0) - fps) > 0.01
            or not edl.get("keep") or edl.get("canvas")
            or edl.get("patches") or not _windowed_fx(edl.get("fx"))
            or any(fx.get(k) for k in ("key", "stylize", "custom",
                                       "frame_shifts", "screen_frame"))
            or any(t.get("behind") for t in edl.get("texts") or [])
            or any(o.get("screen") for o in edl.get("overlays") or [])
            or stitch._behind_motion(edl) or stitch._footage_composite(edl)):
        return None
    sections = min(_parallel_sections(preview),
                   max(1, config.BOUNDED_MAIN_WINDOW_READS - len(reads)))
    sections = max(sections, math.ceil(
        len(tl.segs) / max(1, config.PARALLEL_WINDOW_PIECES)))

    def first(t):
        # the first source frame a trim starting at t shows
        return math.ceil((t - origin) * fps - 1e-3)

    def seamless(frame):
        # Both windows write this cut as one source time in milliseconds
        # (stitch.window_edl). It must fall on or just before the frame the
        # whole programme shows there: past it, the second window would open
        # a frame late and every frame after it would run one early.
        t = frame / fps
        src = tl.out_to_src(t)
        if src is None or any(a - 0.5 / fps < t < b + 0.5 / fps
                              for a, b in reads):
            return False
        for (s, e), pieces, off, length in zip(
                tl.segs, tl.pieces, tl.offsets, tl.seg_out_len):
            if off + 1.0 < t < off + length - 1.0:
                # a block opens on the frame block_clock gives it
                shown = first(s) + frame - first_frame_at(off, fps)
                early = src - round(src, 3)
                return (len(pieces) == 1 and abs(pieces[0][2] - 1.0) < 1e-9
                        and (abs(early) < 1e-6 or early > 2e-5)
                        and first(round(src, 3)) == shown)
        return False

    return render_plan.parallel_windows(
        tl.out_duration, fps, sections, blocked, seamless)


def _bounded_main_program(edl_dict, edl, tl, index, src_path, out_path,
                          workdir, geometry, progress_cb=None, want_wm=False,
                          wm_settings=None, cancelled_cb=None,
                          patch_locals=None, cap_ass_override=None,
                          suppress_outro=False, asset_locals=None, info=None,
                          preview=False):
    """Render a final with many video reads picture-window by window, the
    audio once over the whole program, and join them. Returns the output
    duration, or None to render the ordinary single graph.

    A long final or preview with few reads renders a few windows at the same
    time instead (_parallel_windows): one graph leaves cores idle.

    Every piece is the same EDL cut by stitch.window_edl (the stitched
    previews' and changed-section proofs' windowing), rendered at final
    quality; captions burn from the whole program's ASS shifted to the piece;
    the audio is the identical graph pruned to sound (audio_only), so the
    mix, the leveler and the mastering are the whole programme's."""
    reads = _main_video_reads(edl, tl)
    parallel = len(reads) + 1 <= config.BOUNDED_MAIN_MAX_READS
    if parallel and (info is None
                     or tl.out_duration < config.PARALLEL_FINAL_MIN_S):
        return None
    if preview and not parallel:
        return None
    dur = tl.out_duration
    if motion_captions.look_of(edl) or music_tail_ext(edl, dur):
        return None
    W, H, fps = geometry
    fx = edl.get("effects") or {}
    blocked = [(a, b) for a, b, _k in stitch._item_windows(edl, tl, dur)]
    n_items = len(blocked)
    tr = fx.get("transition") or None
    if tr:
        blocks = timeline_mod.program_blocks(edl)
        zd = float(tr.get("duration_s") or 0.5) + 0.2
        for k in transition_junctions(edl, index, n_blocks=len(blocks)):
            if 0 <= k < len(blocks) - 1:
                t = blocks[k]["out_end"]
                blocked.append((t - zd, t + zd))
    fi, fo = float(fx.get("fade_in_s") or 0.0), float(fx.get("fade_out_s") or 0.0)
    if fi > 0:
        blocked.append((0.0, fi + 0.3))
    if fo > 0:
        blocked.append((dur - fo - 0.3, dur))
    clip_at = {}
    if parallel:
        windows = _parallel_windows(edl, tl, geometry, info, reads, blocked,
                                    preview)
    else:
        clip_at = _continuable_clips(edl, tl)
        tight = blocked[n_items:] + [
            (a, b) for a, b, _k in stitch._item_windows(
                edl, tl, dur, junction_pad_s=0.0)]
        windows = render_plan.bounded_windows(
            dur, fps, reads, blocked, config.BOUNDED_MAIN_WINDOW_READS,
            inner=render_plan.inner_cut_spans(clip_at.values(), tight, fps))
    if not windows:
        return None
    at_once = min(len(windows), _parallel_sections(preview),
                  max(1, config.BOUNDED_MAIN_WINDOW_READS - len(reads)))
    print(f"[render] long {'preview' if preview else 'final'}: {len(windows)} "
          f"picture sections, {at_once} at once"
          if parallel else
          f"[render] bounded final: {len(reads) + 1} video reads in "
          f"{len(windows)} windows of at most "
          f"{config.BOUNDED_MAIN_WINDOW_READS}", flush=True)
    if cap_ass_override is not None:
        cap = cap_ass_override or ""
    elif edl.get("captions"):
        motion_layer.fill_footprints(edl, W, H, fps, index=index, tl=tl)
        cap = caplib.build_ass(edl, index, tl,
                               os.path.join(workdir, "bounded_cap.ass"),
                               play_res=(W, H)) or ""
    else:
        cap = ""
    # A size target is the whole film's: every piece encodes under the rate
    # the whole programme would, never the whole budget on each piece.
    outro_total = 0.0 if suppress_outro else outro_seconds(preview)
    kbps = None if preview else export_video_kbps(edl, program_render_s(tl, fps) + outro_total)
    stage = os.path.join(workdir, "bounded_" + uuid.uuid4().hex[:12])
    os.makedirs(stage)
    unlike = _unlike_pictures(edl, info, stage, asset_locals)
    last = len(windows) - 1
    done = [0.0] * len(windows)          # seconds each window has rendered
    stopped = threading.Event()

    def ended():
        return stopped.is_set() or bool(cancelled_cb and cancelled_cb())

    def report():
        if progress_cb:
            progress_cb(0.9 * sum(done) / max(dur, 1e-6))

    def picture(i):
        a, b = windows[i]
        if ended():
            raise dbx.JobLeaseLost("Bounded final execution lease ended")
        # windows rendered at once never share a scratch file
        room = os.path.join(stage, f"window_{i}") if parallel else stage
        os.makedirs(room, exist_ok=True)
        window = stitch.window_edl(edl, tl, a, b, fps=fps,
                                   render_fragment=True)
        _continue_cut_clip(edl, window, clip_at, a, fps, room, asset_locals)
        if not window.get("keep") and window.get("inserts") \
                and not window.get("canvas"):
            window["canvas"] = dict(width=int(W), height=int(H),
                                    fps=float(fps), bg_color="#000000")
            window["frame"] = None
            window["volume"] = []
        if not window.get("keep") and window.get("inserts"):
            window["inserts"] = render_plan.fold_subframe_clips(
                window["inserts"], fps)
        wfx = dict(window.get("effects") or {})
        if i == 0:
            wfx["fade_in_s"] = fx.get("fade_in_s")
        if i == last:
            wfx["fade_out_s"] = fx.get("fade_out_s")
        window["effects"] = wfx
        if kbps:
            window["export"] = {"video_kbps": int(kbps), "max_size_mb": None}
        piece = os.path.join(stage, f"piece_{i}.mp4")

        def progress(f):
            done[i] = f * (b - a)
            if not parallel:             # the job's own thread reports
                report()
        got = render_edl(window, index, src_path, piece, room, preview,
                         progress_cb=progress, want_wm=want_wm,
                         wm_settings=wm_settings, cancelled_cb=ended,
                         patch_locals=patch_locals, cap_ass_override=cap,
                         cap_burn_offset=(a if cap else None),
                         suppress_outro=(suppress_outro or i != last),
                         render_fragment=True, discard_audio=True,
                         asset_locals=asset_locals,
                         program_edges=(i == 0, i == last),
                         join_window="unlike" if unlike else "alike")
        want = (b - a) + (outro_total if i == last else 0.0)
        if abs(got - want) > max(0.15, 2.0 / fps):
            raise RenderVerificationError(
                f"bounded final piece {i} rendered {got:.2f}s, expected "
                f"{want:.2f}s")
        done[i] = b - a
        return piece

    audio = os.path.join(stage, "audio.m4a")

    def sound():
        render_edl(edl_dict, index, src_path, audio, stage, preview,
                   want_wm=False, cancelled_cb=ended,
                   patch_locals=patch_locals, cap_ass_override="",
                   suppress_outro=suppress_outro, audio_only=True,
                   asset_locals=asset_locals)

    # what the windows drew of each effect is the film's report: the sound
    # pass plans the same effects again without drawing them
    def noted(task):
        rows = []
        token = fxgraph.collect(rows)
        try:
            return task(), rows
        finally:
            fxgraph.stop_collecting(token)

    if parallel:
        try:
            _silent, *shown = _render_at_once(
                [lambda: noted(sound)]
                + [lambda i=i: noted(lambda: picture(i))
                   for i in range(len(windows))],
                stopped, report, workers=at_once + 1)
        except Exception as exc:  # noqa: BLE001 - the single graph follows
            shutil.rmtree(stage, ignore_errors=True)
            if isinstance(exc, dbx.JobLeaseLost) or (
                    cancelled_cb and cancelled_cb()):
                raise
            print(f"[render] sections failed ({str(exc)[-300:]}) - "
                  "one graph instead", flush=True)
            return None
        pieces = [piece for piece, _rows in shown]
        fxgraph.report([row for _piece, rows in shown for row in rows])
    else:
        pieces, drawn = noted(
            lambda: [picture(i) for i in range(len(windows))])
        sound()
        fxgraph.report(drawn)
    joined = os.path.join(stage, "picture.mp4")
    listing = os.path.join(stage, "pieces.txt")
    with open(listing, "w", encoding="utf-8") as fh:
        for (a, b), piece in zip(windows, pieces):
            # each window's own frames place the next one, not its sound
            fh.write(f"file '{piece}'\n"
                     f"duration {round((b - a) * fps) / fps:.6f}\n")
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
               "-i", listing, "-map", "0:v:0", "-c", "copy",
               "-video_track_timescale", "90000", joined],
              timeout=900, cancelled_cb=cancelled_cb)
    expected = program_render_s(tl, fps) + outro_total
    media.run(["ffmpeg", "-y", "-v", "error", "-i", joined, "-i", audio,
               "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
               "-t", f"{expected:.3f}", "-movflags", "+faststart", out_path],
              timeout=900, cancelled_cb=cancelled_cb)
    shutil.rmtree(stage, ignore_errors=True)
    _require_whole_picture(out_path, expected)
    if progress_cb:
        progress_cb(1.0)
    return media.duration_of(out_path)


def _stitch_window(edl, tl, a, b, geometry):
    window = stitch.window_edl(edl, tl, a, b, fps=geometry[2])
    if not window.get("keep") and window.get("inserts") and not window.get("canvas"):
        W, H, fps = geometry
        window["canvas"] = dict(width=int(W), height=int(H), fps=float(fps), bg_color="#000000")
    return window


def _timeline_stitch(job_id, prev_edl, new_edl, tl_prev, tl_new, index,
                     src_local, workdir, patch_locals, out_path, prev_asset,
                     duration, preview=True):
    """Timeline-mode stitch (round 97): the edit users make MOST — a trim, a
    cut, a splice, a music change — used to force the full re-render every
    time (round 96c: 134-206s per preview, 13 times in one real session).
    Here the new program is matched span-by-span against the previous
    preview (stitch.plan_timeline), matched spans stream-copy FROM THEIR OLD
    POSITION, only genuinely-changed seconds re-encode, and the audio track
    is rebuilt whole through the pruned render graph (audio cannot be
    spliced; rebuilding it costs seconds). Returns the output duration or
    None — the caller then runs the full render, which is always correct."""
    dur_out = tl_new.out_duration
    if preview and outro_seconds(True) > 0:
        return None                    # previews with an end card: rare, out
    if motion_captions.look_of(new_edl) or motion_captions.look_of(prev_edl):
        return None                    # browser captions regroup per window
    if is_canvas_program(new_edl) != is_canvas_program(prev_edl):
        return None
    if music_tail_ext(new_edl, dur_out) or music_tail_ext(prev_edl, tl_prev.out_duration):
        return None
    if not preview and outro_seconds(False) and abs(tl_prev.out_duration-dur_out) > .001:
        return None
    W, H, fps = _composition_geometry(new_edl, src_local, preview)
    # Both programs place their captions clear of the graphics' footprints
    # (worker/caption_carry.py), measured once per composition.
    motion_layer.fill_footprints(new_edl, W, H, fps, index=index, tl=tl_new)
    motion_layer.fill_footprints(prev_edl, W, H, fps, index=index, tl=tl_prev)

    # Both programs' burned captions, with payloads: plan_timeline PAIRS the
    # events modulo each run's shift and re-encodes any span where the two
    # programs would not burn the same picture. Never assumed — checked.
    cap_new = caplib.build_ass(new_edl, index, tl_new,
                               os.path.join(workdir, "stitch_cap.ass"),
                               play_res=(W, H))
    cap_prev = caplib.build_ass(prev_edl, index, tl_prev,
                                os.path.join(workdir, "stitch_cap_prev.ass"),
                                play_res=(W, H))
    ev_new = stitch.ass_events(cap_new, with_payload=True) if cap_new else []
    ev_prev = stitch.ass_events(cap_prev, with_payload=True) \
        if cap_prev else []

    windows, runs, why = stitch.plan_timeline(
        prev_edl, new_edl, tl_prev, tl_new, dur_out,
        cap_events_prev=ev_prev, cap_events_new=ev_new)
    if windows is None:
        print(f"[render {job_id}] stitch(timeline): full render ({why})",
              flush=True)
        return None

    item_spans = [(a, b) for a, b, _k in
                  stitch._item_windows(new_edl, tl_new, duration)]
    item_spans += list(timeline_mod.insert_windows(
        new_edl.get("inserts") or [], tl_new).values())
    fx = new_edl.get("effects") or {}
    junction_zones = []
    tr = fx.get("transition") or None
    if tr:
        blocks = timeline_mod.program_blocks(new_edl)
        juncs = transition_junctions(new_edl, index, n_blocks=len(blocks))
        zd = float(tr.get("duration_s") or 0.5) + 0.2
        for k in juncs:
            if 0 <= k < len(blocks) - 1:
                t = blocks[k]["out_end"]
                junction_zones.append((t - zd, t + zd))
    fades = []
    fi = float(fx.get("fade_in_s") or 0.0)
    fo = float(fx.get("fade_out_s") or 0.0)
    if fi > 0:
        fades.append((0.0, fi + 0.3))
    if fo > 0:
        fades.append((dur_out - fo - 0.3, dur_out))

    expanded = stitch.expand(windows, item_spans, [], [], fades, dur_out)
    if expanded is None:
        print(f"[render {job_id}] stitch(timeline): full render (windows "
              "would not settle)", flush=True)
        return None

    prev_local = _job_cached_source(prev_asset["storage_key"], workdir)
    if not prev_local:
        prev_local = _fetch_into(workdir, prev_asset["storage_key"], "prevpv")
    kfs = stitch.keyframe_times(prev_local)
    runs = stitch.carve_runs(runs, [(a, b) for a, b in expanded])
    parts = stitch.snap_parts(expanded, runs, kfs, dur_out,
                              item_spans + junction_zones, [])
    if parts is None:
        print(f"[render {job_id}] stitch(timeline): full render (snap gave "
              "up)", flush=True)
        return None

    # A final's last unchanged run includes the already verified brand card.
    # Never cut/copy the card at an arbitrary non-keyframe boundary, or omit
    # it when the changed window reaches the programme's end.
    if not preview and outro_seconds(False):
        if not parts or parts[-1][0] != "copy" or abs(parts[-1][3]) > .001:
            return None
        k, a, b, offset = parts[-1]
        # ...and that run must hold the whole dissolve into the card (the
        # programme's last outro_join_frames): a re-encoded window renders
        # without the card, so one reaching into the dissolve would cut its
        # undissolved frames against the copied card.
        if a > dur_out - (outro_join_frames(fps, dur_out) + 1) / fps:
            return None
        parts[-1] = (k, a, b + outro_seconds(False), offset)
        dur_out += outro_seconds(False)

    pinfo = media.probe(prev_local)
    pieces = []
    for i, part in enumerate(parts):
        if part[0] != "win":
            continue
        _k, a, b = part
        wedl = _stitch_window(new_edl, tl_new, a, b, (W, H, fps))
        piece = os.path.join(workdir, f"stitch_tp_{i}.mp4")
        pdur = render_edl(wedl, index, src_local, piece, workdir,
                          preview=preview, want_wm=False,
                          patch_locals=patch_locals,
                          cap_ass_override=(cap_new or ""),
                          cap_burn_offset=(a if cap_new else None),
                          suppress_outro=True, render_fragment=True,
                          discard_audio=True)
        if abs(pdur - (b - a)) > max(0.15, 2.0 / fps):
            print(f"[render {job_id}] stitch(timeline): full render (piece "
                  f"{i} came out {pdur:.3f}s for a {b - a:.3f}s window)",
                  flush=True)
            return None
        pi = media.probe(piece)
        if (pi["width"], pi["height"]) != (pinfo["width"], pinfo["height"]):
            print(f"[render {job_id}] stitch(timeline): full render (piece "
                  f"is {pi['width']}x{pi['height']}, previous preview is "
                  f"{pinfo['width']}x{pinfo['height']})", flush=True)
            return None
        pieces.append(piece)

    audio_path = os.path.join(workdir, "stitch_audio.m4a")
    render_edl(new_edl, index, src_local, audio_path, workdir,
               preview=preview, want_wm=False, patch_locals=patch_locals,
               cap_ass_override="", suppress_outro=preview, audio_only=True)

    out_dur = stitch.assemble_offset(prev_local, parts, pieces, audio_path,
                                     dur_out, workdir, out_path)
    total_re = sum(b - a for _k, a, b in
                   [p for p in parts if p[0] == "win"])
    n_copy = sum(1 for p in parts if p[0] == "copy")
    print(f"[render {job_id}] STITCHED preview (timeline): re-encoded "
          f"{total_re:.1f}s of {dur_out:.1f}s across {len(pieces)} "
          f"window(s), {n_copy} span(s) stream-copied at their old "
          "positions, audio rebuilt", flush=True)
    return out_dur


def _caption_change_windows(prev_edl, tl_prev, full_cap, index, workdir, W, H,
                            fps, out_duration):
    """Window-mode stitch: [[a, b]] spans of the program where the previous
    program burned other captions than ``full_cap`` (the new program's ASS).

    A changed graphic or text can change captions OUTSIDE its own window:
    word-level muting hands a graphic the words said just before it, and a
    dropped word regroups the caption card it sat in. The copied stretches
    carry the previous program's captions, so every event the two programs
    do not burn alike re-encodes too (timeline mode checks the same way)."""
    if not prev_edl.get("captions") and not full_cap:
        return []
    motion_layer.fill_footprints(prev_edl, W, H, fps, index=index, tl=tl_prev)
    prev_cap = caplib.build_ass(prev_edl, index, tl_prev,
                                os.path.join(workdir, "stitch_cap_prev.ass"),
                                play_res=(W, H)) if prev_edl.get("captions") else None
    ev_new = stitch.ass_events(full_cap, with_payload=True) if full_cap else []
    ev_prev = stitch.ass_events(prev_cap, with_payload=True) if prev_cap else []
    return [[max(0.0, a), min(out_duration, b)]
            for a, b in stitch.caption_mismatch_spans(
                [(0.0, out_duration, 0.0)], ev_prev, ev_new, out_duration)
            if min(out_duration, b) > max(0.0, a)]


def _stitched_preview(job_id, new_row, prev_row, prev_asset, index,
                      src_local, workdir, patch_locals, out_path, preview=True):
    """Try to build this preview by re-encoding only the changed windows and
    stream-copying the rest from the previous preview (round 93 — see
    worker/stitch.py). Returns the output duration, or None for ANY reason
    at all — the caller then runs the ordinary full render, which is always
    correct. Never raises."""
    try:
        # Both EDLs go through TODAY'S validator first: a version stored
        # before a schema field existed lacks keys a fresh dump carries with
        # defaults, and that read as a "structural change" on the very first
        # prod attempt (v192, stored in July, vs v193). Validation is what
        # the renderer does to both anyway.
        duration0 = float((index.get("video") or {}).get("duration") or 0.0)
        new_edl = validate_edl(
            new_row["json"],
            max(duration0, max(
                (float(e) for _s, e in
                 (new_row["json"].get("keep") or [])), default=0.0))
        ).model_dump()
        prev_edl = validate_edl(
            prev_row["json"],
            max(duration0, max(
                (float(e) for _s, e in
                 (prev_row["json"].get("keep") or [])), default=0.0))
        ).model_dump()
        if motion_captions.look_of(new_edl) or motion_captions.look_of(prev_edl):
            # Browser-drawn captions are a single program-wide track; a piece
            # would otherwise burn libass captions in their place.
            print(f"[render {job_id}] stitch: full render (motion captions)",
                  flush=True)
            return None
        tl_new = Timeline(new_edl["keep"], new_edl.get("inserts") or [],
                          new_edl.get("speed") or [])
        tl_prev = Timeline(prev_edl["keep"], prev_edl.get("inserts") or [],
                           prev_edl.get("speed") or [])
        duration = float((index.get("video") or {}).get("duration") or 0.0)
        windows, why = stitch.plan(prev_edl, new_edl, tl_prev, tl_new,
                                   duration, tl_new.out_duration)
        if windows is None:
            # Round 97: the refusal that used to end here IS the churn case —
            # a trim, a cut, a music change. Timeline mode handles those by
            # matching content across the two programs and copying it from
            # its old position; anything it cannot prove safe still falls
            # through to the full render.
            out2 = _timeline_stitch(job_id, prev_edl, new_edl, tl_prev,
                                    tl_new, index, src_local, workdir,
                                    patch_locals, out_path, prev_asset,
                                    duration, preview=preview)
            if out2 is None:
                print(f"[render {job_id}] stitch: full render ({why})",
                      flush=True)
            return out2

        W, H, fps = _composition_geometry(new_edl, src_local, preview)

        # Zones a window boundary must never land in: every item span (old
        # and new), every caption event, every junction's transition zone,
        # and the program's fade ends (those refuse stitching outright).
        item_spans = [(a, b) for a, b, _k in
                      stitch._item_windows(prev_edl, tl_prev, duration)
                      + stitch._item_windows(new_edl, tl_new, duration)]
        # Inserted clips are containment zones too: a window boundary inside
        # one would make the piece re-play the insert from its start.
        item_spans += list(timeline_mod.insert_windows(
            new_edl.get("inserts") or [], tl_new).values())
        motion_layer.fill_footprints(new_edl, W, H, fps, index=index, tl=tl_new)
        full_cap = caplib.build_ass(new_edl, index, tl_new,
                                    os.path.join(workdir, "stitch_cap.ass"),
                                    play_res=(W, H))
        windows = list(windows) + _caption_change_windows(
            prev_edl, tl_prev, full_cap, index, workdir, W, H, fps,
            tl_new.out_duration)
        fx = new_edl.get("effects") or {}
        junction_zones = []
        tr = fx.get("transition") or None
        if tr:
            blocks = timeline_mod.program_blocks(new_edl)
            juncs = transition_junctions(new_edl, index,
                                         n_blocks=len(blocks))
            d = float(tr.get("duration_s") or 0.5) + 0.2
            for k in juncs:
                if 0 <= k < len(blocks) - 1:
                    t = blocks[k]["out_end"]
                    junction_zones.append((t - d, t + d))
        fades = []
        fi = float(fx.get("fade_in_s") or 0.0)
        fo = float(fx.get("fade_out_s") or 0.0)
        if fi > 0:
            fades.append((0.0, fi + 0.3))
        if fo > 0:
            fades.append((tl_new.out_duration - fo - 0.3,
                          tl_new.out_duration))
        # Items must be CONTAINED (they are carried whole into the windowed
        # EDL); caption events and junction zones only need window BOUNDARIES
        # kept out of them, which the keyframe snap enforces below — feeding
        # them to the expansion made densely-captioned projects (a caption
        # event every second) balloon past the coverage cap and never stitch.
        expanded = stitch.expand(windows, item_spans, [], [],
                                 fades, tl_new.out_duration)
        if expanded is None:
            print(f"[render {job_id}] stitch: full render (windows would "
                  "not settle)", flush=True)
            return None

        prev_local = _job_cached_source(prev_asset["storage_key"], workdir)
        if not prev_local:
            prev_local = _fetch_into(workdir, prev_asset["storage_key"],
                                     "prevpv")
        file_dur = media.duration_of(prev_local)
        # Caption events impose NO boundary constraint at all: pieces burn
        # from the full-program ASS at full-program timestamps (see
        # cap_burn_offset in build_filtergraph), so an event mid-display at
        # a boundary renders exactly as the full render would — animation
        # and karaoke included. Attempts 2-4 on a dynamic-caption project
        # proved no boundary policy can dodge events that tile the whole
        # program; timestamp-true burning removes the problem instead.
        kfs = stitch.keyframe_times(prev_local)
        snapped = stitch.snap_windows(
            expanded, kfs, file_dur,
            forbidden=item_spans + junction_zones)
        if snapped is None:
            print(f"[render {job_id}] stitch: full render (keyframe snap "
                  "gave up)", flush=True)
            return None

        # A window suppresses the card; never copy a final with its ending
        # missing when a keyframe snap extends a patch into that card — nor
        # into the dissolve before it (the programme's last
        # outro_join_frames, drawn with the card's head).
        edge = tl_new.out_duration
        if outro_seconds(preview):
            edge -= (outro_join_frames(fps, edge) + 1) / fps
        if any(b > edge + .001 for a, b in snapped):
            return None
        pieces = []
        for i, (a, b) in enumerate(snapped):
            wedl = _stitch_window(new_edl, tl_new, a, b, (W, H, fps))
            piece = os.path.join(workdir, f"stitch_piece_{i}.mp4")
            pdur = render_edl(wedl, index, src_local, piece, workdir,
                              preview=preview, want_wm=False,
                              patch_locals=patch_locals,
                              cap_ass_override=(full_cap or ""),
                              cap_burn_offset=(a if full_cap else None),
                              suppress_outro=True, render_fragment=True,
                              discard_audio=True)
            if abs(pdur - (b - a)) > max(0.15, 2.0 / fps):
                print(f"[render {job_id}] stitch: full render (piece {i} "
                      f"came out {pdur:.3f}s for a {b - a:.3f}s window)",
                      flush=True)
                return None
            pi, old = media.probe(piece), media.probe(prev_local)
            if (pi["width"], pi["height"], round(float(pi["fps"]), 3)) != (
                    old["width"], old["height"], round(float(old["fps"]), 3)):
                return None
            pieces.append(piece)

        out_dur = stitch.assemble(prev_local, pieces, snapped, file_dur,
                                  workdir, out_path)
        total_re = sum(b - a for a, b in snapped)
        print(f"[render {job_id}] STITCHED preview: re-encoded "
              f"{total_re:.1f}s of {file_dur:.1f}s across "
              f"{len(snapped)} window(s), rest stream-copied from "
              f"v{prev_row['version']}", flush=True)
        return out_dur
    except Exception as e:
        print(f"[render {job_id}] stitch failed ({str(e)[:200]}) — running "
              "the full render", flush=True)
        return None


def _render_stamp(job_id):
    """Name fragment for a render object. Unique PER RENDER, and carrying no
    word a client-side content blocker can pattern-match. Both properties are
    load-bearing:

    (1) The old key was `renders/{pid}/{variant}_v{version}.mp4` — the SAME key
        for every re-render of a version. Bytes mutated behind live 6h
        presigned URLs, and a re-render meant to FIX an object the user could
        not play simply overwrote it at the same address, so recovery could
        never produce genuinely new bytes at a new URL.
    (2) `renders/` and `preview_` are ad-blocker / AV-shield bait; the proxy key
        (an opaque sha) is not — and proxies have played in sessions where a
        render did not. Nothing anywhere parses these keys (they are only
        stored on the asset row and presigned), so opacity is free.

    job_id keeps the object traceable back to the job that wrote it.
    """
    return f"{job_id}-{uuid.uuid4().hex[:12]}"


def _validated_check_ranges(raw, duration, max_windows=6, budget=25.0):
    """Clamp an untrusted proof request to a small, ordered output budget."""
    ranges = []
    for pair in raw or []:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        try:
            a, b = float(pair[0]), float(pair[1])
        except (TypeError, ValueError):
            continue
        a, b = max(0.0, min(a, duration)), max(0.0, min(b, duration))
        if b - a < 0.1:
            continue
        ranges.append([a, b])
    merged = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + 0.2:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # Clamp, do not fail. Raising here killed the preview_check job (13
    # times in a week) and left the user staring at a dead editor for a
    # proof window the critic asked too generously. A shorter proof is a
    # real look; a failed job is nothing.
    max_windows = max(1, int(max_windows or 1))
    if len(merged) > max_windows:
        merged = merged[:max_windows]
    budget = max(0.1, min(float(duration), float(budget)))
    kept = []
    used = 0.0
    for a, b in merged:
        span = b - a
        if used + span <= budget:
            kept.append([a, b])
            used += span
            continue
        remain = budget - used
        if remain >= 0.1:
            kept.append([a, a + remain])
        break
    if not kept:
        raise dbx.PermanentJobError("changed-section proof has no valid range")
    return kept


def _contain_check_items(edl, tl, ranges, duration, index):
    """Grow proof windows so a composited item is never cut mid-element."""
    spans = [(a, b) for a, b, _kind in
             stitch._item_windows(edl, tl, duration)]
    spans += list(timeline_mod.insert_windows(
        edl.get("inserts") or [], tl).values())
    # Behind-subject text is intentionally absent from stitch._item_windows
    # (full-preview stitching refuses it). A standalone proof can render it,
    # but still needs its whole authored window.
    spans += [(float(t.get("start") or 0.0),
               float(t.get("end") or 0.0))
              for t in (edl.get("texts") or []) if t.get("behind")]
    fx = edl.get("effects") or {}
    tr = fx.get("transition") or None
    if tr:
        blocks = timeline_mod.program_blocks(edl)
        zone = float(tr.get("duration_s") or 0.5) + 0.2
        for idx in transition_junctions(edl, index, n_blocks=len(blocks)):
            if 0 <= idx < len(blocks) - 1:
                t = blocks[idx]["out_end"]
                spans.append((max(0.0, t - zone), min(duration, t + zone)))
    windows = [list(w) for w in ranges]
    for _ in range(24):
        grew = False
        for w in windows:
            for a, b in spans:
                if a < w[1] and b > w[0]:
                    new = [max(0.0, min(w[0], a - 0.05)),
                           min(duration, max(w[1], b + 0.05))]
                    if new != w:
                        w[:] = new
                        grew = True
        joined = []
        for a, b in sorted(windows):
            if joined and a <= joined[-1][1] + 0.2:
                joined[-1][1] = max(joined[-1][1], b)
                grew = True
            else:
                joined.append([a, b])
        windows = joined
        if not grew:
            break
    return [(round(a, 3), round(b, 3)) for a, b in windows]


def _budget_contained_check_ranges(requested, contained, duration,
                                   max_windows=6, budget=25.0):
    """Spend containment context without ever discarding requested evidence.

    ``contained`` may expand a 12-second requested tail around a 42-second
    overlay. Clamping that expanded interval from its left edge produced a
    25-second reel that did not contain *any* of the requested tail. Start
    from the already-bounded requests, then spend the remaining budget on
    context inside their containment targets. Long authored items are clipped
    at proof boundaries by ``stitch.window_edl``; requested pixels are never
    the part sacrificed.
    """
    base = _validated_check_ranges(
        requested, duration, max_windows=max_windows, budget=budget)
    targets = []
    for a, b in base:
        overlapping = [(x, y) for x, y in contained
                       if x < b + 0.001 and y > a - 0.001]
        if overlapping:
            targets.append([min(x for x, _y in overlapping),
                            max(y for _x, y in overlapping)])
        else:
            targets.append([a, b])

    windows = [list(pair) for pair in base]
    remaining = max(0.0, float(budget) - sum(b - a for a, b in windows))
    # Round-robin prevents the first risk window from consuming every second
    # of context when several independent requested windows share one job.
    while remaining > 0.0005:
        expandable = []
        for i, ((a, b), (ta, tb)) in enumerate(zip(windows, targets)):
            left = max(0.0, a - ta)
            right = max(0.0, tb - b)
            if left > 0.0005 or right > 0.0005:
                expandable.append((i, left, right))
        if not expandable:
            break
        share = remaining / len(expandable)
        spent = 0.0
        for i, left, right in expandable:
            allowance = min(share, left + right)
            take_left = min(left, allowance / 2.0)
            take_right = min(right, allowance - take_left)
            # If one side hit its target, spend the unused half on the other.
            spare = allowance - take_left - take_right
            if spare > 0:
                extra_left = min(left - take_left, spare)
                take_left += extra_left
                take_right += min(right - take_right, spare - extra_left)
            windows[i][0] -= take_left
            windows[i][1] += take_right
            spent += take_left + take_right
        if spent <= 0.0005:
            break
        remaining -= spent

    merged = []
    for a, b in sorted(windows):
        if merged and a <= merged[-1][1] + 0.2:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [[round(max(0.0, a), 3), round(min(duration, b), 3)]
            for a, b in merged]


def _concat_check_pieces(pieces, out_path, workdir, durations=None):
    if len(pieces) == 1:
        shutil.copy2(pieces[0], out_path)
        return
    listing = os.path.join(workdir, "check_concat.txt")
    with open(listing, "w", encoding="utf-8") as handle:
        for i, piece in enumerate(pieces):
            handle.write(f"file '{piece}'\n")
            if durations is not None:
                handle.write(f"duration {durations[i]:.6f}\n")
    media.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe",
               "0", "-i", listing, "-c", "copy", "-movflags",
               "+faststart", out_path], timeout=180)


def _concat_check_pieces_exact(pieces, out_path, workdir, durations):
    """The proof pieces joined by re-encoding, each cut to its own measured
    length with its timestamps from zero. The stream-copy join can carry a
    piece's stray packets past its length (p5744 v2a, job 14: six windows
    that each measured right joined into 20.04 s against 8.00 s and the
    first film's proof failed); this join cannot."""
    n = len(pieces)
    with_audio = all(media.has_audio_stream(p) for p in pieces)
    args = ["ffmpeg", "-y", "-v", "error"]
    for p in pieces:
        args += ["-i", p]
    parts, labels = [], ""
    for i, d in enumerate(durations):
        parts.append(f"[{i}:v]trim=0:{d:.6f},setpts=PTS-STARTPTS[v{i}]")
        labels += f"[v{i}]"
        if with_audio:
            parts.append(f"[{i}:a]atrim=0:{d:.6f},asetpts=PTS-STARTPTS[a{i}]")
            labels += f"[a{i}]"
    parts.append(f"{labels}concat=n={n}:v=1:a={1 if with_audio else 0}"
                 + ("[v][a]" if with_audio else "[v]"))
    args += ["-filter_complex", ";".join(parts), "-map", "[v]"]
    if with_audio:
        args += ["-map", "[a]", "-c:a", "aac", "-b:a", "160k"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]
    media.run(args, timeout=300)


def _render_changed_sections(job_id, edl_row, index, src_local, workdir,
                             patch_locals, out_path, raw_ranges,
                             verify_times, progress_cb=None, raw_pages=None, proof_segments=None,
                             budget_s=None, asset_locals=None):
    """Render only affected output windows into one short proof reel.

    budget_s: a smaller output budget than 25 s a page, for a proof that only
    needs its requested moments (the Director's last look: six short windows,
    first_cut._director_early_look). The requested pixels are never cut."""
    duration0 = float((index.get("video") or {}).get("duration") or 0.0)
    keep_end = max((float(e) for _s, e in
                    (edl_row["json"].get("keep") or [])), default=0.0)
    # version skew: an fx type this lane does not know degrades (render_edl
    # reports it), it never fails the proof
    proof_dict, _dropped = strip_unknown_fx(edl_row["json"])
    edl = validate_edl(proof_dict, max(duration0, keep_end)).model_dump()
    tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                  edl.get("speed") or [])
    duration = float(tl.out_duration)
    pages = [page for page in (raw_pages or [])
             if isinstance(page, (list, tuple))]
    if not pages:
        pages = [raw_ranges]
    requested = [pair for page in pages for pair in page]
    # One queue job now carries every already-bounded logical proof page. The
    # source, captions and patch assets are downloaded/compiled once, then the
    # finite windows render in the same container. This removes N cold starts
    # and N dispatcher wait loops without truncating large-edit evidence.
    page_count = max(1, len(pages))
    budget = page_count * 25.0
    try:
        if budget_s is not None and float(budget_s) > 0:
            budget = min(budget, float(budget_s))
    except (TypeError, ValueError):
        pass
    requested_ranges = _validated_check_ranges(
        requested, duration, max_windows=page_count * 6,
        budget=page_count * 25.0)
    contained_ranges = _contain_check_items(
        edl, tl, requested_ranges, duration, index)
    # Containment may grow a small requested window around a long overlay or
    # transition. Re-apply the physical budget after that expansion so one
    # oversized authored item cannot smuggle a full render into the cheap lane.
    ranges = _budget_contained_check_ranges(
        requested_ranges, contained_ranges, duration,
        max_windows=page_count * 6,
        budget=max(budget, sum(b - a for a, b in requested_ranges)))

    if src_local:
        info = media.probe(src_local)
        W, H = frame_dims(info["width"], info["height"],
                          (edl.get("frame") or {}).get("ratio"))
        W, H, _fps = preview_geometry(W, H, info.get("fps") or 30.0)
    else:
        W, H = frame_dims(1920, 1080,
                          (edl.get("frame") or {}).get("ratio"))
        W, H, _fps = preview_geometry(W, H, 30.0)
    motion_layer.fill_footprints(edl, W, H, _fps, index=index, tl=tl)
    cap_path = caplib.build_ass(
        edl, index, tl, os.path.join(workdir, "check_full_cap.ass"),
        play_res=(W, H)) if edl.get("captions") else ""

    pieces, offsets = [], []
    elapsed = 0.0
    for i, (a, b) in enumerate(ranges):
        window = stitch.window_edl(edl, tl, a, b, keep_audio=True,
                                   fps=max(1.0, min(float(_fps), 60.0)),
                                   render_fragment=True)
        if not window.get("keep") and window.get("inserts") \
                and not window.get("canvas"):
            # A proof window entirely inside B-roll has no main-source span.
            # Render it through the existing insert-only canvas path instead
            # of asking the main-video path to max() an empty keep list.
            window["canvas"] = {
                "width": int(W), "height": int(H), "fps": float(_fps),
                "bg_color": "#000000",
            }
            # The canvas already carries the output aspect. Source framing
            # and source-timed controls have no meaning on an insert-only
            # proof; leaving them attached makes validation reject it.
            window["frame"] = None
            window["volume"] = []
            if isinstance(window.get("captions"), dict) and \
                    window["captions"].get("mode") == "from_transcript":
                window["captions"] = None  # full-program ASS override below
        # Fades belong to the actual program ends. window_edl clears them for
        # stitched pieces; restore only the end a proof window truly contains.
        wfx = dict(window.get("effects") or {})
        ofx = edl.get("effects") or {}
        if a <= 0.001:
            wfx["fade_in_s"] = ofx.get("fade_in_s")
        if b >= duration - 0.001:
            wfx["fade_out_s"] = ofx.get("fade_out_s")
        window["effects"] = wfx
        piece = os.path.join(workdir, f"check_piece_{i}.mp4")
        pdur = render_edl(
            window, index, src_local, piece, workdir, preview=True,
            progress_cb=progress_cb, want_wm=False,
            patch_locals=patch_locals, cap_ass_override=(cap_path or ""),
            cap_burn_offset=(a if cap_path else None), suppress_outro=True,
            render_fragment=True, asset_locals=asset_locals,
            program_edges=(a <= 0.001, b >= duration - 0.001))
        expected = b - a
        if abs(pdur - expected) > max(0.2, expected * 0.03):
            raise RenderVerificationError(
                f"changed-section piece {i} rendered {pdur:.2f}s, expected "
                f"{expected:.2f}s")
        offsets.append((a, b, elapsed))
        elapsed += expected
        pieces.append(piece)
    _concat_check_pieces(pieces, out_path, workdir,
                         [b-a for a,b,_offset in offsets])
    if proof_segments is not None:
        proof_segments.extend(dict(start=a, end=b, reel_start=offset)
                              for a,b,offset in offsets)
    out_dur = media.duration_of(out_path)
    if abs(out_dur - elapsed) > max(0.25, elapsed * 0.03) and len(pieces) > 1:
        print(f"[render] proof reel joined at {out_dur:.2f}s against "
              f"{elapsed:.2f}s: joined again piece by piece", flush=True)
        _concat_check_pieces_exact(pieces, out_path, workdir,
                                   [b - a for a, b, _o in offsets])
        out_dur = media.duration_of(out_path)
    if abs(out_dur - elapsed) > max(0.25, elapsed * 0.03):
        raise RenderVerificationError(
            f"changed-section reel rendered {out_dur:.2f}s, expected "
            f"{elapsed:.2f}s")
    mapped = []
    for raw_t in verify_times or []:
        try:
            t = float(raw_t)
        except (TypeError, ValueError):
            continue
        for a, b, offset in offsets:
            if a - 0.001 <= t <= b + 0.001:
                mapped.append(round(offset + min(max(t - a, 0.01),
                                                 max(0.01, b - a - 0.01)), 3))
                break
    return out_dur, requested_ranges, ranges, mapped


def _audio_model_review_requested(payload):
    """Default-on for legacy Studio jobs; explicit false is authoritative."""
    value = (payload or {}).get("audio_model_review", True)
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return value is not False


def _cached_listen_keys(meta, audio_model_review):
    """Never expose listening excerpts to a deterministic-only preview."""
    if not audio_model_review:
        return []
    meta = meta or {}
    return meta.get("listen_clips") or meta.get("listen_keys") or []


def _audio_model_review_cache_compatible(requested, edl, meta):
    """Never reuse a render created under the opposite review policy.

    Old cache rows have no policy stamp and retain their historical behavior.
    They remain compatible with legacy Studio requests. MCP's explicit
    deterministic-only request needs a render no listener could hear: an
    explicit false receipt, or a Studio render whose recorded excerpt lists
    are empty (dbx.listener_policy). Requiring the stamp re-encoded the
    identical pixels and mix (a 41-minute lecture, project 2842, 30 Oct)
    only to change one metadata flag.
    """
    if not requested:
        return dbx.listener_policy(meta) is not None
    authored = edl or {}
    has_designed_audio = bool(
        authored.get("music") or authored.get("sfx") or
        authored.get("voiceover"))
    return not (has_designed_audio and
                (meta or {}).get("audio_model_review") is False)


def _matching_evidence_pages(previous, expected, field):
    """Reuse immutable visual pages only for the identical evidence plan.

    The caller has already proved that the encoded picture is unchanged.
    A new requested moment or page layout still needs new evidence. Like the
    complete-render cache, these keys are protected by retained asset history.
    """
    if not previous or len(previous) != len(expected):
        return []
    if any(not page.get("key") or page.get(field) != wanted
           for page, wanted in zip(previous, expected)):
        return []
    return previous


def render_rules():
    """The cache rules this worker makes and judges renders under: every
    version config.RENDER_RULE_CONSTANTS names. Stamped on every render as
    `rules` and carried by every render job's answer (cached or fresh), so
    the backend's final gate learns from the renders themselves when a rule
    moved and asks this cache again (backend/routes/video.py
    _deployed_render_rules) instead of mirroring each rule by hand."""
    return {name: getattr(config, name)
            for name in config.RENDER_RULE_CONSTANTS}


def cache_rules_current(cached, edl, variant, *, src_shape=(None, None),
                        is_paid=False, wm_settings=None, index_of=None):
    """May this cached render be served again for its own EDL version?

    Every render-correctness rule in one predicate: each *_current check the
    cache has grown, plus the caption fingerprint. Every version it reads,
    directly or through a helper, must be listed in
    config.RENDER_RULE_CONSTANTS (tests/test_render_rules.py walks this
    function and fails otherwise): that list is the only way the backend
    hears that a rule moved, and a rule it never hears about leaves stale
    finals downloadable, because the studio and export_final short-circuit to
    an existing final and never ask this cache (PATCH_CLOCK_VERSION and the
    Gates s23 orphan frame, Oct 2026).

    `index_of()` returns the source's index; it is read only when a rule
    needs it. The policy checks of a request (preview quality, audio review)
    stay with the caller."""
    edl = edl or {}
    cached = cached or {}
    meta = cached.get("meta") or {}
    _index = index_of or (lambda: {})
    caps = edl.get("captions")
    stored_fp = meta.get("caption_fp")
    # Grandfather renders made before fingerprinting existed (stored_fp is
    # None): trust them rather than force-re-encode every cached preview AND
    # final. Only a PRESENT fingerprint that no longer matches busts.
    if isinstance(caps, dict) and caps.get("mode") == "from_transcript" \
            and stored_fp is not None \
            and _caption_index_fp(edl, _index() or {}) != stored_fp:
        return False
    tail_out = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                        edl.get("speed")).out_duration
    return bool(
        (is_canvas_program(edl) or delivery_canvas_current(cached, variant))
        and outro_current(meta, variant)
        and audio_peak_current(meta, edl)
        and true_peak_current(meta)
        and master_current(meta, edl, *src_shape)
        and title_shadow_current(meta, edl)
        and shaping_current(meta, edl)
        and transitions_current(meta, edl)
        and music_tail_current(meta, edl, tail_out)
        and legibility_current(meta, edl)
        and carry_current(meta, edl)
        and follow_current(meta, edl)
        and cards_current(meta, edl)
        and patch_clock_current(meta, edl)
        and lost_effects_current(meta)
        and plate_current(meta, edl)
        and (not handoff_may_matter(edl)
             or handoff_current(meta, edl, _index() or {}))
        and watermark_current(meta, variant, is_paid, wm_settings)
        and finish_current(cached, variant)
        and analysis_current(meta, edl, _index))


def _approval_outruns_its_budget(worker_db, edl, original):
    """Can the approval pass not finish before its own time limit kills it?

    The approval render decodes every kept second of the original. Ticket
    #419, job 146508: a 24-minute film kept from an 8K upload is 1,435
    gigapixels; the pass ran its whole 3,487 s limit, was killed, and only then
    was the draft drawn, in 570 s. The customer waited 68 minutes for it.

    config.APPROVAL_MIN_S_PER_GPX is the fastest one that ever finished, so a
    render that could finish is never turned away from the original."""
    try:
        if is_canvas_program(edl):
            return False
        keep = edl.get("keep") or []
        kept_s = sum(max(0.0, float(b) - float(a)) for a, b, *_ in keep)
        pixels = kept_s * float(original["width"]) * float(original["height"])
        programme_s = Timeline(keep, edl.get("inserts") or [],
                               edl.get("speed")).out_duration
        limit_s = _render_ffmpeg_timeout(True, programme_s)

        def outruns(fps):
            return pixels * fps / 1e9 * config.APPROVAL_MIN_S_PER_GPX > limit_s

        if not outruns(120.0):
            return False              # no frame rate makes this one too heavy
        index = (worker_db.run(dbx.get_index_by_sha, original["sha256"])
                 or {}).get("json") or {}
        return outruns(float((index.get("video") or {}).get("fps") or 30.0))
    except (KeyError, TypeError, ValueError):
        return False                  # unmeasured: render it as asked


def run_render_job(worker_db, job):
    quality = (job.get("payload") or {}).get("quality", "draft")
    if quality not in ("draft", "approval"):
        raise dbx.PermanentJobError("Unknown preview quality")
    token = _PREVIEW_QUALITY.set(quality)
    payload = job.get("payload") or {}
    full_first_cut = (job.get("type") == "preview" and quality == "approval"
                      and (payload.get("first_film") or payload.get("first_film_source_screen")))
    original_token = _FIRST_CUT_ORIGINAL.set(bool(payload.get("first_cut_original") or full_first_cut))
    paid_token = _PREVIEW_PAID.set(False)
    plan_token = _RENDER_PLAN.set("free")
    long_token = _PREVIEW_LONG.set(False)
    job_type_token = _RENDER_JOB_TYPE.set(job.get("type"))
    try:
        try:
            return _run_render_job(worker_db, job)
        except (media.MediaError, RenderVerificationError) as exc:
            # A high-resolution approval preview may exceed its container's
            # memory even though the exact edit renders from the proxy. Keep
            # the request alive and verify one draft rendition in this job.
            # A final export must never silently lose resolution.
            if job.get("type") not in {"preview", "preview_check"} \
                    or _PREVIEW_QUALITY.get() != "approval":
                raise
            prior_timings = dict(getattr(exc, "runner_timings", {}) or {})
            print(f"[render {job['id']}] approval preview failed "
                  f"({str(exc)[:400]}); "
                  "rendering and verifying a draft from the proxy", flush=True)
            _PREVIEW_QUALITY.set("draft")
            result = _run_render_job(worker_db, job)
            result["quality"] = "draft"
            result["recovered_from"] = "approval_render_failed"
            result["approval_attempt_timings"] = prior_timings
            result["approval_attempt_error"] = str(exc)[:400]
            return result
    finally:
        _PREVIEW_QUALITY.reset(token)
        _FIRST_CUT_ORIGINAL.reset(original_token)
        _PREVIEW_PAID.reset(paid_token)
        _RENDER_PLAN.reset(plan_token)
        _PREVIEW_LONG.reset(long_token)
        _RENDER_JOB_TYPE.reset(job_type_token)


def _source_not_ready(worker_db, project_id, original, missing_text):
    """The exception for a render whose source video has no index yet.

    While the main video's analysis is queued or running, waiting is the
    answer: PrerequisitePending sends the job back to the queue without
    spending an attempt and claim_job holds it until analysis ends. With no
    analysis live, a retry seconds later cannot change anything, so the render
    fails once with the reason instead of twice as 'unknown'."""
    live = None
    if original:
        try:
            live = worker_db.run(dbx.live_index_job, project_id,
                                 original.get("id"))
        except Exception as exc:
            print(f"[render] analysis-state check failed: {str(exc)[:160]}",
                  flush=True)
            return RuntimeError(missing_text)
    if live:
        return dbx.PrerequisitePending(
            "The source video is still being analyzed (analysis job "
            f"{live['id']}, {int(live.get('progress') or 0)}% done); this "
            "render starts automatically when analysis finishes.",
            waiting_on={"index_job_id": live["id"]})
    # Analysis may have finished between the reads above and this check.
    try:
        fresh = worker_db.run(dbx.latest_asset, project_id, "original")
        ready = bool(fresh and fresh.get("sha256") and worker_db.run(
            dbx.index_exists, fresh["sha256"]))
    except Exception:
        ready = False
    if ready:
        return dbx.PrerequisitePending(
            "The source video's analysis finished while this render was "
            "starting; it restarts against the analyzed source.")
    if not original:
        return dbx.PermanentJobError(
            f"{missing_text}: this project has no source video. Upload one, "
            "or render a canvas program.")
    return dbx.PermanentJobError(
        f"{missing_text}: the source video has not been analyzed and no "
        "analysis is running. Re-run its analysis (or upload it again) "
        "before rendering.")


def _insert_asset_meta(worker_db, project_id, storage_key):
    """assets.meta of one inserted file of this project ({} when unknown)."""
    if not storage_key:
        return {}

    def _q(conn):
        with conn.cursor() as cur:
            cur.execute("""SELECT meta FROM assets
                           WHERE project_id = %s AND storage_key = %s
                           ORDER BY id DESC LIMIT 1""",
                        (project_id, storage_key))
            row = cur.fetchone()
        if not row:
            return {}
        return (row.get("meta") if isinstance(row, dict) else row[0]) or {}
    return worker_db.run(_q)


def silent_by_design(edl, index, insert_meta):
    """True when nothing in this program carries sound, so a silent mix is
    the faithful result: no music, effects or voice-over authored, the main
    source has no audio track (or there is none: a canvas program), and every
    unmuted video insert is a website capture (record_website* clips are
    always silent). Anything unknown reads as "has sound" (today's check)."""
    edl = edl or {}
    if edl.get("music") or edl.get("sfx") or edl.get("voiceover"):
        return False
    if not edl.get("canvas"):
        video = (index or {}).get("video") or {}
        if video.get("has_audio") is not False:
            return False
    for ins in edl.get("inserts") or []:
        if ins.get("kind") != "video" or ins.get("mute"):
            continue
        try:
            meta = insert_meta(ins.get("asset_key")) or {}
        except Exception:  # noqa: BLE001 - unknown reads as sound
            return False
        if not meta.get("recorded"):
            return False
    return True


def _stored_render(worker_db, project_id, variant, version, job_id):
    """The stored render of this version, once its checks have reported.

    A preview's row is written before its checks (the picture goes on screen
    the moment it exists), so another job can find the row while the job that
    made it is still measuring it. The checks' fields are absent until they
    finish: wait for that job, within the checks' own ceiling, and read the row
    again. A row whose job ended without them answers as it stands: a render
    never fails over its own review."""
    asset = worker_db.run(dbx.find_render_asset, project_id, variant, version)
    meta = (asset or {}).get("meta") or {}
    owner = meta.get("render_job_id")
    if not asset or "picture_qc" in meta or not owner or owner == job_id:
        return asset
    import render_qc
    deadline = time.monotonic() + render_qc.BUDGET_S + RENDER_CHECKS_GRACE_S
    while time.monotonic() < deadline:
        running = worker_db.run(dbx.get_job, owner)
        if (running or {}).get("state") != "running":
            break
        time.sleep(1.0)
    return worker_db.run(dbx.find_render_asset, project_id, variant,
                         version) or asset


def _start_scene_shadow(prep, worker_db, job_id, edl_row, src_local, variant,
                        want_wm, wm_settings):
    """Lane D's shadow: the engine draws the same plan after today's film is
    visible, on a niced side thread with its own folder. Never raises."""
    def finish_factory(sdir):
        def finish(engine_out, out_path):
            fdir = os.path.join(sdir, "finish")
            os.makedirs(fdir, exist_ok=True)
            return render_edl(engine_branch.pass_through(engine_out), {},
                              engine_out, out_path, fdir,
                              preview=(variant == "preview"),
                              want_wm=want_wm, wm_settings=wm_settings)
        return finish

    def verify_factory(src):
        def verify(path, dur):
            _verify_render(edl_row["json"], path, dur, job_id, variant,
                           src_path=src, src_dur=media.duration_of(src))
        return verify
    try:
        engine_branch.shadow(prep, worker_db, src_local=src_local,
                             variant=variant, finish_factory=finish_factory,
                             verify_factory=verify_factory)
    except Exception as exc:  # noqa: BLE001 — a shadow never touches the job
        print(f"[render {job_id}] scene shadow not started: "
              f"{str(exc)[:160]}", flush=True)


def _run_render_job(worker_db, job):
    job_id, project_id = job["id"], job["project_id"]
    # Which run of this job we are. The dispatcher ships it (remote._job_payload)
    # so an abandoned executor can tell "still mine" from "the retry has already
    # claimed it and I am rendering for nobody". See _still_ours below.
    my_attempt = job.get("attempts")
    my_claim = job.get("total_claims")
    proof_only = job["type"] == "preview_check"
    variant = "preview" if job["type"] in ("preview", "preview_check") \
        else "final"
    asset_variant = "preview_check" if proof_only else variant
    if job["payload"].get("first_film_comparison") and variant == "preview" and not proof_only:
        asset_variant = "comparison"
    proof_set_id = (str(job["payload"].get("proof_set_id") or
                        f"job:{job_id}") if proof_only else None)
    version = int(job["payload"].get("edl_version"))
    # Missing preserves historical Studio behavior for queued jobs made
    # before this flag existed. MCP/Codex always sends an explicit false.
    audio_model_review = _audio_model_review_requested(job.get("payload"))
    # A render the USER could not play is the one case where re-encoding the
    # same EDL is the point: the stored object is what failed them, so serving
    # it back from cache makes every retry a guaranteed no-op. force=1 (set by
    # the studio's "couldn't load" recovery) re-encodes to a FRESH key.
    force = bool(job["payload"].get("force"))
    # Entitlement is read HERE, once, at render time — not from anything
    # stored on the project. A user who upgraded a minute ago must get a
    # clean file for this export, and a lapsed one must get the mark back.
    is_paid, plan = worker_db.run(dbx.render_account, job.get("user_id"))
    _RENDER_PLAN.set(plan)
    _PREVIEW_PAID.set(is_paid)
    wm_settings = worker_db.run(dbx.video_settings)
    if plan in CLEAN_EXPORT_PLANS:
        wm_settings = dict(wm_settings or {}, force=False)
    want_wm = False if proof_only else \
        wants_watermark(variant, is_paid, wm_settings)

    edl_row = worker_db.run(dbx.get_edl_version, project_id, version)
    if not edl_row:
        raise dbx.PermanentJobError(f"EDL version {version} not found")
    if variant == "preview":
        _PREVIEW_LONG.set(long_program(edl_row["json"]))
    original = worker_db.run(dbx.latest_asset, project_id, "original")
    if variant == "preview" and original \
            and _PREVIEW_QUALITY.get() == "approval" \
            and not storage.exists(original["storage_key"]) \
            and worker_db.run(dbx.latest_asset, project_id, "proxy"):
        # Editing can continue against the completed proxy during a large
        # background upload, or when the upload never landed. Persist this as
        # draft so the original must still be used for a later approval render
        # or final export.
        _PREVIEW_QUALITY.set("draft")
    elif variant == "preview" and original \
            and _PREVIEW_QUALITY.get() == "approval" \
            and _approval_outruns_its_budget(worker_db, edl_row["json"],
                                             original) \
            and worker_db.run(dbx.latest_asset, project_id, "proxy"):
        # The approval pass would be killed at its time limit and this job
        # would then draw the draft: draw it now (#419, job 146508).
        print(f"[render {job_id}] the original cannot be decoded inside an "
              "approval render's time; rendering the draft from the proxy",
              flush=True)
        _PREVIEW_QUALITY.set("draft")
    # A canvas program (no main video) renders purely from its inserts on the
    # canvas — there is no original/proxy/index to require or download.
    is_canvas = is_canvas_program(edl_row["json"])
    if not is_canvas and (not original or not original["sha256"]):
        raise _source_not_ready(worker_db, project_id, original,
                                "No indexed original video for this project")
    src_sha = original["sha256"] if original else "canvas"
    screen_clearance = job["payload"].get("first_film_source_screen")
    first_film = bool(screen_clearance or job["payload"].get("first_film"))
    if screen_clearance and not is_canvas:
        import source_screen
        source_screen.check_render(edl_row["json"], screen_clearance,
                                   original["storage_key"], src_sha)
    # The source's display shape: an unset master on a 'source' frame is
    # mastered when the footage itself is portrait or square.
    src_shape = ((original or {}).get("width"), (original or {}).get("height"))

    # Cache: this exact EDL version was already rendered in this variant against
    # this exact source file — serve the stored asset instead of re-encoding.
    # (EDL versions are append-only, so version N's geometry can never change;
    # the sha guard covers video replacement.) For from_transcript captions the
    # burned TEXT also depends on the mutable index, so a caption fingerprint
    # must match too (see _caption_index_fp) — otherwise a caption-less render
    # is served forever after the transcript gains words.
    cached = (None if force or proof_only or asset_variant == "comparison" else
              _stored_render(worker_db, project_id, variant, version, job_id))
    if first_film and cached and (
            not isinstance((cached.get("meta") or {}).get("picture_qc"), dict) or
            not isinstance((cached.get("meta") or {}).get("audio_qc"), dict)):
        cached = None  # A first film may not reuse an unchecked preview.
    dependency_key = job["payload"].get("render_dependency_key")
    if cached and dependency_key and (cached.get("meta") or {}).get("render_dependency_key") != dependency_key:
        cached = None
    if cached and (_PREVIEW_QUALITY.get() != "approval" or
                   (cached.get("meta") or {}).get("quality") == "approval") and \
            (cached.get("meta") or {}).get("src_sha256") == \
            src_sha and storage.exists(cached["storage_key"]):
        # The end card, the transitions, the patches... every one is a
        # render-pipeline constant, so nothing about changing it moves the
        # EDL version or the source sha: cache_rules_current holds every
        # rule a cached render must still pass, and render_rules() tells the
        # backend which rules this answer was given under.
        _idx_memo = []

        def _index_of():
            if not _idx_memo:
                _idx_memo.append(
                    ((worker_db.run(dbx.get_index_by_sha, original["sha256"])
                      or {}).get("json") or {})
                    if original and original.get("sha256") else {})
            return _idx_memo[0]
        if cache_rules_current(cached, edl_row["json"], variant,
                               src_shape=src_shape, is_paid=is_paid,
                               wm_settings=wm_settings, index_of=_index_of) \
                and _audio_model_review_cache_compatible(
                    audio_model_review, edl_row["json"], cached.get("meta")):
            import render_qc
            cached_meta = cached.get("meta") or {}
            return {"render_asset_id": cached["id"],
                    **({"render_dependency_key": dependency_key} if dependency_key else {}),
                    "sheet_key": cached_meta.get("sheet_key"),
                    "verify_sheet_key": cached_meta.get("verify_sheet_key"),
                    "screening_pages": cached_meta.get("screening_pages") or [],
                    "caption_sheet_key": cached_meta.get("caption_sheet_key"),
                    "caption_pages": cached_meta.get("caption_pages") or (
                        [{"key": cached_meta.get("caption_sheet_key"),
                          "times": cached_meta.get("caption_review_times") or []}]
                        if cached_meta.get("caption_sheet_key") else []),
                    "audio_qc": cached_meta.get("audio_qc"),
                    "craft_report": cached_meta.get("craft_report"),
                    "picture_qc": render_qc.refresh_tail_classification(
                        cached_meta.get("picture_qc"), edl_row["json"]),
                    # New renders retain exact program windows. Historical
                    # metadata stored keys only; those clips are still valid
                    # heard evidence and get generic labels on reuse.
                    "listen_keys": _cached_listen_keys(
                        cached_meta, audio_model_review),
                    "audio_model_review": audio_model_review,
                    "duration_s": cached["duration_s"], "edl_version": version,
                    "width": cached.get("width"), "height": cached.get("height"),
                    "variant": variant, "render_job_id": cached_meta.get("render_job_id"),
                    "quality": ("final" if variant == "final" else
                                cached_meta.get("quality", "draft")),
                    "sha256": cached.get("sha256"), "cached": True,
                    "rules": render_rules(),
                    **({"motion_warnings": cached_meta["motion_warnings"]}
                       if cached_meta.get("motion_warnings") else {}),
                    **({"devices": cached_meta["devices"]}
                       if cached_meta.get("devices") else {})}
    plate_id = None              # the main source's identity for plate.py's cache
    if is_canvas:
        index = {}
        src_asset = None
    else:
        index_row = worker_db.run(dbx.get_index_by_sha, original["sha256"])
        if not index_row:
            raise _source_not_ready(worker_db, project_id, original,
                                    "Video index missing — re-run indexing")
        index = index_row["json"]

        src_asset = original
        if variant == "preview" and _PREVIEW_QUALITY.get() != "approval":
            proxy = worker_db.run(dbx.latest_asset, project_id, "proxy")
            if proxy:
                src_asset = proxy
        elif (original.get("meta") or {}).get("upload_state") == "pending" and not storage.exists(original["storage_key"]):
            # Proxy-first upload: the original is registered but its bytes are
            # still in flight. /render/final refuses this with a percentage, so
            # reaching here means a non-studio caller (the MCP surface) asked
            # for an export — give it the same answer rather than a download
            # failure from inside ffmpeg.
            pct = int(round(float((original.get("meta") or {})
                                  .get("upload_progress") or 0) * 100))
            raise RuntimeError(
                "Exports render from the full-resolution original, which is "
                f"still uploading ({pct}% done). The edit is saved — export "
                "again once it lands.")
        clean_key = clean_source_key(edl_row["json"],
                                     "final" if _PREVIEW_QUALITY.get() == "approval" else variant,
                                     src_sha)
        plate_id = f"{src_sha}:{clean_key or ''}"
        if clean_key:
            if not storage.exists(clean_key):
                raise RuntimeError(
                    "The cleaned source for this edit is missing from storage "
                    f"({clean_key}) — re-run the erase so the repainted video "
                    "exists before rendering")
            src_asset = {"storage_key": clean_key}

    workdir = os.path.join(config.TMP_DIR, f"render_{job_id}")
    os.makedirs(workdir, exist_ok=True)
    timings, t0 = {}, time.monotonic()
    job_t0 = t0
    from artifact_uploads import ArtifactUploads
    artifact_uploads = ArtifactUploads()
    detail = {}
    detail_token = _RENDER_DETAIL.set(detail)
    # Motion items that degrade to absent (motion_layer.warn) must reach
    # the editor, not only the log: the render still succeeds without them.
    motion_warnings = []
    motion_token = motion_layer.collect_warnings(motion_warnings)
    # EDL.fx device decisions (rung per item, INTERFACES.md §6.3) for the
    # result's and the asset's ``devices`` block.
    fx_rows = []
    fx_token = fxgraph.collect(fx_rows)
    # Wave 1 (1A): a render may REQUEST the person-matte windows its items
    # need (never waiting on a preview): the project's proxy is what a
    # sidecar job reads, and only this job knows it.
    matte_launch = None
    # (the proxy row is read only where this process may launch at all)
    if not is_canvas and original and matte_track.live() \
            and matte_track.can_launch():
        try:
            matte_launch = matte_track.launch_source(
                original.get("sha256"),
                worker_db.run(dbx.latest_asset, project_id, "proxy"),
                index, project_id)
        except Exception:  # noqa: BLE001 — read-only then
            matte_launch = None
    launch_token = matte_track.RENDER_LAUNCH.set(matte_launch)
    # A final measures the plate under its graphics from the original; the
    # preview already measured the same picture from the proxy (plate.py).
    plate_token = plate.source_scope(plate_id)
    active_stage = ["download_s"]

    def _mark(stage):
        nonlocal t0
        timings[stage] = round(time.monotonic() - t0, 2)
        t0 = time.monotonic()
        active_stage[0] = {
            "download_s": "encode_s",
            "encode_s": "verify_s",
            "verify_s": "true_peak_s",
            "true_peak_s": "sheet_s",
            "sheet_s": "upload_s",
            "upload_s": "register_s",
            "register_s": "qc_s",
            "qc_s": "register_s",
        }.get(stage)

    # Set the moment a progress write reports the row is no longer ours. The
    # encode watchdog reads it every 2s (media.run cancelled_cb) and kills
    # ffmpeg — nothing here ever queries the DB on its own account. A step
    # that writes no progress (the insert windows made before the graph runs)
    # learns it from the heartbeat thread instead (dbx.job_lost).
    _abandoned = [False]

    def _cancelled():
        return _abandoned[0] or dbx.job_lost(job_id)

    def _still_ours(progress):
        """Write progress; return False once this run has been superseded.

        The answer costs nothing: set_progress' UPDATE already carries the
        non-refundable `total_claims` lease (falling back to attempts for an
        old payload), so its rowcount IS the answer. On a DB error assume we
        are still ours — losing one tick must never kill a healthy export.
        """
        try:
            ok = worker_db.run(dbx.set_progress, job_id, progress,
                               attempts=my_attempt, total_claims=my_claim)
        except Exception:
            return True
        if ok is False:
            _abandoned[0] = True
        return ok is not False

    try:
        if src_asset:
            # Checked BEFORE the download, which for a 14 GB original is the
            # single most expensive thing this instance can be asked to do for
            # a job that no longer exists.
            if not _still_ours(5):
                raise dbx.JobLeaseLost(
                    "job was cancelled or handed to another worker")
            if _stream_cloudflare_source(src_asset):
                src_local = storage.presign_get(
                    src_asset["storage_key"], expires=21600)
                print(f"[render {job_id}] range-reading long source from "
                      "R2 instead of staging it", flush=True)
            else:
                src_local = _job_cached_source(
                    src_asset["storage_key"], workdir)
            if not src_local:
                src_local = os.path.join(
                    workdir,
                    "src" + os.path.splitext(src_asset["storage_key"])[1])
                try:
                    storage.download_to(src_asset["storage_key"], src_local)
                except storage.WorkdirTooSmall as e:
                    # A source bigger than the instance's whole scratch (a
                    # 32-min DJI original needed 25.4 GB against 20.3 free,
                    # job 3602) used to end the story: --memory is already at
                    # Cloud Run's 32Gi ceiling, so there is no bigger box.
                    # Feed ffmpeg/ffprobe the object over HTTPS instead —
                    # every consumer of src_local (probe, render_edl, stitch)
                    # is ffmpeg-family and range-reads remote inputs. Slower
                    # per pass, but it renders; the download path stays the
                    # default for everything that fits.
                    print(f"[render {job_id}] {e} — streaming the source "
                          "from storage instead of staging it", flush=True)
                    src_local = storage.presign_get(
                        src_asset["storage_key"], expires=21600)
        else:
            src_local = None            # canvas program: nothing to download
        if not _still_ours(10):
            raise dbx.JobLeaseLost(
                "job was cancelled or handed to another worker")
        _mark("download_s")
        _STEADY_SOURCE.set(False)
        _steady = steady_source.edl_pass(edl_row["json"]) if src_local \
            else None
        if _steady and steady_source.available():
            # #2469: render from the two-pass steadied copy of the source
            # (made once per source and smoothing, stored by content key).
            try:
                src_local = steady_source.materialize(
                    src_local, (src_asset or {}).get("storage_key"),
                    _steady["smoothing_s"], workdir,
                    final=(variant != "preview"), storage=storage,
                    log=lambda m: print(f"[render {job_id}] {m}",
                                        flush=True))
                _STEADY_SOURCE.set(True)
            except Exception as se:  # noqa: BLE001 - deshake this render
                print(f"[render {job_id}] two-pass stabilizer failed "
                      f"({str(se)[:200]}); this render steadies with the "
                      "in-graph deshake pass", flush=True)
            _mark("steady_s")

        out_local = os.path.join(workdir, f"{asset_variant}_v{version}.mp4")

        # Repainted windows (round 92). Previews composite the proxy-res
        # patch clips as stored; a FINAL needs each patch's full-resolution
        # twin, materialized here (window-sized work on the already-download-
        # ed original) exactly once — the key is content-addressed by the
        # patch fingerprint and its repaint algorithm (patch_clip_key), so
        # every later export finds it. A patch whose fingerprint no longer
        # matches this upload is a repaint of a REPLACED video and is
        # dropped, same rule as clean_source_key.
        patch_locals = {}
        for pt in (edl_row["json"].get("patches") or []):
            if src_sha != "canvas" and pt.get("fp") != patch_fingerprint(
                    src_sha, pt.get("regions") or [],
                    (pt.get("src_start"), pt.get("src_end"))):
                print(f"[render {job_id}] ignoring patch {pt['id']}: it "
                      "repaints a different upload (the video was replaced)",
                      flush=True)
                continue
            try:
                if variant == "preview" and _PREVIEW_QUALITY.get() != "approval":
                    patch_locals[pt["id"]] = _job_cached_source(
                        pt["asset_key"], workdir) \
                        or _fetch_into(workdir, pt["asset_key"], pt["id"])
                else:
                    fkey = pt.get("full_key") or patch_clip_key(
                        project_id, pt["fp"], pt.get("repaint"), full=True)
                    if not storage.exists(fkey):
                        import inpaint as _inp
                        flocal = os.path.join(workdir,
                                              f"patch_{pt['id']}_full.mp4")
                        _inp.build_patch(
                            src_local,
                            [dict(r) for r in pt.get("regions") or []],
                            (float(pt["src_start"]), float(pt["src_end"])),
                            flocal, crf=18, repaint=pt.get("repaint"))
                        storage.upload_file(flocal, fkey, "video/mp4")
                        patch_locals[pt["id"]] = flocal
                    else:
                        patch_locals[pt["id"]] = _job_cached_source(
                            fkey, workdir) \
                            or _fetch_into(workdir, fkey, pt["id"])
            except Exception as pe_:
                # A missing patch must not kill an export — but it must be
                # LOUD: the window renders un-repainted, which the verify
                # sheet and the user can both see.
                print(f"[render {job_id}] patch {pt['id']} unavailable "
                      f"({str(pe_)[:160]}) — that window renders "
                      "un-repainted", flush=True)

        # Throttled: ffmpeg emits -progress a couple of times a second, and
        # unthrottled that was ~2 UPDATE/s against the shared DB for the
        # whole encode (a long final = ~1700 writes). set_progress also
        # refreshes the job heartbeat, so a few seconds apart is plenty.
        _last_prog = [0.0]

        def _prog(frac):
            now = time.monotonic()
            if now - _last_prog[0] < 3.0 and frac < 0.99:
                return
            _last_prog[0] = now
            _still_ours(10 + int(frac * 80))

        if variant == "final" and not endcard_path():
            # Exports keep working, but this must never be silent: it means a
            # build shipped without its brand asset, and nobody downstream
            # would otherwise notice that every export lost its end card.
            print(f"[render {job_id}] BRAND CARD MISSING at {ENDCARD_PATH} — "
                  "exporting WITHOUT the Valmera end card", flush=True)

        # INCREMENTAL RENDER: when only video-local layers changed
        # since the last rendered preview, re-encode those windows and
        # stream-copy the rest. Gated hard: never on force (that path
        # exists to produce genuinely fresh bytes), never for the
        # watermarked free tier (pieces would need the mark reproduced
        # seam-exactly), and only from a previous render that every cache
        # guard agrees is still a true render of its EDL. Approval and final
        # reuse stays within the SAME quality/variant and source identity;
        # every assembled output still passes the full verification below.
        out_dur = None
        stitched_from = None
        reused_visual_meta = {}
        stitched_devices = None    # (previous devices block, previous EDL)
        # the person matte as this render draws it (analysis_current): read
        # BEFORE the encode, so a matte that lands mid-render re-renders next
        drawn_matte = ("unused" if is_canvas or proof_only else
                       matte_status_now(edl_row["json"], index))
        requested_ranges = None
        proof_segments = []
        changed_ranges = None
        mapped_verify_times = None
        # A tray upload can appear twice in assets under different storage
        # keys (main original + reusable video clip) while carrying the exact
        # same sha256.  On a final the original is already local; let every
        # byte-identical key reuse it.  This is not enabled for previews (their
        # main input is a proxy, not byte-identical) or cleaned sources.
        asset_locals = {}
        if variant == "final" and src_local and src_asset \
                and src_asset.get("storage_key") == original.get("storage_key") \
                and src_sha and src_sha != "canvas":
            for key in worker_db.run(dbx.project_asset_keys_by_sha,
                                     project_id, src_sha):
                asset_locals[key] = src_local
        if original and src_local and not clean_key and src_asset:
            key = original["storage_key"]
            if src_asset.get("storage_key") == key:
                asset_locals[key] = src_local
            elif variant == "preview" and not is_canvas:
                pending = _pending_original_aliases(
                    edl_row["json"], original, src_asset, src_local)
                if pending:
                    asset_locals.update(pending)
                    print(f"[render {job_id}] preview: windows that name the "
                          "original read the proxy", flush=True)
        if proof_only:
            out_dur, requested_ranges, changed_ranges, mapped_verify_times = \
                _render_changed_sections(
                    job_id, edl_row, index, src_local, workdir,
                    patch_locals, out_local,
                    job["payload"].get("check_ranges") or [],
                    job["payload"].get("verify_times") or [],
                    progress_cb=_prog,
                    raw_pages=job["payload"].get("check_pages") or [],
                    proof_segments=proof_segments,
                    budget_s=job["payload"].get("proof_budget_s"),
                    asset_locals=asset_locals)
        # Lane D (12 Nov): a Director film whose scene plan was kept may be
        # drawn by the engine (engine_branch). Read once, here: an engine
        # film is never stitched, and today's renderer stays its fallback.
        scene_prep = engine_branch.prepare(worker_db, job, edl_row["json"],
                                           proof_only=proof_only)
        scene_on = scene_prep is not None and scene_prep.mode == "on"
        engine_drawn = False
        if not proof_only and not force and not scene_on:
            try:
                prev_asset = worker_db.run(dbx.latest_render_asset,
                                           project_id, variant)
                pm = (prev_asset or {}).get("meta") or {}
                prev_v = pm.get("edl_version")
                if prev_asset and prev_v is not None \
                        and int(prev_v) != version \
                        and pm.get("src_sha256") == src_sha \
                        and not pm.get("engine") \
                        and (variant != "preview" or
                             pm.get("quality", "draft") == _PREVIEW_QUALITY.get()) \
                        and storage.exists(prev_asset["storage_key"]):
                    prev_row = worker_db.run(dbx.get_edl_version, project_id,
                                             int(prev_v))
                    _pout = Timeline(
                        prev_row["json"].get("keep") or [],
                        prev_row["json"].get("inserts") or [],
                        prev_row["json"].get("speed")).out_duration \
                        if prev_row else 0.0
                    fp_now = _caption_index_fp(prev_row["json"], index) \
                        if prev_row else None
                    if prev_row \
                            and (is_canvas_program(edl_row["json"]) or
                                 delivery_canvas_current(prev_asset, variant)) \
                            and outro_current(pm, variant) \
                            and audio_peak_current(pm, prev_row["json"]) \
                            and master_current(pm, prev_row["json"],
                                               *src_shape) \
                            and title_shadow_current(pm, prev_row["json"]) \
                            and shaping_current(pm, prev_row["json"]) \
                            and transitions_current(pm, prev_row["json"]) \
                            and camera_current(pm, prev_row["json"], index) \
                            and block_clock_current(pm, prev_row["json"]) \
                            and captions_current(pm, prev_row["json"]) \
                            and music_tail_current(pm, prev_row["json"],
                                                   _pout) \
                            and legibility_current(pm, prev_row["json"]) \
                            and carry_current(pm, prev_row["json"]) \
                            and follow_current(pm, prev_row["json"]) \
                            and cards_current(pm, prev_row["json"]) \
                            and patch_clock_current(pm, prev_row["json"]) \
                            and lost_effects_current(pm) \
                            and handoff_current(pm, prev_row["json"], index) \
                            and watermark_current(pm, variant, is_paid,
                                                  wm_settings) \
                            and finish_current(prev_asset, variant) \
                            and analysis_current(pm, prev_row["json"],
                                                 lambda: index) \
                            and (variant != "preview" or _same_preview_frame(
                                prev_asset, edl_row["json"], src_local)) \
                            and _same_export_target(variant, prev_row["json"],
                                                    edl_row["json"]) \
                            and (fp_now is None
                                 or pm.get("caption_fp") == fp_now):
                        out_dur = _reuse_picture_with_new_audio(
                            prev_row["json"], edl_row["json"], prev_asset,
                            index, src_local, workdir, out_local,
                            preview=(variant == "preview"), progress_cb=_prog,
                            cancelled_cb=_cancelled,
                            asset_locals=asset_locals)
                        if out_dur is not None:
                            reused_visual_meta = pm
                        if out_dur is None and not want_wm \
                                and look_current(pm) \
                                and pm.get("preview_enc",
                                           PREVIEW_ENCODE_BEFORE_STAMPS) \
                                == preview_encode_stamp():
                            out_dur = _stitched_preview(
                                job_id, edl_row, prev_row, prev_asset, index,
                                src_local, workdir, patch_locals, out_local,
                                preview=(variant == "preview"))
                        if out_dur is not None:
                            stitched_from = int(prev_v)
                            stitched_devices = (pm.get("devices"),
                                                prev_row["json"])
            except Exception as se:
                print(f"[render {job_id}] stitch eligibility failed "
                      f"({str(se)[:160]}) — full render", flush=True)
                out_dur = None
        if out_dur is None and scene_on:
            def _scene_finish(engine_out, out_path):
                # Today's brand step, untouched: watermark, end card,
                # loudness and the variant's encode, on a pass-through EDL.
                fdir = os.path.join(workdir, "scene_finish")
                os.makedirs(fdir, exist_ok=True)
                return render_edl(engine_branch.pass_through(engine_out), {},
                                  engine_out, out_path, fdir,
                                  preview=(variant == "preview"),
                                  progress_cb=_prog, want_wm=want_wm,
                                  wm_settings=wm_settings,
                                  cancelled_cb=_cancelled)

            def _scene_verify(path, dur):
                try:
                    sdur = media.duration_of(src_local) if src_local else None
                except Exception:  # noqa: BLE001
                    sdur = None
                _verify_render(edl_row["json"], path, dur, job_id, variant,
                               src_path=src_local, src_dur=sdur)
            out_dur = engine_branch.draw(
                scene_prep, worker_db, src_local=src_local,
                out_local=out_local, variant=variant, finish=_scene_finish,
                verify=_scene_verify, sdir=os.path.join(workdir, "scene"))
            engine_drawn = out_dur is not None
            timings["engine"] = dict(scene_prep.info, drawn=engine_drawn)
            # None: the fault is filed, and the same EDL renders below.
        if out_dur is None:
            out_dur = render_edl(edl_row["json"], index, src_local,
                                 out_local, workdir,
                                 preview=(variant == "preview"),
                                 progress_cb=_prog, want_wm=want_wm,
                                 wm_settings=wm_settings,
                                 cancelled_cb=_cancelled,
                                 patch_locals=patch_locals,
                                 asset_locals=asset_locals)
        _mark("encode_s")
        if not _still_ours(91):
            raise dbx.JobLeaseLost(
                "job was cancelled or handed to another worker")

        # Render verification: the output must be the expected length and must
        # not be newly-black vs the source. On failure this raises, so the
        # worker retries the encode once (MAX_ATTEMPTS_MEDIA) before surfacing a
        # real error — a visually broken render never uploads silently.
        try:
            src_dur = media.duration_of(src_local) if src_local else None
        except Exception:
            src_dur = None
        try:
            if not proof_only:
                _verify_render(edl_row["json"], out_local, out_dur, job_id,
                               variant, src_path=src_local, src_dur=src_dur)
        except media.MediaError as ve:
            # Round 97 (#3): a STITCHED preview that fails verification must
            # never surface — the full render is the always-correct fallback
            # and it belongs INSIDE this job. Before this, a bad stitch
            # failed the job, the queue retried it onto the same bad path,
            # and one user watched the same red error three times in a row.
            # Only a stitch gets this second chance: a full render that
            # verifies wrong is a real defect and must keep raising.
            if stitched_from is None:
                raise
            print(f"[render {job_id}] stitched preview failed verification "
                  f"({str(ve)[:160]}) — running the full render in-job",
                  flush=True)
            stitched_from = None
            reused_visual_meta = {}
            stitched_devices = None
            out_dur = render_edl(edl_row["json"], index, src_local,
                                 out_local, workdir,
                                 preview=(variant == "preview"),
                                 progress_cb=_prog, want_wm=want_wm,
                                 wm_settings=wm_settings,
                                 cancelled_cb=_cancelled,
                                 patch_locals=patch_locals,
                                 asset_locals=asset_locals)
            _verify_render(edl_row["json"], out_local, out_dur, job_id,
                           variant, src_path=src_local, src_dur=src_dur)
        if not proof_only:
            # p6786 (#3009): the export's frame rate, made before the upscale so new frames are drawn at the
            # render's size; a preview shows the same motion the export will have
            try:
                rate = conform_frame_rate(edl_row["json"], out_local, workdir,
                                          preview=(variant == "preview"),
                                          cancelled_cb=lambda: _abandoned[0])
            except dbx.JobLeaseLost:
                raise
            except Exception as re_:  # noqa: BLE001 - the rendered file at its own rate still ships
                rate = None
                print(f"[render {job_id}] frame rate not conformed "
                      f"({str(re_)[:160]})", flush=True)
            if rate:
                print(f"[render {job_id}] frame rate {rate['from']:g} -> "
                      f"{rate['to']:g} fps ({rate['how']})", flush=True)
        if variant == "final" and not proof_only:
            # #861: "enhance the video quality to 2k" exports a 2K file
            upscaled = delivery_upscale(edl_row["json"], out_local, workdir,
                                        cancelled_cb=_cancelled)
            if upscaled:
                print(f"[render {job_id}] delivered at "
                      f"{upscaled[0]}x{upscaled[1]}", flush=True)
        _mark("verify_s")
        # The delivered sound holds the true-peak ceiling (true_peak): the
        # master's limiter holds on the lossless mix, the AAC encode can
        # overshoot it by several dB, so the encoded file itself is measured
        # and, when over, its sound alone is re-limited (picture copied).
        tp_guard = None
        # A preview's sound is measured ONCE (B4, 16 Nov 2026): the audio QC
        # pass (silencedetect + ebur128 peak=true) is the peak guard's first
        # reading and, when the guard leaves the file as it is, the QC record
        # below. On p5857's 59-minute preview the two passes cost 30 s + 100 s.
        qc_pass = None
        # The passes run on the sound alone and the picture is joined back once, after the last
        # one; each version of the sound is measured once (#93, p6895).
        import mastering
        readings = mastering.Readings()
        sound = out_local if proof_only else true_peak.sound_alone(out_local, workdir)
        sound_changed = False
        coder = true_peak.DRAFT_CODER if variant == "preview" else None
        if not proof_only and variant == "preview":
            qc_pass = readings.text(sound)
        if not proof_only:
            try:
                tp_guard = true_peak.guard(
                    sound, bitrate=("128k" if variant == "preview"
                                    else "192k"), workdir=workdir,
                    measured=audio_qc.true_peak_of(qc_pass),
                    meter=readings.peak, coder=coder)
            except Exception as tpe:  # noqa: BLE001 — never fails a render
                print(f"[render {job_id}] true-peak guard skipped "
                      f"({str(tpe)[:160]})", flush=True)
                tp_guard = None
            if tp_guard and tp_guard.get("passes"):
                sound_changed = True
                print(f"[render {job_id}] true peak {tp_guard['tp_in']} -> "
                      f"{tp_guard['tp']} dBTP (limiter "
                      f"{tp_guard['limit_dbfs']} dBFS, "
                      f"{tp_guard['passes']} pass(es))", flush=True)
        if not proof_only and master_loudness(edl_row["json"], *src_shape) \
                and not ambient_program(edl_row["json"], out_local):
            # (a program whose sound is only room tone stays at its recorded
            # level: render_edl measured its bed and left it unmastered)
            master_guard = mastering.guard(sound, workdir,
                bitrate="128k" if variant == "preview" else "192k",
                read=readings, coder=coder)
            if master_guard and master_guard.get("passes"):
                sound_changed = True
            if master_guard and tp_guard:
                tp_guard["mastering"] = master_guard
        if sound_changed:
            if variant == "preview":
                qc_pass = readings.text(sound)      # QC reads the corrected sound
            true_peak.join_sound(out_local, sound, workdir)
        if sound != out_local and os.path.exists(sound):
            os.remove(sound)
        # The export's size target (EDL export.max_size_mb): the file that
        # ships is measured, and re-encoded until it fits (fit_export_size).
        size_fit = None
        if variant == "final" and not proof_only:
            try:
                size_fit = fit_export_size(edl_row["json"], out_local,
                                           workdir,
                                           cancelled_cb=_cancelled)
            except dbx.JobLeaseLost:
                raise
            except Exception as fe:  # noqa: BLE001 — never fails an export
                # The verified file at out_local ships (fit_export_size puts
                # it back when a pass fails); its size is measured and
                # reported honestly, so the customer gets the film and the
                # true number instead of a failed export.
                size_fit = export_fit_failed_report(edl_row["json"],
                                                    out_local, fe)
            if size_fit:
                print(f"[render {job_id}] {export_size_text(size_fit)}",
                      flush=True)
        _mark("true_peak_s")
        # No more frame/audio writes follow the peak guard. Send these exact
        # bytes while the evidence sheets read them; all sheets and all checks
        # still finish, with the same publication/lease gates below.
        if not _still_ours(94):
            raise dbx.JobLeaseLost("job was cancelled or handed to another worker")
        stamp = _render_stamp(job_id)
        render_key = f"media/{project_id}/{stamp}.mp4"
        uploaded_keys = artifact_uploads.keys
        artifact_uploads.submit(out_local, render_key, "video/mp4", "video_upload_s")
        try:
            fx_devices = fxgraph.job_report(
                edl_row["json"], fx_rows,
                *(stitched_devices or (None, None)))
        except Exception as fe:  # noqa: BLE001 — a report never fails a job
            print(f"[render {job_id}] devices report skipped "
                  f"({str(fe)[:160]})", flush=True)
            fx_devices = []

        out_info = media.probe(out_local)
        picture_qc_res = None
        def picture_checks():
            nonlocal picture_qc_res
            with _measure_render_detail("picture_qc_total_s"):
                # The picture side of the same deterministic review (render_qc):
                # clipped faces, single-frame jumps off a cut, the end card and the
                # watermark this variant should carry — measured on the file that
                # ships, advisory to the editor, never a change to the edit.
                if not proof_only and variant in ("preview", "final"):
                    picture_qc_res = picture_qc(
                        edl_row["json"], index, out_local, out_info, variant,
                        want_wm, wm_settings, src_shape, job_id, src_path=src_local)
                    # Tool defects (owner, 9 Nov 2026): a caption plate or shadow
                    # off its text, text cut by the frame, overlapping items.
                    # Evidence for ops_loop intake (cause tool:<layer>:<defect>),
                    # never a gate on this render.
                    tool_defects = caption_tool_defects(
                        edl_row["json"], index, workdir, out_info, out_dur,
                        job_id)
                    if tool_defects:
                        picture_qc_res = dict(picture_qc_res or {},
                                              tool_defects=tool_defects)

        # Nothing below rewrites the movie. The identical picture checks can
        # run while the caller builds evidence and waits for object uploads.
        # The context joins even when sheet/upload/lease handling raises.
        with _pending_picture_check(picture_checks) as finish_picture:
            sheet_key = reused_visual_meta.get("sheet_key")
            sheet_local = None if sheet_key else os.path.join(workdir, "result_sheet.jpg")
            # The PROGRAMME duration, not the file duration. build_result_sheet
            # samples at duration*(i+0.5)/9, so with the file duration the last
            # tile of any render under ~45s lands on the end card — and the
            # vision self-check that reads this sheet is told to flag
            # unexpected black frames. It would report the branding as a defect
            # and the agent would tell the user their video is broken.
            sheet_dur = max(0.1, out_dur - (0.0 if proof_only else
                                            outro_seconds(variant == "preview")))
            # A complete preview deserves more than nine clock samples. Build a
            # compact visual screening plan from the actual edit decisions and
            # spread it across 4x4 pages. Proof renders stay intentionally narrow:
            # their numbered verify sheet answers the changed-moment question and
            # duplicating whole-program evidence would add latency and vision cost.
            screening_locals = []
            screening_frames = []
            screening_pages = []
            planned_screening = []
            if variant == "preview" and not proof_only:
                try:
                    program_dur = max(
                        0.1, out_dur - outro_seconds(variant == "preview"))
                    screening_frames = screening.plan(
                        edl_row["json"], program_dur,
                        max_frames=config.SCREENING_MAX_FRAMES,
                        base_frames=config.SCREENING_BASE_FRAMES,
                        extra_frames=(job["payload"].get("screening_frames")
                                      or []), index=index)
                    planned_screening = list(screening.pages(
                        screening_frames, config.SCREENING_PAGE_TILES))
                    screening_pages = _matching_evidence_pages(
                        reused_visual_meta.get("screening_pages"),
                        planned_screening, "frames")
                except Exception as exc:
                    print(f"[render {job_id}] screening sheets skipped: "
                          f"{str(exc)[:160]}", flush=True)
                    screening_frames = []
                    screening_pages = []
                    planned_screening = []
            vtimes = (mapped_verify_times if proof_only else
                      (job["payload"].get("verify_times") or []))
            # E3 (30 Oct 2026): the stills of these sheets in ONE decode of the
            # render (byte-identical to frame_at's; sheets.prefetch).
            try:
                sheets.prefetch(out_local, (
                    (sheets.result_sheet_times(sheet_dur) if sheet_local else [])
                    + [row["time_s"] for page in
                       ([] if screening_pages else planned_screening)
                       for row in page]
                    + [float(t) for t in vtimes or []]),
                    os.path.join(workdir, "stills"))
            except Exception:  # noqa: BLE001 — frame_at reads them instead
                pass
            try:
                if sheet_local:
                    sheets.build_result_sheet(out_local, sheet_local, sheet_dur)
            except Exception:
                sheet_local = None
            if planned_screening and not screening_pages:
                try:
                    for page_n, page in enumerate(planned_screening, 1):
                        local = os.path.join(
                            workdir, f"screening_sheet_{page_n}.jpg")
                        sheets.build_frames_sheet(
                            out_local, local,
                            [row["time_s"] for row in page], cols=4,
                            max_tiles=len(page),
                            parallelism=config.SCREENING_FRAME_PARALLELISM)
                        screening_locals.append((local, page))
                except Exception as exc:
                    print(f"[render {job_id}] screening sheets skipped: "
                          f"{str(exc)[:160]}", flush=True)
                    screening_locals = []
                    screening_frames = []
                    screening_pages = []
            # Round 81: the dispatcher may name the exact output seconds its edit
            # changed (edl_diff.verify_plan); frames pulled HERE cost a few seeks
            # on a file we already hold, where pulling them dispatcher-side would
            # mean downloading the whole render to the box that must never decode
            # video. Best-effort like the sheet — a render never fails over its
            # own review artwork, and an executor that predates this field simply
            # ignores it.
            verify_local = None
            if vtimes:
                try:
                    verify_local = os.path.join(workdir, "verify_sheet.jpg")
                    sheets.build_frames_sheet(out_local, verify_local, vtimes)
                except Exception:
                    verify_local = None
            caption_local = None
            caption_locals = []
            caption_times = []
            caption_pages = []
            if not proof_only and variant == "preview" \
                    and edl_row["json"].get("captions"):
                try:
                    caption_times = _bounded_review_times(
                        caption_review_times(edl_row["json"], index, workdir,
                                             out_dur, max_times=0),
                        config.CAPTION_REVIEW_MAX_FRAMES)
                    if caption_times:
                        planned_pages = [caption_times[offset:offset + 16]
                                         for offset in range(0, len(caption_times), 16)]
                        caption_pages = _matching_evidence_pages(
                            reused_visual_meta.get("caption_pages"),
                            planned_pages, "times")
                        if not caption_pages:
                            try:
                                sheets.prefetch(out_local, caption_times,
                                                os.path.join(workdir, "stills"))
                            except Exception:  # noqa: BLE001
                                pass
                        for page_n, page_times in enumerate(
                                [] if caption_pages else planned_pages, 1):
                            local = os.path.join(
                                workdir, f"caption_sheet_{page_n}.jpg")
                            sheets.build_frames_sheet(
                                out_local, local, page_times, cols=4,
                                max_tiles=len(page_times),
                                parallelism=config.SCREENING_FRAME_PARALLELISM)
                            caption_locals.append((local, page_times))
                        caption_local = caption_locals[0][0] if caption_locals else None
                except Exception:
                    caption_local = None
                    caption_locals = []
                    caption_times = []
                    caption_pages = []
            if reused_visual_meta:
                detail["reused_visual_evidence_pages"] = (
                    int(bool(sheet_key)) + len(screening_pages) + len(caption_pages))
            sheets.release(out_local)
            _mark("sheet_s")

            # The render itself can finish in the narrow window between progress
            # ticks and a dispatcher deploy. Never upload or register those stale
            # bytes: they are both storage churn and a result nobody can consume.
            if not _still_ours(95):
                artifact_uploads.wait()
                storage.delete_keys(uploaded_keys)
                raise dbx.JobLeaseLost(
                    "job was cancelled or handed to another worker")

            # Cancellation may remove only this job's objects. Reused evidence is
            # still owned by earlier completed renders and their issued receipts.
            def upload_output(local, key, mime):
                artifact_uploads.submit(local, key, mime)

            if sheet_local and os.path.exists(sheet_local):
                sheet_key = f"media/{project_id}/{stamp}_s.jpg"
                upload_output(sheet_local, sheet_key, "image/jpeg")
            verify_sheet_key = None
            if verify_local and os.path.exists(verify_local):
                verify_sheet_key = f"media/{project_id}/{stamp}_vf.jpg"
                upload_output(verify_local, verify_sheet_key, "image/jpeg")
            for page_n, (local, page_times) in enumerate(caption_locals, 1):
                if not os.path.exists(local):
                    continue
                key = f"media/{project_id}/{stamp}_cap{page_n}.jpg"
                upload_output(local, key, "image/jpeg")
                caption_pages.append({"key": key, "times": page_times})
            caption_sheet_key = (caption_pages[0]["key"]
                                 if caption_pages else None)
            for page_n, (local, page) in enumerate(screening_locals, 1):
                if not os.path.exists(local):
                    continue
                key = f"media/{project_id}/{stamp}_scr{page_n}.jpg"
                upload_output(local, key, "image/jpeg")
                screening_pages.append({"key": key, "frames": page})
            upload_wait = time.monotonic()
            artifact_uploads.wait()
            timings["upload_wait_s"] = round(time.monotonic() - upload_wait, 3)
            timings.update(artifact_uploads.seconds)
            if not _still_ours(96):
                storage.delete_keys(uploaded_keys)
                raise dbx.JobLeaseLost(
                    "job was cancelled or handed to another worker")
            _mark("upload_s")

            digest = hashlib.sha256()
            with open(out_local, "rb") as rendered_file:
                for block in iter(lambda: rendered_file.read(1024 * 1024), b""):
                    digest.update(block)
            render_sha = digest.hexdigest()
            # Publish the immutable film and its deterministic checks together.
            # A customer-visible row must never depend on a later best-effort write.
            audio_qc_res = None
            craft_report = None
            listen_keys = []

            def check_fields():
                return {"listen_keys": [item["key"] for item in listen_keys],
                        "listen_clips": listen_keys,
                        "audio_qc": audio_qc_res,
                        "craft_report": craft_report,
                        "picture_qc": picture_qc_res}

            def sound_checks():
                nonlocal audio_qc_res, listen_keys, craft_report
                # Deterministic measurements are always-on.  When the edit authors
                # music/SFX/voiceover, also cut a few tiny excerpts while the finished
                # render is already local.  The dispatcher can hand those to the
                # bounded audio reviewer without downloading/decoding the whole MP4.
                # These clips are evidence, never a render gate, and failures here do
                # not fail the valid preview.
                if variant == "preview" and not proof_only:
                    try:
                        _explicit = ((edl_row["json"].get("master") or {})
                                     .get("loudness"))
                        audio_qc_res = audio_qc.measure(
                            out_local, duration_s=out_dur, analysis=qc_pass,
                            master=(master_loudness(edl_row["json"], *src_shape)
                                    or _explicit),
                            silent_by_design=silent_by_design(
                                edl_row["json"], index,
                                lambda key: _insert_asset_meta(
                                    worker_db, project_id, key)))
                    except Exception:
                        audio_qc_res = None
                    authored = edl_row["json"]
                    has_designed_audio = bool(
                        authored.get("music") or authored.get("sfx") or
                        authored.get("voiceover"))
                    if has_designed_audio and audio_model_review:
                        review_times = list(vtimes or [])
                        # Ensure the bounded actual-audio listener hears the beginning,
                        # middle and end of the final mix even when all authored SFX
                        # happen near the opening. Event times below then compete on
                        # real program position rather than insertion order.
                        review_times.extend(
                            out_dur * fraction for fraction in (0.08, 0.5, 0.92))
                        # The dispatcher already maps measured Blueprint sequence
                        # beats onto the output clock for visual screening. Reuse
                        # those same semantic anchors for the final-mix listener so
                        # intentional silence, build and payoff can be heard even
                        # when no SFX happens to create an audio event there.
                        for frame in job["payload"].get("screening_frames") or []:
                            try:
                                review_times.append(float(frame.get("time_s")))
                            except (AttributeError, TypeError, ValueError):
                                pass
                        for item, field in (
                                *((row, "start") for row in
                                  (authored.get("music") or [])),
                                *((row, "at") for row in
                                  (authored.get("sfx") or [])),
                                *((row, "start_output_s") for row in
                                  (authored.get("voiceover") or []))):
                            try:
                                review_times.append(float(item.get(field) or 0.0))
                            except (TypeError, ValueError):
                                pass
                        try:
                            for i, (ls, le) in enumerate(audio_qc.listen_windows(
                                    review_times, out_dur, max_windows=3)):
                                local = os.path.join(workdir, f"listen_{i}.mp3")
                                media.extract_audio_clip(out_local, ls, le, local)
                                key = f"media/{project_id}/{stamp}_l{i}.mp3"
                                # These excerpts are produced after the preview
                                # is visible and handed straight to its reviewer.
                                # Observe upload failures here so best-effort
                                # cleanup never leaves a receipt for absent audio.
                                storage.upload_file(local, key, "audio/mpeg")
                                uploaded_keys.append(key)
                                listen_keys.append({
                                    "key": key, "t0": round(ls, 2),
                                    "t1": round(le, 2)})
                        except Exception as exc:
                            print(f"[render {job_id}] listening excerpts skipped: "
                                  f"{str(exc)[:160]}", flush=True)
                            try:
                                storage.delete_keys(
                                    [item["key"] for item in listen_keys])
                            except Exception:
                                pass
                            listen_keys = []

                if not audio_model_review and not proof_only and variant in ("preview", "final"):
                    try:
                        import mcp_craft
                        craft_report = mcp_craft.measure(out_local, edl_row["json"],
                                                         audio_qc_res, out_dur)
                        if first_film:
                            import first_film_sound
                            craft_report["window_share"] = fitted_window_share(
                                edl_row["json"], (index or {}).get("video") or {},
                                out_info["width"], out_info["height"], float(out_info["fps"]),
                                min(out_dur, Timeline(edl_row["json"].get("keep") or [],
                                    edl_row["json"].get("inserts") or [], edl_row["json"].get("speed")).out_duration))
                            craft_report["audible_accents"] = first_film_sound.rendered_accents(
                                out_local, edl_row["json"].get("sfx") or [])
                            for track in edl_row["json"].get("music") or []:
                                key = track.get("storage_key") or ""
                                digest = hashlib.sha256(key.encode()).hexdigest()[:32]
                                local = os.path.join(workdir, f"cached_{digest}{os.path.splitext(key)[1].lower()}")
                                if not os.path.isfile(local):
                                    local = _render_asset_source(key, "music", 0, workdir)
                                if os.path.isfile(local) and first_film_sound.rendered_bed(
                                        out_local, track, local, craft_report["program_s"]):
                                    craft_report["music_present"] = True
                                    break
                    except Exception as exc:
                        if craft_report is None:
                            craft_report = {"silent": None, "no_motion_detected": None}
                        craft_report["measurement_error"] = type(exc).__name__

            def run_checks():
                active_stage[0] = "qc_s"
                sound_checks()
                finish_picture()

            run_checks()
        if first_film and variant == "preview" and not proof_only and (
                not isinstance(picture_qc_res, dict) or
                not isinstance(audio_qc_res, dict)):
            storage.delete_keys(uploaded_keys)
            raise RuntimeError("Preview QC did not finish; publication will retry")
        _mark("qc_s")
        if not _still_ours(98):
            storage.delete_keys(uploaded_keys)
            raise dbx.JobLeaseLost(
                "job was cancelled or handed to another worker")
        asset_id = worker_db.run(
            dbx.insert_asset, project_id, "render", render_key,
            sha256=render_sha,
            bytes_=os.path.getsize(out_local), duration_s=out_dur,
            width=out_info["width"], height=out_info["height"],
            fps=out_info["fps"],
            meta={"variant": asset_variant, "edl_version": version,
                  **({"render_dependency_key": dependency_key} if dependency_key else {}),
                  "render_job_id": job_id,
                  # A last-look correction can supersede the job after its
                  # first film is already visible. Keep the stages with the
                  # actual asset too, so that first-watchable latency remains
                  # measurable even if the job result becomes "superseded".
                  "render_stage_timings": dict(timings),
                  "quality": _quality_label(),
                  # What the export's size target measured (fit_export_size).
                  **({"export_size": size_fit} if size_fit else {}),
                  # A reused picture keeps the encode it was made with.
                  **({"preview_enc": reused_visual_meta.get(
                      "preview_enc", PREVIEW_ENCODE_BEFORE_STAMPS)
                      if reused_visual_meta else preview_encode_stamp()}
                     if variant == "preview" else {}),
                  "sha256": render_sha,
                  "sheet_key": sheet_key, "verify_sheet_key": verify_sheet_key,
                  "caption_sheet_key": caption_sheet_key,
                  "caption_pages": caption_pages,
                  "caption_review_times": caption_times,
                  "screening_pages": screening_pages,
                  "screening_frame_count": len(screening_frames),
                  "audio_model_review": audio_model_review,
                  **check_fields(),
                  "src_sha256": src_sha,
                  **({"engine": "scene"} if engine_drawn else {}),
                  **({"stitched_from": stitched_from}
                     if stitched_from is not None else {}),
                  "caption_fp": _caption_index_fp(edl_row["json"], index),
                  **({"changed_ranges": changed_ranges, "proof_segments": proof_segments}
                     if proof_only else {}),
                  **({"requested_ranges": requested_ranges,
                      "proof_set_id": proof_set_id}
                     if proof_only else {}),
                  "plan_omits_outro": plan in CLEAN_EXPORT_PLANS,
                  "outro_v": (config.OUTRO_VERSION
                              if not proof_only and
                              outro_seconds(variant == "preview") else 0),
                  "gfx_shape_v": config.GFX_SHAPING_VERSION,
                  "title_shadow_v": config.TITLE_SHADOW_VERSION,
                  "delivery_v": config.DELIVERY_VERSION,
                  "trans_v": config.TRANSITION_VERSION,
                  "cam_v": config.CAMERA_VERSION,
                  # A reused picture keeps the follow paths it was drawn with.
                  # ...and the crop switches it was cut with.
                  "handoff_v": (reused_visual_meta.get("handoff_v") or 0
                                if reused_visual_meta
                                else config.HANDOFF_VERSION),
                  "follow_v": (reused_visual_meta.get("follow_v") or 0
                               if reused_visual_meta
                               else config.FOLLOW_VERSION),
                  # ...and the card layouts it was drawn with.
                  "card_v": (reused_visual_meta.get("card_v") or 0
                             if reused_visual_meta
                             else config.CARD_LAYOUT_VERSION),
                  # ...and the repaint patches on the frames it drew them.
                  "patch_v": (reused_visual_meta.get("patch_v") or 0
                              if reused_visual_meta
                              else config.PATCH_CLOCK_VERSION),
                  # A reused picture keeps the block clock it was cut on.
                  "clock_v": (reused_visual_meta.get("clock_v") or 0
                              if reused_visual_meta
                              else config.BLOCK_CLOCK_VERSION),
                  # A reused picture keeps the caption clock it was drawn
                  # with (as look_v below).
                  "cap_v": (reused_visual_meta.get("cap_v") or 0
                            if reused_visual_meta
                            else config.CAPTION_TIMING_VERSION),
                  "tail_v": config.MUSIC_TAIL_VERSION,
                  # A reused picture keeps the graphics it was drawn with.
                  "legib_v": (reused_visual_meta.get("legib_v") or 0
                              if reused_visual_meta
                              else config.LEGIBILITY_VERSION),
                  # ...and the caption plan they were burned with.
                  "carry_v": (reused_visual_meta.get("carry_v") or 0
                              if reused_visual_meta
                              else config.CAPTION_CARRY_VERSION),
                  # A reused picture keeps the look it was drawn with.
                  "look_v": (reused_visual_meta.get("look_v") or 0
                             if reused_visual_meta
                             else config.RENDER_LOOK_VERSION),
                  # ...and the export finishing it was encoded with.
                  "finish_v": (reused_visual_meta.get("finish_v") or 0
                               if reused_visual_meta
                               else config.FINISH_VERSION),
                  "audio_peak_v": config.AUDIO_PEAK_VERSION,
                  # A reused picture keeps the caption plates it was drawn
                  # with.
                  "plate_v": (reused_visual_meta.get("plate_v") or 0
                              if reused_visual_meta
                              else config.CAPTION_PLATE_VERSION),
                  "master_v": config.MASTER_VERSION,
                  # The cache rules this render was made under: what the
                  # backend's final gate compares (config.RENDER_RULE_
                  # CONSTANTS).
                  "rules": render_rules(),
                  **({"tp_v": config.TRUE_PEAK_GUARD_VERSION,
                      "true_peak": tp_guard}
                     if tp_guard is not None else {}),
                  "wm_v": (0 if proof_only else
                           watermark_version(variant, is_paid, wm_settings)),
                  "wm_p": (watermark_position(wm_settings)
                           if want_wm else None),
                  **({"motion_warnings": motion_warnings[:12]}
                     if motion_warnings else {}),
                  **({"devices": fx_devices} if fx_devices else {}),
                  **({"matte_status": drawn_matte}
                     if drawn_matte in ("ready", "partial", "absent")
                     else {})})
        timings["visible_s"] = round(time.monotonic() - job_t0, 2)
        if scene_prep is not None and scene_prep.mode == "shadow" \
                and not engine_drawn:
            _start_scene_shadow(scene_prep, worker_db, job_id, edl_row,
                                src_local, variant, want_wm, wm_settings)
        _mark("register_s")
        # Completed renders, including proof reels, remain recoverable history.
        # Never delete an asset referenced by an issued receipt.
        # Deterministic mid-word audit: keep boundaries that clip a word,
        # computed straight from the index — visible in logs and to the
        # agent even if it ignored the write-time warnings. Meaningless (and
        # unsafe: index is {} with no ['video']) for a canvas program. Read
        # against the source's sound: an edge the audio-safe keep tools left
        # in a transcript word whose sound is quiet is no mid-word cut.
        mw = [] if is_canvas else audit.midword_audit(
            edl_row["json"]["keep"], index.get("words", []),
            index["video"]["duration"], source=src_local,
            frame_s=1.0 / float((index.get("video") or {}).get("fps") or 30.0),
            ducks=audit.ducked_spans(edl_row["json"]))
        if mw:
            print(f"[render {job_id}] MID-WORD AUDIT: {'; '.join(mw)}",
                  flush=True)
        return {"render_asset_id": asset_id, "sheet_key": sheet_key,
                **({"render_dependency_key": dependency_key} if dependency_key else {}),
                **({"export_size": size_fit} if size_fit else {}),
                "render_job_id": job_id, "quality": _quality_label(),
                "sha256": render_sha,
                "verify_sheet_key": verify_sheet_key,
                "caption_sheet_key": caption_sheet_key,
                "caption_pages": caption_pages,
                "caption_review_times": caption_times,
                "screening_pages": screening_pages,
                "screening_frame_count": len(screening_frames),
                "duration_s": out_dur, "edl_version": version,
                "width": out_info["width"], "height": out_info["height"],
                "variant": asset_variant, "timings": timings,
                **({"changed_ranges": changed_ranges, "proof_segments": proof_segments,
                    "requested_ranges": requested_ranges,
                    "effective_ranges": changed_ranges,
                    "proof_set_id": proof_set_id,
                    "scope": "changes"} if proof_only else {}),
                "midword_audit": mw,
                **({"motion_warnings": motion_warnings[:12]}
                   if motion_warnings else {}),
                **({"devices": fx_devices} if fx_devices else {}),
                "audio_qc": audio_qc_res, "listen_keys": listen_keys,
                "craft_report": craft_report,
                "picture_qc": picture_qc_res,
                "audio_model_review": audio_model_review,
                "rules": render_rules()}
    except Exception as exc:
        # Successful jobs have always returned stage timings. Failures used to
        # discard them, leaving a 50-minute export with only `total_s`. Attach
        # completed stages plus time spent in the active one so the
        # provider-neutral executor can persist the same evidence on failure.
        stage = active_stage[0] or "unknown_s"
        if stage not in timings:
            timings[stage] = round(time.monotonic() - t0, 2)
        timings["failed_stage"] = stage
        timings.update(detail)
        try:
            exc.runner_timings = dict(timings)
        except Exception:
            pass
        raise
    finally:
        artifact_uploads.close()
        timings.update(detail)
        _RENDER_DETAIL.reset(detail_token)
        _STEADY_SOURCE.set(False)
        motion_layer.stop_collecting(motion_token)
        fxgraph.stop_collecting(fx_token)
        matte_track.RENDER_LAUNCH.reset(launch_token)
        plate.end_source_scope(plate_token)
        try:
            sheets.release(os.path.join(workdir,
                                        f"{asset_variant}_v{version}.mp4"))
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(workdir, ignore_errors=True)

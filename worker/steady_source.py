"""Two-pass camera stabilization (vidstab), as a steadied copy of the source.

#2469 (p6589, 5 Dec 2026): the stabilize pass was single-pass ``deshake``,
which compares each frame with the previous one only. On walking handheld
footage it made the picture shakier (1.78 -> 2.04 px per frame on the
shakiest stretch), and the tool could only tell the customer that walking
"stays".

Real stabilization needs the whole camera path first: ``vidstabdetect``
measures every frame's motion, then ``vidstabtransform`` smooths that path
over ``smoothing`` frames on each side and moves each frame onto the
smoothed path, zooming in only as far as each stretch needs so that no
moved frame shows a border. Because pass two reads a transforms file, the
renderer cannot run it inside the program's single filter graph, whose
picture is already cut. It renders from a steadied copy of the source
instead, in the way it renders from a repainted copy after an erase
(``source_clean``): same duration, frames and audio, so every EDL and index
timestamp still lands on the same frame. The copy is made once per source
and smoothing, stored by content key, and every later render reuses it.
"""

import hashlib
import json
import os
import shutil
import subprocess

STEADY_VERSION = 1
# Pass one: shakiness 8 of 10 (handheld walking), accuracy 15 (best),
# stepsize 6 px (the default; finer costs time and adds nothing at 1080p).
DETECT = "vidstabdetect=shakiness=8:accuracy=15:stepsize=6:mincontrast=0.2"

_HAVE = {}
# The preview's proxy is capped at 60 fps (media._encode_proxy), so that is
# the most a customer has seen; the steadied copy is made at the same cap,
# which also keeps a 240 fps phone clip's two passes 4x shorter.
MAX_FPS = 60.0


def rate_vf(fps):
    """The filter that brings a faster source to MAX_FPS, or ''."""
    return f"fps={MAX_FPS:g}," if float(fps or 0.0) > MAX_FPS + 0.5 else ""


def available(ffmpeg="ffmpeg"):
    """True when this ffmpeg has libvidstab (the box's BtbN GPL 8.1 does)."""
    if ffmpeg not in _HAVE:
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", "-filters"],
                               capture_output=True, text=True, timeout=30)
            _HAVE[ffmpeg] = "vidstabtransform" in (r.stdout or "")
        except Exception:  # noqa: BLE001 - no ffmpeg: not available
            _HAVE[ffmpeg] = False
    return _HAVE[ffmpeg]


def smoothing_seconds(strength):
    """Seconds on each side of the smoothing window for a strength 0-1:
    from a quarter second (light, keeps intended moves crisp) to 1.5 s
    (strong, a walk reads as a glide). Kept in seconds in the EDL: the
    preview's proxy and the export's original may differ in frame rate."""
    s = min(max(float(0.5 if strength is None else strength), 0.0), 1.0)
    return round(0.25 + 1.25 * s, 3)


def smoothing_frames(seconds, fps):
    """vidstabtransform's smoothing (frames on each side) for ``seconds``
    at ``fps``."""
    f = float(fps or 30.0)
    return int(min(max(round(f * float(seconds)), 3), 900))


def frame_rate(path, ffprobe="ffprobe"):
    """The video stream's average frame rate, 30 when unreadable."""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate",
             "-of", "csv=p=0", path], capture_output=True, text=True,
            timeout=60)
        for part in (r.stdout or "").strip().split(","):
            if "/" in part:
                a, b = part.split("/")[:2]
                if float(b) > 0 and float(a) > 0:
                    return float(a) / float(b)
    except Exception:  # noqa: BLE001 - the common rate
        pass
    return 30.0


def transform_vf(trf, smoothing):
    """Pass two: move each frame onto the smoothed path, zoom in only as far
    as each stretch needs to hide its borders, changing the zoom slowly
    (optzoom=2, zoomspeed 0.2 % a frame), and restore the edge detail that
    interpolation softens. One fixed zoom (optzoom=1) is sized for the
    shakiest stretch and magnified the calm ones: p6589's opening read
    1.16 -> 1.50 px of shake with it, 1.16 -> 0.92 px with this."""
    return (f"vidstabtransform=input='{trf}':smoothing={int(smoothing)}:"
            "optzoom=2:zoomspeed=0.2:interpol=bicubic:crop=black,"
            "unsharp=5:5:0.6:3:3:0")


def detect(src, trf, seek=None, dur=None, ffmpeg="ffmpeg", timeout=None,
           pre=""):
    """Pass one over ``src`` (or its window from ``seek`` for ``dur``);
    ``pre`` (rate_vf) runs before it, as it must before pass two."""
    head = []
    if seek is not None:
        head += ["-ss", f"{max(0.0, float(seek)):.3f}"]
    if dur is not None:
        head += ["-t", f"{float(dur):.3f}"]
    r = subprocess.run(
        [ffmpeg, "-v", "error", "-y", *head, "-i", src, "-map", "0:v:0",
         "-vf", f"{pre}{DETECT}:result='{trf}'", "-f", "null", "-"],
        capture_output=True, timeout=timeout)
    if r.returncode != 0 or not os.path.exists(trf):
        raise RuntimeError("vidstabdetect: " + (r.stderr or b"").decode(
            errors="replace")[-240:])
    return trf


def _colour_args(src, ffprobe="ffprobe"):
    """The source's colour tags, carried onto the copy so the render reads
    its colour exactly as it reads the original's (HLG / PQ / BT.709)."""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries",
             "stream=color_primaries,color_transfer,color_space,color_range",
             "-of", "json", src], capture_output=True, text=True, timeout=60)
        st = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
    except Exception:  # noqa: BLE001 - untagged: the encoder's defaults
        return []
    out = []
    for key, flag in (("color_primaries", "-color_primaries"),
                      ("color_transfer", "-color_trc"),
                      ("color_space", "-colorspace"),
                      ("color_range", "-color_range")):
        v = st.get(key)
        if v and v != "unknown":
            out += [flag, v]
    return out


def make_steady(src, dst, smoothing, workdir, final=False, ffmpeg="ffmpeg",
                ffprobe="ffprobe", timeout=None):
    """Write the steadied copy of ``src`` to ``dst``: both passes over the
    whole source, the same frames on the same clock, the audio copied."""
    os.makedirs(workdir, exist_ok=True)
    trf = os.path.join(workdir, "steady.trf")
    pre = rate_vf(frame_rate(src, ffprobe))
    detect(src, trf, ffmpeg=ffmpeg, timeout=timeout, pre=pre)
    tmp = dst + ".part.mov"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", src,
           "-map", "0:v:0", "-map", "0:a?",
           "-vf", pre + transform_vf(trf, smoothing),
           *(["-fps_mode", "passthrough"] if not pre else []),
           "-c:v", "libx264", "-preset", "medium" if final else "veryfast",
           "-crf", "14" if final else "18", "-pix_fmt", "yuv420p",
           *_colour_args(src, ffprobe), "-c:a", "copy", tmp]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    try:
        os.remove(trf)
    except OSError:
        pass
    if r.returncode != 0:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError("vidstabtransform: " + (r.stderr or b"").decode(
            errors="replace")[-240:])
    os.replace(tmp, dst)
    return dst


def steady_key(src_key, smoothing):
    """Content key of the steadied copy of the source at ``src_key``."""
    h = hashlib.sha1(f"{src_key}|{int(smoothing)}|v{STEADY_VERSION}"
                     .encode()).hexdigest()[:24]
    return f"derived/steady/{h}.mov"


def edl_pass(edl_json):
    """The EDL's two-pass stabilize entry, or None (no pass, or the older
    in-graph deshake pass)."""
    fx = (edl_json or {}).get("effects") or {}
    for st in fx.get("stylize") or []:
        if isinstance(st, dict) and st.get("kind") == "stabilize" \
                and st.get("method") == "vidstab" and st.get("smoothing_s"):
            return st
    return None


def materialize(src_local, src_key, smoothing_s, workdir, final=False,
                storage=None, log=print):
    """A local path to the steadied copy of the source: fetched when an
    earlier render already made it, made (and stored for the next render)
    otherwise. ``src_local`` may be a URL; ffmpeg reads it by range."""
    smoothing = smoothing_frames(smoothing_s,
                                 min(frame_rate(src_local), MAX_FPS))
    key = steady_key(src_key or src_local, smoothing)
    local = os.path.join(workdir, "steady_src.mov")
    if storage is not None:
        try:
            if storage.exists(key):
                storage.download_to(key, local)
                return local
        except Exception as e:  # noqa: BLE001 - make it here instead
            log(f"[steady] stored copy {key} unreadable ({str(e)[:120]}); "
                "making it again")
    make_steady(src_local, local, smoothing,
                os.path.join(workdir, "steady_work"), final=final)
    shutil.rmtree(os.path.join(workdir, "steady_work"), ignore_errors=True)
    if storage is not None:
        try:
            storage.upload_file(local, key, "video/quicktime")
        except Exception as e:  # noqa: BLE001 - this render still has it
            log(f"[steady] could not store {key} ({str(e)[:120]}); the next "
                "render makes it again")
    return local

"""Inserts that play the main upload get the main upload's repaint.

p6933 (#2069 replay q1225-c23, 25 Dec 2026): "Remove the water mark". The
erase repainted "clideo.com" over the whole source, yet it read clearly at
8.7-15.3 s of the film. The first cut plays part of the upload as an INSERT
(its spine blocks name the original's own key, `originals/<project>/...`,
from a source second), and repaint patches are overlaid on the main track's
input only, so every insert of the same footage kept the mark. The stitched
preview did not count those seconds as changed either.

Here, before the graph is built, each insert that plays the main upload gets
the patches that cover its source seconds laid over its own window (scaled
to its frame, a cropped patch at its place), and the graph reads that clip.
Nothing about the insert's place, length or sound changes.
"""

import hashlib
import os
import subprocess

MARGIN_S = 0.5
MAIN_PREFIXES = ("originals/", "proxies/")


def plays_main(item, main_duration, probe):
    """Is this insert the main upload itself? Its key is an original or a
    proxy, and its clip runs as long as the main source (a replaced or a
    second upload does not)."""
    if (item or {}).get("kind") != "video" or item.get("hold"):
        return False
    key = str(item.get("asset_key") or "")
    if not key.startswith(MAIN_PREFIXES):
        return False
    try:
        d = float(probe().get("duration") or 0.0)
    except Exception:  # noqa: BLE001 - unknown: leave the insert as it is
        return False
    return main_duration > 0 and abs(d - float(main_duration)) <= 0.25


def _span(item):
    start = max(0.0, float(item.get("source_start_s") or 0.0))
    rate = float(item.get("rate") or 1.0)
    return start, start + float(item["duration_s"]) * rate


def covering(patches, item):
    """The patches whose source window meets this insert's source seconds."""
    a, b = _span(item)
    return [p for p in patches
            if float(p["src_start"]) < b and float(p["src_end"]) > a]


def _dims(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=60).stdout.strip()
    w, h = (int(v) for v in out.split(",")[:2])
    return w, h


def patch_insert(local, item, patches, workdir, crop_of=None):
    """(clip, item re-timed onto it): the insert's window of ``local`` with
    ``patches`` [(patch item, patch clip)] laid over it on the source clock."""
    start, end = _span(item)
    begin = max(0.0, start - MARGIN_S)
    span = (end - begin) + MARGIN_S
    iw, ih = _dims(local)
    tag = hashlib.sha1("|".join(
        [str(item.get("asset_key")), f"{begin:.3f}", f"{span:.3f}"]
        + [f"{p.get('id')}:{p.get('fp')}:{os.path.basename(c)}" for p, c in patches]
    ).encode()).hexdigest()[:20]
    out = os.path.join(workdir, f"insert_patched_{tag}.mp4")
    if not os.path.exists(out):
        args = ["ffmpeg", "-v", "error", "-y", "-ss", f"{begin:.3f}", "-t", f"{span:.3f}",
                "-i", local]
        parts, last = ["[0:v]setpts=PTS-STARTPTS[b0]"], "b0"
        for k, (p, clip) in enumerate(patches, start=1):
            args += ["-i", clip]
            off = float(p["src_start"]) - begin
            crop = crop_of(clip) if crop_of else None
            if crop:
                cx, cy, cw, ch, fw, fh = crop
            else:
                cw, ch = _dims(clip)
                cx = cy = 0
                fw, fh = cw, ch
            sx, sy = iw / float(fw), ih / float(fh)
            pw, ph = max(2, int(round(cw * sx / 2)) * 2), max(2, int(round(ch * sy / 2)) * 2)
            x, y = int(round(cx * sx)), int(round(cy * sy))
            head = (f"trim=start={-off:.4f},setpts=PTS-STARTPTS" if off < 0
                    else f"setpts=PTS-STARTPTS+{off:.4f}/TB")
            parts.append(f"[{k}:v]{head},scale={pw}:{ph}[p{k}]")
            parts.append(f"[{last}][p{k}]overlay=x={x}:y={y}:eof_action=pass[b{k}]")
            last = f"b{k}"
        args += ["-filter_complex", ";".join(parts), "-map", f"[{last}]", "-map", "0:a?",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p",
                 "-c:a", "copy", out]
        r = subprocess.run(args, capture_output=True, timeout=600)
        if r.returncode != 0 or not os.path.exists(out):
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[-300:])
    # the key and second it was cut from travel with it: the person matte
    # (matte_track.main_insert_source) reads the upload's own seconds
    new = dict(item, source_start_s=round(start - begin, 4),
               asset_key=f"patched-insert/{tag}.mp4",
               main_src_key=item.get("main_src_key") or item.get("asset_key"),
               main_src_start_s=item.get("main_src_start_s", start))
    return out, new


def patch_main_inserts(inserts, patches, patch_locals, main_duration, fetch, probe, workdir,
                       crop_of=None):
    """(inserts, {synthetic key: local}): ``inserts`` with every insert that
    plays the main upload re-pointed at its repainted window. An insert that
    cannot be repainted keeps its own read, and the log says why."""
    if not inserts or not patches:
        return inserts, {}
    out, extra = [], {}
    for n, item in enumerate(inserts):
        try:
            if item.get("kind") != "video":
                out.append(item)
                continue
            cover = [(p, (patch_locals or {}).get(p["id"])) for p in covering(patches, item)]
            cover = [(p, c) for p, c in cover if c and os.path.exists(c)]
            if not cover:
                out.append(item)
                continue
            local = fetch(item["asset_key"], n)
            if not plays_main(item, main_duration, lambda: probe(local)):
                out.append(item)
                continue
            clip, new = patch_insert(local, item, cover, workdir, crop_of=crop_of)
            extra[new["asset_key"]] = clip
            out.append(new)
        except Exception as exc:  # noqa: BLE001 - the insert still plays
            print(f"[render] insert {item.get('id')}: repaint not laid over it "
                  f"({str(exc)[:160]})", flush=True)
            out.append(item)
    return out, extra

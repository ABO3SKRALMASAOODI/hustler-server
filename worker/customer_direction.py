"""The Studio editor authors workflow devices in program time. Draw them
against the current cut at render time so a later trim, grade or crop is visible."""
import functools
import hashlib
import json
import os
import shutil
import tempfile
import sys

from timeline import Timeline


def windows(moments, duration):
    """Group overlapping devices so the palette can compose and seat them together."""
    groups = []
    for moment in sorted(moments, key=lambda m: m["start"]):
        start, end = max(0., moment["start"]), min(duration, moment["end"])
        if end <= start:
            continue
        # A native video overlay needs 0.2 s. Pad its plate, not the device.
        end_plate = min(duration, max(end, start + 0.21))
        start_plate = max(0., min(start, end_plate - 0.21))
        if groups and start_plate <= groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], end_plate)
            groups[-1][2].append(moment)
        else:
            groups.append([start_plate, end_plate, [moment]])
    return groups


def draw_plate(path, out, moments, start, work):
    import media
    from scene import SceneFault, palette, render
    from customer_craft import CONTROLS
    info = media.probe(path)
    fps = info["fps"]
    n = max(1, round(info["duration"] * fps))
    w, h = info["width"], info["height"]
    shot = {"id": "take", "k": "shot", "f": [0, n], "pic": "main",
            "src": [0., n / fps], "crop": [0, 0, 1, 1]}
    scene = {"l1": 1, "sid": "customer", "seed": 7, "fps": fps, "frame": [w, h],
             "dur_f": n, "assets": {"main": {"kind": "video", "path": path, "w": w,
             "h": h, "dur": info["duration"], "fps": fps}}, "spine": [], "voices": {},
             "items": [shot], "sound": [], "film": {}, "workflow_text_layout": True}
    asks = []
    for i, m in enumerate(moments):
        ask = {"id": f"beat{i}", "dev": m["device"],
               "f": [round((m[k] - start) * fps) for k in ("start", "end")]}
        ask.update({k: v for k, v in (m.get("controls") or {}).items()
                    if k in CONTROLS and isinstance(v, (str, int, float))})
        if m.get("text"):
            ask["text"] = m["text"]
        if m.get("color"):
            ask["c"] = m["color"]
        asks.append(ask)
    directed, receipt = palette.apply(scene, work, asks=asks)
    if any(r["done"] for r in receipt):
        try:
            render(directed, work, out, tier="inter", audio=False, use_cache=False)
        except SceneFault as exc:
            if exc.code != "gl" or not sys.platform.startswith("linux"):
                raise
            render(directed, work, out, tier="inter", audio=False, use_cache=False,
                   env={"LIBGL_ALWAYS_SOFTWARE": "1"})
    return receipt


@functools.lru_cache(maxsize=128)
def _file_digest(dev, inode, size, mtime, path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _digest(path):
    st = os.stat(path)
    return _file_digest(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, path)


DIRECTION_PLATE_VERSION = 2  # Bump for renderer or direction palette changes.


def materialize(edl, index, source, work, preview, locals_, patches, cancelled):
    """Produce temporary local plates below captions and above the picture.
    The parent renderer owns these files and the original audio/master."""
    import renderer
    import stitch
    import config
    from scene import segments
    from scene.compile import ENGINE_VERSION, shaders_sha

    clean = dict(edl)
    moments = clean.pop("direction")
    tl = Timeline(clean.get("keep") or [], clean.get("inserts") or [], clean.get("speed") or [])
    overlays = list(clean.get("overlays") or [])
    local = dict(locals_ or {})
    # Use the same bounded, swept cache as rendered scene segments.
    cache = None
    try:
        source_hash = _digest(source)
        geometry = renderer._composition_geometry(clean, source, preview)
        dependencies = {k: _digest(v) for k, v in {**(patches or {}), **local}.items()}
        versions = [config.PIPELINE_VERSION, ENGINE_VERSION, shaders_sha(), DIRECTION_PLATE_VERSION]
        cache = segments.cache_dir()
    except Exception:
        pass  # a cache or probe failure still attempts the normal render
    for group_index, (a, b, group) in enumerate(windows(moments, tl.out_duration)):
        folder = tempfile.mkdtemp(prefix="direction_", dir=work)
        plate = os.path.join(folder, "plate.mp4")
        output = os.path.join(folder, "directed.mp4")
        window = stitch.window_edl(clean, tl, a, b, render_fragment=True)
        window.update(texts=[t for t in window.get("texts") or [] if t.get("behind")],
                      vectors=[], motion=[], captions=None)
        window["effects"] = {k: v for k, v in (window.get("effects") or {}).items()
                             if k not in {"screen_frame", "picture_cards", "fade_in_s", "fade_out_s"}}
        # Source zooms happen before the plate, the bars after it.
        window["fx"] = [fx for fx in window.get("fx") or []
                        if fx.get("stage") not in {"pre_captions", "over_type"}]
        cached = None
        if cache:
            contents = [versions, window, group, a, b, geometry, source_hash, dependencies,
                        index, preview, renderer._PREVIEW_QUALITY.get()]
            signature = hashlib.sha256(json.dumps(contents, sort_keys=True, default=str).encode()).hexdigest()
            cached = segments.seg_path(cache, signature, "direction-v1")
        try:
            if cached and segments.have(cached):
                shutil.copyfile(cached, output)
            else:
                bars = renderer._FRAME_SHIFT_BARS.set(False)
                try:
                    renderer.render_edl(window, index, source, plate, folder, preview,
                                        patch_locals=patches, asset_locals=locals_, cancelled_cb=cancelled,
                                        cap_ass_override="", suppress_outro=True, render_fragment=True,
                                        discard_audio=True)
                finally:
                    renderer._FRAME_SHIFT_BARS.reset(bars)
                receipt = draw_plate(plate, output, group, a, folder)
                if cached and os.path.isfile(output):
                    try:
                        os.makedirs(os.path.dirname(cached), exist_ok=True)
                        with tempfile.NamedTemporaryFile(dir=os.path.dirname(cached)) as tmp:
                            shutil.copyfile(output, tmp.name)
                            # A concurrent reader sees complete bytes on every hit.
                            try:
                                os.link(tmp.name, cached)
                            except FileExistsError:
                                pass
                    except OSError as exc:
                        print(f"[direction] cache write skipped: {type(exc).__name__}", flush=True)
                print(f"[direction] {a:.2f}-{b:.2f}s: {receipt}", flush=True)
        except Exception as exc:
            if cancelled and cancelled():
                raise
            if os.path.exists(output):
                os.remove(output)
            # The parent can draw the accent directly even if making the base
            # plate failed. Its edited picture, captions and audio stay live.
            clean["fx"] = list(clean.get("fx") or []) + [
                {"id": f"direction_fallback_{group_index}_{j}_{round(a*1000)}",
                 "type": "accent", "kind": "white_hit", "stage": "pre_captions",
                 "start": max(a, m["start"]), "end": min(b, m["end"]), "intensity": .22}
                for j, m in enumerate(group)]
            print(f"[direction] {a:.2f}-{b:.2f}s using timeline accent ({type(exc).__name__})", flush=True)
        if os.path.isfile(output):
            key = f"direction/{os.path.basename(folder)}.mp4"
            local[key] = output
            overlays.append({"id": os.path.basename(folder), "asset_key": key,
                             "kind": "video", "start": a, "duration_s": max(0.2, b-a),
                             "x": 0.5, "y": 0.5, "scale": 1., "z_index": 1000})
    return dict(clean, overlays=overlays), local

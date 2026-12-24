"""Contact sheets: PIL grids of numbered frame thumbnails with timestamps.
These are the ONLY thing the vision model ever sees during indexing — one
call per sheet, never per-frame.

Round 69: the tiles are SAMPLE POINTS on a clock, not one-per-shot. See
worker/visual.py for why. Nothing about the cost shape changed — still 25
tiles to a sheet, still one vision call per sheet, still capped by
MAX_VISION_SHEETS."""

import os
import shutil
import threading
from concurrent import futures

from PIL import Image, ImageDraw, ImageFont

import llm
from schemas import ShotCaption

TILE_W, TILE_H = 320, 180
LABEL_H = 24
PER_SHEET = 25          # 5x5
COLS = 5


def _font(size=14):
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/System/Library/Fonts/Helvetica.ttc"):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _ts(t):
    m, s = divmod(int(t), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def build_contact_sheets(points, frame_paths, out_dir, prefix="sheet"):
    """points: [{t, ...}] in time order; frame_paths: {point index: jpeg}.
    Returns [(sheet_path, [point indexes])].

    A tile is labelled with its own index and its SOURCE timestamp, and the
    index is what comes back from the vision model — so a tile can always be
    tied to the exact instant it was pulled from, which is the whole point of
    sampling on a clock.
    """
    font = _font()
    sheets = []
    usable = [i for i in range(len(points)) if frame_paths.get(i)]
    for c0 in range(0, len(usable), PER_SHEET):
        group = usable[c0:c0 + PER_SHEET]
        rows = (len(group) + COLS - 1) // COLS
        canvas = Image.new("RGB", (COLS * TILE_W, rows * (TILE_H + LABEL_H)),
                           (12, 12, 12))
        draw = ImageDraw.Draw(canvas)
        for slot, pi in enumerate(group):
            x = (slot % COLS) * TILE_W
            y = (slot // COLS) * (TILE_H + LABEL_H)
            try:
                img = Image.open(frame_paths[pi]).convert("RGB")
                img.thumbnail((TILE_W, TILE_H))
                ox = x + (TILE_W - img.width) // 2
                oy = y + (TILE_H - img.height) // 2
                canvas.paste(img, (ox, oy))
            except Exception:
                pass
            draw.text((x + 6, y + TILE_H + 4),
                      f"#{pi}  {_ts(points[pi]['t'])}",
                      fill=(235, 235, 235), font=font)
        path = os.path.join(out_dir, f"{prefix}_{len(sheets) + 1}.jpg")
        canvas.save(path, "JPEG", quality=82)
        sheets.append((path, group))
    return sheets


CAPTION_PROMPT = """This is a contact sheet of frames sampled from one video, in time order. Each tile is labeled "#<tile id>  <timestamp>".
For EVERY tile, describe what you see. Consecutive tiles are often near-identical — describe each one on its own terms anyway, and be specific about anything that CHANGES between them (someone enters or leaves, a graphic appears, the camera moves, the screen content changes).
Reply with ONLY a JSON array, one object per tile:
[{"tile": <id>, "setting": "<where/background>", "people": "<who is visible, or 'none'>", "action": "<what is happening>", "on_screen_text": "<any visible text, or ''>", "subtitles": <true if the tile shows SUBTITLE-STYLE captions burned into the footage (styled spoken-word text, usually lower/center third) — signs, UI, watermarks and usernames do NOT count; else false>}]
Tiles present: %s"""


def _caption_one(sheet_path, ids, recorder):
    """One sheet -> {tile index: ShotCaption}. Runs on a pool thread, so it
    installs the recorder itself: llm's recorder is THREAD-LOCAL (agent lanes
    run turns concurrently), and without this every index vision call made off
    the main thread would go unrecorded — the exact blind spot round 67 fixed
    for the sequential version."""
    if recorder is not None:
        llm.set_recorder(recorder)
    try:
        # The cap is sized by the work: ~240 tokens of JSON per tile plus
        # headroom, because a fixed 1500 fits at most ~10 tiles of answer —
        # and on a reasoning model the SAME budget pays for the thinking
        # first, so every full 25-tile sheet of every real upload starved to
        # `answer: null` (Aug 3 2026: reasoning_out == 1500, zero captions,
        # blind index) while small test clips sailed through. Effort is
        # pinned low: describing tiles is transcription, not deduction, and
        # unbounded default reasoning is where the budget died.
        reply = llm.ask_vision(CAPTION_PROMPT % ids, [sheet_path],
                               max_tokens=1200 + 240 * len(ids),
                               reasoning_effort="low",
                               purpose="vision_index")
        rows = llm.extract_json_array(reply) or []
    finally:
        if recorder is not None:
            llm.set_recorder(None)
    out = {}
    for row in rows:
        try:
            # "shot" accepted too: the key was called that until round 69 and
            # a model that has seen the old shape must not silently produce
            # an index with no captions in it.
            ti = int(row.get("tile", row.get("shot")))
        except (TypeError, ValueError):
            continue
        if ti not in ids:
            continue
        out[ti] = ShotCaption(
            setting=str(row.get("setting") or "")[:200],
            people=str(row.get("people") or "")[:200],
            action=str(row.get("action") or "")[:300],
            on_screen_text=str(row.get("on_screen_text") or "")[:300],
            subtitles=bool(row.get("subtitles")),
        )
    return out


def caption_points(sheets, recorder=None, parallelism=1):
    """Caption every sheet. Returns {point index: ShotCaption}.

    Sheets are independent network calls, so they overlap: going from one
    sheet to as many as twelve would otherwise add minutes of pure round-trip
    wait to an index. One sheet failing costs that sheet's captions and
    nothing else — the same degrade-don't-fail contract the sequential
    version had.
    """
    if not llm.vision_available() or not sheets:
        return {}
    n = max(1, min(int(parallelism or 1), len(sheets)))
    out, lock = {}, threading.Lock()

    def _run(job):
        sheet_path, ids = job
        try:
            got = _caption_one(sheet_path, ids, recorder)
        except Exception as e:
            print(f"[sheets] captioning failed for {os.path.basename(sheet_path)}"
                  f": {str(e)[:160]}", flush=True)
            return
        with lock:
            out.update(got)

    if n == 1:
        for job in sheets:
            _run(job)
    else:
        with futures.ThreadPoolExecutor(max_workers=n) as pool:
            list(pool.map(_run, sheets))
    return out


def overlay_coord_grid(src_path, dst_path):
    """Burn a faint tenths grid + edge labels onto a copy of a frame.

    Round 72: every aimed tool (add_zoom cx/cy/rect, add_zoom_path,
    blur_region, text placement) takes 0-1 fractions of the frame, and the
    agent was reading those numbers off an unmarked picture by eye — a real
    launch-video edit aimed a zoom at (0.13, 0.48) for a message that sat at
    y=0.78, and the render framed empty UI with the subject clipped at the
    edge. The grid turns that guess into a measurement: the line labeled .8
    IS 0.8, and a coordinate read off the picture is the coordinate the tool
    receives. Drawn on the delivered COPY only — sources are never touched."""
    img = Image.open(src_path).convert("RGB")
    w, h = img.size
    ov = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    for i in range(1, 10):
        a = 130 if i == 5 else 70          # the midline reads at a glance
        d.line([(round(w * i / 10), 0), (round(w * i / 10), h)],
               fill=(255, 255, 255, a), width=1)
        d.line([(0, round(h * i / 10)), (w, round(h * i / 10))],
               fill=(255, 255, 255, a), width=1)
    font = _font(max(11, round(h * 0.032)))
    for i in (2, 4, 6, 8):
        for pos, txt in (((round(w * i / 10) + 3, 2), f".{i}"),
                         ((3, round(h * i / 10) + 2), f".{i}")):
            # shadow first so the label survives any background
            d.text((pos[0] + 1, pos[1] + 1), txt, fill=(0, 0, 0, 220),
                   font=font)
            d.text(pos, txt, fill=(255, 255, 255, 235), font=font)
    Image.alpha_composite(img.convert("RGBA"), ov).convert("RGB").save(
        dst_path, "JPEG", quality=88)
    return dst_path


def build_timestamp_grid(frames, out_path, cols=4, tile=(320, 240)):
    """Dense search sheet: [(label, jpeg_path)] in order, ``cols`` across,
    each frame fitted in ``tile`` with its SOURCE time under it."""
    tile_w, tile_h = tile
    label_h = 22
    font = _font(15)
    cols = max(1, min(int(cols), len(frames)))
    rows = (len(frames) + cols - 1) // cols
    canvas = Image.new("RGB", (cols * tile_w, rows * (tile_h + label_h)),
                       (12, 12, 12))
    draw = ImageDraw.Draw(canvas)
    for i, (label, fp) in enumerate(frames):
        x = (i % cols) * tile_w
        y = (i // cols) * (tile_h + label_h)
        try:
            img = Image.open(fp).convert("RGB")
            img.thumbnail((tile_w, tile_h))
            canvas.paste(img, (x + (tile_w - img.width) // 2,
                               y + (tile_h - img.height) // 2))
        except Exception:
            pass
        draw.text((x + 6, y + tile_h + 3), label, fill=(235, 235, 235),
                  font=font)
    canvas.save(out_path, "JPEG", quality=85)
    return out_path


def build_timestamp_sheet(frames, out_path):
    """Assemble already-extracted frames into ONE labeled sheet — the
    round-67 direct-sight look_at. frames: [(label, jpeg_path)], in order.

    Tiles are deliberately larger than the indexing sheets' (480x270 vs
    320x180): the AGENT reads this picture itself now, and it is answering
    fine-grained questions ("is the subject left or right of frame at 12s?"),
    not batch-captioning 25 shots. Two columns keep an 8-frame request under
    ~1000px wide, which image-input providers downscale gracefully."""
    tile_w, tile_h, label_h, cols = 480, 270, 30, 2
    font = _font(17)
    rows = (len(frames) + cols - 1) // cols
    canvas = Image.new("RGB", (cols * tile_w if len(frames) > 1 else tile_w,
                               rows * (tile_h + label_h)), (12, 12, 12))
    draw = ImageDraw.Draw(canvas)
    for i, (label, fp) in enumerate(frames):
        x = (i % cols) * tile_w
        y = (i // cols) * (tile_h + label_h)
        try:
            img = Image.open(fp).convert("RGB")
            img.thumbnail((tile_w, tile_h))
            canvas.paste(img, (x + (tile_w - img.width) // 2,
                               y + (tile_h - img.height) // 2))
        except Exception:
            pass
        draw.text((x + 8, y + tile_h + 5), label,
                  fill=(235, 235, 235), font=font)
    canvas.save(out_path, "JPEG", quality=85)
    return out_path


def build_caption_comparison_pages(frames, out_prefix, per_page=4):
    """Build readable, labeled pages from a complete caption proof slate.

    ``frames`` is ``[(preset_id, rendered_frame_path)]``.  Every input appears
    exactly once in the returned pages; ``per_page`` controls only page layout,
    never which candidates survive.  Portrait proofs stay tall and large
    enough to judge font weight/placement, while landscape proofs use a 2x2
    page so a provider does not crush four wide frames into one row.
    """
    if not frames:
        return []
    per_page = max(1, int(per_page or 1))
    pages = []
    label_h = 34
    font = _font(19)
    for page_n, start in enumerate(range(0, len(frames), per_page), 1):
        group = frames[start:start + per_page]
        with Image.open(group[0][1]) as first:
            portrait = first.height > first.width * 1.12
        cols = len(group) if portrait else min(2, len(group))
        rows = (len(group) + cols - 1) // cols
        tile_w = 300 if portrait else 480
        tile_h = 534 if portrait else 270
        canvas = Image.new(
            "RGB", (cols * tile_w, rows * (tile_h + label_h)),
            (12, 12, 12))
        draw = ImageDraw.Draw(canvas)
        for slot, (label, fp) in enumerate(group):
            x = (slot % cols) * tile_w
            y = (slot // cols) * (tile_h + label_h)
            # This slate is all-or-nothing: a blank tile would make the
            # visual director compare an incomplete catalog while believing
            # it saw every preset. Let an unreadable proof abort the page and
            # route the caller to its complete metadata fallback.
            with Image.open(fp) as source:
                img = source.convert("RGB")
                img.thumbnail((tile_w, tile_h))
            canvas.paste(img, (x + (tile_w - img.width) // 2,
                               y + (tile_h - img.height) // 2))
            draw.rectangle((x, y + tile_h, x + tile_w,
                            y + tile_h + label_h), fill=(12, 12, 12))
            draw.text((x + 8, y + tile_h + 6), str(label)[:42],
                      fill=(245, 245, 245), font=font)
        path = f"{out_prefix}_{page_n}.jpg"
        canvas.save(path, "JPEG", quality=91)
        pages.append(path)
    return pages


# E3 (30 Oct 2026): stills a render's review sheets will need, read in ONE
# decode (media.frames_at) before the sheets are built. Keyed by the file
# and frame_at's own time formatting; a still found here is the file
# frame_at would write (byte for byte, tests/test_frames_at.py), a still
# not found is read by frame_at as before.
_POOL = {}
_POOL_LOCK = threading.Lock()
PREFETCH_MIN = 12          # fewer stills: per-frame seeks are cheaper
# A long render with sparse stills (a 59-minute preview's 9-tile sheet and 32 screening frames: one
# still per ~70 s) is read by seeking to each still, several at a time, instead of one single-threaded
# decode of the whole file (B4, 16 Nov 2026: 70-78 s of every p5857 preview job on the box's 2 vCPU,
# 43.7 s on the Mac). Each still is frame_at's own file, so the sheets are the same.
SPARSE_SEEK_S = 20.0       # seconds of film per wanted still beyond which seeking wins
SEEK_WORKERS = 4


def _pool_key(video_path, t, width):
    return (os.path.realpath(video_path), f"{max(0.0, float(t)):.3f}",
            width)


def result_sheet_times(duration, grid=3):
    n = grid * grid
    return [duration * (i + 0.5) / n for i in range(n)]


def prefetch(video_path, times, workdir, width=426):
    """Read the stills at ``times`` of ``video_path`` in one decode, for
    the sheets built next; returns how many it placed (0 when there are
    too few to be worth a pass, or on any failure). release() drops them."""
    import media
    want = {}
    for t in times or []:
        k = _pool_key(video_path, t, width)
        with _POOL_LOCK:
            if k in _POOL:
                continue
        want.setdefault(k, float(t))
    if len(want) < PREFETCH_MIN:
        return 0
    try:
        import tempfile
        os.makedirs(workdir, exist_ok=True)
        here = tempfile.mkdtemp(prefix="pool_", dir=workdir)
        items = [(t, os.path.join(here, f"s{i}.jpg"))
                 for i, t in enumerate(want.values())]
        if _sparse(video_path, len(items)):
            done = _seek_each(video_path, items, width)
        else:
            done = media.frames_at(video_path, items, width=width)
    except Exception:  # noqa: BLE001 — frame_at reads them instead
        return 0
    with _POOL_LOCK:
        for k, (_t, path) in zip(want, items):
            if path in done:
                _POOL[k] = path
    return len(done)


def _sparse(video_path, n):
    """Is reading ``n`` stills by seeking cheaper than one whole decode of this file?"""
    import media
    try:
        duration = float(media.duration_of(video_path) or 0)
    except Exception:  # noqa: BLE001
        return False
    return n > 0 and duration / n >= SPARSE_SEEK_S


def _seek_each(video_path, items, width):
    """frame_at for every (t, dst), SEEK_WORKERS at a time; the set of dsts written."""
    import media
    from concurrent.futures import ThreadPoolExecutor

    def one(item):
        t, dst = item
        try:
            media.frame_at(video_path, t, dst, width=width)
            return dst
        except Exception:  # noqa: BLE001 — that still is read by frame_at later
            return None

    with ThreadPoolExecutor(max_workers=SEEK_WORKERS) as pool:
        return {d for d in pool.map(one, items) if d}


def release(video_path):
    real = os.path.realpath(video_path)
    with _POOL_LOCK:
        for k in [k for k in _POOL if k[0] == real]:
            path = _POOL.pop(k)
            try:
                os.unlink(path)
            except OSError:
                pass


def _still(video_path, t, dst, width=426):
    """frame_at(video_path, t, dst) — from the prefetched pool when there."""
    import media
    with _POOL_LOCK:
        pooled = _POOL.get(_pool_key(video_path, t, width))
    if pooled and os.path.exists(pooled):
        shutil.copyfile(pooled, dst)
        return dst
    return media.frame_at(video_path, t, dst, width=width)


def build_frames_sheet(video_path, out_path, times, cols=3, max_tiles=9,
                       parallelism=1):
    """Numbered tiles at EXPLICIT times — round 81's verify sheet.

    build_result_sheet samples the whole render evenly, which is the right
    shape for "is anything broken anywhere". This one is the other question
    — "did the thing I just changed land" — so the caller picks the moments
    (the output seconds its edit touched) and each tile is numbered so a
    claims list can address it ("tile 2 at 3.6s should show ...")."""
    import media
    font = _font()
    times = [float(t) for t in (times or [])][:max(1, int(max_tiles))]
    if not times:
        raise ValueError("no times")
    def _extract(item):
        i, t = item
        fp = out_path + f".vframe{i}.jpg"
        try:
            _still(video_path, t, fp, width=426)
            return t, fp
        except Exception:
            return t, None

    jobs = list(enumerate(times))
    n = max(1, min(int(parallelism or 1), len(jobs)))
    if n == 1:
        tmp_frames = [_extract(job) for job in jobs]
    else:
        # Complete screening seeks a 480p preview, so four concurrent single-
        # frame decoders are cheap and turn 32 serial ffmpeg startups into
        # roughly eight waves. Existing verify/caption callers remain serial
        # unless they explicitly opt in.
        with futures.ThreadPoolExecutor(max_workers=n) as pool:
            tmp_frames = list(pool.map(_extract, jobs))
    cols = max(1, min(int(cols), len(tmp_frames)))
    rows = (len(tmp_frames) + cols - 1) // cols
    canvas = Image.new("RGB", (cols * TILE_W, rows * (TILE_H + LABEL_H)),
                       (12, 12, 12))
    draw = ImageDraw.Draw(canvas)
    for i, (t, fp) in enumerate(tmp_frames):
        x = (i % cols) * TILE_W
        y = (i // cols) * (TILE_H + LABEL_H)
        if fp and os.path.exists(fp):
            try:
                img = Image.open(fp).convert("RGB")
                img.thumbnail((TILE_W, TILE_H))
                canvas.paste(img, (x + (TILE_W - img.width) // 2,
                                   y + (TILE_H - img.height) // 2))
            except Exception:
                pass
            os.unlink(fp)
        draw.text((x + 6, y + TILE_H + 4), f"{i + 1} · {_ts(t)}",
                  fill=(235, 235, 235), font=font)
    canvas.save(out_path, "JPEG", quality=85)
    return out_path


def build_result_sheet(video_path, out_path, duration, grid=3):
    """3x3 evenly-sampled sheet of a RENDER, for the agent's self-check."""
    import media
    font = _font()
    n = grid * grid
    tmp_frames = []
    for i in range(n):
        t = duration * (i + 0.5) / n
        fp = out_path + f".frame{i}.jpg"
        try:
            _still(video_path, t, fp, width=426)
            tmp_frames.append((t, fp))
        except Exception:
            tmp_frames.append((t, None))
    canvas = Image.new("RGB", (grid * TILE_W, grid * (TILE_H + LABEL_H)),
                       (12, 12, 12))
    draw = ImageDraw.Draw(canvas)
    for i, (t, fp) in enumerate(tmp_frames):
        x = (i % grid) * TILE_W
        y = (i // grid) * (TILE_H + LABEL_H)
        if fp and os.path.exists(fp):
            try:
                img = Image.open(fp).convert("RGB")
                img.thumbnail((TILE_W, TILE_H))
                canvas.paste(img, (x + (TILE_W - img.width) // 2,
                                   y + (TILE_H - img.height) // 2))
            except Exception:
                pass
            os.unlink(fp)
        draw.text((x + 6, y + TILE_H + 4), _ts(t),
                  fill=(235, 235, 235), font=font)
    canvas.save(out_path, "JPEG", quality=82)
    return out_path

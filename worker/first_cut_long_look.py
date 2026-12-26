"""A long source's picture, seen and measured before its moment is chosen (p6940, #2567, #3650).

The scout of a long source read only its transcript sentences. On 23 minutes of Roblox with sparse commentary it
picked 16.6 s of lobby talk under a "Starting Soon" banner; the zombie horde, the lava floor, the skydive and the
pirate ship later in the upload were never seen. The storyboard was still pending at 121 s, and the Director does
not take a source that long.

This module gives the same scout call the whole source: one board of frames spread evenly over it, each labelled
with its source second, and a table that measures each window: how much the picture changes (frame difference on
the board's own frames), how loud it is against the whole upload (the index's energy envelope), how many shot
changes and how many spoken words it holds. The model reads the board and decides; nothing here judges a moment.
"""
import base64
import io
import math
from concurrent import futures

LONG_LOOK_S = 180.0      # longer sources get the board (the Director's own limit, score/flags.MAX_SOURCE_S)
TILES = 24               # 6 x 4
COLS = 6
TILE_W, TILE_H = 320, 180
PAIR_GAP_S = 0.5         # the second frame of each motion pair
UNSURE_P = 0.6           # a word the transcriber gave less than this is listed as unsure


def board_times(limit_s, n=TILES):
    """Centres of n equal windows over the first limit_s seconds."""
    step = float(limit_s) / n
    return [round((k + 0.5) * step, 2) for k in range(n)]


def frame_change(a, b):
    """Mean absolute luminance difference of two frames, 0-100."""
    import numpy as np
    x = np.asarray(a.convert("L").resize((96, 54)), dtype=np.float32)
    y = np.asarray(b.convert("L").resize((96, 54)), dtype=np.float32)
    return float(np.abs(x - y).mean() / 2.55)


def _energy_db(index, t0, t1):
    """The window's mean level against the whole upload's median, in dB; None without an envelope."""
    per = (index or {}).get("perception") or {}
    env, step = per.get("energy") or [], float(per.get("energy_bin_s") or 0.5)
    if not env:
        return None
    vals = sorted(float(v) for v in env)
    median = vals[len(vals) // 2]
    part = [float(v) for v in env[int(t0 / step):max(int(t0 / step) + 1, int(math.ceil(t1 / step)))]]
    if not part:
        return None
    return round(sum(part) / len(part) - median, 1)


def measure(index, times, limit_s, changes):
    """One row per window: its seconds, picture change, loudness, shot changes and spoken words."""
    step = float(limit_s) / max(1, len(times))
    shots = [float(s.get("start", 0)) for s in (index or {}).get("shots") or []]
    words = [float(w.get("t0", -1)) for w in (index or {}).get("words") or [] if w.get("t0") is not None]
    rows = []
    for k, t in enumerate(times):
        t0, t1 = k * step, (k + 1) * step
        rows.append({"t": t, "t0": round(t0, 1), "t1": round(t1, 1),
                     "picture_change": None if changes[k] is None else round(changes[k], 1),
                     "loudness_db": _energy_db(index, t0, t1),
                     "shot_changes": sum(1 for s in shots if t0 < s <= t1),
                     "words": sum(1 for w in words if t0 <= w < t1)})
    return rows


def unsure_words(index, rows, most=40):
    """[(sentence id, word, confidence)] for words the transcriber was unsure of."""
    out = []
    words = (index or {}).get("words") or []
    for w in words:
        p = w.get("confidence")
        if not isinstance(p, (int, float)) or p >= UNSURE_P or w.get("t0") is None:
            continue
        t = float(w["t0"])
        row = next((s for s in rows if float(s["t0"]) - 0.05 <= t <= float(s["t1"]) + 0.05), None)
        if row is not None:
            out.append((str(row["id"]), str(w.get("w") or "").strip(), round(float(p), 2)))
        if len(out) >= most:
            break
    return out


def _label(tile, text):
    from PIL import ImageDraw
    d = ImageDraw.Draw(tile)
    d.rectangle([0, 0, 8 + 7 * len(text), 16], fill=(0, 0, 0))
    d.text((4, 2), text, fill=(255, 255, 0))
    return tile


def _clock(t):
    t = int(round(t))
    return f"{t // 60}:{t % 60:02d}"


def build(ctx, limit_s, grab=None, workers=4):
    """(text, image block or None) for the scout: the measured table and the board of the whole source."""
    from PIL import Image
    if grab is None:
        from score.boards import grab
    times = board_times(limit_s)
    try:
        source = ctx.proxy_path()
    except Exception:  # noqa: BLE001 — without a picture the table still carries the measures
        source = None

    def pair(t):
        if not source:
            return None, None
        try:
            a = grab(source, t, width=TILE_W, timeout=20)
            b = grab(source, min(t + PAIR_GAP_S, max(0.0, limit_s - 0.05)), width=TILE_W, timeout=20)
        except Exception:  # noqa: BLE001 — a frame that cannot be read leaves its cell dark
            return None, None
        return a, b

    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        pairs = list(pool.map(pair, times))
    changes = [frame_change(a, b) if a is not None and b is not None else None for a, b in pairs]
    rows = measure(ctx.index, times, limit_s, changes)
    lines = ["The whole video, seen and measured. The board shows one frame from each window below, labelled "
             "with its source time (m:ss). picture_change is how much the picture moves (0 still, over 15 a lot), "
             "loudness_db is the window against the upload's usual level, shot_changes and words count what it "
             "holds."]
    for r in rows:
        pc = "?" if r["picture_change"] is None else r["picture_change"]
        ld = "?" if r["loudness_db"] is None else f"{r['loudness_db']:+}"
        lines.append(f"[{_clock(r['t'])} = {r['t0']:.0f}-{r['t1']:.0f} s] picture_change {pc}, loudness_db {ld}, "
                     f"shot_changes {r['shot_changes']}, words {r['words']}")
    image = None
    if any(a is not None for a, _ in pairs):
        rows_n = int(math.ceil(len(times) / COLS))
        sheet = Image.new("RGB", (COLS * TILE_W, rows_n * TILE_H), (16, 16, 16))
        for k, (a, _b) in enumerate(pairs):
            if a is None:
                continue
            from score.boards import fit
            tile = _label(fit(a, TILE_W, TILE_H), _clock(times[k]))
            sheet.paste(tile, ((k % COLS) * TILE_W, (k // COLS) * TILE_H))
        buf = io.BytesIO()
        sheet.save(buf, format="JPEG", quality=82)
        image = {"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode(), "detail": "high"}}
    ctx.first_cut_long_look = rows
    return "\n".join(lines), image


PICTURE_RULE = (
    "PICTURE: this is a long video and you also get a board of its whole length with a measured table. A viewer "
    "watches before they listen: the short must show something happening. When the words in a stretch are small "
    "talk, waiting or setup (a lobby, a loading screen, a countdown) and the board or the table shows a bigger "
    "event elsewhere (an action, a chase, a fall, a win or a loss, a spectacle, a turn of the game), choose that "
    "event's stretch even where little is said: answer start_s and end_s in source seconds (20 to 60 s apart, "
    "the event inside, ideally two big events back to back) and set start_id and end_id to the sentences "
    "inside it, or null when nobody speaks there. When the strongest picture and the strongest words are the "
    "same stretch, the sentence ids alone are enough. ")
WORDS_RULE = (
    "UNSURE WORDS: a machine wrote this transcript. Words listed as unsure, and a name split across two lines "
    "(\"Mr.\" ending one line and the rest of the name starting the next), are what it half-heard. A title, hook "
    "or beat that uses one says what the speaker really said, worked out from the whole conversation and the "
    "frames: give it in that beat's \"say\" (for example \"MrBeast challenge\"). When you cannot be certain, "
    "choose a different phrase. Never print half a name. ")
JSON_ADD = ", \"start_s\": <number or null>, \"end_s\": <number or null>"
BEAT_ADD = ", \"say\": \"<what was really said, when the words were half-heard>\""


def with_rules(system):
    """The scout's system prompt with the picture and unsure-word rules and their JSON fields."""
    head, sep, tail = system.partition("Answer with JSON only")
    tail = tail.replace("\"beats\": [{\"id\": \"<sentence id>\", \"words\": \"<1-3 words>\"}]",
                        "\"beats\": [{\"id\": \"<sentence id>\", \"words\": \"<1-3 words>\"" + BEAT_ADD + "}]"
                        + JSON_ADD, 1)
    return head + PICTURE_RULE + WORDS_RULE + sep + tail


def unsure_text(index, rows):
    found = unsure_words(index, rows)
    if not found:
        return ""
    return ("\nWords the transcriber was unsure of (sentence id, word, confidence 0-1): "
            + "; ".join(f"[{sid}] {w} {p}" for sid, w, p in found) + "\n")


def picked_span(pick, limit_s, words):
    """(start, end) from the scout's start_s/end_s, never cutting a word at either edge; None without one."""
    try:
        a, b = float(pick.get("start_s")), float(pick.get("end_s"))
    except (TypeError, ValueError):
        return None
    a, b = max(0.0, a), min(float(limit_s), b)
    if not b - a >= 12.0:
        return None
    for w in words or []:
        w0, w1 = w.get("t0"), w.get("t1")
        if w0 is None or w1 is None:
            continue
        w0, w1 = float(w0), float(w1)
        if w0 < a < w1:
            a = w0
        if w0 < b < w1:
            b = w1
    if b - a > 75.0:
        b = a + 60.0
        for w in words or []:
            if w.get("t0") is not None and w.get("t1") is not None and float(w["t0"]) < b < float(w["t1"]):
                b = float(w["t1"])
    return round(a, 2), round(b, 2)

"""The Brief: what the Director reads. Built under its cap by construction (Director DESIGN 3.3).

    build(work, session, scout)          boards, film part, manifest, into <work>/brief/
    load(work) -> (system, content)      what the Direct call sends

The cached prefix is one fixed file, byte-identical across films, so the cache can hit. Over-long
parts are dropped by priority and recorded, never sent. Nothing here reads a word's meaning: stress
and pauses are printed from the signal.
"""
import base64
import concurrent.futures as cf
import json
import math
import os
import subprocess
import time

import numpy as np
from PIL import Image, ImageDraw

from . import boards, taste, transcript_confidence

HERE = os.path.dirname(os.path.abspath(__file__))
FF = os.environ.get("FFMPEG_BIN", "ffmpeg")
PREFIX = os.path.join(HERE, "prompts", "prefix.md")
STYLES = os.path.join(HERE, "assets", "styles.json")
STYLE_DIR = os.path.join(HERE, "assets", "styles")
SR = 16000
FINAL_W, FINAL_H = 1080, 1920
BOARD_W, BOARD_H = 1568, 880
PREFIX_CAP, FILM_CAP = 13600, 18000

GREEN, CYAN, YEL = (70, 240, 120), (90, 210, 255), (255, 225, 60)

def jload(path, default=None):
    if not os.path.exists(path):
        return default
    return json.load(open(path))


# ----------------------------------------------------------------- words


def decode(path):
    p = subprocess.run([FF, "-nostdin", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                       capture_output=True, timeout=120)
    return np.frombuffer(p.stdout, dtype=np.float32)


def word_rms(x, t0, t1):
    a, b = int(t0 * SR), max(int(t0 * SR) + 400, int(t1 * SR))
    seg = x[a:b]
    if len(seg) < 8:
        return -80.0
    win = int(0.05 * SR)
    env = np.sqrt(np.convolve(seg ** 2, np.ones(win) / win, mode="same"))
    return 20 * math.log10(float(env.max()) + 1e-6)


def stress_row(ws, x):
    """Stress of each word of one sentence, from the signal only: louder and longer than its neighbours.
    Returns (z, level in dB, seconds)."""
    db = np.array([word_rms(x, w["t0"], w["t1"]) for w in ws]) if len(x) else np.zeros(len(ws))
    secs = np.array([w["t1"] - w["t0"] for w in ws])
    z = (db - db.mean()) / (db.std() + 1e-6) + 0.8 * (secs - secs.mean()) / (secs.std() + 1e-6)
    z[secs < 0.16] = -9                  # too short to carry stress: a signal gate, not a word list
    return z, db, secs


def stress_map(idx, x):
    """Word id -> measured stress, for the compiler: past what a film can carry, the devices on the words the
    voice stresses most are the ones that stay (taste.decide). The same number that prints the * marks."""
    words = idx.get("words") or []
    out = {}
    for s in idx.get("sentences") or []:
        ids = list(range(int(s["wi0"]), min(int(s["wi1"]), len(words) - 1) + 1))
        if not ids:
            continue
        z, _, _ = stress_row([words[i] for i in ids], x)
        for i, v in zip(ids, z):
            out[i] = round(float(max(v, -9.0)), 3)
    return out


def sentence_line(n, s, words, x, shown):
    """One sentence with its signal facts written into the text. Signal only: loudness and length."""
    ids = list(range(s["wi0"], s["wi1"] + 1))
    ws = [words[i] for i in ids]
    z, db, secs = stress_row(ws, x)
    letters = np.array([max(2, len(w["w"])) for w in ws])
    marks = set(int(i) for i in np.argsort(-z)[:max(1, round(len(ws) / 5))])
    ld = np.log(np.maximum(secs, 0.04) / letters)
    held = set(i for i in range(len(ws)) if ld[i] - ld.mean() > 1.1 * (ld.std() + 1e-6))
    out = []
    for i, wid in enumerate(ids):
        t = ws[i]["w"]
        doubt = transcript_confidence.low(ws[i]) and wid not in shown
        if i in marks:
            t = f"*{t}*"
        elif i in held:
            t = f"~{t}~"
        if doubt:
            t += "?"
        if ws[i].get("filler"):
            t += "°"
        if wid in shown:
            t += "=>" + shown[wid].replace(" ", "_")
        out.append(f"{wid}:{t}")
        if i + 1 < len(ws):
            gap = ws[i + 1]["t0"] - ws[i]["t1"]
            if gap >= 0.25:
                out.append(f"|{gap:.2f}|")
            elif gap >= 0.08:
                out.append("·")
    dt = max(ws[-1]["t1"] - ws[0]["t0"], 0.1)
    return f"S{n} {ws[0]['t0']:.2f} {len(ws) / dt:.1f}w/s {db.mean():+.0f}dB  " + " ".join(out)


def words_part(work, idx, per, x, scout):
    words = idx.get("words") or []
    shown = {int(f["w"]): str(f["t"]) for f in (scout or {}).get("fixes", []) if str(f.get("w", "")).isdigit()}
    for k in list(shown):                  # a proposal that repeats the transcript is no proposal
        if 0 <= k < len(words) and shown[k] == words[k]["w"].strip(".,;:!?"):
            del shown[k]
    out = []
    if words:
        out.append("## Words")
        out.append("Each line: sentence, start second, pace, level, then id:word. *stressed*  ~held~  · short pause  |0.40| pause in seconds  ? the transcript doubts this word  ° a filler word  =>the Scout's hearing of a misheard word")
        sents = idx.get("sentences") or []
        for n, s in enumerate(sents, 1):
            out.append(sentence_line(int(str(s["id"]).lstrip("s")) if str(s.get("id", "")).lstrip("s").isdigit() else n, s, words, x, shown))
        w0, w1 = words[0]["t0"], words[-1]["t1"]
        dur = per["dur"]
        out.append(f"Speech runs {w0:.2f} to {w1:.2f} of {dur:.2f} s. Language {idx.get('language')}, {idx.get('speakers', 1)} speaker(s).")
        conf = transcript_confidence.mean(words)
        if (conf is not None and conf < 0.75) or len(words) < 4:
            confidence_label = f"{conf:.2f}" if conf is not None else "unknown"
            out.append(f"{len(words)} words at a mean measured transcript confidence of {confidence_label}: this is likely a song, a crowd or noise rather than speech, and the language is a guess. "
                       "These words are not captioned (the compiler leaves them out) and no title is taken from them. Build the film on the picture and the sound.")
    else:
        out.append("## Words")
        out.append("No word ids in this upload. Anchor on `k` and `@`. Beats take `\"at\":\"@12.0..@15.5\"`.")
    return out


def audio_part(idx, per):
    """What the source sounds like, in numbers. Wordless films are built on this line."""
    a = per.get("audio") or {}
    p = idx.get("perception") or {}
    out = []
    if not a.get("rms_db"):
        return [f"Audio: {a.get('note', 'none')}."]
    line = f"Audio: {a.get('note')}."
    if p.get("bpm"):
        line += f" Tempo estimate {p['bpm']:.0f} bpm, confidence {p.get('bpm_conf', 0):.2f}, bass ratio {p.get('bass_ratio', 0):.2f}."
    out.append(line)
    beats = p.get("beats") or []
    if beats:
        out.append(f"Beat grid, {len(beats)} beats, anchors d0.. at seconds: " + " ".join(f"d{i}={float(t):.2f}" for i, t in enumerate(beats[:48])))
    if not idx.get("words") or len(idx["words"]) / max(per["dur"], 1) < 1:
        bins = a["rms_db"]
        out.append("Level in dB every 2 s: " + " ".join(f"{i * 0.5:.0f}s {bins[i]:.0f}" for i in range(0, len(bins), 4)))
        out.append("Sharp onsets at seconds: " + " ".join(str(t) for t in a.get("onsets", [])))
    return out


# ----------------------------------------------------------------- footage


def word_at(idx, t):
    """Id of the word being spoken at t, or the nearest within a beat, else None."""
    words = idx.get("words") or []
    best, gap = None, 0.6
    for i, w in enumerate(words):
        if w["t0"] <= t <= w["t1"]:
            return i
        g = min(abs(w["t0"] - t), abs(w["t1"] - t))
        if g < gap:
            best, gap = i, g
    return best


def box_s(b):
    return "[" + ",".join(f"{v:.2f}".lstrip("0") if v < 1 else "1" for v in b) + "]"


def framing_of(sh):
    fh = sh.get("face_h") or 0
    if fh >= 0.22:
        return "close on a face"
    if fh >= 0.1:
        return "head and shoulders"
    if fh:
        return "a small face in the frame"
    return "no face found (read the boards for a person)"


def footage_part(per, idx):
    W, H = per["W"], per["H"]
    up = FINAL_W / W
    out = ["## Footage",
           f"Source {W}x{H}, {per.get('fps') or 0:.0f} fps, {per['dur']:.2f} s, {len(per['shots'])} shot(s). Final frame {FINAL_W}x{FINAL_H}: "
           f"the full width upscales {up:.1f}x, a crop to half width {up * 2:.1f}x. Past 3.4x it reads soft."
           + (" Compose the landscape source inside the portrait canvas without clipping its subject or printed text." if W > H else "")]
    samples = per["samples"]
    step = per["step"]
    blanks = (idx.get("director_cut_measure") or {}).get("blank_intervals") or []
    soft = (idx.get("director_cut_measure") or {}).get("soft_transitions") or []
    if soft and idx.get("first_film"):
        out.append("Source seconds where edge detail fades and returns: " +
                   ", ".join(f"{a:.2f}-{b:.2f}" for a, b in soft) +
                   ". Look on either side for a clean picture. Keep whole spoken phrases, "
                   "and cover a baked dissolve or double image with the actual detail the "
                   "speaker is explaining. Land the return on the clear face.")
    if blanks:
        out.append("Measured near-uniform black source intervals (seconds): " +
                   "; ".join(f"{a:.3f}-{b:.3f}" for a, b in blanks) +
                   ". These are blank frames, not extra shots. Do not move or repeat them "
                   "into the hook. Choose clear source pictures or a relevant checked "
                   "cutaway over speech; preserve a fade only when the story earns it.")
    for sh in per["shots"]:
        a, b = sh["t"]
        cam = "locked off" if sh["drift_per_s"] < 0.006 else "handheld or moving"
        line = f"k{sh['id']} {a:.2f}-{b:.2f} ({b - a:.1f} s) {framing_of(sh)}, {cam}."
        if sh.get("face_c"):
            line += f" Face seen in {sh['faces_seen'] * 100:.0f}% of samples, height {sh['face_h']:.3f}, centre {sh['face_c'][0]:.2f},{sh['face_c'][1]:.2f}."
        if sh.get("body_h"):
            line += f" Body height {sh['body_h']:.2f}."
        line += f" Luma {sh['luma']:.2f}, clipped white {sh['hi'] * 100:.0f}%, crushed black {sh['lo'] * 100:.0f}%. Sharpness {sh['sharp']:.0f}, noise {sh['noise']:.2f}, frame change {sh['change']:.1f}."
        if sh.get("free"):
            line += " Free space: " + " ".join(box_s(f) for f in sh["free"]) + "."
        out.append(line)
        ss = [s for s in samples if a <= s["t"] < b and s["face"]]
        if len(ss) >= 3:
            every = max(1, int(round(max(2.0, (b - a) / 14) / step)))
            rows = [f"{s['t']:.1f} {(s['face'][0] + s['face'][2]) / 2:.2f},{(s['face'][1] + s['face'][3]) / 2:.2f}" for s in ss[::every]]
            out.append("  head (second, centre): " + "; ".join(rows))
    evs = []
    names = {"turned_away": "turned from camera", "arms_wide": "arms wide", "hands_fast": "hands fast"}
    for e in per.get("events", []):
        t = e["t"] if isinstance(e["t"], (int, float)) else e["t"][0]
        ts = f"{e['t']:.1f}" if isinstance(e["t"], (int, float)) else f"{e['t'][0]:.1f}-{e['t'][1]:.1f}"
        wid = word_at(idx, t)
        label = names.get(e["k"], f"walks {e.get('dir', '')}".strip())
        evs.append(f"{ts} {label}" + (f" w{wid}" if wid is not None else ""))
    if evs:
        out.append("Moments in the picture: " + "; ".join(evs))
    if per.get("text"):
        rows = []
        for t in per["text"][:6]:
            rows.append(f"{box_s(t['box'])}, seen {t['t'][0]:.1f}-{t['t'][1]:.1f}")
        out.append("Printed or burned-in text stays at these places, read it on the boards: " + "; ".join(rows))
    pal = " ".join(f"{p['hex']} {p['share'] * 100:.0f}%" for p in per.get("palette", [])[:6])
    acc = " ".join(f"{p['hex']} {p['share'] * 100:.2f}%" for p in per.get("accents", []))
    out.append(f"Colours: {pal}. Saturated colours really in the frame: {acc or 'none'}.")
    return out


# ----------------------------------------------------------------- boards


def layout(aspect):
    """Rows and columns for one 1568x880 board. A cell stays large enough to read a hand."""
    rows, cols = (2, 6) if aspect < 0.75 else (2, 4) if aspect < 1.1 else (3, 3)
    ch = (BOARD_H - (rows - 1) * 4) // rows
    cw = int(ch * aspect)
    if cols * (cw + 4) - 4 > BOARD_W:
        cw = (BOARD_W + 4) // cols - 4
        ch = int(cw / aspect)
    return rows, cols, cw, ch


def pick_times(per, n):
    """n seconds over the film, each pulled onto a nearby moment, every shot represented."""
    dur = per["dur"]
    shots = [sh["t"] for sh in per["shots"]]
    if not shots:
        shots = [(0.0, float(dur))]
    tot = sum(b - a for a, b in shots) or dur or 1.0
    # Every shot gets its two frames only while the boards have room for that;
    # a fast-cut source (34 shots for 27 cells, ticket #922) shares the cells by
    # length instead, so no shot is ever given zero or fewer frames to divide by.
    floor = 2 if 2 * len(shots) <= n else 1 if len(shots) <= n else 0
    alloc = [max(floor, int(round(n * (b - a) / tot))) for a, b in shots]
    while sum(alloc) > n:
        alloc[alloc.index(max(alloc))] -= 1
    while sum(alloc) < n:
        share = [(b - a) / tot - k / n for (a, b), k in zip(shots, alloc)]
        alloc[share.index(max(share))] += 1
    evs = []
    for e in per.get("events", []):
        if isinstance(e["t"], (int, float)):
            evs.append(float(e["t"]))
        else:
            evs += [float(e["t"][0]), float(sum(e["t"]) / 2)]
    out = []
    for (a, b), k in zip(shots, alloc):
        if k <= 0:              # a shot the allowance passed over (p5554, 45 s with no words: the Director fell here)
            continue
        base = np.linspace(a + min(0.15, (b - a) / 4), b - min(0.15, (b - a) / 4), k)
        tol = (b - a) / k * 0.45
        used = set()
        for t in base:
            near = sorted((abs(e - t), e) for e in evs if a <= e < b and e not in used)
            if near and near[0][0] <= tol:
                used.add(near[0][1])
                t = near[0][1]
            out.append(round(float(t), 2))
    return sorted(out)


def sample_at(per, t):
    return min(per["samples"], key=lambda s: abs(s["t"] - t))


def overlay(img, per, idx, t, draw_free):
    """Stamp, boxes and frame ticks on one cell. Ticks mark every .1 of the frame, long ones at .5."""
    d = ImageDraw.Draw(img)
    w, h = img.size
    s = sample_at(per, t)
    if s.get("body"):
        b = s["body"]
        d.rectangle((b[0] * w, b[1] * h, b[2] * w, b[3] * h), outline=CYAN, width=1)
    if s.get("face"):
        b = s["face"]
        d.rectangle((b[0] * w - 1, b[1] * h - 1, b[2] * w + 1, b[3] * h + 1), outline=GREEN, width=2)
    if draw_free:
        for sh in per["shots"]:
            if sh["t"][0] <= t < sh["t"][1]:
                for f in sh.get("free", [])[:2]:
                    d.rectangle((f[0] * w, f[1] * h, f[2] * w, f[3] * h), outline=YEL, width=1)
    for i in range(1, 10):
        ln = 9 if i == 5 else 4
        d.line((i * w / 10, 0, i * w / 10, ln), fill=(255, 255, 255), width=1)
        d.line((0, i * h / 10, ln, i * h / 10), fill=(255, 255, 255), width=1)
    wid = word_at(idx, t)
    label = f"@{t:.1f}" + (f" w{wid}" if wid is not None else "")
    f = boards.font(15)
    tw = d.textlength(label, font=f)
    d.rectangle((0, h - 19, tw + 8, h), fill=(0, 0, 0))
    d.text((4, h - 18), label, fill=YEL, font=f)
    return img


def frame_board(src, per, idx, times, rows, cols, cw, ch):
    im = Image.new("RGB", (BOARD_W, BOARD_H), boards.BG)
    gw = (BOARD_W - cols * cw) // max(1, cols - 1) if cols > 1 else 0
    gh = (BOARD_H - rows * ch) // max(1, rows - 1) if rows > 1 else 0
    with cf.ThreadPoolExecutor(max_workers=3) as pool:
        grabbed = list(pool.map(lambda q: boards.grab(src, q, width=cw * 2), times))
    for i, (t, fr) in enumerate(zip(times, grabbed)):
        if fr is None:
            continue
        cell = boards.fit(fr, cw, ch)
        overlay(cell, per, idx, t, draw_free=(i == 0))
        r, c = i // cols, i % cols
        im.paste(cell, (c * (cw + gw), r * (ch + gh)))
    return im


def printed_text_board(src, per):
    """Give the Scout every retained inscription, without the quality-patch layout's three-region truncation."""
    regions = per.get("text") or []
    im = Image.new("RGB", (BOARD_W, BOARD_H), boards.BG)
    d = ImageDraw.Draw(im)
    d.text((6, 4), "Printed words in the upload. Read only what the pixels establish; stamps are source seconds.",
           fill=boards.FG, font=boards.font(15))
    if not regions:
        return im
    cols = 2 if len(regions) > 3 else 1
    rows = math.ceil(len(regions) / cols)
    cw, ch = BOARD_W // cols, (BOARD_H - 30) // rows
    for i, region in enumerate(regions):
        b = region["box"]
        at = sum(region["t"]) / 2
        fr = boards.grab(src, at, width=per["W"])
        ox, oy = (i % cols) * cw, 30 + (i // cols) * ch
        d.text((ox + 6, oy + 2), f"{box_s(b)} @{at:.1f}", fill=YEL, font=boards.font(14))
        if fr is None:
            d.text((ox + 6, oy + 24), "Frame unavailable", fill=boards.DIM, font=boards.font(15))
            continue
        bw, bh = b[2] - b[0], b[3] - b[1]
        # Enough context to identify the label, without shrinking small names
        # under the unrelated faces and background around them.
        crop = (max(0, math.floor((b[0] - bw * .4) * fr.width)),
                max(0, math.floor((b[1] - bh * .15) * fr.height)),
                min(fr.width, math.ceil((b[2] + bw * .4) * fr.width)),
                min(fr.height, math.ceil((b[3] + bh * .15) * fr.height)))
        if crop[2] <= crop[0] or crop[3] <= crop[1]:
            continue
        c = fr.crop(crop)
        scale = min((cw - 12) / c.width, (ch - 30) / c.height)
        c = c.resize((max(1, round(c.width * scale)), max(1, round(c.height * scale))), Image.BICUBIC)
        im.paste(c, (ox + 6, oy + 24))
    return im


def detail_board(src, per, idx):
    """Board 4: small things in the world, magnified. How soft a crop really is, at 1:1 with the final frame. The palette."""
    im = Image.new("RGB", (BOARD_W, BOARD_H), boards.BG)
    d = ImageDraw.Draw(im)
    W, H = per["W"], per["H"]
    d.text((6, 4), "Board 4. Left: text found in the picture, magnified. Right: patches at the size they would have in the final 1080x1920 frame, centred on the subject.", fill=boards.FG, font=boards.font(15))
    x, y = 6, 30
    mid = per["dur"] / 2
    full = boards.grab(src, mid, width=W)
    # text in the world, grouped, largest reading first
    shown = 0
    for t in per.get("text", [])[:3]:
        b = t["box"]
        at = sum(t["t"]) / 2
        fr = boards.grab(src, at, width=W) or full
        bw, bh = b[2] - b[0], b[3] - b[1]
        crop = (int(max(0, b[0] - bw * 0.7) * W), int(max(0, b[1] - bh * 1.2) * H),
                int(min(1, b[2] + bw * 0.7) * W) + 1, int(min(1, b[3] + bh * 1.2) * H) + 1)
        c = fr.crop(crop)
        sc = min(600 / c.width, 240 / c.height)
        c = c.resize((max(1, int(c.width * sc)), max(1, int(c.height * sc))), Image.BICUBIC)
        im.paste(c, (x, y + 20))
        d.text((x, y + 2), f"{box_s(b)} @{at:.1f}", fill=YEL, font=boards.font(14))
        y += c.height + 28
        shown += 1
    if not shown:
        d.text((x, y), "No text found in the picture.", fill=boards.DIM, font=boards.font(15))
        y += 26
    # palette
    swatches = [p["hex"] for p in per.get("palette", [])[:6]] + [p["hex"] for p in per.get("accents", [])[:4]]
    sx = 6
    sy = max(y + 10, 760)
    for hx in swatches:
        rgb = tuple(int(hx[i:i + 2], 16) for i in (1, 3, 5))
        d.rectangle((sx, sy, sx + 58, sy + 58), fill=rgb)
        d.text((sx, sy + 62), hx, fill=boards.DIM, font=boards.font(11))
        sx += 64
    # softness at 1:1 with the final frame
    faced = [q for q in per["samples"] if q.get("face")]
    s = min(faced, key=lambda q: abs(q["t"] - mid)) if faced else sample_at(per, mid)
    full = boards.grab(src, s["t"], width=W) or full
    b = s.get("face") or s.get("body")
    cx, cy = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) if b else (0.5, 0.5)
    if full is not None:
        px = 280
        ups = [FINAL_W / W, 2 * FINAL_W / W, 3 * FINAL_W / W]
        for j, u in enumerate(ups):
            n = px / u
            cxp, cyp = cx * W, cy * H
            c = full.crop((int(cxp - n / 2), int(cyp - n / 2), int(cxp + n / 2), int(cyp + n / 2))).resize((px, px), Image.LANCZOS)
            ox, oy = 640 + j * (px + 8), 40
            im.paste(c, (ox, oy))
            d.text((ox, oy + px + 4), f"{u:.1f}x upscale (crop {1 / (u / (FINAL_W / W)):.2f} of width)", fill=boards.DIM, font=boards.font(13))
        # a coordinate key on one frame, full size in frame terms
        key = full.copy()
        kw, kh = (int(px * 1.0 * W / H), px) if H >= W else (px, int(px * H / W))
        key = key.resize((kw, kh), Image.LANCZOS)
        kd = ImageDraw.Draw(key)
        for i in range(1, 10):
            kd.line((i * kw / 10, 0, i * kw / 10, kh), fill=(255, 255, 255) if i == 5 else (200, 200, 200), width=1)
            kd.line((0, i * kh / 10, kw, i * kh / 10), fill=(255, 255, 255) if i == 5 else (200, 200, 200), width=1)
        im.paste(key, (640, 40 + px + 30))
        d.text((6, 660), "Grid every .1 of the frame. Crops are [x0,y0,x1,y1] of the source.\nGreen face. Cyan body. Yellow free space. The ticks on every cell are this .1 grid.", fill=boards.DIM, font=boards.font(14))
    # the film's biggest moments, large
    return im


TALK_CARDS, WORDLESS_CARDS = ("P1", "P6", "M8", "P2"), ("S9", "S11", "M5")


def pick_styles(idx, per, bin_items=None):
    """Style cards this footage can supply (taste.fit_styles): films of the folder whose picture changes about as
    often as this upload's own cuts and its Bin can reach. One take with an empty Bin is offered the take's card,
    not three films that cut fifteen times in 10 s."""
    from . import compiler
    words = idx.get("words") or []
    talk = len(words) / max(per["dur"], 1) >= 1.0
    have = [s for s in (TALK_CARDS if talk else WORDLESS_CARDS) if os.path.exists(os.path.join(STYLE_DIR, f"{s}.jpg"))]
    return taste.fit_styles(compiler.BANDS, taste.reach(per, bin_items, per["dur"]), have)


def seats_part(work, idx, per):
    """Where type can stand on the take, solved by the compiler's own rules before a film exists. The Director
    wrote hook titles the compiler then left out for want of a place (p5591: three of three). Told where the
    place is, or that the take has none, it sets the title there, or over a picture."""
    if per["W"] >= per["H"]:
        return []
    try:
        from . import compiler
        got = compiler.take_seats(work, idx)
    except Exception:  # noqa: BLE001 - a Brief without this line is still a Brief
        got = None
    if not got:
        return []
    cap_y, seats, rooms, grounds = got
    open_shots = [g for g in grounds if g[2]]
    out = ["## Seats", f"Solved on the take as shot. Caption seat y {cap_y:.2f}."]
    if seats:
        rows = [f"[{q[0]:.2f},{q[1]:.2f}] with room for type {r[1]:.2f} of the frame tall and {r[0]:.2f} wide" for q, r in zip(seats, rooms)]
        out.append("Display seats on the take: " + "; ".join(rows) + ". Display type over the take stands there, fitted to that room: a two-line title needs about 0.12 tall."
                   + (" The room is small: set the hook title over a found picture or a page instead, and keep the seat for one short word." if max(r[1] for r in rooms) < 0.1 and not open_shots else ""))
    elif not open_shots:
        out.append("Display seats on the take: none, the head fills the frame. Display type stands over a found picture or a page, never over the take; the hook title opens the film on one.")
    printed = [x for x in per.get("text") or [] if x.get("box") and int(x.get("seen") or 0) >= 3 and x["box"][2] - x["box"][0] >= 0.3
               and (x["box"][2] - x["box"][0]) * (x["box"][3] - x["box"][1]) < 0.25]
    if printed:
        # measured, not read: where the upload holds words of its own. p5572: a title was written out of its captions' own
        # words twice, and its closing line was set on its spine graphic three times
        rows = [f"y {x['box'][1]:.2f}-{x['box'][3]:.2f} from {float(x['t'][0]):g} to {float(x['t'][1]):g} s" for x in sorted(printed, key=lambda x: float(x["t"][0]))[:4]]
        out.append("The upload prints words of its own (" + "; ".join(rows) + "): captions, a label or a sign. Read them on the boards. They are the upload's voice: your type never says them again, "
                   "and is never set on them or on a graphic the upload shows beside them.")
    if open_shots:
        # a clip of several shots: a line is seated for the seconds it stands, so the room is the shot's, not the film's
        rows = []
        for sid, t, places in grounds:
            rows.append(f"k{sid} {t[0]:g}-{t[1]:g} s: " + (", ".join(f"[{p[0]:.2f},{p[1]:.2f}] {h:.2f} tall" for p, h in places) if places else "none, a head or printed words fill it"))
        out.append("Shot by shot, the open ground a display line has while that shot is on screen (a line is seated for the seconds it stands, at the size you write, so write the `seat` of the shot it lands on; "
                   "two or three seats for the whole film): " + "; ".join(rows) + ". These are measured clear of heads and of words the upload prints, not of the thing the shot is about: "
                   "look at the frame and take the ground beside or under the subject, never across it.")
    return out


def colour_part(work, styles):
    """What the upload's colour measures, beside the cards it was offered: the look is chosen against these."""
    try:
        from . import grade
        arr = grade.frames(work)
        if arr is None:
            return []
        px = grade.pixels(arr)
        px = px[:: max(1, len(px) // grade.SOLVE_PX)]
        n = grade.numbers(px)
        skin = float(grade.apply(px, {})[1].mean())
    except Exception:  # noqa: BLE001 - a Brief without this line is still a Brief
        return []
    lean = ""
    if n.get("sh"):
        a, b = n["sh"]
        lean = ", its shadows lean " + ("neutral" if abs(a) < 2 and abs(b) < 2 else ("warm" if b > 0 else "cool") + (" and green" if a < -2 else " and magenta" if a > 3 else ""))
    out = ["## Colour",
           f"The upload measures L* {n['L5']:.0f} / {n['L50']:.0f} / {n['L95']:.0f} at its 5th, 50th and 95th percentile, chroma {n['C']:.0f}{lean}; skin is {int(skin * 100)}% of the frame. "
           + ("It is dark: a design that darkens loses it. " if n["L50"] < 22 else "It is bright and flat: it can take contrast. " if n["L5"] > 12 and n["L50"] > 55 else "")]
    cards = [f"{s} {grade.CARDS[s]['L5']:.0f} / {grade.CARDS[s]['L50']:.0f} / {grade.CARDS[s]['L95']:.0f}, chroma {grade.CARDS[s]['C']:.0f}" for s in styles if s in grade.CARDS]
    if cards:
        out.append("The cards measure, the same way: " + "; ".join(cards) + ". The look you name is solved toward its card.")
    return out


def own_bed(idx, per, music=False):
    """Does the upload carry a track of its own under most of it, before a film exists? The governor's reading
    (taste.has_bed: any steady sound that is not a voice), or with `music` the stricter one a bed is decided on
    (bed.own_track: loud enough to be the programme, not the hum of a room)."""
    dur = float(per["dur"])
    words = idx.get("words") or []
    bins = (per.get("audio") or {}).get("rms_db") or []
    if music:
        from . import bed as bedlib
        return bedlib.own_track(bins, len(words), dur, (per.get("audio") or {}).get("music"))
    if bins and len(words) / max(dur, 1e-3) < 1.0:
        top = sorted(bins)[int(len(bins) * 0.9)]
        return sum(1 for b in bins if b >= top - 20.0) >= 0.5 * len(bins) and top > -45.0
    return False


def supply_part(idx, per, bin_items, work=None):
    """What this footage can carry, in numbers, before a film exists."""
    from . import bed as bedlib
    dur = float(per["dur"])
    own = max(0, len(per.get("shots") or []) - 1)
    n = len(bin_items or [])
    bed = own_bed(idx, per)
    given = bool(work) and not own_bed(idx, per, music=True) and bedlib.brief_line(work) is not None       # the film gets a bed of its own (score.bed)
    out = ["## Supply"]
    rows = []
    for label, np10 in (("held as one take, no found picture", own / max(dur, 1e-3) * 10), (f"with all {n} Bin pictures cut in", taste.reach(per, bin_items, dur))):
        cls = taste.klass(np10, dur)
        al = taste.allow({"cls": cls, "np10": np10, "dur_s": dur, "bed": bed or given})
        rows.append(f"{label}: {np10:.1f} new pictures per 10 s, class {cls}: camera moves {al['camera']}, sounds {al['sounds']}, display lines {al['display']} at {al['seats']} seats, cards {al['cards']}, flashes {al['flashes']}")
        if not n:
            break
    out.append(f"The upload has {own} cut(s) of its own, {dur:.1f} s, {'a sound bed' if bed else 'no bed of its own'}. What it carries, " + "; ".join(rows) + ". The compiler counts the pictures you really cut to and holds the film to that.")
    return out


def bed_part(work, own_bed=False):
    """What the Director is told about the film's music (score.bed)."""
    from . import bed
    line = None if own_bed else bed.brief_line(work)
    if line:
        return ["## Bed", line]
    if own_bed:
        return ["## Bed", "The upload carries its own track: it is the film's music, and no bed is added. `film.music` is \"none\"."]
    return ["## Bed", "No bed is available for this film: `film.music` is \"none\", and its sound is the upload's own and what you place."]


# ----------------------------------------------------------------- prefix


def prefix_text():
    with open(PREFIX, encoding="utf-8") as f:
        return f.read()


# ----------------------------------------------------------------- film part


def doubtful_words(idx):
    """Is the transcript noise rather than speech: under four words, or a mean confidence under 0.75?"""
    words = idx.get("words") or []
    if not words:
        return False
    return len(words) < 4 or transcript_confidence.low_mean(words)


def scout_part(scout, idx=None):
    if not scout:
        return ["## Asks", "The Scout has not run."]
    lang = scout.get("lang")
    said = f"Customer's language `{lang}`: write every `job` and every word of type in it."
    if idx is not None and (doubtful_words(idx) or not idx.get("words")) and not scout.get("asks"):
        # the language was guessed from noise: a firework clip got its title in Finnish (p5571, 13 Nov). Nor is it
        # English by default: a tin labelled in Spanish, with no word spoken, was titled "Turmeric", then "Gold you
        # take daily" (p5582)
        said = ("The customer's language is not known: nothing is spoken that can be trusted as speech, and nothing was typed. Write every `job` and every word of type in the "
                "language the frames themselves print (a label, a caption, a sign). A title may identify the exact product from its label when that label is too small to read in the wide shot; remove the title on the readable label close-up. Never invent a slogan just to avoid repeating a label. "
                "With nothing printed, in `en`.")
    out = ["## Asks", f"The Scout read the request. Scope `{scout.get('scope')}`. {said} {scout.get('about', '')}".strip()]
    if scout.get("scope") == "surgical":
        out.append("The product makes the literal change on its own. This Score is the director's cut built alongside it, offered once: write the whole film.")
    if scout.get("asks"):
        for a in scout["asks"]:
            line = f"{a['id']}: \"{a.get('said')}\" probe {a.get('probe')}"
            if a.get("min") is not None:
                line += f" min {a['min']}"
            if a.get("note"):
                line += f". {a['note']}"
            out.append(line)
        out.append("Each ask gets a bind line.")
    else:
        out.append("No asks: the customer typed nothing. The film is the whole brief.")
    if scout.get("fixes"):
        out.append("=> marks are a cheap model's hearing. You read the sentence and decide what was said. Each correction you keep is a fix line, spelled as the caption should read.")
    return out


def bin_part(work):
    b = jload(os.path.join(work, "bin.json"))
    if not b or not (b.get("items") or b.get("own_lines")):
        return ["## The Bin", "Empty so far. Plates and the upload only."], None
    out = ["## The Bin", "On the last board. Everything here exists: it is real files."]
    mine = [w.get("want") for w in b.get("wishes", []) if w.get("mine")]
    if mine:
        out.append("The customer's own, so only the upload shows these: " + "; ".join(str(x) for x in mine[:4]) + ".")
    out.append("Video runs from the in-point you give, `bin:N@2.5`.")
    for it in b.get("items", []):
        line = f"bin:{it['id']} {it['kind']}"
        if it.get("dur"):
            line += f" {it['dur']:.1f}s"
        line += f" {it.get('w')}x{it.get('h')} {it.get('what', '')}".rstrip()
        if it.get("for"):
            line += f" (for {it['for']})"
        if it.get("design"):
            line += ". Designed from the words said there: it is type, so no type goes on it"
        elif any(r.get("text") for r in it.get("seen") or []):
            line += ". Holds printed words"
        if any(r.get("faces") for r in it.get("seen") or []):
            line += f". Shows {it['named']}, as the words name" if it.get("named") else ". Holds a stranger's face"
        if it.get("hook"):
            line += ". THE HOOK PICTURE: what the film is about. It opens the film under the title, or is cut in inside the first 3 s"
        out.append(line)
    if b.get("own_lines"):
        out.append("The upload's own details, each another moment of it re-framed; on the board after the found pictures. Cut to one by its id, "
                   '`"pic":"view:0"`, for 1 to 2 s: it is a new picture like a Bin picture, an insert an editor would have shot, and it needs no `for`. '
                   "They carry a film whose Bin is otherwise empty: open on the strongest, and come back to one where the take runs long:")
        out += b["own_lines"]
    if b.get("plates"):
        out.append("Plates ready for any beat: " + " ".join(f"{p['id']} {p['c0']}>{p['c1']} ({p.get('why', '')})" for p in b["plates"]))
    return out, os.path.join(work, "bin_board.jpg")


def film_text(work, idx, sess, per, x, scout, styles, cards, bin_items=None, speech_facts=()):
    prompts = sess.get("prompts") or []
    out = ["# This film", "## The ask"]
    names = [u.get("filename") for u in sess.get("uploads") or [] if u.get("filename")]
    if names:
        out.append("File name: " + ", ".join(names))
    if prompts:
        for p in prompts:
            out.append("Customer, verbatim: " + json.dumps(p["text"], ensure_ascii=False))
    else:
        out.append("The customer uploaded and typed nothing.")
    if idx.get("previous_visual_score"):
        out.append("Adapt this earlier visual plan to the recovered words, sentence endings and soundtrack. "
                   + str(idx["previous_visual_score"]))
    if idx.get("first_film"):
        out.append("In the first second place a hook title on the action. Use one continuous source interval through the promised action, from anticipation through contact and landing. Compress repeated movement and static screens to the change the viewer needs. End the title "
                   "at its shot boundary. Name each chapter with words beside its number. Give it one centred seat clear of picture "
                   "text. Write the opening and the last beat together: when a measured time, "
                   "quantity or resolution pays off in a counter, establish that same fact in "
                   "the hook. Count from a meaningful start as one formatted value over footage, then hold the exact final value on a sharp payoff shot for 1.5 seconds. "
                   "End at a complete sentence or the visible resolution, with a short sound tail. Illustrate changes in resolution by holding a recognisable source picture before a flash gesture with mode:mosaic on that same picture. Use a hard cut between faces. Select clean source frames either side of a "
                   "baked transition. For a desktop, name the relevant dialog or reading column "
                   "as a source view for the shot, using its measured bounds. Rebuild wide title slides using their exact printed words in native portrait type and their source colours. Preserve logos as complete images.")
    talk = [w for w in idx.get("words") or [] if not w.get("filler")]
    if idx.get("first_film") and talk and float(talk[-1]["t1"]) - float(talk[0]["t0"]) > 75:
        out.append(f"This talk runs {float(talk[-1]['t1']) - float(talk[0]['t0']):.0f} s. Its first film is the strongest 30 to 60 s of it: "
                   "one complete thought told in the talk's own order, with only the hook moved to the front, and "
                   "everything else dropped. It ends on the sentence that concludes that thought, or on the "
                   "speaker's own farewell when they sign off, never on what follows it.")
    if idx.get("first_film") and not idx.get("words"):
        out.append("Build this highlight from the visible moments alone. Write each beat's exact "
                   "source in and out, and its finite picture lengths in frames. End when the "
                   "payoff lands: use the in-game clock or other legible evidence for the hook, "
                   "and cut away from idle screens between actions. The finishing reaction may "
                   "be short or long as its action requires. There is no target runtime. Mark "
                   "chapter counters with chapter:true; keep factual counters as numbers.")
    typography = idx.get("source_typography") or {}
    import source_typography
    printed = source_typography.printed_speech_share(idx)
    if typography.get("caption_track") == "complete" or (printed or 0) >= 0.5:
        evidence = str(typography.get("reason") or "") if typography.get("caption_track") == "complete" else \
            f"the frames print {round(100 * printed)}% of the spoken words as they are said"
        out.append("The upload already carries its spoken narrative in changing printed type. Preserve that reading track, without adding a second caption track or repeating its words as display titles. "
                   "Each printed line belongs under the voice that says it: a cut to another moment of the upload shows a moment that prints no line (drone, people, equipment), and each such moment is used once. "
                   "This does not replace the edit: develop its story, footage, sound and intentional visual design around the existing type. Evidence: " + evidence)
    if typography.get("finished_piece"):
        marks = "; ".join(f"{m.get('what')} at {m.get('box')} from {m['t'][0]:.1f} s to {m['t'][1]:.1f} s"
                          for m in (typography.get("marks") or [])[:8] if m.get("box") and m.get("t"))
        out.append("The upload is itself a finished designed piece (" + str(typography.get("frames_reason") or typography.get("reason") or "read on its frames")[:240] + "). "
                   "Its own animation, type and sound are the film: play it through in its own time and order, and frame every second so its "
                   "own marks stay whole" + (f" ({marks}, as fractions of the source picture)" if marks else "") + ". "
                   "What you add frames and lifts the piece; it never covers, re-cuts or crops through its design.")
    if typography.get("designed_layout"):
        shape = (idx.get("first_film") or {}).get("frame")
        layout = (f"Compose it for the required {shape} canvas, giving its pictures and words readable space in a deliberate arrangement. "
                  if shape else "Unless the customer explicitly requests a new aspect ratio, keep its native canvas. ")
        out.append("The upload is a composed graphic layout. " + layout +
                   "Preserve its printed words and the relationships between its pictures. "
                   "Do not place the whole design as a tiny strip between blurred bars or punch through its typography.")
    out += words_part(work, idx, per, x, scout)
    from . import speech_edges
    out += speech_edges.brief_lines(speech_facts)
    out += footage_part(per, idx)
    out += seats_part(work, idx, per)
    out += colour_part(work, styles)
    out += audio_part(idx, per)
    out += ["## Frames",
            "Boards 1-3: frames in time order. Each stamp reads @source-second, then the word being spoken. Green box face, yellow box free space on the first cell. White ticks mark every .1 of the frame. Board 4: details, softness, palette."]
    out += scout_part(scout, idx)
    out += supply_part(idx, per, bin_items, work)
    out += bed_part(work, own_bed(idx, per, music=True))
    out.append("## Style cards")
    out.append("Real films from the folder that this footage can supply. The frames follow, one board per card, after the frame boards. Numbers are that film's, measured. `system.card` is one of these: " + " ".join(styles) + ".")
    for s in styles:
        out.append(cards[s])
    out += bin_part(work)[0]
    return "\n".join(out) + "\n"


def boards_for(work, idx, per, pages=(1, 2, 3, 4)):
    """The four frame boards. The Scout reads the first, so these come before anything else."""
    out = os.path.join(work, "brief")
    os.makedirs(out, exist_ok=True)
    src = os.path.join(work, "source.mp4")
    rows, cols, cw, ch = layout(per["W"] / per["H"])
    per_board = rows * cols
    times = pick_times(per, per_board * 3)
    for i in range(3):
        if i + 1 in pages:
            boards.save(frame_board(src, per, idx, times[i * per_board:(i + 1) * per_board], rows, cols, cw, ch), f"{out}/board_{i + 1}.jpg", quality=86)
    if 4 in pages:
        boards.save(detail_board(src, per, idx), f"{out}/board_4.jpg", quality=86)
        printed = f"{out}/printed_text.jpg"
        if per.get("text"):
            boards.save(printed_text_board(src, per), printed, quality=86)
        elif os.path.exists(printed):
            os.unlink(printed)
    return dict(rows=rows, cols=cols, cell=[cw, ch], per_board=per_board), times


def build(work, idx, sess, per, scout, grid=None):
    out = os.path.join(work, "brief")
    os.makedirs(out, exist_ok=True)
    src = os.path.join(work, "source.mp4")
    from . import source_audio
    x = source_audio.decode(src, work) if idx.get("words") else np.zeros(0)
    from . import speech_edges
    speech_facts = speech_edges.at_words(idx, x) if idx.get("first_film") else []
    with open(STYLES, encoding="utf-8") as f:
        cards = json.load(f)
    bin_items = (jload(os.path.join(work, "bin.json")) or {}).get("items") or []
    styles = pick_styles(idx, per, bin_items)
    with open(os.path.join(work, "stress.json"), "w") as f:      # the compiler ranks devices by the voice's own stress
        json.dump(stress_map(idx, x) if len(x) else {}, f)
    # text, under the cap: a third card goes first, then a second, each recorded
    dropped = []
    while True:
        txt = film_text(work, idx, sess, per, x, scout, styles, cards, bin_items, speech_facts)
        est = estimate(work, txt, styles)
        if est <= FILM_CAP or len(styles) <= 1:
            break
        dropped.append(dict(part=f"style card {styles[-1]}", why=f"estimate {est} over {FILM_CAP}"))
        styles = styles[:-1]
    with open(f"{out}/film.txt", "w", encoding="utf-8") as f:
        f.write(txt)
    man = dict(built=time.strftime("%Y-%m-%d %H:%M:%S"), styles=styles, grid=grid, dropped=dropped, estimate=est)
    with open(f"{out}/manifest.json", "w") as f:
        json.dump(man, f, indent=1)
    return man


def image_tokens(path):
    with Image.open(path) as im:
        return im.width * im.height // 750


def estimate(work, txt, styles):
    t = int(len(txt) / 2.1)            # measured on the slice's Briefs: digits and ids run about 2.2 chars a token
    t += 4 * (BOARD_W * BOARD_H // 750)
    for s in styles:
        p = os.path.join(STYLE_DIR, f"{s}.jpg")
        if os.path.exists(p):
            t += image_tokens(p)
    if os.path.exists(os.path.join(work, "bin_board.jpg")):
        t += BOARD_W * BOARD_H // 750
    return t


def image_block(path):
    with open(path, "rb") as f:
        data = base64.standard_b64encode(f.read()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}


def load(work):
    """(system, content) for the Director call. Stable bytes in system so the cache hits."""
    out = os.path.join(work, "brief")
    with open(f"{out}/manifest.json") as f:
        man = json.load(f)
    system = [{"type": "text", "text": prefix_text(), "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    with open(f"{out}/film.txt", encoding="utf-8") as f:
        content = [{"type": "text", "text": f.read()}]
    for i in range(1, 5):
        content.append({"type": "text", "text": f"Board {i}"})
        content.append(image_block(f"{out}/board_{i}.jpg"))
    for s in man["styles"]:
        p = os.path.join(STYLE_DIR, f"{s}.jpg")
        if os.path.exists(p):
            content.append({"type": "text", "text": f"Style card {s}"})
            content.append(image_block(p))
    bb = os.path.join(work, "bin_board.jpg")
    if os.path.exists(bb):
        content.append({"type": "text", "text": "The Bin"})
        content.append(image_block(bb))
    content.append({"type": "text", "text": "Now the Score: JSONL only, every line complete."})
    return system, content

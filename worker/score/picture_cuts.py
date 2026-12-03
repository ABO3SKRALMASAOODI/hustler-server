"""Picture changes on the fixed judge3/edit_delta pixel ruler.

The Director's source index can miss cuts (p5575 had two indexed shots for
four routine actions). Measure the actual proxy before its local brief is made.
This does not modify the stored project index or interpret any words.
"""
import copy
import os
import subprocess
import time

import cv2
import numpy as np

FPS, MAX_FRAMES = 15.0, 5400


def blank_intervals(frames, fps):
    """Nearly uniform black, not a dark subject, measured on decoded pixels.

    Two consecutive samples are required. These are source facts for the
    editor, not new shots or a verdict about an intentional fade.
    """
    if not len(frames):
        return []
    gray = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames])
    flat = gray.reshape(len(gray), -1).astype(np.float32)
    black = (np.quantile(flat, .99, axis=1) <= 12) & (flat.std(axis=1) <= 2)
    edges = np.diff(np.r_[False, black, False].astype(np.int8))
    return [[round(a / fps, 4), round(b / fps, 4)]
            for a, b in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1))
            if b - a >= 2]


def selected_blanks(l1, index):
    """Locate source blanks within actual compiled picture selections."""
    intervals = (index.get('director_cut_measure') or {}).get('blank_intervals') or []
    fps = float(l1['fps'])
    rows = []
    for item in l1.get('items') or []:
        if item.get('k') != 'shot' or item.get('pic') != 'main' or not item.get('src'):
            continue
        a, b = item['src']
        if b <= a:
            continue
        f0, f1 = item['f']
        for lo, hi in intervals:
            start, end = max(a, lo), min(b, hi)
            if end - start < 1 / fps:
                continue
            scale = (f1 - f0) / fps / (b - a)
            rows.append({'id': item['id'], 'source': [start, end],
                         'programme': [f0 / fps + (start - a) * scale,
                                       f0 / fps + (end - a) * scale]})
    return rows


def boundaries(frames, fps):
    if len(frames) < 3:
        return [], []
    gray = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames]).astype(np.float32)
    hists = []
    for f in frames:
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        h = cv2.calcHist([hsv], [0, 1, 2], None, [8, 4, 4], [0, 180, 0, 256, 0, 256])
        hists.append((h / (h.sum() + 1e-6)).ravel())
    hists = np.stack(hists)
    pixels = np.abs(gray[1:] - gray[:-1]).mean(axis=(1, 2)) / 64.0
    hist = np.abs(hists[1:] - hists[:-1]).sum(axis=1) / 2.0
    score = 0.5 * np.clip(pixels, 0, 1.5) + 0.5 * hist
    size = int(max(9, 1.2 * fps))
    # ndimage's nearest-edge median, including its upper median for an even
    # window. NumPy/OpenCV are on the production image; SciPy is not.
    padded = np.pad(score, (size // 2, (size - 1) // 2), mode='edge')
    windows = np.lib.stride_tricks.sliding_window_view(padded, size)
    base = np.partition(windows, size // 2, axis=-1)[:, size // 2]
    hits = np.where((score > 0.22) & (score > 3.0 * base + 0.06))[0]
    cuts, flashes, i = [], [], 0
    while i < len(hits):
        k = hits[i]; j = i
        while j + 1 < len(hits) and hits[j + 1] - hits[j] <= 2:
            j += 1
        last = hits[j]
        if j > i and k >= 1 and last + 2 < len(frames):
            back = np.abs(gray[k] - gray[min(last + 1, len(frames) - 1)]).mean() / 64.0
            if back < 0.12:
                flashes.append(round((k + 1) / fps, 3)); i = j + 1
                continue
        cuts.append(round((last + 1) / fps, 3)); i = j + 1
    return cuts, flashes


def soft_transitions(frames, fps):
    """Find a loss and recovery of edge detail between two clear pictures.
    A baked dissolve and a defocus can both make poor places to cut to a face.
    A sustained soft take, hard cut or fade to black is a different signal.
    """
    if len(frames) < 7 or fps < 4:
        return []
    edge, light = [], []
    for frame in frames:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        edge.append(cv2.Laplacian(gray, cv2.CV_32F).var())
        light.append(gray.mean())
    radius = max(3, round(fps * 1.3))
    energy = np.convolve(np.pad(edge, 1, mode="edge"), [0.25, 0.5, 0.25], "valid")
    spans = []
    for i in range(2, len(energy) - 2):
        if not energy[i - 1] > energy[i] <= energy[i + 1]:
            continue
        left = max(0, i - radius)
        a = left + int(np.argmax(energy[left:i]))
        b = i + 1 + int(np.argmax(energy[i + 1:i + radius + 1]))
        shoulder = min(energy[a], energy[b])
        if shoulder < 30 or energy[i] > .76 * shoulder or min(light[a:b + 1]) < 18:
            continue
        while a < i and energy[a] > .9 * shoulder:
            a += 1
        while b > i and energy[b] > .9 * shoulder:
            b -= 1
        if b - a < max(2, fps * .2):
            continue
        lo, hi = round(a / fps, 3), round((b + 1) / fps, 3)
        if spans and lo <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], hi)
        else:
            spans.append([lo, hi])
    return spans


def baked_dissolves(frames, fps, soft):
    """Confirm both endpoint images coexist during a measured loss of detail."""
    spans = []
    for start, end in soft:
        a, b = max(0, round(start*fps)-1), min(len(frames)-1, round(end*fps))
        if b-a < 4:
            continue
        lo = np.asarray(frames[a], dtype=np.float32)
        diff = np.asarray(frames[b], dtype=np.float32) - lo
        energy = float(np.mean(diff**2))
        if energy < 64:
            continue
        weights, errors = [], []
        for i in range(a+1, b):
            observed = np.asarray(frames[i], dtype=np.float32) - lo
            w = float(np.mean(observed*diff)) / energy
            weights.append(w)
            errors.append(float(np.mean((observed-w*diff)**2)) / energy)
        if (max(weights)-min(weights) > .45 and np.min(np.diff(weights)) >= -.06
                and np.quantile(errors, .75) < .12):
            spans.append([a/fps, b/fps])
    return spans


HOLD_MOST_S = .2     # a mixed stretch this short is held on a clean frame; a longer one plays: a held face is a freeze


def cut_dissolves(l1, spans, source_duration, source_fps, spoken=()):
    """Replace the mixed source frames with a cut between the two clean pictures.

    Only the mixed frames change. The surviving dialogue, captions and every
    later visual event retain their exact programme clock. A mixed stretch up
    to HOLD_MOST_S holds a clean frame; a longer one plays the live clean
    frames either side of it, so the picture never freezes (holding one frame
    froze p6329's cards for 2.5 s). A dissolve the voice speaks across
    (``spoken`` word spans) is the speaker's own picture and plays as recorded:
    held, it froze p6338's face for 0.88 s while he talked.
    """
    spans = [(lo, hi) for lo, hi in spans
             if not any(w0 < hi and w1 > lo for w0, w1 in (spoken or ()))]
    long_spans = [(lo, hi) for lo, hi in spans if hi - lo > HOLD_MOST_S]
    spans = [(lo, hi) for lo, hi in spans if hi - lo <= HOLD_MOST_S]
    out = []
    for it in l1["items"]:
        if it.get("k") != "shot" or it.get("pic") != "main" or not it.get("src"):
            out.append(it)
            continue
        s, e = it["src"]
        a, b = it["f"]
        if e <= s:
            out.append(it)
            continue
        cut = [(max(lo, s), min(hi, e)) for lo, hi in long_spans if lo < e and hi > s]
        if cut:
            # The mixed seconds leave this piece and its clean seconds play evenly across its frames: a little
            # slower, never frozen, never a frame the previous piece already showed.
            clean, at = [], s
            for lo, hi in sorted(cut):
                if lo > at:
                    clean.append((at, lo))
                at = max(at, hi)
            if e > at:
                clean.append((at, e))
            total = sum(q - p for p, q in clean)
            if total > 1/source_fps:
                f, done = a, 0.
                for i, (p, q) in enumerate(clean):
                    done += q - p
                    z = b if i == len(clean)-1 else a + round((b-a) * done / total)
                    if z > f:
                        row = dict(it, id=f"{it['id']}.cut{i}", f=[f, z], src=[p, q])
                        for k in ("crop", "rect", "x", "y", "s", "op", "rot", "blur"):
                            v = it.get(k)
                            if isinstance(v, list) and len(v) == b-a and (k not in ("crop","rect") or isinstance(v[0], list)):
                                row[k] = v[f-a:z-a]
                        out.append(row)
                    f = z
                continue
        frame_at = lambda t: min(b, max(a, round(a+(b-a)*(t-s)/(e-s))))
        stops = {a, b}
        for lo, hi in spans:
            if lo < e and hi > s:
                stops.update(frame_at(t) for t in (lo, (lo+hi)/2, hi))
        if len(stops) == 2 and not any(lo <= s and e <= hi for lo, hi in spans):
            out.append(it)
            continue
        times = sorted(stops)
        for i, (f, z) in enumerate(zip(times, times[1:])):
            src = [s+(e-s)*(v-a)/(b-a) for v in (f, z)]
            mid = sum(src)/2
            row = dict(it, id=f"{it['id']}.cut{i}", f=[f,z], src=src)
            for k in ("crop", "rect", "x", "y", "s", "op", "rot", "blur"):
                v = it.get(k)
                if isinstance(v, list) and len(v) == b-a and (k not in ("crop","rect") or isinstance(v[0], list)):
                    row[k] = v[f-a:z-a]
            interval = next(((lo, hi) for lo, hi in spans if lo < mid < hi), None)
            if interval:
                lo, hi = interval
                frame = 1/source_fps
                t = lo-frame if mid < (lo+hi)/2 else hi
                t = min(max(0., t), max(0., source_duration-frame))
                row.update(src=[t, min(t+frame, source_duration)], source_hold=True)
            out.append(row)
    l1["items"] = out


def native_cut_times(path, record, budget=8.):
    """Recover the timestamp of the incoming decoded frame at each sampled cut."""
    if not record or "native_cuts" in record or not record.get("cuts"):
        return record
    cuts = record["cuts"]
    radius = min(.16, 1.25 / max(1., record.get("fps", FPS)))
    until = time.monotonic() + budget
    cap = cv2.VideoCapture(os.fspath(path))
    edges = []
    try:
        for k, cut in enumerate(cuts):
            if time.monotonic() >= until or not cap.isOpened():
                break
            lo = max(0., cut-radius, (cuts[k-1]+cut)/2 if k else 0.)
            hi = min(cut+radius, (cut+cuts[k+1])/2 if k+1<len(cuts) else cut+radius)
            if not cap.set(cv2.CAP_PROP_POS_MSEC, max(0.,lo-.08)*1000):
                continue
            prev = None
            peak, best = 0., None
            for _ in range(128):
                ok, frame = cap.read()
                if not ok:
                    break
                t = cap.get(cv2.CAP_PROP_POS_MSEC)/1000
                if t > hi:
                    break
                small = cv2.resize(frame, (64,48), interpolation=cv2.INTER_AREA)
                if t >= lo and prev is not None:
                    delta = float(cv2.absdiff(small,prev).mean())
                    if delta > peak:
                        peak,best = delta,t
                prev = small
            if best is not None:
                edges.append([cut, round(best,6)])
    finally:
        cap.release()
    exact = dict(edges)
    return dict(record, cuts=[exact.get(t,t) for t in cuts], native_cuts=edges)


def align_source_spans(l1, record, talk=None):
    """Apply the measured source edge while the output frames remain fixed.

    The spine's picture stretches too: the base keep is lowered from them, not
    from the shots. p6092's keep [102.45, 102.95] ran one frame past the
    upload's cut at 102.93 s, and one frame of the next screen (a chat) showed
    between the VS screen and the map. A stretch of the voice (``talk``) keeps
    its exact word edges."""
    edges=(record or {}).get("native_cuts") or []
    if not edges:
        return
    tolerance=min(.05, .5/max(1.,record["fps"]))

    def snapped(span):
        fixed=[]
        for t in span:
            sampled,native=min(edges,key=lambda pair:min(abs(t-pair[0]),abs(t-pair[1])))
            fixed.append(native if min(abs(t-sampled),abs(t-native)) <= tolerance else t)
        return fixed if fixed[1]>fixed[0] or span[1]==span[0] else list(span)

    for item in l1.get("items") or []:
        span=item.get("src")
        if item.get("pic")!="main" or not span or len(span)!=2:
            continue
        item["src"]=snapped(span)
    for i, piece in enumerate(l1.get("spine") or []):
        span=piece.get("src")
        if not span or len(span)!=2 or (talk is not None and i < len(talk) and talk[i]):
            continue
        fixed=snapped(span)
        if fixed[0]==span[0] and fixed[1]!=span[1]:
            # The stretch keeps its length: the base is lowered from source lengths while every overlay keeps
            # its programme frames, so a shortened stretch slid the whole base behind them (p6092 round 6: two
            # exposed-base frames and a 0.13 s replay). Its picture moves by under a frame to end on the cut.
            d=fixed[1]-span[1]
            fixed=[max(0., span[0]+d), fixed[1]]
        elif fixed[0]!=span[0] and fixed[1]!=span[1]:
            fixed=list(span)                  # both edges on cuts: one whole shot, already within a frame of them
        piece["src"]=fixed


def measure(path, video, timeout=12.0):
    dur = float(video['duration']); W, H = int(video['width']), int(video['height'])
    fps = min(FPS, MAX_FRAMES / max(dur, 1.0))
    scale = 96.0 / max(W, H)
    w, h = [max(16, int(round(n * scale / 2)) * 2) for n in (W, H)]
    cmd = [os.environ.get('FFMPEG_BIN', 'ffmpeg'), '-nostdin', '-v', 'error', '-threads', '2', '-i', str(path),
           '-map', '0:v:0', '-vf', f'fps={fps:.4f},scale={w}:{h}:flags=area',
           '-frames:v', str(MAX_FRAMES), '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-']
    raw = subprocess.run(cmd, capture_output=True, check=True, timeout=timeout).stdout
    n = len(raw) // (w * h * 3)
    if n < 3:
        raise ValueError('source cut measurement has fewer than three frames')
    frames = np.frombuffer(raw[:n*w*h*3], np.uint8).reshape(n, h, w, 3)
    cuts, flashes = boundaries(frames, fps)
    soft = soft_transitions(frames, fps)
    return native_cut_times(path, dict(method='judge3_pixel_cuts', fps=fps, frames=n, cuts=cuts, flashes=flashes,
                soft_transitions=soft, baked_dissolves=baked_dissolves(frames, fps, soft),
                blank_intervals=[[a, min(b, dur)] for a, b in blank_intervals(frames, fps)
                                 if a < dur]))


def refine(index, path):
    local = copy.deepcopy(index or {})
    try:
        rec = measure(path, local.get('video') or {})
        dur = float(local['video']['duration'])
        edges = [0.0] + [t for t in rec['cuts'] if 0 < t < dur] + [dur]
        local['shots'] = [dict(id=i+1, start=a, end=b, caption=None, thumb_key=None)
                          for i, (a, b) in enumerate(zip(edges, edges[1:]))]
        local['director_cut_measure'] = rec
    except Exception as exc:
        local['director_cut_measure'] = dict(unavailable=type(exc).__name__)
    return local

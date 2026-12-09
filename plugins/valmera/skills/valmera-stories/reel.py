"""Story reels: a narrated true story cut the way the @metromedia.house reels are cut (week-1112/judge/metromedia/TEARDOWN.md).

The owner rated our first story films 4-5 of 10 (lanes/RATINGS/2026-11-13-O.json, 2026-11-13-PROOF.json). Their gaps, and
what this builder does about each:

  too few pictures      a new picture about every 0.6 s (the judge: 16 cuts a 10 s, median shot 0.49 s): each line's real
                        footage first, then photographs of what it names, then footage of the same thing found for other
                        lines, then a clip cut inside itself on an unplayed part of its range
  one portrait reused   a photograph is shown once; a second time only twelve seconds later, on another part of it, and never
                        a third time; a clip's seconds are never played twice
  text-only stretches   every frame has a real picture under it; type sits on pictures
  narrator over a face  a clip of a person speaking on camera (their mouth moves, measured on the clip's own frames) never
                        plays under the narrator: the person speaks in their own voice (a real voice cut in) or not at all
  no collages, flashes, section finishes
                        lines that name several things land as tilted prints stacking over each other (three and more layers);
                        a flash frame opens each turn of the story (negative into the low point, white into the payoff); each
                        section carries the finish of the years it speaks from (black and white with a film gate for the
                        archive years, scanlines for the television years, colour for today; the low point in black and white)

Then the engines, as every film: the judge's pace and camera moves (scene.pace), one look solved on the film's own pictures
(scene.looks), a soft first frame on one new picture in three, captions inked word by word at one seat, the writer's display
strings landing large on the words that say them, the references' sounds on what lands (score.sound). The music is laid after
the render by the shell (MUSIC2). The four styles differ in how a picture is shown and in type and colour:

  reel       pictures fill the phone; yellow accent, heavy grotesk display words
  archive    the past in black and white with grain and a film gate, a projector flash into each run; cream serif italic
  window     each picture in a framed window over itself out of focus (three layers); cyan accent, condensed capitals
  pinboard   most lines land as prints pinned over each other on a dark board; orange accent, high-contrast serif

No model is read here: which segment is a turn, which year it speaks from and what it displays are the writer's
(writer.STYLE_DATA). Faces, mouths, stress and loudness are measured.

14 Nov, when the pack carries per-line verdicts (pack["fit"], fit.py; the rater found 19% of a film under words its
pictures contradicted): the cut (cut_fit) puts on a line only a picture whose verdict passes for that line and never
recycles one across lines (its own clips, the most moving first; spare clips of other lines; photographs; a designed
card from the line's own display item; a reframe of the current take, at most 1.2 s); shot lengths follow the judge's
distribution; finishes are the writer's devices only (colour base, 12-25% of the voice, a ramp into colour at the
turn); prints keep moving; white frames are 1-2 frames at full strength; names land as supers on their first mention.
Without verdicts (a marketing film, an older pack) the cut is the one above, unchanged.
"""
import json
import math
import os
import subprocess

import film as F
import evidence_cut
import fit

FPS, W, H, LEAD_F = F.FPS, F.W, F.H, F.LEAD_F
PHOTO_SHOWN_MAX = 2       # a reuse pass shows one photograph at most this many times in the film (its first showing included)
HOLD_GAP_S = 3.5          # a phrase with no picture of any kind: the picture on screen runs on this long before a card
HOLD_MAX_S = 5.0          # ... while the held picture's whole span stays within this
Clock, r4, smooth = F.Clock, F.r4, F.smooth

STYLES = {
    "reel": dict(name="Story Reel", layout="bleed", ink="#F4EFE6", accent="#F2C14E", look="story_low",
                 dsp=dict(font="InterDisplay-Black.ttf", px=150, track=-2), upper=True, grain=0.014, vignette=0.40,
                 collage=0.26, aim_s=0.6, cap_y=0.615, flash="sections"),
    "archive": dict(name="Archive", layout="bleed", ink="#F2EDE4", accent="#E9D8A6", look="story_low",
                    dsp=dict(font="DMSerifDisplay-Italic.ttf", px=150, track=0), upper=False, grain=0.03, vignette=0.46,
                    collage=0.22, aim_s=0.65, cap_y=0.615, flash="runs"),
    "window": dict(name="Window", layout="window", ink="#F4F6F8", accent="#7FE3FF", look="story_cold",
                   dsp=dict(font="Anton-Regular.ttf", px=160, track=1), upper=True, grain=0.012, vignette=0.36,
                   collage=0.22, aim_s=0.66, cap_y=0.665, flash="sections"),
    "pinboard": dict(name="Pinboard", layout="bleed", ink="#F6F1E7", accent="#FF7A3D", look="story_low",
                     dsp=dict(font="PlayfairDisplay-Black.ttf", px=128, track=-1), upper=False, grain=0.02, vignette=0.38,
                     collage=0.55, aim_s=0.66, cap_y=0.675, flash="sections", paper=True),
}
ORDER = ["reel", "pinboard", "archive", "window"]

WINDOW_BOX = (0.04, 0.205, 0.96, 0.593)
PRINT_W = 0.60
PRINT_ROT = (-2.8, 2.1, -1.4, 2.6, -2.2)
PRINT_AT = ((0.36, 0.385), (0.64, 0.445), (0.40, 0.470), (0.62, 0.380), (0.50, 0.430))
BED = dict(lift=0, gamma=1.0, gain=0.34, sat=0.6, contrast=1, temp=0, tint=0)
BED_FIT = dict(lift=0, gamma=1.0, gain=0.75, sat=1.0, contrast=1, temp=0, tint=0)    # the ground under prints and windows: the picture
                                                                                    # itself, lightly blurred, not a dark void
GROUND_BLUR, GROUND_BLUR_FIT = 30, 12
COLLAGE_FIT = 0.08         # with verdicts: collages only on the writer's lines, at most this share of the voice (reel, archive, window)
PRINT_W_FIT = (0.78, 0.86)
PRINT_MOVE = 0.20          # a print lands 20% large and settles over its own shot, decelerating (8%+ in its first third)
# a product recording on a narrated line (a direction's board_paths, marketing): the export whole at its own shape on the
# style's board, from PROOF_TOP down to PROOF_CLEAR above the caption seat (the caption and its pool sit on the board, never
# on the export's pixels), landing PROOF_MOVE large and PROOF_SLIDE to one side, then drifting PROOF_DRIFT on
PROOF_TOP, PROOF_CLEAR, PROOF_W_MAX = 0.055, 0.115, 0.88
PROOF_MOVE, PROOF_SLIDE, PROOF_DRIFT, PROOF_LAND_F = 0.12, 0.045, 0.03, 12
WINDOW_SHARE = 0.15        # windows of landscape footage: a budget the build sets (the rest bleeds on a cover crop the driver moves)
FLAT_TEXTURE = 5.0         # a take whose middle frame's mean gradient is under this (a logo on a plain ground) is flat
FILM_VIGNETTE_FIT = 0.12   # with verdicts the film-wide vignette is light: colour is the base, the heavy finish is a device
DIM = dict(lift=0, gamma=1.0, gain=0.46, sat=0.8, contrast=1, temp=0, tint=0)
REUSE_AFTER_S = 12.0
MAX_USES = 2
TALK_FACE_H = 0.12         # a face smaller than this share of the frame's height does not read as speaking (see talking())
TALK_SCORE = 0.75          # lip-gap change against 0.02 (median) or 0.03 (p80); on FedEx's 16 face clips a closed, posing mouth
                           # read 0.41, interview close-ups 0.83-4.3 (14 Nov)


# ----------------------------------------------------------------- a person speaking on camera, by signal

def talking(c, ffmpeg=None, windows=False):
    """True when the clip shows a person speaking on camera: a face of at least TALK_FACE_H of the frame's height whose
    lips part and close. Per frame (15 a second) YuNet finds the face and its mouth corners; the darkest row between the
    lips against the face's median tone is the lip gap; speech is that gap changing from frame to frame (score: the median
    change over 0.02 or its 80th percentile over 0.03, whichever is larger; TALK_SCORE or more speaks). (bool, score);
    with windows=True also the stretches where the lips are still ([(t0, t1)] seconds: the gap changes under 0.012 a
    frame for 0.3 s or more), where the clip may play full frame under the narrator."""
    import cv2
    import numpy as np
    path = c.get("path")
    none = (False, 0.0, []) if windows else (False, 0.0)
    if not path or not os.path.exists(path):
        return none
    ff = ffmpeg or os.environ.get("SHELL_FFMPEG") or "/Users/masaoodi/Documents/Valmera/audit/subscriber-reliability-20260908/bin-arm/ffmpeg"
    w = 480
    try:
        h = int(round(w * int(c.get("h") or H) / max(int(c.get("w") or W), 1) / 2)) * 2
        r = subprocess.run([ff, "-v", "error", "-i", path, "-vf", f"fps=15,scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                           capture_output=True, timeout=60)
        n = len(r.stdout) // (w * h * 3)
        if n < 5:
            return none
        frames = np.frombuffer(r.stdout[:n * w * h * 3], np.uint8).reshape(n, h, w, 3)
    except Exception:  # noqa: BLE001
        return none
    yunet = os.environ.get("YUNET_MODEL", "/Users/masaoodi/Documents/Valmera/.valmera/models/face_detection_yunet_2023mar.onnx")
    det = cv2.FaceDetectorYN.create(yunet, "", (w, h), 0.6, 0.3, 50)
    gap, sizes, at = [], [], []
    for fi, fr in enumerate(frames):
        _, f = det.detect(fr)
        if f is None or not len(f):
            continue
        b = max(f, key=lambda q: q[2] * q[3])
        sizes.append(b[3] / h)
        g = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        nx, ny = b[8:10]
        rmx, rmy, lmx, lmy = b[10:14]
        my, mw = (rmy + lmy) / 2, abs(lmx - rmx)
        y0, y1 = int(ny + 0.45 * (my - ny)), int(my + 0.45 * (my - ny) + 0.15 * mw)
        x0, x1 = int(min(rmx, lmx) + 0.15 * mw), int(max(rmx, lmx) - 0.15 * mw)
        m = g[max(y0, 0):max(y1, 0), max(x0, 0):max(x1, 0)]
        face = g[max(int(b[1]), 0):int(b[1] + b[3]), max(int(b[0]), 0):int(b[0] + b[2])]
        if m.size < 20 or face.size < 100:
            continue
        med = max(float(np.median(face)), 1.0)
        gap.append((med - float(np.sort(m.mean(1))[0])) / med)
        at.append(fi / 15.0)
    if len(gap) < 5 or len(sizes) < 0.6 * len(frames) or float(np.median(sizes)) < TALK_FACE_H:
        return none
    d = np.abs(np.diff(np.array(gap)))
    mad, p80 = float(np.median(d)), float(np.percentile(d, 80))
    score = max(mad / 0.02, p80 / 0.03)
    if not windows:
        return bool(score >= TALK_SCORE), round(score, 2)
    still, run0 = [], None
    for j, v in enumerate(list(d) + [1.0]):
        if v < 0.012 and run0 is None:
            run0 = at[j]
        elif v >= 0.012 and run0 is not None:
            if at[j] - run0 >= 0.3:
                still.append([round(run0, 3), round(at[j], 3)])
            run0 = None
    return bool(score >= TALK_SCORE), round(score, 2), still


# ----------------------------------------------------------------- how much a clip moves, by signal

def clip_motion(path, ffmpeg=None, landscape=False, fps=15.0, cut_luma=40.0):
    """A clip's content motion as the rater measures it: dense optical flow (Farneback) at 15 fps on 270x480 (480x270
    for a landscape clip), the global similarity (a camera move) removed by a RANSAC fit, the 90th percentile of what is
    left per frame. {"p90": its median over the clip, "curve": per frame, "global_px": the median camera move, "cuts":
    seconds where the picture changes (mean luma change over cut_luma: a cut inside the clip)}. None when unreadable."""
    import cv2
    import numpy as np
    ff = ffmpeg or os.environ.get("SHELL_FFMPEG") or "/Users/masaoodi/Documents/Valmera/audit/subscriber-reliability-20260908/bin-arm/ffmpeg"
    w, h = (480, 270) if landscape else (270, 480)
    try:
        pr = subprocess.run([ff, "-v", "error", "-i", path, "-vf", f"fps={fps},scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                            capture_output=True, timeout=120)
    except Exception:  # noqa: BLE001
        return None
    n = len(pr.stdout) // (w * h)
    if n < 1:
        return None
    fr = np.frombuffer(pr.stdout[:n * w * h], np.uint8).reshape(n, h, w)
    if n < 2:
        return dict(p90=0.0, curve=[0.0], global_px=0.0, cuts=[])
    ys, xs = np.mgrid[8:fr.shape[1]:16, 8:fr.shape[2]:16]
    pts = np.stack([xs.ravel(), ys.ravel()], 1).astype(np.float32)
    curve, glob, cuts = [], [], []
    for k in range(n - 1):
        a, b = fr[k], fr[k + 1]
        if float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean()) > cut_luma:
            cuts.append(round((k + 1) / fps, 3))
            curve.append(0.0)
            continue
        flow = cv2.calcOpticalFlowFarneback(a, b, None, 0.5, 3, 15, 3, 5, 1.2, 0)
        d = flow[pts[:, 1].astype(int), pts[:, 0].astype(int)]
        M, _ = cv2.estimateAffinePartial2D(pts, pts + d, method=cv2.RANSAC, ransacReprojThreshold=1.0)
        if M is None:
            res = np.linalg.norm(d, axis=1)
            g = 0.0
        else:
            pred = pts @ M[:, :2].T + M[:, 2] - pts
            res = np.linalg.norm(d - pred, axis=1)
            g = float(np.median(np.linalg.norm(pred, axis=1)))
        curve.append(round(float(np.percentile(res, 90)), 3))
        glob.append(g)
    curve.append(curve[-1] if curve else 0.0)
    live = [v for v in curve if v > 0] or [0.0]
    return dict(p90=round(float(np.median(live)), 3), curve=curve, global_px=round(float(np.median(glob)) if glob else 0.0, 3), cuts=cuts)


# ----------------------------------------------------------------- the pictures, never twice

class Supply:
    """What is left to show: photographs by name, clips by line, each clip's seconds already played."""

    def __init__(self, pics, footage, talk=(), allow=(), fit=None, deny=(), cards=None, only_ok=None, grades=None):
        self.pics = pics
        # path -> {take index: {line: the verdict's grade}} (fit_grades of the pack's fit_verdicts); none: every take 3
        self.grades = grades or {}
        self.footage = footage
        self.talk = set(talk)      # clips of a person speaking on camera: only ever a print in a collage line (never full frame
        self.allow = set(allow)    # under the narrator); allow: those lines
        # path -> {take index: lines that take carries} (fit.fits; a JSON round trip makes the keys strings; an older
        # pack's plain list of lines is every take's)
        self.fit = None if fit is None else {p: ({int(t): {int(x) for x in v} for t, v in row.items()} if isinstance(row, dict) else {None: {int(x) for x in row}})
                                             for p, row in fit.items()}
        self.only_ok = {int(k): set(v) for k, v in (only_ok or {}).items()}     # line -> file names the audit passed there (the last round)
        self.deny = set(deny)      # (file name, line): a shot the audit failed there
        self.cards = cards or {}   # line -> the line's own display items a designed card can carry
        self.cards_used = set()
        self.takes = {}            # take group -> take indices played (clips of one take share a group: reel.take_groups)
        self.group = {c["path"]: c.get("take_group") or c["path"] for ln in footage.values() for c in ln}
        self.shortfall, self.reframed = {}, {}
        self.uses = {}             # photo path -> [frame shown]
        self.played = {}           # clip path -> [(t0, t1)] seconds of the clip already on screen
        # clip path -> (recording key, offset): a clip cut from a recording (c["origin"]: its sha256 and the recording's
        # second the clip starts on) shares that recording's played seconds with every other file cut from it. 20 Nov:
        # one export was supplied as nine files and the same seconds played under four names (30 of 46 shots repeats).
        # A clip without an origin is keyed by its path alone, as before.
        self.origin = {}
        self.origin_played = {}    # recording key -> [(t0, t1)] its seconds on screen, under any file
        self.shown_at = {}         # clip path -> [frame] each time it was cut in
        self.subject = {}
        for ln in footage.values():
            for c in ln:
                self.subject[c["path"]] = c.get("subject")
                self.note_origin(c)

    def note_origin(self, c):
        o = c.get("origin")
        if isinstance(o, dict) and o.get("key"):
            self.origin[c["path"]] = (str(o["key"]), float(o.get("t0") or 0.0))

    def took(self, c):
        """A clip's seconds already on screen, on its own clock: under its own path and, for a clip of a recording
        (origin), the recording's seconds shown under any other file."""
        out = list(self.played.get(c["path"]) or [])
        o = self.origin.get(c["path"])
        if o:
            dur = float(c.get("seconds") or 0.0)
            for a, b in self.origin_played.get(o[0]) or []:
                lo, hi = a - o[1], b - o[1]
                if hi > 0 and (dur <= 0 or lo < dur):
                    out.append((max(lo, 0.0), min(hi, dur) if dur > 0 else hi))
        return sorted(out)

    def fresh_room(self, c, take, min_s=0.3):
        """The longest stretch of a take that no file of its recording has shown, (a, b), or None. A clip without a
        recording origin: the take whole (a played take of it is already spent by its take group)."""
        if c["path"] not in self.origin:
            return tuple(take)
        room = [(a, b) for a, b in _free_in(self.took(c), take) if b - a >= min_s]
        return max(room, key=lambda q: q[1] - q[0]) if room else None

    def photo(self, name, f, last_path=None):
        """An unused photograph of `name`, else one shown once at least REUSE_AFTER_S ago (on another part of it)."""
        lst = self.pics.get(name) or []
        fresh = [r for r in lst if not self.uses.get(r["path"]) and r["path"] != last_path]
        if fresh:
            return fresh[0], 0
        old = [r for r in lst if len(self.uses.get(r["path"]) or []) < MAX_USES and r["path"] != last_path
               and f - max(self.uses[r["path"]]) >= REUSE_AFTER_S * FPS]
        if old:
            return min(old, key=lambda r: max(self.uses[r["path"]])), len(self.uses[old[0]["path"]])
        return None, 0

    def take_photo(self, rec, f):
        self.uses.setdefault(rec["path"], []).append(f)

    def clip_room(self, c, n_s):
        """The part of a clip a shot of n_s seconds may play: never seconds already played. (t0, t1) or None."""
        dur = float(c["seconds"])
        took = self.took(c)
        if not took:
            if n_s >= dur:
                return 0.0, dur
            t0 = max((dur - n_s) / 2, 0.0)
            return t0, t0 + n_s
        free, at = [], 0.0
        for a, b in took:
            if a - at >= 0.4:
                free.append((at, a))
            at = max(at, b)
        if dur - at >= 0.4:
            free.append((at, dur))
        if not free:
            return None
        a, b = max(free, key=lambda q: q[1] - q[0])
        if b - a < 0.4:
            return None
        return (a, min(b, a + n_s))

    def take_clip(self, c, t0, t1, f=None):
        self.played.setdefault(c["path"], []).append((t0, t1))
        o = self.origin.get(c["path"])
        if o:
            self.origin_played.setdefault(o[0], []).append((t0 + o[1], t1 + o[1]))
        if f is not None:
            self.shown_at.setdefault(c["path"], []).append(f)

    def replay(self, f, line, last_path=None, after_s=REUSE_AFTER_S, uses=MAX_USES):
        """The last resort before a hold: a clip already shown, at least after_s ago, shown again (fewer than `uses`)."""
        cands = [c for ln in self.footage.values() for c in ln if self.ok(c, line) and c["path"] != last_path
                 and 0 < len(self.shown_at.get(c["path"]) or []) < uses and f - max(self.shown_at[c["path"]]) >= after_s * FPS]
        return min(cands, key=lambda c: (len(self.shown_at[c["path"]]), max(self.shown_at[c["path"]]))) if cands else None

    def ok(self, c, line):
        if (os.path.basename(str(c.get("path"))), line) in self.deny:
            return False
        return c["path"] not in self.talk or line in self.allow

    def fits(self, path, line, take_i=None):
        """With verdicts: the picture (this take of it, when take_i is given) carries this line, the audit did not fail
        it there, and on a line the last audit round failed, it is one the audit passed."""
        nm = os.path.basename(str(path))
        if (nm, line) in self.deny or (line in self.only_ok and nm not in self.only_ok[line]):
            return False
        if self.fit is None:
            return True
        row = self.fit.get(path) or {}
        if None in row:
            return line in row[None]
        if take_i is None:
            return any(line in v for v in row.values())
        return line in (row.get(int(take_i)) or ())

    def grade(self, path, ti, line):
        row = self.grades.get(path) or {}
        g = (row.get(ti) or row.get(None) or {}).get(line)
        return int(g) if isinstance(g, (int, float)) else 3

    def take_used(self, path, ti):
        return ti in (self.takes.get(self.group.get(path, path)) or set())

    def use_take(self, path, ti):
        self.takes.setdefault(self.group.get(path, path), set()).add(ti)

    def clips(self, line, name=None, fresh_only=True):
        out = []
        for c in self.footage.get(line) or []:
            if name is not None and c.get("subject") != name or not self.ok(c, line):
                continue
            if fresh_only and self.played.get(c["path"]):
                continue
            out.append(c)
        return out

    def spare(self, name, line):
        """Clips of `name` found for any line and not yet played."""
        return [c for ln in self.footage.values() for c in ln if c.get("subject") == name and not self.played.get(c["path"]) and self.ok(c, line)]

    def inner(self, name, n_s, line):
        """Clips of `name` already played that still have unplayed seconds: the clip cut inside itself."""
        out = []
        for ln in self.footage.values():
            for c in ln:
                if c.get("subject") == name and self.played.get(c["path"]) and self.ok(c, line) and self.clip_room(c, n_s):
                    out.append(c)
        return out


def cut_story(script, clock, sp, f_end, stress, aim_s=0.6, lo_s=0.4, hi_s=1.25, slow=0.8):
    """[[f0, f1, kind, name, rec]]: the film's base pictures, a new one about every aim_s seconds, never one twice in a row,
    a photograph never twice within REUSE_AFTER_S. A thing's pictures begin with the clause that says its name; inside a
    thing's share its clips play first, then its photographs, then its other footage; cuts land on the voice's stress."""
    lo, hi, aim = int(round(lo_s * FPS)), int(round(hi_s * FPS)), aim_s * FPS
    out = []
    nseg = len(script["segments"])
    names_all = list(dict.fromkeys([n for s in script["segments"] for n in s.get("pictures") or [] if sp.pics.get(n)]
                                   + [c.get("subject") for ln in sp.footage.values() for c in ln if c.get("subject")]))

    def last_path():
        return out[-1][4]["path"] if out else None

    def next_source(name, pos, n_frames, others):
        """The next picture for `name` at frame pos: (kind, name, rec) or None."""
        n_s = n_frames / FPS
        for c in sp.clips(line_i, name):
            return "clip", name, c
        rec, _ = sp.photo(name, pos, last_path())
        if rec is not None and not sp.uses.get(rec["path"]):
            return "photo", name, rec
        for c in sp.spare(name, line_i):
            return "clip", name, c
        for c in sp.inner(name, n_s, line_i):
            if c["path"] != last_path():
                return "clip", name, c
        for o in others:
            for c in sp.clips(line_i, o) + sp.spare(o, line_i):
                return "clip", o, c
            r2, _ = sp.photo(o, pos, last_path())
            if r2 is not None and not sp.uses.get(r2["path"]):
                return "photo", o, r2
        if rec is not None:
            return "photo", name, rec          # shown once, long ago: another part of it
        for o in others:
            for c in sp.inner(o, n_s, line_i):
                if c["path"] != last_path():
                    return "clip", o, c
        # the supply is spent: a photograph of anything this film shows, shown once long ago (another part of it)
        for o in [name] + list(others):
            r3, _ = sp.photo(o, pos, last_path())
            if r3 is not None:
                return "photo", o, r3
        # a picture held for seconds is worse than one seen again: a clip a second time, then (thin supply) a third
        c = sp.replay(pos, line_i, last_path()) or sp.replay(pos, line_i, last_path(), after_s=6.0, uses=MAX_USES + 1)
        if c is not None:
            return "replay", c.get("subject") or name, c
        return None

    def lay(a, b, name, others):
        pos = a
        while pos < b - 1:
            left = b - pos
            if left < lo + 2 and out:
                out[-1][1] = b
                return
            want_n = max(1, int(round(left / aim)))
            tgt = pos + left / want_n
            src = next_source(name, pos, int(min(max(tgt - pos, lo), hi)), others)
            if src is None:
                if out:
                    out[-1][1] = b         # nothing new to show: the last picture runs on (a clip plays on, never freezes)
                return
            kind, nm, rec = src
            replay = kind == "replay"
            kind = "clip" if replay else kind
            cap = int(float(rec["seconds"]) * FPS / slow) if kind == "clip" else hi
            room = None
            if replay:
                room = (0.0, min(float(rec["seconds"]), hi / FPS))
            elif kind == "clip":
                room = sp.clip_room(rec, min(cap, hi) / FPS)
                if room is None:
                    sp.take_clip(rec, 0.0, float(rec["seconds"]))
                    continue
                cap = min(cap, int((room[1] - room[0]) * FPS / slow))
            w0 = pos + lo
            w1 = min(pos + min(cap, hi), b)
            if w1 <= w0:
                end = min(pos + max(cap, 3), b)
            else:
                cands = [(st - abs(f - tgt) / FPS * 0.8, -f) for f, st in stress if w0 <= f <= w1]
                end = -max(cands)[1] if cands else int(round(min(max(tgt, w0), w1)))
            if b - end < lo:
                end = b if b - pos <= cap + lo else end
            if kind == "clip":
                n_s = (end - pos) / FPS
                t0 = room[0]
                t1 = min(t0 + n_s, float(rec["seconds"]))
                if t1 - t0 < n_s * slow - 1e-3:
                    end = pos + int((t1 - t0) * FPS / slow)
                sp.take_clip(rec, t0, t1, pos)
                rec = dict(rec, src=[round(t0, 3), round(t1, 3)], use=len(sp.shown_at.get(rec["path"]) or []))
            else:
                sp.take_photo(rec, pos)
                k = len(sp.uses[rec["path"]])
                rec = dict(rec, use=k)
            if end <= pos:
                end = pos + 2
            out.append([pos, end, kind, nm, rec])
            pos = end

    for line_i, s in enumerate(script["segments"]):
        a = Clock.f(clock.segs[line_i][0]) if line_i else 0
        b = min(Clock.f(clock.segs[line_i + 1][0]) if line_i + 1 < nseg else f_end, f_end)
        if b - a < 3:
            continue
        clips = sp.clips(line_i)
        names = [n for n in s.get("pictures") or [] if sp.pics.get(n) or any(c.get("subject") == n for c in clips) or sp.spare(n, line_i)]
        names += [c["subject"] for c in clips if c.get("subject") and c["subject"] not in names]
        names = list(dict.fromkeys(names))
        if not names:
            # nothing found for this line's own words: the things the lines around it show, then anything left
            near = [n for k in (line_i - 1, line_i + 1) if 0 <= k < nseg for n in (script["segments"][k].get("pictures") or [])]
            near += [c.get("subject") for k in (line_i - 1, line_i + 1) for c in sp.footage.get(k) or []]
            names = [n for n in dict.fromkeys(near + names_all) if n and (sp.pics.get(n) or sp.spare(n, line_i) or sp.inner(n, 0.5, line_i))][:2]
            names = names or [n for n in dict.fromkeys(near + names_all) if n][:1]      # spent: the last resorts in next_source
        if not names:
            continue
        marks = [a]
        for j, n in enumerate(names[1:], 1):
            keys = {F.norm_word(w) for w in str(n).split() if len(F.norm_word(w)) >= 4}
            said = next((Clock.f(w["t0"]) - 1 for w in clock.seg_words(line_i) if F.norm_word(w["w"]) in keys), None)
            floor = marks[-1] + lo
            ceil = b - lo * (len(names) - j)
            even = a + (b - a) * j / len(names)
            at = min(max(said if said is not None else even, floor), ceil)
            marks.append(int(max(at, marks[-1] + 2)))
        marks.append(b)
        prev = [n for n in (script["segments"][line_i - 1].get("pictures") or [])] if line_i else []
        nxt = [n for n in (script["segments"][line_i + 1].get("pictures") or [])] if line_i + 1 < nseg else []
        for j, n in enumerate(names):
            if marks[j + 1] - marks[j] >= 3:
                others = [o for o in names if o != n] + [o for o in prev + nxt if o not in names] + [o for o in names_all if o not in names]
                lay(marks[j], marks[j + 1], n, others)
    out.sort(key=lambda r: r[0])
    for j in range(len(out) - 1):
        out[j][1] = out[j + 1][0]
    if out:
        out[0][0] = 0
        out[-1][1] = f_end
    return [r for r in out if r[1] - r[0] >= 2]


# ----------------------------------------------------------------- the cut when every picture has a verdict for its line

# The judge's shot lengths (TEARDOWN.json, 1512 shots of the 28 reels): quantiles 5..95 of a shot's seconds
SHOT_Q = ((0.05, 0.08), (0.10, 0.10), (0.20, 0.20), (0.30, 0.32), (0.40, 0.40), (0.50, 0.50), (0.60, 0.60), (0.70, 0.72),
          (0.80, 0.958), (0.90, 1.267), (0.95, 1.68))
MOTION_FLOOR = 1.0          # px a frame of content motion at 270x480 (the rater's residual): under it a clip reads as a still
BURST_F = (2, 5)            # a list burst: pictures of 2-5 frames
BURSTS_MAX = 2              # list bursts a film, on lines the writer marks as a list (writer.annotate's "list")
SHOT_MAX_S = 1.9            # no shot is 2.0 s or more
GLIMPSE_F = 3              # a planned shot this short is a glimpse of the INCOMING take (its first 1-2 frames, a flash, then it plays on)
CUTIN_SHARE = 0.15         # same-take cut-ins (a tighter framing of the take just played, time running on): at most this share of a line's cuts
CUTIN_K = 0.80             # a cut-in's crop: this share of the cover framing (a 1.25x punch)
DESIGNED_MIN_S = 0.5       # a designed card holds its planned length, at least this; a figure card at least FIGURE_HOLD_S
FIGURE_HOLD_S = 1.6        # a figure holds at least this long: the card's hold AND wf3's type check read this one number
FIGURE_CARD_S = FIGURE_HOLD_S
SNAP_Q = 0.6               # stresses above this quantile pull a cut onto them (every word would quantise the shots short)
GLIMPSE_Q = 0.85           # cuts on the voice's stresses above this quantile get a 1-2 frame glimpse (about 8% of cuts)
FILL_SHARE = 0.08           # designed cards plus reframes: at most this share of the voice (the overflow is logged)


class Takes:
    """A clip's takes: the stretches between the cuts measured inside it (clip["cuts"], seconds). A take is one picture;
    played once, it is spent (a second cut inside the same take is a repeat)."""

    @staticmethod
    def of(c):
        dur = float(c.get("seconds") or 0)
        cuts = sorted(t for t in (c.get("cuts") or []) if 0.15 < float(t) < dur - 0.15)
        edges = [0.0] + [float(t) for t in cuts] + [dur]
        return [(edges[j], edges[j + 1]) for j in range(len(edges) - 1) if edges[j + 1] - edges[j] >= 0.12]

    @staticmethod
    def best(c, take, n_s):
        """(t0, t1) inside a take: the most moving n_s seconds by the clip's measured motion curve (15 a second)."""
        a, b = take
        n_s = min(n_s, b - a)
        curve = ((c.get("motion") or {}).get("curve")) or []
        if not curve or b - a <= n_s + 1e-3:
            t0 = a + max((b - a - n_s) / 2, 0.0)
            return t0, t0 + n_s
        step = 1 / 15.0
        best, at = -1.0, a
        t = a
        while t + n_s <= b + 1e-6:
            i0, i1 = int(t / step), max(int((t + n_s) / step), int(t / step) + 1)
            seg = curve[i0:i1] or [0.0]
            m = sum(seg) / len(seg)
            if m > best:
                best, at = m, t
            t += step
        return at, at + n_s


def span_motion(c, t0, t1):
    """The content motion of a clip's played span: the median of its measured curve (15 a second) over [t0, t1], the
    curve's zeros (cuts) left out; the clip's p90 when no curve was measured."""
    curve = ((c.get("motion") or {}).get("curve")) or []
    if not curve:
        return float((c.get("motion") or {}).get("p90") or 0.0)
    i0, i1 = int(float(t0) * 15), max(int(float(t1) * 15), int(float(t0) * 15) + 1)
    seg = sorted(v for v in curve[i0:i1] if v > 0)
    return float(seg[len(seg) // 2]) if seg else 0.0


def cut_landings(c):
    """A clip's own measured inner cuts (clip_motion's c["cuts"], seconds) as landings on its asset, beside any landings
    it already names (a recorded export's EDL pictures and titles): the next take arriving inside a played window is a
    cut on screen (score.sound.landing_events), `moving` when that take's first half second moves by content
    (span_motion >= MOTION_FLOOR, the podcast's verified-motion bar), so the sound design sounds the footage's own
    landings, not only the film's cuts between files (round1 sound-events-missing). Signal only."""
    dur = float(c.get("seconds") or 0.0)
    have = [dict(x) for x in c.get("landings") or []]
    cuts = sorted(float(t) for t in (c.get("cuts") or []) if 0.15 < float(t) < dur - 0.15)
    out = list(have)
    for t in cuts:
        if any(abs(float(x["t"]) - t) < 0.1 for x in have):
            continue                                       # the export's own picture landing is that cut
        row = dict(t=round(t, 3), kind="cut")
        if span_motion(c, t, min(t + 0.5, dur)) >= MOTION_FLOOR:
            row["moving"] = True
        out.append(row)
    return sorted(out, key=lambda x: (float(x["t"]), str(x.get("kind"))))


def with_landings(c):
    """The clip as its asset is registered: its landings, its measured inner cuts among them."""
    lands = cut_landings(c)
    return dict(c, landings=lands) if lands else c


def take_motion(c, take):
    """How much a take moves where it moves most: the motion of its most moving window (Takes.best) of half a second."""
    a, b = take
    t0, t1 = Takes.best(c, (a, b), min(0.5, max(b - a, 0.05)))
    return span_motion(c, t0, t1)


def moving(c):
    """A shot moves by content: its played span (rec["src"]) when it has one, else the clip's own measure."""
    if c.get("src") and ((c.get("motion") or {}).get("curve")):
        return span_motion(c, c["src"][0], c["src"][1]) >= MOTION_FLOOR
    return float((c.get("motion") or {}).get("p90") or 0.0) >= MOTION_FLOOR


def take_chroma(c, ti):
    v = (c.get("take_chroma") or [])
    return v[ti] if isinstance(ti, int) and 0 <= ti < len(v) else None


def line_bounds(script, clock, f_end):
    nseg = len(script["segments"])
    return [(Clock.f(clock.segs[i][0]) if i else 0, min(Clock.f(clock.segs[i + 1][0]) if i + 1 < nseg else f_end, f_end)) for i in range(nseg)]


def phrase_slots(script, clock, f_end):
    slots = []
    for line, (start, end) in enumerate(line_bounds(script, clock, f_end)):
        seg = script["segments"][line]
        words = clock.seg_words(line) if hasattr(clock, "seg_words") else []
        anchors = {b.get("word_i", 0): b for b in reversed(seg.get("see") or [{}])}
        starts = [(i, start if i == min(anchors) else Clock.f(words[i]["t0"]), brief)
                  for i, brief in sorted(anchors.items()) if i == min(anchors) or 0 <= i < len(words)]
        for (wi, lo, brief), hi in zip(starts, [x[1] for x in starts[1:]] + [end]):
            if lo < hi:
                slots.append((line, wi, lo, hi, brief))
    return slots


def slot_edges(start, end, capacities):
    """Share held time among the pictures. A short moving source plays at native speed first."""
    total = end-start
    lengths = [0] * len(capacities)
    remaining = total
    pending = list(range(len(capacities)))
    while pending:
        limited = [i for i in pending if capacities[i]*len(pending)<=remaining]
        if not limited:
            break
        for i in limited:
            lengths[i] = capacities[i]
            remaining -= lengths[i]
            pending.remove(i)
    # With only short takes left, the renderer stretches their source intervals continuously.
    holders = pending or list(range(len(capacities)))
    for j,i in enumerate(holders):
        lengths[i] += remaining*(j+1)//len(holders) - remaining*j//len(holders)
    edges = [start]
    for length in lengths:
        edges.append(edges[-1]+length)
    return edges


def cut_fit(script, clock, sp, f_end, stress, seed=1114, device_lines=(), prefer_new=False, proof_fill=()):
    """Assign distinct fitting pictures to their spoken phrases before choosing their durations."""
    slots = phrase_slots(script, clock, f_end)
    catalogue = {}
    for line, clips in sp.footage.items():
        for c in clips:
            for ti, bounds in enumerate(Takes.of(c)):
                catalogue[c["path"], ti] = ("clip", c.get("subject"), c, bounds)
    for name, photos in sp.pics.items():
        for photo in photos:
            catalogue[photo["path"], 0] = ("photo", name, photo, (0,0))
    recording_candidates = {}
    for rec in proof_fill or []:
        if not rec.get("ranked") or not os.path.isfile(rec.get("path") or ""):
            continue
        sp.note_origin(rec)
        for line,ranked in rec["ranked"].items():
            for place,(a,b,shot) in enumerate(ranked):
                if b<=a or any(a<y and x<b for x,y in rec.get("busy") or []):
                    continue
                unit = rec["path"],shot
                if unit not in catalogue:
                    catalogue[unit] = ("clip","THE EXPORT",rec,(a,b))
                recording_candidates.setdefault(int(line),{})[unit] = place
    ranks, assigned = {}, {}
    # A picture whose verdict fits the whole line but was not tied to this exact phrase: the phrase's second
    # source when no picture names the phrase itself (2 Dec, Walkman: 48 of 62 phrases had no phrase-level picture
    # while their lines held fitting ones, and the film printed search labels on 80 of 89 seconds).
    # A shot the plan audit failed on this line ("file@line", sp.deny) gives way to every other picture, but a phrase
    # with nothing else keeps it rather than a text card (3 Dec, Walkman: the audit failed 44 of 53 shots the supply
    # had passed, and each dropped shot became a card: 80 of 89 seconds).
    line_ranks, doubted_ranks = {}, {}
    for index, (line, wi, lo, hi, brief) in enumerate(slots):
        ranks[index], assigned[index] = [], []
        line_ranks[index], doubted_ranks[index] = [], []
        for (path, ti), (kind, name, rec, bounds) in catalogue.items():
            recording = recording_candidates.get(line,{}).get((path,ti))
            if recording is not None and sp.ok(rec,line) and not sp.take_used(path,ti):
                if len(script["segments"][line].get("see") or [])<=1 or brief.get("thing")=="THE EXPORT":
                    ranks[index].append((2,1/(recording+1),path,ti))
                continue
            doubted = (os.path.basename(str(path)), line) in sp.deny
            if doubted:
                sp.deny.discard((os.path.basename(str(path)), line))
            try:
                admitted = sp.fits(path, line, ti) and sp.ok(rec, line) and not sp.take_used(path, ti)
            finally:
                if doubted:
                    sp.deny.add((os.path.basename(str(path)), line))
            if not admitted:
                continue
            by_take = getattr(sp, "verdicts", {}).get(path, {})
            rows = by_take.get(ti, by_take.get(str(ti), {}))
            line_fit = rows.get(line, rows.get(str(line), {}))
            vs = line_fit.get("phrases")
            if vs is not None:
                v = vs.get(wi, vs.get(str(wi), {}))
                if not fit.carries(v):
                    if fit.carries(line_fit):
                        (doubted_ranks if doubted else line_ranks)[index].append((line_fit.get("grade", sp.grade(path, ti, line)) - 1,
                                                  take_motion(rec, bounds) if kind == "clip" else 0., path, ti))
                    continue
            else:
                if len({b.get("word_i",0) for b in script["segments"][line].get("see",[])}) > 1 and name not in (brief.get("thing"), brief.get("entity")):
                    if fit.carries(line_fit):
                        (doubted_ranks if doubted else line_ranks)[index].append((line_fit.get("grade", sp.grade(path, ti, line)) - 1,
                                                  take_motion(rec, bounds) if kind == "clip" else 0., path, ti))
                    continue
                v = line_fit
            grade = v.get("grade", sp.grade(path, ti, line))
            identity = getattr(sp,"identities",{}).get(fit.take_key(path,bounds), {})
            if identity.get("overlays") and not identity.get("clean_crop"):
                grade -= 1
            (doubted_ranks if doubted else ranks)[index].append((grade, take_motion(rec,bounds) if kind == "clip" else 0., path, ti))
        ranks[index].sort(reverse=True)

    owned, intervals, reserved_room = {}, {}, {}
    order = sorted(ranks, key=lambda i: (len(ranks[i]), i))
    owned_line, shown = {}, {}
    def least_shown(rows):
        """A reuse pass offers the photographs seen least first (round 5: one portrait was offered 20 times)."""
        return sorted(rows, key=lambda r: (shown.get((sp.group.get(r[2], r[2]), r[3]), 0), -r[0]))
    def reserve(index, rows=None, same_line_photo=False, any_photo=False, fresh=False):
        line, wi, lo, hi, brief = slots[index]
        if brief.get("kind") == "card" and script["segments"][line].get("job") in ("time_jump","reveal"):
            return False
        for grade, motion, path, ti in (ranks[index] if rows is None else rows):
            key = sp.group.get(path,path), ti
            if any(sp.group.get(p,p) == key[0] and t == ti for _,p,t in assigned[index]):
                continue
            if fresh and key in owned:      # "not yet on screen": no second window of a take already placed
                continue
            reuse = catalogue[path,ti][0] == "photo" and (any_photo or (same_line_photo and owned_line.get(key) == line)) \
                and shown.get(key, 0) < PHOTO_SHOWN_MAX
            if key in owned and (owned[key] != path or catalogue[path,ti][0] == "photo") and not reuse:
                continue
            if assigned[index] and grade < assigned[index][0][0]:
                break
            kind,name,rec,bounds = catalogue[path,ti]
            if kind == "clip":
                room = sp.fresh_room(rec,bounds)
                if not room:
                    continue
                origin,offset = sp.origin.get(path,(path,0))
                free = _free_in(intervals.get(origin,[]),(room[0]+offset,room[1]+offset))
                free = [r for r in free if r[1]-r[0]>=min(.30,room[1]-room[0])]
                if not free:
                    continue
                a,b = max(free,key=lambda r:r[1]-r[0])
                length = min((hi-lo)/FPS, b-a)
                start,end = Takes.best(rec, (a-offset,b-offset), length)
                intervals.setdefault(origin,[]).append((start+offset,end+offset))
                reserved_room[index,path,ti] = (start,end)
            owned[key] = path
            owned_line[key] = line
            shown[key] = shown.get(key, 0) + 1
            assigned[index].append((grade,path,ti))
            return True
        return False

    def threads(value):
        return value if isinstance(value,list) else [value] if isinstance(value,str) else []

    def has_plant(index):
        line, _, _, _, brief = slots[index]
        if brief.get("kind") != "callback":
            return False
        pays = set(threads(script["segments"][line].get("pays")))
        return any(assigned[j] and pays.intersection(threads(script["segments"][slots[j][0]].get("plant")))
                   for j in range(index))

    for index in order:
        if slots[index][4].get("kind") != "callback":
            reserve(index)
    for index in order:
        if slots[index][4].get("kind") == "callback" and not has_plant(index):
            reserve(index)
    for index in order:
        line, wi, lo, hi, brief = slots[index]
        # A list's named item and a portrait each occupy their whole spoken slot.
        if has_plant(index) or script["segments"][line].get("job") == "list" or brief.get("portrait_of") or any(
                x.get("role") == "name" and x.get("word_i") == wi for x in script["segments"][line].get("show") or [] if isinstance(x,dict)):
            continue
        while len(assigned[index]) < hi-lo and reserve(index):
            pass
    # Phrases still without a picture, before any card (round 5, 9 Dec: the Walkman still printed 45% of its programme
    # as narration cards): a picture not yet on screen that fits the whole line; a shot the plan audit doubted; a
    # picture not yet on screen that fits a neighbouring line (the nearest scene: one line away, then two); a second
    # framing of a photograph already on this line; a neighbour's photograph seen before.
    nseg = len(script["segments"])
    def neighbour_ranks(index):
        line = slots[index][0]
        rows = []
        for (path, ti), (kind, name, rec, bounds) in catalogue.items():
            if kind not in ("clip", "photo") or sp.take_used(path, ti):
                continue
            for d in (1, 2):
                near = [n for n in (line - d, line + d) if 0 <= n < nseg and sp.fits(path, n, ti) and sp.ok(rec, n)]
                verdicts = fit._rows(getattr(sp, "verdicts", {}).get(path, {})).get(ti, {})
                fitting = [n for n in near if fit.carries(verdicts.get(n, verdicts.get(str(n), {}))) or not verdicts]
                if fitting:
                    v = verdicts.get(fitting[0], verdicts.get(str(fitting[0]), {}))
                    rows.append((v.get("grade", sp.grade(path, ti, fitting[0])) - 1 - d,
                                 take_motion(rec, bounds) if kind == "clip" else 0., path, ti))
                    break
        return sorted(rows, reverse=True)
    def empty(index):
        return not assigned[index] and not has_plant(index)
    for index in order:
        if empty(index) and line_ranks[index]:
            reserve(index, sorted(line_ranks[index], reverse=True), fresh=True)
    for index in order:
        if empty(index) and doubted_ranks[index]:
            reserve(index, sorted(doubted_ranks[index], reverse=True), fresh=True)
    near_of = {}
    for index in order:
        if empty(index):
            near_of[index] = neighbour_ranks(index)
            reserve(index, near_of[index], fresh=True)
    for index in order:
        if empty(index) and line_ranks[index]:
            reserve(index, least_shown(line_ranks[index]), same_line_photo=True)
    for index in order:
        if empty(index) and near_of.get(index):
            reserve(index, least_shown(near_of[index]), any_photo=True)
    for index in order:
        # a doubted shot already on screen may still give a phrase an unseen window of its take before a card
        if empty(index) and doubted_ranks[index]:
            reserve(index, sorted(doubted_ranks[index], reverse=True))
    def run_on_taken(rec, need_s):
        """True when running this clip on would replay seconds another phrase already holds (round-5 review: a hold
        ran a take on to [0, 4] while the next phrase played [2, 4] of it)."""
        origin, offset = sp.origin.get(rec["path"], (rec["path"], 0))
        a, b = float(rec["src"][1]) + offset + 0.02, float(rec["src"][0]) + need_s + offset
        return any(x < b and a < y for x, y in intervals.get(origin, []))
    out, plants = [], {}
    sp.shortfall, sp.fill_by_line, sp.fill_over = {}, {}, {}
    sp.plan = dict(phrases=[])
    for index,(line,wi,lo,hi,brief) in enumerate(slots):
        seg = script["segments"][line]
        selected = assigned[index]
        pays = next((key for key in threads(seg.get("pays")) if key in plants),None)
        callback = brief.get("kind") == "callback" and pays is not None
        if callback:
            planted, treatment = plants[pays]
            selected = [planted]
        card = brief.get("kind") == "card" and seg.get("job") in ("time_jump","reveal")
        if not selected and not card and out and out[-1][2]=="photo" and out[-1][1]==lo:
            previous = out[-1][4]
            held = next((row for row in ranks[index] if row[2]==previous["path"]),None)
            if previous.get("pick_line")==line and held and seg.get("job")!="list":
                # An uninterrupted photograph that depicts both clauses stays in place.
                # Preserve both word spans for the measurement and the Director.
                out[-1][1] = hi
                previous.setdefault("phrase_spans",[
                    dict(word_i=previous.get("word_i",0),f=[out[-1][0],lo])]).append(dict(word_i=wi,f=[lo,hi]))
                sp.plan["phrases"].append(dict(line=line,word_i=wi,f=[lo,hi],pictures=1,held=previous["path"],brief=brief))
                continue
        if not selected and not card:
            # An already introduced photograph may establish a second clause if its
            # independent phrase reading supports that use.
            photo = next(((grade,path,ti) for grade,_,path,ti in ranks[index]
                          if catalogue[path,ti][0] == "photo"), None)
            if photo:
                selected = [photo]
        if not selected and not card and out and out[-1][1] == lo and out[-1][2] in ("photo", "clip") \
                and hi - lo <= HOLD_GAP_S * FPS and hi - out[-1][0] <= HOLD_MAX_S * FPS and seg.get("job") != "list" \
                and (out[-1][2] == "photo" or (clip_runs_on(out[-1][4], (hi - out[-1][0]) / FPS)
                                                and not run_on_taken(out[-1][4], (hi - out[-1][0]) / FPS))):
            # Nothing at all for this phrase: the picture on screen holds a little longer (its move or its footage runs
            # on at its own speed into the take's free seconds) rather than the sentence being printed on a card
            # (round 5, 9 Dec).
            previous = out[-1][4]
            if out[-1][2] == "clip":
                s0, s1 = (float(v) for v in previous["src"])
                previous["src"] = [s0, round(s0 + (hi - out[-1][0]) / FPS, 3)]
                sp.take_clip(previous, s1, previous["src"][1], lo)       # the run-on seconds are played: never again
            out[-1][1] = hi
            previous.setdefault("phrase_spans",[
                dict(word_i=previous.get("word_i",0),f=[out[-1][0],lo])]).append(dict(word_i=wi,f=[lo,hi]))
            sp.shortfall[line] = sp.shortfall.get(line,0) + hi-lo
            sp.plan["phrases"].append(dict(line=line,word_i=wi,f=[lo,hi],pictures=0,held=previous["path"],brief=brief))
            continue
        if card or not selected:
            # Record exhausted research on the actual words so score_search can acquire the missing slot.
            next_word = slots[index+1][1] if index+1<len(slots) and slots[index+1][0]==line else None
            words_here = " ".join(seg["say"].split()[wi:next_word])
            # The viewer reads what is said, never a brief's search label (2 Dec: "PASSENGER AIRCRAFT CABIN",
            # "SONY TC-D5" printed where those pictures were missing).
            text = str(seg.get("fallback_text") or brief.get("display_word") or words_here)
            if not card:
                sp.shortfall[line] = sp.shortfall.get(line,0) + hi-lo
            out.append([lo,hi,"designed",None,dict(path=f"spoken:{line}:{wi}",text=text,role="key",
                       tier="card" if card else "missing",fallback=not card,pick_line=line,word_i=wi,
                       transcribes_voice=text.casefold().split() == words_here.casefold().split())])
        else:
            capacity = []
            for _,path,ti in selected:
                kind,_,_,bounds = catalogue[path,ti]
                start,end = reserved_room.get((index,path,ti),bounds)
                capacity.append(max(1,round((end-start)*FPS)) if kind=="clip" else hi-lo)
            edges = slot_edges(lo,hi,capacity)
            for j,(grade,path,ti) in enumerate(selected):
                a,b = edges[j:j+2]
                if a >= b:
                    continue
                kind,name,original,bounds = catalogue[path,ti]
                identity = getattr(sp,"identities",{}).get(fit.take_key(path,bounds),{})
                by_line = fit._rows(getattr(sp,"verdicts",{}).get(path,{})).get(ti,{})
                v = by_line.get(line,{})
                phrase = (v.get("phrases") or {}).get(str(wi),(v.get("phrases") or {}).get(wi,v))
                if phrase.get("meaning_box"):
                    identity = dict(identity,meaning_box=phrase["meaning_box"])
                rec = dict(original, passages=phrase.get("passages") or [], pick_line=line, word_i=wi, grade=grade, identity=identity, use=2 if callback else 1,
                           keep_full_frame=brief.get("keep_full_frame"), tier="callback" if callback else kind)
                if callback:
                    rec.update(treatment)
                if kind == "clip":
                    room = treatment["src"] if callback else reserved_room.get((index,path,ti),bounds)
                    interval = (room[0], min(room[1],room[0]+(b-a)/FPS)) if callback else Takes.best(rec,room,(b-a)/FPS)
                    rec.update(src=list(interval),take_i=ti,take=list(bounds))
                    sp.take_clip(rec,*rec["src"],a)
                    sp.use_take(path,ti)
                else:
                    sp.take_photo(rec,a)
                out.append([a,b,kind,name,rec])
                for plant in threads(seg.get("plant")):
                    treatment = {k:rec[k] for k in ("identity","keep_full_frame","src") if k in rec}
                    plants.setdefault(plant, ((grade,path,ti),treatment))
        sp.plan["phrases"].append(dict(line=line,word_i=wi,f=[lo,hi],pictures=len(selected),brief=brief))
    return out


def clip_runs_on(rec, need_s):
    """True when a placed clip's take has the seconds to run on for need_s at its own speed (round 5 review: a held
    1.5 s slice stretched over 5 s plays at 0.3x)."""
    src = rec.get("src")
    if not src:
        return False
    end = float((rec.get("take") or [None, src[1]])[1])
    if rec.get("seconds"):
        end = min(end, float(rec["seconds"]))
    return float(src[0]) + need_s <= end + 0.05


def fit_grades(verdicts):
    """{path: {take index: {line: grade}}} of the usable verdicts in a fit.verdicts table (a JSON round trip makes the
    keys strings): the grade cut_fit ranks takes by."""
    out = {}
    for p, rows in (verdicts or {}).items():
        for ti, lv in (rows or {}).items() if isinstance(rows, dict) else []:
            if not isinstance(lv, dict):
                continue
            for ln, v in lv.items():
                if isinstance(v, dict) and v.get("fits_line") is not False:
                    try:
                        out.setdefault(p, {}).setdefault(int(ti), {})[int(ln)] = int(v.get("grade") or 0)
                    except (TypeError, ValueError):
                        continue
    return out


def _free_in(took, take):
    """The stretches of a take not yet played: [(a, b)] inside take given the played spans `took`."""
    a0, b0 = take
    at, free = a0, []
    for a, b in sorted(took):
        if b <= a0 or a >= b0:
            continue
        if a > at:
            free.append((at, min(a, b0)))
        at = max(at, b)
    if b0 > at:
        free.append((at, b0))
    return free


# ----------------------------------------------------------------- finishes by section

def overlays(work):
    """Two full-frame RGBA layers drawn once per run: a film gate (black edges, soft corners, faint scratches) and
    television scanlines (a dark line every fourth row, darker edges)."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    os.makedirs(work, exist_ok=True)
    gate, crt = os.path.join(work, "finish_gate.png"), os.path.join(work, "finish_crt.png")
    if not os.path.exists(gate):
        a = Image.new("L", (W, H), 255)
        d = ImageDraw.Draw(a)
        d.rounded_rectangle([int(0.035 * W), int(0.022 * H), int(0.965 * W), int(0.978 * H)], radius=int(0.05 * W), fill=0)
        a = a.filter(ImageFilter.GaussianBlur(9))
        al = np.asarray(a, np.float32)
        rng = np.random.default_rng(3)
        rgb = np.zeros((H, W, 3), np.uint8)
        for x in rng.integers(int(0.1 * W), int(0.9 * W), 3):             # scratches: thin, faint, light
            al[:, x:x + 2] = np.maximum(al[:, x:x + 2], 26)
            rgb[:, x:x + 2] = 230
        Image.fromarray(np.dstack([rgb, al.clip(0, 255).astype(np.uint8)]), "RGBA").save(gate)
    if not os.path.exists(crt):
        al = np.zeros((H, W), np.float32)
        al[::4, :] = 64
        al[1::4, :] = 28
        yy, xx = np.mgrid[0:H, 0:W]
        r = np.sqrt(((xx - W / 2) / (W / 2)) ** 2 + ((yy - H / 2) / (H / 2)) ** 2)
        al = np.maximum(al, np.clip((r - 0.78) * 260, 0, 150))
        Image.fromarray(np.dstack([np.zeros((H, W, 3), np.uint8), al.clip(0, 255).astype(np.uint8)]), "RGBA").save(crt)
    return gate, crt


FINISH_OF = {"bw": "mono", "gate": "gate", "crt": "crt", "none": None, None: None}
DESIGNED_SCALE = 0.09
CAP_FLOOR_PX = 108         # a figure's (or a split item's large part's) cap height: the judge's 0.1 ruler at 1080 px
CAPTION_LAG_S = 0.15       # captions ink this long after the voice (the judge: 0.11-0.20 s)
MOVES_PER_10S = 4.3        # punches, eased moves and whips a rolling 10 s (the judge's camera moves; scene.pace's budget)
WHITE_PER_10S = 0.8        # white frames a 10 s (the judge: 0.5-1.2), placed by stress rank, independent of bursts      # a designed card's type grows 9% over its shot (driven, eased out)


def plate_colours(accent):
    """Two plate colours from the palette's accent: its hue, saturation 0.75 and more, value 0.45-0.32, brightened in
    saturation until the plate's colourfulness (Hasler-Suesstrunk, flat field) reads 20 or more."""
    import colorsys
    h_ = accent.lstrip("#")
    r, g, b = (int(h_[k:k + 2], 16) / 255.0 for k in (0, 2, 4))
    hh, ss, vv = colorsys.rgb_to_hsv(r, g, b)
    out = []
    for v in (0.48, 0.34):
        for sat in (max(ss, 0.75), 0.9, 1.0):
            rr, gg, bb = (int(round(q * 255)) for q in colorsys.hsv_to_rgb(hh, sat, v))
            rg, yb = rr - gg, 0.5 * (rr + gg) - bb
            if 0.3 * math.hypot(rg, yb) >= 20 or sat == 1.0:
                break
        out.append(f"#{rr:02X}{gg:02X}{bb:02X}")
    return out[0], out[1]


CARD_PX_MIN = 64            # a designed card's type is never smaller
CARD_ONE_LINE_PX = 96       # a card's words stay on one line when they fit it at this size or more; else balanced lines


def card_lines(text, px_of, px_min=CARD_PX_MIN, one_line_px=CARD_ONE_LINE_PX, max_lines=4):
    """(lines, px): a designed card's words laid out by measured width. px_of(s) is the largest size at which s fits the
    card's width (film.R.fit_px). One line when it reads at one_line_px or more; else the fewest lines (2..max_lines)
    that read at one_line_px, split where the widest line allows the largest size (balanced), or failing that the split
    with the largest size: a long name is set large on balanced lines and never leaves one word stranded below the rest
    (19 Nov: MACWORLD CONFERENCE & / EXPO at the 64 px floor)."""
    import itertools
    toks = str(text or "").split()
    one = float(px_of(" ".join(toks)))
    if not toks or one >= one_line_px:
        return ([" ".join(toks)] if toks else []), one
    # The balanced headline layout has a preferred line count. A full spoken
    # sentence can need more rows at the reading size than a headline does.
    rows = []
    current = ""
    for token in toks:
        candidate = (current + " " + token).strip()
        if current and px_of(candidate) < px_min:
            rows.append(current)
            current = ""
        current = (current + " " + token).strip()
    rows.append(current)
    if len(rows) > max_lines or any(px_of(row) < px_min for row in rows):
        return rows, min(float(px_of(row)) for row in rows)
    best = ([" ".join(toks)], one)
    for k in range(2, min(max_lines, len(toks)) + 1):
        best_k = None
        for cuts in itertools.combinations(range(1, len(toks)), k - 1):
            edges = (0,) + cuts + (len(toks),)
            lines = [" ".join(toks[a:b]) for a, b in zip(edges, edges[1:])]
            px = min(float(px_of(q)) for q in lines)
            if best_k is None or px > best_k[1] + 1e-6:
                best_k = (lines, px)
        if best_k[1] > best[1] + 1e-6:
            best = best_k
        if best[1] >= one_line_px:
            break
    return best[0], max(px_min, best[1])


def timed_card_rows(lines, capacity, start, end, spoken):
    """Place overflow rows on successive pages at their recorded first words."""
    page_count = max(1, math.ceil(len(lines) / capacity))
    row_count = max(1, math.ceil(len(lines) / page_count))
    word_count = sum(len(line.split()) for line in lines)
    pages, edges, index = [], [start], 0
    for first in range(0, len(lines), row_count):
        page = lines[first:first + row_count]
        if first:
            at = (Clock.f(spoken[index]["t0"]) if index < len(spoken)
                  else start + round((end - start) * index / word_count))
            edges.append(min(end, max(edges[-1], at)))
        pages.append(page)
        index += sum(len(line.split()) for line in page)
    edges.append(end)
    return [(a, b, page) for a, b, page in zip(edges, edges[1:], pages) if a < b]


def _verdict_rows(row):
    """Every verdict of a verdict-table row: {take: {line: verdict}} (fit.verdicts) or an older {line: verdict}."""
    for v in (row or {}).values():
        if isinstance(v, dict) and v and all(isinstance(q, dict) for q in v.values()):
            yield from v.values()
        elif isinstance(v, dict):
            yield v


def _shot_chroma(r):
    rec = r[4]
    return take_chroma(rec, rec.get("take_i")) if r[2] == "clip" else rec.get("chroma") if r[2] == "photo" else None


def intrinsic_grey(timeline, fin, f_voice_end):
    """The share of the voice whose pictures are black and white by nature (colourfulness under 8) on lines without a
    device: they count against the black-and-white budget (finish_budget's top)."""
    nseg = len(fin)
    grey = 0
    for r in timeline:
        ln = r[4].get("pick_line")
        c = _shot_chroma(r)
        if c is not None and c < 8 and isinstance(ln, int) and ln < nseg and not fin[ln]:
            grey += r[1] - r[0]
    return round(grey / max(f_voice_end, 1), 3)


def grey_lines(timeline, seg_at, nseg):
    """Lines whose pictures are mostly grey by nature: a device there costs no colour (it takes its device first)."""
    tot, grey = [0] * nseg, [0] * nseg
    for r in timeline:
        ln = r[4].get("pick_line", seg_at(r[0]))
        if not isinstance(ln, int) or ln >= nseg:
            continue
        tot[ln] += r[1] - r[0]
        c = _shot_chroma(r)
        if c is not None and c < 8:
            grey[ln] += r[1] - r[0]
    return {i for i in range(nseg) if tot[i] and grey[i] / tot[i] > 0.5}


def _ink_light(c):
    """A light caption ink (white or near it): its tone over 0.5; an ink whose tone cannot be read counts as white,
    and pure black (tone 0.0) is dark."""
    t = _hex_tone(c)
    return True if t is None else t > 0.5


def _hex_tone(c):
    h_ = str(c).lstrip("#")
    try:
        r, g, b = (int(h_[k:k + 2], 16) / 255.0 for k in (0, 2, 4))
    except ValueError:
        return None
    return 0.299 * r + 0.587 * g + 0.114 * b


_TONES = {}


def picture_tone(path):
    """The tone (Y', 0-1, BT.601 like ffmpeg's grey) of a still where a caption sits: the median of its band 55-80% down
    and the middle 60% across. None when it cannot be read (a video file, a missing path)."""
    if not path:
        return None
    if path in _TONES:
        return _TONES[path]
    out = None
    try:
        import numpy as np
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("L")
            im = im.resize((64, max(int(64 * im.height / max(im.width, 1)), 4)))
            a = np.asarray(im, np.float32) / 255.0
        h, w = a.shape
        band = a[int(0.55 * h):max(int(0.80 * h), int(0.55 * h) + 1), int(0.2 * w):max(int(0.8 * w), int(0.2 * w) + 1)]
        out = float(np.median(band)) if band.size else None
    except Exception:  # noqa: BLE001 - an unreadable picture keeps the full pool
        out = None
    _TONES[path] = out
    return out


# Caption-contrast geometry for the measured ink bounds on the underlying picture.
POOL_EDGE_Q = 0.4
POOL_PAD_X = 0.06
POOL_TONE = (0.45, 0.65)


def pool_need(tone):
    """How much of the pool a caption needs over a picture of this tone: 0 on a dark or mid plate, 1 on a bright one,
    1 when the tone is unknown."""
    if tone is None:
        return 1.0
    lo, hi = POOL_TONE
    return min(max((float(tone) - lo) / (hi - lo), 0.0), 1.0)


def caption_pool(plan, end_frame, y, amount=0.70, holes=(), tone_at=None):
    """Caption contrast where it is needed, the pool laid with the captions: for each caption line (white ink, role cap),
    one pool per inked word, its rect the box of the words inked so far (the line's words ink in place from its left),
    its strength `amount` x pool_need(the tone of the picture under it, tone_at(frame) -> Y' or None). No word inked, no
    pool; a dark or mid plate, no pool. `holes`: white frames the pool leaves whole."""
    caps = [it for it in plan.items if it.get("k") == "word" and it.get("role") == "cap" and _ink_light(it.get("ink", "#FFFFFF"))]
    lines = {}
    for it in caps:
        yy = it["y"][-1] if isinstance(it["y"], list) else it["y"]
        lines.setdefault((int(it["f"][1]), round(float(yy), 4)), []).append(it)
    holes = sorted((int(a), int(b)) for a, b in holes)
    for (b, yy), ws in sorted(lines.items()):
        ws = sorted(ws, key=lambda it: (it["f"][0], it["x"] if not isinstance(it["x"], list) else it["x"][0]))
        x0, x1 = 1.0, 0.0
        for j, it in enumerate(ws):
            xl = float(it["x"][0] if isinstance(it["x"], list) else it["x"])
            x0, x1 = min(x0, xl), max(x1, xl + plan.R.width(it["v"], it["t"]) / F.W)
            f0 = int(it["f"][0])
            f1 = min(int(ws[j + 1]["f"][0]) if j + 1 < len(ws) else b, b, int(end_frame))
            if f1 <= f0:
                continue
            cx, half = (x0 + x1) / 2, (x1 - x0) / 2
            hw = max(half / POOL_EDGE_Q, half + POOL_PAD_X)
            rect = [cx - hw, yy - 0.105, cx + hw, yy + 0.075]
            parts, at = [], f0
            for h0, h1 in holes:
                if h1 <= at or h0 >= f1:
                    continue
                if h0 > at:
                    parts.append((at, h0))
                at = max(at, h1)
            if f1 > at:
                parts.append((at, f1))
            for a_, b_ in parts:
                need = [pool_need(tone_at(f) if tone_at else None) for f in range(a_, b_)]
                if max(need) <= 0.0:
                    continue
                a_val = round(amount * need[0], 4) if len(set(need)) == 1 else [round(amount * q, 4) for q in need]
                plan.flash([a_, b_], mode="pool", a=a_val, rect=rect, z=9)


def _sig_frames(c, ffmpeg=None, n=3):
    """n frames of a clip as 32x32 grey vectors, normalised: its own three stills (c["stills3"]), else frames read at a
    quarter, a half and three quarters of it with ffmpeg, else its middle still."""
    import numpy as np
    from PIL import Image
    paths = list(c.get("stills3") or [])
    if not paths and ffmpeg and c.get("path") and os.path.exists(str(c["path"])):
        import subprocess
        import tempfile
        d = tempfile.mkdtemp(prefix="tg-")
        try:
            dur = float(c.get("seconds") or 1.0)
            vecs = []
            for k in range(n):
                t = dur * (k + 1) / (n + 1)
                r = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{t:.3f}", "-i", c["path"], "-frames:v", "1", "-vf", "scale=32:32",
                                    "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=60)
                if len(r.stdout) >= 1024:
                    v = np.frombuffer(r.stdout[:1024], np.uint8).astype(np.float32)
                    vecs.append((v - v.mean()) / (v.std() + 1e-6))
            if vecs:
                return vecs
        except Exception:  # noqa: BLE001 - its still, below
            pass
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)
    if not paths and c.get("still"):
        paths = [c["still"]]
    out = []
    for p in paths[:n]:
        try:
            with Image.open(p) as im:
                v = np.asarray(im.convert("L").resize((32, 32)), np.float32).ravel()
            out.append((v - v.mean()) / (v.std() + 1e-6))
        except Exception:  # noqa: BLE001
            continue
    return out


def take_groups(clips, ffmpeg=None, corr=0.85):
    """Clips that show one picture, across ALL sources (one film uploaded twice, an archive copy, a news reel quoting it):
    {path: group id}. Three frames a clip (_sig_frames), a 32x32 correlation of `corr` or more on two of the three (on
    every frame when a clip has fewer), no URL or time limit. A signal on the clips' own frames."""
    import numpy as np
    sig = {c["path"]: _sig_frames(c, ffmpeg) for c in clips}
    parent = {c["path"]: c["path"] for c in clips}

    def root(p):
        while parent[p] != p:
            p = parent[p]
        return p

    def same(a, b):
        va, vb = sig.get(a) or [], sig.get(b) or []
        m = min(len(va), len(vb))
        if not m:
            return False
        hits = sum(1 for k in range(m) if float(np.mean(va[k] * vb[k])) >= corr)
        return hits >= min(2, m)
    for i, a in enumerate(clips):
        for b in clips[i + 1:]:
            if root(a["path"]) != root(b["path"]) and same(a["path"], b["path"]):
                parent[root(b["path"])] = root(a["path"])
    return {c["path"]: root(c["path"]) for c in clips}


def picture_key(p):
    """What a viewer sees as one picture: a designed card by its text (two plates with the same words are the same
    picture: on 19 Nov ten STEVE JOBS cards, each keyed by its own path, measured as ten new pictures), anything else by
    its source take group and take, or its path and played window when take metadata is absent."""
    if p.get("kind") == "designed":
        return ("designed", str(p.get("shows") or p.get("text") or "").strip().upper())
    if p.get("kind") == "clip" and p.get("take") is not None:
        return (p.get("take_group") or p["path"], p["take"])
    return (p["path"], tuple(p.get("src") or []))


def take_stats(pictures, footage):
    """Distinct takes among the film's pictures: a photograph by its path, a designed card by its text, a clip by its
    take group (take_groups) and the take inside it (its measured cuts). Repeats and consecutive repeats by that count."""
    group = {}
    for lst in footage.values():
        for c in lst:
            group[c["path"]] = c.get("take_group") or c["path"]
    seen, rep, consec, last = set(), 0, 0, None
    for p in sorted(pictures, key=lambda q: q["f"][0]):
        k = (group.get(p["path"], p["path"]), p.get("take")) if p["kind"] == "clip" else \
            (picture_key(p) if p["kind"] == "designed" else (p["path"], None))
        if p.get("cont") and k == last:
            continue                # a glimpse's take playing on, or a same-take cut-in: time runs on, not a repeat
        if k in seen:
            rep += 1
            if last in seen and last == k:
                consec += 1
        seen.add(k)
        last = k
    n = len(pictures)
    return dict(new_pictures_10s_n=len(seen), repeats=rep, repeat_share=round(rep / max(n, 1), 3), consecutive_repeats=consec)


def fit_measures(pictures, timeline, sp, takes, secs, fin, seg_len, device_share, talk_fit, collage, seg_at, supers, dropped,
                 turn_ramp, white, flashes, f_voice_end):
    """What the fit-gated cut measured of itself: seconds by tier, each line's shortfall, distinct takes and repeats,
    shot lengths against the judge's distribution, photographs and still clips, devices and type."""
    tiers = {}
    for r in timeline:
        t = r[4].get("tier") or ("voice" if r[4].get("voice") else "other")
        tiers[t] = round(tiers.get(t, 0) + (r[1] - r[0]) / FPS, 2)
    lens = sorted(r[1] - r[0] for r in timeline)
    n = max(len(lens), 1)
    base = [p for p in pictures if p["kind"] in ("clip", "photo", "designed")]
    foot_lines = {i for i, v in sp.footage.items() if v}
    on_foot = [p for p in base if p.get("line") in foot_lines]
    voice_f = max(sum(seg_len), 1)
    base_f = max(sum(p["f"][1] - p["f"][0] for p in base), 1)
    moving_f = sum(p["f"][1] - p["f"][0] for p in base if p["kind"] == "clip" and float(p.get("motion") or 0) >= MOTION_FLOOR)
    off_line = sum(p["f"][1] - p["f"][0] for p in pictures if p.get("line") is not None and p.get("spoken_line") is not None
                   and p["line"] != p["spoken_line"])
    fill_f = sum(p["f"][1] - p["f"][0] for p in pictures if p.get("tier") in ("missing", "designed", "reframe", "replay"))
    return dict(reference_shot_quantiles=SHOT_Q, reference_cuts_per_10s=16, phrase_plan=getattr(sp,"plan",None), tier_s=tiers, shortfall_s={str(k): round(v / FPS, 2) for k, v in sorted(sp.shortfall.items())},
                reframed_s={str(k): round(v / FPS, 2) for k, v in sorted(sp.reframed.items())}, spread_lines=dict(getattr(sp, "spread", None) or {}),
                again_s={str(k): round(v / FPS, 2) for k, v in sorted((getattr(sp, "again", None) or {}).items())},
                new_pictures_10s=round(takes["new_pictures_10s_n"] / max(secs, 1) * 10, 2), repeat_share=takes["repeat_share"],
                consecutive_repeats=takes["consecutive_repeats"],
                shots_under_0_5s=round(sum(1 for x in lens if x < 0.5 * FPS) / n, 3), shots_1_2f=round(sum(1 for x in lens if x <= 2) / n, 3),
                shots_over_2s=round(sum(1 for x in lens if x >= 2 * FPS) / n, 3),
                photo_share_on_footage_lines=round(sum(1 for p in on_foot if p["kind"] == "photo") / max(len(on_foot), 1), 3),
                content_motion_share=round(moving_f / base_f, 3), off_line_frames=off_line,
                fill_share=round(fill_f / voice_f, 3), fill_overflow_s=round(getattr(sp, "overflow", 0) / FPS, 2),
                fill_over_lines={str(k): v for k, v in sorted((getattr(sp, "fill_over", None) or {}).items())},
                static_plan_share=getattr(sp, "static_share", None), plan=getattr(sp, "plan", None),
                bursts=sum(1 for p in pictures if p.get("burst")),
                device_share=device_share, device_segments=[i for i, f in enumerate(fin) if f],
                colour_turn_ramp_f=turn_ramp, white_frames=len(white), negatives=sum(1 for _, m in flashes if m in ("neg", "neg_in")),
                negatives_in_shot=sum(1 for _, m in flashes if m == "neg_in"),
                talking_live=len(talk_fit), talking_prints_outside_collage=sum(1 for p in pictures if p["path"] in talk_fit and p["mode"] == "print"
                                                                                and p.get("line") not in collage),
                name_supers=len(supers), designed_cards=sum(1 for p in pictures if p["kind"] == "designed"))


RIGID_MOVE = 0.02          # a zoom or a pan of 2% of the frame over a shot reads as a camera move (the rater's similarity)


def _track(v, n):
    """A per-frame value list of length n from a scalar or a list (the last value held)."""
    if isinstance(v, list) and v and not isinstance(v[0], list):
        return [float(q) for q in v[:n]] + [float(v[-1])] * max(n - len(v), 0)
    if isinstance(v, (int, float)):
        return [float(v)] * n
    return None


def _crop_move(crop, n):
    """The largest zoom or pan a shot's crop track makes over n frames, as a share of the frame."""
    if not isinstance(crop, list) or not crop or not isinstance(crop[0], list):
        return 0.0
    cs = crop[:max(n, 1)]
    w0 = max(cs[0][2] - cs[0][0], 1e-6)
    best = 0.0
    for c in cs[1:]:
        w = max(c[2] - c[0], 1e-6)
        zoom = abs(w / w0 - 1.0)
        pan = max(abs((c[0] + c[2]) / 2 - (cs[0][0] + cs[0][2]) / 2), abs((c[1] + c[3]) / 2 - (cs[0][1] + cs[0][3]) / 2)) / w0
        best = max(best, zoom, pan)
    return best


def _card_move(it, n):
    best = 0.0
    for k in ("s", "x", "y"):
        tr = _track(it.get(k), n)
        if tr and len(tr) > 1:
            base = abs(tr[0]) if k == "s" else 1.0
            best = max(best, (max(tr) - min(tr)) / max(base, 1e-6))
    return best


def motion_of(l1, pictures):
    """How each planned base shot moves, read from the plan with no render: the layer that covers most of the frame
    (a full-frame shot, or a card over it, by visible area) and its crop or scale track; a shot moves by camera when that
    layer zooms or pans RIGID_MOVE or more, by content when a clip on screen plays a span that moves (MOTION_FLOOR).
    A designed card moves when its type is driven. {static_shots, static_s, content_moving_share, camera_moving_share}
    by time over all base shots."""
    items = l1.get("items") or []
    base = [p for p in pictures if p.get("kind") in ("clip", "photo", "designed")]
    tot = cam_f = con_f = 0
    static, static_f = [], 0
    for p in base:
        f0, f1 = int(p["f"][0]), int(p["f"][1])
        n = max(f1 - f0, 1)
        mid = (f0 + f1) // 2
        live = [it for it in items if it.get("k") in ("shot", "card") and it["f"][0] <= mid < it["f"][1]]
        cards = [it for it in live if it["k"] == "card" and it.get("pic") not in ("finish_gate", "finish_crt") and float(it.get("z", 1)) < 40]
        card_area = sum(float(it.get("w") or 0) * float(it.get("h") or 0) for it in cards)
        layers = []
        for it in live:
            if it["k"] == "shot":
                layers.append((max(1.0 - card_area, 0.0), it))
            elif it in cards:
                layers.append((float(it.get("w") or 0) * float(it.get("h") or 0), it))
        move = 0.0
        big_layers = [q for q in layers if q[0] >= 0.3 or (q[1]["k"] == "card" and abs(q[1]["f"][0] - f0) <= 1 and q[0] >= 0.15)]
        for area, it_ in big_layers:
            # a print landing over a drifting ground: each layer that covers 30% of the frame and more, and the shot's own
            # print (the newest card, on top), is read; the shot moves when any of them does
            sp_ = max(min(f1, it_["f"][1]) - max(f0, it_["f"][0]), 1)
            off_ = max(f0 - it_["f"][0], 0)
            if it_["k"] == "card":
                move = max(move, _card_move(dict(it_, **{k: (it_.get(k)[off_:off_ + sp_] if isinstance(it_.get(k), list) else it_.get(k))
                                                         for k in ("s", "x", "y")}), sp_))
            elif isinstance(it_.get("crop"), list) and it_["crop"] and isinstance(it_["crop"][0], list):
                move = max(move, _crop_move(it_["crop"][off_:off_ + sp_], sp_))
        if layers:
            _, top = max(layers, key=lambda q: q[0])
            span = max(min(f1, top["f"][1]) - max(f0, top["f"][0]), 1)
            off = max(f0 - top["f"][0], 0)
            if top["k"] == "shot":
                crop = top.get("crop")
                if isinstance(crop, list) and crop and isinstance(crop[0], list):
                    move = max(move, _crop_move(crop[off:off + span], span))
                # a framing change inside the shot (the driver cut it into framings) is a camera change too
                parts = [it for it in items if it.get("k") == "shot" and str(it["id"]).split(".")[0] == str(top["id"]).split(".")[0]
                         and it["f"][0] < f1 and it["f"][1] > f0]
                if len(parts) > 1:
                    move = max(move, RIGID_MOVE)
            else:
                move = max(move, _card_move(dict(top, **{k: (top.get(k)[off:off + span] if isinstance(top.get(k), list) else top.get(k))
                                                         for k in ("s", "x", "y")}), span))
        if p["kind"] == "designed":
            words = [it for it in items if it.get("k") == "word" and it.get("role") == "big" and it["f"][0] <= mid < it["f"][1]]
            move = max([move] + [_card_move(dict(s=w.get("s")), n) for w in words])
        content = p["kind"] == "clip" and float(p.get("motion") or 0) >= MOTION_FLOOR
        camera = move >= RIGID_MOVE
        tot += n
        con_f += n if content else 0
        cam_f += n if camera else 0
        if not content and not camera:
            static.append(dict(f=[f0, f1], kind=p["kind"], mode=p.get("mode"), move=round(move, 4)))
            static_f += n
    return dict(static_shots=len(static), static_s=round(static_f / FPS, 2), static_list=static[:20],
                content_moving_share=round(con_f / max(tot, 1), 3), camera_moving_share=round(cam_f / max(tot, 1), 3))


def _as_card(x, cards_shown):
    """A dropped display item a designed card printed instead: 'printed elsewhere' and the same name as a card's text
    (_same_name, the match name_supers drops it by: "JOBS" on the "STEVE JOBS" card)."""
    return x.get("why") == "printed elsewhere" and any(_same_name(x.get("text"), c) for c in cards_shown)


def _same_name(a, b):
    """The same printed name (case and spacing aside), or one printed inside the other ("JOBS" in "STEVE JOBS")."""
    a, b = " ".join(str(a).upper().split()), " ".join(str(b).upper().split())
    return bool(a and b) and (a == b or f" {a} " in f" {b} " or f" {b} " in f" {a} ")


def name_supers(P, clock, sc, timeline, st, pal, f_end, shown, dropped, cards=(), bound=False):
    """Each person's name, large and left-aligned, landing on the first word of their name at their first mention
    (writer.annotate's name items, word_i), held 1.5 s; set above or below the middle where the picture under it has no
    face and no designed card's type, never at once with a display word. `cards`: the designed cards on screen
    [(f0, f1, text, box)]: a card already printing the name during the super's window carries it (the name is set
    once: recorded as printed elsewhere), and a card printing other type moves the super to the other height.
    Returns [(f0, f1, text)]."""
    _, _, bake = F._engines()
    out = []
    for i, s in enumerate(sc["segments"]):
        for x in s.get("show") or []:
            if not isinstance(x, dict) or x.get("role") != "name" or not x.get("text"):
                continue
            ws = clock.seg_words(i)
            wi = x.get("word_i")
            if not (isinstance(wi, int) and 0 <= wi < len(ws)):
                dropped.append(dict(seg=i, text=x["text"], role="name", why="no anchor"))
                continue
            a = max(Clock.f(ws[wi]["t0"]) - 1, 1)
            b = min(a + int(1.5 * FPS), f_end - 2)
            if bound:
                partner = next((r for r in timeline if r[0] <= a < r[1] and
                                str(r[4].get("depicted_name") or "").casefold() == x["text"].casefold()), None)
                if partner:
                    b = min(b, partner[1])
                else:
                    continue
            if b - a < 14 or any(a < d1 and d0 < b for d0, d1, _ in (out if bound else shown + out)):
                dropped.append(dict(seg=i, text=x["text"], role="name", why="no room"))
                continue
            text = x["text"].upper() if st["upper"] else x["text"]
            up = [c for c in cards if c[0] < b and a < c[1]]
            on_card = next((c[2] for c in up if _same_name(text, c[2])), None)
            if on_card is not None:                                                               # the card sets the name
                dropped.append(dict(seg=i, text=text, role="name", why="printed elsewhere", card=on_card))
                continue
            faces_hi = any(((f["box"][1] + f["box"][3]) / 2) < 0.45 for r in timeline if r[0] < b and a < r[1] for f in (r[4].get("faces") or []))
            vk = f"dsp_name{a}"
            P.voices[vk] = dict(P.voices["dsp"])
            P.voices[vk]["px"] = P.R.fit_px(vk, text, 0.66 * W, float(st["dsp"]["px"]) * 0.8)
            hgt = float(P.voices[vk]["px"]) * 1.1 / H

            def card_overlap(y_):
                return sum(max(0.0, min(y_ + 0.25 * hgt, c[3][3]) - max(y_ - hgt, c[3][1])) for c in up if c[3])
            order = (0.76, 0.27) if faces_hi else (0.27, 0.76)
            y = min(order, key=lambda y_: (card_overlap(y_) > 0, order.index(y_)))
            n = b - a
            k = min(int(bake.BOUNCE["n"]), n)
            ys = [r4(y + float(q)) for q in bake.bounce(k, rest=0.0)] + [r4(y)] * (n - k)
            bl = [round(float(q), 3) for q in bake.bounce_blur(k)] + [0.0] * (n - k)
            P.word([a, b], text, vk, 0.08, ys, pal["ink"], [min(1.0, (q + 1) / 2) for q in range(n)], z=3, blur=bl, role="big",
                   stroke=dict(w=3.0, c="#0B0A09"))
            P.events.append(a)
            out.append((a, b, text))
    return out


PUSH_K = 0.07              # a still or held full-frame shot is pushed in this much over its shot, fastest at the start


def texture(path):
    """The mean gradient magnitude of a picture's grey frame at 270 px wide (0-255 scale): how much there is to see in it."""
    import numpy as np
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("L")
        im = im.resize((270, max(int(270 * im.height / max(im.width, 1)), 2)))
        a = np.asarray(im, np.float32)
    gx, gy = np.abs(np.diff(a, axis=1)), np.abs(np.diff(a, axis=0))
    return float((gx.mean() + gy.mean()) / 2)


def flat(rec):
    """A take that neither moves by content nor carries texture (a logo on a plain ground): played as a driven card."""
    return rec.get("texture") is not None and float(rec["texture"]) < FLAT_TEXTURE and not moving(rec)


def push_crop(rec, n, k=PUSH_K, tight=1.0):
    """A per-frame crop track for a full-frame shot that does not move by its own content: the cover framing (around its
    faces), tight (a cut-in's CUTIN_K) of it, pushed in by k over n frames with a decelerating ease, so even a 3-frame
    shot reads as a move (the windows' settle push, at full frame)."""
    pw_, ph_ = float(rec.get("w") or W), float(rec.get("h") or H)
    (fx, fy), _ = F.focus_of(rec)
    c = F.cover_crop(pw_, ph_, W / H, (fx, fy), (0.5, 0.42))
    cx, cy = (c[0] + c[2]) / 2, (c[1] + c[3]) / 2
    cw, ch = (c[2] - c[0]) * tight, (c[3] - c[1]) * tight
    cx = min(max(cx, cw / 2), 1 - cw / 2)
    cy = min(max(cy, ch / 2), 1 - ch / 2)
    out = []
    for j in range(max(n, 1)):
        u = j / max(n - 1, 1)
        z = 1.0 + k * (1.0 - (1.0 - u) ** 2)
        w_, h_ = cw / z, ch / z
        out.append([r4(cx - w_ / 2), r4(cy - h_ / 2), r4(cx + w_ / 2), r4(cy + h_ / 2)])
    return out


def place_proof_print(P, f0, f1, rec, key, cap_y, paper, side):
    """Fit the entire recording on its moving print, with a clear board below for captions."""
    n = max(f1 - f0, 1)
    pw_, ph_ = float(rec.get("w") or W), float(rec.get("h") or H)
    top, bottom = PROOF_TOP, max(cap_y - PROOF_CLEAR, PROOF_TOP + 0.25)
    h_ = bottom - top
    w_ = h_ * (pw_ / ph_) * H / W
    if w_ > PROOF_W_MAX:
        w_ = PROOF_W_MAX
        h_ = w_ * (ph_ / pw_) * W / H
    cx, cy = 0.5, bottom - h_ / 2
    # The recording is the print. A second enlargement of it behind the
    # print crops the speaker in two, particularly after a rhythm pass.
    ground = ("#2E2822", "#191512") if paper else ("#181B20", "#0C0E12")
    P.page([f0, f1], *ground, grain=0.07, proof_board=True)
    land = max(min(PROOF_LAND_F, n - 1), 1)

    def ease(j):
        u = min(j / land, 1.0)
        return 1.0 - (1.0 - u) ** 3
    s_ = [r4(1.0 + PROOF_MOVE * (1.0 - ease(j)) + PROOF_DRIFT * max(j - land, 0) / max(n - land, 1)) for j in range(n)]
    xs = [r4(cx + side * PROOF_SLIDE * (1.0 - ease(j))) for j in range(n)]
    kw = dict(z=1, crop=[0.0, 0.0, 1.0, 1.0], src=list(rec["src"]), s=s_, x=xs, radius=0.008,
              shadow=dict(a=0.62, blur=0.03, dx=0.004, dy=0.014), op=[min(1.0, 0.45 + 0.3 * j) for j in range(n)], proof_board=True)
    if paper:
        kw["rot"] = [round(side * (2.2 - 1.2 * ease(j)), 3) for j in range(n)]
    P.card([f0, f1], key, [cx - w_ / 2, cy - h_ / 2, cx + w_ / 2, cy + h_ / 2], **kw)
    return _hex_tone(ground[0])


def build(script, sup, style_id, direction=None):
    """(l1, beats) for one story. script: the writer's (segments with say, pictures, beat, era, collage, show, emphasis);
    sup: the pack (wf3.supply: words, narration, pictures, footage, voices, talking); direction: the style's knobs."""
    st = STYLES[style_id]
    d = dict(aim_s=st["aim_s"], look=st["look"], family="story", bed=True, collage=st["collage"])
    d.update(direction or {})
    clock = Clock(sup["words"], script)
    voices = {
        "cap": {"font": "InterDisplay-Bold.ttf", "px": int(d.get("cap_px") or 56), "track": 0, "shadow": {"a": 0.85, "blur": 0.006}},
        "dsp": dict(st["dsp"], shadow={"a": 0.85, "blur": 0.010}),
    }
    P = F.Plan(voices, sup.get("sounds") or {})
    pal = dict(ink=st["ink"], accent=d.get("accent") or st["accent"])
    drop_all = set(d.get("drop") or [])
    deny = set()
    for x in drop_all:                    # "file@line": a shot the audit failed on that line only
        nm, _, ln = str(x).rpartition("@")
        if nm and ln.isdigit():
            deny.add((nm, int(ln)))
    drop = {x for x in drop_all if "@" not in str(x) or not str(x).rpartition("@")[2].isdigit()}
    fit_on = sup.get("fit") is not None
    if d.get("require_fit") and not fit_on:
        # a story reel is never cut without per-line verdicts (cut_story put the 2015 raceway under the $362M payoff)
        raise RuntimeError("require_fit: the pack has no per-line picture verdicts (fit); the story reel is not cut without them")
    pics = {k: [r for r in v if r.get("title") not in drop and os.path.basename(str(r.get("path"))) not in drop and os.path.exists(str(r.get("path")))]
            for k, v in (sup.get("pictures") or {}).items()}
    pics = {k: v for k, v in pics.items() if v}
    talk = {p for p, v in (sup.get("talking") or {}).items() if v.get("talking")}
    footage = {}
    for ln in sup.get("footage") or []:
        footage[int(ln["i"])] = [c for c in ln.get("clips") or [] if os.path.basename(str(c.get("file") or c.get("path"))) not in drop
                                 and os.path.exists(str(c.get("path")))]
    keys, meta = {}, {}
    for lst in pics.values():
        for rec in lst:
            if rec["path"] not in keys:
                keys[rec["path"]] = P.image(f"p{len(keys):02d}", rec)
    for lst in footage.values():
        for c in lst:
            if c["path"] not in keys:
                keys[c["path"]] = P.video(f"v{len(keys):02d}", with_landings(c))
    for v in sup.get("voices") or []:
        c = v.get("clip") or {}
        if c.get("path") and os.path.exists(c["path"]) and c["path"] not in keys:
            keys[c["path"]] = P.video(f"v{len(keys):02d}", with_landings(c))
    for c in d.get("proof_fill") or []:
        if c.get("path") and os.path.exists(str(c["path"])) and c["path"] not in keys:
            keys[c["path"]] = P.video(f"v{len(keys):02d}", with_landings(c))
    f_voice_end = Clock.f(clock.dur)
    f_end = f_voice_end + int(d.get("tail_f", 15))
    stress = F.voice_stress(sup)
    nseg = len(script["segments"])
    cap_y = float(st["cap_y"])
    seg_f = [Clock.f(clock.segs[i][0]) if i else 0 for i in range(nseg)]

    def seg_at(f):
        return max([i for i in range(nseg) if seg_f[i] <= f + 1] or [0])

    # ---- collage lines, chosen before the cut: the writer's, then lines that name several things and are long enough for
    # three prints, up to the style's share of the film; never the hook, never two in a row (the frame breathes between)
    # with verdicts: only the lines the writer marks, within COLLAGE_FIT of the voice (the judge's print frames; pinboard
    # keeps its own share, prints being its layout)
    budget = (float(d["collage"]) if not fit_on or style_id == "pinboard" else min(float(d["collage"]), COLLAGE_FIT)) * f_voice_end \
        * float(d.get("collage_k", 1.0))
    seg_len = [(Clock.f(clock.segs[i + 1][0]) if i + 1 < nseg else f_voice_end) - seg_f[i] for i in range(nseg)]
    shots_in = [seg_len[i] / (float(d["aim_s"]) * FPS) for i in range(nseg)]
    want = [i for i, s in enumerate(script["segments"]) if s.get("collage")]
    # collage_any_line (a direction's knob; marketing): the style's own collage budget may take lines the writer did not
    # mark, as without verdicts (20 Nov: the writer marked none and the Pinboard film never showed a board)
    if not fit_on or d.get("collage_any_line"):
        want += sorted((i for i, s in enumerate(script["segments"]) if i not in want and len(s.get("pictures") or []) >= 2), key=lambda i: -shots_in[i])
        want += sorted((i for i in range(nseg) if i not in want), key=lambda i: -shots_in[i])
    collage, used_f = set(), 0
    for i in want:
        s_ = script["segments"][i]
        if i == 0 or shots_in[i] < 2.6 or used_f >= budget or (s_.get("beat") == "payoff" and not s_.get("collage")):
            continue
        if (i - 1 in collage or i + 1 in collage) and style_id != "pinboard":
            continue
        collage.add(i)
        used_f += seg_len[i]
    cards = {}
    for i, s_ in enumerate(script["segments"]):
        cards[i] = [dict(text=str(x["text"]), role=x.get("role"), big=x.get("big"), small=x.get("small")) for x in s_.get("show") or []
                    if isinstance(x, dict) and x.get("text") and x.get("role") in ("figure", "key", "chapter", "ordinal")]
    fin, device_share = [None] * nseg, 0.
    talk_fit = set()
    if fit_on:
        # the talking rule only for live action: the verdict's booleans (a model's reading), never animation or drawings
        ver = sup.get("fit_verdicts") or {}
        talk_fit = {p for p in talk if any(v.get("live_action") is True and v.get("speaking_on_camera") is True for v in _verdict_rows(ver.get(p)))}
        sp = Supply(pics, footage, talk=(), allow=collage, fit=sup.get("fit") or {}, deny=deny, cards=cards, only_ok=d.get("only_ok"),
                    grades=fit_grades(sup.get("fit_verdicts")))
        sp.verdicts, sp.identities = ver, sup.get("identity") or {}
        timeline = cut_fit(script, clock, sp, f_end, stress, seed=int(d.get("seed", 1114)), device_lines=[i for i, f_ in enumerate(fin) if f_], prefer_new=bool(d.get("prefer_new_pictures", d.get("source_evidence"))),
                           proof_fill=d.get("proof_fill") or ())
        cutter = dict(name="cut_fit", why="every picture carries a verdict for its line and take")
        intrinsic = intrinsic_grey(timeline, fin, f_voice_end)
    else:
        sp = Supply(pics, footage, talk=talk, allow=collage, deny=deny)
        timeline = cut_story(script, clock, sp, f_end, stress, aim_s=float(d["aim_s"]))
        cutter = dict(name="cut_story", why="no per-line verdicts in the pack (a marketing film or an older pack)")
        intrinsic = None
    sourced = bool(fit_on and script.get("facts") and d.get("source_evidence"))
    if sourced:
        timeline = evidence_cut.retain_checked(timeline, d.get("checked_shots"), sp)
        timeline = evidence_cut.place(script, clock, timeline, sp, sup.get("identity") or {})
    timeline = F.pin_voices(timeline, sup.get("voices") or [])
    timeline, closed_on = close_on_moving(timeline)
    by_seg = {}
    for k, r in enumerate(timeline):
        by_seg.setdefault(seg_at(r[0]), []).append(k)
    gate_png, crt_png = overlays(sup.get("work") or os.path.join(os.path.dirname(sup["narration"]), "..", "finish"))
    keys["gate"] = P.image("finish_gate", dict(path=gate_png, w=W, h=H))
    keys["crt"] = P.image("finish_crt", dict(path=crt_png, w=W, h=H))
    cut_pts, drive_ids, look_pics, mono_spans, layer_spans = [], set(), [], [], []
    ground_blur = {}           # driven ground shots: their blur, laid back after the driver (it keeps no blur of its own)

    def is_mono(f0):
        return fin[seg_at(f0)] in ("mono", "gate")

    cards_shown = []
    card_type = []             # [(f0, f1, text, box)]: every designed card's type, read by the name supers
    grounds = []               # [(f0, f1, tone or None)]: what each picture puts under the caption seat (caption_pool)

    def note(f0, f1, kind, name, rec, mode):
        played = span_motion(rec, rec["src"][0], rec["src"][1]) if kind == "clip" and rec.get("src") and (rec.get("motion") or {}).get("curve") \
            else (rec.get("motion") or {}).get("p90")
        P.pictures.append(dict(f=[f0, f1], kind=kind, name=name, path=rec["path"], shows=rec.get("shows"), mode=mode,
                               finish=fin[seg_at(f0)], use=rec.get("use"), word_i=rec.get("word_i"), identity=rec.get("identity"),
                               phrase_spans=rec.get("phrase_spans"),year=(rec.get("identity") or {}).get("year"),
                               version=(rec.get("identity") or {}).get("version"),vintage=(rec.get("identity") or {}).get("vintage"),
                               source=(rec.get("source") or {}).get("url") if kind == "clip" else rec.get("page"), time_range=rec.get("time_range"),
                               src=rec.get("src"), tier=rec.get("tier") or ("voice" if rec.get("voice") else None), take=rec.get("take_i"),
                               take_bounds=rec.get("take"), take_group=rec.get("take_group"), line=rec.get("pick_line", seg_at(f0)), spoken_line=seg_at(f0),
                               motion=round(float(played), 3) if played is not None else None,
                               chroma=take_chroma(rec, rec.get("take_i")) if kind == "clip" else rec.get("chroma"), burst=rec.get("burst"),
                               **{k_: rec[k_] for k_ in ("glimpse", "cont", "cutin", "glimpse_flash", "depicted_name") if rec.get(k_)}))
        if rec.get("still") or kind == "photo":
            look_pics.append(rec.get("still") or rec["path"])
        still_ = rec.get("still") or ((rec.get("stills3") or [None, None])[len(rec.get("stills3") or [None, None]) // 2]) or \
            (rec["path"] if kind == "photo" else None)
        grounds.append((f0, f1, picture_tone(still_)))

    def settle_push(n, land=0.035, push_=0.085):
        return [r4(1.0 + land - land * smooth(q / 7.0)) if q < 8 else r4(1.0 + push_ * (q - 8) / max(n - 9, 1)) for q in range(n)]

    def card_crop(rec, kind, asp):
        pw_, ph_ = float(rec.get("w") or W), float(rec.get("h") or H)
        if kind == "clip":
            rw, rh = min(asp * ph_ / pw_, 1.0), min(pw_ / (asp * ph_), 1.0)
            fs_ = rec.get("faces") or []
            cx = 0.5
            if fs_:
                big = max(fs_, key=lambda q: (q["box"][2] - q["box"][0]) * (q["box"][3] - q["box"][1]))
                cx = (big["box"][0] + big["box"][2]) / 2
            x0 = min(max(cx - rw / 2, 0.0), 1.0 - rw)
            y0 = min(max(0.42 - rh / 2, 0.0), 1.0 - rh)
            return [r4(x0), r4(y0), r4(x0 + rw), r4(y0 + rh)]
        (fx, fy), _ = F.focus_of(rec)
        crop = F.cover_crop(pw_, ph_, asp, (fx, fy), (0.5, 0.42))
        if rec.get("use", 1) > 1:                          # a photograph's second showing: another part of it
            cw, ch = crop[2] - crop[0], crop[3] - crop[1]
            k = 0.62
            cx, cy = (crop[0] + crop[2]) / 2, (crop[1] + crop[3]) / 2
            cx = min(max(1 - cx, cw * k / 2), 1 - cw * k / 2) if not rec.get("faces") else cx
            crop = [r4(cx - cw * k / 2), r4(cy - ch * k / 2), r4(cx + cw * k / 2), r4(cy + ch * k / 2)]
        return crop

    def ground(f0, f1, key, kind, rec, mono, paper=False):
        """The layer that covers the frame under a print or a window: the picture itself, blurred. With verdicts the
        pacing driver moves it (a push or a pan at the references' drift), so the frame never sits still."""
        if paper:
            P.page([f0, f1], "#2E2822", "#191512", grain=0.07)        # a dark board: white captions read on it
            return None
        pw_, ph_ = float(rec.get("w") or W), float(rec.get("h") or H)
        kw = dict(blur=GROUND_BLUR_FIT, grade=dict(BED_FIT)) if fit_on else dict(blur=GROUND_BLUR, grade=dict(BED))
        if kind == "clip":
            kw["src"] = list(rec["src"])
        if mono:
            kw["look"] = "mono_silver"
        it = P.shot([f0, f1], key, F.cover_crop(pw_, ph_, W / H, (0.5, 0.45), (0.5, 0.40)), **kw)
        if fit_on:
            drive_ids.add(it["id"])
            ground_blur[it["id"]] = kw["blur"]
            meta.setdefault(key, dict(pw=int(pw_), ph=int(ph_), faces=F.face_meta(rec), max_up=1.12))
        return it

    def window(f0, f1, kind, name, rec, key):
        n = f1 - f0
        mono = is_mono(f0)
        ground(f0, f1, key, kind, rec, mono)
        x0, y0, x1, y1 = WINDOW_BOX
        asp = (x1 - x0) * W / ((y1 - y0) * H)
        kw = dict(z=1, s=settle_push(n), crop=card_crop(rec, kind, asp), radius=0.010, op=[min(1.0, 0.5 + 0.25 * q) for q in range(n)],
                  shadow=dict(a=0.55, blur=0.03, dx=0, dy=0.012))
        if kind == "clip":
            kw["src"] = list(rec["src"])
        if mono:
            kw["look"] = "mono_silver"
        P.card([f0, f1], key, [x0, y0, x1, y1], **kw)
        layer_spans.append((f0, f1, 3))
        note(f0, f1, kind, name, rec, "window")

    n_win = [0, 0]

    def native_window(f0, f1, kind, name, rec, key):
        # With a checked source but no subject bounding box, fit the full image.
        # The window follows the source aspect, including upright portraits.
        from scene.motion import fit_panel
        identity = rec.get("identity") or {}
        area = identity.get("clean_crop") or [0,0,1,1]
        if rec.get("portrait_repair"):
            faces = [face["box"] for face in rec.get("faces") or []]
            face = max(faces,key=lambda b:(b[2]-b[0])*(b[3]-b[1]),default=identity.get("meaning_box"))
            if face:
                center = ((face[0]+face[2])/2,(face[1]+face[3])/2)
                crop = F.cover_crop(rec["w"],rec["h"],W/H,center,(.48,.46))
                P.shot([f0,f1],key,F.push(crop,f1-f0,.035,center))
            else:
                crop = push_crop(rec,f1-f0,k=.035)
                P.shot([f0,f1],key,crop)
            note(f0,f1,kind,name,rec,"portrait")
            P.pictures[-1].update(crop=crop,meaning_box=face)
            return
        box = identity.get("meaning_box") or area
        geo = F.placed_evidence(P,[f0,f1],key,rec,box,area,(W,H))
        if geo["mode"] == "window":
            layer_spans.append((f0,f1,2))
        note(f0,f1,kind,name,rec,geo["mode"])
        P.pictures[-1].update(geo)
        passages = rec.get("passages") or []
        if rec.get("document_fact") and passages:
            words = clock.seg_words(rec["pick_line"])
            starts = sorted((max(f0,Clock.f(words[p["word_i"]]["t0"])),p["box"]) for p in passages
                            if 0<=p["word_i"]<len(words))
            panel,crop = geo["panel"],geo["crop"]
            for (at,source),end in zip(starts,[a for a,_ in starts[1:]]+[f1]):
                if at >= min(end,f1):
                    continue
                l,top,r,bottom = [panel[i%2]+(v-crop[i%2])*(panel[2+i%2]-panel[i%2])/
                                   (crop[2+i%2]-crop[i%2]) for i,v in enumerate(source)]
                left,right = max(panel[0],l),min(panel[2],r)
                if left<right and panel[1]<=bottom<panel[3]:
                    P.block([at,min(end,f1)],[left,bottom,right,bottom+.004],"#F4C758",z=2)

    def bleed(f0, f1, kind, name, rec, key):
        n_win[1] += 1
        if kind == "clip" and int(rec.get("w") or W) > int(rec.get("h") or H):
            # a landscape clip: a window within the build's budget, else it bleeds on a cover crop the driver moves
            if not fit_on or n_win[0] + 1 <= float(d.get("window_share", WINDOW_SHARE)) * n_win[1] + 1:
                n_win[0] += 1
                return window(f0, f1, kind, name, rec, key)
        if kind == "clip" and fit_on and flat(rec):
            # a flat take (no motion, no texture): a driven card on the palette's plate, never a held clip
            c0, c1 = ("#141210", "#0B0A09") if fin[seg_at(f0)] else plate_colours(pal["accent"])
            P.page([f0, f1], c0, c1, grain=0.05)
            asp = max(float(rec.get("w") or W), 1.0) / max(float(rec.get("h") or H), 1.0)
            cw = 0.86
            ch = min(cw * W / (asp * H), 0.7)
            n = f1 - f0
            P.card([f0, f1], key, [0.5 - cw / 2, 0.44 - ch / 2, 0.5 + cw / 2, 0.44 + ch / 2], z=1, crop=[0.0, 0.0, 1.0, 1.0], src=list(rec["src"]),
                   radius=0.008, s=[r4(1.0 + DESIGNED_SCALE * (1.0 - (1.0 - j / max(n - 1, 1)) ** 2)) for j in range(n)],
                   shadow=dict(a=0.55, blur=0.03, dx=0, dy=0.012))
            note(f0, f1, kind, name, rec, "card")
            return
        if kind == "clip" and fit_on and (rec.get("cutin") or not moving(rec)):
            # a same-take cut-in (a tighter framing, time running on) and a take that does not move by content: full frame
            # on a decelerating push (push_crop), never a held frame
            P.shot([f0, f1], key, push_crop(rec, f1 - f0, tight=float(rec.get("crop_k") or 1.0)), src=list(rec["src"]),
                   **({"look": "mono_silver"} if is_mono(f0) else {}))
            if is_mono(f0):
                mono_spans.append((f0, f1))
            note(f0, f1, kind, name, rec, "cutin" if rec.get("cutin") else "pushed")
            return
        if kind == "clip" and (rec.get("voice") or F.too_close(rec) and not (fit_on and not moving(rec))):
            # a broadcast close-up plays whole; a still one (no content motion) is driven instead, so it never sits static.
            # With verdicts a held shot whose played span does not measure moving gets the settle push too
            crop = [0.0, 0.0, 1.0, 1.0]
            if fit_on and span_motion(rec, rec["src"][0], rec["src"][1]) < MOTION_FLOOR:
                crop = push_crop(dict(rec, faces=[]), f1 - f0, k=0.05)
            P.shot([f0, f1], key, crop, src=list(rec["src"]), **({"look": "mono_silver"} if is_mono(f0) else {}))
            note(f0, f1, kind, name, rec, "held")
            return
        if kind == "clip":
            it = P.shot([f0, f1], key, None, src=list(rec["src"]))
            it.pop("crop")
            fm = F.face_meta(rec)
            meta[key] = dict(pw=int(rec.get("w") or W), ph=int(rec.get("h") or H), faces=fm, max_up=1.0 if any(f[3] >= 0.24 for f in fm) else 1.12)
        else:
            if not (F.bleed_ok(rec) or rec.get("faces")):
                return window(f0, f1, kind, name, rec, key)
            crop = card_crop(rec, kind, W / H)
            it = P.shot([f0, f1], key, crop)
            if key not in meta:
                m = dict(pw=int(rec["w"]), ph=int(rec["h"]), faces=[f for f in F.face_meta(rec) if f[3] * rec["h"] >= 60], max_up=F.MAX_UP)
                if not m["faces"]:
                    try:
                        import numpy as np
                        from PIL import Image
                        pace, _, _ = F._engines()
                        with Image.open(rec["path"]) as im_:
                            m["regions"] = pace.regions_of(np.asarray(im_.convert("L")), n=3, size=0.5)
                    except Exception:  # noqa: BLE001
                        pass
                meta[key] = m
        drive_ids.add(it["id"])
        if is_mono(f0):
            mono_spans.append((f0, f1))
        note(f0, f1, kind, name, rec, "bleed")

    def prints_moving(run, paper=False):
        """A run of pictures as prints that keep moving: each lands tilted at its own aspect (0.78-0.86 of the width)
        with a decelerating move inside its own shot (scale PRINT_MOVE of the frame, its speed peaking in the first
        third, as the teardown measures the references' moves) while it slides all the way to the next print's seat and
        turns a little; under the prints that land over it, it keeps drifting slowly. A clip print keeps playing."""
        r1 = timeline[run[-1]][1]
        drift = 0.149
        try:
            _, _, bake_ = F._engines()
            drift = float(bake_.DRIFT_RATE[2])
        except Exception:  # noqa: BLE001
            pass
        seats = ((0.47, 0.40), (0.54, 0.45), (0.46, 0.47), (0.55, 0.39), (0.50, 0.43))
        for q, k in enumerate(run):
            f0, f1, kind, name, rec = timeline[k]
            key = keys[rec["path"]]
            mono = is_mono(f0)
            ground(f0, f1, key, kind, rec, mono, paper=paper)
            n = r1 - f0
            asp = max(float(rec.get("w") or W), 1.0) / max(float(rec.get("h") or H), 1.0)
            pw = PRINT_W_FIT[0] + (PRINT_W_FIT[1] - PRINT_W_FIT[0]) * ((q * 37) % 10) / 9.0
            ph = pw * W / (asp * H)
            if ph > 0.62:
                pw, ph = pw * 0.62 / ph, 0.62
            (cx, cy), (nx, ny) = seats[q % len(seats)], seats[(q + 1) % len(seats)]
            rot0 = PRINT_ROT[q % len(PRINT_ROT)]
            own = max(f1 - f0, 2)

            def ease(j):                  # decelerating: fastest at the start, settled by the end of its own shot
                u = min(j / max(own - 1, 1), 1.0)
                return 1.0 - (1.0 - u) ** 2
            s_ = [r4(1.0 + PRINT_MOVE * (1.0 - ease(j))) if j < own else r4(1.0 - drift * 0.25 * (j - own + 1) / FPS) for j in range(n)]
            xs = [r4(cx + (nx - cx) * ease(j)) for j in range(n)]
            ys = [r4(cy + (ny - cy) * ease(j)) for j in range(n)]
            rots = [round(rot0 * (1.0 - 0.35 * ease(j)), 3) for j in range(n)]
            kw = dict(z=1 + q, rot=rots, crop=[0.0, 0.0, 1.0, 1.0], radius=0.006, shadow=dict(a=0.62, blur=0.03, dx=0.004, dy=0.014),
                      s=s_, op=[min(1.0, 0.4 + 0.3 * j) for j in range(n)])
            if mono:
                kw["look"] = "mono_silver"
            if kind == "clip":
                take = rec.get("take") or (0.0, float(rec.get("seconds") or 0))
                t0 = float(rec["src"][0])
                kw["src"] = [round(t0, 4), round(max(min(float(take[1]), t0 + n / FPS), float(rec["src"][1])), 4)]
            it = P.card([f0, r1], key, [cx - pw / 2, cy - ph / 2, cx + pw / 2, cy + ph / 2], **kw)
            it["x"], it["y"] = xs, ys
            layer_spans.append((f0, f1, 2 + q))
            note(f0, f1, kind, name, rec, "print")

    def reveal_before(f0, f1, rec, key, pw, ph, region):
        """The upload as uploaded, then the product's own crop of it. The whole wide clip sits on a blurred, darkened
        copy of itself (never a black void); with `region` (the export's crop of the upload, [x0, y0, x1, y1] in upload
        fractions, read from the recording's own edit list) the area outside it dims, its edges light, and the
        picture pushes into it until the product's framing fills the phone: the speaker's face at full size, the same
        framing the export cuts to. Without a region the upload stays whole."""
        n = f1 - f0
        scale = min(W / pw, H / ph)
        cw, ch = pw * scale / W, ph * scale / H
        src = list(rec["src"])
        P.shot([f0, f1], key, F.cover_crop(pw, ph, W / H), src=src, blur=26,
               grade=dict(lift=0, gamma=1.0, gain=0.42, sat=0.7, contrast=1, temp=0, tint=0))
        ok = (isinstance(region, (list, tuple)) and len(region) == 4 and 0 <= region[0] < region[2] <= 1
              and 0 <= region[1] < region[3] <= 1 and (region[2] - region[0]) * (region[3] - region[1]) < 0.9)
        if not ok or n < int(0.9 * FPS):
            P.card([f0, f1], key, [.5 - cw / 2, .5 - ch / 2, .5 + cw / 2, .5 + ch / 2], z=1, crop=[0, 0, 1, 1], src=src)
            return dict(reveal=False)
        rx0, ry0, rx1, ry1 = [float(v) for v in region]
        s_end = max(1.0 / ((rx1 - rx0) * cw), 1.0 / ((ry1 - ry0) * ch))
        u, v = (rx0 + rx1) / 2, (ry0 + ry1) / 2
        k0 = min(int(0.45 * FPS), int(0.3 * n))                  # whole and wide: the raw as it came in
        k1 = k0 + max(min(int(0.7 * FPS), int(0.4 * n)), 6)      # the push into the product's crop
        qs = [smooth(min(max((j - k0) / max(k1 - k0, 1), 0.0), 1.0)) for j in range(n)]
        ss = [s_end ** q for q in qs]
        p0x, p0y = 0.5 + (u - 0.5) * cw, 0.5 + (v - 0.5) * ch
        xs = [(p0x + (0.5 - p0x) * q) - (u - 0.5) * cw * sj for q, sj in zip(qs, ss)]
        ys = [(p0y + (0.5 - p0y) * q) - (v - 0.5) * ch * sj for q, sj in zip(qs, ss)]
        P.card([f0, f1], key, [.5 - cw / 2, .5 - ch / 2, .5 + cw / 2, .5 + ch / 2], z=1, crop=[0, 0, 1, 1], src=src,
               x=[r4(x) for x in xs], y=[r4(y) for y in ys], s=[r4(x) for x in ss])
        fade_in = max(int(0.15 * FPS), 1)
        ops = [min(max((j - int(0.12 * FPS)) / fade_in, 0.0), 1.0) * (1.0 - qs[j]) for j in range(n)]

        def follow(bx0, by0, bx1, by1, c, a, z):
            bu, bv = (bx0 + bx1) / 2, (by0 + by1) / 2
            P.block([f0, f1], [.5 - (bx1 - bx0) * cw / 2, .5 - (by1 - by0) * ch / 2, .5 + (bx1 - bx0) * cw / 2, .5 + (by1 - by0) * ch / 2],
                    c, z=z, op=[r4(a * o) for o in ops], x=[r4(x + (bu - 0.5) * cw * sj) for x, sj in zip(xs, ss)],
                    y=[r4(y + (bv - 0.5) * ch * sj) for y, sj in zip(ys, ss)], s=[r4(x) for x in ss], keep_over_proof=True)

        for box in ((0, 0, rx0, 1), (rx1, 0, 1, 1), (rx0, 0, rx1, ry0), (rx0, ry1, rx1, 1)):
            if box[2] - box[0] > 0.004 and box[3] - box[1] > 0.004:
                follow(*box, "#05070A", 0.62, 2)                   # outside the product's crop: dimmed
        lw, lh = 0.006 / cw, 0.006 / ch
        for box in ((rx0, ry0, rx0 + lw, ry1), (rx1 - lw, ry0, rx1, ry1), (rx0, ry0, rx1, ry0 + lh), (rx0, ry1 - lh, rx1, ry1)):
            follow(*box, "#FFFFFF", 0.92, 3)                       # the crop's edges
        return dict(reveal=True, region=[r4(rx0), r4(ry0), r4(rx1), r4(ry1)], scale_end=r4(s_end), push_f=[f0 + k0, f0 + k1])

    def designed(f0, f1, rec):
        """A designed type card from the line's own display item: the figure, term or date on a plate in the palette's
        accent (colourfulness 20 and more, on every line: a device finish belongs to the archival pictures, so a card on a
        device line keeps the palette and the gate runs over the line's real shots only), the type driven by a scale of
        DESIGNED_SCALE over the shot after the bake bounce, set on balanced lines (card_lines); a picture of its own, never
        another line's photograph."""
        c0, c1 = ("#080808","#080808") if rec.get("tier")=="card" else plate_colours(pal["accent"])
        P.page([f0, f1], c0, c1, grain=0.05)
        text = str(rec.get("big") or rec.get("text") or "")
        text = text.upper() if st["upper"] else text
        vk = f"dsp_card{f0}"
        P.voices[vk] = dict(P.voices["dsp"])
        # Fit the largest animated frame, with room for glyph bearings and
        # the platform rail. The old 80% static width overflowed as it grew.
        max_width = 0.70 * W / (1.0 + DESIGNED_SCALE)
        text_lines, px = card_lines(text, lambda t: P.R.fit_px(vk, t, max_width, float(st["dsp"]["px"]) * 1.6))
        P.voices[vk]["px"] = px
        line_step = float(P.voices[vk]["px"]) * 1.2 / H
        n = f1 - f0
        try:
            _, _, bake_ = F._engines()
            kk = min(int(bake_.BOUNCE["n"]), n)
            ys = [r4(0.44 + float(q)) for q in bake_.bounce(kk, rest=0.0)] + [r4(0.44)] * (n - kk)
            bl = [round(float(q), 3) for q in bake_.bounce_blur(kk)] + [0.0] * (n - kk)
        except Exception:  # noqa: BLE001
            ys, bl = [0.44] * n, [0.0] * n
        sc_ = [r4(1.0 + DESIGNED_SCALE * (1.0 - (1.0 - j / max(n - 1, 1)) ** 2)) for j in range(n)]
        ink_ = pal["ink"]
        cap_height = P.R.cap(vk) * max(sc_) / H
        room = min(min(ys) - cap_height - F.MARK[3] - 0.01, 0.62 - max(ys))
        capacity = max(1, 1 + math.floor(2 * room / line_step))
        spoken = clock.seg_words(rec["pick_line"])[rec.get("word_i", 0):] if rec.get("transcribes_voice") else []
        pages = timed_card_rows(text_lines, capacity, f0, f1, spoken)
        for a, b, page in pages:
            interval = slice(a - f0, b - f0)
            for j, text_line in enumerate(page):
                offset = (j - (len(page) - 1) / 2) * line_step
                center = 0.5
                if max(ys) + offset > 0.55:
                    width = P.R.width(vk, text_line) / W
                    center = min(center, F.RAIL_X - width * (0.5 + DESIGNED_SCALE))
                P.word([a, b], text_line, vk, center, [r4(y + offset) for y in ys[interval]], ink_, 1.0, align="c", z=3,
                       blur=bl[interval], role="big", stroke=dict(w=3.0, c="#0B0A09"), s=sc_[interval])
        if rec.get("small") and rec.get("big"):
            vs = f"dsp_cards{f0}"
            P.voices[vs] = dict(P.voices["dsp"])
            P.voices[vs]["px"] = max(int(P.voices[vk]["px"] * 0.4), 40)
            small = str(rec["small"]).upper() if st["upper"] else str(rec["small"])
            P.word([f0, f1], small, vs, 0.5, [r4(float(y) + 0.075) for y in (ys if isinstance(ys, list) else [ys] * n)], ink_, 1.0, align="c", z=3,
                   blur=bl, role="big", stroke=dict(w=2.0, c="#0B0A09"), s=sc_)
        cards_shown.append((str(rec.get("text") or "").upper() if st["upper"] else str(rec.get("text") or "")))
        # the card's type on the shared type timeline: its frames, its words and the box they fill at full scale
        wide = max((P.R.width(vk, q) for q in text_lines), default=0.0) / W * (1.0 + DESIGNED_SCALE)
        page_height = max((len(page) for _, _, page in pages), default=1)
        half = ((page_height - 1) / 2) * line_step + float(P.voices[vk]["px"]) * (1.0 + DESIGNED_SCALE) / H
        card_type.append((f0, f1, " ".join([text] + ([small] if rec.get("small") and rec.get("big") else [])),
                          [r4(0.5 - wide / 2), r4(0.44 - half), r4(0.5 + wide / 2), r4(0.44 + half * 0.5 + (0.09 if rec.get("small") and rec.get("big") else 0.0))]))
        grounds.append((f0, f1, _hex_tone(c0)))
        P.pictures.append(dict(f=[f0, f1], kind="designed", name=rec.get("role"), path=rec["path"], shows=str(rec.get("text") or text), mode="designed",
                               finish=fin[seg_at(f0)], use=1, source=None, time_range=None, src=None, tier=rec.get("tier") or "designed",
                               line=rec.get("pick_line", seg_at(f0)), spoken_line=seg_at(f0), fallback=rec.get("fallback"), burst=rec.get("burst")))

    def prints(run, paper=False):
        """A run of pictures as prints: each lands tilted, beside and over the one before, and stays to the run's end."""
        if fit_on:
            return prints_moving(run, paper)
        if d.get("require_fit"):
            # a story reel's prints always keep moving: the static print path below is never reached with verdicts required
            raise AssertionError("require_fit: the non-fit print path is never taken")
        r1 = timeline[run[-1]][1]
        hw, hh = PRINT_W / 2, PRINT_W * W / H / 2
        for q, k in enumerate(run):
            f0, f1, kind, name, rec = timeline[k]
            key = keys[rec["path"]]
            mono = is_mono(f0)
            ground(f0, f1, key, kind, rec, mono, paper=paper)
            n, m = f1 - f0, r1 - f1
            cx, cy = PRINT_AT[q % len(PRINT_AT)]
            box = [cx - hw, cy - hh, cx + hw, cy + hh]
            land = [r4(1.0 + 0.10 * (1 - smooth(j / 6.0))) if j < 7 else r4(1.0 + 0.018 * (j - 7) / max(n - 8, 1)) for j in range(n)]
            kw = dict(z=1 + q, rot=PRINT_ROT[q % len(PRINT_ROT)], crop=card_crop(rec, kind, 1.0), radius=0.006,
                      shadow=dict(a=0.62, blur=0.03, dx=0.004, dy=0.014))
            if mono:
                kw["look"] = "mono_silver"
            live = dict(kw, s=land, op=[min(1.0, 0.4 + 0.3 * j) for j in range(n)])
            if kind == "clip":
                live["src"] = list(rec["src"])
            P.card([f0, f1], key, box, **live)
            if m > 0:
                rest = dict(kw, s=land[-1])
                if kind == "clip":
                    rest["src"] = [round(max(rec["src"][1] - 1.0 / FPS, 0.0), 4), round(rec["src"][1], 4)]
                P.card([f1, r1], key, box, **rest)
            layer_spans.append((f0, f1, 2 + q))
            note(f0, f1, kind, name, rec, "print")

    board_k = [0]

    def proof_print(f0, f1, kind, name, rec, key):
        side = 1 if board_k[0] % 2 == 0 else -1
        board_k[0] += 1
        tone = place_proof_print(P, f0, f1, rec, key, cap_y, st.get("paper"), side)
        layer_spans.append((f0, f1, 2))
        note(f0, f1, kind, name, rec, "proof_print")
        grounds[-1] = (f0, f1, tone)

    flashes = []
    full_frame = set(d.get("full_frame_paths") or [])
    whole_frame = set(d.get("whole_frame_paths") or [])
    board = set(d.get("board_paths") or []) - full_frame
    def needs_native(row):
        a, _, kind, name, rec = row
        if kind not in ("photo", "clip") or rec.get("voice"):
            return False
        if (rec.get("identity") or {}).get("clean_crop"):
            return True
        if not sourced:
            return False
        briefs = script["segments"][seg_at(a)].get("see") or []
        aspect = (rec.get("w") or W) / (rec.get("h") or H) / (W / H)
        return (rec.get("identity") or {}).get("meaning_box") or rec.get("keep_full_frame") or rec.get("depicted_name") or rec.get("tier") == "detail" or (abs(aspect - 1) > .05 and any(
            x.get("thing") == name and x.get("keep_full_frame") for x in briefs))

    def fit_collage(run):
        from scene.motion import fit_panel
        from keepout import watermark_zone
        left, top, right, bottom = .035, watermark_zone(W,H)[3]+.025, .965, .83
        end = timeline[run[-1]][1]
        P.page([timeline[run[0]][0],end],"#171B20",grain=.008)
        for position,index in enumerate(run):
            a,b,kind,name,rec = timeline[index]
            identity = rec.get("identity") or {}
            target = identity.get("meaning_box") or [0,0,1,1]
            geo = F.evidence_frame(rec,target,identity.get("clean_crop"))
            y = top+(bottom-top)*position/len(run)
            seat = [left,y,right,top+(bottom-top)*(position+1)/len(run)-.012]
            panel = fit_panel(geo["crop"],(rec["w"],rec["h"]),(W,H),seat)
            P.card([a,end],keys[rec["path"]],panel,z=1,crop=geo["crop"],source_ink=[panel])
            note(a,b,kind,name,rec,"collage")
            P.pictures[-1].update(crop=geo["crop"],panel=panel,meaning_box=target,visible_f=[a,end],
                 meaning_height_px=round(H*(panel[3]-panel[1])*(target[3]-target[1])/(geo["crop"][3]-geo["crop"][1])))
            layer_spans.append((a,end,2))

    sealed = full_frame | board
    board_on, revealed = bool(d.get("board_paths")), set()     # marketing's board: a whole-frame file reveals once
    runs, k = [], 0
    while k < len(timeline):
        i = seg_at(timeline[k][0])
        if fit_on and i in collage and timeline[k][2]=="photo":
            group = []
            for j in range(k,min(k+3,len(timeline))):
                a,b,kind,name,rec = timeline[j]
                if (kind!="photo" or rec.get("depicted_name") or rec.get("document_fact") or
                        rec.get("word_i")!=timeline[k][4].get("word_i") or seg_at(a)!=i):
                    break
                group.append(j)
            if len(group)>=2:
                runs.append(("fit_collage",group))
                k = group[-1]+1
                continue
        if i in collage and not timeline[k][4].get("voice") and timeline[k][2] != "designed" and timeline[k][4]["path"] not in sealed and not needs_native(timeline[k]):
            # a run of prints: consecutive pictures of the collage line, five at most (a pinned voice breaks it)
            run, j = [k], k + 1
            while j < len(timeline) and len(run) < len(PRINT_AT) and seg_at(timeline[j][0]) == i and not timeline[j][4].get("voice") \
                    and timeline[j][2] != "designed" and timeline[j][4]["path"] not in sealed and not needs_native(timeline[j]) \
                    and timeline[j][4].get("word_i") == timeline[k][4].get("word_i"):
                run.append(j)
                j += 1
            if len(run) >= 3:
                runs.append(("prints", run))
                k = run[-1] + 1
                continue
        runs.append(("one", [k]))
        k += 1
    for kind_, run in runs:
        if kind_ == "fit_collage":
            fit_collage(run)
        elif kind_ == "prints":
            prints(run, paper=bool(st.get("paper")))
            f0 = timeline[run[0]][0]
            if st["flash"] == "runs" and (not flashes or f0 - flashes[-1][0] >= 4 * FPS):
                flashes.append((f0, "fill"))
        else:
            f0, f1, kind, name, rec = timeline[run[0]]
            if kind == "clip" and rec["path"] in whole_frame and rec["path"] in revealed and board_on and not rec.get("voice"):
                # a revealed upload shown again (a cut-in, a reframe, a replay) is a print on the board under the
                # captions, never the same wide-then-push reveal again (20 Nov review: one upload file revealed three
                # times running on one line, its captions trimmed away)
                proof_print(f0, f1, kind, name, rec, keys[rec["path"]])
            elif kind == "clip" and rec["path"] in full_frame:
                pw, ph = float(rec.get("w") or W), float(rec.get("h") or H)
                if rec["path"] in whole_frame:
                    reveal_before(f0, f1, rec, keys[rec["path"]], pw, ph, (d.get("whole_frame_crop") or {}).get(rec["path"]))
                    revealed.add(rec["path"])
                else:
                    focus, _ = F.focus_of(rec)
                    crop = F.cover_crop(pw, ph, W / H, focus, (0.5, 0.42))
                    P.shot([f0, f1], keys[rec["path"]], crop, src=list(rec["src"]))
                note(f0, f1, kind, name, rec, "product")
            elif kind == "clip" and rec["path"] in board and not rec.get("voice"):
                proof_print(f0, f1, kind, name, rec, keys[rec["path"]])
            elif kind == "designed":
                designed(f0, f1, rec)
            elif needs_native(timeline[run[0]]):
                native_window(f0, f1, kind, name, rec, keys[rec["path"]])
            elif fit_on and kind == "clip" and rec["path"] in talk_fit and not rec.get("voice") and \
                    (seg_at(f0) not in collage or d.get("collage_any_line")):
                # with collage_any_line a collage line's speaking clip that no print run took keeps the talking rule
                # a person speaking on camera (live action, by the verdict): full frame only on a stretch where the lips are
                # still (measured), else in a window, never as a print outside a collage line
                still = [w for w in ((sup.get("talking") or {}).get(rec["path"]) or {}).get("still") or [] if w[1] - w[0] >= (f1 - f0) / FPS]
                if still:
                    t0 = float(still[0][0])
                    rec = dict(rec, src=[round(t0, 3), round(t0 + (f1 - f0) / FPS, 3)])
                    timeline[run[0]][4] = rec
                    bleed(f0, f1, kind, name, rec, keys[rec["path"]])
                else:
                    window(f0, f1, kind, name, rec, keys[rec["path"]])
            elif kind == "clip" and rec["path"] in talk and not rec.get("voice") and not fit_on:
                prints(run, paper=bool(st.get("paper")))       # a speaking face is never full frame under the narrator
            elif d.get("layout", st["layout"]) == "window" and not rec.get("voice"):
                window(f0, f1, kind, name, rec, keys[rec["path"]])
            else:
                bleed(f0, f1, kind, name, rec, keys[rec["path"]])
        for j in run:
            cut_pts.append(timeline[j][0])
            P.events.append(timeline[j][0])
    # ---- section finishes: the film gate and the scanlines over their sections, under the type
    spans = []
    for f0, f1, kind_, *_ in timeline:
        fz = fin[seg_at(f0)]
        if fz in ("gate", "crt") and kind_ != "designed":          # a designed card keeps its palette: the finish is the archive's
            if spans and spans[-1][2] == fz and spans[-1][1] >= f0 - 1:
                spans[-1][1] = f1
            else:
                spans.append([f0, f1, fz])
    rng_ = __import__("random").Random(1114)
    for f0, f1, fz in spans:
        if f1 - f0 < 6:
            continue
        op = [r4(0.86 + 0.14 * rng_.random()) for _ in range(f1 - f0)] if fz == "gate" else 0.9
        P.card([f0, f1], keys[fz], [0.0, 0.0, 1.0, 1.0], z=40, crop=[0.0, 0.0, 1.0, 1.0], op=op)
    # ---- flash frames: into each turn of the story, and into a change of finish
    beats_at = []
    for i in range(1, nseg):
        b_prev, b_now = script["segments"][i - 1].get("beat"), script["segments"][i].get("beat")
        f = min((c for c in cut_pts if c >= seg_f[i] - 4), default=seg_f[i])
        if b_now != b_prev and b_now in ("turn", "low", "payoff"):
            beats_at.append((f, "neg" if b_now == "low" else "fill"))
        elif fin[i] != fin[i - 1] and (fin[i] or fin[i - 1]):
            beats_at.append((f, "neg" if fin[i] in ("mono", "gate") else "fill"))
    for f, mode in beats_at:
        if all(abs(f - g) >= 3 * FPS for g, _ in flashes):
            flashes.append((f, mode))
    if fit_on:
        # negatives on about one cut in twenty, on the voice's strongest stresses; white frames inside the bursts
        st_at = dict(stress)
        scored = sorted(((max([st_at.get(c + q, 0.0) for q in (-1, 0, 1)]), c) for c in cut_pts if 6 < c < f_end - 8), reverse=True)
        n_neg = max(1, int(0.05 * len(cut_pts)))
        for v, c in scored[:n_neg - n_neg // 2]:
            if v > 0 and all(abs(c - g) >= 2 * FPS for g, _ in flashes):
                flashes.append((c, "neg"))
        # the other half INSIDE a shot, on a stress: 1-2 negative frames, then the same picture returns (the judge's
        # polarity flips; a flash that returns to the frame before it, the way edit_delta and the teardown read one)
        inner = sorted(((v, f) for f, v in stress if v > 0 and any(r[0] + 3 <= f <= r[1] - 4 and r[1] - r[0] >= 8 for r in timeline)
                        and 6 < f < f_end - 8), reverse=True)
        placed = 0
        for v, f in inner:
            if placed >= n_neg // 2:
                break
            if all(abs(f - g) >= 2 * FPS for g, _ in flashes):
                flashes.append((f, "neg_in"))
                placed += 1
        # white frames at the judge's rate (about 0.8 a 10 s), on the strongest stressed cuts left, apart from the rest
        want_w = int(round(WHITE_PER_10S * f_voice_end / FPS / 10)) - sum(1 for _, m in flashes if m == "fill")
        for v, c in scored:
            if want_w <= 0:
                break
            if all(abs(c - g) >= 2 * FPS for g, _ in flashes):
                flashes.append((c, "fill"))
                want_w -= 1
    flashes.sort()
    white = []
    for f0, f1, kind, name, rec in timeline:
        # a glimpse's flash: one white or negative frame where the incoming take plays on after its first frames
        if rec.get("glimpse_flash") and 2 < f0 < f_end - 3 and f1 - f0 >= 3:
            if rec["glimpse_flash"] == "neg":
                P.flash([f0, f0 + 1], mode="neg", a=1.0, z=8)
            else:
                P.flash([f0, f0 + 1], mode="fill", c="#FFFFFF", a=1.0, z=10)
                white.append((f0, f0 + 1))
            P.events.append(f0)
    for f, mode in flashes:
        if 3 < f < f_end - 6:
            if mode == "neg_in":
                P.flash([f, f + 1 + (f % 2)], mode="neg", a=1.0, z=8)
            elif mode == "neg":
                P.flash([f, f + 2], mode="neg", a=1.0, z=8)
            elif fit_on:
                n_w = 2 if (f, mode) in beats_at else 1          # a white frame, 1-2 frames at full strength (the judge's)
                P.flash([f, f + n_w], mode="fill", c="#FFFFFF", a=1.0, z=10)
                white.append((f, f + n_w))
            else:
                P.flash([f, f + 3], mode="fill", c="#FFFFFF", a=[0.8, 0.4, 0.12], z=8)
            P.events.append(f)
    ct = script.get("colour_turn")
    turn_ramp = None
    if isinstance(ct, int) and 0 < ct < nseg and any(fin[:ct]):
        # the turn is seen: its first shot comes up from black and white to the look's colour over seven frames
        f = min((c for c in cut_pts if c >= seg_f[ct] - 4), default=seg_f[ct])
        if f < f_end - 8:
            P.flash([f, f + 7], mode="mono", a=[r4(1.0 - q / 6.0) for q in range(7)], z=2)
            turn_ramp = f
    # ---- display words, then the captions at one seat
    sc = json.loads(json.dumps(script))
    if st["upper"]:
        for s in sc["segments"]:
            s["show"] = [(dict(x, text=str(x.get("text") or "").upper(), **{k: str(x[k]).upper() for k in ("big", "small") if x.get(k)})
                          if isinstance(x, dict) else str(x).upper()) for x in s.get("show") or []]
    dropped, supers = [], []
    shown = F.display_words(P, clock, sc, "dsp", cap_y + 0.012, f_voice_end, skip_text=tuple(cards_shown), ink=pal["ink"], accent=pal["accent"],
                            gap_s=1.8, hold_s=1.05, px_max=float(st["dsp"]["px"]) * 1.25, dropped=dropped,
                            exhibits=[(a, b) for a, b, _, _, rec in timeline if rec.get("tier") == "exhibit"],
                            roles_skip=("name",) if fit_on else (), anchored_only=fit_on, cap_floor_px=CAP_FLOOR_PX if fit_on else None) \
        if d.get("display", True) else []
    if fit_on and d.get("display", True):
        supers = name_supers(P, clock, sc, timeline, st, pal, f_voice_end, shown, dropped, cards=card_type, bound=True)
    lines = F.caption_build(P, clock, "cap", cap_y, f_end=f_voice_end + 8, hold=[(a - 1, b) for a, b, _ in (shown + supers if sourced else shown)] +
                            [(a, b) for a, b, _, _, r in timeline if r.get("depicted_name") or r.get("transcribes_voice")], z=5,
                            script=sc if fit_on else None, ink_lag_s=CAPTION_LAG_S if fit_on else None)
    # The transcription has its own light paper throughout. Ink a caption on
    # that paper directly when its entire span lies on the document.
    paper = [(a, b) for a, b, _, _, rec in timeline if rec.get("tier") == "exhibit"]
    for it in P.items if paper else ():
        if it.get("role") == "cap" and any(a <= it["f"][0] and it["f"][1] <= b for a, b in paper):
            it["ink"] = "#211C17"
            it.pop("stroke", None)
    # Bright archive drawings and white transition flashes need the caption
    # seat protected after the flashes, just before the screen-plane type.
    def tone_at(f):
        # the brightest picture under the caption at frame f (a layered print counts); unknown counts as bright
        ts = [t for a, b, t in grounds if a <= f < b]
        if not ts or any(t is None for t in ts):
            return None
        return max(ts)
    caption_pool(P, f_end, cap_y, float(d.get("pool", 0.70)), holes=white if fit_on else (), tone_at=tone_at)
    pay = story_beat(script, "payoff")
    turn_f = min((c for c in cut_pts if c >= seg_f[pay] - 4), default=seg_f[pay]) if pay is not None else None
    turn_by = "payoff" if turn_f is not None else None
    film = dict(grain=float(st["grain"]), vignette=float(st["vignette"]), over_type=False, grade=dict(lift=0, gamma=1, gain=1, sat=1, contrast=1, temp=0, tint=0))
    l1 = P.done(sup.get("sid", "wf3"), f_end, int(d.get("seed", 1114)), film)
    # the story's setback, turn and payoff on the film's clock: the sound design gives the landing at each its accent
    # (worker/score/sound.plan_sounds, the scene's sound_beats)
    l1["sound_beats"] = [dict(f=int(seg_f[i]), role=role) for role in ("setback", "turn", "payoff")
                         for i in [story_beat(script, role)] if i is not None and 0 < i < nseg]
    if sourced:
        # The builder's fallback if direction is unavailable: the writer's payoff
        # figure actually appearing on screen. A later Director score owns its cues.
        l1["picture_bound_sound"] = True
        l1["story_cues"] = []
        for a, b, text in shown:
            seg = sc["segments"][seg_at(a)]
            if seg_at(a) != pay or not any(isinstance(x, dict) and x.get("role") == "figure"
                                                      and x.get("text") == text for x in seg.get("show") or []):
                continue
            landed = next((it for it in l1["items"] if it["k"] == "word" and it["f"][0] == a and
                           it.get("display_text", it["t"]) == text), None)
            if landed:
                l1["story_cues"].append(dict(f=a, beat=seg_at(a), role="figure", sound="tick",
                                             partner=dict(text=landed["t"]), why="The spoken figure appears."))
    secs = f_voice_end / FPS
    np10 = len({picture_key(p) for p in P.pictures}) / max(secs, 1) * 10     # prints and windows count; a card by its text
    takes = take_stats(P.pictures, footage)            # a measure on every cut, cut_story's too (WF2)
    lands = F.landings_shown(l1)                       # a recorded export's own pictures and titles landing inside its shots
    if lands:
        takes["landings_shown"] = sum(1 for e in lands if e["kind"] == "card")
    span = d.get("turn_span_s")                        # the caller's payoff on the film's clock (marketing: the after)
    if span:
        a_f, b_f = int(round(float(span[0]) * FPS)), int(round(float(span[1]) * FPS))
        hit = sorted(e["f"] for e in lands if e["kind"] == "card" and a_f - 2 <= e["f"] < b_f)
        # the drop lands on the payoff's first picture landing; without one, on the payoff's arrival
        turn_f, turn_by = (hit[0], "landing") if hit else (min((c for c in cut_pts if c >= a_f - 4), default=a_f), "span")
    if fit_on:
        # a picture is new only by distinct take; a picture the played export lands over its speaker is a new picture
        np10 = (takes["new_pictures_10s_n"] + takes.get("landings_shown", 0)) / max(secs, 1) * 10
        d = dict(d, band=dict(d.get("band") or {}, punch_first=True, ease_min_s=0.4, moves_per_10s=MOVES_PER_10S),
                 film_vignette=d.get("film_vignette", FILM_VIGNETTE_FIT))
    l1 = F.engines_finish(l1, sup, stress, drive_ids, meta, dict(d, look_pictures=look_pics), turn_f=turn_f, mono=mono_spans,
                          clear=[0.10, cap_y - 0.085, 0.90, cap_y + 0.02],
                          spoken=[(w["t0"] - LEAD_F / FPS, w["t1"] - LEAD_F / FPS) for w in clock.words], np10=np10)
    for it in l1["items"]:                  # the driven grounds keep their blur (the driver carries none of its own)
        if it.get("k") == "shot" and str(it["id"]).split(".")[0] in ground_blur:
            it["blur"] = ground_blur[str(it["id"]).split(".")[0]]
    changes = sorted({it["f"][0] for it in l1["items"] if it["k"] == "shot"})
    for s_ in l1.get("sound") or []:
        P.events.append(int(s_["event_f"]))
    secs = f_voice_end / FPS
    photo_uses = {}
    for p in P.pictures:
        if p["kind"] == "photo":
            photo_uses[p["path"]] = photo_uses.get(p["path"], 0) + 1
    new_pics = len({picture_key(p) for p in P.pictures})
    layered = sum(b - a for a, b, n in layer_spans if n >= 3)
    look_f = sorted({0, 12, 40, *[c + 5 for c in cut_pts[::3]], *[a + 10 for a, _, _ in shown], *([turn_f + 10] if turn_f is not None else []), f_end - 3})
    beats = dict(dur_f=f_end, voice_f=[LEAD_F, f_voice_end], cuts=sorted(set(cut_pts)), changes=changes,
                 events=sorted(set(P.events) | set(cut_pts) | set(changes)),
                 pictures=P.pictures, on_screen=P.shown, caption_y=cap_y, caption_lines=lines, display=[dict(f=[a, b], text=t) for a, b, t in shown],
                 turn_f=turn_f, turn_by=turn_by, close=closed_on, pace=l1.get("pace"), style=style_id, layout=d.get("layout", st["layout"]),
                 measured={**dict(new_pictures_10s=round(new_pics / max(secs, 1) * 10, 2), base_shots=len(timeline),
                               median_shot_s=round(sorted(r[1] - r[0] for r in timeline)[len(timeline) // 2] / FPS, 2) if timeline else None,
                               photo_most_uses=max(photo_uses.values()) if photo_uses else 0,
                               collage_lines=sorted(collage), layered_3plus_share=round(layered / max(f_voice_end, 1), 3),
                               flashes=len(flashes), finishes={s: sum(1 for x in fin if x == s) for s in ("mono", "gate", "crt", None) if any(x == s for x in fin)},
                               talking_clips=len(talk), talking_as_prints=sum(1 for p in P.pictures if p["path"] in talk and p["mode"] == "print"),
                               talking_full_frame=sum(1 for p in P.pictures if p["path"] in talk and p["mode"] != "print"), display_words=len(shown)),
                           "cutter": cutter, "repeat_share": takes["repeat_share"], "take_stats": takes,
                           **(fit_measures(P.pictures, timeline, sp, takes, secs, fin, seg_len, device_share, talk_fit, collage, seg_at,
                                           supers, dropped, turn_ramp, white, flashes, f_voice_end) if fit_on else {}),
                           **(dict(intrinsic_grey_share=intrinsic, caption_lag_f=list(getattr(P, "cap_lags", []) or []),
                                   **motion_of(l1, P.pictures)) if fit_on else {})},
                 display_dropped=[x for x in dropped if not _as_card(x, cards_shown)] if fit_on else None,
                 display_as_card=[x["text"] for x in dropped if _as_card(x, cards_shown)] if fit_on else None,
                 sound_design={k: v for k, v in (l1.get("sound_design") or {}).items() if k != "dropped"},
                 look=[f for f in look_f if 0 <= f < f_end])
    return l1, beats


CLOSE_MIN_F = 30           # the closing picture holds at least a second before the brand's end card
CLOSE_MAX_F = 45           # and takes at most the last 1.5 s of a long card (the card keeps its phrase's words before it)


def close_on_moving(timeline, min_f=CLOSE_MIN_F):
    """The film closes on a moving picture, then the brand's end card: the opening's picture again (a callback, the
    loop the references close on), as live footage when it is a clip and pushed in its window when it is a
    photograph. It takes over the card that ends the timeline (a phrase with no picture of its own printed as a card:
    the Walkman's last 1.1 s was a static "WENT WITH YOU." in rounds 3 and 4), and when it holds less than min_f, the
    stand-in cards and stills just before it too (never a clip, a pinned voice, a designed figure or reveal, or the
    opening itself). The words it printed stay on the captions. A film that already ends on a picture keeps it; a film
    with no picture to call back keeps its card. Returns (timeline, the close's record or None)."""
    def stand_in(row):                    # a card printed for a phrase with no picture of its own, or a still
        return (row[2] == "designed" and row[4].get("tier") == "missing") or (row[2] == "photo" and not row[4].get("voice"))
    if not timeline or timeline[-1][2] != "designed" or not stand_in(timeline[-1]):
        return timeline, None
    opening = next((k for k, r in enumerate(timeline) if r[2] in ("clip", "photo") and not r[4].get("voice")
                    and r[4].get("path")), None)
    if opening is None or opening >= len(timeline) - 1:
        return timeline, None
    k = len(timeline) - 1                 # the last card, and the stand-ins before it only as far as a second needs
    while k - 1 > opening and timeline[-1][1] - timeline[k][0] < min_f and stand_in(timeline[k - 1]):
        k -= 1
    a, b = timeline[k][0], timeline[-1][1]
    keep = []
    if k == len(timeline) - 1 and b - a > CLOSE_MAX_F + int(round(DESIGNED_MIN_S * FPS)):
        # a long last card keeps its words for most of its phrase and gives the close its last CLOSE_MAX_F
        a = b - CLOSE_MAX_F
        keep = [[timeline[k][0], a] + list(timeline[k][2:])]
    _f0, _f1, kind, name, first = timeline[opening]
    last = timeline[-1][4]
    rec = dict(first, tier="callback", use=2, close_callback=True, pick_line=last.get("pick_line", first.get("pick_line")),
               word_i=last.get("word_i", first.get("word_i")), passages=[])
    for key in ("phrase_spans", "depicted_name", "document_fact", "transcribes_voice", "fallback", "text"):
        rec.pop(key, None)
    if kind == "clip" and first.get("src"):
        n_s = (b - a) / FPS
        s0 = float(first["src"][0])
        end = float(first["seconds"]) if first.get("seconds") else None
        lo, hi = (first.get("take") or [s0, max(float(first["src"][1]), s0 + n_s)])[:2]
        if end is not None:
            hi = min(float(hi), end)                   # never past the clip's own end
        start = s0 if s0 + n_s <= float(hi) else max(float(lo), float(hi) - n_s)
        rec["src"] = [round(start, 3), round(min(float(hi), start + n_s), 3)]
    out = [list(r) for r in timeline[:k]] + keep + [[a, b, kind, name, rec]]
    return out, dict(f=[a, b], took=[r[4].get("path") for r in timeline[k:]], picture=first.get("path"), kind=kind)


BEAT_ROLES = {"low": "setback", "turn": "turn", "payoff": "payoff", "hook": "hook", "close": "meaning"}


def story_beat(script, role):
    """The segment a story beat falls on: the beat sheet's own index (script["beats"][role]: hook, setback, turn,
    payoff, meaning, coda), else the first segment whose writer's beat names it (older scripts: "low" is the setback,
    "close" the meaning line). None when the story names none. (A beat-sheet script marks its payoff only in its
    beats: the Walkman's payoff segment is a "close" segment, so reading the segments alone gave its sound and its
    music no payoff in round 4.)"""
    segs = script.get("segments") or []
    i = (script.get("beats") or {}).get(role)
    if type(i) is int and 0 <= i < len(segs):
        return i
    return next((k for k, s_ in enumerate(segs) if BEAT_ROLES.get(s_.get("beat")) == role), None)


def builder(style_id):
    def b(script, sup, direction=None):
        return build(script, sup, style_id, direction)
    return b

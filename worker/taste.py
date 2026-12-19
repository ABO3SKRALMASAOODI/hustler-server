"""The editorial critic: deterministic taste checks over a finished EDL.

Round 52. Every audit that already existed asks "is this edit CORRECT?" — no
mid-word boundary, no repeated phrase, captions that actually have words to
burn. Nothing asked "is this edit any GOOD?", and a day of real customer
transcripts is what that costs: a preacher's reel, a Valorant montage, a plant
timelapse, a soda taste-test and a gym reel all came back with the SAME edit —
cinematic grade, vignette, 1s fade in from black, punch zooms on the loudest
words, dip-to-black at the cuts, music ducked, -14 LUFS. Two of those briefs
said in writing "no black screens at the start" and got a fade from black
anyway. That is not a model that lacks capability; it is a model with no taste
and nothing telling it so.

So this module is the reviewer for craft, in the same shape as audit.py: pure
functions over plain data, no LLM, no network, no I/O. render_preview stamps
the findings into the tool result, exactly like the mid-word and repetition
audits. A finding is advisory evidence, never a hard block — the user's own
instruction and the editor's judgment win, and every finding says what to do
instead in one clause so it can be fixed, investigated, or deliberately kept.

Each check earns its place by having actually shipped as a defect:

  * fade-in from black on a short-form vertical  (3 real edits, 2 of which
    explicitly forbade it in the brief)
  * a punch zoom landing at 0.3s / 0.8s / 1.0s — a shove, not an emphasis
  * 45 whip transitions through one continuous shot (round 48) and its
    sequel, 10 whips on jump cuts inside one talking-head take
  * 9 slurp sound effects the user removed as mistimed, placed one per sip
  * "cinematic" grade (crushed, desaturated) on a bright kitchen taste-test
  * captions burned into the bottom 6% of a 9:16 frame, i.e. under the
    TikTok/Reels UI
  * a 4:50 "reel"
  * every zoom identical: same 35%, same mode, five times

Round 2026-10 (premium motion). Findings here are ADVISORY craft notes: they
are shown in the render result labelled "advisory: keep if intentional" and
never become blocking verification findings, repair loops or an export gate.
The density limits are per FORMAT: a vertical/square reel of REEL_MAX_S or
less is measured against premium short-form references (type and graphics
changing every few seconds, a whoosh layered into an impact, a hook punch
at 0s allowed), not against long-form restraint. The guards that caught real
failures stay: transitions on every jump cut, identical-zoom repetition,
fade from black on a reel, captions under the platform UI band.

Owner, Oct 10 2026: ZOOMS AND SOUND EFFECTS ARE OPTIONAL, NEVER RULES. No
finding here counts a missing zoom or a missing sound as a defect or asks
for one; a bare jump cut is named (jump_cut_report) only when the speaker
visibly jumps across it, it sits in the hook, a graphic change sits within
reach of it or a step on it is too small to read as a cut — and then with
options (leave it, a graphic change on it, B-roll, restore or re-cut the
join, a framing step), never a prescribed zoom.

Sound placement (Oct 10 2026, sfx_placement): a talking short carries at
most 1-2 sounds and no reflexive opening whoosh, and a sound with no visual
event at its hit, a bright sound on a payoff word's onset or a literal sound
pun is named — always to thin or move, never to add.
"""

import re

import sfx_placement
import sound_library
from timeline import program_blocks, transition_junctions

# What counts as short-form: a vertical or square output, which on every
# platform that takes one is a feed video watched thumb-down and muted.
SHORT_FORM_MAX_S = 180.0

# Platform chrome eats the bottom of a vertical frame (caption text, the
# username, the action rail). Anything burned below this is under the UI.
VERTICAL_UNSAFE_BOTTOM_FRAC = 0.13

# One zoom per this many seconds of programme is already a lot. Past it the
# picture never sits still and nothing reads as emphasis any more.
ZOOM_MIN_SPACING_S = 6.0
ZOOM_PER_S = 11.0
# A zoom that lands before the viewer has seen the shot is a shove.
ZOOM_MIN_START_S = 1.2

# Jump-cut coverage (cut hygiene, Oct 2026). A jump cut inside one take reads
# as an edit only when the framing changes across it: a step of the scale or
# a move of the crop. The judged showcase shorts left cuts bare, "covered"
# them with 5% punches that read as the same frame with the head popping,
# and (round 4) with 7.4% card steps that still read as a stutter, not a
# cut: a step counts from 10% (jump_cut_report.STUTTER_STEP).
JUMP_CUT_MIN_SCALE = 0.10
# Viewport centre travel (fraction of the frame) that reads as a reframe.
JUMP_CUT_MIN_SHIFT = 0.08
# A crop aim moving this much (source fractions) is a new framing.
JUMP_CUT_MIN_AIM = 0.03
# A framing step written by the optional conceal_jump_cuts (cut_steps.py)
# counts as a framing change on its cut from this size.
CUT_STEP_MIN = 0.10
# Cuts named one by one in the jump-cut note; the rest are counted.
JUMP_CUT_LIST = 5
# The step a row's `fix` measures against: the references' tight-camera step.
JUMP_CUT_FIX_STRENGTH = 0.12
# Owner, Oct 10 2026: zooms are optional, never a rule — a bare jump cut is
# the accepted grammar of a talking-head short and is never a defect. A cut
# is JARRING (conceal_jump_cuts' pick; the jump-cut report also reads the
# picture change across it) when the speaker's head measurably jumps across
# it — the face centre travels at least
# JUMP_CUT_JAR_SHIFT of the face's width (height for a vertical move) —
# measured on the frames either side of the cut (a caller's ``measure``) or
# on the index's face samples within JUMP_CUT_FACE_NEAR_S of it in the same
# take. With no face evidence a cut is never reported. On the showcase
# sources a steady head across a cut measured 0.02-0.25 face widths
# (detector jitter plus a small lean) and the one visible head jump (Jobs,
# 1758.6 -> 1762.0 s) about 0.5.
JUMP_CUT_JAR_SHIFT = 0.3
JUMP_CUT_FACE_NEAR_S = 0.6
# At most this many cuts are measured on real frames per pass (two frames
# each), longest skipped source first: a long skip is where a head moves.
JUMP_CUT_MEASURE_MAX = 10
# Framing x zoom never enlarges the source past this (agent_tools caps zoom
# writes there): below a 10% step of room a punch cannot cover a cut.
_ZOOM_UPSCALE_MAX = 3.0

SFX_PER_S = 8.0
SFX_MIN_SPACING_S = 0.35
# The same sound twice inside this window reads as a pattern, not an accent
# (owner policy: never the same sound twice within ~3 s).
SFX_REPEAT_S = 3.0

# Programme seconds per junction effect, below which transitions stop marking
# anything and become the thing being watched. Defined HERE and imported by
# agent_tools (which already imports this module), so the sentence
# set_transitions prints and the sentence this audit prints cannot disagree
# about what "too often" means. 5s is deliberately permissive — a hype
# montage lives at the fast end — and the real defect it catches sat at 3.3s.
TRANSITION_MIN_SPACING_S = 5.0

# EVERY attention-grabbing device counted together, per programme second.
# 'scene' scope bounds transitions correctly and bounds nothing else: the
# edit that produced this check had 9 transitions + 3 zooms + 3 stylize
# windows + 5 sfx over 30 seconds — 20 devices, one every 1.5s — while every
# individual rule was either satisfied or only mildly over. Users do not
# experience the categories separately; they experience the rate.
DEVICE_MIN_SPACING_S = 2.5

# More than this many whole-programme finishing effects and the footage is
# wearing the look rather than the look serving the footage.
MAX_GLOBAL_STYLIZE = 2

# The same bound, applied to an INSTANT instead of to the whole programme.
# DEVICE_MIN_SPACING_S divides devices by RUNTIME, so anything fired at the
# same moment averages itself away: a real user asked for six things on a
# 17.7s clip and got flash + shake + glow inside ONE 0.7-second window, with
# fifteen untouched seconds around it. Five devices over 17.7s reads as "one
# every 3.5s", every category rule passed, and what shipped was one moment
# that detonates and a video that is otherwise raw. Asking for six devices is
# asking for six MOMENTS — a pile is what a user means by "it did everything
# at once".
MAX_SIMULTANEOUS_DEVICES = 2

# Speech that starts later than this into the programme is a cold open the
# viewer did not ask for.
HOOK_DEAD_AIR_S = 1.5

# ── the premium reel profile (Oct 2026) ─────────────────────────────────
# The limits above were tuned against long-form restraint, and on a reel they
# fired on exactly what the owner's premium references do: a simulated 45s
# podcast reel with 10 eased, aimed zooms, 13 purposeful SFX, one whip and a
# flash+shake hit got seven findings ("restraint is the look") and could not
# ship. Frame-level measurement of 28 reference reels: something visual
# changes every 0.3-0.6s, framing alternates on sentence turns every 2-5s, a
# hook pattern interrupt lands in the first 0.1-0.6s, and SFX are layered
# (whoosh pre-rolled into an impact, sub under a hit). A vertical or square
# output of REEL_MAX_S or less is judged against THAT density. 120s matches
# the podcast_reel editorial contract, so the contract and the audit agree.
REEL_MAX_S = 120.0
# Owner, Oct 10 2026: zooms are optional, never a rule; a handful of earned
# moves in a 30-45 s short, or none. Past one every ~6 s the camera itself
# becomes the thing being watched ("childish").
REEL_ZOOM_PER_S = 6.0           # flag past one camera move every ~6s
REEL_ZOOM_MIN_SPACING_S = 1.5   # two pushes closer than this fight
REEL_ZOOM_MIN_START_S = 0.0     # a punched-in hook at 0s is a device
# Owner policy: sound like a professional editor, never "whoosh wars" — at
# most about one sound EVENT every 4-5 s (a layered stack is one event).
REEL_SFX_PER_S = 4.5
REEL_DEVICE_MIN_SPACING_S = 0.8
REEL_MAX_SIMULTANEOUS_DEVICES = 4   # punch + flash + shake + zoom = one hit

# Two sounds closer than SFX_MIN_SPACING_S are a muddy flam only when they
# play the SAME role. Different roles are a designed layer (a whoosh whose
# peak lands on an impact, a sub drop under a hit); sounds within this window
# of each other are one stacked hit rather than two mistimed ones.
SFX_LAYER_WINDOW_S = 0.05

_AGGRESSIVE_STYLIZE = ("flash", "chromatic", "vhs", "shake", "glitch")

# Role vocabulary for a sound, matched against its storage key (kit sounds
# are stored as ``kit-<kind>-<fingerprint>.wav``) and then its purpose. Order
# matters: a sub drop is not a generic hit, a riser is not a whoosh.
_SFX_ROLES = (
    ("riser", ("riser", "rise", "build", "buildup", "swell", "tension")),
    ("sub", ("sub", "subdrop", "bass", "808")),
    ("whoosh", ("whoosh", "woosh", "swoosh", "swish", "swipe", "swoop",
                "passby", "transition")),
    ("hit", ("impact", "hit", "boom", "thud", "kick", "slam", "punch",
             "stomp", "bang", "drum")),
    ("ui", ("pop", "click", "tick", "typing", "keyboard", "tap", "bubble",
            "blip", "typewriter")),
    ("tone", ("ding", "chime", "bell", "notification", "coin", "cash",
              "ping", "sparkle", "shimmer")),
    ("glitch", ("glitch", "static", "digital", "error")),
    ("shutter", ("shutter", "camera", "photo")),
    ("scratch", ("scratch", "rewind")),
)


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def sfx_time(item):
    """Program second a sound effect lands: an approved library recording
    starts early so its peak HITS then (sound_library.hit_at); any other
    sound lands where it starts. Spacing and flams are heard at the hit."""
    try:
        return sound_library.hit_at(item)
    except (TypeError, ValueError):
        return _num(item.get("at"))


def _role_in(text):
    words = set(re.split(r"[^a-z0-9]+", str(text or "").lower()))
    for role, vocabulary in _SFX_ROLES:
        if words.intersection(vocabulary):
            return role
    return None


def sfx_role(item):
    """Coarse sound-design role of one SFX item, or None when unknowable.

    The storage key wins (kit sounds carry their kind in the key); the
    authored purpose is the fallback for web/library sounds."""
    return (_role_in(item.get("storage_key"))
            or _role_in(item.get("purpose")))


def sfx_owner(item):
    """The motion graphic that owns this sound cue ('mg_<id>_sfxN'), or None.

    A motion graphic's cue stack is part of ONE designed moment: it moves
    and dies with its graphic, so it is judged as that graphic's sound, not
    as N independent accents."""
    sid = str(item.get("id") or "")
    if sid.startswith("mg_") and "_sfx" in sid:
        return sid.rsplit("_sfx", 1)[0]
    return None


def sfx_muddy_pair(a, b):
    """True when two SFX land as one mistimed flam rather than a designed
    layer. Only meaningful for sounds closer than SFX_MIN_SPACING_S."""
    gap = abs(sfx_time(b) - sfx_time(a))
    if gap >= SFX_MIN_SPACING_S:
        return False
    owner = sfx_owner(a)
    if owner and owner == sfx_owner(b):
        return False
    if gap <= SFX_LAYER_WINDOW_S:
        # Stacked on one instant: one thicker hit. Only the SAME file fired
        # twice is an accident rather than a layer.
        return bool(a.get("storage_key")) and \
            a.get("storage_key") == b.get("storage_key")
    ra, rb = sfx_role(a), sfx_role(b)
    return not (ra and rb and ra != rb)


def sfx_clash(a, b):
    """Why two sounds closer than SFX_MIN_SPACING_S read as one muddy flam
    (see sfx_muddy_pair), worded from what is actually known about them."""
    if a.get("storage_key") and a.get("storage_key") == b.get("storage_key"):
        return "fire the same sound file twice"
    ra, rb = sfx_role(a), sfx_role(b)
    if ra and ra == rb:
        return f"play the same role ({ra})"
    return ("have no distinguishable role (name each sound's role in its "
            "purpose, e.g. whoosh vs impact)")


def sfx_events(sfx):
    """Sound EVENTS in program order: a motion graphic's owned cue stack, or
    a layered stack (different roles / one instant), counts once.

    A layered stack is bounded to ONE instant: every layer lands within
    SFX_MIN_SPACING_S of the stack's FIRST sound and clashes with none of
    its layers. Chaining from the last sound instead let a carpet of
    alternating whoosh/impact cues every 0.3s count as a single event."""
    events = []
    for item in sorted(sfx or [], key=sfx_time):
        if events:
            event = events[-1]
            owner = sfx_owner(item)
            same_owner = owner and any(sfx_owner(x) == owner for x in event)
            loose = [x for x in event if not (owner and sfx_owner(x) == owner)]
            layered = (bool(loose)
                       and sfx_time(item) - sfx_time(loose[0])
                       < SFX_MIN_SPACING_S
                       and not any(sfx_muddy_pair(x, item) for x in loose))
            if same_owner or layered:
                event.append(item)
                continue
        events.append([item])
    return events



def _sound_file(item):
    """The recording a cue plays: its library id, else its storage key."""
    try:
        sid = sound_library.id_for_key(item.get("storage_key"))
    except Exception:  # noqa: BLE001
        sid = None
    return sid or str(item.get("storage_key") or "") or None


def _music_union_end(music, out_dur):
    """Where the film's music ends: the end of the union of every audible
    track (the last one to stop). None when no track plays."""
    ends = []
    for m in music or []:
        if not isinstance(m, dict) or m.get("mute") is True:
            continue
        a, b = max(0.0, _num(m.get("start"), 0.0)), _num(m.get("end"), out_dur)
        if b > a:
            ends.append(b)
    return max(ends) if ends else None


def _sfx_repeats(sfx):
    """[(a, b)] pairs of the SAME recording hitting within SFX_REPEAT_S of
    each other, outside one motion graphic's own cue stack."""
    out, last = [], {}
    for item in sorted(sfx or [], key=sfx_time):
        key = _sound_file(item)
        if not key:
            continue
        prev = last.get(key)
        if prev is not None and sfx_time(item) - sfx_time(prev) < SFX_REPEAT_S \
                and not (sfx_owner(prev) and sfx_owner(prev) == sfx_owner(item)):
            out.append((prev, item))
        last[key] = item
    return out


# How many per-sound placement notes one critique carries (the budget note
# comes first); the rest are in audit_audio_mix.
SFX_PLACEMENT_NOTES = 3
_SFX_NOTE_ORDER = ("on_payoff_word", "literal_pun", "no_visual_partner",
                   "opening_whoosh")


def _sfx_placement_notes(edl, index):
    """sfx_placement's findings as critique lines: the talking-short budget,
    then the worst per-sound notes. Like the other sound findings here they
    do not depend on how the request was phrased (round 55): whether a sound
    serves the cut is an editorial judgment, and every note is advisory."""
    try:
        got = sfx_placement.check_edl(edl, index)
    except Exception:          # noqa: BLE001
        return []
    out = [got["budget"]["message"]] if got.get("budget") else []
    rows = []
    for it in edl.get("sfx") or []:
        for f in got["items"].get(it.get("id")) or []:
            rows.append((_SFX_NOTE_ORDER.index(f["code"])
                         if f["code"] in _SFX_NOTE_ORDER else 9,
                         f.get("at") or 0.0, f["message"]))
    out += [m for _o, _t, m in sorted(rows)[:SFX_PLACEMENT_NOTES]]
    return out


def density_limits(fmt):
    """The device-density limits for this format (see REEL_* above)."""
    reel = fmt.get("reel")
    if reel is None:
        reel = bool((fmt.get("vertical") or fmt.get("square"))
                    and 0 < _num(fmt.get("duration")) <= REEL_MAX_S)
    if reel:
        return {"profile": "reel", "zoom_per_s": REEL_ZOOM_PER_S,
                "zoom_min_spacing_s": REEL_ZOOM_MIN_SPACING_S,
                "zoom_min_start_s": REEL_ZOOM_MIN_START_S,
                "sfx_per_s": REEL_SFX_PER_S,
                "device_min_spacing_s": REEL_DEVICE_MIN_SPACING_S,
                "max_simultaneous": REEL_MAX_SIMULTANEOUS_DEVICES}
    return {"profile": "default", "zoom_per_s": ZOOM_PER_S,
            "zoom_min_spacing_s": ZOOM_MIN_SPACING_S,
            "zoom_min_start_s": ZOOM_MIN_START_S,
            "sfx_per_s": SFX_PER_S,
            "device_min_spacing_s": DEVICE_MIN_SPACING_S,
            "max_simultaneous": MAX_SIMULTANEOUS_DEVICES}


def _motion_moments(edl, out_dur):
    """EDL.motion items that are MOMENTS (a title, card, counter, sticker),
    not a whole-programme layer such as a browser caption track or texture."""
    out = []
    for item in edl.get("motion") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("template") or "").startswith("caption"):
            continue
        try:
            import motion_templates
            if motion_templates.persistent(item):
                continue                # the standing headline band is layout
        except Exception:
            pass
        start, end = _num(item.get("start")), _num(item.get("end"))
        if out_dur > 0 and end - start >= 0.8 * out_dur:
            continue
        out.append(item)
    return out


def _separate_authored_text(a, b, duration, play_res):
    """Explicit, non-intersecting labels can form one designed composition.

    Count alone cannot judge a diagram, metric or two-colour lockup. Reuse
    the renderer's text bounds for pinned text, including its translation
    and scale envelope while both are visible. Rotation needs rendered review.
    A phrase settling by a few pixels is not a pile of competing title cards.
    """
    if not all(t.get("x") is not None and t.get("y") is not None for t in (a, b)):
        return False
    from graphics import _compile_item, _overlaps
    from schemas import anim_bounds, anim_value
    overlap_start = max(_num(a.get("start")), _num(b.get("start")))
    overlap_end = min(_num(a.get("end")), _num(b.get("end")))
    if overlap_end <= overlap_start:
        return True
    bounds = []
    for t in (a, b):
        motion = t.get("motion") or {}
        if motion.get("rotation"):
            return False
        layout = dict(t)
        def window_bounds(curve):
            if not isinstance(curve, list):
                return anim_bounds(curve)
            start = overlap_start - _num(t.get("start"))
            end = overlap_end - _num(t.get("start"))
            times = [start, end] + [
                _num(k.get("t")) for k in curve
                if start < _num(k.get("t")) < end]
            values = [anim_value(curve, at) for at in times]
            return min(values), max(values)
        if motion.get("scale"):
            layout["size_scale"] = _num(t.get("size_scale"), 1) * max(
                0.05, window_bounds(motion["scale"])[1])
        box = _compile_item(layout, duration, play_res,
                            size_scale_bounds=(0.02, 12.0) if motion
                            else (0.4, 3.0))
        if not box:
            return False
        for axis, low_edge, high_edge, dimension in (
                ("x", "left", "right", play_res[0]),
                ("y", "top", "bottom", play_res[1])):
            if motion.get(axis) is not None:
                lo, hi = window_bounds(motion[axis])
                base = box[f"base_{axis}_frac"]
                box[low_edge] += (lo-base)*dimension - 1
                box[high_edge] += (hi-base)*dimension + 1
        bounds.append(box)
    return bool(all(bounds) and not _overlaps(*bounds))


def _densest_moment(items):
    """The instant covered by the most WINDOWED devices, as
    (start, end, [labels]) — or None when nothing overlaps anything.

    `items` are (start, end, label) in programme seconds. Only devices that
    fire AT a moment belong here: a whole-programme grain or vignette is a
    LOOK, live everywhere, and counting it would report every edit that wears
    one as a pile-up.

    Sweeping the interval STARTS is exact — the maximum overlap of a set of
    intervals is always reached at one of their start points — and needs no
    event sort for the handful of devices an edit ever carries."""
    best = []
    for t, _end, _label in items:
        live = [it for it in items if it[0] <= t < max(it[1], it[0] + 1e-6)]
        if len(live) > len(best):
            best = live
    if not best:
        return None
    lo = max(i[0] for i in best)
    return lo, max(lo, min(i[1] for i in best)), [i[2] for i in best]


def _ratio_wh(edl, src_w, src_h):
    """(w, h) of the OUTPUT frame — the EDL's ratio when it sets one, else the
    source's own shape. Returns (None, None) when neither is knowable."""
    ratio = ((edl.get("frame") or {}).get("ratio")) or None
    if ratio and ratio != "source" and ":" in str(ratio):
        try:
            a, b = str(ratio).split(":")
            return float(a), float(b)
        except (TypeError, ValueError):
            pass
    if src_w and src_h:
        return float(src_w), float(src_h)
    return None, None


def describe_format(edl, index, out_duration, src_w=None, src_h=None):
    """What KIND of video this is, from measurable facts only.

    The agent gets this at the top of the audit because most taste rules are
    conditional on it: a fade from black is right for a 3-minute cinematic
    landscape piece and wrong for a 40-second reel, and no amount of prompt
    prose makes that distinction reliably without the numbers in front of it.
    """
    w, h = _ratio_wh(edl, src_w, src_h)
    vertical = bool(w and h and h > w * 1.05)
    square = bool(w and h and abs(w - h) <= w * 0.05)
    words = index.get("words") or []
    n_words = len(words)
    shots = index.get("shots") or []
    has_music = bool(edl.get("music"))
    wpm = (n_words / out_duration * 60.0) if out_duration > 0 else 0.0
    short_form = (vertical or square) and out_duration <= SHORT_FORM_MAX_S

    if n_words == 0:
        kind = "no-speech piece (montage / b-roll / music-led)"
    elif wpm >= 60 and len(shots) <= 3:
        kind = "talking head"
    elif wpm >= 40:
        kind = "narrated piece"
    else:
        kind = "sparse-speech piece (visual-led)"
    return {"vertical": vertical, "square": square, "short_form": short_form,
            "reel": bool(short_form and 0 < out_duration <= REEL_MAX_S),
            "kind": kind, "n_words": n_words, "n_shots": len(shots),
            "has_music": has_music, "duration": out_duration}


def _speech_starts_at(index, tl):
    """Programme second of the first surviving spoken word, or None."""
    # kept_words returns {'w','t0','t1'} already mapped to PROGRAMME time, so
    # the first entry's t0 is the second the viewer first hears a word.
    words = tl.kept_words(index.get("words") or []) if tl else []
    return float(words[0]["t0"]) if words else None


def _shot_id_at(shots, t):
    for sh in shots:
        try:
            if float(sh["start"]) - 1e-6 <= t < float(sh["end"]) + 1e-6:
                return sh.get("id", sh["start"])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _crop_room(edl, index):
    """Zoom strength left before the source passes _ZOOM_UPSCALE_MAX under
    this framing, or None when the source size is unknown."""
    video = (index or {}).get("video") or {}
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    try:
        import renderer
        sw, sh = float(video.get("width") or 0), float(video.get("height")
                                                      or 0)
        if sw <= 0 or sh <= 0:
            return None
        W, H = renderer.frame_dims(int(sw), int(sh),
                                   str((frame or {}).get("ratio") or "source"),
                                   delivery=True)
        if (frame or {}).get("picture"):
            _x, _y, W, H = renderer.picture_pixels(W, H, frame["picture"])
    except Exception:
        return None
    mode = (frame or {}).get("mode") or "crop"
    base = (min(W / sw, H / sh) if mode in ("pad", "pad_blur")
            else max(W / sw, H / sh))
    return _ZOOM_UPSCALE_MAX / base - 1.0


def face_jump(before, after):
    """How far the speaker's head jumps between two frames, or None.

    ``before`` / ``after``: face boxes [x0, y0, x1, y1] (frame fractions),
    largest first, on the last frame before a cut and the first after it.
    Returns {"shift": travel of the face centre in face widths}. The same
    person is the closest pair (two speakers in one wide shot never read as
    one head jumping across the frame). The cascades box one steady head
    tight or loose from frame to frame (the Thiel showcase: one box 77%
    taller than the next on the same pose), so box SIZE is not evidence and
    the travel is measured against the larger box."""
    best = None
    for a in [f for f in before or [] if f and len(f) == 4][:2]:
        for b in [f for f in after or [] if f and len(f) == 4][:2]:
            wa, ha = a[2] - a[0], a[3] - a[1]
            wb, hb = b[2] - b[0], b[3] - b[1]
            if min(wa, ha, wb, hb) <= 0:
                continue
            dx = abs((a[0] + a[2]) - (b[0] + b[2])) / 2.0 / max(wa, wb)
            dy = abs((a[1] + a[3]) - (b[1] + b[3])) / 2.0 / max(ha, hb)
            shift = max(dx, dy)
            if best is None or shift < best:
                best = shift
    if best is None:
        return None
    return {"shift": round(best, 3)}


def jarring(jump):
    """True / False for a face_jump result, None when nothing was measured."""
    if not jump:
        return None
    return bool(jump["shift"] >= JUMP_CUT_JAR_SHIFT - 1e-9)


def _sample_faces(index, lo, hi, near):
    """Face boxes of the index spatial sample nearest ``near`` inside
    [lo, hi] (source seconds, one kept segment), or None."""
    best = None
    for s in ((index or {}).get("spatial") or {}).get("samples") or []:
        try:
            t = float(s["t"])
        except (KeyError, TypeError, ValueError):
            continue
        if lo - 1e-6 <= t <= hi + 1e-6 and (
                best is None or abs(t - near) < abs(best[0] - near)):
            best = (t, s.get("faces") or [])
    if best is None:
        return None
    return sorted((f for f in best[1] if f and len(f) == 4),
                  key=lambda f: -(f[2] - f[0]) * (f[3] - f[1]))


def _judge_jumps(rows, index, measure, fps):
    """Fill each row's "jump" / "jarring" from face evidence either side of
    its cut: real frames (``measure(src_t)`` -> boxes or None) for the
    JUMP_CUT_MEASURE_MAX rows that skip the most source, the index's samples
    otherwise. Drops the private source-span keys."""
    dt = 0.5 / fps
    order = sorted(range(len(rows)), key=lambda k: -rows[k]["skip"])
    measured = set(order[:JUMP_CUT_MEASURE_MAX]) if measure else set()
    for k, r in enumerate(rows):
        (a0, e0), (s1, b1) = r.pop("_before"), r.pop("_after")
        fb = fa = None
        if k in measured:
            try:
                fb, fa = measure(e0 - dt), measure(s1 + dt)
            except Exception:  # noqa: BLE001 — a measurement never fails the audit
                fb = fa = None
        if fb is None:
            fb = _sample_faces(index, max(a0, e0 - JUMP_CUT_FACE_NEAR_S), e0, e0)
        if fa is None:
            fa = _sample_faces(index, s1, min(b1, s1 + JUMP_CUT_FACE_NEAR_S), s1)
        r["jump"] = face_jump(fb, fa) if fb and fa else None
        r["jarring"] = jarring(r["jump"])
    return rows


def card_reframe(ra, rb):
    """(step, shift) of a card's SOURCE rect across a cut: the width ratio
    - 1 (a cut step) and how far the picture moves, as a fraction of what
    the card shows."""
    wa, wb = ra[2] - ra[0], rb[2] - rb[0]
    ha, hb = ra[3] - ra[1], rb[3] - rb[1]
    step = max(wa, wb) / max(1e-6, min(wa, wb)) - 1.0
    shift = max(abs((ra[0] + ra[2]) - (rb[0] + rb[2])) / 2.0
                / max(1e-6, min(wa, wb)),
                abs((ra[1] + ra[3]) - (rb[1] + rb[3])) / 2.0
                / max(1e-6, min(ha, hb)))
    return step, shift


def uncovered_jump_cuts(edl, index, tl, fps=None, measure=None):
    """Jump cuts the picture leaves bare, in programme order:
    [{"t", "before", "after", "fix", "skip", "jump", "jarring"}]
    (before/after = (zoom, cx, cy); skip = source seconds the cut removes;
    jump = face_jump across it or None; jarring = True/False/None).

    A bare jump cut is FINE by default — this lists them so the optional
    conceal_jump_cuts can pick the few that genuinely pop (``jarring``),
    never so every cut gets a zoom (the critic's note is the jump-cut
    report's: jump_cut_report.advisory_line). ``measure(src_t)`` -> face boxes on that exact source frame
    (or None) supplies the evidence; the index's spatial samples near the
    cut stand in where it cannot.

    A jump cut is a keep join that skips source time with no insert between
    and — when the index has shots — the same shot on both sides (a camera
    change is a real cut, not a jump). It is COVERED when the camera framing
    across it (renderer.camera_zooms: the zooms as rendered, held through
    cuts) steps the scale by JUMP_CUT_MIN_SCALE or moves the viewport by
    JUMP_CUT_MIN_SHIFT of the frame, when the crop's aim or mode changes
    (focus_track), when a transition fires on it, or when a full-frame
    overlay hides it. A cut step written by the optional conceal_jump_cuts
    (a ``cut_step`` zoom edge, or a card's ``cut_steps`` scaling its source
    rect) covers its cut from CUT_STEP_MIN. `fix` is one line of what to do,
    written so taking the fixes in order alternates tight and wide."""
    segs = list(getattr(tl, "segs", None) or [])
    if len(segs) < 2:
        return []
    import renderer
    video = (index or {}).get("video") or {}
    try:
        fps = float(fps or video.get("fps") or 30.0)
    except (TypeError, ValueError):
        fps = 30.0
    out_dur = float(tl.out_duration)
    zooms = renderer.camera_zooms(edl, index, tl, fps)
    shots = (index or {}).get("shots") or []
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    track = [sp for sp in (frame or {}).get("focus_track") or []
             if isinstance(sp, dict)]
    base_aim = ((frame or {}).get("focus_x"), (frame or {}).get("focus_y"),
                (frame or {}).get("mode") or "crop")
    fx = edl.get("effects") or {}
    junctions = set()
    if fx.get("transition"):
        try:
            junctions = transition_junctions(edl, index)
        except Exception:
            junctions = set()
    import picture_cards
    # a card that re-aims on the cut: per shot (source_track) or along a
    # face-following path (follow) that moves inside the removed footage
    cards = [cd for cd in fx.get("picture_cards") or []
             if isinstance(cd, dict)
             and (cd.get("source_track") or cd.get("follow")
                  or cd.get("cut_steps"))]
    covers = []
    for ov in edl.get("overlays") or []:
        if ov.get("fit") == "cover" or ov.get("screen"):
            a = _num(ov.get("start"))
            covers.append((a, a + _num(ov.get("duration_s"))))
    try:
        cuts = renderer.camera_cuts(edl, index, tl, fps)
    except Exception:
        cuts = []
    room = _crop_room(edl, index)
    dt = 0.5 / fps
    # Junction k sits between render blocks k and k+1; an insert at a keep
    # boundary is a block of its own, so walk the blocks to number them.
    block_of_seg, ins_j, pre = [], 0, 0.0
    ins_at = [at for at, _d in getattr(tl, "ins", []) or []]
    for i, L in enumerate(tl.seg_out_len):
        while ins_j < len(ins_at) and ins_at[ins_j] <= pre + 1e-6:
            ins_j += 1
        block_of_seg.append(i + ins_j)
        pre += L

    def vcentre(z, c):
        return (1.0 - 1.0 / z) * c + 0.5 / z

    import follow as _follow

    def aim(t):
        # a crop that follows the speaker re-aims on a jump cut when the
        # speaker moved there (follow.plan): that is the cut's coverage
        moving = _follow.frame_focus_at(edl, t)
        if moving is not None:
            static = _static_aim(t)
            if static[2] == "crop":
                return (moving[0], moving[1], "crop")
        return _static_aim(t)

    def _static_aim(t):
        for sp in track:
            try:
                if float(sp.get("t0", 0)) <= t <= float(sp.get("t1", 0)):
                    return (sp["x"] if sp.get("x") is not None
                            else base_aim[0],
                            sp["y"] if sp.get("y") is not None
                            else base_aim[1],
                            sp.get("mode") or base_aim[2])
            except (TypeError, ValueError):
                continue
        return base_aim

    def _card_reaims(cd, a, b):
        ra = picture_cards.source_at(cd, a)
        rb = picture_cards.source_at(cd, b)
        if ra is None or rb is None or ra == rb:
            return False
        # a cut step (conceal_jump_cuts) scales the rect on the cut; under
        # CUT_STEP_MIN a step is a stutter, not a framing change (the judged
        # 7.4% card steps), and only the picture moving re-aims the card —
        # by JUMP_CUT_MIN_SHIFT of what it shows: a following card's rect
        # drifts by a hair across any cut (card_reframe)
        step, shift = card_reframe(ra, rb)
        return step >= CUT_STEP_MIN - 1e-6 or \
            shift >= JUMP_CUT_MIN_SHIFT - 1e-6

    def aim_moved(p, q):
        if p[2] != q[2]:
            return True
        return any(abs(_num(x, 0.5) - _num(y, 0.5)) >= JUMP_CUT_MIN_AIM
                   for x, y in zip(p[:2], q[:2]))

    found, released_at = [], None
    for i in range(len(segs) - 1):
        e0, s1 = float(segs[i][1]), float(segs[i + 1][0])
        end = tl.offsets[i] + tl.seg_out_len[i]
        c = tl.offsets[i + 1]
        if c - end > 1e-6 or s1 - e0 <= 1e-3:
            continue                    # an insert between, or one run
        if shots:
            sa = _shot_id_at(shots, e0 - 0.04)
            sb = _shot_id_at(shots, s1 + 0.04)
            if sa is None or sb is None or sa != sb:
                continue                # a camera change, not a jump
        if block_of_seg[i] in junctions:
            continue
        if any(a <= c - dt and b >= c + dt for a, b in covers):
            continue
        if aim_moved(aim(e0 - 1e-3), aim(s1 + 1e-3)):
            continue
        if any(float(cd.get("start", 0)) <= c - dt and float(cd.get("end", 0)) >= c + dt
               and _card_reaims(cd, e0 - 1e-3, s1 + 1e-3) for cd in cards):
            continue                    # a source card re-aims on the cut
        zb = renderer.zoom_state_at(zooms, c - dt, out_dur)
        za = renderer.zoom_state_at(zooms, c + dt, out_dur)
        scale = max(za[0], zb[0]) / max(1e-6, min(za[0], zb[0])) - 1.0
        shift = max(abs(vcentre(za[0], za[1]) - vcentre(zb[0], zb[1])),
                    abs(vcentre(za[0], za[2]) - vcentre(zb[0], zb[2])))
        # a written cut step (conceal_jump_cuts) is a deliberate framing
        # change on this cut: it counts from CUT_STEP_MIN
        stepped = any(z.get("cut_step") and (
            abs(_num(z.get("start")) - c) <= 2 * dt
            or abs(_num(z.get("end")) - c) <= 2 * dt) for z in zooms)
        if scale >= (CUT_STEP_MIN if stepped else JUMP_CUT_MIN_SCALE) - 1e-6 or \
                shift >= JUMP_CUT_MIN_SHIFT - 1e-6:
            continue
        span = {"skip": round(s1 - e0, 2),
                "_before": (float(segs[i][0]), e0),
                "_after": (s1, float(segs[i + 1][1]))}
        if released_at is not None and abs(released_at - c) < 1e-3:
            # The previous fix's punch releases back to the wide here.
            released_at = None
            found.append({"t": round(c, 2), "before": zb, "after": za,
                          "fix": "covered by the punch above releasing "
                                 "to the wide here", **span})
            continue
        released_at = None
        nxt = next((x for x in cuts if x > c + 0.2), None)
        nxt = min(out_dur, nxt if nxt is not None else c + 3.0)
        across = [z for z in zooms
                  if _num(z.get("start")) < c - dt and _num(z.get("end"))
                  > c + dt and (z.get("mode") or "punch") != "shake"]
        edge = [z.get("id") for z in zooms
                if abs(_num(z.get("start")) - c) <= 2 * dt
                or abs(_num(z.get("end")) - c) <= 2 * dt]
        if room is not None and room < JUMP_CUT_MIN_SCALE:
            fix = ("the source is already enlarged to the zoom limit, so no "
                   "punch can step it — re-aim the crop on the cut "
                   "(focus_track), land a graphic or caption-block change "
                   "on it, or trim the jump")
        elif max(za[0], zb[0]) < 1.02:
            st = (JUMP_CUT_FIX_STRENGTH if room is None
                  else round(min(JUMP_CUT_FIX_STRENGTH, room), 2))
            fix = (f"punch in to {1 + st:.2f}x until {nxt:.2f}: add_zoom "
                   f"start={c:.2f} end={nxt:.2f} strength={st:g} "
                   f"mode='punch' ramp_s=0, aimed at the face")
            released_at = nxt
        elif across and not edge:
            z = across[0]
            fix = (f"zoom {z.get('id')} ({z.get('mode') or 'punch'}) runs "
                   f"through it at {zb[0]:.2f}x — end it on the cut "
                   f"(end={c:.2f}) so the cut steps back to the wide")
        else:
            # A punch too weak to read off the wide (the judged 0.05
            # "covers") is fixed by its strength, not by its timing — and
            # naming the zoom, not the numbers, lets the note group both cuts
            # of one punch. Between two zoomed framings a stronger zoom can
            # shrink the step, so that keeps the general line.
            weak = None
            if min(zb[0], za[0]) < 1.02:
                # (a beat pulse is a rhythm device, not a cover: never
                # named as a twitch)
                weak = next((z for z in zooms if z.get("id") in edge
                             and (z.get("mode") or "punch")
                             not in ("shake", "pulse")
                             and _num(z.get("strength"), 0.25)
                             < JUMP_CUT_FIX_STRENGTH - 1e-6), None)
            st = (JUMP_CUT_FIX_STRENGTH if room is None
                  else round(min(JUMP_CUT_FIX_STRENGTH, room), 2))
            who = f" (zoom {', '.join(map(str, edge))})" if edge else ""
            if weak is not None and st > _num(weak.get("strength"), 0.25):
                fix = (f"zoom {weak.get('id')} steps the framing only "
                       f"{scale * 100:.0f}% — raise its strength to {st:g}")
            else:
                fix = (f"the framing steps only {zb[0]:.2f}x → "
                       f"{za[0]:.2f}x ({scale * 100:.0f}%){who} — make that "
                       "step ≥10%, or release to the wide on the cut")
        found.append({"t": round(c, 2), "before": zb, "after": za,
                      "fix": fix, **span})
    return _judge_jumps(found, index, measure, fps)


def critique(edl, index, tl, src_w=None, src_h=None, user_asked="",
             measure=None, pop=None):
    """Craft findings for a rendered EDL. Returns a list of one-line strings.

    ``measure(src_t)`` -> face boxes on that exact source frame (or None) and
    ``pop(e0, s1, t)`` -> the picture change across a join (cut_steps.
    pop_score, or None) are optional evidence for the jump-cut note
    (jump_cut_report); without them the index's face samples are used.

    `user_asked` is the user's own message for this turn, lowercased by the
    caller or not — it is only ever used to SUPPRESS a finding, never to raise
    one, so that asking for a thing is always allowed. "Do only what the user
    asked" is the standing rule; a critic that argued with an explicit
    instruction would be worse than no critic.
    """
    ask = (user_asked or "").lower()
    out_dur = float(getattr(tl, "out_duration", 0.0) or 0.0)
    fmt = describe_format(edl, index, out_dur, src_w, src_h)
    limits = density_limits(fmt)
    fx = edl.get("effects") or {}
    found = []

    def add(msg):
        found.append(msg)

    # ── the opening ──────────────────────────────────────────────────────
    fade_in = _num(fx.get("fade_in_s"))
    if fade_in > 0.05 and fmt["short_form"] and "fade in" not in ask:
        add(f"opens with a {fade_in:.1f}s fade from BLACK on a "
            f"{'vertical' if fmt['vertical'] else 'square'} short-form edit — "
            "the first second is the only one every viewer watches and this "
            "spends it on nothing. Drop it (set_fades fade_in_s=0) and open "
            "on the picture, unless the user asked for the fade.")

    speech_at = _speech_starts_at(index, tl) if fmt["n_words"] else None
    # Spoken-hook dead air is a talking-head / narrated-piece rule.
    # A gameplay VOD with three leftover "Thanks for watching!" words is
    # not a reel that forgot its hook — flagging it blocks export on
    # music-led montages (Aug 12, project 727).
    speech_led = fmt["kind"] in ("talking head", "narrated piece")
    if speech_at is not None and speech_at > HOOK_DEAD_AIR_S \
            and fmt["short_form"] and speech_led:
        add(f"the first words land at {speech_at:.1f}s — everything before "
            "that is dead air at the most expensive moment of the video. "
            "Cut into the strongest line, or move it to the front.")

    # cut steps (conceal_jump_cuts) are optional cut hygiene, not camera
    # moves: the rhythm, spacing, sameness and device counts read only the
    # zooms an editor chose as moves
    zooms = sorted((z for z in fx.get("zooms") or []
                    if not (isinstance(z, dict) and z.get("cut_step"))),
                   key=lambda z: _num(z.get("start")))
    if zooms:
        first = _num(zooms[0].get("start"))
        # On a reel a punched-in or pushing hook at 0s IS the pattern
        # interrupt the references open on (limit 0); long-form keeps 1.2s.
        if first < limits["zoom_min_start_s"]:
            add(f"the first zoom fires at {first:.1f}s, before the viewer has "
                "read the shot — a push that early reads as a camera bump, "
                "not emphasis. Move it past 1.5s or drop it.")

    # ── zoom rhythm ──────────────────────────────────────────────────────
    if out_dur > 0 and len(zooms) > max(2, int(out_dur / limits["zoom_per_s"])):
        add(f"{len(zooms)} zooms across {out_dur:.0f}s is roughly one every "
            f"{out_dur / max(1, len(zooms)):.1f}s — when the frame never "
            "settles, no single move reads as emphasis. Zooms are optional, "
            "never a rule: keep only the moves whose reason you can name (the "
            "payoff, the word the story turns on) and let the frame hold "
            "between them — fewer is usually better.")
    # A push that lands ON a cut is not fighting the one before it: the cut
    # resets the eye, and cut-plus-punch is a deliberate, standard move.
    # Round 75: without this exemption, a scene-3 message zoom ending at
    # 8.85s and a scene-4 zoom starting at the 8.88s scene boundary read as
    # "back-to-back pushes", and the agent obeyed the audit over the user —
    # deleting a zoom the user had EXPLICITLY asked to keep.
    try:
        cut_points = [float(bl["out_start"])
                      for bl in program_blocks(edl)[1:]]
    except Exception:
        cut_points = []
    tight = [(a, b) for a, b in zip(zooms, zooms[1:])
             if _num(b.get("start")) - _num(a.get("start"))
             < limits["zoom_min_spacing_s"]
             and not any(_num(a.get("end")) - 0.15 <= c
                         <= _num(b.get("start")) + 0.15
                         for c in cut_points)]
    if tight:
        a, b = tight[0]
        add(f"two zooms {_num(b.get('start')) - _num(a.get('start')):.1f}s "
            f"apart (at {_num(a.get('start')):.1f}s and "
            f"{_num(b.get('start')):.1f}s) — back-to-back pushes fight each "
            "other. Space them out or keep the stronger one.")
    # ABRUPT zooms (round 67). The owner traced "very weird and bad" edits
    # to hard 30%+ snaps used as the routine move — modern emphasis is a
    # gentle 8-18% push. ONE hard punch on the single peak is a legitimate
    # device, so this fires only when hard snaps are the PATTERN, and never
    # when the user asked for punchy/hard zooms.
    hard = [z for z in zooms if _num(z.get("strength")) >= 0.3
            and (z.get("mode") or "punch") == "punch"]
    if len(hard) >= 2 and not any(h in ask for h in (
            "punch", "hard zoom", "aggressive", "snap")):
        add(f"{len(hard)} hard punch zooms at "
            f"{int(_num(hard[0].get('strength')) * 100)}%+ — abrupt snaps "
            "used as the routine move read as amateur editing. Keep at most "
            "ONE hard punch on the single biggest peak and make the rest "
            "gentle eased pushes (strength 0.08-0.18, mode 'ease' or "
            "'push_in').")
    if len(zooms) >= 3:
        shapes = {(round(_num(z.get("strength")), 2), z.get("mode") or "punch")
                  for z in zooms}
        if len(shapes) == 1:
            s, m = next(iter(shapes))
            add(f"all {len(zooms)} zooms are the identical {int(s * 100)}% "
                f"'{m}' — repetition with no variation reads as an automated "
                "pass, not an edit. Keep only the moves a moment earns (zooms "
                "are optional, never a rule) and vary those (a slow push_in "
                "under a line that builds, one punch on the peak).")

    # ── jump cuts ────────────────────────────────────────────────────────
    # A bare jump cut is the accepted grammar of a talking-head short and is
    # never a defect (owner, Oct 10 2026: zooms are optional, never a rule).
    # The jump-cut report (jump_cut_report.py) names only a cut inside the
    # hook, a framing step too small to read as a cut (a stutter), a graphic
    # change within reach of a bare cut, and a bare cut that visibly jumps —
    # each with the editor's options, never a prescribed zoom.
    if not any(k in ask for k in ("no zoom", "without zoom", "no punch",
                                  "no camera move", "keep the jump cut")):
        try:
            import jump_cut_report
            # the note names no covered join's visibility: decode only
            # the bare ones
            line = jump_cut_report.advisory_line(jump_cut_report.report(
                edl, index, tl, measure=measure, pop=pop, bare_only=True))
        except Exception:
            line = ""
        if line:
            add(line)

    # ── junction effects ─────────────────────────────────────────────────
    trans = fx.get("transition") or None
    if trans:
        n_blocks = len(edl.get("keep") or []) + len(edl.get("inserts") or [])
        try:
            juncs = transition_junctions(edl, index, n_blocks=n_blocks)
        except Exception:
            juncs = set()
        scope = (trans.get("scope") or "scene")
        if scope == "every_cut" and len(juncs) > 6 and fmt["n_shots"] <= 3:
            add(f"a '{trans.get('style')}' transition fires on all "
                f"{len(juncs)} cuts, but the index sees only "
                f"{fmt['n_shots']} shot(s) — those cuts are jump cuts inside "
                "one continuous take and are supposed to be INVISIBLE. A "
                "full-screen effect every few seconds through footage that "
                "never changed scene is the single most common 'this looks "
                "broken' complaint. Use scope='scene'.")
        # CADENCE, independent of scope. 'scene' asks whether a junction has
        # earned an effect and says nothing about how often that comes round:
        # a montage cut from nine far-apart source spans has nine REAL scene
        # changes, so all nine qualified and a 30s edit fired a whip every
        # 3.3s. "Look at how fast the scene transitions are — it's literally
        # putting one every second" is a rate complaint, and only a rate
        # check catches it.
        if out_dur > 0 and len(juncs) >= 3 \
                and out_dur / len(juncs) < TRANSITION_MIN_SPACING_S:
            add(f"{len(juncs)} '{trans.get('style')}' transitions across "
                f"{out_dur:.0f}s — one every "
                f"{out_dur / len(juncs):.1f}s. Even where every junction is a "
                "real scene change, a full-screen effect at that rate is what "
                "the viewer watches instead of the video. A montage is "
                "carried by HARD cuts; keep the effect for the two or three "
                "changes that need to be felt, or drop them entirely "
                "(set_transitions('none')).")

    # ── the ending ───────────────────────────────────────────────────────
    fade_out = _num(fx.get("fade_out_s"))
    if fade_out > 0.05 and fmt["short_form"] and "fade out" not in ask \
            and "fade to black" not in ask:
        add(f"ends on a {fade_out:.1f}s fade to BLACK — short-form loops, so "
            "the fade plays into the restart and reads as a stall. End on "
            "the last word or beat (set_fades fade_out_s=0) unless the user "
            "wants the fade.")

    # ── sound ────────────────────────────────────────────────────────────
    sfx = sorted((edl.get("sfx") or []), key=sfx_time)
    # Whether sound design serves the cut is an editorial judgment, not a
    # keyword permission check. Mechanical density and collision findings
    # below remain useful evidence regardless of how the request was phrased.
    # Density counts sound EVENTS: a motion graphic's owned cue stack
    # ('mg_<id>_sfxN') and a layered stack (whoosh pre-rolled into an
    # impact, a sub under a hit) are one designed moment each.
    sound_events = sfx_events(sfx)
    if out_dur > 0 and len(sound_events) > max(
            3, int(out_dur / limits["sfx_per_s"])):
        add(f"{len(sound_events)} sound events in {out_dur:.0f}s — accents "
            "stop being accents when they never stop. Sound effects are "
            "optional, never a rule: keep only the sounds whose on-screen "
            "event you can name (a graphic landing, a real section change, "
            "the payoff, a real-world action shown) and drop the rest — zero "
            "is a fine answer.")
    repeats = _sfx_repeats(sfx)
    if repeats:
        a, b = repeats[0]
        add(f"the same sound plays twice {sfx_time(b) - sfx_time(a):.1f}s "
            f"apart (at {sfx_time(a):.1f}s and {sfx_time(b):.1f}s) — inside "
            f"~{SFX_REPEAT_S:g}s a repeat reads as a pattern, not an accent. "
            "Keep one, or let parallel beats go silent together.")
    stacked = [(a, b) for a, b in zip(sfx, sfx[1:]) if sfx_muddy_pair(a, b)]
    if stacked:
        a, b = stacked[0]
        add(f"two sound effects {sfx_time(b) - sfx_time(a):.2f}s "
            f"apart at {sfx_time(a):.1f}s {sfx_clash(a, b)} — they "
            "land as one flammed, muddy hit. Keep one, or layer DIFFERENT "
            "roles (a whoosh whose peak lands on an impact) on the same beat.")

    if sfx:
        for line in _sfx_placement_notes(edl, index):
            add(line)

    music = edl.get("music") or []
    if music and fmt["n_words"] > 20:
        loud = [m for m in music
                if _num(m.get("gain_db"), -18.0) > -10.0 and m.get("duck")
                is not True]
        if loud:
            add("music sits at "
                f"{_num(loud[0].get('gain_db'), -18.0):.0f}dB with no ducking "
                "under a video that has speech — the voice is what people "
                "came for. Duck it (set_music_fit duck_mode='smooth') or drop "
                "the bed to around -18dB.")
    # #3283 (p6839, paying, 17 Dec): each track's end was compared with the
    # film's and the first short one was reported, so a first track followed
    # by a second read as silence and the customer was told twice that the
    # music stops. The music ends where the LAST track covering the film does.
    m_end = _music_union_end(music, out_dur)
    if m_end is not None and out_dur - m_end > max(2.0, out_dur * 0.12):
        add(f"the music stops at {m_end:.0f}s but the video runs to "
            f"{out_dur:.0f}s — the last "
            f"{out_dur - m_end:.0f}s play dry, which sounds like a "
            "mistake. Extend it (set_music_fit) or fade it out on "
            "purpose.")

    # ── the look ─────────────────────────────────────────────────────────
    stylize = fx.get("stylize") or []
    global_kinds = {s.get("kind") for s in stylize
                    if s.get("start") is None and s.get("end") is None}
    if len(global_kinds) > MAX_GLOBAL_STYLIZE:
        add(f"{len(global_kinds)} finishing effects run over the WHOLE video "
            f"({', '.join(sorted(k for k in global_kinds if k))}) — stacked "
            "full-length passes read as a broken TV, not a look. Keep one, "
            "maybe two.")
    aggressive = sorted({s.get("kind") for s in stylize
                         if s.get("kind") in _AGGRESSIVE_STYLIZE})
    t_style = (trans or {}).get("style")
    if t_style in ("flash", "glitch") and aggressive:
        add(f"'{t_style}' transitions AND {', '.join(aggressive)} stylize are "
            "both running — pick ONE aggressive device for the whole video. "
            "Two is where an edit stops looking deliberate.")

    grade = fx.get("grade")
    gc = fx.get("grade_custom") or {}
    if grade == "cinematic" and _num(gc.get("saturation"), 1.0) > 1.15:
        add("a 'cinematic' grade (which desaturates and crushes) is being "
            "re-saturated by grade_custom — the two cancel out and the result "
            "is muddy. Pick one: cinematic for mood, or 'vibrant' plus "
            "contrast for punch.")
    # No blanket rule against any one grade: 'cinematic' is genuinely right
    # for a lot of footage, and a critic that fires on a defensible choice
    # teaches the agent to ignore the whole audit.

    # ── captions ─────────────────────────────────────────────────────────
    caps = edl.get("captions")
    caps_on = (isinstance(caps, dict)
               and caps.get("mode") == "from_transcript") \
        or (isinstance(caps, list) and bool(caps)) \
        or any(str(m.get("template") or "").startswith("caption")
               for m in edl.get("motion") or [] if isinstance(m, dict))
    if fmt["short_form"] and fmt["n_words"] >= 25 and not caps_on \
            and "no caption" not in ask and "sin subtítulo" not in ask:
        add("a talking short-form video with no captions — most of the feed "
            "watches muted, so uncaptioned speech is watched by nobody. "
            "add_captions('from_transcript') with a premium preset unless the "
            "user asked for none.")
    # MULTI-WORD CAPTIONS ACROSS THE FACE (round 67). The placement law:
    # multi-word captions live at the bottom; only a single-word-at-a-time
    # look may hold the middle of the frame, because one word shares the
    # frame with a face and a paragraph does not. Presets default correctly
    # now, so this only fires when position='middle' was explicitly written.
    if isinstance(caps, dict) and caps.get("mode") == "from_transcript":
        cstyle = caps.get("style") or {}
        # 'lyric' (round 99b) is the second sanctioned centre-holder: the
        # mixed-face lyric edit deliberately owns the middle of the frame —
        # that placement IS the look, exactly like spotlight's single word.
        multi = (cstyle.get("preset") or "") not in ("spotlight", "lyric") \
            and int(caps.get("max_words_per_caption") or 99) > 1
        if multi and cstyle.get("position") == "middle" \
                and "middle" not in ask and "center" not in ask \
                and "centre" not in ask:
            add("multi-word captions are anchored mid-frame — a block of "
                "text across the speaker's face. Multi-word captions belong "
                "at the BOTTOM (set_caption_style position 'bottom'); only "
                "a single-word-at-a-time look ('spotlight', or "
                "max_words_per_caption=1) may sit centred.")

    # ── overlapping text ────────────────────────────────────────────────
    texts = edl.get("texts") or []
    from captions import effective_caption_mutes
    mutes = effective_caption_mutes(edl)
    ratio_w, ratio_h = _ratio_wh(edl, src_w, src_h)
    play_res = (1080, round(1080 * ratio_h / ratio_w)) \
        if ratio_w and ratio_h else (1920, 1080)
    # TEXT ON TOP OF TEXT. graphics._stack_concurrent now pushes colliding
    # graphics apart so this can no longer RENDER as a pile-up, but a stack
    # of three simultaneous cards is still a composition nobody chose: the
    # edit that prompted this had a title, a subtitle and a callout all
    # burning over the last 1.5 seconds. Report the intent, not just the
    # collision — the renderer has already saved the frame.
    concurrent = []
    for i, a in enumerate(texts):
        for b in texts[i + 1:]:
            # A title card's own title + subtitle share its anchor and ARE one
            # designed graphic. Flagging that pair would fire on every correct
            # card and teach the agent to ignore the whole audit.
            ins = a.get("anchor_insert")
            if ins and ins == b.get("anchor_insert"):
                continue
            if _separate_authored_text(a, b, out_dur, play_res):
                continue
            a0, a1 = _num(a.get("start")), _num(a.get("end"))
            b0, b1 = _num(b.get("start")), _num(b.get("end"))
            if min(a1, b1) - max(a0, b0) > 0.25:
                concurrent.append((a, b))
    if concurrent:
        a, b = concurrent[0]
        add(f"{len(concurrent)} pair(s) of text cards are on screen at the "
            f"same time (e.g. '{str(a.get('text'))[:20]}' and "
            f"'{str(b.get('text'))[:20]}' around "
            f"{max(_num(a.get('start')), _num(b.get('start'))):.1f}s). They "
            "need a composition check in the rendered frames. Keep an "
            "intentional readable hierarchy; move or simplify text only "
            "where it collides or competes. Simultaneous labels in one "
            "diagram are not inherently a defect.")
    # ── one type system per video (round 62) ────────────────────────────
    # A real 26s architecture reel shipped with a title in one template, two
    # callouts and a subtitle, entrances mixed fade/pop — four text styles in
    # four sentences reads as a slide deck, not an edit. Templates and
    # entrances are a TYPE SYSTEM: pick one and reuse it. Standalone cards
    # only — a title card's own title+subtitle pair is one designed graphic,
    # same exemption as the overlap check above.
    loose = [t for t in texts if not t.get("anchor_insert")]
    if len(loose) >= 3 and "template" not in ask:
        tpls = {str(t.get("template") or "title") for t in loose}
        # "unset" (template default), not "none": since round 71 "none" is a
        # real entrance (instant text) and must count as its own style.
        ents = {str(t.get("entrance") or "unset") for t in loose}
        if len(tpls) >= 3 or (len(tpls) >= 2 and len(ents) >= 3):
            add(f"{len(loose)} text cards use {len(tpls)} different templates "
                f"and {len(ents)} different entrances — four styles in four "
                "sentences is a slide deck, not a type system. Re-set them "
                "with ONE template and ONE entrance (vary only size or "
                "accent), unless the user asked for the mix.")
    if caps_on and texts:
        clashes = []
        for t in texts:
            # Explicit non-muting text is an authored headline/label beside
            # dialogue. Temporal coexistence cannot establish a collision;
            # actual caption/text geometry remains part of visual review.
            if t.get("mute_captions") is False:
                continue
            ts, te = _num(t.get("start")), _num(t.get("end"))
            if te <= ts:
                continue
            covered = any(_num(ms) <= ts + 0.05 and _num(me) >= te - 0.05
                          for ms, me in mutes)
            if not covered:
                clashes.append((ts, te, t.get("text") or ""))
        if clashes:
            ts, te, txt = clashes[0]
            add(f"a text card ('{txt[:28]}') runs {ts:.1f}-{te:.1f}s while "
                "spoken-word captions are still burning over the same frames "
                f"({len(clashes)} such windows) — two layers of text on top "
                "of each other. set_caption_mutes those windows.")

    # ── pacing ───────────────────────────────────────────────────────────
    speed = edl.get("speed") or []
    slow = [s for s in speed if 0 < _num(s.get("factor"), 1.0) < 0.6]
    if slow:
        add(f"a {_num(slow[0].get('factor'), 1.0):.2f}x slow-motion span — "
            "this pipeline duplicates frames rather than synthesizing them, "
            "so below 0.6x the motion visibly steps. Use 0.6-0.8x, or tell "
            "the user the tradeoff.")
    if fmt["vertical"] and out_dur > SHORT_FORM_MAX_S:
        add(f"a vertical edit running {out_dur / 60:.1f} minutes — vertical "
            "feeds are watched thumb-down and the drop-off is brutal past a "
            "minute or two. Say so and offer a tighter cut, or a series.")

    # ── the frame ────────────────────────────────────────────────────────
    # A crop is a CHOICE to lose the sides, right only when the frame has a
    # subject to follow. auto_reframe measures that in the pixels; this module
    # is pure and cannot, so it checks the one thing visible in the EDL: was
    # the crop AIMED at anything? A crop with no focus point on a big aspect
    # change is a dead-centre window nobody verified — the shape that lands as
    # "it just cut my video down the middle". A crop WITH a focus came from a
    # measurement and is left alone, which is also why the audit stays quiet
    # on the ordinary talking-head reel.
    frame = edl.get("frame") or {}
    aimed = frame.get("focus_x") is not None or frame.get("focus_y") is not None
    if frame.get("mode") == "crop" and not aimed and src_w and src_h:
        rw, rh = _ratio_wh(edl, None, None)
        if rw and rh:
            src_ar, out_ar = float(src_w) / float(src_h), rw / rh
            keep_frac = min(src_ar, out_ar) / max(src_ar, out_ar)
            if keep_frac < 0.7 and "crop" not in ask:
                add(f"the output is centre-CROPPED from "
                    f"{int(src_w)}x{int(src_h)} to {frame.get('ratio')}, "
                    f"throwing away {(1 - keep_frac) * 100:.0f}% of the "
                    "picture, and nothing measured whether the part being "
                    "kept is the part that matters. On a game capture, a "
                    "screen recording or a wide scene the score, the HUD and "
                    "the action at the edges ARE the content, and cutting "
                    "them off is what users call 'it truncated my video "
                    "instead of adjusting it'. Call auto_reframe(ratio) — it "
                    "measures the footage and either aims the crop at a real "
                    "subject or fits the whole frame in over a blurred "
                    "backdrop.")

    # ── too LITTLE design: a captioned plate (reels) ─────────────────────
    # Every rule above flags too much. The owner's own shorts failed the
    # other way: a clean crop with captions and nothing designed on it
    # (audited at 2.6/10 against 7.5 for the reference reels). What was
    # missing is design — a hook title, a graphic on the turn, a cutaway —
    # never a zoom or a sound (owner, Oct 10 2026: they are optional, never
    # rules), so a zoom neither clears this note nor is ever its fix.
    # Advisory like the rest; an explicit ask for static/minimal wins.
    if fmt["reel"] and speech_led and out_dur >= 20:
        aims = {(sp.get("x"), sp.get("y"))
                for sp in frame.get("focus_track") or []
                if isinstance(sp, dict)}
        designed = bool(
            fx.get("frame_shifts") or len(aims) > 1 or trans
            or edl.get("inserts") or edl.get("overlays") or texts
            or edl.get("vectors") or fx.get("picture_cards")
            or _motion_moments(edl, out_dur)
            or any(s.get("start") is not None for s in stylize))
        flat = not designed and not any(w in ask for w in (
            "static", "no zoom", "no motion", "no graphic", "minimal",
            "keep it simple"))
        # A dry mix is legitimate: music is never the agent's choice (the
        # user supplies or asks for it) and zero SFX is fine when nothing on
        # screen earns one.
        if flat:
            add(f"static picture: {out_dur:.0f}s of captions only — no hook "
                "title, graphic, cutaway or layout change marks the hook, the "
                "sentence turns or the payoff. Add a hook interrupt (a hook "
                "title or word slam) in the first two seconds and a graphic "
                "or cutaway on the real turns. A steady frame is fine: a zoom "
                "or a sound is never the missing piece.")

    # ── the RATE of everything, together ─────────────────────────────────
    # Every rule above bounds ONE category, and a viewer does not experience
    # categories. The edit this check exists for passed or barely tripped each
    # of them separately — 9 transitions, 3 zooms, 3 stylize windows, 5 sfx —
    # and landed as a device every 1.5 seconds. That is the video the user
    # described as "putting a sound and a transition every second".
    # Owned motion-graphic cue stacks and layered stacks count once (see
    # sfx_events) and a motion graphic counts as one device together with
    # its own sounds: one designed moment, one device.
    motion_moments = _motion_moments(edl, out_dur)
    if out_dur > 4:
        devices = (len(zooms)
                   + len([e for e in sound_events
                          if not all(sfx_owner(x) for x in e)])
                   + len([s for s in stylize if s.get("start") is not None])
                   + len(motion_moments))
        if trans:
            try:
                devices += len(transition_junctions(
                    edl, index,
                    n_blocks=len(edl.get("keep") or [])
                    + len(edl.get("inserts") or [])))
            except Exception:
                pass
        if devices >= 6 and \
                out_dur / devices < limits["device_min_spacing_s"]:
            add(f"{devices} attention-grabbing devices across {out_dur:.0f}s "
                f"(transitions, zooms, windowed stylize passes, motion "
                f"graphics and sound events together) — one every "
                f"{out_dur / devices:.1f}s. Each kind may look reasonable on "
                "its own; at this rate the picture never settles long enough "
                "for a peak to read as one. Group devices into fewer, "
                "stronger hits on the beats that carry the piece and let the "
                "frame breathe between them.")

    # ── the PEAK, not the average ────────────────────────────────────────
    # The rate check above is blind to simultaneity by construction, and a
    # list of requests ("zoom + flash + shake + glow + speed ramp + colour")
    # is exactly the input that invites one moment to carry all of them. See
    # MAX_SIMULTANEOUS_DEVICES. Windowed devices only — a global pass is a
    # look, not a moment — and no `ask` suppression: the user asked for the
    # devices, never for them to land on the same half-second. A reel allows
    # one declared composite hit (punch + flash + shake under a camera move)
    # up to REEL_MAX_SIMULTANEOUS_DEVICES.
    if out_dur > 4:
        pile = _densest_moment(
            [(_num(z.get("start")), _num(z.get("end")),
              f"zoom {z.get('id')}") for z in zooms]
            + [(_num(s.get("start")), _num(s.get("end")),
                f"{s.get('kind') or 'a'} stylize ({s.get('id')})")
               for s in stylize if s.get("start") is not None])
        if pile and len(pile[2]) > limits["max_simultaneous"]:
            lo, hi, labels = pile
            add(f"{len(labels)} full-frame devices are live at the same time "
                f"({', '.join(sorted(labels))}) over {lo:.1f}-{hi:.1f}s — "
                f"one {hi - lo:.1f}s moment carrying all of them while the "
                f"other {out_dur - (hi - lo):.0f}s of the video carry none. "
                "Simultaneous effects do not add up, they cancel: the viewer "
                "sees one blown-out instant, not five ideas. SPREAD them "
                "across the moments that earn them — the request was for "
                "several devices, not for several at once — or keep the one "
                "that carries this beat and remove the rest.")

    return found


def audit_line(findings, limit=4):
    """One compact ADVISORY string for a tool result, or '' when clean."""
    if not findings:
        return ""
    head = findings[:limit]
    more = len(findings) - len(head)
    line = (" TASTE NOTES (advisory: keep if intentional — craft "
            "observations, not defects; they never block completion or "
            "export): ") + "; ".join(head)
    if more:
        line += f"; (+{more} more)"
    return line + (" Change one only if you agree it hurts THIS edit. "
                   "Re-render only if you change something.")


# ════════════════════════════════════════════════════════════════════════
#  Device ledger and budget governor (Wave 0, track 0C)
# ════════════════════════════════════════════════════════════════════════
#
# ROADMAP §3 "Default device budgets" as code: every creative device counts
# against its family's budget for the piece's format pack and intensity
# (calm / designed / charged), and every write that touches a device layer
# returns one ledger line, e.g.
#   punctuation 1/2 · matte 1/2 · depth 1/1 · zoom 0 · sfx 0
# Budgets are ADVISORY like everything else in this module: over_budget()
# names what to thin, never what to add. Zooms and sounds are optional,
# never defaults (owner rule 3): their counts are reported, and a budget is
# shown only where a ceiling exists (sfx in a talking head: at most 2); a
# missing zoom or sound is never a shortfall.

# Format packs (2F refines these): C talking head with no track, A speech /
# quote, B trend desk on a user track, F essay / sizzle on a user track.
FORMAT_PACKS = ("C", "A", "B", "F")
LEDGER_FAMILIES = ("punctuation", "matte", "depth", "zoom", "sfx")
# Card family -> ledger family.
_CARD_LEDGER = {"punctuation": "punctuation", "matte_fx": "matte",
                "type_depth": "depth", "camera": "zoom", "sfx": "sfx",
                "transition": "transition", "composite": "composite",
                "finish": "finish", "rhythm": "rhythm", "layout": "layout",
                "world": "world"}
# fx type -> ledger family, for items written without a device card.
_FX_TYPE_LEDGER = {"accent": "punctuation", "strobe": "punctuation",
                   "subject": "matte", "background": "matte",
                   "type_window": "depth", "region": "composite",
                   "grade_window": "finish", "finish": "finish",
                   "junction": "transition"}

# "designed" per-short ceilings (ROADMAP §3). An int is a count; a
# ("per_s", x) pair scales with the program; ("every_s", s) is one per s
# seconds (at least 1); None means counted, no ceiling (optional devices
# and sections the planner governs).
DEVICE_BUDGETS = {
    "C": {"punctuation": 2, "matte": 2, "depth": ("every_s", 7.0),
          "zoom": None, "sfx": 2},
    "A": {"punctuation": ("per_s", 0.5), "matte": 3,
          "depth": ("every_s", 7.0), "zoom": None, "sfx": None},
    "B": {"punctuation": None, "matte": 4, "depth": ("every_s", 4.0),
          "zoom": None, "sfx": None},
    "F": {"punctuation": None, "matte": ("every_s", 8.0), "depth": 1,
          "zoom": None, "sfx": None},
}
LEDGER_SEP = " · "
# Families that are never a default and never a target (owner rule 3).
OPTIONAL_FAMILIES = ("zoom", "sfx")


def infer_format(edl, index=None):
    """The format pack when none is set: a user track makes it a trend desk
    (B); anything else is a talking head (C) — the strictest budgets."""
    music = [m for m in (edl or {}).get("music") or []
             if isinstance(m, dict) and not m.get("mute")]
    return "B" if music else "C"


def _budget_value(spec, dur, intensity):
    if spec is None:
        return None
    if isinstance(spec, tuple):
        kind, x = spec
        n = (int(dur * x) if kind == "per_s"
             else max(1, int(dur // x)))
    else:
        n = int(spec)
    if intensity == "calm":
        return -(-n // 2)
    if intensity == "charged":
        return n + (-(-n // 2))
    return n


def _card_family(device):
    if not device:
        return None
    try:
        import devices
        card = devices.card(device)
    except Exception:  # noqa: BLE001 — a bad card set never breaks a write
        return None
    return _CARD_LEDGER.get((card or {}).get("family"))


def device_counts(edl):
    """{ledger family: count} for every device an EDL plays."""
    edl = edl or {}
    counts = {f: 0 for f in LEDGER_FAMILIES}
    fx = edl.get("effects") or {}
    counts["zoom"] += len(fx.get("zooms") or [])
    counts["sfx"] += len(edl.get("sfx") or [])
    for s in fx.get("stylize") or []:
        if isinstance(s, dict) and s.get("kind") == "flash":
            counts["punctuation"] += 1
    for t in edl.get("texts") or []:
        if isinstance(t, dict) and t.get("behind"):
            counts["depth"] += 1
    for m in edl.get("motion") or []:
        if isinstance(m, dict) and m.get("layer") == "behind_subject":
            counts["depth"] += 1
    for it in edl.get("fx") or []:
        if not isinstance(it, dict):
            continue
        fam = (_card_family(it.get("device"))
               or _FX_TYPE_LEDGER.get(it.get("type")))
        if fam:
            counts[fam] = counts.get(fam, 0) + 1
    return counts


class Ledger:
    """One EDL's device counts against its budgets."""

    def __init__(self, counts, budgets, fmt, intensity, dur):
        self.counts, self.budgets = counts, budgets
        self.fmt, self.intensity, self.duration_s = fmt, intensity, dur

    def line(self):
        bits = []
        for fam in LEDGER_FAMILIES:
            n, cap = self.counts.get(fam, 0), self.budgets.get(fam)
            # Zooms and sounds are optional, never defaults (owner rule 3):
            # their ceiling is shown only once it is exceeded, so the line
            # never reads as free slots to fill ("sfx 0/2").
            show_cap = cap is not None and (
                fam not in OPTIONAL_FAMILIES or n > cap)
            bits.append(f"{fam} {n}/{cap}" if show_cap else f"{fam} {n}")
        for fam, n in sorted(self.counts.items()):
            if fam not in LEDGER_FAMILIES and n:
                bits.append(f"{fam} {n}")
        return LEDGER_SEP.join(bits)

    def over_budget(self):
        notes = []
        for fam in LEDGER_FAMILIES:
            n, cap = self.counts.get(fam, 0), self.budgets.get(fam)
            if cap is not None and n > cap:
                notes.append(
                    f"{fam} {n}/{cap}: over the {self.intensity} budget for "
                    f"this {self.duration_s:.0f}s piece (format "
                    f"{self.fmt}) — thin to the moments that earn it")
        return notes

    def as_dict(self):
        return {"format": self.fmt, "intensity": self.intensity,
                "counts": dict(self.counts), "budgets": dict(self.budgets),
                "line": self.line(), "over_budget": self.over_budget()}


def ledger(edl, intensity="designed", fmt=None, index=None):
    """The device ledger of an EDL (INTERFACES.md §6.3): ``.line()`` and
    ``.over_budget()``. ``fmt`` is a format pack (C, A, B, F; inferred when
    None); ``intensity`` one of calm, designed, charged."""
    if intensity not in ("calm", "designed", "charged"):
        raise ValueError("intensity is calm, designed or charged")
    fmt = fmt or infer_format(edl, index)
    table = DEVICE_BUDGETS.get(fmt)
    if table is None:
        # Wave 4 (4E): packs E, F, G, I, J from formats/<code>.json
        try:
            import format_packs
            table = format_packs.budgets(fmt)
        except Exception:  # noqa: BLE001
            table = None
    if table is None:
        raise ValueError(f"format pack is one of {FORMAT_PACKS}")
    try:
        from schemas import program_duration
        dur = float(program_duration(edl or {}) or 0.0)
    except Exception:  # noqa: BLE001
        dur = 0.0
    budgets = {fam: _budget_value(spec, dur, intensity)
               for fam, spec in table.items()}
    return Ledger(device_counts(edl), budgets, fmt, intensity, dur)


def write_ledger_note(prev_edl, new_edl, index=None):
    """The ledger line a write returns when it added or removed a device
    (zoom, sound, flash, text behind the subject, fx item) or changed an fx
    item; '' otherwise, so ordinary writes stay as short as before."""
    try:
        if device_counts(prev_edl) == device_counts(new_edl) and \
                ((prev_edl or {}).get("fx") or []) == \
                ((new_edl or {}).get("fx") or []):
            return ""
        led = ledger(new_edl, index=index)
    except Exception:  # noqa: BLE001 — a note never fails a write
        return ""
    over = led.over_budget()
    return ("LEDGER (advisory): " + led.line()
            + ("; " + "; ".join(over) if over else ""))

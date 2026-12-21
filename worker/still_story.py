"""A narration over one still picture (#2165, p6883, 20 Dec 2026).

p6883: a 566 s Hindi horror story read over one AI image. The First cut kept the
image in a window for 51 of 53 s, cut away twice for about a second (one an LAPD
car under "police case" in an Indian story) and laid no music: one static picture
with captions. The chain's B-roll follows a talking head's rhythm (1 s cutaways on
the words a scout names), which on a still leaves the picture frozen for tens of
seconds.

On a still (measured: the picture hardly changes from frame to frame across the
source) the story's pictures are planned for the WHOLE film instead:

  * one model call reads the kept story on the program clock and names, for every
    stretch the still would otherwise hold past STILL_MAX_S, a picture of what is
    said there, its query written for the story's own place and era (the model
    names the setting once and every query carries it: an Indian village police
    jeep, not a police car);
  * the pictures are found and checked by the same tools as every cutaway
    (source_broll, then the first film's picture check), held 2 to 3.5 s;
  * the still itself moves between them (slow eased zooms, alternating in and
    out), so no stretch is a frozen frame;
  * a bed from Valmera's licensed library is chosen for the story's mood
    (music_choose: signal shortlist and one model pick) and laid under the voice.

Nothing here reads what a customer typed; the measurement decides that the
picture is still, a model reads the story. Every step that fails leaves the cut
as it was and says so in the First cut's steps.
"""
import json
import re

STILL_CHANGE = 1.2        # mean grey-level change per 1/4 s under which a frame is "still" (of 255)
STILL_SHARE = 0.9         # this share of the source's frames still = a picture, not footage
STILL_MAX_S = 5.0         # the still never holds longer than this between pictures
PICTURE_S = (2.0, 3.5)    # a found picture's time on screen
ZOOM_MIN_S = 1.2          # a stretch of the still shorter than this keeps its frame
ZOOM_STRENGTH = 0.12      # a slow push the viewer feels (add_zoom's default is 0.15)

SYSTEM = (
    "You plan the pictures of a short vertical film made from a story that is read "
    "over ONE still image. The viewer must never look at the still for more than "
    f"{STILL_MAX_S:g} seconds. You get the story as it plays (program seconds) and "
    "the stretches that still need a picture. First name the story's SETTING: its "
    "country or region, place and era, from what is said (a story told in Hindi about "
    "a village is set in India unless it says otherwise). Then, for each stretch, "
    "name one or two pictures of what is said in it, each at the program second "
    "where it should appear (inside the stretch, at least 2 s apart), with a 3 to 7 "
    "word English stock-footage query describing what the shot SHOWS, literally, and "
    "written for the SETTING (\"Indian police jeep at night\", never just \"police "
    "car\"). Never a famous person, a logo or a picture from another country or era "
    "than the story's. Also give the MOOD of the story in 2 to 4 words for its music "
    "(\"slow dark suspense\"). Answer JSON only: {\"setting\": \"...\", \"mood\": "
    "\"...\", \"pictures\": [{\"stretch\": <n>, \"at\": <program s>, \"query\": "
    "\"...\"}]}.")


def is_still(curve):
    """Is the source one still picture (or very nearly)? ``curve`` is
    first_cut._motion_curve's (times, change, luma)."""
    if not curve:
        return False
    try:
        import numpy as np
        change = np.asarray(curve[1], dtype=float)[1:]
    except Exception:  # noqa: BLE001
        return False
    if change.size < 20:
        return False
    return float((change < STILL_CHANGE).mean()) >= STILL_SHARE


def still_stretches(prog, covered, start=0.0, longest=STILL_MAX_S):
    """[(a, b)] program stretches on the still longer than ``longest``
    between the windows already ``covered`` by pictures."""
    out, t = [], float(start)
    for a, b in sorted(covered) + [(prog, prog)]:
        if a - t > longest:
            out.append((round(t, 2), round(min(a, prog), 2)))
        t = max(t, b)
    return out


def plan_pictures(stretches, answer, prog):
    """The source_broll moments for a model ``answer`` (already parsed), each
    inside its stretch, at least 2 s apart, PICTURE_S long; and the setting."""
    setting = " ".join(str((answer or {}).get("setting") or "").split())[:80]
    rows = []
    for p in (answer or {}).get("pictures") or []:
        if not isinstance(p, dict):
            continue
        try:
            k = int(p.get("stretch"))
            at = float(p.get("at"))
        except (TypeError, ValueError):
            continue
        q = " ".join(str(p.get("query") or "").split())[:90]
        if not q or not 0 <= k < len(stretches):
            continue
        a, b = stretches[k]
        at = min(max(at, a + 0.3), b - PICTURE_S[0])
        if at < a:
            continue
        rows.append((k, at, q))
    rows.sort(key=lambda r: r[1])
    out, last_end = [], -1.0
    for k, at, q in rows:
        if at < last_end + 0.5:
            continue
        a, b = stretches[k]
        dur = min(PICTURE_S[1], max(PICTURE_S[0], (b - a) / 2.0), b - at, prog - 1.0 - at)
        if dur < PICTURE_S[0] - 1e-6:
            continue
        out.append({"query": q, "at": round(at, 2), "duration_s": round(dur, 2),
                    "purpose": f"show what the story says here ({setting or 'its setting'})"})
        last_end = at + dur
    return out, setting


def zoom_spans(prog, covered, start=0.0):
    """[(a, b)] stretches of the still between pictures, for its slow moves."""
    out, t = [], float(start)
    for a, b in sorted(covered) + [(prog, prog)]:
        if a - t >= ZOOM_MIN_S:
            out.append((round(t, 2), round(a, 2)))
        t = max(t, b)
    return out


def _story_lines(ctx, edl):
    import device_planner
    words = device_planner.program_words(edl, ctx.index or {})
    lines, cur, t0 = [], [], None
    for w in words:
        if t0 is None:
            t0 = float(w["t0"])
        cur.append(str(w.get("w") or "").strip())
        if float(w["t1"]) - t0 >= 4.0:
            lines.append(f"[{t0:.1f}-{float(w['t1']):.1f}] " + " ".join(cur))
            cur, t0 = [], None
    if cur:
        lines.append(f"[{t0:.1f}-{float(words[-1]['t1']):.1f}] " + " ".join(cur))
    return lines


def _ask(ctx, spend, lines, stretches):
    import claude_lane
    import first_cut_models
    import llm
    model = getattr(ctx, "first_cut_model", None)
    if not model or not first_cut_models.available(model):
        return None
    user = ("Story (program seconds):\n" + "\n".join(lines)[:20000] + "\n\nStretches that need a picture:\n"
            + "\n".join(f"{n}: {a:.1f}-{b:.1f} s" for n, (a, b) in enumerate(stretches)))
    resp = claude_lane.create(model, [{"role": "system", "content": SYSTEM},
                                      {"role": "user", "content": user}],
                              max_tokens=4000, effort="low")
    text = resp.choices[0].message.content or ""
    spend["usd"] += float(getattr(resp.usage, "provider_cost_usd", 0) or 0)
    llm.record("first_cut_still_story", {"model": model, "stretches": len(stretches)},
               {"content": text}, resp.usage)
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else None


def _bed(ctx, prog, mood, setting):
    """A bed from the licensed library for the story's mood, under the voice."""
    import music_choose
    edl = ctx.latest_edl()["json"]
    if edl.get("music"):
        return None
    film = {"kind": "story", "duration_s": round(prog, 1), "turns": [],
            "pace": {"cuts10": 3.0}, "speech_share": 0.9,
            "brief": f"a story read over pictures; mood: {mood or 'story'}; setting: {setting or 'unknown'}"[:300]}
    choice = music_choose.choose(film, ctx=ctx)
    if not choice:
        return None
    return music_choose.place(ctx, choice)


def fill(ctx, steps, started, run, spend, hook_end):
    """Pictures across the whole film, slow moves on the still between them and a
    bed. Returns the list of what it added (for the First cut's summary)."""
    import first_cut_visual as fcv
    import schemas
    added = []
    try:
        edl = ctx.latest_edl()["json"]
        prog = float(schemas.program_duration(edl))
    except Exception:  # noqa: BLE001
        return added
    start = max(float(hook_end or 0.0), 0.8)
    stretches = still_stretches(prog, fcv.covered(ctx), start=start)
    setting, mood = "", ""
    if stretches:
        try:
            answer = _ask(ctx, spend, _story_lines(ctx, edl), stretches)
        except Exception as exc:  # noqa: BLE001 - the still keeps its moves and bed
            steps.append({"tool": "still_story_plan", "ok": False,
                          "note": f"{type(exc).__name__}: {str(exc)[:140]}"})
            answer = None
        moments, setting = plan_pictures(stretches, answer, prog)
        mood = " ".join(str((answer or {}).get("mood") or "").split())[:60]
        print(f"[first_cut] still story: {len(stretches)} stretches, {len(moments)} "
              f"pictures, setting {setting!r}, mood {mood!r}", flush=True)
        if moments:
            import stock
            from tools_ext.broll_tools import MAX_MOMENTS
            kind = "video" if stock.video_available() else "photo"
            specs = [dict(m, id=f"st{n}", kind=kind) for n, m in enumerate(moments, 1)]
            first = {}
            keyed = fcv.keyed_video_providers() if kind == "video" else None
            if keyed:
                first["providers"] = keyed
            for off in range(0, len(specs), MAX_MOMENTS):
                batch = specs[off:off + MAX_MOMENTS]
                run(ctx, steps, "source_broll", dict(first, moments=batch, max=len(batch)), started)
            got = fcv.covered(ctx)
            missed = [dict(s, kind="any", id=s["id"] + "a") for s in specs
                      if not any(a - 0.35 <= s["at"] <= b for a, b in got)]
            for off in range(0, len(missed), MAX_MOMENTS):
                batch = missed[off:off + MAX_MOMENTS]
                run(ctx, steps, "source_broll", {"moments": batch, "max": len(batch)}, started)
            try:
                fcv.verify_broll(ctx, steps, started, run, spend)
            except Exception as exc:  # noqa: BLE001
                steps.append({"tool": "still_story_check", "ok": False,
                              "note": f"{type(exc).__name__}: {str(exc)[:140]}"})
            n = len(fcv.covered(ctx))
            if n:
                added.append(f"{n} pictures of what the story says")
    # the still moves between the pictures: slow eased zooms, in and out in turn
    moved = 0
    for k, (a, b) in enumerate(zoom_spans(prog, fcv.covered(ctx), start=0.0)):
        res = run(ctx, steps, "add_zoom", {"start": a, "end": b, "strength": ZOOM_STRENGTH,
                                           "mode": "ease", "cx": 0.5, "cy": 0.5 if k % 2 else 0.45,
                                           "purpose": "a slow move on the story's still"}, started)
        if str(res).startswith("EDL v"):
            moved += 1
    if moved:
        added.append("slow moves on the still between them")
    try:
        res = _bed(ctx, prog, mood, setting)
        if res and str(res).startswith("EDL v"):
            added.append("a music bed for the story's mood")
        elif res:
            steps.append({"tool": "still_story_bed", "ok": False, "note": str(res)[:160]})
    except Exception as exc:  # noqa: BLE001 - the film goes out without a bed, said in its steps
        steps.append({"tool": "still_story_bed", "ok": False,
                      "note": f"{type(exc).__name__}: {str(exc)[:140]}"})
    return added

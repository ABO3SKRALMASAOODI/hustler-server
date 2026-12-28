"""What a title must never cover, seen where the face detectors are blind (q1228 cause 3; #1239, #1898, #3703).

Measured on production's index before this change (read-only, 28 Dec 2026):
- p6949, an animated episode: the first cut's 21 s span had one spatial sample and it found no face, so the keep-out
  had nothing to avoid: the hook title covered both eyes from 0 to about 3 s, TOYS covered the lower face at 5.2 s,
  and the captions ran along the mouth.
- p6950, Minecraft: 64 samples, 0 faces, 64 with text boxes, all of them the hotbar at the bottom and small items;
  the game's menus (1.0, 12.1, 14.1 s) were neither face nor text, so the hook title and labels 03 and 04 sat on them.
- p6948, a real person: 3 samples, all with the face found; that miss is the placement (quality/title-1226).

The cascades and YuNet find photographed faces only. When the index's samples see no face over the stretch a film
uses, one look by the turn's vision model boxes, on a few frames of that stretch, every face or head (a person's or a
drawn, animated or game character's) and every menu, inventory, HUD panel, map or block of printed words. The boxes
join the index's spatial samples for this turn, marked ``seen_by: vision``: faces as faces, panels as text. Every
keep-out that reads the samples (the hook title and word graphics through motion_tools' measure, the captions'
placement, the crop's aim, the Director's type clearance) then sees them. Nothing here reads what anyone typed.
"""

import json
import os

SAMPLES = 8
PURPOSE = "subject_look"
NEAR_S = 1.5             # a vision sample this close speaks for a moment
MAX_BOXES = 6

SYSTEM = (
    "You mark, on video frames, what a title or caption laid over the picture must never cover. For each numbered "
    "frame, box: every face or head that is visible, of a person or of a drawn, animated or game character, its eyes, "
    "nose and mouth inside the box (kind \"face\"); and every game menu, inventory, HUD panel, map, chat box or block "
    "of printed words the picture itself shows (kind \"panel\"). Boxes are fractions of the frame, [x0, y0, x1, y1] "
    "from the top-left corner. Only what is in the picture; an empty list when there is nothing. Answer with JSON only.")


def blind(index, spans):
    """True when the index's spatial samples inside ``spans`` (source seconds) see no face: the detectors found
    nobody, or no sample speaks for the stretch at all."""
    samples = ((index or {}).get("spatial") or {}).get("samples") or []
    inside = [s for s in samples if any(float(a) - 0.5 <= float(s.get("t", -9)) <= float(b) + 0.5
                                        for a, b in spans)]
    if any(s.get("seen_by") == "vision" for s in inside):
        return False                      # already looked at this stretch
    return not any(s.get("faces") for s in inside)


def sample_times(spans, n=SAMPLES):
    total = sum(max(0.0, float(b) - float(a)) for a, b in spans)
    if total <= 0:
        return []
    out = []
    for k in range(n):
        want = total * (k + 0.5) / n
        for a, b in spans:
            a, b = float(a), float(b)
            if want <= b - a:
                out.append(round(a + want, 2))
                break
            want -= b - a
    return out


def _box(b):
    import object_locate
    return object_locate._clean_box(b)


def ask(frames, times, vision=None):
    """{frame index: {"faces": [...], "panels": [...]}} from one look, or None when no model answered."""
    if vision is None:
        import llm
        vision = llm.ask_vision
    listing = "\n".join(f"frame {i + 1}: t={t:.2f}s" for i, t in enumerate(times))
    prompt = (f"{len(frames)} frames of the same video, in order:\n{listing}\n"
              'Answer {"frames": [{"frame": 1, "boxes": [{"kind": "face", "box": [x0, y0, x1, y1]}, '
              '{"kind": "panel", "box": [...]}]}, ...]} with one entry per frame.')
    answer = vision(prompt, frames, max_tokens=1800, purpose=PURPOSE,
                    image_names=[f"t={t:.2f}" for t in times], reasoning_effort="low", system=SYSTEM)
    import object_locate
    data = object_locate._json(answer)
    if data is None:
        return None
    out = {}
    for row in data.get("frames") or []:
        try:
            i = int(row.get("frame")) - 1
        except (TypeError, ValueError):
            continue
        if not 0 <= i < len(times):
            continue
        got = {"faces": [], "panels": []}
        for b in (row.get("boxes") or [])[:MAX_BOXES]:
            if not isinstance(b, dict):
                continue
            box = _box(b.get("box"))
            if box:
                got["faces" if b.get("kind") == "face" else "panels"].append([round(v, 4) for v in box])
        out[i] = got
    return out


def see(ctx, spans, vision=None, n=SAMPLES):
    """Look at ``spans`` (source seconds) when the index is blind there; the boxes join ctx.index's spatial samples.
    Returns a report {looked, times, faces, panels} (looked False with the reason when it did not look). Never
    raises: a film is never lost to this look."""
    rep = {"looked": False}
    try:
        index = getattr(ctx, "index", None)
        if not isinstance(index, dict) or not spans:
            return dict(rep, why="no index")
        if not blind(index, spans):
            return dict(rep, why="the detectors see a face here")
        src = ctx.proxy_path()
        times = sample_times(spans, n)
        import object_locate
        frames, kept = [], []
        for i, t in enumerate(times):
            p = object_locate.grab(src, t, os.path.join(ctx.workdir, f"subject_{i}.jpg"))
            if p:
                frames.append(p)
                kept.append(t)
        if not frames:
            return dict(rep, why="no frame could be read")
        try:
            got = ask(frames, kept, vision=vision)
        finally:
            for p in frames:
                try:
                    os.remove(p)
                except OSError:
                    pass
        if got is None:
            return dict(rep, why="no vision model answered", times=kept)
        spatial = index.setdefault("spatial", {}) if isinstance(index.get("spatial"), dict) else None
        if spatial is None:
            index["spatial"] = spatial = {}
        samples = list(spatial.get("samples") or [])
        nf = npn = 0
        for i, t in enumerate(kept):
            row = got.get(i) or {"faces": [], "panels": []}
            nf += len(row["faces"])
            npn += len(row["panels"])
            samples.append({"t": t, "faces": row["faces"], "text": row["panels"], "seen_by": "vision"})
        spatial["samples"] = sorted(samples, key=lambda s: float(s.get("t", 0)))
        rep = {"looked": True, "times": kept, "faces": nf, "panels": npn}
        print(f"[subject_look] {json.dumps(rep)}", flush=True)
        return rep
    except Exception as exc:  # noqa: BLE001
        return dict(rep, why=f"{type(exc).__name__}: {str(exc)[:120]}")


def boxes_near(index, src_t, near_s=NEAR_S):
    """Faces and panels the vision look boxed nearest ``src_t`` (source fractions), or None when no look speaks
    for that moment."""
    samples = [s for s in ((index or {}).get("spatial") or {}).get("samples") or []
               if s.get("seen_by") == "vision" and abs(float(s.get("t", -99)) - float(src_t)) <= near_s]
    if not samples:
        return None
    s = min(samples, key=lambda r: abs(float(r["t"]) - float(src_t)))
    return [tuple(b) for b in (s.get("faces") or []) + (s.get("text") or [])]

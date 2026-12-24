"""The black-and-white past follows the story, not a time span (9 Dec 2026, Raj Shamani rating, cause 8).

The past finish covered 34-87% of the delivered films and graded the present interview with it, so today's studio read as
fake archive (17: the studio passed off as the first episode). Now:

  - the take, the interview as it is recorded today, stays in its own colour (``take_past`` is empty);
  - a found picture takes the past finish only where the story is told in the past (the sentences the script's model
    read as past, ``past_segs``) AND the picture itself shows that past: archival footage or a photograph from that
    time. A model reads the pictures' provenance against the story (one call a film, cached); nothing here reads a
    word list;
  - a section finish the Director printed on a memory surface (gate, projector, tape, bloom...) is laid only over the
    frames of such pictures; elsewhere the film keeps its colour.
"""
import hashlib
import importlib.util
import json
import os
import sys

# the finish surfaces that say "the past" (worker/scene/palette/finish.py names; the coherence lane's MEMORY_SURFACES)
MEMORY = ("mono", "gate", "projector", "vhs", "crt", "xerox", "bloom", "rew", "paper")

SYSTEM = ("You read a short film's story and the provenance of each found picture placed over it. For each picture say "
          "whether it shows THE PAST THE SPEAKER IS TELLING: archival footage, an old photograph, a recording made at "
          "that earlier time (his first episode, a vlog from years ago, an event of that era). A picture made today or "
          "showing the present (the interview's own studio, a present-day street, a current product, a recent upload "
          "about something current) is NOT the past, even under a sentence told in the past tense. Judge from the "
          "picture's title, channel, description and date against what the sentence tells. Answer JSON only: "
          '{"pictures": [{"id": number, "past": true|false, "why": "a few words"}]}')


def sentence_text(seg):
    if isinstance(seg, dict):
        return str(seg.get("text") or seg.get("t") or " ".join(str(w.get("w") if isinstance(w, dict) else w)
                                                                 for w in seg.get("words") or []))
    return str(seg)


def provenance(rec):
    src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
    ev = rec.get("source_evidence") if isinstance(rec.get("source_evidence"), dict) else {}
    out = {"title": src.get("title") or ev.get("title") or rec.get("title"),
           "channel": src.get("channel") or ev.get("channel") or rec.get("credit"),
           "date": src.get("upload_date") or ev.get("upload_date") or rec.get("upload_date") or rec.get("date"),
           "description": str(src.get("description") or ev.get("description") or "")[:300],
           "shows": rec.get("shows") or rec.get("subject"), "clause": rec.get("clause")}
    return {k: v for k, v in out.items() if v}


def shell_ask():
    """The shell's model call (_shell/llm.py), loaded by its path under its own name: a podcast build that fetched
    photographs has the worker's llm module under the name 'llm', which has no ask (Raj Shamani 09 remake, 10 Dec:
    every first build stopped in score and only its resume went on)."""
    name = "valmera_shell_llm"
    if name not in sys.modules:
        shell = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "_shell")
        if shell not in sys.path:
            sys.path.append(shell)
        path = os.path.join(shell, "llm.py")
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[name] = mod
    return sys.modules[name].ask


def past_pictures(segments, past_segs, rows, interview=None, ask=None, cache_dir=None):
    """{picture path: True when it shows the past the story tells}. ``rows``: [(sentence index, rec)] for the pictures
    over sentences told in the past (only those are asked about; every other picture is the present). ``ask``: the
    model call (llm.ask's signature); no answer leaves every picture in colour, the present."""
    rows = [(int(i), rec) for i, rec in rows if int(i) in set(past_segs or ()) and rec.get("path")]
    if not rows:
        return {}
    lines = [f"Interview: {json.dumps(interview or {}, ensure_ascii=False)}", "", "Story (sentences told in the past are marked PAST):"]
    for i, s in enumerate(segments):
        lines.append(f"S{i}{' PAST' if i in set(past_segs) else ''}: {sentence_text(s)[:400]}")
    lines += ["", "Pictures:"]
    ids = {}
    for n, (i, rec) in enumerate(rows):
        ids[n] = rec["path"]
        lines.append(f"{n}: over S{i}; " + json.dumps(provenance(rec), ensure_ascii=False))
    content = "\n".join(lines)
    key = hashlib.sha256((SYSTEM + content).encode()).hexdigest()[:16]
    path = os.path.join(cache_dir, f"past_pictures-{key}.json") if cache_dir else None
    if path and os.path.isfile(path):
        try:
            return json.load(open(path))
        except (OSError, ValueError):
            pass
    if ask is None:
        ask = shell_ask()
    got = {}
    try:
        text, _use = ask(SYSTEM, content, effort="low", max_tokens=4000)
        js = _json(text)
        for p in (js or {}).get("pictures") or []:
            if isinstance(p, dict) and isinstance(p.get("id"), int) and p["id"] in ids:
                got[ids[p["id"]]] = p.get("past") is True
    except Exception:       # noqa: BLE001 - no reading: every picture keeps its colour, the present
        return {}
    if path:
        try:
            with open(path + ".part", "w") as f:
                json.dump(got, f)
            os.replace(path + ".part", path)
        except OSError:
            pass
    return got


def _json(text):
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        import llm
        return llm.json_block(text)


def memory_surface(ask):
    """The memory surface a finish ask prints, or None (a colour, a screen, a frame re-render)."""
    try:
        from scene.palette.finish import surface_of
    except Exception:       # noqa: BLE001 - outside the engine: the names as written
        def surface_of(x):
            return str(x or "mono").lower()
    dev = str(ask.get("dev") or "").lower()
    if dev not in ("finish", "surface", "section", "mono", "gate", "bloom", "projector", "vhs", "rew", "paper", "xerox", "crt"):
        return None
    s = ask.get("surface") or ask.get("mode") or ask.get("as") or (ask.get("args") or {}).get("surface") or (dev if dev != "finish" else None)
    s = surface_of(s) if s else "mono"
    return s if s in MEMORY else None


def past_finishes(asks, past_spans):
    """The Director's asks with every memory-surface finish laid only over ``past_spans`` ([(f0, f1)]: the frames of
    pictures that show the past the story tells), one ask a run; a memory finish over none of them leaves (the present
    keeps its colour). Returns (asks, notes)."""
    out, notes = [], []
    for a in asks:
        surf = memory_surface(a)
        f = a.get("f")
        if not surf or not (isinstance(f, (list, tuple)) and len(f) == 2):
            out.append(a)
            continue
        lo, hi = int(f[0]), int(f[1])
        runs = sorted((max(lo, p0), min(hi, p1)) for p0, p1 in past_spans if p0 < hi and lo < p1)
        merged = []
        for p0, p1 in runs:
            if merged and p0 <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], p1)
            elif p1 - p0 >= 6:
                merged.append([p0, p1])
        if not merged:
            notes.append(f"{a.get('id')}: {surf} over [{lo}, {hi}) shows no picture of the past: the present keeps its colour")
            continue
        for k, (p0, p1) in enumerate(merged):
            out.append(dict(a, f=[p0, p1], id=a.get("id") if k == 0 else f"{a.get('id')}p{k}"))
        notes.append(f"{a.get('id')}: {surf} laid on {merged} (the pictures of the past), not [{lo}, {hi})")
    return out, notes

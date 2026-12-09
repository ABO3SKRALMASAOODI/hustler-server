"""Who is who on screen: every name super, the opening and the payoff on the person who says the words.

The 9 Dec 2026 rating (Raj Shamani, cause 7): film 18 put the super "COLIN" on Samir, because the script model named
the turn from the words alone and nothing looked at the face; films 01, 07 and 13 opened for 5-24 frames on a host
listening while the guest's hook played; payoffs landed on the listener (03, 09, 19, 21).

Three readings, each doing what it is good at:

  signal  wf1_speaker tracks every face of the take, groups one person across the show's cameras by his SFace
          embedding and says who talks when (each mouth against the voice). On that episode the same person scored
          0.85-0.90 between films 18 and 19, two different people 0.29 at most.
  cast    once an episode (cast.json beside the run's transcript, shared by every short): a model reads the
          transcript for moments where a named person is surely the one talking (asked by name and answering, saying
          who he is); the signal reads the face that talks at each moment. The episode's names then come with faces.
  model   a talking face the cast cannot name is named by one small call for the film: a few pictures of each face,
          what was said stretch by stretch with who was on screen and who talked, the source's title, channel and
          description, the people the cast and the script name, and the faces' similarity to the cast. It reads the
          conversation and the context; it never names anyone from his features.

Then repair, never refuse: a super sits on the face that talks, with that face's name (the turn's label corrected
when it names someone else); a turn whose voice is never on screen has its super moved to where its owner talks; the
opening and the payoff show the person speaking them (the show's cut retimed onto the turn, the picture slipped inside
his own framing, or reframed on him in a wide shot). Every super leaves a row for the record: f, text, the face on
screen, agree or repaired.
"""
import base64
import hashlib
import io
import json
import os
import subprocess
import time

CONTRACT = 1
MATCH = 0.363           # SFace's published threshold for one identity (wf1_speaker.identities)
MARGIN = 0.08           # a face is the cast member it matches best by at least this much over the next one
SLIP_MAX_S = 2.0        # the longest stretch whose picture may slip inside the talker's own framing (lips run free)
TALK_MIN_S = 0.8        # a face carries a turn when it is the visible talker this long inside it
MOMENTS_EACH = 4        # cast moments read for each person ...
MOMENTS_MAX = 12        # ... and for the episode
CAST_RETRY_S = 600      # a cast that could not be read is asked again after this long (one fault, not a verdict)


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _key(pid):
    return None if pid is None else str(pid)


def _norm(name):
    return " ".join(str(name or "").casefold().split())


def same_person(label, name):
    """A turn's label and a face's name agree when one name holds the other ("Raj" and "Raj Shamani")."""
    a, b = _norm(label).split(), _norm(name).split()
    if not a or not b:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return all(w in long_ for w in short)


# ----------------------------------------------------------------------------------------------- the take's people

def take_people(cuts):
    """{person id: {emb, talk_s, seen_s, looks}} over the take (wf1_speaker.read_take's cuts): his SFace vector (the
    mean of his shots'), how long he is the visible talker, how long he is on screen, and a few looks
    [t, x0, y0, x1, y1] to cut a picture of him from (his longest shots first)."""
    import wf1_speaker
    acc = {}

    def row(p):
        return acc.setdefault(_key(p), dict(embs=[], talk_s=0.0, seen_s=0.0, looks=[]))
    for c in cuts or []:
        for s in c.get("spans") or []:
            d = max(float(s["t1"]) - float(s["t0"]), 0.0)
            if s.get("shown") is not None:
                row(s["shown"])["seen_s"] += d
            if s.get("who") == "speaker" and s.get("person") is not None:
                row(s["person"])["talk_s"] += d
        for p in c.get("people") or []:
            r = row(p["person"])
            if p.get("emb"):
                r["embs"].append(p["emb"])
            r["looks"].extend((int(p.get("frames") or 0), lk) for lk in p.get("looks") or [])
    out = {}
    for pid, r in acc.items():
        emb = wf1_speaker.mean_embedding(r["embs"])
        looks = [lk for _, lk in sorted(r["looks"], key=lambda x: -x[0])]
        out[pid] = dict(emb=[round(float(x), 4) for x in emb] if emb is not None else None,
                        talk_s=round(r["talk_s"], 2), seen_s=round(r["seen_s"], 2), looks=looks[:3])
    return out


def turn_talkers(cuts, turns):
    """Each turn's visible talker by signal (the person whose mouth carries most of it, at least TALK_MIN_S or half
    the turn), or None when its voice is off camera. turns: [{start, end}] in take seconds."""
    out = []
    for t in turns:
        a, b = float(t["start"]), float(t["end"])
        tally = {}
        for c in cuts or []:
            for s in c.get("spans") or []:
                if s.get("who") == "speaker" and s.get("person") is not None:
                    ov = min(b, float(s["t1"])) - max(a, float(s["t0"]))
                    if ov > 0:
                        tally[_key(s["person"])] = tally.get(_key(s["person"]), 0.0) + ov
        best = max(tally, key=tally.get) if tally else None
        out.append(best if best is not None and tally[best] >= min(TALK_MIN_S, 0.5 * (b - a)) else None)
    return out


def conversation(cuts, words, most=80):
    """What was said stretch by stretch, with the face on screen and the face talking ("off camera" when the voice is
    nobody's on screen): [{t, on_screen, talking, said}] (take seconds). The evidence a model names faces from: what
    each says while he talks on screen, and what was said to him just before."""
    rows = []
    for c in cuts or []:
        for s in c.get("spans") or []:
            t0, t1 = float(s["t0"]), float(s["t1"])
            said = " ".join(str(w["w"]) for w in words or [] if t0 <= (float(w["start"]) + float(w["end"])) / 2 < t1)
            talking = (_key(s.get("person")) if s.get("who") == "speaker" and s.get("person") is not None
                       else "off camera" if s.get("who") == "listener" else None)
            shown = _key(s.get("shown"))
            if rows and rows[-1]["on_screen"] == shown and rows[-1]["talking"] == talking:
                rows[-1]["t"][1] = round(t1, 2)
                rows[-1]["said"] = " ".join(x for x in (rows[-1]["said"], said) if x)
            else:
                rows.append(dict(t=[round(t0, 2), round(t1, 2)], on_screen=shown, talking=talking, said=said))
    return rows[:most]


# ---------------------------------------------------------------------------------------------------- pictures

def _image_part(img):
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85)
    return dict(type="image", source=dict(type="base64", media_type="image/jpeg", data=base64.b64encode(buf.getvalue()).decode()))


def face_picture(ff, src, look, folder, side=320):
    """A head-and-shoulders picture of one look [t, x0, y0, x1, y1] (frame fractions) of src, as an image part."""
    from PIL import Image
    os.makedirs(folder, exist_ok=True)
    t = float(look[0])
    still = os.path.join(folder, f"look_{_digest([src, t])[:16]}.jpg")
    if not os.path.isfile(still):
        subprocess.run([ff, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1", "-q:v", "3", still],
                       check=True, timeout=120)
    with Image.open(still) as im:
        w, h = im.size
        x0, y0, x1, y1 = [float(v) for v in look[1:5]]
        fw, fh = (x1 - x0) * w, (y1 - y0) * h
        box = (max(0, int(x0 * w - 0.9 * fw)), max(0, int(y0 * h - 0.5 * fh)),
               min(w, int(x1 * w + 0.9 * fw)), min(h, int(y1 * h + 1.6 * fh)))
        crop = im.crop(box)
        crop.thumbnail((side, side))
        return _image_part(crop)


# ------------------------------------------------------------------------------------------------- the cast

CAST_PROMPT = """You read a whole podcast or interview transcript to learn which voice belongs to which person, so that a film of it can put each name on the right face. The transcript is in lines, each opening with its second in the source; '>>' marks a change of speaker where the captions mark one (often they do not).

Return JSON only: {"people": [{"name": the full name as the source spells it, "role": "host", "guest" or "other"}], "moments": [{"name": one of those names, "t0": second, "t1": second, "why": what in the conversation shows it, in a few words}]}.

people: everyone who speaks in it. moments: up to four for each person, each 3 to 10 seconds INSIDE that person's own speech, where the conversation itself shows he is the one talking: he is asked by name and this is his answer; he says his own name; he speaks of himself in a way only he can (his own company, his own show, his own past as the description tells it); another speaker answers him by name right after. Never place a moment from the order of turns alone, and never on the question that names him (someone else is talking there). A person nothing shows gets no moments."""


def transcript_lines(words, every=12.0, most=30000):
    """The episode's words [(t, w)] as lines '[t] words', a new line every `every` seconds or where '>>' marks a
    change of speaker."""
    lines, cur, t0 = [], [], None
    for t, w in list(words)[:most]:
        t = float(t)
        if cur and (str(w).lstrip().startswith(">>") or t - t0 >= every):
            lines.append(f"[{t0:.1f}] " + " ".join(cur))
            cur = []
        if not cur:
            t0 = t
        cur.append(str(w))
    if cur:
        lines.append(f"[{t0:.1f}] " + " ".join(cur))
    return "\n".join(lines)


def show_cuts(ff, clip, dur):
    """The camera shots of a short clip [(t0, t1)], from ffmpeg's scene score (a cut is a picture that changes)."""
    r = subprocess.run([ff, "-hide_banner", "-i", clip, "-an", "-vf", "select='gt(scene,0.3)',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=300)
    ts = []
    for line in (r.stderr or "").splitlines():
        if "pts_time:" in line:
            try:
                ts.append(float(line.split("pts_time:")[1].split()[0]))
            except (IndexError, ValueError):
                pass
    edges = [0.0, *sorted(t for t in ts if 0.2 < t < dur - 0.2), float(dur)]
    return [(a, b) for a, b in zip(edges, edges[1:]) if b - a > 0.2]


def talker_of(cuts):
    """The face that talks most in a clip read by wf1_speaker: (his SFace vector, seconds talking, a look) or None."""
    import wf1_speaker
    talk = {}
    for c in cuts or []:
        for s in c.get("spans") or []:
            if s.get("who") == "speaker" and s.get("person") is not None:
                talk[s["person"]] = talk.get(s["person"], 0.0) + float(s["t1"]) - float(s["t0"])
    if not talk:
        return None
    p = max(talk, key=talk.get)
    rows = [r for c in cuts for r in c.get("people") or [] if r["person"] == p]
    emb = wf1_speaker.mean_embedding([r["emb"] for r in rows if r.get("emb")])
    if emb is None:
        return None
    look = next((lk for r in sorted(rows, key=lambda r: -int(r.get("frames") or 0)) for lk in r.get("looks") or []), None)
    return emb, round(talk[p], 2), look


def read_moment(ff, source, t0, t1, folder, read_take=None):
    """The talking face of one moment of the episode source: (emb, talk_s, look in source seconds) or None."""
    import wf1_speaker
    read_take = read_take or wf1_speaker.read_take
    os.makedirs(folder, exist_ok=True)
    a = max(float(t0) - 0.3, 0.0)
    dur = float(t1) - float(t0) + 0.6
    clip = os.path.join(folder, f"moment_{a:.1f}.mp4")
    try:
        subprocess.run([ff, "-v", "error", "-y", "-ss", f"{a:.2f}", "-i", source, "-t", f"{dur:.2f}", "-vf", "scale=960:-2",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-c:a", "aac", "-ac", "1", clip],
                       check=True, timeout=300)
        got = talker_of(read_take(ff, clip, show_cuts(ff, clip, dur), dur))
    finally:
        if os.path.exists(clip):
            os.remove(clip)
    if got is None:
        return None
    emb, talk_s, look = got
    return emb, talk_s, ([round(a + float(look[0]), 3), *look[1:]] if look else None)


def consensus(embs):
    """The largest group of one person among a name's moment faces (pairwise SFace at MATCH or over): (mean, members)."""
    import numpy as np
    import wf1_speaker
    vs = [np.asarray(e, np.float32) for e in embs]
    best = []
    for i, v in enumerate(vs):
        grp = [j for j, u in enumerate(vs) if float(v @ u) >= MATCH]
        if len(grp) > len(best):
            best = grp
    return (wf1_speaker.mean_embedding([vs[j] for j in best]) if best else None), best


def episode_cast(run_dir, source, words_path, about, ff, llm, read_take=None, now=None):
    """The episode's people with their faces, read once a run and shared by its shorts (run_dir/cast.json, under a
    lock so one short reads it and the others wait for it): {key, people: [{name, role, emb, look, moments}], spend}.
    A cast that could not be read carries its fault and is asked again after CAST_RETRY_S."""
    import fcntl
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, "cast.json")
    with open(words_path, "rb") as f:
        raw = f.read()
    key = _digest([CONTRACT, CAST_PROMPT, hashlib.sha256(raw).hexdigest(), about])
    now = time.time() if now is None else now
    with open(os.path.join(run_dir, "cast.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                cached = json.load(f)
            if cached.get("key") == key and (not cached.get("fault") or now < float(cached.get("retry_at") or 0)):
                return cached
        except (OSError, ValueError):
            pass
        cast = dict(key=key, contract=CONTRACT, people=[], spend=[])
        try:
            words = json.loads(raw)
            content = f"About the source:\n{about}\n\nTranscript:\n{transcript_lines(words)}"
            text, use = llm.ask(CAST_PROMPT, content, effort="medium", max_tokens=4000)
            cast["spend"].append(dict(use, what="episode cast: who speaks when", stage="identity"))
            got = llm.json_block(text)
            got = got if isinstance(got, dict) else {}
        except Exception as e:  # noqa: BLE001 - the films name faces without the cast (the per-film reading) and ask again later
            cast.update(fault=repr(e)[:300], retry_at=now + CAST_RETRY_S)
            _save(path, cast)
            return cast
        people = [p for p in got.get("people") or [] if isinstance(p, dict) and str(p.get("name") or "").strip()]
        moments, per = [], {}
        for m in got.get("moments") or []:
            if not (isinstance(m, dict) and type(m.get("t0")) in (int, float) and type(m.get("t1")) in (int, float)):
                continue
            name = str(m.get("name") or "").strip()
            t0, t1 = float(m["t0"]), float(m["t1"])
            if not name or t1 - t0 < 1.0 or per.get(_norm(name), 0) >= MOMENTS_EACH or len(moments) >= MOMENTS_MAX:
                continue
            per[_norm(name)] = per.get(_norm(name), 0) + 1
            moments.append(dict(name=name, t0=t0, t1=min(t1, t0 + 12.0), why=str(m.get("why") or "")[:200]))
        folder = os.path.join(run_dir, "cast-moments")
        for m in moments:
            try:
                seen = read_moment(ff, source, m["t0"], m["t1"], folder, read_take=read_take)
            except Exception as e:  # noqa: BLE001 - a moment the signal cannot read leaves the others
                m["fault"] = repr(e)[:200]
                continue
            if seen:
                m["emb"], m["talk_s"], m["look"] = [round(float(x), 4) for x in seen[0]], seen[1], seen[2]
        for p in people:
            mine = [m for m in moments if _norm(m["name"]) == _norm(p["name"]) and m.get("emb")]
            emb, members = consensus([m["emb"] for m in mine])
            rows = [dict(t=[m["t0"], m["t1"]], why=m["why"], talk_s=m.get("talk_s"), agrees=i in members) for i, m in enumerate(mine)]
            look = next((mine[i]["look"] for i in members if mine[i].get("look")), None)
            cast["people"].append(dict(name=str(p["name"]).strip(), role=p.get("role"),
                                       emb=[round(float(x), 4) for x in emb] if emb is not None else None,
                                       look=look, moments=rows))
        # two names on one face: the name with more agreeing moments keeps it (the other is read again by the film)
        faced = [p for p in cast["people"] if p["emb"]]
        for i, p in enumerate(faced):
            for q in faced[i + 1:]:
                if p["emb"] and q["emb"] and _cos(p["emb"], q["emb"]) >= MATCH:
                    lose = min((p, q), key=lambda r: sum(1 for m in r["moments"] if m["agrees"]))
                    lose["shares_face_with"] = (q if lose is p else p)["name"]
                    lose["emb"] = None
        try:
            os.rmdir(folder)
        except OSError:
            pass
        _save(path, cast)
        return dict(cast, fresh=True)                            # this short read it: its spend is this short's


def _save(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _cos(a, b):
    import numpy as np
    return float(np.asarray(a, np.float32) @ np.asarray(b, np.float32))


def match_cast(people, cast):
    """{person id: (cast name, similarity, the table)} for each face the cast names by signal: the best cast face at
    MATCH or over and MARGIN over the next."""
    faces = [p for p in (cast or {}).get("people") or [] if p.get("emb")]
    out = {}
    for pid, row in people.items():
        if not row.get("emb") or not faces:
            continue
        sims = sorted(((round(_cos(row["emb"], f["emb"]), 3), f["name"]) for f in faces), reverse=True)
        top = sims[0]
        if top[0] >= MATCH and (len(sims) == 1 or top[0] - sims[1][0] >= MARGIN):
            out[pid] = (top[1], top[0], {n: s for s, n in sims})
        else:
            out[pid] = (None, top[0], {n: s for s, n in sims})
    return out


# ------------------------------------------------------------------------------------------- the film's names

NAME_PROMPT = """You tell who is who in one stretch of a podcast or interview, so the film puts the right name on each face.

You get: the source (title, channel, description); the people the episode's cast and the film's script name (the script named its turns from the words alone and is often wrong about which person talks); the faces the film shows, each with an id, a picture or two and how long it talks on screen; what was said stretch by stretch, with the face on screen and the face talking (measured from the mouths against the voice; "off camera" means the voice belongs to someone not on screen); and, when the episode's cast was read, how closely each face matches each cast member's face (SFace cosine: 0.36 or more is one person, two different people score about 0.0-0.3), with a picture of each cast member from elsewhere in the episode.

Name a face only from evidence: a name said to him just before he answers; a name he gives himself; how the others speak of him; which of them is the guest and which the host, read from who asks and who answers; a name printed on screen; the cast similarity; his clothes and seat matching a cast member's picture. Never name anyone from his facial features or from knowing what a public person looks like. A face the evidence cannot name gets null.

Return JSON only: {"people": [{"face": id, "name": the name as the cast or the script spells it, or null, "why": the evidence in one sentence}]}"""


def name_faces(people, ask_ids, cast, matched, evidence, about, participants, pictures, cast_pictures, llm):
    """One model call naming the faces `ask_ids`: ({id: (name or None, why)}, spend)."""
    faces = [dict(face=pid, talks_s=people[pid]["talk_s"], on_screen_s=people[pid]["seen_s"],
                  cast_similarity=(matched.get(pid) or (None, None, {}))[2]) for pid in ask_ids]
    data = dict(source=about, participants=participants,
                cast=[dict(name=p["name"], role=p.get("role")) for p in (cast or {}).get("people") or []],
                named_by_signal={pid: m[0] for pid, m in matched.items() if m[0]},
                faces=faces, conversation=evidence)
    content = [dict(type="text", text=json.dumps(data, ensure_ascii=False))]
    for pid in ask_ids:
        for part in pictures.get(pid) or []:
            content += [dict(type="text", text=f"face {pid}:"), part]
    for name, part in cast_pictures.items():
        content += [dict(type="text", text=f"cast member {name}, elsewhere in the episode:"), part]
    text, use = llm.ask(NAME_PROMPT, content, effort="medium", max_tokens=1500)
    got = llm.json_block(text)
    out = {}
    for r in (got.get("people") if isinstance(got, dict) else None) or []:
        if isinstance(r, dict) and _key(r.get("face")) in ask_ids:
            name = r.get("name")
            out[_key(r["face"])] = (str(name).strip() if isinstance(name, str) and name.strip() else None, str(r.get("why") or "")[:300])
    return out, [dict(use, what="who is who on screen", stage="identity")]


def read(cuts, words, turns, *, about="", participants=(), take_src=None, source=None, words_path=None, run_dir=None,
         work=None, ff="ffmpeg", llm=None, read_take=None, picture=face_picture):
    """The film's people: {contract, people: {id: {name, how, why, talk_s, seen_s}}, turns: [talker id per turn], cast,
    spend}. turns: [{start, end, speaker}] in take seconds. Names come from the episode's cast by signal first, then
    from one small model call for the faces that talk and are still unnamed; a face nothing names keeps None (its
    supers keep the turn's label, marked unverified). Cached in work/identity.json."""
    people = take_people(cuts)
    talkers = turn_talkers(cuts, turns)
    out = dict(contract=CONTRACT, people={}, turns=talkers, cast=None, spend=[])
    if not people or not any(p.get("emb") for p in people.values()):
        out["why"] = "the take's reading carries no face identities"
        return out
    cast = None
    if run_dir and source and words_path and os.path.isfile(words_path) and os.path.isfile(source) and llm is not None:
        try:
            cast = episode_cast(run_dir, source, words_path, about, ff, llm, read_take=read_take)
        except Exception as e:  # noqa: BLE001 - the film names its faces itself
            cast = dict(people=[], fault=repr(e)[:300])
    if cast and cast.get("fresh"):
        out["spend"].extend(cast.get("spend") or [])
    out["cast"] = dict(names=[p["name"] for p in (cast or {}).get("people") or []],
                       faced=[p["name"] for p in (cast or {}).get("people") or [] if p.get("emb")],
                       fault=(cast or {}).get("fault")) if cast else None
    cache = os.path.join(work, "identity.json") if work else None
    key = _digest([CONTRACT, NAME_PROMPT, {k: (v["emb"], v["talk_s"]) for k, v in people.items()}, turns,
                   [(p["name"], p.get("emb")) for p in (cast or {}).get("people") or []], about, list(participants)])
    if cache and os.path.isfile(cache):
        try:
            with open(cache) as f:
                saved = json.load(f)
            if saved.get("key") == key:
                return dict(saved["identity"], spend=out["spend"])
        except (OSError, ValueError):
            pass
    matched = match_cast(people, cast)
    for pid, row in people.items():
        name, sim, table = matched.get(pid) or (None, None, {})
        out["people"][pid] = dict(name=name, how="cast face" if name else None, similarity=sim, cast_similarity=table,
                                  why=(f"face matches the cast's {name} at {sim:.2f}" if name else None),
                                  talk_s=row["talk_s"], seen_s=row["seen_s"])
    ask_ids = [pid for pid, r in out["people"].items() if not r["name"] and people[pid]["talk_s"] >= TALK_MIN_S]
    if ask_ids and llm is not None:
        try:
            pics, cast_pics = {}, {}
            if take_src and os.path.isfile(take_src):
                for pid in ask_ids:
                    pics[pid] = [picture(ff, take_src, lk, os.path.join(work or ".", "identity-looks")) for lk in people[pid]["looks"][:2]]
            if source and os.path.isfile(source):
                for p in (cast or {}).get("people") or []:
                    if p.get("look"):
                        cast_pics[p["name"]] = picture(ff, source, p["look"], os.path.join(work or ".", "identity-looks"))
            said = conversation(cuts, words)
            got, spend = name_faces(people, ask_ids, cast, matched, said, about, list(participants), pics, cast_pics, llm)
            out["spend"].extend(spend)
            for pid, (name, why) in got.items():
                if name:
                    out["people"][pid].update(name=name, how="model", why=why)
                else:
                    out["people"][pid]["why"] = why or "nothing in the conversation names him"
        except Exception as e:  # noqa: BLE001 - unnamed faces keep the turns' labels, marked unverified
            out["fault"] = repr(e)[:300]
        finally:
            looks = os.path.join(work or ".", "identity-looks")
            if os.path.isdir(looks):
                for f in os.listdir(looks):
                    os.remove(os.path.join(looks, f))
                os.rmdir(looks)
    if cache and not out.get("fault"):
        _save(cache, dict(key=key, identity={k: v for k, v in out.items() if k != "spend"}))
    return out


# ------------------------------------------------------------------------------------------------- the repairs

def owner_of(label, identity):
    """The face whose name is the turn's label, or None."""
    hits = [pid for pid, r in (identity or {}).get("people", {}).items() if r.get("name") and same_person(label, r["name"])]
    return hits[0] if len(hits) == 1 else None


def talker_at(identity, script, f, fps, lead, ahead_s=SLIP_MAX_S):
    """The id of the face that talks at film frame f: the script turn holding it (or opening within ahead_s after it),
    its talker by signal, else the face its label names; None when nothing says (whoever talks)."""
    turns = script.get("speaking_turns") or []
    t = (f - lead) / fps + float(script.get("source_start") or 0)
    talkers = (identity or {}).get("turns") or []
    valid = [(i, tn) for i, tn in enumerate(turns) if all(type(tn.get(k)) in (int, float) for k in ("start", "end"))]
    hit = next((i for i, tn in valid if tn["start"] <= t < tn["end"]), None)
    if hit is None:
        hit = next((i for i, tn in valid if t <= tn["start"] < t + ahead_s), None)
    if hit is None:
        return None
    got = talkers[hit] if hit < len(talkers) else None
    return got if got is not None else owner_of(turns[hit].get("speaker"), identity)


def local_turns(script):
    """The script's speaking turns on the take's clock, one row per turn in order ({start, end, speaker}; a turn with
    no times reads 0-0, so the rows keep the script's numbering)."""
    w0 = float((script.get("window") or [0])[0])
    out = []
    for tn in script.get("speaking_turns") or []:
        ok = all(type(tn.get(k)) in (int, float) for k in ("start", "end"))
        out.append(dict(start=round(tn["start"] - w0, 3) if ok else 0.0, end=round(tn["end"] - w0, 3) if ok else 0.0,
                        speaker=tn.get("speaker")))
    return out


def participants_of(script):
    """The people the script names, and its turns' labels, for the model to choose names from."""
    out = []
    for x in [*(script.get("names") or []), *[n.get("name") for n in script.get("named") or [] if isinstance(n, dict) and n.get("is") == "person"],
              *[t.get("speaker") for t in script.get("speaking_turns") or []]]:
        if isinstance(x, str) and x.strip() and x.strip() not in out:
            out.append(x.strip())
    return out


def place_supers(turns, pieces, identity, *, fps, lead, source_start=0.0, url=None):
    """The interview's name supers, each on the face that talks: (credits for the palette, rows for the record).

    turns: the script's speaking turns (source seconds, {start, end, speaker}); pieces: the take's framings (take_pieces,
    each with its talker `person`). A super on a talking framing carries that face's name; when the turn's label
    names someone else the text is corrected from the face (repaired); a face nothing could name keeps the label
    (unverified). A turn whose voice is never on screen moves its super to the frames where its owner talks, when he
    has no super of his own; a name no frame shows is recorded, never dropped unsaid."""
    people = (identity or {}).get("people") or {}
    credits, rows, pending, supered = [], [], [], set()
    for i, turn in enumerate(turns or []):
        if not (turn.get("speaker") and all(type(turn.get(k)) in (int, float) for k in ("start", "end"))):
            continue
        label = str(turn["speaker"])
        first, last = [round((turn[k] - source_start) * fps) + lead for k in ("start", "end")]
        hit = False
        for pc in pieces:
            a, b = max(first, pc["f"][0]), min(last, pc["f"][1])
            if not (a < b and pc["who"] == "speaker"):
                continue
            face = _key(pc.get("person"))
            name = (people.get(face) or {}).get("name") if face is not None else None
            if name:
                text, status = name, ("agree" if same_person(label, name) else "repaired")
            else:
                text, status = label, "unverified"
            credits.append(dict(f=[a, b], pic=pc["key"], name_super=text, identity=face,
                                source_evidence=dict(url=url, time_s=turn["start"])))
            rows.append(dict(f=[a, b], text=text, label=label, face=face, face_name=name, status=status, turn=i,
                             how=(people.get(face) or {}).get("how"),
                             **({"why": f"the turn was labelled {label}; the face talking is {name}"} if status == "repaired" else {})))
            supered.add(face if name else _norm(label))
            hit = True
        if not hit:
            pending.append((i, turn, label))
    for i, turn, label in pending:
        owner = owner_of(label, identity)
        name = (people.get(owner) or {}).get("name") if owner is not None else None
        if owner is not None and owner in supered:
            rows.append(dict(f=None, text=label, label=label, face=owner, face_name=name, status="named elsewhere", turn=i,
                             why=f"{label} talks off camera here; his super sits where he talks on screen"))
            continue
        spot = next((pc for pc in pieces if pc["who"] == "speaker" and owner is not None and _key(pc.get("person")) == owner), None)
        if spot:
            a, b = spot["f"]
            credits.append(dict(f=[a, b], pic=spot["key"], name_super=name, identity=owner,
                                source_evidence=dict(url=url, time_s=turn["start"])))
            rows.append(dict(f=[a, b], text=name, label=label, face=owner, face_name=name, status="moved", turn=i,
                             why=f"{label}'s voice is off camera in its turn; the super moved to where he talks on screen"))
            supered.add(owner)
        else:
            rows.append(dict(f=None, text=label, label=label, face=owner, face_name=name, status="no frame shows him", turn=i,
                             why=f"no frame of the film shows {label} talking"))
    return credits, rows


def on_the_talker(pieces, cuts, lines, *, fps, lead, slip_max_s=SLIP_MAX_S):
    """The opening and the payoff on the person who says them: (pieces, rows).

    lines: [{what, f: [a, b], person}] (film frames; person the talker's id, or None for whoever talks). Where such a
    line opens on a framing nobody talks in (the show's camera on a listener, or a quiet beat), it is repaired:
      reframed  the talker sits in the same camera shot (a wide shot): the framing moves onto him;
      retimed   the talker's own framing starts within slip_max_s: it starts at the line instead (the show's cut
                retimed onto the turn), its picture taken from the end of his framing (`slip`, seconds) so no frame
                repeats at the join.
    A framing where a face visibly talks is the signal's own reading and stays; one whose face is not the line's
    talker is recorded. A longer hold on the listener keeps the show's cut, with the punch-in on the talker's first
    framing (take_pieces), and is recorded."""
    out = [dict(pc, f=list(pc["f"])) for pc in pieces]
    rows = []
    for line in lines or []:
        a, b = int(line["f"][0]), int(line["f"][1])
        pid = _key(line.get("person"))

        def mine(pc):
            return pc["who"] == "speaker" and (pid is None or pc.get("person") is None or _key(pc.get("person")) == pid)
        i = next((k for k, pc in enumerate(out) if pc["f"][0] <= a < pc["f"][1]), None)
        if i is None or b <= a:
            continue
        if out[i]["who"] == "speaker":
            rows.append(dict(what=line["what"], f=[a, b], person=pid, face=_key(out[i].get("person")),
                             status="agree" if mine(out[i]) else "another face talks",
                             **({} if mine(out[i]) else {"why": "the signal reads another face talking here; its framing stays"})))
            continue
        if out[i]["f"][0] < a:                                   # the line opens inside a framing: it is cut there
            out[i:i + 1] = [dict(out[i], f=[out[i]["f"][0], a], punch=False), dict(out[i], f=[a, out[i]["f"][1]])]
            i += 1
        # the talker in the same camera shot: frame him there (the leading run of framings nobody talks in)
        k = i
        while k < len(out) and out[k]["f"][0] < b and out[k]["who"] != "speaker":
            seat = next((r for r in (cuts[out[k]["cut"]].get("people") or []) if _key(r["person"]) == pid and r.get("box")),
                        None) if pid is not None and out[k]["cut"] < len(cuts) else None
            if seat:
                out[k] = dict(out[k], who="speaker", person=seat["person"], repaired="reframed",
                              faces=[dict(box=seat["box"], eyes=seat["eyes"], samples=[], score=1.0)])
                rows.append(dict(what=line["what"], f=list(out[k]["f"]), person=pid, status="reframed",
                                 why="the talker sits in the same camera shot: the framing moves onto him"))
            k += 1
        if out[i]["who"] == "speaker":
            continue
        q = next((j for j in range(i + 1, len(out)) if out[j]["who"] == "speaker"), None)
        if q is None or out[q]["f"][0] >= b or not mine(out[q]):
            rows.append(dict(what=line["what"], f=[a, b], person=pid, status="kept",
                             why="no framing of the talker opens inside the line" if q is None or out[q]["f"][0] >= b
                             else "another face talks first"))
            continue
        gap = out[q]["f"][0] - a
        who = _key(out[q].get("person"))
        src = out[q] if out[q]["f"][1] - out[q]["f"][0] >= gap else next(
            (pc for pc in out if pc["who"] == "speaker" and _key(pc.get("person")) == who and who is not None
             and pc["f"][1] - pc["f"][0] >= gap), None)
        if gap > slip_max_s * fps or src is None:
            rows.append(dict(what=line["what"], f=[a, out[q]["f"][0]], person=pid, status="kept",
                             why=(f"the show holds the listener {gap / fps:.1f} s before the talker; his first framing takes the punch-in"
                                  if src is not None else "no framing of the talker is long enough to give the picture")))
            continue
        s = src["f"][1] - gap                                    # the end of his framing: no frame shows twice at the join
        lead_in = dict(src, f=[a, a + gap], punch=any(pc.get("punch") for pc in out[i:q]) or bool(out[q].get("punch")),
                       slip=round((s - a) / fps + float(src.get("slip") or 0.0), 4), repaired="retimed")
        out[i:q] = [lead_in]
        rows.append(dict(what=line["what"], f=[a, a + gap], person=pid if pid is not None else who, status="retimed",
                         slip_s=lead_in["slip"],
                         why=f"the show's cut to the talker came {gap / fps:.2f} s into the line; it is retimed onto the line"))
    return out, rows

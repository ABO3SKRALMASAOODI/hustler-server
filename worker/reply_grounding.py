"""Ground the editor's reply in what the turn actually did (R2, 30 Oct 2026).

The honesty guard in agent_loop catches the coarse lies: a change claimed on
a turn that wrote nothing, a render claimed with no preview. The audit of 30
Oct (round3/R2_JOURNEYS_TRUTH.md) found the finer ones it let through on
turns that DID write: "I added a vibrant grade and two zooms" when only the
captions changed, "the export is ready" from an editor that cannot export,
and a speaker "quoted" with words the transcript does not hold.

Everything here is pure (EDL dicts and strings in, strings out) so the
backend, the MCP layer and tests can use it without a worker context:

  edl_changes(before, after)        what changed, layer by layer, in words
  change_list_text(changes)         one line for the turn facts / the reply
  effect_violations(draft, b, a)    effects a claim names that did not change
  export_violations(draft)          export/download claims (the editor cannot export)
  quote_violations(draft, index)    "quoted" speech the transcript does not hold
  drop_sentences(draft, sentences)  the draft without the unbacked sentences
"""
import difflib
import json
import re

# ── What changed ─────────────────────────────────────────────────────────

_SUBKEYS = {
    "grade": [("effects", "grade"), ("effects", "grade_custom"), ("effects", "lut"), ("fx", None)],
    # a zoom-punch transition is a zoom too ("switched every cut to zoom_punch")
    "zoom": [("effects", "zooms"), ("effects", "zoom_paths"), ("effects", "punch_ins"), ("motion", None),
             ("fx", None), ("effects", "transition"), ("effects", "transitions")],
    "transition": [("effects", "transition"), ("effects", "transitions"), ("effects", "junctions")],
    # a title, caption, clip or track can fade in/out on its own
    "fade": [("effects", "fade_in_s"), ("effects", "fade_out_s"), ("texts", None), ("captions", None),
             ("overlays", None), ("inserts", None), ("music", None), ("voiceover", None), ("motion", None)],
    # "subtitle text" and title cards live in texts as often as in captions
    "captions": [("captions", None), ("caption_mutes", None), ("texts", None), ("vectors", None),
                 ("motion", None)],
    "text": [("texts", None), ("vectors", None), ("captions", None), ("overlays", None), ("motion", None)],
    "music": [("music", None), ("stem_mix", None)],
    "sfx": [("sfx", None)],
    "voiceover": [("voiceover", None)],
    "broll": [("inserts", None), ("overlays", None), ("patches", None)],
    "speed": [("speed", None)],
    "frame": [("frame", None), ("canvas", None)],
    "loudness": [("master", None), ("volume", None), ("music", None), ("stem_mix", None),
                 ("noise_clean", None)],
    "cuts": [("keep", None), ("split_keep_boundaries", None), ("inserts", None), ("speed", None)],
}


def _get(edl, key, sub):
    if not isinstance(edl, dict):
        return None
    v = edl.get(key)
    if sub is None:
        return v
    return v.get(sub) if isinstance(v, dict) else None


def _same(a, b):
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def layer_changed(before, after, layer):
    """True when any part of the EDL that carries `layer` differs. A music or voiceover item
    compares by what plays (_heard_items): a bed re-timed to a recut film's new end is the same
    sound."""
    def differs(k, s):
        if s is None and k in _AUDIO_ITEM_LAYERS:
            return bool(_audio_item_changes(k, before, after))
        return not _same(_get(before, k, s), _get(after, k, s))
    return any(differs(k, s) for k, s in _SUBKEYS[layer])


# ── Sound items: what plays, not how the record is written ──────────────
# EDIT-CORE gate 1128, p5728: a request that recut the film moved the Night Terrors bed's end from
# 43.12 s to 42.39 s, the new end of the film. The same library-mk-334 played at the same -18.6 dB,
# yet the diff said "changed the music tracks" and the reply told the customer the music had been
# replaced. A sound item changes when what the listener hears changes: its source, its level, its
# fades, its ducking, where it starts or seeks to, or an end that stops it before the film does.

_AUDIO_ITEM_LAYERS = {"music": "music track", "voiceover": "voiceover"}
# Fields that record why and how an item was chosen; the listener hears none of them.
_AUDIO_RECORD_FIELDS = {"id", "purpose", "provenance", "reason", "note", "title", "label", "artist",
                        "license", "attribution", "source_url", "beats", "analysis"}
_AUDIO_SOURCE_FIELDS = ("storage_key", "asset_key")
_AUDIO_FIELD_WORDS = (("gain_db", "level"), ("mute", "level"), ("automation", "level"),
                      ("fade_in_s", "fades"), ("fade_out_s", "fades"),
                      ("duck", "ducking"), ("duck_db", "ducking"), ("duck_mode", "ducking"),
                      ("duck_others", "ducking"), ("loop", "looping"),
                      ("start", "timing"), ("end", "timing"), ("offset_s", "timing"),
                      ("start_output_s", "timing"), ("source_offset_s", "timing"),
                      ("duration_s", "timing"))
_FILM_END_SLACK_S = 0.25


def _film_seconds(edl):
    """The film's length on its own clock, or None when it can't be read."""
    try:
        import timeline
        keep = [[float(k["start"]), float(k["end"])] if isinstance(k, dict) else [float(k[0]), float(k[1])]
                for k in edl.get("keep") or []]
        return float(timeline.Timeline(keep, edl.get("inserts") or [], edl.get("speed") or []).out_duration)
    except Exception:  # noqa: BLE001 - no clock: an end is then compared as written
        return None


def _heard(item, film_s):
    """The part of a sound item the listener hears. An end at or past the film's end reads as
    "to the end of the film": the film stops it, wherever the number sits."""
    if not isinstance(item, dict):
        return item
    out = {k: v for k, v in item.items() if k not in _AUDIO_RECORD_FIELDS}
    try:
        if film_s is not None and out.get("end") is not None \
                and float(out["end"]) >= film_s - _FILM_END_SLACK_S:
            out["end"] = "film end"
    except (TypeError, ValueError):
        pass
    return out


def _source_of(item):
    if not isinstance(item, dict):
        return None
    return next((item.get(k) for k in _AUDIO_SOURCE_FIELDS if item.get(k)), None)


def _audio_item_changes(key, before, after):
    """[text] for the items of one sound layer (music or voiceover) that the listener hears
    differently, when both versions hold the same number of them; [] when every one plays as
    before."""
    word = _AUDIO_ITEM_LAYERS[key]
    b_items = (before or {}).get(key) if isinstance(before, dict) else None
    a_items = (after or {}).get(key) if isinstance(after, dict) else None
    b_items = b_items if isinstance(b_items, list) else ([b_items] if b_items else [])
    a_items = a_items if isinstance(a_items, list) else ([a_items] if a_items else [])
    if len(b_items) != len(a_items):
        return [f"changed the {word}s"]
    if _same(b_items, a_items):
        return []
    b_film, a_film = _film_seconds(before or {}), _film_seconds(after or {})
    ids = [i.get("id") if isinstance(i, dict) else None for i in a_items]
    by_id = {i.get("id"): i for i in b_items if isinstance(i, dict) and i.get("id")}
    if all(ids) and len(set(ids)) == len(ids) and set(ids) == set(by_id):
        pairs = [(by_id[i], a) for i, a in zip(ids, a_items)]
    else:
        pairs = list(zip(b_items, a_items))
    replaced, changed = 0, {}
    for b, a in pairs:
        if _source_of(b) != _source_of(a):
            replaced += 1
            continue
        hb, ha = _heard(b, b_film), _heard(a, a_film)
        if _same(hb, ha):
            continue
        if not (isinstance(hb, dict) and isinstance(ha, dict)):
            changed.setdefault("settings", None)
            continue
        named = False
        for field, what in _AUDIO_FIELD_WORDS:
            if not _same(hb.get(field), ha.get(field)):
                changed.setdefault(what, None)
                named = True
        if not named:
            changed.setdefault("settings", None)
    out = []
    if replaced:
        out.append(f"replaced {_plural(replaced, word)}")
    if changed:
        out.append(f"changed the {word}'s {' and '.join(changed)}" if len(a_items) == 1
                   else f"changed the {word}s' {' and '.join(changed)}")
    return out


def has_rendered_transitions(edl, index=None):
    """A preset is not a visible transition without a qualifying cut (#96).
    A per-cut junction device (a dissolve) is one in its own right."""
    if any(isinstance(item, dict) and item.get("type") == "junction"
           for item in (edl or {}).get("fx") or []):
        return True
    transition = ((edl or {}).get("effects") or {}).get("transition")
    if not isinstance(transition, dict) or transition.get("style") in ("none", "cut", "off"):
        return False
    from timeline import transition_junctions
    return bool(transition_junctions(edl, index or {}))


def _kept_seconds(keep):
    total = 0.0
    for k in keep or []:
        try:
            if isinstance(k, dict):
                total += float(k.get("end", 0)) - float(k.get("start", 0))
            elif isinstance(k, (list, tuple)) and len(k) >= 2:
                total += float(k[1]) - float(k[0])
        except (TypeError, ValueError):
            continue
    return total


def _count(v):
    return len(v) if isinstance(v, list) else (1 if v else 0)


def _plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def edl_changes(before, after):
    """[{"layer", "text"}] in plain words, from the EDL diff alone."""
    if not isinstance(after, dict):
        return []
    before = before if isinstance(before, dict) else {}
    out = []

    def add(layer, text):
        out.append({"layer": layer, "text": text})

    if not _same(before.get("keep"), after.get("keep")):
        b, a = _kept_seconds(before.get("keep")), _kept_seconds(after.get("keep"))
        if a < b - 0.05:
            add("cuts", f"cut {b - a:.1f}s (kept {a:.1f}s of the source)")
        elif a > b + 0.05:
            add("cuts", f"restored {a - b:.1f}s (kept {a:.1f}s of the source)")
        else:
            add("cuts", "re-timed the kept sections")
    bc, ac = before.get("captions"), after.get("captions")
    if not _same(bc, ac):
        on = bool(ac) and not (isinstance(ac, dict) and ac.get("mode") in (None, "off", "none")
                               and not ac.get("items"))
        was = bool(bc) and not (isinstance(bc, dict) and bc.get("mode") in (None, "off", "none")
                                and not bc.get("items"))
        if isinstance(ac, list):
            add("text", f"set {_plural(len(ac), 'on-screen text line')} as captions")
        elif on and not was:
            add("captions", "turned the captions on")
        elif was and not on:
            add("captions", "turned the captions off")
        elif isinstance(ac, dict) and isinstance(bc, dict):
            if not _same(bc.get("style"), ac.get("style")):
                st = ac.get("style") if isinstance(ac.get("style"), dict) else {}
                name = st.get("motion_look") or st.get("preset") or ""
                add("captions", "restyled the captions" + (f" ({name})" if name else ""))
            if not _same(bc.get("corrections"), ac.get("corrections")) \
                    or not _same(bc.get("text_fixes"), ac.get("text_fixes")):
                add("captions", "corrected caption spellings")
            if not _same({k: v for k, v in bc.items() if k not in ("style", "corrections", "text_fixes")},
                         {k: v for k, v in ac.items() if k not in ("style", "corrections", "text_fixes")}):
                add("captions", "changed how the captions are grouped or placed")
    if not _same(before.get("caption_mutes"), after.get("caption_mutes")):
        add("captions", "changed which caption words are hidden")
    be = before.get("effects") if isinstance(before.get("effects"), dict) else {}
    ae = after.get("effects") if isinstance(after.get("effects"), dict) else {}
    if not _same(be.get("grade"), ae.get("grade")) or not _same(be.get("grade_custom"), ae.get("grade_custom")):
        g = ae.get("grade")
        add("grade", f"set the colour grade to {g}" if g and g not in ("none", "off")
            else ("set a custom colour grade" if ae.get("grade_custom") else "removed the colour grade"))
    for key, word in (("zooms", "zoom"), ("zoom_paths", "zoom path")):
        nb, na = _count(be.get(key)), _count(ae.get(key))
        if nb != na:
            add("zoom", f"{'added' if na > nb else 'removed'} {_plural(abs(na - nb), word)}")
        elif not _same(be.get(key), ae.get(key)):
            add("zoom", f"changed the {word}s")
    if not _same(be.get("transition"), ae.get("transition")) or not _same(be.get("transitions"), ae.get("transitions")):
        t = ae.get("transition") if isinstance(ae.get("transition"), dict) else {}
        style = t.get("style")
        add("transition", f"set the transitions to {style}" if style and style not in ("none", "cut")
            else "removed the transitions")
    if not _same(be.get("fade_in_s"), ae.get("fade_in_s")) or not _same(be.get("fade_out_s"), ae.get("fade_out_s")):
        add("fade", "changed the fades")
    if not _same(before.get("fx"), after.get("fx")):
        add("grade", "changed the look effects")
    if not _same(before.get("motion"), after.get("motion")):
        add("text", "changed the motion graphics")
    for key, layer, word in (("music", "music", "music track"), ("sfx", "sfx", "sound effect"),
                             ("voiceover", "voiceover", "voiceover"), ("inserts", "broll", "insert"),
                             ("overlays", "broll", "overlay"), ("texts", "text", "title"),
                             ("vectors", "text", "graphic"),):
        nb, na = _count(before.get(key)), _count(after.get(key))
        if na > nb:
            add(layer, f"added {_plural(na - nb, word)}")
        elif na < nb:
            add(layer, f"removed {_plural(nb - na, word)}")
        elif key in _AUDIO_ITEM_LAYERS:
            for text in _audio_item_changes(key, before, after):
                add(layer, text)
        elif not _same(before.get(key), after.get(key)):
            add(layer, f"changed the {word}s")
    if not _same(before.get("speed"), after.get("speed")):
        factors = sorted({float(span["factor"]) for span in after.get("speed") or []})
        add("speed", "set playback speed to " + ", ".join(f"{f:g}x" for f in factors)
            if factors else "restored normal playback speed")
    if not _same(before.get("frame"), after.get("frame")) or not _same(before.get("canvas"), after.get("canvas")):
        f = after.get("frame") if isinstance(after.get("frame"), dict) else {}
        add("frame", f"set the frame to {f.get('ratio')}" if f.get("ratio") else "changed the frame")
    if not _same(before.get("source_pitch_semitones"), after.get("source_pitch_semitones")):
        add("loudness", f"set the source pitch to {after.get('source_pitch_semitones') or 0:+g} semitones")
    if not _same(before.get("master"), after.get("master")) or not _same(before.get("volume"), after.get("volume")):
        add("loudness", "changed the loudness or volume")
    if not _same(before.get("stem_mix"), after.get("stem_mix")):
        add("loudness", "changed the voice/music balance")
    if not _same(before.get("noise_clean"), after.get("noise_clean")):
        add("loudness", "cleaned the background noise from the footage's sound")
    if not _same(before.get("source_clean"), after.get("source_clean")):
        add("broll", "changed the cleaned-up regions of the picture")
    return out


def change_list_text(changes):
    if not changes:
        return "nothing in the edit changed"
    seen, items = set(), []
    for c in changes:
        if c["text"] not in seen:
            seen.add(c["text"])
            items.append(c["text"])
    return "; ".join(items)


# ── Effect claims ────────────────────────────────────────────────────────

_EFFECT_WORDS = [
    ("captions", r"captions?|subtitles?|karaoke"),
    ("text", r"titles?|title.?cards?|lower.?thirds?|callouts?|headlines?|on-?screen text|text overlays?|hook text"),
    ("music", r"music(?! video)|soundtrack|background track|a song|the song"),
    ("sfx", r"sound.?effects?|sfx|whoosh(?:es)?|swooshes|risers?|impact (?:sounds?|hits?)|sub.?drops?"),
    ("voiceover", r"voice.?overs?|narration"),
    ("grade", r"colou?r.?grad(?:e|ing)|grade|luts?|colou?r correction|film grain|vignettes?"),
    ("zoom", r"zooms?|zoom.?ins?|punch.?ins?|push.?ins?|ken.?burns"),
    ("transition", r"transitions?|cross.?fades?|dissolves?|whip.?pans?|dips? to black"),
    ("fade", r"fade.?(?:in|out)s?|fades? (?:in|out)|fade to black"),
    ("broll", r"b.?roll|cutaways?|stock (?:footage|clips?|videos?)|picture.?in.?picture"),
    ("speed", r"slow.?mo(?:tion)?|sped.?up|speed.?ramps?"),
    ("frame", r"9:16|16:9|1:1|4:5|vertical (?:crop|format|frame)|aspect ratio"),
    ("loudness", r"loudness|mastered|-1[0-9] lufs|normali[sz]ed"),
]
_EFFECT_RX = [(layer, re.compile(r"(?i)\b(?:" + words + r")\b")) for layer, words in _EFFECT_WORDS]
# A first-person past/perfect write: "I added", "I've applied", "added a ...",
# "has been added". Offers, plans and negations are excluded separately.
_CLAIM_VERB = re.compile(
    r"(?i)(?:\b(?:i|we)(?:'ve|’ve| have)?\s+(?:also\s+|now\s+|just\s+|then\s+|went ahead and\s+)?"
    r"|^\W*|\b(?:has|have) been\s+)"
    r"(added|applied|inserted|placed|put|laid|overlaid|layered|included|created|built|set|turned on|"
    r"styled|graded|synced|scored|zoomed|punched|faded|sped|slowed|switched|swapped|replaced|"
    r"updated|changed|adjusted|made|gave|mastered|normali[sz]ed|boosted|lowered|raised)\b")
_STATE_WORDS = re.compile(
    r"(?i)\b(?:kept|keep|keeps|still|already|left|remains?|unchanged|untouched|as before|as it was|"
    r"existing|original|previous(?:ly)?|earlier|from before|carried over|stays?|same)\b")
_NOT_A_CLAIM = re.compile(
    r"(?i)\b(?:can|could|would|will|shall|should|might|may|want|if|once|when you|let me|"
    r"i'?ll|i’ll|i'?d|i’d|plan|next|option|suggest|recommend|try|tried|attempt(?:ed)?|"
    r"couldn'?t|couldn’t|can'?t|can’t|cannot|didn'?t|didn’t|did not|wasn'?t|wasn’t|not|no|never|"
    r"failed|unable|without)\b|\?")
_REMOVAL = re.compile(r"(?i)\b(?:removed|deleted|dropped|took out|turned off|stripped|cleared)\b")
_NEW_SUBJECT = re.compile(
    r"(?i)^\s*(?:which|that|where|while|because|so|but|it|this|these|they|the (?:cut|video|edit|clip|footage)"
    r"|its)\b|\b(?:is|are|was|were|ends?|starts?|uses?|looks?|shows?|plays?|runs?)\b")
_SENT = re.compile(r"(?<=[.!?…])\s+|\n+")
_CLAUSE = re.compile(r"(?i),\s*|;\s*|\s+(?:and|plus|then|with)\s+|\s+[—–-]\s+")


def sentences(text):
    return [s.strip() for s in _SENT.split(text or "") if s and s.strip()]


_CURLY = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u201c": '"', "\u201d": '"'})


def straight(text):
    return (text or "").translate(_CURLY)


def _claimed_layers(sentence):
    """Layers a sentence claims to have added/applied/changed this turn."""
    sentence = straight(sentence)
    if _NOT_A_CLAIM.search(sentence):
        return set()
    out = set()
    verb_live = False
    for clause in _CLAUSE.split(sentence):
        if not clause.strip():
            continue
        if _STATE_WORDS.search(clause) or _REMOVAL.search(clause):
            # "kept the captions", "the music stays": a state, not this
            # turn's work, and the list that follows it is that state too.
            # A removal is not an "added" claim either.
            verb_live = False
            continue
        if _CLAIM_VERB.search(clause):
            verb_live = True
        elif _NEW_SUBJECT.search(clause):
            # "..., which ends on the poster title": a description, not the
            # next item of the claimed list
            verb_live = False
        if not verb_live:
            continue
        for layer, rx in _EFFECT_RX:
            if rx.search(clause):
                out.add(layer)
    return out


def effect_violations(draft, before, after):
    """[(sentence, layer)] for effects a claim names that the EDL did not
    change this turn. Only meaningful on a turn that wrote a version: a
    zero-write turn is policed whole by agent_loop's EDIT_CLAIM guard."""
    if not isinstance(after, dict):
        return []
    found = []
    for sent in sentences(draft):
        for layer in sorted(_claimed_layers(sent)):
            if not layer_changed(before or {}, after, layer):
                found.append((sent, layer))
    return found


# ── Export claims (the in-app editor has no export tool) ─────────────────

EXPORT_CLAIM = re.compile(
    r"(?i)(\b(?:i|we)(?:'ve|’ve| have)?\s+(?:just\s+|now\s+|also\s+)?exported\b"
    r"|\b(?:the|your)\s+(?:final\s+)?export\s+(?:is|has|was)\s+(?:now\s+)?(?:ready|done|finished|complete)\b"
    r"|\b(?:exported|final)\s+(?:video|file|mp4)\s+is\s+(?:now\s+)?ready\s+(?:to|for)\s+download\b"
    r"|\bdownload\s+(?:it|the\s+(?:final\s+)?(?:video|file|mp4|export))\s+(?:below|here|now)\b)")


def export_violations(draft):
    out = []
    for sent in sentences(draft):
        test = straight(sent)
        m = EXPORT_CLAIM.search(test)
        if m and not re.search(r"(?i)\b(?:can|could|when|once|if|ready to export|to export it)\b", test[:m.start()]):
            out.append((sent, m.group(0)))
    return out


# ── Quoted speech ────────────────────────────────────────────────────────

_QUOTE = re.compile(r"[“\"]([^”\"\n]{6,240})[”\"]")
_SPEECH = re.compile(
    r"(?i)\b(?:says?|said|saying|asks?|asked|line|quote[sd]?|words?|spoken|speaks?|tells?|told|"
    r"opens? (?:on|with)|ends? (?:on|with)|closes? (?:on|with)|you hear|he|she|they|speaker|host|guest)\b")
_WORD = re.compile(r"[a-z0-9']+")


def _norm_words(text):
    return _WORD.findall((text or "").lower().replace("’", "'"))


def transcript_words(index):
    if not isinstance(index, dict):
        return []
    words = index.get("words")
    if isinstance(words, list) and words:
        return _norm_words(" ".join(str((w or {}).get("w", "")) for w in words if isinstance(w, dict)))
    return _norm_words(" ".join(str((s or {}).get("text", "")) for s in index.get("sentences") or []
                                if isinstance(s, dict)))


def quote_in_transcript(quote, words, min_ratio=0.8):
    q = _norm_words(quote)
    if len(q) < 3 or not words:
        return True
    n = len(q)
    joined_q = " ".join(q)
    first = set(q[:2])
    for i in range(0, max(1, len(words) - n + 1)):
        if words[i] not in first and (i + 1 >= len(words) or words[i + 1] not in first):
            continue
        window = " ".join(words[i:i + n + 2])
        if difflib.SequenceMatcher(None, joined_q, window[:len(joined_q) + 12]).ratio() >= min_ratio:
            return True
    return False


def quote_violations(draft, index, edl=None):
    """[(sentence, quote)] for speech quoted in the reply that the transcript
    does not hold. Text the edit itself carries (titles, caption items,
    corrections) is the editor's own writing, not a quote, and is skipped."""
    words = transcript_words(index)
    if not words:
        return []
    own = _norm_words(json.dumps([(edl or {}).get("texts"), (edl or {}).get("captions"),
                                  (edl or {}).get("vectors"), (edl or {}).get("motion")], default=str))
    own_text = " ".join(own)
    out = []
    for sent in sentences(draft):
        if not _SPEECH.search(sent):
            continue
        for m in _QUOTE.finditer(sent):
            q = m.group(1)
            if len(_norm_words(q)) < 3:
                continue
            if " ".join(_norm_words(q)) in own_text:
                continue
            if not quote_in_transcript(q, words):
                out.append((sent, q))
    return out


# ── Repair ───────────────────────────────────────────────────────────────

def drop_sentences(draft, bad):
    """The draft without the sentences in `bad` (exact sentence strings)."""
    bad = {b.strip() for b in bad if b}
    if not bad:
        return draft
    paragraphs = []
    for para in re.split(r"\n\s*\n", draft or ""):
        kept = [s for s in sentences(para) if s.strip() not in bad]
        if kept:
            paragraphs.append(" ".join(kept))
    return "\n\n".join(paragraphs)


# ── What this request added, and the frame the render measured ─────────
# Gate R2 (18 Dec 2026). p5717's reply called a 1280x720 film "a vertical 9:16 edit" with "a slow
# push-in on the final seconds" that sat under a full-frame still; p5591's presented the upload's
# own photo as something the edit now shows. The facts the reply is checked against said only
# "added 1 zoom; added 1 overlay": no frame, no time, no picture, nothing about what was there
# before. These give the measured frame and each item this request added, where it sits and what
# it is, so a claim about anything else reads against them.

def _ratio_name(w, h):
    from fractions import Fraction
    r = Fraction(int(w), int(h)).limit_denominator(20)
    shape = "vertical" if h > w * 1.02 else ("square" if abs(w - h) <= max(w, h) * 0.02 else "landscape")
    named = {(16, 9): "16:9", (9, 16): "9:16", (1, 1): "1:1", (4, 5): "4:5", (5, 4): "5:4",
             (4, 3): "4:3", (3, 4): "3:4", (21, 9): "21:9"}
    return shape, named.get((r.numerator, r.denominator), f"{w / h:.2f}:1")


def render_frame_text(preview):
    """'The rendered film is 1280x720, landscape 16:9.' from a render's measured raster, or ''."""
    try:
        w, h = int((preview or {}).get("width") or 0), int((preview or {}).get("height") or 0)
    except (TypeError, ValueError):
        return ""
    if w <= 0 or h <= 0:
        return ""
    shape, ratio = _ratio_name(w, h)
    return f"The rendered film is {w}x{h}, {shape} {ratio}."


def _span(start, end):
    try:
        return f"{float(start):.1f}-{float(end):.1f} s"
    except (TypeError, ValueError):
        return "the whole film"


def _item_span(item):
    if item.get("start") is not None and item.get("end") is not None:
        return float(item["start"]), float(item["end"])
    if item.get("start") is not None and item.get("duration_s") is not None:
        return float(item["start"]), float(item["start"]) + float(item["duration_s"])
    if item.get("at_output_s") is not None and item.get("duration_s") is not None:
        return float(item["at_output_s"]), float(item["at_output_s"]) + float(item["duration_s"])
    return None


def _full_frame_pictures(edl):
    """[(start, end, id)] of pictures that fill the frame: a cover/picture overlay at full scale
    and full opacity, or a b-roll fx laid over the whole frame."""
    out = []
    for o in edl.get("overlays") or []:
        if not isinstance(o, dict) or o.get("fit") not in ("cover", "picture"):
            continue
        if float(o.get("scale") or 1.0) < 0.99 or float(o.get("opacity") or 1.0) < 0.99:
            continue
        sp = _item_span(o)
        if sp:
            out.append((sp[0], sp[1], o.get("id")))
    for f in edl.get("fx") or []:
        if isinstance(f, dict) and f.get("type") == "broll" and f.get("fit") in (None, "cover") \
                and float(f.get("scale") or 1.0) >= 0.99:
            sp = _item_span(f)
            if sp:
                out.append((sp[0], sp[1], f.get("id")))
    return out


def _what(item, layer):
    credit = item.get("credit") if isinstance(item.get("credit"), dict) else {}
    bits = [str(x) for x in (credit.get("title"), item.get("moment"), item.get("text"),
                             item.get("title"), item.get("label")) if x]
    if not bits:
        key = str(item.get("asset_key") or item.get("storage_key")
                  or ((item.get("source") or {}).get("asset_key") if isinstance(item.get("source"), dict) else "")
                  or "")
        if key.startswith("generated/") and "freeze" in key:
            bits.append("a still frame of the film itself")
        elif item.get("kind") or item.get("media"):
            bits.append(f"a {item.get('kind') or item.get('media')}")
    return f" ({'; '.join(b[:80] for b in bits[:2])})" if bits else ""


_ADDED_LAYERS = (("overlays", None, "picture over the film"), ("inserts", None, "clip spliced in"),
                 ("texts", None, "title"), ("vectors", None, "graphic"), ("motion", None, "motion graphic"),
                 ("sfx", None, "sound effect"), ("music", None, "music track"),
                 ("voiceover", None, "voiceover"), ("fx", None, "effect"),
                 ("effects", "zooms", "camera move"), ("effects", "zoom_paths", "camera path"))


def added_items(before, after):
    """[text] for each item on the film that this request added (an id absent before it), with
    where it sits and what it is. A camera move that a full-frame picture covers for its whole
    window says so: nothing moves on screen there."""
    if not isinstance(after, dict):
        return []
    before = before if isinstance(before, dict) else {}
    covers = _full_frame_pictures(after)
    out = []
    for key, sub, word in _ADDED_LAYERS:
        old = _get(before, key, sub) or []
        new = _get(after, key, sub) or []
        if not isinstance(new, list):
            continue
        had = {i.get("id") for i in old if isinstance(i, dict) and i.get("id")} if isinstance(old, list) else set()
        for item in new:
            if not isinstance(item, dict) or not item.get("id") or item["id"] in had:
                continue
            noun = word
            if key == "fx":
                kind = item.get("type") or "effect"
                noun = {"broll": "picture over the film", "junction": "transition",
                        "accent": "flash accent", "finish": "finish", "time": "time effect"}.get(kind, f"{kind} effect")
            sp = _item_span(item)
            where = f" at {_span(*sp)}" if sp else (f" at {float(item['at']):.1f} s" if item.get("at") is not None else "")
            text = f"{noun} {item['id']}{where}{_what(item, key)}"
            if key == "effects" and sp:
                hidden = [c for c in covers if c[0] <= sp[0] + 0.05 and c[1] >= sp[1] - 0.05]
                if hidden:
                    text += (f", under the full-frame picture {hidden[0][2]} for its whole window, so "
                             "nothing moves on screen there")
            out.append(text)
    return out


def request_facts(before, after, preview=None):
    """The measured frame and the items this request added, as sentences for the reply's facts."""
    parts = []
    frame = render_frame_text(preview)
    if frame:
        parts.append(frame)
    added = added_items(before, after)
    if added:
        parts.append("Added by this request: " + "; ".join(added[:24])
                     + (f"; and {len(added) - 24} more" if len(added) > 24 else "")
                     + ". Every other picture, title and sound in the film was there before this "
                       "request (the upload's own footage and earlier edits), not added now.")
    return " ".join(parts)

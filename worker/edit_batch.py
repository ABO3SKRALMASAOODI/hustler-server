"""Atomic, media-free edits shared by the Studio API and the agent.

All authored times in a batch describe the resulting timeline. This explicit
contract prevents an implicit remap from moving captions/music twice.
"""
import copy
import difflib
import json
import os
import re
import sys

try:
    from schemas import (FX_AUTHORABLE_TYPES, FX_TYPES, TEXT_MIN_SPAN_S,
                         CaptionStyle, Effects, export_input, keep_boundaries,
                         program_duration, sped_len, validate_edl)
except ImportError:
    from worker_schemas import (FX_AUTHORABLE_TYPES, FX_TYPES,
                                TEXT_MIN_SPAN_S, CaptionStyle, Effects,
                                export_input, keep_boundaries,
                                program_duration, sped_len, validate_edl)

# "fx" (Wave 0 seam, worker/devices/INTERFACES.md §4): registered effect
# items by id. Accepted here always; advertised in apply_edit_batch's layer
# enum only once an AUTHORABLE type is registered (schemas.
# FX_AUTHORABLE_TYPES), because until then validation rejects any item.
LAYERS = frozenset(("keep", "speed", "inserts", "frame", "captions",
    "caption_mutes", "texts", "vectors", "music", "sfx", "voiceover", "volume", "master",
    "effects", "overlays", "canvas", "motion", "fx", "noise_clean",
    # the exported file's size/bitrate target: {"max_size_mb", "video_kbps"}
    "export"))
ITEM_LAYERS = frozenset(("inserts", "texts", "vectors", "music", "sfx", "voiceover", "overlays",
    "motion", "fx"))
# Layers whose rows carry ids an item operation can name. speed spans have ids
# (sp1, sp2) but stay a whole-list layer everywhere else: p6304 (26 Nov) had
# "Unsupported operation upsert on speed" when the editor retimed sp1-sp3 to
# reach the 55 s the customer asked for.
ID_LAYERS = ITEM_LAYERS | {"speed"}


def _item_op_id(edl, layer, op):
    """The id an item upsert/remove acts on. An op written without its top-level
    id carries it in its value; an upsert of a NEW row with no id at all gets
    a fresh one (p6238, 24 Nov: "An item operation requires a stable id" was
    refused twice and the turn ended partial). None only for a remove that
    names nothing. The op is updated in place so later steps see the id."""
    item_id = op.get("id")
    value = op.get("value")
    if (not isinstance(item_id, str) or not item_id) and isinstance(value, dict):
        item_id = value.get("id")
    if isinstance(item_id, (int, float)) and not isinstance(item_id, bool):
        item_id = str(item_id)
    if isinstance(item_id, str) and item_id.strip():
        op["id"] = item_id.strip()
        return op["id"]
    if op.get("action") != "upsert":
        return None
    taken = {str(i.get("id")) for i in (edl.get(layer) or []) if isinstance(i, dict)}
    stem = {"texts": "tx", "vectors": "vec", "music": "mu", "sfx": "sfx",
            "voiceover": "vo", "overlays": "ov", "inserts": "ins",
            "motion": "mg", "fx": "fx", "speed": "sp"}.get(layer, layer[:3])
    n = len(taken) + 1
    while f"{stem}{n}" in taken:
        n += 1
    op["id"] = f"{stem}{n}"
    return op["id"]


# Device cards (worker/devices/cards/<id>.json), read as plain JSON so this
# module stays pure: the backend loads it by path for MCP and Studio batches.
_CARDS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "devices", "cards")
_CARD_CACHE = {}


def _device_cards():
    """{card id: card} from the compiled JSON cards; {} when unreadable."""
    try:
        names = sorted(n for n in os.listdir(_CARDS_DIR)
                       if n.endswith(".json") and not n.startswith((".", "_")))
        stamp = tuple((n, os.path.getmtime(os.path.join(_CARDS_DIR, n)))
                      for n in names)
    except OSError:
        return {}
    hit = _CARD_CACHE.get(stamp)
    if hit is None:
        hit = {}
        for n in names:
            try:
                with open(os.path.join(_CARDS_DIR, n), encoding="utf-8") as f:
                    card = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(card, dict) and card.get("id") == n[:-5]:
                hit[card["id"]] = card
        _CARD_CACHE.clear()
        _CARD_CACHE[stamp] = hit
    return hit


def _flag_on(name):
    """A dark card's flag, read the way devices.flag_on reads it: the worker
    config attribute when the worker's config is loaded, else the
    environment variable of the same name."""
    config = sys.modules.get("config")     # never imported from here
    if config is not None and hasattr(config, name):
        return bool(getattr(config, name))
    return os.getenv(name, "0").strip().lower() in ("1", "true", "yes", "on")


def _noise_clean_node(edl, before, notes=None):
    """EDIT-CORE A3: the noise_clean layer as a writer sends it. A number is
    the strength, true is the default strength, false/0 clears it; a node
    whose strength changed drops the stored track made for the old one (the
    render measures and cleans the sound itself)."""
    if "noise_clean" not in edl:
        return
    v = edl.get("noise_clean")
    if v is True:
        v = {"strength": 0.8}
    elif v is False or v == 0:
        v = None
    elif isinstance(v, (int, float)):
        v = {"strength": min(1.0, max(0.0, float(v)))}
    if isinstance(v, dict):
        v = dict(v)
        try:
            s = float(v.get("strength", 0.8))
        except (TypeError, ValueError):
            s = 0.8
        v["strength"] = min(1.0, max(0.0, s))
        if v["strength"] <= 0.0:
            v = None
        else:
            old = (before or {}).get("noise_clean") or {}
            if v.get("audio_key") and (
                    not isinstance(old, dict)
                    or abs(float(old.get("strength") or -1) - v["strength"]) > 1e-6
                    or old.get("audio_key") != v.get("audio_key")):
                for k in ("audio_key", "floor_db", "reduction_db"):
                    v.pop(k, None)
            if notes is not None and v != old:
                notes.append(
                    f"noise_clean: background noise is cleaned from the "
                    f"footage's sound at strength {v['strength']:g}; the "
                    "render measures the floor where nobody speaks.")
    edl["noise_clean"] = v


def check_fx_devices(before, after):
    """Wave 1 write gate (worker/devices/INTERFACES_W1.md §5): every fx item a
    batch adds or changes that names a ``device`` must name an existing card
    whose ``fx_type`` is the item's type, and a ``dark`` card only while its
    flag is on. Items the batch leaves as they were are not re-judged (a card
    that goes dark later never blocks an unrelated edit). Department verbs
    write through apply_batch, so a verb and a stale client's batch pass the
    very same gate. Raises ValueError."""
    old = {i.get("id"): i for i in (before or {}).get("fx") or []
           if isinstance(i, dict)}
    cards = None
    for item in (after or {}).get("fx") or []:
        if not isinstance(item, dict) or not item.get("device"):
            continue
        if old.get(item.get("id")) == item:
            continue
        cards = _device_cards() if cards is None else cards
        card = cards.get(item["device"])
        if card is None:
            raise ValueError(f"fx '{item.get('id')}': device "
                             f"{item['device']!r} is not a known device card.")
        if card.get("fx_type") and card["fx_type"] != item.get("type"):
            raise ValueError(f"fx '{item.get('id')}': device {card['id']} "
                             f"writes fx type {card['fx_type']}, not "
                             f"{item.get('type')}.")
        if card.get("status") == "dark" and not (
                card.get("flag") and _flag_on(card["flag"])):
            raise ValueError(f"fx '{item.get('id')}': device {card['id']} is "
                             "not available yet (dark).")


# ── Wave 1, track 1A: behind the subject through the PROGRAM matte ──────
# (worker/devices/INTERFACES_W1.md §6.3, the behind_subject rule). A
# behind-subject motion graphic (or a text whose ``behind`` names only this
# key) needs no measured mask clip any more: the renderer carries the
# person matte, measured once in source space, through the picture's own
# chain (worker/matte_track.py). A stale MCP client — which cannot measure
# anything — writes one with a plain upsert; this fills in the SubjectMatte
# that names the program matte (matte_track.PROGRAM_KEY; a test pins the
# two literals equal) and the source span under the item's window. Where no
# matte is measured yet the render draws its face-safe fallback and says so.
PROGRAM_MATTE_KEY = "sidecar:matte.person"
PROGRAM_MATTE_LIVE = True           # flipped with matte_track.LIVE


def program_matte_live():
    if os.getenv("PROGRAM_MATTE_OFF", "0").strip().lower() in (
            "1", "true", "yes", "on"):
        return False
    config = sys.modules.get("config")     # never imported from here
    if config is not None and getattr(config, "PROGRAM_MATTE_OFF", False):
        return False
    return PROGRAM_MATTE_LIVE


def _program_behind(edl, item):
    """The SubjectMatte naming the program matte for ``item``'s window, or
    None (no main footage under it)."""
    try:
        try:
            from timeline import Timeline
        except ImportError:
            from worker_timeline import Timeline
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed") or [])
        a, b = float(item["start"]), float(item["end"])
    except Exception:  # noqa: BLE001 — the item is refused as before
        return None
    spans = []
    for (s, e), pcs, off, L in zip(tl.segs, tl.pieces, tl.offsets,
                                   tl.seg_out_len):
        lo, hi = max(a, off), min(b, off + L)
        if hi - lo <= 1e-4:
            continue
        acc = off
        for ps, pe, f in pcs:
            plen = (pe - ps) / f
            x, y = max(lo, acc), min(hi, acc + plen)
            if y - x > 1e-4:
                spans.append((ps + (x - acc) * f, ps + (y - acc) * f))
            acc += plen
    if not spans:
        return None
    lo = round(min(x for x, _y in spans), 2)
    hi = round(max(y for _x, y in spans), 2)
    if hi - lo < 0.2:
        hi = round(lo + 0.2, 2)
    return {"asset_key": PROGRAM_MATTE_KEY, "src_start": lo, "src_end": hi,
            "fp": "program-matte", "method": "program"}


def _behind_through_program_matte(edl, before=None):
    """Fill program-matte SubjectMattes in place (see above): a
    behind_subject motion item without ``behind``, and any text or motion
    item whose ``behind`` names PROGRAM_MATTE_KEY. Raises ValueError where
    the window of an item the batch WROTE holds no main footage; an item
    the batch left untouched keeps its stored mask there (a keep edit or an
    insert elsewhere in the batch is never refused for it — the render
    draws it as a plain title until footage plays under it again)."""
    live = program_matte_live()
    prev = {}
    for layer in ("motion", "texts"):
        for item in (before or {}).get(layer) or []:
            if isinstance(item, dict) and item.get("id") is not None:
                prev[(layer, item["id"])] = item
    for layer in ("motion", "texts"):
        for item in edl.get(layer) or []:
            if not isinstance(item, dict):
                continue
            b = item.get("behind")
            named = isinstance(b, dict) and \
                b.get("asset_key") == PROGRAM_MATTE_KEY
            bare = (layer == "motion"
                    and item.get("layer") == "behind_subject" and not b)
            if not (named or bare):
                continue
            if not live:
                if bare:
                    raise ValueError(
                        "A behind_subject motion graphic needs its subject "
                        "mask; place it with add_motion_graphic("
                        "layer='behind_subject').")
                raise ValueError("The program matte is off on this server: "
                                 "place the item with add_text_behind / "
                                 "add_motion_graphic(layer='behind_subject').")
            filled = _program_behind(edl, item)     # the CURRENT window
            if filled is None and named and \
                    prev.get((layer, item.get("id"))) == item:
                continue                    # untouched: as it was
            if filled is None:
                raise ValueError(
                    f"{layer} '{item.get('id')}' cannot go behind the "
                    "subject: no main footage plays under its window.")
            item["behind"] = dict(b or {}, **filled) if named else filled


def project_media_keys(conn, project_id):
    with conn.cursor() as cur:
        cur.execute("SELECT storage_key,duration_s FROM assets WHERE project_id=%s", (project_id,))
        return {row["storage_key"]: row for row in cur.fetchall()}


def media_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("asset_key", "storage_key", "vocals_key", "accomp_key") and item:
                if not isinstance(item, str):
                    raise ValueError("A media reference must be a storage key string.")
                yield item
            else:
                yield from media_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from media_keys(item)


def _motion_refs(edl):
    """The project media named by motion graphics' asset params."""
    refs = set()
    for item in (edl or {}).get("motion") or []:
        if not isinstance(item, dict):
            continue
        try:
            import motion_templates
            refs |= set(motion_templates.asset_params(
                item.get("template") or "", item.get("params") or {}).values())
        except Exception:
            continue
    return refs


def _check_new_motion_params(before, edl):
    """A motion graphic a batch adds or changes passes add_motion_graphic's
    strict parameter check (motion_templates.check_params): validate_edl's
    lenient pass would store phrase_build row sizes 's'/'xl' the template
    cannot read. Items the batch leaves as they were are not re-judged."""
    import motion_templates
    old = {m.get("id"): m for m in (before or {}).get("motion") or []
           if isinstance(m, dict)}
    for item in edl.get("motion") or []:
        if not isinstance(item, dict):
            continue
        prev = old.get(item.get("id"))
        if prev is not None and all(prev.get(k) == item.get(k)
                                    for k in ("template", "params", "html")):
            continue
        params = item.get("params")
        if isinstance(params, dict) and "allow_face_overlap" in params:
            # the write's flag passed inside params, as add/set_motion_graphic
            # take it (motion_tools._hoist_face_flag): honoured, not refused
            try:
                accepts = motion_templates.spec(str(item.get("template") or ""))["params"]
            except (ValueError, KeyError):
                accepts = {}
            if "allow_face_overlap" not in accepts:
                params = dict(params)
                flag = params.pop("allow_face_overlap")
                item["params"] = params
                if item.get("allow_face_overlap") is None:
                    item["allow_face_overlap"] = (
                        flag.strip().lower() in ("1", "true", "yes", "on")
                        if isinstance(flag, str) else bool(flag))
        try:
            motion_templates.check_params(str(item.get("template") or ""),
                                          item.get("params") or {}, html=item.get("html"))
        except ValueError as e:
            raise ValueError(f"motion '{item.get('id')}': {e}")
        if prev is not None and prev.get("params") == item.get("params"):
            _check_capture_box(item)


def _check_capture_box(item):
    """A motion item's ``box`` is a CAPTURE window: only that part of the
    composition renders. One that misses where the graphic draws (its
    measured footprint) renders nothing, and the write said it succeeded
    (Oct 22 Kamath run, kd 3805 v39: a typeset given box [0.06, 0.86, 0.94,
    0.97] while it draws at y 0.50-0.80 vanished)."""
    box = item.get("box")
    fp = (item.get("footprint") or {}).get("box")
    try:
        bx = [float(v) for v in box or []]
        fx = [float(v) for v in fp or []]
    except (TypeError, ValueError):
        return
    if len(bx) != 4 or len(fx) != 4:
        return
    inter = max(0.0, min(bx[2], fx[2]) - max(bx[0], fx[0])) * \
        max(0.0, min(bx[3], fx[3]) - max(bx[1], fx[1]))
    area = max(1e-9, (fx[2] - fx[0]) * (fx[3] - fx[1]))
    if inter >= .1 * area:
        return
    how = ("move a typeset with set_typeset(region=...)"
           if item.get("template") == "typeset" else
           "place a template with its x/y params (set_motion_graphic)")
    raise ValueError(
        f"motion '{item.get('id')}': box {[round(v, 3) for v in bx]} is a "
        "capture window (only that part of the composition renders) and "
        f"this graphic draws at x {fx[0]:.2f}-{fx[2]:.2f}, y {fx[1]:.2f}-"
        f"{fx[3]:.2f}, outside it: nothing of it would show. Leave box out "
        f"and {how}.")


# An item whose end is this close to the programme's end before the batch
# ran with it to the end.
END_WITH_PROGRAMME_S = 0.06
# Program-time item lists whose end moves with a shortened programme:
# (dotted path, display name). Overlays end at start + duration_s.
_END_LAYERS = (("motion", "motion"), ("texts", "text"), ("vectors", "vector"),
               ("effects.picture_cards", "picture card"),
               ("effects.zooms", "zoom"), ("effects.stylize", "stylize"),
               ("effects.custom", "custom filter"),
               ("effects.regions", "region"), ("fx", "fx"))


def _layer_items(edl, path):
    node = edl
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return [i for i in node or [] if isinstance(i, dict)] \
        if isinstance(node, list) else []


def _programme_end(edl):
    try:
        return float(program_duration(edl))
    except (KeyError, TypeError, ValueError):
        return None


def end_with_programme(before, edl, operations):
    """A batch that SHORTENS the programme (an insert or a hold removed, a
    keep trimmed) ends, at the new end, every item the batch did not author
    that ran with the programme to its old end; the rest that would now end
    past it are refused together, by name.

    The batch contract stands: authored times describe the resulting
    timeline, so nothing the batch names is moved and no start is ever
    remapped. Without this, removing a payoff hold failed one layer at a
    time: the owner's Jensen run, s25 (project 3762 v12/v13): 'motion[0]:
    end 32.35 exceeds the limit 31.35s', the headline re-ended by hand, then
    'picture card: end 32.35 exceeds the limit 31.35s', and the short was
    abandoned. Items the batch itself named are held to the same end: times
    past the programme have one meaning, up to its end, and a refusal cost a
    full model call each time. Returns the notes."""
    old_end, new_end = _programme_end(before), _programme_end(edl)
    if new_end is None:
        return []
    old_end = new_end if old_end is None else old_end
    ended, gone = [], []
    for path, name in _END_LAYERS + (("overlays", "overlay"),):
        node, leaf = edl, path.split(".")
        for part in leaf[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        for item in list(_layer_items(edl, path)):
            try:
                start = float(item.get("start"))
                end = (start + float(item["duration_s"]) if path == "overlays"
                       else float(item.get("end")))
            except (KeyError, TypeError, ValueError):
                continue
            short_tail = path == "overlays" and end - start < 0.2
            if end <= new_end + 0.01 and not short_tail:
                continue
            label = f"{name} '{item.get('id') or '?'}'"
            if new_end - start < 0.2 or short_tail:
                # Nothing of it is left to show.
                node[leaf[-1]] = [i for i in node[leaf[-1]] if i is not item]
                gone.append(label)
            elif path == "overlays":
                item["duration_s"] = round(new_end - start, 3)
                ended.append(label)
            else:
                item["end"] = round(new_end, 3)
                ended.append(label)
    notes = []
    if ended:
        notes.append((f"PROGRAMME END {old_end:g}s -> {new_end:g}s: "
                      if new_end < old_end - 0.005 else
                      f"PROGRAMME END {new_end:g}s: ")
                     + ", ".join(ended) + f" now end at {new_end:g}s.")
    if gone:
        notes.append(f"Past the programme's end ({new_end:g}s), removed: "
                     + ", ".join(gone) + ".")
    return notes


# Near misses a batch author means unambiguously (the owner's Codex runs,
# 13-16 Oct: each cost a rejected batch with a raw validation dump).
_NO_TRANSITION = ("cut", "none", "hard_cut", "hard cut", "")
_NONE_WORDS = frozenset(("none", "null", "nil", "off", "no", "n/a", ""))
_CARD_FIT = {"contain": "pad", "letterbox": "pad", "fit": "pad",
             "cover": "crop", "fill": "crop"}
_CARD_ANIM_MIN_S = 0.12


def _near_misses(edl, layers):
    """Normalize the values a batch plainly meant and return their notes."""
    notes = []
    fx = edl.get("effects") if "effects" in layers else None
    if isinstance(fx, dict):
        grade = fx.get("grade")
        if isinstance(grade, str) and grade.strip().lower() in _NONE_WORDS:
            fx["grade"] = None
            notes.append(f"effects.grade '{grade}' is no grade: cleared")
        tr = fx.get("transition")
        style = tr.get("style") if isinstance(tr, dict) else tr
        if tr is not None and isinstance(style, str) and \
                style.strip().lower() in _NO_TRANSITION:
            fx["transition"] = None
            notes.append(f"effects.transition '{style}' is a plain cut: stored as "
                         "no transition (null)")
        for card in fx.get("picture_cards") or []:
            if not isinstance(card, dict):
                continue
            cid = card.get("id") or "?"
            if isinstance(card.get("follow"), bool):
                if card["follow"]:
                    raise ValueError(
                        f"picture card {cid}: follow is the list of measured face "
                        "paths set_picture_card(source='auto', follow=true) writes, "
                        "not a switch. Leave it out for a still crop, or call "
                        "set_picture_card to measure it.")
                card.pop("follow")
                notes.append(f"picture card {cid}: follow false = no follow (left out)")
            fit = card.get("fit")
            if isinstance(fit, str) and fit.strip().lower() in _CARD_FIT:
                card["fit"] = _CARD_FIT[fit.strip().lower()]
                notes.append(f"picture card {cid}: fit '{fit}' stored as "
                             f"'{card['fit']}' (fit is 'crop' or 'pad')")
            dur = card.get("duration_s")
            if isinstance(dur, (int, float)) and not isinstance(dur, bool) \
                    and 0 <= dur < _CARD_ANIM_MIN_S:
                card["duration_s"] = _CARD_ANIM_MIN_S
                notes.append(f"picture card {cid}: duration_s is its entrance/exit "
                             f"animation (0.12-1.2 s), so {dur:g} is stored as 0.12; "
                             "the card's window is start-end")
    notes += _item_near_misses(edl, layers)
    notes += _give_missing_ids(edl, layers)
    if "texts" in layers:
        notes += _texts_long_enough(edl)
    return notes


# The id a batch item is given when it came without one, per layer.
_ID_PREFIX = {"texts": "tx", "inserts": "ins", "overlays": "ov",
              "music": "mu", "sfx": "sfx", "voiceover": "vo",
              "vectors": "vec", "motion": "mo", "fx": "fx"}


def _give_missing_ids(edl, layers):
    """An item written without an id gets the next free one of its layer.

    p5993 (19 Nov 2026): a paying user's promo line, five texts set in one
    batch without ids, came back "EDL shape invalid: texts.0.id Field
    required" and cost the editor a turn. The id is ours to give."""
    notes = []
    for layer in sorted(set(layers) & ITEM_LAYERS):
        items = edl.get(layer)
        if not isinstance(items, list):
            continue
        prefix = _ID_PREFIX.get(layer, layer[:3])
        taken = {str(i.get("id")) for i in items
                 if isinstance(i, dict) and i.get("id")}
        given, n = [], 0
        for item in items:
            if not isinstance(item, dict) or item.get("id"):
                continue
            n += 1
            while f"{prefix}{n}" in taken:
                n += 1
            item["id"] = f"{prefix}{n}"
            taken.add(item["id"])
            given.append(item["id"])
        if given:
            notes.append(f"{layer}: {len(given)} item(s) came without an id, "
                         f"given {', '.join(given[:12])}"
                         + (", ..." if len(given) > 12 else ""))
    return notes


def _texts_long_enough(edl):
    """Use available time at the authored position, preserving every onset."""
    from bisect import bisect_right
    from collections import defaultdict

    tracks = defaultdict(list)
    for item in edl.get("texts") or []:
        if isinstance(item, dict) and isinstance(item.get("start"), (int, float)):
            tracks[(item.get("x"), item.get("y"))].append(item)
    program_end = _programme_end(edl)
    notes = []
    for items in tracks.values():
        starts = sorted({item["start"] for item in items})
        for item in items:
            start, end = item["start"], item.get("end")
            if not isinstance(end, (int, float)) or not 0 <= end - start < TEXT_MIN_SPAN_S - 1e-6:
                continue
            pos = bisect_right(starts, start)
            limits = [start + TEXT_MIN_SPAN_S]
            if pos < len(starts):
                limits.append(starts[pos])
            if program_end is not None:
                limits.append(program_end)
            repaired = round(min(limits), 2)
            if repaired > start and abs(repaired - end) > 1e-6:
                item["end"] = repaired
                notes.append(f"text {item.get('id')} at {start:g}s: end {end:g}s to {repaired:g}s")
    return notes


_INSERT_FIT = {"cover": "crop", "fill": "crop", "contain": "pad",
               "letterbox": "pad", "fit": "pad", "blur": "pad_blur",
               "blurred": "pad_blur"}
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic")


def _media_kind(key):
    return "image" if str(key or "").lower().endswith(_IMAGE_EXTS) else "video"


def _item_near_misses(edl, layers):
    """One spelling across the item layers: 'none' on a field that has no
    'none' means no such field, and a field the item needs is read from it."""
    notes = []
    for item in (edl.get("overlays") if "overlays" in layers else None) or []:
        if not isinstance(item, dict):
            continue
        for side in ("entrance", "exit"):
            if str(item.get(side)).strip().lower() in _NONE_WORDS:
                item.pop(side, None)
        if not item.get("kind") and item.get("asset_key"):
            item["kind"] = _media_kind(item["asset_key"])
    for item in (edl.get("inserts") if "inserts" in layers else None) or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("motion")).strip().lower() in _NONE_WORDS:
            item.pop("motion", None)
        if "clip_start_s" in item:
            item.setdefault("source_start_s", item.pop("clip_start_s"))
            item.pop("clip_start_s", None)
        if item.get("kind") not in ("video", "image") and item.get("asset_key"):
            item["kind"] = _media_kind(item["asset_key"])
        fit = item.get("fit")
        if isinstance(fit, str) and fit.strip().lower() in _INSERT_FIT:
            item["fit"] = _INSERT_FIT[fit.strip().lower()]
        elif fit is not None and fit not in ("crop", "pad", "pad_blur"):
            item.pop("fit", None)
    for item in (edl.get("texts") if "texts" in layers else None) or []:
        if not isinstance(item, dict):
            continue
        if item.get("motion") is not None and not isinstance(item["motion"], dict):
            item.pop("motion")
            notes.append(f"text {item.get('id') or '?'}: motion is an object "
                         "of keyframe lists, left out")
        if item.get("motion") and item.get("behind") is not None:
            item.pop("motion")
            notes.append(f"text {item.get('id') or '?'}: its motion left out, "
                         "a text behind the subject stays still")
        if isinstance(item.get("motion"), dict) and any(
                v not in (None, [], {}) for v in item["motion"].values()):
            # An authored curve owns the animation, as add_text has it.
            for side in ("entrance", "exit"):
                if item.get(side) not in (None, "none"):
                    item[side] = "none"
                    notes.append(f"text {item.get('id') or '?'}: {side} "
                                 "dropped, its motion curve owns the animation")
    captions = edl.get("captions") if "captions" in layers else None
    if isinstance(captions, dict):
        stray = {key: captions.pop(key) for key in tuple(captions)
                 if key in CaptionStyle.model_fields
                 and key not in ("mode", "style")}
        if stray:
            captions["style"] = {**stray, **(captions.get("style") or {})}
            notes.append(f"{', '.join(sorted(stray))} moved under "
                         "captions.style")
    if isinstance(captions, dict) and captions.get("mode") != "from_transcript":
        mode = str(captions.get("mode")).strip().lower()
        if mode in _NONE_WORDS:
            edl["captions"] = None
            notes.append("captions off: cleared")
        elif isinstance(captions.get("items"), list):
            edl["captions"] = captions["items"]
            notes.append("captions given as their own items: stored as that "
                         "list")
    if "keep" in layers and isinstance(edl.get("keep"), list):
        notes += _tidy_keep(edl)
    if "caption_mutes" in layers:
        notes += _mutes_inside_programme(edl)
    return notes


def _mutes_inside_programme(edl):
    mutes, end = edl.get("caption_mutes"), _programme_end(edl)
    if not isinstance(mutes, list) or end is None:
        return []
    held = []
    for index, span in enumerate(mutes):
        if isinstance(span, list) and len(span) == 2 \
                and isinstance(span[1], (int, float)) and span[1] > end:
            mutes[index] = [span[0], end]
            held.append(f"{span[1]:g}")
        elif isinstance(span, dict) and isinstance(span.get("end"), (int, float)) \
                and span["end"] > end:
            held.append(f"{span['end']:g}")
            span["end"] = end
    return ([f"caption mutes held to the programme's end {end:g}s."]
            if held else [])


def _tidy_keep(edl):
    """Keep spans sorted and whole: a repeated or overlapping span is one
    span. To show footage twice, insert it (inserts takes the main video)."""
    spans, bad = [], 0
    for span in edl["keep"]:
        try:
            start, end = float(span[0]), float(span[1])
        except (IndexError, KeyError, TypeError, ValueError):
            return []                   # the schema words this one
        if end <= start:
            bad += 1
            continue
        spans.append([start, end])
    spans.sort()
    merged = []
    for span in spans:
        if merged and span[0] < merged[-1][1] - 0.001:
            merged[-1][1] = max(merged[-1][1], span[1])
        else:
            merged.append(list(span))
    if len(merged) == len(edl["keep"]) and merged == spans:
        edl["keep"] = merged
        return []
    edl["keep"] = merged
    return [f"keep spans overlapped or were empty ({len(spans)} + {bad} empty "
            f"-> {len(merged)}): merged. To repeat footage, place it as an "
            "insert."]


def _on_keep_boundaries(edl):
    """Every insert lands on a splice point: within a second the nearest
    existing one, past that the kept span is split where the insert asked."""
    notes, inserts = [], edl.get("inserts")
    keep = edl.get("keep")
    if not isinstance(inserts, list) or not isinstance(keep, list) or not keep:
        return notes
    speed = edl.get("speed") or []
    try:
        for item in inserts:
            if not isinstance(item, dict) or item.get("at_output_s") is None:
                continue
            at = float(item["at_output_s"])
            bounds = keep_boundaries(keep, speed)
            near = min(bounds, key=lambda b: abs(b - at))
            if abs(near - at) <= 0.02:
                continue
            if abs(near - at) <= 1.0 or speed or at > bounds[-1]:
                item["at_output_s"] = near
                notes.append(f"insert {item.get('id') or '?'}: {at:g}s moved "
                             f"to the cut at {near:g}s")
                continue
            acc = 0.0
            for index, (start, end) in enumerate(keep):
                length = sped_len(start, end, speed)
                if at < acc + length:
                    point = round(start + (at - acc), 2)
                    keep[index:index + 1] = [[start, point], [point, end]]
                    break
                acc += length
            notes.append(f"insert {item.get('id') or '?'}: the kept footage "
                         f"was split at {at:g}s to take it")
    except (KeyError, TypeError, ValueError):
        return notes                    # the schema words this one
    return notes


_OP_ALIASES = (("action", ("op", "operation", "verb", "do")),
               ("layer", ("target", "path", "section")),
               ("value", ("data", "item", "patch", "body", "items")))
_ACTION_WORDS = {"add": "upsert", "update": "upsert", "patch": "upsert",
                 "merge": "upsert", "insert": "upsert", "create": "upsert",
                 "put": "upsert", "replace": "set", "delete": "remove",
                 "clear": "remove"}
_LAYER_WORDS = {"text": "texts", "insert": "inserts", "overlay": "overlays",
                "vector": "vectors", "caption": "captions",
                "motion_graphics": "motion", "fades": "effects"}


def _fit_operation(op, before, notes):
    """One operation in the batch's own shape. Only machine syntax is read:
    the keys and tokens a batch author writes against our schema."""
    if isinstance(op, str):
        try:
            op = json.loads(op)
        except ValueError:
            return op
    if not isinstance(op, dict):
        return op
    op = dict(op)
    for key, spellings in _OP_ALIASES:
        for spelling in spellings:
            if key not in op and spelling in op:
                op[key] = op.pop(spelling)
    action = op.get("action")
    if isinstance(action, str):
        op["action"] = _ACTION_WORDS.get(action.strip().lower(),
                                         action.strip().lower())
    layer = op.get("layer")
    if isinstance(layer, str):
        layer = op["layer"] = _LAYER_WORDS.get(layer.strip().lower(),
                                               layer.strip().lower())
    extra = {k: op.pop(k) for k in tuple(op)
             if k not in ("action", "layer", "value", "id")}
    if extra:
        if isinstance(op.get("value"), dict):
            op["value"] = {**extra, **op["value"]}
        elif "value" not in op:
            op["value"] = extra
    if op.get("action") == "set" and "value" in op and op["value"] is None \
            and layer in ITEM_LAYERS and (before or {}).get(layer):
        # Nothing does not mean delete what is there: a batch that also sets
        # effects sent fx null, and 89 dissolves hung on the reading of it.
        notes.append(f"{layer} left as it is: to clear it, set it to []")
        return {**op, "action": "noop"}
    value = op.get("value")
    if isinstance(value, str) and value.strip()[:1] in ("[", "{"):
        try:
            op["value"] = value = json.loads(value)
        except ValueError:
            pass
    # A field of effects named as a layer, or as an id on the effects layer.
    field = (layer if layer not in LAYERS else
             op.get("id") if layer == "effects" else None)
    if isinstance(field, str) and field in Effects.model_fields:
        rows = ((before or {}).get("effects") or {}).get(field)
        item_id = op.get("id") if layer not in LAYERS else None
        if isinstance(rows, list) and (op.get("action") == "remove"
                                       or isinstance(value, dict)):
            # One item of a list inside effects, named by its id.
            item_id = item_id or (value or {}).get("id")
            kept = [row for row in rows if row.get("id") != item_id]
            if op.get("action") != "remove":
                old = next((r for r in rows if r.get("id") == item_id), {})
                kept.append({**old, **value})
            value = kept
        op.update(layer="effects", action="upsert", value={field: value})
        op.pop("id", None)
        return op
    if layer == "effects" and isinstance(value, list):
        merged = {}
        for row in value:
            if isinstance(row, dict) and row.get("kind") in Effects.model_fields:
                rest = {k: v for k, v in row.items() if k != "kind"}
                merged[row["kind"]] = (rest.get("preset")
                                       if row["kind"] == "grade" else rest)
        if merged:
            op.update(action="upsert", value=merged)
            return op
    if layer == "canvas" and isinstance(value, dict) and "width" not in value:
        size = _canvas_size(value.get("ratio") or value.get("aspect"))
        if size:
            fill = value.get("bg_color") or value.get("background")
            op["value"] = {"width": size[0], "height": size[1],
                           **({"bg_color": fill} if fill else {}),
                           **({"fps": value["fps"]} if "fps" in value else {})}
    if layer in ITEM_LAYERS and op.get("action") == "set" and not op.get("id"):
        if isinstance(value, dict):
            op["value"] = [value] if value else []
    return op


def _split_list_upsert(op):
    if (isinstance(op, dict) and op.get("action") == "upsert"
            and op.get("layer") in ITEM_LAYERS and not op.get("id")
            and isinstance(op.get("value"), list)
            and all(isinstance(row, dict) for row in op["value"])):
        return [{"action": "upsert", "layer": op["layer"], "value": row,
                 **({"id": row["id"]} if row.get("id") else {})}
                for row in op["value"]]
    return [op]


def _remove_elsewhere(edl, layer, item_id):
    """A remove that named the wrong layer: the id is what it means. Named
    nowhere, the state it asked for already holds."""
    for name, rows in list((edl.get("effects") or {}).items()):
        if isinstance(rows, list) and any(
                isinstance(row, dict) and row.get("id") == item_id
                for row in rows):
            edl["effects"][name] = [row for row in rows
                                    if row.get("id") != item_id]
            return f"{item_id} is in effects.{name}, not {layer}: removed there."
    for name in ITEM_LAYERS:
        rows = edl.get(name)
        if isinstance(rows, list) and any(
                isinstance(row, dict) and row.get("id") == item_id
                for row in rows):
            edl[name] = [row for row in rows if row.get("id") != item_id]
            return f"{item_id} is in {name}, not {layer}: removed there."
    return f"{item_id} is not in this edit: nothing to remove."


def _patch_effects_row(edl, item_id, value):
    """One row of a list inside effects, found by its id. A field of effects
    named as the id (the batch-upsert-effects class) keeps working."""
    effects = edl.get("effects") or {}
    for name, rows in effects.items():
        if not isinstance(rows, list):
            continue
        for at, row in enumerate(rows):
            if isinstance(row, dict) and row.get("id") == item_id:
                rows[at] = {**row, **value, "id": item_id}
                return f"{item_id} in effects.{name} changed."
    if item_id in Effects.model_fields:
        edl["effects"] = {**effects, item_id: value}
        return f"effects.{item_id} set."
    named = [row.get("id") for rows in effects.values() if isinstance(rows, list)
             for row in rows if isinstance(row, dict) and row.get("id")]
    raise ValueError(f"effects has no item {item_id}: its items are "
                     f"{', '.join(map(str, named[:12])) or 'none'}.")


def _canvas_size(ratio):
    try:
        wide, high = (float(side) for side in str(ratio).split(":"))
    except ValueError:
        return None
    if wide <= 0 or high <= 0:
        return None
    if wide >= high:
        return int(round(1080 * wide / high / 2) * 2), 1080
    return 1080, int(round(1080 * high / wide / 2) * 2)


def _style_field_hint(path, unknown):
    """A caption track given its style fields at the top level: say where
    they go instead of only listing them."""
    if path != "captions":
        return ""
    style = sorted(set(unknown) & set(CaptionStyle.model_fields))
    if not style:
        return ""
    return (f" {', '.join(style)} {'is a style field' if len(style) == 1 else 'are style fields'}: "
            "put them under captions.style, e.g. {\"mode\": \"from_transcript\", "
            "\"style\": {\"font\": ..., \"size\": ...}}.")


_REFUSED_VALUE = re.compile(
    r"^([a-z_]+(?:\.\w+)*)\n\s+(?:Input should be|Value error)", re.M)
_DROPPABLE = frozenset(("entrance", "exit", "motion_motif", "fit", "motion",
                        "transition", "easing", "ease"))


def _drop_refused_values(edl, message):
    """An optional styling field our schema refused, named in our own
    validation text: the item stands without it, and the result says so."""
    dropped = []
    for path in _REFUSED_VALUE.findall(message):
        parts = path.split(".")
        node = edl
        for part in parts[:-1]:
            if isinstance(node, list) and part.isdigit() \
                    and int(part) < len(node):
                node = node[int(part)]
            elif isinstance(node, dict):
                node = node.get(part)
            else:
                node = None
        if parts[-1] in _DROPPABLE and isinstance(node, dict) \
                and parts[-1] in node:
            value = node.pop(parts[-1])
            dropped.append(f"{path}: {str(value)[:30]!r} is not a value it "
                           "takes, left out.")
    return dropped


def captions_on_programme(edl, duration, operations):
    """Caption lines the batch wrote on the OUTPUT clock are placed where the
    customer sees them, never refused.

    A main video's captions live on the SOURCE clock, but a batch's authored
    times describe the resulting timeline (this module's contract), so a model
    that lengthens the film with tail clips in the same batch writes its
    captions to the new end. Those lines failed the whole batch: 'captions[7]:
    end 31.5 exceeds the limit 30.85s' (P0 #77, project 6871, 18 Dec 2026:
    the film grew to 44.8 s, the last 14 s of narration captions were lost
    and the request ended partial). A line that ends past the source is read on
    the output clock: over kept footage it maps back to source
    seconds (add_captions does the same); over a clip or a hold, where the
    source has no picture, it becomes a subtitle on the text layer, which is
    timed on the final programme. Lines inside the source are untouched.
    Returns the notes."""
    if "captions" not in {op.get("layer") for op in operations} \
            or not isinstance(edl.get("captions"), list) or not edl.get("keep"):
        return []
    try:
        try:
            from timeline import Timeline
        except ImportError:
            from worker_timeline import Timeline
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed") or [])
        prog_end = float(program_duration(edl))
    except Exception:  # noqa: BLE001 - validation names whatever is wrong
        return []
    src_end = float(duration) if isinstance(duration, (int, float)) else None
    kept, carried, mapped = [], [], []
    taken = {str(t.get("id")) for t in edl.get("texts") or []
             if isinstance(t, dict)}
    for item in edl["captions"]:
        try:
            s, e = float(item["start"]), float(item["end"])
            text = str(item.get("text") or "").strip()
        except (KeyError, TypeError, ValueError, AttributeError):
            kept.append(item)
            continue
        # Only a line that runs past the source names output seconds for
        # sure; a line on a cut stretch of the source stays as written.
        past_source = src_end is not None and e > src_end + 0.01
        if not past_source or not text or e <= s or s >= prog_end - 0.05:
            kept.append(item)
            continue
        e = min(e, prog_end)
        a, b = tl.out_to_src(s), tl.out_to_src(e)
        if a is not None and b is not None and b - a > 0.05 \
                and abs((e - s) - (b - a)) < 0.05:
            kept.append({**item, "start": round(a, 3), "end": round(b, 3)})
            mapped.append(f"{s:g}-{e:g}s")
            continue
        n = len(carried) + 1
        while f"tx.cap.{n}" in taken:
            n += 1
        taken.add(f"tx.cap.{n}")
        carried.append({"id": f"tx.cap.{n}", "text": text,
                        "start": round(s, 3), "end": round(e, 3),
                        "template": "subtitle"})
    if not carried and not mapped:
        return []
    edl["captions"] = kept
    if carried:
        edl["texts"] = list(edl.get("texts") or []) + carried
    notes = []
    if mapped:
        notes.append("captions written on the output clock, placed on the "
                      "footage they sit over: " + ", ".join(mapped))
    if carried:
        notes.append(
            "captions past the footage, over the clips at the end, set as "
            "subtitles on the film's timeline: "
            + ", ".join(f"{c['id']} {c['start']:g}-{c['end']:g}s"
                        for c in carried))
    return notes


def _keep_inside_source(edl, duration):
    """A keep end past the source means up to its end."""
    if not isinstance(edl.get("keep"), list) or not duration:
        return []
    trimmed, spans = [], []
    for span in edl["keep"]:
        start, end = span[0], span[1]
        if start >= duration - 0.05:
            trimmed.append(f"[{start:g}, {end:g}]")
            continue
        if end > duration + 0.75:
            trimmed.append(f"[{start:g}, {end:g}]")
            end = round(duration, 2)
        spans.append([start, end])
    edl["keep"] = spans
    return ([f"keep held to the source's {duration:g}s: "
             + ", ".join(trimmed) + "."] if trimmed else [])


def apply_batch(before, operations, duration, allowed_keys, notes=None,
                empty_keep_canvas=None):
    """``notes``: an optional list the batch appends its receipts to (an
    item ended with a shortened programme)."""
    if not isinstance(operations, list) or not 1 <= len(operations) <= 64:
        raise ValueError("Supply between 1 and 64 edit operations.")
    if len(json.dumps(operations, allow_nan=False)) > 256_000:
        raise ValueError("This edit batch is too large; split it into smaller batches.")
    edl = copy.deepcopy(before)
    near_ops = []
    operations = [_fit_operation(op, before, near_ops)
                  for op in copy.deepcopy(operations)]
    # An item upsert written with a list of rows is one upsert per row (each
    # by its own id, a new row given one), as the editor meant it.
    operations = [row_op for op in operations
                  for row_op in _split_list_upsert(op)]
    # Keys already in the EDL were placed by Valmera's own tools (erase
    # patches, subject mattes, fetched stock, library sounds) and validated
    # when written; many never appear in the project's assets table. Only
    # media a batch INTRODUCES must be attached to the project — re-checking
    # the whole EDL refused every later batch once such a key was present.
    known = set(media_keys(before)) | _motion_refs(before)
    for op in operations:
        if not isinstance(op, dict) or set(op) - {"action", "layer", "value", "id"}:
            raise ValueError('An operation is {"action", "layer", "value", '
                             '"id"}, for example {"action": "upsert", "layer": '
                             '"texts", "id": "tx1", "value": {"end": 5}}.')
        action, layer = op.get("action"), op.get("layer")
        if action == "noop":
            continue
        if layer == "text":
            layer = op["layer"] = "texts"
        # An explicitly named object is an item patch, never a replacement
        # for its entire list. Preserve its siblings and still validate the
        # resulting EDL atomically below.
        if action == "set" and layer in ID_LAYERS and op.get("id") \
                and isinstance(op.get("value"), dict):
            action = op["action"] = "upsert"
        if layer == "patches" and action == "remove":
            # Erase patches are read in get_edl; a remove by id means them.
            edl["patches"] = [item for item in edl.get("patches") or []
                              if item.get("id") != op.get("id")]
            continue
        if layer == "fx":
            # Engine/test fx types render but are never authored.
            value = op.get("value")
            for item in (value if isinstance(value, list) else [value]):
                kind = item.get("type") if isinstance(item, dict) else None
                if kind in FX_TYPES and kind not in FX_AUTHORABLE_TYPES:
                    raise ValueError(f"fx type {kind} is internal to the "
                                     "engine and cannot be authored.")
        if not isinstance(layer, str) or layer not in LAYERS:
            raise ValueError(f"Unsupported batch layer: {layer}. "
                             "Use get_edl for exact layer shapes; transitions "
                             "are inside effects, or call set_transitions.")
        if layer == "export" and action in ("set", "upsert") \
                and op.get("value") is not None:
            # The size as every surface teaches it (max_size_gb, '4.5 GB') in
            # the schema's own fields BEFORE it is written or merged: read
            # later, max_size_gb was "renamed" to its near spelling
            # max_size_mb and a 4.5 GB DVD target became 4.5 MB.
            op["value"] = export_input(op["value"])
        if action == "set":
            if "value" not in op:
                raise ValueError("A set operation requires value.")
            edl[layer] = copy.deepcopy(op["value"])
            if layer == "keep":
                edl.pop("split_keep_boundaries", None)
                if not op["value"] and empty_keep_canvas and edl.get("inserts") \
                        and not edl.get("canvas"):
                    # #2606 (p6636): keep [] with inserts left means "the
                    # inserted film is the whole program": a clip-only canvas
                    # program of the upload's frame, never a refusal
                    edl["canvas"] = dict(empty_keep_canvas)
                    edl["speed"] = []
                    cap = edl.get("captions")
                    if isinstance(cap, dict) and cap.get("mode") == "from_transcript":
                        edl["captions"] = None
                    if notes is not None:
                        notes.append("The original upload's footage is out: the inserted "
                                     "clips play end to end as the whole film on a "
                                     f"{empty_keep_canvas['width']}x{empty_keep_canvas['height']} canvas.")
        elif action == "upsert" and layer not in ITEM_LAYERS \
                and isinstance(op.get("value"), list):
            edl[layer] = copy.deepcopy(op["value"])   # a list layer has no ids
        elif action == "upsert" and layer == "effects" and op.get("id") \
                and isinstance(op.get("value"), dict):
            # The id of one zoom, region or picture card: that row changes.
            # Read as fields of effects it wrote nothing and came back as NO
            # CHANGE, and p5520's editor redid four zooms one call at a time.
            near_ops.append(_patch_effects_row(edl, op["id"], op["value"]))
        elif action == "upsert" and layer not in ITEM_LAYERS \
                and isinstance(edl.get(layer) or {}, dict) \
                and isinstance(op.get("value"), dict):
            # upsert on a layer that is one object patches its fields, the
            # same word doing the same thing on every layer.
            edl[layer] = {**(edl.get(layer) or {}), **op["value"]}
        elif action == "remove" and layer not in ID_LAYERS:
            # A field of an object layer by id; with no id, the whole layer.
            current = edl.get(layer)
            if op.get("id") and isinstance(current, dict) \
                    and op["id"] in current:
                edl[layer] = {k: v for k, v in current.items()
                              if k != op["id"]}
            elif op.get("id"):
                # #2834 (p6700): {"layer": "effects", "id": "zm1"} named a
                # zoom row inside effects.zooms, not a field of effects, and
                # answered NO CHANGE three times. The id is what it means.
                near_ops.append(_remove_elsewhere(edl, layer, op["id"]))
            elif not op.get("id"):
                edl[layer] = None if layer != "keep" else edl.get(layer)
        elif action in ("upsert", "remove") and layer in ID_LAYERS:
            item_id = _item_op_id(edl, layer, op)
            if item_id is None:
                # A remove that names nothing removes nothing: the asked-for
                # absence already holds (#1767's twin), never a refusal.
                near_ops.append(f"{layer}: a remove named no id, nothing removed")
                continue
            items = edl.get(layer) or []
            if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
                raise ValueError(f"{layer} must be a list of objects.")
            edl[layer] = items
            at = next((i for i, item in enumerate(items) if item.get("id") == item_id), None)
            if action == "remove":
                if at is None:
                    near_ops.append(_remove_elsewhere(edl, layer, item_id))
                else:
                    items.pop(at)
            else:
                value = op.get("value")
                if not isinstance(value, dict):
                    raise ValueError("An upsert requires an object with the same id.")
                value = {k: v for k, v in value.items() if k != "id"}
                prior = items[at] if at is not None else {}
                merged = {**prior, **value, "id": item_id}
                # "upsert patches one object by id": a template's params
                # are patched key by key, as set_motion_graphic does. A
                # partial params dict replaced the whole set (Gates run,
                # 22 Oct: a motion upsert with params={'y': ...} dropped
                # the text, tier and kicker, so the graphic re-rendered at
                # its defaults). Every other key is replaced as before.
                if isinstance(prior.get("params"), dict) and \
                        isinstance(value.get("params"), dict) and \
                        not value.get("replace_params"):
                    merged["params"] = {**prior["params"], **value["params"]}
                merged.pop("replace_params", None)
                value = merged
                if layer == "fx" and at is None and not value.get("type"):
                    # Validation can only say it found no tag. The id is stale
                    # or new, and either way the call has what it needs.
                    named = ", ".join(str(i.get("id")) for i in items[:12])
                    raise ValueError(
                        f"fx has no item {item_id}: to change one, use its id"
                        f" ({named or 'there are none'}). A new transition on "
                        "a cut is set_junction(at=<seconds>, style=...).")
                if at is None:
                    items.append(value)
                else:
                    items[at] = value
        elif action == "reorder" and layer == "inserts":
            ids = op.get("value")
            items = edl.get("inserts") or []
            if not isinstance(items, list) or any(not isinstance(i, dict) or not isinstance(i.get("id"), str) for i in items):
                raise ValueError("Inserts must be a list of named objects.")
            if (not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
                    or len(set(ids)) != len(ids) or set(ids) != {i["id"] for i in items}):
                raise ValueError("Reorder must name every insert id exactly once.")
            if edl.get("keep"):
                raise ValueError("Reorder is for a canvas sequence; set insert positions for mixed footage.")
            lookup = {i["id"]: i for i in items}
            edl["inserts"] = [lookup[i] for i in ids]
            cursor = 0.
            for item in edl["inserts"]:
                item["at_output_s"] = cursor
                cursor += item["duration_s"]
        else:
            raise ValueError(f"Unsupported operation {action} on {layer}.")
    for layer in ITEM_LAYERS:
        items = edl.get(layer) or []
        if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
            raise ValueError(f"{layer} must be a list of objects.")
        ids = [i.get("id") for i in items if i.get("id")]
        if not all(isinstance(i, str) for i in ids):
            raise ValueError(f"{layer} ids must be strings.")
        if len(ids) != len(set(ids)):
            raise ValueError(f"Duplicate ids in {layer}.")
    if program_matte_live():
        # the program matte is not a project file (track 1A)
        known.add(PROGRAM_MATTE_KEY)
    foreign = (set(media_keys(edl)) | _motion_refs(edl)) - known - set(allowed_keys)
    if foreign:
        raise ValueError(
            "Use media attached to this project: "
            + ", ".join(sorted(map(str, foreign))[:3]) + " is not attached. "
            "Attached: "
            + (", ".join(sorted(map(str, allowed_keys))[:8]) or "none") + ".")
    near = _near_misses(edl, {op["layer"] for op in operations})
    near += _on_keep_boundaries(edl)
    if isinstance(duration, (int, float)) and "keep" in {
            op["layer"] for op in operations}:
        near += _keep_inside_source(edl, float(duration))
    moved = end_with_programme(before, edl, operations)
    moved += captions_on_programme(edl, duration, operations)
    if notes is not None:
        notes.extend(near_ops + near + moved)
    _check_new_motion_params(before, edl)
    # A graphic behind the subject needs a subject mask: a measured clip
    # (add_motion_graphic builds one) or, from Wave 1, the program matte.
    _behind_through_program_matte(edl, before)
    _noise_clean_node(edl, before, notes)
    try:
        normalized = validate_edl(edl, duration).model_dump()
    except ValueError as exc:
        dropped = _drop_refused_values(edl, str(exc))
        if not dropped:
            raise
        near_ops.extend(dropped)
        if notes is not None:
            notes.extend(dropped)
        normalized = validate_edl(edl, duration).model_dump()
    check_fx_devices(before, normalized)
    if isinstance(allowed_keys, dict):
        # A clip window past its source's end is moved back inside it (p5993
        # gate, 26 Nov: "Clip m20 extends beyond its source video" refused a
        # whole montage batch twice). The clip keeps its length when the
        # source is long enough, else it plays the whole source.
        refit = False
        for item in normalized.get("inserts") or []:
            asset_duration = (allowed_keys.get(item["asset_key"]) or {}).get("duration_s")
            if item["kind"] == "video" and asset_duration:
                rate = float(item.get("rate") or 1)
                src = float(asset_duration)
                need = float(item["duration_s"]) * rate
                end = float(item.get("source_start_s") or 0) + need
                if end > src + .05:
                    if need <= src:
                        item["source_start_s"] = round(max(0.0, src - need - .02), 3)
                        msg = (f"clip {item['id']}: its window ran past the {src:.2f} s source; "
                               f"it now starts at {item['source_start_s']:.2f} s, same length")
                    else:
                        item["source_start_s"] = 0.0
                        item["duration_s"] = round(max(.1, (src - .02) / rate), 3)
                        refit = True
                        msg = (f"clip {item['id']}: the {src:.2f} s source is shorter than the "
                               f"window; it plays the whole source ({item['duration_s']:.2f} s)")
                    near_ops.append(msg)
                    if notes is not None:
                        notes.append(msg)
        if refit:
            normalized = validate_edl(normalized, duration).model_dump()
    # Pydantic's historical EDL schema tolerates extras. A field it would
    # have dropped silently is said in the result: the near spelling of a real
    # field is kept, anything else is named as left out.
    left_out, renamed = [], []
    def check_fields(raw, clean, path):
        if isinstance(raw, dict) and isinstance(clean, dict):
            unknown = set(raw) - set(clean)
            for key in sorted(unknown):
                near = difflib.get_close_matches(
                    key, [k for k in clean if k not in raw], n=1, cutoff=0.8)
                if near:
                    renamed.append((raw, key, near[0], path))
                    unknown = unknown - {key}
            if unknown:
                left_out.append(f"{path}: {', '.join(sorted(unknown))}."
                                + _style_field_hint(path, unknown))
            for key, value in raw.items():
                if key in clean:
                    check_fields(value, clean[key], f"{path}.{key}")
        elif isinstance(raw, list) and isinstance(clean, list):
            # validate_edl re-sorts item layers (motion by start, ...): pair
            # items by id where they have one, never by position — an item
            # added before an existing one is not that one's "unknown field"
            by_id = {c.get("id"): c for c in clean
                     if isinstance(c, dict) and c.get("id")}
            for index, value in enumerate(raw):
                if isinstance(value, dict) and value.get("id") in by_id:
                    checked = by_id[value["id"]]
                elif index < len(clean):
                    checked = clean[index]
                else:
                    continue
                check_fields(value, checked, f"{path}[{index}]")
    for layer in {op["layer"] for op in operations}:
        check_fields(edl.get(layer), normalized.get(layer), layer)
    if renamed:
        for raw, key, field, path in renamed:
            raw[field] = raw.pop(key)
            left_out.append(f"{path}: read {key} as {field}.")
        normalized = validate_edl(edl, duration).model_dump()
    if left_out and notes is not None:
        notes.extend("Not a field, left out of " + row
                     if "read " not in row else row for row in left_out)
    return normalized

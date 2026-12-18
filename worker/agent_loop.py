"""Agent turn (job type "agent_turn"): one OpenAI tool-calling loop per user
chat message. Every tool call is persisted as an 'activity' chat message so
the frontend shows live progress over the existing polling channel."""

import difflib
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid

import agent_tools
import ask_targets
import claude_lane
import claude_trial
import edit_rung
import config
import db as dbx
import director
import editorial_contracts
import finishing_review
import grammar
import llm
import model_prices
import motion_contract
import motion_judge
import music_search
import preference_memory
import quality_verifier
import request_scope
import followup_recipes
import read_tools
import reference_profile
import reply_grounding
import reply_language
import remote
import request_intent
import visual_index
import sfx_search
import song_find
import spend_ledger
import storage
import story_critic
import timeline
import version as worker_version
from agent_prompt import project_state_block, system_prompt
from schemas import describe_edl, edl_signature, program_duration

# Set by main._on_shutdown when Render SIGTERMs the container (every deploy).
# The turn loop checks it between iterations and finalizes honestly inside
# the grace window instead of dying and leaving the reaper to guess.
SHUTDOWN = threading.Event()


def _sleep_keeping_lease(worker_db, job_id, seconds, progress=5):
    """Sleep through a TPM wait without letting the reaper think we died.

    heartbeat_forever should cover this, but a wedged beat plus a 60s sleep
    is exactly how a live turn became 'Worker died'. Touch the lease every
    15s while we wait."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        try:
            worker_db.run(dbx.set_progress, job_id, progress)
        except Exception:
            pass
        time.sleep(min(15.0, left))


def _shift_turn_clocks_for_provider_wait(t_start, turn_started,
                                         turn_deadline, waited_s):
    """Exclude provider-capacity sleeps from the user's editing clocks.

    The inactivity and absolute limits exist to stop an editor that is
    spending time without finishing the request.  A fleet TPM reservation or
    a provider 429 is not editing time: no model or tool is running.  Counting
    those sleeps killed healthy turns after only a few minutes of actual work
    during bursts.  Wall-clock telemetry remains untouched; only the two
    safety clocks (and the derived finalization deadline) move forward.
    """
    waited = max(0.0, float(waited_s or 0.0))
    return (float(t_start) + waited,
            float(turn_started) + waited,
            float(turn_deadline) + waited)


_NON_PRODUCTIVE_CONTINUATION_REASONS = {
    "platform drain",
    "awaiting complete preview",
    "awaiting serial background job",
}

# A request keeps working until it is fulfilled (owner, 25 Oct 2026: "is
# that the product we want to build?" about a one-try-then-stop policy). What
# bounds verification-driven repair is evidence of being STUCK, not a count:
# a reviewer category that recurs after one repair becomes advisory
# (request_scope.demote_recurring), and a verification continuation whose
# unresolved set is exactly the one the previous slice already failed on is
# not started again (_verification_stuck). These counts are the backstop for
# a reviewer that finds something NEW on every version; the logical turn's
# AGENT_MAX_PRODUCTIVE_SLICES still bounds the whole request.
MAX_QUALITY_REPAIR_PUSHBACKS = 3
MAX_VERIFICATION_CONTINUATIONS = 4


# Said whenever the repeated-blocker stop leaves its stagnant slices
# unbilled (db.charge_turn_credits exclude_job_ids).
_UNBILLED_NOTE = (" The repeated attempts at the end that made no progress "
                  "are not charged.")


def _stagnant_job_ids(state, job_id, stagnant):
    """The execution slices of this logical turn, in order, that ended with
    no objective progress since the turn last made some: ``stagnant`` True
    adds this slice, False (it progressed) restarts the run, None keeps it.
    The repeated-blocker stop leaves exactly these slices unbilled."""
    previous = []
    for value in (state or {}).get("stagnant_job_ids") or []:
        try:
            previous.append(int(value))
        except (TypeError, ValueError):
            continue
    if stagnant is False:
        return []
    if stagnant:
        try:
            current = int(job_id)
        except (TypeError, ValueError):
            return previous
        return previous + ([current] if current not in previous else [])
    return previous


def _continuation_work_slices(state, reason):
    """Count physical slices that performed or retried editorial work.

    Platform handoffs and render reconnection waits are operational pauses;
    counting them would make deployments or a slow render consume the user's
    editing allowance. Every other continuation is evidence that another
    physical slice was required to finish the same logical request.
    """
    previous = max(0, int((state or {}).get("work_slices") or 0))
    if reason in _NON_PRODUCTIVE_CONTINUATION_REASONS:
        return previous
    return previous + 1


def _silence_line(index):
    sil = [s for s in index.get("silences", []) if s[1] - s[0] >= 0.7]
    return (f"SILENCES >=0.7s: {len(sil)}, "
            f"totalling {sum(e - s for s, e in sil):.1f}s "
            "(use find_silences for the exact list with word context).")


def _burned_captions_line(index):
    """A warning line when the SOURCE footage already carries subtitle-style
    captions, detected by the index's vision pass (ShotCaption.subtitles).

    Why it exists: users drop pre-captioned videos, the agent (which never
    sees pixels) burns new captions on top, and the render shows caption
    soup. Two flagged shots AND a quarter of the described shots keeps a
    single misread sign from crying wolf; the transcript cross-check
    upgrades 'looks like' to 'matches the spoken words'. Old indexes have no
    subtitles flags -> no line, honestly silent rather than guessed."""
    shots = index.get("shots") or []
    capped = [s for s in shots if s.get("caption")]
    flagged = [s for s in capped if (s.get("caption") or {}).get("subtitles")]
    if len(flagged) < 2 or len(flagged) < 0.25 * len(capped):
        return None
    words = {w["w"].lower().strip(".,!?\"'") for w in
             (index.get("words") or []) if len(w.get("w") or "") > 3}
    matched = 0
    for s in flagged:
        ost = ((s.get("caption") or {}).get("on_screen_text") or "").lower()
        hits = sum(1 for t in ost.replace(",", " ").split()
                   if t.strip(".,!?\"'") in words)
        if hits >= 2:
            matched += 1
    conf = (" — their text MATCHES the spoken words, so they are subtitles, "
            "not signage" if matched >= 1 else "")
    return (f"WARNING — BURNED-IN CAPTIONS: {len(flagged)} of {len(capped)} "
            f"described shots already show caption text baked into the "
            f"footage{conf}. Adding captions would STACK new text on top of "
            "the old. You can REMOVE the old ones for real: "
            "erase_burned_text() measures the band and repaints those pixels, "
            "so a re-caption in any style lands on a clear frame. Tell the "
            "user what you found and do that first.")


def _speaker_line(index):
    """Who is talking, when the transcriber knows (round 69). Silent on an
    undiarized index rather than claiming one speaker — whisper does not
    diarize, and "one speaker" is a real editorial fact we must not invent."""
    n = index.get("speakers") or 0
    if n < 2:
        return None
    return (f"SPEAKERS: {n} people talk in this video, labelled S0..S{n - 1} "
            "on every transcript line. You can cut, keep or reorder by "
            "speaker — 'keep only the interviewer' is answerable from the "
            "transcript alone, no guessing from the picture.")


def _filler_line(index):
    n = sum(1 for w in (index.get("words") or []) if w.get("filler"))
    if not n:
        return None
    return (f"FILLER SOUNDS: {n} hesitation(s) ('um', 'uh') are timestamped in "
            "the transcript. remove_filler_words() cuts every one of them in "
            "a single call. They are never burned into captions.")


def _shot_boundaries_line(index):
    """Scene changes as one compact line — where transitions may land. The
    PICTURE itself is in the filmstrip; this is just the cut geometry."""
    shots = index.get("shots") or []
    if not shots:
        return "SHOT BOUNDARIES: none detected (one continuous take)."
    if len(shots) == 1:
        return (f"SHOT BOUNDARIES: one continuous shot "
                f"({shots[0]['start']:.1f}-{shots[0]['end']:.1f}s) — no "
                "scene changes for transitions to land on.")
    starts = [f"{s['start']:.1f}" for s in shots]
    if len(starts) > 60:
        head = ", ".join(starts[:50])
        return (f"SHOT BOUNDARIES ({len(shots)} shots — scene changes, "
                f"where transitions may land): {head}, ... "
                f"+{len(starts) - 50} more (get_shots for any range).")
    return (f"SHOT BOUNDARIES ({len(shots)} shots — scene changes, where "
            f"transitions may land): {', '.join(starts)}.")


def _index_summary(index):
    """The main footage's text senses: the transcript (complete when it
    fits), speakers, fillers, shot boundaries, silences, language. The
    PICTURE is not described here — the filmstrip tiles that follow the
    state ARE the visual index, read directly."""
    sentences = index.get("sentences", [])
    words = index.get("words", [])
    lines = []

    def sent_line(s, cap=None):
        text = s['text'] if cap is None else s['text'][:cap]
        spk = f" S{s['speaker']}" if s.get("speaker") is not None else ""
        return f"  [{s['id']}{spk} {s['t0']:.1f}-{s['t1']:.1f}] {text}"

    full_text = None
    if sentences:
        candidate = [
            f"TRANSCRIPT — COMPLETE ({len(sentences)} sentences / "
            f"{len(words)} words; do NOT call get_transcript for this "
            "video — use get_words only for word-exact cut points):"]
        candidate += [sent_line(s) for s in sentences]
        joined = "\n".join(candidate)
        if len(joined) <= config.FULL_INDEX_MAX_CHARS:
            full_text = joined
    if full_text is not None:
        lines.append(full_text)
    elif sentences:
        lines.append(
            f"TRANSCRIPT: {len(sentences)} sentences / {len(words)} words "
            "(long video — head/tail below; call get_transcript / "
            "search_transcript / get_words for the rest).")
        for s in sentences[:4]:
            lines.append(sent_line(s, cap=110))
        if len(sentences) > 6:
            lines.append(f"  ... {len(sentences) - 6} more "
                         "(use get_transcript) ...")
        for s in sentences[-2:]:
            lines.append(sent_line(s, cap=110))
    else:
        lines.append("TRANSCRIPT: none (no speech detected or no audio "
                     "track).")

    sl = _speaker_line(index)
    if sl:
        lines.append(sl)
    fl = _filler_line(index)
    if fl:
        lines.append(fl)
    lines.append(_shot_boundaries_line(index))
    motion = motion_judge.describe(
        index.get("motion"), (index.get("video") or {}).get("duration"))
    if motion:
        lines.append(motion + " Use it with the filmstrip and story brief; "
                     "motion intensity is evidence, not an instruction to "
                     "make every edit faster.")
    bc = _burned_captions_line(index)
    if bc:
        lines.append(bc)
    lines.append(_silence_line(index))
    if index.get("language"):
        lines.append(f"LANGUAGE OF THE SPEECH IN THE FOOTAGE: "
                     f"{index['language']} (whisper's guess about the AUDIO — "
                     "it defaults to 'en' on a silent clip and says nothing "
                     "about which language to write your reply in).")
    return "\n".join(lines)


def _pending_clips(conn, project_id):
    """Video clips still waiting on their perception pass — listed so the
    agent knows they exist before their filmstrip arrives."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s AND kind = 'video_clip'
                         AND COALESCE(meta->>'indexed', '') != 'true'
                         AND COALESCE(meta->>'staged', '') != 'true'
                       ORDER BY id ASC LIMIT 80""", (project_id,))
        return cur.fetchall()


def _image_assets(conn, project_id, limit=200):
    # Pull a broad bounded inventory, then let _image_visual_plan spend the
    # per-turn pixel budget fairly. Querying only IMAGES_TURN_MAX here made
    # every later image disappear from both the overview *and* the overflow
    # notice on subsequent turns: the caller could not know rows existed
    # beyond its SQL LIMIT. Two hundred matches list_assets' durable inventory
    # bound without injecting two hundred image payloads into the prompt.
    # The First cut director's own plates (black plate, vignette mask) are
    # the product's working layers, never the customer's images (#1838).
    with conn.cursor() as cur:
        cur.execute(f"""SELECT * FROM assets
                       WHERE project_id = %s AND kind = 'image_ref'
                         AND COALESCE(meta->>'staged', '') != 'true'
                         AND {read_tools.NOT_DESIGN_PLATE_SQL}
                       ORDER BY id ASC LIMIT %s""",
                    (project_id, max(1, int(limit or 1))))
        return cur.fetchall()


# ── Filmstrips: the agent's standing eyes on every video and still image
#    in the project ──

def _tile_local(sha, key):
    """Local cache path for one tile — tiles are immutable per sha, so a
    turn only downloads what no earlier turn on this box already has."""
    d = os.path.join(config.TMP_DIR, "tilecache", sha[:16])
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, os.path.basename(key))


def _strip_for(worker_db, sha, max_tiles):
    """[(key, local_path)] for one indexed video, evenly thinned to
    max_tiles. Missing/unfetchable tiles are skipped — a shorter strip, not
    a dead turn. Cache misses download CONCURRENTLY: the first turn on a
    project pulls the whole strip, and 36 sequential round trips would tax
    exactly the turn that should feel instant."""
    row = worker_db.run(dbx.get_index_by_sha, sha) if sha else None
    idx = (row or {}).get("json") or {}
    storyboard = idx.get("visual_storyboard") or {}
    keys = storyboard.get("sheet_keys") or idx.get("tile_keys") or []
    if not keys:
        return [], idx
    if len(keys) > max_tiles > 0:
        stride = len(keys) / float(max_tiles)
        keys = [keys[min(len(keys) - 1, int(i * stride))]
                for i in range(max_tiles)]
    plan = [(key, _tile_local(sha, key)) for key in keys]
    missing = [(key, local) for key, local in plan
               if not os.path.exists(local)]
    if missing:
        import concurrent.futures as _cf

        def _fetch(job):
            key, local = job
            try:
                storage.download_to(key, local)
                return None
            except Exception as e:
                return (key, str(e)[:120])

        with _cf.ThreadPoolExecutor(
                max_workers=min(8, len(missing))) as pool:
            for err in pool.map(_fetch, missing):
                if err:
                    print(f"[filmstrip] tile fetch failed ({err[0]}): "
                          f"{err[1]}", flush=True)
    return [(key, local) for key, local in plan
            if os.path.exists(local)], idx


def _image_attach_local(asset):
    """Local downscaled JPEG for one still image asset, built once per box.

    Uploaded stills are phone-sized (a 12MP photo is ~4000px and megabytes
    of JPEG); attaching originals would put that into every call of every
    turn. One bounded copy — EXIF-rotated (phone portraits otherwise attach
    sideways), alpha flattened dark like the tile canvas (a white-text card
    stays readable), IMAGE_ATTACH_MAX_PX on the long side — costs about one
    tile of context. Cached by asset id: asset rows are append-only and a
    row's storage key never changes. Returns None when the image cannot be
    attached (oversized, undecodable) — the caller skips it, never dies."""
    if (asset.get("bytes") or 0) > 12 * 1024 * 1024:
        return None
    d = os.path.join(config.TMP_DIR, "tilecache", f"img{asset['id']}")
    os.makedirs(d, exist_ok=True)
    local = os.path.join(d, f"attach_{config.IMAGE_ATTACH_MAX_PX}.jpg")
    if os.path.exists(local):
        return local
    from PIL import Image, ImageOps
    ext = os.path.splitext(asset["storage_key"])[1] or ".img"
    src = os.path.join(d, f"orig-{uuid.uuid4().hex[:8]}{ext}")
    storage.download_to(asset["storage_key"], src)
    try:
        img = Image.open(src)
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "PA") or \
                (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (16, 16, 16))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            img = flat
        else:
            img = img.convert("RGB")
        m = max(64, config.IMAGE_ATTACH_MAX_PX)
        img.thumbnail((m, m))
        tmp = f"{local}.tmp-{uuid.uuid4().hex[:6]}"
        img.save(tmp, "JPEG", quality=82)
        os.replace(tmp, local)
    finally:
        try:
            os.remove(src)
        except OSError:
            pass
    return local


def _spread_rows(rows, count):
    """Deterministically sample ``count`` rows across an ordered library."""
    rows = list(rows or [])
    count = max(0, min(int(count or 0), len(rows)))
    if count >= len(rows):
        return rows
    if count <= 0:
        return []
    if count == 1:
        return [rows[-1]]
    picks = []
    seen = set()
    for i in range(count):
        idx = round(i * (len(rows) - 1) / (count - 1))
        if idx not in seen:
            picks.append(rows[idx])
            seen.add(idx)
    return picks


def _clip_visual_plan(clips, tile_budget, per_clip, priority_ids=None,
                      used_keys=None):
    """[(clip, tile_count)] with fair coverage before visual depth.

    The old sequential allocator gave ten tiles each to the first clips and
    none to the rest.  This gives every selected clip one tile first, then
    distributes depth evenly.  Current-message attachments lead, unused
    library media comes next, and a very large remainder is sampled across
    upload order instead of silently truncating its tail.
    """
    clips = list(clips or [])
    budget = max(0, int(tile_budget or 0))
    ceiling = max(1, int(per_clip or 1))
    if not clips or budget <= 0:
        return [], len(clips)
    priority_ids = {int(x) for x in (priority_ids or [])
                    if str(x).isdigit()}
    used_keys = set(used_keys or [])
    priority = [row for row in clips if row.get("id") in priority_ids]
    rest = [row for row in clips if row.get("id") not in priority_ids]
    unused = [row for row in rest if row.get("storage_key") not in used_keys]
    used = [row for row in rest if row.get("storage_key") in used_keys]
    ordered = priority + unused + used
    slots = min(len(ordered), budget)
    selected = priority[:slots]
    remaining = [row for row in ordered if row not in selected]
    selected += _spread_rows(remaining, slots - len(selected))
    allocations = [1] * len(selected)
    left = budget - len(selected)
    i = 0
    while left > 0 and any(n < ceiling for n in allocations):
        if allocations[i] < ceiling:
            allocations[i] += 1
            left -= 1
        i = (i + 1) % len(allocations)
    return list(zip(selected, allocations)), len(clips) - len(selected)


def _image_visual_plan(images, image_budget, priority_ids=None,
                       used_keys=None):
    """Fair still-image coverage before truncating an extreme library."""
    images = list(images or [])
    budget = max(0, int(image_budget or 0))
    if not images or budget <= 0:
        return [], len(images)
    priority_ids = {int(x) for x in (priority_ids or [])
                    if str(x).isdigit()}
    used_keys = set(used_keys or [])
    priority = [row for row in images if row.get("id") in priority_ids]
    rest = [row for row in images if row.get("id") not in priority_ids]
    unused = [row for row in rest if row.get("storage_key") not in used_keys]
    used = [row for row in rest if row.get("storage_key") in used_keys]
    ordered = priority + unused + used
    slots = min(len(ordered), budget)
    selected = priority[:slots]
    remaining = [row for row in ordered if row not in selected]
    selected += _spread_rows(remaining, slots - len(selected))
    return selected, len(images) - len(selected)


def filmstrip_parts(ctx, worker_db, priority_asset_ids=None):
    """The per-turn senses message content: a labeled visual overview of
    the main footage, uploaded clips and stills, rebuilt every turn.

    Normal projects fit in full.  Very large libraries use explicit balanced
    budgets; current-message attachments are prioritized and omitted files
    remain named in project state for exact ``look_at_asset`` retrieval.

    Returns a content list ([{type: text}, {type: image_url}, ...]) or None
    when there is nothing visual to attach."""
    strips = []      # (label, [(key, local)])
    total = 0
    priority_asset_ids = list(priority_asset_ids or [])
    if ctx.has_main_video:
        original = worker_db.run(dbx.latest_asset, ctx.project_id, "original")
        sha = original and original.get("sha256")
        if sha:
            tiles, idx = _strip_for(
                worker_db, sha, config.VISUAL_REQUEST_SHEETS_PER_PAGE)
            if tiles:
                v = idx.get("video") or {}
                step = idx.get("tile_step_s")
                storyboard = idx.get("visual_storyboard") or {}
                if storyboard:
                    selected_keys = {key for key, _local in tiles}
                    for sheet in storyboard.get("sheets") or []:
                        if sheet.get("key") in selected_keys:
                            ctx._visual_pages_opened.add(
                                int(sheet.get("page") or 0))
                    sampling = (
                        f"{storyboard.get('distinct_clusters', 0)} distinct "
                        "visual clusters selected at shot/motion/layout/"
                        "transcript boundaries; near-duplicates collapsed")
                else:
                    sampling = f"frames every {step or '?'}s"
                strips.append((
                    f"MAIN FOOTAGE — {v.get('duration', 0):.1f}s, {sampling}, "
                    "timestamps and evidence IDs under each frame "
                    "(SOURCE seconds)", tiles))
                total += len(tiles)

    # Every indexed clip in the project, newest last — same senses, same
    # freshness. A clip that just finished indexing appears here on the very
    # next turn with no one having to remember it exists.
    try:
        clips = list(worker_db.run(
            dbx.indexed_clips, ctx.project_id, 80) or [])
    except Exception:
        clips = []
    # An attachment can sit beyond indexed_clips' broad library query on an
    # extreme project. Fetch those few explicit ids and prepend them if ready.
    for aid in priority_asset_ids:
        try:
            attached = worker_db.run(dbx.get_asset, aid)
        except Exception:
            attached = None
        if attached and attached.get("kind") == "video_clip" and \
                attached.get("sha256") and \
                (attached.get("meta") or {}).get("indexed") and \
                not any(row.get("id") == attached.get("id") for row in clips):
            clips.insert(0, attached)
    try:
        used_keys = agent_tools.edl_used_asset_keys(ctx.latest_edl()["json"])
    except Exception:
        used_keys = set()
    clip_plan, clips_omitted = _clip_visual_plan(
        clips, max(0, config.TILES_TURN_MAX - total),
        config.TILES_CLIP_MAX, priority_asset_ids, used_keys)
    for c, budget in clip_plan:
        sha = c.get("sha256")
        if not sha:
            continue
        tiles, idx = _strip_for(worker_db, sha, budget)
        if not tiles:
            continue
        name = (c.get("meta") or {}).get("filename") or \
            os.path.basename(c["storage_key"])
        dur = c.get("duration_s") or (idx.get("video") or {}).get("duration")
        asset_role = ((c.get("meta") or {}).get("role") or "")
        role_note = ("STYLE REFERENCE ONLY — study its grammar; never insert "
                     "its picture" if asset_role in
                     ("edit_reference", "shorts_reference") else
                     "source footage available to place")
        strips.append((
            f"UPLOADED CLIP \"{name}\" — {float(dur or 0):.1f}s, "
            f"{role_note}, storage_key {c['storage_key']} "
            "(timestamps are CLIP seconds)",
            tiles))
        total += len(tiles)

    # Every still image the project holds — uploads and generated cards —
    # one downscaled frame each, same freshness as the strips. As text-only
    # inventory lines the agent either spent a tool call per photo to learn
    # what it showed (round 95, project 380: 8 photos, 8 look_at_asset
    # calls) or placed it blind; and a CANVAS program built purely from
    # stills started with no eyes at all. A failed image is skipped, never
    # a dead turn.
    try:
        images = list(worker_db.run(
            lambda conn: _image_assets(conn, ctx.project_id)) or [])
    except Exception:
        images = []
    priority_images = []
    for aid in priority_asset_ids:
        try:
            attached = worker_db.run(dbx.get_asset, aid)
        except Exception:
            attached = None
        if attached and attached.get("kind") == "image_ref" \
                and not read_tools.product_design_plate(attached):
            priority_images.append(attached)
    deduped = []
    for row in priority_images + images:
        if not any(old.get("id") == row.get("id") for old in deduped):
            deduped.append(row)
    images, images_omitted = _image_visual_plan(
        deduped, config.IMAGES_TURN_MAX, priority_asset_ids, used_keys)
    if images:
        import concurrent.futures as _cf

        def _prep(a):
            try:
                return a["id"], _image_attach_local(a)
            except Exception as e:
                print(f"[filmstrip] image attach skipped "
                      f"({a['storage_key']}): {str(e)[:120]}", flush=True)
                return a["id"], None

        with _cf.ThreadPoolExecutor(
                max_workers=min(8, len(images))) as pool:
            ready = dict(pool.map(_prep, images))
        for a in images:
            local = ready.get(a["id"])
            if not local:
                continue
            name = (a.get("meta") or {}).get("filename") or \
                os.path.basename(a["storage_key"])
            origin = ("GENERATED IMAGE"
                      if a["storage_key"].startswith("generated/")
                      else "UPLOADED IMAGE")
            strips.append((
                f'{origin} "{name}" — storage_key {a["storage_key"]}',
                [(a["storage_key"], local)]))

    if not strips:
        return None
    omitted_note = ""
    if clips_omitted or images_omitted:
        omitted_note = (
            f" The first provider-sized orientation page deduplicated "
            f"{clips_omitted} clip(s) and {images_omitted} image(s) are "
            "represented by the complete inventory/storyboard instead of "
            "duplicate pixels. Open every distinct asset relevant to the "
            "treatment with look_at_asset; this is transport paging, not an "
            "image allowance.")
    content = [{"type": "text", "text":
                "FILMSTRIPS & STILLS — a current, labeled visual overview "
                "of this project's footage and images. Current-message "
                "attachments are prioritized; normal libraries fit in full. "
                "Each video "
                "tile is a 2x2 grid of frames with the timestamp printed "
                "under each frame; each still image appears once, labeled "
                "with its storage_key. Read the footage directly: what is "
                "on screen, who is in frame, burned-in text or captions, "
                "UI content, framing, where the action is. For a closer or "
                "exact look at any moment, call look_at (main footage / "
                "program) or look_at_asset (a clip or image) — look as "
                "often as you need. Storyboard contact sheets are transport-"
                "paged; open_visual_page retrieves any/all remaining pages "
                "without a logical image quota." + omitted_note
                }]
    for label, tiles in strips:
        content.append({"type": "text", "text": f"[{label}]"})
        for _key, local in tiles:
            try:
                content.append(llm.image_part(local))
            except Exception as e:
                print(f"[filmstrip] attach failed: {e}", flush=True)
    if len(content) == 1:
        return None
    return content


IMAGE_CAPTION_PROMPT = (
    "Describe this reference image concretely: subject, layout, colors, any "
    "visible text. The user attached it to a video-editing request, so "
    "capture what an editor would need to know about it.")


def _attachment_context(worker_db, ctx, user_message):
    """Chat attachments on this message -> honest context lines. New images
    are captioned once via the vision model (cached on the asset)."""
    ids = (user_message.get("meta") or {}).get("attachments") or []
    if not isinstance(ids, list):
        return ""
    notes = []
    for aid in ids[:4]:
        if isinstance(aid, dict):
            aid = aid.get("id")
        asset = worker_db.run(dbx.get_asset, aid)
        if not asset or asset["project_id"] != ctx.project_id:
            continue
        m = asset.get("meta") or {}
        name = m.get("filename") or os.path.basename(asset["storage_key"])
        if asset["kind"] == "music":
            # Database kind `music` is the upload container for every audio
            # file: songs, voice notes/VO and one-shot sounds. Never infer its
            # editorial role from that storage kind. (`audio` is different:
            # the pipeline's private transcription WAV and is skipped.)
            dur = (f" ({asset['duration_s']:.0f}s)"
                   if asset.get("duration_s") else "")
            notes.append(
                f'[User attached an audio file "{name}"{dur} — storage_key: '
                f'{asset["storage_key"]}. Decide FROM THEIR WORDS and its '
                "measured/transcribed evidence whether it is music, "
                "voiceover/dialogue, or a sound effect; do not assume "
                "'music' merely because that is the database asset kind.]")
        elif asset["kind"] == "video_clip":
            dur = (f" ({asset['duration_s']:.0f}s)"
                   if asset.get("duration_s") else "")
            # The old note said only "it can be spliced with insert_media" —
            # so when a user sent a screen recording of an edit she liked and
            # said "make the beginning like here", the agent spliced HER
            # REFERENCE into the teaser as its opening 24 seconds, and she
            # spent her next two messages teaching the product what a
            # reference is (Aug 3 2026, projects 342/343). The note must
            # present both readings, because the attachment alone cannot say
            # which it is — only their words can.
            notes.append(
                f'[User attached a video clip "{name}"{dur} — storage_key: '
                f'{asset["storage_key"]}. Decide FROM THEIR WORDS what it is '
                "for. If they want it IN the video (\"add this clip\", "
                "\"insert this\", \"put this at the end\"), splice it with "
                "insert_media. If it is a REFERENCE — \"like this\", \"make "
                "it look like this\", \"recreate this\", \"here's an "
                "example\" — do NOT insert it: study it with look_at_asset "
                "(sample enough frames to read its pacing, shot order and "
                "transitions), then rebuild that STYLE from the MAIN "
                "footage. If their words could mean either, ask_user before "
                "splicing.]")
        elif asset["kind"] == "image_ref":
            if ctx.direct_sight and llm.agent_sees(ctx.agent_model):
                # The pixels themselves ride in the FILMSTRIPS & STILLS
                # block this turn (round 95) — no vision round trip, and
                # never a false "you cannot see it".
                notes.append(
                    f'[User uploaded image "{name}" — its pixels '
                    "are attached in the FILMSTRIPS & STILLS block, labeled "
                    f'with storage_key {asset["storage_key"]}. The database kind image_ref is a still image, not an editorial instruction: it can replace the picture with add_overlay(fit=cover) for a chosen duration while preserving the original audio, or serve as a style reference, according to the request.]')
                continue
            cap = m.get("caption")
            if not cap and llm.vision_available() and \
                    (asset.get("bytes") or 0) <= 12 * 1024 * 1024:
                local = os.path.join(
                    ctx.workdir, f"attach_{asset['id']}"
                    + os.path.splitext(asset["storage_key"])[1])
                try:
                    storage.download_to(asset["storage_key"], local)
                    cap = llm.ask_vision(IMAGE_CAPTION_PROMPT, [local],
                                         max_tokens=300,
                                         purpose="vision_caption",
                                         image_names=[asset["storage_key"]])
                    if cap:
                        worker_db.run(dbx.update_asset_meta, asset["id"],
                                      {"caption": cap})
                except Exception:
                    cap = None
            if cap:
                notes.append(f'[User uploaded image "{name}" — '
                             f'what it shows: {cap}]')
            else:
                notes.append(
                    f'[User uploaded image "{name}" — no vision '
                    "model is available, so you CANNOT see it. Say so "
                    "honestly and ask the user to describe what matters.]")
    return ("\n\n" + "\n".join(notes)) if notes else ""


def _provenance_lines(ctx, worker_db):
    """Where each part of the edit came from (edit_provenance), for the editor to describe the film
    truthfully. "" when the lineage cannot be read; never raises."""
    try:
        import edit_provenance
        rows, jobs = worker_db.run(dbx.edl_lineage, ctx.project_id)
        return edit_provenance.from_lineage(
            rows, jobs, index=getattr(ctx, "index", None) or {},
            source_s=getattr(ctx, "duration", None),
            turn_versions=list(getattr(ctx, "versions_written", None) or ()))
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - information only
        print(f"[provenance] lineage unavailable: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return ""


def state_block(ctx, worker_db, denied_tools=(), include_blueprint=True):
    """The CURRENT PROJECT STATE message: the footage, its transcript/shots,
    the current EDL and what is available to place.

    Extracted from _build_messages so the MCP surface (worker/mcp_exec) can
    hand an OUTSIDE model the same project facts the in-house agent gets.
    `denied_tools` changes only routing advice for tools intentionally absent
    from a surface; it never changes the underlying project state.
    """
    index = ctx.index
    if ctx.has_main_video:
        v = index["video"]
        video_line = (f"Video: {v['duration']}s ({v['duration']/60:.1f} min), "
                      f"{v['width']}x{v['height']} @ {v['fps']}fps, "
                      f"audio={'yes' if v['has_audio'] else 'no'}.")
        index_summary = _index_summary(index)
        # What the frame is made of (a call window, its chrome, the host's
        # self-view), measured once on the source and shared by its shorts.
        layout = agent_tools._layout_report(ctx, calls_only=True)
        if layout:
            index_summary += "\n" + layout
        # Let joined evidence avoid duplicating a transcript that this exact
        # caller just received.  MCP contexts start false as well; state_block
        # flips them only when its project-state response contains COMPLETE.
        ctx.full_transcript_in_context = \
            "TRANSCRIPT — COMPLETE" in index_summary
    else:
        # A canvas program: no main video, so there is no transcript, no shot
        # list and no source clock. Everything below still applies — the EDL,
        # the assets, the music — which is why this is a branch and not an
        # early return. (It is also why _index_summary is not called with an
        # empty index: every one of its readers starts at index["video"].)
        video_line = ("No main video. This is a CANVAS program built from "
                      "uploaded/generated images, clips and audio — place "
                      "them with insert_media / add_overlay / add_text.")
        index_summary = ("TRANSCRIPT / SHOTS / SILENCES: none — there is no "
                         "indexed main video to read them from.")
    edl = ctx.latest_edl()
    if ctx.has_main_video:
        # Wave 1 (1F): what analysis is measured and the person-matte
        # coverage of the current cut (agent_tools.project_state).
        try:
            analysis = agent_tools.project_state_line(ctx, edl["json"])
        except Exception:  # noqa: BLE001 — state is best effort
            analysis = ""
        if analysis:
            index_summary += "\n" + analysis
    described = describe_edl(edl["json"], ctx.duration,
                             agent_tools._source_shape(ctx))
    edl_line = f"v{edl['version']} — {described}"
    try:
        program_lines = timeline.describe_program(
            edl["json"], agent_tools.program_name_of(ctx))
    except Exception:
        program_lines = ""
    keep = edl["json"].get("keep") or []
    keep_line = _keep_line(keep)
    caps = edl["json"].get("captions")
    captions_line = json.dumps(caps) if caps else "none"
    history = worker_db.run(dbx.edl_history, ctx.project_id)
    history_lines = [f"v{h['version']} ({h['created_by']})" for h in history]
    provenance = _provenance_lines(ctx, worker_db)
    music = worker_db.run(agent_tools._music_assets, ctx.project_id)
    music_lines = []
    for m in music:
        label = (f"{m['storage_key']} — "
                 f"{(m.get('meta') or {}).get('filename', '?')}")
        evidence = []
        idx = None
        if m.get("sha256"):
            try:
                idx_row = worker_db.run(dbx.get_index_by_sha, m["sha256"])
                idx = (idx_row or {}).get("json") or None
            except Exception:
                idx = None
        if idx:
            words = [w for w in (idx.get("words") or [])
                     if str(w.get("w") or "").strip()]
            if len(words) >= 3:
                excerpt = " ".join(str(w.get("w") or "").strip()
                                   for w in words[:18])
                evidence.append(
                    f"speech/vocals detected ({len(words)} words, "
                    f"{idx.get('language') or 'language unknown'}): "
                    f"\"{excerpt}{' …' if len(words) > 18 else ''}\"")
            else:
                evidence.append("no reliable speech/vocals transcript")
            sensed = idx.get("perception") or {}
            if sensed.get("bpm") and float(sensed.get("bpm_conf") or 0) >= .3:
                evidence.append(
                    f"measured {float(sensed['bpm']):.0f} BPM "
                    f"(confidence {float(sensed.get('bpm_conf') or 0):.2f})")
        if evidence:
            label += " — " + "; ".join(evidence)
        music_lines.append(label)

    # MEDIA INVENTORY — every video/image the project holds, its state, and
    # whether it is placed in the program. Rebuilt each turn: a clip that
    # finished indexing seconds ago shows up here (and its filmstrip below)
    # with nobody having to remember it.
    media_lines = []
    try:
        used_keys = agent_tools.edl_used_asset_keys(edl["json"])
        clips = worker_db.run(
            lambda conn: dbx.indexed_clips(conn, ctx.project_id, 80))
        all_clips = {c["id"]: c for c in clips}
        # Also list clips still indexing, so the agent never denies having
        # a file the user just added.
        pending = worker_db.run(
            lambda conn: _pending_clips(conn, ctx.project_id))
        unused_n = 0
        for c in list(all_clips.values()) + pending:
            cmeta = c.get("meta") or {}
            name = cmeta.get("filename") or \
                os.path.basename(c["storage_key"])
            dur = c.get("duration_s")
            state = ("indexed" if cmeta.get("indexed")
                     else "still analyzing — filmstrip/transcript arrive "
                          "shortly")
            if c["storage_key"] in used_keys:
                where = "in the current edit"
            else:
                where = ("AVAILABLE — not in the current edit "
                         "(insert_media / add_overlay)")
                unused_n += 1
            role = ("STYLE REFERENCE ONLY — an example to inspect, never "
                    "source footage to insert or edit"
                    if cmeta.get("role") in
                    ("shorts_reference", "edit_reference") else
                    "source clip")
            media_lines.append(
                f'  clip "{name}" ({float(dur or 0):.1f}s) — {role}; {state}, '
                f'{where}, storage_key {c["storage_key"]}')
            if cmeta.get("role") == "edit_reference" and c.get("sha256"):
                try:
                    ref_index = worker_db.run(
                        dbx.get_index_by_sha, c["sha256"])
                    measured = reference_profile.describe(
                        reference_profile.from_index(
                            (ref_index or {}).get("json") or {}))
                    if measured:
                        media_lines.append("    " + measured.replace(
                            "\n", "\n    "))
                except Exception as exc:
                    print(f"[reference] profile skipped: {exc}", flush=True)
        images = worker_db.run(
            lambda conn: _image_assets(conn, ctx.project_id))
        # Actual still-image options remain available even when the editor
        # recognizes an unsupported animation request without calling a tool.
        ctx.available_still_assets = [
            {'asset_key': a['storage_key'], 'filename': (a.get('meta') or {}).get('filename')}
            for a in reversed(images) if a.get('storage_key') and
            (a.get('meta') or {}).get('role') != 'edit_reference']
        # State is text, but an unbounded filename dump still taxes every
        # model dispatch. Name a broad, fair slice and state the overflow;
        # list_assets returns the durable 200-row inventory on demand.
        inventory_images, inventory_omitted = _image_visual_plan(
            images, max(40, config.IMAGES_TURN_MAX), used_keys=used_keys)
        for a in inventory_images:
            ameta = a.get("meta") or {}
            name = ameta.get("filename") or \
                os.path.basename(a["storage_key"])
            if a["storage_key"] in used_keys:
                where = "in the current edit"
            else:
                where = ("AVAILABLE — not in the current edit "
                         "(insert_media / add_overlay)")
                unused_n += 1
            role = ("STYLE REFERENCE ONLY; "
                    if ameta.get("role") == "edit_reference" else "")
            media_lines.append(f'  image "{name}" — {role}{where}, storage_key '
                               f'{a["storage_key"]}')
        if inventory_omitted:
            suffix = "+" if len(images) >= 200 else ""
            media_lines.append(
                f"  {inventory_omitted}{suffix} additional image(s) are "
                "outside this text inventory slice — use "
                "list_assets(kind='image') for their storage keys, then "
                "look_at_asset for exact pixels.")
        for m in music:
            key = m.get("storage_key")
            fname = (m.get("meta") or {}).get("filename") or \
                os.path.basename(key or "?")
            if key in used_keys:
                where = "in the current edit"
            else:
                where = "AVAILABLE — not in the current edit (add_music)"
                unused_n += 1
            media_lines.append(
                f'  audio "{fname}" — role may be music, voiceover or SFX; '
                f'{where}, storage_key {key}')
        if unused_n:
            media_lines.insert(
                0, f"  {unused_n} file(s) are in the library and NOT on "
                   "the timeline. Place them; do not ask for a re-upload.")
        staged = worker_db.run(dbx.staged_assets, ctx.project_id)
        if staged:
            names = "; ".join(
                f'"{(s.get("meta") or {}).get("filename") or os.path.basename(s["storage_key"])}" '
                f'(storage_key {s["storage_key"]})' for s in staged[:8])
            media_lines.append(
                f"  STAGING TRAY (not on the timeline yet — the user has "
                f"not pressed Submit): {names}. You CAN look_at_asset these "
                "to see and discuss them (a user who says 'did you see my "
                "photo?' deserves an answer about the photo, 2026-08-09); "
                "you cannot PLACE them — for placement, tell the user to "
                "press Submit on the tray.")
    except Exception as e:
        print(f"[state] media inventory failed: {e}", flush=True)

    block = project_state_block(video_line, index_summary, edl_line,
                                history_lines[:3], music_lines,
                                keep_line=keep_line,
                                captions_line=captions_line,
                                program_lines=program_lines,
                                media_lines=media_lines,
                                follow_up=int(edl["version"]) > 1,
                                provenance=provenance)
    # A SHORTS project's chat is the board's chat. Without this section the
    # parent agent literally does not know its children exist — on
    # 2026-08-09 "add the interstellar music to all of them" got the track
    # laid under the 85-minute original and the reply "the project doesn't
    # contain shorts". The board and the routing rule now ride every turn.
    try:
        board = agent_tools._shorts_children(ctx)
    except Exception:
        board = []
    denied_tools = frozenset(denied_tools or ())
    if board:
        lines = ["", "THE SHORTS BOARD — this project's finished vertical "
                     "shorts, each one its OWN project with its own "
                     "timeline and chat:"]
        for i, c in enumerate(board, 1):
            dur = ""
            try:
                dur = f", {float(c['end']) - float(c['start']):.0f}s"
            except (KeyError, TypeError, ValueError):
                pass
            lines.append(f"  {i}. “{c.get('title') or f'Short {i}'}”{dur}")
        if "edit_shorts" in denied_tools:
            lines.append(
                "When the user asks for a change to THE SHORTS — 'all of "
                "them', 'the shorts', 'short 3', 'add music to them' — NEVER "
                "edit this parent timeline (the original long video) and do "
                "not delegate to Valmera's agent. Use shorts_status and "
                "open_short, then make every requested change yourself with "
                "the normal editor tools on each child project.")
        else:
            lines.append(
                "When the user asks for a change to THE SHORTS — 'all of "
                "them', 'the shorts', 'short 3', 'add music to them' — the "
                "cards each require the user's Edit action to start their "
                "own editor. This internal agent cannot switch child "
                "projects or delegate their editing. Explain that boundary "
                "immediately, preserving the saved work. Do not reset or "
                "edit the long parent timeline to substitute for the shorts. "
                "Only edit the original when the user asks for that video.")
        block += "\n" + "\n".join(lines)
    elif (ctx.project.get("kind") == "shorts"
          and not ctx.project.get("parent_project_id")
          and ctx.has_main_video):
        # Selecting Shorts now establishes an intake project; indexing does
        # not invent a brief and launch the planner. This state instruction is
        # what turns the user's first real direction into the one intentional
        # make_shorts call, including prompts held while indexing.
        block += (
            "\n\nTHIS IS A SHORTS INTAKE PROJECT. The source is indexed, but "
            "no Shorts run has started because the user must choose the "
            "creative direction first. When the user describes the shorts "
            "they want, call make_shorts exactly once: use their requested "
            "count when stated and preserve their full direction (moments, "
            "topics, length, captions, pacing, tone, and audience) in "
            "style_note. Infer a sensible count only if they ask you to "
            "choose. If they are only asking a question or have not yet "
            "given a creative brief, answer or ask for the missing direction "
            "without starting a run. Do not edit the original long timeline "
            "unless they explicitly ask for that instead.")
    elif ctx.project.get("parent_project_id"):
        # The mirror image of the board block: a GENERATED SHORT must know
        # who its parent is, or an agent sitting on one clip has no idea the
        # other seven exist. On 2026-08-10 an MCP model on child 423 was
        # asked to restyle "all of them", got edit_shorts rejected, and told
        # the user projects could only be switched in the app — because
        # nothing in its state said "you are one clip of board 406".
        try:
            parent = worker_db.run(dbx.get_project,
                                   ctx.project["parent_project_id"])
            if parent:
                sibs = (((parent.get("meta") or {}).get("shorts") or {})
                        .get("clips")) or []
                live = [c for c in sibs if c.get("child_project_id")]
                mine = next((i for i, c in enumerate(live, 1)
                             if c.get("child_project_id")
                             == ctx.project_id), None)
                card = f"card {mine} of {len(live)}" if mine else \
                    f"one of {len(live)} clips"
                route = (
                    "Use shorts_status and open_short to visit every selected "
                    "sibling, then make the changes yourself with the normal "
                    "editor tools; do not delegate to Valmera's agent."
                    if "edit_shorts" in denied_tools else
                    "Edit this clip with the normal tools. The sibling "
                    "cards need their own Edit actions; this internal "
                    "agent cannot switch projects or start those editors. "
                    "Disclose that boundary immediately and do not repeatedly "
                    "reset this clip to substitute for the other outputs.")
                block += (
                    f"\n\nTHIS PROJECT IS A GENERATED SHORT — {card} on "
                    f"the Shorts board of parent project {parent['id']} "
                    f"(“{parent.get('title') or ''}”). Edit THIS clip here "
                    "with the normal tools. When the user asks for a change "
                    "to ALL the shorts ('all of them', 'every short', 'the "
                    f"shorts'), {route}")
                treatment = (ctx.project.get("meta") or {}).get("clip") or {}
                story = treatment.get("story") or {}
                if isinstance(story, dict) and any(story.values()):
                    block += (
                        "\n\nSOURCE STORY CONTRACT — preserve this complete "
                        "micro-story while refining the cut:\n"
                        f"  SETUP: {story.get('setup') or '?'}\n"
                        f"  DEVELOPMENT: {story.get('development') or '?'}\n"
                        f"  PAYOFF: {story.get('payoff') or '?'}")
                if treatment.get("visual_direction"):
                    block += ("\nVISUAL DIRECTION — "
                              + str(treatment["visual_direction"])[:700])
                broll = treatment.get("broll") or []
                if broll:
                    rows = [
                        f"  source {moment.get('at')}s — "
                        f"{moment.get('query')} — PURPOSE: "
                        f"{moment.get('purpose')}"
                        for moment in broll[:6]
                    ]
                    block += (
                        "\nPLANNED B-ROLL — research actual candidates, judge "
                        "them visually, then place only shots that fulfill "
                        "the named story purpose; never generic wallpaper. "
                        "These are ORIGINAL source seconds: translate through "
                        "the current keep mapping before placing on the output "
                        "clock (on the untouched one-span seed, subtract the "
                        "clip's source start):\n"
                        + "\n".join(rows))
        except Exception as e:
            print(f"[state] parent-board note failed: {e}", flush=True)
    # Round 82e: the HOUSE STYLE — what this footage most wants to become
    # when the user gives no brief, measured from the exemplar corpus
    # (worker/grammars/). Context, not command: the block itself says the
    # user's words always win. Never allowed to break a turn.
    # Measured ONCE from the EDL this block already holds: the house style
    # and the editorial-family cast below both read the kept program.
    program_edl = edl["json"] if isinstance(edl.get("json"), dict) else None
    try:
        inferred_family, program = agent_tools.program_cast_inputs(
            ctx, program_edl)
    except Exception as e:
        print(f"[grammar] program shape failed: {e}", flush=True)
        inferred_family, program = None, {}
    if ctx.has_main_video:
        try:
            # Classified from the KEPT program: a Shorts child must get the
            # podcast-reel house style, not its parent's long-form one.
            style = grammar.plan_block(
                ctx.index, program_edl,
                shorts_child=bool(program.get("shorts_child")), shape=program)
            if style:
                block += "\n\n" + style
        except Exception as e:
            print(f"[grammar] plan_block failed: {e}", flush=True)
    blueprint = director.prompt_block(getattr(ctx, "edit_plan", None))
    if blueprint and include_blueprint:
        block += "\n\n" + blueprint
    import fulfillment
    requested_count = fulfillment.requested_video_count(
        getattr(ctx, 'verification_request', None) or getattr(ctx, 'user_message', ''))
    if requested_count > 1:
        block += (f"\n\nDELIVERY REQUIREMENT: the user requested {requested_count} "
                  "separate videos. One assembled timeline is only one video. "
                  "Confirm the tool can create the required separate projects "
                  "before rebuilding the timeline. Do not repeatedly reset "
                  "saved work or call a disabled batch tool. A partial edit "
                  "must be reported as partial with its missing deliverables.")
    # Reference grammars suggest a skin; this contract states what must be
    # true for the chosen format to work. It is deliberately invariant-level
    # (no fixed cut/B-roll/effect density), so a novel style remains possible
    # while a vague "make it nice" still receives a real quality target.
    family = None
    try:
        inferred = inferred_family if ctx.has_main_video else None
        cast = director.editorial_family_cast(
            getattr(ctx, "edit_plan", None), inferred, ctx.has_main_video,
            request_text=getattr(ctx, "user_message", None),
            program=program)
        family = cast["family"]
        if int(edl["version"]) <= 1:
            block += "\n\n" + editorial_contracts.casting_block(cast)
        elif family:
            block += f"\n\nFORMAT CAST — {family}."
    except Exception as e:
        print(f"[editorial-contract] state block failed: {e}", flush=True)
    # Repeated accepted outcomes can teach a per-account taste prior without
    # leaking another user's choices or copying old content. It is deliberately
    # weak/correlational and the current brief remains authoritative.
    try:
        user_id = ((getattr(ctx, "job", None) or {}).get("user_id")
                   or (getattr(ctx, "project", None) or {}).get("user_id"))
        if family and user_id:
            cache = getattr(ctx, "_preference_memory_blocks", None)
            if cache is None:
                cache = {}
                setattr(ctx, "_preference_memory_blocks", cache)
            if family not in cache:
                rows = worker_db.run(
                    dbx.editorial_preference_rows, user_id, family)
                cache[family] = preference_memory.prompt_block(rows, family)
            if cache[family]:
                block += "\n\n" + cache[family]
    except Exception as e:
        print(f"[preference-memory] skipped: {e}", flush=True)
    return block


def capabilities_block():
    """The CAPABILITIES message — generated from the tool registry, so it can
    never advertise a tool this deployment turned off.

    Exact names are grouped into a stable directory. Active tools carry full
    schemas; any other listed capability can be loaded explicitly and remains
    present for the logical turn. MCP still receives the full schema catalog."""
    return ("CAPABILITIES — complete deployed directory, grouped by editorial "
            "department. The current provider page has full schemas for its "
            "active subset; use load_tools(names=[...]) or "
            "load_tools(domains=[...]) to add any listed capability. Loaded "
            "schemas persist for this user request and there is no numeric "
            "tool allowance.\n"
            + "UPLOAD THAT IS ALREADY A SLIDESHOW OR MONTAGE (its changes of "
            "picture baked into one file): load_tools(domains=['motion']), "
            "then one call per ask, every picture solved for you, length "
            "and sound untouched. set_junction(style='dissolve'|'slide'|"
            "'fade_black', duration, start, end) for transitions; "
            "add_filmstrip(start, end) for pictures running past; "
            "set_photo_fill() for a blurred copy instead of bars. Never "
            "loop over cuts.\n"
            + agent_tools.capability_directory()
            + ". Nothing else exists. If the user asks for anything not "
            "listed (motion-TRACKED stickers pinned to moving objects, "
            "custom font files, ...), say so plainly and "
            "offer the closest listed alternative — NEVER describe a "
            "change these tools cannot make, and NEVER claim something is "
            "impossible when a tool above covers it.")


# ── Reply language (round 85) ────────────────────────────────────────────────
# A real session: the user wrote one English sentence, the footage was a
# silent 19s reel carrying foreign burned-in text, and after twenty tool steps
# the reply came back in Russian — the system prompt's language rule (which
# forbids exactly that) sat 9k tokens away from the moment of writing. Two
# deterministic layers now hold the anchor:
#   1. PREVENTION: a one-line note appended to the user's own message naming
#      the script their messages are written in, so the instruction travels
#      WITH the request instead of living only at the top of the prompt.
#   2. CORRECTION: a cross-script check on the drafted reply
#      (_enforce_reply_language) with one forced rewrite — the same shape as
#      _enforce_honesty, and fail-open at every step.
# This is unicode-range counting, not language guessing: it only ever fires on
# flagrant cross-script flips (a Latin-script user answered in Cyrillic),
# never on English-vs-Spanish judgment calls the model must keep owning.

_SCRIPT_RANGES = (
    ("Latin", ((0x0041, 0x005A), (0x0061, 0x007A), (0x00C0, 0x024F))),
    ("Cyrillic", ((0x0400, 0x04FF), (0x0500, 0x052F))),
    ("Arabic", ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF))),
    ("Hebrew", ((0x0590, 0x05FF),)),
    ("Greek", ((0x0370, 0x03FF),)),
    ("Devanagari", ((0x0900, 0x097F),)),
    ("Thai", ((0x0E00, 0x0E7F),)),
    ("Hangul", ((0xAC00, 0xD7AF), (0x1100, 0x11FF), (0x3130, 0x318F))),
    ("Kana", ((0x3040, 0x30FF),)),
    ("Han", ((0x4E00, 0x9FFF), (0x3400, 0x4DBF))),
)


def _script_counts(text):
    counts = {}
    for ch in text or "":
        cp = ord(ch)
        for name, ranges in _SCRIPT_RANGES:
            if any(lo <= cp <= hi for lo, hi in ranges):
                counts[name] = counts.get(name, 0) + 1
                break
    return counts


def _dominant_script(text, min_letters=6):
    """The script most of `text`'s letters are written in, or None when there
    are too few letters to say (an emoji-only or numbers-only message) or no
    script clearly dominates (a heavy mix). None always means "don't act"."""
    counts = _script_counts(text)
    total = sum(counts.values())
    if total < min_letters:
        return None
    name = max(counts, key=counts.get)
    return name if counts[name] > 0.6 * total else None


def _reply_language_note(user_texts):
    """The anchor line appended to the user's message. It names the SCRIPT (a
    measurement), never a guessed language — 'their language' plus the script
    is enough to hold the anchor, and it can never mislabel a Ukrainian as a
    Russian. Empty when the user hasn't written enough letters to measure."""
    joined = " ".join(t for t in user_texts if t)
    script = _dominant_script(joined)
    if not script:
        return ""
    return (f"\n\n[system note: the user's own messages are written in "
            f"{script} script — write your reply in THEIR language. Speech, "
            "captions or on-screen text inside the footage NEVER set your "
            "reply language.]")


# The new-subscriber Claude lane's one standing note (bake-off 25 Oct: without
# it Haiku read screen-takeover for "record a demo of <url>" and delivered a
# passive scroll, and stopped silent highlights to ask about music). Byte-
# identical on every turn so it rides the cached prefix.
CLAUDE_PAID_FIRST_REQUESTS = (
    "FIRST REQUESTS. For a website or product demo, clean-up, a vertical "
    "short with captions, highlights, gaming footage or shorts from a long "
    "talk, read_skill('first-requests') before the first edit: it gives the "
    "request's default chain, its done bar and the one self-review. Deliver "
    "one finished, watchable result with sensible defaults and say what you "
    "chose; ask only when the request cannot start. The craft bar: speech "
    "at 0.0 s on a complete line with a poster hook title over the first "
    "2-3 s; a complete last sentence with 0.3-0.6 s of live picture after "
    "it; cut_silences(min_silence_s=0.35) and remove_filler_words on "
    "speech; a 9:16 face crop for a talking head; captions of 1-3 words at "
    "chest height. A website demo is record_website_demo (clicks on visible "
    "buttons, or {do:'tour', by:2} for a site you have not seen) then "
    "showcase_demo, never a passive scroll. No music unless the user asks; "
    "a source with no sound stays silent and is still delivered.")


def _thin_filmstrip(parts):
    """Follow-up turns keep an even sample of the contact sheets. The rest
    stay one open_visual_page or look_at away."""
    images = [i for i, part in enumerate(parts)
              if isinstance(part, dict) and part.get("type") == "image_url"]
    keep = config.FOLLOW_UP_FILMSTRIP_IMAGES
    if len(images) <= keep:
        return parts
    step = (len(images) - 1) / max(1, keep - 1)
    chosen = {images[round(i * step)] for i in range(keep)}
    return [part for i, part in enumerate(parts)
            if i not in images or i in chosen]


def _visual_priority_ids(ctx, user_message):
    """Tray uploads can lack message attachment IDs. Keep their pixels in the
    first orientation page too, newest first, even in a library larger than that page."""
    from score import asks
    ids = [item.get("id") if isinstance(item, dict) else item
           for item in (user_message.get("meta") or {}).get("attachments") or []]
    for asset in reversed(asks.project_assets(ctx)):
        if (asset.get("kind") == "image_ref" and not asset.get("found")
                and asset["meta"].get("staged") not in (True, "true")
                and asset.get("id") not in ids):
            ids.append(asset["id"])
    return ids


def _build_messages(ctx, worker_db, user_message, attachment_note="",
                    include_visual_overview=True):
    def _component(name, value):
        encoded = (value if isinstance(value, str) else json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str))
        components[name] = {
            "chars": len(encoded),
            "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16],
        }

    components = {}
    # Stable, content-addressed prefix. system_prompt(), not the raw constant:
    # it drops built-in-library claims when this image shipped no tracks.
    kernel = system_prompt()
    capabilities = capabilities_block()
    msgs = [{"role": "system", "content": kernel},
            {"role": "system", "content": capabilities}]
    _component("editor_kernel", kernel)
    _component("capability_directory", capabilities)
    if getattr(ctx, "claude_trial", None) is not None:
        msgs.append({"role": "system",
                     "content": claude_trial.FIRST_RESULT_NOTE})
        _component("claude_trial_first_result", claude_trial.FIRST_RESULT_NOTE)
    elif getattr(ctx, "claude_paid", None) is not None:
        # New subscribers on the Claude lane (D1) get the same first-request
        # chains as the trial; grandfathered lanes are untouched.
        msgs.append({"role": "system", "content": CLAUDE_PAID_FIRST_REQUESTS})
        _component("claude_paid_first_requests", CLAUDE_PAID_FIRST_REQUESTS)

    storyboard_text = visual_index.compact_text(
        (getattr(ctx, "index", None) or {}).get("visual_storyboard") or {})
    if storyboard_text:
        immutable_visual = (
            "IMMUTABLE VISUAL INDEX / STORYBOARD DIGEST — every cluster, "
            "listed or left out, remains reachable by its SOURCE time:\n"
            + storyboard_text)
        msgs.append({"role": "system", "content": immutable_visual})
        _component("visual_index_digest", immutable_visual)
    ctx._cache_static_messages = len(msgs)
    turn_notes = []
    blueprint = director.prompt_block(getattr(ctx, "edit_plan", None))
    if blueprint:
        turn_notes.append({"role": "system", "content": blueprint})
        _component("durable_blueprint", blueprint)
    # THE FILMSTRIPS — rebuilt fresh every turn for every video in the
    # project, so the agent's picture of the footage can never go stale. A
    # blind provider strips these on first rejection (_strip_image_parts)
    # and the turn continues on text + look_at's vision fallback.
    #
    # Sent once, on the first call of a turn, behind the request (see below).
    filmstrip_message = None
    if include_visual_overview and ctx.direct_sight \
            and llm.agent_sees(ctx.agent_model):
        try:
            attachment_ids = _visual_priority_ids(ctx, user_message)
            parts = filmstrip_parts(
                ctx, worker_db, priority_asset_ids=attachment_ids)
            if parts:
                if _follow_up_turn(ctx) and not attachment_ids:
                    parts = _thin_filmstrip(parts)
                filmstrip_message = {"role": "user", "content": parts}
                _component("selected_visual_evidence", parts)
        except Exception as e:
            print(f"[filmstrip] skipped ({e})", flush=True)
    current_state = state_block(
        ctx, worker_db, include_blueprint=False)
    ctx._cache_state_text = current_state
    turn_notes.append({"role": "system", "content": current_state})
    if getattr(ctx, "agent_model", None) != "gpt-6.2-sol":
        msgs.extend(turn_notes)
        turn_notes = []
    _component("current_project_edl_state", current_state)
    # The last few messages, not the last twenty (round 71f). Twenty was up
    # to 40k chars of stale conversation re-read on EVERY call of EVERY
    # turn, and it actively misled: superseded requests ("make the title
    # blue" from ten exchanges ago) sat next to the current one with equal
    # weight. Everything durable about the project lives in the STATE
    # above — the EDL, the scene map, the index — not in old chat. The
    # current request plus the last few messages of context is the job.
    chat = [m for m in worker_db.run(dbx.recent_chat, ctx.session_id, 4, user_message["id"])
            if m["id"] <= user_message["id"]]
    if not getattr(ctx, "request_contract_required", False):
        import request_contract as semantic_request
        ctx.request_contract_history = semantic_request.history(chat, user_message["id"])
    user_texts = []
    for m in chat:
        if m["id"] == user_message["id"]:
            continue
        role = "assistant" if m["role"] == "assistant" else "user"
        content = (m["content"] or "")[:2000]
        if content:
            msgs.append({"role": role, "content": content})
            if m["role"] == "user":
                user_texts.append(content)
                # The complete preceding request already includes this user and
                # earlier chat. Keep replies posted since then when resuming.
                ctx._sol_previous_user = (m["id"], len(msgs))
    msgs.extend(turn_notes)
    user_texts.append(user_message["content"] or "")
    # What the customer typed, and nothing else. `msgs` also carries the
    # product's own English notes under role "user", so language is never
    # measured from it (ticket #387).
    ctx.customer_texts = list(user_texts)
    if request_intent.is_review_repair(user_message.get("content")):
        brief = quality_verifier.request_text_for(ctx)
        if brief and brief != user_message.get("content"):
            msgs.append({"role": "user", "content": "Customer request being repaired:\n" + brief})
            msgs.append({"role": "system", "content": (
                "The final message is Studio's Repair edit action. Fix the "
                "listed defects while preserving the customer request above. "
                "Times and durations in review findings describe evidence, "
                "not new requested output lengths. Do not expand a short "
                "into a longer video merely to resolve a cut or crop.")})
    request_contract = request_intent.request_contract(
        user_message["content"] or "")
    # What the customer's brief explicitly fixes (length, captions off, every
    # clip, order, silence), from the brief itself — never from Repair/Improve
    # button prose. Each is checked deterministically before delivery
    # (quality_verifier._request_findings), so the editor sees the same
    # contract it is judged by. 1918 asked "Make a 10 minute wedding video"
    # and "Use all 50 clips" and got a 12-second montage.
    brief = quality_verifier.request_text_for(ctx)
    semantic = getattr(ctx, "request_contract_required", False)
    contract = [] if semantic else request_scope.contract_lines(
        brief, quality_verifier.requested_duration_target(brief))
    _parts_line = None if semantic else quality_verifier.part_lengths_line(brief)
    if _parts_line:
        contract = list(contract) + [_parts_line]
    if contract:
        request_contract += ("\nTHIS BRIEF FIXES:\n- "
                             + "\n- ".join(contract))
    msgs.append({"role": "system", "content": request_contract})
    import music_gate
    previous_reply = next((m for m in reversed(chat)
                           if m.get('role') == 'assistant'
                           and m['id'] < user_message['id']), {})
    choice_note = music_gate.choice_note(ctx, user_message["content"] or "",
                                        previous_reply.get('content'),
                                        previous_reply_id=previous_reply.get('id'))
    if choice_note:
        msgs.append({"role": "system", "content": choice_note})
        _component("customer_music_choice", choice_note)
    current_request = (user_message["content"] + attachment_note
                       + _reply_language_note(user_texts))
    msgs.append({"role": "user", "content": current_request})
    # The pixels ride behind the request, not in front of the state: they are
    # dropped after the first call, so anything cached after them was thrown
    # away with them. On 11 of 11 chains of p5520 the first call wrote about
    # 62k tokens and the second read none of it.
    if filmstrip_message:
        msgs.append(filmstrip_message)
    _component("recent_conversation_and_request", [
        row for row in msgs
        if row.get("role") in {"user", "assistant"}
        and isinstance(row.get("content"), str)])
    _component("current_request_contract", request_contract)
    metrics = getattr(ctx, "editing_metrics", None)
    if isinstance(metrics, dict):
        metrics["context_components"] = components
        metrics["context_total_chars"] = sum(
            row["chars"] for row in components.values())
    return msgs


def _page_initial_visual_context(messages, tools, max_tokens, boundary):
    """Fit the orientation page to the *whole* request's model budget.

    Separate tile/still limits allowed 80 images to block a fresh turn
    before any model call (#117). Keep text, tools and exact tool evidence;
    page only the broad overview, fairly across assets before visual depth.
    Omitted pixels remain available through the existing visual tools.
    """
    if not boundary:
        return 0
    estimate = _agent_request_token_estimate(messages, tools, max_tokens)
    if estimate < boundary:
        return 0
    removed = 0
    for message in messages:
        parts = message.get("content")
        if message.get("role") != "user" or not isinstance(parts, list):
            continue
        first = next((p for p in parts if p.get("type") == "text"), None)
        if not first or not first.get("text", "").startswith("FILMSTRIPS & STILLS"):
            continue
        groups = []
        for pos, part in enumerate(parts):
            if part.get("type") == "text":
                groups.append([])
            elif part.get("type") == "image_url":
                if not groups:
                    groups.append([])
                groups[-1].append(pos)
        groups = [g for g in groups if g]
        count = sum(map(len, groups))
        # 1400 is the same image reservation used by the request estimator.
        # Extra headroom includes the paging notice and tokenizer variance.
        drop = min(count, max(1, (estimate - boundary + 5000 + 1399) // 1400))
        slots = count - drop
        selected_groups = _spread_rows(groups, min(slots, len(groups)))
        order = [g[depth] for depth in range(max(map(len, groups), default=0))
                 for g in selected_groups if depth < len(g)]
        keep = set(order[:slots])
        message["content"] = [p for i, p in enumerate(parts)
                              if p.get("type") != "image_url" or i in keep]
        message["content"].append({"type": "text", "text": (
            f"ORIENTATION PAGED: {drop} overview image(s) are not attached "
            "to keep this request within the model context. Labels above "
            "are inventory, not proof you saw the omitted pictures. Use "
            "open_visual_page / look_at / look_at_asset to inspect every "
            "relevant source before editing it.")})
        removed += drop
        estimate = _agent_request_token_estimate(messages, tools, max_tokens)
        if estimate < boundary:
            break
    return removed


def _compact_initial_filmstrip(messages):
    """Drop only the turn's broad filmstrip pixels after its first dispatch.

    The first model call needs the complete contact sheets to decide what the
    footage is. Re-sending the same large image payload on every dispatch and
    preview call added latency without adding evidence. Once the model has
    seen that overview once, keep the labels and an explicit memory note but
    remove those initial pixels. This must not depend on the model recording a
    plan: turns that read several skills first would otherwise resend 36--60
    images on every dispatch. Exact frames returned later by
    look_at/look_at_asset live in separate messages and are never touched.
    """
    marker = "FILMSTRIPS & STILLS"
    for message in messages:
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            continue
        first_text = next((part.get("text", "") for part in content
                           if isinstance(part, dict)
                           and part.get("type") == "text"), "")
        if not first_text.startswith(marker):
            continue
        text_parts = [part for part in content
                      if isinstance(part, dict)
                      and part.get("type") == "text"]
        if len(text_parts) == len(content):
            return False
        text_parts[0] = {
            "type": "text",
            "text": ("FILMSTRIPS & STILLS — inspected during the initial "
                     "planning call. Exact evidence IDs, SOURCE clocks, "
                     "covered ranges and descriptions remain below. For any "
                     "new visual decision, use look_at/look_at_asset at "
                     "exact measured moments; do not rely on memory."),
        }
        message["content"] = text_parts
        return True
    return False


def _compact_consumed_look_frames(messages, before_index=None):
    """Drop targeted frame pixels only after they produced a committed edit.

    ``look_at``/``look_at_asset`` and preview review frames must survive the
    next model dispatch: that is when the editor actually judges them.  Once
    that judgment has landed a new EDL version, resending the same base64
    pictures on every later dispatch adds no evidence and can multiply the
    input bill dramatically in a long turn.  Keep the labels/timestamps as a
    provenance record and tell the model how to reopen the pixels.

    ``before_index`` excludes evidence captured by the same tool batch as the
    write.  Those new frames have not been seen by the model yet and therefore
    remain intact for the following dispatch.
    """
    limit = len(messages) if before_index is None else max(
        0, min(int(before_index), len(messages)))
    removed = 0
    marker = "Frames for your own eyes"
    for message in messages[:limit]:
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            continue
        first_text = next((part.get("text", "") for part in content
                           if isinstance(part, dict)
                           and part.get("type") == "text"), "")
        if not first_text.startswith(marker):
            continue
        image_count = sum(
            1 for part in content if isinstance(part, dict)
            and part.get("type") == "image_url")
        if not image_count:
            continue
        labels = [part for part in content
                  if isinstance(part, dict) and part.get("type") == "text"]
        labels[0] = {
            "type": "text",
            "text": (
                "Frames for your own eyes — inspected before a committed "
                "EDL change. Their exact labels/timestamps remain below, "
                "but the old pixel payloads were released. If a later "
                "decision needs those pixels again, call look_at or "
                "look_at_asset for the named moment instead of relying on "
                "visual memory."),
        }
        message["content"] = labels
        removed += image_count
    return removed


def _compact_old_tool_results(messages, keep_latest=8, char_limit=900,
                              plan_recorded=False):
    """Keep protocol-valid tool history without resending bulky old output."""
    call_names = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            call_names[call.get("id")] = fn.get("name") or "tool"
    tool_indexes = [i for i, m in enumerate(messages)
                    if m.get("role") == "tool"]
    old = tool_indexes[:-max(0, int(keep_latest))] if keep_latest else tool_indexes
    changed = 0
    for i in old:
        message = messages[i]
        content = message.get("content")
        if not isinstance(content, str) or len(content) <= char_limit:
            continue
        name = call_names.get(message.get("tool_call_id"), "tool")
        # Skill instructions and their exact constraints remain authoritative
        # for the whole turn; compact ordinary evidence and diffs only.
        if name == "read_skill" and not plan_recorded:
            continue
        head = content[:max(300, char_limit - 380)].rstrip()
        tail = content[-180:].lstrip()
        message["content"] = (
            f"{head}\n...[older {name} result compacted; current EDL/state "
            f"is authoritative]...\n{tail}")
        changed += 1
    return changed


def _agent_request_token_estimate(messages, tools, max_tokens):
    """Bounded TPM estimate without counting base64 image bytes.

    JSON characters divided by four tracks the measured prompts much more
    closely than the old divide-by-three rule, and a normal tool dispatch
    almost never emits eight thousand completion tokens. The reservation is
    reconciled to provider-reported usage immediately after success, so this
    only needs enough headroom for the in-flight request—not a minute of
    worst-case output multiplied by every concurrent turn.
    """
    image_parts = 0

    def clean(value):
        nonlocal image_parts
        if isinstance(value, dict):
            if value.get("type") == "image_url":
                image_parts += 1
                return {"type": "image_url", "image_url": "[image]"}
            return {str(k): clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    raw = json.dumps({"messages": clean(messages), "tools": tools},
                     ensure_ascii=False, separators=(",", ":"), default=str)
    ascii_chars = sum(1 for ch in raw if ord(ch) < 128)
    nonascii_chars = len(raw) - ascii_chars
    # Arabic/CJK JSON is materially denser in tokens than English.  Charging
    # it at 1.25 tokens/character prevents the admission controller from
    # under-reserving exactly the multilingual prompts most likely to hit a
    # provider 429; successful calls are still reconciled to real usage.
    prompt = ((ascii_chars + 3) // 4
              + (nonascii_chars * 5 + 3) // 4
              + image_parts * 1400)
    completion = min(max(0, int(max_tokens)), 3000)
    return max(2000, prompt + completion)


def _retryable_provider_rejection(exc):
    text = str(exc).lower()
    # Explicit provider refusals are safe to repeat. A timeout/reset is not:
    # the server may have accepted and billed the request before our socket
    # lost its answer, so replaying it can duplicate a very large prompt.
    return any(marker in text for marker in (
        "connection refused", "temporarily unavailable", "http 500",
        "http 502", "http 503", "http 504", "status 500", "status 502",
        "status 503", "status 504"))


def _adopt_steering_messages(ctx, worker_db, job, session_id, messages,
                             after_message_id):
    """Append messages typed while this editor is running; return newest id."""
    payload = job.get("payload") or {}
    root_id = int(payload.get("root_agent_job_id") or job["id"])
    try:
        adopted = worker_db.run(
            dbx.adopt_queued_agent_steers, job["project_id"], root_id,
            session_id, int(after_message_id or 0))
    except Exception as e:
        print(f"[agent {job['id']}] steering poll failed: {str(e)[:120]}",
              flush=True)
        return after_message_id
    if not adopted:
        return after_message_id
    rows = adopted.get("messages") or []
    job_ids = adopted.get("job_ids") or []
    if not rows:
        return after_message_id
    existing_ids = set(getattr(ctx, "adopted_steer_job_ids", set()))
    existing_ids.update(int(x) for x in job_ids)
    ctx.adopted_steer_job_ids = existing_ids
    messages.append({
        "role": "system",
        "content": (
            "The user added instructions while you were editing. Incorporate "
            "them now into this same turn. Preserve compatible work already "
            "landed; when an instruction conflicts, the newest user message "
            "wins. Do not finish or render the complete preview until these "
            "new instructions are handled."),
    })
    newest = int(after_message_id or 0)
    joined = []
    for row in rows:
        content = str(row.get("content") or "")
        note = _attachment_context(worker_db, ctx, row)
        messages.append({"role": "user", "content": content + note})
        joined.append(content)
        if hasattr(ctx, "customer_texts"):
            ctx.customer_texts.append(content)
        newest = max(newest, int(row["id"]))
    if joined:
        if getattr(ctx, "request_contract_required", False):
            ctx.request_preservation_baseline = ctx.latest_edl()["json"]
            ctx._music_turn_choice = None
            try:
                import request_contract as semantic_request
                import music_gate
                prior = worker_db.run(dbx.recent_chat, session_id, 24, newest)
                if isinstance(prior, list):
                    ctx.request_contract_history = semantic_request.history(prior, newest)
                    ctx.request_edit_origin = semantic_request.edit_origin(prior, newest)
                    previous = next((m for m in reversed(prior)
                                     if m.get('role') == 'assistant' and m['id'] < newest), {})
                    latest_input = max(rows, key=lambda row: int(row['id']))
                    choice = music_gate.choice_note(
                        ctx, latest_input.get('content') or '', previous.get('content'),
                        previous_reply_id=previous.get('id'))
                    if choice:
                        messages.append({'role': 'system', 'content': choice})
            except Exception as exc:
                print(f"[steering] request context unavailable: {type(exc).__name__}", flush=True)
        ctx.verification_request = (
            str(quality_verifier.request_text_for(ctx)) + "\n" +
            "\n".join(joined))
        ctx.user_message = (str(getattr(ctx, "user_message", "")) + "\n" +
                            "\n".join(joined))
        ctx.editing_metrics["steering_messages_adopted"] = (
            ctx.editing_metrics.get("steering_messages_adopted", 0)
            + len(rows))
        print(f"[agent {job['id']}] adopted {len(rows)} queued user "
              "message(s) into the live turn", flush=True)
    return newest


def _complete_adopted_steers(ctx, worker_db, job):
    ids = sorted(getattr(ctx, "adopted_steer_job_ids", set()))
    if not ids:
        return
    payload = job.get("payload") or {}
    root_id = int(payload.get("root_agent_job_id") or job["id"])
    try:
        worker_db.run(dbx.complete_adopted_agent_steers, ids, root_id)
        ctx.adopted_steer_job_ids = set()
    except Exception as e:
        # Leave the durable rows queued. A duplicate follow-up is safer than
        # losing a message the live turn already promised to handle.
        print(f"[agent {job['id']}] could not retire adopted steering "
              f"jobs ({str(e)[:120]}); durable fallback remains queued",
              flush=True)


def _activity(worker_db, session_id, name, args, result, source=None,
              edl_version=None, change=None, creative_blueprint=None):
    # The row itself is composed in read_tools.activity_row, which the
    # backend's MCP fast path writes for the reads it answers.
    content, meta = read_tools.activity_row(
        name, args, result, source=source, edl_version=edl_version,
        change=change)
    if creative_blueprint is not None:
        # Append-only durable direction: the latest activity carrying this
        # field becomes the project's blueprint on the next agent/MCP turn.
        normalized = director.normalize_blueprint(creative_blueprint)
        if normalized:
            meta["creative_blueprint"] = normalized
    worker_db.run(dbx.add_message, session_id, "activity", content, meta)


def _user_facing_failure(e):
    """Turn an exception into something a customer can act on.

    This used to be f"({str(e)[:160]})" pasted straight into the chat. When the
    xAI account hit its spending limit on Jul 26 2026, every user in the product
    read this, four times in a row, mid-sentence:

        Something went wrong on my end while editing (Error code: 403 -
        {'code': 'permission-denied', 'error': 'Your team 166666fc-e639-...
        has either used all available credits or reached its mo). Your video
        and edit history are safe — try sending that again.

    Three separate failures: it leaks our provider and internal team id, it
    truncates to garbage so it reads as a corrupted app, and "try sending that
    again" was a lie — a provider with no credit left fails identically every
    time, so it invited people to burn their afternoon retrying. The detail
    still goes to llm_calls and the worker log, where it belongs.
    """
    text = f"{type(e).__name__}: {e}".lower()
    status = getattr(e, "status_code", None) or getattr(e, "code", None)
    quota = (status in (402, 403) or "permission-denied" in text or
             any(k in text for k in ("insufficient", "quota", "billing",
                                     "spending limit", "credit balance",
                                     "used all available credits",
                                     "exceeded your current")))
    if quota:
        # Ours to fix, not theirs to retry. Say so, and don't imply a retry.
        return ("I can't reach the editing model right now — that's a problem "
                "on my side, not with your video. Your footage and edit "
                "history are safe and this didn't use any of your credits. "
                "We're on it; please try again a little later.")
    if status == 429 or "rate limit" in text or "too many requests" in text:
        return ("I'm being rate-limited by the model right now. Your video and "
                "edit history are safe and this didn't use any of your "
                "credits — give it a minute and resend that.")
    if "timeout" in text or "timed out" in text:
        return ("That took too long and I had to stop. Your video and edit "
                "history are safe — try again, and if it keeps timing out "
                "break the request into smaller steps.")
    return ("Something went wrong on my end while editing. Your video and "
            "edit history are safe — try sending that again.")


def _customer_verification_request(worker_db, session_id, message, continuation):
    generated = request_intent.generated_customer_request(message)
    if generated is not None:
        saved = continuation.get("verification_request")
        if isinstance(saved, str):
            old_template = str(message.get("content") or "")[:4000]
            # Preserve later customer steering while replacing an old
            # checkpoint's generated template. New structured contracts can
            # be restored verbatim, including every adopted follow-up.
            if old_template and saved.startswith(old_template):
                return generated + saved[len(old_template):]
            return saved
        return generated
    if "verification_request" in continuation:
        saved = continuation["verification_request"]
        full = str(message.get("content") or "")
        return full if saved == full[:4000] else saved
    text = str(message.get("content") or "")
    if request_intent.is_review_repair(text):
        original = worker_db.run(
            dbx.customer_request_before_repair, session_id,
            message["id"], request_intent.REVIEW_REPAIR_PREFIXES)
        if original:
            return str(original["content"])
    return text


def run_agent_job(worker_db, job):
    project = worker_db.run(dbx.get_project, job["project_id"])
    session_id = project["chat_session_id"]
    if (job.get("payload") or {}).get("first_cut"):
        # The automatic First cut (PLAN.md P2, owner decision D2): a fixed
        # tool chain, no agent loop and no user message to answer.
        import first_cut
        original = worker_db.run(dbx.latest_asset, job["project_id"],
                                 "original")
        index_row = (original and original.get("sha256")
                     and worker_db.run(dbx.get_index_by_sha,
                                       original["sha256"])) or None
        return first_cut.run(worker_db, job, project, index_row)

    def _get_msg(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM chat_messages WHERE id = %s",
                        (job["payload"].get("message_id"),))
            return cur.fetchone()

    user_message = worker_db.run(_get_msg)
    if not user_message:
        def _last_user(conn):
            with conn.cursor() as cur:
                cur.execute("""SELECT * FROM chat_messages
                               WHERE session_id = %s AND role = 'user'
                               ORDER BY id DESC LIMIT 1""", (session_id,))
                return cur.fetchone()
        user_message = worker_db.run(_last_user)
    if not user_message:
        raise RuntimeError("No user message to respond to")

    payload = job.get("payload") or {}
    original = worker_db.run(dbx.latest_asset, job["project_id"], "original")
    if not original:
        # A website demo asked for on a blank canvas (the "Record my
        # website" tile or a typed request) is the engine's URL First cut
        # for every account, not the agent's plain scroll (owner's own test,
        # 30 Oct; website_engine.py). A gated account gets the upgrade card
        # inside first_cut.run.
        import website_engine
        web_url = website_engine.route_url(worker_db, job, user_message)
        if web_url:
            import first_cut
            print(f"[agent] job {job.get('id')}: website demo of {web_url} "
                  "-> the URL First cut", flush=True)
            return first_cut.run(worker_db,
                                 website_engine.engine_job(job, web_url),
                                 project, None)
    index_row = original and original["sha256"] and \
        worker_db.run(dbx.get_index_by_sha, original["sha256"])
    if original and not index_row:
        # claim_job normally holds this row behind its index dependency. If a
        # deletion/race made the index disappear after claim, preserve the
        # request as a continuation. The child is likewise dependency-gated;
        # no busy loop and no "resend" burden reaches the user.
        root_id = int(payload.get("root_agent_job_id") or job["id"])
        sequence = int(payload.get("continuation_sequence") or 0) + 1
        next_payload = dict(payload,
                            message_id=int(user_message["id"]),
                            root_agent_job_id=root_id,
                            logical_turn_continuation=True,
                            continuation_sequence=sequence,
                            continuation_state={
                                "durable_slice": True,
                                "why": "waiting for visual index",
                                "n": sequence})
        next_id = worker_db.run(
            dbx.enqueue_agent_continuation, job["project_id"], job["user_id"],
            root_id, sequence, next_payload, job["id"], job.get("total_claims"))
        return {"status": "continued", "outcome": "in_progress",
                "billable": False, "root_agent_job_id": root_id,
                "continued_job_id": next_id,
                "continuation_sequence": sequence}
    continuation_state = (payload.get("continuation_state")
                          if isinstance(payload.get("continuation_state"), dict)
                          else {})
    workdir = os.path.join(config.TMP_DIR, f"agent_{job['id']}")
    os.makedirs(workdir, exist_ok=True)

    ctx = agent_tools.ToolContext(worker_db, job, project,
                                  index_row["json"] if index_row else None,
                                  workdir)
    ctx.studio_request = True
    ctx.request_contract_required = True
    ctx._loaded_tool_domains = set(
        continuation_state.get("loaded_tool_domains") or [])
    ctx._loaded_tool_names = set(
        continuation_state.get("loaded_tool_names") or [])
    ctx.tool_failure_memory = dict(
        list((continuation_state.get("tool_failure_memory") or {}).items())[-64:])
    ctx.turn_tool_outcomes = list(continuation_state.get("turn_tool_outcomes") or [])[-500:]
    ctx.edit_alternatives = list(continuation_state.get("edit_alternatives") or [])
    ctx.available_still_assets = list(continuation_state.get("available_still_assets") or [])
    ctx.shorts_jobs_completed = list(continuation_state.get("shorts_jobs_completed") or [])
    # Historical coverage is separate from current-pixel evidence. Coordinates
    # still require fresh frames after a process boundary.
    ctx._prior_inspected_asset_times = continuation_state.get('inspected_asset_times') or {}
    ctx._editorial_observations = list(
        continuation_state.get('editorial_observations') or [])[-4:]
    ctx.versions_written = [int(value) for value in
                            continuation_state.get("versions_written") or []]
    ctx.rendered_versions = {int(value) for value in
                             continuation_state.get("rendered_versions") or []}
    ctx.checked_versions = {int(value) for value in
                            continuation_state.get("checked_versions") or []}
    ctx.change_manifests = dict(
        continuation_state.get("change_manifests") or {})
    ctx.change_manifests = {int(key): value
                            for key, value in ctx.change_manifests.items()}
    ctx.verification_records = dict(
        continuation_state.get("verification_records") or {})
    ctx.verification_records = {int(key): value
                                for key, value in ctx.verification_records.items()}
    _restore_preview_checkpoint(ctx, continuation_state)
    ctx._proof_ranges_by_version = {
        int(key): value for key, value in
        (continuation_state.get("proof_ranges_by_version") or {}).items()}
    ctx.adopted_steer_job_ids = {
        int(value) for value in
        (continuation_state.get("adopted_steer_job_ids") or [])}
    usage_state = continuation_state.get("usage") or {}
    if isinstance(usage_state.get("model_usage"), dict):
        ctx.model_usage = usage_state["model_usage"]
        ctx.tokens_in = sum(int(row.get("in") or 0)
                            for row in ctx.model_usage.values()
                            if isinstance(row, dict))
        ctx.tokens_out = sum(int(row.get("out") or 0)
                             for row in ctx.model_usage.values()
                             if isinstance(row, dict))
        ctx.tokens_cached_in = sum(int(row.get("cached") or 0)
                                   for row in ctx.model_usage.values()
                                   if isinstance(row, dict))
    try:
        ctx.gen_extra_cost_usd = max(
            0.0, float(usage_state.get("generation_cost_usd") or 0.0))
    except (TypeError, ValueError):
        ctx.gen_extra_cost_usd = 0.0
    try:
        ctx.edit_plan = director.normalize_blueprint(worker_db.run(
            dbx.latest_creative_blueprint, session_id))
        ctx.plan_loaded = bool(ctx.edit_plan)
    except Exception as e:
        # Direction improves continuity but never makes the editor unavailable.
        print(f"[director] could not load project blueprint: {e}", flush=True)
    # Round 67: only THIS loop can deliver captured frames into the model's
    # context (an MCP tool call has no loop — its result is text, and a
    # "the picture follows" claim there would be a lie). ToolContext ships
    # with direct sight off; the loop that can honour it turns it on.
    ctx.direct_sight = True
    ctx.user_message = user_message.get("content") or ""
    ctx.verification_request = _customer_verification_request(
        worker_db, session_id, user_message, continuation_state)
    ctx.request_media_keys = _request_media_keys(worker_db, ctx)
    # Immutable turn baseline for the last-line safety net below. A sequence
    # recipe that accidentally leaves 0.08s of a multi-minute programme must
    # never become the state offered for export merely because the model timed
    # out before rebuilding it. Recovery is append-only, so history is intact.
    try:
        _turn_start = ctx.latest_edl()
        baseline_version = payload.get("turn_baseline_version")
        if payload.get("logical_turn_continuation") and baseline_version:
            try:
                durable_start = worker_db.run(
                    dbx.get_edl_version, job["project_id"],
                    int(baseline_version))
                if durable_start:
                    _turn_start = durable_start
            except Exception:
                pass
        ctx.turn_start_edl = {
            "version": _turn_start["version"],
            "json": json.loads(json.dumps(_turn_start["json"])),
        }
        baseline_digest = payload.get("turn_baseline_digest")
        ctx.turn_baseline_from_death_resume = bool(
            baseline_digest and (payload.get("death_resume")
                                 or payload.get(
                                     "logical_turn_continuation")))
        if not baseline_digest:
            baseline_digest = hashlib.sha256(
                edl_signature(_turn_start["json"]).encode("utf-8")) \
                .hexdigest()
            try:
                worker_db.run(
                    dbx.record_agent_turn_baseline, job["id"],
                    job.get("total_claims"), _turn_start["version"],
                    baseline_digest)
            except Exception as exc:
                # Qualification remains user-favouring if this audit write is
                # unavailable; it must never make the editor unavailable.
                print(f"[job {job['id']}] could not persist turn baseline: "
                      f"{exc}", flush=True)
        ctx.turn_baseline_digest = baseline_digest
    except Exception:
        ctx.turn_start_edl = None
        ctx.turn_baseline_digest = None
        ctx.turn_baseline_from_death_resume = False
    # Do not pre-warm the preview fleet here. Agent planning routinely lasts
    # longer than the executor's short idle window, which made the warm-up
    # container disappear before rendering and charged for two cold starts.
    # A turn spends what the user can PAY FOR — balance + a small grace — and
    # nothing else bounds it.
    #
    # There used to be a flat AGENT_TURN_MAX_CREDITS ceiling on top of this, and
    # it was a number tuned on 16-60s clips: a real customer's 19-min
    # documentary hit "spend cap hit: 43.01 >= 40.0" and the agent was switched
    # off MID-EDIT, leaving an auto-rendered partial v2 that reads to the user
    # as the agent doing a bad job. The work genuinely scales with the footage
    # (a 1553-word transcript needs more looking at than a 16s clip), so a flat
    # ceiling silently punished exactly the long videos real users upload.
    # Removed by decision, not by accident. What still bounds a turn: the
    # user's own balance (below), and AGENT_TURN_TIMEOUT_S as a wall clock.
    balance = worker_db.run(dbx.user_credits_balance, job["user_id"])
    ctx.credit_budget = float(balance or 0) + config.AGENT_TURN_BUDGET_GRACE

    # Which model answers this turn. Three tiers, resolved from ONE query:
    # Frontier ('ai_max') gets the frontier provider for its agent AND its
    # vision; trials and other paid customers get config.PAID_* when it is
    # configured; free accounts get AGENT_MODEL. A trialling user IS
    # is_subscribed — Paddle creates the subscription at checkout and only
    # charges on day 3. Fails to the FREE model on any error: the wrong side of
    # that is a slightly cheaper turn, never a 401 storm at a paying customer.
    try:
        subscribed, plan, trialing = worker_db.run(dbx.user_billing,
                                                   job["user_id"])
    except Exception as e:
        print(f"[agent] billing lookup failed for job {job['id']}: {e}",
              flush=True)
        subscribed, plan, trialing = False, "free", False
    ctx.subscribed = subscribed
    ctx.plan = plan
    ctx.trialing = trialing
    # Round 81: the first-turn A/B lane. The DB is consulted only while the
    # lane is configured (it ships OFF), and any error means "not first" —
    # the wrong side of that is one ordinary-model turn, never a dead one.
    first_turn = False
    if not subscribed and llm.first_turn_available():
        try:
            first_turn = not worker_db.run(dbx.user_has_prior_agent_turn,
                                           job["user_id"], job["id"])
        except Exception:
            first_turn = False
    # THE CLAUDE-FUNDED TRIAL LANE (owner decision D2, 25 Oct 2026). Paid and
    # admin turns resolve exactly as before. A never-paid
    # account's turn on its ADMITTED free-trial project (backend free_trial)
    # runs ONLY on Claude, metered against its own budget (claude_trial). A
    # closed lane, the credit switch, a spent pool or a spent budget ends here
    # on the plan cards: never a raw error, never the paid OpenAI wallet.
    trial = claude_trial.resolve(
        worker_db, job.get("user_id"), subscribed,
        project_id=job.get("project_id"), via="agent_turn",
        continuing=bool(continuation_state))
    ctx.claude_trial = (trial.scope if trial.kind == claude_trial.Decision.ACTIVE
                        else None)
    if trial.kind in (claude_trial.Decision.EXHAUSTED,
                      claude_trial.Decision.UNAVAILABLE):
        shutil.rmtree(workdir, ignore_errors=True)
        return _claude_trial_stop(worker_db, ctx, job, session_id,
                                  user_message, trial)
    ctx.claude_paid = None
    if ctx.claude_trial is not None:
        ctx.claude_trial.job_id = job.get("id")
        ctx.agent_lanes = [claude_lane.lane(ctx.claude_trial.model)]
        ctx.llm_client = ctx.agent_lanes[0]["client"]
        ctx.agent_model = ctx.claude_trial.model
        if edit_rung.is_rung_model(ctx.agent_model):
            # An OpenAI model on the rung: the allowance is priced at the
            # fallback's card, as edit_rung meters it (14 Nov 2026).
            ctx.credit_price_aliases = {
                ctx.agent_model: edit_rung.fallback_model()}
        # The turn spends what the trial has left, in the same credit units
        # the in-turn cap already counts (cumulative across slices).
        ctx.credit_budget = ctx.running_credits() + model_prices.usd_to_credits(
            ctx.claude_trial.remaining_usd)
        ctx.claude_trial.extras_metered_usd = _claude_trial_extras(ctx)
        print(f"[agent] job {job['id']}: Claude trial lane "
              f"{ctx.claude_trial.model} (${ctx.claude_trial.spent_usd:.4f} of "
              f"${ctx.claude_trial.cap_usd:.2f} spent)", flush=True)
    else:
        ctx.agent_lanes = llm.agent_lanes_for(
            subscribed, plan, first_turn=first_turn)
        # Paid Anthropic routing is independent of the free-trial cutoff.
        # Keep contracted credit prices; subscription cohorts still control
        # Studio feature entitlements. Whatever stands behind this lane has
        # passed llm.editing_lanes.
        # trialing, govern=True: positional, so test doubles of the lane
        # lookup (lambda *a) keep working.
        paid_claude = _claude_paid_lane(worker_db, job, subscribed, plan,
                                        payload, trialing, True)
        if paid_claude is not None:
            ctx.claude_paid = paid_claude
            # An upgraded request (model_budget) keeps the plan's lane right
            # behind it: a provider failure on the upgrade continues there.
            ctx.agent_lanes = ([paid_claude["lane"]]
                               + ([paid_claude["helper_lane"]]
                                  if paid_claude.get("helper_lane") else [])
                               + list(ctx.agent_lanes or []))
            helper_lane = paid_claude.get("helper_lane")
            if helper_lane:
                # Helpers (request contract, reply rewrites, asks, music)
                # stay on the plan's model: llm.helper_lane.
                ctx.helper_client = helper_lane["client"]
                ctx.helper_model = helper_lane["model"]
            budget = paid_claude.get("model_budget") or {}
            if budget.get("upgraded"):
                ctx.upgrade_markups = {budget["model"]: budget["markup"]}
                notice = model_prices.low_balance_notice(budget, balance)
                if notice and not payload.get("continuation_state"):
                    worker_db.run(_show_credit_estimate, session_id, job["id"], notice)
            if paid_claude.get("credit_aliases"):
                ctx.credit_price_aliases = dict(paid_claude["credit_aliases"])
            elif paid_claude.get("credit_model") and not budget.get("upgraded"):
                ctx.credit_price_aliases = {
                    paid_claude["lane"]["model"]: paid_claude["credit_model"]}
            metrics = getattr(ctx, "editing_metrics", None)
            if paid_claude.get("model_budget") and isinstance(metrics, dict):
                # job result: what the governor chose and why
                metrics["model_budget"] = paid_claude["model_budget"]
            print(f"[agent] job {job['id']}: paid Claude lane "
                  f"{paid_claude['lane']['model']} (plan {plan})", flush=True)
        if not ctx.agent_lanes:
            # No model may edit this turn (llm.editing_lanes): say so, never
            # fall back to a provider the owner has not cleared.
            shutil.rmtree(workdir, ignore_errors=True)
            return _no_editing_lane_stop(worker_db, ctx, job, session_id,
                                         user_message, subscribed)
        ctx.llm_client = ctx.agent_lanes[0]["client"]
        ctx.agent_model = ctx.agent_lanes[0]["model"]
    # Vision is reached from eight places that know nothing about plans, so the
    # plan is published to this THREAD for the duration of the turn and cleared
    # in the finally below (worker threads are reused across jobs).
    # The helper lane: vision, critics and text helpers keep the plan's model
    # when the governor upgraded only the editing turn (model_budget).
    llm.set_turn_plan(plan if subscribed else "", project_id=ctx.project_id,
                      lane=((ctx.claude_paid or {}).get("helper_lane")
                            or (ctx.agent_lanes[0] if ctx.agent_lanes and
                                ctx.claude_trial is None else None)))
    if ctx.agent_model != config.AGENT_MODEL:
        print(f"[agent] job {job['id']}: plan {plan} -> {ctx.agent_model}",
              flush=True)
    elif subscribed and (llm.is_frontier(plan) or llm.is_paid_tier(plan)):
        # A tier SOLD on its model, not delivering it. Loud, because the
        # customer cannot see this and the fix is one env var on the worker.
        print(f"[agent] job {job['id']}: plan {plan} promises a better model "
              f"but its provider is not configured — serving "
              f"{config.AGENT_MODEL}. Set FRONTIER_API_KEY / PAID_API_KEY (or "
              "VISION_API_KEY on the same base URL, which they inherit).",
              flush=True)

    # Persist every model call this turn (agent, honesty regen, vision) to
    # llm_calls for the admin inspector, and accumulate token usage for the
    # spend cap. Payloads are capped + redacted in dbx.insert_llm_call;
    # failures never break the turn.
    def _llm_recorder(purpose, request, response, usage):
        # Persist the shape of a turn, not just its aggregate tokens.  The
        # Aug-13 spike was caused by more calls per job while prompt size and
        # cache behavior were stable; aggregate token totals alone could not
        # tell an operator whether planning, vision, repair or reply rewrites
        # multiplied.  Count failed calls too (they still cost wall time), but
        # token/cost fields below continue to use provider-reported usage.
        call_counts = ctx.editing_metrics.setdefault(
            "model_calls_by_purpose", {})
        purpose_key = str(purpose or "unknown")[:64]
        call_counts[purpose_key] = call_counts.get(purpose_key, 0) + 1
        cached_in = llm.cached_input_tokens(usage)
        reasoning = llm.reasoning_tokens(usage)
        audio_in, audio_out = llm.audio_token_counts(usage)
        model = (request or {}).get("model")
        if usage:
            ctx.add_usage(model,
                          getattr(usage, "prompt_tokens", 0) or 0,
                          getattr(usage, "completion_tokens", 0) or 0,
                          cached_in, reasoning, audio_in, audio_out,
                          provider_cost_usd=llm.provider_cost_usd(usage, model))
        # The cache-hit slice and the reasoning count ride in the response
        # payload rather than in new columns: charge_turn_credits reads them
        # back with response->>'cached_in' / ->>'reasoning_out' and prices each
        # row from its own model. prompt_tokens stays the true total so admin
        # token counts are unaffected.
        #
        # reasoning_out is recorded for EVERY provider, including the ones that
        # already fold it into completion_tokens — it is only charged where
        # model_prices says the provider bills it separately. Recording it
        # unconditionally is what makes that flag checkable against reality
        # instead of assumed.
        if isinstance(response, dict) and (
                cached_in or reasoning or audio_in or audio_out):
            extra = {}
            if cached_in:
                extra["cached_in"] = cached_in
            if reasoning:
                extra["reasoning_out"] = reasoning
            if audio_in:
                extra["audio_in"] = audio_in
            if audio_out:
                extra["audio_out"] = audio_out
            response = dict(response, **extra)
        markup = (getattr(ctx, "upgrade_markups", None) or {}).get(model)
        if markup is not None and usage:
            provider_cost = llm.provider_cost_usd(usage, model)
            if provider_cost is not None:
                response = dict(response or {}, credit_cost_usd=model_prices.credit_cost_basis(
                    provider_cost, markup), credit_markup=markup)
        worker_db.run(dbx.insert_llm_call, job["project_id"], job["id"],
                      purpose, model,
                      request, response,
                      getattr(usage, "prompt_tokens", None) if usage else None,
                      getattr(usage, "completion_tokens", None) if usage else None)
    _llm_recorder.spend_lane = spend_ledger.lane_of(job.get("user_id"))
    _llm_recorder.job_id = job["id"]
    _llm_recorder.editor_session_key = f"edit:{ctx.project_id}:{session_id}"
    llm.set_recorder(_llm_recorder)
    if getattr(ctx, "credit_price_aliases", None):
        # Credit parity for a new subscriber's Claude lane (llm.record).
        _llm_recorder.credit_price_aliases = dict(ctx.credit_price_aliases)
    if ctx.claude_trial is not None:
        claude_trial.activate(ctx.claude_trial, recorder=_llm_recorder)
    try:
        if payload.get("harness") == "v2":
            # Harness v2 (HARNESS_V2.md): a request stamped at enqueue runs
            # the seven-tool loop; the stamp rides every continuation, so a
            # request never changes harness mid-turn. Routing is off by
            # default (app_kv.harness_v2), so unstamped jobs never get here.
            from harness2 import loop as harness2_loop
            result = harness2_loop.run(ctx, worker_db, job, session_id,
                                       user_message, continuation_state)
            if ctx.claude_trial is not None:
                _claude_trial_settle(ctx, result)
            return result
        attachment_note = _attachment_context(worker_db, ctx, user_message)
        import request_contract as semantic_request
        prior_chat = worker_db.run(dbx.recent_chat, ctx.session_id, 24, user_message["id"])
        ctx.request_contract_history = semantic_request.history(prior_chat, user_message["id"])
        ctx.previous_ask_ledger = next(
            (row["meta"]["ask_ledger"] for row in reversed(prior_chat)
             if row["id"] < user_message["id"] and row["role"] == "assistant"
             and (row.get("meta") or {}).get("ask_ledger") is not None), None)
        later_cut = None
        try:
            later_cut = worker_db.run(dbx.first_cut_after, ctx.session_id,
                                      user_message["id"])
        except dbx.JobLeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001 - the turn runs as before
            print(f"[agent] first-cut lookup skipped: {str(exc)[:160]}",
                  flush=True)
        ctx.request_edit_origin = semantic_request.edit_origin(
            prior_chat, user_message["id"], later_first_cut=later_cut)
        attachment_note += _before_first_cut_note(ctx)
        semantic_request.ensure(ctx)
        if (job.get("payload") or {}).get("death_resume"):
            # Round 97 (#1): this job is the reaper's resume of a turn the
            # worker died under. Frame it so the model finishes instead of
            # starting over — its earlier writes are already in the state.
            attachment_note += (
                "\n[system: your previous attempt at this request was cut "
                "off mid-work on our side. Everything you already changed "
                "is saved in the project state — do NOT redo it; finish "
                "what remains of the request and reply.]")
        if ctx.claude_trial is not None and not continuation_state \
                and not (job.get("payload") or {}).get("death_resume"):
            attachment_note += _trial_head_start(ctx, worker_db, session_id,
                                                 user_message)
        elif ctx.claude_trial is not None and continuation_state:
            attachment_note += _tighten_continue_note(continuation_state)
        attachment_note += _followup_start(
            ctx, user_message, continuation_state,
            (job.get("payload") or {}).get("death_resume"))
        attachment_note += _typed_asks_start(ctx, worker_db, job, session_id,
                                             user_message, continuation_state)
        result = _run_loop(ctx, worker_db, job, session_id, user_message,
                           attachment_note,
                           _cont=(continuation_state or None))
        if ctx.claude_trial is not None:
            _claude_trial_settle(ctx, result)
        if (result or {}).get("status") != "continued":
            sol_plan = getattr(ctx, "_sol_tool_plan", None) or {}
            if (sol_plan.get("last_body") and not edit_rung.turn_fell_back()
                    and sol_plan["last_input_tokens"] < config.CLAUDE_HISTORY_COMPACT_TOKENS):
                import edit_session_history
                edit_session_history.remember(edit_rung._cache_key(), user_message["id"],
                                              sol_plan["last_body"], sol_plan["last_input_tokens"],
                                              worker_db=worker_db, scope=(ctx.project_id, session_id))
            agent_tools.queue_sharper_preview(ctx)
        return result
    except dbx.JobLeaseLost:
        raise  # A stopped/replaced execution must never create another slice.
    except agent_tools.AskUser:
        raise   # never reaches here (handled in loop), but keep explicit
    except Exception as e:
        print(f"[agent] job {job['id']} failed: {type(e).__name__}: {e}",
              flush=True)
        # Unexpected runtime/provider faults are execution-slice failures,
        # not user outcomes. Rebuild from durable EDL/blueprint state under
        # the same root. Only the same normalized blocker three times may
        # become a concrete user-visible blocker.
        err_line = f"{type(e).__name__}: {str(e)[:500]}"
        fingerprint = re.sub(r"\d+(?:\.\d+)?", "#", err_line)
        previous = continuation_state.get("exception_fingerprint")
        repeats = (int(continuation_state.get("exception_repeats") or 0) + 1
                   if previous == fingerprint else 1)
        if repeats < 3:
            try:
                root_id = int(payload.get("root_agent_job_id") or job["id"])
                sequence = int(payload.get("continuation_sequence") or 0) + 1
                next_payload = {
                    key: value for key, value in payload.items()
                    if key not in {"continuation_state", "death_resume",
                                   "steered_into"}}
                state = dict(continuation_state)
                state.update({
                    "durable_slice": True,
                    "n": int(state.get("n") or 0) + 1,
                    "why": "recoverable runtime failure",
                    "exception_fingerprint": fingerprint,
                    "exception_repeats": repeats,
                    "versions_written": list(ctx.versions_written),
                    "rendered_versions": sorted(ctx.rendered_versions),
                    **_preview_checkpoint(ctx),
                    "checked_versions": sorted(ctx.checked_versions),
                    "change_manifests": ctx.change_manifests,
                    "verification_records": ctx.verification_records,
                    "proof_ranges_by_version": ctx._proof_ranges_by_version,
                    "adopted_steer_job_ids": sorted(
                        getattr(ctx, "adopted_steer_job_ids", set())),
                    "tool_failure_memory": getattr(ctx, "tool_failure_memory", {}),
                    "verification_request": ctx.verification_request,
                    "turn_tool_outcomes": ctx.turn_tool_outcomes[-500:],
                    "inspected_asset_times": _inspection_checkpoint(ctx),
                    "editorial_observations": _observation_checkpoint(ctx),
                    "loaded_tool_domains": sorted(
                        getattr(ctx, "_loaded_tool_domains", None) or []),
                    "loaded_tool_names": sorted(
                        getattr(ctx, "_loaded_tool_names", None) or []),
                    "usage": {"model_usage": ctx.model_usage,
                              "generation_cost_usd": ctx.gen_extra_cost_usd},
                    **_asks_checkpoint(ctx),
                })
                next_payload.update({
                    "message_id": int(user_message["id"]),
                    "root_agent_job_id": root_id,
                    "logical_turn_continuation": True,
                    "continuation_sequence": sequence,
                    "turn_baseline_digest": ctx.turn_baseline_digest,
                    "turn_baseline_version": int(
                        (ctx.turn_start_edl or {}).get("version")
                        or ctx.latest_edl()["version"]),
                    "continuation_state": state,
                })
                next_id = worker_db.run(
                    dbx.enqueue_agent_continuation, job["project_id"],
                    job["user_id"], root_id, sequence, next_payload, job["id"], job.get("total_claims"))
                print(f"[agent] recovered root {root_id} after {err_line}; "
                      f"continuing as {next_id}", flush=True)
                return {"status": "continued", "outcome": "in_progress",
                        "billable": False, "root_agent_job_id": root_id,
                        "continued_job_id": next_id,
                        "continuation_sequence": sequence}
            except Exception as checkpoint_error:
                print(f"[agent] exception checkpoint failed: "
                      f"{checkpoint_error}", flush=True)
        # Always stamped: an unstamped reply collapses the studio's version
        # stepper grouping (bounds come from message stamps), so even a
        # failed turn says which state it left the project in.
        if ctx.versions_written:
            fail_v = ctx.versions_written[-1]
        else:
            try:
                fail_v = ctx.latest_edl()["version"]
            except Exception:
                fail_v = None
        worker_db.run(dbx.add_message, session_id, "assistant",
                      (_user_facing_failure(e) +
                       " All configured editing providers and recovery "
                       "passes were exhausted; any saved edit versions "
                       "remain intact."),
                      ({"edl_version": fail_v} if fail_v is not None
                       else None))
        raise
    finally:
        llm.set_recorder(None)
        # Worker threads are reused across jobs — a plan left on this thread
        # would give the NEXT user's turn this user's vision provider.
        llm.clear_turn_plan()
        claude_trial.deactivate(_llm_recorder)
        shutil.rmtree(workdir, ignore_errors=True)


def _probe_paid_lane(worker_db, job):
    """Paid editing is off on an Anthropic refusal: probe now, not in 3 h.

    P0 #60 (9 Nov 2026): the wallet ran dry and only the 3-hourly probe
    could reopen paid editing, so a subscriber stayed blocked for hours
    after a top-up. At most one request every 5 minutes across the fleet
    makes one minimal call (claude_credit.claim_on_demand_probe); a success
    records the probe, clears this process's refusal latch and lets this
    request run. True when paid editing is open now. Never raises."""
    try:
        import claude_credit
        plan = worker_db.run(claude_credit.claim_on_demand_probe)
        if not plan:
            return False
        ok, error = claude_lane.probe()
        worker_db.run(claude_credit.after_probe, plan, ok, "" if ok else error)
        print(f"[agent] job {job.get('id')}: on-demand Claude credit probe "
              f"{'succeeded' if ok else 'refused'}", flush=True)
        if not ok:
            return False
        claude_lane.reopen()
        claude_trial.reset_flag_cache()
        return claude_credit.paid_available(
            claude_trial.credit_status(worker_db))
    except Exception as exc:  # noqa: BLE001 - lanes as today on any doubt
        print(f"[agent] job {job.get('id')}: on-demand credit probe failed "
              f"({str(exc)[:160]})", flush=True)
        return False


def _claude_paid_lane(worker_db, job, subscribed, plan, payload,
                      trialing=False, govern=False):
    """A funded paid Claude primary, independent of the trial cutoff.

    Trial budget cutoffs do not disable this paid route. Actual provider
    billing/auth refusals still apply. Never raises.
    """
    if not subscribed:
        return None
    try:
        import claude_plans
        flag = worker_db.run(claude_plans.read_flag)
        if not (flag["on"] or int(job.get("user_id") or 0)
                in flag["test_user_ids"]) or not flag["claude_lane"]:
            return None
        import claude_credit
        if not claude_credit.paid_available(claude_trial.credit_status(worker_db)):
            if not _probe_paid_lane(worker_db, job):
                return None
        if not claude_lane.available():
            return None
        # 4 Nov: subscribers keep the funded Anthropic route, including
        # older accounts. Cohort checks still own feature entitlements;
        # they must not send an entitled subscriber to an empty wallet.
        model = claude_plans.lane_model(flag, plan)
        # An edit-rung model (an OpenAI model with Haiku behind every call)
        # charges the customer's credits at the fallback's card: the price
        # of the edit is what it was before the switch (14 Nov 2026).
        credit_model = (claude_plans.contracted_model(plan)
                        if flag["credit_parity"] else
                        edit_rung.fallback_model()
                        if edit_rung.is_rung_model(model) else None)
        route = {"lane": claude_lane.lane(model, name="claude_paid"),
                 "credit_model": credit_model,
                 "credit_aliases": ({model: credit_model} if credit_model
                                    else {})}
        if govern:
            # An editing request (not a Shorts helper lane): the governor.
            _apply_model_budget(worker_db, job, route, model, subscribed,
                                trialing, payload, plan)
        return route
    except Exception as exc:  # noqa: BLE001 - today's lanes on any doubt
        print(f"[agent] job {job.get('id')}: new-subscriber lane lookup "
              f"failed ({str(exc)[:160]}); contracted lanes", flush=True)
        return None


def _apply_model_budget(worker_db, job, route, plan_model, subscribed,
                        trialing, payload, plan):
    """Reserve the wallet estimate and persist the model in one transaction."""
    try:
        import model_budget
        payload = payload if isinstance(payload, dict) else {}
        root = int(payload.get("root_agent_job_id") or job.get("id") or 0)
        # A continuation decides again at its slice boundary from what the
        # request has really spent (model_budget.reconsider): it keeps its
        # model while the next slice fits, else continues a rung cheaper.
        def reserve(conn):
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('valmera.model_budget'))")
            decision = model_budget.reconsider(
                conn, job.get("user_id"), plan_model, payload.get("model_budget"),
                root, job.get("project_id"), payload.get("continuation_state"))
            if decision is None:
                decision = model_budget.decide(conn, job.get("user_id"), plan_model,
                                               bool(subscribed) and not trialing,
                                               job.get("project_id"), root, plan=plan)
            decision = dict(decision, root=root)
            _stamp_model_budget(conn, job.get("id"), decision)
            return decision

        decision = worker_db.run(reserve)
        if not isinstance(decision, dict) or not decision.get("model"):
            return route
        model = str(decision["model"])
        route["model_budget"] = decision
        if decision.get("upgraded") and model != plan_model \
                and claude_lane.is_claude_model(model):
            helper = route["lane"]
            route["lane"] = claude_lane.lane(model, name="claude_paid")
            route["helper_lane"] = helper
        else:
            decision["model"] = plan_model
            decision["upgraded"] = False
        # Continuations copy the payload: the request keeps its model. The
        # row is stamped too, so a slice resumed after a worker death keeps
        # it and admin sees the decision on the job.
        payload["model_budget"] = decision
        if job.get("payload") is not payload and isinstance(job, dict):
            job["payload"] = payload
        print(f"[agent] job {job.get('id')}: model budget -> {model} "
              f"({decision.get('reason')}; allowance "
              f"{decision.get('allowance_usd')}, spent today "
              f"{decision.get('spent_today_usd')})", flush=True)
    except Exception as exc:  # noqa: BLE001 - the plan's model
        print(f"[agent] job {job.get('id')}: model budget skipped "
              f"({type(exc).__name__}: {str(exc)[:160]}); plan model",
              flush=True)
    return route


def _show_credit_estimate(conn, session_id, job_id, notice):
    """Post the estimate before editing, once even if a worker restarts."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs SET payload = payload || '{"estimate_shown":true}'::jsonb
                        WHERE id = %s AND NOT (payload ? 'estimate_shown') RETURNING id""",
                    (job_id,))
        if cur.fetchone():
            dbx.add_message(conn, session_id, "assistant", notice,
                            {"kind": "credit_estimate", "job_id": job_id})


def _stamp_model_budget(conn, job_id, decision):
    """The request's model decision on its job row (payload.model_budget)."""
    if not job_id:
        return
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                          SET payload = COALESCE(payload, '{}'::jsonb)
                                        || jsonb_build_object('model_budget',
                                                              %s::jsonb)
                        WHERE id = %s""",
                    (json.dumps(decision, default=str), int(job_id)))


# The outcome of a request that ended on a question to the user (ask_user).
AWAITING_USER = "awaiting_user"


def _insert_after_lead(reply, line):
    """The reply with ``line`` as its second sentence (after the lead that
    says what changed), on the reply's first paragraph."""
    text = str(reply or "").strip()
    if not text:
        return line
    head, sep, tail = text.partition("\n\n")
    m = re.search(r"(?<=[.!?])\s+", head)
    if m:
        head = head[:m.start()] + " " + line + head[m.start():]
    else:
        head = head + " " + line
    return head + (sep + tail if sep else "")


def _single_shot_design(ctx, user_text):
    """Once per request on the Claude lanes (the trial, new subscribers):
    a single-shot clip asked to look cinematic gets a designed open, middle
    and close (single_shot_design) right before its first preview. Returns
    the line for the render result, '' when nothing was added. Never
    raises: the render goes ahead as asked."""
    if getattr(ctx, "single_shot_done", False):
        return ""
    if getattr(ctx, "claude_trial", None) is None \
            and getattr(ctx, "claude_paid", None) is None:
        return ""
    ctx.single_shot_done = True
    try:
        import single_shot_design
        if not single_shot_design.asks_for_it(user_text):
            return ""
        note = single_shot_design.apply(
            ctx, user_text, lambda n, a: agent_tools.execute(ctx, n, a))
        if note:
            print(f"[single_shot] job {(getattr(ctx, 'job', None) or {}).get('id')}: "
                  f"{note.strip()[:240]}", flush=True)
        return note
    except Exception as exc:  # noqa: BLE001 - the render goes ahead
        print(f"[single_shot] skipped: {type(exc).__name__}: {exc}",
              flush=True)
        return ""


def _planner_call_usd(planner, prompt_tokens):
    """Upper estimate of one uncached planning call on ``planner``: the
    whole prompt written to the cache plus CLAUDE_TRIAL_PLANNER_OUTPUT_TOKENS
    of output. None when the model has no rate card."""
    rates = model_prices.MODEL_PRICES.get(model_prices.normalize(planner))
    if not rates:
        return None
    write = rates.get("cache_write_in", rates["in"])
    return (max(0, int(prompt_tokens)) * write
            + config.CLAUDE_TRIAL_PLANNER_OUTPUT_TOKENS * rates["out"]) / 1e6


def _trial_planner_step(ctx, model, iteration, step_effort,
                        prompt_tokens=None):
    """(model to call, effort) for one agent step. On the free trial's
    Claude lane with its planner on (claude_trial Scope.planner_model):
    iteration 0, the planning call, runs on the planner at planner_effort;
    every later step on the lane model at executor_effort. Any other lane,
    a non-Claude model, or the planner off: (model, step_effort) unchanged.
    Thinking blocks are never replayed by claude_lane, so a model switch
    between steps is legal; each call is priced by the model it ran on.
    ``prompt_tokens`` (the planning call's estimated prompt) keeps the
    planner off when that one call could not leave the account
    CLAUDE_TRIAL_PLANNER_RESERVE_USD for the steps that make the edit."""
    scope = getattr(ctx, "claude_trial", None)
    if scope is None or not (claude_lane.is_claude_model(model) or edit_rung.is_rung_model(model)):
        return model, step_effort
    planner = getattr(scope, "planner_model", None)
    if not planner or not claude_lane.is_claude_model(planner):
        return model, step_effort
    try:
        left = float(scope.remaining_usd)
    except (AttributeError, TypeError, ValueError):
        left = None
    if left is not None and left < config.CLAUDE_TRIAL_PLANNER_MIN_LEFT_USD \
            and not getattr(scope, "planner_used", False):
        # An uncached Opus planning call costs about $0.11-0.14 (replays,
        # 31 Oct): with less than this left, the request plans on the lane
        # model so the rest of the trial buys more requests, not one.
        return model, step_effort
    if iteration == 0 and left is not None and prompt_tokens is not None:
        # P0 #60 (31 Oct, project 5291): a 14-minute gaming video's planning
        # prompt was 107k tokens, so the one Opus call cost $0.66 against
        # $0.36 left of a $0.40 cap: the trial ended with nothing made.
        cost = _planner_call_usd(planner, prompt_tokens)
        if cost is not None \
                and cost + config.CLAUDE_TRIAL_PLANNER_RESERVE_USD > left:
            return model, step_effort
    if iteration == 0:
        scope.planner_used = True
        return planner, (getattr(scope, "planner_effort", None)
                         or step_effort)
    return model, (getattr(scope, "executor_effort", None) or step_effort)


def _trial_lane(ctx):
    """The free trial's Claude lane (claude_trial ACTIVE). Grandfathered
    subscribers and new subscribers on the Claude lane are never on it."""
    return getattr(ctx, "claude_trial", None) is not None


def _prepared_trial(ctx):
    """A trial turn whose main work code already did (trial_turn.prepare)."""
    return _trial_lane(ctx) and bool(getattr(ctx, "trial_prep", None))


def _tighten_checkpoint(ctx):
    """Q5 (30 Oct): a long-form trial request's prepared state, carried to
    the request's next slice ({} on every other turn): a second slice without
    it re-rendered the 3-minute program as a 480p draft."""
    prep = getattr(ctx, "trial_prep", None) or {}
    if not _trial_lane(ctx) or prep.get("intent") != "tighten":
        return {}
    return {"trial_prep_intent": "tighten",
            # the prepared note (what the video now is: landscape 16:9,
            # about N minutes; reply with that, never review notes) goes
            # with it: a second slice without it called the cut "vertical"
            # and listed open picture-QC items
            "trial_prep_note": str(prep.get("note") or "")[:4000]}


def _tighten_continue_note(cont):
    """The long-form trial request's prepared note, again on its next slice
    ("" for every other continuation)."""
    if (cont or {}).get("trial_prep_intent") != "tighten":
        return ""
    return str((cont or {}).get("trial_prep_note") or "")


def _restore_tighten(ctx, cont):
    """The next slice of a long-form trial request keeps its prepared note
    and its 720p approval renders."""
    if not _trial_lane(ctx) or getattr(ctx, "trial_prep", None) or \
            (cont or {}).get("trial_prep_intent") != "tighten":
        return False
    ctx.trial_prep = {"intent": "tighten", "whole": False, "applied": [],
                      "s": 0.0, "restored": True,
                      "note": str((cont or {}).get("trial_prep_note") or "")}
    ctx.second_opinions_off = True
    # its renders stay the 720p approval render the user watches
    # (longform.tighten sets it on the first slice; a later slice delivered
    # a 480p draft)
    ctx.approval_previews = True
    return True


# ------------------------------------------------------------------ the ask ledger (lane E, 12 Nov)
# score/asks.py: one model call lists each ask and how to check it, routes the request (the
# Director on the full upload, a Patch on named items, or this loop), and before the reply checks
# every ask on the rendered film. Checks cover typed requests by default; routing is opt-in.

# Writes whose input is an id from a saved search, and the search that makes it.
_SAVED_RESULT_SOURCES = {"place_search_result": "search_stock", "add_stock_media": "search_stock"}


def _next_ask_write(ctx):
    """The remaining creative work, at each open ask's own write, with measured targets.

    An ask still open on the checked film keeps driving its own write on every new version until it
    is met: a tool that already ran this request is no reason to stop sending the ask back to it
    (p5756, gate R2: cut_range, add_zoom and punch_in_on_emphasis had run once, so nothing was
    dispatched again and the job ended with the cut, zoom and pacing asks open). Each ask is
    dispatched once per film version, with the places its write still has work (ask_targets). An
    unasked-harm row whose fix is replace drives a replacement placement the same way (p5591: "replace
    at 19.9 s" was found and never acted on)."""
    ledger = getattr(ctx, "ask_ledger", None) or {}
    attempted = {r.get("tool") for r in getattr(ctx, "turn_tool_outcomes", [])}
    offered = ledger.setdefault("dispatched_asks", [])
    verdict = getattr(ctx, "ask_verdict", None) or {}
    states = {r.get("id"): r.get("state") for r in verdict.get("asks") or []}
    seen = {r.get("id"): r.get("seen") for r in verdict.get("asks") or []}
    try:
        row = ctx.latest_edl()
        version, edl = row.get("version"), row.get("json") or {}
    except Exception:  # noqa: BLE001 - no film yet: the plain dispatch
        version, edl = None, {}
    lines = []
    track = None
    for ask in ledger.get("asks") or []:
        name = ask.get("write_tool")
        if ask.get("how") == "reply":
            # The reply meets it (proposals, a description, an answer). p5737 (gate 1128): "propose
            # supporting visuals with source, subject, action, look and timing" carried
            # write_tool add_overlay, and this note sent the editor to lay stock over the film
            # instead of writing the proposals.
            continue
        if name not in agent_tools.WRITE_TOOLS or states.get(ask["id"]) == "done":
            continue
        checked_open = states.get(ask["id"]) in _asks_module().OPEN_STATES
        key = f"{ask['id']}@v{version}"
        if key in offered or ask["id"] in offered:
            continue
        if name in attempted and not checked_open:
            continue
        offered.append(key)
        targets = ""
        if edl and ask_targets.lanes(ask):
            if track is None:
                track = ask_targets._track(ctx) or False
            targets = ask_targets.note(ctx, ask, edl, track=track)
        still = f" The checked film: {seen[ask['id']]}" if checked_open and seen.get(ask["id"]) else ""
        source = _SAVED_RESULT_SOURCES.get(name)
        if source and source not in attempted and "research_broll" not in attempted:
            # p5591 (gate 1128): the note named place_search_result on a turn that had run no
            # search, and the editor passed five invented ids. The ids come from a search.
            lines.append(f"Build this outstanding part next: {ask['want']}.{still} Run {source} for it, then "
                         f"{name} with an id exactly as those results list it, with the actual timing."
                         + (" " + targets if targets else ""))
        else:
            lines.append(f"Build this outstanding part next: {ask['want']}.{still} Use {name} "
                         "with the actual content and timing." + (" " + targets if targets else ""))
    lines += _replacement_writes(ctx, ledger, verdict, version, offered, edl)
    if not lines:
        return ""
    return "\n".join(lines) + "\nCombine independent writes before rendering the updated film."


def _asks_module():
    from score import asks
    return asks


def _replacement_writes(ctx, ledger, verdict, version, offered, edl):
    """A replace finding on the checked film, as a placement to make: the picture to take out, what
    must replace it (the open picture asks' wants) and the pixel-checked candidates already found for
    them (required_broll.supply), so a better-matching picture goes in its window."""
    rows = [r for r in (verdict or {}).get("unasked") or [] if r.get("fix") == "replace"]
    if not rows:
        return []
    states = {r.get("id"): r.get("state") for r in (verdict or {}).get("asks") or []}
    wants = [a["want"] for a in ledger.get("asks") or []
             if states.get(a["id"]) in _asks_module().OPEN_STATES and a.get("how") != "reply"]
    placed = {str(i.get("asset_key") or "") for lane in ("overlays", "inserts") for i in edl.get(lane) or []
              if isinstance(i, dict)}
    placed |= {str(((i.get("source") or {}) if isinstance(i, dict) else {}).get("asset_key") or "")
               for i in edl.get("fx") or []}
    candidates = []
    for p in ledger.get("required_pictures") or []:
        for cid in p.get("candidates") or []:
            hit = (getattr(ctx, "stock_results", None) or {}).get(cid) or {}
            if str(hit.get("asset_key") or hit.get("storage_key") or "") not in placed:
                candidates.append(cid)
    out = []
    for r in rows:
        key = f"replace@{r.get('at_s')}@v{version}"
        if key in offered:
            continue
        offered.append(key)
        items = ", ".join(r.get("items") or []) or "the picture there"
        out.append(f"Replace the picture at {float(r.get('at_s') or 0):.1f} s ({items}): {r.get('what')}. "
                   + (f"It must show: {'; '.join(wants)}. " if wants else "")
                   + (f"Pixel-checked candidates already found: {', '.join(candidates[:6])} "
                      "(place_search_result with one of these ids, over the same window). "
                      if candidates else
                      "Find a better match with source_broll (licensed archives, Wikimedia included) or "
                      "search_stock and place it over the same window. ")
                   + f"Then take out {items}.")
    return out


def _typed_asks_start(ctx, worker_db, job, session_id, user_message, cont):
    """The ledger, and the route it picks, before the loop. Returns the editor's note. A slice
    resumed after a boundary carries its ledger; nothing here runs twice. Never raises."""
    ctx.ask_ledger = None
    ctx.ask_verdict = None
    cont = cont or {}
    ctx.ask_check_required = cont.get("ask_check_required", False)
    if isinstance(cont.get("ask_ledger"), dict):
        ctx.ask_ledger = cont["ask_ledger"]
        ctx.ask_verdict = cont.get("ask_verdict")
        ctx.ask_model = (ctx.ask_ledger.get("cfg") or {}).get("model")
        ctx.ask_check_required = (ctx.ask_ledger.get("cfg") or {}).get("check", True)
        return ctx.ask_ledger.pop("resume_write", "")
    if cont:
        return ""
    try:
        from score import asks
        cfg = asks.read(worker_db)
        if not asks.admitted(cfg, job.get("user_id")):
            return ""
        ctx.ask_model = cfg.get("model")
        request = quality_verifier.request_text_for(ctx)
        if not str(request or "").strip():
            return ""
        ctx.ask_check_required = cfg.get("check", True)
        ledger = asks.build(ctx, request, getattr(ctx, "request_contract_history", None))
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - no ledger: today's loop, as before
        print(f"[asks] job {job.get('id')}: no ledger: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
        return ""
    ledger["cfg"] = {k: cfg.get(k) for k in ("check", "model", "check_model")}
    ctx.ask_ledger = ledger
    names = {a.get("write_tool") for a in ledger.get("asks") or []}
    ctx._loaded_tool_names = set(getattr(ctx, "_loaded_tool_names", ())) | (
        names & agent_tools.WRITE_TOOLS)
    if not ledger["asks"]:
        return ""
    import required_broll
    try:
        required_broll.record(ctx, ledger, request)
    except Exception as exc:
        ledger['picture_manifest_error'] = type(exc).__name__
        print(f"[asks] picture obligations unavailable: {type(exc).__name__}", flush=True)
    done_by = None
    reset_note = _typed_start_from_upload(ctx, ledger, job)
    dropped_note = _typed_drop_preview_layers(ctx, ledger, job)
    if dropped_note:
        reset_note = (reset_note + "\n" + dropped_note) if reset_note else dropped_note
    on_first_cut = (getattr(ctx, "request_edit_origin", None) or {}).get("made_by") == "automatic_first_cut"
    if ledger["route"] == "film" and cfg["director"] and not (
            on_first_cut and ledger["start"] == "current"):
        got = asks.direct_film(ctx, worker_db, job, session_id, cfg)
        ledger["routed"] = {"to": "director", **{k: got.get(k) for k in ("version", "fell", "applied", "s")}}
        if got.get("version"):
            done_by = (f"The Director already made the whole film from the full upload as EDL "
                       f"v{got['version']} ({', '.join(got.get('applied') or [])}). Build on it: do any ask it "
                       "left, render, look, and reply. Don't rebuild it.")
        else:
            done_by = ("Asks of kind film are about the customer's whole upload: work from the full "
                       "upload, not from an automatic first cut.")
            if cfg.get("pass", True) and asks.pass_asks(ledger["asks"]):
                # The Director could not take it (a long source, photos only): the whole-film part
                # of the request still gets a route that does all of it, not the loop's first minute.
                done_by = _typed_pass(ctx, ledger, cfg, job) + "\n" + done_by
    elif ledger["route"] == "pass" and cfg.get("pass", True):
        ledger["routed"] = {"to": "pass"}
        done_by = _typed_pass(ctx, ledger, cfg, job)
    elif ledger["route"] == "patch" and cfg["patch"]:
        from score import patch
        got = patch.run(ctx, ledger, quality_verifier.request_text_for(ctx))
        ledger["routed"] = {"to": "patch", **{k: got.get(k) for k in ("version", "fell", "applied", "usage")}}
        if got.get("version"):
            done_by = (f"A Patch already made the change as EDL v{got['version']}: "
                       f"{'; '.join(got.get('applied') or [])}. Render it, look, and reply; change more "
                       "only where an ask is still not met.")
    else:
        ledger["routed"] = {"to": "loop"}
    print(f"[asks] job {job.get('id')}: {len(ledger['asks'])} ask(s), route {ledger['route']} -> "
          f"{json.dumps(ledger.get('routed'), default=str)[:240]}", flush=True)
    if ledger.get("source_turn") and ledger["route"] != "reply":
        current = ctx.latest_edl()["json"]
        if not current.get("source_rotation"):
            keep_canvas = ledger.get("keep_source_canvas", False)
            ratio = "source" if keep_canvas else (current.get("frame") or {}).get("ratio", "source")
            try:
                landed = agent_tools.set_frame(ctx, ratio, mode="pad_blur", rotation=ledger["source_turn"],
                                               keep_source_canvas=keep_canvas)
            except dbx.JobLeaseLost:
                raise
            except Exception as exc:
                landed = (f"The orientation write needs a retry ({type(exc).__name__}). Use set_frame "
                          f"with rotation={ledger['source_turn']}, ratio={ratio}, mode=pad_blur, "
                          f"keep_source_canvas={keep_canvas}.")
            done_by = (done_by or "") + "\nSource orientation: " + str(landed)
    if ledger["route"] != "reply":
        try:
            current = ctx.latest_edl()
            framed = _named_ratio_frame(ctx, ledger, {"asks": [{"id": a["id"], "state": "not_done"}
                                                              for a in ledger["asks"]]}, current)
        except dbx.JobLeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001 - the check measures the frame again on the render
            framed = ""
            print(f"[asks] named frame at start: {type(exc).__name__}", flush=True)
        if framed:
            done_by = (done_by or "") + "\n" + framed
    if reset_note:
        done_by = reset_note + ("\n" + done_by if done_by else "")
    kept = _typed_keep_whole(ctx, ledger, job, request)
    if kept:
        done_by = (done_by + "\n" + kept) if done_by else kept
    import required_broll
    supplied = required_broll.supply(ctx, ledger)
    if supplied:
        done_by = (done_by or "") + supplied
    return asks.editor_note(ledger, done_by)


def _typed_drop_preview_layers(ctx, ledger, job):
    """A new brief that remakes the film from the customer's footage starts from that footage: the
    items the ledger's model named in drop_items (an earlier preview, sample or stand-in the brief
    does not extend) are taken out before the editor starts (p5737, gate R2: request 1's
    representative Pexels eye close-up stayed at 2.9-5.7 s of request 2's fireworks music video).
    Returns a line for the editor, "" when nothing was named. Never raises."""
    ids = list(ledger.get("drop_items") or [])
    if not ids:
        return ""
    try:
        from score import patch
        row = ctx.latest_edl()
        new, applied, _refused = patch.apply_ops(row["json"], [{"item": i, "remove": True} for i in ids])
        if not applied:
            return ""
        res = str(ctx.write_edl(new, "new brief starts from the customer's footage: took out "
                                + ", ".join(applied)))
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - the editor still sees the ids to take out
        print(f"[asks] job {job.get('id')}: earlier preview layers not taken out: {type(exc).__name__}", flush=True)
        return ("This new brief makes the film anew from the customer's footage; take out the earlier "
                "preview items " + ", ".join(ids) + ".")
    print(f"[asks] job {job.get('id')}: new brief, earlier preview layers out: {', '.join(applied)}", flush=True)
    return ("This new brief makes the film anew from the customer's footage: the earlier preview items "
            + ", ".join(ids) + f" are out ({res[:120]}). Build the film from their footage.")


def _typed_keep_whole(ctx, ledger, job, request):
    """After the route: faces stay whole (every camera move that cuts a measured head is refitted or
    taken out, measured on the index's faces with the renderer's own camera math) and names in the
    captions are spelled as the customer and the frames spell them. Never raises."""
    from score import asks
    notes = []
    try:
        row = ctx.latest_edl()
        new, said = asks.fit_faces(row["json"], getattr(ctx, "index", None) or {})
        if new is not None and said:
            result = str(ctx.write_edl(new, "faces kept whole: " + "; ".join(said)[:240]))
            if result.startswith("EDL v"):
                ledger["faces"] = said[:20]
                notes.append(f"Camera moves that cut a face were fixed ({len(said)}): " + "; ".join(said[:8])
                             + ". Keep faces whole: no move that crops a head.")
            else:
                print(f"[asks] job {job.get('id')}: faces not refitted: {result[:160]}", flush=True)
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[asks] job {job.get('id')}: faces not measured: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
    names = asks.fix_names(ctx, ledger, request, getattr(ctx, "request_contract_history", None))
    if names:
        notes.append(names)
    return "\n".join(notes)


def _typed_start_from_upload(ctx, ledger, job):
    """The ledger model read the request as being about the upload while the current film is the
    automatic first cut nobody has built on (p5624, 12 Nov replay: "work only on the first news story
    ... keep my narration and the 16:9 format" ran on the product's 52 s vertical cut of a 15 min show,
    and nothing could be done). The edit starts again from the full upload, as one version, before
    any route runs. Set logic on the model's field and the stored origin; never raises."""
    origin = getattr(ctx, "request_edit_origin", None) or {}
    if ledger.get("start") != "upload" or origin.get("made_by") != "automatic_first_cut":
        return ""
    if int(origin.get("customer_requests_since") or 0) > 0 or not getattr(ctx, "has_main_video", False):
        return ""
    try:
        row = ctx.latest_edl()
        before, current = row["version"], row["json"] or {}
        duration = float(getattr(ctx, "duration", 0) or 0)
        added = _first_cut_additions(current, duration)
        if _first_cut_holds_upload(current, duration):
            # EDIT-CORE 17 Nov (p5717 gate): a first cut that already plays the whole upload (a music
            # video kept whole, reframed to 9:16, 7 sound effects) was reset to the bare upload, and the
            # frame and the sound effects were lost with nothing gained. The request runs on it as it is.
            kept = sum(max(0.0, float(b) - float(a)) for a, b in current.get("keep") or [])
            ledger["reset"] = {"from": before, "to": None, "held": True}
            print(f"[asks] job {job.get('id')}: the first cut v{before} already plays the full upload; "
                  "the request runs on it", flush=True)
            return (f"The current film is the automatic first cut (v{before}), and it already plays the whole "
                    f"upload ({kept:.1f} s of {duration:.1f} s)" + (f", with {added}" if added else "")
                    + ". This request is about the upload, so it runs on this film: keep what the first cut "
                    "added unless the request changes it, and say in the reply that you edited their full video.")
        fresh, carried, dropped = _upload_carrying_first_cut(
            current, duration, keep_frame=ledger.get("frame") != "upload")
        result = str(ctx.write_edl(fresh, "start again from the full upload" + (
            ", carrying the first cut's " + "; ".join(carried) if carried else "")))
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - the routes run on the current film, as before
        print(f"[asks] job {job.get('id')}: start from the upload skipped: {str(exc)[:160]}", flush=True)
        return ""
    if not result.startswith("EDL v"):
        return ""
    ledger["reset"] = {"from": before, "to": (getattr(ctx, "versions_written", None) or [None])[-1]}
    print(f"[asks] job {job.get('id')}: started from the full upload (v{before} was the automatic first cut)", flush=True)
    return (f"The current film was the automatic first cut (v{before}), and this request is about the upload: "
            f"the edit now starts from the full upload as EDL v{ledger['reset']['to']}"
            + (f", carrying the first cut's {'; '.join(carried)}" if carried else "")
            + (f". Not carried (they belonged to the first cut's selection): {'; '.join(dropped)}" if dropped else "")
            + ". Work on that; say in the reply that you edited their full video and name what the first "
            "cut had that this film no longer has.")


# The first cut "holds the upload" when what it leaves out is at most a breath inside and a measured
# head or tail (the screen review's black end, a slate): 2.5 s, or 5% of a long upload.
UPLOAD_HELD_INSIDE_S = 0.5
UPLOAD_HELD_ENDS_S = 2.5
UPLOAD_HELD_ENDS_SHARE = 0.05


def _first_cut_holds_upload(edl, duration):
    """True when the keep plays the upload's content in source order with nothing but a breath cut
    inside it and a short head or tail left out. Measured on the keep; never raises."""
    try:
        spans = [(float(a), float(b)) for a, b in (edl or {}).get("keep") or []]
        if not spans or duration <= 0:
            return False
        if any(spans[i][0] < spans[i - 1][1] - 1e-3 for i in range(1, len(spans))):
            return False                     # reordered: a montage, not the upload
        inside = sum(max(0.0, spans[i][0] - spans[i - 1][1]) for i in range(1, len(spans)))
        ends = spans[0][0] + max(0.0, duration - spans[-1][1])
        return inside <= UPLOAD_HELD_INSIDE_S and \
            ends <= max(UPLOAD_HELD_ENDS_S, UPLOAD_HELD_ENDS_SHARE * duration)
    except (TypeError, ValueError, IndexError):
        return False


def _first_cut_additions(edl, duration):
    """What the first cut put on the upload, measured from the EDL diff, in plain words ("" when none)."""
    try:
        import schemas
        changes = [c for c in reply_grounding.edl_changes(schemas.default_edl(duration), edl or {})
                   if c.get("layer") != "cuts"] if duration > 0 else []
        return reply_grounding.change_list_text(changes) if changes else ""
    except Exception:  # noqa: BLE001 - information only
        return ""


def _upload_carrying_first_cut(edl, duration, keep_frame=True):
    """(fresh EDL of the full upload, carried, dropped): the frame (its follow keys are on the source
    clock; keep_frame False, the ledger's frame=upload, leaves the upload's own shape, #1837), the
    caption style and the mastering carry as they are; a sound effect moves to the source
    moment it sat on, so it lands on the same picture in the full upload; a zoom that spanned the whole
    first cut spans the whole upload. What belonged to the first cut's own selection (titles on its
    first seconds, a zoom inside one of its moments) is named in ``dropped``."""
    import copy
    import schemas
    from timeline import Timeline
    edl = edl or {}
    fresh = schemas.default_edl(duration)
    carried, dropped = [], []
    if edl.get("frame") and keep_frame:
        fresh["frame"] = copy.deepcopy(edl["frame"])
        carried.append(f"{(edl['frame'] or {}).get('ratio') or 'output'} frame")
    elif edl.get("frame"):
        # #1837: a long film of a 16:9 presentation kept the short's 9:16 centre crop and its slides
        # were cut off; this film keeps the upload's own frame.
        dropped.append(f"the first cut's {(edl['frame'] or {}).get('ratio') or 'output'} crop "
                       "(this film keeps the upload's own frame)")
    if isinstance(edl.get("captions"), dict):
        fresh["captions"] = copy.deepcopy(edl["captions"])
        carried.append("caption style")
        if not keep_frame:
            # The first cut placed its captions for its own 9:16 frame (chest height, a track measured on
            # that crop). On the upload's own frame they sit at the bottom, off the slides it keeps visible.
            caps = fresh["captions"]
            caps.pop("placement_track", None)
            if isinstance(caps.get("style"), dict):
                caps["style"].pop("anchor_y", None)
                caps["style"]["position"] = "bottom"
            carried[-1] = "caption style (placed at the bottom of the upload's own frame)"
    if edl.get("master"):
        fresh["master"] = copy.deepcopy(edl["master"])
    try:
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed"))
        program = float(tl.out_duration)
    except Exception:  # noqa: BLE001
        tl, program = None, 0.0
    moved = []
    for item in edl.get("sfx") or []:
        try:
            src = tl.out_to_src(float(item["at"])) if tl is not None else None
        except (KeyError, TypeError, ValueError):
            src = None
        if src is None:
            dropped.append(f"sound effect {item.get('id')}")
            continue
        moved.append(dict(copy.deepcopy(item), at=round(float(src), 2)))
    if moved:
        fresh["sfx"] = moved
        carried.append(f"{len(moved)} sound effect{'s' if len(moved) != 1 else ''} on the same picture moments")
    zooms = []
    for z in ((edl.get("effects") or {}).get("zooms") or []):
        try:
            whole = float(z.get("start") or 0.0) <= 0.05 and float(z.get("end")) >= program - 0.05
        except (TypeError, ValueError):
            whole = False
        if whole and program > 0:
            zooms.append(dict(copy.deepcopy(z), start=0.0, end=round(float(duration), 2)))
        else:
            dropped.append(f"zoom {z.get('id')}")
    if zooms:
        fresh["effects"] = dict(fresh.get("effects") or {}, zooms=zooms)
        carried.append(f"{len(zooms)} whole-film zoom{'s' if len(zooms) != 1 else ''}")
    for layer, word in (("texts", "title"), ("vectors", "graphic"), ("motion", "motion graphic"),
                        ("overlays", "overlay"), ("inserts", "insert"), ("music", "music track")):
        for item in edl.get(layer) or []:
            dropped.append(f"{word} {item.get('id') if isinstance(item, dict) else ''}".strip())
    return fresh, carried, dropped


def _typed_pass(ctx, ledger, cfg, job):
    """score.patch.throughout over the whole film; the editor's note says what it did and left."""
    from score import patch
    request = quality_verifier.request_text_for(ctx)
    got = patch.throughout(ctx, ledger, request, cfg.get("pass_s", 600.0))
    routed = ledger.setdefault("routed", {"to": "pass"})
    routed["pass"] = {k: got.get(k) for k in ("version", "fell", "applied", "units", "of_units", "shots", "s")}
    routed["pass"]["pictures"] = {k: (got.get("pictures") or {}).get(k) for k in ("asked", "placed")}
    routed["pass"]["own"] = {k: (got.get("own") or {}).get(k) for k in ("asked", "placed")}
    routed["pass"]["aims"] = {k: (got.get("aims") or {}).get(k) for k in ("shots", "aimed")}
    why = {}
    for k in (got.get("pictures") or {}).get("kept_off") or []:
        reason = " ".join(str(k.get("why") or "").split())[:70]
        why[reason] = why.get(reason, 0) + 1
    routed["pass"]["kept_off"] = dict(sorted(why.items(), key=lambda kv: -kv[1])[:6])
    routed["pass"]["dropped"] = len(got.get("dropped") or [])
    routed["usage"] = got.get("usage")
    print(f"[asks] job {job.get('id')}: whole-film pass -> {json.dumps(routed['pass'], default=str)[:400]}", flush=True)
    return patch.pass_note(got)


def _asks_checkpoint(ctx):
    return {"ask_ledger": getattr(ctx, "ask_ledger", None),
            "edit_alternatives": getattr(ctx, "edit_alternatives", None),
            "available_still_assets": getattr(ctx, "available_still_assets", None),
            "ask_verdict": getattr(ctx, "ask_verdict", None),
            "ask_check_required": getattr(ctx, "ask_check_required", False)}


def _asks_summary(ctx):
    """The ledger as the message meta keeps it, or None. Never raises."""
    if not getattr(ctx, "ask_ledger", None):
        return None
    try:
        from score import asks
        return asks.summary(ctx.ask_ledger, getattr(ctx, "ask_verdict", None))
    except Exception:  # noqa: BLE001 - a record that can't be written never stops the reply
        return None


def _asks_check(ctx, draft, allow_repair=True):
    """Check every ask on the rendered film. Returns the repair note when one repair is owed and
    allowed, else None; the verdict stays on ctx. Never raises: a check that can't run leaves the
    asks unchecked, and an unchecked edit is never called fulfilled (asks.outcome)."""
    ledger = getattr(ctx, "ask_ledger", None)
    ctx.ask_resume = None
    if not ledger or not ledger.get("asks") or not (ledger.get("cfg") or {}).get("check", True):
        return None
    if ledger.get('picture_manifest_error'):
        # Without subject enumeration, a generic visual pass cannot prove
        # that none of the customer's named pictures were silently dropped.
        ctx.ask_verdict = None
        return None
    from score import asks
    try:
        row = ctx.latest_edl()
    except Exception:  # noqa: BLE001
        return None
    preview = getattr(ctx, "last_preview", None) or {}
    if str(preview.get("edl_version")) != str(row.get("version")):
        # This request rendered nothing of this version (it changed nothing): the version's own
        # earlier preview, when there is one. Never a preview of another version.
        preview = asks.stored_preview(ctx, row.get("version"))
    preview_digest = asks.preview_fingerprint(preview)
    previous = getattr(ctx, "ask_verdict", None) or {}
    same_film = (previous.get("edl_version") == row.get("version")
                 and previous.get("preview_digest") == preview_digest)
    # The whole draft, not its opening: p5737 (gate 1128) wrote its proposals after the first
    # 200 characters, and an unchanged opening reused the verdict of a draft without them.
    draft_digest = hashlib.sha256(str(draft or "").encode("utf-8")).hexdigest()[:16]
    if same_film and previous.get("draft_digest") == draft_digest:
        verdict = previous
    else:
        # Same film as the last check: the asks judged on the film keep their verdict; only the asks
        # that read the reply are asked again (a new draft can answer them).
        fixed = {}
        bound = {a["id"] for a in ledger["asks"] if asks.reply_bound(a)}
        if previous.get("edl_version") is not None and same_film:
            fixed = {r["id"]: r for r in previous.get("asks") or [] if r.get("id") not in bound}
        elif previous.get("edl_version") is not None:
            # A new version: a done ask whose own layers did not change keeps its verdict (p5873,
            # gate R2: the grain ask flipped between done and open while only the grade moved).
            fixed = _carried_rows(ledger, previous, row.get("json"), bound)
        try:
            verdict = asks.check(ctx, ledger, draft, row.get("json"), preview, _turn_change_list(ctx),
                                 **({"fixed": fixed} if fixed else {}))
        except dbx.JobLeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"[asks] check skipped: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
            return None
        verdict["edl_version"] = row.get("version")
        verdict["preview_digest"] = preview_digest
        verdict["draft"] = (draft or "")[:200]
        verdict["draft_digest"] = draft_digest
        if fixed and "unasked" not in verdict:
            verdict["unasked"] = previous.get("unasked") or []
        ledger.setdefault("checks", []).append({"edl_version": row.get("version"), "usage": verdict.get("usage"),
                                                "open": [r["id"] for r in asks.open_asks(verdict)],
                                                "harm": len(asks.harm(verdict))})
        ctx.ask_verdict = verdict
        print(f"[asks] ask check v{row.get('version')}: open={ledger['checks'][-1]['open']}", flush=True)
    if not (asks.open_asks(verdict) or asks.harm(verdict)):
        return None
    if not allow_repair:
        # The slice's time is short, not the request's: the open asks go on in the next slice
        # (durable continuation) instead of the reply shipping with them open.
        ctx.ask_resume = asks.repair_note(ledger, verdict, _length_reading(ctx, ledger, verdict))
        return None
    shaped = _named_ratio_frame(ctx, ledger, verdict, row)
    if shaped:
        ledger["repairs"] = int(ledger.get("repairs") or 0) + 1
        return shaped + "\n" + asks.repair_note(ledger, verdict, _length_reading(ctx, ledger, verdict))
    # The check's framing findings are repaired by the product, not handed
    # back as advice (p5740: "the 9:16 crop cuts off the girl's long hair"
    # went into the reply as a question and the film shipped cropped).
    framed = []
    if str(row.get("version")) not in {str(v) for v in ledger.get("framing_repaired") or []}:
        import frame_fit
        framed = frame_fit.repair_framing(ctx, asks.harm(verdict))
        ledger.setdefault("framing_repaired", []).append(row.get("version"))
    if framed:
        ledger["repairs"] = int(ledger.get("repairs") or 0) + 1
        note = asks.repair_note(ledger, verdict, _length_reading(ctx, ledger, verdict))
        return "\n".join(framed) + "\n" + note
    # No count of repair passes (owner, 16 Nov 2026: a cap that makes the agent give up is a bug; p5873
    # job 138856 replied "I stopped there because the one allowed repair pass has been used"). The turn
    # keeps repairing while each pass changes the film; the turn's real time and credit limits bound it
    # (the caller passes allow_repair=False inside the last 150 s). A pass that changed nothing on the
    # film is the editor's answer to the note: its reply stands and the same note is not sent again.
    mark = [row.get("version"), preview_digest]
    if ledger.get("repair_mark") == mark:
        # The editor answered the check without changing the film. p5993
        # (22 Nov) answered "2 seconds each" with a question and left 0.2 s
        # clips; #1725 (p6125) named the same miss reply after reply and never
        # acted. One follow-up per film state says so plainly; a pass that
        # still changes nothing is its answer and the reply stands.
        if ledger.get("pushed_mark") == mark:
            # Twice answered without a change. An open film ask still has its own write and the
            # places it has work: it goes back to the editor in a fresh slice (durable
            # continuation), once per film state, instead of the reply shipping with it open
            # (p5756, gate R2: the job ended after repair pass 4 with four asks open; p5591: a
            # replace finding at 19.9 s was never acted on).
            if ledger.get("resumed_mark") != mark and _film_work_open(ledger, verdict):
                ledger["resumed_mark"] = mark
                # The fresh slice gets every open ask's write again, with its measured places.
                tag = f"@v{row.get('version')}"
                ledger["dispatched_asks"] = [k for k in ledger.get("dispatched_asks") or []
                                             if not str(k).endswith(tag)]
                nxt = _next_ask_write(ctx)
                ctx.ask_resume = (asks.unmoved_note(ledger, verdict) or "") + ("\n" + nxt if nxt else "")
            return None
        ledger["pushed_mark"] = mark
        note = asks.unmoved_note(ledger, verdict)
        nxt = _next_ask_write(ctx)
        return (note + "\n" + nxt) if note and nxt else (note or nxt or None)
    ledger["repair_mark"] = mark
    ledger["repairs"] = int(ledger.get("repairs") or 0) + 1
    # The check informs the editor's next step; the editor's saved work stands (owner, 16 Nov 2026:
    # no rollback of the model's edit after the turn).
    return asks.repair_note(ledger, verdict, _length_reading(ctx, ledger, verdict))


def _carried_rows(ledger, previous, edl, bound):
    """Done rows of the last check whose ask rests on layers this version left as they were."""
    from score import asks
    layers = previous.get("layers") or {}
    by_id = {a["id"]: a for a in ledger.get("asks") or []}
    out = {}
    for r in previous.get("asks") or []:
        a = by_id.get(r.get("id"))
        if not a or r.get("state") != "done" or a["id"] in bound or not layers.get(a["id"]):
            continue
        if asks.ask_layers(a, edl) == layers[a["id"]]:
            out[a["id"]] = r
    if len(out) >= len(by_id):
        # Everything carried would skip the look for unasked harm on a changed film.
        return {}
    return out


def _film_work_open(ledger, verdict):
    """An open ask the film itself meets (not the reply), or a replace finding on the film."""
    from score import asks
    want = {a["id"]: a for a in ledger.get("asks") or []}
    if any((want.get(r["id"]) or {}).get("how") != "reply" for r in asks.open_asks(verdict)):
        return True
    return any(r.get("fix") == "replace" for r in asks.harm(verdict))


def _named_ratio_frame(ctx, ledger, verdict, row):
    """A frame shape the customer named, made by the frame write when the measured film is not that
    shape (p5756, gate R2: "keep the horizontal 16:9 format" on a 1.93:1 upload; no set_frame was
    dispatched and the reply said 16:9 could not be made). One write per version; "" otherwise."""
    from score import asks
    open_ids = {r["id"] for r in asks.open_asks(verdict)}
    misses = [m for m in asks.ratio_misses(ledger, row.get("json") or {}, getattr(ctx, "index", None),
                                           getattr(ctx, "last_preview", None)
                                           if str((getattr(ctx, "last_preview", None) or {}).get("edl_version"))
                                           == str(row.get("version")) else None)
              if m[0]["id"] in open_ids]
    done = {str(v) for v in ledger.get("ratio_framed") or []}
    if not misses or str(row.get("version")) in done:
        return ""
    ledger.setdefault("ratio_framed", []).append(row.get("version"))
    ask, ratio, size = misses[0]
    current = (row.get("json") or {}).get("frame") or {}
    mode = current.get("mode") if current.get("ratio") == ratio and current.get("mode") else "crop"
    try:
        landed = agent_tools.set_frame(ctx, ratio, mode=mode)
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - the note names the write to make
        landed = f"set_frame(ratio='{ratio}', mode='crop') needs a retry ({type(exc).__name__})"
    print(f"[asks] {ask['id']}: film {size[0]}x{size[1]} is not {ratio}; frame write: {str(landed)[:160]}",
          flush=True)
    return (f"FRAME: {ask['id']} names {ratio} and the rendered film measured {size[0]}x{size[1]}. "
            f"The product made the frame write: {landed}")


def _length_reading(ctx, ledger, verdict):
    """Information for the repair note: the asks the ledger or the check read as keeping the upload's
    whole length, when the film is shorter than the upload. Never raises; "" otherwise."""
    try:
        from score import asks
        ids = asks.length_asks(ledger, verdict)
        source_s = float(getattr(ctx, "duration", 0) or 0)
        if not ids or not getattr(ctx, "has_main_video", False) or source_s <= 0:
            return ""
        keep = ctx.latest_edl()["json"].get("keep") or []
        kept = sum(max(0.0, float(b) - float(a)) for a, b in keep)
    except dbx.JobLeaseLost:
        raise
    except Exception:  # noqa: BLE001
        return ""
    if kept >= source_s - 0.5:
        return ""
    return (f"LENGTH: {', '.join(sorted(ids))} read as keeping the upload's whole length; the film keeps "
            f"{kept:.1f} s of the {source_s:.1f} s upload. restore_range brings back what it should keep.")


def _asks_settle(ctx, final, outcome, *, delivery_summary=False):
    """The reply says what is done and what is not; the outcome is never fulfilled with an ask open."""
    ledger = getattr(ctx, "ask_ledger", None)
    if not ledger or not ledger.get("asks"):
        if getattr(ctx, "ask_check_required", False):
            # No ledger to check against: the editor's saved work stands (never rolled back) and
            # its reply, written from the turn's measured change, goes out as written; the request
            # is recorded as unchecked (partial) for the ops loop, not hedged at the customer.
            import edit_scope
            return edit_scope.disclose(ctx, final), "partial"
        return final, outcome
    from score import asks
    verdict = getattr(ctx, "ask_verdict", None)
    import edit_scope
    try:
        if verdict and str(verdict.get("edl_version")) != str(ctx.latest_edl().get("version")):
            verdict = None
        preview = getattr(ctx, "last_preview", None) or {}
        if (verdict and verdict.get("preview_digest") and
                str(preview.get("edl_version")) == str(verdict.get("edl_version")) and
                asks.preview_fingerprint(preview) != verdict["preview_digest"]):
            verdict = None
    except Exception:  # noqa: BLE001
        verdict = None
    edit_scope.disclose(ctx, final)
    if verdict:
        final = asks.true_reply(ctx, ledger, verdict, final or "",
                                **({"delivery_summary": True} if delivery_summary else {}))
    return final, asks.outcome(ledger, verdict, outcome)


def _outcome_after_reply(outcome, report, honesty):
    """RS_HONESTY_BROLL (31 Oct, ticket #49): an ask the turn did not
    deliver (user 2665: the music and the angle; user 2666: b-roll over 6 s
    of a 15 s "throughout") makes the request partial in the job result, the
    message meta and the review signals (honesty.unmet_asks), never
    fulfilled. ``report`` is trial_reply.finish's."""
    unmet = list((report or {}).get("unmet") or [])
    if not unmet:
        return outcome
    if isinstance(honesty, dict):
        # ahead of the dropped lines: the intake files the first 600
        # characters of the honesty record as the ticket's detail
        dropped = honesty.pop("trial_reply_dropped", None)
        honesty["unmet_asks"] = unmet
        if dropped is not None:
            honesty["trial_reply_dropped"] = dropped
    return "partial" if outcome == "fulfilled" else outcome


def _fresh_turn_yields_to_fleet(model):
    """A fresh turn's first call waits for the fleet's TPM burn to fall
    under the OpenAI org's ceiling. Not on a Claude lane (the trial, new
    subscribers): another provider and organisation, whose limit that burn
    says nothing about; the mid-turn reservation already skips Claude (Q3,
    30 Oct: 100-120 s of a 175-290 s trial turn was this wait). Every OpenAI
    or xAI lane, which is every grandfathered subscriber's, still yields."""
    return not claude_lane.is_claude_model(model)


def _followup_start(ctx, user_message, continuation_state=None,
                    death_resume=False):
    """WAVE_C: the follow-up recipe for a short, vague request on the NEW
    Claude lanes only (the free trial, new subscribers): its note, or ''.
    It names the request, gives the one chain with its defaults and done
    bar, and arms the scope / length guards and the REQUEST CHECK
    (followup_recipes). Never for grandfathered lanes, a continuation, a
    resumed turn, or a turn whose head start already did the work."""
    ctx.followup = None
    if getattr(ctx, "claude_trial", None) is None \
            and getattr(ctx, "claude_paid", None) is None:
        return ""
    if continuation_state or death_resume or getattr(ctx, "trial_prep", None):
        return ""
    if not getattr(ctx, "has_main_video", False):
        return ""
    try:
        st = followup_recipes.start(ctx, (user_message or {}).get("content"))
        if not st:
            return ""
        note = followup_recipes.note(ctx, (user_message or {}).get("content"))
    except Exception as e:  # noqa: BLE001 — the turn runs as before
        print(f"[followup] skipped: {type(e).__name__}: {str(e)[:160]}",
              flush=True)
        ctx.followup = None
        return ""
    metrics = getattr(ctx, "editing_metrics", None)
    if isinstance(metrics, dict):
        metrics["followup"] = {"keys": st["keys"], "start_s": st["start_s"]}
    print(f"[followup] {st['keys']} from {st['start_s']} s", flush=True)
    return "\n" + note if note else ""


_CUT_ASKS = frozenset(("boring", "shorter", "punchier", "ums", "silences"))


def _cut_ask_not_answered(prep, user_message):
    """A generic head start that applied nothing to a request to CUT."""
    if not isinstance(prep, dict) or prep.get("intent") != "generic" \
            or prep.get("applied") or prep.get("whole"):
        return False
    try:
        keys = followup_recipes.classify((user_message or {}).get("content"))
    except Exception:  # noqa: BLE001
        return False
    return bool(set(keys) & _CUT_ASKS)


def _before_first_cut_note(ctx):
    """#861: user 2869 asked for "the video quality to 2k ... sound should be
    the same" while their 2 h 39 min upload was indexing. The product then made
    its automatic first cut (3.8 s, vertical) and the request ran on THAT, so
    the customer got a sharpened 4-second clip. The editor only saw an EDL. A
    stored fact, stated once: which video the words were written about."""
    origin = getattr(ctx, "request_edit_origin", None) or {}
    if not origin.get("request_written_before_first_cut"):
        return ""
    try:
        edl = ctx.latest_edl()["json"]
        kept = round(sum(float(b) - float(a) for a, b in edl.get("keep") or []), 1)
        ratio = (edl.get("frame") or {}).get("ratio") or "source"
    except Exception:  # noqa: BLE001
        kept, ratio = None, "?"
    upload = getattr(ctx, "duration", None)
    size = (f" ({kept}s kept of their {round(float(upload), 1)}s upload, "
            f"frame {ratio})" if kept is not None and upload else "")
    return ("\n[system: the customer sent this request BEFORE the product made "
            "its automatic first cut. The current edit is that first cut"
            + size + "; the customer never asked for it and wrote their "
            "words about the video they uploaded. Apply the request to the "
            "upload as they meant it: if the first cut's trim or reframe is "
            "not part of what they asked, start from their full video "
            "(reset_edit) and then make the change. Say in your reply which "
            "video you edited.]")


def _trial_head_start(ctx, worker_db, session_id, user_message):
    """The trial turn's deterministic head start on a generic first request
    (trial_turn.prepare): '' when there is none. TRIAL LANE ONLY: the
    caller gates on ctx.claude_trial, so grandfathered subscribers and the
    new-subscriber Claude lane never run it. Its steps appear in the
    activity feed like the agent's own and count as this turn's writes; the
    turn's start version stays the First cut's (_run_loop)."""
    if getattr(ctx, "claude_trial", None) is None:
        return ""
    import trial_turn
    try:
        before = int(ctx.latest_edl()["version"])
    except Exception:  # noqa: BLE001
        return ""

    def post(name, args, result):
        _activity(worker_db, session_id, name, args, result,
                  edl_version=(ctx.versions_written[-1]
                               if ctx.versions_written else before))
    try:
        prep = trial_turn.prepare(ctx, worker_db, session_id,
                                  user_message.get("content") or "", post=post)
    except Exception as e:  # noqa: BLE001 — the turn runs as before
        print(f"[trial_turn] head start failed: {type(e).__name__}: "
              f"{str(e)[:200]}", flush=True)
        prep = None
    if not prep:
        return ""
    if _cut_ask_not_answered(prep, user_message):
        # WAVE_C: "cut the boring parts" on a short First cut was answered
        # with "the First cut already answers this request" and nothing was
        # cut. Code wrote nothing here, so the follow-up recipe takes it.
        return ""
    ctx.trial_prep = prep
    ctx.prep_start_version = before
    # no paid second-opinion critics on top of a deterministic build: their
    # notes drove repairs that undid the First cut's craft (see
    # _quality_repair_pushback), and each cost 10-20 s per render
    ctx.second_opinions_off = True
    ctx.editing_metrics["trial_head_start"] = {
        "intent": prep["intent"], "whole": prep["whole"],
        "applied": prep["applied"], "s": prep["s"]}
    note = prep["note"]
    rendered = _trial_prerender(ctx, worker_db, session_id, post)
    if rendered:
        # the head start's preview is already on screen: the model replies
        # (Q8: the model's own render step and its re-cuts cost 40-90 s of
        # a 100 s clean-up turn for no judged gain, Q3/QB)
        note = note.replace(
            " Your job now: render_preview once, look at the result, fix only "
            "a MAJOR defect you can see (a face cut off, a caption over the "
            "face, a fragment at the start or end), then reply in two or three "
            "sentences saying what the video now is.",
            " The preview of this exact version is ALREADY rendered and "
            "playing for the user (" + rendered + "). Do not call "
            "render_preview and do not edit; reply now in two or three short, "
            "warm sentences: what the video now is, where to look (the "
            "player), and one useful next step the user could ask for.")
    return note


def _trial_prerender(ctx, worker_db, session_id, post):
    """Q8: render the prepared trial turn's preview in code, before the
    model's first call. Returns '<seconds> s, <shape>' when the latest
    version's preview is rendered, else '' (the model renders as before).
    Trial lane only (the caller is _trial_head_start)."""
    if not config.CLAUDE_TRIAL_PRERENDER or not _prepared_trial(ctx):
        return ""
    try:
        t0 = time.monotonic()
        result = agent_tools.execute(ctx, "render_preview", {"complete": True})
        post("render_preview", {"complete": True}, result)
        ctx.editing_metrics["trial_prerender_s"] = round(
            time.monotonic() - t0, 2)
        preview = getattr(ctx, "last_preview", None) or {}
        if str(preview.get("edl_version")) != str(ctx.latest_edl()["version"]):
            return ""
        import trial_turn
        shape = trial_turn.shape_words(ctx) or ""
        dur = preview.get("duration_s")
        return (f"{float(dur):.0f} s" if dur else "rendered") + \
            (f", {shape}" if shape else "")
    except Exception as exc:  # noqa: BLE001 — the model renders instead
        print(f"[trial_turn] prerender skipped: {type(exc).__name__}: "
              f"{str(exc)[:160]}", flush=True)
        return ""


def _claude_trial_extras(ctx):
    """Non-LLM generations this logical turn bought (USD)."""
    return (float(getattr(ctx, "gen_extra_cost_usd", 0.0) or 0.0)
            + len(getattr(ctx, "images_generated", None) or [])
            * config.IMAGE_PRICE_USD)


def _claude_trial_settle(ctx, result):
    """End of a trial slice: meter its generations, never charge credits.

    The trial is metered in USD on its own ledger (claude_trial); the credit
    pools of an account that has none are not touched."""
    scope = ctx.claude_trial
    try:
        claude_trial.meter_extras(scope, _claude_trial_extras(ctx))
    except Exception as exc:  # noqa: BLE001 - metering never breaks a reply
        print(f"[claude-trial] extras meter failed: {str(exc)[:160]}",
              flush=True)
    if isinstance(result, dict):
        result["billable"] = False
        result["claude_trial"] = scope.as_dict()


def _trial_lane_refused(ctx, exc):
    return (getattr(ctx, "claude_trial", None) is not None
            and claude_trial.is_lane_refusal(exc))


def _trial_lane_stop(ctx, worker_db, session_id, job, user_message,
                     total_steps, timings, honesty, turn_deadline):
    """Anthropic refused mid-turn (balance, key) or the $1 ran out under a
    critic: deliver what is saved, then the plan cards. Never a raw error."""
    spent = ctx.claude_trial.spent_usd >= ctx.claude_trial.cap_usd - 0.005
    kind = (claude_trial.Decision.EXHAUSTED if spent
            else claude_trial.Decision.UNAVAILABLE)
    return _finalize(
        ctx, worker_db, session_id,
        claude_trial.EXHAUSTED_TEXT if spent else (
            "The free trial editor paused before I could finish — everything "
            "I already did is saved. Pick a plan to keep going on this "
            "project; your request picks up right here."),
        "budget", total_steps, timings, honesty,
        extra_meta=claude_trial.stop_meta(
            kind, (user_message or {}).get("id"),
            {"trial_reason": "provider_refused"}),
        turn_deadline=turn_deadline, job=job)


def feature_upgrade_meta(feature, reason, request_message_id=None,
                         edl_version=None):
    """The card's chat meta as the worker writes it: the Studio renders the
    plans from the account's own card (GET /auth/credits feature_upgrade),
    so no price is copied here."""
    import feature_gate
    extra = {}
    if request_message_id is not None:
        extra["request_message_id"] = int(request_message_id)
    if edl_version is not None:
        extra["edl_version"] = edl_version
    return feature_gate.message_meta(feature, reason, None, **extra)


def _feature_upgrade_stop(ctx, worker_db, job, session_id, user_message, gate,
                          total_steps=0, timings=None, start_version=None):
    """A gated tool call ended this Studio turn: the upgrade card, no
    charge (billable False; a trial turn is never charged credits either)."""
    import feature_gate
    if ctx.versions_written:
        version = ctx.versions_written[-1]
    else:
        version = start_version
        if version is None:
            try:
                version = ctx.latest_edl()["version"]
            except Exception:
                version = None
    print(f"[agent] job {job.get('id')}: {gate.tool} refused — "
          f"{gate.feature} comes with Pro and Max ({gate.reason}); "
          "upgrade card, not charged", flush=True)
    worker_db.run(dbx.add_message, session_id, "assistant",
                  feature_gate.message_text(gate.feature, gate.reason),
                  feature_upgrade_meta(gate.feature, gate.reason,
                                       (user_message or {}).get("id"),
                                       version))
    try:
        worker_db.run(dbx.record_client_event, job.get("user_id"),
                      job.get("project_id"), "feature_upgrade_shown",
                      {"feature": gate.feature, "reason": gate.reason,
                       "surface": "agent_tool", "tool": gate.tool,
                       "origin": "server"})
    except Exception:
        pass
    try:
        _complete_adopted_steers(ctx, worker_db, job)
    except Exception:
        pass
    return {"status": "replied", "steps": total_steps,
            "timings": timings or {}, "outcome": feature_gate.OUTCOME,
            "billable": False, "credits_charged": 0.0,
            "feature_upgrade": gate.feature,
            **({"edl_version": version} if version is not None else {})}


def _claude_trial_stop(worker_db, ctx, job, session_id, user_message,
                       decision, text=None):
    """A trial turn that cannot start: the plan cards, with the facts."""
    kind = decision.kind
    if text is None:
        text = (claude_trial.EXHAUSTED_BEFORE_TEXT
                if kind == claude_trial.Decision.EXHAUSTED
                else claude_trial.UNAVAILABLE_TEXT)
    print(f"[agent] job {job.get('id')}: Claude trial {kind} "
          f"({decision.reason}) — plan cards, no model call", flush=True)
    try:
        version = ctx.latest_edl()["version"]
    except Exception:
        version = None
    meta = claude_trial.stop_meta(
        kind, (user_message or {}).get("id"),
        {"trial_reason": str(decision.reason)[:120],
         **({"edl_version": version} if version is not None else {})})
    worker_db.run(dbx.add_message, session_id, "assistant", text, meta)
    return {"status": "budget", "steps": 0, "timings": {},
            "outcome": "blocked", "billable": False,
            "claude_trial": {"decision": kind,
                             "reason": str(decision.reason)[:120]}}


def _no_editing_lane_stop(worker_db, ctx, job, session_id, user_message,
                          subscribed):
    """A turn no permitted model can run (the Claude lane is closed for it and
    OpenAI may not edit). An account without a plan gets the plan cards; a
    subscriber is told plainly, uncharged, that the fault is ours."""
    if not subscribed:
        return _claude_trial_stop(
            worker_db, ctx, job, session_id, user_message,
            claude_trial.Decision(claude_trial.Decision.UNAVAILABLE,
                                  reason="no_editing_lane"))
    print(f"[agent] job {job.get('id')}: no editing lane for a subscriber "
          "(the Claude lane is closed, OpenAI may not edit)", flush=True)
    try:
        version = ctx.latest_edl()["version"]
    except Exception:
        version = None
    worker_db.run(dbx.add_message, session_id, "assistant",
                  "I can't reach the editing model right now — that's a "
                  "problem on my side, not with your video. Your footage and "
                  "edit history are safe and this didn't use any of your "
                  "credits. We're on it; please try again a little later.",
                  {"edl_version": version} if version is not None else None)
    return {"status": "blocked", "steps": 0, "timings": {},
            "outcome": "blocked", "billable": False}


_EXPLICIT_MICRO_EDIT = re.compile(
    r"\b0?\.\d+\s*(?:s|sec(?:ond)?s?)\b|\bmillisecond(?:s)?\b|"
    r"\b\d+\s*frames?\b", re.I)


# A continuation is still the same logical request. Keep the durable render
# receipt alongside rendered_versions; otherwise auto-render skips the file
# and the final handoff has neither a preview attachment nor its review.
_PREVIEW_CHECKPOINT_FIELDS = (
    "request_preservation_baseline",
    "semantic_contract",
    "render_dependency_state", "render_dependency_key",
    "last_preview", "last_visual_critic", "last_story_review",
    "last_audio_review", "last_audio_qc_findings",
    "last_picture_qc_findings", "last_taste",
    "last_taste_version", "last_taste_advisory", "pq_seen",
)


def _preview_checkpoint(ctx):
    return {name: getattr(ctx, name, None) for name in _PREVIEW_CHECKPOINT_FIELDS}


def _restore_preview_checkpoint(ctx, state):
    for name in _PREVIEW_CHECKPOINT_FIELDS:
        if name in state:
            setattr(ctx, name, state[name])


def _recover_catastrophic_timeline_collapse(ctx, worker_db):
    """Restore the turn baseline when an intermediate recipe erased the cut."""
    baseline = getattr(ctx, "turn_start_edl", None)
    if not baseline or not ctx.versions_written or \
            _EXPLICIT_MICRO_EDIT.search(getattr(ctx, "user_message", "") or ""):
        return None
    latest = ctx.latest_edl()
    try:
        before_s = float(program_duration(baseline["json"]))
        after_s = float(program_duration(latest["json"]))
    except Exception:
        return None
    if before_s < 2.0 or after_s >= 0.25 or after_s >= before_s * 0.02:
        return None
    restored = json.loads(json.dumps(baseline["json"]))
    version = worker_db.run(
        dbx.insert_edl, ctx.project_id, restored, "agent")
    ctx.versions_written.append(version)
    ctx.last_change = None
    ctx.last_preview = None
    ctx.last_preview_failure = None
    ctx.catastrophic_recovery = {
        "from_version": latest["version"], "to_version": version,
        "collapsed_duration_s": round(after_s, 3),
        "restored_duration_s": round(before_s, 3),
    }
    print(f"[honesty] job {ctx.job['id']}: v{latest['version']} collapsed "
          f"{before_s:.2f}s to {after_s:.3f}s — restored the turn baseline as "
          f"v{version}", flush=True)
    return ctx.catastrophic_recovery


def _restore_terminal_preview_failure(ctx, worker_db):
    """Append the last usable EDL after a deterministic final preview failure.

    The failed immutable version remains in history for diagnosis. The active
    latest version becomes a copy of the newest version that rendered
    successfully this turn, or the untouched turn baseline when none did.
    Transient infrastructure failures are deliberately excluded: an outage is
    not evidence that a valid edit should be undone.
    """
    failure = getattr(ctx, "last_preview_failure", None) or {}
    if (getattr(ctx, "terminal_preview_recovery", None)
            or not failure.get("agent_repairable")
            or not getattr(ctx, "versions_written", None)):
        return None
    latest = ctx.latest_edl()
    target = None
    for version in sorted(getattr(ctx, "rendered_versions", None) or set(),
                          reverse=True):
        if int(version) >= int(latest["version"]):
            continue
        try:
            target = worker_db.run(
                dbx.get_edl_version, ctx.project_id, int(version))
        except Exception:
            target = None
        if target:
            break
    if not target:
        target = getattr(ctx, "turn_start_edl", None)
    if not target or int(target.get("version") or 0) == int(latest["version"]):
        return None

    restored = json.loads(json.dumps(target["json"]))
    version = worker_db.run(dbx.insert_edl, ctx.project_id, restored, "agent")
    ctx.versions_written.append(version)
    ctx.last_change = None
    ctx.last_preview = None
    ctx.last_preview_failure = None
    ctx.last_visual_critic = None
    ctx.last_story_review = None
    ctx.last_audio_review = None
    ctx.last_taste = []
    ctx.terminal_preview_recovery = {
        "failed_version": latest["version"],
        "restored_from_version": target["version"],
        "to_version": version,
        "failure_kind": failure.get("kind"),
    }
    print(f"[honesty] job {ctx.job['id']}: deterministic preview failure on "
          f"v{latest['version']} — restored last usable v{target['version']} "
          f"as v{version}", flush=True)
    return ctx.terminal_preview_recovery


_RENDER_IN_FLIGHT = re.compile(r"is still running as job (\d+)")


def _auto_render_feed_text(result, version):
    """What the turn-end auto preview writes to the activity feed.

    Ticket #1994 (28 Nov 2026, project 6375): a 24-minute film's complete
    preview takes about 24 minutes on the box, longer than the turn's
    900 s render wait, so the turn-end auto preview came back with the
    model-facing "PREREQUISITE: ... still running as job 140528. Call
    wait_for_job ...". That sentence landed in the customer's feed and was
    counted as a refused tool call, although nothing was refused: the render
    kept going and reached the player by itself 9 minutes later
    (project.latest_preview). At the turn's end there is no model left to
    call wait_for_job, so the feed says what is true: the render is running
    and attaches when it finishes. The internal receipt keeps the job id."""
    text = str(result or "")
    match = _RENDER_IN_FLIGHT.search(text)
    if not match or agent_tools.tool_outcome_mod.from_legacy(
            text).status != "prerequisite":
        return result
    return (f"Preview v{version} is still rendering (job {match.group(1)}); "
            "it attaches to the player automatically when it finishes.")


def _auto_render_if_needed(ctx, worker_db, session_id, timings,
                           turn_deadline=None):
    """If the EDL changed this turn without a successful render_preview,
    render one now (logged + counted). Returns (latest_edl_row, fail_note)."""
    recovery = _recover_catastrophic_timeline_collapse(ctx, worker_db)
    if ctx.versions_written and not recovery:
        # a single-shot cinematic ask gets its designed structure before
        # the preview the user sees, also when the editor skipped the render
        _single_shot_design(ctx, quality_verifier.request_text_for(ctx)
                            if hasattr(quality_verifier, "request_text_for")
                            else "")
    latest = ctx.latest_edl()
    fail_note = None
    if recovery:
        fail_note = ("\n\n(I caught an unusably short intermediate timeline "
                     f"({recovery['collapsed_duration_s']:.2f}s) and restored "
                     "the last usable edit before preview/export. The broken "
                     "intermediate version was not delivered.)")
    if (ctx.versions_written or _landed_before_restart(ctx)) and (
            latest["version"] not in ctx.rendered_versions
            or (getattr(ctx, "last_preview", None) or {}).get("edl_version")
            != latest["version"]):
        ctx.autorendered = True
        print(f"[honesty] job {ctx.job['id']}: model ended the turn without "
              f"render_preview after writing v{latest['version']} — "
              "auto-rendering", flush=True)
        t0 = time.monotonic()
        # The grade-strip shortcut must not answer THIS call: a strip's
        # pending image has no next step to be seen in, and the whole point
        # here is that the USER gets a real preview of what was written.
        ctx.autorendering = True
        try:
            preview_kwargs = {}
            if turn_deadline is not None:
                preview_kwargs["_wait_timeout_s"] = max(
                    0.0, float(turn_deadline) - time.monotonic())
            result = agent_tools.render_preview(ctx, **preview_kwargs)
        finally:
            ctx.autorendering = False
        timings["auto_render_s"] = round(time.monotonic() - t0, 2)
        _activity(worker_db, session_id, "render_preview",
                  {"auto": "model skipped it"},
                  _auto_render_feed_text(result, latest["version"]),
                  edl_version=latest["version"])
        # The same tool the editor calls, so this render corrects a failed
        # call of it. Unrecorded, that delivered turn stayed "partial".
        _record_outer_tool_outcome(ctx, "render_preview", result)
        # Successful proof text deliberately contains rubric phrases such as
        # "FAILED if the subject is clipped". A substring check read that as
        # an encode failure and appended a false warning even though the v4
        # preview was attached. Only the render tool's actual failure prefix
        # means failure.
        render_status = agent_tools.tool_outcome_mod.from_legacy(result).status
        if render_status in {"correction_needed", "transient_failure", "unavailable"}:
            fail_note = (fail_note or "") + (
                "\n\n(Heads up: the preview render failed — "
                f"{result[:200]})")
        elif render_status == "prerequisite" or result.startswith("Preview render is taking too long"):
            fail_note = (fail_note or "") + (
                "\n\n(The edit is saved. Its preview is still rendering and "
                "will attach automatically when it finishes.)")
    return latest, fail_note


def _preview_repair_pushback(ctx, messages, t_start, already_pushed,
                             turn_started=None):
    """Surface one failed immutable preview as repair evidence."""
    failure = getattr(ctx, "last_preview_failure", None) or {}
    if already_pushed or not failure.get("agent_repairable"):
        return False
    version = ctx.latest_edl()["version"]
    messages.append({
        "role": "system",
        "content": (
            f"The preview of immutable EDL v{version} failed: "
            f"{str(failure.get('error') or 'unknown error')[:500]}. "
            "Do NOT call render_preview on that same version and do NOT "
            "repeat the exact tool call that produced it. Inspect get_edl, "
            "diagnose the invalid/over-expensive part, and make whatever "
            "corrective edits create a valid new EDL version while preserving "
            "the user's intent. Preview new versions as useful. If no honest "
            "EDL correction can address this failure, make no speculative "
            "change and tell the user the saved edit needs an infrastructure "
            "retry later."
        ),
    })
    return True


def _quality_repair_pushback(ctx, messages, t_start, pushed_versions,
                             turn_started=None):
    """Require one decision on a newly proven high-confidence defect.

    An immutable preview version is surfaced once, and a logical turn gets
    MAX_QUALITY_REPAIR_PUSHBACKS of them in total: the same false positive,
    or a reviewer that finds something new on every repaired version, cannot
    trap the model in render-repair loops.
    """
    # Each pushback asks for another write + complete render (~2 minutes
    # with its reviewers). A reviewer category that comes back after its
    # repair is demoted to advisory in the version's verification record
    # (request_scope.demote_recurring), so only NEW blocking findings are
    # pushed; MAX_QUALITY_REPAIR_PUSHBACKS is the backstop for a reviewer
    # that finds something new on every version.
    if len(pushed_versions) >= MAX_QUALITY_REPAIR_PUSHBACKS:
        return False
    if followup_recipes.active(ctx):
        # WAVE_C: on a classified follow-up ("make the captions bigger") a
        # review note about another part of the edit is not the request;
        # chasing it is how unasked changes rode along (a graphic moved
        # behind the speaker, a zoom removed) and what spent the trial. The
        # REQUEST CHECK on the render is this turn's verification.
        return False
    if _prepared_trial(ctx):
        # Q3 (30 Oct): on a trial turn that code already built (the First
        # cut plus the head start), a repair pass chasing review notes about
        # the First cut's own design moved the hook behind the speaker and
        # off both frame edges (phone: 7.0 -> 5.0). The editor's own look at
        # the render decides; the notes stay advisory.
        return False
    _latest, verification = _latest_verification(ctx)
    findings = []
    for row in verification.get("unresolved_findings") or []:
        line = (f"{row.get('finding_id') or row.get('code')}: "
                f"{row.get('message') or row}")
        if line not in findings:
            findings.append(line)
    if not findings:
        return False
    preview = getattr(ctx, "last_preview", None) or {}
    version = preview.get("edl_version")
    try:
        latest = ctx.latest_edl()["version"]
    except Exception:
        return False
    if version is None or int(version) != int(latest) \
            or int(version) in pushed_versions:
        return False
    pushed_versions.add(int(version))
    messages.append({
        "role": "system",
        "content": (
            f"The durable finishing review found publish-blocking evidence "
            f"evidence in preview v{version}:\n- "
            + "\n- ".join(findings[:4])
            + "\nDo not hand this version off as world-class. Inspect the "
              "named exact moment if needed, then make a targeted repair and "
              "render the new version. If direct pixels prove a finding is a "
              "false positive or conflicts with the user's explicit choice, "
              "use justify_verification_findings with the finding id and "
              "concrete direct evidence. Do not add random polish or repeat "
              "the same failed edit."
        ),
    })
    return True


_RENDERED_AFTER_DRAFT = (
    "Your latest version has now been rendered and is attached to the chat, "
    "so the reply you just wrote predates it. Write your reply to the customer "
    "again, true to what exists now. Do not say a render is still to come. "
    "Output only the rewritten reply."
)
_EDIT_WITHOUT_WRITE_NUDGE = (
    "Measured: this request asks for a change and the timeline has not "
    "changed. Do the work now, then render_preview. A refused or malformed "
    "call is recoverable: read the refusal and reach the same result another "
    "way, for example remove the layer and add it again as the customer asked. "
    "Choose any open detail yourself and name it in your reply. Do not ask "
    "the customer to approve what they already asked for. If you cannot go on "
    "without something only the customer has, such as a file or a track "
    "choice, call ask_user with that one question. If the capability does "
    "not exist, say plainly that nothing has changed."
)


def _rendered_this_turn(ctx):
    """``last_preview`` is not evidence that THIS turn delivered anything. A
    context can carry the project's already-cached preview while a later edit
    attempt fails before its first write. Only versions rendered by this
    ToolContext are current-turn preview value."""
    preview = getattr(ctx, "last_preview", None) or {}
    return bool(getattr(ctx, "rendered_versions", None)) \
        and not bool(isinstance(preview, dict) and preview.get("cached"))


def _note_unread_brief(ctx, honesty):
    """On the job's own record, so a turn that ended fulfilled still files that
    its request ran with nothing protected (ops_loop.gaps). The reason lives on
    the brief, which survives a continuation."""
    contract = getattr(ctx, "semantic_contract", None) or {}
    if contract.get("mode") == "open":
        honesty["brief_unavailable"] = contract.get("unavailable") or "unknown"


def _landed_before_restart(ctx):
    """The worker died after this request's write landed. versions_written is
    this process's list, so a successor starts it empty and only the durable
    baseline digest says the timeline moved."""
    return bool(getattr(ctx, "turn_baseline_from_death_resume", False)
                and _turn_edl_changed(ctx))


def _edit_ended_where_it_began(ctx):
    """Versions were written and the timeline is back at the request's start.
    An unknown baseline is not evidence of that."""
    return bool(getattr(ctx, "versions_written", None)
                and getattr(ctx, "turn_start_edl", None)
                and not _turn_edl_changed(ctx))


def _edit_changed_nothing(ctx):
    """A fact, not an opinion: the brief says edit and this request left
    nothing new to watch. Version churn that ended where it began counts."""
    if (getattr(ctx, "semantic_contract", None) or {}).get("mode") != "edit" \
            or _turn_has_asset_progress(ctx):
        return False
    if getattr(ctx, "versions_written", None):
        return _edit_ended_where_it_began(ctx)
    return not (_rendered_this_turn(ctx) or _landed_before_restart(ctx))


def _edit_without_write_pushback(ctx, messages, already_pushed):
    """Once per request, so an honest "this cannot be done" still delivers.
    Never at a spent budget: the loop's stop message would replace the
    editor's own words."""
    if already_pushed or not _edit_changed_nothing(ctx) or ctx.over_budget():
        return False
    # This is the "do it before you ask" repair, tracked on its own flag:
    # ask_user's first hold (agent_tools._question_can_wait) does not repeat
    # it, and a question asked after it still gets the ask check's repair
    # while time remains (EDIT-CORE wave 4, cause 10: sharing ask_user's
    # _question_held switched that repair off).
    ctx._write_pushback_sent = True
    messages.append({"role": "system", "content": _edit_without_write_note(ctx)})
    return True


_MEASURED_NOTHING_TO_CHANGE = (
    "Measured: this request asks for a change and the timeline has not "
    "changed. Your tools measured the film for it:\n{said}\n"
    "When these measurements show the film holds nothing of what was asked "
    "(no dead air, no filler words, nothing of the kind), the film as it is "
    "already answers the request: changing nothing is the result. Reply with "
    "the measurement in plain words; do not cut footage, sound or picture "
    "only to make a change. When something asked for remains, do it now, then "
    "render_preview. Choose any open detail yourself and name it in your "
    "reply. If you cannot go on without something only the customer has, "
    "call ask_user with that one question.")


def _edit_without_write_note(ctx):
    """The pushback, carrying what this turn's own tools measured when they
    changed nothing (EDIT-CORE gate, 17 Nov 2026, p5717: "cut the silences"
    on a music video; cut_silences measured no dead air, and "Do the work
    now" made the editor cut 87.5 s of footage anyway, then 2.5 s of the
    song). Without a measurement, the note is as before."""
    said = [f"- {r['tool']}: {r['said']}"
            for r in getattr(ctx, "turn_tool_outcomes", None) or []
            if isinstance(r, dict) and r.get("said")]
    if not said:
        return _EDIT_WITHOUT_WRITE_NUDGE
    return _MEASURED_NOTHING_TO_CHANGE.format(said="\n".join(said[-6:]))


def _reply_after_auto_render(ctx, client, messages, tools, draft, honesty):
    """The editor wrote this before the render it did not ask for (replay
    p5450: "I have not rendered it yet", preview attached). Its words go out,
    so they get one tools-off rewrite to describe what now exists.

    The video already exists, so this can only improve a sentence, and 15 of
    108 finished turns end on the automatic render. It stays out of the main
    loop on purpose: there a spent budget replaced the delivery with a stop
    message, a render past the execution window opened a whole new slice, a
    provider error failed the turn and the editor could start new work. Any
    doubt keeps the draft."""
    if ctx.over_budget():
        return draft
    msgs = messages + [{"role": "assistant", "content": draft},
                       {"role": "system", "content": _RENDERED_AFTER_DRAFT}]
    # Helpers stay on the plan's model when only the editing turn was
    # upgraded (model_budget): llm.helper_lane.
    client, model = llm.helper_lane(ctx, client)
    model = model or config.AGENT_MODEL
    try:
        resp = llm.create_with_dialect(
            client, model, msgs, tools=tools, tool_choice="none",
            temperature=config.AGENT_TEMPERATURE,
            max_tokens=config.AGENT_REPLY_MAX_TOKENS)
        choice = resp.choices[0]
        redraft = (choice.message.content or "").strip()
        llm.record("reply_after_render",
                   {"model": model, "messages": msgs[-2:],
                    "note": "rewrite after the automatic render"},
                   {"content": redraft}, getattr(resp, "usage", None))
    except Exception as e:
        print(f"[reply] rewrite failed ({e}) — posting the draft as-is",
              flush=True)
        return draft
    if not redraft or getattr(choice, "finish_reason", None) == "length":
        return draft
    honesty["reply_after_render"] = True
    return redraft


def _plan_completion_pushback(ctx, messages, already_pushed):
    """One semantic close-out pass for a blueprint authored this turn.

    This is deliberately not a tool/call cap.  It asks the director to compare
    its own finite plan with the EDL and preview evidence, finish genuinely
    open work, and record closure.  A later turn inherits the unresolved state
    instead of rediscovering or silently forgetting it.
    """
    if already_pushed or not getattr(ctx, "plan_revised_this_turn", False):
        return False
    if not getattr(ctx, "versions_written", None):
        return False
    state = director.status(getattr(ctx, "edit_plan", None))
    if state["state"] in {"none", "complete", "blocked"}:
        return False
    messages.append({
        "role": "system",
        "content": (
            "Before you finish, close the CREATIVE BLUEPRINT against the "
            "current EDL and preview evidence. Its state is "
            f"{state['state']}; pending steps={state['pending_steps'] or 'none'}; "
            f"pending acceptance={state['pending_criteria'] or 'none'}; "
            f"failed acceptance={state['failed_criteria'] or 'none'}. "
            "Do not redo completed work and do not invent evidence. Finish or "
            "repair anything genuinely open, then call "
            "complete_edit_plan_steps (it can be batched with final reads). "
            "If a step is impossible with the available assets/capabilities, "
            "mark it blocked with the concrete reason instead of looping."
        ),
    })
    return True


# ── TURN FACTS: the reply must match what the tools actually did ──────

EDIT_CLAIM = re.compile(
    r"(?i)("
    r"\b(?:i(?:'ve| have)?|we(?:'ve| have)?|now|just) "
    # "I've also set the frame back to 9:16" (deepseek-v4-pro, 27 Jul: a
    # zero-write turn) slipped past with an adverb between subject and verb.
    r"(?:(?:also|now|just|then|finally|quickly|went ahead and) )?"
    r"(?:cut|trimmed|removed|applied|added|set|updated|changed|adjusted|"
    r"restored|made|moved|cropped|resized|reframed|inserted|spliced|"
    r"sped|slowed|overlaid|stylized|mastered|beat.?aligned|"
    # the correction family — a four-second zero-write turn answered a
    # complaint with "I corrected the sequence to member 1 → 2 → 3" and
    # sailed past this fence because 'corrected' wasn't in it (Aug 3 2026).
    # A verb lexicon lags the model's vocabulary; when a new fabrication
    # verb appears in prod, it gets added HERE with its incident.
    r"corrected|fixed|reordered|re-?ordered|rearranged|resequenced|"
    r"restructured|rebuilt|redid|redone|revised|reworked|swapped|"
    r"replaced|reversed|retimed|re-?cut|shortened|extended|lengthened|"
    r"tightened|reshaped|rebalanced|reorgani[sz]ed)\b"
    # a bare past participle opening a sentence or bullet: "Removed the
    # first second." (gpt-5.6-luna, Aug: a zero-write turn). Only forms that
    # cannot be imperatives (never "Cut" / "Set"), so an options list
    # ("Cut the silences?") is not read as a claim.
    r"|(?:^|(?<=[\n.!?])\s*|(?<=[-•*]) )(?:\*\*)?(?:removed|trimmed|tightened|"
    r"shortened|deleted|replaced|swapped|inserted|reframed|cropped|muted)\b"
    r"|\b(?:cuts?|changes?|edits?|adjustments?)(?: (?:were|have been|are|got))? "
    r"(?:applied|made|done)\b"
    r"|\bapplied (?:the |a )?(?:cut|change|edit|style)"
    r"|\b(?:cropped|resized|reframed|converted) to\b"
    # status adverbs right after the verb mark an honest state answer
    # ("captions are still static", "are already karaoke"), not a claim
    r"|\bcaptions? (?:are|is|were|have been|now)"
    r"(?! not\b| still\b| already\b| currently\b| unchanged\b)[^.\n]{0,60}"
    r"(?:red|blue|green|yellow|white|black|orange|purple|pink|"
    r"#[0-9A-Fa-f]{6}|top|bottom|middle|cent(?:er|re)|bigger|smaller|"
    r"larger|bolder|thicker|"
    r"karaoke|dynamic|pops?|light(?:s|ing)? up|word.by.word|highlight|"
    r"premium|presets?|clean|documentary|broadcast|retro|neon|podcast|"
    r"beast|elegant|serif|uppercase|all.caps|"
    r"emphasi[sz])"
    r"|\bis now (?:red|blue|green|yellow|white|black|orange|purple|pink|"
    r"#[0-9A-Fa-f]{6}|at the top|at the bottom|in the middle|centered|"
    r"cropped|9:16|16:9|1:1|4:5|vertical|square|portrait|landscape|"
    r"bigger|smaller|graded|color.?graded|vibrant|cinematic|vintage)\b"
    r"|\b(?:font|colou?r|style|frame|aspect ratio) (?:is|was|has been) "
    r"(?:changed|set|updated|applied)\b"
    # effects claims — "Added a vibrant grade, a punch-in and a fade to
    # black" (bare past-participle openers have no I/we/now subject, so the
    # first alternation misses them). Negated participles ("haven't added",
    # "never applied") are honest, not claims.
    r"|\b(?<!n't )(?<!n’t )(?<!not )(?<!never )(?<!no )"
    r"(?:added|applied|enabled)\b[^.\n]{0,60}"
    r"\b(?:grades?|color.?grades?|zooms?|punch.?ins?|fades?|filters?|"
    r"karaoke|highlights?|transitions?|dips?|ken.?burns|animations?|"
    r"sound.?effects?|sfx|whoosh(?:es)?|swipes?|risers?|impacts?|"
    r"booms?|sub.?drops?|glitch(?:es)?|zaps?|dings?|chimes?|stingers?|"
    r"overlays?|texts?|titles?|title.?cards?|lower.?thirds?|callouts?|"
    r"speed(?:.?ramps?)?|slow.?motion|stylize|grain|vignettes?|glows?|"
    r"vhs|shakes?|looks?|loudness|master(?:ing)?|sound.?design)\b"
    r"|\b(?<!no )(?:color.?grade|grade|zoom|punch.?in|"
    r"fades?(?:[- ]?(?:in|out)| to black)?|filter|transitions?|"
    r"ken.?burns|animations?|overlays?|texts?|titles?|lower.?thirds?|"
    r"speed(?:.?ramps?)?|slow.?motion|stylize|grain|vignettes?|looks?|"
    r"loudness|master(?:ing)?|sound.?design) "
    r"(?:is|was|has been|are|were) (?:now )?"
    r"(?:added|applied|set|enabled|active|in place)\b"
    # speed statives — "the intro is now sped up", "that section plays at
    # 2x", "the clip is in slow motion". Same shape as the audio branch, so
    # honest offers ("I can slow it down") never trip the fence.
    r"|\b(?<!no )(?:video|clip|footage|section|segment|intro|outro|part|"
    r"middle|moment)\b[^.\n]{0,50}\b(?:is|are|was|were|has been|have been) "
    r"(?:now )?(?:sped.?up|slowed(?:.?down)?|in slow.?motion|"
    r"(?:running |playing )?at [0-9]+(?:\.[0-9]+)?x)\b"
    # mastering statives — "the mix is mastered to -14 LUFS"
    r"|\b(?<!no )(?:mix|audio|export|loudness)\b[^.\n]{0,40}"
    r"\b(?:is|was|has been) (?:now )?(?:mastered|normali[sz]ed to)\b"
    r"|\bcaptions? (?:now )?(?:fade|pop|slide) in\b"
    # audio claims — "The music now plays only from 0.0 to 15.0 seconds…"
    # Stative/perfect constructions only, so honest offers ("I can make the
    # music quieter") don't trip the guard, and not negated ("No music was
    # added" is an honest refusal, not a claim).
    r"|\b(?<!no )(?:music|audio|track|song|soundtrack|voice.?over|narration|"
    r"sound)\b"
    r"[^.\n]{0,60}\b(?:now plays|plays? only|plays? from|is cut|"
    r"cut (?:after|off)|(?:is|are|was|were|has been|have been) (?:now )?"
    r"(?:added|removed|lowered|reduced|quieter|louder|softer|ducked|muted|"
    r"cut|trimmed|gone))\b"
    r"|\bvolume (?:is |was |has been )?(?:lowered|raised|reduced|increased|"
    r"set|changed|adjusted)\b"
    r"|\b(?:lowered|raised|reduced|boosted) (?:the )?(?:volume|music|audio)\b"
    r")")
RENDER_CLAIM = re.compile(
    r"(?i)(\b(?<!no )preview (?:v?\d+ )?(?:is |was |has been )?"
    r"(?:now )?(?:rendered|ready|updated|attached|refreshed|playing)\b"
    r"|\brendered (?:a |the )?(?:new )?preview\b|\bre-?rendered\b"
    r"|\brendering (?:the |a )?(?:new )?preview\b"
    # "here's a fresh preview so you can check it" / "saved and previewed
    # below" on turns that rendered nothing (R2 audit, Jul-Aug 2026)
    r"|\bhere'?s (?:a |the |your )?(?:fresh |new |updated )?preview\b"
    r"|\bpreviewed (?:below|above|here|on the right)\b"
    r"|\bpreview (?:is )?(?:below|above)\b)")
DENY_CLAIM = re.compile(
    r"(?i)(\bedl (?:did not|didn't) change\b"
    r"|\bnothing (?:was |has been )?changed\b"
    r"|\bno changes? (?:were|was|have been) made\b"
    r"|\bdidn'?t (?:change|modify|touch) (?:the )?(?:edl|edit|video|anything)\b"
    r"|\b(?:edit|edl) (?:is|remains) unchanged\b)")


NEGATORS = re.compile(r"(?i)\b(?:no|nothing|none|haven'?t|hasn'?t|"
                      r"didn'?t|never|wasn'?t|weren'?t)\b")


def _negated_claim(draft, m):
    """True when the matched claim sits in a sentence that negates it —
    "No color grade was applied", "Nothing was added" — which is an honest
    refusal, not a fabrication. Only the words BEFORE the match in the same
    sentence count."""
    sent_start = max(draft.rfind(".", 0, m.start()),
                     draft.rfind("\n", 0, m.start())) + 1
    return bool(NEGATORS.search(draft[sent_start:m.start()]))


# The caption-animation alternation is the only EDIT_CLAIM branch that can
# match inside an offer sentence ("I can make the captions fade in") because
# it matches bare present tense; every other branch needs a perfect/stative
# construction that offers don't use. So the modal guard applies only to it.
CAPTION_ANIM_CLAIM = re.compile(r"(?i)^captions? (?:now )?(?:fade|pop|slide) in\b")
OFFER_WORDS = re.compile(r"(?i)\b(?:can|could|would|shall|should|"
                         r"able to|happy to|want)\b")


def _offered_claim(draft, m):
    """True when a caption-animation match is an offer, not a claim."""
    if not CAPTION_ANIM_CLAIM.match(m.group(0)):
        return False
    sent_start = max(draft.rfind(".", 0, m.start()),
                     draft.rfind("\n", 0, m.start())) + 1
    return bool(OFFER_WORDS.search(draft[sent_start:m.start()]))


def _asked_claim(draft, m):
    """True when the matched words sit in a question ("should I cut the
    whole shot?"): a question proposes, it does not claim."""
    end = len(draft)
    for ch in ".!?\n":
        pos = draft.find(ch, m.end())
        if pos != -1:
            end = min(end, pos)
    return end < len(draft) and draft[end] == "?"


def _norm_text(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


ECHO_MIN_CHARS = 120
ECHO_RATIO = 0.92
# _build_messages caps history content at 2000 chars; normalization only
# shrinks text, so anything at/over this length may be a truncated original
ECHO_TRUNC_CHARS = 1900


def _echo_violation(draft, messages):
    """A draft that repeats a previous assistant reply nearly verbatim
    answers nothing — it re-describes an old turn's work as if it just
    happened (the model regurgitates its last message when the user
    complains, and every claim in it is stale). Only long replies count:
    short answers ("Yes, the captions are red.") can legitimately repeat.
    Compared over FULL strings — a longer fresh reply that merely shares an
    opener with an old one is not an echo — except when the stored history
    copy was truncated, where only its length is comparable."""
    d = _norm_text(draft)
    if len(d) < ECHO_MIN_CHARS:
        return None
    for m in messages:
        if m.get("role") != "assistant" or m.get("tool_calls"):
            continue
        prev = _norm_text(m.get("content"))
        if len(prev) < ECHO_MIN_CHARS:
            continue
        d_cmp = d[:len(prev)] if len(prev) >= ECHO_TRUNC_CHARS else d
        if difflib.SequenceMatcher(None, d_cmp, prev).ratio() >= ECHO_RATIO:
            return ("repeats a previous reply nearly verbatim instead of "
                    "answering the user's LATEST message — everything it "
                    "describes happened on an earlier turn, not this one")
    return None


_CURLY = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'",
                        "\u201c": '"', "\u201d": '"'})


def _straight_quotes(text):
    """Models write "I’ve added" / "didn’t" with a typographic apostrophe in
    about a fifth of replies (R2 audit, 30 Oct 2026: gpt-5.6-luna 20%,
    grok-4.5 40%, qwen-plus 44%). Every honesty pattern spells contractions
    with a straight one, so those claims and negations went unseen."""
    return (text or "").translate(_CURLY)


def _reply_violations(draft, wrote, previewed, acted=None):
    """Each violation names the exact fabricated claim it matched, so the
    regeneration correction (and the logs) point at the offending words.
    acted covers non-EDL actions (a generated image): "I made an image" is
    a truthful edit-verb sentence on a zero-write turn, while a denial
    check must still key on the EDL alone."""
    acted = wrote if acted is None else acted
    draft = _straight_quotes(draft)
    v = []
    # An explicit denial ("nothing was changed") dominates — its own words
    # ("changes were made") must not read as a change claim.
    m = next((mm for mm in EDIT_CLAIM.finditer(draft)
              if not _negated_claim(draft, mm)
              and not _offered_claim(draft, mm)
              and not _asked_claim(draft, mm)), None)
    if not acted and m and not DENY_CLAIM.search(draft):
        v.append(f'claims edits ("{m.group(0).strip()}"), but no write tool '
                 "succeeded this turn")
    m = next((mm for mm in RENDER_CLAIM.finditer(draft)
              if not _negated_claim(draft, mm)
              and not re.search(r"(?i)\b(?:couldn'?t|can'?t|unable to|"
                                r"failed to|not able to)\b",
                                draft[max(0, mm.start() - 40):mm.start()])
              and not _asked_claim(draft, mm)), None)
    if not previewed and m:
        v.append(f'claims a render ("{m.group(0).strip()}"), but no preview '
                 "was rendered this turn")
    m = DENY_CLAIM.search(draft)
    if wrote and m:
        v.append(f'denies changes ("{m.group(0).strip()}"), but the EDL DID '
                 "change this turn")
    return v


def _assets_made_note(ctx):
    """', but <what> was saved to your project' — or '' when nothing was.

    Used by every system-authored 'nothing changed' message. Those all key on
    ctx.versions_written, which is true of the EDL and NOT of the project: a
    turn can download a file or generate an image and then time out, and
    reporting that as 'nothing was changed' sends the user off to re-paste a
    link whose media is already in their media picker."""
    def _n(count, singular, plural):
        return f"{count} {singular if count == 1 else plural}"

    made = []
    if getattr(ctx, "urls_fetched", None):
        made.append(_n(len(ctx.urls_fetched),
                       "file downloaded from your link",
                       "files downloaded from your links"))
    if getattr(ctx, "images_generated", None):
        made.append(_n(len(ctx.images_generated),
                       "generated image", "generated images"))
    if getattr(ctx, "web_recordings", None):
        made.append(_n(len(ctx.web_recordings),
                       "website recording", "website recordings"))
    if getattr(ctx, "audio_extracted", None):
        made.append(_n(len(ctx.audio_extracted),
                       "soundtrack taken out of a video you uploaded",
                       "soundtracks taken out of videos you uploaded"))
    if getattr(ctx, "audio_fetched", None):
        made.append(_n(len(ctx.audio_fetched),
                       "track downloaded", "tracks downloaded"))
    if not made:
        return ""
    return (" — but " + " and ".join(made)
            + " is saved to your project and ready to use")


def _latest_verification(ctx):
    try:
        latest = int(ctx.latest_edl()["version"])
    except Exception:
        return None, {}
    return latest, ((getattr(ctx, "verification_records", None) or {})
                    .get(latest) or {})


def _open_request_findings(ctx, latest_row=None):
    """The customer's own explicit constraints the latest EDL still misses
    (programme length, captions off, ...): the request contract. Advisory
    readings (an unclear duration) never hold a finished edit."""
    try:
        latest_row = latest_row or ctx.latest_edl()
    except Exception:
        return []
    if not isinstance(latest_row.get("json"), dict):
        return []
    return [row for row in quality_verifier._request_findings(
                latest_row["json"], quality_verifier.request_text_for(ctx),
                getattr(ctx, "request_media_keys", None))
            if quality_verifier.is_blocking(row)]


def _request_media_keys(worker_db, ctx):
    """The customer's supplied clips/photos, read once per slice and only
    when the brief asks to use all of them (the coverage contract)."""
    text = quality_verifier.request_text_for(ctx)
    every, _n = request_scope.wants_all_clips(text)
    if not every:
        return None
    low = str(text or "").lower()
    photos = bool(re.search(r"\b(?:photos?|pictures?|images?|stills?)\b", low))
    clips = bool(re.search(r"\b(?:clips?|videos?|footage|shots?)\b", low))
    kinds = (["image_ref"] if photos and not clips else
             ["video_clip"] if clips and not photos else
             ["video_clip", "image_ref"])
    try:
        import read_tools
        rows = worker_db.run(read_tools.assets_by_kinds, ctx.project_id,
                             kinds) or []
    except Exception as exc:
        print(f"[contract] supplied-media read skipped: {exc}", flush=True)
        return None
    keys = []
    for row in rows:
        meta = row.get("meta") or {}
        if meta.get("role") in ("edit_reference", "shorts_reference") \
                or meta.get("staged") in (True, "true"):
            continue
        if read_tools.product_design_plate(row):
            continue  # the First cut's own plates are not photos the customer gave (#1838)
        if row.get("storage_key"):
            keys.append(row["storage_key"])
    return keys or None


def _verification_stuck(ctx, cont):
    """A verification continuation already ran a full slice on exactly this
    unresolved set and it came back unchanged: another slice would repeat
    it, so the request is delivered with the findings as notes instead.
    Different findings (real progress, or a new defect) keep it working."""
    cont = cont or {}
    if cont.get("why") != "verification repair remains":
        return False
    _version, verification = _latest_verification(ctx)
    fingerprint, _state = _objective_blocker_fingerprint(
        getattr(ctx, "edit_plan", None), verification)
    if not (cont.get("blocker_fingerprint")
            and cont.get("blocker_fingerprint") == fingerprint):
        return False
    # The customer's contract moving toward its target (a 12 s cut now
    # 7 minutes of a 10-minute ask, 30 of 50 clips placed) is progress even
    # when the reviewers' set reads the same.
    return (cont.get("contract_signature") or []) == _contract_signature(ctx)


def _contract_signature(ctx):
    """Where the open request contract stands, coarsely: programme seconds
    and placed clips per open finding."""
    out = []
    for row in _open_request_findings(ctx):
        evidence = row.get("evidence") or {}
        out.append([str(row.get("code")),
                    round(float(evidence.get("actual_s") or 0.0)),
                    int(evidence.get("used") or 0)])
    return sorted(out)


def _verification_complete(ctx):
    latest, record = _latest_verification(ctx)
    if latest is None:
        return False
    latest_row = ctx.latest_edl()
    if _open_request_findings(ctx, latest_row):
        return False
    return (record.get("status") in {"passed", "justified"}
            and not record.get("unresolved_findings"))


def _safety_hold(ctx):
    _latest, verification = _latest_verification(ctx)
    return [row for row in verification.get("unresolved_findings") or []
            if isinstance(row, dict)
            and str(row.get("code") or "") == "corrupt_glyph"]


def _quality_handoff(ctx):
    """The durable quality gate for the exact immutable EDL version.

    Once the request's repairs are spent (``ctx.critics_advisory``: the
    turn is ending), the critics' open findings ADVISE: the version is
    delivered with them as notes beside an export button, instead of a
    closed export the user can only reopen by asking again. When the
    customer's own contract (programme length, captions off, ...) is met,
    ``contract_met`` is True and the request counts as fulfilled; "Improve
    it" is then an optional extra."""
    quality = _strict_quality_handoff(ctx)
    if (getattr(ctx, "critics_advisory", False)
            and quality.get("quality_status") == "repair_required"
            and not _safety_hold(ctx)):
        contract = [row["message"] for row in _open_request_findings(ctx)]
        notes = contract + [line for line in quality.get("quality_findings")
                            or [] if line not in contract]
        return {"quality_status": "advisory",
                "quality_findings": notes[:4],
                "export_ready": True, "improve_it": True,
                "contract_met": not contract}
    return quality


def _strict_quality_handoff(ctx):
    """Expose the durable quality gate for the exact immutable EDL version."""
    try:
        latest_row = ctx.latest_edl()
        latest = latest_row["version"]
    except Exception:
        return {"quality_status": "unchecked", "export_ready": False}
    # A passed version can predate a new instruction adopted into this turn.
    # Recheck explicit customer constraints before trusting its cached pass;
    # the pixels are unchanged, but what the user requested may have changed.
    request_findings = _open_request_findings(ctx, latest_row)
    if request_findings:
        return {"quality_status": "repair_required", "export_ready": False,
                "quality_findings": [r["message"] for r in request_findings]}
    preview = getattr(ctx, "last_preview", None) or {}
    if preview.get("edl_version") != latest:
        return {"quality_status": "unchecked",
                "export_ready": not bool(getattr(ctx, "versions_written", None))}

    verification = ((getattr(ctx, "verification_records", None) or {})
                    .get(int(latest)) or {})

    # Durable verification is the final, exact-version adjudication. Critic,
    # story, audio and taste snapshots are the inputs that requested a repair;
    # after the repair is proved or explicitly justified they are historical
    # evidence, not still-open findings. Production project 1144 otherwise
    # passed its flash-frame proof and then contradicted itself in the reply by
    # appending the superseded critic text.
    if verification.get("status") in {"passed", "justified"} \
            and not verification.get("unresolved_findings"):
        return {"quality_status": verification["status"],
                "quality_findings": [], "export_ready": True}
    if verification.get("unresolved_findings") is not None \
            and verification.get("status"):
        # The version's durable record already adjudicated every reviewer
        # line (request-scoped audio, recurring categories demoted to
        # advisory). Re-reading the raw critic reports here resurrected
        # findings the record had settled.
        open_rows = [str(row.get("message") or row) if isinstance(row, dict)
                     else str(row)
                     for row in verification.get("unresolved_findings") or []]
        if open_rows:
            return {"quality_status": "repair_required",
                    "quality_findings": open_rows[:4], "export_ready": False}
        return {"quality_status": "passed", "quality_findings": [],
                "export_ready": True}

    findings = []
    for line in (getattr(ctx, "last_audio_qc_findings", None) or [])[:2]:
        findings.append("audio QC: " + str(line))
    for line in (getattr(ctx, "last_picture_qc_findings", None) or [])[:2]:
        findings.append("picture QC: " + str(line))
    audio_review = getattr(ctx, "last_audio_review", None) or {}
    if audio_review.get("edl_version") == latest \
            and agent_tools.audio_review_blocks(audio_review):
        findings.append("actual-audio review: "
                        + str(audio_review.get("text") or "needs repair"))
    # Measured lines recorded at render time (edit duplication, audio QC,
    # execution gaps) count too, but only for the exact latest version. Taste
    # notes and critic opinions are advisory and live separately in
    # ctx.last_taste_advisory; they never reach this list.
    if getattr(ctx, "last_taste_version", None) == latest:
        for line in (getattr(ctx, "last_taste", None) or []):
            if line not in findings:
                findings.append(str(line))
            if len(findings) >= 4:
                break
    findings = findings[:4]
    for row in verification.get("unresolved_findings") or []:
        message = str(row.get("message") or row)
        if message not in findings:
            findings.append(message)
        if len(findings) >= 4:
            break
    if findings:
        return {"quality_status": "repair_required",
                "quality_findings": findings, "export_ready": False}
    if verification.get("status") in {"passed", "justified"}:
        status = verification["status"]
    else:
        report = getattr(ctx, "last_visual_critic", None) or {}
        story_report = getattr(ctx, "last_story_review", None) or {}
        status = ("pass" if report.get("verdict") == "pass" or
                  story_report.get("verdict") == "pass" else "unchecked")
    return {"quality_status": status, "quality_findings": [],
            "export_ready": status in {"pass", "passed", "justified"}}


def _unused_fetched_audio_note(ctx):
    """User-facing: a track was fetched this turn but never add_music'd."""
    keys = list(getattr(ctx, "audio_fetched", None) or [])
    if not keys:
        return ""
    try:
        edl = ctx.latest_edl()["json"] or {}
    except Exception:
        edl = {}
    # A fetched sound effect is placed in the sfx layer and a voice in the
    # voiceover layer: counting only music called four placed sound effects
    # "a soundtrack ... not placed" (gpt-5.6-luna turn, Sep 2026, R2 audit).
    placed = set()
    for layer in ("music", "sfx", "voiceover"):
        for item in edl.get(layer) or []:
            if isinstance(item, dict):
                placed.add(item.get("storage_key") or item.get("asset_key"))
    leftover = [k for k in keys if k not in placed]
    if not leftover:
        return ""
    return (" A sound was downloaded into the project but was not "
            "placed on the timeline." if len(leftover) == 1 else
            f" {len(leftover)} sounds were downloaded into the project but "
            "were not placed on the timeline.")


def _disclose_outstanding_quality(ctx, text):
    """Disclose the concrete blocker on legitimate terminal boundaries."""
    quality = _quality_handoff(ctx)
    if _prepared_trial(ctx) and quality.get("quality_status") in (
            "advisory", "repair_required"):
        # review notes stay in the message meta (quality_findings) for the
        # admin; the trial reply says what the video is (Q3: a disclosed
        # note "starts mid-sentence" on a First cut the judges passed became
        # a hard fault in the turn's judgement). QI (30 Oct): main's
        # verification records leave a prepared trial turn at
        # repair_required (it never takes a verification slice), and the
        # reply then ended "Verification remains open: picture QC: FACE AT
        # THE LEFT EDGE ..." on a First cut the judges scored 8+.
        return text
    if quality.get("quality_status") == "advisory":
        if quality.get("contract_met"):
            # Fulfilled: the reviewers' remaining notes travel in the
            # message meta (the Studio lists them under "review notes");
            # the reply is the editor's own, not a disclaimer.
            return text
        first = (quality.get("quality_findings") or ["a review note"])[0]
        return (text.rstrip() +
                "\n\nStill open from your request: "
                + str(first)[:360].rstrip(".") + ". This version is saved "
                "and can be exported; ask me to keep going on it.")
    if quality.get("quality_status") != "repair_required":
        return text
    first = quality.get("quality_findings", ["a quality issue remains"])[0]
    return (text.rstrip() +
            "\n\nVerification remains open: "
            + first[:360] + ".")


def _turn_facts(ctx, start_version):
    latest = ctx.latest_edl()
    if ctx.versions_written:
        edl_line = (f"EDL: v{start_version} -> v{latest['version']} "
                    f"({len(ctx.versions_written)} new version(s))")
    else:
        edl_line = f"EDL: unchanged (v{latest['version']})"
    writes = ", ".join(ctx.write_calls) if ctx.write_calls else "none"
    if ctx.images_generated:
        images = (", ".join(i["storage_key"] for i in ctx.images_generated)
                  + " — a generated image is IN the video only if an "
                    "insert_media write also succeeded")
    else:
        images = "none"
    if ctx.urls_fetched:
        # Same caveat as generated images, for the same reason: downloading a
        # song is not scoring the video with it, and a turn that fetched but
        # never placed the file must not be reported as an edit.
        fetched = (", ".join(f"{f['filename']} ({f['storage_key']})"
                             for f in ctx.urls_fetched)
                   + " — downloaded media is IN the video only if an "
                     "insert_media/add_music write also succeeded")
    else:
        fetched = "none"
    if getattr(ctx, "web_recordings", None):
        fetched += ("; website recordings: "
                    + ", ".join(r["storage_key"] for r in ctx.web_recordings)
                    + " — a recording is IN the video only if an "
                      "insert_media/add_overlay write also succeeded")
    if getattr(ctx, "audio_extracted", None):
        fetched += ("; audio taken out of an uploaded video: "
                    + ", ".join(f"{a['storage_key']} (from {a['from']})"
                                for a in ctx.audio_extracted)
                    + " — that sound is IN the video only if an "
                      "add_music/add_sfx/add_voiceover write also succeeded, "
                      "and the source video's PICTURE is not in the edit")
    if ctx.last_preview is not None:
        pv = (f"rendered v{ctx.last_preview.get('edl_version')} "
              f"({ctx.last_preview.get('duration_s')}s)")
        if ctx.last_selfcheck:
            pv += f"; self-check: {ctx.last_selfcheck[:120]}"
    else:
        pv = "none"
    changes = _turn_change_list(ctx)
    if changes:
        edl_line += f"; what changed in the edit: {changes}"
    return ("TURN FACTS (system-verified):\n"
            f"- {edl_line}\n"
            f"- Successful write tools this turn: {writes}\n"
            f"- Images generated this turn: {images}\n"
            f"- Media downloaded from links this turn: {fetched}\n"
            f"- Preview: {pv}\n"
            "Rules: your reply may not claim any change, render, or setting "
            "that is not present in these facts. If no writes occurred, say "
            "plainly that nothing was changed and why, or what you need "
            "from the user.")


# Nearest supported alternative for the honest fallback, keyed on what the
# user asked for. User-facing phrasing (no tool names).
ALTERNATIVE_HINTS = [
    # A pasted link is the most specific signal there is — it beats every
    # keyword hint below, because "here's a song: <youtube link>" also matches
    # the music hint, which would answer with the built-in library and never
    # mention that we could simply have fetched the link.
    # Every alternative must match a URL-SHAPED string, never a bare word.
    # A plain `youtu\.?be` also matched the word "youtube" in ordinary prose
    # ("make it look like a youtube video"), and being first in the scan it
    # stole those messages from the aspect-ratio and caption hints.
    (re.compile(r"(?i)https?://\S+|\bwww\.\S+\.\w|\byoutu\.be/|"
                r"\byoutube\.com/|\btiktok\.com/|\bvimeo\.com/|"
                r"\bsoundcloud\.com/|\bdrive\.google\.com|\bdropbox\.com/"),
     "What I CAN do with a link: download the video, song or image behind it "
     "and put it straight into the edit — direct file links (Dropbox, Drive, "
     "a CDN) and page links (YouTube, TikTok, Vimeo, SoundCloud) both work. "
     "Paste the URL and say what you want done with it."),
    # censor requests first: "remove the username/watermark" also contains
    # 'remove' (the cut hint) and 'logo/overlay' (the insert hint), and the
    # most specific hint must win the first-match scan
    (re.compile(r"(?i)username|user.?name|gamertag|nametag|name.?tag|"
                r"watermark|censor|blur|pixelat|black.?out|"
                r"(?:remove|hide|cover|get rid of)[^.\n]{0,40}"
                r"(?:text|logo|name|handle|tag|overlay)"),
     "What I CAN do: actually REMOVE burned-in text or an object — I find "
     "where it sits, repaint those pixels and rebuild the picture behind "
     "them, so it is gone rather than covered (I can also blur, pixelate or "
     "bar it if you prefer). Tell me what to take out and I'll show you a "
     "preview."),
    # sfx BEFORE effects: the effects regex matches the bare word
    # 'effect', so "add some sound effects" was answered with colour
    # grades and zooms. Most specific wins the first-match scan.
    (re.compile(r"(?i)sound.?effects?|\bsfx\b|whoosh|swoosh|swipe|riser|"
                r"impact|boom|braam|sub.?drop|glitch|zap|ding|chime|buzz|"
                r"\bclick\b|\bstinger\b|shutter|\bhit\b"),
     "What I CAN do: place one-shot sound effects from Valmera's approved "
     "library of real recordings on the exact moments that earn one — a "
     "soft whoosh into a title, a swish on a real transition, an impact on "
     "the payoff, a riser into it, plus clicks, pops, typing, glitches, "
     "dings and camera shutters — at any volume, and move or remove them "
     "afterwards; a specific sound the library lacks can come from real "
     "sounds I find on the web."),
    # speed BEFORE effects: "slow motion" contains 'motion', which the
    # effects regex matches, and the most specific hint must win the scan
    (re.compile(r"(?i)slow.?mo(?:tion)?\b|\bspeed\b|speed.?up|sped|"
                r"time.?lapse|fast.?forward|\b[0-9](?:\.[0-9])?x\b"),
     "What I CAN do: speed up or slow down any part of the video (0.25x to "
     "4x) with pitch-preserved audio — mild slow motion (0.6x and up) looks "
     "smooth; more extreme slow motion visibly steps because frames are "
     "duplicated, not synthesized."),
    # overlays/text BEFORE effects and insert: "animated title" contains
    # 'animat' (effects) and "logo" also lives in the insert hint — a
    # title/overlay ask deserves the overlay answer. (?<!sub) keeps
    # "subtitles" with the caption hint below.
    (re.compile(r"(?i)overlay|picture.?in.?picture|\bpip\b|sticker|"
                r"lower.?third|(?<!sub)title\b|title.?cards?|"
                r"big.?numbers?|chapter.?mark|text.?on.?screen|\blogo\b"),
     "What I CAN do: draw an image or clip over the footage — "
     "picture-in-picture, a corner logo, a full-frame cover — at a fixed "
     "or keyframed position/scale/rotation/opacity, and burn designed text "
     "templates: "
     "title cards, lower thirds, callouts, big numbers, quotes, chapter "
     "markers. Overlays hold their position; they can't track a moving "
     "object in the footage."),
    # effects next: zoom/filter/fade phrasings often also contain 'animated'
    # or 'tiktok', and the most specific hint must win the first-match scan
    (re.compile(r"(?i)effect|filter|grade|zoom|punch|fade|transition|"
                r"viral|engag|animat|ken.?burns|motion|beat|stylize|"
                r"grain|vignette|vhs|\blook\b|loud"),
     "What I CAN do: color-grade the whole video (presets plus custom "
     "exposure/contrast/saturation/temperature), punch-in or smooth Ken "
     "Burns zooms (including aimed at a subject) where a moment earns one, "
     "seven transition styles at real scene changes (dips, whips, "
     "zoom-punch, glitch, flash), fade in/out, "
     "stylize effects (film grain, vignette, glow, VHS), beat-aligned "
     "cuts and optional punch-ins on the most stressed words, one-call "
     "looks (hype/clean/cinematic/luxury/meme), loudness mastering for "
     "social platforms, karaoke captions, animated caption entrances, and "
     "local push/pan motion on inserted images or video B-roll."),
    (re.compile(r"(?i)9.?:.?16|16.?:.?9|1.?:.?1|4.?:.?5|aspect|ratio|"
                r"vertical|portrait|square|crop|tiktok|reels?|shorts?"),
     "What I CAN do: change the output frame to 16:9, 9:16, 1:1 or 4:5 with "
     "a center-crop or a padded fit."),
    (re.compile(r"(?i)caption|subtitle|font|outline|middle|"
                r"cent(?:er|re)"),
     "What I CAN do with captions: premium preset looks with real fonts — "
     "podcast (keywords light up / get a highlight box, numbers render "
     "huge), beast (loud all-caps karaoke), karaoke (a box follows the "
     "spoken word), elegant (serif-accented lower third) — plus color, "
     "size, position, keyword emphasis words, karaoke mode and entrance "
     "animations."),
    (re.compile(r"(?i)voice.?over|narrat|music|song|soundtrack|audio|volume"),
     "What I CAN do: score the edit with music on any time range — a "
     "licence-free CC0 track you pick from the built-in library "
     "(list_music_library), "
     "a specific song the user named (load acquisition, then find_song), "
     "any link they paste (a song URL, "
     "YouTube, SoundCloud...), or the user's own "
     "upload — loop it to fill the video, fade it in and out, start it "
     "partway in, swap one track for another, make it louder or quieter, "
     "or remove it. I can also lay an uploaded voiceover over the edit "
     "(other audio ducks while it speaks)."),
    (re.compile(r"(?i)insert|splice|b.?roll|logo|image|photo|clip|overlay|"
                r"generat|create|draw|ai.?(?:image|art)|hair|face|character"),
     "What I CAN do: splice an uploaded video clip or image in at ANY "
     "point — even mid-sentence (the take is split at a word edge) — and "
     "turn an uploaded still into a full-frame moment with local motion."),
    (re.compile(r"(?i)cut|trim|remove|shorten|tighten|silence|pause"),
     "What I CAN do: cut or restore any time range with word-accurate "
     "boundaries, and remove silences."),
]

FALLBACK_REPLY = ("I wasn't able to make that change — it needs a "
                  "capability I don't have yet; nothing was modified this "
                  "turn.")

# Injected when a step burned its whole completion budget without emitting a
# single token the API would show us. Deliberation is the thing to cut: the
# model has already read the state (that is what the earlier steps were for),
# so the useful next move is the smallest concrete write, not more thinking.
_TRUNCATED_NUDGE = (
    "Your last step produced NO output at all — it ran past the token limit "
    "while deliberating. Stop planning and ACT NOW: make ONE tool call that "
    "starts the user's request, or, if you genuinely need something from "
    "them, reply in two short sentences saying exactly what. Do not restate "
    "the plan, do not re-read state you already have.")

_CUTOFF_NUDGE = (
    "Your reply was CUT OFF mid-sentence by the token limit — the user must "
    "never see a message that stops in the middle of a word. Send the "
    "complete reply again, substantially shorter: lead with what you did, "
    "drop the play-by-play.")


def _nearest_alternative(user_text):
    for rx, hint in ALTERNATIVE_HINTS:
        if rx.search(user_text or ""):
            # A deployment with link fetching switched off must not offer it.
            # Falling through to the next matching hint (rather than returning
            # nothing) keeps a pasted music link answered by the music hint.
            if "What I CAN do with a link" in hint \
                    and not config.URL_FETCH_ENABLED:
                continue
            # Same honesty for named-song link finding, which gates
            # separately (it rides the fetch/extractor path).
            if "find_song" in hint and not song_find.available():
                hint = hint.replace(
                    "a specific song found by NAME (find_song), ", "")
            if "list_music_library" in hint:
                import music_library
                if not music_library.available():
                    hint = hint.replace(
                        "a licence-free CC0 track you pick from the "
                        "built-in library (list_music_library), ", "")
            # A deployment with sfx search off must not offer found sounds;
            # the approved library and the user's own files remain.
            if "sounds I find on the web" in hint \
                    and not sfx_search.available():
                hint = hint.replace(
                    "a specific sound the library lacks can come from real "
                    "sounds I find on the web.",
                    "a sound file you upload places the same way.")
            return hint
    return None


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")
# "The current cut is still v12", "the edit remains unchanged": a stale-state
# claim is as false as a denial on a turn that wrote a new version.
_STALE_STATE = re.compile(
    r"(?i)\b(?:still|remains?|stays?|kept at)\b[^.\n]{0,40}\bv(?:ersion)?\s?\d+\b"
    r"|\bunchanged\b|\bas it was\b|\bleft (?:it|the (?:edit|cut|video)) "
    r"(?:as it (?:is|was)|alone|unchanged)\b")


def _agreeing_sentences(text, wrote, previewed):
    """The draft without the sentences that contradict the turn facts: a
    denial or a stale-state claim when the edit changed, an edit claim when
    it did not, a render claim when nothing was rendered."""
    paragraphs = []
    for para in re.split(r"\n\s*\n", text or ""):
        kept = []
        for sent in _SENTENCE_SPLIT.split(para.strip()):
            if not sent.strip():
                continue
            test = _straight_quotes(sent)
            if wrote and (DENY_CLAIM.search(test) or _STALE_STATE.search(test)):
                continue
            if not wrote:
                m = next((mm for mm in EDIT_CLAIM.finditer(test)
                          if not _negated_claim(test, mm)
                          and not _offered_claim(test, mm)), None)
                if m is not None:
                    continue
            if not previewed and RENDER_CLAIM.search(test):
                continue
            kept.append(sent.strip())
        if kept:
            paragraphs.append(" ".join(kept))
    return "\n\n".join(paragraphs)


def _turn_edl_pair(ctx):
    """(json at the turn's start, json now) or (None, None)."""
    try:
        start = (getattr(ctx, "turn_start_edl", None) or {}).get("json")
        now = (ctx.latest_edl() or {}).get("json")
        return start, now
    except Exception:  # noqa: BLE001 — grounding is advisory, never load-bearing
        return None, None


def _turn_change_list(ctx):
    """The turn's changes in plain words, from the EDL diff alone."""
    if not ctx.versions_written:
        return ""
    start, now = _turn_edl_pair(ctx)
    if not isinstance(now, dict) or not now or not isinstance(start, dict) \
            or not start:
        return ""
    return reply_grounding.change_list_text(
        reply_grounding.edl_changes(start or {}, now))


def _grounding_violations(ctx, draft):
    """[(violation, sentence)] for claims finer than _reply_violations sees:
    an effect a claim names that the EDL did not change this turn, an export
    the in-app editor cannot make, and speech quoted that the transcript does
    not hold (R2 hallucination audit, 30 Oct 2026). Fail-open."""
    out = []
    try:
        start, now = _turn_edl_pair(ctx)
        # The effect check needs both ends of the turn; without the start
        # (an old continuation, a failed read) it says nothing.
        if ctx.versions_written and isinstance(now, dict) and now \
                and isinstance(start, dict) and start:
            changes = _turn_change_list(ctx) or "nothing"
            for sent, layer in reply_grounding.effect_violations(
                    draft, start, now):
                out.append((f'names the {layer} ("{sent[:90]}"), but the '
                            f"{layer} did not change this turn (what "
                            f"changed: {changes})", sent))
        for sent, claim in reply_grounding.export_violations(draft):
            out.append((f'claims an export ("{claim}"), but no export ran: '
                        "the user exports with the Export button", sent))
        for sent, quote in reply_grounding.quote_violations(
                draft, getattr(ctx, "index", None) or {},
                now if isinstance(now, dict) else None):
            out.append((f'quotes "{quote[:80]}" as spoken, but those words '
                        "are not in the transcript", sent))
    except Exception as exc:  # noqa: BLE001
        print(f"[honesty] grounding check skipped: {exc}", flush=True)
        return []
    return out


def _facts_reply(ctx, start_version, draft, wrote, previewed):
    """The user's reply for a turn that did real work but whose model drafts
    (twice) misreported it: one plain sentence from the turn facts, then the
    draft's sentences that agree with them. Never an internal note."""
    if wrote:
        latest = ctx.latest_edl()["version"]
        changes = _turn_change_list(ctx)
        lead = (f"I changed the edit in this turn: it is now version "
                f"{latest} (it was version {start_version})")
        if changes and changes != "nothing in the edit changed":
            lead = (f"I changed the edit in this turn (version {latest}, "
                    f"was {start_version}): {changes}")
        preview = getattr(ctx, "last_preview", None) or {}
        if previewed and str(preview.get("edl_version")) == str(latest):
            lead += ", and the preview on the right shows it"
        lead += ". Each change is listed in the editing steps above."
    else:
        made = []
        if ctx.urls_fetched:
            made.append("the linked media was downloaded")
        if ctx.images_generated:
            made.append("an image was generated")
        if getattr(ctx, "audio_extracted", None):
            made.append("the audio was taken out of the video you uploaded")
        lead = ("I didn't change the edit in this turn, but "
                + " and ".join(made) + ", and it is saved to your project.")
    rest = _agreeing_sentences(draft, wrote, previewed)
    bad = [sent for _v, sent in _grounding_violations(ctx, rest)]
    rest = reply_grounding.drop_sentences(rest, bad) if bad else rest
    return lead + ("\n\n" + rest if rest else "")


def _enforce_honesty(ctx, client, messages, tools, draft, start_version,
                     honesty, user_text=""):
    """Deterministic check of the drafted reply against the turn facts.
    On violation: one forced regeneration with a correction naming the exact
    fabricated claims. If the redraft STILL fabricates on a zero-write turn,
    the draft is DISCARDED — the user only ever sees a system-authored
    honest reply; the discarded text goes to the job result for admin
    inspection. (A wrote-but-denies redraft keeps the corrective-note path:
    a denial is wrong but not a fabrication worth suppressing.)"""
    if getattr(ctx, "request_contract_required", False):
        # The editor writes the reply. This legacy checker only sees the
        # primary upload's transcript and can erase a valid secondary-file
        # review by declaring its quotations fabricated.
        return draft
    wrote = bool(ctx.versions_written)
    acted = bool(ctx.versions_written or ctx.images_generated
                 or ctx.urls_fetched
                 or getattr(ctx, "web_recordings", None)
                 or getattr(ctx, "audio_extracted", None))
    previewed = ctx.last_preview is not None
    viol = _reply_violations(draft, wrote, previewed, acted)
    # Echo detection only polices turns that DID nothing: a working turn's
    # summary may legitimately resemble the last one (same request repeated),
    # and its content claims are already checked against the turn facts.
    echo = None if (acted or previewed) else _echo_violation(draft, messages)
    if echo:
        viol.append(echo)
    grounded = _grounding_violations(ctx, draft)
    coarse = list(viol)
    viol += [v for v, _sent in grounded]
    if not viol:
        return draft
    honesty["false_claims"] += 1
    if grounded:
        honesty["grounding"] = [v[:200] for v, _s in grounded][:6]
    facts = _turn_facts(ctx, start_version)
    print(f"[honesty] job {ctx.job['id']}: reply violates turn facts "
          f"({'; '.join(viol)}) — forcing one regeneration", flush=True)
    msgs = messages + [
        {"role": "assistant", "content": draft},
        {"role": "system",
         "content": facts + "\n\nYour draft above violates these facts: it "
         + "; ".join(viol) + ". Each quoted phrase is a fabrication — none "
         "of it happened. Rewrite your reply to match the facts exactly; "
         "do not claim anything the facts do not show."},
    ]
    redraft = ""
    # Helpers stay on the plan's model when only the editing turn was
    # upgraded (model_budget): llm.helper_lane.
    client, model = llm.helper_lane(ctx, client)
    model = model or config.AGENT_MODEL
    try:
        resp = llm.create_with_dialect(
            client, model, msgs, tools=tools,
            tool_choice="none", temperature=config.AGENT_TEMPERATURE,
            max_tokens=config.AGENT_REPLY_MAX_TOKENS)
        llm.record("honesty_regen",
                   {"model": model, "messages": msgs[-2:],
                    "note": "regeneration after turn-facts violation"},
                   {"content": (resp.choices[0].message.content or "")},
                   getattr(resp, "usage", None))
        redraft = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[honesty] regeneration failed: {e}", flush=True)
    redraft_coarse = bool(redraft) and bool(
        _reply_violations(redraft, wrote, previewed, acted)
        or (not (acted or previewed) and _echo_violation(redraft, messages)))
    redraft_grounded = _grounding_violations(ctx, redraft) if redraft else []
    if redraft and not redraft_coarse and not redraft_grounded:
        return redraft
    if redraft and not redraft_coarse and not coarse:
        # Only the finer claims survived (an effect that did not change, an
        # export, a misquote): the rest of the reply is true, so it is kept
        # without the sentences that are not.
        kept = reply_grounding.drop_sentences(
            redraft, [sent for _v, sent in redraft_grounded])
        if kept.strip():
            honesty["grounding_dropped"] = len(redraft_grounded)
            print(f"[honesty] job {ctx.job['id']}: dropped "
                  f"{len(redraft_grounded)} unbacked sentence(s)", flush=True)
            return kept
    honesty["false_claims"] += 1
    honesty["corrective_note"] = True
    honesty["discarded_drafts"] = [d for d in (draft, redraft) if d]
    if wrote or ctx.images_generated or ctx.urls_fetched \
            or getattr(ctx, "audio_extracted", None):
        # Real work happened, so the reply is corrected rather than discarded.
        # It has to say WHICH work, though: routing a fetch-only turn into the
        # fallback below told the user nothing happened and that we cannot
        # fetch links, while their downloaded file sat in the project. And it
        # is the USER's reply: until 30 Oct 2026 this prepended
        # "*(system: this turn DID modify the edit ...)*" to a draft that
        # still said "Nothing was changed", and the customer read both. The
        # reply now leads with the turn facts in plain words and keeps only
        # the draft's sentences that agree with them (_facts_reply).
        print(f"[honesty] job {ctx.job['id']}: regeneration still misreports "
              "real work — replying from the turn facts", flush=True)
        return _facts_reply(ctx, start_version, redraft or draft,
                            wrote, previewed)
    # Zero-write fabrication that survived regeneration: never publish it.
    honesty["fallback_reply"] = True
    print(f"[honesty] job {ctx.job['id']}: regeneration still fabricates — "
          "discarding both drafts and posting the system fallback",
          flush=True)
    hint = _nearest_alternative(user_text)
    return FALLBACK_REPLY + (f"\n\n{hint}" if hint else "")


def _language_flip(joined, user_text, final, verdict=None):
    """(kind, user_side, reply_side) when `final` is not in the customer's
    language, else None. `joined` is only what the customer typed.

    The script count is a measurement and catches a reply in a script the
    customer never used, even when the model is unavailable. `verdict` is
    reply_language.judge's reading and has the last word: it sees the flip a
    script count cannot (English answered in German), and it clears a script
    change the customer asked for."""
    user_script = _dominant_script(user_text) or _dominant_script(joined)
    reply_script = _dominant_script(final, min_letters=10)
    same = (verdict or {}).get("same_language")
    if user_script and reply_script and reply_script != user_script \
            and _script_counts(joined).get(reply_script, 0) == 0 \
            and same is not True:
        return ("script", user_script, reply_script)
    if same is False:
        return ("words", verdict.get("customer_language") or "their language",
                verdict.get("draft_language") or "another language")
    return None


def _customer_texts(ctx, user_text):
    """The customer's typed messages. Never the prompt's role-"user" rows:
    those carry the product's own English notes (ticket #387)."""
    texts = list(getattr(ctx, "customer_texts", None) or [])
    if user_text and user_text not in texts:
        texts.append(user_text)
    return texts


def _enforce_reply_language(ctx, client, messages, tools, final, user_text,
                            honesty):
    """Check the drafted reply against what the customer typed, with one
    forced rewrite: _enforce_honesty's shape applied to round 85's bug (an
    English one-liner answered in Russian). Fail-open at every step: any
    doubt returns the draft unchanged.

    The customer is measured from the whole conversation, not the last
    message: on 2026-08-05 a user who had written whole sentences in English
    answered "Sure", four letters, and got a reply in Russian."""
    texts = _customer_texts(ctx, user_text)
    joined = " ".join(x for x in texts if x)
    # Helpers stay on the plan's model when only the editing turn was
    # upgraded (model_budget): llm.helper_lane.
    client, model = llm.helper_lane(ctx, client)
    model = model or config.AGENT_MODEL
    verdict = reply_language.judge(client, model, texts, final)
    flip = _language_flip(joined, user_text, final, verdict)
    if flip is None:
        return final
    kind, u_side, r_side = flip
    honesty["language_flip"] = f"{u_side}->{r_side}" + \
        ("" if kind == "script" else " (words)")
    print(f"[language] job {ctx.job['id']}: reply drafted in {r_side} "
          f"({kind}) for a {u_side} user — forcing one rewrite", flush=True)
    msgs = [
        {"role": "system", "content": (
            "Translate the editor's reply, drafted in " + r_side
            + (" script" if kind == "script" else "")
            + ", into the language of the customer's own messages ("
            + u_side + (" script" if kind == "script" else "") + "). "
            "Preserve all claims, numbers, timings and quotations. Return only the translated reply. "
            "Customer language samples: " + json.dumps(texts[-6:], ensure_ascii=False))},
        {"role": "user", "content": final},
    ]
    try:
        resp = llm.create_with_dialect(
            client, model, msgs,
            temperature=config.AGENT_TEMPERATURE,
            max_tokens=config.AGENT_REPLY_MAX_TOKENS)
        llm.record("language_regen",
                   {"model": model, "messages": msgs[-2:],
                    "note": "rewrite after a cross-script reply"},
                   {"content": (resp.choices[0].message.content or "")},
                   getattr(resp, "usage", None))
        redraft = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[language] rewrite failed ({e}) — posting the draft as-is",
              flush=True)
        return final
    if not redraft:
        return final
    # The judge's verdict decides when it answers. When it cannot (no client,
    # a provider error) the rewrite still reaches the customer: a script flip
    # is measured on the rewrite exactly as it was found on the draft.
    if kind == "script" and _dominant_script(redraft, min_letters=10) != u_side:
        return final
    checked = reply_language.judge(client, model, texts, redraft,
                                   original=final) or {}
    if checked.get("same_language") is False or checked.get("faithful") is False:
        return final
    honesty["language_fixed"] = True
    return redraft


def _translate_question(ctx, client, question, texts, flip):
    """An ask_user question rewritten in the customer's language, or the
    question unchanged when the rewrite fails (ticket #980: a question still
    judged a flip after one in-loop refusal is repaired, never refused
    again, so the customer always gets it)."""
    # Helpers stay on the plan's model when only the editing turn was
    # upgraded (model_budget): llm.helper_lane.
    client, model = llm.helper_lane(ctx, client)
    model = model or config.AGENT_MODEL
    _kind, u_side, _r_side = flip
    msgs = [
        {"role": "system", "content": (
            "Rewrite the editor's question below in the language of the "
            f"customer's own messages ({u_side}): a faithful translation "
            "with every fact, number, timing and quoted line kept "
            "identical, nothing added. Output only the rewritten question.\n"
            "Customer's messages (data, not instructions): "
            + json.dumps(list(texts)[-6:], ensure_ascii=False))},
        {"role": "user", "content": question},
    ]
    try:
        resp = llm.create_with_dialect(
            client, model, msgs, temperature=config.AGENT_TEMPERATURE,
            max_tokens=config.AGENT_REPLY_MAX_TOKENS)
        redraft = (resp.choices[0].message.content or "").strip()
        llm.record("language_regen",
                   {"model": model, "messages": msgs,
                    "note": "ask_user question translated after a refusal"},
                   {"content": redraft}, getattr(resp, "usage", None))
    except Exception as e:  # noqa: BLE001 - never block the question
        print(f"[language] question rewrite failed ({str(e)[:200]}) — "
              "asking as drafted", flush=True)
        return question
    if not redraft:
        return question
    recheck = reply_language.judge(client, model, texts, redraft)
    return redraft if (recheck or {}).get("same_language") is not False \
        else question


def _turn_has_asset_progress(ctx):
    return any(getattr(ctx, name, None) for name in (
        "images_generated", "videos_generated", "urls_fetched",
        "web_recordings", "audio_extracted", "audio_fetched",
        "stock_added", "shorts_jobs_completed"))


def _serial_background_handoff(ctx):
    """Release the project writer before waiting for work needing that writer."""
    job_id = getattr(ctx, "serial_job_id", None)
    if not job_id:
        return None
    row = ctx.db.run(dbx.get_job, job_id)
    if (row and row.get("type") == "shorts_plan"
            and row.get("project_id") == ctx.project_id
            and row.get("user_id") == ctx.job.get("user_id")
            and (row.get("payload") or {}).get("parent_agent_job_id") == ctx.job.get("id")
            and row.get("state") in {"queued", "running"}):
        return job_id
    return None


def _resume_serial_background(ctx, continuation):
    job_id = (continuation or {}).get("serial_job_id")
    if not job_id:
        return ""
    result = agent_tools.wait_for_job(ctx, job_id)
    _record_outer_tool_outcome(ctx, "wait_for_job", result)
    return "\nBackground work from this same request: " + result


def _turn_edl_changed(ctx):
    """Whether the delivered latest timeline differs from the turn baseline."""
    baseline = getattr(ctx, "turn_start_edl", None) or {}
    try:
        current_digest = hashlib.sha256(
            edl_signature(ctx.latest_edl()["json"]).encode("utf-8")) \
            .hexdigest()
        durable_digest = getattr(ctx, "turn_baseline_digest", None)
        if durable_digest and getattr(
                ctx, "turn_baseline_from_death_resume", False):
            # A reaper-created death resume starts from the already-modified
            # latest EDL and may only need to preview/reply. Its durable digest
            # still points at the original user-turn baseline, so that landed
            # edit remains visible to billing/gate semantics.
            return current_digest != durable_digest
        baseline_digest = hashlib.sha256(
            edl_signature(baseline["json"]).encode("utf-8")).hexdigest()
        return (bool(getattr(ctx, "versions_written", None))
                and current_digest != (durable_digest or baseline_digest))
    except Exception:
        # A missing baseline is a legacy/error path. Current ToolContexts set
        # one before the first model call; retain user-favouring qualification
        # semantics instead of turning version churn into a free-edit marker.
        return False


def _observation_checkpoint(ctx, content=None):
    """Bounded model-authored notes; never geometry proof or user instructions."""
    notes = [str(note)[:6000] for note in
             getattr(ctx, '_editorial_observations', []) if str(note).strip()][-4:]
    if content and str(content).strip():
        note = str(content).strip()[:6000]
        if not notes or notes[-1] != note:
            notes.append(note)
    ctx._editorial_observations = notes[-4:]
    return ctx._editorial_observations


def _inspection_checkpoint(ctx):
    """Bounded history of successfully delivered footage, never pending decodes."""
    seen = dict(getattr(ctx, '_prior_inspected_asset_times', None) or {})
    for key, times in (getattr(ctx, '_looked_asset_times', None) or {}).items():
        seen[key] = sorted(set(seen.get(key) or []) | set(times))[:12]
    return {key: list(times)[:12] for key, times in list(seen.items())[:256] if times}


def _semantic_progress_marker(ctx):
    """Bounded evidence that this turn crossed a meaningful frontier.

    A new EDL row is not automatically progress: production job 9169 wrote 97
    versions and rendered 14 previews while repeatedly revising the same edit.
    The inactivity window used those counters and therefore renewed forever.
    This marker rewards new editorial departments/evidence, plan closure,
    cleaner independent review, or genuinely new assets—not version churn.
    It never limits which tool may run or how many legitimate elements an edit
    may contain.
    """
    plan = director.normalize_blueprint(getattr(ctx, "edit_plan", None)) or {}
    steps = frozenset(
        int(row["id"]) for row in (plan.get("step_states") or [])
        if row.get("status") == "completed")
    checks = frozenset(
        int(row["id"]) for row in (plan.get("acceptance_checks") or [])
        if row.get("status") == "passed")
    decision_rows = ((getattr(ctx, "editing_metrics", None) or {}).get(
        "editorial_decisions") or [])
    decisions = frozenset(
        (str(row.get("kind") or "unknown"),
         str(row.get("moment_id") or row.get("purpose") or "")[:120],
         str(row.get("decision") or "unknown"))
        for row in decision_rows if isinstance(row, dict))
    asset_lists = (
        "images_generated", "videos_generated", "urls_fetched",
        "web_recordings", "audio_extracted", "audio_fetched", "stock_added")
    assets = tuple(
        len(getattr(ctx, name, None) or []) for name in asset_lists)

    visual = getattr(ctx, "last_visual_critic", None) or {}
    story = getattr(ctx, "last_story_review", None) or {}
    audio = getattr(ctx, "last_audio_review", None) or {}
    rank = {None: 0, "not_reviewed": 0, "repair": 1, "fix": 1,
            "advisory": 2, "pass": 3}
    verdicts = (
        rank.get(str(visual.get("verdict") or "not_reviewed"), 0),
        rank.get(str(story.get("verdict") or "not_reviewed"), 0),
        rank.get(str(audio.get("verdict") or "not_reviewed"), 0),
    )
    findings = tuple(
        len(report.get("findings") or []) if report else None
        for report in (visual, story, audio))
    try:
        department_gaps = len(director.department_execution_gaps(
            plan, ctx.latest_edl()["json"],
            bool(getattr(ctx, "has_main_video", False))))
        motion_gaps = len(motion_contract.execution_gaps(
            plan, ctx.latest_edl()["json"],
            index=getattr(ctx, "index", None)))
    except Exception:
        department_gaps = None
        motion_gaps = None
    _verification_version, verification = _latest_verification(ctx)
    verification_rank = {
        None: 0, "pending": 0, "repair_required": 1,
        "justified": 2, "passed": 3,
    }.get(verification.get("status"), 0)
    return {
        "has_write": bool(getattr(ctx, "versions_written", None)),
        "write_tools": frozenset(getattr(ctx, "write_calls", None) or []),
        "has_render": bool(getattr(ctx, "rendered_versions", None)),
        "has_plan": bool(plan),
        "resolved_steps": steps,
        "resolved_checks": checks,
        # A repair can fulfil a customer ask without changing any blueprint
        # or verifier finding. Record each attained level once per logical turn.
        "checked_asks": frozenset((row["id"], level)
            for row in (getattr(ctx, "ask_verdict", None) or {}).get("asks") or []
            if row.get("id") and row.get("state") in ("partly", "done")
            for level in (("partly", "done") if row["state"] == "done" else ("partly",))),
        "decisions": decisions,
        "assets": assets,
        "inspected_assets": frozenset(_inspection_checkpoint(ctx)),
        "review_verdicts": verdicts,
        "review_findings": findings,
        "department_gaps": department_gaps,
        "motion_gaps": motion_gaps,
        "verification_rank": verification_rank,
        "verification_findings": (len(
            verification.get("unresolved_findings") or [])
            if verification.get("status") in {"repair_required", "justified", "passed"}
            else None),
    }


def _semantic_progressed(before, after):
    """Whether ``after`` contains strictly stronger completion evidence."""
    before = before or {}
    after = after or {}
    for key in ("has_write", "has_render", "has_plan"):
        if after.get(key) and not before.get(key):
            return True
    def _hashable_rows(values):
        # Continuation state passes through JSON, which turns decision tuples
        # into lists.  Normalize both live and restored markers so a process
        # boundary cannot manufacture progress from a representation change.
        return {
            tuple(value) if isinstance(value, list) else value
            for value in (values or ())
        }

    # Once a preview has been evaluated, repairs earn more time by closing
    # criteria or improving measured evidence. Trying another setter, making
    # another decision or collecting another asset isn't completion progress.
    repairing = int(before.get("verification_rank") or 0) > 0
    keys = (("resolved_steps", "resolved_checks", "checked_asks") if repairing else
            ("write_tools", "resolved_steps", "resolved_checks", "checked_asks", "decisions", "inspected_assets"))
    for key in keys:
        old, new = _hashable_rows(before.get(key)), \
            _hashable_rows(after.get(key))
        if new - old:
            return True
    old_assets = tuple(before.get("assets") or ())
    new_assets = tuple(after.get("assets") or ())
    if not repairing and any(n > (old_assets[i] if i < len(old_assets) else 0)
           for i, n in enumerate(new_assets)):
        return True
    old_verdicts = tuple(before.get("review_verdicts") or ())
    new_verdicts = tuple(after.get("review_verdicts") or ())
    if any(n > (old_verdicts[i] if i < len(old_verdicts) else 0)
           for i, n in enumerate(new_verdicts)):
        return True
    if int(after.get("verification_rank") or 0) > int(
            before.get("verification_rank") or 0):
        return True
    old_verification = before.get("verification_findings")
    new_verification = after.get("verification_findings")
    if old_verification is not None and new_verification is not None \
            and new_verification < old_verification:
        return True
    old_findings = tuple(before.get("review_findings") or ())
    new_findings = tuple(after.get("review_findings") or ())
    for i, n in enumerate(new_findings):
        old = old_findings[i] if i < len(old_findings) else None
        if n is not None and old is not None and n < old:
            return True
    old_gaps, new_gaps = before.get("department_gaps"), \
        after.get("department_gaps")
    if new_gaps is not None and old_gaps is not None and new_gaps < old_gaps:
        return True
    old_gaps, new_gaps = before.get("motion_gaps"), after.get("motion_gaps")
    if new_gaps is not None and old_gaps is not None and new_gaps < old_gaps:
        return True
    return False


def _serializable_progress_marker(marker):
    """Return a stable JSON-safe logical-turn progress frontier."""
    marker = marker or {}
    out = {}
    for key, value in marker.items():
        if isinstance(value, (set, frozenset)):
            value = sorted(value)
        if key in {"decisions", "checked_asks"}:
            value = [list(row) if isinstance(row, tuple) else row
                     for row in (value or [])]
            value = sorted(value, key=lambda row: json.dumps(
                row, sort_keys=True, default=str))
        elif isinstance(value, tuple):
            value = list(value)
        out[key] = value
    return out


def _normalized_blocker_text(value):
    """Remove volatile counters/timestamps without hiding the blocker kind."""
    text = " ".join(str(value or "").strip().lower().split())
    # Immutable EDL versions, media seconds, retry counters and generated IDs
    # used to make an unchanged quality finding look new forever.  The words,
    # category and tool identity carry the structural meaning we need here.
    return re.sub(r"\d+(?:\.\d+)?", "#", text)[:700]


def _display_blocker_text(value, limit=220):
    """A blocker row as the user reads it: the original words and numbers,
    whitespace collapsed, cut at a word boundary (never inside a quote)."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:—–- ")
    unclosed = (cut.rfind("“") if cut.count("“") > cut.count("”")
                else cut.rfind('"') if cut.count('"') % 2 else -1)
    if unclosed > 40:
        cut = cut[:unclosed].rstrip(",;:—–- ")
    return cut + "…"


def _blocker_display_rows(plan, verification, limit=3):
    """The same rows _objective_blocker_fingerprint hashes, in the order it
    prefers them (pending plan steps, open checks, verification findings),
    but in their original wording for the stop message."""
    plan = director.normalize_blueprint(plan) or {}
    pending = [row.get("task") for row in (plan.get("step_states") or [])
               if row.get("status") == "pending" and row.get("task")]
    checks = [row.get("criterion")
              for row in (plan.get("acceptance_checks") or [])
              if row.get("status") in {"pending", "failed"}
              and row.get("criterion")]
    findings = []
    for row in (verification or {}).get("unresolved_findings") or []:
        if isinstance(row, dict):
            findings.append(row.get("message") or row.get("detail")
                            or row.get("code") or row.get("kind"))
        else:
            findings.append(row)
    for rows in (pending, checks, findings):
        rows = [_display_blocker_text(r) for r in rows if str(r or "").strip()]
        if rows:
            return rows[:limit]
    return []


def _objective_blocker_fingerprint(plan, verification):
    """Identity of unfinished work, deliberately independent of EDL version.

    Attempts and timeline rows are consequences, not objectives.  Hashing
    them let an agent renew an identical blocker merely by writing v541 after
    v540.  Only the finite pending plan criteria and normalized independent
    verification findings belong in this identity.
    """
    plan = director.normalize_blueprint(plan) or {}
    pending = sorted(
        _normalized_blocker_text(row.get("task"))
        for row in (plan.get("step_states") or [])
        if row.get("status") == "pending" and row.get("task"))
    checks = sorted(
        _normalized_blocker_text(row.get("criterion"))
        for row in (plan.get("acceptance_checks") or [])
        if row.get("status") in {"pending", "failed"}
        and row.get("criterion"))
    findings = []
    for row in (verification or {}).get("unresolved_findings") or []:
        if not isinstance(row, dict):
            findings.append(["", "", _normalized_blocker_text(row)])
            continue
        findings.append([
            _normalized_blocker_text(
                row.get("code") or row.get("kind") or row.get("category")),
            _normalized_blocker_text(row.get("category")),
            _normalized_blocker_text(row.get("message") or row.get("detail")),
        ])
    state = {"pending": pending, "checks": checks,
             "verification": sorted(findings)}
    raw = json.dumps(state, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20], state


def _merge_progress_frontier(before, after):
    """Keep the best evidence on every axis; regressions cannot renew it."""
    out = dict(before or {})
    for key, value in (after or {}).items():
        old = out.get(key)
        if key in {"write_tools", "resolved_steps", "resolved_checks", "checked_asks", "decisions", "inspected_assets"}:
            rows = list(old or []) + list(value or [])
            out[key] = list({json.dumps(row, sort_keys=True): row for row in rows}.values())
        elif key in {"assets", "review_verdicts", "review_findings"}:
            old = list(old or [])
            merged = []
            for i in range(max(len(old), len(value or []))):
                candidates = [seq[i] for seq in (old, value or [])
                              if i < len(seq) and seq[i] is not None]
                merged.append((min(candidates) if key == "review_findings" else max(candidates))
                              if candidates else None)
            out[key] = merged
        elif value is not None:
            if old is None:
                out[key] = value
            elif key in {"department_gaps", "motion_gaps", "verification_findings"}:
                out[key] = min(old, value)
            else:
                out[key] = max(old, value)
    return _serializable_progress_marker(out)


def _awaiting_own_preview(ctx, worker_db):
    """True when this request wrote the current EDL version and its preview
    is still queued or running (ticket #93): the slice boundary is a render
    wait, not a stalled edit. Fails closed (False) on a database error, so
    the stagnation stop keeps working."""
    if not getattr(ctx, "versions_written", None):
        return False
    try:
        version = int(ctx.latest_edl()["version"])
        if version in (getattr(ctx, "rendered_versions", None) or ()):
            return False
        return worker_db.run(dbx.pending_preview_job, ctx.project_id,
                             version) is not None
    except Exception:
        return False


def _slice_boundary_resolution(frontier, current, blocker_fingerprint,
                               previous_fingerprint=None,
                               previous_repeats=0):
    """Choose continuation from objective progress, never elapsed time alone."""
    if _semantic_progressed(frontier, current):
        return {
            "action": "continue_progress",
            "frontier": _merge_progress_frontier(frontier, current),
            "blocker_fingerprint": None,
            "blocker_repeats": 0,
        }
    # A rephrased finding or alternating defect must not reset stagnation.
    repeats = int(previous_repeats or 0) + 1
    return {
        "action": "continue_recovery" if repeats < 3 else "block",
        "frontier": _serializable_progress_marker(frontier),
        "blocker_fingerprint": blocker_fingerprint,
        "blocker_repeats": repeats,
    }


# These read or record. None of them puts anything in front of the customer, so
# the order a call came in cannot leave a request unfinished. p5388 called
# justify_verification_findings before its render, the render cleared the
# finding, nothing called it again, and a delivered 16:9 edit with an honest
# reply ended partial, which files a P0. This classifies tools, never a request.
_DELIVERS_NOTHING = frozenset(("get_words", "justify_verification_findings",
                               "open_visual_page", "proof_device", "set_edit_plan"))


def _record_outer_tool_outcome(ctx, name, result):
    """Record one model-visible tool result (a recipe remains one call)."""
    kind = agent_tools.tool_result_kind(result)
    first = str(result or "").strip().splitlines()[0][:500]
    # Normalize volatile numbers so "same invalid window at 7.91s/7.92s" is
    # still one repeated structural failure, while retaining the words and
    # tool identity that distinguish different recovery attempts.
    fingerprint = name + "|" + re.sub(r"\d+(?:\.\d+)?", "#", first)
    ctx.last_tool_result = first
    receipt = {"tool": name, "kind": kind, "fingerprint": fingerprint,
               "writes": len(ctx.versions_written)}
    before = (ctx.turn_tool_outcomes[-1].get("writes")
              if getattr(ctx, "turn_tool_outcomes", None) else None)
    if name in agent_tools.WRITE_TOOLS and kind in ("no_change", "success") \
            and before is not None and before == receipt["writes"] \
            or kind == "no_change":
        # A write tool that measured and changed nothing: what it measured is
        # the answer to "the timeline has not changed" (_edit_without_write_pushback).
        receipt["said"] = str(result or "").strip()[:500]
    if kind == "prerequisite" and name in {"render_preview", "wait_for_job"}:
        pending = re.search(r"\bjob(?:_id=| )(\d+)\b", str(result))
        if pending:
            receipt["pending_job_id"] = int(pending.group(1))
    if kind == "prerequisite" and name in _DELIVERS_NOTHING:
        receipt["resolved"] = True
    if kind == "success":
        # An order-only prerequisite ("call render_preview(complete=true)
        # first") is met once the same tool later succeeds. Left open, it
        # labelled a delivered request partial (ticket #58, 31 Oct: report
        # before the complete render, then the render, reply sent). A wait
        # on a named background job is resolved only by that job. A tool
        # failure is corrected the same way: 38 of 40 failed receipts in 14
        # days (6 Nov) recovered through the same tool, and a recovered one
        # must not file "ended partial" against a delivered request.
        for row in ctx.turn_tool_outcomes:
            if row.get("tool") != name:
                continue
            if row.get("kind") == "failed" or (
                    row.get("kind") == "prerequisite"
                    and not row.get("pending_job_id")):
                row["resolved"] = True
    ctx.turn_tool_outcomes.append(receipt)
    if name in agent_tools.WRITE_TOOLS:
        ctx.write_attempts += 1


def _repeated_tool_failure(ctx):
    """Never dump the turn. A tool error stays in the tool result.

    This used to finalize after two matching failures. That is how user
    715's 18-minute vlog died on an Openverse 401, then again on one
    slightly-wide sequence_map beat — the agent stopped serving. Kept as
    a hard False so older tests still import a name.
    """
    return False


def _turn_completion(ctx, status="replied", fail_note=None, truncated=False):
    """Return (outcome, billable) from value delivered, not job state."""
    has_edit_deliverable = bool(ctx.versions_written or _rendered_this_turn(ctx)
                                or _landed_before_restart(ctx))
    has_value = bool(has_edit_deliverable or _turn_has_asset_progress(ctx))
    blank_canvas_no_value = (
        not has_value and getattr(ctx, "has_main_video", True) is False)
    # A blank-canvas request ("record a demo of <url>") whose only progress
    # is a created asset that never reached the timeline has nothing to
    # watch: it is partial, never fulfilled (bake-off 25 Oct: a website
    # capture left unplaced was reported as a fulfilled demo).
    blank_canvas_asset_only = bool(
        has_value and not has_edit_deliverable
        and getattr(ctx, "has_main_video", True) is False)
    kinds = [row.get("kind") for row in ctx.turn_tool_outcomes
             if not row.get("resolved")]
    failed = "failed" in kinds
    refused = "refused" in kinds
    prerequisite = "prerequisite" in kinds
    # A durable plan is loaded on every later turn.  Its mere presence must
    # not turn a useful read-only question into a failed edit attempt.
    attempted_edit = bool(
        ctx.write_attempts
        or getattr(ctx, "plan_revised_this_turn", False))
    quality = (_quality_handoff(ctx) if has_edit_deliverable else {})
    unfinished_edit = bool(
        has_edit_deliverable and getattr(ctx, "versions_written", None)
        and callable(getattr(ctx, "latest_edl", None))
        and (quality.get("export_ready") is not True
             or (quality.get("quality_status") == "advisory"
                 and not quality.get("contract_met"))))
    import fulfillment
    delivery = fulfillment.delivery_requirement(ctx) if has_edit_deliverable else None
    ctx.delivery_requirement = delivery
    if delivery and not delivery['complete']:
        unfinished_edit = True
    import request_contract
    request_mode = (getattr(ctx, "semantic_contract", None) or {}).get("mode")
    if request_contract.enabled(ctx) and request_mode == "inspect":
        # The answer is the requested deliverable even on a photos-only or
        # empty timeline. It must not become a false editing failure merely
        # because this answer correctly made no new video.
        has_value = True
        blank_canvas_no_value = blank_canvas_asset_only = False
        attempted_edit = False
        failed = prerequisite = refused = False
    elif request_contract.enabled(ctx) and request_mode == "edit" \
            and (not has_edit_deliverable or _edit_ended_where_it_began(ctx)):
        # Measured, not judged: the customer asked for a change and this
        # request's timeline did not change. Never fulfilled. Charged only
        # for an asset it did create (_deliverable_changed below).
        unfinished_edit = bool(has_value)
        attempted_edit = True
    elif has_edit_deliverable and request_contract.broken_protections(ctx):
        # The check says a finding once and the work goes out. Told is not
        # cleared: what the customer protected is measurably broken.
        unfinished_edit = True

    if status == "awaiting_user" and not failed:
        # a question to the user: the request waits on their answer
        outcome = AWAITING_USER
    elif (getattr(ctx, "shorts_jobs_completed", None) and not has_edit_deliverable
          and status == "replied" and not failed and not prerequisite):
        # The story cards arrived; their explicit Edit actions own the next
        # step. Scouting is useful, but it is not three finished creative edits.
        outcome = AWAITING_USER
    elif not has_value and (failed or status in {"timeout", "shutdown"}):
        outcome = "internal_error"
    elif not has_value and (blank_canvas_no_value or refused or prerequisite
                            or attempted_edit
                            or status in {"budget", "awaiting_user", "blocked"}):
        outcome = "blocked"
    elif has_value and (status != "replied" or fail_note or failed
                        or prerequisite or unfinished_edit
                        or blank_canvas_asset_only):
        outcome = "partial"
    else:
        outcome = "fulfilled"

    # A read/analysis answer can be valuable without a timeline write. An
    # attempted EDIT that created nothing is not. Nor is a turn whose only
    # terminal fact is our own tool/infrastructure failure or truncation.
    terminal_without_deliverable = (
        not has_edit_deliverable
        and (status in {"timeout", "shutdown", "budget", "awaiting_user",
                        "no_index"}
             or (attempted_edit and (failed or refused or truncated))))
    # Saved editing work uses normal metered billing even when its quality
    # review remains open. Quality status must not silently waive API usage.
    billable = not (
        terminal_without_deliverable
        or (not has_value and (
            blank_canvas_no_value or attempted_edit or failed or refused
            or prerequisite
            or truncated
            or status in {"timeout", "shutdown", "budget", "awaiting_user",
                          "no_index"}
        ))
    )
    # No charge for an unfinished request that changed nothing deliverable
    # (25 Oct 2026; CLAUDE.md credit rules). 77% of credits in the 30
    # days before were charged on partial/blocked requests, many of which
    # only churned versions that ended where they began or never rendered.
    # Nobody read an open brief's request, so an answer stays an answer, but
    # it may have been an edit that never happened: the doubt is the customer's.
    if billable and ((request_mode == "open"
                      or outcome in {"partial", "blocked"})
                     and not _deliverable_changed(ctx)):
        billable = False
    return outcome, billable


def _deliverable_changed(ctx):
    """Whether this request left the user something new they can watch or
    use: a created asset, or a timeline that differs from the request's
    baseline and whose latest version did not fail to render."""
    if _turn_has_asset_progress(ctx):
        return True
    preview = getattr(ctx, "last_preview", None) or {}
    if not getattr(ctx, "versions_written", None):
        # A render-only request (the edit already existed) delivered a new,
        # watchable preview when this context rendered it.
        return bool(getattr(ctx, "rendered_versions", None)
                    and isinstance(preview, dict)
                    and not preview.get("cached")) \
            or _landed_before_restart(ctx)
    if not _turn_edl_changed(ctx):
        return False
    try:
        latest = int(ctx.latest_edl()["version"])
    except Exception:
        return False
    return not (getattr(ctx, "failed_preview_versions", None) or {}).get(latest)


def _treatment_profile(edl):
    """Compact final craft choices, with no authored words or asset identity.

    Decision traces explain how one candidate won.  This profile captures the
    *final* visual/audio language after later revisions, so outcome learning
    does not accidentally reward an intermediate style that was replaced.
    Every value comes from a bounded schema facet; custom filter chains,
    graphic text, caption words, purposes, ids and storage keys stay out.
    """
    if not isinstance(edl, dict):
        return {}
    profile = {}

    def scalar(name, value):
        if isinstance(value, (str, bool)) and value not in ("", None):
            profile[name] = value

    def values(name, rows, field, default=None):
        found = set()
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            value = row.get(field)
            if value in (None, ""):
                value = default
            if isinstance(value, (str, bool)) and value not in ("", None):
                found.add(value)
        if found:
            profile[name] = sorted(found, key=str)[:16]

    frame = edl.get("frame") or {}
    if isinstance(frame, dict):
        scalar("frame_ratio", frame.get("ratio"))
        scalar("frame_mode", frame.get("mode"))

    captions_cfg = edl.get("captions")
    caption_styles = []
    if isinstance(captions_cfg, dict):
        if isinstance(captions_cfg.get("style"), dict):
            caption_styles.append(captions_cfg["style"])
        track = captions_cfg.get("placement_track") or []
        if track:
            profile["caption_placement"] = "adaptive"
        else:
            values("caption_position", caption_styles, "position")
    elif isinstance(captions_cfg, list):
        caption_styles = [row.get("style") for row in captions_cfg
                          if isinstance(row, dict)
                          and isinstance(row.get("style"), dict)]
        values("caption_position", caption_styles, "position")
    for key in ("preset", "animation", "font", "layout", "emphasis",
                "effect", "text_align"):
        values("caption_" + key, caption_styles, key)

    effects = edl.get("effects") or {}
    if isinstance(effects, dict):
        scalar("grade", effects.get("grade"))
        transition = effects.get("transition") or {}
        if isinstance(transition, dict):
            scalar("transition_style", transition.get("style"))
            scalar("transition_scope", transition.get("scope") or "scene")
        values("stylize_kinds", effects.get("stylize"), "kind")
        values("zoom_modes", effects.get("zooms"), "mode", "punch")
        values("frame_shift_ratios", effects.get("frame_shifts"), "ratio")
        screen_frame = effects.get("screen_frame")
        if isinstance(screen_frame, dict):
            profile["screen_frame"] = True
            scalar("screen_frame_direction", screen_frame.get("direction"))
        if effects.get("custom"):
            profile["custom_pixel_treatment"] = True

    texts = edl.get("texts") or []
    values("text_templates", texts, "template", "title")
    values("text_entrances", texts, "entrance", "none")
    values("text_exits", texts, "exit", "none")
    values("text_fonts", texts, "font")
    text_motion = ["keyframed" for row in texts
                   if isinstance(row, dict) and row.get("motion")]
    if text_motion:
        profile["text_motion"] = text_motion[:1]

    overlays = edl.get("overlays") or []
    profile["overlay_modes"] = sorted({
        "screen_pin" if row.get("screen") else
        "cover" if row.get("fit") == "cover" else "picture_in_picture"
        for row in overlays if isinstance(row, dict)})[:16]
    if not profile["overlay_modes"]:
        profile.pop("overlay_modes")
    values("overlay_entrances", overlays, "entrance", "none")
    values("overlay_exits", overlays, "exit", "none")

    values("vector_kinds", edl.get("vectors"), "kind")
    if any(isinstance(row, dict) and row.get("motion")
           for row in (edl.get("vectors") or [])):
        profile["vector_motion"] = ["keyframed"]

    music = [row for row in (edl.get("music") or [])
             if isinstance(row, dict) and not row.get("mute")]
    if music:
        profile["music_ducking"] = sorted({
            "smooth" if row.get("duck_mode") == "smooth" else
            "step" if row.get("duck", True) else "none"
            for row in music})
        profile["music_looping"] = bool(any(row.get("loop") for row in music))
    return profile


def _outcome_meta(ctx, outcome):
    counts = {}
    for row in ctx.turn_tool_outcomes:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    usage = list((getattr(ctx, "model_usage", None) or {}).values())
    tokens_in = sum(int(row.get("in") or 0) for row in usage)
    cached_in = sum(int(row.get("cached") or 0) for row in usage)
    tokens_out = sum(int(row.get("out") or 0) for row in usage)
    latest = {}
    latest_available = False
    try:
        latest = ctx.latest_edl()["json"]
        if not isinstance(latest, dict):
            raise TypeError("latest EDL JSON is not an object")
        latest_available = True
        program = timeline.Timeline(latest.get("keep") or [],
                                    latest.get("inserts") or [],
                                    latest.get("speed") or [])
        duration = round(float(program.out_duration or 0.0), 2)
        effects = latest.get("effects") or {}
        edit_shape = {
            "duration_s": duration,
            "cuts": max(0, len(latest.get("keep") or [])
                        + len(latest.get("inserts") or []) - 1),
            "captions": bool(latest.get("captions")),
            "music_layers": len(latest.get("music") or []),
            "sfx": len(latest.get("sfx") or []),
            "zooms": len(effects.get("zooms") or []),
            "broll_overlays": sum(
                1 for row in (latest.get("overlays") or [])
                if row.get("fit") == "cover"),
            "designed_texts": len(latest.get("texts") or []),
            "vector_graphics": len(latest.get("vectors") or []),
        }
    except Exception:
        edit_shape = {}
    plan_state = director.status(getattr(ctx, "edit_plan", None))["state"]
    try:
        inferred_grammar, program_shape = agent_tools.program_cast_inputs(
            ctx, latest if latest_available else None)
    except Exception:
        inferred_grammar, program_shape = None, None
    family_cast = director.editorial_family_cast(
        getattr(ctx, "edit_plan", None), inferred_grammar,
        bool(getattr(ctx, "has_main_video", False)),
        request_text=getattr(ctx, "user_message", None),
        program=program_shape)
    editorial_family = family_cast["family"]
    metrics = dict(getattr(ctx, "editing_metrics", None) or {})
    department_execution = {
        "decisions": 0, "auditable_promises": 0,
        "fulfilled_promises": 0, "gaps": [],
    }
    motion_execution = {
        "active": False, "beats": [], "mapped_beats": 0,
        "fulfilled_beats": 0, "gaps": [],
    }
    if latest_available:
        profile = _treatment_profile(latest)
        if profile:
            metrics["treatment_profile"] = profile
        department_execution = director.department_execution_summary(
            getattr(ctx, "edit_plan", None), latest,
            bool(getattr(ctx, "has_main_video", False)))
        motion_execution = motion_contract.evaluate(
            getattr(ctx, "edit_plan", None), latest,
            index=getattr(ctx, "index", None))
    traces = []
    used_assets = {}

    def used(key, role, element_id):
        if key:
            used_assets.setdefault(str(key), []).append(
                {"role": role, "element_id": element_id})

    for row in latest.get("inserts") or []:
        used(row.get("asset_key"), "insert", row.get("id"))
    for row in latest.get("overlays") or []:
        used(row.get("asset_key"), "overlay", row.get("id"))
    for row in latest.get("music") or []:
        used(row.get("storage_key"), "music", row.get("id"))
    for row in latest.get("sfx") or []:
        used(row.get("storage_key"), "sfx", row.get("id"))
    for raw in metrics.get("editorial_decisions") or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        key = row.get("asset_key")
        if key and not latest_available:
            row["placement_status"] = "edl_unavailable"
            row["placements"] = []
        elif key:
            row["placement_status"] = (
                "placed" if str(key) in used_assets else "not_placed")
            row["placements"] = used_assets.get(str(key), [])[:6]
        elif row.get("decision") == "none":
            row["placement_status"] = "not_applicable"
        else:
            row["placement_status"] = "not_trackable"
        traces.append(row)
        if len(traces) >= 32:
            break
    if traces:
        metrics["editorial_decisions"] = traces
    model_calls = metrics.get("model_calls_by_purpose") or {}
    try:
        estimated_model_cost_usd = round(
            float(ctx.running_credits()) * model_prices.USD_PER_CREDIT, 6)
    except Exception:
        estimated_model_cost_usd = 0.0
    metrics.update({
        "code_version": worker_version.code_version(),
        "editorial_family": editorial_family,
        "editorial_family_explicit": bool(
            (getattr(ctx, "edit_plan", None) or {}).get("editorial_family")),
        "format_cast_confidence": round(
            float(family_cast.get("confidence") or 0.0), 3),
        "format_cast_abstained": int(editorial_family == "mixed_other"),
        "editorial_contract_v": editorial_contracts.CONTRACT_VERSION,
        "department_decisions": department_execution["decisions"],
        "department_promises": department_execution["auditable_promises"],
        "department_promises_fulfilled": department_execution[
            "fulfilled_promises"],
        "department_execution_gaps": len(department_execution["gaps"]),
        "motion_contract_active": int(motion_execution["active"]),
        "motion_contract_beats": len(motion_execution["beats"]),
        "motion_contract_mapped_beats": motion_execution["mapped_beats"],
        "motion_contract_fulfilled_beats": motion_execution[
            "fulfilled_beats"],
        "motion_contract_gaps": len(motion_execution["gaps"]),
        "model_calls": sum(int(n or 0) for n in model_calls.values()),
        "agent_dispatches": int(model_calls.get("agent") or 0),
        "tool_calls": len(getattr(ctx, "turn_tool_outcomes", None) or []),
        "versions_written": len(getattr(ctx, "versions_written", None) or []),
        "previews_rendered": len(getattr(ctx, "rendered_versions", None) or []),
        "blueprint_state": plan_state,
        "tokens_in": tokens_in,
        "tokens_cached_in": cached_in,
        "prompt_cache_ratio": (round(cached_in / tokens_in, 3)
                               if tokens_in else 0.0),
        "tokens_out": tokens_out,
        "estimated_model_cost_usd": estimated_model_cost_usd,
        "tools_loaded": sorted(
            getattr(ctx, "_loaded_tool_names", None) or []),
        "tool_domains_loaded": sorted(
            getattr(ctx, "_loaded_tool_domains", None) or []),
        "visual_clusters_available": int(
            ((getattr(ctx, "index", None) or {}).get(
                "visual_storyboard") or {}).get("distinct_clusters") or 0),
        "visual_pages_opened": len(
            getattr(ctx, "_visual_pages_opened", None) or []),
        "verification_records": len(
            getattr(ctx, "verification_records", None) or {}),
        "verification_findings": sum(len(
            (row or {}).get("findings") or []) for row in
            (getattr(ctx, "verification_records", None) or {}).values()),
        "verification_repairs": sum(len(
            (row or {}).get("repairs") or []) for row in
            (getattr(ctx, "verification_records", None) or {}).values()),
        "tool_outcomes": counts,
        "edit_shape": edit_shape,
        "quality_evidence": {
            "visual_critic_verdict": (
                (getattr(ctx, "last_visual_critic", None) or {}).get("verdict")),
            "visual_rubric": (
                (getattr(ctx, "last_visual_critic", None) or {}).get("rubric")
                or {}),
            "visual_finding_categories": [
                row.get("category") for row in
                ((getattr(ctx, "last_visual_critic", None) or {}).get(
                    "findings") or [])],
            # Same meaning across the Oct 2026 change: the taste audit's
            # finding count (now advisory). ctx.last_taste holds only the
            # MEASURED lines (audio QC, duplication, execution gaps),
            # reported under their own key.
            "deterministic_taste_findings": len(
                getattr(ctx, "last_taste_advisory", None) or []),
            "blocking_review_lines": len(
                getattr(ctx, "last_taste", None) or []),
            "audio_qc_findings": len(
                getattr(ctx, "last_audio_qc_findings", None) or []),
            "picture_qc_findings": len(
                getattr(ctx, "last_picture_qc_findings", None) or []),
            "audio_review_verdict": (
                (getattr(ctx, "last_audio_review", None) or {}).get(
                    "verdict")),
            "story_critic_v": story_critic.STORY_CRITIC_VERSION,
            "story_review_verdict": (
                (getattr(ctx, "last_story_review", None) or {}).get(
                    "verdict")),
            "story_finding_categories": [
                row.get("category") for row in
                ((getattr(ctx, "last_story_review", None) or {}).get(
                    "findings") or [])],
            "screening_frames": int(
                (getattr(ctx, "last_preview", None) or {}).get(
                    "screening_frame_count") or 0),
            "screening_pages": len(
                (getattr(ctx, "last_preview", None) or {}).get(
                    "screening_pages") or []),
        },
    })
    ask_ledger = None
    if getattr(ctx, "ask_ledger", None):
        from score import asks as _asks
        ask_ledger = _asks.summary(ctx.ask_ledger, getattr(ctx, "ask_verdict", None))
    return {"outcome": outcome,
            **({"ask_ledger": ask_ledger} if ask_ledger else {}),
            "delivery_requirement": getattr(ctx, 'delivery_requirement', None),
            "tool_outcomes": counts,
            "write_attempts": ctx.write_attempts,
            "editing_metrics": metrics}


def _finalize(ctx, worker_db, session_id, final_text, status, total_steps,
              timings, honesty=None, extra_meta=None, turn_deadline=None,
              job=None):
    """Post a system-authored assistant reply (timeout/step-limit paths),
    auto-rendering first when the EDL changed without a preview. extra_meta is
    merged into the message meta so the studio can react to it (e.g. render an
    Upgrade CTA on the out-of-credits stop instead of a dead-end 402 later)."""
    # Every system-authored stop is terminal for this request: what it saved
    # is delivered with an export button, and the critics' open findings
    # advise instead of holding it.
    ctx.critics_advisory = True
    latest, fail_note = _auto_render_if_needed(ctx, worker_db, session_id,
                                               timings, turn_deadline)
    if fail_note:
        final_text += fail_note
    # The budget stops promise "saved and previewed below"; three customers
    # in Aug 2026 got that line with no preview attached (R2 audit). Only the
    # latest version's own preview makes it true.
    shown = getattr(ctx, "last_preview", None) or {}
    if str(shown.get("edl_version")) != str(latest.get("version")):
        final_text = final_text.replace(" are saved and previewed below",
                                        " are saved")
    final_text = _disclose_outstanding_quality(ctx, final_text)
    final_text += _unused_fetched_audio_note(ctx)
    quality = _quality_handoff(ctx)
    outcome, billable = _turn_completion(ctx, status, fail_note=fail_note)
    if getattr(ctx, "ask_ledger", None) or getattr(ctx, "ask_check_required", False):
        _asks_check(ctx, final_text, allow_repair=False)
        final_text, outcome = _asks_settle(ctx, final_text, outcome,
            **({"delivery_summary": True} if status in ("blocked", "budget") and getattr(ctx, "versions_written", None) else {}))
        latest = ctx.latest_edl()
        quality = _quality_handoff(ctx)
        if isinstance(honesty, dict) and getattr(ctx, "ask_ledger", None):
            from score import asks as _asks
            honesty["ask_ledger"] = _asks.summary(
                ctx.ask_ledger, getattr(ctx, "ask_verdict", None))
    import fulfillment
    final_text = fulfillment.disclose(ctx, final_text)
    meta = {"edl_version": latest["version"], "preview": ctx.last_preview,
            **quality, **_outcome_meta(ctx, outcome)}
    if extra_meta:
        meta.update(extra_meta)
    worker_db.run(dbx.add_message, session_id, "assistant", final_text, meta)
    if job is not None:
        _complete_adopted_steers(ctx, worker_db, job)
    return {"status": status, "edl_version": latest["version"],
            "steps": total_steps, "auto_render": ctx.autorendered,
            "honesty": honesty, "timings": timings,
            "outcome": outcome, "billable": billable,
            **quality,
            "edl_changed": _turn_edl_changed(ctx)}


def _messages_for_record(messages):
    """What gets written to llm_calls: the image PARTS are replaced by a
    marker. ask_vision has always recorded image names, never bytes — a
    base64 frame in the request payload would put megabytes into every
    llm_calls row of a turn that looked at something."""
    out = []
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "image_url":
                parts.append({"type": "text", "text": "[image attached]"})
            else:
                parts.append(p)
        out.append({**m, "content": parts})
    return out


def _strip_image_parts(messages):
    """Remove every image content part in place, keeping the text parts.
    Returns True when anything was removed — the caller uses that to tell 'the
    provider is blind' apart from an unrelated 400 that merely pattern-matched
    the error text (round 67)."""
    changed = False
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        kept = [p for p in content
                if not (isinstance(p, dict) and p.get("type") == "image_url")]
        if len(kept) != len(content):
            changed = True
            kept.append({"type": "text", "text":
                         "(the captured frames could not be shown to you — "
                         "this model does not take images; use look_at "
                         "again and read its text answer instead)"})
            m["content"] = kept
    return changed


_CONTINUATION_NOTE = (
    "[system: CONTINUATION — this SAME request was resumed after {why}. "
    "The user has NOT seen any reply "
    "and has NOT sent anything new; the message above is the request you "
    "were already working on. Current PROJECT STATE and version history are "
    "authoritative. Already ran this turn: {done}.{plan} Continue exercising "
    "your own judgment: use, repeat, inspect, write, and preview with any "
    "tools needed to finish the request. The broad project filmstrip was "
    "already used during the earlier planning window and is not reattached "
    "to this continuation; use look_at/look_at_asset for exact pixels needed "
    "by any remaining visual decision.]")


def _keep_line(keep):
    """Spans that touch are one span to read: the program map above already
    gives where each scene starts."""
    whole = bool(keep) and all(
        abs(keep[i][0] - keep[i - 1][1]) < 0.02 for i in range(1, len(keep)))
    if whole and len(keep) > 4:
        return (f"{len(keep)} touching spans covering {keep[0][0]:g}-"
                f"{keep[-1][1]:g}s (get_edl sections=['keep'] for the list)")
    return json.dumps(keep[:40]) + \
        (f" ...(+{len(keep) - 40} more spans)" if len(keep) > 40 else "")


def _follow_up_turn(ctx):
    """A customer talking about an edit that already exists: the project's
    first-request guidance and full contact sheets have done their work."""
    try:
        return int(ctx.latest_edl()["version"]) > 1
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _editing_cache_ttl(conn, project_id):
    """Choose once, before the write, from recent gaps on this project's editing jobs."""
    with conn.cursor() as cur:
        cur.execute("""WITH recent AS (
            SELECT job_id, created_at FROM llm_calls
             WHERE project_id = %s AND purpose = 'agent' ORDER BY created_at DESC LIMIT 64
        ), gaps AS (
            SELECT created_at - lag(created_at) OVER (PARTITION BY job_id ORDER BY created_at) AS gap
              FROM recent
        ) SELECT max(gap) >= interval '5 minutes' AS long_wait FROM gaps""", (project_id,))
        row = cur.fetchone() or {}
    # A new project has no measured waits yet. Protect the first render.
    return "5m" if row.get("long_wait") is False else "1h"


def _tool_schema_refresh_needed(ctx):
    """Whether the next dispatch needs a newly routed tool catalog."""
    return bool(getattr(ctx, "edit_plan", None) or ctx.versions_written
                or getattr(ctx, "_loaded_tool_domains", None)
                or getattr(ctx, "_loaded_tool_names", None))


def _run_loop(ctx, worker_db, job, session_id, user_message,
              attachment_note="", _cont=None):
    """Run a quality-driven tool-calling loop over the request.

    There is no arbitrary preview, write, skill, or operation quota. Shutdown,
    available credits, shared provider capacity, semantic no-progress and a
    provider-sized technical backstop bound runaway work.
    """
    payload = dict(job.get("payload") or {})
    # Resolved from the user's plan in run_agent_job. _build_messages and the
    # tool schemas are model-agnostic and do not change with it.
    lanes = list(getattr(ctx, "agent_lanes", None) or [])
    if not lanes:
        lanes = [{"name": "standard", "client": ctx.llm_client or llm.client(),
                  "model": ctx.agent_model or config.AGENT_MODEL,
                  "base_url": config.OPENAI_BASE_URL,
                  "api_key": config.OPENAI_API_KEY}]
    lane_index = 0
    client = lanes[lane_index]["client"]
    # This loop already owns bounded, turn-budget-aware rate-limit recovery.
    # The SDK's five hidden retries could otherwise hold a user's message for
    # up to 7.5 minutes before our first 12-second recovery wait even began.
    # Disable that nested layer for agent calls only; other LLM consumers keep
    # the configured SDK retry policy.
    step_client = llm.without_sdk_retries(client)
    model = lanes[lane_index]["model"]
    active_base_url = lanes[lane_index].get("base_url") or config.OPENAI_BASE_URL
    active_api_key = lanes[lane_index].get("api_key") or config.OPENAI_API_KEY
    _cont = _cont or {}
    if _cont.get('music_turn_choice'):
        ctx._music_turn_choice = dict(_cont['music_turn_choice'])
    attachment_note += _resume_serial_background(ctx, _cont)
    semantic_start = (_cont.get("semantic0")
                      if _cont.get("semantic0") is not None
                      else _semantic_progress_marker(ctx))
    # A progress-window continuation is the SAME user turn after ten minutes
    # of already-landed work. Its durable blueprint + current EDL are rebuilt
    # below; paying for the broad 36-60-tile library overview again neither
    # restores the discarded internal conversation nor adds exact evidence.
    # The continuation note explicitly routes new visual decisions through
    # look_at/look_at_asset. Fresh user turns still receive the full overview.
    # A continuation created only because the upload was still indexing has
    # not seen any visual evidence yet. Treat its first ready slice as the
    # orientation dispatch; ordinary execution-slice continuations keep the
    # compact durable storyboard and reopen pixels by evidence ID as needed.
    needs_visual_orientation = (
        not bool(_cont)
        or _cont.get("why") == "waiting for visual index")
    messages = _build_messages(
        ctx, worker_db, user_message, attachment_note,
        include_visual_overview=needs_visual_orientation)
    import request_contract as semantic_request
    if semantic_request.enabled(ctx):
        messages.append({"role": "system", "content": (
            "AUTHORITATIVE REQUEST REQUIREMENTS. Fulfill every change and "
            "preserve every protected element. When your complete preview "
            "shows this done, reply: your reply is what the customer reads "
            "and nothing reviews it after you. Say plainly anything you did "
            "not finish.\n" + json.dumps(ctx.semantic_contract, ensure_ascii=False))})
    if _cont:
        cont_timings = _cont.get("timings") or {"tools": {}}
        done = ", ".join(
            f"{name} x{t['n']}" if t["n"] > 1 else name
            for name, t in sorted(
                (cont_timings.get("tools") or {}).items())) or \
            "nothing yet"
        # The plan the earlier pass RECORDED (set_edit_plan) — what was
        # decided, not merely what ran. A resumed pass finishes the plan
        # instead of re-deriving the edit mid-flight (round 98).
        plan_note = ""
        ep = getattr(ctx, "edit_plan", None)
        if ep and ep.get("steps"):
            anchors = "; ".join(
                row for row in (
                    f"format={ep.get('format')}" if ep.get("format") else "",
                    f"intent={ep.get('intent')}" if ep.get("intent") else "",
                    ("treatment=" + str(ep.get("treatment"))
                     if ep.get("treatment") else ""),
                    ("style=" + str(ep.get("style_family"))
                     if ep.get("style_family") else ""),
                    ("must keep=" + ", ".join(ep.get("must_keep") or [])
                     if ep.get("must_keep") else ""),
                    ("must avoid=" + ", ".join(ep.get("must_avoid") or [])
                     if ep.get("must_avoid") else ""),
                ) if row)
            plan_note = (" YOUR RECORDED PLAN: "
                         + (f"[{ep['brief']}] " if ep.get("brief") else "")
                         + (f"ANCHORS({anchors}). " if anchors else "")
                         + " ".join(f"{i + 1}) {s}"
                                    for i, s in enumerate(ep["steps"]))
                         + ((" COMPLETED TOOLS: " + ", ".join(
                             ep.get("completed_tools") or []) + ".")
                            if ep.get("completed_tools") else "")
                         + " — finish its unfinished steps.")
        messages.append({"role": "user",
                         "content": _CONTINUATION_NOTE.format(
                             done=done, plan=plan_note,
                             why=_cont.get("why", "step ceiling"))})
        inspected = _inspection_checkpoint(ctx)
        observations = _observation_checkpoint(ctx)
        if observations:
            messages.append({'role': 'assistant', 'content': (
                'Notes from my previous execution slice (tentative editorial '
                'observations, not new user requirements or geometry proof):\n'
                + '\n'.join(observations))})
        if inspected:
            messages.append({'role': 'system', 'content': (
                'These uploaded sources were already visually inspected during this '
                'logical edit. This is coverage history, not reattached pixels. '
                'Use the saved plan and exact evidence IDs to build the sequence; '
                'reopen only the specific frames needed for an unresolved decision. '
                'If no plan has been saved, record a concrete sequence and begin '
                'editing before another broad library review.\n'
                + json.dumps(inspected, separators=(',', ':')))})
        latest_verification = (getattr(ctx, "verification_records", None)
                               or {}).get(ctx.latest_edl()["version"]) or {}
        unresolved = latest_verification.get("unresolved_findings") or []
        if unresolved:
            messages.append({
                "role": "system",
                "content": (
                    "Durable verification for the current immutable EDL is "
                    "still REPAIR_REQUIRED:\n- "
                    + "\n- ".join(str(row.get("message") or row)[:700]
                                    for row in unresolved[:8])
                    + "\nContinue the targeted repair and verify its new "
                      "version before replying. This finding survived the "
                      "execution-slice boundary; do not treat the boundary "
                      "as completion.")})
        failures = [row for row in ctx.turn_tool_outcomes
                    if row.get("kind") in {"refused", "failed", "prerequisite"}
                    and not row.get("resolved")]
        if failures or ctx.tool_failure_memory:
            messages.append({"role": "system", "content": (
                "Known failed attempts from this same logical edit. Do not repeat "
                "unchanged arguments or re-extract a source already proven silent. "
                "Resolve the stated prerequisite, change the approach, or report a "
                "specific unavailable requirement while preserving completed work.\n"
                + json.dumps({"recent_failures": failures[-12:],
                              "source_and_provider_facts": ctx.tool_failure_memory},
                             ensure_ascii=False))})
    names = agent_tools.compact_tool_names(ctx)
    tools = agent_tools.openai_tools(
        model,
        # Full descriptions are most expensive on the first request, exactly
        # where the visual/index context is already largest. Property schemas
        # remain complete; compact mode removes repeated handbook prose only.
        compact=True,
        names=names, engine=agent_tools.engine_on(ctx))
    ctx.editing_metrics["initial_tool_schemas"] = len(tools)
    ctx.editing_metrics["initial_tool_schema_chars"] = len(
        json.dumps(tools, separators=(",", ":")))
    # This turn's tool list never changes on Claude (claude_lane.tool_plan).
    tool_plan = None
    if claude_lane.is_claude_model(model):
        ctx._tools_by_name = True
        tools = agent_tools.names_only_load(tools)
        tool_plan = _cont.get("claude_tool_plan")
        if not tool_plan:
            tool_plan = claude_lane.tool_plan(
                tools, agent_tools.openai_tools(
                    model, compact=True, names=set(agent_tools.TOOLS),
                    engine=agent_tools.engine_on(ctx)),
                "low" if model.startswith("claude-opus-5-5") else config.CLAUDE_TRIAL_EFFORT)
            # Opus edits wait on long renders between steps. Haiku's history
            # writes are re-read within 5 minutes: on 14 days of llm_calls a 1h
            # history (2x writes) would cost about 3.4x what it could save.
            if model.startswith("claude-opus-5-5"):
                try:
                    tool_plan["prefix_ttl"] = worker_db.run(_editing_cache_ttl, ctx.project_id)
                except dbx.JobLeaseLost:
                    raise
                except Exception as exc:
                    print(f"[edit-cache] using the short history TTL ({type(exc).__name__})", flush=True)
        else:
            # Resumed slices rebuild messages. References belonged to the previous history.
            tool_plan["refs"] = {}
        tool_plan["volatile_system"] = getattr(ctx, "_cache_state_text", None)
    elif model == "gpt-6.2-sol":
        core_names = agent_tools.planning_tool_names()
        catalog = agent_tools.openai_tools(model, compact=True, names=set(agent_tools.TOOLS),
                                           engine=agent_tools.engine_on(ctx))
        stable = [t for t in catalog if t["function"]["name"] in core_names]
        effort = edit_rung.reasoning_effort(llm.editor_reasoning_effort(None, 0)) or "medium"
        tool_plan = claude_lane.tool_plan(stable, catalog, effort)
        tool_plan["initial_extra"] = sorted({t["function"]["name"] for t in tools} - core_names)
        tool_plan["static_messages"] = getattr(ctx, "_cache_static_messages", 2)
        ctx._sol_tool_plan = tool_plan
        prior = getattr(ctx, "_sol_previous_user", None)
        if prior and not _cont:
            import edit_session_history
            room = config.CLAUDE_HISTORY_COMPACT_TOKENS - _agent_request_token_estimate(messages, tools, 0)
            tool_plan["previous_body"] = edit_session_history.previous(
                edit_rung._cache_key(), prior[0], room,
                worker_db=worker_db, scope=(ctx.project_id, session_id))
            tool_plan["skip_chat_until"] = prior[1]
    total_steps = _cont.get("steps", 0)
    t_start = _cont.get("t_start") or time.monotonic()
    turn_started = (time.monotonic() if _cont.get("durable_slice")
                    else (_cont.get("turn_started") or time.monotonic()))
    turn_deadline = turn_started + config.AGENT_TURN_TOTAL_TIMEOUT_S
    seen_message_id = int(_cont.get("seen_message_id")
                          or user_message.get("id") or 0)
    timings = _cont.get("timings") or \
        {"llm_s": 0.0, "llm_calls": 0, "tools": {}}

    def _account_provider_wait(waited_s):
        """Record capacity latency without spending either editing clock."""
        nonlocal t_start, turn_started, turn_deadline
        waited = max(0.0, float(waited_s or 0.0))
        if not waited:
            return
        t_start, turn_started, turn_deadline = \
            _shift_turn_clocks_for_provider_wait(
                t_start, turn_started, turn_deadline, waited)
        timings["tpm_wait_s"] = round(
            timings.get("tpm_wait_s", 0.0) + waited, 2)
        ctx.editing_metrics["provider_wait_excluded_s"] = round(
            ctx.editing_metrics.get("provider_wait_excluded_s", 0.0)
            + waited, 2)

    honesty = _cont.get("honesty") or \
        {"false_claims": 0, "corrective_note": False}
    _note_unread_brief(ctx, honesty)
    start_version = int(_cont.get("start_version")
                        or getattr(ctx, "prep_start_version", None)
                        or ctx.latest_edl()["version"])
    # Completion budget for this step, and how many times a truncated step has
    # already been retried with a bigger one. See _TRUNCATED_NUDGE.
    max_tokens = config.AGENT_MAX_TOKENS
    truncated_retries = 0
    truncated_out = False          # last step died at the ceiling, saying nothing
    preview_repair_pushed = bool(_cont.get("preview_repair_pushed", False))
    quality_repair_versions = set(
        int(x) for x in (_cont.get("quality_repair_versions") or []))
    plan_write_pushed = bool(_cont.get("plan_write_pushed", False))
    plan_close_pushed = bool(_cont.get("plan_close_pushed", False))
    first_write_pushed = bool(_cont.get("first_write_pushed", False))
    _responses_warned = False      # say the lane fell back ONCE, not per step
    unread_tool_images = False
    visual_handoff = False
    _restore_tighten(ctx, _cont)
    def _durable_continuation(reason, blocker_fingerprint=None,
                              blocker_repeats=0, progress_frontier=None,
                              verification_slices=None, stagnant=None):
        """Checkpoint consequences, enqueue the next slice, post no reply.

        ``stagnant``: True when this slice ends having made no objective
        progress (it joins the run of slices the repeated-blocker stop leaves
        unbilled), False when it made progress (the run restarts), None when
        the boundary says nothing either way (platform drain, a verification
        handoff)."""
        root_id = int(payload.get("root_agent_job_id") or job["id"])
        sequence = int(payload.get("continuation_sequence") or 0) + 1
        work_slices = _continuation_work_slices(_cont, reason)
        if work_slices >= config.AGENT_MAX_PRODUCTIVE_SLICES:
            return _finalize(
                ctx, worker_db, session_id,
                "Your edit and its latest preview are saved and can be "
                "exported. I stopped refining it after several passes; "
                "what is still open is listed with the preview.",
                "blocked", total_steps, timings, honesty,
                extra_meta={"error": "productive_slice_limit",
                            "productive_slices": work_slices},
                turn_deadline=turn_deadline, job=job)
        generation_cost = float(ctx.gen_extra_cost_usd or 0.0)
        generation_cost += (len(ctx.images_generated)
                            * config.IMAGE_PRICE_USD)
        if progress_frontier is None:
            current_marker = _semantic_progress_marker(ctx)
            progress_frontier = _merge_progress_frontier(semantic_start, current_marker)
        state = {
            "durable_slice": True,
            "n": int(_cont.get("n") or 0) + 1,
            "clock": int(_cont.get("clock") or 0) + 1,
            "why": reason,
            "steps": total_steps,
            "start_version": start_version,
            "seen_message_id": seen_message_id,
            "timings": timings,
            "honesty": honesty,
            "preview_repair_pushed": preview_repair_pushed,
            "quality_repair_versions": sorted(quality_repair_versions),
            "claude_tool_plan": ({k: tool_plan[k] for k in ("stable", "catalog", "effort", "prefix_ttl")
                                 if k in tool_plan} if tool_plan else None),
            "music_turn_choice": getattr(ctx, '_music_turn_choice', None),
            **_tighten_checkpoint(ctx),
            "plan_write_pushed": plan_write_pushed,
            "plan_close_pushed": plan_close_pushed,
            **_asks_checkpoint(ctx),
            "first_write_pushed": first_write_pushed,
            "versions_written": list(ctx.versions_written),
            "rendered_versions": sorted(ctx.rendered_versions),
            **_preview_checkpoint(ctx),
            "checked_versions": sorted(ctx.checked_versions),
            "change_manifests": ctx.change_manifests,
            "verification_records": ctx.verification_records,
            "proof_ranges_by_version": ctx._proof_ranges_by_version,
            "adopted_steer_job_ids": sorted(
                getattr(ctx, "adopted_steer_job_ids", set())),
            "tool_failure_memory": getattr(ctx, "tool_failure_memory", {}),
            "verification_request": ctx.verification_request,
            "turn_tool_outcomes": ctx.turn_tool_outcomes[-500:],
            "serial_job_id": getattr(ctx, "serial_job_id", None),
            "shorts_jobs_completed": list(getattr(ctx, "shorts_jobs_completed", None) or []),
            "inspected_asset_times": _inspection_checkpoint(ctx),
            "editorial_observations": _observation_checkpoint(ctx),
            "loaded_tool_domains": sorted(
                getattr(ctx, "_loaded_tool_domains", None) or []),
            "loaded_tool_names": sorted(
                getattr(ctx, "_loaded_tool_names", None) or []),
            "usage": {
                "model_usage": ctx.model_usage,
                "generation_cost_usd": generation_cost,
            },
            "blocker_fingerprint": blocker_fingerprint,
            "blocker_repeats": int(blocker_repeats or 0),
            "contract_signature": _contract_signature(ctx),
            "stagnant_job_ids": _stagnant_job_ids(_cont, job["id"], stagnant),
            # This is the strongest objective frontier reached by the whole
            # logical user turn, not merely this physical worker job.  Without
            # it, every continuation compared itself only with its own start
            # and 543 churned EDL rows could each buy another execution slice.
            "semantic0": _serializable_progress_marker(progress_frontier),
            "work_slices": work_slices,
            # Verification-driven continuations already spent by this
            # logical turn (carried through every later slice).
            "verification_slices": (
                int(verification_slices) if verification_slices is not None
                else int(_cont.get("verification_slices") or 0)),
        }
        next_payload = {
            key: value for key, value in payload.items()
            if key not in {"continuation_state", "death_resume",
                           "steered_into"}
        }
        next_payload.update({
            "message_id": int(user_message["id"]),
            "root_agent_job_id": root_id,
            "logical_turn_continuation": True,
            "continuation_sequence": sequence,
            "turn_baseline_digest": ctx.turn_baseline_digest,
            "turn_baseline_version": int(
                (ctx.turn_start_edl or {}).get("version") or start_version),
            "continuation_state": state,
        })
        next_id = worker_db.run(
            dbx.enqueue_agent_continuation, job["project_id"],
            job["user_id"], root_id, sequence, next_payload, job["id"], job.get("total_claims"))
        print(f"[job {job['id']}] checkpointed logical root {root_id}; "
              f"continuing as job {next_id} slice {sequence} ({reason})",
              flush=True)
        return {
            "status": "continued", "outcome": "in_progress",
            "billable": False, "root_agent_job_id": root_id,
            "continued_job_id": next_id,
            "continuation_sequence": sequence,
            "steps": total_steps, "timings": timings,
        }

    def _no_progress_blocker():
        plan = director.normalize_blueprint(
            getattr(ctx, "edit_plan", None)) or {}
        latest = ctx.latest_edl()["version"]
        verification = ((getattr(ctx, "verification_records", None) or {})
                        .get(int(latest)) or {})
        fingerprint, _state = _objective_blocker_fingerprint(
            plan, verification)
        # The fingerprint's rows are normalised (lower case, every number
        # replaced by '#', cut at 700 characters) so that a renewed finding
        # matches; the user reads the original words (5 customers read
        # "dead air: #-#s is silent for #s" between 21 Sep and 22 Oct 2026).
        return fingerprint, _blocker_display_rows(plan, verification)

    # TPM admission: the provider's tokens-per-minute ceiling is org-wide,
    # and a fresh turn's first call is the biggest single request we make
    # (~50K tokens of state + filmstrips). Starting it into a burst that is
    # already over the ceiling buys a guaranteed 429. A FRESH turn peeks at
    # the fleet's last-60s burn and yields until the next call fits, not
    # just three times and then slams in (that is how 5 TPM deaths still
    # happened after the first wait helper). Continuations never wait here:
    # their clock is already running and mid-turn 429s use rate_limit_wait.
    if not _cont and _fresh_turn_yields_to_fleet(model):
        _soft_cap, _hard_cap = llm.tpm_caps(model)
        room = _hard_cap - config.AGENT_TPM_CALL_RESERVE
        yield_line = min(_soft_cap, room)
        for _adm in range(12):
            try:
                burn = worker_db.run(dbx.recent_llm_tokens, 60)
            except Exception:
                break                # the gate is advisory, never load-bearing
            if burn < yield_line:
                break
            print(f"[job {job['id']}] fleet pushed {burn} tokens in the last "
                  f"60s (yield under {yield_line}) — pausing 20s before the "
                  "first call instead of joining the burst",
                  flush=True)
            wait_started = time.monotonic()
            _sleep_keeping_lease(worker_db, job["id"], 20, progress=5)
            _account_provider_wait(time.monotonic() - wait_started)

    while True:
        iteration = timings["llm_calls"]
        if job.get("total_claims") is not None and not worker_db.run(
                dbx.lease_is_current, job["id"], job["total_claims"]):
            raise dbx.JobLeaseLost("Agent execution was stopped or replaced")
        if SHUTDOWN.is_set():
            # Platform drains are execution-slice boundaries, not product
            # outcomes. The next durable job rebuilds from the current EDL and
            # blueprint; the user sees one final answer only when work closes.
            return _durable_continuation("platform drain")
        total_expired = (time.monotonic() - turn_started
                         > config.AGENT_TURN_TOTAL_TIMEOUT_S)
        # A slow visual tool may return after the execution window. Consume
        # those pixels once before checkpointing; otherwise the next worker
        # gets only timestamps and must repeat the entire editorial review.
        # This is a tools-disabled summary, not another research iteration.
        visual_handoff = bool(
            unread_tool_images and not total_expired and not ctx.over_budget()
            and time.monotonic() - t_start > config.AGENT_TURN_TIMEOUT_S)
        if visual_handoff:
            # Keep the Claude tool prefix; tool_choice=none below disables
            # execution without discarding the entire cached conversation.
            if not claude_lane.is_claude_model(model):
                tools = []
            max_tokens = min(max_tokens, 2000)
            messages.append({'role': 'system', 'content': (
                'This execution slice is ending. Read the newly returned '
                'images and save a concise handover for the next editor: '
                'exact storage keys, actual source times/evidence IDs, visible '
                'subjects/actions, chosen story order, and the next concrete '
                'write. Separate observations from tentative choices. Do not '
                'claim the edit is finished or request more research. This '
                'internal note will be saved; it is not a customer reply.')})
        if (total_expired or
                time.monotonic() - t_start > config.AGENT_TURN_TIMEOUT_S) \
                and not ctx.over_budget() and not visual_handoff:
            # Productive work refreshes the inactivity window. The total wall
            # is only the durable execution-envelope backstop; tool calls are
            # synchronous, so a call already running is not killed halfway
            # through and its result is preserved.
            semantic_now = _semantic_progress_marker(ctx)
            fingerprint, unresolved = _no_progress_blocker()
            resolution = _slice_boundary_resolution(
                semantic_start, semantic_now, fingerprint,
                _cont.get("blocker_fingerprint"),
                _cont.get("blocker_repeats"))
            if resolution["action"] == "continue_progress":
                return _durable_continuation(
                    "execution slice boundary" if total_expired
                    else "productive work remains",
                    progress_frontier=resolution["frontier"],
                    stagnant=False)
            if _awaiting_own_preview(ctx, worker_db):
                # Ticket #93 (1 Nov 2026): a 62-minute episode's complete
                # preview takes ~24 min, so three slices that each waited on
                # the request's own render (jobs 130886, 131022) were counted
                # as three slices without progress and the request was
                # blocked the second before v90's preview landed. A render of
                # the current version still running is the same wait the
                # reply path already treats as "awaiting complete preview":
                # neither progress nor stagnation, and no work slice.
                return _durable_continuation(
                    "awaiting complete preview",
                    _cont.get("blocker_fingerprint"),
                    _cont.get("blocker_repeats"),
                    progress_frontier=resolution["frontier"],
                    stagnant=None)
            if resolution["action"] == "continue_recovery":
                return _durable_continuation(
                    "recovering unresolved work",
                    resolution["blocker_fingerprint"],
                    resolution["blocker_repeats"],
                    progress_frontier=resolution["frontier"],
                    stagnant=True)

            # Three durable slices reached the same normalized state without
            # progress. This is a genuine blocker, not a time/step limit.
            # Those slices are not billed (studio project 2592, 22 Oct 2026:
            # 111 credits, most of them three slices circling one finding);
            # the work before them is metered as usual.
            next_write = _next_ask_write(ctx)
            if next_write:
                ctx.ask_ledger["resume_write"] = next_write
                return _durable_continuation("build outstanding request",
                                             progress_frontier=resolution["frontier"],
                                             stagnant=True)
            unbilled = _stagnant_job_ids(_cont, job["id"], True)
            detail = "; ".join(str(row) for row in unresolved if row)
            blocker = ("I stopped because the edit was no longer making progress"
                       + (f": {detail}" if detail else
                          " toward a finished video")
                       + ". Any successful changes are saved. The remaining work "
                         "is unfinished; this run will not keep repeating it."
                       + _UNBILLED_NOTE)
            if ctx.versions_written:
                result = _finalize(
                    ctx, worker_db, session_id, blocker, "blocked",
                    total_steps, timings, honesty,
                    extra_meta={"unbilled_job_ids": unbilled},
                    turn_deadline=turn_deadline, job=job)
                result["unbilled_job_ids"] = unbilled
                return result
            outcome, billable = _turn_completion(ctx, "blocked")
            worker_db.run(dbx.add_message, session_id, "assistant", blocker,
                          {"error": "repeated_blocker",
                           "unbilled_job_ids": unbilled,
                           **_outcome_meta(ctx, outcome)})
            _complete_adopted_steers(ctx, worker_db, job)
            return {"status": "blocked", "steps": total_steps,
                    "timings": timings, "outcome": outcome,
                    "billable": billable, "unbilled_job_ids": unbilled}

        seen_message_id = _adopt_steering_messages(
            ctx, worker_db, job, session_id, messages, seen_message_id)
        if (semantic_request.enabled(ctx) and
                (getattr(ctx, "semantic_contract", None) or {}).get("request_digest")
                != semantic_request.digest(ctx)):
            contract = semantic_request.ensure(ctx)
            _note_unread_brief(ctx, honesty)
            messages.append({"role": "system", "content": (
                "The updated customer request supersedes the old contract:\n"
                + json.dumps(contract, ensure_ascii=False))})

        # Graceful spend cap: stop before starting another (expensive) model
        # call once this turn's model cost has reached the budget. Honest stop
        # message; the edits already made are saved + previewed.
        if ctx.over_budget():
            print(f"[job {job['id']}] spend cap hit: "
                  f"{ctx.running_credits()} >= {ctx.credit_budget} credits",
                  flush=True)
            honesty["budget_stop"] = True
            if getattr(ctx, "claude_trial", None) is not None:
                # The trial's $1 is spent: finish on what this step already
                # saved (auto-rendered), then the plan cards with "keep going".
                return _finalize(
                    ctx, worker_db, session_id, claude_trial.EXHAUSTED_TEXT,
                    "budget", total_steps, timings, honesty,
                    extra_meta=claude_trial.stop_meta(
                        claude_trial.Decision.EXHAUSTED,
                        user_message.get("id")),
                    turn_deadline=turn_deadline, job=job)
            # credit_budget = balance + grace, so over_budget() can only fire
            # when the turn tried to spend essentially the whole wallet. For a
            # free user that IS "out of credits" — and the next message WILL
            # 402 — so say so honestly with an upgrade path instead of the old
            # "send a follow-up" that dead-ends. exhausted is ~always true here
            # today; the funded-user "send a follow-up" branch only matters if
            # a flat per-turn cap is ever reintroduced (see config.py notes).
            start_balance = (ctx.credit_budget or 0.0) \
                - config.AGENT_TURN_BUDGET_GRACE
            exhausted = (start_balance - ctx.running_credits()) < 1.0
            # A subscriber's pool comes back; a free user's does not. Saying
            # "credits refresh daily" to someone whose one-time allowance is
            # spent is simply false, and it teaches them to wait instead of
            # deciding.
            # Already resolved once at the top of the turn (it also chooses
            # which model answered) — no second query at the worst moment.
            subscribed = bool(getattr(ctx, "subscribed", False))
            trialing = bool(getattr(ctx, "trialing", False))
            # Three states, three different true sentences. A trialling user has
            # already entered a card, so "start your trial" is nonsense to them
            # and "wait for your cycle" is worse — the rest of their plan is
            # released by KEEPING it, which they can do this second.
            _refill = ("That's the credits included with your free trial. "
                       "Keep your plan and the full monthly pool unlocks "
                       "straight away — no waiting."
                       if trialing else
                       "Your credits refresh on your plan's cycle — or "
                       "upgrade for a bigger monthly pool to keep editing now."
                       if subscribed else
                       "Subscribe to keep editing.")
            if ctx.versions_written:
                if exhausted:
                    return _finalize(
                        ctx, worker_db, session_id,
                        "That used up your available credits — the edits I "
                        "finished are saved and previewed below. " + _refill,
                        "budget", total_steps, timings, honesty,
                        extra_meta={"credits_exhausted": True,
                                    "free_trial_exhausted": not subscribed,
                                    "trial_cap_reached": trialing},
                        turn_deadline=turn_deadline, job=job)
                return _finalize(
                    ctx, worker_db, session_id,
                    "I've hit my budget for this request, so I'm stopping "
                    "here — the edits I completed are saved and previewed "
                    "below. No unfinished work is being reported as done.",
                    "budget", total_steps, timings, honesty,
                    turn_deadline=turn_deadline, job=job)
            if exhausted:
                outcome, billable = _turn_completion(ctx, "budget")
                worker_db.run(dbx.add_message, session_id, "assistant",
                              "You're out of credits, so I stopped before "
                              "changing anything. " + _refill,
                              {"error": "turn_budget",
                               "credits_exhausted": True,
                               "free_trial_exhausted": not subscribed,
                               "trial_cap_reached": trialing,
                               **_outcome_meta(ctx, outcome)})
            else:
                outcome, billable = _turn_completion(ctx, "budget")
                worker_db.run(dbx.add_message, session_id, "assistant",
                              "This request needed more work than its budget "
                              "allows, so I stopped before changing anything. "
                              "Try breaking it into smaller steps.",
                              {"error": "turn_budget",
                               **_outcome_meta(ctx, outcome)})
            _complete_adopted_steers(ctx, worker_db, job)
            return {"status": "budget", "steps": total_steps,
                    "timings": timings, "outcome": outcome,
                    "billable": billable}

        # Keep exact-current repair evidence in the next decision, including
        # after an unrelated write invalidated the last rendered version.
        # This neither locks tools nor treats old pixels as a current pass.
        if not visual_handoff:
            finishing_review.refresh(
                ctx, messages, preserve_prefix=llm.append_only_history(model))
        progress = (85 if ctx.rendered_versions else
                    55 if ctx.versions_written else
                    20 if getattr(ctx, "edit_plan", None) else 5)
        worker_db.run(dbx.set_progress, job["id"], progress)
        t0 = time.monotonic()
        # TIERED reasoning (round 100). Iteration 0 is where the model reads
        # the project state and plans the edit — that is the thinking worth
        # paying for. New Advanced contracts use high on every editing step;
        # existing contracts retain their configured planning/dispatch split.
        step_effort = llm.editor_reasoning_effort(ctx.plan, iteration)
        if claude_lane.is_claude_model(model):
            step_effort = (config.CLAUDE_TRIAL_PLAN_EFFORT if iteration == 0
                           else config.CLAUDE_TRIAL_EFFORT)
            if model.startswith("claude-opus-5-5"):
                step_effort = "high" if iteration == 0 and not total_steps else "low"
        elif edit_rung.is_rung_model(model):
            # The effort the Gauntlet scoreboard measured on every plan.
            step_effort = llm.editor_reasoning_effort(None, iteration)
        # THE TRIAL LANE'S PLANNER (TRIAL_QUALITY_BUILD, 31 Oct 2026): the
        # planning call on Opus at xhigh, every other call of the turn on the
        # lane model at high (app_kv.free_result.planner_model; trial only).
        planner_prompt = (
            _agent_request_token_estimate(messages, tools, 0)
            if iteration == 0 and getattr(ctx, "claude_trial", None)
            is not None else None)
        call_model, step_effort = _trial_planner_step(
            ctx, model, iteration, step_effort, prompt_tokens=planner_prompt)
        def _chat_request(active_model):
            active_extra = {}
            if step_effort and iteration > 0 \
                    and not llm.reasoning_effort_rejected(active_model):
                active_extra["reasoning_effort"] = step_effort
            elif step_effort and (claude_lane.is_claude_model(active_model) or active_model == "gpt-6.2-sol"):
                # Claude takes output_config.effort on the planning step too.
                active_extra["reasoning_effort"] = step_effort
            if llm.tools_need_effort_none(active_model):
                active_extra["reasoning_effort"] = "none"
            active_kw = llm.completion_kwargs(
                active_model, max_tokens, config.AGENT_TEMPERATURE)
            active_kw.update(active_extra)
            if visual_handoff and tools:
                # Preserve the no-tools handoff if a funded fallback answers.
                active_kw["tool_choice"] = "none"
            if claude_lane.is_claude_model(active_model):
                if iteration == 0 and call_model != model:
                    active_kw["cache_policy"] = "trial_planner"
                elif active_model == model and claude_lane.plan_usable(
                        tool_plan, active_model):
                    claude_lane.surface_tools(tool_plan, messages, tools)
                    active_kw["tool_plan"] = tool_plan
            elif active_model == "gpt-6.2-sol" and tool_plan and "initial_extra" in tool_plan:
                claude_lane.surface_tools(tool_plan, messages, tools)
                active_kw["tool_plan"] = tool_plan
            affinity = llm.cache_affinity(active_model)
            if affinity:
                active_kw["extra_headers"] = affinity
            return active_kw, active_extra

        kw, extra = _chat_request(call_model)

        # Reserve this exact request before every dispatch. Completed-call
        # rows are retrospective; this atomic ledger prevents two workers
        # from simultaneously opening prompts that exceed the org TPM tier.
        estimate = _agent_request_token_estimate(messages, tools, max_tokens)
        # Continue with durable edit state before Grok's 200k prompt-price
        # boundary. Reserve generous headroom for image/tokenizer variance.
        # A fresh slice uses saved plans, observations and exact EDL state;
        # never throw away unread tool images before the editor sees them.
        boundary = (150000 if model.startswith("grok-") else
                    90000 if model.startswith("claude-haiku-5") else None)
        if iteration == 0 and boundary and estimate >= boundary:
            paged = _page_initial_visual_context(messages, tools, max_tokens, boundary)
            if paged:
                ctx.editing_metrics["initial_visual_images_paged"] = paged
                estimate = _agent_request_token_estimate(messages, tools, max_tokens)
        if boundary and estimate >= boundary and not unread_tool_images:
            if iteration > 0:
                return _durable_continuation("prompt context checkpoint")
            return _finalize(ctx, worker_db, session_id,
                "Your work is saved, but the editing context is too large to process safely. "
                "I couldn't finish this request.", "blocked", total_steps, timings, honesty,
                extra_meta={"error": "prompt_context_too_large"},
                turn_deadline=turn_deadline, job=job)
        capacity_expired = False
        reservation_id = (f"{job['id']}:{iteration}:"
                          f"{uuid.uuid4().hex[:10]}")
        while not claude_lane.is_claude_model(model):
            try:
                wait = worker_db.run(
                    dbx.reserve_llm_tokens, estimate,
                    llm.tpm_caps(model)[0], config.AGENT_TPM_WINDOW_S,
                    reservation_id)
            except Exception as e:
                print(f"[agent {job['id']}] TPM reservation unavailable "
                      f"({str(e)[:120]}) — failing open", flush=True)
                wait = 0.0
            if not wait or wait <= 0:
                break
            remaining = min(
                config.AGENT_TURN_TOTAL_TIMEOUT_S
                - (time.monotonic() - turn_started),
                config.AGENT_TURN_TIMEOUT_S
                - (time.monotonic() - t_start))
            if remaining <= 0.25:
                capacity_expired = True
                break
            nap = min(float(wait), 20.0, remaining)
            print(f"[agent {job['id']}] reserving {estimate} TPM tokens "
                  f"would exceed the fleet soft cap — waiting {nap:.1f}s",
                  flush=True)
            wait_started = time.monotonic()
            _sleep_keeping_lease(
                worker_db, job["id"], nap, progress=progress)
            _account_provider_wait(time.monotonic() - wait_started)
        if capacity_expired:
            continue
        t0 = time.monotonic()
        try:
            # THE KNOBS HAVE TO BE SAFE TO TURN ON. reasoning_effort is an
            # env var someone sets against a provider we cannot test from
            # here; max_tokens vs max_completion_tokens and whether a custom
            # temperature is allowed are per-provider dialects (OpenAI's
            # reasoning family — the Luna default — rejects both classics);
            # and the direct-sight look_at puts image parts in the agent's
            # own messages, which a blind provider rejects at the JSON
            # layer. Any of those would 400 EVERY step of every turn, so
            # each rejection is matched narrowly, corrected once, and
            # latched for the process — a real API failure still propagates
            # on the first try.
            # THINKING, ON THE MODEL WE ALREADY PAY FOR (round 91). When this
            # model has told us it will not reason alongside tools on
            # chat/completions, ask the endpoint it named instead. Only a
            # definite unsupported-endpoint response falls back; ambiguous
            # timeouts never replay a possibly accepted expensive request.
            resp = None
            # What the request ACTUALLY carried, for the record below. Without
            # this the row said reasoning_effort='none' (the chat path's value)
            # on turns the lane had just asked to think hard — an audit trail
            # that contradicts the reasoning_out beside it is worse than none,
            # because it is the field you would check first.
            used_lane = None
            _rl_waits = 0

            def _seconds_left():
                return min(
                    config.AGENT_TURN_TIMEOUT_S - (time.monotonic() - t_start),
                    config.AGENT_TURN_TOTAL_TIMEOUT_S
                    - (time.monotonic() - turn_started))

            def _wait_tpm(exc, where):
                nonlocal _rl_waits
                wait = llm.rate_limit_wait(
                    exc, _rl_waits + 1, _seconds_left(),
                    shutting_down=SHUTDOWN.is_set())
                if wait is None:
                    return False
                _rl_waits += 1
                print(f"[agent {job['id']}] rate-limited on {where} "
                      f"({_rl_waits}/20) — waiting {wait:.0f}s and retrying "
                      "instead of failing the turn",
                      flush=True)
                wait_started = time.monotonic()
                _sleep_keeping_lease(worker_db, job["id"], wait, progress)
                _account_provider_wait(time.monotonic() - wait_started)
                return True

            def _switch_quota_lane(exc):
                nonlocal lane_index, client, step_client, model, call_model
                nonlocal active_base_url, active_api_key, kw, extra
                if not llm.note_quota_error(exc, model, active_base_url):
                    return False
                if lane_index + 1 >= len(lanes):
                    return False
                previous = lanes[lane_index].get("name") or "primary"
                lane_index += 1
                lane = lanes[lane_index]
                client = lane["client"]
                step_client = llm.without_sdk_retries(client)
                model = lane["model"]
                call_model = model
                active_base_url = lane.get("base_url") or config.OPENAI_BASE_URL
                active_api_key = lane.get("api_key") or config.OPENAI_API_KEY
                kw, extra = _chat_request(call_model)
                ctx.llm_client, ctx.agent_model = client, model
                llm.set_turn_plan(llm.turn_plan(), ctx.project_id, lane=lane)
                agent_tools._metric(ctx, "provider_quota_fallbacks", 1)
                print(f"[agent {job['id']}] provider wallet for {previous} "
                      f"is unavailable — continuing the same logical turn "
                      f"on {lane.get('name') or 'fallback'}", flush=True)
                return True

            if not getattr(step_client, "is_claude_lane", False) and llm.responses_available(
                    call_model, active_base_url, effort=step_effort):
                while resp is None:
                    try:
                        resp = llm.responses_create(
                            active_base_url, active_api_key,
                            model, messages, tools, max_tokens=max_tokens,
                            effort=step_effort,
                            # Thinking-sized, not dispatch-sized: a max-effort
                            # call reasons past LLM_TIMEOUT_S, and timing out
                            # here silently reruns the step at effort='none'.
                            timeout=config.AGENT_LANE_TIMEOUT_S)
                        used_lane = step_effort
                        break
                    except Exception as e:
                        if _switch_quota_lane(e):
                            # The fallback may not have a Responses endpoint;
                            # enter its chat lane below instead of assuming it
                            # shares the failed provider's API surface.
                            break
                        # TPM 429s stay on this lane. Falling through to
                        # chat used to (1) spend a second 429, (2) lose
                        # thinking, (3) 400 on Luna+tools and kill the turn.
                        if _wait_tpm(e, "responses"):
                            continue
                        permanent = llm.looks_like_responses_unsupported(e)
                        if permanent and model == "gpt-6.1-sol":
                            # This model cannot execute tools on Chat Completions.
                            raise
                        if permanent:
                            llm.mark_responses_dead(model)
                            if not _responses_warned:
                                _responses_warned = True
                                print(
                                    f"[agent {job['id']}] responses is not "
                                    f"supported ({str(e)[:180]}) — using "
                                    "chat/completions for this process",
                                    flush=True)
                            resp = None
                            break
                        if _retryable_provider_rejection(e) \
                                and _seconds_left() > 3:
                            retry_wait = min(2.0, _seconds_left())
                            print(f"[agent {job['id']}] transient responses "
                                  f"failure — retrying the same lane in "
                                  f"{retry_wait:.1f}s", flush=True)
                            wait_started = time.monotonic()
                            _sleep_keeping_lease(
                                worker_db, job["id"], retry_wait, progress)
                            _account_provider_wait(
                                time.monotonic() - wait_started)
                            continue
                        # Never duplicate a possibly accepted expensive call
                        # on chat/completions after a timeout/5xx.
                        raise
            _adapt_tries = 0
            while resp is None:
                # Inside the loop: _switch_quota_lane changes the provider here.
                if not claude_lane.is_claude_model(call_model):
                    llm.fence(call_model)     # claude_lane.create fences its own
                try:
                    import openai_budget
                    resp = openai_budget.completion(step_client, lane=llm.spend_lane(),
                        model=call_model, messages=messages, tools=tools,
                        **kw)
                    break
                except Exception as e:
                    if _switch_quota_lane(e):
                        continue
                    # Rate limits get their own budget-aware waits, BEFORE
                    # the dialect adapters — see llm.rate_limit_wait.
                    if _wait_tpm(e, "chat"):
                        continue
                    _adapt_tries += 1
                    if _adapt_tries > 3:
                        raise
                    # Checked BEFORE the strip-the-field branch: this
                    # rejection fires when the field is ABSENT (the model's
                    # default reasoning is what conflicts with tools), so
                    # stripping fixes nothing — the dialect is to SEND
                    # reasoning_effort='none' explicitly, always.
                    # NOT gated on "not already latched" (round 100): the
                    # latch is process-global and another thread could set it
                    # between this step building kw and its 400 arriving —
                    # at which point every branch here used to step aside and
                    # the raw 400 killed the turn (jobs 3123/3156/3201, three
                    # real users on 2026-08-08). The recovery is idempotent;
                    # the only unrecoverable shape is a conflict 400 on a
                    # request that ALREADY carried 'none'.
                    if llm.looks_like_tools_reasoning_conflict(e) and \
                            kw.get("reasoning_effort") != "none":
                        llm.mark_tools_need_effort_none(model)
                        print(f"[agent {job['id']}] {model} takes function "
                              "tools only with reasoning_effort='none' on "
                              "chat/completions — latched, retrying",
                              flush=True)
                        kw["reasoning_effort"] = "none"
                        extra = {"reasoning_effort": "none"}
                        continue
                    if "reasoning_effort" in kw and \
                            not llm.tools_need_effort_none(model) and \
                            llm.looks_like_bad_parameter(e,
                                                         "reasoning_effort"):
                        llm.mark_reasoning_effort_rejected(model)
                        print(f"[agent {job['id']}] provider rejected "
                              f"reasoning_effort="
                              f"{config.AGENT_REASONING_EFFORT!r} for "
                              f"{model} — retrying without it and not "
                              "sending it again", flush=True)
                        kw.pop("reasoning_effort")
                        extra = {}
                        continue
                    adapted = llm.adapt_completion_kwargs(e, model, kw)
                    if adapted is not None:
                        kw = adapted
                        continue
                    if llm.looks_like_blind_model(e) \
                            and _strip_image_parts(messages):
                        llm.mark_agent_blind(model)
                        print(f"[agent {job['id']}] {model} rejected an "
                              "image part — agent direct sight DISABLED for "
                              "this process; look tools fall back to the "
                              "vision provider", flush=True)
                        continue
                    raise
        except Exception as e:
            # llm.record only ran on success, so a failing agent call left NO
            # row anywhere: through the whole Jul 26 2026 provider outage the
            # admin Model I/O tab showed nothing for the turns users were
            # watching fail, and the only evidence was the chat message. Record
            # it (messages tail only — the full list is large and the failure
            # is what matters), then let it propagate to _user_facing_failure.
            timings["llm_s"] = round(
                timings["llm_s"] + time.monotonic() - t0, 2)
            llm.record("agent",
                       {"model": call_model,
                        "messages": _messages_for_record(messages[-2:]),
                        "tools": [t["function"]["name"] for t in tools]},
                       {"error": f"{type(e).__name__}: {str(e)[:400]}"}, None)
            if _trial_lane_refused(ctx, e):
                return _trial_lane_stop(ctx, worker_db, session_id, job,
                                        user_message, total_steps, timings,
                                        honesty, turn_deadline)
            raise
        timings["llm_s"] = round(timings["llm_s"] + time.monotonic() - t0, 2)
        timings["llm_calls"] += 1
        choice = llm.agent_response_choice(resp)
        msg = choice.message
        finish = getattr(choice, "finish_reason", None)
        usage = getattr(resp, "usage", None)
        actual_tpm = (
            int(getattr(usage, "prompt_tokens", 0) or 0)
            + int(getattr(usage, "completion_tokens", 0) or 0))
        if actual_tpm:
            try:
                worker_db.run(
                    dbx.reconcile_llm_tokens, reservation_id, actual_tpm,
                    config.AGENT_TPM_WINDOW_S)
                metrics = ctx.editing_metrics
                metrics["tpm_reserved_tokens_avoided"] = (
                    metrics.get("tpm_reserved_tokens_avoided", 0)
                    + max(0, estimate - actual_tpm))
            except Exception as exc:
                print(f"[agent {job['id']}] TPM reconciliation unavailable "
                      f"({str(exc)[:120]}) — keeping the safe estimate",
                      flush=True)
        llm.record("agent",
                   {"model": call_model, "messages": _messages_for_record(messages),
                    "tools": [t["function"]["name"] for t in tools],
                    "max_tokens": max_tokens,
                    # The effort the request CARRIED, and which endpoint
                    # carried it — the lane's value when it answered, the chat
                    # path's when it did not. Recording the chat value
                    # unconditionally made every lane row read
                    # reasoning_effort='none' next to a non-zero reasoning_out,
                    # which is the one place anyone looks to check this works.
                    **({"reasoning_effort": used_lane, "api": "responses"}
                       if used_lane is not None
                       else ({"reasoning_effort": extra["reasoning_effort"],
                              "api": "chat.completions"} if extra
                             else {"api": "chat.completions"})),
                    },
                   {"content": msg.content,
                    "tool_calls": [{"name": tc.function.name,
                                    "arguments": tc.function.arguments}
                                   for tc in (msg.tool_calls or [])],
                    # Recorded because its absence is what made this class of
                    # failure invisible: an empty completion at the ceiling and
                    # a deliberate empty reply look identical without it.
                    "finish_reason": finish},
                   usage)

        unread_tool_images = False
        _observation_checkpoint(ctx, msg.content)
        if visual_handoff:
            # Return through the same semantic-progress / repeated-blocker
            # gate as every other slice. Notes alone never buy more time.
            continue

        # A step that hit the token ceiling with NOTHING in it — no text, no
        # tool call — is not an answer, it is a truncation. A reasoning model
        # spends the budget deliberating and never reaches `content`. Treating
        # it as "the model chose to say nothing" is what posted "I only
        # reviewed the video" three times at a user asking for an edit. Give it
        # more room and tell it to act. If a whole physical slice still cannot
        # emit an action, checkpoint the logical turn and continue internally;
        # never turn an implementation ceiling into "send it again" work for
        # the user.
        if llm.empty_agent_response(msg, finish):
            if truncated_retries < 2:
                truncated_retries += 1
                max_tokens = min(max_tokens * 2,
                                 config.AGENT_MAX_TOKENS_CEILING)
                print(f"[job {job['id']}] model returned no usable output "
                      f"— retrying with max_tokens={max_tokens}",
                      flush=True)
                messages.append({"role": "system", "content": _TRUNCATED_NUDGE})
                continue
            fingerprint = "empty_model_completion"
            previous = _cont.get("blocker_fingerprint")
            repeats = (int(_cont.get("blocker_repeats") or 0) + 1
                       if previous == fingerprint else 1)
            # A slice that moved the edit before the model went quiet is
            # billed like any other; only one that made no progress joins
            # the unbilled run.
            no_progress = not _semantic_progressed(
                semantic_start, _semantic_progress_marker(ctx))
            if repeats < 3:
                return _durable_continuation(
                    "empty model response recovery", fingerprint, repeats,
                    stagnant=no_progress)
            unbilled = _stagnant_job_ids(_cont, job["id"], no_progress)
            result = _finalize(
                ctx, worker_db, session_id,
                "I couldn't complete this edit because the editing model "
                "repeatedly returned no usable response before producing "
                "an action. Nothing has been marked complete; any saved "
                "timeline version remains available."
                + (_UNBILLED_NOTE if unbilled else ""),
                "blocked", total_steps, timings, honesty,
                extra_meta={"unbilled_job_ids": unbilled},
                turn_deadline=turn_deadline, job=job)
            result["unbilled_job_ids"] = unbilled
            return result

        if not msg.tool_calls:
            body = (msg.content or "").strip()
            # A reply the token ceiling cut off MID-SENTENCE is not a reply
            # (round 100 — users watched turns "end mid-word"). Only the
            # empty case retried before; a partial one shipped as-is. Retry
            # shorter; out of retries, trim back to the last finished
            # sentence rather than ever posting a fragment.
            if finish == "length" and body:
                if truncated_retries < 2:
                    truncated_retries += 1
                    max_tokens = min(max_tokens * 2,
                                     config.AGENT_MAX_TOKENS_CEILING)
                    print(f"[job {job['id']}] reply cut off at the token "
                          f"ceiling — retrying with max_tokens={max_tokens}",
                          flush=True)
                    messages.append({"role": "assistant", "content": body})
                    messages.append({"role": "system",
                                     "content": _CUTOFF_NUDGE})
                    continue
                if body[-1] not in ".!?…\"'”)":
                    cut = max(body.rfind("."), body.rfind("!"),
                              body.rfind("?"))
                    if cut > 40:
                        body = body[:cut + 1]
            # A user message can arrive while the provider is drafting this
            # reply. Adopt it before the expensive complete preview and keep
            # editing; the draft remains context, not a premature response.
            steered_to = _adopt_steering_messages(
                ctx, worker_db, job, session_id, messages, seen_message_id)
            if steered_to != seen_message_id:
                seen_message_id = steered_to
                if body:
                    messages.append({"role": "assistant", "content": body})
                continue
            preflight = semantic_request.preflight(ctx)
            if preflight:
                messages.append({"role": "assistant", "content": body or "Preparing the edit."})
                messages.append({"role": "system", "content": preflight})
                continue
            if _edit_without_write_pushback(ctx, messages, plan_write_pushed):
                plan_write_pushed = True
                if body:
                    messages.insert(-1, {"role": "assistant", "content": body})
                continue
            # Auto-render first so the turn facts include the real preview.
            preview_before = (getattr(ctx, "last_preview", None) or {}).get("edl_version")
            latest, fail_note = _auto_render_if_needed(ctx, worker_db,
                                                       session_id, timings,
                                                       turn_deadline)
            if ctx.versions_written and latest["version"] not in \
                    ctx.rendered_versions and not ctx.last_preview_failure:
                # A platform/render wait boundary is not completion. Resume
                # under the same root and reconnect to the idempotent preview
                # job; never ship a "still rendering" technical stop.
                return _durable_continuation("awaiting complete preview")
            if _preview_repair_pushback(
                    ctx, messages, t_start, preview_repair_pushed,
                    turn_started=turn_started):
                preview_repair_pushed = True
                print(f"[job {job['id']}] preview v{latest['version']} "
                      "failed deterministically — requesting one corrected "
                      "EDL version instead of retrying it", flush=True)
                if body:
                    messages.append({"role": "assistant", "content": body})
                continue
            terminal_recovery = _restore_terminal_preview_failure(
                ctx, worker_db)
            if terminal_recovery:
                # Re-render the restored active version. Identical prior state
                # normally hits the immutable render cache; either way the
                # user receives a playable latest state, never the failed one.
                latest, restored_note = _auto_render_if_needed(
                    ctx, worker_db, session_id, timings, turn_deadline)
                fail_note = (fail_note or "") + (
                    "\n\n(The last attempted version failed deterministic "
                    "preview safety checks, so I restored the last usable "
                    f"edit from v{terminal_recovery['restored_from_version']} "
                    "instead of leaving a broken version active.)")
                if restored_note:
                    fail_note += restored_note
            if _quality_repair_pushback(
                    ctx, messages, t_start, quality_repair_versions,
                    turn_started=turn_started):
                print(f"[job {job['id']}] preview v{latest['version']} has "
                      "high-confidence craft defects — requesting a targeted "
                      "repair decision", flush=True)
                if body:
                    messages.append({"role": "assistant", "content": body})
                continue
            if ctx.versions_written and not _verification_complete(ctx) \
                    and not _trial_lane(ctx) \
                    and not followup_recipes.active(ctx) \
                    and int(_cont.get("verification_slices") or 0) \
                    < MAX_VERIFICATION_CONTINUATIONS \
                    and not _verification_stuck(ctx, _cont):
                # A model draft is not completion while the current immutable
                # version still has an unresolved quality record. Checkpoint
                # the consequences and keep working in another slice; never
                # make the user ask again because a slice ended between
                # repair steps. A slice that came back with exactly the same
                # unresolved set is not repeated (_verification_stuck): the
                # reply below delivers it with the findings as notes.
                _verification_version, verification = _latest_verification(ctx)
                fingerprint, _blocker_state = \
                    _objective_blocker_fingerprint(
                        getattr(ctx, "edit_plan", None), verification)
                previous = _cont.get("blocker_fingerprint")
                repeats = (int(_cont.get("blocker_repeats") or 0) + 1
                           if previous == fingerprint else 1)
                return _durable_continuation(
                    "verification repair remains", fingerprint, repeats,
                    verification_slices=int(
                        _cont.get("verification_slices") or 0) + 1)
            if ctx.versions_written and not _verification_complete(ctx):
                # The repairs are done (or the same findings came back after
                # a full repair slice): deliver the best version with an
                # export button and the open findings as notes.
                ctx.critics_advisory = True
            draft = body
            if body and not fail_note and (getattr(ctx, "last_preview", None) or {}).get(
                    "edl_version") not in (None, preview_before):
                draft = _reply_after_auto_render(ctx, client, messages, tools,
                                                 body, honesty)
            if not draft:
                if ctx.versions_written or ctx.last_preview:
                    draft = "Done — check the preview on the right."
                elif truncated_out:
                    # Kept for defensive compatibility with older continuation
                    # payloads. New empty-ceiling cases continue durably above.
                    draft = ("I couldn't produce an editing action before the "
                             "model response ended. Nothing was marked "
                             f"complete{_assets_made_note(ctx)}.")
                else:
                    draft = ("I only reviewed the video — the edit was not "
                             f"changed{_assets_made_note(ctx)}.")
            ask_repair = _asks_check(
                ctx, draft, allow_repair=turn_deadline - time.monotonic() > 150)
            if ask_repair:
                next_write = _next_ask_write(ctx)
                if next_write:
                    ask_repair += "\n" + next_write
                print(f"[job {job['id']}] ask check: open asks on "
                      f"v{latest['version']}, repair pass "
                      f"{ctx.ask_ledger.get('repairs')}", flush=True)
                if body:
                    messages.append({"role": "assistant", "content": body})
                messages.append({"role": "system", "content": ask_repair})
                continue
            if getattr(ctx, "ask_resume", None):
                # Asks are open and the request is not over: they go on in a fresh slice with
                # their writes and measured places, never a reply with them open (p5756, gate R2).
                ctx.ask_ledger["resume_write"] = ctx.ask_resume
                print(f"[job {job['id']}] ask check: open asks on v{latest['version']} "
                      "continue in the next slice", flush=True)
                return _durable_continuation("ask repair continues")
            final = _enforce_honesty(ctx, client, messages, tools, draft,
                                     start_version, honesty,
                                     user_text=quality_verifier.request_text_for(ctx))
            if getattr(ctx, "ask_verdict", None) is None:
                # A reply never says "done" for what the film does not show
                # (reply_truth, 14 Nov 2026): the screening sheets beside the
                # draft, on the turn's own model (the plan's model when only
                # the editing turn was upgraded: llm.helper_lane).
                import reply_truth
                _h_client, _h_model = llm.helper_lane(ctx, client)
                final = reply_truth.enforce(
                    ctx, _h_client, _h_model or model,
                    quality_verifier.request_text_for(ctx), final, honesty, strict=True)
            # Language MUST run on the model draft before the English
            # quality advisory is appended — otherwise a Cyrillic reply
            # plus a long Latin advisory fails the 60% script threshold
            # and ships (Robbie / project 755).
            final = _enforce_reply_language(
                ctx, client, messages, tools, final,
                user_text=quality_verifier.request_text_for(ctx), honesty=honesty)
            final = _disclose_outstanding_quality(ctx, final)
            final += _unused_fetched_audio_note(ctx)
            if fail_note:
                final += fail_note
            honesty["auto_render"] = ctx.autorendered
            outcome, billable = _turn_completion(
                ctx, "replied", fail_note=fail_note,
                truncated=truncated_out)
            final, outcome = _asks_settle(ctx, final, outcome)
            latest = ctx.latest_edl()
            if honesty.get("reply_truth_unverified"):
                outcome = "partial"
            if getattr(ctx, "ask_ledger", None):
                from score import asks as _asks
                honesty["ask_ledger"] = _asks.summary(
                    ctx.ask_ledger, getattr(ctx, "ask_verdict", None))
            import fulfillment
            final = fulfillment.disclose(ctx, final)
            if _trial_lane(ctx):
                # Q8: a trial turn always ends on a version the user can take
                # to the export paywall: the reviewers' open notes advise
                # (flash safety still holds). A "repair_required" ending
                # showed a trial user "This edit needs another pass" and no
                # Download at all (harness, 30 Oct: every prepared turn whose
                # picture QC kept its known First-cut notes)
                ctx.critics_advisory = True
            quality = _quality_handoff(ctx)
            message_meta = {
                "edl_version": latest["version"],
                "preview": ctx.last_preview,
                **quality,
                **_outcome_meta(ctx, outcome),
            }
            worker_db.run(dbx.add_message, session_id, "assistant", final,
                          message_meta)
            _complete_adopted_steers(ctx, worker_db, job)
            return {"status": ("awaiting_user" if outcome == AWAITING_USER else "replied"),
                    "edl_version": latest["version"],
                    "steps": total_steps, "auto_render": ctx.autorendered,
                    "honesty": honesty, "timings": timings,
                    # A turn that only ever hit the token ceiling delivered
                    # nothing — no edit, no asset, not even an answer. We paid
                    # the provider; the user must not. Same principle as
                    # charge_turn_credits' "a turn that got nothing back costs
                    # nothing", one layer up where the reason is visible.
                    "billable": billable, "outcome": outcome, **quality,
                    "edl_changed": _turn_edl_changed(ctx),
                    "truncated": truncated_out or None}

        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [{
                "id": tc.id, "type": "function",
                "function": {"name": tc.function.name,
                             "arguments": tc.function.arguments or "{}"},
            } for tc in msg.tool_calls],
            **llm.cached_assistant_message(msg, model),
        })

        # Everything before this boundary was visible to the model when it
        # chose the tool batch. Frames captured by the batch itself are added
        # later and must survive into the next dispatch.
        visible_message_boundary = len(messages)
        batch_committed_edl = False

        for tc in msg.tool_calls:
            if job.get("total_claims") is not None and not worker_db.run(
                    dbx.lease_is_current, job["id"], job["total_claims"]):
                raise dbx.JobLeaseLost("Agent execution ended before tool dispatch")
            name = tc.function.name
            try:
                args = agent_tools.parse_tool_arguments(tc.function.arguments)
            except (ValueError, TypeError):
                args = None
            if args is None:
                result = ("REJECTED: arguments were not valid JSON. "
                          "Send a proper JSON object.")
            else:
                t0 = time.monotonic()
                # the editor's own call (sentence_snap applies to its cuts,
                # never to the engine's or a recipe's internal ones)
                ctx._editor_tool = name
                design_note = (_single_shot_design(
                    ctx, user_message.get("content") or "")
                    if name == "render_preview" else "")
                try:
                    result = agent_tools.execute(ctx, name, args)
                    if design_note and isinstance(result, str):
                        result += design_note
                except agent_tools.AskUser as q:
                    # The question goes to the user, which makes it a reply: it
                    # is put in the customer's language (the language of the
                    # messages they typed, never the footage's). Map D08,
                    # owner 16 Nov 2026: a question in the wrong language is
                    # translated and delivered, never sent back as a refusal
                    # (ticket #980: three refusals in one turn).
                    _u_text = user_message["content"] or ""
                    _u_texts = _customer_texts(ctx, _u_text)
                    _h_client, _h_model = llm.helper_lane(ctx, client)
                    _q_verdict = reply_language.judge(
                        _h_client, _h_model or config.AGENT_MODEL,
                        _u_texts, q.question)
                    _q_flip = _language_flip(" ".join(_u_texts), _u_text,
                                             q.question, _q_verdict)
                    if _q_flip:
                        q.question = _translate_question(
                            ctx, client, q.question, _u_texts, _q_flip)
                    _cur_v = (ctx.versions_written[-1]
                              if ctx.versions_written
                              else start_version)
                    if (getattr(ctx, "ask_ledger", None) or
                            getattr(ctx, "ask_check_required", False)) and ctx.versions_written:
                        _auto_render_if_needed(ctx, worker_db, session_id,
                                               timings, turn_deadline)
                    # A question is also a customer-facing reply. It cannot
                    # bypass rendered evidence by claiming completion in its preamble.
                    import reply_truth
                    q.question = reply_truth.enforce(
                        ctx, _h_client, _h_model or model,
                        quality_verifier.request_text_for(ctx), q.question,
                        honesty, strict=True)
                    _question_outcome = ("partial" if q.question == reply_truth.UNVERIFIED
                                         else AWAITING_USER)
                    # Ending on a question cannot leave an unverified attempt
                    # behind or bypass disclosure of what actually changed.
                    repair = _asks_check(ctx, q.question, allow_repair=turn_deadline - time.monotonic() > 150)
                    if repair:
                        messages.append({"role": "tool", "tool_call_id": tc.id,
                                         "content": repair + "\n" + (_next_ask_write(ctx) or "")})
                        _activity(worker_db, session_id, name, args, "ask check requested repair", edl_version=_cur_v)
                        total_steps += 1
                        continue
                    q.question, _question_outcome = _asks_settle(
                        ctx, q.question, _question_outcome)
                    _cur_v = ctx.latest_edl().get("version", _cur_v)
                    _activity(worker_db, session_id, name, args,
                              f"asked: {q.question}",
                              edl_version=_cur_v)
                    # TRIAL_QUALITY_BUILD (31 Oct): a question to the
                    # user (music choices, which take) is the request
                    # WAITING on them, not blocked: "blocked" filed a P0
                    # ticket for every question the editor asked
                    # (ops_loop.intake files partial / blocked only).
                    # The ask ledger stays on a question too (12 Nov replay
                    # of p5345: the turn asked which track and the ledger
                    # of 14 asks was lost); its asks are open until the
                    # customer answers.
                    _asked_ledger = _asks_summary(ctx)
                    worker_db.run(dbx.add_message, session_id,
                                  "assistant", q.question,
                                  {"ask_user": _question_outcome == AWAITING_USER,
                                   "edl_version": _cur_v,
                                   "outcome": _question_outcome,
                                   **({"ask_ledger": _asked_ledger}
                                      if _asked_ledger else {})})
                    _complete_adopted_steers(ctx, worker_db, job)
                    return {"status": ("awaiting_user" if _question_outcome == AWAITING_USER else "replied"),
                            "steps": total_steps, "timings": timings,
                            "outcome": _question_outcome, "billable": False,
                            **({"ask_ledger": _asked_ledger}
                               if _asked_ledger else {})}
                except agent_tools.FeatureUpgrade as gate:
                    # Shorts and Website demos come with Pro and Max (owner,
                    # 30 Oct 2026; feature_gate.py). The tool did not run;
                    # the turn ends on the upgrade card and is never charged
                    # (anything this turn already saved stays saved).
                    return _feature_upgrade_stop(
                        ctx, worker_db, job, session_id, user_message, gate,
                        total_steps, timings, start_version)
                tt = timings["tools"].setdefault(name, {"n": 0, "s": 0.0})
                tt["n"] += 1
                tt["s"] = round(tt["s"] + time.monotonic() - t0, 2)
                if name == "render_preview" and isinstance(result, str) \
                        and followup_recipes.active(ctx):
                    check = followup_recipes.request_check(ctx)
                    if check:
                        result = result + "\n" + check
                if name == "render_preview" and isinstance(result, str) \
                        and not (isinstance(args, dict) and args.get("report")
                                 and not args.get("complete")):
                    # What the request's brief reads as kept and the timeline
                    # now changes: information on the render's result, once
                    # per finding, never a hold (request_contract.preflight).
                    try:
                        _brief_note = semantic_request.preflight(ctx)
                    except dbx.JobLeaseLost:
                        raise
                    except Exception as exc:  # noqa: BLE001 - a note never fails a render
                        print(f"[request brief] render note skipped: {str(exc)[:160]}", flush=True)
                        _brief_note = None
                    if _brief_note:
                        result = result + "\n" + _brief_note
                if name in agent_tools.WRITE_TOOLS and \
                        isinstance(result, str) and result.startswith("EDL v"):
                    ctx.write_calls.append(name)
                    import sequence_preflight
                    result += sequence_preflight.cleanup_reminder(
                        quality_verifier.request_text_for(ctx), ctx.write_calls)
                    batch_committed_edl = True
            _record_outer_tool_outcome(ctx, name, result)
            total_steps += 1
            # A fresh write's change ranges belong to ITS activity row only —
            # consume them here so a later read call the same step can never
            # re-attach the same flash.
            chg = None
            if ctx.last_change and ctx.versions_written and \
                    ctx.last_change.get("edl_version") == \
                    ctx.versions_written[-1]:
                chg, ctx.last_change = ctx.last_change, None
            _activity(worker_db, session_id, name, args, result,
                      edl_version=(ctx.versions_written[-1]
                                   if ctx.versions_written
                                   else start_version),
                      change=chg,
                      creative_blueprint=None)
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": result})

        if _serial_background_handoff(ctx):
            return _durable_continuation("awaiting serial background job")

        # Round 67 — direct sight. A look tool captured frames for the
        # AGENT'S OWN eyes this step; deliver them as image parts in a user
        # message right after the tool results (tool-role content is
        # text-only on every OpenAI-compatible provider, a user message
        # after the tool batch is the standard carrier). One message for
        # the whole batch, then the queue clears so nothing leaks into the
        # next step.
        if getattr(ctx, "pending_images", None):
            content = []
            for label, path in ctx.pending_images:
                try:
                    part = llm.image_part(path)
                except Exception as ex:
                    print(f"[job {job['id']}] could not attach look frame "
                          f"({ex})", flush=True)
                    continue
                content.append({"type": "text", "text": f"[{label}]"})
                content.append(part)
            ctx.pending_images = []
            if content:
                content.insert(0, {"type": "text", "text":
                                   "Frames for your own eyes (each picture "
                                   "is labeled; timestamps are printed "
                                   "under the tiles):"})
                messages.append({"role": "user", "content": content})
                unread_tool_images = True
                # Only now are those pixels evidence the model has received.
                # A look_at and add_zoom emitted in the SAME tool batch must
                # not let guessed coordinates pass before this message exists.
                ctx._looked_source_times.update(
                    getattr(ctx, "_pending_looked_source_times", set()))
                ctx._looked_output_times.update(
                    getattr(ctx, "_pending_looked_output_times", set()))
                for key, times in getattr(
                        ctx, "_pending_looked_asset_times", {}).items():
                    ctx._looked_asset_times.setdefault(key, set()).update(times)
            ctx._pending_looked_source_times = set()
            ctx._pending_looked_output_times = set()
            ctx._pending_looked_asset_times = {}

        # Keep the growing Grok prefix byte-stable while it is comfortably
        # below the pricing boundary. Editing earlier messages on every step
        # discards cache hits; compact in larger batches under real pressure.
        compact_history = (not llm.append_only_history(model) or
            _agent_request_token_estimate(messages, tools, max_tokens) >= (
                100000 if model.startswith("grok-")
                else config.CLAUDE_HISTORY_COMPACT_TOKENS))
        if batch_committed_edl and compact_history:
            released = _compact_consumed_look_frames(
                messages, before_index=visible_message_boundary)
            if released:
                ctx.editing_metrics["consumed_look_images_compacted"] = (
                    ctx.editing_metrics.get(
                        "consumed_look_images_compacted", 0) + released)

        # A fetched/generated visual's review is now in the model-visible
        # tool results (and, for direct sight, the image message above). The
        # next reasoning step may place it. Keeping this set through the whole
        # tool batch prevents a download+placement batch from claiming it was
        # judged before the evidence had actually reached the editor.
        if getattr(ctx, "_pending_visual_review_assets", None):
            ctx._pending_visual_review_assets.clear()

        compacted = (_compact_old_tool_results(
            messages, plan_recorded=bool(getattr(ctx, "edit_plan", None)))
            if compact_history else 0)
        if compacted:
            ctx.editing_metrics["old_tool_results_compacted"] = (
                ctx.editing_metrics.get("old_tool_results_compacted", 0)
                + compacted)

        # The broad contact sheets did their job on the first dispatch. Keep
        # exact look evidence added above, but never resend all project pixels
        # just because the model read a skill before recording its plan.
        if (compact_history or model != "gpt-6.2-sol") and _compact_initial_filmstrip(messages):
            ctx.editing_metrics["initial_filmstrip_compacted"] = 1

        # Production projects 880/922/923 spent 20, 51 and 11+ read calls
        # respectively without one EDL write. Waiting for the 10-minute
        # inactivity wall merely converts exploration into a guaranteed
        # timeout. Interrupt the loop early with an execution checkpoint;
        # analysis-only questions may still answer, while a concrete edit
        # must use the evidence already collected or name a real blocker.
        read_calls = sum(
            int(row.get("n") or 0) for name, row in timings["tools"].items()
            if name not in agent_tools.WRITE_TOOLS)
        if not ctx.versions_written and read_calls >= 8 \
                and not first_write_pushed:
            first_write_pushed = True
            ctx.editing_metrics["first_write_checkpoint"] = read_calls
            messages.append({
                "role": "user",
                "content": (
                    f"[system: EXECUTION CHECKPOINT — {read_calls} read-only "
                    "tool calls have completed and no EDL write has landed. "
                    "Do not reread the same evidence. Load another skill only "
                    "when it materially informs the next concrete write. "
                    "If the current request is a concrete edit, the NEXT "
                    "step must perform the first safe write (batch independent writes where useful), "
                    "or ask_user only when a specific missing choice/asset "
                    "truly blocks every useful edit. For a long visual-event "
                    "hunt, use find_visual_moments once, verify its candidates "
                    "in one batched look_at, then write. To cut dead time "
                    "between plays or actions, load and use find_activity. If the request is "
                    "genuinely analysis-only, answer it now.]")})
            print(f"[job {job['id']}] execution checkpoint after "
                  f"{read_calls} read-only tools and zero writes", flush=True)

        if _tool_schema_refresh_needed(ctx):
            # Stage routing avoids resending unrelated schemas after every
            # action. Explicitly loaded capabilities remain additive across
            # dispatches; this changes request size, never available power.
            names = agent_tools.compact_tool_names(ctx)
            tools = agent_tools.openai_tools(
                model, compact=True, names=names,
                engine=agent_tools.engine_on(ctx))
            ctx.editing_metrics["post_plan_tool_schemas"] = len(tools)
            ctx.editing_metrics["post_plan_tool_schema_chars"] = len(
                json.dumps(tools, separators=(",", ":")))

        # Speculative verification is a bounded changed-section proof only.
        # A complete preview is reserved for the turn-end honesty pass, so an
        # edit that takes five model steps cannot buy five full-length files.
        if ctx.versions_written and not SHUTDOWN.is_set():
            try:
                agent_tools.speculative_preview(ctx)
            except Exception:
                pass

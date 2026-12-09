"""Reference-guided edits of a moving programme window on the configured FAL route."""
import base64
import hashlib
import json
import math
import os
import tempfile

import config
import media
import videogen


def rate():
    try:
        price = float(config.VIDEO_RESTYLE_USD_PER_SECOND)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price >= 0 else None


def available():
    return bool(videogen.video_gen_available() and config.VIDEO_RESTYLE_MODEL and rate() is not None)


def source_window(ctx, edl, timeline, start, end, workdir):
    import renderer
    path = ctx.proxy_path()
    info = media.probe(path)
    fps = min(60.0, max(24.0, float(info.get("fps") or 30)))
    base = {key: edl[key] for key in ("keep", "speed", "inserts", "frame", "canvas") if edl.get(key)}
    # The delivery overlays this picture behind the programme's existing titles.
    window = renderer._stitch_window(base, timeline, start, end,
                                     (info["width"], info["height"], fps))
    source = os.path.join(workdir, "programme.mp4")
    renderer.render_edl(window, ctx.index, path, source, workdir, preview=True,
                        want_wm=False, suppress_outro=True, render_fragment=True,
                        discard_audio=True, cap_ass_override="")
    seconds = max(end - start, 3.0)
    encoded = os.path.join(workdir, "reference.mp4")
    media.run(["ffmpeg", "-y", "-i", source, "-an", "-vf",
               f"fps={fps},scale='if(gte(iw,ih),-2,720)':'if(gte(iw,ih),720,-2)',"
               "tpad=stop_mode=clone:stop_duration=3,setsar=1", "-t", f"{seconds:.6f}",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "2", encoded])
    return encoded, fps, seconds


def submit(path, image, instruction, seconds, out, submit_once):
    with open(path, "rb") as fp:
        video = "data:video/mp4;base64," + base64.b64encode(fp.read()).decode("ascii")
    model = config.VIDEO_RESTYLE_MODEL
    body = {"video_url": video, "prompt": instruction}
    if "/wan/" in model:
        body["reference_image_url"] = image
    else:
        body.update(prompt=f"Edit @Video1 using @Image1 as the appearance reference. {instruction}",
                    image_urls=[image], keep_audio=False)
    return videogen.run_queue(model, body, seconds, out, submit=submit_once)


def _reserve(conn, receipt):
    """One concurrent submitter. Poll an acknowledged submission on retry."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO app_kv(key,value) VALUES (%s,%s) "
                    "ON CONFLICT (key) DO NOTHING RETURNING key", (receipt, "{}"))
        if cur.fetchone():
            return True, {}
        cur.execute("SELECT value FROM app_kv WHERE key=%s", (receipt,))
        row = cur.fetchone()
        if row is not None:
            return False, json.loads(row["value"])
    # A definitive provider error released the prior attempt during the read.
    return _reserve(conn, receipt)


def _release(conn, receipt):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM app_kv WHERE key=%s", (receipt,))


def _submit_once(ctx, key, model, body):
    import db
    receipt = "video-restyle:" + key
    fresh, state = ctx.db.run(_reserve, receipt)
    if not fresh:
        if state.get("request_id") or state.get("status_url"):
            return state, None
        return None, "The provider has not confirmed the previous submission yet."
    sub, why = videogen.submit_request(model, body)
    if why:
        status = getattr(why, "status_code", None)
        if status == 0 or status in (400, 401, 403, 404, 413, 422, 429):
            ctx.db.run(_release, receipt)
        return None, why
    saved = {k: sub[k] for k in ("request_id", "status_url", "response_url") if sub.get(k)}
    ctx.db.run(db.kv_put, receipt, json.dumps(saved))
    return sub, None


def _charge_once(conn, project, job, key, model, prompt, cost):
    """Billing and its durable receipt commit together even if storing the clip fails."""
    import db
    receipt = "video-restyle:" + key
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM app_kv WHERE key=%s FOR UPDATE", (receipt,))
        state = json.loads(cur.fetchone()["value"])
    if state.get("charged"):
        return False
    db.insert_llm_call(conn, project, job, "video_gen", model,
                       {"model": model, "prompt": prompt[:500]}, {"storage_key": key, "cost_usd": cost}, None, None)
    db.kv_put(conn, receipt, json.dumps(dict(state, charged=True)))
    return True


def _save_asset(conn, project, key, clip_bytes, duration, model, start, end):
    import db
    with conn.cursor() as cur:
        cur.execute("SELECT key FROM app_kv WHERE key=%s FOR UPDATE", ("video-restyle:" + key,))
        if db.asset_by_key(conn, project, key):
            return
        db.insert_asset(conn, project, "video_clip", key, bytes_=clip_bytes, duration_s=duration,
                        meta={"filename": "restyled-shot.mp4", "model": model,
                              "generated": True, "source_window": [start, end]})


def _laid_picture(edl, key, a, b):
    """(kind, item) of a full-frame picture of this still already over
    program [a, b]: a cover overlay or a moving still. None when none."""
    for o in edl.get("overlays") or []:
        try:
            if o.get("asset_key") == key and o.get("fit") == "cover" \
                    and float(o["start"]) <= a + .05 and float(o["start"]) + float(o["duration_s"]) >= b - .05:
                return "overlay", o
        except (KeyError, TypeError, ValueError):
            continue
    for m in edl.get("motion") or []:
        try:
            if m.get("template") == "still_motion" and (m.get("params") or {}).get("image") == key \
                    and float(m["start"]) <= a + .05 and float(m["end"]) >= b - .05:
                return "moving still", m
        except (KeyError, TypeError, ValueError):
            continue
    return None


def animate_reference(ctx, image, a, b):
    """The supplied photograph replaces program [a, b] as an animated
    photograph over the original sound, with no video editor configured.

    9 Dec 2026, p5740 ("puts the hair down version on video as replaced of
    the original"): this laid the 1392x736 photo CONTAINED in the 9:16 film,
    a small picture over a blurred copy of itself, which the customer's eye
    and the ask check both read as "not replaced"; the editor then spliced
    the photo in as a 14 s insert and the film tripled. Now the photo FILLS
    the frame: the crop centres on its measured subject (the people, hair
    included) through the whole push; when the photo replaces the whole
    film and no crop of the current frame can hold that subject, the
    film's frame follows the photo; only a subject no frame holds is shown
    whole over a blurred copy. Titles move off the faces it shows. A cover
    overlay or moving still of the same photo already over the window is
    the replacement: nothing is laid twice."""
    import agent_tools as tools
    import depth_fx
    import frame_fit
    from score import asks
    from tools_ext.depth_tools import add_depth_effect
    key = image["storage_key"]
    edl = ctx.latest_edl()["json"]
    laid = _laid_picture(edl, key, a, b)
    if laid:
        what, item = laid
        return (f"The reference photograph already replaces {a:g}–{b:g}s as {what} {item.get('id')}, "
                "over the original sound; nothing was laid twice.")
    ident = "ref_" + hashlib.sha256(f"{key}|{a:.3f}|{b:.3f}".encode()).hexdigest()[:15]
    move = {"path": "push_in", "amount": .15, "ease": "in_out"}
    whole = frame_fit.whole_programme(edl, a, b)
    plan = frame_fit.cover_plan(ctx, image, asks.output_size(edl, ctx.index or {}),
                                margin=depth_fx.ken_burns_margin(move), whole=whole,
                                source_ar=frame_fit.source_aspect(ctx))
    notes = []
    if plan.get("frame"):
        shaped = dict(edl)
        frame_fit.set_shape(shaped, plan["frame"])
        res = ctx.write_edl(shaped, "the film's frame follows the supplied picture "
                                    f"({'the upload shape' if plan['frame'] == 'source' else plan['frame']}), "
                                    "which replaces the whole film")
        if str(res).startswith("EDL v"):
            notes.append(plan.get("note") or "")
    if plan.get("fill") == "contain":
        move["fit"] = "contain"
        if plan.get("note"):
            notes.append(plan["note"])
    elif plan.get("focus"):
        move["focus_x"], move["focus_y"] = plan["focus"]
    if plan.get("margin") == 1.0:
        move["amount"] = .05          # the smallest push keeps the whole subject
    edl = ctx.latest_edl()["json"]
    placed = next((i for i in edl.get("fx") or [] if i.get("id") == ident
                   and i.get("kind") == "ken_burns" and (i.get("source") or {}).get("asset_key") == key
                   and ((i.get("move") or {}).get("fit") or "cover") == move.get("fit", "cover")
                   and all((i.get("move") or {}).get(k) == move.get(k) for k in ("focus_x", "focus_y"))
                   and abs(i["start"] - a) < .01 and abs(i["end"] - b) < .01), None)
    if placed:
        return f"The reference photograph already covers {a:g}–{b:g}s with camera motion ({ident})."
    result = add_depth_effect(ctx, "ken_burns", start=a, end=b, asset_key=key, move=move, id=ident,
                              picture=plan)
    if result.startswith("UNAVAILABLE:"):
        result = tools.add_overlay(ctx, key, a, duration_s=b-a, fit="cover")
        if result.startswith("EDL "):
            result += "\nPlaced the full-frame reference photograph over the original soundtrack."
        return result
    if result.startswith("EDL "):
        fills = ("shown whole over a blurred copy of itself" if move.get("fit") == "contain"
                 else "filling the frame with its measured subject whole")
        result += (f"\nUsed a camera move across the supplied reference photograph, {fills}. The original "
                   "sound and programme length are preserved. Describe this as an animated photograph.")
        result += "".join("\n" + n for n in notes if n)
        result += "".join("\n" + n for n in _titles_off_the_picture(
            ctx, a, b, ident, reshaped=bool(plan.get("frame"))))
    return result


def _titles_off_the_picture(ctx, a, b, ident, reshaped=False):
    """Titles placed against the footage the photograph now hides move off
    the photograph's faces (motion_tools.keep_out_under_camera, the same
    keep-out every graphic's own write runs). Notes; [] when none moved."""
    try:
        import copy
        import motion_tools
        edl = copy.deepcopy(ctx.latest_edl()["json"])
        before = copy.deepcopy(edl.get("motion"))
        was = getattr(ctx, "frame_reshaped", False)
        try:
            # a graphic sized for the frame shape this picture replaced may be resized for its own
            ctx.frame_reshaped = was or reshaped
            notes = motion_tools.keep_out_under_camera(ctx, edl, a, b, why=f"the picture {ident}")
        finally:
            ctx.frame_reshaped = was
        if edl.get("motion") == before:
            return []
        res = ctx.write_edl(edl, f"titles moved off the faces of the picture {ident}")
        return notes if str(res).startswith("EDL v") else []
    except Exception as exc:  # noqa: BLE001 - the picture stands as placed
        print(f"[restyle] title keep-out skipped: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return []


def restyle(ctx, instruction, reference_asset_key, start, end, clock="auto"):
    import agent_tools as tools
    import db
    import storage
    from timeline import Timeline

    image, error = tools._resolve_media_asset(ctx, reference_asset_key, ("image_ref",))
    if error:
        return error
    instruction = str(instruction or "").strip()
    edl = ctx.latest_edl()["json"]
    timeline = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed"))
    source_duration = float(((getattr(ctx,"index",None) or {}).get("video") or {}).get("duration")
                            or getattr(ctx, "duration", 0) or 0.)
    if clock == "source" or (clock == "auto" and timeline.out_duration + .05 < float(end) <= source_duration + .05):
        left, right = max(0., float(start)), min(source_duration, float(end))
        kept = sum(max(0., min(b, right) - max(a, left)) for a,b in edl.get("keep") or [])
        restored = ""
        if kept + .005 < right - left:
            restored = tools.restore_range(ctx, left, right, snap_to_words=False)
            edl = ctx.latest_edl()["json"]
            timeline = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed"))
        windows = timeline.span_to_out(left, right)
        receipts = [restyle(ctx, instruction, reference_asset_key, a, b, clock="programme") for a,b in windows]
        return "\n".join(filter(None, [restored, *receipts])) or f"The original contains no footage at {left:g}–{right:g}s."
    a, b = max(0.0, float(start)), min(float(end), timeline.out_duration)
    if not instruction or b <= a:
        return "Supply a visual change and a window with moving footage on the programme."
    if not available():
        return animate_reference(ctx, image, a, b)
    ref = videogen.reference_image(tools._asset_local_path(ctx, image))
    count = max(1, math.ceil((b - a) / 10.0))
    model, price = config.VIDEO_RESTYLE_MODEL, rate()
    results = []
    for n in range(count):
        left, right = a + (b - a) * n / count, a + (b - a) * (n + 1) / count
        with tempfile.TemporaryDirectory(prefix="restyle_", dir=ctx.workdir) as work:
            source, fps, billed = source_window(ctx, edl, timeline, left, right, work)
            digest = hashlib.sha256()
            for value in (model, ref, instruction, media.sha256_file(source)):
                digest.update(value.encode())
                digest.update(b"\0")
            key = f"generated_video/{ctx.project_id}/restyle-{digest.hexdigest()}.mp4"
            existing = ctx.db.run(db.asset_by_key, ctx.project_id, key)
            if not existing:
                cost = round(billed * price, 6)
                receipt = ctx.db.run(db.kv_get, "video-restyle:" + key)
                if receipt and json.loads(receipt).get("charged") and storage.exists(key):
                    recovered = os.path.join(work, "previous.mp4")
                    storage.download_to(key, recovered)
                    ctx.db.run(_save_asset, ctx.project_id, key, os.path.getsize(recovered),
                               media.duration_of(recovered), model, left, right)
                    existing = ctx.db.run(db.asset_by_key, ctx.project_id, key)
            if not existing:
                if receipt is None:
                    over = tools._gen_budget_reject(ctx, cost, "restyle this video window")
                    if over:
                        return "\n".join([*results, over])
                generated = os.path.join(work, "returned.mp4")
                ok, why, seconds = submit(source, ref, instruction, billed, generated,
                                          lambda m, body: _submit_once(ctx, key, m, body))
                if not ok:
                    if isinstance(why, videogen.TerminalVideoFailure):
                        ctx.db.run(_release, "video-restyle:" + key)
                    return "\n".join([*results, f"Video restyle for {left:g}–{right:g}s: {why}. "
                                      "The reference can also be animated with generate_video and placed over this window."])
                cost = round(seconds * price, 6)
                if ctx.db.run(_charge_once, ctx.project_id, ctx.job["id"], key, model, instruction, cost):
                    tools.llm.charge_generation("video_gen", model, cost)
                    ctx.gen_extra_cost_usd += cost
                clip = os.path.join(work, "placed.mp4")
                returned = float(media.probe(generated)["duration"])
                # The input may include a short held tail for the provider. Remove
                # that tail and conform the returned frames to the programme clock.
                media.run(["ffmpeg", "-y", "-i", generated, "-an", "-vf",
                           f"setpts=(PTS-STARTPTS)*{billed / returned:.9f},fps={fps},"
                           "tpad=stop_mode=clone:stop_duration=1", "-t", f"{right - left:.6f}",
                           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "2", clip])
                storage.upload_file(clip, key, "video/mp4")
                ctx.db.run(_save_asset, ctx.project_id, key, os.path.getsize(clip),
                           media.duration_of(clip), model, left, right)
                ctx.videos_generated.append({"storage_key": key, "prompt": instruction[:200],
                                             "seconds": seconds})
            placed = next((o for o in ctx.latest_edl()["json"].get("overlays") or []
                           if o.get("asset_key") == key and abs(float(o["start"]) - left) < .02
                           and abs(float(o["duration_s"]) - (right - left)) < .05), None)
            if placed:
                results.append(f"{placed['id']} carries the restyle at {left:g}–{right:g}s.")
            else:
                results.append(tools.add_overlay(ctx, key, left, duration_s=right - left, fit="cover"))
    return "\n".join(results)

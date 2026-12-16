"""Still frames from a stored media object, extracted WHERE THE MEMORY IS.

Round 62. Job 1452, 2026-07-30 16:36 UTC: a user asked for a transition into
the laptop in their second scene, the agent called look_at_asset on the clip
they had dropped onto the timeline — a 4K HEVC .mov straight off a phone —
and the dispatcher died mid-decode. The customer read "I lost my connection
while working on that request", one hour after round 61b shipped for exactly
this class of death.

The pattern is the round-61b one and the rule is the same: an agent turn runs
on the dispatcher because it is network-bound, so any TOOL that does real
compute inside one does it on the smallest box in the fleet. Decoding one 4K
frame costs ~240 MB resident even single-threaded (media.frame_at's own
docstring, measured), the asset has no proxy — the only copy of a dropped-in
clip is the user's original — and a look samples four to six frames while a
filmstrip build may be decoding the same original beside it. The executor has
8 vCPU, 32 Gi and a fat pipe to storage; the dispatcher has none of those.

So the extraction is a `frames` job on the executor's /run, shaped exactly
like round 61's `capture`: not a queued job, no row, no id — one synchronous
call from inside the agent turn. The source object never crosses to the
dispatcher; only the jpegs come back, each a few tens of KB, via storage.

A remote FAILURE must not fall back to decoding locally (round 61b): that
reproduces the crash on the box we know is too small, on the retry, when the
user has waited longest. The local path in agent_tools survives only for the
deployment with no executor configured, where there is no other box.
"""

import os
import shutil
import time
import uuid

import config
import execution_inputs
import media
import motion_judge
import picture_map
import storage

# More than a look ever asks for (look_at_asset samples at most 6). A bound,
# not a tuning knob: the payload is model-shaped input and this is the line
# between "a look" and "a decode of the whole file one frame at a time".
MAX_FRAMES = 12

# The measurements that may follow the stills (motion, the picture map) decode
# far more than the stills do. They get what is left of the call's lease minus
# this much, kept for the probe, the answer and the lease's own slack.
# 15 Dec 2026, ticket 3200: ten looks at 4K clips ran beside five analyses; the
# motion scan of five of them was still decoding when the 300 s lease ended, and
# the stills, finished minutes earlier, were thrown away with it.
SCAN_RESERVE_S = 45.0


def run_frames_job(worker_db, job):
    """Executor-side runner. Returns {keys, errors, duration_s}.

    `keys[i]` is the storage key of the frame at `times[i]`, or None where
    that seek failed (`errors` says why, in frame_at's words). Per-frame
    failure is not job failure: a look that gets four of six frames is a
    look, and the caller already handles missing frames — the same contract
    the local loop in look_at_asset has always had.

    `worker_db` is unused — like a capture, a frames job writes no rows. The
    caller owns the ToolContext and any DB writes; this side only makes
    bytes.
    """
    deadline = (time.monotonic() + config.cloudflare_timeout_for("frames")
                - SCAN_RESERVE_S)
    payload = job.get("payload") or {}
    project_id = job.get("project_id")
    key = payload.get("storage_key")
    times = list(payload.get("times") or [])[:MAX_FRAMES]
    width = int(payload.get("width") or 640)
    if not key or not times:
        raise ValueError("frames job needs storage_key and times")
    workdir = os.path.join(config.TMP_DIR, f"frm_{uuid.uuid4().hex[:8]}")
    os.makedirs(workdir, exist_ok=True)
    try:
        # A sparse look needs a few seeks, not a fresh download of an entire
        # 4K upload. Use the same range-reading policy as inserted video renders.
        # The motion scan reads at most 30 s of the clip in windows it seeks
        # to, and the picture map reads it once from end to end, so neither
        # needs the whole file staged before the first still either.
        if execution_inputs.streams_asset(key, storage.object_bytes(key)):
            local = storage.presign_get(key)
        else:
            local = os.path.join(workdir, "src" + os.path.splitext(key)[1])
            storage.download_to(key, local)
        out_keys, errors = [], []
        for i, t in enumerate(times):
            fp = os.path.join(workdir, f"f{i}.jpg")
            try:
                media.frame_at(local, float(t), fp, width=width)
            except (media.MediaError, ValueError, TypeError) as ex:
                errors.append(f"@{float(t):.2f}s: {ex}")
                out_keys.append(None)
                continue
            k = (f"scratch/{project_id}/frames/"
                 f"{uuid.uuid4().hex[:10]}_{i}.jpg")
            storage.upload_file(fp, k, "image/jpeg")
            out_keys.append(k)
        dur = w_ = h_ = fps_ = None
        try:
            pi = media.probe(local)
            dur = float(pi["duration"])
            w_, h_, fps_ = pi.get("width"), pi.get("height"), pi.get("fps")
        except Exception:
            pass
        motion_profile = None
        if payload.get("motion_profile"):
            try:
                motion_profile = motion_judge.analyze_video(
                    local, dur, deadline=deadline)
            except Exception as ex:  # noqa: BLE001 - the stills stand alone
                print(f"[frames] motion not measured: {str(ex)[:160]}",
                      flush=True)
        pictures = picture_map.run_on(local, deadline=deadline) \
            if payload.get("picture_map") else None
        # Dims ride along because the caller usually has none: browser
        # uploads record duration only, and the aspect feeds the screen
        # detector's plausibility check (probe applies the display matrix, so
        # a rotated phone clip reports its true shape).
        return {"keys": out_keys, "errors": errors, "duration_s": dur,
                "width": w_, "height": h_, "fps": fps_,
                "motion_profile": motion_profile,
                "picture_map": pictures}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

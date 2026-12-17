"""Analyse a subscriber's staged clips while they are still uploading.

THE GAP (ticket #3203, 15 Dec 2026, p6839). A Studio selection waits in the
tray until the customer presses Send, and its analysis waited with it. One
customer uploaded 40 clips over 95 minutes, 33 of them 4K, beside an idle
render box; Send then queued 40 analyses in one second, the box ran at 99 %
CPU and the last clip was ready 52 minutes later.

THE FIX. Each video clip that lands in a subscriber's tray gets one hidden
``index`` job at once, ``ahead: true``. The worker (indexer.run_ahead_job)
stores the clip's index by content hash and changes nothing the customer sees:
the clip stays staged, Send alone decides what joins the timeline, and the
analysis Send queues then finds the result instead of computing it.

The payload also carries ``proxy_only``, the existing mark of an index job
that is not "the analysis of this video", so every reader (the Studio's
progress, "still analysing", tray_submit's one-job-per-asset rule) leaves it
out. The queue runs at most two at a time, behind everybody's own analyses
(worker/db.claim_job). It is never charged.

NOT QUEUED for an account the subscribe wall stops, while the box is not
routed (it is the fixed-cost provider), or for the first clip of a project
without footage: Send makes that one the main video, whose fuller analysis
does not reuse a clip's.

Kill switch: app_kv ``analysis_ahead`` = {"on": false}.
"""
import upload_proxy

KEY = "analysis_ahead"


def payload(asset_id):
    return {"asset_id": int(asset_id), "ahead": True, "proxy_only": True,
            "execution_provider": "box"}


def becomes_main_video(cur, project_id, asset_id):
    """No footage yet and no earlier clip in the tray."""
    cur.execute("""SELECT 1 FROM assets
                   WHERE project_id = %s AND id <> %s
                     AND (kind = 'original' OR (kind = 'video_clip'
                          AND COALESCE(meta->>'staged', '') = 'true'))
                   LIMIT 1""", (int(project_id), int(asset_id)))
    return cur.fetchone() is None


def maybe_enqueue(cur, user_id, project_id, asset_id, gated, enqueue):
    """The ahead job's id, or None. Runs in a savepoint: an upload that landed
    is never lost to a problem in here."""
    if gated:
        return None
    cur.execute("SAVEPOINT analysis_ahead")
    try:
        job_id = None
        if (upload_proxy._kv(cur, KEY) or {}).get("on", True) \
                and upload_proxy.box_live(cur) \
                and not becomes_main_video(cur, project_id, asset_id):
            job_id = enqueue(cur, int(project_id), int(user_id), "index",
                             payload(asset_id))
        cur.execute("RELEASE SAVEPOINT analysis_ahead")
        return job_id
    except Exception as exc:  # noqa: BLE001 - Send analyses the clip anyway
        cur.execute("ROLLBACK TO SAVEPOINT analysis_ahead")
        cur.execute("RELEASE SAVEPOINT analysis_ahead")
        print(f"[analysis_ahead] asset {asset_id}: {str(exc)[:160]}",
              flush=True)
        return None

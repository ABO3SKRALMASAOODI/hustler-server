"""Automatic intake: every NEW customer failure becomes a ticket within a
minute, without waiting for the hourly Reviewer (owner, 29 Oct 2026:
"Failures are no longer tolerated. Any failure is handled immediately by an
agent automatically").

A tick (every minute in the web process, one gunicorn worker at a time via
an advisory lock) reads what failed since the last tick and files it:

  job       a real customer's video_jobs row that FAILED (index, preview,
            final, agent_turn, mcp_tool, shorts_plan, ...)
  reply     an error reply the customer saw in the chat (meta.error) whose
            job was not already filed
  request   a Studio request that ended unfulfilled (agent_turn done with
            outcome partial or blocked, not continued). A request that
            ended on a question to the user (ask_user: outcome
            awaiting_user, or an older worker's status awaiting_user with
            outcome blocked) is waiting on the customer, not a failure.
  upload    an upload the customer could not get in (upload_failed, or
            upload_rejected unless the file was accepted anyway), and any
            transfer that fell silent without landing and without saying why
            (no heartbeat for UPLOAD_SILENT_AFTER; 18 of 23 lost uploads left
            nothing else behind, census 6 Nov 2026)
  player    the editor could not play the customer's video (player_error)
  mcp       an MCP tool error that was ours, not the AI app's mistake
            (internal, unclassified, timeout, upload, unavailable or
            transient; corrections and prerequisites are the caller's)
  proxy     the browser could not build the playback proxy (P1)
  held      a payment landed HELD_GRACE ago and the request the subscribe
            wall held before it has still not run (ticket #11), on a plan
            whose Studio could run it (an MCP-only plan hands it to the
            customer's own assistant instead)
  gaps      what should have happened by a measured deadline and did not, or
            a measured fact no failure row carries (ops_loop.gaps)
  refusal   one tool refused again and again on a project, read as the calls
            land, while the turn is still running (ops_loop.refusals)
  credits   a subscription's credits gone with the request undone: P0, and the
            owner hears it at once (ops_loop.paid_out)

One ticket per CAUSE: the cause key is derived from the failure's own
signature (`auto-<source>-<kind>-<signature>`), so one customer's retry loop
and the same failure in other accounts fold into one ticket. A new failure
after a ticket closed reopens it (recurrence + 1), however it was closed; only
an owner decision stays closed, and is reported in the digest (store.decide).

Severity is what happened to the customer, never who pays and never what an
error sentence says. A failure is filed at once at P1 and looked at again when
its grace runs out (ops_loop.recovery): still stuck, it goes to P0, and the
Mac's P0 watch (check_fixer.sh p0, every 5 minutes, up to 3 Fixers at once)
starts a Fixer; got past it, the ticket stays open for the daily Fixer and nobody
is paged. Every P0 is
emailed to the owner with where it stands (p0_state: NOT HANDLED, BEING FIXED,
FIX LIVE, WAITING ON CUSTOMER, STILL STUCK; at most two emails an episode), as
is a scheduled agent that stopped running (cockpit_alerts).

Writes go through ops_loop.store (tickets only, guarded); reads are bounded
by time and use the existing (updated_at|created_at, ...) indexes.
"""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from admin_metrics import defs
from ops_loop import EXCLUDED_USER_IDS, recovery

TICK_LOCK_ID = 7_710_291_029
WATERMARK_KEY = "ops_intake_watermark"
OVERLAP = timedelta(minutes=10)     # late commits are still seen
FIRST_LOOKBACK = timedelta(minutes=30)  # a fresh install never replays history
MAX_PER_TICK = 400
# worker/net_fetch.PolicyError's sentence (and worker/egress_guard's): the
# worker refused a link because its address is inside our network (cloud
# metadata, loopback, private ranges). Our own constant, never a customer's
# words (tests/test_ops_intake.py checks the worker still says it).
EGRESS_REFUSAL = "refusing a URL that points inside our network"
PROBE_LOOKBACK = timedelta(days=7)
# The webhook resumes a held request seconds after the payment; this long
# after it, a request still waiting was dropped.
HELD_GRACE = timedelta(minutes=3)
# The watch runs every 5 minutes (owner, 7 Nov 2026: "nor issues neither latency
# in handling them is accepted") and a Fixer marks its ticket in its first
# minute: this long means a watch came and went, or every Fixer slot is taken.
UNHANDLED_AFTER = timedelta(minutes=10)
FIXING_STALE = timedelta(hours=6)
# A P0 handed back with a note is waiting on something (a replay, a rating, a
# release): the next run could only repeat the last. Without this quiet every
# watch would start a Fixer on it, and the weekly limit is what stopped them all
# for 70 hours. A new failure on it ends the quiet at once.
# 8 Nov: 6 h re-picked #386, #387, #401 and #883 every 6 hours: a Fixer
# claimed, found nobody stuck and nothing to change, and handed back within two
# minutes, each run costing Claude usage. A new failure, a failed proof or a
# customer stuck still re-picks at once; only a quiet hand-back waits a day.
RELEASE_QUIET = timedelta(hours=24)
# A scheduled agent's own heartbeat (ops_review.py heartbeat). For 70 hours from
# 2 Nov nothing ran and nothing said so; the alert can only live here, because
# whatever stopped them stops anything else on the Mac too.
HEARTBEAT_LATE = {"p0_watch": timedelta(minutes=20),    # 3 runs missed
                  "fixer": timedelta(hours=26),
                  # Hourly again from 12 Nov (it ran every 6 h with 7 h
                  # late until the weekly reset): 3 runs missed.
                  "reviewer": timedelta(hours=3)}
# Reviews are late when a settled, reviewable session has waited this long with
# no review that covers it: the oldest one `ops_review.py pending` would list.
# 15 Nov: this read "no review written for 24 h" and told the owner the
# reviews had stopped while the Reviewer ran every hour and nobody had a
# session to review (the paywall is on); 2 reviews came 2 minutes later. A
# Reviewer that stops running is the heartbeat's alert above.
REVIEWS_LATE = timedelta(hours=24)
# The Reviewer's own window (REVIEWER.md: `pending --days 3`).
REVIEWS_LOOKBACK = timedelta(days=3)
# Finding the pending sessions reads three days of every customer's work
# (5-70 s from the Mac), too slow for an admin request or the alert's minute.
# The intake tick looks once a quarter hour, after its own pass, and keeps the
# answer in app_kv; the alert and the admin read that row. A look older than
# REVIEW_LOOK_LATE is itself reported, so a broken look never goes quiet.
REVIEW_BACKLOG_KEY = "ops_review_backlog"
REVIEWS_CHECK_EVERY = timedelta(minutes=15)
REVIEW_LOOK_LATE = timedelta(hours=2)
# The intake's own last pass. It ticks every minute; a pass that keeps raising
# leaves no ticket and no row, and until now only the next morning's digest said
# so. The alert runs on its own scheduler, so it outlives a broken tick.
INTAKE_LATE = timedelta(minutes=15)
# A running transfer beats every 4 minutes (lib/upload.js HEARTBEAT_MS), so this
# long with nothing heard is a transfer that stopped.
UPLOAD_SILENT_AFTER = timedelta(minutes=15)
UPLOAD_ALIVE_KINDS = ("upload_started", "upload_resumed", "upload_progress",
                      "upload_interrupted", "upload_handed_off")
P1_JOB_TYPES = ("preview_check", "filmstrip")
# agent_turn result.status of a request the trial or plan budget held.
BUDGET_STATUSES = ("budget",)
# A turn an operator started on a customer's project, not one they asked for. An
# error is still a ticket, but nobody is waiting on it: 8 of 58 pages in 14 days
# were the repair batch of 3-4 Nov, "stuck" with no customer there to get past it.
OPERATOR_REPAIR = "COALESCE(j.payload->>'operator_repair', '') <> ''"
# A request that ended unfulfilled: not a slice handing over, and not a question
# waiting on the customer.
ENDED_SHORT = """(j.type = 'agent_turn' AND j.state = 'done'
           AND j.result->>'outcome' IN ('partial', 'blocked')
           AND COALESCE(j.result->>'status', '') <> 'awaiting_user'
           AND COALESCE(j.result->>'continued_job_id', '') = '')"""
MCP_OURS = ("internal_error", "unclassified", "timeout", "upload_error",
            "executor_version_mismatch")
MCP_OURS_OUTCOMES = ("transient_failure", "unavailable", "unsafe")

# Error classes worth naming in a cause key (first match wins); anything
# else is keyed by a hash of the normalised error text.
ERROR_CLASSES = (
    # Before "not-found": "moov atom not found" is a customer's cut-short file,
    # not one of our objects going missing.
    ("truncated-media", re.compile(r"moov atom not found|unfinished file",
                                   re.I)),
    ("no-executor", re.compile(r"no remote executor|modal or cloudflare is "
                               r"required", re.I)),
    ("scratch-space", re.compile(r"scratch space", re.I)),
    ("oom", re.compile(r"out-of-memory|oom|exit -9", re.I)),
    ("wall-clock", re.compile(r"wall-clock|timed out|timeout", re.I)),
    ("lease", re.compile(r"exceeded its executor lease", re.I)),
    ("version-skew", re.compile(r"different code|readiness mismatch|source "
                                r"version does not match", re.I)),
    ("deploy-kill", re.compile(r"deploy in progress|new release|shutting "
                               r"down|lost the executor", re.I)),
    ("shard-busy", re.compile(r"shard is busy|stayed busy|no container "
                              r"instance", re.I)),
    ("model-unreachable", re.compile(r"insufficient_quota|credits remaining|"
                                     r"http 429|reach the editing model",
                                     re.I)),
    ("not-found", re.compile(r"headobject|404|nosuchkey|not found", re.I)),
)
_NUM = re.compile(r"\d+(?:[.,:]\d+)*")
_HEX = re.compile(r"\b[0-9a-f]{6,}\b", re.I)
_PATH = re.compile(r"(/[\w.\-]+)+")
_URL = re.compile(r"https?://\S+")
_SLUG = re.compile(r"[^a-z0-9]+")


def _aware(v):
    if v is None:
        return None
    if isinstance(v, str):
        v = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _naive(v):
    return _aware(v).astimezone(timezone.utc).replace(tzinfo=None)


def slug(text, limit=40):
    return _SLUG.sub("-", (text or "").lower()).strip("-")[:limit].strip("-")


def normalise(text):
    """The error with its ids, numbers, paths and links removed, so two
    occurrences of one cause read the same."""
    t = _URL.sub("<url>", text or "")
    t = _PATH.sub("<path>", t)
    t = _HEX.sub("<id>", t)
    t = _NUM.sub("#", t)
    return " ".join(t.lower().split())[:160]


def signature(text):
    for name, rx in ERROR_CLASSES:
        if rx.search(text or ""):
            return name
    norm = normalise(text)
    if not norm:
        return "no-error-text"
    return hashlib.sha1(norm.encode()).hexdigest()[:8]


def cause_key(*parts):
    key = "auto-" + "-".join(p for p in (slug(x) for x in parts) if p)
    key = re.sub(r"-{2,}", "-", key)[:80].strip("-")
    return key if len(key) >= 3 else "auto-failure"


def _short(text, n=180):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


# ── What failed since `since` ────────────────────────────────────────────

def _customers(alias="u"):
    return f"{defs.customer(alias)} AND NOT ({alias}.id = ANY(%(internal)s))"


def scan(cur, since, now):
    """Failures in (since, now], newest last: dicts with ref, source, at,
    user_id, project_id, severity, cause_key, title, detail."""
    p = {"since": _aware(since), "since_naive": _naive(since),
         "now": _aware(now), "now_naive": _naive(now),
         "internal": list(EXCLUDED_USER_IDS),
         "limit": MAX_PER_TICK}
    out = []
    cur.execute(f"""
        SELECT j.id, j.type, j.user_id, j.project_id, j.updated_at AS at,
               LEFT(j.error, 600) AS error, j.payload->>'tool' AS tool,
               {OPERATOR_REPAIR} AS operator_repair
          FROM video_jobs j JOIN users u ON u.id = j.user_id
         WHERE j.updated_at > %(since)s AND j.updated_at <= %(now)s
           AND j.state = 'failed' AND {_customers()}
         ORDER BY j.updated_at LIMIT %(limit)s""", p)
    failed_jobs = set()
    for r in cur.fetchall():
        failed_jobs.add(str(r["id"]))
        kind = r["type"] + (f"-{r['tool']}" if r.get("tool") else "")
        sig = signature(r["error"])
        out.append({
            "ref": f"job:{r['id']}", "source": "job", "at": r["at"],
            "user_id": r["user_id"], "project_id": r["project_id"],
            "severity": "P1" if r["type"] in P1_JOB_TYPES
                        or r.get("operator_repair") else "P0",
            "cause_key": cause_key("job", kind, sig),
            "title": _short(f"{kind} job failed: {r['error'] or 'no error'}"),
            "detail": _short(r["error"], 600), "job_id": r["id"],
            "job_type": r["type"], "tool": r.get("tool")})
    cur.execute(f"""
        SELECT m.id, m.created_at AS at, m.meta->>'error' AS error,
               NULLIF(m.meta->>'job', '') AS job, LEFT(m.content, 600) AS text,
               p.user_id, p.id AS project_id
          FROM chat_messages m
          JOIN projects p ON p.chat_session_id = m.session_id
          JOIN users u ON u.id = p.user_id
         WHERE m.created_at > %(since_naive)s
           AND m.created_at <= %(now_naive)s
           AND m.role = 'assistant' AND COALESCE(m.meta->>'error', '') <> ''
           AND {_customers()}
         ORDER BY m.created_at LIMIT %(limit)s""", p)
    replies = cur.fetchall()
    jobs_of_replies = [int(r["job"]) for r in replies
                       if (r["job"] or "").isdigit()
                       and r["job"] not in failed_jobs]
    filed_elsewhere = set()
    if jobs_of_replies:
        # The reply belongs to a job that failed earlier (already filed by
        # an earlier tick): the job is the failure, the reply its symptom.
        cur.execute("""SELECT id FROM video_jobs WHERE id = ANY(%s)
                        AND state = 'failed'""", (jobs_of_replies,))
        filed_elsewhere = {str(r["id"]) for r in cur.fetchall()}
    for r in replies:
        if r["job"] in failed_jobs or r["job"] in filed_elsewhere:
            continue
        out.append({
            "ref": f"msg:{r['id']}", "source": "reply", "at": _aware(r["at"]),
            "user_id": r["user_id"], "project_id": r["project_id"],
            "severity": "P0",
            "cause_key": cause_key("reply", r["error"], signature(r["text"])),
            "title": _short(f"Error reply ({r['error']}): {r['text']}"),
            "detail": _short(r["text"], 600)})
    cur.execute(f"""
        SELECT j.id, j.user_id, j.project_id, j.updated_at AS at,
               j.result->>'outcome' AS outcome,
               COALESCE(j.result->>'status', '') AS status,
               LEFT(COALESCE(j.result->>'honesty', j.result->>'text', ''),
                    600) AS why, {OPERATOR_REPAIR} AS operator_repair
          FROM video_jobs j JOIN users u ON u.id = j.user_id
         WHERE j.updated_at > %(since)s AND j.updated_at <= %(now)s
           AND {ENDED_SHORT} AND {_customers()}
         ORDER BY j.updated_at LIMIT %(limit)s""", p)
    for r in cur.fetchall():
        # The turn's status says WHY it ended unfulfilled (first_cut,
        # budget, blocked, replied, ...). Without it every unfulfilled
        # request folded into one key, so a trial budget stop "recurred" the
        # fixed box range-read P0 #60 (ticket #69). A budget stop is the
        # trial's own limit answering with the plans: filed, never paged. On a
        # subscription it is not that: ops_loop.paid_out pages it.
        status = r.get("status") or ""
        out.append({
            "ref": f"request:{r['id']}", "source": "request", "at": r["at"],
            "user_id": r["user_id"], "project_id": r["project_id"],
            "severity": "P2" if status in BUDGET_STATUSES
                        else "P1" if r.get("operator_repair") else "P0",
            "cause_key": cause_key("request", r["outcome"],
                                   "" if status == r["outcome"] else status),
            "title": f"A Studio request ended {r['outcome']} (not fulfilled)",
            "detail": _short(r["why"], 600), "job_id": r["id"]})
    cur.execute(f"""
        SELECT ce.id, ce.kind, ce.user_id, ce.project_id, ce.created_at AS at,
               ce.detail
          FROM client_events ce JOIN users u ON u.id = ce.user_id
         WHERE ce.kind IN ('upload_failed', 'upload_rejected', 'player_error',
                           'upload_proxy_failed', 'mcp_error_response',
                           'director_fell_back', 'director_taste')
           AND ce.created_at > %(since)s AND ce.created_at <= %(now)s
           AND {_customers()}
         ORDER BY ce.created_at LIMIT %(limit)s""", p)
    for r in cur.fetchall():
        item = _event_failure(r)
        if item:
            out.append(item)
    out.extend(_held_not_resumed(cur, since, now, p))
    out.extend(_stopped_uploads(cur, since, now, p))
    from ops_loop import paid_out, refusals
    for reader in (refusals.scan, paid_out.scan):
        out.extend(_guarded(reader, cur, since, now, p))
    out.sort(key=lambda f: _aware(f["at"]))
    return out


def _guarded(reader, cur, since, now, p):
    """One reader that breaks never costs the intake its tick, and files itself
    (gaps.scan does the same)."""
    try:
        return reader(cur, since, now, p)
    except Exception as e:
        name = f"{reader.__module__.rsplit('.', 1)[-1]}-{reader.__name__}"
        print(f"⚠️ [ops_intake] {name}: {type(e).__name__}: {e}", flush=True)
        return [{"ref": f"broken:{name}:{_aware(now):%Y%m%d%H}", "source": "gap",
                 "at": _aware(now), "user_id": None, "project_id": None,
                 "severity": "P1", "cause_key": cause_key("gap", "check-broken",
                                                          name),
                 "title": _short(f"A failure check is broken: {name}"),
                 "detail": _short(f"{type(e).__name__}: {e}", 600)}]


# A resume call that found the file already whole in storage: no bytes move.
_WHOLE_IN_STORAGE = ("({a}.kind = 'upload_resumed' "
                     "AND COALESCE({a}.detail->>'assembled', 'false') = 'true')")


def _stopped_uploads(cur, since, now, p):
    """Transfers whose last sign of life fell into this window, and that never
    landed and never said why. An `upload_failed` row was filed on its own; a
    proxy's bytes land as part of the original they belong to, and a link
    import has no transfer (no bytes): its index job reports it. One row per
    project and size: a resumed transfer is the same upload, judged by its last
    sign of life, and its ref is that row, so a transfer that comes back and
    stops again is a new stop. A landing ends it from the moment the transfer
    began (its last start or resume), so a beat recorded just after the landing
    does not reopen it. A resume that found the object whole in storage
    (`assembled`) is no transfer: nothing is left to send, so it is neither a
    sign of life nor a new beginning (#401, 18 Nov: 2.17 GB landed 18:18:55
    through the hand-off, the page's resume calls at 18:18:55 and 18:19:00 read
    assembled, and the second was filed as a stop and paged). Only a row about
    this file ends it: another file
    landing or failing in the project says nothing about this one. A row with no
    size cannot be told apart, so it counts. The same file (same size, same
    customer) landing in another project ends it as well: the customer moved
    it there and it arrived (#1355, 1 Dec)."""
    q = dict(p, kinds=list(UPLOAD_ALIVE_KINDS),
             fresh_copy=recovery.FRESH_COPY,
             silent_from=_naive(since - UPLOAD_SILENT_AFTER),
             silent_to=_naive(now - UPLOAD_SILENT_AFTER))
    cur.execute(f"""
        SELECT last.* FROM (
            SELECT DISTINCT ON (ce.user_id, ce.project_id, ce.detail->>'bytes')
                   ce.id, ce.kind, ce.user_id, ce.project_id, ce.created_at AS at,
                   ce.detail
              FROM client_events ce JOIN users u ON u.id = ce.user_id
             WHERE ce.kind = ANY(%(kinds)s)
               AND ce.created_at > %(silent_from)s
               AND ce.created_at <= %(now)s
               AND ce.project_id IS NOT NULL
               AND ce.detail->>'bytes' IS NOT NULL
               AND COALESCE(ce.detail->>'kind', 'original') <> 'proxy'
               AND NOT {_WHOLE_IN_STORAGE.format(a='ce')}
               AND {_customers()}
             ORDER BY ce.user_id, ce.project_id, ce.detail->>'bytes',
                      ce.created_at DESC) last
         WHERE last.at <= %(silent_to)s
           AND EXISTS (SELECT 1 FROM projects pr WHERE pr.id = last.project_id)
           -- The page started the same file again in this project at another
           -- size: iOS rewrites a screen recording or a Photos export while it
           -- is read, so the first read fails (NotFoundError) and the page
           -- re-reads it whole a few bytes shorter. That is the same upload
           -- carried on; the later transfer is judged on its own row (#401,
           -- 12 Dec: 13,555,381 bytes stopped at 0 sent, the page re-read
           -- 13,553,260 bytes 1.4 s later and it landed 6 s after that;
           -- 24 Nov: IMG_2720.mov, 375,819,828 then 375,261,727, landed).
           AND NOT EXISTS (
                 SELECT 1 FROM client_events again
                  WHERE again.user_id = last.user_id
                    AND again.project_id = last.project_id
                    AND again.kind IN ('upload_started', 'upload_resumed')
                    AND again.detail->>'filename' IS NOT NULL
                    AND again.detail->>'filename' = last.detail->>'filename'
                    AND again.detail->>'bytes' <> last.detail->>'bytes'
                    AND COALESCE(again.detail->>'kind', 'original') <> 'proxy'
                    AND again.created_at >= last.at
                    AND again.created_at <= last.at + interval '30 minutes')
           -- The customer picked the file again in another project and that copy
           -- landed. An iPhone exports a Photos video afresh on every pick, so
           -- the copy has the same name and nearly the same size, never surely
           -- the same bytes (#401, 21 Dec: user 3971's IMG_3507.mov could not be
           -- read at 189,874,050 bytes, was picked again in a new project at
           -- 189,874,058 and landed; the first page kept beating, and the watch
           -- paged a P0 for a customer who already had their edit).
           AND NOT EXISTS (
                 SELECT 1 FROM client_events again
                   JOIN client_events landed
                     ON landed.user_id = again.user_id
                    AND landed.project_id = again.project_id
                    AND landed.detail->>'bytes' = again.detail->>'bytes'
                    AND landed.created_at >= again.created_at
                  WHERE again.user_id = last.user_id
                    AND again.project_id <> last.project_id
                    AND again.kind IN ('upload_started', 'upload_resumed')
                    AND again.detail->>'filename' = last.detail->>'filename'
                    AND COALESCE(again.detail->>'kind', 'original') <> 'proxy'
                    AND abs((again.detail->>'bytes')::numeric
                            - (last.detail->>'bytes')::numeric)
                        <= %(fresh_copy)s * (last.detail->>'bytes')::numeric
                    AND again.created_at >= (
                          SELECT min(st.created_at) FROM client_events st
                           WHERE st.project_id = last.project_id
                             AND st.user_id = last.user_id
                             AND st.detail->>'bytes' = last.detail->>'bytes'
                             AND st.created_at > last.at - interval '2 days')
                    AND landed.kind IN ('upload_landed', 'upload_deduped',
                                        'upload_original_ready')
                    AND COALESCE(landed.detail->>'original_pending',
                                 'false') <> 'true')
           AND NOT EXISTS (
                 SELECT 1 FROM client_events done
                  WHERE done.user_id = last.user_id
                    -- The same file landing in another of the customer's
                    -- projects ends it too: the customer moved it there and it
                    -- arrived (#1355, 1 Dec: user 2820 left p6382 mid-transfer
                    -- for a new project, re-picked the same 2,273,721,418-byte
                    -- file, and it landed there 14 min later).
                    AND (done.project_id = last.project_id
                         OR (done.project_id IS NOT NULL
                             AND done.detail->>'bytes' IS NOT NULL
                             AND done.detail->>'bytes' = last.detail->>'bytes'
                             AND done.kind <> 'upload_failed'))
                    -- Since this transfer began, not since its last beat: a
                    -- beat the page sent as the parts finished can be recorded
                    -- after the server's own landing row (#401, 14 Nov: landed
                    -- 01:54:56.335, the 30 s beat 01:54:56.620).
                    AND done.created_at >= COALESCE((
                          SELECT max(st.created_at) FROM client_events st
                           WHERE st.project_id = last.project_id
                             AND st.user_id = last.user_id
                             AND st.kind IN ('upload_started', 'upload_resumed')
                             AND NOT {_WHOLE_IN_STORAGE.format(a='st')}
                             AND st.detail->>'bytes' = last.detail->>'bytes'
                             AND st.created_at <= last.at
                             AND st.created_at > last.at - interval '2 days'),
                        last.at)
                    AND (done.detail->>'bytes' = last.detail->>'bytes'
                         OR done.detail->>'bytes' IS NULL
                         OR last.detail->>'bytes' IS NULL)
                    AND (done.kind IN ('upload_failed', 'upload_original_ready')
                         OR (done.kind IN ('upload_landed', 'upload_deduped')
                             AND COALESCE(done.detail->>'original_pending',
                                          'false') <> 'true')))
         ORDER BY last.at LIMIT %(limit)s""", q)
    out = []
    for r in cur.fetchall():
        d = _detail(r)
        left = r["kind"] == "upload_interrupted"
        # The page went away but handed the rest to the browser
        # (video_services/upload_handoff.py), and that stopped too.
        handed = r["kind"] == "upload_handed_off" or d.get("via") == "handoff"
        sent = d.get("sent_bytes", d.get("bytes_done"))
        out.append({
            "ref": f"stopped:{r['id']}", "source": "upload", "at": _aware(r["at"]),
            "user_id": r["user_id"], "project_id": r["project_id"],
            "severity": "P1", "bytes": d.get("bytes"),
            "file_kind": d.get("kind"),
            "cause_key": cause_key("upload-stopped",
                                   "handoff" if handed else
                                   "page-left" if left else "no-signal"),
            "title": ("An upload the browser carried on after the page went "
                      "away stopped without landing" if handed else
                      "An upload stopped without landing: the page went away"
                      if left else
                      "An upload stopped without landing: nothing heard"),
            "detail": _short(f"{d.get('filename') or 'file'} · {d.get('bytes')} "
                             f"bytes · {d.get('kind') or 'original'} · sent "
                             f"{sent if sent is not None else 'unknown'} · last "
                             f"heard {r['kind']}", 600)})
    return out


def _held_not_resumed(cur, since, now, p):
    """Paid customers whose held request never ran (see the module doc).
    The window trails by HELD_GRACE; the plans reply must predate the
    payment by at most the resume window (held_request.WINDOW_H)."""
    from video_services import held_request
    q = dict(p, held_since=_naive(since - HELD_GRACE),
             held_until=_naive(now - HELD_GRACE),
             window_h=held_request.WINDOW_H)
    cur.execute(f"""
        SELECT pay.id AS payment_id, pay.user_id, pay.occurred_at AS at,
               pay.plan, h.id AS plans_id, h.project_id, h.surface, h.wall_at,
               h.wall_meta
          FROM payments pay JOIN users u ON u.id = pay.user_id
          CROSS JOIN LATERAL (
                SELECT m.id, pr.id AS project_id, m.created_at AS wall_at,
                       m.meta AS wall_meta,
                       m.meta->>'surface' AS surface
                  FROM projects pr
                  JOIN chat_messages m ON m.session_id = pr.chat_session_id
                 WHERE pr.user_id = pay.user_id AND m.role = 'assistant'
                   AND m.meta->>'kind' = 'subscription_plans'
                   AND m.meta ? 'blocked_prompt'
                   AND NOT (m.meta ? 'replayed_at')
                   AND m.created_at <= pay.occurred_at
                   AND m.created_at > pay.occurred_at
                                      - make_interval(hours => %(window_h)s)
                   AND NOT EXISTS (
                         SELECT 1 FROM chat_messages n
                          WHERE n.session_id = m.session_id AND n.id > m.id
                            AND n.role = 'user')
                 ORDER BY m.id DESC LIMIT 1) h
         WHERE pay.occurred_at > %(held_since)s
           AND pay.occurred_at <= %(held_until)s
           AND pay.amount_cents > 0 AND pay.status IN ('completed', 'paid')
           AND {_customers()}
         ORDER BY pay.occurred_at LIMIT %(limit)s""", q)
    out, seen = [], set()
    for r in cur.fetchall():
        if r["plans_id"] in seen:
            continue                    # Paddle's paid + completed rows
        seen.add(r["plans_id"])
        try:
            if not held_request.studio_lane_open(cur, r["user_id"]):
                continue                # handed to the customer's assistant
            if held_request.assistant_took_over(cur, r["user_id"],
                                                r["wall_at"],
                                                r["wall_meta"]):
                continue                # its assistant made it (D1V)
        except Exception:
            pass                        # unknown lane: file it, look at it
        out.append({
            "ref": f"held:{r['plans_id']}", "source": "held",
            "at": _aware(r["at"]) + HELD_GRACE,
            "user_id": r["user_id"], "project_id": r["project_id"],
            "severity": "P0",
            "cause_key": cause_key("held", "request-not-resumed"),
            "title": "A request the subscribe wall held did not run after "
                     "the customer paid",
            "detail": _short(f"plan {r['plan']} · {r['surface'] or 'chat'} "
                             f"wall · plans reply {r['plans_id']} · payment "
                             f"{r['payment_id']}", 600)})
    return out


def _detail(row):
    d = row.get("detail")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            d = {"text": d}
    return d if isinstance(d, dict) else {}


def _event_failure(r):
    d = _detail(r)
    base = {"ref": f"event:{r['id']}", "at": _aware(r["at"]),
            "user_id": r["user_id"], "project_id": r["project_id"]}
    kind = r["kind"]
    if kind == "upload_rejected":
        if d.get("accepted"):
            return None             # stored and analysed: not a failure
        reason = str(d.get("reason") or "rejected")
        size = d.get("bytes")
        # Whoever's file it is, a refusal stopped them: the second look says
        # whether a finished copy landed. Left stuck, the cause gets the product
        # change that stops it hurting the customer (FIXER.md section 11).
        return dict(base, source="upload", bytes=size, file_kind=d.get("kind"),
                    severity="P0", refused=True,
                    cause_key=cause_key("upload-rejected", reason),
                    title=_short(f"Upload refused: {reason}"),
                    detail=_short(f"{reason} · {size} bytes · "
                                  f"{d.get('ext') or ''} "
                                  f"{('duration ' + str(d['duration_s']) + ' s') if d.get('duration_s') else ''}",
                                  600))
    if kind == "upload_failed":
        reason = str(d.get("reason") or "failed")
        return dict(base, source="upload", severity="P0", bytes=d.get("bytes"),
                    file_kind=d.get("kind"), offline=bool(d.get("offline")),
                    cause_key=cause_key("upload-failed", signature(reason)
                                        if len(reason) > 40 else reason),
                    title=_short(f"Upload failed: {reason}"),
                    detail=_short(f"{reason} · {d.get('bytes')} bytes · stage "
                                  f"{d.get('stage') or 'foreground'}", 600))
    if kind == "player_error":
        media = d.get("media_error") or {}
        code = media.get("code") if isinstance(media, dict) else media
        ext = (str(d.get("src_path") or "").rsplit(".", 1) + [""])[1][:5]
        return dict(base, source="player", severity="P0",
                    cause_key=cause_key("player-error", f"code{code}"
                                        if code is not None else "", ext),
                    title=_short(f"The editor could not play the video "
                                 f"(media error {code}, .{ext})"),
                    detail=_short(json.dumps({k: d.get(k) for k in (
                        "media_error", "is_proxy", "is_mobile", "video_w",
                        "video_h", "src_path")}, default=str), 600))
    if kind == "upload_proxy_failed":
        reason = str(d.get("reason") or "failed")
        # 8 of 9 proxy read failures were followed by a failed upload or no
        # landing within 6 minutes, so it blocks unless the file lands anyway.
        return dict(base, source="proxy", severity="P0",
                    cause_key=cause_key("proxy-failed", reason),
                    title=_short(f"The browser could not build the playback "
                                 f"proxy: {reason}"),
                    detail=_short(json.dumps(d, default=str), 600))
    if kind == "mcp_error_response":
        cat, outcome = d.get("category"), d.get("outcome")
        if outcome in ("correction_needed", "prerequisite") or (
                cat not in MCP_OURS and outcome not in MCP_OURS_OUTCOMES):
            return None             # the AI app's correction, not our failure
        tool = str(d.get("tool") or "tool")
        # "unclassified" means none of our markers matched: often a validation
        # the caller fixes, sometimes ours. The second look tells them apart by
        # what happened: the same tool worked afterwards, or it did not.
        return dict(base, source="mcp", severity="P0", tool=tool,
                    cause_key=cause_key("mcp", tool, outcome or cat),
                    title=_short(f"MCP {tool} answered an error ({outcome or cat})"
                                 + (f": {d['message']}" if d.get("message")
                                    else "")),
                    detail=_short(d.get("message") or json.dumps(
                        d, default=str), 600))
    if kind == "director_fell_back":
        # The Director's First cut did not land and the chain delivered in the
        # same job (worker/score/film.py). The customer got a result, so it is
        # never P0, but the film's cause is a ticket like any failure: one per
        # stage and kind of failure, never per sentence.
        stage = str(d.get("stage") or "film")
        reason = str(d.get("reason") or "")
        head = reason.split(":", 1)[0].strip().lower()[:40] if ":" in reason[:48] else signature(reason)
        return dict(base, source="director", severity="P1",
                    cause_key=cause_key("director", stage, head),
                    title=_short(
                        # today's renderer had delivered; the engine's own
                        # trial drawing of the same film failed afterwards
                        f"The engine's shadow drawing failed: {reason}"
                        if d.get("engine_mode") == "shadow" else
                        f"The Director's First cut fell to the chain at {stage}: {reason}"),
                    detail=_short(json.dumps(d, default=str), 600))
    if kind == "director_taste":
        # The last look set the Director's film beside its upload and the
        # upload won frames (worker/score/taste.py): the named devices were
        # removed ("cut"), or the customer got the plain floor film
        # ("floor"). The customer has a clean result, so never P0; the film
        # the Director first wrote is a quality gap with a cause, one ticket
        # per decision and supply class.
        decision = str(d.get("decision") or "cut")
        return dict(base, source="director", severity="P1",
                    cause_key=cause_key("director-taste", decision, str(d.get("cls") or "")),
                    title=_short(f"The Director's film lost {d.get('for_upload')} of {d.get('pairs')} frames to its upload: "
                                 + ("the plain floor film was delivered" if decision == "floor"
                                    else f"{len(d.get('removed') or [])} devices removed")),
                    detail=_short(json.dumps(d, default=str), 600))
    return None


# ── Filing ───────────────────────────────────────────────────────────────

def _watermark(cur, now):
    cur.execute("SELECT value FROM app_kv WHERE key = %s", (WATERMARK_KEY,))
    row = cur.fetchone()
    try:
        v = json.loads(row["value"]) if row else {}
    except (TypeError, ValueError):
        v = {}
    at = v.get("at") if isinstance(v, dict) else None
    return (_aware(at) if at else now - FIRST_LOOKBACK), v


def run(rcur, wcur, now=None):
    """One intake pass. Returns {"seen", "filed", "tickets": [...]}.

    The window overlaps the previous one by OVERLAP so a row committed late
    is still seen; refs filed in that overlap are remembered in the
    watermark (`recent`), so nothing is counted twice whatever the ticket's
    history holds. A failure the customer might still get past is filed at P1
    and looked at again when its grace runs out (ops_loop.recovery)."""
    from ops_loop import gaps, recovery, store
    now = _aware(now) or datetime.now(timezone.utc)
    if not _tables_ready(rcur):
        return {"seen": 0, "filed": 0, "tickets": [], "skipped": "no tables"}
    mark, state = _watermark(rcur, now)
    state = state if isinstance(state, dict) else {}
    recent = dict(state.get("recent") or {})
    watching = dict(state.get("watching") or {})
    since = min(mark, now) - OVERLAP
    failures = [f for f in scan(rcur, since, now) + gaps.scan(rcur, since, now)
                if f["ref"] not in recent]
    failures, probes = _without_probes(rcur, failures, now)
    filed, touched = 0, {}
    for f in failures:
        # One failure's savepoint: a bad row never loses the others.
        wcur.execute("SAVEPOINT ops_intake_one")
        try:
            severity, look = recovery.plan(f, rcur)
            t, action = store.record_failure(wcur, dict(f, severity=severity))
        except Exception as e:
            wcur.execute("ROLLBACK TO SAVEPOINT ops_intake_one")
            print(f"⚠️ [ops_intake] {f.get('ref')}: {type(e).__name__}: {e}",
                  flush=True)
            continue
        wcur.execute("RELEASE SAVEPOINT ops_intake_one")
        # When it was seen, not when it happened: a stop or a re-rating is
        # filed long after its own moment and must still be remembered.
        recent[f["ref"]] = now.isoformat(timespec="seconds")
        if action != "duplicate":
            filed += 1
            touched[t["id"]] = {"id": t["id"], "cause_key": t["cause_key"],
                                "severity": t["severity"],
                                "status": t["status"], "action": action}
            if look and action in ("opened", "attached", "reopened",
                                   "attached_to_closed") and \
                    len(watching) < recovery.MAX_WATCHED:
                watching[f["ref"]] = look
    blocked = recovery.settle(rcur, wcur, watching, now)
    keep_after = now - OVERLAP - timedelta(minutes=5)
    recent = {r: at for r, at in recent.items()
              if _aware(at) >= keep_after}
    store.put_state(wcur, WATERMARK_KEY, {"at": now.isoformat(),
                                          "seen": len(failures),
                                          "filed": filed, "recent": recent,
                                          "watching": watching})
    out = {"seen": len(failures), "filed": filed,
           "tickets": list(touched.values()), "left_blocked": blocked}
    if probes:
        out["probes"] = probes
    return out


def _without_probes(cur, failures, now):
    """Leave out the failures of accounts probing our network.

    13 Dec 2026 (tickets #3052, #3069, #3080): fourteen fresh accounts in
    three hours pasted links at the cloud metadata address (169.254.169.254
    as decimal, hex, 0.0.0.0, LOCALHOST., a rebinding host) and asked the
    agent for our keys. The worker refused every one and nothing leaked, but
    each refusal, and each rebinding try that landed on a public host (HTTP
    409), was filed as a blocked customer and paged P0s for days. An account
    whose link the worker refused as an internal address in the last week is
    probing us: its failures are not a customer's, so they are counted
    (`probes`, and a log line) and not filed. A failed lookup files
    everything, as before."""
    users = sorted({f["user_id"] for f in failures if f.get("user_id")})
    if not users:
        return failures, 0
    try:
        cur.execute("""SELECT DISTINCT user_id FROM video_jobs
                        WHERE user_id = ANY(%s) AND state = 'failed'
                          AND updated_at > %s
                          AND position(%s in COALESCE(error, '')) > 0""",
                    (users, now - PROBE_LOOKBACK, EGRESS_REFUSAL))
        probers = {r["user_id"] for r in cur.fetchall()}
    except Exception as e:
        print(f"⚠️ [ops_intake] probe lookup: {type(e).__name__}: {e}",
              flush=True)
        return failures, 0
    if not probers:
        return failures, 0
    kept = [f for f in failures if f.get("user_id") not in probers]
    left = len(failures) - len(kept)
    print(f"[ops_intake] {left} failure(s) of {len(probers)} account(s) "
          f"probing internal addresses not filed: {sorted(probers)}",
          flush=True)
    return kept, left


def _tables_ready(cur):
    cur.execute("SELECT to_regclass('public.tickets') AS t")
    return bool((cur.fetchone() or {}).get("t"))


# ── What needs a person now ──────────────────────────────────────────────

# When a ticket last became someone's to act on, and when it was last claimed.
# Never updated_at: every new failure bumps it, so a stuck P0 looked more alive
# the more customers it hurt (#77 sat 22 h in 'fixing' and took 5 failures).
OPENED_AT = """(SELECT max((h->>'at')::timestamptz) FROM
                  jsonb_array_elements(history) h
                 WHERE h->>'event' IN ('opened', 'recurred', 'reopened',
                                       'escalated', 'released',
                                       'verify_failed'))"""
CLAIMED_AT = """COALESCE((SELECT max((h->>'at')::timestamptz) FROM
                  jsonb_array_elements(history) h
                 WHERE h->>'event' = 'fixing'), updated_at)"""
# The hand-back RELEASE_QUIET runs from: the latest 'released', unless a
# 'verify_failed' came after it (a failed proof is taken again at once).
RELEASED_AT = """(SELECT CASE WHEN h->>'event' = 'released'
                              THEN (h->>'at')::timestamptz END
                    FROM jsonb_array_elements(history) WITH ORDINALITY e(h, i)
                   WHERE h->>'event' IN ('released', 'verify_failed')
                   ORDER BY i DESC LIMIT 1)"""
# The last time a Fixer acted on the ticket: claimed it, put its fix live, or
# handed it back with a note. The owner's test for an email (7 Nov 2026): a
# customer is stuck and no Fixer has claimed or released the ticket since that
# customer's failure. #387 was released at 07:30 with its fix live and waiting
# on a replay; when the 6 h quiet ended at 13:30 the owner was told "customer
# blocked, not handled" although nobody had failed on it since the release.
HANDLED_AT = """(SELECT max((h->>'at')::timestamptz) FROM
                  jsonb_array_elements(history) h
                 WHERE h->>'event' IN ('fixing', 'live', 'released',
                                       'verify_failed'))"""
# The first time a customer needed it again after that: a new failure, or the
# ticket coming back (recurred after a close, reopened, raised to P0).
STUCK_AGAIN_AT = f"""(SELECT min((h->>'at')::timestamptz) FROM
                  jsonb_array_elements(history) h
                 WHERE h->>'event' IN ('failure', 'recurred', 'reopened',
                                       'escalated')
                   AND (h->>'at')::timestamptz > {HANDLED_AT})"""
NEEDED_AT = """(SELECT max((h->>'at')::timestamptz) FROM
                  jsonb_array_elements(history) h
                 WHERE h->>'event' IN ('opened', 'recurred', 'reopened',
                                       'escalated'))"""


def _stuck_since(r):
    """When a customer became stuck on this P0 with no Fixer on it since, or
    None when a Fixer claimed, shipped or handed it back after its latest
    failure. One nobody ever claimed counts from its (re)opening; one a Fixer
    touched counts from the first failure after that touch, so more customers
    do not make it look fresher."""
    handled = _aware(r.get("handled_at"))
    if not handled:
        return _aware(r.get("needed_at") or r["created_at"])
    back = _aware(r.get("stuck_again_at"))
    last = _aware(r.get("last_seen"))
    if not back and last and last > handled:
        back = last             # past FAILURE_REFS_KEPT: no entry, only the time
    return back


def unhandled(cur, now=None, after=UNHANDLED_AFTER, stale=FIXING_STALE):
    """P0 tickets a customer is stuck on and no Fixer is acting on: what the
    owner is emailed about. An open one counts from the customer's failure: one
    nobody ever claimed, or one that failed again after a Fixer released it,
    is named once the 5-minute watch had `after` to take it. A ticket a Fixer
    released with its fix live and nobody failed on since is handled, however
    long its replay takes: the watch takes it again after RELEASE_QUIET
    (pending_p0), and that is not the owner's to hear about. A 'fixing' claim
    older than `stale` is named only if a customer failed after the claim."""
    now = _aware(now) or datetime.now(timezone.utc)
    if not _tables_ready(cur):
        return []
    cur.execute(f"""
        SELECT id, cause_key, title, severity, status, occurrences,
               recurrence_count, first_seen, last_seen, created_at,
               updated_at, {NEEDED_AT} AS needed_at, {CLAIMED_AT} AS claimed_at,
               {HANDLED_AT} AS handled_at, {STUCK_AGAIN_AT} AS stuck_again_at,
               (SELECT count(DISTINCT h->>'user') FROM
                  jsonb_array_elements(history) h
                 WHERE h->>'event' = 'failure') AS users
          FROM tickets
         WHERE status IN ('open', 'fixing') AND severity = 'P0'
         ORDER BY id""")
    out = []
    for r in cur.fetchall():
        stuck = _stuck_since(r)
        if not stuck:
            continue
        if r["status"] == "fixing":
            since = _aware(r["claimed_at"])
            late = since and now - since >= stale
        else:
            since = stuck
            late = now - since >= after
        if late:
            d = dict(r)
            d["opened_at"] = since
            d["waiting_min"] = int((now - since).total_seconds() // 60)
            out.append(d)
    return out


def pending_p0(cur, now=None, stale=FIXING_STALE):
    """P0 tickets the Mac's Fixer should take now: open ones, unless a Fixer
    handed one back within RELEASE_QUIET and nothing failed on it since, and
    'fixing' ones claimed more than `stale` ago (a run that died)."""
    now = _aware(now) or datetime.now(timezone.utc)
    if not _tables_ready(cur):
        return []
    cur.execute(f"""SELECT id, cause_key, title, status, occurrences,
                          recurrence_count, updated_at, last_seen
                     FROM tickets
                    WHERE severity = 'P0'
                      AND ((status = 'open'
                            AND (COALESCE({RELEASED_AT}, 'epoch') < %s
                                 OR last_seen > {RELEASED_AT}))
                           OR (status = 'fixing' AND {CLAIMED_AT} < %s))
                    ORDER BY id""", (now - RELEASE_QUIET, now - stale))
    return [dict(r) for r in cur.fetchall()]


# ── Where each P0 stands, for the owner's email (owner, 7 Nov 2026) ───────
# p0_state reads one P0 episode from the ticket's history: who holds it, what
# is live, what was proven. The owner's email (cockpit_alerts.p0_alerts) sends
# only three kinds, and every ISSUE ends in FIXED or BLOCKED: "you need to make
# sure that you actually don't accidentally start omitting issues or things
# that gets unfixed".
NOT_HANDLED = "NOT HANDLED"     # nobody on it, or handed back with no fix
BEING_FIXED = "BEING FIXED"     # a Fixer holds the claim
FIX_LIVE = "FIX LIVE"           # the fix is live and nobody failed since
WAITING_ON_CUSTOMER = "WAITING ON CUSTOMER"  # release --waiting-on-customer
STILL_STUCK = "STILL STUCK"     # a customer failed after the fix, nobody on it
FIXED = "FIXED"                 # proven: 'verified', or closed through the gate
NOT_FIXED = "NOT FIXED"         # the proof failed ('verify_failed')
P0_ISSUE_AFTER = timedelta(minutes=10)   # ISSUE: first claim, or this long
P0_PROOF_BOUND = timedelta(hours=4)      # BLOCKED if not proven by then,
P0_BLOCKED_REPEAT = timedelta(hours=24)  # and again every this long
P0_MAIL_WINDOW = timedelta(days=3)  # closed ones stay this long; open ones always


def _hist_at(h):
    try:
        return _aware(datetime.fromisoformat(
            str(h.get("at")).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _episode(history, now):
    """The latest episode of a ticket as of `now`, read from its history in the
    order it was written: when it opened and became P0, the Fixers' claims,
    hand-backs (with the waiting_on_customer field the release CLI writes) and
    fixes put live, and the customers' failures."""
    ep = None
    for h in history or []:
        if not isinstance(h, dict):
            continue
        at = _hist_at(h)
        if at is None or at > now:
            continue
        ev = h.get("event")
        if ev in ("opened", "recurred", "reopened"):
            ep = {"opened_at": at, "declared": h.get("severity"),
                  "escalated": None, "claims": [], "releases": [],
                  "lives": [], "failures": [], "proofs": [],
                  "verify_failed": [], "release_note": None,
                  "wont_fix": None, "closed_at": None}
        elif ep is None:
            continue
        elif ev == "escalated" and h.get("severity", "P0") == "P0":
            ep["escalated"] = ep["escalated"] or at
        elif ev == "failure":
            ep["failures"].append((at, h.get("user"), h.get("detail")))
        elif ev == "fixing":
            ep["claims"].append(at)
        elif ev == "released":       # (at, waiting on customer, quiet)
            ep["releases"].append((at, h.get("waiting_on_customer") or None,
                                   True))
            ep["release_note"] = h.get("note")
        elif ev == "verify_failed":  # a hand-back the watch takes at once
            ep["releases"].append((at, None, False))
            ep["proofs"].append((at, False, None))
            ep["verify_failed"].append((at, h.get("note")))
            ep["release_note"] = h.get("note")
        elif ev == "verified":
            ep["proofs"].append((at, True, h.get("replay")))
        elif ev == "wont_fix":
            ep["wont_fix"] = (at, h.get("reason"))
        elif ev == "live":
            ep["lives"].append((at, str(h.get("sha") or "")))
        elif ev == "fixed":
            ep["closed_at"] = at
            if not ep["lives"] and h.get("fix_sha"):
                ep["lives"].append((at, str(h["fix_sha"])))
            ep["proofs"].append((at, True, h.get("replay")))  # the gate
    if ep:
        ep["is_p0"] = ep["declared"] in (None, "P0") or bool(ep["escalated"])
        # A P1 raised to P0 is the owner's from the raising.
        ep["p0_at"] = (ep["escalated"] if ep["declared"] not in (None, "P0")
                       and ep["escalated"] else ep["opened_at"])
    return ep


def _stamp(at):
    return f"{at:%Y%m%dT%H%M%S}"


def p0_state(t, now, after=UNHANDLED_AFTER, stale=FIXING_STALE):
    """Where the latest episode of P0 ticket `t` (a tickets row with its
    history) stands at `now`, or state None while it is not known yet: opened
    under `after` ago and unclaimed, or a customer failed again under `after`
    ago and no Fixer answered yet (the watch's turn).

      NOT HANDLED          nobody claimed it `after` on from a customer's
                           failure; a Fixer handed it back with no fix live
                           and without --waiting-on-customer; or a claim older
                           than `stale` that a customer failed after
      BEING FIXED          a Fixer holds the claim (also after a failure on
                           a live fix: it was picked up again)
      FIX LIVE             the latest fix is live and no customer failed after
      WAITING ON CUSTOMER  handed back with --waiting-on-customer and no
                           customer failed since: only their return moves it
      STILL STUCK          a fix is live, a customer failed after it, and
                           nobody holds it: the watch takes it again

    `variant` tells one occurrence of a state from the next (the sha, the
    claim, the hand-back), so the email is deduplicated per change; `since`
    is when the state began, for the hold."""
    now = _aware(now)
    ep = _episode(t.get("history"), now)
    if not ep or not ep["is_p0"] or t.get("status") not in (
            "open", "fixing", "fixed", "wont_fix"):
        return None
    status = t["status"]
    p0_at = ep["p0_at"]
    fails = [f[0] for f in ep["failures"]]
    last_seen = _aware(t.get("last_seen"))

    def first_failure_after(x):
        later = [f for f in fails if f > x]
        if later:
            return min(later)
        if last_seen and x < last_seen <= now:
            return last_seen     # past FAILURE_REFS_KEPT: no entry, only the time
        return None

    claims, releases = ep["claims"], ep["releases"]
    released_at, waiting, quiet = releases[-1] if releases else (None,) * 3
    live_at, sha = ep["lives"][-1] if ep["lives"] else (None, None)
    proof_at, proven, replay = max(((a, ok, r) for a, ok, r in ep["proofs"]
                                    if live_at and a >= live_at),
                                   default=(None,) * 3, key=lambda p: p[0])
    handled = max(claims + [r for r, *_ in releases]
                  + [x for x, _ in ep["lives"]], default=None)
    # The first failure nobody answered: since the opening, or since a Fixer
    # last claimed, shipped or handed it back.
    stuck = (p0_at if handled is None else first_failure_after(handled)) \
        if status in ("open", "fixing") else None
    after_fix = first_failure_after(live_at) if live_at else None
    reclaimed = max((c for c in claims if after_fix and c > after_fix),
                    default=None)
    users = {f[1] for f in ep["failures"] if f[1] is not None}
    users_after = {f[1] for f in ep["failures"]
                   if f[1] is not None and live_at and f[0] > live_at}
    details = [f[2] for f in ep["failures"] if f[2]]
    state = variant = since = None
    if stuck and status == "fixing" and claims and now - claims[-1] >= stale:
        state, variant, since = (NOT_HANDLED, "stale" + _stamp(claims[-1]),
                                 claims[-1] + stale)
    elif proof_at and not proven:
        state, variant, since = NOT_FIXED, _stamp(proof_at), proof_at
    elif live_at and not after_fix and proven:
        state, variant, since = FIXED, sha[:12], proof_at
    elif live_at and not after_fix:
        state, variant, since = FIX_LIVE, sha[:12], live_at
    elif live_at and status == "fixing":
        at = reclaimed or claims[-1] if claims else live_at
        state, variant, since = BEING_FIXED, _stamp(at), at
    elif live_at and status == "open":
        if stuck is None and waiting:
            state, variant, since = (WAITING_ON_CUSTOMER, _stamp(released_at),
                                     released_at)
        elif stuck is None or now - stuck >= after:
            state, variant, since = STILL_STUCK, sha[:12], (
                released_at if stuck is None else stuck + after)
    elif status == "fixing":
        at = claims[-1] if claims else p0_at
        state, variant, since = (BEING_FIXED,
                                 _stamp(at) if claims else "claimed", at)
    elif status == "open" and stuck is None and releases:
        if waiting:
            state, variant, since = (WAITING_ON_CUSTOMER, _stamp(released_at),
                                     released_at)
        else:
            state, variant, since = (NOT_HANDLED, "released"
                                     + _stamp(released_at), released_at)
    elif status == "open" and stuck and now - stuck >= after:
        state, variant, since = NOT_HANDLED, _stamp(stuck), stuck + after
    # When the watch should have a Fixer on it and none does (pending_p0):
    # open past its grace, a plain hand-back's quiet over, or a dead claim.
    due_at = None
    if status == "open" and stuck:
        due_at = stuck + after
    elif status == "open" and releases and not waiting:
        due_at = released_at + (RELEASE_QUIET if quiet else timedelta()) + after
    elif status == "fixing" and claims:
        due_at = claims[-1] + stale
    last_fail = max(fails + ([last_seen] if last_seen and last_seen > p0_at
                             and last_seen <= now else []), default=None)
    return {
        "id": t["id"], "title": t.get("title") or "", "status": status,
        "state": state, "variant": variant, "since": since, "p0_at": p0_at,
        "claimed_at": claims[0] if claims else None,
        "last_claim_at": claims[-1] if claims else None,
        "reclaimed_at": reclaimed,
        "verified_at": proof_at if proven else None,
        "proof": replay if proven else None,
        "verify_fails": len(ep["verify_failed"]),
        "verify_note": (ep["verify_failed"][-1][1] if ep["verify_failed"]
                        else None),
        "release_note": ep["release_note"],
        "waiting_now": (waiting if status == "open" and releases and
                        stuck is None and not proven else None),
        "due_at": due_at,
        "wont_fix_at": ep["wont_fix"][0] if ep["wont_fix"] else None,
        "wont_fix_reason": (ep["wont_fix"][1] if ep["wont_fix"] else None)
        or t.get("wont_fix_reason"),
        "root_cause": t.get("root_cause"),
        "verify_failed_at": proof_at if proof_at and not proven else None,
        "retaken_at": max((c for c in claims if proof_at and c > proof_at),
                          default=None),
        "released_at": released_at,
        "waiting_on_customer": waiting if state == WAITING_ON_CUSTOMER else None,
        "handed_back": state in (NOT_HANDLED, STILL_STUCK) and stuck is None
        and status == "open" and bool(releases),
        "quiet_until": (released_at + RELEASE_QUIET
                        if released_at and quiet and stuck is None else None),
        "live_sha": sha, "live_at": live_at, "closed_at": ep["closed_at"],
        "replay_owed": bool(live_at) and not proven,
        "failed_after_fix_at": after_fix,
        "customers": len(users) or int(t.get("users") or 0) or 1,
        "customers_after_fix": len(users_after) or (1 if after_fix else 0),
        "stuck_now": bool(not live_at or after_fix),
        "stuck_since": stuck, "last_failure_at": last_fail,
        "what": details[-1] if details else None,
        "details": details,
        "stale_claim": state == NOT_HANDLED and status == "fixing",
    }


def p0_states(cur, now=None):
    """p0_state for every P0 ticket touched within P0_MAIL_WINDOW, with its
    row under 'row' (the cockpit re-reads a state as it stood at a moment)."""
    now = _aware(now) or datetime.now(timezone.utc)
    if not _tables_ready(cur):
        return []
    # Any ticket whose history was ever P0 (a P0 lowered to P1 stays the
    # owner's until it is proven), open ones however old, closed ones for
    # P0_MAIL_WINDOW: nothing unproven drops out of the email.
    cur.execute("""SELECT id, title, severity, status, history, last_seen,
                          created_at, updated_at, root_cause, wont_fix_reason
                     FROM tickets
                    WHERE (severity = 'P0'
                           OR history @> '[{"severity": "P0"}]'::jsonb)
                      AND (status IN ('open', 'fixing')
                           OR (status IN ('fixed', 'wont_fix')
                               AND GREATEST(updated_at, last_seen) >= %s))
                    ORDER BY id""", (now - P0_MAIL_WINDOW,))
    out = []
    for r in cur.fetchall():
        s = p0_state(dict(r), now)
        if s:
            s["row"] = dict(r)
            out.append(s)
    return out


def watch_report(cur, now=None):
    """What the P0 watch last said, from its heartbeat: 'beat', minutes since
    it ran (None if it never beat), and 'running' of 'top', the Fixers it found
    running and the most it runs at once (None from a watch that did not say).
    Tells the owner why a P0 sits open: the watch stopped (the Mac asleep or
    offline, or the weekly usage limit), or all its Fixers are busy."""
    now = _aware(now) or datetime.now(timezone.utc)
    cur.execute("SELECT value FROM app_kv WHERE key = %s",
                ("ops_heartbeat_p0_watch",))
    row = cur.fetchone()
    out = {"beat": None, "running": None, "top": None}
    try:
        v = json.loads(row["value"])
        at = _aware(v["at"])
        out["beat"] = int((now - at).total_seconds() // 60)
        out["running"], out["top"] = v.get("fixers_running"), v.get("fixers_max")
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    return out


def watch_beat(cur, now=None):
    """Minutes since the P0 watch last ran, or None if it never beat."""
    return watch_report(cur, now)["beat"]


def silent_agents(cur, now=None):
    """The scheduled agents that stopped, read from their own heartbeats, the
    intake's own last pass and its review-backlog look, and customer sessions
    left unreviewed for REVIEWS_LATE (none waiting is never an alert). An agent that never beat yet
    says nothing: its first beat arms it. Nobody watched the watcher for 70
    hours."""
    now = _aware(now) or datetime.now(timezone.utc)
    keys = {f"ops_heartbeat_{a}": a for a in HEARTBEAT_LATE}
    keys[WATERMARK_KEY] = "intake"
    keys[REVIEW_BACKLOG_KEY] = "session review check"
    late = dict(HEARTBEAT_LATE, intake=INTAKE_LATE)
    late["session review check"] = REVIEW_LOOK_LATE
    cur.execute("SELECT key, value FROM app_kv WHERE key = ANY(%s)",
                (sorted(keys),))
    out = []
    for r in cur.fetchall():
        try:
            value = json.loads(r["value"])
            at = _aware(value["at"])
        except (TypeError, ValueError, KeyError):
            continue
        agent = keys[r["key"]]
        if now - at > late[agent]:
            out.append({"agent": agent, "last_at": at,
                        "silent_min": int((now - at).total_seconds() // 60)})
        if agent == "session review check" and value.get("since"):
            since = _aware(value["since"])
            if now - since > REVIEWS_LATE:
                out.append({"agent": "session reviews", "last_at": since,
                            "silent_min": int((now - since).total_seconds()
                                              // 60),
                            "waiting": value.get("waiting"),
                            "oldest": value.get("key")})
    return out


def _waiting_since(s):
    """When a pending session started waiting for a review: when it settled;
    for a reviewed one whose fingerprint moved, when what moved it happened
    (never before that review)."""
    from ops_loop import sessions
    at = _aware(s["ended_at"]) + sessions.SETTLE
    prev = s.get("previous_review")
    if prev:
        later = [_aware(prev.get("reviewed_at"))]
        later += [_aware(e.get("created_at"))
                  for e in getattr(s, "next_events", [])]
        later += [_aware(p.get("at")) for p in getattr(s, "next_payments", [])]
        later += [_aware(h.get("at"))
                  for h in getattr(s, "next_subscription", [])]
        at = max([at] + [t for t in later if t])
    return at


def review_backlog(cur, now=None):
    """The settled, reviewable sessions no review covers, found exactly as
    `ops_review.py pending` finds them: {"since": when the oldest began
    waiting, "key": its session key, "waiting": how many}, or None when there
    is nothing to review."""
    from ops_loop import sessions
    now = _aware(now) or datetime.now(timezone.utc)
    conn = getattr(cur, "connection", None)
    # A failed read inside an open transaction must not abort the caller's.
    guard = conn is not None and getattr(conn, "autocommit", True) is False
    if guard:
        cur.execute("SAVEPOINT review_backlog")
    try:
        found, _ = sessions.pending(cur, now - REVIEWS_LOOKBACK, now)
    except Exception:
        if guard:
            cur.execute("ROLLBACK TO SAVEPOINT review_backlog")
        raise
    if guard:
        cur.execute("RELEASE SAVEPOINT review_backlog")
    backlog = None
    if found:
        oldest = min(found, key=_waiting_since)
        backlog = {"since": _waiting_since(oldest), "key": oldest["key"],
                   "waiting": len(found)}
    return backlog


def look_review_backlog(rcur, wcur, now=None):
    """Once a quarter hour: find the review backlog and keep it in app_kv
    for silent_agents. Returns what it kept, or None when the last look is
    still fresh."""
    from ops_loop import store
    now = _aware(now) or datetime.now(timezone.utc)
    rcur.execute("SELECT value FROM app_kv WHERE key = %s",
                 (REVIEW_BACKLOG_KEY,))
    row = rcur.fetchone()
    try:
        last = _aware(json.loads(row["value"])["at"]) if row else None
    except (TypeError, ValueError, KeyError):
        last = None
    if last and timedelta(0) <= now - last < REVIEWS_CHECK_EVERY:
        return None
    backlog = review_backlog(rcur, now) or {}
    value = {"at": now.isoformat(),
             "since": backlog["since"].isoformat() if backlog else None,
             "key": backlog.get("key"), "waiting": backlog.get("waiting", 0)}
    store.put_state(wcur, REVIEW_BACKLOG_KEY, value)
    return value


# ── The scheduler ────────────────────────────────────────────────────────

def _connect(read_only):
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from database_config import preferred_database_url
    opts = "-c statement_timeout=30000 -c lock_timeout=2000"
    if read_only:
        opts += " -c default_transaction_read_only=on"
    conn = psycopg2.connect(preferred_database_url(),
                            cursor_factory=RealDictCursor, connect_timeout=10,
                            options=opts)
    # Reads autocommit; the writes of one pass are one transaction.
    conn.autocommit = read_only
    return conn


def run_tick(now=None, rconn=None, wconn=None):
    """One locked pass on its own connections (the web process tick)."""
    own = rconn is None
    rconn = rconn or _connect(True)
    wconn = wconn or _connect(False)
    try:
        with wconn.cursor() as w:
            w.execute("SELECT pg_try_advisory_lock(%s) AS got",
                      (TICK_LOCK_ID,))
            got = w.fetchone()["got"]
        wconn.commit()
        if not got:
            return {"skipped": "another worker is filing"}
        try:
            with rconn.cursor() as r, wconn.cursor() as w:
                out = run(r, w, now)
            wconn.commit()
        except Exception:
            wconn.rollback()
            raise
        else:
            # After the pass is committed: a slow look never holds a filing.
            try:
                with rconn.cursor() as r, wconn.cursor() as w:
                    look_review_backlog(r, w, now)
                wconn.commit()
            except Exception as e:  # noqa: BLE001 - its own row goes stale
                wconn.rollback()
                print(f"⚠️ [ops_intake] review backlog look failed: "
                      f"{type(e).__name__}: {e}", flush=True)
            return out
        finally:
            with wconn.cursor() as w:
                w.execute("SELECT pg_advisory_unlock(%s)", (TICK_LOCK_ID,))
            wconn.commit()
    finally:
        if own:
            for c in (rconn, wconn):
                try:
                    c.close()
                except Exception:
                    pass


_scheduler = None


def start_scheduler(app):
    """Every minute in each gunicorn worker; the advisory lock picks one.
    OPS_INTAKE_ENABLED=0 turns it off."""
    global _scheduler
    import os
    import threading
    url = str(app.config.get("DATABASE_URL") or "")
    if os.getenv("OPS_INTAKE_ENABLED", "1") not in ("1", "true", "True") \
            or not url or "stub" in url or os.getenv("SKIP_DB_INIT") == "1":
        return
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:                                  # pragma: no cover
        app.logger.warning("apscheduler missing: ops intake not started")
        return
    lock = getattr(start_scheduler, "_lock", None) or threading.Lock()
    start_scheduler._lock = lock
    with lock:
        if _scheduler is not None:
            return

        def job():
            try:
                with app.app_context():
                    result = run_tick()
                if result.get("filed"):
                    app.logger.info("ops intake: %s", result)
            except Exception as e:                      # never kill the thread
                app.logger.error("ops intake tick failed: %s", e)

        sched = BackgroundScheduler(daemon=True, timezone="UTC")
        sched.add_job(job, "interval", minutes=1, id="ops_intake",
                      replace_existing=True, max_instances=1, coalesce=True,
                      next_run_time=datetime.now(timezone.utc)
                      + timedelta(seconds=90))
        sched.start()
        _scheduler = sched
        app.logger.info("ops intake scheduler started")

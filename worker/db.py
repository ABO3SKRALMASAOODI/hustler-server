"""Postgres access for the worker.

The queue is the video_jobs table: claims use FOR UPDATE SKIP LOCKED so any
number of worker processes/threads can poll safely. A running job whose
heartbeat goes stale (worker died mid-job) becomes claimable again until its
attempts are exhausted.
"""

import json
import math
import os
import threading
import time
from decimal import Decimal

import psycopg2
import psycopg2.extensions
import psycopg2.sql
from psycopg2.extras import RealDictCursor, Json

import config
import harness_route
# Plain reads shared with the backend's MCP fast path (read_tools.py):
# one definition, re-exported here under the names every caller uses.
from read_tools import (  # noqa: E402,F401
    add_message, asset_by_key, assets_by_kinds, find_render_asset,
    listener_policy,
    get_index_by_sha,
    latest_asset, latest_edl, user_billing)
import error_text
import io_telemetry
import model_prices
import schemas
import queue_admission

# ------------------------------------------------------------------ #
#  NUL characters never reach Postgres (ticket #2740)                  #
# ------------------------------------------------------------------ #
# Postgres text and jsonb cannot hold U+0000. A model reply, a caption a
# model wrote or a tool's output can carry one, and psycopg2 then raised
# "A string literal cannot contain NUL (0x00) characters." on the write,
# which failed the whole agent turn (job 144248, 8 Dec: a finished Serbian
# subtitle request lost at its last write). The character carries nothing a
# customer can see, so every string the worker sends is written without it:
# plain str parameters (the adapter below) and Json values (the same strip
# applied to the object before it is serialised, keys included, since jsonb
# also refuses the escaped form "\u0000").

def _strip_nul(value):
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_strip_nul(v) for v in value) \
            if not hasattr(value, "_fields") else value
    return value


class _NulFreeText:
    """psycopg2 adapter for str: QuotedString without U+0000."""

    def __init__(self, value):
        if "\x00" in value:
            value = value.replace("\x00", "")
        if "\\u0000" in value:
            # JSON text made with json.dumps for a jsonb column: rewrite it
            # only when it parses and really holds a U+0000 somewhere
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            if parsed is not None:
                cleaned = _strip_nul(parsed)
                if cleaned != parsed:
                    value = json.dumps(cleaned)
        self._quoted = psycopg2.extensions.QuotedString(value)

    def prepare(self, conn):
        self._quoted.prepare(conn)

    def getquoted(self):
        return self._quoted.getquoted()


psycopg2.extensions.register_adapter(str, _NulFreeText)

_json_dumps_original = Json.dumps


def _json_dumps_nul_free(self, obj):
    return _json_dumps_original(self, _strip_nul(obj))


if not getattr(Json.dumps, "_nul_free", False):
    _json_dumps_nul_free._nul_free = True
    Json.dumps = _json_dumps_nul_free

# ------------------------------------------------------------------ #
#  Connections                                                         #
# ------------------------------------------------------------------ #


# A BLOCKING SOCKET WITH NO KEEPALIVE IS HOW THE HEARTBEAT DIED (round 101).
#
# psycopg2 talks to Postgres over a plain blocking socket. Given no
# keepalives, a connection whose peer has gone away — a managed-Postgres
# failover, an idle NAT mapping dropped by the network in between — does not
# raise: the next execute() sits in recv() waiting for an answer that will
# never come, forever, with no timeout of any kind.
#
# heartbeat_forever runs on ONE shared Db, in one thread, in a `while True`.
# So one wedged socket there does not degrade the heartbeat; it ENDS it, for
# the life of the process, silently. Every in-flight job then stops being
# heartbeated while the process is otherwise perfectly healthy — still
# claiming work, still rendering, still answering — and 120s later
# (STALE_AFTER_S) the reaper marks each long-running one "Worker died and
# retries are exhausted".
#
# That is the top live failure in the product. In the last-50-user audit it
# killed 8 real users' agent turns on Aug 8 alone, five of them inside eleven
# minutes (jobs 3389/3411/3423/3430/3431) — the cluster shape a stuck
# heartbeat makes, not the scattered shape a crash makes. The tool that ran
# last before each death was different every time (get_kept_transcript,
# list_assets, reset_edit, add_zoom, render_preview…) because the tool was
# never the problem, and the gap from that tool to the reaper was 128-378s in
# every single case: just past the stale window, which is exactly what "the
# beats stopped" looks like and nothing else does.
#
# So: bound every phase of the connection.
#   connect_timeout  — the connect phase cannot hang.
#   keepalives       — the kernel probes an idle socket and the connection
#                      FAILS (raising OperationalError, which Db.run already
#                      reconnects through) instead of blocking. Sized to
#                      detect inside ~60s: comfortably under STALE_AFTER_S, so
#                      a beat recovers before the reaper can act on its silence.
#   statement_timeout — server-side backstop. Every transaction is armed with
#                      SET LOCAL before its real query. This cannot be a
#                      libpq startup option: Render's transaction-mode
#                      PgBouncer rejects arbitrary startup parameters, which
#                      would otherwise take every worker lane offline.
_CONNECT_KW = {
    "connect_timeout": int(os.getenv("PGCONNECT_TIMEOUT_S", "10")),
    "keepalives": 1,
    "keepalives_idle": int(os.getenv("PGKEEPALIVE_IDLE_S", "30")),
    "keepalives_interval": int(os.getenv("PGKEEPALIVE_INTERVAL_S", "10")),
    "keepalives_count": int(os.getenv("PGKEEPALIVE_COUNT", "3")),
}
_STATEMENT_TIMEOUT_MS = int(os.getenv("PGSTATEMENT_TIMEOUT_S", "60")) * 1000


# THREE ROUND TRIPS PER TRANSACTION WERE FREE OF ANY WORK (31 Oct 2026).
#
# psycopg2 opens every transaction with its own "BEGIN" round trip, Db.run
# armed the statement timeout with another (set_config), and COMMIT is a
# third: a one-query Db.run cost four round trips. Measured from a box slot
# to the Render PgBouncer in Oregon: 36 ms per round trip (22 ms ping), so a
# single SELECT in Db.run took 145 ms, and an agent turn's ~300 Db.run calls
# spent 53-131 s in the database (jobs 126653-126692: 80 s of a 268 s
# "cut the boring parts", with 15 s of container CPU in the whole turn).
#
# A lean connection runs in autocommit mode and opens the transaction itself,
# in the SAME packet as the transaction's first statement:
#     BEGIN; SELECT set_config('statement_timeout', '60000', true); <query>
# One simple-query message, one round trip. The cursor returns the last
# statement's result, so callers see exactly what they saw before. Every
# statement after the first runs inside that explicit transaction, and
# commit()/rollback() send COMMIT/ROLLBACK only while one is open, so the
# transaction boundaries (and every lock and snapshot) are unchanged: a
# Db.run is still exactly one transaction. A Db.run that executed nothing
# (a cached read) now costs no round trip at all.
_TX_IDLE = psycopg2.extensions.TRANSACTION_STATUS_IDLE
_TX_UNKNOWN = psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN


def _open_sql():
    # No "%" in here: a parameterised query is interpolated as a whole.
    return ("BEGIN; SELECT set_config('statement_timeout', '%d', true); "
            % int(_STATEMENT_TIMEOUT_MS))


class _MeteredCursor(RealDictCursor):
    """RealDictCursor that counts statements for the per-job io telemetry.

    Every statement is one network round trip to Postgres, and an MCP call's
    fixed cost was inferred (never measured) to be dominated by them. Counting
    here costs one ContextVar read per statement and changes nothing else.
    On a lean connection the transaction's first statement also carries its
    BEGIN and statement timeout (see _LeanConnection).
    """

    def execute(self, query, vars=None):
        io_telemetry.add_db_statement()
        conn = self.connection
        if getattr(conn, "lean", False):
            query = conn.opening(query)
        return super().execute(query, vars)

    def executemany(self, query, vars_list):
        io_telemetry.add_db_statement()
        conn = self.connection
        if getattr(conn, "lean", False):
            conn.ensure_open()
        return super().executemany(query, vars_list)

    def callproc(self, procname, parameters=None):
        conn = self.connection
        if getattr(conn, "lean", False):
            conn.ensure_open()
        return super().callproc(procname, parameters)


class _LeanConnection(psycopg2.extensions.connection):
    """A connection that opens each transaction inside its first statement.

    Used with autocommit=True, which only stops psycopg2 from sending its own
    BEGIN round trip: the transaction is explicit, opened by opening() /
    ensure_open() and closed by commit() / rollback()."""

    lean = True

    def _idle(self):
        return self.info.transaction_status == _TX_IDLE

    def opening(self, query):
        """The query, prefixed with BEGIN and the statement timeout when no
        transaction is open (else unchanged)."""
        if not self._idle():
            return query
        if isinstance(query, psycopg2.sql.Composable):
            query = query.as_string(self)
        if isinstance(query, (bytes, bytearray)):
            return _open_sql().encode("ascii") + bytes(query)
        return _open_sql() + query

    def _command(self, sql_text):
        io_telemetry.add_db_roundtrip()
        cur = psycopg2.extensions.connection.cursor(
            self, cursor_factory=psycopg2.extensions.cursor)
        try:
            psycopg2.extensions.cursor.execute(cur, sql_text)
        finally:
            cur.close()

    def ensure_open(self):
        """Open the transaction now (one round trip) when a caller is about
        to use something that cannot carry the prefix."""
        if self._idle():
            self._command(_open_sql().rstrip("; "))

    def cursor(self, *args, **kwargs):
        cur = super().cursor(*args, **kwargs)
        if not isinstance(cur, _MeteredCursor):
            # another cursor class cannot prefix its first statement: open
            # the transaction first, so it still runs inside one
            self.ensure_open()
        return cur

    def commit(self):
        if not self._idle():
            self._command("COMMIT")

    def rollback(self):
        if self.closed:
            return super().rollback()
        if self.info.transaction_status not in (_TX_IDLE, _TX_UNKNOWN):
            self._command("ROLLBACK")


def connect():
    started = time.monotonic()
    conn = psycopg2.connect(config.DATABASE_URL, cursor_factory=_MeteredCursor,
                            connection_factory=_LeanConnection,
                            **_CONNECT_KW)
    # autocommit only stops psycopg2's separate BEGIN round trip: a lean
    # connection opens every transaction itself (see _LeanConnection)
    conn.autocommit = bool(getattr(conn, "lean", False))
    io_telemetry.add_db_connect(time.monotonic() - started)
    return conn


class Db:
    """One per worker thread. Reconnects on connection loss."""

    def __init__(self):
        self._conn = None

    @property
    def conn(self):
        if self._conn is None or self._conn.closed:
            self._conn = connect()
        return self._conn

    def reset(self):
        try:
            if self._conn and not self._conn.closed:
                self._conn.rollback()
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def run(self, fn, *args, **kwargs):
        """Run fn(conn, ...) with one reconnect retry on connection errors."""
        started = time.monotonic()
        try:
            return self._run(fn, *args, **kwargs)
        finally:
            io_telemetry.add_db_call(time.monotonic() - started,
                                     getattr(fn, "__name__", None))

    def _run(self, fn, *args, **kwargs):
        for attempt in (1, 2):
            try:
                # Transaction-local state is safe with PgBouncer transaction
                # pooling: it is discarded by COMMIT/ROLLBACK before the
                # physical server connection can be leased to another client.
                # set_config is parameterized because PostgreSQL's SET syntax
                # does not accept a bind parameter in every supported version.
                # A lean connection arms it inside the transaction's first
                # statement instead (_LeanConnection): no round trip here.
                if not getattr(self.conn, "lean", False):
                    with self.conn.cursor() as cur:
                        cur.execute(
                            "SELECT set_config('statement_timeout', %s, true)",
                            (str(_STATEMENT_TIMEOUT_MS),),
                        )
                out = fn(self.conn, *args, **kwargs)
                if not getattr(self.conn, "lean", False):
                    # psycopg2's own BEGIN and COMMIT round trips
                    io_telemetry.add_db_roundtrip(2)
                self.conn.commit()
                return out
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                self.reset()
                if attempt == 2:
                    raise
            except Exception:
                try:
                    self.conn.rollback()
                except Exception:
                    self.reset()
                raise


# ------------------------------------------------------------------ #
#  Job queue                                                           #
# ------------------------------------------------------------------ #

_CLAIMS_COL = {"ok": False, "checked_at": 0.0}
_CLAIMS_RECHECK_S = 60.0
_REMOTE_EXEC_TABLE = {"ok": False, "checked_at": 0.0}

# Cache only completed schema observations. Publishing checked_at before the
# query returned let another startup thread interpret an in-flight probe as
# a missing column/table and claim jobs without their durable ownership fence.
# A failed query is not evidence of a missing schema: propagate it so Db.run
# reconnects or the poll waits, instead of silently weakening the queue.


def claims_column_ready(conn):
    """True once 014_total_claims.sql has run. Cached once True.

    Same pattern (and same reason) as backend.billing.columns_ready: prod
    schema is applied by hand from the Render shell, so this code has to
    survive the window between the deploy and the psql. Until the column
    exists the queue behaves exactly as it did before — refundable `attempts`
    only, which is the pre-round-73 behaviour, not a broken one.
    """
    if _CLAIMS_COL["ok"]:
        return True
    if time.time() - _CLAIMS_COL["checked_at"] < _CLAIMS_RECHECK_S:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) AS n FROM information_schema.columns
                 WHERE table_name = 'video_jobs' AND column_name = 'total_claims'
            """)
            row = cur.fetchone()
        n = (row or {}).get("n") if isinstance(row, dict) else (row or [0])[0]
        _CLAIMS_COL["ok"] = bool(n)
        _CLAIMS_COL["checked_at"] = time.time()
    except Exception as e:                                  # pragma: no cover
        print(f"[db] total_claims probe failed: {e}", flush=True)
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return _CLAIMS_COL["ok"]


def remote_executions_table_ready(conn):
    """True once migration 025 has installed the provider handoff ledger."""
    if _REMOTE_EXEC_TABLE["ok"]:
        return True
    if time.time() - _REMOTE_EXEC_TABLE["checked_at"] < _CLAIMS_RECHECK_S:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('remote_executions') AS name")
            row = cur.fetchone()
        name = ((row or {}).get("name") if isinstance(row, dict)
                else ((row or [None])[0]))
        _REMOTE_EXEC_TABLE["ok"] = bool(name)
        _REMOTE_EXEC_TABLE["checked_at"] = time.time()
    except Exception as exc:                              # pragma: no cover
        print(f"[db] remote execution ledger probe failed: {exc}",
              flush=True)
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return _REMOTE_EXEC_TABLE["ok"]


def _serial_priority_sql(alias):
    """A serialized child inherits its parent editor's continuity priority.

    The parent still blocks it while running. Once the editor checkpoints,
    the older child runs before its continuation, and both precede new user
    follow-ups. Verify the parent scope rather than trusting a payload id.
    """
    assert alias in {"live", "video_jobs"}
    return f"""CASE WHEN {alias}.type = 'agent_turn'
              AND COALESCE({alias}.payload->>'logical_turn_continuation', 'false') = 'true'
          OR ({alias}.type = 'shorts_plan' AND EXISTS (
              SELECT 1 FROM video_jobs serial_parent
              WHERE serial_parent.id = CASE
                WHEN {alias}.payload->>'parent_agent_job_id' ~ '^[0-9]{{1,18}}$'
                THEN ({alias}.payload->>'parent_agent_job_id')::bigint END
                AND serial_parent.project_id = {alias}.project_id
                AND serial_parent.user_id = {alias}.user_id
                AND serial_parent.type = 'agent_turn'))
          THEN 0 ELSE 1 END"""


# An index job that analyses a staged clip before the customer presses Send
# (backend/analysis_ahead.py). It also carries ``proxy_only``, so every reader
# that means "this upload's analysis" already leaves it out.
AHEAD_SQL = "COALESCE({a}.payload->>'ahead', '') = 'true'"


def claim_job(conn, types, max_attempts):
    # Previews (always a user or agent actively waiting) jump the queue over
    # finals, and both jump over indexing — a turn's render_preview never
    # waits behind another project's index job.
    #
    # WITHIN a class, subscribers claim first (Aug 10): both of that day's
    # paying users sat 19-23 minutes in the agent queue behind free users'
    # half-hour turns (jobs 3707/4395 — the wait was the whole latency).
    # Free jobs still run whenever no paid work is queued; under sustained
    # paid load a free turn waits, and that trade is deliberate.
    #
    # TWO counters, deliberately. `attempts` is the refundable fairness budget
    # (release_jobs hands one back after a deploy); `total_claims` counts what
    # we have physically spent running this job and is NEVER given back. Job
    # 836 ran five 50-minute finals against a cap of three because only the
    # first counter existed. See config.MAX_CLAIMS_ABSOLUTE.
    #
    # Round 100 — ONE EDITOR PER PROJECT MOVES HERE. It used to live in the
    # backend as a 409 ("The editor is still working on your previous
    # request"), which turned a busy timeline into a user-facing error and,
    # combined with a starved lane, locked a real user out of chat for 14
    # minutes on Aug 8. Enforced at claim time instead: an agent-lane job
    # whose project already has a LIVE agent-lane job (running with a fresh
    # heartbeat) is simply skipped and picked up when the running one ends.
    # The backend can now accept and stack messages instead of refusing them.
    # Agent work serializes per project. Index work instead gets a dynamic
    # fair share: when another project is waiting, only the first N live/
    # older index jobs of this project are eligible. When nobody else waits,
    # the condition opens and a batch upload may use every lane. This prevents
    # one five-file upload from occupying all index threads for minutes while
    # a different user's tiny clip sits behind it.
    has_claims = claims_column_ready(conn)
    has_remote_ledger = has_claims and remote_executions_table_ready(conn)
    claims_set = ", total_claims = COALESCE(total_claims, 0) + 1" if has_claims else ""
    # Claims a box job spent only WAITING for room (db.defer_box_wait, an
    # unlaunched deploy release) never count against the physical ceiling.
    claims_where = ("AND COALESCE(total_claims, 0) < %s + " + BOX_WAIT_CLAIMS_SQL
                    if has_claims else "")
    remote_where = "" if not has_remote_ledger else """
                  AND NOT EXISTS (
                    SELECT 1 FROM remote_executions remote_live
                    WHERE remote_live.job_id = video_jobs.id
                      AND remote_live.total_claims = video_jobs.total_claims
                      AND remote_live.state IN ('submitted', 'running')
                      AND remote_live.deadline_at > NOW())"""
    serialize = any(t in ("agent_turn", "shorts_plan", "mcp_tool")
                    for t in types)
    serial_where = ""
    index_fair_where = ""
    params = [list(types), max_attempts]
    if has_claims:
        params.append(config.MAX_CLAIMS_ABSOLUTE)
    params.extend([config.CLOUDFLARE_BUSY_RETRY_DELAY_S,
                   config.PREREQUISITE_RETRY_DELAY_S,
                   config.MAX_ATTEMPTS_MEDIA,
                   config.STALE_AFTER_S])
    if serialize:
        # A sibling blocks this row when it is RUNNING with a fresh heartbeat
        # (the live editor), or QUEUED ahead of it in continuity priority.
        # A durable continuation is physically newer than follow-ups typed
        # while its root was running, but it is still the SAME logical turn:
        # it keeps the project lane until it replies and retires any steering
        # messages it adopted.  Within the same priority, lower id remains the
        # READ COMMITTED/SKIP LOCKED race-closer. A stale-running or spent
        # sibling blocks nothing: those are the reaper's to bury, and a dead
        # row must never wedge its project's queue behind it.
        serial_where = f"""
                  AND (
                    (video_jobs.type = 'mcp_tool'
                     AND video_jobs.payload->>'mutation' = 'false')
                    OR NOT EXISTS (
                      SELECT 1 FROM video_jobs live
                      WHERE live.project_id = video_jobs.project_id
                        AND live.id <> video_jobs.id
                        AND live.type IN ('agent_turn', 'shorts_plan',
                                          'mcp_tool')
                        AND (live.type <> 'mcp_tool'
                             OR COALESCE(live.payload->>'mutation', 'true')
                                <> 'false')
                        AND ((live.state = 'running'
                              AND live.heartbeat_at >= NOW()
                                  - make_interval(secs => %s))
                             OR (live.state = 'queued'
                                 AND live.attempts < %s
                                 AND (
                                   {_serial_priority_sql("live")}
                                   <
                                   {_serial_priority_sql("video_jobs")}
                                   OR (
                                     {_serial_priority_sql("live")}
                                     =
                                     {_serial_priority_sql("video_jobs")}
                                     AND live.id < video_jobs.id))))))"""
        params.extend([config.STALE_AFTER_S, max_attempts])
    if tuple(types) == ("index",):
        # The lower-id queued rows make the rank stable even while another
        # claim transaction has locked the first row but not committed its
        # RUNNING update yet. That is the same READ COMMITTED race closure as
        # agent serialization above. The outer NOT EXISTS preserves full
        # throughput for a solo project; the rank applies only during real
        # cross-project contention.
        index_fair_where = """
                  AND (
                    NOT EXISTS (
                      SELECT 1 FROM video_jobs waiting
                      WHERE waiting.project_id <> video_jobs.project_id
                        AND waiting.type = 'index'
                        AND COALESCE(waiting.payload->>'ahead', '') <> 'true'
                        AND waiting.state = 'queued'
                        AND waiting.attempts < %s)
                    OR (
                      SELECT COUNT(*) FROM video_jobs ahead
                      WHERE ahead.project_id = video_jobs.project_id
                        AND ahead.id <> video_jobs.id
                        AND ahead.type = 'index'
                        AND COALESCE(ahead.payload->>'ahead', '') <> 'true'
                        AND ((ahead.state = 'running'
                              AND ahead.heartbeat_at >= NOW()
                                  - make_interval(secs => %s))
                             OR (ahead.state = 'queued'
                                 AND ahead.id < video_jobs.id
                                 AND ahead.attempts < %s)))
                       < %s)"""
        params.extend([max_attempts, config.STALE_AFTER_S, max_attempts,
                       config.INDEX_FAIR_SHARE_PER_PROJECT])
    ahead_where = ""
    if "index" in types:
        # Clips analysed ahead of the customer's Send (ticket #3203;
        # backend/analysis_ahead.py): a few at a time, one more while nobody
        # has work of their own (#555), behind everybody's own analyses
        # (ORDER BY below). An analysis somebody waits for does not
        # repeat the decode its ahead twin is in the middle of: it starts
        # when the twin ends and finds the result.
        ahead_where = f"""
                  AND (NOT ({AHEAD_SQL.format(a="video_jobs")}) OR (
                    SELECT COUNT(*) FROM video_jobs ahead_live
                    WHERE ahead_live.type = 'index'
                      AND ahead_live.id <> video_jobs.id
                      AND ahead_live.state = 'running'
                      AND ahead_live.heartbeat_at >= NOW()
                          - make_interval(secs => %s)
                      AND {AHEAD_SQL.format(a="ahead_live")})
                    < CASE WHEN EXISTS (
                        SELECT 1 FROM video_jobs own
                        WHERE NOT ({AHEAD_SQL.format(a="own")})
                          AND (own.state = 'queued'
                               OR (own.state = 'running'
                                   AND own.heartbeat_at >= NOW()
                                       - make_interval(secs => %s))))
                      THEN %s ELSE %s END)
                  AND ({AHEAD_SQL.format(a="video_jobs")} OR NOT EXISTS (
                    SELECT 1 FROM video_jobs twin
                    JOIN assets twin_asset
                      ON twin_asset.project_id = twin.project_id
                     AND twin_asset.id::text = twin.payload->>'asset_id'
                     AND twin_asset.kind = 'video_clip'
                    WHERE twin.type = 'index'
                      AND video_jobs.type = 'index'
                      AND twin.project_id = video_jobs.project_id
                      AND twin.state = 'running'
                      AND twin.heartbeat_at >= NOW()
                          - make_interval(secs => %s)
                      AND {AHEAD_SQL.format(a="twin")}
                      AND twin.payload->>'asset_id'
                          = video_jobs.payload->>'asset_id'))"""
        params.extend([config.STALE_AFTER_S, config.STALE_AFTER_S,
                       config.INDEX_AHEAD_MAX_LIVE,
                       config.INDEX_AHEAD_MAX_LIVE_IDLE,
                       config.STALE_AFTER_S])
    render_group_where = """
                  AND (video_jobs.payload->>'render_group' IS NULL OR NOT EXISTS (
                    SELECT 1 FROM video_jobs ahead
                    WHERE ahead.user_id = video_jobs.user_id
                      AND ahead.type = video_jobs.type
                      AND ahead.payload->>'render_group' = video_jobs.payload->>'render_group'
                      AND ahead.id <> video_jobs.id
                      AND ((ahead.state = 'running' AND ahead.heartbeat_at >= NOW()
                            - make_interval(secs => %s))
                           OR (ahead.state = 'queued' AND ahead.id < video_jobs.id
                               AND ahead.attempts < %s))))"""
    params.extend([config.STALE_AFTER_S, max_attempts])
    admission_where, admission_params = queue_admission.claim_filter(
        types, has_remote_ledger)
    params.extend(admission_params)
    with conn.cursor() as cur:
        if admission_where and not queue_admission.lock_claim(cur):
            return None
        cur.execute(f"""
            UPDATE video_jobs
            SET state = 'running', attempts = attempts + 1{claims_set},
                heartbeat_at = NOW(), updated_at = NOW(), error = NULL
            WHERE id = (
                SELECT video_jobs.id FROM video_jobs
                LEFT JOIN users u ON u.id = video_jobs.user_id
                WHERE type = ANY(%s)
                  AND attempts < %s
                  {claims_where}
                  AND (COALESCE(
                         video_jobs.payload->>'cloudflare_busy_deferred',
                         'false') <> 'true'
                       OR video_jobs.updated_at <= NOW()
                          - make_interval(secs => %s))
                  /* a render deferred for a still-analyzing source waits
                     until no analysis job is live for its project */
                  AND (COALESCE(
                         video_jobs.payload->>'prerequisite_wait',
                         'false') <> 'true'
                       OR (video_jobs.updated_at <= NOW()
                             - make_interval(secs => %s)
                           AND NOT EXISTS (
                             SELECT 1 FROM video_jobs prereq
                             WHERE prereq.project_id = video_jobs.project_id
                               AND prereq.type = 'index'
                               AND COALESCE(prereq.payload->>'ahead', '')
                                   <> 'true'
                               AND (prereq.state = 'running'
                                    OR (prereq.state = 'queued'
                                        AND prereq.attempts < %s)))))
                  AND (
                    video_jobs.type <> 'agent_turn'
                    OR NOT EXISTS (
                      SELECT 1 FROM assets original_wait
                      WHERE original_wait.project_id = video_jobs.project_id
                        AND original_wait.kind = 'original')
                    OR EXISTS (
                      SELECT 1 FROM assets original_ready
                      JOIN indexes ready_index
                        ON ready_index.video_sha256 = original_ready.sha256
                      WHERE original_ready.project_id = video_jobs.project_id
                        AND original_ready.kind = 'original'))
                  AND (state = 'queued'
                       OR (state = 'running'
                           AND heartbeat_at < NOW() - make_interval(secs => %s)))
                  {remote_where}
                  {serial_where}
                  {index_fair_where}
                  {ahead_where}
                  {render_group_where}
                  {admission_where}
                ORDER BY CASE type WHEN 'preview' THEN 0
                                   WHEN 'final' THEN 1 ELSE 2 END,
                         CASE WHEN {AHEAD_SQL.format(a="video_jobs")} THEN 1 ELSE 0 END,
                         COALESCE(u.is_subscribed, 0) DESC,
                         /* continuity priority: finish the logical request
                            before starting its queued follow-up */
                         CASE WHEN video_jobs.type = 'agent_turn'
                                   AND COALESCE(
                                     video_jobs.payload->>'logical_turn_continuation',
                                     'false') = 'true'
                              THEN 0 ELSE 1 END,
                         /* one Send queues all its clips in one instant: the
                            main video first, then those already analysed in
                            the tray (a second each: five ready clips sat
                            160-344 s behind others' decodes on 16 Dec), then
                            the lightest, so most of a batch is ready in
                            minutes and its 4K takes do not hold back the
                            small ones (ticket #3203) */
                         CASE WHEN video_jobs.type = 'index'
                              THEN video_jobs.created_at END NULLS FIRST,
                         CASE WHEN video_jobs.type = 'index' THEN (
                              SELECT CASE WHEN batch.meta->>'ahead_sha' = batch.sha256
                                          THEN 0 ELSE COALESCE(batch.bytes, 0) END
                              FROM assets batch
                              WHERE batch.project_id = video_jobs.project_id
                                AND batch.kind = 'video_clip'
                                AND batch.id::text
                                    = video_jobs.payload->>'asset_id')
                              END NULLS FIRST,
                         video_jobs.id
                FOR UPDATE OF video_jobs SKIP LOCKED
                LIMIT 1
            )
            RETURNING *
        """, tuple(params))
        return cur.fetchone()


def _finish_failed_audio_repairs(cur, ids):
    if ids:
        cur.execute("""UPDATE assets a SET meta = a.meta ||
                       jsonb_build_object('proxy_audio_repair','indexed','audio_repair_error',true)
                       FROM video_jobs j WHERE j.id=ANY(%s) AND j.type='index'
                       AND j.payload->>'repair_proxy_audio'='true'
                       AND a.project_id=j.project_id AND a.id::text=j.payload->>'asset_id'
                       AND a.meta->>'proxy_audio_repair'='queued'""", (ids,))


def fail_ceilinged_jobs(conn):
    """Jobs that burned through MAX_CLAIMS_ABSOLUTE become failed, loudly.

    Without this they would be invisible rather than bounded: claim_job simply
    stops selecting them, so the row sits `queued` forever and the studio spins
    on a job no worker will ever pick up again. A ceiling that strands the user
    is not better than no ceiling — it just moves the damage off the invoice
    and onto the person waiting.
    """
    if not claims_column_ready(conn):
        return []
    remote_where = "" if not remote_executions_table_ready(conn) else """
              AND NOT EXISTS (
                SELECT 1 FROM remote_executions remote_live
                WHERE remote_live.job_id = video_jobs.id
                  AND remote_live.total_claims = video_jobs.total_claims
                  AND remote_live.state IN ('submitted', 'running')
                  AND remote_live.deadline_at > NOW())"""
    with conn.cursor() as cur:
        cur.execute(f"""
            UPDATE video_jobs
            SET state = 'failed', updated_at = NOW(),
                error = COALESCE(error, 'This job was restarted too many times '
                                        'and has been stopped. Please try again.')
            WHERE COALESCE(total_claims, 0) >= %s + {BOX_WAIT_CLAIMS_SQL}
              AND (state = 'queued'
                   OR (state = 'running'
                       AND heartbeat_at < NOW() - make_interval(secs => %s)))
              {remote_where}
            RETURNING id, type, project_id, user_id, error, payload
        """, (config.MAX_CLAIMS_ABSOLUTE, config.STALE_AFTER_S))
        rows = cur.fetchall()
        _finish_failed_audio_repairs(cur, [r["id"] for r in rows if (r.get("payload") or {}).get("repair_proxy_audio")])
        return rows


def recover_unstarted_box_waits(conn):
    """Recover only a stale claim with durable, typed no-execution proof.

    Never infer safety from error wording or a missing start timestamp alone.
    The Box refusal and queue claim identities must still match; normal
    deferral limits and the final queue-state compare-and-set remain in force.
    """
    if not remote_executions_table_ready(conn):
        return []
    with conn.cursor() as cur:
        cur.execute("""SELECT j.id, j.total_claims, r.error
                       FROM video_jobs j JOIN remote_executions r
                         ON r.job_id = j.id AND r.total_claims = j.total_claims
                       WHERE j.state = 'running'
                         AND j.heartbeat_at < NOW() - make_interval(secs => %s)
                         AND r.provider = 'box' AND r.state = 'cancelled'
                         AND r.started_at IS NULL
                         AND r.meta @> '{"unstarted_box_wait":true}'::jsonb
                         AND r.meta->>'unstarted_box_wait_call_id' = r.call_id
                       FOR UPDATE OF j, r SKIP LOCKED""",
                    (config.STALE_AFTER_S,))
        refused = cur.fetchall()
    return [row["id"] for row in refused
            if defer_box_wait(conn, row["id"], row["total_claims"],
                              row["error"] or "Box admission deferred before execution")]


def fail_exhausted_jobs(conn):
    """Reaper: stale running jobs with no attempts left become failed.
    Returns the failed rows so the caller can surface each in chat."""
    # A dispatcher can stop after recording a no-execution refusal but before
    # its normal BoxWaiting handler refunds the claim. Recover that durable
    # proof before treating the stale heartbeat as a consumed editing attempt.
    recover_unstarted_box_waits(conn)
    remote_where = "" if not remote_executions_table_ready(conn) else """
              AND NOT EXISTS (
                SELECT 1 FROM remote_executions remote_live
                WHERE remote_live.job_id = video_jobs.id
                  AND remote_live.total_claims = video_jobs.total_claims
                  AND remote_live.state IN ('submitted', 'running')
                  AND remote_live.deadline_at > NOW())"""
    with conn.cursor() as cur:
        cur.execute(f"""
            UPDATE video_jobs
            SET state = 'failed', updated_at = NOW(),
                error = COALESCE(error, 'Worker died and retries are exhausted')
            WHERE state = 'running'
              AND heartbeat_at < NOW() - make_interval(secs => %s)
              AND attempts >= CASE WHEN type IN ('agent_turn', 'mcp_tool')
                                   THEN %s ELSE %s END
              {remote_where}
            RETURNING id, type, project_id, user_id, error, payload
        """, (config.STALE_AFTER_S, config.MAX_ATTEMPTS_AGENT,
              config.MAX_ATTEMPTS_MEDIA))
        rows = cur.fetchall()
        _finish_failed_audio_repairs(cur, [r["id"] for r in rows if (r.get("payload") or {}).get("repair_proxy_audio")])
        return rows


def release_jobs(conn, ids):
    """Hand in-flight jobs back to the queue WITHOUT charging them an attempt.

    Render SIGTERMs the container before replacing it on every deploy, and an
    index of a long video is ~16 minutes of work — so a deploy lands on one
    routinely. claim_job counts EVERY claim as an attempt, including the
    re-claim after a death the job did nothing to cause, so deploys ate a real
    customer's 3 attempts and her 24-min video died as "Worker died and retries
    are exhausted". Her third and final death was literally the redeploy from
    setting an env var. A planned shutdown is our fault, not the job's.

    agent_turn is deliberately excluded: it is MAX_ATTEMPTS_AGENT=1 on purpose
    because a turn has side effects (it writes EDL versions), so replaying one
    could re-apply work. Those still die honestly via the reaper's "I lost my
    connection — please send it again".

    This refund is still right, and it is deliberately NOT what bounds cost:
    total_claims (claim_job) counts the runs we actually paid for and is never
    handed back. Before it existed this line was the whole reason final job=836
    could run five 50-minute encodes against MAX_ATTEMPTS_MEDIA=3 — 50 deploys
    in a week, and every one of them bought that job another life.
    """
    if not ids:
        return 0
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET state = 'queued', progress = 0,
                           attempts = GREATEST(0, attempts - 1),
                           updated_at = NOW()
                       WHERE id = ANY(%s) AND state = 'running'
                         AND type <> 'agent_turn'
                       RETURNING id""", (list(ids),))
        return len(cur.fetchall())


def release_unlaunched_jobs(conn, claims):
    """Hand back claims that provably submitted nothing, Studio turns too.

    ``claims`` maps job id -> the exact queue claim this dispatcher holds.
    release_jobs keeps agent turns out because a turn that RAN may have
    written EDL versions; these never reached a provider (see
    REMOTE_DISPATCH_CLAIMS), so giving them back cannot replay anything. The
    attempt is refunded (a deploy is not the job's failure); total_claims is
    not, so MAX_CLAIMS_ABSOLUTE still bounds a job crossing many deploys.
    The claim fence makes a release that lost a race with a newer claim (or a
    terminal write) a no-op. Returns the ids actually released.
    """
    released = []
    if not claims:
        return released
    with conn.cursor() as cur:
        for job_id, claim in claims.items():
            if claim is None:
                continue
            # A box job that was only waiting for room spent nothing: its
            # claim extends the ceiling (BOX_WAIT_CLAIMS_SQL) as well.
            cur.execute("""UPDATE video_jobs
                           SET state = 'queued', progress = 0,
                               attempts = GREATEST(0, attempts - 1),
                               payload = CASE
                                 WHEN payload->>'execution_provider' = 'box'
                                 THEN jsonb_set(COALESCE(payload, '{}'::jsonb),
                                   '{box_wait_claims}', to_jsonb(CASE
                                     WHEN payload->>'box_wait_claims' ~ '^[0-9]+$'
                                     THEN (payload->>'box_wait_claims')::int + 1
                                     ELSE 1 END), true)
                                 ELSE payload END,
                               updated_at = NOW()
                           WHERE id = %s AND state = 'running'
                             AND total_claims = %s
                           RETURNING id""", (job_id, claim))
            if cur.fetchone():
                released.append(job_id)
    return released


def active_job_ids():
    with _ACTIVE_LOCK:
        return list(ACTIVE_JOBS)


def set_progress(conn, job_id, progress, attempts=None, total_claims=None):
    """The `state = 'running'` clause is what makes a cancellation STICK.

    This writes heartbeat_at, so without it a job cancelled out from under a
    still-live process keeps getting heartbeated by its own zombie: the row
    reads `failed` with a 0-second-old heartbeat forever, the reaper's
    staleness rule is lied to, and there is no way to tell from the DB whether
    the process actually died. That is not theoretical — a hung render kept
    stamping progress=89 onto a job that had been failed for twenty minutes,
    and it made "is it dead yet?" unanswerable. heartbeat_forever already has
    this clause; this is the same rule, applied to the other writer.

    RETURNS whether the row is still ours (round 73). That answer was already
    being computed by the WHERE clause above and thrown away, which is why the
    executor had no way to learn it had been abandoned: when the dispatcher's
    REMOTE_EXECUTOR_TIMEOUTS fired it requeued and retried, while the original
    Cloud Run instance rendered the dead job to completion beside the retry —
    two instances, 16 vCPU, one job. Nothing polls; this is the write the
    renderer already makes every 3 seconds.

    `total_claims` is the real execution lease. Unlike `attempts`, it is never
    refunded during a graceful dispatcher deploy, so a replacement claim can
    never receive the same value as the executor it superseded. `attempts` is
    retained as a compatibility fallback for pre-lease callers.
    """
    with conn.cursor() as cur:
        if total_claims is not None:
            cur.execute("""UPDATE video_jobs
                           SET progress = %s, heartbeat_at = NOW(),
                               updated_at = NOW()
                           WHERE id = %s AND state = 'running'
                             AND total_claims = %s""",
                        (min(100, max(0, int(progress))), job_id,
                         total_claims))
        elif attempts is None:
            cur.execute("""UPDATE video_jobs
                           SET progress = %s, heartbeat_at = NOW(),
                               updated_at = NOW()
                           WHERE id = %s AND state = 'running'""",
                        (min(100, max(0, int(progress))), job_id))
        else:
            cur.execute("""UPDATE video_jobs
                           SET progress = %s, heartbeat_at = NOW(),
                               updated_at = NOW()
                           WHERE id = %s AND state = 'running'
                             AND attempts = %s""",
                        (min(100, max(0, int(progress))), job_id, attempts))
        return cur.rowcount > 0


def lease_is_current(conn, job_id, total_claims):
    """Cheap preflight before an executor downloads or encodes anything."""
    if job_id is None or total_claims is None:
        return True
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE id = %s AND state = 'running'
                         AND total_claims = %s""",
                    (job_id, total_claims))
        return cur.fetchone() is not None


def record_agent_turn_baseline(conn, job_id, total_claims, version, digest):
    """Persist the original user-turn EDL identity for a death resume.

    A reaper successor copies the payload but starts from any EDL writes the
    dead worker already landed. Keeping this small SHA-256 identity lets the
    successor report whether the original request changed the timeline without
    storing a potentially huge EDL in the queue row.
    """
    with conn.cursor() as cur:
        lease = " AND total_claims = %s" if total_claims is not None else ""
        params = [str(digest), int(version), job_id]
        if total_claims is not None:
            params.append(total_claims)
        cur.execute(f"""UPDATE video_jobs
                        SET payload = COALESCE(payload, '{{}}'::jsonb)
                            || jsonb_build_object(
                                'root_agent_job_id', %s,
                                'turn_baseline_digest', %s,
                                'turn_baseline_version', %s),
                            updated_at = NOW()
                        WHERE id = %s AND state = 'running'{lease}
                          AND NOT (COALESCE(payload, '{{}}'::jsonb)
                                   ? 'turn_baseline_digest')""",
                    tuple([job_id] + params))
        return cur.rowcount > 0


def enqueue_agent_continuation(conn, project_id, user_id, root_job_id,
                               sequence, payload, parent_job_id=None, parent_claim=None):
    """Idempotently enqueue one physical slice of a logical agent request."""
    root_job_id = int(root_job_id)
    sequence = max(1, int(sequence))
    body = dict(payload or {})
    # These counters describe admission of the previous physical job, not
    # progress of the logical edit. Inheriting five busy refusals made a new
    # continuation fail on its first capacity collision (production 36295).
    body.pop("cloudflare_busy_deferred", None)
    body.pop("cloudflare_busy_deferrals", None)
    body.update(root_agent_job_id=root_job_id,
                continuation_sequence=sequence,
                logical_turn_continuation=True)
    with conn.cursor() as cur:
        if parent_job_id is not None:
            # Hold the parent lease through insertion. Operator stops/reaper
            # replacements cannot race a stale executor into another child.
            cur.execute("""SELECT id FROM video_jobs WHERE id = %s
                           AND state = 'running' AND total_claims = %s
                           FOR UPDATE""", (parent_job_id, parent_claim))
            if cur.fetchone() is None:
                raise JobLeaseLost("Parent execution lease ended before continuation")
        # A function retry after enqueue but before its response must discover
        # the same child instead of creating two physical continuations.
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)",
                    (root_job_id, sequence))
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND payload->>'root_agent_job_id' = %s
                         AND payload->>'continuation_sequence' = %s
                       ORDER BY id LIMIT 1""",
                    (project_id, str(root_job_id), str(sequence)))
        existing = cur.fetchone()
        if existing:
            return existing["id"]
        cur.execute("""INSERT INTO video_jobs
                            (project_id, user_id, type, payload)
                       VALUES (%s, %s, 'agent_turn', %s)
                       RETURNING id""",
                    (project_id, user_id, Json(body)))
        return cur.fetchone()["id"]


def finish_job(conn, job_id, state, error=None, result=None,
               total_claims=None):
    """Finish only the execution lease that produced this result.

    A timed-out or deploy-orphaned request can return after its replacement.
    Without the lease predicate that stale response can overwrite the new
    run's state/result even if progress cancellation worked correctly.
    """
    with conn.cursor() as cur:
        lease_where = " AND total_claims = %s" if total_claims is not None else ""
        terminal_error = ((error or None)
                          and error_text.excerpt(error, 2000))
        params = [state, terminal_error,
                  Json(_json_safe(result)) if result is not None else None,
                  state, job_id]
        if total_claims is not None:
            params.append(total_claims)
        cur.execute(f"""UPDATE video_jobs
                        SET state = %s, error = %s, result = %s,
                            progress = CASE WHEN %s = 'done' THEN 100 ELSE progress END,
                            updated_at = NOW()
                        WHERE id = %s AND state = 'running'{lease_where}""",
                    tuple(params))
        committed = cur.rowcount > 0
        if committed and state == "failed":
            _finish_failed_audio_repairs(cur, [job_id])
        if (committed and state == "done" and isinstance(result, dict)
                and result.get("status") == "first_cut" and result.get("outcome") == "fulfilled"
                and (result.get("first_cut") or {}).get("planned_with_audio") is False):
            cur.execute("""SELECT a.id, j.project_id, j.user_id, a.meta->>'proxy_audio_repair' AS repair
                           FROM video_jobs j JOIN assets a ON a.project_id=j.project_id
                           WHERE j.id=%s AND a.kind='original' AND a.meta ? 'proxy_audio_repair'
                           ORDER BY a.id DESC LIMIT 1 FOR UPDATE OF a""", (job_id,))
            asset = cur.fetchone()
            if asset and asset["repair"] == "indexed":
                row = latest_edl(conn, asset["project_id"])
                if row and row["version"] == result.get("edl_version"):
                    _enqueue_audio_replan(conn, asset["project_id"], asset["user_id"], asset["id"], row)
    if (committed and total_claims is not None
            and state in {"done", "failed"}
            and remote_executions_table_ready(conn)):
        # The executor can commit the queue result while its attached
        # dispatcher is restarting or temporarily unable to reach Postgres.
        # Close the provider ledger in the same transaction as the canonical
        # job result so an already-finished call never looks indefinite.
        with conn.cursor() as cur:
            cur.execute("""UPDATE remote_executions
                           SET state = %s, completed_at = NOW(),
                               last_observed_at = NOW(), error = %s
                           WHERE job_id = %s AND total_claims = %s
                             AND state IN ('submitted', 'running')""",
                        (state, terminal_error, job_id, total_claims))
    return committed


def reconcile_terminal_remote_executions(conn, limit=100):
    """Close provider ledgers whose canonical queue job is already terminal.

    ``finish_job`` closes both records atomically for every new terminal
    transition.  Rows created before that invariant, and uncommon direct
    terminal transitions such as preview supersession, can still survive a
    database outage with the queue row terminal and the provider row active.
    Those rows protect no live work: the immutable execution lease already
    belongs to a done/failed job. An exact lease inherits the queue outcome;
    an older lease is recorded as cancelled because a newer execution won.
    Never requeue, charge, invoke a provider, or touch project state here.
    """
    if not remote_executions_table_ready(conn):
        return []
    limit = max(1, min(500, int(limit or 100)))
    with conn.cursor() as cur:
        cur.execute("""WITH terminal AS (
                         SELECT r.job_id, r.total_claims,
                                CASE
                                  WHEN j.total_claims = r.total_claims
                                  THEN j.state
                                  ELSE 'cancelled'
                                END AS ledger_state,
                                CASE
                                  WHEN j.total_claims = r.total_claims
                                   AND j.state = 'failed'
                                  THEN LEFT(j.error, 2000)
                                  WHEN j.total_claims <> r.total_claims
                                  THEN 'superseded by a newer execution lease'
                                  ELSE NULL
                                END AS ledger_error
                           FROM remote_executions r
                           JOIN video_jobs j ON j.id = r.job_id
                          WHERE r.state IN ('submitted', 'running')
                            AND j.state IN ('done', 'failed')
                          ORDER BY r.job_id
                          LIMIT %s
                          FOR UPDATE OF r SKIP LOCKED
                       )
                       UPDATE remote_executions r
                          SET state = terminal.ledger_state,
                              completed_at = NOW(),
                              last_observed_at = NOW(),
                              error = terminal.ledger_error
                         FROM terminal
                        WHERE r.job_id = terminal.job_id
                          AND r.total_claims = terminal.total_claims
                          AND r.state IN ('submitted', 'running')
                       RETURNING r.job_id, r.state""", (limit,))
        return cur.fetchall()


def completed_job_lease_matches(conn, job_id, total_claims):
    """Recognize a successful replay after a lost COMMIT acknowledgement.

    ``Db.run`` retries once when psycopg2 reports an OperationalError, which
    can happen after PostgreSQL committed but before the client received the
    acknowledgement.  On that retry ``finish_job`` correctly updates zero
    rows because the job is already done.  The same immutable lease generation
    proves this is our committed result rather than a stale executor.
    """
    if total_claims is None:
        return False
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM video_jobs
                        WHERE id = %s AND state = 'done'
                          AND total_claims = %s""",
                    (job_id, total_claims))
        return cur.fetchone() is not None


def _json_safe(value):
    """Return strict-JSON data without mutating the runner's result.

    PostgreSQL rejects NaN and +/-Infinity. Media analyzers can legitimately
    emit those for silence or missing measurements, and a terminal metadata
    quirk must never turn a completed encode into another executor attempt.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        # Preserve exact counters while making fractional database numerics
        # consumable by Python's strict JSON encoder.
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def requeue_job(conn, job_id, error, total_claims=None):
    """Only a job we STILL HOLD goes back on the queue.

    Same rule as release_jobs and set_progress, and the last writer that was
    missing it. Round 73 made it reachable: an abandoned executor now raises
    instead of rendering a dead job to completion, and without this clause that
    error would walk into the reaper's terminal row and set it `queued` again —
    resurrecting a job the user has already been told died, and buying it
    another 8-vCPU run in the process. Returns whether it actually requeued so
    the caller's log cannot claim a requeue that did not happen.
    """
    with conn.cursor() as cur:
        lease_where = " AND total_claims = %s" if total_claims is not None else ""
        params = [error_text.excerpt(error, 2000), job_id]
        if total_claims is not None:
            params.append(total_claims)
        cur.execute(f"""UPDATE video_jobs
                        SET state = 'queued', error = %s, updated_at = NOW()
                        WHERE id = %s AND state = 'running'{lease_where}""",
                    tuple(params))
        return cur.rowcount > 0


# The claims a render-box job spent only waiting for room (never running):
# added to MAX_CLAIMS_ABSOLUTE wherever the ceiling is applied.
BOX_WAIT_CLAIMS_SQL = """(CASE WHEN video_jobs.payload->>'box_wait_claims'
                                   ~ '^[0-9]+$'
                              THEN (video_jobs.payload->>'box_wait_claims')::int
                              ELSE 0 END)"""


def defer_box_wait(conn, job_id, total_claims, error):
    """Return a render-box job that ran nothing to the queue, unspent.

    The owner's rule for the box: a job is never failed because capacity was
    busy, the box was updating or briefly unreachable. Like the Cloudflare
    deferral the attempt is refunded and ``total_claims`` is not (a new claim
    is a new call identity), but this claim is also recorded in
    ``box_wait_claims``, which claim_job and fail_ceilinged_jobs add to
    MAX_CLAIMS_ABSOLUTE: waiting never exhausts the physical-run ceiling.
    BOX_MAX_WAIT_DEFERRALS only stops a pathological endless loop (each
    deferral follows an in-claim wait of up to BOX_INCLAIM_WAIT_S).
    """
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET state = 'queued',
                           attempts = GREATEST(0, attempts - 1),
                           error = %s,
                           payload = jsonb_set(jsonb_set(jsonb_set(
                             COALESCE(payload, '{}'::jsonb),
                             '{cloudflare_busy_deferred}', 'true'::jsonb,
                             true),
                             '{box_wait_deferrals}', to_jsonb(CASE
                               WHEN payload->>'box_wait_deferrals' ~ '^[0-9]+$'
                               THEN (payload->>'box_wait_deferrals')::int + 1
                               ELSE 1 END), true),
                             '{box_wait_claims}', to_jsonb(CASE
                               WHEN payload->>'box_wait_claims' ~ '^[0-9]+$'
                               THEN (payload->>'box_wait_claims')::int + 1
                               ELSE 1 END), true),
                           updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND total_claims = %s
                         AND CASE WHEN payload->>'box_wait_deferrals'
                                         ~ '^[0-9]+$'
                                  THEN (payload->>'box_wait_deferrals')::int
                                  ELSE 0 END < %s""",
                    (error_text.excerpt(error, 2000), job_id, total_claims,
                     max(1, int(config.BOX_MAX_WAIT_DEFERRALS))))
        return cur.rowcount > 0


_DEFERRAL_COUNTERS = {"cloudflare_busy_deferrals",
                      "cloudflare_rollout_deferrals",
                      "cloudflare_capacity_deferrals",
                      # Quiet retries of an infrastructure failure inside
                      # its 10-minute window (failure_policy.INFRA_*).
                      "infra_retry_deferrals"}


def escalate_render_lane(conn, job_id, total_claims, error, lane):
    """Requeue an out-of-memory render ONCE onto a larger executor lane.

    The interactive lane (8 GiB) OOM-killed a paying user's long draft
    preview (job 111131, 26 Oct 2026); the same graph fits the 12 GiB batch
    lane. The attempt is refunded, ``payload.force_lane`` pins the next
    dispatch, and the guard on its absence makes this a one-shot.
    """
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET state = 'queued',
                           attempts = GREATEST(0, attempts - 1),
                           error = %s,
                           payload = jsonb_set(COALESCE(payload, '{}'::jsonb),
                                               '{force_lane}', to_jsonb(%s::text),
                                               true),
                           updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND total_claims = %s
                         AND COALESCE(payload->>'force_lane', '') = ''""",
                    (error_text.excerpt(error, 2000), lane, job_id,
                     total_claims))
        return cur.rowcount == 1


def defer_unlaunched_cloudflare_busy(conn, job_id, total_claims, error,
                                     max_deferrals,
                                     counter="cloudflare_busy_deferrals"):
    """Return a provably unlaunched capacity refusal to the queue.

    The ordinary attempt counter is refunded because Cloudflare explicitly
    proved that no /run was accepted. ``total_claims`` is never refunded: it
    provides the hard bound and gives the next claim a different idempotency
    identity/shard. A payload counter prevents a permanently saturated fleet
    from cycling forever before the absolute ceiling notices it.
    ``counter`` names that payload counter: a deploy-in-progress refusal has
    its own, tighter bound (each one already waited a full rollout window).
    """
    if counter not in _DEFERRAL_COUNTERS:
        raise ValueError(f"unknown deferral counter {counter!r}")
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET state = 'queued',
                           attempts = GREATEST(0, attempts - 1),
                           error = %%s,
                           payload = jsonb_set(
                             jsonb_set(COALESCE(payload, '{}'::jsonb),
                               '{cloudflare_busy_deferred}', 'true'::jsonb,
                               true),
                             '{%(counter)s}',
                             to_jsonb(CASE
                               WHEN payload->>'%(counter)s'
                                      ~ '^[0-9]+$'
                               THEN (payload->>
                                      '%(counter)s')::int + 1
                               ELSE 1 END), true),
                           updated_at = NOW()
                       WHERE id = %%s AND state = 'running'
                         AND total_claims = %%s
                         AND CASE
                               WHEN payload->>'%(counter)s'
                                      ~ '^[0-9]+$'
                               THEN (payload->>
                                      '%(counter)s')::int
                               ELSE 0 END < %%s""" % {"counter": counter},
                    (error_text.excerpt(error, 2000), job_id, total_claims,
                     max(0, int(max_deferrals))))
        return cur.rowcount > 0


def defer_prerequisite_pending(conn, job_id, total_claims, error,
                               max_deferrals):
    """Return a job whose input is still being prepared to the queue.

    Same shape as the Cloudflare busy deferral: the refundable attempt is
    given back (waiting for analysis is not a failed try) while
    ``total_claims`` is not, so MAX_CLAIMS_ABSOLUTE stays the hard bound and
    a payload counter caps the cycle. ``prerequisite_wait`` makes claim_job
    hold the row until no analysis job is live for its project, so the
    requeue cannot spin through claims while a long index runs.
    """
    lease_where = " AND total_claims = %s" if total_claims is not None else ""
    params = [error_text.excerpt(error, 2000), job_id]
    if total_claims is not None:
        params.append(total_claims)
    params.append(max(0, int(max_deferrals)))
    with conn.cursor() as cur:
        cur.execute(f"""UPDATE video_jobs
                        SET state = 'queued',
                            attempts = GREATEST(0, attempts - 1),
                            error = %s,
                            payload = jsonb_set(
                              jsonb_set(COALESCE(payload, '{{}}'::jsonb),
                                '{{prerequisite_wait}}', 'true'::jsonb, true),
                              '{{prerequisite_deferrals}}',
                              to_jsonb(CASE
                                WHEN payload->>'prerequisite_deferrals'
                                       ~ '^[0-9]+$'
                                THEN (payload->>
                                       'prerequisite_deferrals')::int + 1
                                ELSE 1 END), true),
                            updated_at = NOW()
                        WHERE id = %s AND state = 'running'{lease_where}
                          AND CASE
                                WHEN payload->>'prerequisite_deferrals'
                                       ~ '^[0-9]+$'
                                THEN (payload->>
                                       'prerequisite_deferrals')::int
                                ELSE 0 END < %s""",
                    tuple(params))
        return cur.rowcount > 0


def requeue_provider_fallback(conn, job_id, total_claims, from_provider,
                              call_id, to_provider, error):
    """Hand a provably pre-compute provider failure to the alternate lane.

    This is deliberately narrower than an ordinary retry.  The old provider
    call must already be terminal for this exact immutable claim and call id;
    only then is the refundable attempt restored and the provider stamp moved
    to the fallback.  If the attached dispatcher already launched the
    alternate, its ledger no longer matches and this update loses harmlessly.
    ``total_claims`` is not refunded: the next claim remains visible in the
    absolute physical-handoff budget even though no /run occurred here.
    """
    if to_provider not in {"modal", "cloudflare", "cloud_run", "box"}:
        raise ValueError("invalid fallback provider")
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs j
                          SET state = 'queued',
                              attempts = GREATEST(j.attempts - 1, 0),
                              payload = jsonb_set(
                                COALESCE(j.payload, '{}'::jsonb),
                                '{execution_provider}',
                                to_jsonb(%s::text), true),
                              error = %s,
                              updated_at = NOW()
                         FROM remote_executions r
                        WHERE j.id = %s AND j.state = 'running'
                          AND j.total_claims = %s
                          AND r.job_id = j.id
                          AND r.total_claims = j.total_claims
                          AND r.provider = %s AND r.call_id = %s
                          AND r.state = 'failed'""",
                    (to_provider, error_text.excerpt(error, 2000), job_id,
                     total_claims, from_provider, str(call_id)))
        return cur.rowcount > 0


def get_job(conn, job_id):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM video_jobs WHERE id = %s", (job_id,))
        return cur.fetchone()


def stamp_execution_provider(conn, job_id, total_claims, provider,
                             execution_shape=None):
    """Persist provider + comparison shape under the current queue lease."""
    if provider not in {"modal", "cloudflare", "cloud_run", "local", "box"}:
        raise ValueError("invalid execution provider")
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET payload = CASE
                         WHEN COALESCE(payload->>'execution_provider', '') = ''
                         THEN jsonb_set(
                                jsonb_set(COALESCE(payload, '{}'::jsonb),
                                          '{execution_provider}',
                                          to_jsonb(%s::text), true),
                                '{execution_shape}', %s, true)
                         ELSE payload END,
                           updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND (%s::integer IS NULL OR total_claims = %s)
                       RETURNING payload->>'execution_provider' AS provider""",
                    (provider, Json(_json_safe(execution_shape or {})),
                     job_id, total_claims, total_claims))
        row = cur.fetchone()
        return row and row.get("provider")


def replace_local_execution_provider(conn, job_id, total_claims, provider,
                                     execution_shape=None):
    """Move a current lease off a stale 'local' stamp (strategy 1025 R2).

    'local' means no provider was ever chosen, so no remote call exists to
    fence; only the current lease may move, and only from 'local'."""
    if provider not in {"modal", "cloudflare", "cloud_run"}:
        raise ValueError("invalid execution provider")
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET payload = jsonb_set(
                             jsonb_set(COALESCE(payload, '{}'::jsonb),
                                       '{execution_provider}',
                                       to_jsonb(%s::text), true),
                             '{execution_shape}', %s, true),
                           updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND (%s::integer IS NULL OR total_claims = %s)
                         AND COALESCE(payload->>'execution_provider', '')
                             IN ('', 'local')
                       RETURNING payload->>'execution_provider' AS provider""",
                    (provider, Json(_json_safe(execution_shape or {})),
                     job_id, total_claims, total_claims))
        row = cur.fetchone()
        return row and row.get("provider")


def note_owner_alarm(conn, key, text, **extra):
    """Park one alarm for the owner's cockpit alerts in app_kv.

    The backend's alert tick (cockpit_alerts) emails anything newer than its
    last scan to the admin inbox. Keys: 'executor_routing_alarm',
    'llm_balance'. Never raises into the caller's work."""
    if key not in {"executor_routing_alarm", "llm_balance"}:
        raise ValueError("unknown owner alarm")
    value = dict(extra)
    from datetime import datetime, timezone
    value.update({"alarm_at": datetime.now(timezone.utc).isoformat(),
                  "alarm": str(text)[:400]})
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO app_kv (key, value, updated_at)
                       VALUES (%s, %s, NOW())
                       ON CONFLICT (key) DO UPDATE
                         SET value = EXCLUDED.value, updated_at = NOW()""",
                    (key, json.dumps(value, default=str)))


def replace_execution_provider_before_launch(conn, job_id, total_claims,
                                             from_provider, to_provider,
                                             execution_shape=None):
    """Move one current queue lease after its provider rejected submission.

    This is narrower than an ordinary retry: no active physical call may
    exist, and the stored provider must still be the one the caller observed.
    It lets pre-migration Modal-stamped jobs survive a disabled/exhausted Modal
    workspace once Cloudflare is ready, without weakening the immutable stamp
    after compute has actually been accepted.
    """
    if from_provider not in {"modal", "cloudflare", "cloud_run"} or \
            to_provider not in {"modal", "cloudflare", "cloud_run"}:
        raise ValueError("invalid execution provider replacement")
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs j
                       SET payload = jsonb_set(
                             jsonb_set(COALESCE(j.payload, '{}'::jsonb),
                                       '{execution_provider}',
                                       to_jsonb(%s::text), true),
                             '{execution_shape}', %s, true),
                           updated_at = NOW()
                       WHERE j.id = %s AND j.state = 'running'
                         AND (%s::integer IS NULL OR j.total_claims = %s)
                         AND COALESCE(j.payload->>'execution_provider', '') = %s
                         AND NOT EXISTS (
                           SELECT 1 FROM remote_executions r
                            WHERE r.job_id = j.id
                              AND r.total_claims = j.total_claims
                              AND r.state IN ('submitted', 'running'))
                       RETURNING payload->>'execution_provider' AS provider""",
                    (to_provider, Json(_json_safe(execution_shape or {})),
                     job_id, total_claims, total_claims, from_provider))
        row = cur.fetchone()
        return row and row.get("provider")


def project_execution_shape(conn, project_id, asset_id=None, job_type=None, payload=None,
                            resolve_unknown=False):
    """Small capacity fingerprint used before a provider is selected."""
    if job_type in {'preview', 'preview_check', 'final', 'filmstrip'}:
        import execution_inputs
        payload = payload or {}
        edl_row = (get_edl_version(conn, project_id, int(payload['edl_version']))
                   if payload.get('edl_version') is not None else latest_edl(conn, project_id))
        if not edl_row and job_type != 'filmstrip':
            raise PermanentJobError('EDL version is unavailable for capacity admission')
        # Timeline art can be queued as uploads finish, before the first EDL.
        # Its dependency set is the uploaded media and does not require one.
        edl_row = edl_row or {'json': {}}
        with conn.cursor() as cur:
            cur.execute('''SELECT id, kind, storage_key, bytes, duration_s
                           FROM assets WHERE project_id = %s ORDER BY id DESC''',
                        (project_id,))
            rows = cur.fetchall()
        if resolve_unknown:
            # Clean sources, masks and legacy music can be stored directly in
            # the EDL without an assets row. HEAD only those real dependencies;
            # never scan/download the unused library or guess their size.
            import storage
            from concurrent.futures import ThreadPoolExecutor
            by_key = {r['storage_key']: r for r in reversed(rows)}
            refs = set(execution_inputs.render_references(edl_row['json']))
            if job_type == 'filmstrip':
                refs = {r['storage_key'] for r in execution_inputs.filmstrip_inputs(rows, edl_row['json'])}
            for kind in ('proxy', 'original'):
                source = next((r for r in rows if r['kind'] == kind), None)
                if source:
                    refs.add(source['storage_key'])
            missing = [k for k in refs if k not in by_key or by_key[k].get('bytes') is None]
            with ThreadPoolExecutor(max_workers=4) as pool:
                sizes = list(pool.map(storage.object_bytes, missing))
            for key, size in zip(missing, sizes):
                if key in by_key:
                    by_key[key]['bytes'] = size
                else:
                    rows.append({'storage_key': key, 'kind': 'derived', 'bytes': size})
        return execution_inputs.job_shape(rows, edl_row['json'], job_type, payload)
    with conn.cursor() as cur:
        if asset_id is not None:
            # A pasted-link original has no bytes until its index job
            # fetches them (indexer._import_link_source); route it as a
            # known, small download rather than an unknown size.
            cur.execute("""SELECT COALESCE(bytes, CASE WHEN meta ? 'link_src'
                                                 THEN 1 ELSE 0 END)
                                    AS total_bytes,
                                  COALESCE(bytes, 0) AS max_bytes,
                                  COALESCE(duration_s, 0) AS max_duration_s,
                                  COALESCE(width, 0) AS max_width,
                                  COALESCE(height, 0) AS max_height,
                                  kind AS asset_kind,
                                  1 AS assets
                           FROM assets WHERE id = %s AND project_id = %s""",
                        (asset_id, project_id))
        else:
            cur.execute("""SELECT COALESCE(SUM(bytes), 0) AS total_bytes,
                                  COALESCE(SUM(bytes) FILTER
                                    (WHERE kind = 'original'), 0) AS original_bytes,
                                  COALESCE((SELECT a.bytes FROM assets a
                                            WHERE a.project_id = %s AND a.kind = 'proxy'
                                            ORDER BY a.id DESC LIMIT 1), 0) AS proxy_bytes,
                                  COALESCE(MAX(bytes), 0) AS max_bytes,
                                  COALESCE(MAX(duration_s), 0) AS max_duration_s,
                                  COALESCE(MAX(width), 0) AS max_width,
                                  COALESCE(MAX(height), 0) AS max_height,
                                  COUNT(*) AS assets
                           FROM assets WHERE project_id = %s
                             AND kind IN ('original', 'video_clip',
                                          'image_ref', 'generated_video',
                                          'generated_image')""",
                        (project_id, project_id))
        return cur.fetchone() or {}


def record_remote_execution(conn, job_id, total_claims, provider, call_id,
                            function_name, timeout_s, meta=None):
    """Persist a provider handoff before the dispatcher begins waiting."""
    if job_id is None or total_claims is None \
            or not remote_executions_table_ready(conn):
        return False
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO remote_executions
              (job_id, total_claims, provider, call_id, function_name,
               state, deadline_at, meta)
            VALUES (%s, %s, %s, %s, %s, 'submitted',
                    NOW() + make_interval(secs => %s), %s)
            ON CONFLICT (job_id) DO UPDATE SET
              total_claims = EXCLUDED.total_claims,
              provider = EXCLUDED.provider,
              call_id = EXCLUDED.call_id,
              function_name = EXCLUDED.function_name,
              state = 'submitted', deadline_at = EXCLUDED.deadline_at,
              submitted_at = NOW(), started_at = NULL,
              last_observed_at = NOW(), completed_at = NULL,
              error = NULL, meta = EXCLUDED.meta
            WHERE remote_executions.total_claims < EXCLUDED.total_claims
               OR (remote_executions.total_claims = EXCLUDED.total_claims
                   AND remote_executions.provider = EXCLUDED.provider
                   AND remote_executions.call_id = EXCLUDED.call_id)
               OR (remote_executions.total_claims = EXCLUDED.total_claims
                   AND remote_executions.state IN ('cancelled', 'failed'))
        """, (job_id, total_claims, provider, str(call_id), function_name,
              max(1, int(timeout_s)), Json(meta or {})))
        return cur.rowcount > 0


def confirm_remote_execution_ownership(conn, job_id, total_claims, provider,
                                       call_id):
    """Fence expensive work to the exact provider call recorded for a lease.

    ``pending`` is the normal few-millisecond Modal spawn-to-ledger window.
    ``superseded`` means another physical call owns this queue claim and the
    caller must exit before decoding media. ``unavailable`` preserves the
    migration window only when the additive table genuinely is not installed;
    database errors propagate and therefore fail closed before compute.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.remote_executions') AS name")
        if not (cur.fetchone() or {}).get("name"):
            return "unavailable"
        cur.execute("""UPDATE remote_executions
                       SET state = 'running',
                           started_at = COALESCE(started_at, NOW()),
                           last_observed_at = NOW()
                       WHERE job_id = %s AND total_claims = %s
                         AND provider = %s AND call_id = %s
                         AND state IN ('submitted', 'running')""",
                    (job_id, total_claims, provider, str(call_id)))
        if cur.rowcount > 0:
            return "owned"
        cur.execute("""SELECT total_claims, provider, call_id, state
                       FROM remote_executions WHERE job_id = %s""",
                    (job_id,))
        row = cur.fetchone()
        if not row:
            return "pending"
        exact_active_identity = (
            row.get("total_claims") == total_claims
            and row.get("provider") == provider
            and str(row.get("call_id")) == str(call_id)
            and row.get("state") in {"submitted", "running"}
        )
        if exact_active_identity:
            # The dispatcher can commit the handoff between the UPDATE above
            # and this SELECT.  READ COMMITTED gives each statement a fresh
            # snapshot, so that legitimate insert is visible here even though
            # the UPDATE matched zero rows.  It is our exact physical call,
            # not a superseding one; let the executor's 100-ms loop acquire it
            # on the next statement.
            return "pending"
        # Keep this diagnostic deliberately identity-only: it explains which
        # fence rejected an executor without copying payload, user, or project
        # data into provider logs.  The exact physical call id is already in
        # the caller's error and is not repeated here.
        return ("superseded:"
                f"state={row.get('state')};"
                f"claim_match={row.get('total_claims') == total_claims};"
                f"provider_match={row.get('provider') == provider};"
                f"call_match={str(row.get('call_id')) == str(call_id)}")


def get_remote_execution(conn, job_id):
    if job_id is None or not remote_executions_table_ready(conn):
        return None
    with conn.cursor() as cur:
        cur.execute("""SELECT job_id, total_claims, provider, call_id,
                              function_name, state, deadline_at
                       FROM remote_executions WHERE job_id = %s""",
                    (job_id,))
        return cur.fetchone()


def completed_remote_call(conn, provider, call_id, lane):
    """Proof for releasing one provider reservation after durable success.

    A terminal queue row alone is insufficient: a newer claim/provider may
    have finished after an old executor lost its lease. Match both records'
    immutable identity, and never acknowledge failures or live work.
    """
    if not remote_executions_table_ready(conn):
        return None
    with conn.cursor() as cur:
        cur.execute("""SELECT j.id, j.type, j.project_id, j.total_claims,
                              j.result
                         FROM remote_executions r
                         JOIN video_jobs j ON j.id = r.job_id
                          AND j.total_claims = r.total_claims
                        WHERE r.provider = %s AND r.call_id = %s
                          AND r.function_name = %s
                          AND r.state = 'done' AND j.state = 'done'""",
                    (provider, call_id, lane))
        return cur.fetchone()


def mark_remote_execution_running(conn, job_id, total_claims,
                                  provider=None, call_id=None):
    if job_id is None or total_claims is None \
            or not remote_executions_table_ready(conn):
        return False
    with conn.cursor() as cur:
        identity_where = "" if provider is None or call_id is None else \
            " AND provider = %s AND call_id = %s"
        params = [job_id, total_claims]
        if identity_where:
            params.extend([provider, str(call_id)])
        cur.execute("""UPDATE remote_executions
                       SET state = 'running',
                           started_at = COALESCE(started_at, NOW()),
                           last_observed_at = NOW()
                       WHERE job_id = %s AND total_claims = %s
                         AND state IN ('submitted', 'running')"""
                    + identity_where, params)
        return cur.rowcount > 0


def fence_unadopted_remote_execution(conn, job_id, total_claims, provider,
                                     call_id, error=None):
    """Cancel one provider call that no executor has adopted, atomically.

    An executor must confirm ownership (confirm_remote_execution_ownership,
    which sets ``started_at`` and ``running`` in one statement and fails
    closed) before any work. So when this compare-and-set finds the exact
    call still ``submitted`` with no ``started_at``, nothing ran, and after it
    nothing can: a late executor finds its call cancelled and exits before
    touching the project. Returns whether the call was fenced.
    """
    if job_id is None or total_claims is None or not call_id \
            or not remote_executions_table_ready(conn):
        return False
    with conn.cursor() as cur:
        cur.execute("""UPDATE remote_executions
                       SET state = 'cancelled', completed_at = NOW(),
                           last_observed_at = NOW(), error = %s
                       WHERE job_id = %s AND total_claims = %s
                         AND provider = %s AND call_id = %s
                         AND state = 'submitted' AND started_at IS NULL""",
                    (error_text.excerpt(error, 2000) if error else None,
                     job_id, total_claims, provider, str(call_id)))
        return cur.rowcount > 0


def heartbeat_remote_execution(conn, job_id, total_claims):
    """Heartbeat only after the provider or executor proved the call alive."""
    if job_id is None or total_claims is None \
            or not remote_executions_table_ready(conn):
        return False
    with conn.cursor() as cur:
        cur.execute("""UPDATE remote_executions
                       SET last_observed_at = NOW()
                       WHERE job_id = %s AND total_claims = %s
                         AND state IN ('submitted', 'running')""",
                    (job_id, total_claims))
        if cur.rowcount <= 0:
            return False
        cur.execute("""UPDATE video_jobs
                       SET heartbeat_at = NOW(), updated_at = NOW()
                       WHERE id = %s AND total_claims = %s
                         AND state = 'running'""",
                    (job_id, total_claims))
        return cur.rowcount > 0


def finish_remote_execution(conn, job_id, total_claims, state, error=None,
                            provider=None, call_id=None, unstarted_box_wait=False):
    if state not in {"done", "failed", "cancelled"}:
        raise ValueError("remote execution terminal state is invalid")
    if unstarted_box_wait and (state != "cancelled" or provider != "box" or not call_id):
        raise ValueError("an unstarted Box wait needs its exact cancelled call identity")
    if job_id is None or total_claims is None \
            or not remote_executions_table_ready(conn):
        return False
    with conn.cursor() as cur:
        identity_where = "" if provider is None or call_id is None else \
            " AND provider = %s AND call_id = %s"
        params = [state,
                  error_text.excerpt(error, 2000) if error else None,
                  job_id, total_claims]
        if identity_where:
            params.extend([provider, str(call_id)])
        proof_set = ""
        proof_where = ""
        if unstarted_box_wait:
            proof_set = """, meta = COALESCE(meta, '{}'::jsonb)
                           || jsonb_build_object('unstarted_box_wait', true,
                               'unstarted_box_wait_call_id', call_id)"""
            # Executor adoption and this refusal cannot both win. An already
            # started, completed, or replaced call must never gain retry proof.
            proof_where = " AND state = 'submitted' AND started_at IS NULL"
        cur.execute("""UPDATE remote_executions
                       SET state = %s, completed_at = NOW(),
                           last_observed_at = NOW(), error = %s""" + proof_set + """
                       WHERE job_id = %s AND total_claims = %s"""
                    + identity_where + proof_where, params)
        return cur.rowcount > 0


def active_remote_executions(conn):
    """Orphan-takeover candidates whose queue lease remains current.

    The submitting dispatcher is already attached to a fresh call and the
    executor owns its terminal database write. Polling the same call from the
    guardian during Modal's visibility window can turn an ambiguous lookup
    into a false terminal state. Only take over after a bounded attachment
    grace; real provider work continues throughout it. Include queued leases
    left behind by a failed terminal-ledger write: observe the provider before
    releasing their reservation, never assume that queued means unlaunched.
    """
    if not remote_executions_table_ready(conn):
        return []
    with conn.cursor() as cur:
        cur.execute("""SELECT r.*, j.type, j.project_id, j.user_id,
                              j.attempts, j.payload, j.state AS job_state,
                              j.error AS job_error, j.result AS job_result
                       FROM remote_executions r
                       JOIN video_jobs j ON j.id = r.job_id
                        AND j.total_claims = r.total_claims
                       WHERE r.state IN ('submitted', 'running')
                         AND r.deadline_at > NOW()
                         AND r.submitted_at < NOW()
                             - make_interval(secs => %s)
                         AND j.state IN ('running', 'queued')
                       ORDER BY r.last_observed_at ASC""",
                    (config.REMOTE_GUARDIAN_ATTACH_GRACE_S,))
        return cur.fetchall()


_metrics_table_ok = None


def bump_metric(conn, name, n=1):
    """Add n to a named reliability counter (migration 017) — and never let
    that be the story: this is called from failure paths (a job dying, a
    tool refusing), where an exception here would replace the real event
    with a bookkeeping one.

    ALWAYS call this in its own transaction (its own Db.run), never inside
    another operation's — a failed statement aborts the whole postgres
    transaction, and the swallowed error would silently roll back the very
    write it was annotating. to_regclass is checked first, same as
    video_settings: a worker deployed before the migration must not poison
    anything, it just counts nothing yet."""
    global _metrics_table_ok
    try:
        if not n:
            return
        with conn.cursor() as cur:
            # Only a POSITIVE probe is cached: bumps are rare (failures), so
            # re-probing while the table is absent costs nothing and means a
            # migration applied after boot starts counting without a restart.
            if _metrics_table_ok is not True:
                cur.execute(
                    "SELECT to_regclass('public.metrics_counters') AS t")
                _metrics_table_ok = bool((cur.fetchone() or {}).get("t"))
                if not _metrics_table_ok:
                    return
            cur.execute("""INSERT INTO metrics_counters (name, count)
                           VALUES (%s, %s)
                           ON CONFLICT (name) DO UPDATE
                           SET count = metrics_counters.count
                                       + EXCLUDED.count,
                               updated_at = NOW()""", (name, int(n)))
    except Exception as e:
        print(f"[metrics] bump {name} failed: {e}", flush=True)


def user_has_prior_agent_turn(conn, user_id, before_job_id):
    """Round 81: anything but this user's FIRST agent turn ever? Consulted
    only while the first-turn model lane is configured, so the common case
    costs no query at all."""
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE user_id = %s AND type = 'agent_turn'
                         AND id < %s LIMIT 1""",
                    (user_id, int(before_job_id)))
        return cur.fetchone() is not None


def enqueue_job(conn, project_id, user_id, jtype, payload):
    payload = dict(payload or {})
    payload.setdefault("execution_policy", config.EXECUTION_POLICY_MODE)
    with conn.cursor() as cur:
        # Harness v2 routing: the backend's jobs.enqueue rule, one shared
        # implementation (harness_route.stamp). A request the worker queues
        # itself (the brief typed while the upload was analysed, resumed when
        # the index ends; a request a lifted gate runs; a short's
        # instruction) gets the harness it would have got from the backend.
        harness_route.stamp(cur, user_id, project_id, jtype, payload)
        cur.execute("""INSERT INTO video_jobs (project_id, user_id, type, payload)
                       VALUES (%s, %s, %s, %s) RETURNING id""",
                    (project_id, user_id, jtype, Json(payload)))
        return cur.fetchone()["id"]


def upsert_change_manifest(conn, project_id, edl_version, manifest):
    """Persist one immutable-version manifest when migration 023 is live."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.change_manifests') AS t")
        if not (cur.fetchone() or {}).get("t"):
            return False
        cur.execute("""INSERT INTO change_manifests
                          (project_id, edl_version, manifest)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (project_id, edl_version) DO UPDATE
                       SET manifest = EXCLUDED.manifest""",
                    (project_id, int(edl_version), Json(manifest)))
    return True


def upsert_verification_record(conn, project_id, edl_version, record):
    """Persist the newest repair/pass evidence for one immutable EDL."""
    from quality_verifier import json_record
    record = json_record(record)
    status = str((record or {}).get("status") or "pending")
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.verification_records') AS t")
        if not (cur.fetchone() or {}).get("t"):
            return False
        cur.execute("""INSERT INTO verification_records
                          (project_id, edl_version, status, record)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (project_id, edl_version) DO UPDATE
                       SET status = EXCLUDED.status,
                           record = EXCLUDED.record,
                           updated_at = NOW()""",
                    (project_id, int(edl_version), status, Json(record)))
    return True


def get_verification_record(conn, project_id, edl_version):
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.verification_records') AS t")
        if not (cur.fetchone() or {}).get("t"):
            return None
        cur.execute("""SELECT status, record, updated_at
                       FROM verification_records
                       WHERE project_id = %s AND edl_version = %s""",
                    (project_id, int(edl_version)))
        return cur.fetchone()


def latest_verification_record_upto(conn, project_id, edl_version):
    """The newest verification record at or below one EDL version: what the
    user was watching when a request started (agent_tools._baseline_keys)."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.verification_records') AS t")
        if not (cur.fetchone() or {}).get("t"):
            return None
        cur.execute("""SELECT edl_version, status, record
                       FROM verification_records
                       WHERE project_id = %s AND edl_version <= %s
                       ORDER BY edl_version DESC LIMIT 1""",
                    (project_id, int(edl_version)))
        return cur.fetchone()


def pending_preview_job(conn, project_id, edl_version):
    """The id of a queued/running preview of THIS project at THIS EDL
    version, or None. How render_preview adopts the loop's speculative
    encode (round 98) instead of paying for the same render twice."""
    with conn.cursor() as cur:
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'preview'
                         AND state IN ('queued', 'running')
                         AND payload->>'edl_version' = %s
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, str(edl_version)))
        row = cur.fetchone()
        return row["id"] if row else None


def _failed_render_for_request(cur, project_id, job_type, payload):
    """A terminal queue job already spent this request's physical retries.

    Continuations keep the logical root. Identical pixels must not acquire a
    fresh retry allowance simply by moving to another agent slice. A new
    request or changed EDL/renderer signature is a separate decision.
    """
    signature = str((payload or {}).get('render_signature') or '')
    root = (payload or {}).get('root_agent_job_id')
    if not root or not signature:
        return None
    cur.execute("""SELECT id FROM video_jobs
                   WHERE project_id = %s AND type = %s AND state = 'failed'
                     AND payload->>'root_agent_job_id' = %s
                     AND payload->>'render_signature' = %s
                   ORDER BY id DESC LIMIT 1""",
                (project_id, job_type, str(root), signature))
    row = cur.fetchone()
    return row['id'] if row else None


def _join_studio_preview(cur, project_id, version, payload):
    """A running Studio-policy preview a deterministic-only (MCP) request
    may join, else None.

    The renderer cuts listening excerpts only for an EDL with designed audio
    (music, sfx or voiceover), so a Studio preview of a version without it
    produces the identical file with empty excerpt lists: deterministic-only
    evidence (listener_policy). Production rendered such versions twice at
    once 25 times in 30 days (project 2842, 30 Oct: the Studio's job 126609
    and the AI app's job 126611, both of a 41-minute lecture's v3)."""
    cur.execute("""SELECT id FROM video_jobs
                   WHERE project_id = %s AND type = 'preview'
                     AND state IN ('queued', 'running')
                     AND payload->>'edl_version' = %s
                     AND COALESCE(
                           (payload->>'audio_model_review')::boolean,
                           true) = true
                     AND COALESCE(payload->>'force', 'false') <> 'true'
                     AND COALESCE(payload->>'quality', 'draft') = %s
                   ORDER BY id DESC LIMIT 1""",
                (project_id, str(version),
                 (payload or {}).get("quality", "draft")))
    other = cur.fetchone()
    if not other:
        return None
    cur.execute("""SELECT json FROM edls
                   WHERE project_id = %s AND version = %s""",
                (project_id, version))
    edl = (cur.fetchone() or {}).get("json")
    if not isinstance(edl, dict) or edl.get("music") or edl.get("sfx") \
            or edl.get("voiceover"):
        return None
    return other["id"]


def _retire_player_drafts(cur, project_id, version):
    # A browser/setup draft has no editing-model waiter and the
    # approval file supersedes its picture. Retire it before starting
    # the approval encode, even at the same EDL version (#74).
    # Explicit forced renders and another model's preview retain
    # their separate contract. The progress fence stops retired work.
    cur.execute("""UPDATE video_jobs
                   SET state = 'done', result = %s, updated_at = NOW()
                   WHERE project_id = %s AND type = 'preview'
                     AND state IN ('queued', 'running')
                     AND payload->>'edl_version' = %s
                     AND payload->>'source' = 'user_edit'
                     AND COALESCE(payload->>'quality', 'draft') = 'draft'
                     AND COALESCE(payload->>'force', 'false') <> 'true'""",
                (Json({"superseded_by": version,
                       "superseded_by_quality": "approval"}),
                 project_id, str(version)))


def get_or_enqueue_preview_job(conn, project_id, user_id, payload):
    """Atomically join or enqueue one live preview for an EDL version.

    ``pending_preview_job`` followed by ``enqueue_job`` is a check-then-insert
    race across agent turns, the backend self-heal, and speculative rendering.
    Production accumulated up to eleven successful previews of one version.
    A transaction advisory lock is shared with no long-running work: it covers
    only this lookup+insert and disappears at commit.

    Returns ``(job_id, created)``.
    """
    version = int((payload or {}).get("edl_version"))
    audio_model_review = (payload or {}).get("audio_model_review", True) \
        is not False
    with conn.cursor() as cur:
        # The two-int namespace keeps this lock separate from future project
        # locks while making the key stable across Python processes.
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)",
                    (int(project_id), version))
        # Once a newer immutable EDL exists, no older preview can ever become
        # the player's current picture. Marking a RUNNING row done makes its
        # next fenced progress write return False; the executor watchdog then
        # kills ffmpeg within seconds instead of finishing obsolete work.
        cur.execute("""UPDATE video_jobs
                       SET state = 'done', result = %s, updated_at = NOW()
                       WHERE project_id = %s AND type = 'preview'
                         AND state IN ('queued', 'running')
                         AND payload->>'edl_version' ~ '^[0-9]+$'
                         AND (payload->>'edl_version')::int < %s""",
                    (Json({"superseded_by": version}), project_id, version))
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'preview'
                         AND state IN ('queued', 'running')
                         AND payload->>'edl_version' = %s
                         AND COALESCE(
                               (payload->>'audio_model_review')::boolean,
                               true) = %s
                         AND COALESCE(payload->>'quality', 'draft') = %s
                         AND COALESCE(payload->>'render_dependency_key', '') = %s
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, str(version), audio_model_review,
                     (payload or {}).get("quality", "draft"),
                     (payload or {}).get("render_dependency_key") or ""))
        row = cur.fetchone()
        if row:
            if (payload or {}).get("quality") == "approval":
                _retire_player_drafts(cur, project_id, version)
            return row["id"], False
        if not audio_model_review and not (payload or {}).get("render_dependency_key"):
            joined = _join_studio_preview(cur, project_id, version, payload)
            if joined is not None:
                if (payload or {}).get("quality") == "approval":
                    _retire_player_drafts(cur, project_id, version)
                return joined, False
        failed = _failed_render_for_request(cur, project_id, 'preview', payload)
        if failed is not None:
            return failed, False
        signature = str((payload or {}).get("render_signature") or "")
        if signature and not (payload or {}).get("force"):
            cur.execute("""SELECT id FROM video_jobs
                           WHERE project_id = %s AND type = 'preview'
                             AND state = 'failed'
                             AND payload->>'render_signature' = %s
                             AND updated_at > NOW() - INTERVAL '30 minutes'
                             AND COALESCE(
                                 (result->'failure'->>'retryable')::boolean,
                                 false) = false
                           ORDER BY id DESC LIMIT 1""",
                        (project_id, signature))
            row = cur.fetchone()
            if row:
                return row["id"], False
        if (payload or {}).get("quality") == "approval":
            _retire_player_drafts(cur, project_id, version)
        cur.execute("""INSERT INTO video_jobs
                          (project_id, user_id, type, payload)
                       VALUES (%s, %s, 'preview', %s) RETURNING id""",
                    (project_id, user_id, Json(payload)))
        return cur.fetchone()["id"], True


def get_or_enqueue_preview_check_job(conn, project_id, user_id, payload):
    """Atomically join one changed-section proof for an immutable EDL.

    Proof reels are intentionally a separate job type from ``preview``: their
    short file is evidence for the editor, not the complete file the Studio
    player should adopt.  The ranges are part of the identity so a broader
    later check of the same EDL cannot accidentally join a narrower one.
    """
    body = dict(payload or {})
    version = int(body.get("edl_version"))
    ranges = body.get("check_ranges") or []
    # A proof set is the exact immutable EDL+ranges+renderer request. Retries
    # of that set may replace their own scratch artifact, but an unrelated
    # proof (including another active MCP/agent review) must remain intact.
    body.setdefault("proof_set_id", str(body.get("render_signature") or
                                        f"v{version}:{ranges}"))
    with conn.cursor() as cur:
        # Negative version gives proof jobs their own advisory-lock namespace
        # without introducing a schema migration.
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)",
                    (int(project_id), -version))
        cur.execute("""UPDATE video_jobs
                       SET state = 'done', result = %s, updated_at = NOW()
                       WHERE project_id = %s AND type = 'preview_check'
                         AND state IN ('queued', 'running')
                         AND payload->>'edl_version' ~ '^[0-9]+$'
                         AND (payload->>'edl_version')::int < %s""",
                    (Json({"superseded_by": version}), project_id, version))
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'preview_check'
                         AND state IN ('queued', 'running')
                         AND payload->>'edl_version' = %s
                         AND payload->'check_ranges' = %s::jsonb
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, str(version), Json(ranges)))
        row = cur.fetchone()
        if row:
            return row["id"], False
        # A FINISHED proof of the same immutable EDL, ranges and renderer is
        # the answer itself: adopt it instead of rendering it again. Ticket
        # #1991 (5 customers, 28 Nov - 11 Dec): on long programs the batch
        # outlives one call's wait, the slice ends, and the next slice's
        # render_preview enqueued an identical batch because only queued or
        # running jobs were joined (p6743: v74 rendered 3x, ~10 min each;
        # p6607: v18 4x), so the proof never reached the editor.
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'preview_check'
                         AND state = 'done'
                         AND payload->>'edl_version' = %s
                         AND payload->'check_ranges' = %s::jsonb
                         AND COALESCE(payload->>'render_signature', '') = %s
                         AND result ? 'render_asset_id'
                         AND NOT (result ? 'superseded_by')
                         AND updated_at > NOW() - INTERVAL '6 hours'
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, str(version), Json(ranges),
                     str(body.get("render_signature") or "")))
        row = cur.fetchone()
        if row:
            return row["id"], False
        failed = _failed_render_for_request(cur, project_id, 'preview_check', body)
        if failed is not None:
            return failed, False
        signature = str(body.get("render_signature") or "")
        if signature:
            cur.execute("""SELECT id FROM video_jobs
                           WHERE project_id = %s AND type = 'preview_check'
                             AND state = 'failed'
                             AND payload->>'render_signature' = %s
                             AND updated_at > NOW() - INTERVAL '30 minutes'
                             AND COALESCE(
                                 (result->'failure'->>'retryable')::boolean,
                                 false) = false
                           ORDER BY id DESC LIMIT 1""",
                        (project_id, signature))
            row = cur.fetchone()
            if row:
                return row["id"], False
        cur.execute("""INSERT INTO video_jobs
                          (project_id, user_id, type, payload)
                       VALUES (%s, %s, 'preview_check', %s) RETURNING id""",
                    (project_id, user_id, Json(body)))
        return cur.fetchone()["id"], True


def reserve_batch_launch(conn, job_id, total_claims):
    """Persist an idempotency key before asking Cloud Run to start a Job."""
    with conn.cursor() as cur:
        marker = Json({"batch_launch_claim": int(total_claims)})
        cur.execute("""UPDATE video_jobs
                       SET payload = COALESCE(payload, '{}'::jsonb) || %s,
                           updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND total_claims = %s
                         AND COALESCE(payload->>'batch_launch_claim', '')
                             <> %s
                       RETURNING id""",
                    (marker, job_id, total_claims, str(total_claims)))
        return cur.fetchone() is not None


def record_batch_launch(conn, job_id, total_claims, operation):
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET payload = COALESCE(payload, '{}'::jsonb) || %s,
                           heartbeat_at = NOW(), updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND total_claims = %s
                         AND payload->>'batch_launch_claim' = %s""",
                    (Json({"batch_operation": str(operation)[:500]}),
                     job_id, total_claims, str(total_claims)))
        return cur.rowcount > 0


def clear_batch_launch(conn, job_id, total_claims):
    """Allow safe request-service fallback after a definite launch refusal."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET payload = COALESCE(payload, '{}'::jsonb)
                                     - 'batch_launch_claim'
                                     - 'batch_operation',
                           updated_at = NOW()
                       WHERE id = %s AND state = 'running'
                         AND total_claims = %s
                         AND payload->>'batch_launch_claim' = %s""",
                    (job_id, total_claims, str(total_claims)))
        return cur.rowcount > 0


def kv_get(conn, key):
    """One value from app_kv, or None — including when the table itself
    does not exist yet (migration 016 may land after the code that wants
    it; a worker must keep booting and fetching either way)."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.app_kv') AS t")
        if not (cur.fetchone() or {}).get("t"):
            return None
        cur.execute("SELECT value FROM app_kv WHERE key = %s", (key,))
        row = cur.fetchone()
        return row["value"] if row else None


def kv_put(conn, key, value):
    """Upsert one app_kv row; a no-op when the table is missing, for the
    same must-not-hurt-a-boot reason as kv_get."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.app_kv') AS t")
        if not (cur.fetchone() or {}).get("t"):
            return
        cur.execute("""INSERT INTO app_kv (key, value, updated_at)
                       VALUES (%s, %s, NOW())
                       ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value, updated_at = NOW()""",
                    (key, value))


def kv_merge_json_map(conn, key, value, limit=512):
    """Atomically merge a bounded JSON-object cache into ``app_kv``.

    Search results are short-lived handles handed to an agent.  A later MCP
    call can land in another process, and two searches for the same project
    can overlap.  A read followed by ``kv_put`` in Python would let the last
    writer silently erase the other result page, so the row is locked for the
    whole merge transaction here.  New/updated handles are retained first;
    the oldest entries are evicted only when the generous safety bound is
    exceeded.
    """
    limit = max(1, min(2048, int(limit or 512)))
    try:
        incoming = json.loads(value or "{}")
        if not isinstance(incoming, dict):
            incoming = {}
    except (TypeError, ValueError):
        incoming = {}
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.app_kv') AS t")
        table = cur.fetchone()
        table = table.get("t") if isinstance(table, dict) else table[0]
        if not table:
            return
        # The advisory lock closes the missing-row race that SELECT FOR UPDATE
        # alone cannot cover during the first two concurrent searches.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
        cur.execute("SELECT value FROM app_kv WHERE key = %s FOR UPDATE",
                    (key,))
        row = cur.fetchone()
        raw = (row.get("value") if isinstance(row, dict) else row[0]) \
            if row else None
        try:
            merged = json.loads(raw or "{}")
            if not isinstance(merged, dict):
                merged = {}
        except (TypeError, ValueError):
            merged = {}
        for result_id, hit in incoming.items():
            if not isinstance(hit, dict):
                continue
            # Reinsert so the dict's order is a simple recency ledger.
            merged.pop(str(result_id), None)
            merged[str(result_id)] = hit
        if len(merged) > limit:
            merged = dict(list(merged.items())[-limit:])
        payload = json.dumps(merged, separators=(",", ":"))
        cur.execute("""INSERT INTO app_kv (key, value, updated_at)
                       VALUES (%s, %s, NOW())
                       ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value, updated_at = NOW()""",
                    (key, payload))


def publish_mcp_catalog(conn, catalog):
    """Publish the tool catalog the MCP surface serves (see mcp_exec.catalog).

    Written on every worker boot because only THIS process knows which tools
    are really available: the honest-off gating depends on the worker's own
    env (image key, stock key, music pack), and the backend has neither those
    imports nor those variables. A catalog the backend guessed at would offer
    the outside model tools that can only answer "unavailable"."""
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO mcp_catalog (id, json, updated_at)
                       VALUES (1, %s, NOW())
                       ON CONFLICT (id) DO UPDATE
                       SET json = EXCLUDED.json, updated_at = NOW()""",
                    (Json(catalog),))


# ------------------------------------------------------------------ #
#  Heartbeat — one daemon thread covers every active job               #
# ------------------------------------------------------------------ #

ACTIVE_JOBS = set()
# A successful provider spawn transfers heartbeat + terminal-write ownership
# to the durable remote function. The dispatcher keeps the id only for clean
# shutdown bookkeeping; it must not heartbeat work it cannot observe. The
# durable remote_executions row protects the cold-start gap, and the executor
# itself begins heartbeating after it actually starts.
REMOTE_OWNED_JOBS = set()
REMOTE_LAUNCHING_JOBS = set()
# Jobs this dispatcher runs ONLY through a provider call (job id -> its queue
# claim). While such a job is not remote-owned, nothing has been submitted
# under its claim: it is either before its first launch or between launches
# that a provider proved it never accepted (capacity, rollout, startup
# refusals, all of which unmark it). A planned shutdown can therefore hand it
# back to the queue unspent, Studio turns included, instead of letting the
# claim fail "dispatcher shutdown began before Cloudflare submission" (jobs
# 73272 and 73277, 16 Oct) or die with the process.
REMOTE_DISPATCH_CLAIMS = {}
_REMOTE_LAUNCHES_STOPPED = False
_ACTIVE_LOCK = threading.Lock()


# Jobs this process still works on whose row a heartbeat found no longer
# 'running': a newer edit replaced the preview, or the customer stopped it.
# The progress write answers the same question, but a step that writes no
# progress never asked it: on 15 Dec 2026 three replaced previews of p6839
# each went on reading the same 23 camera windows for 20 minutes beside the
# preview the customer was waiting for (#419, job 145634).
LOST_JOBS = set()


def track_job(job_id):
    with _ACTIVE_LOCK:
        ACTIVE_JOBS.add(job_id)
        LOST_JOBS.discard(job_id)


def job_lost(job_id):
    """True once a heartbeat saw this job's row stop running. Memory only."""
    return job_id in LOST_JOBS


def _note_beat(ids, alive):
    """Keep what a beat learnt: ``alive`` is the ids whose row still runs."""
    with _ACTIVE_LOCK:
        LOST_JOBS.difference_update(alive)
        LOST_JOBS.update((set(ids) - set(alive)) & ACTIVE_JOBS)


def mark_remote_dispatch(job_id, total_claims):
    """This claim's work happens only inside a provider call."""
    if job_id is None or total_claims is None:
        return
    with _ACTIVE_LOCK:
        if job_id in ACTIVE_JOBS:
            REMOTE_DISPATCH_CLAIMS[job_id] = total_claims


def unlaunched_dispatch_claims():
    """{job id: claim} for dispatched jobs with no provider call in flight."""
    with _ACTIVE_LOCK:
        return {job_id: claim
                for job_id, claim in REMOTE_DISPATCH_CLAIMS.items()
                if job_id in ACTIVE_JOBS and job_id not in REMOTE_OWNED_JOBS}


def remote_launches_stopped():
    with _ACTIVE_LOCK:
        return _REMOTE_LAUNCHES_STOPPED


# Jobs whose runner has returned or raised in this process: what remains is
# the dispatcher's own terminal/requeue write. A remote-owned job here is no
# longer protected by a live provider ledger row, so a planned shutdown waits
# for that write (milliseconds) instead of stranding the claim `running` for
# the reaper to fail (an MCP call has one attempt).
SETTLING_JOBS = set()


def mark_settling(job_id):
    with _ACTIVE_LOCK:
        if job_id in ACTIVE_JOBS:
            SETTLING_JOBS.add(job_id)


def settling_job_ids():
    with _ACTIVE_LOCK:
        return list(SETTLING_JOBS & ACTIVE_JOBS)


def mark_remote_owned(job_id):
    """Reserve one provider submission unless process draining already won.

    The lock is shared with ``begin_remote_shutdown``.  Exactly one side can
    win: either shutdown releases the still-local queue claim and all later
    provider launches are refused, or the launch becomes remote-owned and
    shutdown waits for its durable call id to be published.
    """
    global _REMOTE_LAUNCHES_STOPPED
    with _ACTIVE_LOCK:
        if _REMOTE_LAUNCHES_STOPPED:
            return False
        if job_id in ACTIVE_JOBS:
            REMOTE_OWNED_JOBS.add(job_id)
            REMOTE_LAUNCHING_JOBS.add(job_id)
        return True


def remote_launch_recorded(job_id):
    """Publish that an accepted/ambiguous provider launch is now durable."""
    with _ACTIVE_LOCK:
        REMOTE_LAUNCHING_JOBS.discard(job_id)


def unmark_remote_owned(job_id):
    with _ACTIVE_LOCK:
        REMOTE_OWNED_JOBS.discard(job_id)
        REMOTE_LAUNCHING_JOBS.discard(job_id)


# The step (tool call) each agent turn is inside right now: job id ->
# [tool, monotonic start, written]. The Studio's step row is written when a
# tool RETURNS, so during one long call (a 23-minute repaint, p6907; a
# 9-minute silence trim, p6743) the customer was shown the step before it
# (ticket #842). The heartbeat, which already runs every 20 s on its own
# connection, writes the running step onto the job row, once per step: a
# short step costs nothing.
LIVE_STEPS = {}
LIVE_STEP_AFTER_S = 8.0


def live_step_start(job_id, tool):
    if job_id is None or not tool:
        return
    with _ACTIVE_LOCK:
        LIVE_STEPS[job_id] = [str(tool)[:80], time.monotonic(), False]


def live_step_end(job_id):
    with _ACTIVE_LOCK:
        LIVE_STEPS.pop(job_id, None)


def _live_steps_due(ids):
    """[(job id, tool, seconds running, entry)] of steps not yet written."""
    now = time.monotonic()
    with _ACTIVE_LOCK:
        return [(i, s[0], now - s[1], s) for i in ids
                for s in [LIVE_STEPS.get(i)]
                if s and not s[2] and now - s[1] >= LIVE_STEP_AFTER_S]


def write_live_step(conn, job_id, tool, running_s):
    """Name the running step on the job row. The start is on the database's
    clock, like the step rows it is compared with; the claim and the start
    keep a retried or copied payload from showing a dead run's step."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET payload = COALESCE(payload, '{}'::jsonb)
                           || jsonb_build_object('live_step',
                                jsonb_build_object(
                                  'tool', %s::text,
                                  'claim', total_claims,
                                  'at', to_char(
                                    (NOW() - make_interval(secs => %s))
                                      AT TIME ZONE 'UTC',
                                    'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"')))
                       WHERE id = %s AND state = 'running'""",
                    (tool, max(0.0, float(running_s)), job_id))
        return cur.rowcount > 0


def _write_live_steps(hdb, ids):
    """After a good beat. Display only: a miss is retried on the next beat
    and never counts against the heartbeat."""
    for job_id, tool, running_s, entry in _live_steps_due(ids):
        try:
            hdb.run(write_live_step, job_id, tool, running_s)
            entry[2] = True
        except Exception as e:  # noqa: BLE001
            print(f"[heartbeat] running step of job {job_id} not written "
                  f"({str(e)[:120]})", flush=True)
            hdb.reset()
            return


def untrack_job(job_id):
    with _ACTIVE_LOCK:
        ACTIVE_JOBS.discard(job_id)
        LIVE_STEPS.pop(job_id, None)
        LOST_JOBS.discard(job_id)
        REMOTE_OWNED_JOBS.discard(job_id)
        REMOTE_LAUNCHING_JOBS.discard(job_id)
        REMOTE_DISPATCH_CLAIMS.pop(job_id, None)
        SETTLING_JOBS.discard(job_id)


def begin_remote_shutdown():
    """Atomically stop new handoffs and snapshot shutdown ownership."""
    global _REMOTE_LAUNCHES_STOPPED
    with _ACTIVE_LOCK:
        _REMOTE_LAUNCHES_STOPPED = True
        return (list(ACTIVE_JOBS - REMOTE_OWNED_JOBS),
                list(REMOTE_OWNED_JOBS))


def remote_owned_job_ids():
    with _ACTIVE_LOCK:
        return list(REMOTE_OWNED_JOBS)


def remote_launching_job_ids():
    with _ACTIVE_LOCK:
        return list(REMOTE_LAUNCHING_JOBS)


def locally_owned_job_ids():
    with _ACTIVE_LOCK:
        return list(ACTIVE_JOBS - REMOTE_OWNED_JOBS)


def _read_int_file(path):
    try:
        with open(path) as f:
            raw = f.read().strip()
        return int(raw) if raw and raw != "max" else None
    except (OSError, TypeError, ValueError):
        return None


def _linux_memory_snapshot_kb(proc_root="/proc",
                              cgroup_root="/sys/fs/cgroup",
                              root_pid=None):
    """Best-effort memory for Python, its children and the whole container.

    ``/proc/self/status`` only measures the dispatcher process. That hid the
    ffmpeg children which pushed Render over its 512-MiB cgroup limit: the
    final heartbeat said 222 MiB while the platform killed the container for
    using more than 512 MiB. Scan the tiny container process table and read
    cgroup v2/v1 counters so the next last heartbeat records what Render is
    actually enforcing. Returns None off Linux and never affects a beat.
    """
    root_pid = int(root_pid or os.getpid())
    rows = {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return None
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(os.path.join(proc_root, name, "stat")) as f:
                # comm is parenthesized and may contain spaces or ')'. Split
                # at the last ')' so tail[1] remains the parent pid.
                tail = f.read().rsplit(")", 1)[1].split()
            ppid = int(tail[1])
            rss_kb = None
            with open(os.path.join(proc_root, name, "status")) as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss_kb = int(line.split()[1])
                        break
            if rss_kb is not None:
                rows[pid] = (ppid, rss_kb)
        except (OSError, IndexError, TypeError, ValueError):
            continue                         # process exited during the scan
    if root_pid not in rows:
        return None

    descendants = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, (ppid, _rss) in rows.items():
            if ppid in descendants and pid not in descendants:
                descendants.add(pid)
                changed = True
    self_kb = rows[root_pid][1]
    tree_kb = sum(rows[pid][1] for pid in descendants)

    # Render currently uses cgroup v2; the v1 fallback keeps the diagnostic
    # valid on older Docker hosts and local Linux test boxes.
    cgroup_kb = _read_int_file(os.path.join(cgroup_root, "memory.current"))
    limit_kb = _read_int_file(os.path.join(cgroup_root, "memory.max"))
    if cgroup_kb is None:
        cgroup_kb = _read_int_file(os.path.join(
            cgroup_root, "memory", "memory.usage_in_bytes"))
        limit_kb = _read_int_file(os.path.join(
            cgroup_root, "memory", "memory.limit_in_bytes"))
    return {
        "self": self_kb,
        "tree": tree_kb,
        "children": len(descendants) - 1,
        "cgroup": (cgroup_kb // 1024 if cgroup_kb is not None else None),
        "limit": (limit_kb // 1024 if limit_kb is not None else None),
    }


def heartbeat_forever():
    """Keep every in-flight job's heartbeat fresh so the reaper leaves live
    work alone.

    This loop is load-bearing in a way its size hides: if it stops, nothing
    else notices, and every long job on this process is failed by the reaper
    from another thread while the work itself is running fine. So it is
    written to survive its own database going away — see _CONNECT_KW for the
    socket-level half of that, and note the two rules here:

      * a failed beat DROPS THE CONNECTION. Db.run only reconnects on the
        errors it recognises as connection loss; a statement timeout arrives
        as a plain QueryCanceled and would otherwise leave this thread
        re-using a session that has already proven unhealthy.
      * a run of failures is said OUT LOUD, once, with the consequence spelled
        out — the silent version of this cost eight real users their turn on
        one day before anyone knew the beats had stopped.
    """
    hdb = Db()
    fails = 0
    last_ok = time.time()
    while True:
        time.sleep(config.HEARTBEAT_EVERY_S)
        with _ACTIVE_LOCK:
            # A dispatcher waiting on Modal is not proof that ffmpeg or the
            # agent is alive. Heartbeating REMOTE_OWNED_JOBS here is how a
            # failed provider call looked healthy indefinitely.
            ids = list(ACTIVE_JOBS - REMOTE_OWNED_JOBS)
        if not ids:
            last_ok = time.time()
            continue
        # Memory beside the job ids, every beat. Python RSS alone proved
        # misleading: ffmpeg children put the cgroup above 512 MiB while the
        # parent still reported 222 MiB. Linux-only reads, never allowed to
        # break the database heartbeat.
        try:
            mem = _linux_memory_snapshot_kb()
            if mem:
                extra = (f" tree_rss={mem['tree']}kB"
                         f" child_procs={mem['children']}")
                if mem["cgroup"] is not None:
                    extra += f" cgroup={mem['cgroup']}kB"
                if mem["limit"] is not None:
                    extra += f" cgroup_limit={mem['limit']}kB"
                print(f"[heartbeat] jobs={ids} rss={mem['self']}kB{extra}",
                      flush=True)
        except Exception:
            pass
        try:
            def _beat(conn):
                with conn.cursor() as cur:
                    cur.execute("""UPDATE video_jobs
                                   SET heartbeat_at = NOW()
                                   WHERE id = ANY(%s) AND state = 'running'
                                   RETURNING id""",
                                (ids,))
                    alive = {r["id"] if isinstance(r, dict) else r[0]
                             for r in cur.fetchall()}
                    if remote_executions_table_ready(conn):
                        # On an executor process these ids have a matching
                        # durable handoff row. A local Render job simply
                        # updates zero rows here.
                        cur.execute("""UPDATE remote_executions r
                                       SET state = 'running',
                                           started_at = COALESCE(
                                               started_at, NOW()),
                                           last_observed_at = NOW()
                                       FROM video_jobs j
                                       WHERE r.job_id = j.id
                                         AND r.job_id = ANY(%s)
                                         AND r.total_claims = j.total_claims
                                         AND r.state IN
                                             ('submitted', 'running')""",
                                    (ids,))
                return alive
            alive = hdb.run(_beat)
            if alive is not None:
                _note_beat(ids, alive)
            if fails:
                print(f"[heartbeat] recovered after {fails} failed beat(s) — "
                      f"{len(ids)} job(s) still alive", flush=True)
            fails, last_ok = 0, time.time()
            _write_live_steps(hdb, ids)
        except Exception as e:
            fails += 1
            hdb.reset()
            stale_in = config.STALE_AFTER_S - (time.time() - last_ok)
            print(f"[heartbeat] beat {fails} FAILED ({str(e)[:160]}) — "
                  f"{len(ids)} running job(s) will be reaped as 'Worker died' "
                  f"in {stale_in:.0f}s if this does not recover", flush=True)


# ------------------------------------------------------------------ #
#  Domain helpers                                                      #
# ------------------------------------------------------------------ #

def get_project(conn, project_id):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM projects WHERE id = %s", (project_id,))
        return cur.fetchone()


def set_project_kind(conn, project_id, kind):
    """Worker-side mode steering after the source duration is known."""
    if kind not in ("edit", "shorts"):
        raise ValueError("project kind must be edit or shorts")
    with conn.cursor() as cur:
        cur.execute("UPDATE projects SET kind = %s WHERE id = %s",
                    (kind, project_id))


def get_asset(conn, asset_id):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM assets WHERE id = %s", (asset_id,))
        return cur.fetchone()


def library_music_copies(conn, slug, limit=5):
    """Storage keys of earlier project copies of one CC0 library track
    (worker/music_library.py registers each with meta.library_slug), newest
    first: the fallback source when the library object itself is missing."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT storage_key FROM assets
             WHERE kind = 'music' AND meta->>'library_slug' = %s
             ORDER BY id DESC LIMIT %s""", (slug, int(limit)))
        rows = cur.fetchall()
    return [(r["storage_key"] if isinstance(r, dict) else r[0]) for r in rows]


def library_music_used_by_user(conn, user_id, exclude_project_id=None,
                               limit=24):
    """CC0 library slugs that score this user's OTHER projects, newest
    first (worker/music_library.py registers each copy with
    meta.library_slug). Lets the library mark and avoid repeats across a
    user's videos — "do not use the same background music as my previous
    projects" was a real request. Only a copy that the project's LATEST EDL
    actually plays counts: the asset row is registered before the EDL write,
    so a rejected placement (or music removed later) must not mark the track
    as used."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT a.meta->>'library_slug' AS slug, MAX(a.id) AS last_id
              FROM assets a
              JOIN projects p ON p.id = a.project_id
              JOIN LATERAL (SELECT e.json FROM edls e
                             WHERE e.project_id = a.project_id
                             ORDER BY e.version DESC LIMIT 1) le ON TRUE
             WHERE p.user_id = %s
               AND a.kind = 'music'
               AND a.meta ? 'library_slug'
               AND (%s::int IS NULL OR a.project_id <> %s)
               AND le.json->'music' @> jsonb_build_array(
                       jsonb_build_object('storage_key', a.storage_key))
             GROUP BY 1
             ORDER BY last_id DESC
             LIMIT %s""", (user_id, exclude_project_id, exclude_project_id,
                           limit))
        return [row["slug"] for row in cur.fetchall()]


def indexed_clips(conn, project_id, limit=80):
    """Uploaded video clips whose perception pass finished (round 84) —
    every one of these has a filmstrip + transcript in `indexes` keyed by
    its sha256. Oldest first, so filmstrip order matches upload order."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s AND kind = 'video_clip'
                         AND sha256 IS NOT NULL
                         AND COALESCE(meta->>'indexed', '') = 'true'
                         AND COALESCE(meta->>'role', '') <> 'shorts_reference'
                       ORDER BY id ASC LIMIT %s""", (project_id, limit))
        return cur.fetchall()


def tray_pending_assets(conn, project_id):
    """Assets a tray submit marked for timeline placement
    (meta.tray_place = {order, before_main, duration_s}) that no one has
    placed yet. Ordered by the user's tray arrangement."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s
                         AND kind IN ('video_clip', 'image_ref')
                         AND meta ? 'tray_place'
                         AND (meta->'tray_place') IS NOT NULL
                         AND jsonb_typeof(meta->'tray_place') = 'object'
                       ORDER BY COALESCE(
                           (meta->'tray_place'->>'order')::float, 1e9),
                                id ASC""", (project_id,))
        return cur.fetchall()


def rescue_abandoned_trays(conn):
    """Commit a tray that was uploaded to and then never submitted.

    Round 101, from the last-50-user audit. The tray (round 84) asks for a
    Submit press before an upload becomes the project's main footage, and a
    press that never comes leaves the studio permanently dead: no `original`,
    no index, no filmstrip, no greeting — an upload the user watched succeed
    and a page that then does nothing forever. Ten users in three weeks
    (3.5% of everyone who opened a project) ended their whole session there,
    and EIGHT of them had staged exactly one file, where a tray has one
    possible arrangement and nothing to arrange.

    Deliberately narrow, because a tray someone is still filling must never
    be committed under them:
      - the project has NO main footage and has NEVER had an index job, so
        there is no working state this could disturb — only a dead one it can
        revive;
      - nothing has been uploaded or touched for TRAY_RESCUE_AFTER_S, so a
        multi-file batch mid-arrival is left alone;
      - the WHOLE tray is committed, exactly as the Submit button commits it:
        the first video becomes the footage, every other clip/image keeps its
        arrangement as a tray_place for the indexer's existing sweep, and
        every video gets the same perception pass. A rescue that revived the
        project but silently dropped the user's other four uploads would be a
        second bug wearing the fix's clothes.

    Returns one (project_id, user_id, asset_id, index_job_id) per rescue.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT s.project_id, p.user_id
            FROM assets s
            JOIN projects p ON p.id = s.project_id
            WHERE COALESCE(s.meta->>'staged', '') = 'true'
              AND s.kind = 'video_clip'
              AND NOT EXISTS (SELECT 1 FROM assets o
                              WHERE o.project_id = s.project_id
                                AND o.kind = 'original')
              AND NOT EXISTS (SELECT 1 FROM video_jobs j
                              WHERE j.project_id = s.project_id
                                AND j.type = 'index')
              AND NOT EXISTS (SELECT 1 FROM assets pending
                              WHERE pending.project_id = s.project_id
                                AND pending.meta->>'staged' = 'true'
                                AND pending.meta->>'requires_submit' = 'true')
              AND NOT EXISTS (SELECT 1 FROM assets q
                              WHERE q.project_id = s.project_id
                                AND q.created_at > NOW()
                                    - make_interval(secs => %s))
            LIMIT 20
        """, (config.TRAY_RESCUE_AFTER_S,))
        targets = cur.fetchall()
    out = []
    for t in targets:
        pid, uid = t["project_id"], t["user_id"]
        with conn.cursor() as cur:
            # Re-check under the project lock: a real submit landing between
            # the scan and here must win, and this is the same lock that
            # route takes.
            cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE",
                        (pid,))
            cur.execute("""SELECT 1 FROM assets WHERE project_id = %s
                             AND kind = 'original' LIMIT 1""", (pid,))
            if cur.fetchone():
                continue
            cur.execute("""SELECT id, kind, duration_s, meta FROM assets
                           WHERE project_id = %s
                             AND COALESCE(meta->>'staged','') = 'true'
                           ORDER BY COALESCE((meta->>'tray_pos')::float, 1e9),
                                    id""", (pid,))
            tray = cur.fetchall()
            # Recheck after taking the same project lock as completion and
            # submission. A newly completed batch item must win this race.
            if any((a.get("meta") or {}).get("requires_submit") for a in tray):
                continue
            main_i = next((i for i, a in enumerate(tray)
                           if a["kind"] == "video_clip"), None)
            if main_i is None:
                continue
            visual_candidates = sum(
                1 for i, a in enumerate(tray)
                if i != main_i
                and a["kind"] in ("video_clip", "image_ref"))
            selection_pool = (visual_candidates
                              if visual_candidates
                              > schemas.MAX_TRAY_AUTOPLACE_VISUALS else 0)
            main_job = None
            for i, a in enumerate(tray):
                if i == main_i:
                    cur.execute(
                        """UPDATE assets SET kind = 'original',
                             meta = COALESCE(meta,'{}'::jsonb)
                                    - 'staged' - 'tray_pos'
                           WHERE id = %s AND kind = 'video_clip'
                             AND COALESCE(meta->>'staged','') = 'true'""",
                        (a["id"],))
                    if cur.rowcount != 1:
                        break
                    cur.execute(
                        """INSERT INTO video_jobs (project_id, user_id, type,
                                                   payload)
                           VALUES (%s, %s, 'index', %s) RETURNING id""",
                        (pid, uid, Json({"asset_id": a["id"],
                                       "selection_pool": selection_pool})))
                    main_job = cur.fetchone()["id"]
                    continue
                patch = {"staged": None}
                if a["kind"] in ("video_clip", "image_ref"):
                    patch["tray_place"] = {"order": i,
                                           "before_main": i < main_i,
                                           "duration_s": a["duration_s"]}
                cur.execute("""UPDATE assets
                               SET meta = COALESCE(meta,'{}'::jsonb) || %s
                               WHERE id = %s""", (Json(patch), a["id"]))
                if a["kind"] in ("video_clip", "music"):
                    cur.execute(
                        """INSERT INTO video_jobs (project_id, user_id, type,
                                                   payload)
                           VALUES (%s, %s, 'index', %s)""",
                        (pid, uid, Json({"asset_id": a["id"]})))
            if main_job is not None:
                out.append((pid, uid, tray[main_i]["id"], main_job))
    return out


def staged_assets(conn, project_id):
    """Uploads sitting in the staging tray — not yet submitted to the
    timeline. Ordered by the tray position the client last saved, then id."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s
                         AND COALESCE(meta->>'staged', '') = 'true'
                       ORDER BY COALESCE((meta->>'tray_pos')::float, 1e9),
                                id ASC""", (project_id,))
        return cur.fetchall()


def extracted_audio_asset(conn, project_id, source_key, source_sha=None,
                          stem=""):
    """The music asset previously extracted from THIS video, or None.

    Matched on the source's sha as well as its storage key: the studio mints a
    fresh object per upload, so a user who attaches the same file twice — which
    is exactly what someone does when the first attempt was refused — would
    otherwise pay the download + encode again for audio we already have.
    ``stem`` picks one separated side ('music' or 'voice', ticket #386);
    the default '' is the whole soundtrack, never a separated side.
    """
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s AND kind = 'music'
                         AND (meta->>'from_asset_key' = %s
                              OR (%s <> '' AND meta->>'from_sha256' = %s))
                         AND coalesce(meta->>'stem', '') = %s
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, source_key, source_sha or "",
                     source_sha or "", stem or ""))
        return cur.fetchone()


def any_asset_by_sha(conn, kind, sha256):
    with conn.cursor() as cur:
        # A proxy row marked playable_copy is the full-size stream copy of
        # a TS/FLV/AVI/MKV source (indexer._ensure_playable_copy, #1590),
        # never a 540p proxy to hand to another project.
        cur.execute("""SELECT * FROM assets
                       WHERE kind = %s AND sha256 = %s
                         AND NOT (COALESCE(meta, '{}'::jsonb)
                                  ? 'playable_copy')
                       ORDER BY id DESC LIMIT 1""", (kind, sha256))
        return cur.fetchone()


def project_asset_keys_by_sha(conn, project_id, sha256):
    """Storage aliases for identical bytes inside one project.

    The upload tray can legitimately register the same file as both the main
    ``original`` and a ``video_clip``.  A final that splices that clip should
    open the already-local original a second time, not download another 12 GB
    copy of identical bytes into executor scratch.
    """
    with conn.cursor() as cur:
        cur.execute("""SELECT storage_key FROM assets
                       WHERE project_id = %s AND sha256 = %s
                         AND storage_key IS NOT NULL""",
                    (project_id, sha256))
        return [r["storage_key"] for r in cur.fetchall()]


def latest_render_version(conn, project_id, variant):
    """EDL version of the newest render of this variant, or None — the
    baseline for round 81's verify plan: the render the user last SAW is the
    state a "what changed" claim must be written against."""
    with conn.cursor() as cur:
        cur.execute("""SELECT (meta->>'edl_version')::int AS v FROM assets
                       WHERE project_id = %s AND kind = 'render'
                         AND meta->>'variant' = %s
                       ORDER BY id DESC LIMIT 1""", (project_id, variant))
        row = cur.fetchone()
        return row["v"] if row else None


def latest_render_asset(conn, project_id, variant):
    """The newest render of this variant regardless of version — the stitch
    base (round 93): a preview built by re-encoding only what changed is
    spliced into whatever the user most recently watched."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s AND kind = 'render'
                         AND meta->>'variant' = %s
                       ORDER BY id DESC LIMIT 1""", (project_id, variant))
        return cur.fetchone()


def recent_complete_preview(conn, project_id, minutes):
    """The newest complete preview render of the project made in the last
    ``minutes`` (id, edl_version, duration_s, age_s), or None. Ticket #46:
    an MCP app re-rendered a 41-min lecture as a full draft 8 times in 3 h
    to adjust overlays a few seconds long."""
    with conn.cursor() as cur:
        cur.execute("""SELECT id, (meta->>'edl_version')::int AS edl_version,
                              duration_s,
                              EXTRACT(EPOCH FROM NOW() - created_at) AS age_s
                         FROM assets
                        WHERE project_id = %s AND kind = 'render'
                          AND meta->>'variant' = 'preview'
                          AND created_at >= NOW() - make_interval(mins => %s)
                        ORDER BY id DESC LIMIT 1""", (project_id, int(minutes)))
        return cur.fetchone()


def latest_render(conn, project_id, variant):
    """The newest render of a variant REGARDLESS of EDL version — what the
    project last actually produced. find_render_asset answers "is version N
    rendered"; this answers "is there anything to watch", which is the only
    question with a useful answer when the edit has moved on since."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM assets
                       WHERE project_id = %s AND kind = 'render'
                         AND meta->>'variant' = %s
                       ORDER BY id DESC LIMIT 1""", (project_id, variant))
        return cur.fetchone()


def superseded_renders(conn, project_id, variant, edl_version, keep_asset_id):
    """Render assets for this exact (project, variant, version) that an id
    newer than keep_asset_id has replaced.

    Renders used to live at one fixed key per version, so a re-render simply
    overwrote the bytes and storage stayed bounded. Unique-per-render keys
    (see renderer._render_stamp) fixed recovery but made every superseded
    object immortal — a slow, permanent R2 leak paid for monthly. Scoped to a
    single version so version HISTORY is never touched: the studio lets users
    pin and replay older versions, and those renders must survive.
    """
    with conn.cursor() as cur:
        cur.execute("""SELECT id, storage_key, meta FROM assets
                       WHERE project_id = %s AND kind = 'render'
                         AND meta->>'variant' = %s
                         AND (meta->>'edl_version')::int = %s
                         AND id < %s""",
                    (project_id, variant, int(edl_version), int(keep_asset_id)))
        return cur.fetchall()


def stale_preview_checks(conn, project_id, keep_asset_id, proof_set_id):
    """Older retries belonging to the same immutable logical proof set.

    Complete previews are timeline history and must survive. A preview_check
    is scratch evidence, but several editor/MCP calls may still be reviewing
    different proof sets concurrently. Project-wide pruning used to delete
    evidence another live call had not delivered yet. Only a retry of this
    exact proof set is replaceable here; legacy rows without a set id are
    retained rather than guessed away.
    """
    with conn.cursor() as cur:
        cur.execute("""SELECT id, storage_key, meta FROM assets
                       WHERE project_id = %s AND kind = 'render'
                         AND meta->>'variant' = 'preview_check'
                         AND meta->>'proof_set_id' = %s
                         AND id < %s""",
                    (project_id, str(proof_set_id), int(keep_asset_id)))
        return cur.fetchall()


def delete_assets(conn, asset_ids):
    if not asset_ids:
        return 0
    with conn.cursor() as cur:
        cur.execute("DELETE FROM assets WHERE id = ANY(%s)", (list(asset_ids),))
        return cur.rowcount


def publish_first_film_comparison(conn, project_id, asset_id, version):
    """Only the chosen, checked comparison becomes a browser preview."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets SET meta = meta || '{"variant":"preview"}'::jsonb
            WHERE id=%s AND project_id=%s AND kind='render'
              AND meta->>'variant'='comparison'
              AND (meta->>'edl_version')::int=%s
              AND jsonb_typeof(meta->'picture_qc')='object'
              AND jsonb_typeof(meta->'audio_qc')='object'
              AND %s=(SELECT max(version) FROM edls WHERE project_id=%s)
            RETURNING id""", (asset_id, project_id, version, version, project_id))
        return bool(cur.fetchone())


def carry_preview(conn, project_id, asset_id, version, storage_key):
    """The finished, checked preview of an identical earlier edit, on record
    for ``version`` under its own copy of the file. Returns the new row, or
    None when the two saved edits differ or the preview is not a complete one:
    the caller renders then."""
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO assets (project_id, kind, storage_key, bytes,
                                duration_s, width, height, fps, sha256, meta)
            SELECT a.project_id, a.kind, %s, a.bytes, a.duration_s, a.width,
                   a.height, a.fps, a.sha256,
                   a.meta || jsonb_build_object('edl_version', %s::int,
                                                'carried_from', a.id)
              FROM assets a
              JOIN edls was ON was.project_id = a.project_id
                           AND was.version = (a.meta->>'edl_version')::int
              JOIN edls now ON now.project_id = a.project_id
                           AND now.version = %s
             WHERE a.id = %s AND a.project_id = %s AND a.kind = 'render'
               AND a.meta->>'variant' = 'preview'
               AND a.meta->>'quality' = 'approval'
               AND jsonb_typeof(a.meta->'picture_qc') = 'object'
               AND jsonb_typeof(a.meta->'audio_qc') = 'object'
               AND was.json = now.json
            RETURNING *""", (storage_key, int(version), int(version),
                             int(asset_id), project_id))
        return cur.fetchone()


def update_asset_bytes(conn, asset_id, nbytes):
    """The object at the asset's key was replaced (a sound-only upload given
    a picture): record its real size, which streaming and capacity read."""
    with conn.cursor() as cur:
        cur.execute("UPDATE assets SET bytes = %s WHERE id = %s",
                    (int(nbytes), asset_id))


def update_asset_meta(conn, asset_id, patch):
    """Shallow-merge patch into assets.meta."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets
                       SET meta = COALESCE(meta, '{}'::jsonb) || %s::jsonb
                       WHERE id = %s""", (json.dumps(patch), asset_id))


def insert_asset(conn, project_id, kind, storage_key, *, bytes_=None,
                 duration_s=None, width=None, height=None, fps=None,
                 sha256=None, meta=None):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO assets (project_id, kind, storage_key, bytes,
                                duration_s, width, height, fps, sha256, meta)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (project_id, kind, storage_key, bytes_, duration_s, width, height,
              fps, sha256, Json(meta or {})))
        return cur.fetchone()["id"]


def repair_proxy_audio_on_arrival(conn, project_id, user_id, asset_id):
    """Whichever transaction finishes second (silent proxy index or full
    upload) queues one index of the original. The provisional edit can play."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets SET meta = meta || jsonb_build_object(
                         'proxy_audio_repair', CASE WHEN meta->>'upload_state'='ready'
                         THEN 'queued' ELSE 'waiting' END)
                       WHERE id=%s AND project_id=%s AND kind='original'
                         AND meta->>'source_has_audio' IS DISTINCT FROM 'false'
                         AND NOT (meta ? 'proxy_audio_repair')
                       RETURNING meta->>'proxy_audio_repair' AS state""", (asset_id, project_id))
        row = cur.fetchone()
    if row and row["state"] == "queued":
        return enqueue_job(conn, project_id, user_id, "index",
                           {"asset_id": asset_id, "reindex": True, "repair_proxy_audio": True})


def _enqueue_audio_replan(conn, project_id, user_id, asset_id, row):
    # Both callers hold the original asset lock until commit. Whichever job
    # finishes second sees the other's committed film or index.
    with conn.cursor() as cur:
        cur.execute("""SELECT prior.result FROM assets a JOIN indexes i ON i.video_sha256=a.sha256
                       JOIN video_jobs prior ON prior.project_id=a.project_id
                       WHERE a.id=%s AND jsonb_array_length(COALESCE(i.json->'words','[]'::jsonb))>0
                       AND prior.payload->>'first_cut'='true' AND prior.result->>'edl_version'=%s
                       AND (prior.result->'first_cut'->>'planned_with_audio') IS DISTINCT FROM 'true'
                       AND NOT EXISTS (SELECT 1 FROM video_jobs again WHERE again.project_id=a.project_id
                               AND again.payload->>'replan_version'=prior.result->>'edl_version')
                       AND NOT EXISTS (SELECT 1 FROM video_jobs j WHERE j.project_id=a.project_id
                         AND j.type='agent_turn' AND j.payload ? 'message_id')""",
                    (asset_id, str(row["version"])))
        previous = cur.fetchone()
        if previous:
            return enqueue_job(conn, project_id, user_id, "agent_turn",
                               {"first_cut": True, "trial_lane": True,
                                "replan_version": row["version"],
                                "previous_plan": (previous["result"] or {}).get("planning_state") or {}})


def refresh_original_preview(conn, project_id, user_id, asset_id):
    """Adopt an indexed original once, even if the index executor restarts."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets SET meta = meta || '{"proxy_audio_repair":"indexed"}'::jsonb
                        WHERE id=%s AND project_id=%s AND meta->>'proxy_audio_repair'='queued'
                        RETURNING id""", (asset_id, project_id))
        if cur.fetchone() is None:
            return
    row = latest_edl(conn, project_id)
    if row and row["version"] > 1:
        replan = _enqueue_audio_replan(conn, project_id, user_id, asset_id, row)
        if replan is not None:
            return replan
        return get_or_enqueue_preview_job(conn, project_id, user_id, {
            "source": "indexed_original", "quality": "approval", "audio_model_review": False,
            "edl_version": row["version"], "first_cut_original": True, "force": True,
            "render_dependency_key": f"landed_original:{asset_id}"})


def update_asset_probe(conn, asset_id, duration_s, width, height, fps, sha256):
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets
                       SET duration_s = %s, width = %s, height = %s,
                           fps = %s, sha256 = %s
                       WHERE id = %s""",
                    (duration_s, width, height, fps, sha256, asset_id))


def update_asset_measured(conn, asset_id, duration_s, width, height, fps):
    """What the probe measured, before the content hash is known. A large
    upload is hashed for many minutes beside its analysis; until this row had
    a duration, its deadline was a short clip's (#555, job 146676)."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets
                       SET duration_s = %s, width = COALESCE(%s, width),
                           height = COALESCE(%s, height),
                           fps = COALESCE(%s, fps)
                       WHERE id = %s""",
                    (duration_s, width, height, fps, asset_id))


def index_exists(conn, sha256):
    """Whether an index row exists, without shipping its 2-5 MB JSON."""
    if not sha256:
        return False
    with conn.cursor() as cur:
        cur.execute("SELECT 1 AS ok FROM indexes WHERE video_sha256 = %s",
                    (sha256,))
        return cur.fetchone() is not None


def live_index_job(conn, project_id, asset_id=None):
    """The newest queued/running analysis job for a project, or None.

    ``asset_id`` narrows to the main video's own analysis: the index lane
    also carries perception jobs for uploaded clips and music, which do not
    make the main video renderable. A queued row must still have attempts
    left; a running row counts regardless of heartbeat because the reaper,
    not this reader, decides when a silent run is dead.
    """
    asset_where = ""
    params = [project_id, config.MAX_ATTEMPTS_MEDIA]
    if asset_id is not None:
        asset_where = " AND payload->>'asset_id' = %s"
        params.append(str(asset_id))
    with conn.cursor() as cur:
        cur.execute(f"""SELECT id, state, progress FROM video_jobs
                        WHERE project_id = %s AND type = 'index'
                          AND COALESCE(payload->>'proxy_only', '') <> 'true'
                          AND (state = 'running'
                               OR (state = 'queued' AND attempts < %s))
                          {asset_where}
                        ORDER BY id DESC LIMIT 1""", tuple(params))
        return cur.fetchone()


def enqueue_asset_index(conn, project_id, user_id, asset_id):
    """The live analysis job of one asset, started if there is none. The
    asset's row lock makes two reads of the same clip start one job."""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM assets WHERE id = %s AND project_id = %s "
                    "FOR UPDATE", (asset_id, project_id))
        if not cur.fetchone():
            return None
        live = live_index_job(conn, project_id, asset_id)
        if live:
            return live["id"]
    return enqueue_job(conn, project_id, user_id, "index",
                       {"asset_id": asset_id})


def last_index_failure(conn, project_id, asset_id):
    """The error of this asset's newest analysis job when that job failed."""
    with conn.cursor() as cur:
        cur.execute("""SELECT state, error FROM video_jobs
                       WHERE project_id = %s AND type = 'index'
                         AND COALESCE(payload->>'proxy_only', '') <> 'true'
                         AND payload->>'asset_id' = %s
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, str(asset_id)))
        row = cur.fetchone()
    if row and row["state"] == "failed":
        return row["error"] or "unknown error"
    return None


def upsert_index(conn, project_id, sha256, index_json):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO indexes (project_id, video_sha256, json,
                                 pipeline_version)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (video_sha256)
            DO UPDATE SET json = EXCLUDED.json,
                          pipeline_version = EXCLUDED.pipeline_version
        """, (project_id, sha256, Json(index_json),
              config.PIPELINE_VERSION))


def set_index_storyboard(conn, sha256, storyboard, warning=None):
    """Merge ONLY the visual storyboard (and its warning, when it failed) into
    an index row that is already live (indexer.storyboard_after_ready): the
    First cut is reading the row by then, so nothing else in it is replaced."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE indexes
               SET json = jsonb_set(
                       CASE WHEN %s::text IS NULL THEN json::jsonb
                            ELSE jsonb_set(json::jsonb, '{warnings}',
                                 COALESCE(json::jsonb->'warnings', '[]'::jsonb)
                                 || to_jsonb(%s::text))
                       END,
                       '{visual_storyboard}', %s::jsonb)
                       || '{"visual_storyboard_pending": false}'::jsonb
             WHERE video_sha256 = %s
        """, (warning, warning, Json(storyboard), sha256))
        return cur.rowcount


def set_index_perception(conn, sha256, perception_json, pipeline_version):
    """Merge ONLY the perception sidecar into an index row, atomically.

    Deliberately not upsert_index: the sidecar is computed over a
    minutes-long analysis window, and writing the whole row back would
    (a) clobber any transcript edit or re-index that landed meanwhile and
    (b) re-stamp pipeline_version, laundering a stale index as current and
    cancelling the backend's self-heal re-index. The single-statement
    jsonb_set touches nothing but the 'perception' key, and the
    pipeline_version guard makes this a silent no-op if a re-index replaced
    the row mid-analysis — the sidecar then simply recomputes next call."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE indexes
            SET json = jsonb_set(json, '{perception}', %s::jsonb)
            WHERE video_sha256 = %s AND pipeline_version = %s
        """, (json.dumps(perception_json), sha256, pipeline_version))


def set_index_spatial(conn, sha256, spatial_json, pipeline_version):
    """Merge only the spatial sidecar; see set_index_perception's race rule."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE indexes
            SET json = jsonb_set(json, '{spatial}', %s::jsonb)
            WHERE video_sha256 = %s AND pipeline_version = %s
        """, (json.dumps(spatial_json), sha256, pipeline_version))


def set_index_source_layout(conn, sha256, layout_json, pipeline_version):
    """Merge only the source-layout sidecar; see set_index_perception's
    race rule."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE indexes
            SET json = jsonb_set(json, '{source_layout}', %s::jsonb)
            WHERE video_sha256 = %s AND pipeline_version = %s
        """, (json.dumps(layout_json), sha256, pipeline_version))


def set_index_motion(conn, sha256, motion_json, pipeline_version):
    """Merge only the motion sidecar; see set_index_perception's race rule."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE indexes
            SET json = jsonb_set(json, '{motion}', %s::jsonb)
            WHERE video_sha256 = %s AND pipeline_version = %s
        """, (json.dumps(motion_json), sha256, pipeline_version))


_EDL_WRITE_GEN = {}
_EDL_WRITE_GEN_LOCK = threading.Lock()


def edl_write_generation(project_id):
    """In-process counter of EDL inserts for one project.

    A call-scoped EDL cache (agent_tools.ToolContext.latest_edl) compares it
    to decide whether this process has written a newer version since the
    cached read. Writers in OTHER processes are not visible here; the cache
    is therefore only enabled for the few seconds of one MCP tool call, and
    insert_edl's before_version check still refuses a stale-based write."""
    with _EDL_WRITE_GEN_LOCK:
        return _EDL_WRITE_GEN.get(int(project_id), 0)


def _bump_edl_write_generation(project_id):
    with _EDL_WRITE_GEN_LOCK:
        key = int(project_id)
        _EDL_WRITE_GEN[key] = _EDL_WRITE_GEN.get(key, 0) + 1


def get_edl_version(conn, project_id, version):
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM edls
                       WHERE project_id = %s AND version = %s""",
                    (project_id, version))
        return cur.fetchone()


def previous_edl_version(conn, project_id, before_version):
    """Newest immutable EDL before ``before_version`` for delta proofs."""
    with conn.cursor() as cur:
        cur.execute("""SELECT * FROM edls
                       WHERE project_id = %s AND version < %s
                       ORDER BY version DESC LIMIT 1""",
                    (project_id, int(before_version)))
        return cur.fetchone()


def insert_edl(conn, project_id, edl_json, created_by, job_id=None,
               mutation_tool=None, before_version=None, total_claims=None):
    """Append one immutable EDL version and its queue-job mutation receipt.

    The receipt is written in the *same transaction* as the EDL. That makes
    an MCP failure after the creative write recoverable: the public transport
    can distinguish "the edit committed but its reply failed" from "nothing
    changed" without guessing from a later project version another call may
    have created.
    """
    # Any EDL row cached by this process before this write is now suspect.
    _bump_edl_write_generation(project_id)
    with conn.cursor() as cur:
        # The API batch writer takes this same lock. A worker that read an
        # older document must not silently overwrite a newer manual/MCP edit.
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (project_id,))
        if job_id is not None and total_claims is not None:
            cur.execute("""SELECT id FROM video_jobs WHERE id = %s
                           AND state = 'running' AND total_claims = %s
                           FOR UPDATE""", (job_id, total_claims))
            if cur.fetchone() is None:
                raise JobLeaseLost("Execution lease ended before timeline write")
        if before_version is not None:
            cur.execute("SELECT MAX(version) AS version FROM edls WHERE project_id=%s", (project_id,))
            current = (cur.fetchone() or {}).get("version")
            if current != before_version:
                raise ValueError(f"Edit version changed from {before_version} to {current}; read the current edit before retrying.")
        cur.execute("""
            INSERT INTO edls (project_id, version, json, created_by)
            VALUES (%s,
                    (SELECT COALESCE(MAX(version), 0) + 1 FROM edls
                     WHERE project_id = %s),
                    %s, %s)
            RETURNING version
        """, (project_id, project_id, Json(edl_json), created_by))
        version = cur.fetchone()["version"]
        if job_id is not None:
            cur.execute("""SELECT payload->'mutation_receipt' AS receipt
                           FROM video_jobs WHERE id = %s FOR UPDATE""",
                        (int(job_id),))
            row = cur.fetchone() or {}
            existing = dict(row.get("receipt") or {})
            original_before = (existing.get("before_version")
                               if existing.get("before_version") is not None
                               else before_version)
            receipt = {
                "job_id": int(job_id),
                "before_version": (int(original_before)
                                   if original_before is not None else None),
                "after_version": int(version),
                "tool": str(mutation_tool or existing.get("tool")
                            or "unknown"),
                "committed": True,
            }
            cur.execute("""UPDATE video_jobs
                           SET payload = jsonb_set(
                               COALESCE(payload, '{}'::jsonb),
                               '{mutation_receipt}', %s, true),
                               updated_at = NOW()
                           WHERE id = %s""",
                        (Json(receipt), int(job_id)))
        return version


def edl_lineage(conn, project_id, limit=24):
    """The EDL versions edit_provenance needs, oldest first ({version, created_by, json}), and the
    agent turns' mutation receipts that say which job wrote which versions ({id, first_cut,
    before_version, after_version}): what edit_provenance reads to tell the upload, the automatic
    first cut, earlier requests and this turn apart.

    The versions are the newest ``limit`` together with the boundaries every attribution diffs
    against: the lowest version (the upload), the automatic first cut's before and after versions,
    and the before version of the request the newest window starts inside. A long project's first
    cut (p5711: 44 versions, first cut v2-v20) is then read as the first cut's, never diffed against
    the whole upload and credited to a later request; whatever lies between those rows is a
    contiguous span edit_provenance names from the receipts."""
    with conn.cursor() as cur:
        cur.execute("""SELECT id,
                              COALESCE(payload->>'first_cut', '') NOT IN ('', 'false') AS first_cut,
                              (payload->'mutation_receipt'->>'before_version')::int AS before_version,
                              (payload->'mutation_receipt'->>'after_version')::int AS after_version
                       FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND payload ? 'mutation_receipt'
                       ORDER BY id""", (project_id,))
        jobs = cur.fetchall()
        cur.execute("""SELECT MIN(version) AS low, MAX(version) AS high FROM edls
                       WHERE project_id = %s""", (project_id,))
        bounds = cur.fetchone() or {}
        low = bounds.get("low") if isinstance(bounds, dict) else (bounds[0] if bounds else None)
        high = bounds.get("high") if isinstance(bounds, dict) else (bounds[1] if bounds else None)
        if low is None or high is None:
            return [], jobs
        window_from = max(int(low), int(high) - int(limit) + 1)
        wanted = lineage_boundaries(jobs, int(low), window_from)
        cur.execute("""SELECT version, created_by, json FROM edls
                       WHERE project_id = %s AND (version >= %s OR version = ANY(%s))
                       ORDER BY version""", (project_id, window_from, sorted(wanted)))
        rows = cur.fetchall()
    return rows, jobs


def lineage_boundaries(jobs, low, window_from):
    """The versions older than the newest window that edl_lineage loads: the lowest version, the
    automatic first cut's before and after versions, and the before version of each request that
    the window starts inside."""
    wanted = {int(low)}
    for job in jobs or []:
        try:
            lo = int((job.get("before_version") if isinstance(job, dict) else job[2]) or 0)
            hi = int((job.get("after_version") if isinstance(job, dict) else job[3]) or 0)
            first = bool(job.get("first_cut") if isinstance(job, dict) else job[1])
        except (TypeError, ValueError, IndexError):
            continue
        if first:
            wanted.update(v for v in (lo, hi) if v >= low)
        elif lo < window_from <= hi and lo >= low:
            wanted.add(lo)
    return {v for v in wanted if v < window_from}


def edl_history(conn, project_id, limit=8):
    with conn.cursor() as cur:
        cur.execute("""SELECT version, created_by, created_at FROM edls
                       WHERE project_id = %s ORDER BY version DESC LIMIT %s""",
                    (project_id, limit))
        return cur.fetchall()


LLM_PAYLOAD_CAP = 200_000     # bytes of JSON per side, then truncated marker


def _capped_payload(obj, *, preserve_usage=False):
    """Redact secrets and cap the stored JSON. The cap keeps llm_calls
    readable in the admin inspector without ever dropping a call."""
    s = json.dumps(obj, ensure_ascii=False, default=str)
    if config.OPENAI_API_KEY:
        s = s.replace(config.OPENAI_API_KEY, "[REDACTED]")
    if config._OPENAI_ENV_KEY:
        s = s.replace(config._OPENAI_ENV_KEY, "[REDACTED]")
    if config.IMAGE_API_KEY:
        s = s.replace(config.IMAGE_API_KEY, "[REDACTED]")
    if config.VISION_API_KEY:
        s = s.replace(config.VISION_API_KEY, "[REDACTED]")
    if getattr(config, "ANTHROPIC_API_KEY", ""):
        s = s.replace(config.ANTHROPIC_API_KEY, "[REDACTED]")
    if len(s) > LLM_PAYLOAD_CAP:
        capped = {"_truncated": True, "_original_bytes": len(s),
                  "_prefix": s[:LLM_PAYLOAD_CAP] + "…[truncated]"}
        if preserve_usage and isinstance(obj, dict):
            # The inspector can truncate an answer; the billing and cache
            # queries still need the provider counters as numeric JSON fields.
            safe = json.loads(s)
            for name in ("cached_in", "uncached_in", "cache_write_in", "cache_write_total_in",
                         "cache_write_1h_in", "cache_write_12h_in", "provider_cost_usd",
                         "credit_cost_usd", "reasoning_out", "audio_in", "audio_out"):
                if isinstance(safe.get(name), (int, float)):
                    capped[name] = safe[name]
            for name in ("provider", "cost_basis", "credit_price_model", "service_tier"):
                if isinstance(safe.get(name), str):
                    capped[name] = safe[name][:96]
            cache = safe.get("prompt_cache")
            if isinstance(cache, dict):
                capped["prompt_cache"] = {k: cache[k] for k in
                    ("version", "key", "model", "provider_model", "policy", "cache_read_reported",
                     "cached_tokens", "tools_sha", "system_sha")
                    if isinstance(cache.get(k), (int, float, str)) and len(str(cache[k])) <= 128}
        return capped
    return json.loads(s)


class PermanentJobError(RuntimeError):
    """A job failure no retry can change — the input itself is the reason
    (a 23s video asked for shorts, a silent video asked for speech cuts).
    run_job fails these immediately instead of burning the retry budget:
    jobs 3988/3989 each ran the same no-speech shorts_plan three times and
    then told the user to press the button again."""


class JobLeaseLost(RuntimeError):
    """This physical run was replaced; continuing would bill for no result."""


class RemoteExecutionUnconfirmed(RuntimeError):
    """Provider launch never acquired its durable call-id ownership row."""


class PrerequisitePending(RuntimeError):
    """The job's input is not ready YET (e.g. the source is still being
    analyzed). Not a failure: the dispatcher returns the row to the queue
    without spending an attempt, and the claim gate holds it until the work
    it waits on is no longer live. Customer previews (61819-61825) were
    instead classified 'unknown', retried within seconds while analysis
    takes minutes, and failed."""

    def __init__(self, message, *, retry_after_s=None, waiting_on=None):
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.waiting_on = waiting_on or {}


def recent_llm_tokens(conn, seconds=60):
    """Total tokens the whole fleet pushed through the model provider in the
    last `seconds`. The provider's TPM ceiling is org-wide, so a turn about
    to open a ~50K-token first call can check the shared burn instead of
    walking into a 429 (Aug 9 16:39: 375K tokens/min against a 200K limit)."""
    with conn.cursor() as cur:
        cur.execute("""SELECT COALESCE(SUM(COALESCE(prompt_tokens, 0)
                                           + COALESCE(completion_tokens, 0)), 0)
                       FROM llm_calls
                       WHERE created_at > NOW() - make_interval(secs => %s)""",
                    (seconds,))
        row = cur.fetchone()
        return int(list(row.values())[0] if isinstance(row, dict) else row[0])


def reserve_llm_tokens(conn, estimated_tokens, soft_cap, window_s=60,
                       reservation_id=None):
    """Atomically reserve org-wide TPM capacity before an agent call.

    Completed-call telemetry arrives too late to prevent two workers from
    starting large prompts together. A tiny rolling ledger in ``app_kv`` plus
    a transaction advisory lock makes admission fleet-wide without a schema
    migration. Returns seconds to wait; zero means the reservation is held.
    """
    estimate = max(1, min(int(estimated_tokens), int(soft_cap)))
    now = time.time()
    key = "agent_tpm_reservations_v1"
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (841731, 1))
        cur.execute("SELECT to_regclass('public.app_kv') AS t")
        table = cur.fetchone()
        table = table.get("t") if isinstance(table, dict) else table[0]
        if not table:
            return 0.0
        cur.execute("SELECT value FROM app_kv WHERE key = %s FOR UPDATE",
                    (key,))
        row = cur.fetchone()
        raw = (row.get("value") if isinstance(row, dict) else row[0]) \
            if row else None
        try:
            reservations = json.loads(raw or "[]")
            if not isinstance(reservations, list):
                reservations = []
        except (TypeError, ValueError):
            reservations = []
        cutoff = now - max(1, int(window_s))
        live = []
        for item in reservations:
            try:
                ts, tokens = float(item[0]), int(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if ts > cutoff and tokens > 0:
                live.append([ts, tokens]
                            + ([str(item[2])] if len(item) > 2 and item[2]
                               else []))
        used = sum(item[1] for item in live)
        if live and used + estimate > int(soft_cap):
            return max(0.25, live[0][0] + window_s - now)
        live.append([now, estimate]
                    + ([str(reservation_id)] if reservation_id else []))
        value = json.dumps(live, separators=(",", ":"))
        cur.execute("""INSERT INTO app_kv (key, value, updated_at)
                       VALUES (%s, %s, NOW())
                       ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value, updated_at = NOW()""",
                    (key, value))
        return 0.0


def reconcile_llm_tokens(conn, reservation_id, actual_tokens, window_s=60):
    """Replace one accepted TPM estimate with provider-reported usage.

    Without reconciliation, a 13K-token tool dispatch occupied 24K of the
    shared minute ledger for its full 60 seconds. Repeated calls from one turn
    could therefore starve a waiting large-source user's first call even while
    the provider still had real capacity. Unknown/expired ids fail open.
    """
    if not reservation_id:
        return False
    now = time.time()
    key = "agent_tpm_reservations_v1"
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (841731, 1))
        cur.execute("SELECT to_regclass('public.app_kv') AS t")
        table = cur.fetchone()
        table = table.get("t") if isinstance(table, dict) else table[0]
        if not table:
            return False
        cur.execute("SELECT value FROM app_kv WHERE key = %s FOR UPDATE",
                    (key,))
        row = cur.fetchone()
        raw = (row.get("value") if isinstance(row, dict) else row[0]) \
            if row else None
        try:
            reservations = json.loads(raw or "[]")
            if not isinstance(reservations, list):
                reservations = []
        except (TypeError, ValueError):
            reservations = []
        cutoff = now - max(1, int(window_s))
        changed = False
        live = []
        for item in reservations:
            try:
                ts, tokens = float(item[0]), int(item[1])
                rid = str(item[2]) if len(item) > 2 and item[2] else None
            except (TypeError, ValueError, IndexError):
                continue
            if ts <= cutoff or tokens <= 0:
                continue
            if rid == str(reservation_id):
                tokens = max(1, int(actual_tokens))
                changed = True
            live.append([ts, tokens] + ([rid] if rid else []))
        if not changed:
            return False
        value = json.dumps(live, separators=(",", ":"))
        cur.execute("""INSERT INTO app_kv (key, value, updated_at)
                       VALUES (%s, %s, NOW())
                       ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value, updated_at = NOW()""",
                    (key, value))
        return True


def insert_llm_call(conn, project_id, job_id, purpose, model, request,
                    response, prompt_tokens=None, completion_tokens=None):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO llm_calls (project_id, job_id, purpose, model,
                                   request, response, prompt_tokens,
                                   completion_tokens)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        """, (project_id, job_id, purpose[:32], model,
              Json(_capped_payload(request)),
              Json(_capped_payload(response, preserve_usage=True) if response is not None else None),
              prompt_tokens, completion_tokens))


def add_job_failure_message(conn, session_id, content, job_id,
                            error_kind="job_failed", index_asset_id=None):
    """Insert one user-facing failure note for a terminal queue job.

    Job completion and chat notification necessarily use separate transactions:
    the queue row belongs to the executor lease, while project lookup and chat
    are best-effort UX. A worker crash between them must be repairable without a
    later reaper producing duplicate apologies. The transaction-scoped advisory
    lock makes the NOT EXISTS check safe across dispatcher and guardian threads.

    `index_asset_id` makes the note one per failed UPLOAD ANALYSIS rather than
    one per job. The studio's self-heal re-runs a failed index on the next
    state poll (up to twice per 6 h), so one upload that cannot be analyzed
    produced three identical apologies within 20 seconds (project 4746, jobs
    108884-108886, a customer who had paid two minutes earlier). A note that
    already told this chat the same thing about an index job of the same
    asset covers every retry of it; a retry that fails for a different
    reason (one the customer can act on) still says so, once.
    """
    job_id = int(job_id)
    error_kind = (str(error_kind or "job_failed")
                  if error_kind in ("job_failed", "job_died")
                  else "job_failed")
    meta = {"error": error_kind, "job": job_id}
    if index_asset_id is not None:
        asset = str(int(index_asset_id))
        with conn.cursor() as cur:
            cur.execute("""WITH locked AS (
                             SELECT pg_advisory_xact_lock(
                               hashtextextended(
                                 'index-failure-message:' || %s || ':' || %s,
                                 0))
                           )
                           INSERT INTO chat_messages
                             (session_id, role, content, meta)
                           SELECT %s, 'assistant', %s, %s
                             FROM locked
                            WHERE NOT EXISTS (
                              SELECT 1 FROM chat_messages existing
                               WHERE existing.session_id = %s
                                 AND existing.role = 'assistant'
                                 AND existing.meta->>'error'
                                     IN ('job_failed', 'job_died')
                                 AND existing.meta->>'job' = %s)
                              AND NOT EXISTS (
                              SELECT 1 FROM chat_messages existing
                                JOIN video_jobs sibling
                                  ON sibling.id = CASE
                                     WHEN existing.meta->>'job' ~ '^[0-9]+$'
                                     THEN (existing.meta->>'job')::bigint END
                               WHERE existing.session_id = %s
                                 AND existing.role = 'assistant'
                                 AND existing.meta->>'error'
                                     IN ('job_failed', 'job_died')
                                 AND existing.content = %s
                                 AND sibling.type = 'index'
                                 AND sibling.payload->>'asset_id' = %s)
                           RETURNING id""",
                        (str(session_id), asset, session_id, content,
                         Json(meta), session_id, str(job_id), session_id,
                         content, asset))
            row = cur.fetchone()
            return row["id"] if row else None
    with conn.cursor() as cur:
        cur.execute("""WITH locked AS (
                         SELECT pg_advisory_xact_lock(
                           hashtextextended('job-failure-message:' || %s, 0))
                       )
                       INSERT INTO chat_messages
                         (session_id, role, content, meta)
                       SELECT %s, 'assistant', %s, %s
                         FROM locked
                        WHERE NOT EXISTS (
                          SELECT 1 FROM chat_messages existing
                           WHERE existing.session_id = %s
                             AND existing.role = 'assistant'
                             AND existing.meta->>'error'
                                 IN ('job_failed', 'job_died')
                             AND existing.meta->>'job' = %s)
                       RETURNING id""",
                    (str(job_id), session_id, content, Json(meta),
                     session_id, str(job_id)))
        row = cur.fetchone()
        return row["id"] if row else None


def unnotified_terminal_failures(conn, limit=100):
    """Recent terminal failures whose user-facing note was crash-interrupted.

    Agent turns normally write their own reply before raising. The only
    dispatcher-owned agent note is a provider-capacity failure that prevented
    the agent from launching. Never backfill it after a newer user request: a
    stale apology arriving in the middle of a later edit is worse than silence.
    Other listed job types always use the dispatcher notification path.
    """
    limit = max(1, min(500, int(limit or 100)))
    with conn.cursor() as cur:
        cur.execute("""SELECT j.*
                         FROM video_jobs j
                         JOIN projects p ON p.id = j.project_id
                        WHERE j.state = 'failed'
                          AND j.updated_at >= NOW() - INTERVAL '24 hours'
                          AND p.chat_session_id IS NOT NULL
                          AND COALESCE(j.payload->>'proxy_only', '') <> 'true'
                          AND (
                            j.type IN ('final', 'index', 'shorts_plan')
                            OR (j.type = 'preview' AND (
                              COALESCE((j.payload->>'force')::boolean, false)
                              OR j.payload->>'source' = 'user_edit'))
                            OR (j.type = 'agent_turn' AND (
                              j.error ILIKE '%%shard is busy%%'
                              OR j.error ILIKE '%%capacity busy%%')))
                          AND NOT EXISTS (
                            SELECT 1 FROM chat_messages notified
                             WHERE notified.session_id = p.chat_session_id
                               AND notified.role = 'assistant'
                               AND notified.meta->>'error'
                                   IN ('job_failed', 'job_died')
                               AND notified.meta->>'job' = j.id::text)
                          AND (j.type <> 'index' OR NOT EXISTS (
                            -- One note per failed upload analysis: a retry
                            -- of an asset whose failure was already told is
                            -- not owed a second apology (add_job_failure_message).
                            SELECT 1 FROM chat_messages sibling_note
                              JOIN video_jobs sibling
                                ON sibling.id = CASE
                                   WHEN sibling_note.meta->>'job' ~ '^[0-9]+$'
                                   THEN (sibling_note.meta->>'job')::bigint END
                             WHERE sibling_note.session_id = p.chat_session_id
                               AND sibling_note.role = 'assistant'
                               AND sibling_note.meta->>'error'
                                   IN ('job_failed', 'job_died')
                               AND sibling.type = 'index'
                               AND sibling.payload->>'asset_id'
                                   = j.payload->>'asset_id'))
                          AND (j.type <> 'shorts_plan' OR NOT EXISTS (
                            SELECT 1 FROM video_jobs newer_agent
                             WHERE newer_agent.project_id = j.project_id
                               AND newer_agent.type = 'agent_turn'
                               AND newer_agent.id > j.id))
                          AND (j.type <> 'agent_turn' OR (
                            j.payload->>'message_id' ~ '^[0-9]+$'
                            AND EXISTS (
                              SELECT 1 FROM chat_messages prompt
                               WHERE prompt.id =
                                     (j.payload->>'message_id')::bigint
                                 AND prompt.session_id = p.chat_session_id
                                 AND prompt.role = 'user')
                            AND NOT EXISTS (
                              SELECT 1 FROM chat_messages newer
                               WHERE newer.session_id = p.chat_session_id
                                 AND newer.role = 'user'
                                 AND newer.id >
                                     (j.payload->>'message_id')::bigint)
                            AND NOT EXISTS (
                              SELECT 1 FROM chat_messages answered
                               WHERE answered.session_id = p.chat_session_id
                                 AND answered.role = 'assistant'
                                 AND answered.id >
                                     (j.payload->>'message_id')::bigint)))
                        ORDER BY j.updated_at, j.id
                        LIMIT %s""", (limit,))
        return cur.fetchall()


def latest_creative_blueprint(conn, session_id):
    """Newest durable director blueprint recorded in this project's chat.

    Blueprints ride activity metadata instead of a new mutable project table:
    chat_messages is already append-only, project-scoped through session_id,
    and gives us an audit trail of every legitimate change of direction.
    """
    with conn.cursor() as cur:
        cur.execute("""SELECT meta->'creative_blueprint' AS blueprint
                       FROM chat_messages
                       WHERE session_id = %s
                         AND meta ? 'creative_blueprint'
                       ORDER BY id DESC LIMIT 1""", (session_id,))
        row = cur.fetchone()
        return row.get("blueprint") if row else None


def editorial_preference_rows(conn, user_id, family, limit=120):
    """Same-account, same-family stable decision outcomes for taste memory.

    The model-facing reducer never receives chat text, URLs or candidate ids.
    Export is bounded to the assistant message's own response window so a
    later unrelated download cannot bless an earlier treatment.
    """
    limit = min(200, max(1, int(limit or 120)))
    with conn.cursor() as cur:
        cur.execute("""SELECT base.feedback, base.decisions, base.profile,
                         EXISTS (
                           SELECT 1 FROM client_events ce
                           WHERE ce.project_id = base.project_id
                             AND ce.kind = 'download_triggered'
                             AND ce.created_at >= base.created_at
                             AND ce.created_at < LEAST(
                               base.created_at + INTERVAL '24 hours',
                               COALESCE((
                                 SELECT MIN(nu.created_at)
                                 FROM chat_messages nu
                                 WHERE nu.session_id = base.session_id
                                   AND nu.role = 'user' AND nu.id > base.id
                               ), base.created_at + INTERVAL '24 hours'))
                         ) AS exported_after
                       FROM (
                         SELECT cm.id, cm.session_id, cm.created_at,
                                p.id AS project_id,
                                cm.meta->>'feedback' AS feedback,
                                cm.meta->'editing_metrics'->
                                  'editorial_decisions' AS decisions,
                                cm.meta->'editing_metrics'->
                                  'treatment_profile' AS profile
                         FROM chat_messages cm
                         JOIN projects p
                           ON p.chat_session_id = cm.session_id
                         WHERE p.user_id = %s
                           AND cm.role = 'assistant'
                           AND cm.created_at > NOW() - INTERVAL '180 days'
                           AND cm.meta->'editing_metrics'->>
                                 'editorial_family' = %s
                           AND cm.meta->'editing_metrics' ?
                                 'editorial_decisions'
                         ORDER BY cm.id DESC LIMIT %s
                       ) base
                       ORDER BY base.id DESC""",
                    (user_id, str(family), limit))
        return cur.fetchall()


def record_client_event(conn, user_id, project_id, kind, detail=None,
                        asset_id=None):
    """Server-authoritative funnel event emitted by the worker.

    The backend validates browser-authored events. Worker events already come
    from a leased project/job, so this deliberately stays a small INSERT and
    lets the caller treat observability as best effort.
    """
    with conn.cursor() as cur:
        payload = dict(detail or {})
        payload["origin"] = "worker"
        cur.execute("""INSERT INTO client_events
                           (user_id, project_id, kind, asset_id, detail)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (user_id, project_id, str(kind)[:40], asset_id,
                     Json(payload)))


def mark_subscribe_gate_qualified(conn, user_id, job_id):
    """Durably mark that an account completed its free real edit.

    ``project_id`` is intentionally NULL: deleting a project must not refund
    the account-level free edit.  The NOT EXISTS check keeps this compatible
    before migration 019 is applied; its partial unique index closes the
    concurrent-insert race during and after rolling deploys.
    """
    with conn.cursor() as cur:
        # Same row lock as every message/auto-resume decision. The marker and
        # the next enqueue therefore have a real before/after order even when
        # they happen on different projects and different services.
        cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE",
                    (int(user_id),))
        if not cur.fetchone():
            return False
        cur.execute("""INSERT INTO client_events
                            (user_id, project_id, kind, detail)
                       SELECT %s, NULL, 'subscribe_gate_qualified', %s
                       WHERE NOT EXISTS (
                           SELECT 1 FROM client_events
                            WHERE user_id = %s
                              AND kind = 'subscribe_gate_qualified')
                       ON CONFLICT DO NOTHING""",
                    (user_id, Json({"origin": "worker",
                                    "source_job_id": job_id}), user_id))
        return bool(cur.rowcount)


def subscribe_gate_applies(conn, user_id):
    """Return whether an unsubscribed account must stop at the wall.

    There is no free first edit. The HTTP message/Shorts routes check this
    before accepting new work. An upload-time prompt can be accepted before
    index; the worker re-checks immediately before enqueueing that saved
    prompt so a free account cannot auto-run after analysis.
    """
    with conn.cursor() as cur:
        # Lock in a separate statement *before* reading the marker. A single
        # SELECT ... EXISTS(...) FOR UPDATE may evaluate the subquery against
        # its old statement snapshot before it waits on a concurrent writer.
        cur.execute("""SELECT is_subscribed, email FROM users
                        WHERE id = %s FOR UPDATE""", (int(user_id),))
        user = cur.fetchone()
        if not user or user.get("is_subscribed"):
            return False
        if (user.get("email") or "").lower() == "thevalmera@gmail.com":
            return False
        return True


def mark_message_context_only(conn, message_id, reading=None):
    """A message typed during analysis that asks for no edit: kept in the chat as context, never replayed as a
    brief (pending_user_message skips it). ``reading`` is the model's short reason, kept for the record."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE chat_messages
                          SET meta = COALESCE(meta, '{}'::jsonb)
                                     || jsonb_build_object('context_only', TRUE, 'context_reading', %s::text)
                        WHERE id = %s AND role = 'user'""",
                    (str(reading or "")[:200], int(message_id)))
        return bool(cur.rowcount)


def mark_message_subscribe_gated(conn, message_id):
    """Retire one saved upload-time prompt without pretending it ran.

    ``pending_user_message`` deliberately ignores this marker.  The user can
    send the text again once subscribed, but a re-index or worker retry cannot
    silently auto-run the blocked request merely because cards were shown.
    """
    with conn.cursor() as cur:
        cur.execute("""UPDATE chat_messages
                          SET meta = COALESCE(meta, '{}'::jsonb)
                                     || jsonb_build_object(
                                          'subscribe_gated', TRUE)
                        WHERE id = %s AND role = 'user'""",
                    (int(message_id),))
        return bool(cur.rowcount)


def resolve_pending_auto_resume(conn, project_id, session_id, user_id,
                                message_id, payload=None):
    """Gate-or-enqueue one saved upload brief in a single transaction.

    Lock order is account then message. Qualification writers and checkout
    updates also lock the account row, so a cross-project completion or plan
    activation cannot land in the gap between eligibility lookup and enqueue.
    The message lock/idempotency probe prevents two index retries from queuing
    the same brief.
    """
    gated = subscribe_gate_applies(conn, user_id)  # locks the account row
    with conn.cursor() as cur:
        cur.execute("""SELECT m.id FROM chat_messages m
                        WHERE m.id = %s AND m.session_id = %s
                          AND m.role = 'user'
                          AND COALESCE(m.meta->>'subscribe_gated', 'false')
                                <> 'true'
                          AND NOT EXISTS (
                              SELECT 1 FROM video_jobs j
                               WHERE j.project_id = %s
                                 AND j.type = 'agent_turn'
                                 AND j.payload->>'message_id' = m.id::text)
                          AND NOT EXISTS (
                              SELECT 1 FROM video_jobs j
                               WHERE j.project_id = %s
                                 AND j.type = 'agent_turn'
                                 AND j.payload->>'message_id' ~ '^[0-9]+$'
                                 AND (j.payload->>'message_id')::bigint > m.id)
                        FOR UPDATE OF m""",
                    (int(message_id), session_id, int(project_id),
                     int(project_id)))
        if not cur.fetchone():
            return {"state": "consumed", "job_id": None}

    state, lane = saved_request_admission(conn, project_id, user_id, gated)
    if state == "gated":
        mark_message_subscribe_gated(conn, message_id)
        return {"state": "gated", "job_id": None}
    if state == "no_credits":
        return {"state": "no_credits", "job_id": None}

    job_payload = dict(payload or {})
    job_payload["message_id"] = int(message_id)
    job_payload["auto_resumed"] = True
    job_payload.update(lane)
    job_id = enqueue_job(
        conn, project_id, user_id, "agent_turn", job_payload)
    return dict({"state": "enqueued", "job_id": job_id},
                **({"trial": True} if lane.get("trial_lane") else {}))


def saved_request_admission(conn, project_id, user_id, gated=None,
                            lane_here=True):
    """May a saved request of this account run on this project now?

    ("enqueue", lane payload) | ("gated", {}) | ("no_credits", {}). The one
    answer for the index's auto-resume and for gate_lift (a request one of
    these gates refused runs once the reason is gone, P0 #861). ``gated`` is
    subscribe_gate_applies' answer when the caller already holds it (that
    call locks the account row). ``lane_here`` False: this process only
    enqueues and never runs the turn (the Render dispatcher, whose reaper runs
    gate_lift, holds no Claude key), so it does not judge the Claude lane:
    the turn does, and answers with the plan cards when the lane is closed,
    the backend send path's rule (routes.video._trial_request)."""
    if gated is None:
        gated = subscribe_gate_applies(conn, user_id)
    if gated:
        # The account's free-trial project (owner decision D2): the saved
        # brief runs as a trial turn on the Claude lane while the trial
        # budget lasts, instead of meeting the wall.
        import claude_lane
        import first_cut
        admission = first_cut.project_admission(conn, project_id)
        lane_open = (claude_lane.available()
                     if lane_here or claude_lane.configured() else True)
        if (admission and admission.get("kind") == "trial"
                and lane_open
                and first_cut.trial_requests_on(conn, user_id)
                and first_cut.trial_remaining_usd(conn, user_id) > 0.002):
            return "enqueue", {"trial_lane": True}
        return "gated", {}
    if user_credits_balance(conn, user_id) < 1.0:
        return "no_credits", {}
    return "enqueue", {}


def has_index_greet(conn, session_id, greet_key):
    """Has this chat already been greeted for this asset? The greet must be
    idempotent against the CHAT, not against job flags: an index job that is
    reaped mid-run and re-claimed re-runs _finish_setup with no reindex flag,
    and on 2026-07-31 a real project got 'Your video is ready to edit' twice,
    3.5 minutes apart, from one job row (job 1618)."""
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM chat_messages
                       WHERE session_id = %s
                         AND meta->>'index_greet' = %s LIMIT 1""",
                    (session_id, str(greet_key)))
        return cur.fetchone() is not None


def add_index_greet(conn, session_id, content, meta, greet_key):
    """Insert the index greeting, racing safely: the partial unique index
    (session_id, meta->>'index_greet') makes two live workers greeting the
    same asset resolve to ONE message. Returns the message id, or None when
    the other side won."""
    meta = dict(meta or {})
    meta["index_greet"] = str(greet_key)
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO chat_messages (session_id, role, content,
                                                  meta)
                       VALUES (%s, 'assistant', %s, %s)
                       ON CONFLICT (session_id, (meta->>'index_greet'))
                         WHERE meta->>'index_greet' IS NOT NULL
                       DO NOTHING
                       RETURNING id""",
                    (session_id, content, Json(meta)))
        row = cur.fetchone()
        return row["id"] if row else None


def recent_chat(conn, session_id, limit=24, before_id=None):
    """Conversation at a request's immutable position, oldest first.

    Apply the position before LIMIT: later retry replies must not evict or
    redefine the conversation the customer answered.
    """
    with conn.cursor() as cur:
        sql = """
            SELECT id, role, content, meta FROM chat_messages
            WHERE session_id = %s AND role IN ('user', 'assistant')
        """
        params = [session_id]
        if before_id is not None:
            sql += " AND id <= %s"
            params.append(int(before_id))
        sql += " ORDER BY id DESC LIMIT %s"
        cur.execute(sql, tuple(params + [limit]))
        return list(reversed(cur.fetchall()))


def first_cut_after(conn, session_id, message_id):
    """The id of the automatic first cut's reply posted AFTER message_id in
    this session, or None. A request sent while the upload was still indexing
    (or held by a gate) runs after the product made its first cut: the turn
    starts on that cut although the customer wrote about their upload (#861)."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id FROM chat_messages
            WHERE session_id = %s AND role = 'assistant' AND id > %s
              AND meta->>'kind' = 'first_cut'
            ORDER BY id LIMIT 1
        """, (session_id, int(message_id)))
        row = cur.fetchone()
    if not row:
        return None
    return int(row["id"] if isinstance(row, dict) else row[0])


def customer_request_before_repair(conn, session_id, message_id, repair_prefix):
    """Find the customer's request behind consecutive generated repair notes.

    Bound by session and message id so a later steer or another project can
    never replace the brief of the repair currently being executed.
    ``repair_prefix``: one generated prefix or a sequence of them (Repair
    edit and Improve it).
    """
    prefixes = ([repair_prefix] if isinstance(repair_prefix, str)
                else list(repair_prefix or []))
    # The prefixes are fixed product strings without LIKE wildcards.
    patterns = [p + '%' for p in prefixes if p]
    with conn.cursor() as cur:
        cur.execute("""SELECT id, content FROM chat_messages
            WHERE session_id = %s AND id < %s AND role = 'user'
              AND BTRIM(COALESCE(content, '')) <> ''
              AND NOT (BTRIM(content) LIKE ANY(%s::text[]))
              AND LOWER(BTRIM(content, ' .!')) NOT IN
                  ('continue', 'keep going', 'go on', 'resume', 'carry on')
            ORDER BY id DESC LIMIT 1""",
                    (session_id, message_id, patterns))
        return cur.fetchone()


def pending_user_message(conn, project_id, session_id):
    """Latest user message that never got an agent turn. A message sent
    while indexing was still running lands here — the index job replays it
    automatically instead of asking the user to resend."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT m.id, m.content, m.meta FROM chat_messages m
            WHERE m.session_id = %s AND m.role = 'user'
              AND COALESCE(m.meta->>'subscribe_gated', 'false') <> 'true'
              -- A bare pasted link became the main video; it asks nothing.
              AND COALESCE(m.meta->>'link_only', 'false') <> 'true'
              -- #2179: words typed during analysis that ask for no edit (file names, "I'm not done") were read
              -- as context by a model; they are not a brief and the first cut ran.
              AND COALESCE(m.meta->>'context_only', 'false') <> 'true'
              AND NOT EXISTS (
                  SELECT 1 FROM video_jobs j
                  WHERE j.project_id = %s AND j.type = 'agent_turn'
                    AND j.payload->>'message_id' = m.id::text)
              -- P0 #77 (2 Nov): only a message NEWER than every answered one
              -- is pending. A replayed duplicate (client_msg_id replay-*)
              -- that never got its own turn was re-run 17 h and four answered
              -- requests later by a re-index, as a stale brief.
              AND NOT EXISTS (
                  SELECT 1 FROM video_jobs j
                  WHERE j.project_id = %s AND j.type = 'agent_turn'
                    AND j.payload->>'message_id' ~ '^[0-9]+$'
                    AND (j.payload->>'message_id')::bigint > m.id)
            ORDER BY m.id DESC LIMIT 1""", (session_id, project_id, project_id))
        return cur.fetchone()


def adopt_queued_agent_steers(conn, project_id, active_root_id, session_id,
                              after_message_id):
    """Move mid-turn user messages into the live editor atomically.

    The backend still creates a durable queued follow-up, so a message cannot
    be lost if the live turn ends before seeing it. Adoption marks the row;
    successful reply delivery retires it, while a crash leaves it queued so
    the same instruction is never silently lost.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)",
                    (int(project_id), 841732))
        cur.execute("""SELECT id, (payload->>'message_id')::bigint AS message_id
                       FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND id <> %s AND state = 'queued'
                         AND payload->>'message_id' ~ '^[0-9]+$'
                         AND (payload->>'message_id')::bigint > %s
                         AND NOT (payload ? 'steered_into')
                       ORDER BY id FOR UPDATE""",
                    (project_id, active_root_id, int(after_message_id or 0)))
        jobs = cur.fetchall()
        if not jobs:
            return []
        upper = max(int(row["message_id"]) for row in jobs)
        cur.execute("""SELECT id, content, meta FROM chat_messages
                       WHERE session_id = %s AND role = 'user'
                         AND id > %s AND id <= %s
                       ORDER BY id""",
                    (session_id, int(after_message_id or 0), upper))
        messages = cur.fetchall()
        ids = [int(row["id"]) for row in jobs]
        # Keep the durable fallback queued until the live turn has actually
        # posted its answer. If that turn crashes, claim_job later runs this
        # row; if it succeeds, complete_adopted_agent_steers retires it.
        cur.execute("""UPDATE video_jobs
                       SET payload = payload || %s, updated_at = NOW()
                       WHERE id = ANY(%s) AND state = 'queued'""",
                    (Json({"steered_into": int(active_root_id)}), ids))
        return {"messages": messages, "job_ids": ids}


def complete_adopted_agent_steers(conn, job_ids, active_root_id):
    if not job_ids:
        return 0
    with conn.cursor() as cur:
        cur.execute("""UPDATE video_jobs
                       SET state = 'done', progress = 100,
                           result = %s, updated_at = NOW()
                       WHERE id = ANY(%s) AND state = 'queued'
                         AND payload->>'steered_into' = %s
                       RETURNING id""",
                    (Json({"steered_into": int(active_root_id),
                           "billable": False}), list(job_ids),
                     str(active_root_id)))
        return len(cur.fetchall())


def has_active_agent_turn(conn, project_id):
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND state IN ('queued','running') LIMIT 1""",
                    (project_id,))
        return cur.fetchone() is not None


def has_newer_agent_turn(conn, project_id, after_job_id):
    """A chat edit queued after an automatic shorts run started."""
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND id > %s
                       LIMIT 1""", (project_id, after_job_id))
        return cur.fetchone() is not None


def asset_link_imported(conn, asset_id, nbytes, filename=None):
    """A main video fetched from a pasted link has landed at its key: record
    its real size (streaming and capacity decisions read assets.bytes) and
    mark it ready, keeping the link it came from."""
    patch = {"upload_state": "ready", "upload_progress": 1.0,
             "link_imported": True}
    if filename:
        patch["filename"] = str(filename)[:200]
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets SET bytes = %s, meta = meta || %s
                       WHERE id = %s""",
                    (int(nbytes), Json(patch), asset_id))


def asset_upload_ready(conn, asset_id):
    """Flip a deferred/dedup original to ready once its bytes exist. The
    same stamp /uploads/original-ready writes — upload_state is load-bearing
    for export (round 58)."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assets SET meta = meta ||
                         '{"upload_state": "ready", "upload_progress": 1.0}'
                       WHERE id = %s""", (asset_id,))


def has_active_job(conn, project_id, jtype):
    with conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = %s
                         AND state IN ('queued','running') LIMIT 1""",
                    (project_id, jtype))
        return cur.fetchone() is not None


def user_credits_balance(conn, user_id):
    import contract_credits
    contract_credits.refresh(conn, user_id)
    with conn.cursor() as cur:
        cur.execute("SELECT credits_balance FROM users WHERE id = %s",
                    (user_id,))
        row = cur.fetchone()
        return float(row["credits_balance"] or 0) if row else 0.0


def user_is_subscribed(conn, user_id):
    """Needed because "you're out of credits" has two different truths.

    A subscriber's pool really does come back — daily, and in full on renewal.
    A free user's does NOT: the allowance is granted once (see
    backend/credits.FREE_GRANT_CREDITS). Telling a free user to wait for a
    refresh that will never arrive is a lie that also costs the sale, because
    the moment they hit the wall is the only moment the upgrade is relevant.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT is_subscribed FROM users WHERE id = %s",
                    (user_id,))
        row = cur.fetchone()
        return bool(row and row["is_subscribed"])


# ── Credits ──────────────────────────────────────────────────────────────────
# A credit is model_prices.USD_PER_CREDIT of model cost -- $0.005 since round
# 49, i.e. a credit burns at TWICE what the model actually costs, which is
# where the plans' margin comes from. Do not re-introduce a literal here: the
# in-turn cap (agent_tools.running_credits) divides by the same constant, and
# if the two ever differ a turn is stopped at a number the invoice contradicts.
# Charged from actual llm_calls usage after each agent turn, spending
# daily -> bonus -> monthly, never below zero.

# Prices come from config so there is ONE source of truth for the fallback, and
# from model_prices for everything listed — a turn can now run on DeepSeek for a
# free user and Grok for a subscriber, so a single global rate is wrong for one
# of them by construction. These names are kept because the tests and the admin
# notes refer to them; they are the UNLISTED-model fallback, nothing more.
LLM_PRICE_IN_PER_M = config.LLM_PRICE_IN_PER_M
LLM_PRICE_OUT_PER_M = config.LLM_PRICE_OUT_PER_M
LLM_PRICE_CACHED_IN_PER_M = config.LLM_PRICE_CACHED_IN_PER_M
# Flat price per successful image generation/edit (no token usage is
# reported for those calls, so they are priced per image). MUST match
# config.IMAGE_PRICE_USD — 0.055 tracks grok-imagine-image-quality.
IMAGE_PRICE_USD = float(os.getenv("IMAGE_PRICE_USD", "0.055"))

# Built once at import: a per-row USD cost expression that reads each llm_calls
# row's own `model` column. Contains no percent sign — psycopg2 scans the whole
# statement for placeholders, so one in here would raise before Postgres saw it.
_ROW_COST_SQL = model_prices.row_cost_sql(config.PRICE_FALLBACK)
# What a row CHARGES in credits: its true cost, except a new subscriber's
# Claude-lane call under credit parity (claude_plans), which carries the cost
# at the plan's contracted OpenAI rates as credit_cost_usd. Reports keep
# reading _ROW_COST_SQL (the real provider spend).
_CHARGE_COST_SQL = (
    "(CASE WHEN jsonb_typeof(response->'credit_cost_usd') = 'number' "
    "AND (response->>'credit_cost_usd')::float >= 0 "
    "THEN (response->>'credit_cost_usd')::float ELSE " + _ROW_COST_SQL + " END)")


def video_settings(conn):
    """Operator toggles: {'enabled', 'force', 'scene_top', 'lower'}.

    Falls back to the config defaults when the table does not exist yet (the
    backend creates it lazily, and the worker must not depend on having been
    deployed second). to_regclass is checked FIRST rather than catching the
    error, because in postgres a failed statement poisons the whole
    transaction — a missing table would take the render down with it, which
    is a spectacular way for a cosmetic toggle to break exports.
    """
    default = {"enabled": config.WATERMARK_ENABLED, "force": False,
               "scene_top": False, "lower": False}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.video_settings') AS t")
            if not (cur.fetchone() or {}).get("t"):
                return default
            # Read the new key through the row's JSON so an executor deployed
            # before the admin endpoint has migrated the live table still
            # honours the existing enabled/force switches.
            cur.execute("SELECT watermark_enabled, watermark_force, "
                        "COALESCE((to_jsonb(video_settings)->>"
                        "'watermark_scene_top')::boolean, FALSE) "
                        "AS watermark_scene_top, "
                        "COALESCE((to_jsonb(video_settings)->>"
                        "'watermark_lower')::boolean, FALSE) "
                        "AS watermark_lower "
                        "FROM video_settings WHERE id = 1")
            row = cur.fetchone()
        if not row:
            return default
        return {"enabled": bool(row["watermark_enabled"]),
                "force": bool(row["watermark_force"]),
                "scene_top": bool(row["watermark_scene_top"]),
                "lower": bool(row["watermark_lower"])}
    except Exception:
        # A toggle lookup must never be the reason an export fails.
        return default


def render_account(conn, user_id):
    """Is this user on a paid plan right now? Decides the free-tier
    watermark, so the failure directions are NOT symmetric.

    Marking a paying customer's export is a visible broken promise; failing
    to mark a free export costs nothing but a little attribution. So this
    errs toward PAID: either signal is enough. The backend sets
    is_subscribed and plan together (models.update_user_subscription_status
    clears BOTH to 0/'free' on cancel or refund), so a half-applied webhook
    is the only state where they disagree — and in that state the user has
    more likely just paid than just lapsed.

    An unknown user (no row, no id) is treated as FREE: that is the
    anonymous/unresolvable case, not a lapsed customer.
    """
    if not user_id:
        return False, "free"
    with conn.cursor() as cur:
        cur.execute("SELECT is_subscribed, plan FROM users WHERE id = %s",
                    (user_id,))
        row = cur.fetchone()
    if not row:
        return False, "free"
    plan = (row["plan"] or "free").strip().lower()
    paid = bool(row["is_subscribed"]) or plan not in ("", "free")
    return paid, plan


# A metered turn charges at least this much (CLAUDE.md: "min 1 credit").
# Applied where a charge leaves slices out (``exclude_job_ids``), so a turn
# whose every slice repeated a blocker still bills the floor, never nothing
# and never the loop.
MIN_TURN_CREDITS = 1.0


def _excluded_ids(exclude_job_ids):
    out = []
    for value in exclude_job_ids or ():
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def charge_turn_credits(conn, user_id, job_id, extra_credits=0.0,
                        exclude_job_ids=None):
    """Deduct this turn's model + executor cost from the user's credit pools.
    Returns the credits claimed for this job/turn (float). Repeated calls
    return the existing claim without another debit. Never raises the balance
    below 0 and never fails the turn — callers swallow exceptions.

    ``exclude_job_ids``: execution slices of this logical turn that are not
    billed — the stagnant slices of a turn the agent loop stopped because it
    stopped making progress (agent_loop's repeated-blocker stop; studio
    project 2592, 22 Oct 2026: 111 credits for three slices that churned the
    same finding). Their model calls, and the compute of the jobs they
    started (renders carry ``agent_job_id``), are left out; the remaining
    work is metered as usual, at least MIN_TURN_CREDITS.

    ``extra_credits`` is a rolling-deploy fallback for executor results that do
    not yet carry cost telemetry. Current jobs charge their recorded Modal or
    Cloud Run ceiling instead, so Shorts compute is never double-counted.
    Applied only when the job had real model usage, so a run that produced
    nothing still charges nothing."""
    excluded = _excluded_ids(exclude_job_ids)
    with conn.cursor() as cur:
        # Token cost is summed PER ROW at that row's own model price (see
        # model_prices.row_cost_sql). Summing tokens first and multiplying once
        # only works while every row is the same model, which stopped being true
        # the moment paying users were routed to a different one.
        usage_sql = """SELECT COUNT(*) AS n,
                              COALESCE(SUM(prompt_tokens),0) AS tin,
                              COALESCE(SUM(completion_tokens),0) AS tout,
                              COALESCE(SUM(""" + _CHARGE_COST_SQL + """), 0)
                                  AS token_cost,
                              COUNT(*) FILTER (
                                  WHERE purpose IN ('image_gen','image_edit')
                                    AND response ? 'image_url') AS n_images,
                              COALESCE(SUM((response->>'cost_usd')::float)
                                  FILTER (WHERE purpose IN
                                          ('sfx_gen','video_gen')), 0)
                                  AS gen_cost
                       FROM llm_calls
                       WHERE job_id IN (
                           SELECT id FROM video_jobs
                           WHERE id = %s
                              OR (type = 'agent_turn'
                                  AND payload->>'root_agent_job_id' = %s)
                       )
                         AND NOT (job_id = ANY(%s::int[]))"""

        def _used(r):
            return bool(r and r["n"] and (
                float(r["tin"] or 0) or float(r["tout"] or 0)
                or float(r["n_images"] or 0) or float(r["gen_cost"] or 0)))

        cur.execute(usage_sql, (job_id, str(job_id), excluded))
        row = cur.fetchone()
        floor_only = False
        if excluded and not _used(row):
            # Every metered call sat in an unbilled slice. The turn still
            # bills the floor when it had real usage at all; one that got
            # nothing back from the model still costs nothing.
            cur.execute(usage_sql, (job_id, str(job_id), []))
            if not _used(cur.fetchone()):
                return 0.0
            row = dict(row, n=0)
            floor_only = True
        if not row["n"] and not floor_only:
            # A turn that never reached the model costs nothing.
            return 0.0
        # ...and neither does a turn that reached it and got nothing back. The
        # test is real USAGE, not row count: failed calls now leave llm_calls
        # rows too (so an outage is visible in admin), and counting those as
        # "n" alone would mistake provider failures for work that produced
        # no tokens, no image and no audio — while the chat tells the user it
        # didn't cost them anything. That message has to stay true.
        if not floor_only and not (
                float(row["tin"] or 0) or float(row["tout"] or 0)
                or float(row["n_images"] or 0)
                or float(row["gen_cost"] or 0)):
            return 0.0
        # prompt_tokens stays the TRUE total on every row (so admin token views
        # remain honest); 'cached_in' is the slice of it the provider served
        # from cache and 'reasoning_out' the thinking tokens some providers
        # report beside the completion. Both are clamped inside the SQL, so a
        # stale or oversized provider number can never make a charge negative.
        model_cost = float(row["token_cost"] or 0)
        model_cost += float(row["n_images"] or 0) * IMAGE_PRICE_USD
        # Generated sound effects (flat) + AI video (per-second) — the real USD
        # cost is stored on each generation's llm_calls row by the worker tool.
        model_cost += float(row["gen_cost"] or 0)

        # Every terminal executor annotates result.timings with a gross
        # provider-cost ceiling. Sum the root plus all child slices/tools so a
        # turn that renders, indexes, or calls a media tool is not priced as if
        # it were only a text response. Older rows have no annotation and use
        # the historical flat Shorts surcharge below.
        cur.execute("""SELECT COALESCE(SUM(GREATEST(COALESCE(NULLIF(
                                  result->'timings'->>
                                      'gross_compute_usd_ceiling', '')::float,
                                  0), 0)), 0) AS compute_cost
                         FROM video_jobs
                        WHERE (id = %s
                               OR payload->>'root_agent_job_id' = %s)
                          AND NOT (id = ANY(%s::int[]))
                          AND NOT (COALESCE(payload->>'agent_job_id', '')
                                   = ANY(%s::text[]))""",
                    (job_id, str(job_id), excluded,
                     [str(x) for x in excluded]))
        compute_row = cur.fetchone() or {}
        compute_cost = float(compute_row.get("compute_cost") or 0)
        metered_cost = model_cost + compute_cost
        credits = model_prices.usd_to_credits(metered_cost, ndigits=2)
        if compute_cost <= 0:
            credits += max(0.0, float(extra_credits or 0.0))
        if excluded:
            credits = max(credits, MIN_TURN_CREDITS)
        credits = round(credits, 2)
        cur.execute("""SELECT credits_daily, credits_bonus, credits_monthly
                       FROM users WHERE id = %s FOR UPDATE""", (user_id,))
        u = cur.fetchone()
        if not u:
            return 0.0

        # Claim the charge in the audit ledger BEFORE touching a balance.  The
        # unique (job_id, turn) index from migration 020 is the durable fence:
        # two executor responses for one job can race here, but only one may
        # own the debit.  The transaction-scoped advisory lock + pre-check keep
        # the same guarantee during the safe rolling-deploy window before the
        # migration has been applied; ON CONFLICT without a target remains
        # valid on both schemas.
        ledger_job_id = f"video:{job_id}"[:16]
        ledger_turn = 1
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s), %s)",
                    (ledger_job_id, ledger_turn))
        cur.execute("""SELECT credits_used FROM job_credits
                        WHERE job_id = %s AND turn = %s LIMIT 1""",
                    (ledger_job_id, ledger_turn))
        existing = cur.fetchone()
        if existing:
            return float(existing["credits_used"] or 0)
        cur.execute("""INSERT INTO job_credits
                            (job_id, user_id, turn, tokens_used, credits_used)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT DO NOTHING
                       RETURNING credits_used""",
                    (ledger_job_id, user_id, ledger_turn,
                     int(row["tin"]) + int(row["tout"]), credits))
        claimed = cur.fetchone()
        if not claimed:
            # The unique index settled a race after our pre-check. PostgreSQL
            # waits for the winning transaction before reporting the conflict,
            # so its committed audit amount is available now.
            cur.execute("""SELECT credits_used FROM job_credits
                            WHERE job_id = %s AND turn = %s LIMIT 1""",
                        (ledger_job_id, ledger_turn))
            existing = cur.fetchone()
            return float((existing or {}).get("credits_used") or 0)

        daily = float(u["credits_daily"] or 0)
        bonus = float(u["credits_bonus"] or 0)
        monthly = float(u["credits_monthly"] or 0)
        left = credits
        spend_daily = min(daily, left); left -= spend_daily
        spend_bonus = min(bonus, left); left -= spend_bonus
        spend_monthly = min(monthly, left)
        cur.execute("""UPDATE users
                       SET credits_daily = credits_daily - %s,
                           credits_bonus = credits_bonus - %s,
                           credits_monthly = credits_monthly - %s,
                           credits_balance = (credits_daily - %s)
                                           + (credits_bonus - %s)
                                           + (credits_monthly - %s)
                       WHERE id = %s""",
                    (spend_daily, spend_bonus, spend_monthly,
                     spend_daily, spend_bonus, spend_monthly, user_id))
        cur.execute("""UPDATE video_jobs
                          SET payload = jsonb_set(payload, '{model_budget,credits_charged}', to_jsonb(%s::numeric))
                        WHERE id = %s AND payload ? 'model_budget'""",
                    (credits, job_id))
        return credits


def patch_done_job_result(conn, job_id, patch=None, remove=()):
    """Merge accounting state into a completed job under its row lock."""
    with conn.cursor() as cur:
        cur.execute("""SELECT result FROM video_jobs
                        WHERE id = %s AND state = 'done' FOR UPDATE""",
                    (job_id,))
        row = cur.fetchone()
        if not row:
            return False
        stored = dict(row.get("result") or {})
        for key in remove or ():
            stored.pop(str(key), None)
        stored.update(dict(patch or {}))
        cur.execute("UPDATE video_jobs SET result = %s WHERE id = %s",
                    (Json(_json_safe(stored)), job_id))
        return True


def finish_accounted_job(conn, job_id, result, total_claims, user_id,
                         billable=False, extra_credits=0.0,
                         qualify_subscribe=False, accounting_job_id=None,
                         exclude_job_ids=None):
    """Fence completion before charging, in one database transaction.

    A remote executor can return after its lease was cancelled or replaced.
    Charging before ``finish_job`` let that stale response debit a user even
    though its result was correctly refused. This helper first wins the
    execution lease, then performs the idempotent ledger/debit and durable
    free-edit marker under the same transaction. Billing/telemetry failures
    use savepoints so they never erase a completed edit.
    """
    committed = finish_job(conn, job_id, "done", None, result, total_claims)
    if not committed:
        committed = completed_job_lease_matches(
            conn, job_id, total_claims)
    outcome = {"committed": bool(committed), "charged": None,
               "billing_error": None, "qualification_error": None}
    if not committed:
        return outcome

    accounting_job_id = int(accounting_job_id or job_id)

    if billable:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT terminal_billing")
        try:
            charged = charge_turn_credits(
                conn, user_id, accounting_job_id, extra_credits,
                **({"exclude_job_ids": _excluded_ids(exclude_job_ids)}
                   if _excluded_ids(exclude_job_ids) else {}))
            patch_done_job_result(
                conn, job_id, {"credits_charged": charged},
                remove=("billing_pending", "billing_error",
                        "billing_extra_credits", "billing_root_job_id",
                        "billing_unbilled_job_ids"))
            with conn.cursor() as cur:
                cur.execute("RELEASE SAVEPOINT terminal_billing")
            outcome["charged"] = charged
        except Exception as exc:
            with conn.cursor() as cur:
                cur.execute("ROLLBACK TO SAVEPOINT terminal_billing")
                cur.execute("RELEASE SAVEPOINT terminal_billing")
            error = str(exc)[:500]
            # This write is deliberately outside the failed savepoint. If it
            # cannot be persisted either, let the whole terminal transaction
            # roll back so the job remains recoverable instead of becoming a
            # completed, uncharged orphan.
            patch_done_job_result(
                conn, job_id,
                {"billing_pending": True, "billing_error": error,
                 "billing_root_job_id": accounting_job_id,
                 "billing_extra_credits": max(
                     0.0, float(extra_credits or 0.0)),
                 **({"billing_unbilled_job_ids":
                     _excluded_ids(exclude_job_ids)}
                    if _excluded_ids(exclude_job_ids) else {})})
            outcome["billing_error"] = error

    if qualify_subscribe:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT terminal_qualification")
        try:
            mark_subscribe_gate_qualified(conn, user_id, accounting_job_id)
            patch_done_job_result(
                conn, job_id, {},
                remove=("qualification_pending", "qualification_error",
                        "qualification_root_job_id"))
            with conn.cursor() as cur:
                cur.execute("RELEASE SAVEPOINT terminal_qualification")
        except Exception as exc:
            with conn.cursor() as cur:
                cur.execute("ROLLBACK TO SAVEPOINT terminal_qualification")
                cur.execute("RELEASE SAVEPOINT terminal_qualification")
            error = str(exc)[:500]
            patch_done_job_result(
                conn, job_id,
                {"qualification_pending": True,
                 "qualification_root_job_id": accounting_job_id,
                 "qualification_error": error})
            outcome["qualification_error"] = error
    return outcome


def reconcile_pending_accounting(conn, limit=50):
    """Retry durable terminal accounting work without rerunning the edit.

    A transient database/schema error after the lease is fenced must not make
    the user repeat a completed creative turn. ``finish_accounted_job`` leaves
    explicit flags in the job result; the worker janitor repairs those flags
    idempotently. Project deletion blocks briefly while either flag exists so
    the llm_calls needed to price the turn cannot disappear underneath this
    repair.
    """
    limit = max(1, min(200, int(limit or 50)))
    with conn.cursor() as cur:
        cur.execute("""SELECT id, user_id, result
                         FROM video_jobs
                        WHERE state = 'done'
                          AND (result->>'billing_pending' = 'true'
                               OR result->>'qualification_pending' = 'true')
                        ORDER BY id
                        LIMIT %s
                        FOR UPDATE SKIP LOCKED""", (limit,))
        rows = cur.fetchall()

    repaired = []
    for row in rows:
        job_id = row["id"]
        result = dict(row.get("result") or {})
        fixed = []
        if result.get("billing_pending") is True:
            with conn.cursor() as cur:
                cur.execute("SAVEPOINT reconcile_terminal_billing")
            try:
                unbilled = _excluded_ids(
                    result.get("billing_unbilled_job_ids")
                    or result.get("unbilled_job_ids"))
                charged = charge_turn_credits(
                    conn, row["user_id"],
                    int(result.get("billing_root_job_id") or job_id),
                    float(result.get("billing_extra_credits") or 0.0),
                    **({"exclude_job_ids": unbilled} if unbilled else {}))
                patch_done_job_result(
                    conn, job_id, {"credits_charged": charged},
                    remove=("billing_pending", "billing_error",
                            "billing_extra_credits",
                            "billing_root_job_id",
                            "billing_unbilled_job_ids"))
                with conn.cursor() as cur:
                    cur.execute("RELEASE SAVEPOINT reconcile_terminal_billing")
                fixed.append("billing")
            except Exception as exc:
                with conn.cursor() as cur:
                    cur.execute("ROLLBACK TO SAVEPOINT reconcile_terminal_billing")
                    cur.execute("RELEASE SAVEPOINT reconcile_terminal_billing")
                patch_done_job_result(
                    conn, job_id,
                    {"billing_pending": True,
                     "billing_error": str(exc)[:500]})

        if result.get("qualification_pending") is True:
            with conn.cursor() as cur:
                cur.execute("SAVEPOINT reconcile_terminal_qualification")
            try:
                mark_subscribe_gate_qualified(
                    conn, row["user_id"],
                    int(result.get("qualification_root_job_id") or job_id))
                patch_done_job_result(
                    conn, job_id, {},
                    remove=("qualification_pending",
                            "qualification_error",
                            "qualification_root_job_id"))
                with conn.cursor() as cur:
                    cur.execute(
                        "RELEASE SAVEPOINT reconcile_terminal_qualification")
                fixed.append("qualification")
            except Exception as exc:
                with conn.cursor() as cur:
                    cur.execute(
                        "ROLLBACK TO SAVEPOINT reconcile_terminal_qualification")
                    cur.execute(
                        "RELEASE SAVEPOINT reconcile_terminal_qualification")
                patch_done_job_result(
                    conn, job_id,
                    {"qualification_pending": True,
                     "qualification_error": str(exc)[:500]})

        if fixed:
            repaired.append({"job_id": job_id, "fixed": fixed})
    return repaired

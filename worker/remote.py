"""Dispatcher -> executor client (round 38).

When WORKER_ROLE=worker and remote siblings are configured, the dispatcher
ships media/index work to the heavy Cloud Run executor and agent turns to the
smaller request-based agent service. These wrappers have the SAME
`(worker_db, job)` signature as the local runners in indexer/renderer, so
main.RUNNERS can swap one for the other with nothing else changing — the
dispatcher keeps claiming, heart-beating, retrying, reaping and credit-charging
exactly as before. The heavy CPU happens on the executor; this call just waits
on the HTTP response (I/O wait, so a dispatcher thread costs almost nothing).

The executor reads the job's real state from the shared Postgres, so the body
we POST is only what the runner needs to identify the work — never asset bytes.
"""

import hashlib
import json
import random
import re
import threading
import time
import os
import uuid
from datetime import datetime, timezone

import psycopg2
import requests

import box_routing
import config
import db as dbx
import error_text
import failure_policy
import version


class RemoteExecutorError(RuntimeError):
    pass


class RemoteServiceUnavailable(RemoteExecutorError):
    """A derived sibling definitely does not exist; heavy fallback is safe."""


class BatchUnavailable(RuntimeError):
    """The launcher definitely did not start a Job; request fallback is safe."""


class RemoteBatchDetached(RuntimeError):
    """A Job may be running without this dispatcher; leave its DB lease alone."""


class ModalLaunchUnavailable(RemoteExecutorError):
    """Modal rejected the submission before returning a durable call id."""


class CloudflareLaunchUnavailable(RemoteExecutorError):
    """Cloudflare proved no call was accepted, so Modal fallback is safe."""


class CloudflareCapacityBusy(CloudflareLaunchUnavailable):
    """No Cloudflare call was accepted because its selected shard was busy.

    This is distinct from an ambiguous launch. Queue-backed callers may
    safely defer the unchanged job and obtain a new fenced claim identity.
    """


class CloudflareRolloutPending(CloudflareLaunchUnavailable):
    """A source/role readiness gate proved that no compute was accepted.

    A deploy is in progress. Queue-backed calls wait within their existing
    lease for CLOUDFLARE_ROLLOUT_WAIT_S. Once that bounded window ends the
    outcome is an explicit, retryable "deploy in progress": nothing ran, so
    the caller (or one bounded media retry) may safely try again.
    """

    failure_kind = "provider_rollout_pending"
    retryable = True
    max_attempts = 1
    agent_repairable = False


class CloudflareCapacityUnavailable(CloudflareLaunchUnavailable):
    """Cloudflare could not provide a container before any /run was sent.

    The Containers runtime answers "there is no container instance that can
    be provided to this durable object" (or rate-limits container starts)
    after its own ~30-s instance search, and a startup it abandoned before
    /run ends as provider_start_abandoned. Either way the Durable Object
    stored no accepted call, so the same claim may start under another
    Durable Object identity, on another suitable lane, or on the fenced
    fallback provider. When every route is refused, the final instance says
    so plainly and is retryable: nothing ran and nothing changed.
    """

    failure_kind = "provider_capacity_unavailable"
    retryable = True
    max_attempts = 1
    agent_repairable = False


class CloudflareStartInterrupted(CloudflareCapacityUnavailable):
    """The container stopped or crashed while its Durable Object started it.

    During an executor rollout Cloudflare stops a container (or a drained
    one exits) between the Durable Object's start and its port check, and
    the SDK answers "The container is not running, consider calling start()"
    (jobs 73449 and 74108, 16 Oct: both failed the user's MCP call). The
    Worker answers before any /run with ``safe_to_fallback``, so nothing
    ran: the same identity starts a fresh container at once, and a repeat
    spreads like any other capacity refusal.
    """


class CloudflarePreflightUnavailable(CloudflareCapacityUnavailable):
    """The Worker's /health was unreachable before any launch was sent.

    A Worker version publish briefly serves 404/5xx on workers.dev. No call
    exists, so the claim waits and retries like a capacity refusal and, past
    that window, is deferred unspent instead of failing.
    """


class DispatcherDraining(RemoteExecutorError):
    """This dispatcher began a planned shutdown before submitting the call.

    Nothing was submitted under the claim, so the queue gets it back unspent
    (main.process_one) and the replacement dispatcher runs it. It is never a
    failure: Render swaps the dispatcher on every deploy.
    """

    failure_kind = "dispatcher_draining"
    retryable = True
    max_attempts = 1
    agent_repairable = False


class _CloudflareRefused(Exception):
    """A reconnect found the call's own pre-/run refusal tombstone."""

    def __init__(self, body):
        super().__init__(str((body or {}).get("error") or
                             "Cloudflare refused the call before /run"))
        self.body = body if isinstance(body, dict) else {}


class _CloudflareNeverAdopted(_CloudflareRefused):
    """A lost call that PostgreSQL proved no executor adopted, now fenced."""

    def __init__(self, status):
        detail = " ".join(str((status or {}).get("error") or "").split())
        super().__init__({
            "error": ("Cloudflare lost the container before its executor "
                      f"started this call ({detail[:160]}); the call was "
                      "fenced and nothing ran"),
            "safe_to_fallback": True,
            # Nothing ran, but this Durable Object still holds the lost
            # call: retry like a capacity refusal, on another identity.
            "capacity_unavailable": True,
        })


class BoxWaiting(CloudflareCapacityUnavailable):
    """The render box could not take this queue job during its whole
    in-claim wait (busy, updating, or briefly unreachable); nothing ran.

    The owner's rule: no fallback provider and no failure for capacity. The
    dispatcher returns the job to the durable queue unspent
    (db.defer_box_wait, which also extends its claim ceiling) and it asks
    again; it keeps its place by queue order and admission priority.
    """

    failure_kind = "provider_capacity_unavailable"
    retryable = True
    max_attempts = 1
    agent_repairable = False


class CloudflareTerminalFailure(RemoteExecutorError):
    """A named Cloudflare call ended; an alternate provider is now safe."""


# Messages the Containers runtime and SDK use when no container could be
# started for a Durable Object. The adapter also flags these structurally
# (capacity_unavailable); the text keeps an older adapter classifiable.
_CAPACITY_REFUSAL_TEXT = (
    "there is no container instance",
    "requesting too many containers per second",
    "throttling the container service",
)


def _capacity_refusal_text(text):
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _CAPACITY_REFUSAL_TEXT)


# The last version skew observed against the executor, or "" when the two
# services agree (or when we have not been able to ask). Written by
# check_executor_version, read by _run_remote so that a job which fails on a
# stale executor SAYS SO in the error the admin job list shows. Round 55's
# customer got "the render is the wrong length" three times; so did we, and it
# was the only thing either of us had.
_skew_note = ""
_skew_lock = threading.Lock()

# Capability/version probes are advisory and several callers ask the same
# question in one turn.  A cold /health request is still a billable Cloud Run
# request, so cache successful answers per service. Failures are never cached.
_health_cache = {}
_health_lock = threading.Lock()
_HEALTH_CACHE_S = 300.0

# Modal's newly-created FunctionCall can briefly answer 0 outputs / 0
# unfinished inputs before the accepted input is visible to every control
# plane replica.  The SDK exposes that observation as OutputExpiredError —
# the same exception used for a genuinely expired old output.  Treating the
# first observation as terminal races the durable ledger: the guardian marks
# the exact call failed, then its container starts and correctly refuses the
# now-terminal ownership row.  Keep the ambiguity bounded; a real missing
# call fails after one minute rather than becoming an indefinite job.
_MODAL_OUTPUT_VISIBILITY_GRACE_S = 60.0

_modal_functions = {}
_modal_lock = threading.Lock()


def _modal_function(name):
    """Hydrate and cache a deployed Modal Function handle lazily."""
    with _modal_lock:
        function = _modal_functions.get(name)
        if function is not None:
            return function
        try:
            import modal
            function = modal.Function.from_name(
                config.MODAL_EXECUTOR_APP, name,
                environment_name=config.MODAL_EXECUTOR_ENVIRONMENT or None)
        except Exception as exc:
            raise ModalLaunchUnavailable(
                f"Modal function lookup failed for {name}: {exc}") from exc
        _modal_functions[name] = function
        return function


def _modal_selected(job):
    if not config.MODAL_EXECUTOR_ENABLED:
        return False
    jtype = str(job.get("type") or "")
    if jtype not in config.MODAL_EXECUTOR_TYPES:
        return False
    # The percentage is a legacy rollout mechanism. A redesign-stamped job
    # has already crossed the atomic ownership switch and must never drift
    # back to Cloud Run because of a bucket assignment.
    if config.execution_policy_for(job) == "redesign":
        return True
    percent = config.MODAL_EXECUTOR_PERCENT
    if percent >= 100:
        return True
    if percent <= 0:
        return False
    stable = f"{job.get('id')}:{job.get('project_id')}:{jtype}"
    bucket = int(hashlib.sha256(stable.encode("utf-8")).hexdigest()[:8], 16)
    return bucket % 100 < percent


def _cloudflare_selected(job):
    if not config.CLOUDFLARE_EXECUTOR_ENABLED \
            or not config.CLOUDFLARE_EXECUTOR_URL:
        return False
    job_type = str(job.get("type") or "")
    # Synchronous child types are an additive safe subset.  Do not make a
    # newly shipped child route depend on Render's older explicit queue-type
    # allowlist being edited in the same rollout: that stale env value is how
    # frames silently remained Modal-primary after the code was deployed.
    if job_type not in config.CLOUDFLARE_EXECUTOR_TYPES and \
            job_type not in config.CLOUDFLARE_SYNCHRONOUS_TYPES:
        return False
    synchronous = job.get("id") is None
    if synchronous and job_type not in config.CLOUDFLARE_SYNCHRONOUS_TYPES:
        return False
    percent = config.CLOUDFLARE_EXECUTOR_PERCENT
    if percent <= 0:
        return False
    if percent < 100:
        stable = (f"cloudflare:{job.get('id')}:{job.get('project_id')}:"
                  f"{job_type}:" + (json.dumps(
                      job.get("payload") or {}, sort_keys=True,
                      separators=(",", ":"), default=str)
                      if synchronous else ""))
        bucket = int(hashlib.sha256(
            stable.encode("utf-8")).hexdigest()[:8], 16)
        if bucket % 100 >= percent:
            return False
    # Orchestration containers operate on database state and small proxies;
    # they do not stage the project's original media. A 14-GB podcast must
    # not force its otherwise-light MCP/agent control loop back to Modal.
    if str(job.get("type") or "") in {
            "agent_turn", "mcp_tool", "shorts_plan"}:
        return True
    # A synchronous frame look has no queue row from which to probe a shape.
    # It is bounded to twelve stills, runs in the 12-GiB interactive profile,
    # and a provider-capacity terminal can safely fall back to Modal.
    if synchronous:
        return True
    shape = (job.get("_execution_shape") or
             (job.get("payload") or {}).get("execution_shape") or {})
    if not shape:
        return False
    try:
        staged_bytes = int(shape.get("total_bytes") or 0)
        original_bytes = int(shape.get("original_bytes") or 0)
        # Render sources above this threshold are range-read by the renderer.
        # Counting their full size rejected a 3.2-GB original plus 1.4 GB of
        # inserts even though only the inserts needed local disk (2166).
        if shape.get('shape_version') == 2:
            staged_bytes = int(shape['staged_bytes'])
        elif job_type in {"preview", "preview_check", "final"} \
                and config.CLOUDFLARE_STREAM_SOURCE_MIN_BYTES > 0 \
                and original_bytes >= config.CLOUDFLARE_STREAM_SOURCE_MIN_BYTES:
            staged_bytes = max(0, staged_bytes - original_bytes)
        elif job_type == "filmstrip" and shape.get("proxy_bytes"):
            # Filmstrips stage the completed proxy, never its unused original.
            staged_bytes = max(0, staged_bytes - original_bytes) + int(shape["proxy_bytes"])
        byte_limit = (config.CLOUDFLARE_MAX_INDEX_INPUT_BYTES
                      if job_type == "index" else config.CLOUDFLARE_MAX_INPUT_BYTES)
        # Ordinary indexing downloads one source. Unknown/zero metadata
        # cannot prove it fits; zero is never a valid index shape.
        bytes_ok = (0 < staged_bytes <= byte_limit if job_type == "index"
                    else 0 <= staged_bytes <= byte_limit)
        if job_type == "index" and config.index_source_should_stream(
                shape.get("asset_kind"), staged_bytes):
            # The kind/size come from the selected asset row. The indexer
            # rechecks actual object size and duration before streaming it.
            bytes_ok = True
        duration_limit = float(config.CLOUDFLARE_MAX_SOURCE_DURATION_S)
        duration_ok = duration_limit <= 0 or (
            float(shape.get("max_duration_s") or 0) <= duration_limit)
        return bytes_ok and duration_ok
    except (TypeError, ValueError):
        return False


def desired_execution_provider(job):
    """Return the immutable provider choice for one queue-backed job."""
    stamped = str(((job.get("payload") or {}).get(
        "execution_provider") or "")).strip().lower()
    if stamped in {"box", "cloudflare", "modal", "cloud_run", "local"}:
        return stamped
    if box_routing.selected(job):
        return "box"
    if _cloudflare_selected(job):
        return "cloudflare"
    if _modal_selected(job):
        return "modal"
    return "cloud_run" if _executor_url(job.get("type")) else "local"


# ── R2 (strategy 1025): a production job never resolves to "local" ───────
# "local" means no selector accepted the job: a failed shape probe, or a
# source bigger than one selector's limit while the others are off. With a
# remote fleet configured that used to raise "no remote executor is
# configured" (33 customer failures, 6 Sep-19 Oct, one minutes after a
# payment). Now: wait, look again, and if still nothing, hand the job to the
# configured fleet (whose own capacity checks answer clearly) and alert.
REROUTE_WAIT_S = float(os.getenv("PROVIDER_REROUTE_WAIT_S", "30"))
USER_JOB_TYPES = ("index", "preview", "preview_check", "final", "filmstrip",
                  "agent_turn", "mcp_tool", "shorts_plan")
_alarm_lock = threading.Lock()
_alarm_last = {}


def remote_configured():
    return bool((config.CLOUDFLARE_EXECUTOR_ENABLED
                 and config.CLOUDFLARE_EXECUTOR_URL)
                or config.MODAL_EXECUTOR_ENABLED or config.REMOTE_EXECUTOR_URL
                or box_routing.enabled())


def fallback_provider(job):
    """The configured fleet that may take a job no selector accepted."""
    job_type = str(job.get("type") or "")
    if config.CLOUDFLARE_EXECUTOR_ENABLED and config.CLOUDFLARE_EXECUTOR_URL \
            and job_type in config.CLOUDFLARE_EXECUTOR_TYPES:
        return "cloudflare"
    if config.MODAL_EXECUTOR_ENABLED and job_type in \
            config.MODAL_EXECUTOR_TYPES:
        return "modal"
    if _executor_url(job_type):
        return "cloud_run"
    return None


def owner_alarm(key, text, throttle_s=600, **extra):
    """Best-effort alarm for the owner's cockpit, at most one per key per
    throttle window per process. Never raises."""
    now = time.monotonic()
    with _alarm_lock:
        if now - _alarm_last.get(key, -1e9) < throttle_s:
            return False
        _alarm_last[key] = now
    probe = None
    try:
        probe = dbx.Db()
        probe.run(dbx.note_owner_alarm, key, text, **extra)
        return True
    except Exception as exc:
        print(f"[dispatcher] owner alarm not recorded ({str(exc)[:120]})",
              flush=True)
        return False
    finally:
        if probe is not None:
            try:
                probe.reset()
            except Exception:
                pass


def version_skew(body, mine=None):
    """The executor's code differs from this dispatcher's (R7). Unknown on
    either side is not skew: an unreachable or older executor has its own
    failure path, and guessing would refuse working capacity."""
    mine = mine or version.code_version()
    theirs = str((body or {}).get("source_version")
                 or (body or {}).get("code_version") or "unknown")
    return mine != "unknown" and theirs != "unknown" and mine != theirs


def fallback_version_ok(provider, job=None):
    """R7: route a fallback only to an executor running this release.

    A fallback that runs other code is how "source version does not match"
    reached customers (12 failures, 18-20 Sep). The health answer is cached;
    an unreachable fallback is allowed through (its launch fails on its own
    terms) because refusing on a timeout would guess."""
    try:
        body = executor_health(timeout=15, job_type=(job or {}).get("type")) \
            if provider != "modal" else _modal_health_cached()
    except Exception:
        return True
    if version_skew(body):
        print(f"[dispatcher] not falling back to {provider}: it runs "
              f"{body.get('source_version') or body.get('code_version')}, "
              f"this dispatcher {version.code_version()}", flush=True)
        return False
    return True


def _modal_health_cached(timeout=15):
    key = "modal:health"
    now = time.monotonic()
    with _health_lock:
        cached = _health_cache.get(key)
        if cached and now - cached[0] < _HEALTH_CACHE_S:
            return cached[1]
        body = _modal_health(timeout=timeout)
        _health_cache[key] = (now, body)
    return body


def _reresolve_local(worker_db, job):
    """A job that resolved to "local" while a fleet is configured: wait,
    re-probe its shape once, then fall back to the fleet (and alarm)."""
    job_type = str(job.get("type") or "")
    time.sleep(REROUTE_WAIT_S)
    try:
        if job.get("id") is not None and not worker_db.run(
                dbx.lease_is_current, job["id"], job.get("total_claims")):
            raise dbx.JobLeaseLost("job lease changed during re-routing")
        shape = worker_db.run(
            dbx.project_execution_shape, job.get("project_id"),
            (job.get("payload") or {}).get("asset_id"), job_type,
            job.get("payload") or {}, True)
        if shape:
            job["_execution_shape"] = dbx._json_safe(shape)
    except dbx.JobLeaseLost:
        raise
    except Exception as exc:
        print(f"[dispatcher] re-probe for job {job.get('id')} failed: "
              f"{str(exc)[:160]}", flush=True)
    provider = desired_execution_provider(job)
    if provider != "local":
        print(f"[dispatcher] job {job.get('id')} re-resolved to {provider}",
              flush=True)
        return provider
    fallback = fallback_provider(job)
    owner_alarm(
        "executor_routing_alarm",
        f"{job_type} job {job.get('id')} (user {job.get('user_id')}) "
        f"matched no executor (shape "
        f"{json.dumps(job.get('_execution_shape') or {}, default=str)[:200]}"
        f"); sent to {fallback or 'nothing: no fleet takes this type'}",
        throttle_s=60)
    return fallback or "local"


def routing_self_check():
    """Boot check: every user job type resolves to a remote provider for an
    ordinary source. Returns the problems (and alarms when there are any)."""
    problems = []
    on_render = bool(os.getenv("RENDER"))
    if not remote_configured():
        if on_render:
            problems.append("no remote executor is configured at all")
    else:
        shape = {"assets": 1, "total_bytes": 50 * 1024 ** 2,
                 "staged_bytes": 50 * 1024 ** 2, "original_bytes": 50 * 1024 ** 2,
                 "max_bytes": 50 * 1024 ** 2, "shape_version": 2,
                 "max_duration_s": 60.0, "asset_kind": "original"}
        for job_type in USER_JOB_TYPES:
            job = {"id": 0, "type": job_type, "project_id": 0, "payload": {},
                   "_execution_shape": shape}
            if desired_execution_provider(job) == "local" and \
                    fallback_provider(job) is None:
                problems.append(f"{job_type} has no executor")
    if problems:
        text = "Routing self-check at boot: " + "; ".join(problems)
        print(f"[dispatcher] *** {text} ***", flush=True)
        owner_alarm("executor_routing_alarm", text, throttle_s=0)
    else:
        print("[dispatcher] routing self-check: every user job type has an "
              "executor", flush=True)
    return problems


def stamp_execution_provider(worker_db, job):
    """Fence rollout changes from moving an already-claimed job."""
    if job.get("id") is None:
        return desired_execution_provider(job)
    stamped = str(((job.get("payload") or {}).get(
        "execution_provider") or "")).strip().lower()
    if not stamped and config.CLOUDFLARE_EXECUTOR_ENABLED \
            and str(job.get("type") or "") in \
            config.CLOUDFLARE_EXECUTOR_TYPES:
        try:
            shape = worker_db.run(
                dbx.project_execution_shape, job.get("project_id"),
                (job.get("payload") or {}).get("asset_id"),
                job.get("type"), job.get("payload") or {}, True)
            # PostgreSQL NUMERIC values arrive as Decimal.  Normalize the
            # in-memory copy before the first provider request, exactly as the
            # JSONB persistence path does.  Otherwise attempt one fails in the
            # HTTP JSON encoder while a retry mysteriously succeeds after
            # reloading the already-normalized payload from PostgreSQL.
            job["_execution_shape"] = dbx._json_safe(shape or {})
        except Exception as exc:
            # Unknown capacity must not bypass the container limit. Only a
            # configured alternate provider can accept this job instead.
            print(f"[dispatcher] Cloudflare shape probe failed for job "
                  f"{job.get('id')}: {str(exc)[:160]}; checking configured alternatives",
                  flush=True)
    provider = desired_execution_provider(job)
    if provider == "local" and not stamped and remote_configured() \
            and fallback_provider(job):
        provider = _reresolve_local(worker_db, job)
    persisted = worker_db.run(
        dbx.stamp_execution_provider, job["id"], job.get("total_claims"),
        provider, job.get("_execution_shape") or {})
    if persisted:
        payload = dict(job.get("payload") or {})
        payload["execution_provider"] = persisted
        if job.get("_execution_shape"):
            payload["execution_shape"] = job["_execution_shape"]
        job["payload"] = payload
        return persisted
    return provider


def _modal_eu_selected(job):
    """Stable, retry-safe regional canary for byte-heavy Modal calls."""
    percent = config.MODAL_EU_PERCENT
    if percent <= 0:
        return False
    if str(job.get("type") or "") not in config.MODAL_EU_TYPES:
        return False
    if percent >= 100:
        return True
    identity = job.get("id")
    if identity is None:
        # Synchronous MCP/frame calls have no row id. Their canonical payload
        # makes separate calls sample independently while an identical retry
        # remains in the same region.
        identity = json.dumps(job.get("payload") or {}, sort_keys=True,
                              separators=(",", ":"), default=str)
    stable = (f"eu:{identity}:{job.get('project_id')}:"
              f"{job.get('type')}")
    bucket = int(hashlib.sha256(stable.encode("utf-8")).hexdigest()[:8], 16)
    return bucket % 100 < percent


def _modal_function_name(job_type, override=None):
    if override:
        return override
    if job_type in ("preview", "preview_check", "filmstrip"):
        return "preview"
    if job_type == "final":
        return "final"
    if job_type == "index":
        return "index"
    if job_type == "agent_turn":
        return "agent"
    if job_type in {"mcp_tool", "preview", "preview_check"}:
        return "mcp"
    if job_type == "shorts_plan":
        return "shorts"
    if job_type == "ytprobe":
        return "probe"
    if job_type == "frames":
        return "light"
    if job_type == "capture":
        return "heavy"
    if job_type in ("fetch", "search", "stock_acquire"):
        return "egress"
    return "heavy"


def _modal_health(timeout=20):
    try:
        call = _modal_function("health").spawn()
    except Exception as exc:
        if isinstance(exc, ModalLaunchUnavailable):
            raise
        raise ModalLaunchUnavailable(f"Modal health launch failed: {exc}") \
            from exc
    return call.get(timeout=timeout)


def executor_health(timeout=20, job_type=None):
    """GET /health on the executor. Returns the parsed body, or raises."""
    if box_routing.route_all() or (
            box_routing.enabled() and not (
                config.CLOUDFLARE_EXECUTOR_ENABLED
                and config.CLOUDFLARE_EXECUTOR_URL)):
        return _cloudflare_preflight(timeout=timeout, target="box")
    if config.CLOUDFLARE_EXECUTOR_ENABLED \
            and config.CLOUDFLARE_EXECUTOR_URL \
            and (job_type is None
                 or job_type in config.CLOUDFLARE_EXECUTOR_TYPES
                 or job_type in config.CLOUDFLARE_SYNCHRONOUS_TYPES):
        return _cloudflare_preflight(timeout=timeout)
    # A generic capability/version probe uses the preview sibling. It runs the
    # same application image as the 32-GiB fallback, but costs a quarter of the
    # vCPU allocation to cold-start. Heavy capacity is tested by real heavy
    # work, never by a diagnostic ping.
    if config.MODAL_EXECUTOR_ENABLED and (
            job_type is None or job_type in config.MODAL_EXECUTOR_TYPES):
        key = "modal:health"
        now = time.monotonic()
        with _health_lock:
            cached = _health_cache.get(key)
            if cached and now - cached[0] < _HEALTH_CACHE_S:
                return cached[1]
            # Keep the lock through the cold launch.  Two dispatcher boot
            # threads used to rent duplicate health containers at once.
            body = _modal_health(timeout=timeout)
            _health_cache[key] = (now, body)
        return body
    url = _executor_url("preview" if job_type is None else job_type)
    if not url:
        raise RemoteExecutorError("remote executor URL is not set")
    now = time.monotonic()
    with _health_lock:
        cached = _health_cache.get(url)
        if cached and now - cached[0] < _HEALTH_CACHE_S:
            return cached[1]
    resp = requests.get(f"{url}/health", timeout=timeout)
    resp.raise_for_status()
    body = resp.json()
    with _health_lock:
        _health_cache[url] = (now, body)
    return body


def _executor_url(job_type=None):
    """Choose a right-sized service without ever losing the heavy fallback."""
    if job_type == "agent_turn" and config.REMOTE_AGENT_EXECUTOR_URL:
        return config.REMOTE_AGENT_EXECUTOR_URL
    if job_type in ("preview", "preview_check") \
            and config.REMOTE_EXECUTOR_PREVIEW_URL:
        return config.REMOTE_EXECUTOR_PREVIEW_URL
    if job_type in ("final", "index") \
            and config.REMOTE_EXECUTOR_BATCH_URL:
        return config.REMOTE_EXECUTOR_BATCH_URL
    return config.REMOTE_EXECUTOR_URL


# Pre-warm throttle: one boot per cooldown window is all a session needs
# (Cloud Run keeps an idle instance around well past this), and an active
# chat must not turn every agent turn into a health request.
_WARM_COOLDOWN_S = 300.0
_warm_last = 0.0
_warm_lock = threading.Lock()


def warm_executor():
    """Fire-and-forget executor boot ahead of the first render (round 98).

    min-instances stays 0 — the $600/mo always-warm instance stays not
    bought (see DEPLOY_EXECUTOR.md). This instead boots an instance ONLY
    when a user is actively editing: the agent loop calls it at turn start,
    the boot overlaps the model's own planning seconds, and by the time
    render_preview enqueues, the cold start is already paid. Every failure
    is swallowed: the worst case is exactly the old behavior."""
    global _warm_last
    if not config.REMOTE_EXECUTOR_URL and not config.MODAL_EXECUTOR_ENABLED \
            and not (config.CLOUDFLARE_EXECUTOR_ENABLED and
                     config.CLOUDFLARE_EXECUTOR_URL):
        return
    now = time.monotonic()
    with _warm_lock:
        if now - _warm_last < _WARM_COOLDOWN_S:
            return
        _warm_last = now
    try:
        if config.CLOUDFLARE_EXECUTOR_ENABLED \
                and config.CLOUDFLARE_EXECUTOR_URL:
            _cloudflare_preflight(timeout=10)
            return
        if config.MODAL_EXECUTOR_ENABLED \
                and "preview" in config.MODAL_EXECUTOR_TYPES:
            # A no-op input boots the actual 2-core preview image while the
            # model plans. It is intentionally not awaited.
            _modal_function("preview").spawn({"type": "__warm"})
            return
        url = _executor_url("preview")
        resp = requests.get(f"{url}/health", timeout=45)
        resp.raise_for_status()
    except Exception:
        pass


def check_executor_version(quiet=False):
    """Compare the executor's code with ours and remember the answer.

    NEVER BLOCKS ANYTHING. It does not gate dispatch, delay a job or fail a
    render — a skewed executor still serves most work correctly, and refusing
    to use it would take the whole product down to prevent a subset of edits
    from being wrong. That is the round-53 mistake exactly: a version check
    whose only move was "no" hid every finished export on the platform. This
    one's only move is "say so".

    Returns the skew note ("" when the two agree, or when the executor could
    not be reached — an unreachable executor is a different problem with its
    own loud failure path, and guessing skew from a timeout would be a lie).
    """
    global _skew_note
    mine = version.code_version()
    try:
        theirs = executor_health()
    except Exception as e:
        if not quiet:
            print(f"[dispatcher] executor version check failed: "
                  f"{str(e)[:200]}", flush=True)
        return ""
    # Cloudflare reports both the deployment commit and the shared worker
    # source fingerprint. The dispatcher runs from that shared source tree,
    # so compare source-to-source; a metadata-only deploy commit is not skew.
    remote_v = str(theirs.get("source_version") or
                   theirs.get("code_version") or "unknown")
    note = ""
    if mine != "unknown" and remote_v != "unknown" and mine != remote_v:
        note = (f"the render executor is running DIFFERENT code than this "
                f"dispatcher (executor {remote_v}, dispatcher {mine}) — "
                f"redeploy it: see worker/DEPLOY_EXECUTOR.md")
        if not quiet:
            print(f"[dispatcher] *** VERSION SKEW *** {note}\n"
                  f"[dispatcher]     executor reports: {theirs}", flush=True)
    elif not quiet:
        print(f"[dispatcher] executor code={remote_v} (matches dispatcher)",
              flush=True)
    with _skew_lock:
        _skew_note = note
    return note


def check_agent_executor_version(quiet=False):
    """Report agent-service skew without conflating it with render skew."""
    if not config.REMOTE_AGENT_EXECUTOR_URL and not (
            config.MODAL_EXECUTOR_ENABLED
            and "agent_turn" in config.MODAL_EXECUTOR_TYPES) and not (
            config.CLOUDFLARE_EXECUTOR_ENABLED
            and config.CLOUDFLARE_EXECUTOR_URL
            and "agent_turn" in config.CLOUDFLARE_EXECUTOR_TYPES):
        return ""
    mine = version.code_version()
    try:
        theirs = executor_health(job_type="agent_turn")
    except Exception as e:
        if not quiet:
            print(f"[dispatcher] agent executor version check failed: "
                  f"{str(e)[:200]}", flush=True)
        return ""
    remote_v = str(theirs.get("source_version") or
                   theirs.get("code_version") or "unknown")
    if mine != "unknown" and remote_v != "unknown" and mine != remote_v:
        note = (f"the agent executor is running DIFFERENT code than this "
                f"dispatcher (executor {remote_v}, dispatcher {mine})")
        if not quiet:
            print(f"[dispatcher] *** AGENT VERSION SKEW *** {note}",
                  flush=True)
        return note
    if not quiet:
        print(f"[dispatcher] agent executor code={remote_v} "
              "(matches dispatcher)", flush=True)
    return ""


def executor_supports(feature, timeout=8):
    """Does the executor advertise `feature` in /health's `features` list?

    True with no executor configured (renders run THIS process's code, which
    by definition supports whatever it can validate). False when the executor
    answers and the feature is missing — the one case a WRITE should refuse,
    because the render service genuinely cannot draw what would be stored.
    None when the executor cannot be reached: unknown is not "no" (the
    round-53 rule — a diagnostic outage must never take a feature down), so
    callers treat None as permission plus a louder failure elsewhere.
    """
    if not config.REMOTE_EXECUTOR_URL and not config.MODAL_EXECUTOR_ENABLED \
            and not (config.CLOUDFLARE_EXECUTOR_ENABLED and
                     config.CLOUDFLARE_EXECUTOR_URL) \
            and not box_routing.enabled():
        return True
    try:
        body = executor_health(timeout=timeout)
    except Exception:
        return None
    features = body.get("features") or []
    if feature in features:
        return True
    # An EDL.fx type is a schema member, not a build option. The Cloudflare
    # Worker's root /health lists build features only (custom_filter, stems,
    # skew_guard...), never "fx:<type>", so every fx write gate read it as
    # "cannot draw": 97 writes refused in the week to 23 Oct (source_broll,
    # add_time_effect, set_grade_window, add_accent, add_depth_effect...).
    # An executor that carries the skew guard checks each job's EDL against
    # its own schema before any work and waits for the rollout on a type it
    # does not know (worker/skew_guard.py), so a type THIS release registers
    # is safe to store.
    if isinstance(feature, str) and feature.startswith("fx:") \
            and "skew_guard" in features:
        try:
            import schemas
            return feature[3:] in schemas.FX_TYPES
        except Exception:  # noqa: BLE001 — unknown is not "no"
            return None
    return False


def _job_payload(job):
    """A JSON-safe subset of the claimed job row. The runners read only these
    fields. Queue latency is computed once by the dispatcher and carried as a
    number, avoiding datetime/clock skew across providers."""
    return {
        "id": job["id"],
        "type": job["type"],
        "project_id": job["project_id"],
        "user_id": job.get("user_id"),
        "attempts": job.get("attempts"),
        # Monotonic execution lease. Unlike attempts, this is never refunded
        # on a dispatcher deploy, so an orphan and its replacement cannot
        # present the same identity to progress/result writes.
        "total_claims": job.get("total_claims"),
        "payload": job.get("payload") or {},
        # Private transport metadata, ignored by ordinary runners. It lets the
        # request-based agent owner preserve the queue timing even though a
        # datetime is deliberately not serialized into this body.
        "_queue_wait_s": job.get("_queue_wait_s"),
        # Wall-clock handoff boundary used by the remote executor to measure
        # provider scheduling + image/container cold start. Monotonic clocks
        # cannot be compared across hosts.
        "dispatch_submitted_at": job.get("_dispatch_submitted_at"),
        # The release that wrote this job's inputs. An executor on another
        # release checks the job against its own code before any work
        # (worker/skew_guard.py) instead of every deploy refusing all work.
        "dispatcher_source": version.code_version(),
        **_dispatcher_mcp_verdict(job),
    }


def _dispatcher_mcp_verdict(job):
    """{"dispatcher_mcp_problem": why} when THIS release cannot run an MCP
    tool call either (an unknown tool or argument here too), else {}.

    An executor on another release refuses a call whose tool or argument it
    does not know, to wait for the release rolling out. When the dispatcher's
    own release does not know it either, no release will run it: waiting
    would only delay the model's CORRECTION_NEEDED by up to the whole rollout
    window, so the executor answers it at once instead (skew_guard.check).
    """
    if job.get("type") != "mcp_tool":
        return {}
    try:
        import skew_guard
        problem = skew_guard._mcp_problem(job.get("payload") or {})
    except Exception:
        return {}
    return {"dispatcher_mcp_problem": str(problem)[:200]} if problem else {}


def _launch_batch_and_wait(worker_db, job):
    """Start one durable Cloud Run Job, detach shutdown ownership, poll DB."""
    launcher = config.REMOTE_BATCH_LAUNCHER_URL
    if not launcher or not config.REMOTE_BATCH_JOB_NAME:
        raise BatchUnavailable("batch launcher is not configured")
    job_id = job["id"]
    claim = job.get("total_claims")
    if claim is None:
        raise BatchUnavailable("job has no monotonic execution claim")

    reserved = worker_db.run(dbx.reserve_batch_launch, job_id, claim)
    if reserved:
        headers = {"Content-Type": "application/json"}
        if config.REMOTE_EXECUTOR_SECRET:
            headers["Authorization"] = f"Bearer {config.REMOTE_EXECUTOR_SECRET}"
        try:
            job.setdefault("_dispatch_submitted_at", time.time())
            response = requests.post(
                f"{launcher}/launch", json={"job": _job_payload(job)},
                headers=headers, timeout=30)
        except requests.RequestException as exc:
            # We cannot distinguish "never reached the launcher" from "the
            # launch succeeded and its response was lost". The durable mark
            # prevents an expensive duplicate; the stale reaper recovers if
            # no Job ever appears.
            dbx.untrack_job(job_id)
            raise RemoteBatchDetached(
                f"batch launch response was ambiguous: {exc}") from exc

        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code == 404:
            worker_db.run(dbx.clear_batch_launch, job_id, claim)
            raise BatchUnavailable("launcher is not deployed yet")
        if data.get("safe_to_fallback"):
            worker_db.run(dbx.clear_batch_launch, job_id, claim)
            raise BatchUnavailable(str(data.get("error") or "launch refused"))
        if response.status_code not in (200, 202) or not data.get("launched"):
            dbx.untrack_job(job_id)
            raise RemoteBatchDetached(
                f"batch launcher returned {response.status_code}: "
                f"{(response.text or '')[:400]}")
        worker_db.run(dbx.record_batch_launch, job_id, claim,
                      data.get("operation") or "accepted")

    # Ownership has crossed the launch boundary. A Render SIGTERM must not
    # refund/requeue this row while the independently-running Job is healthy.
    dbx.untrack_job(job_id)
    deadline = time.monotonic() + config.executor_timeout_for(job["type"]) + 300
    while time.monotonic() < deadline:
        current = worker_db.run(dbx.get_job, job_id)
        if not current:
            raise RemoteBatchDetached(f"batch job row {job_id} disappeared")
        if current["state"] == "done":
            result = current.get("result")
            if not isinstance(result, dict):
                result = {"result": result}
            result["_remote_job_completed"] = True
            result["_remote_job_terminal_state"] = "done"
            return result
        if current["state"] == "failed":
            return {"_remote_job_completed": True,
                    "_remote_job_terminal_state": "failed",
                    "_remote_job_error": current.get("error")}
        if current["state"] == "queued":
            return {"_remote_job_completed": True,
                    "_remote_job_terminal_state": "requeued"}
        time.sleep(config.BATCH_POLL_INTERVAL_S)
    raise RemoteBatchDetached(
        f"batch execution for job {job_id} outlived the dispatcher poll window")


def _interpret_executor_data(data, job):
    """Turn either provider's established envelope into runner semantics."""
    if not isinstance(data, dict):
        raise RemoteExecutorError(
            f"executor returned an invalid response: {type(data).__name__}")
    if data.get("error"):
        # 2000 = what the job row keeps (db.py); ffmpeg's cause is at the end.
        msg = error_text.excerpt(data["error"], 2000)
        executed_version = str((data.get("timings") or {}).get("executor_code_version") or "")
        if executed_version and executed_version != "unknown":
            # The responding box may be current while a different fallback
            # provider is rolling out. Diagnose the executor that ran this
            # job, not the global default health endpoint.
            mine = version.code_version()
            skew = (f"the responding executor is running DIFFERENT code than this "
                    f"dispatcher (executor {executed_version}, dispatcher {mine})"
                    if mine != "unknown" and executed_version != mine else "")
        elif _job_target(job) == "box":
            # The box's own ledger answered (a lease, a lost slot) and names no
            # version. The default health endpoint is another provider's idle
            # executor: its version read as "our renderer runs different code"
            # in a customer's chat (project 6777, 13 Dec 2026).
            skew = ""
        else:
            skew = (check_agent_executor_version(quiet=True)
                    if job.get("type") == "agent_turn"
                    else check_executor_version(quiet=True))
        if skew:
            msg = f"{msg} [{skew}]"
        failure = data.get("failure") or {}
        if data.get("lease_lost"):
            err = dbx.JobLeaseLost(msg)
            err.executor_timings = data.get("timings") or {}
            raise failure_policy.attach(
                err, failure_policy.classify(err, job.get("type")), failure)
        if data.get("retryable") is False:
            err = dbx.PermanentJobError(msg)
            err.executor_timings = data.get("timings") or {}
            raise failure_policy.attach(
                err, failure_policy.classify(err, job.get("type")), failure)
        err = RemoteExecutorError(msg)
        err.executor_timings = data.get("timings") or {}
        raise failure_policy.attach(
            err, failure_policy.classify(err, job.get("type")), failure)
    result = data.get("result")
    if isinstance(result, dict) and isinstance(data.get("execution"), dict):
        # Queued jobs already persist these fields in result.timings. Direct
        # frame/egress/tool calls have no job row, so carry the same evidence
        # back to their orchestrator rather than leaving it only in logs.
        result.setdefault("execution", data["execution"])
    if data.get("job_completed") and isinstance(result, dict):
        result["_remote_job_completed"] = True
    return result


def _recover_modal_result(call_id, job, deadline):
    """Reconnect to a durable call after a transient SDK transport failure."""
    import modal
    last = None
    output_missing_since = None
    while time.monotonic() < deadline:
        try:
            call = modal.FunctionCall.from_id(call_id)
            return call.get(timeout=min(30, max(1, deadline - time.monotonic())))
        except TimeoutError as exc:
            last = exc
        except Exception as exc:
            if _modal_output_expired(exc):
                now = time.monotonic()
                output_missing_since = output_missing_since or now
                if now - output_missing_since >= \
                        _MODAL_OUTPUT_VISIBILITY_GRACE_S:
                    raise RemoteExecutorError(
                        f"Modal call {call_id} remained invisible for "
                        f"{_MODAL_OUTPUT_VISIBILITY_GRACE_S:.0f}s") from exc
                last = exc
                time.sleep(2)
            elif not _modal_transport_error(exc):
                raise RemoteExecutorError(
                    f"Modal call {call_id} failed: {exc}") from exc
            else:
                last = exc
                time.sleep(2)
        if job.get("id") is not None:
            probe = dbx.Db()
            try:
                current = probe.run(dbx.get_job, job["id"])
                if current and current.get("state") == "done":
                    return {"result": current.get("result"),
                            "job_completed": True}
            except Exception:
                pass
            finally:
                probe.reset()
    raise RemoteExecutorError(
        f"Modal call {call_id} could not be recovered: {last}") from last


def _modal_transport_error(exc):
    """True only when asking the same durable call again can help.

    Function failures and timeouts are terminal results. Retrying ``get`` for
    an hour cannot change them; it only delays the user's repair path. Modal's
    connection/service failures are different: the paid input may still be
    running, so reconnect to its call id instead of launching a duplicate.
    """
    try:
        from modal import exception as modal_exc
        transient = (
            modal_exc.ConnectionError,
            modal_exc.InternalError,
            modal_exc.ServiceError,
        )
    except Exception:
        transient = ()
    return isinstance(exc, (ConnectionError, OSError) + transient)


def _modal_output_expired(exc):
    """Whether Modal has not exposed an output/unfinished input for a call."""
    try:
        from modal import exception as modal_exc
        return isinstance(exc, modal_exc.OutputExpiredError)
    except Exception:
        return False


def _modal_visibility_grace_active(row, now=None):
    """Bound the ambiguous just-spawned OutputExpiredError window."""
    submitted = row.get("submitted_at")
    if not isinstance(submitted, datetime):
        return False
    if submitted.tzinfo is None:
        submitted = submitted.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return 0 <= (now - submitted).total_seconds() \
        < _MODAL_OUTPUT_VISIBILITY_GRACE_S


def _cloudflare_refusal_settled(status, row, now=None):
    """Whether a `refused` record proves this ledger row's launch is orphaned.

    The record names no launch the guardian can match, so it counts only
    when it was written after this row's launch was recorded (a relaunch of
    the same identity refreshes submitted_at) and has stood for the attach
    grace: an attached dispatcher reads its own refusal within one 2-s poll,
    closes the row and moves on, so a refusal still open after that has no
    dispatcher left. Anything unparseable keeps the old wait-for-deadline.
    """
    try:
        refused_at = datetime.fromisoformat(
            str(status.get("updatedAt") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if refused_at.tzinfo is None:
        refused_at = refused_at.replace(tzinfo=timezone.utc)
    submitted = row.get("submitted_at")
    if not isinstance(submitted, datetime):
        return False
    if submitted.tzinfo is None:
        submitted = submitted.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return refused_at >= submitted and (now - refused_at).total_seconds() \
        >= config.REMOTE_GUARDIAN_ATTACH_GRACE_S


def _orphan_unspent_counter(job, exc, decision):
    """The deferral counter for an orphaned call that ran nothing, or None."""
    if decision.kind == "provider_rollout_pending":
        return "cloudflare_rollout_deferrals"
    if decision.kind in {"provider_capacity_unavailable",
                         "provider_start_abandoned"}:
        return "cloudflare_capacity_deferrals"
    if _lost_read_only_call(job, exc):
        return "cloudflare_capacity_deferrals"
    return None


OOM_ESCALATE_TYPES = {"preview", "preview_check", "filmstrip", "frames"}


def escalate_oom_render(worker_db, job, err, decision, lease_claim):
    """An encode the kernel OOM-killed on its lane runs again ONCE on the
    batch lane (12 GiB on the box, against 3-5 GiB interactive slots)
    instead of failing (job 111131, 26 Oct 2026). Re-running the same graph
    on the same lane would fail the same way; the batch image is a superset
    of the interactive one.

    Both settlers of a call use it: the attached dispatcher (main.py) and
    the orphan guardian (reconcile_remote_execution). Until 30 Nov 2026
    only the first did, so a preview the guardian settled failed outright
    (job 140821, p6406, 29 Nov) and the agent stripped 24 overlays and 6
    sounds from the customer's edit to make it fit the small slot (#2093).
    """
    if decision.kind != "executor_memory" \
            or job.get("type") not in OOM_ESCALATE_TYPES \
            or (job.get("payload") or {}).get("force_lane"):
        return False
    try:
        moved = worker_db.run(dbx.escalate_render_lane, job["id"],
                              lease_claim, err, "batch")
    except Exception as exc:
        print(f"[job {job.get('id')}] OOM escalation could not requeue "
              f"({str(exc)[:120]})", flush=True)
        return False
    if moved:
        try:
            worker_db.run(dbx.bump_metric, "oom_render_escalated")
        except Exception:
            pass
        print(f"[job {job.get('id')}] out of memory on its lane; requeued "
              "once on the batch lane", flush=True)
    return bool(moved)


def reconcile_remote_execution(worker_db, row):
    """Observe one durable provider call after its dispatcher disappeared.

    A timeout from ``get`` is positive evidence that Modal still owns the
    call, so it earns a database heartbeat. A terminal function error follows
    the same retry policy as an attached dispatcher. Transport uncertainty is
    deliberately left alone until the persisted provider deadline; guessing
    "dead" there is how duplicate paid renders are born.
    """
    provider = row.get("provider")
    if provider not in {"modal", "cloudflare", "box"}:
        return {"status": "unsupported_provider", "row": row}
    job_id = row["job_id"]
    claim = row["total_claims"]
    job = {
        "id": job_id,
        "type": row.get("type"),
        "project_id": row.get("project_id"),
        "user_id": row.get("user_id"),
        "attempts": int(row.get("attempts") or 0),
        "total_claims": claim,
        "payload": row.get("payload") or {},
    }
    try:
        if provider == "modal":
            import modal
            call = modal.FunctionCall.from_id(row["call_id"])
            data = call.get(timeout=0.1)
        else:
            lane = row.get("function_name") or \
                _cloudflare_lane(row.get("type"))
            status = _cloudflare_status(row["call_id"], lane, timeout=10)
            state = status.get("status")
            if state == "unknown":
                if _pre_delivery_loss(status) and _fence_unadopted(
                        job, row["call_id"], status):
                    # Its container was gone as /run was sent and no
                    # executor ever adopted it; now none can. Nothing ran.
                    refusal = _CloudflareNeverAdopted(status)
                    deferred = (worker_db.run(
                        dbx.defer_box_wait, job_id, claim, str(refusal))
                        if provider == "box" else worker_db.run(
                        dbx.defer_unlaunched_cloudflare_busy, job_id, claim,
                        str(refusal), config.CLOUDFLARE_CAPACITY_MAX_DEFERRALS,
                        counter="cloudflare_capacity_deferrals"))
                    if deferred:
                        return {"status": "requeued", "job": job,
                                "error": refusal}
                # A lost /run response is not proof of life, so it earns no
                # heartbeat; a live executor keeps beating on its own. Fence
                # and fail the call once PostgreSQL shows it is dead.
                data = _abandon_if_dead(row["call_id"], lane, job, worker_db)
                if data is None:
                    return {"status": "running", "job": job}
            elif state in {"submitted", "starting", "running", "stopping"}:
                worker_db.run(
                    dbx.heartbeat_remote_execution, job_id, claim)
                return {"status": "running", "job": job}
            elif state == "missing":
                return {"status": "unknown", "job": job}
            elif state == "refused" and not _cloudflare_refusal_settled(
                    status, row):
                # A pre-/run refusal that an attached dispatcher (polling
                # every 2 s) has not had time to close and route elsewhere,
                # or an older launch's refusal that a relaunch of the same
                # identity is replacing. Neither is an orphan yet.
                return {"status": "unknown", "job": job}
            else:
                data = status.get("envelope")
            if not isinstance(data, dict):
                raise RemoteExecutorError(
                    f"Cloudflare call {row['call_id']} ended without an "
                    "executor envelope")
    except TimeoutError:
        worker_db.run(dbx.heartbeat_remote_execution, job_id, claim)
        return {"status": "running", "job": job}
    except Exception as exc:
        if (provider == "modal" and _modal_output_expired(exc)
                and _modal_visibility_grace_active(row)):
            # No positive liveness proof yet, so do not heartbeat.  The
            # submitted ledger + provider deadline protects the queue claim;
            # the next guardian pass either observes the live call or, after
            # the bounded grace, follows ordinary terminal failure policy.
            return {"status": "visibility_pending", "job": job,
                    "error": exc}
        if ((provider == "modal" and _modal_transport_error(exc))
                or (provider in {"cloudflare", "box"}
                    and isinstance(exc, requests.RequestException))
                or isinstance(exc, (psycopg2.OperationalError,
                                    psycopg2.InterfaceError))):
            # Our own database or network hiccup says nothing about the
            # call: observe it again on the next pass instead of failing a
            # job that may be running fine (an MCP call has one attempt).
            return {"status": "unknown", "job": job, "error": exc}
        decision = failure_policy.decision_for(exc, job.get("type"))
        closed = worker_db.run(dbx.finish_remote_execution, job_id, claim,
                               "failed", exc, provider, row.get("call_id"))
        if closed is False:
            # The claim's ledger names another call now (its dispatcher
            # relaunched it): this observation is stale; never fail the
            # claim another call is serving.
            return {"status": "superseded", "job": job, "error": exc}
        if escalate_oom_render(worker_db, job, exc, decision, claim):
            return {"status": "requeued", "job": job, "error": exc}
        if decision.retryable and job["attempts"] < decision.max_attempts:
            requeued = worker_db.run(
                dbx.requeue_job, job_id, exc, claim)
            return {"status": "requeued" if requeued else "superseded",
                    "job": job, "error": exc}
        failure_result = {"failure": decision.payload(exc)}
        finished = worker_db.run(
            dbx.finish_job, job_id, "failed", exc, failure_result, claim)
        return {"status": "failed" if finished is not False else "superseded",
                "job": job, "error": exc}

    try:
        _interpret_executor_data(data, job)
    except Exception as exc:
        decision = failure_policy.decision_for(exc, job.get("type"))
        closed = worker_db.run(
            dbx.finish_remote_execution, job_id, claim,
            "failed", exc, provider, row.get("call_id"))
        # A rollout-abandoned `starting` state is positive proof that the
        # executor never sent /run. The attached dispatcher normally switches
        # providers itself; if the orphan guardian observes the terminal first,
        # queue the exact job for Modal without consuming MCP's one real
        # attempt. The call-scoped SQL fence loses harmlessly if the attached
        # dispatcher already replaced this ledger with its Modal call.
        if decision.kind == "provider_start_abandoned" \
                and provider == "cloudflare" \
                and config.CLOUDFLARE_MODAL_FALLBACK \
                and config.MODAL_EXECUTOR_ENABLED \
                and str(job.get("type") or "") in \
                config.MODAL_EXECUTOR_TYPES:
            if not closed:
                return {"status": "superseded", "job": job, "error": exc}
            queued = worker_db.run(
                dbx.requeue_provider_fallback, job_id, claim,
                "cloudflare", row.get("call_id"), "modal", exc)
            return {
                "status": ("provider_fallback_queued" if queued
                           else "superseded"),
                "job": job, "error": exc,
            }
        if closed is False:
            # Stale observation: another call of this claim owns the ledger
            # (a relaunch), so this ended call says nothing about the job.
            return {"status": "superseded", "job": job, "error": exc}
        counter = _orphan_unspent_counter(job, exc, decision)
        if counter and closed and provider == "box":
            # The box never fails a job that ran nothing: back to the queue
            # unspent, however many times (its claim ceiling grows too).
            if worker_db.run(dbx.defer_box_wait, job_id, claim, exc):
                return {"status": "requeued", "job": job, "error": exc}
        if counter and closed:
            # The dispatcher that launched this call is gone (a Render deploy
            # swapped it) and the call ended without running anything: a
            # capacity or startup refusal, a skew/drain refusal, or a lost
            # read-only call. That is a deferral, never the user's failure;
            # an MCP call or Studio turn has a single attempt to lose.
            limit = (config.CLOUDFLARE_ROLLOUT_MAX_DEFERRALS
                     if counter == "cloudflare_rollout_deferrals"
                     else config.CLOUDFLARE_CAPACITY_MAX_DEFERRALS)
            if worker_db.run(dbx.defer_unlaunched_cloudflare_busy, job_id,
                             claim, exc, limit, counter=counter):
                return {"status": "requeued", "job": job, "error": exc}
        if escalate_oom_render(worker_db, job, exc, decision, claim):
            return {"status": "requeued", "job": job, "error": exc}
        if failure_policy.defer_prerequisite(
                worker_db, job, exc, decision, claim):
            return {"status": "requeued", "job": job, "error": exc}
        if decision.retryable and job["attempts"] < decision.max_attempts:
            requeued = worker_db.run(dbx.requeue_job, job_id, exc, claim)
            return {"status": "requeued" if requeued else "superseded",
                    "job": job, "error": exc}
        failure_result = {"failure": decision.payload(exc)}
        finished = worker_db.run(
            dbx.finish_job, job_id, "failed", exc, failure_result, claim)
        return {"status": "failed" if finished is not False else "superseded",
                "job": job, "error": exc}

    current = worker_db.run(dbx.get_job, job_id)
    if current and current.get("state") in {"done", "failed"}:
        terminal = current["state"]
        worker_db.run(dbx.finish_remote_execution, job_id, claim,
                      terminal, current.get("error"), provider,
                      row.get("call_id"))
        return {"status": terminal, "job": job,
                "error": (RuntimeError(current.get("error"))
                          if terminal == "failed" else None)}

    # execute() commits the queue result before returning the FunctionCall.
    # If a provider says complete but the queue has not observed that commit,
    # keep the lease protected and surface the contradiction in logs; never
    # manufacture a second render or a success row without billing semantics.
    worker_db.run(dbx.heartbeat_remote_execution, job_id, claim)
    return {"status": "completion_pending", "job": job}


def _run_modal(job, function_override=None):
    base_name = _modal_function_name(job.get("type"), function_override)
    requested_name = (f"{base_name}_eu"
                      if base_name in {"preview", "batch", "final", "index",
                                       "light"}
                      and _modal_eu_selected(job) else base_name)
    candidates = [requested_name]
    if requested_name.endswith("_eu"):
        candidates.append(base_name)
    # A new dispatcher may become healthy before the Modal workflow finishes.
    # The old batch function is an identical safe launch target for index work.
    if base_name == "index" and "batch" not in candidates:
        candidates.append("batch")
    last = None
    for name in candidates:
        try:
            function = _modal_function(name)
            break
        except ModalLaunchUnavailable as exc:
            last = exc
    else:
        raise last or ModalLaunchUnavailable(
            f"no Modal function available for {base_name}")
    if name != requested_name:
        print(f"[dispatcher] Modal function {requested_name} unavailable; "
              f"using {name} before launch", flush=True)
    elif name.endswith("_eu"):
        print(f"[dispatcher] Modal EU canary type={job.get('type')} "
              f"job={job.get('id')} project={job.get('project_id')} "
              f"function={name}", flush=True)
    execution_timeout_s = max(
        config.executor_timeout_for(job.get("type")),
        config.modal_timeout_for(job.get("type"))) + 60
    remote_handoff = job.get("id") is not None
    if remote_handoff:
        # Reserve ownership immediately before the launch request. This closes
        # the narrow race where Render can SIGTERM between Modal accepting a
        # call and this thread recording that acceptance. A rejected launch
        # restores ordinary local ownership below.
        if dbx.mark_remote_owned(job["id"]) is False:
            raise DispatcherDraining(
                "dispatcher shutdown began before Modal submission; "
                "nothing was submitted")
    try:
        job.setdefault("_dispatch_submitted_at", time.time())
        call = function.spawn(_job_payload(job))
    except Exception as exc:
        if remote_handoff:
            dbx.unmark_remote_owned(job["id"])
        raise ModalLaunchUnavailable(
            f"Modal rejected {name} before launch: {exc}") from exc
    call_id = call.object_id
    reconnect_call_id = None
    if remote_handoff:
        ledger = dbx.Db()
        try:
            persisted = _record_remote_execution_with_retry(
                ledger, job, "modal", call_id, name, execution_timeout_s)
            if not persisted:
                existing = ledger.run(
                    dbx.get_remote_execution, job["id"])
                if existing and int(existing.get("total_claims") or -1) \
                        == int(job.get("total_claims") or -2) \
                        and existing.get("provider") == "modal" \
                        and existing.get("state") in {"submitted", "running"}:
                    reconnect_call_id = str(existing["call_id"])
                    print(f"[dispatcher] Modal claim already belongs to "
                          f"{reconnect_call_id}; reconnecting it instead of "
                          f"the duplicate accepted call {call_id}", flush=True)
                else:
                    print(f"[dispatcher] Modal call {call_id} launched but "
                          "the durable remote ledger is not installed yet; "
                          "remaining attached to preserve single execution",
                          flush=True)
        except Exception as exc:
            # Submission already happened. Never launch a duplicate merely
            # because the observability write failed; stay attached to this
            # exact FunctionCall and let its fenced executor own completion.
            print(f"[dispatcher] Modal call {call_id} launched; remote "
                  f"ledger write failed ({str(exc)[:160]}), staying attached",
                  flush=True)
        finally:
            ledger.reset()
            dbx.remote_launch_recorded(job["id"])
    if reconnect_call_id and reconnect_call_id != call_id:
        # The newly accepted input carries its own provider id and will fail
        # the executor-side ownership handshake before expensive work. Follow
        # the already-recorded physical call that actually owns this claim.
        import modal
        call = modal.FunctionCall.from_id(reconnect_call_id)
        call_id = reconnect_call_id
    # Once a durable call id exists, timing out early and returning to the
    # queue would run the same paid render twice. Stay attached through the
    # provider's full function limit; inner ffmpeg/stall deadlines still make
    # genuinely bad previews fail much earlier.
    deadline = time.monotonic() + execution_timeout_s
    try:
        data = call.get(timeout=max(1, deadline - time.monotonic()))
    except TimeoutError as exc:
        raise RemoteExecutorError(
            f"Modal {name} call {call_id} exceeded its dispatcher deadline") \
            from exc
    except Exception as exc:
        # The call id proves submission happened. Never fall back and buy a
        # duplicate render. Reconnect only for a transport failure; a remote
        # function failure is already terminal and must reach repair/reaper
        # policy immediately rather than being polled for the next hour.
        if not (_modal_transport_error(exc)
                or _modal_output_expired(exc)):
            if remote_handoff:
                ledger = dbx.Db()
                try:
                    ledger.run(dbx.finish_remote_execution, job["id"],
                               job.get("total_claims"), "failed", exc,
                               "modal", call_id)
                except Exception:
                    pass
                finally:
                    ledger.reset()
            raise RemoteExecutorError(
                f"Modal {name} call {call_id} failed: {exc}") from exc
        data = _recover_modal_result(call_id, job, deadline)
    try:
        result = _interpret_executor_data(data, job)
    except Exception as exc:
        if remote_handoff:
            ledger = dbx.Db()
            try:
                ledger.run(dbx.finish_remote_execution, job["id"],
                           job.get("total_claims"), "failed", exc,
                           "modal", call_id)
            except Exception:
                pass
            finally:
                ledger.reset()
        raise
    if remote_handoff:
        ledger = dbx.Db()
        try:
            ledger.run(dbx.finish_remote_execution, job["id"],
                       job.get("total_claims"), "done", None,
                       "modal", call_id)
        except Exception:
            pass
        finally:
            ledger.reset()
    return result


# ── Box target: the Cloudflare call contract at another address ─────────────
# box/admission.py speaks the Worker's named-call protocol exactly, so the box
# reuses this module's launch, reconnect, fence, liveness and ledger code. A
# call id names its target: "bx-" calls live on a box, "cf-" on Cloudflare;
# a box other than the primary is named in the id too ("bx-h2-...",
# box_routing.call_tag), so every later request about a call reaches the box
# that holds it. Only the waiting differs (_run_box_with_wait): no shard
# hopping, no other provider, and no failure for capacity; with two boxes a
# proven refusal moves the claim to the other box under its own identity.
_BOX_PREFIX = "bx-"


def _call_target(call_id):
    return "box" if str(call_id or "").startswith(_BOX_PREFIX) \
        else "cloudflare"


def _job_box(job):
    """The box this dispatch of a box job asks (``h1`` unless it moved)."""
    return str(job.get("_box_id") or box_routing.PRIMARY)


def _job_url(job):
    """The executor address of this dispatch: its box's, or Cloudflare's."""
    if _job_target(job) == "box":
        return box_routing.box_url(_job_box(job))
    return config.CLOUDFLARE_EXECUTOR_URL


def _job_target(job):
    if job.get("_executor_target") == "box":
        return "box"
    stamped = str(((job.get("payload") or {}).get(
        "execution_provider") or "")).strip().lower()
    return "box" if stamped == "box" else "cloudflare"


def _target_url(target):
    return box_routing.url() if target == "box" \
        else config.CLOUDFLARE_EXECUTOR_URL


def _call_url(call_id):
    if _call_target(call_id) == "box":
        return box_routing.box_url(box_routing.call_box(call_id))
    return _target_url("cloudflare")


def _cloudflare_lane(job_type):
    if job_type in {"preview", "preview_check", "filmstrip", "frames",
                    "mcp_media"}:
        return "interactive"
    if job_type == "sidecar" and config.VISION_LANE_ENABLED:
        # The DARK ValmeraVision lane (INTERFACES.md §2.6); batch otherwise.
        return "vision"
    if job_type in {"agent_turn", "mcp_tool", "shorts_plan"}:
        return {"agent_turn": "agent", "mcp_tool": "mcp",
                "shorts_plan": "shorts"}[job_type]
    return "batch"


def _cloudflare_lane_for(job):
    """The lane this dispatch uses: its home lane unless it failed over, or
    a render the worker escalated to a larger lane after an OOM kill
    (``payload.force_lane``, only ever a valid failover lane)."""
    forced = (job.get("payload") or {}).get("force_lane")
    if forced and forced in _cloudflare_failover_lanes(job) \
            and not job.get("_cloudflare_lane"):
        return forced
    return job.get("_cloudflare_lane") or _cloudflare_lane(job.get("type"))


def _cloudflare_failover_lanes(job):
    """Other lanes that can run this exact job after a capacity refusal.

    Only strict capability matches are listed. The batch image is the
    interactive image built with FULL_COMPUTE=1 (a superset) under the same
    `executor` role, so media work moves interactive -> batch. Never the
    reverse: interactive lacks the YouTube PO-token provider, segmentation
    models and Demucs that fetch/search/matte/stems need. A watch_video
    (`__media__`) is media work that both executor lanes run directly; every
    other MCP tool, Studio turn and Shorts plan needs its own role's image.
    """
    job_type = job.get("type")
    if job_type in {"frames", "mcp_media", "preview", "preview_check",
                    "filmstrip"}:
        return ("batch",)
    if job_type == "mcp_tool" \
            and (job.get("payload") or {}).get("tool") == "__media__":
        return ("interactive", "batch")
    return ()


def _record_remote_execution_with_retry(ledger, job, provider, call_id,
                                        function_name, timeout_s):
    """Durably publish one provider call identity, boundedly.

    Modal has accepted its call by this point; Cloudflare's deterministic call
    identity is reserved just before submission. The id is immutable in both
    cases, so retrying this database upsert survives a recovery without
    submitting duplicate paid compute. The executor remains idle behind the
    matching ownership fence until this succeeds or the bounded deadline.
    """
    started = time.monotonic()
    deadline = started + config.REMOTE_HANDOFF_PERSIST_S
    failures = 0
    while True:
        try:
            persisted = ledger.run(
                dbx.record_remote_execution, job["id"],
                job.get("total_claims"), provider, call_id, function_name,
                timeout_s, {
                    "job_type": job.get("type"),
                    "execution_policy": config.execution_policy_for(job),
                    "queue_wait_s": job.get("_queue_wait_s"),
                })
            if failures:
                elapsed = time.monotonic() - started
                print(f"[dispatcher] {provider} call {call_id} handoff "
                      f"recovered after {failures} database failures "
                      f"({elapsed:.1f}s)", flush=True)
            return persisted
        except (psycopg2.OperationalError,
                psycopg2.InterfaceError) as exc:
            failures += 1
            ledger.reset()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            if failures == 1:
                print(f"[dispatcher] {provider} call {call_id} database "
                      "handoff failed and will retry the same call identity "
                      f"boundedly ({str(exc)[:160]})", flush=True)
            time.sleep(min(1.0, remaining))


def _cloudflare_alternate_safe(job):
    payload = job.get("payload") or {}
    return (job.get("type") in {"preview", "preview_check", "filmstrip", "mcp_media"}
            or (job.get("type") == "mcp_tool"
                and payload.get("tool") == "review_audio"
                and payload.get("mutation") is False))


# cf-alt1..cf-alt2 are recognised by every deployed Worker; cf-alt3..32 only
# by one that advertises ``alt_slots_32`` (worker/cloudflare/src/index.ts).
_MAX_ALT_SLOT = 32
_LEGACY_ALT_SLOTS = 2


def _cloudflare_call_id(job):
    call_id = _cloudflare_call_id_cf(job)
    if _job_target(job) == "box":
        return (_BOX_PREFIX + box_routing.call_tag(_job_box(job))
                + call_id[len("cf-"):])
    return call_id


def _cloudflare_call_id_cf(job):
    if job.get("id") is None:
        # Scratch frame keys are consumed and deleted by the caller, so two
        # later identical looks must not reuse a week-old terminal envelope.
        # The nonce lives on this in-memory handoff: an ambiguous HTTP result
        # reconnects the same named call, while a genuinely new look is new.
        nonce = job.setdefault("_cloudflare_sync_nonce", uuid.uuid4().hex)
        raw = f"{job.get('type')}:sync:{nonce}"
    else:
        raw = f"{job.get('type')}:{job.get('id')}:{job.get('total_claims')}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    job_type = str(job.get("type") or "job")
    admission_slot = job.get('_cloudflare_admission_slot', 0)
    # A capacity refusal proves the pinned Durable Object could not get a
    # container, so any job may spread to an alternate identity: there is no
    # warm process (or project cache) left on the refused shard to preserve.
    # A skew-guard refusal (the executor's release cannot run this job yet,
    # nothing ran) relaunches the same claim the same way once the rollout
    # has had time to converge; its earlier identity is terminal.
    if isinstance(admission_slot, int) \
            and 1 <= admission_slot <= _MAX_ALT_SLOT and (
            _cloudflare_alternate_safe(job)
            or job.get("_cloudflare_capacity_spread")
            or job.get("_cloudflare_rollout_spread")):
        try:
            alt_project = max(0, int(job.get("project_id")))
        except (TypeError, ValueError):
            alt_project = 0
        return f"cf-alt{admission_slot}-{job_type}-p{alt_project}-{digest}"
    group = str((job.get("payload") or {}).get("render_group") or "")
    if job_type in {"final", "preview", "preview_check"} and re.fullmatch(r"[0-9]+-[01]", group):
        return f"cf-render-g{group}-{digest}"
    if job_type in {"mcp_tool", "preview", "preview_check"}:
        # Cloudflare recognizes this stable prefix and sends every call for a
        # project to the same MCP shard. ToolContext intentionally caches
        # search handles (notably stock ids) between calls; call-id sharding
        # sent search_stock and add_stock_media to different processes and
        # made 129 valid ids look unknown. Preview jobs likewise need a
        # stable project key so successive revisions reuse resident media.
        try:
            project_id = max(0, int(job.get("project_id")))
        except (TypeError, ValueError):
            project_id = 0
        prefix = "mcp" if job_type == "mcp_tool" else "preview"
        return f"cf-{prefix}-p{project_id}-{digest}"
    return f"cf-{job_type[:18]}-{digest}"


def _interpret_cloudflare_terminal(data, job):
    """Mark a confirmed terminal envelope as safe for selective fallback."""
    try:
        return _interpret_executor_data(data, job)
    except Exception as exc:
        # A failed startup can end in the router before Python ever runs and
        # closes its ledger. Release only this positively terminal identity,
        # including when provider fallback is disabled; otherwise requeueing
        # leaves the retry fenced out until the old provider deadline.
        if isinstance(data, dict) and data.get("error") \
                and job.get("id") is not None \
                and job.get("total_claims") is not None:
            ledger = dbx.Db()
            try:
                ledger.run(dbx.finish_remote_execution, job["id"],
                           job["total_claims"], "failed", exc,
                           _job_target(job), _cloudflare_call_id(job))
            except Exception as close_error:
                # The guardian observes queued leases too, so a failed
                # bookkeeping write can recover without launching twice.
                print(f"[dispatcher] terminal Cloudflare ledger close for "
                      f"{job['id']} deferred ({type(close_error).__name__})",
                      flush=True)
            finally:
                ledger.reset()
        terminal = CloudflareTerminalFailure(str(exc))
        for attr in ("failure_kind", "retryable", "max_attempts",
                     "agent_repairable", "executor_timings", "stderr_tail"):
            if hasattr(exc, attr):
                setattr(terminal, attr, getattr(exc, attr))
        raise terminal from exc


def _cloudflare_headers(call_id=None):
    headers = {"Content-Type": "application/json"}
    if config.REMOTE_EXECUTOR_SECRET:
        headers["Authorization"] = f"Bearer {config.REMOTE_EXECUTOR_SECRET}"
    if call_id is not None and _call_target(call_id) == "box" \
            and not box_routing.route_all():
        # The box the call id names: admission refuses a call meant for
        # another box (a routing edit that gave an address to another id),
        # so a reconnect can never mistake "missing here" for "lost".
        headers[BOX_ID_HEADER] = box_routing.call_box(call_id)
    return headers


BOX_ID_HEADER = "X-Valmera-Box"


def _cloudflare_preflight(timeout=10, target="cloudflare", base=None):
    """Authenticated positive readiness cache for the Container router.

    The first eligible job validates provider identity and the shared secret.
    Repeating that cross-region request on every proof reel adds latency but
    no safety: a missing route is still proven by the named POST's 404. Only
    successes are cached, and the URL is part of the key. ``base`` is one
    box's address (default: the target's primary address).
    """
    base = base or _target_url(target)
    if not base:
        raise CloudflarePreflightUnavailable(
            f"no {target} executor address is configured")
    key = f"{target}:{base}"
    now = time.monotonic()
    # The box reports releases switching under a rolling update; recheck it
    # often. Cloudflare's skew guard makes a 5-minute cache harmless there.
    ttl = _BOX_HEALTH_CACHE_S if target == "box" else _HEALTH_CACHE_S
    with _health_lock:
        cached = _health_cache.get(key)
        if cached and now - cached[0] < ttl:
            return cached[1]
        response = requests.get(
            f"{base}/health",
            headers=_cloudflare_headers(), timeout=timeout)
        if response.status_code == 404 or response.status_code == 429 \
                or response.status_code >= 500:
            # workers.dev serves 404/5xx for moments while a Worker version
            # publishes (the deploy workflow polls through it). Nothing was
            # launched: retry like a capacity refusal, never fail the job.
            raise CloudflarePreflightUnavailable(
                f"Cloudflare preflight returned {response.status_code}")
        if response.status_code != 200:
            raise CloudflareLaunchUnavailable(
                f"Cloudflare preflight returned {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise CloudflarePreflightUnavailable(
                "Cloudflare preflight returned non-JSON") from exc
        if body.get("provider") != target:
            raise CloudflareLaunchUnavailable(
                f"{target} preflight reached the wrong service")
        remote_source = str(body.get("source_version") or "unknown")
        local_source = version.code_version()
        if target == "box":
            _box_identity_check(body, base)
            _box_release_check(body, local_source)
            _health_cache[key] = (now, body)
            return body
        if remote_source != "unknown" and local_source != "unknown" and \
                remote_source != local_source and \
                not _skew_tolerant(body):
            # No call has been reserved. An executor without the skew
            # guard cannot tell which jobs an older release may run, so
            # wait for this rollout (the pre-Oct-2026 contract).
            raise CloudflareRolloutPending(
                "Cloudflare source version does not match the dispatcher "
                f"({remote_source} != {local_source})")
        _health_cache[key] = (now, body)
        return body


_BOX_HEALTH_CACHE_S = 20.0


def _box_identity_check(body, base):
    """The address answers as the box the routing names (an admission
    without ``box_id`` is the primary). Nothing is launched otherwise."""
    if box_routing.route_all():
        return
    expected = box_routing.box_id_for_url(base)
    reported = str(body.get("box_id") or box_routing.PRIMARY)
    if expected is not None and reported != expected:
        raise CloudflareLaunchUnavailable(
            f"the render box at {base} is {reported}, but the routing names "
            f"it {expected}; nothing was launched")


def _box_release_check(body, local_source):
    """Hold (never refuse) a launch the box cannot run on this release.

    "hold" (the owner's rule): the box must report a ready slot running this
    dispatcher's exact fingerprint. "guard": an older box release whose
    containers carry the skew guard may serve what that guard accepts."""
    if body.get("status") == "draining":
        raise CloudflareRolloutPending("the render box is draining")
    if local_source == "unknown":
        return
    releases = body.get("code_versions")
    releases = set(releases) if isinstance(releases, list) else set()
    releases.add(str(body.get("source_version") or "unknown"))
    if local_source in releases:
        return
    if box_routing.skew_mode() == "guard" and _skew_tolerant(body):
        return
    raise CloudflareRolloutPending(
        "the render box does not run this release yet "
        f"({', '.join(sorted(r for r in releases if r != 'unknown')) or 'unknown'}"
        f" != {local_source})")


def _skew_tolerant(body):
    """Does this Cloudflare Worker serve source-skewed calls safely?

    Render publishes the dispatcher minutes after a push; Cloudflare follows
    25-60 minutes later, or not at all when its workflow fails. A Worker that
    advertises ``skew_guard`` runs only containers that check every job
    against their own release before any work (worker/skew_guard.py) and
    refuse, retryably and with nothing run, what they cannot do. Source
    difference is then a reason to check, not to refuse every user.
    """
    features = body.get("features") if isinstance(body, dict) else None
    return isinstance(features, list) and "skew_guard" in features


def _cloudflare_features(target="cloudflare", base=None):
    """The Worker's advertised features ([] when unknown). Never raises."""
    try:
        if base:
            body = _cloudflare_preflight(timeout=10, target=target,
                                         base=base)
        else:
            body = _cloudflare_preflight(timeout=10, target=target)
    except Exception:
        return []
    features = body.get("features") if isinstance(body, dict) else None
    return list(features) if isinstance(features, list) else []


def _features_for(target, base=None):
    """Advertised features of the call's target ([] when unknown); ``base``
    names one box's address."""
    if target == "cloudflare":
        return _cloudflare_features()
    if base:
        return _cloudflare_features(target, base=base)
    return _cloudflare_features(target)


def _cloudflare_status(call_id, lane, timeout=10):
    response = requests.get(
        f"{_call_url(call_id)}/calls/{lane}/{call_id}",
        headers=_cloudflare_headers(call_id), timeout=timeout)
    if response.status_code == 404:
        return {"status": "missing"}
    response.raise_for_status()
    return response.json()


def _reconcile_completed_cloudflare_call(call_id, lane):
    """Release only a named call whose exact execution durably succeeded.

    The provider's HTTP handler can disappear after Python commits success.
    That must not occupy a warm shard for the remainder of its six-hour
    lease. This acknowledgement neither reruns work nor stops a container.
    A missing proof, database outage or provider refusal leaves it reserved.
    """
    if not isinstance(call_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{8,96}", call_id):
        return False
    probe = dbx.Db()
    try:
        completed = probe.run(dbx.completed_remote_call,
                              _call_target(call_id), call_id, lane)
        if not isinstance(completed, dict):
            return False
        response = requests.post(
            f"{_call_url(call_id)}/calls/{lane}/{call_id}/complete",
            json={"job": {key: completed[key] for key in
                          ("id", "type", "project_id", "total_claims")},
                  "envelope": {"result": dbx._json_safe(completed["result"]),
                               "job_completed": True}},
            headers=_cloudflare_headers(call_id), timeout=10)
        return response.status_code == 200
    except Exception as exc:
        print(f"[dispatcher] Cloudflare completion acknowledgement for "
              f"{call_id} deferred ({type(exc).__name__})", flush=True)
        return False
    finally:
        probe.reset()


def _cloudflare_liveness_row(conn, job_id, stale_s):
    """Read-only liveness evidence for the queue claim behind one call.

    The executor process heartbeats both rows every HEARTBEAT_EVERY_S while
    it works; the dispatcher no longer refreshes them for an `unknown` call.
    """
    if not dbx.remote_executions_table_ready(conn):
        return None
    with conn.cursor() as cur:
        cur.execute("""
            SELECT j.state AS job_state, j.total_claims AS job_claims,
                   (j.heartbeat_at IS NULL OR j.heartbeat_at
                      < NOW() - make_interval(secs => %s)) AS heartbeat_stale,
                   r.total_claims AS remote_claims,
                   r.provider AS remote_provider,
                   r.call_id AS remote_call_id, r.state AS remote_state,
                   r.error AS remote_error,
                   (r.last_observed_at IS NULL OR r.last_observed_at
                      < NOW() - make_interval(secs => %s)) AS observed_stale
              FROM video_jobs j
              LEFT JOIN remote_executions r ON r.job_id = j.id
             WHERE j.id = %s""", (stale_s, stale_s, job_id))
        row = cur.fetchone()
        return dict(row) if row else {"job_state": "missing"}


_STALE_HEARTBEAT_REASON = "no executor heartbeat for "


def _short_reason_detail(text, limit=120):
    """One printable line, keeping both the error's identity and its tail."""
    flat = " ".join(re.sub(r"[^\x20-\x7e]", " ", str(text or "")).split())
    if len(flat) <= limit:
        return flat
    head = limit // 3
    return f"{flat[:head]} ... {flat[-(limit - head - 5):]}"


def _cloudflare_dead_call_reason(row, job, call_id):
    """Why this call's executor provably cannot still own the claim, or None.

    Durable success is never abandoned (the completion acknowledgement
    releases it with its real result), and absent evidence means alive.
    """
    if not isinstance(row, dict):
        return None
    state = row.get("job_state")
    if state == "missing":
        return "its queue job no longer exists"
    claim = job.get("total_claims")
    if row.get("job_claims") != claim:
        return "its queue lease moved to a newer claim"
    if state == "done":
        return None
    if state != "running":
        return f"its queue job is {state}"
    if row.get("remote_provider") is not None:
        if not (row.get("remote_claims") == claim
                and row.get("remote_provider") == _call_target(call_id)
                and str(row.get("remote_call_id")) == str(call_id)):
            return "another provider call owns its claim"
        if row.get("remote_state") in {"failed", "cancelled"}:
            # Carry the executor's own cause: a mutation abandoned as
            # "outcome unknown" otherwise loses why it actually failed.
            detail = _short_reason_detail(row.get("remote_error"))
            return (f"its executor recorded {row['remote_state']}"
                    + (f": {detail}" if detail else ""))
    if row.get("heartbeat_stale") is True \
            and row.get("observed_stale") is not False:
        return (_STALE_HEARTBEAT_REASON
                + f"{int(config.CLOUDFLARE_DEAD_CALL_STALE_S)}s")
    return None


# (call id, claim) -> [first, last] monotonic times of stale-heartbeat
# readings. A fresh reading, a terminal outcome or a gap longer than
# _STALE_SIGHTING_MAX_GAP_S between readings forgets it. Dispatcher threads
# and the orphan guardian of one process share it; each process confirms on
# its own readings.
_STALE_SIGHTINGS = {}
_STALE_SIGHTINGS_LOCK = threading.Lock()
# The orphan guardian reads every REMOTE_GUARDIAN_INTERVAL_S (15 s) and an
# attached dispatcher about every 30 s, so a longer silence means this
# process stopped observing the call and cannot vouch for what happened.
_STALE_SIGHTING_MAX_GAP_S = 120.0


def _stale_heartbeat_confirmed(call_id, claim, now=None):
    """True when this stale reading confirms an earlier one.

    The first stale reading only starts the clock. Abandonment needs another
    stale reading CLOUDFLARE_DEAD_CALL_CONFIRM_S later, so an executor whose
    heartbeat thread is still reconnecting after a database outage has time
    to beat again (which forgets the sighting) before anything is destroyed.
    """
    now = time.monotonic() if now is None else now
    key = (str(call_id), claim)
    with _STALE_SIGHTINGS_LOCK:
        for other, (_first, last) in list(_STALE_SIGHTINGS.items()):
            if now - last > _STALE_SIGHTING_MAX_GAP_S:
                del _STALE_SIGHTINGS[other]
        seen = _STALE_SIGHTINGS.get(key)
        if seen is None:
            _STALE_SIGHTINGS[key] = [now, now]
            return False
        seen[1] = now
        return now - seen[0] >= config.CLOUDFLARE_DEAD_CALL_CONFIRM_S


def _forget_stale_sighting(call_id, claim):
    with _STALE_SIGHTINGS_LOCK:
        _STALE_SIGHTINGS.pop((str(call_id), claim), None)


def _abandon_cloudflare_call(call_id, lane, job, reason):
    """Ask the shard to fence and fail one dead call; its envelope or None."""
    try:
        response = requests.post(
            f"{_call_url(call_id)}/calls/{lane}/{call_id}/abandon",
            json={"job": {key: job.get(key) for key in
                          ("id", "type", "project_id", "total_claims")},
                  "reason": reason},
            headers=_cloudflare_headers(call_id), timeout=60)
        body = response.json() if response.status_code == 200 else {}
    except Exception as exc:
        # The shard may still finish the fence; the next status read sees it.
        print(f"[dispatcher] Cloudflare abandonment of {call_id} deferred "
              f"({type(exc).__name__})", flush=True)
        return None
    if not isinstance(body, dict):
        return None
    envelope = body.get("envelope")
    if body.get("status") in {"done", "failed"} and isinstance(envelope, dict):
        return envelope
    return None


def _abandon_if_dead(call_id, lane, job, worker_db=None):
    """Release one `unknown` queue-backed call whose executor is dead.

    Studio agent turns are left to their lease: the reaper's bounded death
    resume (a fresh pass over the same request) needs the queue row to stay
    running, and a terminal "outcome unknown" here would bypass it.
    TODO(cloudflare-dead-agent-turns): a dead `unknown` Studio turn still
    holds its agent shard until its 21,600-s lease. Abandon it here too and
    call the reaper's death resume (dbx.enqueue_agent_continuation, bounded
    by death_resume_count) directly instead of waiting for the lease.
    """
    if job.get("id") is None or job.get("total_claims") is None \
            or job.get("type") == "agent_turn":
        return None
    probe = worker_db or dbx.Db()
    try:
        row = probe.run(_cloudflare_liveness_row, job["id"],
                        config.CLOUDFLARE_DEAD_CALL_STALE_S)
    except Exception as exc:
        print(f"[dispatcher] Cloudflare liveness check for {call_id} "
              f"deferred ({type(exc).__name__})", flush=True)
        return None
    finally:
        if worker_db is None:
            probe.reset()
    claim = job.get("total_claims")
    reason = _cloudflare_dead_call_reason(row, job, call_id)
    if not reason:
        _forget_stale_sighting(call_id, claim)
        return None
    if reason.startswith(_STALE_HEARTBEAT_REASON) \
            and not _stale_heartbeat_confirmed(call_id, claim):
        print(f"[dispatcher] Cloudflare call {call_id} for job {job['id']} "
              f"shows {reason}; confirming before abandoning it", flush=True)
        return None
    print(f"[dispatcher] Cloudflare call {call_id} for job {job['id']} is "
          f"dead ({reason}); asking its shard to fence and fail it",
          flush=True)
    envelope = _abandon_cloudflare_call(call_id, lane, job, reason)
    if envelope is not None:
        _forget_stale_sighting(call_id, claim)
    return envelope


def _release_dead_cloudflare_owner(call_id, lane):
    """A busy shard's owner may be a dead `unknown` call; release it."""
    if not isinstance(call_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{8,96}", call_id):
        return False
    try:
        status = _cloudflare_status(call_id, lane, timeout=10)
    except Exception:
        return False
    owner = status.get("job") if isinstance(status.get("job"), dict) else {}
    if status.get("status") != "unknown" or not owner.get("type") \
            or not all(isinstance(owner.get(key), int) for key in
                       ("id", "project_id", "total_claims")):
        return False
    return _abandon_if_dead(call_id, lane, owner) is not None


# Check an `unknown` call's liveness about every 30 s of 2-s status polls.
_LIVENESS_EVERY_POLLS = 15

# What the Containers SDK says when the container was gone as the Worker sent
# /run: the request never reached an executor (or, if it somehow did, the
# ownership fence below decides). Older Workers record the SDK's restart
# failures as an `unknown` call with these texts too.
_PRE_DELIVERY_LOSS_TEXT = (
    "container is not running",
    "failed to start container",
    "there is no container instance",
)


def _pre_delivery_loss(status):
    text = str((status or {}).get("error") or "").lower()
    return any(marker in text for marker in _PRE_DELIVERY_LOSS_TEXT)


def _fence_unadopted(job, call_id, status):
    """Cancel this call in PostgreSQL iff no executor ever adopted it."""
    probe = dbx.Db()
    try:
        fenced = probe.run(
            dbx.fence_unadopted_remote_execution, job["id"],
            job.get("total_claims"), _call_target(call_id), call_id,
            (status or {}).get("error"))
    except Exception as exc:
        print(f"[dispatcher] Cloudflare call {call_id} ownership fence "
              f"deferred ({type(exc).__name__})", flush=True)
        return False
    finally:
        probe.reset()
    if fenced:
        print(f"[dispatcher] Cloudflare call {call_id} for job {job['id']} "
              "lost its container before any executor adopted it; fenced, "
              "relaunching", flush=True)
    return bool(fenced)


def _refusal_for_launch(status, launch_id):
    """The refusal body when this status is our own launch's refusal.

    A call id can be refused, then launched again (a rollout wait reuses its
    identity). Only a refusal stamped with this request's launch nonce proves
    this request was refused; an older one says nothing about a request that
    may still be on its way, so it counts as "not observable yet".
    """
    if status.get("status") != "refused" or not launch_id \
            or status.get("launchId") != launch_id:
        return None
    return status.get("envelope") or status


def _recover_cloudflare_result(call_id, lane, job, deadline):
    """Reconnect a named Container call without launching another instance."""
    launch_id = job.get("_cloudflare_launch_id")
    last = None
    unknown_polls = 0
    unseen_since = None
    fence_tried = False
    while time.monotonic() < deadline:
        try:
            status = _cloudflare_status(call_id, lane, timeout=10)
            state = status.get("status")
            unseen = state == "missing" or (
                state == "refused"
                and _refusal_for_launch(status, launch_id) is None)
            if not unseen:
                unseen_since = None
            elif unseen_since is None:
                unseen_since = time.monotonic()
            elif time.monotonic() - unseen_since >= \
                    config.CLOUDFLARE_MISSING_FENCE_S:
                # Our launch never reached the Durable Object. Repeated
                # missing reads cannot prove it never will, so the shard
                # itself records the call as an abandoned start: a request
                # arriving later is refused, and this claim may relaunch on
                # a new identity instead of waiting out its whole lease.
                fenced = _fence_cloudflare_call(call_id, lane, job, launch_id)
                if fenced is not None:
                    return fenced
                unseen_since = time.monotonic()
            if state == "unknown":
                if not fence_tried and _pre_delivery_loss(status) \
                        and job.get("id") is not None:
                    # The Worker lost its container as it sent /run ("The
                    # container is not running"). If no executor adopted
                    # the call, fence it in PostgreSQL so none ever can, and
                    # relaunch: nothing ran. Otherwise wait as below.
                    fence_tried = True
                    if _fence_unadopted(job, call_id, status):
                        raise _CloudflareNeverAdopted(status)
                # Not proof of life: only the executor's own heartbeat keeps
                # this claim fresh now. Once PostgreSQL proves the executor
                # dead, the shard fences the container and fails the call.
                unknown_polls += 1
                if (unknown_polls - 1) % _LIVENESS_EVERY_POLLS == 0:
                    abandoned = _abandon_if_dead(call_id, lane, job)
                    if abandoned is not None:
                        return abandoned
            elif state in {"submitted", "starting", "running"}:
                if job.get("id") is not None:
                    probe = dbx.Db()
                    try:
                        probe.run(dbx.heartbeat_remote_execution, job["id"],
                                  job.get("total_claims"))
                    except Exception:
                        pass
                    finally:
                        probe.reset()
            elif state in {"done", "failed"}:
                envelope = status.get("envelope")
                if isinstance(envelope, dict):
                    return envelope
                raise RemoteExecutorError(
                    f"Cloudflare call {call_id} ended without an envelope")
            elif state == "refused":
                # The Durable Object's own record that this launch's startup
                # failed before /run (no container instance, rollout skew).
                # Its handler wrote it, so this request is no longer in
                # flight: the launch is proven unaccepted.
                refusal = _refusal_for_launch(status, launch_id)
                if refusal is not None:
                    raise _CloudflareRefused(refusal)
                last = RemoteExecutorError(
                    f"Cloudflare call {call_id} is not observable yet")
            elif state == "missing":
                # This function is entered only after a launch POST became
                # ambiguous. Even repeated missing reads cannot prove a lost
                # request will not arrive later, so they NEVER authorize a
                # second provider. The fenced lease expires only at the same
                # outer deadline as the original call.
                last = RemoteExecutorError(
                    f"Cloudflare call {call_id} is not observable yet")
            if job.get("id") is not None:
                probe = dbx.Db()
                try:
                    current = probe.run(dbx.get_job, job["id"])
                    if current and current.get("state") == "done":
                        _reconcile_completed_cloudflare_call(call_id, lane)
                        return {"result": current.get("result"),
                                "job_completed": True}
                    if current and current.get("state") == "failed":
                        return {"error": current.get("error") or
                                "Cloudflare executor failed",
                                "retryable": False}
                finally:
                    probe.reset()
        except _CloudflareRefused:
            raise
        except Exception as exc:
            last = exc
        time.sleep(2)
    # The provider lease starts just before this local deadline. One final
    # status read lets an expired execution become a terminal envelope and
    # preserves the actual provider error instead of reporting ``: None``.
    try:
        status = _cloudflare_status(call_id, lane, timeout=10)
        state = status.get("status")
        refusal = _refusal_for_launch(status, launch_id)
        if refusal is not None:
            raise _CloudflareRefused(refusal)
        if state in {"done", "failed"}:
            envelope = status.get("envelope")
            if isinstance(envelope, dict):
                return envelope
            last = RemoteExecutorError(
                f"Cloudflare call {call_id} ended without an envelope")
        elif status.get("error"):
            last = RemoteExecutorError(
                f"Cloudflare call {call_id} remained {state}: "
                f"{status.get('error')}")
        elif state:
            last = RemoteExecutorError(
                f"Cloudflare call {call_id} remained {state} through its "
                "executor deadline")
    except _CloudflareRefused:
        raise
    except Exception as exc:
        last = exc
    raise RemoteExecutorError(
        f"Cloudflare call {call_id} could not be recovered: {last}") from last


def _fence_cloudflare_call(call_id, lane, job, launch_id):
    """Tombstone a launch its Durable Object never stored; its envelope.

    Returns the terminal envelope (the fence's own abandoned-start record,
    or whatever terminal state the call reached meanwhile), or None when
    the Worker cannot fence or the call turned out to be alive.
    """
    if "fence" not in _features_for(_call_target(call_id),
                                    _call_url(call_id)
                                    if _call_target(call_id) == "box"
                                    else None):
        return None
    try:
        response = requests.post(
            f"{_call_url(call_id)}/calls/{lane}/{call_id}/fence",
            json={"job": {key: job.get(key) for key in
                          ("id", "type", "project_id", "total_claims")},
                  "launch_id": launch_id},
            headers=_cloudflare_headers(call_id), timeout=30)
        body = response.json() if response.status_code == 200 else {}
    except Exception as exc:
        print(f"[dispatcher] Cloudflare fence of {call_id} deferred "
              f"({type(exc).__name__})", flush=True)
        return None
    if not isinstance(body, dict):
        return None
    envelope = body.get("envelope")
    if body.get("status") in {"done", "failed"} and isinstance(envelope, dict):
        if body.get("fenced"):
            print(f"[dispatcher] Cloudflare call {call_id} never reached its "
                  "shard; fenced it so it can never start", flush=True)
        return envelope
    return None


def _refused_before_run(job, call_id, lane, status_code, body):
    """Close one provably unaccepted launch and raise its exact kind.

    Reached from the launch response itself, or from a reconnect that found
    the Durable Object's own refusal tombstone. Either way no /run was sent.
    """
    queue_backed = job.get("id") is not None
    if queue_backed:
        ledger = dbx.Db()
        try:
            proof = ({"unstarted_box_wait": True}
                     if _call_target(call_id) == "box"
                     and body.get("safe_to_fallback") is True
                     and body.get("box_wait") is True else {})
            ledger.run(dbx.finish_remote_execution, job["id"],
                       job.get("total_claims"), "cancelled",
                       body.get("error") or "Cloudflare launch refused",
                       _call_target(call_id), call_id, **proof)
        except Exception:
            pass
        finally:
            ledger.reset()
        dbx.unmark_remote_owned(job["id"])
    launch_error = str(body.get("error") or
                       "Cloudflare launch refused before /run")
    if status_code == 429 and "shard is busy" in launch_error.lower():
        owner = body.get("active_call_id")
        # Free the shard for this claim's next admission attempt
        # when its owner already succeeded or provably died.
        if not _reconcile_completed_cloudflare_call(owner, lane) \
                and queue_backed:
            _release_dead_cloudflare_owner(owner, lane)
        raise CloudflareCapacityBusy(launch_error)
    if body.get("capacity_unavailable") is True \
            or _capacity_refusal_text(launch_error):
        # The Containers runtime searched for an instance and found none.
        # Nothing was accepted; the caller spreads, fails over, or reports.
        raise CloudflareCapacityUnavailable(launch_error)
    if status_code == 503 and launch_error.startswith((
            "container readiness mismatch ",
            "container readiness failed:",
            "Cloudflare container image is not ready",
            "Error: Internal error hitting the containers service",
            "Error: Container sidecar is shutting down")):
        # A retiring sidecar can reject startAndWaitForPorts.
        # Only this 503 + no-acceptance proof is safe to wait on;
        # an ambiguous /run failure must reconnect instead.
        raise CloudflareRolloutPending(launch_error)
    if status_code >= 500:
        # Every other 5xx refusal reaching here carries the Worker's own
        # safe_to_fallback proof that no /run was sent: a container that
        # stopped or crashed during startup (a rollout stops containers;
        # jobs 73449 and 74108 failed on exactly this), or a shard reset
        # that could not destroy its previous container. Nothing ran.
        raise CloudflareStartInterrupted(launch_error)
    if status_code == 400 and " is not allowed on " in launch_error \
            and _worker_release_differs():
        # A job type the dispatcher's release introduced reached a Worker
        # still on the previous release: wait for the rollout like any
        # other skew refusal instead of failing the job.
        raise CloudflareRolloutPending(launch_error)
    raise CloudflareLaunchUnavailable(launch_error)


def _worker_release_differs():
    """Whether the Cloudflare Worker runs another source than this process."""
    try:
        body = _cloudflare_preflight(timeout=10)
    except Exception:
        return False
    remote_source = str((body or {}).get("source_version") or "unknown")
    local_source = version.code_version()
    return "unknown" not in (remote_source, local_source) \
        and remote_source != local_source


def _run_cloudflare(job):
    target = _job_target(job)
    queue_backed = job.get("id") is not None
    if (queue_backed and job.get("total_claims") is None) or (
            not queue_backed and str(job.get("type") or "") not in
            config.CLOUDFLARE_SYNCHRONOUS_TYPES):
        raise CloudflareLaunchUnavailable(
            "Cloudflare does not accept this unfenced synchronous call")
    # Include the first authenticated readiness request in user-observed
    # provider startup. Successful readiness is cached, but its first cold
    # network trip is still real latency and must not disappear from the gate.
    job["_dispatch_submitted_at"] = time.time()
    try:
        if target == "cloudflare":
            _cloudflare_preflight(timeout=10)
        else:
            base = _job_url(job)
            if not base:
                # Its box left the routing between choice and launch.
                raise CloudflarePreflightUnavailable(
                    f"render box {_job_box(job)} is not configured; "
                    "nothing was launched")
            _cloudflare_preflight(timeout=10, target=target, base=base)
    except requests.RequestException as exc:
        # No launch request was sent, so Modal fallback is unambiguous, and
        # without one this is a retry (a Worker publish, a network blip),
        # never the job's failure.
        raise CloudflarePreflightUnavailable(
            f"Cloudflare preflight failed before launch: {exc}") from exc

    call_id = _cloudflare_call_id(job)
    lane = _cloudflare_lane_for(job)
    timeout_s = _call_lease_s(job) + 60
    # The box's execution lease starts when a slot takes the call, after up
    # to BOX_ADMISSION_WAIT_S in its admission queue: observe that long more.
    queue_allowance_s = (config.BOX_ADMISSION_WAIT_S + 30
                         if target == "box" else 0)
    if queue_backed and dbx.mark_remote_owned(job["id"]) is False:
        raise DispatcherDraining(
            "dispatcher shutdown began before Cloudflare submission; "
            "nothing was submitted")
    if queue_backed:
        ledger = dbx.Db()
        try:
            _record_remote_execution_with_retry(
                ledger, job, target, call_id, lane,
                timeout_s + queue_allowance_s)
        except Exception as exc:
            print(f"[dispatcher] Cloudflare call {call_id} ledger write "
                  f"failed ({str(exc)[:160]}); deterministic call id still "
                  "prevents a second Container instance", flush=True)
        finally:
            ledger.reset()

    deadline = time.monotonic() + timeout_s + queue_allowance_s
    # Names this one launch request, so a reconnect can tell its own refusal
    # from an older refusal of the same call id.
    launch_id = uuid.uuid4().hex
    job["_cloudflare_launch_id"] = launch_id

    def recover():
        try:
            return _recover_cloudflare_result(call_id, lane, job, deadline)
        except _CloudflareRefused as refused:
            # The reconnect found this call's own refusal: its startup
            # failed before /run, exactly like an immediate 503.
            _refused_before_run(job, call_id, lane, 503, refused.body)

    launch_body = {"job": _job_payload(job), "timeout_s": timeout_s,
                   "launch_id": launch_id}
    if target == "box":
        # Admission's queue order: customers, trial, then the owner factory.
        launch_body["priority_class"] = box_routing.priority_class(job)
        # A box the job overflows to holds it only briefly: its home box
        # may free a slot meanwhile (_run_box_with_wait).
        launch_body["max_wait_s"] = (job.get("_box_wait_s")
                                     or config.BOX_ADMISSION_WAIT_S)
    try:
        response = requests.post(
            f"{_job_url(job)}/calls/{lane}/{call_id}",
            json=launch_body,
            headers=_cloudflare_headers(call_id),
            # The named call remains recoverable after this observation
            # request ends. Reconnect early enough to detect a rollout-
            # abandoned `starting` state instead of waiting a full agent/MCP
            # execution envelope before asking the Durable Object again.
            timeout=max(1, min(config.CLOUDFLARE_START_OBSERVATION_S,
                               deadline - time.monotonic())))
    except requests.RequestException:
        if queue_backed:
            dbx.remote_launch_recorded(job["id"])
        data = recover()
    else:
        if queue_backed:
            dbx.remote_launch_recorded(job["id"])
        if response.status_code == 404:
            if queue_backed:
                ledger = dbx.Db()
                try:
                    ledger.run(dbx.finish_remote_execution, job["id"],
                               job.get("total_claims"), "cancelled",
                               "Cloudflare route was not deployed",
                               target, call_id)
                except Exception:
                    pass
                finally:
                    ledger.reset()
                dbx.unmark_remote_owned(job["id"])
            raise CloudflareLaunchUnavailable(
                "Cloudflare Container route is not deployed")
        if response.status_code != 200:
            try:
                response_body = response.json()
            except ValueError:
                response_body = {}
            if not isinstance(response_body, dict):
                response_body = {}
            if response_body.get("safe_to_fallback"):
                _refused_before_run(job, call_id, lane,
                                    response.status_code, response_body)
            # The Worker may have lost its side of an already-running
            # container request. Reconnect to the deterministic call before
            # considering any physical retry.
            return _interpret_cloudflare_terminal(recover(), job)
        try:
            data = response.json()
        except ValueError:
            # A proxy can replace a successful response with a non-JSON
            # body after /run was accepted. Recover the same named call;
            # never fail the edit or replay a mutation from this alone.
            data = recover()
    return _interpret_cloudflare_terminal(data, job)


def _run_cloud(job, url_override=None):
    url_base = url_override or _executor_url(job.get("type"))
    if not url_base:
        raise RemoteExecutorError("REMOTE_EXECUTOR_URL is not set")
    url = f"{url_base}/run"
    headers = {"Content-Type": "application/json"}
    if config.REMOTE_EXECUTOR_SECRET:
        headers["Authorization"] = f"Bearer {config.REMOTE_EXECUTOR_SECRET}"
    try:
        # Per-kind: a preview is a user staring at a spinner, a final is an
        # hour-long export nobody wants refused at minute 25. One number for
        # both was sized for the short one.
        job.setdefault("_dispatch_submitted_at", time.time())
        resp = requests.post(url, json={"job": _job_payload(job)},
                             headers=headers,
                             timeout=config.executor_timeout_for(
                                 job.get("type")))
    except requests.RequestException as e:
        # A transport failure (timeout, connection reset, cold-start slowness)
        # raises so process_one requeues within the media attempt budget — a
        # re-run is safe (renders are deterministic and cache-deduped).
        raise RemoteExecutorError(f"executor call failed: {e}") from e
    if resp.status_code == 404 \
            and url_base != config.REMOTE_EXECUTOR_URL:
        raise RemoteServiceUnavailable(
            f"derived executor service is not deployed: {url_base}")
    if resp.status_code != 200:
        body = (resp.text or "")[:500]
        raise RemoteExecutorError(
            f"executor returned {resp.status_code}: {body}")
    try:
        data = resp.json()
    except ValueError as e:
        raise RemoteExecutorError(
            f"executor returned non-JSON: {(resp.text or '')[:300]}") from e
    return _interpret_executor_data(data, job)


def _deploy_in_progress(job, cause):
    """The explicit retryable outcome after a bounded rollout wait."""
    kind = str(job.get("type") or "job")
    error = CloudflareRolloutPending(
        f"Deploy in progress: Valmera's executor is switching to a new "
        f"release, so this {kind} was not started and nothing changed. "
        f"It is safe to retry shortly. ({cause})")
    if job.get("id") is not None:
        # Same bound as any transient failure: media get one automatic
        # retry; an MCP tool or Studio turn hands the retry to its caller.
        base = {"agent_turn": config.MAX_ATTEMPTS_AGENT,
                "mcp_tool": config.MAX_ATTEMPTS_MCP}.get(
                    kind, config.MAX_ATTEMPTS_MEDIA)
        error.max_attempts = max(1, min(int(base), 2))
    return error


# Mirrors worker/cloudflare/src/index.ts SHARD_COUNTS / shardName. The
# Python replica lets a busy refusal pick an alternate identity that lands on
# a DIFFERENT shard; test_busy_shard_hop pins it against the adapter source.
_CLOUDFLARE_SHARD_COUNTS = {"interactive": 20, "batch": 8, "agent": 5,
                            "mcp": 20, "shorts": 8}
_CLOUDFLARE_FACES_SHARDS = 2


def _fnv1a32(text):
    value = 2166136261
    for ch in text:
        value ^= ord(ch)
        value = (value * 16777619) & 0xFFFFFFFF
    return value


def _cloudflare_shard_index(lane, call_id):
    """The shard number the Worker routes ``call_id`` to on ``lane``."""
    count = _CLOUDFLARE_SHARD_COUNTS.get(lane)
    if not count:
        return None
    call_id = str(call_id)
    key = call_id
    m = re.match(r"^cf-mcp-p([0-9]+)-", call_id) if lane == "mcp" else None
    p = re.match(r"^cf-preview-p([0-9]+)-", call_id) \
        if lane == "interactive" else None
    g = re.match(r"^cf-render-g([0-9]+-[01])-", call_id) \
        if lane in ("batch", "interactive") else None
    if g:
        key = f"render-group:{g.group(1)}"
    elif m:
        key = f"project:{m.group(1)}"
    elif p:
        key = f"project:{p.group(1)}"
    value = _fnv1a32(key)
    if lane == "batch" and call_id.startswith("cf-faces-"):
        return count - 1 - (value % _CLOUDFLARE_FACES_SHARDS)
    return value % count


def _busy_hop_after_s(job):
    """How long a queue-backed job waits on its own busy shard first."""
    if job.get("type") == "mcp_tool":
        return config.CLOUDFLARE_MCP_BUSY_HOP_AFTER_S
    return 0.0


def _busy_hop_slot(job, refused_shards):
    """An unused alternate slot whose identity lands on an unrefused shard."""
    lane = _cloudflare_lane_for(job)
    count = _CLOUDFLARE_SHARD_COUNTS.get(lane)
    if not count or len(refused_shards) >= count:
        return None
    current = job.get("_cloudflare_admission_slot", 0)
    current = current if isinstance(current, int) else 0
    ceiling = (_MAX_ALT_SLOT if "alt_slots_32" in _cloudflare_features()
               else _LEGACY_ALT_SLOTS)
    probe = dict(job, _cloudflare_capacity_spread=True)
    for slot in range(current + 1, ceiling + 1):
        probe["_cloudflare_admission_slot"] = slot
        shard = _cloudflare_shard_index(lane, _cloudflare_call_id(probe))
        if shard not in refused_shards:
            return slot
    return None


def _next_rollout_slot(job):
    """The next unused alternate identity for this claim, or None.

    Slots above the two every Worker recognises are used only when the
    Worker advertises them, so a completion acknowledgement or dead-call
    abandonment for that identity can never be refused.
    """
    current = job.get("_cloudflare_admission_slot", 0)
    current = current if isinstance(current, int) else 0
    ceiling = (_MAX_ALT_SLOT if "alt_slots_32" in _features_for(
        _job_target(job), _job_url(job) if _job_target(job) == "box"
        else None) else _LEGACY_ALT_SLOTS)
    nxt = current + 1
    return nxt if nxt <= ceiling else None


def _capacity_route(job, retry):
    """(lane, admission slot) for the retry-th launch after a refusal.

    Retry 1 spreads to another Durable Object of the same lane (its project
    or call-id shard is pinned). Retry 2 fails over to the next suitable lane,
    whose container class has its own instance pool. Later retries alternate
    between them, cycling identities, until the bounded budget ends.
    """
    home = _cloudflare_lane_for(job) if (job.get("payload") or {}).get(
        "force_lane") else _cloudflare_lane(job.get("type"))
    lanes = (home,) + tuple(l for l in _cloudflare_failover_lanes(job)
                            if l != home)
    if retry == 1 or len(lanes) == 1:
        return home, retry % 3
    if retry % 2 == 0:
        other = lanes[1 + ((retry // 2 - 1) % (len(lanes) - 1))]
        return other, ((retry // 2 - 1) // (len(lanes) - 1)) % 3
    return home, (retry // 2 + 1) % 3


def _capacity_delay(retry):
    """Jittered exponential backoff; the first spread is near-immediate.

    Each refusal already includes the runtime's own ~30-s instance search, so
    a fresh identity is tried at once, then 2, 4, 8, 16, 20 s (+/-50%).
    """
    if retry <= 1:
        return random.uniform(0.25, 1.0)
    return min(20.0, 2.0 * (2 ** (retry - 2))) * random.uniform(0.5, 1.5)


def _capacity_exhausted(job, state):
    """The honest final outcome once every capacity route was refused."""
    kind = str(job.get("type") or "job")
    lanes = []
    for lane, _slot in state["routes"]:
        if lane not in lanes:
            lanes.append(lane)
    elapsed = time.monotonic() - state["started"]
    cause = _short_reason_detail(state["last"], 160)
    error = CloudflareCapacityUnavailable(
        f"Cloudflare could not provide a container for this {kind}: every "
        f"launch was refused before anything ran ({state['attempts']} "
        f"attempt(s) on the {' and '.join(lanes)} "
        f"lane{'s' if len(lanes) > 1 else ''} over {elapsed:.0f}s; last: "
        f"{cause}). Nothing ran and nothing changed; it is safe to retry in "
        "a minute.")
    if job.get("id") is not None:
        # Same bound as a deploy-in-progress refusal: media get one
        # automatic retry; MCP tools and Studio turns hand it to the caller.
        base = {"agent_turn": config.MAX_ATTEMPTS_AGENT,
                "mcp_tool": config.MAX_ATTEMPTS_MCP}.get(
                    kind, config.MAX_ATTEMPTS_MEDIA)
        error.max_attempts = max(1, min(int(base), 2))
    return error


def _retry_after_capacity_refusal(job, exc, state, queued, window_end):
    """Prepare the next fenced launch route, or raise the final outcome.

    Every refusal handled here is proven pre-/run: the Durable Object kept
    no accepted call and the ledger row is closed, so a new identity can
    never double-execute. Queue-backed waits re-check the lease.
    """
    now = time.monotonic()
    if state is None:
        state = {"started": now, "attempts": 0,
                 "routes": [(_cloudflare_lane_for(job),
                             job.get("_cloudflare_admission_slot", 0))],
                 "deadline": window_end}
    state["attempts"] += 1
    state["last"] = exc
    retry = state["attempts"]
    refused = (_cloudflare_lane_for(job),
               job.get("_cloudflare_admission_slot", 0))
    # A busy shard may already have moved this claim to an alternate slot;
    # never spend a retry on the identity that was just refused.
    state["route"] = state.get("route", 0) + 1
    lane, slot = _capacity_route(job, state["route"])
    if (lane, slot) == refused:
        state["route"] += 1
        lane, slot = _capacity_route(job, state["route"])
    delay = _capacity_delay(retry)
    if retry > config.CLOUDFLARE_CAPACITY_RETRIES \
            or now + delay >= state["deadline"]:
        raise _capacity_exhausted(job, state) from exc
    print(f"[dispatcher] Cloudflare could not provide a container for "
          f"{job.get('type')} {job.get('id')} on "
          f"{_cloudflare_lane_for(job)} ({_short_reason_detail(exc, 120)}); "
          f"nothing ran, retrying on {lane} slot {slot} in {delay:.1f}s",
          flush=True)
    time.sleep(delay)
    if queued:
        probe = dbx.Db()
        try:
            if not probe.run(dbx.lease_is_current, job["id"],
                             job.get("total_claims")):
                raise dbx.JobLeaseLost(
                    "job lease changed during capacity retry")
        finally:
            probe.reset()
        job["_cloudflare_capacity_spread"] = True
    else:
        # An id-less child's identity is its nonce; a fresh one is a new,
        # never-accepted call on (usually) another shard.
        job.pop("_cloudflare_sync_nonce", None)
    if lane == _cloudflare_lane(job.get("type")):
        job.pop("_cloudflare_lane", None)
    else:
        job["_cloudflare_lane"] = lane
    job["_cloudflare_admission_slot"] = slot
    state["routes"].append((lane, slot))
    return state


# A container that stopped during its own startup (CloudflareStartInterrupted)
# is started again under the same identity this many times before the claim
# spreads like any capacity refusal.
_START_RETRIES_SAME_IDENTITY = 2
# First relaunch after a refusal from a container that is draining for a
# rollout: its Durable Object starts a fresh container on the next launch.
_DRAINING_RELAUNCH_S = 3.0
# Relaunches of a read-only MCP call whose container Cloudflare lost mid-run.
_LOST_READ_RELAUNCHES = 2
# The executor's own refusal while it drains (http_server._draining_envelope).
_DRAINING_REFUSAL_TEXT = "is shutting down for a new release"
# The Worker's envelopes for an executor it lost while a call ran
# (cloudflare/src/index.ts abandonedEnvelope / expireExecutorLease).
_LOST_EXECUTOR_TEXT = ("Cloudflare lost the executor during this",
                       "Cloudflare container exited during",
                       # box/admission.py abandoned_envelope
                       "Box lost the executor during this",
                       "Box container exited during")


def _executor_was_draining(exc):
    return _DRAINING_REFUSAL_TEXT in str(exc)


def _lost_read_only_call(job, exc):
    """A read-only MCP call whose executor Cloudflare lost while it ran."""
    if job.get("type") != "mcp_tool" \
            or (job.get("payload") or {}).get("mutation") is not False:
        return False
    if getattr(exc, "failure_kind", None) != "transient_infrastructure" \
            or not getattr(exc, "retryable", False):
        return False
    text = str(exc)
    return any(marker in text for marker in _LOST_EXECUTOR_TEXT)


def _require_current_lease(job, what):
    probe = dbx.Db()
    try:
        if not probe.run(dbx.lease_is_current, job["id"],
                         job.get("total_claims")):
            raise dbx.JobLeaseLost(f"job lease changed during {what}")
    finally:
        probe.reset()


def _run_cloudflare_with_capacity_wait(job):
    """Wait only after a provider proves this fenced call was not accepted.

    Ambiguous launches still reconnect in _run_cloudflare. Never repeat them
    and never wait after a terminal compute failure. A paid synchronous
    caller does not wait on a busy shard; it retries a few times on fresh,
    never-accepted identities (other shards) with short jittered backoff.
    When Cloudflare cannot provide a container at all, the same claim moves
    across Durable Objects and suitable lanes (_retry_after_capacity_refusal)
    within a bounded window. Dispatcher heartbeats continue during admission.
    """
    queued = job.get("id") is not None
    wait_s = config.CLOUDFLARE_BUSY_WAIT_S if queued else 0
    rollout_wait_s = config.CLOUDFLARE_ROLLOUT_WAIT_S if queued else 0
    modal_alternate = bool(
        config.CLOUDFLARE_MODAL_FALLBACK and config.MODAL_EXECUTOR_ENABLED
        and job.get("type") in config.MODAL_EXECUTOR_TYPES)
    if modal_alternate:
        wait_s = 0  # A configured alternate can serve it immediately.
        rollout_wait_s = 0
    started = time.monotonic()
    deadline = started + wait_s
    rollout_deadline = started + rollout_wait_s
    delay = 2.0
    rollout_delay = 20.0
    rollout_refusals = 0
    sync_busy_retries = 0
    start_retries = 0
    lost_read_relaunches = 0
    refused_shards = set()
    capacity = None
    # No new launch starts after this point. It is measured from the first
    # launch and never exceeds the job's own provider budget; an id-less
    # child also stays inside the margin its parent MCP lease reserves above
    # the child's lease, so a late successful route cannot outlive the
    # parent that waits for it.
    capacity_window = min(config.CLOUDFLARE_CAPACITY_WAIT_S,
                          config.cloudflare_timeout_for(job.get("type")))
    if not queued:
        capacity_window = min(capacity_window,
                              config.CLOUDFLARE_MCP_CHILD_MARGIN_S - 60)
    capacity_end = started + max(0.0, capacity_window)
    while True:
        try:
            return _run_cloudflare(job)
        except CloudflareStartInterrupted as exc:
            # The Durable Object's container stopped while it was being
            # started (a rollout); nothing ran. Its next start is a fresh
            # container, so retry the same identity first (it keeps the
            # project's shard and session), then spread like capacity.
            if start_retries < _START_RETRIES_SAME_IDENTITY:
                start_retries += 1
                pause = random.uniform(0.5, 1.5) * start_retries
                print(f"[dispatcher] {job.get('type')} {job.get('id')}: "
                      f"{_short_reason_detail(exc, 120)}; nothing ran, "
                      f"starting it again in {pause:.1f}s", flush=True)
                time.sleep(pause)
                if queued:
                    _require_current_lease(job, "startup retry")
                continue
            capacity = _retry_after_capacity_refusal(
                job, exc, capacity, queued, capacity_end)
            continue
        except CloudflareCapacityUnavailable as exc:
            capacity = _retry_after_capacity_refusal(
                job, exc, capacity, queued, capacity_end)
            continue
        except CloudflareTerminalFailure as exc:
            if getattr(exc, "failure_kind", None) == \
                    "provider_rollout_pending":
                # The executor checked this job against its own release
                # before any work and refused it (worker/skew_guard.py), or
                # it was draining for a new release. Nothing ran; that
                # identity is terminal. Wait inside this claim for the
                # rollout and relaunch on a fresh identity.
                slot = _next_rollout_slot(job)
                remaining = rollout_deadline - time.monotonic()
                if not queued or slot is None or remaining <= 0:
                    raise _deploy_in_progress(job, exc) from exc
                dbx.unmark_remote_owned(job["id"])
                rollout_refusals += 1
                # A draining executor (SIGTERM'd by the rollout) refused
                # only because it is exiting: its shard starts a fresh
                # container on the next launch, so relaunch at once rather
                # than holding the user's call 20 s per refusal. A release
                # that cannot run this job waits for the rollout.
                pause = (_DRAINING_RELAUNCH_S
                         if _executor_was_draining(exc) and
                         rollout_refusals <= 2
                         else max(rollout_delay, 20.0))
                if pause > _DRAINING_RELAUNCH_S:
                    rollout_delay = max(rollout_delay, 20.0)
                print(f"[dispatcher] {job.get('type')} {job.get('id')}: "
                      f"{_short_reason_detail(exc, 160)}; relaunching as "
                      f"cf-alt{slot} in {min(pause, remaining):.0f}s",
                      flush=True)
                time.sleep(min(pause, remaining))
                if pause > _DRAINING_RELAUNCH_S:
                    rollout_delay = min(rollout_delay * 1.5, 120.0)
                probe = dbx.Db()
                try:
                    if not probe.run(dbx.lease_is_current, job["id"],
                                     job.get("total_claims")):
                        raise dbx.JobLeaseLost(
                            "job lease changed during rollout wait")
                finally:
                    probe.reset()
                job["_cloudflare_rollout_spread"] = True
                job["_cloudflare_admission_slot"] = slot
                continue
            if queued and _lost_read_only_call(job, exc) \
                    and lost_read_relaunches < _LOST_READ_RELAUNCHES:
                # Cloudflare lost the container while a READ-ONLY MCP call
                # ran (a rollout's kill after its drain window, a host
                # failure). The Worker already fenced that container; a read
                # changes nothing, so run it again under a fresh identity of
                # this claim instead of failing the caller's one attempt
                # (job 68884, 14 Oct). The call is releasable again meanwhile:
                # re-running a read on the next dispatcher is just as safe.
                slot = _next_rollout_slot(job)
                if slot is not None:
                    lost_read_relaunches += 1
                    dbx.unmark_remote_owned(job["id"])
                    print(f"[dispatcher] {job.get('type')} {job.get('id')}: "
                          f"{_short_reason_detail(exc, 160)}; read-only, "
                          f"relaunching as cf-alt{slot}", flush=True)
                    time.sleep(random.uniform(0.5, 1.5))
                    _require_current_lease(job, "lost-read relaunch")
                    job["_cloudflare_rollout_spread"] = True
                    job["_cloudflare_admission_slot"] = slot
                    continue
            # A startup Cloudflare abandoned before /run is the same "no
            # container could be started" outcome, already terminal under
            # this identity; the next route uses a new one.
            if getattr(exc, "failure_kind", None) != \
                    "provider_start_abandoned":
                raise
            if queued:
                dbx.unmark_remote_owned(job["id"])
            capacity = _retry_after_capacity_refusal(
                job, exc, capacity, queued, capacity_end)
            continue
        except (CloudflareCapacityBusy, CloudflareRolloutPending) as exc:
            rollout = isinstance(exc, CloudflareRolloutPending)
            # Only an explicit pre-launch busy refusal permits a different
            # slot. Accepted/ambiguous calls keep their identity and lease.
            # Preserve project affinity on the first try, but don't make one
            # occupied shard strand a short preview while the pool is idle.
            slot = job.get('_cloudflare_admission_slot', 0)
            if not rollout and queued and not modal_alternate:
                # A busy shard is one occupied Durable Object of a pool
                # that usually has idle ones: an index burst hashed 14 jobs
                # onto 8 batch shards and each collision waited up to 120 s
                # on its own shard while others sat empty. Hop to an
                # identity that lands on a shard not yet refused, at once
                # for work with no warm state to keep, after a short wait
                # for an MCP tool (its project shard holds the session).
                refused_shards.add(_cloudflare_shard_index(
                    _cloudflare_lane_for(job), _cloudflare_call_id(job)))
                waited = time.monotonic() - started
                if waited >= _busy_hop_after_s(job):
                    hop = _busy_hop_slot(job, refused_shards)
                    if hop is not None:
                        job["_cloudflare_capacity_spread"] = True
                        job['_cloudflare_admission_slot'] = hop
                        continue
            if not rollout and slot < 2 and _cloudflare_alternate_safe(job):
                job['_cloudflare_admission_slot'] = slot + 1
                continue
            if not rollout and not queued and not modal_alternate \
                    and sync_busy_retries < config.CLOUDFLARE_SYNC_BUSY_RETRIES:
                # The 429 stored nothing under the refused id, so it was never
                # accepted. A new nonce is a new identity on another shard.
                sync_busy_retries += 1
                job.pop("_cloudflare_sync_nonce", None)
                time.sleep(random.uniform(0.5, 1.5)
                           * (2 ** (sync_busy_retries - 1)))
                continue
            remaining = (rollout_deadline if rollout else deadline) - time.monotonic()
            if remaining <= 0:
                if rollout:
                    raise _deploy_in_progress(job, exc) from exc
                raise
            if rollout:
                rollout_refusals += 1
                # Every image carries the skew guard, so a readiness refusal
                # is now almost always a container draining for the rollout,
                # which the Worker has just retired: the next start is a
                # fresh one. Retry soon once; after that give staged
                # containers time to retire rather than waking the old image
                # continuously during its rollout grace.
                delay = (_DRAINING_RELAUNCH_S if rollout_refusals == 1
                         else max(delay, 15.0))
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 60.0 if rollout else 20.0)
            probe = dbx.Db()
            try:
                if not probe.run(dbx.lease_is_current, job["id"],
                                 job.get("total_claims")):
                    raise dbx.JobLeaseLost("job lease changed during admission wait")
            finally:
                probe.reset()


# Outcomes of a box launch that prove nothing ran: hold the job and ask again.
_BOX_NOTHING_RAN_KINDS = frozenset({
    "provider_rollout_pending", "provider_start_abandoned",
    "provider_capacity_unavailable"})


# A box slot's scratch is the box's one shared disk: "needs about 31 GB of
# scratch and only 22 GB is free" there is the other jobs' and caches'
# bytes, which the cleaner and finishing jobs give back, not a property of
# the job (on Cloudflare it is the lane's fixed disk, hence executor_capacity
# and no retry). Raised before any download, so nothing ran (R1 chaos, 30 Oct
# 2026: a final admitted at 21 GB free failed instead of waiting). Only a
# need no box could ever offer is still the job's honest failure.
_BOX_SCRATCH_NEED = re.compile(
    r"needs about ([0-9.]+) GB of\s+scratch space.*only ([0-9.]+) GB is free",
    re.IGNORECASE | re.DOTALL)
_BOX_SCRATCH_WAIT_TYPES = frozenset({
    "index", "preview", "preview_check", "final", "filmstrip"})


def _box_scratch_wait(job, exc):
    """True when a box job refused for scratch space should wait instead."""
    if str(job.get("type") or "") not in _BOX_SCRATCH_WAIT_TYPES:
        return False
    if "no space left on device" in str(exc).lower():
        # The shared disk filled DURING the run (ENOSPC from ffmpeg or a
        # write): these types are idempotent re-runs (one artifact per EDL
        # version or source), and the disk frees as other jobs finish.
        return True
    if getattr(exc, "failure_kind", None) != "executor_capacity":
        return False
    m = _BOX_SCRATCH_NEED.search(str(exc))
    if not m:
        return False
    try:
        need = float(m.group(1))
    except ValueError:
        return False
    return need <= config.BOX_SCRATCH_MAX_GB


def _box_backoff(attempt_s, streak):
    """A refusal that waited in admission's own queue (the box was full)
    asks again at once, keeping its place; a fast refusal (unreachable,
    updating, draining) backs off 2 s doubling to 30 s, jittered."""
    if attempt_s >= 20.0:
        return random.uniform(0.2, 0.8)
    return min(30.0, 2.0 * (2 ** min(streak, 4))) * random.uniform(0.75, 1.25)


def _box_hop_delay():
    """Asking the next box after a proven refusal: at once, jittered."""
    return random.uniform(0.1, 0.4)


def _box_route(job, order, at):
    """Point this dispatch at box ``order[at]`` (its identity and wait)."""
    box_id, home = order[at]
    job["_box_id"] = box_id
    if home:
        job.pop("_box_wait_s", None)
    else:
        job["_box_wait_s"] = min(float(config.BOX_ADMISSION_WAIT_S),
                                 box_routing.overflow_wait_s())


def _run_box_with_wait(job):
    """Run one call on the owner's render box; wait, never fail, for room.

    The owner's rule for the box: no Cloudflare (or any) fallback, and a job
    is never failed because capacity was busy, the box was updating, or it
    was briefly unreachable. Every outcome handled here is proven pre-/run
    (a refusal, a fenced lost launch, a skew-guard or drain refusal), so
    asking again can never run anything twice:

    * a queue job waits inside its claim (lease re-checked, heartbeats from
      the dispatcher) for up to BOX_INCLAIM_WAIT_S, then goes back to the
      durable Postgres queue unspent (BoxWaiting -> db.defer_box_wait),
      keeping its queue order;
    * a synchronous child (frames, a capture) waits within the margin its
      parent's lease reserves, then reports "no capacity" to that parent
      like any child failure;
    * a read-only MCP call whose container the box lost mid-run is run
      again under a fresh identity on the same box (a read changes nothing).

    Box admission orders waiting calls customers > trial > owner factory.

    With two boxes (box_routing ``boxes``) the job asks its home box first;
    a refusal that proves nothing ran there moves the SAME claim to the next
    box at once, under that box's own call identity (``bx-h2-...``). This is
    Cloudflare's shard hop: the refused identity is terminal and its ledger
    row closed before the new one is recorded, the new identity was never
    accepted anywhere, the lease is re-checked first, and the executor's
    ownership fence runs only the call the ledger names. An ambiguous launch
    never moves: it reconnects to its own box. After every box of the round
    refused, the single-box backoff applies. Children stay on their parent's
    box (inside a slot there is only that box).
    """
    job["_executor_target"] = "box"
    queued = job.get("id") is not None
    order = box_routing.candidates(job)
    at = 0
    _box_route(job, order, at)
    started = time.monotonic()
    window = (config.BOX_INCLAIM_WAIT_S if queued else
              max(30.0, config.CLOUDFLARE_MCP_CHILD_MARGIN_S - 60))
    streak = 0
    refusals = 0
    lost_reads = 0
    alarmed = False
    round_attempt_s = 0.0
    while True:
        attempt_started = time.monotonic()
        try:
            return _run_cloudflare(job)
        except CloudflareLaunchUnavailable as exc:
            reason = exc
        except CloudflareTerminalFailure as exc:
            kind = getattr(exc, "failure_kind", None)
            if kind in _BOX_NOTHING_RAN_KINDS:
                reason = exc
            elif queued and _box_scratch_wait(job, exc):
                # This claim's call identity is terminal now; the next claim
                # is a new one. Hold briefly (the disk frees as jobs finish
                # and the cleaner runs), then back to the queue unspent.
                dbx.unmark_remote_owned(job["id"])
                print(f"[dispatcher] box {job.get('type')} {job.get('id')}: "
                      f"{_short_reason_detail(exc, 160)}; the box's shared "
                      "disk is short, waiting for room", flush=True)
                time.sleep(random.uniform(20.0, 40.0))
                _require_current_lease(job, "box scratch wait")
                raise BoxWaiting(
                    f"The render box's disk had no room for this "
                    f"{job.get('type')} yet ({_short_reason_detail(exc, 140)})"
                    "; nothing ran. It waits in the queue and starts as soon "
                    "as the box has room.") from exc
            elif queued and _lost_read_only_call(job, exc) \
                    and lost_reads < _LOST_READ_RELAUNCHES:
                slot = _next_rollout_slot(job) or (lost_reads + 1)
                lost_reads += 1
                dbx.unmark_remote_owned(job["id"])
                print(f"[dispatcher] box {job.get('type')} {job.get('id')}: "
                      f"{_short_reason_detail(exc, 160)}; read-only, "
                      f"relaunching as bx-alt{slot}", flush=True)
                time.sleep(random.uniform(0.5, 1.5))
                _require_current_lease(job, "lost-read relaunch")
                job["_cloudflare_rollout_spread"] = True
                job["_cloudflare_admission_slot"] = slot
                continue
            else:
                raise
        attempt_s = time.monotonic() - attempt_started
        refusals += 1
        round_attempt_s = max(round_attempt_s, attempt_s)
        hop = at + 1 < len(order)
        if not hop:
            # Every box of this round refused (one box: every refusal).
            streak = 0 if round_attempt_s >= 20.0 else streak + 1
        if queued:
            dbx.unmark_remote_owned(job["id"])
        elapsed = time.monotonic() - started
        delay = (_box_hop_delay() if hop
                 else _box_backoff(round_attempt_s, streak))
        if elapsed + delay > window:
            what = str(job.get("type") or "job")
            if queued:
                raise BoxWaiting(
                    f"The render box had no room for this {what} for "
                    f"{elapsed:.0f}s ({_short_reason_detail(reason, 140)}); "
                    "nothing ran. It waits in the queue and starts as soon "
                    "as the box has room.") from reason
            raise CloudflareCapacityUnavailable(
                f"The render box had no room for this {what} within "
                f"{elapsed:.0f}s ({_short_reason_detail(reason, 140)}); "
                "nothing ran and nothing changed; it is safe to retry.") \
                from reason
        if not alarmed and elapsed >= config.BOX_ALARM_AFTER_S:
            alarmed = True
            owner_alarm(
                "box_wait_alarm",
                f"Render box: {job.get('type')} job {job.get('id')} (user "
                f"{job.get('user_id')}) has waited {elapsed:.0f}s for a "
                f"slot: {_short_reason_detail(reason, 160)}",
                throttle_s=900)
        if refusals == 1 or refusals % 10 == 0:
            where = (f" on {_job_box(job)}, asking {order[at + 1][0]}"
                     if hop else "")
            print(f"[dispatcher] box {job.get('type')} {job.get('id')}: "
                  f"{_short_reason_detail(reason, 140)}; nothing ran{where}, "
                  f"waiting (asked {refusals}x over {elapsed:.0f}s)",
                  flush=True)
        time.sleep(delay)
        if queued:
            _require_current_lease(job, "box wait")
        if len(order) > 1:
            at = at + 1 if hop else 0
            if not hop:
                round_attempt_s = 0.0
            _box_route(job, order, at)
        else:
            round_attempt_s = 0.0


def _move_stale_local(job):
    """A job stamped "local" by an older release, now that a fleet exists."""
    fallback = fallback_provider(job)
    if not fallback or job.get("id") is None:
        return None
    probe = dbx.Db()
    try:
        moved = probe.run(dbx.replace_local_execution_provider, job["id"],
                          job.get("total_claims"), fallback,
                          job.get("_execution_shape") or {})
    finally:
        probe.reset()
    if not moved:
        return None
    payload = dict(job.get("payload") or {})
    payload["execution_provider"] = moved
    job["payload"] = payload
    owner_alarm("executor_routing_alarm",
                f"{job.get('type')} job {job.get('id')} was stamped 'local'; "
                f"moved to {moved}", throttle_s=60)
    return moved


def _run_remote(job, url_override=None, modal_function=None):
    provider = desired_execution_provider(job) if url_override is None \
        else "cloud_run"
    if provider == "local" and url_override is None and remote_configured():
        provider = _move_stale_local(job) or "local"
    if provider == "box":
        # No fallback, by the owner's rule: the box path only ever waits.
        return _run_box_with_wait(job)
    if provider == "cloudflare":
        try:
            return _run_cloudflare_with_capacity_wait(job)
        except CloudflareLaunchUnavailable as exc:
            if not (config.CLOUDFLARE_MODAL_FALLBACK
                    and config.MODAL_EXECUTOR_ENABLED
                    and str(job.get("type") or "") in
                    config.MODAL_EXECUTOR_TYPES
                    and fallback_version_ok("modal", job)):
                raise
            print(f"[dispatcher] {exc}; launching the same fenced job on "
                  "Modal before any Cloudflare call was accepted",
                  flush=True)
            return _run_modal(job, modal_function)
        except CloudflareTerminalFailure as exc:
            # Capacity/budget failures are explicitly about this provider and
            # can be solved by a differently sized/billed alternate even
            # though replaying the same provider is non-retryable. Every other
            # kind must also carry the executor's retryable=true decision.
            # Without that second gate, an MCP precondition such as "wait for
            # indexing" was classified unknown/non-retryable, then pointlessly
            # replayed on Modal after Cloudflare had already given the correct
            # deterministic answer.
            # Never "provider_capacity_unavailable": this job's own capacity
            # refusal is a CloudflareLaunchUnavailable (handled above), so a
            # terminal envelope of that kind is always a NESTED child's
            # refusal reported by a parent that already ran (an MCP tool or
            # Studio turn, possibly after it changed the project). Replaying
            # that parent elsewhere would run it twice.
            provider_switch_kinds = {
                "executor_capacity", "provider_budget_exhausted",
                "provider_start_abandoned", "executor_memory",
            }
            retryable_fallback_kinds = {
                "transient_infrastructure", "stalled_io", "media_command",
                "unknown",
            }
            kind = str(getattr(exc, "failure_kind", "unknown"))
            fallback_allowed = kind in provider_switch_kinds or (
                bool(getattr(exc, "retryable", True))
                and kind in retryable_fallback_kinds)
            if not (config.CLOUDFLARE_MODAL_FALLBACK
                    and config.MODAL_EXECUTOR_ENABLED
                    and str(job.get("type") or "") in
                    config.MODAL_EXECUTOR_TYPES
                    and fallback_allowed
                    and fallback_version_ok("modal", job)):
                raise
            # An id-less synchronous call has no queue lease to replace. The
            # named Durable Object is already terminal, which is the complete
            # proof needed before its one bounded Modal fallback.
            if job.get("id") is None:
                print(f"[dispatcher] synchronous Cloudflare call ended with "
                      f"{kind}; retrying once on Modal", flush=True)
                return _run_modal(job, modal_function)
            # The Durable Object has a terminal envelope. Confirm the queue
            # lease is still ours before replacing its terminal provider
            # ledger with a Modal call on the same immutable claim.
            probe = dbx.Db()
            try:
                current = probe.run(dbx.get_job, job.get("id"))
                if not current or current.get("state") != "running" or \
                        current.get("total_claims") != job.get("total_claims"):
                    raise exc

                # The executor normally closes this exact ledger identity
                # before returning its terminal envelope. Do it again from
                # the dispatcher and verify the terminal fence before Modal
                # is allowed to reserve the same queue claim. This covers a
                # database restart during the executor's best-effort close;
                # without it Modal could be accepted but then correctly
                # rejected by the still-active Cloudflare ownership row.
                call_id = _cloudflare_call_id(job)
                closed = probe.run(
                    dbx.finish_remote_execution, job["id"],
                    job.get("total_claims"), "failed", exc,
                    "cloudflare", call_id)
                existing = probe.run(dbx.get_remote_execution, job["id"])
                if not closed and existing is None:
                    # The original pre-launch ledger write can itself have
                    # coincided with a database recovery. The named Durable
                    # Object is now proven terminal, so materialize and close
                    # that exact identity; no second compute is authorized by
                    # this bookkeeping repair.
                    recorded = _record_remote_execution_with_retry(
                        probe, job, "cloudflare", call_id,
                        _cloudflare_lane_for(job),
                        config.cloudflare_timeout_for(job.get("type")) + 60)
                    if recorded:
                        closed = probe.run(
                            dbx.finish_remote_execution, job["id"],
                            job.get("total_claims"), "failed", exc,
                            "cloudflare", call_id)
                        existing = probe.run(
                            dbx.get_remote_execution, job["id"])
                terminal_identity = bool(existing) and \
                    existing.get("total_claims") == job.get("total_claims") \
                    and existing.get("provider") == "cloudflare" \
                    and str(existing.get("call_id")) == call_id \
                    and existing.get("state") in {"failed", "cancelled"}
                if not (closed or terminal_identity):
                    raise exc
            finally:
                probe.reset()
            print(f"[dispatcher] Cloudflare call ended with {kind}; "
                  "retrying the same fenced lease once on Modal", flush=True)
            return _run_modal(job, modal_function)
    if provider == "local":
        raise RemoteExecutorError(
            f"no remote executor is configured for {job.get('type')}")
    if provider == "modal":
        try:
            return _run_modal(job, modal_function)
        except ModalLaunchUnavailable as exc:
            # Submission was rejected before a Modal call id existed. A job
            # stamped before the Cloudflare cutover can therefore move safely
            # to Cloudflare under the same queue lease. Once either provider
            # has an active ledger row this replacement fails closed.
            if job.get("id") is not None \
                    and config.CLOUDFLARE_EXECUTOR_ENABLED \
                    and config.CLOUDFLARE_EXECUTOR_URL:
                probe = dbx.Db()
                try:
                    shape = (job.get("_execution_shape") or
                             (job.get("payload") or {}).get(
                                 "execution_shape") or {})
                    if not shape and str(job.get("type") or "") not in {
                            "agent_turn", "mcp_tool", "shorts_plan"}:
                        shape = dbx._json_safe(probe.run(
                            dbx.project_execution_shape,
                            job.get("project_id"),
                            (job.get("payload") or {}).get("asset_id")) or {})
                        job["_execution_shape"] = shape
                    replaced = None
                    if _cloudflare_selected(job):
                        replaced = probe.run(
                            dbx.replace_execution_provider_before_launch,
                            job["id"], job.get("total_claims"), "modal",
                            "cloudflare", shape)
                finally:
                    probe.reset()
                if replaced == "cloudflare":
                    payload = dict(job.get("payload") or {})
                    payload["execution_provider"] = "cloudflare"
                    job["payload"] = payload
                    print(f"[dispatcher] {exc}; moving the unlaunched "
                          "Modal-stamped lease to Cloudflare", flush=True)
                    return _run_cloudflare(job)
            if (config.execution_policy_for(job) == "redesign"
                    or not config.MODAL_CLOUD_RUN_FALLBACK):
                raise
            print(f"[dispatcher] {exc}; using Cloud Run launch fallback",
                  flush=True)
    return _run_cloud(job, url_override=url_override)


def capture_available():
    """Is there an executor to run web captures on? (round 61)

    Chromium is baked into the same image the executor runs, so this is purely
    "is the executor configured". When it is not, the caller falls back to
    recording locally — which is what shipped before and is correct on a
    single-box deployment; it is only the LARGE dispatcher-plus-executor
    deployment where the browser has to move.
    """
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "capture" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_capture_remote(project_id, payload, user_id=None):
    """Record a web page on the executor and return record()'s dict, with
    `storage_key` in place of `path` (the bytes never come back here).

    Not a queued job: this is called synchronously from inside an agent turn,
    so there is no row to claim and no id. _run_remote only reads the fields
    below, and the executor's runner only reads project_id and payload.
    """
    return _run_remote({"id": None, "type": "capture",
                        "project_id": project_id, "user_id": user_id,
                        "attempts": 0, "payload": payload})


def fetch_available():
    """Whether a different executor egress can acquire a blocked URL."""
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 {"fetch", "search"}.issubset(
                     config.CLOUDFLARE_SYNCHRONOUS_TYPES)))


def fetch_bytes_available():
    """Whether any configured alternate has not failed a real-byte probe.

    Unknown is allowed during rollout; a diagnostic outage never disables a
    capability.  Once every configured provider has an explicit failed byte
    verdict, however, making the user wait through the same known wall is not
    resilience. A successful post-proxy probe turns this back on by itself.
    """
    import ytaccess

    states = []
    if config.CLOUDFLARE_EXECUTOR_ENABLED \
            and config.CLOUDFLARE_EXECUTOR_URL:
        states.append(ytaccess.provider_youtube_ok("cloudflare"))
    if config.REMOTE_EXECUTOR_URL:
        states.append(ytaccess.provider_youtube_ok("cloud_run"))
    if config.MODAL_EXECUTOR_ENABLED:
        states.append(ytaccess.provider_youtube_ok("modal"))
    if not states:
        return False
    return True if any(s is True for s in states) else any(s is None
                                                            for s in states)


def _youtube_egress_override(job):
    """The owner's temporary YouTube exception for the box, OFF by default.

    YouTube bot-walls the box's network for most uploads (E1, 30 Oct 2026:
    the customers' 30-day sample, every player client, PO tokens, IPv4 and
    the whole IPv6 /64). With app_kv box_routing ``"youtube_egress":
    "cloudflare"`` (owner decision (c)), a fetch child whose URL is a YouTube
    page leaves through the Cloudflare executor instead, even where its stage
    runs on the box. Searches work from the box and stay there; every other
    fetch stays on the box. It needs a Cloudflare URL in this process (box
    slots get CLOUDFLARE_EXECUTOR_URL from box-provision; it is inert while
    CLOUDFLARE_EXECUTOR_ENABLED=0). The other two decisions need no routing:
    (a) cookies are the app_kv row ytdlp_cookies, (b) a proxy is the
    YTDLP_PROXY secret, both used by yt-dlp on the box itself.
    """
    if str(job.get("type") or "") != "fetch" \
            or not config.CLOUDFLARE_EXECUTOR_URL:
        return False
    try:
        mode = str((box_routing.routing() or {}).get("youtube_egress")
                   or "box").strip().lower()
    except Exception:
        return False
    if mode != "cloudflare":
        return False
    import ytaccess
    return ytaccess.is_youtube_url((job.get("payload") or {}).get("url"))


def _run_across_media_egress(job):
    """Run a safe stateless media operation through independent providers.

    Cloudflare, Cloud Run and the optional Modal rollback use the same
    stateless runner but leave the internet through different networks. An
    explicit YouTube access wall advances to the next configured provider; a
    content verdict such as private/removed does not.
    Transport failure also earns the other provider, because no successful
    response means the caller has no usable storage key (a possible orphan is
    reclaimed with ordinary scratch/fetched-object lifecycle cleanup).

    The render box is the ONLY provider for a child its routing selects
    (always, inside a box slot): no Cloudflare or Modal fallback, by the
    owner's rule. Before this, a box slot (CLOUDFLARE_EXECUTOR_ENABLED=0,
    no Modal, no Cloud Run) had no provider at all, so every fetch_url,
    search and add_stock_media there answered "no alternate media-fetch
    executor is set". The single exception is the owner's YouTube switch
    (_youtube_egress_override), off by default.
    """
    youtube_cf = _youtube_egress_override(job)
    providers = []
    if box_routing.selected(job) and not youtube_cf:
        # Waits in box admission (never fails for capacity); nothing else.
        providers.append(("box", lambda: _run_box_with_wait(job)))
    else:
        cloudflare_primary = youtube_cf or _cloudflare_selected(job)
        if cloudflare_primary:
            # Same admission policy as every other id-less child: a provably
            # unaccepted busy shard retries on a fresh identity first.
            providers.append(("cloudflare",
                              lambda: _run_cloudflare_with_capacity_wait(job)))
        if config.MODAL_EXECUTOR_ENABLED and (
                not cloudflare_primary or config.CLOUDFLARE_MODAL_FALLBACK):
            providers.append(("modal", lambda: _run_modal(
                job, function_override="egress")))
        # Keep the old endpoint only as an explicitly enabled rollback; never
        # pay its latency before the selected provider.
        if config.REMOTE_EXECUTOR_URL \
                and config.execution_policy_for(job) != "redesign" and (
                not config.MODAL_EXECUTOR_ENABLED
                or config.MODAL_CLOUD_RUN_FALLBACK):
            providers.append(("cloud_run", lambda: _run_cloud(job)))
    if not providers:
        raise RemoteExecutorError("no alternate media-fetch executor is set")

    last_result, errors = None, []
    for name, invoke in providers:
        try:
            result = invoke()
        except Exception as exc:
            errors.append(f"{name}: {str(exc)[:220]}")
            continue
        if not isinstance(result, dict):
            errors.append(f"{name}: invalid fetch response")
            continue
        result["fetch_provider"] = name
        if result.get("ok"):
            return result
        last_result = result
        if not result.get("access_blocked"):
            return result
    if last_result is not None:
        if errors:
            last_result["provider_errors"] = errors
        return last_result
    raise RemoteExecutorError("; ".join(errors) or
                              "all alternate media executors failed")


def run_fetch_remote(project_id, payload, user_id=None):
    """Fetch and store media through the first egress that can reach it."""
    return _run_across_media_egress({
        "id": None, "type": "fetch", "project_id": project_id,
        "user_id": user_id, "attempts": 0, "payload": payload})


def run_search_remote(project_id, payload, user_id=None):
    """Discover named YouTube media through alternate egress providers."""
    return _run_across_media_egress({
        "id": None, "type": "search", "project_id": project_id,
        "user_id": user_id, "attempts": 0, "payload": payload})


def stock_acquire_available():
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "stock_acquire" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_stock_acquire_remote(project_id, payload, user_id=None):
    """Acquire/probe/review stock bytes in the idempotent egress lane.

    The candidate travels as JSON. A caller may hold it with things only its
    own process can use (the Director keeps each thumbnail, decoded, on it):
    those stay here. One such value used to refuse the whole request, so from
    7 Nov to 26 Dec 2026 no found picture reached any customer's first film.
    """
    payload = dict(payload or {})
    if isinstance(payload.get("item"), dict):
        payload["item"] = {k: v for k, v in payload["item"].items()
                           if _travels(v)}
    return _run_across_media_egress({
        "id": None, "type": "stock_acquire", "project_id": project_id,
        "user_id": user_id, "attempts": 0, "payload": payload})


def _travels(value):
    """Whether a value can cross to another container as JSON."""
    try:
        json.dumps(value)
        return True
    except (TypeError, ValueError):
        return False


def frames_available():
    """Is there an executor to decode a stored original on? (round 62)

    Same contract as capture_available: purely "is the executor configured".
    With no executor there is only one box, and the local decode is what
    shipped before — correct for that deployment, fatal only beside a
    dispatcher whose job is to stay light.
    """
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "frames" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def _call_lease_s(job):
    """The execution lease of one call: an index's follows its source (#555),
    a proof's the windows it renders (#1355), a repaint's its frames (#93)."""
    if job.get("type") == "clean":
        payload = job.get("payload") or {}
        return config.clean_lease_s(payload.get("work"), payload.get("parent"))
    if job.get("type") == "preview_check":
        return config.proof_lease_s((job.get("payload") or {}).get("check_ranges"))
    if job.get("type") != "index":
        return config.cloudflare_timeout_for(job.get("type"))
    payload = job.get("payload") or {}
    shape = dict(payload.get("execution_shape") or {})
    asset_id, project_id = payload.get("asset_id"), job.get("project_id")
    if asset_id is not None and project_id is not None:
        # The shape is taken at enqueue, often before the upload's duration is
        # known; read the asset again now. Best effort: the shape stands in.
        reader = dbx.Db()
        try:
            shape.update(reader.run(dbx.project_execution_shape, project_id,
                                    asset_id=asset_id) or {})
        except Exception:  # noqa: BLE001
            pass
        finally:
            reader.reset()
    return config.index_lease_s(shape.get("max_duration_s"),
                                shape.get("total_bytes"))


def _run_again_past_a_lease(job):
    """A synchronous call the executor gave up on because its lease ran out
    while a slot stalled or rolled. Nothing was kept from it and the envelope
    says retryable, so it runs once more here instead of costing the customer
    a model call and a failed request (#388)."""
    try:
        return _run_remote(dict(job))
    except Exception as exc:  # noqa: BLE001 - only this one message retries
        if "exceeded its executor lease" not in str(exc):
            raise
        print(f"[remote] {job['type']} retried past a lease: "
              f"{str(exc)[:160]}", flush=True)
        return _run_remote(dict(job))


def run_frames_remote(project_id, payload, user_id=None):
    """Extract stills from a stored object on the executor. Returns
    frameserve.run_frames_job's dict: per-time storage keys (None where a
    seek failed), errors, and the probed duration. Synchronous, no job row —
    the round-61 capture shape."""
    return _run_again_past_a_lease({"id": None, "type": "frames",
                                    "project_id": project_id,
                                    "user_id": user_id, "attempts": 0,
                                    "payload": payload})


def track_available():
    """Is there an executor to run quad tracking on? (round 63)

    Same contract as frames_available. Tracking decodes the WHOLE takeover
    window of what is usually a user's 4K original — the job class that has
    OOM-killed the dispatcher four times — so with no executor the caller
    keeps the static pin rather than attempting it locally."""
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "track" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_track_remote(project_id, payload, user_id=None):
    """Track a screen quad through a window of a stored object on the
    executor. Returns tracker.run_track_job's dict: {"quads", "quality"}.
    Synchronous, no job row — the round-61 capture shape."""
    return _run_remote({"id": None, "type": "track",
                        "project_id": project_id, "user_id": user_id,
                        "attempts": 0, "payload": payload})


def matte_available():
    """Is there an executor to build the text-behind matte on? (round 64)

    Same contract as frames_available. The matte reads only the 540p proxy,
    but the person model's forward passes are CPU compute the dispatcher
    cannot afford beside agent turns — with no executor the caller builds the
    photometric mask locally, which is exactly what shipped before."""
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "matte" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_matte_remote(project_id, payload, user_id=None):
    """Build the text-behind mask on the executor. Returns
    matte.measure_and_build's stats dict; on ok=True the mask is already at
    payload['out_key'] in storage. Synchronous, no job row — the round-61
    capture shape."""
    return _run_remote({"id": None, "type": "matte",
                        "project_id": project_id, "user_id": user_id,
                        "attempts": 0, "payload": payload})


def faces_available():
    """Can the face track for a follow run on the batch media lane? (Oct
    2026) Only through Cloudflare: the MCP and agent lanes that call it are
    Cloudflare containers, and a stale Render/Modal/Cloud Run type list must
    never route it somewhere that does not run follow.run_faces_job. False
    simply means the caller's own (cheaper, bounded) pass is the only one."""
    return box_routing.enabled() or bool(config.CLOUDFLARE_EXECUTOR_ENABLED
                and config.CLOUDFLARE_EXECUTOR_URL
                and "faces" in config.CLOUDFLARE_SYNCHRONOUS_TYPES)


def run_faces_remote(project_id, payload, user_id=None):
    """Measure a follow's face track on the batch media lane (4 vCPU).
    Returns follow.run_faces_job's dict: {ok, faces_version, frames,
    roi_times, uncovered, report}. Synchronous, no job row — the matte
    shape. Raises when Cloudflare is not the provider (the caller then
    relies on its own pass), never falls back to another provider."""
    job = {"id": None, "type": "faces", "project_id": project_id,
           "user_id": user_id, "attempts": 0, "payload": payload}
    if desired_execution_provider(job) == "box":
        return _run_box_with_wait(job)
    if desired_execution_provider(job) != "cloudflare":
        raise RemoteExecutorError(
            "the face track runs remotely only on Cloudflare")
    return _run_cloudflare_with_capacity_wait(job)


def sidecar_available():
    """Can sidecar analysis (worker/sidecars.py, track 0A) run remotely?
    Cloudflare only, like the follow's faces: the batch lane (or the dark
    vision lane once deployed) is the one place that holds the pinned
    models with CPU to spare. False means sidecars.ensure runs the job in
    this process only where no remote compute is configured at all (a
    single-box development setup); production never computes locally."""
    return box_routing.enabled() or bool(config.CLOUDFLARE_EXECUTOR_ENABLED
                and config.CLOUDFLARE_EXECUTOR_URL
                and "sidecar" in config.CLOUDFLARE_SYNCHRONOUS_TYPES)


def sidecar_slot(nonce):
    """The batch shard slot an id-less sidecar call lands on: the first 8 hex
    digits of its call digest modulo SIDECAR_SHARDS. cloudflare/src/index.ts
    (sidecarSlot) applies the same formula to the call id."""
    digest = hashlib.sha256(f"sidecar:sync:{nonce}".encode("utf-8")) \
        .hexdigest()[:20]
    return int(digest[:8], 16) % max(1, config.SIDECAR_SHARDS)


def _sidecar_nonce(slot):
    """A fresh synchronous-call nonce whose call id lands on ``slot``
    (_cloudflare_call_id hashes "sidecar:sync:<nonce>"), so a group of
    chunks spreads over distinct shards and a retry runs elsewhere."""
    want = int(slot) % max(1, config.SIDECAR_SHARDS)
    for _ in range(256):
        nonce = uuid.uuid4().hex
        if sidecar_slot(nonce) == want:
            return nonce
    return uuid.uuid4().hex


def _sidecar_skew(payload, why):
    return {"ok": False, "skew": True, "why": why,
            "chunks": {c.get("key"): {"status": "failed",
                                      "reason": "executor_skew",
                                      "retryable": False}
                       for c in payload.get("chunks") or []}}


def run_sidecar_remote(project_id, payload, user_id=None):
    """Run one sidecar group (analysis_jobs.run_sidecar_job) remotely.

    Synchronous, no job row — the matte/faces shape. The payload carries the
    model id/version/format this caller keyed the chunks with; the executor
    refuses a mismatch (the generalised version handshake), so a lane on
    other code can never write a manifest under these keys. ``slot`` picks
    the shard. While the vision lane is dark (or refuses before running),
    the batch lane serves it. Raises like every remote call; the sidecar
    launcher decides what a failure costs (one retry elsewhere)."""
    import faultinject
    if faultinject.fault("executor_skew"):
        return _sidecar_skew(payload, "injected executor_skew: the lane "
                             "reports other sidecar code")
    job = {"id": None, "type": "sidecar", "project_id": project_id,
           "user_id": user_id, "attempts": 0, "payload": payload}
    if desired_execution_provider(job) == "box":
        # One box batch pool: no vision lane and no shard slot to pick.
        return _run_box_with_wait(job)
    if desired_execution_provider(job) != "cloudflare":
        # Nothing was sent anywhere: a refusal, not a lost chunk. The
        # launcher leaves the chunks absent instead of spending both attempts
        # and fencing the windows off as failed for hours.
        import sidecars
        raise sidecars.SidecarUnavailable(
            "sidecar analysis runs remotely only on Cloudflare")
    if payload.get("slot") is not None:
        job["_cloudflare_sync_nonce"] = _sidecar_nonce(payload["slot"])
    try:
        return _run_cloudflare_with_capacity_wait(job)
    except CloudflareLaunchUnavailable:
        if _cloudflare_lane_for(job) != "vision":
            raise
    # Nothing ran on the vision lane (not deployed, or no capacity): the
    # degrade ladder's next rung is the batch lane, under a fresh identity.
    job["_cloudflare_lane"] = "batch"
    job.pop("_cloudflare_admission_slot", None)
    job["_cloudflare_sync_nonce"] = _sidecar_nonce(payload.get("slot") or 0)
    return _run_cloudflare_with_capacity_wait(job)


def smatch_available():
    """Is there an executor to run the takeover's guided content-lock on?
    (round 65d) Same contract as track_available — SIFT on 2048px frames of
    a user original OOM-killed the dispatcher the one time it ran there, so
    with no executor the caller refines on its small local frames only."""
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "smatch" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_smatch_remote(project_id, payload, user_id=None):
    """Match the takeover content against the filmed glass on the executor,
    guided by a vision read. Returns screenmatch.run_smatch_job's dict:
    {"match": {...} | None}. Synchronous, no job row."""
    return _run_remote({"id": None, "type": "smatch",
                        "project_id": project_id, "user_id": user_id,
                        "attempts": 0, "payload": payload})


def clean_available():
    """Is there an executor to run the erase/repaint pass on? (round 67)
    Same contract as track_available: the clean pass decodes AND re-encodes
    every frame of a user original inside an agent turn — the heaviest member
    of the job class that has OOM-killed the dispatcher repeatedly — so with
    an executor configured it never runs locally, and a remote failure is an
    honest refusal, never a local retry."""
    return box_routing.enabled() or bool(config.REMOTE_EXECUTOR_URL or config.MODAL_EXECUTOR_ENABLED or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "clean" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_clean_remote(project_id, payload, user_id=None):
    """Repaint erase regions (and/or run the cursor pass) on the executor.
    Returns inpaint.run_clean_job's dict — clean_video stats plus the
    before/after ink measurements and object sizes; on success both cleaned
    objects are already uploaded. Synchronous, no job row."""
    job = {"id": None, "type": "clean", "project_id": project_id,
           "user_id": user_id, "attempts": 0, "payload": payload}
    if (payload or {}).get("parent") == "mcp_tool" and 2 * _call_lease_s(job) > \
            config.cloudflare_timeout_for("mcp_tool"):
        return _run_remote(job)    # a second run would outlive the tool call
    return _run_again_past_a_lease(job)


def stems_available():
    """Is there a build that can separate stems? (round 97)

    Unlike the pure "is the executor configured" gates above, the demucs
    dependency exists only where it was baked into the image — so the honest
    answer comes from /health's features (executor_supports), or from this
    process's own import when there is no executor at all. None (executor
    unreachable) follows the round-53 rule: unknown is not "no"."""
    if not config.REMOTE_EXECUTOR_URL and not config.MODAL_EXECUTOR_ENABLED \
            and not (config.CLOUDFLARE_EXECUTOR_ENABLED and
                     config.CLOUDFLARE_EXECUTOR_URL) \
            and not box_routing.enabled():
        import stems
        return stems.available()
    return executor_supports("stems")


def run_stems_remote(project_id, payload, user_id=None):
    """Separate a stored source's audio into vocals/accompaniment on the
    executor (or locally when none is configured). Returns
    stems.run_stems_job's dict; both stems are already uploaded on ok.
    Synchronous, no job row — the round-61 capture shape."""
    job = {"id": None, "type": "stems", "project_id": project_id,
           "user_id": user_id, "attempts": 0, "payload": payload}
    if not config.REMOTE_EXECUTOR_URL and not config.MODAL_EXECUTOR_ENABLED \
            and not (config.CLOUDFLARE_EXECUTOR_ENABLED and
                     config.CLOUDFLARE_EXECUTOR_URL) \
            and not box_routing.enabled():
        import stems
        return stems.run_stems_job(None, job)
    return _run_remote(job)


def run_render_remote(worker_db, job):      # signature matches run_render_job
    provider = desired_execution_provider(job)
    if job.get("type") == "final" and provider not in {"cloudflare",
                                                        "modal", "box"}:
        try:
            return _launch_batch_and_wait(worker_db, job)
        except BatchUnavailable as exc:
            print(f"[dispatcher] batch final unavailable ({exc}); using "
                  "request executor for this job", flush=True)
    return _run_request_with_capacity_fallback(job)


def run_filmstrip_remote(worker_db, job):
    """Run timeline-art decoding on a scale-to-zero provider.

    Filmstrip jobs are queue-backed and therefore use the same durable Modal
    launch/fenced completion contract as renders. This intentionally bypasses
    percentage selection and Cloud Run fallback: a 4K asset filmstrip is the
    workload that OOM-killed the 512-MiB dispatcher, and Google is no longer a
    production execution target.
    """
    provider = desired_execution_provider(job)
    if provider in {"cloudflare", "box"}:
        return _run_remote(job)
    if not config.MODAL_EXECUTOR_ENABLED:
        raise ModalLaunchUnavailable(
            "Modal or Cloudflare is required for filmstrip compute")
    # The 2-core/2-GiB preview reservation is enough for two single-threaded
    # asset seeks while costing far less than the generic 8-GiB light lane.
    return _run_modal(job, function_override="preview")


def mcp_media_available():
    """Whether video bytes can be encoded away from the dispatcher."""
    return box_routing.enabled() or bool(config.MODAL_EXECUTOR_ENABLED or config.REMOTE_EXECUTOR_URL or
                (config.CLOUDFLARE_EXECUTOR_ENABLED and
                 config.CLOUDFLARE_EXECUTOR_URL and
                 "mcp_media" in config.CLOUDFLARE_SYNCHRONOUS_TYPES))


def run_mcp_media_remote(project_id, payload, user_id=None):
    """Run only the resolved MCP video encode on remote media compute.

    The dispatcher resolves/waits for a timeline preview first, then sends a
    stateless id-less call. Cloudflare is primary; the optional legacy Modal
    adapter remains usable only when Cloudflare is not selected.
    """
    if (payload or {}).get("tool") != "__media__":
        raise ValueError("MCP media offload accepts __media__ only")
    if config.WORKER_ROLE in {"executor", "batch_executor"}:
        # A media executor is the encode's destination. Sending it on again
        # recursed through every interactive shard (Aug 30-Oct 10 2026)
        # until Cloudflare refused a container; mcp_media.prepare encodes
        # locally there, so reaching this line is a bug, never a fallback.
        raise RemoteExecutorError(
            "a media executor must encode MCP media itself, not re-dispatch it")
    job = {"id": None, "type": "mcp_media", "project_id": project_id,
           "user_id": user_id, "attempts": 0, "payload": payload}
    if box_routing.selected(job):
        return _run_box_with_wait(job)
    if _cloudflare_selected(job):
        try:
            return _run_remote(job)
        except CloudflareLaunchUnavailable:
            # Nothing ran. The fenced fallback runs the same resolved encode
            # as its legacy mcp_tool shape, only where operators allow it.
            if not (config.CLOUDFLARE_MODAL_FALLBACK
                    and config.MODAL_EXECUTOR_ENABLED
                    and "mcp_tool" in config.MODAL_EXECUTOR_TYPES):
                raise
            print("[dispatcher] Cloudflare could not start the MCP media "
                  "encode; running it once on Modal", flush=True)
            return _run_modal(dict(job, type="mcp_tool"),
                              function_override="preview")
    if config.MODAL_EXECUTOR_ENABLED:
        legacy = dict(job, type="mcp_tool")
        return _run_modal(legacy, function_override="preview")
    if config.REMOTE_EXECUTOR_URL:
        return _run_cloud(dict(job, type="mcp_tool"))
    raise RemoteExecutorError("no MCP media executor is configured")


def run_index_remote(worker_db, job):       # signature matches run_index_job
    provider = desired_execution_provider(job)
    if provider not in {"cloudflare", "modal", "box"}:
        try:
            return _launch_batch_and_wait(worker_db, job)
        except BatchUnavailable as exc:
            print(f"[dispatcher] batch index unavailable ({exc}); using "
                  "request executor for this job", flush=True)
    return _run_request_with_capacity_fallback(job)


def _run_request_with_capacity_fallback(job):
    """Use the fast 16-GiB lane, preserving 32-GiB upload compatibility."""
    primary = _executor_url(job.get("type"))
    if desired_execution_provider(job) == "box":
        # The box has one pool per lane and no other provider behind it.
        return _run_remote(job)
    try:
        return _run_remote(job)
    except Exception as error:
        # An encode the kernel OOM-killed (executor_memory) is the same
        # verdict as a source that needs more room: the identical graph fits
        # only on the larger lane.
        is_capacity = getattr(error, "failure_kind", "") in (
            "executor_capacity", "executor_memory")
        definitely_missing = isinstance(error, RemoteServiceUnavailable)
        provider = desired_execution_provider(job)
        modal_capacity = (config.MODAL_EXECUTOR_ENABLED and is_capacity and (
            provider == "modal" or (
                provider == "cloudflare"
                and config.CLOUDFLARE_MODAL_FALLBACK)))
        cloud_sibling_fallback = primary \
            and primary != config.REMOTE_EXECUTOR_URL \
            and (is_capacity or definitely_missing)
        if modal_capacity or cloud_sibling_fallback:
            why = "source needs 32 GiB" if is_capacity else \
                "right-sized service is not deployed"
            print(f"[dispatcher] {job.get('type')} {why}; using heavy "
                  "request executor once", flush=True)
            if modal_capacity:
                return _run_modal(job, function_override="heavy")
            return _run_remote(job, url_override=config.REMOTE_EXECUTOR_URL)
        raise


def run_agent_remote(worker_db, job):       # signature matches run_agent_job
    remote_job = dict(job)
    created = job.get("created_at")
    if created is not None:
        try:
            remote_job["_queue_wait_s"] = round(max(
                0.0, (datetime.now(timezone.utc) - created).total_seconds()), 2)
        except (TypeError, ValueError):
            remote_job["_queue_wait_s"] = None
    return _run_remote(remote_job)


def run_mcp_remote(worker_db, job):         # signature matches run_mcp_job
    """Run external MCP orchestration in its own scale-to-zero pool.

    The queued job and monotonic lease make the launch durable. Any ffmpeg,
    acquisition, vision or generation requested by the tool is launched by
    that orchestrator onto the appropriate child function; none runs on the
    Render dispatcher.
    """
    # The immutable execution_provider stamp owns this decision.  Calling
    # Modal directly here made the queue log say Cloudflare while every MCP
    # turn still ran on Modal and silently consumed fallback budget.
    return _run_remote(job)


def run_shorts_remote(worker_db, job):      # signature matches shorts runner
    """Run story planning independently from Studio and MCP capacity."""
    return _run_remote(job)


def run_probe_remote(payload=None):
    """Launch the real-byte egress probe without using dispatcher network."""
    job = {"id": None, "type": "ytprobe", "project_id": None,
           "user_id": None, "attempts": 0, "payload": payload or {}}
    if box_routing.selected(job):
        return _run_box_with_wait(job)
    if _cloudflare_selected(job):
        return _run_remote(job)
    if config.MODAL_EXECUTOR_ENABLED:
        return _run_modal(job, function_override="probe")
    if config.REMOTE_EXECUTOR_URL:
        return _run_cloud(job)
    raise RemoteExecutorError("no remote egress probe is configured")

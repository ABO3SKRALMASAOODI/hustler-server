"""Worker-side object storage: stream downloads to disk, upload artifacts.
Media bytes only ever live on the worker's ephemeral disk during a job."""

import hashlib
import os
import shutil
import threading

import boto3
from botocore.config import Config
from boto3.s3.transfer import TransferConfig

try:  # imported HERE, not in the background readers below: a thread that
    # imports while the main thread is still importing can deadlock on the
    # module locks.
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:  # pragma: no cover — every worker image has psycopg2
    psycopg2 = RealDictCursor = None

import config
import io_telemetry
import kv_feed
import provider_creds
import storage_creds as creds
import storage_routing as routing


TRANSFER_CONFIG = TransferConfig(
    multipart_threshold=config.STORAGE_MULTIPART_THRESHOLD_MB * 1024 * 1024,
    multipart_chunksize=config.STORAGE_MULTIPART_CHUNK_MB * 1024 * 1024,
    max_concurrency=config.STORAGE_MULTIPART_CONCURRENCY,
    use_threads=config.STORAGE_MULTIPART_CONCURRENCY > 1,
)
LARGE_DOWNLOAD_CONFIG = TransferConfig(
    multipart_threshold=config.STORAGE_MULTIPART_THRESHOLD_MB * 1024 * 1024,
    multipart_chunksize=config.STORAGE_MULTIPART_CHUNK_MB * 1024 * 1024,
    max_concurrency=config.STORAGE_LARGE_DOWNLOAD_CONCURRENCY,
    use_threads=config.STORAGE_LARGE_DOWNLOAD_CONCURRENCY > 1,
)
UPLOAD_CONFIG = TransferConfig(
    multipart_threshold=config.STORAGE_MULTIPART_CHUNK_MB * 1024 * 1024,
    multipart_chunksize=config.STORAGE_MULTIPART_CHUNK_MB * 1024 * 1024,
    max_concurrency=config.STORAGE_UPLOAD_CONCURRENCY,
    use_threads=config.STORAGE_UPLOAD_CONCURRENCY > 1,
)


def _connection_config():
    # Socket inactivity, not a whole-file deadline: large healthy transfers
    # keep progressing. Botocore retries the failed part, not the whole film;
    # s3transfer aborts an incomplete multipart upload on terminal failure.
    return dict(connect_timeout=config.STORAGE_CONNECT_TIMEOUT_S,
                read_timeout=config.STORAGE_READ_TIMEOUT_S,
                max_pool_connections=max(
                    10, config.STORAGE_UPLOAD_CONCURRENCY,
                    config.STORAGE_LARGE_DOWNLOAD_CONCURRENCY + 2),
                retries={"mode": "standard", "total_max_attempts": 3})


def client():
    # Built under the process-wide build lock: concurrent first builds run
    # boto3's lazy imports at once and can deadlock (storage_routing).
    with routing.CLIENT_BUILD_LOCK:
        return _build_legacy_client()


def _build_legacy_client():
    return boto3.client(
        "s3",
        endpoint_url=config.S3_ENDPOINT,
        aws_access_key_id=config.S3_ACCESS_KEY_ID,
        aws_secret_access_key=config.S3_SECRET_ACCESS_KEY,
        region_name=config.S3_REGION,
        config=Config(signature_version="s3v4",
                      s3={"addressing_style": "path"},
                      **_connection_config()),
    )


# ── Which store (storage_routing.py: the provider-neutral move off R2) ─────
#
# client()/config.S3_BUCKET are the legacy store and stay exactly as they
# were. Every function below asks the router which store(s) an operation
# uses; in the default "legacy" mode, and in any process without S3_NEXT_*,
# that is the legacy store alone and the router never reads the database.

# The app_kv reads below (the mode, the sealed keys) run in background
# threads, never inside a job or a health probe, and each one is bounded
# anyway: a short connect, a short statement, and keepalives that end a dead
# peer's socket in seconds (db.connect's are sized for long-lived job
# connections: 10 s connect, ~60 s to notice a dead peer). The statement
# timeout is transaction-local (set_config), as db.Db arms it: Render's
# transaction-mode PgBouncer rejects startup options.
KV_CONNECT_TIMEOUT_S = 3
KV_STATEMENT_TIMEOUT_MS = 2000
_KV_KEEPALIVE = {"keepalives": 1, "keepalives_idle": 2,
                 "keepalives_interval": 1, "keepalives_count": 2}


def _kv_connect():
    if psycopg2 is None:
        raise RuntimeError("psycopg2 is not installed")
    conn = psycopg2.connect(config.DATABASE_URL,
                            cursor_factory=RealDictCursor,
                            connect_timeout=KV_CONNECT_TIMEOUT_S,
                            **_KV_KEEPALIVE)
    conn.autocommit = False
    return conn


def _fetch_kv(key):
    """One app_kv value, or None (also when the table does not exist yet,
    as db.kv_get). Runs in background threads, so it imports nothing."""
    conn = _kv_connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('statement_timeout', %s, true)",
                        (str(KV_STATEMENT_TIMEOUT_MS),))
            cur.execute("SELECT to_regclass('public.app_kv') AS t")
            if not (cur.fetchone() or {}).get("t"):
                return None
            cur.execute("SELECT value FROM app_kv WHERE key = %s", (key,))
            row = cur.fetchone()
        return row["value"] if row else None
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _fetch_routing_row():
    return _fetch_kv(routing.KV_KEY)


# The next store's keys: S3_NEXT_* from the environment, else the sealed
# app_kv row (storage_creds.py). creds.ENV is os.environ with that row filled
# in, so the router and every next-store client see one configuration.
creds.install(lambda: _fetch_kv(creds.KV_KEY))
# The model providers' keys travel the same way, and that row outranks the
# environment (provider_creds.py).
provider_creds.install(lambda: _fetch_kv(provider_creds.KV_KEY))


# The mode (kv_feed.py): ONE background reader per process, every
# STORAGE_ROUTING_TTL_S (30 s), only while the next store is configured. The
# router asks the feed on every call and gets the last good value at once
# (ttl_s=0: the feed is the cache), so no /health, render, download or upload
# ever waits on the database for the mode. Before the first read: the last
# mode this container saw (STORAGE_ROUTING_CACHE, fresh for
# STORAGE_ROUTING_CACHE_MAX_AGE_S: the mode lives in the very database whose
# outage makes the cache matter, so it cannot change meanwhile), else the
# router's default, 'legacy'. Router.mode() is unchanged: a mode past
# copy/dual_write still only takes effect in a process that has the next
# store's keys, else it runs legacy and reports degraded.

def _next_configured():
    return routing.store_config(routing.NEXT, creds.ENV) is not None


def _names_a_mode(raw):
    return raw is None or routing.parse_mode(raw) is not None


def _router_log(msg):
    # The feed says why the mode is unread (once per outage); the router's
    # own "unreadable" line for that case would only repeat it.
    if "NotReadYet" not in msg:
        _log(msg)


def _build_router(fetch, cache_path=None, env=None):
    """(feed, router) reading the mode through ``fetch`` in the background."""
    env = os.environ if env is None else env
    feed = kv_feed.Feed(
        fetch, name=routing.KV_KEY,
        ttl_s=float(env.get("STORAGE_ROUTING_TTL_S") or 30),
        enabled=_next_configured, accept=_names_a_mode,
        cache_as=routing.parse_mode, cache_path=cache_path,
        cache_max_age_s=float(env.get("STORAGE_ROUTING_CACHE_MAX_AGE_S")
                              or 86400))
    return feed, routing.Router(fetch=feed.get, env=creds.ENV, ttl_s=0,
                                log=_router_log)


_mode_feed, _router = _build_router(
    _fetch_routing_row,
    kv_feed.cache_path("STORAGE_ROUTING_CACHE",
                       "valmera-storage-routing.json"))
# Start reading at import when this process can have the next store (keys
# in env, or a sealing secret for the app_kv row); otherwise the first call
# that sees the next store starts it.
if creds.env_complete(os.environ) or any(
        str(os.environ.get(n) or "").strip() for n in creds.KEKS):
    _mode_feed.start()
_locator = routing.Locator()
# The process-wide boto3 client-build lock (storage_routing.CLIENT_BUILD_LOCK,
# P0 23 Nov 2026): the health probe builds under the same one.
_next_lock = routing.CLIENT_BUILD_LOCK
routing.warm_boto3()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=lambda: _next_cached.clear())
_next_cached = {}


def router():
    return _router


def next_config():
    """The next store's configuration (env first, then the sealed row), or
    None when it is not configured."""
    return routing.store_config(routing.NEXT, creds.ENV)


# Each store's measured health (storage_health.py, 12 Nov 2026): a
# background probe, started by the health route, the web app and the
# dispatcher, never on a request path. The routing status carries it, so
# /healthz and the executors' /health say whether a store answers, not only
# whether it is configured.
import storage_health as _health  # noqa: E402

_prober = _health.Prober(env=creds.ENV, mode=lambda: _router.mode())


def ensure_mode():
    """The routing mode as the database has it now, read once at the start
    of a job or of an upload's completion. P0 #1063 replay (13 Dec 2026): an
    upload landed on the second store seconds after the failover, and the
    worker, up to STORAGE_ROUTING_TTL_S behind, spent both index attempts
    asking the dead store for it. Never raises; the last mode stands when
    the database does not answer."""
    _mode_feed.ensure_fresh()


def store_prober():
    return _prober


def start_store_probe():
    """Idempotent per process. False when STORAGE_PROBE_EVERY_S=0."""
    if str(os.environ.get("STORAGE_PROBE_EVERY_S", "")).strip() == "0":
        return False
    try:
        _prober.start()
        return True
    except Exception as e:  # noqa: BLE001 — a probe never stops a process
        _log(f"store probe not started: {str(e)[:200]}")
        return False


def store_health():
    return _prober.status()


def routing_status():
    st = _router.status()
    try:
        st.update(_prober.status())
    except Exception:  # noqa: BLE001 — a health route never fails on this
        pass
    try:
        if _mode_feed.started():
            st["mode_read"] = _mode_feed.status()
    except Exception:  # noqa: BLE001 — a health route never fails on this
        pass
    try:
        st.update(creds.status())
    except Exception:  # noqa: BLE001 — a health route never fails on this
        pass
    return st


def _next_client():
    cfg = next_config()
    if cfg is None:
        raise RuntimeError("the next store (S3_NEXT_*) is not configured")
    key = (cfg["endpoint"], cfg["access_key_id"],
           hashlib.sha256(cfg["secret_access_key"].encode()).hexdigest(),
           cfg["region"], cfg["addressing_style"], boto3.client)
    with _next_lock:
        c = _next_cached.get(key)
        if c is None:
            c = boto3.client(
                "s3", endpoint_url=cfg["endpoint"],
                aws_access_key_id=cfg["access_key_id"],
                aws_secret_access_key=cfg["secret_access_key"],
                region_name=cfg["region"],
                config=Config(**routing.botocore_config_kwargs(
                    cfg, **_connection_config())))
            creds.watch_client(c)
            _next_cached.clear()
            _next_cached[key] = c
        return c


def store_client(name):
    return _next_client() if name == routing.NEXT else client()


def store_bucket(name):
    if name == routing.NEXT:
        return next_config()["bucket"]
    return config.S3_BUCKET


def _plan():
    return _router.plan()


def _log(msg):
    print(f"[storage] {msg}", flush=True)


def _head(name, key):
    """ContentLength of ``key`` in store ``name``, or None."""
    try:
        return int(store_client(name).head_object(
            Bucket=store_bucket(name), Key=key)["ContentLength"])
    except Exception:
        return None


def locate(key):
    """The read store that holds ``key``, or the first read store when none
    answers (the caller then fails exactly as it always did)."""
    plan = _plan()
    if len(plan.read) == 1:
        return plan.read[0]
    hit = _locator.get(plan.mode, key)
    if hit:
        return hit
    for name in plan.read:
        if _head(name, key) is not None:
            _locator.put(plan.mode, key, name)
            return name
    return plan.read[0]


def object_bytes(key):
    """Size of one object, or None if it cannot be read (in any read store)."""
    for name in _plan().read:
        n = _head(name, key)
        if n is not None:
            return n
    return None


def workdir_fstype(path=None):
    """Filesystem backing the workdir ('tmpfs', 'overlay', 'ext4', ...).

    This decides whether staging a file costs RAM or disk, and it is not a
    detail: the deploy doc assumed Cloud Run's /tmp is always an in-memory
    tmpfs, but the live executor reports a **755 GB** filesystem there, which
    no 32 GiB instance could back with memory. Guessing either way is wrong in
    one of the two worlds — on tmpfs, statvfs is a memory budget; on a real
    disk, bounding by memory would refuse work that fits fine.
    """
    target = os.path.realpath(path or config.TMP_DIR)
    best, best_type = "", None
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount, fstype = parts[1], parts[2]
                # Longest matching mount point wins — "/" matches everything.
                if (target == mount or target.startswith(mount.rstrip("/") + "/")) \
                        and len(mount) >= len(best):
                    best, best_type = mount, fstype
    except Exception:
        return None
    return best_type


def _cgroup_memory_available():
    """Bytes of RAM this container may still use, or None if not in a cgroup."""
    for limit_p, usage_p in (
            ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
            ("/sys/fs/cgroup/memory/memory.limit_in_bytes",
             "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        try:
            with open(limit_p) as f:
                raw = f.read().strip()
            if raw == "max":
                continue
            limit = int(raw)
            # cgroup v1 writes a huge sentinel for "unlimited".
            if limit <= 0 or limit >= 1 << 50:
                continue
            with open(usage_p) as f:
                used = int(f.read().strip())
            return max(0, limit - used)
        except Exception:
            continue
    return None


def free_workdir_bytes(path=None):
    """Bytes a job may actually stage in the workdir.

    On a MEMORY-BACKED workdir (tmpfs) the real ceiling is the container's
    memory limit, not what statvfs advertises — and it is stricter, because
    ffmpeg's own buffers and any resident model are spending the same budget.
    On a real disk, statvfs is the truth and memory is irrelevant.
    """
    try:
        free = shutil.disk_usage(path or config.TMP_DIR).free
    except Exception:
        free = None
    if workdir_fstype(path) != "tmpfs":
        return free
    mem = _cgroup_memory_available()
    if mem is None:
        return free
    return mem if free is None else min(free, mem)


class WorkdirTooSmall(RuntimeError):
    """Raised INSTEAD of being OOM-killed. See check_workdir_capacity."""


def check_workdir_capacity(need_bytes, path=None, headroom=None):
    """Refuse a job we cannot physically stage, with a message that names the fix.

    ON CLOUD RUN `/tmp` IS AN IN-MEMORY FILESYSTEM: every byte a job writes
    there is RAM, counted against the instance's `--memory`. Exceeding it does
    not raise — the kernel kills the container, the request dies with no body,
    and the dispatcher records "Worker died and retries are exhausted". That is
    indistinguishable from a crash, so the one failure that is trivially fixable
    by an operator (raise --memory, or mount a volume for WORKER_TMP_DIR) has
    been arriving as the least actionable error we produce.

    So: measure first, and if it will not fit, say exactly that. `headroom`
    covers the artifacts written BESIDE the source — a proxy, a wav, the render
    output — which are small next to the original but not nothing.
    """
    headroom = config.WORKDIR_HEADROOM if headroom is None else headroom
    if not need_bytes:
        return
    free = free_workdir_bytes(path)
    if free is None:
        return                      # cannot measure: never block on a guess
    need = int(need_bytes * headroom)
    if free >= need:
        return
    gb = 1024 ** 3
    raise WorkdirTooSmall(
        f"this job needs about {need / gb:.1f} GB of scratch space in "
        f"{path or config.TMP_DIR} and only {free / gb:.1f} GB is free. On "
        f"Cloud Run that space is RAM: raise the executor's --memory (32Gi is "
        f"the maximum) or mount a volume for WORKER_TMP_DIR. See "
        f"worker/DEPLOY_EXECUTOR.md.")


def evict_source_cache(cache_dir=None):
    """Drop the executor's optional render-source cache; bytes released.

    renderer._cached_source keeps recent sources in TMP_DIR/srccache (up to
    SOURCE_CACHE_MAX_BYTES) on the same disk an index stages into. That cache
    is an optimisation and never a reservation, so a job that is short of
    scratch reclaims it before refusing. A render that is using a cached
    source holds its own hardlink, so unlinking the cache name cannot pull
    an input from under it (those bytes are not counted as released), and
    in-progress downloads (".part") are left alone.
    """
    cache_dir = cache_dir or os.path.join(config.TMP_DIR, "srccache")
    try:
        names = os.listdir(cache_dir)
    except OSError:
        return 0
    released = 0
    for name in names:
        if ".part" in name:
            continue
        path = os.path.join(cache_dir, name)
        try:
            st = os.stat(path)
            if not os.path.isfile(path):
                continue
            os.remove(path)
        except OSError:
            continue
        if st.st_nlink <= 1:
            released += st.st_size
    return released


def read_range(key, offset, length):
    """``length`` bytes of an object from ``offset``. None on any failure."""
    if length <= 0:
        return b""
    try:
        name = locate(key)
        obj = store_client(name).get_object(
            Bucket=store_bucket(name), Key=key,
            Range=f"bytes={int(offset)}-{int(offset) + int(length) - 1}")
        return obj["Body"].read()
    except Exception:  # noqa: BLE001 — the caller treats it as "cannot tell"
        return None


def download_to(key, path, check_capacity=True):
    """Stream one object to local scratch, refusing up front if it cannot fit."""
    name = locate(key)
    size = None
    if check_capacity:
        size = (_head(name, key) if len(_plan().read) > 1
                else object_bytes(key))
        check_workdir_capacity(size, os.path.dirname(path) or None)
    large = (size or 0) >= config.STORAGE_LARGE_DOWNLOAD_MB * 1024 * 1024
    store_client(name).download_file(
        store_bucket(name), key, path,
        Config=LARGE_DOWNLOAD_CONFIG if large else TRANSFER_CONFIG)
    try:
        io_telemetry.add_downloaded(os.path.getsize(path))
    except OSError:
        pass


def upload_file(path, key, content_type):
    """Into every write store of the routing mode; the first must succeed,
    a second (dual_write) is best effort: the copier's next pass repairs a
    miss."""
    for i, name in enumerate(_plan().write):
        try:
            store_client(name).upload_file(
                path, store_bucket(name), key,
                ExtraArgs={"ContentType": content_type},
                Config=UPLOAD_CONFIG)
        except Exception as exc:  # noqa: BLE001
            if i == 0:
                raise
            _log(f"secondary upload to {name} failed for {key}: {exc}")
            continue
        if i == 0:
            try:
                io_telemetry.add_uploaded(os.path.getsize(path))
            except OSError:
                pass


def sha256_object(key, expected_bytes, progress_cb=None, cancelled_cb=None):
    """Hash a complete immutable upload without staging it on local disk."""
    if cancelled_cb and cancelled_cb():
        raise RuntimeError("job was cancelled or handed to another worker")
    name = locate(key)
    response = store_client(name).get_object(Bucket=store_bucket(name),
                                             Key=key)
    body = response["Body"]
    total, digest = 0, hashlib.sha256()
    try:
        if int(response["ContentLength"]) != int(expected_bytes):
            raise RuntimeError("Stored upload size differs from the completed upload")
        for chunk in body.iter_chunks(chunk_size=8 * 1024 * 1024):
            if cancelled_cb and cancelled_cb():
                raise RuntimeError("job was cancelled or handed to another worker")
            total += len(chunk)
            if total > expected_bytes:
                raise RuntimeError("Stored upload grew while being read")
            digest.update(chunk)
            io_telemetry.add_downloaded(len(chunk))
            if progress_cb:
                progress_cb(total / expected_bytes)
        if total != expected_bytes:
            raise RuntimeError("Stored upload read ended before all bytes arrived")
        return digest.hexdigest()
    finally:
        body.close()


def presign_get(key, expires=3600):
    """A temporary public GET URL for one object — used to hand an asset to an
    external generation provider (e.g. fal.ai image-to-video) that must fetch
    it directly, and to let ffmpeg range-read a long source. Short-lived by
    default; the provider downloads it immediately. Signed by the store that
    holds the object."""
    name = locate(key)
    return store_client(name).generate_presigned_url(
        "get_object",
        Params={"Bucket": store_bucket(name), "Key": key},
        ExpiresIn=int(expires))


def copy_object(src_key, dst_key):
    """Server-side copy, any size. boto3's managed copy stays a single
    CopyObject for small objects and switches itself to multipart
    (UploadPartCopy) past its threshold — a plain CopyObject caps at 5 GB,
    and the dedup path (round 67d) copies originals up to the 16 GB upload
    limit without the bytes ever leaving the bucket.

    Across stores (storage_routing): each write store copies server-side
    when it holds the source. When the PRIMARY write store does not (the
    source predates a switch and the backlog copy has not reached it), the
    bytes stream from the store that has it, part by part, never staged on
    disk. A secondary write store without the source is skipped: the
    copier's next pass brings the destination over."""
    plan = _plan()
    for i, name in enumerate(plan.write):
        c, b = store_client(name), store_bucket(name)
        if len(plan.write) == 1 and len(plan.read) == 1:
            c.copy({"Bucket": b, "Key": src_key}, b, dst_key,
                   Config=TRANSFER_CONFIG)
            return
        if _head(name, src_key) is not None:
            try:
                c.copy({"Bucket": b, "Key": src_key}, b, dst_key,
                       Config=TRANSFER_CONFIG)
            except Exception as exc:  # noqa: BLE001
                if i == 0:
                    raise
                _log(f"secondary copy in {name} failed for {dst_key}: {exc}")
            continue
        if i > 0:
            continue
        src_store = next((s for s in plan.read
                          if s != name and _head(s, src_key) is not None),
                         None)
        if src_store is None:
            # Nowhere else either: the error the copy itself raises.
            c.copy({"Bucket": b, "Key": src_key}, b, dst_key,
                   Config=TRANSFER_CONFIG)
            return
        _stream_copy(src_store, src_key, name, dst_key)


def _stream_copy(src_store, src_key, dst_store, dst_key):
    """One object from one store into another, through memory only."""
    obj = store_client(src_store).get_object(Bucket=store_bucket(src_store),
                                             Key=src_key)
    extra = {"ContentType": obj.get("ContentType")
             or "application/octet-stream"}
    try:
        store_client(dst_store).upload_fileobj(
            obj["Body"], store_bucket(dst_store), dst_key,
            ExtraArgs=extra, Config=TRANSFER_CONFIG)
    finally:
        try:
            obj["Body"].close()
        except Exception:  # noqa: BLE001
            pass


def exists(key):
    for name in _plan().read:
        try:
            store_client(name).head_object(Bucket=store_bucket(name), Key=key)
            return True
        except Exception:
            continue
    return False


def delete_keys(keys):
    """Best-effort delete. Returns how many were requested; never raises —
    callers use this to reclaim superseded artifacts, and failing to free
    space must never fail the job that produced the new one. Reaches every
    store the key may live in, so a fallback read cannot resurrect it."""
    keys = [k for k in (keys or []) if k]
    if not keys:
        return 0
    ok = False
    for name in _plan().delete:
        try:
            store_client(name).delete_objects(
                Bucket=store_bucket(name),
                Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True})
            ok = True
        except Exception:
            continue
    for k in keys:
        _locator.forget(k)
    return len(keys) if ok else 0

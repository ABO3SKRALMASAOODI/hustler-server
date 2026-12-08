"""Per-container on-disk LRU of immutable media the editor tools read.

look_at re-downloaded the ~180 MB 540p proxy on most calls (about 100 GB in
14 days, 18-23 s per call). The proxy lived in the MCP context's work dir, and
contexts are evicted constantly: a shard serves several projects (a parent's
shorts, each sharing the parent's proxy object) and kept only two contexts.

This cache is keyed by STORAGE KEY, independent of any context, so every child
short on a container shares one download and a re-opened context starts warm.
Only immutable objects belong here: proxies (``proxies/{project}/{sha}.mp4``)
and the source-audio sidecar (``audio/{project}/{sha}.wav``) are
content-addressed by construction.

Callers receive a hardlink inside their own work dir, never the cache path:
pruning may then reclaim a cache name while a job still reads the bytes (the
inode lives until the job's own cleanup), which is the renderer's source-cache
lease rule. The cache is never a reservation on scratch: an object is cached
only when TOOL_MEDIA_CACHE_MIN_FREE_BYTES stay free afterwards, the LRU evicts
to keep that floor, and any failure falls back to the caller's ordinary
download.

One copy per container (4 Dec 2026). The renderer's source cache
(renderer._cached_source, TMP_DIR/srccache) holds the same immutable objects
under the same storage keys: a 59-minute film's 898 MB proxy sat in both
caches as two inodes, downloaded twice. Before either cache downloads a key it
looks in the other one and hardlinks a complete entry it finds there
(``shared_copy``), so the bytes live on disk once and each cache keeps its
own name, LRU, caps and leases. Unlinking one cache's name leaves the other
name, and every job's lease, on the same inode. A link that cannot be made is
an ordinary miss: the cache downloads as before.
"""

import hashlib
import os
import stat
import threading
import time
import uuid

import config
import storage

_TTL_S = 6 * 3600
_LOCK = threading.Lock()
_KEY_LOCKS = {}


def cache_dir():
    return os.path.join(config.TMP_DIR, "toolcache")


def source_cache_dir():
    """The renderer's source cache (renderer._cached_source)."""
    return os.path.join(config.TMP_DIR, "srccache")


def source_cache_path(storage_key):
    """Where the renderer's source cache keeps ``storage_key``. The one
    definition of that name: renderer._cached_source names its entries with
    it, so the two caches always find each other's copy."""
    return os.path.join(
        source_cache_dir(),
        hashlib.sha256(storage_key.encode()).hexdigest()[:32] +
        os.path.splitext(storage_key)[1])


def tool_cache_path(storage_key):
    """Where this cache keeps ``storage_key``."""
    return os.path.join(cache_dir(), _entry_name(storage_key))


def complete_bytes(path):
    """Size of a complete cache entry at ``path``, else 0. Entries appear
    only by an atomic rename of a finished download (or a hardlink of one),
    so a regular, non-empty file under an entry name is whole."""
    try:
        st = os.stat(path)
    except OSError:
        return 0
    return st.st_size if stat.S_ISREG(st.st_mode) and st.st_size > 0 else 0


def shared_copy(peer, entry):
    """Give ``entry`` the inode of ``peer``, a complete copy another cache on
    this container already holds: True when ``entry`` now holds the object
    (by this link, or by a concurrent writer that landed it first). False
    when ``peer`` is gone or the link cannot be made; the caller then
    downloads as before."""
    try:
        os.link(peer, entry)
        return True
    except FileExistsError:
        return complete_bytes(entry) > 0
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            print(f"[media-cache] sharing {os.path.basename(peer)} between "
                  f"caches failed ({exc}): downloading", flush=True)
        return False


def _key_lock(name):
    with _LOCK:
        lock = _KEY_LOCKS.get(name)
        if lock is None:
            lock = _KEY_LOCKS[name] = threading.Lock()
        return lock


def _entry_name(storage_key):
    ext = os.path.splitext(storage_key)[1].lower()[:8]
    return hashlib.sha256(storage_key.encode("utf-8")).hexdigest()[:32] + ext


def _entries(root, protect=None):
    """[(mtime, size, path)] of complete entries; drops stale/partial ones."""
    now = time.time()
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        path = os.path.join(root, name)
        if path == protect:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        partial_age = now - st.st_mtime
        if ".part" in name:
            # A live download keeps writing (fresh mtime); an abandoned one
            # has no reuse value.
            if partial_age > 3600:
                _unlink(path)
            continue
        if partial_age > _TTL_S or \
                st.st_size > config.TOOL_MEDIA_CACHE_MAX_ITEM_BYTES:
            _unlink(path)
            continue
        out.append((st.st_mtime, st.st_size, path))
    return out


def _unlink(path):
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def prune(need_bytes=0, protect=None):
    """Evict least-recently-used entries until the total fits the cap and
    ``need_bytes`` more can land while MIN_FREE scratch stays free."""
    root = cache_dir()
    entries = sorted(_entries(root, protect))
    total = sum(size for _m, size, _p in entries)
    if protect:
        try:
            total += os.path.getsize(protect)
        except OSError:
            pass
    free = storage.free_workdir_bytes(root)
    shared = None
    for _mtime, size, path in entries:
        over_cap = total + need_bytes > config.TOOL_MEDIA_CACHE_MAX_BYTES
        low_disk = (free is not None and
                    free - need_bytes < config.TOOL_MEDIA_CACHE_MIN_FREE_BYTES)
        if not over_cap and not low_disk:
            break
        if shared is None:
            shared = _source_cache_inodes()
        try:
            st = os.stat(path)
            held = (st.st_dev, st.st_ino) in shared
        except OSError:
            held = False
        if _unlink(path):
            total -= size
            # A name the renderer's source cache shares frees no disk: the
            # bytes stay on its inode, so the floor is not counted as met.
            if free is not None and not held:
                free += size
    return total, free


def _source_cache_inodes():
    """{(dev, inode)} of the renderer's source-cache entries."""
    out = set()
    root = source_cache_dir()
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        try:
            st = os.stat(os.path.join(root, name))
        except OSError:
            continue
        out.add((st.st_dev, st.st_ino))
    return out


def _lease(cached, dest_dir, name):
    os.makedirs(dest_dir, exist_ok=True)
    target = os.path.join(dest_dir, name)
    try:
        os.link(cached, target)
    except FileExistsError:
        if os.path.getsize(target) <= 0:
            return None
    return target


def resident(storage_key, dest_dir, name):
    """lease()'s hit path alone: a hardlink of an object this container
    already holds (in this cache or the renderer's source cache), or None —
    never a download (a caller that can range-read the object instead
    decides what a miss costs)."""
    if not storage_key:
        return None
    entry = tool_cache_path(storage_key)
    try:
        with _key_lock(entry):
            if os.path.exists(entry) and os.path.getsize(entry) > 0:
                os.utime(entry, None)              # LRU touch
                return _lease(entry, dest_dir, name)
            return _from_source_cache(storage_key, entry, dest_dir, name)
    except Exception:  # noqa: BLE001 — a cache never fails a tool
        return None


def _from_source_cache(storage_key, entry, dest_dir, name):
    """A lease of the copy the renderer's source cache already holds, with no
    download, or None (no copy there, or it could not be linked: the caller
    goes on as on any miss). The copy joins this cache under ``entry`` when
    it fits this cache's caps; one that does not is leased to the caller
    straight from the source cache and stays out of this one."""
    peer = source_cache_path(storage_key)
    size = complete_bytes(peer)
    if not size:
        return None
    try:
        if size > config.TOOL_MEDIA_CACHE_MAX_ITEM_BYTES \
                or size > config.TOOL_MEDIA_CACHE_MAX_BYTES:
            return _lease(peer, dest_dir, name)
        os.makedirs(os.path.dirname(entry), exist_ok=True)
        if not shared_copy(peer, entry):
            return None
        os.utime(entry, None)                      # LRU touch
        prune(protect=entry)
        return _lease(entry, dest_dir, name)
    except OSError as exc:
        print(f"[media-cache] {storage_key}: the render cache's copy could "
              f"not be leased ({exc}): downloading", flush=True)
        return None


def lease(storage_key, dest_dir, name):
    """A job-owned hardlink of an immutable object at ``dest_dir/name``,
    from the cache (on a miss, from the renderer's source-cache copy, else
    downloading it once), or None when the cache cannot serve it — the
    caller then downloads as before."""
    if not storage_key:
        return None
    root = cache_dir()
    entry = tool_cache_path(storage_key)
    try:
        os.makedirs(root, exist_ok=True)
        with _key_lock(entry):
            if os.path.exists(entry) and os.path.getsize(entry) > 0:
                os.utime(entry, None)              # LRU touch
                return _lease(entry, dest_dir, name)
            shared = _from_source_cache(storage_key, entry, dest_dir, name)
            if shared:
                return shared
            size = storage.object_bytes(storage_key)
            if not size or size > config.TOOL_MEDIA_CACHE_MAX_ITEM_BYTES \
                    or size > config.TOOL_MEDIA_CACHE_MAX_BYTES:
                return None
            _total, free = prune(need_bytes=size)
            if free is not None and \
                    free - size < config.TOOL_MEDIA_CACHE_MIN_FREE_BYTES:
                return None
            tmp = f"{entry}.part{uuid.uuid4().hex[:6]}"
            try:
                storage.download_to(storage_key, tmp)
                os.replace(tmp, entry)
            finally:
                if os.path.exists(tmp):
                    _unlink(tmp)
            prune(protect=entry)
            return _lease(entry, dest_dir, name)
    except Exception as exc:  # noqa: BLE001 — a cache never fails a tool
        print(f"[media-cache] {storage_key}: {str(exc)[:160]} — "
              "falling back to a direct download", flush=True)
        return None


def remember_file(key, path):
    """Publish a completed local encode in the existing byte/age-bounded cache."""
    import shutil
    root = cache_dir()
    entry = os.path.join(root, _entry_name(key))
    tmp = entry + ".part" + uuid.uuid4().hex
    try:
        os.makedirs(root, exist_ok=True)
        size = os.path.getsize(path)
        if size <= 0 or size > min(config.TOOL_MEDIA_CACHE_MAX_BYTES, config.TOOL_MEDIA_CACHE_MAX_ITEM_BYTES):
            return
        with _key_lock(entry):
            if os.path.isfile(entry):
                return
            _, free = prune(need_bytes=size)
            if free is not None and free-size < config.TOOL_MEDIA_CACHE_MIN_FREE_BYTES:
                return
            shutil.copyfile(path, tmp)
            os.replace(tmp, entry)
            prune(protect=entry)
    except OSError:
        pass
    finally:
        _unlink(tmp)

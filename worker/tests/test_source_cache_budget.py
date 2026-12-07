"""The executor cache may speed up renders, but may not strand the next one."""

import hashlib
import os
import time
from pathlib import Path

import config
import renderer


def _sized(path, size, mtime):
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))


def test_prune_removes_oversized_source_even_while_it_is_fresh(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 10)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 20)
    huge = tmp_path / "huge.mp4"
    _sized(huge, 11, 100)

    renderer._prune_source_cache(str(tmp_path))

    assert not huge.exists()


def test_prune_evicts_oldest_until_total_cache_fits(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 10)
    oldest = tmp_path / "old.mp4"
    newest = tmp_path / "new.mp4"
    now = time.time()
    _sized(oldest, 6, now - 200)
    _sized(newest, 6, now - 100)

    renderer._prune_source_cache(str(tmp_path))

    assert not oldest.exists()
    assert newest.exists()


def test_prune_never_deletes_file_being_returned(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 10)
    protected = tmp_path / "active.mp4"
    other = tmp_path / "other.mp4"
    now = time.time()
    _sized(protected, 8, now - 200)
    _sized(other, 8, now - 100)

    renderer._prune_source_cache(str(tmp_path), protect=str(protected))

    assert protected.exists()
    assert not other.exists()


def test_cache_hit_does_not_issue_a_storage_size_request(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 20)
    key = "originals/source.mp4"
    cache_dir = tmp_path / "srccache"
    cache_dir.mkdir()
    name = hashlib.sha256(key.encode()).hexdigest()[:32] + ".mp4"
    cached = cache_dir / name
    cached.write_bytes(b"already here")

    def unexpected(_key):
        raise AssertionError("cache hits must not make an R2 metadata call")

    monkeypatch.setattr(renderer.storage, "object_bytes", unexpected)

    assert renderer._cached_source(key) == str(cached)


def test_concurrent_prune_does_not_delete_a_download_before_its_atomic_rename(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 20)
    monkeypatch.setattr(renderer.storage, "object_bytes", lambda _key: 7)

    def download(_key, path):
        partial = Path(path + ".boto-transfer")
        partial.write_bytes(b"source!")
        renderer._prune_source_cache(str(partial.parent))
        os.replace(partial, path)

    monkeypatch.setattr(renderer.storage, "download_to", download)
    cached = renderer._cached_source("originals/concurrent.mp4")
    assert cached is not None
    assert Path(cached).read_bytes() == b"source!"


def test_prune_reaps_stale_transfer_parts_but_keeps_live_transfers(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 10)
    now = time.time()
    stale, active, finished = (tmp_path / n for n in ("old.mp4.part-old", "new.mp4.part-live", "done.mp4"))
    _sized(stale, 7, now - 7 * 3600)
    _sized(active, 7, now)
    _sized(finished, 11, now - 10)
    renderer._prune_source_cache(str(tmp_path))
    assert not stale.exists()
    assert active.exists()
    assert not finished.exists()


def test_job_hardlink_survives_concurrent_prune_before_ffmpeg_open(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 20)
    key = "originals/source.mp4"
    cache_dir = tmp_path / "srccache"
    workdir = tmp_path / "render_101"
    cache_dir.mkdir()
    workdir.mkdir()
    name = hashlib.sha256(key.encode()).hexdigest()[:32] + ".mp4"
    cached = cache_dir / name
    cached.write_bytes(b"active!!")

    leased = renderer._job_cached_source(key, str(workdir))

    assert leased != str(cached)
    assert os.stat(leased).st_ino == os.stat(cached).st_ino

    # Model the other concurrent request applying aggregate pressure after
    # this request has its source but before ffmpeg opens it.
    other = cache_dir / "other.mp4"
    other.write_bytes(b"newest")
    now = time.time()
    os.utime(cached, (now - 100, now - 100))
    os.utime(other, (now, now))
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 8)
    renderer._prune_source_cache(str(cache_dir))

    assert not cached.exists()
    assert os.path.exists(leased)
    with open(leased, "rb") as handle:
        assert handle.read() == b"active!!"


def test_concurrent_cache_prune_does_not_remove_an_inflight_download(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 20)
    monkeypatch.setattr(renderer.storage, "object_bytes", lambda key: 8)
    def download(key, target):
        from pathlib import Path
        partial = Path(target)
        partial.write_bytes(b"complete")
        # A second render starts while storage is about to promote its file.
        renderer._prune_source_cache(str(partial.parent))
        assert partial.exists()
    monkeypatch.setattr(renderer.storage, "download_to", download)
    result = renderer._cached_source("originals/first-film.mp4")
    assert result is not None and open(result, "rb").read() == b"complete"
    assert not list((tmp_path/"srccache").glob("*.part*"))


def test_cache_accounts_for_live_partials_and_removes_abandoned_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", 20)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 10)
    now = time.time()
    live, abandoned, old = (tmp_path/n for n in ("live.mp4.part1", "stale.mp4.part2", "old.mp4"))
    _sized(live, 8, now)
    _sized(abandoned, 8, now-7*3600)
    _sized(old, 6, now-100)
    renderer._prune_source_cache(str(tmp_path))
    assert live.exists() and not abandoned.exists() and not old.exists()


# ── One copy per container: the tools' media cache shares with this one ──
# (4 Dec 2026 replay: an 898 MB proxy sat in srccache and toolcache as two
# inodes, each downloaded.)

import media_cache  # noqa: E402


def _tool_copy(tmp_path, monkeypatch, key, data, item_bytes=20,
               total_bytes=20):
    monkeypatch.setattr(config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_ITEM_BYTES", item_bytes)
    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", total_bytes)
    entry = Path(media_cache.tool_cache_path(key))
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes(data)
    return entry


def _no_storage(monkeypatch, downloads):
    def object_bytes(_key):
        raise AssertionError("a resident copy must not cost a size request")

    def download(key, path, check_capacity=True):
        downloads.append(key)
        Path(path).write_bytes(b"from storage")

    monkeypatch.setattr(renderer.storage, "object_bytes", object_bytes)
    monkeypatch.setattr(renderer.storage, "download_to", download)


def test_source_cache_links_the_tool_caches_copy_instead_of_downloading(
        tmp_path, monkeypatch):
    key = "proxies/7/84bec03372f72c8f.mp4"
    tool = _tool_copy(tmp_path, monkeypatch, key, b"proxy bytes")
    downloads = []
    _no_storage(monkeypatch, downloads)
    workdir = tmp_path / "first_cut_2"

    leased = renderer._job_cached_source(key, str(workdir))

    cached = Path(media_cache.source_cache_path(key))
    assert downloads == []
    assert cached.parent == tmp_path / "srccache"
    assert os.stat(cached).st_ino == os.stat(tool).st_ino
    assert Path(leased).parent == workdir
    assert os.stat(leased).st_ino == os.stat(tool).st_ino
    assert Path(leased).read_bytes() == b"proxy bytes"


def test_pruning_either_cache_name_keeps_a_leased_jobs_bytes(
        tmp_path, monkeypatch):
    key = "proxies/7/shared.mp4"
    tool = _tool_copy(tmp_path, monkeypatch, key, b"shared!!")
    _no_storage(monkeypatch, [])
    leased = renderer._job_cached_source(key, str(tmp_path / "render_1"))
    cached = Path(media_cache.source_cache_path(key))

    monkeypatch.setattr(config, "SOURCE_CACHE_MAX_BYTES", 0)
    renderer._prune_source_cache(str(cached.parent))
    assert not cached.exists()
    assert tool.exists()                       # the other cache keeps its name
    tool.unlink()                              # and later evicts it too
    assert Path(leased).read_bytes() == b"shared!!"


def test_tool_cache_copy_is_found_under_its_own_name_for_an_upper_case_key(
        tmp_path, monkeypatch):
    # srccache keeps ".MOV", toolcache lower-cases it: each cache is looked
    # up under the other's own naming rule.
    key = "originals/7/CLIP.MOV"
    tool = _tool_copy(tmp_path, monkeypatch, key, b"camera file")
    assert tool.suffix == ".mov"
    downloads = []
    _no_storage(monkeypatch, downloads)

    local = renderer._cached_source(key)

    assert local.endswith(".MOV") and downloads == []
    assert os.stat(local).st_ino == os.stat(tool).st_ino


def test_asset_source_leases_the_tool_copy_instead_of_streaming(
        tmp_path, monkeypatch):
    key = "uploads/7/insert.mp4"
    tool = _tool_copy(tmp_path, monkeypatch, key, b"insert clip")
    _no_storage(monkeypatch, [])
    monkeypatch.setenv("EXECUTOR_PROVIDER", "box")

    def presign(*_a, **_k):
        raise AssertionError("a resident copy is read locally")

    monkeypatch.setattr(renderer.storage, "presign_get", presign)
    workdir = tmp_path / "render_2"

    got = renderer._render_asset_source_impl(key, "insert", 0, str(workdir))

    assert Path(got).parent == workdir
    assert os.stat(got).st_ino == os.stat(tool).st_ino


def test_tool_copy_above_the_source_item_cap_is_leased_not_cached(
        tmp_path, monkeypatch):
    key = "proxies/7/long.mp4"
    tool = _tool_copy(tmp_path, monkeypatch, key, b"x" * 30, item_bytes=20)
    downloads = []
    _no_storage(monkeypatch, downloads)

    leased = renderer._job_cached_source(key, str(tmp_path / "render_3"))

    assert downloads == []
    assert os.stat(leased).st_ino == os.stat(tool).st_ino
    assert not Path(media_cache.source_cache_path(key)).exists()


def test_a_link_that_cannot_be_made_falls_back_to_the_download(
        tmp_path, monkeypatch):
    key = "proxies/7/elsewhere.mp4"
    tool = _tool_copy(tmp_path, monkeypatch, key, b"tool copy")
    real_link = os.link

    def link(src, dst, *a, **k):
        if os.path.dirname(src) == str(tool.parent):
            raise OSError(18, "Invalid cross-device link")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", link)
    downloads = []
    monkeypatch.setattr(renderer.storage, "object_bytes", lambda _k: 12)

    def download(k, path, check_capacity=True):
        downloads.append(k)
        Path(path).write_bytes(b"from storage")

    monkeypatch.setattr(renderer.storage, "download_to", download)

    leased = renderer._job_cached_source(key, str(tmp_path / "render_4"))

    assert downloads == [key]
    assert Path(leased).read_bytes() == b"from storage"
    assert os.stat(leased).st_ino != os.stat(tool).st_ino

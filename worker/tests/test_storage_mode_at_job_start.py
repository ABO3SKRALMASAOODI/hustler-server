"""A job reads the storage mode before it touches storage (P0 #1063 replay).

13 Dec 2026: the failover moved uploads to the second store and an upload
landed there at once. The worker still ran the old mode (read every 30 s), so
both attempts of its index asked the dead store and the project failed.
"""
import inspect

import executor_runtime
import kv_feed
import main
import storage
import storage_routing as routing


def _feed(fetch, clock, **kw):
    feed = kv_feed.Feed(fetch, name="t", clock=lambda: clock["t"],
                        log=lambda m: None, **kw)
    feed.start = lambda: False      # no background tick: only what is asked
    return feed


def test_the_mode_set_a_moment_ago_is_the_one_a_job_runs(monkeypatch):
    row, clock = {"raw": '{"mode": "legacy"}'}, {"t": 100.0}
    feed = _feed(lambda: row["raw"], clock)
    assert feed.refresh_now()
    env = {f"{p}{k}": "x" for p in ("S3_", "S3_NEXT_") for k in (
        "ENDPOINT", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET")}
    router = routing.Router(fetch=feed.get, env=env, ttl_s=0)
    monkeypatch.setattr(storage, "_mode_feed", feed)
    row["raw"] = '{"mode": "next"}'             # the failover
    clock["t"] += 5
    assert router.mode() == "legacy"            # the tick is 25 s away
    storage.ensure_mode()
    assert router.mode() == "next"


def test_it_costs_no_read_when_fresh_off_or_failing():
    reads = []
    clock = {"t": 0.0}

    def fetch():
        reads.append(1)
        if len(reads) > 1:
            raise OSError("database away")
        return "legacy"
    feed = _feed(fetch, clock)
    feed.ensure_fresh()
    feed.ensure_fresh()
    assert len(reads) == 1
    clock["t"] = 10
    feed.ensure_fresh()                         # fails, keeps the value
    feed.ensure_fresh()                         # and is not asked again here
    assert len(reads) == 2 and feed.get() == "legacy"
    off = _feed(fetch, clock, enabled=lambda: False)
    off.ensure_fresh()
    assert len(reads) == 2


def test_both_places_that_run_a_job_read_it_first():
    for mod, start in ((main, "runner(worker_db, job)"),
                       (executor_runtime, "LeasedDb(job_id, lease_claim)")):
        src = inspect.getsource(mod)
        at = src.index("storage.ensure_mode()")
        assert at < src.index(start, at)

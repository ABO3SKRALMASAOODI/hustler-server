"""box/admission.py, ticket #109 (1 Nov 2026): the owner factory's CPU
weight is ONE class total split across its busy containers.

Before: every call set its own container's weight from its class, so ten
factory calls (cpu.weight 100 each) together outweighed one new user's
index (trial, 303). Under contention on the 8-CPU box the index got
303 / 1303 of the CPUs, 1.8 of its 4 (job 131963: 465 CPU-s in 262 s), and
the user left before the first cut arrived. The pool keeps the factory,
however many calls it runs, below a single customer or trial call.

Run locally: python -m pytest box/tests
"""

import importlib.util
import json
import os
import time

import pytest

BOX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


@pytest.fixture
def adm(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_STATE_DB", str(tmp_path / "adm.sqlite"))
    monkeypatch.setenv("BOX_RELEASE", str(tmp_path / "release.json"))
    monkeypatch.setenv("BOX_STEAL_LOG", str(tmp_path / "steal.log"))
    monkeypatch.setenv("BOX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BOX_ENV_FILE", str(tmp_path / "executor.env"))
    monkeypatch.setenv("BOX_CONFIG", str(tmp_path / "box.json"))
    spec = importlib.util.spec_from_file_location(
        f"box_pool_{time.monotonic_ns()}", os.path.join(BOX_DIR,
                                                        "admission.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.applied = {}
    monkeypatch.setattr(module, "docker_cpu_shares",
                        lambda c, s: module.applied.__setitem__(c, s) or True)
    return module


SLOTS = ([{"name": "batch1", "lane": "batch", "port": 9201, "cpus": 4}]
         + [{"name": f"interactive{i}", "lane": "interactive",
             "port": 9100 + i, "cpus": 2} for i in range(1, 5)]
         + [{"name": f"mcp{i}", "lane": "mcp", "port": 9150 + i, "cpus": 2}
            for i in range(1, 7)])


def _box(adm):
    raw = {"owner_user_ids": [60], "trial_user_ids": [2703],
           "disk_min_free_gib": 0, "slots": SLOTS}
    return adm.Box(adm.Config(raw), adm.EnvSecret("/nonexistent"), "tok")


def _running(box, slot, priority, user, jtype, job_id):
    t = time.time()
    lane = box.by_name[slot].lane
    with box.lock:
        box.put({"call_id": f"c-{job_id}", "lane": lane, "job_type": jtype,
                 "status": "running", "slot": slot, "priority": priority,
                 "user_id": user, "read_only": 0,
                 "job": json.dumps({"id": job_id, "type": jtype}),
                 "created_at": t, "started_at": t, "active_until": t + 600})


def _the_1528_window(box):
    """1 Nov 15:28-15:33 UTC: the new user's index beside the factory."""
    _running(box, "batch1", "trial", 2703, "index", 131963)
    for i in range(1, 5):
        _running(box, f"interactive{i}", "owner", 60, "preview", 131965 + i)
    for i in range(1, 7):
        _running(box, f"mcp{i}", "owner", 60, "mcp_tool", 131970 + i)


def _weight_share(adm, shares, slot):
    w = {n: adm.cgroup_v2_weight(v) for n, v in shares.items()}
    return w[slot] / sum(w.values())


def test_runc_weight_mapping_matches_the_box(adm):
    # Measured on the box 30 Oct (CPU_SHARES comment).
    assert [adm.cgroup_v2_weight(s) for s in (1024, 4096, 8192)] == \
        [100, 303, 532]
    for w in (1, 10, 33, 100, 303):
        assert adm.cgroup_v2_weight(adm.shares_for_weight(w)) >= w
        assert adm.cgroup_v2_weight(adm.shares_for_weight(w) - 1) < w or \
            adm.shares_for_weight(w) == 2


def test_a_new_users_index_outweighs_the_whole_factory(adm):
    box = _box(adm)
    _the_1528_window(box)
    shares = box.target_shares()
    # The old per-container weights gave the index 303 / 1303 = 23 %.
    old = {n: (4096 if n == "batch1" else 1024) for n in shares}
    assert _weight_share(adm, old, "batch1") < 0.25
    # Pooled: all ten factory calls together weigh one owner call (100),
    # so the index gets ~3/4 of a contended box: its full 4 of 8 CPUs.
    assert _weight_share(adm, shares, "batch1") > 0.7
    owner_total = sum(adm.cgroup_v2_weight(v) for n, v in shares.items()
                      if n != "batch1")
    assert owner_total <= 110
    # An index is boosted over its class weight (#555, 13 Dec 2026).
    assert adm.cgroup_v2_weight(shares["batch1"]) >= 4 * adm.cgroup_v2_weight(
        adm.CPU_SHARES["trial"])


def test_a_lone_factory_call_and_customers_keep_their_class_weight(adm):
    box = _box(adm)
    _running(box, "interactive1", "owner", 60, "preview", 1)
    _running(box, "mcp1", "customer", 7, "mcp_tool", 2)
    _running(box, "mcp2", "customer", 8, "mcp_tool", 3)
    shares = box.target_shares()
    assert shares == {"interactive1": 1024, "mcp1": 8192, "mcp2": 8192}


def test_apply_resplits_the_pool_on_every_start_and_end(adm):
    box = _box(adm)
    _running(box, "interactive1", "owner", 60, "preview", 1)
    box._apply_shares()
    assert adm.applied == {"vbox-interactive1": 1024}
    _running(box, "interactive2", "owner", 60, "preview", 2)
    box._apply_shares()
    half = adm.shares_for_weight(50)
    assert adm.applied == {"vbox-interactive1": half,
                           "vbox-interactive2": half}
    with box.lock:
        box.terminalize(box.get("c-2"), "done", {"ok": True})
    box._apply_shares()
    assert adm.applied["vbox-interactive1"] == 1024


def _the_144716_window(box):
    """10 Dec 20:28 UTC (#555): a customer's index on batch2 beside two other
    customer calls on batch4/batch5, all three on cpuset 4-7."""
    _running(box, "batch2", "customer", 3841, "index", 144716)
    _running(box, "batch4", "customer", 3835, "sidecar", 144700)
    _running(box, "batch5", "customer", 3835, "sidecar", 144701)


def _box_4_7(adm):
    slots = [{"name": n, "lane": "batch", "port": 9300 + i, "cpus": 4,
              "cpuset": "4-7"} for i, n in enumerate(
                  ("batch2", "batch4", "batch5"))]
    raw = {"owner_user_ids": [60], "trial_user_ids": [2703],
           "disk_min_free_gib": 0, "slots": slots}
    return adm.Box(adm.Config(raw), adm.EnvSecret("/nonexistent"), "tok")


def test_a_customers_index_outweighs_other_customer_calls_on_its_cpus(adm):
    box = _box_4_7(adm)
    _the_144716_window(box)
    shares = box.target_shares()
    # Equal class weights gave the index 1/3 of cpuset 4-7: 1.3 of its 4
    # CPUs, and its 428 s source overran the deadline. Boosted, it gets
    # two thirds while the other calls keep running.
    assert _weight_share(adm, shares, "batch2") >= 0.66
    assert shares["batch4"] == shares["batch5"] == adm.CPU_SHARES["customer"]
    assert adm.cgroup_v2_weight(shares["batch2"]) >= 4 * 532


def test_the_factorys_index_is_never_boosted(adm):
    box = _box(adm)
    _running(box, "batch1", "owner", 60, "index", 1)
    assert box.target_shares() == {"batch1": 1024}


def test_the_boost_is_configurable(adm):
    raw = {"owner_user_ids": [60], "disk_min_free_gib": 0, "slots": SLOTS,
           "cpu_boost_by_type": {"index": 1}}
    box = adm.Box(adm.Config(raw), adm.EnvSecret("/nonexistent"), "tok")
    _running(box, "batch1", "customer", 7, "index", 1)
    assert box.target_shares() == {"batch1": 8192}


def test_several_analyses_share_the_boost_with_a_waiting_preview(adm):
    """Ticket #3203, 15 Dec 2026 18:49-19:13 UTC: five clips of one upload at
    4x each beside the same customer's preview (job 145634, 24 minutes)."""
    slots = ([{"name": f"batch{i}", "lane": "batch", "port": 9200 + i,
               "cpus": 4} for i in range(1, 6)]
             + [{"name": "interactive1", "lane": "interactive", "port": 9101,
                 "cpus": 2}])
    raw = {"owner_user_ids": [60], "disk_min_free_gib": 0, "slots": slots}
    box = adm.Box(adm.Config(raw), adm.EnvSecret("/nonexistent"), "tok")
    _running(box, "interactive1", "customer", 7, "preview", 1)
    for i in range(1, 6):
        _running(box, f"batch{i}", "customer", 7, "index", 1 + i)
        shares = box.target_shares()
        assert _weight_share(adm, shares, "batch1") >= 1 / 6 - 1e-6
    assert _weight_share(adm, shares, "interactive1") >= 1 / 6 - 1e-6

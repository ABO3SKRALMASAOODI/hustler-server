"""box/admission.py, ticket #787 (14 Dec 2026): a customer's export uses the
cores nobody else is using, and gives them back when another call starts.

Job 144434 (a graded 549 s 4K final) filled batch1's 4 CPUs for 25 minutes
while the box's other 4 idled, and overran its 20-minute deadline."""

import importlib.util
import json
import os
import time

import pytest

BOX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SLOTS = [{"name": "batch1", "lane": "batch", "port": 9201, "cpus": 4,
          "cpuset": "0-3"},
         {"name": "batch2", "lane": "batch", "port": 9202, "cpus": 4,
          "cpuset": "4-7"},
         {"name": "interactive3", "lane": "interactive", "port": 9103,
          "cpus": 2, "cpuset": "4-5"},
         {"name": "mcp1", "lane": "mcp", "port": 9151, "cpus": 1.5}]


@pytest.fixture
def adm(tmp_path, monkeypatch):
    for key, name in (("BOX_STATE_DB", "adm.sqlite"),
                      ("BOX_RELEASE", "release.json"),
                      ("BOX_STEAL_LOG", "steal.log"),
                      ("BOX_ENV_FILE", "executor.env"),
                      ("BOX_CONFIG", "box.json")):
        monkeypatch.setenv(key, str(tmp_path / name))
    monkeypatch.setenv("BOX_DATA_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location(
        f"box_borrow_{time.monotonic_ns()}",
        os.path.join(BOX_DIR, "admission.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.calls = []
    monkeypatch.setattr(module, "docker_cpus", lambda c, n, s:
                        module.calls.append((c, n, s)) or True)
    monkeypatch.setattr(module.os, "cpu_count", lambda: 8)
    return module


@pytest.fixture
def box(adm):
    return adm.Box(adm.Config({"owner_user_ids": [60], "disk_min_free_gib": 0,
                               "slots": SLOTS}),
                   adm.EnvSecret("/nonexistent"), "tok")


def _start(box, slot, jtype, priority="customer"):
    t = time.time()
    with box.lock:
        box.put({"call_id": f"c-{slot}", "lane": box.by_name[slot].lane,
                 "job_type": jtype, "status": "running", "slot": slot,
                 "priority": priority, "user_id": 7, "read_only": 0,
                 "job": json.dumps({"id": 1, "type": jtype}),
                 "created_at": t, "started_at": t, "active_until": t + 600})


def _end(box, slot):
    with box.lock:
        box.terminalize(box.get(f"c-{slot}"), "done", {"ok": True})


def test_a_lone_export_uses_the_whole_box_and_gives_it_back(adm, box):
    _start(box, "batch1", "final")
    box._apply_cpus()
    box._apply_cpus()                       # nothing changed: no docker call
    assert adm.calls == [("vbox-batch1", 8, "0,1,2,3,4,5,6,7")]
    _start(box, "interactive3", "preview")  # a customer's preview on 4-5
    box._apply_cpus()
    assert adm.calls[-1] == ("vbox-batch1", 6, "0,1,2,3,6,7")
    _end(box, "interactive3")
    box._apply_cpus()
    assert adm.calls[-1] == ("vbox-batch1", 8, "0,1,2,3,4,5,6,7")
    _end(box, "batch1")
    box._apply_cpus()
    assert adm.calls[-1] == ("vbox-batch1", 4.0, "0-3")
    assert box.by_name["batch1"].borrowed is None


def test_a_call_without_a_cpu_set_keeps_room(box):
    _start(box, "batch1", "final")
    _start(box, "mcp1", "mcp_tool")         # 1.5 CPUs anywhere: 2 cores left
    assert box.borrowed_cpus() == {"batch1": "0,1,2,3,4,5"}


def test_only_a_customers_export_or_analysis_borrows(box):
    _start(box, "batch1", "preview")
    assert box.borrowed_cpus() == {}
    _end(box, "batch1")
    _start(box, "batch1", "final", priority="owner")
    assert box.borrowed_cpus() == {}
    _end(box, "batch1")
    _start(box, "batch1", "index", priority="owner")
    assert box.borrowed_cpus() == {}


def test_a_lone_customer_analysis_uses_the_whole_box_555(adm, box):
    """#555, 18 Dec 2026: job 146258 (a 223 s 4K60 DJI clip) analysed alone
    on 4 CPUs for 610 s while the other 4 idled; on 8 the proxy decode
    takes about 0.65x the time (measured on the box)."""
    _start(box, "batch1", "index", priority="trial")
    box._apply_cpus()
    assert adm.calls == [("vbox-batch1", 8, "0,1,2,3,4,5,6,7")]
    _start(box, "interactive3", "preview")  # the person's preview on 4-5
    box._apply_cpus()
    assert adm.calls[-1] == ("vbox-batch1", 6, "0,1,2,3,6,7")
    _end(box, "batch1")
    box._apply_cpus()
    assert adm.calls[-1] == ("vbox-batch1", 4.0, "0-3")


def test_an_export_goes_before_an_analysis(box):
    _start(box, "interactive3", "index")    # started first, on 4-5
    _start(box, "batch1", "final")
    assert box.borrowed_cpus() == {"batch1": "0,1,2,3,6,7"}
    _end(box, "batch1")
    assert box.borrowed_cpus() == {"interactive3": "0,1,2,3,4,5,6,7"}


def test_the_analysis_that_came_first_borrows(box):
    _start(box, "interactive3", "index")
    time.sleep(0.01)
    _start(box, "batch1", "index")          # 0-3 is its own: 6-7 are free
    assert box.borrowed_cpus() == {"interactive3": "4,5,6,7"}


def test_two_exports_keep_their_own_sets(box):
    _start(box, "batch1", "final")
    _start(box, "batch2", "final", priority="trial")
    assert box.borrowed_cpus() == {}


def test_a_refused_update_is_tried_again(adm, box, monkeypatch):
    _start(box, "batch1", "final")
    monkeypatch.setattr(adm, "docker_cpus", lambda *a: False)
    box._apply_cpus()
    assert box.by_name["batch1"].borrowed is None


def test_boxctl_leaves_a_borrowing_slot_alone(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "boxctl_borrow", os.path.join(BOX_DIR, "boxctl.py"))
    ctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ctl)
    monkeypatch.setattr(ctl, "config", lambda: {"slots": SLOTS[:2]})
    monkeypatch.setattr(ctl, "admission_state", lambda: {"slot_detail": [
        {"name": "batch1", "borrowed_cpuset": "0,1,2,3,4,5,6,7"},
        {"name": "batch2", "borrowed_cpuset": None}]})
    updated = []

    def sh(args, **_k):
        if args[1] == "update":
            updated.append(args[-1])
        return type("R", (), {"returncode": 0, "stderr": "",
                              "stdout": "8000000000|1|0-7"})()
    monkeypatch.setattr(ctl, "sh", sh)
    ctl.sync_limits()
    assert updated == ["vbox-batch2"]

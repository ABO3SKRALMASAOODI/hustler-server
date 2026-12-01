"""#2162 (p6459): deleting the film engine's words in the Studio editor must
take their plate (chip card) and pool with them, or the film keeps empty
white plates where the titles were."""
import os
from pathlib import Path
import sys

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routes import video


def _ov(oid, start, dur, key="fetched/p/x.png"):
    return {"id": oid, "start": start, "duration_s": dur, "asset_key": key, "kind": "image"}


def _tx(tid, start, end):
    return {"id": tid, "text": "w", "start": start, "end": end}


def _edl():
    # The overlays and texts of p6459 EDL v10 (the First cut), trimmed.
    return {
        "keep": [[0.0, 18.0]],
        "overlays": [
            _ov("ov.b02.s0", 0.77, 1.0, "originals/p/a.mp4"),
            _ov("pl.b04.big.pool", 9.3, 1.0),
            _ov("cd.b02.chip", 0.77, 1.0),
            _ov("cd.b02.chip1", 1.77, 1.33),
            _ov("cd.b02.chip2", 3.3, 1.0),
            _ov("cd.b05.chip", 12.6, 1.0),
            _ov("cd.b05.chip.j1", 13.6, 0.4),
            _ov("cd.b07.card", 15.0, 1.0),
        ],
        "texts": [
            _tx("tx.b01.big.0", 0.0, 0.7), _tx("tx.b01.big.1", 0.0, 0.7),
            _tx("tx.b02.chip.t", 0.77, 1.77), _tx("tx.b02.chip1.t", 1.77, 3.1),
            _tx("tx.b02.chip2.t", 3.3, 4.3), _tx("tx.b04.big.0", 9.3, 10.3),
            _tx("tx.b05.chip.t", 12.6, 14.0), _tx("tx.b06.big.0", 14.0, 15.0),
            _tx("tx.b06.big.1", 14.0, 15.0), _tx("tx.cap.c1", 1.0, 2.0),
        ],
    }


def _ids(edl, key):
    return [x["id"] for x in edl.get(key) or []]


def test_removing_a_chip_removes_its_plate_and_its_pieces():
    edl, desc = video._apply_edl_op(_edl(), "remove_text", {"id": "tx.b05.chip.t"}, {})
    assert "cd.b05.chip" not in _ids(edl, "overlays")
    assert "cd.b05.chip.j1" not in _ids(edl, "overlays")
    assert "plate" in desc
    # Only that chip's plate: the others and the footage stay.
    assert {"cd.b02.chip", "cd.b02.chip1", "cd.b02.chip2", "ov.b02.s0", "cd.b07.card"} <= set(_ids(edl, "overlays"))


def test_title_pool_stays_until_its_last_word_is_removed():
    edl, _ = video._apply_edl_op(_edl(), "remove_text", {"id": "tx.b04.big.0"}, {})
    assert "pl.b04.big.pool" not in _ids(edl, "overlays")
    e2 = _edl()
    e2["overlays"].append(_ov("pl.b06.big.pool", 14.0, 1.0))
    e2, _ = video._apply_edl_op(e2, "remove_text", {"id": "tx.b06.big.0"}, {})
    assert "pl.b06.big.pool" in _ids(e2, "overlays")
    e2, _ = video._apply_edl_op(e2, "remove_text", {"id": "tx.b06.big.1"}, {})
    assert "pl.b06.big.pool" not in _ids(e2, "overlays")


def test_the_customers_nine_deletions_leave_no_plate():
    edl = _edl()
    for tid in ("tx.b06.big.1", "tx.b06.big.0", "tx.b05.chip.t", "tx.b04.big.0", "tx.b02.chip2.t",
                "tx.b02.chip1.t", "tx.b02.chip.t", "tx.b01.big.1", "tx.b01.big.0"):
        edl, _ = video._apply_edl_op(edl, "remove_text", {"id": tid}, {})
    left = _ids(edl, "overlays")
    assert not [o for o in left if o.startswith(("cd.b02.", "cd.b05.", "pl."))] and "cd.b02.chip" not in left
    assert left == ["ov.b02.s0", "cd.b07.card"]
    assert _ids(edl, "texts") == ["tx.cap.c1"]


def test_plain_texts_and_captions_touch_no_overlay():
    edl = _edl()
    edl["texts"].append(_tx("t1", 2.0, 3.0))
    for tid in ("t1", "tx.cap.c1"):
        edl, desc = video._apply_edl_op(edl, "remove_text", {"id": tid}, {})
        assert desc == f"removed text {tid}"
    assert len(edl["overlays"]) == 8

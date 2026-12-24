"""Each upload reaches the editor with the customer's own number, in upload
order (p6915, #3485: the uploads came newest first and unnumbered, and the
two cats were placed in the wrong order)."""
import types

import read_tools


ROWS = [  # as assets_by_kinds returns them: newest first
    {"id": 41, "kind": "image_ref", "storage_key": "originals/1/bg2.png", "meta": {"filename": "bg2.png"}},
    {"id": 40, "kind": "image_ref", "storage_key": "originals/1/cat-ginger.png", "meta": {"filename": "cat-ginger.png"}},
    {"id": 39, "kind": "image_ref", "storage_key": "generated/1/plate.png", "meta": {}},
    {"id": 38, "kind": "image_ref", "storage_key": "originals/1/cat-tuxedo.png", "meta": {"filename": "cat-tuxedo.png"}},
    {"id": 37, "kind": "video_clip", "storage_key": "originals/1/dance.mp4", "meta": {"filename": "dance.mp4"}},
]


def test_numbers_follow_upload_order_per_kind():
    n = read_tools.upload_numbers(ROWS)
    assert n["originals/1/cat-tuxedo.png"] == "picture 1"
    assert n["originals/1/cat-ginger.png"] == "picture 2"
    assert n["originals/1/bg2.png"] == "picture 3"
    assert n["originals/1/dance.mp4"] == "clip 1"
    assert "generated/1/plate.png" not in n


def test_list_assets_lists_uploads_in_order_with_their_numbers(monkeypatch):
    ctx = types.SimpleNamespace(
        project_id=1, db=types.SimpleNamespace(run=lambda fn, *a: [dict(r) for r in ROWS]),
        latest_edl=lambda: {"version": 3, "json": {}})
    monkeypatch.setattr(read_tools, "_evidence_cache", lambda ctx: set())
    out = read_tools.list_assets(ctx, "image")
    first = out.index("PICTURE 1 (upload order) [image_ref] storage_key=originals/1/cat-tuxedo.png")
    second = out.index("PICTURE 2 (upload order) [image_ref] storage_key=originals/1/cat-ginger.png")
    assert first < second

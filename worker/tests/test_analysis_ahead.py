"""Ticket #3203: a staged clip is analysed before the customer presses Send."""
import pytest

import config
import db as dbx
import indexer

SHA = "ab" * 32
JOB = {"id": 5, "project_id": 7,
       "payload": {"asset_id": 3, "ahead": True, "proxy_only": True}}


class DB:
    def __init__(self, asset, index=None):
        self.asset, self.index, self.meta = asset, index, []

    def run(self, fn, *a, **k):
        if fn is dbx.get_asset:
            return self.asset
        if fn is dbx.get_index_by_sha:
            return self.index
        if fn is dbx.upsert_index:
            self.index = {"json": a[2], "pipeline_version":
                          config.PIPELINE_VERSION}
        if fn is dbx.update_asset_meta:
            self.meta.append(a[1])
        return None


def _clip(**meta):
    return {"id": 3, "kind": "video_clip", "storage_key": "clips/7/a.mp4",
            "bytes": 10, "sha256": None, "project_id": 7,
            "meta": {"staged": True, "requires_submit": True, **meta}}


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setattr(indexer.config, "TMP_DIR", str(tmp_path))
    monkeypatch.setattr(indexer.config, "index_source_should_stream",
                        lambda kind, size: False)
    monkeypatch.setattr(indexer.storage, "exists", lambda k: True)
    monkeypatch.setattr(indexer.storage, "download_to",
                        lambda key, dst: open(dst, "wb").close())
    monkeypatch.setattr(indexer.media, "sha256_file", lambda p: SHA)
    monkeypatch.setattr(indexer.media, "probe", lambda p: {
        "duration": 12.0, "width": 1920, "height": 1080, "fps": 30.0,
        "has_audio": False, "vfr": False})
    monkeypatch.setattr(indexer, "_refuse_unfinished_source", lambda a: None)
    monkeypatch.setattr(indexer, "_set_progress", lambda *a, **k: None)
    monkeypatch.setattr(indexer.scenes, "detect_shots", lambda *a, **k: [])
    monkeypatch.setattr(indexer, "_build_and_upload_tiles",
                        lambda *a, **k: (["tiles/1.jpg"], 1.0, None))
    monkeypatch.setattr(indexer.spatial, "augment_with_shot_frames",
                        lambda *a, **k: None)
    monkeypatch.setattr(indexer.motion_judge, "analyze_video",
                        lambda *a, **k: None)
    monkeypatch.setattr(indexer.visual_index, "build", lambda *a, **k: None)


def test_the_clip_stays_in_the_tray_and_send_finds_the_result(
        engine, monkeypatch):
    db = DB(_clip())
    out = indexer.run_index_job(db, JOB)
    assert out["ahead"] and out["billable"] is False
    assert db.index and db.meta == [{"ahead_sha": SHA}]

    # Send: the ordinary analysis fetches and decodes nothing.
    db.asset = {**_clip(ahead_sha=SHA), "sha256": SHA}
    db.meta.clear()
    monkeypatch.setattr(indexer.storage, "download_to",
                        lambda *a: pytest.fail("analysed twice"))
    out = indexer.run_index_job(db, {"id": 6, "project_id": 7,
                                     "payload": {"asset_id": 3}})
    assert out["cached"] is True
    assert db.meta == [{"indexed": True, "staged": None}]


def test_an_ordinary_clip_analysis_is_unchanged(engine):
    db = DB(_clip())
    out = indexer.run_index_job(db, {"id": 6, "project_id": 7,
                                     "payload": {"asset_id": 3}})
    assert out["cached"] is False and "ahead" not in out
    assert db.meta == [{"indexed": True, "staged": None}]


@pytest.mark.parametrize("asset", [
    None, {**_clip(), "meta": {}}, {**_clip(), "kind": "original"}])
def test_a_clip_already_sent_or_removed_is_left_alone(engine, asset):
    db = DB(asset)
    assert indexer.run_index_job(db, JOB)["skipped"]
    assert db.meta == [] and db.index is None


def test_a_clip_removed_under_the_job_is_not_a_failure(engine, monkeypatch):
    db = DB(_clip())

    def gone(*a):
        db.asset = None
        raise RuntimeError("NoSuchKey")
    monkeypatch.setattr(indexer.storage, "download_to", gone)
    assert indexer.run_index_job(db, JOB)["skipped"]


def test_a_real_failure_is_still_filed(engine, monkeypatch):
    db = DB(_clip())

    def broken(*a):
        raise RuntimeError("boom")
    monkeypatch.setattr(indexer.storage, "download_to", broken)
    with pytest.raises(RuntimeError, match="boom"):
        indexer.run_index_job(db, JOB)

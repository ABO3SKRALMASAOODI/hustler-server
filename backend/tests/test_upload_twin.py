"""P0 #883 (3 Dec 2026): the same file, two open uploads, the fuller one wins.

User 3624's 4.10 GB film had 231 parts (3.88 GB) in storage under the key of
a pick the browser could not identify (1 Dec). A later tab started the same
file again under its content key and stopped at 6 parts; that newer record was
the only one the Studio remembered, so a return would have sent the whole film
again. Storage's part ETags are the MD5 of each part's bytes, so an upload whose
parts match wherever both hold one is the same file and is carried on instead.

    cd backend && python -m pytest tests/test_upload_twin.py -q
"""
import contextlib
import io
import os
import sys

import pytest
from flask import Flask

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import storage                                          # noqa: E402
from routes import video                                # noqa: E402
from tests.s3_fake import FakeS3                        # noqa: E402

MIB = 1024 * 1024
PS = 5 * MIB
NBYTES = 12 * PS + 4321                                 # 13 parts
CONTENT = "cd" * 32
FILM = bytes(range(256)) * (NBYTES // 256 + 1)
FILM = FILM[:NBYTES]
OTHER = bytes(reversed(range(256))) * (NBYTES // 256 + 1)


def _part(data, n):
    return data[(n - 1) * PS:n * PS]


def _open(s3, key, parts, data=FILM):
    uid = s3.create_multipart_upload(Bucket="b", Key=key)["UploadId"]
    for n in parts:
        s3.upload_part(Bucket="b", Key=key, UploadId=uid, PartNumber=n,
                       Body=io.BytesIO(_part(data, n)))
    return uid


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(storage, "store_client", lambda *a, **k: fake)
    monkeypatch.setattr(storage, "store_bucket", lambda *a: "b")
    monkeypatch.setattr(storage, "_upload_order", lambda: ["s3"])
    monkeypatch.setenv("S3_BUCKET", "b")
    return fake


STEM = storage.content_key_stem(6495, "original", CONTENT, NBYTES)
MINE = STEM + ".mov"
ORPHAN = "originals/6495/72b4c4dfed0b.mov"


def test_the_fuller_upload_of_the_same_bytes_is_found(s3):
    old = _open(s3, ORPHAN, range(1, 12))
    uid = _open(s3, MINE, range(1, 3))
    assert storage.fuller_twin(MINE, uid, NBYTES, PS) == (ORPHAN, old)


def test_another_file_is_never_taken(s3):
    _open(s3, ORPHAN, range(1, 12), data=OTHER)
    uid = _open(s3, MINE, range(1, 3))
    assert storage.fuller_twin(MINE, uid, NBYTES, PS) is None


def test_another_project_or_a_smaller_upload_is_never_taken(s3):
    _open(s3, "originals/9/x.mov", range(1, 12))
    _open(s3, "originals/6495/y.mov", [1])
    uid = _open(s3, MINE, range(1, 3))
    assert storage.fuller_twin(MINE, uid, NBYTES, PS) is None


def test_no_part_one_here_means_nothing_to_compare(s3):
    _open(s3, ORPHAN, range(1, 12))
    uid = _open(s3, MINE, [5])
    assert storage.fuller_twin(MINE, uid, NBYTES, PS) is None


@pytest.fixture
def api(monkeypatch, s3):
    app = Flask(__name__)
    app.register_blueprint(video.video_bp)
    events = []

    class _Cur:
        def execute(self, *a, **k):
            pass

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    @contextlib.contextmanager
    def fake_vdb():
        yield type("C", (), {"cursor": lambda self: _Cur()})()

    monkeypatch.setattr(video, "vdb", fake_vdb)
    monkeypatch.setattr(video, "_project_for_user",
                        lambda c, p, u: {"id": p, "chat_session_id": 55})
    monkeypatch.setattr(video, "_subscribe_gate_applies", lambda c, u: False)
    monkeypatch.setattr(video.storage, "is_configured", lambda: True)
    monkeypatch.setattr(video, "record_client_event",
                        lambda u, p, kind, detail=None, **k:
                        events.append((kind, detail)))
    monkeypatch.setattr(storage, "part_size_for", lambda n: PS)

    def call(fn, path, body):
        with app.test_request_context(path, method="POST", json=body):
            out = fn.__wrapped__(3624, 6495)
        return (out[0].get_json(), out[1]) if isinstance(out, tuple) \
            else (out.get_json(), 200)

    return type("Api", (), {"call": staticmethod(call), "events": events})


def _resume(api, uid, **extra):
    return api.call(video.resume_upload, "/projects/6495/uploads/resume", {
        "storage_key": MINE, "upload_id": uid, "part_size": PS,
        "bytes": NBYTES, "filename": "Mein Film.mov", "kind": "original",
        **extra})


def test_a_returning_studio_carries_on_the_fuller_upload(api, s3):
    old = _open(s3, ORPHAN, range(1, 12))
    uid = _open(s3, MINE, range(1, 3))
    out, status = _resume(api, uid, adopt=True)
    assert status == 200
    assert out["storage_key"] == ORPHAN and out["upload_id"] == old
    assert len(out["completed_parts"]) == 11
    assert out["bytes_done"] == 11 * PS
    assert api.events[-1][1]["adopted_from"] == MINE


def test_a_url_refresh_under_a_running_transfer_never_switches(api, s3):
    _open(s3, ORPHAN, range(1, 12))
    uid = _open(s3, MINE, range(1, 3))
    out, status = _resume(api, uid)
    assert status == 200
    assert out["storage_key"] == MINE and out["upload_id"] == uid
    assert len(out["completed_parts"]) == 2


def test_the_adopted_upload_completes_into_the_whole_film(api, s3):
    old = _open(s3, ORPHAN, range(1, 12))
    uid = _open(s3, MINE, range(1, 3))
    out, _ = _resume(api, uid, adopt=True)
    for p in out["part_urls"]:
        if p["url"]:
            s3.upload_part(Bucket="b", Key=ORPHAN, UploadId=old,
                           PartNumber=p["part_number"],
                           Body=io.BytesIO(_part(FILM, p["part_number"])))
    parts = storage.list_parts(ORPHAN, old)
    s3.complete_multipart_upload(Bucket="b", Key=ORPHAN, UploadId=old,
                                 MultipartUpload={"Parts": [
                                     {"PartNumber": p["part_number"],
                                      "ETag": p["etag"]} for p in parts]})
    assert s3.objects[ORPHAN]["data"] == FILM


def test_a_pick_from_another_browser_finds_the_fuller_upload(api, s3):
    old = _open(s3, ORPHAN, range(1, 12))
    _open(s3, MINE, range(1, 3))
    out, status = api.call(video.create_upload, "/projects/6495/uploads", {
        "filename": "Mein Film.mov", "bytes": NBYTES, "kind": "original",
        "content_id": CONTENT})
    assert status == 200 and out["resumed"] is True
    assert out["storage_key"] == ORPHAN and out["upload_id"] == old
    assert len(out["completed_parts"]) == 11

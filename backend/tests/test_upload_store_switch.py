"""An upload asked for while its store is down is told to wait, not to fail.

P0 #1063 (12 Nov 2026): R2 answered NotEntitled and the Studio showed the
provider's raw words and gave up 54 s before the failover landed. The upload
control calls now say ``storage_down`` so the Studio (askUntilAnswered in
upload.js) keeps the file and asks again until the other store takes it.

    cd backend && python -m pytest tests/test_upload_store_switch.py -q
"""
import contextlib
import os
import sys

import pytest
from flask import Flask

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import storage                                          # noqa: E402
from routes import mcp, video                           # noqa: E402


class _Refused(Exception):
    def __init__(self, code):
        super().__init__(
            f"An error occurred ({code}) when calling the "
            "CreateMultipartUpload operation: Please enable R2 through the "
            "Cloudflare Dashboard.")
        self.response = {"Error": {"Code": code}}


class _Cur:
    def execute(self, *a):
        pass

    def fetchone(self):
        return None


class _Conn:
    def cursor(self):
        return _Cur()


@pytest.fixture
def down(monkeypatch):
    @contextlib.contextmanager
    def vdb():
        yield _Conn()
    state = {"exc": _Refused("NotEntitled")}

    def presign(*a, **k):
        raise state["exc"]
    for mod in (video, mcp):
        monkeypatch.setattr(mod, "vdb", vdb)
        monkeypatch.setattr(mod, "_project_for_user",
                            lambda *a: {"id": 5655, "user_id": 2971})
    monkeypatch.setattr(storage, "is_configured", lambda: True)
    monkeypatch.setattr(storage, "presign_upload", presign)
    monkeypatch.setattr(storage, "resume_multipart", presign)
    monkeypatch.setattr(video, "_gate_refuses_more_uploads", lambda *a: False)
    return state


def _post(view, body):
    app = Flask(__name__)
    with app.test_request_context(json=body):
        resp, status = view.__wrapped__(2971, 5655)
        return resp.get_json(), status


BODY = {"filename": "a.mp4", "bytes": 82192438, "kind": "original"}


def test_a_start_while_the_store_refuses_the_account_says_wait(down):
    body, status = _post(video.create_upload, BODY)
    assert status == 503 and body["storage_down"] is True
    assert body["storage_code"] == "NotEntitled"
    assert "Cloudflare" not in body["error"] and "R2" not in body["error"]


def test_a_resume_says_the_same(down):
    body, status = _post(video.resume_upload, dict(
        BODY, storage_key="originals/5655/a.mp4", upload_id="u1"))
    assert status == 503 and body["storage_down"] is True


def test_a_store_that_does_not_answer_says_wait_too(down):
    down["exc"] = TimeoutError("read timed out")
    assert _post(video.create_upload, BODY)[0]["storage_down"] is True


def test_another_failure_reads_as_it_did(down):
    down["exc"] = ValueError("bad key")
    body, status = _post(video.create_upload, BODY)
    assert status == 502 and "storage_down" not in body
    assert body["error"] == "Could not prepare upload: bad key"


def test_an_assistant_is_told_when_to_ask_again(down):
    out = mcp._t_upload_start({"user_id": 2971}, {
        "project_id": 5655, "filename": "a.mp4", "kind": "original",
        "size_bytes": 82192438})
    assert out["structuredContent"]["retry_after_s"] == 60
    assert "Cloudflare" not in out["content"][0]["text"]


def test_a_completion_reads_the_current_mode_before_it_looks_for_the_bytes(
        down, monkeypatch):
    class Stop(Exception):
        pass
    order = []
    monkeypatch.setattr(storage, "ensure_mode", lambda: order.append("mode"))

    def look(*a, **k):
        order.append("store")
        raise Stop
    monkeypatch.setattr(storage, "head_bytes", look)
    with pytest.raises(Stop):
        video.complete_upload_core(2971, 5655, {
            "storage_key": "originals/5655/a.mp4", "filename": "a.mp4"})
    assert order == ["mode", "store"]

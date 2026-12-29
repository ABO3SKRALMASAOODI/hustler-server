"""An upload that carries on after its page is gone (#883, #401, 12 Nov 2026).

Background Fetch cannot send an Authorization header or anything that needs
a CORS preflight. A multipart transfer gets a handoff token that lets a plain
POST write parts of that one upload and finish it. Pinned here: the token is
scoped and is no login, relay-part takes it, handoff-complete finishes only
when storage holds every part, through the page's own completion code.

    cd backend && python -m pytest tests/test_upload_handoff.py -q
"""
import io
import json
import os
import sys

import jwt
import pytest
from flask import Flask

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import storage                                          # noqa: E402
from routes import video                                # noqa: E402
from routes.auth import token_required                  # noqa: E402
from video_services import upload_handoff               # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_upload_resume import _S3, _Cur, s3            # noqa: E402,F401

MIB = 1024 * 1024
SECRET = "k" * 40
KEY = "originals/7/a.mp4"


def _app():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = SECRET
    return app


def _token(nbytes, ps, key=KEY, upload_id="u1", project=7, kind="original"):
    with _app().app_context():
        return upload_handoff.mint(60, project, key, upload_id, kind, nbytes, ps)


@pytest.fixture
def routes(monkeypatch):
    import contextlib
    events, completes, readies = [], [], []

    @contextlib.contextmanager
    def fake_vdb():
        yield type("C", (), {"cursor": lambda self: _Cur()})()

    monkeypatch.setattr(video, "vdb", fake_vdb)
    monkeypatch.setattr(video, "_project_for_user",
                        lambda c, p, u: {"id": p} if u == 60 else None)
    monkeypatch.setattr(video, "record_client_event",
                        lambda *a, **k: events.append(a[2]))
    monkeypatch.setattr(video.storage, "is_configured", lambda: True)

    def fake_complete(user_id, project_id, data, studio=False):
        completes.append((user_id, project_id, data))
        return {"asset_id": 1}, 200
    monkeypatch.setattr(video, "complete_upload_core", fake_complete)

    def fake_ready(user_id, project_id, data):
        readies.append((user_id, project_id, data))
        return video.jsonify({"upload_state": "ready"}), 200
    monkeypatch.setattr(video, "_original_ready", fake_ready)

    def call(fn, query, data=b"", headers=None, project=7):
        with _app().test_request_context("/x" + query, method="POST",
                                         data=data, headers=headers or {}):
            r = fn(project_id=project)
        if isinstance(r, tuple):
            r, status = r
        else:
            status = r.status_code
        return status, r.get_json()
    return call, events, completes, readies


def test_the_token_is_scoped_and_is_no_login():
    nbytes, ps = 100 * MIB, 8 * MIB
    tok = _token(nbytes, ps)
    with _app().app_context():
        c = upload_handoff.read(tok, 7, key=KEY, upload_id="u1")
        assert c["u"] == 60 and c["n"] == nbytes and c["s"] == ps
        assert upload_handoff.read(tok, 8) is None, "another project"
        assert upload_handoff.read(tok, 7, key="originals/7/b.mp4") is None
        assert upload_handoff.read(tok, 7, upload_id="u2") is None
        assert upload_handoff.read("x" + tok, 7) is None
    # A login token check refuses it: no subject, and an audience.
    app = _app()

    @token_required
    def guarded(user_id):
        return {"user": user_id}
    with app.test_request_context("/", headers={"Authorization": f"Bearer {tok}"}):
        _, status = guarded()
    assert status == 401
    # And a login token is no handoff token.
    login = jwt.encode({"sub": 60}, SECRET, algorithm="HS256")
    with _app().app_context():
        assert upload_handoff.read(login, 7) is None


def test_only_an_open_multipart_transfer_gets_one(monkeypatch):
    with _app().test_request_context("/", base_url="http://entrepreneur.test"):
        out = upload_handoff.attach({"mode": "multipart", "upload_id": "u1",
                                     "storage_key": KEY, "part_size": 8 * MIB},
                                    60, 7, "original", 100 * MIB)
        assert out["handoff_token"] and out["handoff_max_bytes"] > 0
        # The browser reaches the API directly, over https.
        assert out["handoff_base"] == "https://entrepreneur.test"
        assert "handoff_token" not in upload_handoff.attach(
            {"mode": "single", "storage_key": KEY}, 60, 7, "original", 1)
        assert "handoff_token" not in upload_handoff.attach(
            {"mode": "multipart", "upload_id": None, "assembled": True,
             "storage_key": KEY, "part_size": 8 * MIB}, 60, 7, "original", 1)
        monkeypatch.setenv("UPLOAD_HANDOFF", "0")
        assert "handoff_token" not in upload_handoff.attach(
            {"mode": "multipart", "upload_id": "u1", "storage_key": KEY,
             "part_size": 8 * MIB}, 60, 7, "original", 100 * MIB)


def test_a_plain_post_with_the_token_writes_a_part(routes, s3):
    call, events, *_ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    fake = s3(_S3(nbytes, ps, stored=[]))
    tok = _token(nbytes, ps)
    q = f"?key={KEY}&kind=original&upload_id=u1&part_number=3&ht={tok}"
    status, body = call(video.relay_upload_part_route, q, data=b"x" * MIB)
    assert status == 200 and body["etag"] == '"relayed3"'
    assert fake.uploaded == [(3, MIB)]
    # The same token on another upload id, key or project writes nothing.
    for bad in (q.replace("upload_id=u1", "upload_id=u2"),
                q.replace("a.mp4", "b.mp4")):
        status, _ = call(video.relay_upload_part_route, bad, data=b"x")
        assert status == 401
    status, _ = call(video.relay_upload_part_route, q, data=b"x", project=8)
    assert status == 401
    assert fake.uploaded == [(3, MIB)]


def test_without_any_token_relay_part_still_needs_a_login(routes, s3):
    call, *_ = routes
    s3(_S3(100 * MIB, 8 * MIB, stored=[]))
    status, _ = call(video.relay_upload_part_route,
                     f"?key={KEY}&upload_id=u1&part_number=1", data=b"x")
    assert status == 401


def test_handoff_complete_waits_for_every_part(routes, s3):
    call, events, completes, _ = routes
    nbytes, ps = 100 * MIB, 8 * MIB          # 13 parts
    s3(_S3(nbytes, ps, stored=range(1, 13)))
    tok = _token(nbytes, ps)
    body = json.dumps({"to": "complete",
                       "payload": {"filename": "a.mp4", "storage_key": "x"}})
    status, out = call(video.handoff_complete, f"?ht={tok}", data=body)
    assert status == 409 and out["parts_in_storage"] == 12
    # The worker a sync woke sends exactly these (#1355, 29 Dec 2026).
    assert out["missing"] == [13]
    assert completes == []


def test_handoff_complete_finishes_through_the_pages_own_code(routes, s3):
    call, events, completes, _ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=range(1, 14)))
    tok = _token(nbytes, ps)
    # The body may not move the key: the token's key wins.
    body = json.dumps({"to": "complete", "payload": {
        "filename": "a.mp4", "storage_key": "originals/7/other.mp4"}})
    status, out = call(video.handoff_complete, f"?ht={tok}", data=body)
    assert status == 200 and out == {"asset_id": 1}
    user, project, data = completes[0]
    assert (user, project) == (60, 7)
    assert data["storage_key"] == KEY and data["upload_id"] == "u1"
    assert [p["part_number"] for p in data["parts"]] == list(range(1, 14))
    assert data["filename"] == "a.mp4"
    assert "upload_handoff_landed" in events
    assert "upload_handoff_landed" in video.CLIENT_EVENT_KINDS
    assert "upload_handed_off" in video.CLIENT_EVENT_KINDS


def test_an_upload_the_page_already_finished_is_answered_idempotently(routes, s3):
    call, _, completes, _ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=[], gone=True, assembled=nbytes))
    tok = _token(nbytes, ps)
    status, _ = call(video.handoff_complete, f"?ht={tok}",
                     data=json.dumps({"payload": {"filename": "a.mp4"}}))
    assert status == 200
    assert completes[0][2]["upload_id"] is None and completes[0][2]["parts"] == []


def test_a_deferred_original_finishes_through_original_ready(routes, s3):
    call, _, completes, readies = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=range(1, 14)))
    tok = _token(nbytes, ps)
    status, _ = call(video.handoff_complete, f"?ht={tok}", data=json.dumps(
        {"to": "original-ready", "payload": {"asset_id": 41}}))
    assert status == 200 and not completes
    assert readies[0][2]["asset_id"] == 41 and len(readies[0][2]["parts"]) == 13


def test_a_bad_token_finishes_nothing(routes, s3):
    call, _, completes, _ = routes
    s3(_S3(100 * MIB, 8 * MIB, stored=range(1, 14)))
    status, _ = call(video.handoff_complete, "?ht=nope", data=b"{}")
    assert status == 401 and not completes
    tok = _token(100 * MIB, 8 * MIB)
    status, _ = call(video.handoff_complete, f"?ht={tok}", data=b"{}", project=8)
    assert status == 401 and not completes


class _Heard:
    """client_events, as far as _handoff_heard_lately reads and writes it."""
    def __init__(self, monkeypatch):
        import contextlib
        self.rows, self.now, me = [], 0, self

        class Cur(_Cur):
            def execute(self, sql, params=None):
                self.heard = None
                if "AS heard" in sql:
                    project, kind, nbytes, seconds = params
                    self.heard = any(
                        r[0] == kind and str(r[1]["bytes"]) == nbytes
                        and r[1].get("via") == "handoff"
                        and me.now - r[2] < seconds for r in me.rows) or None
                    return
                super().execute(sql, params)

            def fetchone(self):
                return {"heard": 1} if self.heard else None

        @contextlib.contextmanager
        def fake_vdb():
            yield type("C", (), {"cursor": lambda self: Cur()})()
        monkeypatch.setattr(video, "vdb", fake_vdb)
        monkeypatch.setattr(
            video, "record_client_event",
            lambda *a, detail=None, **k: me.rows.append((a[2], detail, me.now)))

    def of(self, kind):
        return [r[1] for r in self.rows if r[0] == kind]


def test_a_handed_off_transfer_beats_from_its_first_part(routes, s3, monkeypatch):
    """P0 #401 (29 Dec 2026, p6965): a phone landed parts 2 and 3 after its
    page fell silent, no row said so, and it was filed as "nothing heard"."""
    call, *_ = routes
    heard = _Heard(monkeypatch)
    nbytes, ps = 130001061, 8 * MIB
    s3(_S3(nbytes, ps, stored=[]))
    tok = _token(nbytes, ps)

    def part(n):
        q = f"?key={KEY}&kind=original&upload_id=u1&part_number={n}&ht={tok}"
        assert call(video.relay_upload_part_route, q, data=b"x")[0] == 200
    part(2)
    assert len(heard.of("upload_progress")) == 1
    assert heard.of("upload_progress")[0]["via"] == "handoff"
    heard.now = 21
    part(3)
    part(4)
    assert len(heard.of("upload_progress")) == 1        # one a minute at most
    heard.now = 61
    part(5)
    assert len(heard.of("upload_progress")) == 2
    from ops_loop import intake
    assert "upload_handed_off" in intake.UPLOAD_ALIVE_KINDS


def test_a_worker_awake_with_parts_missing_leaves_one_row_a_wake(
        routes, s3, monkeypatch):
    call, *_ = routes
    heard = _Heard(monkeypatch)
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=range(1, 13)))
    tok = _token(nbytes, ps)
    for now in (0, 5, 200, 300):
        heard.now = now
        status, out = call(video.handoff_complete, f"?ht={tok}", data=b"{}")
        assert status == 409 and out["missing"] == [13]
    rows = heard.of("upload_handoff_asked")
    assert len(rows) == 2 and rows[0]["parts_missing"] == 1
    assert "upload_handoff_asked" in video.CLIENT_EVENT_KINDS
    # Awake is not sending: it must not keep a stopped upload out of the intake.
    from ops_loop import intake
    assert "upload_handoff_asked" not in intake.UPLOAD_ALIVE_KINDS


def test_a_part_is_kept_when_the_beat_check_fails(routes, s3, monkeypatch):
    call, *_ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=[]))
    tok = _token(nbytes, ps)
    real, calls = video.vdb, []

    def flaky():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("database away")
        return real()
    monkeypatch.setattr(video, "vdb", flaky)
    q = f"?key={KEY}&kind=original&upload_id=u1&part_number=2&ht={tok}"
    assert call(video.relay_upload_part_route, q, data=b"x")[0] == 200
    assert len(calls) > 1


def test_a_local_stack_keeps_its_own_scheme_and_the_env_wins(monkeypatch):
    with _app().test_request_context("/", base_url="http://127.0.0.1:5401"):
        assert upload_handoff.public_base() == "http://127.0.0.1:5401"
        monkeypatch.setenv("UPLOAD_HANDOFF_BASE", "https://api.example/")
        assert upload_handoff.public_base() == "https://api.example"


def test_a_phone_screen_recording_of_5_gb_can_be_handed_off(monkeypatch):
    """#401 (14 Nov 2026): 4.8 GB were left of a 5.1 GB phone recording when
    the phone hid the page; a 4 GiB bound made the page skip the hand-off."""
    monkeypatch.delenv("UPLOAD_HANDOFF_MAX_BYTES", raising=False)
    with _app().test_request_context("/", base_url="http://entrepreneur.test"):
        out = upload_handoff.attach({"mode": "multipart", "upload_id": "u1",
                                     "storage_key": KEY, "part_size": 16 * MIB},
                                    60, 7, "original", 5127679342)
    assert out["handoff_max_bytes"] >= 5127679342 - 315080704
    monkeypatch.setenv("UPLOAD_HANDOFF_MAX_BYTES", "nonsense")
    assert upload_handoff.max_bytes() == upload_handoff.DEFAULT_MAX_BYTES


def test_a_stale_handoff_resending_a_stored_part_is_answered_unread(routes, s3):
    """P0 #401 (6 Dec 2026, p6619): a phone's stale Background Fetch woke and
    re-sent parts the page had already stored over the same slow link. Such a
    part is answered with storage's own ETag before its body is read, the
    connection closes, nothing is written again and no false beat is made."""
    call, events, *_ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    fake = s3(_S3(nbytes, ps, stored=[1, 2, 3, 4]))
    writes = []
    real = fake.upload_part
    fake.upload_part = lambda **k: (writes.append(k["PartNumber"]), real(**k))[1]
    tok = _token(nbytes, ps)
    q = f"?key={KEY}&kind=original&upload_id=u1&part_number=4&ht={tok}"
    status, body = call(video.relay_upload_part_route, q, data=b"x" * ps)
    assert status == 200 and body["etag"] == '"etag4"' and body["already_stored"]
    assert writes == [] and "upload_progress" not in events
    # A part storage does not hold is written as before.
    q5 = f"?key={KEY}&kind=original&upload_id=u1&part_number=5&ht={tok}"
    status, body = call(video.relay_upload_part_route, q5, data=b"x" * ps)
    assert status == 200 and not body.get("already_stored") and writes == [5]
    # A stored part of another size (a different cut of the file) is rewritten.
    status, body = call(video.relay_upload_part_route, q, data=b"x" * MIB)
    assert status == 200 and not body.get("already_stored") and writes == [5, 4]


def test_a_signed_in_page_relay_is_never_skipped(routes, s3, monkeypatch):
    call, *_ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=[4]))
    asked = []
    monkeypatch.setattr(video.storage, "stored_part",
                        lambda *a: asked.append(a) or None)
    with _app().test_request_context(
            f"/x?key={KEY}&kind=original&upload_id=u1&part_number=4",
            method="POST", data=b"x" * ps):
        r = video.relay_upload_part(60, 7)
    assert asked == [] and (r[1] if isinstance(r, tuple) else r.status_code) == 200


def test_the_beat_says_what_storage_holds_not_the_last_parts_place(routes, s3, monkeypatch):
    """P0 #1355 (13 Dec 2026, p6777): parts arrive out of order. Part 972 of
    991 was reported as 98% sent while storage held 88%."""
    call, _, *_ = routes
    nbytes, ps = 100 * MIB, 8 * MIB
    s3(_S3(nbytes, ps, stored=[1, 2]))
    beats = []
    monkeypatch.setattr(video, "record_client_event",
                        lambda *a, detail=None, **k: beats.append((a[2], detail)))
    tok = _token(nbytes, ps)
    q = f"?key={KEY}&kind=original&upload_id=u1&part_number=12&ht={tok}"
    assert call(video.relay_upload_part_route, q, data=b"x" * ps)[0] == 200
    (kind, detail), = [b for b in beats if b[0] == "upload_progress"]
    assert detail["via"] == "handoff"
    assert detail["sent_bytes"] in (2 * ps, 3 * ps)      # never 12 parts' worth


class _CompletionCur:
    """No asset row for the key; the landing event exists when `landed`."""
    def __init__(self, landed):
        self.landed, self.row = landed, None

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        self.row = None
        if "FROM client_events" in q:
            assert "upload_landed" in q and params == (7, KEY)
            self.row = {"landed": 1} if self.landed else None

    def fetchone(self):
        return self.row


@pytest.mark.parametrize("landed", [True, False])
def test_a_late_handoff_of_a_removed_clip_is_not_a_failed_upload(
        monkeypatch, landed):
    """#2145 (30 Nov 2026, p6451): the clip landed, the customer took it out
    of the tray, and the browser's handoff finished the same upload again 97 s
    later. A file that never landed is still reported."""
    import contextlib
    events = []

    @contextlib.contextmanager
    def fake_vdb():
        yield type("C", (), {"cursor": lambda self: _CompletionCur(landed)})()
    monkeypatch.setattr(video, "vdb", fake_vdb)
    monkeypatch.setattr(video, "_project_for_user", lambda c, p, u: {"id": p})
    monkeypatch.setattr(video, "record_client_event",
                        lambda *a, **k: events.append(a[2]))
    monkeypatch.setattr(video.storage, "is_configured", lambda: True)
    monkeypatch.setattr(video.storage, "ensure_mode", lambda: None)
    monkeypatch.setattr(video.storage, "head_bytes", lambda key: None)
    out, status = video.complete_upload_core(
        60, 7, {"storage_key": KEY, "kind": "original", "filename": "a.mp4",
                "upload_id": None, "parts": []}, studio=True)
    if landed:
        assert status == 200 and out["removed"] and out["asset_id"] is None
        assert events == []
    else:
        assert status == 400 and events == ["upload_failed"]


def test_a_landing_records_the_key_a_late_completion_is_matched_by():
    import inspect
    assert '"storage_key": key' in inspect.getsource(video.complete_upload_core)
    assert video._clean_event_detail({"storage_key": KEY})["storage_key"] == KEY

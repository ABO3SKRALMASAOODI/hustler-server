"""A part survives a worker that dies half way (P0 #883, p6969, 30 Dec 2026).

A phone on a 10 KB/s link left a 1,991,200-byte file, one part, to the upload
worker. It woke three times and sent the part from byte 0 each time; nothing
ever landed. The worker now sends byte ranges that are kept, and the part is
written when they cover it.

    cd backend && python -m pytest tests/test_upload_pieces.py -q
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_upload_handoff import (KEY, MIB, _Heard, _token,   # noqa: E402,F401
                                 routes, s3)
from test_upload_resume import _S3                            # noqa: E402

import storage                                                # noqa: E402
from routes import video                                      # noqa: E402

N = 1991200
DATA = bytes(i * 7 % 251 for i in range(N))


class _Store(_S3):
    def __init__(self, *a, page=1000, **k):
        super().__init__(*a, **k)
        self.objects, self.page, self.bodies = {}, page, {}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = bytes(Body)

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix)
                      and k > (ContinuationToken or ""))
        page = keys[:self.page]
        return {"Contents": [{"Key": k} for k in page],
                "IsTruncated": len(keys) > len(page),
                "NextContinuationToken": page[-1] if page else None}

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop(o["Key"], None)

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body):
        if self.gone:
            return super().upload_part(Bucket, Key, UploadId, PartNumber, Body)
        self.bodies[PartNumber] = Body.read()
        self.sizes[PartNumber] = len(self.bodies[PartNumber])
        self.stored[PartNumber] = f'"e{PartNumber}"'
        return {"ETag": f'"e{PartNumber}"'}


def _send(call, tok, start, data, n=1):
    return call(video.relay_upload_piece,
                f"?key={KEY}&kind=original&upload_id=u1&part_number={n}"
                f"&ht={tok}&from={start}", data=data)


def test_pieces_from_separate_wakes_become_the_part(routes, s3, monkeypatch):
    call, *_ = routes
    heard = _Heard(monkeypatch)
    fake = s3(_Store(N, 8 * MIB, stored=[], page=2))
    tok = _token(N, 8 * MIB)
    assert _send(call, tok, 0, b"")[1] == {"ok": True, "held": 0, "stored": False,
                                            "etag": None}
    step, at = 262144, 0
    while at < N:
        # Every wake asks first and carries on from there.
        assert _send(call, tok, 0, b"")[1]["held"] == at
        status, out = _send(call, tok, at, DATA[at:at + step])
        assert status == 200
        at = min(N, at + step)
        assert out["held"] == at and out["stored"] is (at == N)
    assert fake.bodies == {1: DATA}
    assert fake.objects == {}, "the pieces are gone once the part is written"
    assert _send(call, tok, 0, b"")[1]["stored"] is True
    assert heard.of("upload_progress")[0]["sent_bytes"] == step, \
        "bytes kept in pieces are a sign of life"


def test_overlaps_and_gaps_are_handled(routes, s3):
    call, *_ = routes
    fake = s3(_Store(N, 8 * MIB, stored=[]))
    tok = _token(N, 8 * MIB)
    assert _send(call, tok, 900000, DATA[900000:])[1]["held"] == 0
    assert _send(call, tok, 0, DATA[:500000])[1]["held"] == 500000
    assert _send(call, tok, 100, DATA[100:300])[1]["held"] == 500000
    out = _send(call, tok, 400000, DATA[400000:1000000] )[1]
    assert out["stored"] is True and fake.bodies[1] == DATA


def test_a_piece_past_the_end_of_the_part_is_trimmed(routes, s3):
    call, *_ = routes
    fake = s3(_Store(N, 8 * MIB, stored=[]))
    assert _send(call, _token(N, 8 * MIB), 0, DATA + b"more")[1]["stored"]
    assert fake.bodies[1] == DATA


def test_the_token_reaches_this_upload_only(routes, s3):
    call, *_ = routes
    fake = s3(_Store(N, 8 * MIB, stored=[]))
    tok = _token(N, 8 * MIB)
    q = f"?key={KEY}&upload_id=u1&part_number=1&ht={tok}&from=0"
    for bad in (q.replace("upload_id=u1", "upload_id=u2"),
                q.replace("a.mp4", "b.mp4"), q.replace(tok, "nope")):
        assert call(video.relay_upload_piece, bad, data=b"x")[0] == 401
    assert call(video.relay_upload_piece, q, data=b"x", project=8)[0] == 401
    assert _send(call, tok, 0, b"x", n=2)[0] == 400
    assert fake.objects == {}


def test_an_upload_that_is_gone_says_so(routes, s3):
    call, *_ = routes
    s3(_Store(N, 8 * MIB, stored=[], gone=True))
    status, out = _send(call, _token(N, 8 * MIB), 0, DATA)
    assert status == 410 and out["gone"]


def test_a_finished_upload_leaves_no_pieces(routes, s3):
    call, _e, completes, _r = routes
    fake = s3(_Store(N, 8 * MIB, stored=[]))
    tok = _token(N, 8 * MIB)
    _send(call, tok, 0, DATA[:1000])
    fake.stored[1] = '"page"'                    # the page sent the part whole
    assert call(video.handoff_complete, f"?ht={tok}", data=b"{}")[0] == 200
    assert completes and fake.objects == {}
    assert storage.PIECES_PREFIX in storage.DELETE_PREFIXES


def test_a_resume_says_what_is_kept_in_pieces(routes, s3):
    """P0 #401 (project 6974): the reopened Studio read 0% over kept bytes."""
    call, *_ = routes
    n = 20 * MIB
    s3(_Store(n, 8 * MIB, stored=[2]))
    tok = _token(n, 8 * MIB)
    _send(call, tok, 0, b"a" * 1000, n=1)
    _send(call, tok, 1000, b"b" * 500, n=1)
    _send(call, tok, 700, b"c" * 10, n=3)              # a gap: nothing usable
    out = storage.resume_multipart(KEY, "u1", n, "video/mp4", 8 * MIB)
    assert out["kept_pieces"] == {"1": 1500}
    assert out["bytes_done"] == 8 * MIB


def test_an_open_page_gets_the_parts_etag_and_leaves_no_handoff_beat(
        routes, s3, monkeypatch):
    call, *_ = routes
    heard = _Heard(monkeypatch)
    fake = s3(_Store(N, 8 * MIB, stored=[]))
    q = (f"?key={KEY}&kind=original&upload_id=u1&part_number=1"
         f"&ht={_token(N, 8 * MIB)}&by=page&from=0")
    out = call(video.relay_upload_piece, q, data=DATA)[1]
    assert out["stored"] and out["etag"] == '"e1"' and fake.bodies[1] == DATA
    assert call(video.relay_upload_piece, q, data=b"")[1]["etag"] == '"e1"'
    assert heard.of("upload_progress") == []


def test_the_browsers_pieces_name_their_part_n_and_survive_a_race(routes, s3):
    call, *_ = routes
    fake = s3(_Store(N, 8 * MIB, stored=[]))
    q = f"?key={KEY}&kind=original&upload_id=u1&n=1&ht={_token(N, 8 * MIB)}"
    assert call(video.relay_upload_piece, q + "&from=1000000",
                data=DATA[1000000:])[1]["held"] == 0

    def raced(Bucket, Key):                       # the other request finished it
        fake.sizes[1], fake.stored[1] = N, '"other"'
        raise RuntimeError("NoSuchKey")
    fake.get_object = raced
    status, out = call(video.relay_upload_piece, q + "&from=0",
                       data=DATA[:1000000])
    assert status == 200 and out["stored"] and out["etag"] == '"other"'

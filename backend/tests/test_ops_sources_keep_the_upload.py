"""#3648: p6939 had one upload and 60-odd added clips. The session kept the newest 40 sources, so the upload was not
among them and the Reviewer measured the film against the clips."""
from ops_loop import sessions as S


def src(i, kind="video_clip"):
    return {"asset_id": i, "kind": kind}


def test_the_upload_stays_however_many_clips_were_added():
    rows = [src(1, "original")] + [src(i) for i in range(2, 60)] + [src(60, "proxy"), src(61, "music")]
    got = [x["asset_id"] for x in S.newest_with_main(rows)]
    assert len(got) == S.SOURCES_KEPT == 40
    assert got[0] == 1 and 60 in got and 61 in got
    assert got == sorted(got)                       # still oldest first
    assert got[1] == 60 - 37                        # and the newest of the rest


def test_a_short_list_is_untouched_and_uploads_alone_keep_the_cap():
    rows = [src(1, "original"), src(2, "proxy"), src(3)]
    assert S.newest_with_main(rows) == rows
    many = [src(i, "original") for i in range(50)]
    assert [x["asset_id"] for x in S.newest_with_main(many)] == list(range(10, 50))
    exactly = [src(i, "original") for i in range(40)] + [src(99)]
    assert [x["asset_id"] for x in S.newest_with_main(exactly)] == list(range(40))

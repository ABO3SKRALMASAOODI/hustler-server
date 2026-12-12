"""Ticket #2938/#2939 (11 Dec 2026, user 3855, project 6750).

An 8.66 GB 4K HEVC film uploaded over a 2.26 MB/s link. The Studio's rescue
built a 540p proxy in the browser (2.45 GB: the browser encoder did not hold
its target bitrate) and the presign refused it at a 2 GiB "abuse guard", so the
finished transcode was thrown away and the original crawled on alone.

A browser-built proxy is held to the same ceiling as the original it stands in
for: the presign accepts it, and the API advertises that same ceiling.
"""
import storage


def test_a_proxy_over_2_gib_is_accepted():
    ext, ctype = storage.validate_upload("proxy.mp4", 2_447_666_471, "proxy")
    assert ext == ".mp4"


def test_proxy_cap_is_the_original_ceiling():
    limits = storage.upload_limits()
    assert limits["proxy_max_bytes"] == limits["max_bytes"]
    storage.validate_upload("proxy.mp4", storage.max_upload_bytes(), "proxy")


def test_a_proxy_past_the_original_ceiling_is_still_refused():
    try:
        storage.validate_upload("proxy.mp4", storage.max_upload_bytes() + 1,
                                "proxy")
    except ValueError as e:
        assert "limit" in str(e)
    else:
        raise AssertionError("a proxy bigger than any original was accepted")

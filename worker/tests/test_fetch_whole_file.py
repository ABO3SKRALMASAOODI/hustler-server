"""Ticket 3020 (p6798, paying, 14 Dec 2026): a fetched clip is proven whole by
decoding, a cut-off transfer is fetched again as a browser, and a page whose
video sits in an embedded player is fetched through that player."""

import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

import config  # noqa: E402
import url_media  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="ffmpeg not installed")


def _clip(path, seconds=6):
    # moov at the front, like the CDN's file: the header survives the cut.
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
                    "-i", f"testsrc2=s=320x240:r=25:d={seconds}", "-f",
                    "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx264",
                    "-preset", "ultrafast", "-c:a", "aac", "-shortest",
                    "-movflags", "+faststart", str(path)], check=True)


@needs_ffmpeg
def test_decode_gap_sees_a_cut_file_the_header_hides(tmp_path):
    whole = tmp_path / "whole.mp4"
    _clip(whole)
    assert url_media.decode_gap(str(whole)) is None
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 3])
    # The header still promises the whole clip ...
    kind, probed = url_media.classify(str(cut))
    assert kind == url_media.KIND_VIDEO and probed["duration_s"] > 5
    # ... and decoding shows it is not there.
    assert "cut off" in url_media.decode_gap(str(cut))


def test_decode_gap_leaves_non_media_to_classify(tmp_path):
    junk = tmp_path / "x.mp4"
    junk.write_bytes(b"not media")
    assert url_media.decode_gap(str(junk)) is None


class _Proc:
    pid = 123

    def __init__(self, err, rc):
        self.err, self.returncode = err, rc

    def communicate(self, timeout=None):
        return "", self.err


def _quiet(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_PROXY", "")
    monkeypatch.setattr(config, "YTDLP_REMOTE_COMPONENTS", "")
    monkeypatch.setattr(url_media.ytaccess, "prepare_run_jar",
                        lambda *a, **k: None)
    monkeypatch.setattr(url_media.ytaccess, "pot_args", lambda: [])


def test_failed_run_leftover_is_refetched_as_a_browser(monkeypatch, tmp_path):
    """yt-dlp exits 1 after the CDN cut the transfer; its --no-part file is
    not a download. The retry impersonates a browser for the download too."""
    _quiet(monkeypatch)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append(list(cmd))
        (tmp_path / "dl.mp4").write_bytes(b"x" * (len(calls) * 10))
        if len(calls) == 1:
            return _Proc("ERROR: unable to download video data: HTTP Error "
                         "406: Not Acceptable", 1)
        return _Proc("", 0)

    monkeypatch.setattr(url_media.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(url_media, "decode_gap",
                        lambda p: ("the file arrived cut off"
                                   if os.path.getsize(p) == 10 else None))
    path, _ = url_media._extract_with_fallback("https://www.euronews.com/v/x",
                                               str(tmp_path))
    assert len(calls) == 2
    assert "--impersonate" not in calls[0]
    assert calls[1][calls[1].index("--impersonate") + 1] == "chrome"
    assert os.path.getsize(path) == 20


def test_failed_run_with_a_whole_file_keeps_it(monkeypatch, tmp_path):
    """A non-zero exit after a file that plays through (a skipped merge)
    keeps today's behaviour: the file is used."""
    _quiet(monkeypatch)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append(cmd)
        (tmp_path / "dl.mp4").write_bytes(b"media")
        return _Proc("ERROR: Postprocessing: merge failed", 1)

    monkeypatch.setattr(url_media.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(url_media, "decode_gap", lambda p: None)
    path, _ = url_media._extract_with_fallback("https://example.com/v",
                                               str(tmp_path))
    assert len(calls) == 1 and path.endswith("dl.mp4")


GUARDIAN = """<html><head>
<script type="application/ld+json">[{"@type":"NewsArticle","name":"x"}]</script>
<meta property="og:video:url" content="https://www.theguardian.com/world/video/x-video"/>
</head><body><figure><gu-island name="YoutubeBlockComponent" priority="critical"
props="{&quot;id&quot;:&quot;9e43&quot;,&quot;assetId&quot;:&quot;Wz3yAnHBeEg&quot;,&quot;isMainMedia&quot;:true}">
</gu-island></figure></body></html>"""


def test_page_embedded_media_reads_players_from_markup(tmp_path):
    (tmp_path / "page_https_-_x.dump").write_text(GUARDIAN)
    got = url_media._page_embedded_media(
        str(tmp_path), "https://www.theguardian.com/world/video/x-video")
    assert got == ["https://www.youtube.com/watch?v=Wz3yAnHBeEg"]
    (tmp_path / "page_https_-_x.dump").write_text(
        '<script type="application/ld+json">{"@type":"VideoObject",'
        '"contentUrl":"/media/a.mp4"}</script>')
    assert url_media._page_embedded_media(
        str(tmp_path), "https://news.example/v") == [
            "https://news.example/media/a.mp4"]


def test_page_with_no_media_fetches_its_embedded_player(monkeypatch,
                                                        tmp_path):
    """The Guardian: 403 as a plain client, 'Unsupported URL' as a browser,
    its video a YouTube atom; the fetch follows the atom."""
    _quiet(monkeypatch)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append(list(cmd))
        if len(calls) == 1:
            return _Proc("ERROR: HTTP Error 403: Forbidden", 1)
        if len(calls) == 2:
            assert "--write-pages" in cmd and kwargs.get("cwd") == str(
                tmp_path)
            (tmp_path / "x_https_-_guardian.dump").write_text(GUARDIAN)
            return _Proc("ERROR: Unsupported URL: https://www.theguardian.com"
                         "/world/video/x-video", 1)
        (tmp_path / "dl.mp4").write_bytes(b"media")
        return _Proc("", 0)

    monkeypatch.setattr(url_media.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(url_media.ytaccess, "extraction_strategies",
                        lambda: [{}])
    monkeypatch.setattr(url_media.net_fetch, "check_url", lambda u: None)
    path, _ = url_media._extract_with_fallback(
        "https://www.theguardian.com/world/video/x-video", str(tmp_path))
    assert path.endswith("dl.mp4")
    assert calls[-1][-1] == "https://www.youtube.com/watch?v=Wz3yAnHBeEg"
    assert not list(tmp_path.glob("*.dump"))

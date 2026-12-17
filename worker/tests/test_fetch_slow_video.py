"""Ticket 3292 (17 Dec 2026): a customer asked for a Neymar edit; five YouTube
fetches brought nothing. Two videos were only closed to embedded players, three
were 1080p50 HLS too slow for the 180 s clock."""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import types

import pytest

import agent_tools
import config
import media
import url_media
import ytaccess

LALIGA = ("[youtube] 40_R3lyMMRo: Video unavailable. This video contains "
          "content from LaLiga, who has blocked it from display on this "
          "website or application Watch on YouTube")
YT = "https://www.youtube.com/watch?v=40_R3lyMMRo"


def test_a_video_closed_to_embeds_is_asked_of_the_default_client(
        monkeypatch, tmp_path):
    asked = []

    def extract(url, workdir, prefer=None, client_override=None, **kw):
        asked.append(client_override)
        if client_override == "web_embedded":
            raise url_media.FetchMediaError(LALIGA)
        return "/tmp/dl.mp4", {}
    monkeypatch.setattr(url_media, "_extract", extract)
    got = url_media._extract_with_fallback(YT, str(tmp_path))
    assert got[0] == "/tmp/dl.mp4" and asked == ["web_embedded", None]


def test_a_private_video_is_still_the_answer_at_once(monkeypatch, tmp_path):
    asked = []

    def extract(url, workdir, **kw):
        asked.append(url)
        raise url_media.FetchMediaError("[youtube] x: Private video")
    monkeypatch.setattr(url_media, "_extract", extract)
    with pytest.raises(url_media.FetchMediaError, match="Private video"):
        url_media._extract_with_fallback(YT, str(tmp_path))
    assert len(asked) == 1 and not ytaccess.embed_refused("Private video")


def _answers(monkeypatch, tmp_path, *heights, **first_info):
    """YouTube's answers in order; 0 = nothing that tall. Returns the asks."""
    asked, todo = [], list(heights)

    def extract(url, workdir, client_override=None, least_height=0, **kw):
        asked.append((client_override, least_height))
        height = todo.pop(0)
        if not height:
            raise url_media.FetchMediaError("Requested format is not "
                                            "available")
        path = tmp_path / "dl.mp4"
        path.write_text(str(height))
        info = {"height": height, "format_id": "x"}
        return str(path), {**info, **(first_info if len(asked) == 1 else {})}
    monkeypatch.setattr(url_media, "_extract", extract)
    return asked


def test_a_360p_answer_is_asked_again_for_a_taller_one(monkeypatch, tmp_path):
    """K2csY1cMpfA: 640x360, then 1920x1080 a minute later."""
    asked = _answers(monkeypatch, tmp_path, 360, 1080)
    path, info = url_media._extract_with_fallback(YT, str(tmp_path))
    assert info["height"] == 1080 and open(path).read() == "1080"
    assert asked == [("web_embedded", 0), (None, 480)]
    assert [p.name for p in tmp_path.iterdir()] == ["dl.mp4"]


def test_a_video_that_is_small_arrives_as_it_is(monkeypatch, tmp_path):
    asked = _answers(monkeypatch, tmp_path, 360, 0)
    path, info = url_media._extract_with_fallback(YT, str(tmp_path))
    assert info["height"] == 360 and open(path).read() == "360"
    assert len(asked) == 2


def test_a_picture_made_lighter_for_time_is_not_asked_again(
        monkeypatch, tmp_path):
    asked = _answers(monkeypatch, tmp_path, 360, lighter_for_time=True)
    assert url_media._extract_with_fallback(
        YT, str(tmp_path))[1]["height"] == 360
    assert len(asked) == 1


def _hls(name, height, tbr):
    return {"format_id": name, "height": height, "tbr": tbr, "ext": "mp4",
            "vcodec": "avc1", "acodec": "mp4a", "protocol": "m3u8_native"}


# What YouTube offered for ez6Jm6RmzVE, 678 s.
OFFERED = [_hls("93", 360, 700), _hls("94", 480, 1300), _hls("300", 720, 3600),
           _hls("301", 1080, 6424)]


def _pick(room, formats=OFFERED, now=None, got=0):
    info = {**(now or formats[-1]), "duration": 678, "formats": formats}
    return url_media._lighter_format(info, got, room, 500 << 20, 1920)


def test_the_format_fits_the_measured_speed():
    assert _pick(450e6) is None                 # it will be here in time
    assert _pick(300e6) == "300"                # 720p fits whole
    assert _pick(60e6) == "300"                 # only 360p fits: sharp part
    assert _pick(60e6, now=OFFERED[2]) is None  # already the lightest sharp


def test_separate_streams_change_to_the_best_that_fits():
    sep = [{"format_id": str(h), "height": h, "filesize": b, "vcodec": "av01",
            "acodec": "none", "protocol": "https"}
           for h, b in ((360, 30e6), (720, 120e6), (1080, 400e6))]
    sound = {"format_id": "251", "vcodec": "none", "acodec": "opus",
             "filesize": 10e6, "protocol": "https", "tbr": 130}
    now = {"format_id": "1080+251", "requested_formats": [sep[-1], sound]}
    assert _pick(200e6, sep + [sound], now) == "720+251"
    assert _pick(60e6, sep + [sound], now) == "360+251"


def test_a_main_video_is_never_cut_short(monkeypatch):
    with url_media.main_video_limits():
        assert not url_media._can_keep_first_part(OFFERED[-1])
        assert _pick(60e6) == "93"
    assert url_media._can_keep_first_part(OFFERED[-1])


@pytest.fixture(scope="module")
def stream(tmp_path_factory):
    """A real 40 s HLS ladder: 1080p and 720p."""
    root = tmp_path_factory.mktemp("hls")
    for h, rate in ((720, "400k"), (1080, "1600k")):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
             f"testsrc2=s={h * 16 // 9}x{h}:r=10:d=40", "-f", "lavfi", "-i",
             "sine=d=40", "-c:v", "libx264", "-preset", "ultrafast", "-b:v",
             rate, "-maxrate", rate, "-bufsize", rate, "-g", "10", "-c:a",
             "aac", "-f", "hls", "-hls_time", "1", "-hls_list_size", "0",
             str(root / f"v{h}.m3u8")], check=True)
    (root / "top.m3u8").write_text(
        "#EXTM3U\n" + "".join(
            f'#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={h * 16 // 9}x{h},'
            f'CODECS="avc1.640028,mp4a.40.2"\nv{h}.m3u8\n'
            for h, bw in ((720, 700000), (1080, 2400000))))
    return root


@pytest.fixture
def slow_site(stream, monkeypatch):
    """serve(seconds per fragment by height) -> the link of the ladder."""
    servers = []

    def serve(waits):
        class Site(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a):
                super().__init__(*a, directory=str(stream))

            def log_message(self, *a):
                pass

            def do_GET(self):
                for height, wait in waits.items():
                    if self.path.startswith(f"/v{height}") and \
                            self.path.endswith(".ts"):
                        time.sleep(wait)
                try:
                    super().do_GET()
                except OSError:
                    pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{srv.server_port}/top.m3u8"
    monkeypatch.setattr(url_media.egress_guard, "url", lambda: "")
    monkeypatch.setattr(config, "YTDLP_REMOTE_COMPONENTS", "")
    monkeypatch.setattr(config, "FETCH_TIMEOUT_S", 25.0)
    monkeypatch.setattr(url_media, "PACE_WATCH_S", 4.0)
    monkeypatch.setattr(url_media, "PACE_RESERVE_S", 1.0)
    yield serve
    for srv in servers:
        srv.shutdown()


def test_a_slow_video_arrives_whole_in_a_lighter_format(slow_site, tmp_path):
    path, info = url_media._extract(slow_site({1080: 1.0, 720: 0.05}),
                                    str(tmp_path))
    got = media.probe(path)
    assert got["height"] == 720 and got["duration"] > 38
    assert not info.get("first_part_of_s")


def test_what_arrived_before_the_clock_is_a_clip(slow_site, tmp_path):
    path, info = url_media._extract(slow_site({1080: 2.0, 720: 2.0}),
                                    str(tmp_path))
    got = media.probe(path)
    assert got["height"] == 720 and 3 <= got["duration"] < 30
    assert info["first_part_of_s"] == pytest.approx(40, abs=1)
    kind, probed = url_media.classify(path)
    assert kind == url_media.KIND_VIDEO and probed["has_audio"]


def test_the_byte_limit_keeps_the_first_part(slow_site, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "FETCH_MAX_BYTES", 4 << 20)
    monkeypatch.setattr(url_media, "PACE_WATCH_S", 99.0)
    path, info = url_media._extract(slow_site({1080: 0.8}), str(tmp_path))
    assert 2 << 20 < os.path.getsize(path) <= 4 << 20
    assert media.probe(path)["duration"] > 3


def test_a_stream_that_passed_the_byte_limit_is_cut_to_fit(tmp_path):
    """The stream is looked at once a second, so it can be past the limit when
    it is stopped. The kept part was then refused as over the limit."""
    src = tmp_path / "dl.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=1280x720:r=25:d=20", "-c:v", "libx264", "-g",
                    "25", "-b:v", "4M", "-f", "mpegts", str(src)], check=True)
    (tmp_path / "dl.info.json").write_text(json.dumps(
        {**_hls("300", 720, 4000), "duration": 60}))
    limit = os.path.getsize(src) // 2
    assert url_media._keep_first_part(str(tmp_path), limit)
    kept = tmp_path / "dl.first.mp4"
    assert 0.5 * limit < os.path.getsize(kept) <= limit
    assert media.probe(str(kept))["duration"] > 3


def test_a_stuck_extractor_is_still_killed(monkeypatch, tmp_path):
    began = time.monotonic()
    with pytest.raises(url_media.FetchMediaError, match="longer than 2s"):
        url_media._run_ytdlp([sys.executable, "-c",
                              "import time; time.sleep(60)"], 2, 2,
                             lambda: False)
    assert time.monotonic() - began < 15


def test_the_tool_says_the_file_is_the_opening(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_tools, "_execution_policy", lambda c: "redesign")
    monkeypatch.setattr(agent_tools.remote, "fetch_available", lambda: True)
    monkeypatch.setattr(
        agent_tools.remote, "run_fetch_remote", lambda *a, **k: {
            "ok": True, "storage_key": "fetched/1/a.mp4", "kind": url_media.KIND_VIDEO,
            "filename": "a.mp4", "source_url": YT, "bytes": 5,
            "duration_s": 161.0, "first_part_of_s": 678.0, "width": 1280,
            "height": 720, "has_audio": True})
    monkeypatch.setattr(agent_tools, "_queue_remote_download_review",
                        lambda *a: 0)
    ctx = types.SimpleNamespace(
        workdir=str(tmp_path), project_id=1, job={"user_id": 7},
        project={"user_id": 7}, urls_fetched=[],
        db=types.SimpleNamespace(run=lambda *a, **k: 5))
    out = agent_tools.fetch_url(ctx, YT)
    assert out.startswith("Downloaded")
    assert "opening 161s" in out and "runs 678s" in out

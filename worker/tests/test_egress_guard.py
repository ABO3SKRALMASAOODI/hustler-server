"""#3088: a DNS-rebinding host passed check_url and yt-dlp then connected to
the internal address on its own second lookup. Through egress_guard there is
one lookup, and the connection goes to the address it checked."""
import http.server
import os
import shutil
import socket
import subprocess
import sys
import threading

import pytest
import requests

import config
import egress_guard
import net_fetch
import url_media
import webrecord

HOST = "rebind.example"


class _Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, dict(self.headers)))
        body = b"internal secret"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def inside():
    """A server on an internal address: what an SSRF is after."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _answers(monkeypatch, *lookups):
    """getaddrinfo for HOST answers each of `lookups` in turn, then the last."""
    real, left = socket.getaddrinfo, list(lookups)

    def fake(host, port, *a, **kw):
        if host != HOST:
            return real(host, port, *a, **kw)
        ip = left.pop(0) if len(left) > 1 else left[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]
    monkeypatch.setattr(socket, "getaddrinfo", fake)


def _via(url):
    proxy = egress_guard.url()
    return requests.get(url, proxies={"http": proxy, "https": proxy},
                        timeout=10)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "0.0.0.0",
                                  "169.254.169.254", "[::1]", "2852039166"])
def test_internal_addresses_are_refused(inside, host):
    r = _via(f"http://{host}:{inside.server_port}/")
    assert r.status_code in (403, 502)
    assert inside.seen == []


def test_a_tunnel_to_an_internal_address_is_refused(inside):
    with pytest.raises(requests.exceptions.ProxyError):
        _via(f"https://127.0.0.1:{inside.server_port}/")


def test_a_rebinding_host_reaches_only_the_address_that_was_checked(
        inside, monkeypatch):
    _answers(monkeypatch, "93.184.216.34", "127.0.0.1")
    dialled = []

    def dial(address, timeout=None, **kw):
        dialled.append(address[0])
        raise OSError("no network in tests")
    monkeypatch.setattr(egress_guard.socket, "create_connection", dial)
    with pytest.raises(net_fetch.FetchError):
        egress_guard._dial(HOST, inside.server_port)
    assert dialled == ["93.184.216.34"] and inside.seen == []


def test_a_public_host_is_fetched_through_it(inside, monkeypatch):
    monkeypatch.setattr(net_fetch, "resolve_public", lambda h: ["127.0.0.1"])
    r = _via(f"http://{HOST}:{inside.server_port}/a/b?c=d")
    assert r.text == "internal secret"
    path, headers = inside.seen[0]
    assert path == "/a/b?c=d" and headers["Host"].startswith(HOST)


def test_yt_dlp_itself_cannot_reach_an_internal_address(inside):
    """The real yt-dlp, without the up-front check: the guard alone holds."""
    pytest.importorskip("yt_dlp")
    run = subprocess.run(
        [sys.executable, "-m", "yt_dlp", "--ignore-config", "--quiet",
         "--retries", "0", "--proxy", egress_guard.url(), "--",
         f"http://127.0.0.1:{inside.server_port}/x.mp4"],
        capture_output=True, text=True, timeout=90)
    assert run.returncode != 0 and inside.seen == []


def _yt_dlp_command(monkeypatch, tmp_path, url):
    got = []

    def popen(cmd, **kw):
        got.extend(cmd)
        raise FileNotFoundError
    monkeypatch.setattr(url_media.subprocess, "Popen", popen)
    with pytest.raises(url_media.FetchMediaError):
        url_media._extract(url, str(tmp_path))
    return got


def test_the_extractor_goes_through_the_guard(monkeypatch, tmp_path):
    cmd = _yt_dlp_command(monkeypatch, tmp_path, "http://site.example/v")
    assert cmd[cmd.index("--proxy") + 1] == egress_guard.url()


def test_youtube_keeps_its_own_route(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "YTDLP_PROXY", "http://egress.example:1")
    cmd = _yt_dlp_command(monkeypatch, tmp_path, "https://youtu.be/abc")
    assert cmd[cmd.index("--proxy") + 1] == "http://egress.example:1"
    assert cmd.count("--proxy") == 1


def test_the_recorder_sends_loopback_through_the_guard_too():
    proxy = webrecord._browser_proxy()
    assert proxy == {"server": egress_guard.url(), "bypass": "<-loopback>"}


def test_chromium_cannot_reach_an_internal_address(inside):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        if not os.path.exists(p.chromium.executable_path):
            pytest.skip("no Chromium here")
        browser = p.chromium.launch(proxy=webrecord._browser_proxy(),
                                    args=["--no-sandbox"])
        try:
            page = browser.new_page()
            r = page.goto(f"http://localhost:{inside.server_port}/")
            assert r.status in (403, 502)
        finally:
            browser.close()
    assert inside.seen == []


# ── #3020: a file that arrived cut off ──────────────────────────────────

@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    out = tmp_path_factory.mktemp("clip") / "whole.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=s=640x360:d=8:r=30", "-f", "lavfi", "-i", "sine=d=8",
         "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart",
         str(out)], check=True, timeout=120)
    return out.read_bytes()


def _fetch(monkeypatch, tmp_path, bodies):
    calls = []

    def download(url, workdir):
        body = bodies[min(len(calls), len(bodies) - 1)]
        calls.append(len(body))
        path = os.path.join(workdir, "dl.mp4")
        with open(path, "wb") as f:
            f.write(body)
        return path, url
    monkeypatch.setattr(url_media, "_download_direct", download)
    monkeypatch.setattr(net_fetch, "check_url", lambda *a, **k: "site.example")
    monkeypatch.setattr(url_media, "CUT_OFF_WAITS_S", (0.0, 0.0, 0.0))
    return calls, lambda: url_media.fetch("http://site.example/v.mp4",
                                          str(tmp_path), prefer="video")


def test_a_cut_off_file_is_fetched_again_until_it_is_whole(
        monkeypatch, tmp_path, clip):
    part = clip[:len(clip) // 4]
    calls, go = _fetch(monkeypatch, tmp_path, [part, part, clip])
    got = go()
    assert got["bytes"] == len(clip) and len(calls) == 3


def test_a_whole_file_is_fetched_once(monkeypatch, tmp_path, clip):
    calls, go = _fetch(monkeypatch, tmp_path, [clip])
    assert go()["bytes"] == len(clip) and len(calls) == 1


def test_a_file_that_is_always_cut_off_is_never_called_downloaded(
        monkeypatch, tmp_path, clip):
    _, go = _fetch(monkeypatch, tmp_path, [clip[:len(clip) // 4]])
    with pytest.raises(url_media.FetchMediaError, match="first part"):
        go()


# ── #423/#3085: a proof job's lease follows its windows ─────────────────

def test_a_proof_lease_follows_the_windows_it_renders():
    import remote
    flat = config.cloudflare_timeout_for("preview_check")

    def lease(ranges):
        return remote._call_lease_s({"type": "preview_check",
                                     "payload": {"check_ranges": ranges}})
    assert lease([[0, 4], [6, 9]]) == lease(None) == flat
    # p6777: 3,881 s of windows had reached 44% when the flat lease ended it.
    assert lease([[0, 3880.86]]) >= 900 / 0.44 * 1.5
    assert lease([[0, 10 ** 7]]) <= config.cloudflare_timeout_for("preview")

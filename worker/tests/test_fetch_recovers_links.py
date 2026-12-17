"""Links customers pasted that fetch_url gave up on although it could do better
(ticket 10, 13 and 15 Dec 2026): a spent fallback proxy hid YouTube's own
answer, a short wall ended the fetch, news sites refused yt-dlp's client, and a
Guardian page's YouTube player went unseen."""

import http.server
import os
import sys
import threading
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))

import agent_tools  # noqa: E402
import config  # noqa: E402
import tool_outcome  # noqa: E402
import url_media  # noqa: E402

YT = "https://www.youtube.com/watch?v=d9mS6Z84E9w"
FB = "http://fallback.invalid:1"
# Production's own words, 15 Dec 2026.
AGE = ("[youtube] d9mS6Z84E9w: Sign in to confirm your age. This video may be "
       "inappropriate for some users. Use --cookies-from-browser or --cookies "
       "for the authentication.")
WALL = "[youtube] x: Sign in to confirm you're not a bot"
SPENT = ("[youtube] d9mS6Z84E9w: Unable to download API page: ('Unable to "
         "connect to proxy', OSError('Tunnel connection failed: 402 Payment "
         "Required')) (caused by ProxyError(...))")
GUARDIAN = ("https://www.theguardian.com/world/video/2026/dec/12/"
            "drone-footage-shows-aftermath-of-explosion-at-serbian-factory-video")
ATOM = ('<html><body><div data-video-id="othervideo1"></div>'
        '<div class="dcr" data-component="youtube-atom" data-atom-id="9e43" '
        'data-video-id="Wz3yAnHBeEg"></div>'
        '<div data-component="youtube-atom" data-video-id="AAAAAAAAAAA"></div>')


@pytest.fixture
def ladder(monkeypatch):
    """Run the ladder with outcome(proxy, n) standing in for each yt-dlp call."""
    def run(outcome, url=YT, fallbacks=(FB,), pause=20):
        calls, naps = [], []
        monkeypatch.setattr(config, "YTDLP_PROXY_FALLBACK", fallbacks)
        monkeypatch.setattr(config, "FETCH_WALL_PAUSE_S", pause)
        monkeypatch.setattr(url_media, "_clear_partials", lambda w: None)
        monkeypatch.setattr(url_media, "time", types.SimpleNamespace(
            monotonic=lambda: 0.0, sleep=naps.append, time=lambda: 0.0))

        def fake(link, workdir, prefer=None, client_override=None,
                 use_cookies=True, format_mode="adaptive", proxy=None,
                 impersonate=False):
            calls.append(types.SimpleNamespace(
                url=link, proxy=proxy, impersonate=impersonate))
            said = outcome(calls[-1], len(calls))
            if said:
                raise url_media.FetchMediaError(said)
            return "/tmp/dl.mp4", {"title": "ok"}
        monkeypatch.setattr(url_media, "_extract", fake)
        try:
            got = url_media._extract_with_fallback(url, "/tmp")
        except url_media.FetchMediaError as exc:
            got = str(exc)
        return got, calls, naps
    return run


def test_an_age_restricted_video_is_named_and_spends_no_other_route(ladder):
    got, calls, naps = ladder(lambda c, n: SPENT if c.proxy else AGE)
    assert got == url_media.YOUTUBE_AGE
    assert all(c.proxy is None for c in calls) and naps == []


def test_a_rung_that_opens_an_age_restricted_video_still_wins(ladder):
    got, calls, _ = ladder(lambda c, n: AGE if n < 3 else None)
    assert got[0] == "/tmp/dl.mp4" and len(calls) == 3


def test_a_spent_fallback_never_replaces_youtubes_answer(ladder):
    got, calls, _ = ladder(lambda c, n: SPENT if c.proxy else WALL, pause=0)
    assert "not a problem with the link" in got and "402" not in got
    assert sum(c.proxy == FB for c in calls) == 1


def test_a_short_wall_is_waited_out(ladder):
    rungs = len(url_media.ytaccess.extraction_strategies())

    def outcome(c, n):
        if c.proxy:
            return SPENT
        return WALL if n <= rungs else None
    got, calls, naps = ladder(outcome)
    assert got[0] == "/tmp/dl.mp4"
    assert naps == [20] and calls[-1].proxy is None


def test_a_dead_fallback_gives_way_to_the_next_one(ladder):
    got, calls, _ = ladder(
        lambda c, n: None if c.proxy == "http://b.invalid:2"
        else SPENT if c.proxy else WALL,
        fallbacks=(FB, "http://b.invalid:2"))
    assert got[0] == "/tmp/dl.mp4"


def test_a_dead_primary_still_tries_the_fallback(ladder):
    got, calls, _ = ladder(lambda c, n: None if c.proxy else SPENT)
    assert got[0] == "/tmp/dl.mp4" and [c.proxy for c in calls] == [None, FB]


def test_every_route_down_stays_our_own_failure(ladder):
    got, _, naps = ladder(lambda c, n: SPENT)
    assert "Unable to connect to proxy" in got and naps == []


@pytest.mark.parametrize("status", ["403: Forbidden", "406: Not Acceptable"])
def test_a_site_that_refuses_ytdlp_is_asked_as_a_browser(ladder, status):
    got, calls, _ = ladder(
        lambda c, n: None if c.impersonate else
        f"[generic] x: Unable to download webpage: HTTP Error {status}",
        url="https://www.euronews.com/video/2026/12/13/x")
    assert got[0] == "/tmp/dl.mp4"
    assert [c.impersonate for c in calls] == [False, True]


def test_impersonation_covers_the_media_file_too(monkeypatch, tmp_path):
    (tmp_path / "dl.mp4").write_bytes(b"media")
    seen = []
    monkeypatch.setattr(config, "YTDLP_REMOTE_COMPONENTS", "")

    class Proc:
        pid = 1
        returncode = 0

        def communicate(self, timeout=None):
            return "", ""
    monkeypatch.setattr(url_media.subprocess, "Popen",
                        lambda cmd, **k: seen.append(cmd) or Proc())
    url_media._extract("https://example.com/a", str(tmp_path), impersonate=True)
    assert seen[0][seen[0].index("--impersonate") + 1] == "chrome"


def test_a_page_that_plays_a_youtube_video_yields_that_video(
        monkeypatch, ladder):
    monkeypatch.setattr(url_media, "_browser_page", lambda u, **k: ATOM)

    def outcome(c, n):
        if "youtube.com" in c.url:
            return None
        return ("Unsupported URL: …" if c.impersonate else
                "[generic] x: Unable to download webpage: HTTP Error 403")
    got, calls, _ = ladder(outcome, url=GUARDIAN)
    assert got[0] == "/tmp/dl.mp4"
    assert calls[-1].url == "https://www.youtube.com/watch?v=Wz3yAnHBeEg"


def test_a_page_without_a_player_keeps_its_own_answer(monkeypatch, ladder):
    monkeypatch.setattr(url_media, "_browser_page",
                        lambda u, **k: '<a href="https://youtube.com/user/x">')
    got, calls, _ = ladder(lambda c, n: "Unsupported URL: …", url=GUARDIAN)
    assert got == "Unsupported URL: …" and len(calls) == 1


def test_the_tool_names_the_age_limit_instead_of_a_retryable_failure(
        monkeypatch, tmp_path):
    monkeypatch.setattr(agent_tools, "_execution_policy", lambda c: "redesign")
    monkeypatch.setattr(agent_tools.remote, "fetch_available", lambda: True)
    monkeypatch.setattr(agent_tools.remote, "run_fetch_remote", lambda *a, **k:
                        {"ok": False, "error": url_media.YOUTUBE_AGE})
    ctx = types.SimpleNamespace(workdir=str(tmp_path), project_id=6847,
                                job={"user_id": 7}, urls_fetched=[])
    out = tool_outcome.from_legacy(agent_tools.fetch_url(ctx, YT))
    assert out.status == "prerequisite"
    assert "age-restricted" in out.message and "another upload" in out.message


# A CDN that closes every connection after a few MB (Euronews, 13-15 Dec 2026):
# yt-dlp's two retries made three connections, so each of the four fetches
# stopped at the same byte and the customer got no clip.
@pytest.fixture
def capped_site():
    """serve(body, cap): each connection carries at most cap bytes of body."""
    servers = []

    def serve(body, cap, ranges=True, dead=(0, 0)):
        """dead: requests (from, to) in which nothing past cap is sent."""
        class Site(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                asked = self.headers.get("Range") if ranges else None
                at, _, to = (asked or "bytes=0-").split("=")[1].partition("-")
                at, to = int(at), min(int(to or len(body)), len(body) - 1)
                srv.asked.append(asked)
                stop = min(at + cap, to + 1)
                if dead[0] <= len(srv.asked) < dead[1]:
                    stop = min(stop, cap)
                self.send_response(206 if asked else 200)
                self.send_header("Content-Type", "video/mp4")
                if asked:
                    self.send_header("Content-Range",
                                     f"bytes {at}-{to}/{len(body)}")
                self.send_header("Content-Length", str(to + 1 - at))
                self.end_headers()
                try:
                    self.wfile.write(body[at:stop])
                except OSError:
                    pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        srv.asked = []
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_port}/clip.mp4"
    yield serve
    for srv in servers:
        srv.shutdown()


@pytest.fixture
def no_guard(monkeypatch):
    # The guard refuses loopback, which is where the test site lives.
    monkeypatch.setattr(url_media.egress_guard, "url", lambda: "")
    monkeypatch.setattr(config, "YTDLP_REMOTE_COMPONENTS", "")
    monkeypatch.setattr(url_media, "RESUME_WAITS_S", (0.0,) * 5)
    monkeypatch.setattr(url_media, "RESUME_RETRY_SLEEP_S", 0)


def test_a_spell_in_which_nothing_more_arrives_is_waited_out(
        capped_site, no_guard, tmp_path):
    body = os.urandom(3 << 20)
    srv, link = capped_site(body, 1 << 20, dead=(0, 25))
    path, _ = url_media._extract(link, str(tmp_path), impersonate=True)
    with open(path, "rb") as f:
        assert f.read() == body
    assert len(srv.asked) >= 25


@pytest.mark.parametrize("impersonate", [False, True])
def test_a_site_that_cuts_every_connection_still_yields_the_whole_file(
        capped_site, no_guard, tmp_path, impersonate):
    body = os.urandom(3 << 20)
    srv, link = capped_site(body, 256 << 10)
    path, _ = url_media._extract(link, str(tmp_path), impersonate=impersonate)
    with open(path, "rb") as f:
        assert f.read() == body
    assert len(srv.asked) > 10


def test_a_site_that_cannot_resume_still_ends(
        capped_site, no_guard, tmp_path):
    body = os.urandom(1 << 20)
    srv, link = capped_site(body, 256 << 10, ranges=False)
    path, _ = url_media._extract(link, str(tmp_path))
    assert os.path.getsize(path) < len(body)      # _whole_file judges it
    assert len(srv.asked) < 200


def test_a_file_is_finished_in_pieces(capped_site, no_guard, tmp_path):
    body = os.urandom(3 << 20)
    srv, link = capped_site(body, 64 << 10, dead=(0, 4))
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--quiet",
           "--no-part", "--no-continue", "--retries", "2",
           "--write-info-json", "-o", str(tmp_path / "dl.%(ext)s"), "--", link]
    code, _, _ = url_media._run_ytdlp(cmd, 60, 60)
    had = url_media._fetched_bytes(str(tmp_path))
    assert code and 0 < had < len(body)
    asked = len(srv.asked)
    url_media._run_ytdlp(url_media._resume_cmd(
        cmd, str(tmp_path / "dl.info.json"), True), 60, 60)
    assert url_media._fetched_bytes(str(tmp_path)) > had
    first, last = srv.asked[asked].split("=")[1].split("-")
    assert int(first) == had and int(last) - had < 1 << 20


def test_a_resume_that_runs_out_of_time_does_not_end_the_fetch(
        monkeypatch, tmp_path):
    (tmp_path / "dl.mp4").write_bytes(b"part")
    (tmp_path / "dl.info.json").write_text("{}")

    def slow(*a):
        raise url_media.FetchMediaError("that link took longer than 180s")
    monkeypatch.setattr(url_media, "_run_ytdlp", slow)
    cmd = ["yt", "--no-continue", "--retries", "2", "--", "u"]
    code, _, _ = url_media._resume(cmd, str(tmp_path),
                                   url_media.time.monotonic() + 60, 180,
                                   1, "", "cut", True)
    assert code == 1 and (tmp_path / "dl.mp4").exists()

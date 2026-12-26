"""Turn a URL the user pasted into a file on disk we can trust.

The user says "add this song: <link>" or "cut in this clip: <link>". Two very
different kinds of URL arrive:

* A DIRECT file — Dropbox/Drive/S3/a CDN/a stock library. The bytes are at the
  end of the URL. net_fetch downloads it under the address, size and
  wall-clock limits documented there.
* A PAGE — YouTube, TikTok, Vimeo, SoundCloud. The media is behind a player,
  assembled from separate audio and video streams. Only an extractor
  (yt-dlp) can resolve that.

We do not ask the user which one they pasted; we work it out. The order is
"cheap check first": a HEAD-ish ranged GET tells us the content type without
pulling a body, and only a non-media answer escalates to the extractor. A URL
that looks direct but turns out not to be falls back too, because content-type
headers are frequently wrong and being wrong here would mean telling the user
their perfectly good link is broken.

CLASSIFICATION IS BY FFPROBE, NEVER BY EXTENSION OR CONTENT-TYPE. A server
that calls an mp4 `application/octet-stream` is ordinary; a URL ending `.mp3`
that serves an HTML error page is also ordinary. The only thing that knows
what a file actually is, is the decoder that has to open it. Everything else
is a hint used to route, never to decide.

SECURITY. The direct path is hardened in net_fetch (resolve-then-verify-peer,
per-hop redirect checks, byte and time caps) — read that module's docstring.
The extractor path is a genuinely weaker boundary and it is worth being
explicit about why: yt-dlp does its own networking, so the address check we
make up front covers only the URL the user handed us, not a second lookup of
that name or the CDN URLs an extractor derives from the page. So yt-dlp is
given egress_guard as its proxy (#3088): every connection it makes goes to an
address that was resolved once and checked. We also refuse non-HTTP schemes
(which kills `file://` reads), pass --ignore-config so no on-disk yt-dlp config
can inject --exec or a proxy, and bound the whole thing with a subprocess
timeout and a byte cap.
"""

import contextlib
import contextvars
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from urllib.parse import urlparse, unquote, urljoin as requests_urljoin
import html.parser as _html_parser

import config
import egress_guard
import io_telemetry
import media
import motion_judge
import net_fetch
import ytaccess


class FetchMediaError(Exception):
    pass


# Extensions that mean "the URL IS the file". Used only to skip the probe
# request on the common case — never to decide what the file is.
DIRECT_EXT = {
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".mpg", ".mpeg", ".ts",
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".aiff",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".tiff",
}

# Container/codec names ffprobe reports for still images. An image arrives as
# a "video stream" with one frame, so without this list every PNG would be
# filed as a video clip.
_IMAGE_CODECS = {"png", "mjpeg", "jpeg", "webp", "bmp", "tiff", "apng",
                 "heic", "gif"}
# ffprobe names the GIF container "gif", NOT "gif_pipe" — the _pipe suffix
# only appears for the raw single-image demuxers. Getting that wrong filed
# every still GIF as a 0.04-second video clip.
_IMAGE_FORMATS = {"png_pipe", "image2", "jpeg_pipe", "webp_pipe", "bmp_pipe",
                  "tiff_pipe", "gif", "webp"}

# DB asset kinds this module can produce. Deliberately the EXISTING kinds —
# a fetched clip is a clip. Giving fetched media its own kind would mean a
# migration, a new CHECK constraint, and a branch in every surface that
# already knows how to show a video_clip, in exchange for nothing: where a
# file came from is provenance, and provenance belongs in meta.
KIND_VIDEO = "video_clip"
KIND_AUDIO = "music"
KIND_IMAGE = "image_ref"

# Per-kind byte ceilings, matching the upload limits in backend/storage.py so
# a link and a drag-and-drop of the same file behave the same way. The
# download itself is capped at the largest of these (we cannot know the kind
# before the bytes arrive), then the real ceiling is applied after ffprobe.
KIND_MAX_BYTES = {
    KIND_VIDEO: config.FETCH_CLIP_MAX_BYTES,
    KIND_AUDIO: config.FETCH_AUDIO_MAX_BYTES,
    KIND_IMAGE: config.FETCH_IMAGE_MAX_BYTES,
}

KIND_LABEL = {KIND_VIDEO: "video clip", KIND_AUDIO: "audio",
              KIND_IMAGE: "image"}

# A link pasted as the project's MAIN video (25 Oct 2026: nine users pasted a
# YouTube or Drive link instead of uploading, and none got a video in) is a
# whole recording, not a clip for the edit: it gets the main video's limits
# for the duration of one fetch (see main_video_limits).
_LIMITS = contextvars.ContextVar("url_media_limits", default=None)


def _limit(name, default):
    limits = _LIMITS.get() or {}
    value = limits.get(name)
    return default if value is None else value


@contextlib.contextmanager
def main_video_limits():
    """Within this block, fetch() takes a main video: up to
    config.LINK_IMPORT_MAX_BYTES and LINK_IMPORT_MAX_DURATION_S (the index
    analyses the first MAX_DURATION_S of anything longer), with
    LINK_IMPORT_TIMEOUT_S for the download."""
    token = _LIMITS.set({"max_bytes": config.LINK_IMPORT_MAX_BYTES,
                         "max_duration_s": config.LINK_IMPORT_MAX_DURATION_S,
                         "timeout_s": config.LINK_IMPORT_TIMEOUT_S})
    try:
        yield
    finally:
        _LIMITS.reset(token)

_EXT_FOR_KIND = {KIND_VIDEO: ".mp4", KIND_AUDIO: ".mp3", KIND_IMAGE: ".png"}


def _url_ext(url):
    try:
        path = unquote(urlparse(url).path or "")
    except Exception:
        return ""
    return os.path.splitext(path)[1].lower()


def looks_direct(url):
    """True when the URL path ends in a media extension we recognise."""
    return _url_ext(url) in DIRECT_EXT


def _ffprobe(path):
    out = media.run(["ffprobe", "-v", "error", "-print_format", "json",
                     "-show_format", "-show_streams", path], timeout=120)
    return json.loads(out)


def _boxes_run_past_the_end(path):
    """An MP4/MOV whose own top-level boxes are longer than the file."""
    size = os.path.getsize(path)
    at = 0
    with open(path, "rb") as f:
        while at + 8 <= size:
            f.seek(at)
            head = f.read(16)
            length, name = int.from_bytes(head[:4], "big"), head[4:8]
            if at == 0 and name not in (b"ftyp", b"moov", b"mdat", b"free",
                                        b"skip", b"wide", b"styp"):
                return False            # not this family of container
            if length == 1 and len(head) == 16:
                length = int.from_bytes(head[8:16], "big")
            elif length == 0:
                return False            # "to the end of the file"
            if length < 8:
                return False            # trailing junk, not a box
            at += length
    return at > size


def cut_off(path, duration_s=None):
    """Did only the first part of this file arrive?

    Duration and size come from the header, so a faststart MP4 cut at 2 MiB
    of 17 probed as a healthy 59 s clip and was saved as "Downloaded" with
    not one playable frame (p6798, ticket #3020). Two measurements must
    agree: the container says it is longer than the file, and nothing in the
    last tenth can be read."""
    try:
        if not _boxes_run_past_the_end(path):
            return False
        size = os.path.getsize(path)
        start = max(0.0, float(duration_s or 0.0) * 0.9)
        out = media.run(["ffprobe", "-v", "error", "-print_format", "json",
                         "-read_intervals", f"{start:.3f}%",
                         "-show_entries", "packet=pts_time,pos,size", path],
                        timeout=120)
        for packet in json.loads(out).get("packets") or []:
            # A seek it cannot make starts over at the beginning: only what
            # is really in the tail says the tail arrived.
            if float(packet.get("pts_time") or 0.0) < start:
                continue
            pos = int(packet.get("pos") or -1)
            if 0 <= pos and pos + int(packet.get("size") or 0) <= size:
                return False
        return True
    except (OSError, ValueError, TypeError):
        return False
    except Exception as exc:  # noqa: BLE001 - ffprobe could not read the tail
        print(f"[fetch_url] the end of the file does not read: "
              f"{str(exc)[:160]}", flush=True)
        return True


# Waits before asking again for a file that arrived cut off. A CDN edge still
# filling its copy serves the whole file moments later.
CUT_OFF_WAITS_S = (0.0, 3.0, 10.0)


def _whole_file(path, kind, probed, info, again):
    """The fetched media, asked for again while it is cut off.
    `again()` fetches it once more: (path, info)."""
    for wait in CUT_OFF_WAITS_S + (None,):
        if kind == KIND_IMAGE or not cut_off(path, probed.get("duration_s")):
            return path, kind, probed, info
        if wait is None:
            break
        print(f"[fetch_url] only {os.path.getsize(path)} bytes of the file "
              "arrived; fetching it again", flush=True)
        time.sleep(wait)
        path, info = again()
        kind, probed = classify(path)
    raise FetchMediaError("the site sent only the first part of that file "
                          "each time we asked for it")


def classify(path):
    """(kind, info) for a downloaded file, decided by what a decoder sees.

    The awkward case this exists to get right is an MP3 with embedded cover
    art. ffprobe reports it as having a video stream, so a naive
    "has a video stream => it's a video" test files every such track as a
    silent one-frame clip. The rule is therefore about the PICTURE: a video
    stream that is a still image, or that carries no more than a single frame,
    is artwork, not footage."""
    try:
        data = _ffprobe(path)
    except Exception as e:
        raise FetchMediaError(
            f"that file is not audio, video or an image we can read ({e})")

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v is None and a is None:
        raise FetchMediaError("that file has no audio or video in it")

    fmt_names = set((fmt.get("format_name") or "").split(","))

    def _still(stream):
        """A single picture rather than footage.

        Two questions, both needed. Is the codec/container an image one at all
        (an h264 stream never is), and does it hold more than one frame? An
        animated GIF and a still GIF share a codec AND a container, so only
        the frame count separates them — and when ffprobe declines to report
        nb_frames, a real duration is the fallback signal, because a still has
        none worth speaking of."""
        if stream is None:
            return False
        # The container saying "this is cover art" is the most reliable signal
        # there is, and it is the one that settles an MP3 with embedded
        # artwork — where every other heuristic gets it wrong.
        if (stream.get("disposition") or {}).get("attached_pic"):
            return True
        codec = (stream.get("codec_name") or "").lower()
        if codec not in _IMAGE_CODECS and not (fmt_names & _IMAGE_FORMATS):
            return False
        try:
            frames = int(stream.get("nb_frames") or 0)
        except (TypeError, ValueError):
            frames = 0
        if frames > 1:
            return False
        if frames == 0:
            # The STREAM's runtime, never the container's. An MP3 with cover
            # art reports the audio's length as the container duration, so
            # asking the container files the artwork as a 3-minute video.
            try:
                if float(stream.get("duration") or 0) > 0.2:
                    return False          # no frame count, but it has runtime
            except (TypeError, ValueError):
                pass
        return True

    # An image never has an audio track, so `a is None` is part of the test —
    # it is also what keeps an MP3's embedded cover art from being mistaken
    # for a picture (that case falls through to the audio branch below).
    if v is not None and a is None and _still(v):
        return KIND_IMAGE, {
            "width": int(v.get("width") or 0),
            "height": int(v.get("height") or 0),
        }

    if a is not None and (v is None or _still(v)):
        try:
            duration = float(fmt.get("duration") or a.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        if duration <= 0:
            raise FetchMediaError("that audio file has no readable duration")
        return KIND_AUDIO, {"duration_s": round(duration, 3)}

    # Everything left is real footage — hand it to the same probe the indexer
    # uses so a fetched clip and an uploaded one describe themselves
    # identically (display dimensions, rotation applied, VFR detected).
    try:
        info = media.probe(path)
    except media.MediaError as e:
        raise FetchMediaError(f"could not read that video ({e})")
    return KIND_VIDEO, {
        "duration_s": info["duration"],
        "width": info["width"],
        "height": info["height"],
        "fps": info["fps"],
        "has_audio": info["has_audio"],
    }


_ADDRESSY = re.compile(
    r"https?://\S+"                       # URLs the extractor derived
    r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?"  # bare IPv4, optionally with a port
    r"|\[[0-9A-Fa-f:]+\](?::\d+)?"        # bracketed IPv6
    r"|:\d{2,5}\b")                       # a stray port


def _safe_detail(text):
    """An extractor's own words, with anything address-shaped removed.

    The reason for the scrub: yt-dlp's stderr is returned to the model and
    then to the user, and it names whatever host and port it tried. Since the
    URL is attacker-chosen, an unredacted error message turns this tool into a
    port scanner with a readable oracle — 'Connection refused' and 'timed out'
    on an internal address are different answers, and both are useful to
    someone mapping our network. The prose is what makes an error actionable
    ('Private video', 'Sign in to confirm your age'), so it survives; the
    addresses do not."""
    cleaned = _ADDRESSY.sub("…", text or "")
    cleaned = cleaned.replace("ERROR: ", "").strip()
    return cleaned or "no media found at that link"


def _ytdlp_available():
    if not config.URL_FETCH_EXTRACTOR:
        return False
    try:
        import yt_dlp  # noqa: F401
        return True
    except Exception:
        return False


# The bot-wall vocabulary and the whole cookie story live in ytaccess now —
# song_find and the boot probe speak them too, and three copies of "what
# does YouTube's refusal look like" would drift.
_bot_walled = ytaccess.bot_walled


PACE_CHECK_EVERY_S = 1.0


def _run_ytdlp(cmd, timeout_s, stated_s, pace=None):
    """(exit code, stdout, stderr) of one yt-dlp run, killed at timeout_s.
    stated_s is the whole fetch's limit, for the sentence a user reads.
    pace: asked every second; True ends the run early (see _Pace)."""
    try:
        # start_new_session puts yt-dlp in its OWN process group, so the
        # timeout below can kill the ffmpeg it spawns for the merge/transcode
        # too. Killing only yt-dlp orphans that ffmpeg, which then keeps
        # burning the single vCPU and holding disk long after the turn ended —
        # invisible, because nothing is waiting on it any more.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                errors="replace", start_new_session=True)
    except FileNotFoundError:
        raise FetchMediaError("the link extractor is not installed")
    stop_at = time.monotonic() + timeout_s
    while True:
        left = max(0.0, stop_at - time.monotonic())
        try:
            out, err = proc.communicate(
                timeout=min(left, PACE_CHECK_EVERY_S) if pace else left)
            break
        except subprocess.TimeoutExpired:
            if pace and time.monotonic() < stop_at and not pace():
                continue
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            proc.kill()
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        raise FetchMediaError(
            f"that link took longer than {stated_s:.0f}s to "
            "download")
    return proc.returncode, out, err


# How long a transfer is measured before its end is predicted, and the seconds
# kept back for the merge.
PACE_WATCH_S = 12.0
PACE_RESERVE_S = 15.0
# An HLS format's tbr is its PEAK bandwidth. Ticket 3292's video: 6424 kbit/s
# stated, 4600 to 4800 delivered.
HLS_REAL_SHARE = 0.75
# The smallest picture that still makes a clip worth cutting.
WORTH_CUTTING_HEIGHT = 720
# Never change to less than this.
LEAST_HEIGHT = 360
# YouTube sometimes answers one request with its 360p stream alone and the
# next one, seconds later, with every size (_sharper_answer).
SMALL_ANSWER_HEIGHT = 480
YOUTUBE_FRAGMENTS = 4


def _read_info(workdir):
    try:
        with open(os.path.join(workdir, "dl.info.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _has(fmt, track):
    return (fmt.get(track) or "none") != "none"


def _is_hls(fmt):
    return str(fmt.get("protocol") or "").startswith("m3u8")


def _format_bytes(fmt, duration_s):
    """What a format weighs, or 0 when nothing says."""
    if fmt.get("filesize"):
        return float(fmt["filesize"])
    by_rate = float(fmt.get("tbr") or 0) * 125 * float(duration_s or 0)
    if _is_hls(fmt):
        return by_rate * HLS_REAL_SHARE
    return float(fmt.get("filesize_approx") or 0) or by_rate


def _can_keep_first_part(info):
    """One stream with picture and sound, written in order as it arrives: the
    part that is here plays. Not for a project's main video, which a customer
    expects whole."""
    return (_LIMITS.get() is None and not info.get("requested_formats")
            and _is_hls(info) and _has(info, "vcodec")
            and _has(info, "acodec"))


def _lighter_format(info, got, room, max_bytes, max_height):
    """The yt-dlp format to change to when the one being fetched will not be
    here in time, or None to carry on. room: bytes that still fit the time."""
    duration = info.get("duration")
    now = info.get("requested_formats") or [info]
    weight = sum(_format_bytes(f, duration) for f in now)
    if not weight or (weight - got <= room and weight <= max_bytes):
        return None
    formats = info.get("formats") or []
    sound = max((f for f in formats
                 if _has(f, "acodec") and not _has(f, "vcodec")),
                key=lambda f: float(f.get("tbr") or f.get("abr") or 0),
                default=None)
    choices = []
    for f in formats:
        height = int(f.get("height") or 0)
        if not (_has(f, "vcodec") and LEAST_HEIGHT <= height <= max_height):
            continue
        name, size = f.get("format_id"), _format_bytes(f, duration)
        whole = _has(f, "acodec")
        if not whole and sound:
            name, size = f"{name}+{sound['format_id']}", \
                size + _format_bytes(sound, duration)
        if name and 0 < size < weight:
            choices.append((height, size, name, whole and _is_hls(f)))
    fits = [c for c in choices if c[1] <= min(room, max_bytes)]
    best = max(fits, default=None)
    if best and best[0] >= WORTH_CUTTING_HEIGHT:
        return best[2]
    if _can_keep_first_part(info):
        # The whole video would only fit too small to cut with: a sharp first
        # part is worth more, and the lightest sharp stream holds most of it.
        sharp = [c for c in choices
                 if c[3] and c[0] >= WORTH_CUTTING_HEIGHT]
        return min(sharp, key=lambda c: c[1])[2] if sharp else None
    best = best or min(choices, key=lambda c: c[1], default=None)
    return best[2] if best else None


class _Pace:
    """Watches one transfer (ticket 3292, 17 Dec 2026: 11 minutes of 1080p50
    came through the proxy at 1.4 MB/s, so five fetches ran into the 180 s
    clock and the customer got nothing from any of them). Says stop once, when
    the measured speed misses the deadline and `lighter` names a format that
    does not; and at the byte limit, which HLS never declares up front."""

    def __init__(self, workdir, deadline, max_bytes, max_height,
                 may_change=True):
        self.workdir, self.deadline = workdir, deadline
        self.max_bytes, self.max_height = max_bytes, max_height
        self.judged, self.began, self.lighter = not may_change, None, None

    def __call__(self):
        # Without yt-dlp's own merge and fixup output, which is a second copy.
        got = 0
        for path in glob.glob(os.path.join(self.workdir, "dl.*")):
            if ".temp." in path or path.endswith(".info.json"):
                continue
            with contextlib.suppress(OSError):  # a fragment just joined
                got += os.path.getsize(path)
        now = time.monotonic()
        if got >= 0.95 * self.max_bytes and _can_keep_first_part(
                _read_info(self.workdir)):
            return True
        if self.judged or not got:
            return False
        if self.began is None:
            self.began = (now, got)
            return False
        seconds = now - self.began[0]
        if seconds < PACE_WATCH_S:
            return False
        self.judged = True
        speed = (got - self.began[1]) / seconds
        room = speed * max(0.0, self.deadline - now - PACE_RESERVE_S)
        info = _read_info(self.workdir)
        self.lighter = _lighter_format(info, got, room, self.max_bytes,
                                       self.max_height)
        if self.lighter:
            print(f"[fetch_url] {speed / 1e6:.2f} MB/s is too slow for "
                  f"format {info.get('format_id')}; changing to "
                  f"{self.lighter}", flush=True)
        return bool(self.lighter)


def _keep_first_part(workdir, max_bytes):
    """The clock or the byte limit ended an HLS stream: turn what arrived into
    a file that plays. True when there is one."""
    info = _read_info(workdir)
    src = os.path.join(workdir, f"dl.{info.get('ext') or 'mp4'}")
    if not _can_keep_first_part(info) or not os.path.exists(src):
        return False
    out = os.path.join(workdir, "dl.first.mp4")
    try:
        media.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-map", "0:v:0",
                   "-map", "0:a:0?", "-c", "copy",
                   # Between two looks the stream can pass the byte limit; the
                   # part that fits is kept, not refused for its size. ffmpeg
                   # writes one last chunk past -fs, hence the megabyte.
                   "-fs", str(int(0.97 * max_bytes) - (1 << 20)),
                   "-movflags", "+faststart", out], timeout=120)
        seconds = media.probe(out)["duration"]
    except Exception as exc:  # noqa: BLE001 the clock's own sentence stands
        print(f"[fetch_url] the first part does not play: {str(exc)[:160]}",
              flush=True)
        if os.path.exists(out):
            os.remove(out)
        return False
    for path in glob.glob(os.path.join(workdir, "dl.*")):
        if path != out and not path.endswith(".info.json"):
            os.remove(path)
    print(f"[fetch_url] out of time: keeping the first {seconds:.0f}s of "
          f"{info.get('duration')}s", flush=True)
    return True


def _fetched_bytes(workdir):
    """Bytes of media yt-dlp has put in workdir so far."""
    return sum(os.path.getsize(p)
               for p in glob.glob(os.path.join(workdir, "dl.*"))
               if not p.endswith(".info.json"))


# Waits between resumes that added nothing. Euronews' CDN has spells of minutes
# in which an edge sends the first 1-4 MB of a file and not a byte more, and
# then serves all of it (15 Dec 2026, ticket 10).
RESUME_WAITS_S = (1.0, 3.0, 8.0, 15.0, 25.0)
RESUME_RETRY_SLEEP_S = 0.5


def _resume_cmd(cmd, meta, pieces):
    """The same yt-dlp run, carrying on with the file it left unfinished.
    pieces: ask for 1 MB at a time, which a CDN caches apart from the file."""
    cmd = cmd[:cmd.index("--")]
    cmd[cmd.index("--no-continue")] = "--continue"
    if pieces:
        cmd += ["--http-chunk-size", str(1 << 20)]
    else:
        # A site that closes every connection after a few MB: allow it many.
        cmd[cmd.index("--retries") + 1] = "10"
    return cmd + ["--retry-sleep", f"http:{RESUME_RETRY_SLEEP_S}",
                  "--load-info-json", meta]


def _resume(cmd, workdir, deadline, stated_s, code, out, err, patient):
    """Carry on with a download that broke off, from where it stopped and on
    the same media URL: the last (exit code, stdout, stderr).

    yt-dlp gives up after two retries and leaves the first part of the file.
    Fetching it again from zero stopped at the same byte (tickets 10, 3020)."""
    meta = os.path.join(workdir, "dl.info.json")
    have, dry, pieces = _fetched_bytes(workdir), 0, False
    waits = RESUME_WAITS_S if patient else ()
    while code and have and os.path.exists(meta):
        print(f"[fetch_url] the transfer stopped at {have} bytes "
              f"({_safe_detail((err or '').strip()[-200:])}); resuming"
              f"{' in pieces' if pieces else ''}", flush=True)
        left = deadline - time.monotonic()
        if left <= 1:
            break
        try:
            code, out, err = _run_ytdlp(_resume_cmd(cmd, meta, pieces), left,
                                        stated_s)
        except FetchMediaError:
            break           # out of time: _whole_file judges what is here
        got = _fetched_bytes(workdir)
        if code and got <= have:
            if dry >= len(waits) or (
                    deadline - time.monotonic() <= waits[dry] + 1):
                break
            time.sleep(waits[dry])
            dry += 1
            pieces = not pieces
        else:
            dry = 0
        have = got
    return code, out, err


def _extract(url, workdir, prefer=None, client_override=None,
             use_cookies=True, format_mode="adaptive", proxy=None,
             impersonate=False, least_height=0):
    """Pull media out of a page with yt-dlp. Returns (path, info dict).

    Runs as a subprocess rather than through the python API so a hung or
    runaway extractor is killed by a timeout we control — the agent loop only
    checks its wall clock between tool calls, so an extractor that never
    returns would otherwise hang the whole turn.

    client_override: an --extractor-args player_client value for the retry
    path. YouTube bot-checks datacenter IPs on the default web client far
    more aggressively than on the tv/mweb clients, so a bot-walled first
    attempt earns ONE retry with alternate clients (see fetch below). This
    is best-effort — when YouTube blocks both, the honest error stands.

    least_height: only a picture at least this tall will do; yt-dlp answers
    "Requested format is not available" before it downloads anything smaller.

    impersonate: browser impersonation for the generic extractor (curl-cffi,
    pinned in requirements.txt). Off by default, as in yt-dlp itself: some
    sites break under it (yt-dlp issue 11335). Only the retry after a site
    refused yt-dlp's own client turns it on (_extract_with_fallback)."""
    max_bytes = _limit("max_bytes", config.FETCH_MAX_BYTES)
    timeout_s = _limit("timeout_s", config.FETCH_TIMEOUT_S)
    # Choose the project delivery height for video inserts and the configured
    # default when there is no source geometry yet.
    from export_context import rendition_size
    size = rendition_size() if prefer != KIND_AUDIO else None
    max_height = size[1] if size else config.FETCH_MAX_HEIGHT
    fmt = (f"bv*[height<={max_height}]+ba/"
           f"b[height<={max_height}]/bv*+ba/b")
    if least_height:
        tall = f"[height>={least_height}][height<={max_height}]"
        fmt = f"bv*{tall}+ba/b{tall}"
    cmd = [sys.executable, "-m", "yt_dlp",
           # No on-disk config may influence this run. A user-level yt-dlp
           # config could otherwise inject --exec or a proxy into a process
           # we are running against an untrusted URL.
           "--ignore-config",
           "--no-playlist",            # a channel link must not pull 500 videos
           "--no-progress", "--quiet", "--no-warnings",
           "--no-part", "--no-continue",
           "--no-mtime",
           "--socket-timeout", "20",
           "--retries", "2",
           # --max-filesize only checks a DECLARED size, and nothing is
           # declared for the fragmented (HLS/DASH) streams the big platforms
           # actually serve. It is a useful early-out, not a bound.
           "--max-filesize", str(max_bytes),
           # Refuse LIVE streams. This is the one genuinely unbounded case: a
           # 24/7 stream has no end, so it would download until the timeout
           # killed it, having burned the whole budget and the disk.
           #
           # Deliberately NOT also filtering on duration. yt-dlp rejects an
           # entry whose filter field is missing, and the Generic extractor —
           # which is what handles ordinary sites — reports no duration until
           # after the download. Adding `duration < N` here rejected every
           # such link, verified against a real page. The duration cap is
           # therefore applied in fetch() once ffprobe can actually see it,
           # with the subprocess timeout and the finished-file size check
           # bounding the download itself.
           "--match-filter", "!is_live",
           "--write-info-json",
           "-o", os.path.join(workdir, "dl.%(ext)s")]
    if client_override:
        cmd += ["--extractor-args", f"youtube:player_client={client_override}"]
    if impersonate:
        # Both: the first covers the page, the second every other request, the
        # media file included (Euronews answers 406 on that too, 13 Dec).
        cmd += ["--extractor-args", "generic:impersonate",
                "--impersonate", "chrome"]
    # Operator cookies, resolved and normalized by ytaccess (five delivery
    # doors, one normalizer) — always a WRITABLE per-run copy that dies
    # with the workdir, never a mounted or shared file.
    run_cookies = ytaccess.prepare_run_jar(workdir) if use_cookies else None
    if run_cookies:
        cmd += ["--cookies", run_cookies]
    # Operator-supplied proxy (config.YTDLP_PROXY): the no-account route
    # past YouTube's bot wall. Keep every other provider on its existing
    # direct path: the proxy is a YouTube access fix, not a new dependency
    # for SoundCloud, Vimeo, TikTok, or the generic extractor.
    # ``proxy`` overrides it for one fallback route (_extract_with_fallback).
    route = config.YTDLP_PROXY if proxy is None else proxy
    if ytaccess.is_youtube_url(url):
        # Through the proxy one HLS fragment at a time moved 0.6-1.4 MB/s and
        # four moved 2.4-2.9 (17 Dec 2026). They are still joined in order.
        cmd += ["--concurrent-fragments", str(YOUTUBE_FRAGMENTS)]
        if route:
            cmd += ["--proxy", route]
    else:
        # yt-dlp resolves names itself, after our address check: a rebinding
        # host steered it at an internal address (#3088). Through the guard
        # it can only reach the address that was checked.
        cmd += ["--proxy", egress_guard.url()]
    # The EJS challenge solver (see config.YTDLP_REMOTE_COMPONENTS): without
    # it, the cookie-mode client path resolves NO formats.
    if config.YTDLP_REMOTE_COMPONENTS:
        cmd += ["--remote-components", config.YTDLP_REMOTE_COMPONENTS]
    # PO tokens (ytaccess.pot_args): anonymous proof-of-origin from the
    # baked bgutil script — the door past the wall that needs no account.
    cmd += ytaccess.pot_args()
    progressive = format_mode == "progressive"
    if prefer == KIND_AUDIO:
        # The user asked for a song. Pulling the video track and throwing it
        # away wastes the bulk of the download — except on the progressive
        # availability rung, where the combined stream is intentionally the
        # path around a CDN 403 on adaptive audio.
        audio_fmt = "b[height<=480]/b" if progressive else "ba/b"
        cmd += ["-f", audio_fmt, "--extract-audio", "--audio-format", "mp3"]
    else:
        video_fmt = (f"b[height<={max_height}]/b"
                     if progressive else fmt)
        cmd += ["-f", video_fmt, "--merge-output-format", "mp4"]
    cmd += ["--", url]

    deadline = time.monotonic() + timeout_s
    pace = (_Pace(workdir, deadline, max_bytes, max_height)
            if prefer != KIND_AUDIO else None)
    first_part = False
    try:
        try:
            code, out, err = _run_ytdlp(cmd, timeout_s, timeout_s, pace)
            if code:
                code, out, err = _resume(
                    cmd, workdir, deadline, timeout_s, code, out, err,
                    patient=not ytaccess.is_youtube_url(url))
        except FetchMediaError:
            if not (pace and pace.lighter):
                raise
            # The same media URLs, so no second extraction.
            for part in glob.glob(os.path.join(workdir, "dl.*")):
                if not part.endswith(".info.json"):
                    os.remove(part)
            cmd = cmd[:cmd.index("--")]
            cmd[cmd.index("-f") + 1] = pace.lighter
            cmd += ["--load-info-json", os.path.join(workdir, "dl.info.json")]
            code, out, err = _run_ytdlp(
                cmd, max(1.0, deadline - time.monotonic()), timeout_s,
                _Pace(workdir, deadline, max_bytes, max_height,
                      may_change=False))
    except FetchMediaError:
        first_part = pace is not None and _keep_first_part(workdir, max_bytes)
        if not first_part:
            raise

    info = {}
    for meta_path in glob.glob(os.path.join(workdir, "*.info.json")):
        try:
            with open(meta_path) as f:
                info = json.load(f)
        except Exception:
            info = {}
        os.remove(meta_path)
        break
    if first_part:
        info["first_part_of_s"] = info.get("duration")
    if pace is not None and pace.lighter:
        info["lighter_for_time"] = True

    files = [p for p in glob.glob(os.path.join(workdir, "dl.*"))
             if not p.endswith(".info.json")]
    if not files:
        # yt-dlp's stderr is the only place the real reason lives (private
        # video, region block, sign-in wall, extractor broken by a site
        # change). Surfacing its last line beats "download failed" — the user
        # can act on "Private video" and cannot act on a generic failure.
        detail = [ln for ln in (err or out or "").strip().splitlines()
                  if ln.strip()]
        # THREE lines, not one. yt-dlp's final line is often just the
        # summary ("Unable to download video data") while the line above
        # carries the cause (the 403, the wall, the rotated-jar warning) —
        # and on a box with no reachable logs, this error IS the log.
        tail = (" | ".join(detail[-3:])[:300] if detail
                else "no media found at that link")
        # A rotated-out cookie jar hides as a bot-wall failure (rejected
        # cookies = anonymous = challenged). Name the real culprit so the
        # operator refreshes the jar instead of re-plumbing the delivery —
        # the Aug 8-9 wall chase was exactly this misread.
        if ytaccess.stale_cookies(err):
            tail = ("the operator cookie jar has been rotated out by "
                    "Google and needs a fresh export — " + tail)
        raise FetchMediaError(_safe_detail(tail))
    # Largest file: when a merge is skipped we can be left with the separate
    # audio and video parts, and the video one is what was asked for.
    path = max(files, key=lambda p: os.path.getsize(p))
    if os.path.getsize(path) > max_bytes:
        raise FetchMediaError(
            f"that media is over the {max_bytes >> 20} MB limit")
    return path, info


def _clear_partials(workdir):
    """Drop partial files so the largest-file pick after a retry can never
    hand back a fragment of the failed attempt."""
    for p in glob.glob(os.path.join(workdir, "dl.*")):
        try:
            os.remove(p)
        except OSError:
            pass


_VIMEO_PAGE = re.compile(
    r"^https?://(?:www\.)?vimeo\.com/"
    r"(?:channels/[^/?#]+/|groups/[^/?#]+/videos/|album/\d+/video/|"
    r"showcase/\d+/video/)?(\d{5,})(?:/([0-9a-f]{6,}))?/?(?:[?#].*)?$", re.I)


def vimeo_player_url(url):
    """player.vimeo.com/video/<id>[?h=<hash>] for a vimeo.com page link, or
    None. An unlisted video's hash comes from the path or its ?h= query."""
    m = _VIMEO_PAGE.match((url or "").strip())
    if not m:
        return None
    vid, h = m.group(1), m.group(2)
    if not h:
        q = re.search(r"[?&]h=([0-9a-f]{6,})", url)
        h = q.group(1) if q else None
    return f"https://player.vimeo.com/video/{vid}" + (f"?h={h}" if h else "")


def _cloudflare_challenged(text):
    """yt-dlp's generic extractor met a Cloudflare bot challenge (its own
    words: "403 caused by Cloudflare anti-bot challenge")."""
    low = (text or "").lower()
    return "cloudflare" in low and ("anti-bot" in low or "challenge" in low)


# The sentences a Drive refusal becomes. They cross the executor boundary as
# plain text (run_fetch_job returns them as data), so agent_tools recognises
# them by these words: see drive_needs_customer.
DRIVE_PRIVATE = ("that Google Drive file is private: Google asks for a "
                 "sign-in before anyone can open it")
DRIVE_MISSING = ("that Google Drive link points to no file: it was deleted, "
                 "or the link is incomplete")
_DRIVE_FILE = re.compile(
    r"^https?://(?:drive|docs)\.google\.com/(?:[^?#]*/)?"
    r"(?:file/d/([\w-]{20,})|(?:open|uc)\?(?:[^#]*&)?id=([\w-]{20,}))")
_DRIVE_REFUSED = re.compile(r"\[GoogleDrive\].*HTTP Error (403|404)", re.S)


def drive_file_id(url):
    """The file id of a Google Drive file link, else None."""
    m = _DRIVE_FILE.match(str(url or "").strip())
    return (m.group(1) or m.group(2)) if m else None


def drive_needs_customer(text):
    """Is this fetch failure a Drive link only its owner can repair?"""
    return DRIVE_PRIVATE in str(text) or DRIVE_MISSING in str(text)


def _drive_refusal(url, error_text):
    """The honest sentence for a Drive link Google refused, else None.

    Ticket 10 (5 Nov 2026): a private Drive link answered "[GoogleDrive] ...
    HTTP Error 403" and went out as TRANSIENT_FAILURE, so the caller was told
    a retryable failure of ours had happened and the customer never learned
    the one thing that fixes it. Measured on the box the same day: a public
    file extracts, a deleted one is a 404, a private one is a 403.

    A 403 alone does not prove "private": Google refusing our IP looks the
    same, and calling that the customer's sharing would hide an outage of
    ours. So it counts only when the public download door really ends on
    Google's sign-in page; anything else stays the raw failure and is filed.
    """
    file_id = drive_file_id(url)
    found = _DRIVE_REFUSED.search(str(error_text or ""))
    if not (file_id and found):
        return None
    if found.group(1) == "404":
        return DRIVE_MISSING
    final = net_fetch.final_url(
        f"https://drive.usercontent.google.com/download?id={file_id}"
        "&export=download")
    return (DRIVE_PRIVATE
            if final and urlparse(final).hostname == "accounts.google.com"
            else None)


def _extract_with_fallback(url, workdir, prefer=None):
    """_extract, walking alternate player clients on YouTube's bot wall.

    Real user impact before this: a pasted youtu.be link failed with 'Sign
    in to confirm you're not a bot' on the very first customer who tried it,
    and again on the founder's own music-video link. Render's egress is a
    datacenter IP, which the default web client is challenged on almost
    every time.

    Two things to be honest about:
      - No client alone is a guarantee. The preferred path is anonymous mweb
        plus the bgutil PO-token provider; alternate clients, an operator
        proxy, and cookies are independent fallbacks. Cookies are LAST because
        a rotated jar was the thing poisoning public production requests.
      - Bot-wall failures are fast — they come back during extraction,
        before any media is downloaded — so walking several clients costs
        seconds. The deadline below exists for the pathological case where
        an attempt starts downloading and then fails, which could otherwise
        stack full FETCH_TIMEOUT_S waits and eat the agent's whole turn.
    """
    # Every non-YouTube extractor keeps the exact proven call it had before.
    # This matters for SoundCloud in particular: it is the working music
    # fallback and a YouTube repair must never perturb it.
    if not ytaccess.is_youtube_url(url):
        try:
            return _extract(url, workdir, prefer=prefer)
        except FetchMediaError as err:
            # vimeo.com page links fail anonymously ("Failed to fetch macos
            # OAuth token: 401" on 2026.7.4, "the web client only works when
            # logged-in" on 2026.10) while the same video's embed player
            # (player.vimeo.com/video/<id>) still extracts: R2 journeys, 30
            # Oct 2026. Only a failure reaches this, so every link that
            # worked before keeps its exact call.
            alt = vimeo_player_url(url)
            if alt:
                _clear_partials(workdir)
                print("[fetch_url] vimeo page failed; trying its player URL",
                      flush=True)
                return _extract(alt, workdir, prefer=prefer)
            refusal = _drive_refusal(url, str(err))
            if refusal:
                raise FetchMediaError(refusal)
            first = err
        # 30 Oct, ticket 10: a customer's link died on Cloudflare's challenge
        # although curl-cffi ships for exactly this. 13 Dec, same ticket: the
        # Guardian (403) and Euronews (406) refuse yt-dlp's own client with no
        # challenge page, and open for a browser's. One retry as a browser,
        # only on such a refusal; every other site keeps its proven call.
        if _refused_client(str(first)) and not drive_file_id(url):
            _clear_partials(workdir)
            try:
                return _extract(url, workdir, prefer=prefer, impersonate=True)
            except FetchMediaError as err:
                first = err
        # A news page often plays its film through a YouTube player yt-dlp's
        # generic extractor does not know (the Guardian's "youtube-atom").
        if _no_player_found(str(first)):
            embedded = page_youtube_video(url)
            if embedded:
                _clear_partials(workdir)
                print("[fetch_url] the page plays a YouTube video; fetching "
                      "that", flush=True)
                return _extract_with_fallback(embedded, workdir,
                                              prefer=prefer)
        raise first

    # Routes: the primary egress (YTDLP_PROXY, or direct), then each
    # config.YTDLP_PROXY_FALLBACK proxy, each with the whole client ladder
    # and its own retry budget. A fallback is tried only after a route ended
    # walled or down, and a route that is itself down says nothing about the
    # video, so its error never replaces what YouTube answered.
    wall = down = None
    for route in (None,) + tuple(config.YTDLP_PROXY_FALLBACK):
        got, walled, broken = _walk_route(url, workdir, prefer, route)
        if got:
            return got
        wall, down = walled or wall, broken or down
        if walled is None and broken is None:
            break                        # the retry budget ran out unasked
    if wall is not None and config.FETCH_WALL_PAUSE_S > 0:
        # 15 Dec 2026, ticket 10: after five downloads in a row YouTube walled
        # the sixth, and the same link opened again later. The wall lifts by
        # itself, so the link gets one more walk before it is given up.
        print("[fetch_url] YouTube walled every route; one more walk after "
              f"{config.FETCH_WALL_PAUSE_S:.0f}s", flush=True)
        time.sleep(config.FETCH_WALL_PAUSE_S)
        got, _walled, _broken = _walk_route(url, workdir, prefer, None)
        if got:
            return got
    if wall is not None:
        _clear_partials(workdir)
        # The wall is PER-UPLOAD, not per-song: Aug 9, the same box that
        # fetched an official upload fine was challenged on two small
        # re-upload channels of the same track. So a walled candidate from
        # find_song is a reason to try the NEXT link, not to give up — the
        # instruction the agent reads has to say so, or one unlucky pick
        # ends the whole request (that is exactly how "add the Interstellar
        # music" died on Aug 8).
        raise FetchMediaError(
            "YouTube blocked THIS upload from our server (\"sign in to "
            "confirm you're not a bot\") — a per-video check on our "
            "datacenter IP, not a problem with the link. If this link came "
            "from find_song, fetch the NEXT candidate now (different "
            "uploads are challenged at different rates; official/popular "
            "ones usually pass). The check usually lifts by itself, so the "
            "same link is worth one more fetch_url later in this edit. Only "
            "after the candidates are exhausted, "
            "tell the user: the link plays fine in a browser, so they can "
            "download the file and attach it with the paperclip in chat "
            "(mp3/wav/m4a for audio, mp4/mov for video).")
    if down is not None:
        raise down
    raise FetchMediaError("YouTube extraction ran out of retry budget")


def _most_height():
    from export_context import rendition_size
    size = rendition_size()
    return size[1] if size else config.FETCH_MAX_HEIGHT


def _small_answer(info, prefer):
    """A picture under SMALL_ANSWER_HEIGHT that we did not choose ourselves
    to be on time."""
    height = info.get("height") or 0
    return (prefer != KIND_AUDIO and 0 < height < SMALL_ANSWER_HEIGHT
            and _most_height() >= SMALL_ANSWER_HEIGHT
            and not info.get("lighter_for_time")
            and not info.get("first_part_of_s"))


def _sharper_answer(url, workdir, prefer, got, attempt, deadline, via):
    """Ask yt-dlp's own client selection once more for a taller picture, and
    keep the small file when there is none.

    17 Dec 2026, ticket 3292: K2csY1cMpfA arrived at 640x360 in silence; a
    minute later the same request brought 1920x1080. A video that really is
    small costs one more look at its page, no second download."""
    path, info = got
    print(f"[fetch_url] client {attempt.get('client') or 'default'} gave "
          f"format {info.get('format_id')} at {info.get('height')}p; asking "
          "for a taller one", flush=True)
    if time.monotonic() >= deadline:
        return got
    kept = os.path.join(workdir, "small" + os.path.splitext(path)[1])
    os.replace(path, kept)
    _clear_partials(workdir)
    try:
        taller = _extract(url, workdir, prefer=prefer, client_override=None,
                          use_cookies=False, format_mode="adaptive",
                          least_height=SMALL_ANSWER_HEIGHT, **via)
    except FetchMediaError as err:
        print(f"[fetch_url] no taller one: {str(err)[:160]}", flush=True)
        _clear_partials(workdir)
        os.replace(kept, path)
        return got
    print(f"[fetch_url] the taller one is {taller[1].get('height')}p",
          flush=True)
    os.remove(kept)
    return taller


def _walk_route(url, workdir, prefer, route):
    """One route's whole client ladder: (result, wall, route failure).

    Exactly one of the three is set, or none when the budget ran out first.
    A failure about the video itself (private, removed, region-locked) is the
    useful answer, so it is raised and ends the fetch."""
    deadline = time.monotonic() + config.FETCH_RETRY_BUDGET_S
    walled, aged = None, False
    via = {} if route is None else {"proxy": route}
    ladder = list(ytaccess.extraction_strategies())
    while ladder:
        attempt = ladder.pop(0)
        if time.monotonic() >= deadline:
            break
        _clear_partials(workdir)
        try:
            got = _extract(url, workdir, prefer=prefer,
                           client_override=attempt.get("client"),
                           use_cookies=attempt.get("cookies", False),
                           format_mode=attempt.get("format", "adaptive"),
                           **via)
            if _small_answer(got[1], prefer):
                got = _sharper_answer(url, workdir, prefer, got, attempt,
                                      deadline, via)
            return got, None, None
        except FetchMediaError as err:
            said = str(err)
            if ytaccess.route_down(said):
                print("[fetch_url] a YouTube route is down "
                      f"({'primary' if route is None else 'fallback'}): "
                      f"{said[:200]}", flush=True)
                return None, None, err
            if not ytaccess.access_blocked(said):
                raise
            if ytaccess.embed_refused(said):
                # yt-dlp's own client selection has such a video at full
                # quality, mweb at 360p: ask it next.
                ladder.sort(key=lambda a: bool(a.get("client")
                                               or a.get("cookies")))
            aged = aged or ytaccess.age_restricted(said)
            walled = err
    if aged:
        # The rest of the ladder still ran: its cookie rungs can open such a
        # video when an account session is configured. Another egress cannot.
        _clear_partials(workdir)
        raise FetchMediaError(YOUTUBE_AGE)
    return None, walled, None


# An age-restricted YouTube video. It crosses the executor boundary as plain
# text like the Drive sentences; agent_tools recognises it by these words.
YOUTUBE_AGE = ("YouTube shows that video only to signed-in adults (it is "
               "age-restricted), so it cannot be downloaded from its link")
_CLIENT_REFUSED = re.compile(r"HTTP Error (403|406|429)\b")


def _refused_client(text):
    """Did the site refuse yt-dlp's client (and not the link)?"""
    return (_cloudflare_challenged(text)
            or bool(_CLIENT_REFUSED.search(text or "")))


def _no_player_found(text):
    """yt-dlp opened the page and recognised no video on it."""
    return "unsupported url" in (text or "").lower()


class _PageYouTube(_html_parser.HTMLParser):
    """The first YouTube player element of a page, by its video id."""

    _ID_ATTRS = ("data-video-id", "data-youtube-id", "data-videoid",
                 "data-youtube-video-id", "videoid")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.video_id = None

    def handle_starttag(self, tag, attrs):
        if self.video_id:
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        if "youtube" not in " ".join([tag, *a.keys(), *a.values()]).lower():
            return
        for name in self._ID_ATTRS:
            if re.fullmatch(r"[\w-]{11}", a.get(name, "")):
                self.video_id = a[name]
                return


def _browser_page(url, timeout_s=20):
    """A web page's HTML as a browser gets it, or "". Bounded, and only
    through the egress guard, like every extractor request."""
    try:
        from curl_cffi import requests as browser
        guard = egress_guard.url()
        raw = b""
        with browser.Session(impersonate="chrome") as session:
            page = session.get(url, proxies={"http": guard, "https": guard},
                               timeout=timeout_s, stream=True)
            try:
                if page.status_code != 200:
                    return ""
                for chunk in page.iter_content():
                    raw += chunk
                    if len(raw) >= PAGE_MAX_BYTES:
                        break
            finally:
                page.close()
        return raw.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001 the page's own failure stands
        print(f"[fetch_url] page read failed: {_safe_detail(str(exc))[:160]}",
              flush=True)
        return ""


def page_youtube_video(url):
    """The YouTube link a web page's own player plays, or None."""
    parser = _PageYouTube()
    try:
        parser.feed(_browser_page(url))
    except Exception:  # noqa: BLE001 malformed markup: keep what parsed
        pass
    return (f"https://www.youtube.com/watch?v={parser.video_id}"
            if parser.video_id else None)


def _download_direct(url, workdir):
    """Straight GET of a URL that points at the file itself."""
    ext = _url_ext(url) or ".bin"
    out = os.path.join(workdir, f"dl{ext}")
    _, final_url = net_fetch.download(
        url, out, max_bytes=_limit("max_bytes", config.FETCH_MAX_BYTES),
        timeout_s=_limit("timeout_s", config.FETCH_TIMEOUT_S))
    return out, final_url


def _title_from(url, info, kind, path=None):
    """A human filename for the media picker.

    Falls back through the extractor's title, then the URL's last path
    segment, then a generic name — every asset surface in the studio renders
    meta.filename, so an empty one shows as "attachment"."""
    title = (info or {}).get("title")
    if not title:
        seg = os.path.basename(unquote(urlparse(url).path or "")).strip()
        title = os.path.splitext(seg)[0] if seg else ""
    title = (title or f"fetched {KIND_LABEL.get(kind, 'media')}").strip()
    # Keep it filename-shaped without being precious about it; this is a
    # display label, not a path we ever open.
    title = "".join(c for c in title if c.isprintable()).strip()[:120]
    # An extractor title often already ends in the extension ("My Song.mp3"),
    # and we are about to append the extension of what we actually saved —
    # which is not always the same one, so "My Song.mp3.mp3" and the worse
    # "My Song.webm.mp4" both show up in the picker without this.
    stem, ext = os.path.splitext(title)
    if ext.lower() in DIRECT_EXT and stem.strip():
        title = stem.strip()
    # The extension of the file we ACTUALLY saved, not the kind's canonical
    # one — a fetched .wav labelled ".mp3" and a .mov labelled ".mp4" are both
    # small lies the studio then shows the user, and the download button hands
    # them a file whose name disagrees with its contents.
    real = os.path.splitext(path or "")[1].lower()
    suffix = real if real in DIRECT_EXT else _EXT_FOR_KIND.get(kind, "")
    return (title or "fetched media") + suffix


def _shrink_image(path, limit, long_side=3840):
    """A JPEG of ``path`` at most ``long_side`` px on its long side and under
    ``limit`` bytes, or None when it cannot be made."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            im.load()
            rgb = im.convert("RGB")
        if max(rgb.size) > long_side:
            rgb.thumbnail((long_side, long_side), Image.Resampling.LANCZOS)
        out = os.path.splitext(path)[0] + "_fit.jpg"
        for quality in (90, 82, 72):
            rgb.save(out, "JPEG", quality=quality, optimize=True)
            if os.path.getsize(out) <= limit:
                return out
    except Exception as exc:  # noqa: BLE001 — the size refusal stands
        print(f"[fetch_url] image shrink failed: {str(exc)[:120]}", flush=True)
    return None


# ── Photos of a web page (ticket 1015, 11 Nov 2026) ─────────────────────────
# A customer asked for the photos of a news article they linked; fetch_url
# only knew media extractors, yt-dlp's generic extractor met a 403, and the
# request ended with nothing. A page's own photos are named in its markup
# (og:image, twitter:image, image_src, the article's <img>), so they are read
# with an HTML parser, never by guessing at text.
PAGE_MAX_BYTES = 3 << 20
PAGE_IMAGE_LIMIT = 8


class _PageImages(_html_parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lead, self.body = [], []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            name = (a.get("property") or a.get("name") or "").lower()
            if name in ("og:image", "og:image:url", "og:image:secure_url",
                        "twitter:image", "twitter:image:src"):
                self.lead.append(a.get("content", ""))
        elif tag == "link" and "image_src" in a.get("rel", "").lower():
            self.lead.append(a.get("href", ""))
        elif tag in ("img", "source"):
            src = (a.get("data-src") or a.get("src") or "").strip()
            if not src:
                srcset = (a.get("srcset") or a.get("data-srcset") or "").strip()
                src = srcset.split(",")[-1].strip().split(" ")[0] if srcset else ""
            try:
                w = int(a.get("width") or 0)
            except ValueError:
                w = 0
            # A sized-small <img> is an icon or a tracking pixel.
            if src and not src.startswith("data:") and (w == 0 or w >= 300):
                self.body.append(src)


def page_images(url, *, html_path=None, timeout_s=20):
    """The photos a web page names, lead image first: absolute http(s) URLs.

    Returns [] for anything that is not an HTML page."""
    tmp = html_path
    if tmp is None:
        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".html")
        os.close(fd)
    try:
        if html_path is None:
            try:
                _, base = net_fetch.download(url, tmp, max_bytes=PAGE_MAX_BYTES,
                                             timeout_s=timeout_s)
            except net_fetch.FetchError:
                return []
        else:
            base = url
        with open(tmp, "rb") as fh:
            raw = fh.read(PAGE_MAX_BYTES)
        text = raw.decode("utf-8", errors="replace")
        parser = _PageImages()
        try:
            parser.feed(text)
        except Exception:  # noqa: BLE001 — malformed markup: keep what parsed
            pass
        out, seen = [], set()
        for src in parser.lead + parser.body:
            full = requests_urljoin(base or url, src.strip())
            if urlparse(full).scheme not in ("http", "https") or full in seen:
                continue
            if os.path.splitext(urlparse(full).path)[1].lower() in (
                    ".svg", ".gif", ".ico"):
                continue
            seen.add(full)
            out.append(full)
            if len(out) >= PAGE_IMAGE_LIMIT:
                break
        return out
    finally:
        if html_path is None:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _fetch_page_image(url, workdir):
    """Download the first usable photo of the web page at ``url``.

    Returns (path, info) like _extract, info carrying the page's other photos
    under ``page_images``; raises FetchMediaError when the page names none."""
    images = page_images(url)
    last = None
    for i, img in enumerate(images[:4]):
        try:
            net_fetch.check_url(img)
            path, _ = _download_direct(img, workdir)
            kind, _ = classify(path)
        except (net_fetch.FetchError, FetchMediaError) as exc:
            last = exc
            continue
        if kind != KIND_IMAGE:
            last = FetchMediaError("the page's image link is not a photo")
            continue
        return path, {"extractor_key": "page_image", "page_url": url,
                      "page_images": [x for x in images if x != img]}
    raise FetchMediaError(
        str(last) if last else "that page names no photo to download")


def _page_photos_failed(exc):
    """Keep the page-photo fallback's own failure visible.

    When the fallback fails too, the customer is told the extractor's error,
    which is about the page itself ('HTTP Error 403'). The fallback's reason
    (a photo nothing could read, a missing ffprobe) went nowhere, so a broken
    fallback read as a plain 403 (20 Nov 2026). It is logged here, and the
    raise sites chain it as the cause."""
    print(f"[fetch_url] page photos failed: {_safe_detail(str(exc))[:160]}",
          flush=True)
    return exc


# The demuxers a renderer's ``-loop 1`` still input opens. A still that ffmpeg reads through another container (a GIF
# through "gif", an AVIF or HEIC through "mov,mp4,...") has no `loop` option: every render that lays it fails with
# "Option loop not found" (exit 8). 17 Dec, marketing recording e45807: a fetched still saved as ".jpg" failed six
# previews of one turn.
_LOOPABLE_STILL_FORMATS = {"png_pipe", "image2", "jpeg_pipe", "webp_pipe", "bmp_pipe", "tiff_pipe"}


def _as_loopable_still(path, probe=None):
    """``path`` itself when its picture opens with an image demuxer, else a PNG of its one frame beside it (the same
    picture), so every still the product stores can be laid with ``-loop 1``. Returns ``path`` unchanged when the
    conversion cannot be made (the file is then what it was)."""
    try:
        fmt = set(((probe or _ffprobe(path)).get("format") or {}).get("format_name", "").split(","))
        if fmt & _LOOPABLE_STILL_FORMATS:
            return path
        out = os.path.splitext(path)[0] + "_still.png"
        media.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-frames:v", "1", "-an", out], timeout=120)
        if os.path.getsize(out) > 0:
            return out
    except Exception as exc:  # noqa: BLE001 - the original file stays
        print(f"[fetch_url] still conversion failed: {str(exc)[:160]}", flush=True)
    return path


def fetch(url, workdir, prefer=None):
    """Download `url` into `workdir` and say what it is.

    Returns a dict: path, kind, filename, source_url, extractor, plus the
    probed fields (duration_s / width / height / fps / has_audio) for whatever
    kind it turned out to be. Raises FetchMediaError with a sentence fit to
    show a user."""
    # Validate before anything reaches the network, so a private-address URL
    # is refused without a request being made — and so `file://` and friends
    # die here rather than inside an extractor.
    try:
        net_fetch.check_url(url)
    except net_fetch.FetchError as e:
        raise FetchMediaError(str(e))

    info, extractor, final_url = {}, None, url
    path = None

    ctype = None
    direct = looks_direct(url)
    if not direct:
        # One cheap ranged request. A media content-type means we can skip the
        # extractor entirely, which is both faster and a much smaller attack
        # surface.
        try:
            ctype, _ = net_fetch.head_kind(url)
        except net_fetch.FetchError as e:
            raise FetchMediaError(str(e))
        except Exception:
            ctype = None
        direct = bool(ctype and ctype.split("/")[0] in ("video", "audio",
                                                        "image"))

    direct_error = None
    # head_kind's answer is advisory: None means "could not tell", and many
    # news sites refuse the ranged probe while serving the page itself.
    page_html = (not direct and
                 ctype in (None, "text/html", "application/xhtml+xml"))
    page_tried = False
    page_error = None
    if page_html and prefer == KIND_IMAGE and not ytaccess.is_youtube_url(url):
        # A photo asked of a web page: the page's own photos, before any
        # video extractor (ticket 1015).
        page_tried = True
        try:
            path, info = _fetch_page_image(url, workdir)
            extractor = "page_image"
        except FetchMediaError as exc:
            page_error = _page_photos_failed(exc)
            path, info = None, {}
    if direct:
        try:
            path, final_url = _download_direct(url, workdir)
        except net_fetch.FetchError as e:
            # A URL can LOOK direct and not be one. Wikipedia and plenty of
            # CMSes serve an HTML page at a path ending ".webm"/".mp4", and a
            # bare GET of a platform's media URL is routinely 403/404 without
            # the player's session — so a failed direct download is a reason
            # to try the extractor, not a reason to stop. The original error
            # is kept: when BOTH routes fail it is the more actionable of the
            # two, because "HTTP 404" tells the user their link is dead while
            # a generic extractor message does not.
            direct_error = e

    if path is None or not os.path.exists(path):
        if not _ytdlp_available() and prefer is None and not direct:
            try:
                path, info = _fetch_page_image(url, workdir)
                extractor = "page_image"
            except FetchMediaError as exc:
                page_error = _page_photos_failed(exc)
                path = None
    if path is None or not os.path.exists(path):
        if not _ytdlp_available():
            raise FetchMediaError(
                str(direct_error) if direct_error else
                "that link is a web page rather than a media file, and this "
                "deployment cannot extract media from pages") from page_error
        try:
            path, info = _extract_with_fallback(url, workdir, prefer=prefer)
        except FetchMediaError as extract_error:
            if direct_error is not None:
                raise FetchMediaError(str(direct_error))
            # A web page with no extractable video or song still has its
            # photos; a clip or a song asked for is not answered by a photo.
            if (prefer in (None, KIND_IMAGE) and not page_tried
                    and not ytaccess.is_youtube_url(url)):
                _clear_partials(workdir)
                try:
                    path, info = _fetch_page_image(url, workdir)
                except FetchMediaError as exc:
                    raise extract_error from _page_photos_failed(exc)
            elif page_error is not None:
                raise extract_error from page_error
            else:
                raise
        extractor = (info or {}).get("extractor_key") or "yt-dlp"

    try:
        kind, probed = classify(path)
    except FetchMediaError:
        # A "direct" URL that served HTML (an error page, a login wall, a
        # consent interstitial) lands here. The extractor can often still
        # resolve it, so this is a routing correction rather than a failure.
        if extractor is None and _ytdlp_available():
            try:
                os.remove(path)
            except OSError:
                pass
            path, info = _extract_with_fallback(url, workdir, prefer=prefer)
            extractor = (info or {}).get("extractor_key") or "yt-dlp"
            kind, probed = classify(path)
        else:
            raise

    def again():
        _clear_partials(workdir)
        if extractor is None:
            return _download_direct(url, workdir)[0], info
        return _extract_with_fallback(url, workdir, prefer=prefer)

    path, kind, probed, info = _whole_file(path, kind, probed, info, again)

    nbytes = os.path.getsize(path)
    limit = KIND_MAX_BYTES.get(kind, config.FETCH_MAX_BYTES)
    if kind == KIND_VIDEO:
        limit = _limit("max_bytes", limit)
    if nbytes > limit and kind == KIND_IMAGE:
        # A photo over the cap is already here: a 4K JPEG of it fits and
        # loses nothing a 1080x1920 frame can show (the owner's PG run, 13 Oct:
        # two Wikimedia originals, 23 MB and 21 MB, were refused outright).
        smaller = _shrink_image(path, limit)
        if smaller:
            path = smaller
            kind, probed = classify(path)
            nbytes = os.path.getsize(path)
    if kind == KIND_IMAGE:
        still = _as_loopable_still(path)
        if still != path:
            path = still
            kind, probed = classify(path)
            nbytes = os.path.getsize(path)
    if nbytes > limit:
        raise FetchMediaError(
            f"that {KIND_LABEL.get(kind, 'file')} is {nbytes >> 20} MB, over "
            f"the {limit >> 20} MB limit for {KIND_LABEL.get(kind, 'media')}")

    duration = probed.get("duration_s")
    max_duration = _limit("max_duration_s", config.FETCH_MAX_DURATION_S)
    if duration and duration > max_duration:
        raise FetchMediaError(
            f"that media is {duration / 60:.0f} minutes long, over the "
            f"{max_duration / 60:.0f}-minute limit")

    out = {"path": path, "kind": kind, "bytes": nbytes,
           "filename": _title_from(url, info, kind, path),
           "source_url": final_url or url, "extractor": extractor,
           "title": (info or {}).get("title"),
           "uploader": (info or {}).get("uploader")}
    if (info or {}).get("page_images") is not None:
        out["page_url"] = info.get("page_url")
        out["page_images"] = list(info.get("page_images") or [])
    whole_s = float((info or {}).get("first_part_of_s") or 0)
    if whole_s > float(duration or 0) + 2:
        out["first_part_of_s"] = whole_s
    out.update(probed)
    return out


def run_fetch_job(worker_db, job):
    """Fetch one URL on an executor egress and upload it there.

    Render's fixed datacenter IP can be rejected by YouTube before yt-dlp is
    given a single format.  This stateless runner gives the dispatcher two
    genuinely different network exits (Cloud Run and Modal) without hauling
    a potentially 500 MB file through the /run response.  It also extracts
    review frames from the exact downloaded rendition before deleting it, so
    a remote fetch preserves the same look-before-placement contract as a
    local one.

    Expected media failures are returned as data rather than raised.  That is
    important: remote.run_fetch_remote can distinguish an access wall (try
    the next provider) from a private/removed/oversize item (stop honestly).
    """
    del worker_db                         # stateless, no executor-side DB rows
    import storage

    payload = job.get("payload") or {}
    project_id = job.get("project_id")
    url = str(payload.get("url") or "").strip()
    prefer = payload.get("prefer")
    if not project_id or not url:
        return {"ok": False, "error": "fetch job needs project_id and url",
                "access_blocked": False}
    if prefer not in (None, KIND_VIDEO, KIND_AUDIO, KIND_IMAGE):
        return {"ok": False, "error": "invalid fetch media kind",
                "access_blocked": False}

    workdir = os.path.join(config.TMP_DIR, f"fetch_{uuid.uuid4().hex[:8]}")
    os.makedirs(workdir, exist_ok=True)
    try:
        try:
            got = fetch(url, workdir, prefer=prefer)
        except FetchMediaError as exc:
            detail = str(exc)
            return {"ok": False, "error": detail,
                    "access_blocked": (is_youtube :=
                                       ytaccess.is_youtube_url(url)) and
                                      ytaccess.access_blocked(detail),
                    "youtube": is_youtube}

        path, kind = got["path"], got["kind"]
        io_telemetry.add_downloaded(os.path.getsize(path))
        key = storage_key(project_id, kind, path)
        storage.upload_file(path, key, content_type(path))

        review_keys, review_labels = [], []
        motion_profile = None
        if kind == KIND_VIDEO:
            try:
                motion_profile = motion_judge.analyze_video(
                    path, duration_s=got.get("duration_s"))
            except Exception:
                pass                   # optional evidence, never media validity
        if payload.get("review", True) and kind in (KIND_VIDEO, KIND_IMAGE):
            if kind == KIND_IMAGE:
                samples = [(0.0, "full image")]
            else:
                try:
                    duration = float(got.get("duration_s") or 0.0)
                except (TypeError, ValueError):
                    duration = 0.0
                fractions = (0.08, 0.34, 0.61, 0.87)
                samples = [(min(max(duration * f, 0.0),
                                max(0.0, duration - 0.04)),
                            f"{duration * f:g}s") for f in fractions]
                if duration <= 0.08:
                    samples = [(0.0, "0s")]
            for i, (at, label) in enumerate(samples):
                frame = os.path.join(workdir, f"review_{i}.jpg")
                try:
                    media.frame_at(path, at, frame, width=768)
                except Exception:
                    continue
                frame_key = (f"scratch/{project_id}/fetch-review/"
                             f"{uuid.uuid4().hex[:12]}_{i}.jpg")
                try:
                    storage.upload_file(frame, frame_key, "image/jpeg")
                except Exception:
                    continue              # review is evidence, not a gate
                review_keys.append(frame_key)
                review_labels.append(label)

        result = {k: v for k, v in got.items() if k != "path"}
        result.update(ok=True, storage_key=key,
                      review_keys=review_keys,
                      review_labels=review_labels,
                      motion_profile=motion_profile)
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run_stock_acquire_job(worker_db, job):
    """Idempotently acquire, probe, review and publish one stock rendition.

    The orchestration container passes only provider metadata. This function
    owns every media byte and returns a deterministic SHA-addressed asset
    result; the caller performs the small project/EDL database commit.
    """
    del worker_db
    import stock
    import storage

    payload = job.get("payload") or {}
    project_id = job.get("project_id")
    item = dict(payload.get("item") or {})
    try:
        want_w = max(1, int(payload.get("want_w") or 1920))
        want_h = max(1, int(payload.get("want_h") or 1080))
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid output dimensions"}
    if not project_id or not item.get("id"):
        return {"ok": False,
                "error": "stock acquisition needs project_id and item"}

    is_video = item.get("kind") == stock.KIND_VIDEO
    kind = KIND_VIDEO if is_video else KIND_IMAGE
    workdir = os.path.join(
        config.TMP_DIR, f"stock_{uuid.uuid4().hex[:12]}")
    os.makedirs(workdir, exist_ok=True)
    path = os.path.join(workdir, "stock.mp4" if is_video else "stock.jpg")
    try:
        try:
            stock.download(item, path, want_w, want_h)
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:300]}
        io_telemetry.add_downloaded(os.path.getsize(path))

        info = None
        if is_video:
            try:
                info = media.probe(path)
            except Exception:
                info = None
            if not (info and info.get("width")):
                return {"ok": False,
                        "error": "downloaded stock file is not readable video"}
        else:
            path = _as_loopable_still(path)   # a GIF or AVIF saved as stock.jpg is stored as the PNG of its picture
        try:
            with open(path, "rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
        except AttributeError:  # Python 3.10 rollback image
            hasher = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    hasher.update(chunk)
            digest = hasher.hexdigest()
        ext = os.path.splitext(path)[1].lower()
        key = f"fetched/{project_id}/stock/{digest[:32]}{ext}"
        if not storage.exists(key):
            storage.upload_file(path, key, content_type(path))

        duration = (info or {}).get("duration") or item.get("duration_s")
        motion_profile = None
        # Part of the review: 4 to 17 s of CPU a clip on the box, against
        # 0.3 s for the download. A caller that asked for no review (the
        # Director, against a deadline) reads none of it.
        if is_video and payload.get("review", True):
            try:
                motion_profile = motion_judge.analyze_video(
                    path, duration_s=duration)
            except Exception:
                pass

        review_keys, review_labels = [], []
        if payload.get("review", True):
            if is_video:
                try:
                    dur = float(duration or 0.0)
                except (TypeError, ValueError):
                    dur = 0.0
                fractions = (0.08, 0.34, 0.61, 0.87)
                samples = [(min(max(dur * fraction, 0.0),
                                max(0.0, dur - 0.04)),
                            f"{dur * fraction:g}s")
                           for fraction in fractions]
                if dur <= 0.08:
                    samples = [(0.0, "0s")]
            else:
                samples = [(0.0, "full image")]
            for index, (at, label) in enumerate(samples):
                frame = os.path.join(workdir, f"review_{index}.jpg")
                try:
                    media.frame_at(path, at, frame, width=768)
                except Exception:
                    continue
                frame_key = (f"scratch/{project_id}/stock-review/"
                             f"{digest[:16]}_{index}.jpg")
                try:
                    if not storage.exists(frame_key):
                        storage.upload_file(frame, frame_key, "image/jpeg")
                except Exception:
                    continue
                review_keys.append(frame_key)
                review_labels.append(label)

        return {
            "ok": True,
            "storage_key": key,
            "sha256": digest,
            "bytes": os.path.getsize(path),
            "kind": kind,
            "duration_s": duration,
            "width": (info or {}).get("width") or item.get("picked_width")
                     or item.get("width"),
            "height": (info or {}).get("height") or item.get("picked_height")
                      or item.get("height"),
            "fps": (info or {}).get("fps"),
            "source_url": item.get("source_url"),
            "review_keys": review_keys,
            "review_labels": review_labels,
            "motion_profile": motion_profile,
        }
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def storage_key(project_id, kind, path):
    """Object key for fetched media.

    Its own `fetched/` prefix rather than reusing `clips/` or `music/`: those
    prefixes are what backend/storage.py's key-ownership check keys on for
    UPLOADS, and letting worker-written objects share them would blur the line
    between "the user sent us this" and "we went and got this". The prefix is
    registered in storage.DELETE_PREFIXES so project deletion reclaims it."""
    ext = os.path.splitext(path)[1].lower() or _EXT_FOR_KIND.get(kind, ".bin")
    return f"fetched/{project_id}/{uuid.uuid4().hex[:12]}{ext}"


CONTENT_TYPES = {
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".m4v": "video/x-m4v",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
}


def content_type(path):
    return CONTENT_TYPES.get(os.path.splitext(path)[1].lower(),
                             "application/octet-stream")

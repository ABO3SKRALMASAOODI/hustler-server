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
explicit about why: yt-dlp does its own networking, so our address checks
cover only the URL the user handed us, not the CDN URLs an extractor derives
from the page it fetched. A malicious page could in principle steer it at an
internal address. What we do about it: validate the user's URL up front,
refuse non-HTTP schemes (which also kills `file://` reads), pass
--ignore-config so no on-disk yt-dlp config can inject --exec or a proxy, and
bound the whole thing with a subprocess timeout and a byte cap. That is
mitigation, not elimination. The real fix is egress policy on the worker, which
does not exist today.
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
import io_telemetry
import media
import motion_judge
import net_fetch
import ytaccess


class FetchMediaError(Exception):
    pass


class IncompleteTransfer(FetchMediaError):
    """The file arrived cut off: its header promises media its bytes do not
    hold. Ticket 3020 (p6798, 14 Dec 2026): Euronews' CDN closed a plain
    client's transfer after 2 MiB of a 16 MiB clip; yt-dlp exited 1, its
    ``--no-part`` file stayed behind, and the header alone (59 s, 720x404)
    passed for a download with 0 playable frames. A cut-off file is a reason
    to fetch again another way, never a result."""


# Seconds decoded at each end of a fetched file to prove it plays through.
_DECODE_PROBE_S = 1.0
_DECODE_TAIL_S = 3.0


def _decoded_frames(path, tail):
    """Frames (audio and video) ffmpeg decodes from the head of ``path`` or
    from its last seconds; None when ffmpeg could not be run at all."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if tail:
        cmd += ["-sseof", f"-{_DECODE_TAIL_S:g}"]
    cmd += ["-i", path, "-map", "0:v:0?", "-map", "0:a:0?",
            "-t", f"{_DECODE_PROBE_S:g}", "-f", "framecrc", "-"]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True,
                              errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError,
            AttributeError):
        return None
    out = proc.stdout if isinstance(proc.stdout, str) else ""
    return sum(1 for ln in out.splitlines() if ln and not ln.startswith("#"))


def decode_gap(path):
    """A sentence when ``path`` declares audio or video it cannot play
    through (its head or its last seconds decode no frame), else None.

    Measured by decoding, never by the header: a cut-off MP4 whose index sits
    at the front reports its full duration and size to ffprobe. None also
    means "could not tell" (no ffprobe, not a media container at all); the
    caller's classify() handles a file that is not media."""
    try:
        data = _ffprobe(path)
    except Exception:  # noqa: BLE001 — not media, or no ffprobe: not ours
        return None
    streams = [s for s in (data.get("streams") or [])
               if s.get("codec_type") in ("audio", "video")
               and not (s.get("disposition") or {}).get("attached_pic")]
    if not streams:
        return None
    head = _decoded_frames(path, tail=False)
    tail = _decoded_frames(path, tail=True)
    if head is None or tail is None:
        return None
    if head and tail:
        return None
    try:
        nbytes = os.path.getsize(path)
    except OSError:
        nbytes = 0
    where = "anything" if not head else "its end"
    return (f"the file arrived cut off ({nbytes / (1 << 20):.1f} MB, and "
            f"{where} does not decode)")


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


def _extract(url, workdir, prefer=None, client_override=None,
             use_cookies=True, format_mode="adaptive", proxy=None,
             impersonate=False, save_page=False):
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

    impersonate: browser impersonation (curl-cffi, pinned in
    requirements.txt) for EVERY request of the run, the page and the media
    download alike (``--impersonate chrome``). Off on the first attempt, as
    in yt-dlp itself: some sites break under it (yt-dlp issue 11335). The
    retry after any failure of a non-YouTube link turns it on
    (_extract_with_fallback): news CDNs answer a plain client 403/406 or cut
    its transfer short (Guardian, Euronews; ticket 3020).

    save_page: keep the pages yt-dlp downloaded (``--write-pages``, into
    ``workdir``) so a page with no extractable media can still be read for
    the player it embeds (_page_embedded_media)."""
    max_bytes = _limit("max_bytes", config.FETCH_MAX_BYTES)
    timeout_s = _limit("timeout_s", config.FETCH_TIMEOUT_S)
    # Choose the project delivery height for video inserts and the configured
    # default when there is no source geometry yet.
    from export_context import rendition_size
    size = rendition_size() if prefer != KIND_AUDIO else None
    max_height = size[1] if size else config.FETCH_MAX_HEIGHT
    fmt = (f"bv*[height<={max_height}]+ba/"
           f"b[height<={max_height}]/bv*+ba/b")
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
        cmd += ["--impersonate", "chrome"]
    if save_page:
        cmd += ["--write-pages"]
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
    if route and ytaccess.is_youtube_url(url):
        cmd += ["--proxy", route]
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

    try:
        # start_new_session puts yt-dlp in its OWN process group, so the
        # timeout below can kill the ffmpeg it spawns for the merge/transcode
        # too. Killing only yt-dlp orphans that ffmpeg, which then keeps
        # burning the single vCPU and holding disk long after the turn ended —
        # invisible, because nothing is waiting on it any more.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                errors="replace", start_new_session=True,
                                **({"cwd": workdir} if save_page else {}))
    except FileNotFoundError:
        raise FetchMediaError("the link extractor is not installed")
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            proc.kill()
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        raise FetchMediaError(
            f"that link took longer than {timeout_s:.0f}s to "
            "download")

    info = {}
    for meta_path in glob.glob(os.path.join(workdir, "*.info.json")):
        try:
            with open(meta_path) as f:
                info = json.load(f)
        except Exception:
            info = {}
        os.remove(meta_path)
        break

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
    # yt-dlp failed AFTER writing: with --no-part its file is whatever
    # arrived before the transfer broke (ticket 3020: 2 MiB of 16, kept and
    # reported as downloaded). The file is believed only if it decodes
    # through to its end; otherwise this attempt failed and the caller
    # fetches again another way.
    if getattr(proc, "returncode", 0):
        gap = decode_gap(path)
        if gap:
            _clear_partials(workdir)
            detail = [ln for ln in (err or "").strip().splitlines()
                      if ln.strip()]
            why = f" ({_safe_detail(detail[-1])[:160]})" if detail else ""
            raise IncompleteTransfer(gap + why)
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


def _extract_with_fallback(url, workdir, prefer=None, _depth=0):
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
            first_err = err
        # Every failure of a non-YouTube link earns ONE retry as a browser
        # (page and media download both impersonated). 30 Oct, ticket 10: a
        # Cloudflare challenge. 14 Dec, ticket 3020 (paying customer, p6798):
        # the Guardian answered a plain 403, Euronews a 406, and Euronews'
        # CDN cut a plain client's MP4 after 2 MiB; a Chrome-fingerprinted
        # client gets every one of them whole. The first call is unchanged,
        # so every site that worked keeps its proven call.
        _clear_partials(workdir)
        try:
            return _extract(url, workdir, prefer=prefer, impersonate=True,
                            save_page=_depth == 0)
        except FetchMediaError as retry_err:
            # The page opened as a browser but held no media yt-dlp knows:
            # the video sits in a player the page names in its own markup
            # (the Guardian's YouTube atom). Fetch that player's video.
            embedded = (_page_embedded_media(workdir, url)
                        if _depth == 0 else [])
            _clear_pages(workdir)
            for alt in embedded[:3]:
                try:
                    net_fetch.check_url(alt)
                except net_fetch.FetchError:
                    continue
                _clear_partials(workdir)
                print("[fetch_url] page embeds its video; fetching the "
                      "embedded player", flush=True)
                try:
                    return _extract_with_fallback(alt, workdir, prefer=prefer,
                                                  _depth=_depth + 1)
                except FetchMediaError as alt_err:
                    retry_err = alt_err
            # The more telling of the two errors: a cut-off file or a page
            # with no media beats the plain refusal that preceded it.
            raise retry_err from first_err

    # Routes: the primary egress (YTDLP_PROXY, or direct), then each
    # config.YTDLP_PROXY_FALLBACK proxy, each with the whole client ladder
    # and its own retry budget. A fallback is tried only after a route
    # ended walled; with no fallback configured this is the single
    # original loop, call for call.
    last_wall = None
    last_cut = None
    for route in (None,) + tuple(config.YTDLP_PROXY_FALLBACK):
        deadline = time.monotonic() + config.FETCH_RETRY_BUDGET_S
        walled = None
        via = {} if route is None else {"proxy": route}
        for attempt in ytaccess.extraction_strategies():
            if time.monotonic() >= deadline:
                break
            _clear_partials(workdir)
            try:
                return _extract(url, workdir, prefer=prefer,
                                client_override=attempt.get("client"),
                                use_cookies=attempt.get("cookies", False),
                                format_mode=attempt.get("format", "adaptive"),
                                **via)
            except IncompleteTransfer as cut:
                # The transfer broke mid-file: the next client or route is
                # a fresh download, so keep walking (ticket 3020).
                last_cut = cut
                continue
            except FetchMediaError as retry_err:
                # A DIFFERENT failure means this client got past the wall and
                # hit something real (private, region-locked, removed). That
                # is the useful error — stop cycling and report it.
                if not ytaccess.access_blocked(str(retry_err)):
                    raise
                walled = retry_err
        if walled is None and last_cut is None:
            break
        if walled is not None:
            last_wall = walled
    if last_wall is not None:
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
            "ones usually pass). Only after the candidates are exhausted, "
            "tell the user: the link plays fine in a browser, so they can "
            "download the file and attach it with the paperclip in chat "
            "(mp3/wav/m4a for audio, mp4/mov for video).")
    if last_cut is not None:
        raise last_cut
    raise FetchMediaError("YouTube extraction ran out of retry budget")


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


class _PageVideos(_html_parser.HTMLParser):
    """The video players a page names in its own markup: schema.org
    VideoObject (JSON-LD contentUrl / embedUrl), og:video, and YouTube
    players a page renders client-side from a component's props (the
    Guardian's ``YoutubeBlockComponent``, ``assetId`` = the YouTube id).
    yt-dlp's generic extractor finds players written into the HTML; these
    are the ones it misses (ticket 3020)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.main, self.other = [], []
        self._ld = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script" and "ld+json" in a.get("type", "").lower():
            self._ld = []
        elif tag == "meta":
            name = (a.get("property") or a.get("name") or "").lower()
            if name in ("og:video", "og:video:url", "og:video:secure_url"):
                self.other.append(a.get("content", ""))
        props = a.get("props")
        if props and "youtube" in (a.get("name") or "").lower():
            try:
                data = json.loads(props)
            except ValueError:
                return
            vid = str(data.get("assetId") or "").strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                (self.main if data.get("isMainMedia") else self.other).append(
                    f"https://www.youtube.com/watch?v={vid}")

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            text, self._ld = "".join(self._ld), None
            try:
                self._walk(json.loads(text))
            except ValueError:
                pass

    def _walk(self, node):
        if isinstance(node, list):
            for x in node:
                self._walk(x)
        elif isinstance(node, dict):
            kind = node.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if "VideoObject" in kinds:
                for key in ("contentUrl", "embedUrl"):
                    if isinstance(node.get(key), str):
                        self.main.append(node[key])
            for value in node.values():
                if isinstance(value, (list, dict)):
                    self._walk(value)


def _page_embedded_media(workdir, page_url):
    """Absolute player/media URLs named by the pages yt-dlp saved in
    ``workdir`` (``--write-pages``), the page's main video first, never the
    page itself."""
    found = []
    for dump in sorted(glob.glob(os.path.join(workdir, "*.dump"))):
        try:
            with open(dump, "rb") as fh:
                text = fh.read(PAGE_MAX_BYTES * 2).decode("utf-8", "replace")
        except OSError:
            continue
        parser = _PageVideos()
        try:
            parser.feed(text)
        except Exception:  # noqa: BLE001 — malformed markup: keep what parsed
            pass
        found += parser.main + parser.other
    own = page_url.rstrip("/").split("#")[0]
    out = []
    for src in found:
        full = requests_urljoin(page_url, (src or "").strip())
        if (urlparse(full).scheme in ("http", "https")
                and full.rstrip("/").split("#")[0] != own
                and full not in out):
            out.append(full)
    return out


def _clear_pages(workdir):
    for p in glob.glob(os.path.join(workdir, "*.dump")):
        try:
            os.remove(p)
        except OSError:
            pass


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

    # Proven by decoding, never by the header (ticket 3020: a 2 MiB piece of
    # a 16 MiB MP4 reported "59s, 720x404" and was stored as downloaded with
    # 0 playable frames). A file that does not play through is fetched again
    # as a browser, which is how the cutting CDNs serve it whole.
    if kind in (KIND_VIDEO, KIND_AUDIO):
        gap = decode_gap(path)
        if gap:
            print(f"[fetch_url] {gap}; fetching again as a browser",
                  flush=True)
            _clear_partials(workdir)
            if ytaccess.is_youtube_url(url):
                path, info = _extract_with_fallback(url, workdir,
                                                    prefer=prefer)
            else:
                path, info = _extract(url, workdir, prefer=prefer,
                                      impersonate=True)
            extractor = (info or {}).get("extractor_key") or "yt-dlp"
            kind, probed = classify(path)
            gap = decode_gap(path) if kind in (KIND_VIDEO,
                                               KIND_AUDIO) else None
            if gap:
                _clear_partials(workdir)
                raise IncompleteTransfer(
                    f"{gap}, twice: the site stops sending the file part "
                    "way through")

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
        if is_video:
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

"""ffmpeg / ffprobe primitives. The agent never touches pixels — everything
pixel-shaped funnels through here."""

import collections
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from concurrent import futures

import config
import http_inputs
from http_inputs import HTTP_INPUT_ARGS


class MediaError(RuntimeError):
    """A failed media command. ``stderr_tail`` (when set) is the last
    ~STDERR_TAIL_CHARS of the command's real log lines, newest last."""
    stderr_tail = ""


class UnfinishedFile(MediaError):
    """The source is an MP4/MOV that cannot open: its own boxes prove there is
    no complete moov. A measurement of the bytes, and the same bytes end the
    same way, so it is never retried (failure_policy) and the customer hears
    what to do (main.INDEX_TRUNCATED_NOTE)."""


class MediaOOMError(MediaError):
    """The kernel's out-of-memory killer ended the media process.

    Only raised when BOTH signals agree: the process died of SIGKILL that we
    did not send, AND a kernel OOM-kill counter (cgroup ``memory.events`` or
    the VM's ``/proc/vmstat``) moved while it ran. Replaying the identical
    graph on the identical executor shape fails the same way, so the retry
    policy treats this as non-retryable on the same shape (``executor_memory``).
    """


# How much of a failed command's stderr survives into the error and the job's
# failure record. ffmpeg prints the actual cause in its last few lines, but a
# multi-filter graph can print several hundred characters per line.
STDERR_TAIL_CHARS = 1500

# Initialisation chatter that is never the cause of a failure but used to fill
# the whole error excerpt: every libass instance (one per subtitles burn)
# lists each file it loads from fontsdir and its shaper/provider banner.
# Production failures shipped 500-character excerpts made only of these lines
# ("Error opening memory font 'LICENSE-Anton.txt'"), hiding the real stderr.
_LOG_NOISE = (
    "Loading font file", "Error opening memory font", "libass API version",
    "libass source", "Shaper: ", "Using font provider", "Read failed, 21",
    "fontselect: ", "File size: ",
)


def _is_log_noise(line):
    return any(marker in line for marker in _LOG_NOISE)


def stderr_tail(lines, limit=STDERR_TAIL_CHARS):
    """The newest real log lines, joined with ' | ', at most ``limit`` chars.

    Noise lines are dropped first; the result keeps whole lines from the end
    and only cuts the OLDEST kept line when a single line exceeds the budget.
    """
    kept = [re.sub(r"https?://[^\s|'\"]+", "[media URL]", ln.strip())
            for ln in lines if ln and ln.strip()
            and not _is_log_noise(ln)]
    out, used = [], 0
    for ln in reversed(kept):
        add = len(ln) + (3 if out else 0)
        if used + add > limit:
            if not out:
                out.append("…" + ln[-(limit - 1):])
            break
        out.append(ln)
        used += add
    return " | ".join(reversed(out))


def _oom_kill_count():
    """Kernel OOM kills visible to this process, or None when unreadable.

    cgroup v2 ``memory.events`` counts kills of this container's processes by
    any OOM killer; the VM's ``/proc/vmstat`` counts them for the whole
    micro-VM (Cloudflare hides the cgroup files). One source only — the first
    readable — because a host exposing both counts one kill in each, and the
    message then claimed two. Either moving during a SIGKILLed encode is the
    evidence.
    """
    for path, key in (("/sys/fs/cgroup/memory.events", "oom_kill"),
                      ("/proc/vmstat", "oom_kill")):
        try:
            with open(path) as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) == 2 and parts[0] == key:
                        return int(parts[1])
        except (OSError, ValueError):
            continue
    return None


def _command_failure(cmd, returncode, lines, oom_before, prefix=None):
    """The MediaError for a non-zero exit, with the stderr tail attached.

    exit -9 is SIGKILL from outside the process. When an OOM counter moved
    while it ran, say so plainly: the old message ("ffmpeg failed (exit -9):"
    followed by libass font chatter) gave neither the operator nor the retry
    policy any reason to think the graph was simply too large for the box.
    """
    tail = stderr_tail(lines)
    name = os.path.basename(str(cmd[0])) if cmd else "command"
    if returncode in (-9, 137):
        after = _oom_kill_count()
        if oom_before is not None and after is not None and after > oom_before:
            err = MediaOOMError(
                f"{name} was killed by the out-of-memory killer (exit "
                f"{returncode}; {after - oom_before} kernel OOM kill(s) during "
                "the encode): this render's filter graph needs more memory "
                "than the executor has. Re-running the same graph on the same "
                "executor will fail the same way — reduce simultaneous "
                "full-frame layers or render on a larger executor."
                + (f" Log tail: {tail}" if tail else ""))
            err.stderr_tail = tail
            return err
    head = prefix or f"{name} failed (exit {returncode})"
    err = MediaError(f"{head}: {tail}" if tail else head)
    err.stderr_tail = tail
    err.audio_param_change = _audio_param_change(lines)
    return err


def _audio_param_change(lines):
    """True when ffmpeg failed because a decoded AUDIO frame changed its
    parameters mid-stream into something the filter graph cannot be rebuilt
    for.

    A TikTok download (p6698, 8 Dec, P0 #2792-#2794) ends with four AAC frames
    whose channel layout reads "2 channels (LFE+LFE2)". ffmpeg rebuilds the
    audio graph on the change, the resampler has no matrix for that layout,
    and the whole encode exits 234 (EINVAL) after writing every frame. Every
    audio decode of that original failed the same way: proxy, ASR, renders.
    Read from ffmpeg's own audio-filter log lines ("[af#...]"), which are
    printed before the encoder summary that fills the error tail.
    """
    for ln in lines or ():
        ln = str(ln)
        if ("Input channel layout" in ln and "is not supported" in ln):
            return True
        if ln.lstrip().startswith("[af#") and (
                "Error reinitializing filters" in ln
                or "Error while filtering" in ln):
            return True
    return False


# Input options that keep the audio graph as it was configured when a decoded
# frame arrives with different parameters, and drop that frame. Applied only
# on the retry after _audio_param_change: a legitimate mid-stream change
# (sample rate, a stereo to 5.1 switch) is still rebuilt on the first run.
AUDIO_PARAM_CHANGE_INPUT_ARGS = ["-reinit_filter:a", "0", "-drop_changed:a", "1"]


def _drop_changed_audio(cmd):
    out = []
    for i, tok in enumerate(cmd):
        if tok == "-i" and i > 0:
            out += AUDIO_PARAM_CHANGE_INPUT_ARGS
        out.append(tok)
    return out


# FFmpeg has emitted AV_NOPTS through `-progress` as INT64_MAX, INT64_MIN and
# nearby decimal values after internal rescaling.  All are absurd as media
# clocks (more than 146,000 years), so reserve the entire impossible range
# instead of matching one serialization exactly.
_FFMPEG_NOPTS_ABS_MIN_US = 1 << 62


# A media child the kernel should kill BEFORE the executor itself when the
# VM runs out of memory (Linux oom_score_adj, -1000..1000; raising one's own
# child needs no privilege). Without it the OOM killer may pick the Python
# executor -- the largest process while a model is loaded -- and the whole
# container exits: the job then ends as "Cloudflare lost the executor"
# (Oct 14 index 68973, a 3840x3360 60 fps GoPro source, twice) instead of an
# executor-memory failure the dispatcher can report and route.
MEDIA_CHILD_OOM_SCORE_ADJ = 800


def _prefer_child_for_oom(proc):
    try:
        with open(f"/proc/{proc.pid}/oom_score_adj", "w") as handle:
            handle.write(str(MEDIA_CHILD_OOM_SCORE_ADJ))
    except (OSError, ValueError):
        pass


def _progress_deadline(deadline, hard_limit, elapsed, out_s, expected_s, idle_s):
    """Extend an estimate only when measured progress can finish in its lease.

    This does not parse FFmpeg's speed string. The actual output clock and
    elapsed time determine whether the encode is productive and has room.
    Stalls, overruns and cancellation retain their independent watchdogs.
    """
    if (not hard_limit or elapsed >= hard_limit or idle_s > 30
            or elapsed <= 0 or out_s <= 0 or not expected_s):
        return deadline
    remaining = max(0.0, expected_s - out_s)
    eta = remaining / (out_s / elapsed)
    if elapsed + eta >= hard_limit:
        return deadline
    return max(deadline, min(hard_limit, elapsed + max(30.0, eta * 1.5 + 15.0)))


def run(cmd, timeout=None, progress_cb=None, expected_out_s=None,
        cancelled_cb=None, clock_stall_s=None, hard_timeout=None):
    """Run ffmpeg/ffprobe (see _run_once), and carry on past an audio frame
    whose parameters changed into a layout ffmpeg cannot convert: the same
    command runs once more with those frames dropped (_audio_param_change)."""
    kw = dict(timeout=timeout, progress_cb=progress_cb,
              expected_out_s=expected_out_s, cancelled_cb=cancelled_cb,
              clock_stall_s=clock_stall_s, hard_timeout=hard_timeout)
    try:
        return _run_once(cmd, **kw)
    except MediaError as e:
        if not getattr(e, "audio_param_change", False) or not cmd \
                or os.path.basename(str(cmd[0])) != "ffmpeg" \
                or "-drop_changed:a" in cmd:
            raise
        print("[media] an audio frame changed its channel layout mid-stream "
              "into one ffmpeg cannot convert; running again with those "
              "frames dropped", flush=True)
        return _run_once(_drop_changed_audio(cmd), **kw)


def _run_once(cmd, timeout=None, progress_cb=None, expected_out_s=None,
              cancelled_cb=None, clock_stall_s=None, hard_timeout=None):
    """Run ffmpeg/ffprobe. With progress_cb, parses -progress pipe:1 output
    and reports percent of expected_out_s.

    `cancelled_cb` is the FOURTH watchdog reason (round 73): a callable that
    returns True once the job this encode belongs to is no longer ours. It
    hangs off the watchdog rather than off progress_cb because the watchdog
    thread is the only thing here that can actually stop ffmpeg — raising out
    of progress_cb unwinds the read loop and leaves the subprocess running,
    which is the failure it exists to prevent, not a way to fix it. The callback
    must not block: renderer feeds it a flag that the progress write already
    set, so it never touches the database.

    Both branches decode with errors="replace". ffmpeg's log is NOT UTF-8: it
    echoes container metadata verbatim (a Shift-JIS title, a CP-1251 artist)
    and, on damaged input, prints raw bytes inside its decode warnings. With
    strict decoding — the default for text=True — that raised UnicodeDecodeError
    *out of subprocess.run itself*, which is not a MediaError, so every caller's
    `except MediaError` missed it and the whole agent turn died. It cost a real
    user their edit on 2026-07-25 ("'utf-8' codec can't decode byte 0xf9").
    A log line is diagnostics; it must never be able to fail a job.

    `clock_stall_s` overrides FFMPEG_PROGRESS_STALL_S (the output-clock
    watchdog) for this encode; 0 disables it. The renderer disables it for
    finals: a final from a long original legitimately holds its output clock
    while it decodes through a gap between distant keeps (no seek when the
    earliest keep is in the first seconds, or more distant clusters than
    bounded reads), which on a 4K source can take longer than the preview
    lanes' ten minutes. A final keeps the wall-clock, silence, overrun and
    cancellation watchdogs.

    An HTTP(S) input gets resumable-read options (http_inputs.resilient):
    without them a dropped connection ends the read early with exit 0.
    """
    cmd = http_inputs.resilient(cmd)
    if not timeout and expected_out_s:
        # A whole-source encode (the index proxy) scales with the source:
        # the flat 3000 s cap killed a 2.1 h upload's proxy at 63-87% three
        # times (jobs 114997, 115548, 115549, 28 Oct 2026) while it ran at a
        # healthy 1.6-2.2x. The stall, progress-stall and overrun watchdogs
        # still stop a broken encode early; the lane lease still bounds it.
        timeout = max(config.FFMPEG_TIMEOUT_S,
                      min(config.FINAL_FFMPEG_TIMEOUT_MAX_S,
                          int(float(expected_out_s) * 1.5 + 600)))
    timeout = timeout or config.FFMPEG_TIMEOUT_S
    oom_before = _oom_kill_count()
    if progress_cb and expected_out_s:
        # ffmpeg logs to stderr for the whole encode. Left as its own
        # un-drained PIPE it fills the OS buffer, ffmpeg blocks on write,
        # stops emitting progress, and the reader deadlocks — a font-less
        # Devanagari caption run spamming "glyph not found" per frame did
        # exactly this in prod (progress froze ~14% in, slot wedged for
        # hours). Merge stderr INTO stdout so one continuously-drained
        # stream carries both; the buffer can never fill.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                errors="replace")
        _prefer_child_for_oom(proc)
        # A genuine hang emits nothing on either stream, so a watchdog still
        # enforces a hard wall-clock cap and a shorter no-progress stall cap;
        # killing the process closes the pipe and unblocks the read loop.
        stall_s = config.FFMPEG_STALL_TIMEOUT_S
        last = [time.monotonic()]
        # Output-clock progress, separately from "any line at all": ffmpeg
        # keeps printing progress blocks while its output clock stands still
        # (Oct 15 preview 69514 sat at 0.0/3.0 s for the full 3000 s
        # wall clock on a 2-vCPU lane). No advance of out_time for this long
        # is a hang, not a slow encode.
        advance_stall_s = (config.FFMPEG_PROGRESS_STALL_S
                           if clock_stall_s is None else clock_stall_s)
        advanced = [time.monotonic()]
        kill_reason = []
        progress_state = {"out_s": 0.0, "speed": None}
        # How much output time is still explainable. Past this the graph is
        # producing video that the timeline says does not exist, which only
        # happens when something in it cannot end (a -loop input with no -t,
        # an overlay with shortest=0). That is a certainty, not a guess, so it
        # is safe to kill on — and it is the ONLY one of the three watchdogs
        # that could have caught the watermark runaway, because a runaway
        # keeps emitting progress (never stalls) for far longer than anyone
        # will wait (the wall-clock cap is an hour out).
        overrun_at = (expected_out_s * config.FFMPEG_OVERRUN_FACTOR
                      + config.FFMPEG_OVERRUN_FLOOR_S)
        finished = threading.Event()

        def _watchdog():
            start = time.monotonic()
            deadline = min(timeout, hard_timeout) if hard_timeout else timeout
            while not finished.is_set() and proc.poll() is None:
                now = time.monotonic()
                if now - start > deadline:
                    deadline = _progress_deadline(
                        deadline, hard_timeout, now - start,
                        progress_state["out_s"], expected_out_s, now - advanced[0])
                    if now - start > deadline:
                        kill_reason.append(f"wall-clock {deadline:g}s exceeded")
                        proc.kill()
                        return
                if now - last[0] > stall_s:
                    kill_reason.append(f"no progress for {stall_s}s")
                    proc.kill()
                    return
                if advance_stall_s and now - advanced[0] > advance_stall_s:
                    kill_reason.append(
                        f"no progress: output clock stalled for "
                        f"{advance_stall_s}s")
                    proc.kill()
                    return
                # Abandoned: the dispatcher gave up on this job and requeued
                # it, so every frame from here is being computed for nobody —
                # next to the retry that replaced us, on a second 8-vCPU
                # instance. Never let a diagnostic callback fail an encode.
                try:
                    if cancelled_cb and cancelled_cb():
                        kill_reason.append(
                            "job was cancelled or handed to another worker")
                        proc.kill()
                        return
                except Exception:
                    pass
                # Preserve the watchdog cadence, but wake immediately when
                # the media process finishes. Sleeping unconditionally made
                # every short render wait for the next two-second tick.
                finished.wait(2)

        wd = threading.Thread(target=_watchdog, daemon=True)
        wd.start()
        # Keep only real log lines for error reporting — the merged stream is
        # dominated by -progress key=value pairs and ffmpeg's status ticker.
        # libass font-loading chatter is dropped here too (see _LOG_NOISE),
        # so the bounded deque holds the lines that can explain a failure.
        tail = collections.deque(maxlen=200)
        _noise = ("out_time", "frame=", "fps=", "bitrate=", "total_size=",
                  "speed=", "progress=", "dup_frames=", "drop_frames=",
                  "stream_", "size=")
        try:
            for line in proc.stdout:
                last[0] = time.monotonic()
                line = line.strip()
                if line.startswith("out_time_ms="):
                    try:
                        out_time_us = int(line.split("=", 1)[1])
                        # FFmpeg sometimes writes AV_NOPTS_VALUE to its
                        # progress stream while a muxer has no timestamp to
                        # report.  This is metadata saying "unknown", not
                        # 9.22 trillion seconds of encoded output.  Treating
                        # it as a real clock value falsely trips the runaway
                        # watchdog at the end of an otherwise healthy final.
                        if abs(out_time_us) >= _FFMPEG_NOPTS_ABS_MIN_US:
                            continue
                        secs = out_time_us / 1_000_000.0
                        if secs > progress_state["out_s"] + 1e-6:
                            advanced[0] = time.monotonic()
                        progress_state["out_s"] = secs
                        # Check BEFORE clamping. The min(0.999, ...) below is
                        # what hid the watermark runaway for a full hour: it
                        # turned "this encode is 40x past the end of the video"
                        # into a serene 99.9% and threw the evidence away.
                        if secs > overrun_at:
                            kill_reason.append(
                                f"runaway encode: produced {secs:.0f}s of "
                                f"output for a {expected_out_s:.0f}s timeline "
                                f"— the filtergraph cannot terminate")
                            proc.kill()
                            break
                        progress_cb(min(0.999, secs / max(0.01, expected_out_s)))
                    except ValueError:
                        pass
                elif line.startswith("speed="):
                    progress_state["speed"] = line.split("=", 1)[1].strip()
                elif line and not line.startswith(_noise) \
                        and not _is_log_noise(line):
                    tail.append(line)
            proc.wait()
        finally:
            # A failing progress callback must not leave an encoder running
            # after its owner has unwound or stop its watchdog prematurely.
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            finished.set()
            wd.join(timeout=3)
        if kill_reason:
            out_s = float(progress_state["out_s"] or 0.0)
            progress = min(
                100.0, out_s / max(0.01, expected_out_s) * 100.0)
            speed = progress_state.get("speed") or "unknown"
            err = MediaError(
                f"ffmpeg killed: {kill_reason[0]}; last progress "
                f"{out_s:.1f}/{expected_out_s:.1f}s ({progress:.1f}%), "
                f"reported speed {speed}")
            err.stderr_tail = stderr_tail(tail)
            raise err
        if proc.returncode != 0:
            raise _command_failure(
                cmd, proc.returncode, tail, oom_before,
                prefix=f"ffmpeg failed (exit {proc.returncode})")
        return ""
    if cancelled_cb:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True,
                             errors="replace")
        _prefer_child_for_oom(p)
        started = time.monotonic()
        while True:
            try:
                out, err = p.communicate(timeout=1)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started > timeout:
                    p.kill()
                    p.communicate()
                    raise MediaError(
                        f"{os.path.basename(cmd[0])} timed out after {timeout}s")
                try:
                    if cancelled_cb():
                        p.kill()
                        p.communicate()
                        raise MediaError(
                            "job was cancelled or handed to another worker")
                except MediaError:
                    raise
                except Exception:
                    pass
        if p.returncode != 0:
            raise _command_failure(
                cmd, p.returncode, (err or "").splitlines(), oom_before,
                prefix=f"{os.path.basename(cmd[0])} failed")
        return out
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{os.path.basename(cmd[0])} timed out after {timeout}s")
    if p.returncode != 0:
        raise _command_failure(
            cmd, p.returncode, (p.stderr or "").splitlines(), oom_before,
            prefix=f"{os.path.basename(cmd[0])} failed")
    return p.stdout


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _fps_of(stream):
    for key in ("avg_frame_rate", "r_frame_rate"):
        v = stream.get(key) or ""
        if "/" in v:
            num, den = v.split("/")
            if float(den or 0) > 0 and float(num) > 0:
                return float(num) / float(den)
    return 30.0


def rotation_of(stream):
    """Degrees the display matrix rotates this stream by (0/±90/180).

    A phone writes the sensor's frame and a matrix saying how to turn it, so
    the coded size is NOT what anyone sees: a clip recorded holding the phone
    one way is stored the other way round plus a 90° matrix.
    """
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    try:                                    # older ffprobe: a rotate tag
        return int(round(float((stream.get("tags") or {}).get("rotate"))))
    except (TypeError, ValueError):
        return 0


_FIRST_BOXES = {b"ftyp", b"styp", b"wide", b"free", b"skip", b"mdat", b"moov",
                b"pnot", b"uuid", b"junk", b"pict"}


def mp4_state(read, total):
    """"complete", "unfinished", "cut_moov" or "unknown" from an MP4's top-level
    boxes.

    ``read(offset, length)`` gives bytes or None. The walk of
    backend/mp4probe.py file_state: header reads only, and "unknown" for
    anything it cannot read or does not recognise. "cut_moov" is a moov that
    runs past the end: not proof by itself, because ffmpeg reads what is there
    and a file missing only the tail of its moov opens and plays."""
    if not total or total < 8:
        return "unknown"
    offset = 0
    for n in range(512):
        if offset >= total:
            return "unfinished"
        head = read(offset, min(16, total - offset))
        if not head or len(head) < 8:
            return "unknown"
        size, btype = struct.unpack(">I4s", head[:8])
        hlen = 8
        if not all(0x20 <= c <= 0x7e or c == 0xa9 for c in btype) or \
                (n == 0 and btype not in _FIRST_BOXES):
            return "unknown"
        if size == 1:
            if len(head) < 16:
                return "unknown"
            size = struct.unpack(">Q", head[8:16])[0]
            hlen = 16
        elif size == 0:                # runs to the end: nothing can follow
            return "complete" if btype == b"moov" else "unfinished"
        if size < hlen:
            return "unknown"
        end = offset + size
        if btype == b"moov":
            return "complete" if end <= total else "cut_moov"
        if end > total:
            return "unfinished"
        offset = end
    return "unknown"


def probe(path):
    """What a PLAYER shows for this file — not what the container claims.

    Two of these fields used to be read straight off the container and were
    wrong for ordinary phone footage:

    * width/height are the DISPLAY size, i.e. the display matrix applied. The
      coded size alone said "1284x2778 portrait" for a clip that is landscape
      on every player and came out of our own proxy encoder at 1558x720 —
      ffmpeg auto-rotates before -vf, so the index disagreed with the video it
      described and the agent reasoned about the wrong orientation.
    * video_duration is the PICTURE track's own length, which can be far
      shorter than `duration` (the container's). An iOS screen recording stops
      emitting frames while the screen is static, so a 16.65s clip can hold
      2.37s of video against a full-length audio track. `duration` stays the
      container's, because that IS what a player shows — it holds the last
      frame for the rest — but callers that touch frames need to know the
      picture runs out early rather than seeking into nothing.
    """
    out = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", path], timeout=120)
    data = json.loads(out)
    v = next((s for s in data.get("streams", [])
              if s.get("codec_type") == "video"), None)
    a = next((s for s in data.get("streams", [])
              if s.get("codec_type") == "audio"), None)
    if v is None:
        raise MediaError("No video stream found in file")
    duration = float(data.get("format", {}).get("duration")
                     or v.get("duration") or 0)
    if duration <= 0:
        raise MediaError("Could not determine video duration")
    try:
        video_duration = round(float(v.get("duration")), 3)
    except (TypeError, ValueError):
        video_duration = None               # container carries no per-stream length

    def _rate(key):
        val = v.get(key) or "0/1"
        num, den = (val.split("/") + ["1"])[:2]
        return float(num) / float(den) if float(den or 0) else 0.0

    r, avg = _rate("r_frame_rate"), _rate("avg_frame_rate")
    fps = avg or r or 30.0
    vfr = bool(r and avg and abs(r - avg) > 0.5)
    if vfr and fps < VFR_MIN_FPS:
        # A screen recorder writes a frame only when pixels change, so a
        # mostly static recording averages 3-15 fps. That average is not a
        # playback rate: normalizing to it made a 2.8 fps proxy, preview and
        # export (scrolls became a slideshow; R2 journeys measured a 2.848 fps
        # production preview on 30 Oct 2026, 150 frames in 52.7 s). Normalize
        # to the stream's own nominal rate instead (24-60), else 30.
        # (Same fix as the trial branch's 071bfeed, which never reached main.)
        fps = r if VFR_MIN_FPS <= r <= 60.0 else 30.0
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    if abs(rotation_of(v)) % 180 == 90:
        w, h = h, w
    # Pixel aspect ratio. Almost always 1, but anamorphic material (old DV,
    # some broadcast sources) stores a 16:9 picture in 4:3 pixels, and any
    # filter chain that forces setsar=1 without widening the frame squashes
    # it. 1.0 on anything unparseable — a wrong non-1 value distorts every
    # frame, where a wrong 1.0 only reverts to today's behaviour.
    sar = 1.0
    try:
        sn, sd = (str(v.get("sample_aspect_ratio") or "1:1").split(":") + ["1"])[:2]
        sar = float(sn) / float(sd) if float(sd or 0) else 1.0
    except (TypeError, ValueError):
        sar = 1.0
    if not (0.1 <= sar <= 10.0):
        sar = 1.0
    # The YUV matrix / range the file is tagged with, or None when untagged.
    # The renderer pins its end-card join to this matrix (see
    # renderer._outro_matrix) so a final is converted, and tagged, exactly
    # like the preview the user approved.
    csp = str(v.get("color_space") or "").strip().lower()
    rng = str(v.get("color_range") or "").strip().lower()

    # Where the picture starts on the container clock, and where the earliest
    # stream does. ffmpeg/x264 encodes with B-frames start their video a frame
    # after the audio; the renderer lands focus handoffs on real frames with
    # these (renderer.focus_handoff). None when the container does not say.
    def _start(row):
        try:
            return round(float(row.get("start_time")), 6)
        except (TypeError, ValueError):
            return None

    return {
        "video_start": _start(v),
        "format_start": _start(data.get("format") or {}),
        "color_space": csp if csp and csp not in ("unknown", "reserved")
        else None,
        "color_range": rng if rng in ("tv", "pc") else None,
        "sar": round(sar, 6),
        "duration": round(duration, 3),
        "video_duration": video_duration,
        "fps": round(fps, 3),
        "width": w,
        "height": h,
        "has_audio": a is not None,
        "vfr": vfr,
    }


# Containers no browser's <video> opens even when the streams inside are the
# ordinary H.264 + AAC every browser decodes (ticket #1590: a 2.64 GB
# MPEG-TS game recording named .mp4 failed with media error 4 for the ~13 min
# its 540p proxy took to encode). Matroska plays in Chrome but not Safari.
_UNPLAYABLE_CONTAINERS = ("mpegts", "flv", "avi", "matroska", "mpeg")
_PLAYABLE_AUDIO = ("aac", "mp3")


def playable_by_remux(path):
    """True when `path` holds browser-decodable streams (H.264 8-bit 4:2:0
    video; AAC or MP3 sound, or none) in a container browsers will not open,
    so a stream copy into MP4 plays at once. False otherwise, or when it
    cannot tell (the 540p proxy is the path for everything else)."""
    try:
        data = json.loads(run(["ffprobe", "-v", "error", "-print_format",
                               "json", "-show_format", "-show_streams",
                               str(path)], timeout=120))
    except Exception:  # noqa: BLE001 - unknown means "use the proxy"
        return False
    names = str((data.get("format") or {}).get("format_name") or "").split(",")
    if not any(n.strip() in _UNPLAYABLE_CONTAINERS for n in names):
        return False
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v or v.get("codec_name") != "h264" or \
            v.get("pix_fmt") not in ("yuv420p", "yuvj420p"):
        return False
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    return all(s.get("codec_name") in _PLAYABLE_AUDIO for s in audio[:1])


def remux_playable(src, dst, duration=None):
    """Stream-copy the first picture and sound tracks into a +faststart MP4
    (no re-encode: minutes of I/O, not of decoding). Data and subtitle
    tracks (timed ID3 in a TS) are dropped; MP4 cannot carry them."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           *input_args(src), "-map", "0:v:0", "-map", "0:a:0?",
           "-dn", "-sn", "-c", "copy"]
    names = ""
    try:
        names = str(json.loads(run(["ffprobe", "-v", "error", "-print_format",
                                    "json", "-show_format",
                                    str(src)], timeout=120))
                    .get("format", {}).get("format_name") or "")
    except Exception:  # noqa: BLE001 - the filter is only needed for TS
        pass
    if "mpegts" in names:
        # ADTS AAC in a TS needs its headers rewritten for MP4.
        cmd += ["-bsf:a", "aac_adtstoasc"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", dst]
    run(cmd, timeout=max(600, int(float(duration or 0) * 0.5)))
    return dst


# Below this average rate a VFR stream is a frames-on-change recording, not
# footage shot at that rate (probe() normalizes it to its nominal rate).
VFR_MIN_FPS = 23.5


# A picture track that starts this much after the recording's earliest stream
# is a LATE picture, not encoder priming (B-frame encodes start the video a
# frame or two after the audio; render focus_origin handles those).
PICTURE_LEAD_MIN_S = 0.25


def picture_lead(info):
    """Seconds the picture starts after the recording does (a probe() dict),
    or 0.0. A player holds the first frame across them while the sound plays;
    ffmpeg's filters rebase the picture to its first frame instead, so an
    unfilled lead plays the picture early and ends it before the sound
    (ticket #104: a 5.03 s clip whose video started at 1.0 s rendered 0.96 s
    short of its audio, every preview, every retry)."""
    try:
        lead = float(info.get("video_start")) - float(
            info.get("format_start") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return round(lead, 3) if lead > PICTURE_LEAD_MIN_S else 0.0


def lead_vf(fps):
    """Hold the first frame from t=0 up to the late picture, on the source's
    own frame grid; the frames after it keep their timestamps."""
    return f"fps={max(1.0, float(fps or 30.0)):.6f}:start_time=0"


def _proxy_vf(h, pad_s=0.0, lead_fps=None):
    vf = rf"scale=-2:min({h}\,floor(ih/2)*2)"
    if lead_fps:
        vf = f"{lead_vf(lead_fps)},{vf}"
    if pad_s > 0:
        # Clone the last frame forward. After scale, so it clones a proxy frame.
        vf += f",tpad=stop_mode=clone:stop_duration={pad_s:.3f}"
    return vf


# A streamed index reads a multi-GB original over one presigned HTTP
# connection for as long as the proxy encode takes (tens of minutes on a
# multi-hour source). A dropped connection or a stalled socket must resume
# from the byte it reached (HTTP Range), not fail or hang the index:
# HTTP_INPUT_ARGS (http_inputs, which media.run applies to every URL input).
def input_args(src, limit_s=None):
    """ffmpeg input options for `src`: resilient reads for an HTTP(S) URL.

    limit_s reads only the first `limit_s` seconds (an input-side -t: the
    rest of the file is never decoded or fetched)."""
    src = str(src)
    head = (["-t", f"{float(limit_s):.3f}"]
            if limit_s and float(limit_s) > 0 else [])
    if http_inputs.is_url(src):
        return HTTP_INPUT_ARGS + head + ["-i", src]
    return head + ["-i", src]


def _encode_proxy(src, dst, fps, vfr, has_audio, pad_s=0.0, progress_cb=None,
                  expected_out_s=None, cancelled_cb=None, maxrate_kbps=None,
                  limit_s=None, lead=False):
    # DO NOT SLICE THIS ENCODE ACROSS CORES. It was tried and MEASURED, on a
    # 90s 3840x2160 95Mbps file (the profile of the customer upload that spent
    # 386.8s of a 493s index right here):
    #
    #   serial                     37.3s
    #   8 slices, 1 thread each    53.0s
    #   8 slices, auto threads     53.1s
    #   4 slices, 2 threads each   50.9s
    #   2 slices, auto threads     53.5s
    #
    # Every slicing arrangement was SLOWER. The reason is the shape of the
    # cost, which the next two numbers pin exactly: decoding alone, with no
    # scale and no encode, is 34.9s of that 37.3s — 94% — and decoding with
    # `-threads 1` is 125.4s against 34.9s on auto. So the expensive stage is
    # the 4K decode, it already frame-threads across every core, and running N
    # ffmpegs simply makes them contend for cores one of them was already
    # using. Scaler choice is noise for the same reason (bicubic 37.1s,
    # fast_bilinear 43.9s, bilinear 48.7s, area 44.2s — the default is also
    # the fastest).
    #
    # The honest conclusion: there is no CPU-side headroom here. Making 4K
    # indexing dramatically faster means not decoding 4K on a CPU at all —
    # hardware decode, or a proxy produced by the client's own GPU before
    # upload — not a cleverer arrangement of this loop.
    #
    # The one exception is a stream whose decode does NOT fill the cores; see
    # _proxy_slices, which make_proxy asks first.
    cmd = ["ffmpeg", "-y", *input_args(src, limit_s), "-vf",
           _proxy_vf(config.PROXY_HEIGHT, pad_s, fps if lead else None),
           "-c:v", "libx264", "-preset", config.PROXY_PRESET,
           "-crf", str(config.PROXY_CRF), "-pix_fmt", "yuv420p"]
    if config.PROXY_KEYINT > 0:
        cmd += ["-g", str(config.PROXY_KEYINT),
                "-keyint_min", str(config.PROXY_KEYINT), "-sc_threshold", "0"]
    if maxrate_kbps:
        cmd += ["-maxrate", f"{int(maxrate_kbps)}k",
                "-bufsize", f"{2 * int(maxrate_kbps)}k"]
    if vfr:
        cmd += ["-fps_mode", "cfr", "-r", f"{max(1.0, min(fps, 60.0)):.3f}"]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    # -progress on stdout: without it this encode reports NOTHING for its whole
    # run — 15 min on a 19-min source — so the job sits at one percentage and
    # the user watches a frozen bar. It also buys the stall watchdog: the plain
    # branch of run() has none, so a wedged proxy encode holds the only index
    # slot for the full 90-min ffmpeg wall clock.
    if progress_cb and expected_out_s:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += ["-movflags", "+faststart", dst]
    run(cmd, progress_cb=progress_cb, expected_out_s=expected_out_s,
        cancelled_cb=cancelled_cb)


# A 4K HEVC stream with no reordered frames (camera "IPPP" footage) decodes as
# a chain: every frame waits for the one before it, so ffmpeg's frame threads
# kept 1.8 of a 4-CPU slot busy on 59.94 fps 130 Mbps clips and a 223 s clip's
# analysis took 17 minutes (ticket #3203, 16 Dec 2026). Independent stretches
# of time have no such chain. Measured on that footage on the render box, 12 s:
# one encode 32.5 s, two slices 22.2 s, three 21.2 s, four 20.7 s. 4K H.264 and
# 4K HEVC with B-frames gained nothing there, so they keep the single encode.
PROXY_SLICES = 3
PROXY_SLICE_MIN_S = 10.0
# The slices and the joined proxy are on disk together for a moment, which the
# streamed index's scratch plan does not count on a multi-hour source.
PROXY_SLICED_MAX_S = 1800.0
_UHD_PIXELS = 3840 * 2160


def _proxy_slices(src, duration):
    """[(first frame, frames)], fps as "num/den" when `src` is the footage
    above and this slot has the CPUs for it; otherwise (None, None), and the
    proxy is one encode as always."""
    import analysis_jobs
    if not duration or not (2 * PROXY_SLICE_MIN_S <= duration
                            <= PROXY_SLICED_MAX_S):
        return None, None
    if analysis_jobs.effective_cpus() < PROXY_SLICES:
        return None, None
    try:
        data = json.loads(run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_entries", "format=start_time:stream=codec_type,codec_name,"
             "has_b_frames,width,height,nb_frames,r_frame_rate,avg_frame_rate,"
             "start_time", src], timeout=120))
        v = next(s for s in data["streams"] if s.get("codec_type") == "video")
        if v.get("codec_name") != "hevc" or int(v.get("has_b_frames", 1)) or \
                int(v["width"]) * int(v["height"]) < _UHD_PIXELS:
            return None, None
        num, den = (int(x) for x in v["r_frame_rate"].split("/"))
        fps, frames = num / den, int(v["nb_frames"])
        avg_num, avg_den = (int(x) for x in v["avg_frame_rate"].split("/"))
        late = float(v["start_time"]) - float(data["format"]["start_time"])
    except (MediaError, KeyError, TypeError, ValueError, StopIteration,
            ZeroDivisionError):
        return None, None
    # Slices are cut by frame number, so the frames must be evenly spaced from
    # the recording's start to its end.
    if abs(avg_num / avg_den - fps) > 0.001 or abs(late) > 0.5 / fps or \
            abs(frames / fps - duration) > max(
                PROXY_SHORT_MIN_S, PROXY_SHORT_FRAC * duration):
        return None, None
    n = min(PROXY_SLICES, int(duration // PROXY_SLICE_MIN_S))
    step = math.ceil(frames / n)
    key = max(1, config.PROXY_KEYINT)
    step = math.ceil(step / key) * key      # the same keyframe grid throughout
    return ([(k, min(step, frames - k)) for k in range(0, frames, step)],
            f"{num}/{den}")


def _encode_proxy_sliced(src, dst, slices, rate, has_audio, duration,
                         progress_cb=None, cancelled_cb=None,
                         maxrate_kbps=None):
    """The same proxy as _encode_proxy, its picture encoded as concurrent
    stretches of time and joined by stream copy. Raises MediaError when the
    joined picture is not exactly the source's frames."""
    num, den = (int(x) for x in rate.split("/"))
    work = tempfile.mkdtemp(prefix="proxy_slices_",
                            dir=os.path.dirname(os.path.abspath(dst)))
    stop = threading.Event()
    done = [0.0] * len(slices)

    def halted():
        return stop.is_set() or bool(cancelled_cb and cancelled_cb())

    def picture(i):
        first, count = slices[i]
        # Half a frame early, so rounding can never drop the first frame.
        at = (["-ss", f"{(first - 0.5) * den / num:.6f}"] if first else [])
        cmd = ["ffmpeg", "-y", *at, *input_args(src), "-frames:v", str(count),
               "-vf", "setpts=PTS-STARTPTS," + _proxy_vf(config.PROXY_HEIGHT),
               "-c:v", "libx264", "-preset", config.PROXY_PRESET,
               "-crf", str(config.PROXY_CRF), "-pix_fmt", "yuv420p"]
        if config.PROXY_KEYINT > 0:
            cmd += ["-g", str(config.PROXY_KEYINT),
                    "-keyint_min", str(config.PROXY_KEYINT),
                    "-sc_threshold", "0"]
        if maxrate_kbps:
            cmd += ["-maxrate", f"{int(maxrate_kbps)}k",
                    "-bufsize", f"{2 * int(maxrate_kbps)}k"]
        cmd += ["-an", "-progress", "pipe:1", "-nostats",
                os.path.join(work, f"{i}.mp4")]
        run(cmd, progress_cb=lambda f: done.__setitem__(i, f),
            expected_out_s=count * den / num, cancelled_cb=halted)
        done[i] = 1.0

    def sound():
        run(["ffmpeg", "-y", *input_args(src), "-vn", "-c:a", "aac",
             "-b:a", "128k", os.path.join(work, "a.m4a")],
            cancelled_cb=halted, timeout=max(
                config.FFMPEG_TIMEOUT_S, int(duration * 1.5 + 600)))

    pool = futures.ThreadPoolExecutor(max_workers=len(slices) + 1)
    try:
        jobs = [pool.submit(picture, i) for i in range(len(slices))]
        if has_audio:
            jobs.append(pool.submit(sound))
        left = set(jobs)
        while left:
            finished, left = futures.wait(
                left, timeout=2, return_when=futures.FIRST_EXCEPTION)
            for job in finished:
                job.result()
            if progress_cb:
                progress_cb(min(0.999, sum(
                    f * c for f, (_k, c) in zip(done, slices))
                    / sum(c for _k, c in slices)))
        with open(os.path.join(work, "list.txt"), "w") as f:
            for i, (_first, count) in enumerate(slices):
                f.write(f"file '{i}.mp4'\nduration {count * den / num:.6f}\n")
        cmd = ["ffmpeg", "-y", "-copyts", "-f", "concat", "-safe", "0",
               "-i", os.path.join(work, "list.txt")]
        if has_audio:
            cmd += ["-i", os.path.join(work, "a.m4a"),
                    "-map", "0:v:0", "-map", "1:a:0"]
        run([*cmd, "-c", "copy", "-movflags", "+faststart", dst],
            cancelled_cb=cancelled_cb)
        got = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                   "-show_entries", "stream=nb_frames", "-of", "csv=p=0",
                   dst], timeout=120).strip().strip(",")
        want = sum(c for _k, c in slices)
        if got != str(want):
            raise MediaError(f"the joined proxy has {got} frames of {want}")
    finally:
        stop.set()
        pool.shutdown(wait=True)
        shutil.rmtree(work, ignore_errors=True)


# A proxy shorter than this fraction/margin of the recording isn't a proxy of
# the recording. Loose enough that a normal encode's last-frame rounding never
# trips it.
PROXY_SHORT_FRAC = 0.02
PROXY_SHORT_MIN_S = 0.4

# How far a BROWSER-BUILT proxy may sit from the duration the browser reported
# for the original before we refuse to index it.
#
# Deliberately not PROXY_SHORT_FRAC. That fraction is a warning threshold on an
# encode we performed ourselves and can vouch for; this is a refusal gate on a
# file produced by someone else's machine, and 2% of the 3-hour maximum is 3.6
# MINUTES of footage that would silently not be in the edit. The floor stays
# generous because container duration legitimately disagrees with frame
# duration by a frame or two of audio tail; the ceiling is what makes the gate
# mean the same thing for a 30-second clip and a 3-hour one.
CLIENT_PROXY_GAP_FRAC = 0.02
CLIENT_PROXY_GAP_MIN_S = 1.0
CLIENT_PROXY_GAP_MAX_S = 5.0


def client_proxy_gap_tolerance(declared_duration):
    """Seconds of disagreement allowed between a browser proxy and its source."""
    return max(CLIENT_PROXY_GAP_MIN_S,
               min(CLIENT_PROXY_GAP_FRAC * float(declared_duration or 0),
                   CLIENT_PROXY_GAP_MAX_S))


def preview_proxy_key(asset_key):
    """Storage key of the 540p preview proxy of a placed clip or insert
    (P0 #419, 19 Dec 2026), derived from the clip's own key so any process
    finds it without a database read.

    p6872: ten 4K60 DJI clips (up to 3.76 GB each) placed whole made a 991 s
    programme; each 854x480 draft decoded ~15 minutes of 4K60 to pre-scale
    its insert windows: 52.7 of the preview's 56.5 minutes on a 2-vCPU slot.
    The clip's index already decodes it once into this proxy; keeping it lets
    every later preview, on any slot, read 540p instead of 4K. Only the main
    upload's proxy is an asset row (``latest_asset(..., "proxy")`` must keep
    naming it), so a clip's proxy is found by this key alone."""
    if not asset_key or asset_key.startswith("proxies/"):
        return None
    parts = asset_key.split("/")
    scope = parts[1] if len(parts) >= 3 and parts[1].isdigit() else "shared"
    tag = hashlib.sha1(asset_key.encode()).hexdigest()[:24]
    return f"proxies/{scope}/pv-{tag}.mp4"


def make_proxy(src, dst, fps, vfr, has_audio, duration=None, progress_cb=None,
               cancelled_cb=None, maxrate_kbps=None, limit_s=None):
    """Downscaled H.264 proxy, +faststart. VFR sources are normalized to CFR
    here so every downstream timestamp is stable.

    The proxy must be a faithful rendition of what a player shows for `src`,
    because every timestamp the agent reasons about is checked against it. A
    picture track can end long before the recording does — an iOS screen
    recording stops writing frames while the screen is static, so a 16.65s clip
    carried 2.37s of video against a full-length audio track — and CFR
    normalization cannot invent frames past the last one it was given. That
    produced a 2s proxy of a 16s recording: the player showed 0:02 while the
    agent was told 0.3 min, and every shot/cut pointed at footage the proxy
    didn't have.

    So the result is MEASURED rather than assumed, and a short picture track is
    filled by holding the last frame — exactly what a player does with the same
    file. Measuring (not trusting the container's per-stream metadata) means
    this covers a genuinely short track and a truncated encode identically,
    without having to tell them apart.
    """
    cancel_kw = ({"cancelled_cb": cancelled_cb} if cancelled_cb else {})
    if maxrate_kbps:
        cancel_kw["maxrate_kbps"] = maxrate_kbps
    if limit_s:
        cancel_kw["limit_s"] = limit_s
    slices, rate = ((None, None) if vfr or limit_s
                    else _proxy_slices(src, duration))
    if slices:
        try:
            _encode_proxy_sliced(
                src, dst, slices, rate, has_audio, duration,
                progress_cb=progress_cb, cancelled_cb=cancelled_cb,
                maxrate_kbps=maxrate_kbps)
        except MediaError as e:
            if cancelled_cb and cancelled_cb():
                raise
            print(f"[media] sliced proxy failed ({str(e)[:200]}) — encoding "
                  "it in one piece", flush=True)
            slices = None
    if not slices:
        _encode_proxy(src, dst, fps, vfr, has_audio, progress_cb=progress_cb,
                      expected_out_s=duration, **cancel_kw)
    if not duration or duration <= 0:
        return
    got = probe(dst)
    have = got["video_duration"] or got["duration"]
    # A picture that starts late is short at its START: hold its first frame
    # there (the frames after it keep their clock), never its last frame at
    # the end, which played the whole picture a lead early (ticket #104).
    lead = picture_lead(got)
    gap = duration - have - lead
    if gap <= max(PROXY_SHORT_MIN_S, PROXY_SHORT_FRAC * duration):
        gap = 0.0
    if not (lead or gap):
        return
    if lead:
        print(f"[media] proxy picture starts {lead:.2f}s after the sound — "
              "holding the first frame to fill it", flush=True)
    if gap:
        print(f"[media] proxy picture track ran {gap:.2f}s short of the "
              f"{duration:.2f}s recording — holding the "
              f"last frame to fill it", flush=True)
    _encode_proxy(src, dst, fps, vfr, has_audio, pad_s=gap,
                  progress_cb=progress_cb, expected_out_s=duration,
                  lead=bool(lead), **cancel_kw)


def adopt_client_proxy(src, dst, warnings=None):
    """Turn a browser-built proxy into one of OURS, as cheaply as it allows.

    The browser produced this with WebCodecs so the customer did not have to
    upload 4 GiB before editing, but it is not automatically the same artifact
    `make_proxy` produces, and two things downstream care:

      * MOOV POSITION. The browser writes with fastStart 'off' — every write is
        an append, so the sink never has to hold a whole hour-long file in
        order to patch a header. Ours is +faststart because the studio streams
        and seeks it constantly. A remux fixes that as a STREAM COPY: seconds
        even for an hour, no pixels touched.
      * CFR. Every downstream timestamp — shot boundaries, thumbnails, the
        preview render's own concat — assumes a constant rate, which is why
        make_proxy normalizes VFR sources. A VFR proxy is the one case worth
        paying for a re-encode, and it is cheap here precisely because the
        input is already 540p: the expensive half of a proxy encode is
        decoding the 4K source, and that has already happened on the client.

    Returns the probe of the adopted file.
    """
    info = probe(src)
    if not info["vfr"]:
        try:
            run(["ffmpeg", "-y", "-i", src, "-c", "copy",
                 "-movflags", "+faststart", dst])
            return probe(dst)
        except MediaError as e:
            # A remux should not fail on a file we can probe, but if it does,
            # re-encoding is always available and is still far cheaper than
            # having demanded the original.
            print(f"[media] client proxy remux failed ({e}) — re-encoding",
                  flush=True)
            if warnings is not None:
                warnings.append("the prepared video had to be re-encoded on "
                                "the server (its container could not be "
                                "remuxed)")
    else:
        print("[media] client proxy is variable-rate — normalizing to CFR",
              flush=True)
    _encode_proxy(src, dst, info["fps"], True, info["has_audio"],
                  expected_out_s=info["duration"])
    return probe(dst)


def extract_wav(src, dst, cancelled_cb=None, limit_s=None):
    """Decode the ASR waveform on the media clock, including gaps/overlaps.

    WAV has no packet timestamps. Plain decoding packs every AAC frame next
    to the previous one, so concatenated encoder padding becomes cumulative
    caption drift even though the renderer trims by PTS. Reconcile samples
    with PTS before discarding timestamps, and retain a delayed audio start.
    A 1 ms hard-compensation threshold catches sub-frame joins; the default
    100 ms threshold still leaves visible word-highlight errors. async=1
    fills/trims discontinuities without stretching ordinary speech.
    """
    cancel_kw = ({"cancelled_cb": cancelled_cb} if cancelled_cb else {})
    run(["ffmpeg", "-y", *input_args(src, limit_s), "-map", "0:a:0", "-vn",
         "-af", "aresample=async=1:min_hard_comp=0.001:first_pts=0",
         "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", dst], **cancel_kw)


def extract_audio_clip(src, t0, t1, dst):
    """A short mono mp3 of src's sound between t0 and t1 — the carrier for
    deterministic analysis. 22.05k/48kbps mono keeps a 6s clip
    around ~40KB: cheap to upload, cheap to tokenize, and entirely enough
    to judge a mix, a level, or an sfx landing."""
    t0 = max(0.0, float(t0))
    run(["ffmpeg", "-y", "-ss", f"{t0:.2f}",
         "-t", f"{max(0.1, float(t1) - t0):.2f}", "-i", src, "-vn",
         "-ac", "1", "-ar", "22050", "-c:a", "libmp3lame", "-b:a", "48k",
         dst])


def extract_audio_windows(src, windows, dst):
    """Concatenate representative source windows into one tiny audition.

    Keeping one file per candidate lets the bounded audio lane compare up to
    three candidates while hearing each track's opening, body and ending.
    The excerpts remain in source order and are not crossfaded, so the model
    is never misled into judging a transition we manufactured.
    """
    clean = []
    for raw in windows or []:
        try:
            start = max(0.0, float(raw[0]))
            end = max(start + .1, float(raw[1]))
        except (TypeError, ValueError, IndexError):
            continue
        clean.append((start, end))
    if not clean:
        raise ValueError("audio audition needs at least one valid window")
    if len(clean) == 1:
        return extract_audio_clip(src, clean[0][0], clean[0][1], dst)
    split_labels = "".join(f"[s{i}]" for i in range(len(clean)))
    filters = [f"[0:a]asplit={len(clean)}{split_labels}"]
    for i, (start, end) in enumerate(clean):
        filters.append(
            f"[s{i}]atrim=start={start:.3f}:end={end:.3f},"
            f"asetpts=PTS-STARTPTS[a{i}]")
    inputs = "".join(f"[a{i}]" for i in range(len(clean)))
    filters.append(
        f"{inputs}concat=n={len(clean)}:v=0:a=1,"
        "aformat=channel_layouts=mono,aresample=22050[out]")
    run(["ffmpeg", "-y", "-i", src, "-filter_complex",
         ";".join(filters), "-map", "[out]", "-c:a", "libmp3lame",
         "-b:a", "48k", dst])


# Codecs an .m4a container carries unchanged, so the extraction is a remux
# (a second or two on a long clip) instead of a full decode+encode.
AUDIO_COPY_CODECS = ("aac", "alac")


def audio_stream_of(path):
    """The first audio stream's codec and channel count, or None when the file
    carries no sound at all.

    probe() only answers has_audio, and the copy-vs-re-encode decision needs
    the codec name. Separate ffprobe rather than another probe() field because
    this runs on files probe() would reject outright — an audio-only upload
    has no video stream."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "a:0",
               "-show_entries", "stream=codec_name,channels",
               "-print_format", "json", path], timeout=120)
    try:
        streams = json.loads(out).get("streams") or []
    except (TypeError, ValueError):
        return None
    if not streams:
        return None
    s = streams[0]
    try:
        ch = int(s.get("channels") or 0)
    except (TypeError, ValueError):
        ch = 0
    return {"codec": (s.get("codec_name") or "").lower(), "channels": ch}


def audio_has_signal(path):
    """Distinguish an audio stream from actual sound, across the whole file.

    A video can contain an AAC stream made entirely of zeros. Stream presence
    alone previously created 'music' assets from four silent customer clips.
    Decode only audio; do not sample just the opening (which may be silent).
    """
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", path,
           "-map", "0:a:0", "-vn", "-sn", "-af", "volumedetect",
           "-f", "null", "-"]
    try:
        proc = subprocess.run(http_inputs.resilient(cmd), capture_output=True,
                              text=True, errors="replace", timeout=180)
        if proc.returncode and _audio_param_change(
                (proc.stderr or "").splitlines()):
            proc = subprocess.run(http_inputs.resilient(
                _drop_changed_audio(cmd)), capture_output=True, text=True,
                errors="replace", timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("audio presence analysis timed out") from exc
    peaks = re.findall(r"max_volume:\s*(-?[\d.]+|[-+]?inf)\s*dB", proc.stderr)
    if proc.returncode or not peaks:
        raise MediaError("could not measure audio presence")
    # volumedetect's 16-bit silence floor is -91 dB. Preserve quiet but real
    # audio; gain/mastering decisions belong to the editor and audio review.
    return float(peaks[-1]) > -90.9


def extract_audio_track(src, dst):
    """Write a video's audio to a standalone .m4a and return its duration.

    Raises MediaError("no audio stream") when the source is silent — the
    caller must say so rather than hand the user a file of silence.

    The picture is never decoded (-vn + -map 0:a:0), which is the whole point:
    this is how "use the song from this video, not its scene" is served. AAC
    (what phones and TikTok downloads carry) is stream-COPIED; anything else
    is encoded to AAC once, with the copy attempt retried as an encode because
    a copy can still fail on an exotic container even when the codec matches.
    """
    info = audio_stream_of(src)
    if not info:
        raise MediaError("no audio stream")
    head = ["ffmpeg", "-y", "-i", src, "-vn", "-sn", "-dn", "-map", "0:a:0"]
    tail = ["-movflags", "+faststart", dst]
    attempts = []
    if info["codec"] in AUDIO_COPY_CODECS:
        attempts.append(head + ["-c:a", "copy"] + tail)
    attempts.append(head + ["-c:a", "aac", "-b:a", "192k"] + tail)
    last_err = None
    for cmd in attempts:
        try:
            run(cmd, timeout=1800)
        except MediaError as e:
            last_err = str(e)
            continue
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            if not audio_has_signal(dst):
                os.unlink(dst)
                raise MediaError("no audio stream with audible signal (silent samples)")
            return probe_audio_duration(dst)
        last_err = "ffmpeg reported success but wrote no audio"
        try:
            os.unlink(dst)          # a 0-byte file would look like a real one
        except OSError:
            pass
    raise MediaError(f"could not extract audio from "
                     f"{os.path.basename(src)}: {last_err}")


_SIL_START = re.compile(r"silence_start:\s*([0-9.]+)")
_SIL_END = re.compile(r"silence_end:\s*([0-9.]+)")


BLACK_KEYFRAMES_ONLY_S = 600.0    # seconds of a 1080p-sized picture
BLACK_KEYFRAMES_MIN_S = 120.0


def black_seconds(path, duration=None, pixels=None, blank=False):
    """Total seconds of (near-)black video via ffmpeg blackdetect on a cheap
    downscaled/low-fps pass (fast even on a full-res final). Best-effort: any
    failure returns 0.0 so render verification can never itself fail a good
    render — a broken render is caught by the duration check regardless.

    `duration` limits the scan to the first N seconds. It exists so the render
    check can measure the PROGRAMME only: every export now ends on a black
    branded card, and counting those seconds would inflate the black ratio of
    every short video against a source that has no card. (This parameter was
    accepted and silently ignored for a long time — passing it used to be a
    no-op, so a caller that "fixed" the ratio by passing it changed nothing.)

    ``blank`` counts only frames with NO picture anywhere: every pixel at video
    black. The default counts a frame whose pixels are 98% dark, which a small
    or dark picture on a black canvas also is (#2733).
    """
    # A long file is read at its keyframes only (B4, 16 Nov 2026): a 59-minute preview decoded
    # whole spent 55-65 s of every p5857 preview job on this check. Previews carry a keyframe
    # every 48 frames (renderer.preview_video_encode), so the black share is measured every ~1.6 s;
    # the check fails only on a mostly-black programme, far coarser than that.
    # ``pixels`` (W x H) weighs the length by what a frame costs to decode: a 549 s 4K export
    # (four 1080p frames each) spent 126 s here at full rate (#787).
    weight = max(1.0, float(pixels or 0) / (1920.0 * 1080.0))
    sparse = bool(duration and duration * weight >= BLACK_KEYFRAMES_ONLY_S
                  and duration >= BLACK_KEYFRAMES_MIN_S)
    cmd = ["ffmpeg"] + (["-skip_frame", "nokey"] if sparse else []) + ["-i", path]
    if duration and duration > 0:
        cmd += ["-t", f"{float(duration):.3f}"]
    look = ("scale=320:-2,blackdetect=d=0.1:pic_th=1.0:pix_th=0.02" if blank
            else "scale=64:-2,blackdetect=d=0.1:pix_th=0.10")
    cmd += ["-vf", ("" if sparse else "fps=4,") + look,
            "-an", "-f", "null", "-"]
    try:
        p = subprocess.run(http_inputs.resilient(cmd), capture_output=True,
                           text=True, errors="replace",
                           timeout=config.FFMPEG_TIMEOUT_S)
    except Exception:
        return 0.0
    total = 0.0
    for m in re.finditer(r"black_duration:(\d+(?:\.\d+)?)", p.stderr or ""):
        total += float(m.group(1))
    return round(total, 2)


DARK_TAIL_SCAN_S = 6.0
DARK_TAIL_MAX_Y = 40.0       # mean luma (0-255) that is a dark frame
DARK_TAIL_BLACK_Y = 24.0     # ... and a black one (a night scene is not)
DARK_TAIL_MIN_S = 0.5


BLANK_MIN_S = 2.0          # a blank stretch shorter than this is a flash, not a stretch
BLANK_FPS = 4.0


def blank_runs(flat, fps, least_s=BLANK_MIN_S, bridge=1):
    """[[start, end]] seconds where ``flat`` (one bool per sampled frame) holds, a gap of up to ``bridge``
    frames bridged, kept when at least ``least_s`` long."""
    out, k, n = [], 0, len(flat)
    while k < n:
        if not flat[k]:
            k += 1
            continue
        j = k
        while j < n and (flat[j] or any(flat[j + 1:j + 1 + bridge])):
            j += 1
        if (j - k) / fps >= least_s:
            out.append([round(k / fps, 2), round(min(j, n) / fps, 2)])
        k = j + 1
    return out


def blank_stretches(path, duration=None, least_s=BLANK_MIN_S):
    """p6952 (#3710): [[start, end]] seconds where the picture is blank, frame after frame one flat colour (black,
    white, or black and white alternating), for at least ``least_s``. The 84 s song edit was 12 s of film clips
    and then about 70 s of alternating black and white frames; nothing measured it, so the editor restored all of
    it and said nothing. Measured on 48 px grey frames at 4 fps; [] on any failure."""
    import subprocess
    import numpy as np
    try:
        width = 48
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-an", "-vf",
             f"fps={BLANK_FPS},scale={width}:{width},format=gray", "-f", "rawvideo",
             "-pix_fmt", "gray", "-"], capture_output=True, timeout=180).stdout
    except Exception:  # noqa: BLE001
        return []
    n = len(raw) // (width * width)
    if n < 4:
        return []
    frames = np.frombuffer(raw[:n * width * width], np.uint8).reshape(n, -1).astype(np.float32)
    std, mean = frames.std(axis=1), frames.mean(axis=1)
    flat = (std < 6.0) | ((std < 12.0) & ((mean > 235) | (mean < 22)))
    return blank_runs(list(flat), BLANK_FPS, least_s)


def dark_tail_start(path, duration):
    """p6737 (#2908): the second where the video's own dark ending starts
    (every frame from there to the end dark, at least DARK_TAIL_MIN_S of it
    black), or None when it ends on picture. Measured on mean luma at 10 fps
    over the last DARK_TAIL_SCAN_S. Best-effort: any failure is None."""
    try:
        dur = float(duration)
        start = max(0.0, dur - DARK_TAIL_SCAN_S)
        p = subprocess.run(
            ["ffmpeg", "-v", "info", "-ss", f"{start:.3f}", "-i", path,
             "-vf", "fps=10,scale=64:-2,signalstats,"
             "metadata=print:key=lavfi.signalstats.YAVG", "-an", "-f",
             "null", "-"], capture_output=True, text=True, errors="replace",
            timeout=config.FFMPEG_TIMEOUT_S)
        ys = [float(m.group(1)) for m in re.finditer(
            r"lavfi\.signalstats\.YAVG=(\d+(?:\.\d+)?)", p.stderr or "")]
    except Exception:  # noqa: BLE001
        return None
    if not ys:
        return None
    k = len(ys)
    while k > 0 and ys[k - 1] <= DARK_TAIL_MAX_Y:
        k -= 1
    if k == 0 or k == len(ys):
        return None
    dark = ys[k:]
    if sum(1 for y in dark if y <= DARK_TAIL_BLACK_Y) / 10.0 < DARK_TAIL_MIN_S:
        return None
    return round(start + k / 10.0, 2)


def detect_silences(wav_path, duration):
    """ffmpeg silencedetect -> [[t0, t1], ...] (seconds). Raises MediaError on
    a nonzero ffmpeg exit so a failed detection is distinguishable from a
    genuinely silence-free clip (the indexer records it as a warning instead
    of silently degrading to 'no silences')."""
    cmd = ["ffmpeg", "-i", wav_path, "-af",
           f"silencedetect=noise={config.SILENCE_NOISE_DB}:d={config.SILENCE_MIN_S}",
           "-f", "null", "-"]
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                       timeout=config.FFMPEG_TIMEOUT_S)
    if p.returncode != 0:
        tail = "\n".join((p.stderr or "").strip().splitlines()[-6:])
        raise MediaError(f"silencedetect failed (rc={p.returncode}): {tail}")
    silences, start = [], None
    for line in (p.stderr or "").splitlines():
        ms = _SIL_START.search(line)
        if ms:
            start = float(ms.group(1))
            continue
        me = _SIL_END.search(line)
        if me and start is not None:
            silences.append([round(start, 2), round(float(me.group(1)), 2)])
            start = None
    if start is not None:                       # silence runs to the end
        silences.append([round(start, 2), round(duration, 2)])
    return silences


def frame_at(src, t, dst, width=None, quality=4, timeout=120):
    """Write ONE frame from `src` at ~t seconds to `dst`.

    ffmpeg's exit code is NOT a trustworthy success signal here. Seeking at or
    past the last frame encodes nothing, and through ffmpeg 6 that prints
    "Output file is empty, nothing was encoded ... this may be an error" and
    exits ZERO without creating dst (ffmpeg 7+ turned it into a hard error).
    The worker image is Debian's ffmpeg 5.x — the exit-0 flavour. A caller that
    trusts rc=0 is then holding a path to a file that does not exist, which is
    exactly how one missing 320px thumbnail took down an entire index (the
    upload died on FileNotFoundError and the user was told "I couldn't analyze
    that video"). So the POSTCONDITION is verified here rather than assumed: a
    readable frame is on disk or this raises MediaError — the failure every
    caller already handles.

    Three seek modes are tried before giving up. Input seek (-ss before -i) is
    the fast path. Output seek (-ss after -i) decodes from the start: slower,
    but it lands frames that input seek misses on files with sparse keyframes
    or edit lists (phone screen recordings are full of both). The last is the
    fully explicit form — pin the video stream, drop every other one, and name
    the muxer with -update 1. Without that the image2 muxer has to guess that a
    filename with no %d in it is a single still, and it logs that guess at
    ERROR level; builds that turn it into a real error write nothing at all.
    """
    vf = ["-vf", rf"scale={width}:-2"] if width else []
    ts = f"{max(0.0, t):.3f}"
    # -threads 1 for ONE frame. Frame threading allocates a full decode picture
    # buffer per thread, so a 4K source costs 618 MB resident to hand back a
    # single still — measured, and it is what OOM-killed the dispatcher when the
    # timeline started sampling users' own uploads (worker/filmstrip.py). One
    # frame has nothing to parallelise: single-threaded is 240 MB and, on the
    # input-seek path, actually FASTER (0.51s of CPU against 1.12s).
    th = ["-threads", "1"]
    # JPEG requires full-range YUV on strict/newer ffmpeg builds. Decoder
    # thread options before -i do not constrain the MJPEG output encoder.
    jpeg = (["-pix_fmt", "yuvj420p", "-threads:v", "1"]
            if os.path.splitext(str(dst))[1].lower() in {".jpg", ".jpeg"}
            else [])
    attempts = (
        ["ffmpeg", "-y", *th, "-ss", ts, "-i", src,
         "-frames:v", "1", *vf, *jpeg, "-q:v", str(quality), dst],
        ["ffmpeg", "-y", *th, "-i", src, "-ss", ts,
         "-frames:v", "1", *vf, *jpeg, "-q:v", str(quality), dst],
        ["ffmpeg", "-y", *th, "-i", src, "-ss", ts, "-map", "0:v:0",
         "-an", "-sn", "-dn", "-frames:v", "1", *vf, *jpeg, "-q:v", str(quality),
         "-f", "image2", "-update", "1", dst],
    )
    last_err = None
    for cmd in attempts:
        try:
            run(cmd, timeout=timeout)
        except MediaError as e:
            last_err = str(e)
            continue
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            return dst
        last_err = "ffmpeg reported success but wrote no frame"
        # A partial/zero-byte file would otherwise look like a real frame to
        # the next existence check.
        try:
            os.unlink(dst)
        except OSError:
            pass
    raise MediaError(f"no frame at {ts}s of {os.path.basename(src)}: "
                     f"{last_err}")


FRAMES_AT_MIN = 4               # fewer stills than this: one frame_at each
_SHOWINFO = re.compile(r"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s")
_TIME_BASE = re.compile(r"config in time_base:\s*(\d+)/(\d+)")


def _rescale_near(us, num, den):
    """av_rescale_q(us, 1/1e6, num/den) with AV_ROUND_NEAR_INF."""
    a, b = us * den, 1_000_000 * num
    q, r = divmod(abs(a), b)
    if 2 * r >= b:
        q += 1
    return q if a >= 0 else -q


def frames_at(src, items, width=None, quality=4, timeout=180):
    """The stills frame_at(src, t, dst) writes, for every (t, dst) in
    ``items``, from ONE decode of ``src`` (E3, 30 Oct 2026).

    A preview's review sheets are 30-60 stills, and each frame_at is its own
    ffmpeg: a process start, a seek and a decode from the keyframe before
    it; on a 720x1280 preview that was 8-14 CPU-seconds a render. Here one
    decoder reads the file once; a select passes the frames within 0.1 s
    of any wanted time, showinfo logs their timestamps in the stream's
    time base, and each wanted time takes the FIRST frame at or after it,
    which is the rule frame_at's input seek follows (-ss t: the decoder
    discards every frame before t, the time rounded to the stream's time
    base). Same decoder, same scale, same encoder settings, so the files
    are byte-identical (tests/test_frames_at.py compares them).

    Returns the set of dsts written; a time it could not place (past the
    last frame, a file the pass could not read) is left to the caller's
    frame_at. Never raises."""
    import shutil
    import tempfile
    items = [(max(0.0, float(t)), dst) for t, dst in items]
    if not items:
        return set()
    try:
        info = run(["ffprobe", "-v", "error", "-show_entries",
                    "format=start_time", "-of", "csv=p=0", src],
                   timeout=60).strip()
        start_us = int(round(float(info) * 1e6)) if info not in ("", "N/A") \
            else 0
    except Exception:  # noqa: BLE001
        return set()
    if start_us != 0:
        # an offset start puts input seeking on another clock: frame_at
        return set()
    wanted = sorted({round(t, 3) for t, _d in items})
    near = "+".join(f"between(t,{max(0.0, t - .1):.3f},{t + .1:.3f})"
                    for t in wanted)
    vf = f"select='{near}',showinfo" + (f",scale={width}:-2" if width else "")
    work = tempfile.mkdtemp(prefix="frames_at_",
                            dir=os.path.dirname(os.path.abspath(
                                items[0][1])) or None)
    written = set()
    try:
        cmd = ["ffmpeg", "-y", "-threads", "1", "-i", src, "-map", "0:v:0",
               "-an", "-sn", "-dn", "-vf", vf, "-fps_mode", "passthrough",
               "-pix_fmt", "yuvj420p", "-threads:v", "1",
               "-q:v", str(quality), "-f", "image2", "-start_number", "0",
               os.path.join(work, "f%05d.jpg")]
        try:
            r = subprocess.run(http_inputs.resilient(cmd), capture_output=True,
                               timeout=timeout)
        except Exception:  # noqa: BLE001
            return set()
        if r.returncode != 0:
            return set()
        log = r.stderr.decode("utf-8", "replace")
        tb = _TIME_BASE.search(log)
        if not tb:
            return set()
        num, den = int(tb.group(1)), int(tb.group(2))
        frames = []                     # (pts, file) in output order
        for i, m in enumerate(_SHOWINFO.finditer(log)):
            path = os.path.join(work, f"f{i:05d}.jpg")
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                frames.append((int(m.group(2)), path))
        for t, dst in items:
            want = _rescale_near(int(round(float(f"{t:.3f}") * 1e6)),
                                 num, den)
            pick = next(((pts, p) for pts, p in frames if pts >= want), None)
            # Only a frame inside the select's window is known to be the
            # FIRST at or after the time (every frame of the window was
            # passed); past it, frame_at decides.
            if pick is None or (pick[0] - want) * num >= .09 * den:
                continue
            try:
                shutil.copyfile(pick[1], dst)
                written.add(dst)
            except OSError:
                pass
        return written
    finally:
        shutil.rmtree(work, ignore_errors=True)


def duration_of(path):
    return probe(path)["duration"]


def probe_audio_duration(path):
    """Duration of an audio-only file (probe() requires a video stream)."""
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "csv=p=0", path], timeout=120)
    try:
        return round(float(out.strip()), 3)
    except (TypeError, ValueError):
        raise MediaError(f"Could not determine audio duration of {path}")


SOUND_PICTURE_W, SOUND_PICTURE_H, SOUND_PICTURE_FPS = 1080, 1920, 12


def give_sound_a_picture(src, dst, limit_s=None, cancelled_cb=None):
    """Make a sound-only upload a video: its own sound under a picture.

    A voice note or a music mix saved as .mp4 with no picture track was
    uploaded as a project's MAIN video (p6691, 8 Dec 2026: a WhatsApp voice
    note); every stage after the upload (proxy, filmstrip, shots, First cut,
    preview, export) is built on a picture, so the index failed three times
    and the customer left. The product now gives the sound a picture: the
    sound's own moving waveform, centred on a dark 9:16 frame, for the whole
    length of the sound, with the sound re-encoded as AAC. The editing agent
    covers it with footage, stock or graphics like any talking video, and
    nothing downstream needs a sound-only path. Returns the output's length.
    """
    w, h, fps = SOUND_PICTURE_W, SOUND_PICTURE_H, SOUND_PICTURE_FPS
    wave_h = h // 4
    graph = (
        f"[0:a]aformat=channel_layouts=mono,"
        f"showwaves=s={w}x{wave_h}:mode=cline:rate={fps}:"
        f"colors=0xEDEDED:scale=sqrt,format=yuva420p[wave];"
        f"color=c=0x101215:s={w}x{h}:r={fps}[bg];"
        f"[bg][wave]overlay=0:(H-h)/2:shortest=1,format=yuv420p[v]")
    duration = None
    try:
        duration = probe_audio_duration(src)
    except MediaError:
        pass
    if limit_s and duration:
        duration = min(duration, float(limit_s))
    cmd = (["ffmpeg", "-y", "-hide_banner", "-nostdin"]
           + input_args(src, limit_s)
           + ["-filter_complex", graph, "-map", "[v]", "-map", "0:a:0",
              "-c:v", "libx264", "-preset", "superfast", "-crf", "30",
              "-g", str(fps * 4), "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
              "-movflags", "+faststart", "-shortest",
              "-progress", "pipe:1", dst])
    run(cmd, expected_out_s=duration or None,
        progress_cb=(lambda _frac: None) if duration else None,
        cancelled_cb=cancelled_cb)
    return duration


def has_video_stream(path):
    """True if the file carries at least one real picture stream.

    A sound-only .mp4 (a music mix exported without picture) placed on the
    overlay track made every render's graph bind [idx:v] to nothing (p6336,
    27 Nov 2026). Cover art (an attached_pic) is not a picture track either.
    Permissive on probe failure: a flaky probe keeps today's behaviour."""
    try:
        out = run(["ffprobe", "-v", "error", "-select_streams", "v",
                   "-show_entries", "stream=index:stream_disposition=attached_pic",
                   "-of", "csv=p=0", path], timeout=60)
    except Exception:
        return True
    for line in str(out).splitlines():
        cells = [c.strip() for c in line.split(",") if c.strip()]
        if cells and (len(cells) < 2 or cells[1] != "1"):
            return True
    return False


def has_audio_stream(path):
    """True if the file carries at least one audio stream.

    Round 79L — a music item may point at a VIDEO container (a song dropped
    on the music lane arrives as the only file the user has, and ffmpeg
    reads its audio track natively). A file with NO audio stream would break
    the graph ([idx:a] does not exist), so the renderer asks first.
    Permissive on probe failure: a flaky probe must not silence a track that
    plays."""
    try:
        out = run(["ffprobe", "-v", "error", "-select_streams", "a",
                   "-show_entries", "stream=index", "-of", "csv=p=0",
                   path], timeout=60)
        return bool(str(out).strip())
    except Exception:
        return True

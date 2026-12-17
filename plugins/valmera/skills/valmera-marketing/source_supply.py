"""Marketing's own source supply: when no podcast source with captions is on this Mac, the run gets one itself.

9 Dec 2026: `market.py` stopped at once ("no source clip with captions under .tmp/valmera-podcast-shorts"). The pool was
only what a podcast run had left behind, and the podcast workflow now deletes its work folder and the disk janitor removes
old sources, so on any later day the pool is empty. A fix reaches the outcome: the run fetches ONE source and goes on.

How, in order (nothing here reads words to guess intent; a model chooses, the code measures):
  1. a model writes a few YouTube searches for a recent, high-interest, long interview (today's date and the delivered
     ledger's prompt are in front of it);
  2. yt-dlp lists what each search finds (title, channel, length, views), asked down the podcast workflow's own ladder
     of player clients, IPv4 included; structure only is filtered: a real id, a length a source can have, not in the
     delivered ledger (any workflow), not tried and failed in this call;
  3. a model ranks the list for what marketing needs (one speaker, sharp and well lit, a recent interview editors would
     know) and the best that opens is fetched through the podcast workflow's own fetch stage (`podcast.fetch`: the same
     ladder, the same captions call, the same disk check) into the cache below;
  4. the cache is kept small: CACHE_MAX_SOURCES sources and CACHE_MAX_BYTES, newest kept, so reruns never refetch and
     nothing piles up.

The cache lays each source out the way a podcast run does (`<id>/source/podcast.mp4`, `captions.en-orig.json3`), so
proof.sources() reads it exactly as it reads the podcast folders.
"""
import contextlib
import fcntl
import importlib.util
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
SKILLS = os.path.dirname(HERE)
PODCAST_PY = os.path.join(SKILLS, "valmera-podcast-shorts", "scripts", "podcast.py")
V = "/Users/masaoodi/Documents/Valmera"
VV = f"{V}/.valmera"
CACHE_ROOT = os.environ.get("WF2_SOURCE_CACHE", f"{VV}/workflow/marketing/source_cache")
CACHE_MAX_SOURCES = 6            # a batch of five films draws from five different sources (9 Dec: all five from one)
CACHE_MAX_BYTES = 8 << 30
MIN_BYTES = 50e6                  # proof.sources(): a smaller file is not a source film
LENGTH_S = (600, 9000)            # a source an interview can be cut from, and one that fits the disk
SEARCHES = 4
PER_SEARCH = 10
TRY_FETCH = 4                     # ranked sources opened in turn until one arrives whole


def _load_podcast():
    """The podcast workflow's module (its fetch stage), loaded without letting its folder or its module names shadow
    this folder's own (both have a run.py)."""
    path, mods = list(sys.path), set(sys.modules)
    had = "PODCAST_NO_REEXEC" in os.environ
    os.environ["PODCAST_NO_REEXEC"] = "1"
    try:
        spec = importlib.util.spec_from_file_location("_wf2_podcast_fetch", PODCAST_PY)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    finally:
        if not had:
            os.environ.pop("PODCAST_NO_REEXEC", None)
        sys.path[:] = path
        for k in [k for k in sys.modules if k not in mods]:
            del sys.modules[k]


class FetchRun:
    """What podcast.fetch/ladder ask of a run: a link, a work folder, a state dict, a log."""

    def __init__(self, link, work, vid, log=print):
        self.link, self.work, self._log = link, work, log
        self.state = dict(video_id=vid)

    def p(self, *parts):
        return os.path.join(self.work, *parts)

    def save(self):
        pass

    def log(self, msg):
        self._log(f"source supply: {msg}")


def _size(path):
    total = 0
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(dp, f))
    return total


def prune(root=None, keep_dir=None, max_sources=None, max_bytes=None):
    """Hold the cache to its bound: newest first, the one just fetched always kept. Returns the folders removed."""
    root = root or CACHE_ROOT
    max_sources = CACHE_MAX_SOURCES if max_sources is None else max_sources
    max_bytes = CACHE_MAX_BYTES if max_bytes is None else max_bytes
    if not os.path.isdir(root):
        return []
    dirs = [os.path.join(root, d) for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
    dirs.sort(key=lambda d: (d != keep_dir, -os.path.getmtime(d)))
    kept, total, gone = 0, 0, []
    for d in dirs:
        sz = _size(d)
        if d != keep_dir and (kept >= max_sources or total + sz > max_bytes):
            shutil.rmtree(d, ignore_errors=True)
            gone.append(d)
        else:
            kept += 1
            total += sz
    return gone


@contextlib.contextmanager
def _lock(root):
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _json_lines(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                yield json.loads(line)


def search(P, queries, log=print):
    """[{id, title, channel, seconds, views}] the searches find, by yt-dlp's flat listing down the podcast ladder."""
    found, seen = [], set()
    for q in queries:
        run = FetchRun("", CACHE_ROOT, "search", log)
        try:
            r = P.ladder(run, ["--flat-playlist", "--dump-json", f"ytsearch{PER_SEARCH}:{q}"],
                         lambda r: r.returncode == 0 and r.stdout.strip().startswith("{"), timeout=300, what="search")
        except RuntimeError as e:
            log(f"source supply: search {q!r} found nothing ({str(e)[:160]})")
            continue
        for j in _json_lines(r.stdout):
            vid = str(j.get("id") or "")
            if len(vid) != 11 or vid in seen:
                continue
            seen.add(vid)
            found.append(dict(id=vid, title=str(j.get("title") or "")[:160], channel=str(j.get("channel") or j.get("uploader") or "")[:80],
                              seconds=j.get("duration"), views=j.get("view_count"), uploaded=j.get("upload_date")))
    return found


def open_candidates(found, delivered_has, tried=()):
    """Structure only: a length a source can have, not delivered by any workflow, not already tried."""
    out = []
    for c in found:
        s = c.get("seconds")
        if not isinstance(s, (int, float)) or not LENGTH_S[0] <= s <= LENGTH_S[1]:
            continue
        if c["id"] in tried or delivered_has(c["id"]):
            continue
        out.append(c)
    return out


def _ensure_captions_name(src_dir):
    """proof.sources() reads captions.en-orig.json3; the platform may only have plain English."""
    want = os.path.join(src_dir, "captions.en-orig.json3")
    if os.path.exists(want):
        return want
    got = sorted(f for f in os.listdir(src_dir) if f.endswith(".json3"))
    if not got:
        return None
    os.replace(os.path.join(src_dir, got[0]), want)
    return want


def fetch_one(P, vid, root, log=print):
    """Fetch one video through the podcast workflow's fetch stage into root/<id>/source. Returns the source dict or
    None (the folder is removed when it did not arrive whole)."""
    work = os.path.join(root, vid)
    run = FetchRun(f"https://www.youtube.com/watch?v={vid}", work, vid, log)
    try:
        got = P.fetch(run)
        src_dir = run.p("source")
        cap = _ensure_captions_name(src_dir) if got.get("captions") else None
        video = got["video"]
        if not cap or os.path.getsize(video) <= MIN_BYTES:
            raise RuntimeError("no captions or a picture too small to market with")
        if os.path.dirname(os.path.abspath(video)) != os.path.abspath(src_dir):    # an earlier copy used in place
            raise RuntimeError("the source is an earlier run's own copy")
        return dict(id=vid, file=video, captions=cap)
    except (RuntimeError, OSError, KeyError) as e:
        log(f"source supply: {vid} did not arrive ({str(e)[:200]})")
        shutil.rmtree(work, ignore_errors=True)
        return None


SYSTEM_QUERIES = (
    "You find a source film for Valmera's marketing workflow. Valmera (valmera.io) is an AI video editor. The marketing films "
    "cut a 25-45 s window out of ONE long interview and show Valmera editing it, so the source must be a recent, widely "
    "watched long-form interview or conversation that people are talking about now: one or two speakers on camera, a sharp "
    "well-lit picture, clear speech, no burned-in captions or timecodes. Write YouTube search queries that surface such "
    "videos. Spread them: different topics, different channels, nothing a creator would need a licence to show.")

SYSTEM_RANK = (
    "You choose the source film for Valmera's marketing workflow from a list of YouTube search results. Pick the recent, "
    "high-interest long interview where one person talks on camera at length, clear and well lit, from a channel that "
    "publishes the full conversation itself (not a reaction, a clip compilation, a re-upload or a livestream chat). "
    "Never one the delivered ledger lists. Return the best first.")


def supply(ask, delivered_has, delivered_prompt="", today=None, log=print, root=None, P=None, fresh=False):
    """One source, fetched and cached. ask(system, content, what=...) -> (json, usage) is the workflow's model call;
    delivered_has(video_id) says a workflow already delivered it (or the batch already has it). `fresh`: fetch a new
    source even when the cache has one (a batch drawing its films from different sources). Raises only when every
    route has been tried."""
    root = root or CACHE_ROOT
    today = today or time.strftime("%d %B %Y")
    P = P or _load_podcast()
    with _lock(root):
        have = cached(root)
        if have and not fresh:
            return have[0]
        got, _ = ask(SYSTEM_QUERIES,
                     f"Today is {today}.\n{delivered_prompt}\nReturn JSON only: {{\"queries\": [{SEARCHES} search strings]}}.",
                     what="find source searches", effort="low", max_tokens=2000)
        queries = [str(q)[:120] for q in (got.get("queries") if isinstance(got, dict) else got) or [] if str(q).strip()][:SEARCHES]
        if not queries:
            raise RuntimeError("the source supply's model call returned no searches")
        tried = set()
        for rnd in range(2):
            found = open_candidates(search(P, queries, log), delivered_has, tried)
            if not found:
                break
            rank, _ = ask(SYSTEM_RANK, f"Today is {today}.\n{delivered_prompt}\n# Search results\n{json.dumps(found, ensure_ascii=False)}\n"
                          f"Return JSON only: {{\"ranked\": [up to {TRY_FETCH} video ids, best first], \"why\": one line}}.",
                          what="choose source", effort="medium", max_tokens=3000)
            ids = [i for i in (rank.get("ranked") if isinstance(rank, dict) else rank) or [] if i in {c["id"] for c in found}]
            ids += [c["id"] for c in found if c["id"] not in ids]            # a list the model left short still gets opened
            for vid in ids[:TRY_FETCH]:
                tried.add(vid)
                src = fetch_one(P, vid, root, log)
                if src:
                    prune(root, keep_dir=os.path.join(root, vid))
                    return src
        raise RuntimeError("no source could be fetched for marketing (searched, ranked and tried the top results)")


def cached(root=None):
    """The sources already in the cache (same layout as the podcast folders), newest first."""
    root = root or CACHE_ROOT
    out = []
    for d in sorted((d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))) if os.path.isdir(root) else [],
                    key=lambda d: -os.path.getmtime(os.path.join(root, d))):
        s = os.path.join(root, d, "source")
        v, c = os.path.join(s, "podcast.mp4"), os.path.join(s, "captions.en-orig.json3")
        if os.path.exists(v) and os.path.getsize(v) > MIN_BYTES and os.path.exists(c):
            out.append(dict(id=d, file=v, captions=c))
    return out


def source_credit(src):
    """The source recording's credit from its file ({file, t0, t1}): channel, title, URL (the platform's info.json beside
    the file, else the video id in its path) and the stretch used. SOURCES.md always names it (9 Dec 2026: the five
    films' SOURCES.md never said they were cut from The Diary Of A CEO's Neil deGrasse Tyson interview)."""
    src = src or {}
    path = str(src.get("file") or "")
    d = os.path.dirname(path)
    info = {}
    with contextlib.suppress(OSError, ValueError):
        info = json.load(open(os.path.join(d, "info.json")))
    vid = info.get("id") or next((p for part in path.split(os.sep) for p in part.split("-") if len(p) == 11
                                  and all(ch.isalnum() or ch in "_-" for ch in p)), None)
    url = info.get("webpage_url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
    return dict(id=vid, channel=info.get("channel") or info.get("uploader"), title=info.get("title"), url=url,
                uploaded=info.get("upload_date"), t0=src.get("t0"), t1=src.get("t1"))


def _clock(s):
    s = int(round(float(s)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def source_line(credit):
    """One line for SOURCES.md: who, what, where, and the stretch used."""
    c = credit or {}
    who = c.get("channel") or "the channel that published it"
    what = f"\"{c['title']}\"" if c.get("title") else (f"video {c['id']}" if c.get("id") else "the source recording")
    stretch = ""
    if c.get("t0") is not None and c.get("t1") is not None:
        stretch = f", the stretch {_clock(c['t0'])}-{_clock(c['t1'])} ({float(c['t0']):.1f}-{float(c['t1']):.1f} s)"
    return f"- {who}, {what}: {c.get('url') or 'link not recorded'}{stretch}"

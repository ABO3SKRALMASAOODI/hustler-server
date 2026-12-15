"""Stock b-roll: search a library, pull the right file, hand back an asset.

The agent can already cut, caption and grade what the user uploaded. What it
could not do is ADD footage the user does not have — "show a shot of a busy
city" needed a clip from somewhere. This module is that somewhere.

Three providers, searched together:

  Pexels    (PEXELS_API_KEY)  — video + photo, the better-curated library
  Pixabay   (PIXABAY_API_KEY) — video + photo, the fallback library
  Openverse (anonymous/auth)  — PHOTO ONLY, and a different kind of photo:
            Wikimedia Commons / Flickr / museum collections, which is where
            pictures of REAL subjects live — a named person, a company, a
            rocket on its pad. Stock libraries answer "a busy city";
            Openverse answers "Elon Musk". A customer's video may be a
            business's, so only commercial-use licences that allow edits
            pass (music_rights.commercial_ok), with the credit stated per
            hit, and Commons' files pass broll_source.drop_ai_made. Real
            topical VIDEO is find_footage's job (the web's video search),
            not a stock library's.

Design notes that matter for quality, because "a stock clip appeared" and "the
RIGHT stock clip appeared, at the right size" are very different products:

* ORIENTATION IS DERIVED, NOT GUESSED. The project's own output aspect picks
  portrait/landscape/square, so a 9:16 edit never gets a letterboxed 16:9
  b-roll dropped into it.
* THE FILE VARIANT IS CHOSEN, NOT DEFAULTED. Providers return every rendition
  from 360p to 4K under one result. We take the SMALLEST rendition that still
  covers the output frame. Taking the largest would burn the worker's disk and
  minutes of download for pixels the render throws away; taking the default
  would upscale.
* FAILURE IS HONEST. No key -> the capability reports itself off rather than
  returning nothing and letting the agent invent a clip. No results -> says so.
  Both are shapes the agent is otherwise tempted to paper over.

Downloads go through net_fetch, so the SSRF policy, the byte cap and the
wall-clock deadline documented there apply unchanged — a provider CDN is not
more trusted than any other host.
"""

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import config
import net_fetch

PEXELS_KEY = os.getenv("PEXELS_API_KEY", "").strip()
PIXABAY_KEY = os.getenv("PIXABAY_API_KEY", "").strip()

PEXELS_VIDEO_API = "https://api.pexels.com/videos/search"
PEXELS_PHOTO_API = "https://api.pexels.com/v1/search"
PIXABAY_API = "https://pixabay.com/api/"
PIXABAY_VIDEO_API = "https://pixabay.com/api/videos/"
OPENVERSE_IMAGE_API = "https://api.openverse.org/v1/images/"

API_TIMEOUT_S = float(os.getenv("STOCK_API_TIMEOUT_S", "12"))
DOWNLOAD_TIMEOUT_S = float(os.getenv("STOCK_DOWNLOAD_TIMEOUT_S", "90"))
# One stock download ends inside this budget: the pick, its one repeat after a
# broken transfer, and the smaller renditions after it. Each rendition gets at
# most DOWNLOAD_TIMEOUT_S of it, shared with its own repeat (a fresh 90 s per
# repeat let one download run about 12 minutes inside a 420 s turn).
DOWNLOAD_BUDGET_S = float(os.getenv("STOCK_DOWNLOAD_BUDGET_S",
                                    str(3 * DOWNLOAD_TIMEOUT_S)))
MAX_VIDEO_BYTES = int(os.getenv("STOCK_MAX_VIDEO_BYTES", str(90 * 1024 * 1024)))
MAX_PHOTO_BYTES = int(os.getenv("STOCK_MAX_PHOTO_BYTES", str(15 * 1024 * 1024)))

# A search result set the model can actually reason about. More than this and
# the tool result becomes a wall of near-identical clips that costs tokens and
# buys no better a choice.
MAX_RESULTS = 8
# The most one search returns when the caller asks for more (15 Dec, p6721 #1619: a request for 20 was
# clamped to 8 and the reply never said so). Pexels pages hold 80 and Pixabay 200, so a library is never the
# limit; past this a result list stops being something anyone reads.
MAX_ASKED = int(os.getenv("STOCK_MAX_ASKED", "30"))
# What a search could not find, by query (folded), for the tool's reply: a subject no checked picture showed,
# a kind the named route had none of.
LAST_NOTES = {}

KIND_VIDEO = "video"
KIND_PHOTO = "photo"


class StockError(Exception):
    """Anything the user should be told about in a plain sentence."""


def _openverse_search(query, kind, orientation, count):
    """The keyless topical-photo lane. Videos are not Openverse's medium —
    a video query returns [] here and the honest no-video-provider error
    happens in search()."""
    if kind != KIND_PHOTO:
        return []
    from music_rights import commercial_ok
    from music_search import _license_note, _openverse_get_json
    # Ask Openverse for production-sized originals up front. Relevance-only
    # search can otherwise lead with a perfectly topical 333px Flickr image;
    # it passes validation but visibly falls apart on a 1080x1920 canvas.
    # Pull a wider slate because licensing and dead-link checks may remove
    # several candidates before the editor sees the contact sheet.
    params = {"q": query, "license_type": "commercial,modification",
              "size": "large", "mature": "false", "filter_dead": "true",
              "unstable__authority": "true",
              "page_size": max(12, count * 3)}
    aspect = {"portrait": "tall", "landscape": "wide",
              "square": "square"}.get(orientation)
    if aspect:
        params["aspect_ratio"] = aspect
    data = _openverse_get_json(OPENVERSE_IMAGE_API, params=params)
    out = []
    for p in (data.get("results") or []):
        if not commercial_ok(p.get("license")):
            continue
        url = p.get("url")
        if not url:
            continue
        lic = "-".join(x for x in (p.get("license"),
                                   p.get("license_version")) if x)
        creator = (p.get("creator") or "").strip() or None
        src = (p.get("source") or p.get("provider") or "").strip()
        title = (p.get("title") or "").strip() or None
        out.append({
            "provider": "openverse", "kind": KIND_PHOTO,
            "id": f"openverse:photo:{p.get('id')}",
            "width": p.get("width"), "height": p.get("height"),
            "duration_s": None,
            "description": (f"{title} [{src}]" if title and src
                            else title or src or None),
            "credit": creator,
            "license": lic,
            "license_note": _license_note(lic, creator),
            "page_url": p.get("foreign_landing_url"),
            "_url": url,
            "_thumb": p.get("thumbnail") or url,
            "_origin": src or None,
            "_categories": ", ".join(
                str(t.get("name")) for t in p.get("tags") or []
                if isinstance(t, dict))[:300] or None,
        })
    return out


def available():
    """Photos are always available (Openverse is keyless); VIDEO stock still
    needs a keyed library — search() says so honestly per call."""
    return bool(config.STOCK_SEARCH_ENABLED)


def video_available():
    return available() and bool(PEXELS_KEY or PIXABAY_KEY)


def _quality_score(item, query, orientation):
    """Provider-neutral score for professional, usable B-roll candidates."""
    qwords = {w for w in re.findall(r"[a-z0-9]+", (query or "").lower())
              if len(w) > 2}
    desc = (item.get("description") or "").lower()
    score = 2.5 * sum(1 for w in qwords if w in desc)
    try:
        w, h = float(item.get("width") or 0), float(item.get("height") or 0)
    except (TypeError, ValueError):
        w = h = 0
    if w and h:
        score += min(5.0, (w * h) / (1920 * 1080) * 2.0)
        if orientation == orientation_for(w, h):
            score += 3.0
    dur = item.get("duration_s")
    try:
        dur = float(dur or 0)
    except (TypeError, ValueError):
        dur = 0
    if item.get("kind") == KIND_VIDEO and dur:
        score += 3.0 if 4 <= dur <= 25 else 1.0 if dur <= 45 else -2.0
    # These titles frequently signal wallpaper/SEO filler rather than a shot
    # with a clear subject and editorial purpose.
    score -= 2.5 * sum(1 for term in
                       ("background", "wallpaper", "loop", "abstract",
                        "compilation", "template") if term in desc)
    return score


def _diverse_rank(provider_hits, query, orientation, count):
    """Quality-sort within each library, then interleave the libraries.

    Returning the first non-empty provider made every result grid Pexels when
    that key existed — exactly the homogeneous stock look users recognize.
    Interleaving preserves quality while guaranteeing the sighted agent sees
    genuinely different libraries before choosing by thumbnail.
    """
    buckets = {}
    for name, hits in provider_hits:
        ranked = sorted(hits, key=lambda h: (
            -_quality_score(h, query, orientation),
            str(h.get("id") or "")))
        if ranked:
            buckets[name] = ranked
    out = []
    while buckets and len(out) < count:
        # The provider whose current best is strongest leads this round; each
        # other live provider still contributes one before anyone gets two.
        order = sorted(buckets, key=lambda name: (
            -_quality_score(buckets[name][0], query, orientation), name))
        for name in order:
            if len(out) >= count:
                break
            out.append(buckets[name].pop(0))
            if not buckets[name]:
                del buckets[name]
    return out


def providers():
    out = [n for n, k in (("pexels", PEXELS_KEY),
                          ("pixabay", PIXABAY_KEY)) if k]
    out.append("openverse")
    return out


def orientation_for(width, height):
    """The project's output frame -> the orientation to search for."""
    try:
        w, h = float(width or 0), float(height or 0)
    except (TypeError, ValueError):
        return "landscape"
    if w <= 0 or h <= 0:
        return "landscape"
    r = w / h
    if r < 0.95:
        return "portrait"
    if r > 1.05:
        return "landscape"
    return "square"


def _pick_video_file(files, want_w, want_h):
    """Smallest rendition that still covers the output frame.

    Providers hand back everything from 360p to 4K. Covering the frame is what
    stops an upscale; picking the SMALLEST that covers is what stops a 4K
    download for a 1080p timeline. If nothing covers (rare, tiny sources), the
    largest available is the closest we can get and is used instead.
    """
    usable = [f for f in files
              if f.get("link") and (f.get("width") or 0) > 0
              and str(f.get("file_type", "video/mp4")).startswith("video")]
    if not usable:
        return None
    usable.sort(key=lambda f: (f.get("width", 0), f.get("height", 0)))
    for f in usable:
        if f.get("width", 0) >= want_w and f.get("height", 0) >= want_h:
            return f
    return usable[-1]


# ── Pexels ───────────────────────────────────────────────────────────────

def _page_title(url):
    """The creator's own title, as Pexels spells it in the page address
    (https://www.pexels.com/video/a-boy-sitting-in-the-classroom-5897642/ ->
    "A boy sitting in the classroom"). Pexels videos carry no alt text, so
    this is the library's only words about the clip (ticket #1278: MCP video
    results came back "(no description)"). None for a bare id page."""
    path = str(url or "").split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    words = [w for w in path.split("-") if w]
    if words and words[-1].isdigit():
        words = words[:-1]
    if len(words) < 2:
        return None
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def _pexels_search(query, kind, orientation, count):
    url = PEXELS_VIDEO_API if kind == KIND_VIDEO else PEXELS_PHOTO_API
    params = {"query": query, "per_page": count}
    if orientation in ("landscape", "portrait", "square"):
        params["orientation"] = orientation
    data = net_fetch.get_json(
        url, params=params, timeout_s=API_TIMEOUT_S,
        allowed_hosts=["api.pexels.com"],
        headers={"Authorization": PEXELS_KEY})

    out = []
    if kind == KIND_VIDEO:
        for v in (data.get("videos") or []):
            out.append({
                "provider": "pexels", "kind": KIND_VIDEO,
                "id": f"pexels:video:{v.get('id')}",
                "width": v.get("width"), "height": v.get("height"),
                "duration_s": v.get("duration"),
                "description": (v.get("alt") or "").strip() or None,
                "title": _page_title(v.get("url")),
                "credit": ((v.get("user") or {}).get("name") or "").strip() or None,
                "page_url": v.get("url"),
                "_files": v.get("video_files") or [],
                "_thumb": v.get("image"),
            })
    else:
        for p in (data.get("photos") or []):
            src = p.get("src") or {}
            out.append({
                "provider": "pexels", "kind": KIND_PHOTO,
                "id": f"pexels:photo:{p.get('id')}",
                "width": p.get("width"), "height": p.get("height"),
                "duration_s": None,
                "description": (p.get("alt") or "").strip() or None,
                "title": _page_title(p.get("url")),
                "credit": (p.get("photographer") or "").strip() or None,
                "page_url": p.get("url"),
                "_url": src.get("large2x") or src.get("original") or src.get("large"),
                "_thumb": src.get("medium") or src.get("small"),
            })
    return out


# ── Pixabay ──────────────────────────────────────────────────────────────

def _pixabay_search(query, kind, orientation, count):
    url = PIXABAY_VIDEO_API if kind == KIND_VIDEO else PIXABAY_API
    params = {"key": PIXABAY_KEY, "q": query, "per_page": max(3, count),
              "safesearch": "true"}
    if kind == KIND_PHOTO:
        params["image_type"] = "photo"
        if orientation == "portrait":
            params["orientation"] = "vertical"
        elif orientation == "landscape":
            params["orientation"] = "horizontal"
    data = net_fetch.get_json(url, params=params, timeout_s=API_TIMEOUT_S,
                              allowed_hosts=["pixabay.com"])

    out = []
    for h in (data.get("hits") or []):
        tags = (h.get("tags") or "").strip() or None
        credit = (h.get("user") or "").strip() or None
        if kind == KIND_VIDEO:
            vids = h.get("videos") or {}
            # Normalise Pixabay's named sizes into the same shape Pexels uses,
            # so _pick_video_file is the ONE renditions rule for both.
            files = [{"link": v.get("url"), "width": v.get("width"),
                      "height": v.get("height"), "file_type": "video/mp4"}
                     for v in vids.values() if isinstance(v, dict) and v.get("url")]
            if not files:
                continue
            biggest = max(files, key=lambda f: f.get("width") or 0)
            out.append({
                "provider": "pixabay", "kind": KIND_VIDEO,
                "id": f"pixabay:video:{h.get('id')}",
                "width": biggest.get("width"), "height": biggest.get("height"),
                "duration_s": h.get("duration"),
                "description": tags, "credit": credit,
                "page_url": h.get("pageURL"), "_files": files,
            })
        else:
            link = h.get("largeImageURL") or h.get("webformatURL")
            if not link:
                continue
            out.append({
                "provider": "pixabay", "kind": KIND_PHOTO,
                "id": f"pixabay:photo:{h.get('id')}",
                "width": h.get("imageWidth"), "height": h.get("imageHeight"),
                "duration_s": None, "description": tags, "credit": credit,
                "page_url": h.get("pageURL"), "_url": link,
                "_thumb": h.get("webformatURL") or h.get("previewURL"),
            })
    return out


# ── public API ───────────────────────────────────────────────────────────

def search(query, kind=KIND_VIDEO, orientation=None, count=MAX_RESULTS):
    """Search the configured providers. Returns [] when nothing matched.

    Every configured provider is searched in parallel. Results are quality-
    scored within each library and interleaved across libraries so the agent's
    visual contact sheet is not a wall of one provider's house style.
    """
    if not available():
        raise StockError("stock search is disabled on this deployment")
    query = (query or "").strip()
    if not query:
        raise StockError("a search query is required")
    count = max(1, min(int(count or MAX_RESULTS), MAX_ASKED))
    LAST_NOTES.pop(query.casefold(), None)
    if kind not in (KIND_VIDEO, KIND_PHOTO):
        raise StockError(f"unknown stock kind '{kind}'")
    if kind == KIND_VIDEO and not video_available():
        raise StockError(
            "no VIDEO stock library is configured — photos work "
            "(kind='photo'), and for real topical footage find_footage "
            "searches the web's video")

    lanes = [(n, f) for n, f, key in
             (("pexels", _pexels_search, PEXELS_KEY),
              ("pixabay", _pixabay_search, PIXABAY_KEY)) if key]
    if kind == KIND_PHOTO:
        lanes.append(("openverse", _openverse_search))
    errors, got = [], {}
    with ThreadPoolExecutor(max_workers=max(1, len(lanes)) + 1) as pool:
        named_f = None
        if NAMED_ROUTE:
            import broll_source
            named_f = pool.submit(broll_source.carried(_named_subjects), query)
        futures = {pool.submit(fn, query, kind, orientation, count): name
                   for name, fn in lanes}
        for future in as_completed(futures):
            name = futures[future]
            try:
                got[name] = future.result()
            except Exception as e:
                # One provider being down must not take the capability with it.
                errors.append(f"{name}: {str(e)[:120]}")
        subjects = named_f.result() if named_f is not None else []
    if subjects:
        # The words name a real person, place, brand or event: no library
        # lookalike stands in for it. Every candidate, the stock hits
        # included, faces one check that it shows the subject.
        try:
            return _named_hits(subjects, kind, count,
                               [h for name, _fn in lanes
                                for h in got.get(name) or []], query=query)
        except NamedNotFound as e:
            made = _designed_for(query, orientation)
            if not made:
                raise
            # no real picture of it passed: what the words themselves hold,
            # drawn, and the honest sentence beside it
            for h in made:
                h["description"] += f" (made in place of a photo: {e})"
            return made
    if got.get("openverse"):
        import broll_source
        # A photo search the caller picks from: an unread Commons picture is
        # kept, marked unverified, never dropped as if the library had none
        # (ticket #1278); an AI-made verdict still removes it.
        got["openverse"], note = broll_source.drop_ai_made(got["openverse"],
                                                           keep_unread=True)
        if note:
            errors.append(f"openverse: {note}")
    provider_hits = [(name, got.get(name) or []) for name, _fn in lanes]
    if any(hits for _name, hits in provider_hits):
        return _diverse_rank(provider_hits, query, orientation, count)
    if errors and len(errors) == len(lanes):
        raise StockError("; ".join(errors))
    return []


NAMED_ROUTE = os.getenv("STOCK_NAMED_ROUTE", "1").strip() != "0"
LAST_NAMED = {}     # query, folded -> the named route's last report


class NamedNotFound(StockError):
    """The words name a real subject and no picture passed the check that
    it shows it. The message is the sentence to tell the customer.

    ``retryable`` is True only when a library or the check itself did not
    answer; an answered check that kept nothing is a result, not a failure
    (ticket #1108: "Windows XP" was told "Stock search failed")."""

    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = bool(retryable)


def _named_subjects(query):
    """The real subjects the query names, by a model. [] on no answer: the
    search then runs as a plain library search, as before the route."""
    import broll_source
    try:
        return broll_source.name_subjects(query)[0]
    except Exception as e:  # noqa: BLE001 — no naming, no named route
        print(f"[stock] naming: {str(e)[:120]}", flush=True)
        return []


def _named_hits(subjects, kind, count, also, query=""):
    """Checked pictures of every named subject, best first, of the kind asked; NamedNotFound
    with the honest sentence when none passed. What one subject or the asked kind lacked while
    others were found is kept in LAST_NOTES for the reply (15 Dec, p6798 #3139: kind='video'
    returned photos, and a subject nobody found went unsaid)."""
    import broll_source
    out, says, unanswered = [], [], False
    other_kind = 0
    for sub in subjects[:2]:
        kept, rep = broll_source.find_named(sub, kind, count, also=also)
        LAST_NAMED[sub["name"].casefold()] = rep
        same = [h for h in kept if (h.get("kind") or kind) == kind]
        other_kind += len(kept) - len(same)
        if kept and not same:
            says.append(f"No checked {kind} of {sub['name']} was found; {len(kept)} checked "
                        f"{'photo' if kind == KIND_VIDEO else 'video'}(s) of it exist "
                        f"(search again with kind='{'photo' if kind == KIND_VIDEO else 'video'}').")
        out.extend(same)
        if rep.get("say"):
            says.append(rep["say"])
        # a check that did not answer, or no candidate while a library
        # erred, may go differently next time; a check that answered "no"
        # will not
        unanswered = unanswered or bool(rep.get("check_error")) or bool(
            not rep.get("candidates") and rep.get("errors"))
    if not out:
        raise NamedNotFound(" ".join(says) or "no checked picture was found",
                            retryable=unanswered)
    if says and query:
        LAST_NOTES[query.casefold()] = " ".join(says)
    seen, uniq = set(), []
    for h in out:
        if h["id"] not in seen:
            seen.add(h["id"])
            uniq.append(h)
    return uniq[:count]


def _designed_for(query, orientation):
    """A designed picture of what the typed words hold (a figure, two
    sides, steps, dates), when they hold one. [] otherwise or on no answer."""
    import broll_source
    try:
        got, _usd = broll_source.read_moments([query])
    except Exception as e:  # noqa: BLE001 — no reading, no design
        print(f"[stock] design: {str(e)[:120]}", flush=True)
        return []
    spec = got[0].get("design") if got else None
    return [broll_source.designed_hit(spec, orientation or "portrait")] \
        if spec else []


def resolve(item, want_w, want_h):
    """(download_url, max_bytes) for the rendition that fits this frame."""
    if item.get("kind") == KIND_PHOTO:
        if not item.get("_url"):
            raise StockError("that result has no downloadable image")
        return item["_url"], MAX_PHOTO_BYTES
    f = _pick_video_file(item.get("_files") or [], want_w, want_h)
    if not f:
        raise StockError("that result has no downloadable video file")
    item["picked_width"] = f.get("width")
    item["picked_height"] = f.get("height")
    # The HD transfer budget scales with the pixels the final actually uses.
    scale = max(1.0, min(want_w * want_h, 3840 * 2160) / (1920 * 1080))
    return f["link"], int(MAX_VIDEO_BYTES * scale)


# A smaller rendition stands in only while it stays sharp in the frame: its
# short side at least this share of the frame's short side, and never a
# stricter floor than the 720 lines every frame accepted before. A 640x360
# file cover-cropped into 1080x1920 is a 5x upscale; the agent's next
# candidate is a better shot than that.
FALLBACK_SHORT_SIDE_SHARE = 0.6
FALLBACK_SHORT_SIDE_FLOOR = 720


def _gives_way(exc):
    """Over the byte cap or out of time: the same transfer would fail the
    same way, a smaller rendition of the same shot may not."""
    return isinstance(exc, (net_fetch.TooLarge, net_fetch.TimeLimit))


def _smaller_renditions(files, picked_w, picked_h, want_w=0, want_h=0):
    """Usable renditions smaller than the pick, largest first, down to the
    frame's sharpness floor."""
    frame = min(want_w or 0, want_h or 0)
    floor = min(FALLBACK_SHORT_SIDE_FLOOR, FALLBACK_SHORT_SIDE_SHARE * frame) \
        if frame > 0 else FALLBACK_SHORT_SIDE_FLOOR
    usable = [f for f in files
              if f.get("link") and (f.get("width") or 0) > 0
              and str(f.get("file_type", "video/mp4")).startswith("video")
              and min(f.get("width") or 0, f.get("height") or 0) >= floor
              and (f.get("width") or 0) * (f.get("height") or 0)
              < (picked_w or 0) * (picked_h or 0)]
    return sorted(usable, key=lambda f: -(f["width"] * f["height"]))


# Less time than this left is no transfer at all.
_MIN_TRANSFER_S = 1.0


def _answered(exc):
    """The server answered for this link (a dead link: 403, 404, 410): asking
    the same link again gets the same answer."""
    status = getattr(exc, "status", None) or 0
    return 400 <= status < 500 and status not in (408, 425, 429)


def _fetch_rendition(url, path, cap, deadline):
    """One rendition at the frame's byte budget, in its own window: at most
    DOWNLOAD_TIMEOUT_S, never past the download's deadline. A transfer that
    broke off (a reset, an unreachable edge, a 5xx) is fetched once more on
    the window's time left: only this GET is repeated, before assets or edit
    versions are written."""
    window = min(deadline, time.monotonic() + DOWNLOAD_TIMEOUT_S)
    try:
        return net_fetch.download(url, path, max_bytes=cap,
                                  timeout_s=window - time.monotonic())
    except net_fetch.PolicyError:
        raise
    except net_fetch.FetchError as exc:
        left = window - time.monotonic()
        if _gives_way(exc) or _answered(exc) or left < _MIN_TRANSFER_S:
            raise
        return net_fetch.download(url, path, max_bytes=cap, timeout_s=left)


def download(item, out_path, want_w, want_h):
    """Fetch the chosen rendition to out_path. Returns the item, annotated.
    A designed picture is drawn from its spec here, on whichever worker
    acquires it: it has no URL and needs none."""
    import broll_source
    if item.get("provider") == broll_source.DESIGNED:
        broll_source.draw_designed(item, out_path, want_w, want_h)
        item["source_url"] = "designed"
        return item
    if item.get("provider") == "footage":      # worker/footage: the cut clip, or its section cut again
        import footage.seam
        return footage.seam.acquire(item, out_path, want_w, want_h)
    if item.get("kind") == KIND_VIDEO:
        from export_context import rendition_size
        want_w, want_h = rendition_size() or (want_w, want_h)
    url, cap = resolve(item, want_w, want_h)
    deadline = time.monotonic() + DOWNLOAD_BUDGET_S
    try:
        # The pick first, at the budget its delivery size earns (4K: 4x).
        _fetch_rendition(url, out_path, cap, deadline)
    except net_fetch.PolicyError:
        raise
    except net_fetch.FetchError as exc:
        # The smallest rendition that COVERS a 9:16 frame is 4K for a
        # landscape clip, often over the byte cap: the owner's Zuckerberg run
        # (14 Oct, project 3639) lost two picks at 234 and 157 MB. A slow
        # CDN runs a big file out of time the same way, an edge that resets
        # long transfers breaks it twice, and one rendition's link can be
        # dead. A smaller rendition (a slight upscale under a cover crop)
        # beats no shot, and one that fails moves on to the next.
        if item.get("kind") != KIND_VIDEO:
            raise
        got = None
        for f in _smaller_renditions(item.get("_files") or [],
                                     item.get("picked_width"),
                                     item.get("picked_height"),
                                     want_w, want_h):
            if deadline - time.monotonic() < _MIN_TRANSFER_S:
                break
            try:
                _fetch_rendition(f["link"], out_path, cap, deadline)
            except net_fetch.PolicyError:
                raise
            except net_fetch.FetchError as again:
                print(f"[stock] {f.get('width')}x{f.get('height')} rendition "
                      f"failed too: {str(again)[:120]}", flush=True)
                continue
            got = f
            break
        if got is None:
            raise exc
        item["picked_width"], item["picked_height"] = got.get("width"), got.get("height")
        url = got["link"]
    if item.get("kind") == KIND_PHOTO:
        # Wave 4 (4C, JRE defect 29): a "photo" link can serve a web page
        # (a login wall, a landing page); judge the bytes, never the name
        import broll_source
        if broll_source.image_kind(out_path) is None:
            raise StockError("that result served a web page, not an image")
    item["source_url"] = url
    return item


def summarize(items):
    """One compact line per hit for the agent to choose from."""
    lines = []
    for i in items:
        bits = []
        if i.get("width") and i.get("height"):
            bits.append(f"{i['width']}x{i['height']}")
        if i.get("duration_s"):
            bits.append(f"source 0-{float(i['duration_s']):g}s; select source_start_s and duration_s")
        if i.get("credit"):
            bits.append(f"by {i['credit']}")
        # The Openverse lane carries a real license obligation per hit —
        # the line the agent reads must say it (the music_search contract).
        if i.get("license_note"):
            bits.append(i["license_note"])
        if i.get("time_range"):
            bits.append(f"original source window {i['time_range']}")
        if i.get("description_basis"):
            bits.append(i["description_basis"])
        if i.get("undescribed"):
            # Ticket #1278: no model could look at it. The library's own words and links are
            # all that is known: given as theirs, never as a description of the picture.
            own = [f"title {str(i['title'])[:90]!r}" if i.get("title") else "",
                   f"library tags {str(i['tags'])[:90]!r}" if i.get("tags") else "",
                   f"page {i['page_url']}" if i.get("page_url") else "",
                   f"thumbnail {i['_thumb']}" if i.get("_thumb") else ""]
            bits.extend(b for b in own if b)
        desc = i.get("description") or "Visual evidence unavailable; inspect before placement"
        lines.append(f"  {i['id']} — {desc[:90]} ({', '.join(bits)})")
    return "\n".join(lines)

"""
Video editor API — projects, direct-to-storage uploads, chat -> agent turns,
EDL versions, renders.

The API never touches media bytes and never runs ffmpeg/whisper/LLM loops:
it stores pointers + JSON and enqueues rows in video_jobs for the worker
(see worker/ at the repo root). Chat history reuses the existing
chat_sessions / chat_messages tables (one session per project, plus an
'activity' role for agent tool calls).
"""

import copy
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg2
from psycopg2.extras import RealDictCursor, Json
import jwt
from flask import Blueprint, Response, request, jsonify, current_app

from video_services.direct_edits import command_identity, read_receipt, receipt_meta
from routes.auth import token_required
from credits import check_and_reserve, get_balance
import analysis_ahead
import plan_gate
import mp4probe
import provider_creds
import storage
from video_services.jobs import (
    enqueue as _enqueue,
    running_orchestration_jobs as _running_jobs_count,
    running_started_jobs as _started_jobs_count,
    STARTED_JOB_TYPES as _STARTED_JOB_TYPES,
)
from video_services import harness_route as _harness_route
from video_services.project_state import (
    PERMANENT_INDEX_FAILURES,
    active_original as _active_original,
    edl_at as _edl_at,
    index_job_state as _index_job_state,
    index_row as _index_row,
    latest_edl as _latest_edl,
    project_for_user as _project_for_user,
    is_purged as _is_purged,
    media_purged as _media_purged,
    purged_message as _purged_message,
)
from video_services.upload import (
    clean_dimension as _clean_dim,
    completed_upload_index as _completed_upload_index,
    serialize_asset as _asset_out,
)
from video_services.chat_jobs import parse_client_event as _event_request_args
from video_services import held_request as _held_request
from video_services import upload_handoff
from video_services import chat_display
from video_services import live_step
from video_services.render_export import (
    export_edl_error as _service_export_edl_error,
)

# The EDL schema's single source of truth is worker/schemas.py (pure
# pydantic, no worker-internal imports). Loaded under a unique module name so
# nothing in the worker dir can shadow backend modules.
_schemas_path = os.path.join(os.path.dirname(__file__), "..", "..",
                             "worker", "schemas.py")
_spec = importlib.util.spec_from_file_location(
    "worker_schemas", os.path.abspath(_schemas_path))
wschemas = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wschemas)


def _register_worker_module(name):
    """Load worker/<name>.py under its PLAIN module name (once), for worker
    code the backend runs that imports it by that name."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(os.path.dirname(os.path.abspath(_schemas_path)),
                           name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


# validate_edl checks motion graphics against worker/motion_templates (which
# imports worker/motion_engine), and edit_batch checks their asset params,
# both by plain module name. Without these two every apply_edit_batch and
# export_final of an EDL holding a motion graphic failed here with
# ModuleNotFoundError (reported as "internal error" / "no renderable
# footage"), while the worker — whose dir is on sys.path — accepted it.
# Both are import-side-effect free (constants, a lazy browser probe).
for _name in ("motion_engine", "motion_templates"):
    _register_worker_module(_name)

# worker/timeline.py rides along the same way (registered first so its
# `from worker_schemas import ...` fallback resolves): Timeline math and the
# shared program-item re-anchoring (remap_program_items) must be the SAME
# code on both services, or a UI insert removal and an agent cut would
# re-anchor sfx/zooms/overlays differently.
sys.modules.setdefault("worker_schemas", wschemas)
_tl_path = os.path.join(os.path.dirname(__file__), "..", "..",
                        "worker", "timeline.py")
_tl_spec = importlib.util.spec_from_file_location(
    "worker_timeline", os.path.abspath(_tl_path))
wtimeline = importlib.util.module_from_spec(_tl_spec)
_tl_spec.loader.exec_module(wtimeline)

_plan_spec = importlib.util.spec_from_file_location(
    "worker_render_plan", os.path.join(os.path.dirname(_schemas_path),
                                       "render_plan.py"))
wplan = importlib.util.module_from_spec(_plan_spec)
sys.modules.setdefault("worker_render_plan", wplan)
_plan_spec.loader.exec_module(wplan)

def _pure_worker_module(name):
    spec = importlib.util.spec_from_file_location("worker_" + name,
        os.path.join(os.path.dirname(_schemas_path), name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

wplayback = _pure_worker_module("playback_plan")
wbatch = _pure_worker_module("edit_batch")
# Flash safety (Wave 0, owner decision): an export past the flash-safe limit
# is flagged contains_flashing on its final job (worker/flash_safety.py). It
# reads flash transitions at their junctions through the timeline loaded
# above (registered under its unique name, so nothing else resolves it).
sys.modules.setdefault("worker_timeline", wtimeline)
wflash = _pure_worker_module("flash_safety")
# Music provenance (who chose each track) is stamped on every agent write
# (worker/music_gate.check_write); an MCP edit batch is written HERE, so it
# runs the same pure core (_mcp_music_gate below). Valmera may choose the
# music (owner, 13 Nov 2026): nothing is refused for who chose it.
wmusic = _pure_worker_module("music_gate")
# The approved sound library, for the web-sound repair of an MCP batch
# (_mcp_web_sound_repair): sound_library reads its flag list through
# sfx_filter, both pure (json/os), registered under their own names.
sys.modules.setdefault("sfx_filter", _pure_worker_module("sfx_filter"))
wsound = _pure_worker_module("sound_library")
# Device re-solvers after a keep change (Wave 0; INTERFACES.md §6.4): the
# Studio keep path runs the same pure hooks the agent's keep writes run.
whooks = _pure_worker_module("hooks")
# Owner taste (15 Oct): black and white is a device, never a flat look. An
# MCP batch carries no user words, so a batch that makes the whole short B&W
# is applied with the advisory the worker's writes give (worker/mono_policy).
wmono = _pure_worker_module("mono_policy")

video_bp = Blueprint("video", __name__)

MAX_CONCURRENT_JOBS_PER_USER = int(os.getenv("MAX_CONCURRENT_JOBS_PER_USER", "3"))
# A running job whose heartbeat is older than this holds nothing (the worker's
# STALE_AFTER_S: the reaper's to bury, never an editor at work).
_EDITOR_LOCK_STALE_S = int(os.getenv("STALE_AFTER_S", "120"))
# Forced (cache-skipping) preview re-renders per EDL version per hour. The
# studio's own 2-per-visit bound lives in a ref that a page reload clears, so
# this is the one that actually holds. See render_preview_endpoint.
MAX_FORCED_RENDERS_PER_HOUR = int(os.getenv("MAX_FORCED_RENDERS_PER_HOUR", "4"))
# Beacons accepted per user per hour (see client_event).
MAX_CLIENT_EVENTS_PER_HOUR = int(os.getenv("MAX_CLIENT_EVENTS_PER_HOUR", "60"))
# Rows the server writes itself (upload_started/upload_landed, MCP errors) are
# one per real action, never a loop a page controls, so the browser's 60 an
# hour must not apply to them: a customer sending 62 clips in an hour lost
# every landing row after the 30th, and the intake paged each one as an upload
# that "stopped without landing" (#401, 5 Dec: user 3702, asset 45568 landed
# with no row). This is only a backstop against a runaway writer.
MAX_SERVER_EVENTS_PER_HOUR = int(os.getenv("MAX_SERVER_EVENTS_PER_HOUR", "5000"))
# How long one forensics insert may wait for a row lock (record_client_event).
CLIENT_EVENT_LOCK_TIMEOUT_MS = 2000
MESSAGES_PER_HOUR = int(os.getenv("MESSAGES_PER_HOUR", "20"))

# Single source of truth: worker/schemas.py (loaded above as wschemas), so
# the backend and worker can NEVER disagree. This used to be an env var set
# separately on each service; the two drifted for a day (Jul 16-17 2026) and
# every project open triggered a full 30-90 min re-index that still wrote the
# old version — an infinite loop that starved real customers' jobs.
PIPELINE_VERSION = wschemas.PIPELINE_VERSION

VIDEO_KINDS = ("original", "proxy", "audio", "thumb", "sheet", "render",
               "music", "image_ref", "video_clip")

# Concierge chat: before an indexed video exists, replies are REAL LLM
# calls (same OpenAI-compatible env as the worker) — never canned
# templates. The template strings survive only as a fallback when the
# model call fails. Calls are recorded to llm_calls with job_id NULL:
# visible in admin, never charged (credit charging sums per agent-turn
# job).
# Defaults follow the worker onto OpenAI GPT-6 Luna. Use the exact model id.
CONCIERGE_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
CONCIERGE_MAX_TOKENS = int(os.getenv("CONCIERGE_MAX_TOKENS", "1500"))
CONCIERGE_MODEL = os.getenv("CONCIERGE_MODEL",
                            os.getenv("AGENT_MODEL", "gpt-6-luna"))
if CONCIERGE_MODEL == "gpt-5.6-luna":
    CONCIERGE_MODEL = "gpt-6-luna"
CONCIERGE_TIMEOUT_S = float(os.getenv("CONCIERGE_TIMEOUT_S", "14"))
# The second provider: when the first is dry or down, this one answers (the
# owner, 6 Nov 2026: 24 customers were sent one canned line because a wallet
# was empty). Metered on the Claude credit line like every other Claude call.
CONCIERGE_CLAUDE_MODEL = os.getenv("CONCIERGE_CLAUDE_MODEL",
                                   "claude-haiku-5-5")
CONCIERGE_CLAUDE_URL = "https://api.anthropic.com/v1/messages"

_concierge_client = None
_concierge_built = None         # (client, key): the one this module made


def _concierge_llm():
    global _concierge_client, _concierge_built
    key = provider_creds.key("OPENAI_API_KEY")
    rotated = (_concierge_built is not None
               and _concierge_client is _concierge_built[0]
               and key != _concierge_built[1])
    if _concierge_client is None or rotated:
        from openai import OpenAI
        _concierge_client = OpenAI(base_url=CONCIERGE_BASE_URL,
                                   api_key=key,
                                   timeout=CONCIERGE_TIMEOUT_S,
                                   max_retries=0)
        _concierge_built = (_concierge_client, key)
    return _concierge_client


# A concierge reply that claims work already happened is a lie — nothing
# has been analyzed or edited yet. Such drafts fall back to the template.
_CONCIERGE_CLAIM = re.compile(
    r"(?i)\b(?:i(?:'ve| have| already| just)+ (?:cut|trimmed|edited|"
    r"rendered|captioned|analyzed|generated|made|created)|"
    r"your video is ready)")


def _image_base_url():
    return os.getenv("IMAGE_BASE_URL", "https://api.x.ai/v1")


def _image_api_key():
    """Mirrors config.IMAGE_API_KEY: the chat key is inherited only when the
    image provider IS the chat provider."""
    explicit = os.getenv("IMAGE_API_KEY", "")
    if explicit:
        return explicit
    if _image_base_url() == os.getenv("OPENAI_BASE_URL",
                                      "https://api.deepseek.com"):
        return os.getenv("OPENAI_API_KEY", "")
    return ""


# Generation tools the live editor no longer has, whatever the provider keys
# say: worker/agent_tools.py pops them from TOOLS ("Retired from the live
# agent/MCP catalog"). Ticket #123 (2 Nov 2026): FAL_KEY was still set, so the
# concierge told a Pro customer "Yes, I can generate genuinely moving clips
# from your photos" and the editor then had to retract it. Keep in lockstep
# with that list (backend/tests/test_concierge_retired_generation.py).
# Configured video animation was restored with validated reference transport;
# its availability remains conditional on the same provider gate as the worker.
_RETIRED_GENERATION_TOOLS = frozenset(("generate_image",))


def _image_gen_enabled():
    """Mirrors the worker's generate_image availability check (worker/llm.
    image_available) so the concierge never promises (or denies) AI images out
    of sync with what the editing agent can actually do. Image gen is available
    on the DashScope native endpoint OR any OpenAI-compatible base (xAI).

    Image generation has its OWN provider (IMAGE_BASE_URL/IMAGE_API_KEY), which
    is why this no longer keys off OPENAI_BASE_URL: the chat provider moved to
    DeepSeek, which ships no image-generation model at all. The key is
    inherited only when both providers are the same one — otherwise it must be
    set explicitly, and until it is, images are honestly OFF rather than a 404
    per attempt. Keep in lockstep with worker/llm.image_available."""
    if "generate_image" in _RETIRED_GENERATION_TOOLS:
        return False
    if not os.getenv("IMAGE_GEN_MODEL", "grok-imagine-image-quality"):
        return False
    if not _image_api_key():
        return False
    return bool(os.getenv("IMAGE_API_URL", "") or _image_base_url())


def _url_fetch_enabled():
    """Mirrors the worker's fetch_url gate (worker/config.URL_FETCH_ENABLED).

    Same contract as _image_gen_enabled above, and the same reason: the
    concierge's capability list tells the user it is EXHAUSTIVE, so a
    capability missing from it is actively denied. Without this mirror, a user
    who pastes a link while their first video is still indexing is told link
    fetching probably is not supported — and then the agent turns round and
    does it, which is the two-surfaces-disagreeing failure the deployment
    gates exist to prevent."""
    return os.getenv("URL_FETCH_ENABLED", "1") == "1"


# A video link pasted where an upload was expected (25 Oct 2026): nine users
# pasted a YouTube or Drive link into a project with no video, were told links
# could not be imported, and never got a video in — while 114 of 114 real
# link fetches through the editor succeeded. Hosts whose links are VIDEOS;
# audio-only services stay with the editor's own fetch_url.
_PASTED_LINK_RE = re.compile(r"https?://[^\s<>\"'\])]+", re.I)
_VIDEO_LINK_HOSTS = (
    "youtube.com", "youtu.be", "vimeo.com", "tiktok.com", "instagram.com",
    "facebook.com", "fb.watch", "x.com", "twitter.com", "twitch.tv",
    "loom.com", "streamable.com", "dailymotion.com", "drive.google.com",
    "dropbox.com", "rumble.com", "kick.com", "linkedin.com", "v.redd.it",
    "reddit.com", "wistia.com", "frame.io", "wetransfer.com",
)
_VIDEO_FILE_PATH_RE = re.compile(r"\.(mp4|mov|m4v|webm|mkv)$", re.I)


def _pasted_video_link(text):
    """(url, None) for the first link in ``text`` that is a video; (None,
    'folder') for a shared FOLDER (which has no single video to import);
    (None, None) otherwise."""
    from urllib.parse import urlparse
    for raw in _PASTED_LINK_RE.findall(text or ""):
        url = raw.rstrip(".,;:!?")
        try:
            parsed = urlparse(url)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host.endswith("drive.google.com") and "/folders/" in path:
            return None, "folder"
        if host.endswith("dropbox.com") and (
                path.startswith("/sh/") or path.startswith("/scl/fo/")):
            return None, "folder"
        if any(host == h or host.endswith("." + h) for h in _VIDEO_LINK_HOSTS) \
                or _VIDEO_FILE_PATH_RE.search(path):
            return url, None
    return None, None


_LINK_FILLER = frozenset((
    "edit", "this", "that", "please", "pls", "here", "heres", "here's", "is",
    "my", "the", "a", "video", "link", "it", "can", "you", "could", "check",
    "for", "me", "hi", "hello", "hey", "thanks", "of", "and", "upload",
))


def _link_only(text, url):
    """Is the message nothing but the link (plus filler like "edit this
    please")? Then there is no request to run once the video is in; the
    analysis greeting asks what to make."""
    rest = (text or "").replace(url, " ").lower()
    words = re.findall(r"[\w']+", rest)
    return len(words) <= 6 and all(w in _LINK_FILLER for w in words)


def _register_link_original(cur, project, project_id, user_id, url, text):
    """Make a pasted link the project's main video, exactly as an upload.

    The asset row is the deferred-original shape (upload_state 'pending',
    meta.link_src) and the index job fetches the bytes into its key first
    (worker/indexer._import_link_source). A subscribe-gated account gets the
    same chat wall an uploaded first video gets and no job, unchanged: the
    state poll's "subscription unlocked; analysis not started" heal starts
    the index (and with it the fetch) after checkout. Returns a dict for the
    response, or None when the project already has a main video.

    A link whose import failed is not a main video (ticket #3101, 13 Dec
    2026): it has no bytes and no index job at work, and its failure note
    asks for "a different link". The next link gets its own asset, as a file
    uploaded at that point does, so its import, progress and failure note
    are its own.

    The project row is locked FOR NO KEY UPDATE, never FOR UPDATE (ticket
    #12, 30 Oct 2026). The caller records two client events on a SECOND
    connection before this transaction commits, and every client_events
    insert checks its project_id foreign key with FOR KEY SHARE, which a
    FOR UPDATE lock blocks. The event waited on us and we waited on the
    event until Postgres' 60 s idle-in-transaction timeout killed this
    session: the message, the asset and the wall were all rolled back
    (user 2651 pasted a Drive link twice and got nothing). NO KEY UPDATE
    still serializes two link pastes and an upload completing (FOR UPDATE)
    on the same project, and lets the foreign-key check through."""
    cur.execute("SELECT id FROM projects WHERE id = %s FOR NO KEY UPDATE",
                (project_id,))
    cur.execute("""SELECT 1 FROM assets a WHERE a.project_id = %s
                   AND a.kind = 'original'
                   AND NOT (a.bytes IS NULL
                            AND COALESCE(a.meta->>'link_src', '') <> ''
                            AND NOT EXISTS (
                                SELECT 1 FROM video_jobs j
                                WHERE j.project_id = a.project_id
                                  AND j.type = 'index'
                     AND COALESCE(j.payload->>'proxy_only', '') <> 'true'
                                  AND j.state IN ('queued', 'running')
                                  AND j.payload->>'asset_id' = a.id::text))
                   LIMIT 1""", (project_id,))
    if cur.fetchone():
        return None
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "link").lower()
    if host.startswith("www."):
        host = host[4:]
    key = storage.new_original_key(project_id, ".mp4", "original")
    cur.execute("""INSERT INTO assets (project_id, kind, storage_key, bytes,
                                       meta)
                   VALUES (%s, 'original', %s, NULL, %s) RETURNING id""",
                (project_id, key,
                 Json({"filename": f"Video from {host}",
                       "upload_state": "pending", "link_src": url,
                       "source": "link"})))
    asset_id = cur.fetchone()["id"]
    # A pasted link is the account's first video exactly as a file is (user
    # 3025, 13 Nov 2026: a Drive link met the wall the free trial would have
    # admitted as an upload): the same admission, the same First cut.
    why = {}
    gated = _upload_wall(cur, user_id, project_id, why=why)
    out = {"asset_id": asset_id, "subscribe_gated": bool(gated),
           "index_job_id": None}
    if gated:
        if why:
            out["trial_refusal"] = why["trial_refusal"]
        out["message_id"] = _record_upload_subscription_lock(
            cur, project["chat_session_id"], asset_id)
        return out
    out["index_job_id"] = _enqueue(cur, project_id, user_id, "index",
                                   {"asset_id": asset_id})
    cur.execute("""INSERT INTO chat_messages (session_id, role, content, meta)
                   VALUES (%s, 'assistant', %s, %s)""",
                (project["chat_session_id"],
                 "Importing your video from that link now. I'll analyze it "
                 "as soon as it's in"
                 + ("." if _link_only(text, url) else
                    ", then start on your request automatically — no need "
                    "to send it again."),
                 Json({"kind": "link_import", "asset_id": asset_id})))
    return out


def _relinks_failed_import(original, text):
    """Does this message paste a video link while the project's main video is
    a link that never came in? (The caller has checked no index is live.)"""
    meta = original.get("meta") or {}
    return bool(original.get("bytes") is None and meta.get("link_src")
                and _url_fetch_enabled() and _pasted_video_link(text)[0])


def _image_edit_enabled():
    """Restyling an existing frame/image needs DashScope's native endpoint;
    the OpenAI-compatible /images/generations backend (xAI) can only GENERATE
    (mirrors worker/llm.image_edit_available)."""
    if not _image_gen_enabled():
        return False
    if os.getenv("IMAGE_API_URL", ""):
        return True
    return "dashscope" in _image_base_url()


def _sfx_search_enabled():
    """Mirrors the worker's search_sfx availability (worker/sfx_search) —
    keyless web search for real recorded sounds. On by default since the
    owner's 13 Nov 2026 rule (no owner audition; real recordings only, #916);
    WEB_SFX_ENABLED=0 turns it off (worker/config.py). AI sound generation
    is gone (2026-08-08): synthesized one-shots read as uncanny under real
    footage."""
    return (os.getenv("SFX_SEARCH_ENABLED", "1") == "1"
            and os.getenv("WEB_SFX_ENABLED", "1") == "1")


def _web_record_enabled():
    """Mirrors the worker's website-capture gate (worker/config.
    WEB_RECORD_ENABLED plus a baked Chromium, which ships in the worker
    image). Same contract and same reason as _url_fetch_enabled above: the
    concierge's list reads as exhaustive, so a capability missing from it is
    actively denied — and 'record my site as a demo' is precisely the request
    a founder makes BEFORE uploading anything, which is exactly when the
    concierge, not the agent, is answering."""
    return os.getenv("WEB_RECORD_ENABLED", "1") == "1"


def _video_gen_enabled():
    """Mirrors the worker's generate_video availability (worker/videogen.
    video_gen_available) — a fal.ai key + the fal provider. Empty key: the
    concierge must keep saying moving-video generation isn't available."""
    if "generate_video" in _RETIRED_GENERATION_TOOLS:
        return False
    return (bool(os.getenv("FAL_KEY", ""))
            and os.getenv("VIDEO_PROVIDER", "fal") == "fal")


def _concierge_stage(idx_state):
    """Map the latest index job state to what the concierge may claim.
    A FAILED index is its own stage — telling that user 'no video is
    uploaded yet' would be a lie about their broken upload."""
    if idx_state in ("queued", "running"):
        return "indexing"
    if idx_state == "failed":
        return "index_failed"
    if idx_state is None:
        return "no_video"
    return "ready"


def _parse_act(raw):
    """Parse the concierge's {act, reply} JSON. Falls back to treating the
    whole output as a chat reply (act=False) when it isn't JSON at all — so a
    model that ignored the format instruction still produces a sane chat turn.

    A JSON object cut off by the token cap (P0 #77, 7 Dec: Haiku 5.5 spent its
    600 tokens thinking and returned ``{"act": true, "reply": "Starting the
    fix: I'll cut everything after``) is repaired, never posted raw: the act
    flag it already wrote is kept, and a reply cut mid-sentence is replaced
    by the plain acknowledgement (act) or dropped so the next provider answers
    (chat)."""
    s = (raw or "").strip()
    if s.startswith("```"):
        s = s.strip("`").strip()
        if s[:4].lower() == "json":
            s = s[4:].strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict) and "reply" in obj:
            return str(obj.get("reply") or "").strip(), bool(obj.get("act"))
    except Exception:
        pass
    if not s.startswith("{"):
        return raw, False
    for tail in ('"}', '}', '"', ''):
        try:
            obj = json.loads(s + tail)
        except Exception:
            continue
        if isinstance(obj, dict) and "act" in obj:
            act = bool(obj.get("act"))
            reply = str(obj.get("reply") or "").strip()
            cut = tail.startswith('"') or not reply
            if act:
                return ("On it — starting that now." if cut else reply), True
            return ("" if cut else reply), False
    return "", False



def _concierge_reply(stage, history, attachments, index_error=None,
                     can_act=False, tray_count=0):
    """LLM-authored reply for chat while no indexed main video exists yet.
    stage: 'indexing' | 'index_failed' | 'no_video'.

    Returns (text, meta, llm_record, act). `act` is True only when can_act (the
    'no_video' blank-canvas stage) AND the model judged the user's message to be
    a request to CREATE/ADD/BUILD/EDIT something a canvas agent turn should run
    now — the caller then enqueues that turn instead of posting `text`.
    llm_record is None only when no API key is configured."""
    want_act = can_act and stage == "no_video"
    # What can be generated with no video, from the live provider gates.
    gen_now = []
    if _image_gen_enabled():
        gen_now.append("generate images from a text description")
    if _video_gen_enabled():
        gen_now.append("animate a still image into a moving clip using the uploaded reference; "
                       "this makes NEW animation, not the original video's motion with a "
                       "character retouched. Inspect the generated result before promising fidelity")
    if _sfx_search_enabled():
        gen_now.append("find real recorded sound effects on the web — "
                       "whooshes, camera shutters, clicks — and place them")
    if _web_record_enabled():
        gen_now.append("record a LIVE WEBSITE straight into the edit from "
                       "nothing but its address — either a scrolling pan of "
                       "the page, or a real walkthrough where a visible "
                       "cursor clicks through the product and the clicks are "
                       "zoomed and sounded (the way to make a launch or "
                       "product-demo video)")

    if stage == "indexing":
        fallback = ("I'm still analyzing your video — transcribing it and "
                    "mapping the shots. Your request is saved: I'll start "
                    "on it automatically the moment analysis finishes, "
                    "no need to resend it.")
        state = ("Their video IS uploaded and you are analyzing it right "
                 "now (transcribing, mapping shots); long videos can take "
                 "several minutes. It is NOT ready to edit yet.")
        saved = ("Any editing request they send now is saved, and you "
                 "start on it automatically the moment their video "
                 "finishes analyzing — they never need to resend it.")
    elif stage == "index_failed":
        fallback = ("I couldn't analyze the video you uploaded, so I "
                    "can't edit it yet. Please upload it again (or try a "
                    "different file) and I'll take it from there.")
        state = ("Their video WAS uploaded but the analysis FAILED"
                 + (f" (reason: {str(index_error)[:200]})" if index_error
                    else "")
                 + ", so you cannot edit it. Be upfront about that and "
                 "ask them to re-upload the file (or try a different "
                 "one) using the panel on the right.")
        saved = ("Their editing requests are saved, but nothing can "
                 "start until a video is successfully analyzed — "
                 "re-uploading is the fix.")
    else:  # no_video — a blank CapCut-style canvas, no main video required
        # (A typed request here never reads this: with no model to answer it,
        # it starts the turn. See the end of this function.)
        fallback = ("Drop a video — or images, clips or audio — into the "
                    "panel on the right and I'll build your edit from them.")
        made_from = ("AI-generated and/or uploaded"
                     if (_image_gen_enabled() or _video_gen_enabled())
                     else "uploaded")
        state = ("No main video is uploaded yet — but they do NOT need one to "
                 "start. The studio is a blank canvas: they build a program "
                 f"from {made_from} images, clips and sounds, "
                 "in any order, and can add a main video whenever they want "
                 "(or never).")
        if gen_now:
            saved = ("RIGHT NOW, with no video, you can: " + ", ".join(gen_now)
                     + ", and arrange generated or uploaded images / clips / "
                     "sounds into an edit — images and clips become full-frame "
                     "moments on the canvas. When they ask you to create, "
                     "generate or add something, it happens NOW; you never tell "
                     "them to upload a video first.")
        else:
            saved = ("RIGHT NOW you can accept uploaded images, clips and audio "
                     "and arrange them into an edit. AI generation of images, "
                     "video or sound is NOT enabled on this deployment, so do "
                     "not offer or promise it.")
    if tray_count:
        tray_note = (
            f"IMPORTANT: they have {tray_count} upload"
            f"{'s' if tray_count != 1 else ''} sitting in the STAGING TRAY "
            "(the strip above the chat box / on the timeline), NOT yet "
            "submitted. Nothing can be analyzed or edited until they press "
            "Submit on the tray — when they ask you to edit those files or "
            "wonder where their upload went, tell them to arrange the strip "
            "and press Submit, and that analysis starts the moment they do.")
        state += " " + tray_note
        if stage == "no_video":
            fallback = ("Your uploads are staged — arrange them in the strip "
                        "and press Submit, and I'll analyze them and set up "
                        "your timeline.")

    facts = [
        state,
        saved,
        "You have not edited, rendered, analyzed or looked at anything "
        "yet — never claim or imply that you did.",
    ]
    if stage == "no_video":
        # Transcript-based editing and speed ramps are the two things that
        # genuinely need a main video (both address its source timeline);
        # everything else is available now, once content is on the canvas,
        # or never.
        facts.append(
            "Once a video WITH SPEECH is in the program, transcript-based "
            "editing also unlocks: cutting silences and bad takes, word-timed "
            "captions (including karaoke), censoring on-screen text, and "
            "speed ramps / slow motion (speed changes address the main "
            "video's own timeline, so they need one). Once any visual "
            "content is on the canvas you can also layer image or clip "
            "overlays over it (picture-in-picture, a corner logo — silent, "
            "not motion-tracked) and text / motion-graphics templates. "
            "Regardless, you canNOT do true crossfades that overlap two "
            "shots' footage, motion-track a sticker or graphic onto a "
            "moving object, place text behind the subject, choose a "
            "different transition style per cut, or use custom uploaded "
            "fonts (there is a built-in font menu)"
            + ("" if _video_gen_enabled() else
               ", and you canNOT generate moving VIDEO footage")
            + ". If they ask about something not covered here, say you're not "
            "sure it's supported rather than promising it.")
        if _url_fetch_enabled():
            facts.append(
                "They can bring their video by pasting its LINK into this "
                "chat instead of uploading (YouTube, Vimeo, TikTok, "
                "Instagram, X, Twitch, Loom, a Google Drive or Dropbox FILE "
                "link, or a direct .mp4/.mov link): it is imported as their "
                "main video and analyzed automatically. Never say links "
                "can't be imported. A shared FOLDER link (Google Drive or "
                "Dropbox folder) has no single video in it: ask them to paste "
                "each file's own link, or to upload the files.")
    else:
        # The can-do list is EXHAUSTIVE by contract (the closing sentence
        # says so), so every round-35 capability the agent actually has must
        # appear here or the concierge actively denies it — the same
        # two-surfaces-disagreeing failure the provider gates prevent.
        facts.append(
            "Once a video is ready you can: cut silences and bad takes, add "
            "word-timed captions (including karaoke word-pop styles), add "
            "background music or voiceover (music can duck smoothly under "
            "speech, dipping and swelling with the voice), use ONLY the "
            "sound of a video they upload — a TikTok, Reel or YouTube "
            "download works as the song and its picture never appears in "
            "the edit, so they never have to convert it to an audio file "
            "themselves, drop one-shot "
            "sound effects (whooshes, impacts, risers, clicks, dings) on "
            "exact moments"
            + (" — real recorded sounds found on the web on demand"
               if _sfx_search_enabled() else " from the user's uploads")
            + ", change playback speed on chosen parts of the video (speed "
            "ramps, timelapse, slow motion — slow motion repeats frames, so "
            "below about 0.6x it visibly steps rather than staying fluid), "
            "overlay uploaded images or clips on top of the video as "
            "picture-in-picture, b-roll or a logo (video overlays are "
            "silent, and overlays do not track moving objects), add text "
            "and motion-graphics templates (title, subtitle, lower third, "
            "callout, big number, quote, chapter) with entrance/exit "
            "animations including typewriter — or none at all for an "
            "instant appear/disappear, zooms (including smooth Ken "
            "Burns style and punch-ins aimed at a chosen spot in the "
            "frame), transitions at every cut in 7 styles (dip to black or "
            "white, whip left/right, zoom punch, glitch, flash), fades, "
            "color-grade presets plus continuous custom color controls "
            "(exposure, contrast, saturation, temperature, tint), windowed "
            "finishing effects (film grain, vignette, glow, chromatic "
            "aberration, dream blur, VHS, flash, camera shake), analyze "
            "the real audio's beat grid and the speaker's vocal stress to "
            "align cuts to the music's beat, punch in on emphasized words "
            "and lay an automatic sound-design pass, apply a whole "
            "coordinated look in one request, master the final mix to the "
            "-14 LUFS social loudness target, vertical/square/portrait "
            "reframing, blur/pixelate/black-out a fixed region to censor "
            "burned-in usernames, watermarks or on-screen text, and splice "
            "uploaded clips or images into the video full-frame"
            + (", record a live WEBSITE as real video from its address — "
               "either a scrolling pan of the page or a driven walkthrough "
               "with a visible cursor clicking through the product, which "
               "gets cut into a showcase with the clicks zoomed and sounded"
               if _web_record_enabled() else "")
            + (", and download a video, song or image from a LINK they paste "
               "(direct file links and YouTube/TikTok/Vimeo/SoundCloud pages) "
               "and put it straight into the edit"
               if _url_fetch_enabled() else "")
            + (", and generate short AI video clips by animating an uploaded still image. "
               "This is NEW animation, not original-motion character replacement. A checked "
               "clip can replace the picture over existing speech without extending the edit"
               if _video_gen_enabled() else "")
            + ((", and generate images with AI from a text description"
                + (", or by restyling a frame of their video or an uploaded "
                   "image (e.g. giving a character a new hairstyle)"
                   if _image_edit_enabled() else "")
                + " — which get spliced in as full-frame still moments. You "
                  "canNOT: "
                + ("" if _image_edit_enabled() else
                   "restyle or edit an existing frame or photo (only generate a "
                   "fresh image from a description), ")
                + ("generate or alter MOVING footage (AI images land as "
                   "still-frame moments, not tracked effects), do"
                   if not _video_gen_enabled() else "do"))
               if _image_gen_enabled() else
               (". You canNOT: generate still images from nothing, do"
                if _video_gen_enabled() else
                ". You canNOT: generate footage or images from nothing, "
                "do"))
            + " true crossfades that overlap two shots' footage (transitions "
            "animate around the cut but never blend both sides), motion-"
            "track a sticker or graphic onto a moving object, place text "
            "behind the subject, choose a different transition style per "
            "cut (one style applies to every junction), or use custom "
            "uploaded fonts (there is a built-in font menu). These two "
            "lists are exhaustive — if they ask about anything not on them, "
            "say you're not sure it's supported yet rather than promising it.")
    if attachments:
        facts.append("Attached to this message and saved for the edit: " +
                     "; ".join(f"{a['kind']} "
                               f"'{a.get('filename') or 'file'}'"
                               for a in attachments) + ".")
    system = (
        "You are Valmera, an AI video editor the user chats with inside "
        "the studio.")
    if want_act:
        system += (
            "\n\nDecide whether the user's latest message is a REQUEST to "
            "create / generate / add / place / build / edit something you can "
            "actually start now (per the FACTS), versus small talk or a "
            "question. Reply with ONLY a JSON object and nothing else: "
            "{\"act\": <true|false>, \"reply\": <string>}. Set act=true when "
            "they want you to DO something now (e.g. 'generate an image of X', "
            "'make a video of Y', 'add a whoosh', 'put these together') — then "
            "`reply` is a short one-line acknowledgement of what you're "
            "starting (plain text, no markdown). Set act=false for greetings, "
            "thanks or questions — then `reply` answers them in 1-2 sentences. "
            "NEVER set act=true for something the FACTS say is unavailable.")
    else:
        system += (
            "\nReply to the user's last message naturally in 1-3 short "
            "sentences, plain text only (no markdown, no emoji, no lists). "
            "Answer what they actually said: greet a greeting, answer "
            "questions about what you can do, and if they asked for an edit "
            "confirm it's saved and say what happens next. Never promise a "
            "specific completion time.")
    system += "\nFACTS — every reply must respect all of them:\n- " + "\n- ".join(facts)
    msgs = [{"role": "system", "content": system}]
    for h in history[-10:]:
        msgs.append({"role": h["role"],
                     "content": (h["content"] or "")[:800]})
    rec = None
    for answer in _concierge_providers():
        try:
            raw, rec = answer(msgs, want_act)
        except Exception as e:  # the next provider answers
            __import__("openai_budget").propagate(e)
            print(f"[concierge] LLM call failed: {e}", flush=True)
            rec = {"model": getattr(answer, "model", CONCIERGE_MODEL),
                   "request": {"model": getattr(answer, "model",
                                                CONCIERGE_MODEL),
                               "messages": msgs},
                   "response": {"error": str(e)[:300]},
                   "prompt_tokens": None, "completion_tokens": None}
            continue
        text, act = (raw, False)
        if want_act:
            text, act = _parse_act(raw)
        # The ACT ack IS posted to the user, so it must clear the same honesty
        # bar as a chat reply: a drifted past-tense "I've generated…" is a lie
        # (the turn is only being queued now). The agent then does the real work
        # and reports it truthfully.
        if act:
            if _CONCIERGE_CLAIM.search(text or ""):
                text = "On it — starting that now."
            return text, {"kind": "concierge", "stage": stage, "act": True}, \
                rec, True
        if text and not _CONCIERGE_CLAIM.search(text):
            return text, {"kind": "concierge", "stage": stage}, rec, False
        rec["response"] = {"rejected": raw or "(empty completion)"}
    if want_act:
        # No model answered. A line about what they could type is no answer
        # to what they typed: the request goes to the editor, which has its
        # own provider and either does it or says why not.
        return "On it — starting that now.", {
            "kind": "concierge", "stage": stage, "act": True,
            "no_concierge_model": True}, rec, True
    return fallback, {"kind": "canned", "stage": stage}, rec, False


def _concierge_providers():
    """Who may answer, in order, each ``fn(msgs, want_act) -> (raw, record)``.
    OpenAI first, for the concierge that already runs there; Claude when
    OpenAI is dry, down or unkeyed."""
    import openai_credit
    out = []
    # Out of OpenAI credit (openai_credit: latched 15 min after a credit refusal, then one
    # re-probe) the concierge goes straight to Claude, with no failed call in front.
    if provider_creds.key("OPENAI_API_KEY") and openai_credit.available():
        out.append(_concierge_openai)
    if provider_creds.key("ANTHROPIC_API_KEY"):
        out.append(_concierge_claude)
    return out


def _concierge_openai(msgs, want_act):
    # Concierge classification/copy does not need sampling. Reasoning models
    # reject custom temperature, so omitting it avoids spending the first
    # request of every pre-index conversation on a known 400. The cap must
    # leave room for a reasoning model's hidden thinking: at 300, 12 of 67
    # concierge replies in the two weeks to 15 Oct were EMPTY (every one had
    # used exactly 300 completion tokens) and the user got the canned line.
    # Low effort keeps the reply fast and cheap; a model that rejects the
    # field has it dropped below.
    import openai_cache
    create_kwargs = dict(model=CONCIERGE_MODEL, messages=msgs,
                         extra_body=openai_cache.chat_options(CONCIERGE_MODEL, "concierge"),
                         max_tokens=CONCIERGE_MAX_TOKENS,
                         reasoning_effort="low")
    if want_act:
        # Force the {act, reply} object so a plain-prose answer to a real
        # create request can't be silently misread as chat (act=False) and
        # dropped with no agent turn.
        create_kwargs["response_format"] = {"type": "json_object"}
    try:
        resp = _concierge_create(create_kwargs)
    except Exception as e:
        __import__("openai_budget").propagate(e)
        import openai_credit
        if openai_credit.note(str(e), "concierge") \
                or "insufficient_quota" in str(e) or "no credits" in str(e).lower():
            raise   # an empty wallet is the next provider's cue, at once
        # ONE retry after a beat. On 2026-08-09 three real users asked real
        # questions ("how many files did i share?") during transient provider
        # blips and each got the same tone-deaf template.
        print(f"[concierge] retrying after: {e}", flush=True)
        time.sleep(1.5)
        resp = __import__("openai_budget").completion(_concierge_llm(), lane="customer", purpose="concierge", **create_kwargs)
    raw = (resp.choices[0].message.content or "").strip()
    usage = getattr(resp, "usage", None)
    return raw, {"model": CONCIERGE_MODEL,
                 "request": {"model": CONCIERGE_MODEL, "messages": msgs},
                 "response": {"reply": raw, "cached_in": openai_cache.tokens(usage)["cached_tokens"],
                              "provider_cost_usd": openai_cache.cost(CONCIERGE_MODEL, usage)},
                 "prompt_tokens": getattr(usage, "prompt_tokens", None),
                 "completion_tokens": getattr(usage, "completion_tokens",
                                              None)}


def _concierge_create(create_kwargs):
    # A model can reject more than one field, one response at a time. Luna
    # first rejected ``temperature`` in production and then rejected
    # ``max_tokens`` on the retry; the old one-shot adapter treated that
    # second, equally mechanical dialect error as an outage and returned
    # the canned English fallback. Adapt each named field in a bounded
    # loop, including an SDK that is too old to express the replacement
    # cap. A non-dialect provider failure still escapes to the caller.
    for _dialect_attempt in range(4):
        try:
            resp = __import__("openai_budget").completion(_concierge_llm(), lane="customer", purpose="concierge", **create_kwargs)
            break
        except Exception as adapt_e:
            msg = str(adapt_e).lower()
            adapted = False
            had_max_tokens = "max_tokens" in create_kwargs
            had_max_completion = "max_completion_tokens" in create_kwargs
            if "temperature" in create_kwargs and "temperature" in msg:
                create_kwargs.pop("temperature")
                adapted = True
            if "reasoning_effort" in create_kwargs and (
                    "reasoning_effort" in msg or "reasoning" in msg
                    or isinstance(adapt_e, TypeError)):
                create_kwargs.pop("reasoning_effort")
                adapted = True
            if had_max_tokens and "max_tokens" in msg:
                create_kwargs["max_completion_tokens"] = \
                    create_kwargs.pop("max_tokens")
                adapted = True
            if (had_max_completion
                    and "max_completion_tokens" in msg
                    and (isinstance(adapt_e, TypeError)
                         or "unsupported" in msg
                         or "unexpected" in msg)):
                # A token cap is a nicety; an answer in the user's own
                # language is not. This also covers an older OpenAI SDK
                # rejecting the keyword before the request leaves us.
                create_kwargs.pop("max_completion_tokens", None)
                adapted = True
            if not adapted:
                raise
    else:
        raise RuntimeError("concierge dialect adaptation did not settle")
    if not (resp.choices[0].message.content or "").strip():
        # One quiet retry on an empty completion.
        resp = __import__("openai_budget").completion(_concierge_llm(), lane="customer", purpose="concierge", **create_kwargs)
    return resp


def _concierge_claude_body(system, turns, plain=False):
    """The concierge's Messages body. Claude Haiku 5.5 thinks by default and
    its thinking counts against max_tokens: at 600, 9 of 27 concierge replies
    from 28 Nov to 7 Dec used all 600 and came back cut off or empty (P0 #77).
    A one-line acknowledgement needs no thinking: it is turned off at low
    effort, and the cap leaves room for a model that thinks anyway."""
    body = {"model": CONCIERGE_CLAUDE_MODEL,
            "max_tokens": max(CONCIERGE_MAX_TOKENS, 1500),
            "system": system, "messages": turns}
    if not plain:
        body["thinking"] = {"type": "disabled"}
        body["output_config"] = {"effort": "low"}
    return body


def _concierge_claude(msgs, want_act):
    """The same conversation on the Messages API. Plain HTTP: the concierge
    needs one text answer, and this process holds no other Claude client."""
    import requests
    system = "\n\n".join(m["content"] for m in msgs if m["role"] == "system")
    turns = []
    for m in msgs:
        text = str(m.get("content") or "").strip()
        if m["role"] == "system" or not text:
            continue
        if turns and turns[-1]["role"] == m["role"]:
            turns[-1]["content"] += "\n\n" + text
        else:
            turns.append({"role": m["role"], "content": text})
    while turns and turns[0]["role"] != "user":   # the API opens on a user turn
        turns.pop(0)
    if not turns:
        turns = [{"role": "user", "content": "(no message)"}]
    # p6660 (#2687): an answer the token ceiling cut is asked once more with
    # twice the room; a model that refuses the thinking-off / effort fields
    # still answers with its defaults and the full token room.
    limit = max(CONCIERGE_MAX_TOKENS, 1500)
    plain = False
    body = {}
    for _attempt in range(3):
        payload = _concierge_claude_body(system, turns, plain=plain)
        payload["max_tokens"] = limit
        r = requests.post(
            CONCIERGE_CLAUDE_URL,
            headers={"x-api-key": provider_creds.key("ANTHROPIC_API_KEY"),
                     "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json=payload,
            timeout=(3.05, CONCIERGE_TIMEOUT_S))
        if (r.status_code == 400 and not plain
                and ("thinking" in r.text or "effort" in r.text)):
            plain = True
            continue
        if not r.ok:
            raise RuntimeError(f"claude concierge HTTP {r.status_code}: "
                               f"{r.text[:200]}")
        body = r.json()
        if body.get("stop_reason") != "max_tokens":
            break
        limit *= 2
    raw = "".join(block.get("text", "") for block in body.get("content") or []
                  if block.get("type") == "text").strip()
    usage = body.get("usage") or {}
    return raw, {"model": CONCIERGE_CLAUDE_MODEL,
                 "request": {"model": CONCIERGE_CLAUDE_MODEL,
                             "messages": msgs},
                 "response": {"reply": raw},
                 "prompt_tokens": usage.get("input_tokens"),
                 "completion_tokens": usage.get("output_tokens")}


_concierge_openai.model = CONCIERGE_MODEL
_concierge_claude.model = CONCIERGE_CLAUDE_MODEL


def _meter_concierge(conn, rec, user_id=None):
    """A concierge reply is a model call: on the spend ledger like every
    other, and a customer's reply on Claude is on the credit line too. Never
    fails the reply."""
    if not (rec or {}).get("model"):
        return
    try:
        import claude_credit
        import claude_plans
        import model_prices
        import spend_ledger
        model = rec["model"]
        prompt = int(rec.get("prompt_tokens") or 0)
        answer = int(rec.get("completion_tokens") or 0)
        claude = str(model).startswith("claude-")
        reported = (rec.get("response") or {}).get("provider_cost_usd")
        usd = (float(reported) if isinstance(reported, (int, float)) else
               model_prices.claude_usage_cost(model, prompt, answer) if claude
               else model_prices.luna6_usage_cost(prompt, answer,
                    cached=(rec.get("response") or {}).get("cached_in", 0), model=model))
        lane = spend_ledger.lane_of(user_id)
        claude_plans.safe(conn, spend_ledger.charge,
                          spend_ledger.provider_of(model), lane, "concierge", usd)
        if claude and lane == spend_ledger.CUSTOMER:
            claude_plans.safe(conn, claude_credit.record_paid_spend, usd)
    except Exception as exc:  # noqa: BLE001
        print(f"[concierge] Claude meter failed: {str(exc)[:160]}", flush=True)


# A request thread must never wait on the operating system's TCP timeout
# (about two minutes per attempt) for a database that is not answering:
# bounded connect, and keepalives that notice a dead peer in about a minute.
_VDB_CONNECT_ARGS = {
    "connect_timeout": int(os.getenv("VDB_CONNECT_TIMEOUT_S", "10")),
    "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10,
    "keepalives_count": 3,
}


@contextmanager
def vdb(db_url=None):
    conn = psycopg2.connect(db_url or current_app.config["DATABASE_URL"],
                            cursor_factory=RealDictCursor,
                            **_VDB_CONNECT_ARGS)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# Plans whose subscription does not include the Studio AI editor: MCP Connect
# and Plus ($15, 500 credits). Owner decision D1 (30 Oct 2026): Plus includes
# the Studio for NEW subscribers only while the owner's "Studio in Plus"
# switch is on and the Claude credit line is open (claude_plans
# .studio_included, _new_subscriber_studio below); otherwise Plus stays an
# MCP-only plan, and grandfathered Plus always is.
MCP_ONLY_PLANS = frozenset({"mcp_connect", "plus_2026"})


def studio_ai_included(plan):
    return plan not in MCP_ONLY_PLANS


def _new_subscriber_studio(cur, user_id, plan):
    """Owner decision D1 for NEW subscribers (claude_plans, app_kv
    studio_for_all_plans, default off): a Plus account that subscribed after
    the release cutoff has the Studio AI editor while the switch is on and
    the Claude credit line is open. Grandfathered accounts, MCP Connect, the
    flag off, the credit line AUTO-OFF or any doubt: False (today's rule)."""
    conn = getattr(cur, "connection", None)
    if conn is None:
        return False
    import claude_plans
    return bool(claude_plans.safe(conn, claude_plans.studio_included,
                                  user_id, plan, True, default=False))


def _studio_paused(cur, user_id, plan):
    """A NEW Plus subscriber while Studio-in-Plus is off or the Claude credit
    line is AUTO-OFF (claude_plans.paused_for): their refusal says so
    plainly. Grandfathered accounts and any doubt: False (today's words)."""
    conn = getattr(cur, "connection", None)
    if conn is None:
        return False
    import claude_plans
    return bool(claude_plans.safe(conn, claude_plans.paused_for,
                                  user_id, plan, True, default=False))


def _studio_ai_gate(cur, user_id):
    cur.execute("SELECT plan, is_subscribed FROM users WHERE id = %s", (user_id,))
    account = cur.fetchone() or {}
    if account.get("plan") in MCP_ONLY_PLANS and account.get("is_subscribed") \
            and not _new_subscriber_studio(cur, user_id, account.get("plan")):
        body = {"error": "You’re on the MCP plan. Upgrade to use the Valmera AI editor.",
                "code": "mcp_only", "connect_url": "/mcp/connect",
                "upgrade_url": "/subscribe"}
        if _studio_paused(cur, user_id, account.get("plan")):
            from credits import PLUS_STUDIO_PAUSED_TEXT
            body["error"] = PLUS_STUDIO_PAUSED_TEXT
            body["studio_ai_paused"] = True
        return jsonify(body), 403
    return None


def _subscribe_gate_applies(cur, user_id):
    """Conversion wall: unsubscribed accounts see subscription cards on
    send/drop. There is no free first edit. Subscribers (a live trial still
    counts) and the admin account pass. Fails OPEN like plan_gate: a lookup
    error must never eat a paying user's message."""
    savepoint = False
    try:
        cur.execute("SAVEPOINT subscribe_gate_lookup")
        savepoint = True
        # This predicate is also used by the Studio's read-only state poll.
        # Do not lock the account row: the checkout/webhook path is the
        # authority and a transient pre-commit read may safely return the
        # wall once more, while a FOR UPDATE here made every 2-second poll
        # contend with billing writes (and made event inserts on a second
        # connection wait behind our own transaction).
        cur.execute("SELECT is_subscribed, email FROM users WHERE id = %s",
                    (int(user_id),))
        u = cur.fetchone()
        if not u or u["is_subscribed"]:
            cur.execute("RELEASE SAVEPOINT subscribe_gate_lookup")
            return False
        from routes.admin import ADMIN_EMAIL
        if (u["email"] or "").lower() == ADMIN_EMAIL.lower():
            cur.execute("RELEASE SAVEPOINT subscribe_gate_lookup")
            return False
        cur.execute("RELEASE SAVEPOINT subscribe_gate_lookup")
        return True
    except Exception as e:                                  # pragma: no cover
        if savepoint:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT subscribe_gate_lookup")
                cur.execute("RELEASE SAVEPOINT subscribe_gate_lookup")
            except Exception:
                pass
        print(f"[subscribe_gate] lookup failed for user {user_id}: {e}",
              flush=True)
        return False


# Older tests monkeypatch this name.
_trial_gate_applies = _subscribe_gate_applies


def _trial_admission(cur, user_id, project_id, live_only=True):
    """This account's free-trial project admission (free_trial.py), or None.
    ``live_only`` (the upload and edit gates): only while the trial runs for
    the account; the automatic credit switch or the kill switch off returns
    the project to today's pre-edit wall. The export paywall passes False.
    Read-only; never raises (a lookup failure keeps today's wall)."""
    try:
        cur.execute("SAVEPOINT free_trial_lookup")
        import free_trial
        admission = free_trial.trial_project(cur, user_id, project_id,
                                             live_only=live_only)
        cur.execute("RELEASE SAVEPOINT free_trial_lookup")
        return admission
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT free_trial_lookup")
            cur.execute("RELEASE SAVEPOINT free_trial_lookup")
        except Exception:
            pass
        print(f"[free_trial] lookup failed for project {project_id}: {e}",
              flush=True)
        return None


def _trial_status(cur, user_id, project_id, subscribed):
    try:
        cur.execute("SAVEPOINT free_trial_status")
        import free_trial
        status = free_trial.status_for_studio(cur, user_id, project_id,
                                              subscribed)
        cur.execute("RELEASE SAVEPOINT free_trial_status")
        return status
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT free_trial_status")
            cur.execute("RELEASE SAVEPOINT free_trial_status")
        except Exception:
            pass
        print(f"[free_trial] status failed for project {project_id}: {e}",
              flush=True)
        return None


def _trial_request(cur, user_id, project_id):
    """{"allowed", "reason"} for an unsubscribed account's request here."""
    # The Claude key lives with the executors (the GitHub secret), not
    # necessarily with this process: a trial request without a working lane
    # is answered by the worker with the plan cards (claude_trial), and the
    # automatic credit switch is checked here (free_trial.request_allowance).
    try:
        cur.execute("SAVEPOINT free_trial_request")
        import free_trial
        out = free_trial.request_allowance(cur, user_id, project_id)
        cur.execute("RELEASE SAVEPOINT free_trial_request")
        return out
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT free_trial_request")
            cur.execute("RELEASE SAVEPOINT free_trial_request")
        except Exception:
            pass
        print(f"[free_trial] request check failed: {e}", flush=True)
        return {"allowed": False, "reason": "error"}


def _trial_url_first_cut(cur, user_id, project_id, message_id):
    """Owner decision D2 / PLAN.md P3: a blank-canvas request with a website
    URL from an account the free trial admits becomes the First cut of that
    URL (record_website_demo + showcase_demo), instead of the plans. Returns
    the job id, or None (the ordinary wall then answers)."""
    try:
        cur.execute("SAVEPOINT free_trial_url")
        import free_trial
        text = _message_text(cur, message_id)
        url = None
        match = re.search(r"https?://[^\s<>\"')]+", text or "", re.I)
        if match:
            url = match.group(0).rstrip(".,;:")
        job_id = None
        if url and _feature_gate_reason(cur, user_id):
            # Website demos come with Pro and Max (feature_gate.py): a trial
            # account's URL is never recorded (the callers answer with the
            # upgrade card or today's plans).
            url = None
        if url:
            admission = free_trial.admit_upload(cur, user_id, project_id,
                                                subscribed=False)
            if admission and admission.get("kind") == "trial":
                cur.execute("""SELECT 1 FROM video_jobs
                               WHERE project_id = %s AND type = 'agent_turn'
                                 AND state IN ('queued', 'running')
                               LIMIT 1""", (project_id,))
                if not cur.fetchone():
                    job_id = _enqueue(cur, project_id, user_id, "agent_turn",
                                      {"first_cut": True, "trial_lane": True,
                                       "url": url[:2000],
                                       "message_id": int(message_id)})
        cur.execute("RELEASE SAVEPOINT free_trial_url")
        return job_id
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT free_trial_url")
            cur.execute("RELEASE SAVEPOINT free_trial_url")
        except Exception:
            pass
        print(f"[free_trial] URL first cut failed: {e}", flush=True)
        return None


TRIAL_URL_FIRST_CUT_REPLY = (
    "I'm recording your website and making a first cut now: a vertical demo "
    "you can watch here in about a minute.")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)


def _trial_url_direct(cur, user_id, project_id, message_id, text, concierge):
    """A walled account's blank-canvas message with a website URL starts the
    free trial's URL First cut at once, without waiting for the concierge
    model. That call is OpenAI-funded and degrades to a template on any model
    failure, which silently walled the most common first request whenever the
    wallet or the model failed (bake-off 25 Oct, the local key returned
    credit_balance_exhausted). Returns the First cut job id or None (then the
    concierge answers exactly as before)."""
    if not concierge or not concierge.get("can_act"):
        return None
    if not _URL_RE.search(text or ""):
        return None
    if not _subscribe_gate_applies(cur, user_id):
        return None
    job_id = _trial_url_first_cut(cur, user_id, project_id, message_id)
    if job_id:
        cur.execute("""INSERT INTO chat_messages (session_id, role, content,
                                                  meta)
                       VALUES (%s, 'assistant', %s, %s)""",
                    (concierge["session_id"], TRIAL_URL_FIRST_CUT_REPLY,
                     Json({"kind": "concierge", "act": True,
                           "first_cut_job_id": job_id})))
    return job_id


def _admit_unlocked_upload(cur, user_id, project_id, original):
    """An upload that met the wall and was unlocked by a payment is admitted
    to the First cut as if it had landed after the payment.

    Lane P (13 Nov 2026), account 2941: the video landed while the account
    had no plan (the trial was paused), they paid Plus seven minutes later,
    checkout's replay started the analysis, and the analysis said "tell me
    what you'd like changed": admission is only tried when an upload lands,
    so a paying customer's first video got no automatic film. Tried once
    here, under the same rules as a landing upload (free_trial.admit_upload:
    first project only, the switch, the caps); any failure keeps today's
    behaviour."""
    if _subscribe_gate_applies(cur, user_id):
        return None
    try:
        cur.execute("SAVEPOINT free_trial_unlock_admit")
        import free_trial
        admission = free_trial.admit_upload(
            cur, user_id, project_id, subscribed=True,
            nbytes=(original or {}).get("bytes"))
        cur.execute("RELEASE SAVEPOINT free_trial_unlock_admit")
        return admission
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT free_trial_unlock_admit")
            cur.execute("RELEASE SAVEPOINT free_trial_unlock_admit")
        except Exception:
            pass
        print(f"[free_trial] unlock admission failed for project "
              f"{project_id}: {e}", flush=True)
        return None


def _readmit_walled_first_video(cur, user_id, project_id, original):
    """A main video walled when it landed, never analysed, asks the trial for
    admission again when the Studio opens its project (the state poll's first
    tick). Returns whether it stays walled.

    User 3023 (13 Nov 2026): a 3.6 GB first upload met a size rule that was
    removed six hours later, and admission is only tried when a video lands,
    so the fix could never reach the video already sitting there. Same rules
    as a landing video (_upload_wall: the switch, the caps, one admitted
    project per account); once admitted the state poll's heal below starts
    the analysis and the index starts the First cut. Any failure keeps the
    wall."""
    try:
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                         AND payload->>'asset_id' = %s LIMIT 1""",
                    (project_id, str(original["id"])))
        if cur.fetchone():
            return True
        cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE",
                    (project_id,))
        if _upload_wall(cur, user_id, project_id, original.get("bytes")):
            return True
        current_app.logger.info("project %s: walled first video admitted on "
                                "reopen (asset %s)", project_id,
                                original["id"])
        record_client_event(
            user_id, project_id, "walled_upload_readmitted",
            detail={"asset_id": original["id"]}, origin="server")
        return False
    except Exception as e:                                  # pragma: no cover
        print(f"[free_trial] reopen admission failed for project "
              f"{project_id}: {e}", flush=True)
        return True


def _upload_wall(cur, user_id, project_id, nbytes=None, why=None):
    """Whether a Studio main video (a file, a proxy-first file or a pasted
    link) meets the subscribe wall.

    Owner decision D2: an account's first Studio video, while the free trial
    is switched on and within budget, is admitted instead (free_trial.py):
    it is analysed and gets the automatic First cut, and an unsubscribed
    account may edit it on the trial budget (export stays behind a plan).
    Payers' first project gets the First cut too. Any size: the First cut
    reads at most the first 30 minutes and the index streams or uses the
    browser's proxy (user 3023, 13 Nov 2026). ``why``, a dict, receives
    ``trial_refusal`` when the wall stays (the wall's client event carries it,
    and ops_loop/gaps.py files a first video walled for any reason that is
    not the owner's switch or D2's one admitted upload). Called under the
    project lock; a failure keeps today's behaviour."""
    gated = _subscribe_gate_applies(cur, user_id)
    admission, reason = None, None
    try:
        cur.execute("SAVEPOINT free_trial_admit")
        import free_trial
        admission, reason = free_trial.admit_upload_why(
            cur, user_id, project_id, subscribed=not gated, nbytes=nbytes)
        cur.execute("RELEASE SAVEPOINT free_trial_admit")
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT free_trial_admit")
            cur.execute("RELEASE SAVEPOINT free_trial_admit")
        except Exception:
            pass
        print(f"[free_trial] admission failed for project {project_id}: {e}",
              flush=True)
        admission, reason = None, f"error:{type(e).__name__}"[:40]
    if gated and admission and admission.get("kind") == "trial":
        return False
    if gated and why is not None:
        why["trial_refusal"] = reason or "not_trial"
    return gated


_UPLOAD_SUBSCRIPTION_MESSAGE = (
    "I received your video. Upgrade to start editing it."
)


def _no_plan_message(text):
    """``text`` invites an upgrade; while Valmera sells none, say that."""
    import new_subscriptions
    return text if new_subscriptions.accepting() \
        else new_subscriptions.STUDIO_MESSAGE


def _record_upload_subscription_lock(cur, session_id, asset_id):
    """Persist one deterministic chat wall for one uploaded main video.

    The project row is locked by every caller before this helper runs, so the
    check/insert pair is idempotent across upload retries and overlapping tabs.
    This is deliberately a database write only: no model or executor is
    involved in acknowledging a free account's completed upload.
    """
    cur.execute("""SELECT id FROM chat_messages
                   WHERE session_id = %s AND role = 'assistant'
                     AND meta->>'kind' = 'subscription_required'
                     AND meta->>'asset_id' = %s
                   ORDER BY id DESC LIMIT 1""",
                (session_id, str(asset_id)))
    existing = cur.fetchone()
    if existing:
        return existing["id"]
    cur.execute("""INSERT INTO chat_messages (session_id, role, content, meta)
                   VALUES (%s, 'assistant', %s, %s) RETURNING id""",
                (session_id, _no_plan_message(_UPLOAD_SUBSCRIPTION_MESSAGE),
                 Json({"kind": "subscription_required",
                       "subscribe_required": True,
                       "subscribe_gate": True,
                       "asset_id": str(asset_id)})))
    return cur.fetchone()["id"]


# The answer to an edit request from an account without a plan: one agent
# reply that carries the plans themselves (the Studio renders them as compact
# cards inside the message), instead of a full-page modal opening on its own.
_PLANS_MESSAGE = "You’re on the free plan. Upgrade to start editing."


def _message_out(row):
    created = row.get("created_at")
    return {"id": row.get("id"), "role": row.get("role") or "assistant",
            "content": row.get("content"), "meta": row.get("meta") or {},
            "created_at": created.isoformat() if hasattr(created, "isoformat")
            else created}


def _studio_playhead(data):
    """Capture the timeline position visible at send, independently of the chat text."""
    at = data.get("playhead_s")
    if type(at) in (int, float):
        try:
            seconds = float(at)
        except OverflowError:
            return {}
        if math.isfinite(seconds) and seconds >= 0:
            return {"playhead_s": round(seconds, 3)}
    return {}


def _blocked_prompt(text, attachment_ids=None, client_msg_id=None, playhead=None):
    """The request a wall refused, kept so checkout can return the user to
    this project and send it for them (PLAN.md P1, 25 Oct 2026: 210 blocked
    first prompts in 14 days were discarded)."""
    return {**(playhead or {}), "text": str(text or "")[:4000],
            "attachments": [int(a) for a in (attachment_ids or [])][:4],
            "client_msg_id": (str(client_msg_id)[:64] if client_msg_id
                              else None),
            "at": datetime.now(timezone.utc).isoformat()}


def _message_text(cur, message_id):
    try:
        cur.execute("SELECT content FROM chat_messages WHERE id = %s",
                    (int(message_id),))
        return str((cur.fetchone() or {}).get("content") or "")[:4000]
    except Exception:                                   # pragma: no cover
        return ""


def _unused_broll(asset, edl):
    """True for a stock cutaway the editor fetched (meta.broll) that the
    latest EDL does not use."""
    meta = (asset or {}).get("meta") or {}
    if not meta.get("broll"):
        return False
    j = (edl or {}).get("json") if isinstance(edl, dict) else None
    if not isinstance(j, dict):
        return False
    key = asset.get("storage_key")
    for item in (j.get("fx") or []) + (j.get("overlays") or []) + (j.get("inserts") or []):
        if not isinstance(item, dict):
            continue
        src = item.get("source") if isinstance(item.get("source"), dict) else {}
        if key and key in (src.get("asset_key"), item.get("asset_key")):
            return False
    return True


def _removed_between_keeps(keep, source_s=None):
    """Seconds of source left out around and between the kept spans.

    ``source_s`` is the upload's measured length; without it the time after
    the last kept span is unknown and is not counted."""
    spans = []
    for k in keep:
        try:
            a, b = (k[0], k[1]) if isinstance(k, (list, tuple)) else \
                (k.get("start"), k.get("end"))
            spans.append((float(a), float(b)))
        except (TypeError, ValueError, KeyError, IndexError, AttributeError):
            continue
    spans.sort()
    # The source starts at 0 s: time before the first kept span was left out
    # too (p5755, 13 Nov: a 22 s pick from a 137 s upload).
    removed, reach = 0.0, 0.0
    for a, b in spans:
        if a > reach:
            removed += a - reach
        reach = max(reach, b)
    # #3324: a 20 s pick from the head of an 18-minute upload was announced
    # as "29 seconds cut out"; the 1,046 s after the last span were left out.
    if spans and source_s and float(source_s) > reach:
        removed += float(source_s) - reach
    return removed


def _export_length_s(edl_json):
    """How long the exported film plays: the shared program length (speed
    changes and inserts included, #3449), or the plain sum of the spans for a
    row that length cannot read."""
    try:
        return wschemas.program_duration(edl_json)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError,
            ZeroDivisionError):
        pass
    total = 0.0
    for k in edl_json.get("keep") or []:
        try:
            a, b = (k[0], k[1]) if isinstance(k, (list, tuple)) else \
                (k.get("start"), k.get("end"))
            total += max(0.0, float(b) - float(a))
        except (TypeError, ValueError, KeyError, IndexError):
            continue
    for ins in edl_json.get("inserts") or []:
        try:
            total += max(0.0, float((ins or {}).get("duration_s") or 0))
        except (TypeError, ValueError):
            continue
    return total


def _is_the_upload(edl_json, source_s):
    """True when this version is the uploaded video whole, with nothing on it:
    its program equals the seed the project started from."""
    if not source_s:
        return False
    try:
        if _removed_between_keeps(edl_json.get("keep"), source_s) >= 0.5:
            return False
        sig = _program_signature(edl_json)
        end = max(float(k[1]) for k in edl_json["keep"])
        return bool(sig) and sig == _program_signature(
            wschemas.default_edl(end))
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        return False


def _export_value_line(edl_json, source_s=None):
    """Q8 (30 Oct): what the trial user's finished edit is, in one line, for
    the export paywall ("Your 36-second vertical edit is ready to download:
    a hook title, captions and 3 B-roll cutaways."). Only what the EDL
    holds; None when it cannot say."""
    if not isinstance(edl_json, dict):
        return None
    total = _export_length_s(edl_json)
    ratio = str(((edl_json.get("frame") or {}).get("ratio")) or "")
    shape = {"9:16": "vertical ", "1:1": "square ", "16:9": "landscape "}.get(ratio, "")
    have = []
    if any(isinstance(m, dict) and m.get("template") == "hook_title"
           for m in edl_json.get("motion") or []):
        have.append("a hook title")
    caps = edl_json.get("captions")
    if caps and not (isinstance(caps, dict) and caps.get("mode") in ("off", "none")
                     and not caps.get("items")):
        have.append("captions")
    broll = sum(1 for f in edl_json.get("fx") or []
                if isinstance(f, dict) and f.get("type") == "broll")
    if broll:
        have.append(f"{broll} B-roll cutaway" + ("s" if broll != 1 else ""))
    # Name what was measured, never why it was cut. The EDL proves how much
    # source time is left out, not that it was a pause: p5755 (13 Nov), a
    # 22 s pick of shots from a 137 s upload with no speech, was announced as
    # "the pauses cut". Back-to-back spans (a film split at its shot changes
    # for dissolves, p5725: 12 spans covering 0-98 s whole) cut nothing.
    removed = _removed_between_keeps(edl_json.get("keep") or [], source_s)
    if removed >= 1.0:
        secs = int(round(removed))
        have.append(f"{secs} second{'s' if secs != 1 else ''} of the footage "
                    "cut out")
    if not total:
        return None
    length = f"{int(round(total))}-second "
    if _is_the_upload(edl_json, source_s):
        # #3317: an export of the untouched upload was called "your edit"
        return (f"Your {length}video is ready to download as you uploaded "
                "it, with no edits yet. Choose a plan and the full-quality "
                "export starts right away.")
    line = f"Your {length}{shape}edit is ready to download"
    if have:
        line += ": " + (", ".join(have[:-1]) + " and " + have[-1]
                        if len(have) > 1 else have[0])
    return (line + ". Choose a plan and the full-quality export starts "
            "right away.")


def _record_plans_message(cur, session_id, surface, request_message_id=None,
                          blocked_prompt=None, content=None):
    """Persist the plans reply once and return it as a chat message.

    A blocked send is not stored as a chat message, so when the newest
    conversation message is already this reply, a repeated send reuses it
    instead of stacking another set of plan cards (its blocked request is
    replaced by the newest one). Prices are not frozen here as the source of
    truth: the Studio prefers the account's current offer and falls back to
    this copy.
    """
    cur.execute("""SELECT id, role, content, meta, created_at
                   FROM chat_messages
                   WHERE session_id = %s AND role IN ('user', 'assistant')
                   ORDER BY id DESC LIMIT 1""", (session_id,))
    last = cur.fetchone()
    if (last and last.get("role") == "assistant"
            and (last.get("meta") or {}).get("kind") == "subscription_plans"):
        if blocked_prompt and (blocked_prompt.get("text")
                               or blocked_prompt.get("export_version")
                               is not None):
            cur.execute("""UPDATE chat_messages
                           SET meta = COALESCE(meta, '{}'::jsonb) || %s
                           WHERE id = %s""",
                        (Json({"blocked_prompt": blocked_prompt}), last["id"]))
            last = dict(last, meta=dict(last.get("meta") or {},
                                        blocked_prompt=blocked_prompt))
        if content and last.get("content") != content:
            cur.execute("UPDATE chat_messages SET content = %s WHERE id = %s",
                        (content, last["id"]))
            last = dict(last, content=content)
        return _message_out(last)
    meta = {"kind": "subscription_plans", "subscribe_required": True,
            "subscribe_gate": True, "surface": surface,
            "subscription_offer": _subscribe_offer_body()}
    if blocked_prompt and (blocked_prompt.get("text")
                           or blocked_prompt.get("export_version") is not None):
        meta["blocked_prompt"] = blocked_prompt
    if request_message_id is not None:
        meta["request_message_id"] = request_message_id
    content = content or _no_plan_message(_PLANS_MESSAGE)
    cur.execute("""INSERT INTO chat_messages (session_id, role, content, meta)
                   VALUES (%s, 'assistant', %s, %s)
                   RETURNING id, role, content, meta, created_at""",
                (session_id, content, Json(meta)))
    row = cur.fetchone() or {}
    return _message_out({"content": content, "meta": meta,
                         **row})


def _upload_subscription_payload(asset_id, message_id):
    """Fields appended to a successful-but-locked upload response."""
    offer = dict(_subscribe_offer_body())
    offer.pop("error", None)
    return {
        "subscribe_gated": True,
        "subscription_message_id": message_id,
        "subscription_message": _no_plan_message(
            _UPLOAD_SUBSCRIPTION_MESSAGE),
        "offer": offer,
        "asset_id": asset_id,
        "index_job_id": None,
    }


def _export_edl_error(edl, source_duration=None):
    return _service_export_edl_error(
        edl, wschemas.validate_edl, source_duration)


def _subscribe_offer_body():
    from credits import subscribe_offer_body
    return subscribe_offer_body()


def _trial_offer_body():
    return _subscribe_offer_body()


# ── Shorts and Website demos: Pro and Max only, in the Studio ────────────────
# Owner rule (30 Oct 2026): "clicking on shorts or website demo in trial or
# plus must show an upgrade card no podcasts or recordings for those plans
# excluding the mcp". feature_gate.py (byte-identical in worker/) says who
# and what; every Studio surface below answers a gated request with the same
# card (200, ``code: feature_upgrade``), never an error, and nothing is run
# or charged. MCP routes never read it.

def _feature_gate_reason(cur, user_id):
    """"trial", "plus" or None. Any doubt reads as not gated (today's)."""
    conn = getattr(cur, "connection", None)
    if conn is None:
        return None
    try:
        import feature_gate
        return feature_gate.safe_reason(conn, user_id)
    except Exception as e:                                  # pragma: no cover
        print(f"[feature_gate] lookup failed for user {user_id}: {e}",
              flush=True)
        return None


def _feature_card(feature, why, conn=None):
    """The card with the server's own offer. ``conn``: the caller's
    connection (the concierge thread has no app context, and a context-less
    offer read would cache "Studio in Plus off" for the plan cards)."""
    import feature_gate
    try:
        if conn is not None:
            from credits import subscribe_offer_body
            offer = subscribe_offer_body(conn)
        else:
            offer = _subscribe_offer_body()
    except Exception as e:                                  # pragma: no cover
        print(f"[feature_gate] offer failed: {e}", flush=True)
        offer = None
    return feature_gate.card(feature, why, offer)


def _post_feature_card(cur, session_id, card, **extra):
    """The card as one assistant reply in the conversation; its id."""
    import feature_gate
    meta = {"kind": feature_gate.MESSAGE_KIND, "feature_upgrade": True,
            "feature": card.get("feature"), "reason": card.get("reason"),
            "title": card.get("title"), "text": card.get("text"),
            "plan_ids": card.get("plan_ids") or [],
            "outcome": feature_gate.OUTCOME}
    if card.get("subscription_offer"):
        meta["subscription_offer"] = card["subscription_offer"]
    meta.update({k: v for k, v in extra.items() if v is not None})
    cur.execute("""INSERT INTO chat_messages (session_id, role, content, meta)
                   VALUES (%s, 'assistant', %s, %s) RETURNING id""",
                (session_id, card.get("message") or card.get("title"),
                 Json(meta)))
    row = cur.fetchone() or {}
    return row.get("id") if isinstance(row, dict) else row[0]


def _feature_upgrade_body(card, **extra):
    """The 200 body of a refused gated request: the card, nothing run."""
    out = {"ok": False, "queued": False, "code": card["code"],
           "feature_upgrade": True, "feature": card.get("feature"),
           "upgrade": card}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def _held_feature_card(cur, user_id, session_id, plans_id, blocked, origin):
    """A request the subscribe wall held (ticket #11) that asks for a gated
    feature, of an account the gate now covers (it bought Plus, say): the
    upgrade card instead of the run. Posts the card, stamps the plans reply
    so neither the webhook nor the Studio runs it later, and returns the
    card; None when the request may run as before."""
    import feature_gate
    text = str((blocked or {}).get("text") or "")
    if not text.strip() and (blocked or {}).get("message_id"):
        text = _message_text(cur, int(blocked["message_id"])) or ""
    feature = (feature_gate.request_feature(text)
               or ("website_demo" if feature_gate.website_link(text)
                   else None))
    if not feature:
        return None
    why = _feature_gate_reason(cur, user_id)
    if not why:
        return None
    card = _feature_card(feature, why)
    request_id = (blocked or {}).get("message_id")
    _post_feature_card(cur, session_id, card,
                       request_message_id=(int(request_id)
                                           if request_id else None))
    cur.execute("""UPDATE chat_messages
                   SET meta = COALESCE(meta, '{}'::jsonb) || %s
                   WHERE id = %s
                     AND NOT (COALESCE(meta, '{}'::jsonb) ? 'replayed_at')""",
                (Json({"replayed_at": datetime.now(timezone.utc).isoformat(),
                       "replay_origin": origin,
                       "replay_refused": feature_gate.CODE}),
                 int(plans_id)))
    return card


def _feature_shown(user_id, project_id, card, surface):
    record_client_event(user_id, project_id, "feature_upgrade_shown",
                        detail={"feature": card.get("feature"),
                                "reason": card.get("reason"),
                                "surface": surface}, origin="server")


# ── TWO EDL VERSIONS CAN BE THE SAME VIDEO ───────────────────────────────────
#
# Splitting a clip is a keep-list rewrite that changes NOTHING you can see:
# [[0, 354.61]] split at 18.54 becomes [[0, 18.54], [18.54, 354.61]], which the
# renderer concatenates straight back into the same programme. But a version is
# a version, so it got its own full re-encode — 36 seconds of it on project 246,
# three times in four minutes, for frames that were already on the user's
# screen. Every manual cut in the studio is split-then-delete, so HALF of all
# preview work was rendering a picture identical to the one it replaced.
#
# Worse than the waste: the split's render and the delete's render finish
# seconds apart, and whichever asset id lands higher is the one that attaches.
# When the no-op won, the user's cut visibly did not happen.
#
# So a version's render is keyed on what the renderer will actually PRODUCE.
# Two versions with the same program signature share one encode.
#
# Contiguous keep spans merge — except when a transition is configured, because
# `timeline.transition_junctions` counts a junction per keep boundary and a
# split genuinely adds one (an `every_cut` whip pan would appear at the split).
# Everything else in the EDL is anchored in program or source time, never in
# segment indices, so merging cannot move it.
def _program_signature(edl):
    """Canonical form of what this EDL renders, ignoring differences that the
    renderer cannot express (currently: where the keep list is subdivided)."""
    try:
        e = wplan.canonical_program(edl)
    except (TypeError, ValueError):
        return None
    effects = e.get("effects") or {}
    if not (effects.get("transition") or {}):
        merged = []
        for span in (e.get("keep") or []):
            try:
                s, t = round(float(span[0]), 3), round(float(span[1]), 3)
            except (TypeError, ValueError, IndexError):
                return None            # malformed: never claim equivalence
            if merged and abs(merged[-1][1] - s) < 1e-3:
                merged[-1][1] = t
            else:
                merged.append([s, t])
        e["keep"] = merged
        # A split INSERT is the same no-op a split keep span is (round 61b):
        # _split_insert leaves head + tail co-located at one boundary, with the
        # tail's source_start_s continuing exactly where the head stops, and
        # list order playing head-then-tail — the renderer concatenates them
        # straight back into the clip they were. So merge content-continuous
        # neighbours before hashing, or every scissors click on a dropped-in
        # clip pays a full re-encode for a byte-identical programme. Only
        # ADJACENT-in-list pieces merge (list order is program order at a
        # shared boundary), only when every other field agrees, and never when
        # either half carries a motion — a Ken Burns move eases per BLOCK, so
        # two halves genuinely render differently from one whole. Skipped when
        # a transition is configured, same as the keep merge above: the
        # head/tail join is a junction the transition resolver can see.
        ins_in = e.get("inserts") or []
        if len(ins_in) >= 2:
            ins_out = [dict(ins_in[0])]
            for nxt in ins_in[1:]:
                prev = ins_out[-1]
                joins = False
                try:
                    if (abs(float(nxt.get("at_output_s"))
                            - float(prev.get("at_output_s"))) < 1e-3
                            and not prev.get("motion")
                            and not nxt.get("motion")
                            and all(prev.get(k) == nxt.get(k)
                                    for k in (set(prev) | set(nxt))
                                    if k not in ("id", "duration_s",
                                                 "source_start_s"))):
                        if nxt.get("kind") == "image":
                            joins = True
                        else:
                            s0 = float(prev.get("source_start_s") or 0.0)
                            s1 = float(nxt.get("source_start_s") or 0.0)
                            joins = abs(
                                s1 - (s0 + float(prev.get("duration_s") or 0.0))
                            ) < 0.005
                except (TypeError, ValueError):
                    joins = False
                if joins:
                    prev["duration_s"] = round(
                        float(prev.get("duration_s") or 0.0)
                        + float(nxt.get("duration_s") or 0.0), 3)
                else:
                    ins_out.append(dict(nxt))
            e["inserts"] = ins_out
    try:
        return wschemas.edl_signature(e)
    except Exception:
        return None


def _preview_twin(cur, project_id, edl, exclude_version=None):
    """The id of an existing preview render that already shows this exact
    programme, or None. Lets a split, an undo/redo, or a re-applied edit attach
    an encode that already exists instead of paying for it again."""
    sig = _program_signature(edl)
    if not sig:
        return None
    cur.execute("""SELECT id, meta FROM assets
                   WHERE project_id = %s AND kind = 'render'
                   ORDER BY id DESC LIMIT 200""", (project_id,))
    renders = cur.fetchall()
    best = {}
    for r in renders:
        m = r.get("meta") or {}
        if m.get("variant") != "preview":
            continue
        try:
            v = int(m.get("edl_version"))
        except (TypeError, ValueError):
            continue
        if v == exclude_version:
            continue
        best.setdefault(v, r["id"])       # rows come newest-first
    if not best:
        return None
    cur.execute("""SELECT version, json FROM edls
                   WHERE project_id = %s AND version = ANY(%s)""",
                (project_id, list(best.keys())))
    for row in cur.fetchall():
        if _program_signature(row["json"]) == sig:
            return best[row["version"]]
    return None


def _adopt_preview(cur, project_id, twin_id, version):
    """Point a new EDL version at an existing preview encode of the same
    programme. The row is a pointer at the same storage key, not a copy: no
    bytes move, and reused_from_asset_id stays canonical (an alias of an
    alias still names the asset that owns the bytes) so the studio can tell
    in one comparison that the object on screen has not changed."""
    cur.execute("""SELECT storage_key, bytes, duration_s, width, height,
                          fps, meta
                   FROM assets WHERE id = %s""", (twin_id,))
    src = cur.fetchone()
    meta = dict(src["meta"] or {})
    meta.update({"edl_version": version, "variant": "preview",
                 "reused_from_asset_id":
                     meta.get("reused_from_asset_id") or twin_id})
    cur.execute("""INSERT INTO assets (project_id, kind, storage_key,
                                       bytes, duration_s, width,
                                       height, fps, meta)
                   VALUES (%s,'render',%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (project_id, src["storage_key"], src["bytes"],
                 src["duration_s"], src["width"], src["height"],
                 src["fps"], Json(meta)))
    return cur.fetchone()["id"]


def _branch_edl(cur, session_id, project_id, base_row):
    """Append a copy of an older version as the new newest — "go back and
    continue from here", the same append-only branch the user-op route has
    done since round 59, now available to a chat message sent while the user
    is viewing an older state. Returns the new version number.

    The copy means the worker's latest_edl() IS the state the user was
    looking at when they typed — without it the agent edited the newest
    version while the user watched an older one, and the reply described a
    timeline the user could not see."""
    cur.execute("""INSERT INTO edls (project_id, version, json, created_by)
                   VALUES (%s, (SELECT COALESCE(MAX(version), 0) + 1
                                FROM edls WHERE project_id = %s),
                           %s, 'user') RETURNING version""",
                (project_id, project_id, Json(base_row["json"])))
    version = cur.fetchone()["version"]
    # Queued previews of older versions are already worthless — same sweep,
    # same reasoning as the user-op route below.
    cur.execute("""UPDATE video_jobs
                      SET state = 'done', result = %s, updated_at = NOW()
                    WHERE project_id = %s AND type = 'preview'
                      AND state = 'queued'
                      AND (payload->>'edl_version')::int < %s""",
                (Json({"superseded_by": version}), project_id, version))
    # The state being branched to was on the user's screen, so its encode
    # almost always exists — adopt it and the player never has to reload.
    twin = _preview_twin(cur, project_id, base_row["json"],
                         exclude_version=version)
    if twin is not None:
        _adopt_preview(cur, project_id, twin, version)
    # NO chat message (round 67). This used to write "you → EDL vN: went back
    # to edit state vX and continued from there" into the chat, and the studio
    # showed its own "editing from an earlier state" banner on top — the owner:
    # "weird words appear at the chat area … remove all of those, I don't want
    # 1000 things in the chat". The branch itself is fully recorded in the edls
    # table (created_by + version lineage); the chat is for the conversation.
    return version


# ------------------------------------------------------------------ #
#  Who pays for the encode, and when (round 60)                        #
# ------------------------------------------------------------------ #
#
# A preview is a full re-encode of the whole programme — 33 to 65 seconds each
# on project 246. That session was scissors, delete, scissors, delete, and it
# bought SIXTEEN of them (~11 minutes of ffmpeg) to arrive at one video; every
# render but the last showed a timeline the user had already changed. Since
# round 58 the studio plays a timing edit itself, off the proxy, in the time it
# takes to click — so the encode does not have to happen per click. It has to
# happen ONCE, on the state the user stops at.
#
# The two rules below are the whole mechanism, and they are deliberately
# separate: one decides what a write does, the other decides what the poll's
# safety net does, and it was the safety net that would have quietly undone the
# saving (exactly as it once re-queued the render an adopted twin had avoided).

def _preview_plan(twin, defer):
    """'adopt' | 'enqueue' | 'defer' for one user EDL write.

    An existing encode of the same programme is ALWAYS adopted, deferral or
    not: it costs nothing, no bytes move, and it is the exact picture rather
    than a draft. Only a write that would otherwise start a fresh encode can be
    deferred, and only because the client said it can show the edit meanwhile.
    """
    if twin is not None:
        return "adopt"
    return "defer" if defer else "enqueue"


def _obsolete_failed_preview_retry(requested_version, latest_version,
                                   failed_before, newer_render_exists):
    """Reject a retry of old failed media once a newer render exists."""
    try:
        older = int(requested_version) < int(latest_version)
    except (TypeError, ValueError):
        return False
    return bool(older and failed_before and newer_render_exists)


def _obsolete_failed_render_version(cur, project_id, version):
    """Return the current version when an old failed render must stay dead."""
    cur.execute("""SELECT MAX(version) AS version FROM edls
                   WHERE project_id = %s""", (project_id,))
    latest_version = (cur.fetchone() or {}).get("version") or version
    if version >= latest_version:
        return None
    cur.execute("""SELECT 1 FROM video_jobs
                   WHERE project_id = %s
                     AND type IN ('preview', 'final')
                     AND state = 'failed'
                     AND payload->>'edl_version' ~ '^[0-9]+$'
                     AND (payload->>'edl_version')::int = %s
                   LIMIT 1""", (project_id, version))
    failed_before = cur.fetchone() is not None
    cur.execute("""SELECT 1 FROM assets
                   WHERE project_id = %s AND kind = 'render'
                     AND meta->>'variant' IN ('preview', 'final')
                     AND meta->>'edl_version' ~ '^[0-9]+$'
                     AND (meta->>'edl_version')::int > %s
                   LIMIT 1""", (project_id, version))
    newer_render_exists = cur.fetchone() is not None
    if _obsolete_failed_preview_retry(
            version, latest_version, failed_before, newer_render_exists):
        return latest_version
    return None


def _agent_version_orphaned(turn_state, mcp_state, edl_aged):
    """Is an agent-made newest version ORPHANED — nothing left that will ever
    render it? (round 94)

    Two owners can be responsible for rendering an agent-made version: the
    agent turn that wrote it (renders inline, or the worker auto-renders at
    turn end), and an MCP session (the outside model calls render_preview
    itself, between tool calls that leave NO live job row). So:

      * newest agent_turn FAILED — the round-67b case: killed mid-flight,
        nothing to race, heal immediately;
      * otherwise, only when NEITHER lane has a live job AND the version has
        sat unrendered past a grace window (edl_aged) — an MCP model usually
        renders within its next call, and healing at poll cadence would race
        it; 45s of bar-then-heal is the worst case, where before this the
        bar spun forever (a remove_erase written over MCP left project 372's
        studio on "Updating your preview…" with zero jobs anywhere).
    """
    if turn_state == "failed":
        return True
    if "queued" in (turn_state, mcp_state) or \
            "running" in (turn_state, mcp_state):
        return False
    return bool(edl_aged)


def _should_heal_preview(edl, indexed, drafting, agent_orphaned=False):
    """Should this poll enqueue a preview for the newest EDL?

    The heal exists because the current edit must always have a render on the
    way — any path that fails to enqueue leaves the studio waiting on something
    nobody will ever request, with no error to see and no button to press.

    `drafting` is the version the polling client says it is showing as a draft
    and will ask a render for itself. Suppressing exactly that version is what
    makes deferral possible at all: the heal runs every 2 seconds, so without
    this it would re-queue the encode the deferral exists to coalesce, one poll
    later. Scoped to ONE version and to a client that keeps saying so — the
    moment a tab closes, navigates, or edits again it stops sending it and the
    net is back.

    `agent_orphaned` (rounds 67b + 94): agent-made versions are normally
    their writer's responsibility — a turn renders its preview (or the
    worker auto-renders), an MCP session calls render_preview itself. The
    flag says NOTHING will ever render this one: the newest turn was killed
    mid-flight (project 298, job 1614 — a user watched "Updating your
    preview…" forever over a stale video), or the version was written
    outside any turn (the MCP surface) and has sat unrendered with both
    lanes idle past the grace window (project 372, round 94 — same
    forever-bar, zero jobs anywhere). See _agent_version_orphaned.
    """
    if not edl or not indexed:
        return False
    if _empty_canvas(edl.get("json") or {}):
        return False
    if edl["created_by"] != "user" and not agent_orphaned:
        return False
    return drafting != edl["version"]


def _empty_canvas(edl):
    return wschemas.is_canvas_program(edl) and not edl.get("inserts")


# ------------------------------------------------------------------ #
#  Health — lets the frontend know which pieces are configured        #
# ------------------------------------------------------------------ #

@video_bp.route("/video/health", methods=["GET"])
def video_health():
    return jsonify({
        "ok": True,
        "storage_configured": storage.is_configured(),
        "llm_configured": bool(provider_creds.key("OPENAI_API_KEY")),
    })


@video_bp.route("/video/limits", methods=["GET"])
def video_limits():
    """What the studio is allowed to upload. Deliberately unauthenticated and
    deliberately the ONLY place the numbers come from.

    The studio used to carry its own `2 * 1024 * 1024 * 1024` literal, so the
    server's cap and the cap a user actually hit were two different values that
    nobody had to keep in step. Raising MAX_UPLOAD_GB on Render would have
    changed nothing anyone could see.
    """
    return jsonify(storage.upload_limits())


# ------------------------------------------------------------------ #
#  Projects                                                            #
# ------------------------------------------------------------------ #

@video_bp.route("/projects", methods=["POST"])
@token_required
def create_project(user_id):
    data = request.get_json() or {}
    title = (data.get("title") or "").strip() or "Untitled project"
    with vdb() as conn:
        # DELIBERATELY UNGATED (round 49). Creating a project and uploading a
        # video are now free for everyone; the wall is the agent TURN, and
        # nothing before it. See plan_gate.py — the gate used to stand here and
        # at /uploads, which meant a new account met a pricing page before it
        # had shown us a single frame. The card that asks for the trial now
        # arrives AFTER indexing, and it can describe the user's own video.
        cur = conn.cursor()
        cur.execute("INSERT INTO chat_sessions (user_id, title) VALUES (%s, %s) RETURNING id",
                    (int(user_id), title))
        session_id = cur.fetchone()["id"]
        cur.execute("""INSERT INTO projects (user_id, title, chat_session_id)
                       VALUES (%s, %s, %s) RETURNING id, title, created_at""",
                    (int(user_id), title, session_id))
        p = cur.fetchone()
    return jsonify({"project": {"id": p["id"], "title": p["title"],
                                "created_at": p["created_at"].isoformat()}}), 201


@video_bp.route("/projects", methods=["GET"])
@token_required
def list_projects(user_id):
    with vdb() as conn:
        cur = conn.cursor()
        # Children (kind='short') never clutter the list — they live on their
        # parent's Shorts board; the parent row carries their count instead.
        cur.execute("""
            SELECT p.id, p.title, p.created_at, p.kind,
                   EXISTS (SELECT 1 FROM assets a
                           WHERE a.project_id = p.id AND a.kind = 'original')
                       AS has_video,
                   (SELECT COUNT(*) FROM projects c
                    WHERE c.parent_project_id = p.id) AS shorts_count
            FROM projects p
            WHERE p.user_id = %s AND p.parent_project_id IS NULL
            ORDER BY p.id DESC
            LIMIT 100
        """, (int(user_id),))
        rows = cur.fetchall()
    return jsonify({"projects": [
        {"id": r["id"], "title": r["title"], "has_video": r["has_video"],
         "kind": r["kind"], "shorts_count": r["shorts_count"],
         "created_at": r["created_at"].isoformat()} for r in rows
    ]})


@video_bp.route("/projects/<int:project_id>", methods=["GET"])
@token_required
def get_project(user_id, project_id):
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404

        cur.execute("""SELECT * FROM assets WHERE project_id = %s
                       ORDER BY id DESC LIMIT 200""", (project_id,))
        assets = cur.fetchall()

        original = _active_original(cur, project_id)
        indexed = bool(original and _index_row(cur, original["sha256"]))

        edl = _latest_edl(cur, project_id)

        # Latest job of each type, so the client can drive progress UI.
        cur.execute("""
            SELECT DISTINCT ON (type) id, type, state, progress, error,
                   payload, result, updated_at
            FROM video_jobs WHERE project_id = %s
            ORDER BY type, id DESC
        """, (project_id,))
        jobs = {r["type"]: {
            "id": r["id"], "state": r["state"], "progress": r["progress"],
            "error": r["error"], "payload": r["payload"], "result": r["result"],
            "updated_at": r["updated_at"].isoformat(),
        } for r in cur.fetchall()}

    return jsonify({
        "project": {"id": p["id"], "title": p["title"],
                    "created_at": p["created_at"].isoformat()},
        "assets": [_asset_out(a) for a in assets],
        "video": _asset_out(original) if original else None,
        "indexed": indexed,
        "media_purged": _media_purged(original),
        "latest_edl": ({"version": edl["version"], "json": edl["json"],
                        "created_by": edl["created_by"]} if edl else None),
        "jobs": jobs,
    })


@video_bp.route("/projects/<int:project_id>/title", methods=["PATCH"])
@token_required
def rename_project(user_id, project_id):
    title = ((request.get_json() or {}).get("title") or "").strip()
    if not title:
        return jsonify({"error": "title required"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        cur.execute("UPDATE projects SET title = %s WHERE id = %s",
                    (title[:120], project_id))
    return jsonify({"ok": True})


def _delete_project_rows(cur, project_id, session_id):
    """Delete every DB row for a project (child rows first). The sha-keyed
    `indexes` row has a NOT NULL project_id with ON DELETE CASCADE, so it is
    OWNED by whichever project first built it — a plain DELETE-if-unshared is
    defeated because deleting the owner cascades the row away regardless. So
    when another project still references the same source file, we RE-POINT the
    index to a surviving project before the cascade; unshared indexes cascade
    away naturally (nobody needs them)."""
    cur.execute("""SELECT DISTINCT sha256 FROM assets
                   WHERE project_id = %s AND kind = 'original'
                     AND sha256 IS NOT NULL""", (project_id,))
    shas = [r["sha256"] for r in cur.fetchall()]
    # Re-point shared indexes to a surviving sharer BEFORE deleting this
    # project's assets/rows, so the ON DELETE CASCADE can't take a row another
    # project still needs.
    for sha in shas:
        cur.execute("""SELECT project_id FROM assets
                       WHERE sha256 = %s AND kind = 'original'
                         AND project_id <> %s LIMIT 1""", (sha, project_id))
        keeper = cur.fetchone()
        if keeper:
            cur.execute("""UPDATE indexes SET project_id = %s
                           WHERE video_sha256 = %s AND project_id = %s""",
                        (keeper["project_id"], sha, project_id))

    cur.execute("DELETE FROM llm_calls WHERE project_id = %s", (project_id,))
    # job_credits is an account billing ledger and the durable exactly-once
    # claim for a completed turn. Project deletion removes creative content,
    # not financial audit history; account deletion still removes these rows.
    # Keeping the claim also prevents a delayed executor response from ever
    # manufacturing a second debit after the project rows disappear.
    cur.execute("DELETE FROM video_jobs WHERE project_id = %s", (project_id,))
    cur.execute("DELETE FROM edls WHERE project_id = %s", (project_id,))
    cur.execute("DELETE FROM assets WHERE project_id = %s", (project_id,))
    if session_id:
        cur.execute("DELETE FROM chat_messages WHERE session_id = %s",
                    (session_id,))
    cur.execute("DELETE FROM projects WHERE id = %s", (project_id,))
    if session_id:
        cur.execute("DELETE FROM chat_sessions WHERE id = %s", (session_id,))


def _shared_upload_keys(cur, keys):
    """Which of ``keys`` a remaining project still needs: its own row, or a
    recognised re-upload whose copy is not made yet (meta.dedup_src; an
    account on the wall has no copy until checkout)."""
    keys = [k for k in keys if k]
    if not keys:
        return set()
    cur.execute("""SELECT storage_key AS key FROM assets
                   WHERE storage_key = ANY(%s)
                   UNION
                   SELECT meta->>'dedup_src' FROM assets
                   WHERE meta->>'upload_state' = 'pending'
                     AND meta->>'dedup_src' = ANY(%s)""", (keys, keys))
    return {r["key"] for r in cur.fetchall()}


@video_bp.route("/projects/<int:project_id>", methods=["DELETE"])
@token_required
def delete_project(user_id, project_id):
    """Delete a project and ALL of its data — every DB row AND every stored
    object. The DB deletion is committed FIRST, then storage is wiped: an
    irreversible R2 delete must never run before a transaction that might roll
    back (that would leave a live project whose media is destroyed). Any object
    that outlives a failed storage pass is orphaned and moppable — exactly what
    'DB rows are the source of truth' means."""
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        # Generated shorts are CHILD projects: their rows die with the parent
        # (FK CASCADE), but storage deletion is prefix-per-project, so their
        # ids must be collected BEFORE the rows vanish or their renders would
        # be orphaned objects forever.
        cur.execute("SELECT id, chat_session_id FROM projects "
                    "WHERE parent_project_id = %s", (project_id,))
        children = cur.fetchall()
        family_ids = [project_id] + [c["id"] for c in children]
        # A running index/render would re-create R2 objects after the wipe,
        # leaving orphaned copies of the user's (now 'deleted') media — and a
        # child's render is exactly that kind of job, so the whole family
        # counts.
        cur.execute("""SELECT 1 FROM video_jobs WHERE project_id = ANY(%s)
                       AND state IN ('queued','running') LIMIT 1""",
                    (family_ids,))
        if cur.fetchone():
            return jsonify({"error": "This project has an operation in "
                                     "progress — try deleting it in a moment.",
                            "code": "busy"}), 409
        # A completed edit can carry a short-lived durable accounting repair
        # flag after a transient SQL/schema error. Deleting its project would
        # erase the llm_calls needed to price the turn and the job fallback
        # needed to materialize the subscribe marker. The worker janitor
        # repairs these idempotently every minute; keep the project for that
        # bounded window instead of turning a delete race into a free/unmarked
        # terminal job.
        cur.execute("""SELECT 1 FROM video_jobs
                        WHERE project_id = ANY(%s) AND state = 'done'
                          AND (result->>'billing_pending' = 'true'
                               OR result->>'qualification_pending' = 'true')
                        LIMIT 1""", (family_ids,))
        if cur.fetchone():
            return jsonify({"error": "This project just finished and its "
                                     "accounting is being finalized — try "
                                     "deleting it again in a moment.",
                            "code": "accounting_pending"}), 409
        cur.execute("""SELECT storage_key, meta->>'dedup_src' AS src
                       FROM assets WHERE project_id = ANY(%s)
                         AND kind = 'original'""", (family_ids,))
        uploads = cur.fetchall()
        for c in children:
            _delete_project_rows(cur, c["id"], c["chat_session_id"])
        _delete_project_rows(cur, project_id, p["chat_session_id"])
        # P0 #3576 / #1590 (24 Dec 2026): a customer deleted a project and put
        # the same video in a new one. /uploads/dedup had just promised the
        # new project this project's file, and the wipe below took it: three
        # analyses failed and the player had nothing to load. Read after the
        # row deletes: they wait for a dedup that is being written, which
        # holds the upload's row.
        own = {u["storage_key"] for u in uploads}
        borrowed = {u["src"] for u in uploads if u["src"]} - own
        needed = _shared_upload_keys(cur, own | borrowed)
        # A file an earlier delete kept for this project goes with it.
        leftover = borrowed - needed
    # DB deletion has committed. Now wipe storage (best-effort; orphans moppable).
    objects_deleted = 0
    try:
        if storage.is_configured():
            for pid in family_ids:
                objects_deleted += storage.delete_project_objects(
                    pid, keep=needed)
            for key in leftover:
                storage.delete_key(key)
                objects_deleted += 1
    except Exception as e:
        print(f"[delete_project] object delete failed for {project_id}: {e}")
    return jsonify({"ok": True, "objects_deleted": objects_deleted})


@video_bp.route("/projects/<int:project_id>/messages/<int:message_id>/feedback",
                methods=["POST"])
@token_required
def message_feedback(user_id, project_id, message_id):
    """Thumbs up/down on an assistant reply — the ground-truth training signal
    (Q2). Stored on the message meta; polling/admin can read it back. Passing
    rating=null clears it."""
    rating = (request.get_json() or {}).get("rating")
    if rating not in ("up", "down", None):
        return jsonify({"error": "rating must be 'up', 'down' or null"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""SELECT id, role FROM chat_messages
                       WHERE id = %s AND session_id = %s""",
                    (message_id, p["chat_session_id"]))
        m = cur.fetchone()
        if not m or m["role"] != "assistant":
            return jsonify({"error": "Message not found"}), 404
        cur.execute("""UPDATE chat_messages
                       SET meta = COALESCE(meta, '{}'::jsonb) || %s::jsonb
                       WHERE id = %s""",
                    (Json({"feedback": rating}), message_id))
    return jsonify({"ok": True, "rating": rating})


# ------------------------------------------------------------------ #
#  Uploads — presigned, direct to object storage                       #
# ------------------------------------------------------------------ #

@video_bp.route("/projects/<int:project_id>/uploads", methods=["POST"])
@token_required
def create_upload(user_id, project_id):
    if not storage.is_configured():
        return jsonify({"error": "Video storage is not configured yet"}), 503

    data = request.get_json() or {}
    filename = data.get("filename") or ""
    nbytes = data.get("bytes")
    kind = data.get("kind") or "original"
    if kind not in ("original", "music", "image", "clip", "proxy"):
        return jsonify({"error": "kind must be original, music, image, "
                                 "clip or proxy"}), 400
    if kind == "proxy" and not storage.PROXY_FIRST_UPLOADS:
        # The studio reads this off /video/limits and never asks, but a stale
        # bundle in an open tab would. Refuse here too rather than accept bytes
        # the indexer is not yet deployed to understand.
        return jsonify({"error": "Prepared uploads are not enabled"}), 400

    # A STAGED video (round 84's tray) may become the project's MAIN footage.
    # Both lanes intentionally share the full video-file cap; keep this alias
    # for compatibility with servers deployed before that contract unified.
    staged = bool(data.get("staged"))
    try:
        ext, content_type = storage.validate_upload(
            filename, nbytes, "original" if (staged and kind == "clip")
            else kind)
    except ValueError as e:
        # Recorded server-side as well as client-side: this is the twin of the
        # studio's own pre-flight check, and it is the copy that survives a
        # user closing the tab the instant their file is refused.
        record_client_event(user_id, project_id, "upload_rejected", detail={
            "reason": str(e), "filename": filename, "bytes": nbytes,
            "kind": kind, "stage": "presign"}, origin="server")
        return jsonify({"error": str(e)}), 400

    with vdb() as conn:
        cur = conn.cursor()
        project = _project_for_user(cur, project_id, user_id)
        if not project:
            return jsonify({"error": "Project not found"}), 404
        # The first source upload is the conversion proof: accept its bytes,
        # persist it, and acknowledge it in chat without booting an executor.
        # Once that proof exists, stop before minting another presigned URL.
        # This makes a dismissed card cheap and idempotent instead of allowing
        # repeated multi-GB transfers while the account remains locked.
        cur.execute("""SELECT 1 FROM assets
                       WHERE project_id = %s AND kind = 'original'
                       LIMIT 1""", (project_id,))
        if cur.fetchone() and _more_uploads_walled(cur, user_id,
                                                   project_id):
            body = dict(_subscribe_offer_body())
            body["error"] = _no_plan_message(_UPLOAD_SUBSCRIPTION_MESSAGE)
            body["subscribe_gated"] = True
            return jsonify(body), 402

    try:
        out = _transfer_of_content(project_id, kind, ext, nbytes, content_type,
                                   data.get("content_id"))
        if out is None:
            key = storage.new_original_key(project_id, ext, kind)
            # Multipart at every size while the hand-off is on: a single PUT
            # has no upload id, so a page that goes away mid-transfer could
            # not hand it to the browser (#883).
            out = storage.presign_upload(
                key, nbytes, content_type,
                always_multipart=upload_handoff.enabled())
    except Exception as e:
        current_app.logger.exception("presign failed")
        body, status = storage.upload_error(e, "Could not prepare upload")
        return jsonify(body), status
    out["kind"] = kind
    # How big a file we could take through our own servers if this browser
    # turns out not to be able to reach storage directly. Carried on the
    # presign so the client always knows without a second request — and so it
    # can say "too big to route through us, try a different network" up front
    # instead of after a 4 GB upload earns a 413.
    out["relay_max_bytes"] = storage.RELAY_MAX_BYTES
    upload_handoff.attach(out, user_id, project_id, kind, nbytes)
    if out.get("resumed") or out.get("assembled"):
        # The same bytes, already part way up: this is not a new upload.
        record_client_event(user_id, project_id, "upload_resumed", detail={
            "filename": filename, "bytes": nbytes, "kind": kind,
            "assembled": bool(out.get("assembled")), "by_content": True,
            "parts_done": len(out.get("completed_parts") or []),
            "n_parts": len(out.get("part_urls") or []),
            "bytes_done": out.get("bytes_done")}, origin="server")
        return jsonify(out)
    # The one beacon that is NOT a failure. Without a start there is no
    # denominator: an upload that dies mid-transfer looks identical to one that
    # was never attempted, and "how many big uploads never finish" is the
    # question this whole surface exists to answer.
    record_client_event(user_id, project_id, "upload_started", detail={
        "filename": filename, "bytes": nbytes, "kind": kind,
        "mode": out.get("mode"),
        # The transfer's shape, so "why was this one slow" is answerable from
        # this row alone — the 2026-07-31 investigation had to infer "single
        # PUT, one TCP stream" from the absence of these fields.
        **({"part_size": out.get("part_size"),
            "n_parts": len(out.get("part_urls") or [])}
           if out.get("mode") == "multipart" else {})}, origin="server")
    return jsonify(out)


def _transfer_of_content(project_id, kind, ext, nbytes, content_type,
                         content_id):
    """Continue these bytes where they stopped, or give them a key that can.

    Account 2837 renamed a 7.8 GB file with 5.47 GB of it in storage, and the
    pick started from zero: nothing tied the parts to the file but a name in
    one browser's localStorage. content_id is the hash of the file's two ends
    (the same one /uploads/dedup compares), so the key follows the bytes and
    storage's own list of open uploads answers from any browser, under any
    name. None when there is no usable id or this content already landed in
    the project: then the caller mints an ordinary key, as it always did."""
    content_id = str(content_id or "").strip().lower()
    if kind == "proxy" or len(content_id) != 64 or \
            not all(c in "0123456789abcdef" for c in content_id) or \
            int(nbytes) <= storage.SINGLE_PUT_LIMIT:
        return None
    stem = storage.content_key_stem(project_id, kind, content_id, nbytes)
    found = storage.find_open_upload(stem)
    if found:
        # A start is never a running transfer: another open upload of these
        # bytes in this project that holds more of them is the one to carry
        # on (#883, user 3624: 231 parts under a key the browser forgot).
        found = storage.fuller_twin(found[0], found[1], int(nbytes)) or found
        try:
            return storage.resume_multipart(found[0], found[1], int(nbytes),
                                            content_type)
        except storage.UploadGone:
            pass
        except Exception:  # noqa: BLE001 — continuing is a saving, never a gate
            current_app.logger.warning("could not continue %s", found[0])
    key = stem + ext
    with vdb() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT 1 FROM assets WHERE project_id = %s
                       AND storage_key = %s LIMIT 1""", (project_id, key))
        if cur.fetchone():
            return None
    if storage.head_bytes(key, fast=True) == int(nbytes):
        # Every part arrived and the tab died before /uploads/complete.
        return {"mode": "multipart", "storage_key": key, "upload_id": None,
                "assembled": True, "part_urls": [], "completed_parts": [],
                "content_type": content_type}
    return storage.presign_upload(key, int(nbytes), content_type)


def _upload_key_for_project(key, kind, project_id):
    """The prefix check create_upload's keys pass (and nothing else)."""
    prefix = storage.KEY_PREFIX.get(kind, "originals")
    return bool(key) and key.startswith(f"{prefix}/{project_id}/") \
        and ".." not in key


def _gate_refuses_more_uploads(cur, project_id, user_id, key):
    """create_upload's wall, unchanged: once a project holds an original, a
    subscribe-gated account mints no further transfers. A transfer that IS
    that original (a pending proxy-first original, same key) carries on."""
    cur.execute("""SELECT storage_key FROM assets
                   WHERE project_id = %s AND kind = 'original'""",
                (project_id,))
    keys = [r["storage_key"] for r in cur.fetchall() or []]
    if not keys or key in keys:
        return False
    return _more_uploads_walled(cur, user_id, project_id)


def _trial_allows_more(cur, user_id, project_id):
    """The trial project of an unsubscribed account still has allowance:
    the owner's rule (8 Nov) is no paywall before Download or before the
    trial runs out, so its extra clips are accepted like a payer's. The same
    test a trial request passes (free_trial.request_allowance). A lookup
    failure keeps the wall."""
    try:
        cur.execute("SAVEPOINT trial_more_uploads")
        import free_trial
        ok = bool((free_trial.request_allowance(cur, user_id, project_id)
                   or {}).get("allowed"))
        cur.execute("RELEASE SAVEPOINT trial_more_uploads")
        return ok
    except Exception as e:                                  # pragma: no cover
        try:
            cur.execute("ROLLBACK TO SAVEPOINT trial_more_uploads")
            cur.execute("RELEASE SAVEPOINT trial_more_uploads")
        except Exception:
            pass
        print(f"[free_trial] allowance lookup failed for project "
              f"{project_id}: {e}", flush=True)
        return False


def _more_uploads_walled(cur, user_id, project_id):
    """A project that holds its original takes no further transfer from a
    subscribe-gated account, unless it is that account's trial project with
    allowance left (p5565, 8 Nov: a trial with $0.40 left was refused two
    clips with "Upgrade to start editing it")."""
    if not _subscribe_gate_applies(cur, user_id):
        return False
    return not _trial_allows_more(cur, user_id, project_id)


@video_bp.route("/projects/<int:project_id>/uploads/resume", methods=["POST"])
@token_required
def resume_upload(user_id, project_id):
    """Carry on a multipart upload from the parts storage already holds.

    The studio keeps {storage_key, upload_id, part_size} for every transfer
    it starts. After a reload, a closed tab, a sleeping laptop or a dropped
    network it asks here instead of starting over; storage.resume_multipart
    lists what arrived and presigns only the rest (with fresh URLs, so a
    transfer slower than the presign window also carries on). 51 users in 60
    days started a video upload that never landed, and 33 restarted the same
    file from zero.

    Answers 410 {gone: true} when the upload id no longer exists: the studio
    then starts a fresh upload of the same file, exactly what it did before.
    """
    if not storage.is_configured():
        return jsonify({"error": "Video storage is not configured yet"}), 503
    data = request.get_json() or {}
    key = str(data.get("storage_key") or "")
    upload_id = str(data.get("upload_id") or "").strip()
    kind = data.get("kind") or "original"
    filename = data.get("filename") or ""
    nbytes = data.get("bytes")
    if kind not in ("original", "music", "image", "clip", "proxy"):
        return jsonify({"error": "unsupported kind"}), 400
    if not _upload_key_for_project(key, kind, project_id):
        return jsonify({"error": "storage_key does not belong to this "
                                 "project"}), 400
    staged = bool(data.get("staged"))
    try:
        _ext, content_type = storage.validate_upload(
            filename, nbytes, "original" if (staged and kind == "clip")
            else kind)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        if _gate_refuses_more_uploads(cur, project_id, user_id, key):
            body = dict(_subscribe_offer_body())
            body["error"] = _no_plan_message(_UPLOAD_SUBSCRIPTION_MESSAGE)
            body["subscribe_gated"] = True
            return jsonify(body), 402
        pending = None
        if not upload_id:
            # Only a proxy-first original still waiting for its bytes may be
            # resumed without its upload id: its key is on the asset row,
            # the id was only in the tab that is gone.
            cur.execute("""SELECT id, bytes, meta FROM assets
                           WHERE project_id = %s AND kind = 'original'
                             AND storage_key = %s
                           ORDER BY id DESC LIMIT 1""", (project_id, key))
            pending = cur.fetchone()
            if not pending or (pending.get("meta") or {}).get(
                    "upload_state") != "pending":
                return jsonify({"error": "upload_id is required"}), 400
            if pending.get("bytes") and int(pending["bytes"]) != int(nbytes):
                return jsonify({
                    "error": "That is a different file from the one this "
                             "project is waiting for (the sizes differ). "
                             "Select the original you uploaded.",
                    "code": "different_file"}), 409
    def _fresh_to_same_key():
        # Nothing of it is left in storage (never sent, or the bucket expired
        # the parts): a fresh transfer to the SAME key, which the deferred
        # original's /uploads/original-ready completes as usual.
        if storage.head_bytes(key) == int(nbytes):
            return {"mode": "multipart", "storage_key": key,
                    "upload_id": None, "assembled": True, "part_urls": [],
                    "completed_parts": [], "content_type": content_type}
        fresh = storage.presign_upload(key, int(nbytes), content_type)
        fresh["resumed"] = False
        fresh["completed_parts"] = []
        return fresh

    try:
        if pending is not None:
            upload_id = storage.find_multipart_upload(key)
        if not upload_id:
            out = _fresh_to_same_key()
        else:
            try:
                out = storage.resume_multipart(
                    key, upload_id, int(nbytes), content_type,
                    part_size=data.get("part_size"))
                # Only a Studio carrying an upload ON (adopt), never a URL
                # refresh under a running transfer: another open upload of
                # the same bytes here that holds more of them takes over
                # (#883, user 3624: 231 parts under a forgotten key).
                if data.get("adopt") and pending is None and \
                        kind != "proxy" and out.get("upload_id"):
                    twin = storage.fuller_twin(key, upload_id, int(nbytes),
                                               data.get("part_size"))
                    if twin and _upload_key_for_project(twin[0], kind,
                                                        project_id):
                        try:
                            took = storage.resume_multipart(
                                twin[0], twin[1], int(nbytes), content_type,
                                part_size=data.get("part_size"))
                            took["adopted_from"] = key
                            out = took
                        except Exception:  # noqa: BLE001 — keep our own
                            pass
            except storage.UploadGone:
                if pending is None:
                    raise
                out = _fresh_to_same_key()
    except storage.UploadGone:
        return jsonify({"error": "That upload can no longer be resumed; "
                                 "starting it again.", "gone": True}), 410
    except Exception as e:
        current_app.logger.exception("resume failed")
        body, status = storage.upload_error(e, "Could not resume the upload")
        return jsonify(body), status
    out["kind"] = kind
    out["relay_max_bytes"] = storage.RELAY_MAX_BYTES
    upload_handoff.attach(out, user_id, project_id, kind, nbytes)
    record_client_event(user_id, project_id, "upload_resumed", detail={
        "filename": filename, "bytes": nbytes, "kind": kind,
        "assembled": bool(out.get("assembled")),
        "parts_done": len(out.get("completed_parts") or []),
        "n_parts": len(out.get("part_urls") or []),
        "bytes_done": out.get("bytes_done"),
        "bytes_in_pieces": sum((out.get("kept_pieces") or {}).values()),
        **({"adopted_from": out["adopted_from"]}
           if out.get("adopted_from") else {})}, origin="server")
    return jsonify(out)


def _landed_upload_asset(cur, project_id, key):
    """The id of the asset this upload already became, or None.

    A deferred original (upload_state 'pending') has its row before its
    bytes, so it has not landed: its transfer is still the real one."""
    cur.execute("""SELECT id, meta FROM assets
                   WHERE project_id = %s AND storage_key = %s
                   ORDER BY id DESC LIMIT 1""", (project_id, key))
    row = cur.fetchone()
    if not row or (row.get("meta") or {}).get("upload_state") == "pending":
        return None
    return row["id"]


def _landed_then_removed(cur, project_id, key):
    """True when this upload landed and its clip was taken out again.

    #2145 (30 Nov 2026): a clip landed, the customer removed it from the
    tray (row and object deleted), and 97 s later the background handoff
    finished the same upload a second time. With no row and no object that
    read as a lost file, and was reported as a failed upload."""
    cur.execute("""SELECT 1 AS landed FROM client_events
                   WHERE project_id = %s AND kind = 'upload_landed'
                     AND detail->>'origin' = 'server'
                     AND detail->>'storage_key' = %s
                   LIMIT 1""", (project_id, key))
    return cur.fetchone() is not None


def _relay_part_landed(user_id, project_id, part_number, asset_id, when):
    record_client_event(user_id, project_id, "upload_relay_landed", detail={
        "asset_id": asset_id, "part_number": part_number, "when": when},
        origin="server")
    return jsonify({"ok": True, "part_number": part_number,
                    "etag": '"landed"', "assembled": True,
                    "asset_id": asset_id})


@video_bp.route("/projects/<int:project_id>/uploads/relay-part",
                methods=["POST"])
def relay_upload_part_route(project_id):
    """A signed-in page sends its bearer token. A page that is gone sends
    nothing but the transfer's handoff token (Background Fetch cannot send an
    Authorization header): it may write a part of that one upload only."""
    ht = request.args.get("ht")
    if ht and "Authorization" not in request.headers:
        claims = upload_handoff.read(
            ht, project_id, key=request.args.get("key") or "",
            upload_id=(request.args.get("upload_id") or "").strip())
        if not claims:
            return jsonify({"error": "This upload's handoff has expired"}), 401
        out = relay_upload_part(user_id=claims["u"], project_id=project_id,
                                skip_stored=True)
        status = out[1] if isinstance(out, tuple) else out.status_code
        part = request.args.get("part_number") or "0"
        resp = out[0] if isinstance(out, tuple) else out
        already = status == 200 and bool((resp.get_json(silent=True) or {})
                                         .get("already_stored"))
        if status == 200 and not already:
            _handoff_beat(project_id, claims)
        return out
    return _relay_upload_part_signed_in(project_id=project_id)


def _handoff_beat(project_id, claims, extra=0):
    """A handed-off transfer's sign of life for the intake, as a page's beat
    is: the first bytes that land, then at most one a minute. P0 #401 (29 Dec
    2026, project 6965): only parts 4, 8, 12... said so, a phone landed parts
    2 and 3 two minutes after its page fell silent, and the upload was filed as
    "nothing heard". ``extra``: bytes of a part still kept in pieces."""
    if _handoff_heard_lately(project_id, "upload_progress", claims,
                             upload_handoff.BEAT_EVERY_S):
        return
    beat = {"bytes": claims["n"], "kind": claims["t"], "via": "handoff"}
    if request.args.get("by") == "sync":
        beat["by"] = "sync"     # sent by the worker a sync woke (#1355)
    held = upload_handoff.stored_bytes(storage, claims)
    if held is not None:
        held = min(int(claims["n"]), held + extra)
        beat["sent_bytes"] = held
        _note_original_progress(project_id, claims["k"],
                                held / max(1, int(claims["n"])))
    record_client_event(claims["u"], project_id, "upload_progress",
                        detail=beat, origin="server")


@video_bp.route("/projects/<int:project_id>/uploads/relay-piece",
                methods=["POST"])
def relay_upload_piece(project_id):
    """A byte range of one part, from the upload worker of a page that is gone
    (storage.relay_piece says why, P0 #883) or from an open page on a slow link
    (``by=page``, P0 #401). Same token and same reach as
    relay-part: this one upload. An empty body asks how much is kept."""
    key = request.args.get("key") or ""
    upload_id = (request.args.get("upload_id") or "").strip()
    claims = upload_handoff.read(request.args.get("ht"), project_id, key=key,
                                 upload_id=upload_id)
    if not claims:
        return jsonify({"error": "This upload's handoff has expired"}), 401
    try:
        # "n" is the browser's own transfer in pieces: an upload worker from
        # before it knew pieces must not find a part number there, or it would
        # answer a failed piece with the whole part.
        n = int(request.args.get("part_number") or request.args.get("n") or 0)
        start = int(request.args.get("from") or 0)
    except ValueError:
        n = start = 0
    size = int(claims["s"])
    if not 1 <= n <= (int(claims["n"]) + size - 1) // size or start < 0:
        return jsonify({"error": "no such part"}), 400
    part_bytes = storage.expected_part_bytes(int(claims["n"]), size, n)
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, claims["u"]):
            return jsonify({"error": "Project not found"}), 404
        landed = _landed_upload_asset(cur, project_id, key)
    if landed:
        return jsonify({"ok": True, "held": part_bytes, "stored": True,
                        "etag": '"landed"'})
    held = storage.stored_part(key, upload_id, n)
    if held and held["size"] == part_bytes:
        return jsonify({"ok": True, "held": part_bytes, "stored": True,
                        "etag": held["etag"]})
    try:
        out = storage.relay_piece(key, upload_id, n, start, request.stream,
                                  part_bytes)
    except storage.RelayTooLarge as e:
        return jsonify({"error": str(e)}), 413
    except Exception as e:  # noqa: BLE001
        if storage.error_code(e) == "NoSuchUpload":
            return jsonify({"error": "That upload can no longer be resumed; "
                                     "starting it again.", "gone": True}), 410
        # Two last pieces at once: the other one wrote the part and took the
        # pieces away while this one was reading them.
        held = storage.stored_part(key, upload_id, n)
        if held and held["size"] == part_bytes:
            return jsonify({"ok": True, "held": part_bytes, "stored": True,
                            "etag": held["etag"]})
        current_app.logger.exception("relay piece failed")
        return jsonify({"error": f"Could not save the upload: {e}"}), 502
    # An open page beats for itself; only a page that is gone needs this one.
    if request.content_length and request.args.get("by") != "page":
        _handoff_beat(project_id, claims, 0 if out["etag"] else out["held"])
    return jsonify({"ok": True, "held": out["held"],
                    "stored": bool(out["etag"]), "etag": out["etag"]})


def _handoff_heard_lately(project_id, kind, claims, seconds):
    """Whether this handed-off upload left a `kind` row in the last `seconds`.
    When the database cannot say, it did: a missing row costs nothing, and the
    part itself is already in storage."""
    try:
        with vdb() as conn:
            cur = conn.cursor()
            cur.execute("""SELECT 1 AS heard FROM client_events
                           WHERE project_id = %s AND kind = %s
                             AND detail->>'via' = 'handoff'
                             AND detail->>'bytes' = %s
                             AND created_at > now() - make_interval(secs => %s)
                           LIMIT 1""",
                        (project_id, kind, str(claims["n"]), seconds))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001 (a measurement, never the part)
        print(f"[uploads] project {project_id}: hand-off beat check failed: {e}",
              flush=True)
        return True


def _note_original_progress(project_id, key, frac):
    """The share of a pending original that storage holds, on its asset: the
    Studio's notice and the export answer read it there. Without it a transfer
    the browser carried from 88% to 93% still read 88% (project 6777)."""
    try:
        with vdb() as conn:
            conn.cursor().execute(
                """UPDATE assets SET meta = meta || %s
                   WHERE project_id = %s AND kind = 'original'
                     AND storage_key = %s
                     AND meta->>'upload_state' = 'pending'
                     AND COALESCE((meta->>'upload_progress')::float, 0) < %s""",
                (Json({"upload_progress": round(min(0.999, frac), 4)}),
                 project_id, key, round(min(0.999, frac), 4)))
    except Exception as e:  # noqa: BLE001 (display only, never the part)
        print(f"[uploads] project {project_id}: progress note failed: {e}",
              flush=True)


@token_required
def _relay_upload_part_signed_in(user_id, project_id):
    return relay_upload_part(user_id, project_id)


def relay_upload_part(user_id, project_id, skip_stored=False):
    """One part of a multipart upload, through our servers.

    For a browser that cannot reach the storage host at all (no HTTP status
    on any PUT). The whole-file relay below is capped at 64 MB, so a blocked
    upload bigger than that had no way in: relaying part by part has no file
    ceiling, keeps the upload id (and any parts that did go direct) and ends
    in the ordinary /uploads/complete. Same key ownership check as the
    whole-file relay; one part is at most RELAY_MAX_BYTES."""
    if not storage.is_configured():
        return jsonify({"error": "Video storage is not configured yet"}), 503
    key = request.args.get("key") or ""
    kind = request.args.get("kind") or "original"
    upload_id = (request.args.get("upload_id") or "").strip()
    try:
        part_number = int(request.args.get("part_number") or 0)
    except (TypeError, ValueError):
        part_number = 0
    if kind not in ("original", "music", "image", "clip", "proxy"):
        return jsonify({"error": "unsupported kind"}), 400
    if not upload_id or not 1 <= part_number <= 10_000:
        return jsonify({"error": "upload_id and part_number are required"}), 400
    if not _upload_key_for_project(key, kind, project_id):
        return jsonify({"error": "storage_key does not belong to this "
                                 "project"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        landed = _landed_upload_asset(cur, project_id, key)
    if landed:
        return _relay_part_landed(user_id, project_id, part_number, landed,
                                  "before")
    if skip_stored:
        # P0 #401 (6 Dec 2026): a stale Background Fetch re-sending parts the
        # page already put in storage halved a phone's upload speed. A part
        # storage holds at this size is answered at once, its body unread,
        # and the connection closed so the sender stops sending it.
        held = storage.stored_part(key, upload_id, part_number)
        if held and held["etag"] and (request.content_length is None
                                      or held["size"] == request.content_length):
            resp = jsonify({"ok": True, "part_number": part_number,
                            "etag": held["etag"], "already_stored": True})
            resp.headers["Connection"] = "close"
            return resp
    try:
        etag = storage.relay_part(key, upload_id, part_number, request.stream,
                                  declared_bytes=request.content_length)
    except storage.RelayTooLarge as e:
        return jsonify({"error": str(e)}), 413
    except Exception as e:
        # P0 #1263 (15 Nov 2026): a phone hid the page, the background
        # handoff sent the part and the server assembled the upload (the
        # asset landed at 16:03); the page came back and relayed the same
        # part to the finished upload at 16:05. Storage refused it (B2 cut
        # the socket mid-body: "SSL validation failed"), and the 502 showed
        # "Upload failed" over a video that had arrived. Whatever storage
        # says, an upload whose asset already landed has nothing left to
        # send: answer so, and the completion (deduped by key) returns it.
        try:
            with vdb() as conn:
                landed = _landed_upload_asset(conn.cursor(), project_id, key)
        except Exception:
            landed = None
        if landed:
            return _relay_part_landed(user_id, project_id, part_number,
                                      landed, "after_error")
        code = storage.error_code(e)
        if code == "NoSuchUpload":
            return jsonify({"error": "That upload can no longer be resumed; "
                                     "starting it again.", "gone": True}), 410
        current_app.logger.exception("relay part failed")
        return jsonify({"error": f"Could not save the upload: {e}"}), 502
    if part_number == 1:
        # One row per relayed transfer, not per part.
        record_client_event(user_id, project_id, "upload_relayed", detail={
            "kind": kind, "per_part": True}, origin="server")
    return jsonify({"ok": True, "part_number": part_number, "etag": etag})


@video_bp.route("/projects/<int:project_id>/uploads/handoff-complete",
                methods=["POST"])
def handoff_complete(project_id):
    """Finish a transfer that a page handed to its browser before it went
    away (video_services/upload_handoff.py). The service worker posts here
    when Background Fetch has written the last part: a plain POST, the
    handoff token in the query, the completion the page would have sent as
    a text body. Storage is the authority on the parts; the token names the
    user, project, key and upload id; the rest is the page's own payload,
    finished by exactly the code the page uses. Idempotent like both."""
    claims = upload_handoff.read(request.args.get("ht"), project_id)
    if not claims:
        return jsonify({"error": "This upload's handoff has expired"}), 401
    try:
        body = json.loads(request.get_data(as_text=True) or "{}")
    except ValueError:
        return jsonify({"error": "bad body"}), 400
    to = body.get("to") or "complete"
    payload = dict(body.get("payload") or {})
    user_id = claims["u"]
    with vdb() as conn:
        if not _project_for_user(conn.cursor(), project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
    try:
        parts, have = upload_handoff.stored_parts(storage, claims)
    except Exception as e:  # noqa: BLE001
        if storage.error_code(e) != "NoSuchUpload":
            current_app.logger.exception("handoff list parts failed")
            return jsonify({"error": "storage unavailable"}), 502
        parts, have = [], 0     # consumed: the page or an earlier call finished it
    if parts is None:
        out = {"error": "parts missing", "parts_in_storage": have}
        try:
            out["missing"] = upload_handoff.missing_parts(storage, claims)
        except Exception:  # noqa: BLE001 (the worker asks again)
            pass
        # A worker that is awake asks here every few seconds. Its row tells a
        # phone that woke and could not send from one that never woke (#401).
        # Not a sign of life: the intake counts only bytes that move.
        if not _handoff_heard_lately(project_id, "upload_handoff_asked", claims,
                                     upload_handoff.ASKED_EVERY_S):
            record_client_event(user_id, project_id, "upload_handoff_asked",
                                detail={"via": "handoff", "bytes": claims["n"],
                                        "kind": claims.get("t"),
                                        "parts_in_storage": have,
                                        "parts_missing":
                                            len(out.get("missing") or [])},
                                origin="server")
        return jsonify(out), 409
    if parts:
        storage.drop_pieces(claims["k"], claims["x"])
    payload["upload_id"] = claims["x"] if parts else None
    payload["parts"] = parts
    record_client_event(user_id, project_id, "upload_handoff_landed", detail={
        "kind": claims.get("t"), "bytes": claims.get("n"), "to": to,
        "parts": len(parts)}, origin="server")
    if to == "original-ready":
        return _start_waiting_export(
            user_id, project_id, _original_ready(user_id, project_id, payload))
    payload["storage_key"] = claims["k"]
    payload.setdefault("kind", claims.get("t") or "original")
    out, status = complete_upload_core(user_id, project_id, payload,
                                       studio=True)
    return jsonify(out), status


# Recognizing a re-upload (round 67d). The two halves must compute the SAME
# bytes: first CHUNK, plus the last CHUNK when the file is bigger than one —
# hashed together. The studio hashes its local File in ~a second; we verify
# against the candidate object with two ranged GETs and cache the answer on
# the asset so the next check is one SELECT.
_DEDUP_CHUNK = 8 * 1024 * 1024


def _dedup_quickhash_of_key(key, size):
    first = storage.get_range_at(key, 0, min(int(size), _DEDUP_CHUNK))
    if first is None:
        return None
    last = b""
    if size > _DEDUP_CHUNK:
        off = max(_DEDUP_CHUNK, int(size) - _DEDUP_CHUNK)
        last = storage.get_range_at(key, off, int(size) - off)
        if last is None:
            return None
    return hashlib.sha256(first + last).hexdigest()


@video_bp.route("/projects/<int:project_id>/uploads/dedup", methods=["POST"])
@token_required
def dedup_upload(user_id, project_id):
    """Skip the transfer when this user has already uploaded these bytes.

    The user who tests with the same clip re-uploaded 4.35 GB twice in one
    afternoon (projects 298 and 300, 2026-07-31) and waited ~12 minutes each
    time for bytes the bucket already held — and round 47's music customer
    re-uploaded the same file four times. The index has been content-addressed
    since round 58 (same sha -> cache hit), so the transfer was the only part
    still being paid for twice.

    The client asks BEFORE building a proxy or uploading anything, sending
    (bytes, quickhash). A hit creates the asset row pointing at a key that
    does not exist yet — exactly the round-58 deferred-original shape, same
    load-bearing `upload_state` — and the INDEX JOB copies the object
    server-side (worker/indexer.py), so no bytes cross the user's link at
    all. Any mismatch or internal failure answers {dedup: false}: this path
    may only ever make an upload faster, never block one.
    """
    if not storage.is_configured():
        return jsonify({"dedup": False})
    data = request.get_json() or {}
    filename = (data.get("filename") or "").strip()
    try:
        nbytes = int(data.get("bytes") or 0)
    except (TypeError, ValueError):
        nbytes = 0
    quickhash = (data.get("quickhash") or "").strip().lower()
    if nbytes <= 0 or len(quickhash) != 64:
        return jsonify({"dedup": False})
    try:
        storage.validate_upload(filename or "video.mp4", nbytes, "original")
    except ValueError as e:
        # Same refusal create_upload would give — better now than after the
        # client skipped its own pre-flight because dedup said nothing.
        return jsonify({"dedup": False, "error": str(e)}), 400

    try:
        with vdb() as conn:
            cur = conn.cursor()
            if not _project_for_user(cur, project_id, user_id):
                return jsonify({"error": "Project not found"}), 404
            # Every account (P0 #401, 14 Dec 2026). Accounts without a plan
            # used to be told "not known" here, from before the free trial
            # analysed their videos: user 3907 picked the 1.65 GB file they had
            # landed two hours earlier and sent it all again, and that second
            # transfer died in a background tab at 283 MB. The wall below is
            # the one a finished upload meets, so only the transfer is saved.
            # A project that already holds its video answers as create_upload
            # does, so that route keeps saying it.
            cur.execute("""SELECT 1 FROM assets
                           WHERE project_id = %s AND kind = 'original'
                           LIMIT 1""", (project_id,))
            if cur.fetchone() and _more_uploads_walled(cur, user_id,
                                                       project_id):
                return jsonify({"dedup": False})
            cur.execute("""SELECT a.id, a.storage_key, a.bytes, a.duration_s,
                                  a.width, a.height, a.fps, a.meta
                           FROM assets a JOIN projects p ON p.id = a.project_id
                           WHERE p.user_id = %s AND a.kind = 'original'
                             AND a.bytes = %s AND a.sha256 IS NOT NULL
                           ORDER BY a.id DESC LIMIT 4""",
                        (int(user_id), nbytes))
            candidates = cur.fetchall() or []
        match = None
        for cand in candidates:
            meta = cand.get("meta") or {}
            # A proxy-first original carries the PROXY's sha while its own
            # bytes are still in the browser — sha256 alone does not prove
            # the object is there.
            if meta.get("upload_state") == "pending":
                continue
            if storage.head_bytes(cand["storage_key"]) != nbytes:
                continue
            known = (meta.get("quickhash") or "").lower()
            if not known:
                known = _dedup_quickhash_of_key(cand["storage_key"], nbytes)
                if known:
                    with vdb() as conn:
                        conn.cursor().execute(
                            """UPDATE assets SET meta = meta || %s
                               WHERE id = %s""",
                            (Json({"quickhash": known}), cand["id"]))
            if known and known == quickhash:
                match = cand
                break
        if not match:
            return jsonify({"dedup": False})

        ext = os.path.splitext(match["storage_key"])[1].lstrip(".") or "mp4"
        new_key = storage.new_original_key(project_id, ext, "original")
        with vdb() as conn:
            cur = conn.cursor()
            # The matched upload must still be there, and stay until this row
            # names it: its project can be deleted while we compare bytes
            # (P0 #3576). The lock makes that delete wait, then see this row.
            cur.execute("SELECT 1 FROM assets WHERE id = %s FOR KEY SHARE",
                        (match["id"],))
            if not cur.fetchone():
                return jsonify({"dedup": False})
            cur.execute("SELECT id, chat_session_id FROM projects "
                        "WHERE id = %s FOR UPDATE", (project_id,))
            project = cur.fetchone()
            cur.execute("""INSERT INTO assets (project_id, kind, storage_key,
                                               bytes, duration_s, width,
                                               height, fps, meta)
                           VALUES (%s, 'original', %s, %s, %s, %s, %s, %s, %s)
                           RETURNING id""",
                        (project_id, new_key, nbytes, match["duration_s"],
                         match["width"], match["height"], match["fps"],
                         Json({"filename": filename,
                               "upload_state": "pending",
                               "quickhash": quickhash,
                               "dedup_src": match["storage_key"],
                               "declared_bytes": nbytes})))
            asset_id = cur.fetchone()["id"]
            # Exactly what complete_upload_core does with a finished upload:
            # the trial admission or the wall. A walled asset keeps its source
            # in meta.dedup_src; the index that checkout starts copies it.
            wall_why = {}
            job_id = message_id = None
            if _upload_wall(cur, user_id, project_id, nbytes, why=wall_why):
                message_id = _record_upload_subscription_lock(
                    cur, project["chat_session_id"], asset_id)
            else:
                job_id = _enqueue(cur, project_id, user_id, "index",
                                  {"asset_id": asset_id,
                                   "dedup_src": match["storage_key"]})
        record_client_event(user_id, project_id, "upload_deduped", detail={
            "filename": filename, "bytes": nbytes,
            "src_asset_id": match["id"]}, origin="server")
        result = {"dedup": True, "asset_id": asset_id,
                  "index_job_id": job_id, "kind": "original"}
        if message_id is not None:
            result.update(_upload_subscription_payload(asset_id, message_id))
            record_client_event(
                user_id, project_id, "subscription_upload_locked",
                detail={"asset_id": asset_id, "surface": "upload",
                        "deduped": True, **wall_why}, origin="server")
        return jsonify(result)
    except Exception:
        current_app.logger.exception("dedup check failed")
        return jsonify({"dedup": False})


@video_bp.route("/projects/<int:project_id>/uploads/relay", methods=["POST"])
@token_required
def relay_upload(user_id, project_id):
    """Take the bytes ourselves when the browser cannot reach storage.

    The fallback of last resort — see storage.RELAY_MAX_BYTES for the customer
    this exists for. The client calls it only after the direct presigned PUT
    has failed at the NETWORK layer (no HTTP status), never for a 4xx: a
    refused or expired presign is a bug to fix, not traffic to re-route.

    The key is not trusted. It has to be one this project's own create_upload
    could have issued — same prefix check complete_upload_core makes — so a
    valid token for project A can never write into project B, and no caller can
    choose a path outside the upload prefixes.
    """
    if not storage.is_configured():
        return jsonify({"error": "Video storage is not configured yet"}), 503
    key = request.args.get("key") or ""
    kind = request.args.get("kind") or "original"
    if kind not in ("original", "music", "image", "clip", "proxy"):
        return jsonify({"error": "unsupported kind"}), 400
    prefix = storage.KEY_PREFIX.get(kind, "originals")
    if not key.startswith(f"{prefix}/{project_id}/") or ".." in key:
        return jsonify({"error": "storage_key does not belong to this "
                                 "project"}), 400
    with vdb() as conn:
        if not _project_for_user(conn.cursor(), project_id, user_id):
            return jsonify({"error": "Project not found"}), 404

    declared = request.content_length
    try:
        storage.relay_upload(key, request.stream,
                             request.headers.get("Content-Type"),
                             declared_bytes=declared)
    except storage.RelayTooLarge as e:
        record_client_event(user_id, project_id, "upload_rejected", detail={
            "reason": str(e), "bytes": declared, "kind": kind,
            "stage": "relay"}, origin="server")
        return jsonify({"error": str(e)}), 413
    except Exception as e:
        current_app.logger.exception("relay upload failed")
        record_client_event(user_id, project_id, "upload_failed", detail={
            "reason": str(e)[:300], "bytes": declared, "kind": kind,
            "stage": "relay"}, origin="server")
        return jsonify({"error": f"Could not save the upload: {e}"}), 502

    nbytes = storage.head_bytes(key)
    if nbytes is None:
        return jsonify({"error": "Upload did not land in storage"}), 502
    # The presigned multipart upload the browser could not use is now garbage
    # staged in the bucket that nothing will ever complete. Aborting it is
    # separate from the object we just wrote (an MPU is its own staging area),
    # and best-effort: a failure here costs storage, not correctness.
    abandoned = request.args.get("abandon_upload_id")
    if abandoned:
        try:
            storage.abort_multipart(key, abandoned)
        except Exception:
            current_app.logger.warning(
                "could not abort abandoned multipart %s for %s",
                abandoned, key)
    # Countable on purpose. This route is a symptom, not a feature: if it
    # starts carrying real traffic, something about the direct path is broken
    # for a whole population and the number is how we find out.
    record_client_event(user_id, project_id, "upload_relayed", detail={
        "bytes": nbytes, "kind": kind}, origin="server")
    return jsonify({"ok": True, "storage_key": key, "bytes": nbytes})


# How far the original's real duration may sit from what the browser reported
# before the index is rebuilt from the file itself. Mirrors the worker's
# client_proxy_gap_tolerance ceiling: a gate has to mean the same thing on a
# 30-second clip and a 3-hour one, and 2% of three hours is 3.6 minutes of
# footage the edit would be measured against wrongly.
_ORIGINAL_DRIFT_TOLERANCE_S = 5.0


def _duplicate_upload_result(cur, project_id, user_id, project, asset):
    """Called under the project lock shared with index self-healing."""
    gated = (_subscribe_gate_applies(cur, user_id)
             and not _trial_admission(cur, user_id, project_id))
    can_retry = not gated
    if asset["kind"] == "original":
        active = _active_original(cur, project_id)
        can_retry = can_retry and bool(active and active["id"] == asset["id"])
    result = {"asset_id": asset["id"], "kind": asset["kind"],
              "duplicate": True,
              **_completed_upload_index(cur, project_id, user_id, asset["id"],
                                        can_retry=can_retry)}
    if asset["kind"] == "original" and gated:
        message_id = _record_upload_subscription_lock(
            cur, project["chat_session_id"], asset["id"])
        result.update(_upload_subscription_payload(asset["id"], message_id))
    return result, 200


def _register_deferred_original(user_id, project_id, key, filename, declared,
                                client_proxy_key, proxy_bytes, data):
    """Create the original asset for a proxy-first upload.

    The asset's `storage_key` points at an object that DOES NOT EXIST YET. That
    is the whole trick, and it is why `meta.upload_state` is load-bearing:
    every reader that needs the real bytes (export, above all) has to check it
    rather than assume a row implies an object. Duration and geometry come from
    the browser's own read of the file, so the studio can describe the video
    correctly while only the proxy has arrived.
    """
    duration_s = data.get("duration_s")
    try:
        duration_s = min(max(float(duration_s), 0.1), 4 * 3600) \
            if duration_s else None
    except (TypeError, ValueError):
        duration_s = None
    width = _clean_dim(data.get("width"), 16, 16384)
    height = _clean_dim(data.get("height"), 16, 16384)

    with vdb() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, chat_session_id FROM projects "
                    "WHERE id = %s FOR UPDATE",
                    (project_id,))
        project = cur.fetchone()
        cur.execute("""SELECT id, kind FROM assets
                       WHERE project_id = %s AND storage_key = %s
                       ORDER BY id DESC LIMIT 1""", (project_id, key))
        dup = cur.fetchone()
        if dup:
            return _duplicate_upload_result(
                cur, project_id, user_id, project, dup)
        cur.execute("""INSERT INTO assets (project_id, kind, storage_key,
                                           bytes, duration_s, width, height,
                                           meta)
                       VALUES (%s, 'original', %s, %s, %s, %s, %s, %s)
                       RETURNING id""",
                    (project_id, key, declared, duration_s, width, height,
                     Json({"filename": filename,
                           "upload_state": "pending",
                           "client_proxy_key": client_proxy_key,
                           "client_proxy_bytes": proxy_bytes,
                           "declared_bytes": declared})))
        asset_id = cur.fetchone()["id"]
        wall_why = {}
        subscribe_gated = _upload_wall(cur, user_id, project_id, declared,
                                       why=wall_why)
        message_id = None
        if subscribe_gated:
            message_id = _record_upload_subscription_lock(
                cur, project["chat_session_id"], asset_id)
            job_id = None
        else:
            job_id = _enqueue(cur, project_id, user_id, "index",
                              {"asset_id": asset_id,
                               "client_proxy_key": client_proxy_key})
    record_client_event(user_id, project_id, "upload_proxy_first", detail={
        "filename": filename, "bytes": declared, "proxy_bytes": proxy_bytes,
        "duration_s": duration_s}, origin="server")
    # This is the authoritative asset/index enqueue boundary for the optimized
    # path, exactly equivalent to complete_upload_core's normal registration.
    # The full original is intentionally still pending in the background.
    record_client_event(user_id, project_id, "upload_landed", detail={
        "asset_id": asset_id, "index_job_id": job_id, "kind": "original",
        "staged": False, "bytes": declared, "original_pending": True,
        "proxy_bytes": proxy_bytes,
    }, origin="server")
    result = {"asset_id": asset_id, "index_job_id": job_id,
              "kind": "original", "original_pending": True}
    if subscribe_gated:
        result.update(_upload_subscription_payload(asset_id, message_id))
        record_client_event(
            user_id, project_id, "subscription_upload_locked",
            detail={"asset_id": asset_id, "surface": "upload",
                    "original_pending": True, **wall_why}, origin="server")
    return result, 200


# How long a complete waits for another complete of the SAME key that is
# still assembling the object. Under the 30 s at which a proxy in front of
# the API gives up on a request, so the wait itself is never cut.
UPLOAD_COMPLETE_WAIT_S = float(os.getenv("UPLOAD_COMPLETE_WAIT_S", "20"))


@contextmanager
def _one_complete_per_key(key, wait_s=None, db_url=None):
    """One multipart completion per storage key at a time (#1602, 18 Nov
    2026). Assembling 496 parts (8.3 GB) outlasted the proxy in front of the
    API: the page saw a 500 and retried while the first complete was still
    running. Storage had already consumed the upload id and the object was
    not readable yet, so the retry answered "the upload id no longer exists"
    (a 400 the page never retries) and the upload showed as failed; 37 s
    later the first call registered the asset.

    The key's completion is a session advisory lock on a connection of its
    own. A second complete waits for the first, then finds the object (or
    the asset) and answers what the first did. Yields True when this call
    holds the completion, False when another call still held it after
    ``wait_s``, None when the lock could not be asked (the database did not
    answer): the completion then runs as it did before."""
    wait_s = UPLOAD_COMPLETE_WAIT_S if wait_s is None else wait_s
    conn, mine = None, None
    try:
        conn = psycopg2.connect(db_url or current_app.config["DATABASE_URL"],
                                **_VDB_CONNECT_ARGS)
        conn.autocommit = True
        cur = conn.cursor()
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            cur.execute("SELECT pg_try_advisory_lock("
                        "hashtextextended(%s, 0))",
                        (f"upload-complete:{key}",))
            mine = bool(cur.fetchone()[0])
            if mine or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
    except Exception:  # noqa: BLE001 — the lock is a help, never a gate
        mine = None
    try:
        yield mine
    finally:
        if conn is not None:
            try:
                conn.close()        # ends the session: the lock goes with it
            except Exception:  # noqa: BLE001
                pass


def _assembled_object_bytes(key, wait=False, wait_s=None, poll_s=1.0):
    """The size of the object a completion assembled, or None.

    A consumed upload id ("gone") with no readable object yet is what a
    completion still assembling in storage looks like from a second call
    (#1602: the object appeared 3-60 s after the id was consumed). Then the
    object is looked for again until ``wait_s`` before the call reports a
    failure; a truly expired or aborted upload costs that wait once."""
    nbytes = storage.head_bytes(key)
    if nbytes is not None or not wait:
        return nbytes
    deadline = time.monotonic() + max(
        0.0, UPLOAD_COMPLETE_WAIT_S if wait_s is None else wait_s)
    while time.monotonic() < deadline:
        time.sleep(poll_s)
        nbytes = storage.head_bytes(key)
        if nbytes is not None:
            return nbytes
    return None


def _finish_multipart(user_id, project_id, key, upload_id, parts, detail,
                      repaired_out=None):
    """Complete a multipart upload through storage.finish_multipart, which
    never aborts it. None when the object is assembled (now, or by an
    earlier complete this call retries); otherwise the (payload, 400) to
    answer, which says how to retry with the same upload_id or, when the
    id is gone, that a new upload_start is needed."""
    with _one_complete_per_key(key) as mine:
        if mine is False:
            # Another complete of this key is still assembling after the
            # wait. Nothing failed: the caller's retry (5xx is retried)
            # meets the finished object, or waits here again.
            return ({"error": "The upload is still being put together in "
                              "storage; trying again finishes it.",
                     "assembling": True, "retry": True,
                     "upload_kept": True}, 503)
        res = storage.finish_multipart(key, upload_id, parts)
    if res.get("ok"):
        if res.get("repaired"):
            if repaired_out is not None:
                repaired_out.extend(res["repaired"])
            record_client_event(user_id, project_id, "upload_parts_repaired",
                                detail={**detail,
                                        "parts": res["repaired"][:50]},
                                origin="server")
        return None
    if _assembled_object_bytes(key, wait=res.get("gone")) is not None:
        return None                      # a retry of a complete that landed
    text = storage.finish_failure_text(res)
    record_client_event(user_id, project_id, "upload_failed",
                        detail={**detail, "reason": text[:300],
                                "code": res.get("code"),
                                "kept": not res.get("gone")},
                        origin="server")
    return ({"error": f"Upload could not be finalized: {text}",
             "upload_kept": not res.get("gone"),
             "missing_parts": res.get("missing") or [],
             "unlisted_parts": res.get("unlisted") or []}, 400)


def complete_upload_core(user_id, project_id, data, studio=False):
    """Turn a finished direct-to-storage upload into an asset (+ an index job
    for a main video). Returns (payload_dict, http_status).

    A function rather than route body because the MCP surface (routes/mcp.py)
    finishes uploads too, and this is the single point where a multi-GB upload
    becomes a real asset: the idempotency, the size cap, the magic-byte sniff
    and the per-project lock that stops a duplicate 45-minute index job all
    live here. Two copies of it would be two different sets of those rules.
    """
    if not storage.is_configured():
        return {"error": "Video storage is not configured yet"}, 503
    storage.ensure_mode()

    key = data.get("storage_key") or ""
    kind = data.get("kind") or "original"
    filename = data.get("filename") or ""
    upload_id = data.get("upload_id")
    parts = data.get("parts") or []
    # COMPLETING A MULTIPART UPLOAD WITH NO PARTS IS A DELETE (round 61).
    # The relay path writes the object whole and then has no parts to report;
    # a caller that still sent its upload_id would ask S3 to assemble the key
    # out of nothing, replacing bytes that are already correctly in place. The
    # client clears the id, and this makes it impossible to get wrong from any
    # client, including an old bundle in an open tab.
    if upload_id and not parts:
        upload_id = None
    duration_s = data.get("duration_s")   # client-probed, music/clip/original

    prefix = storage.KEY_PREFIX.get(kind, "originals")
    if not key.startswith(f"{prefix}/{project_id}/"):
        return {"error": "storage_key does not belong to this project"}, 400

    # A browser-built proxy is BYTES, not an asset. It is finalized here so a
    # multipart upload_id gets consumed exactly once, then handed to the
    # original's own complete as `client_proxy_key` — the worker is what
    # decides whether those bytes are a usable proxy, and only it writes the
    # proxy asset row. Creating one here would publish a proxy to the player
    # before anything had probed it.
    if kind == "proxy":
        with vdb() as conn:
            if not _project_for_user(conn.cursor(), project_id, user_id):
                return {"error": "Project not found"}, 404
        if upload_id:
            failed = _finish_multipart(user_id, project_id, key, upload_id,
                                       parts, {"kind": "proxy",
                                               "stage": "complete_multipart"})
            if failed:
                return failed
        nbytes = storage.head_bytes(key)
        if nbytes is None:
            return {"error": "Prepared video not found in storage"}, 400
        return {"storage_key": key, "bytes": nbytes, "kind": "proxy"}, 200

    with vdb() as conn:
        cur = conn.cursor()
        project = _project_for_user(cur, project_id, user_id)
        if not project:
            return {"error": "Project not found"}, 404
        cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE",
                    (project_id,))

        # Idempotency FIRST: this POST is the single point where a finished
        # multi-GB upload becomes a real asset, so the client retries it on
        # network blips. A retry of a complete that already succeeded (its
        # response was lost) must return the original result — not 400 on
        # the consumed multipart id, and never a duplicate asset + second
        # index job.
        cur.execute("""SELECT id, kind FROM assets
                       WHERE project_id = %s AND storage_key = %s
                       ORDER BY id DESC LIMIT 1""", (project_id, key))
        dup = cur.fetchone()
        if dup:
            return _duplicate_upload_result(
                cur, project_id, user_id, project, dup)

        # No job cap here. Finishing an upload registers bytes already in
        # storage and QUEUES the index job; the worker's index lane (fair
        # share per project, see worker/db.py claim_job) is the capacity
        # control, as the export queue is for a final. The cap used to count
        # the account's own MCP tool calls, so parallel editors running
        # render_preview / look_at / keep_segments refused the next podcast's
        # upload_finish ~25 times in 40 minutes (CHM 2013, project 4348, 22
        # Oct 2026) while no indexing competed with it at all.

    # ── The deferred original ────────────────────────────────────────────
    # The browser already built and uploaded a 540p proxy; the original is
    # still streaming up in the background and will be finished by
    # /uploads/original-ready. We register the asset NOW so indexing can start
    # against the proxy — the original is not needed until export, and making
    # the user watch 4 GiB move before they can do anything is the entire
    # problem this path exists to remove.
    client_proxy_key = (data.get("client_proxy_key") or "").strip()
    pending_original = (bool(data.get("original_pending")) and kind == "original"
                        and storage.PROXY_FIRST_UPLOADS)
    if pending_original:
        if not client_proxy_key:
            return {"error": "A deferred original needs a client_proxy_key"}, 400
        if not client_proxy_key.startswith(
                f"{storage.KEY_PREFIX['proxy']}/{project_id}/"):
            return {"error": "client_proxy_key does not belong to this "
                             "project"}, 400
        proxy_bytes = storage.head_bytes(client_proxy_key)
        if proxy_bytes is None:
            return {"error": "The prepared video is missing — upload it "
                             "again"}, 400
        head = storage.get_range(client_proxy_key, 64)
        if storage.content_matches_kind(head, "original") is False:
            return {"error": "The prepared video is not a video file"}, 400
        declared = data.get("bytes")
        try:
            declared = int(declared) if declared else None
        except (TypeError, ValueError):
            declared = None
        if declared and declared > storage.max_upload_bytes():
            record_client_event(user_id, project_id, "upload_rejected", detail={
                "reason": "over size cap at deferred registration",
                "filename": filename, "bytes": declared,
                "cap_bytes": storage.max_upload_bytes(), "kind": kind,
                "stage": "defer"}, origin="server")
            return {"error": "File exceeds the upload size limit"}, 400
        return _register_deferred_original(
            user_id, project_id, key, filename, declared, client_proxy_key,
            proxy_bytes, data)

    repaired_parts = []
    if upload_id:
        # A retried complete can hit an already-consumed upload_id: when the
        # assembled object EXISTS the first complete succeeded and this is
        # that retry — proceed. A failure never aborts the upload (one
        # mistyped ETag cost the CHM 2013 run a 437 MB re-upload).
        failed = _finish_multipart(user_id, project_id, key, upload_id, parts,
                                   {"filename": filename, "kind": kind,
                                    "stage": "complete_multipart"},
                                   repaired_out=repaired_parts)
        if failed:
            return failed

    nbytes = storage.head_bytes(key)
    if nbytes is None:
        with vdb() as conn:
            removed = _landed_then_removed(conn.cursor(), project_id, key)
        if removed:
            return {"ok": True, "assembled": True, "removed": True,
                    "asset_id": None, "index_job_id": None,
                    "kind": kind}, 200
        record_client_event(user_id, project_id, "upload_failed", detail={
            "reason": "object missing in storage after upload",
            "filename": filename, "kind": kind, "stage": "head"},
            origin="server")
        return {"error": "Uploaded file not found in storage"}, 400
    if nbytes > storage.max_upload_bytes():
        record_client_event(user_id, project_id, "upload_rejected", detail={
            "reason": "over size cap at completion", "filename": filename,
            "bytes": nbytes, "cap_bytes": storage.max_upload_bytes(),
            "kind": kind, "stage": "complete"}, origin="server")
        return {"error": "File exceeds the upload size limit"}, 400

    # Magic-byte sniff: the extension was validated at presign, but a renamed
    # file (e.g. a .txt renamed to .mp4) would otherwise sail through and fail
    # deep inside indexing with a confusing error. Reject the clear mismatches
    # early with a clean message; ambiguous bytes are allowed.
    head = storage.get_range(key, 64)
    if storage.content_matches_kind(head, kind) is False:
        record_client_event(user_id, project_id, "upload_rejected", detail={
            "reason": "magic bytes do not match kind", "filename": filename,
            "bytes": nbytes, "kind": kind, "stage": "sniff"}, origin="server")
        return {
            "error": "That file's contents don't match its type — it may be "
                     "renamed or corrupted. Please upload a real "
                     f"{'video' if kind in ('original', 'clip') else kind} "
                     "file."}, 400

    # A file that cannot open, from its own boxes, no analysis needed. Nothing
    # is registered, so no failed job, no failed project, and the finished
    # file goes straight into this project when it arrives. The studio says
    # this before uploading; this is every other way in (MCP, an old tab).
    if kind in ("original", "clip"):
        found = mp4probe.state_of_key(storage, key, nbytes)
        if found["state"] == mp4probe.UNFINISHED:
            said = mp4probe.unfinished_message(filename, found)
            record_client_event(user_id, project_id, "upload_rejected", detail={
                "reason": "unfinished file", "filename": filename,
                "bytes": nbytes, "kind": kind, "stage": "complete",
                "device_side": True, "read_bytes": found["present"],
                "expected_bytes": found["expected"]}, origin="server")
            storage.delete_key(key)
            return {"error": said, "code": "unfinished_file",
                    "bytes_present": found["present"],
                    "bytes_expected": found["expected"]}, 422

    asset_kind = {"original": "original", "music": "music",
                  "image": "image_ref", "clip": "video_clip"}[kind]
    try:
        duration_s = min(max(float(duration_s), 0.1), 4 * 3600) \
            if duration_s else None
    except (TypeError, ValueError):
        duration_s = None

    # STAGED uploads (round 84): the file lands in the tray, not on the
    # timeline — no index job, no original designation. The tray submit
    # decides all of that later, uniformly for the first upload and the
    # fortieth.
    staged = bool(data.get("staged"))
    try:
        tray_pos = float(data.get("tray_pos"))
    except (TypeError, ValueError):
        tray_pos = None

    with vdb() as conn:
        cur = conn.cursor()
        # The early dedupe ran in its OWN transaction, so two overlapping
        # completes (a proxy-timeout retry racing the still-running original
        # request) could both pass it. assets has no unique constraint on
        # storage_key to lean on, so serialize per project: lock the project
        # row and re-check under the lock before inserting — otherwise the
        # race lands a duplicate asset AND a duplicate 16-45 min index job.
        cur.execute("SELECT id, chat_session_id FROM projects "
                    "WHERE id = %s FOR UPDATE",
                    (project_id,))
        project = cur.fetchone()
        cur.execute("""SELECT id, kind FROM assets
                       WHERE project_id = %s AND storage_key = %s
                       ORDER BY id DESC LIMIT 1""", (project_id, key))
        dup = cur.fetchone()
        if dup:
            return _duplicate_upload_result(
                cur, project_id, user_id, project, dup)
        meta = {"filename": filename}
        if staged:
            meta["staged"] = True
            # Current Studio sends a lone first video directly to indexing.
            # A staged selection therefore waits for the user's Send action.
            # Inactivity cannot distinguish an abandoned tray from a slow
            # multi-file upload; never let the legacy reaper submit this tray.
            meta["requires_submit"] = True
            if tray_pos is not None:
                meta["tray_pos"] = tray_pos
        # A shorts STYLE REFERENCE (round 99) is a clip that never joins the
        # timeline: it skips the tray, is filtered out of every picker, and
        # gets its perception pass (transcript + tiles + audio analysis)
        # immediately — the style profile is read off that index.
        is_reference = (kind == "clip" and not staged
                        and (data.get("role") or "") == "shorts_reference")
        if is_reference:
            if duration_s and duration_s > 300:
                return {"error": "A style reference should be a short — "
                                 "under 5 minutes. Trim it to the part "
                                 "whose style you want copied."}, 400
            meta["role"] = "shorts_reference"
        cur.execute("""INSERT INTO assets (project_id, kind, storage_key,
                                           bytes, duration_s, meta)
                       VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                    (project_id, asset_kind, key, nbytes,
                     duration_s if kind in ("music", "clip") else None,
                     Json(meta)))
        asset_id = cur.fetchone()["id"]
        job_id = None
        # Only the Studio's own upload can be admitted to the free trial; an
        # MCP upload (routes/mcp.py) keeps the ordinary gate.
        wall_why = {}
        account_gated = (_upload_wall(cur, user_id, project_id, nbytes,
                                      why=wall_why)
                         if studio and kind == "original" and not staged
                         else (_subscribe_gate_applies(cur, user_id)
                               and not (studio and _trial_admission(
                                   cur, user_id, project_id))))
        message_id = None
        if kind == "original" and not staged and account_gated:
            message_id = _record_upload_subscription_lock(
                cur, project["chat_session_id"], asset_id)
        elif kind == "original" and not staged:
            job_id = _enqueue(cur, project_id, user_id, "index",
                              {"asset_id": asset_id})
        elif not staged and kind in ("clip", "music") and not account_gated:
            # Direct timeline/library drops do not pass through submit_tray,
            # but they need the same durable perception pass as submitted
            # attachments. Without this, a directly dropped clip stayed
            # "still analyzing" forever (no filmstrip/transcript), while an
            # audio-only upload reached later agent turns as filename and
            # duration only (no vocals transcript/BPM/acoustic profile).
            # Placement can proceed immediately; the next turn sees pending
            # honestly and automatically gains the index when it finishes.
            job_id = _enqueue(cur, project_id, user_id, "index",
                              {"asset_id": asset_id})
        elif studio and staged and kind == "clip":
            # Nothing joins the timeline before Send; the perception pass
            # need not wait for it (ticket #3203).
            analysis_ahead.maybe_enqueue(
                cur, user_id, project_id, asset_id,
                _subscribe_gate_applies(cur, user_id), _enqueue)

    record_client_event(user_id, project_id, "upload_landed", detail={
        "asset_id": asset_id, "index_job_id": job_id, "kind": asset_kind,
        "staged": staged, "bytes": nbytes, "storage_key": key,
    }, origin="server")
    result = {"asset_id": asset_id, "index_job_id": job_id,
              "kind": asset_kind, "staged": staged}
    if repaired_parts:
        result["parts_repaired"] = repaired_parts
    if message_id is not None:
        result.update(_upload_subscription_payload(asset_id, message_id))
        record_client_event(
            user_id, project_id, "subscription_upload_locked",
            detail={"asset_id": asset_id, "surface": "upload", **wall_why},
            origin="server")
    return result, 200


@video_bp.route("/projects/<int:project_id>/uploads/complete", methods=["POST"])
@token_required
def complete_upload(user_id, project_id):
    payload, status = complete_upload_core(user_id, project_id,
                                           request.get_json() or {},
                                           studio=True)
    return jsonify(payload), status


# ------------------------------------------------------------------ #
#  The staging tray (round 84)                                         #
# ------------------------------------------------------------------ #
# EVERY upload lands here first — chat, upload page, first file or fortieth,
# all the same: a staged asset the user can arrange, add to, or remove.
# Pressing Submit is what commits the batch: the first video of a project
# becomes the main footage, everything else is spliced onto the timeline in
# tray order, and every video/song gets the same perception pass (filmstrip
# + transcript). Uploads never replace the main video any more — they add.

def _tray_rows(cur, project_id):
    cur.execute("""SELECT * FROM assets
                   WHERE project_id = %s
                     AND COALESCE(meta->>'staged', '') = 'true'
                   ORDER BY COALESCE((meta->>'tray_pos')::float, 1e9),
                            id ASC""", (project_id,))
    return cur.fetchall()


def _tray_out(a):
    m = a.get("meta") or {}
    return {"id": a["id"], "kind": a["kind"],
            "filename": m.get("filename"),
            "duration_s": a.get("duration_s"),
            "tray_pos": m.get("tray_pos"),
            "storage_key": a["storage_key"], "role": m.get("role")}


def _asset_meta_patch(cur, asset_id, patch):
    cur.execute("""UPDATE assets
                   SET meta = COALESCE(meta, '{}'::jsonb) || %s::jsonb
                   WHERE id = %s""", (Json(patch), asset_id))


def _index_job_for_asset(cur, project_id, asset_id):
    cur.execute("""SELECT id FROM video_jobs
                   WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                     AND (payload->>'asset_id')::int = %s
                     AND state IN ('queued', 'running', 'done')
                   ORDER BY id DESC LIMIT 1""", (project_id, asset_id))
    row = cur.fetchone()
    return row["id"] if row else None


def _place_tray_now(cur, project_id, session_id, user_id):
    """Splice every tray_place-marked asset into the CURRENT EDL — the
    mid-session path, mirroring the worker's _sweep_tray_placements for
    when the EDL already exists at submit time. Returns (version, added)
    or (None, 0) when there is nothing to do or no EDL to place into."""
    cur.execute("""SELECT * FROM assets
                   WHERE project_id = %s
                     AND kind IN ('video_clip', 'image_ref')
                     AND jsonb_typeof(meta->'tray_place') = 'object'
                   ORDER BY COALESCE(
                       (meta->'tray_place'->>'order')::float, 1e9),
                            id ASC""", (project_id,))
    pending = cur.fetchall()
    if not pending:
        return None, 0
    edl_row = _latest_edl(cur, project_id)
    if not edl_row:
        return None, 0
    edl = json.loads(json.dumps(edl_row["json"]))
    inserts = list(edl.get("inserts") or [])
    have_keys = {i.get("asset_key") for i in inserts}
    keep = edl.get("keep") or []
    # at_output_s is on the EDITED pre-insert clock, not the source clock.
    # After a trim [[7.05, 13.33]], the end boundary is 6.28 — using 13.33
    # persisted an invalid EDL and made the executor retry the same preview
    # three times. Speed changes the edited clock too, so use the one shared
    # boundary function rather than subtracting source spans here.
    boundaries = wschemas.keep_boundaries(keep, edl.get("speed") or [])
    end_boundary = boundaries[-1] if boundaries else 0.0
    taken = {i.get("id") for i in inserts}
    added, placed_ids = 0, []
    for a in pending:
        place = (a.get("meta") or {}).get("tray_place") or {}
        key = a["storage_key"]
        placed_ids.append(a["id"])
        if not key or key in have_keys:
            continue
        try:
            dur = float(place.get("duration_s") or a.get("duration_s") or 3.0)
        except (TypeError, ValueError):
            dur = 3.0
        dur = round(min(max(dur, 0.2), _INSERT_MAX_S), 2)
        n = 1
        while f"ins{n}" in taken:
            n += 1
        taken.add(f"ins{n}")
        inserts.append({
            "id": f"ins{n}", "asset_key": key,
            "kind": "image" if a["kind"] == "image_ref" else "video",
            "at_output_s": 0.0 if place.get("before_main")
            else float(end_boundary),
            "duration_s": dur})
        have_keys.add(key)
        added += 1
    for aid in placed_ids:
        _asset_meta_patch(cur, aid, {"tray_place": None, "placed": True})
    if not added:
        return None, 0
    edl["inserts"] = inserts
    src_dur = keep[-1][1] if keep else 0.0
    # Never persist an EDL validation merely described as a "note". A failed
    # validation must roll this transaction back, leaving tray_place intact,
    # instead of committing a timeline no preview or final can render.
    edl = wschemas.validate_edl(edl, src_dur).model_dump()
    version = edl_row["version"] + 1
    cur.execute("""INSERT INTO edls (project_id, version, json, created_by)
                   VALUES (%s, %s, %s, 'user')""",
                (project_id, version, Json(edl)))
    _enqueue(cur, project_id, user_id, "preview",
             {"edl_version": version, "source": "user_edit"})
    cur.execute("""INSERT INTO chat_messages (session_id, role, content, meta)
                   VALUES (%s, 'activity', %s, %s)""",
                (session_id,
                 f"you → EDL v{version}: added {added} upload"
                 f"{'s' if added != 1 else ''} to the timeline",
                 Json({"tool": "user_edit", "op": "tray_submit",
                       "edl_version": version})))
    return version, added


def _reference_only_tray_without_timeline(original, ordered, reference_ids):
    """Whether submitting this new project's tray would strand every clip.

    Video references are useful beside real footage, but they are explicitly
    prohibited from entering the program. With no existing original and no
    non-reference visual, submission would acknowledge/index the files while
    leaving no EDL for the requested edit.
    """
    if original or not any(a["kind"] == "video_clip" for a in ordered):
        return False
    return not any(
        a["kind"] in ("video_clip", "image_ref")
        and a["id"] not in reference_ids for a in ordered)


@video_bp.route("/projects/<int:project_id>/tray/order", methods=["POST"])
@token_required
def tray_order(user_id, project_id):
    """Persist the tray arrangement (drag-to-reorder) so it survives a
    refresh and is the order Submit commits."""
    data = request.get_json() or {}
    order = data.get("order") or []
    if not isinstance(order, list):
        return jsonify({"error": "order must be a list of asset ids"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        staged = {a["id"]: a for a in _tray_rows(cur, project_id)}
        pos = 0
        for aid in order:
            try:
                aid = int(aid)
            except (TypeError, ValueError):
                continue
            if aid in staged:
                _asset_meta_patch(cur, aid, {"tray_pos": pos})
                pos += 1
        return jsonify({"ok": True})


@video_bp.route("/projects/<int:project_id>/tray/remove", methods=["POST"])
@token_required
def tray_remove(user_id, project_id):
    """Take one staged upload back out of the tray (delete its asset row;
    the stored object is removed best-effort)."""
    data = request.get_json() or {}
    try:
        aid = int(data.get("asset_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "asset_id required"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""SELECT * FROM assets WHERE id = %s AND project_id = %s
                       AND COALESCE(meta->>'staged', '') = 'true'""",
                    (aid, project_id))
        a = cur.fetchone()
        if not a:
            return jsonify({"error": "Not in the tray"}), 404
        cur.execute("DELETE FROM assets WHERE id = %s", (aid,))
    try:
        storage.delete_key(a["storage_key"])
    except Exception:
        pass
    return jsonify({"ok": True})


@video_bp.route("/projects/<int:project_id>/tray/submit", methods=["POST"])
@token_required
def tray_submit(user_id, project_id):
    """Commit the tray: promote the project's first video to main footage
    (when none exists yet), splice everything else onto the timeline in tray
    order, and give every video and song the same perception pass. Works
    identically at the start of a session and mid-session."""
    data = request.get_json() or {}
    order = data.get("order") or []
    reference_ids = set()
    for raw in (data.get("references") or []):
        try:
            reference_ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        session_id = p["chat_session_id"]
        # Serialize concurrent submits (double-click, two tabs).
        cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE",
                    (project_id,))
        staged = _tray_rows(cur, project_id)
        if not staged:
            return jsonify({"error": "Nothing in the tray"}), 400
        # Arrange by the submitted order; unlisted ids keep tray order after.
        by_id = {a["id"]: a for a in staged}
        reference_ids.intersection_update(by_id)
        ordered = []
        for aid in order:
            try:
                aid = int(aid)
            except (TypeError, ValueError):
                continue
            if aid in by_id:
                ordered.append(by_id.pop(aid))
        ordered.extend(by_id.values())

        original = _active_original(cur, project_id)
        if _reference_only_tray_without_timeline(
                original, ordered, reference_ids):
            # A reference is deliberately forbidden from appearing in the
            # program. Accepting a brand-new project's entire video tray as
            # references therefore creates no timeline, yet the UI says the
            # uploads were submitted and the concierge cannot launch the
            # requested edit. Keep the tray intact and make the corrective
            # action explicit instead of stranding the project after indexing.
            return jsonify({
                "error": ("Choose at least one video as timeline footage — "
                          "a project made only of Reference clips has nothing "
                          "for the agent to edit."),
                "code": "reference_only_no_timeline",
            }), 400
        promoted, promoted_idx = None, -1
        main_index_job = None
        locked_message_id = None
        account_gated = (_upload_wall(cur, user_id, project_id)
                         if not original else
                         (_subscribe_gate_applies(cur, user_id)
                          and not _trial_admission(cur, user_id, project_id)))
        if not original:
            from video_services.media_selection import named_base
            base = named_base([a for a in ordered if a['id'] not in reference_ids],
                              data.get('brief'))
            promoted_idx, promoted = next(
                ((i, a) for i, a in enumerate(ordered)
                 if a["kind"] == "video_clip"
                 and a["id"] not in reference_ids
                 and (base is None or a['id'] == base['id'])), (-1, None))
        jobs = []
        edl_now = _latest_edl(cur, project_id)
        visual_candidates = sum(
            1 for a in ordered
            if a["kind"] in ("video_clip", "image_ref")
            and a["id"] not in reference_ids
            and (promoted is None or a["id"] != promoted["id"]))
        autoplace = wschemas.edl_accepts_tray_autoplace(
            (edl_now or {}).get("version"),
            (edl_now or {}).get("json"), visual_candidates)
        from video_services.media_selection import contains_alternate_versions
        if contains_alternate_versions([a for a in ordered if a['id'] not in reference_ids],
                                       data.get('brief')):
            autoplace = False
        for i, a in enumerate(ordered):
            if a["id"] in reference_ids:
                # Reference footage remains available to the agent's eyes and
                # perception tools but never becomes a scene by accident.
                _asset_meta_patch(cur, a["id"],
                                  {"staged": None, "tray_place": None,
                                   "placed": None, "role": "edit_reference"})
                if (not account_gated and a["kind"] == "video_clip"
                        and not _index_job_for_asset(
                            cur, project_id, a["id"])):
                    jobs.append(_enqueue(cur, project_id, user_id, "index",
                                         {"asset_id": a["id"]}))
                continue
            if promoted is not None and a["id"] == promoted["id"]:
                # The project's main footage. Kind flips to original; the
                # index job seeds the EDL and greets when done.
                cur.execute("""UPDATE assets SET kind = 'original'
                               WHERE id = %s""", (a["id"],))
                _asset_meta_patch(cur, a["id"],
                                  {"staged": None, "tray_place": None})
                if account_gated:
                    locked_message_id = _record_upload_subscription_lock(
                        cur, session_id, a["id"])
                else:
                    main_index_job = _enqueue(
                        cur, project_id, user_id, "index",
                        {"asset_id": a["id"],
                         "selection_pool": (visual_candidates
                                            if not autoplace else 0)})
                    jobs.append(main_index_job)
                continue
            patch = {"staged": None}
            if a["kind"] in ("video_clip", "image_ref") and autoplace:
                before_main = bool(promoted is not None and promoted_idx > i)
                patch["tray_place"] = {
                    "order": i, "before_main": before_main,
                    "duration_s": a.get("duration_s")}
            _asset_meta_patch(cur, a["id"], patch)
            if not account_gated and a["kind"] in ("video_clip", "music"):
                # The same perception pass as the main footage — filmstrip
                # + transcript, keyed by sha. Idempotent per asset.
                if not _index_job_for_asset(cur, project_id, a["id"]):
                    jobs.append(_enqueue(cur, project_id, user_id, "index",
                                         {"asset_id": a["id"]}))

        placed_version, placed = None, 0
        if promoted is None:
            # The main footage already exists (or the tray is images/music
            # only). If an EDL exists, splice now; otherwise the worker's
            # sweep places these the moment the main index seeds one.
            edl_row = _latest_edl(cur, project_id)
            if not edl_row and not original:
                # No main video anywhere and none in the tray: a canvas
                # program (images-only tray). Seed it so placement lands.
                has_visual = any(a["kind"] in ("video_clip", "image_ref")
                                 and a["id"] not in reference_ids
                                 for a in ordered)
                if has_visual:
                    cur.execute("""INSERT INTO edls (project_id, version,
                                                     json, created_by)
                                   VALUES (%s, 1, %s, 'user')""",
                                (project_id,
                                 Json(wschemas.canvas_edl())))
            placed_version, placed = _place_tray_now(cur, project_id,
                                                     session_id, user_id)
        n = len(ordered)
        timeline_n = n - len(reference_ids)
        # ONE technical message at the start of a session, not two. When this
        # submit promoted main footage, the index greet ("your video is ready
        # to edit…") arrives minutes later at most and already counts the
        # extra uploads — posting a "got your uploads, analyzing" ack first
        # meant every new project opened with two system messages in a row
        # (the second of which quoted a UUID filename at the user). The tray
        # UI itself shows the submit, and the prep screen shows the analyzing
        # state. The ack survives ONLY for tray-only additions to an existing
        # project, where no index greet will speak for them.
        if session_id and promoted is None and (placed or jobs):
            if timeline_n:
                if placed:
                    where = "placed on the timeline"
                elif autoplace:
                    where = "joining the timeline"
                else:
                    where = "ready to use (not added to the timeline)"
                what = (f"{timeline_n} upload"
                        f"{'s' if timeline_n != 1 else ''} "
                        + where
                        + (" in your order" if placed or autoplace else ""))
                if reference_ids:
                    what += (f"; {len(reference_ids)} kept as "
                             f"reference{'s' if len(reference_ids) != 1 else ''}")
            else:
                what = (f"{len(reference_ids)} reference"
                        f"{'s' if len(reference_ids) != 1 else ''} ready — "
                        "I'll study them without adding them to the timeline")
            cur.execute("""INSERT INTO chat_messages (session_id, role,
                                                      content, meta)
                           VALUES (%s, 'assistant', %s, %s)""",
                        (session_id,
                         "Got your uploads — " + what + ".",
                         Json({"kind": "tray_submitted"})))
    result = {"ok": True, "submitted": n,
              "references": len(reference_ids),
              "selection_pool": visual_candidates if not autoplace else 0,
              "promoted_asset_id":
                  promoted["id"] if promoted is not None else None,
              "main_index_job_id": main_index_job,
              "placed_version": placed_version,
              "index_jobs": jobs}
    if locked_message_id is not None:
        result.update(_upload_subscription_payload(
            promoted["id"], locked_message_id))
        record_client_event(
            user_id, project_id, "subscription_upload_locked",
            detail={"asset_id": promoted["id"], "surface": "tray"},
            origin="server")
    return jsonify(result)


def _pending_original(cur, project_id, asset_id):
    cur.execute("""SELECT * FROM assets
                   WHERE id = %s AND project_id = %s AND kind = 'original'""",
                (asset_id, project_id))
    a = cur.fetchone()
    if not a:
        return None, ({"error": "Video not found"}, 404)
    if (a.get("meta") or {}).get("upload_state") != "pending":
        # Already finished. Idempotent by design: the studio retries this POST
        # after a network blip, and a finished background upload must not be
        # reported as an error to a client that simply lost the response.
        return a, ({"asset_id": a["id"], "upload_state": "ready",
                    "duplicate": True}, 200)
    return a, None


@video_bp.route("/projects/<int:project_id>/uploads/original-progress",
                methods=["POST"])
@token_required
def original_upload_progress(user_id, project_id):
    """Stamp how far the background original upload has got.

    Purely so the product can be HONEST later: an export attempted before the
    original lands says "your video is 62% uploaded" instead of a bare refusal,
    and an abandoned upload is visible in admin rather than looking like a
    project that simply never exported.
    """
    data = request.get_json() or {}
    try:
        frac = max(0.0, min(1.0, float(data.get("progress") or 0)))
    except (TypeError, ValueError):
        return jsonify({"error": "progress must be a number"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        a, early = _pending_original(cur, project_id, data.get("asset_id"))
        if early:
            return jsonify(early[0]), early[1]
        cur.execute("""UPDATE assets
                       SET meta = meta || %s WHERE id = %s""",
                    (Json({"upload_progress": round(frac, 4)}), a["id"]))
    return jsonify({"ok": True}), 200


@video_bp.route("/projects/<int:project_id>/uploads/original-ready",
                methods=["POST"])
@token_required
def original_upload_ready(user_id, project_id):
    return _start_waiting_export(
        user_id, project_id,
        _original_ready(user_id, project_id, request.get_json() or {}))


WAITING_EXPORT_DAYS = 7


def _waiting_export(cur, project_id):
    """The version of the export that asked for this project's original before
    it had landed and has not started since, or None. The newest saved
    version: an edit made while waiting is what the customer wants now."""
    cur.execute("""
        SELECT b.created_at,
               (SELECT MAX(version) FROM edls WHERE project_id = %s) AS version
          FROM client_events b
         WHERE b.project_id = %s AND b.kind = 'export_blocked'
           AND b.detail->>'code' = 'original_uploading'
           AND b.detail->>'origin' = 'server'
           AND b.created_at > now() - make_interval(days => %s)
           AND NOT EXISTS (SELECT 1 FROM client_events s
                            WHERE s.project_id = b.project_id
                              AND s.kind IN ('export_job_started',
                                             'export_waiting_resumed')
                              AND s.created_at >= b.created_at)
         ORDER BY b.id DESC LIMIT 1""",
                (project_id, project_id, WAITING_EXPORT_DAYS))
    row = cur.fetchone()
    return int(row["version"]) if row and row.get("version") else None


def _start_waiting_export(user_id, project_id, ready=None):
    """Start the export that was waiting for this original. Returns `ready`.

    P0 #1355 (13 Dec 2026, project 6777): a customer paid, pressed Download and
    was told the original had to finish uploading first. Nothing remembered the
    request, so landing the file would still have left them without a video."""
    status = ready[1] if isinstance(ready, tuple) else 200
    if status != 200:
        return ready
    try:
        with vdb() as conn:
            cur = conn.cursor()
            version = _waiting_export(cur, project_id)
            if version is not None and not _subscribe_gate_applies(cur, user_id):
                out = _request_final(cur, user_id, project_id, version,
                                     reuse_existing=True)
                body, code = out if isinstance(out, tuple) else (out, 200)
                # An edit running now holds it back; /exports/ready asks again
                # when that edit is done. Any other answer settles the wait.
                if (body.get_json(silent=True) or {}).get("code") != \
                        "edit_in_progress":
                    record_client_event(
                        user_id, project_id, "export_waiting_resumed",
                        detail={"version": version, "status": code},
                        origin="server")
                print(f"[uploads] project {project_id}: the original landed, "
                      f"waiting export of v{version} answered {code}",
                      flush=True)
    except Exception as e:  # noqa: BLE001 (the upload itself has landed)
        print(f"[uploads] project {project_id}: waiting export did not start: "
              f"{type(e).__name__}: {e}", flush=True)
    return ready


def _original_ready(user_id, project_id, data):
    """The background upload of the real original finished — verify and adopt it.

    This is the moment the deferred half of a proxy-first upload becomes real,
    so it repeats the checks the normal path does at completion: finalize the
    multipart, confirm the object exists, and sniff its magic bytes. An
    original that fails them leaves `upload_state` pending rather than being
    adopted, because a project whose export would die is better described as
    still missing its video than as ready.
    """
    storage.ensure_mode()
    asset_id = data.get("asset_id")
    upload_id = data.get("upload_id")
    parts = data.get("parts") or []
    # COMPLETING A MULTIPART UPLOAD WITH NO PARTS IS A DELETE (round 61).
    # The relay path writes the object whole and then has no parts to report;
    # a caller that still sent its upload_id would ask S3 to assemble the key
    # out of nothing, replacing bytes that are already correctly in place. The
    # client clears the id, and this makes it impossible to get wrong from any
    # client, including an old bundle in an open tab.
    if upload_id and not parts:
        upload_id = None

    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        a, early = _pending_original(cur, project_id, asset_id)
        if early:
            return jsonify(early[0]), early[1]
        key = a["storage_key"]

    if upload_id:
        failed = _finish_multipart(user_id, project_id, key, upload_id, parts,
                                   {"kind": "original",
                                    "stage": "original_ready"})
        if failed:
            return jsonify(failed[0]), failed[1]

    nbytes = storage.head_bytes(key)
    if nbytes is None:
        record_client_event(user_id, project_id, "upload_failed", detail={
            "reason": "original missing in storage after background upload",
            "kind": "original", "stage": "original_ready"}, origin="server")
        return jsonify({"error": "Uploaded file not found in storage"}), 400
    if nbytes > storage.max_upload_bytes():
        return jsonify({"error": "File exceeds the upload size limit"}), 400
    head = storage.get_range(key, 64)
    if storage.content_matches_kind(head, "original") is False:
        return jsonify({"error": "That file's contents don't match a video"}), 400

    # ── Check the claim against the file ─────────────────────────────────
    # The edit was built against a duration the BROWSER reported, because for
    # the whole time the project has been editable this object did not exist.
    # Now it does, so verify it — reading the moov atom over a few ranged
    # requests, never downloading the file. A mismatch means every timestamp in
    # the EDL is measured against the wrong length, and the first thing that
    # would notice is the export.
    #
    # Fails OPEN: an unparseable container is not evidence the browser lied,
    # and refusing an upload over an unreadable header would break exactly the
    # long-tail formats this check cannot help with anyway.
    claimed = a.get("duration_s")
    drift = None
    if claimed and (a.get("meta") or {}).get("client_proxy_key"):
        actual = mp4probe.duration_of_key(storage, key, nbytes)
        if actual and abs(actual - float(claimed)) > _ORIGINAL_DRIFT_TOLERANCE_S:
            drift = {"claimed_s": round(float(claimed), 2),
                     "actual_s": round(actual, 2)}
    # Ticket #77 (p6428): the browser's proxy can come out with no sound
    # while the original has it (a browser with an AAC decoder but no AAC
    # encoder). The project was indexed and edited silent. The original's own
    # boxes settle it in a few ranged reads; when it has the sound the proxy
    # lost, re-index from the original, the same repair as a duration drift.
    lost_sound = False
    proxy_key = (a.get("meta") or {}).get("client_proxy_key")
    if proxy_key and mp4probe.has_sound_of_key(storage, proxy_key) is False:
        lost_sound = mp4probe.has_sound_of_key(storage, key, nbytes) is True

    with vdb() as conn:
        cur = conn.cursor()
        patch = {"upload_state": "ready", "upload_progress": 1.0}
        if drift:
            patch["duration_drift"] = drift
        if lost_sound:
            patch["proxy_lost_sound"] = True
        cur.execute("""UPDATE assets SET bytes = %s, meta = meta || %s
                       WHERE id = %s""", (nbytes, Json(patch), asset_id))
        # Shorts (round 99): generated clips share this object BY KEY, and a
        # run that happened while the original was still uploading deferred
        # its exports. The bytes are real now — flip the children's copies
        # and fan the waiting finals out.
        cur.execute("SELECT user_id, meta FROM projects WHERE id = %s",
                    (project_id,))
        prow = cur.fetchone()
        account_gated = _subscribe_gate_applies(cur, user_id)
        shorts_meta = ((prow or {}).get("meta") or {}).get("shorts") or {}
        if not account_gated and shorts_meta.get("finals_deferred"):
            cur.execute("""UPDATE assets SET meta = meta || %s
                           WHERE kind = 'original' AND storage_key = %s
                             AND project_id IN (SELECT id FROM projects
                                            WHERE parent_project_id = %s)""",
                        (Json({"upload_state": "ready",
                               "upload_progress": 1.0}), key, project_id))
            released = 0
            for c in shorts_meta.get("clips") or []:
                cid, v = c.get("child_project_id"), c.get("edl_version")
                if not cid or not v or not c.get("final_deferred"):
                    continue
                cur.execute("""SELECT 1 FROM video_jobs
                               WHERE project_id = %s AND type = 'final'
                               LIMIT 1""", (cid,))
                if cur.fetchone():
                    continue
                _enqueue(cur, cid, prow["user_id"], "final",
                         {"edl_version": v, "source": "shorts_deferred"})
                c["final_deferred"] = False
                released += 1
            if released:
                shorts_meta["finals_deferred"] = False
                cur.execute("""UPDATE projects
                               SET meta = COALESCE(meta, '{}'::jsonb)
                                   || jsonb_build_object('shorts',
                                                         %s::jsonb)
                               WHERE id = %s""",
                            (json.dumps(shorts_meta), project_id))
                print(f"[uploads] project {project_id}: original landed — "
                      f"released {released} deferred short export(s)",
                      flush=True)
        if (drift or lost_sound) and not account_gated:
            # Re-index from the ORIGINAL. No client_proxy_key on the payload,
            # so the indexer takes the ordinary trusted path — which is the
            # same self-healing rule the worker already applies whenever the
            # original turns out to exist.
            cur.execute("""SELECT user_id FROM projects WHERE id = %s""",
                        (project_id,))
            owner = cur.fetchone()
            _enqueue(cur, project_id, owner["user_id"], "index",
                     {"asset_id": asset_id, "reindex": True})
            why = (f"original is {drift['actual_s']}s but the browser "
                   f"claimed {drift['claimed_s']}s" if drift else
                   "the browser's proxy lost the original's sound")
            print(f"[uploads] project {project_id}: {why} — re-indexing "
                  f"from the original", flush=True)

    record_client_event(user_id, project_id, "upload_original_ready", detail={
        "bytes": nbytes, **({"duration_drift": drift} if drift else {}),
        **({"proxy_lost_sound": True} if lost_sound else {})},
        origin="server")
    return jsonify({"asset_id": asset_id, "upload_state": "ready",
                    "bytes": nbytes,
                    "subscribe_gated": account_gated,
                    **({"reindexing": True}
                       if (drift or lost_sound) and not account_gated
                       else {})}), 200


# ------------------------------------------------------------------ #
#  Index                                                               #
# ------------------------------------------------------------------ #

@video_bp.route("/projects/<int:project_id>/index/status", methods=["GET"])
@token_required
def index_status(user_id, project_id):
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        original = _active_original(cur, project_id)
        indexed = bool(original and _index_row(cur, original["sha256"]))
        cur.execute("""SELECT id, state, progress, error FROM video_jobs
                       WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                       ORDER BY id DESC LIMIT 1""", (project_id,))
        job = cur.fetchone()
    return jsonify({
        "indexed": indexed,
        "job": ({"id": job["id"], "state": job["state"],
                 "progress": job["progress"], "error": job["error"]}
                if job else None),
    })


@video_bp.route("/projects/<int:project_id>/index", methods=["GET"])
@token_required
def get_index(user_id, project_id):
    """Trimmed index for the transcript panel: no sheet/thumb keys, no captions."""
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        original = _active_original(cur, project_id)
        if not original or not original["sha256"]:
            return jsonify({"error": "No indexed video"}), 404
        cur.execute("SELECT json FROM indexes WHERE video_sha256 = %s",
                    (original["sha256"],))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "No indexed video"}), 404
    idx = row["json"]
    return jsonify({"index": {
        "video": idx.get("video"),
        "sentences": idx.get("sentences", []),
        "words": idx.get("words", []),
        "silences": idx.get("silences", []),
        "shots": [{"id": s.get("id"), "start": s.get("start"), "end": s.get("end")}
                  for s in idx.get("shots", [])],
    }})


TRANSCRIPT_MAX_CHARS = 400
_WORD_RE = re.compile(r"\S+")


def _retokenize_span(new_text, t0, t1, speaker=None):
    """Split corrected sentence text into word tokens and lay them across the
    sentence's [t0,t1] window, proportional to token length. Captions are
    word-timed, so the corrected words must carry timings or karaoke captions
    would desync.

    The rewritten words inherit the sentence's SPEAKER (the user retyped that
    person's line, not somebody else's) and re-derive their own filler flag,
    so an edit cannot quietly take a video from diarized to undiarized.
    """
    toks = _WORD_RE.findall(new_text)
    if not toks:
        return []
    t0 = float(t0)
    t1 = max(float(t1), t0 + 0.05)
    span = t1 - t0
    weights = [max(len(t), 1) for t in toks]
    total = float(sum(weights))
    out, cursor = [], t0
    for i, (tok, w) in enumerate(zip(toks, weights)):
        wt0 = cursor
        wt1 = t1 if i == len(toks) - 1 else cursor + span * (w / total)
        out.append({"w": tok, "t0": round(wt0, 3), "t1": round(wt1, 3),
                    "speaker": speaker,
                    "filler": wschemas.is_filler_token(tok)})
        cursor = wt1
    return out


def _apply_transcript_edit(idx, sentence_id, new_text):
    """Return (new_index_dict, updated_sentence) or (None, error_msg).

    Rebuilds the whole word list from the sentence partition so every
    sentence's absolute wi0/wi1 stays consistent after the edited sentence
    changes its word count. Sentences produced by group_sentences tile the
    word list contiguously, so slicing each by its own wi0/wi1 is lossless."""
    sentences = idx.get("sentences") or []
    words = idx.get("words") or []
    target = next((s for s in sentences if s.get("id") == sentence_id), None)
    if not target:
        return None, "sentence not found"

    def _slice(s):
        wi0, wi1 = s.get("wi0"), s.get("wi1")
        if isinstance(wi0, int) and isinstance(wi1, int) \
                and 0 <= wi0 <= wi1 < len(words):
            # The WHOLE word, not a three-field copy. This used to rebuild
            # {w,t0,t1} and drop everything else, which after round 69 would
            # mean correcting one line of the transcript silently stripped
            # speaker labels and filler tags from the ENTIRE video — taking
            # remove_filler_words back to a no-op for that project.
            return [dict(w) for w in words[wi0:wi1 + 1]]
        return None

    new_words, new_sentences, updated = [], [], None
    for s in sentences:
        s2 = dict(s)
        if s.get("id") == sentence_id:
            toks = _retokenize_span(new_text, s.get("t0"), s.get("t1"),
                                    speaker=s.get("speaker"))
            s2["text"] = new_text
            updated = s2
        else:
            toks = _slice(s)
            # An un-sliceable neighbour (older index without word indices)
            # means we can't safely rebuild — fall back to a text-only edit.
            if toks is None:
                text_only = [dict(x) for x in sentences]
                for x in text_only:
                    if x.get("id") == sentence_id:
                        x["text"] = new_text
                        updated = x
                out = dict(idx)
                out["sentences"] = text_only
                return out, updated
        s2["wi0"] = len(new_words)
        s2["wi1"] = len(new_words) + len(toks) - 1
        new_words.extend(toks)
        new_sentences.append(s2)

    out = dict(idx)
    out["sentences"] = new_sentences
    out["words"] = new_words
    return out, updated


@video_bp.route("/projects/<int:project_id>/transcript", methods=["PATCH"])
@token_required
def edit_transcript(user_id, project_id):
    """Correct one transcript sentence (e.g. a mis-heard brand name). Updates
    the shared index in place so future captions + agent turns use the fix.
    Body: {sentence_id, text}."""
    data = request.get_json(silent=True) or {}
    sentence_id = (data.get("sentence_id") or "").strip()
    new_text = (data.get("text") or "").strip()
    if not sentence_id or not new_text:
        return jsonify({"error": "sentence_id and text are required"}), 400
    if len(new_text) > TRANSCRIPT_MAX_CHARS:
        return jsonify({"error": f"text too long (max {TRANSCRIPT_MAX_CHARS} "
                                 "characters)"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        # Block edits mid-index — the worker would overwrite them on completion.
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                         AND state IN ('queued','running') LIMIT 1""",
                    (project_id,))
        if cur.fetchone():
            return jsonify({"error": "The video is still being analyzed — "
                                     "try again in a moment."}), 409
        original = _active_original(cur, project_id)
        if not original or not original["sha256"]:
            return jsonify({"error": "No indexed video"}), 404
        # The index is content-addressed (one shared row per video_sha256), so
        # a write would bleed into any OTHER user who uploaded the byte-identical
        # file. Fail closed if this video's hash is shared across accounts — the
        # correction must never mutate a stranger's transcript.
        cur.execute("""SELECT 1 FROM assets a JOIN projects p ON p.id = a.project_id
                       WHERE a.sha256 = %s AND a.kind = 'original'
                         AND p.user_id <> %s LIMIT 1""",
                    (original["sha256"], int(user_id)))
        if cur.fetchone():
            return jsonify({"error": "This video is shared with another account, "
                                     "so its transcript can't be edited here."}), 409
        cur.execute("SELECT json FROM indexes WHERE video_sha256 = %s FOR UPDATE",
                    (original["sha256"],))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "No indexed video"}), 404
        new_index, updated = _apply_transcript_edit(
            row["json"], sentence_id, new_text)
        if new_index is None:
            return jsonify({"error": updated}), 404
        cur.execute("UPDATE indexes SET json = %s WHERE video_sha256 = %s",
                    (Json(new_index), original["sha256"]))
        # Do captions currently pull from the transcript? If so the studio can
        # offer a one-click re-render so the correction shows on screen. NOTE:
        # edls.json['captions'] is a 3-way union — dict (from_transcript), None
        # (off), or a LIST (manual items) — so guard with isinstance before .get.
        cur.execute("""SELECT json FROM edls WHERE project_id = %s
                       ORDER BY version DESC LIMIT 1""", (project_id,))
        edl_row = cur.fetchone()
        caps = edl_row["json"].get("captions") if edl_row else None
        captions_active = bool(isinstance(caps, dict)
                               and caps.get("mode") == "from_transcript")
    return jsonify({"ok": True, "sentence": updated,
                    "captions_active": captions_active})


# ------------------------------------------------------------------ #
#  Consolidated live state — ONE endpoint the studio polls             #
# ------------------------------------------------------------------ #

@video_bp.route("/projects/<int:project_id>/state", methods=["GET"])
@token_required
def project_state(user_id, project_id):
    """Everything the studio needs per polling tick in one response:
    new messages (after_id), job progress, the latest EDL, the version
    list with render pointers, the newest preview, and music assets.
    A page refresh must never be required — this endpoint is the reason."""
    after_id = request.args.get("after_id", type=int) or 0
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404

        original = _active_original(cur, project_id)
        idx_row = _index_row(cur, original["sha256"]) if original else None
        indexed = bool(idx_row)
        account_walled = bool(original and _subscribe_gate_applies(cur, user_id))
        subscription_locked = bool(
            account_walled and not _trial_admission(cur, user_id, project_id))
        if (subscription_locked and not after_id and not idx_row
                and not _media_purged(original)):
            subscription_locked = _readmit_walled_first_video(
                cur, user_id, project_id, original)
        trial_status = _trial_status(cur, user_id, project_id,
                                     subscribed=not account_walled)
        # The retention sweep removed the active original's file: nothing can
        # be re-indexed or re-rendered from it, so neither self-heal below may
        # queue a job that can only fail, and the Studio shows a notice.
        source_purged = _media_purged(original)
        edl = _latest_edl(cur, project_id)

        # SELF-HEAL: the current edit must always have a render on the way.
        #
        # Belt to the braces above. Any path that fails to enqueue a preview —
        # the concurrency cap that used to skip it, a 500 between the EDL
        # insert and the enqueue, a future caller that simply forgets — leaves
        # the newest EDL with no job, and the studio waits on a render that
        # will never be requested. There is no error to see and no button to
        # press: the progress bar just sits full.
        #
        # Naturally idempotent, which is what makes it safe to run on every
        # poll: the moment a job row exists for that version the condition is
        # false. A FAILED job also counts as existing, so a render that keeps
        # dying is never re-queued in a loop here — that is the retry path's
        # job, and it has its own bounded budget.
        # Scoped to USER edits deliberately. An agent turn enqueues its own
        # preview and has its own retry path, so healing those would (a) race
        # a turn that is about to enqueue one for the same version, and (b)
        # speculatively render every project whose last EDL was the agent's
        # opening version — 56 of them at the time of writing, none of which
        # anyone had asked to see. The bug was in the user-edit path, where
        # this write is the only thing that ever enqueues.
        # A version can also be covered WITHOUT a job: an edit that renders the
        # same programme as an earlier version adopts its encode outright
        # (_preview_twin). Without this clause the heal fires on every one of
        # those and re-queues exactly the render the adoption exists to avoid —
        # it did, on the first run of the studio test.
        # ...and EXCEPT while a client is drafting this exact version and will
        # ask for the render itself — see _should_heal_preview.
        drafting = request.args.get("drafting", type=int)
        # Round 67b + round 94: agent-made versions normally belong to their
        # writer — a live turn renders its own preview, an MCP session calls
        # render_preview itself. The heal extends to them only when they are
        # ORPHANED: the newest turn FAILED, or nothing is live in either lane
        # and the version has sat unrendered past a grace window (an MCP
        # write with no render left the studio's bar spinning forever —
        # see _agent_version_orphaned).
        agent_orphaned = False
        if edl and edl.get("created_by") != "user":
            cur.execute("""SELECT DISTINCT ON (type) type, state
                           FROM video_jobs
                           WHERE project_id = %s
                             AND type IN ('agent_turn', 'mcp_tool')
                           ORDER BY type, id DESC""", (project_id,))
            lanes = {r["type"]: r["state"] for r in cur.fetchall()}
            cur.execute("""SELECT created_at < NOW() - INTERVAL '45 seconds'
                             AS aged
                           FROM edls WHERE project_id = %s AND version = %s""",
                        (project_id, edl["version"]))
            aged_row = cur.fetchone()
            agent_orphaned = _agent_version_orphaned(
                lanes.get("agent_turn"), lanes.get("mcp_tool"),
                bool(aged_row and aged_row["aged"]))
        # An explicitly playable edit is a document, not a missing MP4.
        # Its intent survives reloads and closed tabs; explicit preview/export
        # requests remain available and keep their normal recovery behavior.
        on_demand = False
        if edl:
            cur.execute("""SELECT 1 FROM chat_messages
                           WHERE session_id = %s AND role = 'activity'
                             AND meta->>'edl_version' = %s
                             AND meta->>'preview_mode' = 'on_demand' LIMIT 1""",
                        (p["chat_session_id"], str(edl["version"])))
            on_demand = cur.fetchone() is not None
        if edl:
            edl["preview_on_demand"] = on_demand
        if (not subscription_locked and not on_demand and not source_purged
                and _should_heal_preview(edl, indexed, drafting,
                                         agent_orphaned)):
            cur.execute("""SELECT 1 FROM video_jobs
                           WHERE project_id = %s AND type = 'preview'
                             AND (payload->>'edl_version')::int = %s
                           LIMIT 1
                           """, (project_id, edl["version"]))
            covered = cur.fetchone() is not None
            if not covered:
                # The cast is guarded: meta is worker-written JSON, and ONE row
                # with a non-numeric edl_version would raise here and take the
                # whole state poll — the studio's heartbeat — down with it.
                cur.execute("""SELECT 1 FROM assets
                               WHERE project_id = %s AND kind = 'render'
                                 AND meta->>'variant' = 'preview'
                                 AND meta->>'edl_version' ~ '^[0-9]+$'
                                 AND (meta->>'edl_version')::int = %s
                               LIMIT 1""", (project_id, edl["version"]))
                covered = cur.fetchone() is not None
            if not covered and p.get("kind") == "short":
                # Round 100 — a shorts child already rendered a FINAL of this
                # exact version (finals fan out first there). Re-encoding a
                # preview of the same programme was a second full render per
                # short — one extra Cloud Run encode per selected story, all to
                # show pixels the final already has. Adopt the final as the
                # preview instead: same storage key, zero encode, playable
                # the moment the board is opened. Scoped to 'short' projects
                # only — a final carries the outro tail, and the main studio
                # timeline's time base must not absorb it.
                cur.execute("""SELECT id FROM assets
                               WHERE project_id = %s AND kind = 'render'
                                 AND meta->>'variant' = 'final'
                                 AND meta->>'edl_version' ~ '^[0-9]+$'
                                 AND (meta->>'edl_version')::int = %s
                               ORDER BY id DESC LIMIT 1""",
                            (project_id, edl["version"]))
                fin = cur.fetchone()
                if fin:
                    _adopt_preview(cur, project_id, fin["id"],
                                   edl["version"])
                    covered = True
                    print(f"[state] short {project_id}: EDL "
                          f"v{edl['version']} preview adopted from its "
                          "final — no re-encode", flush=True)
            if not covered:
                print(f"[state] project {project_id}: EDL v{edl['version']} "
                      f"had no preview job — enqueuing one", flush=True)
                _enqueue(cur, project_id, user_id, "preview",
                         {"edl_version": edl["version"],
                          "source": "user_edit", "self_heal": True})

        if not account_walled and not source_purged:
            _resume_failed_export(cur, user_id, project_id, edl, original)

        # A proxy-only job (upload_proxy.py) is an index row but not an
        # analysis: the Studio sees it as "upload_proxy", never as "index"
        # (its progress bar and "Analyzing" copy belong to a real analysis).
        cur.execute("""
            SELECT DISTINCT ON (jtype) id, jtype AS type, state, progress,
                   error, updated_at, heartbeat_at, created_at, total_claims,
                   live_step
            FROM (SELECT id, state, progress, error, updated_at,
                         heartbeat_at, created_at, total_claims,
                         payload->'live_step' AS live_step,
                         CASE WHEN type = 'index'
                                   AND COALESCE(payload->>'proxy_only', '')
                                       = 'true'
                              THEN 'upload_proxy' ELSE type END AS jtype
                    FROM video_jobs WHERE project_id = %s) j
            ORDER BY jtype, id DESC
        """, (project_id,))
        jobs = {r["type"]: {
            "id": r["id"], "state": r["state"], "progress": r["progress"],
            "error": r["error"], "updated_at": r["updated_at"].isoformat(),
            # A turn inside one long step writes nothing but its heartbeat:
            # the Studio reads it to know the turn is alive (ticket #842).
            "heartbeat_at": (r["heartbeat_at"].isoformat()
                             if r["heartbeat_at"] else None),
            **live_step.for_job(r),
        } for r in cur.fetchall()}

        # Self-heal on open, two cases, both BOUNDED to 2 index jobs per
        # project per 6 hours so no condition can ever loop the worker:
        #  1. stale index — built by an older pipeline version; re-index in
        #     the background (the old index keeps serving meanwhile).
        #  2. dead project — the last index job FAILED (worker death, OOM)
        #     and nothing would ever retry it. The failure note tells users
        #     "re-open the project to try again"; this makes that true —
        #     before, a failed analysis left the project dead forever.
        # The index lane also handles uploaded clips and music.  Recovery is
        # about the ACTIVE ORIGINAL only: a later successful attachment job
        # must not mask its failed analysis, block its retry, or spend its
        # bounded retry allowance.
        main_index = _index_job_state(
            cur, project_id, original["id"] if original else None)
        ij = main_index if main_index["id"] is not None else None
        idx_active = main_index["active"]
        heal_reason = None
        # is_reindex distinguishes the cases for the worker: a stale-pipeline
        # refresh must stay QUIET in chat (the project already greeted and may
        # have edits), while a heal of a never-successful index is the user's
        # FIRST analysis and should greet normally when it lands.
        is_reindex = False
        if (not subscription_locked and idx_row
                and idx_row.get("pipeline_version", 1) != PIPELINE_VERSION):
            heal_reason = (f"pipeline v{idx_row.get('pipeline_version')} != "
                           f"v{PIPELINE_VERSION}")
            is_reindex = True
        # The vision_blind heal is GONE with pipeline v10: a v10 index has no
        # captions BY DESIGN (the filmstrip is the visual record), so that
        # test would re-enqueue every healthy project forever — and every
        # genuinely blind pre-v10 row is already caught by the pipeline
        # mismatch above.
        elif (not subscription_locked and original and not idx_row
              and ij and ij["state"] == "failed"
              and ij.get("failure_kind") not in PERMANENT_INDEX_FAILURES):
            heal_reason = "last index job failed"
        elif (not subscription_locked and original and idx_row
              and ij and ij["state"] == "failed"):
            # A shared-sha index row (another project indexed the same file)
            # can exist while THIS project's setup died mid-cache-hit — sha
            # set, "indexed" true, but no proxy/EDL of its own, so its player
            # never loads. Re-running the job is a fast cache-hit that
            # finishes the per-project setup.
            cur.execute("""SELECT 1 FROM assets
                           WHERE project_id = %s AND kind = 'proxy'
                             AND sha256 = %s
                             AND NOT (COALESCE(meta, '{}'::jsonb)
                                      ? 'playable_copy') LIMIT 1""",
                        (project_id, original["sha256"]))
            if not cur.fetchone():
                heal_reason = "index cache-hit setup incomplete (no proxy)"
        elif (not subscription_locked and original and not idx_row
              and not ij):
            # Uploads made before checkout deliberately have no job. The first
            # state poll after Paddle activates the account releases exactly
            # one analysis job without asking the user to re-upload.
            heal_reason = "subscription unlocked; analysis not started"
        if heal_reason and not idx_active and not source_purged:
            # Serialize with concurrent polls (two tabs on one project): both
            # could pass the checks above and burn the whole heal budget on
            # duplicate enqueues. Lock the project row, re-check under it.
            cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE",
                        (project_id,))
            # Re-read under the project lock: concurrent polls can both have
            # observed the same failed main upload before either enqueues.
            main_index = _index_job_state(cur, project_id, original["id"])
            still_idle = not main_index["active"]
            # < 3: the upload's own index job counts too, so this allows the
            # original attempt plus two heals per 6h — bounded, but "re-open
            # the project to try again" stays true on the first re-open. Clip
            # and music perception jobs do not consume this asset's budget.
            if still_idle and main_index["recent_count"] < 3:
                current_app.logger.info("project %s: re-indexing (%s)",
                                        project_id, heal_reason)
                if not idx_row and not ij:
                    # The upload met the wall and checkout unlocked it: the
                    # paying customer's first video gets the First cut too.
                    _admit_unlocked_upload(cur, user_id, project_id, original)
                _enqueue(cur, project_id, user_id, "index",
                         {"asset_id": original["id"],
                          "reindex": is_reindex})
            elif still_idle:
                current_app.logger.warning(
                    "project %s: NOT re-indexing (%s) — hit the "
                    "3-jobs-per-6h self-heal bound", project_id, heal_reason)

        # First page 2500, follow-ups 500. A busy project holds thousands of
        # activity rows, and at 500/page the studio spent its first minute
        # filtering chat against PARTIAL history (2-8s per polling tick per
        # page) — the version stepper and the rewind filter both compute
        # from message stamps, so they were wrong until the backlog arrived.
        page = 2500 if not after_id else 500
        cur.execute("""SELECT id, role, content, meta, created_at
                       FROM chat_messages
                       WHERE session_id = %s AND id > %s
                       ORDER BY id ASC LIMIT %s""",
                    (p["chat_session_id"], after_id, page))
        msgs = cur.fetchall()

        cur.execute("""SELECT version, created_by, created_at FROM edls
                       WHERE project_id = %s ORDER BY version DESC LIMIT 100""",
                    (project_id,))
        versions = cur.fetchall()

        cur.execute("""SELECT id, kind, storage_key, duration_s, sha256, meta,
                              created_at
                       FROM assets
                       WHERE project_id = %s
                         AND kind IN ('render', 'music', 'proxy',
                                      'video_clip', 'image_ref')
                         AND NOT (COALESCE(meta, '{}'::jsonb)
                                  ? 'r2_purged_at')
                       ORDER BY id DESC LIMIT 300""", (project_id,))
        extra = cur.fetchall()
        _gate = _final_gate(cur, project_id, user_id)

    renders = [a for a in extra if a["kind"] == "render"]
    by_version = {}
    # `extra` is ordered id DESC, so the FIRST render seen per (version, variant)
    # is the NEWEST asset for it — keep that one. Overwriting on every row (the
    # old behaviour) left the OLDEST re-render of a version as its pointer.
    for a in renders:
        m = a.get("meta") or {}
        v, variant = m.get("edl_version"), m.get("variant")
        # int(v) on a malformed meta value used to raise straight out of the
        # request — and /state is polled every 2s, so one bad asset row bricked
        # the whole project's studio forever. Skip the row instead.
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        bv = by_version.setdefault(v, {})
        if variant == "final" and not _gate(a["id"], m, v):
            continue          # stale card, transitions or watermark: re-export
        if variant not in bv:
            # object_id names the bytes, not the row. Two versions that render
            # the same programme share one encode (see _preview_twin), and the
            # studio must not tear the video down and reload it to show a
            # picture that is already on screen — pressing Split would restart
            # playback from zero.
            bv[variant] = {"id": a["id"], "created_at": a["created_at"],
                           "object_id": m.get("reused_from_asset_id")
                           or a["id"],
                           # Q8: a First cut is delivered on its draft and
                           # the 720p render follows; the Studio says so
                           "quality": m.get("quality")}
    # The preview the player should show is the render of the NEWEST edl version
    # — NOT merely the newest render asset id. A late re-render of an OLDER
    # version (a version-picker tap, a retried/redelivered job) inserts a higher
    # asset id for a lower version; picking "newest id" then flips the player
    # back to that older cut/caption state. Pick by max version, and expose the
    # newest-asset id per version to the version list.
    latest_preview = None
    preview_versions = [v for v, d in by_version.items() if d.get("preview")]
    if preview_versions:
        vmax = max(preview_versions)
        pv = by_version[vmax]["preview"]
        latest_preview = {"asset_id": pv["id"], "edl_version": vmax,
                          "object_id": pv.get("object_id") or pv["id"],
                          "created_at": pv["created_at"].isoformat(),
                          "quality": pv.get("quality")}
    # The tray is its own surface: staged uploads never appear in the music
    # picker or the media picker until Submit commits them.
    def _is_staged(a):
        return bool((a.get("meta") or {}).get("staged"))

    tray = sorted([a for a in extra if _is_staged(a)],
                  key=lambda a: ((a.get("meta") or {}).get("tray_pos")
                                 if isinstance((a.get("meta") or {})
                                               .get("tray_pos"),
                                               (int, float)) else 1e9,
                                 a["id"]))
    music = [a for a in extra if a["kind"] == "music" and not _is_staged(a)]
    proxies = [a for a in extra if a["kind"] == "proxy"]
    # Only ever hand back a proxy that belongs to the ACTIVE original. The
    # proxies[0] fallback could serve a previous upload's proxy (a different
    # video) in the window after a re-upload before its own proxy is built.
    proxy = next((a for a in proxies
                  if original and a["sha256"] == original["sha256"]), None)

    shorts_meta = (p.get("meta") or {}).get("shorts") or {}
    reference = next((a for a in extra if a["kind"] == "video_clip"
                      and (a.get("meta") or {}).get("role")
                      == "shorts_reference"), None)
    return jsonify({
        "project": {"id": p["id"], "title": p["title"],
                    "kind": p.get("kind") or "edit",
                    "parent_project_id": p.get("parent_project_id"),
                    # Enough for the studio to draw the tab + badge without a
                    # second request; the full board comes from GET /shorts.
                    "shorts": ({"status": shorts_meta.get("status"),
                                "count": len(shorts_meta.get("clips") or [])}
                               if shorts_meta else None),
                    "clip": (p.get("meta") or {}).get("clip"),
                    "reference": ({"asset_id": reference["id"],
                                   # The board's reference CARD pulls its
                                   # frame from the per-asset sprite sheet,
                                   # which is keyed by storage key.
                                   "storage_key": reference["storage_key"],
                                   "duration_s": reference.get("duration_s"),
                                   "filename": (reference.get("meta") or {})
                                   .get("filename"),
                                   "indexed": bool((reference.get("meta")
                                                    or {}).get("indexed"))}
                                  if reference else None)},
        "video": _asset_out(original) if original else None,
        "proxy_asset_id": proxy["id"] if proxy else None,
        "indexed": indexed,
        # {purged_at, asset_id, filename, message} when the retention sweep
        # removed the active original's file; None otherwise. Swept renders,
        # proxies and clips are already left out of every list above.
        "media_purged": source_purged,
        "subscribe_gated": subscription_locked,
        "subscription_offer": (_subscribe_offer_body()
                               if subscription_locked
                               or (trial_status or {}).get(
                                   "export_requires_plan") else None),
        # Owner decision D2: this project's free-trial / First-cut state,
        # only for an admitted project (absent otherwise: today's payload).
        **({"free_trial": trial_status} if trial_status else {}),
        "jobs": jobs,
        # Activity rows go out as plain steps, never the agent's tool text
        # (video_services/chat_display.py; owner, 30 Oct 2026).
        "messages": [chat_display.client_message(r) for r in msgs],
        "last_message_id": msgs[-1]["id"] if msgs else after_id,
        "latest_edl": ({"version": edl["version"], "json": edl["json"],
                        "created_by": edl["created_by"],
                        "preview_on_demand": edl.get("preview_on_demand", False)} if edl else None),
        "edl_versions": [
            {"version": v["version"], "created_by": v["created_by"],
             "created_at": v["created_at"].isoformat(),
             "preview_asset_id":
                 (by_version.get(v["version"], {}).get("preview") or {}).get("id"),
             # object_id names the BYTES (see by_version above). The studio
             # compares it on version picks so an adopted twin never tears
             # down and reloads the identical picture — it was only ever sent
             # by /edls, so every pick fed from this poll reloaded.
             "preview_object_id":
                 (by_version.get(v["version"], {}).get("preview")
                  or {}).get("object_id"),
             "final_asset_id":
                 (by_version.get(v["version"], {}).get("final") or {}).get("id")}
            for v in versions],
        "latest_preview": latest_preview,
        "music_assets": [
            {"id": a["id"], "storage_key": a["storage_key"],
             "filename": (a.get("meta") or {}).get("filename"),
             "duration_s": a["duration_s"]} for a in music],
        # `generated` marks media the AGENT produced inside this project —
        # generated images/video, colour and glitch cards, link downloads,
        # website captures. They are legitimately re-insertable, so they belong
        # in the picker, but they are not the user's own files and the UI must
        # not present them as such.
        "media_assets": [
            {"id": a["id"], "kind": a["kind"],
             "storage_key": a["storage_key"],
             "filename": (a.get("meta") or {}).get("filename"),
             "generated": bool((a.get("meta") or {}).get("generated")
                               or (a.get("meta") or {}).get("fetched")
                               or (a.get("meta") or {}).get("recorded")),
             "indexed": bool((a.get("meta") or {}).get("indexed")),
             "duration_s": a["duration_s"]}
            for a in extra if a["kind"] in ("video_clip", "image_ref")
            and not _is_staged(a)
            # The shorts style reference is analysis input, not b-roll — it
            # must never appear as something to splice into the timeline.
            and (a.get("meta") or {}).get("role") != "shorts_reference"
            # Q8: a stock cutaway the editor fetched and then did not use
            # (the B-roll check dropped it) is not the user's media: listed
            # as "ready to place" it read as an upload ("your uploaded
            # skyline images", a trial reply, 30 Oct)
            and not _unused_broll(a, edl)],
        # The staging tray (round 84): uploads waiting for Submit. The studio
        # renders these as the temporary timeline above the chat and on the
        # timeline panel.
        "tray": [
            {"id": a["id"], "kind": a["kind"],
             "filename": (a.get("meta") or {}).get("filename"),
             "duration_s": a["duration_s"],
             "tray_pos": (a.get("meta") or {}).get("tray_pos")}
            for a in tray],
    })


# ------------------------------------------------------------------ #
#  Chat -> agent turns                                                 #
# ------------------------------------------------------------------ #

@video_bp.route("/projects/<int:project_id>/messages", methods=["GET"])
@token_required
def get_messages(user_id, project_id):
    after_id = request.args.get("after_id", type=int) or 0
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""SELECT id, role, content, meta, created_at
                       FROM chat_messages
                       WHERE session_id = %s AND id > %s
                       ORDER BY id ASC LIMIT 500""",
                    (p["chat_session_id"], after_id))
        rows = cur.fetchall()
    return jsonify({"messages": [chat_display.client_message(r)
                                 for r in rows]})


# How long after the wall a purchase still replays the refused request. 20 of
# 24 era-C payers paid within an hour of the wall; a request from days ago is
# no longer something the user is waiting on.
REPLAY_BLOCKED_WINDOW_H = int(os.getenv("REPLAY_BLOCKED_WINDOW_H", "48"))


@video_bp.route("/projects/<int:project_id>/replay-blocked", methods=["POST"])
@token_required
def replay_blocked(user_id, project_id):
    """After checkout, pick up exactly where the wall stopped this project.

    - The wall refused a typed request (chat): return it so the Studio sends
      it through the ordinary send path with ``client_msg_id`` =
      ``replay-<plans message id>``. That path applies every gate, resumes
      the index and dedupes a retried send; once it lands the conversation
      has moved past the plans reply, so nothing replays twice.
    - The wall refused a blank-canvas request that is already a chat message
      (a website recording): run it now as an agent turn.
    - Only an upload was walled: start its analysis now instead of waiting
      for a first prompt.
    Always 200; ``replay`` is null with a ``reason`` when there is nothing to
    do. Plans cards are never shown from here.
    """
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        if _subscribe_gate_applies(cur, user_id):
            return jsonify({"replay": None, "reason": "subscription_required"})
        if _studio_ai_gate(cur, user_id):
            return jsonify({"replay": None, "reason": "mcp_only"})
        # The paid webhook (or another tab) already ran the held request:
        # say it is starting instead of asking for it again (ticket #11).
        running = _held_request.started(cur, p["chat_session_id"])
        if running:
            return jsonify({"replay": "started", **running})
        # Run it here the same way the webhook does (one exactly-once path,
        # also when an automatic message followed the wall); a wall this
        # does not cover (older than its window, a walled upload alone, a
        # held download) continues below as before.
        resumed = _held_request.resume(user_id, "studio", project_id)
        if resumed.get("resumed"):
            return jsonify({"replay": "started",
                            "job_id": resumed.get("job_id"),
                            "message_id": resumed.get("message_id"),
                            "origin": "studio",
                            "waiting_for_index":
                                resumed.get("reason") == "waiting_for_index"})
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (project_id,))
        cur.execute("""SELECT id, role, meta, created_at,
                              created_at > NOW() - make_interval(hours => %s)
                                  AS recent
                       FROM chat_messages
                       WHERE session_id = %s AND role IN ('user', 'assistant')
                       ORDER BY id DESC LIMIT 1""",
                    (REPLAY_BLOCKED_WINDOW_H, p["chat_session_id"]))
        last = cur.fetchone() or {}
        meta = last.get("meta") or {}
        blocked = meta.get("blocked_prompt") or {}
        pending = (last.get("role") == "assistant"
                   and meta.get("kind") == "subscription_plans"
                   and bool(last.get("recent"))
                   and not meta.get("replayed_at")
                   and (blocked.get("text") or blocked.get("message_id")
                        or blocked.get("export_version") is not None))
        if pending and blocked.get("export_version") is not None:
            # The wall stopped a download (free trial, D2): start it now.
            version = int(blocked["export_version"])
            out = _request_final(cur, user_id, project_id, version,
                                 reuse_existing=True)
            response, status = out if isinstance(out, tuple) else (out, 200)
            cur.execute("""UPDATE chat_messages
                           SET meta = COALESCE(meta, '{}'::jsonb) || %s
                           WHERE id = %s""",
                        (Json({"replayed_at":
                               datetime.now(timezone.utc).isoformat()}),
                         last["id"]))
            record_client_event(user_id, project_id, "blocked_prompt_replayed",
                                detail={"surface": "export",
                                        "version": version,
                                        "status": status}, origin="server")
            return jsonify({"replay": "export", "version": version,
                            "status": status,
                            **(response.get_json(silent=True) or {})})
        if pending and _held_request.assistant_took_over(
                cur, user_id, last.get("created_at"), meta):
            # An MCP-only plan's request went to the customer's own assistant
            # (held_request.for_assistant), which already started on it; the
            # Studio lane opened afterwards (D1: Studio in Plus switched on,
            # or the credit line back). Never run it a second time (D1V).
            return jsonify({"replay": None, "reason": "assistant_took_over"})
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND state IN ('queued','running') LIMIT 1""",
                    (project_id,))
        agent_live = bool(cur.fetchone())
        if pending and blocked.get("message_id") \
                and meta.get("surface") == "blank_canvas":
            held_card = _held_feature_card(cur, user_id,
                                           p["chat_session_id"], last["id"],
                                           blocked, "studio")
            if held_card:
                conn.commit()
                _feature_shown(user_id, project_id, held_card,
                               "replay_blocked")
                return jsonify({"replay": None, "reason": "feature_upgrade",
                                "upgrade": held_card})
            if agent_live:
                return jsonify({"replay": None, "reason": "busy"})
            if _running_jobs_count(cur, user_id) >= MAX_CONCURRENT_JOBS_PER_USER:
                return jsonify({"replay": None, "reason": "busy_capacity"})
            if not check_and_reserve(conn, user_id, min_credits=1.0):
                return jsonify({"replay": None, "reason": "insufficient_credits"})
            job_id = _enqueue(cur, project_id, user_id, "agent_turn",
                              {"message_id": int(blocked["message_id"]),
                               "replayed_blocked": True})
            cur.execute("""UPDATE chat_messages
                           SET meta = COALESCE(meta, '{}'::jsonb) || %s
                           WHERE id = %s""",
                        (Json({"replayed_at":
                               datetime.now(timezone.utc).isoformat(),
                               "replay_job_id": job_id}), last["id"]))
            conn.commit()
            record_client_event(user_id, project_id, "blocked_prompt_replayed",
                                detail={"surface": "blank_canvas",
                                        "job_id": job_id}, origin="server")
            return jsonify({"replay": "enqueued", "job_id": job_id,
                            "message_id": int(blocked["message_id"])})
        if pending and blocked.get("text"):
            record_client_event(user_id, project_id, "blocked_prompt_replayed",
                                detail={"surface": meta.get("surface") or "chat",
                                        "prompt_chars": len(blocked["text"])},
                                origin="server")
            return jsonify({
                "replay": "send", "text": blocked["text"], **_studio_playhead(blocked),
                "attachments": blocked.get("attachments") or [],
                "client_msg_id": f"replay-{last['id']}"})
        original = _active_original(cur, project_id)
        if _media_purged(original):
            # The upload was swept; there is nothing left to analyse.
            return jsonify({"replay": None, "reason": "media_purged"})
        if original and not _index_row(cur, original["sha256"]):
            cur.execute("""SELECT id FROM video_jobs
                           WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                             AND state IN ('queued','running') LIMIT 1""",
                        (project_id,))
            if cur.fetchone():
                return jsonify({"replay": None, "reason": "indexing"})
            if _running_jobs_count(cur, user_id) >= MAX_CONCURRENT_JOBS_PER_USER:
                return jsonify({"replay": None, "reason": "busy_capacity"})
            _admit_unlocked_upload(cur, user_id, project_id, original)
            job_id = _enqueue(cur, project_id, user_id, "index",
                              {"asset_id": original["id"],
                               "subscription_unlocked": True})
            return jsonify({"replay": "indexing", "job_id": job_id})
        return jsonify({"replay": None, "reason": "nothing_blocked"})


@video_bp.route("/projects/<int:project_id>/messages", methods=["POST"])
@token_required
def post_message(user_id, project_id, data=None):
    # ``data``: the server sending a request for the user through this same
    # path (send_as_user); a browser send reads the request body.
    data = data if data is not None else (request.get_json() or {})
    text = (data.get("text") or "").strip()
    # One-request harness override (internal accounts only, when the
    # harness_v2 switch allows it; video_services.harness_route decides).
    harness_request = _harness_route.requested_from(data)
    client_msg_id = (str(data.get("client_msg_id") or "")[:64]) or None
    defer_until_index = bool(data.get("defer_until_index"))
    # The EDL version the user was LOOKING AT when they typed (the studio
    # sends it only while stepped back in the edit history). Same contract as
    # the user-op route's base_version: a message sent from an older state
    # means "continue from HERE", and the turn must branch, not edit the
    # newest version behind the user's back.
    try:
        base_version = int(data.get("base_version"))
    except (TypeError, ValueError):
        base_version = None
    attachment_ids = data.get("attachments") or []
    if not isinstance(attachment_ids, list):
        attachment_ids = []
    attachment_ids = [int(a) for a in attachment_ids[:4]
                      if isinstance(a, (int, str)) and str(a).isdigit()]
    if not text:
        return jsonify({"error": "text required"}), 400
    if len(text) > 4000:
        return jsonify({"error": "Message too long (4000 chars max)"}), 400

    is_first_prompt = False
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        ai_gate = _studio_ai_gate(cur, user_id)
        if ai_gate:
            return ai_gate

        # Idempotency FIRST: a retransmit of a message we already accepted
        # returns the original row — before rate limits or the busy check,
        # so a duplicate POST can never 409 or double-enqueue.
        if client_msg_id:
            cur.execute("""SELECT id FROM chat_messages
                           WHERE session_id = %s AND role = 'user'
                             AND meta->>'client_msg_id' = %s""",
                        (p["chat_session_id"], client_msg_id))
            dup = cur.fetchone()
            if dup:
                return jsonify({"queued": True, "message_id": dup["id"],
                                "duplicate": True})

        # Rate limit: cap LLM spend per project.
        cur.execute("""SELECT COUNT(*) AS n FROM chat_messages
                       WHERE session_id = %s AND role = 'user'
                         AND created_at > NOW() - INTERVAL '1 hour'""",
                    (p["chat_session_id"],))
        if cur.fetchone()["n"] >= MESSAGES_PER_HOUR:
            return jsonify({"error": "Message limit reached for this hour. "
                                     "Try again a bit later."}), 429

        # SHORTS AND WEBSITE DEMOS come with Pro and Max (owner rule, 30 Oct
        # 2026; feature_gate.py). A typed request that plainly asks a trial
        # account's or a new Plus subscriber's Studio for podcast -> shorts
        # or a website recording is answered with the upgrade card before
        # any wall, model or job: nothing runs and nothing is charged. The
        # request and the card stay in the conversation.
        import feature_gate
        gated_feature = feature_gate.request_feature(text)
        gate_why = (_feature_gate_reason(cur, user_id)
                    if gated_feature else None)
        if gated_feature and gate_why:
            latest_gate = _latest_edl(cur, project_id)
            stamp = ({"edl_version": latest_gate["version"]}
                     if latest_gate else {})
            umeta = dict(stamp, feature_upgrade=gated_feature)
            if client_msg_id:
                umeta["client_msg_id"] = client_msg_id
            try:
                cur.execute("""INSERT INTO chat_messages (session_id, role,
                                                          content, meta)
                               VALUES (%s, 'user', %s, %s) RETURNING id""",
                            (p["chat_session_id"], text, Json(umeta)))
                gate_message_id = cur.fetchone()["id"]
            except psycopg2.errors.UniqueViolation:
                conn.rollback()
                cur = conn.cursor()
                cur.execute("""SELECT id FROM chat_messages
                               WHERE session_id = %s AND role = 'user'
                                 AND meta->>'client_msg_id' = %s""",
                            (p["chat_session_id"], client_msg_id))
                row = cur.fetchone()
                return jsonify({"queued": True, "duplicate": True,
                                "message_id": row["id"] if row else None})
            card = _feature_card(gated_feature, gate_why)
            card_id = _post_feature_card(cur, p["chat_session_id"], card,
                                         request_message_id=gate_message_id,
                                         **stamp)
            conn.commit()
            _feature_shown(user_id, project_id, card, "chat")
            return jsonify(_feature_upgrade_body(
                card, message_id=gate_message_id, card_message_id=card_id))

        # One editor at a time per project — EDL writes must not race. That
        # includes an outside model driving this project over MCP (round 49):
        # it holds the timeline for the length of one tool call, and the MCP
        # side refuses symmetrically while an agent turn is live.
        #
        # Round 100: a live AGENT turn no longer 409s. The serialization the
        # 409 protected moved into the worker's claim_job (one live agent job
        # per project, oldest first), so a message sent mid-turn is simply
        # ACCEPTED and stacked: if a turn is still queued, it is re-aimed at
        # this newest message (one turn answers the whole stack — the chat
        # history carries every message); if one is running, a follow-up turn
        # is enqueued and starts the moment the running one ends. The red
        # "still working on your previous request" banner — which locked a
        # real user out of chat for 14 minutes on Aug 8 while their queued
        # turn starved — is gone. MCP mutations now share that same queue.
        cur.execute("""SELECT id, type, state FROM video_jobs
                       WHERE project_id = %s
                         AND type IN ('agent_turn', 'mcp_tool')
                         AND state IN ('queued','running')
                       ORDER BY id DESC LIMIT 1""", (project_id,))
        busy = cur.fetchone()
        stack_on_job = (busy["id"] if busy
                        and busy["type"] == "agent_turn"
                        and busy["state"] == "queued"
                        else None)
        stacked = bool(busy)

        original = _active_original(cur, project_id)
        indexed = bool(original and _index_row(cur, original["sha256"]))

        # THE SUBSCRIBE GATE — empty projects keep the lightweight concierge;
        # the wall becomes authoritative once a main upload exists. No model
        # or executor work is started and the text is not a chat message (the
        # Studio returns it to the composer). It IS kept on the one agent
        # reply carrying the plans (meta.blocked_prompt), reused rather than
        # repeated while the conversation has not moved on, so that after
        # checkout /replay-blocked can send it in this same project.
        trial = None
        if original and _subscribe_gate_applies(cur, user_id):
            # Owner decision D2: on the account's free-trial project a
            # request runs on the trial budget (Claude lane) instead.
            trial = _trial_request(cur, user_id, project_id)
            if not trial.get("allowed"):
                record_client_event(user_id, project_id, "trial_gate_shown",
                                    detail={"message_chars": len(text),
                                            "prompt": text[:300],
                                            "subscribe_offer": True,
                                            "surface": "chat",
                                            "trial_reason": trial.get("reason")},
                                    origin="server")
                body = dict(_subscribe_offer_body())
                if trial.get("reason") == "trial_spent":
                    body["trial_spent"] = True
                body["subscription_message"] = _record_plans_message(
                    cur, p["chat_session_id"], "chat",
                    blocked_prompt=_blocked_prompt(text, attachment_ids,
                                                   client_msg_id, _studio_playhead(data)))
                return jsonify(body), 402
        trial_lane = bool(trial and trial.get("allowed"))

        # After the wall, never before it: the retention sweep removed this
        # project's upload (a never-paid account that later subscribed). No
        # turn, index or render can run on a file that is gone, so say so
        # now instead of failing a turn minutes later. The text goes back to
        # the composer, as for every other refusal here.
        purged = _media_purged(original)
        if purged:
            return jsonify({"error": purged["message"], "code": "media_purged",
                            "media_purged": purged}), 409

        # The account may have upgraded after uploading. No index job existed
        # while it was locked, so the first post-upgrade request becomes the
        # durable auto-resume prompt and starts analysis exactly once.
        relink = False
        if original and not indexed:
            cur.execute("""SELECT id FROM video_jobs
                           WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                             AND state IN ('queued','running')
                           ORDER BY id DESC LIMIT 1""", (project_id,))
            live_index = cur.fetchone()
            if not live_index:
                if (_running_jobs_count(cur, user_id)
                        >= MAX_CONCURRENT_JOBS_PER_USER):
                    return jsonify({
                        "error": "You have a few jobs still processing — "
                                 "I'll start this video as soon as one "
                                 "finishes.",
                        "code": "busy_capacity"}), 429
                relink = _relinks_failed_import(original, text)
                if not relink:
                    _enqueue(cur, project_id, user_id, "index",
                             {"asset_id": original["id"],
                              "subscription_unlocked": True})
            # A new link in place of one that never came in is imported below
            # as the first one was; anything else waits for this index.
            defer_until_index = not relink

        # The plan gate — round 50: "this account has spent its 50 free
        # credits and holds no plan". It hangs off `indexed` for the SAME
        # reason the credits gate below does: neither question applies until a
        # message would actually run an agent turn.
        #
        # It used to sit above all of this, unconditionally. So a brand-new
        # account that typed "hi" into an EMPTY project — no upload, nothing to
        # edit — got 402 plan_required, and the studio answered a greeting with
        # a paywall headed "I've watched it. Here's what I found." It had
        # watched nothing. The wall was real but it arrived before the product
        # had said a single word, which is precisely what round 49 set out to
        # stop doing.
        #
        # Pre-index chat is the concierge: cheap, rate-limited above, and never
        # charged. Let it answer. The gate closes the moment there is an index,
        # which is also the moment the card has something true to say.
        if indexed and not trial_lane and plan_gate.needs_plan(conn, user_id):
            return plan_gate.gate_response(jsonify)

        # Credits gate — same condition, different question: the plan gate
        # above answers for anyone with NO plan (their free 50 are spent), this
        # one answers for everybody else — a spent trial slice, or a subscriber
        # who has burned this cycle's pool.
        if indexed and not trial_lane and not check_and_reserve(
                conn, user_id, min_credits=1.0):
            info = get_balance(conn, user_id)
            spent = info.get("free_trial_exhausted")
            # FOUR walls now, four different true things to say. A refused card
            # is the newest and the most specific: this person tried to pay,
            # the payment did not go through, and neither "start a trial" nor
            # "you're out of credits" is a description of that. Telling them to
            # subscribe when they already have would be the same class of lie
            # the admin was telling about them.
            if info.get("payment_failed"):
                return jsonify({
                    "error": (f"{info.get('payment_failed_message')} "
                              "Your credits are on hold until it clears — "
                              "updating your card puts everything back."),
                    "payment_failed": True,
                    "plan": info.get("billing_plan") or info.get("plan"),
                    "code": "payment_failed"}), 402
            # A trialling user has already entered a card, so "start a trial"
            # is nonsense to them and "wait for your cycle" is worse — the rest
            # of their plan is released by CONVERTING, which is a thing they
            # can do right now.
            if info.get("trial_cap_reached"):
                return jsonify({
                    "error": ("That's the credits included with your free "
                              "trial. Your plan starts the moment you keep "
                              "it — no waiting, and the full monthly pool "
                              "unlocks straight away."),
                    "trial_cap_reached": True,
                    "plan": info.get("plan"),
                    "trial_credits": info.get("plan_limit"),
                    "code": "trial_cap_reached"}), 402
            return jsonify({
                "error": ("You're out of credits."
                          if spent else
                          "You're out of credits — they refresh on your "
                          "plan's cycle, or upgrade for a bigger monthly "
                          "pool."),
                "free_trial_exhausted": bool(spent),
                "code": "insufficient_credits"}), 402

        # Job-cap check BEFORE the insert: returning 429 after inserting the
        # message left it committed with no agent_turn ever enqueued — an
        # orphaned "unserved" message the user had to resend. Checked here so a
        # capacity 429 never persists the message; the client can auto-retry.
        if indexed and stack_on_job is None \
                and (_running_jobs_count(cur, user_id)
                     >= MAX_CONCURRENT_JOBS_PER_USER):
            return jsonify({
                "error": "You have a few edits still processing — I'll take "
                         "this one as soon as one finishes.",
                "code": "busy_capacity"}), 429

        # Attachments must be this project's chat-attachable assets.
        attachments_meta = []
        if attachment_ids:
            cur.execute("""SELECT id, kind, duration_s, meta FROM assets
                           WHERE project_id = %s AND id = ANY(%s)
                             AND kind IN ('music','image_ref',
                                          'video_clip')""",
                        (project_id, attachment_ids))
            by_id = {a["id"]: a for a in cur.fetchall()}
            attachments_meta = [
                {"id": aid, "kind": by_id[aid]["kind"],
                 "filename": (by_id[aid].get("meta") or {}).get("filename"),
                 "duration_s": by_id[aid]["duration_s"]}
                for aid in attachment_ids if aid in by_id]

        # Resolve which edit state this message is ABOUT, and whether the
        # turn must branch to it first. Every message is stamped with that
        # version (meta.edl_version) so the studio can roll the chat back in
        # step with the version stepper — the stamp is the state the user was
        # looking at, which is base_version while stepped back and the newest
        # version otherwise.
        latest_row = _latest_edl(cur, project_id) if indexed else None
        branch_base = None
        stepped_back = False
        # ROUND 71b: the stamp is the version the TURN STARTS FROM — never
        # base_version. The studio cuts the rolled-back chat at the first
        # user message stamped at-or-after the viewed state, so a message
        # stamped with the OLD version it was typed against outlived its own
        # rollback: the user stepped back onto the branched copy (a NEWER
        # number showing the OLDER picture) and their request stayed in the
        # chat over the picture from before it. Stamp = the head now, or the
        # branched copy re-stamped after _branch_edl below; branch_base
        # records where the user stepped back to, which is what prunes the
        # abandoned exchanges.
        msg_version = latest_row["version"] if latest_row else None
        if latest_row and base_version is not None \
                and base_version != latest_row["version"]:
            picked = _edl_at(cur, project_id, base_version)
            if picked:
                stepped_back = True
                try:
                    differs = (wschemas.edl_signature(picked["json"])
                               != wschemas.edl_signature(latest_row["json"]))
                except Exception:
                    differs = True
                if differs:
                    branch_base = picked

        meta = _studio_playhead(data)
        if msg_version is not None:
            meta["edl_version"] = msg_version
        if stepped_back:
            # This message CONTINUES from an older state — everything the
            # chat said after that state now belongs to an abandoned branch.
            # The studio prunes those rows on this marker (round 71); nothing
            # server-side is deleted, and no banner/divider is ever written.
            meta["branch_base"] = base_version
        if client_msg_id:
            meta["client_msg_id"] = client_msg_id
        if attachments_meta:
            meta["attachments"] = [a["id"] for a in attachments_meta]
            meta["attachments_info"] = attachments_meta
        try:
            cur.execute("""INSERT INTO chat_messages (session_id, role,
                                                      content, meta)
                           VALUES (%s, 'user', %s, %s) RETURNING id""",
                        (p["chat_session_id"], text,
                         Json(meta) if meta else None))
            message_id = cur.fetchone()["id"]
            cur.execute("""SELECT COUNT(*) AS n FROM chat_messages
                           WHERE session_id = %s AND role = 'user'""",
                        (p["chat_session_id"],))
            is_first_prompt = (cur.fetchone() or {}).get("n", 0) == 1
        except psycopg2.errors.UniqueViolation:
            # Raced with an identical retransmit — the unique index on
            # (session_id, client_msg_id) makes exactly one insert win.
            conn.rollback()
            cur = conn.cursor()
            cur.execute("""SELECT id FROM chat_messages
                           WHERE session_id = %s AND role = 'user'
                             AND meta->>'client_msg_id' = %s""",
                        (p["chat_session_id"], client_msg_id))
            row = cur.fetchone()
            return jsonify({"queued": True, "duplicate": True,
                            "message_id": row["id"] if row else None})

        concierge = None
        trial_url_job = None
        feature_card = None
        if not indexed and not defer_until_index:
            # Gather context inside the transaction, but make the LLM call
            # AFTER it commits — a model call must never hold a DB
            # transaction (and the user's message must survive regardless).
            cur.execute("""SELECT state, error FROM video_jobs
                           WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                           ORDER BY id DESC LIMIT 1""", (project_id,))
            idx_job = cur.fetchone()
            cur.execute("""SELECT role, content FROM chat_messages
                           WHERE session_id = %s
                             AND role IN ('user', 'assistant')
                           ORDER BY id DESC LIMIT 12""",
                        (p["chat_session_id"],))
            _stage = _concierge_stage(idx_job["state"] if idx_job else None)
            _history = list(reversed(cur.fetchall()))
            _link, _link_why = (_pasted_video_link(text)
                                if (_stage == "no_video" or relink)
                                and _url_fetch_enabled()
                                else (None, None))
            _imported = None
            if _link:
                _imported = _register_link_original(cur, p, project_id,
                                                    user_id, _link, text)
            if _imported is not None:
                if _link_only(text, _link):
                    # Nothing to run once the video is in: the analysis
                    # greeting answers it (pending_user_message skips it).
                    meta["link_only"] = True
                    cur.execute("UPDATE chat_messages SET meta = %s "
                                "WHERE id = %s", (Json(meta), message_id))
                record_client_event(user_id, project_id, "upload_started",
                                    detail={"kind": "original",
                                            "source": "link",
                                            "host": _link.split("/")[2][:80]},
                                    origin="server")
                # Kept off the response: the reason is for the ops loop.
                _refused = _imported.pop("trial_refusal", None)
                if _imported.get("subscribe_gated"):
                    record_client_event(
                        user_id, project_id, "subscription_upload_locked",
                        detail={"asset_id": _imported["asset_id"],
                                "surface": "link",
                                **({"trial_refusal": _refused}
                                   if _refused else {})},
                        origin="server")
                return jsonify({"queued": bool(_imported.get("index_job_id")),
                                "message_id": message_id,
                                "link_import": _imported})
            # Round 84: uploads sitting unsubmitted in the tray are the one
            # thing the stage machine can't see — the honest reply to "edit
            # my clips" is "press Submit on the tray", not "upload a video".
            cur.execute("""SELECT COUNT(*) AS n FROM assets
                           WHERE project_id = %s
                             AND COALESCE(meta->>'staged', '') = 'true'""",
                        (project_id,))
            _tray_n = (cur.fetchone() or {}).get("n") or 0
            concierge = {
                "stage": _stage,
                "index_error": idx_job["error"] if idx_job else None,
                "history": _history,
                "session_id": p["chat_session_id"],
                # A canvas agent turn (no main video) can run only in the
                # 'no_video' blank-canvas stage; while a video indexes or after
                # a failed index, the pending/failed video is the program.
                "can_act": _stage == "no_video" and not _tray_n,
                "tray_count": _tray_n,
                "user_id": user_id,
                "message_id": message_id,
            }
            # A website URL pasted by a trial account is a website recording
            # (the trial's URL First cut): Website demos come with Pro and
            # Max (feature_gate.py), so it gets the upgrade card instead.
            if (concierge["can_act"]
                    and feature_gate.website_link(text)
                    and _subscribe_gate_applies(cur, user_id)
                    and _feature_gate_reason(cur, user_id) == "trial"):
                feature_card = _feature_card("website_demo", "trial")
                _post_feature_card(cur, p["chat_session_id"], feature_card,
                                   request_message_id=message_id)
                concierge = None
            else:
                # Inside the transaction (the cursor closes with it): a
                # walled account's website request starts the trial's URL
                # First cut now.
                trial_url_job = _trial_url_direct(cur, user_id, project_id,
                                                  message_id, text, concierge)
                if trial_url_job:
                    concierge = None

        elif indexed:
            # A free-trial turn runs on the Claude lane in the executors and
            # needs no OpenAI key here; without the Claude lane the worker
            # answers it with the plan cards itself.
            if not provider_creds.key("OPENAI_API_KEY") and not trial_lane:
                cur.execute("""INSERT INTO chat_messages (session_id, role,
                                                          content)
                               VALUES (%s, 'assistant',
                                       'The editing agent is not configured yet — hang tight.')""",
                            (p["chat_session_id"],))
                return jsonify({"queued": False, "message_id": message_id})

            if branch_base is not None and not stacked:
                # Branch BEFORE the turn is queued, in the same transaction
                # as the message: the worker's latest_edl() then already IS
                # the state the user was looking at, and the studio's poll
                # sees the branch (with its adopted preview) immediately.
                # (Never while a turn is live — branching under an editor
                # mid-write would fork the state it is writing to; a stacked
                # message continues from wherever that turn lands instead.)
                new_v = _branch_edl(cur, p["chat_session_id"], project_id,
                                    branch_base)
                # Re-stamp with the branched copy — the state this turn
                # actually starts from (see the round-71b note above). Same
                # transaction as the insert, so no poll ever sees the old
                # stamp.
                meta["edl_version"] = new_v
                cur.execute("UPDATE chat_messages SET meta = %s WHERE id = %s",
                            (Json(meta), message_id))
            job_id = None
            if stack_on_job is not None:
                # Re-aim the still-queued turn at the newest message. Guarded
                # on state='queued' so a worker claiming it mid-request makes
                # this a no-op — RETURNING tells us, and we fall through to a
                # fresh enqueue instead (claim-side serialization runs it
                # after the claimed one finishes).
                cur.execute("""UPDATE video_jobs
                               SET payload = payload
                                   || jsonb_build_object('message_id', %s)
                               WHERE id = %s AND state = 'queued'
                                 AND NOT (payload ? 'steered_into')
                               RETURNING id""",
                            (message_id, stack_on_job))
                row = cur.fetchone()
                if row:
                    job_id = row["id"]
            if job_id is None:
                job_id = _enqueue(cur, project_id, user_id, "agent_turn",
                                  {"message_id": message_id,
                                   **({"trial_lane": True}
                                      if trial_lane else {}),
                                   **({"harness_request": harness_request}
                                      if harness_request else {})})
                _queue_depth_notice(cur, p["chat_session_id"], user_id,
                                    job_id)

    if is_first_prompt:
        record_client_event(
            user_id, project_id, "first_prompt_sent",
            detail={"message_id": message_id, "indexed": indexed,
                    "stacked": stacked, "message_chars": len(text)},
            origin="server")

    if trial_url_job:
        return jsonify({"queued": True, "job_id": trial_url_job,
                        "message_id": message_id, "first_cut": True})

    if feature_card:
        _feature_shown(user_id, project_id, feature_card, "website_link")
        return jsonify(_feature_upgrade_body(feature_card,
                                             message_id=message_id))

    if concierge is not None:
        # The model call runs in a thread with its own DB connection — the
        # backend has only 3 sync gunicorn workers serving everything, so a
        # 14s completion must never occupy one. The studio's 2s poll picks
        # the reply up; "concierge": true lets it show a typing indicator.
        threading.Thread(
            target=_concierge_respond,
            args=(current_app.config["DATABASE_URL"], project_id,
                  concierge, attachments_meta),
            daemon=True).start()
        return jsonify({"queued": False, "concierge": True,
                        "message_id": message_id})

    if not indexed and defer_until_index:
        # Combined upload+prompt: persist the actual request now so the index
        # completion can launch it directly. Do not spend a concierge call or
        # tell the user to wait and resend; _finish_setup owns the durable
        # auto-resume and can also skip the throwaway append-all preview.
        return jsonify({"queued": True, "waiting_for_index": True,
                        "message_id": message_id})

    return jsonify({"queued": True, "message_id": message_id,
                    "job_id": job_id, "stacked": stacked})


def send_as_user(user_id, project_id, data):
    """Send a request for the user through the ordinary send path.

    For a request the subscribe wall held and a confirmed payment released
    (video_services.held_request): every gate, the index resume, stacking
    and the client_msg_id dedupe apply exactly as for a typed message. Needs
    an app context, not a request one. Returns the view's return value."""
    return post_message.__wrapped__(user_id=user_id, project_id=project_id,
                                    data=dict(data or {}))


# Total capacity across every request-based agent instance. Historically this
# was the per-process WORKER_AGENT_SLOTS value because there was only one
# worker. Keeping it separate lets Cloud Run expose five isolated turns without
# lying to the Render process about its memory-safe local rollback concurrency.
_AGENT_CAPACITY = max(1, int(os.getenv("WORKER_AGENT_CAPACITY", "5")))


def _queue_depth_notice(cur, session_id, user_id, job_id):
    """When a fresh turn lands behind a saturated agent pool, say so in chat.

    Aug 10: a paying user's first reply took 24 minutes — 23 of them queue
    wait — and the silence made them re-send the same brief, which only
    added a second turn's cost and contradicting stacked instructions.
    Nothing here may ever fail the message post: best-effort, swallowed —
    and under a SAVEPOINT, because a bare SQL error would otherwise poison
    the enclosing transaction and take the message insert down with it.
    """
    try:
        cur.execute("SAVEPOINT queue_notice")
        cur.execute("SELECT COALESCE(is_subscribed, 0) AS sub FROM users "
                    "WHERE id = %s", (user_id,))
        my_sub = int((cur.fetchone() or {}).get("sub") or 0)
        # Subscribers claim before free users (worker claim order), so their
        # 'ahead' only counts other subscribers' queued turns.
        cur.execute("""
            SELECT COUNT(*) FILTER (WHERE j.state = 'running'
                       AND j.heartbeat_at >= NOW() - INTERVAL '120 seconds')
                       AS running,
                   COUNT(*) FILTER (WHERE j.state = 'queued' AND j.id < %s
                       AND (%s = 0 OR COALESCE(u.is_subscribed, 0) = 1))
                       AS queued_ahead
            FROM video_jobs j LEFT JOIN users u ON u.id = j.user_id
            WHERE j.type IN ('agent_turn', 'shorts_plan', 'mcp_tool')
              AND j.state IN ('running', 'queued')""",
                    (job_id, my_sub))
        row = cur.fetchone() or {}
        ahead = int(row.get("running") or 0) + int(row.get("queued_ahead") or 0)
        if ahead < _AGENT_CAPACITY:
            return
        # One notice per wave: skip if this chat already got one recently.
        cur.execute("""SELECT 1 FROM chat_messages
                       WHERE session_id = %s AND role = 'activity'
                         AND meta->>'queue_notice' = 'true'
                         AND created_at > NOW() - INTERVAL '3 minutes'
                       LIMIT 1""", (session_id,))
        if cur.fetchone():
            return
        cur.execute("""INSERT INTO chat_messages (session_id, role, content,
                                                  meta)
                       VALUES (%s, 'activity', %s, %s)""",
                    (session_id,
                     f"Busy moment — about {ahead} edits are running or "
                     "queued ahead of yours. Your request is saved and "
                     "starts automatically; no need to re-send it.",
                     Json({"queue_notice": True, "ahead": ahead})))
        cur.execute("RELEASE SAVEPOINT queue_notice")
    except Exception as e:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT queue_notice")
        except Exception:
            pass
        print(f"[queue-notice] skipped: {e}", flush=True)


def _concierge_respond(db_url, project_id, ctx, attachments):
    """Thread body: LLM call, then reply + llm_calls insert on a fresh
    connection. _concierge_reply already degrades to the template on any
    model failure, so only a DB failure can swallow the reply (logged)."""
    try:
        import openai_budget, spend_ledger
        with openai_budget.scope(spend_ledger.lane_of(ctx.get("user_id")), "concierge:" + str(project_id)):
            reply, reply_meta, llm_rec, act = _concierge_reply(
                ctx["stage"], ctx["history"], attachments,
                index_error=ctx.get("index_error"), can_act=ctx.get("can_act"),
                tray_count=ctx.get("tray_count") or 0)
        conn = psycopg2.connect(db_url, cursor_factory=RealDictCursor)
        try:
            cur = conn.cursor()
            subscription_blocked = False
            feature_blocked = None

            def _say(content, meta):
                cur.execute("""INSERT INTO chat_messages (session_id, role,
                                                          content, meta)
                               VALUES (%s, 'assistant', %s, %s)""",
                            (ctx["session_id"], content, Json(meta)))

            # The model call took up to ~14s. If the index state moved in
            # that window (analysis finished, failed, or a video arrived),
            # the drafted reply describes a world that no longer exists —
            # drop it instead of inserting "I'm still analyzing" under the
            # ready notice (the auto-resumed agent turn answers instead).
            cur.execute("""SELECT state FROM video_jobs
                           WHERE project_id = %s AND type = 'index'
                     AND COALESCE(payload->>'proxy_only', '') <> 'true'
                           ORDER BY id DESC LIMIT 1""", (project_id,))
            row = cur.fetchone()
            stage_now = _concierge_stage(row["state"] if row else None)
            fresh = stage_now == ctx["stage"]

            if fresh and act:
                # The user asked to CREATE / BUILD something on the blank
                # canvas — run a real agent turn (no main video required). It
                # charges credits per turn exactly like any edit, so reserve
                # first and fail honestly if they're tapped out or already busy.
                info = get_balance(conn, ctx["user_id"])
                trial_url_job = None
                # A blank-canvas build from a website link (or a plain
                # shorts / website-recording ask) of a trial account or a new
                # Plus subscriber: the upgrade card (feature_gate.py).
                import feature_gate
                act_text = _message_text(cur, ctx["message_id"]) or ""
                act_feature = (feature_gate.request_feature(act_text)
                               or ("website_demo"
                                   if feature_gate.website_link(act_text)
                                   else None))
                act_why = (_feature_gate_reason(cur, ctx["user_id"])
                           if act_feature else None)
                if act_why:
                    feature_blocked = _feature_card(act_feature, act_why,
                                                    conn)
                    _post_feature_card(cur, ctx["session_id"], feature_blocked,
                                       request_message_id=ctx["message_id"])
                elif info.get("subscribe_gated") and not info.get("payment_failed"):
                    trial_url_job = _trial_url_first_cut(
                        cur, ctx["user_id"], project_id, ctx["message_id"])
                if act_why:
                    pass
                elif trial_url_job:
                    _say(TRIAL_URL_FIRST_CUT_REPLY,
                         {"kind": "concierge", "act": True,
                          "first_cut_job_id": trial_url_job})
                elif info.get("subscribe_gated") and not info.get("payment_failed"):
                    # A website recording or blank-canvas build is an edit
                    # attempt too. New accounts have no free grant to exhaust;
                    # send the same offer as the uploaded-video path.
                    _record_plans_message(
                        cur, ctx["session_id"], "blank_canvas",
                        request_message_id=ctx["message_id"],
                        blocked_prompt={"message_id": ctx["message_id"],
                                        "text": _message_text(
                                            cur, ctx["message_id"])})
                    subscription_blocked = True
                elif float(info.get("balance") or 0) < 1.0:
                    spent = info.get("free_trial_exhausted")
                    # A trialling account reaches here too, and neither of the
                    # other two sentences is addressed to it: they have already
                    # entered a card, and the rest of their pool is released by
                    # KEEPING the plan, not by waiting for a cycle. The studio
                    # picks the card variant off exactly these three flags.
                    trial = info.get("trial_cap_reached")
                    declined = info.get("payment_failed")
                    _say((f"{info.get('payment_failed_message')} Your credits "
                          "are on hold until it clears — updating your card "
                          "puts everything back."
                          if declined else
                          "That's the credits included with your free trial."
                          if trial else
                          "You're out of credits."
                          if spent else
                          "You're out of credits — they refresh on your "
                          "plan's cycle, or upgrade for a bigger monthly pool "
                          "to keep creating."),
                         {"kind": "concierge", "credits_exhausted": True,
                          "free_trial_exhausted": bool(spent),
                          "payment_failed": bool(declined),
                          "trial_cap_reached": bool(trial)})
                elif (_running_jobs_count(cur, ctx["user_id"])
                      >= MAX_CONCURRENT_JOBS_PER_USER):
                    _say("I've got a couple of things still processing — I'll "
                         "start this the moment one finishes.",
                         {"kind": "concierge"})
                else:
                    # The per-project "one agent turn at a time" 409 guard in
                    # post_message can't see a turn THIS thread hasn't enqueued
                    # yet, so two blank-canvas requests ~1s apart could both
                    # reach here and enqueue two turns that race EDL writes.
                    # Serialize on the project with an advisory xact lock (held
                    # to commit) + a re-check, so the second thread waits, sees
                    # the first's turn, and stands down.
                    cur.execute("SELECT pg_advisory_xact_lock(%s)",
                                (project_id,))
                    cur.execute("""SELECT 1 FROM video_jobs
                                   WHERE project_id = %s AND type = 'agent_turn'
                                     AND state IN ('queued','running')
                                   LIMIT 1""", (project_id,))
                    if cur.fetchone():
                        _say("I'm still working on your previous request — I'll "
                             "get to this one next.", {"kind": "concierge"})
                    else:
                        if reply:
                            _say(reply, {"kind": "concierge", "act": True})
                        _enqueue(cur, project_id, ctx["user_id"], "agent_turn",
                                 {"message_id": ctx["message_id"]})
            elif fresh:
                _say(reply, reply_meta)
            elif llm_rec:
                llm_rec["response"] = dict(llm_rec.get("response") or {},
                                           stale=f"index moved to "
                                                 f"{stage_now} during "
                                                 f"reply; not shown")
            if llm_rec:
                cur.execute("""INSERT INTO llm_calls (project_id, job_id,
                                   purpose, model, request, response,
                                   prompt_tokens, completion_tokens)
                               VALUES (%s, NULL, 'concierge', %s, %s, %s,
                                       %s, %s)""",
                            (project_id, llm_rec["model"],
                             Json(llm_rec["request"]),
                             Json(llm_rec["response"]),
                             llm_rec["prompt_tokens"],
                             llm_rec["completion_tokens"]))
                _meter_concierge(conn, llm_rec, ctx["user_id"])
            conn.commit()
            if feature_blocked:
                record_client_event(ctx["user_id"], project_id,
                                    "feature_upgrade_shown",
                                    detail={"feature":
                                                feature_blocked.get("feature"),
                                            "reason":
                                                feature_blocked.get("reason"),
                                            "surface": "blank_canvas"},
                                    origin="server", db_url=db_url)
            if subscription_blocked:
                record_client_event(ctx["user_id"], project_id, "trial_gate_shown",
                                    detail={"subscribe_offer": True,
                                            "surface": "blank_canvas"},
                                    origin="server", db_url=db_url)
        finally:
            conn.close()
    except Exception as e:
        print(f"[concierge] respond thread failed: {e}", flush=True)


# ------------------------------------------------------------------ #
#  User-authored EDL writes (frame selector, timeline inserts, voiceover)
# ------------------------------------------------------------------ #

# Longest an inserted clip may be. One number, shared by the drop
# (insert_media) and the resize handle (set_insert_duration), so a clip cannot
# arrive at a length the chip then refuses to restore.
_INSERT_MAX_S = 600.0


def _pick_audio_error(asset, what):
    """Why an asset can't be used as sound HERE, and where it can be.

    A video's soundtrack IS usable — the agent lifts it out (worker
    _audio_from_clip). This service has no ffmpeg, so the timeline route says
    where the capability lives instead of "pick an audio file", which reads as
    "your file is no good" and sends the user off to convert it by hand."""
    if asset and asset["kind"] == "video_clip":
        return ("That's a video. Ask in chat to use its sound (\"use the song "
                "from this clip\") and the editor will take the audio out of "
                "it for you — its picture stays out of the edit.")
    return f"Pick an uploaded audio file for {what}."


def _split_insert(edl, tl, at):
    """Split the inserted clip under program time `at` into two inserts.

    Returns (new_edl, desc) or raises ValueError with a user-facing reason —
    the same contract as every branch of _apply_edl_op.

    An IMAGE cannot be split in any meaningful sense: both halves would be the
    same still, and "the second half of a photograph" is not a thing a user
    means. It is refused in those words rather than silently producing two
    identical blocks.
    """
    inserts = [dict(i) for i in (edl.get("inserts") or [])]
    if not inserts:
        raise ValueError("Move the playhead onto the footage to split.")
    wins = wtimeline.insert_windows(inserts, tl)
    # By POSITION, not by value: two b-roll blocks of the same clip and length
    # are equal dicts, and list.index() would then hand back the first one.
    at_i = next((k for k, i in enumerate(inserts)
                 if i.get("id") in wins
                 and wins[i["id"]][0] - 1e-6 <= at <= wins[i["id"]][1] + 1e-6),
                None)
    if at_i is None:
        raise ValueError("Move the playhead onto the footage to split.")
    hit = inserts[at_i]
    start, end = wins[hit["id"]]
    if hit.get("kind") == "image":
        raise ValueError("That block is a still image — splitting it would "
                         "just give you the same picture twice. Drag its edge "
                         "to change how long it shows instead.")
    # Same guard the footage branch uses: a cut 0.05s from an edge is not a
    # cut, it is a second block nobody can see or grab.
    # Persisted durations use centiseconds. Derive the tail's source clock
    # from that same head length, especially at non-integer playback rates.
    head = round(at - start, 2)
    tail = round(float(hit["duration_s"]) - head, 2)
    if head < 0.05 or tail < 0.05:
        raise ValueError("That point is already a clip edge — nothing to "
                         "split.")
    src0 = round(max(0.0, float(hit.get("source_start_s") or 0.0)), 3)
    taken = {i.get("id") for i in inserts}
    n = 1
    while f"ins{n}" in taken:
        n += 1
    hit["split_parent"] = hit.get("split_parent") or hit["id"]
    second = dict(hit)
    second["id"] = f"ins{n}"
    second["duration_s"] = tail
    # Where the tail starts IN THE CLIP — the head's own offset plus the head's
    # length. Without this the second half replays the beginning of the clip,
    # which is the bug that makes "split" look like "duplicate".
    second["source_start_s"] = round(src0 + head * (hit.get("rate") or 1), 2)
    hit["duration_s"] = head
    # Directly AFTER its own head in the list: list order is what decides
    # program order at a shared boundary, so appending it would play the tail
    # before the head whenever another insert sits at the same cut.
    inserts.insert(at_i + 1, second)
    edl["inserts"] = inserts
    return edl, (f"split the inserted clip at {round(at, 2)}s "
                 f"({head}s + {tail}s)")


def _text_group(text_id):
    """The engine group a film-engine text belongs to: tx.b05.chip.t ->
    b05.chip, tx.b04.big.0 -> b04.big. None for any other text."""
    tid = str(text_id or "")
    if not tid.startswith("tx.") or tid.startswith("tx.cap."):
        return None
    rest = tid[3:]
    return rest.rsplit(".", 1)[0] if "." in rest else None


def _text_backing_ids(edl, removed_id):
    """Ids of the overlays that exist only to back the words of the group
    `removed_id` belonged to (the chip's plate card, its pieces across cuts,
    the title's pool), when no words of that group are left in `edl`."""
    group = _text_group(removed_id)
    if not group:
        return set()
    if any(_text_group(t.get("id")) == group for t in (edl.get("texts") or [])):
        return set()
    card = f"cd.{group}"
    out = set()
    for o in edl.get("overlays") or []:
        oid = str(o.get("id") or "")
        if oid == card or oid.startswith(card + ".j") or oid == f"pl.{group}.pool":
            out.add(oid)
    return out


def _apply_edl_op(edl, op, args, assets_by_id, src_dur=None,
                  speech_spans=None, src_wh=None):
    """Apply one UI operation to an EDL dict. Returns (new_edl, desc) or
    raises ValueError with a user-facing message. Mirrors the agent tools'
    snapping semantics (worker/agent_tools.py).

    src_dur: the original's duration (needed by the keep-editing ops).
    speech_spans: [(t0, t1)] source-time sentence spans, or None when the
    index isn't loaded — used only by add_music's context-aware defaults."""
    edl = json.loads(json.dumps(edl))   # deep copy
    if op == "set_frame":
        ratio = str(args.get("ratio") or "source")
        mode = str(args.get("mode") or "crop")
        old_frame = edl.get("frame")
        # p6728 (#2886): zooms made for the old frame's aspect follow it, so
        # a wider frame never crops the heads the old frame showed
        refit = (wschemas.reframe_zooms(edl, old_frame,
                                        {"ratio": ratio, "mode": mode},
                                        *src_wh) if src_wh else 0)
        refit_note = (f"; {refit} zoom(s) refitted to the new frame"
                      if refit else "")
        if ratio == "source":
            edl["frame"] = None
            return edl, "output frame back to source" + refit_note
        frame = {"ratio": ratio, "mode": mode}
        # Subject-aware crop focus (round 36) — same field the agent's
        # auto_reframe writes. Round 54 gave the STUDIO a way to send one too:
        # the reframe panel's crop box is this pair, so a user can aim the
        # crop at their subject instead of accepting the dead-centre window
        # that made every reframe look like a zoom into the middle.
        for k in ("focus_x", "focus_y"):
            if args.get(k) is not None:
                frame[k] = float(args[k])
        edl["frame"] = frame
        aim = ""
        if mode == "crop" and ("focus_x" in frame or "focus_y" in frame):
            aim = (f", aimed at {round(frame.get('focus_x', 0.5) * 100)}%"
                   f"/{round(frame.get('focus_y', 0.5) * 100)}%")
        return edl, f"output frame {ratio} ({mode}{aim}){refit_note}"

    if op == "split_keep":
        # Split the take under the playhead into two clips — the CapCut
        # scissors. Purely a keep-list rewrite: the program's picture and
        # timing are unchanged until the user deletes/trims a side (round-35
        # span_to_out handles the resulting contiguous boundary exactly).
        at = float(args.get("at_program_s") or 0.0)
        tl = wtimeline.Timeline(edl["keep"], edl.get("inserts") or [],
                                edl.get("speed") or [])
        src = tl.out_to_src(at)
        if src is None:
            # THE SCISSORS WORK ON AN INSERTED CLIP TOO (round 61).
            #
            # out_to_src maps a program time inside a splice to None, and the
            # answer used to be "move the playhead onto the footage" — which is
            # a refusal to cut a block that is sitting right there on the
            # timeline looking exactly like every other block. A spliced clip is
            # a clip; the reason the tool could not touch one was a
            # representation gap, not an editorial rule.
            #
            # Both halves stay at the SAME keep boundary (there is no other
            # legal position for an insert) and source_start_s says which half
            # each one is. That only reads back in the right order because
            # timeline._ins_sort_key breaks a shared boundary by LIST order:
            # sorting by duration, as it used to, played the tail first.
            return _split_insert(edl, tl, at)
        keep = [list(x) for x in edl["keep"]]
        for i, (s, e) in enumerate(keep):
            if s + 0.05 < src < e - 0.05:
                cut = round(float(src), 3)
                keep[i:i + 1] = [[s, cut], [cut, e]]
                edl["keep"] = keep
                edl["split_keep_boundaries"] = sorted(set(
                    (edl.get("split_keep_boundaries") or []) + [cut]))
                return edl, f"split the clip at {round(at, 2)}s"
        raise ValueError("That point is already a clip edge — nothing to "
                         "split.")

    if op == "remove_keep_segment":
        idx = int(args.get("index", -1))
        keep = [list(x) for x in edl.get("keep") or []]
        if not (0 <= idx < len(keep)):
            return edl, "clip already gone"
        if len(keep) == 1:
            # Also refused when there ARE inserts. Popping the last keep
            # segment leaves keep empty with no canvas, which validate_edl
            # rejects in language about canvas programs that means nothing to
            # someone who just pressed delete — and the honest answer is the
            # same either way: something has to be left to cut.
            if edl.get("inserts"):
                raise ValueError(
                    "Can't delete the last piece of your own footage — the "
                    "spliced-in clips would be all that's left. Delete those "
                    "clips first, or trim this one instead.")
            raise ValueError("Can't delete the only clip — the video would "
                             "be empty. Trim it instead.")
        s, e = keep.pop(idx)
        edl["keep"] = keep
        return edl, (f"deleted the clip covering {round(s, 2)}-"
                     f"{round(e, 2)}s of the source")

    if op == "trim_keep_segment":
        # Drag a clip edge by delta_s PROGRAM seconds (negative = leftward).
        # Applied in SOURCE time via the local speed factor, clamped to the
        # neighbours — dragging outward restores cut footage, inward cuts
        # more, exactly like a clip trim in any NLE.
        idx = int(args.get("index", -1))
        edge = str(args.get("edge") or "")
        try:
            delta = float(args.get("delta_s"))
        except (TypeError, ValueError):
            raise ValueError("Bad trim delta.")
        keep = [list(x) for x in edl.get("keep") or []]
        if not (0 <= idx < len(keep)) or edge not in ("start", "end"):
            raise ValueError("Bad trim target.")
        s, e = keep[idx]
        pieces = wschemas.speed_pieces(s, e, edl.get("speed") or [])
        if edge == "start":
            factor = pieces[0][2] if pieces else 1.0
            lo = keep[idx - 1][1] if idx > 0 else 0.0
            new_s = round(min(max(s + delta * factor, lo), e - 0.1), 3)
            if abs(new_s - s) < 0.01:
                return edl, "no trim"
            keep[idx][0] = new_s
        else:
            factor = pieces[-1][2] if pieces else 1.0
            hi = (keep[idx + 1][0] if idx < len(keep) - 1
                  else float(src_dur or e + abs(delta) + 1.0))
            new_e = round(max(min(e + delta * factor, hi), s + 0.1), 3)
            if abs(new_e - e) < 0.01:
                return edl, "no trim"
            keep[idx][1] = new_e
        edl["keep"] = keep
        return edl, (f"trimmed the clip to {keep[idx][0]}-{keep[idx][1]}s "
                     "(source)")

    if op == "trim_music":
        prog = wschemas.program_duration(edl)
        for m in (edl.get("music") or []):
            if m.get("id") == args.get("id"):
                old_start = float(m["start"])
                off = max(0.0, float(m.get("offset_s") or 0.0))
                track = next((a for a in assets_by_id.values()
                              if a.get("storage_key") == m.get("storage_key")),
                             None)
                track_dur = float((track or {}).get("duration_s") or 0.0)
                start = round(min(max(float(args.get("start",
                                                     m["start"]) or 0.0),
                                      0.0), max(0.0, prog - 0.5)), 2)
                # Round 79f — the LEFT edge edits the TRACK, not the
                # schedule: trimming the head consumes track head
                # (offset_s advances) and pulling it back out restores it,
                # so the song stays anchored in time like in any editor.
                # Extending is bounded by the head the track actually has.
                d = start - old_start
                if d < 0:
                    d = max(d, -off)
                    start = round(old_start + d, 2)
                if abs(d) > 1e-9:
                    m["offset_s"] = round(off + d, 3)
                    off = m["offset_s"]
                # Round 79f — the window may extend PAST the program: the
                # timeline is a workbench and the song's tail is material.
                # The renderer never mixes past the video, so the only real
                # bound is the track itself (plus schema sanity).
                end = round(min(max(float(args.get("end", m["end"])
                                          or prog), start + 0.5),
                                prog + 3600), 2)
                if track_dur > 0.05 and not m.get("loop"):
                    end = min(end, round(start + max(0.5, track_dur - off), 2))
                m["start"], m["end"] = start, end
                return edl, f"music {m['id']} now plays {start}-{end}s"
        return edl, "music already gone"

    if op == "slip_music":
        # Round 79f — SLIP: slide the song under a fixed window. The block
        # stays where it is on the timeline; offset_s picks which part of
        # the track fills it. This is the missing verb that made everything
        # past the first 28s of a 66s track unreachable from the UI.
        for m in (edl.get("music") or []):
            if m.get("id") == args.get("id"):
                length = float(m["end"]) - float(m["start"])
                off = max(0.0, float(args.get("offset_s") or 0.0))
                track = next((a for a in assets_by_id.values()
                              if a.get("storage_key") == m.get("storage_key")),
                             None)
                track_dur = float((track or {}).get("duration_s") or 0.0)
                if track_dur > 0.05 and not m.get("loop"):
                    off = min(off, max(0.0, track_dur - length))
                m["offset_s"] = round(off, 3)
                return edl, (f"music {m['id']} slipped — now plays from "
                             f"{m['offset_s']}s into the track")
        return edl, "music already gone"

    if op == "split_music":
        # Round 79 — the timeline's scissors reach the MUSIC lane. "Cut this
        # part of the song out" was impossible from the UI: trim could only
        # shorten an edge, so removing a middle passage meant deleting the
        # whole track and re-adding it twice. The split is sample-continuous:
        # the tail starts exactly at the head's cut, offset_s advanced by the
        # head's length, so playback across the boundary is seamless until
        # the user moves or deletes one half.
        at = float(args.get("at_program_s") or 0.0)
        items = list(edl.get("music") or [])
        hit = next((m for m in items if m.get("id") == args.get("id")), None)
        if hit is None:
            # No id (or stale): split whatever plays under the playhead.
            hit = next((m for m in items
                        if float(m["start"]) < at < float(m["end"])), None)
        if hit is None:
            raise ValueError("No music under the playhead to split — put the "
                             "playhead inside the track first.")
        s0, e0 = float(hit["start"]), float(hit["end"])
        if not (s0 + 0.25 <= at <= e0 - 0.25):
            raise ValueError("Put the playhead at least 0.25s inside the "
                             "music to split it.")
        at = round(at, 2)
        delta = at - s0
        tail = json.loads(json.dumps(hit))
        taken = {m.get("id") for m in items}
        n = 1
        while f"mus{n}" in taken:
            n += 1
        tail["id"] = f"mus{n}"
        tail["start"], tail["end"] = at, e0
        # The tail continues where the head stops. When the item loops a
        # short track, wrap through the track's real length or the offset
        # can point past the file and the render's loop math breaks.
        off = float(hit.get("offset_s") or 0.0) + delta
        track = next((a for a in assets_by_id.values()
                      if a.get("storage_key") == hit.get("storage_key")), None)
        track_dur = float((track or {}).get("duration_s") or 0.0)
        if hit.get("loop") and track_dur > 0.05:
            off = off % track_dur
        tail["offset_s"] = round(off, 3)
        # Edge fades stay at the OUTER edges: a fade at the cut itself would
        # dip the music at a boundary the split promises is inaudible.
        hit["end"] = at
        if hit.get("fade_out_s"):
            tail["fade_out_s"] = hit["fade_out_s"]
        hit["fade_out_s"] = None
        tail["fade_in_s"] = None
        items.insert(items.index(hit) + 1, tail)
        edl["music"] = items
        return edl, (f"split music {hit['id']} at {at}s — "
                     f"{hit['id']} plays {s0}-{at}s, {tail['id']} "
                     f"plays {at}-{e0}s")

    if op == "retime_overlay":
        prog = wschemas.program_duration(edl)
        for ov in (edl.get("overlays") or []):
            if ov.get("id") == args.get("id"):
                if ov.get("screen"):
                    # A screen takeover has to END exactly where the clip it
                    # pushes into begins — dragging its block in the timeline
                    # would slide the push off the cut and turn the one join
                    # it exists to hide into a jump. Same rule the agent tool
                    # applies (agent_tools.move_overlay); one policy, both
                    # surfaces.
                    raise ValueError(
                        "This block is a screen takeover — its timing is "
                        "locked to the clip it pushes into, so it can't be "
                        "dragged on its own. Ask me to move the takeover and "
                        "I'll move both together.")
                if args.get("start") is not None:
                    ov["start"] = round(min(max(float(args["start"]), 0.0),
                                            max(0.0, prog - 0.2)), 2)
                if args.get("duration_s") is not None:
                    ov["duration_s"] = round(
                        min(max(float(args["duration_s"]), 0.2),
                            max(0.2, prog - float(ov["start"]))), 2)
                else:
                    over = float(ov["start"]) + float(ov["duration_s"]) - prog
                    if over > 0.01:
                        ov["duration_s"] = round(prog - float(ov["start"]), 2)
                # Keyframes past a shortened window would fail validation
                # and reject the whole write — trim them, same as the agent
                # tool does.
                for prop in ("x", "y"):
                    if isinstance(ov.get(prop), list):
                        ov[prop] = wschemas.clip_anim(ov[prop],
                                                      float(ov["duration_s"]))
                return edl, (f"overlay {ov['id']} now "
                             f"{ov['start']}-"
                             f"{round(float(ov['start']) + float(ov['duration_s']), 2)}s")
        return edl, "overlay already gone"

    if op == "remove_overlay":
        before = edl.get("overlays") or []
        hit = next((o for o in before if o.get("id") == args.get("id")), None)
        edl["overlays"] = [o for o in before
                           if o.get("id") != args.get("id")]
        if len(edl["overlays"]) == len(before):
            return edl, "overlay already gone"
        if hit and hit.get("screen"):
            # Deleting the pin alone would leave the clip it pushed into
            # cutting in cold, with the shot still zoomed into a screen —
            # so the handoff goes with it, exactly as remove_screen_takeover
            # does on the agent side.
            hand = round(float(hit["start"]) + float(hit["duration_s"]), 2)
            tl = wtimeline.Timeline(edl.get("keep") or [],
                                    edl.get("inserts") or [],
                                    edl.get("speed") or [])
            wins = wtimeline.insert_windows(edl.get("inserts") or [], tl)
            drop = next((i.get("id") for i in (edl.get("inserts") or [])
                         if i.get("asset_key") == hit.get("asset_key")
                         and wins.get(i.get("id"))
                         and abs(wins[i["id"]][0] - hand) < 0.06), None)
            if drop:
                edl["inserts"] = [i for i in (edl.get("inserts") or [])
                                  if i.get("id") != drop]
                return edl, ("removed the screen takeover and the clip it "
                             "pushed into")
        return edl, f"removed overlay {args.get('id')}"

    if op == "retime_text":
        prog = wschemas.program_duration(edl)
        for tx in (edl.get("texts") or []):
            if tx.get("id") == args.get("id"):
                if tx.get("behind"):
                    # Words behind the subject own a MEASURED mask of specific
                    # frames. Dragging the block in program time slides them off
                    # it, and the render would then cut the subject out of a
                    # different second of video — visible as the person being
                    # erased in the wrong place. Same policy as a screen
                    # takeover's pinned block (retime_overlay above): one rule,
                    # both surfaces.
                    raise ValueError(
                        "These words sit BEHIND the subject, measured from "
                        "these exact frames — so they can't be dragged to a "
                        "different moment. Ask me to move them and I'll "
                        "re-measure at the new spot, or delete them and add "
                        "them where you want.")
                length = float(tx["end"]) - float(tx["start"])
                if args.get("start") is not None:
                    tx["start"] = round(min(max(float(args["start"]), 0.0),
                                            max(0.0, prog - 0.3)), 2)
                    if args.get("end") is None:
                        tx["end"] = round(min(float(tx["start"]) + length,
                                              prog), 2)
                if args.get("end") is not None:
                    tx["end"] = round(min(max(float(args["end"]),
                                              float(tx["start"]) + 0.3),
                                          prog), 2)
                return edl, (f"text {tx['id']} now "
                             f"{tx['start']}-{tx['end']}s")
        return edl, "text already gone"

    if op == "remove_text":
        before = edl.get("texts") or []
        edl["texts"] = [t for t in before if t.get("id") != args.get("id")]
        if len(edl["texts"]) == len(before):
            return edl, "text already gone"
        # The words' own backing goes with them. The film engine draws a
        # label's white plate and a title's dark pool as separate image
        # overlays (cd.<group>, pl.<group>.pool) beside its words
        # (tx.<group>.<n>); deleting only the words left empty plates in the
        # film (#2162, p6459). Once no words of that group remain, its
        # backing layers are removed too.
        gone = _text_backing_ids(edl, args.get("id"))
        if gone:
            edl["overlays"] = [o for o in (edl.get("overlays") or [])
                               if o.get("id") not in gone]
            return edl, (f"removed text {args.get('id')} and the plate "
                         f"behind it")
        return edl, f"removed text {args.get('id')}"

    if op == "insert_media":
        asset = assets_by_id.get(int(args.get("asset_id") or 0))
        if not asset or asset["kind"] not in ("video_clip", "image_ref"):
            raise ValueError("Pick an uploaded clip or image to insert.")
        kind = "image" if asset["kind"] == "image_ref" else "video"
        if kind == "image":
            dur = round(min(max(float(args.get("duration_s") or 3.0), 0.2),
                            60.0), 2)
        else:
            base = args.get("duration_s") or asset.get("duration_s")
            if not base:
                raise ValueError("That clip's duration isn't known yet — "
                                 "give it a second and try again.")
            dur = round(min(float(base),
                            float(asset.get("duration_s") or base)), 2)
            # A DROPPED CLIP IS AS LONG AS THE CLIP (round 61).
            #
            # This used to clamp a duration-less drop to 10 seconds, on the
            # reasoning that dumping a 10-minute recording whole into a short
            # edit is never intended. That reasoning belongs to the AGENT's
            # insert_media (worker/agent_tools.py), which picks its own b-roll
            # lengths and has its own default — this op is only ever reached by
            # a human dragging a file onto their own timeline, and they chose
            # that file. On 2026-07-30 a 23.86s clip arrived as a 10.0s insert,
            # and getting the other 13.86s back took SIX separate drags of the
            # resize handle across two positions on the timeline.
            #
            # The ceiling that remains is set_insert_duration's, so the tool
            # and the chip agree on what an insert can be.
            if dur > _INSERT_MAX_S:
                dur = _INSERT_MAX_S
        at = float(args.get("at_output_s") or 0.0)
        inserts = list(edl.get("inserts") or [])
        # Speed-aware boundaries: a sped keep segment occupies its remapped
        # length, so snapping against raw source lengths would splice at
        # positions validate_edl (and the worker's own snapping) disagree on.
        bounds = wschemas.keep_boundaries(edl["keep"], edl.get("speed"))
        ins_sorted = sorted((float(i["at_output_s"]), float(i["duration_s"]))
                            for i in inserts)
        final_of = {b: b + sum(d for a, d in ins_sorted if a <= b + 1e-6)
                    for b in bounds}
        target = min(bounds, key=lambda b: abs(final_of[b] - at))
        taken = {i.get("id") for i in inserts}
        n = 1
        while f"ins{n}" in taken:
            n += 1
        inserts.append({"id": f"ins{n}", "asset_key": asset["storage_key"],
                        "kind": kind, "at_output_s": target,
                        "duration_s": dur})
        edl["inserts"] = inserts
        return edl, (f"inserted {kind} at "
                     f"{round(final_of[target], 2)}s (ins{n})")

    if op == "set_insert_duration":
        # Idempotent: the chip may reference an insert a previous click (or
        # the agent) already removed — treat as a no-op, not an error.
        for i in (edl.get("inserts") or []):
            if i.get("id") == args.get("id"):
                i["duration_s"] = round(
                    min(max(float(args.get("duration_s") or 3.0), 0.2),
                        _INSERT_MAX_S), 2)
                # Program-item re-anchoring happens in user_edl_write's
                # shared remap (same code the worker tools run).
                return edl, f"insert {i['id']} duration {i['duration_s']}s"
        return edl, "insert already gone"

    if op == "move_insert":
        inserts = list(edl.get("inserts") or [])
        target_ins = next((i for i in inserts
                           if i.get("id") == args.get("id")), None)
        if not target_ins:
            return edl, "insert already gone"
        at = float(args.get("at_output_s") or 0.0)
        # Speed-aware, same as insert_media above.
        bounds = wschemas.keep_boundaries(edl["keep"], edl.get("speed"))
        others = sorted((float(i["at_output_s"]), float(i["duration_s"]))
                        for i in inserts if i is not target_ins)
        final_of = {b: b + sum(d for a, d in others if a <= b + 1e-6)
                    for b in bounds}
        target = min(bounds, key=lambda b: abs(final_of[b] - at))
        # Round 75b: at_output_s alone cannot express "between those two
        # scenes". Inserts sharing a boundary play in LIST order, and this
        # op never reordered the list — on a timeline built from splits
        # (every scene an insert at ONE boundary, which is what splitting
        # produces), dragging a scene anywhere snapped it to the same
        # boundary and kept its old list position: the drag did literally
        # nothing. The item is reinserted at the position among its
        # boundary-mates whose window starts nearest the requested time.
        rest = [i for i in inserts if i is not target_ins]
        target_ins["at_output_s"] = target
        mates = [i for i in rest
                 if abs(float(i["at_output_s"]) - target) < 1e-6]
        blk = target + sum(d for a, d in others if a < target - 1e-6)
        starts, acc = [], blk
        for m in mates:
            starts.append(acc)
            acc += float(m["duration_s"])
        starts.append(acc)                    # the slot after the last mate
        j = min(range(len(starts)), key=lambda k: abs(starts[k] - at))
        if not mates:
            pos = len(rest)
        elif j < len(mates):
            pos = rest.index(mates[j])
        else:
            pos = rest.index(mates[-1]) + 1
        rest.insert(pos, target_ins)
        edl["inserts"] = rest
        return edl, (f"moved insert {target_ins['id']} to "
                     f"{round(starts[j], 2)}s")

    if op == "remove_insert":
        before = edl.get("inserts") or []
        edl["inserts"] = [i for i in before if i.get("id") != args.get("id")]
        if len(edl["inserts"]) == len(before):
            return edl, "insert already gone"
        return edl, f"removed insert {args.get('id')}"

    if op == "add_voiceover":
        asset = assets_by_id.get(int(args.get("asset_id") or 0))
        # kind 'audio' is the pipeline's extracted source-audio track — it
        # must never be layered back over itself.
        if not asset or asset["kind"] != "music":
            raise ValueError(_pick_audio_error(asset, "the voiceover"))
        vos = list(edl.get("voiceover") or [])
        taken = {v.get("id") for v in vos}
        n = 1
        while f"vo{n}" in taken:
            n += 1
        vos.append({"id": f"vo{n}", "asset_key": asset["storage_key"],
                    "start_output_s": round(
                        max(0.0, float(args.get("start_output_s") or 0.0)), 2),
                    "gain_db": float(args.get("gain_db") or 0.0),
                    "duck_others": bool(args.get("duck_others", True))})
        edl["voiceover"] = vos
        return edl, f"voiceover added (vo{n})"

    if op == "add_music":
        # Round 79L — a VIDEO dropped on the music lane IS the request: its
        # soundtrack becomes the music, its picture never enters the edit
        # (ffmpeg reads a container's audio track natively; the renderer
        # skips files with no audio stream). The old flow uploaded the file
        # and then told the user to go ask the chat for what their drop had
        # already said.
        asset = assets_by_id.get(int(args.get("asset_id") or 0))
        if not asset or asset["kind"] not in ("music", "video_clip"):
            raise ValueError(_pick_audio_error(asset, "the music"))
        prog = wschemas.program_duration(edl)
        start = round(min(max(float(args.get("start") or 0.0), 0.0),
                          max(0.0, prog - 0.2)), 2)
        # Round 79f — a dropped song lands at its FULL length, running past
        # the video's end onto the workbench if it is longer: the user
        # splits/slips/trims from the whole track, and the renderer only
        # ever mixes what lies inside the program.
        end_default = start + float(asset.get("duration_s") or prog)
        end = round(min(max(float(args.get("end") or end_default),
                            start + 0.1), prog + 3600), 2)
        items = list(edl.get("music") or [])
        taken = {m.get("id") for m in items}
        n = 1
        while f"mus{n}" in taken:
            n += 1
        # Context-aware defaults, mirroring worker add_music (round 36):
        # under speech the track is a -18dB smooth-ducked bed; with no
        # surviving speech it is the LEAD audio at -4dB with no duck — the
        # unconditional -18dB default made every timeline-added song on a
        # speechless video inaudible.
        speech = 0.0
        if speech_spans:
            tl = wtimeline.Timeline(edl.get("keep") or [],
                                    edl.get("inserts") or [],
                                    edl.get("speed") or [])
            for t0, t1 in speech_spans:
                for a, b in tl.span_to_out(t0, t1):
                    speech += max(0.0, min(b, end) - max(a, start))
        lead = speech < 1.0
        items.append({"id": f"mus{n}", "storage_key": asset["storage_key"],
                      "start": start, "end": end,
                      "gain_db": -4.0 if lead else -18.0,
                      "duck": not lead,
                      "duck_mode": None if lead else "smooth"})
        edl["music"] = items
        src_note = (" — using the clip's soundtrack; its picture stays out"
                    if asset["kind"] == "video_clip" else "")
        return edl, (f"music added {start}-{end}s (mus{n})"
                     + (" — lead audio, no speech under it" if lead else
                        " — ducked under the speech") + src_note)

    if op == "add_overlay":
        # Round 79 — a drop aimed at the B-ROLL lane. The timeline's file
        # drop used to route on file TYPE alone, so every video became a
        # spliced scene whether the user aimed at the video lane or not;
        # aiming at the b-roll lane now lays the media OVER the program (a
        # full-frame cutaway: the picture switches, the audio keeps playing)
        # instead of splicing it in and shifting everything after it.
        asset = assets_by_id.get(int(args.get("asset_id") or 0))
        if not asset or asset["kind"] not in ("video_clip", "image_ref"):
            raise ValueError("Pick an uploaded video clip or image for "
                             "b-roll.")
        prog = wschemas.program_duration(edl)
        start = round(min(max(float(args.get("start") or 0.0), 0.0),
                          max(0.0, prog - 0.3)), 2)
        kind = "video" if asset["kind"] == "video_clip" else "image"
        if args.get("duration_s") is not None:
            dur = float(args["duration_s"])
        elif kind == "image":
            dur = 4.0
        else:
            dur = float(asset.get("duration_s") or 4.0)
        dur = round(min(max(dur, 0.3), max(0.3, prog - start)), 2)
        items = list(edl.get("overlays") or [])
        taken = {o.get("id") for o in items}
        n = 1
        while f"ov{n}" in taken:
            n += 1
        items.append({"id": f"ov{n}", "kind": kind,
                      "asset_key": asset["storage_key"],
                      "start": start, "duration_s": dur, "fit": "cover"})
        edl["overlays"] = items
        return edl, (f"b-roll added {start}-{round(start + dur, 2)}s "
                     f"(ov{n}) — full-frame over the program, its audio "
                     f"keeps playing")

    if op == "move_music":
        prog = wschemas.program_duration(edl)
        for m in (edl.get("music") or []):
            if m.get("id") == args.get("id"):
                length = float(m["end"]) - float(m["start"])
                # Round 79f — a piece may be parked past the video's end
                # (the renderer skips it there); only schema sanity bounds.
                start = round(min(max(float(args.get("start") or 0.0), 0.0),
                                  max(0.0, prog + 3600 - length)), 2)
                m["start"] = start
                m["end"] = round(start + length, 2)
                return edl, f"moved music {m['id']} to {start}s"
        return edl, "music already gone"

    if op == "set_music_mute":
        # Round 79i — one press: the piece stays, the sound stops. With two
        # alternatives stacked on the lane, muting one IS the A/B switch.
        for m in (edl.get("music") or []):
            if m.get("id") == args.get("id"):
                if args.get("mute"):
                    m["mute"] = True
                    return edl, f"muted music {m['id']} — it stays on the lane"
                m.pop("mute", None)
                return edl, f"unmuted music {m['id']}"
        return edl, "music already gone"

    if op == "set_insert_mute":
        # Round 79i — mute a SCENE on a press (round 78's InsertItem.mute,
        # reachable from the timeline instead of only from chat).
        for it in (edl.get("inserts") or []):
            if it.get("id") == args.get("id"):
                if it.get("kind") == "image":
                    raise ValueError("A still image is always silent — "
                                     "there is nothing to mute.")
                if args.get("mute"):
                    it["mute"] = True
                    return edl, f"muted scene {it['id']}"
                it.pop("mute", None)
                return edl, f"unmuted scene {it['id']}"
        raise ValueError("That scene is no longer in the edit.")

    if op == "remove_music":
        before = edl.get("music") or []
        edl["music"] = [m for m in before if m.get("id") != args.get("id")]
        if len(edl["music"]) == len(before):
            return edl, "music already gone"
        return edl, f"removed music {args.get('id')}"

    if op == "remove_sfx":
        before = edl.get("sfx") or []
        edl["sfx"] = [s for s in before if s.get("id") != args.get("id")]
        if len(edl["sfx"]) == len(before):
            return edl, "sound effect already gone"
        return edl, f"removed sfx {args.get('id')}"

    if op == "move_sfx":
        # A point event, so it clamps to the program end rather than
        # preserving a length the way move_music does.
        prog = wschemas.program_duration(edl)
        at = max(0.0, min(float(args.get("at") or 0.0), max(0.0, prog - 0.05)))
        for s in (edl.get("sfx") or []):
            if s.get("id") == args.get("id"):
                s["at"] = round(at, 2)
                return edl, f"moved sfx {s['id']} to {s['at']}s"
        return edl, "sound effect already gone"

    if op == "move_voiceover":
        prog = wschemas.program_duration(edl)
        for v in (edl.get("voiceover") or []):
            if v.get("id") == args.get("id"):
                start = max(0.0, float(args.get("start_output_s") or 0.0))
                v["start_output_s"] = round(
                    min(start, max(0.0, prog - 0.1)), 2)
                return edl, (f"moved voiceover {v['id']} to "
                             f"{v['start_output_s']}s")
        return edl, "voiceover already gone"

    if op == "remove_voiceover":
        before = edl.get("voiceover") or []
        edl["voiceover"] = [v for v in before if v.get("id") != args.get("id")]
        if len(edl["voiceover"]) == len(before):
            return edl, "voiceover already gone"
        return edl, f"removed voiceover {args.get('id')}"

    raise ValueError(f"Unknown operation '{op}'.")


def _reanchor_after_op(old_j, new_edl, desc):
    """Everything that has to follow the program when a UI op changes its
    shape. Returns (new_edl, desc + disclosure).

    TWO passes, in this order, and the order matters — the second one builds a
    Timeline from the inserts the first one moved:

    1. SPLICED INSERTS follow their junction (timeline.resnap_inserts), the
       same call the worker's keep writes make. This route used to skip it
       entirely, on a comment saying "keep/speed are agent-only" that stopped
       being true the day the timeline learned to split, trim and delete. A
       project with one clip pinned at the LAST boundary (project 246 v19:
       ins1 at 33.57s of keep [[111.85, 130.08], [339.27, 354.61]]) could not
       have EITHER take deleted: the boundary the clip sat on stopped
       existing, validate_edl correctly refused the EDL, and the user got
       "at_output_s 33.57 is not on a keep-segment boundary" with nothing
       deleted and no click in the timeline that could get out of it.
    2. PROGRAM-TIME ITEMS re-anchor through the shared remap the worker tools
       run: content-anchored zooms/sfx/stylize follow their footage,
       program-anchored music/vo/overlays/texts clamp — otherwise removing an
       insert 400s over a stale zoom, or every sound after it drifts by the
       insert's length.
    """
    def _said(notes):
        return "; ".join(n[6:] if n.startswith("note: ") else n
                         for n in notes)

    if new_edl.get("keep") != old_j.get("keep") and new_edl.get("inserts"):
        new_edl["inserts"], notes = wtimeline.resnap_inserts(
            new_edl["inserts"], old_j.get("keep") or [],
            new_edl.get("keep") or [],
            old_j.get("speed") or [], new_edl.get("speed") or [])
        if notes:
            desc += " — " + _said(notes)
    if (new_edl.get("keep"), new_edl.get("inserts"), new_edl.get("speed")) != \
            (old_j.get("keep"), old_j.get("inserts"), old_j.get("speed")):
        old_tl = wtimeline.Timeline(old_j.get("keep") or [],
                                    old_j.get("inserts") or [],
                                    old_j.get("speed") or [])
        new_tl = wtimeline.Timeline(new_edl.get("keep") or [],
                                    new_edl.get("inserts") or [],
                                    new_edl.get("speed") or [])
        before = copy.deepcopy(new_edl) if new_edl.get("fx") else None
        notes = wtimeline.remap_program_items(new_edl, old_tl, new_tl)
        if before is not None:
            new_edl, more = whooks.on_keep_change(before, new_edl, old_tl,
                                                  new_tl)
            notes = list(notes or []) + list(more or [])
        if notes:
            desc += " — " + _said(notes)
    return new_edl, desc


def _mcp_music_gate(cur, project_id, before, after):
    """Music provenance on the MCP batch path (worker/devices/INTERFACES.md
    §4.3: edit_batch writes that add a music item). The same pure core the
    worker's writes run (worker/music_gate.gate_items): a track new to the
    edit gets its provenance from its project asset — an upload or the sound
    of a clip is user_upload, a link the user named is user_named, a library
    copy is user_picked_library when the user picked it (add_library_music
    records the pick), and anything else is valmera_chosen — never from what
    the batch claims, and never refused for who chose it. Tracks already in
    the edit, or anywhere in its history, keep their provenance. Returns an
    error string only for a key that is no audio of this project, else None;
    stamps ``after`` in place."""
    before_keys = {m.get("storage_key") for m in (before or {}).get("music")
                   or [] if isinstance(m, dict)}
    new_keys = sorted({m.get("storage_key") for m in (after or {}).get("music")
                       or [] if isinstance(m, dict) and m.get("storage_key")
                       and m.get("storage_key") not in before_keys})
    assets, picks, source_rows = {}, {}, {}
    if new_keys:
        cur.execute("SELECT storage_key, kind, meta FROM assets "
                    "WHERE project_id=%s AND storage_key = ANY(%s)",
                    (project_id, new_keys))
        assets = {row["storage_key"]: row for row in cur.fetchall() or ()}
        # The video an extracted soundtrack came from: the sound of a clip
        # an agent found (stock, AI video) is not the user's choice.
        sources = sorted({wmusic.extracted_from(a) for a in assets.values()}
                         - {None})
        if sources:
            cur.execute("SELECT storage_key, kind, meta FROM assets "
                        "WHERE project_id=%s AND storage_key = ANY(%s)",
                        (project_id, sources))
            source_rows = {row["storage_key"]: row
                           for row in cur.fetchall() or ()}
        else:
            source_rows = {}
        cur.execute("SELECT to_regclass('public.app_kv') AS t")
        if (cur.fetchone() or {}).get("t"):
            cur.execute("SELECT value FROM app_kv WHERE key = %s",
                        (wmusic.picks_key(project_id),))
            row = cur.fetchone()
            try:
                picks = json.loads((row or {}).get("value") or "{}")
            except (TypeError, ValueError):
                picks = {}
            if not isinstance(picks, dict):
                picks = {}

    def seen_before(key):
        cur.execute(wmusic.HISTORY_SQL, wmusic.history_args(project_id, key))
        return cur.fetchone() is not None

    def decide(key):
        asset = assets.get(key)
        return wmusic.decide(
            key, asset, is_picked=lambda slug: slug in picks,
            seen_before=seen_before,
            source=source_rows.get(wmusic.extracted_from(asset)))

    return wmusic.gate_items(before, after, decide)


def _mcp_web_sound_repair(cur, project_id, before, after):
    """Owner rule 2 on the MCP batch path, as a repair (owner, 16 Nov 2026:
    never a refusal): while web sounds are off, a sound an earlier search_sfx
    fetched into the project plays the closest recording of the approved
    library instead (the library recording its title describes, else the
    library's general one-shot; worker/music_gate.web_sound_keys reads which
    sounds are web-found), its hit on the same moment, and the batch result
    says so. A stand-in that cannot be prepared (storage or database) is
    tried once more; if it still cannot, that one sound is left out of the
    batch (the web file never plays) and the note says so, while the rest of
    the batch saves. Sounds already in the edit keep playing. Stamps
    ``after`` in place; returns the note or ""."""
    if _sfx_search_enabled():
        return ""
    keys = wmusic.new_sfx_keys(before, after)
    if not keys:
        return ""
    cur.execute("SELECT storage_key, kind, meta FROM assets "
                "WHERE project_id=%s AND storage_key = ANY(%s)",
                (project_id, keys))
    rows = {row["storage_key"]: row for row in cur.fetchall() or ()}
    lines, dropped = [], []
    for key in wmusic.web_sound_keys(before, after, rows.get):
        meta = (rows.get(key) or {}).get("meta") or {}
        name = str(meta.get("filename") or key)[:60]
        title = " ".join(str(meta.get(k) or "") for k in ("title", "filename"))
        sid = row = None
        why = "no approved recording was found for it"
        for _attempt in range(2):
            try:
                hits = wsound.search(title, 1)
                row = hits[0] if hits else next(
                    (r for r in (wsound.pick(role, title) for role in
                                 ("whoosh", "hit", "click", "pop")) if r), None)
                if not row:
                    sid = None
                    break
                sid = row["id"]
                lib_key = wsound.asset_key(project_id, sid)
                _mcp_place_library_sound(cur, project_id, sid, row, lib_key)
                break
            except Exception as exc:  # noqa: BLE001 — tried once more
                sid, why = None, f"{type(exc).__name__}: {str(exc)[:160]}"
                print(f"[web sound] stand-in not prepared: {why}", flush=True)
        if not sid:
            after["sfx"] = [it for it in (after or {}).get("sfx") or []
                            if not (isinstance(it, dict) and it.get("storage_key") == key)]
            dropped.append(f"'{name}' was not placed: the approved recording that "
                           f"plays in its place could not be prepared ({why}); "
                           "add it again")
            continue
        for item in (after or {}).get("sfx") or []:
            if not isinstance(item, dict) or item.get("storage_key") != key:
                continue
            item["storage_key"] = lib_key
            for k in ("offset_s", "dur_s"):
                item.pop(k, None)
            pl = wsound.place(sid, float(item.get("at") or 0.0))
            item["at"] = pl["at"]
            for k in ("offset_s", "dur_s"):
                if pl[k]:
                    item[k] = pl[k]
            if row.get("gain_db") is not None:
                item["gain_db"] = float(row["gain_db"])
        lines.append(f"'{name}' -> {sid}")
    out = []
    if lines:
        out.append("web sounds are off, so the closest recording of the approved "
                   "library plays instead: " + "; ".join(lines)
                   + " (remove_sfx takes it out)")
    if dropped:
        out.append("web sounds are off and a sound was left out (the rest of the "
                   "batch saved): " + "; ".join(dropped)
                   + "; do not tell the user that sound was added")
    return "; ".join(out)


def _mcp_place_library_sound(cur, project_id, sid, row, lib_key):
    """Upload an approved library recording into the project once, inside a
    savepoint so a failed insert does not abort the batch's transaction."""
    cur.execute("SELECT 1 FROM assets WHERE project_id=%s AND storage_key=%s",
                (project_id, lib_key))
    if cur.fetchone():
        return
    path = wsound.path(sid)
    with open(path, "rb") as f:
        storage.put_bytes(lib_key, f.read(), "audio/flac")
    cur.execute("SAVEPOINT web_sound_stand_in")
    try:
        cur.execute("""INSERT INTO assets (project_id, kind, storage_key, bytes,
                                           duration_s, meta)
                       VALUES (%s, 'music', %s, %s, %s, %s)""",
                    (project_id, lib_key, os.path.getsize(path),
                     row.get("duration_s"),
                     Json({"filename": row.get("file"),
                           "source": "valmera-sound-library",
                           "source_url": row.get("source_url"),
                           "author": row.get("author"),
                           "license": row.get("license"),
                           "caption": row.get("use"),
                           "library_sound": sid, "role": row.get("role")})))
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT web_sound_stand_in")
        raise
    cur.execute("RELEASE SAVEPOINT web_sound_stand_in")


def _busy_jobs_text(cur, user_id, limit=4, types=None):
    """(' (job 71300 render_preview on project 3755, running; ...)', first id)
    for the jobs that hold a user's concurrency slots, or ('', None). The bare
    "Too many jobs running" left the owner's Jensen coordinator guessing for
    19 minutes, asking for list_jobs/cancel_job tools that do not exist.

    It names the jobs and nothing to do with them: the advice to
    wait_for_job on another project's job (22 Oct 2026) made a coordinator
    pull that job's full image payload into its context."""
    types = list(types or ("agent_turn", "shorts_plan", "mcp_tool"))
    try:
        cur.execute("""SELECT id, type, state, project_id, payload->>'tool' AS tool
                       FROM video_jobs WHERE user_id = %s
                         AND state IN ('queued','running')
                         AND type = ANY(%s)
                       ORDER BY id LIMIT %s""", (int(user_id), types,
                                                 int(limit)))
        rows = [r for r in (cur.fetchall() or []) if isinstance(r, dict) and r.get("id")]
    except Exception:  # noqa: BLE001 — the plain refusal still stands
        return "", None
    if not rows:
        return "", None
    parts = [f"job {r['id']} {r.get('tool') or r.get('type')} on project "
             f"{r.get('project_id')}, {r.get('state')}" for r in rows]
    return " (" + "; ".join(parts) + ")", rows[0]["id"]


def _versions_since(cur, project_id, base, current):
    """' v5 -> v7: add_motion_graphic (job N) wrote v6, ...' — which tool
    calls wrote the versions after the batch's base. Altman run (23 Oct):
    a background add_motion_graphic / set_typeset / apply_look answered
    STILL RUNNING, wrote its version a few seconds later, and the editor's
    next batch was refused with no word of what had changed. Never raises:
    the plain refusal stands."""
    try:
        base_i, cur_i = int(base), int(current)
    except (TypeError, ValueError):
        return ""
    if cur_i <= base_i:
        return ""
    try:
        cur.execute("""SELECT id, payload->>'tool' AS tool,
                              (result->>'edl_version')::int AS v
                       FROM video_jobs
                       WHERE project_id = %s AND type = 'mcp_tool'
                         AND state = 'done'
                         AND result->>'edl_version' ~ '^[0-9]+$'
                         AND (result->>'edl_version')::int > %s
                         AND (result->>'edl_version')::int <= %s
                         AND result->>'edl_changed' = 'true'
                       ORDER BY id DESC LIMIT 6""",
                    (int(project_id), base_i, cur_i))
        rows = [r for r in (cur.fetchall() or []) if isinstance(r, dict)]
    except Exception:  # noqa: BLE001
        return ""
    seen, parts = set(), []
    for r in sorted(rows, key=lambda r: (r.get("v") or 0, r.get("id") or 0)):
        if r.get("v") in seen or not r.get("tool"):
            continue
        seen.add(r.get("v"))
        parts.append(f"{r['tool']} (job {r['id']}) wrote v{r['v']}")
    rest = cur_i - base_i - len(parts)
    if parts and rest > 0:
        # the others: apply_edit_batch, Studio or an editor's own turn
        parts.append(f"{rest} other write{'s' if rest != 1 else ''}")
    return (f" v{base_i} -> v{cur_i}" + (": " + "; ".join(parts) if parts
                                         else "") +
            f". Rebuild the batch on v{cur_i} (get_edl) so it keeps those "
            "changes.")


def apply_edit_batch_core(user_id, project_id, data, *, origin="user"):
    """Authenticated caller, one transaction, one revision, no compute job."""
    try:
        base = data["base_version"]
        if isinstance(base, bool) or not isinstance(base, int) or base < 1:
            raise ValueError("base_version must be a positive integer.")
        identity_data = dict(op="apply_edit_batch", args=data.get("operations"),
                             base_version=base, operation_id=data.get("operation_id"))
        operation_id, fingerprint = command_identity(identity_data)
        if operation_id is None:
            raise ValueError("Supply an operation_id so a retry cannot duplicate this edit.")
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}, 400
    with vdb() as conn:
        cur = conn.cursor()
        project = _project_for_user(cur, project_id, user_id)
        if not project:
            return {"error": "Project not found"}, 404
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (project_id,))
        try:
            receipt = read_receipt(cur, project["chat_session_id"], operation_id, fingerprint)
        except ValueError as exc:
            return {"error": str(exc)}, 409
        if receipt:
            saved = _edl_at(cur, project_id, receipt["version"])
            return {**receipt, "edl": saved["json"], "replayed": True}, 200
        if origin == "operator_repair":
            expected = data.get("expected_message_id")
            if type(expected) is not int or expected < 1:
                return {"error": "Supply the inspected customer message id."}, 400
            cur.execute("""SELECT id FROM chat_messages WHERE session_id=%s
                           AND role='user' ORDER BY id DESC LIMIT 1""",
                        (project["chat_session_id"],))
            message = cur.fetchone()
            if not message or message["id"] != expected:
                return {"error": "The customer request changed; inspect it before repairing."}, 409
        if _subscribe_gate_applies(cur, user_id):
            return {"error": "A subscription is required to edit this project."}, 402
        purged = _media_purged(_active_original(cur, project_id))
        if purged:
            return {"error": purged["message"], "code": "media_purged",
                    "media_purged": purged}, 409
        latest = _latest_edl(cur, project_id)
        if not latest or latest["version"] != base:
            return {"error": "The edit changed. Read the current version before applying this batch."
                             + _versions_since(cur, project_id, base,
                                               latest["version"] if latest else None),
                    "current_version": latest["version"] if latest else None}, 409
        # Only a job that may WRITE this edit holds it: the agent's own
        # read-only calls (render_preview, look_at, audits: mutation=false,
        # the same rule the worker's claim serializer applies) never did, and
        # a running row whose heartbeat died is the reaper's, not an editor
        # (owner's Codex runs, 13-15 Oct: four batches refused "Another editor"
        # while their own render_preview or a dead look_at was the only job).
        cur.execute("""SELECT id FROM video_jobs WHERE project_id=%s
                       AND type IN ('agent_turn','mcp_tool')
                       AND NOT (type = 'mcp_tool'
                                AND COALESCE(payload->>'mutation', 'true') = 'false')
                       AND (state = 'queued'
                            OR (state = 'running'
                                AND COALESCE(heartbeat_at, updated_at)
                                    >= NOW() - make_interval(secs => %s)))
                       ORDER BY id LIMIT 1""", (project_id, _EDITOR_LOCK_STALE_S))
        busy = cur.fetchone()
        if busy:
            job = busy.get("id") if isinstance(busy, dict) else None
            named = (f" (job {job}): call wait_for_job(job_id={job}), then read the "
                     "current version and apply the batch on it" if job else "")
            return {"error": "Another editor is working on this project" + named
                             + ". Wait for it to finish before applying this batch.",
                    "blocking_job_id": job}, 409
        cur.execute("SELECT storage_key,duration_s FROM assets WHERE project_id=%s", (project_id,))
        keys = {row["storage_key"]: row for row in cur.fetchall()}
        original = _active_original(cur, project_id)
        batch_notes = []
        try:
            normalized = wbatch.apply_batch(latest["json"], data.get("operations"),
                (original or {}).get("duration_s") or None, keys,
                notes=batch_notes)
        except (ValueError, TypeError, wschemas.EDLValidationError) as exc:
            return {"error": str(exc)[:500]}, 400
        except Exception as exc:  # an engine fault, not the batch's: name it
            current_app.logger.exception("apply_edit_batch validation fault")
            return {"error": ("The edit could not be checked, so nothing was "
                              f"changed ({type(exc).__name__}: {str(exc)[:300]}). "
                              "This is a Valmera fault, not your request."),
                    "code": "batch_validation_fault"}, 500
        sound_note = ""
        if origin == "mcp":
            refusal = _mcp_music_gate(cur, project_id, latest["json"],
                                      normalized)
            if refusal:
                return {"error": refusal[:500]}, 400
            sound_note = _mcp_web_sound_repair(cur, project_id, latest["json"],
                                               normalized)
        notes = list(batch_notes)
        if sound_note:
            notes.append(sound_note)
        if origin == "mcp":
            try:
                _none, mono_note = wmono.check_write("", latest["json"],
                                                     normalized)
            except Exception:  # an advisory never fails a batch
                mono_note = None
            if mono_note:
                notes.append(mono_note)
        work = wplayback.changed_work(latest["json"], normalized)
        changed = wschemas.edl_signature(latest["json"]) != wschemas.edl_signature(normalized)
        version = base
        if changed:
            cur.execute("""INSERT INTO edls (project_id,version,json,created_by)
                           VALUES (%s,%s,%s,%s) RETURNING version""",
                        (project_id, base + 1, Json(normalized),
                         "agent" if origin in ("mcp", "operator_repair") else "user"))
            version = cur.fetchone()["version"]
            # Stop obsolete compute at the receipt boundary, even when this
            # version will play directly and no replacement render is queued.
            cur.execute("""UPDATE video_jobs SET state='done', result=%s, updated_at=NOW()
                           WHERE project_id=%s AND type IN ('preview','preview_check')
                             AND state IN ('queued','running')
                             AND payload->>'edl_version' ~ '^[0-9]+$'
                             AND (payload->>'edl_version')::int < %s""",
                        (Json({"superseded_by": version}), project_id, version))
        result = dict(version=version, no_change=not changed, preview_on_demand=True,
                      work=work, review_status="pending" if changed else "unchanged")
        if origin == "operator_repair" and data.get("render_preview") is True:
            result["preview_job_id"] = _enqueue(cur, project_id, user_id, "preview",
                {"edl_version": version, "source": "user_edit"})
        if notes:
            result["notes"] = notes
        cur.execute("""INSERT INTO chat_messages (session_id,role,content,meta)
                       VALUES (%s,'activity',%s,%s)""",
                    (project["chat_session_id"], f"{origin} → EDL v{version}: applied edit batch",
                     Json(dict(tool="apply_edit_batch", edl_version=version,
                               preview_mode="on_demand", change=work,
                               **receipt_meta(operation_id, fingerprint, result)))))
        return {**result, "edl": normalized}, 200


@video_bp.route("/projects/<int:project_id>/edl/batch", methods=["POST"])
@token_required
def edit_batch_endpoint(user_id, project_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="Expected an edit batch object."), 400
    result, status = apply_edit_batch_core(user_id, project_id, body)
    return jsonify(result), status


@video_bp.route("/projects/<int:project_id>/edit-head", methods=["GET"])
@token_required
def edit_head(user_id, project_id):
    """Small active-editor heartbeat: no presigning, healing or job queries."""
    since = request.args.get("since", default=0, type=int)
    with vdb() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT e.version, e.json, e.created_by, r.id AS preview_asset_id
                       FROM projects p JOIN LATERAL (
                         SELECT version,json,created_by FROM edls
                         WHERE project_id=p.id ORDER BY version DESC LIMIT 1
                       ) e ON TRUE LEFT JOIN LATERAL (
                         SELECT id FROM assets WHERE project_id=p.id
                           AND kind='render' AND meta->>'variant'='preview'
                           AND NOT (COALESCE(meta, '{}'::jsonb) ? 'r2_purged_at')
                         ORDER BY id DESC LIMIT 1
                       ) r ON TRUE WHERE p.id=%s AND p.user_id=%s""",
                    (project_id, int(user_id)))
        row = cur.fetchone()
    # Never disclose an unowned project's existence or current revision.
    if not row:
        return jsonify(error="Project or edit not found"), 404
    # This is only a change receipt, not a playback decision. The Studio
    # refreshes /state, which keeps all current preview eligibility checks.
    return jsonify(version=row["version"],
                   preview_asset_id=row.get("preview_asset_id"),
                   edl={k: row[k] for k in ("version", "json", "created_by")}
                       if row["version"] != since else None)


@video_bp.route("/projects/<int:project_id>/playback", methods=["GET"])
@token_required
def playback_endpoint(user_id, project_id):
    """One bounded metadata response; media remains browser-to-object-storage."""
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify(error="Project not found"), 404
        version = request.args.get("version", type=int)
        row = _edl_at(cur, project_id, version) if version else _latest_edl(cur, project_id)
        if not row:
            return jsonify(error="This project has no edit yet."), 404
        # No sources for a version the browser cannot draw whole: every Studio
        # bundle, an open tab from before a release included, then asks for a
        # render rather than playing the edit with parts of it missing.
        limitations = wplayback.playback_limitations(row["json"])
        if limitations:
            return jsonify(version=row["version"], sources={}, limitations=limitations,
                           plan=wplayback.compile_plan(row["json"]))
        cur.execute("""SELECT id,kind,storage_key,duration_s,width,height,meta,sha256
                       FROM assets WHERE project_id=%s ORDER BY id""", (project_id,))
        assets = cur.fetchall()
        lookup = {a["storage_key"]: a for a in assets}
        original = _active_original(cur, project_id)
        proxies = [a for a in assets if a["kind"] == "proxy"]
        # Proxy rows carry the ORIGINAL's sha256. Never select an unbound
        # or stale proxy after a source replacement.
        proxy = next((a for a in reversed(proxies) if original and
            original.get("sha256") and a.get("sha256") == original["sha256"]), None)
        source = proxy or original
        plan = wplayback.compile_plan(row["json"])
        keys = set(wbatch.media_keys(row["json"]))
        if any(c["source"] == "source" for c in plan["clips"]):
            keys.add("source")
        sources = {}
        for key in sorted(keys):
            asset = source if key == "source" else lookup.get(key)
            # A swept file has no bytes behind its key: leave it out, and the
            # Studio's composition player stays off rather than failing.
            if not asset or _is_purged(asset):
                continue
            sources[key] = dict(asset_id=asset["id"], url=storage.presign_get(asset["storage_key"]),
                                duration=asset.get("duration_s"), width=asset.get("width"),
                                height=asset.get("height"), kind=asset["kind"],
                                identity=f"{asset['storage_key']}:{asset.get('sha256') or ''}")
    return jsonify(version=row["version"], plan=plan, sources=sources, limitations=[])


@video_bp.route("/projects/<int:project_id>/edl", methods=["POST"])
@token_required
def user_edl_write(user_id, project_id):
    """User-authored EDL version from a UI action (frame selector, timeline
    insert/voiceover chips). Validates with the same schema the worker uses,
    appends a created_by='user' version and auto-renders a preview."""
    data = request.get_json() or {}
    op = str(data.get("op") or "")
    args = data.get("args") or {}
    # WHICH VERSION IS THE USER LOOKING AT?
    #
    # This used to be "the newest one, always". The studio lets you step back
    # through the edit history, and the timeline you can see and click is the
    # one you stepped back to — so a cut made there was applied to a completely
    # different keep list, and the studio then refused to display the result
    # (it only follows the newest version when nothing is pinned). The user
    # clicked Split and nothing happened; clicked again and got "that point is
    # already a clip edge". Both are the same bug wearing different clothes.
    #
    # An index or a program time is only meaningful against the EDL it was read
    # off. So the studio now names its base, and editing from an older state
    # branches by APPEND — the result becomes the new newest version, which is
    # what "go back and cut from here" means in every NLE.
    try:
        base_version = int(data["base_version"])
    except (KeyError, TypeError, ValueError):
        base_version = None
    try:
        operation_id, operation_fingerprint = command_identity(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        # One durable command at a time per project, including retries from
        # another tab or a replacement API process.
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (project_id,))
        try:
            acknowledgement = read_receipt(cur, p["chat_session_id"],
                                           operation_id, operation_fingerprint)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        if acknowledgement:
            saved = _edl_at(cur, project_id, acknowledgement["version"])
            return jsonify({**acknowledgement, "edl": saved["json"],
                            "replayed": True})
        latest_row = _latest_edl(cur, project_id)
        original = _active_original(cur, project_id)
        canvas = bool(latest_row and latest_row["json"].get("canvas")
                      and not latest_row["json"].get("keep"))
        source_duration = float((original or {}).get("duration_s") or 0) or None
        if not canvas and not source_duration:
            return jsonify({"error": "Upload a video first"}), 400
        # The retention sweep removed the upload: an edit could not render.
        purged = None if canvas else _media_purged(original)
        if purged:
            return jsonify({"error": purged["message"], "code": "media_purged",
                            "media_purged": purged}), 409
        # EDL writes must not race the agent
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND state IN ('queued','running')""", (project_id,))
        if cur.fetchone():
            return jsonify({"error": "The editor is working on a request — "
                                     "try again when it finishes."}), 409
        if not latest_row:
            cur.execute("""INSERT INTO edls (project_id, version, json,
                                             created_by)
                           VALUES (%s, 1, %s, 'user')""",
                        (project_id,
                         Json(wschemas.default_edl(original["duration_s"]))))
            latest_row = _latest_edl(cur, project_id)
        edl_row = latest_row
        if base_version is not None and base_version != latest_row["version"]:
            picked = _edl_at(cur, project_id, base_version)
            if not picked:
                return jsonify({"error": "That edit version no longer "
                                         "exists."}), 404
            edl_row = picked
        branched_from = (edl_row["version"]
                         if edl_row["version"] != latest_row["version"]
                         else None)

        cur.execute("""SELECT id, kind, storage_key, duration_s, meta
                       FROM assets WHERE project_id = %s""", (project_id,))
        assets_by_id = {a["id"]: a for a in cur.fetchall()}

        # Sentence spans feed add_music's context-aware defaults only —
        # loaded lazily so every other op skips the index read.
        speech_spans = None
        if op == "add_music":
            try:
                cur.execute("""SELECT json->'sentences' AS s FROM indexes
                               WHERE video_sha256 = %s""",
                            (original["sha256"],))
                row = cur.fetchone()
                speech_spans = [(float(x["t0"]), float(x["t1"]))
                                for x in ((row and row["s"]) or [])]
            except Exception:
                speech_spans = None

        try:
            new_edl, desc = _apply_edl_op(edl_row["json"], op, args,
                                          assets_by_id,
                                          src_dur=source_duration,
                                          speech_spans=speech_spans,
                                          src_wh=((original or {}).get("width"),
                                                  (original or {}).get("height")))
            if op != "split_keep":
                new_edl, desc = _reanchor_after_op(edl_row["json"], new_edl, desc)
            normalized = wschemas.validate_edl(
                new_edl, source_duration).model_dump()
        except (ValueError, wschemas.EDLValidationError) as e:
            return jsonify({"error": str(e)[:300]}), 400

        if wschemas.edl_signature(normalized) == \
                wschemas.edl_signature(edl_row["json"]):
            acknowledgement = {"version": edl_row["version"], "no_change": True}
            if operation_id:
                cur.execute("""INSERT INTO chat_messages
                            (session_id, role, content, meta)
                            VALUES (%s, 'activity', %s, %s)""",
                            (p["chat_session_id"], "you → " + desc,
                             Json({"tool": "user_edit", "op": op,
                                   **receipt_meta(operation_id,
                                       operation_fingerprint, acknowledgement)})))
            return jsonify({**acknowledgement, "edl": edl_row["json"]})

        cur.execute("""INSERT INTO edls (project_id, version, json, created_by)
                       VALUES (%s, (SELECT COALESCE(MAX(version), 0) + 1
                                    FROM edls WHERE project_id = %s),
                               %s, 'user') RETURNING version""",
                    (project_id, project_id, Json(normalized)))
        version = cur.fetchone()["version"]

        # AN ACTIVE PREVIEW OF AN OLDER VERSION IS ALREADY WORTHLESS.
        #
        # Retire them before counting. Two things go wrong without this, and
        # one of them strands the user permanently: cutting twice in a few
        # seconds enqueued a preview per version, the user hit
        # MAX_CONCURRENT_JOBS_PER_USER on the LAST one, and the cap below
        # silently skipped it — the EDL committed, no render was ever
        # requested, and nothing re-enqueues. The studio then waits forever for
        # a preview of the current version. (Observed on project 229: v2/v3/v4
        # each got a job, v5 arrived 3s later at exactly 3 running jobs and got
        # none.) The other is pure waste: rendering v2 after v5 exists burns a
        # slot and real money on frames nobody will ever see.
        #
        # Marked 'done' rather than 'failed' — the state check allows no
        # 'cancelled', and a failure would land in the admin attention feed as
        # if something had broken. For a RUNNING row this is cooperative
        # cancellation: its next fenced progress write returns false and the
        # executor watchdog kills obsolete ffmpeg within seconds.
        cur.execute("""UPDATE video_jobs
                          SET state = 'done', result = %s, updated_at = NOW()
                        WHERE project_id = %s AND type = 'preview'
                          AND state IN ('queued', 'running')
                          AND %s <> 'split_keep'
                          AND (payload->>'edl_version')::int < %s""",
                    (Json({"superseded_by": version}), project_id, op, version))
        superseded = cur.rowcount

        # Enqueued UNCONDITIONALLY, and that is safe because of the sweep
        # above: a project can hold at most one queued preview at a time, so a
        # user hammering the timeline cannot pile up work. The cap still
        # governs everything expensive (agent turns, indexes, finals); what it
        # must never do is leave the CURRENT edit with no way to be seen.
        #
        # source='user_edit' lets the worker post a chat note if THIS preview
        # fails (agent-enqueued previews react inline instead).
        #
        # Unless an encode of this exact programme already exists (a split, an
        # undo/redo, a re-applied edit) — then it is adopted for the new version
        # and no render is asked for at all. The row is a pointer at the same
        # storage key, not a copy: no bytes move.
        # ...or DEFERRED, when the client says it can already show this edit
        # itself and will ask for the encode once the clicking stops — see
        # _preview_plan and _should_heal_preview for why and for what stops that
        # becoming "no render at all". The CLIENT decides, because the client is
        # what knows whether its draft engine can represent this EDL
        # (livePreview.unsupportedParts) and whether it still holds the proxy.
        # An older studio sends nothing and renders immediately, as before.
        twin = _preview_twin(cur, project_id, normalized,
                             exclude_version=version)
        on_demand = (op == "split_keep" or
                     (data.get("preview_mode") == "on_demand"
                      and bool(data.get("defer_preview"))))
        plan = _preview_plan(twin, on_demand or bool(data.get("defer_preview")))
        preview_job, reused = None, None
        if plan == "defer":
            pass
        elif plan == "adopt":
            reused = _adopt_preview(cur, project_id, twin, version)
        else:
            preview_job = _enqueue(cur, project_id, user_id, "preview",
                                   {"edl_version": version,
                                    "source": "user_edit"})
        acknowledgement = {"version": version, "preview_job_id": preview_job,
                           "reused_preview_asset_id": reused,
                           "preview_deferred": not on_demand and preview_job is None and reused is None,
                           "preview_on_demand": on_demand and reused is None,
                           "branched_from": branched_from, "desc": desc}
        cur.execute("""INSERT INTO chat_messages (session_id, role, content,
                                                  meta)
                       VALUES (%s, 'activity', %s, %s)""",
                    (p["chat_session_id"],
                     f"you → EDL v{version}: {desc}",
                     # edl_version is what lets the studio roll the chat back
                     # in step with the version stepper.
                     Json({"tool": "user_edit", "op": op,
                           **receipt_meta(operation_id, operation_fingerprint,
                                          acknowledgement),
                           "edl_version": version,
                           "preview_mode": "on_demand" if on_demand else "automatic",
                           **({"branched_from": branched_from}
                              if branched_from is not None else {})})))

    return jsonify({**acknowledgement, "edl": normalized})


# ------------------------------------------------------------------ #
#  EDL versions + renders                                              #
# ------------------------------------------------------------------ #

# A final rendered before the branded end card existed is no longer a
# deliverable export: it is missing the card every new export carries. The
# worker's render cache already busts on a stale stamp, but nothing would ever
# ASK it to — the studio short-circuits straight to presigning an existing
# final_asset_id and never posts /render/final. So a stale final is simply not
# reported as one; the studio then takes its existing "no final yet" path,
# enqueues a render, and the worker re-encodes with the card.
#
# Previews are exempt: they carry no card, so their absent stamp is correct.
OUTRO_VERSION = 15     # v15: the card dissolves in from the programme's last live frames
                       # v14: attribution and lower URL, without the product descriptor
                       # (keep in step with worker/config.py OUTRO_VERSION —
                       # test_units checks the two match)


def _final_is_current(meta):
    # Two ways a final is current, and BOTH are needed:
    #
    #   outro_v == OUTRO_VERSION — it carries the card we ship today.
    #   outro_v == 0             — the worker rendered deliberately WITHOUT a
    #                              card (OUTRO_DURATION_S=0, or a worker build
    #                              with no end-card asset). There is no
    #                              newer card for it to be missing, so demanding
    #                              OUTRO_VERSION here would hide that final
    #                              forever while the worker's cache keeps
    #                              serving it — Download becomes a permanent
    #                              no-op with no error anywhere.
    #
    # This used to test PRESENCE alone, which got the card-less case right and
    # the version bump wrong: after OUTRO_VERSION went 1 -> 2 with a new card
    # design, every existing final still stamped 1 was reported as current, so
    # the studio presigned it and never posted /render/final. The worker's
    # cache busts on a stale stamp perfectly well — nothing ever ASKED it to.
    # Exports kept serving the old card, which is exactly what was reported.
    #
    # A stamp of some OTHER version means an OLD card, so it re-exports; the
    # worker then re-encodes and stamps the current one. Converges after
    # exactly one re-render, and renders predating the card (no key at all)
    # still re-export as before.
    v = (meta or {}).get("outro_v")
    return v == 0 or v == OUTRO_VERSION


# Mirrors worker/config.TRANSITION_VERSION — a worker test asserts they match.
TRANSITION_VERSION = 4  # v4: render blocks split at focus/card edges are not junctions


def _transitions_are_current(meta, edl_has_transition=True):
    """Was this final rendered with scene-scoped transitions?

    The backend half of worker/renderer.transitions_current, and it has to
    exist for the same reason the OUTRO_VERSION half does: the studio
    short-circuits to presigning an existing final_asset_id and never posts
    /render/final, so the worker's cache never gets ASKED to bust. A final
    rendered before round 48 has a junction effect on EVERY cut — 45 whip pans
    through one continuous shot, on a real customer's edit — and without this
    it stays downloadable forever.

    `edl_has_transition` is the half this shipped WITHOUT, and its absence took
    Download down for every user on the platform. The worker only ever busts an
    EDL that actually carries a transition; this side demanded the stamp on
    EVERY final, so the moment renders stopped carrying it (a render image
    older than round 48 — see _worker_answers) not one export in the
    product was reported as current. The rule has to be the SAME rule on both
    sides, so the caller passes what the worker reads off the EDL. Grandfathers
    exactly what the worker grandfathers, and nothing more.
    """
    if not edl_has_transition:
        return True
    return (meta or {}).get("trans_v") == TRANSITION_VERSION


def _versions_with_transition(cur, project_id):
    """EDL versions whose json carries a transition, as worker/renderer reads it.

    Evaluated in SQL rather than by pulling the EDLs: /state is polled every 2s
    per open studio and an EDL is a large document, so shipping 100 of them per
    poll to test one key would be the expensive way to ask a cheap question.
    The comparison mirrors Python truthiness on the shapes a transition can
    take — absent, null, or an empty object all mean "no transition".
    """
    cur.execute("""SELECT version,
                          COALESCE(json -> 'effects' -> 'transition',
                                   'null'::jsonb)
                          NOT IN ('null'::jsonb, 'false'::jsonb, '{}'::jsonb,
                                  '[]'::jsonb, '""'::jsonb, '0'::jsonb)
                            AS has_transition
                   FROM edls WHERE project_id = %s""", (project_id,))
    return {r["version"] for r in cur.fetchall() if r["has_transition"]}


# How long a pipeline probe is trusted, and how many recent renders it reads.
# /state is polled every 2s per open studio, so this has to collapse to about
# one query a minute per process rather than one per poll.
_PIPELINE_PROBE_TTL_S = 60
_PIPELINE_PROBE_SAMPLE = 25
_pipeline_probe = {}          # key -> (checked_at_monotonic, emits: bool)


def _pipeline_emits(cur, key):
    """Does the render service actually WRITE this stamp?

    A gate must never demand something the producer cannot make. These stamps
    are the backend's GUESS about what the render pipeline emits — but the
    backend is not the pipeline. Renders are produced by the remote executor,
    which is deployed by hand and can sit rounds behind the auto-deployed
    backend. When it does, the guess is wrong for every render ever made, and
    a gate built on it hides files that nothing can replace.

    That is not the theory, it is the measured behaviour: with the executor
    frozen at round 41, a user pressed Download, the pipeline built a brand new
    final at his request, and the gate hid it one second later for missing a
    stamp that build does not write. Re-rendering could only ever produce the
    same file again — which is exactly what the second press proved, and why it
    took two presses and two queues to get one download.

    So the stamp gates learn what the pipeline emits by looking at what it just
    emitted. If none of the last few renders carries the key, this deployment
    does not write it, and demanding it is demanding the impossible: the check
    disables itself until the executor is redeployed, then re-arms on its own
    the moment a render carries the stamp again. `any` over a sample rather
    than the single newest row, so a mid-rollout mix arms the gate rather than
    disarming it — the safe direction is the gate being ON.

    Key PRESENCE, never its value: `outro_v: 0` and `wm_v: 0` are meaningful
    values, so "does the pipeline write this at all" is the only question a
    probe can honestly answer. Whether the value is CURRENT stays with the
    per-stamp checks.
    """
    hit = _pipeline_probe.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _PIPELINE_PROBE_TTL_S:
        return hit[1]
    try:
        cur.execute("""SELECT bool_or(meta ? %s) AS emits FROM (
                           SELECT meta FROM assets WHERE kind = 'render'
                           ORDER BY id DESC LIMIT %s) t""",
                    (key, _PIPELINE_PROBE_SAMPLE))
        row = cur.fetchone()
        # No renders at all yet: nothing to contradict the gate, so leave it
        # armed. A fresh install must not start out with its checks disabled.
        emits = True if not row or row["emits"] is None else bool(row["emits"])
    except Exception as e:                                # pragma: no cover
        current_app.logger.warning("pipeline probe for %s failed: %s", key, e)
        return True                                       # fail toward the gate
    _pipeline_probe[key] = (now, emits)
    return emits


def _worker_answers(cur, project_id):
    """What the WORKER said about each final render of this project.

    asset id -> {"cached": did any final job answer `cached: true` with it,
                 "rules": the cache rules each answer was given under,
                 "job": the newest final job that answered with it}.

    This is the loop-breaker, and it exists because the deadlock the
    _watermark_wanted docstring warns about has now shipped twice. The gates
    above are not truth — they are a REQUEST: hide a final so the studio posts
    /render/final and the worker's cache is finally asked to bust. When the two
    services disagree about a stamp there is no way out. The gate hides the
    file, the studio asks for a re-render, the worker answers `cached: true`
    with the very same asset, the gate hides it again. Download spins forever
    and no file is ever produced. Users press it ten, thirteen, seventeen times
    and leave.

    A `cached: true` result is the worker saying, with full sight of the EDL and
    its own pipeline stamps, "this file is current". At that point the backend's
    opinion is stale metadata, not a fact, and re-rendering cannot help because
    the worker has already declined to. So the user wins: serve the file they
    have. Deliberately keyed on `cached`, not merely on "a job produced this
    asset": a legitimately stale render still gets re-encoded fresh exactly
    once, which is what the gates are for. Only the SECOND identical answer is
    the loop.

    An answer only speaks for the rules it was given under, though. `rules`
    and `job` are what let _rules_vouched tell an answer given under today's
    render rules from one given before they shipped (see
    _deployed_render_rules) — "the worker once said this was current" is not
    "the worker running today's rules says so".

    One indexed read per poll, the same one the cached-only version made.
    """
    cur.execute("""SELECT id AS job_id,
                          (result ->> 'render_asset_id')::int AS aid,
                          result ->> 'cached' = 'true' AS cached,
                          result -> 'rules' AS rules
                   FROM video_jobs
                   WHERE project_id = %s AND type = 'final' AND state = 'done'
                     AND result ->> 'render_asset_id' ~ '^[0-9]+$'""",
                (project_id,))
    answers = {}
    for r in cur.fetchall():
        aid = r.get("aid")
        if aid is None:
            continue
        a = answers.setdefault(aid, {"cached": False, "rules": [], "job": 0})
        a["cached"] = a["cached"] or bool(r.get("cached"))
        if isinstance(r.get("rules"), dict):
            a["rules"].append(r["rules"])
        try:
            a["job"] = max(a["job"], int(r.get("job_id") or 0))
        except (TypeError, ValueError):
            pass
    return answers


# ── the worker's own cache rules ─────────────────────────────────────────
#
# Mirroring each worker stamp here (OUTRO_VERSION, TRANSITION_VERSION,
# WATERMARK_VERSION below) needs a hand-written backend rule for every bump,
# and the bumps that had none were never asked about. PATCH_CLOCK_VERSION
# (Oct 2026) fixed repaint patches that ran one frame late; the worker's cache
# busts every render of an EDL with a patch that predates it, but the gate
# knew nothing of `patch_v`, so the studio and export_final kept
# short-circuiting to the pre-fix Gates s23 final (project 4356, v36, asset
# 31550) with its orphan frame still in it. card_v, tp_v, master_v, carry_v
# and the rest had the same hole.
#
# So the gate no longer guesses the rules. Every render stamps the rules it
# was made under (`rules`: worker/config.RENDER_RULE_CONSTANTS), and every
# final job's answer carries the rules it was given under, cached or fresh.
# The deployed rules are learned the way _pipeline_emits learns a stamp: from
# what the newest renders carry. A final that no worker running them has
# rendered or vouched for is hidden, the studio posts /render/final, and the
# worker's OWN cache decides — `cached: true` in seconds for a final that is
# still current, a fresh encode for one that is not. A worker test fails when
# a version its cache check reads is missing from the rules.
_RULES_PROBE_KEY = "__render_rules__"


def _is_rule_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _rules_cover(have, want):
    """Was a render made (or vouched for) under `have` judged by every rule
    of `want`? A number is a version: the same or a newer one covers it.
    Anything else must match exactly. A rule `have` does not name was never
    applied to it."""
    if not isinstance(have, dict):
        return False
    for key, wanted in want.items():
        got = have.get(key)
        if _is_rule_number(wanted):
            if not _is_rule_number(got) or got < wanted:
                return False
        elif got != wanted:
            return False
    return True


def _deployed_render_rules(cur):
    """(rules, since_job) the render pipeline judges finals by NOW, or None.

    Learned from the newest renders, like _pipeline_emits, and for the same
    reason: the executor is deployed separately and can sit behind (or, mid
    rollout, beside) the backend, so the backend must never demand rules no
    deployed worker writes. None — no recent render carries `rules` — turns
    the check off until an executor that writes them renders something.

    `rules` takes each version at its newest across the sample, so a rollout
    that mixes two releases asks for the newer one. `since_job` is the oldest
    render job in the sample made under those rules: any final job newer than
    it was answered while those rules were live, which _rules_vouched treats
    as final — re-asking an older lane that answered with older rules can only
    get the same answer again (the loop _worker_answers exists to break).

    Cached for the probe TTL: /state is polled every 2s per open studio, and
    this is one small indexed read a minute per process, not one per poll.
    """
    hit = _pipeline_probe.get(_RULES_PROBE_KEY)
    now = time.monotonic()
    if hit and now - hit[0] < _PIPELINE_PROBE_TTL_S:
        return hit[1]
    try:
        cur.execute("""SELECT meta -> 'rules' AS rules,
                              meta ->> 'render_job_id' AS job
                       FROM assets WHERE kind = 'render'
                       ORDER BY id DESC LIMIT %s""",
                    (_PIPELINE_PROBE_SAMPLE,))
        rows = cur.fetchall() or []
    except Exception as e:                                # pragma: no cover
        current_app.logger.warning("render rules probe failed: %s", e)
        return None
    found = []
    for r in rows:                                        # newest first
        rules = r.get("rules")
        if isinstance(rules, dict) and rules:
            try:
                job = int(r.get("job"))
            except (TypeError, ValueError):
                job = None
            found.append((rules, job))
    deployed = None
    if found:
        want = {}
        for rules, _job in found:
            for key, value in rules.items():
                if key not in want:
                    want[key] = value
                elif _is_rule_number(value) and _is_rule_number(want[key]) \
                        and value > want[key]:
                    want[key] = value
        jobs = [job for rules, job in found
                if job is not None and _rules_cover(rules, want)]
        deployed = (want, min(jobs) if jobs else None)
    _pipeline_probe[_RULES_PROBE_KEY] = (now, deployed)
    return deployed


def _rules_vouched(meta, answer, deployed):
    """Has a worker running the deployed rules made or vouched for this final?

    Yes when the render itself was made under them (its `rules` stamp), when
    any final job answered with it under them, or when a final job answered
    with it after they went live (the mixed-rollout case: an older lane's
    answer is the best the platform has right now, and asking again only
    loops). A final the worker last looked at before today's rules shipped —
    a pre-fix render nobody has asked about since — is not: it is hidden so
    the next Download asks the worker's own cache."""
    want, since = deployed
    if _rules_cover((meta or {}).get("rules"), want):
        return True
    if not answer:
        return False
    if any(_rules_cover(r, want) for r in answer.get("rules") or []):
        return True
    return since is not None and int(answer.get("job") or 0) >= since


# Mirrors worker/config.WATERMARK_VERSION — a worker test asserts they match.
# The free-tier mark is burned into FINAL renders only (see the worker's
# renderer.wants_watermark), so this is the backend half of the same rule.
# 6 = the v6 sponsor-style mark at the top-right (worker/brandmark.py).
# 7 = the same mark in the platform-safe brand slot on 9:16 (top 12.5%,
# right edge 9.5% in: below the Shorts/TikTok/Reels top controls).
WATERMARK_VERSION = 7


def _render_account(cur, user_id):
    """Same rule as worker/db.render_account, and deliberately the same bias:
    either signal counts as paid, because marking a paying customer's export
    is a broken promise while missing a mark on a free one costs nothing."""
    if not user_id:
        return False, "free"
    cur.execute("SELECT is_subscribed, plan FROM users WHERE id = %s",
                (user_id,))
    row = cur.fetchone()
    if not row:
        return False, "free"
    plan = ((row.get("plan") if isinstance(row, dict) else row["plan"])
            or "free").strip().lower()
    sub = row.get("is_subscribed") if isinstance(row, dict) \
        else row["is_subscribed"]
    paid = bool(sub) or plan not in ("", "free")
    return paid, plan


def _watermark_settings(cur):
    """The admin toggles, read the same way worker/db.video_settings reads them.

    to_regclass is checked FIRST rather than catching the error, because in
    postgres a failed statement poisons the whole transaction — and this runs
    inside /state, which is polled every 2s for every open studio.
    """
    default = {"enabled": True, "force": False, "scene_top": False,
               "lower": False}
    try:
        cur.execute("SELECT to_regclass('public.video_settings') AS t")
        row = cur.fetchone()
        if not row or not (row.get("t") if isinstance(row, dict) else row["t"]):
            return default
        # The admin GET lazily adds placement columns. Reading them via the
        # row JSON preserves the existing master/force values during deploy
        # skew, before anyone has opened that page to run the migration.
        cur.execute("SELECT watermark_enabled, watermark_force, "
                    "COALESCE((to_jsonb(video_settings)->>"
                    "'watermark_scene_top')::boolean, FALSE) "
                    "AS watermark_scene_top, "
                    "COALESCE((to_jsonb(video_settings)->>"
                    "'watermark_lower')::boolean, FALSE) "
                    "AS watermark_lower "
                    "FROM video_settings WHERE id = 1")
        row = cur.fetchone()
        if not row:
            return default
        return {"enabled": bool(row["watermark_enabled"]),
                "force": bool(row["watermark_force"]),
                "scene_top": bool(row["watermark_scene_top"]),
                "lower": bool(row["watermark_lower"])}
    except Exception:
        return default


def _watermark_wanted(is_paid, settings):
    """The wm_v a final rendered RIGHT NOW would carry — the backend half of
    worker/renderer.wants_watermark, and it has to stay the same rule.

    When these two disagree the studio deadlocks: this gate hides the render as
    stale, the worker re-renders and hands back the identical cached asset, the
    gate hides it again, and Download spins forever without ever producing a
    file. That is not hypothetical — it shipped. `force` was readable by the
    worker and invisible here, so every export by a PAID account with the admin
    Force switch on was hidden from its owner in an endless loop.
    """
    if not settings.get("enabled"):
        return 0
    if is_paid and not settings.get("force"):
        return 0
    return WATERMARK_VERSION


def _watermark_is_current(meta, is_paid, settings=None):
    """Does this cached final carry the mark this user should have NOW?

    The upgrade path is the reason this exists: a free user exports (wm_v=1),
    pays, hits Download again. Without this the studio presigns the cached
    marked file and they are still staring at the watermark they just paid to
    remove — the exact shape of the end-card bug, which sat in the layer
    ABOVE a worker cache that was busting correctly the whole time.

    Absent stamp means 0 (no mark): correct for a paid user, stale for a free
    one, so only free users re-encode their pre-feature exports.
    """
    settings = settings or {"enabled": True, "force": False,
                            "scene_top": False, "lower": False}
    want = _watermark_wanted(is_paid, settings)
    if ((meta or {}).get("wm_v") or 0) != want:
        return False
    if not want:
        return True
    stored_position = (meta or {}).get("wm_p") or "frame"
    wanted_position = ("scene" if settings.get("scene_top") else
                       "lower" if settings.get("lower") else "frame")
    return stored_position == wanted_position


def _final_gate(cur, project_id, user_id):
    """The one place that decides whether a rendered final is downloadable.

    Both /state and /edls answer this question, and they MUST answer it the
    same way — the studio arms its Download button off /state and fires it off
    the version list, so a disagreement is a button that is enabled and does
    nothing. They were two copies of the same three-way `and`; now they are one
    function, and a fourth stamp is added in one place.

    Every other render-correctness rule is the worker's own: a final no
    worker running the deployed render rules has made or vouched for is
    hidden, so Download asks the worker's cache (_deployed_render_rules,
    _rules_vouched). The hand-written stamp checks below stay for the rules
    that move without a release (the watermark's plan and admin switches).

    Both callers have already run _project_for_user, so `user_id` is the
    project's owner and the watermark rule reads the right plan.

    Returns a predicate over a render asset row. Every lookup it needs happens
    once, here — /state is polled every 2s per open studio, so this stays a
    handful of indexed reads per poll (the pipeline probe is cached across
    them) and never becomes a query per render row.
    """
    answers = _worker_answers(cur, project_id)
    deployed = _deployed_render_rules(cur)
    from export_branding import CLEAN_EXPORT_PLANS
    is_paid, plan = _render_account(cur, user_id)
    clean = plan in CLEAN_EXPORT_PLANS
    wm = _watermark_settings(cur)
    if clean:
        wm = dict(wm, force=False)
    # Only ask the EDLs which versions carry a transition when the answer can
    # still change something — with the stamp unwritten the check is off anyway.
    stamps_transitions = _pipeline_emits(cur, "trans_v")
    with_transition = (_versions_with_transition(cur, project_id)
                       if stamps_transitions else set())
    small_finals = set()
    if _pipeline_emits(cur, "delivery_v"):
        # Only replace measured, source-limited historical finals. Deliberately
        # sized canvas projects and existing HD/4K exports remain available.
        cur.execute("""SELECT a.id FROM assets a
                       JOIN edls e ON e.project_id=a.project_id
                         AND e.version::text=a.meta->>'edl_version'
                       WHERE a.project_id=%s AND a.kind='render'
                         AND a.meta->>'variant'='final'
                         AND COALESCE(a.meta->>'delivery_v','0') <> '1'
                         AND a.width > 0 AND a.height > 0
                         AND LEAST(a.width,a.height) < 1080
                         AND GREATEST(a.width,a.height) < 1920
                         AND (e.json->'canvas' IS NULL OR e.json->'canvas'='null'::jsonb)
                    """, (project_id,))
        small_finals = {r["id"] for r in cur.fetchall()}

    def ok(asset_id, meta, version):
        # Entitlements can change after a worker vouched for a cached asset.
        branding = meta or {}
        if clean and (branding.get("outro_v") or branding.get("wm_v")):
            return False
        if not clean and branding.get("plan_omits_outro"):
            return False
        if asset_id in small_finals:
            return False
        answer = answers.get(asset_id)
        if deployed and not _rules_vouched(meta, answer, deployed):
            return False          # no worker on today's rules has seen it
        if answer and answer["cached"]:
            return True           # the worker has already declined to re-render
        return (_final_is_current(meta)
                and _transitions_are_current(meta, version in with_transition)
                and _watermark_is_current(meta, is_paid, wm))
    return ok


def final_degraded_devices(meta):
    """The effects a final rendered below full quality, from the render's own
    ``devices`` report. They are told to the caller with the file and never
    keep it: a finished 188 s export was refused over 29 dissolves our own
    encoder had dropped (p6839, #3278, 16 Dec 2026)."""
    rows = (meta or {}).get("devices")
    return [{k: r.get(k) for k in ("id", "device", "rung", "reason")}
            for r in rows if isinstance(r, dict) and r.get("rung") != "full"] \
        if isinstance(rows, list) else []


@video_bp.route("/projects/<int:project_id>/edls", methods=["GET"])
@token_required
def list_edls(user_id, project_id):
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""SELECT version, created_by, created_at FROM edls
                       WHERE project_id = %s ORDER BY version DESC LIMIT 100""",
                    (project_id,))
        versions = cur.fetchall()
        cur.execute("""SELECT id, storage_key, meta FROM assets
                       WHERE project_id = %s AND kind = 'render'""",
                    (project_id,))
        renders = cur.fetchall()
        _gate = _final_gate(cur, project_id, user_id)

    by_version = {}
    for r in renders:
        m = r.get("meta") or {}
        v, variant = m.get("edl_version"), m.get("variant")
        try:                      # a malformed meta value must not 500 the list
            v = int(v)
        except (TypeError, ValueError):
            continue
        bv = by_version.setdefault(v, {})
        if variant == "final" and not _gate(r["id"], m, v):
            continue          # stale card, transitions or watermark: re-export
        # Keep the NEWEST asset id per (version, variant): a version can be
        # re-rendered, and the version list must point at the latest encode.
        if r["id"] > (bv.get(variant) or {}).get("id", 0):
            bv[variant] = {"id": r["id"],
                           "object_id": m.get("reused_from_asset_id")
                           or r["id"]}

    def _pick(v, variant, field="id"):
        return (by_version.get(v, {}).get(variant) or {}).get(field)

    return jsonify({"edls": [
        {"version": v["version"], "created_by": v["created_by"],
         "created_at": v["created_at"].isoformat(),
         "preview_asset_id": _pick(v["version"], "preview"),
         "preview_object_id": _pick(v["version"], "preview", "object_id"),
         "final_asset_id": _pick(v["version"], "final")}
        for v in versions
    ]})


READY_EXPORT_DAYS = 7


def _ready_exports(cur, user_id, limit=5):
    """Finished exports of this user that no download has followed yet.

    P0 #780: a paying customer pressed Download on a 45-minute source, the
    final took 43 minutes, and meanwhile they opened another project. The
    finished MP4 was announced only on the page of the project it belongs to,
    so it never reached them. The Studio asks this on every page and offers
    the file wherever the customer is.

    A row is the newest export_render_done of a project with no later
    download_triggered / mcp_export_delivered, whose final for that version
    still passes _final_gate (the same rule as the project's own Download).
    """
    cur.execute("""
        SELECT DISTINCT ON (ce.project_id)
               ce.project_id, p.title, ce.created_at,
               ce.detail->>'version' AS version
          FROM client_events ce
          JOIN projects p ON p.id = ce.project_id AND p.user_id = ce.user_id
         WHERE ce.user_id = %s AND ce.kind = 'export_render_done'
           AND ce.created_at > now() - make_interval(days => %s)
           AND NOT EXISTS (
                 SELECT 1 FROM client_events d
                  WHERE d.project_id = ce.project_id
                    AND d.kind IN ('download_triggered', 'mcp_export_delivered')
                    AND d.created_at >= ce.created_at)
         ORDER BY ce.project_id, ce.created_at DESC""",
                (int(user_id), READY_EXPORT_DAYS))
    rows = sorted(cur.fetchall(), key=lambda r: r["created_at"], reverse=True)
    out = []
    for r in rows:
        if len(out) >= limit:
            break
        try:
            v = int(r["version"])
        except (TypeError, ValueError):
            continue
        cur.execute("""SELECT id, meta FROM assets
                       WHERE project_id = %s AND kind = 'render'
                         AND meta->>'variant' = 'final'
                         AND meta->>'edl_version' = %s
                       ORDER BY id DESC""", (r["project_id"], str(v)))
        finals = cur.fetchall()
        if not finals:
            continue
        gate = _final_gate(cur, r["project_id"], user_id)
        asset = next((a for a in finals
                      if gate(a["id"], a.get("meta") or {}, v)), None)
        if asset is None:
            continue
        out.append({"project_id": r["project_id"], "title": r["title"],
                    "version": v, "final_asset_id": asset["id"],
                    "finished_at": r["created_at"].isoformat()})
    return out


def _landed_waiting_exports(cur, user_id):
    """Projects whose original has landed while the export that waited for it
    has not started: an edit was running at that moment. The Studio asks for
    ready exports every minute, so it starts once the edit is done."""
    cur.execute("""
        SELECT DISTINCT b.project_id
          FROM client_events b
         WHERE b.user_id = %s AND b.kind = 'export_blocked'
           AND b.detail->>'code' = 'original_uploading'
           AND b.detail->>'origin' = 'server'
           AND b.created_at > now() - make_interval(days => %s)
           AND EXISTS (SELECT 1 FROM client_events r
                        WHERE r.project_id = b.project_id
                          AND r.kind = 'upload_original_ready'
                          AND r.created_at >= b.created_at)
           AND NOT EXISTS (SELECT 1 FROM client_events s
                            WHERE s.project_id = b.project_id
                              AND s.kind IN ('export_job_started',
                                             'export_waiting_resumed')
                              AND s.created_at >= b.created_at)
           AND NOT EXISTS (SELECT 1 FROM video_jobs j
                            WHERE j.project_id = b.project_id
                              AND j.type IN ('agent_turn', 'final')
                              AND j.state IN ('queued', 'running'))
         LIMIT 3""", (int(user_id), WAITING_EXPORT_DAYS))
    return [r["project_id"] for r in cur.fetchall()]


@video_bp.route("/exports/ready", methods=["GET"])
@token_required
def ready_exports(user_id):
    with vdb() as conn:
        cur = conn.cursor()
        exports = _ready_exports(cur, user_id)
        landed = _landed_waiting_exports(cur, user_id)
    for project_id in landed:
        _start_waiting_export(user_id, project_id)
    return jsonify({"exports": exports})


@video_bp.route("/projects/<int:project_id>/edls/<int:version>", methods=["GET"])
@token_required
def get_edl_version(user_id, project_id, version):
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""SELECT version, json, created_by, created_at FROM edls
                       WHERE project_id = %s AND version = %s""",
                    (project_id, version))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Version not found"}), 404
    return jsonify({"edl": {"version": row["version"], "json": row["json"],
                            "created_by": row["created_by"]}})


def _flash_flag(edl_json):
    """Flag the export for viewers when the measured flash rate is high."""
    try:
        if wflash.assess(edl_json)["over_limit"]:
            return {"contains_flashing": True}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _adopt_landed_original(user_id, project_id, original):
    """A 'pending' original whose bytes are already in storage is adopted now.

    Ticket #60 (12 Nov 2026): a 45-minute, 8.3 GB original's multipart
    finish was answered with errors while storage was still assembling it;
    the object landed seconds later, but the only thing that flips
    `upload_state` is a successful /uploads/original-ready, so every export
    was refused as "still uploading (100% done)" for good. The export now
    asks storage itself. A multipart object does not exist until it is
    assembled, so an upload truly in flight still reads as uploading. The
    adoption is the same verified path original-ready runs (size limit,
    magic bytes, duration drift, deferred shorts).
    """
    if not original or not original.get("storage_key"):
        return False
    try:
        if storage.head_bytes(original["storage_key"]) is None:
            return False
        resp = _original_ready(user_id, project_id,
                               {"asset_id": original["id"]})
    except Exception as e:                       # never worse than before
        print(f"[uploads] project {project_id}: reconciling the pending "
              f"original failed: {type(e).__name__}: {e}", flush=True)
        return False
    status = resp[1] if isinstance(resp, tuple) else 200
    if status == 200:
        record_client_event(user_id, project_id, "upload_original_reconciled",
                            detail={"asset_id": original["id"],
                                    "stage": "export"}, origin="server")
        print(f"[uploads] project {project_id}: original was already in "
              f"storage — adopted at export", flush=True)
    return status == 200


# A page beats every 30-60 s while it sends; a hand-off at most once a minute.
ORIGINAL_SENDING_WINDOW_MIN = 10


def _original_is_sending(cur, project_id):
    """Whether anything sent bytes of this project's uploads lately."""
    cur.execute("""SELECT 1 FROM client_events
                   WHERE project_id = %s
                     AND kind IN ('upload_progress', 'upload_resumed',
                                  'upload_started')
                     AND COALESCE(detail->>'kind', 'original') = 'original'
                     AND created_at > now() - make_interval(mins => %s)
                   LIMIT 1""", (project_id, ORIGINAL_SENDING_WINDOW_MIN))
    return cur.fetchone() is not None


# An export that failed is rendered again when its project is open (#1932).
EXPORT_RESUME_AFTER = timedelta(hours=1)
EXPORT_RESUME_EVERY = timedelta(hours=24)


def _resume_failed_export(cur, user_id, project_id, edl, original):
    """Queue the export the customer asked for again after it failed.

    p6604's v84 failed on 7 and 8 Dec on two renderer faults. Both were fixed
    and live within hours, but nothing rendered the film again: for a week
    the customer opened the project, read "render failed", and on 14 Dec
    deleted it and started over. Analysis and previews already resume when a
    project is open; the export now does too, while its version is still the
    current edit. An hour after the failure and at most once a day, so a
    release has time to land and a lasting fault never loops. Returns the
    new job id, or None."""
    if not edl:
        return None
    cur.execute("""SELECT id, state, payload, updated_at < NOW() - %s AS settled
                   FROM video_jobs
                   WHERE project_id = %s AND type = 'final'
                   ORDER BY id DESC LIMIT 1""",
                (EXPORT_RESUME_AFTER, project_id))
    last = cur.fetchone()
    payload = (last or {}).get("payload") or {}
    if (not last or last["state"] != "failed" or not last["settled"]
            or str(payload.get("edl_version")) != str(edl["version"])):
        return None
    if ((original or {}).get("meta") or {}).get("upload_state") == "pending":
        return None      # the landing upload starts its own export (#1355)
    if _export_edl_error(edl["json"], (original or {}).get("duration_s")):
        return None
    # Two tabs poll at once: decide under the lock _request_final takes.
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (project_id,))
    cur.execute("""SELECT 1 FROM video_jobs
                   WHERE project_id = %s
                     AND (id > %s AND type = 'final'
                          OR type = 'agent_turn'
                             AND state IN ('queued', 'running')
                          OR type = 'final' AND payload ? 'resumes_job'
                             AND created_at > NOW() - %s)
                   LIMIT 1""", (project_id, last["id"], EXPORT_RESUME_EVERY))
    if cur.fetchone():
        return None
    cur.execute("""SELECT 1 FROM assets
                   WHERE project_id = %s AND kind = 'render'
                     AND meta->>'variant' = 'final'
                     AND meta->>'edl_version' = %s LIMIT 1""",
                (project_id, str(edl["version"])))
    if cur.fetchone():
        return None
    job_id = _enqueue(cur, project_id, user_id, "final",
                      {"edl_version": edl["version"],
                       **_flash_flag(edl["json"]),
                       "resumes_job": last["id"]})
    # No client event: export_job_started reads as the customer's own step
    # forward (ops_loop/recovery.py), and nobody has the film yet.
    print(f"[state] project {project_id}: export of v{edl['version']} "
          f"(failed job {last['id']}) resumed as job {job_id}", flush=True)
    return job_id


def _request_final(cur, user_id, project_id, version, render_group=None,
                   reuse_existing=False):
    """One export gate shared by individual and explicit batch requests."""
    p = _project_for_user(cur, project_id, user_id)
    if not p:
        return jsonify({"error": "Project not found"}), 404
    # THE PAYWALL SITS ON EXPORT (owner decision D2): an unsubscribed account
    # watches its free-trial project (First cut and trial edits) in the
    # Studio and subscribes to export or download it. Only the trial project:
    # a lapsed subscriber's earlier projects export exactly as before. The
    # plans reply keeps the export, so checkout returns and starts it.
    admission = (_trial_admission(cur, user_id, project_id, live_only=False)
                 if _subscribe_gate_applies(cur, user_id) else None)
    if admission:
        record_client_event(
            user_id, project_id, "export_blocked",
            detail={"code": "subscription_required", "version": version,
                    "free_trial": True}, origin="server")
        record_client_event(
            user_id, project_id, "free_result_keep_clicked",
            detail={"version": version, "surface": "export"},
            origin="server")
        body = dict(_subscribe_offer_body())
        body["code"] = "subscription_required"
        body["error"] = "Choose a plan to download this video."
        if p.get("chat_session_id"):
            # Q8: the paywall says what the user is about to keep (the free
            # plan's "Upgrade to start editing" read as if nothing had been
            # edited, right after the edit was made)
            value = None
            try:
                cur.execute("SELECT json FROM edls WHERE project_id = %s "
                            "AND version = %s", (project_id, version))
                row = cur.fetchone()
                cur.execute("""SELECT duration_s FROM assets
                               WHERE project_id = %s AND kind = 'original'
                                 AND duration_s IS NOT NULL
                               ORDER BY id DESC LIMIT 1""", (project_id,))
                source = cur.fetchone() or {}
                value = _export_value_line((row or {}).get("json"),
                                           source.get("duration_s"))
            except Exception:  # noqa: BLE001 — the default line stands
                value = None
            body["subscription_message"] = _record_plans_message(
                cur, p["chat_session_id"], "export",
                blocked_prompt={"export_version": int(version),
                                "text": "",
                                "at": datetime.now(timezone.utc).isoformat()},
                content=value or "Your edit is ready to download. Choose a "
                                 "plan and the full-quality export starts "
                                 "right away.")
        return jsonify(body), 402
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (project_id,))
    cur.execute("SELECT version, json FROM edls "
                "WHERE project_id = %s AND version = %s",
                (project_id, version))
    edl_row = cur.fetchone()
    if not edl_row:
        return jsonify({"error": "That EDL version does not exist"}), 400
    cur.execute("""SELECT id FROM video_jobs
                   WHERE project_id = %s AND type = 'agent_turn'
                     AND state IN ('queued','running')
                   ORDER BY id DESC LIMIT 1""", (project_id,))
    active_agent = cur.fetchone()
    if active_agent:
        record_client_event(
            user_id, project_id, "export_blocked",
            detail={"code": "edit_in_progress", "version": version,
                    "agent_job_id": active_agent["id"]}, origin="server")
        return jsonify({
            "error": ("The edit is still being finished. Wait for the "
                      "latest preview before exporting so you do not "
                      "lock in an older, unfinished version."),
            "code": "edit_in_progress",
            "agent_job_id": active_agent["id"],
        }), 409
    cur.execute("""SELECT cm.meta
                   FROM projects p
                   JOIN LATERAL (
                       SELECT meta FROM chat_messages
                       WHERE session_id = p.chat_session_id
                         AND role = 'assistant'
                         AND meta->>'edl_version' = %s
                       ORDER BY id DESC LIMIT 1
                   ) cm ON TRUE
                   WHERE p.id = %s""",
                (str(version), project_id))
    latest_assistant = cur.fetchone() or {}
    assistant_meta = latest_assistant.get("meta") or {}
    # The query selected this exact EDL version. Return its observations to
    # the caller alongside the export so they can review the resulting file.
    notes = assistant_meta.get("quality_findings")
    review = {"quality_findings": notes} if notes else {}
    current_version = _obsolete_failed_render_version(
        cur, project_id, version)
    if current_version is not None:
        record_client_event(
            user_id, project_id, "export_blocked",
            detail={"code": "obsolete_failed_render",
                    "version": version,
                    "latest_version": current_version}, origin="server")
        return jsonify({
            "error": ("That older edit already failed to render, and a "
                      "newer working version is available. Export the "
                      "current version instead."),
            "code": "obsolete_failed_render",
            "latest_version": current_version,
        }), 409
    # THE EXPORT IS THE ONE THING THAT GENUINELY NEEDS THE ORIGINAL.
    # Everything before it runs on the proxy, which is why a proxy-first
    # upload can start editing within seconds. Finals render from the
    # source file at full resolution, so if the background upload has not
    # landed yet, say exactly that and how far along it is — a bare "not
    # ready" on a video the user can see and has already edited reads as a
    # bug rather than as a transfer still in flight.
    original = _active_original(cur, project_id)
    preflight_error = _export_edl_error(
        edl_row["json"], (original or {}).get("duration_s"))
    if preflight_error:
        record_client_event(
            user_id, project_id, "export_blocked",
            detail={"code": "edit_required", "version": version,
                    "reason": "invalid_timeline"}, origin="server")
        return jsonify({
            "error": ("This timeline can't be exported yet: "
                      f"{preflight_error[:300]}. If it has no footage, add "
                      "at least one clip or image before exporting."),
            "code": "edit_required",
            "detail": preflight_error,
        }), 409
    meta = (original or {}).get("meta") or {}
    if (meta.get("upload_state") == "pending"
            and _adopt_landed_original(user_id, project_id, original)):
        meta = {**meta, "upload_state": "ready"}
    if meta.get("upload_state") == "pending":
        pct = int(round(float(meta.get("upload_progress") or 0) * 100))
        sending = _original_is_sending(cur, project_id)
        record_client_event(
            user_id, project_id, "export_blocked",
            detail={"code": "original_uploading", "version": version,
                    "upload_progress": pct, "sending": sending},
            origin="server")
        name = str(meta.get("filename") or "").strip()[:120]
        return jsonify({
            "error": (f"Your original video is still uploading ({pct}% done). "
                      "The full-quality export starts by itself when it "
                      "finishes. Your edit is saved."
                      if sending else
                      f"{pct}% of your original video has arrived and the "
                      "upload has stopped. Select "
                      f"{name or 'the same file'} again: only the rest is "
                      "sent, and the full-quality export then starts by "
                      "itself. Your edit is saved."),
            "code": "original_uploading",
            "sending": sending,
            "filename": name or None,
            "upload_progress": pct}), 409
    cur.execute("""SELECT id, meta FROM assets WHERE project_id=%s AND kind='render'
                   AND meta->>'variant'='final' AND meta->>'edl_version'=%s
                   ORDER BY id DESC LIMIT 1""", (project_id, str(version)))
    existing = cur.fetchone()
    if render_group or reuse_existing:
        if existing and _final_gate(cur, project_id, user_id)(
                existing["id"], existing.get("meta") or {}, version):
            degraded = final_degraded_devices(existing.get("meta"))
            if degraded:
                review["degraded_devices"] = degraded[:6]
            return jsonify(asset_id=existing["id"], reused=True, **review)
    cur.execute("""SELECT id, payload FROM video_jobs
                   WHERE project_id = %s AND type = 'final'
                     AND state IN ('queued','running')""", (project_id,))
    running = cur.fetchone()
    if running:
        if reuse_existing and (running.get("payload") or {}).get("edl_version") == version:
            return jsonify(job_id=running["id"], reused=True, **review)
        record_client_event(
            user_id, project_id, "export_blocked",
            detail={"code": "already_running", "version": version},
            origin="server")
        return jsonify({"error": "A final render is already in progress",
                        "code": "already_running"}), 409
    # A failed final never closes its version for good (#1932). Every
    # renderer-side failure kind (an ffmpeg exit, an unreadable input, a
    # budget) is our code meeting this timeline, and a release can fix it:
    # p6604's v84 was refused here for days after the ffmpeg fault that
    # failed it (sub-frame slivers on rotated 4K) was fixed and live. A
    # timeline that is itself invalid is caught by the preflight above
    # before any render, so Download always renders again.
    # Download is an explicit, user-confirmed durable request. Other work
    # by this account may affect when a worker claims it, but must never
    # refuse it before it reaches the queue: production project 1139 had
    # several physical slices of one logical edit counted as independent
    # capacity and the user's export simply disappeared behind a 429.
    # The same-project final guard above prevents duplicate encodes; queue
    # ordering and worker lanes own actual fleet capacity.
    job_id = _enqueue(cur, project_id, user_id, "final",
                      {"edl_version": version, **({"render_group": render_group} if render_group else {}),
                       **_flash_flag(edl_row["json"])})
    record_client_event(
        user_id, project_id, "export_job_started",
        detail={"job_id": job_id, "version": version}, origin="server")
    return jsonify({"job_id": job_id, **review})


@video_bp.route("/projects/<int:project_id>/render/final", methods=["POST"])
@token_required
def render_final(user_id, project_id):
    """Explicitly user-confirmed: this endpoint IS the confirmation gate.
    The agent can only render previews."""
    data = request.get_json() or {}
    try:
        version = int(data.get("edl_version"))
    except (TypeError, ValueError):
        return jsonify({"error": "edl_version must be an integer"}), 400
    with vdb() as conn:
        return _request_final(conn.cursor(), user_id, project_id, version)


@video_bp.route("/projects/<int:project_id>/shorts/export", methods=["POST"])
@token_required
def export_shorts(user_id, project_id):
    """An explicit Studio batch action using the shared final-export gate."""
    body = request.get_json(silent=True) or {}
    items = body.get("clips") if isinstance(body, dict) else None
    if (not isinstance(items, list) or not 1 <= len(items) <= 30
            or any(not isinstance(i, dict) or type(i.get("project_id")) is not int
                   or type(i.get("edl_version")) is not int
                   or i["edl_version"] < 1 for i in items)
            or len({i["project_id"] for i in items}) != len(items)):
        return jsonify(error="Choose 1–30 distinct shorts with their current edit versions."), 400
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify(error="Project not found"), 404
        # Validate the ENTIRE membership before enqueuing any work.
        for item in items:
            child = _project_for_user(cur, item["project_id"], user_id)
            if not child or child.get("parent_project_id") != project_id:
                return jsonify(error="Every short must belong to this project."), 404
        results = []
        # Stable lock order also makes overlapping batch submissions safe.
        for item in sorted(items, key=lambda i: i["project_id"]):
            cid, version = item["project_id"], item["edl_version"]
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (cid,))
            latest = _latest_edl(cur, cid)
            if not latest or latest["version"] != version:
                results.append(dict(project_id=cid, status=409, code="stale_version",
                                    error="This short changed; review its current version."))
                continue
            response = _request_final(cur, user_id, cid, version,
                                      render_group=f"{project_id}-{cid % 2}")
            response, status = response if isinstance(response, tuple) else (response, 200)
            results.append(dict(project_id=cid, edl_version=version,
                                status=status, **response.get_json()))
    return jsonify(clips=results, max_parallel=2)


@video_bp.route("/projects/<int:project_id>/render/preview", methods=["POST"])
@token_required
def render_preview_endpoint(user_id, project_id):
    """Re-render the preview for an EDL version. Used by the studio to retry a
    preview that failed (or never rendered) without making another edit.

    force=true additionally bypasses the worker's render cache. That is the
    ONLY way out of "the render exists but this browser will not play it":
    without it the worker serves the stored asset straight back and the user
    retries forever against the same unplayable object."""
    data = request.get_json() or {}
    try:
        version = int(data.get("edl_version"))
    except (TypeError, ValueError):
        return jsonify({"error": "edl_version must be an integer"}), 400
    force = bool(data.get("force"))
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""SELECT version, json FROM edls
                       WHERE project_id = %s AND version = %s""",
                    (project_id, version))
        want = cur.fetchone()
        if not want:
            return jsonify({"error": "That EDL version does not exist"}), 400
        if _empty_canvas(want["json"]):
            return jsonify({
                "error": "Add a clip or image to the timeline to see a preview.",
                "code": "empty_timeline",
            }), 409
        latest_version = _obsolete_failed_render_version(
            cur, project_id, version)
        if latest_version is not None:
            return jsonify({
                "error": ("That older version already failed to render, and "
                          "a newer working edit is available. Open the current "
                          "version instead of retrying obsolete media."),
                "code": "obsolete_failed_preview",
                "latest_version": latest_version,
            }), 409
        # STEPPING BACK THROUGH THE HISTORY MUST NOT COST AN ENCODE.
        #
        # The studio renders on demand when a version has no preview of its
        # own, which is every version created by a split — and a split renders
        # the same picture as its parent. force=true is exempt: its entire
        # purpose is fresh bytes for a render this browser will not play.
        if not force:
            twin = _preview_twin(cur, project_id, want["json"],
                                 exclude_version=version)
            if twin is not None:
                cur.execute("""SELECT storage_key, bytes, duration_s, width,
                                      height, fps, meta
                               FROM assets WHERE id = %s""", (twin,))
                src = cur.fetchone()
                meta = dict(src["meta"] or {})
                meta.update({"edl_version": version, "variant": "preview",
                             "reused_from_asset_id":
                                 meta.get("reused_from_asset_id") or twin})
                cur.execute("""INSERT INTO assets (project_id, kind,
                                   storage_key, bytes, duration_s, width,
                                   height, fps, meta)
                               VALUES (%s,'render',%s,%s,%s,%s,%s,%s,%s)
                               RETURNING id""",
                            (project_id, src["storage_key"], src["bytes"],
                             src["duration_s"], src["width"], src["height"],
                             src["fps"], Json(meta)))
                return jsonify({"job_id": None,
                                "reused_preview_asset_id":
                                    cur.fetchone()["id"]})
        # Don't stack a second preview for a version already rendering — EXCEPT
        # for a forced re-render: an in-flight normal job for this version will
        # serve the very asset the user is telling us they cannot play, so
        # joining it would report success and change nothing on their screen.
        if not force:
            cur.execute("""SELECT id FROM video_jobs
                           WHERE project_id = %s AND type = 'preview'
                             AND state IN ('queued','running')
                             AND (payload->>'edl_version')::int = %s""",
                        (project_id, version))
            existing = cur.fetchone()
            if existing:
                return jsonify({"job_id": existing["id"], "already_running": True})
        else:
            # Bound the escape hatch: one forced re-render per version at a
            # time, so a user leaning on Retry can't queue an encode per press.
            cur.execute("""SELECT id FROM video_jobs
                           WHERE project_id = %s AND type = 'preview'
                             AND state IN ('queued','running')
                             AND (payload->>'edl_version')::int = %s
                             AND payload->>'force' = 'true'""",
                        (project_id, version))
            existing = cur.fetchone()
            if existing:
                return jsonify({"job_id": existing["id"], "already_running": True,
                                "forced": True})
            # ...and a DURABLE cap on top of it. The studio also limits itself to
            # 2 escalations per visit, but that counter lives in a ref: a reload
            # resets it, and "reload and hit retry again" is exactly what a user
            # with an unplayable render does. Forced renders skip the render
            # cache by design, so each one is a full re-encode of the ORIGINAL —
            # on a 1-vCPU box with MEDIA_SLOTS=1 an unbounded sequence of them
            # occupies the single global media slot and starves every other
            # customer's preview (the round-19 churn cause, self-inflicted).
            cur.execute("""SELECT COUNT(*) AS n FROM video_jobs
                           WHERE project_id = %s AND type = 'preview'
                             AND (payload->>'edl_version')::int = %s
                             AND payload->>'force' = 'true'
                             AND created_at > NOW() - INTERVAL '1 hour'""",
                        (project_id, version))
            if (cur.fetchone() or {}).get("n", 0) >= MAX_FORCED_RENDERS_PER_HOUR:
                # Honest: re-encoding again genuinely will not help them, and
                # saying so beats silently queueing work that changes nothing.
                return jsonify({
                    "error": "We've already rebuilt this preview a few times and "
                             "it still won't play in this browser. Download the "
                             "edit, or try opening the project in another browser.",
                    "code": "forced_render_limit"}), 429
        if _running_jobs_count(cur, user_id) >= MAX_CONCURRENT_JOBS_PER_USER:
            return jsonify({"error": "You have a few edits still processing — "
                                     "try again in a moment.",
                            "code": "busy_capacity"}), 429
        payload = {"edl_version": version, "source": "user_edit"}
        if force:
            payload["force"] = True
        job_id = _enqueue(cur, project_id, user_id, "preview", payload)
    return jsonify({"job_id": job_id, "forced": force})


# Client-side failures (a <video> that will not decode, a presign that never
# resolves) are invisible to us: media bytes go browser <-> R2 directly, so the
# API sees nothing but a user who says "it's broken". This records them.
# Best-effort by contract — a beacon must NEVER surface an error to the user or
# block the UI it is reporting on.
#
# TWO FAMILIES, and the second one is why the first was not enough:
#   player_*  — playback failures (the round-33 MediaError code-4 saga).
#   upload_*  — a file that never became an asset. 201 of 203 index jobs have
#               ever succeeded, so the drop-off between "signed up" and "has a
#               video" was NEVER server-side; it happened in the browser, where
#               nothing was recorded. A client-side size/duration rejection
#               fires before a project even exists, so those users were
#               indistinguishable from someone who signed up and walked away —
#               65 of 214 accounts sit in that bucket.
CLIENT_EVENT_KINDS = {"export_waiting_resumed", "player_error", "player_error_probe", "player_composition_fallback", "player_composition_ready",
                      "player_recovered", "attach_failed",
                      "upload_started", "upload_rejected", "upload_failed",
                      "upload_deduped",
                      # A picked file reported 0 bytes but its read returned
                      # bytes, and the real-sized copy went up (ticket #12:
                      # some platforms report File.size 0 until read). The
                      # count says whether that class exists for real users.
                      "upload_size_misreported",
                      # A transfer carried on from the parts storage already
                      # held (reload, sleep, dropped network) instead of
                      # starting from zero (/uploads/resume).
                      "upload_resumed", "upload_handed_off", "upload_handoff_landed",
                      # The upload worker was awake after its page went away
                      # and parts were still missing (#401, #1355).
                      "upload_handoff_asked",
                      # A running transfer's heartbeat and the page going away
                      # under one. Without them an upload that stops looks the
                      # same as one still going: 18 of the 23 accounts that
                      # lost an upload left no row at all. ops_loop/intake.py
                      # files every one that falls silent without landing.
                      "upload_progress", "upload_interrupted",
                      # Proxy-first upload: the browser built a 540p proxy and
                      # sent that first. Recorded as its own kind so the split
                      # between the fast path and the legacy whole-file path is
                      # countable — without it, "did the browser transcode
                      # actually work for real users" has no answer.
                      "upload_proxy_first", "upload_proxy_failed", "upload_proxy_skipped",
                      "upload_original_ready",
                      # The direct PUT to storage died in the browser and the
                      # bytes came through our own servers instead (round 61).
                      # A symptom, not a feature: if this starts carrying real
                      # traffic the direct path is broken for a population, and
                      # this count is how that becomes visible.
                      "upload_relayed", "upload_relay_landed",
                      # A multipart complete whose parts list carried a
                      # mistyped ETag, completed from storage's own ETags
                      # (storage.finish_multipart) instead of aborted.
                      "upload_parts_repaired",
                      # Mid-transfer, the measured link was so slow the studio
                      # switched to building + sending a 540p proxy instead of
                      # making the user wait out the original (round 70 — a
                      # 45 MB upload at 48 KB/s took 15.5 minutes and the user
                      # left without typing a word). Carries the measured
                      # bytes/s and the projection that triggered the switch.
                      "upload_slow_rescue",
                      # One row per finished main-video transfer: elapsed, bps,
                      # mode, retry count. The denominator's other half —
                      # upload_started says what was attempted, this says what
                      # the link actually delivered.
                      "upload_transfer", "upload_landed",
                      # Complete edit-to-file funnel. Server-origin rows cover
                      # authoritative render/presign boundaries; client rows
                      # cover the final browser download handoff.
                      "project_ready", "first_prompt_sent",
                      "export_clicked", "export_blocked",
                      "export_job_started", "export_render_done",
                      "download_url_ready", "download_triggered",
                      "download_failed",
                      # The trial wall was SHOWN (round 101): a free account
                      # past its first edited video sent a prompt and got the
                      # cards instead of a turn. Server-recorded on every 402,
                      # so admin can see who met the wall, how many times,
                      # and when — the resend count is intent, not noise.
                      "trial_gate_shown",
                      # Browser-rendered conversion telemetry is distinct from
                      # a server returning 402: the latter cannot prove that a
                      # modal reached the DOM or that a person acted on it.
                      "trial_gate_impression", "trial_gate_dismissed",
                      "trial_gate_plan_selected",
                      # Authoritative no-spend upload wall. Unlike the legacy
                      # trial_* events, this says the original landed but no
                      # index/render/agent work was started.
                      "subscription_upload_locked",
                      "subscription_cards_impression",
                      "subscription_cards_dismissed",
                      "subscription_cards_plan_selected",
                      # Backend-only MCP session tools do not create a
                      # video_jobs row. Store only their tool name when they
                      # refuse/fail so operations can count the otherwise
                      # invisible error surface without retaining arguments.
                      "mcp_error_response", "checkout_stage", "campaign_visit",
                      # After checkout the Studio returned to the project and
                      # the request the wall refused was sent for the user.
                      "blocked_prompt_replayed",
                      # First cut (PLAN.md P2): the automatic first result on
                      # a first upload, its delivery, how much of it was
                      # watched, and the "Keep it" click at the export gate.
                      "free_result_started", "free_result_delivered",
                      "free_result_watched_pct", "free_result_keep_clicked",
                      # A walled upload the browser could not decode got a
                      # proxy-only job on the render box (upload_proxy.py).
                      "upload_server_proxy"}

# The kinds that mean "a user tried to give us a video and we did not take it".
# Surfaced in admin on their own rather than mixed into the rest, because these
# are the ones nobody goes looking for.
UPLOAD_FAILURE_KINDS = ("upload_rejected", "upload_failed")


def _clean_event_detail(detail):
    """Cap what a client can write: this is user-controlled input landing in a
    table an admin will read. Scalars only, bounded count and length. Numbers
    are range-checked rather than trusted — JSON has no integer bound, so a
    bare `{"n": <4000-digit number>}` passed an isinstance(int) check and
    landed in the row at full length, sailing past the 300-char cap that
    exists precisely to stop that.
    """
    if not isinstance(detail, dict):
        return {}
    clean = {}
    for k, v in list(detail.items())[:20]:
        key = str(k)[:40]
        if v is None or isinstance(v, bool):
            clean[key] = v
        elif isinstance(v, (int, float)):
            clean[key] = v if -1e15 < v < 1e15 else str(v)[:300]
        else:
            clean[key] = str(v)[:300]
    return clean


def record_client_event(user_id, project_id, kind, asset_id=None, detail=None,
                        origin="client", db_url=None):
    """Write one forensics row. NEVER raises and never blocks a caller.

    Shared by the two beacon routes and by the server's OWN upload rejections,
    so a failure is recorded whether or not the browser cooperates — a user who
    closes the tab the moment their 4 GB file is refused still leaves a trace.
    `project_id` may be None: the client-side caps fire before ensureProject.
    """
    if kind not in CLIENT_EVENT_KINDS:
        return False
    clean = _clean_event_detail(detail)
    clean["origin"] = origin
    try:
        # Concierge replies run outside Flask's request/app context.
        with (vdb(db_url) if db_url else vdb()) as conn:
            cur = conn.cursor()
            # "Never blocks a caller" must hold even when the CALLER's own
            # open transaction holds a lock this insert needs (the project
            # row's foreign-key check): drop the row after a short wait
            # rather than wait on a transaction that is waiting on us.
            cur.execute(f"SET LOCAL lock_timeout = '{CLIENT_EVENT_LOCK_TIMEOUT_MS}ms'")
            cur.execute("SET LOCAL statement_timeout = '10s'")
            if project_id is not None and \
                    not _project_for_user(cur, project_id, user_id):
                return False
            # Telemetry must never become a write amplifier: these endpoints
            # are cheap to call in a loop from a page the user controls.
            cur.execute("""SELECT COUNT(*) AS n FROM client_events
                           WHERE user_id = %s
                             AND COALESCE(detail->>'origin', 'client') = %s
                             AND created_at > NOW() - INTERVAL '1 hour'""",
                        (int(user_id), str(origin or "client")[:40]))
            cap = (MAX_CLIENT_EVENTS_PER_HOUR
                   if str(origin or "client") == "client"
                   else MAX_SERVER_EVENTS_PER_HOUR)
            if (cur.fetchone() or {}).get("n", 0) >= cap:
                print(f"[client_event] over {cap}/h for user {user_id} "
                      f"({origin}): dropped {kind}", flush=True)
                return False
            # An asset_id from the client is a claim, not a fact. Storing an
            # unverified one lets a forensics row point at another tenant's
            # asset — and this table exists to be TRUSTED during an incident.
            if asset_id is not None and project_id is not None:
                cur.execute("""SELECT 1 FROM assets
                               WHERE id = %s AND project_id = %s""",
                            (asset_id, project_id))
                if not cur.fetchone():
                    # Keep the claim rather than lose it: a render that has
                    # since been pruned as superseded is EXACTLY the kind of
                    # asset a failure beacon is about, and "unverified" is more
                    # useful to an incident than a silent NULL.
                    clean["asset_id_unverified"] = asset_id
                    asset_id = None
            elif asset_id is not None:
                clean["asset_id_unverified"] = asset_id
                asset_id = None
            cur.execute("""INSERT INTO client_events
                               (user_id, project_id, kind, asset_id, detail)
                           VALUES (%s, %s, %s, %s, %s)""",
                        (int(user_id), project_id, kind, asset_id,
                         json.dumps(clean)))
    except Exception as exc:      # never let telemetry break the studio
        print(f"[client_event] dropped ({kind}): {exc}", flush=True)
        return False
    return True


# ------------------------------------------------------------------ #
#  Shorts mode (round 99)                                              #
# ------------------------------------------------------------------ #
# A shorts run is one worker scout job that spawns LOCKED child projects — one
# raw story cut per card. An explicit card action starts that child's fresh
# editor. These routes own the gate, handoff and live chat-card state.

@video_bp.route("/projects/<int:project_id>/shorts", methods=["POST"])
@token_required
def start_shorts(user_id, project_id):
    data = request.get_json() or {}
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        ai_gate = _studio_ai_gate(cur, user_id)
        if ai_gate:
            return ai_gate
        if (p.get("kind") or "edit") == "short":
            return jsonify({"error": "This already is a short — open the "
                                     "project it was cut from to make "
                                     "more."}), 400
        original = _active_original(cur, project_id)
        index_row = original and _index_row(cur, original["sha256"])
        if not index_row:
            return jsonify({"error": "The video is still being analyzed — "
                                     "shorts start the moment that "
                                     "finishes.",
                            "code": "not_indexed"}), 409
        source_duration = float(
            ((index_row.get("json") or {}).get("video") or {})
            .get("duration") or original.get("duration_s") or 0.0)
        if source_duration < 60.0:
            # "SHORTS" is a user goal, not an implementation detail. This
            # source already fits one short, so steer it into the direct
            # editor instead of returning a dead-end 400 or enqueueing the
            # long-video multi-clip planner. The indexer performs the same
            # routing automatically and replays a pending upload-time brief.
            cur.execute("""UPDATE projects
                           SET kind = 'edit',
                               meta = COALESCE(meta, '{}'::jsonb)
                                      || jsonb_build_object(
                                           'direct_short_routed_at', NOW())
                           WHERE id = %s""", (project_id,))
            if p.get("chat_session_id"):
                cur.execute("""INSERT INTO chat_messages
                                      (session_id, role, content, meta)
                               SELECT %s, 'assistant', %s, %s
                               WHERE NOT EXISTS (
                                   SELECT 1 FROM chat_messages
                                   WHERE session_id = %s
                                     AND meta->>'kind' = 'direct_short')""",
                            (p["chat_session_id"],
                             (f"This {source_duration:.0f}-second upload "
                              "already fits one short, so I opened it in "
                              "the Editor instead of failing. Tell me how "
                              "you want this short tightened, reframed or "
                              "styled and I'll edit it directly."),
                             Json({"kind": "direct_short"}),
                             p["chat_session_id"]))
            return jsonify({
                "direct_edit": True,
                "kind": "edit",
                "duration_s": round(source_duration, 1),
            })
        # Shorts come with Pro and Max (feature_gate.py): a trial account
        # or a new Plus subscriber gets the upgrade card, never a run.
        gate_why = _feature_gate_reason(cur, user_id)
        if gate_why:
            card = _feature_card("shorts", gate_why)
            conn.commit()
            _feature_shown(user_id, project_id, card, "shorts_board")
            return jsonify(_feature_upgrade_body(card))
        # Same walls as sending a message: story scouting is model time.
        if _subscribe_gate_applies(cur, user_id):
            record_client_event(user_id, project_id, "trial_gate_shown",
                                detail={"subscribe_offer": True,
                                        "surface": "shorts"},
                                origin="server")
            return jsonify(_subscribe_offer_body()), 402
        if plan_gate.needs_plan(conn, user_id):
            return plan_gate.gate_response(jsonify)
        if not check_and_reserve(conn, user_id, min_credits=1.0):
            info = get_balance(conn, user_id)
            if info.get("payment_failed"):
                msg = (f"{info.get('payment_failed_message')} Your credits "
                       "are on hold until it clears.")
            elif info.get("trial_cap_reached"):
                msg = ("That's the credits included with your free trial — "
                       "keep your plan and the full pool unlocks right "
                       "away.")
            else:
                msg = "You're out of credits for now."
            return jsonify({"error": msg, "code": "out_of_credits"}), 402
        cur.execute("""SELECT id FROM video_jobs
                       WHERE project_id = %s AND type = 'shorts_plan'
                         AND state IN ('queued','running')""", (project_id,))
        if cur.fetchone():
            return jsonify({"error": "Shorts are already being cut for "
                                     "this project.",
                            "code": "shorts_running"}), 409
        # The cap counts the chat turns and shorts plans this plan competes
        # with, never the account's MCP tool calls (an editor's
        # render_preview on another short is not a reason to refuse one).
        if _started_jobs_count(cur, user_id) >= MAX_CONCURRENT_JOBS_PER_USER:
            busy, _first = _busy_jobs_text(cur, user_id,
                                           types=_STARTED_JOB_TYPES)
            return jsonify({"error": "A few chat edits or shorts runs are "
                                     "still processing" + busy + ". Start "
                                     "shorts again when one of them "
                                     "finishes.",
                            "code": "busy_capacity"}), 429
        payload = {"source": "user"}
        try:
            if data.get("count"):
                payload["count"] = max(1, min(int(data["count"]), 12))
        except (TypeError, ValueError):
            pass
        note = str(data.get("style_note") or "").strip()
        if note:
            payload["style_note"] = note[:400]
        job_id = _enqueue(cur, project_id, user_id, "shorts_plan", payload)
    return jsonify({"job_id": job_id})


def _short_editor_boot_prompt(parent, child, clip, style_profile):
    """The explicit Edit-button handoff to a fresh, autonomous child agent.

    Craft lives in worker skills; this message identifies the job and tells
    the agent which playbooks to load. It deliberately contains no effect
    counts, caption preset, B-roll quota, cut rate, or other disguised recipe.
    """
    story = clip.get("story") or {}
    story_text = "\n".join(
        f"- {stage}: {story.get(stage)}"
        for stage in ("setup", "development", "payoff")
        if story.get(stage)) or "- Use the kept transcript to articulate it."
    reference = ""
    if (style_profile or {}).get("reference_asset_id"):
        reference += (
            "\nA real style-reference asset is attached to this child. "
            "Watch and hear it yourself. Transfer useful relationships and "
            "editorial grammar, never preset names or raw feature counts."
        )
    if (style_profile or {}).get("user_note"):
        reference += ("\nThe user's preserved direction: "
                      + str(style_profile["user_note"])[:400])
    return (
        "You are the fresh lead editor for one selected source story. The "
        "parent scout chose this complete story because it is worth "
        "developing; no creative styling has been applied yet.\n\n"
        f"Reel: {child.get('title') or clip.get('title') or 'Untitled'}\n"
        f"Source window: {clip.get('start')}s-{clip.get('end')}s\n"
        f"Opening hook candidate: {clip.get('hook') or 'inspect the footage'}. "
        "Verify it against the footage; it is not evidence of spoken words.\n"
        "Story:\n" + story_text + reference + "\n\n"
        "Before making edits, call read_skill for short-form-direction, "
        "motion-design, cutting, and hooks-retention. Load captions, zooms, "
        "audio, music, transitions, broll-inserts, text-graphics, "
        "reframe-aspect and review when those crafts enter the edit. Watch "
        "and hear the actual reel, inspect the reference when present, then "
        "commit to one look and name the hook and the hero moments — a short "
        "decision, not a written plan. Finish it as a premium reel in the "
        "short-form grammar those skills teach. Follow the preserved user "
        "direction; speech captions require actual speech and must not be "
        "added when excluded. Consider hero moments, eased camera, sparse sound from the "
        "approved library edited to picture (music only if the user asked "
        "for it), a designed frame. Bind every device to a "
        "word, cut or beat of this story. Do not apply a formula and do not "
        "stop after deciding. Use the full editing toolkit, render a "
        "complete preview, review the audiovisual result, revise anything "
        "you would not publish, and finish with an honest handoff. The user's "
        "Edit press authorizes this autonomous edit; ask only when genuinely "
        "blocked by missing authority or a material creative choice you "
        "cannot responsibly infer."
    )[:4000]


@video_bp.route(
    "/projects/<int:project_id>/shorts/<int:child_project_id>/edit",
    methods=["POST"])
@token_required
def start_short_editor(user_id, project_id, child_project_id):
    """Boot exactly one fresh in-house editing agent for one locked reel.

    The parent scout never calls this endpoint. Only the user's explicit card
    action does. MCP has no route to it and edits children directly instead.
    """
    with vdb() as conn:
        cur = conn.cursor()
        ai_gate = _studio_ai_gate(cur, user_id)
        if ai_gate:
            return ai_gate
        gate_why = _feature_gate_reason(cur, user_id)
        if gate_why:
            # Shorts come with Pro and Max (feature_gate.py).
            card = _feature_card("shorts", gate_why)
            conn.commit()
            _feature_shown(user_id, project_id, card, "short_editor")
            return jsonify(_feature_upgrade_body(card))
        parent = _project_for_user(cur, project_id, user_id)
        child = _project_for_user(cur, child_project_id, user_id)
        if not parent or not child \
                or child.get("parent_project_id") != project_id:
            return jsonify({"error": "Short not found on this podcast."}), 404

        shorts_meta = (parent.get("meta") or {}).get("shorts") or {}
        clip = next((row for row in shorts_meta.get("clips") or []
                     if row.get("child_project_id") == child_project_id), None)
        if not clip:
            return jsonify({"error": "This short is no longer on the board."}), 404

        cur.execute("""SELECT id, state, progress, error
                       FROM video_jobs
                       WHERE project_id = %s AND type = 'agent_turn'
                         AND payload->>'shorts_boot' = 'true'
                       ORDER BY id DESC LIMIT 1""", (child_project_id,))
        prior = cur.fetchone()
        if prior and prior["state"] in ("queued", "running"):
            return jsonify({"job_id": prior["id"],
                            "state": prior["state"],
                            "progress": prior["progress"],
                            "duplicate": True})
        if prior and prior["state"] == "done":
            # "Job done" is not the product outcome. Unlock only when that
            # turn advanced the raw seed and produced a complete current
            # preview. A no-op/truncated turn can then be retried from the card.
            latest_done = _latest_edl(cur, child_project_id)
            seed_version = int(clip.get("seed_edl_version")
                               or clip.get("edl_version") or 1)
            live_version = int((latest_done or {}).get("version")
                               or seed_version)
            cur.execute("""SELECT id,
                                  CASE WHEN meta->>'edl_version' ~ '^[0-9]+$'
                                       THEN (meta->>'edl_version')::int
                                       ELSE NULL END AS edl_version
                           FROM assets
                           WHERE project_id = %s AND kind = 'render'
                             AND meta->>'variant' = 'preview'
                           ORDER BY id DESC LIMIT 1""",
                        (child_project_id,))
            done_preview = cur.fetchone()
            ready = bool(
                live_version > seed_version and done_preview
                and done_preview.get("edl_version") is not None
                and int(done_preview["edl_version"]) >= live_version)
            if ready:
                return jsonify({"job_id": prior["id"], "state": "done",
                                "ready": True, "duplicate": True})

        # One writer owns a child EDL. An MCP session is a direct outside
        # editor and must finish before the Studio boots its own fresh agent.
        cur.execute("""SELECT id, type, state FROM video_jobs
                       WHERE project_id = %s
                         AND type IN ('agent_turn', 'mcp_tool')
                         AND state IN ('queued','running')
                       ORDER BY id DESC LIMIT 1""", (child_project_id,))
        busy = cur.fetchone()
        if busy:
            return jsonify({"error": (
                "This reel already has an editor working on it. Let that "
                "session finish before starting another one."),
                "code": "short_editor_busy", "job_id": busy["id"]}), 409

        original = _active_original(cur, child_project_id)
        indexed = bool(original and _index_row(cur, original["sha256"]))
        if not indexed:
            return jsonify({"error": "This reel is still preparing."}), 409
        if _subscribe_gate_applies(cur, user_id):
            record_client_event(user_id, project_id, "trial_gate_shown",
                                detail={"subscribe_offer": True,
                                        "surface": "short_editor",
                                        "child_project_id": child_project_id},
                                origin="server")
            return jsonify(_subscribe_offer_body()), 402
        if plan_gate.needs_plan(conn, user_id):
            return plan_gate.gate_response(jsonify)
        if not check_and_reserve(conn, user_id, min_credits=1.0):
            info = get_balance(conn, user_id)
            return jsonify({
                "error": info.get("payment_failed_message")
                         or "You're out of credits for this edit.",
                "payment_failed": bool(info.get("payment_failed")),
                "trial_cap_reached": bool(info.get("trial_cap_reached")),
                "code": ("payment_failed" if info.get("payment_failed")
                         else "trial_cap_reached"
                         if info.get("trial_cap_reached")
                         else "insufficient_credits")}), 402
        if _running_jobs_count(cur, user_id) >= MAX_CONCURRENT_JOBS_PER_USER:
            return jsonify({"error": "A few edits are still processing. "
                                     "Start this reel when one finishes.",
                            "code": "busy_capacity"}), 429
        if not provider_creds.key("OPENAI_API_KEY"):
            return jsonify({"error": "The editing agent is not configured."}), 503

        prompt = _short_editor_boot_prompt(
            parent, child, clip, shorts_meta.get("style_profile"))
        latest_row = _latest_edl(cur, child_project_id)
        msg_meta = {
            "shorts_boot": True,
            "customer_request": (
                "Edit this selected source story into a finished short with an opening hook.\n"
                + str((shorts_meta.get("style_profile") or {}).get("user_note") or "")[:400]),
            "from_parent": project_id,
            "edl_version": latest_row["version"] if latest_row else None,
        }
        cur.execute("""INSERT INTO chat_messages
                              (session_id, role, content, meta)
                       VALUES (%s, 'user', %s, %s) RETURNING id""",
                    (child["chat_session_id"], prompt, Json(msg_meta)))
        message_id = cur.fetchone()["id"]
        job_id = _enqueue(cur, child_project_id, user_id, "agent_turn", {
            "message_id": message_id,
            "shorts_boot": True,
            "parent_project_id": project_id,
        })
        cur.execute("""UPDATE projects
                       SET meta = COALESCE(meta, '{}'::jsonb)
                                  || jsonb_build_object(
                                       'shorts_editor', %s::jsonb)
                       WHERE id = %s""",
                    (json.dumps({"status": "editing", "job_id": job_id,
                                 "requested_at": time.time(),
                                 "parent_project_id": project_id}),
                     child_project_id))
        _queue_depth_notice(cur, child["chat_session_id"], user_id, job_id)
    record_client_event(user_id, project_id, "short_editor_started",
                        detail={"child_project_id": child_project_id,
                                "job_id": job_id}, origin="server")
    return jsonify({"job_id": job_id, "state": "queued",
                    "child_project_id": child_project_id})


@video_bp.route("/projects/<int:project_id>/shorts", methods=["GET"])
@token_required
def shorts_board(user_id, project_id):
    """Everything chat cards need: scout state and each child's lock/editor/
    current-preview lifecycle (plus legacy final assets for old boards)."""
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        meta = (p.get("meta") or {}).get("shorts") or {}
        cur.execute("""SELECT id, state, progress, error FROM video_jobs
                       WHERE project_id = %s AND type = 'shorts_plan'
                       ORDER BY id DESC LIMIT 1""", (project_id,))
        j = cur.fetchone()
        job = ({"id": j["id"], "state": j["state"],
                "progress": j["progress"], "error": j["error"]}
               if j else None)

        clips = list(meta.get("clips") or [])
        child_ids = [c["child_project_id"] for c in clips
                     if c.get("child_project_id")]
        finals, renders, previews, alive = {}, {}, {}, {}
        editor_jobs, mcp_jobs, latest_versions = {}, {}, {}
        if child_ids:
            # One board poll used to issue seven sequential child queries.
            # That made a forty-card Shorts rail pay seven database round trips
            # every time the UI refreshed even though every lookup is simply
            # "latest row for this child". Indexed lateral probes return the
            # identical snapshot in one request and keep deleted children out.
            cur.execute("""
                SELECT c.id AS project_id, c.title,
                       edl.version AS edl_version,
                       boot.id AS boot_id, boot.state AS boot_state,
                       boot.progress AS boot_progress,
                       boot.error AS boot_error,
                       mcp.id AS mcp_id, mcp.state AS mcp_state,
                       mcp.progress AS mcp_progress,
                       mcp.error AS mcp_error,
                       fin.state AS final_state,
                       fin.progress AS final_progress,
                       fin.error AS final_error,
                       final_render.id AS final_asset_id,
                       final_render.sheet_key AS final_sheet_key,
                       preview.id AS preview_asset_id,
                       preview.sheet_key AS preview_sheet_key,
                       preview.edl_version AS preview_edl_version
                FROM projects c
                LEFT JOIN LATERAL (
                    SELECT version FROM edls
                    WHERE project_id = c.id ORDER BY version DESC LIMIT 1
                ) edl ON TRUE
                LEFT JOIN LATERAL (
                    SELECT id, state, progress, error FROM video_jobs
                    WHERE project_id = c.id AND type = 'agent_turn'
                      AND payload->>'shorts_boot' = 'true'
                    ORDER BY id DESC LIMIT 1
                ) boot ON TRUE
                LEFT JOIN LATERAL (
                    SELECT id, state, progress, error FROM video_jobs
                    WHERE project_id = c.id AND type = 'mcp_tool'
                    ORDER BY id DESC LIMIT 1
                ) mcp ON TRUE
                LEFT JOIN LATERAL (
                    SELECT state, progress, error FROM video_jobs
                    WHERE project_id = c.id AND type = 'final'
                    ORDER BY id DESC LIMIT 1
                ) fin ON TRUE
                LEFT JOIN LATERAL (
                    SELECT id, meta->>'sheet_key' AS sheet_key
                    FROM assets WHERE project_id = c.id AND kind = 'render'
                      AND meta->>'variant' = 'final'
                      AND meta->>'edl_version' = edl.version::text
                    ORDER BY id DESC LIMIT 1
                ) final_render ON TRUE
                LEFT JOIN LATERAL (
                    SELECT id, meta->>'sheet_key' AS sheet_key,
                           CASE WHEN meta->>'edl_version' ~ '^[0-9]+$'
                                THEN (meta->>'edl_version')::int
                                ELSE NULL END AS edl_version
                    FROM assets WHERE project_id = c.id AND kind = 'render'
                      AND meta->>'variant' = 'preview'
                    ORDER BY id DESC LIMIT 1
                ) preview ON TRUE
                WHERE c.id = ANY(%s)
            """, (child_ids,))
            for row in cur.fetchall():
                cid = row["project_id"]
                alive[cid] = row["title"]
                if row.get("edl_version") is not None:
                    latest_versions[cid] = int(row["edl_version"])
                if row.get("boot_id") is not None:
                    editor_jobs[cid] = {
                        "id": row["boot_id"], "state": row["boot_state"],
                        "progress": row["boot_progress"],
                        "error": row["boot_error"]}
                if row.get("mcp_id") is not None:
                    mcp_jobs[cid] = {
                        "id": row["mcp_id"], "state": row["mcp_state"],
                        "progress": row["mcp_progress"],
                        "error": row["mcp_error"]}
                if row.get("final_state") is not None:
                    finals[cid] = {
                        "state": row["final_state"],
                        "progress": row["final_progress"],
                        "error": row["final_error"]}
                if row.get("final_asset_id") is not None:
                    renders[cid] = {
                        "id": row["final_asset_id"],
                        "sheet_key": row["final_sheet_key"]}
                if row.get("preview_asset_id") is not None:
                    previews[cid] = {
                        "id": row["preview_asset_id"],
                        "sheet_key": row["preview_sheet_key"],
                        "edl_version": row["preview_edl_version"]}

        out = []
        for c in clips:
            cid = c.get("child_project_id")
            if cid and cid not in alive:
                continue        # the user deleted that clip's project
            fj = finals.get(cid)
            rend = renders.get(cid) or {}
            preview = previews.get(cid) or {}
            boot = editor_jobs.get(cid)
            mcp = mcp_jobs.get(cid)
            seed_version = int(c.get("seed_edl_version")
                               or c.get("edl_version") or 1)
            live_version = int(latest_versions.get(cid) or seed_version)
            preview_current = bool(
                preview.get("id") and preview.get("edl_version") is not None
                and int(preview["edl_version"]) >= live_version)
            active = next((row for row in (boot, mcp)
                           if row and row["state"] in ("queued", "running")),
                          None)
            direct_ready = live_version > seed_version and preview_current
            legacy_ready = bool(
                not c.get("seed_edl_version") and rend.get("id")
                and fj and fj["state"] == "done")
            if active:
                edit_status = "editing"
                editor = {"job_id": active["id"],
                          "state": active["state"],
                          "progress": active["progress"],
                          "error": active["error"],
                          "source": ("agent" if active is boot else "mcp")}
            elif direct_ready or legacy_ready:
                edit_status = "ready"
                source = ("legacy" if legacy_ready else
                          "agent" if boot and boot["state"] == "done"
                          else "mcp")
                editor = {"job_id": (boot or mcp or {}).get("id"),
                          "state": "done", "progress": 100,
                          "error": None, "source": source}
            elif boot and boot["state"] == "done":
                edit_status = "failed"
                editor = {
                    "job_id": boot["id"], "state": "failed",
                    "progress": boot["progress"], "source": "agent",
                    "error": ("The editor finished without a complete new "
                              "preview. Retry this reel."),
                }
            elif boot and boot["state"] == "failed":
                edit_status = "failed"
                editor = {"job_id": boot["id"], "state": "failed",
                          "progress": boot["progress"],
                          "error": boot["error"], "source": "agent"}
            else:
                edit_status = "locked"
                editor = None
            # The final's result sheet is a grid of REAL frames of the
            # rendered short — exactly the artwork a board card should wear
            # instead of a gray rectangle.
            sheet_url = None
            sheet_key = preview.get("sheet_key") or rend.get("sheet_key")
            if sheet_key:
                try:
                    sheet_url = storage.presign_get(sheet_key)
                except Exception:
                    sheet_url = None
            out.append({
                "order": c.get("order"),
                # The child's live title wins — the user may have renamed it.
                "title": alive.get(cid) or c.get("title"),
                "hook": c.get("hook"), "score": c.get("score"),
                "story": c.get("story"),
                "visual_direction": c.get("visual_direction"),
                "start": c.get("start"), "end": c.get("end"),
                "duration_s": round((c.get("end") or 0)
                                    - (c.get("start") or 0), 1),
                "child_project_id": cid,
                "seed_edl_version": seed_version,
                "edl_version": live_version,
                "edit_status": edit_status,
                "editor": editor,
                "preview_asset_id": preview.get("id"),
                "final": ({"state": fj["state"], "progress": fj["progress"],
                           "error": fj["error"]} if fj else None),
                "final_asset_id": rend.get("id"),
                "sheet_url": sheet_url,
                "final_deferred": bool(c.get("final_deferred")),
            })
        status = meta.get("status")
        if j and j["state"] == "failed" and status not in ("ready", "gated"):
            status = "failed"
        style = meta.get("style_profile") or None
        # The source video rides the SAME rail as the shorts (round 100 —
        # "don't show the original as a separate thing"): one card, clearly
        # badged Original, playable from the parent's newest preview render.
        original = None
        cur.execute("""SELECT a.duration_s,
                              (SELECT id FROM assets pr
                               WHERE pr.project_id = a.project_id
                                 AND pr.kind = 'render'
                                 AND pr.meta->>'variant' = 'preview'
                               ORDER BY pr.id DESC LIMIT 1) AS preview_asset_id
                       FROM assets a
                       WHERE a.project_id = %s AND a.kind = 'original'
                       ORDER BY a.id DESC LIMIT 1""", (project_id,))
        orig_asset = cur.fetchone()
        if orig_asset:
            original = {
                "title": p.get("title"),
                "duration_s": (float(orig_asset.get("duration_s"))
                               if orig_asset.get("duration_s") else None),
                "preview_asset_id": orig_asset.get("preview_asset_id"),
            }
        return jsonify({
            "status": status, "job": job, "clips": out,
            "original": original,
            "reference_asset_id": meta.get("reference_asset_id"),
            "style_notes": ((style or {}).get("vision_notes")
                            or (style or {}).get("note")
                            or (style or {}).get("user_note")),
            "started_at": meta.get("started_at"),
            "finished_at": meta.get("finished_at"),
        })


@video_bp.route("/projects/<int:project_id>/shorts/reference",
                methods=["DELETE"])
@token_required
def remove_shorts_reference(user_id, project_id):
    """The × on the reference chip. Removes the style reference so the next
    run cuts with defaults; the bytes are cleaned up with the project."""
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        cur.execute("""DELETE FROM assets
                       WHERE project_id = %s AND kind = 'video_clip'
                         AND meta->>'role' = 'shorts_reference'
                       RETURNING id""", (project_id,))
        gone = [r["id"] for r in cur.fetchall()]
        return jsonify({"removed": gone})


@video_bp.route("/projects/<int:project_id>/mode", methods=["PATCH"])
@token_required
def set_project_mode(user_id, project_id):
    """The upload screen's FULL EDIT | SHORTS switch. Only meaningful before
    the pipeline has run; mid-run flips are refused rather than half-obeyed."""
    kind = ((request.get_json() or {}).get("kind") or "").strip()
    if kind not in ("edit", "shorts"):
        return jsonify({"error": "kind must be 'edit' or 'shorts'"}), 400
    with vdb() as conn:
        cur = conn.cursor()
        p = _project_for_user(cur, project_id, user_id)
        if not p:
            return jsonify({"error": "Project not found"}), 404
        if (p.get("kind") or "edit") == "short":
            return jsonify({"error": "A generated short keeps its kind"}), 400
        if kind == "shorts":
            # Shorts come with Pro and Max (feature_gate.py): the SHORTS mode
            # of a trial account or a new Plus subscriber stays an edit and
            # the Studio shows the upgrade card.
            gate_why = _feature_gate_reason(cur, user_id)
            if gate_why:
                card = _feature_card("shorts", gate_why)
                conn.commit()
                _feature_shown(user_id, project_id, card, "shorts_mode")
                return jsonify(_feature_upgrade_body(
                    card, kind=(p.get("kind") or "edit")))
        cur.execute("""SELECT 1 FROM video_jobs
                       WHERE project_id = %s AND type = 'shorts_plan'
                         AND state IN ('queued','running')""", (project_id,))
        if cur.fetchone():
            return jsonify({"error": "Shorts are being cut right now — the "
                                     "mode can't change mid-run."}), 409
        cur.execute("UPDATE projects SET kind = %s WHERE id = %s",
                    (kind, project_id))
    return jsonify({"ok": True, "kind": kind})


@video_bp.route("/projects/<int:project_id>/client-event", methods=["POST"])
@token_required
def client_event(user_id, project_id):
    kind, asset_id, detail = _event_request_args(request.get_json(silent=True)
                                                 or {})
    if kind not in CLIENT_EVENT_KINDS:
        return jsonify({"ok": True, "ignored": True})
    stored = record_client_event(user_id, project_id, kind, asset_id, detail)
    out = {"ok": True, "stored": stored}
    if kind == "player_error" and asset_id is not None:
        proxy_job = _server_proxy_for_player_error(user_id, project_id,
                                                   asset_id, detail)
        if proxy_job:
            out["proxy_job_id"] = proxy_job
    return jsonify(out)


def _server_proxy_for_player_error(user_id, project_id, asset_id, detail):
    """A walled upload the browser cannot decode gets a playable copy built
    on the render box (upload_proxy.py). Returns the job id or None; never
    raises (the beacon's answer must not depend on it)."""
    try:
        asset_id = int(asset_id)
    except (TypeError, ValueError):
        return None
    try:
        import upload_proxy
        with vdb() as conn:
            cur = conn.cursor()
            if not _project_for_user(cur, project_id, user_id):
                return None
            cur.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE",
                        (project_id,))
            gated = (_subscribe_gate_applies(cur, user_id)
                     and not _trial_admission(cur, user_id, project_id))
            job_id, reason = upload_proxy.maybe_enqueue(
                cur, user_id, project_id, asset_id, detail, gated, _enqueue)
        if job_id:
            print(f"[upload_proxy] project {project_id}: asset {asset_id} "
                  f"undecodable in the browser; proxy job {job_id} queued "
                  "for the render box", flush=True)
            record_client_event(user_id, project_id, "upload_server_proxy",
                                asset_id, {"job_id": job_id},
                                origin="server")
        return job_id
    except Exception as exc:                                # pragma: no cover
        print(f"[upload_proxy] not queued for project {project_id}: {exc}",
              flush=True)
        return None


@video_bp.route("/client-event", methods=["POST"])
@token_required
def client_event_no_project(user_id):
    """The same beacon for failures that happen BEFORE a project exists.

    The studio validates size, type and duration before it calls
    ensureProject — deliberately, so a refused file never strands an empty
    project. That ordering is also why the most important failure we have was
    the one we could not record: there was no project to hang it on.
    """
    kind, _asset_id, detail = _event_request_args(request.get_json(silent=True)
                                                  or {})
    if kind not in CLIENT_EVENT_KINDS:
        return jsonify({"ok": True, "ignored": True})
    stored = record_client_event(user_id, None, kind, None, detail)
    return jsonify({"ok": True, "stored": stored})


# ------------------------------------------------------------------ #
#  Assets                                                              #
# ------------------------------------------------------------------ #

# Mirrors worker/filmstrip.TIMELINE_MEDIA_VERSION — a worker test asserts they
# match. Unlike OUTRO_VERSION this gate never WITHHOLDS anything: a strip built
# by an older worker keeps serving its frames while the richer one is built.
# That is the round-53 lesson applied before it could bite again — a version
# gate that hides finished work until some other service catches up is how
# Download became a platform-wide no-op.
TIMELINE_MEDIA_VERSION = 3

# Builds this route will ever run for ONE asset set. Any gate that asks for a
# rebuild must be able to give up: if a worker somehow never writes the stamp,
# the alternative is a job enqueued on every project open forever. Counting per
# SIG rather than per project is what keeps that safety valve from also
# blocking the legitimate case — a user who adds a tenth clip has a genuinely
# new asset set and gets a genuinely new build, however many came before.
#
# ROUND 61 — and the budget is per (asset set, BUILDER VERSION).
#
# It used to be per asset set alone, which quietly made a builder bug
# permanent. Project 246's asset set spent both of its builds on a worker that
# OOM-killed itself decoding a 4K clip; after the fix shipped, the two corpses
# would still have said "already tried twice" and that timeline would have
# stayed grey forever. Two failures are evidence about the CODE that failed,
# not about the footage — so a new TIMELINE_MEDIA_VERSION is a new budget, and
# bumping it is how a fix to this job reaches the projects it was written for.
MAX_FILMSTRIP_BUILDS_PER_SIG = 2

# Asset kinds that can appear as a block on the timeline.
_TIMELINE_ASSET_KINDS = ("video_clip", "image_ref", "music", "audio")


def _timeline_media_sig(cur, project_id):
    """A fingerprint of everything the timeline could need artwork for.

    Computed HERE and handed to the worker, which echoes it back untouched —
    so the value the gate compares against is the value the gate itself
    produced. A worker that recomputed it could disagree by one asset forever,
    and each disagreement would be a rebuild.
    """
    cur.execute("""SELECT storage_key FROM assets
                   WHERE project_id = %s AND kind = ANY(%s)
                   ORDER BY storage_key""",
                (project_id, list(_TIMELINE_ASSET_KINDS)))
    keys = [r["storage_key"] for r in cur.fetchall() if r.get("storage_key")]
    # Bundled library tracks are not assets; the only record that one is on
    # this timeline is the live EDL.
    cur.execute("""SELECT COALESCE(json -> 'music', '[]'::jsonb) AS m
                   FROM edls WHERE project_id = %s
                   ORDER BY version DESC LIMIT 1""", (project_id,))
    row = cur.fetchone()
    for item in (row and row["m"]) or []:
        k = (item or {}).get("storage_key")
        if k:
            keys.append(k)
    import hashlib
    return hashlib.sha1("\n".join(sorted(set(keys)))
                        .encode("utf-8")).hexdigest()[:16]


def _presigned_timeline_media(res):
    """Turn a filmstrip job result into what the studio draws from.

    Sheets become URLs; waveforms are already inline (see worker/filmstrip.py
    — an envelope is smaller than the presigned URL that would fetch it).
    """
    out = dict(res)
    key = out.pop("key", None)
    out.pop("sig", None)
    out["url"] = storage.presign_get(key) if key else None
    assets = {}
    for ref, a in (out.get("assets") or {}).items():
        a = dict(a)
        akey = a.pop("key", None)
        if akey:
            a["url"] = storage.presign_get(akey)
        assets[ref] = a
    out["assets"] = assets
    return out


@video_bp.route("/projects/<int:project_id>/filmstrip", methods=["GET"])
@token_required
def filmstrip(user_id, project_id):
    """Everything the studio timeline draws itself from: the sprite sheet of
    frames, the audio envelopes, and the per-asset artwork.

    Poll-shaped on purpose, and the shape is the whole design: the FIRST call
    for a video enqueues a worker job and answers `building`; every call after
    it answers `ready` from a finished job row, with no work done at all. The
    studio asks on every project open, so the common path has to be a single
    indexed SELECT.

    Every failure mode answers 200 with available=false and a reason. This is
    decoration: the timeline it decorates has drawn perfectly good blocks since
    round 5, and a 500 here would take the whole panel down (its
    SectionBoundary catches a crash, not a rejected fetch) over thumbnails.
    That includes the case where migration 011 has not been applied yet — the
    enqueue raises, and the answer is "not available", not an error page.
    """
    if not storage.is_configured():
        return jsonify({"available": False,
                        "reason": "storage is not configured"})
    with vdb() as conn:
        cur = conn.cursor()
        if not _project_for_user(cur, project_id, user_id):
            return jsonify({"error": "Project not found"}), 404
        try:
            want_sig = _timeline_media_sig(cur, project_id)
        except Exception:
            want_sig = None
        cur.execute("""SELECT result FROM video_jobs
                       WHERE project_id = %s AND type = 'filmstrip'
                         AND state = 'done'
                       ORDER BY id DESC LIMIT 1""", (project_id,))
        done = cur.fetchone()
        payload = None
        if done and (done.get("result") or {}).get("available"):
            res = dict(done["result"])
            # A replaced upload keeps the project and its EDL but is a
            # different video, so a strip built from the old one would draw the
            # WRONG frames under the user's cuts. The key carries the source
            # sha; when it no longer matches, fall through and rebuild.
            cur.execute("""SELECT sha256, duration_s FROM assets
                           WHERE project_id = %s AND kind = 'original'
                           ORDER BY id DESC LIMIT 1""", (project_id,))
            src = cur.fetchone() or {}
            stale = bool(src.get("sha256")) and \
                (src["sha256"] or "")[:16] not in (res.get("key") or "")
            if res.get("key") and not stale:
                payload = {"available": True, "state": "ready",
                           "expires_in": storage.PRESIGN_GET_EXPIRY,
                           **_presigned_timeline_media(res)}
                # Fresh enough to draw, but built before the waveforms existed
                # or before the newest asset landed? Ask for ONE rebuild and
                # serve what we have in the same breath.
                fresh = (res.get("tm_v") == TIMELINE_MEDIA_VERSION
                         and (want_sig is None or res.get("sig") == want_sig))
                if fresh:
                    return jsonify(payload)

        # same_sig counts only this BUILDER's attempts at this asset set. A job
        # from before the current TIMELINE_MEDIA_VERSION carries a different
        # stamp (or none at all) and does not spend the budget — see the comment
        # on MAX_FILMSTRIP_BUILDS_PER_SIG.
        cur.execute("""SELECT COUNT(*) FILTER (
                                  WHERE state IN ('queued','running')) AS live,
                              COUNT(*) FILTER (
                                  WHERE payload ->> 'sig'
                                        IS NOT DISTINCT FROM %s
                                    AND payload ->> 'tm_v' = %s) AS same_sig
                       FROM video_jobs
                       WHERE project_id = %s AND type = 'filmstrip'""",
                    (want_sig, str(TIMELINE_MEDIA_VERSION), project_id))
        counts = cur.fetchone() or {"live": 0, "same_sig": 0}
        if counts["live"]:
            return jsonify(dict(payload, rebuilding=True) if payload
                           else {"available": False, "state": "building"})
        if counts["same_sig"] >= MAX_FILMSTRIP_BUILDS_PER_SIG:
            # Out of budget for this exact asset set. Serving the older
            # artwork beats serving nothing, and beats asking forever.
            return jsonify(payload or {"available": False,
                                       "state": "unavailable"})
        cur.execute("""SELECT id FROM assets
                       WHERE project_id = %s AND kind IN ('proxy','original')
                       LIMIT 1""", (project_id,))
        if not cur.fetchone():
            return jsonify(payload or {"available": False,
                                       "state": "no_video"})
        # The retention sweep removed the source: a build could only fail.
        # Artwork made before the sweep is still served.
        if _media_purged(_active_original(cur, project_id)):
            return jsonify(payload or {"available": False,
                                       "state": "media_removed"})
        try:
            cur.execute("""INSERT INTO video_jobs
                             (project_id, user_id, type, state, payload)
                           VALUES (%s, %s, 'filmstrip', 'queued', %s)
                           RETURNING id""",
                        (project_id, int(user_id),
                         Json({"sig": want_sig,
                               "tm_v": str(TIMELINE_MEDIA_VERSION),
                               "execution_policy": (
                                   os.getenv("EXECUTION_POLICY_MODE", "legacy")
                                   if os.getenv("EXECUTION_POLICY_MODE", "legacy")
                                   in {"legacy", "redesign"} else "legacy")})))
            cur.fetchone()
            conn.commit()
        except Exception as e:
            conn.rollback()
            current_app.logger.warning(
                "filmstrip enqueue failed for project %s: %s "
                "(is migration 011 applied?)", project_id, e)
            return jsonify(payload or {"available": False,
                                       "state": "unavailable"})
    # `rebuilding` keeps the studio polling on a project that ALREADY has
    # artwork: without it the client stops the moment available=true and the
    # richer artwork it just asked for would not appear until the next open.
    return jsonify(dict(payload, rebuilding=True) if payload
                   else {"available": False, "state": "building"})


def _playable_key(asset):
    """Where this asset's bytes are now. A video recognised as one the account
    already landed has its own object only once its index copied it (P0 #401,
    14 Dec 2026: an account on the wall has no index, and its player waited
    forever); until then the earlier upload is the same file."""
    meta = asset.get("meta") or {}
    if meta.get("upload_state") == "pending" and meta.get("dedup_src"):
        return meta["dedup_src"]
    return asset["storage_key"]


@video_bp.route("/assets/<int:asset_id>/url", methods=["GET"])
@token_required
def asset_url(user_id, asset_id):
    if not storage.is_configured():
        return jsonify({"error": "Video storage is not configured yet"}), 503
    download = request.args.get("download") == "1"
    with vdb() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT a.* FROM assets a
                       JOIN projects p ON p.id = a.project_id
                       WHERE a.id = %s AND p.user_id = %s""",
                    (asset_id, int(user_id)))
        a = cur.fetchone()
        if not a:
            return jsonify({"error": "Asset not found"}), 404
    if _is_purged(a):
        # The retention sweep deleted the file; a presigned link would only
        # be a dead link. Say what happened instead.
        return jsonify({"error": _purged_message(a),
                        "code": "media_purged"}), 410
    name = None
    if download:
        meta = a.get("meta") or {}
        name = meta.get("filename") or f"valmera_{a['kind']}_{a['id']}.mp4"
    if request.args.get("relay") == "1" and not download:
        # The device could not reach the storage host (the player's direct
        # fetch threw and every re-presign failed the same way) but it does
        # reach us: hand it a same-API address that streams the same bytes.
        return jsonify({
            "relay_path": (f"/assets/{asset_id}/stream?t="
                           f"{_stream_token(user_id, asset_id)}"),
            "expires_in": STREAM_TOKEN_TTL_S})
    url = storage.presign_get(_playable_key(a), download_name=name)
    if download:
        record_client_event(
            user_id, a["project_id"], "download_url_ready", asset_id=asset_id,
            detail={"asset_kind": a["kind"]}, origin="server")
    return jsonify({"url": url, "expires_in": storage.PRESIGN_GET_EXPIRY})


# ------------------------------------------------------------------ #
#  Playback relay (P0 #43)                                            #
# ------------------------------------------------------------------ #
# Some customers' networks cannot reach the storage host at all: the 15 Nov
# Android phone's direct upload sent 0 bytes (the upload relay carried it) and
# its player then failed with MediaError 4 on the original and on the proxy,
# while its probe fetch threw a TypeError. Re-presigning only produced another
# address on the same unreachable host. The player's last retry now streams
# through this API, which that device already reaches.
#
# A <video> cannot send an Authorization header, so the address carries a
# short-lived token bound to one asset and one user. Each response is capped
# at STREAM_CHUNK_BYTES: this service runs sync workers, so one open-ended
# GET must never hold a worker for a whole film; the browser asks for the
# next range itself, as it does from any server that caps ranges.
STREAM_TOKEN_TTL_S = int(os.getenv("STREAM_TOKEN_TTL_S", "21600"))
STREAM_CHUNK_BYTES = int(os.getenv("STREAM_CHUNK_BYTES", str(4 * 1024 * 1024)))
_STREAM_READ_BYTES = 256 * 1024


def _stream_token(user_id, asset_id, now=None):
    now = int(now if now is not None else time.time())
    return jwt.encode({"sub": str(user_id), "aid": int(asset_id),
                       "typ": "asset_stream", "iat": now,
                       "exp": now + STREAM_TOKEN_TTL_S},
                      current_app.config["SECRET_KEY"], algorithm="HS256")


def _stream_claims(token, asset_id):
    try:
        data = jwt.decode(token or "", current_app.config["SECRET_KEY"],
                          algorithms=["HS256"])
    except Exception:  # noqa: BLE001 — expired, forged or missing
        return None
    if data.get("typ") != "asset_stream":
        return None
    try:
        if int(data.get("aid")) != int(asset_id):
            return None
    except (TypeError, ValueError):
        return None
    return data


def _byte_range(header):
    """(first, last-or-None, suffix-or-None) from a Range header; (0, None,
    None) when there is none or it is not a single byte range."""
    value = (header or "").strip()
    if not value.startswith("bytes=") or "," in value:
        return 0, None, None
    first, _, last = value[len("bytes="):].partition("-")
    try:
        if first == "":
            return None, None, int(last)
        return int(first), (int(last) if last else None), None
    except ValueError:
        return 0, None, None


@video_bp.route("/assets/<int:asset_id>/stream", methods=["GET"])
def asset_stream(asset_id):
    claims = _stream_claims(request.args.get("t"), asset_id)
    if not claims:
        return jsonify({"error": "This playback link has expired"}), 401
    if not storage.is_configured():
        return jsonify({"error": "Video storage is not configured yet"}), 503
    with vdb() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT a.* FROM assets a
                       JOIN projects p ON p.id = a.project_id
                       WHERE a.id = %s AND p.user_id = %s""",
                    (asset_id, int(claims["sub"])))
        a = cur.fetchone()
    if not a:
        return jsonify({"error": "Asset not found"}), 404
    if _is_purged(a):
        return jsonify({"error": _purged_message(a),
                        "code": "media_purged"}), 410
    first, last, suffix = _byte_range(request.headers.get("Range"))
    if suffix is not None:
        total = a.get("bytes") or storage.head_bytes(_playable_key(a))
        if not total:
            return jsonify({"error": "Could not read the video"}), 502
        first, last = max(0, int(total) - suffix), int(total) - 1
    cap = first + STREAM_CHUNK_BYTES - 1
    last = cap if last is None else min(last, cap)
    if last < first:
        return Response(status=416, headers={"Accept-Ranges": "bytes"})
    got = storage.open_range(_playable_key(a), first, last)
    if got is None:
        return jsonify({"error": "Could not read the video"}), 502
    if got.get("unsatisfiable"):
        headers = {"Accept-Ranges": "bytes"}
        if got.get("total"):
            headers["Content-Range"] = f"bytes */{got['total']}"
        return Response(status=416, headers=headers)
    body = got["body"]

    def chunks():
        try:
            while True:
                data = body.read(_STREAM_READ_BYTES)
                if not data:
                    break
                yield data
        finally:
            try:
                body.close()
            except Exception:  # noqa: BLE001
                pass

    total = got["total"] if got["total"] is not None else "*"
    return Response(chunks(), status=206, headers={
        "Content-Type": got["content_type"] or "video/mp4",
        "Content-Length": str(got["end"] - got["start"] + 1),
        "Content-Range": f"bytes {got['start']}-{got['end']}/{total}",
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=3600",
    })


# ------------------------------------------------------------------ #
#  Health cockpit instrumentation (strategy 1025 §4.6)                #
# ------------------------------------------------------------------ #
# Kept at the end of the module so the gate and the event list above stay
# exactly as other changes leave them.
CLIENT_EVENT_KINDS.update({
    # The Studio refused an MCP-only plan (403 mcp_only). Server-recorded:
    # until now these refusals were invisible, so a wrong-plan buyer looked
    # like someone who simply never tried.
    "mcp_only_refused",
    # An AI app was handed the download link of a finished export
    # (MCP download_url kind=final): the MCP twin of download_triggered.
    "mcp_export_delivered",
    # An AI app asked for the automatic First cut (MCP make_first_cut).
    "mcp_first_cut_started",
    # The optional "what didn't work?" answer on /cancel.
    "cancel_feedback",
    # The upgrade card for Shorts / Website demos (feature_gate.py): the
    # Studio's tile press (client) and every server refusal (server).
    "feature_upgrade_shown",
})

_studio_ai_gate_unrecorded = _studio_ai_gate


def _studio_ai_gate(cur, user_id):
    """_studio_ai_gate, plus one mcp_only_refused event per refusal."""
    refused = _studio_ai_gate_unrecorded(cur, user_id)
    if refused is not None:
        record_client_event(user_id, None, "mcp_only_refused",
                            detail={"surface": "studio"}, origin="server")
    return refused

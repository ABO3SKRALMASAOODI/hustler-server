"""Worker configuration — everything comes from env so the service can be
re-pointed (different LLM provider, GPU whisper box, other bucket) with zero
code changes."""

import math
import os

DATABASE_URL = os.getenv("DATABASE_URL", "")

# Object storage (S3-compatible; default deployment target is Cloudflare R2)
S3_ENDPOINT = os.getenv("S3_ENDPOINT", "")
S3_ACCESS_KEY_ID = os.getenv("S3_ACCESS_KEY_ID", "")
S3_SECRET_ACCESS_KEY = os.getenv("S3_SECRET_ACCESS_KEY", "")
S3_BUCKET = os.getenv("S3_BUCKET", "")
S3_REGION = os.getenv("S3_REGION", "auto")

# LLM — OpenAI-compatible only. Default: OpenAI GPT-6 Luna
# (api.openai.com), the owner's chosen agent model since Jul 31 2026 (round
# 67). The whole stack (agent tool-calling, vision, concierge) is
# OpenAI-compatible, so pointing OPENAI_BASE_URL + OPENAI_API_KEY at any
# compatible provider is all that's needed. To run Luna you ONLY set
# OPENAI_API_KEY (an OpenAI key); the defaults below already select it.
# (For the previous stack: OPENAI_BASE_URL=https://api.deepseek.com +
# AGENT_MODEL=deepseek-v4-pro, or https://api.x.ai/v1 + grok-4.5.)
#
# LUNA TAKES IMAGES ("text, image" input modalities per OpenAI's model page,
# checked Jul 31 2026) — which is what makes the round-67 direct-sight
# look_at possible: frames go straight into the AGENT's own context instead
# of through a separate vision model. AGENT_MULTIMODAL below gates that path;
# a deployment pointed back at DeepSeek must set it to 0 (or eat one latched
# 400 — the runtime downgrade catches it either way, see llm.mark_agent_blind).
# Model id: use the exact "gpt-6-luna" — unqualified family aliases route to
# Sol, a different (pricier) model.
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
# The environment's value. config.OPENAI_API_KEY itself is read live (see
# __getattr__ at the end of this file): the sealed row outranks this.
_OPENAI_ENV_KEY = os.getenv("OPENAI_API_KEY", "")
# Dedicated ASR validates uncertain transcript words before they become the
# most prominent caption. Independent of subjective AUDIO_REVIEW_ENABLED.
TRANSCRIPT_VERIFY_ENABLED = os.getenv("TRANSCRIPT_VERIFY_ENABLED", "1") == "1"
AGENT_MODEL = os.getenv("AGENT_MODEL", "gpt-6-luna")
if AGENT_MODEL == "gpt-5.6-luna":
    AGENT_MODEL = "gpt-6-luna"  # migrate the former deployed default too
# Whether AGENT_MODEL accepts image content parts. Default 1 (Luna does).
# When on, look_at / look_at_asset hand captured frames DIRECTLY to the
# editing agent — its own eyes — instead of asking the separate VISION_*
# provider to describe them second-hand.
AGENT_MULTIMODAL = os.getenv("AGENT_MULTIMODAL", "1") == "1"
# Bounded subjective audio review is deliberately a separate lane.  The
# editing model keeps its strong tool/vision context; an audio-capable model
# hears only the small candidate or rendered-mix excerpts it is asked to
# assess, then returns text evidence to the editor. Paid listening is disabled
# by default (owner request); a configured shared key must not opt into it.
# Deterministic waveform/QC measurements remain available without this lane.
AUDIO_REVIEW_ENABLED = os.getenv("AUDIO_REVIEW_ENABLED", "0") == "1"
AUDIO_REVIEW_BASE_URL = os.getenv(
    "AUDIO_REVIEW_BASE_URL", "https://api.openai.com/v1").strip()
AUDIO_REVIEW_MODEL = os.getenv(
    "AUDIO_REVIEW_MODEL", "gpt-audio-1.5").strip()
AUDIO_REVIEW_API_KEY = (
    os.getenv("AUDIO_REVIEW_API_KEY", "").strip()
    or (_OPENAI_ENV_KEY if AUDIO_REVIEW_BASE_URL == OPENAI_BASE_URL else ""))
AUDIO_REVIEW_TIMEOUT_S = float(os.getenv("AUDIO_REVIEW_TIMEOUT_S", "45"))
LLM_TIMEOUT_S = float(os.getenv("LLM_TIMEOUT_S", "90"))

# THE NUMBER THAT TURNS A FIVE-SECOND WAIT INTO A DEAD TURN (round 80).
#
# The OpenAI SDK retries 429 and 5xx itself, honouring the provider's own
# `retry-after` header — this is how many times. At 1, a single rate-limit
# blip ends the turn: MAX_ATTEMPTS_AGENT is 1 (an agent turn is deliberately
# not re-run by the job lane, because half an edit has already been written),
# so the SDK's retries are the ONLY retries an agent turn ever gets.
#
# What that cost, on Aug 1-2 2026: four agent turns died on a 429 whose body
# read `Limit 200000, Used 191911, Requested 25416. Please try again in
# 5.198s.` The provider named the wait, in seconds, in the error — and we
# turned it into "I'm being rate-limited by the model right now" in the user's
# chat. One customer asked three times for an edit to a 31-minute football
# match and was refused three times in eleven minutes; he did not come back.
# Nothing was wrong with the account: a token-per-minute ceiling is a function
# of the org's usage TIER, not its balance, and a single agent turn on long
# footage re-sends a growing 37k->73k-token context every few seconds, so ONE
# turn can exceed a 200k TPM ceiling entirely on its own.
#
# 5 retries with the SDK's exponential backoff rides out a burst of roughly a
# minute, which is the shape of a TPM window. It cannot mask a real outage
# (those fail every attempt and still surface) and it costs nothing when the
# provider is healthy — a retry only happens after a refusal.
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "5"))

# Image generation runs on its OWN provider, independent of AGENT_MODEL.
# DeepSeek publishes no image-generation model (its lineup is v4-pro/v4-flash
# chat only), so when the agent moved to DeepSeek (Jul 26 2026) inheriting its
# base URL here would have failed every single generate_image call — the exact
# silent failure that already cost two multi-week outages (see MODEL ID HISTORY
# below). An unauthenticated probe of api.deepseek.com/images/generations
# returns 401 rather than 404, so their gateway auth-checks before routing:
# you cannot tell from the outside whether the route exists, and there is no
# model id to send it either way. Images therefore keep their own base URL+key:
#   IMAGE_BASE_URL  defaults to xAI, which does have the endpoint.
#   IMAGE_API_KEY   inherits OPENAI_API_KEY only when the two providers are the
#                   SAME. Cross-provider, it must be set explicitly — and until
#                   it is, image_available() is False, so generate_image is
#                   hidden from the model and its prompt paragraph is stripped
#                   (the honest-off contract). An unset key turns the capability
#                   OFF; it never turns it into a 404 the user reads as "the
#                   agent is broken".
# Two backends are supported and auto-detected from IMAGE_BASE_URL
# (see worker/llm.image_provider):
#   * OpenAI-compatible /images/generations (xAI Grok, default) — text-to-image
#     ONLY; it cannot restyle/edit an existing frame or image.
#   * DashScope native multimodal-generation — text-to-image AND frame/image
#     restyling (set OPENAI_BASE_URL back to dashscope, or IMAGE_API_URL).
# Empty IMAGE_GEN_MODEL disables the generate_image tool everywhere gracefully,
# same contract as VISION_MODEL.
# MODEL ID HISTORY — image gen has 404'd on xAI TWICE now, silently, for weeks:
#   grok-2-image        -> never a valid xAI id (404 "not-found"), Jul 17-21 2026
#   grok-2-image-1212   -> valid once, DEPRECATED 2026-02-24; the round-33 "fix"
#                          swapped one 404 for another and was never live-checked
#   grok-imagine-image* -> the Grok Imagine family that replaced it (Jan 2026).
# *WHICH id: the live 404 body said "use grok-imagine-image", but xAI's official
# docs (docs.x.ai/developers/model-capabilities/images/generation, checked Jul 24
# 2026) use grok-imagine-image-QUALITY in EVERY code sample for /v1/images/
# generations — the bare name is ambiguous/contested. We use the id the docs
# actually call, to avoid a third silent 404. (grok-imagine-image-pro was
# retired 2026-05-15.) Price below tracks the -quality tier (~$0.055/image).
# Every attempt is logged to llm_calls (purpose 'image_gen') with the model and
# the error, so `SELECT model, count(*) FILTER (WHERE response->>'error' IS NOT
# NULL), count(*) FROM llm_calls WHERE purpose='image_gen' GROUP BY 1` tells you
# in one query whether the id is live. RUN IT after deploy — a wrong id here is
# invisible in the UI (the agent just says it couldn't make an image). If it
# still 404s, the error body names the id xAI wants; set IMAGE_GEN_MODEL to it
# on the worker (no redeploy) and sync IMAGE_PRICE_USD to its real price.
IMAGE_GEN_MODEL = os.getenv("IMAGE_GEN_MODEL", "grok-imagine-image-quality")
# Frame/image restyling model — only used by the DashScope backend. Empty on
# the OpenAI/xAI backend (which has no image-edit endpoint).
IMAGE_EDIT_MODEL = os.getenv("IMAGE_EDIT_MODEL", "")
IMAGE_API_URL = os.getenv("IMAGE_API_URL", "")
IMAGE_TIMEOUT_S = float(os.getenv("IMAGE_TIMEOUT_S", "150"))
# The image provider's own endpoint + key (see the block comment above).
IMAGE_BASE_URL = os.getenv("IMAGE_BASE_URL", "https://api.x.ai/v1")
IMAGE_API_KEY = os.getenv("IMAGE_API_KEY", "") or (
    _OPENAI_ENV_KEY if IMAGE_BASE_URL == OPENAI_BASE_URL else "")

# ── Vision (look_at / look_at_asset / contact-sheet captions / self-check) ───
# Its OWN provider, for the same reason images have one: the chat provider may
# have no multimodal surface at all. DeepSeek does not — it 400s on an
# image_url part (see the block at the top), which blinded the agent for hours
# on Jul 26 2026 because vision silently inherited AGENT_MODEL.
#
# Defaults to OpenAI gpt-6-luna — the agent model is multimodal
# now, so the indexing contact sheets, the preview self-check and any legacy
# vision call run on the same provider and key as the agent. The key follows
# the SAME inheritance rule as IMAGE_API_KEY: taken from whichever configured
# provider shares this base URL, never handed across providers (a DeepSeek
# key sent to xAI is a 401 on every call) — which on the Luna default means
# it lights up from OPENAI_API_KEY with no extra config. With no key for it,
# vision_available() is False and every vision tool says so plainly instead
# of failing — the honest-off contract. Empty VISION_MODEL disables vision
# the same graceful way.
VISION_BASE_URL = os.getenv("VISION_BASE_URL", "https://api.openai.com/v1")
VISION_MODEL = os.getenv("VISION_MODEL", "gpt-6-luna")
if VISION_MODEL == "gpt-5.6-luna":
    VISION_MODEL = "gpt-6-luna"
# (config.VISION_API_KEY is read live too, see __getattr__ at the end.)
_VISION_ENV_KEY = (
    os.getenv("VISION_API_KEY", "")
    or (_OPENAI_ENV_KEY if VISION_BASE_URL == OPENAI_BASE_URL else "")
    or (IMAGE_API_KEY if VISION_BASE_URL == IMAGE_BASE_URL else ""))

# Historical provider settings remain readable for compatibility. Editing
# no longer uses these xAI credentials, including as an automatic fallback.
# R5 (strategy 1025): an explicitly funded second provider that paying
# users' turns fail over to when the primary wallet returns
# insufficient_quota. All three must be set; nothing is ever inferred from
# another lane's key (the old xAI wallets are not spending fallbacks).
PAID_FAILOVER_BASE_URL = os.getenv("PAID_FAILOVER_BASE_URL", "").strip()
PAID_FAILOVER_API_KEY = os.getenv("PAID_FAILOVER_API_KEY", "").strip()
PAID_FAILOVER_MODEL = os.getenv("PAID_FAILOVER_MODEL", "").strip()
PAID_BASE_URL = os.getenv("PAID_BASE_URL", "https://api.x.ai/v1").strip()
PAID_AGENT_MODEL = os.getenv("PAID_AGENT_MODEL", "grok-4.5").strip()
PAID_API_KEY = (
    os.getenv("PAID_API_KEY", "").strip()
    or (_VISION_ENV_KEY if PAID_BASE_URL == VISION_BASE_URL else "")
    or (IMAGE_API_KEY if PAID_BASE_URL == IMAGE_BASE_URL else "")
    or (_OPENAI_ENV_KEY if PAID_BASE_URL == OPENAI_BASE_URL else ""))
# Set for this lane in the environment, not inherited from the image or vision
# wallet that shares its URL: only such a key may answer a refused Claude call
# (llm.provider_recovery_clients).
PAID_API_KEY_EXPLICIT = bool(os.getenv("PAID_API_KEY", "").strip())

# EMPTY = this lane is off and every non-Frontier plan runs AGENT_MODEL. The
# provider above stays configured so switching it on is one variable, not four.
PAID_PLANS = set(
    p.strip() for p in os.getenv("PAID_PLANS", "").split(",") if p.strip())

# ── The FIRST-TURN lane (round 81) — an A/B lever, not a tier ────────────────
#
# The first agent turn a FREE account ever runs is where retention lives or
# dies (project 319: two turns, then gone forever), and it is the one turn
# where model quality is marketing spend rather than margin. Setting
# FIRST_TURN_AGENT_MODEL routes exactly that turn — free accounts only, first
# 'agent_turn' job ever, everything after runs AGENT_MODEL as normal — to a
# stronger model. OFF by default; measure a cohort before believing in it
# (boosted turns are identifiable in llm_calls by this model id, which is the
# whole readout). Subscribers never hit it: their plan's lane already answers,
# and a paying customer's model is a promise, not an experiment.
#
# Defaults make the cheap case one variable: BASE_URL defaults to the chat
# provider, so naming a bigger model on the SAME provider needs no key. A
# different provider needs FIRST_TURN_BASE_URL + FIRST_TURN_API_KEY (keys
# never cross providers — same rule as every lane above). Whatever model this
# names MUST be in model_prices.MODEL_PRICES or it bills at the LLM_PRICE_*
# fallback.
FIRST_TURN_BASE_URL = os.getenv("FIRST_TURN_BASE_URL", OPENAI_BASE_URL).strip()
FIRST_TURN_AGENT_MODEL = os.getenv("FIRST_TURN_AGENT_MODEL", "").strip()
FIRST_TURN_API_KEY = (
    os.getenv("FIRST_TURN_API_KEY", "").strip()
    or (_OPENAI_ENV_KEY if FIRST_TURN_BASE_URL == OPENAI_BASE_URL else "")
    or (_VISION_ENV_KEY if FIRST_TURN_BASE_URL == VISION_BASE_URL else "")
    or (IMAGE_API_KEY if FIRST_TURN_BASE_URL == IMAGE_BASE_URL else ""))
# Primary paid provider credentials. Historical model settings remain for
# compatibility; EDITOR_MODEL is authoritative for all subscribed editing.
FRONTIER_BASE_URL = os.getenv("FRONTIER_BASE_URL", "https://api.x.ai/v1").strip()
FRONTIER_AGENT_MODEL = os.getenv("FRONTIER_AGENT_MODEL", "grok-4.5").strip()
FRONTIER_VISION_MODEL = os.getenv("FRONTIER_VISION_MODEL", "grok-4.5").strip()
FRONTIER_API_KEY = (
    os.getenv("FRONTIER_API_KEY", "").strip()
    or (_VISION_ENV_KEY if FRONTIER_BASE_URL == VISION_BASE_URL else "")
    or (IMAGE_API_KEY if FRONTIER_BASE_URL == IMAGE_BASE_URL else "")
    or (PAID_API_KEY if FRONTIER_BASE_URL == PAID_BASE_URL else "")
    or (_OPENAI_ENV_KEY if FRONTIER_BASE_URL == OPENAI_BASE_URL else ""))
# Same rule as PAID_API_KEY_EXPLICIT: on the box FRONTIER_API_KEY is otherwise
# the Grok Imagine key (IMAGE_API_KEY, same api.x.ai URL).
FRONTIER_API_KEY_EXPLICIT = bool(os.getenv("FRONTIER_API_KEY", "").strip())

# Plans that route to the frontier provider. A set, so adding a higher tier
# later is one edit and no new branch.
FRONTIER_PLANS = {"ai_max"}

# FIRST CUT (owner decision D2, track B; worker/first_cut.py): the automatic
# finished result on an admitted project's first upload. Its one model call
# (the long-source scout) runs on the Claude trial lane (claude_lane /
# claude_trial, below) and is metered against the account's trial budget; it
# never uses the paid OpenAI wallet, and without the lane it falls back to a
# deterministic speech-density pick.
# Caps (PLAN.md P2, C2.4): at most this much wall time and these many renders,
# and at most the first FIRST_CUT_MAX_SOURCE_S of a long source are read by
# its one scout call. Sources up to FIRST_CUT_SHORT_SOURCE_S are finished
# whole; longer ones become their best 20-60 s story.
FIRST_CUT_MAX_S = float(os.getenv("FIRST_CUT_MAX_S", "480"))
# A First cut whose preview is still rendering when render_preview's own wait
# (PREVIEW_WAIT_TIMEOUT_S) ends keeps waiting on that same render this much
# longer before it gives up (ticket #62: it ended "couldn't finish" 10 s
# before its render landed).
FIRST_CUT_RENDER_GRACE_S = float(os.getenv("FIRST_CUT_RENDER_GRACE_S", "900"))
FIRST_CUT_MAX_RENDERS = int(os.getenv("FIRST_CUT_MAX_RENDERS", "6"))
# A First cut that reaches a screen decision while its late storyboard is
# still being built waits this long at most, once per turn, then cuts
# without it (P0 #76). The poll reads the whole index row, so not too often.
FIRST_CUT_STORYBOARD_WAIT_S = float(os.getenv("FIRST_CUT_STORYBOARD_WAIT_S", "120"))
FIRST_CUT_STORYBOARD_POLL_S = float(os.getenv("FIRST_CUT_STORYBOARD_POLL_S", "2"))
# A website brief used to get ONE trial agent turn after its First cut (C2,
# Q2). QB (30 Oct) measured it against the First cut alone, two runs each, two
# Opus judgements per run, on the three real briefs, the brief-aware tour on
# both sides: osai.ie 5.6 -> 7.25 without the turn, klosmo 6.5 -> 6.4,
# phmath 5.5 -> 5.0 (that run missed a tool page, since fixed). The turn
# re-recorded the capture (a 66 s cut for a 40 s ask), spent the trial's two
# renders on closing-card edits and answered with its own limits; off is the
# default now. "1" brings it back (see round2/QB_BRUTEFORCE.md).
FIRST_CUT_BRIEF_FOLLOW_UP = os.getenv("FIRST_CUT_BRIEF_FOLLOW_UP", "0") != "0"
FIRST_CUT_MAX_SOURCE_S = float(os.getenv("FIRST_CUT_MAX_SOURCE_S", "1800"))
FIRST_CUT_SHORT_SOURCE_S = float(os.getenv("FIRST_CUT_SHORT_SOURCE_S", "90"))
# Q8 (30 Oct): the First cut's speed for engine accounts. The B-roll searches
# and downloads start when the scout names its moments (0 = search at
# placement, as before); the user sees a draft render as soon as it is
# encoded while the 720p approval render runs beside it (0 = wait for the
# approval render, as before).
FIRST_CUT_BROLL_PREFETCH = os.getenv("FIRST_CUT_BROLL_PREFETCH", "1") != "0"
# (measured 30 Oct: the draft render costs about what the approval render
# costs, 10-100 s either way, because encoding is not where a render's time
# goes; off until a draft is much cheaper)
FIRST_CUT_DRAFT_FIRST = os.getenv("FIRST_CUT_DRAFT_FIRST", "0") == "1"
# SPEED (14 Nov 2026): a first upload that starts a First cut is ready before
# its visual storyboard is built (31-39 s on the box); the storyboard joins the
# index row afterwards (indexer.storyboard_after_ready). 0 restores the order.
STORYBOARD_AFTER_READY = os.getenv("STORYBOARD_AFTER_READY", "1") == "1"
# The Director's last look reads a low-resolution proof of its six moments,
# rendered beside the film's one full render, instead of the finished preview
# (first_cut._director_early_look). 0 restores the look after the render.
DIRECTOR_PROOF_LOOK = os.getenv("DIRECTOR_PROOF_LOOK", "1") == "1"
DIRECTOR_PROOF_WAIT_S = float(os.getenv("DIRECTOR_PROOF_WAIT_S", "45"))
DIRECTOR_PROOF_BUDGET_S = float(os.getenv("DIRECTOR_PROOF_BUDGET_S", "8"))
FIRST_CUT_UPGRADE_PARALLEL = os.getenv("FIRST_CUT_UPGRADE_PARALLEL", "0") == "1"

# All subscribing editors use Luna on the standard OpenAI client. Keep the
# rollback explicit: stale EDITOR_MODEL / PAID_* / FRONTIER_* environment
# settings must not silently put paid editing back onto Grok.
EDITOR_MODEL = "gpt-6-luna"
# WHO MAY EDIT. Since 4 Nov 2026 every customer edit runs on Claude. The owner,
# 6 Nov, on delivering the funded OpenAI key: "be cautious from openai as their
# luna model was terrible for users and was editing nothing". That key serves
# the concierge, the greetings, the critics and the index's own look; it moves
# no edit. With this at 0 (the default) llm.editing_lanes leaves no OpenAI lane
# in an editing turn, so a funded wallet can neither be picked nor be failed
# over to. "1" lifts that, and only the Gauntlet's scoreboard may justify it.
OPENAI_EDITS = os.getenv("OPENAI_EDITS", "0") == "1"
# THE OPENAI EDIT RUNG (owner, 14 Nov 2026; worker/edit_rung.py). The one way
# an OpenAI model edits while OPENAI_EDITS is 0: on the trial and paid Claude
# lanes, named by app_kv free_result.model / studio_for_all_plans.plan_models,
# with EDIT_RUNG_FALLBACK_MODEL answering the same call on any OpenAI failure.
# Only models the Gauntlet scoreboard justified are listed
# (.valmera/week-1112/lanes/EDIT-MODEL/table.json: gpt-6.1-sol 8/12 asks at
# 4.4 against Haiku's 6/12 at 3.7). Setting the app_kv model back to
# claude-haiku-5-5 is the switch-off; EDIT_RUNG_MODELS="" closes the rung.
EDIT_RUNG_MODELS = os.getenv("EDIT_RUNG_MODELS", "gpt-6.1-sol,gpt-6.2-sol")
EDIT_RUNG_FALLBACK_MODEL = os.getenv("EDIT_RUNG_FALLBACK_MODEL",
                                     "claude-haiku-5-5")
EDIT_RUNG_TIMEOUT_S = float(os.getenv("EDIT_RUNG_TIMEOUT_S", "240"))
EDIT_RUNG_RETRIES = int(os.getenv("EDIT_RUNG_RETRIES", "1"))
EDIT_RUNG_LATCH_S = float(os.getenv("EDIT_RUNG_LATCH_S", "1800"))
# The OpenAI credit gate (worker/openai_credit.py, 15 Nov 2026): after a credit refusal every
# OpenAI role runs its fallback for this long, then one real call re-probes.
OPENAI_CREDIT_LATCH_S = float(os.getenv("OPENAI_CREDIT_LATCH_S", "900"))
# Out-of-turn model calls whose answer a customer's film needs (the first film's source screen,
# the index's picture captions, the looks a customer's search or edit reads): on Haiku while
# OpenAI is out of credit. Every other OpenAI helper returns None and its caller's plain
# fallback answers; a caller that cannot look then says so, never "nothing found".
OPENAI_OUT_HAIKU_PURPOSES = tuple(p.strip() for p in os.getenv(
    "OPENAI_OUT_HAIKU_PURPOSES",
    "first_film_source_screen,visual_index_semantics,visual_index_semantics_fallback,vision_index,"
    # The pixels behind MCP search_stock results: without them a search places nothing (#1108).
    "search_descriptions,"
    # Ticket #1278: the customer-facing looks that otherwise answered a false "no match" or
    # dropped real candidates while OpenAI was out. find_visual_moments' tile scan, the
    # Wikimedia Commons AI-made check in a photo search, the downloaded-clip review, the
    # fallback looks (look_at's vision provider, the candidate thumbnails' review) and the
    # screen-corner read.
    "vision_visual_search,commons_ai_items,broll_rendition_review,vision_look,vision_screen,"
    # The transcript's doubted words, read in their sentence before captions (transcript_reading, p6338).
    "transcript_reading,"
    # #2470: erase_region(object=...) locating the named object on sampled frames.
    "object_locate",
).split(",") if p.strip())

# ── The Claude-funded trial lane (owner decision D2, 25 Oct 2026) ────────────
#
# A never-paid account gets $1.00 of Anthropic API usage to make the edit it
# wants with the in-app agent, funded from the ~$200 of Anthropic credit that
# comes with the owner's subscription. Export/download stay behind the plan
# (track B owns that gate and flips the whole trial on through
# app_kv.free_result). This lane:
#   * runs the SAME agent loop, tools, skills and verification on Claude
#     through the Messages API (worker/claude_lane.py presents it to the loop
#     as an OpenAI-shaped client, so nothing downstream branches);
#   * meters every call's exact cost into ONE per-account running total
#     (trial_budgets.spent_usd, migration 040) and the daily ledger;
#   * FAILS CLOSED: a missing key, an empty Anthropic balance or a spent
#     budget ends the turn on the plan cards. It never falls back to the paid
#     OpenAI wallet for a free user.
# The key is never logged or recorded (db._capped_payload redacts it like
# every other provider key). config.ANTHROPIC_API_KEY is read LIVE (see
# __getattr__ at the end of this file): the sealed provider_api_keys row
# outranks this environment value. P0 #60 (24 Nov 2026): the Anthropic key was
# rotated, the row carried the new key at 17:21:00 UTC, but every box process
# kept the revoked key from its environment until its container was
# recreated, so a subscriber's four requests ended on "I can't reach the
# editing model" (17:14-17:23).
_ANTHROPIC_ENV_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "").strip()
# Chosen from the 25 Oct trial-lane fixtures (cost and quality per request);
# app_kv.free_result.model overrides it without a deploy.
CLAUDE_TRIAL_MODEL = os.getenv("CLAUDE_TRIAL_MODEL", "claude-haiku-5-5").strip()
# The "your video is ready" message a customer reads first after an upload
# (indexer._greet_via_llm). 14 Nov: on 10 real greetings Haiku was at least as
# good as gpt-6-luna (it names the footage's language, shortens long
# transcript quotes instead of pasting them whole) and as fast (median 1.3 s
# against 1.6 s) at the same price. A non-Claude value, or a closed Claude
# lane, keeps the shared AGENT_MODEL path.
GREET_MODEL = os.getenv("GREET_MODEL", "claude-haiku-5-5").strip()
# output_config.effort for the planning step (iteration 0) and the dispatch
# steps after it. Effort is the main cost/quality lever on Claude 5.5 models;
# thinking is adaptive and is billed as output. Applies to every Claude lane
# (the trial and new subscribers' Studio).
# TRIAL_ECONOMICS (31 Oct 2026): the 6 real trial sessions since the release
# (8 requests) replayed under every plan effort {medium, high, xhigh, max} x
# dispatch {medium, high}, Opus-judged with a per-ask check: Haiku planning at
# xhigh (dispatch medium) scored 5.38 vs 4.75 at high, met 15/22 asks vs
# 12/22, cost $0.014 vs $0.022 a request (fewer calls) and waited 92 s vs
# 104 s. .valmera/week-1029/round3/TRIAL_ECONOMICS.md
CLAUDE_TRIAL_PLAN_EFFORT = os.getenv("CLAUDE_TRIAL_PLAN_EFFORT", "xhigh").strip()
CLAUDE_TRIAL_EFFORT = os.getenv("CLAUDE_TRIAL_EFFORT", "medium").strip()
# THE TRIAL LANE ONLY (TRIAL_QUALITY_BUILD, 31 Oct 2026; owner delegated the
# model choice): the request's PLANNING call (iteration 0) runs on Opus at
# xhigh and every other call of the turn on the lane model (Haiku) at high,
# setup (d) of the TRIAL_ECONOMICS A/B: 6.15 vs 4.75 on the real sessions,
# 17.7/22 asks met vs 11.3/22, $0.115 a user, inside the paced $0.40 cap.
# app_kv.free_result.planner_model / planner_effort / executor_effort
# override these without a deploy; planner_model "" or "off" turns the
# planner off (the lane then plans and dispatches like new subscribers,
# CLAUDE_TRIAL_PLAN_EFFORT / CLAUDE_TRIAL_EFFORT above). New subscribers
# and grandfathered lanes never read these.
CLAUDE_TRIAL_PLANNER_MODEL = os.getenv(
    "CLAUDE_TRIAL_PLANNER_MODEL", "claude-opus-5-5").strip()
CLAUDE_TRIAL_PLANNER_EFFORT = os.getenv(
    "CLAUDE_TRIAL_PLANNER_EFFORT", "xhigh").strip()
CLAUDE_TRIAL_EXECUTOR_EFFORT = os.getenv(
    "CLAUDE_TRIAL_EXECUTOR_EFFORT", "high").strip()
# The planner runs only while the account has at least this much trial
# budget left (an uncached Opus planning call measured $0.11-0.14 on the
# replays); below it the request plans on the lane model.
CLAUDE_TRIAL_PLANNER_MIN_LEFT_USD = float(
    os.getenv("CLAUDE_TRIAL_PLANNER_MIN_LEFT_USD", "0.2"))
# The planning call is priced before it is made (its estimated prompt at the
# cache-write rate plus this much output; 6,190 tokens measured at xhigh on
# 31 Oct): the planner runs only when that call still leaves this reserve
# for the steps that make the edit (P0 #60).
CLAUDE_TRIAL_PLANNER_OUTPUT_TOKENS = int(
    os.getenv("CLAUDE_TRIAL_PLANNER_OUTPUT_TOKENS", "8000"))
CLAUDE_TRIAL_PLANNER_RESERVE_USD = float(
    os.getenv("CLAUDE_TRIAL_PLANNER_RESERVE_USD", "0.1"))
CLAUDE_TRIAL_TIMEOUT_S = float(os.getenv("CLAUDE_TRIAL_TIMEOUT_S", "300"))
# Owner's design defaults; every one can be overridden in app_kv.free_result
# ({on, per_account_usd_cap, pool_usd_cap, monthly_usd_cap, daily_count_cap,
# daily_usd_cap, model, test_user_ids}).
CLAUDE_TRIAL_FLAG_KEY = "free_result"
# "Just enough" for one complete edit and the export paywall: the C2
# calibration (29 Oct 2026, Haiku 5.5 p90 $0.034 an edit) is $0.12, the
# same default as backend/free_trial.DEFAULTS.
CLAUDE_TRIAL_PER_ACCOUNT_USD = float(
    os.getenv("CLAUDE_TRIAL_PER_ACCOUNT_USD", "0.12"))
CLAUDE_TRIAL_POOL_USD = float(os.getenv("CLAUDE_TRIAL_POOL_USD", "200"))
CLAUDE_TRIAL_DAILY_COUNT = int(os.getenv("CLAUDE_TRIAL_DAILY_COUNT", "40"))
CLAUDE_TRIAL_DAILY_USD = float(os.getenv("CLAUDE_TRIAL_DAILY_USD", "40"))
# At most this many trial accounts per device_id per 30 days (D2).
CLAUDE_TRIAL_ACCOUNTS_PER_DEVICE = int(
    os.getenv("CLAUDE_TRIAL_ACCOUNTS_PER_DEVICE", "2"))
# Haiku 5.5 bills a whole request at 5x once its prompt passes 100K tokens.
# Below this estimate (chars/4 units) the loop keeps the history append-only
# for the cache; above it, it compacts old tool results and look frames first.
CLAUDE_HISTORY_COMPACT_TOKENS = int(
    os.getenv("CLAUDE_HISTORY_COMPACT_TOKENS", "60000"))

# reasoning_effort for the agent's tool-dispatch steps.
#
# grok-4.5 defaults to "high" and has never been told otherwise: on a measured
# day that was 521.5K reasoning tokens, ~70% of all output and 16% of the bill.
# But it is not waste everywhere — iteration ONE is where the model reads the
# project state and plans the edit, and that is precisely the thinking being
# paid for. Iterations 2+ are mostly "which tool, which arguments", which xAI's
# own guidance puts under "low".
#
# So this applies from the SECOND iteration on, never the first.
#
# Round 63 set this to "low" to stop paying for deliberation on steps that
# are pure tool dispatch: 402 of the average call's 646 output tokens were
# reasoning, mostly on iterations that just fill in arguments.
#
# ROUND 91b RAISES IT TO "high", because that arithmetic turned out to be a
# rounding error and the thing it was saving on is the product. Measured on
# gpt-5.6-luna (0.20 in / 1.20 out per 1M, reasoning FOLDED into
# completion_tokens): job 2603's whole four-call turn spent 775 output tokens,
# 573 of them reasoning — $0.0009. The same turn re-sent ~28,000 INPUT tokens
# per call, about $0.022. Input outweighs all the thinking by ~25x, so
# throttling reasoning was optimising the wrong side of the bill.
#
# And the other side of the ledger is what it costs to think too little: the
# same request that a non-reasoning turn spent 923 seconds and five inpaint
# passes failing at (job 2599) was answered correctly in 37 seconds once
# reasoning came back (job 2603). Deliberation is cheaper than the work it
# prevents.
#
# It does cost WALL CLOCK — a high-effort call thinks for longer — so if turns
# start feeling slow again, this is the first knob to turn back down, not the
# last. AGENT_REASONING_EFFORT=high (or medium) on Render, no deploy needed;
# "" sends no field at all and restores each provider's own default.
#
# Round 58 made the field safe to send blind: a provider that rejects it
# retries once without it and latches per model, matched narrowly on the field
# name plus an unknown-parameter phrase, so a provider that has never heard of
# it costs one failed call per process, ever.
#
# ROUND 97 RAISES IT TO "max". gpt-5.6 accepts none|low|medium|high|xhigh|max
# on /v1/responses (OpenAI reasoning guide, checked Aug 8 2026; omitting the
# field defaults to medium). The Aug 6-8 cohort showed what missing
# deliberation costs: the steps that fell back to effort='none' are where the
# spirals live (one turn repeated an identical no-op cut_range TEN times in a
# row — pure dispatch, zero thought, ~2.5 min of a user's clock). Thinking
# harder is cheap next to re-doing work: input tokens already outweigh
# reasoning ~25x per step (round 91b), and reasoning output is billed only
# when generated.
#
# Three rails make "max" safe where "high" was already fraying:
#  - AGENT_LANE_TIMEOUT_S below — a max-effort call can think past the 90s
#    LLM_TIMEOUT_S, and every timeout used to demote that step to the chat
#    lane at effort='none' (the 'high,none' mixing on every long turn in
#    llm_calls Aug 6-8).
#  - llm._from_responses returns an empty 'length' completion when reasoning
#    eats the whole token budget, so the loop's doubling retry runs IN the
#    lane instead of falling back to no reasoning at all.
#  - llm.looks_like_responses_unsupported no longer latches the lane dead on
#    a 400 about the effort VALUE, so a provider trimming its enum degrades
#    one step, not the process.
AGENT_REASONING_EFFORT = os.getenv("AGENT_REASONING_EFFORT", "max").strip()
# The first call plans at the model's full reasoning effort. Later calls only
# dispatch that plan and default to medium: projects 480-484 spent most of
# their time and reasoning tokens deciding the next already-obvious tool at
# max effort. The env can still raise or lower dispatch effort independently.
AGENT_REASONING_EFFORT_DISPATCH = os.getenv(
    "AGENT_REASONING_EFFORT_DISPATCH", "medium").strip() or "medium"
# Wall-clock for ONE responses-lane call. LLM_TIMEOUT_S (90) is sized for
# dispatch-grade calls; at effort max the model may THINK for minutes before
# its first output token, and a timeout here does not fail the turn — it
# silently reruns the step on chat/completions where this model answers with
# effort='none'. So the lane gets its own, thinking-sized budget. Kept well
# under AGENT_TURN_TIMEOUT_S (900) so one hung call cannot eat a turn.
AGENT_LANE_TIMEOUT_S = float(os.getenv("AGENT_LANE_TIMEOUT_S", "240"))
# Ask /v1/responses when — and only when — the model has already refused to
# reason alongside function tools on /v1/chat/completions. That refusal is why
# the agent ran 875 straight calls with ZERO reasoning tokens from Jul 31 2026
# (see llm.responses_available). Set AGENT_RESPONSES_LANE=0 to turn the lane
# off from Render without a deploy; every failure inside it already falls back
# to the chat/completions call that runs today, so off and broken are the same
# behaviour, not different ones.
AGENT_RESPONSES_LANE = os.getenv("AGENT_RESPONSES_LANE", "1") == "1"
# OpenAI serving tier for the agent's calls (round 94). There is NO fast
# MODEL variant of the gpt-5.6 family — luna/terra/sol differ by
# intelligence-per-dollar, not speed — the "fast version" OpenAI sells is
# PRIORITY PROCESSING: the same model served from a faster pool, requested
# per call with service_tier='priority' at exactly 2x the standard price
# (in/cached/out — pricing page, checked Aug 7 2026). Measured on our key,
# /v1/responses, gpt-5.6-luna, 1400-token generations off-peak: median 113
# -> 138 tok/s (+22%); the documented bigger win is queue/latency
# CONSISTENCY at peak hours. Empty = default tier (off).
#
# GPT-6 Luna records the returned service tier and prices each request using
# its reported token categories. Do not double the fallback constants when
# selecting priority; Luna's recorded cost already includes the tier multiplier.
OPENAI_SERVICE_TIER = os.getenv("OPENAI_SERVICE_TIER", "").strip()
# Independent opt-in for first-film Director calls; keeps the same models,
# reasoning and token budgets. Empty retains the existing serving policy.
DIRECTOR_SERVICE_TIER = os.getenv("DIRECTOR_SERVICE_TIER", "").strip()
# Vision (look_at) is the slowest thing the agent does, so it gets a MORE
# generous per-call timeout than the text agent (grok multimodal latency is
# spiky) — retries stay at the client default. The agent isn't capped on how
# many looks it may take; the accurate transcript (so it stops lip-reading)
# plus the longer turn wall are what keep vision from running away.
VISION_TIMEOUT_S = float(os.getenv("VISION_TIMEOUT_S", "120"))
# 8 (was 4): the real bound is the user's credit budget (_gen_budget_reject
# prices every image before spending); this stays only as a backstop against
# a runaway generation loop.

# ── AI video generation (fal.ai aggregator) ──────────────────────────────────
# NOT OpenAI-compatible — its own REST (queue.fal.run/{model}). One FAL_KEY,
# model chosen entirely by env (swap tiers without a deploy, exactly like
# IMAGE_GEN_MODEL). Default = Kling 2.5 Turbo Pro image-to-video (best-reputation
# animate-a-still). Empty key disables the generate_video tool gracefully.
FAL_KEY = os.getenv("FAL_KEY", "")
VIDEO_PROVIDER = os.getenv("VIDEO_PROVIDER", "fal")
VIDEO_GEN_MODEL = os.getenv(
    "VIDEO_GEN_MODEL", "fal-ai/kling-video/v2.5-turbo/pro/image-to-video")
FAL_QUEUE_URL = os.getenv("FAL_QUEUE_URL", "https://queue.fal.run")
VIDEO_MAX_SECONDS = float(os.getenv("VIDEO_MAX_SECONDS", "10"))
# Kept UNDER AGENT_TURN_TIMEOUT_S (default 720) so a slow fal job fails inside
# the turn instead of pinning a scarce agent slot past the turn budget on the
# 1-vCPU worker (the round-19/28 slot-starvation class). Submit(30) + poll(240)
# + response(30) + download(90) ≈ 390 < 720. Raise this if you use a slower
# video model, keeping it under AGENT_TURN_TIMEOUT_S.
VIDEO_POLL_TIMEOUT_S = float(os.getenv("VIDEO_POLL_TIMEOUT_S", "240"))
VIDEO_POLL_INTERVAL_S = float(os.getenv("VIDEO_POLL_INTERVAL_S", "6"))

# The index pipeline version is a CODE CONSTANT in schemas.py, shared with
# the backend (which loads worker/schemas.py directly) — bump it there, by
# commit, whenever index output changes. It is deliberately NOT an env var:
# the env-per-service version drifted between backend and worker for a day
# (Jul 16-17 2026), which re-indexed every project on every open in an
# infinite loop and starved two real customers' jobs off the box.
from schemas import PIPELINE_VERSION  # noqa: E402,F401

# Transcription provider. faster-whisper runs on the worker's OWN CPU — free and
# private, but 'medium' at int8 is weak exactly where this product lives (loud
# music, crowds, one word over a bar) and it is the slowest step of indexing.
# Deepgram nova-3 is materially better on that audio, returns the word-level
# timestamps the EDL needs, and takes whisper off the CPU entirely.
#   DEEPGRAM_API_KEY set  -> deepgram, with whisper as an automatic fallback
#   unset                 -> whisper, exactly as before
#   TRANSCRIBER           -> forces either side ('deepgram' | 'whisper')
# NOTE: switching providers changes the index's OUTPUT, so bump
# schemas.PIPELINE_VERSION in the same commit to rebuild existing transcripts.
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "").strip()
TRANSCRIBER = os.getenv(
    "TRANSCRIBER", "deepgram" if DEEPGRAM_API_KEY else "whisper").strip().lower()
DEEPGRAM_MODEL = os.getenv("DEEPGRAM_MODEL", "nova-3")
DEEPGRAM_TIMEOUT_S = int(os.getenv("DEEPGRAM_TIMEOUT_S", "300"))
# Upload codec for the transcription request. The index wav is 16k mono PCM
# (~1.9 MB per minute); FLAC is lossless and roughly halves the bytes on the
# wire, so a long video starts transcribing seconds sooner. Deepgram decodes
# FLAC natively at no accuracy cost. 'wav' turns the conversion off; any
# conversion failure silently falls back to sending the wav itself.
DEEPGRAM_UPLOAD = os.getenv("DEEPGRAM_UPLOAD", "flac").strip().lower()

# ── Live music search (round 98) ─────────────────────────────────────────────
# The bundled CC0 pack is retired from the agent's surface; search_music /
# fetch_music find commercial-use tracks online at request time instead
# (music_search.py). Openverse works anonymously, but authenticated clients
# receive a materially larger and more reliable quota.  OPENVERSE_API_TOKEN
# accepts a pre-issued bearer token; client credentials are preferred because
# the worker can renew their ten-hour tokens itself.  A bad/expired credential
# falls back to anonymous search rather than disabling the catalog.
MUSIC_SEARCH_ENABLED = os.getenv("MUSIC_SEARCH_ENABLED", "1") == "1"
JAMENDO_CLIENT_ID = os.getenv("JAMENDO_CLIENT_ID", "").strip()
OPENVERSE_API_TOKEN = os.getenv("OPENVERSE_API_TOKEN", "").strip()
OPENVERSE_CLIENT_ID = os.getenv("OPENVERSE_CLIENT_ID", "").strip()
OPENVERSE_CLIENT_SECRET = os.getenv("OPENVERSE_CLIENT_SECRET", "").strip()
MUSIC_FETCH_MAX_MB = int(os.getenv("MUSIC_FETCH_MAX_MB", "30"))

# Round 69 — TWO FLAGS THAT WERE ALWAYS FREE AND ALWAYS OFF.
#
# DIARIZATION labels every word with a speaker index. Without it "keep only
# the parts where the interviewer talks", "cut to the other person" and
# "trim my co-host's rambling" have no data behind them at all; the agent
# could read what was said and never who said it.
#
# FILLER WORDS are the sharper one. nova-3 DROPS "um"/"uh" from the
# transcript unless asked for them, and remove_filler_words cuts the video
# using word TIMESTAMPS — so with no filler words in the index there are no
# spans to cut. Measured on prod before this shipped: ZERO filler tokens
# across 12,263 transcribed words in 85 indexes. Not "few" — zero. The tool
# has therefore answered "No filler words were found in the transcript, so
# nothing was removed" for every video ever uploaded, while 5 users asked
# for exactly that. Turning this on is what makes an already-shipped tool
# start working.
#
# Both are included in nova-3's per-minute price — no extra billing, one
# query parameter each. Deepgram's TEXT-level intelligence (sentiment,
# topics, intents, summarize) is billed PER FEATURE on top, so it is a
# separate opt-in below rather than part of this.
DEEPGRAM_DIARIZE = os.getenv("DEEPGRAM_DIARIZE", "1") == "1"
DEEPGRAM_FILLER_WORDS = os.getenv("DEEPGRAM_FILLER_WORDS", "1") == "1"
# Billed extra, and text-level rather than acoustic — the vocal-stress
# measurement in perception.py is a better emphasis signal for an editor
# than transcript sentiment. Off by default; set to a comma list of
# 'sentiment,topics,intents' to turn on.
DEEPGRAM_INTELLIGENCE = tuple(
    f.strip() for f in os.getenv("DEEPGRAM_INTELLIGENCE", "").split(",")
    if f.strip() in ("sentiment", "topics", "intents", "summarize"))

# Whisper (the fallback, and the default when no Deepgram key is set). Defaults
# tuned for ACCURACY over raw speed — a mangled
# transcript ("valmera.io" -> "Valmer de laio") poisons captions AND makes the
# agent burn its whole turn lip-reading with slow vision calls. 'medium' + a
# beam search + brand hotwords fixes both. Keep WHISPER_MODEL in sync with the
# Dockerfile --build-arg (the model is baked into the image — keep it baked even
# on Deepgram, it is what the fallback runs on); set it back to
# 'small' if the worker CPU can't keep up with indexing latency.
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "medium")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")   # cpu | cuda
WHISPER_COMPUTE = os.getenv(
    "WHISPER_COMPUTE", "int8" if WHISPER_DEVICE == "cpu" else "float16")
WHISPER_BEAM_SIZE = int(os.getenv("WHISPER_BEAM_SIZE", "5"))
# Domain vocabulary biased into EVERY decoding window (faster-whisper >=1.0
# 'hotwords'; Deepgram's 'keyterm' — the same list feeds both).
# Comma/space separated; empty disables.
#
# EMPTY BY DEFAULT, and the old default is the reason: it was "Valmera,
# valmera.io" — our own brand biased into every CUSTOMER's transcript. On Jul
# 31 2026 a real customer's 27s clip of a woman speaking came back from
# Deepgram as language "Indonesian" with EXACTLY ONE transcribed word:
# "Valmera." — the keyterm hallucinated itself as her entire transcript, and
# captions are generated from the transcript, so her video got a "Valmera."
# caption she never said (index 201, project 293). Brand hotwords belong on
# the deployment that transcribes OUR demo videos, set explicitly via env —
# never in the default path a customer's footage takes.
WHISPER_HOTWORDS = os.getenv("WHISPER_HOTWORDS", "")
# Optional priming context (style/topic) for the first window. Empty disables.
WHISPER_INITIAL_PROMPT = os.getenv("WHISPER_INITIAL_PROMPT", "")
# faster-whisper treats a window whose gzip compression ratio exceeds this as a
# repetition/looping hallucination and forces hot, unstable decodes — which
# COLLAPSES legitimately repeated takes down to a single copy. DISABLED (None)
# on purpose: ANY value here is a cap on how many times a user may repeat
# themselves, and that is unknowable — people upload RAW footage precisely
# because it has an unpredictable number of repeated takes to cut. (For scale:
# normal speech ~1.4, the same 3 sentences said 3× ~3.05, 5× ~4.99 — the library
# default of 2.4 silently eats the second take onward.)
# The failure modes are asymmetric, which is why turning it off is the safe
# direction: a hallucinated loop would land VISIBLY in the transcript and the
# user can edit it out, whereas an eaten repeat is INVISIBLE and silently breaks
# the headline feature. Hallucination is still guarded by the VAD filter (music/
# silence never reaches the decoder), no_speech_threshold, log_prob_threshold,
# and condition_on_previous_text=False (stops loops snowballing across windows).
# Set a float only if a real looping regression ever shows up.
_crt = os.getenv("WHISPER_COMPRESSION_RATIO_THRESHOLD", "none").strip().lower()
WHISPER_COMPRESSION_RATIO_THRESHOLD = (
    None if _crt in ("", "none", "off") else float(_crt))

# Quotas / limits
# Mirrors backend/storage.MAX_UPLOAD_GB — the backend is what enforces it at
# presign; this copy bounds the streamed index path (index_source_should_
# stream) and the worker's own sanity checks. Raised from 2 (which
# contradicted MAX_DURATION_S below: 2 GiB over 3 hours is 1.6 Mbps), then
# from 14 (sized for downloading the whole source; large sources are now
# range-read from storage) to 100 for the 15-60 GB recordings 8 users were
# refused in Sep-Oct 2026. backend/tests/test_upload_limits_and_events.py
# keeps the two defaults equal.
MAX_UPLOAD_GB = float(os.getenv("MAX_UPLOAD_GB", "100"))
MAX_DURATION_S = float(os.getenv("MAX_DURATION_S", str(3 * 3600)))

# Fetching media from a URL the user pasted (worker/url_media.py).
#
# URL_FETCH_ENABLED is the kill switch for the whole capability — set it to 0
# and the fetch_url tool disappears from the schema AND from the prompt's
# capability claims, so the agent stops offering something it cannot do.
#
# URL_FETCH_EXTRACTOR gates only the yt-dlp PAGE path (YouTube, TikTok,
# Vimeo, SoundCloud...). It is separate on purpose: downloading a direct file
# link the user owns and extracting media from a platform page are the same
# feature technically and very different legally — a platform's terms
# generally forbid the latter, and it is Valmera's IP doing the fetching. Turn
# this off and direct links keep working while pages are refused honestly.
URL_FETCH_ENABLED = os.getenv("URL_FETCH_ENABLED", "1") == "1"
URL_FETCH_EXTRACTOR = os.getenv("URL_FETCH_EXTRACTOR", "1") == "1"
# Finding a link for a NAMED song (worker/song_find.py): yt-dlp web search
# feeding fetch_url. FIND_SONG_ENABLED is the deployment switch;
# FIND_SONG_USER_IDS narrows it to a CSV of account ids ("" = every user) —
# set it to just the admin id to keep the capability personal without a
# redeploy. The tool also vanishes whenever the fetch/extractor path it
# hands links to is off.
FIND_SONG_ENABLED = os.getenv("FIND_SONG_ENABLED", "1") == "1"
FIND_SONG_USER_IDS = os.getenv("FIND_SONG_USER_IDS", "").strip()
# Live sound-effect search (worker/sfx_search.py): real recorded sounds
# from the open web (Openverse fronting Freesound), replacing BOTH the
# deleted bundled pack and AI sound generation.
SFX_SEARCH_ENABLED = os.getenv("SFX_SEARCH_ENABLED", "1") == "1"
SFX_FETCH_MAX_MB = int(os.getenv("SFX_FETCH_MAX_MB", "20"))
# The web-SFX chain (search_sfx, audition_sfx_candidates, fetch_sfx,
# add_web_sfx). Wave 0 kept it off so every sound waited for an owner
# audition; the owner replaced that rule on 13 Nov 2026 (week-1112/TASTE.md:
# "SFX: the references are the judge ... No owner audition is needed. Still
# use real recordings only"). Off, every sound outside the 21-recording
# library was refused: #916, a laughter track, ocean waves and coastal birds
# answered "the sound library has none" for four customers. It is on by
# default; WEB_SFX_ENABLED=0 remains the kill switch. Only real recordings
# under commercial-use licences pass (sfx_search, music_rights).
WEB_SFX_ENABLED = os.getenv("WEB_SFX_ENABLED", "1") == "1"
# Flash safety (owner decision, roadmap default): automatic proposals keep
# at most this many full-frame flashes in any one second; an export the
# user opted into past it is flagged contains_flashing (flash_safety.py).
FLASH_SAFE_MAX_PER_S = 3
# Wave 1 (worker/devices/INTERFACES_W1.md §6): one block per track. A track
# adds its flags BETWEEN its own begin/end lines and nowhere else in this
# file, so six parallel branches merge without touching each other's lines.
# Every flag defaults to the inert value (a dark device stays dark).
# ---- W1 1A (matte stack v2) begin
# The program matte (worker/matte_track.py): the person matte measured once
# in source space and carried through the picture's own chain. A kill
# switch only (the track ships it live, matte_track.LIVE); "1" restores the
# Wave 0 behind-subject rules everywhere (renders, verbs, apply_edit_batch).
PROGRAM_MATTE_OFF = os.getenv("PROGRAM_MATTE_OFF", "0") == "1"
# matte.person's RVM coarse pass for every program-matte request (the
# sidecar param ``downsample_ratio``; 0 = Wave 0's default operating point
# and keys, so warm sidecars stay warm). Measured (tools/at1a_matte.py
# --perf and the AT cases): 0.375 halves the model's CPU (318 vs 612
# CPU-ms/frame locally; a 60 s sidecar projects 90 s vs 156 s on
# standard-4) and holds wide and medium shots (person label IoU 0.997 /
# 0.970 vs 0.998 / 0.975) but breaks the close-up (AT-1A-4: IoU 0.965,
# min 0.866, edge chatter 0.008, flicker 0.041) — so it stays off.
MATTE_DOWNSAMPLE_RATIO = float(os.getenv("MATTE_DOWNSAMPLE_RATIO", "0")
                               or 0) or None
# The matte's edge at render resolution ("lo,hi" smoothstep, or "off") and
# how far behind-subject composites pull it inside the subject (px per
# 1080 px of frame height, a soft inset): matte_track.edge_lut /
# behind_inset.
MATTE_EDGE = os.getenv("MATTE_EDGE", "0.2,0.8")
MATTE_BEHIND_SHRINK = float(os.getenv("MATTE_BEHIND_SHRINK", "1.0"))
# ---- W1 1A end

# ---- W1 1B (subject FX) begin
# ---- W1 1B end

# ---- W1 1C (compositor) begin
# ---- W1 1C end

# ---- W1 1D (punctuation, strobes, junctions) begin
# The junction_datamosh device card's flag. The real datamosh re-encodes the
# junction window with the incoming keyframe dropped, which needs a renderer
# prepass (asked of 1A); until it lands the card stays dark and only a
# datamosh junction written without a device renders (as the in-graph smear,
# reported "reduced"). Off by default.
W1D_DATAMOSH = os.getenv("W1D_DATAMOSH", "0").strip().lower() in (
    "1", "true", "yes", "on")
# ---- W1 1D end

# ---- W1 1E (finishing and variants) begin
# .cube LUTs are accepted up to this edge (INTERFACES_W1 §3.5; lutlib).
LUT_MAX_SIZE = 65
# make_variant_set: kinds per call (6 stay under 10 CPU-s on the agent lane).
VARIANT_MAX_KINDS = int(os.getenv("VARIANT_MAX_KINDS", "6"))
# Gate for a 1E card that ships dark (status: dark, flag: FINISH_LAB_DEVICES).
FINISH_LAB_DEVICES = os.getenv("FINISH_LAB_DEVICES", "0").strip().lower() in (
    "1", "true", "yes", "on")
# ---- W1 1E end

# ---- W1 1F (agent layer v1) begin
# suggest_devices' model pass over the kept transcript (payload, negation,
# number, contrast, emotion, profanity), cached per transcript in app_kv; the
# lexical tagger and the prosody grid run either way. Off until measured on
# production transcripts: one bounded editor-model call per new transcript,
# inside the turn that asked.
W1F_RHETORIC_LLM = os.getenv("W1F_RHETORIC_LLM", "0") == "1"
# proof_device: how long the verb waits for its preview_check renders before
# answering "still rendering" (the agent then calls wait_for_job).
W1F_PROOF_WAIT_S = float(os.getenv("W1F_PROOF_WAIT_S", "240"))
# ---- W1 1F end

# Wave 2 (worker/devices/INTERFACES_W2.md): one block per track, same rule
# as Wave 1 — a track adds its flags between its own lines only, every flag
# defaults to the inert value.
# ---- W2 2A (typesetter v2) begin
# The layout solver's time budget per phrase (seconds, 1 vCPU target 2 s).
TYPESET_SOLVE_BUDGET_S = float(os.getenv("TYPESET_SOLVE_BUDGET_S", "2.0"))
# ---- W2 2A end

# ---- W2 2B (TypeFX runtime, fonts) begin
# Brand fonts a user uploads (fonts_brand.py): the largest file accepted.
BRAND_FONT_MAX_MB = float(os.getenv("BRAND_FONT_MAX_MB", "8"))
# ---- W2 2B end

# ---- W2 2C (rhythm, syllables, lyrics) begin
# Longest user track rhythm.analyze reads (seconds).
RHYTHM_MAX_S = float(os.getenv("RHYTHM_MAX_S", "900"))
# ---- W2 2C end

# ---- W2 2D (montage, arrangement, ramps) begin
# Slowest automatic ramp floor on a source without native high frame rate
# (below it frames repeat; the planner prefers 50/60p sources).
RAMP_MIN_FACTOR = float(os.getenv("RAMP_MIN_FACTOR", "0.5"))
# ---- W2 2D end

# ---- W2 2E (library recall, story planners) begin
# Frames sampled per second of footage for model-free shot descriptors.
LIBRARY_SAMPLE_FPS = float(os.getenv("LIBRARY_SAMPLE_FPS", "1.0"))
# ---- W2 2E end

# ---- W2 2F (agent layer v2) begin
# ---- W2 2F end

# ---- W4 (beyond footage) begin
# Wave 4 (worker/devices/INTERFACES_W4.md). Every flag defaults to the inert
# value; a device whose acceptance is not met ships dark behind its flag.
# depth.small sidecar (Depth Anything V2 Small, batch lane, torch-CPU):
# keyframe rate and long edge of the depth maps; DEPTH_MODEL overrides the
# baked weights path (models/depth_anything_v2_small.json).
DEPTH_MODEL = os.getenv(
    "DEPTH_MODEL",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "models", "depth_anything_v2_vits.pth"))
DEPTH_KEYFRAME_FPS = float(os.getenv("DEPTH_KEYFRAME_FPS", "8"))
DEPTH_MAX_SIDE = int(os.getenv("DEPTH_MAX_SIDE", "518"))
DEPTH_TORCH_THREADS = int(os.getenv("DEPTH_TORCH_THREADS", "4"))
# The motion critic's rendered-frame sampling rate (frames per second it
# decodes from a render; flash analysis always reads every frame).
CRITIC_SAMPLE_FPS = float(os.getenv("CRITIC_SAMPLE_FPS", "6"))
# Track 4C: the B-roll libraries source_broll may search (comma list of
# pexels, pixabay, openverse, wikimedia, nasa, archive); empty = all that
# are configured (keyed ones need their keys).
BROLL_PROVIDERS = os.getenv("BROLL_PROVIDERS", "").strip()
# ---- W4 end

# Stock/topical b-roll search (worker/stock.py): photos are keyless via
# Openverse (Wikimedia/Flickr — real people, companies, events); video
# stock needs PEXELS_API_KEY/PIXABAY_API_KEY. Topical web VIDEO is
# find_footage (below).
STOCK_SEARCH_ENABLED = os.getenv("STOCK_SEARCH_ENABLED", "1") == "1"
# Finding real footage for a NAMED topic (worker/song_find.py,
# search_footage): the web's video search feeding fetch_url as_kind='clip'
# — the b-roll editors actually pull. Same allowlist semantics as
# find_song ("" = every user).
FIND_FOOTAGE_ENABLED = os.getenv("FIND_FOOTAGE_ENABLED", "1") == "1"
FIND_FOOTAGE_USER_IDS = os.getenv("FIND_FOOTAGE_USER_IDS", "").strip()
# Download ceiling before we know what the file is — we cannot apply a
# per-kind limit until ffprobe has seen the bytes, so this is the largest of
# them and the real ceilings are enforced after classification.
FETCH_MAX_BYTES = int(os.getenv("FETCH_MAX_BYTES", str(500 << 20)))
# Per-kind ceilings, matching backend/storage.py's upload limits so a pasted
# link and a drag-and-drop of the same file behave identically.
FETCH_CLIP_MAX_BYTES = int(os.getenv("FETCH_CLIP_MAX_BYTES", str(500 << 20)))
FETCH_AUDIO_MAX_BYTES = int(os.getenv("FETCH_AUDIO_MAX_BYTES", str(50 << 20)))
FETCH_IMAGE_MAX_BYTES = int(os.getenv("FETCH_IMAGE_MAX_BYTES", str(10 << 20)))
# Wall-clock for one fetch. Bounded well under AGENT_TURN_TIMEOUT_S so a slow
# link fails inside the turn with an honest message instead of eating the
# whole turn and timing it out.
FETCH_TIMEOUT_S = float(os.getenv("FETCH_TIMEOUT_S", "180"))
# Operator cookies for the extractor — see worker/ytaccess.py for the whole
# story (why they exist, why they expire, and the five delivery doors).
#
# Supplying cookies means the fetch runs as a logged-in YouTube account,
# which is a terms-of-service question (and puts that account at risk), not
# a technical one. Nothing here bypasses payment or DRM — it is the same
# public page a browser loads — but it should be switched on knowingly.
#
# YTDLP_COOKIES_FILE: a path (Render Secret File) — or, because that is
# what actually happened, the jar CONTENT pasted where the path belongs;
# ytaccess accepts both. YTDLP_COOKIES: content, no path pretense.
YTDLP_COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "").strip()
YTDLP_COOKIES = os.getenv("YTDLP_COOKIES", "")
# Where Render mounts Secret Files; scanned for a jar-shaped file when the
# path vars point nowhere. "" disables the scan.
YTDLP_SECRETS_DIR = os.getenv("YTDLP_SECRETS_DIR", "/etc/secrets").strip()
# app_kv key holding a jar delivered over psql ("" disables) — the door for
# an operator with database hands but no dashboard.
YTDLP_COOKIES_KV_KEY = os.getenv("YTDLP_COOKIES_KV_KEY",
                                 "ytdlp_cookies").strip()
# The bgutil PO-token script baked by the Dockerfile's POT layer. Tokens are
# the anonymous, nothing-to-rotate way to look legitimate from a datacenter
# IP; ytaccess only engages this when the directory really exists, so dev
# machines and POT=0 builds stay silently anonymous. "" disables outright.
YTDLP_POT_SERVER_HOME = os.getenv("YTDLP_POT_SERVER_HOME",
                                  "/opt/bgutil-pot/server").strip()
# Boot-time fetchability probe (worker/ytaccess.probe): one --simulate
# extraction from this box, verdict to the log and the app_kv row
# 'ytdlp_probe'. The only way to see "does YouTube serve THIS IP" without
# dashboard access. "0" skips it.
YTDLP_BOOT_PROBE = os.getenv("YTDLP_BOOT_PROBE", "1").strip()
YTDLP_PROBE_URL = os.getenv(
    "YTDLP_PROBE_URL", "https://www.youtube.com/watch?v=dQw4w9WgXcQ").strip()
# The other way past the bot wall: route ONLY the extractor through a proxy
# whose exit is a residential/mobile address (any scheme yt-dlp accepts,
# e.g. http://user:pass@host:port). No account involved, so nothing can be
# banned — the trade is a paid proxy vendor instead. Empty = direct. When
# both this and cookies are set, both apply (cookies ride the proxy).
YTDLP_PROXY = os.getenv("YTDLP_PROXY", "").strip()
# Fallback YouTube proxies, tried in order only after the whole client
# ladder through YTDLP_PROXY hit the bot wall (C1, 30 Oct 2026: the owner's
# single static ISP IP served 22-62 full downloads, then YouTube walled it
# for 1.5-2 h). Comma-separated, e.g. more static IPs or a residential
# endpoint; empty (the default) keeps exactly the single-proxy path.
YTDLP_PROXY_FALLBACK = tuple(
    p.strip() for p in os.getenv("YTDLP_PROXY_FALLBACK", "").split(",")
    if p.strip())
# yt-dlp remote components for the EJS challenge solver ("" disables).
# "ejs:github" fetches yt-dlp's own solver script; the Dockerfile ships
# deno to run it. Required for cookie-mode fetches (see YTDLP_COOKIES_FILE
# above) — the logged-in client path gates formats behind a JS challenge.
YTDLP_REMOTE_COMPONENTS = os.getenv("YTDLP_REMOTE_COMPONENTS",
                                    "ejs:github").strip()
# Alternate player clients tried, in order, after a bot-wall failure. These
# fail FAST (the challenge comes back during extraction, long before any
# bytes are downloaded), so walking a few costs seconds, not minutes — but
# the chain is still deadline-guarded in url_media._extract_with_fallback.
YTDLP_FALLBACK_CLIENTS = [
    c.strip() for c in os.getenv(
        "YTDLP_FALLBACK_CLIENTS",
        "tv,mweb|android_vr|web_safari|tv_embedded").split("|") if c.strip()]
# Ceiling on the whole bot-wall retry chain, so a pathological case cannot
# stack full download timeouts and eat the agent turn.
FETCH_RETRY_BUDGET_S = float(os.getenv("FETCH_RETRY_BUDGET_S", "75"))
# YouTube walls the proxy's address for a short while after a burst of
# downloads. When every route ended on that wall, wait this long and walk the
# primary route once more before giving the link up. 0 = no second walk.
FETCH_WALL_PAUSE_S = float(os.getenv("FETCH_WALL_PAUSE_S", "20"))
FETCH_MAX_DURATION_S = float(os.getenv("FETCH_MAX_DURATION_S", "3600"))
# A link pasted as the project's MAIN video (url_media.main_video_limits;
# indexer._import_link_source). It downloads into the batch lane's scratch
# (12.7 GB free) and is uploaded to storage before indexing starts, so the
# bytes bound is that disk with room; a 3-hour 1080p YouTube video is 2-4 GB.
# Anything longer than MAX_DURATION_S is indexed for its first MAX_DURATION_S.
LINK_IMPORT_MAX_BYTES = int(float(os.getenv("LINK_IMPORT_MAX_GB", "8"))
                            * 1024 ** 3)
LINK_IMPORT_MAX_DURATION_S = float(os.getenv(
    "LINK_IMPORT_MAX_DURATION_S", str(6 * 3600)))
LINK_IMPORT_TIMEOUT_S = float(os.getenv("LINK_IMPORT_TIMEOUT_S", "2400"))
# Resolution cap for extracted video. A 4K source is a ~10x bigger download
# and a slower render for a clip that gets composited into a 1080p timeline.
FETCH_MAX_HEIGHT = int(os.getenv("FETCH_MAX_HEIGHT", "1080"))
# Recording a live web page as video (worker/webrecord.py) — headless
# Chromium capture of a scrolling page. WEB_RECORD_ENABLED is the kill
# switch (the tool + prompt claims vanish, same contract as URL_FETCH);
# the capability also self-disables when playwright/Chromium are not baked
# into the image (webrecord.available()). Durations: MAX_DURATION_S bounds
# what the agent may ask for; WALL_S is the hard ceiling on the whole
# browse-and-capture including page load, enforced around every step.
WEB_RECORD_ENABLED = os.getenv("WEB_RECORD_ENABLED", "1") == "1"
WEB_RECORD_MAX_DURATION_S = float(os.getenv("WEB_RECORD_MAX_DURATION_S",
                                            "30"))
WEB_RECORD_WALL_S = float(os.getenv("WEB_RECORD_WALL_S", "90"))

# ── Driven demos (round 45) ──────────────────────────────────────────────
# A demo WALKTHROUGH — the browser clicks, types and scrolls through the
# product while a drawn cursor moves on screen — is a longer shot than the
# scroll-pan, and its length is decided by the steps rather than asked for
# up front. So it gets its own, larger ceilings. Both are still bounded:
# every step is individually deadline-checked against WALL_S, which is what
# actually stops a hung page from holding an agent slot.
WEB_DEMO_MAX_DURATION_S = float(os.getenv("WEB_DEMO_MAX_DURATION_S", "75"))
WEB_DEMO_WALL_S = float(os.getenv("WEB_DEMO_WALL_S", "180"))
# A runaway backstop on the script itself, not a taste limit: 24 steps is
# far more than any watchable demo, and the duration ceiling binds first.
WEB_DEMO_MAX_STEPS = int(os.getenv("WEB_DEMO_MAX_STEPS", "24"))
# Typing is recorded at human speed or the field fills instantly and reads
# as a paste. Milliseconds per character.
WEB_DEMO_TYPE_DELAY_MS = int(os.getenv("WEB_DEMO_TYPE_DELAY_MS", "55"))

# Worker tuning
TMP_DIR = os.getenv("WORKER_TMP_DIR", "/tmp/valmera")

# Scratch space a job is assumed to need, as a multiple of its SOURCE size:
# the original, plus the artifacts written beside it (proxy, wav, thumbnails,
# or the render output). 2.2x comfortably covers a final (source + an H.264
# export of a cut-down programme) and an index (source + a 540p proxy + a 16k
# mono wav). Used by storage.check_workdir_capacity to refuse a job that cannot
# fit BEFORE it gets OOM-killed — on Cloud Run TMP_DIR is RAM, so running out
# kills the container rather than raising, and the job's only epitaph is
# "Worker died and retries are exhausted".
WORKDIR_HEADROOM = float(os.getenv("WORKDIR_HEADROOM", "2.2"))
# The executor source cache is an optimisation, never a reservation on the
# whole scratch disk.  A six-hour age limit alone let one 11.5 GB source sit
# beside the next job: the second 11.5 GB final then saw only 20 GB free and
# was correctly refused by the 2.2x capacity guard.  Keep normal phone/video
# sources hot, but make unusually large files one-job downloads and cap the
# aggregate cache so an idle instance is always ready for another large job.
SOURCE_CACHE_MAX_ITEM_BYTES = int(float(os.getenv(
    "SOURCE_CACHE_MAX_ITEM_GB", "4")) * 1024 ** 3)
SOURCE_CACHE_MAX_BYTES = int(float(os.getenv(
    "SOURCE_CACHE_MAX_GB", "8")) * 1024 ** 3)
POLL_INTERVAL_S = float(os.getenv("WORKER_POLL_INTERVAL_S", "2.0"))
# The media lane runs preview + final encodes. Indexing gets its OWN lane
# (INDEX_SLOTS) so a multi-minute whisper index can never wedge interactive
# previews behind it — that starvation was the #1 cause of "I chatted and
# nothing happened" churn.
#
# Round 91: with a REMOTE executor the slots are pure HTTP waits — the ffmpeg
# runs on Cloud Run, one instance per job, and the executor scales to
# max-instances on its own. One media slot therefore serialized every render
# on the PLATFORM behind a queue the compute never needed: two users editing
# at once meant the second stared at a spinner for the whole of the first
# user's render (preview queue_wait p50 was fine and the tail was 250s+).
# Cloudflare uses separate 20-instance interactive and 8-instance batch pools,
# so dispatcher waits can match those physical ceilings. The legacy remote
# default remains 3 media + 2 index; local stays 1 + 1 where encodes genuinely
# contend for this box's CPU. These slots wait on named remote calls and do not
# run ffmpeg in the dispatcher.
_CLOUDFLARE_REMOTE_EXEC = (
    os.getenv("CLOUDFLARE_EXECUTOR_ENABLED", "0") == "1"
    and bool(os.getenv("CLOUDFLARE_EXECUTOR_URL", "").strip()))
_REMOTE_EXEC = (bool(os.getenv("REMOTE_EXECUTOR_URL", "").strip())
                or os.getenv("MODAL_EXECUTOR_ENABLED", "0") == "1"
                or _CLOUDFLARE_REMOTE_EXEC)
MEDIA_SLOTS = int(os.getenv(
    "WORKER_MEDIA_SLOTS",
    "20" if _CLOUDFLARE_REMOTE_EXEC else ("3" if _REMOTE_EXEC else "1")))
INDEX_SLOTS = int(os.getenv(
    "WORKER_INDEX_SLOTS",
    "8" if _CLOUDFLARE_REMOTE_EXEC else ("2" if _REMOTE_EXEC else "1")))
# When projects compete for the index lane, at most this many of one
# project's older/live jobs rank ahead of another project's first job. This
# is a fairness share, not a hard concurrency cap: claim_job deliberately
# releases it when no other project is queued, so a solo multi-upload project
# still uses every available lane.
INDEX_FAIR_SHARE_PER_PROJECT = max(
    1, int(os.getenv("WORKER_INDEX_FAIR_SHARE_PER_PROJECT", "2")))
# Staged clips analysed before Send, at once, across all accounts (#3203).
INDEX_AHEAD_MAX_LIVE = int(os.getenv("INDEX_AHEAD_MAX_LIVE", "2"))
# While no job of anybody's own is queued or running, this many (#555). 16 and
# 18 Dec 2026, p6839 and p6872: nobody else had a job, two clips at a time used
# about 65% of the box, and 17 of 32 had not started by Send. Simulated on the
# larger burst's measured costs (with borrowed cores, box/admission.py): 20 of
# 23 ready at Send instead of 15, the last one 4 min sooner. Two
# of the box's five batch slots stay free for whoever arrives.
INDEX_AHEAD_MAX_LIVE_IDLE = max(INDEX_AHEAD_MAX_LIVE, int(
    os.getenv("INDEX_AHEAD_MAX_LIVE_IDLE", "3")))
MEDIA_POLL_INTERVAL_S = float(os.getenv(
    "WORKER_MEDIA_POLL_INTERVAL_S", "0.5" if _REMOTE_EXEC else "2.0"))
# Round 100: 4, up from 2, and claim_job now serializes agent work PER
# PROJECT (db.claim_job) so extra slots can never race two turns onto one
# timeline. An agent turn is network waiting — the slots are nearly free —
# and on Aug 8 a real user's queued message sat 14 minutes behind another
# user's long turn while the box did nothing.  The live Render service still
# had the old WORKER_AGENT_SLOTS=2 override after this default changed, and a
# production overlap audit proved it was therefore still capped at exactly
# two.
#
# Round 101: the max(4, env) floor is GONE. 19 "Worker died and retries are
# exhausted" turns in the 3 days after slots went to 4 — the box OOMs under
# concurrent turns' native work (audio decode, tile assembly, yt-dlp), and a
# floor that forbids the operator from trading latency for survival turns a
# tuning knob into an outage. Default stays 4; the env now wins in BOTH
# directions. (Heartbeats log RSS so the next death names its number.)
# Default 2: 4 concurrent turns OOMed the box (19 then 26 "Worker died"
# agent turns in a week). Env still wins in both directions.
AGENT_SLOTS = max(1, int(os.getenv("WORKER_AGENT_SLOTS", "2")))
# Shorts planning is LLM/tool work with the same memory profile as a normal
# turn, but it has its own lane so a long podcast plan cannot occupy chat
# capacity. Keeping this configurable lets an agent-only service own it while
# a dispatcher-only service leaves it at zero through worker_lane_slots().
SHORTS_SLOTS = max(1, int(os.getenv(
    "WORKER_SHORTS_SLOTS", "8" if _CLOUDFLARE_REMOTE_EXEC else "2")))
# The agent lane's claim poll is the gap between "user hit send" and "the
# turn starts" — the first latency anyone feels, on every single message.
# 0.5s, like the MCP lane: the claim is one indexed SKIP LOCKED query.
AGENT_POLL_INTERVAL_S = float(os.getenv("WORKER_AGENT_POLL_INTERVAL_S", "0.5"))
HEARTBEAT_EVERY_S = 20

# ── MCP lane (round 49) ──────────────────────────────────────────────────────
# One `mcp_tool` row = one tool call from an OUTSIDE model (Claude in the
# user's own Claude Code session). Its own lane for two reasons: an MCP call
# must never wait behind a customer's multi-minute agent turn, and it must
# never take a slot away from one either.
#
# The lane polls far faster than the others because a human is watching: at the
# shared 2s interval, a 40-call editing session would spend over a minute
# doing nothing but waiting for the next poll. The query is a single indexed
# SKIP LOCKED update, so 4/s costs nothing. Cloudflare's isolated MCP pool has
# twenty shards for multi-card editorial runs; project locks still prevent
# concurrent writes to one timeline. The single-box default remains three.
MCP_SLOTS = int(os.getenv(
    "WORKER_MCP_SLOTS", "20" if _CLOUDFLARE_REMOTE_EXEC else "3"))
MCP_POLL_INTERVAL_S = float(os.getenv("WORKER_MCP_POLL_INTERVAL_S", "0.25"))
# An MCP call is never retried. Tools are not idempotent — a re-run of
# add_music adds a SECOND track — and the caller is a live model that can
# simply try again with what it knows.
MAX_ATTEMPTS_MCP = 1
# A project's ToolContext (downloaded proxy, parsed index, cached perception)
# is kept between calls so a session does not re-download the proxy for every
# look_at, and swept this long after its last use.
MCP_SESSION_TTL_S = float(os.getenv("WORKER_MCP_SESSION_TTL_S", "300"))
# How many projects may hold a live context at once. Two was sized for when
# each context owned a full proxy download in its work dir; the proxy now
# lives once per container in the tool media cache (worker/media_cache.py),
# so a context is mostly its parsed index. At two, a shard serving a parent's
# shorts evicted constantly and every look_at re-downloaded ~180 MB (57.6% of
# warm look_at calls fetched >50 MB). Memory pressure still evicts idle
# contexts first (MCP_MEMORY_PRESSURE_RATIO).
MCP_MAX_SESSIONS = int(os.getenv("WORKER_MCP_MAX_SESSIONS", "4"))
MCP_MEMORY_PRESSURE_RATIO = float(os.getenv(
    "WORKER_MCP_MEMORY_PRESSURE_RATIO", "0.82"))
# An MCP call that reaches the worker before its project's video finished
# analysis waits this long (polling a one-row check) for it, then returns a
# retryable PREREQUISITE outcome naming the analysis job. The backend already
# waits before enqueueing; this covers the race behind that check, so it is
# kept short — the wait holds an MCP shard.
MCP_INDEX_WAIT_S = max(0.0, min(120.0, float(os.getenv(
    "WORKER_MCP_INDEX_WAIT_S", "30"))))
# A render claimed while its source is still being analyzed goes back to the
# queue (dbx.PrerequisitePending) without spending an attempt, and claim_job
# holds it until no analysis job is live for the project. The delay is a floor
# against claim spinning; the deferral cap keeps the cycle bounded below
# MAX_CLAIMS_ABSOLUTE.
PREREQUISITE_RETRY_DELAY_S = max(1.0, min(300.0, float(os.getenv(
    "PREREQUISITE_RETRY_DELAY_S", "15"))))
PREREQUISITE_MAX_DEFERRALS = max(1, min(5, int(os.getenv(
    "PREREQUISITE_MAX_DEFERRALS", "3"))))
# Per-container on-disk LRU of immutable media the editor tools read (the
# 540p proxy behind look_at above all), keyed by storage key and independent
# of MCP context eviction. Never a reservation on scratch: an entry is only
# cached when MIN_FREE remains afterwards, and the LRU evicts to restore it.
TOOL_MEDIA_CACHE_MAX_BYTES = int(float(os.getenv(
    "TOOL_MEDIA_CACHE_MAX_GB", "2")) * 1024 ** 3)
TOOL_MEDIA_CACHE_MAX_ITEM_BYTES = int(float(os.getenv(
    "TOOL_MEDIA_CACHE_MAX_ITEM_GB", "1.5")) * 1024 ** 3)
TOOL_MEDIA_CACHE_MIN_FREE_BYTES = int(float(os.getenv(
    "TOOL_MEDIA_CACHE_MIN_FREE_GB", "1.5")) * 1024 ** 3)

# Managed S3 transfers default to ten worker threads. Each owns multipart
# buffers, so one stock upload beside a live ToolContext was enough to cross a
# 512-MiB dispatcher. Media now uploads from Modal, and the transfer itself is
# deliberately low-fan-out: bandwidth stays streaming while peak RSS becomes
# predictable.
STORAGE_MULTIPART_CONCURRENCY = max(1, int(os.getenv(
    "STORAGE_MULTIPART_CONCURRENCY", "2")))
STORAGE_MULTIPART_CHUNK_MB = max(5, int(os.getenv(
    "STORAGE_MULTIPART_CHUNK_MB", "8")))
STORAGE_MULTIPART_THRESHOLD_MB = max(
    STORAGE_MULTIPART_CHUNK_MB, int(os.getenv(
        "STORAGE_MULTIPART_THRESHOLD_MB", "16")))
# A file this big is staged only on a media worker (the dispatchers never
# hold one), and two streams are its floor there: job 144434's 3.4 GB original
# took 93 s before the render could start (#787). On the box it lands at 35
# MB/s over 2 streams and 72 MB/s over 16.
STORAGE_LARGE_DOWNLOAD_MB = max(1, int(os.getenv(
    "STORAGE_LARGE_DOWNLOAD_MB", "512")))
STORAGE_LARGE_DOWNLOAD_CONCURRENCY = max(1, int(os.getenv(
    "STORAGE_LARGE_DOWNLOAD_CONCURRENCY", "12")))
# Artifact uploads run on the media workers. Four bounded 8-MiB parts keep
# one slow B2 connection from serialising the whole preview. Downloads retain
# their existing memory/concurrency budget above.
STORAGE_UPLOAD_CONCURRENCY = max(1, min(8, int(os.getenv(
    "STORAGE_UPLOAD_CONCURRENCY", "4"))))
STORAGE_CONNECT_TIMEOUT_S = max(1.0, float(os.getenv(
    "STORAGE_CONNECT_TIMEOUT_S", "5")))
STORAGE_READ_TIMEOUT_S = max(1.0, float(os.getenv(
    "STORAGE_READ_TIMEOUT_S", "15")))

# ── Handing the model the VIDEO itself (round 83, mcp_media.py) ────────────
# Some models on the other end of MCP can watch video, not just read our
# description of it. watch_video hands them the real file. Re-encoding is the
# EXCEPTION — the proxy and the preview render are already small H.264 with
# audio, so the normal answer is a presigned URL to the object that already
# exists and these numbers never come into it.
#
# The ceiling a re-encode aims at. Never UP-scales: it is a cap, and a 540p
# proxy stays 540p.
MCP_VIDEO_HEIGHT = int(os.getenv("MCP_VIDEO_HEIGHT", "540"))
MCP_VIDEO_CRF = int(os.getenv("MCP_VIDEO_CRF", "28"))
MCP_VIDEO_PRESET = os.getenv("MCP_VIDEO_PRESET", "veryfast")
MCP_VIDEO_AUDIO_KBPS = int(os.getenv("MCP_VIDEO_AUDIO_KBPS", "96"))
# Frame rate is kept as the source has it, capped here. Dropping frames is the
# last thing to trade away: a video model reading motion needs them, and the
# bitrate ladder in mcp_media already spends the byte budget first.
MCP_VIDEO_FPS_CAP = float(os.getenv("MCP_VIDEO_FPS_CAP", "30"))
# Longest window this will RE-ENCODE in one call. Nothing to do with what can
# be watched — the untouched-object path has no limit at all — but a 40-minute
# transcode on the dispatcher holds an MCP lane for the whole run. Past this
# the answer names the number and asks for start/end.
MCP_VIDEO_MAX_ENCODE_S = float(os.getenv("MCP_VIDEO_MAX_ENCODE_S", "1800"))
# What the DEFAULT (delivery="auto") may hand over as a plain URL with no
# re-encode. Above this, a link is a bad answer nobody asked for — the caller
# has to download gigabytes before it can look — so it gets a shrunk copy
# instead. delivery="url" is the caller asking, and is not bound by this.
MCP_VIDEO_URL_MAX_MB = float(os.getenv("MCP_VIDEO_URL_MAX_MB", "512"))
# THE PROGRAM'S SOUND, handed over with its pictures (round 83f). A model
# asked "can you hear the music" and had to download the MP4 and build a
# SPECTROGRAM to answer, because the reply carried frames and no audio — and
# the reply text said "H.264 + AAC", which invited it to claim it had heard
# something it never received. MCP has an audio content type; we simply were
# not using it.
#
# mp3 because audio/mpeg is the one audio mime a client that takes audio at
# all will accept. Mono, and the bitrate falls out of the length: sound is
# CHEAP next to video — 30s at 64 kbps is 230 KB, where the same 30s of video
# was 2.9 MB — which is the whole reason this can ride in the reply when the
# video cannot.
MCP_AUDIO_OUT = os.getenv("MCP_AUDIO_OUT", "1").strip().lower() \
    not in ("0", "false", "no", "off")
#
# The numbers are chosen against the ONE thing that has actually gone wrong
# here: a payload big enough to end a session if the client stringifies it
# instead of decoding it. 48 kbps mono is comfortably enough to hear what the
# music is doing, and puts 30 seconds at ~180 KB — roughly 45k characters of
# base64 in the worst case, against the FOUR MILLION that killed the video
# blob. Raise them only if the client is known to take audio content.
MCP_AUDIO_MAX_KB = float(os.getenv("MCP_AUDIO_MAX_KB", "256"))
# Below this the music stops being music. A window longer than the budget can
# pay for at this rate gets NO audio and a sentence saying to narrow it —
# never a silently truncated or unlistenable track. At the floor the longest
# window that still gets sound is ~85s.
MCP_AUDIO_MIN_KBPS = int(os.getenv("MCP_AUDIO_MIN_KBPS", "24"))
MCP_AUDIO_MAX_KBPS = int(os.getenv("MCP_AUDIO_MAX_KBPS", "48"))

# How many pictures one MCP tool call may hand back. A look tool assembles
# its frames into ONE labeled sheet, so this is a runaway guard, not the
# frame count — that is MCP_WATCH_FRAMES.
# Physical MCP response envelope. It pages transport only: omitted images are
# retained and/or reopened by evidence/page ID; no logical request loses them.
MCP_IMAGE_PAGE_SIZE = int(os.getenv(
    "MCP_IMAGE_PAGE_SIZE", os.getenv("MCP_MAX_IMAGES", "4")))
MCP_MAX_IMAGES = MCP_IMAGE_PAGE_SIZE  # compatibility for old deployments
# Frames watch_video lays out across the window it hands over. 12 tiles on a
# 2-column sheet is the whole of a 30s program at ~2.5s apart — enough that
# nothing between them is a surprise, few enough to stay one picture.
MCP_WATCH_FRAMES = int(os.getenv("MCP_WATCH_FRAMES", "12"))

# ...and what may be PULLED ONTO THIS BOX to make that shrunk copy. Only ever
# reached by a project with no proxy yet (an index still running or failed),
# where the sole copy of the footage is the user's 4K original: downloading it
# to re-encode would fill the dispatcher's scratch disk to answer a question
# the untouched link already answers.
MCP_VIDEO_DOWNLOAD_MAX_MB = float(os.getenv("MCP_VIDEO_DOWNLOAD_MAX_MB",
                                            "2048"))

# ── Remote executor (round 38): request-based media/index compute ──────────
# The worker image runs in one of these roles, chosen by WORKER_ROLE:
#   "worker"   (default) — the always-on DISPATCHER. Polls the queue and owns
#              all retry/heartbeat/reaper/credit logic. Runs agent_turn LOCALLY
#              (it is network-bound — waiting on the LLM — so a GPU/many-core
#              box would sit idle). If REMOTE_EXECUTOR_URL is set it ships
#              index/preview/final to the executor over HTTP instead of
#              encoding them on this box; if unset it runs them locally exactly
#              as before (so this whole feature is off until you opt in).
#   "executor" — a STATELESS compute endpoint (main.py hands off to
#              http_server.serve()). Runs the SAME indexer/renderer code per
#              HTTP request. Deploy it on a scale-to-zero, many-core / GPU host
#              (Google Cloud Run: 8 vCPU, concurrency=1, min-instances=0) so a
#              fresh instance handles each render — no INDEX_SLOTS=1 queue, and
#              $0 while idle. It writes progress to the same Postgres, so the
#              studio's job-status polling is unchanged.
#   "agent_executor" — the same authenticated HTTP shell, exposing only one
#              stateful agent_turn per request on a smaller scale-to-zero
#              service. It owns credit charging and the terminal job write.
#   "mcp_executor" / "shorts_executor" — isolated orchestration surfaces.
#              They share no autoscaling capacity with Studio turns and
#              launch media work onto the specialized compute functions.
#   "batch_executor" — one Cloud Run Job execution. It receives exactly one
#              final/index row, commits it itself, then exits. Platform retries
#              stay at zero; the shared failure policy alone decides whether a
#              new application-level execution is useful.
#   "dispatcher" / "agent" — optional Render-only lane-isolation roles; the
#              default worker remains backward compatible.
WORKER_ROLE = os.getenv("WORKER_ROLE", "worker").strip().lower()
WORKER_ROLES = frozenset(("worker", "dispatcher", "agent", "executor",
                          "agent_executor", "mcp_executor",
                          "shorts_executor", "batch_executor"))


def worker_lane_slots(role=None):
    """Return the queue lanes this process is allowed to claim.

    ``worker`` preserves the historical all-in-one topology. ``dispatcher``
    owns only render/index coordination, while ``agent`` owns only the
    stateful editor lanes. The two roles may run as separate Render services
    against the same PostgreSQL queue: claim_job's SKIP LOCKED transaction and
    per-project serialization remain the source of truth across processes.

    Keeping role isolation here instead of encoding it as six dashboard env
    knobs prevents one missed variable from accidentally putting ffmpeg or
    Whisper work back on the memory-sensitive agent service.
    """
    selected = (role or WORKER_ROLE).strip().lower()
    if selected not in WORKER_ROLES:
        raise ValueError(
            f"Unknown WORKER_ROLE={selected!r}; expected one of "
            f"{', '.join(sorted(WORKER_ROLES))}")
    none = {"media": 0, "filmstrip": 0, "index": 0,
            "agent": 0, "shorts": 0, "mcp": 0}
    if selected in ("executor", "agent_executor", "mcp_executor",
                    "shorts_executor", "batch_executor"):
        return none
    if selected == "dispatcher":
        return dict(none, media=max(0, MEDIA_SLOTS),
                    filmstrip=1 if _REMOTE_EXEC else 0,
                    index=max(0, INDEX_SLOTS))
    remote_agent = bool(REMOTE_AGENT_EXECUTOR_URL) or (
        MODAL_EXECUTOR_ENABLED and "agent_turn" in MODAL_EXECUTOR_TYPES) or (
        CLOUDFLARE_EXECUTOR_ENABLED and CLOUDFLARE_EXECUTOR_URL and
        "agent_turn" in CLOUDFLARE_EXECUTOR_TYPES)
    if selected == "agent":
        return dict(none, agent=(REMOTE_AGENT_DISPATCH_SLOTS
                                if remote_agent else AGENT_SLOTS),
                    shorts=SHORTS_SLOTS,
                    mcp=max(0, MCP_SLOTS))
    effective_agent_slots = (
        REMOTE_AGENT_DISPATCH_SLOTS if remote_agent else AGENT_SLOTS)
    return dict(none, media=max(0, MEDIA_SLOTS),
                filmstrip=1 if _REMOTE_EXEC else 0,
                index=max(0, INDEX_SLOTS), agent=effective_agent_slots,
                shorts=SHORTS_SLOTS, mcp=max(0, MCP_SLOTS))


# Render sends SIGTERM on every replacement. Its service-level shutdown delay
# is configured separately (up to 300s); this process budget stays a little
# below that wire so an agent can finish the current LLM/tool step and post an
# honest partial result instead of becoming a stale-heartbeat death.
SHUTDOWN_GRACE_S = max(
    1.0, min(290.0, float(os.getenv("WORKER_SHUTDOWN_GRACE_S", "22"))))
# Dispatcher -> executor. Base URL of the Cloud Run service (no trailing path),
# e.g. https://valmera-executor-xxxx.a.run.app. Empty = run media/index locally.
REMOTE_EXECUTOR_URL = os.getenv("REMOTE_EXECUTOR_URL", "").strip().rstrip("/")

# Cheaper executor provider. Modal is invoked through its durable Function API,
# while the existing Cloud Run URLs remain a no-deploy rollback and a safe
# launch-time fallback during migration. Selection is deterministic by job id,
# so a percentage rollout never flips one retry between providers randomly.
MODAL_EXECUTOR_ENABLED = os.getenv("MODAL_EXECUTOR_ENABLED", "0") == "1"
MODAL_EXECUTOR_APP = os.getenv(
    "MODAL_EXECUTOR_APP", "valmera-executor").strip()
MODAL_EXECUTOR_ENVIRONMENT = os.getenv(
    "MODAL_EXECUTOR_ENVIRONMENT", "main").strip()
MODAL_EXECUTOR_PERCENT = max(0, min(100, int(os.getenv(
    "MODAL_EXECUTOR_PERCENT", "100"))))
# The R2 bucket is in Europe. Sample only byte-heavy compute there while the
# database-sensitive agent, health/probe, and URL-egress paths remain in the
# proven US envelope. A stable hash makes a retry stay in the same region.
MODAL_EU_PERCENT = max(0, min(100, int(os.getenv(
    "MODAL_EU_PERCENT", "10"))))
MODAL_EU_TYPES = frozenset(
    part.strip() for part in os.getenv(
        "MODAL_EU_TYPES",
        "final,index,filmstrip,frames,mcp_tool").split(",")
    if part.strip())
MODAL_EXECUTOR_TYPES = frozenset(
    part.strip() for part in os.getenv(
        "MODAL_EXECUTOR_TYPES",
        "preview,preview_check,final,index,capture,frames,track,matte,"
        "smatch,clean,stems,fetch,search,stock_acquire,ytprobe,agent_turn,mcp_tool,"
        "shorts_plan").split(",")
    if part.strip())
MODAL_CLOUD_RUN_FALLBACK = os.getenv(
    "MODAL_CLOUD_RUN_FALLBACK", "0") == "1"
REMOTE_GUARDIAN_INTERVAL_S = max(5.0, float(os.getenv(
    "REMOTE_GUARDIAN_INTERVAL_S", "15")))
# The original dispatcher remains attached to a newly accepted provider call.
# Giving the orphan guardian fresh calls too creates two observers during the
# provider's eventual-consistency window; a transient lookup can then be
# mistaken for a terminal call and fence the real executor before it starts.
# The executor commits directly through Postgres, so delaying guardian-only
# takeover does not delay normal work. A genuinely orphaned call is recovered
# after this bounded grace instead of sitting indefinitely.
REMOTE_GUARDIAN_ATTACH_GRACE_S = max(30.0, min(300.0, float(os.getenv(
    "REMOTE_GUARDIAN_ATTACH_GRACE_S", "90"))))
# A provider accepts the physical call before its id can be written to
# Postgres. During a brief database recovery the dispatcher must retry that
# same idempotent handoff, while the accepted executor waits idle behind the
# ownership fence. Both sides are deliberately bounded: this survives an
# ordinary Render recovery without turning a missing ledger write into
# indefinite work.
REMOTE_HANDOFF_PERSIST_S = max(15.0, min(600.0, float(os.getenv(
    "REMOTE_HANDOFF_PERSIST_S", "300"))))
REMOTE_HANDOFF_CONFIRM_S = max(
    REMOTE_HANDOFF_PERSIST_S + 15.0,
    min(660.0, float(os.getenv("REMOTE_HANDOFF_CONFIRM_S", "330"))))

# Cloudflare Containers primary. Queue-backed work is admitted by the bytes it
# may have to stage, not by the source video's wall-clock duration: a short EDL
# cut from a three-hour podcast is still a small render. A stable percentage
# plus a payload stamp means a retry cannot drift providers when an operator
# changes the rollout.
CLOUDFLARE_EXECUTOR_ENABLED = os.getenv(
    "CLOUDFLARE_EXECUTOR_ENABLED", "0") == "1"
CLOUDFLARE_EXECUTOR_URL = os.getenv(
    "CLOUDFLARE_EXECUTOR_URL", "").strip().rstrip("/")
CLOUDFLARE_EXECUTOR_PERCENT = max(0, min(100, int(os.getenv(
    "CLOUDFLARE_EXECUTOR_PERCENT", "100"))))
CLOUDFLARE_EXECUTOR_TYPES = frozenset(
    part.strip() for part in os.getenv(
        "CLOUDFLARE_EXECUTOR_TYPES",
        "preview,preview_check,final,index,filmstrip,agent_turn,mcp_tool,"
        "shorts_plan,capture,frames,track,matte,smatch,clean,stems,fetch,"
        "search,stock_acquire,ytprobe,mcp_media,faces,sidecar").split(",")
    if part.strip())
# Stateless synchronous tools do not own a video_jobs row. Every member is
# idempotent from the caller's perspective and is routed to a right-sized
# Cloudflare media lane rather than recursing from an orchestration container
# into Modal.
CLOUDFLARE_SYNCHRONOUS_TYPES = frozenset(
    part.strip() for part in os.getenv(
        "CLOUDFLARE_SYNCHRONOUS_TYPES",
        "capture,frames,track,matte,smatch,clean,stems,fetch,search,"
        "stock_acquire,ytprobe,mcp_media,faces,sidecar").split(",")
    if part.strip())
# ── Sidecar analysis (Wave 0 track 0A; worker/sidecars.py, INTERFACES.md §2) ─
# Model outputs (person mattes, face boxes) measured ONCE per source, in
# source space, and cached in R2 under content keys. Every sidecar job is the
# one synchronous `sidecar` kind (jobs_ext/sidecar.py -> analysis_jobs.py).
#
# The ValmeraVision lane is DARK: no new paid capacity is approved, so the
# kind runs on the existing batch lane (standard-4: RVM + YuNet baked), held
# to SIDECAR_SHARDS of its 8 shards by the Worker. Containers set
# VISION_LANE_ENABLED themselves from their binding (cloudflare/src/index.ts);
# the dispatcher's env flips it only after the owner approves the lane.
VISION_LANE_ENABLED = os.getenv("VISION_LANE_ENABLED", "0") == "1"
# Mirrors SIDECAR_SHARDS in cloudflare/src/index.ts: chunk calls are spread
# over exactly these batch shards (remote._sidecar_nonce picks the slot).
SIDECAR_SHARDS = max(1, min(8, int(os.getenv("SIDECAR_SHARDS", "3"))))
# Concurrent sidecar calls one process keeps in flight (its launcher pool).
SIDECAR_MAX_INFLIGHT = max(1, min(16, int(os.getenv(
    "SIDECAR_MAX_INFLIGHT", str(SIDECAR_SHARDS)))))
# Prefetch (after index: faces; after make_shorts ranking: the person matte
# of the top shorts' kept ranges). OFF in Wave 0: nothing reads a sidecar
# until a consumer ships (YUNET_KEEPOUT below, Wave 1 devices), and an unread
# analysis is batch time spent for nothing. Faces also prefetch whenever
# YUNET_KEEPOUT is on, so that single flip is enough to make keep-out use them.
SIDECAR_PREFETCH = os.getenv("SIDECAR_PREFETCH", "0") == "1"
SIDECAR_PREFETCH_TOP_SHORTS = max(0, min(10, int(os.getenv(
    "SIDECAR_PREFETCH_TOP_SHORTS", "3"))))
# The budget a FINAL render passes to sidecars.wait for pending sidecars
# before degrading (ROADMAP A1; read by the Wave 1 consumers); previews
# pass 0. VALMERA_SIDECAR_DIR (read by sidecars.py itself) points the store
# at a local directory in development and tests.
SIDECAR_FINAL_WAIT_S = max(0.0, min(90.0, float(os.getenv(
    "SIDECAR_FINAL_WAIT_S", "90"))))
# A failed chunk is not retried before this (a fresh ensure() after it is a
# new attempt pair); version skew clears sooner because a deploy converges.
SIDECAR_FAILED_RETRY_S = float(os.getenv("SIDECAR_FAILED_RETRY_S", "21600"))
SIDECAR_SKEW_RETRY_S = float(os.getenv("SIDECAR_SKEW_RETRY_S", "600"))
# ONNX threads per sidecar child (0 = onnxruntime's default: every core of
# the lane, which is right for one chunk per standard-4 shard).
SIDECAR_ORT_THREADS = max(0, int(os.getenv("SIDECAR_ORT_THREADS", "0")))
# YuNet (OpenCV Zoo, MIT, 0.23 MB; worker/models/yunet.json) is baked into
# every image by worker/models/bake.py.
YUNET_MODEL = os.getenv(
    "YUNET_MODEL",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "models", "face_detection_yunet_2023mar.onnx"))
# keepout.face_track reads ready faces.yunet sidecars before the index's
# cascade samples. Off until AT-0A-4 is accepted; the round lead flips it.
YUNET_KEEPOUT = os.getenv("YUNET_KEEPOUT", "0") == "1"
# Shared tier of the motion-graphic clip cache (worker/clip_store.py,
# R2 prefix motion-clips/). Best effort. OFF by default until the bucket has
# its 90-day lifecycle rule for motion-clips/ and sidecars/ (WAVE0_RELEASE
# §5; `wrangler r2 bucket lifecycle add`, never `set`): without it shared
# clips (~4 MB each) grow storage with no bound and outlive project and
# account deletion. Set CLIP_STORE_ENABLED=1 on the lanes once the rule is in.
CLIP_STORE_ENABLED = os.getenv("CLIP_STORE_ENABLED", "0") == "1"
CLIP_STORE_DIR = os.getenv("VALMERA_CLIP_STORE_DIR", "").strip()
CLIP_STORE_MAX_BYTES = int(float(os.getenv(
    "CLIP_STORE_MAX_BYTES", str(256 * 1024 * 1024))))
# Observe an accepted call through its startup phase, then reconnect through
# the named status route. A Worker deployment can abandon a Durable Object
# handler after it records `starting` but before it sends `/run`; waiting the
# full MCP lease for that provably pre-compute state made a trivial get_edl
# appear hung. Long productive calls continue through status.
CLOUDFLARE_START_OBSERVATION_S = max(30.0, min(300.0, float(os.getenv(
    "CLOUDFLARE_START_OBSERVATION_S", "180"))))
# A capacity refusal occurs before Cloudflare accepts the call, so it is safe
# to return the queue item and try a different deterministic claim identity.
# Delay the new claim so a burst does not spin through every identity while
# the original shard pool is still full. The absolute-claim ceiling remains
# the final bound even if an operator raises this value.
CLOUDFLARE_BUSY_RETRY_DELAY_S = max(1.0, min(120.0, float(os.getenv(
    "CLOUDFLARE_BUSY_RETRY_DELAY_S", "20"))))
CLOUDFLARE_BUSY_MAX_DEFERRALS = max(1, min(
    10, int(os.getenv("CLOUDFLARE_BUSY_MAX_DEFERRALS", "5"))))
# A refused admission has done no editing or media work. Wait within the
# existing fenced claim before spending another queue admission; MCP calls
# deliberately share a project shard and a new claim cannot move that shard.
CLOUDFLARE_BUSY_WAIT_S = max(0.0, min(300.0, float(os.getenv(
    "CLOUDFLARE_BUSY_WAIT_S", "120"))))
# Before that wait, a queue-backed job whose shard is busy hops to an
# alternate identity that lands on a shard not yet refused (remote.py
# _busy_hop_slot): immediately for media/index work, after this long for an
# MCP tool, whose project shard keeps its warm session (proxy, index).
CLOUDFLARE_MCP_BUSY_HOP_AFTER_S = max(0.0, min(120.0, float(os.getenv(
    "CLOUDFLARE_MCP_BUSY_HOP_AFTER_S", "15"))))
# An id-less synchronous child (fetch_url, stock acquisition, frames) has no
# queue lease to defer. Its "shard is busy" 429 stored nothing under the
# refused call id, so it retries on a fresh identity (and therefore another
# shard) this many times with jittered backoff (~0.5-6 s) before failing.
CLOUDFLARE_SYNC_BUSY_RETRIES = max(0, min(5, int(os.getenv(
    "CLOUDFLARE_SYNC_BUSY_RETRIES", "3"))))
# "There is no container instance that can be provided to this durable
# object": the Containers runtime searched ~30 s for an instance and found
# none, before any /run. Nothing ran, so the dispatcher retries the same
# claim under fresh Durable Object identities (another shard of the lane,
# then another suitable lane) with jittered backoff, for at most this many
# extra launches inside this window, before the fenced fallback (where
# enabled) or an honest retryable failure. Each refusal itself takes 30 s or
# more, so the window, not the count, is the usual bound.
CLOUDFLARE_CAPACITY_WAIT_S = max(0.0, min(600.0, float(os.getenv(
    "CLOUDFLARE_CAPACITY_WAIT_S", "150"))))
CLOUDFLARE_CAPACITY_RETRIES = max(0, min(8, int(os.getenv(
    "CLOUDFLARE_CAPACITY_RETRIES", "4"))))
# A queue-backed media job whose every capacity route was refused goes back
# to the queue this many times without spending its attempt (nothing ran).
# MCP tools and Studio turns have a live caller and report it instead.
CLOUDFLARE_CAPACITY_MAX_DEFERRALS = max(0, min(3, int(os.getenv(
    "CLOUDFLARE_CAPACITY_MAX_DEFERRALS", "3"))))
# Render and Cloudflare publish independently. Source/image mismatch is
# proven pre-compute admission, so retain the same heartbeated queue lease
# across a bounded rollout window instead of burning retries/reuploads.
# Two skews share this wait:
#   * container image skew: the containers' rollout_active_grace_period is
#     300 s, so a healthy image rollout converges inside this window;
#   * source skew (_cloudflare_preflight): Render auto-deploys the dispatcher
#     while deploy-cloudflare-executor.yml still builds two images and then
#     polls each lane up to 8 x 75 s, so this skew can outlast 300 s.
# The old 1800-s wait held 15 jobs for thirty minutes each and then failed
# them anyway when a release stalled. After this window the job ends with an
# explicit retryable "deploy in progress" outcome (nothing ran, so a retry is
# safe). A queue-backed media job is first returned to the queue up to
# CLOUDFLARE_ROLLOUT_MAX_DEFERRALS times without consuming an attempt, so a
# slow source rollout gets another full window and cannot spend a final's
# single real retry; MCP tools and Studio turns report it to their caller.
#
# Oct 2026: source skew no longer refuses work at all when the Worker
# advertises the skew guard (worker/skew_guard.py); only jobs an executor's
# own release cannot run wait here, and container-image skew no longer
# refuses guarded containers. What remains waits longer and is returned to
# the queue for every job type (MCP tools and Studio turns included: nothing
# ran, so a later claim is safe), so a slow rollout is a delay, never a
# "Deploy in progress" failure. Review (15 Oct): pushes queue behind each
# other in the deploy workflow's concurrency group, so push-to-converged
# reached 62 min (Run 103) and 6 of the last 38 good deploys took over
# 40 min; 1200 s in-claim x (1 + 3 deferrals) = 80 min covers every one.
# Only a job the older release cannot run (worker/skew_guard.py) waits.
CLOUDFLARE_ROLLOUT_WAIT_S = max(0.0, min(1800.0, float(os.getenv(
    "CLOUDFLARE_ROLLOUT_WAIT_S", "1200"))))
CLOUDFLARE_ROLLOUT_MAX_DEFERRALS = max(0, min(3, int(os.getenv(
    "CLOUDFLARE_ROLLOUT_MAX_DEFERRALS", "3"))))
# A launch whose request ended without an answer and that its Durable Object
# has still not stored after this long never reached it. The dispatcher asks
# the shard to fence that call id (a later arrival is refused) and relaunches
# the claim on a new identity, instead of waiting out the call's whole lease
# (six hours for an MCP render_preview on Oct 12).
CLOUDFLARE_MISSING_FENCE_S = max(30.0, min(600.0, float(os.getenv(
    "CLOUDFLARE_MISSING_FENCE_S", "60"))))
# Dead-call detection. A Cloudflare call whose /run response was lost is
# `unknown`: its Python process may still be working, and it heartbeats
# video_jobs/remote_executions every HEARTBEAT_EVERY_S (20 s) while it does.
# When neither row has been refreshed for this long (nine missed beats),
# or the executor recorded a terminal state, or the queue lease moved on,
# the dispatcher asks the shard to fence (destroy) the container and fail the
# call: reads and media retry, mutations report "outcome unknown". The
# Durable Object independently requires 120 s of disconnection first.
CLOUDFLARE_DEAD_CALL_STALE_S = max(120.0, min(1800.0, float(os.getenv(
    "CLOUDFLARE_DEAD_CALL_STALE_S", "180"))))
# A stale heartbeat is absence of evidence, and a PostgreSQL outage makes
# every live executor look stale: the dispatcher's first query after the
# database returns can land before the executor's heartbeat thread has
# reconnected (it sleeps HEARTBEAT_EVERY_S between beats, a beat stuck on a
# dead socket can take ~60 s to fail, then up to 10 s to reconnect). So a
# heartbeat-only death is abandoned only when a second stale reading comes
# at least this long after the first, with no fresh reading in between.
# Positive records (failed/cancelled executor, moved lease, finished job)
# need no confirmation.
CLOUDFLARE_DEAD_CALL_CONFIRM_S = max(30.0, min(600.0, float(os.getenv(
    "CLOUDFLARE_DEAD_CALL_CONFIRM_S", "90"))))
CLOUDFLARE_MODAL_FALLBACK = os.getenv(
    "CLOUDFLARE_MODAL_FALLBACK", "0") == "1"

# ── The owner's render box (box/admission.py; routing: box_routing.py) ─────
# No fallback provider: a box job waits for room and is never failed for
# capacity. It waits inside its claim this long (lease re-checked, dispatcher
# heartbeats), then returns to the durable queue unspent (db.defer_box_wait)
# and is claimed again in queue order.
# Inside the box's slot containers (box/host/slot.env): every synchronous
# child returns to the box's own admission (box_routing.route_all).
_BOX_ROUTE_ALL = (os.getenv("BOX_ROUTE_ALL") == "1"
                  and bool(os.getenv("BOX_EXECUTOR_URL", "").strip()))
BOX_INCLAIM_WAIT_S = max(60.0, float(os.getenv("BOX_INCLAIM_WAIT_S", "1800")))
# How long one launch may wait in admission's own priority queue before it
# answers "no room yet" (below the 180-s launch observation, so the answer
# arrives on the launch request; the dispatcher asks again at once).
BOX_ADMISSION_WAIT_S = max(5.0, min(170.0, float(os.getenv(
    "BOX_ADMISSION_WAIT_S", "150"))))
# One owner alarm when a single job has waited this long for a box slot.
BOX_ALARM_AFTER_S = float(os.getenv("BOX_ALARM_AFTER_S", "600"))
# Stops only a pathological loop: 2,000 in-claim waits is weeks of waiting.
BOX_MAX_WAIT_DEFERRALS = max(1, int(os.getenv(
    "BOX_MAX_WAIT_DEFERRALS", "2000")))
# A box job refused for scratch space waits for the shared disk to free up
# (remote._box_scratch_wait) unless it needs more than this many GB, which
# no box (150 GB disk, 20 GB admission floor) could ever give one job.
BOX_SCRATCH_MAX_GB = float(os.getenv("BOX_SCRATCH_MAX_GB", "100"))
CLOUDFLARE_MAX_INPUT_BYTES = int(os.getenv(
    "CLOUDFLARE_MAX_INPUT_BYTES", str(4 * 1024 ** 3)))
# Indexing uses standard-4 (20 GiB disk), not the interactive render tier.
# Keep a bounded admission ceiling and the download-time free-space check
# (including WORKDIR_HEADROOM); accepting a 4.86-GB recording must not require
# enabling an otherwise retired provider or moving compute onto Render.
CLOUDFLARE_MAX_INDEX_INPUT_BYTES = max(1, int(os.getenv(
    "CLOUDFLARE_MAX_INDEX_INPUT_BYTES", str(8 * 1024 ** 3))))
# INDEX SCRATCH (25 Oct 2026, project 4746). A downloaded original costs its
# own size times WORKDIR_HEADROOM (2.2x: the copy plus the proxy and wav
# beside it). The 8-GiB stream threshold above assumed that a standard-4's
# 20 GB disk is all scratch, but the batch image itself occupies about 8 GB:
# a fresh batch container reports 11.8 GB free. Everything from ~5.0 to
# 8 GiB was therefore too big to download and too small to stream, and a
# paying customer's 7.6-GB stream VOD failed three times in 20 seconds
# ("needs about 15.5 GB ... only 11.8 GB is free").
#
# Large videos now stay in object storage from INDEX_STREAM_MIN_BYTES up:
# ffmpeg range-reads the presigned original, and scratch holds only what the
# index writes (the bounded proxy, the 16-kHz wav and its FLAC, tiles and
# frames), computed from the probed duration rather than from the source's
# size. A download of a source below the threshold needs at most 2.2 x 2 GiB
# = 4.7 GB, which fits every media lane.
INDEX_STREAM_MIN_BYTES = max(1, int(float(os.getenv(
    "INDEX_STREAM_MIN_GB", "2")) * 1024 ** 3))
# Indexing never stages the source above the threshold, so its own size is
# no longer what bounds it (duration is: MAX_DURATION_S). The upload cap
# (MAX_UPLOAD_GB) is the product's limit; this is what the index path is
# built and tested for.
INDEX_STREAM_MAX_BYTES = max(1, int(float(os.getenv(
    "INDEX_STREAM_MAX_GB", "20")) * 1024 ** 3))
# Proxy video bitrate ceiling for a streamed source (kbps), and the floor the
# indexer may lower it to when a long source would not otherwise fit the
# lane's free scratch. 540p at 1.5 Mbps is still a clean player and preview
# proxy; finals always render from the original.
INDEX_STREAM_PROXY_MAXRATE_KBPS = 4000
INDEX_STREAM_PROXY_MIN_KBPS = 1500
INDEX_STREAM_PROXY_AUDIO_KBPS = 128
# Filmstrip tiles, spatial samples and transcription scratch: bounded by
# sample budgets, not by duration.
INDEX_STREAM_FIXED_SCRATCH_BYTES = 512 * 1024 ** 2
# Visual-evidence frames (640 px JPEGs, about three per shot and one per
# sentence) and their contact sheets DO grow with duration: a 66-min stream
# clip (job 108932) decoded 3,300 frames into 416 sheets, roughly 0.3 GB an
# hour. Budget them at 512 MiB an hour.
INDEX_STREAM_FRAME_BYTES_PER_HOUR = 512 * 1024 ** 2
# A computed need is a measurement, not a multiple of the source, so its
# margin is small (VBV overshoot, container overhead).
INDEX_STREAM_SCRATCH_MARGIN = 1.2
# On a MEMORY-backed workdir (Cloud Run's tmpfs) every scratch byte is RAM
# that ffmpeg's decoders, the encoder and the transcription model also need.
INDEX_STREAM_RAM_RESERVE_BYTES = 3 * 1024 ** 3


def index_source_should_stream(kind, source_bytes):
    """Index this upload from object storage instead of a local copy."""
    try:
        size = int(source_bytes or 0)
    except (TypeError, ValueError):
        return False
    # An operator who lowers the download ceiling below the threshold still
    # gets streaming above it (never a refusal in between).
    threshold = min(INDEX_STREAM_MIN_BYTES, CLOUDFLARE_MAX_INDEX_INPUT_BYTES)
    ceiling = max(INDEX_STREAM_MAX_BYTES, int(MAX_UPLOAD_GB * 1024 ** 3))
    return kind in {"original", "video_clip"} and threshold < size <= ceiling


def index_stream_scratch_bytes(duration_s, has_audio=True, proxy_kbps=None):
    """Scratch bytes a streamed index writes, from what it actually writes.

    The proxy is bounded by its encoder (-maxrate, -bufsize = 2x maxrate),
    plus 128-kbps AAC. The wav is 16-kHz mono s16 (32,000 B/s) and the FLAC
    sent to transcription is never larger (it falls back to the wav when it
    would be). Evidence frames and sheets scale with duration; tiles and
    spatial samples do not. faststart moves the moov atom in place, so the
    proxy is never held twice. Margins are applied by the caller.
    """
    seconds = max(0.0, float(duration_s or 0))
    kbps = float(proxy_kbps or INDEX_STREAM_PROXY_MAXRATE_KBPS)
    audio_kbps = INDEX_STREAM_PROXY_AUDIO_KBPS if has_audio else 0
    proxy = seconds * (kbps + audio_kbps) * 1000 / 8 + 2 * kbps * 1000 / 8
    wav = 2 * seconds * 32000 if has_audio else 0
    frames = seconds / 3600 * INDEX_STREAM_FRAME_BYTES_PER_HOUR
    return int(proxy + wav + frames + INDEX_STREAM_FIXED_SCRATCH_BYTES)


# Long sources are usually edited into short, sparse output ranges. Feeding
# ffmpeg a presigned R2 URL lets it range-read those windows instead of making
# every parallel Container stage the same multi-hour proxy in full.
CLOUDFLARE_STREAM_SOURCE_MIN_DURATION_S = max(0.0, float(os.getenv(
    "CLOUDFLARE_STREAM_SOURCE_MIN_DURATION_S", "3600")))
CLOUDFLARE_STREAM_SOURCE_MIN_BYTES = max(0, int(os.getenv(
    "CLOUDFLARE_STREAM_SOURCE_MIN_BYTES", str(512 * 1024 ** 2))))
# The render box (execution_provider "box") has its own disk (about 58 GB
# free) and fetches R2 at 20+ MB/s, so it stages a source in full up to this
# size and range-reads only bigger ones. Range reads cost one HTTPS
# connection per seek, and a source whose audio and video sit far apart in
# the file makes ffmpeg seek between them on every chunk: P0 #60 (31 Oct,
# preview 126723) opened 184 connections for 3 s of a 1.1 GB original and
# spent 817 s on a 32 s approval preview, so the First cut gave up at 900 s.
BOX_STREAM_SOURCE_MIN_BYTES = max(0, int(os.getenv(
    "BOX_STREAM_SOURCE_MIN_BYTES", str(8 * 1024 ** 3))))
# Optional operator emergency brake. Zero means no duration gate. Cloudflare
# has resource ceilings, not a one-hour media-duration limit; staged bytes and
# the executor's own disk/memory checks are the meaningful admission signals.
CLOUDFLARE_MAX_SOURCE_DURATION_S = float(os.getenv(
    "CLOUDFLARE_MAX_SOURCE_DURATION_S", "0"))

# Atomic compute-ownership switch. Queue producers stamp this value into each
# new job, and executors honor the stamp rather than the deployment's current
# environment. Consequently a rollback affects only jobs created after the
# switch; an in-flight edit, render, or index always finishes under the owner
# that accepted it. Unstamped historical rows are legacy by definition.
EXECUTION_POLICY_MODE = os.getenv(
    "EXECUTION_POLICY_MODE", "legacy").strip().lower()
if EXECUTION_POLICY_MODE not in {"legacy", "redesign"}:
    raise RuntimeError(
        "EXECUTION_POLICY_MODE must be 'legacy' or 'redesign'")


def execution_policy_for(job_or_payload=None):
    """Return the immutable execution owner stamped on a queue payload."""
    value = job_or_payload or {}
    if isinstance(value, dict) and isinstance(value.get("payload"), dict):
        value = value["payload"]
    mode = (value.get("execution_policy") if isinstance(value, dict)
            else None)
    mode = str(mode or "legacy").strip().lower()
    return mode if mode in {"legacy", "redesign"} else "legacy"


EXECUTION_CLASS_BY_JOB_TYPE = {
    "agent_turn": "orchestration",
    "mcp_tool": "orchestration",
    "shorts_plan": "orchestration",
    "stock_acquire": "egress",
    "fetch": "egress",
    "search": "egress",
    "ytprobe": "egress",
    "frames": "light_media",
    "filmstrip": "light_media",
    "preview": "render",
    "preview_check": "render",
    "final": "render",
    "index": "render",
    "capture": "heavy_media",
    "track": "heavy_media",
    "matte": "heavy_media",
    "faces": "heavy_media",
    "sidecar": "heavy_media",
    "smatch": "heavy_media",
    "clean": "heavy_media",
    "stems": "heavy_media",
}


def execution_class_for(job_type):
    return EXECUTION_CLASS_BY_JOB_TYPE.get(str(job_type), "database")


def _sibling_preview_executor_url(main_url):
    """Derive Cloud Run's same-project preview service from the main URL."""
    main_url = (main_url or "").strip().rstrip("/")
    marker = "://valmera-executor-"
    if not main_url or marker not in main_url \
            or "://valmera-executor-preview-" in main_url:
        return ""
    return main_url.replace(
        marker, "://valmera-executor-preview-", 1)


def _sibling_agent_executor_url(main_url):
    """Derive the request-based agent service from the main executor URL."""
    main_url = (main_url or "").strip().rstrip("/")
    marker = "://valmera-executor-"
    if not main_url or marker not in main_url \
            or "://valmera-executor-preview-" in main_url:
        return ""
    return main_url.replace(marker, "://valmera-agent-", 1)


def _sibling_batch_executor_url(main_url):
    """Derive the right-sized request service for final/index work."""
    main_url = (main_url or "").strip().rstrip("/")
    marker = "://valmera-executor-"
    if not main_url or marker not in main_url \
            or "://valmera-executor-preview-" in main_url \
            or "://valmera-executor-batch-" in main_url:
        return ""
    return main_url.replace(marker, "://valmera-executor-batch-", 1)


# The production sibling is inferred so a Render-dashboard-only setting cannot
# silently leave every preview on the 32-GiB lane. An explicit variable still
# overrides it, and an explicitly empty value disables the preview route.
_preview_env = os.getenv("REMOTE_EXECUTOR_PREVIEW_URL")
REMOTE_EXECUTOR_PREVIEW_URL = (
    _sibling_preview_executor_url(REMOTE_EXECUTOR_URL)
    if _preview_env is None else _preview_env.strip().rstrip("/"))
# Agent turns are I/O-heavy but occasionally load enough native media state to
# kill the small always-on dispatcher. The sibling Cloud Run service runs one
# turn per request, scales to zero, and owns the terminal DB write. An explicit
# empty value is the instant rollback to local Render execution.
_agent_executor_env = os.getenv("REMOTE_AGENT_EXECUTOR_URL")
REMOTE_AGENT_EXECUTOR_URL = (
    _sibling_agent_executor_url(REMOTE_EXECUTOR_URL)
    if _agent_executor_env is None
    else _agent_executor_env.strip().rstrip("/"))

# Final/index requests retain the service lane's fast startup while using half
# the memory of the 32-GiB maximum-upload fallback. Sources too large for this
# lane receive one explicit capacity fallback to the main service in remote.py.
_batch_executor_env = os.getenv("REMOTE_EXECUTOR_BATCH_URL")
REMOTE_EXECUTOR_BATCH_URL = (
    _sibling_batch_executor_url(REMOTE_EXECUTOR_URL)
    if _batch_executor_env is None
    else _batch_executor_env.strip().rstrip("/"))


def _sibling_batch_launcher_url(main_url):
    """Derive the tiny same-project scale-to-zero Jobs launcher."""
    main_url = (main_url or "").strip().rstrip("/")
    marker = "://valmera-executor-"
    if not main_url or marker not in main_url \
            or "://valmera-executor-preview-" in main_url:
        return ""
    return main_url.replace(marker, "://valmera-batch-launcher-", 1)


# Cloud Run Jobs remain an explicit opt-in lane for non-interactive/bulk work.
# Production measurements showed ~55s of scheduler startup on two consecutive
# executions, so deriving this URL by default would save compute but violate
# the interactive speed promise. Setting the URL explicitly re-enables the
# durable Job handoff without changing code.
_batch_launcher_env = os.getenv("REMOTE_BATCH_LAUNCHER_URL")
REMOTE_BATCH_LAUNCHER_URL = (
    (_batch_launcher_env or "").strip().rstrip("/"))
REMOTE_BATCH_JOB_NAME = os.getenv(
    "REMOTE_BATCH_JOB_NAME", "valmera-batch").strip()
BATCH_POLL_INTERVAL_S = max(
    0.5, float(os.getenv("BATCH_POLL_INTERVAL_S", "2")))
# Once the turn itself is remote these are cheap HTTP-waiting threads. Five
# matches Modal's five-container ceiling; sending ten only moves the hidden
# queue from Postgres into Modal. The agent function targets one input per
# container and permits two as a short burst, so this feeds every scale-out
# lane without repacking six media-aware turns into one 2-GiB container.
# Explicit empty remote agent routing restores the memory-safe local limit.
REMOTE_AGENT_DISPATCH_SLOTS = max(
    1, int(os.getenv("REMOTE_AGENT_DISPATCH_SLOTS", "5")))
# Shared bearer secret checked by the executor (constant-time). MUST be long and
# random; the executor refuses every /run without it. Set the SAME value on both
# services. The executor still reads the job's real data from the DB — the body
# is only a job id + payload — so this guards compute/cost, not data secrecy.
REMOTE_EXECUTOR_SECRET = os.getenv("REMOTE_EXECUTOR_SECRET", "")
# Dispatcher-side HTTP timeout awaiting a remote render. Must exceed the longest
# real encode AND stay UNDER the executor's own request timeout, so that when a
# job wedges the executor kills it shortly after the dispatcher has given up —
# rather than leaving an orphan burning 8 vCPU alongside the retry.
#
# 1500 (was 3300), paired with `--timeout 1800` on the Cloud Run service.
# Two wedged finals once ran the old 3600s cap to the second, on a box billed
# per instance-second, while the longest HEALTHY job on this hardware is ~300s.
# 1500 is 5x that: generous for a real 4K final, and a wedge now costs 25
# minutes instead of an hour. On timeout the dispatcher requeues, which is safe
# because renders are idempotent and cached by fingerprint.
#
# CHANGE THE TWO TOGETHER. This is deliberately a code default rather than a
# Render env var: per-service envs for a paired constant are exactly how
# PIPELINE_VERSION drifted in July and put every project into a re-index loop.
# If you raise Cloud Run's --timeout, raise this to match; it must always be
# the smaller of the two.
REMOTE_EXECUTOR_TIMEOUT_S = int(os.getenv("REMOTE_EXECUTOR_TIMEOUT_S", "1500"))

# ONE TIMEOUT FOR EVERY JOB KIND WAS THE THING THAT CAPPED VIDEO LENGTH
# (round 57).
#
# A 20-second reel's preview and a 1-hour final are not the same wait, and
# sizing a single number for both means sizing it for the short one: 1500s is
# five minutes more than the longest healthy job we had ever SEEN, which is a
# different thing from the longest job that should be ALLOWED. Measured on the
# executor, encodes run 0.5-1.8x realtime (filters, not pixels: a 270x480
# source still took 0.93x), so an hour-long programme needs a budget in the
# thousands of seconds or it cannot finish at all — and the failure arrives
# after the user has already waited.
#
# The pairing invariant is unchanged and still load-bearing: the dispatcher
# must give up BEFORE the executor, or a wedged job is requeued while the
# original keeps burning 8 vCPU beside the retry. So every value here must stay
# under EXECUTOR_REQUEST_TIMEOUT_S, which mirrors Cloud Run's `--timeout`.
# worker/tests/test_executor_timeouts.py asserts both the ordering and that
# DEPLOY_EXECUTOR.md still documents the same number.
#
# Raising the cap back toward Cloud Run's 3600s maximum is safer than it was in
# round 48, when two wedged finals ran the old cap to the second. What changed
# is that the encodes that could wedge now run under media.run()'s stall
# watchdog (it fires on ffmpeg producing NO progress, long before any of these
# ceilings), so these are a backstop for a pathological job rather than the
# primary defence they used to be.
EXECUTOR_REQUEST_TIMEOUT_S = int(
    os.getenv("EXECUTOR_REQUEST_TIMEOUT_S", "3600"))
# Music/voice stem separation (round 97, #7 — see worker/stems.py).
# htdemucs is the quality default; the executor's 8 vCPU run it near
# realtime, and the per-source cache means each video pays separation once,
# ever. The source cap keeps one separation inside a turn's patience — a
# longer video gets an honest "up to N minutes" refusal instead of a wall.
STEMS_MODEL = os.getenv("STEMS_MODEL", "htdemucs").strip()
STEMS_MAX_SOURCE_S = float(os.getenv("STEMS_MAX_SOURCE_S", "720"))
STEMS_TIMEOUT_S = float(os.getenv("STEMS_TIMEOUT_S", "1380"))

REMOTE_EXECUTOR_TIMEOUTS = {
    # A productive turn may run for many steps even though its no-progress
    # stall window is shorter. Keep the request below Cloud Run's 3600s cap;
    # the agent executor commits the job itself, so a lost dispatcher response
    # cannot discard completed work.
    "agent_turn": int(os.getenv("REMOTE_TIMEOUT_AGENT_S", "3400")),
    # A preview is deliberately the impatient one: it renders from the 540p
    # proxy and a user is watching a spinner while it runs.
    "preview": int(os.getenv("REMOTE_TIMEOUT_PREVIEW_S", "1500")),
    # Changed-section proof reels are bounded to a few seconds of output and
    # should fail fast enough that the agent can choose another verification
    # route instead of occupying an interactive executor for 25 minutes.
    # A preview_check renders every window the agent asks to verify; a
    # 150 s program checked in ~25 windows ran past 300 s on the 2-vCPU
    # interactive lane and was killed twice for a paying MCP user (jobs
    # 110314, 110863, 25 Oct 2026). 900 s gives it room; the stall, overrun
    # and lost-lease watchdogs still stop unproductive work early, and
    # preview_check is not a synchronous child, so the MCP floor is unchanged.
    "preview_check": int(os.getenv("REMOTE_TIMEOUT_PREVIEW_CHECK_S", "900")),
    # Stem separation (round 97): demucs on CPU runs near realtime, the
    # source is capped at STEMS_MAX_SOURCE_S, and the result is cached per
    # source forever — so this bounds ONE first-ever separation per video.
    "stems": int(os.getenv("REMOTE_TIMEOUT_STEMS_S", "1500")),
    # A final renders the customer's ORIGINAL at source resolution — the one
    # job worth waiting an hour for, because the alternative is telling someone
    # their finished edit cannot be exported.
    "final": int(os.getenv("REMOTE_TIMEOUT_FINAL_S", "3400")),
    # An index is once per video and everything else waits on it.
    "index": int(os.getenv("REMOTE_TIMEOUT_INDEX_S", "3400")),
    # A web capture is bounded on the FAR side by WEB_RECORD_WALL_S (90s),
    # which covers page load, the scripted steps and the screencast. This is
    # that plus room for a Cloud Run cold start and the upload of the finished
    # mp4 — and it is the one kind a user is synchronously waiting on inside an
    # agent turn, so it must stay far below AGENT_TURN_TIMEOUT_S rather than
    # near the executor's own ceiling.
    "capture": int(os.getenv("REMOTE_TIMEOUT_CAPTURE_S", "180")),
    # Executor-side URL acquisition: bounded by FETCH_TIMEOUT_S per yt-dlp
    # attempt plus a cold start and upload. It still sits below the agent turn
    # wall because the editor is synchronously waiting for this tool call.
    "fetch": int(os.getenv("REMOTE_TIMEOUT_FETCH_S", "600")),
    "search": int(os.getenv("REMOTE_TIMEOUT_SEARCH_S", "180")),
    "ytprobe": int(os.getenv("REMOTE_TIMEOUT_YTPROBE_S", "600")),
    # Frame extraction from a stored original (round 62): dominated by the
    # executor pulling the source object from storage — a few hundred MB on
    # Cloud Run's own pipe — plus a handful of single-frame seeks. Like
    # capture, a user is synchronously inside an agent turn waiting on it, so
    # it sits far below AGENT_TURN_TIMEOUT_S (720), never near the executor's
    # ceiling.
    "frames": int(os.getenv("REMOTE_TIMEOUT_FRAMES_S", "240")),
    # Quad tracking through a takeover window (round 63): the same staging
    # cost as frames plus one linear decode of a <=5s window at 960 wide and
    # a per-frame LK pass — seconds of compute, minutes of download on a big
    # original. Synchronously inside an agent turn, same ceiling logic.
    "track": int(os.getenv("REMOTE_TIMEOUT_TRACK_S", "240")),
    # The text-behind matte (round 64): stages the 540p PROXY (small), decodes
    # one <=15s window and runs the person model on a bounded number of frames
    # (matte.SEG_BUDGET). Synchronously inside an agent turn — same ceiling
    # logic as capture/frames/track, sized for the worst budgeted window plus
    # a cold start.
    "matte": int(os.getenv("REMOTE_TIMEOUT_MATTE_S", "300")),
    # A follow's face track (Oct 2026): stages the 540p proxy and runs Haar
    # over at most follow.MAX_MEASURE_FRAMES samples with the lane's 4 vCPU
    # (follow.run_faces_job, its own budget 150 s). The tool call waits for it
    # only ~100 s and keeps its own pass, so this only bounds the child.
    "faces": int(os.getenv("REMOTE_TIMEOUT_FACES_S", "240")),
    # The takeover's guided content-lock (round 65d): stages the host clip's
    # original plus the handoff recording, extracts a handful of frames and
    # runs one SIFT match. Synchronously inside an agent turn — same ceiling
    # logic as frames/track.
    "smatch": int(os.getenv("REMOTE_TIMEOUT_SMATCH_S", "240")),
    # The erase/repaint pass (round 67): decodes + re-encodes every frame of
    # the ORIGINAL (bounded by CLEAN_MAX_SOURCE_S / CLEAN_MAX_MPX_SECONDS),
    # optionally chained with the cursor pass. Synchronously inside an agent
    # turn, so it must stay under AGENT_TURN_TIMEOUT_S (720) with margin for
    # the turn's other steps.
    "clean": int(os.getenv("REMOTE_TIMEOUT_CLEAN_S", "600")),
    # Sidecar analysis (Wave 0 track 0A): one call measures a group of
    # source chunks — a person-matte chunk is <=15 s at <=30 fps (~60 s of
    # RVM on a standard-4 shard), a faces group ~10 min of footage at 10 fps.
    # Prefetch and device writes never wait on it (sidecars.ensure returns at
    # once); this bounds one call, and stays under the MCP child budget.
    "sidecar": int(os.getenv("REMOTE_TIMEOUT_SIDECAR_S", "900")),
}


def executor_timeout_for(job_type):
    """Dispatcher-side HTTP timeout for one job kind."""
    return REMOTE_EXECUTOR_TIMEOUTS.get(job_type, REMOTE_EXECUTOR_TIMEOUT_S)


# Cloudflare's named Durable Object call remains reconnectable and its
# HTTP-triggered Worker has no fixed wall-time limit. Keep interactive tools
# impatient, while index/final/orchestration can legitimately outlive the
# retired Cloud Run request ceiling.
CLOUDFLARE_EXECUTOR_TIMEOUTS = {
    # Canvas previews prepare selected windows from original clips, unlike
    # main-source previews that can use an existing proxy. A progressing
    # ten-minute 4K assembly exceeded the old 25-minute admission budget.
    # A complete long-form preview needs the same durable envelope as a final.
    # Each encoder has a duration-aware budget, with stall, overrun and lease
    # watchdogs; proof reels retain their short preview_check budget.
    "preview": int(os.getenv("CLOUDFLARE_TIMEOUT_PREVIEW_S", "21600")),
    "final": int(os.getenv("CLOUDFLARE_TIMEOUT_FINAL_S", "21600")),
    "index": int(os.getenv("CLOUDFLARE_TIMEOUT_INDEX_S", "21600")),
    "agent_turn": int(os.getenv("CLOUDFLARE_TIMEOUT_AGENT_S", "21600")),
    # An MCP tool is orchestration: over 15,106 calls in 14 days it took
    # p50 6 s, p99 101 s, max 907 s. The old six-hour lease meant one lost
    # /run response held its project's shard for six hours (36 wall-hours
    # in 14 days). See cloudflare_timeout_for for the synchronous-child floor.
    "mcp_tool": int(os.getenv("CLOUDFLARE_TIMEOUT_MCP_S", "1200")),
    "shorts_plan": int(os.getenv("CLOUDFLARE_TIMEOUT_SHORTS_S", "21600")),
}
# The other six-hour lanes stay as they are: their duration scales with the
# source (index p99 1,743 s / max 3,381 s; final max 3,705 s; long canvas
# previews max 2,176 s), the renderer derives its ffmpeg budget from these
# leases, and the Studio agent's 3,000 s clock excludes provider TPM sleeps.
# Dead-call detection, not a shorter lease, is what releases their lost calls.
# Room for an MCP tool's own work before and after the longest synchronous
# child call it waits on (e.g. separate_music's first `stems` separation).
CLOUDFLARE_MCP_CHILD_MARGIN_S = 240


def _cloudflare_lease_s(job_type):
    return max(executor_timeout_for(job_type),
               CLOUDFLARE_EXECUTOR_TIMEOUTS.get(job_type, 0))


def cloudflare_timeout_for(job_type):
    if job_type == "mcp_tool":
        # A parent must outlive every child it can wait on, or its lease
        # would destroy a healthy orchestrator while the child (which has its
        # own dispatcher deadline of lease + 60 s) is still working. Today
        # that floor (1,500 + 60 + 240 = 1,800 s) is above the 1,200 s
        # orchestration budget; it follows the child budgets automatically.
        child = max((_cloudflare_lease_s(kind)
                     for kind in CLOUDFLARE_SYNCHRONOUS_TYPES
                     if kind != "mcp_tool"), default=0)
        floor = child + 60 + CLOUDFLARE_MCP_CHILD_MARGIN_S if child else 0
        return max(CLOUDFLARE_EXECUTOR_TIMEOUTS.get("mcp_tool", 0), floor)
    return _cloudflare_lease_s(job_type)
# An index's work scales with the source: the box transcribes on CPU, and a
# 2.3-hour upload (8,353 s, 10 GB) needed more than the flat six-hour lease
# twice on 3 Dec 2026, so each attempt was ended at the lease and started
# again from zero (ticket #555). The lease follows the source's length,
# never below the flat one; with no duration yet, the bytes stand in at 8 Mbps.
INDEX_LEASE_S_PER_SOURCE_S = float(os.getenv("INDEX_LEASE_S_PER_SOURCE_S", "4"))
INDEX_LEASE_MAX_S = int(os.getenv("INDEX_LEASE_MAX_S", "86400"))


def index_lease_s(duration_s=0.0, total_bytes=0):
    base = cloudflare_timeout_for("index")
    try:
        source_s = float(duration_s or 0) or float(total_bytes or 0) / 1_000_000
    except (TypeError, ValueError):
        source_s = 0.0
    scaled = source_s * INDEX_LEASE_S_PER_SOURCE_S + 1800
    return int(min(max(base, INDEX_LEASE_MAX_S), max(base, scaled)))



# A proof renders every changed window, so its work scales with their summed
# length, not with a fixed reel. Measured over 30 proofs (2-14 Dec 2026): 0.4 to
# 0.65 s of work per second of proof. A 75-minute vlog's 167 pages (3,881 s)
# were ended at the flat 900 s twice for a customer who had just paid, and the
# agent told them our renderer was broken (job 145264, project 6777, #1355).
PROOF_LEASE_S_PER_PROOF_S = float(os.getenv("PROOF_LEASE_S_PER_PROOF_S", "2"))


def proof_lease_s(ranges=None):
    """The lease of one preview_check, following the seconds it renders.
    Never below the flat lease, never above a complete preview's."""
    base = cloudflare_timeout_for("preview_check")
    seconds = 0.0
    for pair in ranges or []:
        try:
            seconds += max(0.0, float(pair[1]) - float(pair[0]))
        except (TypeError, ValueError, IndexError, KeyError):
            continue
    return int(min(max(base, cloudflare_timeout_for("preview")),
                   base + seconds * PROOF_LEASE_S_PER_PROOF_S))


# A repaint works frame by frame, so its time follows the frames it is asked for,
# not the clock. Measured on the box over 34 repaints (18-22 Dec 2026): 0.026 to
# 0.08 s per 960x540 frame. A 120 fps gameplay recording was ended at the flat
# lease twice in a row, 22 minutes for nothing (job 146700, project 6907, #93).
CLEAN_LEASE_S_PER_FRAME = float(os.getenv("CLEAN_LEASE_S_PER_FRAME", "0.1"))
CLEAN_LEASE_FRAME_MPX = 960 * 540 / 1e6


def clean_lease_s(work=None, parent=None):
    """The lease of one repaint, following the frames in ``work`` ({seconds, fps,
    mpx}). Never below the flat lease. An MCP tool's own lease has to outlive
    the call it waits on, so there it stays inside the parent's."""
    base = cloudflare_timeout_for("clean")
    work = work if isinstance(work, dict) else {}
    try:
        seconds = max(0.0, float(work.get("seconds") or 0))
        # inpaint reads at most 120 fps; with no rate known that is the bound.
        fps = max(1.0, min(float(work.get("fps") or 120.0), 120.0))
        size = max(1.0, float(work.get("mpx") or 0) / CLEAN_LEASE_FRAME_MPX)
    except (TypeError, ValueError):
        seconds, fps, size = 0.0, 1.0, 1.0
    top = cloudflare_timeout_for("agent_turn") - 600
    if parent == "mcp_tool":
        top = (cloudflare_timeout_for("mcp_tool") - 60
               - CLOUDFLARE_MCP_CHILD_MARGIN_S)
    return int(min(max(base, top),
                   base + seconds * fps * size * CLEAN_LEASE_S_PER_FRAME))


# Port the executor's HTTP server binds (Cloud Run injects $PORT, default 8080).
EXECUTOR_PORT = int(os.getenv("PORT", "8080"))
# How many index artifacts (proxy, wav, thumbnails, contact sheets) are PUT to
# object storage at once. They are independent objects and every upload is
# blocked in a socket with the GIL released, so this is pure network
# concurrency — it costs no CPU on a box whose CPU is the actual bottleneck.
# Serial uploads were ~24.5s of an index (about 40% of it) and that time is
# straight off every user's wait before "your video is ready".
# Lower it if the storage provider starts rate-limiting; 1 restores the old
# sequential behaviour exactly.
UPLOAD_PARALLELISM = int(os.getenv("UPLOAD_PARALLELISM", "8"))
# Shot thumbnails extracted at once. One per shot and there can be hundreds:
# pulled serially, a real 141-shot upload spent 48s seeking before it had even
# started uploading them. Each is an independent ffmpeg seek that is mostly
# I/O and single-threaded decode, so they overlap well.
THUMB_PARALLELISM = int(os.getenv("THUMB_PARALLELISM", "4"))
STALE_AFTER_S = 120           # running + no heartbeat for this long => reclaimable
MAX_ATTEMPTS_MEDIA = 3        # first run + 2 retries
MAX_ATTEMPTS_AGENT = 1        # agent turns are not auto-retried (user can resend)
# THE BACKSTOP UNDER THE REFUNDABLE BUDGET (round 73).
#
# `attempts` is a FAIRNESS counter: release_jobs gives one back on every
# dispatcher SIGTERM, because a deploy killing a job is our fault, not the
# job's. That is right, and it stays. But it means MAX_ATTEMPTS_MEDIA bounds
# nothing on its own — a job that keeps getting caught by deploys is handed
# another life every time, and each life on the executor is a full
# FFMPEG_TIMEOUT_S of 8 vCPU.
#
# On Jul 26 2026 final job=836 ran FIVE times against a cap of three, each
# attempt burning the whole 3000s wall-clock, and 50 deploys in that week is
# what paid for it. Four jobs like it were 9.37 hours — half a $14 week.
#
# So the money question and the fairness question get separate counters:
# total_claims counts what we have PHYSICALLY SPENT running this job and is
# never given back. Sized to absorb a few genuine deploy interruptions on top
# of the three real tries, then stop for good.
MAX_CLAIMS_ABSOLUTE = int(os.getenv("MAX_CLAIMS_ABSOLUTE", "6"))

# How long a tray with NO main footage behind it must sit completely untouched
# before the reaper commits it for the user (db.rescue_abandoned_trays).
# 300s: long enough that a person picking files out of a phone gallery, or a
# slow second upload, is never committed out from under — the scan requires no
# asset activity at all in the window — and short enough that someone still
# looking at the page gets their video analyzing while they are there rather
# than never. Only ever fires on a project that has no working state to lose.
TRAY_RESCUE_AFTER_S = int(os.getenv("TRAY_RESCUE_AFTER_S", "300"))

AGENT_TEMPERATURE = 0.2
# Completion ceiling for ONE agent step. 8000 (was a hardcoded 2000).
#
# A REASONING model spends this budget before it ever reaches `content`: on
# Jul 26 2026 three turns in a row came back with completion_tokens exactly
# 2000, empty content and no tool calls — the model thought for 30-40s, hit
# the ceiling and said nothing, and the loop posted "I only reviewed the video
# — the edit was not changed" at a paying user who had just said "Well change
# it". He asked "Why not" and got the same line again. 0 of 703 grok-4.5 calls
# ever hit the cap; 3 of 113 deepseek-v4-pro calls did, and all 3 killed the
# turn. You pay only for tokens actually generated, so a high ceiling costs
# nothing on a normal step — credits, the progress-sensitive stall window and
# cycle detection bound the turn. AGENT_MAX_TOKENS_CEILING is the retry's
# second, larger try.
AGENT_MAX_TOKENS = int(os.getenv("AGENT_MAX_TOKENS", "8000"))
# 32000 (was 16000): reasoning tokens spend from the same budget, and at
# effort=max a planning step can out-think 16k before reaching content. The
# doubling retry ladder is 8k -> 16k -> 32k (two retries); tokens are billed
# only when generated, so the ceiling costs nothing on a normal step.
AGENT_MAX_TOKENS_CEILING = int(os.getenv("AGENT_MAX_TOKENS_CEILING", "32000"))
# The honesty layer's redraft. Same trap: a reasoning model that burns the
# budget thinking returns an empty redraft, which is then discarded in favour
# of the canned fallback — the user reads a non-answer twice over.
AGENT_REPLY_MAX_TOKENS = int(os.getenv("AGENT_REPLY_MAX_TOKENS", "4000"))
# Stall window, not a total turn limit. When this much time passes with no EDL
# write, successful preview or created media asset, the loop stops honestly.
# Productive work refreshes the window as often as necessary, so a complex
# edit is never cut off merely because its total wall time crossed ten minutes.
# The hard max keeps a stale 900s production env from waiting fifteen minutes
# before detecting an actually stuck turn.
AGENT_TURN_TIMEOUT_S = min(
    420.0, float(os.getenv("AGENT_TURN_TIMEOUT_S", "420")))
# Active-editing backstop for one user turn. The cost budget, no-progress
# window, exact-call idempotency, repeated-state evidence and finishing
# checkpoint are the primary loop controls. Ten minutes was too short for
# legitimate multi-asset edits and stopped them mid-treatment; this value now
# sits below the durable Modal function/dispatcher envelope and is technical
# crash containment rather than an editorial/revision quota. Fleet/provider
# capacity sleeps are recorded as wall latency but excluded from this clock.
AGENT_TURN_TOTAL_TIMEOUT_S = min(
    3000.0,
    max(600.0, float(os.getenv("AGENT_TURN_TOTAL_TIMEOUT_S", "3000"))))
# Durable continuations reset the physical execution clock, so the timeout
# above cannot by itself stop one logical user turn from creating jobs for
# many hours. Permit several productive slices for genuinely large edits,
# then hand the user the latest saved preview instead of iterating forever.
AGENT_MAX_PRODUCTIVE_SLICES = min(
    24, max(2, int(os.getenv("AGENT_MAX_PRODUCTIVE_SLICES", "8"))))
# A Studio request is NOT capped by preview renders or wall time (owner, 25
# Oct 2026; the 6-preview / 10-minute bound of 7fbab465 cut 19 of 44 fulfilled
# requests short). It works until it is fulfilled; what stops it is evidence
# of being stuck (the repeated-blocker and same-findings checks in
# agent_loop), AGENT_MAX_PRODUCTIVE_SLICES above, and the user's credits.
# The trial is no exception: its dollar cap bounds it, and a count of previews
# only stopped the work halfway. On p5518 the second attempt at the customer's
# one request was refused with the request undone (owner, 6 Nov: zero issues,
# free or paying); the preview cap and its refusal were removed (16 Nov).
# The trial turn's punch/slam lift on talking heads (trial_turn.lift_static):
# off, measured (see trial_turn.prepare); "1" turns it on.
CLAUDE_TRIAL_LIFT_TALKING = os.getenv("CLAUDE_TRIAL_LIFT_TALKING", "0") == "1"
# Q8 (30 Oct): a prepared trial turn (trial_turn.prepare did the work) renders
# its preview in code before the model's first call, so the model only
# replies (0 = the model renders, as before); every trial reply goes through
# trial_reply.finish (true, short, one next step; 0 = the reply as drafted).
CLAUDE_TRIAL_PRERENDER = os.getenv("CLAUDE_TRIAL_PRERENDER", "1") != "0"
# The story review starts while the preview renders (agent_tools, 31 Oct):
# it reads the EDL and transcript only. Off: STORY_REVIEW_PREFETCH=0.
STORY_REVIEW_PREFETCH = os.getenv("STORY_REVIEW_PREFETCH", "1") != "0"
STORY_REVIEW_COLLECT_S = float(os.getenv("STORY_REVIEW_COLLECT_S", "90"))
CLAUDE_TRIAL_REPLY_GUARD = os.getenv("CLAUDE_TRIAL_REPLY_GUARD", "1") != "0"
# Fresh turns yield while the fleet's last-60s token burn is above this —
# leave room for the next ~50K first call under the org's 200K TPM tier.
AGENT_TPM_SOFT_CAP = int(os.getenv("AGENT_TPM_SOFT_CAP", "140000"))
AGENT_TPM_WINDOW_S = int(os.getenv("AGENT_TPM_WINDOW_S", "60"))
# Hard ceiling we will not start a call into. Soft cap is the yield line;
# this is "Used + Requested" on the 429 itself.
AGENT_TPM_HARD_CAP = int(os.getenv("AGENT_TPM_HARD_CAP", "200000"))
# Tokens we assume a fresh first call will request. Admission waits until
# last-60s burn + this fits under HARD_CAP.
AGENT_TPM_CALL_RESERVE = int(os.getenv("AGENT_TPM_CALL_RESERVE", "55000"))
# The caps above are a guess at the org's tier (200K in Aug 2026). When the
# provider reports its own tokens-per-minute limit (OpenAI's
# x-ratelimit-limit-tokens header, read on every Responses-lane call), the
# fleet admission follows it instead: yield at this share of the reported
# limit, never start a call past the whole of it. Studio project 2592 (22 Oct
# 2026) sent ~123K-token prompts against the fixed 140K yield line — exactly
# one model call per minute for the whole fleet, 4,711 s of waiting in one
# turn, and not one provider 429 in the ten days around it.
AGENT_TPM_OBSERVED_SHARE = min(0.95, max(0.3, float(
    os.getenv("AGENT_TPM_OBSERVED_SHARE", "0.7"))))
AGENT_TPM_OBSERVED_MAX_AGE_S = float(
    os.getenv("AGENT_TPM_OBSERVED_MAX_AGE_S", "3600"))
PREVIEW_WAIT_TIMEOUT_S = float(os.getenv("PREVIEW_WAIT_TIMEOUT_S", "900"))
# Contact sheets on a turn that follows an existing edit. The first request of
# a project gets all of them; 20 sheets were 24k tokens on every later turn.
FOLLOW_UP_FILMSTRIP_IMAGES = int(os.getenv("FOLLOW_UP_FILMSTRIP_IMAGES", "6"))
# Output budgets: defined once in read_tools (the backend's MCP fast path
# runs the same read tools and must cut them identically).
from read_tools import (TOOL_OUTPUT_CHAR_BUDGET,  # noqa: E402,F401
                        TRANSCRIPT_CHAR_BUDGET)

# Full-index-in-context (Q1): for short videos, put the ENTIRE sentence-level
# transcript + every shot caption + all keep spans directly into the per-turn
# project state so the model never has to "remember to look" — it deletes the
# whole "never bothered to check the transcript" failure class. Long videos
# fall back to the elided summary + retrieval tools. Bounded by a char cap so a
# short-but-dense video can't blow up the prompt.
FULL_INDEX_MAX_DURATION_S = float(os.getenv("FULL_INDEX_MAX_DURATION_S", "600"))
FULL_INDEX_MAX_CHARS = int(os.getenv("FULL_INDEX_MAX_CHARS", "40000"))
# The storyboard digest the editor reads every turn (visual_index.compact_text)
# is bounded the same way. P0 #115 (1 Nov 2026): a 73-minute school report had
# 1,149 visual clusters, a 181k-character digest sent twice, so the trial's
# first call was over the Haiku context checkpoint and the request was refused
# before any edit. p90 of 30 days' indexes is 89 clusters (~14k chars), so this
# changes nothing for normal sources; longer ones keep a time-spread sample.
STORYBOARD_DIGEST_MAX_CHARS = int(os.getenv("STORYBOARD_DIGEST_MAX_CHARS", "30000"))

# A turn's budget is what the user can PAY FOR: balance + this grace. There is
# deliberately NO flat per-turn ceiling on top — the old AGENT_TURN_MAX_CREDITS
# was tuned on 16-60s clips and cut a real customer's 19-min documentary off
# mid-edit ("spend cap hit: 43.01 >= 40.0"), leaving a partial result that read
# as the agent failing. Model work scales with the footage, so a flat number
# punished long videos specifically. A free user is still bounded by their own
# small balance; a paying user gets the turn they paid for. Same 1 credit =
# $0.01 convention as billing.
AGENT_TURN_BUDGET_GRACE = float(os.getenv("AGENT_TURN_BUDGET_GRACE", "3"))
# Model prices ($/1M tokens) — the FALLBACK, for a model that model_prices.py
# does not list. Every known model is priced from its own row's `model` column
# (see model_prices.MODEL_PRICES) precisely because one turn can now run on a
# different model from another: a global constant that is right for DeepSeek is
# silently wrong for Grok, and a silent constant-factor billing error is the bug
# class this whole area keeps producing.
#
# Default = GPT-6 Luna standard pricing, verified September 23, 2026.
LLM_PRICE_IN_PER_M = float(os.getenv("LLM_PRICE_IN_PER_M", "0.10"))
LLM_PRICE_OUT_PER_M = float(os.getenv("LLM_PRICE_OUT_PER_M", "0.50"))
# Cached input ($/1M). A provider that serves a repeated prompt PREFIX from
# cache charges a fraction of a miss for it — DeepSeek $0.003625/1M (480x
# cheaper), Grok $0.30/1M (6.7x cheaper). An agent turn re-sends the same system
# prompt + ~60 tool schemas every iteration, so most input after the first step
# is a cache HIT, and billing hits at the miss rate over-charges a multi-step
# turn several-fold.
#
# DO NOT set this equal to LLM_PRICE_IN_PER_M "because provider X has no
# caching" — that is what the previous comment here said about Grok, and it was
# wrong: Grok's invoice bills cached input as its own line at $0.30/1M, and
# 86.6% of input hits it. Setting 2.0 would have re-created the exact
# over-charge that had just been fixed. Per-model rates live in
# model_prices.MODEL_PRICES; this constant only covers unlisted models, and for
# one that genuinely has no caching the reported hit count is 0, which makes the
# rate inert anyway.
# Default tracks Luna's cached-input list price ($0.01/1M — 10x cheaper
# than a miss).
LLM_PRICE_CACHED_IN_PER_M = float(
    os.getenv("LLM_PRICE_CACHED_IN_PER_M", "0.01"))

# What price_for() falls back to for a model that is not in MODEL_PRICES.
PRICE_FALLBACK = {"in": LLM_PRICE_IN_PER_M,
                  "cached_in": LLM_PRICE_CACHED_IN_PER_M,
                  "out": LLM_PRICE_OUT_PER_M,
                  "reasoning_separate": False}
# Per-image charge (1 credit = $0.01). 0.055 tracks grok-imagine-image-quality
# (see IMAGE_GEN_MODEL); if you switch IMAGE_GEN_MODEL, set this to that tier's
# real per-image price or credits drift from cost.
IMAGE_PRICE_USD = float(os.getenv("IMAGE_PRICE_USD", "0.055"))
# AI video: fal bills PER SECOND (Kling 2.5 Turbo Pro ≈ $0.35 for the first 5s
# then ~$0.07/s). cost = base + max(0, seconds - base_seconds) * per_sec. Keep
# ALL THREE in sync with the fal model page for the id in VIDEO_GEN_MODEL, or
# credits drift from real cost. (Mirrored in db.charge_turn_credits via the
# per-generation cost_usd stored on the llm_calls row.)
VIDEO_BASE_PRICE_USD = float(os.getenv("VIDEO_BASE_PRICE_USD", "0.35"))
VIDEO_BASE_SECONDS = float(os.getenv("VIDEO_BASE_SECONDS", "5"))
VIDEO_PRICE_USD_PER_SEC = float(os.getenv("VIDEO_PRICE_USD_PER_SEC", "0.07"))

# The index proxy. This is an ANALYSIS + PREVIEW artifact, not a deliverable:
# shot detection and thumbnails read it, previews render from it (at ~480p),
# the studio player streams it, and finals always go back to the ORIGINAL. It
# was encoded at 720p/CRF23, which for the 720p sources people actually upload
# is a full-quality transcode wearing a proxy's name — 894s of a 19-min video's
# 47-min index, at 0.77x realtime on one vCPU, for no resolution change at all.
# 540p is >= what previews render at and what the player needs, and costs about
# half the pixels. Set PROXY_HEIGHT=720 to restore the old output.
PROXY_HEIGHT = int(os.getenv("PROXY_HEIGHT", "540"))
PROXY_PRESET = os.getenv("PROXY_PRESET", "veryfast")
PROXY_CRF = int(os.getenv("PROXY_CRF", "25"))
# A keyframe every this many proxy frames; 0 leaves it to the encoder (x264's
# 250). Everything that reads the proxy seeks: 39 shots cost 219 core-ms each
# at x264's default and 115 at 30, for about 17% more bytes (bench/light_probe).
PROXY_KEYINT = int(os.getenv("PROXY_KEYINT", "30"))


# Round 39 — repainting burned-in text/objects out of the source (inpaint.py).
# The clean pass decodes every frame, repaints the marked rectangles and
# re-encodes, so it costs roughly a proxy encode plus the per-frame work. It
# runs INSIDE an agent turn, so the bound that matters is AGENT_TURN_TIMEOUT_S:
# past this source length the pass would be killed mid-way and the user would
# get an error instead of an edit. Above it the agent offers the honest
# alternatives (cover with blur_region, or crop the band out of frame) rather
# than starting something that cannot finish. Raise it when the clean pass
# moves onto the media executor, where it is not racing a turn timeout.
CLEAN_MAX_SOURCE_S = float(os.getenv("CLEAN_MAX_SOURCE_S", "600"))
# ...and the bound that DURATION alone does not express: frame area. The clean
# pass runs on the dispatcher — the smallest box in the fleet — and a 4K frame
# costs 8x a 1080p one in decode buffer, numpy working set and x264 state. Two
# real agent turns were killed outright on 2026-07-25 (a 1282x1596 erase and a
# 1440x2560 one): the container was OOM-killed, so the job did not fail, the
# WORKER died, and every other user's in-flight turn went down with it. The
# encoder is now bounded (see inpaint.clean_video) and the total work is capped
# here, so an oversized repaint is refused honestly instead of taking the
# service down. Megapixel-seconds = width*height/1e6 * duration.
CLEAN_MAX_MPX_SECONDS = float(os.getenv("CLEAN_MAX_MPX_SECONDS", "900"))
# x264 keeps `rc-lookahead` decoded frames alive at all times. At 4K that alone
# is ~1 GB per encoder before anything else. The clean pass does not need
# lookahead quality — it is re-encoding footage it just decoded.
CLEAN_X264_THREADS = int(os.getenv("CLEAN_X264_THREADS", "2"))
CLEAN_X264_LOOKAHEAD = int(os.getenv("CLEAN_X264_LOOKAHEAD", "10"))
# Frames sampled when LOOKING for burned-in text. Detection reads the proxy and
# input-seeks, so each sample is a seek, not a decode; 28 covers a caption that
# is only on screen for part of the video without making the scan noticeable.
CLEAN_DETECT_SAMPLES = int(os.getenv("CLEAN_DETECT_SAMPLES", "28"))

# ── Custom filter chains (round 96) ─────────────────────────────────────────
# The dry run encodes this many seconds of the real proxy twice — once plain
# as the control, once through the agent's chain — so a chain is validated
# against the actual footage and its COST is a measured ratio, not a guess.
CUSTOM_FILTER_PROBE_S = float(os.getenv("CUSTOM_FILTER_PROBE_S", "0.6"))
# Reject a chain whose probe costs more than this many times the control
# encode. The whole preset stylize stack runs ~3-5x; 8x admits every look a
# reasonable chain produces while refusing the minterpolate-class graphs
# that would turn a 30s preview into minutes.
CUSTOM_FILTER_MAX_COST = float(os.getenv("CUSTOM_FILTER_MAX_COST", "8.0"))
# Hard wall-clock cap on each probe run — a chain that stalls its own 0.6s
# probe would stall a render for minutes; kill it and reject with the tail
# of ffmpeg's own stderr.
CUSTOM_FILTER_PROBE_TIMEOUT_S = float(
    os.getenv("CUSTOM_FILTER_PROBE_TIMEOUT_S", "45"))

# ── The inpaint runs at the scale of the HOLE, not of the frame (round 88) ──
#
# cv2.inpaint(TELEA) reconstructs a hole by diffusing inward from its boundary.
# Its cost grows with the hole's AREA; the detail it can invent does not — past
# a few pixels from the edge it is producing smooth diffusion whatever the
# resolution. Running it at full frame scale on a big hole therefore buys
# nothing and costs everything: project 360 (Aug 5 2026) asked for a 0.9x0.45
# 'box' repaint of a 1080x1920 video — ~840,000 masked pixels, TELEA'd 330
# times, one per frame — and that single call took 425 seconds and ate the
# turn. Two earlier passes on the same footage took 120s and 162s.
#
# So the mask's area picks the scale: under the budget nothing changes (thin
# text strokes, where the boundary IS the output, keep full resolution), and a
# large fill is diffused at the resolution its own smoothness justifies and
# scaled back. Only masked pixels are ever taken from the scaled result, so
# the surrounding picture stays bit-exact either way.
INPAINT_MAX_PX = int(os.getenv("INPAINT_MAX_PX", "120000"))
INPAINT_MIN_SCALE = float(os.getenv("INPAINT_MIN_SCALE", "0.25"))

# Person-segmentation model for the text-behind matte (round 64). The ONNX
# file is baked into the image by the Dockerfile (same policy as the whisper
# model: never a runtime download). Missing file or missing onnxruntime =
# personseg.available() False = the matte builds the photometric way — the
# honest-off contract, nothing errors. On the dispatcher the model is present
# (one image, two roles) but deliberately NOT run: a forward pass per frame on
# the box that also runs agent turns is the round-60 objection, still valid —
# the matte job goes to the executor whenever one is configured.
MATTE_SEG_MODEL = os.getenv(
    "MATTE_SEG_MODEL",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "models", "u2net_human_seg.onnx"))
# RobustVideoMatting (round 69) — the PRIMARY matte model. u2net above is a
# per-frame salient-object net, and matte v6-v9 spent four rounds gating its
# frame-to-frame flicker; RVM carries recurrent state across frames, so the
# mask is temporally stable because the MODEL is, not because post-processing
# fought it. Same honest-off ladder: file missing -> u2net rung -> photometric.
MATTE_RVM_MODEL = os.getenv(
    "MATTE_RVM_MODEL",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "models", "rvm_mobilenetv3_fp32.onnx"))
# RVM runs on EVERY mask frame (that is what kills the round-68 lerp ghost —
# the mask that dimmed letters the walker had not reached yet). The budget
# bounds wall time on the executor by halving the mask RATE, never by strided
# sampling: measured 128 ms/frame at 960x540, so 500 frames is ~2 minutes
# against REMOTE_TIMEOUT_MATTE_S=300 with staging either side. A 2-8s beat
# masks at the full render rate; the 15s ceiling masks at 30 fps.
MATTE_RVM_BUDGET = int(os.getenv("MATTE_RVM_BUDGET", "500"))

PREVIEW_PRESET = os.getenv("PREVIEW_PRESET", "ultrafast")
PREVIEW_CRF = int(os.getenv("PREVIEW_CRF", "27"))
# The approval render's picture. Against ultrafast CRF 27 on customers' real edits:
# 1.1-1.2x the encode, a median 1.06x the bytes (0.96-1.93x over ten edits), and
# SSIM over the lower half of the frame, where captions live, from 0.978-0.993 to
# 0.986-0.996. ultrafast turns the deblocking filter off, which is what eats small
# type. No B-frames, because a stitched preview splices stream copies at keyframes
# (.valmera/week-1106/director/floor/F5.md).
APPROVAL_PRESET = os.getenv("APPROVAL_PRESET", "superfast")
APPROVAL_CRF = int(os.getenv("APPROVAL_CRF", "23"))

# ── The preview is a PROOF, not a deliverable (round 88) ────────────────
#
# A preview was rendered at the source's full frame and full rate: a phone
# reel is 1080x1920 @ 60fps, so every "let me check that" re-encoded 124M
# pixels a second through the whole filtergraph. Measured over 379 real
# previews: 27.3s mean, of which ENCODE is 19.2s — and it scales with the
# footage, not the edit (a 186s video: 144.6s; a 140s video: 205.5s). It is
# the single largest consumer of wall time in the product — 435 calls,
# 15,793 seconds, more than every other tool combined — and it is what
# actually spends an agent's turn budget: the turn that timed out on
# project 360 had made its edits in 95 seconds of model time.
#
# Nothing that reads a preview needs those pixels:
#   - the studio plays it in a panel a few hundred pixels wide;
#   - the AGENT reads it as contact-sheet tiles that sheets.py builds at
#     480x270 — it has never once seen a preview pixel at full size;
#   - look_at/look_at_asset sample the PROXY and the source assets, not the
#     render, so aiming and verification are untouched.
# The export is unchanged: FINAL renders stay at full frame and full rate.
#
# Capping the long edge at 1280 takes a 1080x1920 reel to 720x1280 (44% of
# the pixels) and 60fps to 30 (half the frames) — ~4.4x less throughput for
# a picture the reader cannot tell apart. W/H flow into the whole graph
# (ASS PlayRes, watermark geometry, text sizes, zoom viewports), so every
# element scales with the frame and the preview stays a true proof of the
# edit. Set PREVIEW_MAX_LONG_EDGE=0 to render previews at source size.
PREVIEW_MAX_LONG_EDGE = int(os.getenv("PREVIEW_MAX_LONG_EDGE", "1280"))

# Round 98: speculative previews. After a step that landed writes the loop
# starts the encode immediately so it overlaps the next model call; the
# agent's own render_preview then ADOPTS the running job (see
# db.pending_preview_job) instead of enqueueing a second encode. MAX bounds
# wasted encodes on a turn that keeps writing version after version —
# stitching keeps each one cheap, but not free.
# Intermediate speculative encodes produced 52 previews across five projects,
# most obsolete before completion. Batch first; speculative work remains
# capped because obsolete background encodes are waste, while explicit writes
# and requested previews remain available for the whole turn.
SPECULATIVE_PREVIEWS = os.getenv("SPECULATIVE_PREVIEWS", "0") == "1"
SPECULATIVE_PREVIEWS_MAX = min(
    1, max(0, int(os.getenv("SPECULATIVE_PREVIEWS_MAX", "1"))))
# The height a preview is actually WRITTEN at. This number is not new — the
# graph has always ended with `scale=-2:min(480,...)` — but it lived as a
# literal at the end of the filter chain, which meant every filter before it
# ran at the SOURCE proxy's height and had its work thrown away. Declared here
# and applied in renderer.preview_geometry so one cap decides the size, and
# the filters run at the size that ships. Set to 0 to render previews at the
# long-edge cap alone. See preview_geometry for the measurement (25%).
PREVIEW_MAX_HEIGHT = int(os.getenv("PREVIEW_MAX_HEIGHT", "480"))
PREVIEW_MAX_FPS = float(os.getenv("PREVIEW_MAX_FPS", "30"))
# A long programme's draft preview (B4, 16 Nov 2026): p5857's 59-minute cut
# spent 332-694 s per preview job and one turn spent ~35 min in six of them.
# From this programme length the draft is drawn at PREVIEW_LONG_MAX_HEIGHT;
# the approval render and the final export keep their sizes.
PREVIEW_LONG_PROGRAM_S = float(os.getenv("PREVIEW_LONG_PROGRAM_S", "1200"))
PREVIEW_LONG_MAX_HEIGHT = int(os.getenv("PREVIEW_LONG_MAX_HEIGHT", "360"))
# From this rendered length a render runs its picture and its sound as two
# ffmpeg processes at once from the same graph (renderer._split_av_render,
# ticket #419: one filtergraph thread carried both). 0 turns it off.
SPLIT_AV_RENDER_S = float(os.getenv("SPLIT_AV_RENDER_S", "600"))
# The approval render: what a First cut and a Studio request's complete preview
# are, read from the original. A trial account only ever sees a preview, because
# export is the paywall, and previews carry no mark, so for an account that has
# not paid the frame stays inside this box in either orientation: 720x1280 at
# most, and a square or 4:5 frame no bigger than its 720 short edge. A clean HD
# file handed to an unpaid account would end the paywall.
# A Studio request's complete preview is the approval render, up to this long a
# programme and this many gigapixels of source to decode, which is 128 s of
# 1080p30 or 32 s of 4K30 (agent_tools._deliverable_quality). A 52 s edit of a
# 2160x3840 50 fps phone clip, 22 gigapixels, cost 477 CPU seconds at approval
# against 15 as a draft (.valmera/week-1106/director/floor/F5.md).
TYPED_APPROVAL_MAX_S = float(os.getenv("TYPED_APPROVAL_MAX_S", "180"))
TYPED_APPROVAL_MAX_GPX = float(os.getenv("TYPED_APPROVAL_MAX_GPX", "8"))
# Seconds of a 2-vCPU slot per gigapixel of kept source, for the fastest
# approval render of 60 days that finished (job 144318: 2.83; most run 4-12).
# renderer._approval_outruns_its_budget: an approval render that needs more than
# its time limit even at this rate is drawn from the proxy at once (#419).
APPROVAL_MIN_S_PER_GPX = float(os.getenv("APPROVAL_MIN_S_PER_GPX", "2.8"))
APPROVAL_MAX_LONG_EDGE = int(os.getenv("APPROVAL_MAX_LONG_EDGE", "1280"))
APPROVAL_MAX_SHORT_EDGE = int(os.getenv("APPROVAL_MAX_SHORT_EDGE", "720"))

# Complete-preview perception budget. Unlike the legacy 3x3 overview, these
# frames are selected from authored cuts, B-roll, text, zooms and reframing as
# well as from uniform timeline coverage. Two 4x4 pages gives a critic much
# broader evidence without sending the video itself or an unbounded frame set.
SCREENING_MAX_FRAMES = int(os.getenv("SCREENING_MAX_FRAMES", "32"))
# Caption review sheets: at most this many frames (4 pages of 16) however long
# the program (renderer._bounded_review_times).
CAPTION_REVIEW_MAX_FRAMES = int(os.getenv("CAPTION_REVIEW_MAX_FRAMES", "64"))
SCREENING_BASE_FRAMES = int(os.getenv("SCREENING_BASE_FRAMES", "12"))
SCREENING_PAGE_TILES = int(os.getenv("SCREENING_PAGE_TILES", "16"))
SCREENING_FRAME_PARALLELISM = int(os.getenv(
    "SCREENING_FRAME_PARALLELISM", "4"))

# Final exports: veryfast keeps the encode a small share of the render (the
# filter graph dominates). CRF 18, not 20: finals shipped at 0.6-1.6 Mbps,
# and every platform re-encodes the upload, so the first generation has to
# carry the detail the second one will spend. On a 30 s 1080x1920 test the
# x264 sweep measured veryfast CRF20 848 kbps / VMAF 91.7 vs CRF17 1338 kbps
# / VMAF 92.7 at no extra encode time (veryfast is not rate-bound here).
FINAL_PRESET = os.getenv("FINAL_PRESET", "veryfast")
FINAL_CRF = int(os.getenv("FINAL_CRF", "18"))
# ...under a VBV ceiling (renderer.final_rate_cap_kbps; render polish, Oct
# 2026). CRF alone let animated grain over a 1.9x-upscaled 480p archival plate
# ship the Jobs short at 21.6 Mb/s (116 MB for 43 s) when a clean talking head
# takes 2-5 Mb/s; every platform re-encodes the upload to a few Mb/s. This is
# the ceiling for 1080x1920 at 30 fps (scaled with the pixel rate), so only
# such pathological pictures are touched: the watermarked Jobs final went
# from 115 MB to 58 MB with no visible change (only the canvas grain is a
# touch smoother at 1:1); Thiel (4.4 Mb/s) and Elon (2.5 Mb/s) never reach
# it. Bufsize is FINAL_BUFSIZE_S seconds of the ceiling. 0 = uncapped.
FINAL_MAXRATE_KBPS = int(os.getenv("FINAL_MAXRATE_KBPS", "12000"))
FINAL_BUFSIZE_S = float(os.getenv("FINAL_BUFSIZE_S", "2.0"))
# An export of 2560x1440 or more whose customer asked for a bitrate at or
# above that ceiling (#787, job 144434: "at least 50 Mbps", 549 s of 4K, 30
# minutes). Measured on the box on that footage at the same CRF 18: superfast
# takes 18% less time than veryfast and writes ~1.7x the bitrate (SSIM 0.9866
# against 0.9855), which is what was asked. Nobody else's file grows.
FINAL_PRESET_LARGE = os.getenv("FINAL_PRESET_LARGE", "superfast")
FINAL_LARGE_PIXELS = int(os.getenv("FINAL_LARGE_PIXELS", str(2560 * 1440)))
# Programme edges (renderer.edge_fades): a few-ms fade from zero at the TRUE
# programme start and at an end with no card, so a first kept span that
# starts mid-sound does not open on a click (Thiel's first sample was -0.64).
PROGRAM_EDGE_FADE_S = float(os.getenv("PROGRAM_EDGE_FADE_S", "0.005"))

# Keep spans further apart than this (source seconds) are read through their
# own bounded input instead of decoding the gap (renderer._keep_clusters).
# A new input costs a seek plus up to one GOP of preroll, so short gaps stay
# in one read. 0 disables; MAX bounds the extra demuxer/decoder pairs.
KEEP_CLUSTER_GAP_S = float(os.getenv("KEEP_CLUSTER_GAP_S", "20"))
KEEP_CLUSTER_MAX_INPUTS = int(os.getenv("KEEP_CLUSTER_MAX_INPUTS", "8"))
# How far past its kept spans a cluster read reaches when the edit has junction
# fx, so a dissolve's source handles come from the bounded read too (#93). A
# handle outside every window keeps the whole-source read for that render.
KEEP_CLUSTER_HANDLE_PAD_S = float(os.getenv("KEEP_CLUSTER_HANDLE_PAD_S", "2.0"))
# Decoder threads per cluster input (0 = ffmpeg's auto). Every input's decoder
# starts at launch and holds its own frame-thread buffers, so with auto
# threads peak RSS grew with the cluster count (4K, 8 clusters: +66%). The
# concat consumes one cluster at a time, so a narrow decoder per input costs
# no wall time while bounding that growth.
KEEP_CLUSTER_THREADS = int(os.getenv("KEEP_CLUSTER_THREADS", "2"))
# Extra peak memory the cluster reads may add, in MB. Each extra read holds a
# decoder (reference frames) and its queued frames: measured ~30 MB per source
# megapixel at 2 threads (1080p ~65 MB, 4K ~230 MB per read), so a 1080p
# source keeps all 8 reads and a 4K source gets 3 (renderer._cluster_input_cap).
KEEP_CLUSTER_MEM_MB = float(os.getenv("KEEP_CLUSTER_MEM_MB", "512"))
# A preview seeks to its kept stretches even when its first keep starts at the
# head of the source (B4, 16 Nov 2026; renderer.render_edl).
RENDER_SEEK_DISTANT_KEEPS = os.getenv("RENDER_SEEK_DISTANT_KEEPS", "1") != "0"
# Cluster reads of a frame this small (megapixels) use ffmpeg's own decoder
# thread count; larger frames keep KEEP_CLUSTER_THREADS for memory.
KEEP_CLUSTER_AUTO_THREADS_MAX_MPIX = float(os.getenv("KEEP_CLUSTER_AUTO_THREADS_MAX_MPIX", "1.0"))

# A final whose graph opens more video reads than this (main source, video
# inserts, video overlays) renders its picture in windows of at most
# BOUNDED_MAIN_WINDOW_READS reads (renderer._bounded_main_program). Each 4K
# read holds ~230 MB from launch (KEEP_CLUSTER_MEM_MB above): 74 reads needed
# ~17 GB and were OOM-killed on the 12 GiB batch lane (job 144027, 7 Dec).
BOUNDED_MAIN_MAX_READS = int(os.getenv("BOUNDED_MAIN_MAX_READS", "16"))
BOUNDED_MAIN_WINDOW_READS = int(os.getenv("BOUNDED_MAIN_WINDOW_READS", "8"))
# A long final of 2560x1440 or more renders its picture in this many sections
# at once (renderer._parallel_windows). One ffmpeg runs its picture chain on
# one thread: a graded 549 s 4K final used 5 of the box's 8 cores and landed
# 282 s past its deadline (#787). In three sections the whole job took 859 s
# there instead of 1,482 s, at 5.8 GB of memory. 1 turns it off.
PARALLEL_FINAL_SECTIONS = int(os.getenv("PARALLEL_FINAL_SECTIONS", "3"))
PARALLEL_FINAL_MIN_S = float(os.getenv("PARALLEL_FINAL_MIN_S", "120"))
# A smaller picture (1080p) takes the same path once the film is this long
# (#780, 23 Dec 2026): job 146770, a 5,555 s 1080p programme of 139 plain
# cuts, encoded in 5,508 s on one graph with half the box idle. The customer
# waited 100 minutes and was gone when it landed.
PARALLEL_FINAL_LONG_S = float(os.getenv("PARALLEL_FINAL_LONG_S", "300"))
PARALLEL_FINAL_SECTION_MIB = int(os.getenv("PARALLEL_FINAL_SECTION_MIB", "3584"))
# A long preview takes the same path, and no window holds many more pieces
# than this (#2494, 23 Dec 2026): job 146806, a 61-minute draft of 338 pieces
# and 234 dissolves, was one graph of 6,876 filters. ffmpeg looks through all
# of them at every step: 36% after 49 minutes, one core busy, the box idle.
# A draft's section is a 360p-480p picture read from the proxy.
PARALLEL_PREVIEW_SECTIONS = int(os.getenv("PARALLEL_PREVIEW_SECTIONS", "2"))
PARALLEL_PREVIEW_MIN_S = float(os.getenv("PARALLEL_PREVIEW_MIN_S", "600"))
PARALLEL_DRAFT_SECTION_MIB = int(os.getenv("PARALLEL_DRAFT_SECTION_MIB", "1536"))
PARALLEL_WINDOW_PIECES = int(os.getenv("PARALLEL_WINDOW_PIECES", "30"))

SILENCE_NOISE_DB = "-35dB"
SILENCE_MIN_S = 0.6
SCENE_THRESHOLD = float(os.getenv("SCENE_THRESHOLD", "27.0"))

# Vision-call cap during indexing: one contact sheet = 25 tiles = one vision
# call. A 3-hour shot-heavy video would otherwise fire proportionally many
# calls; beyond this many sheets we sample evenly across the video and record a
# warning so the cost is bounded and the degradation is visible.
MAX_VISION_SHEETS = int(os.getenv("MAX_VISION_SHEETS", "12"))

# ── Filmstrip tiles (round 84): the visual index the agent READS ITSELF ──
# Per-turn attachment budgets, in TILES (one tile = 4 labeled frames).
# The main footage's strip is the biggest sense; each uploaded clip gets a
# smaller strip; the turn total bounds the worst case (many clips). The
# strips themselves are built at index time (worker/tiles.py) and cached
# locally per sha, so these caps price CONTEXT, not compute.
TILES_MAIN_MAX = int(os.getenv("TILES_MAIN_MAX", "36"))
TILES_CLIP_MAX = int(os.getenv("TILES_CLIP_MAX", "10"))
TILES_TURN_MAX = int(os.getenv("TILES_TURN_MAX", "60"))

# Still images (uploads and generated cards) ride in the same senses block,
# one downscaled frame each (round 95). Before this they were text-only
# inventory lines: the agent either spent a tool call per photo to learn
# what it showed (project 380: 8 photos, 8 look_at_asset calls before the
# first edit) or placed it blind — and a CANVAS program built purely from
# stills started with no eyes at all. Each attached image prices like
# roughly one tile; the cap bounds a 40-photo dump. IMAGE_ATTACH_MAX_PX is
# the long side of the attached copy (a tile is 960px wide — same order).
IMAGES_TURN_MAX = int(os.getenv("IMAGES_TURN_MAX", "20"))
IMAGE_ATTACH_MAX_PX = int(os.getenv("IMAGE_ATTACH_MAX_PX", "960"))

# Hierarchical visual evidence. These are request/container envelopes, not
# editorial quotas: every distinct representative is persisted and sheets
# are paged when one provider request cannot carry them all.
VISUAL_SHEET_FRAMES = int(os.getenv("VISUAL_SHEET_FRAMES", "6"))
VISUAL_SEMANTIC_SHEETS_PER_CALL = int(
    os.getenv("VISUAL_SEMANTIC_SHEETS_PER_CALL", "8"))
# How many clusters get a model description (visual_index._semantic_sample).
# Up to FULL every one is described, so a short clip loses nothing; a long
# source gets an even spread across its clock, one more per LONG_STRIDE
# clusters past FULL, up to MAX. #861: a 2 h 39 min upload described all of
# its clusters in 102 Haiku calls ($0.38) when the storyboard digest the editor
# reads is itself an even sample of about 200 lines. 0 for FULL describes all.
VISUAL_SEMANTIC_FULL_CLUSTERS = int(
    os.getenv("VISUAL_SEMANTIC_FULL_CLUSTERS", "480"))
VISUAL_SEMANTIC_LONG_STRIDE = int(
    os.getenv("VISUAL_SEMANTIC_LONG_STRIDE", "8"))
VISUAL_SEMANTIC_MAX_CLUSTERS = int(
    os.getenv("VISUAL_SEMANTIC_MAX_CLUSTERS", "960"))
VISUAL_REQUEST_SHEETS_PER_PAGE = int(
    os.getenv("VISUAL_REQUEST_SHEETS_PER_PAGE", "20"))
VISUAL_FRAME_PARALLELISM = int(os.getenv("VISUAL_FRAME_PARALLELISM", "4"))

# How often the index looks at the picture, in SOURCE seconds (round 69).
#
# The sampling unit used to be the SHOT, and 46% of real prod videos are a
# single shot — a locked-off talking head, a screen recording, a timelapse —
# so the agent's entire visual description of them came from ONE frame. The
# worst measured case was 19.3 minutes of footage described by a frame at
# 9:38. See worker/visual.py for why shots could not simply be subdivided.
#
# 4s is chosen against the median prod video (79s -> ~20 tiles -> ONE sheet,
# exactly today's cost) while a 10-minute video gets 150 tiles instead of
# however many shots it happened to have. The ceiling is unchanged:
# MAX_VISION_SHEETS x 25 tiles, which has bounded this since round 22 and
# which a single-shot video used to spend 1 of.
from read_tools import VISUAL_SAMPLE_S  # noqa: E402,F401  (env, read once)
# Contact sheets are captioned concurrently — they are independent network
# calls, and going from 1 sheet to as many as 12 would otherwise add minutes
# of pure round-trip wait to an index. Kept small: the point is to overlap
# latency, not to hammer the provider.
VISION_CAPTION_PARALLELISM = int(os.getenv("VISION_CAPTION_PARALLELISM", "4"))

# Render verification: after every encode, the output duration must match the
# EDL's exact expected program duration (the renderer computes it), and the
# output must not be almost entirely black. A mismatch beyond the tolerance, or
# black coverage above the ratio, retries the encode once then surfaces a real
# error instead of silently shipping a broken video.
RENDER_DURATION_TOLERANCE_S = float(
    os.getenv("RENDER_DURATION_TOLERANCE_S", "0.75"))
RENDER_DURATION_TOLERANCE_FRAC = float(
    os.getenv("RENDER_DURATION_TOLERANCE_FRAC", "0.03"))
# Deliberately high so legit dark/moody footage and short dip-to-black
# transitions never trip it — only a near-fully-black render (a real failure)
# exceeds it.
RENDER_BLACK_MAX_RATIO = float(os.getenv("RENDER_BLACK_MAX_RATIO", "0.7"))

# ---------------------------------------------------------------- end card --
# Every EXPORT closes on a branded card: black, an animated "Edited by",
# then the compact robot + Valmera lockup and valmera.io. It is a
# render-pipeline constant, NOT
# part of the EDL — no tool adds or removes it, and it never appears in
# program_duration, so nothing the agent places can land on top of it.
#
# FINALS ONLY, by default. Previews are program-time everywhere in the studio
# (timeline ruler, playhead, scrub mapping, the "N s program" label), so a
# preview that is 5s longer than its own timeline would put a permanent lie
# in the scrubber. Finals are also the only artifact that leaves the platform:
# downloads always go through a final render, previews never do. Set
# OUTRO_ON_PREVIEW=1 to show it in previews too — the renderer supports it and
# the tests cover both — but fix the studio's time base first.
OUTRO_DURATION_S = float(os.getenv("OUTRO_DURATION_S", "5.0"))
# The join into the card (owner, 22 Oct 2026: "a brief freeze before the end
# card" on every short). The programme used to cut to the card's first frame
# (black) and the renderer then faded the whole card in from black over
# 0.45 s, on top of the card's own reveal from black: about 0.15 s of pure
# black and a dark, static stall before the type appeared. Now the card's head
# DISSOLVES into the programme's last live frames: its own staggered reveal
# plays over the last OUTRO_JOIN_S of the picture, so the card lands fully
# formed on the programme's last frame, with no black frame and no renderer
# fade-in. Only those transition frames changed: from the frame the old
# fade-in had finished, the card is the same frames as before (md5).
OUTRO_JOIN_S = 0.3
# When the motion card's elements have settled (endcard.mp4 frame 11 of 30
# fps: worker/brand/README.md, "all elements resolve within 0.36 seconds").
# The renderer plays the reveal up to here, then holds this frame for the
# dissolve's length, so the card's 5 s on screen keep their exact clock.
ENDCARD_SETTLE_S = 11 / 30
OUTRO_FADE_OUT_S = 0.35
# Silent-card fallback: when no score reaches the program's final frame, fade
# the program's last 0.25s so speech/room tone does not cut dead into silence.
OUTRO_AUDIO_TAIL_FADE_S = 0.25
# When a score does reach the final frame, that SAME music continues through
# the card and the completed mix fades only at the card's far edge. This is a
# renderer-owned export treatment, not an EDL music-item fade.
OUTRO_MUSIC_FADE_OUT_S = 0.75
OUTRO_ON_PREVIEW = os.getenv("OUTRO_ON_PREVIEW", "0") == "1"
# Bumped whenever the card's LOOK or its audio handoff changes. It is stored on
# every render asset and busts the cache, so an existing export re-encodes with
# the complete current outro treatment instead of serving stale bytes forever.
OUTRO_VERSION = 15     # v15: the card dissolves in from the programme's last
                      # live frames (no black, no renderer fade-in).
                      # v14: attribution and lower URL, without the product
                      # descriptor. See tools/build_endcard.py

# ── Shorts mode (round 99) ───────────────────────────────────────────────
# No clip quota anywhere (owner policy, Oct 2026): the in-house scout keeps
# every story that clears the bar — no default rate (it was ~1 per 5 min)
# and no maximum (it was 8, SHORTS_AUTO_MAX_CLIPS, now unread). Only a count
# the user names bounds it; explicit caller arcs are bounded by the source's
# duration and the ten-second technical minimum (shorts.PLAN_* size the
# scout's answer to hold them).
# Flat credits per finished clip, charged on top of the run's model cost —
# a shorts run fans out N final renders that a plain chat turn never does.
SHORTS_CLIP_CREDITS = float(os.getenv("SHORTS_CLIP_CREDITS", "2.0"))

# ── Complex-script text rendering (round 44) ─────────────────────────────
# Stamped as `gfx_shape_v` on every render and compared ONLY for EDLs whose
# text actually contains a shaping-sensitive script (Arabic/Hebrew/Indic/
# Thai/...). Those renders are known-wrong before v1: letter-spacing forced
# libass onto its SIMPLE shaper, so the text burned in unjoined AND reversed.
# Scoping the bust to shaped EDLs keeps every Latin render cached — a blanket
# invalidation would re-encode the whole platform on a ~1 vCPU box.
# Bump when the shaped-text emission changes again.
GFX_SHAPING_VERSION = 1
TITLE_SHADOW_VERSION = 1

# ── Where transitions land (round 48) ─────────────────────────────────────
# Stamped as `trans_v` on every render and compared ONLY for EDLs that carry a
# transition, so nothing else loses its cache. Renders below v1 put a junction
# effect on EVERY cut — which on a silence-cut talking head is a full-screen
# effect every couple of seconds through one continuous shot, because
# cut_silences leaves one junction per removed pause and they are all jump
# cuts in the same framing. A real customer's preview shipped with 45 whip
# pans through one shot. Those renders are known-wrong, and the cache is keyed
# on EDL VERSION rather than content, so without this stamp she would keep
# being served the broken file forever. Bump if junction selection changes
# again. v4 (Oct 2026): a kept segment split into several render blocks (at a
# focus-track handoff or a source-fed picture card's edge) is ONE block for
# junction selection; before, the block count no longer matched the EDL's and
# every junction — jump cuts included — got the transition.
TRANSITION_VERSION = 4  # v4: render blocks split at focus/card edges are not junctions

# ── The camera (worker/camera.py) ─────────────────────────────────────────
# Stamped as `cam_v` on every render and compared ONLY where a previous
# render's pixels are spliced into or reused for a NEW version (stitched
# previews, picture reuse) and only for EDLs the camera actually moves:
# zooms, takeover pushes, insert Ken Burns, aspect-shift pushes. v1 is the
# sub-pixel eased camera; renders before it used zoompan (instant-step
# punches, whole-pixel framing, inclusive window ends), and a stitch would
# mix the two cameras in one preview. A render is never re-encoded just for
# being older when it is served for its OWN version.
# v2 (cut hygiene, Oct 2026): a zoom edge within 4 frames (counted at no
# more than 30 fps) of a program cut is moved onto the cut and holds through
# it — a start only where that steps the framing more than ramping from the
# wide (camera.hold_through_cuts). Only those zooms render differently, so a
# v1 render is still current for an EDL whose zooms the rule leaves
# untouched on every focus origin (renderer.camera_current).
CAMERA_VERSION = 2

# ── The block clock (cut hygiene, Oct 2026) ─────────────────────────────
# Stamped as `clock_v` on every render and compared, like `cam_v`, ONLY where
# a previous render's pixels are spliced into or reused for a NEW version
# (stitched previews, picture reuse with new audio), and only for programmes
# of two or more blocks. v1: every concat block of a normalized programme is
# an exact number of frames starting on the frame its Timeline start names,
# with its sound exactly as long (renderer.block_clock), and every cut
# between kept spans is a centred micro-crossfade. Older renders placed each
# block after the longer of its picture and sound, a fraction of a frame
# off — new sound or new pieces on that old picture would sit up to a frame
# per cut out of step. A render served for its OWN version keeps its cache.
BLOCK_CLOCK_VERSION = 2

# ── Transcript caption timing (caption hygiene, Oct 2026) ─────────────────
# Stamped as `cap_v` on every render and compared, like `cam_v`, ONLY where a
# previous render's pixels are spliced into or reused for a NEW version
# (stitched previews, picture reuse), and only for transcript captions the
# change moves: a motion look, or a design-v2 track over a program with a
# cut. v1: a line whose words are all spoken clears ON the next cut instead
# of holding (and fading) onto the new shot, and the motion looks' word
# reveals settle within two frames. A stitch from an older render would copy
# its stale holds into every unchanged stretch. A render served for its OWN
# version keeps its cache. (Split-token rejoining busts through the caption
# fingerprint instead — see renderer._caption_index_fp.)
# v2: design-v2 cards keep names and noun phrases whole ("the Green
# Revolution", "140 characters"), so every design-v2 track's cards may have
# regrouped, with or without a cut. (A word a cut kept the sound of busts
# through the caption fingerprint, like the rejoin.)
# v3 (round 6): a one-word connector page joins its line, a word snapped
# onto a layout change appears at most two frames late (never more for a
# graphic's exit either), and the motion looks keep out of a 9:16 reel's
# 9% side crop, set a lone article inline with its serif word, and guard
# legibility per word in order: reposition, a tight halo and lifted
# accents, a soft dark scrim, only then the pocket.
CAPTION_TIMING_VERSION = 3

# Manual music remains editable past the last scene, but rendered media always
# stops at the picture/program boundary.  v1 extended overhanging music across
# generated black frames; v2 clamps only the render window (never the EDL) so
# those known-bad cached previews/finals are rebuilt without the black tail.
MUSIC_TAIL_VERSION = 2

# Mastering. Stamped as `master_v` on every render and compared ONLY for EDLs
# that resolve to social mastering (schemas.master_loudness): an explicit
# 'social', or an unset master on a 9:16/4:5/1:1 frame. v1 levels the main
# dialogue to -20 LUFS before the mix and makes social the default for those
# formats; renders before it shipped shorts at the source's own level (-29
# LUFS on a quiet lecture) and mastered without leveling, and the cache is
# keyed on EDL version, so without this stamp they would be served forever.
# Natural (unmastered) EDLs keep their cache. Bump when the leveler or the
# master chain changes what a mastered mix sounds like.
MASTER_VERSION = 2  # encoded loudness verified after every social render

# The delivered file's true peak (worker/true_peak.guard): every render's
# encoded sound is measured and re-limited when the AAC encode overshot the
# ceiling (-1 dBTP). Stamped as `tp_v`; renderer.true_peak_current renders
# an older cached render again when its own audio QC measured it over.
TRUE_PEAK_GUARD_VERSION = 1

# Legibility of motion graphics and motion captions (worker/plate.py): the
# renderer measures the program picture under every graphic and caption cue,
# and light type over a bright plate raises its own backing (or switches to
# dark ink); secondary text keeps a phone-readable minimum size. Stamped as
# `legib_v` on every render and compared ONLY for EDLs the motion engine
# draws on (motion items or a motion caption look): their older renders put
# white type on white shirts with only a soft shadow. Everything else keeps
# its cache. Bump when the plate measurement or the templates' bright-plate
# treatment changes what such a render looks like — or the templates' type
# craft does. v2 (punch track, Oct 2026): glyph-aware leading in phrase_build
# and word_slam (descenders and swashes no longer hit the row below), a
# counter never reads its landed figure before the landing (and blooms from
# it), the typewriter's plate arrives with its first glyph, and versus_split's
# values share one size and line count under a divider no taller than the
# lettering. Same release: the plate under a graphic in a picture-card
# layout is the composed card (its backdrop and panels), not the uncropped
# frame (plate.py) — light words over a card's dark band no longer switch to
# dark ink because the footage there would have been bright.
# v3 (round 4 motion track, Oct 2026): one type system — phrase_build sets
# only its rows (no bridge lines) in at most 3 sizes, a series of parallel
# word_slams shares one size per line, an accent the plate would sink is
# lifted (and a thin serif accent set heavier) by MG.accentInk, the
# typewriter is a band-wide hero (>= 5% of the frame height on a band-wide
# plate), marker_text reveals a spoken line on its onsets, and word_slam
# has the payoff and hero tiers.
# v4 (round 7 legibility track, Oct 2026): legibility decisions instead of
# boxes (MG.legible) — from the plate under each word's glyphs: nothing past
# what the type's own shadow carries, then dark ink where the plate is
# bright under every word (an accent deepened in its own hue, never paled),
# then a glyph scrim that follows the letterforms, and a box only past that,
# pre-sized to the final block (never grown per word). The plate carries a
# detail (busyness) grid. Caption blocks keep their first line's baseline on
# one row per place in every segment, and a slam's landing flash is a lift
# of the same hue.
# Also v4 (round 7 beats track, merged into the same release): the counter
# really counts — with a spoken landing it rolls only its last ~0.4 s into
# the word and enters with that roll (a stored count no longer climbs across its setup), and shows a
# spoken range ('30–40') with each figure on its own word; word_slam has the
# hook tier and the list_build template exists.
# Also v4 (round 7 final review, same release): a slam entrance's oversized
# first frames stay inside the picture (the start scale shrinks below 1.5x
# for a wide line).
# v5 (P2 template track, Oct 2026): a counter's label takes the number's ink
# (`color`; dark ink on a light card read white), the persistent headline
# breaks its claim at ' / ' instead of printing the slash, and
# timeline_steps/glow_title/image_card read their new size/x knobs (defaults
# render as before).
LEGIBILITY_VERSION = 5

# Word-level caption muting (worker/caption_carry.py): a motion graphic with
# mute_captions unset hides only the spoken words it shows, the rest stay
# captioned clear of its drawn box, a counter's number is never repeated in
# the caption, and a caption never holds into (or starts just before the
# exit of) a graphic on the caption band. Stamped as `carry_v` on every
# render and compared ONLY for transcript-caption EDLs with motion graphics:
# their older renders muted every caption under a graphic for its whole
# window (sound-off viewers lost the words it did not show). Everything else
# keeps its cache. Bump when what such a render shows changes again.
# v2 (one reading path): a graphic owns the phrase it shows from its first
# shown word to its exit (captions yield; a phrase_build sets the phrase's
# other words in small type), lockup words land on their spoken onsets in
# reading order, and a word a cut kept the sound of is captioned. Lockups
# (phrase_build) without transcript captions are stamped too: their reveal
# timing changed.
# v3 (round 6, every heard word reaches the screen once): no graphic mutes a
# whole window or leaves a word to the sound — the words it does not show
# (a lockup's bridge words included: no more micro bridge rows) stay
# captioned beside it; and the placement solver (worker/caption_place.py)
# keeps captions off card and panel edges and seams, a stack's content
# panel, faces with their chin, props and the watermark, re-solving at every
# layout change. Transcript-caption EDLs with picture cards are stamped too.
# A word-timed reveal (a lockup's rows, marker_text's line) within 0.15 s
# after its window's start shows at the start (round 6 motion track). A
# word said less than a page's minimum (0.12 s) before a placement change
# appears on the change in the new place instead of being dropped as a
# too-short page (final review; still unreleased v3).
# v4 (round 7): scene text (a shirt print, a sign, a laptop's stickers that
# recur at one place: caption_place.scene_text) prices a caption band with
# a margin, so the plan keeps the captions off it where a free band allows.
# Also v4 (round 7 integration, same release): the hook tier owns its zone
# (its words appear as it exits), and a page before a muting graphic clears
# as it lands even when the next page's first word is said a frame before
# its exit (that word belongs to the layout after it).
# v5 (Diamandis run, Oct 2026 — captions inside picture cards): a caption
# whose anchor lies inside a card stays on that anchor in the card's inner
# column, its block measured as the caption track lays it out (first line
# on the anchor, growing down) and moved at most 1.5 lines to clear the
# card's edges, a face with its chin, a graphic or the watermark — pages of
# one line where the card's foot under the chin holds one. An explicit
# anchor_y is never moved for an unmeasured (prior) face nor sent over the
# head by a measured one: past the face on its own side, else to a clear
# band on the canvas around the card, else it stays and the plan names it;
# libass presets take this only for an anchor_y set; a card's own place
# keeps the opening caption's lead-in; a shot's measured face speaks for
# the shot; words are muted only where a graphic that replaces speech
# covers their block; lines keep to the card's column.
CAPTION_CARRY_VERSION = 5

# Crops and picture cards that follow the speaker's face inside a shot
# (worker/follow.py, Frame.follow / PictureCard.follow). Stamped as
# `follow_v` on every render and compared ONLY for EDLs that carry a follow
# path: a render made by a pipeline that did not draw it (an older lane
# validates the field away and renders the static crop) is stale, and so is
# one drawn by an older follow renderer. Everything else keeps its cache.
# Bump when how a follow path is drawn changes.
FOLLOW_VERSION = 1

# Crop switches on keep joins (renderer.composition_join, Oct 2026). A
# focus_track edge with no indexed camera cut near it that sits on (within
# 1.5 source frames of) a keep edge switches the crop ON that keep edge;
# before, it was read as a measured cut and split half a frame before the
# rounded frame, so the last frame before the join showed the next span's
# crop and a zoom held to the join released a frame early (the judged Elon
# pop at 21.888 s). Stamped as `handoff_v` and compared — for the served
# cache and the splice/reuse path — ONLY for EDLs whose render the rule
# changes (renderer.handoff_affected). Everything else keeps its cache.
HANDOFF_VERSION = 1

# Picture-card layouts (worker/picture_cards.py) and the headline band.
# Stamped as `card_v` on every render and compared ONLY for EDLs that carry a
# picture card or a persistent headline: older renders opened and closed a
# card by fading its footage in over its own backdrop — a frame of bare dark
# canvas mid-sentence (judges, Oct 2026) — where today's dissolve the whole
# card with the full-frame shot (or cut in populated on a cut), and their
# headline left its band empty for up to a second between graphics where
# today's swaps on the frame. Everything else keeps its cache. Bump when what
# a card or the band looks like changes.
# v3: explicit source cards align to indexed camera frames without a focus track.
CARD_LAYOUT_VERSION = 3

# What a render's graph holds in memory (renderer.lost_effects_current). A
# film whose effects the encoder lost to memory is drawn again once this moves
# on; every other film keeps its cache. 1 (16 Dec 2026, #2658): stills held by
# their overlay, junctions sharing a chain only between short shots.
GRAPH_MEMORY_VERSION = 1

# Repaint patches on their own frames (renderer.patch_clock, Oct 2026). The
# overlay shifted a patch clip by the REQUESTED src_start while
# inpaint.build_patch starts it on the frame grid (floor(start * fps) / fps),
# so every repainted window ran one frame late: at a camera cut inside it the
# crop and picture cards framed the old shot's last frame with the new shot's
# layout (Gates s15 4368 at 6.72 s, s23 4356 at 25.36 s). Stamped as
# `patch_v` and compared ONLY for EDLs that carry a repaint patch. Everything
# else keeps its cache.
PATCH_CLOCK_VERSION = 1

# The picture pipeline's look. A stitched preview stream-copies the unchanged
# stretches of the previous preview and splices in newly rendered pieces, so
# pieces from a different look show a sharpness/tone seam at every splice.
# A cached render stamped with another look is never stitched into (it is
# still served, and still reused whole for audio-only changes — a whole old
# picture has no seam); the next preview renders in full once. Bump when the
# fit, resampling, grade order or colour handling changes what pixels look
# like. v1: crop-first lanczos fit + unsharp, block grade, pinned end-card
# matrix (render-perf round).
RENDER_LOOK_VERSION = 1

# Export finishing (render polish, Oct 2026): the VBV ceiling on finals
# (FINAL_MAXRATE_KBPS), the de-click edge fades (PROGRAM_EDGE_FADE_S) and a
# block's last slot filled from the same shot instead of a held frame
# (renderer.same_shot_tail). Stamped as `finish_v` on every render and
# compared ONLY for FINALS whose stored bytes run over today's ceiling
# (renderer.finish_current): those exports are the 100+ MB files the ceiling
# exists for. Every other cached render keeps its cache — the click and the
# held frame are small, and a re-render of every export on a ~1 vCPU box is
# not worth them. Bump when an export-only treatment changes again.
FINISH_VERSION = 1

# ── Free-tier watermark (round 41; v6 Oct 2026) ───────────────────────────
# A sponsor-style signature at the TOP-RIGHT of the EXPORT: "EDITED USING"
# in small tracked caps, the robot + "Valmera AI" wordmark, "valmera.io",
# on one right edge (worker/brandmark.py draws it; v1-v5 were a robot at the
# top-left with a line of text beside it).
#
# FINAL renders only, and only for users without a paid plan. Previews are
# never marked: the watermark is what a paid plan removes, so it belongs on
# the artefact the user keeps, not on the working preview they are editing
# against. Paid users get a clean file with no watermark filter in the graph
# at all.
#
# WATERMARK_VERSION is stamped on every render asset as `wm_v` (0 = no mark)
# and busts the render cache exactly like OUTRO_VERSION, so a user who
# UPGRADES gets a clean re-encode instead of their cached marked export
# forever. Bump it whenever the mark's LOOK changes.
# 2 = wordmark capitalised ("EDITED BY VALMERA AGENT"). Without this bump the
# already-rendered exports stay stamped wm_v=1, pass the freshness gate, and
# serve the old lowercase mark forever — which is precisely the end-card bug.
# 3 = mark moved down-and-right out of Instagram's knife zone (2026-08-10):
# a full-screen Reel on a tall phone is "cover"-zoomed, cropping ~9% off each
# side, and the top strip sits under the status bar / Reels header — at the
# old 3% corner the robot and the first words were being eaten. The bump
# re-encodes every cached free-tier final at the new position.
# 4 = the copy alternates continuously between the fuller product name and
# valmera.io. The bump re-encodes cached marked finals with the new text.
# 5 = steady two-line "Edited using Valmera AI" / "valmera.io" signature.
# 6 = the sponsor-style mark at the TOP-RIGHT (owner, Oct 2026): EDITED
# USING / [robot] Valmera AI / valmera.io, right-aligned on one edge, soft
# shades instead of an outline (brandmark.py). The bump re-encodes cached
# free-tier finals with the new mark on their next download.
# 7 = the platform-safe BRAND SLOT (owner, 24 Oct 2026, after David Senra's
# "PRESENTED BY ramp" Shorts): on a vertical-feed frame (9:16) the same v6
# drawing sits with its ink top at 12.5% of the height and its right edge
# 9.5% in (x 0.905), the first clear band BELOW the
# Shorts/TikTok/Reels top controls (they cover ~2.5-9%; at 6% the v6 mark
# hid under them). Fixed for every short: the layouts move around it, never
# the mark (keepout.watermark_zone is the one box they all read). An EDL
# laid out before the slot whose type or card edge occupies it keeps the v6
# corner on re-export (renderer.watermark_anchor_y), so nothing collides.
WATERMARK_VERSION = 7
# ON by owner's decision (the tradeoff was raised and taken deliberately).
#
# KNOWN OUTSTANDING: 44 public pages (58 occurrences) plus public/llms.txt and
# llms-full.txt still state "Valmera never puts a watermark over your footage
# — on any plan, including Free", and several RANK for "no watermark"
# queries. The subscribe page has been corrected; the /tools/* pages have NOT.
# Until they are, the marketing site advertises the opposite of what exports
# do. Set WATERMARK_ENABLED=0 to switch the mark back off in one env var if
# that needs to be undone in a hurry.
WATERMARK_ENABLED = os.getenv("WATERMARK_ENABLED", "1") == "1"

# A final at least 1080 px on its short side or 1920 on its long one
# (renderer.delivery_canvas_current; stamped as `delivery_v`).
DELIVERY_VERSION = 1
# A limiter on every mix, social mastering or not
# (renderer.audio_peak_current; stamped as `audio_peak_v`).
AUDIO_PEAK_VERSION = 1
# What renderer._caption_index_fp mixes into a transcript-caption render's
# `caption_fp`. The cache compares fingerprints itself, but the backend only
# hears about a change through this number: tests/test_render_rules.py pins
# the fingerprint's literals, so changing them fails until this is bumped.
CAPTION_FP_VERSION = 2
# A premium caption plate centred on the glyphs it backs (the style's own
# anchor_y, measured widths) and dictated caption lines fitted to the frame
# (renderer.plate_current; stamped as `plate_v`). Project 5574 v35, 9 Nov 2026.
CAPTION_PLATE_VERSION = 1

# ── The render cache's rules, as the backend sees them ───────────────────
# Every version a cached render must match to be served again for its own
# EDL version (renderer.cache_rules_current, and every helper it calls).
# Each render stamps them all as `rules` (renderer.render_rules) and every
# render job's answer carries them, cached or fresh. The backend's final
# gate (backend/routes/video.py _final_gate) learns the rules the deployed
# pipeline writes from its newest renders, and hides a final that no worker
# running those rules has rendered or vouched for, so a Download posts
# /render/final and THIS cache decides: it re-encodes a stale final, or
# answers `cached: true` for one that is still current.
#
# Without it each bump needed a hand-written backend mirror, and one that
# had none (PATCH_CLOCK_VERSION, Oct 2026) left the pre-fix Gates s23 final
# (project 4356, v36, asset 31550) downloadable with the orphan frame its
# fix removed: the studio and export_final short-circuit to an existing
# final, so this cache was never asked. tests/test_render_rules.py fails
# when a version the cache check reads is missing here.
RENDER_RULE_CONSTANTS = (
    "OUTRO_VERSION", "GFX_SHAPING_VERSION", "TITLE_SHADOW_VERSION", "TRANSITION_VERSION",
    "MASTER_VERSION", "TRUE_PEAK_GUARD_VERSION", "MUSIC_TAIL_VERSION",
    "LEGIBILITY_VERSION", "CAPTION_CARRY_VERSION", "FOLLOW_VERSION",
    "CARD_LAYOUT_VERSION", "PATCH_CLOCK_VERSION", "HANDOFF_VERSION",
    "WATERMARK_VERSION", "FINISH_VERSION", "DELIVERY_VERSION",
    "AUDIO_PEAK_VERSION", "CAPTION_FP_VERSION", "CAPTION_PLATE_VERSION",
    "GRAPH_MEMORY_VERSION",
)
# The mark's three lines (brandmark.py sets them; v6). Literals, not
# .upper()'d at render time, so an operator override renders exactly as
# typed. WATERMARK_TEXT is the whole attribution as one sentence (what the
# QC and the docs quote).
WATERMARK_KICKER_TEXT = os.getenv("WATERMARK_KICKER_TEXT", "EDITED USING")
WATERMARK_NAME_TEXT = os.getenv("WATERMARK_NAME_TEXT", "Valmera AI")
WATERMARK_URL_TEXT = os.getenv("WATERMARK_URL_TEXT", "valmera.io")
WATERMARK_TEXT = "Edited using Valmera AI"
# The site's wordmark face (frontend navbar uses Plus Jakarta Sans 800), so
# the mark on the video and the logo on the page are the same type; the
# small lines are Inter Display Bold (the end card's supporting face).
WATERMARK_FONT_NAME = "Plus Jakarta Sans ExtraBold"
# Margins are PER-AXIS since v3 (they were one 3% figure, and Instagram ate
# it — see the WATERMARK_VERSION note). X is a fraction of min(W,H): on a
# 9:16 reel that is the width, a 10% inset of the mark's RIGHT edge that
# clears the ~9% side-crop of the full-screen "cover" zoom; on 16:9 it stays
# a modest 5.6% of the width. Y is a fraction of the HEIGHT directly,
# dropping the mark below the status bar / "Reels" header band on vertical
# and keeping the same visual inset on landscape. The mark's size scales
# with the output height (brandmark.REF_H), so it lands proportionate on
# 9:16, 16:9, 1:1 and 4:5 without a per-ratio asset.
WATERMARK_MARGIN_X_FRAC = float(os.getenv("WATERMARK_MARGIN_X_FRAC", "0.10"))
WATERMARK_MARGIN_Y_FRAC = float(os.getenv("WATERMARK_MARGIN_Y_FRAC", "0.06"))
# The BRAND SLOT on a vertical-feed frame (v7; H / W >= WATERMARK_FEED_
# ASPECT, i.e. 9:16): where the mark sits on every Short, Reel and TikTok.
# Measured on the owner's Senra screenshots (Shorts player 512x910): the
# ramp mark's top at 12.5% of the height, its right edge ~7% in, two lines;
# the platforms' top controls end ~9% down (Reels' and TikTok's headers on a
# tall phone ~10.5%). Our right edge stays 9.5% in (x 0.905), not Senra's
# 7%: v3's rule (Instagram's full-screen cover zoom crops ~9% off each side
# on the tallest phones and once ate the mark), and the line the 4:5 card's
# right edge and the caption column share. The other ratios (16:9, 1:1,
# 4:5) have no feed chrome over the picture and keep the v6 corner above.
WATERMARK_FEED_ASPECT = 1.6
WATERMARK_SLOT_TOP_FRAC = float(os.getenv("WATERMARK_SLOT_TOP_FRAC", "0.125"))
WATERMARK_SLOT_RIGHT_FRAC = float(os.getenv("WATERMARK_SLOT_RIGHT_FRAC", "0.095"))
# The third admin position preserves the established horizontal alignment and
# only lowers the mark by another 5% of frame height (below the slot's top
# on a vertical feed, below the corner's elsewhere).
WATERMARK_LOWER_STEP_FRAC = float(os.getenv("WATERMARK_LOWER_STEP_FRAC", "0.05"))
# The scene-aware admin position: the mark's top this share of the
# letterboxed picture's height inside the picture's top edge.
WATERMARK_SCENE_INSET_FRAC = 0.06
# Aspect of brand/robot.png (1467x2157). A worker test asserts this matches
# the bundled file: a regenerated asset with another shape changes the
# mark's lockup, which must be a deliberate (version-bumped) change.
WATERMARK_ROBOT_ASPECT = 1467.0 / 2157.0

# MUST stay below the platform's own request timeout, or it is dead code: at
# 5400 it sat ABOVE Cloud Run's 3600s, so Cloud Run always killed the request
# first and this cap never once fired. That cost an hour of a pinned slot with
# no honest error anywhere — the job just stopped existing. Interactive and
# Cloud Run paths keep this sub-hour cap; durable Modal finals receive a
# duration-aware timeout below.
FFMPEG_TIMEOUT_S = int(os.getenv("FFMPEG_TIMEOUT_S", "3000"))
# Finals run as durable Modal Function calls, whose official execution limit
# can extend to 24 hours. Size their healthy wall-clock from authored output
# duration rather than forcing every legitimate long programme through the
# interactive 3000s ffmpeg cap. The stall/runaway/lease watchdogs still kill
# broken graphs quickly. Cloud Run fallback remains bound by its own 3600s
# platform request and is not the production final path.
FINAL_FFMPEG_TIMEOUT_MAX_S = int(os.getenv(
    "FINAL_FFMPEG_TIMEOUT_MAX_S", "20000"))
MODAL_FINAL_TIMEOUT_S = int(os.getenv("MODAL_FINAL_TIMEOUT_S", "21600"))
MODAL_AGENT_TIMEOUT_S = int(os.getenv("MODAL_AGENT_TIMEOUT_S", "21600"))
MODAL_ORCHESTRATION_TIMEOUT_S = int(os.getenv(
    "MODAL_ORCHESTRATION_TIMEOUT_S", "21600"))
# Modal's ordinary media functions start their hard execution clock before
# the executor can confirm the dispatcher-to-Postgres handoff. Preserve the
# complete healthy compute budget even when that ownership fence spends its
# full bounded recovery allowance waiting for Postgres to return. The
# dispatcher adds another 60 seconds in remote._run_modal and therefore still
# outlives (rather than prematurely abandoning) the physical FunctionCall.
MODAL_EXECUTOR_TIMEOUT_S = max(
    EXECUTOR_REQUEST_TIMEOUT_S + int(math.ceil(REMOTE_HANDOFF_CONFIRM_S)),
    min(86400, int(os.getenv(
        "MODAL_EXECUTOR_TIMEOUT_S",
        str(EXECUTOR_REQUEST_TIMEOUT_S
            + int(math.ceil(REMOTE_HANDOFF_CONFIRM_S)))))))


def modal_timeout_for(job_type):
    """Execution envelope for durable Modal calls (not Cloud Run HTTP)."""
    if job_type == "final":
        return MODAL_FINAL_TIMEOUT_S
    if job_type == "agent_turn":
        return MODAL_AGENT_TIMEOUT_S
    if job_type in ("mcp_tool", "shorts_plan"):
        return MODAL_ORCHESTRATION_TIMEOUT_S
    return MODAL_EXECUTOR_TIMEOUT_S


# A stalled encode stops emitting -progress lines but keeps its stdout pipe
# open, so the progress reader would block forever (this once froze the only
# media slot for hours). Kill an encode that goes this long with no progress,
# well before the full wall-clock cap above.
FFMPEG_STALL_TIMEOUT_S = int(os.getenv("FFMPEG_STALL_TIMEOUT_S", "300"))
# ...and no advance of the OUTPUT clock for this long (0 disables). A slow
# encode still advances; a wedged graph prints progress blocks forever.
FFMPEG_PROGRESS_STALL_S = int(os.getenv("FFMPEG_PROGRESS_STALL_S", "600"))
# An encode that RUNS AWAY is loud, not silent: it emits -progress forever, so
# the stall cap above can never fire and the wall-clock cap is an hour away.
# But we know exactly how long the output must be, so out_time sailing past it
# is not a heuristic — it is proof the filtergraph cannot terminate. Kill on
# that and a runaway dies in seconds instead of occupying a slot for an hour.
# Generous multiplier + floor so no legitimate encode is ever near it.
FFMPEG_OVERRUN_FACTOR = float(os.getenv("FFMPEG_OVERRUN_FACTOR", "1.25"))
FFMPEG_OVERRUN_FLOOR_S = float(os.getenv("FFMPEG_OVERRUN_FLOOR_S", "10"))


def require_core():
    if WORKER_ROLE not in WORKER_ROLES:
        raise SystemExit(
            f"Worker cannot start — invalid WORKER_ROLE={WORKER_ROLE!r}; "
            f"expected one of {', '.join(sorted(WORKER_ROLES))}")
    missing = [k for k, v in {
        "DATABASE_URL": DATABASE_URL,
        "S3_ENDPOINT": S3_ENDPOINT,
        "S3_ACCESS_KEY_ID": S3_ACCESS_KEY_ID,
        "S3_SECRET_ACCESS_KEY": S3_SECRET_ACCESS_KEY,
        "S3_BUCKET": S3_BUCKET,
    }.items() if not v]
    if missing:
        raise SystemExit(f"Worker cannot start — missing env: {', '.join(missing)}")
    if EXECUTION_POLICY_MODE == "redesign":
        required = {
            "agent_turn", "mcp_tool", "shorts_plan", "preview",
            "preview_check", "final", "index", "capture", "frames",
            "track", "matte", "smatch", "clean", "stems", "fetch",
            "search", "stock_acquire", "ytprobe", "mcp_media",
        }
        covered = set()
        if _BOX_ROUTE_ALL:
            # Inside the render box every call routes to its admission.
            covered.update(required)
        if CLOUDFLARE_EXECUTOR_ENABLED and CLOUDFLARE_EXECUTOR_URL:
            covered.update(CLOUDFLARE_EXECUTOR_TYPES)
            covered.update(CLOUDFLARE_SYNCHRONOUS_TYPES)
        if MODAL_EXECUTOR_ENABLED:
            covered.update(MODAL_EXECUTOR_TYPES)
            if "mcp_tool" in MODAL_EXECUTOR_TYPES:
                covered.add("mcp_media")
        absent = sorted(required - covered)
        if absent:
            raise SystemExit(
                "Worker cannot enter EXECUTION_POLICY_MODE=redesign — "
                "no configured remote provider covers: "
                + ", ".join(absent))
    if WORKER_ROLE in ("agent", "agent_executor", "mcp_executor",
                       "shorts_executor") \
            and not REMOTE_EXECUTOR_URL and not MODAL_EXECUTOR_ENABLED \
            and not _BOX_ROUTE_ALL \
            and not (CLOUDFLARE_EXECUTOR_ENABLED and
                     CLOUDFLARE_EXECUTOR_URL):
        raise SystemExit(
            "Orchestration worker cannot start without REMOTE_EXECUTOR_URL "
            "or Cloudflare/Modal remote compute — "
            "refusing to pull media work onto the orchestration service")


def __getattr__(name):
    """The provider keys every reader takes from this module, live (the two
    OpenAI keys, and Anthropic's since P0 #60): the sealed row outranks the
    environment (provider_creds.py, 6 Nov 2026), and a rotated key lands
    without a restart."""
    if name == "OPENAI_API_KEY":
        import provider_creds
        return provider_creds.key("OPENAI_API_KEY") or _OPENAI_ENV_KEY
    if name == "ANTHROPIC_API_KEY":
        import provider_creds
        return provider_creds.key("ANTHROPIC_API_KEY") or _ANTHROPIC_ENV_KEY
    if name == "VISION_API_KEY":
        explicit = os.getenv("VISION_API_KEY", "")
        if not explicit and VISION_BASE_URL == OPENAI_BASE_URL:
            return __getattr__("OPENAI_API_KEY")
        return _VISION_ENV_KEY
    raise AttributeError(f"module 'config' has no attribute {name!r}")

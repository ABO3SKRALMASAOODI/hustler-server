"""
Credits logic — per-model cost-based pricing.

Model tiers:
  V6      = Claude Haiku 4.5    (Free+ plans)
  V6 Pro  = Claude Sonnet 4.6   (Plus/Pro+ plans)
  V7      = Claude Opus 4.6     (Ultra/Titan/Ace plans)

Anthropic pricing (per million tokens):
                    Input   Output  Cache Write  Cache Read
  Haiku 4.5         $1.00   $5.00   $1.25        $0.10
  Sonnet 4.6        $3.00   $15.00  $3.75        $0.30
  Opus 4.6          $5.00   $25.00  $6.25        $0.50

1 credit = $0.005 of real model cost (model_prices.USD_PER_CREDIT), i.e. a
credit is spent at TWICE what the model costs us. That factor IS the margin —
see the plan table in routes/paddle.py. It was 1:1 with cost until round 49,
which left the annual tiers at 28-40% and made an intro discount on an annual
plan a below-cost sale.

Free users   : no credits. Studio send/drop shows subscribe cards.
Subscribed   : 20 credits / day (resets daily) + monthly pool from plan
Spend order  : daily first → bonus → monthly pool
Monthly pool : wiped and refreshed on each billing cycle (handled by webhook)
Bonus pool   : leftover historical grants only; new signups get 0
"""

import datetime
import math

# A credit costs the user twice what the model costs us (round 49). Imported
# rather than restated so the legacy app-builder lane and the video lane cannot
# drift into meaning two different things by the word "credit" — the worker
# charges video turns through this same constant (worker/db.charge_turn_credits,
# via the byte-identical worker/model_prices.py).
from model_prices import USD_PER_CREDIT
from plan_catalog import PLAN_MONTHLY_CREDITS

# ── Per-model pricing (per million tokens) ────────────────────────────────────

MODEL_PRICING = {
    "V6": {
        "anthropic_model": "claude-haiku-4-5-20251001",
        "input":       1.00,
        "output":      5.00,
        "cache_write": 1.25,
        "cache_read":  0.10,
    },
    "V6-pro": {
        "anthropic_model": "claude-sonnet-4-6",
        "input":       3.00,
        "output":      15.00,
        "cache_write": 3.75,
        "cache_read":  0.30,
    },
    "V7": {
        "anthropic_model": "claude-opus-4-6",
        "input":       5.00,
        "output":      25.00,
        "cache_write": 6.25,
        "cache_read":  0.50,
    },
}

# Fallback to Sonnet pricing if model not recognized
DEFAULT_MODEL = "V6-pro"

# ── Plan → allowed models ─────────────────────────────────────────────────────

PLAN_MODELS = {
    "free":  ["V6"],
    "plus":  ["V6", "V6-pro"],
    "pro":   ["V6", "V6-pro"],
    "ultra": ["V6", "V6-pro", "V7"],
    "titan": ["V6", "V6-pro", "V7"],
    "ace":   ["V6", "V6-pro", "V7"],
}

# ── Plan → monthly credit limits ──────────────────────────────────────────────

# Compatibility name for callers that display the allowance denominator.
PLAN_MONTHLY_LIMITS = PLAN_MONTHLY_CREDITS

DOLLARS_PER_CREDIT  = USD_PER_CREDIT
MARKUP              = 1.0   # No markup — the margin is in the burn rate above

# ── The trial allowance ───────────────────────────────────────────────────────
#
# A trial is three days of the real product, not three days of the whole
# month's pool. Before this, a trialling account was granted the FULL monthly
# grant and could burn every credit of it before Paddle had charged a cent —
# $50 of model spend on a Frontier trial somebody then cancels.
#
# So a trial grants TRIAL_CREDIT_FRACTION of the plan, and conversion to paid
# is what releases the rest (backend/routes/paddle_webhook.py grants the full
# figure the moment Paddle reports status 'active'). 10% is still a genuinely
# usable window — 200 credits on Creator is several complete edits at the
# measured cost of a turn — and it is spent at the plan's own model, so what
# they are trying is what they would buy.
TRIAL_CREDIT_FRACTION = 0.10


def trial_allowance(plan):
    """Credits a trialling account on `plan` may spend before it converts.

    Rounded UP so no plan can ever land on a 0-credit trial through a rounding
    edge, and floored at 1 for the same reason: a trial that cannot run a
    single turn is worse than no trial, because the user finds out only after
    entering a card."""
    full = PLAN_MONTHLY_LIMITS.get(plan, 0)
    if full <= 0:
        return 0
    return max(1, int(math.ceil(full * TRIAL_CREDIT_FRACTION)))

# No free credits. New accounts get 0. Send and drop in Studio are the
# conversion wall (subscription cards), not a spendable taste pool.
FREE_GRANT_CREDITS  = 0
FREE_DAILY_CREDITS  = 0
SUB_DAILY_CREDITS   = 20    # subscribers keep their daily top-up on top of the
                            # monthly pool their plan buys
INITIAL_BONUS       = FREE_GRANT_CREDITS   # legacy name, same number


_D1_FLAG_CACHE = {"value": None, "expires": 0.0}


def _studio_for_all_plans_on(conn=None):
    """Plus includes the Studio for new subscribers right now (D1;
    claude_plans.plus_studio_live: the owner's paid-feature switch on): the
    plan cards then say that Plus includes the Studio AI editor. The trial
    credit cutoff does not change this. Off, missing or unreadable: False, and the cards are
    exactly today's (Plus = MCP). Cached 30 s."""
    import time as _time
    if _D1_FLAG_CACHE["value"] is not None \
            and _time.monotonic() < _D1_FLAG_CACHE["expires"]:
        return _D1_FLAG_CACHE["value"]
    value = _read_studio_for_all_plans(conn)
    _D1_FLAG_CACHE.update(value=value, expires=_time.monotonic() + 30)
    return value


def _read_studio_for_all_plans(conn=None):
    try:
        import claude_plans
        if conn is not None:
            return bool(claude_plans.safe(conn, claude_plans.plus_studio_live,
                                          default=False))
        from flask import has_app_context
        if not has_app_context():
            return False
        import psycopg2
        from database_config import preferred_database_url
        c = psycopg2.connect(preferred_database_url(), connect_timeout=3,
                             options="-c default_transaction_read_only=on "
                                     "-c statement_timeout=1500")
        try:
            return bool(claude_plans.plus_studio_live(c))
        finally:
            c.close()
    except Exception:
        return False


# What a new Plus subscriber reads while Plus does not include the Studio
# right now (the owner's switch off, or the Claude credit line AUTO-OFF).
# Plain, no numbers, no mention of credits or of anyone's billing: the plan
# edits through MCP, as Plus did before D1. Grandfathered Plus keeps today's
# words (routes.video._studio_ai_gate).
PLUS_STUDIO_PAUSED_TEXT = (
    "Studio editing isn't included in Plus right now. Your plan edits "
    "through MCP: connect your assistant and ask it to edit this project. "
    "To edit here with Valmera AI, upgrade to Pro or Max.")


def subscribe_offer_body(conn=None):
    """402 / credits payload for the Studio upgrade cards."""
    import billing
    names = {"plus_2026": "Plus", "pro_2026": "Pro", "max_2026": "Max"}
    from catalog_rollout import shopfront_held
    from plan_catalog import COMPARISON_ONLY_PLANS
    held = shopfront_held()
    if held:
        names = {"mcp_connect": "MCP Connect", "advanced": "Advanced Editor"}
    plans = []
    for pid in names:
        prices = billing.PLAN_PRICES_USD.get(pid) or {}
        plans.append({
            "id": pid, "name": names[pid],
            "monthly": prices.get("monthly"),
            "yearly": prices.get("yearly"),
            "credits": PLAN_MONTHLY_LIMITS.get(pid)})
    body = {
        "error": "Subscribe to start editing. Cancel anytime.",
        "code": "subscribe_required", "trial_offer": True,
        "subscribe_offer": True, "trial_days": 0, "plans": plans,
        # Old clients only read plans and must never offer unavailable checkout.
        "comparison_plans": [dict(p) for p in COMPARISON_ONLY_PLANS] if held else []}
    if not held and _studio_for_all_plans_on(conn):
        # D1 for new subscribers: every card here includes the Studio AI
        # editor (the frontend reads these keys when present; prices and
        # credits are unchanged).
        body["studio_ai_plan_ids"] = ["plus_2026", "pro_2026", "max_2026"]
        body["plan_notes"] = {
            "plus_2026": "Valmera AI edits in Studio. Includes MCP."}
    import new_subscriptions
    if not new_subscriptions.accepting():
        # Owner, 31 Dec 2026: no new subscriptions. The cards read the flag;
        # older pages and other clients get the sentence.
        body["error"] = new_subscriptions.STUDIO_MESSAGE
        body.update(new_subscriptions.closed_flag())
    return body

# ── Core conversion (model-aware) ─────────────────────────────────────────────

def tokens_to_credits(input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, model="V6-pro"):
    """Convert token usage to credits based on the model's pricing."""
    pricing = MODEL_PRICING.get(model, MODEL_PRICING[DEFAULT_MODEL])

    cost_dollars = (
        (input_tokens       * pricing["input"])       +
        (output_tokens      * pricing["output"])      +
        (cache_write_tokens * pricing["cache_write"]) +
        (cache_read_tokens  * pricing["cache_read"])
    ) / 1_000_000

    cost_dollars *= MARKUP
    return round(cost_dollars / DOLLARS_PER_CREDIT, 2)


def get_anthropic_model(V_model):
    """Convert V model name to Anthropic API model string."""
    pricing = MODEL_PRICING.get(V_model, MODEL_PRICING[DEFAULT_MODEL])
    return pricing["anthropic_model"]


def is_model_allowed(plan, V_model):
    """Check if a plan allows access to a given model."""
    allowed = PLAN_MODELS.get(plan, PLAN_MODELS["free"])
    return V_model in allowed


# ── Daily refresh ─────────────────────────────────────────────────────────────

def refresh_daily_credits(conn, user_id: int, is_subscribed: bool,
                          daily_top_up: bool = None):
    """
    Every day: reset a SUBSCRIBER's daily pool to 20 (never accumulates).
    Free users are not topped up at all — their allowance is the one-time
    FREE_GRANT_CREDITS in the bonus pool, so the number they see only ever
    goes down. Monthly pool is untouched here — managed by webhook only.
    Combined balance shown to user = daily + bonus + monthly.

    `daily_top_up` separates "is a subscriber" from "gets 20 a day", which
    stopped being the same question when trials were capped at 10% of the plan
    (round 49). A trialling account IS subscribed, so without this it collects
    20 more credits every day of a 3-day trial — 60 on top of a 200-credit cap,
    which is 30% more than the paywall says it is. Defaults to is_subscribed,
    so every existing caller behaves exactly as before.

    Only hits the DB with a write when the date has actually changed,
    avoiding unnecessary FOR UPDATE locks on every status poll.
    """
    if daily_top_up is None:
        daily_top_up = is_subscribed
    today = datetime.date.today()

    with conn.cursor() as cur:
        cur.execute(
            """SELECT credits_daily, credits_daily_reset, credits_monthly, credits_bonus
               FROM users WHERE id = %s""",
            (user_id,)
        )
        row = cur.fetchone()
        if not row:
            return 0

        # NULL means "no daily pool", not "20". Defaulting a missing column to
        # a number hands out credits nobody granted.
        daily      = float(row["credits_daily"] or 0)
        reset_date = row["credits_daily_reset"]
        monthly    = float(row["credits_monthly"] or 0)
        bonus      = float(row.get("credits_bonus") or 0)

        if isinstance(reset_date, str):
            reset_date = datetime.date.fromisoformat(reset_date)

        # A free user's daily pool is never refilled, but the date still has to
        # advance — otherwise this branch re-runs on every poll, taking a write
        # lock each time. Whatever is left in their daily column (legacy users
        # carry up to 20) is theirs to spend; it just never grows back.
        if (reset_date is None or reset_date < today) and not daily_top_up:
            cur.execute(
                "UPDATE users SET credits_daily_reset = %s, "
                "credits_balance = credits_daily + credits_bonus "
                "+ credits_monthly WHERE id = %s",
                (today, user_id)
            )
            conn.commit()
        elif reset_date is None or reset_date < today:
            daily = SUB_DAILY_CREDITS
            cur.execute(
                """UPDATE users
                   SET credits_daily = %s,
                       credits_daily_reset = %s,
                       credits_balance = %s + credits_bonus + credits_monthly
                   WHERE id = %s""",
                (daily, today, daily, user_id)
            )
            conn.commit()
        else:
            cur.execute(
                "UPDATE users SET credits_balance = %s + credits_bonus + credits_monthly WHERE id = %s",
                (daily, user_id)
            )
            conn.commit()

    with conn.cursor() as cur:
        cur.execute("SELECT credits_balance FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return row["credits_balance"] if row else 0


# ── Get balance ───────────────────────────────────────────────────────────────

def _trial_status(conn, user_id: int):
    """This account's Paddle-reported trial status, or None.

    Its own query rather than a column on the main SELECT because the trial
    columns are added by hand in the Render shell (see trial_state.py) and this
    function must keep working on a database where they do not exist yet.
    """
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT trial_status FROM users WHERE id = %s",
                        (user_id,))
            row = cur.fetchone()
        return (row or {}).get("trial_status")
    except Exception:
        try:
            conn.rollback()     # a missing column poisons the transaction
        except Exception:
            pass
        return None


def get_balance(conn, user_id: int) -> dict:
    with conn.cursor() as cur:
        try:
            cur.execute(
                "SELECT credits_balance, is_subscribed, plan, "
                "credits_monthly_limit, email FROM users WHERE id = %s",
                (user_id,)
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            cur.execute(
                "SELECT credits_balance, is_subscribed, plan, email FROM users "
                "WHERE id = %s",
                (user_id,)
            )
        row = cur.fetchone()
        if not row:
            return {"balance": 0, "is_subscribed": False, "plan": "free",
                    "plan_limit": 0, "subscribe_gated": True}

    is_subscribed = bool(row["is_subscribed"])
    plan = row.get("plan") or "free"
    from plan_catalog import MONTHLY_CYCLE_PLANS, daily_credits_for_plan
    if is_subscribed and plan in MONTHLY_CYCLE_PLANS:
        import contract_credits
        contract_credits.refresh(conn, user_id)
    trialing = is_subscribed and _trial_status(conn, user_id) == "trialing"
    # A trial gets no daily top-up — otherwise three days of 20 lands 30% on
    # top of the 10% cap the paywall quotes.
    balance = refresh_daily_credits(conn, user_id, is_subscribed,
                                    daily_top_up=is_subscribed and not trialing and daily_credits_for_plan(plan) > 0)

    monthly = PLAN_MONTHLY_LIMITS.get(plan, 0)
    try:
        stored_limit = int(row.get("credits_monthly_limit") or 0)
    except (TypeError, ValueError):
        stored_limit = 0
    if stored_limit > 0:
        # Grandfathered trials / old-price subscribers keep the grant they
        # were sold, not the current shopfront number.
        monthly = stored_limit
    if trialing:
        # The denominator during a trial is the trial allowance itself. Showing
        # "x / 2,000" to someone who can only spend 200 of them is the kind of
        # number that reads as a bug the moment the wall arrives.
        plan_limit = stored_limit or trial_allowance(plan)
    elif is_subscribed:
        plan_limit = daily_credits_for_plan(plan) + monthly
    else:
        plan_limit = FREE_GRANT_CREDITS

    empty = float(balance or 0) < 1
    # A refused card, if there is one. Attached HERE rather than at each call
    # site so every surface that already asks for a balance — the studio meter,
    # the account page, both 402 paths in routes/video.py — learns about the
    # decline without a second request. Spreads {} when nothing is wrong, so no
    # existing client changes shape.
    import billing
    email = (row.get("email") or "").lower()
    subscribe_gated = (not is_subscribed) and email != "thevalmera@gmail.com"
    out = {
        **billing.payment_state(conn, user_id),
        "balance": balance,
        "is_subscribed": is_subscribed,
        "plan": plan,
        "plan_limit": plan_limit,
        "trialing": trialing,
        "subscribe_gated": subscribe_gated,
        "free_trial_exhausted": (not is_subscribed) and empty,
        "trial_cap_reached": trialing and empty,
    }
    # Owner decision D1 for NEW subscribers (claude_plans, app_kv
    # studio_for_all_plans, default off): only present when it is true, so
    # with the flag off this payload is exactly today's.
    if is_subscribed and plan == "plus_2026":
        import claude_plans
        if claude_plans.safe(conn, claude_plans.studio_included, user_id,
                             plan, True, default=False):
            out["studio_ai_included"] = True
        elif claude_plans.safe(conn, claude_plans.paused_for, user_id,
                               plan, True, default=False):
            # A NEW Plus subscriber while Studio-in-Plus is off or AUTO-OFF:
            # the Studio shows the MCP path with this plain line.
            out["studio_ai_paused"] = True
            out["studio_ai_notice"] = PLUS_STUDIO_PAUSED_TEXT
    if is_subscribed or subscribe_gated:
        # Lane P (13 Nov): the Studio's empty start tells a paying account
        # that its first upload becomes a finished film by itself (an
        # MCP-only plan's start used to say only "edit with your assistant").
        # A never-paid account the free trial would admit gets it too: the
        # Studio then prepares the browser's proxy for that upload, so the
        # First cut starts while a multi-GB original is still going up (user
        # 3023, 13 Nov: 31 minutes of a 3.6 GB upload before anything began).
        # Present only when true.
        try:
            import free_trial
            with conn.cursor() as fcur:
                fcur.execute("SAVEPOINT first_cut_on_upload")
                try:
                    if free_trial.first_cut_on_upload(
                            fcur, user_id, subscribed=bool(is_subscribed)):
                        out["first_cut_on_upload"] = True
                    fcur.execute("RELEASE SAVEPOINT first_cut_on_upload")
                except Exception:
                    fcur.execute("ROLLBACK TO SAVEPOINT first_cut_on_upload")
                    fcur.execute("RELEASE SAVEPOINT first_cut_on_upload")
        except Exception:
            pass
    if subscribe_gated:
        out["subscribe_offer"] = subscribe_offer_body(conn)
    return out


# ── Check before job ──────────────────────────────────────────────────────────

def check_and_reserve(conn, user_id: int, min_credits: float = 1.0) -> bool:
    info = get_balance(conn, int(user_id))
    return info["balance"] >= min_credits


# ── Concurrency check ─────────────────────────────────────────────────────────

def count_running_jobs(conn, user_id: int, stale_minutes: int = 15) -> int:
    """
    Return how many jobs this user currently has in 'running' state.
    Auto-expires jobs that have been stuck in 'running' for longer than
    stale_minutes (default 15) — handles crashes, API failures, etc.
    """
    with conn.cursor() as cur:
        # First: mark any stale running jobs as failed
        cur.execute(
            """
            UPDATE jobs
            SET state = 'failed'
            WHERE user_id = %s
              AND state = 'running'
              AND updated_at < NOW() - INTERVAL '%s minutes'
            """,
            (user_id, stale_minutes)
        )
        conn.commit()

        # Then count what's genuinely still running
        cur.execute(
            "SELECT COUNT(*) as cnt FROM jobs WHERE user_id = %s AND state = 'running'",
            (user_id,)
        )
        row = cur.fetchone()
        return row["cnt"] if row else 0

# ── Deduct after job ──────────────────────────────────────────────────────────

def deduct_credits(conn, user_id: int, job_id: str, turn: int, tokens_used: int,
                   input_tokens: int = 0, output_tokens: int = 0,
                   cache_write_tokens: int = 0, cache_read_tokens: int = 0,
                   model: str = "V6-pro"):
    if input_tokens or output_tokens or cache_write_tokens or cache_read_tokens:
        credits_used = tokens_to_credits(input_tokens, output_tokens,
                                         cache_write_tokens, cache_read_tokens,
                                         model=model)
    else:
        credits_used = tokens_to_credits(tokens_used, 0, 0, 0, model=model)

    with conn.cursor() as cur:
        # Deduct in order: daily → bonus → monthly
        cur.execute(
            "SELECT credits_daily, credits_bonus, credits_monthly FROM users WHERE id = %s FOR UPDATE",
            (user_id,)
        )
        row = cur.fetchone()
        daily   = float(row["credits_daily"] or 0)
        bonus   = float(row.get("credits_bonus") or 0)
        monthly = float(row["credits_monthly"] or 0)

        remaining = credits_used

        # 1. Deduct from daily first
        if daily >= remaining:
            daily -= remaining
            remaining = 0
        else:
            remaining -= daily
            daily = 0

        # 2. Then from bonus
        if remaining > 0:
            if bonus >= remaining:
                bonus -= remaining
                remaining = 0
            else:
                remaining -= bonus
                bonus = 0

        # 3. Then from monthly
        if remaining > 0:
            monthly = max(0, monthly - remaining)

        cur.execute(
            """UPDATE users
               SET credits_daily = %s,
                   credits_bonus = %s,
                   credits_monthly = %s,
                   credits_balance = %s + %s + %s
               WHERE id = %s""",
            (daily, bonus, monthly, daily, bonus, monthly, user_id)
        )
        cur.execute(
            """INSERT INTO job_credits (job_id, user_id, turn, tokens_used, credits_used)
               VALUES (%s, %s, %s, %s, %s)""",
            (job_id, user_id, turn, tokens_used, credits_used)
        )
        conn.commit()

    return credits_used


# ── Per-job breakdown ─────────────────────────────────────────────────────────

def get_job_credits(conn, job_id: str) -> list:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT turn, tokens_used, credits_used FROM job_credits
               WHERE job_id = %s ORDER BY turn ASC""",
            (job_id,)
        )
        rows = cur.fetchall()
    return [{"turn": r["turn"], "tokens_used": r["tokens_used"], "credits_used": float(r["credits_used"])} for r in rows]

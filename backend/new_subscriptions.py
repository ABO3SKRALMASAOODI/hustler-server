"""Whether Valmera sells subscriptions right now.

Owner, 31 Dec 2026: "cancel the renewal of all subscriptions and do not accept
new subs". Every running subscription ends at its paid period, and nothing may
start one, renew one or bring a cancelled one back: a new checkout, an upgrade
(a second checkout), a plan or billing-period change, resuming a scheduled
cancellation, or the "stay" discount that also resumes it. Cancelling, account
status, webhooks for money already in flight and the paid period itself are
untouched.

CLOSED is the state in the code. To sell again without a deploy, the owner's
row ``app_kv.new_subscriptions`` = {"open": true}; anything else, a missing row
or a failed read stays closed, because a sale taken by mistake charges a card.
"""
import json
import threading
import time

import psycopg2
from flask import jsonify

from database_config import preferred_database_url

KEY = "new_subscriptions"
CODE = "subscriptions_closed"
MESSAGE = ("Valmera isn't accepting new subscriptions right now. "
           "Nothing was charged.")
# The Studio's reply to an edit request from an account without a plan.
STUDIO_MESSAGE = ("Valmera isn't accepting new subscriptions right now, so "
                  "editing isn't available on this account.")
RENEWAL_MESSAGE = ("Valmera subscriptions aren't renewing right now. You keep "
                   "your plan until the end of the period you've paid for.")
TTL_S = 30.0

_lock = threading.Lock()
_cache = {"open": False, "expires": 0.0}


def _read():
    conn = psycopg2.connect(
        preferred_database_url(), connect_timeout=3,
        options="-c default_transaction_read_only=on "
                "-c statement_timeout=1500")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM app_kv WHERE key = %s", (KEY,))
            row = cur.fetchone()
    finally:
        conn.close()
    value = row[0] if row else None
    if isinstance(value, str):
        value = json.loads(value)
    return isinstance(value, dict) and value.get("open") is True


def accepting():
    """True only while the owner's row says new subscriptions are open."""
    with _lock:
        if time.monotonic() < _cache["expires"]:
            return _cache["open"]
        try:
            _cache["open"] = _read()
        except Exception as error:
            _cache["open"] = False
            print(f"⚠️ new_subscriptions read failed, staying closed: "
                  f"{type(error).__name__}", flush=True)
        _cache["expires"] = time.monotonic() + TTL_S
        return _cache["open"]


def closed_flag():
    """Merged into answers the pages read; nothing is added while open."""
    return {} if accepting() else {"new_subscriptions_open": False}


def closed_response(message=MESSAGE):
    """The answer of every route that would start or continue a subscription,
    or None while Valmera sells."""
    if accepting():
        return None
    return jsonify({"error": message, "code": CODE, "retryable": False}), 409

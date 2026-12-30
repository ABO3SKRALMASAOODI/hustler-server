from flask import Blueprint, request, jsonify
import requests
import os
import jwt
import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import psycopg2
from psycopg2.extras import RealDictCursor

import new_subscriptions
import offers
from database_config import preferred_database_url
from plan_catalog import (
    PLAN_PRICES_USD,
    PLANS_LIVE,
    PLANS_SANDBOX,
    PURCHASABLE_PLANS, MONTHLY_CYCLE_PLANS, available_plans,
)

paddle_bp = Blueprint('paddle', __name__)

# User-facing billing requests run on synchronous web workers. A provider
# socket without a deadline can occupy one forever and eventually starve every
# checkout/account request. Keep connection failure short and allow enough
# time for Paddle to finish a normal control-plane mutation.
PADDLE_API_TIMEOUT = (3.05, 12)


def _paddle_unavailable(action, error):
    print(f"⚠️ Paddle {action} unavailable: {error}", flush=True)
    return jsonify({
        "error": "The payment service is temporarily unavailable. Please "
                 "try again.",
        "retryable": True,
    }), 503


def get_offers_db():
    """A short-lived connection for offer bookkeeping.

    Deliberately NOT models.get_db(): that one is cached on flask.g for the
    whole request and shared with the caller, and offers.py rolls back on its
    own errors — which on a shared connection would discard somebody else's
    work. A private connection makes the offer path unable to affect anything
    around it.
    """
    return psycopg2.connect(preferred_database_url(), connect_timeout=3,
                            cursor_factory=RealDictCursor)

PLANS = PLANS_SANDBOX if os.environ.get('PADDLE_MODE') == 'sandbox' else PLANS_LIVE


def _subscription_snapshot(user_id):
    """The account facts used to guard checkout and price a plan change."""
    conn = get_offers_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT plan, is_subscribed, subscription_id,
                       credits_monthly, credits_monthly_limit
                  FROM users
                 WHERE id = %s
            """, (int(user_id),))
            return cur.fetchone() or {}
    finally:
        conn.close()


def get_paddle_base():
    is_sandbox = os.environ.get('PADDLE_MODE') == 'sandbox'
    return "https://sandbox-api.paddle.com" if is_sandbox else "https://api.paddle.com"


def paddle_headers():
    return {
        "Authorization": f"Bearer {os.environ['PADDLE_API_KEY']}",
        "Content-Type": "application/json"
    }


def decode_token(auth_header):
    if not auth_header:
        return None, None
    token = auth_header.split(" ")[1]
    payload = jwt.decode(token, os.environ['SECRET_KEY'], algorithms=["HS256"])
    return payload.get('sub'), payload.get('email')


def _new_plan_readiness(plan):
    if plan not in {"advanced", "pro_2026", "max_2026"}:
        return None
    from provider_readiness import advanced_readiness
    if not advanced_readiness()["ready"]:
        return jsonify({"error": "Advanced editing is temporarily unavailable. No checkout was created and you have not been charged. Please try again later.", "code": "advanced_unavailable", "retryable": True}), 503
    return None


@paddle_bp.route('/paddle/checkout-config', methods=['POST'])
def checkout_config():
    """What the browser needs to open an INLINE Paddle checkout itself.

    Why the browser creates the transaction and not us: Paddle.js can only
    render inline for a transaction that is already `ready`, and a transaction
    we create server-side is `draft` — it has no customer and no address, and
    we cannot invent either. Faced with a draft, Paddle.js does not error; it
    silently redirects to its hosted page to collect those details, which is
    exactly the "nice page, then the old checkout two seconds later" bounce.
    Opening with `items` lets Paddle create the transaction AND collect the
    address inside our own frame.

    The price id and the email are returned from HERE rather than hardcoded in
    the bundle so the client can never pick a price we did not authorise, and
    the email is the JWT's, not whatever the page felt like sending.
    """
    closed = new_subscriptions.closed_response()
    if closed:
        return closed

    try:
        user_id, user_email = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401
    if not user_id:
        return jsonify({"error": "Missing token"}), 401

    data = request.json or {}
    plan = data.get('plan', 'pro_2026')
    billing = 'yearly' if data.get('billing') == 'yearly' else 'monthly'
    if plan not in PLANS:
        return jsonify({"error": "Invalid plan"}), 400
    if plan not in PURCHASABLE_PLANS:
        return jsonify({"error": "That plan is no longer available."}), 400

    price_id = (PLANS[plan]['yearly_price_id'] if billing == 'yearly'
                else PLANS[plan]['price_id'])
    # The list price of exactly this price id, so the checkout summary quotes
    # the server's number rather than a figure baked into the browser bundle.
    out = {"price_id": price_id, "email": user_email,
           "user_id": str(user_id), "plan": plan, "billing": billing,
           "price_usd": (PLAN_PRICES_USD.get(plan) or {}).get(billing)}

    upgrade, error = _upgrade_checkout_context(user_id, plan, billing)
    if error:
        body, status = error
        return jsonify(body), status
    if upgrade:
        out.update(upgrade)

    # The intro discount is decided HERE, by the server, from the user's own
    # offer row — never from a flag the browser sends. The client cannot ask
    # for a discount it has not been granted, and cannot keep one past its
    # expiry, because the only thing it ever receives is an id we chose to put
    # in this response.
    #
    # Monthly only, and entry tiers only: the discount covers the first billing
    # period, which on an annual price would be a whole year of credits sold
    # below cost, and on Frontier would be a month sold at exactly cost.
    # offers.DISCOUNTABLE_PLANS is the list, and Paddle enforces the same thing
    # via the discount's restrict_to — so a checkout that slipped past this
    # branch would still be refused rather than honoured.
    if (not upgrade and billing == 'monthly'
            and plan in offers.DISCOUNTABLE_PLANS):
        conn = get_offers_db()
        try:
            offer = offers.live_offer(conn, user_id)
            did = offers.discount_id() if offer else None
            if offer and did:
                out["discount_id"] = did
                out["percent_off"] = offer["percent_off"]
                out["offer_seconds_remaining"] = offers.seconds_left(offer)
                offers.mark_served(conn, user_id, offer["kind"])
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return jsonify(out)


# ── Create checkout session ───────────────────────────────────────────────────

@paddle_bp.route('/paddle/create-checkout-session', methods=['POST'])
def create_checkout_session():
    closed = new_subscriptions.closed_response()
    if closed:
        return closed

    try:
        user_id, user_email = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401
    if not user_id:
        return jsonify({"error": "Missing token"}), 401

    data = request.json or {}
    plan = data.get('plan', 'pro_2026')
    billing = 'yearly' if data.get('billing') == 'yearly' else 'monthly'

    if plan not in PLANS:
        return jsonify({"error": "Invalid plan"}), 400
    if plan not in PURCHASABLE_PLANS:
        return jsonify({"error": "That plan is no longer available."}), 400

    # Pick the right price ID based on billing interval
    if billing == 'yearly':
        price_id = PLANS[plan]['yearly_price_id']
    else:
        price_id = PLANS[plan]['price_id']

    upgrade, error = _upgrade_checkout_context(user_id, plan, billing)
    if error:
        response_body, status = error
        return jsonify(response_body), status

    custom_data = {"user_id": user_id, "plan": plan, "billing": billing}
    if upgrade:
        custom_data["upgrade_token"] = upgrade["upgrade_token"]
    body = {
        "items": [{"price_id": price_id, "quantity": 1}],
        "customer": {"email": user_email} if user_email else {},
        "custom_data": custom_data,
        "collection_mode": "automatic",
        "checkout": {"success_url": "https://valmera.io/purchase-success"}
    }
    if upgrade and upgrade.get("discount_id"):
        body["discount_id"] = upgrade["discount_id"]

    # The intro discount, on the HOSTED fallback path. Eligibility is the
    # server's call from the user's own offer row — `use_promo` from the client
    # is not consulted at all, because a discount a browser can ask for is a
    # discount anyone can take. Monthly + entry tiers only (offers.py).
    if (not upgrade and billing == 'monthly'
            and plan in offers.DISCOUNTABLE_PLANS):
        conn = None
        try:
            conn = get_offers_db()
            offer = offers.live_offer(conn, user_id)
            did = offers.discount_id() if offer else None
            if offer and did:
                body["discount_id"] = did
                offers.mark_served(conn, user_id, offer["kind"])
                print(f"🎉 {offer['percent_off']}% offer applied for user "
                      f"{user_id} ({offer['kind']})")
        except Exception as e:
            print(f"⚠️ Offer check failed: {e}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    print(f'🎯 Checkout: plan={plan}, billing={billing}')

    try:
        response = requests.post(
            f"{get_paddle_base()}/transactions",
            headers=paddle_headers(),
            json=body,
            timeout=PADDLE_API_TIMEOUT,
        )
    except requests.RequestException as error:
        return _paddle_unavailable("checkout creation", error)
    # Paddle transaction responses can contain customer and checkout details.
    # A status code is enough for operations; never copy the provider body into
    # shared application logs.
    print(f"🔁 Paddle checkout response status={response.status_code}",
          flush=True)

    if response.status_code != 201:
        return jsonify({"error": "Failed to create checkout session",
                        "details": response.text[:300]}), 502

    try:
        resp_data = response.json()
        checkout_url = resp_data["data"]["checkout"]["url"]
        transaction_id = resp_data["data"]["id"]
    except (KeyError, TypeError, ValueError) as error:
        print(f"⚠️ Paddle checkout returned an invalid response: {error}",
              flush=True)
        return jsonify({"error": "The payment service returned an invalid "
                               "checkout response. Please try again.",
                        "retryable": True}), 502
    # The transaction id is what lets the frontend open Paddle.js INLINE, on
    # our own dark page, instead of sending the user to Paddle's hosted white
    # two-column page. checkout_url is still returned so any older client (and
    # the fallback path when Paddle.js fails to load) keeps working.
    return jsonify({"checkout_url": checkout_url,
                    "txn_id": transaction_id,
                    "plan": plan, "billing": billing})


# ── Check promo eligibility ──────────────────────────────────────────────────

@paddle_bp.route('/billing/offer', methods=['GET'])
def billing_offer():
    """Compatibility endpoint for retired discounts; pricing stays at list price.

    Always return a body, including when an old client has expired credentials.
    Offer history is retained for billing audit and delayed Paddle webhooks.
    """
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"active": False}), 200
    if not user_id or not new_subscriptions.accepting():
        return jsonify({"active": False}), 200

    conn = None
    try:
        conn = get_offers_db()
        return jsonify(offers.public(conn, user_id)), 200
    except Exception as e:
        print(f"⚠️ offer lookup failed: {e}")
        return jsonify({"active": False}), 200
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@paddle_bp.route('/billing/plan-includes', methods=['GET'])
def billing_plan_includes():
    """What the shopfront plans include RIGHT NOW, for the plan cards a
    visitor sees without a Studio offer (/subscribe). Public, no account,
    no prices (those stay in the catalogue): only the D1 keys of the Studio
    offer, present while Plus includes the Studio for new subscribers (the
    owner's switch on and the Claude credit line open), absent otherwise.
    Cached 30 s (credits._studio_for_all_plans_on)."""
    try:
        from credits import subscribe_offer_body
        body = subscribe_offer_body()
    except Exception as e:
        print(f"⚠️ plan-includes lookup failed: {e}")
        body = {}
    ids = body.get("studio_ai_plan_ids") or []
    out = {"plus_studio": "plus_2026" in ids,
           **new_subscriptions.closed_flag()}
    if ids:
        out["studio_ai_plan_ids"] = ids
        out["plan_notes"] = body.get("plan_notes") or {}
    return jsonify(out), 200


# Kept under its old name so an older cached frontend bundle keeps working; the
# body is the new shape plus the one field that page read.
@paddle_bp.route('/paddle/promo-status', methods=['GET'])
def promo_status():
    resp = billing_offer()
    body = resp[0].get_json() if isinstance(resp, tuple) else resp.get_json()
    body = dict(body or {})
    body["eligible"] = bool(body.get("active"))
    return jsonify(body), 200


# ── Upgrade / downgrade ───────────────────────────────────────────────────────

def _price_id(plan, billing):
    key = "yearly_price_id" if billing == "yearly" else "price_id"
    return PLANS[plan][key]


def _subscription_item(subscription):
    items = subscription.get("items") or []
    return items[0] if items else {}


def _subscription_period(subscription):
    cycle = (subscription.get("billing_cycle") or
             ((_subscription_item(subscription).get("price") or {})
              .get("billing_cycle") or {}))
    return "yearly" if cycle.get("interval") == "year" else "monthly"


def _minor_units(value, fallback=0):
    try:
        return int(Decimal(str(value)).quantize(Decimal("1"),
                                                rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return fallback


def _current_price_minor(subscription, current_plan, current_billing):
    price = (_subscription_item(subscription).get("price") or {})
    amount = (price.get("unit_price") or {}).get("amount")
    fallback = int(PLAN_PRICES_USD.get(current_plan, {})
                   .get(current_billing, 0) * 100)
    return _minor_units(amount, fallback)


def _upgrade_credit(current_price_minor, target_price_minor,
                    remaining_credits, current_limit):
    """Return (credit minor units, discount percent) for unused plan credits.

    Daily top-ups and bonus credits are deliberately excluded: the customer
    keeps those balances. Only the unspent monthly pool was bought with the
    plan being replaced, so only that pool offsets the upgrade charge.
    """
    try:
        remaining = max(Decimal("0"), Decimal(str(remaining_credits or 0)))
        limit = max(Decimal("0"), Decimal(str(current_limit or 0)))
    except InvalidOperation:
        remaining, limit = Decimal("0"), Decimal("0")
    if not current_price_minor or not target_price_minor or limit <= 0:
        return 0, Decimal("0")
    fraction = min(Decimal("1"), remaining / limit)
    credit = (Decimal(current_price_minor) * fraction).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP)
    credit = min(credit, Decimal(target_price_minor))
    percent = (credit * Decimal("100") / Decimal(target_price_minor)).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if credit > 0:
        percent = max(Decimal("0.01"), percent)
    return int(credit), percent


def _upgrade_checkout_quote(snapshot, subscription, new_plan, billing):
    current_item = _subscription_item(subscription)
    current_price_id = (current_item.get("price") or {}).get("id")
    current_plan = _plan_from_price(current_price_id) or snapshot.get("plan")
    current_billing = _subscription_period(subscription)
    current_credits = (PLANS.get(current_plan) or {}).get(
        "monthly_credits", snapshot.get("credits_monthly_limit") or 0)
    target_credits = PLANS[new_plan]["monthly_credits"]
    if target_credits <= current_credits:
        return None

    current_pool_value = _current_price_minor(
        subscription, current_plan, current_billing)
    if current_billing == "yearly":
        # The stored balance is one month's credit pool even when access was
        # prepaid annually, so value that pool at one twelfth of the localized
        # annual price rather than treating it as an entire year's purchase.
        current_pool_value = _minor_units(
            Decimal(current_pool_value) / Decimal("12"))
    target_catalog_minor = int(PLAN_PRICES_USD[new_plan][billing] * 100)
    try:
        eligible_remaining = max(
            Decimal("0"), Decimal(str(snapshot.get("credits_monthly") or 0)))
    except InvalidOperation:
        eligible_remaining = Decimal("0")
    if subscription.get("status") == "trialing":
        eligible_remaining = Decimal("0")
    catalog_credit, percent = _upgrade_credit(
        current_pool_value,
        target_catalog_minor,
        eligible_remaining,
        snapshot.get("credits_monthly_limit"),
    )
    return {
        "is_upgrade": True,
        "from_plan": current_plan,
        "to_plan": new_plan,
        "billing": billing,
        "from_subscription_id": snapshot.get("subscription_id"),
        "remaining_plan_credits": float(eligible_remaining),
        "credit_value_minor": catalog_credit,
        "full_charge_minor": target_catalog_minor,
        "charge_minor": max(0, target_catalog_minor - catalog_credit),
        "currency": "USD",
        "discount_percent": float(percent),
    }


def _create_upgrade_discount(user_id, quote, new_price_id):
    percent = Decimal(str(quote["discount_percent"]))
    if percent <= 0:
        return None
    amount = format(percent, "f").rstrip("0").rstrip(".")
    expires = (datetime.datetime.now(datetime.timezone.utc)
               + datetime.timedelta(minutes=20)).isoformat().replace(
                   "+00:00", "Z")
    body = {
        "description": ("Unused-credit upgrade "
                        f"{quote['from_subscription_id']}"),
        "type": "percentage",
        "mode": "custom",
        "amount": amount,
        # Paddle rejects a discount ID at checkout when this is false. The
        # random generated code is still single-use, short-lived, and limited
        # to the exact upgrade price below.
        "enabled_for_checkout": True,
        "recur": False,
        "usage_limit": 1,
        "restrict_to": [new_price_id],
        "expires_at": expires,
        "custom_data": {
            "kind": "unused_credit_upgrade",
            "user_id": str(user_id),
            "subscription_id": quote["from_subscription_id"],
            "from_plan": quote["from_plan"],
            "to_plan": quote["to_plan"],
            "remaining_plan_credits": quote["remaining_plan_credits"],
        },
    }
    response = requests.post(
        f"{get_paddle_base()}/discounts", headers=paddle_headers(), json=body,
        timeout=PADDLE_API_TIMEOUT)
    if response.status_code != 201:
        raise RuntimeError("Paddle could not create the upgrade credit")
    discount_id = (response.json().get("data") or {}).get("id")
    if not discount_id:
        raise RuntimeError("Paddle returned no upgrade-credit discount")
    return discount_id


def _upgrade_token(user_id, quote, discount_id):
    now = datetime.datetime.now(datetime.timezone.utc)
    return jwt.encode({
        "purpose": "subscription_upgrade",
        "sub": str(user_id),
        "from_subscription_id": quote["from_subscription_id"],
        "from_plan": quote["from_plan"],
        "to_plan": quote["to_plan"],
        "billing": quote["billing"],
        "discount_id": discount_id,
        "iat": now,
        # Paddle retries webhooks for days. Keep the signed correlation valid
        # through those retries; the actual discount still expires in 20 min.
        "exp": now + datetime.timedelta(days=7),
    }, os.environ["SECRET_KEY"], algorithm="HS256")


def _annual_contract_change_error(snapshot, subscription):
    """Keep prepaid new contracts intact until a term-aware switch exists."""
    price_id = ((_subscription_item(subscription).get("price") or {}).get("id"))
    plan = _plan_from_price(price_id) or snapshot.get("plan")
    if plan in MONTHLY_CYCLE_PLANS and _subscription_period(subscription) == "yearly":
        return {
            "error": "Your annual plan and monthly credits stay active for the "
                     "full paid year. To choose a different plan or billing "
                     "period, cancel renewal and subscribe after that term "
                     "ends. Nothing has changed or been charged.",
            "code": "annual_term_protected",
        }
    return None


def _upgrade_checkout_context(user_id, new_plan, billing):
    """Return the server-issued upgrade discount and signed correlation.

    An upgrade intentionally starts a second checkout. The existing contract
    is left alone until Paddle confirms payment; the signed token then lets the
    webhook retire that old contract without trusting browser custom data.
    """
    try:
        snapshot = _subscription_snapshot(user_id)
    except Exception as error:
        print(f"⚠️ Subscription checkout lookup failed: {error}", flush=True)
        return None, ({
            "error": "We couldn't verify your current subscription. Please "
                     "try again.", "retryable": True,
        }, 503)

    subscription_id = snapshot.get("subscription_id")
    if not subscription_id:
        if new_plan not in available_plans(snapshot):
            return None, ({"error": "This offer is no longer available. See current plans.", "code": "plan_not_available"}, 409)
        readiness = _new_plan_readiness(new_plan)
        if readiness:
            return None, (readiness[0].get_json(), readiness[1])
        return None, None
    if not snapshot.get("is_subscribed"):
        return None, ({
            "error": "Your existing subscription needs attention before "
                     "starting another checkout.",
            "code": "existing_subscription",
        }, 409)

    if new_plan not in available_plans(snapshot):
        return None, ({"error": "This offer is not available for your subscription. Your existing plan remains unchanged.", "code": "plan_not_available"}, 409)
    readiness = _new_plan_readiness(new_plan)
    if readiness:
        return None, (readiness[0].get_json(), readiness[1])
    try:
        response = requests.get(
            f"{get_paddle_base()}/subscriptions/{subscription_id}",
            headers=paddle_headers(),
            timeout=PADDLE_API_TIMEOUT)
    except requests.RequestException as error:
        print(f"⚠️ Paddle upgrade lookup unavailable: {error}", flush=True)
        return None, ({
            "error": "The payment service is temporarily unavailable. Please "
                     "try again.", "retryable": True,
        }, 503)
    if response.status_code != 200:
        return None, ({"error": "Could not verify the existing subscription."},
                      502)
    subscription = response.json().get("data") or {}
    if subscription.get("status") not in ("active", "trialing"):
        return None, ({
            "error": "Your existing subscription needs attention before "
                     "starting another checkout.",
            "code": "existing_subscription",
        }, 409)

    annual_error = _annual_contract_change_error(snapshot, subscription)
    if annual_error:
        return None, (annual_error, 409)
    quote = _upgrade_checkout_quote(
        snapshot, subscription, new_plan, billing)
    if not quote:
        return None, ({
            "error": "Use Change plan for this switch; checkout is only for "
                     "upgrades.",
            "code": "plan_change_required",
        }, 409)
    discount_id = None
    try:
        discount_id = _create_upgrade_discount(
            user_id, quote, _price_id(new_plan, billing))
    except (requests.RequestException, RuntimeError, KeyError, ValueError) as error:
        print(f"⚠️ Could not create unused-credit discount: {error}",
              flush=True)
        return None, ({
            "error": "Could not apply your unused-credit value. Nothing was "
                     "charged.", "retryable": True,
        }, 502)
    return {
        **quote,
        "discount_id": discount_id,
        "upgrade_token": _upgrade_token(user_id, quote, discount_id),
    }, None


@paddle_bp.route('/paddle/change-plan', methods=['POST'])
def change_plan():
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401

    closed = new_subscriptions.closed_response(
        new_subscriptions.RENEWAL_MESSAGE)
    if closed:
        return closed

    data = request.json or {}
    new_plan = data.get('plan')
    billing = 'yearly' if data.get('billing') == 'yearly' else 'monthly'

    if new_plan not in PLANS:
        return jsonify({"error": "Invalid plan"}), 400
    if new_plan not in PURCHASABLE_PLANS:
        return jsonify({"error": "That plan is no longer available."}), 400

    try:
        snapshot = _subscription_snapshot(user_id)
    except Exception as error:
        print(f"⚠️ Plan-change account lookup failed: {error}", flush=True)
        return jsonify({"error": "Could not verify your subscription."}), 503
    if new_plan not in available_plans(snapshot):
        return jsonify({"error": "Your existing subscription keeps its current offers until it ends.", "code": "plan_not_available"}), 409
    subscription_id = snapshot.get("subscription_id")
    if not subscription_id:
        return jsonify({"error": "No active subscription"}), 400

    try:
        sub_res = requests.get(
            f"{get_paddle_base()}/subscriptions/{subscription_id}",
            headers=paddle_headers(), timeout=PADDLE_API_TIMEOUT)
    except requests.RequestException as error:
        return _paddle_unavailable("subscription lookup", error)
    if sub_res.status_code != 200:
        return jsonify({"error": "Could not fetch subscription"}), 502
    subscription = sub_res.json().get("data") or {}
    if subscription.get("status") != "active":
        return jsonify({"error": "Only active subscriptions can change plan."}), 409

    current_price_id = ((_subscription_item(subscription).get("price") or {})
                        .get("id"))
    current_plan = _plan_from_price(current_price_id) or snapshot.get("plan")
    current_billing = _subscription_period(subscription)
    if current_plan == new_plan and current_billing == billing:
        return jsonify({"error": "That is already your current plan."}), 409

    annual_error = _annual_contract_change_error(snapshot, subscription)
    if annual_error:
        return jsonify(annual_error), 409

    # Upgrades deliberately use a second checkout. That is where the customer
    # sees and pays the new charge, with unused old-plan credits applied as a
    # one-time discount. This endpoint remains the no-checkout path for tier
    # reductions and billing-period changes.
    if _upgrade_checkout_quote(snapshot, subscription, new_plan, billing):
        return jsonify({
            "error": "Upgrades continue through checkout so your unused "
                     "plan credits can reduce the charge.",
            "code": "upgrade_requires_checkout",
        }), 409

    new_price_id = _price_id(new_plan, billing)
    body = {
        "items": [{"price_id": new_price_id, "quantity": 1}],
        "custom_data": {"user_id": user_id, "plan": new_plan,
                        "billing": billing},
        "proration_billing_mode": "do_not_bill",
    }
    try:
        res = requests.patch(
            f"{get_paddle_base()}/subscriptions/{subscription_id}",
            headers=paddle_headers(), json=body,
            timeout=PADDLE_API_TIMEOUT)
    except requests.RequestException as error:
        return _paddle_unavailable("plan change", error)
    if res.status_code not in (200, 202):
        return jsonify({"error": "Failed to change plan",
                        "details": res.text[:300]}), 502

    return jsonify({"message": f"Plan will change to {new_plan} at next "
                               "billing cycle."})


# ── Cancel subscription ───────────────────────────────────────────────────────

def _plan_from_price(price_id):
    for name, cfg in PLANS.items():
        if price_id in (cfg.get('price_id'), cfg.get('yearly_price_id')):
            return name
        if price_id in (cfg.get('legacy_prices') or {}):
            return name
    return None


@paddle_bp.route('/paddle/update-payment-method', methods=['GET'])
def update_payment_method():
    """What the browser needs to let a customer fix a refused card.

    Paddle Billing has NO endpoint that forces a retry — its dunning engine
    owns the attempts (7 over 30 days) and there is no "charge now" for a
    past_due subscription. What it does have is
    `GET /subscriptions/{id}/update-payment-method-transaction`, which returns
    a transaction created for exactly this purpose. Hand the id to Paddle.js
    and the customer gets an inline checkout that captures a new card; Paddle
    collects the outstanding amount against it.

    So this is the honest shape of "try to charge him again": we cannot, and
    saying we did would be a lie. We can put the one button in front of him
    that does, in the app and in the daily email, and let Paddle's retries run
    underneath.

    Returns 404 when there is nothing to fix, so the studio can call it
    unconditionally and show the banner only on a 200.
    """
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401
    if not user_id:
        return jsonify({"error": "Missing token"}), 401

    import psycopg2
    from psycopg2.extras import RealDictCursor
    conn = psycopg2.connect(os.environ['DATABASE_URL'],
                            cursor_factory=RealDictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT subscription_id FROM users WHERE id = %s",
                        (user_id,))
            row = cur.fetchone()
        sub_id = (row or {}).get('subscription_id')
        if not sub_id:
            return jsonify({"error": "no subscription"}), 404
        import billing_sync
        url, txn_id = billing_sync.update_payment_method_link(sub_id)
        if not txn_id and not url:
            # Honest-off: no invented link. The account page still lets them
            # manage the subscription, and a dead button is worse than none.
            return jsonify({"error": "unavailable"}), 503
        return jsonify({"transaction_id": txn_id, "checkout_url": url,
                        "subscription_id": sub_id}), 200
    finally:
        conn.close()


@paddle_bp.route('/paddle/subscription-state', methods=['GET'])
def subscription_state():
    """The REAL state of the subscription, read from Paddle.

    The users table cannot answer this. Cancelling uses
    effective_from=next_billing_period, so Paddle records a SCHEDULED change
    and the subscription stays active until the period ends — nothing in our
    database moves, and a UI driven off `plan`/`is_subscribed` alone shows the
    identical screen after you cancel. That is exactly the bug this endpoint
    exists to fix.

    Degrades to the DB view when Paddle is unreachable, so the page still
    renders something truthful rather than erroring.
    """
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401
    if not user_id:
        return jsonify({"error": "Missing token"}), 401

    import psycopg2
    from psycopg2.extras import RealDictCursor
    conn = psycopg2.connect(os.environ['DATABASE_URL'], cursor_factory=RealDictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT plan, is_subscribed, subscription_id, "
                        "credits_monthly_limit, billing_period "
                        "FROM users WHERE id = %s", (int(user_id),))
            row = cur.fetchone() or {}
    finally:
        conn.close()

    out = {
        "plan": row.get("plan") or "free",
        "is_subscribed": bool(row.get("is_subscribed")),
        "billing_period": row.get("billing_period"),
        "status": None, "scheduled_cancel_at": None,
        "ends_at": None, "trialing": False, "source": "db",
        **new_subscriptions.closed_flag(),
        "monthly_credit_limit": float(
            row.get("credits_monthly_limit") or 0),
    }
    if out["is_subscribed"] and out["plan"] == "plus_2026":
        # D1 for NEW subscribers (claude_plans; key present only when true):
        # purchase-success sends this buyer back to the Studio project.
        try:
            import claude_plans
            c2 = psycopg2.connect(os.environ['DATABASE_URL'],
                                  cursor_factory=RealDictCursor)
            try:
                if claude_plans.safe(c2, claude_plans.studio_included,
                                     int(user_id), "plus_2026", True,
                                     default=False):
                    out["studio_ai_included"] = True
            finally:
                c2.close()
        except Exception as e:
            print(f"⚠️ studio_ai_included lookup failed: {e}")
    sub_id = row.get("subscription_id")
    if not sub_id:
        return jsonify(out)

    try:
        r = requests.get(f"{get_paddle_base()}/subscriptions/{sub_id}",
                         headers=paddle_headers(),
                         timeout=PADDLE_API_TIMEOUT)
        if r.status_code != 200:
            return jsonify(out)
        d = r.json().get("data") or {}
    except Exception as e:
        print(f"⚠️ subscription-state lookup failed: {e}")
        return jsonify(out)

    sched = d.get("scheduled_change") or {}
    items = d.get("items") or [{}]
    price_id = ((items[0].get("price") or {}).get("id"))
    out.update({
        "billing_period": _subscription_period(d),
        "status": d.get("status"),
        "trialing": d.get("status") == "trialing",
        "scheduled_cancel_at": (sched.get("effective_at")
                                if sched.get("action") == "cancel" else None),
        "ends_at": (d.get("current_billing_period") or {}).get("ends_at"),
        "plan": _plan_from_price(price_id) or out["plan"],
        # Paddle is authoritative: `canceled` there means gone, whatever the
        # users row still says (the row only moves when the webhook lands).
        "is_subscribed": d.get("status") in ("active", "trialing", "past_due"),
        "source": "paddle",
    })
    return jsonify(out)


@paddle_bp.route('/paddle/resume-subscription', methods=['POST'])
def resume_subscription():
    """Undo a scheduled cancellation — the counterpart to cancel.

    Without this, "cancel" was a one-way door inside the billing period: the
    plan was still live and still being paid for, but the only way back was to
    let it lapse and buy again.
    """
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401

    closed = new_subscriptions.closed_response(
        new_subscriptions.RENEWAL_MESSAGE)
    if closed:
        return closed

    from models import get_user_subscription_id
    subscription_id = get_user_subscription_id(user_id)
    if not subscription_id:
        return jsonify({"error": "No subscription found"}), 400

    try:
        res = requests.patch(
            f"{get_paddle_base()}/subscriptions/{subscription_id}",
            headers=paddle_headers(), json={"scheduled_change": None},
            timeout=PADDLE_API_TIMEOUT)
    except requests.RequestException as error:
        return _paddle_unavailable("subscription resume", error)
    if res.status_code not in (200, 204):
        return jsonify({"error": "Could not resume the subscription",
                        "details": res.text[:300]}), 502
    return jsonify({"message": "Your subscription will continue as normal."})


@paddle_bp.route('/paddle/cancel-offer', methods=['GET'])
def cancel_offer():
    """What the "are you sure?" screen should say before it cancels anything.

    Two different screens, and which one a user gets is a fact about their
    account, not a guess:

      * they have never redeemed a discount -> offer 50% off their first
        charge to stay.
      * they already have one (they started this very trial on the welcome
        offer) -> NO second discount. Stacking two 50%s on one subscription is
        the double-discount this whole feature has to avoid, so they get the
        honest screen instead: what they keep, and until when.

    Returns 200 with a body in both cases. The frontend renders the confirm
    screen either way; the offer is the only part that varies.
    """
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401
    if not user_id:
        return jsonify({"error": "Missing token"}), 401

    # subscription_state is a view; on its error paths it returns (body, code).
    try:
        raw = subscription_state()
        state = (raw[0] if isinstance(raw, tuple) else raw).get_json() or {}
    except Exception as e:
        print(f"⚠️ cancel-offer state lookup failed: {e}")
        state = {}
    out = {"offer": {"active": False},
           "trialing": bool(state.get("trialing")),
           "plan": state.get("plan"),
           "ends_at": state.get("scheduled_cancel_at") or state.get("ends_at"),
           "already_discounted": False}
    if not new_subscriptions.accepting():
        # No discount to stay while subscriptions do not renew.
        return jsonify(out), 200

    conn = None
    try:
        conn = get_offers_db()
        if offers.has_ever_used(conn, user_id):
            out["already_discounted"] = True
            return jsonify(out), 200
        # Only mint the save offer for someone who actually still has a
        # subscription to save.
        if state.get("is_subscribed"):
            offers.mint(conn, user_id, offers.SAVE)
            out["offer"] = offers.public(conn, user_id)
    except Exception as e:
        print(f"⚠️ cancel-offer lookup failed: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return jsonify(out), 200


@paddle_bp.route('/paddle/accept-offer', methods=['POST'])
def accept_offer():
    """Take the stay-offer instead of cancelling.

    The user is mid-subscription, so there is no checkout to attach a discount
    to — it goes onto the SUBSCRIPTION, effective immediately, which makes the
    charge at the end of their trial the discounted one. Also clears any
    scheduled cancellation, because someone who accepts an offer to stay
    plainly means to stay.
    """
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401

    closed = new_subscriptions.closed_response(
        new_subscriptions.RENEWAL_MESSAGE)
    if closed:
        return closed

    from models import get_user_subscription_id
    subscription_id = get_user_subscription_id(user_id)
    if not subscription_id:
        return jsonify({"error": "No active subscription"}), 400

    conn = None
    try:
        conn = get_offers_db()
        # Re-check server-side. The button is only rendered for eligible users,
        # but eligibility is not the button's to decide.
        if offers.has_ever_used(conn, user_id):
            return jsonify({"error": "You've already used a discount on this "
                                     "account."}), 400
        offer = offers.mint(conn, user_id, offers.SAVE) or \
            offers.live_offer(conn, user_id)
        if not offer:
            return jsonify({"error": "That offer isn't available right "
                                     "now."}), 400
        ok, err = offers.apply_to_subscription(subscription_id)
        if not ok:
            return jsonify({"error": err}), 502
        offers.mark_used(conn, user_id)
    except Exception as e:
        print(f"⚠️ accept-offer failed: {e}")
        return jsonify({"error": "We couldn't apply that just now — please "
                                 "try again."}), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # Undo a scheduled cancel if one is already pending. Best-effort: the
    # discount is applied either way, and reporting failure here would tell the
    # user nothing happened when in fact it did.
    try:
        requests.patch(f"{get_paddle_base()}/subscriptions/{subscription_id}",
                       headers=paddle_headers(),
                       json={"scheduled_change": None},
                       timeout=PADDLE_API_TIMEOUT)
    except Exception as e:
        print(f"⚠️ accept-offer resume failed: {e}")

    return jsonify({"message": f"Done — {offers.PERCENT_OFF}% off your next "
                               "payment, and your plan continues as normal."})


@paddle_bp.route('/paddle/cancel-subscription', methods=['POST'])
def cancel_subscription():
    try:
        user_id, _ = decode_token(request.headers.get('Authorization'))
    except Exception:
        return jsonify({"error": "Invalid token"}), 401

    from models import get_user_subscription_id
    subscription_id = get_user_subscription_id(user_id)
    if not subscription_id:
        return jsonify({"error": "No active subscription found"}), 400

    try:
        res = requests.post(
            f"{get_paddle_base()}/subscriptions/{subscription_id}/cancel",
            headers=paddle_headers(),
            json={"effective_from": "next_billing_period"},
            timeout=PADDLE_API_TIMEOUT)
    except requests.RequestException as error:
        return _paddle_unavailable("subscription cancellation", error)
    if res.status_code not in (200, 204):
        return jsonify({"error": "Failed to cancel",
                        "details": res.text[:300]}), 502

    return jsonify({"message": "Subscription will cancel at end of billing period."})

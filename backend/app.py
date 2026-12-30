# boto3's lazy imports run here, on the main thread, before any module
# below starts a thread (P0 23 Nov 2026: two threads importing them at once
# deadlocked storage for a whole worker). storage_routing imports no boto3.
import storage_routing as _storage_routing
_storage_routing.warm_boto3()
# The same for OpenSSL, and no worker is forked in the middle of a handshake
# (30 Dec 2026: one worker in three could not open an HTTPS connection).
import tls_fork as _tls_fork
_tls_fork.warm()
_tls_fork.install()

import hashlib
import os
import secrets
import threading
import time
from urllib.parse import urlsplit

import psycopg2
from dotenv import load_dotenv

# Load local development configuration before importing route modules that
# intentionally snapshot deployment settings at import time. Render injects
# environment variables directly, but the previous order made the same valid
# settings in backend/.env look absent to Paddle and other integrations.
load_dotenv()

from flask import Flask
from flask_cors import CORS
from routes.auth import auth_bp
from routes.verify_email import verify_bp
from routes.paddle import paddle_bp as paddle_checkout_bp
from routes.paddle_webhook import paddle_webhook
from routes.admin import admin_bp
from routes.google_auth import google_auth_bp
from routes.email_signin import email_signin_bp
from models import close_db
from routes.github import github_bp
from routes.deploy import deploy_bp
from routes.supabase_mgmt import supabase_bp
from routes.stripe_mgmt import stripe_bp
from routes.ai_proxy import ai_proxy_bp
from routes.planner import planner_bp
from routes.newsletter import newsletter_bp, start_newsletter_scheduler
from routes.marketing_preferences import marketing_bp
from routes.video import video_bp
from routes.admin_video import admin_video_bp
from routes.admin_v2 import admin_v2_bp
from routes.admin_ops import admin_ops_bp, start_journey_warmer
from routes.onboarding import onboarding_bp
from routes.enterprise import enterprise_bp
from routes.mcp import mcp_bp
from routes.mcp_oauth import mcp_oauth_bp
from routes.phone_status import phone_status_bp
from database_config import preferred_database_route, preferred_database_url
from schema_contract import DATABASE_REQUIRED_RELATIONS
from security_config import database_credential_status, secret_ok


_DATABASE_HEALTH_TTL_S = 30
_database_health_cache = {}
_database_health_lock = threading.Lock()
_database_health_refreshing = set()

_DEFAULT_CORS_ORIGINS = (
    "https://valmera.io",
    "https://www.valmera.io",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)


def cors_allowed_origins():
    """Return explicit browser origins; never turn a typo into a wildcard."""
    configured = (os.environ.get("CORS_ALLOWED_ORIGINS") or "").split(",")
    candidates = [*_DEFAULT_CORS_ORIGINS, os.environ.get("FRONTEND_URL"),
                  *configured]
    origins = []
    for candidate in candidates:
        value = str(candidate or "").strip().rstrip("/")
        if not value or value == "*":
            continue
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or \
                parsed.username or parsed.password or parsed.query or \
                parsed.fragment or parsed.path:
            continue
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in origins:
            origins.append(origin)
    return origins


def _probe_database_runtime(dsn):
    conn = None
    try:
        conn = psycopg2.connect(
            dsn,
            connect_timeout=3,
            options=("-c default_transaction_read_only=on "
                     "-c statement_timeout=3000"),
        )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + ", ".join(
                    "to_regclass(%s)" for _ in DATABASE_REQUIRED_RELATIONS),
                tuple("public." + name
                      for name in DATABASE_REQUIRED_RELATIONS),
            )
            relations = cur.fetchone()
        return ("ready" if relations
                and all(relation is not None for relation in relations)
                else "schema_incomplete")
    except Exception:
        return "unreachable"
    finally:
        if conn is not None:
            conn.close()


def _store_database_runtime(fingerprint, status):
    with _database_health_lock:
        if (fingerprint not in _database_health_cache
                and len(_database_health_cache) >= 4):
            oldest = min(_database_health_cache,
                         key=lambda key: _database_health_cache[key][0])
            _database_health_cache.pop(oldest, None)
        _database_health_cache[fingerprint] = (time.monotonic(), status)
        _database_health_refreshing.discard(fingerprint)


def _refresh_database_runtime(fingerprint, dsn):
    try:
        status = _probe_database_runtime(dsn)
    except Exception:
        status = "unreachable"
    _store_database_runtime(fingerprint, status)


def database_runtime_status(dsn):
    """Bounded, cached reachability/schema status with no error disclosure.

    29 Nov 2026 outage: /healthz re-probed every route inline once its 30 s
    cache expired, under one global lock. A slow route (the unused pool, 3 s
    connect timeout) held every health request behind it, Render's 5 s
    health check timed out, the instance was marked failed and customers got
    Render 502s for about four minutes. Now only the very first probe of a
    route runs inline; an expired status is answered at once from the last
    known value while one background thread per route refreshes it.
    """
    fingerprint = hashlib.sha256(str(dsn or "").encode()).hexdigest()
    cached = _database_health_cache.get(fingerprint)
    if cached and time.monotonic() - cached[0] < _DATABASE_HEALTH_TTL_S:
        return cached[1]
    if cached:
        with _database_health_lock:
            start = fingerprint not in _database_health_refreshing
            if start:
                _database_health_refreshing.add(fingerprint)
        if start:
            try:
                threading.Thread(
                    target=_refresh_database_runtime,
                    args=(fingerprint, dsn),
                    name="healthz-db-probe", daemon=True).start()
            except Exception:
                with _database_health_lock:
                    _database_health_refreshing.discard(fingerprint)
        return cached[1]
    status = _probe_database_runtime(dsn)
    _store_database_runtime(fingerprint, status)
    return status


def _configured_app_secret():
    value = (os.environ.get("SECRET_KEY") or "").strip()
    return value if secret_ok(value, 32) else None


def create_app():
    app = Flask(__name__)

    CORS(app,
         origins=cors_allowed_origins(),
         allow_headers=["Content-Type", "Authorization"],
         methods=["GET", "POST", "OPTIONS", "PUT", "DELETE", "PATCH"],
         send_wildcard=False,
         always_send=False,
         vary_header=True)

    # Round 79 — which code is this service actually running? The worker and
    # executor answer that (/health carries code_version); this service could
    # not, and a stale deploy was only discoverable by a user-facing
    # validation error quoting last week's schema. Render injects the commit.
    @app.route("/healthz")
    def healthz():
        import os as _os
        database_url = _os.environ.get("DATABASE_URL")
        direct_database_url = (_os.environ.get("DIRECT_DATABASE_URL") or "")
        active_database_route = preferred_database_route(_os.environ)
        paddle_mode = (_os.environ.get("PADDLE_MODE") or "").strip().lower()
        database_credential = database_credential_status(database_url)
        direct_database_credential = (
            database_credential_status(direct_database_url)
            if direct_database_url.strip() else "not_configured")
        checks = {
            "secret_key": "configured" if _configured_app_secret()
                          else "missing",
            "paddle_webhook_signing": (
                "configured" if secret_ok(
                    _os.environ.get("PADDLE_WEBHOOK_SECRET"), 16)
                else "missing"),
            "paddle_api": (
                "configured" if secret_ok(
                    _os.environ.get("PADDLE_API_KEY"), 16)
                else "missing"),
            "database_credential": database_credential,
            "database_runtime": (
                database_runtime_status(database_url)
                if database_credential == "rotated" else "not_checked"),
            "direct_database_credential": direct_database_credential,
            "direct_database_runtime": (
                database_runtime_status(direct_database_url)
                if direct_database_credential == "rotated"
                else ("not_configured"
                      if direct_database_credential == "not_configured"
                      else "not_checked")),
            "active_database_route": active_database_route,
            "paddle_environment": (
                "sandbox" if paddle_mode == "sandbox" else "production"),
        }
        payload = {
            "status": ("ok" if (
                           checks["secret_key"] == "configured"
                           and checks["paddle_webhook_signing"] == "configured"
                           and checks["paddle_api"] == "configured"
                           and checks["database_credential"] == "rotated"
                           and ((active_database_route == "direct"
                                 and checks["direct_database_runtime"]
                                     == "ready")
                                or (active_database_route == "primary"
                                    and checks["database_runtime"] == "ready"))
                           and checks["direct_database_credential"]
                               in ("rotated", "not_configured")
                           and checks["direct_database_runtime"]
                               in ("ready", "not_configured")
                           and checks["paddle_environment"] == "production")
                       else "degraded"),
            "role": "backend",
            "commit": (_os.environ.get("RENDER_GIT_COMMIT")
                       or "unknown")[:12],
            "checks": checks,
        }
        # This worker process's MCP request load (Oct 2026): a stall is
        # visible from outside as a growing oldest_s with slots exhausted.
        try:
            from routes.mcp import inflight_report
            payload["mcp"] = inflight_report()
        except Exception:
            pass
        # Which object store(s) this process reads and writes (the move off
        # R2, storage_routing.py): hosts and the mode, never a key.
        # Each store is probed in the background (storage_health.py): the
        # first health call in a process starts it, and stores.<name>.ok and
        # write_ok are measured answers, never configuration.
        try:
            import storage as _storage
            _storage.start_store_probe()
            payload["storage"] = _storage.routing_status()
            _tls_fork.heal(payload["storage"])
        except Exception:
            pass
        # Where this process's model keys come from: names only, never a key.
        try:
            import provider_creds
            payload["providers"] = provider_creds.status()
        except Exception:
            pass
        # Release certification must observe this process and this database,
        # not a stale edge/proxy response from before a deploy or outage.
        return (
            payload,
            200 if payload["status"] == "ok" else 503,
            {
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    configured_secret = _configured_app_secret()
    # A fixed fallback made every JWT/session forgeable on a misconfigured
    # deployment. A random process-local key makes the mistake noisy (healthz
    # is degraded and sessions do not survive workers/restarts) but never
    # silently grants an attacker a known signing key.
    app.config['SECRET_KEY'] = configured_secret or secrets.token_urlsafe(48)
    app.config['DATABASE_URL'] = preferred_database_url()
    app.teardown_appcontext(close_db)

    # ── Blueprints ────────────────────────────────────────────────────
    app.register_blueprint(auth_bp,             url_prefix='/auth')
    app.register_blueprint(verify_bp,           url_prefix='/verify')
    app.register_blueprint(paddle_checkout_bp)
    app.register_blueprint(paddle_webhook)
    app.register_blueprint(admin_bp,            url_prefix='/admin')
    app.register_blueprint(google_auth_bp,       url_prefix='/auth')
    app.register_blueprint(email_signin_bp,      url_prefix='/auth')
    app.register_blueprint(github_bp, url_prefix='/auth')
    app.register_blueprint(deploy_bp)
    app.register_blueprint(supabase_bp,  url_prefix='/supabase')
    app.register_blueprint(stripe_bp,    url_prefix='/stripe')
    app.register_blueprint(ai_proxy_bp)
    app.register_blueprint(planner_bp)
    app.register_blueprint(newsletter_bp, url_prefix='/newsletter')
    app.register_blueprint(marketing_bp, url_prefix='/newsletter')
    app.register_blueprint(video_bp)
    app.register_blueprint(admin_video_bp)
    # The rebuilt admin API (/admin/v2/*): read-only, time-limited, JSON errors.
    app.register_blueprint(admin_v2_bp)
    # The outcome loop: Sessions/Tickets views and the ops CLI's storage
    # helpers (ops_loop/, scripts/ops_review.py).
    app.register_blueprint(admin_ops_bp)
    if os.getenv("RENDER") == "true" and os.getenv("SKIP_DB_INIT") != "1":
        start_journey_warmer(app)
    # No url_prefix: this blueprint owns routes under BOTH /onboarding and
    # /admin, so the prefixes live on the routes themselves.
    app.register_blueprint(onboarding_bp)
    app.register_blueprint(enterprise_bp)
    # MCP: the editor as tools for an outside model. No UI anywhere; reachable
    # only with a token the admin account minted (see routes/mcp.py).
    app.register_blueprint(mcp_bp)
    # ...and the OAuth server that lets claude.ai add it as a connector at all.
    # No url_prefix: RFC 9728/8414 discovery documents MUST sit at the domain
    # root, or the client never finds them.
    app.register_blueprint(mcp_oauth_bp)
    # The Valmera-domain proxy uses a separate mount so discovery has a
    # deterministic issuer without trusting Host/X-Forwarded-Host headers.
    # Existing connections on the Render origin retain their original issuer.
    app.register_blueprint(mcp_bp, url_prefix='/public-mcp', name='mcp_public')
    app.register_blueprint(mcp_oauth_bp, url_prefix='/public-mcp', name='mcp_oauth_public')
    # End in-flight MCP waits as soon as this worker is told to stop, so a
    # deploy delivers their replies instead of cutting the connections.
    try:
        from routes.mcp import install_shutdown_hook
        install_shutdown_hook()
    except Exception as e:
        app.logger.error("could not install MCP shutdown hook: %s", e)
    # Founder-only read-only metrics for the signed Valmera iPhone widgets.
    app.register_blueprint(phone_status_bp)

    # ── Automated newsletter / lifecycle emails ───────────────────────
    # Started once per gunicorn worker; the advisory lock inside the tick
    # guarantees only one worker actually sends on any fire.
    try:
        start_newsletter_scheduler(app)
    except Exception as e:
        app.logger.error("could not start newsletter scheduler: %s", e)

    # ── Billing reconciliation (round 59) ─────────────────────────────
    # Hourly: make every subscription's DB state match Paddle's, and nudge
    # anyone whose card was refused. Webhooks are the fast path and not a
    # record — when one is dropped nothing else was ever going to notice, which
    # is how the admin came to show a "converted" customer whose payment Paddle
    # had refused. Same advisory-lock pattern as the newsletter tick.
    try:
        from billing_sync import start_billing_scheduler
        start_billing_scheduler(app)
    except Exception as e:
        app.logger.error("could not start billing sync scheduler: %s", e)

    # R2 retention (owner decision D4, 25 Oct 2026): a daily DB-driven sweep
    # of never-paid accounts' inactive media and the owner's old approval
    # previews (r2_retention.py). Advisory-locked across workers; never in
    # tests (SKIP_DB_INIT).
    if os.getenv("SKIP_DB_INIT") != "1":
        try:
            from r2_retention import start_scheduler as start_r2_retention
            start_r2_retention(app)
        except Exception as e:
            app.logger.error("could not start r2 retention scheduler: %s", e)

    # New paid-subscriber alerts are persisted before Brevo is called. The
    # fast path sends immediately; this small scheduler recovers a Render
    # recycle or temporary email outage without touching billing state.
    try:
        from paid_subscription_alert import start_scheduler
        start_scheduler(app)
    except Exception as e:
        app.logger.error("could not start paid alert scheduler: %s", e)

    # Health cockpit: owner alerts and the 08:00 (+04:00) digest, to the
    # admin inbox only (strategy 1025 §4.4-4.5). One worker scans per tick.
    try:
        from cockpit_alerts import start_scheduler as start_cockpit_alerts
        start_cockpit_alerts(app)
    except Exception as e:
        app.logger.error("could not start cockpit alert scheduler: %s", e)

    # Each object store's measured health (storage_health.py, 12 Nov 2026):
    # a background probe per process, which /healthz and the intake's
    # storage check read. Never on a request path.
    try:
        import storage as _storage_probe
        _storage_probe.start_store_probe()
    except Exception as e:
        app.logger.error("could not start the store probe: %s", e)

    # Claude-funded trial (D2): pool 50/80/95 % and Anthropic billing/auth
    # refusals reach the admin address only. A no-op until migration 040.
    try:
        from claude_trial import start_scheduler as start_trial_alerts
        start_trial_alerts(app)
    except Exception as e:
        app.logger.error("could not start claude trial alerts: %s", e)
    # Adaptive pacing of the trial's Claude credit (31 Oct 2026): the daily
    # and per-account caps in app_kv.free_result follow the credit left and
    # the signup rate (trial_pacing.py). Advisory-locked, change-only write.
    try:
        from trial_pacing import start_scheduler as start_trial_pacing
        start_trial_pacing(app)
    except Exception as e:
        app.logger.error("could not start trial pacing: %s", e)
    # The outcome loop's automatic intake (29 Oct 2026): every new customer
    # failure (failed job, error reply, unfulfilled request, upload or
    # player failure, our own MCP error) is filed as a ticket within a
    # minute; the Mac's P0 watch starts the Fixer on it.
    try:
        from ops_loop.intake import start_scheduler as start_ops_intake
        start_ops_intake(app)
    except Exception as e:
        app.logger.error("could not start ops intake scheduler: %s", e)

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(debug=True, port=5000)

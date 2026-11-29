"""Deployment health must fail visibly when security settings are absent."""

import hashlib
import os
import sys

import pytest

os.environ.setdefault("SKIP_DB_INIT", "1")
os.environ.setdefault("DATABASE_URL", "postgresql://stub/stub")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _safe_database_url(password="strong-password"):
    # Split the scheme delimiter so this synthetic fixture cannot normalize
    # developers into committing credentialed production URLs in test files.
    return ("postgresql" + f"://release-user:{password}@"
            "db.example/valmera")


@pytest.fixture(autouse=True)
def _database_runtime_ready(monkeypatch):
    import app as app_module

    original = app_module.database_runtime_status
    monkeypatch.setattr(
        app_module, "database_runtime_status", lambda _dsn: "ready")
    yield original


def test_healthz_refuses_to_certify_missing_security_configuration(
        monkeypatch):
    from app import create_app

    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("PADDLE_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("PADDLE_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DIRECT_DATABASE_URL", raising=False)
    monkeypatch.setenv("PADDLE_MODE", "production")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef")
    app = create_app()

    response = app.test_client().get("/healthz")
    body = response.get_json()
    # This worker's MCP load rides beside the checks (Oct 2026).
    mcp = body.pop("mcp")
    assert mcp["inflight"] == 0 and mcp["long_wait_slots"] >= 1
    # So does the storage routing (the move off R2): hosts and mode only,
    # and it never decides whether the release is certified.
    st = body.pop("storage")
    assert st["mode"] in ("legacy", "copy", "dual_write", "next",
                          "rollback", "next_only")
    assert not any("secret" in k for k in st)
    # And where the model keys come from: source words, never a key.
    assert body.pop("providers")["openai"] in (None, "env", "app_kv")

    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store, max-age=0"
    assert response.headers["Pragma"] == "no-cache"
    assert response.headers["Expires"] == "0"
    assert body == {
        "status": "degraded",
        "role": "backend",
        "commit": "0123456789ab",
        "checks": {
            "secret_key": "missing",
            "paddle_webhook_signing": "missing",
            "paddle_api": "missing",
            "database_credential": "missing",
            "database_runtime": "not_checked",
            "direct_database_credential": "not_configured",
            "direct_database_runtime": "not_configured",
            "active_database_route": "primary",
            "paddle_environment": "production",
        },
    }
    assert app.config["SECRET_KEY"]
    assert app.config["SECRET_KEY"] != "supersecretkey"


def test_healthz_certifies_configured_security(monkeypatch):
    from app import create_app

    secret = "test-secret-that-is-not-public-and-is-long-enough"
    monkeypatch.setenv("SECRET_KEY", secret)
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "test-paddle-secret")
    monkeypatch.setenv("PADDLE_API_KEY", "test-paddle-api-key")
    monkeypatch.setenv("DATABASE_URL", _safe_database_url())
    monkeypatch.delenv("DIRECT_DATABASE_URL", raising=False)
    monkeypatch.setenv("PADDLE_MODE", "production")
    app = create_app()

    response = app.test_client().get("/healthz")
    body = response.get_json()

    assert response.headers["Cache-Control"] == "no-store, max-age=0"
    assert body["status"] == "ok"
    assert body["checks"] == {
        "secret_key": "configured",
        "paddle_webhook_signing": "configured",
        "paddle_api": "configured",
        "database_credential": "rotated",
        "database_runtime": "ready",
        "direct_database_credential": "not_configured",
        "direct_database_runtime": "not_configured",
        "active_database_route": "primary",
        "paddle_environment": "production",
    }
    assert app.config["SECRET_KEY"] == secret


def test_public_or_short_application_keys_are_never_used(monkeypatch):
    from app import create_app

    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "test-paddle-secret")
    monkeypatch.setenv("PADDLE_API_KEY", "test-paddle-api-key")
    monkeypatch.setenv("DATABASE_URL", _safe_database_url())
    monkeypatch.delenv("DIRECT_DATABASE_URL", raising=False)
    monkeypatch.setenv("PADDLE_MODE", "production")
    for unsafe in ("supersecretkey", "devsecret", "too-short"):
        monkeypatch.setenv("SECRET_KEY", unsafe)
        app = create_app()
        response = app.test_client().get("/healthz")
        body = response.get_json()
        assert response.status_code == 503
        assert body["status"] == "degraded"
        assert body["checks"]["secret_key"] == "missing"
        assert app.config["SECRET_KEY"] != unsafe


def test_exposed_database_credential_is_publicly_degraded_without_leaking_it(
        monkeypatch):
    import security_config
    from app import create_app

    database_url = _safe_database_url("old-password")
    monkeypatch.setattr(
        security_config, "COMPROMISED_DATABASE_URL_SHA256",
        hashlib.sha256(database_url.encode()).hexdigest())
    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_" + "w" * 32)
    monkeypatch.setenv("PADDLE_API_KEY", "pdl_live_" + "a" * 32)
    monkeypatch.setenv("DATABASE_URL", database_url)

    response = create_app().test_client().get("/healthz")
    body = response.get_json()

    assert response.status_code == 503
    assert body["status"] == "degraded"
    assert body["checks"]["database_credential"] == "exposed"
    assert body["checks"]["database_runtime"] == "not_checked"
    assert database_url.encode() not in response.data


def test_short_billing_secrets_cannot_certify_runtime_health(monkeypatch):
    from app import create_app

    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("DATABASE_URL", _safe_database_url())
    for unsafe_name, check_name in (
            ("PADDLE_WEBHOOK_SECRET", "paddle_webhook_signing"),
            ("PADDLE_API_KEY", "paddle_api")):
        monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_" + "w" * 32)
        monkeypatch.setenv("PADDLE_API_KEY", "pdl_live_" + "a" * 32)
        monkeypatch.setenv(unsafe_name, "short")

        response = create_app().test_client().get("/healthz")
        body = response.get_json()

        assert response.status_code == 503
        assert body["status"] == "degraded"
        assert body["checks"][check_name] == "missing"


def test_sandbox_or_exposed_direct_database_cannot_certify_health(
        monkeypatch):
    import security_config
    from app import create_app

    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_" + "w" * 32)
    monkeypatch.setenv("PADDLE_API_KEY", "pdl_live_" + "a" * 32)
    monkeypatch.setenv("DATABASE_URL", _safe_database_url())
    monkeypatch.setenv("PADDLE_MODE", "sandbox")
    body = create_app().test_client().get("/healthz").get_json()
    assert body["status"] == "degraded"
    assert body["checks"]["paddle_environment"] == "sandbox"

    direct_url = _safe_database_url("direct-old-password")
    monkeypatch.setattr(
        security_config, "COMPROMISED_DATABASE_URL_SHA256",
        hashlib.sha256(direct_url.encode()).hexdigest())
    monkeypatch.setenv("PADDLE_MODE", "production")
    monkeypatch.setenv("DIRECT_DATABASE_URL", direct_url)
    body = create_app().test_client().get("/healthz").get_json()
    assert body["status"] == "degraded"
    assert body["checks"]["direct_database_credential"] == "exposed"
    assert body["checks"]["direct_database_runtime"] == "not_checked"


def test_unreachable_or_incomplete_database_cannot_certify_health(monkeypatch):
    import app as app_module

    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_" + "w" * 32)
    monkeypatch.setenv("PADDLE_API_KEY", "pdl_live_" + "a" * 32)
    monkeypatch.setenv("DATABASE_URL", _safe_database_url())
    monkeypatch.delenv("DIRECT_DATABASE_URL", raising=False)
    monkeypatch.setenv("PADDLE_MODE", "production")
    for database_status in ("unreachable", "schema_incomplete"):
        monkeypatch.setattr(
            app_module, "database_runtime_status",
            lambda _dsn, value=database_status: value)
        response = app_module.create_app().test_client().get("/healthz")
        body = response.get_json()
        assert response.status_code == 503
        assert body["status"] == "degraded"
        assert body["checks"]["database_runtime"] == database_status


def test_healthy_direct_route_keeps_service_ready_during_pool_outage(
        monkeypatch):
    import app as app_module

    primary = _safe_database_url("pool-password")
    direct = _safe_database_url("direct-password")
    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_" + "w" * 32)
    monkeypatch.setenv("PADDLE_API_KEY", "pdl_live_" + "a" * 32)
    monkeypatch.setenv("DATABASE_URL", primary)
    monkeypatch.setenv("DIRECT_DATABASE_URL", direct)
    monkeypatch.setenv("PADDLE_MODE", "production")
    monkeypatch.setattr(
        app_module, "database_runtime_status",
        lambda dsn: "ready" if dsn == direct else "unreachable")

    application = app_module.create_app()
    response = application.test_client().get("/healthz")
    body = response.get_json()

    assert response.status_code == 200
    assert body["status"] == "ok"
    assert body["checks"]["database_runtime"] == "unreachable"
    assert body["checks"]["direct_database_runtime"] == "ready"
    assert body["checks"]["active_database_route"] == "direct"
    assert application.config["DATABASE_URL"] == direct


def test_database_runtime_probe_is_read_only_bounded_and_cached(
        monkeypatch, _database_runtime_ready):
    import app as app_module

    calls = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params):
            calls.append((sql, params))

        def fetchone(self):
            return tuple(app_module.DATABASE_REQUIRED_RELATIONS)

    class Connection:
        closed = False

        def cursor(self):
            return Cursor()

        def close(self):
            self.closed = True

    connections = []

    def connect(_dsn, **kwargs):
        connections.append((Connection(), kwargs))
        return connections[-1][0]

    monkeypatch.setattr(app_module.psycopg2, "connect", connect)
    app_module._database_health_cache.clear()
    dsn = _safe_database_url("runtime-probe-password")

    assert _database_runtime_ready(dsn) == "ready"
    assert _database_runtime_ready(dsn) == "ready"
    assert len(connections) == 1
    assert connections[0][0].closed
    assert connections[0][1]["connect_timeout"] == 3
    assert "default_transaction_read_only=on" in connections[0][1]["options"]
    assert "statement_timeout=3000" in connections[0][1]["options"]
    assert len(calls) == 1
    assert calls[0][1] == tuple(
        "public." + name for name in app_module.DATABASE_REQUIRED_RELATIONS)


def test_expired_database_status_never_blocks_the_health_request(
        monkeypatch, _database_runtime_ready):
    """29 Nov 2026: an inline re-probe of a slow route timed out Render's 5 s
    health check. An expired status answers at once; one refresh runs behind."""
    import threading

    import app as app_module

    app_module._database_health_cache.clear()
    app_module._database_health_refreshing.clear()
    release = threading.Event()
    probes = []

    def slow_probe(dsn):
        probes.append(dsn)
        release.wait(5)
        return "ready"

    monkeypatch.setattr(app_module, "_probe_database_runtime", slow_probe)
    dsn = _safe_database_url("stale-probe-password")
    fingerprint = hashlib.sha256(dsn.encode()).hexdigest()
    app_module._database_health_cache[fingerprint] = (
        app_module.time.monotonic() - 3600, "unreachable")

    import time as _time
    started = _time.monotonic()
    assert _database_runtime_ready(dsn) == "unreachable"
    assert _database_runtime_ready(dsn) == "unreachable"
    assert _time.monotonic() - started < 1
    release.set()
    for _ in range(100):
        if app_module._database_health_cache[fingerprint][1] == "ready":
            break
        _time.sleep(0.02)
    assert app_module._database_health_cache[fingerprint][1] == "ready"
    assert len(probes) == 1
    assert fingerprint not in app_module._database_health_refreshing
    assert _database_runtime_ready(dsn) == "ready"

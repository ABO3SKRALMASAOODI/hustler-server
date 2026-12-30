"""Owner, 31 Dec 2026: cancel every renewal and accept no new subscriptions.

Closed is the state in the code. Nothing may start, change, renew or bring
back a subscription, no request may reach Paddle for it, and cancelling keeps
working. The owner's app_kv row reopens it."""
import jwt
import pytest
from flask import Flask

import credits
import new_subscriptions
from routes import paddle

SECRET = "test-secret-that-is-long-enough-for-hs256"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(new_subscriptions, "_cache",
                        {"open": False, "expires": 0.0})
    monkeypatch.setattr(new_subscriptions, "_read", lambda: False)
    monkeypatch.setenv("SECRET_KEY", SECRET)


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = SECRET
    app.register_blueprint(paddle.paddle_bp)

    def _no_provider(*args, **kwargs):
        raise AssertionError("a closed sale must never reach Paddle")
    for verb in ("get", "post", "patch"):
        monkeypatch.setattr(paddle.requests, verb, _no_provider)
    monkeypatch.setattr(paddle, "decode_token",
                        lambda header: (7, "buyer@example.com") if header
                        else (None, None))
    return app.test_client()


def _auth():
    token = jwt.encode({"sub": "7", "user_id": 7}, SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path", [
    "/paddle/checkout-config", "/paddle/create-checkout-session",
    "/paddle/change-plan", "/paddle/resume-subscription",
    "/paddle/accept-offer",
])
def test_no_route_starts_or_renews_a_subscription(client, path):
    answer = client.post(path, json={"plan": "pro_2026"}, headers=_auth())
    assert answer.status_code == 409, answer.get_json()
    body = answer.get_json()
    assert body["code"] == "subscriptions_closed"
    assert body["retryable"] is False
    assert "right now" in body["error"]


@pytest.mark.parametrize("path", [
    "/paddle/checkout-config", "/paddle/create-checkout-session"])
def test_a_signed_out_checkout_link_hears_the_same(client, path):
    answer = client.post(path, json={"plan": "pro_2026"})
    assert answer.status_code == 409
    assert answer.get_json()["code"] == "subscriptions_closed"


def test_the_public_page_is_told(client, monkeypatch):
    monkeypatch.setattr(credits, "subscribe_offer_body", lambda: {})
    assert client.get("/billing/plan-includes").get_json() == {
        "plus_studio": False, "new_subscriptions_open": False}
    monkeypatch.setattr(new_subscriptions, "accepting", lambda: True)
    assert client.get("/billing/plan-includes").get_json() == {
        "plus_studio": False}


def test_no_discount_is_shown(client):
    assert client.get("/billing/offer", headers=_auth()).get_json() == {
        "active": False}


def test_the_studio_offer_carries_the_closed_state(monkeypatch):
    monkeypatch.setattr(credits, "_studio_for_all_plans_on",
                        lambda conn=None: False)
    body = credits.subscribe_offer_body()
    assert body["new_subscriptions_open"] is False
    assert body["error"] == new_subscriptions.STUDIO_MESSAGE
    # Old pages still find the plan list they read.
    assert [p["id"] for p in body["plans"]] == [
        "plus_2026", "pro_2026", "max_2026"]


def test_cancelling_is_not_closed():
    import inspect
    assert "new_subscriptions" not in inspect.getsource(
        paddle.cancel_subscription)


def test_only_the_owners_row_opens_sales(monkeypatch):
    class Cursor:
        value = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            assert params == ("new_subscriptions",)

        def fetchone(self):
            return None if self.value is None else (self.value,)

    class Conn:
        def cursor(self):
            return Cursor()

        def close(self):
            pass
    monkeypatch.undo()
    monkeypatch.setattr(new_subscriptions.psycopg2, "connect",
                        lambda *a, **k: Conn())
    for value, expected in [(None, False), ("{}", False),
                            ('{"open": "yes"}', False),
                            ('{"open": false}', False), ("true", False),
                            ('{"open": true}', True)]:
        Cursor.value = value
        monkeypatch.setattr(new_subscriptions, "_cache",
                            {"open": False, "expires": 0.0})
        assert new_subscriptions.accepting() is expected, value


def test_a_failed_read_stays_closed(monkeypatch):
    def boom():
        raise RuntimeError("database away")
    monkeypatch.setattr(new_subscriptions, "_read", boom)
    monkeypatch.setattr(new_subscriptions, "_cache",
                        {"open": True, "expires": 0.0})
    assert new_subscriptions.accepting() is False

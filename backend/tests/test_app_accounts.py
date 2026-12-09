"""App-scoped accounts: closing the KaventaFi account deletes the app's data and leaves the shared identity."""
from datetime import date
from types import SimpleNamespace as Row

import httpx
import pytest
from fastapi.testclient import TestClient

import billing
import main
import plaid_service
from auth import User, current_user
from crypto import encrypt
from database import Base, SessionLocal, engine
from models import AppAccount, BillingEvent, ManualHolding, PlaidItem, Subscription, TrackedSubscription


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setenv("FERNET_KEY", "x" * 43 + "=")
    import crypto
    crypto._fernet.cache_clear()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    main.app.dependency_overrides.clear()
    crypto._fernet.cache_clear()


def client_as(uid):
    main.app.dependency_overrides[current_user] = lambda: User(uid)
    return TestClient(main.app)


def add(*rows):
    db = SessionLocal()
    db.add_all(rows)
    db.commit()
    db.close()


def account(uid):
    db = SessionLocal()
    try:
        return db.query(AppAccount).filter_by(identity_id=uid).one_or_none()
    finally:
        db.close()


def holding(uid, i="h1"):
    return ManualHolding(id=f"{uid}-{i}", user_id=uid, symbol="KO", shares=1)


def test_me_opens_one_app_account_per_identity():
    c = client_as("alice")
    first = c.get("/api/me").json()["account"]
    assert first["app"] == "kaventafi" and first["status"] == "active"
    assert c.get("/api/me").json()["account"]["id"] == first["id"]
    db = SessionLocal()
    assert db.query(AppAccount).count() == 1
    db.close()


def test_closing_deletes_app_data_and_only_the_callers():
    client_as("alice").get("/api/me")
    client_as("bob").get("/api/me")
    add(holding("alice"), holding("bob"),
        TrackedSubscription(id="t1", user_id="alice", name="Netflix", price=1, renewal_date=date(2027, 1, 1)),
        BillingEvent(event_id="e1", provider="stripe", type="x", user_id="alice", outcome="applied"))
    res = client_as("alice").delete("/api/me/account")
    assert res.status_code == 200 and res.json()["closed"] is True and res.json()["note"] is None
    db = SessionLocal()
    assert db.query(ManualHolding).filter_by(user_id="alice").count() == 0
    assert db.query(ManualHolding).filter_by(user_id="bob").count() == 1
    assert db.query(TrackedSubscription).count() == 0
    assert db.get(BillingEvent, "e1").user_id is None
    db.close()
    assert account("alice").status == "closed" and account("alice").closed_at is not None
    assert account("bob").status == "active"


def test_signing_in_again_reopens_an_empty_account():
    c = client_as("alice")
    c.get("/api/me")
    add(holding("alice"))
    c.delete("/api/me/account")
    again = c.get("/api/me").json()["account"]
    assert again["status"] == "active"
    db = SessionLocal()
    assert db.query(ManualHolding).count() == 0 and db.query(AppAccount).count() == 1
    db.close()


def test_closing_cancels_a_web_subscription_first(monkeypatch):
    add(Subscription(user_id="alice", provider="stripe", subscription_id="sub_1", status="active"))
    canceled = []
    monkeypatch.setattr(billing, "stripe_cancel_now", lambda sid: canceled.append(sid))
    res = client_as("alice").delete("/api/me/account")
    assert res.status_code == 200 and canceled == ["sub_1"]
    db = SessionLocal()
    assert db.get(Subscription, "alice") is None
    db.close()


def test_nothing_is_deleted_when_stripe_cannot_cancel(monkeypatch):
    add(Subscription(user_id="alice", provider="stripe", subscription_id="sub_1", status="active"), holding("alice"))

    def fail(sid):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(billing, "stripe_cancel_now", fail)
    res = client_as("alice").delete("/api/me/account")
    assert res.status_code == 502
    db = SessionLocal()
    assert db.get(Subscription, "alice") is not None and db.query(ManualHolding).count() == 1
    db.close()


def test_store_subscription_is_flagged_for_the_user_to_cancel():
    add(Subscription(user_id="alice", provider="revenuecat", subscription_id="rc", status="active"))
    body = client_as("alice").delete("/api/me/account").json()
    assert body["store_subscription_active"] is True and "App Store or Google Play" in body["note"]


def test_closing_revokes_the_bank_link_or_changes_nothing(monkeypatch):
    add(PlaidItem(user_id="alice", item_id="item-a", access_token_encrypted=encrypt("access-secret")), holding("alice"))
    monkeypatch.setattr(plaid_service, "revoke_item", lambda token: False)
    assert client_as("alice").delete("/api/me/account").status_code == 502
    db = SessionLocal()
    assert db.get(PlaidItem, "alice") is not None and db.query(ManualHolding).count() == 1
    db.close()
    seen = []
    monkeypatch.setattr(plaid_service, "revoke_item", lambda token: seen.append(token) or True)
    assert client_as("alice").delete("/api/me/account").json()["bank_link_revoked"] is True
    assert seen == ["access-secret"]


def test_stripe_cancel_treats_an_already_deleted_subscription_as_done(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(httpx, "delete", lambda *a, **k: Row(status_code=404))
    billing.stripe_cancel_now("sub_gone")

"""The caller's account: plan, data export and deletion, and billing.

Export and deletion are available on every plan -- a user's own data is
theirs regardless of subscription status.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import datetime, timezone

import httpx
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

import billing
import plaid_service
from auth import User, current_user
from crypto import decrypt
from database import get_db
from entitlements import FREE_FEATURES, PRO_FEATURES, resolve
from models import (Account, AppAccount, Holding, BillingEvent, ImportJob, InvestmentTransaction, ManualDividend, ManualHolding,
                    PlaidItem, Subscription, TrackedSubscription, Transaction, TransferEvent)

log = logging.getLogger("account")
router = APIRouter(prefix="/api", tags=["account"])


def _row(obj) -> dict:
    out = {}
    for col in obj.__table__.columns:
        if col.name in ("access_token_encrypted", "file_data"):
            continue                       # a credential / a transient upload, not the user's data
        v = getattr(obj, col.name)
        out[col.name] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


APP = "kaventafi"


def ensure_app_account(db: Session, identity_id: str) -> AppAccount:
    """The caller's KaventaFi account, opened on first use (and reopened, empty, after a closure)."""
    acct = db.query(AppAccount).filter_by(identity_id=identity_id, app=APP).one_or_none()
    if acct is None:
        acct = AppAccount(id=str(uuid.uuid4()), identity_id=identity_id, app=APP, status="active")
        db.add(acct)
        db.commit()
    elif acct.status != "active":
        acct.status, acct.closed_at, acct.created_at = "active", None, datetime.now(timezone.utc)
        db.commit()
    return acct


def _account_dict(acct: AppAccount) -> dict:
    return {"id": acct.id, "app": acct.app, "status": acct.status,
            "created_at": acct.created_at.isoformat() if acct.created_at else None}


@router.get("/me")
async def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    acct = ensure_app_account(db, user.id)
    ent = resolve(user, db)
    return {"user_id": user.id, "account": _account_dict(acct), "entitlement": ent.to_dict(),
            "pricing": {"display": os.environ.get("PRO_PRICE_DISPLAY") or None,
                        "web_checkout": bool(os.environ.get("STRIPE_SECRET_KEY") and os.environ.get("STRIPE_PRICE_ID")),
                        "in_app_purchase": bool(os.environ.get("REVENUECAT_WEBHOOK_AUTH"))},
            "features": {"free": FREE_FEATURES, "pro": PRO_FEATURES}}


@router.get("/me/export")
async def export(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Everything stored for the caller, as JSON (Settings > Export my data)."""
    def rows(model):
        return [_row(r) for r in db.query(model).filter(model.user_id == user.id).all()]
    item = db.get(PlaidItem, user.id)
    sub = db.get(Subscription, user.id)
    return {"exported_at": datetime.now(timezone.utc).isoformat(), "user_id": user.id,
            "linked_institution": _row(item) if item else None, "accounts": rows(Account), "holdings": rows(Holding),
            "transactions": rows(Transaction), "investment_transactions": rows(InvestmentTransaction),
            "transfers": rows(TransferEvent), "tracked_subscriptions": rows(TrackedSubscription),
            "manual_holdings": rows(ManualHolding), "manual_dividends": rows(ManualDividend), "imports": rows(ImportJob),
            "subscription": _row(sub) if sub else None}


async def _revoke_bank_link(user: User, db: Session) -> bool | None:
    """Revokes the bank credential at Plaid *before* it is forgotten: once the row is gone the token
    can't be revoked, and it would stay live there. Raises 502 (nothing deleted) if Plaid refuses."""
    item = db.get(PlaidItem, user.id)
    if item is None:
        return None
    try:
        token = decrypt(item.access_token_encrypted)
    except Exception:
        log.error("couldn't decrypt the Plaid token for user %s; delete the item in Plaid's dashboard (%s)",
                  user.id, item.item_id)
        return None
    if not await run_in_threadpool(plaid_service.revoke_item, token):
        raise HTTPException(status_code=502, detail="We couldn't disconnect your bank with Plaid, so "
                            "nothing was deleted. Please try again in a few minutes.")
    return True


def _delete_rows(user: User, db: Session) -> dict:
    counts = {}
    for model in (Transaction, InvestmentTransaction, Holding, Account, TransferEvent, PlaidItem, TrackedSubscription,
                  ManualHolding, ManualDividend, ImportJob):
        counts[model.__tablename__] = db.query(model).filter(model.user_id == user.id).delete()
    db.query(BillingEvent).filter(BillingEvent.user_id == user.id).update({"user_id": None})
    return counts


@router.delete("/me")
async def delete_data(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Deletes the caller's stored financial data, tracked subscriptions and linked-account credential
    (revoking the bank link at Plaid first; if Plaid can't be reached nothing is deleted).
    The account stays open. The billing record is kept only as long as an active paid subscription
    needs it to be honored (cancel first to remove it); events are anonymized."""
    bank_revoked = await _revoke_bank_link(user, db)
    counts = _delete_rows(user, db)
    sub = db.get(Subscription, user.id)
    kept_subscription = bool(sub and resolve(user, db).status in ("active", "trialing", "grace"))
    if sub and not kept_subscription:
        db.delete(sub)
    db.commit()
    return {"deleted": counts, "bank_link_revoked": bank_revoked, "subscription_kept": kept_subscription,
            "note": "Cancel your subscription in Manage billing to remove it too." if kept_subscription else None}


@router.delete("/me/account")
async def close_account(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Deletes the caller's KaventaFi account (App Store 5.1.1(v), Google Play account deletion).

    Everything KaventaFi stores for the caller is deleted and the app account is closed. A web
    (Stripe) subscription is canceled immediately, so it stops billing. A subscription bought through
    the App Store or Google Play can only be canceled by the user in the store, which the response says.
    The shared Riches Digital Ventures sign-in is not touched: it still works in the company's other
    apps, and signing in to KaventaFi again starts a new, empty account. If Plaid or Stripe can't be
    reached, nothing is deleted."""
    sub = db.get(Subscription, user.id)
    live = sub is not None and sub.status in ("active", "trialing", "past_due", "paused")
    # External cancellations first, so a failure leaves everything as it was.
    if live and sub.provider == "stripe" and sub.subscription_id:
        try:
            await run_in_threadpool(billing.stripe_cancel_now, sub.subscription_id)
        except (billing.BillingNotConfigured, httpx.HTTPError) as exc:
            log.warning("couldn't cancel Stripe subscription for account closure: %s", exc)
            raise HTTPException(status_code=502, detail="We couldn't cancel your subscription, so nothing was "
                                "deleted. Please try again in a few minutes.") from exc
    bank_revoked = await _revoke_bank_link(user, db)
    store_subscription = live and sub.provider == "revenuecat"
    counts = _delete_rows(user, db)
    if sub is not None:
        db.delete(sub)
    acct = db.query(AppAccount).filter_by(identity_id=user.id, app=APP).one_or_none()
    if acct is not None:
        acct.status, acct.closed_at = "closed", datetime.now(timezone.utc)
    db.commit()
    return {"closed": True, "deleted": counts, "bank_link_revoked": bank_revoked,
            "store_subscription_active": store_subscription,
            "note": ("Your App Store or Google Play subscription is billed by the store: cancel it in your "
                     "device's subscription settings." if store_subscription else None)}


# ----------------------------------------------------------------- billing
class CheckoutIn(BaseModel):
    success_url: str
    cancel_url: str


def _allowed_return(url: str) -> bool:
    allowed = [u.strip() for u in os.environ.get("BILLING_RETURN_URLS", "kaventafi://").split(",") if u.strip()]
    return any(url.startswith(prefix) for prefix in allowed)


@router.post("/billing/checkout")
async def checkout(body: CheckoutIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not (_allowed_return(body.success_url) and _allowed_return(body.cancel_url)):
        raise HTTPException(status_code=400, detail="Return URL not allowed.")
    if resolve(user, db).status in ("active", "trialing"):
        raise HTTPException(status_code=409, detail="You already have Pro. Use Manage billing to change your plan.")
    sub = db.get(Subscription, user.id)
    try:
        url = billing.stripe_checkout_url(user.id, sub.customer_id if sub else None, body.success_url, body.cancel_url)
    except billing.BillingNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        log.warning("checkout failed: %s", exc)
        raise HTTPException(status_code=502, detail="Checkout is temporarily unavailable.") from exc
    return {"url": url}


@router.post("/billing/portal")
async def portal(body: CheckoutIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    sub = db.get(Subscription, user.id)
    if not sub or sub.provider != "stripe" or not sub.customer_id:
        raise HTTPException(status_code=404, detail="No web subscription to manage. App Store and Google Play "
                                                    "subscriptions are managed in the store's settings.")
    if not _allowed_return(body.success_url):
        raise HTTPException(status_code=400, detail="Return URL not allowed.")
    try:
        return {"url": billing.stripe_portal_url(sub.customer_id, body.success_url)}
    except billing.BillingNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Billing portal is temporarily unavailable.") from exc


@router.post("/billing/sync")
async def sync(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Restore access: re-reads a web subscription straight from Stripe, for a
    webhook that never arrived. (Store purchases restore through the app's
    store SDK, which triggers RevenueCat's webhook.)"""
    sub = db.get(Subscription, user.id)
    secret = os.environ.get("STRIPE_SECRET_KEY")
    if sub and sub.provider == "stripe" and sub.customer_id and secret:
        try:
            resp = httpx.get(f"{billing.STRIPE_API}/subscriptions", params={"customer": sub.customer_id, "status": "all",
                                                                           "limit": 1}, auth=(secret, ""), timeout=20)
            resp.raise_for_status()
            latest = (resp.json().get("data") or [None])[0]
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="Couldn't reach billing. Try again shortly.") from exc
        if latest:
            event = {"id": f"sync-{latest['id']}-{int(time.time())}", "type": "customer.subscription.updated",
                     "created": int(time.time()), "data": {"object": {**latest, "metadata": {"user_id": user.id}}}}
            billing.apply(db, billing.parse_stripe(event))
    return resolve(user, db).to_dict()


@router.post("/billing/webhook/stripe", include_in_schema=False)
async def stripe_webhook(request: Request, db: Session = Depends(get_db),
                         stripe_signature: str | None = Header(None, alias="Stripe-Signature")):
    payload = await request.body()
    try:
        event = billing.verify_stripe(payload, stripe_signature, os.environ.get("STRIPE_WEBHOOK_SECRET"))
    except billing.BillingNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except billing.WebhookRejected as exc:
        log.warning("stripe webhook rejected: %s", exc)
        raise HTTPException(status_code=400, detail="Invalid signature.") from exc
    return {"outcome": billing.apply(db, billing.parse_stripe(event))}


@router.post("/billing/webhook/revenuecat", include_in_schema=False)
async def revenuecat_webhook(request: Request, db: Session = Depends(get_db),
                             authorization: str | None = Header(None)):
    try:
        billing.verify_revenuecat(authorization, os.environ.get("REVENUECAT_WEBHOOK_AUTH"))
    except billing.BillingNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except billing.WebhookRejected as exc:
        raise HTTPException(status_code=401, detail="Unauthorized.") from exc
    body = await request.json()
    if (body.get("event") or {}).get("type") == "TEST":
        return {"outcome": "ignored"}
    return {"outcome": billing.apply(db, billing.parse_revenuecat(body))}

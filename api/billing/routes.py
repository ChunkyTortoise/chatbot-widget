import logging
from datetime import datetime, timezone

import redis.asyncio as aioredis
import stripe as _stripe
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.middleware import CurrentUser, get_current_user
from api.config import is_private_secret, settings
from api.dependencies import get_db, get_redis

from .stripe_client import PLANS, get_stripe

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])


class CheckoutRequest(BaseModel):
    plan: str  # "pro" or "business"
    success_url: str
    cancel_url: str


class BillingStatusResponse(BaseModel):
    plan: str
    messages_used: int
    messages_limit: int


@router.get("/status", response_model=BillingStatusResponse)
async def billing_status(
    user: CurrentUser = Depends(get_current_user),
    redis_client: aioredis.Redis = Depends(get_redis),
):
    from .quota import get_message_count, get_plan_limit, get_user_plan

    plan_tier = await get_user_plan(redis_client, user.email)
    messages_used = await get_message_count(redis_client, user.email)
    messages_limit = get_plan_limit(plan_tier)
    return BillingStatusResponse(
        plan=plan_tier,
        messages_used=messages_used,
        messages_limit=messages_limit,
    )


@router.post("/checkout")
async def create_checkout(
    body: CheckoutRequest,
    user: CurrentUser = Depends(get_current_user),
):
    if settings.demo_mode:
        return {"checkout_url": "https://example.com/demo-checkout"}
    s = get_stripe()
    plan = PLANS.get(body.plan)
    if not plan or not plan["price_id"]:
        raise HTTPException(status_code=400, detail="Invalid plan")
    session = s.checkout.Session.create(
        mode="subscription",
        line_items=[{"price": plan["price_id"], "quantity": 1}],
        customer_email=user.email,
        success_url=body.success_url,
        cancel_url=body.cancel_url,
        metadata={"user_email": user.email, "plan": body.plan},
    )
    return {"checkout_url": session.url}


@router.post("/portal")
async def billing_portal(
    body: dict,
    user: CurrentUser = Depends(get_current_user),
):
    if settings.demo_mode:
        return {"portal_url": "https://example.com/demo-portal"}
    s = get_stripe()
    customers = s.Customer.list(email=user.email, limit=1)
    if not customers.data:
        raise HTTPException(status_code=404, detail="No billing account found")
    session = s.billing_portal.Session.create(
        customer=customers.data[0].id,
        return_url=body.get("return_url", "/dashboard"),
    )
    return {"portal_url": session.url}


PLAN_TIER_MAP = {
    settings.stripe_pro_price_id: "pro",
    settings.stripe_business_price_id: "business",
}


async def _handle_subscription_upsert(
    subscription: dict, redis_client: aioredis.Redis, db: AsyncSession | None = None
) -> None:
    """Handle subscription.created and subscription.updated events."""
    customer_id = subscription["customer"]
    price_id = (
        subscription["items"]["data"][0]["price"]["id"]
        if subscription.get("items")
        else None
    )
    status = subscription["status"]
    plan = PLAN_TIER_MAP.get(price_id, "free") if price_id else "free"

    if status in ("active", "trialing"):
        await redis_client.hset(
            f"subscription:{customer_id}",
            mapping={
                "plan": plan,
                "status": status,
                "subscription_id": subscription["id"],
                "price_id": price_id or "",
            },
        )
        await redis_client.expire(f"subscription:{customer_id}", 86400 * 30)

        # Store plan by customer email for quota lookups
        customer_email = None
        try:
            s = get_stripe()
            customer = s.Customer.retrieve(customer_id)
            if customer.email:
                customer_email = customer.email
                await redis_client.set(f"plan:{customer.email}", plan)
        except Exception:
            pass  # Non-critical — quota falls back to free

        # Dual-write to Postgres (best-effort)
        if db and customer_email:
            try:
                from sqlalchemy import select

                from api.models.subscription import Subscription

                result = await db.execute(
                    select(Subscription).where(
                        Subscription.stripe_subscription_id == subscription["id"]
                    )
                )
                existing = result.scalar_one_or_none()
                if existing:
                    existing.plan_tier = plan
                    existing.status = status
                    existing.stripe_customer_id = customer_id
                else:
                    import uuid

                    new_sub = Subscription(
                        id=uuid.uuid4(),
                        user_email=customer_email,
                        stripe_customer_id=customer_id,
                        stripe_subscription_id=subscription["id"],
                        plan_tier=plan,
                        status=status,
                        created_at=datetime.now(timezone.utc),
                    )
                    db.add(new_sub)
                await db.commit()
            except Exception:
                logger.warning(
                    "Dual-write to Postgres failed for subscription %s",
                    subscription["id"],
                    exc_info=True,
                )


async def _handle_subscription_deleted(
    subscription: dict, redis_client: aioredis.Redis
) -> None:
    """Handle subscription.deleted — reset customer to free plan."""
    customer_id = subscription["customer"]
    await redis_client.hset(
        f"subscription:{customer_id}",
        mapping={
            "plan": "free",
            "status": "canceled",
        },
    )

    # Reset email-based plan key for quota
    try:
        s = get_stripe()
        customer = s.Customer.retrieve(customer_id)
        if customer.email:
            await redis_client.set(f"plan:{customer.email}", "free")
    except Exception:
        pass


@router.post("/webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: str = Header(..., alias="stripe-signature"),
    redis_client: aioredis.Redis = Depends(get_redis),
    db: AsyncSession = Depends(get_db),
):
    if not is_private_secret(settings.stripe_webhook_secret):
        raise HTTPException(status_code=503, detail="Billing webhook not configured")

    payload = await request.body()
    try:
        event = _stripe.Webhook.construct_event(
            payload, stripe_signature, settings.stripe_webhook_secret
        )
    except _stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    subscription = event["data"]["object"]

    if event["type"] in (
        "customer.subscription.created",
        "customer.subscription.updated",
    ):
        await _handle_subscription_upsert(subscription, redis_client, db)
    elif event["type"] == "customer.subscription.deleted":
        await _handle_subscription_deleted(subscription, redis_client)

    return {"received": True}

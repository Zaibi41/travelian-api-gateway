"""Request limit per partner client (machine integrations)."""

from fastapi import HTTPException

from app.core.authentication import AuthenticatedMachine
from app.core.config import settings
from app.services.public_booking import RateLimiter

limiter = RateLimiter(0, 60)


def check_partner_limit(machine: AuthenticatedMachine) -> None:
    """Call only after the token and its mapping were verified, so nobody else can use up a partner's allowance."""
    limiter.limit = settings.integration_rate_limit_per_minute
    if not limiter.allow(f"{machine.issuer} {machine.client_id}"):
        raise HTTPException(429, "Too many requests. Try again in a minute.", headers={"Retry-After": "60"})

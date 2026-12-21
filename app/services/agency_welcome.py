"""The welcome email to an agency when it is approved (travelian#413), and staff's Resend.

It goes to the Agency Owner's verified sign-in email (the application's contact email when the account has none saved
yet). Every try is written to finance_audit_log (Logs > Audit), which is also where the agency page reads "sent".
Sent through SES when NOTIFY_EMAIL_ENABLED is on. An email never blocks or changes an approval.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException
from sqlalchemy import text

from app.core.config import settings
from app.db import agency_access, temporary_passwords
from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user
from app.services import email_templates, suppliers

logger = logging.getLogger(__name__)

SENT, NOT_SENT = "agency_welcome_email_sent", "agency_welcome_email_not_sent"
PRODUCTS = (("flights", "flights"), ("groups", "group tickets"), ("hotels", "hotels"))


def _facts(connection, agency_id: str, user_id: str | None = None) -> dict:
    agency = connection.execute(text(
        "SELECT a.name, a.status, a.contact_name, a.contact_email, p.status AS application_status"
        " FROM agencies a JOIN agency_applications p ON p.agency_id = a.id WHERE a.id = :id"), {"id": agency_id}).mappings().one_or_none()
    if agency is None:
        raise HTTPException(404, "Agency not found.")
    owner = connection.execute(text(
        "SELECT u.id, u.email, u.display_name FROM agency_cognito_assignments x JOIN users u ON u.id = x.user_id JOIN roles r ON r.id = u.role_id"
        " WHERE x.agency_id = :id AND u.active AND (CAST(:user AS text) IS NULL OR u.id = :user)"
        " ORDER BY r.name = 'agency_owner' DESC, x.created_at LIMIT 1"), {"id": agency_id, "user": user_id}).mappings().one_or_none()
    return {**agency, "owner": dict(owner) if owner else None, "named": bool(user_id),
            "temporary": bool(owner) and temporary_passwords.state(connection, owner["id"]).must_change}


def _products(connection, agency_id: str) -> list[str]:
    """What the agency can search and book right now: its turned-on providers that are Live and on."""
    stored = {row[0]: (row[1], row[2]) for row in connection.execute(text("SELECT code, status, enabled FROM supplier_settings"))}
    mine = agency_access.allowed(connection, agency_id)
    ready = {s.product for s in suppliers.SUPPLIERS
             if s.code in mine and stored.get(s.code, (suppliers.default_status(s.code), True)) == ("live", True)}
    return [words for product, words in PRODUCTS if product in ready]


def _deliver(to: str, email: email_templates.Email) -> str | None:
    """None when SES accepted it, else why not, in words."""
    if not settings.notify_email_enabled:
        return "Email is switched off on the server (NOTIFY_EMAIL_ENABLED)."
    try:
        import boto3
        from botocore.config import Config

        client = boto3.client("ses", region_name=settings.ses_region,
                              config=Config(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 1, "mode": "standard"}))
        client.send_email(Source=settings.notify_email_from, Destination={"ToAddresses": [to]}, Message={
            "Subject": {"Data": email.subject, "Charset": "UTF-8"},
            "Body": {"Text": {"Data": email.text, "Charset": "UTF-8"}, "Html": {"Data": email.html, "Charset": "UTF-8"}}})
        return None
    except Exception as error:  # noqa: BLE001 - email never changes an approval
        code = getattr(error, "response", {}).get("Error", {}).get("Code") if hasattr(error, "response") else None
        logger.warning("Agency welcome email not sent", extra={"error_type": code or type(error).__name__})
        if code == "MessageRejected":
            return "The email service refused it (the sender or recipient address isn't verified yet)."
        return "The email service didn't accept it. Try again."


def _send(agency_id: str, identity, facts: dict, products: list[str], password: str | None = None) -> str | None:
    owner = facts["owner"] or {}
    to = owner.get("email") or facts["contact_email"]
    if to:
        name = owner.get("display_name") or facts["contact_name"] if facts.get("named") else facts["contact_name"] or owner.get("display_name")
        error = _deliver(to, email_templates.agency_welcome(name, facts["name"], to, products,
                                                            temporary=bool(facts.get("temporary")), password=password))
    else:
        error = "There is no email address for this agency."
    with transaction() as connection:
        local = ensure_user(connection, identity)
        audit(connection, Actor(local.id, local.role), NOT_SENT if error else SENT, "agency", agency_id,
              after={"to": to, "products": products, **({"password_included": True} if password else {})}, reason=error)
    return error


def send_login(agency_id: str, identity, user_id: str, password: str | None = None) -> str | None:
    """Sign-in details to one Agency Owner (travelian#426). Returns why it did not go out, or None."""
    with transaction() as connection:
        facts, products = _facts(connection, agency_id, user_id), _products(connection, agency_id)
    return _send(agency_id, identity, facts, products, password)


def send(agency_id: str, identity) -> None:
    """After an approval. Never raises: the agency is already approved."""
    try:
        with transaction() as connection:
            facts, products = _facts(connection, agency_id), _products(connection, agency_id)
        _send(agency_id, identity, facts, products)
    except Exception as error:  # noqa: BLE001
        logger.error("Agency welcome email not handled", extra={"agency_id": agency_id, "error_type": type(error).__name__})


def resend(agency_id: str, identity) -> dict:
    with transaction() as connection:
        facts = _facts(connection, agency_id)
        if facts["application_status"] != "approved" or facts["status"] != "active":
            raise HTTPException(409, "Only an approved, active agency can be sent the welcome email.")
        if not facts["owner"]:
            raise HTTPException(409, "This agency has no sign-in yet. Add its Agency Owner on the Users tab first.")
        products = _products(connection, agency_id)
    _send(agency_id, identity, facts, products)
    return status(agency_id)


def status(agency_id: str) -> dict:
    with transaction() as connection:
        _facts(connection, agency_id)
        rows = connection.execute(text(
            "SELECT action, at, after ->> 'to' AS sent_to, reason FROM finance_audit_log WHERE entity_type = 'agency'"
            " AND entity_id = :id AND action IN (:sent, :not_sent) ORDER BY id DESC"),
            {"id": agency_id, "sent": SENT, "not_sent": NOT_SENT}).mappings().all()
    sent = next((row for row in rows if row["action"] == SENT), None)
    return {"sent_at": sent["at"] if sent else None, "sent_to": sent["sent_to"] if sent else None,
            "last_error": rows[0]["reason"] if rows and rows[0]["action"] == NOT_SENT else None}

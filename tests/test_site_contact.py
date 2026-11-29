"""Emails and PDFs use Website > Branding's contact details, the built-in ones otherwise."""

from app.db import site
from app.services import email_templates as t
from app.services import itinerary_pdf, site_contact

SAVED = {"phone": "+92 300 7654321", "whatsapp": "+92 301 1111111", "email": "help@travelian.pk"}
OLD = ("4440014", "info@travelian.pk", "travelian.pk@gmail.com")


def test_saved_details_replace_every_built_in_one(monkeypatch):
    monkeypatch.setattr(site, "contact", lambda: SAVED)
    email = t.contact_changed("TRV-1", ["phone"])
    for body in (email.html, email.text):
        assert "help@travelian.pk" in body and "wa.me/923011111111" in body
        assert not any(old in body for old in OLD)
    assert "tel:+923007654321" in email.html
    assert t._call_or_whatsapp(" ", capital=True) == "Call +92 300 7654321 or WhatsApp +92 301 1111111"
    assert itinerary_pdf._travelian()["phone"] == SAVED["phone"] and itinerary_pdf._travelian()["email"] == SAVED["email"]


def test_built_in_details_when_nothing_is_saved_or_the_database_is_down(monkeypatch):
    monkeypatch.setattr(site, "contact", lambda: None)
    assert site_contact.current() == site_contact.BUILT_IN
    assert t._call_or_whatsapp(" us on ", bold=True) == "call or WhatsApp us on <strong>+92 324 4440014</strong>"
    assert itinerary_pdf._travelian() is itinerary_pdf.TRAVELIAN
    site_contact.forget()

    def down():
        raise RuntimeError("no database")

    monkeypatch.setattr(site, "contact", down)
    assert site_contact.current() == site_contact.BUILT_IN


def test_read_at_most_once_a_minute_and_again_after_a_save(monkeypatch):
    calls, now = [], [1000.0]
    monkeypatch.setattr(site, "contact", lambda: calls.append(1) or SAVED)
    monkeypatch.setattr(site_contact.time, "monotonic", lambda: now[0])
    site_contact.current(), site_contact.current()
    assert len(calls) == 1
    now[0] += site_contact.CACHE_SECONDS
    site_contact.current()
    assert len(calls) == 2
    site_contact.forget()
    site_contact.current()
    assert len(calls) == 3


def test_no_template_or_pdf_keeps_its_own_number():
    """A new template must use contact(), not a typed number."""
    from pathlib import Path

    for module in ("email_templates", "customer_emails", "notifications", "booking_contact"):
        source = Path(f"app/services/{module}.py").read_text(encoding="utf-8")
        assert "4440014" not in source and "info@travelian.pk" not in source, module

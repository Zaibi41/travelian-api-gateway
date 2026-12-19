from app.core.config import settings
from app.services import email_templates


def test_staff_link_uses_the_admin_address_without_admin(monkeypatch):
    monkeypatch.setattr(settings, "admin_site_url", "https://admin.travelian.pk")
    assert email_templates._admin_link("TRV-1") == "https://admin.travelian.pk/bookings/TRV-1/payments"


def test_staff_link_is_unchanged_when_no_admin_address_is_set(monkeypatch):
    monkeypatch.setattr(settings, "admin_site_url", "")
    monkeypatch.setattr(settings, "public_site_url", "https://travelian.pk")
    assert email_templates._admin_link("TRV-1") == "https://travelian.pk/admin/bookings/TRV-1/payments"

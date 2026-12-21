"""Email templates: one layout (travelian#422), escaped values, a plain-text version, no supplier data in customer emails."""

from dataclasses import fields
from datetime import datetime, timezone

from app.services import email_templates as t

EXPIRES = datetime(2026, 11, 20, 14, 23, tzinfo=timezone.utc)
BOOKING = t.Booking(reference="TRV-CR01QW", passengers=["MR Ali Raza"], amount_minor=1_439_000, pnr="E8998C", route="LHE → KHI",
                    hold_expires_at=EXPIRES, customer_name="Mr Ali Raza")
BANK = t.Account(bank_name="Meezan Bank", account_title="Travelian Private Limited", account_number="0101", iban="PK11UNIL0109000359762048",
                 qr_url="https://assets.example/payment-qr/a.png")


def customer_emails(booking=BOOKING):
    return [t.booking_held(booking), t.book_only_held(booking), t.transfer_instructions(booking, [BANK], "bank"),
            t.transfer_instructions(booking, [BANK], "jazzcash"), t.payment_received(booking), t.ticket_issued(booking),
            t.issuance_pending(booking), t.paid_not_ticketed(booking)]


def test_every_email_has_the_shared_layout_a_text_version_and_the_reference():
    staff = [t.staff_alert(t.StaffAlert(title="Held (Book Only) — no payment yet", reference="TRV-CR01QW")),
             t.staff_red_alert(t.StaffAlert(title="URGENT: Payment received, ticket NOT issued — TRV-CR01QW", reference="TRV-CR01QW",
                                            supplier="Southair", amount="Rs 14,390", hold_expires_at=EXPIRES, action="Issue by hand."))]
    for email in customer_emails() + staff:
        assert email.html.startswith("<!DOCTYPE html>") and "travelian-logo-wordmark.png" in email.html
        assert "role=\"presentation\"" in email.html and "<table" in email.html          # table-based for Outlook
        assert "TRV-CR01QW" in email.subject + email.html and "TRV-CR01QW" in email.text
        assert "<" not in email.text                                                         # plain text, no tags
    for email in customer_emails():
        assert "+92 324 4440014" in email.html and "+92 324 4440014" in email.text           # footer contact + WhatsApp


def test_the_footer_has_the_phone_once_with_call_and_whatsapp_and_says_why():
    html = t.booking_held(BOOKING).html
    footer = html[html.index("Need help with your booking?"):]
    assert footer.count("+92 324 4440014") == 1 and "Call us" in footer and "WhatsApp us" in footer and "tel:+923244440014" in footer
    for part in ("info@travelian.pk", "www.travelian.pk", "904-J2, Johar Town, Lahore", "Facebook", "TikTok",
                 "You received this email because a booking was made with Travelian.", "Booking reference TRV-CR01QW."):
        assert part in footer


def test_the_status_shows_once_and_the_route_card_and_one_button():
    flight = t.Flight("LHE", "JED", "18:00", "22:00", "Lahore", "Jeddah", "Tue, 15 Dec 2026", "PIA", "PK 759", "4h 00m", "Non-stop")
    email = t.booking_held(t.Booking(reference="TRV-1", passengers=["Mr Ali Raza"], amount_minor=11_025_800, flights=[flight], view_url="https://x.test/v",
                                     download_url="https://api.test/i.pdf"))
    body = email.html[email.html.index("<body"):]
    assert body.count("Seats held</span>") == 1 and ">Status<" not in body
    for part in ("18:00", "22:00", "Lahore", "Jeddah", "4h 00m", "Non-stop", "PIA · PK 759", "Total fare", "Rs 110,258", "View booking"):
        assert part in body
    assert 'href="https://api.test/i.pdf"' in body and "Download itinerary: https://api.test/i.pdf" in email.text
    assert body.count("background:#00245D;border-radius:8px") == 1                              # one primary button


def test_the_staff_email_is_marked_internal_and_alone_names_the_provider():
    alert = t.StaffAlert(title="Seats held", reference="TRV-CR01QW", badge="Seats held", heading="New booking on hold: TRV-CR01QW",
                         provider="SooperFare", booked_by="Customer (website)", fare="Rs 14,390", hold_expires_at=EXPIRES)
    email = t.staff_alert(alert)
    for part in ("INTERNAL", "New booking on hold: TRV-CR01QW", "HOLD EXPIRES", "SooperFare", "Open in admin",
                 "Internal notification for Travelian staff. Do not forward."):
        assert part in email.html
    assert "UTC" not in email.html and "UTC" not in email.text and "Provider: SooperFare" in email.text


def test_the_hold_deadline_is_in_pakistan_time_only():
    email = t.booking_held(BOOKING)
    assert "20 Nov 2026, 7:23 PM</span>" in email.html and "Pakistan time (PKT)" in email.html
    assert "Pay before: 20 Nov 2026, 7:23 PM PKT" in email.text
    for email in customer_emails():
        assert "UTC" not in email.html and "UTC" not in email.text


def test_customer_emails_carry_no_supplier_fields():
    assert not {f.name for f in fields(t.Booking)} & {"supplier", "provider", "supplier_cost", "margin", "note"}
    for email in customer_emails():
        for word in ("Southair", "SooperFare", "supplier cost", "Supplier:"):
            assert word not in email.html and word not in email.text


def test_values_are_escaped():
    email = t.booking_held(t.Booking(reference="TRV-1", passengers=["<script>alert(1)</script>"], amount_minor=100, customer_name="A & B"))
    assert "<script>" not in email.html and "&lt;script&gt;" in email.html and "A &amp; B" in email.html


def test_bank_details_qr_and_grouped_iban():
    email = t.transfer_instructions(BOOKING, [BANK], "bank")
    assert 'src="https://assets.example/payment-qr/a.png"' in email.html and "PK11 UNIL 0109 0003 5976 2048" in email.html
    assert "IBAN: PK11UNIL0109000359762048" in email.text                                   # copyable in plain text
    assert "Rs 14,390" in email.subject


def test_red_alert_has_the_urgent_banner_and_every_detail():
    alert = t.StaffAlert(title="URGENT: Payment received, ticket NOT issued — TRV-CR01QW", reference="TRV-CR01QW", amount="Rs 14,390",
                         payfast_transaction_id="PF-1", supplier="Southair", pnr="E8998C", hold_status="active", hold_expires_at=EXPIRES,
                         passenger="MR Ali Raza", route="LHE → KHI", travel_date="2026-12-10 09:30", reason="unclear", action="Issue by hand.")
    email = t.staff_red_alert(alert)
    assert email.subject.startswith("URGENT") and "Payment received, ticket NOT issued" in email.html
    for value in ("Rs 14,390", "PF-1", "Southair", "E8998C", "active", "MR Ali Raza", "LHE → KHI", "unclear", "Issue by hand."):
        assert value in email.text


def test_site_links_and_logo_follow_public_site_url(monkeypatch):
    # #86 (frontend repo): no fixed site address; links and the logo come from PUBLIC_SITE_URL.
    monkeypatch.setattr(t.settings, "public_site_url", "https://staging.example.test")
    email = t.booking_held(BOOKING)
    assert 'src="https://staging.example.test/travelian-logo-wordmark.png"' in email.html
    assert 'href="https://staging.example.test"' in email.html
    assert "https://staging.example.test/find-booking" in email.text
    assert "https://travelian.pk" not in email.html and "https://www.travelian.pk" not in email.html

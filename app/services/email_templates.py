"""Travelian's email templates: every message to customers, agents and staff, as (subject, HTML, plain text).

One shared layout (travelian#422, the owner's approved design): logo and booking reference, one status badge, the message
(pay-before box, route card, detail list, one primary button) and a fixed footer. Table-based with inline CSS so it renders
the same in Gmail, Outlook, Apple Mail and on phones. Every value is escaped. Customer templates take no supplier name,
cost or internal note: the data they accept has no such fields. Staff alerts carry everything staff need to act, with an
INTERNAL badge, and a red URGENT banner for paid-but-not-ticketed bookings.

Times: the hold deadline is shown in Pakistan time (PKT, UTC+5) only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

from app.core.config import settings
from app.db import temporary_passwords
from app.services import site_contact

# ---------- brand (from the website: src/index.css, admin-tokens.css, site-config.ts) ----------

NAVY = "#00245D"          # brand navy: headings, header text, buttons
BLUE = "#073C92"          # primary
TEAL = "#1A8B93"
TEAL_SOFT = "#E7F7F8"
INK = "#1B2A41"
BODY = "#33435B"
MUTED = "#5B6B82"
LINE = "#E3E8EF"
PAGE = "#EEF1F5"
SOFT = "#F6F8FB"
AMBER_BG, AMBER_LINE, AMBER_INK, AMBER_STRONG = "#FFF6E5", "#F2D9A6", "#7A4B00", "#5C3700"
RED, RED_SOFT, RED_INK = "#C81E1E", "#FDECEC", "#8A1414"
GREEN_SOFT, GREEN_INK = "#E8F6EF", "#0B6B3A"

FONT = "'Inter', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
DISPLAY = "'Plus Jakarta Sans', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
MONO = "'SFMono-Regular', Menlo, Consolas, 'Courier New', monospace"

ADDRESS = "904-J2, Johar Town, Lahore"
SOCIAL = (("Facebook", "https://www.facebook.com/Travelian.pk/"), ("Instagram", "https://www.instagram.com/travelian.pk/"),
          ("YouTube", "https://www.youtube.com/@Travelianpk"), ("TikTok", "https://www.tiktok.com/@travelian.pk"))
PKT = timezone(timedelta(hours=5))


def contact() -> site_contact.Contact:
    """Phone, WhatsApp and email (Website > Branding), read when a message is built."""
    return site_contact.current()


def _call_or_whatsapp(joiner: str, *, bold: bool = False, capital: bool = False) -> str:
    """"call or WhatsApp <number>", or both numbers when they differ."""
    value, verb = contact(), "Call" if capital else "call"
    show = (lambda number: f"<strong>{_e(number)}</strong>") if bold else (lambda number: number)
    if value.phone == value.whatsapp:
        return f"{verb} or WhatsApp{joiner}{show(value.phone)}"
    return f"{verb}{joiner}{show(value.phone)} or WhatsApp {show(value.whatsapp)}"


def _site() -> str:
    """The public website's origin (PUBLIC_SITE_URL), read when a message is built so tests and config changes apply."""
    return settings.public_site_url.rstrip("/")


def _logo() -> str:
    return f"{_site()}/travelian-logo-wordmark.png"

TONES = {  # status badge: background, text
    "info": ("#E7ECF5", NAVY), "waiting": ("#FFF1D6", AMBER_INK), "done": (GREEN_SOFT, GREEN_INK), "urgent": (RED_SOFT, RED_INK),
}


# ---------- data ----------

@dataclass
class Account:
    """Where the customer pays (Travelian's own account, shown in full)."""
    bank_name: str | None = None
    account_title: str | None = None
    account_number: str | None = None
    iban: str | None = None
    qr_url: str | None = None


@dataclass
class HotelStay:
    """A hotel booking's stay as the customer sees it on the website (no supplier, cost or internal fields)."""
    hotel_name: str
    check_in: str                       # "14 Dec 2026"
    check_out: str
    nights: int
    city: str | None = None
    room: str | None = None
    board: str | None = None            # meals, as on the website booking page
    rooms: int = 1


@dataclass
class Flight:
    """One flight on the route card: times are local at each airport."""
    origin: str
    destination: str
    departs: str = ""                   # "18:00"
    arrives: str = ""
    origin_city: str = ""
    destination_city: str = ""
    date: str = ""                      # "Tue, 15 Dec 2026"
    airline: str = ""                   # the airline the customer flies (not the supplier)
    number: str = ""
    duration: str | None = None         # "4h 00m"; None when the booking doesn't carry it
    stops: str | None = None            # "Non-stop"


@dataclass
class Booking:
    """What a customer email may show. No supplier, cost or internal fields exist here on purpose."""
    reference: str
    passengers: list[str]
    amount_minor: int
    currency: str = "PKR"
    pnr: str | None = None
    route: str | None = None            # "KHI → ISB"
    baggage: str | None = None          # "7 kg hand carry + 20 kg checked" (app.services.baggage, full words)
    travel_date: str | None = None      # "10 Dec 2026, 21:30"
    airline: str | None = None          # the airline the customer flies (not the supplier)
    flight: str | None = None           # "Z8259"
    hold_expires_at: datetime | None = None
    paid_minor: int | None = None
    card_fee_minor: int = 0  # card fee paid on top of the fare (travelian#74)
    tickets: list[tuple[str, str]] = field(default_factory=list)   # (passenger, ticket number)
    customer_name: str | None = None    # "Mr Mohammad Hafeez" for the greeting
    view_url: str | None = None         # signed link that opens this booking (read-only); Find my booking when absent
    hotel: HotelStay | None = None      # set for hotel bookings (the hotel_* emails)
    flights: list[Flight] = field(default_factory=list)
    download_url: str | None = None     # the itinerary PDF behind the same signed link; None: no "Download itinerary"


@dataclass
class StaffAlert:
    """A staff notification: everything the admin's Notifications page shows for it."""
    title: str
    reference: str
    passenger: str | None = None
    route: str | None = None
    travel_date: str | None = None
    fare: str | None = None
    pnr: str | None = None
    hold_expires_at: datetime | None = None
    note: str | None = None
    amount: str | None = None
    payfast_transaction_id: str | None = None
    supplier: str | None = None
    hold_status: str | None = None
    reason: str | None = None
    action: str | None = None
    badge: str | None = None            # the status badge; "Alert" when not given
    heading: str | None = None          # "New booking on hold: TRV-..."; the title when not given
    intro: str | None = None
    flight: str | None = None
    booked_by: str | None = None
    provider: str | None = None         # supplier name: staff emails only


@dataclass
class Email:
    subject: str
    html: str
    text: str
    preheader: str


# ---------- formatting ----------

def money(amount_minor: int | None, currency: str = "PKR") -> str:
    if amount_minor is None:
        return "—"
    label = "Rs" if currency == "PKR" else currency
    whole, paisa = divmod(amount_minor, 100)
    return f"{label} {whole:,}" + (f".{paisa:02d}" if paisa else "")


def pkt(value: datetime) -> str:
    """'20 Nov 2026, 7:23 PM PKT'."""
    local = value.astimezone(PKT)
    return f"{local:%d %b %Y}, {local.strftime('%I:%M %p').lstrip('0')} PKT"


def _e(value: object) -> str:
    return escape("" if value is None else str(value), quote=True)


# ---------- building blocks (HTML) ----------

def _p(text: str, *, size: int = 15, color: str = INK, margin: str = "0 0 14px", weight: int = 400) -> str:
    return f'<p style="margin:{margin};font-family:{FONT};font-size:{size}px;line-height:1.6;color:{color};font-weight:{weight};">{text}</p>'


def _heading(text: str, size: int = 28) -> str:
    return (f'<h1 style="margin:0 0 8px;font-family:{DISPLAY};font-size:{size}px;line-height:1.2;color:{NAVY};font-weight:700;">'
            f'{_e(text)}</h1>')


def _section_title(text: str, color: str = NAVY) -> str:
    return (f'<p style="margin:0 0 8px;font-family:{DISPLAY};font-size:15px;line-height:1.4;color:{color};font-weight:700;">'
            f'{_e(text)}</p>')


def _rows(rows: list[tuple[str, str]], *, total: tuple[str, str] | None = None, mono: set[str] = frozenset()) -> str:
    """The detail list: label / value rows (values already escaped HTML)."""
    out = []
    for index, (label, value) in enumerate(rows):
        family = MONO if label in mono else FONT
        line = "0" if not total and index == len(rows) - 1 else f"1px solid {LINE}"
        out.append(
            f'<tr><td style="padding:14px 0;border-bottom:{line};font-family:{FONT};font-size:14px;color:{MUTED};vertical-align:top;width:42%;">{_e(label)}</td>'
            f'<td style="padding:14px 0;border-bottom:{line};font-family:{family};font-size:14px;color:{INK};font-weight:700;text-align:right;vertical-align:top;word-break:break-word;">{value}</td></tr>')
    if total:
        out.append(
            f'<tr><td style="padding:14px 0;font-family:{FONT};font-size:14px;color:{MUTED};">{_e(total[0])}</td>'
            f'<td style="padding:14px 0;font-family:{FONT};font-size:18px;color:{NAVY};font-weight:700;text-align:right;white-space:nowrap;">{total[1]}</td></tr>')
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;margin:0 0 12px;">'
            f'{"".join(out)}</table>')


def _badge(text: str, tone: str) -> str:
    bg, ink = TONES[tone]
    return (f'<span style="display:inline-block;padding:5px 10px;border-radius:999px;background:{bg};color:{ink};font-family:{FONT};'
            f'font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;">{_e(text)}</span>')


def _box(inner: str, *, bg: str = "#F8FAFC", line: str = LINE) -> str:
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;margin:0 0 20px;">'
            f'<tr><td style="background:{bg};border:1px solid {line};border-radius:10px;padding:18px 20px;">{inner}</td></tr></table>')


def _deadline(expires: datetime, note: str = "", *, label: str = "PAY BEFORE") -> str:
    """The highlighted box with the hold time in PKT; the time never wraps (the zone stacks under it on a phone)."""
    when = pkt(expires).removesuffix(" PKT")
    under = f'<p style="margin:0 0 16px;font-family:{FONT};font-size:14px;line-height:1.55;color:{BODY};">{note}</p>' if note else ""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;margin:0 0 16px;">'
            f'<tr><td style="background:{AMBER_BG};border:1px solid {AMBER_LINE};border-radius:10px;padding:16px 20px;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td class="stack" style="font-family:{FONT};">'
            f'<span style="display:block;font-size:12px;font-weight:700;letter-spacing:0.06em;color:{AMBER_INK};">{_e(label)}</span>'
            f'<span style="display:block;font-size:20px;font-weight:700;color:{AMBER_STRONG};margin-top:2px;white-space:nowrap;">{_e(when)}</span></td>'
            f'<td class="stack" style="font-family:{FONT};font-size:13px;color:{AMBER_STRONG};text-align:right;">Pakistan time (PKT)</td>'
            f'</tr></table></td></tr></table>') + under


def _route_card(flight: Flight) -> str:
    def end(time: str, code: str, city: str, align: str) -> str:
        return (f'<td width="32%" style="width:32%;vertical-align:middle;text-align:{align};font-family:{FONT};">'
                + (f'<span style="display:block;font-size:26px;font-weight:700;color:{NAVY};line-height:1.1;">{_e(time)}</span>' if time else "")
                + f'<span style="display:block;font-size:14px;font-weight:700;margin-top:4px;color:{INK};">{_e(code)}</span>'
                + f'<span style="display:block;font-size:13px;color:{MUTED};">{_e(city)}</span></td>')

    middle = (f'<td width="36%" style="width:36%;vertical-align:middle;text-align:center;padding:0 8px;font-family:{FONT};font-size:13px;">'
              + (f'<div style="color:{MUTED};">{_e(flight.duration)}</div>' if flight.duration else "")
              + '<div style="height:2px;line-height:2px;font-size:0;background:#C9D3E0;margin:6px 0;">&nbsp;</div>'
              + (f'<div style="color:{BODY};">{_e(flight.stops)}</div>' if flight.stops else "")
              + '</td>')
    foot = " · ".join(part for part in (flight.airline, flight.number) if part)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate;margin:0 0 8px;">'
            f'<tr><td style="border:1px solid {LINE};border-radius:10px;padding:18px 20px;">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'{end(flight.departs, flight.origin, flight.origin_city, "left")}{middle}{end(flight.arrives, flight.destination, flight.destination_city, "right")}'
            f'</tr></table>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:14px;border-top:1px solid {LINE};"><tr>'
            f'<td style="padding-top:12px;font-family:{FONT};font-size:13px;color:{BODY};">{_e(flight.date)}</td>'
            f'<td style="padding-top:12px;font-family:{FONT};font-size:13px;color:{BODY};text-align:right;">{_e(foot)}</td>'
            f'</tr></table></td></tr></table>')


def _button(label: str, href: str, color: str = NAVY, *, links: tuple = ()) -> str:
    """The email's one primary button (table cell + link; no VML needed for a flat rounded rectangle), with any other
    action as a text link beside it: links = ((label, href), ...), entries without an href are left out."""
    others = "".join(f'<td class="stack" style="padding-left:20px;vertical-align:middle;font-family:{FONT};font-size:14px;">'
                     f'<a href="{_e(url)}" style="color:{NAVY};font-weight:500;">{_e(name)}</a></td>' for name, url in links if url)
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:6px 0 22px;"><tr>'
            f'<td class="stack" style="vertical-align:middle;"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td style="background:{color};border-radius:8px;mso-padding-alt:14px 26px;">'
            f'<a href="{_e(href)}" style="display:inline-block;padding:14px 26px;font-family:{FONT};font-size:15px;font-weight:700;color:#FFFFFF;'
            f'text-decoration:none;border-radius:8px;">{_e(label)}</a></td></tr></table></td>{others}</tr></table>')


def _steps(steps: list[tuple[str, str]]) -> str:
    out = []
    for number, (title, body) in enumerate(steps, 1):
        out.append(
            f'<tr><td style="width:30px;vertical-align:top;padding:0 0 12px;">'
            f'<span style="display:inline-block;width:22px;height:22px;line-height:22px;border-radius:999px;background:{TEAL_SOFT};color:{TEAL};'
            f'font-family:{FONT};font-size:12px;font-weight:700;text-align:center;">{number}</span></td>'
            f'<td style="vertical-align:top;padding:1px 0 12px;font-family:{FONT};font-size:14px;line-height:1.55;color:{INK};">'
            f'<strong>{_e(title)}</strong> {body}</td></tr>')
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 8px;">{"".join(out)}</table>'


def _summary(booking: Booking, *, total_label: str = "Total fare") -> str:
    """The route card(s) and the detail list. The status is the badge at the top, so it isn't repeated here."""
    mono = lambda value: _e(value)  # noqa: E731
    rows = [("Booking reference", mono(booking.reference))]
    if booking.pnr:
        rows.append(("PNR", mono(booking.pnr)))
    if not booking.flights:
        if booking.airline or booking.flight:
            rows.append(("Flight", _e(" ".join(part for part in (booking.airline, booking.flight) if part))))
        if booking.route:
            rows.append(("Route", _e(booking.route)))
        if booking.travel_date:
            rows.append(("Travel date", _e(booking.travel_date)))
    if booking.baggage:
        rows.append(("Baggage", _e(booking.baggage)))
    rows.append(("Passengers" if len(booking.passengers) > 1 else "Passenger", "<br>".join(_e(p) for p in booking.passengers) or "—"))
    if booking.paid_minor is not None:
        rows.append(("Paid", _e(money(booking.paid_minor, booking.currency))))
    if booking.card_fee_minor:
        rows.append(("Card fee paid", _e(money(booking.card_fee_minor, booking.currency))))
    return ("".join(_route_card(flight) for flight in booking.flights)
            + _rows(rows, total=(total_label, _e(money(booking.amount_minor, booking.currency))), mono={"Booking reference", "PNR"}))


def _accounts(accounts: list[Account], reference: str, amount: str, kind: str) -> str:
    out = []
    for account in accounts:
        rows = [(label, _e(value)) for label, value in (
            ("Bank" if kind == "bank" else "Wallet", account.bank_name if kind == "bank" else "JazzCash"),
            ("Account title", account.account_title), ("Account number" if kind == "bank" else "JazzCash number", account.account_number),
            ("IBAN", _iban(account.iban)), ("Amount", amount), ("Payment reference", reference)) if value]
        table = _rows(rows, mono={"Account number", "JazzCash number", "IBAN", "Payment reference"})
        qr = (f'<td width="132" style="width:132px;vertical-align:top;padding:0 18px 0 0;" class="qr">'
              f'<img src="{_e(account.qr_url)}" width="120" height="120" alt="QR code to pay {_e(account.account_title or "Travelian")}" '
              f'style="display:block;width:120px;height:120px;border:1px solid {LINE};border-radius:8px;background:#FFFFFF;"></td>') if account.qr_url else ""
        out.append(_box(
            _section_title("Bank transfer details" if kind == "bank" else "JazzCash details")
            + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>{qr}<td class="acct" style="vertical-align:top;">{table}</td></tr></table>'
            + _p(f"Use <strong>{_e(reference)}</strong> as the payment reference so we can match your payment quickly."
                 + (" You can also scan the QR code." if account.qr_url else ""), size=13, color=MUTED, margin="12px 0 0")))
    return "".join(out)


def _iban(iban: str | None) -> str | None:
    """'PK11 UNIL 0109 0003 5976 2048': the standard grouping, so it wraps between groups, never inside one."""
    return " ".join(iban[i:i + 4] for i in range(0, len(iban), 4)) if iban else None


def _tickets(tickets: list[tuple[str, str]]) -> str:
    return _section_title("Your e-tickets") + _rows([(name, _e(number)) for name, number in tickets], mono={name for name, _ in tickets})


_WHY = {"customer": "You received this email because a booking was made with Travelian.",
        "agency": "You received this email because you registered a Travel Partner account with Travelian.",
        "team": "You received this email because Travelian created a team account for you."}
_STAFF_NOTE = "Internal notification for Travelian staff. Do not forward."


def _footer(reference: str, audience: str) -> str:
    """The fixed footer: the phone number once with Call and WhatsApp buttons; email, website and address; the social
    links on their own row; why the email was received. Staff emails carry only the internal note."""
    small = f"font-family:{FONT};font-size:12px;line-height:1.5;color:{MUTED};"
    start = f'<tr><td class="pad" align="center" style="padding:{{}};background:{SOFT};border-top:1px solid {LINE};text-align:center;">'
    if audience == "staff":
        return (start.format("18px 28px") + f'<p style="margin:0;{small}">{_STAFF_NOTE}<br>Travelian Private Limited · {ADDRESS}</p></td></tr>')
    value = contact()
    whatsapp_link = value.whatsapp_url if audience in ("agency", "team") or not reference else _whatsapp(reference)
    pill = lambda label, href: (f'<a href="{_e(href)}" style="display:inline-block;margin:0 5px;padding:12px 20px;border:1px solid {NAVY};border-radius:999px;'  # noqa: E731
                                f'background:#FFFFFF;font-family:{FONT};font-size:14px;line-height:20px;font-weight:700;color:{NAVY};text-decoration:none;">{label}</a>')
    link = lambda label, href: f'<a href="{_e(href)}" style="color:{NAVY};text-decoration:none;">{_e(label)}</a>'  # noqa: E731
    numbers = _e(value.phone) + ("" if value.phone == value.whatsapp else
                                 f'<br><span style="font-size:13px;font-weight:400;">WhatsApp {_e(value.whatsapp)}</span>')
    why = _WHY[audience] + (f"<br>Booking reference {_e(reference)}." if audience == "customer" and reference else "")
    return (start.format("26px 28px 22px")
            + f'<p style="margin:0 0 12px;font-family:{FONT};font-size:15px;font-weight:700;color:{NAVY};">'
              f'{"Need help?" if audience in ("agency", "team") else "Need help with your booking?"}</p>'
            + f'<p style="margin:0;">{pill("Call us", "tel:" + value.tel)}{pill("WhatsApp us", whatsapp_link)}</p>'
            + f'<p style="margin:12px 0 0;font-family:{FONT};font-size:16px;font-weight:700;color:{INK};">{numbers}</p>'
            + f'<p style="margin:10px 0 0;font-family:{FONT};font-size:13px;color:{BODY};">{link(value.email, "mailto:" + value.email)}'
              f' &nbsp;·&nbsp; {link("www.travelian.pk", _site())}</p>'
            + f'<p style="margin:4px 0 0;font-family:{FONT};font-size:13px;color:{MUTED};">{ADDRESS}</p>'
            + f'<p style="margin:16px 0 0;padding-top:14px;border-top:1px solid {LINE};font-family:{FONT};font-size:13px;">'
            + " &nbsp;·&nbsp; ".join(link(name, url) for name, url in SOCIAL) + "</p>"
            + f'<p style="margin:14px 0 0;{small}">{why}</p></td></tr>')


def _layout(*, reference: str, status: str, tone: str, preheader: str, body: str, audience: str = "customer") -> str:
    """The one layout of every HTML email. audience: customer (also an agent's booking emails), agency (account emails:
    no booking reference) or staff (INTERNAL badge). `status` is shown once, as the badge above the message."""
    if audience == "staff":
        corner = (f'<td style="vertical-align:middle;text-align:right;"><span style="display:inline-block;padding:5px 10px;border-radius:999px;'
                  f'background:#E7ECF5;font-family:{FONT};font-size:12px;font-weight:700;letter-spacing:0.06em;color:{NAVY};">INTERNAL</span></td>')
    elif reference and audience not in ("agency", "team"):
        corner = (f'<td style="vertical-align:middle;text-align:right;font-family:{FONT};">'
                  f'<span style="display:block;font-size:12px;color:{MUTED};">Booking ref</span>'
                  f'<span style="display:block;font-family:{MONO};font-size:16px;font-weight:700;color:{NAVY};">{_e(reference)}</span></td>')
    else:
        corner = ""
    return f"""<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="x-apple-disable-message-reformatting">
<meta name="color-scheme" content="light only">
<title>{_e(status)}{": " + _e(reference) if reference else ""}</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;700&amp;family=Plus+Jakarta+Sans:wght@700&amp;display=swap" rel="stylesheet">
<style>
  @media only screen and (max-width: 620px) {{
    .card {{ width: 100% !important; border-radius: 0 !important; }}
    .pad {{ padding-left: 20px !important; padding-right: 20px !important; }}
    .qr, .acct, .stack {{ display: block !important; width: 100% !important; text-align: left !important; }}
    .qr {{ padding: 0 0 14px !important; }}
    .stack {{ padding-left: 0 !important; padding-top: 8px !important; }}
  }}
</style>
</head>
<body style="margin:0;padding:0;background:{PAGE};-webkit-text-size-adjust:100%;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{_e(preheader)}&#8199;&#65279;&#847;&#8199;&#65279;&#847;</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{PAGE};">
<tr><td align="center" style="padding:20px 12px;">
<table role="presentation" class="card" width="600" cellpadding="0" cellspacing="0" border="0" style="width:600px;max-width:600px;background:#FFFFFF;border:1px solid {LINE};border-radius:12px;overflow:hidden;">
  <tr><td class="pad" style="padding:22px 28px;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
      <td style="vertical-align:middle;"><a href="{_site()}" style="text-decoration:none;"><img src="{_logo()}" width="141" height="40" alt="Travelian" style="display:block;width:141px;height:auto;border:0;"></a></td>
      {corner}
    </tr></table>
  </td></tr>
  <tr><td class="pad" style="padding:4px 28px 0;">{_badge(status, tone)}</td></tr>
  <tr><td class="pad" style="padding:12px 28px 6px;">{body}</td></tr>
  {_footer(reference, audience)}
</table>
</td></tr>
</table>
</body>
</html>"""


# ---------- plain text ----------

def _text(status: str, lines: list[str], *, audience: str = "customer", reference: str | None = None) -> str:
    if audience == "staff":
        footer = ["", "--", _STAFF_NOTE, f"Travelian Private Limited · {ADDRESS}"]
    else:
        footer = ["", "--", "Travelian", f"Call {contact().phone}" + (f" · WhatsApp {_whatsapp(reference)}" if reference else f" or WhatsApp {contact().whatsapp}"),
                  f"{contact().email} · www.travelian.pk", ADDRESS, _WHY[audience]]
    return "\n".join([status.upper(), "", *lines, *footer]) + "\n"


def _text_summary(booking: Booking) -> list[str]:
    lines = ["BOOKING SUMMARY", f"Booking reference: {booking.reference}"]
    if booking.pnr:
        lines.append(f"PNR: {booking.pnr}")
    if booking.airline or booking.flight:
        lines.append("Flight: " + " ".join(part for part in (booking.airline, booking.flight) if part))
    if booking.route:
        lines.append(f"Route: {booking.route}")
    if booking.travel_date:
        lines.append(f"Travel date: {booking.travel_date}")
    if booking.baggage:
        lines.append(f"Baggage: {booking.baggage}")
    lines.append(("Passengers: " if len(booking.passengers) > 1 else "Passenger: ") + (", ".join(booking.passengers) or "—"))
    if booking.paid_minor is not None:
        lines.append(f"Paid: {money(booking.paid_minor, booking.currency)}")
    if booking.card_fee_minor:
        lines.append(f"Card fee paid: {money(booking.card_fee_minor, booking.currency)}")
    lines.append(f"Total: {money(booking.amount_minor, booking.currency)}")
    return lines


def _text_accounts(accounts: list[Account], reference: str, amount: str, kind: str) -> list[str]:
    out = []
    for account in accounts:
        out += ["", "BANK TRANSFER DETAILS" if kind == "bank" else "JAZZCASH DETAILS"]
        for label, value in (("Bank", account.bank_name if kind == "bank" else "JazzCash"), ("Account title", account.account_title),
                             ("Account number" if kind == "bank" else "JazzCash number", account.account_number), ("IBAN", account.iban),
                             ("Amount", amount), ("Payment reference", reference)):
            if value:
                out.append(f"{label}: {value}")
        if account.qr_url:
            out.append(f"QR code: {account.qr_url}")
    return out


def _greeting(booking: Booking) -> str:
    return f"Hello {booking.customer_name}," if booking.customer_name else "Hello,"


def _manage(booking: Booking) -> str:
    """The booking's signed link (opens it directly); Find my booking when there is none."""
    return booking.view_url or f"{_site()}/find-booking"


def _fallback(booking: Booking) -> str:
    """Under every button: the way in that always works."""
    return _p(f"Link not working? Go to <a href=\"{_site()}/find-booking\" style=\"color:{BLUE};\">travelian.pk/find-booking</a> and enter "
              f"<strong>{_e(booking.reference)}</strong> with your email or phone number.", size=12, color=MUTED, margin="-10px 0 18px")


def _fallback_text(booking: Booking) -> str:
    return f"Link not working? Go to {_site()}/find-booking and enter {booking.reference} with your email or phone number."


def _whatsapp(reference: str) -> str:
    return f"{contact().whatsapp_url}?text={quote(f'Hello Travelian, I have a question about booking {reference}.')}"


# ---------- customer templates ----------

def _view(booking: Booking, *, links: tuple = ()) -> str:
    """"View booking", the primary button of a customer or agent email."""
    return _button("View booking", _manage(booking), links=links) + _fallback(booking)


def _download(booking: Booking) -> tuple[str, str | None]:
    return ("Download itinerary", booking.download_url)


def _download_text(booking: Booking) -> list[str]:
    return [f"Download itinerary: {booking.download_url}"] if booking.download_url else []


def booking_held(booking: Booking) -> Email:
    """Seats held, card payment (PayFast) still to make."""
    status = "Seats held"
    amount = money(booking.amount_minor, booking.currency)
    expires = booking.hold_expires_at
    preheader = f"Your seats on booking {booking.reference} are held" + (f" until {pkt(expires)}" if expires else "") + f". Pay {amount} to get your ticket."
    words = ("we are holding your seats. Please pay before the time below, or the seats will be released." if expires else
             "we are holding your seats. Please pay to get your ticket.")
    body = (_heading("Your seats are held")
            + _p(_e(f"{_greeting(booking)} {words}"), color=BODY, margin="0 0 20px")
            + (_deadline(expires) if expires else "")
            + _summary(booking)
            + _view(booking, links=(_download(booking),)))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"Your seats are on hold. Pay {amount} before the hold ends to get your e-ticket."]
                 + ([f"Pay before: {pkt(expires)}"] if expires else []) + [""] + _text_summary(booking)
                 + ["", f"View booking: {_manage(booking)}", *_download_text(booking), _fallback_text(booking)])
    return Email(f"Seats held: pay {amount} to confirm booking {booking.reference}", _layout(reference=booking.reference, status=status, tone="waiting",
                 preheader=preheader, body=body), text, preheader)


def book_only_held(booking: Booking) -> Email:
    """Held with Book Only: no payment taken now; Travelian's team arranges payment."""
    status = "Seats held"
    expires = booking.hold_expires_at
    preheader = f"Booking {booking.reference} is held. Our team will contact you to arrange payment."
    body = (_heading("Your seats are held")
            + _p(_e(_greeting(booking)))
            + _p("Your seats are <strong>on hold</strong>. No payment has been taken. Our team will contact you shortly to arrange "
                 "payment; your ticket is issued once the payment is received.")
            + (_deadline(expires, "Seats on hold are released by the airline at this time if payment hasn't been arranged.") if expires else "")
            + _summary(booking)
            + _steps([("We call you:", "a Travelian agent confirms the fare and the payment method with you."),
                      ("You pay:", "by bank transfer, JazzCash or card, as agreed."),
                      ("We issue your ticket:", "your e-ticket arrives by email as soon as the payment is confirmed.")])
            + _view(booking, links=(_download(booking),)))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", "Your seats are on hold. No payment has been taken. Our team will contact you to arrange payment."]
                 + ([f"Hold ends: {pkt(expires)}"] if expires else []) + [""] + _text_summary(booking)
                 + ["", f"View booking: {_manage(booking)}", *_download_text(booking), _fallback_text(booking)])
    return Email(f"Seats held for booking {booking.reference}: we'll contact you about payment", _layout(
        reference=booking.reference, status=status, tone="waiting", preheader=preheader, body=body), text, preheader)


def transfer_instructions(booking: Booking, accounts: list[Account], kind: str = "bank") -> Email:
    """Held for bank transfer (kind 'bank') or JazzCash ('jazzcash'): the account(s), QR and how the ticket is issued."""
    method = "bank transfer" if kind == "bank" else "JazzCash"
    status = "Seats held"
    amount = money(booking.amount_minor, booking.currency)
    expires = booking.hold_expires_at
    preheader = (f"Pay {amount} by {method} using reference {booking.reference}" + (f" before {pkt(expires)}" if expires else "") + ".")
    body = (_heading(f"Pay by {method} to confirm your booking")
            + _p(_e(_greeting(booking)))
            + _p(f"Your seats are <strong>on hold</strong> with {method} as your payment method. Send <strong>{_e(amount)}</strong> to the "
                 f"account below before the hold ends, then send us the payment receipt.")
            + (_deadline(expires, "Unpaid holds are released by the airline at this time. Send your receipt early so we can verify it in time.") if expires else "")
            + _accounts(accounts, booking.reference, amount, "bank" if kind == "bank" else "jazzcash")
            + _summary(booking, total_label="Amount to pay")
            + _section_title("How your ticket is issued")
            + _steps([("Send the payment:", f"{_e(amount)} by {method}, with <strong>{_e(booking.reference)}</strong> as the reference."),
                      ("Send the receipt:", f"reply to this email or WhatsApp it to <strong>{_e(contact().whatsapp)}</strong>."),
                      ("Get your e-ticket:", "once our team confirms the payment, we issue your ticket and email it to you.")])
            + _view(booking, links=(("Send receipt on WhatsApp", f"{contact().whatsapp_url}?text={quote('Payment receipt for booking ' + booking.reference)}"),
                                    _download(booking))))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"Your seats are on hold. Send {amount} by {method} before the hold ends, then send us the receipt."]
                 + ([f"Pay before: {pkt(expires)}"] if expires else [])
                 + _text_accounts(accounts, booking.reference, amount, "bank" if kind == "bank" else "jazzcash") + [""]
                 + _text_summary(booking)
                 + ["", "HOW YOUR TICKET IS ISSUED", f"1. Send {amount} by {method} with {booking.reference} as the reference.",
                    f"2. Send the receipt: reply to this email or WhatsApp {contact().whatsapp}.", "3. Once we confirm the payment, we issue and email your e-ticket.",
                    "", f"View booking: {_manage(booking)}", *_download_text(booking), _fallback_text(booking)])
    return Email(f"Pay {amount} by {method} for booking {booking.reference}", _layout(
        reference=booking.reference, status=status, tone="waiting", preheader=preheader, body=body), text, preheader)


def payment_received(booking: Booking, method: str = "card") -> Email:
    status = "Payment received"
    paid = money(booking.paid_minor if booking.paid_minor is not None else booking.amount_minor, booking.currency)
    preheader = f"We've received {paid} for booking {booking.reference}. Your ticket is being issued."
    body = (_heading("Thank you, we've received your payment")
            + _p(_e(_greeting(booking)))
            + _p(f"We've received <strong>{_e(paid)}</strong> by {_e(method)} for booking <strong>{_e(booking.reference)}</strong>. "
                 "Your ticket is being issued now; you'll get it in a separate email.")
            + _summary(booking)
            + _view(booking, links=(_download(booking),)))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"We've received {paid} by {method} for booking {booking.reference}.",
                          "Your ticket is being issued now; you'll get it in a separate email.", ""] + _text_summary(booking)
                 + ["", f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"Payment received for booking {booking.reference}", _layout(
        reference=booking.reference, status=status, tone="done", preheader=preheader, body=body), text, preheader)


def ticket_issued(booking: Booking) -> Email:
    status = "Ticket issued"
    preheader = f"Your e-ticket for booking {booking.reference} is ready" + (f": {booking.route}" if booking.route else "") + "."
    body = (_heading("Your e-ticket is ready")
            + _p(_e(_greeting(booking)))
            + _p("Your booking is confirmed and your ticket is issued. Show your ticket number and ID (passport or CNIC) at the airport.")
            + _tickets(booking.tickets)
            + _p("", margin="0 0 16px")
            + _summary(booking, total_label="Total paid")
            + _box(_section_title("Before you fly")
                   + _p("Arrive at the airport at least 2 hours before a domestic flight and 3 hours before an international one. "
                        "Names must match your ID exactly.", size=14, margin="0"))
            + _view(booking, links=(_download(booking),)))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", "Your booking is confirmed and your ticket is issued.", "", "YOUR E-TICKETS"]
                 + [f"{name}: {number}" for name, number in booking.tickets] + [""] + _text_summary(booking)
                 + ["", "Arrive 2 hours before domestic and 3 hours before international flights. Names must match your ID.",
                    f"View booking: {_manage(booking)}", *_download_text(booking), _fallback_text(booking)])
    return Email(f"Your e-ticket: booking {booking.reference}" + (f", {booking.route}" if booking.route else ""), _layout(
        reference=booking.reference, status=status, tone="done", preheader=preheader, body=body), text, preheader)


def issuance_pending(booking: Booking) -> Email:
    """Paid, the ticket isn't issued yet (taking longer than usual): reassure and set expectations."""
    status = "Paid: ticket being issued"
    preheader = f"Your payment for {booking.reference} is safe. We're issuing your ticket and will email it shortly."
    body = (_heading("We're issuing your ticket")
            + _p(_e(_greeting(booking)))
            + _p("Your payment is received and safe. Issuing your ticket is taking a little longer than usual; our team is on it and "
                 "will email your e-ticket as soon as it's ready. You don't need to do anything.")
            + _summary(booking, total_label="Total paid")
            + _p(f"If you travel within 24 hours, {_call_or_whatsapp(" us on ", bold=True)}.", size=14)
            + _view(booking))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", "Your payment is received and safe. Issuing your ticket is taking a little longer than usual;",
                          "our team will email your e-ticket as soon as it's ready. You don't need to do anything.", ""]
                 + _text_summary(booking) + ["", f"Travelling within 24 hours? {_call_or_whatsapp(" ", capital=True)}.",
                                                                        f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"We're issuing your ticket: booking {booking.reference}", _layout(
        reference=booking.reference, status=status, tone="info", preheader=preheader, body=body), text, preheader)


def paid_not_ticketed(booking: Booking) -> Email:
    """Paid, but the seats couldn't be ticketed (hold lost): the customer chooses a refund or a new booking."""
    status = "Action needed"
    paid = money(booking.paid_minor if booking.paid_minor is not None else booking.amount_minor, booking.currency)
    preheader = f"Your payment of {paid} for {booking.reference} is safe. Choose a full refund or a new booking."
    body = (_heading("We couldn't issue your ticket")
            + _p(_e(_greeting(booking)))
            + _p(f"We received your payment of <strong>{_e(paid)}</strong>, but the airline released the seats before we could issue the "
                 "ticket. We're sorry for the trouble. <strong>Your money is safe</strong>, and you can choose what happens next.")
            + _box(_section_title("Your options")
                   + _steps([("Full refund:", f"we return {_e(paid)} to the way you paid."),
                             ("New booking:", "we find you seats on the same or another flight; any fare difference is agreed with you first.")]),
                   bg=TEAL_SOFT, line="#BFE6E9")
            + _summary(booking, total_label="Total paid")
            + _p("Reply to this email or message us on WhatsApp with your choice. A Travelian agent will also call you.", size=14)
            + _view(booking, links=(("Message us on WhatsApp", f"{contact().whatsapp_url}?text={quote('Booking ' + booking.reference + ': refund or rebook')}"),)))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"We received your payment of {paid}, but the airline released the seats before we could issue the ticket.",
                          "Your money is safe. Choose what happens next:", f"1. Full refund: we return {paid} to the way you paid.",
                          "2. New booking: we find you seats; any fare difference is agreed with you first.", ""]
                 + _text_summary(booking) + ["", f"Reply to this email or WhatsApp {contact().whatsapp} with your choice.",
                                                                 f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"Booking {booking.reference}: choose a refund or a new booking", _layout(
        reference=booking.reference, status=status, tone="urgent", preheader=preheader, body=body), text, preheader)


def hold_expired(booking: Booking) -> Email:
    """An unpaid hold ended (gateway#52): the seats are released; nothing was charged; search again or ask us."""
    status = "Hold ended"
    preheader = f"The hold on booking {booking.reference} has ended and the seats are released. Nothing was charged."
    body = (_heading("Your hold has ended")
            + _p(_e(_greeting(booking)))
            + _p("The time to pay for this booking has passed, so the airline has released the seats. <strong>Nothing was charged.</strong> "
                 "Fares change often: search again for the latest price, or message us and we'll help you book.")
            + _summary(booking, total_label="Fare when held")
            + _button("Search flights again", f"{_site()}/flights-search",
                      links=(("View booking", _manage(booking)), ("Ask us on WhatsApp", _whatsapp(booking.reference)))))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", "The time to pay for this booking has passed, so the airline has released the seats.",
                          "Nothing was charged. Search again for the latest price, or message us and we'll help you book.", ""]
                 + _text_summary(booking) + ["", f"Search flights again: {_site()}/flights-search",
                                                                         f"Ask us on WhatsApp: {_whatsapp(booking.reference)}"])
    return Email(f"Booking {booking.reference}: your hold has ended", _layout(
        reference=booking.reference, status=status, tone="info", preheader=preheader, body=body), text, preheader)


def booking_cancelled(booking: Booking) -> Email:
    """Travelian cancelled the booking (e.g. at the customer's request, gateway#48). A refund, if any, is a separate message."""
    status = "Booking cancelled"
    preheader = f"Booking {booking.reference} is cancelled."
    paid = booking.paid_minor or 0
    refund_note = (f"You paid <strong>{_e(money(paid, booking.currency))}</strong>. Our team will contact you about the refund."
                   if paid else "Nothing was charged.")
    body = (_heading("Your booking is cancelled")
            + _p(_e(_greeting(booking)))
            + _p(f"Booking <strong>{_e(booking.reference)}</strong> is cancelled. {refund_note}")
            + _summary(booking)
            + _p("Didn't ask for this, or have a question? Reply to this email or message us on WhatsApp.", size=14)
            + _view(booking, links=(("Message us on WhatsApp", _whatsapp(booking.reference)),)))
    refund_text = f"You paid {money(paid, booking.currency)}. Our team will contact you about the refund." if paid else "Nothing was charged."
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"Booking {booking.reference} is cancelled. {refund_text}", ""]
                 + _text_summary(booking) + ["", "Didn't ask for this, or have a question? Reply to this email or WhatsApp us."])
    return Email(f"Booking {booking.reference} is cancelled", _layout(
        reference=booking.reference, status=status, tone="info", preheader=preheader, body=body), text, preheader)


# ---------- hotel customer templates ----------

def _hotel_rows(booking: Booking) -> list[tuple[str, str]]:
    stay = booking.hotel
    rows: list[tuple[str, str]] = [("Booking reference", booking.reference)]
    if stay is not None:
        rows.append(("Hotel", stay.hotel_name + (f", {stay.city}" if stay.city else "")))
        rows.append(("Check-in", stay.check_in))
        rows.append(("Check-out", stay.check_out))
        rows.append(("Nights", str(stay.nights)))
        if stay.room:
            rows.append(("Room", stay.room + (f" × {stay.rooms}" if stay.rooms > 1 else "")))
        if stay.board:
            rows.append(("Meals", stay.board))
    rows.append(("Guests" if len(booking.passengers) > 1 else "Guest", "\n".join(booking.passengers) or "—"))
    if booking.paid_minor is not None:
        rows.append(("Paid", money(booking.paid_minor, booking.currency)))
    if booking.card_fee_minor:
        rows.append(("Card fee paid", money(booking.card_fee_minor, booking.currency)))
    return rows


def _hotel_summary(booking: Booking, *, total_label: str = "Total") -> str:
    rows = [(label, "<br>".join(_e(part) for part in value.split("\n"))) for label, value in _hotel_rows(booking)]
    return _rows(rows, total=(total_label, _e(money(booking.amount_minor, booking.currency))), mono={"Booking reference"})


def _hotel_text_summary(booking: Booking, *, total_label: str = "Total") -> list[str]:
    return (["BOOKING SUMMARY"] + [f"{label}: {value.replace(chr(10), ', ')}" for label, value in _hotel_rows(booking)]
            + [f"{total_label}: {money(booking.amount_minor, booking.currency)}"])


def _hotel_name(booking: Booking) -> str:
    return booking.hotel.hotel_name if booking.hotel else "your hotel"


def hotel_request_received(booking: Booking) -> Email:
    """A website hotel request (card payment off): nothing is booked or charged; the team confirms the room and payment."""
    status = "Request received"
    preheader = f"We've received your request {booking.reference} for {_hotel_name(booking)}. Nothing is booked or charged yet."
    body = (_heading("We've received your hotel request")
            + _p(_e(_greeting(booking)))
            + _p(f"Thank you for choosing Travelian. We've received your request for <strong>{_e(_hotel_name(booking))}</strong>. "
                 "<strong>Nothing is booked or charged yet.</strong> Our team will check the room and contact you to confirm it and arrange payment.")
            + _hotel_summary(booking, total_label="Price quoted")
            + _view(booking))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"Thank you for choosing Travelian. We've received your request for {_hotel_name(booking)}.",
                          "Nothing is booked or charged yet. Our team will check the room and contact you to confirm it and arrange payment.", ""]
                 + _hotel_text_summary(booking, total_label="Price quoted")
                 + ["", f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"Hotel request received: {booking.reference}", _layout(
        reference=booking.reference, status=status, tone="info", preheader=preheader, body=body), text, preheader)


def hotel_payment_received(booking: Booking, method: str = "card") -> Email:
    """A website hotel booking is paid: the room is being confirmed with the hotel now."""
    status = "Payment received"
    paid = money(booking.paid_minor if booking.paid_minor is not None else booking.amount_minor, booking.currency)
    preheader = f"We've received {paid} for booking {booking.reference}. We're confirming your room now."
    body = (_heading("Thank you, we've received your payment")
            + _p(_e(_greeting(booking)))
            + _p(f"We've received <strong>{_e(paid)}</strong> by {_e(method)} for booking <strong>{_e(booking.reference)}</strong>. "
                 "We're confirming your room with the hotel now; you'll get the confirmation in a separate email.")
            + _hotel_summary(booking)
            + _view(booking))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"We've received {paid} by {method} for booking {booking.reference}.",
                          "We're confirming your room with the hotel now; you'll get the confirmation in a separate email.", ""]
                 + _hotel_text_summary(booking) + ["", f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"Payment received for booking {booking.reference}", _layout(
        reference=booking.reference, status=status, tone="done", preheader=preheader, body=body), text, preheader)


def hotel_confirmed(booking: Booking) -> Email:
    """The hotel confirmed the stay: the voucher is on the booking."""
    status = "Confirmed"
    preheader = f"Your stay at {_hotel_name(booking)} is confirmed. Booking {booking.reference}."
    body = (_heading("Your hotel booking is confirmed")
            + _p(_e(_greeting(booking)))
            + _p(f"Your room at <strong>{_e(_hotel_name(booking))}</strong> is booked. Your hotel voucher is on your booking: "
                 "show it with your ID (passport or CNIC) at check-in.")
            + _hotel_summary(booking, total_label="Total paid")
            + _view(booking))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"Your room at {_hotel_name(booking)} is booked.",
                          "Your hotel voucher is on your booking: show it with your ID (passport or CNIC) at check-in.", ""]
                 + _hotel_text_summary(booking, total_label="Total paid")
                 + ["", f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"Hotel booking confirmed: {booking.reference}, {_hotel_name(booking)}", _layout(
        reference=booking.reference, status=status, tone="done", preheader=preheader, body=body), text, preheader)


def hotel_not_confirmed(booking: Booking) -> Email:
    """Paid, but the hotel couldn't confirm the room: the team contacts the customer to rebook or refund."""
    status = "Action needed"
    paid = money(booking.paid_minor if booking.paid_minor is not None else booking.amount_minor, booking.currency)
    preheader = f"Your payment of {paid} for {booking.reference} is safe. Our team will contact you to rebook or refund."
    body = (_heading("We couldn't confirm your room")
            + _p(_e(_greeting(booking)))
            + _p(f"We received your payment of <strong>{_e(paid)}</strong>, but the hotel couldn't confirm the room. We're sorry for the "
                 "trouble. <strong>Your money is safe</strong>, and our team will contact you to rebook the stay or refund you.")
            + _hotel_summary(booking, total_label="Total paid")
            + _p("You can also reply to this email or message us on WhatsApp.", size=14)
            + _view(booking, links=(("Message us on WhatsApp", _whatsapp(booking.reference)),)))
    text = _text(status, reference=booking.reference, lines=[_greeting(booking), "", f"We received your payment of {paid}, but the hotel couldn't confirm the room.",
                          "Your money is safe. Our team will contact you to rebook the stay or refund you.", ""]
                 + _hotel_text_summary(booking, total_label="Total paid")
                 + ["", f"Reply to this email or WhatsApp {contact().whatsapp}.", f"View booking: {_manage(booking)}", _fallback_text(booking)])
    return Email(f"Booking {booking.reference}: we couldn't confirm your room", _layout(
        reference=booking.reference, status=status, tone="urgent", preheader=preheader, body=body), text, preheader)


def contact_changed(reference: str, changed: list[str]) -> Email:
    """A security notice to the OLD email after the contact details on a booking changed online (travelian#56).
    The new email and number are not shown."""
    what = " and ".join({"email": "email address", "phone": "mobile number"}[item] for item in changed if item in ("email", "phone")) or "contact details"
    status = "Contact details changed"
    preheader = f"The {what} on booking {reference} was changed."
    body = (_heading("Your contact details were changed")
            + _p(f"The {_e(what)} on booking <strong>{_e(reference)}</strong> was changed on the Travelian website. "
                 "Your booking, hold time and price are the same.")
            + _p("If you made this change, you don't need to do anything.")
            + _p("<strong>Didn't make this change?</strong> Message us on WhatsApp or reply to this email right away.", size=14)
            + _button("Message us on WhatsApp", _whatsapp(reference), TEAL))
    text = _text(status, reference=reference, lines=[
        f"The {what} on booking {reference} was changed on the Travelian website. Your booking, hold time and price are the same.", "",
        "If you made this change, you don't need to do anything.",
        "Didn't make this change? Message us on WhatsApp or reply to this email right away."])
    return Email(f"The {what} on booking {reference} was changed", _layout(
        reference=reference, status=status, tone="info", preheader=preheader, body=body), text, preheader)


def journey_reminder(reference: str, message: str) -> Email:
    """A safe journey message before the flight (System > Settings). The text is staff's own, escaped here."""
    status = "Safe journey"
    preheader = f"Your flight is coming up. Booking {reference}."
    body = _heading("Have a safe journey") + "".join(_p(_e(part).replace("\n", "<br>")) for part in message.split("\n\n") if part.strip())
    text = _text(status, reference=reference, lines=message.split("\n"))
    return Email(f"Safe journey: booking {reference}", _layout(
        reference=reference, status=status, tone="info", preheader=preheader, body=body), text, preheader)


# ---------- agency templates ----------

def agency_welcome(contact_name: str | None, agency_name: str, sign_in_email: str, products: list[str], *,
                   temporary: bool = False, password: str | None = None) -> Email:
    """travelian#413: the agency was approved. `products` are the ones it can really search and book now (its turned-on,
    Live providers); with none, nothing is promised about bookings.
    `temporary`: staff created the sign-in (travelian#426) and the temporary password is not replaced yet. `password` is
    that temporary password, only when staff chose to include it; no other password is ever included."""
    url = f"{settings.b2b_site_url.rstrip('/')}/signin"
    greeting = f"Hello {contact_name}," if contact_name else "Hello,"
    status = "Account approved"
    preheader = f"Your Travel Partner account for {agency_name} has been approved."
    if products:
        listed = products[0] if len(products) == 1 else f"{', '.join(products[:-1])} and {products[-1]}"
        access = f"You can now sign in to the Travelian partner portal and search and book {listed}."
        start = "To get started: top up your wallet, search, and book."
    else:
        access = ("You can now sign in to the Travelian partner portal. Our team is still setting up your booking access "
                  "and will tell you when searching is ready.")
        start = None
    how = f"Sign in with {sign_in_email} and the password you registered with."
    if password:
        how = (f"Sign in with {sign_in_email} and this temporary password: {password} . You will be asked to update it."
               f" It stops working after {temporary_passwords.DAYS} days if not updated.")
    elif temporary:
        how = (f"Sign in with {sign_in_email} and the temporary password Travelian gives you. You will be asked to update it."
               f" It stops working after {temporary_passwords.DAYS} days if not updated.")
    help_line = f"If you need help, WhatsApp us at {contact().whatsapp} or email {contact().email}."
    body = (_heading("Welcome to Travelian")
            + _p(_e(greeting))
            + _p(f"Good news: your Travel Partner account for <strong>{_e(agency_name)}</strong> has been approved.")
            + _p(_e(access))
            + _button("Sign in to Travelian", url)
            + _p(_e(how), size=14)
            + (_p(_e(start)) if start else "")
            + _p(_e(help_line))
            + _p("Welcome aboard,<br>Team Travelian"))
    lines = [greeting, "", preheader.replace("Your", "Good news: your", 1), "", access, "", f"Sign in: {url}", how, "",
             *([start, ""] if start else []), help_line, "", "Welcome aboard,", "Team Travelian"]
    return Email("Welcome to Travelian: your agency account is approved",
                 _layout(reference="", status=status, tone="done", preheader=preheader, body=body, audience="agency"),
                 _text(status, lines, audience="agency"), preheader)


def staff_welcome(name: str | None, role_label: str, sign_in_email: str, *, temporary: bool = False, password: str | None = None) -> Email:
    """travelian#426: a Super Admin created a Travelian team sign-in. The sign-in link is the admin address.
    `password` is the temporary password, only when the Super Admin chose to include it."""
    admin = settings.admin_site_url.rstrip("/") or _site()
    url = f"{admin}/signin"
    greeting = f"Hello {name}," if name else "Hello,"
    status = "Team account created"
    preheader = f"Your Travelian team account ({role_label}) is ready."
    access = f"A Travelian team account has been created for you with the role {role_label}."
    how = f"Sign in with {sign_in_email} and the password you chose."
    if password:
        how = (f"Sign in with {sign_in_email} and this temporary password: {password} . You will be asked to update it."
               f" It stops working after {temporary_passwords.DAYS} days if not updated.")
    elif temporary:
        how = (f"Sign in with {sign_in_email} and the temporary password your Super Admin gives you. You will be asked to update it."
               f" It stops working after {temporary_passwords.DAYS} days if not updated.")
    setup = "You will also be asked to set up an authenticator app on your phone."
    body = (_heading("Your Travelian team account")
            + _p(_e(greeting)) + _p(_e(access)) + _button("Sign in to Travelian", url)
            + _p(_e(how), size=14) + _p(_e(setup), size=14) + _p("Welcome aboard,<br>Team Travelian"))
    lines = [greeting, "", access, "", f"Sign in: {url}", how, setup, "", "Welcome aboard,", "Team Travelian"]
    return Email("Your Travelian team account", _layout(reference="", status=status, tone="done", preheader=preheader, body=body, audience="team"),
                 _text(status, lines, audience="team"), preheader)


# ---------- staff templates ----------

def test_email() -> Email:
    """System > Settings > Send test."""
    status, message = "Test email", "This is a test from System > Settings. Staff alerts arrive at this address."
    return Email("Travelian: test email", _layout(reference="", status=status, tone="info", preheader=message, body=_heading(status) + _p(message),
                                                  audience="staff"), _text(status, lines=[message], audience="staff"), message)


def _admin_link(reference: str) -> str:
    admin = settings.admin_site_url.rstrip("/")
    return f"{admin}/bookings/{reference}/payments" if admin else f"{_site()}/admin/bookings/{reference}/payments"


def _staff_rows(alert: StaffAlert, *, urgent: bool = False) -> list[tuple[str, str]]:
    """The urgent alert keeps the travel date on its own row; the normal one shows it beside the route."""
    route = [("Route", alert.route), ("Travel date", alert.travel_date)] if urgent else [
        ("Route", " · ".join(part for part in (alert.route, alert.travel_date) if part))]
    pairs = [("Amount received", alert.amount), ("PayFast transaction ID", alert.payfast_transaction_id),
             *route, ("Flight", alert.flight), ("PNR", alert.pnr),
             ("Hold status", alert.hold_status), ("Passengers" if ", " in (alert.passenger or "") else "Passenger", alert.passenger), ("Booked by", alert.booked_by),
             ("Provider", alert.provider), ("Supplier", alert.supplier), ("Reason", alert.reason)]
    return [(label, value) for label, value in pairs if value]


def _staff_detail(alert: StaffAlert, *, reference_row: bool) -> tuple[str, list[str]]:
    """The staff emails' detail list (HTML and text); the total fare is its last, larger row."""
    fields = _staff_rows(alert, urgent=reference_row)
    rows = ([("Booking reference", alert.reference)] if reference_row else []) + fields
    html = _rows([(label, _e(value)) for label, value in rows], total=("Total fare", _e(alert.fare)) if alert.fare else None,
                 mono={"Booking reference", "PNR", "PayFast transaction ID"})
    lines = [f"Booking reference: {alert.reference}", *(f"{label}: {value}" for label, value in fields)]
    if alert.fare:
        lines.append(f"Total fare: {alert.fare}")
    if alert.hold_expires_at:
        lines.append(f"Hold expires: {pkt(alert.hold_expires_at)}")
    return html, lines


def staff_alert(alert: StaffAlert) -> Email:
    """A normal staff notification (hold created, request, bank transfer hold, Book Only hold, issued...)."""
    preheader = f"{alert.title}: {alert.reference}" + (f", {alert.passenger}" if alert.passenger else "")
    heading = alert.heading or f"{alert.title}: {alert.reference}"
    detail, lines = _staff_detail(alert, reference_row=False)
    body = (_heading(heading, 26)
            + (_p(_e(alert.intro), color=BODY, margin="0 0 20px") if alert.intro else "")
            + (_deadline(alert.hold_expires_at, label="HOLD EXPIRES") if alert.hold_expires_at else "")
            + detail
            + (_box(_p(_e(alert.note), size=14, margin="0")) if alert.note else "")
            + _button("Open in admin", _admin_link(alert.reference)))
    text = _text(alert.title, lines=([alert.intro, ""] if alert.intro else []) + lines + ([""] + [alert.note] if alert.note else [])
                 + ["", f"Open in admin: {_admin_link(alert.reference)}"], audience="staff")
    return Email(f"Travelian: {alert.title}: {alert.reference}", _layout(
        reference=alert.reference, status=alert.badge or "Alert", tone="waiting" if alert.hold_expires_at else "info",
        preheader=preheader, body=body, audience="staff"), text, preheader)


def staff_red_alert(alert: StaffAlert) -> Email:
    """URGENT: a customer paid and has no ticket. Every current detail, the reason and what to do."""
    subject = alert.title if alert.title.startswith("URGENT") else f"URGENT: {alert.title}"
    preheader = f"Customer paid {alert.amount or ''} and has no ticket. Act before the hold ends.".replace("  ", " ")
    banner = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 20px;"><tr>'
              f'<td style="background:{RED};border-radius:10px;padding:16px 20px;font-family:{FONT};color:#FFFFFF;">'
              f'<p style="margin:0 0 2px;font-size:12px;letter-spacing:0.08em;font-weight:700;">URGENT</p>'
              f'<p style="margin:0;font-family:{DISPLAY};font-size:19px;font-weight:700;line-height:1.35;">Payment received, ticket NOT issued</p>'
              + (f'<p style="margin:6px 0 0;font-size:14px;">Hold ends {_e(pkt(alert.hold_expires_at))}</p>' if alert.hold_expires_at else "")
              + '</td></tr></table>')
    detail, lines = _staff_detail(alert, reference_row=True)
    body = (banner
            + detail
            + (_box(_section_title("What to do", RED_INK) + _p(_e(alert.action), size=14, margin="0"), bg=RED_SOFT, line="#F5B5B5") if alert.action
               else "")
            + _button("Open in admin", _admin_link(alert.reference), RED))
    text = _text(subject, lines=["URGENT: PAYMENT RECEIVED, TICKET NOT ISSUED", ""] + lines
                 + ([""] + ["WHAT TO DO", alert.action] if alert.action else []) + ["", f"Open in admin: {_admin_link(alert.reference)}"], audience="staff")
    return Email(subject, _layout(reference=alert.reference, status="Urgent", tone="urgent",
                                  preheader=preheader, body=body, audience="staff"), text, preheader)

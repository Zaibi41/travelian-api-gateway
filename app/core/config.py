import re
from decimal import Decimal
from pathlib import Path

from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The repo's .env, found from this file rather than the working directory, so the
# gateway reads the same settings wherever uvicorn is started from. Real environment
# variables (Lightsail) still take precedence; a missing file is ignored.
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# Exact browser origin: scheme, host, optional port. No path, no wildcard.
_ORIGIN = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$")


class Settings(BaseSettings):
    app_name: str = "Travelian API"
    api_prefix: str = "/v1"
    vendor_timeout_seconds: float = 8.0
    vendor_max_concurrency: int = 20
    enable_demo_vendor: bool = True
    dhillu_sahi_base_url: str = "https://api.dhilluandsahi.com"
    dhillu_sahi_email: str | None = None
    dhillu_sahi_password: SecretStr | None = None
    dhillu_sahi_timeout_seconds: float = 10.0
    # Sector group ids for the listing call (my_sector_id), comma-separated; one listing call per id, merged.
    # No default and no ids in code: unset or empty means the Dhillu & Sahi listing is not configured.
    dhillu_sahi_sector_group_ids: str | None = None
    # Dhillu & Sahi holds (add-booking holds seats unpaid; the supplier cancels them by itself; no cancel call).
    # Token and agent id are optional: without them the gateway logs in with the email and password and uses the
    # login's token and agent_id. When both an agent id here and the login's are present they must match.
    dhillu_sahi_token: SecretStr | None = None
    dhillu_sahi_agent_id: int | None = Field(None, gt=0)
    group_dhillu_sahi_hold_enabled: bool = True
    # Our Dhillu & Sahi hold time: hold time + this many minutes. agent-booking-detail has no expiry field (checked on
    # booking 33697, 14 Nov 2026), so this is an estimate; other suppliers keep GROUP_HOLD_MINUTES.
    dhillu_sahi_hold_default_minutes: int = Field(45, ge=1, le=1440)
    # Skypass holds: also create the booking on hold at Skypass (submit-booking), use Skypass's hold time and release
    # with cancel-booking. Off: a Skypass hold only holds seats (hold-available-seats / release-seats).
    skypass_submit_booking_enabled: bool = False
    # Al Haider (Group Ticketing): a permanent access token sent as a Bearer header (no login call).
    al_haider_base_url: str | None = None
    al_haider_access_token: SecretStr | None = None
    # Al Haider holds (create/booking): off until Al Haider confirms that an unpaid booking expires by itself.
    # agency_info comes from the token's own profile (GET /api/user), not from settings.
    group_al_haider_hold_enabled: bool = False
    # Al Ayyan (Group Ticketing): API key (X-Api-Token) and the agent login. Customers see its fares only with
    # AL_AYYAN_PUBLIC_ENABLED=true. AL_AYYAN_TEST_SYSTEM=true while AL_AYYAN_BASE_URL is Al Ayyan's test system: its seats
    # aren't real, so a hold takes no payment. Going live: the live URL, key and login, then AL_AYYAN_TEST_SYSTEM=false.
    al_ayyan_public_enabled: bool = False
    al_ayyan_test_system: bool = False
    al_ayyan_base_url: str | None = None
    al_ayyan_api_token: SecretStr | None = None
    al_ayyan_username: str | None = None
    al_ayyan_password: SecretStr | None = None
    # FSD Ameer-e-Millat (Group Ticketing): token login (POST /api/login). OFF by default: until FSD_AMEER_E_MILLAT_ENABLED=true
    # the gateway behaves as if it did not exist. Staff-only (Testing) until a Super Admin switches it to Live.
    # FSD_AMEER_E_MILLAT_BOOKING_ENABLED (also off): a staff or agency seat hold sends the supplier's create-booking (a real
    # booking; the supplier has no cancel call), and staff may send it after payment for a website request. See
    # docs/api/fsd-ameer-e-millat.md.
    fsd_ameer_e_millat_enabled: bool = False
    fsd_ameer_e_millat_booking_enabled: bool = False
    fsd_ameer_e_millat_base_url: str | None = None
    fsd_ameer_e_millat_email: str | None = None
    fsd_ameer_e_millat_password: SecretStr | None = None
    #: The supplier gives one year-long token and refuses a second login while it is valid. When set, it is used as it is and
    #: the gateway never logs in. Replace it when the supplier issues a new one.
    fsd_ameer_e_millat_token: SecretStr | None = None
    #: agency_info.agency_name sent with a booking: who is booking at the supplier.
    fsd_ameer_e_millat_agency_name: str = "Travelian"
    skypass_endpoint: str | None = None
    skypass_client_id: SecretStr | None = None
    skypass_client_secret: SecretStr | None = None
    aws_region: str | None = None
    ssm_parameter_prefix: str | None = None
    # Staff notifications (holds, booking requests). Recorded in the database always; emailed through Amazon SES when
    # NOTIFY_EMAIL_ENABLED and the server has AWS credentials. NOTIFY_EMAILS: comma-separated staff addresses.
    notify_email_enabled: bool = False
    notify_emails: str = ""
    notify_email_from: str = "Travelian <noreply@travelian.pk>"
    # A supplier or payment API that has failed every call for this many minutes is emailed to NOTIFY_EMAILS once,
    # and again when it answers. 0 turns the email off.
    supplier_failing_alert_minutes: int = 5
    # gateway#59: SNS topic ARNs (comma-separated) allowed to post SES bounces and complaints to /v1/webhooks/ses.
    # Empty (default): every message is refused.
    ses_sns_topic_arns: str = ""
    ses_region: str = "us-east-1"
    # Airlines never held automatically (D32): IATA codes, comma-separated. Read from Parameter Store
    # (<SSM_PARAMETER_PREFIX>/flights/restricted-airlines) when configured, refreshed every few minutes; else this value.
    restricted_airlines: str = ""
    # Payment methods on the public checkout. JazzCash is scaffolded only (D31) until merchant credentials exist.
    bank_transfer_enabled: bool = False
    jazzcash_enabled: bool = False
    jazzcash_merchant_id: SecretStr | None = None
    jazzcash_password: SecretStr | None = None
    jazzcash_integrity_salt: SecretStr | None = None
    jazzcash_base_url: str = "https://sandbox.jazzcash.com.pk"
    # Admin-uploaded media (D38): S3 bucket and the public base URL its objects are served from.
    assets_bucket: str | None = None
    assets_region: str = "ap-southeast-1"
    assets_public_base_url: str | None = None
    log_level: str = "INFO"
    cognito_issuer: str | None = None
    cognito_app_client_id: str | None = None
    cognito_agency_claim: str | None = None
    booking_create_groups: list[str] = []
    booking_details_groups: list[str] = []
    agency_admin_read_groups: list[str] = []
    agency_admin_write_groups: list[str] = []
    agency_admin_review_groups: list[str] = []
    integration_search_scope: str | None = None
    integration_booking_create_scope: str | None = None
    integration_booking_details_scope: str | None = None
    # Partner (machine client) search, one opt-in scope per product; empty = off (docs/api/partner-api.md).
    integration_flight_search_scope: str | None = None
    integration_hotel_search_scope: str | None = None
    # Requests per minute for each partner client, all products together. Counted in this process: the server runs
    # one Uvicorn worker (deploy/PRODUCTION_AUDIT.md); with N workers a client would get up to N times this.
    integration_rate_limit_per_minute: int = Field(20, ge=1, le=600)
    # Admin Dashboard (data: gateway `bookings` table).
    dashboard_expiring_hold_hours: int = 2
    dashboard_timezone: str = "Asia/Karachi"
    # Southair (AEROST OTA API, flights). Credentials are read only here, on the server.
    southair_base_url: str | None = None
    southair_username: str | None = None
    southair_password: SecretStr | None = None
    southair_timeout_seconds: float = Field(20.0, gt=0, le=60)
    # Hold (booking) and ticketing are separate switches, both off by default.
    southair_booking_enabled: bool = False
    southair_ticketing_enabled: bool = False
    # Kyte (gokyte.com: easyJet, Ryanair, Wizz Air, Transavia, Jet2, IndiGo, Volotea, AJet, ...). Calls only from the IP Kyte
    # whitelists (the production server). Off until KYTE_API_KEY is set (SSM flights/kyte/api-key or .env). Fares are
    # requests (staff confirm) until KYTE_BOOKING_ENABLED is wired to Kyte's booking.
    kyte_base_url: str = Field("https://api.sandbox.gokyte.com", pattern=r"^https://[^/]+$")
    kyte_api_key: SecretStr | None = None
    kyte_timeout_seconds: float = Field(25.0, gt=0, le=60)
    # Website searches include Kyte only with this on (default: back-office searches only, e.g. while on the sandbox).
    kyte_public_enabled: bool = False
    # Kyte booking. Sandbox (KYTE_BASE_URL above): test bookings for back-office staff, paid with Kyte's test cards; no real
    # seat. Live: real bookings for back-office and agency users.
    # Going live: KYTE_BASE_URL and KYTE_API_KEY from Kyte, KYTE_LIVE_BOOKING_ENABLED=true and KYTE_PAYMENT_METHOD, the method
    # Kyte set up for Travelian (agencyWallet: a wallet at the airline; agencyCash: BSP). No card is ever sent on live.
    kyte_live_booking_enabled: bool = False
    kyte_payment_method: Literal["", "agencyWallet", "agencyCash"] = ""
    kyte_booking_enabled: bool = False
    # Hitit Crane NDC 20.1 (PIA). HITIT_BASE_URL is the CraneNDCService endpoint (UAT or live, from Hitit); username and
    # password from Hitit (SSM / .env). Off until all three are set. Back-office searches only unless HITIT_PUBLIC_ENABLED.
    hitit_base_url: str | None = Field(None, pattern=r"^https://")
    hitit_username: str | None = None
    hitit_password: SecretStr | None = None
    # The AgencyID sent in each request's Party block; the username when empty.
    hitit_agency_id: str | None = None
    hitit_timeout_seconds: float = Field(30.0, gt=0, le=90)
    hitit_public_enabled: bool = False
    # SooperFare (airline aggregator: Airblue, AirSial, PIA, Fly Jinnah, ...). Calls go out from the static IP it whitelists.
    sooperfare_base_url: str | None = None
    sooperfare_username: str | None = None
    sooperfare_password: SecretStr | None = None
    sooperfare_timeout_seconds: float = Field(30.0, gt=0, le=90)
    # Hold (reservation) and ticketing (booking confirm) are separate switches, both off by default.
    sooperfare_booking_enabled: bool = False
    sooperfare_ticketing_enabled: bool = False
    # Off until the owner approves the first real confirm: POST /v1/booking/confirm issues the ticket and charges
    # Travelian's SooperFare balance. Off: only the exact request is shown (supplier-confirm with preview).
    sooperfare_confirm_enabled: bool = False
    # Raw supplier console (Super Admin): calls that change a booking at SooperFare (reservation, submit extras,
    # confirm = issue and charge, cancel, void). Off by default; reads always work.
    sooperfare_raw_write_enabled: bool = False
    # Issuing stops this many seconds before the hold's time limit.
    ticketing_deadline_margin_seconds: int = Field(120, ge=0, le=3600)
    # Flight selling price = supplier fare + percent + fixed amount per passenger (D23).
    # With both at 0 no selling price is returned and nothing can be confirmed or held.
    flight_markup_percent: Decimal = Field(Decimal("0"), ge=0, le=100)
    flight_markup_fixed_minor: int = Field(0, ge=0)
    # SooperFare's platform fee per booking (minor units), used for the search price before SooperFare quotes the real
    # fee. The fee is passed on to the customer, shared across the adults, so a booking is never sold below its cost.
    sooperfare_platform_fee_minor: int = Field(2000, ge=0)
    # Cap on a revalidated price change (selling total, minor units, increase only). Unset: no
    # cap; a changed price only needs the user's explicit acceptance (spec confirmation #18).
    flight_price_change_limit_minor: int | None = Field(None, ge=0)
    # Group Ticketing selling price = listing price + percent + fixed amount (D23).
    # Unset (or empty) counts as 0: the fare sells at the listing price per adult.
    group_ticketing_markup_percent: Decimal | None = Field(None, ge=0, le=100)
    group_ticketing_markup_fixed_minor: int | None = Field(None, ge=0)
    # Suppliers that send no currency price in this currency.
    group_ticketing_default_currency: str = Field("PKR", pattern=r"^[A-Z]{3}$")
    # Group holds: Travelian's own hold time (suppliers hold longer; this is the portal's limit).
    # Expiry = hold creation + this many minutes, kept on the booking; no supplier expiry is used.
    group_hold_minutes: int = Field(30, ge=1, le=1440)
    # The expiry job: how often it runs, and how many times a failed supplier release is retried.
    group_hold_job_interval_seconds: int = Field(30, ge=5, le=3600)
    group_hold_release_attempts: int = Field(5, ge=1, le=50)
    # RateHawk (ETG B2B API v3 + Content API v1, hotels). HTTP Basic: key id + API key, server only.
    ratehawk_endpoint: str | None = None
    ratehawk_key_id: str | None = None
    ratehawk_api_key: SecretStr | None = None
    ratehawk_timeout_seconds: float = Field(30.0, gt=0, le=120)
    # Search defaults. The sandbox rejects PKR (invalid_params, checked 17 Nov 2026), so USD.
    ratehawk_currency: str = Field("USD", pattern=r"^[A-Z]{3}$")
    ratehawk_residency: str = Field("pk", pattern=r"^[a-z]{2}$")
    ratehawk_language: str = Field("en", pattern=r"^[a-z]{2}$")
    # Calls that change supplier state (booking finish, cancel, order groups, profiles): off by default.
    ratehawk_write_enabled: bool = False
    # Hotel booking (gateway#97). The server's public IP, sent with each booking (RateHawk asks for the user's IP);
    # unset: 127.0.0.1. The email RateHawk gets when a booking has no customer email.
    ratehawk_user_ip: str | None = Field(None, max_length=45)
    ratehawk_contact_email: str | None = Field(None, max_length=254)
    # Hotelbeds (APItude Hotel Booking API 1.0 + Content API 1.0, hotels). Api-key + X-Signature (SHA-256 of key, secret and
    # the Unix time), server only. The host (test or live) comes from here: the booking API is {endpoint}/hotel-api/1.0, content
    # {endpoint}/hotel-content-api/1.0. Without all three, Hotelbeds is left out of hotel search.
    hotelbeds_endpoint: str | None = None
    hotelbeds_api_key: SecretStr | None = None
    hotelbeds_secret: SecretStr | None = None
    hotelbeds_timeout_seconds: float = Field(30.0, gt=0, le=120)
    # Hotelbeds asks for at least 60 seconds on booking confirmation.
    hotelbeds_booking_timeout_seconds: float = Field(60.0, ge=60, le=180)
    hotelbeds_language: str = Field("ENG", pattern=r"^[A-Z]{3}$")
    # sourceMarket: prices returned may only be shown in this market.
    hotelbeds_source_market: str = Field("PK", pattern=r"^[A-Z]{2}$")
    # Booking and cancelling at Hotelbeds (real stays on the live host): off by default.
    hotelbeds_write_enabled: bool = False
    # Website hotel booking with card payment: off = website hotel bookings are requests staff follow up.
    # Turn on only with RateHawk's production key (sandbox bookings are not real stays).
    public_hotel_booking_enabled: bool = False
    # Hotel selling price = supplier price + this percent. Unset (or empty) counts as 0.
    hotel_markup_percent: Decimal | None = Field(None, ge=0, le=100)
    # Exact portal origins allowed by CORS, e.g. ["http://localhost:8080"].
    cors_allowed_origins: list[str] = []
    # Public website booking (guests, no login). Off until turned on per product.
    public_group_booking_enabled: bool = False
    # PAYMENT_TEST_LISTING: a Rs 10 test fare in the website's Group Ticketing results, for a signed-in Super Admin only.
    # Booked through the normal checkout, so every payment gateway checkout offers can be tried with real money; it is a
    # payment test booking (app.db.payment_tests), never sent to a supplier. Off: nobody sees it and it can't be booked.
    payment_test_listing: bool = False
    # Website flights: off -> a request for staff (no supplier call, no payment). On -> the fare is held at the supplier
    # (SOUTHAIR_/SOOPERFARE_BOOKING_ENABLED per provider) and paid by card (PayFast, auto-issued when ticketing is on,
    # D48), bank transfer or JazzCash (staff verify and issue, D49). Restricted airlines always stay requests (D32).
    public_flight_booking_enabled: bool = False
    # A card-paid website flight still not issued (or stuck mid-issue, e.g. after a restart) this long after its last change
    # gets one automatic retry, or staff are alerted (app.services.flight_payments.recover).
    flight_issuance_stuck_minutes: int = Field(10, ge=2, le=240)
    # D39: Umrah is hidden on the website (nav, search tab, links, URLs) until this is turned on. Nothing is deleted.
    umrah_enabled: bool = False
    # Where PayFast sends the customer back (the public website) and its server notification (this gateway).
    public_site_url: str = Field("https://travelian.pk", pattern=r"^https?://[^/]+$")
    # travelian#413: where agencies sign in (the link in the agency welcome email). Never the staff address.
    b2b_site_url: str = Field("https://b2b.travelian.pk", pattern=r"^https?://[^/]+$")
    # ADMIN_SITE_URL: the Travelian team's own address (https://admin.travelian.pk), where staff pages have no "/admin".
    # Empty: staff links point at PUBLIC_SITE_URL/admin/...
    admin_site_url: str = Field("", pattern=r"^(https?://[^/]+)?$")
    public_api_url: str = Field("https://api.travelian.pk", pattern=r"^https?://[^/]+$")
    # gateway#62: the site whose /airline-logos/index.json (the website's one logo manifest) the PDF reads. Empty: public_site_url.
    airline_logos_site_url: str | None = Field(None, pattern=r"^https?://[^/]+$")
    # How long a flight search result stays valid (minutes), counted from when the results are ready (issue #395).
    # Admin, agency and website searches. A supplier's shorter fare validity wins. Hotels have their own time.
    flight_search_valid_minutes: int = Field(10, ge=2, le=60)
    # Public search answers are cached this long (seconds), so visitors don't each call the suppliers.
    public_search_cache_seconds: int = Field(120, ge=0, le=3600)
    # PayFast (Pakistan) hosted checkout. Sandbox host: https://ipguat.apps.net.pk.
    # PayFast on UAT (ipguat.apps.net.pk) is test money. Off (default): card / 1Link are not offered and nothing is issued
    # automatically. On: everything runs on UAT as on production, for end-to-end testing before production credentials.
    payfast_allow_uat: bool = False
    payfast_merchant_id: SecretStr | None = None
    payfast_secured_key: SecretStr | None = None
    payfast_merchant_name: str = "Travelian"
    payfast_base_url: str = Field("https://ipguat.apps.net.pk", pattern=r"^https://[^/]+$")
    payfast_timeout_seconds: float = Field(20, gt=0, le=60)
    # Bank Alfalah — Alfa Payment Gateway (card, Alfa Wallet or Alfalah account on APG's own page). Sandbox host: https://sandbox.bankalfalah.com,
    # production: https://payments.bankalfalah.com. On the sandbox (test money) it is offered only with ALFALAH_ALLOW_SANDBOX,
    # and a sandbox payment never starts automatic issuing (staff review it). Credentials and keys: Parameter Store.
    alfalah_allow_sandbox: bool = False
    alfalah_merchant_id: SecretStr | None = None
    alfalah_store_id: SecretStr | None = None
    alfalah_merchant_hash: SecretStr | None = None
    alfalah_merchant_username: SecretStr | None = None
    alfalah_merchant_password: SecretStr | None = None
    alfalah_key1: SecretStr | None = None
    alfalah_key2: SecretStr | None = None
    alfalah_base_url: str = Field("https://sandbox.bankalfalah.com", pattern=r"^https://[^/]+$")
    alfalah_timeout_seconds: float = Field(20, gt=0, le=60)
    # Orders still open (no result reached us) are asked about again every interval, from MIN_AGE (the customer is
    # still on APG's page) until MAX_AGE after they started; at most BATCH orders per pass.
    alfalah_recheck_interval_seconds: float = Field(300, ge=30, le=3600)
    alfalah_recheck_min_age_seconds: float = Field(600, ge=60, le=86_400)
    alfalah_recheck_max_age_seconds: float = Field(172_800, ge=3600, le=1_209_600)
    alfalah_recheck_batch: int = Field(50, ge=1, le=500)
    # travelian#383: authenticator-app sign-in. All off by default. Turn MFA_ENABLED on only after the Cognito user pool
    # allows software-token MFA (docs/api/authenticator.md), or nobody can finish setting it up. With it on, Travelian
    # staff are only asked and logged (report only); MFA_STAFF_ENFORCE=true then refuses staff without an authenticator.
    # It is optional for agency users and never asked of customers.
    mfa_enabled: bool = False
    mfa_staff_enforce: bool = False
    # Sign out of the portal after this many minutes without activity. 0 (default): never.
    session_idle_minutes: int = Field(0, ge=0, le=1440)
    # Email the agency owner for each payment from the agency wallet (needs NOTIFY_EMAIL_ENABLED).
    agency_wallet_payment_alerts: bool = False
    model_config = SettingsConfigDict(
        env_file=ENV_FILE, env_file_encoding="utf-8", extra="ignore"
    )

    @field_validator("group_ticketing_markup_percent", "group_ticketing_markup_fixed_minor", "hotel_markup_percent", mode="before")
    @classmethod
    def empty_markup_is_unset(cls, value):
        """GROUP_TICKETING_MARKUP_*= (empty, as in .env.example) means not set (markup 0)."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("cors_allowed_origins")
    @classmethod
    def exact_origins_only(cls, origins: list[str]) -> list[str]:
        for origin in origins:
            if not _ORIGIN.fullmatch(origin):
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS entries must be exact origins like "
                    "https://admin.example.com (no wildcard, path or trailing slash)."
                )
        return origins

    @field_validator("dashboard_expiring_hold_hours")
    @classmethod
    def positive_window(cls, hours: int) -> int:
        if not 1 <= hours <= 168:
            raise ValueError("DASHBOARD_EXPIRING_HOLD_HOURS must be between 1 and 168.")
        return hours


settings = Settings()

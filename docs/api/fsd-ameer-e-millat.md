# FSD Ameer-e-Millat (Group Ticketing supplier)

Source: the supplier's Postman collection, given by the owner (December 2026). It was never tested against the supplier: no
base URL or credentials were available. Everything below that says "known" is what the collection's request and example answers
show; the tests use anonymised copies of those answers with a fake transport (no test reaches the network).

Code: `app/vendors/group_ticketing/fsd_ameer_e_millat/` (`inventory.py` client and group normalisation, `booking.py`
create-booking), `app/services/group_supplier_booking.py` (the staff step). Supplier code: `fsd_ameer_e_millat`.

## Known (from the collection)

| Call | Notes |
| --- | --- |
| `POST /api/login` | Form fields `email` and `password` (the collection sends form-data). Answer `{"token": ...}`. Wrong login: HTTP 422 `{"message": "Password mismatch"}`. The written description says the field is `username`: the field name is the constant `LOGIN_EMAIL_FIELD` in `inventory.py`. |
| `GET /api/available/airlines` | `{"airlines": [{id, airline_name, short_name, logo_url}]}`. Names look like `10. SERENE AIR ISB-RUH`: the leading number and a hyphenated route are removed for display. |
| `GET /api/available/groups?type&airline_id&sector&dept_date` | All four optional. `{"groups": [{id, airline_id, dept_date, arv_date, sector, type, price ("103000", PKR), baggage ("50+7"), meal ("YES"), pnr, details: [{sr, flight_no ("ER 807"), flight_date, origin, destination, seats, dept_time, arv_time}]}]}`. |
| `GET /api/available/seats/{id}` | `{"seats": 27}`. |
| `GET /api/group/detail/{id}` | Same group plus its airline. Not used (the list already has everything we show). |
| `POST /api/create/booking` | Answer `{error, success, message, data: {id, group_id, adults, child, infant, fares, status: 0, ..., group, passengers, booking_details}}`, no expiry field. Request JSON `group_id`, `agency_info{group_id, agent_name, agency_name, email, mobile, adults, child, infant, agent_notes}`, `booking_details[{surname, given_name, title (MR, MRS, MS, CHD, INF), passport_no, dob, doe}]`. |
| `GET /api/show/booking/{id}` | The booking object (no wrapper); not found is HTTP 200 with `error: true`. Read once after a create-booking with no hold time. |
| Errors | A call without a valid token: HTTP 401 `{"error": "Unauthenticated."}`. The client logs in again once and repeats a read (never the create-booking). Rate limit header: 60 a minute. |

## How it is wired

- Inventory: one login, the airline list (kept 1 hour, for the airline name) and one groups call with no filter. Price is the
  group's one price per passenger in PKR; no child or infant price is given. Seats = the smallest `seats` of the group's flights.
  Flights that have already left (Pakistan time) are dropped. Only a plain A-B then B-A pair is marked as return: the supplier
  does not say which flights are the return.
- The supplier sends city names (`LAHORE`, `JEDDAH`), not airport codes. A name is turned into the code of the one airport
  with that city name in `app/data/airport_cities.json`; `CITY_AIRPORTS` in `inventory.py` adds its spelling `RIAYDH` and the
  cities with more than one airport or spelling (Dubai, Doha, Abu Dhabi, Madinah). Any other name is kept as sent (the group
  then matches no From/To search) and the names are logged as a warning.
- Provider status: Testing by default (Super Admin and Admin only), like Al Ayyan. A Super Admin switches it to Live in
  System > Integrations; per-agency access is the existing Agency > Access list. Customers and agencies never get the
  supplier name: `PROVIDER_NAMES` and the "no hold" reason name it only for viewers with supplier-name access. Pricing rules
  and the group markup work as for the other group suppliers.
- **Create-booking is the hold** (owner, 28 December 2026: "create booking is the hold"), with
  `FSD_AMEER_E_MILLAT_BOOKING_ENABLED` (default **off**). Off: no `GroupHoldProvider`; staff and agency holds answer "can't be held
  through Travelian yet" and everything below about holds does nothing.
  - On: a staff or agency **Hold seats** runs the usual group-hold flow (`holds.py`): passport for every traveler, our record
    first, the booking is claimed, a fresh login and live seat check, then `create/booking` **once**. It is a real booking, so the
    hold screen asks to confirm first (`hold_confirmation` on the fare).
  - Never retried. `success: false` or `error: true` (also on HTTP 200) and HTTP 400/404/409/422 mean nothing was booked. A
    timeout, server error or unreadable answer is **unknown**: the hold fails, staff are notified, and the message says to check
    with the supplier first. A second send of the same passport on the same supplier group is refused while one is running, and
    afterwards for agencies and staff without supplier-name access; staff with that access can hold again after checking.
  - `data.id` is kept as the supplier booking id and the raw answer is kept with the booking. No PNR is taken from the answer; the
    group's listing PNR stays in the booking's source (supplier-name viewers only). The cost is the listing price.
  - **Website customers stay request-only** (`REQUEST_ONLY_GROUP_VENDORS`): the booking can't be cancelled.
  - **Hold time.** The documented answers have none. The gateway reads, from the create answer and if absent from one
    `GET /api/show/booking/{id}`, the first of: `expires_at`, `expired_at`, `expire_at`, `expiry_at`, `expiry`, `expiry_time`,
    `expiry_date`, `expire_time`, `expired_time`, `hold_expires_at`, `hold_expiry`, `time_limit`, `valid_till`, `valid_until`
    (under `data`, `data.booking` or the top level). A value with no time zone is Pakistan time; it must be after the booking and
    within 30 days. **Expected (to confirm on the first real booking): `data.expires_at`.** Without one, the hold uses
    Travelian's `GROUP_HOLD_MINUTES` and supplier-name viewers read "Time not given by the supplier".
  - **No release.** The hold can't be released from Travelian. When it ends (unpaid, part-paid, or not recorded) the seats are
    not released: the booking says so to every viewer (`manual_release_notice`) and staff get one "Release by hand at the
    supplier" notification (expiry job). No customer "hold ended" email is sent for this supplier (it says seats were released).
- Staff create-booking after payment (for a website request, not sent at hold):
  `POST /v1/group-ticketing/holds/{reference}/supplier-booking` (needs the issue tickets permission and supplier-name access).
  Refused unless the flag is on, the booking is this supplier's, open, paid in full, and not already sent (a booking made at hold
  is refused here). It claims the booking first, logs in fresh, checks the live seats, sends `create/booking` once and stores the
  answer under `supplier_booking` (`state: sent`, `meaning: unknown`). A timeout or server error is `unknown` and never repeated;
  a refusal is `not_sent` and may be tried again. There is no screen button yet (see `docs/backend-todo.md` in the site repo).
- Agent fields sent: `agent_name` and `email` are the signed-in staff user's name and verified email, `agency_name` is
  `FSD_AMEER_E_MILLAT_AGENCY_NAME` (default "Travelian"), `mobile` is the customer's phone as stored. This is our reading, not
  confirmed by the supplier.

## Unknown: ask the supplier

1. Base URL (live and any test system) and credentials. Is there a sandbox?
2. Login: `email` or `username`? How long does a token last?
3. What does the booking `status` mean (the example shows `0`)? Which values exist? Is `0` "pending", "on hold" or "confirmed"?
4. Can a booking be cancelled or released, by API or by phone? Is there a refund path (the answer has `cancel_adult`, `refunded_at`,
   `canceled_at`, but no endpoint)?
5. Which field of the create-booking answer is the hold time, and in which time zone? Is a booking held until that time, or is it final? Does it expire if unpaid? Is the fare charged to our account on create?
6. Does `GET /api/available/groups` with no filter return every group? Is a sector always needed?
7. Which flights of a group are the return? Is there a child and an infant price? Do they take a seat (we count a child, not an infant)?
8. Are dates and times Pakistan time? What do `agent_name`, `agency_name`, `email`, `mobile` mean for them (the agency, or the traveler)?
9. Is `group_id` the same id as `id` in the group list? How are single-name passports and passports without expiry sent?
10. Rate limit (60 a minute in a header): is it per account?

## Switching it on

1. Ask the supplier the questions above; set `FSD_AMEER_E_MILLAT_BASE_URL`, `FSD_AMEER_E_MILLAT_EMAIL`,
   `FSD_AMEER_E_MILLAT_PASSWORD` (Parameter Store names `group-ticketing/fsd-ameer-e-millat/{base-url,email,password}`).
2. Run migration `0068_fsd_ameer_e_millat` (lets a pricing rule name the supplier; nothing else needs it).
3. Set `FSD_AMEER_E_MILLAT_ENABLED=true` and restart. It appears in System > Integrations as Testing; only Super Admin and Admin
   search it. Check the list and the seats against the supplier's own site.
4. Set `FSD_AMEER_E_MILLAT_BOOKING_ENABLED=true` only when the owner agrees: from then every staff or agency hold is a real
   booking. On the first one, check the stored answer for the hold time field. Make it Live and give agencies access when agreed.

## Year-long token

The supplier's login answers "You already have a valid token which valid for a year. Please continue using the existing token." instead of a token while one is valid. So set `FSD_AMEER_E_MILLAT_TOKEN` (Parameter Store `group-ticketing/fsd-ameer-e-millat/token`): when it is set the gateway uses it as the bearer token and never logs in (email and password are then not needed). If the supplier answers 401 the token has ended: the error is `token_expired`; ask the supplier for a new one and replace the setting. Never put the token in the repo or in chat.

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
| `POST /api/create/booking` | JSON `group_id`, `agency_info{group_id, agent_name, agency_name, email, mobile, adults, child, infant, agent_notes}`, `booking_details[{surname, given_name, title (MR, MRS, MS, CHD, INF), passport_no, dob, doe}]`. |
| `GET /api/show/booking/{id}` | Not used (see unknowns). |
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
- No hold, no cancel: there is no `GroupHoldProvider`. Staff and agency holds answer "can't be held through Travelian yet". A
  website booking for it is always a **request** (`REQUEST_ONLY_GROUP_VENDORS`), as for children and infants everywhere: nothing
  is sent to the supplier.
- Staff create-booking, after payment: `POST /v1/group-ticketing/holds/{reference}/supplier-booking` (needs the issue tickets
  permission and supplier-name access). Refused unless `FSD_AMEER_E_MILLAT_BOOKING_ENABLED`, the booking is this supplier's,
  open, paid in full, and not already sent. It claims the booking first (a second click or retry is refused), logs in fresh,
  checks the group's live seats, sends `create/booking` once and stores the answer as it came under the booking's
  `supplier_booking` (`state: sent`, `meaning: unknown`). A timeout or server error is `unknown` and is never repeated; an
  HTTP 400/404/409/422 is recorded as `not_sent` and may be tried again. There is no screen button yet (frontend not built,
  see `docs/backend-todo.md` in the site repo).
- Agent fields sent: `agent_name` and `email` are the signed-in staff user's name and verified email, `agency_name` is
  `FSD_AMEER_E_MILLAT_AGENCY_NAME` (default "Travelian"), `mobile` is the customer's phone as stored. This is our reading, not
  confirmed by the supplier.

## Unknown: ask the supplier

1. Base URL (live and any test system) and credentials. Is there a sandbox?
2. Login: `email` or `username`? How long does a token last?
3. What does the booking `status` mean (the example shows `0`)? Which values exist? Is `0` "pending", "on hold" or "confirmed"?
4. Can a booking be cancelled or released, by API or by phone? Is there a refund path (the answer has `cancel_adult`, `refunded_at`,
   `canceled_at`, but no endpoint)?
5. Is a booking held until some time, or is it final? Does it expire if unpaid? Is the fare charged to our account on create?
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
4. Only after the answers to 3 to 5: set `FSD_AMEER_E_MILLAT_BOOKING_ENABLED=true` for the staff booking step, and make it Live
   and give agencies access when the owner agrees.

## Year-long token

The supplier's login answers "You already have a valid token which valid for a year. Please continue using the existing token." instead of a token while one is valid. So set `FSD_AMEER_E_MILLAT_TOKEN` (Parameter Store `group-ticketing/fsd-ameer-e-millat/token`): when it is set the gateway uses it as the bearer token and never logs in (email and password are then not needed). If the supplier answers 401 the token has ended: the error is `token_expired`; ask the supplier for a new one and replace the setting. Never put the token in the repo or in chat.

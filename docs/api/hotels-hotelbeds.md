# Hotels: Hotelbeds

Source contract: Hotelbeds' OpenAPI files, linked from developer.hotelbeds.com (checked 8 Dec 2026):
`OpenAPI-Hotel-BookingAPI-3.0.yaml` (Booking API 1.0) and `OpenAPI-Hotel-ContentAPI-3.0.yaml` (Content API 1.0).
Code: `app/vendors/hotels/hotelbeds/`, `app/services/hotelbeds_hotels.py`, Hotelbeds branches in
`app/services/hotel_search.py` and `app/services/hotel_bookings.py`, voucher in `app/services/hotel_voucher_pdf.py`.

Hotelbeds sits next to RateHawk: one hotel search asks both, merges the hotels (cheapest first), and each booking goes
to the supplier of the chosen rate. Each can be switched off in Integrations.

## Settings

| Variable | Meaning |
| --- | --- |
| `HOTELBEDS_ENDPOINT` | Host only. Test `https://api.test.hotelbeds.com`; live: the host Hotelbeds gives with the live keys. Paths `/hotel-api/1.0` and `/hotel-content-api/1.0` are added. |
| `HOTELBEDS_API_KEY`, `HOTELBEDS_SECRET` | The hotel suite key and secret. Without endpoint, key and secret, Hotelbeds is left out of search. |
| `HOTELBEDS_TIMEOUT_SECONDS` | Search and content calls (30). |
| `HOTELBEDS_BOOKING_TIMEOUT_SECONDS` | Booking and cancel (60, Hotelbeds' minimum). |
| `HOTELBEDS_LANGUAGE` | `ENG`. |
| `HOTELBEDS_SOURCE_MARKET` | `PK`. Hotelbeds' prices may only be shown in this market. |
| `HOTELBEDS_WRITE_ENABLED` | Booking and cancelling at Hotelbeds. Off by default. On the live host these are real, charged stays. |

Going live = change endpoint, key and secret in `.env` and restart. Nothing in code depends on the host. Bookings are
marked as tests when Integrations' environment for Hotelbeds is "test" (by default: its address contains "test").

Auth: `Api-key` + `X-Signature` = SHA-256 hex of key + secret + Unix seconds, per call; `Accept-Encoding: gzip`.

## Search

1. Destination: Hotelbeds' destination list (Content API `locations/destinations`, 1000 a page), kept in memory 7
   days, matched by the city name the search resolved (RateHawk's region name, else the text typed). A RateHawk single
   hotel is not looked up at Hotelbeds.
2. The destination's hotels: Content API `hotels?destinationCode=` (1000 a page, at most 3 pages) with name, address,
   city, category, phone and photos; kept 7 days.
3. Availability: `POST /hotels` with those hotel codes (the API has no destination field; at most 2000 codes),
   one occupancy, `sourceMarket`, `language`, `filter.maxHotels` 300.
   - Rooms with different guests (e.g. 2 adults + 1 adult) leave Hotelbeds out of that search: its rates are per occupancy.
   - Kept: rates paid to Hotelbeds (not `AT_HOTEL`), not `packaging` (opaque package rates), covering all rooms and guests.
   - Price: `net` = Travelian's cost for the stay. Selling = net + `HOTEL_MARKUP_PERCENT`, never below `sellingRate`
     when `hotelMandatory`. USD is sold in Rs with the Settings rate; any other currency (e.g. EUR) is shown but can't be
     booked (needs an exchange rate for it).
   - Cancellation: `NRF` = non-refundable; first `cancellationPolicies.from` in the future = free until then (UTC);
     otherwise charges apply.
   - Photos: `https://photos.hotelbeds.com/giata/bigger/` + path (800 px), general photos first, at most 10.
4. When RateHawk is off or not connected, the Destination field's suggestions come from Hotelbeds' list (no ID; the
   search goes by the name).

## Price check and booking

- Price check: `RECHECK` rates go through `POST /checkrates` (new price and rate key, rate comments); `BOOKABLE` rates
  are quoted as searched. Rate comments (check-rate answer, else Content API `types/ratecommentdetails` with the
  check-in date) come back as `rate_comments` and are shown as "Hotel remarks" before booking (certification rule).
- Book: `POST /bookings` with `holder` (first guest of room 1), one room entry with the rate key and every guest
  (`roomId`, `AD` / `CH` + age), `clientReference` = Travelian's reference (max 20). `CONFIRMED` = confirmed; Hotelbeds'
  reference goes to `supplier_order_id`. A timeout or 5xx: "processing" with outcome unknown; Check status looks the
  booking up by Hotelbeds' reference, or in `GET /bookings` (last two days) by our clientReference.
- Staff book on Travelian's Hotelbeds account; website card bookings are booked after the verified payment, as RateHawk's.
- Voucher: Travelian's PDF from `GET /bookings/{reference}` and the content cache: hotel name, address, category, phone,
  holder, guests per room with children's ages, both references, dates, room, board, cancellation, rate comments and
  the "Payable by <Hotelbeds company> ... VAT ... Reference ..." line (certification rule).

## Super Admin

- `GET /v1/admin/suppliers/hotelbeds/status`: Hotelbeds' status call (checks host and keys).
- `POST /v1/admin/suppliers/hotelbeds/bookings/{reference}/cancel {simulate}`: `simulate: true` (default) shows the
  cancellation charge only; `false` cancels (needs `HOTELBEDS_WRITE_ENABLED`) and marks the booking cancelled.
  Certification asks for one live booking that is then cancelled (use a rate without cancellation fees).

## Not built

- Hotelbeds' daily rates, taxes payable at the hotel (`taxes` with `included: false`), promotions and offers are not shown.
- Rooms with different guests in one search, and booking modifications (`PUT /bookings`).
- The same hotel from RateHawk and Hotelbeds shows twice (no shared hotel ID).
- Evaluation keys allow 50 requests a day; a search uses 1 to 3 calls after the first (destinations and content cached).

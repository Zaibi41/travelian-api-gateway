# Ticket quotations (gateway#101)

A priced flight offer that agencies and Travelian staff share with the person who asked for a ticket price.

**Make one:** search flights as usual (`/v1/live-ticketing/flights/search`), then `POST /v1/quotations` with the `search_id` and the
selected `fare_ids` (the same ids reprice takes), an optional `customer_name`, `markup_minor` (the sender's own markup, whole quotation)
and `valid_until` (default 24 hours, at most 30 days). The fares are repriced with the supplier now, for the caller's own channel
(an agency's price, or Travelian's). Kept: the flights as shown, the fare, the markup, the valid-until time. Never kept or sent:
supplier names, supplier cost, margin, internal ids.

| Call | What |
| --- | --- |
| `POST /v1/quotations` | Make one from a search result (201). |
| `GET /v1/quotations?status=&q=&limit=&offset=` | Newest first. `status`: draft, sent, expiring, expired, accepted. `q`: customer or agency name. |
| `GET /v1/quotations/{id}` | One quotation. `can_change` says whether the caller may send, revise and accept it. |
| `POST /v1/quotations/{id}/send` | Record that it was sent. |
| `POST /v1/quotations/{id}/revise` | New markup, valid-until or customer name; `refresh_price` takes the fare's current price. Back to a draft. |
| `POST /v1/quotations/{id}/accept` | Revalidate, then accept (below). |
| `GET /v1/quotations/{id}/share` | `whatsapp_text`, `whatsapp_url` (wa.me), `pdf_url`. |
| `GET /v1/quotations/{id}/pdf` | The PDF. |
| `GET /v1/public/quotations/{token}` | What the customer sees, by the unguessable `share_token`, no sign-in. Rate limited per IP. |
| `GET /v1/public/quotations/{token}/pdf` | The same as a PDF. |

**Status:** stored as draft, sent or accepted; `expired` (valid-until passed, not accepted) and `expiring` (under 2 hours left) come from
`valid_until`. Accepted is final.

**Who sees what:** back office sees every quotation; an agency owner or staff member only their own agency's (another agency's is a 404).
Send, revise and accept need the sender's own price channel, so only the agency that made a quotation, or back office for Travelian's own,
can change it (403 otherwise).

**Accept = revalidate before converting:** the stored trip is searched again, the same flights and fare are found (flight number,
departure time, fare name) and repriced for the caller. If the fare changed the answer is 409 `price_changed` with the new fare and total,
and nothing is accepted until the request is repeated with `accept_price_change: true`. A success returns the quotation and a fresh
`search_id` + `fare_ids`: the booking is the existing hold flow (`/v1/live-ticketing/flights/reprice`, then `/bookings`) run with those.
Other refusals: `expired`, `already_accepted`, `fare_gone` (the flights or fare are not offered any more), `trip_in_the_past`,
`supplier_unavailable`.

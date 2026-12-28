# Ticket quotations (gateway#101)

A quotation is a priced flight offer, made from a flight search result, shared by WhatsApp text and PDF, revised, and turned
into a booking after the fare is revalidated. Back office sees every quotation; agency owner and staff only their own agency's.
Send, revise, accept and record-booking need the sender's own price channel (`can_change`). Module: Bookings (view to read,
edit to change). The public share routes (`/v1/public/quotations/{token}`, `/pdf`) need no sign-in.

## Becoming a booking (three steps)

1. `POST /v1/quotations/{id}/accept` `{ "accept_price_change": false }` revalidates the fare with the supplier and **saves
   nothing**. 409 `price_changed` (with `quoted_fare`, `current_fare`, `current_total`) until `accept_price_change: true` is sent.
   200 returns `{ quotation, revalidation: { search_id, fare_ids, ... } }`; hold with those ids (reprice, then booking).
2. The existing hold/booking flow creates the booking.
3. `POST /v1/quotations/{id}/booking` `{ "booking_id": "TRV-..." }` records it. Only now is the quotation `accepted`; the answer is
   the quotation with `booking_id` (the booking reference). Errors: 404 `booking_not_found` (no such booking in the caller's
   scope), 422 `booking_not_matching` (not a flight booking, other currency, made before the quotation, or not the same flights),
   409 `already_converted` (the quotation already has a booking), 409 `booking_already_linked` (the booking belongs to another
   quotation), 403 (not the sender's scope).

## Pending count

`GET /v1/quotations/summary` -> `{ "pending": n }`: quotes drafted but not sent or accepted, and still valid, in the caller's scope
(an agency's own; back office all). `0` is a real zero; an error means no data (hide the card).

## Sharing

`GET /v1/quotations/{id}/share` -> `{ whatsapp_text, whatsapp_url, page_url, pdf_url }`. `page_url` is the website's public quotation
page: `PUBLIC_SITE_URL` (an existing setting, default https://travelian.pk) + `/quotation/<share_token>`. `image_text` (sent with the
image) and the image print the same lines per flight: route, airline and flight number (when they fit one line), date, departure and
arrival time, stops and the wait there (connections only), baggage; then the price. Neither says anything about validity (issue 423).
`whatsapp_text` is the same as `image_text`: no link, ending with the sender's name (agency or Travelian);
`whatsapp_url` is the wa.me link for it; `page_url` and `pdf_url` stay as their own fields. Baggage says "hand baggage" and "checked"
only where the data says which ("7+20 kg" is "7 kg hand baggage + 20 kg checked").

## Group Ticketing fares

`POST /v1/quotations` also takes `{ group_ticket_id, adults, children, infants, customer_name, markup_minor, valid_until }` instead of
`search_id` and `fare_ids` (send one or the other). The server finds the fare in current group inventory and prices it for the caller's own
channel: each traveler type at its own selling price (an agency's price for an agency, Travelian's for back office), never a price the client
sends. 409 `not_enough_seats` when fewer seats are left; 422 `not_quotable` when a quoted type has no price; 404 `fare_gone`.
What is kept: the flights (number, airports, local times), airline name, baggage and meal, and the traveler counts. Never the supplier, supplier
PNR, cost, margin or any group/ticket id the customer could see. The view carries `product: "group"`; list, get, send, revise (also
`refresh_price`), share (the WhatsApp text adds the non-refundable group terms), PDF and the public page work as for flights.
`POST /quotations/{id}/accept` on a group quote answers 422 `group_quote_booking_not_supported`: the booking is made from Group Ticketing.

## Agency logo

When an agency made the quotation and has set a logo (Agency Profile), the public view carries `logo_url`
(`/v1/public/quotations/{token}/logo`, PNG or JPEG, no sign-in) and the PDF header prints that logo. The logo is read from the agency recorded on
the quotation, never from the request. Quotes made by Travelian, or by an agency with no (or an unreadable) logo, carry no `logo_url` and the PDF
prints Travelian's logo.

The PDF footer of an agency's quotation prints that agency's own phone, email and website (only those it has filled in; none at all prints no contact line). Quotations made by Travelian keep Travelian's footer. See agency-contacts.md.

## Manual quotations (Umrah package or flight, typed by hand)

`POST /v1/quotations/manual/preview` returns the PNG (base64), the selling price per person, cost, markup, total and
`valid_until`; it saves nothing. `POST /v1/quotations/manual` saves it; send `expected_total_minor` and the preview's
`valid_until` (409 `price_changed` when the total differs). Body: `ManualQuotationCreate` (`product` `umrah` or `flight`).

- Money is integer paisa. The sender types the cost per person (`prices[].cost_minor`); the gateway works out each selling
  price and the total (sum of count x price).
- `markup_percent` is added to each cost. `markup_minor` is for the whole quotation: spread equally over adults and children
  (not infants), each share rounded up to the paisa. Left out in a preview: the one last used for this product and scope.
- Umrah price kinds: `sharing`, `quad`, `triple`, `double` (per adult), `child`, `infant`. `count` 0 prints the rate without
  adding it. Flight kinds: `adult`, `child`, `infant`.
- A flight row whose arrival time is earlier than its departure lands the next day.
- `valid_until` defaults to 24 hours, at most 30 days. Manual quotations print it (and `refund_note`, `notes`).
- The view has `source` (`search`, `group`, `manual`), `price_lines` (no cost), `package`, and, only for a caller who can
  change it, `manual` (what was typed, with costs). The public view has no `manual` and no cost or markup.
- Revise: send `manual` to replace what was typed, or `markup_minor` to price the same costs again.
- `extra_lines`: visa lines (`country`, `visa_type`, `entries`, `processing_time`, `passengers`, `fee_minor`) and service lines
  (`name`, `quantity`, `rate_minor`). Their prices are what the customer pays: no markup is added.
- Umrah hotels take `check_in` and `check_out`; the gateway works out the nights (1 to 90).
- `discount_minor` comes off the subtotal (422 `discount_too_large` when bigger than it).
- `customer_phone` and `customer_email` print, and reach the public view, only with `show_contact`.
- `POST /v1/quotations/{id}/received` `{received_minor, show_balance}` notes what was paid (422 `received_too_large`); the
  balance prints only with `show_balance`. Nothing is posted to a ledger or wallet.
- `GET`/`PUT /v1/quotations/terms`: up to 300 characters printed at the foot of manual quotations' image and PDF. An agency
  owner sets the agency's; a Super Admin or Admin sets Travelian's.
- Accept marks it Accepted and nothing else: no supplier call, hold, booking or charge. It can't be linked to a booking.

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
page: `PUBLIC_SITE_URL` (an existing setting, default https://travelian.pk) + `/quotation/<share_token>`. The message text carries
the page link and the PDF link; `whatsapp_url` is the wa.me link for the same text; `pdf_url` stays as its own field.

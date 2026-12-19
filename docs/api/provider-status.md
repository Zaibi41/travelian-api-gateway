# Providers: Testing / Live, and Rs-only fares (frontend issue 377)

## Status

`supplier_settings.status` is `testing` or `live` (migration `0062_supplier_status`). It is separate from `environment`, which
says whether the supplier's own credentials are for its test or live system.

- Kyte, Hitit and Al Ayyan start as Testing. Every other provider, and any supplier with no stored row, is live. The built-in list
  is `DEFAULT_TESTING` in `app/services/suppliers.py`; migration 0062 also marks an existing row of those three as testing.
- Super Admin changes it with `PATCH /v1/admin/suppliers/{code}` `{"status": "testing" | "live"}` (not for payment gateways).
  `GET /v1/admin/suppliers` returns `status` on every row. The change is audited like any other supplier change
  (`supplier_changed`, before/after hold the status) and takes effect at once; the website's cached results are dropped.

## Who sees a Testing provider

`suppliers.visible_to(code, viewer)` is the one place the rule lives (reuse it for per-agency access, issue 378).

- Super Admin and Admin: searched and shown, labelled Testing.
- Plain Staff (even with "can see supplier names"), agency owner and staff, sub-agencies, customers and the website: never searched,
  never shown, never priced or held (a stale search, quote or link answers `fare_gone`).
- The marker is `testing: true`, sent only to roles that may see supplier names and only for a Testing provider: `FareView.testing`,
  `ItineraryFareView.testing`, `ProviderStatus.testing` (flights) and `GroupTicketView.testing` (group ticketing). It is left out
  for everyone else.

## Rs-only for agencies and the website

Agency, sub-agency, customer and website viewers see fares priced in PKR only (`suppliers.pkr_only`, `currency_allowed`). A fare,
itinerary or group ticket in another currency is dropped from results with no conversion; a flight or group left with none is
dropped. Hotels: after the existing USD to PKR conversion, a rate still not in PKR is hidden. The back office keeps seeing every
currency.

Also enforced where an old link or session could get around the search: flight reprice, hold and request-to-book (`fare_gone`),
group fare lookup, group quote and group hold (`fare_gone`). Hotel price check and booking already refuse non-PKR prices.

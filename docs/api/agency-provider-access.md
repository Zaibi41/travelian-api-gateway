# Which providers an agency may use (frontend issue 378)

`agency_provider_access` (migration `0065_agency_provider_access`): a row turns one provider on for one agency; no row is off.

- A new agency, a new sub-agency and a provider added later start off. A sub-agency has its own rows, not its parent's.
- The migration keeps what existing approved agencies can use today: every provider that is Live when it runs.
- `GET /v1/admin/agencies/{agency_id}/access` lists the providers (not payment gateways) with `status` and `allowed`.
  `PUT /v1/admin/agencies/{agency_id}/access/{code}` `{"allowed": true | false}` changes one. Same gate as the rest of the
  Agencies menu (Super Admin and Admin; module "view" reads, "edit" changes). Only a Live provider of an approved agency can be
  turned on. Each change is audited: `agency_provider_turned_on` / `agency_provider_turned_off` on the agency.

## Enforcement

`suppliers.visible_to(code, viewer)` covers it together with the Testing rule (issue 377), so a Testing provider stays hidden
whatever the list says. The list is read on every request. It applies to agency owners, agency staff and agency integrations:
flight search, calendar, reprice, hold and request-to-book; group inventory, search, calendar, ticket, availability, hold and
quotation; hotel search, price check and booking; quoting, revising and accepting a flight or group quotation. The back office
and the website are not limited.

Not affected: bookings and holds already made, and the read-only view of a quotation already shared with a customer.

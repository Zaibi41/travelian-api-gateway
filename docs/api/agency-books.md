# Agency back office (travelian#443, migration 0069)

Each agency's own books. Completely apart from Travelian's finance tables, dashboards, reports and audit log.

- `/v1/agency/books/*`: agency owner and staff, their own agency only (from the token). The owner may use every
  screen; staff only those the owner switched on (`PUT /v1/agency/books/staff-access/{user_id}`; default none).
  Removing Finance from an agency role in Users > Roles switches all four off.
- `/v1/admin/agencies/{agency_id}/books/*`: Super Admin, read only (owner's request, 22 Dec 2026).
- Screens: ticket sales (`sales`, `bookings` to fill from a Travelian booking), `expenses`, `accounts` + `ledger` +
  `entries` (money in / out, so the ledger also works on its own), `dues`.
- The Travelian wallet is shown as a read-only account (`travelian_wallet`), never added to the agency's own money.
- Export: `GET /v1/agency/books/export/{ticket-sales|expenses|ledger|customer-dues}.{xlsx|pdf}`; PDFs carry the
  agency's name, logo and contact details.
- Money is integer paisa; balances, totals and dues are worked out here.

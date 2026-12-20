# Agency deposits (frontend issue 381, phase 1: manual bank transfer)

An agency sends a bank-transfer receipt; Finance approves it; approval credits the agency wallet. Migration `0064_agency_deposits`.
Money is integer paisa (Rs). Wallets exist for B2B agencies only: B2C customers get 403 on every route here.

## Agency routes (agency owner and agency staff, their own agency only; the agency comes from the token)

- `GET /v1/agency/deposit-accounts` -> Travelian's active receiving accounts: `id, method, label, bank_name, account_title, account_number, iban`. No QR image, no internal field.
- `POST /v1/agency/deposits/receipt-upload` `{ content_type }` (JPG, PNG, WebP, PDF) -> one-time signed POST (10 minutes), `asset_key` under the private prefix `payment-proof/deposits/`, at most 5 MB. S3 enforces type and size; the gateway re-checks them with HeadObject when the deposit is saved.
- `POST /v1/agency/deposits` `{ account_id, amount_minor, paid_on, reference, note?, receipt_key }` -> `201 { deposit, possible_duplicates }`. Saved as `pending`; the wallet is untouched. `possible_duplicates` = the agency's own earlier deposits with the same reference (case-insensitive) or the same amount + account + date. A warning only, never a block. Errors: 422 (`unknown_account` for an inactive account, `invalid_amount`, `invalid_date` for a future date, `reference_required`, `invalid_type`, `too_large`, `not_uploaded`), 409 `receipt_used`. Staff are alerted (Notifications and email).
- `GET /v1/agency/deposits/duplicate-check?reference&amount_minor&account_id&paid_on` -> the same warning list, before saving.
- `GET /v1/agency/deposits?status&limit&offset` -> `{ items, total }`, newest first. Each item: `status` (`pending|approved|rejected`), amount, `paid_on`, reference, note, account (label, bank, title), `submitted_at`, `reviewed_at`, `rejection_reason`.
- `GET /v1/agency/deposits/{id}` and `GET /v1/agency/deposits/{id}/receipt-link` -> a signed GET link valid for 300 seconds. Another agency's deposit is 404. The receipt is never a public URL and the storage key is never returned.

## Finance routes (`require_finance`: Super Admin always; Admin and Staff only when granted the Finance action)

- `GET /v1/admin/finance/deposits?status&agency_id&account_id&date_from&date_to&q&limit&offset` -> `{ items, total, pending_count }`. Pending first (oldest waiting first), then the rest newest first. Dates filter the payment date; `q` searches the reference.
- `GET /v1/admin/finance/deposits/pending-count` -> `{ pending }`.
- `GET /v1/admin/finance/deposits/{id}` -> `{ deposit, possible_duplicates }` (duplicates across all agencies). `GET .../{id}/receipt-link` -> 5-minute signed link.
- `POST /v1/admin/finance/deposits/{id}/approve` -> credits exactly the submitted amount to the agency wallet as an entry of kind `deposit` (with the deposit's reference and account) in ONE transaction with marking the deposit approved. The row is locked (`SELECT ... FOR UPDATE`), so a second or concurrent approval gets 409 `already_reviewed`. Approval is final: a mistake is fixed with a wallet adjustment (`POST /v1/admin/finance/agency-wallets/{id}/entries`). 403 `own_deposit` when the approver is the submitter (also a database check).
- `POST /v1/admin/finance/deposits/{id}/reject` `{ reason }` -> reason required (422). The agency sees it. Also final.
- `GET /v1/admin/finance/agency-wallets` now also returns `pending_deposits` (the Wallets KPI; left out if it can't be counted).

Every submit, approve and reject writes a `finance_audit_log` row (`agency_deposit_submitted|approved|rejected`); the wallet credit also writes the existing `agency_wallet_deposit` row.

## Bank and cash book

An approved deposit counts into the balance of the account it was paid into on Accounts & Ledgers (`GET /v1/admin/finance/accounts`: `agency_deposits`, included in `current_balance`). Wallet deposits Finance records by hand are not counted there (unchanged).

## Notifications

Staff are alerted on submit (a Notifications entry of kind `agency_deposit`, plus the team email when `NOTIFY_EMAIL_ENABLED` and the System > Settings switch are on). The submitter gets a plain email on approve or reject (needs `NOTIFY_EMAIL_ENABLED`). Both use Amazon SES with the existing settings; no new setting. There is no WhatsApp or in-app agency notification yet.

## Not built

"Ask for correction", self top-up (phase 2), WhatsApp sending, the Finance menu count (the count endpoint exists), and double-entry ledger (journal) posting: the existing wallet deposit path does not post to it either.

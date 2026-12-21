# Local users and roles

PostgreSQL is now the authority for human roles. Cognito verifies signup/login identity and issues tokens; no passwords or client secrets are stored in `users`. Machine integrations remain separate.

| role_id | role | Meaning |
|---|---|---|
| 1 | customer | Default verified account, including pending applicants |
| 2 | agency_owner | Agency application approved |
| 3 | super_admin | Explicitly assigned administrator |
| 4 | staff | Travelian staff (migration 0009) |
| 5 | admin | Travelian administrator (migration 0042): sees supplier names, cost and margin; its actions (record payments, issue tickets, manage/merge people, finance) are granted per role or person with `app.cli.set_user_permission`, as for staff; its menus come from its module access; can't change Super Admin or Admin accounts |
| 6 | agency_staff | A person working for an agency (migration 0042); needs an approved agency assignment, like agency_owner |

`users` has a canonical UUID ID, unique `(cognito_issuer, cognito_sub)`, `role_id`, active flag and timestamps. `agency_cognito_assignments.user_id` is unique and references the same issuer/subject identity. Existing mappings remain unchanged. Roles are not writable through registration or profile APIs. Names are used in permission code instead of scattered numeric comparisons.

## Migration and bootstrap

This is an intentional authorization change: Cognito group membership no longer grants gateway admin permission. The old `AGENCY_ADMIN_*_GROUPS` environment settings no longer control these admin routes. In the initial three-role model, super_admin has agency read/write/review permissions; no implicit grants to customers or agency owners exist.

1. Install requirements and run `alembic upgrade head` against the approved **local** database. Expected revision: `0006_users_roles`.
2. Log in with the intended administrator's existing Cognito account and call `/v1/auth/me`. A new observed verified account gets customer role only. Save its returned `user_id`.
3. A trusted local operator explicitly grants the role:

```bash
.venv/bin/python -m app.cli.set_user_role \
  --user-id YOUR_LOCAL_USER_UUID \
  --role super_admin \
  --reason 'Initial local administrator provisioning'
```

The command changes the configured database only and writes an audit event. It does not update Cognito. It is an operator tool, not a public API: restrict database access. Never execute it on production without approval. It only accepts existing local profiles, and cannot assign agency_owner to bypass agency approval. Review who receives access before running it. There is no automatic administrator seeded from an email, a token group or an agency application.

Existing agency assignments are backfilled with UUID user profiles. Already approved applicants receive agency_owner; other applicants receive customer. No super_admin is inferred. Suspension preserves the agency_owner role but agency operations still require active agency status. Local account deactivation blocks supported human identity/agency/admin flows. Signup synchronization and full Cognito backfill remain separate work.

## Current identity and lifecycle

`GET /v1/auth/me` retains subject, issuer and client_id and adds user_id, role_id, role and agency/application status. It now requires a working migrated database; outage returns 503 rather than guessing a role. No raw groups/tokens are returned.

- Registration creates/links the customer profile and agency application atomically.
- Approval promotes customer to agency_owner in the same transaction as review/audit; existing super_admin roles are never overwritten by approval.
- Suspension/reactivation do not change the role; agency status determines availability.
- Super-admin self-review remains denied. Admins cannot use their role as an agency booking permission.
- Booking gates use local role and active approved assignment for people, while machine checks remain registry/scope based. All booking dispatch remains unconditionally blocked pending ownership/idempotency.

## Reporting

```sql
SELECT u.id, u.cognito_sub, r.name AS role
FROM users u JOIN roles r ON r.id=u.role_id;

SELECT r.name AS role, count(u.id) AS user_count
FROM roles r LEFT JOIN users u ON u.role_id=r.id
GROUP BY r.id, r.name ORDER BY r.id;
```

These counts include local profiles/backfilled assignments, not every registered Cognito account. Profiles are created when supported verified API flows observe the user; signup-event synchronization and reconciliation are needed for complete registration reporting. Pending applicants remain customers and can be counted separately by joining application records. No email, phone or password is inferred from unverified token contents.

Production still requires audited operational provisioning, restricted database permissions, signup synchronization/reconciliation and complete booking safety. No AWS changes are performed by this implementation.

## Users & Roles (migration 0042, admin menu cleanup)

**Names and emails.** After sign-in the frontend calls `POST /v1/auth/me/profile` with `{"id_token": "<Cognito ID token>"}`. The gateway verifies it (same pool keys, `aud` = this app client, `token_use` = `id`, same `sub` as the access token) and saves only `email`, `name` (or given + family name) and `cognito:username` on the user. A user's name stays empty until they sign in once after this release.

**Module access.** `role_module_access` holds, per role, a level for each admin menu module: `dashboard`, `bookings`, `customers`, `finance`, `b2b`, `pricing`, `integrations`, `users`, `reports`, `website`, `system`. Levels: `view` or `edit` (no row = no access). Super Admin is never stored or checked: it always has full access. Customers are not managed here.

- `app.core.modules.module_guard` runs on every request and checks only the admin paths listed in `PATH_MODULES` (for example `/v1/admin/finance/*` → finance). A read (GET, or a search/price-check POST) needs `view`; anything else needs `edit`. Refusal: 403 "Your role can't open Finance." / "Your role can only view Finance." It is in addition to each route's own role check, never instead of it.
- Seeded levels match what each role could open before 0042, so nothing changes until a Super Admin edits them.
- `GET /v1/auth/me` returns the caller's `modules` so the portal can show only the menus it may open (display only; the gateway decides).
- `GET /v1/admin/roles/access` lists Super Admin (locked), Admin, Staff, Agency Owner and Agency Staff with every module's level. `PUT /v1/admin/roles/{role}/access` (Super Admin only) sets every module at once (`none`, `view`, `edit`) with an optional reason; the changed modules are written to `finance_audit_log` (`role_permissions_changed`, before and after).

**User administration** (`/v1/admin/users*`): Super Admin and Admin (an Admin also needs the Users module).

- `GET /v1/admin/users?audience=staff|agency|all&q=` adds `email`, `display_name` and `agency_name`. `staff` = Super Admin, Admin, Staff; `agency` = Agency Owner, Agency Staff.
- Role change and Disable/Enable as before (one role per user; no delete, history is kept), now also written to `finance_audit_log` (`user_role_changed`, `user_disabled`, `user_enabled`). An Admin can't change a Super Admin or Admin account or grant those roles. Agency roles need an approved agency: agency users are added inside their agency.
- `POST /v1/admin/users/{id}/reset-password` `{"reason"}`: Cognito `AdminResetUserPassword` on the user's saved Cognito username; Cognito emails them a code and they choose a new password at sign-in. Audited as `user_password_reset`. 409 if the user hasn't signed in since 0042 (username unknown).

**AWS permission needed for Reset password.** The gateway uses the server's AWS credentials. Add to their IAM policy (pool from `COGNITO_ISSUER`):

```json
{
  "Effect": "Allow",
  "Action": ["cognito-idp:AdminResetUserPassword", "cognito-idp:AdminCreateUser", "cognito-idp:AdminSetUserPassword"],
  "Resource": "arn:aws:cognito-idp:<region>:<account-id>:userpool/<pool-id>"
}
```

Without it, Reset password answers 503 "Password reset isn't set up on the server yet." and nothing changes.

**Add user (invite)** (`POST /v1/admin/users/invite` `{email, name, role, agency_id?, reason}`): a verified account with this email gets the role; anyone else is created in Cognito (`AdminCreateUser`, email marked verified, Cognito emails a temporary password) and listed straight away; they choose their own password at the first sign-in. Agency roles need `agency_id` (an approved agency). Admins can't invite Super Admins or Admins. Audited as `user_invited`. Needs IAM `cognito-idp:AdminCreateUser`; without it the answer is 503 and nothing is saved.

## Agency owner sign-in (travelian#426)

- `GET /v1/admin/agencies/{agency_id}/owner-logins`: each owner, `signed_in` (null when unknown) and any open or expired temporary password.
- `POST .../owner-logins` `{include_password_in_email}` (Super Admin, Admin): creates the Agency Owner from the contact person and email, sends the welcome email and returns the temporary password **once**. Needs IAM `AdminCreateUser`. Cognito sends nothing.
- `POST .../owner-logins/{user_id}/reset-password` `{include_password_in_email}`: a new temporary password, returned once; emailed only when asked. Needs IAM `cognito-idp:AdminSetUserPassword` (503 without it, nothing changes).
- `POST .../owner-logins/{user_id}/send-details`: the link and username again, never a password.
- `GET`/`POST /v1/auth/me/password`: whether the temporary password is still to be replaced, and replace it (`current_password`, `new_password`). "Update later" on the page changes nothing here, so the person is asked at every sign-in.
- The temporary password is generated by the gateway (prefix `Trv-`), meets the pool policy and is never stored, audited or logged. It expires after 7 days: Cognito for accounts that never signed in (`TemporaryPasswordValidityDays`), the gateway (403) for those that signed in and chose "Update later".

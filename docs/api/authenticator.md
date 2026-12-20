# Authenticator-app sign-in (travelian#383)

Cognito holds the second factor. Once a user turns it on, Cognito asks for the 6-digit code at every sign-in. Nothing
is stored in the gateway database.

## Settings (.env, all off by default)

| Setting | Effect |
| --- | --- |
| `MFA_ENABLED` | `GET /v1/auth/me` returns `mfa` (`enrolled`, `required`, `enforced`); the portal shows setup, reminders and staff reset. Staff without it are logged (report only). |
| `MFA_STAFF_ENFORCE` | With `MFA_ENABLED`: Super Admin, Admin and Staff without it get 403 on every signed-in call except `/v1/auth/me` and `/v1/auth/me/profile`, and the portal shows only the setup screen. |
| `SESSION_IDLE_MINUTES` | Sign out of the portal after this idle time (done by the portal). 0 = never. |
| `AGENCY_WALLET_PAYMENT_ALERTS` | Email the agency owner for each wallet payment (needs `NOTIFY_EMAIL_ENABLED`). |

## Turning it on, in this order

1. Allow authenticator apps on the user pool (optional per user, no SMS):

       aws cognito-idp set-user-pool-mfa-config --user-pool-id <pool-id> --mfa-configuration OPTIONAL \
         --software-token-mfa-configuration Enabled=true --profile travelian-admin --region us-east-1

2. Add `cognito-idp:AdminSetUserMFAPreference` on the pool to the server's IAM policy (needed for staff reset only).
3. Set `MFA_ENABLED=true`, restart. Staff set it up from the reminder; watch the log for "report only".
4. When every staff user has it, set `MFA_STAFF_ENFORCE=true`, restart.

Do not enforce before step 1: nobody could finish setup. To go back, set the switch to false and restart.

## Lost phone

Users > Users > Reset authenticator (`POST /v1/admin/users/{id}/reset-authenticator`, a reason is required; audited as
`user_mfa_reset`). A Super Admin resets Travelian users; Super Admin or Admin reset agency users. If the only Super
Admin loses their phone, the pool owner runs:

    aws cognito-idp admin-set-user-mfa-preference --user-pool-id <pool-id> --username <username> \
      --software-token-mfa-settings Enabled=false,PreferredMfa=false

## Known limits

- No recovery codes (they need a table and an unauthenticated reset path).
- No "remember this device" and no new-device alert (both need device records).
- Cognito lets a signed-in user turn their own authenticator off through its API; the portal offers no such control,
  and enforce mode blocks staff who do.
- Wrong codes are limited and locked by Cognito itself.

"""List sign-in accounts that have no Travelian user (travelian#473). Read only: nothing is deleted.

    python -m app.cli.orphan_sign_ins

Needs IAM permission `cognito-idp:ListUsers` on the user pool in COGNITO_ISSUER. Someone who signed up on the website and
never used the account is listed too, so check each one before removing it (`aws cognito-idp admin-delete-user`).
"""

from __future__ import annotations

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text

from app.core import cognito_admin
from app.core.config import settings


def _engine():
    from app.db.agency_applications import application_engine

    return application_engine()


def _pool_accounts() -> list[dict]:
    region, pool_id = cognito_admin.pool()
    pages = cognito_admin.admin_client(region).get_paginator("list_users").paginate(UserPoolId=pool_id)
    return [account for page in pages for account in page["Users"]]


def _attribute(account: dict, name: str) -> str:
    return next((item["Value"] for item in account.get("Attributes", []) if item["Name"] == name), "")


def orphans(accounts: list[dict], subjects: set[str]) -> list[dict]:
    """The accounts whose sign-in id belongs to no Travelian user."""
    return [account for account in accounts if _attribute(account, "sub") not in subjects]


def main() -> int:
    try:
        accounts = _pool_accounts()
    except (ClientError, BotoCoreError) as exc:
        print(f"The sign-in accounts couldn't be read (is cognito-idp:ListUsers allowed?): {type(exc).__name__}")
        return 1
    with _engine().connect() as connection:
        subjects = set(connection.execute(text("SELECT cognito_sub FROM users WHERE cognito_issuer = :i"),
                                          {"i": settings.cognito_issuer}).scalars())
    found = orphans(accounts, subjects)
    for account in found:
        created = account.get("UserCreateDate")
        print("\t".join((_attribute(account, "email") or "-", account.get("Username", "-"), account.get("UserStatus", "-"),
                         created.date().isoformat() if created else "-")))
    print(f"{len(found)} of {len(accounts)} sign-in accounts have no Travelian user. Nothing was changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

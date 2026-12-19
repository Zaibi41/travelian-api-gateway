"""Emails about agency deposits (frontend issue 381): SES helpers only, NOTIFY_EMAIL_ENABLED respected."""

import asyncio
from unittest.mock import MagicMock, patch

from app.core.config import settings
from app.services import notifications


def test_nothing_is_sent_when_email_is_off():
    with patch.object(settings, "notify_email_enabled", False), patch("boto3.client") as ses:
        assert notifications._send_to_one("a@x.pk", "s", "b") is False
        ses.assert_not_called()


def test_approved_and_rejected_emails_go_to_the_submitter_only():
    client = MagicMock()
    with patch.object(settings, "notify_email_enabled", True), patch("boto3.client", return_value=client):
        assert asyncio.run(notifications.agency_deposit_reviewed(to="owner@x.pk", approved=True, amount_minor=500_000, reference="T1", reason=None))
        assert asyncio.run(notifications.agency_deposit_reviewed(to="owner@x.pk", approved=False, amount_minor=500_000, reference="T1", reason="Wrong amount"))
        assert asyncio.run(notifications.agency_deposit_reviewed(to=None, approved=True, amount_minor=1, reference="T", reason=None)) is False
    first, second = client.send_email.call_args_list
    assert first.kwargs["Destination"] == {"ToAddresses": ["owner@x.pk"]} and "approved" in first.kwargs["Message"]["Subject"]["Data"]
    assert "Wrong amount" in second.kwargs["Message"]["Body"]["Text"]["Data"] and "Rs 5,000" in second.kwargs["Message"]["Subject"]["Data"]


def test_an_email_failure_never_raises():
    with patch.object(settings, "notify_email_enabled", True), patch("boto3.client", side_effect=RuntimeError("boom")):
        assert asyncio.run(notifications.agency_deposit_reviewed(to="a@x.pk", approved=True, amount_minor=100, reference="T", reason=None)) is False

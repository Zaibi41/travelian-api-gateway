"""Ticket Sale Entry: purchased from, how the supplier was paid, group tickets, several passengers (travelian#298, migration 0053)."""

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.api.routes import finance_ops as routes
from app.api.routes.flight_operations import group_bookings_awaiting_final_pnr
from app.db import finance, finance_ops as ops, payment_accounts, supplier_ledger as ledger
from tests.database.test_finance_ops_db import FIN, RS, balance, finance_user, refused_code, sale  # noqa: F401 - fixture

NOW = datetime.now(timezone.utc)
STAFF = finance.Actor(FIN.user_id, "staff")


def group(**overrides) -> ops.SaleInput:
    values = dict(supplier_id="skypass", supplier_payment="balance", ticket_status="awaiting_final_pnr", pnr="GRP123", route="LHE-JED",
                  airline="Saudia", flight_number="sv 739", departure_at=NOW + timedelta(hours=30),
                  passengers=(ops.Passenger("Muhammad Azam", None, 60_000 * RS, 65_000 * RS), ops.Passenger("Ayesha Azam", None, 60_000 * RS, 65_000 * RS)))
    return sale(**{**values, **overrides})


def test_suppliers_by_source_type_and_new_ones_from_the_list(database):
    by_section = {}
    for s in ledger.suppliers():
        by_section.setdefault(s.section, set()).add(s.name)
    assert {"SkyPass", "Al Haider", "Dhillon", "Sahi", "Al Ayyan", "Travel Network", "Ameer e Millat"} <= by_section["group"]
    assert {"NCT", "SixSigma", "AeroGlobe"} <= by_section["b2b"] and "Sooperfare" in by_section["api"]
    added = ledger.add_supplier(FIN, name="Ali Group Tours", section="group", settlement_tag=None, low_threshold_minor=None)
    assert added.section == "group"
    assert ops.SOURCE_TYPES[added.section] == "group_supplier" and ops.SOURCE_TYPES["direct"] == "own_airline_id"


def test_hotels_are_not_a_source_and_no_supplier_is_travelian_direct(database):
    assert "purchased from" in ops.preview_sale(sale(supplier_id="ratehawk"), confirmed=True).problems[0]
    # Travelian — Direct (no platform) (travelian#252): no supplier, nothing deducted, same as the old "None".
    preview = ops.preview_sale(sale(supplier_id=None), confirmed=True)
    assert preview.problems == [] and "Travelian — Direct (no platform): no supplier balance changes." in preview.effects
    direct = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    assert direct.supplier_id is None and direct.supplier_type is None


def test_ticket_sales_filter_by_purchased_from(database):
    ledger.set_opening(FIN, "nct", 100_000 * RS, NOW - timedelta(days=1))
    direct = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    nct = ops.create_sale(FIN, sale(supplier_id="nct", supplier_payment="balance"), finance_role=True)
    assert [s.id for s in ops.list_sales(supplier=ops.NO_PLATFORM)] == [direct.id]
    assert [s.id for s in ops.list_sales(supplier="nct")] == [nct.id]
    assert {s.id for s in ops.list_sales()} >= {direct.id, nct.id}


def test_edit_and_delete_a_supplier(database):
    added = ledger.add_supplier(FIN, name="Ali Group Tours", section="group", settlement_tag=None, low_threshold_minor=None)
    edited = ledger.update_supplier(FIN, added.id, {"name": "  Ali  Tours ", "section": "b2b", "settlement_tag": "IATA"})
    assert (edited.id, edited.name, edited.section, edited.settlement_tag) == (added.id, "Ali Tours", "b2b", "IATA")
    assert refused_code(ledger.update_supplier, FIN, added.id, {"name": "NCT"}) == "duplicate_supplier"
    assert refused_code(ledger.update_supplier, FIN, added.id, {"section": "api"}) == "invalid_section"
    assert refused_code(ledger.update_supplier, FIN, "southair", {"name": "Other"}) == "api_supplier"
    assert ledger.update_supplier(FIN, "southair", {"settlement_tag": "DTS"}).settlement_tag == "DTS"
    # Deleted: off the list and Purchased from; its entries keep the name; adding the name again brings it back.
    ledger.delete_supplier(FIN, added.id)
    assert all(s.id != added.id for s in ledger.suppliers())
    entry = ops.create_sale(FIN, sale(supplier_id="aeroglobe", supplier_payment="unpaid"), finance_role=True)
    ledger.delete_supplier(FIN, "aeroglobe")
    assert all(s.id != "aeroglobe" for s in ledger.suppliers())
    assert next(s for s in ops.list_sales() if s.id == entry.id).supplier_name == "AeroGlobe"
    assert refused_code(ledger.delete_supplier, FIN, "aeroglobe") == "unknown_supplier"
    assert refused_code(ledger.delete_supplier, FIN, "southair") == "api_supplier"
    assert refused_code(ledger.update_supplier, FIN, "nct", {"name": "aeroglobe"}) == "duplicate_supplier"
    back = ledger.add_supplier(FIN, name="AeroGlobe", section="b2b", settlement_tag=None, low_threshold_minor=None)
    assert back.id == "aeroglobe" and any(s.id == "aeroglobe" for s in ledger.suppliers())


def test_several_passengers_totals_are_worked_out_by_the_gateway(database):
    entry = ops.create_sale(FIN, sale(cost_minor=1, sale_minor=1, passengers=(
        ops.Passenger("Muhammad  Azam", "2141234567890", 60_000 * RS, 62_000 * RS), ops.Passenger("Ayesha Azam", None, 50_000 * RS, 53_000 * RS))),
        finance_role=True)
    assert (entry.cost_minor, entry.sale_minor, entry.profit_minor) == (110_000 * RS, 115_000 * RS, 5_000 * RS)
    assert [(p.name, p.ticket_number) for p in entry.passengers] == [("Muhammad Azam", "2141234567890"), ("Ayesha Azam", None)]
    assert ops.preview_sale(sale(passengers=(ops.Passenger("", None, 0, 0),)), confirmed=True).problems == ["Enter each passenger's name."]


def test_own_airline_id_is_paid_from_its_balance_only(database):
    problems = ops.preview_sale(sale(supplier_payment="unpaid"), confirmed=True).problems
    assert problems == ["A ticket from your own airline ID is paid from that ID's balance."]


def test_bank_transfer_leaves_the_supplier_balance_and_comes_out_of_the_account(database):
    ledger.set_opening(FIN, "nct", 100_000 * RS, NOW - timedelta(days=1))
    bank = payment_accounts.add("bank_transfer", "Meezan Business").id
    assert set(ops.preview_sale(sale(supplier_id="nct", supplier_payment="bank_transfer"), confirmed=True).problems) == {
        "Choose the bank account the supplier was paid from.", "Enter the bank transfer's transaction reference."}
    entry = ops.create_sale(FIN, sale(supplier_id="nct", supplier_payment="bank_transfer", supplier_paid_account_id=bank,
                                      supplier_paid_reference="FT-889"), finance_role=True)
    assert entry.supplier_type == "b2b_partner" and entry.supplier_paid_account == "Meezan Business"
    assert balance("nct") == 100_000 * RS
    account = next(a for a in ops.account_balances() if a.id == bank)
    assert account.supplier_payments_minor == 60_000 * RS and account.current_minor == -60_000 * RS


def test_not_paid_yet_is_owed_until_marked_paid(database):
    ledger.set_opening(FIN, "skypass", 0, NOW - timedelta(days=1))
    bank = payment_accounts.add("bank_transfer", "UBL").id
    entry = ops.create_sale(FIN, group(supplier_payment="unpaid"), finance_role=True)
    assert balance("skypass") == 0  # nothing deducted, so the D52 block doesn't apply
    assert [(p.number, p.amount_minor) for p in ops.supplier_payables()] == [(entry.number, 120_000 * RS)]
    assert refused_code(ops.mark_supplier_paid, FIN, entry.id, account_id=bank, reference=" ") == "reference_required"
    paid = ops.mark_supplier_paid(FIN, entry.id, account_id=bank, reference="IBFT 77")
    assert (paid.supplier_payment, paid.supplier_paid_reference) == ("bank_transfer", "IBFT 77")
    assert ops.supplier_payables() == []
    assert next(a for a in ops.account_balances() if a.id == bank).current_minor == -120_000 * RS
    assert refused_code(ops.mark_supplier_paid, FIN, entry.id, account_id=bank, reference="again") == "not_unpaid"


def test_group_ticket_needs_its_flight_and_waits_for_the_final_pnr(database):
    problems = ops.preview_sale(group(airline=None, flight_number=None, departure_at=None), confirmed=True).problems
    assert problems == ["For a group ticket, enter the airline, the flight number and the departure date and time."]
    ledger.set_opening(FIN, "skypass", 200_000 * RS, NOW - timedelta(days=1))
    entry = ops.create_sale(FIN, group(), finance_role=True)
    assert entry.ticket_status == "awaiting_final_pnr" and entry.flight_number == "SV739" and entry.travel_date == entry.departure_at.astimezone(ops.PKT).date()
    assert balance("skypass") == 80_000 * RS  # awaiting final PNR: the seats are paid for

    tracked = ops.awaiting_final_pnr(NOW)
    assert [(t.number, t.supplier_name) for t in tracked] == [(entry.number, "SkyPass")]
    card = group_bookings_awaiting_final_pnr([], NOW, sales=tracked)
    assert card.items[0].booking_id == f"TSE-{entry.number}" and card.items[0].departs_soon and card.items[0].supplier_name is None
    assert group_bookings_awaiting_final_pnr([], NOW, sales=tracked, supplier_names=True).items[0].supplier_name == "SkyPass"

    assert refused_code(ops.whatsapp_message, entry.id, None) == "no_final_pnr"
    assert refused_code(ops.record_final_pnr, STAFF, entry.id, final_pnr="ABC12", tickets={}, ticket_pdf_key=None,
                        own_user_id="someone-else") == "not_found"
    assert refused_code(ops.record_final_pnr, FIN, entry.id, final_pnr="x7k9pq", tickets={}, ticket_pdf_key=None,
                        own_user_id=None) == "invalid_dates"  # it becomes Issued: Issued on is required (travelian#317)
    done = ops.record_final_pnr(FIN, entry.id, final_pnr="x7k9pq", tickets={1: "2141111111111", 2: "2142222222222"}, ticket_pdf_key=None,
                                own_user_id=None, issued_at=datetime.now(timezone.utc))
    assert (done.final_pnr, done.ticket_status) == ("X7K9PQ", "issued")
    assert [p.ticket_number for p in done.passengers] == ["2141111111111", "2142222222222"]
    assert balance("skypass") == 80_000 * RS  # becoming Issued moves no money
    assert ops.awaiting_final_pnr(NOW) == []
    text = ops.whatsapp_message(entry.id, None).text
    assert "PNR: X7K9PQ" in text and "Ayesha Azam: ticket 2142222222222" in text


def test_money_correction_keeps_the_final_pnr_and_passengers(database):
    ledger.set_opening(FIN, "skypass", 300_000 * RS, NOW - timedelta(days=1))
    entry = ops.create_sale(FIN, group(), finance_role=True)
    ops.record_final_pnr(FIN, entry.id, final_pnr="X7K9PQ", tickets={1: "2141111111111"}, ticket_pdf_key=None, own_user_id=None, issued_at=datetime.now(timezone.utc))
    cheaper = (ops.Passenger("Muhammad Azam", "2141111111111", 55_000 * RS, 65_000 * RS), ops.Passenger("Ayesha Azam", None, 60_000 * RS, 65_000 * RS))
    fixed = ops.correct_sale(FIN, entry.id, group(ticket_status="issued", passengers=cheaper), "Supplier cost was lower")
    assert fixed.id != entry.id and fixed.corrects_number == entry.number and fixed.final_pnr == "X7K9PQ"
    assert fixed.cost_minor == 115_000 * RS and balance("skypass") == 185_000 * RS


def test_on_hold_moves_nothing(database):
    ledger.set_opening(FIN, "skypass", 10 * RS, NOW - timedelta(days=1))
    ops.create_sale(FIN, group(ticket_status="on_hold", supplier_payment="unpaid"), finance_role=True)
    assert balance("skypass") == 10 * RS and ops.supplier_payables() == []


def test_existing_entries_got_one_passenger_each(database):
    connection, _, config = database
    entry = ops.create_sale(FIN, sale(), finance_role=True)
    count = connection.scalar(sa.text("SELECT COUNT(*) FROM ticket_sale_passengers WHERE sale_id = :s"), {"s": entry.id})
    assert count == 1 and entry.passengers[0].name == "Muhammad Azam"


def test_request_departure_without_time_zone_is_pakistan_time():
    body = routes.SaleRequest(channel="direct", passenger_name="A", departure_at="2026-12-20T14:30:00",
                              passengers=[{"name": "A", "cost_minor": 100, "sale_minor": 150}])
    sale_input = body.to_input()
    assert sale_input.departure_at.utcoffset() == timedelta(hours=5) and (sale_input.cost_minor, sale_input.sale_minor) == (100, 150)


@pytest.mark.parametrize("path", ["/admin/finance/ticket-sales/{sale_id}/supplier-paid", "/admin/finance/supplier-payables"])
def test_supplier_payables_are_finance_with_cost_and_margin(path):
    route = next(r for r in routes.router.routes if r.path == path)
    assert routes.require_supplier_viewer in {d.call for d in route.dependant.dependencies}


def test_a_ticket_pdf_is_attached_only_by_its_uploader_and_to_one_entry(database):
    connection, metadata, _ = database
    other = "22222222-2222-4222-8222-222222222222"
    connection.execute(metadata.tables["users"].insert().values(id=other, cognito_issuer="https://t.invalid", cognito_sub="s2"))
    ledger.set_opening(FIN, "skypass", 500_000 * RS, NOW - timedelta(days=1))
    first, second = ops.create_sale(FIN, group(), finance_role=True), ops.create_sale(FIN, group(), finance_role=True)
    key = "payment-proof/tickets/00000000-0000-4000-8000-000000000001.pdf"
    ops.record_upload(key, other)
    assert refused_code(ops.record_final_pnr, FIN, first.id, final_pnr="X7K9PQ", tickets={}, ticket_pdf_key=key,
                        own_user_id=None) == "invalid_ticket_pdf"  # someone else's upload
    mine = "payment-proof/tickets/00000000-0000-4000-8000-000000000002.pdf"
    ops.record_upload(mine, FIN.user_id)
    assert ops.record_final_pnr(FIN, first.id, final_pnr="X7K9PQ", tickets={}, ticket_pdf_key=mine, own_user_id=None, issued_at=datetime.now(timezone.utc)).has_ticket_pdf
    assert ops.record_final_pnr(FIN, first.id, final_pnr="X7K9PQ", tickets={}, ticket_pdf_key=mine, own_user_id=None, issued_at=datetime.now(timezone.utc)).has_ticket_pdf
    assert refused_code(ops.record_final_pnr, FIN, second.id, final_pnr="A1B2C3", tickets={}, ticket_pdf_key=mine,
                        own_user_id=None) == "invalid_ticket_pdf"  # already another entry's
    unknown = "payment-proof/tickets/00000000-0000-4000-8000-000000000003.pdf"
    assert refused_code(ops.record_final_pnr, FIN, second.id, final_pnr="A1B2C3", tickets={}, ticket_pdf_key=unknown,
                        own_user_id=None) == "invalid_ticket_pdf"  # never signed


def test_staff_without_finance_see_only_their_own_entries_on_the_dashboard(database):
    ledger.set_opening(FIN, "skypass", 500_000 * RS, NOW - timedelta(days=1))
    entry = ops.create_sale(FIN, group(), finance_role=True)
    assert [t.number for t in ops.awaiting_final_pnr(NOW)] == [entry.number]
    assert [t.number for t in ops.awaiting_final_pnr(NOW, FIN.user_id)] == [entry.number]
    assert ops.awaiting_final_pnr(NOW, "22222222-2222-4222-8222-222222222222") == []

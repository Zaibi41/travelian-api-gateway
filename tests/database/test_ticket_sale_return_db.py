"""travelian#565: return tickets on Ticket Sale Entry, for Travelian's sales and an agency's own."""

from datetime import date, datetime, timedelta, timezone

from app.db import agency_books as books
from app.db import finance_ops as ops
from tests.database.test_agency_books_db import ACTOR, refused, sale as agency_sale, two  # noqa: F401 - fixture
from tests.database.test_finance_ops_db import FIN, finance_user, sale  # noqa: F401 - fixture
from tests.database.test_ticket_sale_purchase_db import group

PKT = ops.PKT
OUT = datetime(2027, 3, 1, 10, 0, tzinfo=PKT)


def problems(entry) -> list[str]:
    return ops.preview_sale(entry, confirmed=True).problems


def test_a_return_sale_is_one_entry_with_its_amounts_counted_once(database):
    plain = ops.create_sale(FIN, sale(travel_date=date(2027, 3, 1)), finance_role=True)
    both = ops.create_sale(FIN, sale(travel_date=date(2027, 3, 1), trip_type="return", return_date=date(2027, 3, 15)), finance_role=True)
    assert (plain.trip_type, both.trip_type, both.return_date) == ("one_way", "return", date(2027, 3, 15))
    assert (both.cost_minor, both.sale_minor, both.profit_minor) == (plain.cost_minor, plain.sale_minor, plain.profit_minor)


def test_the_return_date_is_needed_and_cannot_be_before_the_way_out(database):
    assert "Enter the return date, or choose One-way." in problems(sale(trip_type="return"))
    early = sale(travel_date=date(2027, 3, 10), trip_type="return", return_date=date(2027, 3, 9))
    assert "The return date is before the travel date. Choose a return date on or after it." in problems(early)
    assert not problems(sale(travel_date=date(2027, 3, 10), trip_type="return", return_date=date(2027, 3, 10)))


def test_one_way_clears_the_way_back():
    entry = sale(trip_type="one_way", return_date=date(2027, 3, 15), return_flight_number="SV738", return_departure_at=OUT)
    assert (entry.return_date, entry.return_flight_number, entry.return_departure_at) == (None, None, None)


def test_a_return_group_ticket_needs_its_return_flight_and_stays_on_the_tracker(database):
    missing = group(trip_type="return", departure_at=OUT)
    assert "For a return group ticket, enter the return flight number and the return departure date and time." in problems(missing)
    early = group(trip_type="return", departure_at=OUT, return_flight_number="SV738", return_departure_at=OUT - timedelta(hours=1))
    assert "The return flight leaves before the outbound one. Check the return departure date and time." in problems(early)
    saved = ops.create_sale(FIN, group(trip_type="return", departure_at=OUT, return_flight_number="sv 738",
                                       return_departure_at=OUT + timedelta(days=14)), finance_role=True)
    assert (saved.return_flight_number, saved.return_date) == ("SV738", date(2027, 3, 15))
    [waiting] = [w for w in ops.awaiting_final_pnr(datetime.now(timezone.utc)) if w.number == saved.number]
    assert (waiting.return_flight_number, waiting.return_departure_at) == ("SV738", saved.return_departure_at)


def test_an_edit_keeps_the_return_and_can_drop_it(database):
    first = ops.create_sale(FIN, sale(travel_date=date(2027, 3, 1), trip_type="return", return_date=date(2027, 3, 15)), finance_role=True)
    ops.correct_sale(FIN, first.id, sale(travel_date=date(2027, 3, 1), trip_type="one_way"), "Only one way was bought")
    with ops.agencies.application_engine().begin() as connection:
        after = ops._read_sale(connection, first.id)
    assert (after.trip_type, after.return_date, after.sale_minor) == ("one_way", None, first.sale_minor)


def test_an_agencys_own_return_sale(two):
    agency = two[0]

    def add(**changes):
        return books.add_sale(agency, ACTOR, agency_sale(**changes), booking_reference=None, received_minor=0, account_id=None)

    out, back = date.today() + timedelta(days=5), date.today() + timedelta(days=15)
    saved = books.sale(agency, add(travel_date=out, trip_type="return", return_date=back))
    assert (saved["trip_type"], saved["return_date"]) == ("return", back)
    assert books.sale(agency, add(trip_type="one_way", return_date=back))["return_date"] is None
    assert refused(add, trip_type="return") == "return_date_required"
    assert refused(add, travel_date=back, trip_type="return", return_date=out) == "return_before_travel"

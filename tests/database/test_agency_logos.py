import io

import pytest
import sqlalchemy as sa
from PIL import Image

from app.db import agency_logos


def png(color):
    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), color).save(buffer, "PNG")
    return buffer.getvalue()


def test_one_logo_per_agency_replaced_and_removed(database):
    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES ('ag-l1', 'L1'), ('ag-l2', 'L2')"))
    assert agency_logos.get("ag-l1") is None
    agency_logos.put("ag-l1", png((1, 2, 3)), "u1")
    agency_logos.put("ag-l1", png((9, 9, 9)), "u1")
    agency_logos.put("ag-l2", png((5, 5, 5)), "u2")
    assert agency_logos.get("ag-l1") == ("image/png", png((9, 9, 9)))
    assert agency_logos.get("ag-l2")[1] == png((5, 5, 5))
    agency_logos.delete("ag-l1")
    assert agency_logos.get("ag-l1") is None and agency_logos.get("ag-l2") is not None
    with pytest.raises(agency_logos.LogoRefused):
        agency_logos.put("ag-l2", b"GIF89a", "u2")

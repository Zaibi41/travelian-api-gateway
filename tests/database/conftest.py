import os
import threading
import uuid
from contextlib import contextmanager

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config


@pytest.fixture(scope="session")
def migrated_schema():
    """One schema migrated to head for the whole run (each pytest process has its own), dropped at the end.
    Running every migration for every test was most of the suite's time."""
    url = os.environ.get("TRAVELIAN_TEST_DATABASE_URL")
    if not url:
        pytest.skip(
            "Set TRAVELIAN_TEST_DATABASE_URL to a disposable PostgreSQL database"
        )
    engine = sa.create_engine(url)
    schema = "test_agency_" + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        metadata = sa.MetaData()
        metadata.reflect(connection)
    try:
        yield engine, schema, metadata
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


@pytest.fixture
def database(monkeypatch, migrated_schema):
    engine, schema, metadata = migrated_schema
    with engine.connect() as connection:
        # Everything a test does, schema changes included, is rolled back.
        transaction = connection.begin()
        connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
        config = Config("alembic.ini")
        config.attributes["connection"] = connection

        from app.db import agencies

        # One connection for the whole test: background writes (supplier health after a search or payment) run in
        # worker threads, so each use waits its turn instead of colliding with the test's own queries.
        turn = threading.RLock()

        class Engine:
            @contextmanager
            def begin(self):
                with turn, connection.begin_nested():
                    yield connection

        monkeypatch.setattr(agencies, "application_engine", lambda: Engine())
        try:
            yield connection, metadata, config
        finally:
            transaction.rollback()

import os
import pathlib

import pytest

from webapp.pool import ConnectionPool
from webapp.sessions import SessionStore

PG_ENV = "TEST_DATABASE_URL"


@pytest.fixture(scope="session")
def dsn():
    value = os.environ.get(PG_ENV)
    if not value:
        pytest.skip(
            f"{PG_ENV} not set; run scripts/run_tests.sh for an embedded database"
        )
    from webapp.__main__ import seed

    seed(value)
    return value


@pytest.fixture()
def pool(dsn):
    p = ConnectionPool(dsn)
    yield p
    for slot in p.slots.values():
        if slot.conn is not None:
            slot.conn.close()


@pytest.fixture()
def app(dsn):
    from webapp.app import create_app

    return create_app(dsn)


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def store():
    return SessionStore()


@pytest.fixture()
def project_root():
    return pathlib.Path(__file__).resolve().parents[1]

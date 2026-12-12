import os

import psycopg2
import pytest

DSN = os.environ.get("TEST_DSN", "host=127.0.0.1 port=5460 dbname=shop user=advisor password=advisor")


@pytest.fixture(scope="session")
def dsn():
    try:
        psycopg2.connect(DSN, connect_timeout=3).close()
    except psycopg2.OperationalError:
        pytest.skip("demo database not running (docker compose -f demo/docker-compose.yml up -d --wait)")
    return DSN

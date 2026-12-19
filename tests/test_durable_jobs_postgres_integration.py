"""PostgreSQL regression: nullable claim parameter must be cast.

The background worker polls ``claim_next(worker_id, operation=None)``.
psycopg sends ``None`` with an unknown type, so a bare ``$1 IS NULL``
raises ``IndeterminateDatatype: could not determine data type of $1``
and no job is ever claimed. The claim query therefore casts the
parameter (``?::text IS NULL``); this test proves the cast form works
against a real PostgreSQL server.
"""

import os

import pytest

pytestmark = pytest.mark.postgres_integration


def test_nullable_text_parameter_cast_on_postgres():
    url = os.getenv("OAE_POSTGRES_TEST_URL", "").strip()
    if not url:
        pytest.skip("Set OAE_POSTGRES_TEST_URL to run PostgreSQL integration tests.")
    import psycopg

    with psycopg.connect(url) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT %s::text IS NULL, %s::text = %s::text", (None, "prompt_mission", "prompt_mission"))
            assert cursor.fetchone() == (True, True)
            cursor.execute("SELECT NOT %s::boolean, %s::int * interval '1 second'", (False, 30))
            row = cursor.fetchone()
            assert row[0] is True
            assert row[1].total_seconds() == 30

"""A write the database refuses after every check passed answers 409 or 422, never a 500."""

import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DataError, IntegrityError

from app.errors import register_error_handlers

pytestmark = pytest.mark.anyio

SECRET = "a note nobody should read in the logs"


class UniqueViolation(Exception):
    diag = SimpleNamespace(constraint_name="pk_session")


class NumericValueOutOfRange(Exception):
    diag = SimpleNamespace(constraint_name=None)


def app_raising(error: Exception) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)

    @app.put("/thing")
    async def thing() -> None:
        raise error

    return app


async def answer_to(error: Exception):
    transport = ASGITransport(app=app_raising(error))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.put("/thing")


async def test_a_lost_race_answers_409_and_logs_only_the_constraint(caplog):
    error = IntegrityError("INSERT INTO session", {"note": SECRET}, UniqueViolation(SECRET))

    with caplog.at_level(logging.WARNING, logger="app.errors"):
        response = await answer_to(error)

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "conflict"
    assert SECRET not in response.text
    assert "pk_session" in caplog.text
    assert SECRET not in caplog.text


async def test_a_value_the_database_cannot_store_answers_422(caplog):
    error = DataError("INSERT INTO strength_set", {"reps": SECRET}, NumericValueOutOfRange(SECRET))

    with caplog.at_level(logging.WARNING, logger="app.errors"):
        response = await answer_to(error)

    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    assert SECRET not in response.text
    assert "NumericValueOutOfRange" in caplog.text
    assert SECRET not in caplog.text

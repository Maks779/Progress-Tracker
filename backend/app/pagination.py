import base64
import binascii
import json
from typing import Annotated, Any

from fastapi import Query
from pydantic import BaseModel, ValidationError

from app.errors import field_error

Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[
    str | None,
    Query(max_length=200, description="`next_cursor` from the previous page, as it came."),
]


def encode_cursor(values: dict[str, Any]) -> str:
    raw = json.dumps(values, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor[T: BaseModel](cursor: str, shape: type[T]) -> T:
    """Read a cursor this API wrote. Anything else (edited, made up) is a 422, never a 500."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        return shape.model_validate_json(raw)
    except (binascii.Error, ValidationError, ValueError, RecursionError) as error:
        raise field_error("cursor", "invalid", "The cursor is not valid.") from error

"""Errors raised by the SDK. Messages exclude credentials and response bodies."""

from __future__ import annotations

from typing import TypeVar, cast

import httpx
from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


class CloudPrintError(Exception):
    """Base class for failures communicating with CloudPrint."""


class TransportError(CloudPrintError):
    """No usable response. A write may already have taken effect."""


class SigningError(CloudPrintError):
    """An external signer failed before the request was sent."""


class InvalidResponse(CloudPrintError):
    """CloudPrint returned a successful response that violates the API contract."""


class APIError(CloudPrintError):
    """An HTTP error. Access the server's diagnostic fields explicitly."""

    def __init__(self, response: httpx.Response) -> None:
        self.status_code: int = response.status_code
        self.request_id: str | None = response.headers.get("X-Request-Id")
        self.retry_after: str | None = response.headers.get("Retry-After")
        try:
            value: object = response.json()
        except (ValueError, RecursionError):
            value = None
        data: dict[str, object] = cast(dict[str, object], value) if isinstance(value, dict) else {}

        def string(key: str) -> str | None:
            field = data.get(key)
            return field if isinstance(field, str) else None

        self.error: str | None = string("error")
        self.error_code: str | None = string("error_code")
        self.description: str | None = string("error_description") or string("message")
        self.hint: str | None = string("hint")
        self.details: object = data.get("details")
        super().__init__(f"CloudPrint returned HTTP {self.status_code}.")


def decode(response: httpx.Response, model: type[T]) -> T:
    if not response.is_success:
        raise APIError(response)
    try:
        return model.model_validate_json(response.content)
    except ValidationError as exc:
        # Never chain a validation error that can retain an access token or setup URL.
        location = exc.errors(include_input=False, include_context=False)[0]["loc"]
        field = ".".join(map(str, location)) or "body"
    raise InvalidResponse(f"Invalid {model.__name__} response at {field}.")

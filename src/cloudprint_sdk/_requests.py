from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Annotated, get_args
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from .errors import InvalidResponse
from .models import (
    UUID_PATTERN,
    ColorMode,
    DuplexMode,
    Intent,
    Orientation,
    Permission,
    RawLanguage,
    ScaleMode,
)

API_URL = "https://public-api.cloudprint.me"
ACCOUNT_URL = "https://my.cloudprint.me"
PARTNER = "/partner-api/v1"
ACCOUNTS = PARTNER + "/accounts"
JOBS = "/api/v1/print-jobs"
Dimension = Annotated[float, Field(ge=1, le=2000)]
Offset = Annotated[float, Field(ge=-2000, le=2000)]
Margin = Annotated[float, Field(ge=0, le=2000)]


@with_config(ConfigDict(strict=True, extra="forbid", allow_inf_nan=False))
class PrintOptions(TypedDict, total=False):
    """Optional keyword arguments shared by each print submission method."""

    copies: Annotated[int, Field(ge=1, le=99)]
    intent: Intent
    color_mode: ColorMode
    duplex_mode: DuplexMode
    media_width_mm: Dimension
    media_height_mm: Dimension
    dpi: Annotated[int, Field(ge=72, le=2400)]
    scale_mode: ScaleMode
    orientation: Orientation
    offset_x_mm: Offset
    offset_y_mm: Offset
    margin_top_mm: Margin
    margin_right_mm: Margin
    margin_bottom_mm: Margin
    margin_left_mm: Margin


_print_options = TypeAdapter(PrintOptions)


def print_body(printer_id: str, options: PrintOptions) -> dict[str, object]:
    printer_id = canonical_id(printer_id)
    try:
        valid = _print_options.validate_python(options)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_context=False)[0]
        field = error["loc"][0]
        if field in PrintOptions.__annotations__:
            message = f"Invalid {field}. {error['msg']}"
        else:
            message = "Unknown print option."
    else:
        if ("media_width_mm" in valid) != ("media_height_mm" in valid):
            raise ValueError("Specify both media width and height.")
        return {"printer_id": printer_id, **valid}
    raise ValueError(message)


def document_fields(language: RawLanguage | None) -> dict[str, str]:
    if language is None:
        return {"document_format": "pdf"}
    if language not in get_args(RawLanguage):
        raise ValueError("Unsupported RAW printer language.")
    return {"document_format": "raw", "document_raw_language": language}


def segment(value: str) -> str:
    if not value.strip() or value in {".", ".."} or re.search(r"[/\\\x00-\x1f\x7f]", value):
        raise ValueError("Expected a single, non-empty resource identifier.")
    return quote(value, safe="")


def check_resource(expected: str, actual: str) -> None:
    if expected.lower() != actual.lower():
        raise InvalidResponse("The response identifies a different CloudPrint resource.")


def check_customer(expected: str, actual: str) -> None:
    # ExternalCustomerReference applies PHP trim() and preserves case.
    if expected.strip(" \t\n\r\0\v") != actual:
        raise InvalidResponse("The Managed Account belongs to a different customer.")


def origin(url: str) -> str:
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", url) or urlsplit(url).port == 0:
        raise ValueError("Use an HTTPS origin without a path or trailing slash.")
    return url


def headers(request_id: str | None) -> dict[str, str]:
    values = {"Accept": "application/json", "User-Agent": "cloudprint-sdk-python"}
    if request_id is not None:
        if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", request_id):
            raise ValueError("Invalid request ID.")
        values["X-Request-Id"] = request_id
    return values


def idempotency(key: str, maximum: int) -> dict[str, str]:
    if not key or len(key) > maximum or not re.fullmatch(r"[!-~]+", key):
        raise ValueError(f"Idempotency key must be 1 to {maximum} visible ASCII characters.")
    return {"Idempotency-Key": key}


def normalize_permissions(values: Iterable[Permission]) -> list[Permission]:
    requested = list(values)
    if not requested or any(p not in get_args(Permission) for p in requested):
        raise ValueError("Pass at least one valid permission or omit the list.")
    return list(dict.fromkeys(requested))


def pagination(limit: int | None, cursor: str | None) -> dict[str, str]:
    params: dict[str, str] = {}
    if limit is not None:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Page limit must be an integer between 1 and 100.")
        params["limit"] = str(limit)
    if cursor is not None:
        if not cursor.strip():
            raise ValueError("An empty cursor cannot identify a page.")
        params["cursor"] = cursor
    return params


def check_uri(uri: str, reserved: set[str]) -> None:
    try:
        parts = urlsplit(uri)
        # Accessing port makes urlsplit validate its syntax and range.
        _ = parts.port
        loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if (
            parts.hostname
            and len(uri.encode()) <= 2048
            and "*" not in uri
            and (parts.scheme == "https" or (parts.scheme == "http" and loopback))
            and parts.username is None
            and "#" not in uri
            and not re.search(r"[\\\x00-\x20\x7f]", uri)
            and not any(
                # PHP's parse_str normalizes dots and spaces in top-level names.
                name.partition("[")[0].lstrip(" ").replace(".", "_").replace(" ", "_") in reserved
                for name, _ in parse_qsl(parts.query, keep_blank_values=True)
            )
        ):
            return
    except ValueError:
        pass
    raise ValueError("Use a registered callback URI without fragments or reserved query fields.")


def authorization_url(
    account_url: str, client_id: str, redirect_uri: str, state: str, grants: Iterable[Permission]
) -> str:
    check_uri(redirect_uri, {"state", "installation_id", "setup_action"})
    if not state.strip() or state != state.strip() or len(state.encode()) > 1024:
        raise ValueError("Use a non-empty installation state of at most 1024 bytes.")
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "permissions": " ".join(normalize_permissions(grants)),
        }
    )
    return f"{account_url}/app/installations/new?{query}"


def canonical_id(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(UUID_PATTERN, value):
        return value.lower()
    raise ValueError("Missing or invalid CloudPrint identifier.")

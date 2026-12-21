"""Browser returns from application installation and hosted agent setup."""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field

from ._requests import canonical_id, check_uri


@dataclass(frozen=True, slots=True)
class Onboarding:
    """A registered return URI and a single-use state bound to the current tenant."""

    return_uri: str = field(repr=False)
    state: str = field(repr=False)

    def __post_init__(self) -> None:
        if not 1 <= len(self.state.encode()) <= 512 or re.search(r"[\x00-\x1f\x7f]", self.state):
            raise ValueError("Use 1 to 512 bytes without control characters for onboarding state.")
        check_uri(self.return_uri, {"state", "result", "agent_id"})


def _verify(query: Mapping[str, object], expected_state: str) -> None:
    received = query.get("state")
    if not (
        expected_state
        and isinstance(received, str)
        and secrets.compare_digest(received.encode(), expected_state.encode())
    ):
        raise ValueError("Invalid CloudPrint callback state.")


def installation(query: Mapping[str, object], *, expected_state: str) -> str | None:
    """Return the approved installation ID, or None if the user cancelled."""
    _verify(query, expected_state)
    match query.get("setup_action"):
        case "installed" | "permissions_updated":
            return canonical_id(query.get("installation_id"))
        case "cancelled":
            return None
        case _:
            raise ValueError("Unknown CloudPrint installation result.")


def onboarding(query: Mapping[str, object], *, expected_state: str) -> str | None:
    """Return the connected agent ID, or None if the invitation expired."""
    _verify(query, expected_state)
    match query.get("result"):
        case "ready":
            return canonical_id(query.get("agent_id"))
        case "expired":
            return None
        case _:
            raise ValueError("Unknown CloudPrint onboarding result.")

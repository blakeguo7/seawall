"""API error types for Seawall."""

from __future__ import annotations


class SeawallApiError(RuntimeError):
    """Base class for upstream API failures."""


class AuthenticationFailure(SeawallApiError):
    """Raised when the upstream service rejects the provided credentials."""


class RateLimitFailure(SeawallApiError):
    """Raised when the upstream service rejects the request due to rate limits."""


class RequestFailure(SeawallApiError):
    """Raised for generic request or transport failures."""


def declined(category: str | None) -> RequestFailure:
    """The model's safety checks ended the answer. What came before the end is not meant to be used."""
    return RequestFailure("the model declined to answer this" + (f" ({category})" if category else ""))


def cut_off(limit: int) -> RequestFailure:
    """The answer reached its limit inside a tool call, which must not run half finished, or before any text."""
    return RequestFailure(f"the answer was cut off after {limit} output tokens")

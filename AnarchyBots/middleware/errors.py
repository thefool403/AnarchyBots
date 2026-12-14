"""Errors raised by the middleware package."""

from __future__ import annotations

from AnarchyBots.exceptions import AnarchyError

__all__ = ["MiddlewareViolationError", "PolicyDeniedError"]


class PolicyDeniedError(AnarchyError):
    """A policy middleware refused the request / event / command.

    Attributes:
        reason: A short, caller-supplied, non-sensitive explanation (never chat content).
    """

    def __init__(self, message: str = "Denied by policy", *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class MiddlewareViolationError(AnarchyError):
    """A middleware tried to do something the SDK forbids (e.g. retarget a request).

    Raised instead of silently letting a layer redirect traffic, change the endpoint, or attach
    credential-bearing headers.
    """

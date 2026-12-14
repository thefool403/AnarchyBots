"""Testing helpers shipped with the SDK.

* :class:`FakeAnarchyServer` - an in-process fake of **every** documented Anarchy Bot API v1
  endpoint (stateful, with the upstream error causes, idempotency, cursors, webhooks, live rooms,
  rate-limit emulation and failure injection), usable through ``httpx.MockTransport`` or on a
  real local port.
* :class:`FakeClock` - deterministic time for retry / rate-limit / polling tests.
* :mod:`~AnarchyBots.testing.factories` - builders for valid synthetic payloads (responses,
  events, images).
* :func:`sign_webhook` - signed webhook deliveries; :func:`reference_verify` is the upstream
  reference verifier, usable as an independent oracle.

Nothing here talks to the real Anarchy API and nothing here contains real credentials.
"""

from __future__ import annotations

from AnarchyBots.testing import factories
from AnarchyBots.testing._spec import RATE_RULES, RuleSpec
from AnarchyBots.testing._state import (
    FakeBot,
    FakeRoom,
    FakeThread,
    FakeUser,
    GalleryImage,
    Membership,
    StoredMessage,
    WebhookHandler,
    WebhookState,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.testing.core import (
    FakeAnarchyCore,
    FakeHttpResponse,
    FakeRequest,
    Injection,
    RecordedRequest,
)
from AnarchyBots.testing.server import FakeAnarchyServer
from AnarchyBots.testing.signing import compute_signature, reference_verify, sign_webhook
from AnarchyBots.testing.world import World

__all__ = [
    "RATE_RULES",
    "FakeAnarchyCore",
    "FakeAnarchyServer",
    "FakeBot",
    "FakeClock",
    "FakeHttpResponse",
    "FakeRequest",
    "FakeRoom",
    "FakeThread",
    "FakeUser",
    "GalleryImage",
    "Injection",
    "Membership",
    "RecordedRequest",
    "RuleSpec",
    "StoredMessage",
    "WebhookHandler",
    "WebhookState",
    "World",
    "compute_signature",
    "factories",
    "reference_verify",
    "sign_webhook",
]

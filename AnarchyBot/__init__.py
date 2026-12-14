"""anarchy-bot-sdk: an **unofficial**, asynchronous-first Python SDK for the Anarchy Bot API v1.

Not affiliated with or endorsed by Anarchy. The official reference is
https://api.anarchyapps.org/developers/bots and always takes precedence over this package.

>>> from AnarchyBot import AsyncAnarchyClient, AnarchyClient, Button, Embed   # doctest: +SKIP
>>> async with AsyncAnarchyClient(token=TOKEN) as bot:                          # doctest: +SKIP
...     identity = await bot.me()
...     await bot.send_message(thread_id="48213", content="Hello from Python!")

``import AnarchyBot`` is cheap: names are loaded lazily on first access (PEP 562), and optional
dependencies (Redis, Pillow, LiveKit, Starlette, ...) are never imported unless you use the feature that needs
them (a missing one raises ``MissingDependencyError`` with the exact ``pip install`` command).
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, Final

from AnarchyBot._version import __version__

if TYPE_CHECKING:
    from AnarchyBot.async_client import AsyncAnarchyClient
    from AnarchyBot.auth import (
        CallableCredentialProvider,
        CredentialProvider,
        EnvCredentialProvider,
        SecretToken,
        StaticCredentialProvider,
    )
    from AnarchyBot.capabilities import BotCapabilities
    from AnarchyBot.client import AnarchyClient
    from AnarchyBot.config import (
        CircuitBreakerConfig,
        ClientConfig,
        EventConfig,
        HTTPConfig,
        LiveConfig,
        LoggingConfig,
        NetworkConfig,
        RateLimitConfig,
        RetryConfig,
        StorageConfig,
        WebhookConfig,
    )
    from AnarchyBot.exceptions import (
        AnarchyError,
        APIError,
        AuthenticationError,
        CapabilityError,
        ConfigurationError,
        DeliveryUncertainError,
        NetworkError,
        PermissionDeniedError,
        ProtocolError,
        RateLimitError,
        RequestTimeoutError,
        ResourceNotFoundError,
        ServerError,
        TransportError,
        UnknownAPIError,
        ValidationError,
    )
    from AnarchyBot.models import (
        BotIdentity,
        BotInfo,
        Button,
        ChatMessage,
        CommandInfo,
        Embed,
        GalleryEntry,
        LiveGrant,
        LiveRoom,
        MediaUpload,
        Message,
        Profile,
        ProfileResult,
        ProfileUpdate,
        TestDelivery,
        Thread,
        WebhookFailures,
        WebhookHealth,
    )
    from AnarchyBot.resources.results import EditResult, SentMessage
    from AnarchyBot.utils.sentinel import UNSET

__all__ = [
    "UNSET",
    "APIError",
    "AnarchyClient",
    "AnarchyError",
    "AsyncAnarchyClient",
    "AuthenticationError",
    "BotCapabilities",
    "BotIdentity",
    "BotInfo",
    "Button",
    "CallableCredentialProvider",
    "CapabilityError",
    "ChatMessage",
    "CircuitBreakerConfig",
    "ClientConfig",
    "CommandInfo",
    "ConfigurationError",
    "CredentialProvider",
    "DeliveryUncertainError",
    "EditResult",
    "Embed",
    "EnvCredentialProvider",
    "EventConfig",
    "GalleryEntry",
    "HTTPConfig",
    "LiveConfig",
    "LiveGrant",
    "LiveRoom",
    "LoggingConfig",
    "MediaUpload",
    "Message",
    "NetworkConfig",
    "NetworkError",
    "PermissionDeniedError",
    "Profile",
    "ProfileResult",
    "ProfileUpdate",
    "ProtocolError",
    "RateLimitConfig",
    "RateLimitError",
    "RequestTimeoutError",
    "ResourceNotFoundError",
    "RetryConfig",
    "SecretToken",
    "SentMessage",
    "ServerError",
    "StaticCredentialProvider",
    "StorageConfig",
    "TestDelivery",
    "Thread",
    "TransportError",
    "UnknownAPIError",
    "ValidationError",
    "WebhookConfig",
    "WebhookFailures",
    "WebhookHealth",
    "__version__",
]

# public name -> module that defines it. Anything in ``AnarchyBot.exceptions.__all__`` that is not listed
# here (e.g. ``InvalidTokenError``) is also reachable as ``AnarchyBot.<Name>`` through the fallback below.
_LAZY: Final[dict[str, str]] = {
    "AsyncAnarchyClient": "AnarchyBot.async_client",
    "AnarchyClient": "AnarchyBot.client",
    "BotCapabilities": "AnarchyBot.capabilities",
    "UNSET": "AnarchyBot.utils.sentinel",
    "EditResult": "AnarchyBot.resources.results",
    "SentMessage": "AnarchyBot.resources.results",
    **dict.fromkeys(
        (
            "CallableCredentialProvider",
            "CredentialProvider",
            "EnvCredentialProvider",
            "SecretToken",
            "StaticCredentialProvider",
        ),
        "AnarchyBot.auth",
    ),
    **dict.fromkeys(
        (
            "CircuitBreakerConfig",
            "ClientConfig",
            "EventConfig",
            "HTTPConfig",
            "LiveConfig",
            "LoggingConfig",
            "NetworkConfig",
            "RateLimitConfig",
            "RetryConfig",
            "StorageConfig",
            "WebhookConfig",
        ),
        "AnarchyBot.config",
    ),
    **dict.fromkeys(
        (
            "BotIdentity",
            "BotInfo",
            "Button",
            "ChatMessage",
            "CommandInfo",
            "Embed",
            "GalleryEntry",
            "LiveGrant",
            "LiveRoom",
            "MediaUpload",
            "Message",
            "Profile",
            "ProfileResult",
            "ProfileUpdate",
            "TestDelivery",
            "Thread",
            "WebhookFailures",
            "WebhookHealth",
        ),
        "AnarchyBot.models",
    ),
}


def __getattr__(name: str) -> Any:
    """Lazy public API (PEP 562): importing :mod:`AnarchyBot` stays cheap."""
    module_name = _LAZY.get(name)
    if module_name is None:
        exceptions = importlib.import_module("AnarchyBot.exceptions")
        if name in exceptions.__all__ and name not in {"ERROR_CLASSES", "KNOWN_ERROR_CAUSES"}:
            value = getattr(exceptions, name)
            globals()[name] = value
            return value
        msg = f"module 'AnarchyBot' has no attribute {name!r}"
        raise AttributeError(msg)
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value  # cache: the next access skips __getattr__
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, *_LAZY})

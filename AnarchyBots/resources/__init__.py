"""REST resources: ``bot.profile``, ``bot.messages``, ``bot.threads``, ``bot.media``, ``bot.events``,
``bot.webhooks`` and ``bot.live`` for both the asynchronous and the synchronous client.

All behaviour lives once in :mod:`AnarchyBots.resources._ops` (sans-IO); the classes here only execute it.
"""

from __future__ import annotations

from AnarchyBots.resources.events import AsyncEventsResource, EventsResource
from AnarchyBots.resources.live import AsyncLiveResource, LiveResource
from AnarchyBots.resources.media import AsyncMediaResource, MediaResource
from AnarchyBots.resources.messages import AsyncMessagesResource, MessagesResource
from AnarchyBots.resources.profile import AsyncProfileResource, ProfileResource
from AnarchyBots.resources.results import EditResult, SentMessage
from AnarchyBots.resources.threads import AsyncThreadsResource, ThreadsResource
from AnarchyBots.resources.webhooks import AsyncWebhooksResource, WebhooksResource

__all__ = [
    "AsyncEventsResource",
    "AsyncLiveResource",
    "AsyncMediaResource",
    "AsyncMessagesResource",
    "AsyncProfileResource",
    "AsyncThreadsResource",
    "AsyncWebhooksResource",
    "EditResult",
    "EventsResource",
    "LiveResource",
    "MediaResource",
    "MessagesResource",
    "ProfileResource",
    "SentMessage",
    "ThreadsResource",
    "WebhooksResource",
]

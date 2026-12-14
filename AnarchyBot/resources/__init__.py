"""REST resources: ``bot.profile``, ``bot.messages``, ``bot.threads``, ``bot.media``, ``bot.events``,
``bot.webhooks`` and ``bot.live`` for both the asynchronous and the synchronous client.

All behaviour lives once in :mod:`AnarchyBot.resources._ops` (sans-IO); the classes here only execute it.
"""

from __future__ import annotations

from AnarchyBot.resources.events import AsyncEventsResource, EventsResource
from AnarchyBot.resources.live import AsyncLiveResource, LiveResource
from AnarchyBot.resources.media import AsyncMediaResource, MediaResource
from AnarchyBot.resources.messages import AsyncMessagesResource, MessagesResource
from AnarchyBot.resources.profile import AsyncProfileResource, ProfileResource
from AnarchyBot.resources.results import EditResult, SentMessage
from AnarchyBot.resources.threads import AsyncThreadsResource, ThreadsResource
from AnarchyBot.resources.webhooks import AsyncWebhooksResource, WebhooksResource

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

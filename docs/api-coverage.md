# API coverage matrix

> **Generated** by `scripts/gen_api_coverage.py` and checked by `tests/contract/test_api_coverage.py`: do not edit by hand. Every row is verified against the real code and tests; a row only says `verified` when this script found the evidence listed in it.

*Status words:* **verified** = present on both clients with identical parameters (or the class/rule/module exists) **and** tests that cover it exist; **implemented** = present but the evidence is incomplete; **MISSING** = absent. `verified` means *covered by tests*, not that the last run passed.

`AsyncAnarchyClient` methods are awaitable (`events.stream` is an async iterator) and `AnarchyClient` methods block; both expose every row below with identical names and parameters. Methods marked *(SDK)* are SDK conveniences built on the native endpoint.

## Summary

| Area | Verified | Total |
|---|---|---|
| REST operations | 17 | 17 |
| Event types | 14 | 14 |
| Error causes | 34 | 34 |
| Rate rules | 11 | 11 |
| Non-REST surface | 12 | 12 |

## 1. REST operations (17 documented)

| Operation | Route | Bots | Rate rules | SDK methods (both clients) | Module | Contract tests | Unit / integration tests | Status |
|---|---|---|---|---|---|---|---|---|
| [`getMe`](https://api.anarchyapps.org/developers/bots#ref-me) | `GET /me` | developer/community | bot-read | `me`<br>`capabilities` *(SDK)*<br>`threads.list` *(SDK)*<br>`webhooks.health` *(SDK)* | client.py / async_client.py, capabilities.py | 3/3 fixtures in `test_rest_endpoints.py` | `integration/rest/test_rest_fakeserver.py`, `integration/rest/test_rest_socks5_proxy.py`, `unit/resources/test_resources_clients.py` | verified |
| [`patchMe`](https://api.anarchyapps.org/developers/bots#ref-patchMe) | `PATCH /me` | developer/community | bot-profile | `profile.get`<br>`profile.update`<br>`profile.set_name`<br>`profile.set_status`<br>`profile.clear_status`<br>`profile.set_command_prefix`<br>`profile.set_bio`<br>`profile.set_colors`<br>`profile.set_cover_animation`<br>`profile.remove_cover`<br>`profile.reorder_gallery`<br>`profile.set_gallery_caption`<br>`profile.remove_gallery_image` | resources/profile.py | 4/4 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_profile.py` | verified |
| [`putMeIcon`](https://api.anarchyapps.org/developers/bots#ref-icon) | `PUT /me/icon` | developer/community | bot-icon | `profile.set_icon` | resources/profile.py | 1/1 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py`, `unit/resources/test_resources_misc.py`, `unit/resources/test_resources_profile.py` | verified |
| [`putMeCover`](https://api.anarchyapps.org/developers/bots#ref-cover) | `PUT /me/cover` | developer/community | bot-icon | `profile.set_cover` | resources/profile.py | 1/1 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_profile.py` | verified |
| [`postMeGallery`](https://api.anarchyapps.org/developers/bots#ref-gallery) | `POST /me/gallery` | developer/community | bot-icon | `profile.add_gallery_image` | resources/profile.py | 1/1 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_profile.py` | verified |
| [`postMedia`](https://api.anarchyapps.org/developers/bots#ref-media) | `POST /media` | developer/community | bot-media | `media.upload`<br>`upload_media` *(SDK)* | resources/media.py | 1/1 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py`, `unit/resources/test_resources_misc.py` | verified |
| [`getThread`](https://api.anarchyapps.org/developers/bots#ref-thread) | `GET /threads/:threadId` | developer/community | bot-read | `threads.get` | resources/threads.py | 1/1 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py` | verified |
| [`getEvents`](https://api.anarchyapps.org/developers/bots#ref-events) | `GET /events` | developer/community | bot-events | `events.poll`<br>`events.stream` | resources/events.py, events/poller.py | 4/4 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_events.py` | verified |
| [`postEventsTest`](https://api.anarchyapps.org/developers/bots#ref-eventsTest) | `POST /events/test` | developer/community | bot-test | `events.test`<br>`webhooks.test` *(SDK)* | resources/events.py, resources/webhooks.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_events.py` | verified |
| [`getWebhookFailures`](https://api.anarchyapps.org/developers/bots#ref-failures) | `GET /webhook/failures` | developer/community | bot-events | `webhooks.failures` | resources/webhooks.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py` | verified |
| [`postMessage`](https://api.anarchyapps.org/developers/bots#ref-send) | `POST /threads/:threadId/messages` | developer/community | bot-send, bot-thread | `messages.send`<br>`messages.send_photo`<br>`messages.send_embed`<br>`messages.reply`<br>`send_message` *(SDK)* | resources/messages.py | 5/5 fixtures in `test_rest_endpoints.py` | `integration/rest/test_rest_fakeserver.py`, `unit/resources/test_resources_clients.py`, `unit/resources/test_resources_messages.py` | verified |
| [`getMessage`](https://api.anarchyapps.org/developers/bots#ref-message) | `GET /threads/:threadId/messages/:messageId` | developer/community | bot-read | `messages.get`<br>`get_message` *(SDK)* | resources/messages.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py` | verified |
| [`patchMessage`](https://api.anarchyapps.org/developers/bots#ref-edit) | `PATCH /threads/:threadId/messages/:messageId` | developer/community | bot-edit, bot-thread | `messages.edit`<br>`messages.remove_buttons`<br>`messages.edit_text_or_remove_buttons`<br>`edit_message` *(SDK)* | resources/messages.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py` | verified |
| [`deleteMessage`](https://api.anarchyapps.org/developers/bots#ref-delete) | `DELETE /threads/:threadId/messages/:messageId` | developer/community | bot-edit, bot-thread | `messages.delete`<br>`delete_message` *(SDK)* | resources/messages.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py` | verified |
| [`getLiveRooms`](https://api.anarchyapps.org/developers/bots#ref-liveRooms) | `GET /live-rooms` | community | bot-live | `live.list_rooms` | resources/live.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py` | verified |
| [`postLiveRoomJoin`](https://api.anarchyapps.org/developers/bots#ref-join) | `POST /live-rooms/:threadId/join` | community | bot-live | `live.join` | resources/live.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py`, `unit/resources/test_resources_request_logging.py` | verified |
| [`postLiveRoomLeave`](https://api.anarchyapps.org/developers/bots#ref-leave) | `POST /live-rooms/:threadId/leave` | community | bot-live | `live.leave` | resources/live.py | 2/2 fixtures in `test_rest_endpoints.py` | `unit/resources/test_resources_messages.py`, `unit/resources/test_resources_request_logging.py` | verified |

## 2. Events (13 documented + unknown)

| Event type | SDK class | Bots | Fixture | Test | Status |
|---|---|---|---|---|---|
| [`message`](https://api.anarchyapps.org/developers/bots#ev-message) | `MessageEvent` | both | `events/message.json` | `tests/unit/events/` | verified |
| [`message.edited`](https://api.anarchyapps.org/developers/bots#ev-message.edited) | `MessageEditedEvent` | both | `events/message.edited.json` | `tests/unit/events/` | verified |
| [`message.deleted`](https://api.anarchyapps.org/developers/bots#ev-message.deleted) | `MessageDeletedEvent` | both | `events/message.deleted.json` | `tests/unit/events/` | verified |
| [`interaction`](https://api.anarchyapps.org/developers/bots#ev-interaction) | `InteractionEvent` | both | `events/interaction.json` | `tests/unit/events/` | verified |
| [`room.join`](https://api.anarchyapps.org/developers/bots#ev-room.join) | `RoomJoinEvent` | community | `events/room.join.json` | `tests/unit/events/` | verified |
| [`room.leave`](https://api.anarchyapps.org/developers/bots#ev-room.leave) | `RoomLeaveEvent` | community | `events/room.leave.json` | `tests/unit/events/` | verified |
| [`room.speaker`](https://api.anarchyapps.org/developers/bots#ev-room.speaker) | `RoomSpeakerEvent` | community | `events/room.speaker.json` | `tests/unit/events/` | verified |
| [`room.ready`](https://api.anarchyapps.org/developers/bots#ev-room.ready) | `RoomReadyEvent` | community | `events/room.ready.json` | `tests/unit/events/` | verified |
| [`room.kicked`](https://api.anarchyapps.org/developers/bots#ev-room.kicked) | `RoomKickedEvent` | community | `events/room.kicked.json` | `tests/unit/events/` | verified |
| [`room.end`](https://api.anarchyapps.org/developers/bots#ev-room.end) | `RoomEndEvent` | community | `events/room.end.json` | `tests/unit/events/` | verified |
| [`thread.added`](https://api.anarchyapps.org/developers/bots#ev-thread.added) | `ThreadAddedEvent` | both | `events/thread.added.json` | `tests/unit/events/` | verified |
| [`thread.removed`](https://api.anarchyapps.org/developers/bots#ev-thread.removed) | `ThreadRemovedEvent` | both | `events/thread.removed.json` | `tests/unit/events/` | verified |
| [`ping`](https://api.anarchyapps.org/developers/bots#ev-ping) | `PingEvent` | both | `events/ping.json` | `tests/unit/events/` | verified |
| any other `type` | `UnknownEvent` (keeps the full payload) | both | `events/unknown_future_type.json` | `tests/unit/events/` | verified |

## 3. Error causes (33 documented + fallback)

| Cause | HTTP / code | SDK exception | Fixture | Status |
|---|---|---|---|---|
| [`invalid_token`](https://api.anarchyapps.org/developers/bots#err-invalid_token) | 401 / 401 | `InvalidTokenError` | `errors/invalid_token.json` | verified |
| [`rate_limited`](https://api.anarchyapps.org/developers/bots#err-rate_limited) | 429 / 2105 | `RateLimitedError` | `errors/rate_limited.json` | verified |
| [`invalid_request`](https://api.anarchyapps.org/developers/bots#err-invalid_request) | 400 / 400 | `InvalidRequestError` | `errors/invalid_request.json` | verified |
| [`not_found`](https://api.anarchyapps.org/developers/bots#err-not_found) | 404 / 404 | `NotFoundError` | `errors/not_found.json` | verified |
| [`internal`](https://api.anarchyapps.org/developers/bots#err-internal) | 500 / 500 | `InternalServerError` | `errors/internal.json` | verified |
| [`unavailable`](https://api.anarchyapps.org/developers/bots#err-unavailable) | 503 / 503 | `UnavailableError` | `errors/unavailable.json` | verified |
| [`payload_too_large`](https://api.anarchyapps.org/developers/bots#err-payload_too_large) | 413 / 413 | `PayloadTooLargeError` | `errors/payload_too_large.json` | verified |
| [`invalid_name`](https://api.anarchyapps.org/developers/bots#err-invalid_name) | 400 / 3202 | `InvalidNameError` | `errors/invalid_name.json` | verified |
| [`chat_not_found`](https://api.anarchyapps.org/developers/bots#err-chat_not_found) | 404 / 3206 | `ChatNotFoundError` | `errors/chat_not_found.json` | verified |
| [`not_in_chat`](https://api.anarchyapps.org/developers/bots#err-not_in_chat) | 403 / 3210 | `NotInChatError` | `errors/not_in_chat.json` | verified |
| [`invalid_buttons`](https://api.anarchyapps.org/developers/bots#err-invalid_buttons) | 400 / 3211 | `InvalidButtonsError` | `errors/invalid_buttons.json` | verified |
| [`invalid_content`](https://api.anarchyapps.org/developers/bots#err-invalid_content) | 400 / 3212 | `InvalidContentError` | `errors/invalid_content.json` | verified |
| [`message_too_long`](https://api.anarchyapps.org/developers/bots#err-message_too_long) | 400 / 4402 | `MessageTooLongError` | `errors/message_too_long.json` | verified |
| [`not_community_bot`](https://api.anarchyapps.org/developers/bots#err-not_community_bot) | 403 / 3215 | `NotCommunityBotError` | `errors/not_community_bot.json` | verified |
| [`room_not_found`](https://api.anarchyapps.org/developers/bots#err-room_not_found) | 404 / 3216 | `RoomNotFoundError` | `errors/room_not_found.json` | verified |
| [`room_kicked`](https://api.anarchyapps.org/developers/bots#err-room_kicked) | 403 / 3216 | `RoomKickedError` | `errors/room_kicked.json` | verified |
| [`too_many_rooms`](https://api.anarchyapps.org/developers/bots#err-too_many_rooms) | 403 / 3216 | `TooManyRoomsError` | `errors/too_many_rooms.json` | verified |
| [`live_unavailable`](https://api.anarchyapps.org/developers/bots#err-live_unavailable) | 503 / 3217 | `LiveUnavailableError` | `errors/live_unavailable.json` | verified |
| [`invalid_status`](https://api.anarchyapps.org/developers/bots#err-invalid_status) | 400 / 3219 | `InvalidStatusError` | `errors/invalid_status.json` | verified |
| [`invalid_prefix`](https://api.anarchyapps.org/developers/bots#err-invalid_prefix) | 400 / 3220 | `InvalidPrefixError` | `errors/invalid_prefix.json` | verified |
| [`invalid_icon`](https://api.anarchyapps.org/developers/bots#err-invalid_icon) | 400 / 3221 | `InvalidIconError` | `errors/invalid_icon.json` | verified |
| [`image_busy`](https://api.anarchyapps.org/developers/bots#err-image_busy) | 503 / 3222 | `ImageBusyError` | `errors/image_busy.json` | verified |
| [`edit_window_closed`](https://api.anarchyapps.org/developers/bots#err-edit_window_closed) | 403 / 2610 | `EditWindowClosedError` | `errors/edit_window_closed.json` | verified |
| [`not_editable`](https://api.anarchyapps.org/developers/bots#err-not_editable) | 403 / 2611 | `NotEditableError` | `errors/not_editable.json` | verified |
| [`invalid_cursor`](https://api.anarchyapps.org/developers/bots#err-invalid_cursor) | 400 / 3250 | `InvalidCursorError` | `errors/invalid_cursor.json` | verified |
| [`message_not_found`](https://api.anarchyapps.org/developers/bots#err-message_not_found) | 404 / 3251 | `MessageNotFoundError` | `errors/message_not_found.json` | verified |
| [`webhook_mode`](https://api.anarchyapps.org/developers/bots#err-webhook_mode) | 409 / 3252 | `WebhookModeError` | `errors/webhook_mode.json` | verified |
| [`invalid_idempotency_key`](https://api.anarchyapps.org/developers/bots#err-invalid_idempotency_key) | 400 / 3253 | `InvalidIdempotencyKeyError` | `errors/invalid_idempotency_key.json` | verified |
| [`invalid_bio`](https://api.anarchyapps.org/developers/bots#err-invalid_bio) | 400 / 3254 | `InvalidBioError` | `errors/invalid_bio.json` | verified |
| [`invalid_style`](https://api.anarchyapps.org/developers/bots#err-invalid_style) | 400 / 3255 | `InvalidStyleError` | `errors/invalid_style.json` | verified |
| [`invalid_gallery`](https://api.anarchyapps.org/developers/bots#err-invalid_gallery) | 400 / 3256 | `InvalidGalleryError` | `errors/invalid_gallery.json` | verified |
| [`invalid_image`](https://api.anarchyapps.org/developers/bots#err-invalid_image) | 400 / 3257 | `InvalidImageError` | `errors/invalid_image.json` | verified |
| [`invalid_embed`](https://api.anarchyapps.org/developers/bots#err-invalid_embed) | 400 / 3259 | `InvalidEmbedError` | `errors/invalid_embed.json` | verified |
| any other cause | any | `UnknownAPIError` | `errors/_http/unknown_cause__*.json` | verified |

Mapping is by the stable `anarchy:error` cause, never by status code: several causes share a code (for example `room_not_found`, `room_kicked`, `too_many_rooms`).

## 4. Rate rules (11 documented)

| Rule | Upstream limits | Scope | Routes (first 3) | Status |
|---|---|---|---|---|
| `bot-api-ip` | 60 burst, 10 / s, 20000 / h | ip | `*` | verified |
| `bot-read` | 10 burst, 1 / s, 1200 / h | bot | `GET /me`, `GET /threads/:threadId`, `GET /threads/:threadId/messages/:messageId` | verified |
| `bot-events` | 10 burst, 2 / s, 7200 / h | bot | `GET /events`, `GET /webhook/failures` | verified |
| `bot-send` | 5 burst, 1 / s, 300 / h | bot | `POST /threads/:threadId/messages` | verified |
| `bot-thread` | 3 burst, 1 / 2 s, 60 / 10 min | bot_thread | `POST /threads/:threadId/messages`, `PATCH /threads/:threadId/messages/:messageId`, `DELETE /threads/:threadId/messages/:messageId` | verified |
| `bot-edit` | 5 burst, 1 / 2 s, 300 / h | bot | `PATCH /threads/:threadId/messages/:messageId`, `DELETE /threads/:threadId/messages/:messageId` | verified |
| `bot-test` | 2 burst, 1 / 30 s, 20 / h | bot | `POST /events/test` | verified |
| `bot-profile` | 5 burst, 1 / 6 s, 300 / h | bot | `PATCH /me` | verified |
| `bot-icon` | 3 burst, 1 / 60 s, 10 / h | bot | `PUT /me/icon`, `PUT /me/cover`, `POST /me/gallery` | verified |
| `bot-media` | 5 burst, 1 / 6 s, 100 / h | bot | `POST /media` | verified |
| `bot-live` | 10 burst, 1 / 3 s, 300 / h | bot | `GET /live-rooms`, `POST /live-rooms/:threadId/join`, `POST /live-rooms/:threadId/leave` | verified |

## 5. Non-REST contract surface

| Upstream feature | SDK components | Native or SDK convenience | Tests | Status |
|---|---|---|---|---|
| `Authorization: Bot` auth, token never in URL/logs | `auth.py`, `transport` | native header; SDK secret handling | 4 test file(s) | verified |
| Envelope + `anarchy:error` parsing, one exception per cause | `exceptions.py`, `transport/parsing.py` | native; SDK exceptions | 4 test file(s) | verified |
| Rate rules + `Retry-After` + `X-RateLimit-Rule` | `rate_limits` | native rules; SDK limiter (memory + Redis) | 10 test file(s) | verified |
| `Idempotency-Key` / `Idempotent-Replayed` | `retry/idempotency.py`, `resources/messages.py` | native header; SDK key management + retry rules | 6 test file(s) | verified |
| Long polling + cursor + `missed` | `events/poller.py`, `storage` | native; SDK poller, cursor stores, lease | 11 test file(s) | verified |
| Webhook signature `v1=` HMAC-SHA256, replay window, dedup | `webhook/verify.py`, `webhook/receiver.py` | native format; SDK verifier + receiver + router | 13 test file(s) | verified |
| `command` split with the bot prefix; `trigger` | `events/types.py` | native fields | 9 test file(s) | verified |
| Slash/backslash command parsing | `commands` | **SDK convenience** (application-level parsing, not native slash commands) | 11 test file(s) | verified |
| Button interactions | `commands/interactions.py` | native event; SDK router with fail-closed authorisation | 1 test file(s) | verified |
| LiveKit grant, `room.*` events | `live` | native grant/events; SDK room state machine + audio | 14 test file(s) | verified |
| Media upload (PNG/JPEG/WebP/GIF, 512 KB) | `media`, `resources/media.py` | native; SDK validation, processing, cache, URL guard | 15 test file(s) | verified |
| Multi-bot management | `multibot` | **SDK convenience** | 6 test file(s) | verified |

## Gaps

None: every row above is verified.

# Errors

Upstream error handling has one rule: **branch on `anarchy:error`** (the stable, lower-case cause), not on the numbers.
One `anarchy:statuscode` can have several causes (`room_not_found`, `room_kicked` and `too_many_rooms` all carry
`3216`), and the HTTP status and `anarchy:statuscode` are different numbers.

The SDK follows that rule: every documented cause has its **own exception class**, and the exact cause string is on
every `APIError` as `exc.cause`. Causes that do not exist yet map to `UnknownAPIError` (see
[Forward compatibility](#forward-compatibility)). Never swallow exceptions silently: the SDK does not, and the
messages are safe to log (secrets are redacted everywhere, including chained causes).

## Handling errors

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.exceptions import (
    APIError,
    MessageNotFoundError,
    NotInChatError,
    RateLimitError,
    TransportError,
)


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        try:
            await bot.messages.edit(THREAD_ID, "999999", content="new text")
        except MessageNotFoundError:  # one specific cause
            print("that message is gone")
        except NotInChatError:
            print("the bot was removed from this chat")
        except RateLimitError as exc:  # a whole family (all 429s)
            print("retry in", exc.retry_after, "seconds; rule:", exc.rule)
        except APIError as exc:  # any other answer from the server
            print(exc.http_status, exc.cause, exc.field, exc.endpoint)
        except TransportError:  # no usable answer: network, timeout, protocol, uncertain delivery
            raise


asyncio.run(main())
```

Anything you raise a branch on should be a **class** (`except InvalidEmbedError`) or `exc.cause == "invalid_embed"`,
never `exc.anarchy_status`.

## Attributes of `APIError`

| Attribute | Meaning |
|---|---|
| `http_status` | HTTP status of the answer (`200` is possible: see below) |
| `anarchy_status` | `anarchy:statuscode`; **not** unique per cause |
| `cause` | the stable `anarchy:error` string exactly as received |
| `safe_message` | the server's `anarchy:message`, redacted |
| `field` | `anarchy:field`: where a malformed request failed, e.g. `body.buttons.0.label` (never the value) |
| `retry_after` | seconds from `Retry-After`, if sent (`float`) |
| `rule` | the `X-RateLimit-Rule` of a 429 |
| `method`, `endpoint` | e.g. `"POST"`, `"POST /threads/:threadId/messages"` (the template, never the ids) |
| `bot_id`, `attempt`, `request_id` | which bot, which attempt, a correlation id when available |
| `replayed` | the answer carried `Idempotent-Replayed: true` |
| `body` | the parsed error body, redacted (or `None`) |

`exc.as_dict()` returns the safe, loggable form of all of the above.

## Hierarchy

```text
AnarchyError
├─ ConfigurationError ── MissingDependencyError      (message contains the exact pip command)
├─ ValidationError (also ValueError)                  local pre-flight check; .field, .limit; no request was sent
├─ ClosedClientError                                   the client was closed
├─ TransportError
│   ├─ NetworkError                                    DNS, TLS, connect, reset, pool exhaustion
│   ├─ RequestTimeoutError                             .phase: connect | read | write | pool | total
│   ├─ ProtocolError                                   not JSON, wrong structure, too big, redirect
│   ├─ DeliveryUncertainError                          a state change whose outcome is unknown
│   └─ CircuitOpenError                                the optional circuit breaker is open
├─ LocalRateLimitError                                 raised by the client-side limiter
│   ├─ RateLimitQueueFullError
│   └─ RateLimitWaitTimeoutError                       .waited, .needed
├─ APIError                                            the server answered with an error
│   ├─ AuthenticationError                             invalid_token
│   ├─ PermissionDeniedError                           not_in_chat, edit_window_closed, not_editable, ...
│   ├─ ResourceNotFoundError                           not_found, chat_not_found, message_not_found, room_not_found
│   ├─ BadRequestError                                 invalid_request, invalid_*, message_too_long
│   ├─ PayloadTooLargeError                            payload_too_large (413)
│   ├─ ConflictError                                   webhook_mode (409)
│   ├─ RateLimitError                                  rate_limited (429)
│   ├─ ServerError ── ServiceUnavailableError          internal (500) / unavailable, live_unavailable, image_busy (503)
│   └─ UnknownAPIError                                 a cause this SDK version does not know
├─ CapabilityError                                     not_community_bot; this bot kind cannot do that
├─ EventCursorError                                    invalid_cursor
├─ LiveRoomError                                       room_not_found, room_kicked, too_many_rooms, live_unavailable
├─ MediaError                                          local image problems and invalid_image / invalid_icon / payload_too_large
└─ WebhookVerificationError                            .reason: a stable string; see Webhooks
```

Some causes belong to two families, so the natural `except` works either way: `InvalidCursorError` is a
`BadRequestError` **and** an `EventCursorError`; `NotCommunityBotError` is a `PermissionDeniedError` **and** a
`CapabilityError`; `InvalidImageError` is a `BadRequestError` **and** a `MediaError`; the room causes are also
`LiveRoomError`.

## Every documented cause

Generated from `AnarchyBots.exceptions.ERROR_CLASSES` and `contracts/errors-v1.json` (a test fails if this table
is out of date). The cause links go to the upstream error table.

<!-- BEGIN GENERATED: causes -->
| `anarchy:error` | HTTP | Code | Exception | Also a | Retried by the SDK? | What to do |
|---|---|---|---|---|---|---|
| [`invalid_token`](https://api.anarchyapps.org/developers/bots#err-invalid_token) | 401 | 401 | [`InvalidTokenError`][AnarchyBots.exceptions.InvalidTokenError] | `AuthenticationError` | No | Check the token; if it was rotated, use the new one. Fix or rotate the token: `bot.replace_token(...)` or a credential provider. |
| [`rate_limited`](https://api.anarchyapps.org/developers/bots#err-rate_limited) | 429 | 2105 | [`RateLimitedError`][AnarchyBots.exceptions.RateLimitedError] | `RateLimitError` | **Yes**: waits `Retry-After` (capped by `RetryConfig.max_retry_after`) for every request type, because the server did nothing | Wait Retry-After; X-RateLimit-Rule says which rule. |
| [`invalid_request`](https://api.anarchyapps.org/developers/bots#err-invalid_request) | 400 | 400 | [`InvalidRequestError`][AnarchyBots.exceptions.InvalidRequestError] | `BadRequestError` | No | Fix the field named in anarchy:field. `exc.field` names the failing field (never its value). |
| [`not_found`](https://api.anarchyapps.org/developers/bots#err-not_found) | 404 | 404 | [`NotFoundError`][AnarchyBots.exceptions.NotFoundError] | `ResourceNotFoundError` | No | No such route: check the method and the path. |
| [`internal`](https://api.anarchyapps.org/developers/bots#err-internal) | 500 | 500 | [`InternalServerError`][AnarchyBots.exceptions.InternalServerError] | `ServerError` | Reads and idempotent calls only. A failed state change raises `DeliveryUncertainError` | Try again later. |
| [`unavailable`](https://api.anarchyapps.org/developers/bots#err-unavailable) | 503 | 503 | [`UnavailableError`][AnarchyBots.exceptions.UnavailableError] | `ServiceUnavailableError` | Reads, idempotent calls and keyed sends: **yes** (honours `Retry-After`). Other state changes: only with `RetryConfig.retry_unsafe_on_503`, otherwise `DeliveryUncertainError` | Retry after Retry-After. A deploy is in progress. |
| [`payload_too_large`](https://api.anarchyapps.org/developers/bots#err-payload_too_large) | 413 | 413 | [`PayloadTooLargeError`][AnarchyBots.exceptions.PayloadTooLargeError] | `APIError`, `MediaError` | No | Use a smaller image. The SDK validates the size locally first (512 KB). |
| [`invalid_name`](https://api.anarchyapps.org/developers/bots#err-invalid_name) | 400 | 3202 | [`InvalidNameError`][AnarchyBots.exceptions.InvalidNameError] | `BadRequestError` | No | Another name (it cannot look like staff or the Team). |
| [`chat_not_found`](https://api.anarchyapps.org/developers/bots#err-chat_not_found) | 404 | 3206 | [`ChatNotFoundError`][AnarchyBots.exceptions.ChatNotFoundError] | `ResourceNotFoundError` | No | Check the threadId. |
| [`not_in_chat`](https://api.anarchyapps.org/developers/bots#err-not_in_chat) | 403 | 3210 | [`NotInChatError`][AnarchyBots.exceptions.NotInChatError] | `PermissionDeniedError` | No | Ask to have the bot added (or, community: join the room). |
| [`invalid_buttons`](https://api.anarchyapps.org/developers/bots#err-invalid_buttons) | 400 | 3211 | [`InvalidButtonsError`][AnarchyBots.exceptions.InvalidButtonsError] | `BadRequestError` | No | Check the count, the ids and the labels. |
| [`invalid_content`](https://api.anarchyapps.org/developers/bots#err-invalid_content) | 400 | 3212 | [`InvalidContentError`][AnarchyBots.exceptions.InvalidContentError] | `BadRequestError` | No | Send a text of a valid length. |
| [`message_too_long`](https://api.anarchyapps.org/developers/bots#err-message_too_long) | 400 | 4402 | [`MessageTooLongError`][AnarchyBots.exceptions.MessageTooLongError] | `BadRequestError` | No | Shorten the message. |
| [`not_community_bot`](https://api.anarchyapps.org/developers/bots#err-not_community_bot) | 403 | 3215 | [`NotCommunityBotError`][AnarchyBots.exceptions.NotCommunityBotError] | `PermissionDeniedError`, `CapabilityError` | No | Only for community bots. The SDK checks `capabilities()` first when the bot kind is known. |
| [`room_not_found`](https://api.anarchyapps.org/developers/bots#err-room_not_found) | 404 | 3216 | [`RoomNotFoundError`][AnarchyBots.exceptions.RoomNotFoundError] | `ResourceNotFoundError`, `LiveRoomError` | No | The room is not live or not of your community. |
| [`room_kicked`](https://api.anarchyapps.org/developers/bots#err-room_kicked) | 403 | 3216 | [`RoomKickedError`][AnarchyBots.exceptions.RoomKickedError] | `PermissionDeniedError`, `LiveRoomError` | No | Wait before returning to that room. `exc.retry_after` is the cooldown (30 min); the live helpers enforce it. |
| [`too_many_rooms`](https://api.anarchyapps.org/developers/bots#err-too_many_rooms) | 403 | 3216 | [`TooManyRoomsError`][AnarchyBots.exceptions.TooManyRoomsError] | `PermissionDeniedError`, `LiveRoomError` | No | Leave a room first. At most 3 rooms at a time; the live manager enforces it locally too. |
| [`live_unavailable`](https://api.anarchyapps.org/developers/bots#err-live_unavailable) | 503 | 3217 | [`LiveUnavailableError`][AnarchyBots.exceptions.LiveUnavailableError] | `ServiceUnavailableError`, `LiveRoomError` | Reads (`live.list_rooms`) yes; `live.join` surfaces it, nothing was done | Try again later. |
| [`invalid_status`](https://api.anarchyapps.org/developers/bots#err-invalid_status) | 400 | 3219 | [`InvalidStatusError`][AnarchyBots.exceptions.InvalidStatusError] | `BadRequestError` | No | Shorten or change the status. |
| [`invalid_prefix`](https://api.anarchyapps.org/developers/bots#err-invalid_prefix) | 400 | 3220 | [`InvalidPrefixError`][AnarchyBots.exceptions.InvalidPrefixError] | `BadRequestError` | No | Use 1 to 3 of the allowed symbols. |
| [`invalid_icon`](https://api.anarchyapps.org/developers/bots#err-invalid_icon) | 400 | 3221 | [`InvalidIconError`][AnarchyBots.exceptions.InvalidIconError] | `BadRequestError`, `MediaError` | No | Send PNG, JPEG, WebP or GIF. The SDK validates type and size locally first. |
| [`image_busy`](https://api.anarchyapps.org/developers/bots#err-image_busy) | 503 | 3222 | [`ImageBusyError`][AnarchyBots.exceptions.ImageBusyError] | `ServiceUnavailableError`, `MediaError` | **Yes**, even for uploads (upstream: retry in a few seconds) | Retry in a few seconds. |
| [`edit_window_closed`](https://api.anarchyapps.org/developers/bots#err-edit_window_closed) | 403 | 2610 | [`EditWindowClosedError`][AnarchyBots.exceptions.EditWindowClosedError] | `PermissionDeniedError` | No | Send a new message; removing buttons still works. `messages.edit_text_or_remove_buttons()` removes the buttons and tells you to send a new message. |
| [`not_editable`](https://api.anarchyapps.org/developers/bots#err-not_editable) | 403 | 2611 | [`NotEditableError`][AnarchyBots.exceptions.NotEditableError] | `PermissionDeniedError` | No | Only plain text can be edited. Photos and cards cannot have their text edited. |
| [`invalid_cursor`](https://api.anarchyapps.org/developers/bots#err-invalid_cursor) | 400 | 3250 | [`InvalidCursorError`][AnarchyBots.exceptions.InvalidCursorError] | `BadRequestError`, `EventCursorError` | No | Call without after. The poller recovers by itself (drops `after`); when polling by hand call without `after`. |
| [`message_not_found`](https://api.anarchyapps.org/developers/bots#err-message_not_found) | 404 | 3251 | [`MessageNotFoundError`][AnarchyBots.exceptions.MessageNotFoundError] | `ResourceNotFoundError` | No | Check the messageId: only visible messages your bot may read (or its own, to edit and delete). `messages.delete(..., missing_ok=True)` treats it as success. |
| [`webhook_mode`](https://api.anarchyapps.org/developers/bots#err-webhook_mode) | 409 | 3252 | [`WebhookModeError`][AnarchyBots.exceptions.WebhookModeError] | `ConflictError` | No | Remove the webhook to poll, or receive by webhook. Terminal for pollers: the SDK stops and raises instead of retrying. |
| [`invalid_idempotency_key`](https://api.anarchyapps.org/developers/bots#err-invalid_idempotency_key) | 400 | 3253 | [`InvalidIdempotencyKeyError`][AnarchyBots.exceptions.InvalidIdempotencyKeyError] | `BadRequestError` | No | Use 1 to 64 of A-Z a-z 0-9 _ -. Only possible with your own key: 1-64 of `A-Z a-z 0-9 _ -`. |
| [`invalid_bio`](https://api.anarchyapps.org/developers/bots#err-invalid_bio) | 400 | 3254 | [`InvalidBioError`][AnarchyBots.exceptions.InvalidBioError] | `BadRequestError` | No | Change the first line of the bio with text (it cannot look like staff or the Team). |
| [`invalid_style`](https://api.anarchyapps.org/developers/bots#err-invalid_style) | 400 | 3255 | [`InvalidStyleError`][AnarchyBots.exceptions.InvalidStyleError] | `BadRequestError` | No | Colors as #RRGGBB (the background also takes #RRGGBBAA) or null; the animation, none or slow, and blur. |
| [`invalid_gallery`](https://api.anarchyapps.org/developers/bots#err-invalid_gallery) | 400 | 3256 | [`InvalidGalleryError`][AnarchyBots.exceptions.InvalidGalleryError] | `BadRequestError` | No | Name only refIds already there, once each; up to 50 images; short captions that do not look like staff. |
| [`invalid_image`](https://api.anarchyapps.org/developers/bots#err-invalid_image) | 400 | 3257 | [`InvalidImageError`][AnarchyBots.exceptions.InvalidImageError] | `BadRequestError`, `MediaError` | No | Send a PNG, JPEG, WebP or GIF up to 512 KB; when sending, only a URL on this server (the one POST /media returns). The SDK validates type and size locally first; see `upload_content_type`. |
| [`invalid_embed`](https://api.anarchyapps.org/developers/bots#err-invalid_embed) | 400 | 3259 | [`InvalidEmbedError`][AnarchyBots.exceptions.InvalidEmbedError] | `BadRequestError` | No | Check the limits, the color (#RRGGBB), the link (https) and the number of fields; the title, author and footer cannot pose as staff or Team. |
<!-- END GENERATED: causes -->

## Errors that are not an API answer

| Exception | When | What to do |
|---|---|---|
| `ValidationError` | a value breaks an upstream limit *before* sending (`exc.field` is a path such as `embed.fields.2.value`) | fix the value; nothing was sent, nothing was charged |
| `MediaError` subclasses | file too large, wrong type, unreadable, untrusted URL | see [Images](media.md) |
| `NetworkError` | DNS, TLS, refused/reset connection, pool exhausted (`exc.reason`) | read-only calls were already retried; check connectivity |
| `RequestTimeoutError` | `exc.phase` says which timeout fired | tune the timeout in [`HTTPConfig`](configuration.md) |
| `ProtocolError` | a body that is not JSON, an empty body where one is required, an invalid envelope, an oversized response, or any redirect | report it; the redacted preview is in the message |
| `DeliveryUncertainError` | a send/upload/profile change may or may not have happened | see [Retry and idempotency](retry-and-idempotency.md) |
| `CircuitOpenError` | the optional circuit breaker is open; the last failure is the `__cause__` | wait for the recovery timeout |
| `RateLimitWaitTimeoutError` / `RateLimitQueueFullError` | the **client-side** limiter could not give you a slot within `max_wait` / `max_queue` | slow down or raise the limits; see [Rate limiting](rate-limiting.md) |
| `ClosedClientError` | the client was closed | create a new client |
| `ConfigurationError` | a bad token, an invalid combination, a network setting without admin approval | fix the configuration |
| `MissingDependencyError` | an optional extra is not installed | run the `pip install` command in the message |
| `CapabilityError` | e.g. a developer bot asked to join a live room | check `await bot.capabilities()` first |

A **successful HTTP status can still carry an API error** (`anarchy:statuscode` not `0`): the SDK raises the matching
class with `http_status` set to what the server sent. A non-JSON error page (`502 Bad Gateway` from a proxy, an HTML
maintenance page, an empty `404`) becomes a `ProtocolError`. The exceptions are `401` and `429`, where the status alone
identifies the family: you get an `UnknownAPIError` that is also an `AuthenticationError` / `RateLimitError`, with
`cause=None`. The SDK never invents a cause the server did not send.

## Forward compatibility

Upstream promises that `/bot-api/v1` only grows: new routes, fields, event types **and `anarchy:error` values**. A cause
this SDK version has never seen is raised as `UnknownAPIError`, which also inherits the family implied by the HTTP
status, so the generic handlers keep working:

```python
# doctest: run
from AnarchyBots.exceptions import RateLimitError, UnknownAPIError, error_from_response

exc = error_from_response(
    http_status=429,
    body={
        "anarchy:error": "some_future_cause",
        "anarchy:statuscode": 9999,
        "anarchy:message": "Slow down",
    },
    headers={"Retry-After": "3"},
    method="GET",
    endpoint="GET /me",
)
assert isinstance(exc, UnknownAPIError) and isinstance(exc, RateLimitError)
print(exc.cause, exc.retry_after)  # some_future_cause 3.0
```

Unknown response fields and unknown event types are kept as well (`model.extras`, `UnknownEvent`), so an upstream
addition never breaks a running bot.

# REST resources

Each resource namespace exists on both clients (`bot.profile`, `bot.messages`, `bot.threads`, `bot.media`, `bot.events`,
`bot.webhooks`, `bot.live`) with identical names and signatures; the async versions are coroutines. This page maps **every
documented endpoint** to the SDK method that calls it and to the upstream reference for it. Rate rules are explained in
[Rate limiting](../rate-limiting.md), error causes in [Errors](../errors.md).

| Endpoint | SDK method(s) | Who | Rate rule(s) | Upstream reference |
|---|---|---|---|---|
| `GET /me` | `me()`, `capabilities()`, `threads.list()`, `webhooks.health()` | developer, community | `bot-read` | [ref-me](https://api.anarchyapps.org/developers/bots#ref-me) |
| `PATCH /me` | `profile.update(...)`, `profile.get()` (sends `{}`), `profile.set_name`, `set_status`, `clear_status`, `set_command_prefix`, `set_bio`, `set_colors`, `set_cover_animation`, `remove_cover`, `reorder_gallery`, `set_gallery_caption`, `remove_gallery_image` | developer, community | `bot-profile` | [ref-patchMe](https://api.anarchyapps.org/developers/bots#ref-patchMe) |
| `PUT /me/icon` | `profile.set_icon(source)` | developer, community | `bot-icon` | [ref-icon](https://api.anarchyapps.org/developers/bots#ref-icon) |
| `PUT /me/cover` | `profile.set_cover(source)` | developer, community | `bot-icon` | [ref-cover](https://api.anarchyapps.org/developers/bots#ref-cover) |
| `POST /me/gallery` | `profile.add_gallery_image(source)` | developer, community | `bot-icon` | [ref-gallery](https://api.anarchyapps.org/developers/bots#ref-gallery) |
| `POST /media` | `media.upload(source)`, `upload_media(source)` | developer, community | `bot-media` | [ref-media](https://api.anarchyapps.org/developers/bots#ref-media) |
| `GET /threads/:threadId` | `threads.get(thread_id)` | developer, community | `bot-read` | [ref-thread](https://api.anarchyapps.org/developers/bots#ref-thread) |
| `GET /events` | `events.poll(...)`, `events.stream(...)` | developer, community | `bot-events` | [ref-events](https://api.anarchyapps.org/developers/bots#ref-events) |
| `POST /events/test` | `events.test()`, `webhooks.test()` | developer, community | `bot-test` | [ref-eventsTest](https://api.anarchyapps.org/developers/bots#ref-eventsTest) |
| `GET /webhook/failures` | `webhooks.failures(limit)` | developer, community | `bot-events` | [ref-failures](https://api.anarchyapps.org/developers/bots#ref-failures) |
| `POST /threads/:threadId/messages` | `messages.send(...)`, `send_message(...)`, `messages.send_photo(...)`, `messages.send_embed(...)`, `messages.reply(...)` | developer, community | `bot-send`, `bot-thread` | [ref-send](https://api.anarchyapps.org/developers/bots#ref-send) |
| `GET /threads/:threadId/messages/:messageId` | `messages.get(...)`, `get_message(...)` | developer, community | `bot-read` | [ref-message](https://api.anarchyapps.org/developers/bots#ref-message) |
| `PATCH /threads/:threadId/messages/:messageId` | `messages.edit(...)`, `edit_message(...)`, `messages.remove_buttons(...)`, `messages.edit_text_or_remove_buttons(...)` | developer, community | `bot-edit`, `bot-thread` | [ref-edit](https://api.anarchyapps.org/developers/bots#ref-edit) |
| `DELETE /threads/:threadId/messages/:messageId` | `messages.delete(..., missing_ok=False)`, `delete_message(...)` | developer, community | `bot-edit`, `bot-thread` | [ref-delete](https://api.anarchyapps.org/developers/bots#ref-delete) |
| `GET /live-rooms` | `live.list_rooms()` | **community** | `bot-live` | [ref-liveRooms](https://api.anarchyapps.org/developers/bots#ref-liveRooms) |
| `POST /live-rooms/:threadId/join` | `live.join(thread_id)` (returns the LiveKit grant) | **community** | `bot-live` | [ref-join](https://api.anarchyapps.org/developers/bots#ref-join) |
| `POST /live-rooms/:threadId/leave` | `live.leave(thread_id)` | **community** | `bot-live` | [ref-leave](https://api.anarchyapps.org/developers/bots#ref-leave) |

Everything in the *SDK method* column is a **thin, documented wrapper over exactly that endpoint**. SDK-level conveniences that
combine calls (gallery reordering reads the profile first, `edit_text_or_remove_buttons` falls back when the 15-minute edit
window is closed) are marked as such in their docstrings; see [Native vs SDK](../native-vs-sdk.md).

`media` `source` arguments accept `bytes`, `bytearray`, `memoryview`, a `pathlib.Path`, a path `str` or a binary file object; a
`str` that looks like a URL is **refused** (the server fetches nothing from outside, and neither does the SDK).

## Resource classes

::: AnarchyBots.resources.profile

::: AnarchyBots.resources.messages

::: AnarchyBots.resources.threads

::: AnarchyBots.resources.media

::: AnarchyBots.resources.events

::: AnarchyBots.resources.webhooks

::: AnarchyBots.resources.live

::: AnarchyBots.resources.results

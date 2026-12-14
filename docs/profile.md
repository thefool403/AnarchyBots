# Profile and gallery

A bot has almost the same profile as a person: name, picture, bio, cover, background and accent colour, cover animation
and a gallery of up to 50 images - one profile for all communities. Upstream:
<https://api.anarchyapps.org/developers/bots#perfil>.

## Omitted versus null

Upstream: *"What you do not send does not change; null clears a color or the animation."* The SDK keeps that
distinction exactly:

```python
from AnarchyBots import UNSET

await bot.profile.update(name="DJ")  # only the name is sent
await bot.profile.update(status=None)  # sends {"status": null}: clears the seat status
await bot.profile.update(name=UNSET, bio="")  # UNSET == "do not send"; "" is a real value
```

`update()` with no field at all raises `ValidationError` (an empty `PATCH /me {}` only *reads*; use `profile.get()`,
which still counts toward `bot-profile`). `GET /me` does not include the profile.

| Setting | Method | Limits |
|---|---|---|
| name | `set_name(name)` | 1-32 characters; may not pose as staff or the Team |
| seat status | `set_status(text)` / `clear_status()` | up to 40 characters |
| command prefix | `set_command_prefix(prefix)` | 1-3 of `! $ % & * + - = ~ > ;` |
| bio | `set_bio(text \| None)` | up to 10000 characters, rich text (`[B]`, `[IMG=refId]`); do not write the `BOT` line |
| colours | `set_colors(background=..., accent=...)` | background `#RRGGBB` or `#RRGGBBAA`, accent `#RRGGBB`; `None` clears |
| cover animation | `set_cover_animation("slow,blur")` or `["slow", "blur"]` | `none` or `slow`, plus `blur`; `None` clears |
| picture / cover | `set_icon(src)`, `set_cover(src)`, `remove_cover()` | PNG/JPEG/WebP/GIF up to 512 KB |

Frames, name styles, nameplates and profile borders are chosen by the bot owner in the app; the token cannot.

## Gallery

`add_gallery_image(src)` appends an image and returns the server-assigned `refId` in `result.added.ref_id`; the bio
shows it with `[IMG=refId]`. Upstream's `gallery` field is *"the new list by refId; an image you do not name is
removed"*, which makes a naive reorder dangerous. The helpers below therefore read the profile first and then write
the **complete** list:

```python
added = await bot.profile.add_gallery_image(Path("logo.png"))
ref = added.added.ref_id
await bot.profile.reorder_gallery([ref, "h1x0c3"])  # unlisted images stay, after the listed ones
await bot.profile.reorder_gallery(
    [ref], drop_unlisted=True
)  # ...unless you ask for them to be dropped
await bot.profile.set_gallery_caption(ref, "Logo")  # up to 200 characters; None removes it
await bot.profile.remove_gallery_image("h1x0c3")
```

* Each helper costs **two** `bot-profile` charges (read + write) and is **not atomic**: upstream has no
  compare-and-set, so a concurrent writer can be overwritten. Keep one writer per bot.
* Naming a `refId` that is not in the gallery fails locally (`ValidationError`) after the read and before any write.
* Image uploads share the `bot-icon` rule (burst 3, then 1 per minute, 10 per hour): do not upload in a loop.

## Results

Every write returns `ProfileResult(bot, profile, added)`. A write also refreshes the client's cached identity (the new
name appears in `bot.identity`) while keeping `kind` and `events_mode`, which profile answers do not carry.

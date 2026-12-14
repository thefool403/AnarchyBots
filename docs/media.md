# Images

Upstream: <https://api.anarchyapps.org/developers/bots#mensajes> ("Photos and embeds", added 2026-11-29).

## The upload

`POST /media` takes the **raw image bytes** as the request body - not multipart, and never a URL: the server fetches
nothing from outside. A PNG, JPEG, WebP or GIF up to 512 KB goes through the same checks as a person's photo and is
stored as WebP (an animated GIF stays animated). The answer's `media.url` is an address on the Anarchy server, and
**only such a URL** works as a message `image` or an `embed.image`.

```python
upload = await bot.media.upload(b"...")  # bytes / bytearray / memoryview
upload = await bot.media.upload(Path("podium.png"))  # pathlib.Path, or a str path
with open("podium.png", "rb") as fh:
    upload = await bot.media.upload(fh)  # a binary file object
```

### Checked locally before any byte is sent

* **Real size** - at most 512 KB + 1 byte is ever read from a file or stream, whatever its real length.
* **Signature** - the type is sniffed from the bytes (PNG, JPEG, WebP, GIF); a file extension or a claimed MIME type is
  never trusted. SVG, BMP, HTML and truncated/garbled files raise `UnsupportedMediaTypeError` / `MalformedMediaError`.
* **No URLs, no network** - a `str` that looks like a URL (`http://`, `https://`, `file:`, `data:` ...) is refused with
  `MediaSourceError`. UNC paths, Windows device names and non-regular files are refused too.

All of these are subclasses of `MediaError`. The SDK also raises the server-side causes (`PayloadTooLargeError`,
`InvalidImageError`, `ImageBusyError`) as `MediaError`s, so one `except MediaError` covers both.

## Which URLs may be sent

The SDK never forwards an arbitrary external image URL. Each client keeps an allow-list (`bot.media.guard`) of URLs the
server returned from `media.upload` or from a profile image upload. `messages.send(image=...)` and `Embed(image=...)`
are checked against it and an unknown URL raises `UntrustedMediaUrlError` **before** a request exists. If you stored an
earlier upload's URL yourself, opt in explicitly: `bot.media.trust_url(url)`. Never trust a URL that came from chat text.

## `Content-Type` of the raw upload

The upstream curl examples send the real MIME type (`image/png`); the official TypeScript client sends
`application/octet-stream`. The server inspects the bytes either way, so the SDK follows the documentation by default
(`"sniffed"`). If a deployment ever needs the other form: `AsyncAnarchyClient(..., upload_content_type="octet-stream")`.
This is recorded as an upstream ambiguity in [known limitations](known-limitations.md).

## Reusing uploads

`media.upload` is rate limited (`bot-media`: burst 5, then 1 per 6 s, 100 per hour, and a daily budget on the owner's
account). Reuse the returned URL for several sends, or let the client do it:

```python
bot = AsyncAnarchyClient(
    token=TOKEN, media_cache=True
)  # or a configured AnarchyBot.media.MediaCache(ttl=...)
await bot.media.upload(data)  # request
await bot.media.upload(data)  # cache hit: no request (use_cache=False forces an upload)
bot.media.cache.invalidate(url)  # explicit invalidation; cache.clear() drops everything
```

The cache is per client, bounded and expiring; it is **off** by default.

## Resizing (optional)

Images over 512 KB are rejected, not silently shrunk. With the `media` extra (`pip install "anarchy-bot-sdk[media]"`,
Pillow) `AnarchyBot.media.fit_image(data, max_bytes=...)` resizes or converts with decompression-bomb protection
before you upload. Pillow is only imported when you call it.

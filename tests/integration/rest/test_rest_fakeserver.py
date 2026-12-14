"""End-to-end REST behaviour of both clients against the stateful fake Anarchy server."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient, Button, Embed
from AnarchyBots.config import ClientConfig, RateLimitConfig, RetryConfig
from AnarchyBots.exceptions import (
    DeliveryUncertainError,
    EditWindowClosedError,
    NotEditableError,
    NotInChatError,
    RoomKickedError,
    TooManyRoomsError,
    UnknownAPIError,
    WebhookModeError,
)
from AnarchyBots.media import UntrustedMediaUrlError

if TYPE_CHECKING:
    from collections.abc import Callable


pytestmark = pytest.mark.integration

PNG = (Path(__file__).parents[2] / "fixtures" / "images" / "tiny.png").read_bytes()


async def test_message_lifecycle(bot: Any, world: Any, call: Callable[..., Any]) -> None:
    identity = await call(bot.me)
    assert identity.bot.kind == "developer"
    assert [t.thread_id for t in identity.threads] == [world.thread.thread_id]

    sent = await call(
        bot.messages.send,
        world.thread.thread_id,
        "¿Seguimos?",
        buttons=[Button(id="si", label="Sí"), Button(id="no", label="No")],
    )
    assert sent.content == "¿Seguimos?"
    assert [b.id for b in sent.buttons] == ["si", "no"]

    edited = await call(
        bot.messages.edit, world.thread.thread_id, sent.message_id, content="Votación cerrada"
    )
    assert edited.content == "Votación cerrada"
    assert edited.edited_time is not None

    stripped = await call(
        bot.messages.remove_buttons, world.thread.thread_id, sent.message_id, ["no"]
    )
    assert [b.id for b in stripped.buttons] == ["si"]
    await call(bot.messages.remove_buttons, world.thread.thread_id, sent.message_id)
    read = await call(bot.messages.get, world.thread.thread_id, sent.message_id)
    assert read.own is True
    assert read.buttons == ()

    assert await call(bot.messages.delete, world.thread.thread_id, sent.message_id) is True
    assert (
        await call(bot.messages.delete, world.thread.thread_id, sent.message_id, missing_ok=True)
        is False
    )


async def test_server_side_membership_rule_is_mapped(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    other = world.server.add_thread(title="Elsewhere")
    with pytest.raises(NotInChatError):
        await call(bot.messages.send, other.thread_id, "hi")


async def test_photo_and_embed_with_uploaded_images(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    upload = await call(bot.media.upload, PNG)
    assert upload.url.endswith(".webp")  # stored as WebP, like a person's photo
    photo = await call(bot.messages.send_photo, world.thread.thread_id, upload)
    assert photo.is_photo is True
    assert photo.image_url == upload.url

    card = await call(
        bot.messages.send_embed,
        world.thread.thread_id,
        Embed(title="Partida terminada").add_field("Puntos", "12", inline=True).set_image(upload),
        content="Resultado:",
        buttons=[("otra", "Otra partida")],
    )
    assert card.embed is not None
    assert card.embed.image == upload.url
    assert [f.name for f in card.embed.fields] == ["Puntos"]

    # a photo/embed text cannot be edited
    with pytest.raises(NotEditableError):
        await call(bot.messages.edit, world.thread.thread_id, photo.message_id, content="x")

    with pytest.raises(UntrustedMediaUrlError):
        await call(
            bot.messages.send, world.thread.thread_id, image="https://elsewhere.example.test/x.png"
        )


async def test_idempotent_send_survives_a_lost_response(
    flavor: str, world: Any, call: Callable[..., Any]
) -> None:
    """The message was stored but the answer never arrived: the retry reuses the key and posts nothing new."""
    client = world.client(flavor)
    try:
        world.server.fail_next("POST", "/threads/*/messages", drop_response=True)
        sent = await call(client.messages.send, world.thread.thread_id, "Ya empezó")
        assert sent.replayed is True  # the retry was answered with the FIRST message
        stored = [m for m in world.thread.messages.values() if m.author_kind == "bot"]
        assert len(stored) == 1
        assert stored[0].message_id == sent.message_id
        keys = {
            r.headers.get("idempotency-key")
            for r in world.server.requests_to("POST /threads/:threadId/messages")
        }
        assert len(keys) == 1
    finally:
        await _close(client)


async def test_uncertain_delivery_is_reported_then_resolved_with_the_same_key(
    flavor: str, world: Any, call: Callable[..., Any]
) -> None:
    config = ClientConfig(
        rate_limit=RateLimitConfig(enabled=False), retry=RetryConfig(max_attempts=1)
    )
    client = world.client(flavor, config=config)
    try:
        world.server.fail_next("POST", "/threads/*/messages", drop="reset", process_first=True)
        with pytest.raises(DeliveryUncertainError) as caught:
            await call(
                client.messages.send,
                world.thread.thread_id,
                "pedido-42",
                idempotency_key="order-42",
            )
        assert caught.value.idempotency_key == "order-42"
        again = await call(
            client.messages.send,
            world.thread.thread_id,
            "pedido-42",
            idempotency_key=caught.value.idempotency_key,
        )
        assert again.replayed is True
        assert len([m for m in world.thread.messages.values() if m.author_kind == "bot"]) == 1
    finally:
        await _close(client)


async def test_server_rate_limit_is_honoured_with_retry_after(
    flavor: str, world: Any, call: Callable[..., Any]
) -> None:
    world.server.enable_rate_limits()
    client = world.client(flavor)  # client-side limiter off: only the server pushes back
    try:
        ids = []
        for i in range(
            7
        ):  # bot-send burst is 5; the next ones are answered 429 and retried after Retry-After
            sent = await call(client.messages.send, world.thread.thread_id, f"m{i}")
            ids.append(sent.message_id)
        assert len(set(ids)) == 7  # exactly one message per logical send, no duplicates
        assert any(d >= 1.0 for d in world.clock.sleeps)  # it waited what Retry-After said
    finally:
        await _close(client)


async def test_client_side_limiter_prevents_most_429s(
    flavor: str, world: Any, call: Callable[..., Any]
) -> None:
    world.server.enable_rate_limits()
    client = world.client(flavor, config=ClientConfig())  # default limiter on
    try:
        for i in range(12):
            await call(client.messages.send, world.thread.thread_id, f"m{i}")
        statuses = [r.status for r in world.server.requests_to("POST /threads/:threadId/messages")]
        assert statuses.count(429) == 0
        assert len(statuses) == 12
    finally:
        await _close(client)


async def test_edit_window_closes_after_fifteen_minutes(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    sent = await call(
        bot.messages.send, world.thread.thread_id, "¿Quién gana?", buttons=[("a", "A")]
    )
    world.clock.advance(16 * 60)
    with pytest.raises(EditWindowClosedError):
        await call(bot.messages.edit, world.thread.thread_id, sent.message_id, content="late")
    result = await call(
        bot.messages.edit_text_or_remove_buttons, world.thread.thread_id, sent.message_id, "Gana A"
    )
    assert (result.text_edited, result.edit_window_closed, result.buttons_removed) == (
        False,
        True,
        True,
    )
    assert result.message.buttons == ()


async def test_profile_and_gallery_lifecycle(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    await call(bot.profile.set_name, "DJ Lofi")
    await call(bot.profile.set_status, "Sonando: lofi")
    result = await call(bot.profile.set_colors, accent="#5865F2", background="#00000080")
    assert result.profile.accent_color == "#5865F2"
    ids = []
    for _ in range(3):
        added = await call(bot.profile.add_gallery_image, PNG)
        ids.append(added.added.ref_id)
    await call(bot.profile.reorder_gallery, [ids[2], ids[0]])
    await call(bot.profile.set_gallery_caption, ids[0], "Logo")
    await call(bot.profile.remove_gallery_image, ids[1])
    profile = await call(bot.profile.get)
    assert profile.gallery_ref_ids() == (ids[2], ids[0])
    assert [g.caption for g in profile.gallery] == [None, "Logo"]
    await call(bot.profile.set_cover, PNG)
    assert (await call(bot.profile.get)).cover is not None
    cleared = await call(bot.profile.remove_cover)
    assert cleared.profile.cover is None
    cleared = await call(bot.profile.clear_status)
    assert cleared.bot.status_text is None
    assert (await call(bot.me)).bot.name == "DJ Lofi"


async def test_events_roundtrip_with_commands_buttons_and_threads(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    await call(bot.events.poll)  # first call wakes the queue
    world.server.say(world.thread, world.user, "!ping now")
    sent = await call(
        bot.messages.send, world.thread.thread_id, "pong", buttons=[("again", "Otra vez")]
    )
    world.server.press_button(world.thread, sent.message_id, "again", world.user)
    page = await call(bot.events.poll, after="0", types=["message", "interaction"])
    kinds = [e.type for e in page.events]
    assert kinds == ["message", "interaction"]
    message = page.events[0]
    assert message.command.name == "ping"
    assert tuple(message.command.args) == ("now",)
    assert message.message.author.role == 101
    assert page.events[1].button_id == "again"
    assert page.missed is False

    nothing = await call(
        bot.events.poll, after=page.cursor, wait=1
    )  # long poll, answered empty after the wait
    assert nothing.events == []
    assert (await call(bot.events.test)).delivery.via == "queue"


async def test_polling_a_webhook_bot_is_a_terminal_conflict(
    flavor: str, world: Any, call: Callable[..., Any]
) -> None:
    world.server.set_webhook(
        world.bot, "https://hooks.example.test/in", handler=lambda body, headers: 200
    )
    client = world.client(flavor)
    try:
        with pytest.raises(WebhookModeError):
            await call(client.events.poll)
        assert (await call(client.me)).bot.events_mode == "webhook"
        health = await call(client.webhooks.health)
        assert health is not None
        assert health.paused is False
        delivery = await call(client.webhooks.test)
        assert delivery.delivery.via == "webhook"
        assert delivery.delivery.ok is True
        failures = await call(client.webhooks.failures)
        assert failures.webhook_url == "https://hooks.example.test/in"
    finally:
        await _close(client)


async def test_community_bot_live_rooms(flavor: str, world: Any, call: Callable[..., Any]) -> None:
    community = world.server.create_bot(kind="community", name="Radio")
    rooms = [world.server.add_live_room(title=f"Sala {i}") for i in range(4)]
    for room in rooms:
        world.server.add_bot_to_thread(community, room.thread_id)
    client = world.client(flavor, bot=community)
    try:
        caps = await call(client.capabilities)
        assert caps.can_join_live_rooms is True
        listed = await call(client.live.list_rooms)
        assert {r.thread_id for r in listed} == {r.thread_id for r in rooms}
        grant = await call(client.live.join, rooms[0].thread_id)
        assert grant.is_expired() is False
        assert "eyJ" not in repr(grant)
        await call(client.live.join, rooms[1].thread_id)
        await call(client.live.join, rooms[2].thread_id)
        with pytest.raises(TooManyRoomsError):
            await call(client.live.join, rooms[3].thread_id)
        world.server.kick_bot(community, rooms[0])
        with pytest.raises(RoomKickedError) as caught:
            await call(client.live.join, rooms[0].thread_id)
        assert caught.value.cooldown_seconds > 0
        await call(client.live.leave, rooms[1].thread_id)
        assert any(r.joined for r in await call(client.live.list_rooms))
    finally:
        await _close(client)


async def test_a_developer_bot_never_reaches_the_live_endpoints(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    await call(bot.me)
    world.server.clear_requests()
    from AnarchyBots.exceptions import CapabilityError

    with pytest.raises(CapabilityError):
        await call(bot.live.join, "1")
    assert world.server.requests == []  # refused locally, nothing was sent


async def test_twenty_concurrent_bots_stay_isolated(world: Any) -> None:
    bots = [world.server.create_bot(name=f"Bot {i}") for i in range(20)]
    chats = [world.server.add_thread(title=f"Chat {i}") for i in range(20)]
    for b, c in zip(bots, chats, strict=True):
        world.server.add_bot_to_thread(b, c)
    clients = [world.client("async", bot=b, bot_id=b.bot_id) for b in bots]
    try:
        identities = await asyncio.gather(*(c.me() for c in clients))
        assert [i.bot.bot_id for i in identities] == [b.bot_id for b in bots]
        sent = await asyncio.gather(
            *(
                c.messages.send(t.thread_id, f"hello from {i}")
                for i, (c, t) in enumerate(zip(clients, chats, strict=True))
            )
        )
        assert len({m.message_id for m in sent}) == 20
        # each bot can only reach its own chat
        with pytest.raises(NotInChatError):
            await clients[0].messages.send(chats[1].thread_id, "intruder")
        assert len({id(c.media.guard) for c in clients}) == 20
        assert {c.rate_limiter.bot_key for c in clients} == {b.bot_id for b in bots}  # type: ignore[union-attr]
    finally:
        await asyncio.gather(*(c.aclose() for c in clients))


async def test_unknown_future_error_cause_from_the_server_is_not_fatal(
    bot: Any, world: Any, call: Callable[..., Any]
) -> None:
    world.server.fail_next(
        "GET",
        "/me",
        status=418,
        body={
            "anarchy:statuscode": 4180,
            "anarchy:error": "teapot_overflow",
            "anarchy:message": "short and stout",
        },
    )
    with pytest.raises(UnknownAPIError) as caught:
        await call(bot.me)
    assert caught.value.cause == "teapot_overflow"
    assert (await call(bot.me)).bot.name == "DJ"  # the client is still healthy


async def _close(client: Any) -> None:
    if isinstance(client, AsyncAnarchyClient):
        await client.aclose()
    else:
        assert isinstance(client, AnarchyClient)
        client.close()

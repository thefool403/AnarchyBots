"""Response models: bot identity, threads, envelope, webhook diagnostics, live rooms/grants."""

from __future__ import annotations

# ruff: noqa: PT018  (compound asserts keep related checks together)
import copy
import json
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest

from AnarchyBots.models import (
    ApiEnvelope,
    BotIdentity,
    BotInfo,
    BotKind,
    ChannelType,
    CommandInfo,
    DeliveryReason,
    DeliveryResult,
    DeliveryVia,
    EventsMode,
    LiveGrant,
    LiveRoom,
    MediaUpload,
    MessageAuthor,
    PingInfo,
    TestDelivery,
    Thread,
    User,
    WebhookFailure,
    WebhookFailures,
    WebhookHealth,
)

DOC_ME: dict[str, Any] = {
    "bot": {
        "botId": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
        "name": "DJ",
        "webhookUrl": None,
        "status": 0,
        "ndcId": 12,
        "readAllMessages": False,
        "commandPrefix": "!",
        "statusText": None,
        "createdTime": "2026-11-11T12:00:00.000Z",
        "icon": "https://cdn.example.test/media/icon.webp",
        "kind": "community",
        "eventsMode": "polling",
    },
    "threadIds": ["48213"],
    "threadList": [
        {
            "threadId": "48213",
            "ndcId": 12,
            "title": "General",
            "icon": None,
            "addedTime": "2026-11-11T12:00:00.000Z",
        }
    ],
    "webhook": None,
}


class TestBotIdentity:
    def test_doc_example(self) -> None:
        me = BotIdentity.model_validate(DOC_ME)
        assert me.bot_id == "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
        assert me.is_community and me.kind == "community"
        assert me.bot.uses_polling and not me.bot.uses_webhook and not me.bot.is_developer
        assert me.thread_ids == ("48213",)
        assert me.threads[0].title == "General" and me.threads[0].icon is None
        assert me.webhook is None
        assert me.thread("48213") is me.threads[0] and me.thread("1") is None
        assert me.bot.created_time == datetime(2026, 11, 11, 12, tzinfo=UTC)

    def test_empty_account(self) -> None:
        wire = copy.deepcopy(DOC_ME)
        wire.update(threadIds=[], threadList=[])
        wire["bot"].update(kind="developer", ndcId=None, eventsMode="polling")
        me = BotIdentity.model_validate(wire)
        assert (
            me.threads == ()
            and not me.is_community
            and me.bot.is_developer
            and me.bot.ndc_id is None
        )

    def test_profile_write_bot_has_no_kind(self) -> None:
        wire = {k: v for k, v in DOC_ME["bot"].items() if k not in ("kind", "eventsMode")}
        bot = BotInfo.model_validate(wire)
        assert bot.kind is None and bot.events_mode is None
        assert not bot.is_community and not bot.uses_polling

    def test_unknown_kind_and_mode_are_preserved(self) -> None:
        wire = copy.deepcopy(DOC_ME)
        wire["bot"].update(kind="enterprise", eventsMode="websocket", brandNew=True)
        me = BotIdentity.model_validate(wire)
        assert me.kind == "enterprise" and me.bot.events_mode == "websocket"
        assert me.bot.extras == {"brandNew": True}
        assert not me.is_community

    def test_enum_constants_compare_equal_to_strings(self) -> None:
        assert BotKind.COMMUNITY == "community" and BotKind.DEVELOPER == "developer"
        assert EventsMode.POLLING == "polling" and EventsMode.WEBHOOK == "webhook"

    def test_webhook_health(self) -> None:
        wire = copy.deepcopy(DOC_ME)
        wire["webhook"] = {
            "lastSuccessTime": "2026-11-11T11:00:00.000Z",
            "lastFailureTime": "2026-11-11T12:00:00.000Z",
            "lastFailureReason": "http_error",
            "failureStreak": 10,
            "paused": True,
        }
        health = BotIdentity.model_validate(wire).webhook
        assert isinstance(health, WebhookHealth)
        assert (
            health.paused
            and health.failure_streak == 10
            and health.last_failure_reason == "http_error"
        )
        assert health.last_success_time == datetime(2026, 11, 11, 11, tzinfo=UTC)

    def test_webhook_health_defaults(self) -> None:
        health = WebhookHealth.model_validate({})
        assert (health.paused, health.failure_streak, health.last_failure_time) == (False, 0, None)

    def test_thread_ids_stay_strings(self) -> None:
        wire = copy.deepcopy(DOC_ME)
        wire["threadIds"] = [48213, "9" * 30]
        wire["threadList"][0]["threadId"] = 48213
        me = BotIdentity.model_validate(wire)
        # ``threadIds`` is a tuple of str: numeric ids must be coerced to str, never kept as int.
        assert all(isinstance(t, str) for t in me.thread_ids)
        assert me.threads[0].thread_id == "48213"


class TestUsers:
    def test_message_author_roles(self) -> None:
        base = {"uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "nickname": "Ana"}
        for role, staff in ((100, True), (101, True), (102, True), (None, False), (7, False)):
            author = MessageAuthor.model_validate({**base, "role": role, "level": 7})
            assert author.is_staff is staff
        assert MessageAuthor.model_validate(base).level == 0

    def test_user_has_no_role(self) -> None:
        user = User.model_validate({"uid": "u", "nickname": None})
        assert user.nickname is None and "role" not in User.model_fields


class TestThread:
    def test_community_bot_only_through_the_room(self) -> None:
        thread = Thread.model_validate(
            {"threadId": "1", "ndcId": 12, "title": "Música", "icon": None, "addedTime": None}
        )
        assert thread.added_time is None

    def test_get_thread_answer(self) -> None:
        thread = Thread.model_validate(
            {
                "threadId": "48213",
                "ndcId": 12,
                "title": "General",
                "icon": None,
                "addedTime": "2026-11-11T12:00:00.000Z",
            }
        )
        assert thread.added_time is not None and thread.added_time.tzinfo is not None


class TestEnvelope:
    def test_success(self) -> None:
        envelope = ApiEnvelope.model_validate(
            {
                "anarchy:statuscode": 0,
                "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
                "anarchy:duration": "4",
                "bot": {},
            }
        )
        assert envelope.statuscode == 0 and envelope.duration == "4" and not envelope.is_error
        assert envelope.timestamp == datetime(2026, 11, 11, 12, 0, 0, 123000, tzinfo=UTC)
        assert envelope.extras == {}  # body keys are not retained

    def test_error_payload(self) -> None:
        envelope = ApiEnvelope.model_validate(
            {
                "anarchy:statuscode": 3210,
                "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
                "anarchy:duration": "2",
                "anarchy:message": "The bot is not in this chat",
                "anarchy:error": "not_in_chat",
                "anarchy:field": "body.buttons.0.label",
            }
        )
        assert (
            envelope.is_error
            and envelope.error == "not_in_chat"
            and envelope.field == "body.buttons.0.label"
        )
        assert envelope.message == "The bot is not in this chat"

    def test_api_error_inside_a_2xx_is_detected_by_error_or_statuscode(self) -> None:
        assert ApiEnvelope.model_validate({"anarchy:statuscode": 3250}).is_error
        assert ApiEnvelope.model_validate({"anarchy:error": "invalid_cursor"}).is_error
        assert not ApiEnvelope.model_validate({}).is_error

    def test_numeric_duration_is_tolerated(self) -> None:
        assert ApiEnvelope.model_validate({"anarchy:duration": 4}).duration == "4"

    def test_body_keys_never_collide_with_envelope_field_names(self) -> None:
        # ``message`` is both an envelope field name and the key of a send/edit answer's object.
        envelope = ApiEnvelope.model_validate(
            {
                "anarchy:statuscode": 0,
                "message": {"messageId": "1"},
                "error": "x",
                "field": "y",
                "timestamp": 5,
            }
        )
        assert envelope.message is None and envelope.error is None and envelope.field is None
        assert envelope.timestamp is None and not envelope.is_error


class TestWebhookDiagnostics:
    DOC_TEST: ClassVar[dict[str, Any]] = {
        "event": {
            "type": "ping",
            "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000099",
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        },
        "delivery": {
            "via": "webhook",
            "ok": False,
            "attempts": 3,
            "status": 500,
            "reason": "http_error",
            "durationMs": 2710,
        },
    }

    def test_doc_example(self) -> None:
        result = TestDelivery.model_validate(self.DOC_TEST)
        assert isinstance(result.event, PingInfo) and result.event.type == "ping"
        assert result.delivery.via == DeliveryVia.WEBHOOK and not result.delivery.ok
        assert (result.delivery.attempts, result.delivery.status, result.delivery.duration_ms) == (
            3,
            500,
            2710,
        )
        assert result.delivery.reason == DeliveryReason.HTTP_ERROR

    def test_queue_delivery_without_optional_parts(self) -> None:
        delivery = DeliveryResult.model_validate(
            {"via": "queue", "ok": True, "attempts": 1, "durationMs": 3}
        )
        assert delivery.status is None and delivery.reason is None and delivery.detail is None

    def test_unknown_reason_is_preserved(self) -> None:
        delivery = DeliveryResult.model_validate(
            {"via": "webhook", "ok": False, "reason": "tls_error", "detail": "x"}
        )
        assert delivery.reason == "tls_error"
        assert {r.value for r in DeliveryReason} == {
            "http_error",
            "timeout",
            "network",
            "busy",
            "url_rejected",
        }

    def test_failures_doc_example(self) -> None:
        failures = WebhookFailures.model_validate(
            {
                "webhookUrl": "https://bot.example/hook",
                "failureList": [
                    {
                        "eventId": "1d2e3f40-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
                        "type": "message",
                        "threadId": "48213",
                        "time": "2026-11-11T12:00:00.000Z",
                        "reason": "http_error",
                        "status": 500,
                        "attempts": 3,
                    }
                ],
            }
        )
        assert failures.webhook_url == "https://bot.example/hook"
        failure = failures.failures[0]
        assert (
            isinstance(failure, WebhookFailure)
            and failure.thread_id == "48213"
            and failure.status == 500
        )

    def test_failures_without_webhook(self) -> None:
        failures = WebhookFailures.model_validate({"webhookUrl": None, "failureList": []})
        assert failures.webhook_url is None and failures.failures == ()
        assert WebhookFailures.model_validate({}).failures == ()

    def test_failure_of_a_non_chat_event(self) -> None:
        failure = WebhookFailure.model_validate(
            {
                "eventId": "e",
                "type": "ping",
                "threadId": None,
                "time": None,
                "reason": "timeout",
                "status": None,
                "attempts": 1,
            }
        )
        assert failure.thread_id is None and failure.status is None


class TestLive:
    def test_room(self) -> None:
        room = LiveRoom.model_validate(
            {
                "threadId": "48213",
                "title": "Música",
                "channelType": "voice",
                "participantCount": 4,
                "joined": False,
            }
        )
        assert (
            room.channel_type == ChannelType.VOICE
            and room.participant_count == 4
            and not room.joined
        )
        assert ChannelType.VIDEO == "video"

    def test_grant_is_a_secret(self) -> None:
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.signature-part"
        grant = LiveGrant.model_validate(
            {
                "url": "wss://live.example.test",
                "token": token,
                "identity": "bot:6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b:3f9a1c2b7d4e",
            }
        )
        for rendering in (
            repr(grant),
            str(grant),
            str(grant.model_dump()),
            grant.model_dump_json(),
            json.dumps(grant.to_wire()),
            str(grant.raw),
            f"{grant!r} {grant!s}",
        ):
            assert token not in rendering
            assert "signature-part" not in rendering
        assert grant.reveal_token() == token
        assert grant.to_wire()["token"] == "**********"

    def test_grant_expiry_is_derived_from_when_it_was_received(self) -> None:
        received = datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)
        grant = LiveGrant(url="wss://x", token="t", identity="i", received_at=received)  # type: ignore[arg-type]
        assert grant.expires_at == received + timedelta(seconds=60)
        assert grant.seconds_remaining(now=received + timedelta(seconds=20)) == pytest.approx(40)
        assert not grant.is_expired(now=received + timedelta(seconds=59))
        assert grant.is_expired(now=received + timedelta(seconds=60))
        assert grant.is_expired(margin=10, now=received + timedelta(seconds=51))
        assert not grant.is_expired(margin=10, now=received + timedelta(seconds=49))

    def test_fresh_grant_is_not_expired(self) -> None:
        grant = LiveGrant.model_validate({"url": "wss://x", "token": "t", "identity": "i"})
        assert not grant.is_expired()
        assert 55 < grant.seconds_remaining() <= 60
        assert grant.received_at.tzinfo is not None
        assert "receivedAt" not in grant.to_wire() and "received_at" not in grant.to_wire()


class TestMisc:
    def test_media_upload(self) -> None:
        upload = MediaUpload.model_validate(
            {"url": "https://cdn.example.test/media/Qx7b2r1-640-480v2_00.webp"}
        )
        assert str(upload) == upload.url

    def test_command_info_doc_example(self) -> None:
        command = CommandInfo.model_validate({"name": "play", "args": ["lofi"], "text": "lofi"})
        assert (command.name, command.args, command.text) == ("play", ("lofi",), "lofi")
        assert CommandInfo.model_validate({"name": "ping"}).args == ()

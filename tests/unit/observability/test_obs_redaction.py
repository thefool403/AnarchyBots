"""Log-record redaction: tokens, Bot headers, signatures, JWT grants, proxy URLs, content."""

from __future__ import annotations

import logging
import sys
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.observability.logging import StructuredMessage
from AnarchyBots.observability.redaction import (
    STANDARD_RECORD_ATTRS,
    is_content_key,
    is_sensitive_key,
    mask_content,
    redact_exception_text,
    redact_log_record,
    redact_value,
)

# --------------------------------------------------------------------------------- strategies
_token_chars = st.sampled_from(
    list("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
)
bot_tokens = st.text(_token_chars, min_size=12, max_size=48).map(lambda s: f"anb_{s}")
signatures = st.text(st.sampled_from(list("0123456789abcdef")), min_size=64, max_size=64).map(
    lambda s: f"v1={s}"
)
_b64 = st.text(
    st.sampled_from(list("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")),
    min_size=10,
    max_size=40,
)
jwts = st.builds(lambda a, b, c: f"eyJ{a}.{b}.{c}", _b64, _b64, _b64)
proxy_urls = st.builds(
    lambda user, pw, host: f"http://{user}:{pw}@{host}.example:8080",
    st.text(st.sampled_from(list("abcdefghijklmnop")), min_size=3, max_size=8),
    # password alphabet is disjoint from user/host so a substring check is unambiguous
    st.text(st.sampled_from(list("XYZQW0123456789")), min_size=6, max_size=12),
    st.text(st.sampled_from(list("abcdefgh")), min_size=3, max_size=8),
)
_plain = st.text(st.sampled_from(list("abcdefghij .,-:()")), max_size=20)


def _clean(text: str) -> str:
    return text.replace("***", "")


class TestHypothesisSecrets:
    @given(bot_tokens, _plain, _plain)
    def test_bot_token_in_free_text(self, tok: str, pre: str, post: str) -> None:
        out = redact_value(f"{pre} {tok} {post}")
        assert tok not in out

    @given(bot_tokens)
    def test_authorization_header_text(self, tok: str) -> None:
        out = redact_value(f"Authorization: Bot {tok}")
        assert tok not in out
        assert "Authorization" in out

    @given(signatures)
    def test_webhook_signature(self, sig: str) -> None:
        out = redact_value(f"X-Anarchy-Bot-Signature: {sig} ok")
        assert sig[3:] not in out

    @given(jwts)
    def test_livekit_grant_jwt(self, jwt: str) -> None:
        assert jwt not in redact_value(f"join grant {jwt}")
        assert jwt not in redact_value({"grant": jwt, "note": f"token is {jwt}"})["note"]

    @given(proxy_urls)
    def test_proxy_url_credentials(self, url: str) -> None:
        userinfo = url.split("//")[1].split("@", maxsplit=1)[0]
        pw = userinfo.split(":")[1]
        out = redact_value(f"using proxy {url}")
        assert pw not in out
        assert "proxy" in out

    @given(bot_tokens, signatures, jwts, proxy_urls)
    def test_secrets_nested_in_structured_data(
        self, tok: str, sig: str, jwt: str, url: str
    ) -> None:
        data: dict[str, Any] = {
            "headers": {"Authorization": f"Bot {tok}", "X-Anarchy-Bot-Signature": sig},
            "items": [{"detail": f"jwt={jwt}"}, f"proxy={url}"],
            "token": tok,
        }
        text = repr(redact_value(data))
        for secret in (
            tok,
            sig[3:],
            jwt,
            url.split("@", maxsplit=1)[0].rsplit(":", maxsplit=1)[-1],
        ):
            assert secret not in text

    @given(st.text(min_size=4, max_size=30, alphabet=st.characters(blacklist_categories=("Cs",))))
    def test_literal_secrets_are_scrubbed(self, secret: str) -> None:
        secrets = (secret,)
        out = redact_value({"a": f"x {secret} y", "b": [f"{secret}{secret}"]}, secrets=secrets)
        assert secret not in _clean(repr(out)) or secret.strip("*") == ""

    @given(
        st.recursive(
            st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=20)),
            lambda children: st.one_of(
                st.lists(children, max_size=3),
                st.dictionaries(st.text(max_size=8), children, max_size=3),
            ),
            max_leaves=15,
        )
    )
    @settings(max_examples=60)
    def test_idempotent_and_never_raises(self, obj: Any) -> None:
        once = redact_value(obj)
        assert redact_value(once) == once


class TestContentMasking:
    @given(
        st.text(
            alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")), min_size=8, max_size=60
        )
    )
    def test_content_keys_are_masked_by_default(self, text: str) -> None:
        secret_text = f"SECRETCONTENT{text}"
        for key in (
            "content",
            "text",
            "bio",
            "nickname",
            "message_content",
            "reply-text",
            "description",
        ):
            out = redact_value({key: secret_text, "nested": {key: [secret_text]}})
            assert "SECRETCONTENT" not in repr(out)
            assert out[key] == f"<content redacted len={len(secret_text)}>"

    def test_log_content_opt_in_keeps_text_but_still_redacts_secrets(self) -> None:
        out = redact_value({"content": "hello anb_abcdefghij12345 world"}, log_content=True)
        assert out["content"].startswith("hello ")
        assert "anb_abcdefghij12345" not in out["content"]

    def test_mask_content_truncates_when_enabled(self) -> None:
        out = mask_content("x" * 1000, log_content=True, max_len=50)
        assert len(out) == 50
        assert out.endswith("…")

    def test_mask_content_none_and_idempotent(self) -> None:
        assert mask_content(None) == "None"
        masked = mask_content("hello")
        assert masked == "<content redacted len=5>"
        assert mask_content(masked) == masked
        assert mask_content(12345) == "<content redacted len=5>"

    def test_content_containers_collapse(self) -> None:
        out = redact_value({"content": {"a": 1, "b": 2}, "text": [1, 2, 3], "bio": b"abcd"})
        assert out["content"] == "<content redacted items=2>"
        assert out["text"] == "<content redacted items=3>"
        assert out["bio"] == "<4 bytes>"
        assert redact_value({"content": None}) == {"content": None}

    def test_key_classification(self) -> None:
        assert is_content_key("Message_Content")
        assert is_content_key("status_text")
        assert not is_content_key("endpoint")
        assert is_sensitive_key("webhook_secret")
        assert is_sensitive_key("X-Anarchy-Bot-Signature")
        assert is_sensitive_key("proxy_url")
        assert not is_sensitive_key("endpoint")


class TestValueWalker:
    def test_bytes_are_never_decoded(self) -> None:
        assert redact_value(b"anb_secretsecretsecret") == "<22 bytes>"
        assert redact_value(bytearray(b"ab")) == "<2 bytes>"

    def test_scalars_pass_through(self) -> None:
        assert redact_value(None) is None
        assert redact_value(True) is True
        assert redact_value(3) == 3
        assert redact_value(1.5) == 1.5

    def test_unknown_objects_use_redacted_repr(self) -> None:
        class Thing:
            def __repr__(self) -> str:
                return "Thing(token=anb_abcdefghijklmnop)"

        out = redact_value({"thing": Thing()})
        assert "anb_abcdefghijklmnop" not in out["thing"]

    def test_depth_is_bounded(self) -> None:
        deep: Any = "leaf"
        for _ in range(200):
            deep = [deep]
        assert "…" in repr(redact_value(deep))

    def test_input_is_not_mutated(self) -> None:
        data = {"content": "private", "token": "anb_abcdefghijklmnop", "ok": [1, 2]}
        before = repr(data)
        redact_value(data)
        assert repr(data) == before

    def test_generator_secrets_are_consumed_once(self) -> None:
        out = redact_value(
            {"a": "my-secret-1 and my-secret-2"},
            secrets=(s for s in ("my-secret-1", "my-secret-2")),
        )
        assert "my-secret" not in out["a"]

    def test_non_string_keys_survive(self) -> None:
        assert redact_value({1: "a", ("t",): "b"}) == {1: "a", ("t",): "b"}


def _record(msg: Any, args: Any = (), *, exc_info: Any = None, **extra: Any) -> logging.LogRecord:
    rec = logging.LogRecord("AnarchyBots.test", logging.ERROR, __file__, 1, msg, args, exc_info)
    for k, v in extra.items():
        setattr(rec, k, v)
    return rec


class TestLogRecord:
    def test_msg_and_tuple_args(self) -> None:
        rec = _record("auth failed: Authorization: Bot %s (%d)", ("anb_abcdefghijklmnop", 7))
        redact_log_record(rec)
        text = rec.getMessage()
        assert "anb_abcdefghijklmnop" not in text
        assert text.endswith("(7)")

    def test_mapping_args(self) -> None:
        rec = _record("%(tok)s and %(n)d", {"tok": "anb_abcdefghijklmnop", "n": 4})
        redact_log_record(rec)
        assert "anb_" not in rec.getMessage()
        assert rec.getMessage().endswith("and 4")

    def test_object_args_keep_str_and_repr_but_redacted(self) -> None:
        class LeakyError(Exception):
            pass

        rec = _record(
            "%s | %r",
            (
                LeakyError("proxy http://u:hunter22@proxy.example:1"),
                LeakyError("grant eyJabcdefghijkl.mnopqrst.uvwxyz12"),
            ),
        )
        redact_log_record(rec)
        out = rec.getMessage()
        assert "hunter22" not in out
        assert "eyJabcdefghijkl" not in out

    def test_exc_info_traceback_is_redacted_and_cached(self) -> None:
        try:
            raise RuntimeError("upstream said Authorization: Bot anb_zzzzzzzzzzzzzzzz")
        except RuntimeError:
            rec = _record("boom", exc_info=sys.exc_info())
        redact_log_record(rec)
        assert rec.exc_text is not None
        assert "anb_zzzzzzzzzzzzzzzz" not in rec.exc_text
        assert "RuntimeError" in rec.exc_text
        # any stdlib formatter now prints the clean text
        formatted = logging.Formatter().format(rec)
        assert "anb_zzzzzzzzzzzzzzzz" not in formatted
        assert rec.exc_info is not None  # handlers that need the type still have it

    def test_existing_exc_text_and_stack_info(self) -> None:
        rec = _record("x")
        rec.exc_text = "Traceback ... token=abcdefghijklmnop"
        rec.stack_info = "stack Authorization: Bot anb_abcdefghijklmnop"
        redact_log_record(rec)
        assert "abcdefghijklmnop" not in (rec.exc_text or "")
        assert "abcdefghijklmnop" not in (rec.stack_info or "")

    def test_extra_attributes(self) -> None:
        rec = _record(
            "x",
            webhook_secret="shh-very-secret",
            content="a private message",
            note="proxy http://u:pw12345@h:1",
        )
        redact_log_record(rec)
        assert rec.webhook_secret == "***"  # type: ignore[attr-defined]
        assert rec.content == "<content redacted len=17>"  # type: ignore[attr-defined]
        assert "pw12345" not in rec.note  # type: ignore[attr-defined]

    def test_standard_attributes_are_untouched(self) -> None:
        rec = _record("x")
        before = {k: getattr(rec, k) for k in ("name", "levelno", "pathname", "lineno")}
        redact_log_record(rec)
        assert {k: getattr(rec, k) for k in before} == before
        assert {"msg", "args", "exc_info", "message"} <= STANDARD_RECORD_ATTRS

    def test_structured_message_is_redacted_through_the_protocol(self) -> None:
        rec = _record(
            StructuredMessage(
                "http.failed", {"token": "anb_abcdefghijklmnop", "content": "hi there", "n": 1}
            )
        )
        redact_log_record(rec)
        rendered = rec.getMessage()
        assert "anb_abcdefghijklmnop" not in rendered
        assert "hi there" not in rendered
        assert "n=1" in rendered

    def test_arbitrary_msg_object(self) -> None:
        rec = _record(RuntimeError("Authorization: Bot anb_abcdefghijklmnop"))
        redact_log_record(rec)
        assert "anb_abcdefghijklmnop" not in rec.getMessage()

    def test_placeholder_swallowing_patterns_do_not_break_formatting(self) -> None:
        # regression: redacting the template alone turned "Authorization: Bot %s" into
        # "...Bot ***" and the later %-formatting raised TypeError ("not all arguments converted")
        rec = _record("Authorization: Bot %s failed", ("anb_abcdefghijklmnop",))
        redact_log_record(rec)
        assert rec.args == ()
        message = rec.getMessage()
        assert "anb_" not in message
        assert message.startswith("Authorization:")
        assert message.endswith("failed")

    def test_malformed_format_call_keeps_the_record(self) -> None:
        rec = _record("only one %s placeholder", ("a", "b"))
        redact_log_record(rec)
        assert rec.getMessage() == "only one %s placeholder"

    def test_none_msg_is_tolerated(self) -> None:
        rec = _record(None)
        redact_log_record(rec)
        assert rec.msg is None

    def test_hostile_str_does_not_break_logging(self) -> None:
        class Hostile:
            def __str__(self) -> str:
                raise RuntimeError("no")

            def __repr__(self) -> str:
                raise RuntimeError("no")

        rec = _record("%s", (Hostile(),))
        redact_log_record(rec)
        assert "unprintable Hostile" in rec.getMessage()

    def test_redact_exception_text(self) -> None:
        assert redact_exception_text(None) is None
        assert redact_exception_text((None, None, None)) is None
        try:
            raise ValueError("secret=anb_abcdefghijklmnop")
        except ValueError:
            text = redact_exception_text(sys.exc_info())
        assert text is not None
        assert "anb_abcdefghijklmnop" not in text

    def test_literal_secret_in_everything(self) -> None:
        secret = "correct-horse-battery"
        rec = _record(f"{secret} in msg %s", (f"{secret} in arg",), note=f"{secret} extra")
        redact_log_record(rec, secrets=[secret])
        assert secret not in rec.getMessage()
        assert secret not in rec.note  # type: ignore[attr-defined]

    @given(bot_tokens, signatures, jwts, proxy_urls)
    def test_hypothesis_full_record(self, tok: str, sig: str, jwt: str, url: str) -> None:
        rec = _record(
            f"a {tok} b %s", (f"{sig} {jwt}",), proxy=url, auth=f"Authorization: Bot {tok}"
        )
        redact_log_record(rec)
        blob = rec.getMessage() + repr(rec.__dict__.get("proxy")) + repr(rec.__dict__.get("auth"))
        assert tok not in blob
        assert sig[3:] not in blob
        assert jwt not in blob
        assert url.split("@", maxsplit=1)[0].rsplit(":", maxsplit=1)[-1] not in blob

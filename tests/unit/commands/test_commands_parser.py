"""Tokenizer and prefix-detection tests (including Hypothesis properties)."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.commands import (
    CommandRegistrationError,
    UsageError,
    normalize_prefixes,
    parse_invocation,
    quote_token,
    tokenize,
)
from AnarchyBots.commands.parser import MAX_TOKENS, NAME_RE


def values(text: str) -> tuple[str, ...]:
    return tokenize(text).values


class TestTokenize:
    def test_empty_and_whitespace(self) -> None:
        assert values("") == ()
        assert values("   \t\n ") == ()

    def test_simple_split(self) -> None:
        assert values("a b   c") == ("a", "b", "c")

    def test_double_and_single_quotes(self) -> None:
        assert values("say \"hello world\" 'x y'") == ("say", "hello world", "x y")

    def test_empty_quoted_token(self) -> None:
        assert values('a "" b') == ("a", "", "b")

    def test_curly_quotes(self) -> None:
        assert values("\u201chello there\u201d \u2018x y\u2019") == ("hello there", "x y")

    def test_escapes_inside_quotes(self) -> None:
        assert values(r'"a \"b\" c"') == ('a "b" c',)
        assert values(r'"back\\slash"') == ("back\\slash",)
        # other backslashes stay literal
        assert values(r'"a\nb"') == ("a\\nb",)

    def test_apostrophe_inside_word_is_literal(self) -> None:
        assert values("don't stop") == ("don't", "stop")

    def test_quote_in_middle_of_word_is_literal(self) -> None:
        assert values('ab"cd') == ('ab"cd',)

    def test_unterminated_quote(self) -> None:
        with pytest.raises(UsageError):
            tokenize('say "oops')

    def test_text_glued_to_closing_quote(self) -> None:
        with pytest.raises(UsageError):
            tokenize('"abc"def')

    def test_message_never_contains_input(self) -> None:
        with pytest.raises(UsageError) as info:
            tokenize('"secret-token-xyz')
        assert "secret-token-xyz" not in str(info.value)

    def test_length_bound(self) -> None:
        with pytest.raises(UsageError):
            tokenize("a" * 2001)
        assert values("a" * 2000) == ("a" * 2000,)

    def test_token_count_bound(self) -> None:
        assert len(values(" ".join("x" * MAX_TOKENS))) == MAX_TOKENS
        with pytest.raises(UsageError):
            tokenize(" ".join("x" * (MAX_TOKENS + 1)))

    def test_starts_and_rest_from(self) -> None:
        tokens = tokenize('a  "b c"   d e')
        assert tokens.values == ("a", "b c", "d", "e")
        assert tokens.rest_from(0) == 'a  "b c"   d e'
        assert tokens.rest_from(2) == "d e"
        assert tokens.rest_from(4) == ""
        assert len(tokens) == 4

    def test_unicode_whitespace_splits(self) -> None:
        assert values("a\u00a0b\u3000c") == ("a", "b", "c")


class TestQuoteRoundTrip:
    @given(st.lists(st.text(max_size=12), max_size=8))
    @settings(max_examples=300, deadline=None)
    def test_quote_then_tokenize(self, tokens: list[str]) -> None:
        text = " ".join(quote_token(t) for t in tokens)
        assert values(text) == tuple(tokens)

    @given(st.text(max_size=300))
    @settings(max_examples=400, deadline=None)
    def test_never_raises_anything_but_usage_error(self, text: str) -> None:
        try:
            result = tokenize(text)
        except UsageError:
            return
        assert all(isinstance(v, str) for v in result.values)
        assert len(result.values) == len(result.starts)
        assert all(0 <= s <= len(text) for s in result.starts)


class TestParseInvocation:
    def test_basic(self) -> None:
        parsed = parse_invocation("!play lofi beats", ("!",))
        assert parsed is not None
        assert (parsed.prefix, parsed.name, parsed.rest) == ("!", "play", "lofi beats")

    def test_name_is_casefolded_and_rest_stripped(self) -> None:
        parsed = parse_invocation("!PLAY   x  ", ("!",))
        assert parsed is not None
        assert (parsed.name, parsed.rest) == ("play", "x")

    @pytest.mark.parametrize(
        "text", ["!!!", "! hi", "!1", "!_x", "", "hello", " !ping", "!-x", "!", "!!ping", "!ping,"]
    )
    def test_not_commands(self, text: str) -> None:
        assert parse_invocation(text, ("!",)) is None

    def test_name_may_contain_digits_underscore_hyphen_after_first_letter(self) -> None:
        parsed = parse_invocation("!a1_b-c arg", ("!",))
        assert parsed is not None
        assert parsed.name == "a1_b-c"

    def test_unicode_letter_start(self) -> None:
        parsed = parse_invocation("!écho x", ("!",))
        assert parsed is not None
        assert parsed.name == "écho"

    def test_longest_prefix_wins(self) -> None:
        prefixes = normalize_prefixes(["!", "!!"])
        parsed = parse_invocation("!!ping", prefixes)
        assert parsed is not None
        assert parsed.prefix == "!!"
        assert parse_invocation("!ping", prefixes) is not None

    def test_name_length_limit(self) -> None:
        assert parse_invocation("!" + "a" * 32, ("!",)) is not None
        assert parse_invocation("!" + "a" * 33, ("!",)) is None

    @given(st.text(max_size=80))
    @settings(max_examples=400, deadline=None)
    def test_property_result_is_well_formed(self, text: str) -> None:
        parsed = parse_invocation(text, ("!", "$$"))
        if parsed is None:
            return
        assert text.startswith(parsed.prefix)
        assert NAME_RE.fullmatch(parsed.name)
        # a prefix is never followed by whitespace/another symbol: the "letter" rule
        assert text[len(parsed.prefix)].isalpha()

    @given(st.sampled_from("!$%&*+-=~>;"), st.text(alphabet="!$%&*+-=~>; 0123456789_", max_size=30))
    @settings(max_examples=200, deadline=None)
    def test_property_symbol_runs_are_not_commands(self, prefix: str, tail: str) -> None:
        assert parse_invocation(prefix + tail, (prefix,)) is None


class TestNormalizePrefixes:
    def test_valid_and_ordered(self) -> None:
        assert normalize_prefixes(["!", "$", "!!"]) == ("!!", "!", "$")

    @pytest.mark.parametrize("bad", ["", "abc", "!a", "/", "\\", "!!!!", " ", "1"])
    def test_rejects(self, bad: str) -> None:
        with pytest.raises(CommandRegistrationError):
            normalize_prefixes([bad])

    def test_non_string_rejected(self) -> None:
        with pytest.raises(CommandRegistrationError):
            normalize_prefixes([1])

    def test_duplicates_rejected(self) -> None:
        with pytest.raises(CommandRegistrationError):
            normalize_prefixes(["!", "!"])

    def test_slash_style_opt_in(self) -> None:
        assert set(normalize_prefixes(["!"], enable_slash_style=True)) == {"!", "/", "\\"}
        assert "/" in normalize_prefixes(["/"], enable_slash_style=True)
        with pytest.raises(CommandRegistrationError, match="enable_slash_style"):
            normalize_prefixes(["/"])

    def test_slash_command_text_parses_only_when_enabled(self) -> None:
        on = normalize_prefixes(["!"], enable_slash_style=True)
        off = normalize_prefixes(["!"])
        assert parse_invocation("/ping", on) is not None
        assert parse_invocation("\\ping", on) is not None
        assert parse_invocation("/ping", off) is None

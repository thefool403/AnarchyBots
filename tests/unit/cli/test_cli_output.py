"""CLI output layer: terminal-safe text, URL masking, tables, JSON and secret scrubbing."""

from __future__ import annotations

import io
import json
import unicodedata

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.cli import _output
from AnarchyBots.cli._output import Printer, mask_url, plain_table, prune_wire, safe_text

#: Built from code points: this file must never contain a literal bidi/control character.
RLO = chr(0x202E)
LRM = chr(0x200E)
LS = chr(0x2028)
ESC = chr(0x1B)


class TestSafeText:
    def test_plain_text_is_unchanged(self) -> None:
        assert safe_text("Hello, world 42") == "Hello, world 42"

    def test_none_is_a_dash(self) -> None:
        assert safe_text(None) == "-"

    def test_non_strings_are_converted(self) -> None:
        assert safe_text(12) == "12"
        assert safe_text(False) == "False"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (ESC + "[31mred", "\\x1b[31mred"),
            ("a\nb", "a\\nb"),
            ("a\rb", "a\\rb"),
            ("a\tb", "a\\tb"),
            ("nul" + chr(0) + "x", "nul\\x00x"),
            ("del" + chr(0x7F), "del\\x7f"),
            ("c1" + chr(0x9B), "c1\\x9b"),
            ("o" + RLO + "ver", "o\\u202ever"),
            ("m" + LRM, "m\\u200e"),
            ("s" + LS, "s\\u2028"),
        ],
    )
    def test_dangerous_characters_become_visible_escapes(self, raw: str, expected: str) -> None:
        assert safe_text(raw) == expected

    def test_accented_and_cjk_text_is_kept(self) -> None:
        text = "S" + chr(0xED) + " " + chr(0x4F60) + chr(0x597D)
        assert safe_text(text) == text

    def test_limit_truncates_with_an_ellipsis(self) -> None:
        assert safe_text("x" * 50, 10) == "xxxxxxx..."
        assert safe_text("short", 10) == "short"

    def test_limit_applies_to_the_escaped_text_and_never_leaves_a_raw_control_character(
        self,
    ) -> None:
        out = safe_text(ESC * 20, 12)
        assert len(out) == 12
        assert out.endswith("...")
        assert ESC not in out
        assert out.startswith("\\x1b\\x1b")

    def test_limit_smaller_than_the_ellipsis(self) -> None:
        assert safe_text("abcdef", 2) == "..."

    @given(st.text())
    def test_output_never_contains_control_or_format_characters(self, raw: str) -> None:
        out = safe_text(raw)
        for ch in out:
            assert unicodedata.category(ch) not in {"Cc", "Zl", "Zp"}
            assert ch not in {RLO, LRM, chr(0x202A), chr(0x2066), chr(0x2069), chr(0x061C)}

    @given(st.text(), st.integers(min_value=1, max_value=40))
    def test_limit_is_respected(self, raw: str, limit: int) -> None:
        assert len(safe_text(raw, limit)) <= max(limit, 3)


class TestMaskUrl:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (None, None),
            ("", None),
            ("https://hooks.example.org", "https://hooks.example.org"),
            ("https://hooks.example.org/", "https://hooks.example.org"),
            ("https://hooks.example.org/a/b?token=1", "https://hooks.example.org/..."),
            ("https://hooks.example.org/#frag", "https://hooks.example.org/..."),
            ("https://u:p@hooks.example.org:8443/x", "https://hooks.example.org:8443/..."),
            ("not a url", "<invalid url>"),
            ("https://", "<invalid url>"),
            ("https://host:notaport/x", "<invalid url>"),
        ],
    )
    def test_cases(self, url: str | None, expected: str | None) -> None:
        assert mask_url(url) == expected

    @given(st.text())
    def test_never_raises_and_never_keeps_a_path(self, raw: str) -> None:
        out = mask_url(raw)
        assert out is None or "?" not in out


class TestPlainTable:
    def test_alignment(self) -> None:
        lines = plain_table(["A", "BEE"], [["1", "x"], ["long cell", "y"]])
        assert lines[0] == "A          BEE"
        assert lines[1] == "---------  ---"
        assert lines[2] == "1          x"
        assert lines[3] == "long cell  y"

    def test_no_rows(self) -> None:
        assert plain_table(["A"], []) == ["A", "-"]


class TestPruneWire:
    def test_removes_keys_at_every_depth(self) -> None:
        data = {"a": 1, "text": "x", "n": {"content": "c", "keep": [{"args": [1], "k": 2}]}}
        assert prune_wire(data, frozenset({"text", "content", "args"})) == {
            "a": 1,
            "n": {"keep": [{"k": 2}]},
        }

    def test_does_not_mutate_the_input(self) -> None:
        data = {"text": "x", "n": {"text": "y"}}
        prune_wire(data, frozenset({"text"}))
        assert data == {"text": "x", "n": {"text": "y"}}


def make(
    *, json_mode: bool = False, color: bool = True, tty: bool = False
) -> tuple[Printer, io.StringIO, io.StringIO]:
    class Out(io.StringIO):
        def isatty(self) -> bool:
            return tty

    out, err = Out(), io.StringIO()
    return Printer(out, err, json_mode=json_mode, color=color), out, err


class TestPrinter:
    def test_out_and_err_end_with_a_newline_and_use_the_right_stream(self) -> None:
        printer, out, err = make()
        printer.out("hello")
        printer.err("oops")
        assert out.getvalue() == "hello\n"
        assert err.getvalue() == "oops\n"

    def test_registered_secrets_are_scrubbed(self) -> None:
        printer, out, err = make()
        printer.add_secret("super-secret-value")
        printer.out("a super-secret-value b")
        printer.err("again super-secret-value")
        assert "super-secret-value" not in out.getvalue() + err.getvalue()
        assert "***" in out.getvalue()

    def test_known_secret_shapes_are_scrubbed_without_registration(self) -> None:
        printer, out, _ = make()
        printer.out("tok anb_test_abcdefghijklmnop sig v1=" + "ab" * 32)
        assert "anb_test_abcdefghijklmnop" not in out.getvalue()
        assert "v1=" + "ab" * 32 not in out.getvalue()

    def test_duplicate_and_empty_secrets_are_ignored(self) -> None:
        printer, _, _ = make()
        printer.add_secret("")
        printer.add_secret("abcd1234")
        printer.add_secret("abcd1234")
        assert printer.scrub("x abcd1234 y") == "x *** y"

    def test_json_is_ascii_only_and_indented(self) -> None:
        printer, out, _ = make(json_mode=True)
        printer.json({"name": "S" + chr(0xED), "bidi": RLO})
        text = out.getvalue()
        assert text.isascii()
        assert json.loads(text) == {"name": "S" + chr(0xED), "bidi": RLO}
        assert text.startswith("{\n  ")

    def test_jsonl_is_one_compact_line(self) -> None:
        printer, out, _ = make(json_mode=True)
        printer.jsonl({"a": 1, "b": [1, 2]})
        assert out.getvalue() == '{"a":1,"b":[1,2]}\n'

    def test_non_json_values_fall_back_to_str(self) -> None:
        printer, out, _ = make(json_mode=True)
        printer.json({"x": {1, 2}.__class__})
        assert "set" in out.getvalue()

    def test_kv_aligns_and_sanitises(self) -> None:
        printer, out, _ = make()
        printer.kv([("Name", ESC + "x"), ("Longer key", None), ("N", 3)])
        lines = out.getvalue().splitlines()
        assert lines[0] == "Name        \\x1bx"
        assert lines[1] == "Longer key  -"
        assert lines[2] == "N           3"

    def test_kv_with_no_rows_prints_nothing(self) -> None:
        printer, out, _ = make()
        printer.kv([])
        assert out.getvalue() == ""

    def test_plain_table_with_title(self) -> None:
        printer, out, _ = make()
        printer.table(["K", "V"], [["a", 1], ["b", None]], title="Things")
        lines = out.getvalue().splitlines()
        assert lines[0] == "Things"
        assert lines[1].split() == ["K", "V"]
        assert lines[-1].split() == ["b", "-"]

    def test_unencodable_characters_do_not_crash(self) -> None:
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict", newline="\n")
        printer = Printer(stream, io.StringIO())
        printer.out("caf" + chr(0xE9) + " " + chr(0x4F60))
        stream.flush()
        assert raw.getvalue().decode("ascii") == "caf\\xe9 \\u4f60\n"


class TestRich:
    def test_not_used_when_stdout_is_not_a_terminal(self) -> None:
        printer, out, _ = make(tty=False)
        printer.table(["A"], [["1"]])
        assert "\x1b[" not in out.getvalue()

    def test_not_used_with_no_color(self) -> None:
        printer, out, _ = make(color=False, tty=True)
        printer.table(["A"], [["1"]])
        assert "\x1b[" not in out.getvalue()

    def test_not_used_in_json_mode(self) -> None:
        printer, out, _ = make(json_mode=True, tty=True)
        printer.table(["A"], [["1"]])
        assert "\x1b[" not in out.getvalue()

    def test_used_on_a_colour_terminal_and_still_safe(self) -> None:
        pytest.importorskip("rich")
        printer, out, _ = make(tty=True)
        printer.add_secret("anb_test_hidden_value_123")
        printer.table(
            ["NAME", "TITLE"],
            [["a", "[bold red]markup[/] " + ESC + "[2J anb_test_hidden_value_123 " + RLO]],
            title="[red]T[/]",
        )
        text = out.getvalue()
        assert "\x1b[" in text  # rich styled it (header_style=bold)
        assert "anb_test_hidden_value_123" not in text
        assert "[bold red]markup[/]" in text  # markup is shown verbatim, never interpreted
        assert "\\x1b[2J" in text
        assert RLO not in text
        assert ESC + "[2J" not in text

    def test_falls_back_to_plain_text_when_rich_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_output, "rich_available", lambda: False)
        printer, out, _ = make(tty=True)
        printer.table(["A"], [["1"]])
        assert out.getvalue().splitlines()[0] == "A"
        assert "\x1b[" not in out.getvalue()

    def test_ascii_box_for_non_utf8_streams(self) -> None:
        pytest.importorskip("rich")

        class AsciiTty(io.StringIO):
            encoding = "ascii"

            def isatty(self) -> bool:
                return True

        out = AsciiTty()
        Printer(out, io.StringIO()).table(["A"], [["1"]])
        assert out.getvalue().isascii() or "\x1b" in out.getvalue()
        assert all(ord(c) < 128 for c in out.getvalue())


def test_rich_available_reflects_the_installed_package() -> None:
    try:
        import rich  # noqa: F401
    except ImportError:
        assert _output.rich_available() is False
    else:
        assert _output.rich_available() is True


def test_streams_without_flush_are_supported() -> None:
    class WriteOnly:
        def __init__(self) -> None:
            self.chunks: list[str] = []

        def write(self, text: str) -> int:
            self.chunks.append(text)
            return len(text)

    sink = WriteOnly()
    Printer(sink, sink).out("hello")  # type: ignore[arg-type]
    assert sink.chunks == ["hello\n"]

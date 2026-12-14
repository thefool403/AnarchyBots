"""Automatic help: permission-aware listing, details, formatters and limits."""

from __future__ import annotations

from typing import Any

from AnarchyBots.commands import (
    CommandApp,
    CommandContext,
    Cooldown,
    EmbedHelpFormatter,
    HelpEntry,
    TextHelpFormatter,
    require_staff,
)
from AnarchyBots.commands.help import clip


def build(app: CommandApp) -> None:
    @app.command("ping", aliases=["p"], description="Reply with pong", cooldown=Cooldown(1, 5))
    async def ping(ctx: CommandContext) -> None: ...

    @app.command("ban", description="Ban a user", permissions=require_staff())
    async def ban(ctx: CommandContext, user: str, reason: str = "") -> None: ...

    @app.command("secret", hidden=True, description="Hidden")
    async def secret(ctx: CommandContext) -> None: ...

    @app.group("mod", description="Moderation")
    async def mod(ctx: CommandContext) -> None: ...

    @mod.command("warn", description="Warn a user")
    async def warn(ctx: CommandContext, user: str) -> None: ...

    @mod.command("kick", permissions=require_staff())
    async def kick(ctx: CommandContext, user: str) -> None: ...


class TestIndex:
    async def test_lists_only_what_the_asker_may_run_and_skips_hidden(
        self, app, client, make
    ) -> None:
        build(app)
        await app.process_message(make.message("!help", role=None))
        text = client.messages.texts[0] or ""
        assert "!ping - Reply with pong" in text
        assert "!mod - Moderation" in text
        assert "!help" in text
        assert "!ban" not in text  # staff only
        assert "secret" not in text  # hidden
        assert text.rstrip().endswith("Type !help <command> for details.")

    async def test_staff_see_staff_commands(self, app, client, make) -> None:
        build(app)
        await app.process_message(make.message("!help", role=101))
        assert "!ban - Ban a user" in (client.messages.texts[0] or "")

    async def test_failing_policy_hides_the_command(self, app, client, make) -> None:
        def boom(ctx: Any) -> bool:
            raise RuntimeError("down")

        @app.command("x", permissions=boom)
        async def x(ctx: CommandContext) -> None: ...

        await app.process_message(make.message("!help"))
        assert "!x" not in (client.messages.texts[0] or "")

    async def test_empty_index(self, client, clock, make) -> None:
        app = CommandApp(client, clock=clock, permissions=require_staff())
        await app.process_message(make.message("!help", role=None))
        # the denied asker cannot even use help: the default policy applies to it too
        assert client.messages.texts == ["You are not allowed to use this command."]

    async def test_help_has_its_own_cooldown(self, app, client, make) -> None:
        await app.process_message(make.message("!help"))
        await app.process_message(make.message("!help"))
        assert (client.messages.texts[1] or "").startswith("Please wait")


class TestDetails:
    async def test_command_details(self, app, client, make) -> None:
        build(app)
        await app.process_message(make.message("!help ping"))
        text = client.messages.texts[0] or ""
        assert text.splitlines()[0] == "!ping"
        assert "Reply with pong" in text
        assert "Aliases: !p" in text
        assert "Cooldown: 1 per 5s (per user)" in text

    async def test_subcommand_details_and_group_listing(self, app, client, make, clock) -> None:
        build(app)
        await app.process_message(make.message("!help mod warn", uid="u1"))
        clock._now += 10
        await app.process_message(make.message("!help mod", role=None, uid="u1"))
        clock._now += 10
        await app.process_message(make.message("!help mod", role=101, uid="u1"))
        warn, group_member, group_staff = client.messages.texts
        assert (warn or "").splitlines()[0] == "!mod warn <user>"
        assert "Subcommands: warn" in (group_member or "")
        assert "kick" not in (group_member or "")
        assert "Subcommands: warn, kick" in (group_staff or "")

    async def test_unknown_or_forbidden_commands_look_identical(
        self, app, client, make, clock
    ) -> None:
        build(app)
        await app.process_message(make.message("!help nonexistent", role=None, uid="a"))
        await app.process_message(
            make.message("!help ban", role=None, uid="b")
        )  # exists, staff only
        missing, forbidden = client.messages.texts
        assert missing == forbidden == "No command with that name. Type !help for the list."

    async def test_user_defined_help_replaces_the_builtin(self, app, client, make) -> None:
        @app.command("help")
        async def my_help(ctx: CommandContext) -> None:
            await ctx.reply("custom help")

        await app.process_message(make.message("!help"))
        assert client.messages.texts == ["custom help"]


class TestFormatters:
    def test_text_index_and_details(self) -> None:
        fmt = TextHelpFormatter(title="Cmds")
        entries = [HelpEntry("ping", "!ping", "pong"), HelpEntry("x", "!x")]
        text = fmt.format_index(entries, prefix="!").content or ""
        assert text.splitlines()[0] == "Cmds:"
        assert "!ping - pong" in text
        assert "!x" in text
        assert fmt.format_index([], prefix="!").content == "There are no commands you can use here."

    def test_clip(self) -> None:
        assert clip("abc", 10) == "abc"
        out = clip("x" * 5000)
        assert len(out) == 2000
        assert out.endswith("…")

    def test_text_output_is_always_within_the_message_limit(self) -> None:
        entries = [HelpEntry(f"cmd{i}", f"!cmd{i}", "d" * 200) for i in range(200)]
        content = TextHelpFormatter().format_index(entries, prefix="!").content or ""
        assert len(content) <= 2000

    def test_embed_index_is_a_valid_embed(self) -> None:
        fmt = EmbedHelpFormatter(title="Commands", color="#5865F2", footer="v1")
        entries = [HelpEntry(f"cmd{i}", f"!cmd{i}", "d" * 300) for i in range(100)]
        message = fmt.format_index(entries, prefix="!")
        assert message.content is None
        assert message.embed is not None
        wire = message.embed.to_wire()
        assert wire["title"] == "Commands"
        assert len(wire["description"]) <= 2000
        assert wire["color"] == "#5865F2"
        assert wire["footer"]["text"] == "v1" or "details" in wire["footer"]["text"]

    def test_embed_command_details(self) -> None:
        fmt = EmbedHelpFormatter()
        entry = HelpEntry(
            "mod warn",
            "!mod warn <user>",
            "Warn a user",
            aliases=("w",),
            subcommands=("a", "b"),
            cooldown="1 per 5s (per user)",
        )
        wire = (fmt.format_command(entry, prefix="!").embed or None).to_wire()  # type: ignore[union-attr]
        assert wire["title"] == "!mod warn"
        names = [f["name"] for f in wire["fields"]]
        assert names == ["Usage", "Aliases", "Subcommands", "Cooldown"]

    def test_embed_with_long_values_stays_within_limits(self) -> None:
        entry = HelpEntry(
            "x" * 40, "u" * 900, "d" * 5000, ("a" * 300,) * 5, ("s" * 300,) * 5, "c" * 900
        )
        embed = EmbedHelpFormatter().format_command(entry, prefix="!").embed
        assert embed is not None
        wire = embed.to_wire()
        assert len(wire["title"]) <= 256
        assert all(len(f["value"]) <= 500 for f in wire["fields"])

    def test_embed_empty_index_falls_back_to_text(self) -> None:
        message = EmbedHelpFormatter().format_index([], prefix="!")
        assert message.embed is None
        assert message.content

    def test_embed_not_found_is_text(self) -> None:
        assert "No command" in (
            EmbedHelpFormatter().format_not_found("x", prefix="!").content or ""
        )

    async def test_embed_formatter_through_the_app(self, client, clock, make) -> None:
        app = CommandApp(client, clock=clock, help_formatter=EmbedHelpFormatter())
        build(app)
        await app.process_message(make.message("!help"))
        sent = client.messages.sent[0]
        assert sent["content"] is None
        assert sent["embed"] is not None

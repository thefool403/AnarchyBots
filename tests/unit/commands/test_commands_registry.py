"""Command / Group registration, naming, nesting and usage generation."""

from __future__ import annotations

from typing import Any

import pytest

from AnarchyBots.commands import (
    Command,
    CommandApp,
    CommandRegistrationError,
    Cooldown,
    Group,
    require_staff,
)
from AnarchyBots.commands.command import MAX_DEPTH, MAX_PER_GROUP


async def noop(ctx: Any) -> None:
    """Do nothing.

    More text that is not part of the description.
    """


async def two(ctx: Any, a: int, b: str = "x") -> None: ...


class TestCommand:
    def test_name_defaults_to_function_name_and_docstring_is_description(self) -> None:
        cmd = Command(noop)
        assert cmd.name == "noop"
        assert cmd.description == "Do nothing."
        assert cmd.qualified_name == "noop"

    def test_explicit_name_is_casefolded(self) -> None:
        assert Command(noop, name="PiNg").name == "ping"

    @pytest.mark.parametrize("bad", ["", "1abc", "has space", "a" * 33, "-x", "_x", "a.b", "a/b"])
    def test_invalid_names(self, bad: str) -> None:
        with pytest.raises(CommandRegistrationError):
            Command(noop, name=bad)

    def test_aliases_validated_and_unique(self) -> None:
        assert Command(noop, name="a", aliases=["B", "c"]).aliases == ("b", "c")
        with pytest.raises(CommandRegistrationError, match="duplicate aliases"):
            Command(noop, name="a", aliases=["a"])
        with pytest.raises(CommandRegistrationError):
            Command(noop, name="a", aliases=["bad alias"])

    def test_needs_a_handler(self) -> None:
        with pytest.raises(CommandRegistrationError):
            Command(None, name="x")

    def test_usage_generation(self) -> None:
        assert Command(two, name="t").usage("!") == "!t <a> [b]"
        assert Command(two, name="t", usage="t <number> [text]").usage("$") == "$t <number> [text]"

    async def test_command_is_callable_like_the_function(self) -> None:
        calls: list[Any] = []

        async def h(ctx: Any, n: int) -> str:
            calls.append((ctx, n))
            return "ok"

        assert await Command(h, name="h")("CTX", 3) == "ok"
        assert calls == [("CTX", 3)]

    async def test_sync_handlers_are_supported(self) -> None:
        def h(ctx: Any) -> int:
            return 7

        assert await Command(h, name="h")("CTX") == 7

    def test_cooldown_and_policy_normalisation(self) -> None:
        cmd = Command(
            noop,
            name="x",
            cooldown=[Cooldown(1, 5), (2, 10.0), (3, 60.0, "chat")],
            permissions=[require_staff()],
        )
        assert [c.scope for c in cmd.cooldowns] == ["user", "user", "chat"]
        assert len(cmd.policies) == 1
        single = Command(noop, name="y", permissions=require_staff())
        assert len(single.policies) == 1
        with pytest.raises(CommandRegistrationError):
            Command(noop, name="z", cooldown="often")

    def test_error_decorator(self) -> None:
        cmd = Command(noop, name="x")

        @cmd.error
        async def handler(ctx: Any, exc: BaseException) -> bool:
            return True

        assert cmd.error_handler is handler


class TestGroup:
    def test_nested_names_and_policies_chain(self) -> None:
        root = Group(None, _root=True, permissions="root-policy")
        mod = Group(noop, name="mod", permissions="mod-policy")
        warn = Command(two, name="warn", permissions="warn-policy")
        root.add_command(mod)
        mod.add_command(warn)
        assert warn.qualified_name == "mod warn"
        assert warn.effective_policies() == ("root-policy", "mod-policy", "warn-policy")
        assert warn.usage("!") == "!mod warn <a> [b]"
        assert warn.depth == 1
        assert mod.depth == 0

    def test_group_handler_takes_only_context(self) -> None:
        with pytest.raises(CommandRegistrationError, match="only take the context"):
            Group(two, name="g")

    def test_group_needs_a_name(self) -> None:
        with pytest.raises(CommandRegistrationError):
            Group(None)

    def test_duplicates_rejected_including_aliases(self) -> None:
        root = Group(None, _root=True)
        root.add_command(Command(noop, name="a", aliases=["b"]))
        with pytest.raises(CommandRegistrationError, match="already registered"):
            root.add_command(Command(noop, name="b"))
        with pytest.raises(CommandRegistrationError, match="already registered"):
            root.add_command(Command(noop, name="c", aliases=["a"]))

    def test_lookup_is_case_insensitive_and_alias_aware(self) -> None:
        root = Group(None, _root=True)
        cmd = root.add_command(Command(noop, name="ping", aliases=["p"]))
        assert root.get("PING") is cmd
        assert root.get("P") is cmd
        assert root.commands == (cmd,)
        assert root.get("missing") is None

    def test_cannot_register_twice(self) -> None:
        root = Group(None, _root=True)
        other = Group(None, _root=True)
        cmd = root.add_command(Command(noop, name="x"))
        with pytest.raises(CommandRegistrationError, match="already registered"):
            other.add_command(cmd)

    def test_remove_command(self) -> None:
        root = Group(None, _root=True)
        cmd = root.add_command(Command(noop, name="x", aliases=["y"]))
        assert root.remove_command("Y") is cmd
        assert root.get("x") is None
        assert cmd.parent is None
        assert root.remove_command("x") is None

    def test_depth_limit(self) -> None:
        root = Group(None, _root=True)
        node: Group = root
        for i in range(MAX_DEPTH):
            child = Group(None, name=f"g{i}")
            node.add_command(child)
            node = child
        with pytest.raises(CommandRegistrationError, match="nest at most"):
            node.add_command(Command(noop, name="leaf"))

    def test_size_limit(self) -> None:
        root = Group(None, _root=True)
        for i in range(MAX_PER_GROUP):
            root.add_command(Command(noop, name=f"c{i}"))
        with pytest.raises(CommandRegistrationError, match="at most"):
            root.add_command(Command(noop, name="one-too-many"))

    def test_walk_is_depth_first(self) -> None:
        root = Group(None, _root=True)
        mod = root.add_command(Group(None, name="mod"))
        assert isinstance(mod, Group)
        mod.add_command(Command(noop, name="warn"))
        root.add_command(Command(noop, name="ping"))
        assert [c.qualified_name for c in root.walk()] == ["mod", "mod warn", "ping"]

    def test_builtin_is_replaced_silently_but_user_commands_are_not(self) -> None:
        root = Group(None, _root=True)
        root.add_command(Command(noop, name="help", builtin=True))
        mine = root.add_command(Command(noop, name="help"))
        assert root.get("help") is mine
        with pytest.raises(CommandRegistrationError):
            root.add_command(Command(noop, name="help"))


class TestAppRegistration:
    def test_decorators_and_lookup(self) -> None:
        app = CommandApp()

        @app.command("ping", aliases=["p"])
        async def ping(ctx: Any) -> None:
            """Reply with pong."""

        @app.group("mod", description="Moderation")
        async def mod(ctx: Any) -> None: ...

        @mod.command("warn")
        async def warn(ctx: Any, who: str) -> None: ...

        @mod.group("roles")
        async def roles(ctx: Any) -> None: ...

        @roles.command("add")
        async def add(ctx: Any, role: int) -> None: ...

        assert isinstance(ping, Command)
        assert app.get_command("ping") is ping
        assert app.get_command("P") is ping
        assert app.get_command("mod warn") is warn
        assert app.get_command("mod roles add") is add
        assert app.get_command("mod nope") is None
        assert app.get_command("ping extra") is None
        assert app.get_command("") is None
        assert {c.name for c in app.commands} == {"help", "ping", "mod"}
        assert "mod roles add" in {c.qualified_name for c in app.walk_commands()}
        assert app.remove_command("ping") is ping

    def test_help_can_be_disabled(self) -> None:
        assert CommandApp(help_command=False).commands == ()

    def test_user_help_replaces_builtin(self) -> None:
        app = CommandApp()

        @app.command("help")
        async def my_help(ctx: Any) -> None: ...

        assert app.get_command("help") is my_help

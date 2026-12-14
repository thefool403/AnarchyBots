"""Commands and command groups (registration-time validation, usage generation, subcommands)."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

from AnarchyBots.commands.converters import Param, build_params
from AnarchyBots.commands.cooldown import Cooldown, as_cooldowns
from AnarchyBots.commands.errors import CommandRegistrationError
from AnarchyBots.commands.parser import NAME_RE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

__all__ = ["MAX_DEPTH", "MAX_PER_GROUP", "Command", "Group"]

MAX_DEPTH: Final = 4
"""Deepest allowed nesting of groups (``!a b c d``)."""
MAX_PER_GROUP: Final = 256
F = TypeVar("F", bound="Callable[..., Any]")


def _normalize_name(name: object, what: str) -> str:
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
        raise CommandRegistrationError(
            f"invalid {what} {name!r}: start with a letter, then letters, digits, '_' or '-' (max 32)"
        )
    return name.casefold()


def _as_policies(spec: object) -> tuple[object, ...]:
    if spec is None:
        return ()
    if isinstance(spec, (list, tuple, set, frozenset)):
        return tuple(cast("Iterable[object]", spec))
    return (spec,)


class Command:
    """A registered command. Create them with ``@app.command(...)`` / ``@group.command(...)``.

    A ``Command`` is callable: ``await cmd(ctx, *args)`` runs the original function unchanged, which
    makes handlers easy to unit-test.

    Attributes:
        name: Canonical (case-folded) name. ``aliases`` are extra names.
        description: Shown by ``!help`` (first docstring line by default).
        params: The compiled arguments (see :mod:`AnarchyBots.commands.converters`).
        cooldowns: Cooldown rules (all must pass).
        policies: Permission policies of **this** command; use :meth:`effective_policies` for the
            full inherited chain.
        hidden: Omit from the ``!help`` index (still runnable).
        parent: The enclosing :class:`Group`, if any.
    """

    def __init__(
        self,
        callback: Callable[..., Any] | None,
        *,
        name: str | None = None,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
        builtin: bool = False,
        _container: bool = False,
    ) -> None:
        if callback is None and not isinstance(self, Group):
            raise CommandRegistrationError("a command needs a handler function")
        self.callback = callback
        raw_name = name if name is not None else getattr(callback, "__name__", "")
        # ``_container`` is the app's nameless root group: the only nameless command.
        self.name = "" if _container else _normalize_name(raw_name, "command name")
        self.aliases = tuple(_normalize_name(a, "alias") for a in aliases)
        if len({self.name, *self.aliases}) != 1 + len(self.aliases):
            raise CommandRegistrationError(f"command {self.name!r} has duplicate aliases")
        doc = inspect.getdoc(callback) if callback is not None else None
        self.description = description if description is not None else (doc or "").split("\n", 1)[0]
        self.usage_override = usage
        self.cooldowns: tuple[Cooldown, ...] = as_cooldowns(cooldown)
        self.policies: tuple[object, ...] = _as_policies(permissions)
        self.hidden = hidden
        self.builtin = builtin
        self.parent: Group | None = None
        self.params: tuple[Param, ...] = build_params(callback) if callback is not None else ()
        self.is_async = callback is not None and inspect.iscoroutinefunction(callback)
        self.error_handler: Callable[..., Any] | None = None

    # ------------------------------------------------------------------ identity
    @property
    def qualified_name(self) -> str:
        """``"mod warn"`` for subcommand ``warn`` of group ``mod``."""
        parts: list[str] = []
        node: Command | None = self
        while node is not None and node.name:
            parts.append(node.name)
            node = node.parent
        return " ".join(reversed(parts))

    @property
    def depth(self) -> int:
        depth = 0
        node = self.parent
        while node is not None and node.name:
            depth += 1
            node = node.parent
        return depth

    def effective_policies(self) -> tuple[object, ...]:
        """Policies from the outermost group down to this command (all must allow)."""
        chain: list[object] = []
        node: Command | None = self
        while node is not None:
            chain[:0] = node.policies
            node = node.parent
        return tuple(chain)

    # ------------------------------------------------------------------ usage text
    def usage(self, prefix: str = "!") -> str:
        """``"!ban <user> [reason...]"`` (or the explicit ``usage=`` override)."""
        if self.usage_override is not None:
            return f"{prefix}{self.usage_override}"
        parts = [f"{prefix}{self.qualified_name}", *(p.usage() for p in self.params)]
        return " ".join(parts)

    def error(self, fn: F) -> F:
        """Decorator: ``@cmd.error`` registers ``async def handler(ctx, error) -> bool | None``.

        Return ``True`` when the error was handled (nothing else runs); otherwise the global handlers
        and the default behaviour follow.
        """
        self.error_handler = fn
        return fn

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.callback is None:
            return None
        result = self.callback(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.qualified_name!r})"


class Group(Command):
    """A command with subcommands: ``!mod warn @user``.

    The optional own handler runs when the group is invoked **without** a subcommand and must accept only
    the context (everything typed after the group name selects a subcommand). Without a handler, the
    group answers with its subcommand list.
    """

    def __init__(
        self,
        callback: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
        builtin: bool = False,
        _root: bool = False,
    ) -> None:
        super().__init__(
            callback,
            name=name,
            aliases=aliases,
            description=description,
            usage=usage,
            cooldown=cooldown,
            permissions=permissions,
            hidden=hidden or _root,
            builtin=builtin,
            _container=_root,
        )
        if self.params:
            raise CommandRegistrationError(
                f"group {self.name!r}: the group handler may only take the context "
                "(arguments belong to subcommands)"
            )
        self._children: dict[str, Command] = {}

    # ------------------------------------------------------------------ registry
    @property
    def commands(self) -> tuple[Command, ...]:
        """The distinct direct subcommands, in registration order."""
        seen: dict[int, Command] = {}
        for cmd in self._children.values():
            seen.setdefault(id(cmd), cmd)
        return tuple(seen.values())

    def walk(self) -> Iterator[Command]:
        """Depth-first iteration over every command below this group."""
        for cmd in self.commands:
            yield cmd
            if isinstance(cmd, Group):
                yield from cmd.walk()

    def get(self, name: str) -> Command | None:
        """Look up a direct child by name or alias (case-insensitive)."""
        return self._children.get(name.casefold())

    def add_command(self, command: Command) -> Command:
        """Register ``command`` (names and aliases must be unique within the group).

        A built-in command (the default ``help``) is silently replaced by a user command of the same
        name; any other duplicate raises.
        """
        if command.parent is not None:
            raise CommandRegistrationError(f"{command!r} is already registered")
        if self._depth_below() + 1 > MAX_DEPTH:
            raise CommandRegistrationError(f"command groups may nest at most {MAX_DEPTH} levels")
        if len(self.commands) >= MAX_PER_GROUP:
            raise CommandRegistrationError(f"a group holds at most {MAX_PER_GROUP} commands")
        names = (command.name, *command.aliases)
        for key in names:
            existing = self._children.get(key)
            if existing is not None and not existing.builtin:
                raise CommandRegistrationError(f"command name {key!r} is already registered")
        for key in names:
            existing = self._children.get(key)
            if existing is not None and existing.builtin:
                for stale in [k for k, v in self._children.items() if v is existing]:
                    del self._children[stale]
        for key in names:
            self._children[key] = command
        command.parent = self
        return command

    def remove_command(self, name: str) -> Command | None:
        """Unregister a direct child by name or alias; returns it (or ``None``)."""
        cmd = self._children.get(name.casefold())
        if cmd is None:
            return None
        for key in [k for k, v in self._children.items() if v is cmd]:
            del self._children[key]
        cmd.parent = None
        return cmd

    def _depth_below(self) -> int:
        return self.depth + (1 if self.name else 0)

    # ------------------------------------------------------------------ decorators
    def command(
        self,
        name: str | None = None,
        *,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
    ) -> Callable[[Callable[..., Any]], Command]:
        """``@group.command("warn")``: register a subcommand (returns the :class:`Command`)."""

        def decorator(fn: Callable[..., Any]) -> Command:
            return self.add_command(
                Command(
                    fn,
                    name=name,
                    aliases=aliases,
                    description=description,
                    usage=usage,
                    cooldown=cooldown,
                    permissions=permissions,
                    hidden=hidden,
                )
            )

        return decorator

    def group(
        self,
        name: str | None = None,
        *,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
    ) -> Callable[[Callable[..., Any]], Group]:
        """``@group.group("roles")``: register a nested group (returns the new :class:`Group`)."""

        def decorator(fn: Callable[..., Any]) -> Group:
            grp = Group(
                fn,
                name=name,
                aliases=aliases,
                description=description,
                usage=usage,
                cooldown=cooldown,
                permissions=permissions,
                hidden=hidden,
            )
            self.add_command(grp)
            return grp

        return decorator

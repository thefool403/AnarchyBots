# Command framework

`AnarchyBots.commands` is an **optional**, application-side command framework in the spirit of popular
Python bot libraries: decorators, aliases, groups and subcommands, typed arguments, cooldowns, role
permissions, automatic help and button routing.

!!! note "SDK convenience, not a native Anarchy feature"
    Anarchy has no slash-command registration API. Upstream parses the bot's own prefix for you and delivers
    `event.command`; everything else on this page (typed arguments, groups, cooldowns, permissions, help,
    button routing) is **this library parsing and routing events your bot already receives**. The optional
    `/` and `\` styles are plain-text parsing, see [Prefixes](#prefixes).

```python
from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.commands import CommandApp, Cooldown, RestText, require_staff
from AnarchyBots.events import EventDispatcher

async with AsyncAnarchyClient(token=TOKEN) as bot:
    app = CommandApp(bot)  # anything with messages.send / messages.edit works

    @app.command("ping", aliases=["p"], cooldown=Cooldown(1, 5))
    async def ping(ctx):
        await ctx.reply("Pong!")

    @app.command("warn", permissions=require_staff())
    async def warn(ctx, target: str, reason: RestText = "no reason"):
        await ctx.reply(f"{target} warned: {reason}")

    dispatcher = EventDispatcher(bot_id=...)  # one per bot
    app.attach(dispatcher)  # registers message + interaction handlers
```

## How an invocation runs

```text
event ─▶ detect command ─▶ resolve command / subcommand ─▶ command middleware (onion)
            └─ server-parsed `event.command` first,                 │
               else text + configured prefixes                      ▼
                                              1. permissions   app default → group → command, ALL must allow (fail closed)
                                              2. argument conversion (typed; `UsageError` with generated usage)
                                              3. cooldowns     consumed only after 1 and 2 passed
                                              4. before_invoke hooks
                                              5. the handler
                                              6. after_invoke hooks (always, once the handler started)
errors ─▶ command `@cmd.error` ─▶ global `@app.error_handler`s ─▶ default reply (usage / cooldown / denied)
                                                                  or re-raise (unexpected) so the dispatcher reports it
```

Because permissions run first, a non-staff user asking for a staff command learns nothing (not even its
usage line), and denied or malformed attempts never burn a cooldown.

Handlers run inline on the dispatcher's lane for the chat: a slow command delays later events of the same
chat, and the dispatcher's `handler_timeout` bounds it. Unexpected exceptions are re-raised after the error
handlers had their chance; the dispatcher then reports them through its error hooks and applies its
failure policy. Expected errors (usage, cooldown, permission) are answered with a short message instead.
Those replies are best-effort: a failing reply is logged, never raised.

## Prefixes

* Upstream parses the bot's **own** prefix (default `!`; 1–3 of `! $ % & * + - = ~ > ;`) and delivers
  `event.command` (`name`, `args`, `text`). When it is present the framework trusts it and only re-tokenizes
  `text` to honour quotes.
* For text the server did not parse, `CommandApp(prefixes=("!", "$"))` detects `<prefix><letter>…` at the
  very start of the message. The upstream rule applies: a prefix must be **immediately followed by a letter**
  (`!!!`, `! hi`, `!1` and ` !ping` are not commands; the name is up to 32 characters).
* `CommandApp(enable_slash_style=True)` additionally accepts `/ping` and `\ping` as an **application-level**
  convention. These are not valid bot prefixes upstream, not native slash commands, and only work for text the
  bot actually receives (a developer bot receives all chat text; a community bot only text directed at it).
* `message.edited` events do **not** run commands unless `run_on_edit=True` (upstream warns that an edited
  command would otherwise run twice).

## Arguments

The handler's first parameter is the context; the others are the command's arguments.

| Annotation | Accepts |
|---|---|
| `str` / none | the token |
| `int`, `float` | ASCII digits only, bounded length; no `nan`/`inf`; no `0x`/`1_000` |
| `bool` | `true/yes/y/on/1/enable[d]` and `false/no/n/off/0/disable[d]` |
| `Enum` | member name or value, case-insensitive |
| `Literal["a", 3]` | one of the literals, case-insensitive |
| `X \| None = None` | optional (give it a default; without one it is required, like in Python) |
| `*rest: int` | all remaining tokens, each converted |
| `Annotated[str, Rest()]` / `RestText` | the raw remaining text, spacing preserved |
| `Annotated[T, Converter(fn)]` | `fn(ctx, token) -> T`, sync or async; raise `ValueError` for bad input |

* Quoted arguments: `!say "hello world" 'x y'` (straight or curly quotes, `\"` and `\\` escapes inside quotes;
  an apostrophe inside a word is literal). The tokenizer is our own bounded implementation: at most 2000
  characters and 64 tokens, never a shell, never `eval`.
* Errors are `UsageError`s that name the **argument**, never the value, and the default reply appends the
  generated usage (`!add <a> <b>`).
* With `from __future__ import annotations`, a `Converter(fn)` used in an annotation must be a module-level
  name (annotations are resolved from module globals). A local one is rejected at registration with a clear
  message.
* Keyword-only parameters and `**kwargs` are not supported (rejected at registration).

## Groups and subcommands

```python
@app.group(
    "mod", aliases=["m"], permissions=require_staff()
)  # permissions apply to every subcommand
async def mod(ctx):  # optional: runs for plain `!mod`
    ...


@mod.command("warn", cooldown=Cooldown(1, 10, "chat"))
async def warn(ctx, who: str, reason: RestText = ""): ...
```

`!mod warn bob rude`. A group without a handler answers with its subcommand list. At most 4 levels deep and
256 commands per group. Names and aliases are case-insensitive and unique per group; the built-in `help`
is replaced silently if you register your own.

## Cooldowns

`Cooldown(rate=1, per=5.0, scope="user" | "chat" | "bot")`: `rate` uses per `per` seconds, tracked
separately for each user id / chat id / the whole bot. Several cooldowns may be combined
(`cooldown=[Cooldown(1, 5), Cooldown(10, 600, "chat")]`) and are acquired all-or-nothing. State lives in a
per-app `CooldownTracker` with an LRU bound (`cooldown_max_keys`, default 10 000), so an identity flood cannot
grow memory. These are an anti-spam courtesy and do not replace the platform rate limits (the SDK's rate
limiter already enforces those for the whole bot).

## Permissions (fail closed)

```python
# doctest: nocheck
@app.command("ban", permissions=require_staff())            # Agent 100, leader 101, curator 102
@app.command("curate", permissions=require_roles(102))
@app.command("vip", permissions=allow_users("<uid>", ...))   # your own allowlist of verified account ids
@app.command("x", permissions=[require_staff(), my_async_policy])   # all must allow
```

* A role is read **only** from `ctx.author.role`, a field of the signed event. It is never taken from message
  text, mentions, arguments or button ids; typing "I am staff" or `role=101` gains nothing.
* `role is None` (not a community member), unknown numbers and non-integers are never staff.
* A policy is `check(ctx)` (sync or async; or a plain callable) returning `True` or a
  `PermissionDecision`. **Anything else denies**: falsy or odd return values, and exceptions (logged by type
  only). There is no "allow on error".
* `CommandApp(permissions=...)` sets an app-wide default that is ANDed with group and command policies.
* `!help` only lists commands the asker may run; a forbidden command and a nonexistent one look identical.

## Buttons and interactions

```python
@app.button("again")  # exact id
async def again(ctx):  # ctx: InteractionContext
    await ctx.reply(f"pong, {ctx.user.nickname}")
    await ctx.remove_buttons()  # removing buttons is allowed at any time


@app.button("vote-*")  # prefix route: ctx.suffix == "42" for button id "vote-42"
async def vote(ctx): ...
```

Upstream button ids are 1–32 of `A-Za-z0-9_-`: there is **no `:`**, so encode parameters with `-`/`_`.
Pressed ids that do not match that grammar never route.

**A press carries no role.** An `interaction` event has the presser's `uid` and `nickname` only
(upstream *Security*: "a button press does not carry the role of who pressed it"), and a button id is not a
credential. So routes are **public by default** and anything privileged must opt in and bring an out-of-band
authorizer built from data *your application stored itself*:

```python
registry = MessageOwnerRegistry()  # bounded, expiring message_id -> owner uid
sent = await ctx.reply("Close the poll?", buttons=[Button(id="close", label="Close")])
registry.bind(sent.message_id, ctx.author.uid)  # fill it when you SEND the message


@app.button("close", privileged=True, authorizer=OwnerAuthorizer(registry))
async def close(ctx): ...
```

`privileged=True` without any authorizer is a registration error (`app.validate()`, called by `attach()`), and
at run time a missing/raising/non-allowing authorizer **denies** the press silently (hook
`@app.on_interaction_denied`, or `reply_on_interaction_denied=True`). Ready-made authorizers:
`OwnerAuthorizer(MessageOwnerRegistry)` and `AllowListAuthorizer([...uids])`; or implement
`authorize(ctx) -> bool | PermissionDecision` against your database.

## Replies

`ctx.reply(...)` quotes the triggering message (`replyMessageId`); `ctx.send(...)` does not. Both accept
`buttons=`, `embed=` and `image=`. Replies are **idempotent per event**: the key is derived from the event id
and a per-context counter, so when an event is redelivered (delivery is at-least-once) the server returns the
first reply instead of posting twice. Disable with `idempotent_replies=False`.

## Errors and hooks

`@app.before_invoke`, `@app.after_invoke`, `@cmd.error` and `@app.error_handler` (return `True` to mark an
error handled), `@app.on_unknown_command` (silent by default: a bot that answers every unknown `!word` is a
spam machine). All user-facing texts live in `CommandMessages` for localisation.

**Failure notices are throttled.** A refused command (denied, usage error, cooldown, internal error) can answer
with a short notice. Because those paths run *before* cooldown accounting, an unthrottled notice would let any
chat member make the bot post one reply per message and burn its `bot-send` / `bot-thread` quota. The app
therefore allows at most **one notice per user per 10 s and ten per chat per minute**
(`notice_cooldowns=DEFAULT_NOTICE_COOLDOWNS`); the command is still refused every time, only the *reply* is
dropped. Tune it with `notice_cooldowns=Cooldown(1, 30.0, "user")` (a `Cooldown`, a list of them, or `(rate, per)`
tuples) or switch it off with `notice_cooldowns=None`. The notice table is bounded and separate from command
cooldowns.

## Help

`!help` (index of commands you may run, hidden ones excluded) and `!help <command>` / `!help mod warn`
(details: usage, description, aliases, subcommands, cooldown). Output is clipped to the 2000-character message
limit. `EmbedHelpFormatter` renders a card with the SDK's validated `Embed` builder; supply your own object with
`format_index`, `format_command` and `format_not_found` for full control.

## Middleware

`app.use(mw)` adds *command* middleware `async def mw(ctx, call_next)` around the whole pipeline above, and
`app.use_interaction(mw)` the same for buttons; see [Middleware](middleware.md).

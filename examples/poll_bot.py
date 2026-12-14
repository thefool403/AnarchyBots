"""Poll bot: one vote per person, closing a poll by removing its buttons, and a results embed.

What it shows
-------------
* ``!poll "Question" "Option A" "Option B" ...`` posts the question with one button per option (2 to 4
  options, plus an "End poll" button: a message holds at most 5 buttons, labels up to 40 characters).
* A prefix route ``@bot.button("vote-*")`` receives every vote; ``ctx.suffix`` carries the option index.
  Presses are untrusted input: the index is validated and the voter is the signed event's ``user.uid``.
* **One vote per person.** Pressing the same option twice counts once, pressing another option moves the
  vote. (Event de-duplication on ``eventId`` is built in, but two *different* presses are two events: the
  dedup you need here is per account, so the tally is a ``dict[uid, option]``.)
* Votes are silent (no reply per press) so the chat is not spammed and the ``bot-send`` / ``bot-thread``
  rate limits are not burned. Only closing posts something.
* Closing is **owner-only**: a button press has no role, so the owner of each poll is recorded when the bot
  sends it (``MessageOwnerRegistry``) and an ``OwnerAuthorizer`` checks the presser's uid against it.
  "Close" removes ALL the buttons (allowed at any time) and posts the results as an embed.

Storage: only ids and counters are kept (message id -> question, options, uid -> option) in a bounded
in-memory table. Use your own database for polls that must survive a restart.

Run
---
    python examples/poll_bot.py --demo
    ANARCHY_BOT_TOKEN=anb_... python examples/poll_bot.py     # then: !poll "Best colour?" Red Blue Green

Security notes: token only from the environment; question/option texts come from chat and are sent back as
plain text, never fetched or interpreted.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient, Button, Embed
from AnarchyBots.commands import (
    CommandContext,
    InteractionContext,
    MessageOwnerRegistry,
    OwnerAuthorizer,
)
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.testing import FakeClock

MAX_POLLS = 200  # bounded memory: the oldest poll is forgotten first
MAX_OPTIONS = 4  # + the "End poll" button = 5 buttons, the upstream maximum


@dataclass
class Poll:
    question: str
    options: tuple[str, ...]
    votes: dict[str, int] = field(default_factory=dict)  # account uid -> option index
    closed: bool = False

    def tally(self) -> list[int]:
        counts = [0] * len(self.options)
        for choice in self.votes.values():
            counts[choice] += 1
        return counts


def results_embed(poll: Poll) -> Embed:
    counts, total = poll.tally(), len(poll.votes)
    embed = Embed(title=f"Poll closed: {poll.question}"[:256]).set_color("#5865F2")
    embed = embed.set_description(f"{total} vote{'s' if total != 1 else ''}")
    for option, count in zip(poll.options, counts, strict=True):
        share = round(100 * count / total) if total else 0
        embed = embed.add_field(name=option, value=f"{count} ({share}%)", inline=True)
    return embed.set_footer("One vote per person; the last choice counts")


def register(bot: AsyncAnarchyClient) -> OrderedDict[str, Poll]:
    """Register the command and button routes; returns the poll table (message id -> Poll)."""
    polls: OrderedDict[str, Poll] = OrderedDict()
    owners = MessageOwnerRegistry()

    @bot.command("poll", description='Start a poll: !poll "Question" "Option A" "Option B" ...')
    async def poll(ctx: CommandContext, question: str, *options: str) -> None:
        if not 2 <= len(options) <= MAX_OPTIONS:
            await ctx.reply(f"Give 2 to {MAX_OPTIONS} options.")
            return
        try:
            buttons = [Button(id=f"vote-{i}", label=text) for i, text in enumerate(options)]
            buttons.append(Button(id="end", label="End poll (owner)"))
            sent = await ctx.send(f"Poll: {question}"[:2000], buttons=buttons)
        except ValidationError as exc:  # e.g. an option longer than 40 characters; nothing was sent
            await ctx.reply(f"Could not start the poll ({exc.field}).")
            return
        polls[sent.message_id] = Poll(question, tuple(options))
        owners.bind(sent.message_id, ctx.author.uid)
        while len(polls) > MAX_POLLS:
            polls.popitem(last=False)

    @bot.button("vote-*")
    async def vote(ctx: InteractionContext) -> None:
        current = polls.get(ctx.message_id)
        if current is None or current.closed or not ctx.suffix.isdecimal():
            return  # unknown/closed poll or a forged button id: ignore silently
        index = int(ctx.suffix)
        if index < len(current.options):
            current.votes[ctx.user.uid] = (
                index  # same option twice = one vote; another option = moved
            )

    @bot.button("end", privileged=True, authorizer=OwnerAuthorizer(owners))
    async def end(ctx: InteractionContext) -> None:
        current = polls.get(ctx.message_id)
        if current is None or current.closed:
            return
        current.closed = True
        await ctx.remove_buttons()  # closing a poll = removing its buttons (works at any time)
        await ctx.send(embed=results_embed(current))

    return polls


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    extra = {"clock": FakeClock()} if args.demo else {}
    async with open_async(
        args, will="answer !poll in every chat the bot was added to", needs_thread=False, **extra
    ) as session:
        bot, world = session.bot, session.demo
        polls = register(bot)
        if world is None:
            await bot.run_polling()
            return 0
        return await _demo(bot, world, polls)


async def _demo(bot: AsyncAnarchyClient, world: DemoWorld, polls: OrderedDict[str, Poll]) -> int:
    async def until(predicate) -> None:  # type: ignore[no-untyped-def]
        if not await run_for(10.0, until=predicate):
            raise RuntimeError("timed out waiting for the bot")

    await bot.start_polling(after="0")
    try:
        world.say('!poll "Best colour?" Red Blue Green')
        await until(lambda: len(polls) == 1)
        message_id = next(iter(polls))
        current = polls[message_id]
        world.press(message_id, "vote-0")  # Ana: Red
        world.press(message_id, "vote-0")  # Ana again: still one vote
        world.press(message_id, "vote-1", user=world.staff)  # Leo: Blue
        await until(lambda: len(current.votes) == 2)
        world.press(message_id, "vote-1")  # Ana changes her mind: Blue
        await until(lambda: current.tally() == [0, 2, 0])
        world.press(message_id, "end", user=world.staff)  # not the owner -> refused (fail closed)
        await run_for(0.4)
        refused = not current.closed
        world.press(message_id, "end")  # the owner closes it
        await until(lambda: current.closed and len(world.bot_messages()) >= 2)
    finally:
        await bot.stop_polling()
    print("\n".join(world.transcript()))
    final = world.server.thread(world.thread).messages[world.bot_messages()[-1].message_id]
    print(
        f"tally: {current.tally()}; non-owner refused: {refused}; embed: {final.embed.get('title')}"
    )
    ok = current.tally() == [0, 2, 0] and refused and not world.bot_messages()[0].buttons
    return 0 if ok else 1


if __name__ == "__main__":
    main_guard(main)

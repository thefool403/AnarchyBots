"""Client-side rate limiter: every outgoing attempt is charged against the upstream rules.

How it works
------------
``acquire(endpoint, thread_id=...)`` looks up the rules charged by the
endpoint (``bot-send`` *and* ``bot-thread`` for a message send, ...), builds one bucket per rule --
per bot (``bot-send``), per bot **and chat** (``bot-thread``) -- plus the shared per-address
``bot-api-ip`` bucket, and asks the backend for one **atomic** reservation of all of them. The
backend answers with the number of seconds to wait; the limiter sleeps that long (on the injected
clock) and returns a :class:`Permit`. Reservations are made in arrival order, so waiters are served
first-come-first-served per bucket; the number of simultaneous waiters is bounded
(:class:`~AnarchyBots.exceptions.RateLimitQueueFullError`) and so is the time one call may wait
(:class:`~AnarchyBots.exceptions.RateLimitWaitTimeoutError`, raised *before* sleeping when the
needed wait is already known to exceed the limit).

Upstream charges the limits before any work -- also on refused or replayed requests -- so **every**
attempt, retries included, must call ``acquire``. The server stays authoritative: after a 429 call
:meth:`RateLimiter.note_response` (or :meth:`RateLimiter.anote_response`) with the
``X-RateLimit-Rule`` and ``Retry-After`` values; the named bucket is frozen for that long and
restarts nearly empty, which prevents retry storms.

Cancellation: if a waiting task is cancelled (or the thread is interrupted) the reservation is
returned to the backend, so abandoned waiters never leak quota nor starve those behind them.

.. warning::

   Never use proxies or several egress addresses to get around a shared quota; see
   :mod:`AnarchyBots.rate_limits.ip`.
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
from typing import TYPE_CHECKING
from urllib.parse import quote

from AnarchyBots.exceptions import (
    ConfigurationError,
    RateLimitQueueFullError,
    RateLimitWaitTimeoutError,
)
from AnarchyBots.rate_limits.ip import IPCoordinator
from AnarchyBots.rate_limits.memory import MemoryBackend
from AnarchyBots.rate_limits.protocols import BucketRequest, Grant, RateLimitBackend, Reservation
from AnarchyBots.rate_limits.rules import RateLimitRule, RuleRegistry, normalize_endpoint
from AnarchyBots.rate_limits.stats import RateLimitStats, StatsRecorder
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from AnarchyBots.config import RateLimitConfig

__all__ = ["Permit", "RateLimiter"]

_log = logging.getLogger("AnarchyBots.rate_limits")
_EPS = 1e-9
_MAX_PLAN_CACHE = 256
_MAX_PENALTIES = 1024
_DEFAULT_MAX_COOLDOWN = 3600.0

_Hold = tuple[RateLimitBackend, tuple[Grant, ...]]


def _segment(value: str) -> str:
    return quote(value, safe="")


class Permit:
    """Proof that quota was reserved (and, if needed, waited for) for one outgoing attempt.

    Attributes:
        endpoint: Normalised endpoint template (``"POST /threads/:threadId/messages"``).
        rules: Names of the rules that were charged (``bot-api-ip`` included when enabled).
        waited: Seconds the caller actually waited for quota.
    """

    __slots__ = ("_holds", "_limiter", "_released", "endpoint", "rules", "waited")

    def __init__(
        self,
        limiter: RateLimiter,
        endpoint: str,
        rules: tuple[str, ...],
        waited: float,
        holds: tuple[_Hold, ...],
    ) -> None:
        self._limiter = limiter
        self.endpoint = endpoint
        self.rules = rules
        self.waited = waited
        self._holds = holds
        self._released = False

    def release(self) -> None:
        """Give the charge back because the request was **never sent** (e.g. it failed local
        validation).

        Idempotent. Do not call it for a request that reached the network: upstream counted it.
        Works with backends that support blocking calls; use :meth:`arelease` otherwise.
        """
        if self._released:
            return
        self._released = True
        for backend, grants in self._holds:
            backend.release_sync(grants)

    async def arelease(self) -> None:
        """Async twin of :meth:`release`."""
        if self._released:
            return
        self._released = True
        for backend, grants in self._holds:
            await backend.release(grants)

    def __repr__(self) -> str:
        return f"Permit(endpoint={self.endpoint!r}, waited={self.waited:.3f}, rules={self.rules})"


class _Plan:
    __slots__ = ("endpoint", "names", "rules")

    def __init__(
        self, endpoint: str, rules: tuple[RateLimitRule, ...], ip_name: str | None
    ) -> None:
        self.endpoint = endpoint
        self.rules = rules
        self.names = tuple(r.name for r in rules) + ((ip_name,) if ip_name else ())


class RateLimiter:
    """Per-bot rate limiter (one per client; bots only share state through an explicit backend).

    Args:
        config: :class:`~AnarchyBots.config.RateLimitConfig` (enabled, max_wait, max_queue,
            include_ip_rule, rule_overrides).
        bot_key: Stable identity used to namespace this bot's buckets -- the **verified** bot id
            once known, a token fingerprint before that. Never the raw token. Two limiters with
            different keys never share state, even on the same backend.
        backend: Where bucket state lives. Default: a private :class:`MemoryBackend`. Pass one
            shared instance (or a Redis backend) to coordinate several workers of the *same* bot.
        ip_coordinator: Holder of the per-address quota; share one instance between limiters that
            use the same egress address. Default: private.
        clock: Injectable time source (monotonic for all local timing).
        registry: Rule registry; default built from ``config.rule_overrides``.
        namespace: Key prefix (use ``StorageConfig.namespace_prefix``). In Redis Cluster put a hash
            tag in it (``"{anarchy}"``) so that all buckets of a reservation live in one slot.
    """

    def __init__(
        self,
        config: RateLimitConfig,
        *,
        bot_key: str,
        backend: RateLimitBackend | None = None,
        ip_coordinator: IPCoordinator | None = None,
        clock: Clock | None = None,
        registry: RuleRegistry | None = None,
        namespace: str = "anarchy",
    ) -> None:
        if not bot_key or any(ord(c) < 32 for c in bot_key):
            raise ConfigurationError(
                "RateLimiter bot_key must be a non-empty string without control characters"
            )
        self._config = config
        self._bot_key = bot_key
        self._backend: RateLimitBackend = backend if backend is not None else MemoryBackend()
        self._ip = ip_coordinator if ip_coordinator is not None else IPCoordinator()
        self._ip_backend: RateLimitBackend = (
            self._ip.backend if self._ip.backend is not None else self._backend
        )
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._registry = registry if registry is not None else RuleRegistry(config.rule_overrides)
        self._ns = namespace
        self._bot_prefix = f"{namespace}:rl:bot:{_segment(bot_key)}:"
        self._ip_key = self._ip.bucket_key(namespace)
        self._plans: dict[str, _Plan] = {}
        self._stats = StatsRecorder()
        self._pen_lock = threading.Lock()
        self._penalties: dict[str, float] = {}  # bucket key -> monotonic instant
        self._rule_penalties: dict[str, float] = {}  # rule name -> monotonic instant (chat unknown)

    # -- introspection --------------------------------------------------------------------------

    @property
    def bot_key(self) -> str:
        """Identity used to namespace this limiter's buckets."""
        return self._bot_key

    @property
    def backend(self) -> RateLimitBackend:
        """The backend holding this bot's bucket state."""
        return self._backend

    @property
    def ip_coordinator(self) -> IPCoordinator:
        """The (possibly shared) per-address coordinator."""
        return self._ip

    @property
    def registry(self) -> RuleRegistry:
        """The rule registry in use."""
        return self._registry

    @property
    def enabled(self) -> bool:
        """Whether local limiting is active (``RateLimitConfig.enabled``)."""
        return self._config.enabled

    def stats(self) -> RateLimitStats:
        """Snapshot of usage counters (acquisitions, waits, rejections, server 429s, per rule)."""
        return self._stats.snapshot()

    def __repr__(self) -> str:
        return f"RateLimiter(bot_key={self._bot_key!r}, enabled={self._config.enabled})"

    # -- acquiring ------------------------------------------------------------------------------

    async def acquire(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> Permit:
        """Reserve quota for one outgoing attempt of ``endpoint`` and wait until it is available.

        Args:
            endpoint: Endpoint *template*, e.g. ``"POST /threads/:threadId/messages"``.
            thread_id: Chat id for the per-chat rule (``bot-thread``).
            max_wait: Longest acceptable wait in seconds (default ``config.max_wait``; ``math.inf``
                = no limit, ``0`` = fail instead of waiting).

        Raises:
            RateLimitWaitTimeoutError: the wait needed exceeds ``max_wait`` (raised without
                waiting).
            RateLimitQueueFullError: ``config.max_queue`` callers are already waiting.
            asyncio.CancelledError: the reservation is returned to the backend before it propagates.
        """
        plan = self._plan(endpoint)
        if not self._config.enabled:
            return self._passthrough(plan)
        limit = self._wait_limit(max_wait)
        now = self._clock.monotonic()
        bot_reqs, ip_reqs = self._requests(plan, thread_id)
        min_wait = self._cooldown(bot_reqs, ip_reqs, now)
        if min_wait > limit + _EPS:
            self._stats.timeout()
            raise self._timeout(plan, needed=min_wait)
        holds: list[_Hold] = []
        try:
            res = await self._reserve(
                bot_reqs, ip_reqs, now=now, min_wait=min_wait, limit=limit, holds=holds
            )
        except BaseException:
            await self._shielded_release(holds)
            raise
        if not res.granted:
            self._stats.timeout()
            raise self._timeout(plan, needed=res.wait)
        wait = res.wait
        if wait > 0.0:
            if not self._stats.try_enter_queue(self._config.max_queue):
                await self._shielded_release(holds)
                raise RateLimitQueueFullError(
                    f"{self._config.max_queue} callers are already waiting for rate-limit quota",
                    rule=plan.names[0] if plan.names else None,
                    bot_id=self._bot_key,
                )
            try:
                await self._clock.sleep(wait)
            except BaseException:
                await self._shielded_release(holds)
                raise
            finally:
                self._stats.leave_queue()
        return self._granted(plan, now, holds, slept=wait > 0.0)

    def acquire_sync(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> Permit:
        """Blocking twin of :meth:`acquire` (uses ``clock.sleep_sync``; the backend must support
        blocking calls)."""
        plan = self._plan(endpoint)
        if not self._config.enabled:
            return self._passthrough(plan)
        if not (self._backend.supports_sync and self._ip_backend.supports_sync):
            raise ConfigurationError(
                "this rate-limit backend only supports async use; call `await acquire()` instead"
            )
        limit = self._wait_limit(max_wait)
        now = self._clock.monotonic()
        bot_reqs, ip_reqs = self._requests(plan, thread_id)
        min_wait = self._cooldown(bot_reqs, ip_reqs, now)
        if min_wait > limit + _EPS:
            self._stats.timeout()
            raise self._timeout(plan, needed=min_wait)
        holds: list[_Hold] = []
        try:
            res = self._reserve_sync(
                bot_reqs, ip_reqs, now=now, min_wait=min_wait, limit=limit, holds=holds
            )
        except BaseException:
            self._release_holds_sync(holds)
            raise
        if not res.granted:
            self._stats.timeout()
            raise self._timeout(plan, needed=res.wait)
        wait = res.wait
        if wait > 0.0:
            if not self._stats.try_enter_queue(self._config.max_queue):
                self._release_holds_sync(holds)
                raise RateLimitQueueFullError(
                    f"{self._config.max_queue} callers are already waiting for rate-limit quota",
                    rule=plan.names[0] if plan.names else None,
                    bot_id=self._bot_key,
                )
            try:
                self._clock.sleep_sync(wait)
            except BaseException:
                self._release_holds_sync(holds)
                raise
            finally:
                self._stats.leave_queue()
        return self._granted(plan, now, holds, slept=wait > 0.0)

    # -- server feedback ------------------------------------------------------------------------

    def note_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None = None,
        retry_after: float | None = None,
        thread_id: str | None = None,
    ) -> None:
        """Feed a server answer back. Only HTTP 429 has an effect: the reported rule
        (``X-RateLimit-Rule``) is frozen for ``Retry-After`` seconds and restarts with at most one
        token.

        If ``rule`` is missing or unknown (a rule newer than this SDK) every rule of the endpoint is
        frozen. Safe to call from async code with the in-memory backend; with an async-only
        distributed backend also use :meth:`anote_response` so the cool-down reaches the other
        workers.
        """
        if status != 429:
            return
        targets, duration = self._penalty_plan(endpoint, rule, retry_after, thread_id)
        self._register_429(targets)
        if not self._config.enabled:
            return
        now = self._clock.monotonic()
        self._remember_penalties(targets, now + duration)
        for key, r, backend in targets:
            if key is not None and backend.supports_sync:
                backend.penalize_sync(key, r, duration=duration, now=now)

    async def anote_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None = None,
        retry_after: float | None = None,
        thread_id: str | None = None,
    ) -> None:
        """Async twin of :meth:`note_response` that also propagates the cool-down to async-only
        backends."""
        if status != 429:
            return
        targets, duration = self._penalty_plan(endpoint, rule, retry_after, thread_id)
        self._register_429(targets)
        if not self._config.enabled:
            return
        now = self._clock.monotonic()
        self._remember_penalties(targets, now + duration)
        for key, r, backend in targets:
            if key is not None:
                await backend.penalize(key, r, duration=duration, now=now)

    # -- internals ------------------------------------------------------------------------------

    def _wait_limit(self, max_wait: float | None) -> float:
        limit = self._config.max_wait if max_wait is None else max_wait
        return max(0.0, limit)

    def _plan(self, endpoint: str) -> _Plan:
        plan = self._plans.get(endpoint)
        if plan is not None:
            return plan
        norm = normalize_endpoint(endpoint)
        rules = tuple(self._registry.get(n) for n in self._registry.rules_for(norm))
        if not rules:
            _log.debug("no endpoint-specific rule for %r; only the address rule applies", norm)
        plan = _Plan(
            norm, rules, self._registry.ip_rule.name if self._config.include_ip_rule else None
        )
        if len(self._plans) < _MAX_PLAN_CACHE:
            self._plans[endpoint] = plan
        return plan

    def _bucket_key(self, rule: RateLimitRule, thread_id: str | None) -> str:
        if rule.scope == "bot_thread":
            return f"{self._bot_prefix}{rule.name}:t:{_segment(thread_id) if thread_id else '_'}"
        return f"{self._bot_prefix}{rule.name}"

    def _requests(
        self, plan: _Plan, thread_id: str | None
    ) -> tuple[list[BucketRequest], list[BucketRequest]]:
        bot = [BucketRequest(self._bucket_key(r, thread_id), r) for r in plan.rules]
        ip = (
            [BucketRequest(self._ip_key, self._registry.ip_rule)]
            if self._config.include_ip_rule
            else []
        )
        return bot, ip

    def _cooldown(
        self, bot_reqs: list[BucketRequest], ip_reqs: list[BucketRequest], now: float
    ) -> float:
        """Longest still-active server cool-down among this request's buckets (seconds from now)."""
        if not self._penalties and not self._rule_penalties:
            return 0.0
        until = 0.0
        with self._pen_lock:
            for req in (*bot_reqs, *ip_reqs):
                for table, k in ((self._penalties, req.key), (self._rule_penalties, req.rule.name)):
                    u = table.get(k)
                    if u is None:
                        continue
                    if u <= now:
                        del table[k]
                    elif u > until:
                        until = u
        return max(0.0, until - now)

    async def _reserve(
        self,
        bot_reqs: list[BucketRequest],
        ip_reqs: list[BucketRequest],
        *,
        now: float,
        min_wait: float,
        limit: float,
        holds: list[_Hold],
    ) -> Reservation:
        cap = None if math.isinf(limit) else limit
        if not ip_reqs or self._ip_backend is self._backend:
            res = await self._backend.reserve(
                [*bot_reqs, *ip_reqs], now=now, min_wait=min_wait, max_wait=cap
            )
            if res.granted:
                holds.append((self._backend, res.grants))
            return res
        # Two stores: bot buckets first, then the address bucket not earlier than the first step.
        first: Reservation | None = None
        if bot_reqs:
            first = await self._backend.reserve(bot_reqs, now=now, min_wait=min_wait, max_wait=cap)
            if not first.granted:
                return first
            holds.append((self._backend, first.grants))
        second = await self._ip_backend.reserve(
            ip_reqs, now=now, min_wait=max(min_wait, first.wait if first else 0.0), max_wait=cap
        )
        if not second.granted:
            await self._release_holds(holds)
            holds.clear()
            return second
        holds.append((self._ip_backend, second.grants))
        return second

    def _reserve_sync(
        self,
        bot_reqs: list[BucketRequest],
        ip_reqs: list[BucketRequest],
        *,
        now: float,
        min_wait: float,
        limit: float,
        holds: list[_Hold],
    ) -> Reservation:
        cap = None if math.isinf(limit) else limit
        if not ip_reqs or self._ip_backend is self._backend:
            res = self._backend.reserve_sync(
                [*bot_reqs, *ip_reqs], now=now, min_wait=min_wait, max_wait=cap
            )
            if res.granted:
                holds.append((self._backend, res.grants))
            return res
        first: Reservation | None = None
        if bot_reqs:
            first = self._backend.reserve_sync(bot_reqs, now=now, min_wait=min_wait, max_wait=cap)
            if not first.granted:
                return first
            holds.append((self._backend, first.grants))
        second = self._ip_backend.reserve_sync(
            ip_reqs, now=now, min_wait=max(min_wait, first.wait if first else 0.0), max_wait=cap
        )
        if not second.granted:
            self._release_holds_sync(holds)
            holds.clear()
            return second
        holds.append((self._ip_backend, second.grants))
        return second

    async def _release_holds(self, holds: list[_Hold]) -> None:
        for backend, grants in holds:
            await backend.release(grants)

    def _release_holds_sync(self, holds: list[_Hold]) -> None:
        for backend, grants in holds:
            try:
                backend.release_sync(grants)
            except Exception:
                _log.warning("could not return an unused rate-limit reservation", exc_info=True)

    async def _shielded_release(self, holds: list[_Hold]) -> None:
        """Return reservations from a cancelled waiter; survives a second cancellation."""
        try:
            await asyncio.shield(self._release_holds(holds))
        except Exception:
            _log.warning("could not return an unused rate-limit reservation", exc_info=True)

    def _granted(self, plan: _Plan, started: float, holds: list[_Hold], *, slept: bool) -> Permit:
        # "waited" is time spent waiting for QUOTA. An acquire that was granted at once did not wait, however
        # long its own bookkeeping took: on a high-resolution clock those microseconds would otherwise count
        # every send as a wait (and differ per platform / Python version).
        waited = max(0.0, self._clock.monotonic() - started) if slept else 0.0
        self._stats.acquired(plan.names, waited)
        if waited > 0.0:
            _log.debug("rate limit: waited %.3fs for %s", waited, plan.endpoint)
        return Permit(self, plan.endpoint, plan.names, waited, tuple(holds))

    def _passthrough(self, plan: _Plan) -> Permit:
        self._stats.acquired(plan.names, 0.0)
        return Permit(self, plan.endpoint, plan.names, 0.0, ())

    def _timeout(self, plan: _Plan, *, needed: float) -> RateLimitWaitTimeoutError:
        return RateLimitWaitTimeoutError(
            f"rate limit: {plan.endpoint} would wait {needed:.1f}s for quota, longer than allowed",
            waited=0.0,
            needed=needed,
            rule=plan.names[0] if plan.names else None,
            bot_id=self._bot_key,
        )

    # -- server cool-downs ----------------------------------------------------------------------

    def _penalty_plan(
        self, endpoint: str, rule: str | None, retry_after: float | None, thread_id: str | None
    ) -> tuple[list[tuple[str | None, RateLimitRule, RateLimitBackend]], float]:
        """Which buckets to freeze, and for how long. ``key is None`` = rule-wide (chat unknown)."""
        plan = self._plan(endpoint)
        named = self._registry.find(rule)
        targets: list[tuple[str | None, RateLimitRule, RateLimitBackend]] = []
        if named is not None:
            chosen = [named]
        else:
            if rule is not None:
                _log.debug(
                    "server reported unknown rate rule %r; freezing all rules of %s",
                    rule,
                    plan.endpoint,
                )
            chosen = list(plan.rules)
        for r in chosen:
            if r.scope == "ip":
                targets.append((self._ip_key, r, self._ip_backend))
            elif r.scope == "bot_thread" and not thread_id:
                targets.append((None, r, self._backend))
            else:
                targets.append((self._bucket_key(r, thread_id), r, self._backend))
        ref = named or (chosen[0] if chosen else None)
        cap = max(ref.window_seconds, _DEFAULT_MAX_COOLDOWN) if ref else _DEFAULT_MAX_COOLDOWN
        if retry_after is not None and math.isfinite(retry_after) and retry_after >= 0:
            duration = min(float(retry_after), cap)
        else:
            duration = max(1.0, ref.refill_interval) if ref else 1.0
        return targets, duration

    def _register_429(
        self, targets: list[tuple[str | None, RateLimitRule, RateLimitBackend]]
    ) -> None:
        self._stats.server_429(tuple(dict.fromkeys(r.name for _, r, _ in targets)))

    def _remember_penalties(
        self, targets: list[tuple[str | None, RateLimitRule, RateLimitBackend]], until: float
    ) -> None:
        with self._pen_lock:
            now = self._clock.monotonic()
            for key, r, _ in targets:
                table = self._rule_penalties if key is None else self._penalties
                name = r.name if key is None else key
                if until > table.get(name, 0.0):
                    table[name] = until
            if (
                len(self._penalties) > _MAX_PENALTIES
            ):  # drop expired cool-downs; the table stays bounded
                self._penalties = {k: u for k, u in self._penalties.items() if u > now}

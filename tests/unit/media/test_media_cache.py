"""``MediaCache``: LRU, TTL, invalidation, statistics, thread safety, bot isolation."""

from __future__ import annotations

import hashlib
import threading

import pytest

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.media import MediaCache, MediaCacheStats
from AnarchyBots.testing.clock import FakeClock


def digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


URL_A = "https://media.example/media/a.webp"
URL_B = "https://media.example/media/b.webp"


class TestBasics:
    def test_miss_then_hit(self) -> None:
        cache = MediaCache()
        assert cache.get(digest("a")) is None
        cache.put(digest("a"), URL_A)
        assert cache.get(digest("a")) == URL_A
        assert cache.stats() == MediaCacheStats(
            size=1, hits=1, misses=1, evictions=0, expirations=0
        )

    def test_digest_is_normalised(self) -> None:
        cache = MediaCache()
        cache.put(digest("a").upper(), URL_A)
        assert cache.get(f"  {digest('a')}  ") == URL_A
        assert digest("a") in cache

    @pytest.mark.parametrize("bad", ["", "abc", "z" * 64, "a" * 63, "a" * 65])
    def test_invalid_digest_rejected(self, bad: str) -> None:
        cache = MediaCache()
        with pytest.raises(ValidationError) as info:
            cache.get(bad)
        assert info.value.field == "sha256"
        with pytest.raises(ValidationError):
            cache.put(bad, URL_A)

    @pytest.mark.parametrize("bad", ["", None, 5])
    def test_invalid_url_rejected(self, bad: object) -> None:
        with pytest.raises(ValidationError) as info:
            MediaCache().put(digest("a"), bad)  # type: ignore[arg-type]
        assert info.value.field == "url"

    def test_put_overwrites(self) -> None:
        cache = MediaCache()
        cache.put(digest("a"), URL_A)
        cache.put(digest("a"), URL_B)
        assert cache.get(digest("a")) == URL_B
        assert len(cache) == 1
        assert cache.invalidate(URL_A) == 0  # the old URL is no longer indexed

    def test_contains_handles_garbage(self) -> None:
        cache = MediaCache()
        assert 5 not in cache
        assert "nope" not in cache
        assert digest("x") not in cache

    def test_repr(self) -> None:
        assert "MediaCache(size=0" in repr(MediaCache(max_entries=3, ttl=None))

    @pytest.mark.parametrize("bad", [0, -1, True, 1.5, None])
    def test_max_entries_validated(self, bad: object) -> None:
        with pytest.raises(ValidationError):
            MediaCache(max_entries=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", [0, -1.0, True, "1", float("nan")])
    def test_ttl_validated(self, bad: object) -> None:
        with pytest.raises(ValidationError):
            MediaCache(ttl=bad)  # type: ignore[arg-type]


class TestLru:
    def test_evicts_least_recently_used(self) -> None:
        cache = MediaCache(max_entries=2)
        cache.put(digest("a"), URL_A)
        cache.put(digest("b"), URL_B)
        assert cache.get(digest("a")) == URL_A  # refresh a -> b is now the oldest
        cache.put(digest("c"), "https://media.example/media/c.webp")
        assert digest("b") not in cache
        assert digest("a") in cache
        assert cache.stats().evictions == 1

    def test_never_exceeds_bound(self) -> None:
        cache = MediaCache(max_entries=5)
        for i in range(100):
            cache.put(digest(str(i)), f"https://media.example/media/{i}.webp")
            assert len(cache) <= 5
        assert cache.stats().evictions == 95


class TestTtl:
    def test_entries_expire(self) -> None:
        clock = FakeClock()
        cache = MediaCache(ttl=10.0, clock=clock)
        cache.put(digest("a"), URL_A)
        clock.advance(9.9)
        assert cache.get(digest("a")) == URL_A
        clock.advance(0.2)
        assert cache.get(digest("a")) is None
        stats = cache.stats()
        assert (stats.expirations, stats.misses, stats.size) == (1, 1, 0)

    def test_expired_entry_not_contained(self) -> None:
        clock = FakeClock()
        cache = MediaCache(ttl=1.0, clock=clock)
        cache.put(digest("a"), URL_A)
        assert digest("a") in cache
        clock.advance(2)
        assert digest("a") not in cache

    def test_ttl_none_never_expires(self) -> None:
        clock = FakeClock()
        cache = MediaCache(ttl=None, clock=clock)
        cache.put(digest("a"), URL_A)
        clock.advance(10**9)
        assert cache.get(digest("a")) == URL_A

    def test_put_restarts_the_ttl(self) -> None:
        clock = FakeClock()
        cache = MediaCache(ttl=10.0, clock=clock)
        cache.put(digest("a"), URL_A)
        clock.advance(8)
        cache.put(digest("a"), URL_A)
        clock.advance(8)
        assert cache.get(digest("a")) == URL_A

    def test_uses_the_monotonic_clock_only(self) -> None:
        class OnlyMonotonic(FakeClock):
            def time(self) -> float:  # wall clock must not be consulted
                raise AssertionError("wall clock used")

        clock = OnlyMonotonic()
        cache = MediaCache(ttl=1.0, clock=clock)
        cache.put(digest("a"), URL_A)
        assert cache.get(digest("a")) == URL_A


class TestInvalidate:
    def test_by_digest(self) -> None:
        cache = MediaCache()
        cache.put(digest("a"), URL_A)
        assert cache.invalidate(digest("a")) == 1
        assert cache.get(digest("a")) is None
        assert cache.invalidate(digest("a")) == 0

    def test_by_url_removes_every_digest_pointing_at_it(self) -> None:
        cache = MediaCache()
        cache.put(digest("a"), URL_A)
        cache.put(digest("b"), URL_A)
        cache.put(digest("c"), URL_B)
        assert cache.invalidate(URL_A) == 2
        assert len(cache) == 1
        assert cache.get(digest("c")) == URL_B

    def test_unknown_key(self) -> None:
        assert MediaCache().invalidate("https://nope") == 0
        assert MediaCache().invalidate(digest("zz")) == 0

    def test_clear_resets_everything(self) -> None:
        cache = MediaCache()
        cache.put(digest("a"), URL_A)
        cache.get(digest("a"))
        cache.get(digest("zz"))
        cache.clear()
        assert len(cache) == 0
        assert cache.stats() == MediaCacheStats(0, 0, 0, 0, 0)
        assert cache.invalidate(URL_A) == 0  # reverse index cleared too

    def test_eviction_cleans_reverse_index(self) -> None:
        cache = MediaCache(max_entries=1)
        cache.put(digest("a"), URL_A)
        cache.put(digest("b"), URL_B)
        assert cache.invalidate(URL_A) == 0


class TestIsolationAndThreads:
    def test_instances_do_not_share_state(self) -> None:
        one, two = MediaCache(), MediaCache()
        one.put(digest("a"), URL_A)
        assert two.get(digest("a")) is None
        assert len(two) == 0

    def test_concurrent_use_stays_consistent(self) -> None:
        cache = MediaCache(max_entries=50, ttl=None)
        errors: list[BaseException] = []

        def worker(offset: int) -> None:
            try:
                for i in range(300):
                    key = digest(str((offset * 1000 + i) % 120))
                    cache.put(key, f"https://media.example/media/{i}.webp")
                    cache.get(key)
                    if i % 7 == 0:
                        cache.invalidate(key)
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        assert len(cache) <= 50
        stats = cache.stats()
        assert stats.size == len(cache)

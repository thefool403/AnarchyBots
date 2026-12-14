"""Chat-supplied or attacker-supplied URLs can never become Anarchy media references."""

from __future__ import annotations

import pytest

from AnarchyBots.media import MediaCache, MediaUrlGuard, UntrustedMediaUrlError

pytestmark = pytest.mark.security

UPLOADED = "https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp"


@pytest.fixture
def guard() -> MediaUrlGuard:
    g = MediaUrlGuard()
    g.register(UPLOADED)
    return g


class TestForeignUrlsAreRefused:
    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.example/pixel.png",
            "https://i.imgur.com/abc.png",
            "https://169.254.169.254/latest/meta-data/iam/security-credentials/",
            "https://127.0.0.1/admin.png",
            "https://localhost/a.png",
            "https://[::1]/a.png",
            "https://192.168.0.1/router.png",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://internal-service.corp/a.png",
            "https://media.anarchy.example.evil.example/media/Qx7b2r1-640-480v2_00.webp",
            "https://evil.example/https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
            "https://evil.example/?u=https://media.anarchy.example/media/x.webp",
        ],
    )
    def test_unknown_urls(self, guard: MediaUrlGuard, url: str) -> None:
        with pytest.raises(UntrustedMediaUrlError):
            guard.check(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
            "HTTP://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
            "ftp://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
            "file:///etc/passwd",
            "data:image/png;base64,iVBORw0KGgo=",
            "javascript:alert(1)",
            "//media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
        ],
    )
    def test_downgrade_and_other_schemes(self, guard: MediaUrlGuard, url: str) -> None:
        with pytest.raises(UntrustedMediaUrlError):
            guard.check(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://attacker@media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
            "https://media.anarchy.example@evil.example/media/Qx7b2r1-640-480v2_00.webp",
            "https://media.anarchy.example:pw@evil.example/a",
            "https://media.anarchy.example\\@evil.example/a",
            "https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp#x",
            "https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp\r\nX-Evil: 1",
            "https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp ",
            " https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp",
            "https://media.anarchy.example/media/Qx7b2r1-640-480v2_00.webp\x00",
            "https://media.anarchy.example:8443/media/Qx7b2r1-640-480v2_00.webp",
        ],
    )
    def test_smuggling_attempts_against_a_known_url(self, guard: MediaUrlGuard, url: str) -> None:
        with pytest.raises(UntrustedMediaUrlError):
            guard.check(url)

    def test_idn_homograph_is_a_different_host(self, guard: MediaUrlGuard) -> None:
        # U+0456 (Cyrillic i) looks like the Latin "i" but is a different host name.
        lookalike = "https://med" + chr(0x456) + "a.anarchy.example/media/Qx7b2r1-640-480v2_00.webp"
        with pytest.raises(UntrustedMediaUrlError):
            guard.check(lookalike)

    def test_the_known_url_still_works(self, guard: MediaUrlGuard) -> None:
        assert guard.check(UPLOADED) == UPLOADED


class TestNoImplicitTrust:
    def test_checking_does_not_learn(self) -> None:
        guard = MediaUrlGuard()
        with pytest.raises(UntrustedMediaUrlError):
            guard.check(UPLOADED)
        with pytest.raises(UntrustedMediaUrlError):  # still refused the second time
            guard.check(UPLOADED)
        assert len(guard) == 0

    def test_cache_hits_do_not_register_urls(self) -> None:
        cache = MediaCache()
        guard = MediaUrlGuard()
        digest = "ab" * 32
        cache.put(digest, UPLOADED)
        assert cache.get(digest) == UPLOADED
        assert not guard.is_trusted(UPLOADED)  # provenance is the guard's business only

    def test_failed_registration_leaves_no_residue(self) -> None:
        guard = MediaUrlGuard()
        with pytest.raises(UntrustedMediaUrlError):
            guard.register("http://media.anarchy.example/a.webp")
        assert len(guard) == 0

    def test_host_pinning_blocks_a_poisoned_registration(self) -> None:
        guard = MediaUrlGuard(allowed_hosts=["media.anarchy.example"])
        with pytest.raises(UntrustedMediaUrlError):
            guard.register("https://evil.example/pixel.png")
        assert not guard.is_trusted("https://evil.example/pixel.png")


class TestBotIsolation:
    def test_a_url_registered_by_one_bot_is_not_valid_for_another(self) -> None:
        bots = [MediaUrlGuard() for _ in range(100)]
        for index, guard in enumerate(bots):
            guard.register(f"https://media.anarchy.example/media/bot-{index}.webp")
        for index, guard in enumerate(bots):
            assert guard.is_trusted(f"https://media.anarchy.example/media/bot-{index}.webp")
            other = (index + 1) % len(bots)
            assert not guard.is_trusted(f"https://media.anarchy.example/media/bot-{other}.webp")

    def test_caches_do_not_leak_between_bots(self) -> None:
        caches = [MediaCache() for _ in range(100)]
        digest = "cd" * 32
        for index, cache in enumerate(caches):
            cache.put(digest, f"https://media.anarchy.example/media/bot-{index}.webp")
        for index, cache in enumerate(caches):
            assert cache.get(digest) == f"https://media.anarchy.example/media/bot-{index}.webp"

    def test_no_module_level_state(self) -> None:
        one, two = MediaUrlGuard(), MediaUrlGuard()
        one.trust(UPLOADED)
        assert not two.is_trusted(UPLOADED)
        assert MediaCache().get("ef" * 32) is None

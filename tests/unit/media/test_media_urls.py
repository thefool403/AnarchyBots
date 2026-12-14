"""``MediaUrlGuard`` / ``canonical_media_url``: only URLs of known provenance may be sent."""

from __future__ import annotations

import pytest

from AnarchyBots.exceptions import MediaError, ValidationError
from AnarchyBots.media import MediaUrlGuard, UntrustedMediaUrlError, canonical_media_url

GOOD = "https://cdn.anarchy.example/media/Qx7b2r1-640-480v2_00.webp"


class TestCanonical:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (GOOD, GOOD),
            (
                "HTTPS://CDN.Anarchy.Example/media/x.webp",
                "https://cdn.anarchy.example/media/x.webp",
            ),
            ("https://h.example:443/a", "https://h.example/a"),
            ("https://h.example:8443/a", "https://h.example:8443/a"),
            ("https://h.example/a?v=2&k=%20", "https://h.example/a?v=2&k=%20"),
            ("https://h.example", "https://h.example"),
            ("https://[2001:db8::1]/a", "https://[2001:db8::1]/a"),
            ("https://[2001:db8::1]:8443/a", "https://[2001:db8::1]:8443/a"),
        ],
    )
    def test_valid_forms(self, raw: str, expected: str) -> None:
        assert canonical_media_url(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "http://cdn.example/a.webp",
            "ftp://cdn.example/a.webp",
            "file:///etc/passwd",
            "data:image/png;base64,AAAA",
            "javascript:alert(1)",
            "//cdn.example/a.webp",
            "cdn.example/a.webp",
            "/media/a.webp",
            "https://",
            "https:///a.webp",
            "https://user@cdn.example/a",
            "https://user:pass@cdn.example/a",
            "https://cdn.example@evil.example/a",
            "https://cdn.example/a#frag",
            "https://cdn.example/a b",
            "https://cdn.example/a\tb",
            "https://cdn.example/a\r\nHost: evil",
            "https://cdn.example/a\x00",
            "https://cdn.example/a\x7f",
            "https://cdn.example\\@evil.example/a",
            "https://cdn.example:99999/a",
            "https://cdn.example:abc/a",
            "https://[::1/a",
        ],
    )
    def test_invalid_forms_rejected(self, raw: str) -> None:
        with pytest.raises(UntrustedMediaUrlError):
            canonical_media_url(raw)

    @pytest.mark.parametrize("junk", [None, 5, b"https://cdn.example/a", ["x"]])
    def test_non_strings_rejected(self, junk: object) -> None:
        with pytest.raises(UntrustedMediaUrlError):
            canonical_media_url(junk)  # type: ignore[arg-type]

    def test_length_cap(self) -> None:
        long = "https://cdn.example/" + "a" * 3000
        with pytest.raises(UntrustedMediaUrlError, match="longer than"):
            canonical_media_url(long)
        assert canonical_media_url(long, max_length=4000).endswith("a" * 3000)

    def test_errors_are_media_errors(self) -> None:
        with pytest.raises(MediaError):
            canonical_media_url("http://x")


class TestGuard:
    def test_unknown_url_is_refused(self) -> None:
        guard = MediaUrlGuard()
        with pytest.raises(UntrustedMediaUrlError, match=r"media\.upload"):
            guard.check(GOOD)
        assert guard.is_trusted(GOOD) is False

    def test_registered_url_is_accepted_and_returned_unchanged(self) -> None:
        guard = MediaUrlGuard()
        assert guard.register(GOOD) == GOOD
        assert guard.check(GOOD) == GOOD
        assert guard.is_trusted(GOOD)

    def test_matching_is_canonical_for_host_and_port_only(self) -> None:
        guard = MediaUrlGuard()
        guard.register("https://CDN.Example:443/media/a.webp")
        assert guard.is_trusted("https://cdn.example/media/a.webp")
        # paths and queries are compared exactly
        assert not guard.is_trusted("https://cdn.example/media/A.webp")
        assert not guard.is_trusted("https://cdn.example/media/a.webp?x=1")
        assert not guard.is_trusted("https://cdn.example/media/a.webp/")

    def test_registering_one_url_does_not_trust_a_neighbour(self) -> None:
        guard = MediaUrlGuard()
        guard.register(GOOD)
        assert not guard.is_trusted("https://cdn.anarchy.example/media/other.webp")
        assert not guard.is_trusted("https://evil.example/media/Qx7b2r1-640-480v2_00.webp")

    def test_trust_is_explicit_opt_in(self) -> None:
        guard = MediaUrlGuard()
        guard.trust(GOOD)
        assert guard.check(GOOD) == GOOD

    def test_register_and_trust_validate(self) -> None:
        guard = MediaUrlGuard()
        for method in (guard.register, guard.trust):
            with pytest.raises(UntrustedMediaUrlError):
                method("http://cdn.example/a")
            with pytest.raises(UntrustedMediaUrlError):
                method("https://u:p@cdn.example/a")
        assert len(guard) == 0

    def test_check_validates_before_lookup(self) -> None:
        guard = MediaUrlGuard()
        with pytest.raises(UntrustedMediaUrlError, match="https"):
            guard.check("http://cdn.example/a")

    def test_forget(self) -> None:
        guard = MediaUrlGuard()
        guard.register(GOOD)
        assert guard.forget(GOOD) is True
        assert guard.forget(GOOD) is False
        assert not guard.is_trusted(GOOD)
        assert guard.forget("not a url") is False

    def test_forget_removes_trusted_too(self) -> None:
        guard = MediaUrlGuard()
        guard.trust(GOOD)
        assert guard.forget(GOOD) is True
        assert not guard.is_trusted(GOOD)

    def test_clear(self) -> None:
        guard = MediaUrlGuard()
        guard.register(GOOD)
        guard.trust("https://cdn.example/other")
        assert len(guard) == 2
        guard.clear()
        assert len(guard) == 0
        assert not guard.is_trusted(GOOD)

    def test_registered_set_is_bounded_oldest_first(self) -> None:
        guard = MediaUrlGuard(max_registered=3)
        urls = [f"https://cdn.example/media/{i}.webp" for i in range(5)]
        for url in urls:
            guard.register(url)
        assert len(guard) == 3
        assert not guard.is_trusted(urls[0])
        assert not guard.is_trusted(urls[1])
        assert all(guard.is_trusted(url) for url in urls[2:])

    def test_reregistering_refreshes_recency(self) -> None:
        guard = MediaUrlGuard(max_registered=2)
        guard.register("https://cdn.example/a")
        guard.register("https://cdn.example/b")
        guard.register("https://cdn.example/a")  # a is now the newest
        guard.register("https://cdn.example/c")
        assert guard.is_trusted("https://cdn.example/a")
        assert not guard.is_trusted("https://cdn.example/b")

    def test_trusted_urls_survive_registered_eviction(self) -> None:
        guard = MediaUrlGuard(max_registered=1)
        guard.trust("https://cdn.example/keep")
        for i in range(10):
            guard.register(f"https://cdn.example/{i}")
        assert guard.is_trusted("https://cdn.example/keep")

    def test_host_allow_list(self) -> None:
        guard = MediaUrlGuard(allowed_hosts=["CDN.Anarchy.Example"])
        assert guard.register(GOOD) == GOOD
        with pytest.raises(UntrustedMediaUrlError, match="allowed host"):
            guard.register("https://other.example/media/a.webp")
        with pytest.raises(UntrustedMediaUrlError, match="allowed host"):
            guard.trust("https://other.example/media/a.webp")
        with pytest.raises(UntrustedMediaUrlError, match="allowed host"):
            guard.check("https://other.example/media/a.webp")

    def test_empty_allow_list_rejects_everything(self) -> None:
        guard = MediaUrlGuard(allowed_hosts=[])
        with pytest.raises(UntrustedMediaUrlError):
            guard.register(GOOD)

    def test_guards_are_isolated(self) -> None:
        one, two = MediaUrlGuard(), MediaUrlGuard()
        one.register(GOOD)
        assert one.is_trusted(GOOD)
        assert not two.is_trusted(GOOD)

    def test_custom_max_url_length(self) -> None:
        guard = MediaUrlGuard(max_url_length=30)
        with pytest.raises(UntrustedMediaUrlError, match="longer than 30"):
            guard.register(GOOD)

    @pytest.mark.parametrize("bad", [0, -5, True, 1.5, None])
    def test_constructor_validation(self, bad: object) -> None:
        with pytest.raises(ValidationError):
            MediaUrlGuard(max_registered=bad)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            MediaUrlGuard(max_url_length=bad)  # type: ignore[arg-type]

    def test_repr_does_not_list_urls(self) -> None:
        guard = MediaUrlGuard()
        guard.register(GOOD)
        assert GOOD not in repr(guard)
        assert "known=1" in repr(guard)

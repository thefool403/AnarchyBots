"""Bot-token authentication primitives.

The official scheme is a single header, ``Authorization: Bot <token>``. This module owns everything
about
*holding* a token safely; it never performs I/O and never reads the environment implicitly:

* :class:`SecretToken` - an immutable token wrapper whose ``repr``/``str``/``format`` never show
  the secret,
  that refuses pickling, compares in constant time and hashes without leaking content.
* :func:`validate_token` - local validation (rejects empty, over-long, whitespace and control
  characters, which
  also closes header-injection via ``\\r\\n``). The ``anb_`` prefix is **not** enforced because the
  upstream docs
  do not promise a token format; :func:`looks_like_bot_token` is advisory.
* :class:`CredentialProvider` and three implementations (:class:`StaticCredentialProvider`,
  :class:`EnvCredentialProvider` - opt-in, :class:`CallableCredentialProvider`).
* :func:`authorization_header` - the one place the header value is built. Never log its result.

There is deliberately no token-generation helper: tokens are created by the Anarchy app/portal only.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import os
import re
import secrets as _secrets
from typing import TYPE_CHECKING, Any, Final, NoReturn, Protocol, final, runtime_checkable

from pydantic import GetCoreSchemaHandler, SecretStr
from pydantic_core import core_schema

from AnarchyBots.exceptions import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = [
    "CallableCredentialProvider",
    "CredentialProvider",
    "EnvCredentialProvider",
    "SecretStr",
    "SecretToken",
    "StaticCredentialProvider",
    "authorization_header",
    "looks_like_bot_token",
    "resolve_credentials",
    "validate_token",
]

MAX_TOKEN_LENGTH: Final = 512
DEFAULT_TOKEN_ENV_VAR: Final = "ANARCHY_BOT_TOKEN"  # noqa: S105 - an env-var *name*, not a secret

_TOKEN_RE: Final = re.compile(r"[\x21-\x7e]{1,512}")
_BOT_TOKEN_SHAPE_RE: Final = re.compile(r"anb_[A-Za-z0-9_\-]{8,}")
# Immutable per-process key: makes hash() useless for offline guessing of a token.
_PROCESS_HASH_KEY: Final = _secrets.token_bytes(32)


def _check_token_text(value: str) -> None:
    """Raise :class:`ConfigurationError` (never echoing ``value``) if ``value`` is not a plausible
    token."""
    if not value:
        raise ConfigurationError("the bot token is empty")
    if len(value) > MAX_TOKEN_LENGTH:
        raise ConfigurationError(f"the bot token is longer than {MAX_TOKEN_LENGTH} characters")
    if _TOKEN_RE.fullmatch(value) is None:
        raise ConfigurationError(
            "the bot token must be printable ASCII without whitespace or control characters "
            "(a trailing newline copied from a file is the usual cause)"
        )


class _MaskedStr(str):
    """A ``str`` whose ``repr`` is masked (``'***'``); everything else behaves like the plain text.

    ``SecretToken.reveal()`` and :func:`authorization_header` return this so the live secret stays out
    of anything that renders ``repr`` - locals-capturing tracebacks (``rich``, ``capture_locals``),
    debuggers, ``pprint``, f-string ``!r`` and the ``repr`` of a headers dict. Equality, hashing,
    ``encode`` and ``in`` use the real characters, so ``httpx`` still puts the exact bytes on the wire.
    Slicing/concatenation returns a plain ``str`` (code that does that has made its own copy). Copying
    returns the same object; pickling is refused, like :class:`SecretToken`.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "'***'"

    def __copy__(self) -> _MaskedStr:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _MaskedStr:
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError("secret strings cannot be pickled")

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError("secret strings cannot be pickled")


@final
class SecretToken:
    """An immutable bot token that never reveals itself by accident.

    >>> token = SecretToken("anb_test_0123456789")
    >>> repr(token), str(token), f"{token}"
    ("SecretToken('anb_…***')", "SecretToken('anb_…***')", "SecretToken('anb_…***')")
    >>> token.reveal()
    'anb_test_0123456789'

    Call :meth:`reveal` only at the moment the header is built. ``copy.copy``/``deepcopy`` return
    the same
    immutable object; pickling raises :class:`TypeError` so tokens cannot end up in caches or
    queues.
    """

    __slots__ = ("_digest", "_value")

    _value: str
    _digest: bytes

    def __init__(self, value: str | SecretToken) -> None:
        raw = value._value if isinstance(value, SecretToken) else value
        if not isinstance(raw, str):  # pyright: ignore[reportUnnecessaryIsInstance] - untyped callers
            raise ConfigurationError(f"the bot token must be a string, not {type(raw).__name__}")
        _check_token_text(raw)
        object.__setattr__(self, "_value", raw)
        object.__setattr__(
            self, "_digest", hmac.new(_PROCESS_HASH_KEY, raw.encode("ascii"), "sha256").digest()
        )

    # -- access
    # ---------------------------------------------------------------------------------------------

    def reveal(self) -> str:
        """Return the raw token. Use only to build the ``Authorization`` header.

        The result is an ordinary ``str`` for every purpose except ``repr``, which is masked (see
        :class:`_MaskedStr`)."""
        return _MaskedStr(self._value)

    @property
    def fingerprint(self) -> str:
        """Short, non-reversible identifier (8 hex chars of SHA-256) for correlating log lines."""
        return hashlib.sha256(self._value.encode("ascii")).hexdigest()[:8]

    @property
    def stable_key(self) -> str:
        """Longer (16 hex chars = 64 bits) non-reversible identifier used to namespace shared
        rate-limit buckets before the bot id is known; collision-safe across many tokens."""
        return hashlib.sha256(self._value.encode("ascii")).hexdigest()[:16]

    # -- safe presentation
    # ----------------------------------------------------------------------------------

    def __repr__(self) -> str:
        # Only the documented public prefix is ever shown, never any secret character.
        return "SecretToken('anb_…***')" if self._value.startswith("anb_") else "SecretToken('***')"

    __str__ = __repr__

    def __format__(self, format_spec: str) -> str:
        return format(repr(self), format_spec)

    # -- identity
    # -------------------------------------------------------------------------------------------

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SecretToken):
            return NotImplemented
        return hmac.compare_digest(self._value.encode("ascii"), other._value.encode("ascii"))

    def __hash__(self) -> int:
        return hash(self._digest)

    # -- immutability / copy / pickle
    # -----------------------------------------------------------------------

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("SecretToken is immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("SecretToken is immutable")

    def __copy__(self) -> SecretToken:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> SecretToken:
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError(
            "SecretToken cannot be pickled; pass the token to the new process another way"
        )

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError(
            "SecretToken cannot be pickled; pass the token to the new process another way"
        )

    # -- pydantic
    # -------------------------------------------------------------------------------------------

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        def _validate(value: Any) -> SecretToken:
            return value if isinstance(value, SecretToken) else cls(value)

        return core_schema.no_info_plain_validator_function(
            _validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                repr, return_schema=core_schema.str_schema()
            ),
        )


def validate_token(token: str | SecretToken) -> SecretToken:
    """Validate ``token`` locally and return it as a :class:`SecretToken`.

    Raises :class:`~AnarchyBots.exceptions.ConfigurationError` (whose message never contains the
    token) for an
    empty value, more than 512 characters, or any character outside printable ASCII ``0x21-0x7E``
    (whitespace, ``\\r``/``\\n`` and other control characters are rejected, which prevents header
    injection).
    """
    return token if isinstance(token, SecretToken) else SecretToken(token)


def looks_like_bot_token(token: object) -> bool:
    """Advisory check that ``token`` has the documented ``anb_…`` shape. Never raises; not used for
    enforcement."""
    raw = token.reveal() if isinstance(token, SecretToken) else token
    return isinstance(raw, str) and _BOT_TOKEN_SHAPE_RE.fullmatch(raw) is not None


def authorization_header(token: str | SecretToken) -> str:
    """Return the value of the ``Authorization`` header: ``"Bot <token>"``. The result is a secret;
    do not log it."""
    return _MaskedStr(f"Bot {validate_token(token).reveal()}")


# --------------------------------------------------------------------------- providers


@runtime_checkable
class CredentialProvider(Protocol):
    """Supplies the bot token for each request.

    Implementations must be cheap and non-blocking (no network I/O): they are called on the hot
    path, possibly
    from an event loop. To rotate a token from a secrets manager, fetch it elsewhere and call
    ``client.replace_token(...)``.
    """

    def get_token(self) -> SecretToken: ...


class StaticCredentialProvider:
    """A fixed token (validated once, at construction). The usual provider for
    ``AnarchyClient(token=...)``."""

    __slots__ = ("_token",)

    def __init__(self, token: str | SecretToken) -> None:
        self._token = validate_token(token)

    def get_token(self) -> SecretToken:
        return self._token

    def __repr__(self) -> str:
        return f"StaticCredentialProvider(token={self._token!r})"


class EnvCredentialProvider:
    """Reads the token from an environment variable **on every call** (so external rotation is
    honoured).

    This is opt-in: nothing in the SDK instantiates it for you. Surrounding whitespace in the value
    (a trailing
    ``\\r\\n`` from an env file) is stripped; whitespace *inside* the token is still rejected.
    """

    __slots__ = ("_environ", "_var")

    def __init__(
        self, var: str = DEFAULT_TOKEN_ENV_VAR, environ: Mapping[str, str] | None = None
    ) -> None:
        if not var or "=" in var or "\x00" in var:
            raise ConfigurationError("the environment variable name is invalid")
        self._var = var
        self._environ = environ

    @property
    def var(self) -> str:
        """Name of the environment variable that is read."""
        return self._var

    def get_token(self) -> SecretToken:
        env = os.environ if self._environ is None else self._environ
        raw = env.get(self._var)
        if raw is None or not raw.strip():
            raise ConfigurationError(f"environment variable {self._var} is not set or empty")
        return SecretToken(raw.strip())

    def __repr__(self) -> str:
        return f"EnvCredentialProvider(var={self._var!r})"


class CallableCredentialProvider:
    """Calls ``fn()`` for each token lookup. ``fn`` must be a plain (synchronous, non-blocking)
    callable."""

    __slots__ = ("_fn",)

    def __init__(self, fn: Callable[[], str | SecretToken]) -> None:
        if not callable(fn):
            raise ConfigurationError("CallableCredentialProvider needs a callable")
        self._fn = fn

    def get_token(self) -> SecretToken:
        try:
            result: Any = self._fn()
        except Exception as exc:
            raise ConfigurationError(
                f"the credential callable raised {type(exc).__name__}"
            ) from exc
        if inspect.iscoroutine(result):
            result.close()  # avoid "coroutine was never awaited"
            raise ConfigurationError(
                "the credential callable returned a coroutine; async lookups are not supported - "
                "resolve the token first and call client.replace_token()"
            )
        if not isinstance(result, (str, SecretToken)):
            raise ConfigurationError(
                f"the credential callable must return a token, not {type(result).__name__}"
            )
        return validate_token(result)

    def __repr__(self) -> str:
        return "CallableCredentialProvider(fn=<callable>)"


def resolve_credentials(
    token: str | SecretToken | None = None,
    credentials: CredentialProvider | None = None,
) -> CredentialProvider:
    """Turn the ``token=`` / ``credentials=`` constructor arguments into exactly one provider.

    Exactly one of the two must be given (never both, never neither) and **no environment lookup
    happens**.
    A fresh :class:`StaticCredentialProvider` is built for every call, so two clients never
    silently share
    credential state.
    """
    if token is not None and credentials is not None:
        raise ConfigurationError("pass either token= or credentials=, not both")
    if credentials is not None:
        if not isinstance(credentials, CredentialProvider):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("credentials= must provide a get_token() method")
        return credentials
    if token is None:
        raise ConfigurationError(
            "no credentials: pass token=... or credentials=... "
            "(the SDK never reads the token from the environment unless you pass an "
            "EnvCredentialProvider)"
        )
    return StaticCredentialProvider(token)

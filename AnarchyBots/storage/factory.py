"""Build a :class:`Storage` from :class:`AnarchyBots.config.StorageConfig`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage.bundle import (
    DEFAULT_DEDUP_CAPACITY,
    DEFAULT_DEDUP_TTL,
    DEFAULT_QUEUE_MAX_ITEMS,
    DEFAULT_QUEUE_PAYLOAD_BYTES,
    DEFAULT_QUEUE_RETENTION,
    Storage,
)

if TYPE_CHECKING:
    from AnarchyBots.config import StorageConfig
    from AnarchyBots.utils.clock import Clock

__all__ = ["create_storage"]


def create_storage(
    config: StorageConfig | None = None,
    *,
    clock: Clock | None = None,
    dedup_ttl: float = DEFAULT_DEDUP_TTL,
    dedup_capacity: int = DEFAULT_DEDUP_CAPACITY,
    queue_max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
    queue_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
    queue_retention: float = DEFAULT_QUEUE_RETENTION,
    redis_client: Any = None,
    redis_async_client: Any = None,
) -> Storage:
    """Create the storage selected by ``config.backend`` (default: in-memory).

    ``dedup_ttl`` / ``dedup_capacity`` normally come from ``EventConfig`` (``dedup_ttl``,
    ``dedup_capacity``). ``redis_client`` / ``redis_async_client`` let an application reuse its
    own connections instead of ``config.redis_url`` (they are not closed by the storage).
    """
    from AnarchyBots.config import StorageConfig

    cfg = config or StorageConfig()
    common: dict[str, Any] = {
        "clock": clock,
        "dedup_ttl": dedup_ttl,
        "dedup_capacity": dedup_capacity,
        "queue_max_items": queue_max_items,
        "queue_payload_bytes": queue_payload_bytes,
        "queue_retention": queue_retention,
    }
    if cfg.backend == "memory":
        from AnarchyBots.storage.memory import MemoryStorage

        return MemoryStorage(**common)
    if cfg.backend == "sqlite":
        from AnarchyBots.storage.sqlite import SqliteStorage

        if cfg.sqlite_path is None:  # pragma: no cover - StorageConfig validates this
            raise ConfigurationError("sqlite backend requires sqlite_path")
        return SqliteStorage(cfg.sqlite_path, namespace=cfg.namespace_prefix, **common)
    if cfg.backend == "redis":
        from AnarchyBots.storage.redis import RedisStorage

        return RedisStorage(
            cfg.redis_url,
            client=redis_client,
            async_client=redis_async_client,
            namespace=cfg.namespace_prefix,
            **common,
        )
    raise ConfigurationError(f"unknown storage backend: {cfg.backend!r}")  # pragma: no cover

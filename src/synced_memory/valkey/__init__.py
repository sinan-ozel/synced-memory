"""Valkey-specific Memory classes with Valkey-fluent defaults."""

from synced_memory.common import (
    MemoryBase,
    PrefixedMemoryBase,
)
from synced_memory.common import SyncedDict as SyncedDict
from synced_memory.common import SyncedList as SyncedList
from synced_memory.common import wrap_sync as wrap_sync


class Memory(MemoryBase):
    """A synchronized key-value store backed by Valkey.

    See MemoryBase for full documentation.
    """

    def __init__(
        self,
        valkey_hostname: str = "valkey",
        valkey_port: int = 6379,
        db_prefix: str = "memory:",
        redis_prefix: str | None = None,
        valkey_prefix: str | None = None,
        **options,
    ):
        effective = redis_prefix or valkey_prefix or db_prefix
        super().__init__(
            backend_hostname=valkey_hostname,
            backend_port=valkey_port,
            backend_prefix=effective,
            **options,
        )


class PrefixedMemory(PrefixedMemoryBase):
    """Prefixed memory backed by Valkey.

    Namespaces all keys by the given prefix scope.
    """

    def __init__(
        self,
        prefix: str,
        valkey_hostname: str = "valkey",
        valkey_port: int = 6379,
        db_prefix: str = "memory:",
        redis_prefix: str | None = None,
        valkey_prefix: str | None = None,
        **options,
    ):
        effective = redis_prefix or valkey_prefix or db_prefix
        super().__init__(
            prefix=prefix,
            backend_hostname=valkey_hostname,
            backend_port=valkey_port,
            backend_prefix=effective,
            **options,
        )

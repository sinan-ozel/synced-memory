import json
import os
import threading
import time
from typing import Any, Iterator

_MISSING = object()
_GLOB_ESCAPES = str.maketrans({c: "\\" + c for c in "*?[]\\"})


def _escape_glob(text: str) -> str:
    """Escape Redis glob characters so a prefix is matched literally."""
    return text.translate(_GLOB_ESCAPES)


def _env_flag(name: str, default: bool) -> bool:
    """Read a boolean environment variable (1/true/yes/on)."""
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _plain(obj: Any) -> Any:
    """Return a plain Python copy of a value, without synced wrappers."""
    if isinstance(obj, SyncedList):
        return obj.aslist()
    if isinstance(obj, SyncedDict):
        return obj.asdict()
    return obj


class SyncedList(list):
    """A list that writes the whole top-level value back after each change.

    Behaves like a normal list. The input iterable is never modified.
    """

    def __init__(self, iterable, parent, topmost_key: str):
        super().__init__()
        self._parent = parent
        self._topmost_key = topmost_key
        wrapped = [
            wrap_sync(item, self, f"{topmost_key}[{i}]")
            for i, item in enumerate(iterable)
        ]
        list.extend(self, wrapped)

    def _adopt(self):
        """Wrap any plain dict or list that entered through a bulk operation,
        so edits nested inside it are synced too."""
        for i, item in enumerate(self):
            if isinstance(item, (SyncedDict, SyncedList)):
                if item._parent is self:
                    continue
            elif not isinstance(item, (dict, list)):
                continue
            list.__setitem__(
                self,
                i,
                wrap_sync(item, self, f"{self._topmost_key}[{i}]"),
            )

    def append(self, item):
        super().append(
            wrap_sync(item, self, f"{self._topmost_key}[{len(self)}]")
        )
        self._parent.sync(self._topmost_key)

    def extend(self, iterable):
        super().extend(iterable)
        self._adopt()
        self._parent.sync(self._topmost_key)

    def insert(self, index, item):
        super().insert(
            index,
            wrap_sync(item, self, f"{self._topmost_key}[{index}]"),
        )
        self._parent.sync(self._topmost_key)

    def remove(self, item):
        super().remove(item)
        self._parent.sync(self._topmost_key)

    def pop(self, index=-1):
        item = super().pop(index)
        self._parent.sync(self._topmost_key)
        return item

    def __setitem__(self, key, value):
        if isinstance(key, slice):
            super().__setitem__(key, value)
            self._adopt()
        else:
            super().__setitem__(
                key,
                wrap_sync(value, self, f"{self._topmost_key}[{key}]"),
            )
        self._parent.sync(self._topmost_key)

    def __delitem__(self, key):
        super().__delitem__(key)
        self._parent.sync(self._topmost_key)

    def clear(self):
        super().clear()
        self._parent.sync(self._topmost_key)

    def sort(self, *args, **kwargs):
        super().sort(*args, **kwargs)
        self._parent.sync(self._topmost_key)

    def reverse(self):
        super().reverse()
        self._parent.sync(self._topmost_key)

    def __iadd__(self, other):
        super().__iadd__(other)
        self._adopt()
        self._parent.sync(self._topmost_key)
        return self

    def __imul__(self, n):
        super().__imul__(n)
        self._parent.sync(self._topmost_key)
        return self

    def sync(self, name: str):
        self._parent.sync(self._topmost_key)

    def aslist(self):
        """Return a plain Python list, recursively converting nested
        SyncedList/SyncedDict objects."""
        return [_plain(item) for item in self]


class SyncedDict(dict):
    """A dict that writes the whole top-level value back after each change.

    Behaves like a normal dict. The input mapping is never modified.
    """

    def __init__(self, mapping, parent, topmost_key: str):
        super().__init__()
        self._parent = parent
        self._topmost_key = topmost_key
        wrapped = {
            k: wrap_sync(v, self, topmost_key) for k, v in dict(mapping).items()
        }
        dict.update(self, wrapped)

    def _adopt(self):
        """Wrap any plain dict or list that entered through a bulk operation,
        so edits nested inside it are synced too."""
        for k, v in list(self.items()):
            if isinstance(v, (SyncedDict, SyncedList)):
                if v._parent is self:
                    continue
            elif not isinstance(v, (dict, list)):
                continue
            dict.__setitem__(self, k, wrap_sync(v, self, self._topmost_key))

    def __setitem__(self, k, v):
        super().__setitem__(k, wrap_sync(v, self, self._topmost_key))
        self._parent.sync(self._topmost_key)

    def __delitem__(self, k):
        super().__delitem__(k)
        self._parent.sync(self._topmost_key)

    def clear(self):
        super().clear()
        self._parent.sync(self._topmost_key)

    def setdefault(self, key, default=None):
        if key in self:
            return self[key]
        self[key] = default
        return self[key]

    def popitem(self):
        item = super().popitem()
        self._parent.sync(self._topmost_key)
        return item

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._adopt()
        self._parent.sync(self._topmost_key)

    def pop(self, key, *args):
        item = super().pop(key, *args)
        self._parent.sync(self._topmost_key)
        return item

    def __ior__(self, other):
        super().__ior__(other)
        self._adopt()
        self._parent.sync(self._topmost_key)
        return self

    def sync(self, name: str):
        self._parent.sync(self._topmost_key)

    def asdict(self):
        """Return a plain Python dict, recursively converting nested
        SyncedList/SyncedDict objects."""
        return {key: _plain(value) for key, value in self.items()}


def wrap_sync(obj: list | dict, parent, topmost_key: str):
    """Wrap an object to synchronize its attributes with the backend."""
    if isinstance(obj, dict):
        return SyncedDict(obj, parent, topmost_key)
    elif isinstance(obj, list):
        return SyncedList(obj, parent, topmost_key)
    return obj


class MemoryBase:
    """A synchronized key-value store backed by a Redis-compatible server.

    Values are used like attributes (``mem.answer = 42``) or like dictionary
    items (``mem["answer"] = 42``). Lists and dicts behave like normal lists
    and dicts, and every change is written back. If the backend is
    unavailable, values are cached locally and queued for syncing when it
    comes back online.

    Dictionary-style access works for every name, including names that start
    with an underscore or collide with a method name of this class. It also
    supports ``name in mem``, ``del mem[name]``, ``len(mem)`` and iteration
    over the names. ``setdefault`` and ``pop`` are atomic across processes.

    Environment Variables:
    ----------------------
    Each overrides the matching constructor argument.

    - REDIS_HOST:      Hostname of the backend server
    - REDIS_PORT:      Port of the backend server
    - REDIS_PASSWORD:  Password (also used as the ACL password)
    - REDIS_USERNAME:  ACL username
    - REDIS_DB:        Database number
    - REDIS_SSL:       "true" to connect with TLS
    - REDIS_PREFIX:    Key prefix (default: "memory:")

    Parameters:
    -----------
    ttl : float | None
        Seconds after which a value expires, counted from its last write.
        None (default) keeps values until they are deleted. Use ``expire()``
        to set it for a single name.
    preload : bool
        Load every existing value into the local cache at start (default).
        Set it to False for large stores that are read by name.

    Attributes:
    -----------
    _timeout : float
        Timeout for backend operations in seconds (default: 0.5).
    _queue : list
        Queue of (key, payload) tuples to be synced when backend is
        available. It holds at most one entry per key: the latest write.
    _attributes : dict
        Local cache of attributes.
    """

    def __init__(
        self,
        backend_hostname: str = "redis",
        backend_port: int = 6379,
        backend_prefix: str = "memory:",
        *,
        password: str | None = None,
        username: str | None = None,
        db: int = 0,
        ssl: bool = False,
        ttl: float | None = None,
        preload: bool = True,
    ):
        """Initialize the MemoryBase instance and flush any queued updates."""
        self._host = os.environ.get("REDIS_HOST", backend_hostname)
        self._port = int(os.environ.get("REDIS_PORT", backend_port))
        self._password = os.environ.get("REDIS_PASSWORD", password)
        self._username = os.environ.get("REDIS_USERNAME", username)
        self._db = int(os.environ.get("REDIS_DB", db))
        self._ssl = _env_flag("REDIS_SSL", ssl)
        self._prefix = os.environ.get("REDIS_PREFIX", backend_prefix)
        self._timeout = 0.5  # Seconds
        self._ttl = ttl
        self._ttls = {}

        self._lock = threading.RLock()
        self._client = None
        self._queue = []
        self._attributes = {}
        self._last_modified = {}

        self._stop_event = threading.Event()
        self._wakeup = threading.Event()
        self._thread = None

        self._redis_available = False
        self._is_connected_to_redis_at_least_once = False

        self.start_background_flush()
        if preload:
            self._load_from_redis()
        else:
            self._check_connection()

    def __enter__(self):
        """Enter the runtime context related to this object."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Flush any remaining queue then stop the background thread."""
        if self._queue:
            while True:
                try:
                    self._flush_queue()
                    break
                except Exception:
                    if not self._is_connected_to_redis_at_least_once:
                        break
                    time.sleep(1)

        self.stop_background_flush()

    def close(self):
        """Stop the background thread and release the connection."""
        self.stop_background_flush()
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _connect(self):
        """Return the shared backend client, creating it on first use.

        Returns:
            redis.Redis: A client if connection works; raises on failure.
        """
        client = self._client
        if client is None:
            import redis

            client = redis.Redis(
                host=self._host,
                port=self._port,
                db=self._db,
                username=self._username,
                password=self._password,
                ssl=self._ssl,
                socket_connect_timeout=self._timeout,
                socket_timeout=self._timeout,
            )
            client.ping()
            self._client = client
        return client

    def _mark_down(self):
        """Record that the backend is unreachable; reconnect later."""
        self._redis_available = False
        self._client = None

    def _check_connection(self):
        try:
            self._connect()
            self._redis_available = True
            self._is_connected_to_redis_at_least_once = True
        except Exception:
            self._mark_down()

    def _key(self, name):
        """Generate backend key with prefix."""
        return f"{self._prefix}{name}"

    def _px(self, name):
        """Return the expiry for a name in milliseconds, or None."""
        ttl = self._ttls[name] if name in self._ttls else self._ttl
        if ttl is None:
            return None
        return max(1, int(ttl * 1000))

    def _redis_set(self, client, name, payload, nx=False):
        return client.set(
            self._key(name),
            json.dumps(payload),
            px=self._px(name),
            nx=nx,
        )

    # ------------------------------------------------------------------
    # Offline queue
    # ------------------------------------------------------------------

    def _enqueue(self, name, payload):
        """Queue a write; an older queued write of the same name is replaced,
        so the queue never outgrows the number of names."""
        with self._lock:
            self._queue[:] = [q for q in self._queue if q[0] != name]
            self._queue.append((name, payload))
        self._wakeup.set()

    def _unqueue(self, name):
        with self._lock:
            self._queue[:] = [q for q in self._queue if q[0] != name]

    def _pending_value(self, name):
        """Return True if a not-yet-flushed write of a value exists."""
        with self._lock:
            return any(
                q[0] == name and q[1].get("value") is not None
                for q in self._queue
            )

    def _flush_queue(self):
        """Attempt one flush of the queue to the backend.

        Connects once; raises on failure so the caller can apply backoff. For
        each queued item, skips writes where the backend already holds a newer
        timestamp. An item leaves the queue only after it was written.
        """
        client = self._connect()
        self._is_connected_to_redis_at_least_once = True

        while True:
            with self._lock:
                if not self._queue:
                    break
                item = self._queue[0]
            key, payload = item
            value = payload.get("value")
            queued_timestamp = payload.get("last_modified")

            raw = client.get(self._key(key))
            redis_timestamp = 0
            if raw is not None:
                obj = json.loads(raw)
                redis_timestamp = obj.get("last_modified", 0)

            if redis_timestamp <= queued_timestamp:
                if value is None:
                    client.delete(self._key(key))
                else:
                    self._redis_set(client, key, payload)

            with self._lock:
                for i, queued in enumerate(self._queue):
                    if queued is item:
                        del self._queue[i]
                        break

    def _background_flush_loop(self):
        """Own the backend connection state and flush the write queue.

        While the backend is up and nothing is queued, this thread only
        waits. Otherwise it attempts to connect and flush. Success sets
        _redis_available = True and resets the backoff to 1 s. Failure sets
        _redis_available = False and doubles the wait (capped at 30 s), so
        the main thread can fall back to local cache without blocking.
        """
        backoff = 1
        while not self._stop_event.is_set():
            if self._redis_available and not self._queue:
                self._wakeup.wait(1)
                self._wakeup.clear()
                continue
            try:
                self._flush_queue()
                self._redis_available = True
                backoff = 1
            except Exception:
                self._mark_down()
                backoff = min(backoff * 2, 30)
                self._stop_event.wait(backoff)
                continue
            self._wakeup.wait(1)
            self._wakeup.clear()

    def start_background_flush(self):
        """Start the background thread to flush the queue regularly."""
        if self._thread is None or not self._thread.is_alive():
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._background_flush_loop, daemon=True
            )
            self._thread.start()

    def stop_background_flush(self):
        """Stop the background flushing thread."""
        self._stop_event.set()
        self._wakeup.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def _load_from_redis(self):
        """Load all keys with the current prefix from the backend into local
        cache."""
        try:
            client = self._connect()
            self._redis_available = True
            self._is_connected_to_redis_at_least_once = True
            base = self._key("")
            for key in client.scan_iter(match=f"{_escape_glob(base)}*"):
                name = key.decode()[len(base) :]
                try:
                    raw = client.get(key)
                    obj = json.loads(raw)
                    if (
                        isinstance(obj, dict)
                        and "value" in obj
                        and "last_modified" in obj
                    ):
                        self._attributes[name] = wrap_sync(
                            obj["value"], self, name
                        )
                        self._last_modified[name] = obj["last_modified"]
                    else:
                        self._attributes[name] = obj
                except Exception:
                    pass
        except Exception:
            self._mark_down()

    # ------------------------------------------------------------------
    # Core operations (shared by attribute and item access)
    # ------------------------------------------------------------------

    @staticmethod
    def _check_name(name):
        if not isinstance(name, str) or not name:
            raise TypeError(f"Names must be non-empty strings, got {name!r}")

    def _read(self, name: str) -> Any:
        """Return the value of a name; raise KeyError if it has none.

        The backend is the source of truth while it is reachable, so a name
        that another process deleted or that expired is gone here too. The
        local cache answers only while the backend is down or while a write
        waits in the queue.
        """
        if self._redis_available:
            try:
                client = self._connect()
                raw = client.get(self._key(name))
                self._is_connected_to_redis_at_least_once = True
                if raw is not None:
                    obj = json.loads(raw)
                    self._attributes[name] = wrap_sync(obj["value"], self, name)
                    self._last_modified[name] = obj["last_modified"]
                    return self._attributes[name]
                if not self._pending_value(name):
                    self._attributes.pop(name, None)
                    self._last_modified.pop(name, None)
                    raise KeyError(name)
            except KeyError:
                raise
            except Exception:
                self._mark_down()

        if name in self._attributes:
            return self._attributes[name]
        raise KeyError(name)

    def _write_to_redis_or_queue(self, name: str, payload: dict):
        """Write to backend if available; queue for later if not."""
        if self._redis_available:
            try:
                client = self._connect()
                self._redis_set(client, name, payload)
                self._is_connected_to_redis_at_least_once = True
                self._unqueue(name)
                return
            except Exception:
                self._mark_down()
        self._enqueue(name, payload)

    def _set(self, name: str, value: Any):
        """Update local cache and write through to backend (or queue if down).

        Raises:
            TypeError: If the value is not JSON-serializable.
        """
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            raise TypeError(
                f"Value for '{name}' is not JSON-serializable: {type(value)}"
            )
        self._attributes[name] = wrap_sync(value, self, name)
        timestamp = time.time_ns()
        self._last_modified[name] = timestamp
        self._write_to_redis_or_queue(
            name, {"value": value, "last_modified": timestamp}
        )

    def _delete(self, name: str):
        """Remove a name; raise KeyError if it does not exist."""
        existed = name in self._attributes
        timestamp = time.time_ns()
        if self._redis_available:
            try:
                client = self._connect()
                removed = client.delete(self._key(name))
                self._is_connected_to_redis_at_least_once = True
                existed = existed or removed > 0
                self._attributes.pop(name, None)
                self._last_modified.pop(name, None)
                self._ttls.pop(name, None)
                self._unqueue(name)
                if not existed:
                    raise KeyError(name)
                return
            except KeyError:
                raise
            except Exception:
                self._mark_down()
        if not existed:
            raise KeyError(name)
        self._attributes.pop(name, None)
        self._last_modified.pop(name, None)
        self._ttls.pop(name, None)
        self._enqueue(name, {"value": None, "last_modified": timestamp})

    def _names(self) -> list[str]:
        """Return the names currently stored, sorted."""
        if self._redis_available:
            try:
                client = self._connect()
                base = self._key("")
                names = {
                    key.decode()[len(base) :]
                    for key in client.scan_iter(match=f"{_escape_glob(base)}*")
                }
                with self._lock:
                    for name, payload in self._queue:
                        if payload.get("value") is not None:
                            names.add(name)
                return sorted(names)
            except Exception:
                self._mark_down()
        return sorted(self._attributes)

    # ------------------------------------------------------------------
    # Attribute access
    # ------------------------------------------------------------------

    def __setattr__(self, name, value):
        """Set an attribute.

        Store in backend if available, otherwise queue it.
                Raises:
                    TypeError: If the value is not JSON-serializable.
        """
        if name.startswith("_"):
            super().__setattr__(name, value)
            return
        self._set(name, value)

    def __getattr__(self, name: str) -> Any:
        """Return the attribute, reading from backend when available.

        Raises:
            AttributeError: If the attribute has not been set.
        """
        if name.startswith("_"):
            return super().__getattribute__(name)
        try:
            return self._read(name)
        except KeyError:
            raise AttributeError(
                f"'Memory' object has no attribute '{name}'"
            ) from None

    def __delattr__(self, name):
        """Remove an attribute and delete it from the backend (or queue the
        deletion).

        Raises:
            AttributeError: If the attribute is not found.
        """
        if name.startswith("_"):
            super().__delattr__(name)
            return
        try:
            self._delete(name)
        except KeyError:
            raise AttributeError(
                f"'Memory' object has no attribute '{name}'"
            ) from None

    # ------------------------------------------------------------------
    # Dictionary-style access
    # ------------------------------------------------------------------

    def __getitem__(self, name: str) -> Any:
        self._check_name(name)
        return self._read(name)

    def __setitem__(self, name: str, value: Any):
        self._check_name(name)
        self._set(name, value)

    def __delitem__(self, name: str):
        self._check_name(name)
        self._delete(name)

    def __contains__(self, name) -> bool:
        if not isinstance(name, str) or not name:
            return False
        if self._redis_available:
            try:
                client = self._connect()
                if client.exists(self._key(name)):
                    return True
                return self._pending_value(name)
            except Exception:
                self._mark_down()
        return name in self._attributes

    def __iter__(self) -> Iterator[str]:
        return iter(self._names())

    def __len__(self) -> int:
        return len(self._names())

    def setdefault(self, name: str, default: Any = None) -> Any:
        """Return the value of a name, storing ``default`` first if it has
        none.

        Like ``dict.setdefault``, and atomic across processes: when several
        processes race, one default wins and all get that value.
        """
        self._check_name(name)
        try:
            json.dumps(default)
        except (TypeError, ValueError):
            raise TypeError(
                f"Value for '{name}' is not JSON-serializable: "
                f"{type(default)}"
            )
        if self._redis_available:
            try:
                client = self._connect()
                timestamp = time.time_ns()
                stored = self._redis_set(
                    client,
                    name,
                    {"value": default, "last_modified": timestamp},
                    nx=True,
                )
                self._is_connected_to_redis_at_least_once = True
                if stored:
                    self._attributes[name] = wrap_sync(default, self, name)
                    self._last_modified[name] = timestamp
                    return self._attributes[name]
                try:
                    return self._read(name)
                except KeyError:
                    pass  # expired or deleted in between: fall through
            except Exception:
                self._mark_down()
        try:
            return self._read(name)
        except KeyError:
            self._set(name, default)
            return self._attributes[name]

    def pop(self, name: str, *default: Any) -> Any:
        """Remove a name and return its value, like ``dict.pop``.

        Atomic across processes: when several processes race, only one gets the
        value. Raises KeyError unless a default is given.
        """
        if len(default) > 1:
            raise TypeError("pop expected at most 2 arguments")
        self._check_name(name)
        if self._redis_available:
            try:
                client = self._connect()
                raw = self._getdel(client, self._key(name))
                self._is_connected_to_redis_at_least_once = True
                self._attributes.pop(name, None)
                self._last_modified.pop(name, None)
                self._ttls.pop(name, None)
                self._unqueue(name)
                if raw is None:
                    if default:
                        return default[0]
                    raise KeyError(name)
                return json.loads(raw)["value"]
            except KeyError:
                raise
            except Exception:
                self._mark_down()
        if name not in self._attributes:
            if default:
                return default[0]
            raise KeyError(name)
        value = _plain(self._attributes.pop(name))
        self._last_modified.pop(name, None)
        self._ttls.pop(name, None)
        self._enqueue(name, {"value": None, "last_modified": time.time_ns()})
        return value

    @staticmethod
    def _getdel(client, key):
        """Atomically read and delete a key (GETDEL, else WATCH)."""
        import redis

        try:
            return client.getdel(key)
        except redis.ResponseError:
            pass
        while True:
            with client.pipeline() as pipe:
                try:
                    pipe.watch(key)
                    raw = pipe.get(key)
                    pipe.multi()
                    pipe.delete(key)
                    pipe.execute()
                    return raw
                except redis.WatchError:
                    continue

    def expire(self, name: str, seconds: float | None) -> None:
        """Make a name expire ``seconds`` from now, or never when None.

        The setting is kept for later writes of the same name. Raises KeyError
        if the name does not exist.
        """
        self._check_name(name)
        if seconds is not None and seconds <= 0:
            raise ValueError("seconds must be positive")
        if name not in self:
            raise KeyError(name)
        self._ttls[name] = seconds
        if self._redis_available:
            try:
                client = self._connect()
                key = self._key(name)
                if seconds is None:
                    client.persist(key)
                else:
                    client.pexpire(key, max(1, int(seconds * 1000)))
                return
            except Exception:
                self._mark_down()
        if name in self._attributes:
            self.sync(name)

    def sync(self, name: str):
        """Write the current local value of an attribute to backend (or queue
        if down)."""
        if name not in self._attributes:
            raise AttributeError(f"'Memory' object has no attribute '{name}'")

        timestamp = time.time_ns()
        self._last_modified[name] = timestamp
        self._write_to_redis_or_queue(
            name,
            {
                "value": self._attributes[name],
                "last_modified": timestamp,
            },
        )


class PrefixedMemoryBase(MemoryBase):
    """MemoryBase subclass that namespaces keys by a scope prefix.

    Args:
        prefix (str): Unique prefix to isolate this scope's memory.
        backend_hostname (str): Backend host.
        backend_port (int): Backend port.
        backend_prefix (str): Base key prefix.
        options (Any): Connection and behaviour options of MemoryBase
            (password, username, db, ssl, ttl, preload).
    """

    def __init__(
        self,
        prefix: str,
        backend_hostname: str = "redis",
        backend_port: int = 6379,
        backend_prefix: str = "memory:",
        **options,
    ):
        self._scope = prefix
        super().__init__(
            backend_hostname=backend_hostname,
            backend_port=backend_port,
            backend_prefix=backend_prefix,
            **options,
        )

    def _key(self, name):
        return f"{self._prefix}{self._scope}:{name}"


__all__ = [
    "MemoryBase",
    "PrefixedMemoryBase",
    "SyncedList",
    "SyncedDict",
    "wrap_sync",
]

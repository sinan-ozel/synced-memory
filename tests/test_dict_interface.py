"""Tests for dictionary-style access, atomic operations, expiry, authentication
and the behaviour that makes Memory read like plain Python."""

import os
import threading
import time

import pytest
import redis

from synced_memory.dragonflydb import Memory as MemoryFromDragonfly
from synced_memory.redis import Memory as MemoryFromRedis
from synced_memory.redis import PrefixedMemory
from synced_memory.valkey import Memory as MemoryFromValkey

BACKENDS = [
    pytest.param((MemoryFromRedis, "redis"), id="redis"),
    pytest.param((MemoryFromDragonfly, "dragonflydb"), id="dragonflydb"),
    pytest.param((MemoryFromValkey, "valkey"), id="valkey"),
]


@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.param


@pytest.fixture(autouse=True)
def clean(backend, monkeypatch):
    _, host = backend
    monkeypatch.setenv("REDIS_HOST", host)
    monkeypatch.setenv("REDIS_PORT", "6379")
    client = redis.Redis(host=host, port=6379)
    client.flushall()
    yield
    client.flushall()


@pytest.fixture
def Memory(backend):
    return backend[0]


def test_item_access_matches_attribute_access(Memory):
    mem = Memory()
    mem["answer"] = 42
    assert mem.answer == 42
    assert mem["answer"] == 42
    assert Memory()["answer"] == 42


def test_item_access_allows_any_name(Memory):
    mem = Memory()
    mem["_private"] = 1
    mem["pop"] = 2
    mem["job:123"] = 3
    assert (mem["_private"], mem["pop"], mem["job:123"]) == (1, 2, 3)
    assert Memory()["_private"] == 1


def test_missing_item_raises_key_error(Memory):
    mem = Memory()
    with pytest.raises(KeyError):
        mem["nope"]
    with pytest.raises(KeyError):
        del mem["nope"]


def test_invalid_names_rejected(Memory):
    mem = Memory()
    with pytest.raises(TypeError):
        mem[""] = 1
    with pytest.raises(TypeError):
        mem[3] = 1
    assert 3 not in mem


def test_contains_len_iter_and_delete(Memory):
    mem = Memory()
    mem["a"] = 1
    mem["b"] = [1, 2]
    other = Memory()
    assert "a" in other and "missing" not in other
    assert len(other) == 2
    assert list(other) == ["a", "b"]
    del other["a"]
    assert "a" not in mem
    assert list(mem) == ["b"]


def test_names_with_glob_characters_are_matched_literally(Memory):
    mem = Memory(redis_prefix="we[ird]*:")
    mem["x"] = 1
    Memory(redis_prefix="weird:")["y"] = 2
    assert list(mem) == ["x"]


def test_deletion_by_another_instance_is_seen(Memory):
    first, second = Memory(), Memory()
    first.flag = True
    assert second.flag is True
    del first.flag
    with pytest.raises(AttributeError):
        second.flag
    assert "flag" not in second


def test_delete_works_for_name_created_by_another_instance(Memory):
    first = Memory()
    second = Memory()
    first.later = 1
    del second.later
    assert "later" not in first


def test_setdefault_is_atomic_across_threads(Memory):
    results = []

    def claim(i):
        results.append(Memory(preload=False).setdefault("owner", f"pod-{i}"))

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(results)) == 1
    assert Memory().owner == results[0]


def test_setdefault_keeps_existing_value(Memory):
    mem = Memory()
    mem.cfg = {"a": 1}
    assert Memory().setdefault("cfg", {"a": 2}) == {"a": 1}
    value = mem.setdefault("fresh", {"x": []})
    value["x"].append(1)
    assert Memory().fresh == {"x": [1]}


def test_pop_returns_value_once(Memory):
    mem = Memory()
    mem.ticket = {"n": 1}
    results = []

    def take():
        try:
            results.append(Memory(preload=False).pop("ticket"))
        except KeyError:
            results.append("lost")

    threads = [threading.Thread(target=take) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count({"n": 1}) == 1
    assert results.count("lost") == 5
    assert "ticket" not in mem


def test_pop_with_default(Memory):
    mem = Memory()
    assert mem.pop("nope", "fallback") == "fallback"
    with pytest.raises(KeyError):
        mem.pop("nope")


def test_ttl_expires_values(Memory):
    mem = Memory(ttl=0.3)
    mem.short = 1
    assert mem.short == 1
    time.sleep(0.5)
    with pytest.raises(AttributeError):
        mem.short
    assert "short" not in mem


def test_expire_single_name_and_persist(Memory):
    mem = Memory()
    mem.temp = 1
    mem.keep = 2
    mem.expire("temp", 0.3)
    time.sleep(0.5)
    assert "temp" not in Memory()
    assert Memory().keep == 2
    mem.later = {"a": 1}
    mem.expire("later", 0.3)
    mem.later["a"] = 2  # a later write keeps the expiry that was set
    mem.expire("later", None)
    time.sleep(0.5)
    assert Memory().later == {"a": 2}
    with pytest.raises(KeyError):
        mem.expire("nope", 1)


def test_input_is_not_modified(Memory):
    mem = Memory()
    source = {"inner": {"x": 1}, "items": [{"y": 2}]}
    mem.data = source
    assert type(source["inner"]) is dict
    assert type(source["items"][0]) is dict
    items = [{"a": 1}]
    mem.listing = items
    assert type(items[0]) is dict


def test_bulk_updates_keep_nested_values_synced(Memory):
    mem = Memory()
    mem.cfg = {}
    mem.cfg.update({"a": {"b": 1}})
    mem.cfg["a"]["b"] = 2
    assert Memory().cfg == {"a": {"b": 2}}

    mem.rows = []
    mem.rows.extend([{"n": 1}])
    mem.rows[0]["n"] = 5
    mem.rows += [{"n": 7}]
    mem.rows[1]["n"] = 8
    mem.rows[0:1] = [{"n": 9}]
    mem.rows[0]["n"] = 10
    assert Memory().rows == [{"n": 10}, {"n": 8}]


def test_prefixed_scopes_do_not_leak(Memory):
    first = PrefixedMemory("one", redis_hostname=os.environ["REDIS_HOST"])
    first["x"] = 1
    second = PrefixedMemory("two", redis_hostname=os.environ["REDIS_HOST"])
    assert list(second) == []
    assert "x" not in second
    second["y"] = 2
    again = PrefixedMemory("one", redis_hostname=os.environ["REDIS_HOST"])
    assert list(again) == ["x"]
    assert again["x"] == 1


def test_offline_writes_keep_one_queue_entry_per_name(Memory, monkeypatch):
    monkeypatch.setenv("REDIS_HOST", "nonexistent-host")
    mem = Memory()
    for i in range(50):
        mem.counter = i
    mem["other"] = 1
    assert len(mem._queue) == 2
    assert mem.counter == 49
    assert sorted(mem) == ["counter", "other"]


def test_failed_flush_does_not_lose_queued_writes(Memory, monkeypatch):
    monkeypatch.setenv("REDIS_HOST", "nonexistent-host")
    mem = Memory()
    mem.keep = "me"
    queue = list(mem._queue)
    with pytest.raises(Exception):
        mem._flush_queue()
    assert mem._queue == queue


def test_preload_false_still_reads_by_name(Memory):
    Memory().stored = {"k": 1}
    lazy = Memory(preload=False)
    assert lazy._attributes == {}
    assert lazy.stored == {"k": 1}
    assert lazy["stored"] == {"k": 1}


def test_close_stops_background_thread(Memory):
    mem = Memory()
    mem.x = 1
    mem.close()
    assert mem._thread is None
    assert Memory().x == 1


def test_password_and_db_from_arguments(monkeypatch):
    monkeypatch.setenv("REDIS_HOST", "redis-auth")
    mem = MemoryFromRedis(password="s3cret", db=3)
    mem.token = "ok"
    raw = redis.Redis(host="redis-auth", password="s3cret", db=3)
    assert raw.exists("memory:token")
    assert MemoryFromRedis(password="s3cret", db=3).token == "ok"


def test_password_from_environment(monkeypatch):
    monkeypatch.setenv("REDIS_HOST", "redis-auth")
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret")
    mem = MemoryFromRedis()
    mem.token = "env"
    assert MemoryFromRedis().token == "env"


def test_wrong_password_falls_back_to_local_queue(monkeypatch):
    monkeypatch.setenv("REDIS_HOST", "redis-auth")
    mem = MemoryFromRedis(password="wrong")
    assert mem._redis_available is False
    mem.token = "local"
    assert mem.token == "local"
    assert len(mem._queue) == 1


def test_prefix_from_environment(Memory, monkeypatch):
    monkeypatch.setenv("REDIS_PREFIX", "env:")
    mem = Memory()
    mem.x = 1
    raw = redis.Redis(host=os.environ["REDIS_HOST"])
    assert raw.exists("env:x")

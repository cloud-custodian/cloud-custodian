# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta
import os
import pickle
import sqlite3
import stat
import sys
from unittest import TestCase

import pytest

from c7n import cache, config


class TestCache(TestCase):

    def test_factory(self):
        self.assertIsInstance(cache.factory(None), cache.NullCache)
        test_config = Namespace(cache_period=60, cache="test-cloud-custodian.cache")
        self.assertIsInstance(cache.factory(test_config), cache.SqlKvCache)
        test_config.cache = None
        self.assertIsInstance(cache.factory(test_config), cache.NullCache)


class MemCacheTest(TestCase):

    def test_mem_factory(self):
        self.assertEqual(
            cache.factory(config.Bag(cache='memory', cache_period=5)).__class__,
            cache.InMemoryCache)

    def test_get_set(self):
        mem_cache = cache.InMemoryCache({})
        mem_cache.save({'region': 'us-east-1'}, {'hello': 'world'})
        self.assertEqual(mem_cache.size(), 1)
        self.assertEqual(mem_cache.load(), True)

        mem_cache = cache.InMemoryCache({})
        self.assertEqual(
            mem_cache.get({'region': 'us-east-1'}),
            {'hello': 'world'})
        mem_cache.close()

    def test_values_are_isolated(self):
        mem_cache = cache.InMemoryCache({})
        key = {'resource': 'isolation'}
        self.addCleanup(mem_cache.data.pop, cache.encode(key), None)
        resources = [{'id': 'r1'}]
        mem_cache.save(key, resources)

        resources[0]['c7n:MatchedFilters'] = ['a']
        cached = mem_cache.get(key)
        self.assertEqual(cached, [{'id': 'r1'}])

        cached[0]['c7n:MatchedFilters'] = ['b']
        self.assertEqual(mem_cache.get(key), [{'id': 'r1'}])


def test_sqlkv(tmp_path):
    kv = cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60))
    kv.load()
    k1 = {"account": "12345678901234", "region": "us-west-2", "resource": "ec2"}
    v1 = [{'id': 'a'}, {'id': 'b'}]

    assert kv.get(k1) is None
    kv.save(k1, v1)
    assert kv.get(k1) == v1
    kv.close()


def test_sqlkv_get_expired(tmp_path):
    kv = cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60))
    kv.load()
    kv1 = {'a': 'b', 'c': 'd'}
    kv.save(kv1, kv1, datetime.utcnow() - timedelta(days=10))
    assert kv.get(kv1) is None


def test_sqlkv_load_gc(tmp_path):
    kv = cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60))

    # seed old values with manual connection
    kv.conn = sqlite3.connect(kv.cache_path)
    kv.conn.execute(kv.create_table)
    kv1 = {'a': 'b', 'c': 'd'}
    kv2 = {'b': 'a', 'd': 'c'}
    kv.save(kv1, kv1, datetime.utcnow() - timedelta(days=10))
    kv.save(kv2, kv2, datetime.utcnow() - timedelta(minutes=5))

    kv.load()
    assert kv.get(kv1) is None
    assert kv.get(kv2) == kv2


def test_sqlkv_parent_dir_create(tmp_path):
    cache_path = tmp_path / ".cache" / "cache.db"
    kv = cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60))
    kv.load()
    assert os.path.exists(os.path.dirname(cache_path))


def test_sqlkv_parent_dir_create_race(tmp_path, monkeypatch):
    makedirs = os.makedirs

    def lose_race(path, *args, **kw):
        # another process creates the directory right after we looked for it
        makedirs(path)
        makedirs(path, *args, **kw)

    monkeypatch.setattr(cache.os, "makedirs", lose_race)
    cache_path = tmp_path / ".cache" / "cache.db"
    with cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60)) as kv:
        kv.save("key", "value")
        assert kv.get("key") == "value"


@pytest.fixture
def default_umask():
    umask = os.umask(0o022)
    yield
    os.umask(umask)


def file_mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.skipif(sys.platform == 'win32', reason="posix file modes")
def test_sqlkv_create_private(tmp_path, default_umask):
    cache_path = tmp_path / ".cache" / "cache.db"
    with cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60)) as kv:
        kv.save("key", "value")
        assert kv.get("key") == "value"
    assert file_mode(cache_path.parent) == 0o700
    assert file_mode(cache_path) == 0o600


@pytest.mark.skipif(sys.platform == 'win32', reason="posix file modes")
def test_sqlkv_existing_mode_unchanged(tmp_path, default_umask):
    cache_path = tmp_path / "shared" / "cache.db"
    cache_path.parent.mkdir()
    cache_path.parent.chmod(0o775)
    with closing(sqlite3.connect(cache_path)) as conn:
        conn.execute(cache.SqlKvCache.create_table)
    cache_path.chmod(0o664)

    with cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60)) as kv:
        kv.save("key", "value")
        assert kv.get("key") == "value"
    assert file_mode(cache_path.parent) == 0o775
    assert file_mode(cache_path) == 0o664


@pytest.mark.skipif(sys.platform == 'win32', reason="posix file modes")
def test_sqlkv_empty_file_kept(tmp_path, default_umask):
    cache_path = tmp_path / "cache.db"
    cache_path.touch()
    cache_path.chmod(0o660)
    with cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60)) as kv:
        kv.save("key", "value")
        assert kv.get("key") == "value"
    assert file_mode(cache_path) == 0o660


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason="windows can't remove a recently created but closed file")
def test_sqlkv_convert(tmp_path, default_umask):
    cache_path = tmp_path / "cache2.db"
    with open(cache_path, 'wb') as fh:
        pickle.dump({'kv': 'abc'}, fh)
        fh.close()
    kv = cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60))
    kv.load()
    kv.close()
    with open(cache_path, 'rb') as fh:
        assert fh.read(15) == b"SQLite format 3"
    assert file_mode(cache_path) == 0o600


def test_sqlkv_save_locked(tmp_path, caplog):
    cache_path = tmp_path / "cache.db"
    with cache.SqlKvCache(config.Bag(cache=cache_path, cache_period=60)) as kv:
        kv.conn.execute("PRAGMA busy_timeout = 0")
        with closing(sqlite3.connect(cache_path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            kv.save("key", "value")
            writer.rollback()

        assert kv.get("key") is None
        kv.save("key", "value")
        assert kv.get("key") == "value"

    assert len(caplog.messages) == 1
    warning = caplog.messages[0]
    assert warning.startswith("Failed to save resources to the cache: database is locked")
    assert "--cache" in warning
    assert "c7n-org" in warning


def test_sqlkv_save_other_operational_error(tmp_path, caplog):
    with cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60)) as kv:
        kv.conn.execute("DROP TABLE c7n_cache")
        kv.save("key", "value")

    assert caplog.messages == [
        "Failed to save resources to the cache: no such table: c7n_cache"
    ]


@pytest.mark.parametrize(
    "message, code, lock",
    [
        ("database is locked", None, True),
        ("database table is locked: c7n_cache", None, True),
        ("database schema is locked: main", None, True),
        ("unknown database is locked", None, False),
        ("another writer", "SQLITE_BUSY_SNAPSHOT", True),
        ("another writer", "SQLITE_LOCKED_SHAREDCACHE", True),
        ("database is locked", "SQLITE_ERROR", False),
    ],
)
def test_sqlkv_save_lock_detection(tmp_path, caplog, monkeypatch, message, code, lock):
    error = sqlite3.OperationalError(message)
    if code is not None:
        if not hasattr(sqlite3, code):
            pytest.skip("SQLite result codes require Python 3.11+")
        error.sqlite_errorcode = getattr(sqlite3, code)

    def fail(_):
        raise error

    monkeypatch.setattr(cache, "encode", fail)
    with cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60)) as kv:
        kv.save("key", "value")

    assert len(caplog.messages) == 1
    warning = caplog.messages[0]
    assert warning.startswith(f"Failed to save resources to the cache: {message}")
    assert ("--cache" in warning) == lock
    assert ("c7n-org" in warning) == lock


@pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "setlimit"),
    reason="sqlite3.Connection.setlimit needs python 3.11+")
def test_sqlkv_save_too_large(tmp_path, caplog):
    kv = cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60))
    kv.load()
    # Lower sqlite's maximum blob size so a small value is "too big",
    # like a very large resource list against the default limit.
    kv.conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024)
    k1 = {"account": "12345678901234", "region": "us-west-2", "resource": "ec2"}
    v1 = [{"id": str(i)} for i in range(1000)]

    kv.save(k1, v1)

    assert kv.get(k1) is None
    assert "Failed to save resources to the cache" in caplog.text
    assert "--cache" not in caplog.text
    kv.close()


def test_sqlkv_save_blob_overflow(tmp_path, caplog, monkeypatch):
    kv = cache.SqlKvCache(config.Bag(cache=tmp_path / "cache.db", cache_period=60))
    kv.load()
    k1 = {"account": "12345678901234", "region": "us-west-2", "resource": "ec2"}
    v1 = [{"id": "a"}, {"id": "b"}]
    encoded_value = cache.encode(v1)
    binary = sqlite3.Binary

    def too_long(data):
        # What sqlite3 raises when binding a blob over 2 GiB.
        if bytes(data) == encoded_value:
            raise OverflowError("BLOB longer than INT_MAX bytes")
        return binary(data)

    monkeypatch.setattr(cache.sqlite3, "Binary", too_long)

    kv.save(k1, v1)

    monkeypatch.undo()
    assert kv.get(k1) is None
    assert "Failed to save resources to the cache" in caplog.text
    assert "--cache" not in caplog.text
    kv.close()

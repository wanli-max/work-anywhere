"""Immutable shared snapshot disk staging; no model or real account access."""
import hashlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import shared_images

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'services/api'),
               str(Path(__file__).resolve().parents[1] / 'services/bridge')]
from shared_images import snapshot
from forward_store import ForwardError


class SharedSpool(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / 'snapshots'
        self.key = 'a' * 64
        self.metadata = {'mime_type': 'image/png', 'name': 'synthetic.png'}

    def test_missing_snapshot_does_not_create_spool(self):
        factory = Mock()
        self.assertIsNone(snapshot(self.directory, self.key, spool_factory=factory))
        factory.assert_not_called()

    def test_cold_and_warm_spool_preserve_bytes_and_immutable_copy(self):
        raw = b'\x89PNG\r\n\x1a\n' + b'Z' * (2 * 1024 * 1024)
        writes = []
        class Target:
            def __init__(self): self.file = tempfile.TemporaryFile(mode='w+b')
            def write(self, chunk): writes.append(len(chunk)); return self.file.write(chunk)
            def __getattr__(self, name): return getattr(self.file, name)
        metadata, source = snapshot(self.directory, self.key, ('alice', self.metadata, raw), spool_factory=Target)
        try:
            self.assertEqual(metadata, self.metadata)
            self.assertEqual(hashlib.sha256(source.read()).digest(), hashlib.sha256(raw).digest())
        finally: source.close()
        self.assertGreater(len(writes), 1)
        self.assertLessEqual(max(writes), 65536)
        # An attempted replacement cannot overwrite the historical independent copy.
        metadata, source = snapshot(self.directory, self.key, ('alice', self.metadata, b'replacement'),
                                    spool_factory=Target)
        try: self.assertEqual(source.read(), raw)
        finally: source.close()
        self.assertEqual(snapshot(self.directory, self.key), (self.metadata, raw))

    def test_write_failure_closes_temporary_resource_and_preserves_snapshot(self):
        snapshot(self.directory, self.key, ('alice', self.metadata, b'original'))
        target = Mock()
        target.write.side_effect = OSError('synthetic full disk')
        with self.assertRaises(OSError):
            snapshot(self.directory, self.key, spool_factory=lambda: target)
        target.close.assert_called_once()
        self.assertEqual(snapshot(self.directory, self.key)[1], b'original')

    def test_invalid_cached_size_or_type_is_rejected_before_allocating(self):
        snapshot(self.directory, self.key, ('alice', self.metadata, b'content'))
        factory = Mock()
        with sqlite3.connect(self.directory / 'images.sqlite3') as db:
            db.execute('UPDATE images SET body=? WHERE key=?', (b'', self.key))
        with self.assertRaises(ForwardError):
            snapshot(self.directory, self.key, spool_factory=factory)
        factory.assert_not_called()

    def test_transaction_failure_closes_spool_and_database(self):
        snapshot(self.directory, self.key, ('alice', self.metadata, b'original'))
        original_connect = sqlite3.connect
        connections, sources = [], []
        class FailingCommit:
            def __init__(self, *args, **kwargs):
                self.raw = original_connect(*args, **kwargs)
                self.closed = False
                connections.append(self)
            def __enter__(self): return self
            def __exit__(self, *args):
                self.raw.rollback()
                raise sqlite3.OperationalError('synthetic transaction failure')
            def close(self): self.raw.close(); self.closed = True
            def __getattr__(self, name): return getattr(self.raw, name)
        def create():
            source = tempfile.TemporaryFile(mode='w+b')
            sources.append(source)
            return source
        with patch.object(shared_images.sqlite3, 'connect', FailingCommit):
            with self.assertRaises(sqlite3.OperationalError):
                snapshot(self.directory, 'b' * 64, ('alice', self.metadata, b'new snapshot'), spool_factory=create)
        try:
            self.assertTrue(sources[0].closed)
            self.assertTrue(connections[0].closed)
        finally:
            for source in sources: source.close()
            for connection in connections: connection.close()
        self.assertIsNone(snapshot(self.directory, 'b' * 64))
        self.assertEqual(snapshot(self.directory, self.key)[1], b'original')

    def test_legacy_python_fallback_preserves_bytes_without_substr_loop(self):
        raw = b'Z' * (200000)
        snapshot(self.directory, self.key, ('alice', self.metadata, raw))
        original_connect = sqlite3.connect
        queries = []
        class LegacyConnection:
            def __init__(self, *args, **kwargs): self.raw = original_connect(*args, **kwargs)
            def __enter__(self): self.raw.__enter__(); return self
            def __exit__(self, *args): return self.raw.__exit__(*args)
            def execute(self, query, *args): queries.append(query); return self.raw.execute(query, *args)
            def __getattr__(self, name):
                if name == 'blobopen': raise AttributeError(name)
                return getattr(self.raw, name)
        with patch.object(shared_images.sqlite3, 'connect', LegacyConnection):
            metadata, source = snapshot(self.directory, self.key,
                spool_factory=lambda: tempfile.TemporaryFile(mode='w+b'))
        try: self.assertEqual(source.read(), raw)
        finally: source.close()
        self.assertEqual(sum('SELECT body FROM' in query for query in queries), 1)
        self.assertFalse(any('substr' in query for query in queries))


if __name__ == '__main__':
    unittest.main()

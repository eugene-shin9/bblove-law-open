import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_precedent_d1 import DATE, FakeClient, collect
from test_committee_collect import Client
from bblove_committee_release import export
import build_precedent_d1 as loader


class LoadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'summary'
        self.out = self.root / 'out'
        self.assertTrue(collect(FakeClient(), self.source, DATE))

    def load(self, execute, **kwargs):
        return loader.remote_load(self.source, self.out, self.root / 'state.json',
                                  'config', 'db', 'fake', execute, clock=lambda: '2026-10-15', **kwargs)

    def test_one_validation_per_call_and_receipt_invariance(self):
        committee = self.root / 'committee'
        self.assertTrue(collect(Client(), self.root / 'cache', DATE, targets=('decc',), incremental=True))
        export(self.root / 'cache', committee)
        before = loader.load_rows(self.source, committee_source=committee)

        def execute(command):
            return [dict(results=[], meta=dict(rows_written=0, size_after=1))]

        with patch.object(loader, 'load_rows', wraps=loader.load_rows) as read:
            self.load(execute, committee_source=committee)
            self.assertEqual(read.call_count, 1)
            for folder in (self.source, committee):
                self.assertTrue((folder / 'd1-loaded.json').is_file())
            self.assertEqual(before, loader.load_rows(self.source, committee_source=committee))
            (self.source / 'pages/prec/1.json').write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'CACHE_SHA_MISMATCH'):
                self.load(lambda cmd: self.fail('unexpected execution'), committee_source=committee)
            self.assertEqual(read.call_count, 3)

    def test_repeat_build_keeps_failures_local(self):
        verified = loader.load_rows(self.source)
        verified[1][0][1]['title'] = 'x' * 20000
        reports = []
        for _ in range(2):
            loader.build(self.source, self.out, verified=verified)
            reports.append((self.out / 'build-report.json').read_bytes())
        self.assertEqual(reports[0], reports[1])
        self.assertIn(b'ROW_TOO_LARGE', reports[0])
        self.assertFalse(verified[2])

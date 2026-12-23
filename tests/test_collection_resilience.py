import json
from datetime import date
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / d) for d in ('scripts', 'src')]
import bblove_precedent_collect as pc
import collect_precedents as cp
import collection_schedule as schedule
import committee_release as committee
import fulltext_release as ft
import publish_precedents as pub
from test_precedent_d1 import FakeClient, DATE


class Resilience(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.path = self.out / 'manifest.json'

    def test_empty_summary(self):
        with self.assertRaises(ValueError):
            ft.recover_summary(self.out / 'auto/missing', lambda args: '[[{"tag_name":"prec-20261212"}]]' if args[0] == 'api' else '')

    def test_missing_committee(self):
        history = lambda args: '[[{"tag_name":"decc-20261212"}]]'
        self.assertTrue(committee.cache_missing(self.out, False, history))
        self.assertFalse(committee.cache_missing(self.out, True, history))

    def test_stale_committee(self):
        m = dict(last_catalog_date='20261201', documents=[], catalogs={'decc': dict(complete=True)})
        self.path.write_text(json.dumps(m))
        self.assertTrue(schedule.committee_stale(self.path, date(2026, 12, 10)))
        self.assertFalse(schedule.committee_stale(self.path, date(2026, 12, 9)))
        m['documents'].append(dict(status='PENDING'))
        self.path.write_text(json.dumps(m))
        self.assertFalse(schedule.committee_stale(self.path, date(2026, 12, 10)))

    def test_catalog_drop(self):
        pc.collect(FakeClient(), self.out, DATE)
        client = FakeClient(count=0)
        self.assertEqual(cp.run(self.out, 'all', 500, lambda _: client, date='20261016'), 'FAILED')
        self.assertEqual(client.calls, 1)
        self.assertEqual(json.loads((self.out / 'attempt.json').read_text())['reason'], 'CATALOG_TOTAL_DROPPED')

    def test_retry_days(self):
        pc.collect(FakeClient(), self.out, DATE)
        entry = json.loads(self.path.read_text())['documents'][0]
        entry.update(kind='listing', listing_since='20261001', listing_checked='20261001')
        for day in range(2, 32):
            current = f'202610{day:02}'
            self.assertEqual(pc.listing_due(entry, current), day in (2, 4, 8, 15, 31))
            if pc.listing_due(entry, current):
                entry['listing_checked'] = current
        self.assertFalse(pc.listing_due(entry, '20261101'))

    def test_fingerprint(self):
        row = dict(target='prec', id='1', kind='detail', status='FAILED', path='a', sha256='b', row={})
        digest = pc.documents_sha256([row])
        self.assertEqual(pc.documents_sha256(pc.release_documents([row])), digest)
        self.assertNotEqual(pc.documents_sha256([dict(row, status='SUCCESS')]), digest)

    def test_draft(self):
        for tag in ('decc-20261001', 'prec-20261001', 'prec-fulltext-20261001-r1-a1'):
            execute = Mock()
            row = dict(tag_name=tag, draft=True, id=123)
            execute.return_value.stdout = json.dumps([[row]])
            self.assertFalse(pub.public_release(tag, execute, cleanup=True))
            self.assertEqual(execute.call_args.args[0][-2:], ['DELETE', 'repos/{owner}/{repo}/releases/123'])
            execute.reset_mock()
            execute.return_value.stdout = json.dumps([[row, dict(row, draft=False)]])
            self.assertTrue(pub.public_release(tag, execute, cleanup=True))
            execute.assert_called_once()

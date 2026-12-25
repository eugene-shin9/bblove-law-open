"""Local refresh and receipt durability with synthetic catalogs."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from test_precedent_d1 import DATE, FakeClient, LABOR_PREC, TAX_PREC
from test_reconciliation import NEXT, manifest
from bblove_precedent_collect import (CollectionPaused, collect, discard_unrecorded,
                                       refresh_changed, save_manifest, verify_cache)
from collect_precedents import refresh_counts, run, should_publish


class ListingRefreshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)

    def queue(self, skipped=1, listings=1, details=0):
        extra = [dict(source, 판례일련번호=str(10000+i))
                 for i, source in enumerate([LABOR_PREC]*skipped + [TAX_PREC]*listings)]
        client = FakeClient(count=details, extra_prec=extra)
        collect(client, self.out, DATE)
        for row in client.rows:
            row['사건명'] += ' 변경'
        self.assertEqual(run(self.out, 'all', 1000, lambda _: client, date=NEXT, reconcile=True), 'RECONCILED')
        self.m = manifest(self.out)
        self.entries = [e for e in self.m['documents'] if 'refresh_row' in e]
        self.client = FakeClient(count=details)
        self.client.rows = client.rows

    def refresh(self, limit=0, day=NEXT, checkpoint=None, budget=lambda: None):
        def save(force):
            save_manifest(self.out/'manifest.json', self.m)
        refresh_changed(self.client, self.out, self.m, day, budget, checkpoint or save, limit)

    def test_only_requests_consume_limit(self):
        self.queue(600, 700, 3)
        self.refresh(2)
        self.assertEqual(self.client.details, 2)
        self.assertEqual(self.m['refresh_budget']['attempts'], 2)
        self.assertEqual([e['id'] for e in self.entries if 'refresh_row' in e], ['3'])
        self.assertEqual(refresh_counts(dict(self.m, date=NEXT)), (2, 700, 600))
        verify_cache(self.out, self.m)
        self.refresh(2, '20261017')
        self.assertEqual(self.client.details, 3)
        self.assertEqual(self.m['refresh_budget']['attempts'], 1)
        self.assertEqual(refresh_counts(dict(self.m, date='20261017')), (1, 0, 0))
        verify_cache(self.out, self.m)

    def test_interruption_at_checkpoint(self):
        self.queue()
        old = self.out / self.entries[-1]['path']

        def interrupt(force):
            self.assertTrue(old.exists())
            self.assertTrue((self.out / self.entries[-1]['path']).exists())
            if after:
                save_manifest(self.out/'manifest.json', self.m)
            raise InterruptedError()

        for after in (False, True):
            with self.assertRaises(InterruptedError):
                self.refresh(checkpoint=interrupt)
            self.assertTrue(old.exists())
            self.m = manifest(self.out)
            self.entries = [e for e in self.m['documents'] if 'refresh_row' in e]
            discard_unrecorded(self.out, self.m)
            verify_cache(self.out, self.m)
            self.assertEqual(old.exists(), not after)

    def test_pause_after_local_checkpoint(self):
        self.queue(details=1)
        with self.assertRaises(CollectionPaused):
            self.refresh(1, budget=Mock(side_effect=CollectionPaused('DAILY_CALL_CAP')))
        saved = manifest(self.out)
        self.assertEqual([e['kind'] for e in saved['documents'] if 'refresh_row' in e], ['detail'])
        self.assertEqual(saved['refresh_budget']['attempts'], 0)
        verify_cache(self.out, saved)

    def test_daily_totals_publish_without_detail_changes(self):
        self.queue(2, 2)
        deferred = [(e, e.pop('refresh_row')) for e in self.entries[::2]]
        self.refresh()
        for entry, row in deferred:
            entry.update(refresh_row=row, refresh_attempt_date=NEXT)
        self.refresh()
        m = dict(self.m, date=NEXT, incremental={'complete': True, 'new_documents': 0})
        m['reconciliation']['date'] = DATE
        self.assertEqual(refresh_counts(m), (0, 2, 2))
        self.assertEqual(m['reconciliation']['changed'], [])
        self.assertTrue(should_publish(m))
        self.assertFalse(should_publish(dict(m, date='20261017')))
        self.assertEqual(self.client.calls, 0)
        verify_cache(self.out, self.m)

    def test_failed_pending_invalid_and_source_change(self):
        self.queue(0, 4)
        failed, pending, invalid, unsupported = self.entries
        failed.update(status='FAILED', reason='TITLE_MISSING')
        failed['refresh_row']['사건번호'] = '2023-구합-3-'
        pending['status'] = 'PENDING'
        invalid['refresh_row']['선고일자'] = '2026.10.17'
        unsupported['refresh_row']['데이터출처명'] = LABOR_PREC['데이터출처명']
        old = [self.out / e['path'] for e in self.entries]
        self.refresh()
        self.assertEqual(failed['reason'], 'CASE_OR_COURT_INVALID')
        self.assertEqual(pending['status'], 'PENDING')
        for entry in (failed, pending):
            for key in ('path', 'sha256', 'refresh_row'):
                self.assertNotIn(key, entry)
        self.assertEqual([p.exists() for p in old], [False, False, True, True])
        self.assertEqual(unsupported['refresh_error'], 'REFRESH_SOURCE_UNSUPPORTED')
        self.assertNotIn('refresh_row', unsupported)
        self.assertEqual(unsupported['row']['데이터출처명'], TAX_PREC['데이터출처명'])
        self.assertEqual(invalid['refresh_error'], 'DATE_IN_FUTURE')
        self.assertEqual(invalid['refresh_attempt_date'], NEXT)
        self.assertIn('refresh_row', invalid)
        self.refresh(day='20261017')
        self.assertNotIn('refresh_row', invalid)
        self.assertEqual(refresh_counts(dict(self.m, date='20261017')), (0, 1, 0))

"""Offline refresh scheduling and publication regressions."""
from datetime import date, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_committee_release import Hundred, committee, wrapper
from test_precedent_d1 import FakeClient, TT_ROW, TT_DETAIL
import bblove_precedent_collect as pc


class Decisions(Hundred):
    def __init__(self, size, changes=0, mismatch=False):
        super().__init__({}, range(size))
        self.changes = changes
        self.mismatch = mismatch
        self.ids_received = []

    def get(self, endpoint, params, **kwargs):
        doc, raw = super().get(endpoint, params, **kwargs)
        if raw is None:
            for row in doc['Decc']['decc']:
                if int(row['행정심판재결례일련번호']) <= 900000 + self.changes:
                    row['사건명'] = '수정 사례'
            return doc, raw
        sid = int(params['ID'])
        self.ids_received.append(sid)
        if sid <= 900000 + self.changes and not self.mismatch:
            doc['PrecService']['사건명'] = '수정 사례'
        return doc, json.dumps(doc).encode()


class Balance:
    stopped = False

    def __init__(self, client, available):
        self.client, self.limit = client, available

    def reserve(self):
        pass

    def effective_limit(self, day):
        return self.limit

    def report(self):
        return self.client.calls


class Tax(FakeClient):
    def __init__(self, size=1, title=''):
        rows = [dict(TT_ROW, 특별행정심판재결례일련번호=str(2000000+i)) for i in range(size)]
        super().__init__(count=0, nts_rows=[], tt_rows=rows)
        self.title = title

    def get(self, endpoint, params, **kwargs):
        if 'ID' in params:
            self.tt_detail = dict(TT_DETAIL, 특별행정심판재결례일련번호=params['ID'], 사건명=self.title)
            if self.title == 'missing':
                self.tt_detail = 'NOT_FOUND'
        return super().get(endpoint, params, **kwargs)


class RefreshTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.path = self.out / 'manifest.json'

    def collect(self, client, offset, **kwargs):
        day = (date(2026, 12, 1) + timedelta(days=offset)).strftime('%Y%m%d')
        targets = ('decc',) if isinstance(client, Decisions) else ('ttSpecialDecc',)
        pc.collect(client, self.out, day, incremental=True, targets=targets, **kwargs)
        self.assertFalse((self.out / 'attempt.json').exists())
        m = json.loads(self.path.read_bytes())
        pc.verify_cache(self.out, m)
        return m

    def test_periodic(self):
        self.collect(Decisions(250), 0)
        for n in range(1, 10):
            client = Decisions(250, int(n >= 3))
            m = self.collect(client, n)
            self.assertEqual(client.ids_received, [900001] if n == 7 else [])
            self.assertEqual(client.calls, 4 if n == 7 else 2)
        self.assertEqual(m['reconciliation']['catalogs']['decc']['metadata_changed'], 1)
        self.assertIn('-r', m['documents'][0]['path'])

    def test_release_changes_only_after_update(self):
        self.collect(Decisions(20), 0)
        previous = committee.export(self.out, self.out / 'first')
        m = self.collect(Decisions(20), 1)
        self.assertFalse(wrapper.should_publish(m))
        self.assertEqual(previous, committee.export(self.out, self.out / 'same'))
        m = self.collect(Decisions(20, 1), 2)
        self.assertTrue(wrapper.should_publish(m))
        self.assertNotEqual(previous, committee.export(self.out, self.out / 'updated'))
        self.assertEqual(committee.verify(self.out / 'updated')[0]['title'], '수정 사례')

    def test_tax_interrupt(self):
        self.collect(Tax(2), 0)
        c = Tax(2)
        self.collect(c, 1, stop=lambda: 'TIME_BUDGET' if c.details else None)
        self.assertEqual(c.details, 1)
        c = Tax(2)
        self.collect(c, 1)
        self.assertEqual(c.details, 1)

    def test_deferred_and_disappeared(self):
        self.collect(Decisions(251), 0)
        c = Decisions(250, 1)
        c.daily = Balance(c, 10)
        m = self.collect(c, 1)
        self.assertEqual(m['stop_reason'], 'FULL_LISTING_DEFERRED')
        self.assertNotIn('reconciled', m['incremental'])
        c = Decisions(250, 1)
        m = self.collect(c, 2)
        self.assertEqual(c.calls, 4)
        self.assertEqual(len(m['documents']), 251)
        self.assertEqual(m['reconciliation']['catalogs']['decc']['disappeared'], 1)

    def test_priority_and_resume(self):
        self.collect(Decisions(90), 0)
        c = Decisions(93, 3)
        m = self.collect(c, 1, stop=lambda: 'TIME_BUDGET' if c.calls >= 5 else None)
        self.assertEqual(c.ids_received, [900091, 900092, 900093, 900001])
        self.assertTrue(committee.committee_ready(m))
        self.assertEqual(wrapper.manifest_outcome(m), 'COMPLETE')
        self.assertEqual(sum('refresh_row' in e for e in m['documents']), 2)
        c = Decisions(93, 3)
        self.collect(c, 1)
        self.assertEqual(c.ids_received, [900002, 900003])

    def test_headroom(self):
        self.collect(Decisions(3000), 0)
        c = Decisions(3000, 150)
        c.daily = Balance(c, 30 + 110)
        m = self.collect(c, 2, overlap_limit=30)
        self.assertEqual(len(c.ids_received), 109)
        self.assertFalse(c.daily.stopped)
        self.assertTrue(committee.committee_ready(m))
        self.assertEqual(wrapper.manifest_outcome(m), 'COMPLETE')

    def test_mass_and_mismatch(self):
        m = self.collect(Decisions(40), 0)
        before = pc.documents_sha256(m['documents'])
        summary = self.out / 'job'
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)):
            m = self.collect(Decisions(40, 3), 1)
        self.assertIn('DECC_MASS_CHANGE 3', summary.read_text())
        self.assertFalse(any('refresh_row' in e for e in m['documents']))
        for n in range(2, 6):
            c = Decisions(40, 1, True)
            m = self.collect(c, n)
            self.assertEqual(len(c.ids_received), int(n < 5))
            self.assertEqual(pc.documents_sha256(m['documents']), before)

    def test_failed_decision_recovery_and_export(self):
        # A detail mismatch leaves a receipt but must not trigger a retry on its own.
        m = self.collect(Decisions(40, 1, mismatch=True), 0)
        entry = m['documents'][0]
        self.assertEqual(entry['reason'], 'LIST_DETAIL_MISMATCH')
        old = self.out / entry['path']
        c = Decisions(40, 1)
        self.collect(c, 1)
        self.assertEqual(c.ids_received, [])
        c = Decisions(40)
        m = self.collect(c, 2)
        self.assertEqual(c.ids_received, [900001])
        entry = m['documents'][0]
        self.assertEqual(entry['status'], 'SUCCESS')
        self.assertNotIn('reason', entry)
        self.assertFalse(old.exists())
        release = committee.export(self.out, self.out / 'restored')
        self.assertIn(entry['id'], release['records'])

    def test_missing_receipt_priority_and_cap(self):
        class Unavailable(Decisions):
            def get(self, endpoint, params, **kwargs):
                if params.get('ID') == '900001':
                    self.calls += 1
                    raise ValueError('REQUEST_FAILED_AFTER_RETRIES')
                return super().get(endpoint, params, **kwargs)

        m = self.collect(Unavailable(40), 0)
        self.assertNotIn('path', m['documents'][0])
        c = Decisions(41, 2)
        m = self.collect(c, 1, refresh_limit=1)
        self.assertEqual(c.ids_received, [900041, 900002])
        self.assertEqual(m['documents'][0]['status'], 'FAILED')
        self.assertEqual(m['refresh_budget']['attempts'], 1)
        c = Decisions(41, 2)
        m = self.collect(c, 2, refresh_limit=1)
        self.assertEqual(c.ids_received, [900001])
        self.assertEqual(m['documents'][0]['status'], 'SUCCESS')
        self.assertIn('-r', m['documents'][0]['path'])

    def test_failed_refresh_retains_reason_and_stops(self):
        m = self.collect(Decisions(40, 1, mismatch=True), 0)
        original = m['documents'][0]
        for n in range(1, 5):
            c = Decisions(40)
            with patch.object(pc, 'summary_bytes', side_effect=ValueError('INVALID')):
                m = self.collect(c, n)
            self.assertEqual(len(c.ids_received), int(n <= 3))
            for key in ('status', 'reason', 'path', 'sha256', 'row'):
                self.assertEqual(m['documents'][0][key], original[key])
        self.assertEqual(m['documents'][0]['refresh_failures'], 3)

    def test_mass_change_holds_existing_queue_until_full_scan(self):
        self.collect(Decisions(250), 0)
        m = self.collect(Decisions(250, 1), 1, overlap_limit=3, refresh_limit=0)
        queued = m['documents'][0]['refresh_row']
        for n, overlap in ((2, 3), (3, 2)):
            c = Decisions(250, 13)
            m = self.collect(c, n, overlap_limit=overlap)
            self.assertEqual(m['reconciliation']['mass_change'], 13)
            self.assertEqual(c.ids_received, [])
            self.assertEqual(m['documents'][0]['refresh_row'], queued)
        c = Decisions(250, 1)
        m = self.collect(c, 4, overlap_limit=3)
        self.assertEqual(c.ids_received, [900001])
        self.assertNotIn('refresh_row', m['documents'][0])

    def test_schedule(self):
        self.collect(Tax(), 0)
        calls = []
        for n in range(1, 131):
            c = Tax()
            m = self.collect(c, n, min_days=200)
            if c.details:
                calls.append(n)
        self.assertEqual(calls, [1, 3, 7, 14, 30, 120])
        self.assertNotIn('-r', m['documents'][0]['path'])

    def test_legacy(self):
        m = self.collect(Tax(51), 0)
        for entry in m['documents']:
            for key in ('empty_since', 'empty_next', 'empty_checked'):
                entry.pop(key)
        pc.save_manifest(self.path, m)
        for n, expected in ((1, 50), (1, 0), (2, 1)):
            c = Tax(51)
            self.collect(c, n)
            self.assertEqual(c.details, expected)

    def test_empty_balance_and_fill(self):
        self.collect(Tax(), 0)
        c = Tax()
        c.daily = Balance(c, 1)
        m = self.collect(c, 1)
        self.assertEqual(c.details, 0)
        self.assertEqual(wrapper.manifest_outcome(m), 'COMPLETE')
        m = self.collect(Tax(title='보완'), 2)
        self.assertTrue(wrapper.should_publish(m))
        self.assertEqual(m['empty_budget']['filled'], 1)

    def test_failed_slot(self):
        self.collect(Tax(), 0)
        for n in range(1, 5):
            c = Tax(title='missing')
            m = self.collect(c, n)
            self.assertEqual(c.details, int(n <= 3))
            self.assertEqual(m['documents'][0]['status'], 'SUCCESS')

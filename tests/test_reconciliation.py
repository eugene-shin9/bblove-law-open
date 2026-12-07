"""Synthetic full-listing and bounded refresh regression tests; no external calls."""
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from test_precedent_d1 import FakeClient, DATE, PREC
from bblove_precedent_collect import collect, verify_cache
import collect_precedents as wrapper
from collect_precedents import reconciliation_plan, run

NEXT = '20261016'

def manifest(out):
    return json.loads((out / 'manifest.json').read_text())

def client(count=301):
    return FakeClient(count=count)

class ReconciliationTests(unittest.TestCase):
    def invoke_weekly(self, root, day, *flags, fake=None):
        outputs, summary = root / 'outputs', root / 'summary'
        outputs.write_text('')
        summary.write_text('')
        env = {'LAW_OC': 'fixture', 'COLLECT_KST_DAY': day, 'GITHUB_OUTPUT': str(outputs),
               'GITHUB_STEP_SUMMARY': str(summary)}
        argv = ['collect_precedents.py', '--out', str(root / 'cache'), '--weekly-reconcile', *flags]
        with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', argv), \
                patch.object(wrapper, 'now', return_value=datetime.fromisoformat(day)), \
                patch.object(wrapper, 'today', return_value=day.replace('-', '')), \
                patch.object(wrapper, 'collector_daily_calls', return_value=Mock(stopped=False)) as ledger, \
                patch.object(wrapper, 'finish_daily_calls'), \
                patch.object(wrapper, 'Client', return_value=fake) as client_factory, \
                redirect_stdout(io.StringIO()) as stdout:
            if fake is None:
                with patch.object(wrapper, 'run', return_value='COMPLETE'):
                    result = wrapper.main()
                client_factory.assert_not_called()
            else:
                result = wrapper.main()
        return result, outputs.read_text(), summary.read_text(), stdout.getvalue(), ledger.call_count

    def test_weekly_start_window_and_notices(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            cache = root / 'cache'
            cache.mkdir()
            path = cache / 'manifest.json'
            baseline = {'status': 'COMPLETE', 'documents': [], 'catalogs': {'prec': {'complete': True}}}
            for day, previous, changes, flags, expected, notice in (
                ('2026-12-09', None, {}, (), False, None),
                ('2026-12-10', None, {}, (), True, 'RECONCILE_FIRST_START'),
                ('2026-12-10', None, {'stop_reason': 'TIME_BUDGET'}, (), False,
                 'RECONCILE_WAITING SUMMARY_INCOMPLETE'),
                ('2026-12-11', None, {}, ('--resume-summary', 'COMPLETE'), False,
                 'RECONCILE_WAITING RESUME_SUMMARY'),
                ('2026-12-11', None, {}, (), True, 'RECONCILE_FIRST_START'),
                ('2026-12-10', '20261204', {}, (), True, 'RECONCILE_WEEKLY_START'),
                ('2026-12-12', '20261211', {}, (), False, None),
                ('2026-12-13', None, {}, (), False, 'RECONCILE_WEEK_SKIPPED'),
                ('2026-12-13', '20261212', {}, (), False, None),
            ):
                with self.subTest(day=day, previous=previous, changes=changes, flags=flags):
                    fixture = dict(baseline, **changes)
                    if previous:
                        fixture['reconciliation'] = {'date': previous}
                    path.write_text(json.dumps(fixture))
                    result, outputs, summary, log, _ = self.invoke_weekly(root, day, *flags)
                    self.assertEqual(result, 0)
                    self.assertIn(f'reconcile_mode={str(expected).lower()}\n', outputs)
                    if notice:
                        line = f'::warning::{notice}' if notice == 'RECONCILE_WEEK_SKIPPED' else notice
                        self.assertIn(line, log.splitlines())
                        self.assertIn(f'- {notice}', summary.splitlines())
                    else:
                        self.assertNotIn('RECONCILE_', log)

    def test_weekly_start_does_not_drift_with_completion_day(self):
        day = date(2026, 12, 7)
        state = {'status': 'COMPLETE', 'documents': [], 'catalogs': {'prec': {'complete': True}}}
        for start_weekday in (3, 4, 5, 3):
            week = [day + timedelta(days=i) for i in range(7)]
            for current in week[:start_weekday]:
                snapshot = state if current.weekday() < 3 else dict(state, stop_reason='TIME_BUDGET')
                self.assertFalse(reconciliation_plan(snapshot, current, None)[0])
            self.assertTrue(reconciliation_plan(state, week[start_weekday], None)[0])
            state['reconciliation'] = {'date': week[start_weekday + 1].strftime('%Y%m%d')}
            for current in week[start_weekday + 1:]:
                self.assertFalse(reconciliation_plan(state, current, None)[0])
            day += timedelta(days=7)

    def test_invalid_reconciliation_state_keeps_cache_and_does_not_open_ledger(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            cache = root / 'cache'
            cache.mkdir()
            (cache / 'attempt.json').write_bytes(b'prior progress')
            path = cache / 'manifest.json'
            for invalid in ('{', '{"reconciliation":null}', '{"incremental":null}',
                            '{"reconciliation":[]}', '{"incremental":[]}',
                            '{"reconciliation":{"date":"2026-13-40"}}',
                            '{"reconciliation":{"date":"20261340"}}',
                            '{"reconciliation":{"date":"20261211"}}'):
                with self.subTest(invalid=invalid):
                    path.write_text(invalid)
                    result, outputs, summary, log, ledger = self.invoke_weekly(root, '2026-12-10')
                    self.assertEqual((result, ledger), (1, 0))
                    self.assertEqual(log.splitlines(), ['RECONCILE_STATE_INVALID'])
                    self.assertIn('RECONCILE_STATE_INVALID', summary)
                    self.assertIn('outcome=FAILED\n', outputs)
                    self.assertEqual(path.read_text(), invalid)
                    self.assertEqual((cache / 'attempt.json').read_bytes(), b'prior progress')

    def test_weekly_start_resumes_after_daily_cap(self):
        class CappedClient(FakeClient):
            def get(self, endpoint, params, **kwargs):
                if self.calls == 2:
                    raise ValueError('DAILY_CALL_CAP')
                return super().get(endpoint, params, **kwargs)

        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            out = root / 'cache'
            collect(client(), out, DATE)
            thursday = CappedClient(count=301)
            result, outputs, _, log, _ = self.invoke_weekly(root, '2026-12-10', fake=thursday)
            self.assertEqual(result, 0)
            self.assertIn('outcome=PAUSED\n', outputs)
            self.assertIn('RECONCILE_FIRST_START', log.splitlines())
            self.assertTrue(manifest(out)['incremental']['full_scan'])
            self.assertEqual(manifest(out)['catalogs']['prec']['increments'][-1]['next_page'], 3)

            friday = client()
            result, outputs, _, log, _ = self.invoke_weekly(root, '2026-12-11', fake=friday)
            self.assertEqual(result, 0)
            self.assertIn('reconcile_mode=true\n', outputs)
            self.assertIn('outcome=RECONCILED\n', outputs)
            self.assertNotIn('RECONCILE_FIRST_START', log)
            self.assertEqual(manifest(out)['reconciliation']['date'], '20261211')
            self.assertEqual((thursday.details, friday.details), (0, 0))
            verify_cache(out, manifest(out))

    def test_new_id_after_overlap_resets_streak(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            collect(client(501), out, DATE)
            c = client(501)
            c.rows.insert(100, {**PREC, '판례일련번호': '9999', '사건번호': '2099두9999'})
            self.assertTrue(collect(c, out, NEXT, incremental=True))
            m = manifest(out)
            self.assertEqual(m['catalogs']['prec']['increments'][-1]['next_page'], 5)
            self.assertTrue(any(d['id'] == '9999' for d in m['documents']))
            verify_cache(out, m)

    def test_full_scan_finds_late_insert_changed_and_disappeared_then_refreshes(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            collect(client(), out, DATE)
            c = client()
            removed = c.rows.pop(250)['판례일련번호']
            c.rows.append({**PREC, '판례일련번호': '9999', '사건번호': '2099두9999'})
            c.rows[0]['사건명'] = '합성 변경 사건명'
            self.assertEqual(run(out, 'all', 1000, lambda _: c, date=NEXT, reconcile=True), 'RECONCILED')
            self.assertEqual(c.details, 0)
            m = manifest(out)
            self.assertEqual(m['reconciliation']['catalogs']['prec'],
                {'new_missing': 1, 'disappeared': 1, 'metadata_changed': 1, 'list_calls': 4})
            self.assertTrue(any(d['id'] == removed for d in m['documents']))
            verify_cache(out, m)
            c2 = client()
            c2.rows = c.rows
            self.assertTrue(collect(c2, out, NEXT, incremental=True))
            self.assertEqual(c2.details, 2)  # one metadata refresh and one missing ID
            m = manifest(out)
            self.assertEqual(m['completeness'], 'reconciled:' + NEXT)
            self.assertEqual(len(m['reconciliation']['changed']), 1)
            verify_cache(out, m)

    def test_refresh_failure_preserves_old_and_daily_cap_survives_restart(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            collect(client(3), out, DATE)
            before = {d['id']: (out/d['path']).read_bytes() for d in manifest(out)['documents'] if d['target']=='prec'}
            c = client(3)
            for r in c.rows: r['사건명'] = '변경된 합성 제목'
            collect(c, out, NEXT, incremental=True, reconcile=True)
            failing = FakeClient(count=3, detail={**PREC, '사건번호':'2099두99999'})
            collect(failing, out, NEXT, incremental=True, refresh_limit=1)
            m = manifest(out)
            self.assertEqual(m['refresh_budget']['attempts'], 1)
            self.assertEqual(sum('refresh_row' in d for d in m['documents']), 3)
            self.assertEqual({d['id']: (out/d['path']).read_bytes() for d in m['documents'] if d['target']=='prec'}, before)
            c = client(3)
            collect(c, out, NEXT, incremental=True, refresh_limit=1)
            self.assertEqual(c.details, 0)
            collect(client(3), out, '20261017', incremental=True, refresh_limit=1)
            self.assertEqual(manifest(out)['refresh_budget']['attempts'], 1)
            verify_cache(out, manifest(out))

    def test_full_scan_resume_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            collect(client(), out, DATE)
            c = client()
            collect(c, out, NEXT, incremental=True, reconcile=True,
                    stop=lambda: 'TIME_BUDGET' if c.calls else None)
            verify_cache(out, manifest(out))
            c = client()
            self.assertTrue(collect(c, out, NEXT, incremental=True, reconcile=True))
            self.assertEqual(c.details, 0)
            m=manifest(out)
            m['documents'][0]['row'] = {**m['documents'][0]['row'], '사건명':'not in any listing'}
            with self.assertRaisesRegex(ValueError, 'CACHE_ID_DUPLICATE_OR_MISMATCH'):
                verify_cache(out, m)

    def test_release_metadata_contains_counts_changed_and_pending(self):
        from release_info import build
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            collect(client(1), out, DATE)
            c = client(1)
            c.rows[0]['사건명'] = '변경된 합성 제목'
            collect(c, out, NEXT, incremental=True, reconcile=True)
            info = build(out, out/'manifest.json', 'precedent-summary-raw')
            self.assertEqual(info['completeness'], 'reconciled:' + NEXT)
            self.assertEqual(info['refresh_pending'], 1)
            c2=client(1); c2.rows=c.rows
            collect(c2, out, NEXT, incremental=True)
            info = build(out, out/'manifest.json', 'precedent-summary-raw')
            self.assertEqual(info['refresh_pending'], 0)
            self.assertEqual(len(info['changed']), 1)

    def test_nondefault_overlap_limit(self):
        with tempfile.TemporaryDirectory() as t:
            out=Path(t)
            collect(client(501), out, DATE)
            c=client(501)
            collect(c, out, NEXT, incremental=True, overlap_limit=3)
            m=manifest(out)
            self.assertEqual(m['catalogs']['prec']['increments'][-1]['next_page'], 4)
            verify_cache(out,m)

    def test_versioned_summary_interruption_recovery(self):
        from bblove_precedent_collect import discard_unrecorded
        with tempfile.TemporaryDirectory() as t:
            out=Path(t)
            collect(client(1), out, DATE)
            m=manifest(out)
            old=out/'summaries/prec/1.json'
            # Before manifest commit the new version is an orphan, and the old file stays.
            new=out/('summaries/prec/1-r'+'a'*64+'.json')
            new.write_bytes(b'new synthetic orphan')
            discard_unrecorded(out,m)
            self.assertTrue(old.exists()); self.assertFalse(new.exists())
            verify_cache(out,m)

    def test_refresh_failed_once_retries_next_day_and_same_hash_is_not_changed(self):
        with tempfile.TemporaryDirectory() as t:
            out=Path(t)
            collect(client(1), out, DATE)
            c=client(1)
            # Court remains list metadata: raw detail can be byte-identical after a listing correction.
            c.rows[0]['법원명']='서울고등법원'
            collect(c,out,NEXT,incremental=True,reconcile=True)
            original=client(1)
            collect(original,out,NEXT,incremental=True)
            m=manifest(out)
            self.assertEqual(m['reconciliation']['changed'],[])
            self.assertEqual(sum('refresh_row' in d for d in m['documents']),0)
            verify_cache(out,m)

from contextlib import redirect_stdout
import io
import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / part) for part in ('src', 'scripts')]

import bblove_law_all as law
from bblove_admrul import admrul_daily_ceiling
from bblove_extra_collect import (COLLECTION_SECONDS, REQUEST_INTERVAL_SECONDS, Checkpoint,
                                 ExtraClient, SCHEMAS, collect, extra_daily_ceiling)
from bblove_precedent_collect import precedent_daily_ceiling
from bblove_tax_p2_collect import PilotBlocked
from collect_extra import main, package, summaries, verify


CREDENTIAL = 'fake-offline-law-credential'


def listing(target, ids, total=None):
    schema = SCHEMAS[target]
    return {schema.list_root: {'totalCnt': len(ids) if total is None else total, schema.rows: [
        {schema.serial: sid, schema.list_date: f'2026.01.{int(sid):02}',
         schema.number: f'가-{sid}', schema.title: '시험 제목'}
        for sid in ids
    ]}}


def detail(target, sid, **fields):
    schema = SCHEMAS[target]
    return {schema.detail_root: {schema.serial: sid, schema.detail_date: '20260101',
                                 schema.number: f'가-{sid}', schema.title: '시험 제목',
                                 **{key: '본문' for key in schema.body}, **fields}}


def raw_bytes(doc):
    return doc if isinstance(doc, bytes) else json.dumps(doc, ensure_ascii=False, indent=1).encode()


class Transport:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.calls = []

    def __call__(self, request, timeout):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        self.calls.append((url.path.split('/')[-1], params['target'][0], params.get('ID', [None])[0]))
        answer = next(self.answers)
        response = io.BytesIO(raw_bytes(answer))
        response.status = 200
        response.headers = {'Content-Type': 'application/json'}
        return response


class Extra(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / 'checkpoint'
        delay = patch.object(law.time, 'sleep')
        delay.start()
        self.addCleanup(delay.stop)

    def run_collect(self, answers, limit=1500):
        transport = Transport(answers)
        daily = law.DailyCalls(self.out, limit, filename='daily-calls-extra.json', ceiling=extra_daily_ceiling)
        client = law.Client(CREDENTIAL, daily=daily, transport=transport)
        client.interval = 0
        with patch('bblove_extra_collect.TARGETS', tuple(SCHEMAS)):
            return collect(client, self.out), transport.calls

    def test_collect_logs_catalog_failure_without_source_data(self):
        transport = Transport([listing('detc', ['01'], total=2)])
        summary = self.root / 'summary'
        output = io.StringIO()
        with patch.dict(os.environ, {'LAW_OC': CREDENTIAL, 'GITHUB_STEP_SUMMARY': str(summary),
                                     'COLLECT_KST_DAY': ''}), patch(
                'collect_extra.collector_daily_calls', return_value=law.DailyCalls(self.out, 10)), patch(
                'collect_extra.ExtraClient', side_effect=lambda *args, **kwargs:
                ExtraClient(*args, transport=transport, **kwargs)), patch(
                'bblove_extra_collect.TARGETS', ('detc',)), redirect_stdout(output):
            self.assertEqual(main(['collect', '--out', str(self.out)]), 1)
        message = 'EXTRA_COLLECT_FAILED:EXTRA_CATALOG_TOTAL_MISMATCH 0 0 0 0 1 0'
        self.assertTrue(output.getvalue().endswith(message + '\n'))
        self.assertIn(message, summary.read_text())
        self.assertEqual(transport.calls, [('lawSearch.do', 'detc', None)])

    def test_collect_logs_only_fixed_codes_even_if_summary_is_unwritable(self):
        output = io.StringIO()
        for error, reason in ((ValueError('SOURCE_TEXT_IS_NOT_A_CODE'), 'INVALID_VALUE'),
                              (OSError('private/path'), 'IO_ERROR'),
                              (RecursionError('source text'), 'NESTING_LIMIT')):
            with self.subTest(reason=reason), patch.dict(
                    os.environ, {'GITHUB_STEP_SUMMARY': str(self.root)}), patch(
                    'collect_extra.run_collection', side_effect=error), redirect_stdout(output):
                self.assertEqual(main(['collect', '--out', str(self.out)]), 1)
        self.assertEqual(output.getvalue().splitlines(), [
            f'EXTRA_COLLECT_FAILED:{reason} 0 0 0 0 0 0'
            for reason in ('INVALID_VALUE', 'IO_ERROR', 'NESTING_LIMIT')
        ])

    def test_cap_and_resume_preserve_exact_bytes_in_order(self):
        doc = detail('expc', '02')
        result, calls = self.run_collect([listing('expc', ['01', '02']), doc], limit=2)
        self.assertEqual(result, 'DAILY_CALL_CAP')
        self.assertEqual(calls, [('lawSearch.do', 'expc', None), ('lawService.do', 'expc', '02')])
        partial = self.root / 'partial'
        manifest = package(self.out, partial, self.root / 'scan-partial')
        self.assertFalse(manifest['complete'])
        self.assertEqual(manifest['targets']['expc']['remaining'], 1)
        with zipfile.ZipFile(partial / 'expc.zip') as zipfile_:
            self.assertEqual(zipfile_.read('raw/02.json'), raw_bytes(doc))
            self.assertEqual(json.loads(zipfile_.read('records.jsonl'))['id'], '02')

        result, calls = self.run_collect([
            detail('expc', '01'), listing('detc', ['01']), detail('detc', '01', 판시사항='', 결정요지='')
        ], limit=5)
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual(calls, [('lawService.do', 'expc', '01'), ('lawSearch.do', 'detc', None),
                                 ('lawService.do', 'detc', '01')])
        complete = self.root / 'complete'
        finished = package(self.out, complete, self.root / 'scan-complete')
        self.assertTrue(finished['targets']['expc']['complete'])
        self.assertTrue(finished['targets']['detc']['complete'])
        (complete / 'expc.zip').write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError, 'EXTRA_RELEASE_CHECKSUM_INVALID'):
            verify(complete)

    def test_retry_counts_at_cap_and_kst_midnight_resumes_unwritten_detail(self):
        before = datetime(2026, 11, 30, 23, 59, tzinfo=law.KST)
        after = datetime(2026, 12, 1, 0, 0, tzinfo=law.KST)
        with patch.object(law, 'now', return_value=before):
            result, calls = self.run_collect([listing('expc', ['01']), b'<html>Error</html>'], limit=2)
            self.assertEqual((result, len(calls)), ('DAILY_CALL_CAP', 2))
            self.assertEqual(Checkpoint(self.out, 'expc').counts()['failed'], 0)
        with patch.object(law, 'now', return_value=after):
            result, calls = self.run_collect([detail('expc', '01'), listing('detc', [])], limit=2)
            self.assertEqual((result, len(calls)), ('DETAILS_ATTEMPTED', 2))

    def test_extra_request_spacing_and_retry_backoff(self):
        transport = Transport([{}, *([b'not json'] * 3), {}])
        starts = []
        moment = 100.0

        def advance(seconds):
            nonlocal moment
            moment += seconds

        def send(request, timeout):
            starts.append(moment)
            return transport(request, timeout)

        with patch.object(law.time, 'monotonic', side_effect=lambda: moment), \
                patch.object(law.time, 'sleep', side_effect=advance):
            client = ExtraClient(CREDENTIAL, transport=send)
            self.assertEqual(client.interval, REQUEST_INTERVAL_SECONDS)
            self.assertEqual(client.interval, 1)
            self.assertEqual(client.deadline - moment, COLLECTION_SECONDS)
            self.assertGreater(COLLECTION_SECONDS, 3000 * client.interval + 32)
            client.get('lawSearch.do', {'target': 'expc'})
            client.get('lawService.do', {'target': 'expc', 'ID': '01'})
        self.assertEqual(starts, [100, 101, 103, 107, 115])

    def test_time_budget_resumes_without_requesting_saved_details(self):
        transport = Transport([listing('expc', ['01', '02']), detail('expc', '02')])
        moment = 100.0

        def advance(seconds):
            nonlocal moment
            moment += seconds

        with patch.object(law.time, 'monotonic', side_effect=lambda: moment), \
                patch.object(law.time, 'sleep', side_effect=advance), \
                patch('bblove_extra_collect.TARGETS', tuple(SCHEMAS)):
            client = ExtraClient(CREDENTIAL, seconds=34, transport=transport)
            self.assertEqual(collect(client, self.out), 'COLLECTION_BUDGET_EXHAUSTED')
        self.assertEqual(transport.calls, [('lawSearch.do', 'expc', None), ('lawService.do', 'expc', '02')])
        self.assertEqual(Checkpoint(self.out, 'expc').counts()['failed'], 0)
        result, calls = self.run_collect([detail('expc', '01'), listing('detc', [])])
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual(calls, [('lawService.do', 'expc', '01'), ('lawSearch.do', 'detc', None)])

    def test_list_count_mismatch_with_full_page_then_duplicate(self):
        with patch('bblove_extra_collect.PAGE_SIZE', 1):
            with self.assertRaisesRegex(ValueError, 'EXTRA_CATALOG_TOTAL_MISMATCH'):
                self.run_collect([listing('expc', ['01'], 2), listing('expc', ['01'], 2)])
            self.assertFalse(Checkpoint(self.out, 'expc').catalog_path.exists())

    def test_non_json_and_missing_keys_are_failed_without_files(self):
        bad = detail('expc', '02')
        del bad['ExpcService']['회답']
        transport = [listing('expc', ['01', '02']), bad, *([b'<html>Error</html>'] * 4), listing('detc', [])]
        self.run_collect(transport)
        checkpoint = Checkpoint(self.out, 'expc')
        self.assertEqual(checkpoint.errors, {'01': 'FAILED', '02': 'FAILED'})
        self.assertFalse((checkpoint.out / 'raw').exists())

    def test_privacy_gate_excludes_exactly_five_percent_and_halts_above(self):
        ids = [str(i) for i in range(1, 21)]
        pii = detail('expc', '20', 기타={'텍스트': '주소: user&#64;example.invalid'})
        self.run_collect([
            listing('expc', ids), pii, *(detail('expc', sid) for sid in reversed(ids[:-1])),
            listing('detc', ['01', '02']), detail('detc', '02', 전문='user@example.invalid'), detail('detc', '01')
        ])
        self.assertFalse(Checkpoint(self.out, 'expc').raw_path('20').exists())
        self.assertFalse(Checkpoint(self.out, 'detc').raw_path('02').exists())
        dest = self.root / 'release'
        released = package(self.out, dest, self.root / 'scan')['targets']
        self.assertEqual(released['expc']['count'], 19)
        self.assertEqual(released['expc']['excluded'], 1)
        self.assertTrue(released['detc']['halted'])
        self.assertFalse((dest / 'detc.zip').exists())
        self.assertEqual(summaries(self.out)['detc']['remaining'], 0)

    def test_downward_override_and_scheduled_budget(self):
        monday = date(2026, 11, 30)
        with patch.dict(os.environ, {'EXTRA_DAILY_CALLS': '3500', 'GITHUB_ACTIONS': 'false'}):
            daily = law.collector_daily_calls(self.out, 'extra', extra_daily_ceiling, 'EXTRA_DAILY_CALLS')
            self.assertEqual(daily.limit_on(monday), 2000)
            self.assertEqual(daily.path.name, 'daily-calls-extra.json')
        with patch.dict(os.environ, {'EXTRA_DAILY_CALLS': '50', 'GITHUB_ACTIONS': 'false'}):
            daily = law.collector_daily_calls(self.out, 'extra', extra_daily_ceiling, 'EXTRA_DAILY_CALLS')
            self.assertEqual(daily.limit_on(monday), 50)
        # MOLEG publishes no numerical daily limit. This is our own safety ceiling.
        for d in range(7):
            day = monday + timedelta(days=d)
            others = (law.law_daily_ceiling(day) if d in law.COLLECTION_WEEKDAYS['law'] else 0)
            others += precedent_daily_ceiling(day)
            if d in law.COLLECTION_WEEKDAYS['admrul']:
                others += admrul_daily_ceiling(day)
            self.assertEqual(extra_daily_ceiling(day), 2000 if d < 3 else 3000)
            total = others + (500 if d in law.HISTORY_WEEKDAYS else 0) + extra_daily_ceiling(day)
            self.assertEqual(total, (5800, 5900, 6100, 6800, 6500, 6500, 6500)[d])
            self.assertLessEqual(total, 6900)

    def test_public_ledger_reserves_upper_bound_across_delayed_and_manual_runs(self):
        thursday = datetime(2026, 12, 3, 13, tzinfo=law.KST)
        remote = law.GitHubDailyCalls('eugene-shin9/bblove-law-open', 'fixture-ref', 'fixture-token',
                                     tag='collector-daily-calls-extra', ceiling=extra_daily_ceiling)
        daily = law.DailyCalls(self.out, extra_daily_ceiling, remote, ceiling=extra_daily_ceiling)
        peer_values = dict(zip(remote.peers, (3500, 2600, 299)))
        with patch.object(law, 'now', return_value=thursday), \
                patch.object(remote, 'lookup', side_effect=lambda _, tag=None, **kw: (None, peer_values.get(tag, 0))), \
                patch.object(remote, 'publish', return_value='fixture-tag') as publish:
            daily.reserve(consume=True)
            self.assertEqual(daily.effective_limit(thursday.date()), 1)
            with self.assertRaisesRegex(PilotBlocked, 'DAILY_CALL_CAP'):
                daily.reserve(consume=True)
            self.assertEqual(daily.report(), 1)
            publish.assert_called_once_with(thursday.date(), 1, None, reserved=True)

    def test_public_ledger_grants_full_budget_in_kst_schedule_order(self):
        ledger = law.GitHubDailyCalls
        monday = date(2026, 11, 30)
        published = {}

        def lookup(remote, day, *, tag=None, ceiling=None):
            tag = tag or remote.TAG
            return (tag, published[day, tag]) if (day, tag) in published else (None, 0)

        def publish(remote, day, calls, previous, *, reserved=False):
            published[day, remote.TAG] = calls
            return remote.TAG

        with patch.object(ledger, 'lookup', autospec=True, side_effect=lookup), \
                patch.object(ledger, 'publish', autospec=True, side_effect=publish):
            for weekday, precedent_limit in enumerate((300, 100, 300, 3000, 3000, 3000, 3000)):
                day = monday + timedelta(days=weekday)
                with self.subTest(day=day):
                    schedule = []
                    if weekday in law.COLLECTION_WEEKDAYS['law']:
                        schedule.append((time(1, 20), '', law.law_daily_ceiling, 3500))
                    if weekday in law.COLLECTION_WEEKDAYS['admrul']:
                        schedule.append((time(2, 47), '-admrul', admrul_daily_ceiling, 300))
                    schedule.extend((
                        (time(13, 15), '-extra', extra_daily_ceiling, 2000 if weekday < 3 else 3000),
                        (time(22, 40), '-prec', precedent_daily_ceiling, precedent_limit),
                    ))
                    for start, suffix, ceiling, expected in schedule:
                        tag = ledger.TAG + suffix
                        remote = ledger('eugene-shin9/bblove-law-open', 'fixture-ref', 'fixture-token',
                                        tag=tag, ceiling=ceiling)
                        daily = law.DailyCalls(self.out / tag, ceiling, remote, ceiling=ceiling)
                        with patch.object(law, 'now', return_value=datetime.combine(day, start, law.KST)):
                            daily.reserve(expected)
                        self.assertEqual(daily.effective_limit(day), expected, tag)
                        remote.record(day, expected)
                        remote.settle()
                    history = 500 if weekday in law.HISTORY_WEEKDAYS else 0
                    self.assertLessEqual(sum(published[day, ledger.TAG + suffix]
                                             for _, suffix, _, _ in schedule) + history, 6900)


if __name__ == '__main__':
    unittest.main()

from contextlib import nullcontext, redirect_stdout
import io
import json
import os
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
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
from bblove_extra_collect import (COLLECTION_SECONDS, EXTRA_DIAGNOSTIC_DEFAULTS,
                                 LEGACY_FAILURE_REASON, OUTAGE_DAYS_FILE, REQUEST_INTERVAL_SECONDS,
                                 Checkpoint, DetailRun, ExtraClient, SCHEMAS,
                                 collect, extra_daily_ceiling)
from bblove_precedent_collect import precedent_daily_ceiling
from bblove_tax_p2_collect import PilotBlocked
from collect_extra import main, next_work_day, package, report, run_collection, summaries, verify
from extra_release_resume import DISCARD_FILE, restore


CREDENTIAL = 'fake-offline-law-credential'
TODAY = date(2026, 12, 6)
TOMORROW = TODAY + timedelta(days=1)
MISSING_ROOT = 'EXTRA_OBJECT_MISSING'
RETRIES_EXHAUSTED = 'REQUEST_FAILED_AFTER_RETRIES'
HTML_ERRORS = [b'<html>Error</html>'] * 4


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
        self.list_pages = []

    def __call__(self, request, timeout):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        self.calls.append((url.path.split('/')[-1], params['target'][0], params.get('ID', [None])[0]))
        if 'page' in params:
            self.list_pages.append(int(params['page'][0]))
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

    def run_collect(self, answers, limit=1500, *, day=None, stopped=None):
        transport = Transport(answers)
        daily = law.DailyCalls(self.out, limit, filename='daily-calls-extra.json', ceiling=extra_daily_ceiling)
        client = law.Client(CREDENTIAL, daily=daily, transport=transport)
        client.interval = 0
        clock = nullcontext()
        if day is not None:
            clock = patch.object(law, 'now', return_value=datetime.combine(day, time(), law.KST))
        with clock, patch('bblove_extra_collect.TARGETS', tuple(SCHEMAS)):
            return collect(client, self.out, day, stopped=stopped), transport.calls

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

    def test_bad_list_rows_keep_ids_and_page_progress_across_restart(self):
        schema = SCHEMAS['detc']
        first = listing('detc', ['01', '02', '03', '04'], total=8)
        rows = first[schema.list_root][schema.rows]
        rows[0][schema.list_date] = ''
        del rows[1][schema.list_date]
        rows[2][schema.list_date] = 20260101
        rows[3][schema.serial] = 'bad-id'
        second = listing('detc', ['05', '06', '07', '08'], total=8)
        rows = second[schema.list_root][schema.rows]
        for row, value in zip(rows, ('20260231', '9999-99-99', '9999. 9. 9.')):
            row[schema.list_date] = value
        rows[3][schema.title] = ''
        transport = Transport([first, {schema.list_root: {'totalCnt': 8, schema.rows: 0}}])
        with patch('bblove_extra_collect.PAGE_SIZE', 4):
            with self.assertRaisesRegex(ValueError, 'EXTRA_LIST_ROWS_INVALID'):
                Checkpoint(self.out, 'detc').fetch_catalog(law.Client(CREDENTIAL, transport=transport))
            self.assertEqual(transport.list_pages, [1, 2])
            checkpoint = Checkpoint(self.out, 'detc')
            self.assertEqual(checkpoint.page, 2)
            self.assertEqual(checkpoint.ids, {'01': None, '02': None, '03': None})
            self.assertEqual(checkpoint.counts()['list_date_invalid'], 3)

            order = ('07', '08', '06', '05', '03', '02', '01')
            resumed = Transport([second, *(detail('detc', sid) for sid in order)])
            with patch('bblove_extra_collect.TARGETS', ('detc',)):
                self.assertEqual(collect(law.Client(CREDENTIAL, transport=resumed), self.out), 'DETAILS_ATTEMPTED')
            self.assertEqual(resumed.list_pages, [2])
            self.assertEqual([sid for _, _, sid in resumed.calls[1:]], list(order))
            checkpoint = Checkpoint(self.out, 'detc')
            self.assertTrue(checkpoint.listed)
            self.assertEqual(checkpoint.ids, {
                '01': None, '02': None, '03': None, '05': None, '06': None, '07': '9999-09-09', '08': '2026-01-08'
            })
            counts = checkpoint.counts()
            self.assertEqual((counts['list_row_invalid'], counts['list_serial_invalid']), (1, 1))
            self.assertEqual((counts['received'], counts['remaining']), (7, 1))
            self.assertEqual(counts['list_date_shapes'], {
                '(빈 값)': 1, '(없음)': 1, '(숫자형)': 1, '99999999': 1, '9999-99-99': 1
            })
            self.assertEqual(counts['list_date_invalid'], sum(counts['list_date_shapes'].values()))
            Checkpoint(self.out, 'expc').fetch_catalog(law.Client(CREDENTIAL, transport=Transport([listing('expc', [])])))
            today = date(2026, 12, 6)
            with patch('bblove_treaty_collect.TreatyCheckpoint.next_work_day', return_value=today + timedelta(days=1)):
                self.assertEqual(next_work_day(self.out, today), today)

    def test_date_shape_logging_masks_truncates_and_counts_overflow(self):
        schema = SCHEMAS['expc']
        doc = listing('expc', [str(n) for n in range(1, 24)])
        rows = doc[schema.list_root][schema.rows]
        rows[0][schema.list_date] = '한글 Source42! ' * 4
        for index, row in enumerate(rows[1:]):
            row[schema.list_date] = ''.join('.' if index & (1 << bit) else '-' for bit in range(5))
        Checkpoint(self.out, 'expc').fetch_catalog(law.Client(CREDENTIAL, transport=Transport([doc])))
        output = io.StringIO()
        with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(self.root / 'summary')}), redirect_stdout(output):
            report(self.out)
        line, = output.getvalue().splitlines()
        prefix, _, payload = line.partition(' ')
        self.assertEqual(prefix, 'EXTRA_LIST_DATE_SHAPES')
        shapes = json.loads(payload)['expc']
        self.assertEqual(len(shapes), 21)
        self.assertEqual(shapes['가가_aaaaaa99!_가가_aaaa'], 1)
        self.assertEqual(shapes['(그 밖)'], 3)
        self.assertEqual(sum(shapes.values()), 23)
        self.assertNotIn('Source', line)
        self.assertNotIn('한글', line)

    def test_missing_detail_date_round_trips_with_normal_records_unchanged(self):
        valid = detail('expc', '01', 해석일자='2026.01.01')
        invalid = detail('expc', '02', 해석일자='20260231')
        rejected = detail('expc', '03', 해석일자=None, 안건명='')
        self.run_collect([listing('expc', ['01', '02', '03']), rejected, invalid, valid, listing('detc', [])])
        checkpoint = Checkpoint(self.out, 'expc')
        self.assertEqual(checkpoint.errors, {'03': 'FAILED'})
        self.assertEqual(json.loads(checkpoint.catalog_path.read_bytes())['detail_date_missing'], 1)
        dest = self.root / 'release'
        row = package(self.out, dest, self.root / 'scan')['targets']['expc']
        self.assertEqual((row['received'], row['failed'], row['detail_date_missing']), (2, 1, 1))
        with zipfile.ZipFile(dest / 'expc.zip') as bundle:
            self.assertEqual(bundle.read('raw/01.json'), raw_bytes(valid))
            self.assertEqual(bundle.read('raw/02.json'), raw_bytes(invalid))
            normal_line, missing_line = bundle.read('records.jsonl').splitlines()
            self.assertEqual(normal_line, ('{"body":{"이유":"본문","질의요지":"본문","회답":"본문"},'
                                           '"date":"2026-01-01","id":"01","number":"가-01",'
                                           '"target":"expc","title":"시험 제목"}').encode())
            self.assertIsNone(json.loads(missing_line)['date'])
        restored = self.root / 'restored'
        restore(restored, dest, 'fixture', verify, summaries)
        self.assertEqual(summaries(restored), summaries(self.out))
        self.assertEqual(Checkpoint(restored, 'expc').read('02'), (raw_bytes(invalid), json.loads(missing_line)))

    def test_detail_date_count_recovers_if_interrupted_after_raw_write(self):
        schema = SCHEMAS['expc']
        doc = detail('expc', '01')
        del doc[schema.detail_root][schema.detail_date]
        checkpoint = Checkpoint(self.out, 'expc')
        client = law.Client(CREDENTIAL, transport=Transport([listing('expc', ['01']), doc]))
        checkpoint.fetch_catalog(client)
        save_catalog = checkpoint.save_catalog
        def interrupt_final_save(**pending):
            if not pending:
                raise OSError('fixture')
            save_catalog(**pending)

        with patch.object(checkpoint, 'save_catalog', side_effect=interrupt_final_save):
            with self.assertRaises(OSError):
                checkpoint.fetch_details(client, TODAY, DetailRun())
        resumed = Checkpoint(self.out, 'expc')
        resumed.fetch_details(law.Client(CREDENTIAL, transport=Transport([])), TODAY, DetailRun())
        self.assertEqual((resumed.counts()['received'], resumed.counts()['detail_date_missing']), (1, 1))

    def test_interrupted_undated_detail_recovers_in_all_four_retry_outcomes(self):
        target, sid = 'expc', '01'
        schema = SCHEMAS[target]
        undated = detail(target, sid)
        del undated[schema.detail_root][schema.detail_date]
        cases = (
            ('failed', detail(target, sid, **{schema.title: ''}), (0, 1, 0, 0)),
            ('excluded', detail(target, sid, extras='user@example.invalid'), (0, 0, 1, 0)),
            ('dated', detail(target, sid), (1, 0, 0, 0)),
            ('undated', undated, (1, 0, 0, 1)),
        )
        for name, doc, expected in cases:
            with self.subTest(case=name):
                out = self.root / name
                cp = Checkpoint(out, target)
                cp.fetch_catalog(law.Client(CREDENTIAL, transport=Transport([listing(target, [sid])])))
                with patch('bblove_extra_collect.write_raw', side_effect=OSError('fixture')):
                    with self.assertRaises(OSError):
                        cp.fetch_details(law.Client(CREDENTIAL, transport=Transport([undated])), TODAY, DetailRun())
                self.assertEqual(Checkpoint(out, target).pending_detail, sid)
                if name == 'dated':
                    with patch('bblove_extra_collect.write_raw', side_effect=OSError('fixture')):
                        with self.assertRaises(OSError):
                            Checkpoint(out, target).fetch_details(
                                law.Client(CREDENTIAL, transport=Transport([doc])), TODAY, DetailRun())
                    self.assertIsNone(Checkpoint(out, target).pending_detail)
                Checkpoint(out, target).fetch_details(law.Client(CREDENTIAL, transport=Transport([doc])), TODAY, DetailRun())
                cp = Checkpoint(out, target)
                self.assertIsNone(cp.pending_detail)
                self.assertNotIn('pending_detail_date_missing', json.loads(cp.catalog_path.read_bytes()))
                row = cp.counts()
                fields = ('received', 'failed', 'excluded', 'detail_date_missing')
                self.assertEqual(tuple(row[key] for key in fields), expected)
                self.assertEqual(row['remaining'], 0)
                with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(self.root / 'summary')}):
                    report(out)
                manifest = package(out, self.root / f'release-{name}', self.root / f'scan-{name}')
                self.assertEqual(tuple(manifest['targets'][target][key] for key in fields), expected)

    def test_pending_outcome_is_loadable_if_clearing_the_marker_was_interrupted(self):
        cp = Checkpoint(self.out, 'detc')
        cp.fetch_catalog(law.Client(CREDENTIAL, transport=Transport([listing('detc', ['01'])])))
        cp.save_catalog(pending_detail_date_missing='01')
        with patch.object(cp, 'save_catalog', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                cp.record('01', 'FAILED')
        recovered = Checkpoint(self.out, 'detc')
        self.assertIsNone(recovered.pending_detail)
        self.assertEqual(recovered.counts()['failed'], 1)
        self.assertEqual(recovered.counts()['detail_date_missing'], 0)

    def test_old_release_with_stale_pending_marker_and_dated_raw_restores_unchanged(self):
        cp = Checkpoint(self.out, 'detc')
        cp.fetch_catalog(law.Client(CREDENTIAL, transport=Transport([listing('detc', ['01'])])))
        cp.save_catalog(pending_detail_date_missing='01')
        law.write_raw(cp.raw_path('01'), raw_bytes(detail('detc', '01')))
        dest = self.root / 'old-stale-marker'
        row = package(self.out, dest, self.root / 'scan')['targets']['detc']
        self.assertEqual(row['detail_date_missing'], 1)
        recovered = self.root / 'recovered'
        restore(recovered, dest, 'fixture', verify, summaries)
        self.assertEqual(summaries(recovered), summaries(self.out))
        self.assertEqual(Checkpoint(recovered, 'detc').read('01')[1]['date'], '2026-01-01')

    def make_discard_release(self):
        self.run_collect([listing('expc', ['01']), detail('expc', '01'),
                          listing('detc', ['02']), detail('detc', '02')])
        dest = self.root / 'release'
        package(self.out, dest, self.root / 'scan')
        return dest

    def test_resume_recovers_only_the_bad_target_from_validated_release(self):
        dest = self.make_discard_release()
        baseline = self.root / 'clean-restore'
        restore(baseline, dest, 'fixture', verify, summaries)
        cases = (
            (b'{"total": 1, "page": 1, "ids": {"01": null}}', 'EXTRA_CHECKPOINT_INVALID'),
            (b'{"total": 1, "page": 2, "ids": {"01": null}, "pending_detail_date_missing": "02"}',
             'EXTRA_CHECKPOINT_INVALID'),
            (b'{"total": 1, "page": 2}', 'LOOKUP_ERROR'),
            (b'{"total": ', 'JSON_INVALID'),
        )
        for index, (data, reason) in enumerate(cases):
            with self.subTest(reason=reason, case=index):
                local = self.root / f'bad-{index}'
                catalog = local / 'expc/catalog.json'
                law.write_raw(catalog, data)
                law.write_raw(local / 'expc/raw/09.json', b'{}')
                # The other cache has less progress than the Release. Keep it too.
                other = local / 'detc/catalog.json'
                law.save(other, {'total': 0, 'page': 1, 'ids': {}})
                ledger = local / 'daily-calls-extra.json'
                law.write_raw(ledger, b'{"fixture":1}')
                kept = {path: path.read_bytes() for path in (other, ledger)}
                summary = local / 'summary'
                outputs = local / 'outputs'
                sha = 'a' * 40
                response = 'extra-20261206-r1-a1-partial\t2026-12-06T00:00:00+00:00'
                def gh(args):
                    if args[0] == 'api':
                        return response
                    stage = Path(args[args.index('--dir') + 1])
                    for asset in dest.iterdir():
                        law.write_raw(stage / asset.name, asset.read_bytes())
                log = io.StringIO()
                with patch.dict(os.environ, {'GITHUB_SHA': sha, 'GITHUB_REPOSITORY': 'fixture/offline',
                                            'GITHUB_STEP_SUMMARY': str(summary), 'GITHUB_OUTPUT': str(outputs)}), patch(
                        'extra_release_resume.gh', side_effect=gh), redirect_stdout(log):
                    self.assertEqual(main(['resume', '--out', str(local)]), 0)
                line = f'EXTRA_LOCAL_CHECKPOINT_DISCARDED expc {reason} 1'
                self.assertEqual(log.getvalue().splitlines(), [line])
                self.assertIn(line, summary.read_text())
                self.assertEqual(outputs.read_text(), 'discarded=true\n')
                self.assertEqual(summaries(local)['expc'], summaries(baseline)['expc'])
                self.assertEqual({path: path.read_bytes() for path in kept}, kept)
                self.assertFalse((local / 'expc/raw/09.json').exists())
                self.assertEqual(json.loads((local / DISCARD_FILE).read_bytes()),
                                 {'expc': {'sha': sha, 'count': 1}})

    def test_resume_refuses_unsafe_discards_and_retries_after_code_change(self):
        dest = self.make_discard_release()
        bad = b'{"total":'
        local = self.root / 'local'
        catalog = local / 'expc/catalog.json'
        receipt = local / DISCARD_FILE
        sha = 'a' * 40
        law.write_raw(catalog, bad)
        law.save(receipt, {'expc': {'sha': sha, 'count': 0}})
        with patch.dict(os.environ, {'GITHUB_SHA': sha}):
            with self.assertRaisesRegex(ValueError, '^RESUME_SOURCE_INVALID$'):
                restore(local, dest, 'fixture', verify, summaries)
        self.assertEqual(catalog.read_bytes(), bad)
        with patch.dict(os.environ, {'GITHUB_SHA': 'b' * 40}):
            for source, check in ((None, verify), (dest, lambda _: verify(self.root / 'missing'))):
                with self.subTest(source=source), self.assertRaises((OSError, ValueError)):
                    restore(local, source, 'fixture', check, summaries)
                self.assertEqual(catalog.read_bytes(), bad)
            original = dest / 'manifest.json'
            manifest = json.loads(original.read_bytes())
            manifest['targets']['detc']['list_date_invalid'] += 1
            law.save(original, manifest)
            with self.assertRaisesRegex(ValueError, '^EXTRA_RESUME_STATE_INVALID$'):
                restore(local, dest, 'fixture', verify, summaries)
            self.assertEqual(catalog.read_bytes(), bad)
            manifest['targets']['detc']['list_date_invalid'] -= 1
            law.save(original, manifest)
            with patch('extra_release_resume.open_checkpoint', side_effect=OSError('fixture')):
                with self.assertRaises(OSError):
                    restore(local, dest, 'fixture', verify, summaries)
            raw = local / 'expc/raw'
            raw.mkdir()
            for index in range(3002):
                (raw / f'{index}.json').touch()
            with self.assertRaisesRegex(ValueError, '^RESUME_SOURCE_INVALID$'):
                restore(local, dest, 'fixture', verify, summaries)
            self.assertEqual(catalog.read_bytes(), bad)
            self.assertEqual(len(list(raw.iterdir())), 3002)
            self.assertEqual(json.loads(receipt.read_bytes()), {'expc': {'sha': sha, 'count': 0}})
            (raw / '0.json').unlink()
            with patch('extra_release_resume.save', side_effect=OSError('fixture')):
                with self.assertRaises(OSError):
                    restore(local, dest, 'fixture', verify, summaries)
            self.assertEqual(catalog.read_bytes(), bad)
            self.assertEqual(len(list(raw.iterdir())), 3001)
            with redirect_stdout(io.StringIO()):
                restore(local, dest, 'fixture', verify, summaries)
            self.assertEqual(summaries(local)['expc']['received'], 1)
            self.assertEqual(json.loads(receipt.read_bytes()), {'expc': {'sha': 'b' * 40, 'count': 3001}})

    def test_resume_passes_only_validated_local_data_after_rejecting_latest_release(self):
        dest = self.make_discard_release()
        assets = {path.name: path.read_bytes() for path in dest.iterdir()}
        tag = 'extra-20261206-r2-a1-partial'
        older = 'extra-20261205-r1-a1-partial'
        summary, outputs = self.root / 'summary', self.root / 'outputs'
        sha = 'a' * 40
        expected_rows = summaries(self.out)

        def snapshot(local):
            return {p.relative_to(local).as_posix(): p.read_bytes() for p in local.rglob('*') if p.is_file()}

        for case, local_state, outcome, diagnostic in (
            ('valid', 'healthy', 0, None),
            ('checksum', 'healthy', 0, 'EXTRA_RELEASE_CHECKSUM_INVALID'),
            ('missing-key', 'healthy', 0, 'RELEASE_VERIFY_FAILED'),
            ('missing-asset', 'healthy', 0, 'RELEASE_VERIFY_FAILED'),
            ('bad-zip', 'healthy', 0, 'RELEASE_VERIFY_FAILED'),
            ('summary', 'healthy', 0, 'EXTRA_RESUME_STATE_INVALID'),
            ('checksum', 'broken-catalog', 1, 'RESUME_NO_VALID_RELEASE'),
            ('checksum', 'broken-raw', 1, 'RESUME_NO_VALID_RELEASE'),
            ('checksum', 'empty', 1, 'RESUME_NO_VALID_RELEASE'),
            ('download-error', 'healthy', 1, 'RESUME_SOURCE_INVALID'),
            ('download-timeout', 'healthy', 1, 'RESUME_SOURCE_INVALID'),
            ('missing-manifest', 'healthy', 1, 'RESUME_SOURCE_INVALID'),
            ('stage-io', 'healthy', 1, 'RESUME_SOURCE_INVALID'),
            ('valid', 'discarded-once', 1, 'RESUME_SOURCE_INVALID'),
        ):
            with self.subTest(case=case, local=local_state):
                local = self.root / f'{case}-{local_state}'
                if local_state == 'empty':
                    local.mkdir()
                else:
                    restore(local, dest, tag, verify, summaries)
                    law.save(local / 'published.json', expected_rows)
                    law.save(local / 'daily-calls-extra.json', {'fixture': 1})
                if local_state in ('broken-catalog', 'discarded-once'):
                    (local / 'expc/catalog.json').write_bytes(b'{')
                if local_state == 'broken-raw':
                    (local / 'expc/raw/01.json').write_bytes(b'{')
                if local_state == 'discarded-once':
                    law.save(local / DISCARD_FILE, {'expc': {'sha': sha, 'count': 1}})
                before = snapshot(local)
                summary.write_text('')
                outputs.write_text('')
                files = dict(assets)
                row = json.loads(files['manifest.json'])
                if case == 'checksum':
                    files['expc.zip'] = b'bad checksum'
                elif case == 'missing-key':
                    del row['targets']['expc']['received']
                elif case == 'missing-asset':
                    del files['expc.zip']
                elif case == 'bad-zip':
                    files['resume.zip'] = b'bad zip'
                    row['resume']['sha256'] = sha256(files['resume.zip']).hexdigest()
                elif case == 'summary':
                    row['targets']['expc']['list_date_invalid'] += 1
                files['manifest.json'] = raw_bytes(row)
                if case == 'missing-manifest':
                    del files['manifest.json']
                calls = []

                def gh(args):
                    calls.append(args)
                    if args[0] == 'api':
                        return f'{tag}\t2026-12-06T00:00:00Z\n{older}\t2026-12-05T00:00:00Z'
                    if case == 'download-error':
                        raise CalledProcessError(1, 'gh')
                    if case == 'download-timeout':
                        raise TimeoutExpired('gh', 900)
                    stage = Path(args[args.index('--dir') + 1])
                    for name, data in files.items():
                        law.write_raw(stage / name, data)

                stage_io = (patch('extra_release_resume.read_state', side_effect=PermissionError('fixture'))
                            if case == 'stage-io' else nullcontext())
                env = {'GITHUB_SHA': sha, 'GITHUB_REPOSITORY': 'fixture/offline',
                       'GITHUB_STEP_SUMMARY': str(summary), 'GITHUB_OUTPUT': str(outputs)}
                with patch.dict(os.environ, env, clear=True), patch('extra_release_resume.gh', side_effect=gh), \
                        stage_io, redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(main(['resume', '--out', str(local)]), outcome)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1][:3], ['release', 'download', tag])
                if outcome == 0 and diagnostic:
                    rejected = f'EXTRA_RELEASE_REJECTED {tag} {diagnostic}'
                    self.assertEqual(log.getvalue().splitlines(), [rejected, '::warning::EXTRA_RESUME_LOCAL_ONLY'])
                    self.assertIn(rejected, summary.read_text())
                    self.assertIn('EXTRA_RESUME_LOCAL_ONLY', summary.read_text())
                    self.assertEqual(outputs.read_text(), 'resume_source=local\n')
                    del before['published.json']
                else:
                    self.assertEqual(log.getvalue().splitlines(), [diagnostic] if diagnostic else [])
                    self.assertEqual(outputs.read_text(), '')
                self.assertEqual(snapshot(local), before)
                if case == 'checksum' and outcome == 0:
                    repackaged = package(local, self.root / 'repackaged', self.root / 'repackaged-scan')
                    self.assertEqual(repackaged['targets']['expc']['received'], expected_rows['expc']['received'])

    def test_resume_cannot_discard_targets_missing_from_release_or_halted(self):
        self.run_collect([listing('expc', ['01']), detail('expc', '01', extras='user@example.invalid'),
                          listing('detc', [])])
        dest = self.root / 'release'
        manifest = package(self.out, dest, self.root / 'scan')
        self.assertTrue(manifest['targets']['expc']['halted'])
        for target in ('expc', 'trty'):
            with self.subTest(target=target):
                self.assertNotIn(target, manifest['resume']['targets'])
                local = self.root / f'local-{target}'
                catalog = local / target / 'catalog.json'
                law.write_raw(catalog, b'[')
                with patch.dict(os.environ, {'GITHUB_SHA': 'c' * 40}):
                    with self.assertRaisesRegex(ValueError, '^RESUME_SOURCE_INVALID$'):
                        restore(local, dest, 'fixture', verify, summaries)
                self.assertEqual(catalog.read_bytes(), b'[')
                self.assertFalse((local / DISCARD_FILE).exists())

    def test_restore_release_without_diagnostics_in_manifest_or_checkpoint(self):
        for target in SCHEMAS:
            cp = Checkpoint(self.out, target)
            law.save(cp.catalog_path, {'total': 1, 'page': 2, 'ids': {'01': '2026-01-01'}})
            law.write_raw(cp.raw_path('01'), raw_bytes(detail(target, '01')))
        failed = Checkpoint(self.out, 'expc')
        law.save(failed.catalog_path, {'total': 2, 'page': 2, 'ids': {'01': None, '02': None}})
        law.save(failed.errors_path, {'02': 'FAILED'})

        def old_summaries(out):
            omitted = {'unreceived', 'unreceived_blank', *EXTRA_DIAGNOSTIC_DEFAULTS, 'catalog_checked', 'catalog_new_ids', 'catalog_observed_total', 'retry_pending', 'failed_reasons'}
            return {target: {key: value for key, value in row.items() if key not in omitted}
                    for target, row in summaries(out).items()}

        dest = self.root / 'old-release'
        with patch('collect_extra.summaries', side_effect=old_summaries):
            package(self.out, dest, self.root / 'scan')
        restored = self.root / 'restored'
        sources = restore(restored, dest, 'fixture', verify, summaries)
        for target in SCHEMAS:
            self.assertEqual(sources[target], 'Release fixture')
            row = summaries(restored)[target]
            self.assertEqual(row['received'], 1)
            self.assertEqual({key: row[key] for key in EXTRA_DIAGNOSTIC_DEFAULTS}, EXTRA_DIAGNOSTIC_DEFAULTS)
            self.assertEqual(row['retry_pending'], 0)
            self.assertEqual(row['failed_reasons'], {LEGACY_FAILURE_REASON: 1} if target == 'expc' else {})

    def test_non_json_is_retried_and_missing_fields_fail_without_files(self):
        bad = detail('expc', '02')
        del bad['ExpcService']['회답']
        transport = [listing('expc', ['01', '02']), bad, *([b'<html>Error</html>'] * 4), listing('detc', [])]
        self.run_collect(transport)
        checkpoint = Checkpoint(self.out, 'expc')
        self.assertEqual(checkpoint.errors, {'02': 'FAILED'})
        self.assertEqual(checkpoint.counts()['failed_reasons'], {'EXTRA_DETAIL_FIELDS_MISSING': 1})
        self.assertEqual(checkpoint.retries['01']['code'], RETRIES_EXHAUSTED)
        self.assertEqual(checkpoint.counts()['retry_pending'], 1)
        self.assertFalse((checkpoint.out / 'raw').exists())

    @patch.object(Checkpoint, 'refresh_catalog', lambda *_: None)  # isolate detail retry accounting
    def test_good_response_counts_retry_before_after_and_across_targets(self):
        cases = (
            (['01', '02'], [detail('expc', '02'), {}], [], [], '01'),
            (['01', '02'], [{}, detail('expc', '01')], [], [], '02'),
            (['01'], [{}], ['02'], [detail('detc', '02')], '01'),
        )
        for index, (expc, first, detc, second, sid) in enumerate(cases):
            with self.subTest(case=index):
                self.out = self.root / f'case-{index}'
                self.run_collect([listing('expc', expc), *first, listing('detc', detc), *second], day=TODAY)
                checkpoint = Checkpoint(self.out, 'expc')
                self.assertEqual(checkpoint.retries, {sid: {'count': 1, 'code': MISSING_ROOT,
                                                            'day': TODAY.isoformat()}})
                self.assertNotIn(sid, checkpoint.errors)
                self.assertEqual(checkpoint.counts()['retry_pending'], 1)
                self.assertEqual(checkpoint.counts()['remaining'], 1)
                for _ in range(3):
                    self.assertEqual(self.run_collect([], day=TODAY)[1], [])
                self.assertEqual(Checkpoint(self.out, 'expc').retries, checkpoint.retries)
                result, calls = self.run_collect([detail('expc', sid)], day=TOMORROW)
                self.assertEqual(result, 'DETAILS_ATTEMPTED')
                self.assertEqual(calls, [('lawService.do', 'expc', sid)])
                checkpoint = Checkpoint(self.out, 'expc')
                self.assertTrue(checkpoint.raw_path(sid).is_file())
                self.assertEqual(checkpoint.retries, {})
                self.assertEqual(json.loads(checkpoint.detail_state_path.read_bytes())['retries'], {})

    @patch.object(Checkpoint, 'refresh_catalog', lambda *_: None)  # isolate detail retry accounting
    def test_third_counted_day_fails_with_last_code_and_no_detail(self):
        self.run_collect([listing('expc', ['01', '02', '03', '04']), {}, detail('expc', '03')],
                         limit=3, day=TODAY)
        self.run_collect([{}, detail('expc', '02')], limit=2, day=TOMORROW)
        checkpoint = Checkpoint(self.out, 'expc')
        self.assertEqual(checkpoint.retries['04']['count'], 2)
        day_three = TODAY + timedelta(days=4)
        result, calls = self.run_collect([*HTML_ERRORS, detail('expc', '01')], limit=5, day=day_three)
        self.assertEqual((result, len(calls)), ('DAILY_CALL_CAP', 5))
        checkpoint = Checkpoint(self.out, 'expc')
        self.assertFalse(checkpoint.raw_path('04').exists())
        self.assertEqual(checkpoint.errors, {'04': 'FAILED'})
        self.assertEqual(checkpoint.counts()['retry_pending'], 0)
        self.assertEqual(checkpoint.counts()['remaining'], 0)
        self.assertEqual(checkpoint.counts()['failed_reasons'], {RETRIES_EXHAUSTED: 1})

    @patch.object(Checkpoint, 'refresh_catalog', lambda *_: None)  # isolate detail retry accounting
    def test_no_response_counts_only_from_third_distinct_outage_day(self):
        history = self.out / OUTAGE_DAYS_FILE
        result, _ = self.run_collect([listing('expc', ['01']), {}], limit=2, day=TODAY)
        self.assertEqual(result, 'DAILY_CALL_CAP')
        self.assertEqual(Checkpoint(self.out, 'expc').retries, {})
        result, calls = self.run_collect([{}, listing('detc', [])], day=TODAY)
        self.assertEqual((result, len(calls)), ('DETAILS_ATTEMPTED', 2))
        self.assertEqual(json.loads(history.read_bytes()), [TODAY.isoformat()])
        self.run_collect([{}], day=TOMORROW)
        self.assertEqual(Checkpoint(self.out, 'expc').retries, {})
        third = TOMORROW + timedelta(days=1)
        self.run_collect([{}], day=third)
        self.assertEqual(len(json.loads(history.read_bytes())), 3)
        self.assertEqual(Checkpoint(self.out, 'expc').retries['01']['count'], 1)
        self.assertEqual(self.run_collect([], day=third)[1], [])
        self.run_collect([detail('expc', '01')], day=third + timedelta(days=1))
        self.assertFalse(history.exists())

    def test_stops_one_target_after_ten_mixed_failures_and_continues_other(self):
        ids = [str(n) for n in range(1, 12)]
        stopped = set()
        result, calls = self.run_collect([listing('expc', ids), *([{}, *HTML_ERRORS] * 5),
                                          listing('detc', ['01']), detail('detc', '01')],
                                         day=TODAY, stopped=stopped)
        self.assertEqual(stopped, {'expc'})
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual(calls[-2:], [('lawSearch.do', 'detc', None), ('lawService.do', 'detc', '01')])
        checkpoint = Checkpoint(self.out, 'expc')
        self.assertEqual(set(checkpoint.retries), set(ids[1:]))
        self.assertEqual(checkpoint.counts()['remaining'], 11)
        self.assertEqual(checkpoint.errors, {})

    def test_nine_failures_then_a_good_response_reset_the_streak(self):
        ids = [str(n) for n in range(1, 20)]
        stopped = set()
        result, _ = self.run_collect([listing('expc', ids), *([{}] * 9), detail('expc', '10'),
                                      *([{}] * 9), listing('detc', [])], day=TODAY, stopped=stopped)
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual(stopped, set())
        self.assertEqual(Checkpoint(self.out, 'expc').counts()['retry_pending'], 18)

    def test_outage_reports_stop_and_preserves_loadable_checkpoint(self):
        ids = [str(n) for n in range(1, 12)]
        transport = Transport([listing('expc', ids), *([{}] * 10), listing('detc', ['01']), {}])
        summary = self.root / 'summary'
        output = io.StringIO()
        with patch.dict(os.environ, {'LAW_OC': CREDENTIAL, 'GITHUB_STEP_SUMMARY': str(summary),
                                     'COLLECT_KST_DAY': TODAY.isoformat()}, clear=True), patch.object(
                law, 'now', return_value=datetime.combine(TODAY, time(), law.KST)), patch(
                'collect_extra.collector_daily_calls', return_value=law.DailyCalls(self.out, 50)), patch(
                'collect_extra.ExtraClient', side_effect=lambda *args, **kwargs:
                ExtraClient(*args, transport=transport, **kwargs)), patch(
                'bblove_extra_collect.TARGETS', tuple(SCHEMAS)), redirect_stdout(output):
            self.assertEqual(main(['collect', '--out', str(self.out)]), 1)
            report(self.out)
        message = 'EXTRA_COLLECT_FAILED:EXTRA_DETAIL_OUTAGE 0 0 1 10 1 1'
        self.assertIn(message, output.getvalue())
        self.assertIn(message, summary.read_text())
        self.assertIn('expc · 연속 실패로 멈춤', summary.read_text())
        self.assertIn('다시 받을 문서 0 · 실패 사유 없음', summary.read_text())
        for target in SCHEMAS:
            checkpoint = Checkpoint(self.out, target)
            self.assertEqual(checkpoint.errors, {})
            self.assertEqual(checkpoint.retries, {})
        self.assertEqual(json.loads((self.out / OUTAGE_DAYS_FILE).read_bytes()), [TODAY.isoformat()])
        self.assertEqual(transport.calls[-1], ('lawService.do', 'detc', '01'))

    def test_budget_takes_precedence_over_outage_and_finishes_accounting(self):
        ids = [str(n) for n in range(1, 12)]
        stopped = set()
        result, calls = self.run_collect([listing('expc', ids), *([{}] * 10)],
                                         limit=11, day=TODAY, stopped=stopped)
        self.assertEqual((result, len(calls)), ('DAILY_CALL_CAP', 11))
        self.assertEqual(stopped, {'expc'})
        self.assertEqual(json.loads((self.out / OUTAGE_DAYS_FILE).read_bytes()), [TODAY.isoformat()])
        self.assertEqual(Checkpoint(self.out, 'expc').retries, {})

    @patch.object(Checkpoint, 'refresh_catalog', lambda *_: None)  # isolate detail retry accounting
    def test_data_failures_use_only_fixed_codes(self):
        schema = SCHEMAS['detc']
        cp = Checkpoint(self.out, 'detc')
        cp.fetch_catalog(law.Client(CREDENTIAL, transport=Transport([listing('detc', ['01', '02', '03', '04'])])))
        client = law.Client(CREDENTIAL, transport=Transport([detail('detc', '04', **{schema.title: ''})]))
        request = client.get
        with patch.object(client, 'get', side_effect=[
                request('lawService.do', {'target': 'detc', 'ID': '04'}, original=True),
                RecursionError('fixture parser text'), ValueError('fixture parser text'), ({}, b'{}')]):
            with patch('bblove_extra_collect.TARGETS', ('detc',)):
                self.assertEqual(collect(client, self.out, TODAY), 'DETAILS_ATTEMPTED')
        cp = Checkpoint(self.out, 'detc')
        self.assertEqual(cp.errors, {'04': 'FAILED', '03': 'FAILED', '02': 'FAILED'})
        self.assertEqual(cp.counts()['failed_reasons'],
                         {'EXTRA_DETAIL_FIELDS_EMPTY': 1, 'NESTING_LIMIT': 1, 'EXTRA_DETAIL_OTHER': 1})
        self.assertEqual(cp.retries['01']['count'], 1)
        self.assertNotIn('fixture parser text', cp.detail_state_path.read_text())

    def test_next_work_day_includes_other_extra_targets_and_treaty(self):
        self.run_collect([listing('expc', ['01', '02']), {}, detail('expc', '01'), listing('detc', [])],
                         day=TODAY)
        treaty_day = TODAY + timedelta(days=5)
        with patch('bblove_treaty_collect.TreatyCheckpoint.next_work_day', return_value=treaty_day):
            self.assertEqual(next_work_day(self.out, TODAY), TOMORROW)
            self.assertEqual(next_work_day(self.out, TOMORROW), TOMORROW)
            detc = Checkpoint(self.out, 'detc')
            law.save(detc.catalog_path, {'total': 2, 'page': 2, 'ids': {'01': None}})
            self.assertEqual(next_work_day(self.out, TODAY), TODAY)
            law.save(detc.catalog_path, {'total': 1, 'page': 2, 'ids': {'01': None}})
            self.assertEqual(next_work_day(self.out, TODAY), TODAY)
            law.save(detc.catalog_path, {'total': 0, 'page': 1, 'ids': {}})
        with patch('bblove_treaty_collect.TreatyCheckpoint.next_work_day', return_value=TODAY):
            self.assertEqual(next_work_day(self.out, TODAY), TODAY)

    def test_retry_state_round_trip_and_target_only_discard_once_per_commit(self):
        self.run_collect([listing('expc', ['01', '02', '03']), {}, detail('expc', '02'),
                          detail('expc', '01', 안건명=''), listing('detc', ['01']), detail('detc', '01')],
                         day=TODAY)
        dest = self.root / 'release'
        manifest = package(self.out, dest, self.root / 'scan')
        self.assertEqual(verify(dest), manifest)
        self.assertEqual(manifest['targets']['expc']['retry_pending'], 1)
        self.assertEqual(manifest['targets']['expc']['failed_reasons'], {'EXTRA_DETAIL_FIELDS_EMPTY': 1})
        restored = self.root / 'restored'
        restore(restored, dest, 'fixture', verify, summaries)
        self.assertEqual(summaries(restored), summaries(self.out))
        original = Checkpoint(self.out, 'expc')
        cp = Checkpoint(restored, 'expc')
        self.assertEqual(cp.detail_state(), original.detail_state())
        entry = cp.retries['03']
        cases = ({'unknown': entry}, {'03': dict(entry, count=3)}, {'03': dict(entry, count=True)},
                 {'03': dict(entry, code='FIXTURE_OTHER')}, {'03': dict(entry, day='20261206')})
        other = Checkpoint(restored, 'detc').catalog_path
        kept = other.read_bytes()
        for retries in cases:
            with self.subTest(retries=retries):
                broken = dict(original.detail_state(), retries=retries)
                sha = 'a' * 40
                law.save(cp.detail_state_path, broken)
                with self.assertRaisesRegex(ValueError, '^EXTRA_CHECKPOINT_INVALID$'):
                    Checkpoint(restored, 'expc')
                # Give each invalid fixture its first recovery on this commit.
                (restored / DISCARD_FILE).unlink(missing_ok=True)
                log = io.StringIO()
                with patch.dict(os.environ, {'GITHUB_SHA': sha}, clear=True), redirect_stdout(log):
                    sources = restore(restored, dest, 'fixture', verify, summaries)
                    self.assertEqual(sources['expc'], 'Release fixture')
                    self.assertEqual(sources['detc'], '캐시')
                    self.assertEqual(Checkpoint(restored, 'expc').detail_state(), original.detail_state())
                    law.save(cp.detail_state_path, broken)
                    with self.assertRaisesRegex(ValueError, '^RESUME_SOURCE_INVALID$'):
                        restore(restored, dest, 'fixture', verify, summaries)
                self.assertIn('EXTRA_LOCAL_CHECKPOINT_DISCARDED expc EXTRA_CHECKPOINT_INVALID 1', log.getvalue())
                self.assertEqual(other.read_bytes(), kept)

    def test_stale_retries_after_raw_or_outcome_write_are_ignored(self):
        self.run_collect([listing('expc', ['01', '02', '03']), {}, {}, detail('expc', '01'),
                          listing('detc', [])], day=TODAY)
        cp = Checkpoint(self.out, 'expc')
        # Simulate an interruption just after each durable terminal write.
        client = law.Client(CREDENTIAL, transport=Transport([
            detail('expc', '03'), detail('expc', '02', 안건명='')]))
        with patch.object(cp, 'clear_retry', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                cp.fetch_details(client, TOMORROW, DetailRun())
        cp = Checkpoint(self.out, 'expc')
        self.assertTrue(cp.raw_path('03').is_file())
        self.assertEqual(set(cp.retries), {'02'})
        with patch.object(cp, 'clear_retry', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                cp.fetch_details(client, TOMORROW, DetailRun())
        cp = Checkpoint(self.out, 'expc')
        self.assertEqual(cp.retries, {})
        self.assertEqual(cp.counts()['failed_reasons'], {'EXTRA_DETAIL_FIELDS_EMPTY': 1})

    @patch.object(Checkpoint, 'refresh_catalog', lambda *_: None)  # isolate detail retry accounting
    def test_interrupted_third_failure_write_keeps_second_attempt(self):
        self.run_collect([listing('expc', ['01', '02', '03']), {}, detail('expc', '02')],
                         limit=3, day=TODAY)
        self.run_collect([{}, detail('expc', '01')], limit=2, day=TOMORROW)
        cp = Checkpoint(self.out, 'expc')
        third = TOMORROW + timedelta(days=1)
        with patch.object(cp, 'save_outcomes', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                cp.count_retries({'03': MISSING_ROOT}, third)
        cp = Checkpoint(self.out, 'expc')
        self.assertEqual(cp.errors, {})
        self.assertEqual(cp.failed_reasons, {})
        self.assertEqual(cp.retries['03']['count'], 2)
        cp.count_retries({'03': MISSING_ROOT}, third)
        self.assertEqual(Checkpoint(self.out, 'expc').counts()['failed_reasons'], {MISSING_ROOT: 1})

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

    def test_unreceived_numbers_privacy_order_and_legacy_publication(self):
        ids = ['10', '2', '3']
        page = listing('detc', ids)
        rows = page['DetcSearch']['Detc']
        rows[0]['사건번호'] = 'user@example.invalid'
        rows[1]['사건번호'] = CREDENTIAL
        del rows[2]['사건번호']
        with patch.dict(os.environ, LAW_OC=CREDENTIAL):
            self.run_collect([listing('expc', []), page, detail('detc', '10', 전문='', 결정요지='', 판시사항=''),
                              detail('detc', '3', 전문='user@example.invalid'), detail('detc', '2', 전문='', 결정요지='', 판시사항='')])
        cp = Checkpoint(self.out, 'detc')
        self.assertEqual(cp.numbers, dict.fromkeys(ids, ''))
        old = summaries(self.out)
        for t in SCHEMAS:
            del old[t]['unreceived'], old[t]['unreceived_blank']
        law.save(self.out / 'published.json', old)
        dest = self.root / 'release'
        manifest = package(self.out, dest, self.root / 'scan')
        self.assertNotIn('unreceived', manifest['targets']['trty'])
        row = manifest['targets']['detc']
        self.assertEqual(row['unreceived_blank'], 3)
        self.assertEqual([(e['id'], e['status']) for e in row['unreceived']],
                         [('2', 'FAILED'), ('3', 'EXCLUDED'), ('10', 'FAILED')])
        row['unreceived'].pop()
        law.save(dest / 'manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'UNRECEIVED'):
            verify(dest)

    def test_legacy_backfill_resumes_after_daily_cap(self):
        ids = list(map(str, range(1, 102)))
        cp = Checkpoint(self.out, 'detc')
        law.save(cp.catalog_path, dict(ids=dict.fromkeys(ids), total=101, page=3))
        law.save(cp.errors_path, dict.fromkeys(ids, 'FAILED'))
        self.assertEqual(summaries(self.out)['detc']['unreceived_blank'], 101)
        page = listing('detc', ids[:100], 101)
        with patch('bblove_extra_collect.TARGETS', ('detc',)), patch.object(
                law.time, 'monotonic', side_effect=iter(range(100, 5000, 2))):
            def run(answers, day, limit):
                transport = Transport(answers)
                client = ExtraClient(CREDENTIAL, transport=transport, daily=law.DailyCalls(self.out, limit))
                with patch.object(law, 'now', return_value=datetime.combine(day, time(), law.KST)):
                    collect(client, self.out, day)
                return transport.list_pages
            tail = listing('detc', ['101'], 101)
            self.assertEqual(run([page, tail, page], TODAY, 3), [1, 2, 1])
            self.assertEqual(summaries(self.out)['detc']['unreceived_blank'], 1)
            self.assertEqual(run([page, tail, tail], TOMORROW, 3), [1, 2, 2])
            self.assertEqual(run([page, tail], TOMORROW + timedelta(days=1), 3), [1, 2])
        row = package(self.out, self.root / 'release', self.root / 'scan')['targets']['detc']
        self.assertEqual(row['unreceived_blank'], 0)
        self.assertEqual(row['unreceived'][-1]['case_no'], '가-101')
        self.assertEqual(row['unreceived'][0]['reason'], '')

    def test_recheck_preserves_remaining_and_observes_30_and_90_days(self):
        cp = Checkpoint(self.out, 'detc')
        ids = ['1', '2', '3']
        law.save(cp.catalog_path, dict(ids=dict.fromkeys(ids), total=3, page=2, numbers={}, backfill=0))
        law.save(cp.errors_path, dict.fromkeys(ids, 'FAILED'))
        law.save(cp.detail_state_path, dict(pending_review={}, retries={}, failed_reasons={
            '1': MISSING_ROOT, '2': RETRIES_EXHAUSTED, '3': 'EXTRA_DETAIL_FIELDS_EMPTY'}))
        page = listing('detc', ids)
        def run(n, answers):
            def check(transport, request, timeout):
                self.assertEqual(Checkpoint(self.out, 'detc').counts()['remaining'], 0)
                return original(transport, request, timeout)
            original = Transport.__call__
            with patch.object(Transport, '__call__', check):
                return self.run_collect([page, listing('expc', []), *answers] if n == 0 else
                                        [listing('expc', []), page, *answers], day=TODAY + timedelta(days=n))
        run(0, [detail('detc', '3', 전문='', 결정요지='', 판시사항='')])
        run(29, [])
        run(30, [detail('detc', '2'), detail('detc', '1')])
        run(89, [detail('detc', '1'), detail('detc', '2')])
        run(90, [detail('detc', '3')])
        self.assertEqual(summaries(self.out)['detc']['received'], 3)

    def run_empty_rechecks(self, count, failures):
        ids = list(map(str, range(1, count + 1)))
        cp = Checkpoint(self.out, 'detc')
        law.save(cp.catalog_path, dict(ids=dict.fromkeys(ids), total=count, page=2, numbers={}, backfill=0))
        law.save(cp.errors_path, dict.fromkeys(ids, 'FAILED'))
        law.save(cp.detail_state_path, dict(pending_review={}, retries={}, failed_reasons=dict.fromkeys(ids, 'EXTRA_DETAIL_FIELDS_EMPTY')))
        answers = [listing('detc', ids), *(HTML_ERRORS * failures)]
        if failures < 10:
            answers.append(detail('detc', '1', 전문='', 결정요지='', 판시사항=''))
        summary = self.root / 'summary'
        clock = patch.object(law.time, 'monotonic', side_effect=iter(range(100, 10000, 2)))
        clock.start()
        self.addCleanup(clock.stop)
        client = ExtraClient(CREDENTIAL, transport=Transport(answers))
        outage = self.assertRaisesRegex(ValueError, '^EXTRA_DETAIL_OUTAGE$') if failures == 10 else nullcontext()
        with patch.dict(os.environ, LAW_OC=CREDENTIAL, GITHUB_STEP_SUMMARY=str(summary)), patch(
                'collect_extra.collector_daily_calls', return_value=law.DailyCalls(self.out, 100)), patch(
                'collect_extra.ExtraClient', return_value=client), patch(
                'collect_extra.collection_day', return_value=TODAY), patch(
                'bblove_extra_collect.TARGETS', ('detc',)), outage:
            run_collection(self.out, 100, {})
        self.assertIn(f'요청 실패 {failures}', summary.read_text())
        cp = Checkpoint(self.out, 'detc')
        self.assertEqual(cp.errors, dict.fromkeys(ids, 'FAILED'))
        self.assertEqual(cp.counts()['remaining'], 0)
        self.assertEqual(cp.empty_attempts, cp.checked)
        for sid in ids[-failures:]:
            self.assertEqual(cp.failed_reasons[sid], RETRIES_EXHAUSTED)
            self.assertEqual(cp.checked[sid], TODAY.isoformat())
        return lambda days: set(cp.due(TODAY + timedelta(days=days)))

    def test_recheck_transport_failure_and_empty_response(self):
        due = self.run_empty_rechecks(2, 1)
        self.assertEqual(due(29), set())
        self.assertEqual(due(30), {'2'})
        self.assertEqual(due(89), {'2'})
        self.assertEqual(due(90), {'1', '2'})

    def test_recheck_transport_outage(self):
        due = self.run_empty_rechecks(12, 10)
        self.assertEqual(due(29), {'1', '2'})
        self.assertEqual(due(30), set(map(str, range(1, 13))))

    def test_fifty_rechecks_charge_every_transport_before_backfill(self):
        ids = list(map(str, range(1, 52)))
        cp = Checkpoint(self.out, 'detc')
        law.save(cp.catalog_path, dict(ids=dict.fromkeys(ids), total=51, page=2))
        law.save(cp.errors_path, dict.fromkeys(ids, 'FAILED'))
        law.save(cp.detail_state_path, dict(pending_review={}, retries={}, failed_reasons=dict.fromkeys(ids, 'EXTRA_DETAIL_FIELDS_EMPTY')))
        page = listing('detc', ids)
        day = TODAY
        limit = extra_daily_ceiling(day)
        daily = law.DailyCalls(self.out, limit, ceiling=extra_daily_ceiling)
        answers = [page]
        for sid in reversed(ids[1:]):
            answers.extend([*HTML_ERRORS[:3], detail('detc', sid, 전문='', 결정요지='', 판시사항='')])
        answers.append(page)
        transport = Transport(answers)
        clock = patch.object(law.time, 'monotonic', side_effect=iter(range(100, 10000, 2)))
        clock.start()
        self.addCleanup(clock.stop)
        client = ExtraClient(CREDENTIAL, transport=transport, daily=daily)
        attempts = {}
        with patch.object(law, 'now', return_value=datetime.combine(day, time(), law.KST)), patch(
                'bblove_extra_collect.TARGETS', ('detc',)):
            law.save(daily.path, dict(date=day.isoformat(), calls=limit - 202))
            collect(client, self.out, day, attempts=attempts)
            self.assertEqual(attempts['detc'], {'list': 2, 'detail': 200})
            self.assertEqual(len(transport.calls), 202)
            self.assertEqual(transport.calls[-1][0], 'lawSearch.do')
            with self.assertRaisesRegex(PilotBlocked, law.DAILY_CALL_CAP):
                daily.reserve()
            self.assertEqual(Checkpoint(self.out, 'detc').prepare_rechecks(day), 50)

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


    def test_daily_refresh_before_details_and_cross_day_resume(self):
        self.run_collect([listing('expc', ['01']), detail('expc', '01'), listing('detc', [])], day=TODAY)
        with patch('bblove_treaty_collect.TreatyCheckpoint.next_work_day', return_value=TOMORROW + timedelta(days=5)):
            self.assertEqual(next_work_day(self.out, TOMORROW), TOMORROW)
        _, calls = self.run_collect([listing('expc', ['04', '03', '02'], 4),
                                     listing('detc', []), *[detail('expc', i) for i in ('04', '03', '02')]],
                                    day=TOMORROW)
        self.assertEqual([r[1] for r in calls[:2]], ['expc', 'detc'])
        self.assertEqual([r[2] for r in calls[2:]], ['04', '03', '02'])
        row = summaries(self.out)['expc']
        self.assertEqual((row['catalog_new_ids'], row['total'], row['received']), (3, 4, 4))
        dest = self.root / 'release'
        package(self.out, dest, self.root / 'scan')
        self.out = self.root / 'next'
        with patch.dict(os.environ, COLLECT_KST_DAY='2026-12-08'):
            verify(dest)
            restore(self.out, dest, 'fixture', verify, summaries)
            _, calls = self.run_collect([listing('expc', ['04', '04'], 2), listing('detc', [])],
                                        day=TOMORROW + timedelta(days=1))
        self.assertEqual(len(calls), 2)
        row = summaries(self.out)['expc']
        self.assertEqual((row['total'], row['listed'], row['catalog_observed_total']), (4, 4, 2))
        self.assertIsNone(package(self.out, self.root / 'duplicate', self.root / 'scan2'))

    def scan_pages(self, day, ids, total):
        pages = []

        class Client:
            def get(self, endpoint, params, **kwargs):
                pages.append(params['page'])
                start = (params['page'] - 1) * 100
                return listing('expc', ids[start:start + 100], total), None

        Checkpoint(self.out, 'expc').refresh_catalog(Client(), day)
        return pages, Checkpoint(self.out, 'expc')

    def test_empty_refresh(self):
        self.run_collect([listing('expc', ['1']), detail('expc', '1'), listing('detc', [])], day=TODAY)
        with self.assertRaisesRegex(ValueError, 'EXTRA_CATALOG_TOTAL_MISMATCH'):
            self.scan_pages(TOMORROW, [], 0)
        self.assertEqual(Checkpoint(self.out, 'expc').pages, 0)

    def test_refresh_501_new_ids(self):
        self.run_collect([listing('expc', []), listing('detc', [])], day=TODAY)
        ids = list(map(str, range(1, 502)))
        pages, cp = self.scan_pages(TOMORROW, ids, 501)
        self.assertEqual((pages, len(cp.ids)), ([1, 2, 3, 4, 5, 6, 2, 3, 4, 5, 6], 501))
        self.assertEqual(self.scan_pages(TOMORROW, ids, 501)[0], [])
        day = TOMORROW + timedelta(days=1)
        pages, cp = self.scan_pages(day, ids, 501)
        self.assertEqual((pages, set(cp.ids), cp.refresh['catalog_checked']), ([1, 2, 3, 4, 5, 6], set(ids), day.isoformat()))

    def test_refresh_duplicate_tail_and_new_head(self):
        self.run_collect([listing('expc', ['1']), detail('expc', '1'), listing('detc', [])], day=TODAY)
        ids = ['1'] * 501
        self.assertEqual(self.scan_pages(TOMORROW, ids, 501)[0], [1, 2, 3, 4, 5, 6])
        ids.insert(0, '2')
        day = TOMORROW + timedelta(days=1)
        pages, cp = self.scan_pages(day, ids, 502)
        self.assertEqual((pages, set(cp.ids), cp.refresh['catalog_observed_total']), ([1, 2, 2, 3, 4, 5, 6], {'1', '2'}, 502))
        self.assertEqual(cp.refresh['catalog_checked'], day.isoformat())
        pages, cp = self.scan_pages(day + timedelta(days=1), ids, 502)
        self.assertEqual((pages[0], set(cp.ids)), (1, {'1', '2'}))

    def test_refresh_skips_invalid_serial(self):
        self.run_collect([listing('expc', []), listing('detc', [])], day=TODAY)
        doc = listing('expc', ['1', '2'])
        schema = SCHEMAS['expc']
        doc[schema.list_root][schema.rows][0][schema.serial] = 'invalid'
        _, calls = self.run_collect([doc, listing('detc', []), detail('expc', '2')], day=TOMORROW)
        cp = Checkpoint(self.out, 'expc')
        self.assertEqual((cp.stats['list_serial_invalid'], set(cp.ids)), (1, {'2'}))
        self.assertEqual([call[1] for call in calls], ['expc', 'detc', 'expc'])

    def test_refresh_failed_wakes_and_late_id(self):
        self.run_collect([listing('expc', ['01']), detail('expc', '01'), listing('detc', [])], day=TODAY)
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.run_collect([listing('expc', ['01'], 501), {}], day=TOMORROW)
        _, calls = self.run_collect([*[listing('expc', ['01'], 501)] * 2, listing('detc', [])], day=TOMORROW)
        self.assertEqual(len(calls), 3)
        cp = Checkpoint(self.out, 'expc')
        self.assertEqual((cp.pages, cp.refresh['catalog_checked']), (5, TOMORROW.isoformat()))
        _, calls = self.run_collect([listing('expc', ['02'], 2), listing('detc', []), detail('expc', '02')],
                                    day=TOMORROW + timedelta(days=1))
        self.assertEqual(calls[-1][2], '02')


if __name__ == '__main__':
    unittest.main()

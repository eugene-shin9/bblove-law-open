"""Check KST scheduling and duplicate wakes without a live collector or GitHub API."""
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'scripts')]

import bblove_law_all as law
import collection_schedule as schedule
from remote_ledger_fixture import FakeTagAPI
from workflow_contract import load_workflow

MONDAY = date(2026, 11, 30)


class ScheduleTests(unittest.TestCase):
    def test_every_collector_uses_three_daily_wakes_and_an_early_gate(self):
        minutes = set()
        for path in sorted((ROOT / '.github/workflows').glob('collect-*.yml')):
            with self.subTest(path=path.name):
                wf = load_workflow(path)
                schedules = [row['cron'].split() for row in wf['on']['schedule']]
                self.assertEqual(len(schedules), 3)
                minute = schedules[0][0]
                self.assertNotIn(minute, minutes | {'0', '30'})
                minutes.add(minute)
                hours = sorted(int(hour) for _, hour, *_ in schedules)
                self.assertEqual([hours[1] - hours[0], hours[2] - hours[1], 24 + hours[0] - hours[2]], [8] * 3)
                self.assertTrue(all(parts[0] == minute and parts[2:] == ['*'] * 3 for parts in schedules))
                steps = wf['jobs']['collect']['steps']
                gate = next(i for i, step in enumerate(steps) if step.get('id') == 'schedule')
                self.assertLessEqual(gate, 2)
                for step in steps[:gate]:
                    self.assertNotIn('secrets.', str(step))
                for step in steps[gate + 1:]:
                    self.assertRegex(step['if'], r"steps\.(schedule|schedule_receipt|receipt_scan)\.")
                self.assertNotIn('github.event.schedule', str(wf))
        self.assertEqual(len(minutes), 5)

    def test_actual_kst_weekdays_and_delayed_missed_wakes(self):
        allowed = {'law': (0, 1, 2), 'admrul': (1, 2, 3), 'mofe': (2, 3, 4, 5, 6),
                   'prec': tuple(range(7)), 'extra': tuple(range(7))}
        for collector, days in allowed.items():
            for weekday in range(7):
                with self.subTest(collector=collector, weekday=weekday):
                    day = MONDAY + timedelta(days=weekday)
                    release = Mock(return_value=False)
                    ledger = Mock(return_value=(False, False, day))
                    reason = schedule.skip_reason(collector, day, released=release, ledger=ledger)
                    self.assertEqual(reason, None if weekday in days else '허용 KST 요일 밖')
                    if weekday not in days:
                        release.assert_not_called()
                        ledger.assert_not_called()

    def test_repeat_weekly_wake_and_kst_release_week_boundary(self):
        releases = json.dumps([
            {'tagName': 'mofe-20261123-1', 'publishedAt': '2026-11-29T14:59:59Z'},
            {'tagName': 'mofe-20261129-2', 'publishedAt': '2026-11-29T15:00:00Z'},
        ])
        ledger = Mock(side_effect=AssertionError('weekly completion needs no ledger'))
        with patch.dict(os.environ, {'GITHUB_REPOSITORY': 'fixture/repo'}), patch.object(
                schedule.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, releases, '')):
            self.assertEqual(schedule.skip_reason('mofe', MONDAY + timedelta(days=2), ledger=ledger),
                             '이번 KST 주에 게시된 수집본 있음')
            self.assertFalse(schedule.published_this_week('mofe', MONDAY + timedelta(days=7)))
        self.assertEqual(schedule.skip_reason('law', MONDAY + timedelta(days=1),
                                             receipt={'started_on': '2026-11-23'},
                                             released=lambda *_: False, ledger=lambda *_: (False, False, None)),
                         '이번 KST 주에 이어받을 법령 수집 없음')

    def test_repeat_precedent_or_extra_wake_uses_manifest_progress(self):
        ledger = Mock(return_value=(False, False, MONDAY))
        self.assertIsNone(schedule.skip_reason('prec', MONDAY, ledger=ledger))
        self.assertEqual(schedule.skip_reason('prec', MONDAY, receipt={'complete_on': MONDAY.isoformat()},
                                             ledger=ledger), '오늘 요지·위원회·전문 수집 완료')
        tomorrow = MONDAY + timedelta(days=1)
        state = {'next_work_day': tomorrow.isoformat(), 'sha': 'a' * 40}
        env = patch.dict(os.environ, GITHUB_SHA=state['sha'])
        env.start()
        self.addCleanup(env.stop)
        self.assertIsNone(schedule.skip_reason('extra', MONDAY, receipt=dict(state, sha='b' * 40), ledger=ledger))
        self.assertIn('오늘 요청할 문서 0', schedule.skip_reason('extra', MONDAY, receipt=state, ledger=ledger))
        self.assertIsNone(schedule.skip_reason('extra', tomorrow, receipt=state, ledger=ledger))
        self.assertEqual(ledger.call_count, 3)

    def test_bad_receipts_have_the_same_decision_as_absent_receipts(self):
        cases = {'extra': [b'{"next_work_day":', b'{"next_work_day":null}', b'{"next_work_day":20261201}'],
                 'prec': [b'[]', b'{"complete_on":"2026-11-31"}'],
                 'law': [b'{"started_on":"20261130"}', b'{"publish_on_cap":"true"}']}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt, output, summary = (root / name for name in ('receipt', 'output', 'summary'))
            with patch.object(schedule, 'RECEIPT', receipt), patch.object(
                    schedule, 'now', return_value=datetime(2026, 11, 30, tzinfo=law.KST)), patch.dict(
                    os.environ, {'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary),
                                 'GITHUB_REPOSITORY': 'fixture/repo', 'GITHUB_SHA': 'fixture-sha',
                                 'GH_TOKEN': 'fixture-token'}, clear=True), patch.object(
                    law.GitHubDailyCalls, 'lookup_state', return_value=(None, 0, False, MONDAY)), patch.object(
                    schedule.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '[]', '')):
                for collector, values in cases.items():
                    with patch.object(sys, 'argv', ['collection_schedule.py', 'check', collector]):
                        receipt.unlink(missing_ok=True)
                        output.write_text('')
                        self.assertEqual(schedule.main(), 0)
                        expected = output.read_text()
                        self.assertIn('run=true', expected)
                        for raw in values:
                            with self.subTest(collector=collector, raw=raw):
                                receipt.write_bytes(raw)
                                output.write_text('')
                                summary.write_text('')
                                log = io.StringIO()
                                with redirect_stdout(log):
                                    self.assertEqual(schedule.main(), 0)
                                self.assertEqual(output.read_text(), expected)
                                self.assertEqual(log.getvalue().splitlines(), ['COLLECTION_SCHEDULE_RECEIPT_IGNORED'])
                                self.assertEqual(summary.read_text().strip(), '- COLLECTION_SCHEDULE_RECEIPT_IGNORED')

    def test_broken_precedent_progress_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / 'receipt'
            receipt.write_bytes(b'{"progress_on":')
            output = io.StringIO()
            with patch.object(schedule, 'RECEIPT', receipt), patch.dict(os.environ, {}, clear=True), \
                    redirect_stdout(output):
                self.assertEqual(schedule.precedent_progress(MONDAY), {})
            self.assertEqual(output.getvalue().splitlines(), ['COLLECTION_SCHEDULE_RECEIPT_IGNORED'])

    def test_invalid_receipt_does_not_mask_ledger_or_call_limit_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / 'receipt'
            output = Path(directory) / 'output'
            receipt.write_bytes(b'{')
            with patch.object(schedule, 'RECEIPT', receipt), patch.object(
                    schedule, 'now', return_value=datetime(2026, 11, 30, tzinfo=law.KST)), patch.dict(
                    os.environ, {'GITHUB_OUTPUT': str(output), 'GITHUB_REPOSITORY': 'fixture/repo',
                                 'GITHUB_SHA': 'fixture-sha', 'GH_TOKEN': 'fixture-token'}, clear=True), patch.object(
                    sys, 'argv', ['collection_schedule.py', 'check', 'extra']), patch.object(
                    law.GitHubDailyCalls, 'lookup_state', side_effect=law.DailyLedgerError('fixture')):
                for settings in ({}, {'EXTRA_DAILY_CALLS': 'invalid'}):
                    with self.subTest(settings=settings), patch.dict(os.environ, settings), \
                            redirect_stdout(io.StringIO()) as log:
                        self.assertEqual(schedule.main(), 1)
                        self.assertEqual(log.getvalue().splitlines(), [
                            'COLLECTION_SCHEDULE_RECEIPT_IGNORED',
                            '::error::COLLECTION_SCHEDULE_STATE_UNAVAILABLE',
                        ])
                        self.assertFalse(output.exists())

    def test_committee_publication_failure_keeps_progress_for_next_wake(self):
        wf = load_workflow(ROOT / '.github/workflows/collect-precedents.yml')
        steps = {step['id']: step for step in wf['jobs']['collect']['steps'] if 'id' in step}
        self.assertIn('always()', steps['schedule_receipt']['if'])
        self.assertIn('always()', steps['receipt_scan']['if'])
        self.assertNotIn('continue-on-error', steps['committee_package'])
        self.assertIn('steps.resume.outputs.summary', steps['schedule_receipt']['env']['SUMMARY_PUBLISHED'])
        self.assertIn('steps.committee_upload.outcome', steps['schedule_receipt']['env']['COMMITTEE_PUBLISHED'])
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / 'receipt'
            output = Path(directory) / 'output'
            summary_key, fulltext_key = 'precedent-summary-v2-123-1', 'fulltext-v2-123-1'
            with patch.object(schedule, 'RECEIPT', receipt), patch.dict(os.environ, {
                'SUMMARY_OUTCOME': 'PASS_DONE', 'SUMMARY_PUBLISHED': 'true', 'SUMMARY_SAVED_KEY': summary_key,
                'FULLTEXT_OUTCOME': 'COMPLETE', 'FULLTEXT_FINAL': 'PUBLISHED', 'FULLTEXT_SAVED_KEY': fulltext_key,
                'COMMITTEE_PUBLISHED': 'false', 'GITHUB_OUTPUT': str(output),
            }, clear=True):
                schedule.write_receipt('prec', MONDAY)
                state = json.loads(receipt.read_text())
                self.assertEqual(output.read_text(), 'saved=true\n')
                self.assertEqual(state, {'progress_on': MONDAY.isoformat(), 'summary_outcome': 'PASS_DONE',
                                         'summary_cache_key': summary_key, 'fulltext_cache_key': fulltext_key})
                self.assertIsNone(schedule.skip_reason('prec', MONDAY, receipt=state,
                                                       ledger=lambda *_: (False, False, MONDAY)))
                self.assertIn('호출 상한', schedule.skip_reason('prec', MONDAY, receipt=state,
                                                               ledger=lambda *_: (True, False, MONDAY)))
                output.write_text('')
                with patch.dict(os.environ, {'SUMMARY_RESTORED_KEY': summary_key, 'FULLTEXT_RESTORED_KEY': fulltext_key,
                                            'COLLECT_KST_DAY': MONDAY.isoformat(), 'GITHUB_OUTPUT': str(output),
                                            'COMMITTEE_PUBLISHED': 'true'}, clear=True), \
                        patch.object(sys, 'argv', ['collection_schedule.py', 'resume-prec', 'prec']):
                    self.assertEqual(schedule.main(), 0)
                    self.assertEqual(output.read_text(), 'summary=PASS_DONE\nfulltext=true\n')
                    self.assertEqual(schedule.precedent_progress(MONDAY + timedelta(days=1)), {})
                    with patch.dict(os.environ, {'FORCE': 'true'}):
                        self.assertEqual(schedule.precedent_progress(MONDAY), {})
                    with patch.dict(os.environ, {'FULLTEXT_RESTORED_KEY': 'fulltext-v2-999-1'}):
                        self.assertEqual(schedule.precedent_progress(MONDAY),
                                         {'summary_outcome': 'PASS_DONE', 'summary_cache_key': summary_key})
                    with patch.dict(os.environ, {'SUMMARY_RESTORED_KEY': ''}):
                        self.assertEqual(schedule.precedent_progress(MONDAY), {})
                    schedule.write_receipt('prec', MONDAY)
                    self.assertEqual(json.loads(receipt.read_text())['complete_on'], MONDAY.isoformat())

    def test_interrupted_reservation_stays_blocked_until_next_day(self):
        api = FakeTagAPI()
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'GITHUB_REPOSITORY': 'fixture/repo', 'GITHUB_SHA': 'fixture-sha',
                             'GH_TOKEN': 'fixture-token'}, clear=True), patch.object(
                law.GitHubDailyCalls, 'api', new=api), patch.object(
                law, 'now', return_value=datetime(2026, 11, 30, tzinfo=law.KST)):
            remote = law.GitHubDailyCalls('fixture/repo', 'fixture-sha', 'fixture-token',
                                         tag='collector-daily-calls-prec', ceiling=schedule.precedent_daily_ceiling)
            daily = law.DailyCalls(Path(directory), 3, remote)
            daily.reserve(consume=True)
            self.assertIn('미정산(중단된 실행)', schedule.skip_reason('prec', MONDAY))
            self.assertIsNone(schedule.skip_reason('prec', MONDAY + timedelta(days=1)))
            remote.settle()
            self.assertIsNone(schedule.skip_reason('prec', MONDAY))
            with patch.dict(os.environ, {'PRECEDENT_DAILY_CALLS': '1'}):
                self.assertEqual(schedule.skip_reason('prec', MONDAY), '오늘 호출 상한 모두 사용')

    def test_job_does_not_spend_tomorrows_calls(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'COLLECT_KST_DAY': MONDAY.isoformat()}), patch.object(
                law, 'now', return_value=datetime(2026, 12, 1, tzinfo=law.KST)):
            daily = law.DailyCalls(Path(directory), 3)
            transport = Mock(side_effect=AssertionError('no transport after KST midnight'))
            client = law.Client('fixture-credential', daily=daily, transport=transport)
            with self.assertRaisesRegex(law.PilotBlocked, '^COLLECTION_BUDGET_EXHAUSTED$'):
                client.get('lawSearch.do', {'target': 'law'})
            transport.assert_not_called()
            self.assertFalse(daily.path.exists())

    def test_scheduled_requests_keep_one_second_spacing_across_clients(self):
        point = datetime(2026, 11, 30, tzinfo=law.KST)
        tick = 10.0

        def sleep(seconds):
            nonlocal tick
            tick += seconds

        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {'COLLECT_KST_DAY': MONDAY.isoformat()}), patch.object(
                law, 'now', return_value=point), patch.object(
                law.time, 'monotonic', side_effect=lambda: tick), patch.object(
                law.time, 'sleep', side_effect=sleep):
            daily = law.DailyCalls(Path(directory), 3)
            first = law.Client('fixture-credential', daily=daily)
            second = law.Client('fixture-credential', daily=daily)
            for client in (first, second, second):
                client._admit()
            self.assertEqual(daily.last_request_start, 12.0)
            self.assertEqual(daily.report(), 3)

    def test_law_resumes_same_iso_week_and_publishes_complete_cache_without_api(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            output = out / 'outputs'
            tuesday = datetime(2026, 12, 1, 3, tzinfo=law.KST)
            cases = [({}, 'skip=true\n'),
                     ({'status': 'INCOMPLETE', 'started_at': '2026-11-30T01:20:00+09:00'}, ''),
                     ({'status': 'COMPLETE', 'completed_at': '2026-11-30T20:47:00+09:00'},
                      'publish_only=true\n')]
            for manifest, expected in cases:
                with self.subTest(manifest=manifest), patch.object(law, 'now', return_value=tuesday), patch.dict(
                        os.environ, {'GITHUB_OUTPUT': str(output), 'COLLECT_KST_DAY': '2026-12-01'},
                        clear=True), patch.object(sys, 'argv',
                                                  ['law', '--out', str(out), '--check-resume', '--scheduled']):
                    output.write_text('')
                    law.save(out / 'manifest.json', manifest)
                    self.assertEqual(law.main(), 0)
                    self.assertEqual(output.read_text(), expected)

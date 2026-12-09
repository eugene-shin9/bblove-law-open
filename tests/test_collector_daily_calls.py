"""Offline admission tests for the precedent and administrative-rule entry points."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from itertools import count
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from test_admrul import A, Fake as AdminSource, row
from test_admrul_extra import CODE, TITLE, ExtraFake, extra_detail, extra_row
from test_collection_finish import response
from test_precedent_d1 import DATE, FakeClient, encoded
import bblove_law_all as law
from bblove_precedent_collect import collect, precedent_daily_ceiling
import collect_precedents as precedents


MONDAY = datetime.fromisoformat('2026-11-23T23:59:50+09:00')


class CollectorDailyCalls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / 'cache'
        self.summary = self.root / 'summary'
        self.output = self.root / "outputs"
        self.now = MONDAY
        self.sent = []
        self.entered = []
        ticks = count()
        for mock in (patch.object(law, 'now', side_effect=lambda: self.now),
                     patch.object(law.time, 'monotonic', side_effect=lambda: next(ticks) / 2),
                     patch.object(law.time, 'sleep')):
            mock.start()
            self.addCleanup(mock.stop)

    def client(self, source, daily, **kwargs):
        def transport(request, timeout):
            parsed = urlsplit(request.full_url)
            endpoint = parsed.path.rsplit('/', 1)[-1]
            params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            if 'page' in params:
                params['page'] = int(params['page'])
            self.sent.append((endpoint, params.get('ID')))
            doc, _ = source.get(endpoint, params)
            return response(encoded(doc))

        self.entered.append(daily)
        return law.Client('synthetic-credential', daily=daily, transport=transport, **kwargs)

    def invoke(self, module, source, cap):
        admin = module is A
        name = 'ADMRUL' if admin else 'PRECEDENT'
        argv = ['collector', 'collect', '--partial-ok'] if admin else ['collector']
        with (patch.dict(os.environ, {'LAW_OC': 'synthetic-credential', f'{name}_DAILY_CALLS': str(cap),
                                     'GITHUB_STEP_SUMMARY': str(self.summary), 'GITHUB_OUTPUT': str(self.output)}, clear=True),
              patch.object(A, 'load_extra_titles', return_value=getattr(source, 'titles', ())),
              patch.object(module, 'today', side_effect=lambda: self.now.strftime('%Y%m%d')),
              patch.object(sys, 'argv', [*argv, '--out', str(self.out)]),
              patch.object(module, 'Client', side_effect=lambda _, **kw: self.client(source, **kw))):
            return module.main()

    def manifest(self):
        return json.loads((self.out / 'manifest.json').read_bytes())

    def test_precedent_cap_checks_once_then_resumes_without_replays(self):
        source = FakeClient(count=4, nts_rows=[])
        self.assertEqual(self.invoke(precedents, source, 5), 0)
        self.assertEqual(len(self.entered), 1)
        self.assertEqual(len(self.sent), 5)
        self.assertEqual(self.manifest()['status'], 'INCOMPLETE')
        self.assertEqual(self.manifest()['stop_reason'], 'DAILY_CALL_CAP')
        self.assertIn('오늘 5/5 (DAILY_CALL_CAP)', self.summary.read_text())
        self.assertIn('덜 받음(이어 받음) · DAILY_CALL_CAP', self.summary.read_text())
        self.assertIn('collection_progress=DAILY_CALL_CAP', self.output.read_text())
        first = set(self.sent)
        self.sent.clear()
        self.assertEqual(self.invoke(precedents, source, 5), 0)
        self.assertEqual(self.sent, [])
        self.now += timedelta(days=1)
        self.assertEqual(self.invoke(precedents, source, 5), 0)
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(first.isdisjoint(self.sent))
        self.assertEqual(self.manifest()['status'], 'COMPLETE')

    def test_admin_cap_resumes_details_after_refreshing_the_next_days_catalog(self):
        source = AdminSource()
        self.assertEqual(self.invoke(A, source, 3), 0)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.manifest()['status'], 'INCOMPLETE')
        self.assertEqual(self.manifest()['stop_reason'], 'DAILY_CALL_CAP')
        self.assertIn('오늘 3/3 (DAILY_CALL_CAP)', self.summary.read_text())
        first_detail = self.sent[-1]
        self.sent.clear()
        self.assertEqual(self.invoke(A, source, 3), 0)
        self.assertEqual(self.sent, [])
        self.now += timedelta(days=1)
        self.assertEqual(self.invoke(A, source, 3), 0)
        self.assertEqual(len(self.sent), 3)
        self.assertNotIn(first_detail, self.sent)
        self.assertEqual(self.manifest()['status'], 'COMPLETE')

    def test_admin_cap_during_title_catalog_resumes_with_partial_ok(self):
        item = extra_row()
        sid = item['행정규칙일련번호']
        source = ExtraFake({TITLE: [item], '다른 가상 행정규칙': []}, details={sid: extra_detail(item, CODE)})
        self.assertEqual(self.invoke(A, source, 3), 0)
        self.assertEqual(self.manifest()['catalog_failure'], 'DAILY_CALL_CAP')
        self.assertIn('exit_reason=PARTIAL_BUDGET', self.output.read_text())
        receipts = json.loads((self.out / 'catalog.json').read_bytes())['pages']
        self.assertEqual([p['title'] for p in receipts if 'title' in p], [TITLE])
        self.assertEqual(self.invoke(A, source, 3), 0)
        self.assertEqual(len(source.requests), 3)
        # A new KST date refreshes current selection pages as for the ministry catalog.
        self.now += timedelta(days=1)
        self.assertEqual(self.invoke(A, source, 300), 0)
        self.assertEqual(self.manifest()['status'], 'COMPLETE')
        self.assertEqual(self.manifest()['documents'][-1]['status'], 'SUCCESS')
        self.assertEqual([p['query'] for _, p, _ in source.requests if 'query' in p],
                         [TITLE, TITLE, '다른 가상 행정규칙'])
        self.assertIn('extra_titles=2 extra_found=1', self.summary.read_text())

    def test_admin_empty_scope_refetches_six_pages_per_run_and_recovers_same_day(self):
        self.now += timedelta(days=1)
        rows = [row(i, org, '소득세 합성 규정', kind='123')
                for org, ids in (('국세청', range(1, 252)), ('재정경제부', range(252, 505)))
                for i in ids]
        for run in range(1, 4):
            with self.subTest(run=run), redirect_stdout(StringIO()) as stdout:
                self.assertEqual(self.invoke(A, AdminSource(rows), 300), 1)
            self.assertIn('ADMRUL_EXIT RUN_FAILURE ADMRUL_SCOPE_EMPTY', stdout.getvalue())
            self.assertTrue(self.output.read_text().endswith(
                'exit_reason=RUN_FAILURE ADMRUL_SCOPE_EMPTY\ncomplete=false\n'))
            manifest = self.manifest()
            self.assertEqual((manifest['status'], manifest['documents'], manifest['api_calls']),
                             ('INCOMPLETE', [], 6))
            self.assertEqual(len(manifest['excluded']), 504)
            self.assertFalse((self.out / 'catalog.json').exists())
            self.assertFalse((self.out / 'catalog').exists())
            self.assertFalse((self.out / A.LAST_COMPLETE_COUNT).exists())
            self.assertEqual(self.sent, [('lawSearch.do', None)] * (6 * run))
            self.assertIn(f'오늘 {6 * run}/300', self.summary.read_text())

        for index in (*range(200), *range(251, 282)):
            rows[index]['행정규칙종류'] = '훈령'
        self.assertEqual(self.invoke(A, AdminSource(rows), 300), 0)
        self.assertEqual(self.sent[18:24], [('lawSearch.do', None)] * 6)
        self.assertEqual(len(self.sent), 255)
        self.assertIn('오늘 255/300', self.summary.read_text())
        self.assertEqual(self.manifest()['status'], 'COMPLETE')
        self.assertEqual(A.last_complete_count(self.out), 231)

    def test_committee_and_fulltext_stop_at_the_shared_cap(self):
        source = FakeClient(count=3, nts_rows=[])
        summary_out = self.root / 'summaries'
        self.assertTrue(collect(source, summary_out, DATE))
        with patch.dict(os.environ, {'PRECEDENT_DAILY_CALLS': '1'}, clear=True):
            daily = law.collector_daily_calls(self.out, 'prec', precedent_daily_ceiling,
                                              'PRECEDENT_DAILY_CALLS')
        def factory(seconds):
            return self.client(source, daily, seconds=seconds)
        # A committee catalog admission consumes the same budget the fulltext client sees.
        committee_out = self.root / 'committee'
        self.assertEqual(precedents.run_committee('COMPLETE', committee_out, 20000, factory, clock=law.time.monotonic),
                         'COMPLETE')
        self.assertEqual(len(self.sent), 1)
        fulltext_out = self.root / 'fulltext'
        args = SimpleNamespace(out=summary_out, fulltext_out=fulltext_out, fulltext_max_seconds=7200)
        from functools import partial
        collect_fulltext = partial(precedents.collect_fulltext, clock=law.time.monotonic)
        with (patch.object(precedents, 'today', return_value=DATE),
              patch.object(precedents, 'collect_fulltext', collect_fulltext)):
            self.assertEqual(precedents.run_fulltext('COMPLETE', args, 20000, factory, clock=law.time.monotonic), 'PAUSED')
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.entered), 2)
        self.assertTrue(all(ledger is daily for ledger in self.entered))
        self.assertEqual(json.loads((fulltext_out / 'fulltext-manifest.json').read_bytes())['stop_reason'],
                         'DAILY_CALL_CAP')
        # With no balance left, a fresh committee pass also returns after one Client.
        self.assertEqual(precedents.run_committee('COMPLETE', self.root / 'another', 20000, factory, clock=law.time.monotonic),
                         'PAUSED')
        self.assertEqual(len(self.entered), 3)
        self.assertEqual(len(self.sent), 1)

    def test_administrative_catalog_cap_is_incomplete(self):
        self.assertEqual(self.invoke(A, AdminSource(), 1), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.manifest()['stop_reason'], 'DAILY_CALL_CAP')
        attempt = json.loads((self.out / 'attempt.json').read_bytes())
        self.assertEqual(attempt['status'], 'INCOMPLETE')
        self.assertEqual(attempt['api_calls'], 1)

    def test_weekday_limits_and_midnight_during_admission(self):
        self.assertEqual([precedent_daily_ceiling((MONDAY + timedelta(days=i)).date())
                          for i in range(7)], [300, 100, 300, 3000, 3000, 3000, 3000])
        with patch.dict(os.environ, {'PRECEDENT_DAILY_CALLS': '9999'}, clear=True):
            daily = law.collector_daily_calls(self.out, 'prec', precedent_daily_ceiling,
                                              'PRECEDENT_DAILY_CALLS')
        tomorrow = MONDAY + timedelta(minutes=1)
        self.assertEqual(daily.limit_on(tomorrow.date()), 100)
        remote = Mock()
        remote.reserve.return_value = 0
        daily.remote = remote
        with patch.object(law, 'now', side_effect=[MONDAY, tomorrow, tomorrow, tomorrow]):
            daily.reserve(consume=True)
        self.assertEqual(remote.record.call_args_list[0].args, (MONDAY.date(), 1))
        self.assertEqual(remote.record.call_args_list[1].args, (tomorrow.date(), 1))
        self.assertEqual(json.loads(daily.path.read_bytes()), {'date': tomorrow.date().isoformat(), 'calls': 1})

    def test_retry_reserves_and_corrupt_local_ledger_defers(self):
        with patch.dict(os.environ, {'PRECEDENT_DAILY_CALLS': '2'}, clear=True):
            daily = law.collector_daily_calls(self.out, 'prec', precedent_daily_ceiling,
                                              'PRECEDENT_DAILY_CALLS')

        def retry(request, timeout):
            self.sent.append(503)
            raise urllib.error.HTTPError('', 503, 'FIXTURE', {}, None)

        client = law.Client('synthetic', daily=daily, transport=retry)
        with self.assertRaisesRegex(law.PilotBlocked, '^DAILY_CALL_CAP$'):
            client.get('lawSearch.do', {'target': 'prec'})
        self.assertEqual(self.sent, [503, 503])
        self.assertEqual(daily.report(), 2)
        daily.path.write_bytes(b'{broken')
        with self.assertRaisesRegex(law.PilotBlocked, '^DAILY_CALL_CAP$'):
            client.get('lawSearch.do', {'target': 'prec'})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(daily.report(), 300)

    def test_hosted_runner_requires_and_checks_separate_remote_ledgers(self):
        env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'example/fixture', 'GITHUB_SHA': '0' * 40}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(law.DailyLedgerError, 'REMOTE_LEDGER_REQUIRED'):
                law.collector_daily_calls(self.out, 'prec', precedent_daily_ceiling, 'PRECEDENT_DAILY_CALLS')
            for suffix, ceiling, setting in (('prec', precedent_daily_ceiling, 'PRECEDENT_DAILY_CALLS'),
                                             ('admrul', A.admrul_daily_ceiling, 'ADMRUL_DAILY_CALLS')):
                os.environ[f'{setting}_GITHUB_LEDGER_TOKEN'] = 'synthetic-token'
                daily = law.collector_daily_calls(self.out, suffix, ceiling, setting)
                self.assertEqual(daily.path.name, f'daily-calls-{suffix}.json')
                tag = f'collector-daily-calls-{suffix}'
                refs = [{'ref': f'refs/tags/{tag}', 'object': {'sha': 'tag-fixture'}}]
                corrupted = {'message': '{broken'}
                transport = Mock()
                with patch.object(daily.remote, 'api', side_effect=[refs, corrupted]) as api:
                    client = law.Client('synthetic', daily=daily, transport=transport)
                    with self.assertRaisesRegex(law.DailyLedgerError, 'REMOTE_LEDGER_INVALID'):
                        client.get('lawSearch.do', {'target': 'prec'})
                    api.assert_any_call('GET', f'matching-refs/tags/{tag}')
                    transport.assert_not_called()
                # A new runner with no cache must still honor the durable reservation.
                limit = ceiling(self.now.date())
                reserved = {'message': json.dumps({'date': self.now.date().isoformat(), 'calls': limit})}
                with patch.object(daily.remote, 'api', side_effect=[refs, reserved]):
                    with self.assertRaisesRegex(law.PilotBlocked, '^DAILY_CALL_CAP$'):
                        client.get('lawSearch.do', {'target': 'prec'})
                transport.assert_not_called()

    def test_hosted_cli_without_remote_ledger_stops_before_collection(self):
        env = {'GITHUB_ACTIONS': 'true', 'LAW_OC': 'synthetic-credential',
               'GITHUB_REPOSITORY': 'example/fixture', 'GITHUB_SHA': '0' * 40}
        for module, command, collect_name in ((A, ['collect', '--partial-ok'], 'collect'),
                                              (precedents, ['--committee', '--fulltext'], 'run')):
            with (self.subTest(collector=module.__name__), patch.dict(os.environ, env, clear=True),
                  patch.object(sys, 'argv', ['collector', *command, '--out', str(self.out)]),
                  patch.object(module, collect_name) as collect,
                  patch.object(module, 'Client') as client,
                  patch.object(law, 'measured_transport') as transport,
                  redirect_stdout(StringIO()) as output):
                self.assertEqual(module.main(), 1)
                self.assertIn('DAILY_CALL_REMOTE_LEDGER_REQUIRED', output.getvalue())
                collect.assert_not_called()
                client.assert_not_called()
                transport.assert_not_called()

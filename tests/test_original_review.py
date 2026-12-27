import json
from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_admrul as rules
import test_extra_collect as extra
import test_mofe_collect as board
import test_treaty_collect as treaties
import bblove_extra_collect as ec
import bblove_treaty_collect as tc
import bblove_admrul as adm
import bblove_mofe_collect as mc


class RefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)

    def manifest(self):
        return json.loads((self.out/'manifest.json').read_bytes())

    def test_dates(self):
        for value in ('20261201', '2026.12.01', '2026-12-01', '2026/12/01', '2026.12.01.',
                      '2026. 12. 01.', '2026. 12. 1.', '2026.12.1', '2026-12-1', '2026.1.5',
                      '2026-1-5', ' 20261201', '20261201 '):
            self.assertIsNotNone(ec.optional_date(value), value)
        for value in ('26.12.01', '2026년 12월 1일', '2026.12.01(화)', '2026-12-01 12:34:56',
                      '2026-12-01T00:00:00', '20261201123456', '２０２６１２０１', '2026.12-01',
                      '2026.02.30', '20261301', '0', '', None, '2026.  1.5', '2026.\t1.5', '2026.\xa01.5'):
            self.assertIsNone(ec.optional_date(value), value)

    def test_numbers(self):
        for suffix in ('23456789', '-2', '‐2', '~2', ',234', '2３', '−2', '.2', '·2', '/2'):
            row = board.row(1, doc='세제과-1' + suffix)
            with self.assertRaisesRegex(ValueError, 'MOFE_LIST_ROW_INVALID'):
                mc.parse_list(board.list_html([row]))
            with self.assertRaisesRegex(ValueError, 'MOFE_DETAIL_HEADER'):
                mc.parse_detail(board.detail_html(row))
        for parse in (mc.parse_list, mc.parse_detail):
            with self.assertRaisesRegex(ValueError, 'MOFE_RESPONSE_ENCODING'):
                parse(b'\xff')

    def test_treaty(self):
        row = treaties.treaty_list(['1'])['TrtySearch']['Trty'][0]
        expected = tc.catalog_row(row)
        row['관보게재일자'] = row.pop('관보게제일자')
        self.assertEqual(tc.catalog_row(row), expected)

    @patch.object(adm, 'load_extra_titles', return_value=())
    def test_rules(self, _):
        row = rules.row(1)
        key = row['행정규칙일련번호']
        for day, body, calls in [('20261201', '본문', 1), ('20261208', '정정', 1),
                                 ('20261208', '다시', 0), ('20261215', '', 1)]:
            client = rules.Fake(rows=[row], details={key: rules.detail(row, body=body)})
            with patch.object(adm, 'stamp', return_value=datetime.fromisoformat(day).isoformat()):
                self.assertTrue(adm.collect(client, self.out, day))
            self.assertEqual(sum(r[0] == 'lawService.do' for r in client.requests), calls)
            entry = self.manifest()['documents'][0]
            if day != '20261201':
                self.assertIn('정정', json.loads((self.out/entry['path']).read_bytes())['AdmRulService']['조문내용'])

    def test_extra_priority_retries_and_publication(self):
        first = date(2026, 12, 1)
        later = date(2026, 12, 29)
        rows = ['1', '2', '3', '4']
        day_list = extra.listing('expc', rows)
        outputs = [day_list, *(extra.detail('expc', sid) for sid in reversed(rows))]
        with patch.object(ec, 'TARGETS', ('expc',)):
            def run(day, answers, limit=100):
                ledger = extra.law.DailyCalls(self.out, limit, ceiling=ec.extra_daily_ceiling)
                transport = extra.Transport(answers)
                client = extra.law.Client(extra.CREDENTIAL, daily=ledger, transport=transport)
                client.interval = 0
                attempts = {}
                with patch.object(extra.law, 'now', return_value=datetime.combine(day, datetime.min.time(), extra.law.KST)):
                    self.assertEqual(ec.collect(client, self.out, day, attempts=attempts), 'DETAILS_ATTEMPTED')
                self.assertEqual(sum(attempts['expc'].values()), client.calls)
                return [sid for _, _, sid in transport.calls if sid]

            run(first, outputs)
            cp = ec.Checkpoint(self.out, 'expc')
            before = {sid: cp.raw_path(sid).read_bytes() for sid in rows}
            new = ['7', '6', '5']
            replies = [extra.listing('expc', new + rows), *(extra.detail('expc', sid) for sid in new)]
            replies.append(extra.detail('expc', '4', 회답='정정'))
            self.assertEqual(run(later, replies, 5), new + ['4'])
            self.assertNotEqual(cp.raw_path('4').read_bytes(), before['4'])
            self.assertTrue((self.out/'unpublished.json').exists())
            self.assertEqual(run(later, [extra.detail('expc', '3', 이유=''),
                                         extra.detail('expc', '2', 이유='user@example.org'), {}]), ['3', '2', '1'])
            self.assertEqual(run(later, []), [])
            for sid in rows[:3]:
                self.assertEqual(cp.raw_path(sid).read_bytes(), before[sid])
            counts = ec.Checkpoint(self.out, 'expc').counts()
            self.assertEqual([counts[k] for k in ('excluded', 'failed', 'remaining')], [0, 0, 0])
            review = ec.Review(cp.out, later)
            self.assertEqual(review.state['changed'], 1)
            self.assertEqual(review.state['failures'], dict(PRIVACY=1, BODY_LOSS=1, REQUEST_OR_VALIDATION=1))
            dest = self.out/'dest'
            extra.package(self.out, dest, self.out/'scan')
            extra.main(['mark-published', '--out', str(self.out)])
            self.assertIsNone(extra.package(self.out, dest, self.out/'scan'))
            with patch.dict(extra.os.environ, COLLECT_KST_DAY='2026-12-30'):
                other = self.out/'other'
                extra.restore(other, dest, 'fixture', extra.verify, extra.summaries)
                self.assertEqual(extra.summaries(other), extra.summaries(self.out))

    def test_deep_resume(self):
        class Pages:
            calls = []
            def get(self, endpoint, params, **kwargs):
                page = params['page']
                self.calls.append(page)
                if self.calls == [1, 2]:
                    raise ValueError('INTERRUPTED')
                ids = [str(n) for n in range(1, 151)] + ['999'] * 65
                return extra.listing('expc', ids[100*(page-1):100*page], 215), None

        cp = ec.Checkpoint(self.out, 'expc')
        extra.law.save(cp.catalog_path, dict(ids={'999': None}, total=1, page=2, backfill=0))
        with self.assertRaisesRegex(ValueError, 'INTERRUPTED'):
            ec.Checkpoint(self.out, 'expc').refresh_catalog(Pages(), extra.TODAY)
        cp = ec.Checkpoint(self.out, 'expc')
        self.assertNotEqual(cp.refresh['catalog_checked'], extra.TODAY.isoformat())
        cp.refresh_catalog(Pages(), extra.TODAY)
        self.assertEqual(Pages.calls[:3], [1, 2, 2])
        self.assertEqual(len(cp.ids), 151)
        self.assertEqual(cp.refresh['catalog_checked'], extra.TODAY.isoformat())

    def test_ten_failures_and_same_value(self):
        from unittest.mock import Mock
        client = Mock()
        cp = ec.Checkpoint(self.out, 'expc')
        cp.ids = {str(i): None for i in range(1, 13)}
        for sid in cp.ids:
            extra.law.save(cp.raw_path(sid), extra.detail('expc', sid))
        before = cp.raw_path('1').read_bytes()
        same = extra.detail('expc', '1')
        client.get.side_effect = [(same, json.dumps(same, sort_keys=True).encode())] + [ValueError()] * 10
        for _ in range(2):
            ec.review_received(client, {'expc': cp}, extra.TODAY)
        self.assertEqual(client.get.call_count, 11)
        self.assertEqual(cp.raw_path('1').read_bytes(), before)
        self.assertFalse((self.out/'unpublished.json').exists())

    def test_board_removal_return_privacy_and_empty(self):
        from mofe_pii_scan import scan
        rows = [board.row(n) for n in range(1, 5)]
        transport = board.FakeTransport({1: rows}, {r['id']: board.detail_html(r) for r in rows})
        def run(day):
            self.assertTrue(mc.collect(board.client(transport), self.out, day))
            return self.manifest()
        original = run('20261201')
        transport.pages[1] = rows[1:]
        self.assertEqual(len(run('20261208')['documents']), 4)
        transport.urls.clear()
        run('20261208')
        self.assertFalse(transport.urls)
        removed = run('20261215')['removed']
        self.assertEqual(removed, [dict(id=board.ntt(1), missing_since='20261208')])
        transport.pages[1] = rows
        for n, text in [(2, 'user@example.org'), (3, ''), (4, '정정')]:
            transport.details[board.ntt(n)] = board.detail_html(rows[n-1], {k: text if k == '회신' else k for k in mc.SECTIONS})
        result = run('20261229')
        self.assertFalse(result['removed'])
        self.assertEqual(result['review']['failures'], dict(PRIVACY=1, BODY_LOSS=1))
        self.assertEqual(result['review']['changed'], 1)
        self.assertEqual(result['documents'][1]['sha256'], original['documents'][1]['sha256'])
        self.assertFalse(scan(self.out/'raw'))

    def test_treaty_language_review(self):
        from unittest.mock import Mock
        client = Mock()
        cp = tc.TreatyCheckpoint(self.out)
        cp.ids = {'1': ['', '', '', '2026-12-05']}
        for lang in tc.LANGUAGES:
            extra.law.save(cp.raw_path('1', lang), treaties.treaty('1', 'old'))
        def answer(endpoint, params, **kwargs):
            doc = treaties.treaty('1', 'new' if params['chrClsCd'] == tc.LANGUAGES['ko'] else '')
            return doc, extra.raw_bytes(doc)
        client.get.side_effect = answer
        for day in ('2026-12-19', '2027-01-02', '2027-01-02'):
            cp.review_received(client, date.fromisoformat(day))
        self.assertEqual(client.get.call_count, 2)
        self.assertEqual(cp.read_language('1', 'ko')[1]['body'], 'new')
        self.assertEqual(cp.read_language('1', 'en')[1]['body'], 'old')
        self.assertFalse(cp.errors)

    @patch.object(mc.time, 'sleep')
    def test_board_loss_and_failed_document(self, _):
        import recover_weekly_cache as weekly
        rows = [board.row(n) for n in range(1, 10)]
        ids = {r['id'] for r in rows}
        transport = board.FakeTransport({1: rows}, {r['id']: board.detail_html(r) for r in rows}, [board.ntt(1)])
        def run(day):
            mc.collect(board.client(transport), self.out, day)
            return self.manifest()
        self.assertEqual(run('20261201')['status'], 'PARTIAL')
        transport.pages[1] = rows[7:]
        self.assertEqual(len(run('20261208')['documents']), 9)
        with patch.object(transport, 'pages', {1: []}):
            self.assertEqual(run('20261215')['removed'], [])
        result = run('20261222')
        self.assertEqual(len(result['removed']), 7)
        self.assertFalse(weekly.compare(result, ids))
        extra.law.save(self.out/'manifest.json', result)
        self.assertTrue(weekly.compare(run('20261223'), ids))
        mc.export(self.out, self.out/'export')
        payload = json.loads((self.out/'export/mofe-export.json').read_bytes())
        self.assertEqual(len(payload['removed']), 7)
        self.assertEqual(payload['excluded'], [])

    @patch.object(adm, 'load_extra_titles', return_value=())
    def test_recover_invalid_rules_and_stop_on_budget(self, _):
        row = rules.row()
        key = row['행정규칙일련번호']
        bad = rules.detail(row)
        bad['AdmRulService']['행정규칙기본정보']['현행여부'] = 'N'
        adm.collect(rules.Fake(details={key: bad}), self.out, '20261201')
        self.assertIn('FAILED', {e['status'] for e in self.manifest()['documents']})
        self.assertTrue(adm.collect(rules.Fake(), self.out, '20261208'))
        self.assertEqual(self.manifest()['review']['changed'], 1)
        client = rules.Fake(stop_after=2)
        self.assertTrue(adm.collect(client, self.out, '20261215'))
        self.assertEqual(self.manifest()['review']['calls'], 0)
        self.assertTrue(adm.collect(rules.Fake(details={key: bad}), self.out, '20261215'))
        self.assertEqual(self.manifest()['review']['failures'], {'ADMRUL_NOT_CURRENT': 1})

    def test_treaty_zero_query_confirmation(self):
        from unittest.mock import Mock
        cp = tc.TreatyCheckpoint(self.out)
        origin = Mock()
        for day, groups in [(5, (['1', '2'], ['2'])), (12, (['1', '3'], [])), (13, (['1', '3'], []))]:
            def responses():
                for response in treaties.query_responses(*groups):
                    yield response, None
                for sid in ('1', '2') if day == 5 else ('3',):
                    for lang in tc.LANGUAGES:
                        doc = treaties.treaty(sid, lang)
                        yield doc, extra.raw_bytes(doc)
            origin.get.side_effect = responses()
            with patch.object(tc, 'now', return_value=treaties.SATURDAY.replace(day=day)):
                if day == 12:
                    with self.assertRaisesRegex(ValueError, 'TREATY_LIST_TOTAL_MISMATCH') as error:
                        cp.fetch_catalog(origin)
                    cp.record_run_error(error.exception)
                else:
                    cp.fetch_catalog(origin)
                    cp.fetch_details(origin)
            cp = tc.TreatyCheckpoint(self.out)
            self.assertEqual(set(cp.ids), {'1', '2'} if day < 13 else {'1', '3'})

    def test_shared_allowance(self):
        from unittest.mock import Mock
        day = date(2026, 12, 28)
        catalogs = {t: ec.Checkpoint(self.out, t) for t in ec.SCHEMAS}
        def response(endpoint, params, **kw):
            doc = extra.detail(params['target'], params['ID'])
            return doc, extra.raw_bytes(doc)
        client = Mock()
        client.get.side_effect = response
        for t, cp in catalogs.items():
            cp.ids = {'1': '2026-01-01'}
            extra.law.save(cp.raw_path('1'), extra.detail(t, '1'))
        previous = ec.Review(catalogs['detc'].out, day)
        previous.state['calls'] = 399
        previous.save()
        self.assertTrue(ec.review_queue(catalogs, day, schedule=True))
        for _ in range(2):
            ec.review_received(client, catalogs, day)
        self.assertEqual(client.get.call_count, 1)
        self.assertFalse(ec.review_queue(catalogs, day, schedule=True))
        self.assertEqual([ec.extra_daily_ceiling(date(2026, 12, d)) // 5 for d in range(21, 28)],
                         [400, 400, 400, 600, 600, 600, 600])

    def test_weekly_quota(self):
        rows = [board.row(n) for n in range(1, 4)]
        transport = board.FakeTransport({1: rows}, {r['id']: board.detail_html(r) for r in rows})
        mc.collect(board.client(transport), self.out, '20261201')
        m = self.manifest()
        m['review'].update(day='20261228', week='2026-12-28', used=249)
        extra.law.save(self.out/'manifest.json', m)
        transport.urls.clear()
        for day in ('20261229', '20261229', '20261230'):
            self.assertTrue(mc.collect(board.client(transport), self.out, day))
        self.assertEqual(sum('CaseView' in url for url in transport.urls), 1)
        self.assertEqual(self.manifest()['review']['used'], 250)

    def test_new_rule_failure_blocks_review(self):
        with patch.object(adm, 'load_extra_titles', return_value=()):
            self.assertTrue(adm.collect(rules.Fake(), self.out, '20261201'))
            added = rules.row(3, title='조사사무처리규정 추가')
            client = rules.Fake()
            rows = [rules.row(), rules.row(2, '재정경제부', '소득세 납세절차', '예규'), added]
            key = added['행정규칙일련번호']
            client = rules.Fake(rows=rows, details={key: {}})
            adm.collect(client, self.out, '20261208')
            self.assertEqual([p['ID'] for endpoint, p, _ in client.requests if endpoint == 'lawService.do'], [key])
            self.assertEqual(self.manifest()['review']['calls'], 0)

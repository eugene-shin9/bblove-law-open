"""Synthetic publication and scheduling contracts; no private sample text."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import Mock, patch
sys.path[:0]=[str(Path(__file__).parents[1]/'src'),str(Path(__file__).parents[1]/'scripts')]
from test_committee_collect import Client, ROW, DETAIL
from bblove_precedent_collect import collect, validated
import bblove_committee_release as committee
from bblove_committee_release import gate, export, verify, FIELDS, pii_text_dash, _DASHES_WIDE
import committee_release as cli
from committee_release import needs_publication
import collect_precedents as wrapper
from workflow_contract import load_workflow

# Digit groups of a synthetic account; every account-shaped string is joined at runtime for the repository guard.
ACCT=('110','123','456789')


class Hundred(Client):
    """Synthetic decc records; 재결요지 of record i is texts.get(i), otherwise a neutral summary."""
    def __init__(self, texts, ids=range(100)):
        super().__init__()
        self.texts = texts
        self.ids = list(ids)
    def get(self, endpoint, params, **kwargs):
        self.calls+=1
        if endpoint=='lawSearch.do':
            rows=[]
            start = 100 * (params['page'] - 1)
            for i in self.ids[start:start+100]:
                sid=str(900001+i)
                rows.append(dict(ROW, **{'행정심판재결례일련번호':sid,'사건번호':f'2099행심{i+1}',
                    '행정심판례상세링크':f'https://www.law.go.kr/DRF/lawService.do?target=decc&ID={sid}'}))
            return {'Decc':{'totalCnt':str(len(self.ids)),'decc':rows}},None
        i=int(params['ID'])-900001
        d=dict(DETAIL, **{'행정심판례일련번호':params['ID'],'사건번호':f'2099행심{i+1}',
            '재결요지':self.texts.get(i,'합성 요지')})
        doc={'PrecService':d}; return doc,json.dumps(doc).encode()


class CommitteeReleaseTests(unittest.TestCase):
    def test_target_only_incremental_and_summary_untouched(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t); summary=root/'summary'; committee=root/'committee'
            collect(Client(),summary,'20261103')
            before={str(p):p.read_bytes() for p in summary.rglob('*') if p.is_file()}
            c=Client(); self.assertTrue(collect(c,committee,'20261103',targets=('decc',),incremental=True))
            self.assertTrue(all(target=='decc' for _,target in c.requests))
            self.assertEqual(before,{str(p):p.read_bytes() for p in summary.rglob('*') if p.is_file()})
            c=Client(); collect(c,committee,'20261104',targets=('decc',),incremental=True)
            m=json.loads((committee/'manifest.json').read_text())
            self.assertTrue(m['incremental']['complete'])
            self.assertEqual(set(m['catalogs']),{'decc'})
            exported=root/'export'; export(committee,exported)
            rows=verify(exported)
            self.assertEqual(set(rows[0]),set(FIELDS))
            self.assertNotIn('이유',(exported/'records.jsonl').read_text())
            self.assertEqual(set(p.name for p in exported.iterdir()),{'records.jsonl','committee-manifest.json'})
            from release_info import sha256
            self.assertFalse(needs_publication(exported,sha256(exported/'committee-manifest.json')))
            self.assertTrue(needs_publication(exported,None))
            (exported/'records.jsonl').write_bytes(b'{}\n')
            with self.assertRaises(ValueError): verify(exported)

    def test_gate_boundaries_and_fail_closed(self):
        row={k:validated(ROW,DETAIL,'decc','detail')[k] for k in FIELDS}
        # Synthetic identifiers are assembled at runtime so the public repository guard
        # never sees a literal resident-number or phone pattern in tracked source.
        rrn=lambda last7: '900101'+'-'+last7
        phone='-'.join(('010','1234','5678'))
        for text in (rrn('1234567'),rrn('5234567'),phone,'02-123-4567','person@example.invalid','123-456-789012','계좌 123456789012'):
            self.assertTrue(gate(dict(row,holding=text)),text)
        for text in ('2026-01-01','2026-12345','2099경기행심1','제12조 제3항','1,234,567원'):
            self.assertFalse(gate(dict(row,holding=text)),text)
        with tempfile.TemporaryDirectory() as t:
            class Bad(Client):
                def get(self,*a,**kw):
                    doc,raw=super().get(*a,**kw)
                    if raw:
                        doc=json.loads(raw)
                        doc['PrecService']['재결요지']='-'.join(('010','1234','5678'))
                        raw=json.dumps(doc).encode()
                    return doc,raw
            collect(Bad(),Path(t)/'s','20261103',targets=('decc',))
            with self.assertRaisesRegex(ValueError, '^COMMITTEE_EXCLUSION_RATE$'):
                export(Path(t)/'s',Path(t)/'out')
            self.assertFalse((Path(t)/'out').exists())

    def test_gate_normalizes_width_dashes_and_invisible_characters(self):
        wide=str.maketrans('0123456789-','０１２３４５６７８９－')  # assembled at runtime for the repository guard
        phone='-'.join(('010','1234','5678')); rrn='900101'+'-'+'1234567'
        for text in (phone.translate(wide), phone.replace('-','\u2013'), phone.replace('-','\u200b-'), rrn.translate(wide), rrn.replace('-','\u2212')):
            self.assertTrue(gate({'holding':text}),text.encode('unicode_escape'))
        for text in ('２０２６－０１－０１','제１２조 제３항','１，２３４，５６７원'):
            self.assertFalse(gate({'holding':text}),text)

    def test_halt_percent_boundary(self):
        for bad in (5,6):
            with tempfile.TemporaryDirectory() as t:
                root=Path(t); collect(Hundred({i:'person@example.invalid' for i in range(bad)}),root/'s','20261103',targets=('decc',))
                if bad==5:
                    m=export(root/'s',root/'out')
                    self.assertEqual((m['accepted'],m['excluded']),(95,5))
                    self.assertEqual(m['source_reconcile'],dict(disappeared=0, excluded=5, duplicates=0))
                    self.assertEqual(len(verify(root/'out')),95)
                else:
                    with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError,'EXCLUSION_RATE'): export(root/'s',root/'out')

    def test_mismatched_overlap_finishes_listing_and_keeps_disappeared_record(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            source, dest = root / 'source', root / 'release'
            self.assertTrue(collect(Hundred({}, range(300)), source, '20261103',
                                    targets=('decc',), incremental=True))
            client = Hundred({}, range(299))
            self.assertTrue(collect(client, source, '20261104', targets=('decc',), incremental=True))
            self.assertEqual(client.calls, 3)
            projected = export(source, dest)
            self.assertEqual((projected['total'], projected['source_total']), (300, 299))
            self.assertEqual(projected['source_reconcile'], dict(disappeared=1, excluded=0, duplicates=0))
            self.assertIn('900300', {r['id'] for r in verify(dest)})

            # Simulate a checkpoint finished by the old overlap stop, without the last page.
            path = source / 'manifest.json'
            manifest = json.loads(path.read_bytes())
            last_page = manifest['pages'].pop()
            self.assertEqual(last_page['page'], 3)
            (source / last_page['path']).unlink()
            manifest['catalogs']['decc']['increments'][-1].update(next_page=3, full_scan=False)
            path.write_text(json.dumps(manifest))
            rejected = root / 'rejected'
            with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(root/'summary')}), \
                    patch.object(sys, 'argv', ['committee_release.py', '--source', str(source), '--dest', str(rejected)]), \
                    contextlib.redirect_stdout(io.StringIO()) as log:
                self.assertEqual(cli.main(), 1)
            code = 'COMMITTEE_RELEASE_FAILED:COMMITTEE_SOURCE_TOTAL'
            failure, numbers = log.getvalue().strip().split(' ', 1)
            self.assertEqual(failure, f'::error::{code}')
            self.assertEqual(json.loads(numbers), dict(total=300, accepted=300, excluded=0, source_total=299,
                                                       exclusion_percent=0, increments=1, increment_totals=[299]))
            self.assertEqual((root/'summary').read_text().strip(), f'{code} {numbers}')
            self.assertFalse(rejected.exists())

    def test_verify_reports_four_count_codes_without_echoing_values(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            source, dest = root/'source', root/'release'
            self.assertTrue(collect(Hundred({}), source, '20261103', targets=('decc',)))
            original = export(source, dest)
            original.pop('source_reconcile')  # v1 releases already published without this key remain readable.
            path = dest/'committee-manifest.json'
            path.write_text(json.dumps(original))
            self.assertEqual(len(verify(dest)), 100)
            for change, expected in [({'total': '합성 결정문 본문 2099행심123'}, 'COMMITTEE_COUNTS_TYPE'),
                                     ({'source_total': -1}, 'COMMITTEE_COUNTS_TYPE'),
                                     ({'accepted': 99}, 'COMMITTEE_COUNTS_SUM'),
                                     ({'accepted': 94, 'excluded': 6}, 'COMMITTEE_EXCLUSION_RATE'),
                                     ({'source_total': 101}, 'COMMITTEE_SOURCE_TOTAL')]:
                with self.subTest(change=change):
                    path.write_text(json.dumps(dict(original, **change)))
                    with self.assertRaisesRegex(committee.CommitteeCountError, '^' + expected + '$') as failure:
                        verify(dest)
                    numbers = failure.exception.numbers
                    self.assertTrue(all(type(n) in (int, float) for k,n in numbers.items() if k != 'increment_totals'))
                    self.assertEqual(numbers['increment_totals'], [])

    def test_resumed_wrapper_only_collects_committee(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            client = Client()
            args = ['collect_precedents.py', '--out', str(root/'summary'), '--committee',
                    '--committee-out', str(root/'committee'), '--fulltext', '--weekly-reconcile',
                    '--resume-summary', 'PASS_DONE', '--resume-fulltext']
            with patch.dict(os.environ, {'LAW_OC': 'fixture', 'GITHUB_OUTPUT': str(root/'outputs')}, clear=True), \
                    patch.object(sys, 'argv', args), patch.object(wrapper, 'Client', return_value=client), \
                    patch.object(wrapper, 'collector_daily_calls', return_value=Mock(stopped=False)), \
                    patch.object(wrapper, 'finish_daily_calls') as settle, patch.object(wrapper, 'today', return_value='20261103'), \
                    patch.object(wrapper, 'run_fulltext') as fulltext, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(wrapper.main(), 0)
            fulltext.assert_not_called()
            settle.assert_called_once()
            self.assertTrue(client.requests)
            self.assertEqual({target for _, target in client.requests}, {'decc'})
            self.assertFalse((root/'summary').exists())
            self.assertIn('committee_complete=true', (root/'outputs').read_text())

    def test_gate_dash_copy_prefixed_and_split_accounts(self):
        a=ACCT; dashed='-'.join(a)
        newly={'\u00ad'.join(a):'ACCOUNT', '\u3161'.join(a):'ACCOUNT', '국민은행-'+dashed+'.':'ACCOUNT_PREFIXED',
               '신한-'+dashed:'ACCOUNT_PREFIXED', '계좌번호 '+' '.join(a):'ACCOUNT_CONTEXT_SPLIT',
               '계좌 '+'.'.join(a):'ACCOUNT_CONTEXT_SPLIT', 'account: '+' '.join(a):'ACCOUNT_CONTEXT_SPLIT'}
        for text,code in newly.items():
            self.assertEqual(gate({'holding':text}),[code],text.encode('unicode_escape'))
        for text in ('입금 계좌 '+dashed+'.', '\u2010'.join(a), '계좌 '+'3333'+'012345678'+'.'):
            self.assertTrue(gate({'holding':text}),text.encode('unicode_escape'))
        # Decided: a word, a hyphen and three groups cannot be told apart from an account, so it is excluded.
        for text in ('처분청-'+'-'.join(('2019','123','4567')), '산-'+'-'.join(('106','19','123')), '\u00ad'.join(('106','19','123'))):
            self.assertTrue(gate({'holding':text}),text.encode('unicode_escape'))
        for text in ('서울특별시 ○○구 ○○동 106-19','1997-02540','2026.01.01','계좌 2019.03.05 100만원',
                     '계좌번호 1997 5 3 12345','제12조-제3항','국민은행-2026-01-01'):
            self.assertFalse(gate({'holding':text}),text)

    def test_dash_copy_table_lists_each_nfkc_form(self):
        for ch in '\u00ad\u2043\u02d7\u2e3a\u2e3b\u3161\uffda':
            normalized=unicodedata.normalize('NFKC',ch)
            self.assertEqual(len(normalized),1,hex(ord(ch)))
            self.assertEqual(_DASHES_WIDE.get(ord(normalized)),'-',hex(ord(ch)))
            self.assertEqual(pii_text_dash(ch),'-',hex(ord(ch)))

    def test_normalized_copies_once_per_value(self):
        with patch.object(committee,'pii_text',wraps=committee.pii_text) as plain, \
                patch.object(committee,'pii_text_dash',wraps=committee.pii_text_dash) as dashed:
            committee.gate({'id':'1','title':'합성 제목','holding':'합성 요지','order':'합성 주문'})
        self.assertEqual((plain.call_count,dashed.call_count),(3,3))

    def test_gate_time_is_linear(self):
        # The former ACCOUNT_CONTEXT needed over 20 s on the first input (cubic in the blank run);
        # the order makes a regression fail on it before the 60,000-blank input.
        for text in ('계좌'+' '*2000+'x', '계좌'+' '*60000+'x', ('계좌'+' '*200)*300, '계좌 '+'1 '*30000,
                     '계좌 '+'1'*60000, '계좌 '+'12.'*30000, '가-12-34-'*10000, ('\u3161'+'1')*30000,
                     '\u00ad1'*30000, '가'*200000):
            start=time.perf_counter(); gate({'holding':text})
            self.assertLess(time.perf_counter()-start,1.0,text[:12])

    def test_new_codes_pass_verify(self):
        a=ACCT
        with tempfile.TemporaryDirectory() as t:
            root=Path(t)
            collect(Hundred({0:'신한-'+'-'.join(a), 1:'계좌번호 '+' '.join(a), 2:'\u00ad'.join(a)}),root/'s','20261103',targets=('decc',))
            m=export(root/'s',root/'out')
            self.assertEqual(m['exclusion_reasons'],{'ACCOUNT':1,'ACCOUNT_CONTEXT_SPLIT':1,'ACCOUNT_PREFIXED':1})
            self.assertEqual(len(verify(root/'out')),97)

    def test_total_change_reset_uses_explicit_targets(self):
        with tempfile.TemporaryDirectory() as t:
            out=Path(t)
            m={'catalogs':{'decc':{'complete':False}},'documents':[], 'pages':[]}
            (out/'manifest.json').write_text(json.dumps(m))
            self.assertIsNone(wrapper.reset_catalog(out))
            self.assertEqual(wrapper.reset_catalog(out,('decc',)),'decc')
            self.assertEqual(json.loads((out/'manifest.json').read_text())['catalogs']['decc'],{'next_page':1,'complete':False})

    def test_wrapper_isolates_failure(self):
        with tempfile.TemporaryDirectory() as t, patch.dict(os.environ,{'GITHUB_OUTPUT':t+'/outputs'}):
            wrapper.write_outputs('COMPLETE')
            with patch.object(wrapper,'run',side_effect=RuntimeError('synthetic')) as run:
                self.assertEqual(wrapper.run_committee('PAUSED',Path(t),100,lambda _:None),'SKIPPED')
                run.assert_not_called()
                with contextlib.redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(wrapper.run_committee('COMPLETE',Path(t),100,lambda _:None),'FAILED')
                self.assertIn('::warning::COMMITTEE_COLLECTION_FAILED',log.getvalue())
            output=Path(t+'/outputs').read_text()
            self.assertTrue(output.startswith('outcome=COMPLETE\ncomplete=true\n'))
            self.assertIn('committee_outcome=FAILED',output)

    def test_pending_checkpoint_with_stale_complete_status_is_not_publishable(self):
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            self.assertTrue(collect(Hundred({}), out, '20261103', targets=('decc',)))
            path = out / 'manifest.json'
            manifest = json.loads(path.read_text())
            manifest['documents'][0]['status'] = 'PENDING'
            path.write_text(json.dumps(manifest))
            self.assertEqual(manifest['status'], 'COMPLETE')
            self.assertEqual(wrapper.manifest_outcome(manifest), 'PAUSED')
            with self.assertRaisesRegex(ValueError, '^COMMITTEE_INCOMPLETE$'):
                export(out, out / 'release')
            output = out / 'output'
            with patch.dict(os.environ, {'GITHUB_OUTPUT': str(output)}), \
                    patch.object(wrapper, 'run', return_value='COMPLETE'):
                self.assertEqual(wrapper.run_committee('COMPLETE', out, 200, lambda _: None), 'PAUSED')
            self.assertIn('committee_complete=false', output.read_text())

    def test_release_failures_report_safe_reasons_in_all_modes(self):
        prepare = ('COMMITTEE_INCOMPLETE', 'COMMITTEE_TARGET', 'CACHE_SHA_MISMATCH',
                   'COMMITTEE_RECORD_SHAPE', 'COMMITTEE_RECORD_TYPE', 'COMMITTEE_IDENTITY',
                   'COMMITTEE_DATE', 'COMMITTEE_URL', 'COMMITTEE_PRIVACY_GATE',
                   )
        verify = ('COMMITTEE_INVENTORY', 'COMMITTEE_KIND', 'COMMITTEE_REASONS',
                  'COMMITTEE_DUPLICATE_OR_ENCODING', 'COMMITTEE_HASH')
        cases = [('--source', 'prepare', ValueError(code), code) for code in prepare]
        cases.extend(('--verify', 'verify', ValueError(code), code) for code in verify)
        cases.extend((
            ('--source', 'prepare', FileExistsError('path with spaces'), 'FileExistsError'),
            ('--decide', 'last_manifest', ValueError('COMMITTEE_RELEASE_KIND'), 'COMMITTEE_RELEASE_KIND'),
            ('--decide', 'last_manifest', KeyError('untrusted key'), 'KeyError'),
            ('--decide', 'last_manifest', cli.subprocess.CalledProcessError(1, ['gh']), 'CalledProcessError'),
        ))
        for flag, method, failure, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as t:
                summary = Path(t) / 'summary'
                output = io.StringIO()
                args = [flag, t] if flag == '--source' else [flag]
                with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}), \
                        patch.object(sys, 'argv', ['committee_release.py', *args]), \
                        patch.object(cli, method, side_effect=failure), contextlib.redirect_stdout(output):
                    self.assertEqual(cli.main(), 1)
                code = f'COMMITTEE_RELEASE_FAILED:{reason}'
                self.assertEqual(output.getvalue(), f'::error::{code}\n')
                self.assertEqual(summary.read_text(), f'{code}\n')

    def test_workflow_separate_release_and_scan(self):
        path=Path(__file__).parents[1]/'.github/workflows/collect-precedents.yml'
        if not path.exists(): self.skipTest('public producer workflow only')
        wf=load_workflow(path); job=wf['jobs']['collect']; steps=job['steps']
        self.assertEqual(job['timeout-minutes'],355)
        self.assertIn('--committee',next(s['run'] for s in steps if s.get('id')=='collect'))
        for step in steps:
            if step.get('id')=='committee_attest':
                self.assertEqual(step['with']['subject-path'],'release-decc/*')
                self.assertIn('always()',step['if'])
        self.assertEqual(wrapper.published_targets([dict(tagName='decc-20261103',isDraft=False)]),set())


class ListingHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / 'source'
        self.ids = list(range(401))
        self.day(1, 5, 0)

    def day(self, day, pages, missing, daily=None):
        client = Hundred({}, self.ids)
        client.daily = daily
        with patch.object(client, 'get', wraps=client.get) as get:
            self.assertTrue(collect(client, self.source, f'202611{day:02}',
                                    targets=('decc',), incremental=True))
        dest = self.root / str(day)
        m = export(self.source, dest)
        verify(dest)
        self.assertEqual((m['total'], m['source_total'], m['source_reconcile']['disappeared']),
                         (len(self.ids)+missing, len(self.ids), missing))
        self.assertEqual(sum(c.args[0] == 'lawSearch.do' for c in get.call_args_list), pages)

    def test_absences_survive_overlap(self):
        self.day(2, 2, 0)
        self.ids.insert(0, 501)
        self.day(3, 3, 0)
        first = self.ids.pop()
        self.day(4, 5, 1)
        self.day(5, 2, 1)
        self.day(6, 2, 1)
        self.ids.insert(0, 502)
        self.day(7, 3, 1)
        self.ids.pop()
        self.day(8, 5, 2)
        self.ids.append(first)
        self.day(9, 5, 1)

    def test_periodic_scan_waits_for_budget(self):
        from bblove_law_all import DailyCalls
        self.ids[350] = 700
        for day in range(2, 8):
            self.day(day, 2, 0)
        self.day(8, 2, 0, DailyCalls(self.root, 102))
        self.day(9, 5, 1, DailyCalls(self.root, 103))
        self.day(10, 2, 1)

    def test_defer_leaves_fulltext_running(self):
        from bblove_law_all import DailyCalls
        self.ids.pop()
        remote = Mock(available_limit=None)
        def reserve(day, used, limit, needed):
            remote.day, remote.available_limit = day, 3
            return used
        remote.reserve.side_effect = reserve
        daily = DailyCalls(self.root, 3000, remote)
        client = Hundred({}, self.ids)
        client.daily = daily
        def charged(endpoint, params, **kwargs):
            daily.reserve(consume=True)
            return Hundred.get(client, endpoint, params, **kwargs)
        client.get = charged
        delta = self.root/'fulltext-delta/fulltext-delta/fulltext-delta-manifest.json'
        delta.parent.mkdir(parents=True)
        delta.write_text(json.dumps(dict(status='READY', documents=[], withdrawn=[])))
        argv = ['collect', '--fulltext-out', str(self.root/'ft'), '--resume-summary', 'COMPLETE', '--committee', '--fulltext',
                '--committee-out', str(self.source), '--out', str(self.root/'summary')]
        env = dict(LAW_OC='synthetic', GITHUB_OUTPUT=str(self.root/'outputs'),
                   GITHUB_STEP_SUMMARY=str(self.root/'log'), FULLTEXT_READY='success')
        with (patch.dict(os.environ, env), patch.object(sys, 'argv', argv),
              patch.object(wrapper, 'today', return_value='20261102'),
              patch.object(wrapper, 'collector_daily_calls', return_value=daily),
              patch.object(wrapper, 'Client', return_value=client) as factory,
              patch.object(wrapper, 'summary', return_value={}),
              patch.object(wrapper, 'collect_fulltext', return_value='COMPLETE') as fulltext,
              contextlib.redirect_stdout(io.StringIO())):
            for attempt in (1, 2):
                self.assertEqual(wrapper.main(), 0)
                self.assertEqual(fulltext.call_count, attempt)
                self.assertEqual(factory.call_count, attempt)
                self.assertEqual(client.calls, 2)
                self.assertFalse(daily.stopped)
        self.assertIn('fulltext_outcome=COMPLETE', (self.root/'outputs').read_text())
        self.assertIn('committee_complete=false', (self.root/'outputs').read_text())
        self.assertIn('재결례 전체 목록 미룸 · 남은 쪽 2 · 남은 호출 1', (self.root/'log').read_text())
        self.day(3, 4, 1, DailyCalls(self.root/'later', 104))
        self.day(4, 2, 1)

    def test_restart_full_listing_and_legacy_history(self):
        self.ids.pop()
        client = Hundred({}, self.ids)
        collect(client, self.source, '20261102', targets=('decc',), incremental=True,
                stop=lambda: 'TIME_BUDGET' if client.calls == 3 else None)
        path = self.source/'manifest.json'
        m = json.loads(path.read_bytes())
        state = m['catalogs']['decc']['increments'][-1]
        self.assertTrue(state['full_scan'])
        self.assertEqual(state['next_page'], 4)
        state.pop('started_on')
        path.write_text(json.dumps(m))
        self.ids[5] = 900
        self.day(3, 4, 2)
        m = json.loads(path.read_bytes())
        m['catalogs']['decc']['increments'][-1].pop('started_on')
        path.write_text(json.dumps(m))
        self.day(4, 2, 2)

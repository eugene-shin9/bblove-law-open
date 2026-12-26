"""Synthetic admrul contracts. No DRF calls, deployments or real credentials."""
from collections import Counter
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from remote_ledger_fixture import fake_remote_ledger

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import bblove_admrul as A

DATE = '20261016'


def setUpModule():
    # These fixtures exercise the ministry catalogs with no title searches.
    config = patch.object(A, 'load_extra_titles', return_value=())
    config.start()
    unittest.addModuleCleanup(config.stop)


def row(i=1, org='국세청', title='조사사무처리규정', kind='훈령'):
    return {'행정규칙ID':str(100+i),'행정규칙일련번호':str(2100000000000+i),
        '행정규칙명':title,'행정규칙종류':kind,'소관부처명':org,
        '발령일자':'20250101','시행일자':'20250201','현행연혁구분':'현행'}


def detail(r, body='제1조(목적) 합성 세무조사의 목적.\n제2조(절차) 합성 납세자 권익 보호.'):
    basic={k:v for k,v in r.items() if k!='현행연혁구분'}
    basic.update(현행여부='Y',소관부처코드=A.ORG[A.current_org(r['소관부처명'])])
    return {'AdmRulService':{'행정규칙기본정보':basic,'조문내용':body}}


class Fake:
    credential='fixture-credential-only'

    def __init__(self, rows=None, details=None, stop_after=None):
        self.rows=rows if rows is not None else [row(),row(2,'재정경제부','소득세 납세절차','예규')]
        self.rows=both_orgs(self.rows)
        self.details=details or {}
        self.calls=0
        self.requests=[]
        self.stop_after=stop_after

    def get(self, endpoint, params, original=False):
        self.calls+=1
        self.requests.append((endpoint,params,original))
        if self.stop_after is not None and self.calls>self.stop_after:
            raise A.PilotBlocked('COLLECTION_BUDGET_EXHAUSTED')
        if endpoint=='lawSearch.do':
            org=next(n for n,c in A.ORG.items() if c==params['org'])
            rows=[r for r in self.rows if A.current_org(r['소관부처명'])==org]
            start=(params['page']-1)*100
            doc={'AdmRulSearch':{'totalCnt':str(len(rows)),'page':str(params['page']),
                                'admrul':rows[start:start+100]}}
        else:
            r=next(r for r in self.rows if r['행정규칙일련번호']==params['ID'])
            doc=self.details.get(params['ID'],detail(r))
        raw=A.encode(doc)
        return doc,raw


def both_orgs(rows):
    """Pad valid synthetic catalogs to ten with excluded personnel rules.

    국세청 rules are in scope whatever the title, so its padding is an out-of-scope kind.
    """
    rows = list(rows)
    for i, org in enumerate(A.ORG):
        count = sum(A.current_org(r['소관부처명']) == org for r in rows)
        kind = '지침' if org == A.ALL_TITLES else '훈령'
        rows += [row(900 + i * 10 + j, org, '인사관리규정', kind)
                 for j in range(max(0, 10 - count))]
    return rows


def meta(root):
    (root/'groups').mkdir()
    law={'id':'001586','k':'법률','t':'국세기본법','eff':'2025-01-01',
         'pub':'2024-12-01','st':'시행','url':'https://www.law.go.kr/법령/국세기본법',
         'a':[['제1조','목적','기존 법률 본문']]}
    (root/'groups/law.json').write_bytes(A.encode([law]))
    m={'groups':{'국세기본법':['law','국세기본법','2025-01-01',0]},
       'alias':{'국기법':'국세기본법','국세기본법':'국세기본법'},'titles':{},'routes':{},
       'history':{'schema':2,'laws':{}},'source_commit':'law.go.kr DRF 2026-10-15'}
    (root/'meta.json').write_bytes(A.encode(m))
    return m


NODE=r"""
import fs from 'node:fs';
const p=JSON.parse(fs.readFileSync(0,'utf8'));
const {default:worker}=await import('data:text/javascript;base64,'+Buffer.from(fs.readFileSync(p.worker,'utf8')).toString('base64'));
let live=0;const paths=[];
globalThis.fetch=async()=>{live++;throw Error('LIVE_FORBIDDEN');};
const env={ASSETS:{fetch:async u=>{
 const path=new URL(u).pathname;paths.push(path);
 try{return new Response(fs.readFileSync(p.root+path),{headers:{'content-type':'application/json'}});}
 catch{return new Response('',{status:404});}
}}};
const results=[];
for(const [name,args] of p.requests){
 const res=await worker.fetch(new Request('https://test.invalid/mcp',{method:'POST',body:JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/call',params:{name,arguments:args}})}),env);
 results.push(await res.json());
}
console.log(JSON.stringify({results,live,paths}));
"""


def rpc(root, requests):
    return json.loads(subprocess.run(['node','--input-type=module','-e',NODE],
        input=json.dumps({'root':str(root),'worker':str(ROOT/'mcp/src/index.js'),'requests':requests}),
        text=True,capture_output=True,check=True,timeout=30).stdout)


class AdminRules(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.raw=self.root/'raw'
        self.dest=self.root/'assets'

    def collected(self, client=None):
        client=client or Fake()
        self.assertTrue(A.collect(client,self.raw,DATE))
        return client,json.loads((self.raw/'manifest.json').read_bytes())

    def assets(self, client=None):
        self.collected(client)
        stats=A.build(self.raw,self.dest)
        meta(self.dest)
        A.verify(self.dest,merge_meta=True)
        return stats

    def test_observed_prefixes_preserve_scope_and_exclusion_reasons(self):
        # The December 8 list quantities, with representative titles held constant.
        cases = [
            ('국세청', '고시', '국세청고시', 93),
            ('국세청', '훈령', '국세청훈령', 108),
            ('재정경제부', '고시', '기획재정부고시', 27),
            ('재정경제부', '고시', '재정경제부고시', 71),
            ('재정경제부', '훈령', '기획재정부훈령', 2),
            ('재정경제부', '훈령', '재정경제부훈령', 104),
            ('재정경제부', '예규', '기획재정부예규', 13),
            ('재정경제부', '예규', '재정경제부예규', 18),
            ('재정경제부', '계약예규', '기획재정부계약예규', 2),
            ('재정경제부', '계약예규', '재정경제부계약예규', 15),
            ('재정경제부', '공고', '기획재정부공고', 28),
            ('재정경제부', '지침', '기획재정부지침', 1),
            ('재정경제부', '지침', '재정경제부지침', 7),
            ('재정경제부', '대통령훈령', '기획재정부대통령훈령', 4),
            ('재정경제부', '국무총리훈령', '기획재정부국무총리훈령', 4),
            ('재정경제부', '기타', '기획재정부기타', 1),
            ('국세상담센터', '훈령', '국세상담센터훈령', 1),
            ('재정경재부', '대통령훈령', '기획재정부대통령훈령', 1),
            ('무역위원회', '고시', '무역위원회고시', 1),
            ('무역위원회', '예규', '무역위원회예규', 1),
            ('기타', '그 밖', '그 밖', 2),
        ]
        counts = Counter()
        for org, previous, observed, count in cases:
            with self.subTest(org=org, observed=observed):
                before = A.exclusion(A.metadata(row(org=org, kind=previous)))
                after = A.exclusion(A.metadata(row(org=org, kind=observed)))
                self.assertEqual(after, before)
                if org == '재정경제부' and previous not in A.KINDS:
                    self.assertEqual(after, 'OUTSIDE_KINDS')
                    self.assertEqual(A.metadata(row(org=org, kind=observed))['행정규칙종류'], observed)
                counts[after] += count
        self.assertEqual(counts, {None: 436, 'OUTSIDE_KINDS': 62, 'OUTSIDE_ORGANIZATIONS': 6})

    def test_prefix_mapping_is_exact_and_uses_current_ministry(self):
        for org, observed, expected in (
            ('국세청', '국세청예규', '예규'),
            ('기획재정부', '기획재정부고시', '고시'),
            ('기획재정부', '재정경제부고시', '고시'),
        ):
            actual = A.metadata(row(org=org, kind=observed))
            self.assertEqual(actual['행정규칙종류'], expected)
            self.assertIsNone(A.exclusion(actual))
        for org, kind in (('국세청', '재정경제부훈령'), ('국세청', '국세청계약예규'),
                          ('국세청', '국세청 훈령'), ('국세청', ' 국세청훈령 '),
                          ('재정경제부', '국세청훈령')):
            with self.subTest(org=org, kind=kind):
                actual = A.metadata(row(org=org, kind=kind))
                self.assertEqual(actual['행정규칙종류'], kind.strip())
                self.assertEqual(A.exclusion(actual), 'OUTSIDE_KINDS')

    def test_prefixed_list_accepts_both_detail_forms_and_reuses_old_original(self):
        original = row()
        prefixed = dict(original, 행정규칙종류='국세청훈령')
        self.collected(Fake([original]))
        prefixed_client = Fake([prefixed])
        self.assertTrue(A.collect(prefixed_client, self.raw, '20261022'))
        self.assertTrue(all(endpoint == 'lawSearch.do' for endpoint, _, _ in prefixed_client.requests))
        for detail_row in (original, prefixed):
            with self.subTest(detail_kind=detail_row['행정규칙종류']):
                shutil.rmtree(self.raw)
                mst = original['행정규칙일련번호']
                response = detail(detail_row)
                _, manifest = self.collected(Fake([prefixed], {mst: response}))
                [entry] = manifest['documents']
                self.assertEqual(entry['row']['행정규칙종류'], '훈령')
                self.assertEqual((self.raw / entry['path']).read_bytes(), A.encode(response))
                A.build(self.raw, self.dest)
                index = json.loads((self.dest / 'admrul/index.json').read_bytes())
                self.assertEqual(list(index['documents']), ['조사사무처리규정 (국세청 훈령 101)'])
                self.assertEqual(A.verify(self.dest)['documents'], 1)

    def test_verify_rejects_prefixed_asset_kind_with_matching_index_and_hash(self):
        self.collected(Fake([row()]))
        A.build(self.raw, self.dest)
        self.assertEqual(A.verify(self.dest)['documents'], 1)
        index_path = self.dest / 'admrul/index.json'
        index = json.loads(index_path.read_bytes())
        [entry] = index['documents'].values()
        doc_path = self.dest / f"admrul/docs/{entry['mst']}.json"
        doc = json.loads(doc_path.read_bytes())
        doc[0]['kc'] = '국세청훈령'
        raw = A.encode(doc)
        doc_path.write_bytes(raw)
        entry.update(kc='국세청훈령', bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        index['documents'] = {f"{entry['t']} ({entry['org']} {entry['kc']} {entry['id']})": entry}
        index_path.write_bytes(A.encode(index))
        with self.assertRaisesRegex(ValueError, 'ADMRUL_ASSET_METADATA'):
            A.verify(self.dest)

    def test_org_kind_keyword_and_customs_filters(self):
        rows=[row(),row(2,'기획재정부','법인 과세 기준','고시'),
              row(3,'국세청','인사관리규정'),row(4,'기획재정부','관세 징수 규정'),
              row(5,'국세청','소득세 지침','지침'),row(6,'법무부','조세 조사 규정')]
        client,m=self.collected(Fake(rows))
        # 국세청 rules need no tax word in the title (인사관리규정 is collected).
        self.assertEqual(len(m['documents']),3)
        self.assertIn('인사관리규정',{e['title'] for e in m['documents']})
        # Former ministry name (기획재정부) is accepted as 재정경제부; others stay excluded.
        self.assertEqual({A.current_org(e['row']['소관부처명']) for e in m['documents']},set(A.ORG))
        self.assertEqual({e['reason'] for e in m['excluded']},{'NO_TAX_KEYWORD','CUSTOMS_EXCLUDED','OUTSIDE_KINDS'})
        self.assertEqual(A.exclusion(row(6,'법무부')), 'OUTSIDE_ORGANIZATIONS')
        lists=[p for ep,p,_ in client.requests if ep=='lawSearch.do']
        self.assertEqual({p['org'] for p in lists},{'1210000', '1053000'})
        self.assertTrue(all(p['target']=='admrul' and p['nw']=='1' for p in lists))

    def test_renamed_ministry_and_foreign_ministry_in_filtered_catalog(self):
        client,m=self.collected(Fake([row(),row(2,'재정경제부','부가가치세 사무처리','고시'),
                                      row(3,'기획재정부','소득세 납세절차','예규')]))
        self.assertEqual(len(m['documents']),3)

        class SubAgency(Fake):
            def get(self,endpoint,params,original=False):
                doc,raw=super().get(endpoint,params,original)
                if endpoint=='lawSearch.do' and params['org']==A.ORG['국세청']:
                    doc['AdmRulSearch']['admrul'][0]['소관부처명']='국세상담센터'
                return doc,A.encode(doc)
        # A sub-agency under the requested org code is excluded and listed, not a filter failure.
        out=self.root/'suborg'
        self.assertTrue(A.collect(SubAgency(both_orgs([row(),row(2,'국세청','세무조사 운영 지침','훈령')])),out,DATE))
        m=json.loads((out/'manifest.json').read_text())
        self.assertEqual(sorted(m['org_observed']),['국세상담센터','국세청','재정경제부'])
        self.assertIn('OUTSIDE_ORGANIZATIONS',{e['reason'] for e in m['excluded']})
        self.assertTrue(all(e['row']['소관부처명']!='국세상담센터' for e in m['documents']))

        class WrongCode(Fake):
            def get(self,endpoint,params,original=False):
                doc,raw=super().get(endpoint,params,original)
                if endpoint=='lawService.do':
                    doc['AdmRulService']['행정규칙기본정보']['소관부처코드']='9999999'
                return doc,A.encode(doc)
        out=self.root/'wrongcode'
        A.collect(WrongCode(both_orgs([row()])),out,DATE)
        m=json.loads((out/'manifest.json').read_text())
        self.assertEqual({e['reason'] for e in m['documents'] if e['status']=='FAILED'},{'ADMRUL_ORG_CODE_MISMATCH'})

    def test_resume_zero_calls_and_exact_raw_bytes(self):
        client,m=self.collected()
        self.assertEqual(client.calls,4)
        originals={e['path']:(self.raw/e['path']).read_bytes() for e in m['documents']}
        again,m=self.collected(Fake(stop_after=0))
        self.assertEqual(again.calls,0)
        self.assertTrue(all(e['reused'] for e in m['documents']))
        for path,raw in originals.items():
            self.assertEqual(raw,(self.raw/path).read_bytes())
            self.assertEqual(json.loads(raw),detail(next(r for r in client.rows if r['행정규칙일련번호'] in path)))

    def test_corrupt_hash_refetches_one_body(self):
        _,m=self.collected()
        (self.raw/m['documents'][0]['path']).write_bytes(b'{}')
        again,_=self.collected()
        self.assertEqual(again.calls,1)

    def test_budget_keeps_receipts_for_not_yet_processed_cached_documents(self):
        _,m=self.collected()
        (self.raw/m['documents'][0]['path']).write_bytes(b'{}')
        self.assertFalse(A.collect(Fake(stop_after=0),self.raw,DATE))
        interrupted=json.loads((self.raw/'manifest.json').read_bytes())
        self.assertEqual(interrupted['documents'][1]['sha256'],m['documents'][1]['sha256'])
        again,_=self.collected()
        self.assertEqual(again.calls,1)

    def test_noncanonical_json_original_is_not_reencoded(self):
        class Pretty(Fake):
            def get(self,*args,**kwargs):
                d,_=super().get(*args,**kwargs)
                return d,(' \n'+json.dumps(d,ensure_ascii=False,indent=4)+'\n').encode()
        _,m=self.collected(Pretty())
        for e in m['documents']:
            raw=(self.raw/e['path']).read_bytes()
            self.assertTrue(raw.startswith(b' \n{\n'))
            self.assertNotEqual(raw,A.encode(json.loads(raw)))

    def test_next_day_refreshes_list_but_reuses_unchanged_details(self):
        self.collected()
        client=Fake()
        self.assertTrue(A.collect(client,self.raw,'20261017'))
        self.assertEqual(client.calls,2)

    def test_mismatch_empty_unknown_body_and_failure_publication(self):
        for damage in ('id','mst','title','kind','org','eff','pub','current','code','empty','shape','image'):
            with self.subTest(damage=damage),tempfile.TemporaryDirectory() as tmp:
                r=row();d=detail(r);b=d['AdmRulService']['행정규칙기본정보']
                fields={'id':'행정규칙ID','mst':'행정규칙일련번호','title':'행정규칙명','kind':'행정규칙종류','org':'소관부처명','eff':'시행일자','pub':'발령일자','current':'현행여부','code':'소관부처코드'}
                if damage in fields:b[fields[damage]]='20250102' if damage in {'eff','pub'} else 'wrong'
                else:d['AdmRulService']['조문내용']={'empty':'','shape':{'unknown':'text'},'image':'<img src="x">'}[damage]
                out=Path(tmp);c=Fake(both_orgs([r,row(2)]),{r['행정규칙일련번호']:d})
                self.assertTrue(A.collect(c,out,DATE))
                failures=json.loads((out/'collection-failures.json').read_bytes())
                self.assertEqual(len(failures),1)
                self.assertEqual(failures[0]['id'],r['행정규칙ID'])
                A.build(out,out/'assets')
                idx=json.loads((out/'assets/admrul/index.json').read_bytes())
                self.assertEqual(len(idx['documents']),1)
                self.assertEqual(len(idx['failures']),1)
                replay=Fake(c.rows,c.details,stop_after=0)
                self.assertTrue(A.collect(replay,out,DATE))
                self.assertEqual(replay.calls,0)

    def test_all_failed_cannot_publish_assets(self):
        r=row();self.collected(Fake(both_orgs([r]),{r['행정규칙일련번호']:detail(r,'')}))
        with self.assertRaisesRegex(ValueError,'NO_SUCCESSFUL'):
            A.build(self.raw,self.dest)

    def test_credentials_never_persisted_even_in_failure(self):
        for payload in ('fixture-credential-only','https://example.invalid/?OC=fixture-secret','https://example.invalid/?%4f%43=fixture-credential-only'):
            with self.subTest(payload=payload),tempfile.TemporaryDirectory() as tmp:
                r=row();d=detail(r,payload);out=Path(tmp)
                self.assertTrue(A.collect(Fake(both_orgs([r]),{r['행정규칙일련번호']:d}),out,DATE))
                contents=b''.join(p.read_bytes() for p in out.rglob('*') if p.is_file())
                self.assertNotIn(payload.encode(),contents)
                self.assertNotIn(b'fixture-credential-only',contents)
                self.assertFalse(list(out.glob('raw/**/*.json')))

    def test_catalog_echo_is_sanitized_selection_evidence(self):
        class Echo(Fake):
            def get(self,*args,**kwargs):
                d,raw=super().get(*args,**kwargs)
                if args[0]=='lawSearch.do':
                    d['echo']='https://test.invalid/?OC='+self.credential
                return d,A.encode(d)
        self.assertTrue(A.collect(Echo(),self.raw,DATE))
        checkpoint=json.loads((self.raw/'catalog.json').read_bytes())
        self.assertTrue(all(p['role']=='sanitized_selection_evidence' for p in checkpoint['pages']))
        self.assertIn('REDACTED',(self.raw/checkpoint['pages'][0]['path']).read_text())
        all_bytes=b''.join(p.read_bytes() for p in self.raw.rglob('*') if p.is_file())
        self.assertNotIn(Echo.credential.encode(),all_bytes)
        replay=Echo(stop_after=0)
        self.assertTrue(A.collect(replay,self.raw,DATE));self.assertEqual(replay.calls,0)

    def test_catalog_unknown_envelope_bad_page_other_org_duplicate_and_date_fail(self):
        # 'org' no longer aborts: a sub-agency name under the requested code is excluded (see sub-agency test).
        for damage in ('envelope','page','duplicate','date','publication'):
            with self.subTest(damage=damage):
                d={'AdmRulSearch':{'totalCnt':'1','page':'1','admrul':[row()]}}
                if damage=='envelope':d={'unknown':d['AdmRulSearch']}
                elif damage=='page':d['AdmRulSearch']['page']='2'
                elif damage=='org':d['AdmRulSearch']['admrul'][0]['소관부처명']='법무부'
                elif damage=='date':d['AdmRulSearch']['admrul'][0]['시행일자']='20250230'
                elif damage=='publication':d['AdmRulSearch']['admrul'][0]['발령일자']='20261017'
                else:d['AdmRulSearch']['admrul']='bad'
                code={'date':'^ADMRUL_DATE_INVALID$','publication':'^ADMRUL_PUBLICATION_FUTURE$'}.get(damage,'')
                with self.assertRaisesRegex(ValueError,code):A.parse_page(d,'국세청',1,DATE)
        with self.assertRaisesRegex(ValueError,'DUPLICATE_ID'):
            A.catalog(Fake([row(),row()]),self.raw,DATE)

    def test_small_catalog_blocks_each_org_and_invalidates_previous_complete(self):
        for org in A.ORG:
            for count in (0, 1, 9):
                with self.subTest(org=org, count=count), tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp)
                    self.assertTrue(A.collect(Fake(), out, DATE))
                    client = Fake()
                    client.rows = [r for r in client.rows if A.current_org(r['소관부처명']) != org]
                    client.rows += [row(800+i, org) for i in range(count)]
                    self.assertFalse(A.collect(client, out, '20261017'))
                    manifest = json.loads((out/'manifest.json').read_text())
                    self.assertEqual(manifest['catalog_failure'], 'ADMRUL_ORG_CATALOG_TOO_SMALL')
                    self.assertEqual(manifest['status'], 'INCOMPLETE')
                    with self.assertRaisesRegex(ValueError, 'INCOMPLETE'):
                        A.build(out, self.dest)

    def test_cached_small_catalog_is_rejected(self):
        self.collected()
        checkpoint = json.loads((self.raw/'catalog.json').read_text())
        page = checkpoint['pages'][-1]
        path = self.raw/page['path']
        doc = json.loads(path.read_text())
        doc['AdmRulSearch']['totalCnt'] = '1'
        doc['AdmRulSearch']['admrul'] = doc['AdmRulSearch']['admrul'][:1]
        path.write_bytes(A.encode(doc))
        page['sha256'] = A.hashlib.sha256(path.read_bytes()).hexdigest()
        (self.raw/'catalog.json').write_bytes(A.encode(checkpoint))
        client = Fake(stop_after=0)
        self.assertFalse(A.collect(client, self.raw, DATE))
        self.assertEqual(client.calls, 0)
        self.assertEqual(json.loads((self.raw/'attempt.json').read_text())['reason'],
                         'ADMRUL_ORG_CATALOG_TOO_SMALL')

    def test_multiple_catalog_pages_and_complete_resume(self):
        rows=both_orgs([row(i,title=f'세무조사 규정 {i}') for i in range(1,102)])
        c=Fake(rows)
        self.assertEqual(len(A.catalog(c,self.raw,DATE)),111)
        self.assertEqual(c.calls,3) # two NTS pages, one nonempty MOEF page
        c=Fake(rows,stop_after=0)
        self.assertEqual(len(A.catalog(c,self.raw,DATE)),111)
        self.assertEqual(c.calls,0)

    def test_partial_budget_resumes_and_catalog_failure_invalidates_complete(self):
        c=Fake(stop_after=3)
        self.assertFalse(A.collect(c,self.raw,DATE))
        self.assertTrue(A.only_budget(self.raw))
        self.assertEqual(json.loads((self.raw/'manifest.json').read_bytes())['status'],'INCOMPLETE')
        with self.assertRaisesRegex(ValueError,'INCOMPLETE'):A.build(self.raw,self.dest)
        c,_=self.collected()
        self.assertEqual(c.calls,1)
        c=Fake(stop_after=0)
        self.assertFalse(A.collect(c,self.raw,'20261017'))
        with self.assertRaisesRegex(ValueError,'INCOMPLETE'):A.build(self.raw,self.dest)

    def test_scope_shrink_preserves_baseline_and_raw_then_accepts_exact_half(self):
        rows = [row(i) for i in range(1, 7)]
        _, first = self.collected(Fake(rows))
        originals = {e['path']: (self.raw / e['path']).read_bytes() for e in first['documents']}
        baseline = self.raw / A.LAST_COMPLETE_COUNT
        self.assertEqual(json.loads(baseline.read_bytes()), {'scope': A.SCOPE, 'count': 6})
        with patch.object(A, 'SCOPE', 'different'):
            self.assertIsNone(A.last_complete_count(self.raw))
        next_day = '20261017'
        client = Fake(rows[:2])
        self.assertFalse(A.collect(client, self.raw, next_day))
        shrunk = json.loads((self.raw / 'manifest.json').read_bytes())
        self.assertEqual(shrunk['status'], 'INCOMPLETE')
        self.assertEqual(A.collection_outcome(shrunk, A.last_complete_count(self.raw)),
                         (False, 'RUN_FAILURE ADMRUL_SCOPE_SHRANK',
                          {'document_failures': 0, 'limit': 5, 'pending': 2}))
        self.assertFalse(A.only_budget(self.raw))
        self.assertEqual(json.loads(baseline.read_bytes()), {'scope': A.SCOPE, 'count': 6})
        self.assertEqual([ep for ep, _, _ in client.requests], ['lawSearch.do'] * 2)
        self.assertFalse((self.raw / 'catalog.json').exists())
        self.assertFalse((self.raw / 'catalog').exists())
        self.assertEqual({p: (self.raw / p).read_bytes() for p in originals}, originals)
        with self.assertRaisesRegex(ValueError, '^ADMRUL_INCOMPLETE_COLLECTION$'):
            A.build(self.raw, self.dest)

        client = Fake(rows[:3])
        self.assertTrue(A.collect(client, self.raw, next_day))
        self.assertEqual([ep for ep, _, _ in client.requests], ['lawSearch.do'] * 2 + ['lawService.do'])
        self.assertEqual(json.loads(baseline.read_bytes()), {'scope': A.SCOPE, 'count': 3})

        self.assertFalse(A.collect(Fake([row(kind='공고')]), self.raw, '20261018'))
        self.assertEqual(json.loads(baseline.read_bytes()), {'scope': A.SCOPE, 'count': 3})
        self.assertEqual({p: (self.raw / p).read_bytes() for p in originals}, originals)

    def test_legacy_complete_checkpoint_does_not_seed_baseline(self):
        self.collected(Fake([row(i) for i in range(1, 7)]))
        (self.raw / A.LAST_COMPLETE_COUNT).unlink()
        self.assertTrue(A.collect(Fake([row()]), self.raw, '20261017'))
        self.assertEqual(A.last_complete_count(self.raw), 1)

    def test_partial_budget_with_detail_failures(self):
        rows = [row(i, title=f'세무조사 규정 {i}') for i in range(1, 232)]
        stop_mst = rows[6]['행정규칙일련번호']

        class BudgetFake(Fake):
            def get(self, endpoint, params, original=False):
                if endpoint == 'lawService.do' and params['ID'] == stop_mst:
                    raise A.PilotBlocked('DAILY_CALL_CAP')
                return super().get(endpoint, params, original)

        for reason, n, eligible, exit_reason in (
                ('ADMRUL_BODY_MISSING', 1, True, 'PARTIAL_BUDGET'),
                ('ADMRUL_BODY_MISSING', 5, True, 'PARTIAL_BUDGET'),
                ('ADMRUL_BODY_MISSING', 6, False, 'DOCUMENT_FAILURES_OVER_LIMIT'),
                ('ADMRUL_DETAIL_FAILED', 1, False, 'RUN_FAILURE ADMRUL_DETAIL_FAILED'),
                ('ADMRUL_METADATA_MISMATCH', 1, False, 'RUN_FAILURE ADMRUL_METADATA_MISMATCH')):
            with self.subTest(reason=reason, n=n):
                details = {}
                for r in rows[:n]:
                    doc = detail(r, body='' if reason == 'ADMRUL_BODY_MISSING' else '합성 본문')
                    basic = doc['AdmRulService']['행정규칙기본정보']
                    if reason == 'ADMRUL_DETAIL_FAILED':
                        basic['시행일자'] = 'invalid'
                    elif reason == 'ADMRUL_METADATA_MISMATCH':
                        basic['행정규칙명'] = '다른 합성 규정'
                    details[r['행정규칙일련번호']] = doc
                out = self.root / f'{reason}-{n}'
                client = BudgetFake(rows, details)
                self.assertFalse(A.collect(client, out, DATE))
                self.assertEqual(A.only_budget(out), eligible)
                manifest = json.loads((out / 'manifest.json').read_bytes())
                self.assertEqual([e['reason'] for e in manifest['documents'][:n]], [reason] * n)
                self.assertEqual(len(manifest['documents']), 231)
                self.assertEqual(manifest['documents'][6]['status'], 'PENDING')
                self.assertEqual(manifest['stop_reason'], 'DAILY_CALL_CAP')
                self.assertEqual(A.collection_outcome(manifest), (eligible, exit_reason, {
                    'document_failures': n if reason == 'ADMRUL_BODY_MISSING' else 0,
                    'limit': 5, 'pending': 225,
                }))

    def test_cli_catalog_exit_reasons_and_output_order(self):
        class BrokenCatalog(Fake):
            def get(self, *args, **kwargs):
                raise ValueError('ADMRUL_CATALOG_SHAPE')

        class CappedCatalog(Fake):
            def get(self, *args, **kwargs):
                raise ValueError('DAILY_CALL_CAP')

        output = self.root / 'output'
        env = {'LAW_OC': 'fixture-credential-only', 'GITHUB_OUTPUT': str(output)}
        for client, result, reason in (
                (Fake(stop_after=0), 0, 'PARTIAL_BUDGET'),
                (CappedCatalog(), 0, 'PARTIAL_BUDGET'),
                (BrokenCatalog(), 1, 'CATALOG_FAILED ADMRUL_CATALOG_SHAPE'),
                (Fake(), 0, 'COMPLETE')):
            with (self.subTest(reason=reason), fake_remote_ledger('ADMRUL_DAILY_CALLS'),
                  patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as stdout,
                  patch.object(sys, 'argv', ['admrul', 'collect', '--out', str(self.raw), '--partial-ok']),
                  patch.object(A, 'Client', return_value=client)):
                self.assertEqual(A.main(), result)
                complete = reason == 'COMPLETE'
                counts = ' document_failures=0 limit=5 pending=0' if complete else ''
                status = 'ADMRUL_COMPLETE' if complete else 'ADMRUL_INCOMPLETE'
                self.assertTrue(stdout.getvalue().endswith(f'{status}\nADMRUL_EXIT {reason}{counts}\n'))
                self.assertTrue(output.read_text().endswith(f'exit_reason={reason}\ncomplete={str(complete).lower()}\n'))

    def test_plain_paragraphs_html_and_supplement_preserve_text(self):
        self.assertEqual(A.article_rows('첫 문단\n\n둘째 문단'),[['문단1','','첫 문단'],['문단2','','둘째 문단']])
        arts=A.article_rows('<p>제1조(목적) 원문 &amp; 합성</p><p>제2조(표) 첫 칸</p><table><tr><td>10</td><td>20</td></tr></table>')
        self.assertEqual(arts[0][0],'제1조')
        self.assertIn('원문 & 합성',arts[0][2])
        self.assertIn('10\n20',arts[1][2])
        d=detail(row());d['AdmRulService']['부칙']={'부칙내용':'이 규정은 합성 시행일부터 적용한다.'}
        self.assertEqual(A.validate_raw(A.encode(d),row(),DATE)[1][-1][0],'부칙')
        with self.assertRaisesRegex(ValueError,'DUPLICATE_ARTICLE'):A.article_rows('제1조(목적) 하나\n제1조(목적) 둘')


    def test_mixed_html_succeeds_with_image_markers_and_removal_receipts(self):
        r = row()
        body = ('<p>제1조(목적) 합성 본문<img src="x" alt="합성 도표">'
                '<img src="y"/></p><script>hidden_script()</script>'
                '<style>.hidden_style { color: red; }</style><p>제2조(절차) 합성 절차</p>')
        d = detail(r, body)
        d['AdmRulService']['부칙'] = {'부칙내용':
            '<p>합성 부칙<img alt="부칙 도표"></p><script>hidden_supplement()</script>'}
        client, manifest = self.collected(Fake(details={r['행정규칙일련번호']: d}))
        self.assertEqual(manifest['schema'], 2)
        entry = manifest['documents'][0]
        self.assertEqual((entry['status'], entry['images_removed'], entry['scripts_removed']),
                         ('SUCCESS', 3, 2))
        self.assertEqual((self.raw / entry['path']).read_bytes(), A.encode(d))
        A.build(self.raw, self.dest)
        asset = json.loads((self.dest / f"admrul/docs/{entry['mst']}.json").read_bytes())[0]
        rendered = '\n'.join(a[2] for a in asset['a'])
        self.assertIn('[이미지: 합성 도표][이미지]', rendered)
        self.assertIn('[이미지: 부칙 도표]', rendered)
        self.assertNotIn('hidden_', rendered)
        self.assertNotIn('<', rendered)
        # A v1 checkpoint has no counters; replay must calculate them from exact originals.
        manifest['schema'] = 1
        for e in manifest['documents']:
            e.pop('images_removed')
            e.pop('scripts_removed')
        A.save(self.raw / 'manifest.json', manifest)
        replay, updated = self.collected(Fake(stop_after=0))
        self.assertEqual(replay.calls, 0)
        self.assertEqual(updated['documents'][0]['images_removed'], 3)
        self.assertEqual(updated['documents'][0]['scripts_removed'], 2)
        self.assertEqual(updated['documents'][1]['scripts_removed'], 0)

    def test_script_only_body_fails_with_existing_code_and_counts(self):
        r = row()
        d = detail(r, '<script>synthetic_only()</script><style>p{display:none}</style>')
        _, manifest = self.collected(Fake(details={r['행정규칙일련번호']: d}))
        entry = manifest['documents'][0]
        self.assertEqual(entry['status'], 'FAILED')
        self.assertEqual(entry['reason'], 'ADMRUL_BODY_MISSING')
        self.assertEqual((entry['images_removed'], entry['scripts_removed']), (0, 1))
        failures = json.loads((self.raw / 'collection-failures.json').read_bytes())
        self.assertEqual(failures[0]['reason'], 'ADMRUL_BODY_MISSING')
        for body in ('<img alt="합성 도표">', '<style>hidden</style>', '  '):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, 'ADMRUL_BODY_MISSING'):
                A.body_text(body)

    def test_link_and_event_attributes_never_become_body(self):
        body = ('<p onclick="hidden_event()"><a href="javascript:hidden_link()" '
                'onmouseover="hidden_hover()">합성 링크 본문</a>'
                '<img src="javascript:hidden_image()" onerror="hidden_error()" alt="합성 도표"></p>')
        self.assertEqual(A.body_text(body), '합성 링크 본문[이미지: 합성 도표]')
        # Entity-encoded/mixed-case attributes remain attributes, never text.
        self.assertEqual(A.body_text('<A HREF="java&#115;cript:hidden()" ONCLICK="hidden()">합성</A>'),
                         '합성')
        self.assertEqual(A.body_text('가<img alt="javascript:hidden()">나'), '가[이미지]나')

    def test_embedded_subtrees_nested_self_closing_and_unclosed(self):
        for hidden in (
                '<iframe>hidden<iframe>nested</iframe>hidden</iframe>',
                '<object><p>hidden</p><object>nested</object></object>',
                '<object><script>hidden()</script><img alt="hidden"></object>',
                '<script/>', '<style/>', '<iframe/>', '<object/>'):
            with self.subTest(hidden=hidden):
                stats = {}
                rendered = A.body_text('합성 앞' + hidden + '합성 뒤', stats)
                self.assertEqual(' '.join(rendered.split()), '합성 앞 합성 뒤')
                self.assertEqual(stats['scripts_removed'], int('script' in hidden))
                self.assertEqual(stats['images_removed'], int('<img' in hidden))
        self.assertEqual(A.body_text('합성 앞<object>hidden'), '합성 앞')
        # A mismatched close must not expose content of an unclosed nested subtree.
        self.assertEqual(A.body_text('합성 앞<object><iframe>hidden</object>hidden'), '합성 앞')
        self.assertEqual(A.body_text(['<p>가</p>', '<p>나</p>']), '가\n\n\n나')

    def test_asset_verifier_rejects_tampering_extras_oversize_and_meta_is_atomic(self):
        self.assets()
        path=next((self.dest/'admrul/docs').glob('*.json'))
        original=path.read_bytes();path.write_bytes(original+b' ')
        with self.assertRaisesRegex(ValueError,'HASH'):A.verify(self.dest)
        path.write_bytes(original)
        (self.dest/'admrul/stale.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'UNLISTED'):A.verify(self.dest)
        (self.dest/'admrul/stale.json').unlink()
        raw=(self.dest/'meta.json').read_bytes()
        with patch.object(A,'META_LIMIT',1):
            with self.assertRaisesRegex(ValueError,'META_TOO_LARGE'):A.verify(self.dest,True)
        self.assertEqual((self.dest/'meta.json').read_bytes(),raw)
        with patch.object(A,'FILE_LIMIT',1):
            with self.assertRaises(ValueError):A.verify(self.dest)



    def test_cli_partial_only_for_budget_and_step_output(self):
        env = {'LAW_OC': 'fixture-credential-only', 'GITHUB_OUTPUT': str(self.root / 'output'),
               'GITHUB_STEP_SUMMARY': str(self.root / 'summary')}
        with fake_remote_ledger('ADMRUL_DAILY_CALLS'), patch.dict(os.environ, env), \
             patch.object(sys,'argv',['admrul','collect','--out',str(self.raw),'--partial-ok']), \
             patch.object(A,'Client',return_value=Fake(stop_after=2)):
            self.assertEqual(A.main(),0)
        self.assertTrue((self.root/'output').read_text().endswith('complete=false\n'))
        with fake_remote_ledger('ADMRUL_DAILY_CALLS'), patch.dict(os.environ, env), \
             patch.object(sys,'argv',['admrul','collect','--out',str(self.raw),'--partial-ok']), \
             patch.object(A,'Client',return_value=Fake()):
            self.assertEqual(A.main(),0)
        self.assertTrue((self.root/'output').read_text().endswith('complete=true\n'))
        class BrokenCatalog(Fake):
            def get(self,*args,**kwargs):
                self.calls+=1
                raise RuntimeError('https://test.invalid/?OC=fixture-credential-only')
        with fake_remote_ledger('ADMRUL_DAILY_CALLS'), patch.dict(os.environ, env), \
             patch.object(sys,'argv',['admrul','collect','--out',str(self.root/'failed'),'--partial-ok']), \
             patch.object(A,'Client',return_value=BrokenCatalog()):
            self.assertEqual(A.main(),1)
        self.assertTrue((self.root/'output').read_text().endswith('complete=false\n'))
        self.assertNotIn('fixture-credential-only',(self.root/'failed/attempt.json').read_text())




def source_line(module, needle):
    """Line number of the unique source line containing needle (keeps tests line-shift proof)."""
    lines = Path(module.__file__).read_text(encoding='utf-8').splitlines()
    found = [i for i, l in enumerate(lines, 1) if needle in l]
    assert len(found) == 1, found
    return found[0]


class CatalogFailureDiagnostics(unittest.TestCase):
    """Unexpected catalog errors record class and location only, never message/body/URL/OC."""
    SECRET = 'fixture-credential-only'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.raw = Path(self.temp.name) / 'raw'

    def attempt(self):
        text = (self.raw / 'attempt.json').read_text(encoding='utf-8')
        for leaked in (self.SECRET, 'http', 'OC=', 'future-effective', 'admrul effective', '조사'):
            self.assertNotIn(leaked, text)
        return json.loads(text)

    def test_bad_list_dates_are_coded_failures_without_exception_fields(self):
        # Before: a not-yet-effective row failed the whole list as ADMRUL_CATALOG_FAILED (11/10).
        for field, value, reason in (('시행일자', '20250230', 'ADMRUL_DATE_INVALID'),
                                     ('시행일자', '2025.02.01', 'ADMRUL_DATE_INVALID'),
                                     ('발령일자', '20261017', 'ADMRUL_PUBLICATION_FUTURE')):
            with self.subTest(field=field, value=value):
                bad = row(1, title='세무조사 사무처리규정')
                bad[field] = value
                client = Fake([bad, row(2, '재정경제부', '소득세 납세절차', '예규')])
                self.assertFalse(A.collect(client, self.raw, DATE))
                self.assertEqual(client.calls, 1)
                self.assertEqual(self.attempt(), {'status': 'FAILED', 'reason': reason, 'api_calls': 1})
                manifest = json.loads((self.raw / 'manifest.json').read_text())
                self.assertEqual(manifest['catalog_failure'], reason)

    def test_unexpected_error_message_with_url_and_credential_is_not_recorded(self):
        class Broken(Fake):
            def get(self, *args, **kwargs):
                self.calls += 1
                raise RuntimeError(f'https://test.invalid/DRF/lawSearch.do?OC={self.credential} body')
        self.assertFalse(A.collect(Broken(), self.raw, DATE))
        att = self.attempt()
        self.assertEqual(set(att), {'status', 'reason', 'api_calls', 'exception', 'where', 'admrul_where'})
        self.assertEqual(att['exception'], 'RuntimeError')
        self.assertRegex(att['where'], r'^test_admrul\.py:get:\d+$')
        self.assertRegex(att['admrul_where'], r'^bblove_admrul\.py:catalog:\d+$')

    def test_coded_failure_adds_no_exception_fields(self):
        self.assertFalse(A.collect(Fake(stop_after=0), self.raw, DATE))
        self.assertEqual(self.attempt(), {'status': 'INCOMPLETE', 'reason': 'COLLECTION_BUDGET_EXHAUSTED',
                                          'api_calls': 1})

    def test_unusual_frame_names_are_dropped(self):
        frame = A.traceback.FrameSummary('/x/evil name?OC=1.py', 3, 'f', lookup_line=False)
        self.assertIsNone(A._site(frame))
        frame = A.traceback.FrameSummary('/x/ok.py', 3, 'f(x)', lookup_line=False)
        self.assertIsNone(A._site(frame))
        self.assertEqual(A._site(A.traceback.FrameSummary('/x/ok.py', 3, '<genexpr>', lookup_line=False)), 'ok.py:<genexpr>:3')

    def test_stale_attempt_from_restored_cache_is_cleared_on_success(self):
        self.raw.mkdir()
        (self.raw / 'attempt.json').write_text('{"status": "FAILED", "reason": "ADMRUL_CATALOG_FAILED"}')
        self.assertTrue(A.collect(Fake(), self.raw, DATE))
        self.assertFalse((self.raw / 'attempt.json').exists())

    def test_workflow_progress_reports_only_filtered_class_and_location(self):
        import yaml
        flow = yaml.safe_load((ROOT / '.github/workflows/collect-admrul.yml').read_text(encoding='utf-8'))
        step = next(s for s in flow['jobs']['collect']['steps'] if s.get('name', '').startswith('Progress'))
        script = step['run'].split("<<'PY'\n", 1)[1].rsplit('PY', 1)[0]
        work = Path(self.temp.name) / 'work'
        (work / 'auto/admrul').mkdir(parents=True)
        (work / 'auto/admrul/manifest.json').write_text('{"date": "20261110", "status": "INCOMPLETE", "documents": []}')
        (work / 'auto/admrul/attempt.json').write_text(json.dumps({
            'status': 'FAILED', 'reason': 'ADMRUL_CATALOG_FAILED', 'exception': 'ValueError',
            'where': 'bblove_v107_pilot.py:check_date:57',
            'admrul_where': f'https://x.invalid/?OC={self.SECRET}'}))
        summary = work / 'summary.md'
        env = {k: v for k, v in os.environ.items() if k != 'GITHUB_STEP_SUMMARY'}
        env['GITHUB_WORKSPACE'] = str(ROOT)
        env['GITHUB_STEP_SUMMARY'] = str(summary)
        out = subprocess.run([sys.executable, '-I', '-c', script], cwd=work, env=env,
                             capture_output=True, text=True, check=True).stdout
        for text in (out, summary.read_text(encoding='utf-8')):
            self.assertIn('exception=ValueError where=bblove_v107_pilot.py:check_date:57 admrul_where=None', text)
            self.assertNotIn(self.SECRET, text)
            self.assertNotIn('http', text)



LATER = '20261110'


class NotYetEffective(unittest.TestCase):
    """A list row whose 시행일자 is after the collection date is excluded, never published."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw = self.root / 'raw'

    def rows(self, effective=None, history='현행', mst=None):
        target = row(1, title='세무조사 사무처리규정')
        if effective:
            target['시행일자'] = effective
            target['현행연혁구분'] = history
        if mst:
            target['행정규칙일련번호'] = mst
        return [target, row(2, title='국세 징수 사무처리규정'),
                row(3, '재정경제부', '소득세 납세절차', '예규')]

    def manifest(self):
        return json.loads((self.raw / 'manifest.json').read_text(encoding='utf-8'))

    def pending(self, manifest):
        return [e for e in manifest['excluded'] if e['reason'] == 'NOT_YET_EFFECTIVE']

    def details_requested(self, client):
        return [p['ID'] for e, p, _ in client.requests if e == 'lawService.do']

    def test_pending_row_is_excluded_and_its_body_is_never_requested(self):
        client = Fake(self.rows('20270101'))
        self.assertTrue(A.collect(client, self.raw, LATER))
        m = self.manifest()
        self.assertEqual(m['status'], 'COMPLETE')
        [p] = self.pending(m)
        self.assertEqual((p['id'], p['mst'], p['title'], p['effective'], p['history_class']),
                         ('101', '2100000000001', '세무조사 사무처리규정', '20270101', '현행'))
        self.assertNotIn('previous_edition_dropped', p)  # no previous manifest: exclusion only
        self.assertNotIn('2100000000001', self.details_requested(client))
        self.assertFalse((self.raw / p['path']).exists())
        self.assertEqual({e['id'] for e in m['documents']}, {'102', '103'})
        self.assertTrue(all(e['status'] == 'SUCCESS' for e in m['documents']))

    def test_previous_edition_is_marked_dropped_not_kept(self):
        self.assertTrue(A.collect(Fake(self.rows()), self.raw, DATE))
        old_mst = '2100000000001'
        self.assertIn('101', {e['id'] for e in self.manifest()['documents']})
        # New edition of the same rule (same 행정규칙ID), not yet in force.
        client = Fake(self.rows('20270101', mst='2100000000777'))
        self.assertTrue(A.collect(client, self.raw, LATER))
        m = self.manifest()
        [p] = self.pending(m)
        self.assertEqual((p['previous_edition_dropped'], p['previous_mst'], p['mst']),
                         (True, old_mst, '2100000000777'))
        self.assertNotIn('101', {e['id'] for e in m['documents']})
        dest = self.root / 'assets'
        A.build(self.raw, dest)
        index = json.loads((dest / 'admrul/index.json').read_text(encoding='utf-8'))
        self.assertNotIn('101', {e['id'] for e in index['documents'].values()})
        self.assertIn({'id': '101', 'title': '세무조사 사무처리규정', 'reason': 'NOT_YET_EFFECTIVE'},
                      index['excluded'])
        # The mark stays on later runs (and through a failed list) until the edition takes effect.
        self.assertTrue(A.collect(Fake(client.rows), self.raw, '20261111'))
        self.assertTrue(self.pending(self.manifest())[0]['previous_edition_dropped'])
        broken = Fake(client.rows)
        broken.rows = broken.rows[:1]
        self.assertFalse(A.collect(broken, self.raw, '20261112'))
        self.assertTrue(A.collect(Fake(client.rows), self.raw, '20261113'))
        self.assertEqual(self.pending(self.manifest())[0]['previous_mst'], old_mst)

    def test_rule_is_collected_once_effective(self):
        rows = self.rows('20261111')
        self.assertTrue(A.collect(Fake(rows), self.raw, LATER))
        self.assertEqual(len(self.pending(self.manifest())), 1)
        client = Fake(rows)
        self.assertTrue(A.collect(client, self.raw, '20261111'))
        m = self.manifest()
        self.assertEqual(self.pending(m), [])
        self.assertIn('2100000000001', self.details_requested(client))
        entry = next(e for e in m['documents'] if e['id'] == '101')
        self.assertEqual(entry['status'], 'SUCCESS')
        self.assertNotIn(A.NOT_YET_EFFECTIVE, entry['row'])

    def test_pending_rows_still_count_for_pages_totals_and_duplicates(self):
        rows = both_orgs(self.rows('20270101'))
        with self.assertRaisesRegex(ValueError, '^ADMRUL_DUPLICATE_ID$') as caught:
            A.catalog(Fake(rows + [dict(rows[0])]), self.root / 'dup', LATER)
        self.assertEqual(caught.exception.details['duplicate_kind'], ['same_serial'])
        class Short(Fake):
            def get(self, endpoint, params, original=False):
                doc, raw = super().get(endpoint, params, original)
                if endpoint == 'lawSearch.do':
                    doc['AdmRulSearch']['totalCnt'] = str(int(doc['AdmRulSearch']['totalCnt']) + 1)
                    raw = A.encode(doc)
                return doc, raw
        with self.assertRaisesRegex(ValueError, '^ADMRUL_CATALOG_INCOMPLETE$'):
            A.catalog(Short(rows), self.root / 'short', LATER)
        page = {'AdmRulSearch': {'totalCnt': '1', 'page': '2', 'admrul': [rows[0]]}}
        with self.assertRaisesRegex(ValueError, '^ADMRUL_CATALOG_COUNT_OR_PAGE$'):
            A.parse_page(page, '국세청', 1, LATER)
        # A ministry below ten stays blocked even when one of its rows is pending.
        small = [r for r in rows if A.current_org(r['소관부처명']) == '국세청'][:9]
        small += [r for r in rows if A.current_org(r['소관부처명']) == '재정경제부']
        client = Fake(small)
        client.rows = small
        self.assertFalse(A.collect(client, self.raw, LATER))
        self.assertEqual(json.loads((self.raw / 'attempt.json').read_text())['reason'],
                         'ADMRUL_ORG_CATALOG_TOO_SMALL')

    def test_history_class_check_skipped_only_for_pending_rows(self):
        page = lambda r: {'AdmRulSearch': {'totalCnt': '1', 'page': '1', 'admrul': [r]}}
        pending = self.rows('20270101', history='연혁')[0]
        [item], _ = A.parse_page(page(pending), '국세청', 1, LATER)
        self.assertEqual((item[A.NOT_YET_EFFECTIVE], item['현행연혁구분']), (True, '연혁'))
        self.assertTrue(A.collect(Fake(self.rows('20270101', history='연혁')), self.raw, LATER))
        self.assertEqual(self.pending(self.manifest())[0]['history_class'], '연혁')
        in_force = dict(self.rows()[0], 현행연혁구분='연혁')
        with self.assertRaisesRegex(ValueError, '^ADMRUL_NOT_CURRENT$'):
            A.parse_page(page(in_force), '국세청', 1, LATER)

    def test_publication_gates_still_reject_future_effective_bodies(self):
        r = row(1, title='세무조사 사무처리규정')
        future = dict(r, 시행일자='20270101')
        with self.assertRaisesRegex(ValueError, 'future-effective'):
            A.validate_raw(A.encode(detail(future)), future, LATER)
        with self.assertRaisesRegex(ValueError, 'future-effective'):
            A.checked_row(future, LATER)
        # A details response whose 시행일자 is future fails that document, never publishes it.
        client = Fake(self.rows(), {r['행정규칙일련번호']: detail(future)})
        self.assertTrue(A.collect(client, self.raw, LATER))
        entry = next(e for e in self.manifest()['documents'] if e['id'] == '101')
        self.assertEqual((entry['status'], entry['reason']), ('FAILED', 'ADMRUL_DETAIL_FAILED'))
        # build: a manifest row that is not yet effective is refused.
        self.raw2 = self.root / 'raw2'
        self.assertTrue(A.collect(Fake(self.rows()), self.raw2, LATER))
        m = json.loads((self.raw2 / 'manifest.json').read_text(encoding='utf-8'))
        m['documents'][0]['row']['시행일자'] = '20270101'
        (self.raw2 / 'manifest.json').write_bytes(A.encode(m))
        with self.assertRaisesRegex(ValueError, 'future-effective'):
            A.build(self.raw2, self.root / 'assets-x')
        # verify: an index entry that is not yet effective is refused.
        dest = self.root / 'assets'
        self.assertTrue(A.collect(Fake(self.rows()), self.root / 'raw3', LATER))
        A.build(self.root / 'raw3', dest)
        index = json.loads((dest / 'admrul/index.json').read_text(encoding='utf-8'))
        next(iter(index['documents'].values()))['eff'] = '2027-01-01'
        (dest / 'admrul/index.json').write_bytes(A.encode(index))
        with self.assertRaisesRegex(ValueError, 'future-effective'):
            A.verify(dest)

    def workflow_script(self, step_prefix, marker="<<'PY'\n"):
        import yaml
        flow = yaml.safe_load((ROOT / '.github/workflows/collect-admrul.yml').read_text(encoding='utf-8'))
        step = next(s for s in flow['jobs']['collect']['steps'] if s.get('name', '').startswith(step_prefix))
        return step['run'].split(marker, 1)[1].split('\nPY\n', 1)[0]

    def run_script(self, script, cwd, **extra_env):
        env = {k: v for k, v in os.environ.items() if k != 'GITHUB_STEP_SUMMARY'}
        env['GITHUB_WORKSPACE'] = str(ROOT)
        env['GITHUB_STEP_SUMMARY'] = str(cwd / 'summary.md')
        env.update(extra_env)
        out = subprocess.run([sys.executable, '-I', '-c', script], cwd=cwd, env=env,
                             capture_output=True, text=True, check=True).stdout
        summary = cwd / 'summary.md'
        return out, summary.read_text(encoding='utf-8') if summary.exists() else ''

    def test_build_verify_package_and_reports_with_pending_rows(self):
        work = self.root / 'work'
        self.raw = work / 'auto/admrul'
        self.assertTrue(A.collect(Fake(self.rows()), self.raw, DATE))
        client = Fake(self.rows('20270101', history='현행', mst='2100000000777'))
        client.credential = 'fixture-credential-only'
        self.assertTrue(A.collect(client, self.raw, LATER))
        dest = work / 'admrul-assets'
        A.build(self.raw, dest)
        meta(dest)
        A.verify(dest, merge_meta=True)
        # Package as the workflow does and write release-info.
        release = work / 'release'
        release.mkdir()
        (release / 'admrul-manifest.json').write_bytes((self.raw / 'manifest.json').read_bytes())
        subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/release_info.py'), '--release', str(release),
                        '--manifest', str(self.raw / 'manifest.json'), '--kind', 'admrul'],
                       check=True, capture_output=True)
        info = json.loads((release / 'release-info.json').read_text(encoding='utf-8'))
        self.assertEqual((info['collection_status'], info['collected_date']), ('COMPLETE', LATER))
        env = {**os.environ, 'LAW_OC': 'fixture-credential-only'}
        for target in (self.raw, dest, release):
            scan = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/secret_scan.py'), str(target)],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(scan.returncode, 0, scan.stdout + scan.stderr)
        # Progress notice and Job Summary: counts, history values and titles only.
        out, summary = self.run_script(self.workflow_script('Progress'), work)
        for text in (out, summary):
            self.assertIn('not_yet_effective=1 current_edition_listed=0 previous_edition_dropped=1 history_class=["현행"]', text)
            self.assertIn('세무조사 사무처리규정 (시행 20270101, 옛 판 빠짐)', text)
            for leaked in ('fixture-credential-only', 'http', 'OC=', '제1조'):
                self.assertNotIn(leaked, text)
        # Release notes carry counts only, never titles.
        notes, _ = self.run_script(self.workflow_script('Publish', "pending=$(python3 -I - <<'PY'\n"), work)
        self.assertEqual(notes.strip(), '시행 전 제외 1건(현행판 함께 수집 0건, 옛 판 빠짐 1건).')
        self.assertNotIn('세무조사', notes)



class PendingPair(unittest.TestCase):
    """In-force + not-yet-effective edition of one rule under one 행정규칙ID."""
    SECRET = 'fixture-credential-only'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw = self.root / 'raw'

    @staticmethod
    def pending(base, mst='2100000000777', **changes):
        r = dict(base, 행정규칙일련번호=mst, 시행일자='20270101', **changes)
        return r

    def rows(self, pending_first=False):
        current = row(1, title='세무조사 사무처리규정')
        pair = [self.pending(current), current]
        if not pending_first:
            pair.reverse()
        return pair + [row(2, title='국세 징수 사무처리규정'), row(3, '재정경제부', '소득세 납세절차', '예규')]

    def manifest(self):
        return json.loads((self.raw / 'manifest.json').read_text(encoding='utf-8'))

    def details_requested(self, client):
        return [p['ID'] for e, p, _ in client.requests if e == 'lawService.do']

    def assert_pair(self, client):
        m = self.manifest()
        self.assertEqual(m['status'], 'COMPLETE')
        doc = next(e for e in m['documents'] if e['id'] == '101')
        self.assertEqual((doc['mst'], doc['status']), ('2100000000001', 'SUCCESS'))
        self.assertEqual(doc['row'], {**{k: v for k, v in row(1, title='세무조사 사무처리규정').items()
                                         if k != '현행연혁구분'}, '요청부처': '국세청'})
        [p] = [e for e in m['excluded'] if e['reason'] == 'NOT_YET_EFFECTIVE']
        self.assertEqual((p['id'], p['mst'], p['current_edition_listed'], p['current_edition_mst']),
                         ('101', '2100000000777', True, '2100000000001'))
        self.assertNotIn('previous_edition_dropped', p)
        self.assertNotIn('2100000000777', self.details_requested(client))
        self.assertIn('2100000000001', self.details_requested(client))
        return m

    def test_pair_collects_in_force_edition_and_excludes_pending(self):
        client = Fake(self.rows())
        self.assertTrue(A.collect(client, self.raw, LATER))
        self.assert_pair(client)

    def test_pair_order_and_pages_do_not_matter(self):
        client = Fake(self.rows(pending_first=True))
        self.assertTrue(A.collect(client, self.raw, LATER))
        self.assert_pair(client)
        # The two editions on different pages (101 rows for 국세청).
        filler = [row(10 + i, title=f'인사 규정 {i}') for i in range(99)]
        current = row(1, title='세무조사 사무처리규정')
        rows = [current] + filler + [row(2, title='국세 징수 사무처리규정'), self.pending(current)]
        rows.append(row(3, '재정경제부', '소득세 납세절차', '예규'))
        self.raw = self.root / 'paged'
        client = Fake(rows)
        self.assertTrue(A.collect(client, self.raw, LATER))
        self.assertEqual(sum(e == 'lawSearch.do' and p['org'] == '1210000' for e, p, _ in client.requests), 2)
        self.assert_pair(client)

    def kinds(self, rows):
        with self.assertRaisesRegex(ValueError, '^ADMRUL_DUPLICATE_ID$') as caught:
            A.check_duplicates(rows)
        return caught.exception.details

    def test_each_rejected_duplicate_kind(self):
        current = dict(row(1, title='세무조사 사무처리규정'), 요청부처='국세청')
        pend = dict(self.pending(current), **{A.NOT_YET_EFFECTIVE: True})
        def other(r, **kw):
            return dict(r, 행정규칙일련번호=kw.pop('mst', '2100000000999'), **kw)
        cases = {
            'more_than_two': [current, pend, other(pend)],
            'same_serial': [current, dict(current)],
            'cross_org': [current, other(pend, 요청부처='재정경제부')],
            'pending_pending': [pend, other(pend)],
            'effective_effective': [current, other(current)],
            'pending_effective_mismatch': [current, other(pend, 소관부처명='국세상담센터')],
        }
        for kind, rows in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.kinds([dict(r) for r in rows])['duplicate_kind'], [kind])
        self.assertEqual(self.kinds([current, other(pend, 행정규칙종류='고시')])['duplicate_kind'],
                         ['pending_effective_mismatch'])
        self.assertEqual(self.kinds([current, other(pend, 행정규칙종류='국세청공고')])['duplicate_kind'],
                         ['pending_effective_mismatch'])
        # Priority when two kinds overlap.
        overlaps = {
            'more_than_two': [current, dict(current), other(current, 요청부처='재정경제부')],
            'same_serial': [current, dict(pend, 행정규칙일련번호=current['행정규칙일련번호'], 요청부처='재정경제부')],
            'cross_org': [pend, other(pend, 요청부처='재정경제부')],
            'pending_pending': [pend, other(pend, 소관부처명='국세상담센터')],
            'effective_effective': [current, other(current, 행정규칙종류='고시')],
        }
        for kind, rows in overlaps.items():
            with self.subTest(overlap=kind):
                self.assertEqual(self.kinds([dict(r) for r in rows])['duplicate_kind'], [kind])
        # Several repeated IDs: sorted kinds, ID count and per-kind same_org/same_title counts.
        second = dict(row(2, title='국세 징수 사무처리규정'), 요청부처='국세청')
        third = dict(row(3, title='부가 규정'), 요청부처='국세청')
        details = self.kinds([current, other(current), second, other(second, 행정규칙명='다른 제목'),
                              third, dict(third), pend])
        self.assertEqual(details, {'duplicate_kind': ['effective_effective', 'more_than_two', 'same_serial'],
                                   'duplicate_ids': 3,
                                   'duplicate_detail': {
                                       'more_than_two': {'ids': 1, 'same_org': 1, 'same_title': 1},
                                       'effective_effective': {'ids': 1, 'same_org': 1, 'same_title': 0},
                                       'same_serial': {'ids': 1, 'same_org': 1, 'same_title': 1}}})
        # An accepted pair next to a bad repeat does not hide the failure.
        self.assertEqual(self.kinds([current, pend, second, other(second)])['duplicate_kind'],
                         ['effective_effective'])

    def test_ministry_prefixes_in_current_and_pending_pairs(self):
        for kind, reason in (('계약예규', 'OUTSIDE_KINDS'), ('고시', A.NOT_YET_EFFECTIVE)):
            with self.subTest(kind=kind):
                current = row(1, '재정경제부', '소득세 납세절차', f'기획재정부{kind}')
                pending = self.pending(current, 행정규칙종류=f'재정경제부{kind}')
                client = Fake([current, pending, row(2)])
                self.assertTrue(A.collect(client, self.root / kind, DATE))
                manifest = json.loads((self.root / kind / 'manifest.json').read_bytes())
                excluded = [e for e in manifest['excluded'] if e['id'] == '101']
                self.assertNotIn(pending['행정규칙일련번호'], self.details_requested(client))
                if kind == '계약예규':
                    self.assertEqual([e['reason'] for e in excluded], [reason, reason])
                    self.assertNotIn(current['행정규칙일련번호'], self.details_requested(client))
                else:
                    [entry] = excluded
                    self.assertEqual(entry['reason'], reason)
                    self.assertTrue(entry['current_edition_listed'])
                    self.assertIn(current['행정규칙일련번호'], self.details_requested(client))

    def test_both_in_force_editions_still_fail_after_effective_date(self):
        # Fixed on purpose: no rule picks one of two in-force editions (needs a design decision).
        rows = self.rows()
        client = Fake(rows)
        self.assertFalse(A.collect(client, self.raw, '20270101'))
        att = json.loads((self.raw / 'attempt.json').read_text())
        self.assertEqual((att['reason'], att['duplicate_kind'], att['duplicate_ids']),
                         ('ADMRUL_DUPLICATE_ID', ['effective_effective'], 1))
        self.assertEqual(self.manifest()['catalog_failure'], 'ADMRUL_DUPLICATE_ID')

    def test_out_of_scope_in_force_row_gets_no_listed_mark(self):
        current = row(1, '재정경제부', '인사관리규정')  # 재정경제부 without a tax word: excluded by scope
        pending = self.pending(current, 행정규칙명='세무 인사관리규정')
        client = Fake([current, pending, row(2, title='국세 징수 사무처리규정'),
                       row(3, '재정경제부', '소득세 납세절차', '예규')])
        self.assertTrue(A.collect(client, self.raw, LATER))
        m = self.manifest()
        [p] = [e for e in m['excluded'] if e['reason'] == 'NOT_YET_EFFECTIVE']
        self.assertNotIn('current_edition_listed', p)
        self.assertNotIn('previous_edition_dropped', p)
        self.assertNotIn('101', {e['id'] for e in m['documents']})

    def test_previous_dropped_mark_is_not_carried_into_a_pair(self):
        current = row(1, title='세무조사 사무처리규정')
        # Run 1: only the pending edition is listed after the old one was collected -> dropped mark.
        self.assertTrue(A.collect(Fake([current] + self.rows()[2:]), self.raw, DATE))
        self.assertTrue(A.collect(Fake([self.pending(current)] + self.rows()[2:]), self.raw, LATER))
        self.assertTrue(next(e for e in self.manifest()['excluded']
                             if e['reason'] == 'NOT_YET_EFFECTIVE')['previous_edition_dropped'])
        # Run 2: both editions listed -> pair, no carried dropped mark.
        client = Fake(self.rows())
        self.assertTrue(A.collect(client, self.raw, '20261111'))
        self.assert_pair(client)

    def test_rerun_reuses_in_force_original(self):
        self.assertTrue(A.collect(Fake(self.rows()), self.raw, LATER))
        client = Fake(self.rows())
        self.assertTrue(A.collect(client, self.raw, '20261111'))
        self.assertEqual(self.details_requested(client), [])
        self.assertTrue(all(e.get('reused') for e in self.manifest()['documents']))
        same_day = Fake(self.rows(), stop_after=0)
        self.assertTrue(A.collect(same_day, self.raw, '20261111'))
        self.assertEqual(same_day.calls, 0)

    def test_pair_keeps_page_and_total_checks(self):
        rows = both_orgs(self.rows())
        class Short(Fake):
            def get(self, endpoint, params, original=False):
                doc, raw = super().get(endpoint, params, original)
                if endpoint == 'lawSearch.do':
                    doc['AdmRulSearch']['totalCnt'] = str(int(doc['AdmRulSearch']['totalCnt']) + 1)
                    raw = A.encode(doc)
                return doc, raw
        with self.assertRaisesRegex(ValueError, '^ADMRUL_CATALOG_INCOMPLETE$'):
            A.catalog(Short(rows), self.root / 'short', LATER)
        class Moved(Fake):
            def get(self, endpoint, params, original=False):
                doc, raw = super().get(endpoint, params, original)
                if endpoint == 'lawSearch.do':
                    doc['AdmRulSearch']['page'] = '9'
                    raw = A.encode(doc)
                return doc, raw
        with self.assertRaisesRegex(ValueError, '^ADMRUL_CATALOG_COUNT_OR_PAGE$'):
            A.catalog(Moved(rows), self.root / 'moved', LATER)
        # The pair counts toward the ministry total and the ten-row minimum.
        nts = [r for r in rows if A.current_org(r['소관부처명']) == '국세청']
        self.assertEqual(len(A.catalog(Fake(rows), self.root / 'ok', LATER)), len(rows))
        self.assertGreaterEqual(len(nts), 10)

    def test_build_verify_package_and_reports_with_a_pair(self):
        work = self.root / 'work'
        self.raw = work / 'auto/admrul'
        client = Fake(self.rows())
        client.credential = self.SECRET
        self.assertTrue(A.collect(client, self.raw, LATER))
        m = self.manifest()
        self.assertEqual(len({e['id'] for e in m['documents']}), len(m['documents']))
        self.assertIn('101', {e['id'] for e in m['excluded']})
        self.assertTrue(A.collection_complete(m['documents']))
        dest = work / 'admrul-assets'
        A.build(self.raw, dest)
        meta(dest)
        A.verify(dest, merge_meta=True)
        index = json.loads((dest / 'admrul/index.json').read_text(encoding='utf-8'))
        published = {e['mst'] for e in index['documents'].values()}
        self.assertIn('2100000000001', published)
        self.assertNotIn('2100000000777', published)
        self.assertFalse((dest / 'admrul/docs/2100000000777.json').exists())
        release = work / 'release'
        release.mkdir()
        (release / 'admrul-manifest.json').write_bytes((self.raw / 'manifest.json').read_bytes())
        subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/release_info.py'), '--release', str(release),
                        '--manifest', str(self.raw / 'manifest.json'), '--kind', 'admrul'],
                       check=True, capture_output=True)
        env = {**os.environ, 'LAW_OC': self.SECRET}
        for target in (self.raw, dest, release):
            scan = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/secret_scan.py'), str(target)],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(scan.returncode, 0, scan.stdout + scan.stderr)
        helper = NotYetEffective()
        out, summary = helper.run_script(helper.workflow_script('Progress'), work)
        for text in (out, summary):
            self.assertIn('not_yet_effective=1 current_edition_listed=1 previous_edition_dropped=0', text)
            self.assertIn('세무조사 사무처리규정 (시행 20270101, 현행판 함께 수집)', text)
        notes, _ = helper.run_script(helper.workflow_script('Publish', "pending=$(python3 -I - <<'PY'\n"), work)
        self.assertEqual(notes.strip(), '시행 전 제외 1건(현행판 함께 수집 1건, 옛 판 빠짐 0건).')

    def test_duplicate_report_has_no_ids_titles_urls_or_secrets(self):
        class Echo(Fake):
            def get(self, endpoint, params, original=False):
                doc, raw = super().get(endpoint, params, original)
                if endpoint == 'lawSearch.do':
                    doc['echo'] = 'https://test.invalid/?OC=' + self.credential
                return doc, A.encode(doc)
        work = self.root / 'work'
        self.raw = work / 'auto/admrul'
        rows = self.rows()
        rows.append(dict(rows[-1], 행정규칙일련번호='2100000000555'))  # 재정경제부 effective_effective
        self.assertFalse(A.collect(Echo(rows), self.raw, LATER))
        text = (self.raw / 'attempt.json').read_text(encoding='utf-8')
        att = json.loads(text)
        self.assertEqual(set(att), {'status', 'reason', 'api_calls', 'duplicate_kind', 'duplicate_ids',
                                    'duplicate_detail'})
        helper = NotYetEffective()
        out, summary = helper.run_script(helper.workflow_script('Progress'), work)
        for blob in (text, out, summary):
            for leaked in (self.SECRET, 'http', 'OC=', '103', '2100000000', '소득세', '세무조사'):
                self.assertNotIn(leaked, blob)
        for blob in (out, summary):
            self.assertIn('attempt=FAILED/ADMRUL_DUPLICATE_ID duplicate_ids=1 '
                          'duplicate_kind(ids/same_org/same_title)=effective_effective:1/1/1', blob)
        # Unexpected shapes in attempt.json are filtered, not echoed.
        (self.raw / 'attempt.json').write_text(json.dumps({
            'status': 'FAILED', 'reason': 'ADMRUL_DUPLICATE_ID', 'duplicate_ids': 'https://x.invalid',
            'duplicate_kind': ['세무조사 규정', 'same_serial'],
            'duplicate_detail': {'same_serial': {'ids': 'x?OC=' + self.SECRET}}}))
        out, _ = helper.run_script(helper.workflow_script('Progress'), work)
        self.assertIn('duplicate_ids=None duplicate_kind(ids/same_org/same_title)=None:None/None/None,'
                      'same_serial:None/None/None', out)
        for leaked in (self.SECRET, 'http', '세무조사'):
            self.assertNotIn(leaked, out)



def old_exclusion(row, extra_titles=()):
    """Scope before 국세청 took every title (current Release assets were built with it)."""
    org = A.current_org(row['소관부처명'])
    if org not in A.ORG:
        return 'OUTSIDE_ORGANIZATIONS'
    if row['행정규칙종류'] not in A.KINDS:
        return 'OUTSIDE_KINDS'
    if '관세' in row['행정규칙명']:
        return 'CUSTOMS_EXCLUDED'
    words = ('세', '조세', '국세', '조사', '징수', '체납', '부가', '소득', '법인', '상속', '증여')
    return None if any(k in row['행정규칙명'] for k in words) else 'NO_TAX_KEYWORD'


class Scope(unittest.TestCase):
    """국세청: every 훈령·예규·고시. 재정경제부: title words, '관세' out unless '국세' too."""
    SECRET = 'fixture-credential-only'
    NTS_NO_WORD = [('홈택스 이용에 관한 규정', '훈령'), ('간편장부 고시', '고시'),
                   ('공동주택 기준시가', '고시'), ('소송사무처리규정', '훈령')]
    MOFE_NEW = ['정보교환협정에 따른 금융정보자동교환 이행규정', '성실신고확인서',
                '전자수입인지제도 운영에 관한 고시', '고유목적사업준비금 손금산입특례대상 문화예술단체']

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def rows(self):
        rows = [row(i, '국세청', t, k) for i, (t, k) in enumerate(self.NTS_NO_WORD, 1)]
        rows.append(row(5, '국세청', '관세 환급 사무 협조 규정', '훈령'))
        rows += [row(10 + i, '재정경제부', t, '고시') for i, t in enumerate(self.MOFE_NEW)]
        rows.append(row(20, '재정경제부', '국세 및 관세 관계법규 해석에 관한 업무처리지침'))
        rows.append(row(21, '기획재정부', '성실신고확인서 작성 요령', '예규'))
        rows += [row(30, '재정경제부', '회계처리지침'), row(31, '재정경제부', '관세 품목분류 고시', '고시'),
                 row(32, '재정경제부', '보조금 확인지침'), row(33, '국세청', '세무 업무 지침', '지침')]
        return rows

    IN_SCOPE = {'101', '102', '103', '104', '105', '110', '111', '112', '113', '120', '121'}

    def test_nts_titles_are_not_filtered_but_kinds_are(self):
        for title in ('홈택스 이용에 관한 규정', '관세 환급 사무 협조 규정', '인사관리규정'):
            for kind in sorted(A.KINDS):
                self.assertIsNone(A.exclusion(row(1, '국세청', title, kind)), (title, kind))
            self.assertEqual(A.exclusion(row(1, '국세청', title, '지침')), 'OUTSIDE_KINDS')
            self.assertEqual(A.exclusion(row(1, '국세청', title, '공고')), 'OUTSIDE_KINDS')

    def test_mofe_words_and_customs(self):
        for org in ('재정경제부', '기획재정부'):
            ex = lambda t, k='고시': A.exclusion(row(1, org, t, k))
            self.assertEqual(ex('회계처리지침'), 'NO_TAX_KEYWORD')
            # '인지' alone is not a word: it would match 확인지침.
            self.assertEqual(ex('보조금 확인지침'), 'NO_TAX_KEYWORD')
            for word in ('정보교환', '성실신고', '수입인지', '손금'):
                self.assertIn(word, A.KEYWORDS)
                self.assertIsNone(ex(f'{word} 처리 기준'), word)
            self.assertEqual(ex('관세 품목분류 고시'), 'CUSTOMS_EXCLUDED')
            self.assertEqual(ex('관세 징수 규정'), 'CUSTOMS_EXCLUDED')  # tax word does not lift customs
            self.assertIsNone(ex('국세 및 관세 관계법규 해석에 관한 업무처리지침', '훈령'))
            self.assertEqual(ex('성실신고확인서', '지침'), 'OUTSIDE_KINDS')

    def test_sub_agency_and_other_ministries_stay_out(self):
        for title in ('국세상담 운영 규정', '세무 상담 사무처리규정'):
            self.assertEqual(A.exclusion(row(1, '국세상담센터', title)), 'OUTSIDE_ORGANIZATIONS')
        self.assertEqual(A.exclusion(row(1, '관세청', '관세 조사 규정')), 'OUTSIDE_ORGANIZATIONS')

    def test_four_paths_agree_end_to_end(self):
        work = self.root / 'work'
        raw = work / 'auto/admrul'
        client = Fake(self.rows())
        client.credential = self.SECRET
        self.assertTrue(A.collect(client, raw, DATE))
        m = json.loads((raw / 'manifest.json').read_text(encoding='utf-8'))
        # 1. list rows (with 요청부처)
        listed = {e['id'] for e in m['documents']}
        self.assertTrue(self.IN_SCOPE <= listed)
        self.assertFalse({'130', '131', '132', '133'} & listed)
        self.assertEqual({e['id']: e['reason'] for e in m['excluded'] if e['id'] in {'130', '131', '132', '133'}},
                         {'130': 'NO_TAX_KEYWORD', '131': 'CUSTOMS_EXCLUDED', '132': 'NO_TAX_KEYWORD',
                          '133': 'OUTSIDE_KINDS'})
        # 2. validate_raw on the detail during collect
        self.assertTrue(all(e['status'] == 'SUCCESS' for e in m['documents']))
        # validate_raw directly with a row that has no 요청부처 (the build/verify shape)
        for e in m['documents']:
            r = A.checked_row(e['row'], DATE)
            self.assertNotIn('요청부처', r)
            actual, _ = A.validate_raw((raw / e['path']).read_bytes(), r, DATE)
            self.assertIsNone(A.exclusion(actual))
        # 3. build and 4. verify
        dest = work / 'admrul-assets'
        stats = A.build(raw, dest)
        self.assertEqual(stats['documents'], len(m['documents']))
        meta(dest)
        A.verify(dest, merge_meta=True)
        index = json.loads((dest / 'admrul/index.json').read_text(encoding='utf-8'))
        self.assertEqual({e['id'] for e in index['documents'].values()}, listed)
        groups = json.loads((dest / 'meta.json').read_text(encoding='utf-8'))['groups']
        self.assertIn('홈택스 이용에 관한 규정 (국세청 훈령 101)', groups)
        self.assertIn('국세 및 관세 관계법규 해석에 관한 업무처리지침 (재정경제부 훈령 120)', groups)
        env = {**os.environ, 'LAW_OC': self.SECRET}
        for target in (raw, dest):
            scan = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/secret_scan.py'), str(target)],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(scan.returncode, 0, scan.stdout + scan.stderr)

    def test_out_of_scope_rule_is_rejected_after_the_list(self):
        raw = self.root / 'raw'
        self.assertTrue(A.collect(Fake(self.rows()), raw, DATE))
        m = json.loads((raw / 'manifest.json').read_text(encoding='utf-8'))
        e = next(e for e in m['documents'] if e['id'] == '110')
        out = A.checked_row(dict(e['row'], 행정규칙명='회계처리지침'), DATE)
        with self.assertRaisesRegex(ValueError, '^ADMRUL_METADATA_MISMATCH$'):
            A.validate_raw(A.encode(detail(dict(e['row'], 행정규칙명='회계처리지침'))), out, DATE)
        dest = self.root / 'assets'
        A.build(raw, dest)
        index = json.loads((dest / 'admrul/index.json').read_text(encoding='utf-8'))
        group = next(g for g, v in index['documents'].items() if v['id'] == '110')
        item = index['documents'].pop(group)
        item['org'] = '국세상담센터'
        index['documents'][f"{item['t']} (국세상담센터 {item['kc']} {item['id']})"] = item
        (dest / 'admrul/index.json').write_bytes(A.encode(index))
        with self.assertRaisesRegex(ValueError, '^ADMRUL_ASSET_METADATA$'):
            A.verify(dest)

    def test_mofe_pair_in_scope(self):
        current = row(1, '재정경제부', '정보교환협정에 따른 금융정보자동교환 이행규정', '고시')
        pending = dict(current, 행정규칙일련번호='2100000000777', 시행일자='20270101')
        raw = self.root / 'raw'
        client = Fake([pending, current, row(2, title='국세 징수 사무처리규정')])
        self.assertTrue(A.collect(client, raw, LATER))
        m = json.loads((raw / 'manifest.json').read_text(encoding='utf-8'))
        doc = next(e for e in m['documents'] if e['id'] == '101')
        self.assertEqual((doc['mst'], doc['status']), ('2100000000001', 'SUCCESS'))
        [p] = [e for e in m['excluded'] if e['reason'] == 'NOT_YET_EFFECTIVE']
        self.assertEqual((p['id'], p['mst'], p['current_edition_listed'], p['current_edition_mst']),
                         ('101', '2100000000777', True, '2100000000001'))
        self.assertNotIn('2100000000777', [q['ID'] for ep, q, _ in client.requests if ep == 'lawService.do'])

    def test_scope_field_in_manifest_and_index_and_optional_in_verify(self):
        raw, dest = self.root / 'raw', self.root / 'assets'
        self.assertTrue(A.collect(Fake(self.rows()), raw, DATE))
        m = json.loads((raw / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual((m['policy'], m['scope']), ('tax-admrul-v1-no-customs', 'nts-all+mofe-keywords-3+extra-list-2'))
        A.build(raw, dest)
        path = dest / 'admrul/index.json'
        index = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual((index['policy'], index['scope']), (A.POLICY, A.SCOPE))
        expected = A.verify(dest)
        # The previous scope value (a Release published before this scope) verifies as well.
        for value in ('missing', 'other-scope', None, 'nts-all+mofe-keywords-3+extra-list-1'):
            changed = dict(index)
            if value == 'missing':
                changed.pop('scope')
            else:
                changed['scope'] = value
            path.write_bytes(A.encode(changed))
            self.assertEqual(A.verify(dest), expected)
        path.write_bytes(A.encode(dict(index, policy='other')))
        with self.assertRaisesRegex(ValueError, '^ADMRUL_INDEX_INVALID$'):
            A.verify(dest)

    def test_assets_built_with_the_old_scope_still_verify(self):
        raw, dest = self.root / 'raw', self.root / 'assets'
        rows = self.rows() + [row(40, '국세청', '세무조사 사무처리규정'), row(41, '재정경제부', '소득세 납세절차', '예규')]
        with patch.object(A, 'exclusion', old_exclusion), patch.object(A, 'SCOPE', None):
            self.assertTrue(A.collect(Fake(rows), raw, DATE))
            A.build(raw, dest)
        index = json.loads((dest / 'admrul/index.json').read_text(encoding='utf-8'))
        index.pop('scope')  # current Release form: no scope field
        (dest / 'admrul/index.json').write_bytes(A.encode(index))
        self.assertEqual({e['id'] for e in index['documents'].values()}, {'140', '141'})
        meta(dest)
        self.assertEqual(A.verify(dest, merge_meta=True)['documents'], 2)

    def test_workflow_reports_documents_by_ministry_and_exclusions_by_reason(self):
        work = self.root / 'work'
        raw = work / 'auto/admrul'
        client = Fake(self.rows())
        client.credential = self.SECRET
        self.assertTrue(A.collect(client, raw, DATE))
        helper = NotYetEffective()
        out, summary = helper.run_script(helper.workflow_script('Progress'), work)
        expected = ('scope=nts-all+mofe-keywords-3+extra-list-2 docs_by_org={"국세청": 5, "기획재정부": 1, "재정경제부": 5} '
                    'excluded_by_reason={"CUSTOMS_EXCLUDED": 1, "NO_TAX_KEYWORD": 3, "OUTSIDE_KINDS": 5}')
        self.assertIn(f'::notice title=admrul 범위::{expected}', out)
        self.assertIn(f'`{expected}`', summary)
        for blob in (out, summary):
            for leaked in (self.SECRET, 'http', 'OC=', '홈택스', '회계처리'):
                self.assertNotIn(leaked, blob)
        # Unexpected values are replaced, not echoed.
        m = json.loads((raw / 'manifest.json').read_text(encoding='utf-8'))
        m['scope'] = 'https://x.invalid/?OC=' + self.SECRET
        m['documents'][0]['row']['소관부처명'] = 'OC=' + self.SECRET
        m['excluded'][0]['reason'] = '홈택스 이용'
        (raw / 'manifest.json').write_text(json.dumps(m, ensure_ascii=False), encoding='utf-8')
        out, summary = helper.run_script(helper.workflow_script('Progress'), work)
        self.assertIn('scope=None docs_by_org={"국세청": 4, "기타": 1,', out)
        self.assertIn('"UNKNOWN": 1', out)
        for blob in (out, summary):
            for leaked in (self.SECRET, 'http', 'OC=', '홈택스'):
                self.assertNotIn(leaked, blob)

    def collect_with_step_outputs(self, client, expected_exit):
        output = self.root / 'output'
        raw = self.root / 'auto/admrul'
        env = {'LAW_OC': 'fixture-credential-only', 'GITHUB_OUTPUT': str(output),
               'GITHUB_STEP_SUMMARY': str(self.root / 'collect-summary.md')}
        with fake_remote_ledger('ADMRUL_DAILY_CALLS'), patch.dict(os.environ, env), \
             patch.object(sys, 'argv', ['admrul', 'collect', '--out', str(raw), '--partial-ok']), \
             patch.object(A, 'Client', return_value=client), patch.object(A, 'today', return_value=DATE):
            self.assertEqual(A.main(), expected_exit)
        self.assertNotIn('fixture-unsafe-kind', output.read_text(encoding='utf-8'))
        return dict(line.split('=', 1) for line in output.read_text(encoding='utf-8').splitlines())

    def test_workflow_reports_observed_normalized_and_mapped_kinds(self):
        short_kind = '기획재정부국무총리훈령'
        long_kind = '가' * 16
        spaced_kind = '훈 령'
        unsafe_kind = 'https://x.invalid/\nunsafe=fixture-unsafe-kind'
        kinds = ('국세청훈령', '공고', '123', 'A2', spaced_kind, short_kind, long_kind, unsafe_kind)
        rows = [row(i, kind=kind) for i, kind in enumerate(kinds, 1)]
        rows += [row(20, '재정경제부', '소득세 납세절차', '기획재정부예규'),
                 row(21, '재정경제부', '소득세 납세절차', '123')]
        outputs = self.collect_with_step_outputs(Fake(rows), 0)
        helper = NotYetEffective()
        out, summary = helper.run_script(helper.workflow_script('Progress'), self.root,
                                         KINDS_OBSERVED=outputs['kinds_observed'],
                                         KINDS_MAPPED=outputs['kinds_mapped'])
        common = {'공고': 1, '숫자': 1, '영문숫자': 1, '빈칸 든 한글': 1,
                  short_kind: 1, '한글 16자 이상': 1, '그 밖': 1, '지침': 2}
        expected = {
            'kinds_observed': {'국세청': {**common, '국세청훈령': 1},
                               '재정경제부': {'기획재정부예규': 1, '숫자': 1, '훈령': 8}},
            'kinds_normalized': {'국세청': {**common, '훈령': 1},
                                 '재정경제부': {'예규': 1, '숫자': 1, '훈령': 8}},
            'kinds_mapped': {'국세청훈령→훈령': 1, '기획재정부예규→예규': 1},
        }
        for name, counts in expected.items():
            [value] = [line.split(f'{name}=', 1)[1] for line in out.splitlines() if f'{name}=' in line]
            self.assertEqual(json.loads(value), counts)
            self.assertIn(f'`{name}={value}`', summary)
            for kind in ('123', 'A2', spaced_kind, long_kind, 'fixture-unsafe-kind', 'https://x.invalid'):
                self.assertNotIn(kind, value)

    def test_observed_kinds_survive_empty_scope_catalog_cleanup(self):
        raw = self.root / 'auto/admrul'
        rows = [row(kind='국세청지침'), row(2, '재정경제부', '인사관리규정', '재정경제부훈령')]
        outputs = self.collect_with_step_outputs(Fake(rows), 1)
        self.assertEqual(outputs['exit_reason'], 'RUN_FAILURE ADMRUL_SCOPE_EMPTY')
        self.assertFalse((raw / 'catalog').exists())
        self.assertEqual(json.loads(outputs['kinds_observed']),
                         {'국세청': {'국세청지침': 1, '지침': 9}, '재정경제부': {'재정경제부훈령': 1, '훈령': 9}})
        self.assertEqual(json.loads(outputs['kinds_mapped']), {'재정경제부훈령→훈령': 1})



def scope2_exclusion(row):
    """Scope 'nts-all+mofe-keywords-2', before the 재정경제부 titles were narrowed."""
    org = A.current_org(row['소관부처명'])
    if org not in A.ORG:
        return 'OUTSIDE_ORGANIZATIONS'
    if row['행정규칙종류'] not in A.KINDS:
        return 'OUTSIDE_KINDS'
    if org == '국세청':
        return None
    title = row['행정규칙명']
    if '관세' in title and '국세' not in title:
        return 'CUSTOMS_EXCLUDED'
    return None if any(k in title for k in A.KEYWORDS) else 'NO_TAX_KEYWORD'


class MofeNarrow(unittest.TestCase):
    """'세' inside 시행세칙·세부 etc. is not a tax word; '국세청' does not lift the customs exclusion."""
    ORGS = ('재정경제부', '기획재정부')
    DROPPED = ['세계은행 초급전문가 및 중견전문가 파견 및 관리 규정',
               '세입·세출외거래 회계처리지침',
               '수복지역내 국유화 된 토지의 매각 및 대부에 관한 세부처리 기준',
               '재정경제부 당직 및 비상근무 시행세칙',
               '재정경제부 보안업무 시행세칙',
               '재정경제부소관 국가정보자료관리 세부시행규칙',
               '재정경제부 소관 법령에 따른 행정처분 및 과태료의 가중처분에 관한 세부지침']
    KEPT = ['공직퇴임세무사의 공익목적 수임범위에 관한 고시',
            '교육세법 시행령 제4조제2항제13호의 규정에 의한 재정경제부장관이 정하여 고시하는 대출',
            '국제거래가격과세조정심의위원회의 운영규정',
            '대한민국 정부와 미합중국 정부 간의 국제 납세의무 준수 촉진을 위한 협정에 따른 금융정보자동교환 이행규정',
            '국세 및 관세 관계법규 해석에 관한 업무처리지침',
            '양도소득 세부담 경감 기준', '세부담 완화 고시']
    CUSTOMS = ['국세청 관세 협조 규정', '덤핑방지관세부과 징수 규정']

    def test_mofe_titles(self):
        for org in self.ORGS:
            for kind in sorted(A.KINDS):
                ex = lambda t: A.exclusion(row(1, org, t, kind))
                for title in self.DROPPED:
                    self.assertEqual(ex(title), 'NO_TAX_KEYWORD', (org, title))
                for title in self.KEPT:
                    self.assertIsNone(ex(title), (org, title))
                for title in self.CUSTOMS:
                    self.assertEqual(ex(title), 'CUSTOMS_EXCLUDED', (org, title))

    def test_nts_titles_still_unfiltered(self):
        for title in ['국세청 세무조사 시행세칙', '국세청 관세 협조 규정'] + self.DROPPED + self.CUSTOMS:
            self.assertIsNone(A.exclusion(row(1, '국세청', title)), title)

    def test_dropped_rule_is_listed_as_excluded_and_never_published(self):
        rows = [row(i, '재정경제부', t) for i, t in enumerate(self.DROPPED + self.KEPT[:4], 1)]
        rows.append(row(50, '국세청', '국세청 세무조사 시행세칙'))
        with tempfile.TemporaryDirectory() as temp:
            raw, dest = Path(temp) / 'raw', Path(temp) / 'assets'
            client = Fake(rows)
            self.assertTrue(A.collect(client, raw, DATE))
            m = json.loads((raw / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(m['scope'], 'nts-all+mofe-keywords-3+extra-list-2')
            reasons = {e['title']: e['reason'] for e in m['excluded']}
            self.assertTrue(all(reasons.get(t) == 'NO_TAX_KEYWORD' for t in self.DROPPED))
            self.assertEqual({e['title'] for e in m['documents']}, set(self.KEPT[:4]) | {'국세청 세무조사 시행세칙'})
            requested = {p['ID'] for e, p, _ in client.requests if e == 'lawService.do'}
            self.assertFalse(requested & {r['행정규칙일련번호'] for r in rows[:len(self.DROPPED)]})
            A.build(raw, dest)
            self.assertEqual(A.verify(dest)['documents'], 5)

    def test_only_narrows_for_every_title_in_this_file(self):
        import ast
        titles = {n.value for n in ast.walk(ast.parse(Path(__file__).read_text(encoding='utf-8')))
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and re.search('[가-힣]', n.value) and len(n.value) < 120}
        self.assertGreater(len(titles), 50)
        for title in sorted(titles):
            for org in ('국세청', '재정경제부', '기획재정부', '국세상담센터'):
                for kind in ('훈령', '예규', '고시', '지침'):
                    r = row(1, org, title, kind)
                    if scope2_exclusion(r):
                        self.assertTrue(A.exclusion(r), (org, kind, title))


LINK = 'http://law.go.kr/flDownload.do?flSeq='


def attached(body, links, names, supplement=None, r=None):
    d = detail(r or row(), body)
    d['AdmRulService']['첨부파일'] = {'첨부파일링크': links, '첨부파일명': names}
    if supplement is not None:
        d['AdmRulService']['부칙'] = supplement
    return d


class RecoveredBodies(unittest.TestCase):
    """Repeated article numbers and bodies posted only as images/attachments."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw, self.dest = self.root / 'raw', self.root / 'assets'

    def rows(self, body):
        stats = {}
        return A.article_rows(body, stats), stats

    def test_same_article_printed_twice_around_a_heading_is_kept_once(self):
        arts, stats = self.rows('제1조(목적) 합성 목적.\n제2조(기한) 합성 기한.\n제3장 보칙\n제2조(기한) 합성 기한.')
        self.assertEqual(arts, [['제1조', '목적', '제1조(목적) 합성 목적.'],
                                ['제2조', '기한', '제2조(기한) 합성 기한.\n제3장 보칙']])
        self.assertEqual(stats['articles_merged'], 1)
        # The heading may sit in the later copy; its text is kept, at the first copy's place.
        arts, stats = self.rows('제1조(목적) 합성.\n제1조(목적) 합성.\n제2절 합성 절\n제2조(기한) 합성 기한.')
        self.assertEqual(arts[0], ['제1조', '목적', '제1조(목적) 합성.\n제2절 합성 절'])
        self.assertEqual(len(arts), 2)
        arts, stats = self.rows('제1조(목적) 합성.\n제1조(목적) 합성.\n제1조(목적) 합성.')
        self.assertEqual((arts, stats['articles_merged']), ([['제1조', '목적', '제1조(목적) 합성.']], 2))
        arts, stats = self.rows('제1조(목적) 합성.\n제2조(기한) 합성.')
        self.assertEqual((len(arts), stats['articles_merged']), (2, 0))

    def test_deleted_and_live_article_with_one_number_become_one_row(self):
        arts, stats = self.rows('제1조(목적) 합성.\n제2조(확인) <삭제>\n제2조(주관) 합성 주관.\n제3조(벌칙) 합성 벌칙.')
        self.assertEqual(arts, [['제1조', '목적', '제1조(목적) 합성.'],
                                ['제2조', '주관', '제2조(확인) <삭제>\n제2조(주관) 합성 주관.'],
                                ['제3조', '벌칙', '제3조(벌칙) 합성 벌칙.']])
        self.assertEqual(stats['articles_merged'], 1)
        for mark in ('삭제', '삭제 <2010. 4. 30.>', '삭제<2020.8.26>', '<삭제>\n제2장 합성 장'):
            with self.subTest(mark=mark):
                arts, _ = self.rows(f'제1조(주관) 합성 주관.\n제1조(확인) {mark}')
                self.assertEqual(arts, [['제1조', '주관', f'제1조(주관) 합성 주관.\n제1조(확인) {mark}']])
        arts, _ = self.rows('제1조 삭제\n제1조(주관) 합성 주관.')
        self.assertEqual(arts, [['제1조', '주관', '제1조 삭제\n제1조(주관) 합성 주관.']])

    def test_other_repeats_still_fail(self):
        for body in (
                '제1조(목적) 하나\n제1조(목적) 둘',                        # different text
                '제1조(가) 합성 하나.\n제1조(나) 합성 둘.',                # two live articles
                '제1조(가) 합성.\n제2조(나) 합성.\n제1조(가) 합성.',      # same text, apart
                '제1조(가) <삭제>\n제2조(나) 합성.\n제1조(다) 합성.',     # deleted + live, apart
                '제1조(가) 삭제 합성 문장\n제1조(나) 합성.',              # not only a deletion mark
                '제1조(가) 삭제 <합성>\n제1조(나) 합성.',                 # not a date
                '제1조(가) <삭제>\n제1조(나) 삭제',                       # no live article
                '제1조(가) <삭제>\n제1조(나) 합성.\n제1조(다) 합성 셋.',  # two live articles
                '제1조 합성.\n제2장 갑\n제1조 합성.\n제3장 을'):        # two different headings
            with self.subTest(body=body):
                stats = {}
                with self.assertRaisesRegex(ValueError, 'ADMRUL_DUPLICATE_ARTICLE'):
                    A.article_rows(body, stats)
                self.assertNotIn('articles_merged', stats)

    def test_attachment_only_rows(self):
        notice = ('이 행정규칙의 본문은 법제처 국가법령정보센터에 글자로 게시되어 있지 않고 이미지 또는 첨부파일로만 '
                  '제공됩니다. 아래 첨부파일 또는 공식 링크에서 원문을 확인해야 합니다.')
        d = attached('', LINK + '11', '합성 고시.pdf')
        stats = {}
        _, arts = A.validate_raw(A.encode(d), row(), DATE, removals=stats)
        self.assertEqual(arts, [['안내', '', notice + '\n첨부: 합성 고시.pdf ' + LINK + '11']])
        self.assertTrue(stats['attachment_only'])
        d = attached('<img id="1"></img><img id="2"></img>', [LINK + '22', LINK + '21'],
                     ['합성 고시.hwp', '합성 고시.hwp'], {'부칙공포일자': '20250101', '부칙내용': '부칙 합성 적용례.'})
        stats = {}
        _, arts = A.validate_raw(A.encode(d), row(), DATE, removals=stats)
        self.assertEqual(arts, [['안내', '', notice + f'\n첨부: 합성 고시.hwp {LINK}22\n첨부: 합성 고시.hwp {LINK}21'],
                                ['부칙', '', '부칙 합성 적용례.']])
        self.assertEqual((stats['attachment_only'], stats['images_removed']), (True, 2))
        self.assertFalse(any(re.match(r'제\d+조', a[0]) for a in arts))
        # A text body never takes this path, even with attachments.
        d = attached('제1조(목적) 합성.', LINK + '1', '합성.pdf')
        stats = {}
        _, arts = A.validate_raw(A.encode(d), row(), DATE, removals=stats)
        self.assertEqual(([a[0] for a in arts], stats['attachment_only']), (['제1조'], False))

    def test_empty_body_without_attachment_link_still_fails(self):
        for value in (None, '', {}, {'첨부파일링크': '', '첨부파일명': ''},
                      {'첨부파일링크': [], '첨부파일명': []}, {'첨부파일명': '합성.pdf'}):
            with self.subTest(value=value):
                d = detail(row(), '')
                if value is not None:
                    d['AdmRulService']['첨부파일'] = value
                with self.assertRaisesRegex(ValueError, 'ADMRUL_BODY_MISSING'):
                    A.validate_raw(A.encode(d), row(), DATE)
        # An image-only supplement still fails as before.
        d = attached('', LINK + '1', '합성.pdf', {'부칙내용': '<img id="9"></img>'})
        with self.assertRaisesRegex(ValueError, 'ADMRUL_BODY_MISSING'):
            A.validate_raw(A.encode(d), row(), DATE)
        # Other body shapes keep their own failure.
        d = attached(None, LINK + '1', '합성.pdf')
        with self.assertRaisesRegex(ValueError, 'ADMRUL_BODY_SHAPE'):
            A.validate_raw(A.encode(d), row(), DATE)

    def test_attachment_shape_failures(self):
        for links, names in (
                ([LINK + '1', LINK + '2'], '합성.pdf'),
                (LINK + '1', ['합성.pdf', '합성.hwp']),
                ('https://law.go.kr/flDownload.do?flSeq=1', '합성.pdf'),
                ('http://example.invalid/flDownload.do?flSeq=1', '합성.pdf'),
                (LINK + '1&x=2', '합성.pdf'),
                (LINK + 'abc', '합성.pdf'),
                (LINK, '합성.pdf'),
                (LINK + '1', '합성\n.pdf'),
                (LINK + '1', '합성\x07.pdf'),
                (LINK + '1', '합성\u202e.pdf'),
                (LINK + '1', ' '),
                (LINK + '1', 7),
                ([LINK + '1', 2], ['가', '나'])):
            with self.subTest(links=links, names=names):
                with self.assertRaisesRegex(ValueError, 'ADMRUL_ATTACHMENT_SHAPE'):
                    A.validate_raw(A.encode(attached('', links, names)), row(), DATE)
        d = attached('', LINK + '1', '합성.pdf')
        d['AdmRulService']['첨부파일']['기타'] = '합성'
        with self.assertRaisesRegex(ValueError, 'ADMRUL_ATTACHMENT_SHAPE'):
            A.validate_raw(A.encode(d), row(), DATE)
        d['AdmRulService']['첨부파일'] = [LINK + '1']
        with self.assertRaisesRegex(ValueError, 'ADMRUL_ATTACHMENT_SHAPE'):
            A.validate_raw(A.encode(d), row(), DATE)

    def fixtures(self):
        first, second = row(), row(2, '재정경제부', '소득세 납세절차', '예규')
        details = {
            first['행정규칙일련번호']: attached('<img id="1"></img>', [LINK + '5', LINK + '6'],
                                         ['합성 고시.hwp', '합성 고시.pdf'], {'부칙내용': '부칙 합성.'}, first),
            second['행정규칙일련번호']: detail(second, '제1조(목적) 합성.\n제2조(확인) <삭제>\n제2조(주관) 합성 주관.'),
        }
        return first, second, details

    def test_collect_build_verify_and_reuse(self):
        first, second, details = self.fixtures()
        client = Fake(details=details)
        self.assertTrue(A.collect(client, self.raw, DATE))
        manifest = json.loads((self.raw / 'manifest.json').read_bytes())
        entries = {e['id']: e for e in manifest['documents']}
        a, b = entries[first['행정규칙ID']], entries[second['행정규칙ID']]
        self.assertEqual((a['status'], a['articles'], a['attachment_only'], a['articles_merged']),
                         ('SUCCESS', 2, True, 0))
        self.assertEqual((b['status'], b['articles'], b['attachment_only'], b['articles_merged']),
                         ('SUCCESS', 2, False, 1))
        stats = A.build(self.raw, self.dest)
        self.assertEqual((stats['documents'], stats['failed']), (2, 0))
        docs = {mst: json.loads((self.dest / f'admrul/docs/{mst}.json').read_bytes())[0]
                for mst in (a['mst'], b['mst'])}
        self.assertEqual(docs[a['mst']]['st'], '본문 미게시(이미지·첨부파일로만 제공) · 공식 링크에서 원문 확인')
        self.assertEqual([x[0] for x in docs[a['mst']]['a']], ['안내', '부칙'])
        self.assertEqual(docs[b['mst']]['st'], '현행(수집 기준) · 별표·첨부파일은 공식 링크에서 별도 확인')
        self.assertEqual(set(docs[a['mst']]), set(docs[b['mst']]))
        index = json.loads((self.dest / 'admrul/index.json').read_bytes())
        self.assertEqual(index['failures'], [])
        meta(self.dest)
        self.assertEqual(A.verify(self.dest, merge_meta=True)['documents'], 2)
        before = {p.name: p.read_bytes() for p in (self.dest / 'admrul/docs').iterdir()}
        # Stored originals replay with no calls and give the same rows and marks.
        replay = Fake(details=details, stop_after=0)
        self.assertTrue(A.collect(replay, self.raw, DATE))
        self.assertEqual(replay.calls, 0)
        again = json.loads((self.raw / 'manifest.json').read_bytes())
        for e in again['documents']:
            old = {**entries[e['id']]}
            self.assertTrue(e['reused'])
            self.assertEqual({k: e[k] for k in ('status', 'articles', 'attachment_only', 'articles_merged')},
                             {k: old[k] for k in ('status', 'articles', 'attachment_only', 'articles_merged')})
        shutil.rmtree(self.dest)
        A.build(self.raw, self.dest)
        self.assertEqual({p.name: p.read_bytes() for p in (self.dest / 'admrul/docs').iterdir()}, before)

    def test_build_rejects_marks_that_differ_from_the_original(self):
        first, second, details = self.fixtures()
        self.assertTrue(A.collect(Fake(details=details), self.raw, DATE))
        manifest = json.loads((self.raw / 'manifest.json').read_bytes())
        for key, value in (('attachment_only', False), ('articles_merged', 0), ('articles_merged', 2)):
            ident = first['행정규칙ID'] if key == 'attachment_only' else second['행정규칙ID']
            with self.subTest(key=key, value=value):
                changed = json.loads(json.dumps(manifest))
                next(e for e in changed['documents'] if e['id'] == ident)[key] = value
                A.save(self.raw / 'manifest.json', changed)
                with self.assertRaisesRegex(ValueError, 'ADMRUL_MANIFEST_MISMATCH'):
                    A.build(self.raw, self.dest / key)
        # A manifest written before these keys existed reads them as False and 0.
        changed = json.loads(json.dumps(manifest))
        for e in changed['documents']:
            e.pop('attachment_only')
            e.pop('articles_merged')
        A.save(self.raw / 'manifest.json', changed)
        with self.assertRaisesRegex(ValueError, 'ADMRUL_MANIFEST_MISMATCH'):
            A.build(self.raw, self.dest / 'legacy')

    def test_legacy_manifest_without_marks_builds_plain_documents(self):
        self.assertTrue(A.collect(Fake(), self.raw, DATE))
        manifest = json.loads((self.raw / 'manifest.json').read_bytes())
        for e in manifest['documents']:
            e.pop('attachment_only')
            e.pop('articles_merged')
        A.save(self.raw / 'manifest.json', manifest)
        self.assertEqual(A.build(self.raw, self.dest)['documents'], 2)

if __name__=='__main__':unittest.main()

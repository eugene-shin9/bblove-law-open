"""Offline recovery checks with synthetic archives and an injected attestation command."""
from datetime import date
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_full_law_collection import FakeClient as LawClient, DATE as LAW_DATE
from test_precedent_d1 import FakeClient, DATE
from test_precedent_fulltext import value
import bblove_law_all as law
import bblove_precedent_collect as prec
from bblove_fulltext_delta import new_manifest, delta_manifest, committed_snapshot, verify_delta, KIND
from package_precedents import package, release_tag
import fulltext_release as ft


class Repair(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assets = self.root / 'assets'
        self.summary = self.root / 'precedent-collection'
        self.cache = self.root / 'ft/fulltext-manifest.json'
        self.reject = self.corrupt = None
        self.checked = []

    def execute(self, args):
        if args[0] == 'api':
            return json.dumps([[dict(tag_name=p.name, published_at=p.name) for p in self.assets.iterdir()]])
        if args[0] == 'release':
            tag, name = args[2], args[-3]
            dest = Path(args[-1]) / name
            shutil.copyfile(self.assets / tag / name, dest)
            if self.corrupt == (tag, name):
                dest.write_bytes(b'{}')
        else:
            self.assertEqual(args[:2], ['attestation', 'verify'])
            self.assertTrue(args[-1].endswith('/collect-precedents.yml'))
            name = Path(args[2]).name
            self.checked.append(name)
            if name == self.reject:
                raise ValueError('REJECTED')
        return ''

    def test_ledger_kst_and_peer(self):
        for peer in (True, False):
            remote = law.GitHubDailyCalls(ft.REPO, 'commit', 'fake')
            tag = remote.peers[0] if peer else remote.TAG
            obj = {'message': '{', 'tagger': {'date': '2026-12-09T15:00:00Z'}}
            remote.api = lambda method, path: ([{'ref': 'refs/tags/' + tag, 'object': {'sha': 'bad'}}]
                                               if path.startswith('matching') else obj)
            with patch.object(remote, 'publish', return_value='new') as publish:
                current = date(2026, 12, 10)
                remote.reserve(current, 0, 100, 1)
                publish.assert_not_called()
                self.assertGreaterEqual(remote.calls, remote.available_limit)
                remote.reserve(date(2026, 12, 11), 0, 100, 1)
                publish.assert_called_once_with(date(2026, 12, 11), 100, None if peer else 'bad', reserved=True)
                obj['tagger'] = {}
                with self.assertRaises(law.DailyLedgerError):
                    remote.lookup(current, tag=tag)

    def test_law_receipt_invalidates_publish_only(self):
        out = self.root
        law.collect(LawClient(), out, LAW_DATE)
        (out / '테스트법/법률.json').write_bytes(b'{}')
        with patch.object(sys, 'argv', ['law', '--out', str(out), '--record-publication-failure']):
            self.assertEqual(law.main(), 0)
        self.assertEqual(law.repair_ids(out), {'000001'})
        with patch.object(sys, 'argv', ['law', '--out', str(out), '--check-resume', '--scheduled']), \
                patch.object(law, 'write_outputs') as outputs:
            law.main()
            outputs.assert_not_called()
        client = LawClient()
        self.assertTrue(law.collect(client, out, LAW_DATE))
        self.assertEqual((client.calls, client.details), (2, 1))
        self.assertEqual(law.repair_ids(out), set())

    def test_law_receipt_order_and_budget(self):
        from workflow_contract import job, steps, load_workflow
        wf = load_workflow(Path(__file__).resolve().parents[1] / '.github/workflows/collect-law-all.yml')
        ordered = steps(job(wf, 'collect'))
        ids = [step.get('id') for step in ordered]
        record = next(i for i, s in enumerate(ordered) if '--record-publication-failure' in s.get('run', ''))
        self.assertLess(ids.index('package_law'), record)
        self.assertLess(record, ids.index('scan_raw'))
        self.assertLess(ids.index('scan_raw'), ids.index('raw_save'))
        self.assertIn('always()', ordered[record]['if'])
        self.assertIn("steps.scan_raw.outcome == 'success'", ordered[ids.index('raw_save')]['if'])
        client = LawClient()
        law.collect(client, self.root, LAW_DATE)
        (self.root / '테스트법/법률.json').write_bytes(b'{}')
        with patch.object(sys, 'argv', ['law', '--out', str(self.root), '--record-publication-failure']):
            law.main()
        daily = law.DailyCalls(self.root, 1)
        daily.reserve(consume=True)
        capped = LawClient()
        capped.daily = daily
        self.assertFalse(law.collect(capped, self.root, LAW_DATE))
        self.assertEqual(capped.calls, 0)

    def test_summary_interrupted_writes(self):
        from test_reconciliation import client, DATE, NEXT, manifest
        self.assets.mkdir()
        for kind in ('tmp', 'page', 'version'):
            with self.subTest(kind=kind):
                out = self.root / kind
                prec.collect(client(3), out, DATE)
                recorded = {p: p.read_bytes() for p in out.rglob('*') if p.is_file()}
                page = manifest(out)['catalogs']['prec']['next_page']
                leftover = out / {
                    'tmp': 'summaries/prec/2.json.tmp',
                    'page': f'pages/prec/{page}.json',
                    'version': 'summaries/prec/1-r' + 'a' * 64 + '.json',
                }[kind]
                leftover.write_bytes(b'{')
                self.assertEqual(ft.recover_summary(out, self.execute), 'CACHE')
                self.assertFalse(leftover.exists())
                for path, data in recorded.items():
                    self.assertEqual(path.read_bytes(), data)
                prec.collect(client(3), out, NEXT, incremental=True)
                prec.verify_cache(out, manifest(out))

    def test_summary_preserves_newer_checkpoint(self):
        from test_reconciliation import client, DATE, NEXT
        out = self.summary
        prec.collect(client(3), out, DATE)
        package(out, self.assets / ('prec-' + DATE), 'precedent-summary-raw')
        prec.collect(client(8), out, NEXT, incremental=True)
        checkpoint = out / 'manifest.json'
        before = checkpoint.read_bytes()
        (out / 'summaries/prec/9.json.tmp').write_bytes(b'{')
        self.assertEqual(ft.recover_summary(out, self.execute), 'CACHE')
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertFalse(self.checked)

    def test_missing_summary_and_deferred_publication(self):
        prec.collect(FakeClient(), self.summary, DATE)
        package(self.summary, self.assets / ('prec-' + DATE), 'precedent-summary-raw')
        dest = self.root / 'empty' / 'new'
        self.assertEqual(ft.recover_summary(dest, self.execute), 'RELEASE')
        m = json.loads((dest / 'manifest.json').read_bytes())
        m['documents'][0]['sha256'] = 'changed'
        self.assertEqual(ft.summary_decision(m, self.execute), 'defer')
        m.update(date='20261016', incremental={'complete': True, 'new_documents': 0})
        self.assertEqual(ft.summary_decision(m, self.execute), 'publish')

    def test_fallback_cannot_drop_verified_ids(self):
        prec.collect(FakeClient(), self.summary, DATE)
        package(self.summary, self.assets / ('prec-' + DATE), 'precedent-summary-raw')
        prec.collect(FakeClient(count=2), self.summary, '20261016', incremental=True)
        package(self.summary, self.assets / 'prec-20261016', 'precedent-summary-raw')
        self.corrupt = 'prec-20261016', 'precedent-collection.tar.gz.part-00'
        with self.assertRaisesRegex(ValueError, 'SUMMARY_RECOVERY_FAILED'):
            ft.recover_summary(self.root / 'missing', self.execute)

    def test_summary_corruption_requires_release(self):
        prec.collect(FakeClient(), self.summary, DATE)
        package(self.summary, self.assets / ('prec-' + DATE), 'precedent-summary-raw')
        for name in ('1.json', 'x.txt'):
            with self.subTest(name=name):
                (self.summary / 'summaries/prec' / name).write_bytes(b'{}')
                with self.assertRaisesRegex(ValueError, 'SUMMARY_RECOVERY_FAILED'):
                    ft.recover_summary(self.summary, lambda args: '[[]]')
                self.assertEqual(ft.recover_summary(self.summary, self.execute), 'RELEASE')
                self.assertEqual(ft.recover_summary(self.summary, self.execute), 'CACHE')

    def test_summary_attestation_and_hash(self):
        prec.collect(FakeClient(), self.summary, DATE)
        tag = 'prec-' + DATE
        package(self.summary, self.assets / tag, 'precedent-summary-raw')
        (self.summary / 'summaries/prec/1.json').write_bytes(b'{}')
        ledger = self.summary / 'daily-calls-prec.json'
        ledger.write_bytes(b'ledger')
        self.reject = 'precedent-manifest.json'
        with self.assertRaises(ValueError):
            ft.recover_summary(self.summary, self.execute)
        self.reject = None
        self.corrupt = tag, 'precedent-collection.tar.gz.part-00'
        with self.assertRaises(ValueError):
            ft.recover_summary(self.summary, self.execute)
        self.corrupt = None
        self.assertEqual(ft.recover_summary(self.summary, self.execute), 'RELEASE')
        self.assertEqual(ledger.read_bytes(), b'ledger')
        self.assertEqual(ft.recover_summary(self.summary, self.execute), 'CACHE')

    def fixtures(self, withdrawals=False):
        prec.collect(FakeClient(), self.summary, DATE)
        manifest = new_manifest(DATE)
        for i in (1, 2):
            stage = self.root / str(i) / 'fulltext-delta'
            doc = value('합성 전문 ' * 60 + str(i))
            if withdrawals and i == 2:
                items = [dict(id=str(n), reason='PII') for n in range(1, 5)]
                for item in items:
                    manifest['documents'][item['id']] = dict(status='EXCLUDED', reason='PII', checked_date=DATE)
                delta = delta_manifest(manifest, [], items, 100, 4)
            else:
                prec.store_fulltext(stage, doc, manifest)
                delta = delta_manifest(manifest, [doc['id']], [], 1, 0)
            tag = release_tag(KIND, DATE, run_id=str(i), run_attempt='1')
            manifest = committed_snapshot(manifest, delta, tag)
            law.save(stage / 'fulltext-delta-manifest.json', delta)
            law.save(stage / 'fulltext-manifest.json', manifest)
            with patch.dict('os.environ', GITHUB_RUN_ID=str(i)):
                package(stage, self.assets / tag, KIND)
        law.save(self.cache, {})
        self.corrupt = tag, self.cache.name
        return tag

    def test_withdrawals_retain_verified_denominator(self):
        self.fixtures(withdrawals=True)
        original = ft.unpack
        def halted(*args):
            stage = original(*args)
            path = stage / 'fulltext-delta-manifest.json'
            law.save(path, dict(json.loads(path.read_bytes()), status='HALTED'))
            return stage
        with patch.object(ft, 'unpack', halted), self.assertRaisesRegex(ValueError, 'FULLTEXT_DELTA_INVALID'):
            ft.recover(self.cache, self.execute)
        self.assertEqual(ft.recover(self.cache, self.execute), 'RELEASE')
        delta = verify_delta(self.cache.parent / 'replay')
        self.assertEqual((delta['total'], delta['excluded'], len(delta['withdrawn'])), (100, 4, 4))

    def test_replay(self):
        tag = self.fixtures()
        self.assertEqual(ft.recover(self.cache, self.execute), 'RELEASE')
        stage = self.root / 'next/fulltext-delta'
        self.assertEqual(prec.collect_fulltext(self.fail, self.summary, self.cache.parent,
                                             10000, DATE, clock=lambda: 0, delta_out=stage), 'PAUSED')
        delta = verify_delta(stage)
        self.assertEqual((delta['previous_tag'], delta['sequence']), (tag, 3))
        self.assertEqual(list(delta['documents']), [value()['id']])
        dest = self.assets / release_tag(KIND, DATE, run_id='3', run_attempt='1')
        ft.prepare(stage, self.cache, dest, '3', '1')
        self.assertEqual(ft.finalize(self.cache, stage, 'success', 1, 'PAUSED', dest.name), 'PUBLISHED')

    def test_replay_rejects_signature_hash_and_gap(self):
        tag = self.fixtures()
        self.reject = 'fulltext-delta.tar.gz.part-00'
        with self.assertRaises(ValueError):
            ft.recover(self.cache, self.execute)
        self.reject = None
        path = self.assets / tag / 'fulltext-delta.tar.gz.part-00'
        path.write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError, 'HASH'):
            ft.recover(self.cache, self.execute)
        info = path.parent / 'release-info.json'
        row = json.loads(info.read_bytes())
        row['previous_tag'] = 'prec-fulltext-20261015-r9-a1'
        law.save(info, row)
        with self.assertRaisesRegex(ValueError, 'CHAIN'):
            ft.recover(self.cache, self.execute)

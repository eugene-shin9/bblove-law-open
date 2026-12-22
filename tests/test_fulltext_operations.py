"""Failure isolation and manifest-only workflow cache contracts, all offline."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from remote_ledger_fixture import fake_remote_ledger
sys.path[:0]=[str(Path(__file__).parents[1]/'scripts'),str(Path(__file__).parents[1]/'src')]
import collect_precedents as wrapper
from fulltext_release import recover,finalize
from bblove_fulltext_delta import new_manifest
from bblove_law_all import save
from workflow_contract import load_workflow,step_by_id
ROOT=Path(__file__).parents[1]

class FulltextOperationTests(unittest.TestCase):
    def test_summary_outputs_survive_both_optional_failures(self):
        with tempfile.TemporaryDirectory() as t:
            outputs=Path(t)/'outputs'
            env = {'LAW_OC': 'synthetic', 'GITHUB_OUTPUT': str(outputs), 'FULLTEXT_READY': 'success',
                   'GITHUB_STEP_SUMMARY': str(Path(t) / 'summary')}
            argv = ['collect', '--out', str(Path(t) / 'cache'), '--committee', '--fulltext']
            with (fake_remote_ledger('PRECEDENT_DAILY_CALLS'), patch.dict(os.environ, env),
                  patch.object(sys, 'argv', argv), patch.object(wrapper, 'run', return_value='COMPLETE'),
                  patch.object(wrapper, 'summary', return_value={}),
                  patch.object(wrapper, 'collect_fulltext', side_effect=ValueError('synthetic'))):
                # run_committee catches its own failure, before fulltext runs.
                original=wrapper.run_committee
                def failed_committee(*args,**kwargs):
                    with patch.object(wrapper,'run',side_effect=ValueError('synthetic')):return original(*args,**kwargs)
                with patch.object(wrapper,'run_committee',side_effect=failed_committee),contextlib.redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(wrapper.main(),0)
            self.assertIn('::warning::COMMITTEE_COLLECTION_FAILED',log.getvalue());self.assertIn('::warning::FULLTEXT_COLLECTION_FAILED',log.getvalue())
            result=outputs.read_text()
            self.assertIn('complete=true',result);self.assertIn('committee_outcome=FAILED',result)
            self.assertIn('fulltext_outcome=FAILED',result);self.assertIn('fulltext_delta=0',result)

    def test_reserved_time_and_recovery_failure(self):
        with tempfile.TemporaryDirectory() as t:
            args=SimpleNamespace(fulltext_max_seconds=7200,out=Path(t)/'summary',fulltext_out=Path(t)/'cache')
            stage=Path(t)/'fulltext-delta/fulltext-delta/fulltext-delta-manifest.json'
            save(stage,{'status':'READY','documents':{},'withdrawn':[]})
            with patch.object(wrapper,'collect_fulltext',return_value='COMPLETE') as call:
                self.assertEqual(wrapper.run_fulltext('COMPLETE',args,5000,None,clock=lambda:1000),'COMPLETE')
                self.assertEqual(call.call_args.kwargs['max_seconds'],2200)
                self.assertEqual(call.call_args.args[3],3200)
            with patch.dict(os.environ,{'FULLTEXT_READY':'failure'}),patch.object(wrapper,'collect_fulltext') as call:
                self.assertEqual(wrapper.run_fulltext('COMPLETE',args,20000,None,clock=lambda:0),'FAILED');call.assert_not_called()

    def test_finalize_without_scan_and_schedule_receipt(self):
        import collection_schedule as schedule
        import fulltext_release as release
        from datetime import date
        for outcome, expected in (('SKIPPED', 'SKIPPED'), ('', 'NOT_RUN'), ('FAILED', 'FAILED'),
                                  ('COMPLETE', 'FAILED')):
            with (patch.dict(os.environ, SCAN_OUTCOME='skipped', FULLTEXT_OUTCOME=outcome),
                  patch.object(sys, 'argv', ['release', 'finalize']), patch.object(release, 'output') as emit):
                self.assertEqual(release.main(), 0)
                emit.assert_called_once_with(state=expected)
        for final in ('SKIPPED', 'NOT_RUN', 'FAILED', 'NO_DELTA', 'PUBLISHED'):
            for published in ('true', 'false'):
                with (patch.object(schedule, 'precedent_progress', return_value={'summary_cache_key': 'saved'}),
                      patch.dict(os.environ, FULLTEXT_OUTCOME='COMPLETE', FULLTEXT_FINAL=final,
                                 FULLTEXT_SAVED_KEY='fulltext-v2-1-1', COMMITTEE_PUBLISHED=published)):
                    receipt = schedule.precedent_receipt(date.today())
                    self.assertEqual('complete_on' in receipt,
                                     published == 'true' and final in ('PUBLISHED', 'NO_DELTA'))

    def test_no_release_and_failed_attestation_do_not_create_cache(self):
        with tempfile.TemporaryDirectory() as t:
            cache=Path(t)/'fulltext-manifest.json'
            self.assertEqual(recover(cache,lambda args:'[]'),'EMPTY');self.assertFalse(cache.exists())
            def fail(args):
                if args[0]=='api':return json.dumps([[{'tag_name':'prec-fulltext-20261103-r1-a1','draft':False,'prerelease':False}]])
                if args[0]=='attestation':
                    self.assertEqual(args[-4:-1], ['--source-ref', 'refs/heads/main', '--signer-workflow'])
                    raise ValueError('synthetic rejected attestation')
                return ''
            with self.assertRaisesRegex(ValueError, 'synthetic rejected attestation'):recover(cache,fail)
            self.assertFalse(cache.exists())
            for status in ('FAILED','SKIPPED','HALTED',''):
                self.assertEqual(finalize(cache,Path(t),'success',0,status,''),'FAILED')

    @unittest.skipUnless((ROOT/'.github/workflows/collect-precedents.yml').exists(),'public workflow only')
    def test_fulltext_workflow_fail_closed_and_independent(self):
        wf=load_workflow(ROOT/'.github/workflows/collect-precedents.yml');job=wf['jobs']['collect']
        self.assertEqual(job['timeout-minutes'],355)
        collect=step_by_id(job,'collect');self.assertIn('--fulltext',collect['run'])
        restore=step_by_id(job,'ft_restore');self.assertEqual(restore['with']['path'],'auto/fulltext-collection/fulltext-manifest.json')
        scan=step_by_id(job,'ft_scan');self.assertIn('auto/fulltext-delta',scan['run'])
        for name in ('ft_scan','ft_package','ft_attest','ft_publish','ft_finalize'):
            step=step_by_id(job,name);self.assertIn('always()',step['if']);self.assertNotIn('committee_',step['if'])
        save_step=next(s for s in job['steps'] if s.get('uses','').startswith('actions/cache/save@') and s['with']['key'].startswith('fulltext-v2-'))
        self.assertEqual(save_step['with']['path'],restore['with']['path'])
        self.assertIn("state == 'PUBLISHED'",save_step['if']);self.assertIn("state == 'NO_DELTA'",save_step['if'])
        for state in ('FAILED', 'SKIPPED', 'NOT_RUN'):
            self.assertNotIn(state, save_step['if'])
        final=step_by_id(job,'ft_finalize');self.assertIn('FULLTEXT_DELTA',final['env']);self.assertIn('PUBLISH_OUTCOME',final['env'])


class SummaryBudgetTests(unittest.TestCase):
    def test_summary_keeps_full_budget_and_extras_stop_early(self):
        import collect_precedents as cp
        from unittest import mock
        seen = {}
        def fake_run(out, scope, seconds, factory, **kw):
            seen['summary_seconds'] = seconds
            return 'PAUSED'
        def fake_committee(state, out, deadline, factory, **kw):
            seen['committee_deadline'] = deadline
        def fake_fulltext(state, args, deadline, factory):
            seen['fulltext_deadline'] = deadline
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {'LAW_OC': 'synthetic', 'GITHUB_OUTPUT': str(root / 'outputs'),
               'GITHUB_STEP_SUMMARY': str(root / 'summary')}
        argv = ['collect_precedents.py', '--out', str(root / 'cache'), '--seconds', '18000', '--committee', '--fulltext']
        with fake_remote_ledger('PRECEDENT_DAILY_CALLS'), \
             mock.patch.object(cp, 'run', fake_run), mock.patch.object(cp, 'run_committee', fake_committee), \
             mock.patch.object(cp, 'run_fulltext', fake_fulltext), mock.patch.object(cp, 'write_outputs', lambda *a, **k: None), \
             mock.patch.object(cp, 'summary', lambda out: {}), mock.patch.object(cp.time, 'monotonic', lambda: 1000.0), \
             mock.patch.dict(cp.os.environ, env), mock.patch.object(cp.sys, 'argv', argv):
            self.assertEqual(cp.main(), 0)
        self.assertEqual(seen['summary_seconds'], 18000)
        self.assertEqual(seen['committee_deadline'], 1000.0 + 15600)
        self.assertEqual(seen['fulltext_deadline'], 1000.0 + 15600)

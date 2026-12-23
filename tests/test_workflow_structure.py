"""All live workflows and historical regression fixtures, offline only."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from workflow_contract import load_workflow, assert_step_envs, assert_inputs_only_job_env
ROOT = Path(__file__).resolve().parents[1]
class WorkflowStructureTests(unittest.TestCase):
    def test_all_workflow_step_envs(self):
        paths = list((ROOT / '.github/workflows').glob('*.y*ml'))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(path=path.name):
                assert_step_envs(load_workflow(path))
    def test_empty_env_fixture_rejected(self):
        with self.assertRaises(AssertionError):
            assert_step_envs(load_workflow(ROOT / 'tests/fixtures/workflow_empty_env.yml'))
    def test_drf_workflows_queue_instead_of_cancelling_pending_runs(self):
        # One concurrency group serialises every law.go.kr caller. Without queue: max a newly queued run
        # cancels the pending one (11/9: the weekly law collection was cancelled by a manual probe).
        users = []
        for path in sorted((ROOT / '.github/workflows').glob('*.y*ml')):
            wf = load_workflow(path)
            text = path.read_text(encoding='utf-8')
            if 'law-go-kr-drf' in text or 'law-egress' in text:
                users.append(path.name)
                with self.subTest(path=path.name):
                    self.assertEqual(wf.get('concurrency'), {'group': 'law-go-kr-drf', 'cancel-in-progress': False,
                                                             'queue': 'max'})
        self.assertGreaterEqual(len(users), 6)
    def test_scheduled_raw_input_fixture_rejected(self):
        wf = load_workflow(ROOT / 'tests/fixtures/workflow_schedule_inputs.yml')
        self.assertIn('schedule', wf['on'])
        with self.assertRaises(AssertionError):
            assert_inputs_only_job_env(wf)

    def test_public_collection_contracts(self):
        import re
        from workflow_contract import job, steps, step_by_id, strings, inputs_refs
        wf = load_workflow(ROOT / '.github/workflows/collect-precedents.yml')
        self.assertEqual(set(wf['on']), {'workflow_dispatch', 'schedule'})
        self.assertEqual(inputs_refs(wf), [(('jobs', 'collect', 'env', 'RESTART_COMMITTEE'), 'restart_committee'),
                                          (('jobs', 'collect', 'env', 'RECONCILE_ONLY'), 'reconcile_only')])
        assert_inputs_only_job_env(wf)
        self.assertEqual(wf['on']['workflow_dispatch']['inputs']['reconcile_only']['default'], False)
        j = job(wf, 'collect')
        self.assertEqual(j['if'], "github.ref == 'refs/heads/main'")
        self.assertEqual(j['permissions'], {'contents': 'write', 'id-token': 'write', 'attestations': 'write'})
        self.assertIs(wf['concurrency']['cancel-in-progress'], False)
        self.assertEqual({r for _, text in strings(wf) for r in re.findall(r'secrets\.([A-Z_]+)', text)},
                         {'LAW_OC', 'TS_CLIENT_ID', 'TS_AUDIENCE', 'TS_EXIT_NODE'})
        restores = [s['with'] for s in steps(j) if s.get('uses', '').startswith('actions/cache/restore@')]
        saves = [s['with'] for s in steps(j) if s.get('uses', '').startswith('actions/cache/save@')]
        self.assertEqual(len(restores), 4)
        self.assertEqual(len(saves), 4)
        for restore in restores:
            save = next(s for s in saves if s['path'] == restore['path'])
            self.assertEqual(save, {k: restore[k] for k in ('path', 'key')})
            self.assertEqual(restore['restore-keys'].strip(), restore['key'].split('${{ github.run_id }}')[0])
        self.assertEqual(step_by_id(j, 'collect')['env']['LAW_OC'], '${{ secrets.LAW_OC }}')

    def test_public_collection_step_names_match_monitoring_contract(self):
        from workflow_contract import job, step_by_id
        names = {
            'collect-extra.yml': 'Collect extra targets',
            'collect-law-all.yml': 'Collect current editions (bounded to less than 60 minutes; resumes next run)',
            'collect-admrul.yml': 'Collect administrative rules (bounded; partial resumes next run)',
            'collect-mofe.yml': 'Collect replies (1.5 s pacing; partial resumes next run)',
            'collect-precedents.yml': 'Collect (up to 5 hours; resumes next run)',
        }
        for filename, name in names.items():
            with self.subTest(workflow=filename):
                workflow = load_workflow(ROOT / '.github/workflows' / filename)
                self.assertEqual(step_by_id(job(workflow, 'collect'), 'collect')['name'], name)

    def test_precedent_weekly_reconciliation_is_enabled_for_dispatch(self):
        from workflow_contract import job, step_by_id
        wf = load_workflow(ROOT / '.github/workflows/collect-precedents.yml')
        self.assertIn('workflow_dispatch', wf['on'])
        collect = step_by_id(job(wf, 'collect'), 'collect')
        self.assertEqual(collect['env']['WEEKLY_RECONCILE'], 'true')
        self.assertIn('if [ "$WEEKLY_RECONCILE" = "true" ]; then flags+=(--weekly-reconcile); fi', collect['run'])
        self.assertIn('"${flags[@]}"', collect['run'])

    def test_law_collector_resume_schedule_and_permissions(self):
        from workflow_contract import job, steps, step_by_id
        wf = load_workflow(ROOT / '.github/workflows/collect-law-all.yml')
        self.assertEqual(set(wf['on']), {'workflow_dispatch', 'schedule'})
        self.assertEqual(wf['permissions'], {})
        j = job(wf, 'collect')
        self.assertEqual(j['permissions'], {'contents': 'write', 'id-token': 'write', 'attestations': 'write'})
        ordered = steps(j)
        restore = next(s for s in ordered if s.get('with', {}).get('path') == 'auto/official-all')
        decision = step_by_id(j, 'resume')
        self.assertLess(ordered.index(restore), ordered.index(decision))
        for id in ('credential', 'egress', 'collect', 'scan_raw', 'progress'):
            guarded = step_by_id(j, id)
            self.assertLess(ordered.index(decision), ordered.index(guarded))
            self.assertIn("steps.resume.outputs.skip != 'true'", guarded['if'])
        self.assertNotIn('github.event.schedule', str(wf))
        self.assertIn('--check-resume --scheduled', decision['run'])
        for step in ordered:
            action = step.get('uses', './')
            if not action.startswith('./'):
                self.assertRegex(action, r'@[0-9a-f]{40}$')

    def test_law_carry_backfill_is_manual_offline_and_in_release(self):
        from workflow_contract import job, steps, step_by_id, step_by_name
        wf = load_workflow(ROOT / '.github/workflows/collect-law-all.yml')
        input_spec = wf['on']['workflow_dispatch']['inputs']['carry_from_tag']
        self.assertEqual((input_spec['type'], input_spec['default']), ('string', ''))
        j = job(wf, 'collect')
        ordered = steps(j)
        backfill = step_by_id(j, 'backfill_carry')
        restore = step_by_name(j, 'Restore resumable RAW checkpoint')
        self.assertLess(ordered.index(restore), ordered.index(backfill))
        for guarded in ('credential', 'egress', 'collect'):
            self.assertLess(ordered.index(backfill), ordered.index(step_by_id(j, guarded)))
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.carry_from_tag != ''", backfill['if'])
        self.assertEqual(set(backfill['env']), {'CARRY_FROM_TAG', 'GH_TOKEN'})
        self.assertNotRegex(backfill['run'], r'LAW_OC|HTTPS?_PROXY|law[.]go[.]kr')
        run = backfill['run']
        commands = ('^law-[0-9]{8}-[0-9]+$', '--repo "$GITHUB_REPOSITORY"', 'official-all.zip.sha256',
                    'sha256sum --strict -c', 'python -m zipfile -e', '--backfill-carry')
        self.assertEqual(sorted(run.index(c) for c in commands), [run.index(c) for c in commands])
        package = step_by_name(j, 'Package RAW collection, reports and release-info')['run']
        self.assertIn("zip -q -r ../release/official-all.zip official-all -x 'official-all/daily-calls.json*'", package)
        self.assertIn('sha256sum official-all.zip > official-all.zip.sha256', package)

    def test_law_backfill_tag_whitespace_is_trimmed_before_all_downloads(self):
        from workflow_contract import job, step_by_id
        wf = load_workflow(ROOT / '.github/workflows/collect-law-all.yml')
        run = step_by_id(job(wf, 'collect'), 'backfill_carry')['run']
        stubs = """\
gh() {
  printf '%s\\n' "$3" >> "$CALL_LOG"
  case "$9" in
    official-all.zip) printf 'fixture\\n' > "$7/official-all.zip" ;;
    official-all.zip.sha256) return 1 ;;
    SHA256SUMS) (cd "$7" && sha256sum official-all.zip > SHA256SUMS) ;;
    *) return 1 ;;
  esac
}
python() { return 0; }
"""
        tag = 'law-20261122-45074151806'
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / 'calls'
            env = {**os.environ, 'CALL_LOG': str(log), 'GITHUB_REPOSITORY': 'owner/repo'}
            for value, valid in ((f' \t\n{tag} \t\n', True), (tag[:-1] + 'x', False), (' \t\n', False)):
                with self.subTest(value=value):
                    log.unlink(missing_ok=True)
                    result = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', stubs + run],
                                            env={**env, 'CARRY_FROM_TAG': value}, capture_output=True, text=True)
                    if valid:
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertEqual(log.read_text().splitlines(), [tag] * 3)
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertIn('Invalid carry_from_tag', result.stdout)
                        self.assertFalse(log.exists())

    def test_helpers_preserve_values_and_reference_locations(self):
        from workflow_contract import job, steps, step_by_name, step_by_uses, step_by_id, expressions, env_refs, inputs_refs
        wf = load_workflow(ROOT / 'tests/fixtures/workflow_schedule_inputs.yml')
        self.assertEqual(inputs_refs(wf), [(('jobs', 'test', 'steps', 0, 'if'), 'mode')])
        self.assertEqual(expressions('x ${{ env.MODE }} y ${{ inputs.mode }}'), ['env.MODE', 'inputs.mode'])
        j = {'steps': [{'name': 'synthetic', 'id': 'fixture', 'uses': 'fixture/action@v1',
                       'if': "env.MODE == 'load'", 'env': {'VALUE': '${{ env.SOURCE }}'}}]}
        for selected in (step_by_name(j, 'synthetic'), step_by_id(j, 'fixture'), step_by_uses(j, 'fixture/action@v1')):
            self.assertIs(selected, steps(j)[0])
        self.assertEqual(env_refs(steps(j)[0]), [(('if',), 'MODE'), (('env', 'VALUE'), 'SOURCE')])
        self.assertIsNone(steps(job(load_workflow(ROOT / 'tests/fixtures/workflow_empty_env.yml'), 'test'))[0]['env'])
        for value in ({}, None, {'VALUE': None}, {'VALUE': ''}):
            with self.subTest(value=value), self.assertRaises(AssertionError):
                assert_step_envs({'jobs': {'fixture': {'steps': [{'env': value}]}}})


class PrivilegedTriggers(unittest.TestCase):
    @staticmethod
    def reads_secrets(wf, job):
        import re
        return job.get('secrets') == 'inherit' or re.search(
            r'\bsecrets\s*[.\[]|\btojson\s*\(\s*secrets\s*\)',
            str((wf.get('env'), job)), re.I)

    def check_environment(self, wf, job):
        if self.reads_secrets(wf, job):
            env = job.get('environment')
            self.assertIsInstance(env, dict)
            self.assertEqual(env.get('name'), 'collect')
            self.assertIs(env.get('deployment'), False)
        else:
            self.assertNotIn('environment', job)

    def test_live_environments(self):
        for path in (ROOT / '.github/workflows').glob('*.y*ml'):
            wf = load_workflow(path)
            for name, job in wf['jobs'].items():
                with self.subTest(path=path.name, job=name):
                    self.check_environment(wf, job)

    def test_invalid_environments(self):
        secret = {'env': {'X': '${{ secrets.X }}'}}
        valid = {'name': 'collect', 'deployment': False}
        for job in [
            secret,
            {**secret, 'environment': {**valid, 'name': 'other'}},
            {**secret, 'environment': {'name': 'collect'}},
            {**secret, 'environment': {**valid, 'deployment': True}},
            {'environment': valid},
            {'steps': [{'uses': './.github/actions/law-egress',
                        'with': {'audience': '${{ secrets.TS_AUDIENCE }}'}}]},
        ]:
            with self.subTest(job=job), self.assertRaises(AssertionError):
                self.check_environment({}, job)

    def check_triggers(self, wf):
        events = wf['on']
        events = {events} if isinstance(events, str) else set(events)
        for job in wf['jobs'].values():
            perms = job.get('permissions', wf.get('permissions'))
            writable = (perms != 'read-all' and
                        (not isinstance(perms, dict) or 'write' in perms.values()))
            if writable or self.reads_secrets(wf, job):
                self.assertFalse(events - {'schedule', 'workflow_dispatch'})

    def test_live_triggers(self):
        for path in (ROOT / '.github/workflows').glob('*.y*ml'):
            with self.subTest(path=path.name):
                self.check_triggers(load_workflow(path))

    def test_unsafe_push(self):
        for job in [{'permissions': {}, 'env': {'X': expr}} for expr in
                    ('secrets.X', "secrets['X']", 'toJSON(secrets)')] + [
                        {'permissions': {}, 'secrets': 'inherit'}, {}, {'permissions': 'write-all'}]:
            with self.subTest(job=job), self.assertRaises(AssertionError):
                self.check_triggers({'on': 'push', 'jobs': {'example': job}})
        with self.assertRaises(AssertionError):
            self.check_triggers({'on': ['push'], 'permissions': {'actions': 'write'},
                                 'jobs': {'example': {}}})

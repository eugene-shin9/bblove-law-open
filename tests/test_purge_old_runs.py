from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import unittest
from urllib.parse import parse_qs
from workflow_contract import load_workflow

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import purge_old_runs as purge

GOOD = '@'.join(('example', 'users.noreply.github.com'))
BAD = 'invalid'


def row(i, a=BAD, c=GOOD):
    return dict(id=i, created_at='2026-12-20T00:00:00Z', status='completed',
                path='test.yml', head_commit=dict(author=dict(email=a), committer=dict(email=c)))


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.rows = [row(i) for i in range(1, 4)]
        self.calls = []
        self.waits = []
        self.codes = {}
        self.short = 0
        self.quota = 500
        self.reads = 0

    def api(self, method, suffix):
        if method == 'GET':
            self.reads += 1
            query = parse_qs(suffix[1:])
            lo, hi = query['created'][0].split('..')
            rows = [r for r in self.rows if lo <= r['created_at'] <= hi]
            start = 100 * (int(query['page'][0]) - 1)
            return 200, self.quota, dict(total_count=len(rows)+self.short,
                                          workflow_runs=rows[start:start+100])
        self.calls.append(suffix)
        return self.codes.get(suffix, (204, 400)) + (None,)

    def execute(self, expected, apply=True):
        with redirect_stdout(io.StringIO()) as out:
            code = purge.run(apply, self.api, self.waits.append)
        self.assertNotIn('@', out.getvalue())
        self.assertEqual(code, expected, out.getvalue())
        return out.getvalue()

    def test_plan(self):
        self.rows = [row(1), row(2, GOOD, BAD), row(3, GOOD), row(4, '', BAD),
                     dict(row(5), head_commit=None), dict(row(6), status='in_progress'),
                     dict(row(7), created_at=purge.CUTOFF)]
        self.assertIn('runs=6 target=2 unknown=2', self.execute(0, False))
        self.assertEqual(self.calls, [])

    def test_split(self):
        self.rows = [row(i) for i in range(1, 1002)]
        self.rows[0]['created_at'] = '1990-01-01T00:00:00Z'
        self.assertIn('target=1001', self.execute(0, False))
        self.assertEqual(self.reads, 12)

    def test_incomplete(self):
        self.short = 1
        self.execute(1)
        self.assertFalse(self.calls)

    def test_resume(self):
        self.codes['/2'] = (403, 300)
        self.assertIn('status=403 remaining=2', self.execute(1))
        self.assertEqual(self.calls, ['/1', '/2'])
        self.rows.pop(0)
        self.codes.clear()
        self.assertIn('deleted=2 gone=0 remaining=0', self.execute(0))
        self.assertEqual(self.calls[2:], ['/2', '/3'])

    def test_gone_and_stale_listing(self):
        self.codes['/2'] = (404, 300)
        self.assertIn('deleted=2 gone=1 remaining=0', self.execute(0))
        self.assertEqual(self.waits, [1, 1])
        self.assertEqual(self.reads, 2)

    def test_other_errors(self):
        for status in (429, 500):
            self.calls.clear()
            self.codes["/1"] = (status, 300)
            self.assertIn(f"status={status} remaining=3", self.execute(1))
            self.assertEqual(self.calls, ["/1"])

    def test_new_target(self):
        with redirect_stdout(io.StringIO()) as output:
            code = purge.run(True, self.api, lambda _: self.rows.append(row(len(self.rows)+1)))
        self.assertEqual(code, 1)
        self.assertIn("remaining=2", output.getvalue())

    def test_quota(self):
        self.codes['/1'] = (204, 199)
        self.assertIn('다음 시간에 다시 실행 remaining=2', self.execute(1))
        self.assertEqual(self.calls, ['/1'])
        self.quota = 199
        self.execute(1)
        self.assertEqual(self.calls, ['/1'])

    def test_isolated(self):
        subprocess.run([sys.executable, '-I', 'scripts/purge_old_runs.py', '--help'],
                       cwd=ROOT, check=True, capture_output=True)

    def test_workflow(self):
        wf = load_workflow(ROOT / '.github/workflows/purge-old-runs.yml')
        self.assertEqual(set(wf['on']), {'workflow_dispatch'})
        apply = wf['on']['workflow_dispatch']['inputs']['apply']
        self.assertEqual(apply['type'], 'boolean')
        self.assertIs(apply['default'], False)
        self.assertEqual(wf['permissions'], {})
        self.assertEqual(wf['concurrency']['group'], 'purge-old-runs')
        job = wf['jobs']['purge']
        self.assertEqual(job['permissions'], {'contents': 'read', 'actions': 'write'})
        self.assertEqual(job['if'], "github.ref == 'refs/heads/main'")
        self.assertEqual(job['timeout-minutes'], 30)
        step = job['steps'][-1]
        self.assertEqual(step['env']['APPLY'], '${{ inputs.apply }}')
        self.assertIn('python -I scripts/purge_old_runs.py', step['run'])

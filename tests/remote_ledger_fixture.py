"""In-memory GitHub tag API for offline collector tests."""
from contextlib import contextmanager
import os
from unittest.mock import patch


class FakeTagAPI:
    def __init__(self):
        self.tags = {}
        self.refs = {}

    def __call__(self, method, path, payload=None):
        if method == 'GET' and path.startswith('matching-refs/'):
            prefix = path.removeprefix('matching-refs/')
            return [{'ref': ref, 'object': {'sha': sha}} for ref, sha in self.refs.items()
                    if ref.startswith(f'refs/{prefix}')]
        if method == 'GET' and path.startswith('tags/'):
            return self.tags[path.removeprefix('tags/')]
        if method == 'POST' and path == 'tags':
            sha = str(len(self.tags) + 1)
            self.tags[sha] = payload
            return {'sha': sha}
        if method == 'POST' and path == 'refs':
            self.refs[payload['ref']] = payload['sha']
            return {}
        if method == 'PATCH' and path in self.refs:
            self.refs[path] = payload['sha']
            return {}
        raise AssertionError(f'Unexpected tag API call: {method} {path}')


@contextmanager
def fake_remote_ledger(setting):
    from bblove_law_all import GitHubDailyCalls

    env = {'GITHUB_REPOSITORY': 'example/fixture', 'GITHUB_SHA': '0' * 40,
           f'{setting}_GITHUB_LEDGER_TOKEN': 'synthetic-token'}
    with patch.dict(os.environ, env), patch.object(GitHubDailyCalls, 'api', new=FakeTagAPI()):
        yield

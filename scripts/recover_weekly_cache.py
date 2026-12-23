"""Restore signed raw snapshots, or check processed export coverage."""
from datetime import date
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from bblove_storage import strict_json

REPO = 'eugene-shin9/bblove-law-open'


def summary(message):
    if path := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(path, 'a') as stream:
            print(message, file=stream)


def gh(*args):
    return subprocess.run(['gh', *args], check=True, capture_output=True, timeout=600).stdout


def releases(kind):
    pages = strict_json(gh('api', '--paginate', '--slurp', f'repos/{REPO}/releases?per_page=100'))
    rows = [r for page in pages for r in page if not r['draft'] and not r.get('prerelease')
            and re.fullmatch(kind + r'-[0-9]{8}-[0-9]+', r['tag_name'])]
    return [r['tag_name'] for r in sorted(rows, key=lambda r: r.get('published_at') or r['created_at'],
                                          reverse=True)]


def download(folder, tag, name):
    kind = tag.split('-')[0]
    workflow = 'law-all' if kind == 'law' else kind
    for filename in ('release-info.json', name):
        path = folder / filename
        gh('release', 'download', tag, '-R', REPO, '--pattern', filename, '--dir', str(folder))
        gh('attestation', 'verify', str(path), '-R', REPO, '--source-ref', 'refs/heads/main',
           '--signer-workflow', f'{REPO}/.github/workflows/collect-{workflow}.yml')
    info = strict_json((folder / 'release-info.json').read_bytes())
    expected = {'law': 'official-law-raw', 'admrul': 'admrul', 'mofe': 'mofe-interpretations-raw'}
    if (info['kind'] != expected[kind] or info['format_version'] != 1
            or str(info['run_id']) != tag.split('-')[-1]):
        raise ValueError('RECOVERY_IDENTITY')
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != info['files'][name]['sha256']:
            raise ValueError('RECOVERY_HASH')
    return path


def unpack(path, root):
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            parts = Path(item.filename).parts
            if (not parts or parts[0] != root or '..' in parts or chr(92) in item.filename
                    or stat.S_ISLNK(item.external_attr >> 16)):
                raise ValueError('RECOVERY_PATH')
        archive.extractall(path.parent)
    stage = path.parent / root
    manifest = strict_json((stage / 'manifest.json').read_bytes())
    if (not isinstance(manifest, dict) or manifest.get('schema') != 2
            or not isinstance(manifest.get('documents'), list)
            or not manifest['documents'] or not manifest.get('date') or manifest.get('status') != 'COMPLETE'
            or not all(isinstance(d, dict) and d.get('id') and d.get('status') in ('SUCCESS', 'FAILED') for d in manifest['documents'])):
        raise ValueError('RECOVERY_MANIFEST')
    date.fromisoformat(manifest['date'])
    if root == 'admrul':
        from bblove_admrul import restore_count
        restore_count(stage, manifest)
    return stage


def recover(kind, out):
    if (out / 'manifest.json').exists():
        return
    tags = releases(kind)
    out.parent.mkdir(parents=True, exist_ok=True)
    for tag in tags:
        with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
            try:
                name = 'official-all.zip' if kind == 'law' else 'admrul-raw.zip'
                stage = unpack(download(Path(tmp), tag, name), out.name)
            except (ValueError, KeyError, TypeError, OSError, zipfile.BadZipFile, RuntimeError, subprocess.SubprocessError):
                print(f'::warning::복원 검증 실패 {tag}')
                continue
            if out.exists():
                for ledger in out.glob('daily-calls*.json*'):
                    shutil.copy2(ledger, stage)
                out.rename(Path(tmp) / 'old')
            stage.rename(out)
            print(f'::warning::캐시 복원 {tag}')
            summary(f'캐시 복원 {tag}')
            return
    if tags:
        raise ValueError('NO_VALID_WEEKLY_RELEASE')


def compare(manifest, published):
    current = {d['id'] for d in manifest['documents']}
    missing = sorted(published - current)
    manifest['missing_ids'] = missing
    summary(f'게시본 대비 누락 {missing}')
    candidate = manifest.get('pending_loss', {})
    if not current or (len(missing) > max(5, len(published) * .01) and not (
            candidate.get('ids') == missing and candidate['date'] < manifest['date']
            and manifest['mode'] == 'full')):
        manifest['pending_loss'] = dict(ids=missing, date=manifest['date'])
        manifest['status'] = 'INCOMPLETE'
        return False
    manifest.pop('pending_loss', None)
    return True


def check_titles(out):
    from mofe_pii_scan import PATTERNS, pii_text
    path = out / 'manifest.json'
    if path.exists():
        manifest = strict_json(path.read_bytes())
        for group in ('documents', 'excluded'):
            for entry in manifest.get(group, []):
                for value in (entry.get('title', ''), entry['row']['title']):
                    if any(pattern.search(pii_text(value)) for pattern in PATTERNS.values()):
                        raise ValueError('MOFE_LIST_PII')


def check_export(out):
    from bblove_law_all import save
    path = out / 'manifest.json'
    manifest = strict_json(path.read_bytes())
    published = set()
    tags = releases('mofe')
    if tags:
        with tempfile.TemporaryDirectory() as tmp:
            data = strict_json(download(Path(tmp), tags[0], 'mofe-export.json').read_bytes())
            published = {d['id'] for d in data['items']}
            if not published or len(published) != data['count']:
                raise ValueError('INVALID_MOFE_EXPORT')
    ok = compare(manifest, published)
    save(path, manifest)
    if not ok:
        raise ValueError('MOFE_EXPORT_LOSS')


if __name__ == '__main__':
    kind = sys.argv[1]
    if kind == 'titles':
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        check_titles(Path('auto/mofe'))
    elif kind == 'mofe':
        check_export(Path('auto/mofe'))
    else:
        recover(kind, Path('auto/official-all' if kind == 'law' else 'auto/admrul'))

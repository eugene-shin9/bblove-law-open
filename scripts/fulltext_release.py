#!/usr/bin/env python3
"""Prepare/finalize deltas and recover attested metadata; never dispatch or publish."""
import argparse
import hashlib
import shutil
import tarfile
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
sys.path[:0] = [str(Path(__file__).resolve().parents[1]/'src'), str(Path(__file__).resolve().parent)]
from bblove_fulltext_delta import KIND, TAG_PATTERN, validate_manifest, verify_delta, committed_snapshot
from bblove_law_all import save
from bblove_storage import strict_json
from package_precedents import package, release_tag

REPO='eugene-shin9/bblove-law-open'


def output(**values):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as stream:
            for key,value in values.items(): stream.write(f'{key}={value}\n')


def prepare(source, cache, dest, run_id, attempt):
    delta=verify_delta(source)
    manifest=validate_manifest(strict_json(Path(cache).read_bytes()))
    tag=release_tag(KIND,delta['date'],run_id=run_id,run_attempt=attempt)
    save(Path(source)/'fulltext-manifest.json', committed_snapshot(manifest,delta,tag))
    package(source,dest,KIND)
    output(tag=tag)
    return tag


def finalize(cache, source, published, count, collection, tag):
    state='FAILED'
    if collection in ('COMPLETE','PAUSED','INCOMPLETE'):
        if published=='success':
            delta=verify_delta(source)
            if count != len(delta['documents'])+len(delta['withdrawn']) or count<=0:
                raise ValueError('FULLTEXT_FINALIZE_COUNT')
            manifest=validate_manifest(strict_json(Path(cache).read_bytes()))
            save(Path(cache),committed_snapshot(manifest,delta,tag));state='PUBLISHED'
        elif count==0:
            delta=verify_delta(source)
            if delta['documents'] or delta['withdrawn']:
                raise ValueError('FULLTEXT_FINALIZE_COUNT')
            validate_manifest(strict_json(Path(cache).read_bytes()))
            state='NO_DELTA'
    output(state=state)
    return state


def gh(args):
    p=subprocess.run(['gh',*args],capture_output=True,text=True,timeout=600)
    if p.returncode: raise ValueError('FULLTEXT_RECOVERY_REQUEST_FAILED')
    return p.stdout


def releases(execute, pattern):
    pages = json.loads(execute(['api', '--paginate', '--slurp', f'repos/{REPO}/releases?per_page=100']))
    rows = [r for page in pages for r in page if not r.get('draft') and not r.get('prerelease')
            and re.fullmatch(pattern, r.get('tag_name', ''))]
    return [r['tag_name'] for r in sorted(rows, key=lambda r: r.get('published_at') or r.get('created_at', ''),
                                         reverse=True)]


def asset(execute, folder, tag, name, info=None):
    path = folder / name
    execute(['release', 'download', tag, '-R', REPO, '--pattern', name, '--dir', str(folder)])
    execute(['attestation', 'verify', str(path), '-R', REPO, '--source-ref', 'refs/heads/main', '--signer-workflow',
             REPO + '/.github/workflows/collect-precedents.yml'])
    if info is not None:
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != info['files'][name]['sha256']:
                raise ValueError('RECOVERY_HASH')
    return path


def unpack(execute, folder, tag, info, root):
    names = sorted(n for n in info['files'] if re.fullmatch(re.escape(root) + r'\.tar\.gz\.part-\d+', n))
    if not names or names != [f'{root}.tar.gz.part-{i:02d}' for i in range(len(names))]:
        raise ValueError('RECOVERY_PARTS')
    with tempfile.TemporaryFile() as joined:
        for name in names:
            part = asset(execute, folder, tag, name, info)
            with part.open('rb') as stream:
                shutil.copyfileobj(stream, joined)
            part.unlink()
        joined.seek(0)
        with tarfile.open(fileobj=joined, mode='r:gz') as archive:
            for item in archive:
                if (not (item.isfile() or item.isdir()) or '..' in Path(item.name).parts
                        or not (item.name == root or item.name.startswith(root + '/'))):
                    raise ValueError('RECOVERY_MEMBER')
                archive.extract(item, folder, filter='data')
    return folder / root


def summary_decision(manifest, execute=gh):
    from bblove_precedent_collect import documents_sha256
    from collect_precedents import should_publish
    tags = releases(execute, r'prec-[0-9]{8}')
    today = 'prec-' + manifest['date']
    tag = today if today in tags else next(iter(tags), None)
    if tag:
        with tempfile.TemporaryDirectory() as tmp:
            info = strict_json(asset(execute, Path(tmp), tag, 'release-info.json').read_bytes())
        if info['kind'] != 'precedent-summary-raw' or info['collected_date'] != tag[5:]:
            raise ValueError('SUMMARY_RELEASE_INVALID')
        if 'documents_sha256' in info:
            if not re.fullmatch('[0-9a-f]{64}', info['documents_sha256']):
                raise ValueError('INVALID_FINGERPRINT')
            if info['documents_sha256'] != documents_sha256(manifest['documents']):
                return 'defer' if tag == today else 'publish'
    return 'publish' if should_publish(manifest) else 'skip'


def recover_summary(out, execute=gh):
    from bblove_precedent_collect import discard_unrecorded, verify_cache
    out = Path(out)
    path = out / 'manifest.json'
    empty = not path.exists() and not any((out / name).exists() for name in ('summaries', 'pages'))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        manifest = strict_json(path.read_bytes())
        # Only the local checkpoint can contain interrupted writes.
        discard_unrecorded(out, manifest)
        verify_cache(out, manifest)
        return 'CACHE'
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    # A summary release is a self-contained snapshot. Never replace the local call ledger.
    tags = releases(execute, r'prec-\d{8}')
    if not tags and empty:
        return 'EMPTY'
    required = set()
    for tag in tags:
        with tempfile.TemporaryDirectory(dir=out.parent) as temp:
            folder = Path(temp)
            try:
                info = strict_json(asset(execute, folder, tag, 'release-info.json').read_bytes())
                if info['kind'] != 'precedent-summary-raw' or info['collected_date'] != tag[5:]:
                    raise ValueError('SUMMARY_RELEASE_INVALID')
                raw = asset(execute, folder, tag, 'precedent-manifest.json', info).read_bytes()
                inventory = {(d['target'], d['id']) for d in strict_json(raw)['documents']}
                if not required.issubset(inventory):
                    raise ValueError('SUMMARY_INVENTORY_REGRESSION')
                required = inventory
                source = unpack(execute, folder, tag, info, 'precedent-collection')
                if raw != (source / 'manifest.json').read_bytes() or any(source.glob('daily-calls*')):
                    raise ValueError('SUMMARY_RELEASE_INVALID')
                verify_cache(source, strict_json(raw))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError):
                continue
            bad = folder / 'quarantine'
            if out.exists():
                out.rename(bad)
            for ledger in bad.glob('daily-calls*'):
                ledger.rename(source / ledger.name)
            source.rename(out)
            print(f'::warning::요지 복원 {tag}')
            if summary := os.getenv('GITHUB_STEP_SUMMARY'):
                with open(summary, 'a') as stream:
                    print(f'요지 복원 {tag}', file=stream)
            return 'RELEASE'
    raise ValueError('SUMMARY_RECOVERY_FAILED')


def recover(cache, execute=gh):
    cache = Path(cache)
    if cache.exists():
        try:
            m = strict_json(cache.read_bytes())
            if m.get('format_version') == 1:
                cache.unlink()
                return 'EMPTY'
            validate_manifest(m)
            return 'CACHE'
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            pass
    tags = releases(execute, TAG_PATTERN)
    if not tags:
        if cache.exists():
            raise ValueError('FULLTEXT_NO_RECOVERY_POINT')
        return 'EMPTY'
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache.parent) as temp:
        root = Path(temp)
        replay = []
        for index, tag in enumerate(tags):
            folder = root / tag
            folder.mkdir()
            info = strict_json(asset(execute, folder, tag, 'release-info.json').read_bytes())
            if (info.get('kind') != KIND or info.get('format_version') != 2 or info.get('delta') is not True
                    or type(info.get('sequence')) is not int or info['sequence'] < 1
                    or info.get('collected_date') != tag.split('-')[2]
                    or (info['sequence'] == 1) != (info.get('previous_tag') is None)
                    or (info['sequence'] > 1 and (index + 1 >= len(tags)
                                                  or info['previous_tag'] != tags[index + 1]))
                    or (info['sequence'] == 1 and index + 1 != len(tags))
                    or (info.get('run_id') and info['run_id'] != tag.split('-')[3][1:])
                    or (replay and (replay[-1][2]['previous_tag'] != tag
                                    or replay[-1][2]['sequence'] != info['sequence'] + 1))):
                raise ValueError('FULLTEXT_RECOVERY_CHAIN')
            try:
                path = asset(execute, folder, tag, 'fulltext-manifest.json', info)
                manifest = validate_manifest(strict_json(path.read_bytes()))
                if (manifest['previous_tag'] != tag or manifest['sequence'] != info['sequence']
                        or manifest['date'] != info['collected_date']):
                    raise ValueError('FULLTEXT_RECOVERY_TAG')
                break
            except (ValueError, TypeError, AttributeError, KeyError, OSError):
                source = unpack(execute, folder, tag, info, 'fulltext-delta')
                delta = verify_delta(source)
                if (delta['sequence'], delta['previous_tag'], delta['date']) != (
                        info['sequence'], info.get('previous_tag'), info['collected_date']):
                    raise ValueError('FULLTEXT_RECOVERY_CHAIN')
                replay.append((source, tag, delta))
        else:
            raise ValueError('FULLTEXT_NO_RECOVERY_POINT')
        if replay:
            from bblove_fulltext_delta import delta_manifest
            changed, removed = set(), {}
            stage = root / 'replay'
            for source, tag, delta in reversed(replay):
                for sid, meta in delta['documents'].items():
                    changed.add(sid)
                    removed.pop(sid, None)
                    manifest['documents'][sid] = dict(meta, status='STAGED')
                    dest = stage / 'prec' / (sid + '.json')
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source / 'prec' / dest.name, dest)
                for item in delta['withdrawn']:
                    sid = item['id']
                    changed.discard(sid)
                    (stage / 'prec' / (sid + '.json')).unlink(missing_ok=True)
                    removed[sid] = item
                    manifest['documents'][sid] = dict(status='EXCLUDED', reason=item['reason'], checked_date=delta['date'])
                manifest.update(sequence=delta['sequence'], previous_tag=tag, date=delta['date'])
            repair = delta_manifest(manifest, sorted(changed), list(removed.values()),
                                    sum(d['total'] for _, _, d in replay),
                                    sum(d['excluded'] for _, _, d in replay))
            save(stage / 'fulltext-delta-manifest.json', repair)
            verify_delta(stage)
            stage.rename(cache.parent / 'replay')
        validate_manifest(manifest)
        if cache.exists():
            cache.rename(root / 'quarantine')
        save(cache, manifest)
    return 'RELEASE'


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('mode',choices=('summary','recover','prepare','finalize'))
    parser.add_argument('--cache',type=Path,default=Path('auto/fulltext-collection/fulltext-manifest.json'))
    parser.add_argument('--source',type=Path,default=Path('auto/fulltext-delta/fulltext-delta'))
    parser.add_argument('--dest',type=Path,default=Path('release-fulltext'))
    a=parser.parse_args()
    try:
        if a.mode=='summary':
            output(recovered=str(recover_summary('auto/precedent-collection') == 'RELEASE').lower())
        elif a.mode=='recover':
            output(recovered=str(recover(a.cache) != 'CACHE').lower())
        elif a.mode=='prepare': prepare(a.source,a.cache,a.dest,os.environ['GITHUB_RUN_ID'],os.environ['GITHUB_RUN_ATTEMPT'])
        else:
            if os.environ.get('SCAN_OUTCOME') != 'success':
                outcome = os.environ.get('FULLTEXT_OUTCOME', '')
                output(state={'SKIPPED': 'SKIPPED', '': 'NOT_RUN'}.get(outcome, 'FAILED'))
                return 0
            finalize(a.cache,a.source,os.environ.get('PUBLISH_OUTCOME',''),int(os.environ.get('FULLTEXT_DELTA') or '0'),os.environ.get('FULLTEXT_OUTCOME',''),os.environ.get('FULLTEXT_TAG',''))
    except Exception:
        if a.mode=='finalize': output(state='FAILED')
        print('::error::FULLTEXT_RELEASE_OPERATION_FAILED')
        return 1
    return 0


if __name__=='__main__': raise SystemExit(main())

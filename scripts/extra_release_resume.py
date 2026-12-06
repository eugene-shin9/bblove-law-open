"""Publish and restore the checkpoint state that is absent from the public data ZIPs."""
from datetime import datetime
import os
from pathlib import Path
import re
from shutil import rmtree
import subprocess
from tempfile import TemporaryDirectory
import zipfile

from bblove_extra_collect import EXTRA_DIAGNOSTIC_DEFAULTS, SCHEMAS, TARGETS, open_checkpoint
from bblove_law_all import save, write_raw
from bblove_storage import strict_json
from bblove_tax_p2_collect import MAX_BYTES
from bblove_treaty_collect import legacy_multilateral_failure


TAG = re.compile(r'extra-[0-9]{8}-r[0-9]+-a[0-9]+(?:-partial)?')
EXTRA_RAW = re.compile(r'raw/([0-9]{1,12})\.json')
TREATY_RAW = re.compile(r'raw/([0-9]{1,12})/(ko|en)\.json')
STATE_FILES = ('catalog.json', 'outcomes.json')
TREATY_STATE_FILES = (*STATE_FILES, 'run-error.json')


def seeded_paths(checkpoint):
    return sorted((checkpoint.out / 'raw').glob('*.json'))


def write_resume_bundle(checkpoints, path):
    targets = []
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for target, cp in checkpoints.items():
            names = TREATY_STATE_FILES if target == 'trty' else STATE_FILES
            state = [cp.out / name for name in names if (cp.out / name).is_file()]
            if target == 'trty':
                for sid in cp.ids:
                    statuses = cp.statuses(sid)
                    if 'PENDING' not in statuses.values() or 'EXCLUDED' in statuses.values():
                        continue
                    for lang, status in statuses.items():
                        if status == 'SUCCESS':
                            raw, _ = cp.read_language(sid, lang)
                            bundle.writestr(f'{target}/raw/{sid}/{lang}.json', raw)
            else:
                for raw in seeded_paths(cp):
                    if raw.stem not in cp.ids:
                        if cp.listed or EXTRA_RAW.fullmatch(f'raw/{raw.name}') is None:
                            raise ValueError('EXTRA_RESUME_RAW_INVALID')
                        content, _ = cp.read(raw.stem)
                        bundle.writestr(f'{target}/raw/{raw.name}', content)
                        if target not in targets:
                            targets.append(target)
            if state:
                if target not in targets:
                    targets.append(target)
                for item in state:
                    bundle.write(item, f'{target}/{item.name}')
    return targets


def members(bundle):
    entries = bundle.infolist()
    if len({entry.filename for entry in entries}) != len(entries):
        raise ValueError('EXTRA_RESUME_DUPLICATE_MEMBER')
    return entries


def read_member(bundle, entry):
    if entry.file_size > MAX_BYTES:
        raise ValueError('EXTRA_RESUME_MEMBER_LIMIT')
    return bundle.read(entry)


def read_state(path, stage, targets):
    with zipfile.ZipFile(path) as bundle:
        entries = members(bundle)
        for entry in entries:
            target, _, name = entry.filename.partition('/')
            if target not in targets:
                raise ValueError('EXTRA_RESUME_TARGET_INVALID')
            names = TREATY_STATE_FILES if target == 'trty' else STATE_FILES
            if name in names:
                write_raw(stage / target / name, read_member(bundle, entry))
        checkpoints = {target: open_checkpoint(stage, target) for target in targets}
        for entry in entries:
            target, _, name = entry.filename.partition('/')
            names = TREATY_STATE_FILES if target == 'trty' else STATE_FILES
            if name not in names:
                cp = checkpoints[target]
                dest = raw_path(cp, target, name)
                if target != 'trty' and (cp.listed or dest.stem in cp.ids):
                    raise ValueError('EXTRA_RESUME_UNEXPECTED_SEED')
                write_raw(dest, read_member(bundle, entry))


def raw_path(cp, target, name):
    pattern = TREATY_RAW if target == 'trty' else EXTRA_RAW
    match = pattern.fullmatch(name)
    if not match:
        raise ValueError('EXTRA_RESUME_MEMBER_INVALID')
    if target == 'trty':
        sid, lang = match.groups()
        if lang in cp.outcomes(sid):
            raise ValueError('TREATY_RESUME_UNEXPECTED_RAW')
        return cp.raw_path(sid, lang)
    return cp.raw_path(match[1])


def restore_raw(path, cp, target):
    with zipfile.ZipFile(path) as bundle:
        records = False
        for entry in members(bundle):
            if entry.filename == 'records.jsonl':
                records = True
                continue
            dest = raw_path(cp, target, entry.filename)
            if dest.exists():
                raise ValueError('EXTRA_RESUME_DUPLICATE_RAW')
            write_raw(dest, read_member(bundle, entry))
        if not records:
            raise ValueError('EXTRA_RESUME_RECORDS_MISSING')


def validate_target(cp, target, row, modern):
    if target == 'trty':
        for sid in cp.ids:
            for lang, status in cp.statuses(sid).items():
                if status == 'SUCCESS':
                    cp.read_language(sid, lang)
        received = cp.counts()['received']
    else:
        paths = seeded_paths(cp)
        for path in paths:
            cp.read(path.stem)
        received = sum(path.stem in cp.ids for path in paths) if modern else len(paths)
        if modern and cp.listed and received != len(paths):
            raise ValueError('EXTRA_RESUME_UNLISTED_RAW')
    if received != row['received']:
        raise ValueError('EXTRA_RESUME_COUNT_INVALID')


def score(cp, target):
    if target == 'trty':
        row = cp.counts()
        language_counts = row['language_status'].values()
        saved = sum(counts['SUCCESS'] for counts in language_counts)
        privacy_decisions = sum(counts['EXCLUDED'] + counts['WITHHELD'] for counts in language_counts)
        processed = sum(sum(n for status, n in counts.items() if status != 'PENDING')
                        for counts in language_counts)
        pending = cp.catalog['pending']
        progress = sum(len(entry['ids']) + 1 for entry in pending['queries'].values()) if pending else 0
        retries_left = sum(legacy_multilateral_failure(result) for sid in cp.ids
                           for result in cp.outcomes(sid).values())
        retry_dates = sorted((failure['last_attempt_kst'] or '' for failure in row['en_failures']), reverse=True)
        generation = pending or cp.active or {}
        # Detail counts describe the active catalog. A pending refresh has a
        # different date and may still carry more old documents than its replacement.
        # Within one generation, a privacy decision can remove previously saved originals.
        return (generation.get('day', ''), generation.get('restart', 0),
                row['catalog_day'] or '', -retries_left, privacy_decisions, saved, processed, progress, retry_dates)
    return len(seeded_paths(cp)), len(cp.errors), cp.listed, cp.catalog_rows


def restore(out, source, tag, verify, summaries):
    local = {t: open_checkpoint(out, t) for t in TARGETS}
    sources = {t: '캐시' if cp.catalog_path.exists() or (cp.out / 'raw').is_dir() else '없음(처음)'
               for t, cp in local.items()}
    if source is None:
        return sources
    manifest = verify(source)  # Verify every advertised SHA and asset before changing a checkpoint.
    modern = 'resume' in manifest
    targets = (manifest['resume']['targets'] if modern else
               [t for t, row in manifest['targets'].items() if 'file' in row])
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as directory:
        stage = Path(directory)
        if modern:
            read_state(source / 'resume.zip', stage, targets)
        for target in targets:
            row = manifest['targets'][target]
            cp = open_checkpoint(stage, target)
            if 'file' in row:
                restore_raw(source / row['file'], cp, target)
            validate_target(cp, target, row, modern)
        if modern:
            staged = summaries(stage)
            for target in targets:
                expected = {k: v for k, v in manifest['targets'][target].items()
                            if k not in ('file', 'count', 'sha256')}
                if expected.get('search_progress') and 'pending_catalog_day' not in expected:
                    expected['pending_catalog_day'] = staged[target].get('pending_catalog_day')
                if target == 'trty':
                    expected.setdefault('unexpected_shapes', [])
                    expected.setdefault('en_failures', staged[target]['en_failures'])
                if target in SCHEMAS:
                    for key, default in EXTRA_DIAGNOSTIC_DEFAULTS.items():
                        expected.setdefault(key, default)
                if staged[target] != expected:
                    raise ValueError('EXTRA_RESUME_STATE_INVALID')

        for target in targets:
            cp = open_checkpoint(stage, target)
            if score(cp, target) <= score(local[target], target):
                continue
            out.mkdir(parents=True, exist_ok=True)
            # The stage is on the same filesystem. Preserve other targets and the shared ledger.
            if local[target].out.exists():
                rmtree(local[target].out)
            cp.out.replace(local[target].out)
            sources[target] = f'Release {tag}'

    if modern:
        recorded = {t: {k: v for k, v in row.items() if k not in ('file', 'count', 'sha256')}
                    for t, row in manifest['targets'].items()}
        # Old releases lack diagnostic fields. Keep their published marker only
        # when their manifest already contains the current diagnostics.
        if recorded == summaries(out):
            save(out / 'published.json', recorded)
    return sources


def latest_release(lines):
    releases = []
    for line in lines.splitlines():
        tag, published = line.split('\t')
        if TAG.fullmatch(tag):
            releases.append((datetime.fromisoformat(published), tag))
    return max(releases)[1] if releases else None


def gh(args):
    return subprocess.run(['gh', *args], capture_output=True, check=True, text=True, timeout=900).stdout


def download_and_restore(out, verify, summaries):
    repo = os.environ['GITHUB_REPOSITORY']
    results = gh(['api', '--paginate', f'repos/{repo}/releases?per_page=100', '--jq',
                  '.[] | select(.draft | not) | [.tag_name, .published_at] | @tsv'])
    tag = latest_release(results)
    if not tag:
        return restore(out, None, None, verify, summaries)
    with TemporaryDirectory() as directory:
        source = Path(directory)
        gh(['release', 'download', tag, '--repo', repo, '--dir', directory,
            '--pattern', 'manifest.json', '--pattern', '*.zip'])
        return restore(out, source, tag, verify, summaries)
